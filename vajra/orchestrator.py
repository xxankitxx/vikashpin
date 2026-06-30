"""Orchestrator — wires §4 feed -> §5 engine -> §6 routing -> §7 execution -> §9 tape.

One evaluation *round* per feed round; every instrument in the round shares the
round timestamp.  Per round it: computes basis, locates the pin, (re)builds the
fresh trigger band on a freshness decision, monitors basis change, validates
breach+continuation for EVERY instrument, assembles cross-instrument conviction,
applies the §6 fire gate, and routes a NIFTY-only order — emitting every tape.

The engine is deterministic in the (ts, snapshot) stream, so replay.py over a
recorded tick_tape reproduces decision_tape byte-for-byte (§11.5).
"""

from __future__ import annotations

import math
import sys
import threading
from collections import deque
from dataclasses import dataclass, field, replace as _dc_replace

from .mathx import RollingStats
from .marketdata import MarketSnapshot
from .schema import Reason
from .expiry import ExpiryResolution
from .timeutil import hhmm_reached
from .engine.basis_engine import compute_basis
from .engine.pin_locator import locate_pin
from .engine.trigger_engine import compute_band, TriggerBand
from .engine.freshness_engine import FreshnessEngine
from .engine.basis_monitor import BasisMonitor
from .engine.continuation_validator import ContinuationValidator, ContinuationSignal
from .engine.decision_maker import DecisionMaker
from .execution import Executor


def _sign(x: float) -> int:
    return 1 if x > 1e-9 else (-1 if x < -1e-9 else 0)


def _heat(state: str, dist_up, dist_dn, spot: float) -> float:
    """0..1 'about to burst' score for ranking the universe by pin-risk proximity."""
    if "CONFIRM" in state:
        return 1.0
    if "BREACH" in state:
        return 0.88
    if "APPROACH" in state:
        return 0.62
    if dist_up is None or dist_dn is None:
        return 0.0
    nearest = min(abs(dist_up), abs(dist_dn))
    p = nearest / max(spot, 1.0)
    return max(0.0, min(0.45, 0.45 * (1.0 - p / 0.004)))   # within ~0.4% of a level = warming


@dataclass
class InstrumentState:
    instrument: str
    is_index: bool
    step: float
    freshness: FreshnessEngine
    basis_mon: BasisMonitor
    continuation: ContinuationValidator
    activity: RollingStats
    band: TriggerBand | None = None
    last_total_vol: float | None = None
    last_basis: float = 0.0


