"""Execution tests — full-capital sizing (lot 65) + trailing-stop exit (15% min)."""

from pathlib import Path
from vajra.config import load_config
from vajra.execution import Executor, TRAIL_SL, SL_HIT
from vajra.engine.trigger_engine import TriggerBand
from vajra.marketdata import MarketSnapshot, StrikeQuote

ROOT = Path(__file__).resolve().parent.parent


def _cfg():
    return load_config(str(ROOT / "vajra_config.yaml"))


def _snap(spot, ce, pe, atm=24100):
    # bid=ask=ltp=premium so the test math is spread-free
    s = {(atm, "CE"): StrikeQuote(atm, "CE", ce, ce, "feed", 1, 1, ce, ce),
         (atm, "PE"): StrikeQuote(atm, "PE", pe, pe, "feed", 1, 1, pe, pe)}
    return MarketSnapshot(0, "NIFTY", spot, 14.0, None, s)


def _band(upper, lower, atm=24100):
    return TriggerBand("NIFTY", atm, atm - 50, 50.0, upper, upper, atm + 50, 50.0,
                       lower, lower, 0.0, "IMPLIED", 0.10, 1, 5.0, True, None)


def _enter(ex, spot, ce, band):
    return ex.enter(0, "UP", _snap(spot, ce, 5.0), band, conviction=1.0, threshold=0.25,
                    channels=["NIFTY"], is_expiry_day=True,
                    expiry_iso="2026-06-16", step=50)


# ---- council v4: force_flatten must NOT book a phantom 0.0 exit on a feed gap ----
def test_force_flatten_no_phantom_zero_on_missing_quote():
    ex = Executor(_cfg()); ex.capital = 100_000
    _enter(ex, 24120, 40.0, _band(24108, 24092))
    assert ex.position_active
    gap = MarketSnapshot(0, "NIFTY", 24120, 14.0, None, {})   # 15:30 feed gap: NO quote for the held strike
    rows = ex.force_flatten(0, gap)
    assert rows and rows[0]["action"] == "REJECT" and rows[0]["exit_reason"] == "NO_QUOTE_AT_FLATTEN"
    assert ex.position_active                                  # left OPEN, not booked at 0.0
    assert ex.capital == 100_000                               # no phantom P&L booked


# ---- lot 65 + full-capital sizing -----------------------------------------
def test_lot_size_is_65():
    assert Executor(_cfg()).lot_size == 65


def test_full_capital_sizing_no_cap():
    ex = Executor(_cfg()); ex.capital = 100_000
    # lots = floor(100000 / (40 * 65)) = floor(38.46) = 38 ; full capital, no upper cap
    assert ex.compute_lots(40.0) == 38
    ex.capital = 10_000_000                                  # big capital -> no 200-lot cap
    assert ex.compute_lots(40.0) == 10_000_000 // (40 * 65)


def test_entry_deploys_full_capital():
    ex = Executor(_cfg()); ex.capital = 100_000
    _enter(ex, 24120, 40.0, _band(24108, 24092))
    p = ex.position
    assert p.lots == 38 and p.qty_total == 38 * 65
    assert 0.9 * 100_000 <= p.cost <= 100_000        # ~all of the capital deployed


# ---- trailing arms at +10%, books >= 7% minimum, then trails under the peak ----
def test_trailing_arms_at_10pct_books_min_7pct():
    # operator rule: once the peak crosses +10%, trail with a +7% MINIMUM floor.
    ex = Executor(_cfg()); ex.capital = 100_000
    band = _band(24108, 24092)
    _enter(ex, 24120, 40.0, band)                    # entry premium 40
    assert ex.manage(10_000, _snap(24124, 44.0, 5.0)) == []   # +10% -> trail arms, held
    assert ex.position.trail_armed
    # fade to the +7% floor (42.8) -> TRAIL_SL books the >=7% minimum
    rows = ex.manage(20_000, _snap(24118, 42.8, 5.0))
    assert rows and rows[0]["exit_reason"] == TRAIL_SL
    assert rows[0]["pnl_realized"] > 0
    assert (rows[0]["fill_price"] - 40.0) / 40.0 >= 0.069


def test_trailing_trails_under_the_running_peak():
    # well past +10%, the floor ratchets to peak*(1-give) to capture the max
    ex = Executor(_cfg()); ex.capital = 100_000
    band = _band(24108, 24092)
    _enter(ex, 24120, 40.0, band)                    # entry 40
    assert ex.manage(10_000, _snap(24135, 50.0, 5.0)) == []   # +25% -> armed, floor ~47, held
    assert ex.position.trail_armed
    rows = ex.manage(20_000, _snap(24130, 46.0, 5.0))         # below 47 -> TRAIL_SL at +15%
    assert rows and rows[0]["exit_reason"] == TRAIL_SL
    assert (rows[0]["fill_price"] - 40.0) / 40.0 >= 0.14


def test_winner_below_arm_is_held():
    # in profit but below the +10% arm -> HELD (only the hard stop acts below the arm)
    ex = Executor(_cfg()); ex.capital = 100_000
    band = _band(24108, 24092)
    _enter(ex, 24120, 40.0, band)
    rows = ex.manage(10_000, _snap(24123, 43.2, 5.0))   # +8% -> below +10% arm
    assert rows == [] and ex.position_active
    assert not ex.position.trail_armed


def test_no_breakeven_exit():
    # operator removed breakeven: a trade that was green but never armed (+10%) and falls back
    # to entry is HELD, NOT booked at breakeven. Only the -12% hard stop closes it.
    ex = Executor(_cfg()); ex.capital = 100_000
    band = _band(24108, 24092)
    _enter(ex, 24120, 40.0, band)                       # entry 40
    assert ex.manage(10_000, _snap(24124, 43.0, 5.0)) == []   # +7.5%, trail NOT armed
    assert not ex.position.trail_armed
    assert ex.manage(15_000, _snap(24120, 40.0, 5.0)) == []   # back to entry -> HELD (no breakeven)
    assert ex.position_active
    rows = ex.manage(20_000, _snap(24112, 35.0, 5.0))         # -12.5% -> hard stop
    assert rows and rows[0]["exit_reason"] == SL_HIT


def test_hard_stop_on_loss():
    ex = Executor(_cfg()); ex.capital = 100_000
    band = _band(24108, 24092)
    _enter(ex, 24120, 40.0, band)
    rows = ex.manage(10_000, _snap(24112, 35.0, 5.0))
    assert rows and rows[0]["exit_reason"] == SL_HIT and rows[0]["pnl_realized"] < 0


def test_capital_updates_on_close():
    ex = Executor(_cfg()); ex.capital = 100_000
    band = _band(24108, 24092)
    _enter(ex, 24120, 40.0, band)
    ex.manage(10_000, _snap(24135, 50.0, 5.0))   # arm
    ex.manage(20_000, _snap(24130, 46.0, 5.0))   # trail exit
    assert ex.capital > 100_000                       # booked profit added to capital