class Orchestrator:
    def __init__(self, cfg, tape, expiry: ExpiryResolution, breeze=None):
        self.cfg = cfg
        self.tape = tape
        self.expiry = expiry
        self.routing_mode = cfg.routing_mode
        self.nonexpiry_mode = cfg.nonexpiry_mode
        self._stop = threading.Event()

        # thresholds (provisional placeholders are explicit in config, never hidden)
        self.bias_threshold = float(cfg.get("decision", "bias_threshold", default=0.25))
        self.bias_threshold_lead = float(cfg.get("decision", "bias_threshold_lead", default=0.55))
        # §5.5 time-weighting: only let an ABRUPT basis move trigger the reversal
        # freeze while the basis signal is still meaningful (weight >= floor); near
        # the close convergence makes the basis near-useless so it must not freeze.
        self.reversal_weight_floor = float(cfg.get("basis", "reversal_weight_floor", default=0.5))
        self.caution_after = str(cfg.get("execution", "caution_after", default="14:30"))
        self._caution_emitted = False
        # Session timing (operator rule): pre-open levels are SEEDED from the prev-day close;
        # the first INTRADAY recompute is at calc_start (09:20), then every 30 min; NO trade
        # until trade_start (09:30). Pre-open frames (~08:19) are never processed.
        self.calc_start = str(cfg.get("expiry", "calc_start", default="09:20"))
        self.trade_start = str(cfg.get("expiry", "trade_start", default="09:30"))
        self.entry_cutoff = str(cfg.get("execution", "flatten_before", default="15:25"))
        # post-stop cooldown: after a hard-stop (SL_HIT) loss, suppress new entries for this long.
        self.post_stop_cooldown_ms = int(float(cfg.get("execution", "post_stop_cooldown_secs", default=180)) * 1000)
        # silent cooldown after a PROFITABLE exit; fresh levels are recomputed when it ends.
        self.post_profit_cooldown_ms = int(float(cfg.get("execution", "post_profit_cooldown_secs", default=120)) * 1000)

        # decision-maker weights from the weights file (stocks).
        weight_table = {inst: w.decision_weight for inst, w in cfg.weights.items()
                        if w.type == "stock"}
        # LOUD startup check: a tracked stock with no weight row gets decision weight 0.0 -> ZERO
        # cross-instrument voice, silently. Surface it (council: TCS was in the universe + ws-map but
        # missing from nifty_weights.csv). Real fix = add its NSE factsheet weight to the CSV.
        self._missing_weights = [s for s in cfg.stocks if not weight_table.get(s, 0.0)]
        if self._missing_weights:
            print(f"[VAJRA WARNING] {len(self._missing_weights)} tracked stock(s) have NO decision "
                  f"weight (zero cross-instrument voice): {', '.join(self._missing_weights)} — add "
                  f"their NSE factsheet weight to nifty_weights.csv.", file=sys.stderr, flush=True)
        self.decision = DecisionMaker(
            weight_table=weight_table,
            w_self=float(cfg.get("decision", "w_self", default=1.0)),
            w_bloc=float(cfg.get("decision", "w_bloc", default=0.35)),
            bias_ewma_halflife_min=float(cfg.get("decision", "bias_ewma_halflife_min", default=3.0)),
            divergence_penalty=float(cfg.get("decision", "divergence_penalty", default=0.5)),
            reversal_cooldown_min=float(cfg.get("decision", "reversal_cooldown_min", default=2.0)),
        )
        self.executor = Executor(cfg, breeze=breeze)

        self.states: dict[str, InstrumentState] = {}
        for inst in cfg.universe:
            self.states[inst] = self._make_state(inst)

        # shared, read-only-ish snapshot for the dashboard.
        self.latest_state: dict = {"round_ts": None, "instruments": {}, "decision": None,
                                   "position": None, "events": []}
        self._position_dir: str | None = None
        # ENTRY = anticipation (operator rule): fire when NIFTY is within this many points
        # of a HELD level, BEFORE it breaches, so we buy the option cheap ahead of the
        # gamma explosion. No breach/continuation/bias gate.
        self.entry_proximity_pts = float(cfg.get("entry", "proximity_pts", default=7.0))
        # Weighted same-side pull above which the cross-instrument SCREAM reads STRONG (vs a
        # raw head-count). Display/label only — never gates or delays the entry (no-veto rule).
        self.strong_pull = float(cfg.get("entry", "strong_pull", default=0.35))
        self._entry_block = None                    # last round's entry outcome (for the scream)
        self._last_stop_ms = 0                       # ts of the last SL_HIT loss -> post-stop cooldown anchor
        self._last_profit_ms = 0                     # ts of the last profitable exit -> silent post-profit cooldown
        self._profit_cooldown_active = False         # edge tracker: recompute fresh levels when the 120s ends
        self._last_decision: dict | None = None    # authoritative NIFTY decision for the cockpit badge
        self._last_confluence: dict | None = None  # cross-instrument read logged with the open trade
        self._recent_events: deque = deque(maxlen=40)   # last events mirrored to the cockpit strip
        self._levels_stale = False                 # NIFTY band recompute failed -> held levels are stale
        self._basis_gap: dict = {}                 # per-instrument last basis-gap reason (edge-triggered alerts)
        self._reversal_on: dict = {}               # per-instrument abrupt-basis latch (edge-triggered)
        self._false_break_on: dict = {}            # NIFTY false-break latch (edge-triggered)
        self._nifty_gap_on = False                 # NIFTY-missing-round latch (edge-triggered alert)
        self._inst_last: dict = {}                 # last-known instruments_view per instrument (universe completeness)
        self._breach_since: dict = {}              # inst -> ts the CURRENT breach started (for the breach-time display)
        self._breach_side: dict = {}               # inst -> current breach side (edge detection for the stamp)
        self._nifty_band_inputs = None             # (snap, atm, basis, mode, step) for the post-exit recompute
        self.journal: list[dict] = []              # ROUND-TRIP trades (one row each) for the dashboard
        self._open_trade: dict | None = None
        self.trades_log: list[dict] = []           # every order row taken this session (order-level)
        self._prev_spot: dict[str, float] = {}     # per-instrument last spot (for deltas)
        self._nifty_head: dict = {}                # NIFTY spot/future/basis headline
        self._nifty_chain: list = []               # NIFTY option-chain ladder for the dashboard
        self._level_anchor: dict | None = None     # current NIFTY level calc (ts + inputs + levels)
        self._level_anchor_prev: dict | None = None  # the PREVIOUS NIFTY level calc (for the panel)
        self._level_history: list[dict] = []       # FULL log of every NIFTY recompute (time + inputs)

    def _make_state(self, inst: str) -> InstrumentState:
        cfg = self.cfg
        is_index = inst in cfg.indices
        # NIFTY (the execution instrument) re-anchors on the 30-min rule — its level drives trades.
        # Sisters/stocks re-anchor on a SHORTER cadence (sister_hold_min_secs, 3 min) so their
        # pin-risk levels stay current for the cross-instrument confluence/lean — a breach against a
        # 30-min-stale level is not predictive. (operator: "not noisy but very predictive".)
        hold = (float(cfg.get("freshness", "hold_min_secs", default=1800)) if inst == "NIFTY"
                else float(cfg.get("freshness", "sister_hold_min_secs", default=180)))
        return InstrumentState(
            instrument=inst, is_index=is_index, step=cfg.strike_step(inst),
            freshness=FreshnessEngine(
                hold_min_secs=hold,
                retry_secs=float(cfg.get("freshness", "retry_secs", default=30)),
            ),
            basis_mon=BasisMonitor(
                ewma_halflife_min=float(cfg.get("basis", "ewma_halflife_min", default=5)),
                abrupt_k=float(cfg.get("basis", "abrupt_k", default=2.5)),
                noise_floor_pts=float(cfg.get("basis", "noise_floor_pts", default=1.0)),
                full_until=cfg.get("basis", "signal_weight_decay", "full_until", default="12:30"),
                near_zero_after=cfg.get("basis", "signal_weight_decay", "near_zero_after", default="14:00"),
            ),
            continuation=ContinuationValidator(
                break_buffer_pct=float(cfg.get("continuation", "break_buffer_pct", default=0.03)),
                confirm_secs=float(cfg.get("continuation", "confirm_secs", default=120)),
                confirm_points_pct=float(cfg.get("continuation", "confirm_points_pct", default=0.10)),
                confirm_vol_mult=float(cfg.get("continuation", "confirm_vol_mult", default=1.2)),
                linger_band_pct=float(cfg.get("freshness", "linger_band_pct", default=0.05)),
            ),
            activity=RollingStats(window=int(cfg.get("continuation", "vol_window", default=10))),
        )

    # ---- per-instrument volume activity ratio (§5.7 volume gate) -----------
    def _vol_ratio(self, st: InstrumentState, snap: MarketSnapshot) -> float:
        total = float(sum(q.volume for q in snap.strikes.values()))
        if st.last_total_vol is None:
            st.last_total_vol = total
            delta = 0.0
        else:
            delta = max(0.0, total - st.last_total_vol)
            st.last_total_vol = total
        ratio = 1.0
        if len(st.activity) >= 2:
            m = st.activity.mean()
            ratio = (delta / m) if m > 0 else 1.0
        st.activity.push(delta)
        return ratio

    def _basis_mode_for(self, inst: str, is_index: bool) -> str:
        # Indices follow the session resolution; stocks use IMPLIED parity.
        return self.expiry.basis_mode if is_index else "IMPLIED"

    def _expiry_gate_ok(self) -> bool:
        if self.expiry.is_expiry_day:
            return True
        mode = self.nonexpiry_mode
        if mode == "off":
            return False
        if mode == "trade_small":
            return True
        return False   # observe -> track only, no fire

    def _emit_event(self, event_type, payload, ts_ms=None):
        """Write an event to the binding event_tape AND mirror a compact summary to the
        cockpit's recent-events strip, so a live operator sees feed gaps / rejections /
        stale levels instead of an unexplained frozen screen."""
        bits = [str(payload[k]) for k in ("instrument", "kind", "stage", "reason", "direction")
                if isinstance(payload, dict) and payload.get(k) is not None]
        self._recent_events.append({"ts": ts_ms, "type": event_type, "summary": " ".join(bits)})
        self.tape.event(event_type, payload, ts_ms=ts_ms)

    # ---- main round --------------------------------------------------------
    @staticmethod
    def _is_reversal(abrupt, abrupt_dir, prev_bias, signal_weight, weight_floor) -> bool:
        """§5.6 reversal warning: an abrupt NIFTY basis move that CONTRADICTS the prevailing bias
        (abrupt_dir opposes sign(bias)), carrying enough weight. A WITH-bias abrupt (continuation)
        is NOT a reversal and must not freeze entries / mislabel the decision_tape (council HIGH)."""
        return bool(abrupt and _sign(prev_bias) != 0 and abrupt_dir != 0
                    and abrupt_dir != _sign(prev_bias) and signal_weight >= weight_floor)

    def _process_instrument(self, inst, snap, st, round_ts, signals, instruments_view) -> dict:
        """Per-instrument round work: basis -> pin -> freshness/band -> continuation -> view + tapes.
        Returns the NIFTY accumulators (empty dict for any non-NIFTY instrument). The CALLER wraps
        this in try/except so a single bad tick on ONE instrument can NEVER end the whole trading
        day (council CRITICAL: int(round_to(NaN)) used to crash process_round and finalize the run)."""
        # A non-finite spot (NaN/inf from a bad tick) crashes int(round_to(spot)) downstream -> skip
        # the instrument with a clean gap rather than letting it kill the round.
        if snap.spot is None or not math.isfinite(snap.spot):
            if self._basis_gap.get(inst) != "NONFINITE_SPOT":
                self._emit_event("FEED_GAP", {"instrument": inst, "reason": "NONFINITE_SPOT",
                                             "stage": "snapshot"}, ts_ms=round_ts)
                self._basis_gap[inst] = "NONFINITE_SPOT"
            signals[inst] = ContinuationSignal("NEUTRAL", 0, 0.0, False, False, False, 0.0, None, 0.0)
            return {}
        step = self.cfg.strike_step(inst, snap.inferred_step())
        mode = self._basis_mode_for(inst, st.is_index)

        # §5.1 basis
        br = compute_basis(snap, step, mode)
        if not br.ok:
            if self._basis_gap.get(inst) != br.reason:      # alert ONCE per gap episode (not every round)
                self._emit_event("FEED_GAP", {"instrument": inst, "reason": br.reason,
                                             "stage": "basis"}, ts_ms=round_ts)
                self._basis_gap[inst] = br.reason
            # cannot proceed for this instrument this round
            signals[inst] = ContinuationSignal("NEUTRAL", 0, 0.0, False, False, False, 0.0, None, 0.0)
            return {}
        self._basis_gap.pop(inst, None)                     # recovered -> a future gap re-alerts
        basis = br.basis

        # §9.1 tick_tape
        self.tape.append("tick_tape", self._tick_row(round_ts, snap, br))

        # §5.5 basis monitor -> §9.3 basis_tape
        bm = st.basis_mon.update(round_ts, basis)
        self.tape.append("basis_tape", {
            "ts": round_ts, "instrument": inst, "spot": snap.spot,
            "future": br.future, "basis": basis, "basis_mode": mode,
            "d_basis": bm.d_basis, "d_basis_ewma": bm.d_basis_ewma,
            "abrupt_flag": bm.abrupt_flag, "basis_signal_weight": bm.signal_weight,
        })
        # (REVERSAL_WATCH is emitted AFTER the per-instrument loop, gated on abrupt_against_bias — a
        # real reversal vs. the prevailing bias — not on the bare 4x/sec abrupt_flag flicker.)

        # §5.2 pin locator
        pin = locate_pin(snap, br.future, step)

        # §5.4 freshness -> (re)build §5.3 band -> §9.2 level_tape
        fd = st.freshness.update(round_ts, snap.spot)
        # §5.4 (operator rule): FIXED-interval re-anchor — first calc at 09:20, then every 30 min
        # (held in between so a moving spot can break a fixed level). Plus post-exit.
        did_recompute = False
        if fd.need_recompute:
            nb = compute_band(
                snap, br.atm_strike, basis, mode, step,
                pad_floor=float(self.cfg.get("trigger", "pad_floor", default=0.10)),
                level_round_step=float(self.cfg.get("trigger", "level_round_step", default=5)),
                itm_depth_strikes=int(self.cfg.get("trigger", "itm_depth_strikes", default=1)),
            )
            if nb.ok:                       # NEVER arm the 30-min hold on a failed (None-level)
                st.band = nb               # band — keep the held band and retry next round.
                st.freshness.mark_recomputed(round_ts)
                did_recompute = True
            else:
                # Re-anchor FAILED (feed gap): record the attempt so we retry on the short cadence
                # (~30s) and DON'T re-fire every round (else the age grows unbounded -> phantom recalcs).
                st.freshness.mark_attempt(round_ts)

        band = st.band
        # §9.2 level_tape — record the U/L levels EVERY round (held or freshly re-anchored).
        if band is not None:
            self.tape.append("level_tape", self._level_row(
                round_ts, inst, band, pin,
                fd.recalc_trigger if did_recompute else "held",
                fd.freshness_age_secs))

        # §5.7 continuation + state
        vr = self._vol_ratio(st, snap)
        sig = st.continuation.update(round_ts, snap.spot,
                                     band.upper_level if band else None,
                                     band.lower_level if band else None, vr)
        signals[inst] = sig
        # FALSE_BREAK only for NIFTY, edge-triggered: sister/stock signals jitter (illiquid).
        if inst == "NIFTY":
            if sig.false_break and not self._false_break_on.get(inst):
                self._emit_event("ANOMALY", {"kind": "FALSE_BREAK", "instrument": inst,
                                            "spot": snap.spot}, ts_ms=round_ts)
                self._false_break_on[inst] = True
            elif not sig.false_break:
                self._false_break_on[inst] = False
        prev = self._prev_spot.get(inst)
        delta = (snap.spot - prev) if prev is not None else 0.0
        self._prev_spot[inst] = snap.spot

        weight = self.decision.applied_weight(inst) if inst in self.cfg.stocks else (
            self.decision.w_self if inst == "NIFTY" else self.decision.w_bloc)

        upper = band.upper_level if band else None
        lower = band.lower_level if band else None
        dist_up = round(upper - snap.spot, 2) if upper is not None else None   # +: below upper
        dist_dn = round(snap.spot - lower, 2) if lower is not None else None   # +: above lower
        breached = None
        if "BREACH" in sig.state or "CONFIRM" in sig.state:
            breached = "UP" if sig.state.endswith("UP") else "DOWN"
        heat = round(_heat(sig.state, dist_up, dist_dn, snap.spot), 3)
        # breach TIME: stamp round_ts when the CURRENT breach STARTS (edge None->UP/DOWN or a side
        # flip); cleared when no longer breached. This is the missing piece the dashboard needs to
        # show WHEN an instrument broke its level (previously breach onset was never recorded).
        if breached is None:
            self._breach_since.pop(inst, None)
            self._breach_side[inst] = None
        elif self._breach_side.get(inst) != breached:
            self._breach_since[inst] = round_ts
            self._breach_side[inst] = breached
        breach_ts = self._breach_since.get(inst)

        instruments_view[inst] = {
            "spot": snap.spot, "delta": round(delta, 2), "atm": br.atm_strike,
            "future": round(br.future, 2) if br.future is not None else None,
            "basis": round(basis, 3), "basis_mode": mode, "upper": upper, "lower": lower,
            "dist_up": dist_up, "dist_dn": dist_dn, "breached": breached, "heat": heat,
            "breach_ts": breach_ts,                        # when the current breach started (None if not breached)
            "state": sig.state, "dir": sig.dir, "strength": round(sig.strength, 3),
            "max_oi_ce": pin.max_oi_ce, "max_oi_pe": pin.max_oi_pe,
            "vol_ratio": round(vr, 3), "vix": snap.vix, "weight": round(weight, 4),
            "is_index": st.is_index,                       # NIFTY/sisters real; stocks N/A in replay
            "freshness_age_secs": round(fd.freshness_age_secs, 0),
        }

        if inst == "NIFTY":
            nifty_band = band
            if fd.need_recompute and not did_recompute:
                self._levels_stale = True         # re-anchor was DUE but the band failed -> genuinely stale
            elif band is not None:
                # fresh re-anchor OR a valid HELD band -> trustworthy. Clearing on a valid held band
                # is what un-sticks the stale flag after a transient NIFTY blink set it (a gap sets
                # _levels_stale=True but the recovery round usually has no recompute due) — council F9.
                self._levels_stale = False
            if did_recompute and band is not None:
                self._record_anchor(round_ts, band, fd.recalc_trigger)
            ce_q = snap.quote(br.atm_strike, "CE")
            pe_q = snap.quote(br.atm_strike, "PE")
            # the freshness bar must show 0 on the very round we just re-anchored (mark_recomputed
            # zeroed the age THIS round; fd.freshness_age_secs was sampled before that) — don't lie.
            held_age = 0.0 if did_recompute else round(fd.freshness_age_secs, 0)
            self._nifty_head = {
                "spot": snap.spot, "delta": round(delta, 2), "future": br.future,
                "basis": round(basis, 2), "atm": br.atm_strike, "vix": snap.vix,
                "future_mode": "ACTUAL" if mode == "ACTUAL" else "IMPLIED",
                "lower": lower, "upper": upper, "dist_up": dist_up, "dist_dn": dist_dn,
                "max_oi_ce": pin.max_oi_ce, "max_oi_pe": pin.max_oi_pe,
                "k_ce": band.k_ce if band else None, "k_pe": band.k_pe if band else None,
                "atm_ce": round(ce_q.ltp, 2) if ce_q else None,
                "atm_pe": round(pe_q.ltp, 2) if pe_q else None,
                "calc": dict(self._level_anchor) if self._level_anchor else None,
                "calc_prev": dict(self._level_anchor_prev) if self._level_anchor_prev else None,
                "held_age_secs": held_age,                           # how old the held levels are (0 on re-anchor)
                "hold_secs": st.freshness.hold_min_secs,             # the fixed re-anchor interval (30 min)
            }
            self._nifty_chain = self._build_chain(snap, br.atm_strike, step)
            self._nifty_band_inputs = (round_ts, snap, br.atm_strike, basis, mode, step)
            return {"band": nifty_band, "abrupt": bm.abrupt_flag, "signal_weight": bm.signal_weight,
                    "d_basis": bm.d_basis, "abrupt_dir": bm.abrupt_dir}
        return {}

    def process_round(self, round_ts: int, snapshots: dict[str, MarketSnapshot]) -> dict:
        # Real calculation + tape recording start at calc_start (09:20); all pre-open
        # frames (~08:19 onward) are skipped entirely — nothing computed or recorded before it.
        if not hhmm_reached(round_ts, self.calc_start):
            return self.latest_state
        # NIFTY is the sole execution instrument — a round without it is a feed gap, not a tradeable
        # round. Record it and skip (downstream is None-guarded, but a NIFTY-less round must not be
        # silently half-processed). Keeps the cockpit clock advancing so a gap != a hang.
        if snapshots.get("NIFTY") is None:
            # NIFTY feed gap: the held levels/cockpit are now untrustworthy -> flag stale so the
            # dashboard dims them, and EDGE-LATCH the alert so it fires once per gap episode (not
            # 4x/sec). The latch clears on the next round that DOES carry NIFTY (below).
            self._levels_stale = True
            if not self._nifty_gap_on:
                self._emit_event("FEED_GAP", {"instrument": "NIFTY", "stage": "round_missing_nifty"}, ts_ms=round_ts)
                self._nifty_gap_on = True
            self.latest_state = {**self.latest_state, "round_ts": round_ts,
                                 "events": list(self._recent_events), "levels_stale": True}
            return self.latest_state
        self._nifty_gap_on = False                  # NIFTY present again -> a future gap re-alerts
        signals: dict[str, ContinuationSignal] = {}
        nifty_band: TriggerBand | None = None
        nifty_snap = snapshots.get("NIFTY")
        instruments_view: dict = {}

        prev_bias = self.decision._bias_ewma.value or 0.0
        nifty_abrupt = False
        nifty_signal_weight = 1.0
        nifty_d_basis = 0.0
        nifty_abrupt_dir = 0

        # Deterministic instrument order so raw_bias float-sum order is identical
        # between a live record and any replay (both iterate sorted) — makes the
        # recorded and replayed decision_tape byte-identical, not just replay-replay.
        for inst in sorted(snapshots):
            snap = snapshots[inst]
            st = self.states.get(inst)
            if st is None:
                continue
            # CRITICAL ISOLATION: one bad tick on ONE instrument must NEVER end the trading day.
            # The per-instrument work runs inside try/except; a throw degrades that instrument to a
            # NEUTRAL signal + an ANOMALY and the round continues (council: int(round_to(NaN)) crash).
            try:
                res = self._process_instrument(inst, snap, st, round_ts, signals, instruments_view)
            except Exception as _exc:
                if self._basis_gap.get(inst) != "INSTRUMENT_ERROR":   # alert once per error episode
                    self._emit_event("ANOMALY", {"kind": "INSTRUMENT_ERROR", "instrument": inst,
                                                "error": type(_exc).__name__,
                                                "detail": str(_exc)[:160]}, ts_ms=round_ts)
                    self._basis_gap[inst] = "INSTRUMENT_ERROR"
                signals[inst] = ContinuationSignal("NEUTRAL", 0, 0.0, False, False, False, 0.0, None, 0.0)
                continue
            if res:                                  # NIFTY accumulators for the decision section
                nifty_band = res["band"]
                nifty_abrupt = res["abrupt"]
                nifty_signal_weight = res["signal_weight"]
                nifty_d_basis = res["d_basis"]
                nifty_abrupt_dir = res["abrupt_dir"]

        # ---- universe completeness (operator: never silently drop an instrument) ----------
        # A configured instrument whose snapshot/ATM-quote gapped this round must NOT vanish from
        # the cockpit — it carries its last-known view flagged `stale`; one never yet seen renders
        # an explicit N/A row (the dashboard's null-level path). Fixes the 21-of-24 silent drop
        # (KOTAKBANK / BANKBARODA / FEDERALBNK) the council flagged CRITICAL.
        for inst in self.states:
            if inst in instruments_view:
                self._inst_last[inst] = instruments_view[inst]
            elif inst in self._inst_last:
                instruments_view[inst] = {**self._inst_last[inst], "stale": True}
            else:
                st0 = self.states.get(inst)
                instruments_view[inst] = {
                    "spot": None, "delta": 0.0, "atm": None, "future": None, "basis": None,
                    "basis_mode": None, "upper": None, "lower": None, "dist_up": None,
                    "dist_dn": None, "breached": None, "breach_ts": None, "heat": 0.0,
                    "state": "N/A", "dir": 0,
                    "strength": 0.0, "max_oi_ce": None, "max_oi_pe": None, "vol_ratio": 0.0,
                    "vix": None, "weight": 0.0, "is_index": bool(st0.is_index) if st0 else False,
                    "freshness_age_secs": None, "stale": True,
                }

        # ---- §5.6 decision (the gate) -------------------------------------
        # An ABRUPT basis move warns the prevailing intraday direction may be
        # turning (§5.6), so it freezes new entries WHILE a bias exists — but only
        # while the basis signal still carries weight (§5.5 time-weighting): after
        # ~13:15 the decaying basis_signal_weight drops below the floor and a late,
        # convergence-driven abrupt no longer freezes.
        # §5.6: a reversal warning is an abrupt NIFTY basis move that CONTRADICTS the prevailing
        # bias — not any abrupt move while a bias merely exists. The direction test (abrupt_dir
        # opposes sign(bias)) is what makes the name true; without it a WITH-bias continuation move
        # wrongly froze entries and mislabeled the decision_tape/cockpit badge (council HIGH).
        abrupt_against_bias = self._is_reversal(
            nifty_abrupt, nifty_abrupt_dir, prev_bias,
            nifty_signal_weight, self.reversal_weight_floor)
        # REVERSAL_WATCH (cockpit strip): fire ONLY on a genuine reversal — an abrupt NIFTY basis move
        # AGAINST the prevailing bias with enough weight (the same condition the decision gate uses).
        # Edge-triggered (fires ONCE when the reversal starts, re-arms when it clears) — no wall-clock
        # timer; a fresh genuine reversal prints the moment it happens.
        if abrupt_against_bias:
            if not self._reversal_on.get("NIFTY"):
                self._emit_event("REVERSAL_WATCH", {"instrument": "NIFTY", "d_basis": nifty_d_basis,
                                                    "dir": nifty_abrupt_dir}, ts_ms=round_ts)
                self._reversal_on["NIFTY"] = True
        else:
            self._reversal_on["NIFTY"] = False
        expiry_gate_ok = self._expiry_gate_ok()
        is_caution = hhmm_reached(round_ts, self.caution_after)
        if is_caution and not self._caution_emitted:
            self._emit_event("ANOMALY", {"kind": "EXECUTION_CAUTION_WINDOW",
                                        "after": self.caution_after,
                                        "note": "post-2PM: size down + tighten exits (§8.3)"},
                            ts_ms=round_ts)
            self._caution_emitted = True
        # Cross-instrument CONTEXT (bias / per-instrument states) — now ADVISORY
        # (it is the advance "scream", NOT a gate that delays the entry).
        dr = self.decision.evaluate(
            round_ts, signals, abrupt_against_bias=abrupt_against_bias,
            expiry_gate_ok=expiry_gate_ok, routing_mode=self.routing_mode,
            bias_threshold=self.bias_threshold, bias_threshold_lead=self.bias_threshold_lead,
            position_active=self.executor.position_active,
        )

        # ---- ENTRY: ANTICIPATE the breach (operator rule) -----------------
        # Fire when NIFTY comes within proximity_pts of a HELD level, in that
        # direction, BEFORE it breaches — so we buy the option cheap ahead of the
        # gamma explosion. Enter on EVERY such approach; the cross-instrument
        # confluence is SCREAMED + LOGGED, never used to delay/block.
        # Trades only in [trade_start (09:21), flatten_before): we calculate/record from 09:20
        # but DO NOT take a trade until trade_start (operator rule).
        in_session = (hhmm_reached(round_ts, self.trade_start)
                      and not hhmm_reached(round_ts, self.entry_cutoff))
        entry = self._approach_entry(nifty_band, nifty_snap, signals, dr) if in_session else None
        # POST-STOP COOLDOWN (operator rule): after a hard-stop (SL_HIT) loss, take NO new trade for
        # post_stop_cooldown_secs. This breaks the same-strike re-entry death-spiral (a stop, then an
        # instant re-buy of the same level while spot has not moved). It DELIBERATELY relaxes the
        # "enter on EVERY approach" rule, by operator decision.
        secs_since_stop = round_ts - self._last_stop_ms
        in_stop_cooldown = secs_since_stop < self.post_stop_cooldown_ms
        # POST-PROFIT COOLDOWN (operator rule, SILENT): after a PROFITABLE exit, wait
        # post_profit_cooldown_secs before the next trade — NO event, NO cockpit banner. Fresh levels
        # are recomputed right after the profit (post-exit recompute) AND again the moment this window
        # ENDS, so trading resumes on a current band.
        in_profit_cooldown = (round_ts - self._last_profit_ms) < self.post_profit_cooldown_ms
        if self._profit_cooldown_active and not in_profit_cooldown:
            self._recompute_nifty_band(round_ts, nifty_band, trigger="post_cooldown")
        self._profit_cooldown_active = in_profit_cooldown
        # Enter on every approach EXCEPT during a cooldown. The opposite-side pull is SCREAMED +
        # LOGGED via the confluence verdict, but it NEVER blocks the entry.
        fire = (entry is not None and expiry_gate_ok and nifty_band is not None
                and nifty_snap is not None and not self.executor.position_active
                and not in_stop_cooldown and not in_profit_cooldown)
        # decision_tape (a BINDING audit artifact, §9) is written AFTER the action outcome is
        # known, so it can never show FIRE while order_tape shows REJECT for the same round.
        self._entry_block = None          # this round's entry outcome (for the scream): None|ENTERED|reject reason
        if fire:
            decision_word, reason = ("FIRE_UP" if entry["direction"] == "UP" else "FIRE_DOWN"), Reason.APPROACH_ENTRY
            conf = entry["confluence"]
            self._emit_event("APPROACH_ALERT", {                       # the advance SCREAM
                "direction": entry["direction"], "level_side": entry["side"],
                "level": round(entry["level"], 2), "spot": round(nifty_snap.spot, 2),
                "dist_pts": round(entry["dist"], 2), "verdict": conf["verdict"],
                "confidence": conf["confidence"], "same_side": conf["same_side"],
                "opp_side": conf["opp_side"], "conflicted": conf["conflicted"],
                "buy": f"NIFTY {nifty_band.atm_strike} {'CE' if entry['direction']=='UP' else 'PE'}",
            }, ts_ms=round_ts)
            # signal_tape is written AFTER enter() returns, gated on a real ENTRY (below) — so a
            # rejected/unsized anticipation never leaves a phantom FIRE row that order_tape contradicts.
            order_rows = self.executor.enter(
                round_ts, entry["direction"], nifty_snap, nifty_band,
                conviction=abs(conf["confidence"]), threshold=self.bias_threshold,
                channels=conf["same_side"], is_expiry_day=self.expiry.is_expiry_day,
                expiry_iso=self.expiry.expiry_date.isoformat(),
                step=self.states["NIFTY"].step,
            )
            self._emit_orders(order_rows, confluence=conf)
            _r0 = order_rows[0] if order_rows else None
            self._entry_block = ("ENTERED" if (_r0 and _r0["action"] == "ENTRY")
                                 else (_r0.get("exit_reason") if _r0 else None))
            if _r0 and _r0["action"] == "ENTRY":
                self.tape.append("signal_tape", self._approach_signal_row(round_ts, entry, conf))
                self._position_dir = entry["direction"]
                self._last_confluence = conf
                # operator rule (d): levels are NOT recomputed at entry.
            elif _r0 and _r0["action"] == "REJECT":        # entry FIRED but the order was rejected
                decision_word, reason = "HOLD", (_r0.get("exit_reason") or Reason.NO_APPROACH)
                self._emit_event("ENTRY_REJECTED", {        # audit WHY an anticipated entry didn't fire
                    "reason": _r0.get("exit_reason"), "direction": entry["direction"],
                    "level_side": entry["side"], "level": round(entry["level"], 2),
                    "spot": round(nifty_snap.spot, 2), "dist_pts": round(entry["dist"], 2),
                    "verdict": conf.get("verdict"),
                }, ts_ms=round_ts)
            else:                                          # no rows at all (defensive)
                decision_word, reason = "HOLD", Reason.NO_APPROACH
        elif self.executor.position_active:
            decision_word, reason = "HOLD", Reason.POSITION_ACTIVE
            if nifty_band is not None and nifty_snap is not None:
                _pos = self.executor.position
                if _pos is not None and nifty_snap.quote(_pos.strike, _pos.right) is None:
                    self._emit_event("FEED_GAP", {"instrument": "NIFTY", "strike": _pos.strike,
                                                 "right": _pos.right, "stage": "manage_quote"}, ts_ms=round_ts)
                order_rows = self.executor.manage(round_ts, nifty_snap)
                self._emit_orders(order_rows)
                for _xr in order_rows:                 # audit a LIVE exit that the broker rejected
                    if _xr["action"] == "REJECT" and _xr.get("exit_reason") == "ORDER_PLACEMENT_FAILED":
                        self._emit_event("EXIT_REJECTED", {
                            "strike": _xr["strike"], "right": _xr["right"],
                            "reason": _xr["exit_reason"]}, ts_ms=round_ts)
                    if _xr["action"] == "EXIT" and _xr.get("exit_reason") == "SL_HIT":
                        # hard-stop loss -> arm the post-stop cooldown (no new trade for N secs)
                        self._last_stop_ms = round_ts
                        self._emit_event("ANOMALY", {"kind": "POST_STOP_COOLDOWN",
                                                     "cooldown_secs": self.post_stop_cooldown_ms // 1000,
                                                     "strike": _xr["strike"], "right": _xr["right"]},
                                         ts_ms=round_ts)
                    elif _xr["action"] == "EXIT" and _xr.get("pnl_realized", 0.0) > 0:
                        # PROFITABLE exit -> arm the SILENT post-profit cooldown (no event, no banner).
                        self._last_profit_ms = round_ts
                if not self.executor.position_active:
                    self._position_dir = None
                    self._last_confluence = None
                    self._recompute_nifty_band(round_ts, nifty_band)     # recompute levels after booking out
        elif entry is not None and in_stop_cooldown:
            # an approach would have fired, but we are inside the post-stop cooldown -> HOLD + show why.
            _left = max(0, round((self.post_stop_cooldown_ms - secs_since_stop) / 1000))
            self._entry_block = f"POST-STOP COOLDOWN {_left}s"
            decision_word, reason = "HOLD", Reason.POST_STOP_COOLDOWN
        elif entry is not None and in_profit_cooldown:
            # SILENT post-profit cooldown -> HOLD with NO cockpit banner and NO event; the reason is
            # recorded only in the binding decision_tape for audit. (operator: "wait silently".)
            decision_word, reason = "HOLD", Reason.POST_PROFIT_COOLDOWN
        elif entry is not None and not expiry_gate_ok:
            decision_word, reason = "HOLD", Reason.EXPIRY_GATE_BLOCKED
        else:
            decision_word, reason = "HOLD", Reason.NO_APPROACH

        self.tape.append("decision_tape", self._decision_row(round_ts, dr, decision_word, reason))
        # The authoritative NIFTY decision (what actually fired/was rejected) — surfaced to the
        # cockpit badge so the dashboard matches decision_tape, not the dead DecisionMaker HOLD.
        self._last_decision = {"decision": decision_word, "reason": reason}

        # ---- dashboard view ------------------------------------------------
        alarm = self._compute_alarm(round_ts, nifty_band, nifty_snap, signals, dr)
        self._update_view(round_ts, instruments_view, dr, alarm)
        return self.latest_state

    def _record_anchor(self, ts, band, trigger):
        """Snapshot the NIFTY level calc (time + ITM inputs + levels) for the dashboard,
        shifting the current anchor into 'previous'."""
        if band is None or band.upper_level is None or band.lower_level is None:
            return
        cur = {
            "ts": int(ts), "trigger": trigger,
            "upper": round(band.upper_level, 2), "lower": round(band.lower_level, 2),
            "atm": band.atm_strike,
            "k_ce": band.k_ce, "vwap_ce": round(band.vwap_ce, 2) if band.vwap_ce is not None else None,
            "k_pe": band.k_pe, "vwap_pe": round(band.vwap_pe, 2) if band.vwap_pe is not None else None,
            "basis": round(band.basis, 2), "basis_mode": band.basis_mode,
        }
        self._level_anchor_prev = self._level_anchor
        self._level_anchor = cur
        self._level_history.append(cur)              # full log of every recompute (time + inputs)

    def seed_from_prev_close(self, snap, ts_ms):
        """(operator rule a) Seed PRE-OPEN U/L levels from the previous day's close — its spot
        + nearest-ITM CE/PE — so levels exist pre-open. Held until the 09:20 intraday calc."""
        if snap is None:
            return
        st = self.states.get("NIFTY")
        if st is None:
            return
        step = self.cfg.strike_step("NIFTY")
        br = compute_basis(snap, step, self._basis_mode_for("NIFTY", st.is_index))
        if not br.ok:
            return
        band = compute_band(
            snap, br.atm_strike, br.basis, br.basis_mode, step,
            pad_floor=float(self.cfg.get("trigger", "pad_floor", default=0.10)),
            level_round_step=float(self.cfg.get("trigger", "level_round_step", default=5)),
            itm_depth_strikes=int(self.cfg.get("trigger", "itm_depth_strikes", default=1)),
        )
        st.band = band
        st.freshness.mark_recomputed(ts_ms)        # so the first intraday round (09:20) re-anchors
        self._nifty_band_inputs = (ts_ms, snap, br.atm_strike, br.basis, br.basis_mode, step)
        self._record_anchor(ts_ms, band, "prev_close_seed")
        self.tape.append("level_tape", self._level_row(
            ts_ms, "NIFTY", band, locate_pin(snap, br.future, step), "prev_close_seed", 0.0))

    def _recompute_nifty_band(self, ts, fallback_band, trigger="post_exit"):
        """Recompute NIFTY's U/L levels NOW from the nearest ITM VWAPs — re-anchor immediately
        AFTER booking out, and again when a post-profit cooldown ends (operator rule)."""
        if self._nifty_band_inputs is None:
            return
        stamp_ts, snap, atm, basis, mode, step = self._nifty_band_inputs
        if stamp_ts != ts:                          # inputs are from a prior round (NIFTY fed-gapped
            self._levels_stale = True               # this round) -> recomputing would anchor STALE data
            self.states["NIFTY"].freshness.mark_attempt(ts)   # engage the 30s short-retry, don't wait 30 min
            self._emit_event("FEED_GAP", {"instrument": "NIFTY", "stage": "post_exit_band",
                                         "reason": "STALE_INPUTS"}, ts_ms=ts)
            return
        band = compute_band(
            snap, atm, basis, mode, step,
            pad_floor=float(self.cfg.get("trigger", "pad_floor", default=0.10)),
            level_round_step=float(self.cfg.get("trigger", "level_round_step", default=5)),
            itm_depth_strikes=int(self.cfg.get("trigger", "itm_depth_strikes", default=1)),
        )
        if not band.ok:                             # failed band -> keep the held one, do NOT arm
            self._levels_stale = True               # held U/L levels are now stale -> flag the cockpit
            self.states["NIFTY"].freshness.mark_attempt(ts)   # engage the 30s short-retry, don't wait 30 min
            self._emit_event("FEED_GAP", {"instrument": "NIFTY", "stage": "post_exit_band",
                                         "reason": band.reason}, ts_ms=ts)
            return
        st = self.states["NIFTY"]
        st.band = band
        st.freshness.mark_recomputed(ts)            # hold; next interval re-anchor is 30 min out
        self._levels_stale = False                  # fresh re-anchor -> levels trustworthy again
        self._record_anchor(ts, band, trigger)
        self.tape.append("level_tape", self._level_row(
            ts, "NIFTY", band, locate_pin(snap, basis + snap.spot, step), trigger, 0.0))

    # ---- run loop ----------------------------------------------------------
    def run(self, source, heartbeat=False):
        # (operator rule a) seed pre-open levels from the previous day's close — LOUD on failure/stale
        # so a silent no-seed (which causes a late 09:20 calc) can never hide again.
        # Wrapped: seed_from_prev_close runs compute_basis/compute_band on the seed, OUTSIDE the round
        # loop's try/except below. A bad seed (e.g. a non-finite value) must NOT crash startup before
        # the session begins — fall through and let the 09:20 calc anchor levels.
        try:
            if hasattr(source, "prev_close_snapshot"):
                seed = source.prev_close_snapshot()
                src_desc = getattr(source, "_seed_source", None)
                if seed is not None:
                    self.seed_from_prev_close(seed, seed.ts_ms)
                    import sys
                    print(f"  vajra · pre-open seed from {src_desc}", file=sys.stderr, flush=True)
                    if src_desc and "STALE" in src_desc:        # used old recorded data, not a real prev-day
                        self._emit_event("ANOMALY", {"kind": "STALE_PREV_CLOSE_SEED", "source": src_desc},
                                         ts_ms=seed.ts_ms)
                else:                                            # NO seed at all -> CRITICAL, levels unseeded
                    import sys
                    print("  vajra · CRITICAL: NO prev-close seed — pre-open levels UNSEEDED; first calc at 09:20",
                          file=sys.stderr, flush=True)
                    self._emit_event("SESSION_ERROR", {"stage": "prev_close_seed", "severity": "CRITICAL",
                                     "reason": "no prior-day data; pre-open levels unseeded"}, ts_ms=None)
        except Exception as _seed_exc:                       # a bad seed must never kill the run before it starts
            import sys
            print(f"  vajra · seed FAILED ({type(_seed_exc).__name__}: {str(_seed_exc)[:120]}) — "
                  f"continuing; levels anchor at 09:20", file=sys.stderr, flush=True)
            self._emit_event("SESSION_ERROR", {"stage": "prev_close_seed", "severity": "HIGH",
                             "reason": f"seed error: {type(_seed_exc).__name__}"}, ts_ms=None)
        last_round = None
        last_good = None        # last round that carried NIFTY — used to flatten cleanly at finalize
        _hb = 0
        try:
            for round_ts, snapshots in source.rounds():
                if self._stop.is_set():
                    break
                self.process_round(round_ts, snapshots)
                last_round = (round_ts, snapshots)
                if snapshots.get("NIFTY") is not None:
                    last_good = (round_ts, snapshots)
                _hb += 1
                if heartbeat and _hb % 30 == 0:      # terminal liveness for an attended live run (stderr only)
                    import sys
                    nh = self.latest_state.get("nifty") or {}
                    am = self.latest_state.get("arming") or {}
                    print(f"  vajra · {len(snapshots)} instr · NIFTY {nh.get('spot')} · {am.get('state')}"
                          f" · trades {((self.latest_state.get('trades_summary') or {}).get('closed'))}"
                          f" · events {len(self._recent_events)}", file=sys.stderr, flush=True)
        except Exception as e:                  # a mid-session feed/engine crash must STILL flatten + shut down
            self._emit_event("SESSION_ERROR", {"stage": "run_loop", "reason": repr(e)},
                             ts_ms=(last_round[0] if last_round else None))
        finally:
            fin = last_good or last_round        # prefer a NIFTY-bearing round so 15:25 flatten can fill
            if fin is not None:
                self.finalize(*fin)

    def stop(self):
        self._stop.set()

    def finalize(self, round_ts: int, snapshots: dict[str, MarketSnapshot]):
        nifty_snap = snapshots.get("NIFTY")
        if nifty_snap is not None:
            self._emit_orders(self.executor.force_flatten(round_ts, nifty_snap))
        self._emit_event("SHUTDOWN", {"reason": "session_end"}, ts_ms=round_ts)
        self.tape.flush()

    # ---- row builders ------------------------------------------------------
    def _tick_row(self, ts, snap: MarketSnapshot, br) -> dict:
        strikes = [{
            "strike": q.strike, "right": q.right, "ltp": q.ltp, "vwap": q.vwap,
            "vwap_source": q.vwap_source, "volume": q.volume, "oi": q.oi,
            "bid": q.bid, "ask": q.ask,
        } for q in snap.all_strikes_sorted()]
        return {
            "ts": ts, "instrument": snap.instrument, "spot": snap.spot,
            "atm_strike": br.atm_strike, "future": br.future, "basis": br.basis,
            "basis_mode": br.basis_mode, "vix": snap.vix, "strikes": strikes,
        }

    def _level_row(self, ts, inst, band: TriggerBand, pin, trigger, age) -> dict:
        return {
            "ts": ts, "instrument": inst, "atm_strike": band.atm_strike,
            "max_oi_ce": pin.max_oi_ce if pin.max_oi_ce is not None else 0,
            "max_oi_pe": pin.max_oi_pe if pin.max_oi_pe is not None else 0,
            "k_ce": band.k_ce, "vwap_ce": band.vwap_ce or 0.0,
            "raw_upper": band.raw_upper or 0.0, "upper_level": band.upper_level or 0.0,
            "k_pe": band.k_pe, "vwap_pe": band.vwap_pe or 0.0,
            "raw_lower": band.raw_lower or 0.0, "lower_level": band.lower_level or 0.0,
            "basis": band.basis, "basis_mode": band.basis_mode, "pad": band.pad,
            "itm_depth": band.itm_depth, "round_to": band.round_to_step,
            "recalc_trigger": trigger, "freshness_age_secs": age,
        }

    def _decision_row(self, ts, dr, decision=None, reason=None) -> dict:
        return {
            "ts": ts, "instruments": dr.instruments_vector, "raw_bias": dr.raw_bias,
            "bias_ewma": dr.bias_ewma, "bias_threshold": dr.bias_threshold,
            "routing_mode": self.routing_mode, "divergence_flag": dr.divergence_flag,
            "reversal_freeze_flag": dr.reversal_freeze_flag,
            "expiry_gate_flag": dr.expiry_gate_flag,
            "decision": decision if decision is not None else dr.decision,
            "reason_code": reason if reason is not None else dr.reason_code,
        }

    def _emit_orders(self, rows, confluence=None):
        """Write order rows to order_tape AND append to the dashboard blotter (with the
        cross-instrument confluence that armed the trade)."""
        for row in rows:
            self.tape.append("order_tape", row)
            rec = {
                "ts": row["ts"], "action": row["action"], "right": row["right"],
                "strike": row["strike"], "qty": row["qty"], "fill": row["fill_price"],
                "slippage": row["slippage"], "pnl": row["pnl_realized"],
                "reason": row["exit_reason"], "live": row["live_orders_flag"],
            }
            src = confluence if (row["action"] == "ENTRY" and confluence) else self._last_confluence
            if src:
                rec["verdict"] = src.get("verdict")
                rec["same_side"] = src.get("same_side", [])
                rec["opp_side"] = src.get("opp_side", [])
                rec["conflicted"] = src.get("conflicted", False)
            self.trades_log.append(rec)

            # ROUND-TRIP journal (one row per trade): entry + exit together (#3).
            if row["action"] == "ENTRY":
                c = confluence or {}
                self._open_trade = {
                    "entry_ts": row["ts"], "exit_ts": None,
                    "direction": "UP" if row["right"] == "CE" else "DOWN", "right": row["right"],
                    "strike": row["strike"], "qty": row["qty"], "lots": row["qty"] // self.executor.lot_size,
                    "entry_price": round(row["fill_price"], 2), "exit_price": None,
                    "pnl": 0.0, "pnl_pct": 0.0, "exit_reason": None, "status": "OPEN",
                    "verdict": c.get("verdict"), "same_side": c.get("same_side", []),
                    "opp_side": c.get("opp_side", []), "conflicted": c.get("conflicted", False),
                }
            elif row["action"] == "EXIT" and self._open_trade is not None:
                t = self._open_trade
                t["exit_ts"] = row["ts"]; t["exit_price"] = round(row["fill_price"], 2)
                t["pnl"] = round(row["pnl_realized"], 2)
                # % derived from the canonical realized P&L (slippage/qty-aware) so it can never
                # disagree with the rupee column shown beside it on the blotter.
                t["pnl_pct"] = (round(row["pnl_realized"] / (t["entry_price"] * t["qty"]) * 100, 1)
                                if t["entry_price"] and t["qty"] else 0.0)
                t["exit_reason"] = row["exit_reason"]; t["status"] = "CLOSED"
                self.journal.append(t)
                self._open_trade = None

    # ---- ANTICIPATORY ENTRY (operator rule) --------------------------------
    def _approach_entry(self, band, snap, signals, dr):
        """Fire when NIFTY reaches within proximity_pts of a HELD level OR breaks through it.
        dist = level - spot for UP (>=0 approaching, <0 already breached); a clean break that
        gaps past the level in one frame is caught here too. NO arming latch — the one-position
        rule is what prevents re-entry, so a held breach is never silent."""
        if band is None or snap is None or band.upper_level is None or band.lower_level is None:
            return None
        spot, prox = snap.spot, self.entry_proximity_pts
        ul, ll = band.upper_level, band.lower_level
        # NO arming latch. While we are FLAT, a live approach/breach ALWAYS yields an entry
        # signal — the one-position rule (not position_active) is what prevents re-entry, so a
        # held breach is NEVER silent: enter, hold, exit, and on the next flat breached round
        # enter again. (operator: "enter on EVERY breach".)
        dist_up = ul - spot                      # >=0: below the upper (approaching) ; <0: BREACHED up
        dist_dn = spot - ll                      # >=0: above the lower (approaching) ; <0: BREACHED down
        up_zone = spot >= ul - prox              # within prox below, AT, or ABOVE the upper level
        dn_zone = spot <= ll + prox              # within prox above, AT, or BELOW the lower level
        if up_zone and (not dn_zone or dist_up <= dist_dn):
            d, side, dist, level = "UP", "UPPER", dist_up, ul
        elif dn_zone:
            d, side, dist, level = "DOWN", "LOWER", dist_dn, ll
        else:
            return None
        return {"direction": d, "side": side, "dist": dist, "level": level,
                "breached": dist < 0, "confluence": self._confluence(signals, d, dr)}

    def _confluence(self, signals, direction, dr):
        """The advance cross-instrument read: which instruments are breaching/approaching
        the SAME side as our trade vs the OPPOSITE side, weighted by importance."""
        want = 1 if direction == "UP" else -1
        same, opp = [], []
        same_pull = opp_pull = 0.0
        absolute_net_pull = 0.0                       # +ve = bloc pulling UP, -ve = DOWN (direction-INDEPENDENT)
        pulls_by_instrument: dict = {}
        for inst, sig in sorted(signals.items()):
            if inst == "NIFTY" or sig.dir == 0 or sig.state == "NEUTRAL":
                continue
            pull = self.decision.applied_weight(inst) * sig.strength
            pulls_by_instrument[inst] = round(pull, 4)   # the weighted voice of each instrument
            absolute_net_pull += pull * sig.dir          # signed by the instrument's OWN direction
            if sig.dir == want:
                same.append(inst); same_pull += pull
            else:
                opp.append(inst); opp_pull += pull
        same.sort(); opp.sort()
        confidence = abs(dr.bias_ewma) if _sign(dr.bias_ewma) == want else -abs(dr.bias_ewma)
        conflicted = bool(same) and bool(opp)
        # WEIGHT-AWARE verdict (spec 2.7/5.6 — a weighted chorus, not a head-count): a single
        # heavyweight bloc (e.g. BANKNIFTY) reads STRONG, while several featherweight stocks do not.
        net_pull = same_pull - opp_pull
        verdict = ("CONFLICTED" if conflicted else
                   "STRONG" if (same_pull >= self.strong_pull or len(same) >= 3) else
                   "MILD" if same else "LONE")
        return {"same_side": same, "opp_side": opp, "confidence": round(confidence, 3),
                "conflicted": conflicted, "verdict": verdict,
                "same_pull": round(same_pull, 4), "opp_pull": round(opp_pull, 4),
                "net_pull": round(net_pull, 4),                       # RELATIVE to our trade direction (gating only)
                "absolute_net_pull": round(absolute_net_pull, 4),    # ABSOLUTE UP(+)/DOWN(-) bloc lean (panel label)
                "pulls_by_instrument": pulls_by_instrument}

    def _approach_signal_row(self, ts, entry, conf) -> dict:
        return {
            "ts": int(ts), "direction": entry["direction"], "conviction": float(conf["confidence"]),
            "nifty_level_crossed": float(entry["level"]),
            "continuation_confirmed": False,         # anticipatory — we do NOT wait for the breach
            "confirm_secs_elapsed": 0.0,
            "channels_in_agreement": list(conf["same_side"]),
            "routing_mode": self.routing_mode, "lead_mode_flag": False,
        }

    def _compute_alarm(self, ts, band, snap, signals, dr):
        """The advance SCREAM: NIFTY about to breach which level, and the cross-instrument
        confluence telling you whether it likely will or won't."""
        pos = self.executor.position
        in_trade = self.executor.position_active
        prox = self.entry_proximity_pts
        direction = side = level = None
        dist = None
        triggered = False
        if band is not None and snap is not None and band.upper_level is not None and band.lower_level is not None:
            du, dl = band.upper_level - snap.spot, snap.spot - band.lower_level   # <0 == BREACHED that side
            up_zone = snap.spot >= band.upper_level - prox    # within prox below, AT, or ABOVE the upper
            dn_zone = snap.spot <= band.lower_level + prox     # within prox above, AT, or BELOW the lower
            triggered = up_zone or dn_zone
            if up_zone and (not dn_zone or abs(du) <= abs(dl)):
                direction, side, dist, level = "UP", "UPPER", du, band.upper_level
            elif dn_zone:
                direction, side, dist, level = "DOWN", "LOWER", dl, band.lower_level
            else:                                              # between the levels — show the nearer one
                direction, side, dist, level = (("UP", "UPPER", du, band.upper_level) if du <= dl
                                                else ("DOWN", "LOWER", dl, band.lower_level))
        atm = self._nifty_head.get("atm")
        # While IN A TRADE, read the confluence RELATIVE TO THE HELD POSITION's direction — NOT the
        # nearest band level. Otherwise, when spot drifts toward the OPPOSITE level, same_side/opp_side
        # /net_pull invert against the trade and the panel says the bloc supports a position it opposes
        # (council: fix #6 was wrong-direction). Flat: use the approach/nearest-level direction.
        conf_dir = pos.direction if (in_trade and pos is not None) else direction
        conf = self._confluence(signals, conf_dir, dr) if conf_dir else {}
        target = None
        if in_trade:
            state = "IN_TRADE"
            # Show the LIVE cross-instrument read each round (computed above off current signals),
            # not the frozen entry-time snapshot — the entry-time confluence is still logged to the
            # tapes via self._last_confluence; the panel must reflect what the bloc is doing NOW.
            if not conf and self._last_confluence:
                conf = self._last_confluence            # only fall back when there is no live direction
            msg = f"IN TRADE {pos.direction} {pos.right} {pos.strike} — trailing the stop to book the move"
        elif triggered and atm is not None:
            right = "CE" if direction == "UP" else "PE"
            target = {"action": "BUY", "instrument": "NIFTY", "right": right,
                      "strike": int(atm), "label": f"BUY NIFTY {int(atm)} {right}"}
            ss = ", ".join(conf["same_side"]) or "-"
            opp = f"  vs OPPOSITE [{', '.join(conf['opp_side'])}]" if conf.get("opp_side") else ""
            # If we tried to enter this round but COULDN'T, say WHY out loud (never a silent breach).
            eb = self._entry_block
            if eb == "INSUFFICIENT_CAPITAL":
                why = f"  [NO TRADE: out of capital, Rs {self.executor.capital:,.0f} left]"
            elif eb == "PREMIUM_TOO_THIN":
                fl = self.executor.min_premium_expiry if self.expiry.is_expiry_day else self.executor.min_premium_nonexpiry
                why = f"  [NO TRADE: {right} premium below your Rs {fl:.0f} floor]"
            else:
                why = ""
            act = target['label'] if not why else f"BUY {right}"
            pulls = f" (pull {conf.get('net_pull', 0.0):+.2f}: +{conf.get('same_pull', 0.0):.2f}/-{conf.get('opp_pull', 0.0):.2f})"
            if dist < 0:                                       # already through the level
                state = "BREACHED"
                msg = (f"BREACHED {side} {level:.0f} by {abs(dist):.1f} pts -> {act}{why}  |  "
                       f"{conf['verdict']}{pulls}: same-side [{ss}]{opp}")
            else:
                state = "ABOUT_TO_BREACH"
                msg = (f"ABOUT TO BREACH {side} {level:.0f} ({dist:.1f} pts away) -> {act}{why}  |  "
                       f"{conf['verdict']}{pulls}: same-side [{ss}]{opp}")
        elif dist is not None and dist <= prox * 2.5:
            state = "WATCHING"
            msg = f"WATCHING — NIFTY {dist:.1f} pts from its {side} pin-risk level"
        else:
            state, msg = "STAND_BY", "STAND-BY — no NIFTY level in range; tracking the universe"
        return {"state": state, "lean": direction, "in_trade": in_trade,
                "message": msg, "target": target,
                "entry_block": self._entry_block,          # ENTERED | reject reason | None (for the cockpit badge)
                "dist_to_level": round(dist, 2) if dist is not None else None,
                "side": side, "proximity_pts": prox,
                "confluence": {"verdict": conf.get("verdict"), "same_side": conf.get("same_side", []),
                               "opp_side": conf.get("opp_side", []), "confidence": conf.get("confidence"),
                               "conflicted": conf.get("conflicted", False),
                               "same_pull": conf.get("same_pull", 0.0), "opp_pull": conf.get("opp_pull", 0.0),
                               "net_pull": conf.get("net_pull", 0.0),
                               "absolute_net_pull": conf.get("absolute_net_pull", 0.0),   # drives the NIFTY-LEAN label
                               "pulls_by_instrument": conf.get("pulls_by_instrument", {})}}

    def _capital_block(self, pos) -> dict:
        ex = self.executor
        cap = ex.capital                                   # account capital (self.capital += pnl on each close)
        deployed = pos.cost if (pos and pos.open) else 0.0
        unreal = (pos.last_premium - pos.entry_fill) * pos.qty_remaining if (pos and pos.open) else 0.0
        # self.capital is NOT decremented on entry (the all-in/one-position model adds pnl on close),
        # so the truly-LIQUID cash while a trade is open is capital - deployed. Reporting `cap` raw
        # double-counted the deployed amount (cash 100k AND deployed 100k). equity is unchanged:
        # (cap - deployed) + deployed + unrealized == cap + unrealized.
        liquid_cash = cap - deployed
        equity = cap + unreal
        start = ex.starting_capital
        return {
            "starting": round(start, 2), "cash": round(liquid_cash, 2), "unrealized": round(unreal, 2),
            "equity": round(equity, 2), "pnl": round(equity - start, 2),
            "pnl_pct": round(100.0 * (equity - start) / start, 2) if start else 0.0,
            "deployed": round(deployed, 2),
        }

    def _build_chain(self, snap, atm, step, n=6) -> list:
        """NIFTY option-chain ladder (ATM +/- n) for the dashboard."""
        rows = []
        for k in range(-n, n + 1):
            K = int(atm + k * step)
            ce, pe = snap.ce(K), snap.pe(K)
            rows.append({
                "strike": K, "is_atm": K == atm, "off": k,
                "ce_ltp": round(ce.ltp, 2) if ce else None, "ce_vwap": round(ce.vwap, 2) if ce else None,
                "ce_oi": ce.oi if ce else None, "ce_vol": ce.volume if ce else None,
                "ce_bid": round(ce.bid, 2) if ce else None, "ce_ask": round(ce.ask, 2) if ce else None,
                "pe_ltp": round(pe.ltp, 2) if pe else None, "pe_vwap": round(pe.vwap, 2) if pe else None,
                "pe_oi": pe.oi if pe else None, "pe_vol": pe.volume if pe else None,
                "pe_bid": round(pe.bid, 2) if pe else None, "pe_ask": round(pe.ask, 2) if pe else None,
            })
        return rows

    def _update_view(self, ts, instruments_view, dr, arming):
        pos = self.executor.position
        # round-trip journal: closed trades + the live open trade
        journal = list(self.journal)
        if self._open_trade is not None and pos is not None and pos.open:
            ot = dict(self._open_trade)
            ot["exit_price"] = round(pos.last_premium, 2)
            ot["pnl"] = round((pos.last_premium - ot["entry_price"]) * pos.qty_remaining, 2)
            # live % derived from the same unrealized rupee figure above (one consistent story).
            ot["pnl_pct"] = (round(ot["pnl"] / (ot["entry_price"] * pos.qty_remaining) * 100, 1)
                             if ot["entry_price"] and pos.qty_remaining else 0.0)
            journal.append(ot)
        closed = [t for t in self.journal]
        realized = round(sum(t["pnl"] for t in closed), 2)
        wins = sum(1 for t in closed if t["pnl"] > 0)
        losses = sum(1 for t in closed if t["pnl"] < 0)
        # session-health: win-rate, current W/L streak (+N wins / -N losses), avg win/avg loss
        win_rate = round(100.0 * wins / len(closed), 1) if closed else 0.0
        _w = [t["pnl"] for t in closed if t["pnl"] > 0]
        _l = [t["pnl"] for t in closed if t["pnl"] < 0]
        avg_win = round(sum(_w) / len(_w), 0) if _w else 0.0
        avg_loss = round(sum(_l) / len(_l), 0) if _l else 0.0
        streak = 0
        for t in reversed(closed):
            s = 1 if t["pnl"] > 0 else (-1 if t["pnl"] < 0 else 0)
            if s == 0 or (streak != 0 and (s > 0) != (streak > 0)):
                break
            streak += s

        # Burst board: every instrument ranked by how close it is to bursting
        # through a pin-risk level (breached first, then approaching, then by proximity).
        board = [{"instrument": k, "spot": v["spot"], "state": v["state"], "dir": v["dir"],
                  "dist_up": v["dist_up"], "dist_dn": v["dist_dn"], "heat": v["heat"],
                  "breached": v["breached"], "breach_ts": v.get("breach_ts"),
                  "weight": v["weight"], "strength": v["strength"],
                  "stale": bool(v.get("stale"))}
                 for k, v in instruments_view.items()]
        # stale (carried/N-A) instruments sink below every live one — a stale last-known heat must
        # not outrank a live instrument; they stay visible at the bottom flagged STALE.
        board.sort(key=lambda x: (x["stale"], -x["heat"], -(x["weight"] or 0), x["instrument"]))
        # Breach alerts: instruments that have ALREADY breached a level — LIVE only (never alarm on
        # a carried-forward stale breach).
        breach_alerts = [b for b in board if b["breached"] and not b["stale"]]
        # ordered by the MOST RECENT breach first (latest breach_ts at the top), heaviest as tiebreak.
        breach_alerts.sort(key=lambda x: (-(x.get("breach_ts") or 0), -(x["weight"] or 0), x["instrument"]))

        self.latest_state = {
            "round_ts": ts,
            "nifty": dict(self._nifty_head),
            "nifty_chain": list(self._nifty_chain),
            "arming": arming,
            "burst_board": board,
            "breach_alerts": breach_alerts,
            "events": list(self._recent_events),       # recent FEED_GAP / rejections / anomalies strip
            "levels_stale": self._levels_stale,        # held NIFTY U/L levels failed to re-anchor
            "level_history": self._level_history[-80:],  # full log of pin-risk recomputes (time + inputs)
            "instruments": instruments_view,
            "decision": {
                "decision": (self._last_decision or {}).get("decision", dr.decision),
                "reason": (self._last_decision or {}).get("reason", dr.reason_code),
                "bias_ewma": round(dr.bias_ewma, 4), "raw_bias": round(dr.raw_bias, 4),
                "conviction": round(dr.conviction, 4), "threshold": dr.bias_threshold,
                "routing_mode": self.routing_mode, "divergence": dr.divergence_flag,
                "reversal_freeze": dr.reversal_freeze_flag, "expiry_gate": dr.expiry_gate_flag,
                "channels": dr.channels_in_agreement, "lead": dr.lead_mode_flag,
            },
            "position": None if pos is None else {
                "open": pos.open, "direction": pos.direction, "right": pos.right,
                "strike": pos.strike, "lots": pos.lots, "qty_remaining": pos.qty_remaining,
                "qty_total": pos.qty_total, "entry_fill": round(pos.entry_fill, 2),
                "last_premium": round(pos.last_premium, 2), "peak_premium": round(pos.peak_premium, 2),
                "trail_floor": round(pos.trail_floor, 2), "trail_armed": pos.trail_armed,
                "cost": round(pos.cost, 2),
                "unrealized_pnl": round((pos.last_premium - pos.entry_fill) * pos.qty_remaining, 2),
                "realized_pnl": round(pos.realized_pnl, 2),
                # DISPLAY of the locked exit set (not a change to it): the threshold prices the
                # trader is being stopped against, so the cockpit can show distance-to-next-stop.
                "exit_plan": {
                    "hard_sl": round(pos.entry_fill * (1 - self.executor.hard_sl_pct), 2),
                    "trail_activate": round(pos.entry_fill * (1 + self.executor.trail_activate_pct), 2),
                    "min_profit": round(pos.entry_fill * (1 + self.executor.min_profit_pct), 2),
                },
            },
            "capital": self._capital_block(pos),
            "journal": journal[-80:],
            "trades_summary": {"trades_today": len(closed) + (1 if (self._open_trade and pos and pos.open) else 0),
                               "closed": len(closed), "wins": wins, "losses": losses, "realized_pnl": realized,
                               "win_rate_pct": win_rate, "streak": streak,
                               "avg_win": avg_win, "avg_loss": avg_loss},
            "session_date": self.expiry.session_date.isoformat(),
            "expiry": {
                "date": self.expiry.expiry_date.isoformat(),
                "basis_mode": self.expiry.basis_mode,
                "is_expiry_day": self.expiry.is_expiry_day,
                "is_monthly": self.expiry.is_monthly,
            },
            "live_orders": self.cfg.live_orders,
        }


__all__ = ["Orchestrator", "InstrumentState"]
