"""§5.3 Gamma-Trigger Level Engine — the panic band, from ITM VWAPs.

    PAD       = max(0.10, pad_floor)
    ROUND_TO  = level_round_step              # default 5
    ITM_DEPTH = itm_depth_strikes             # default 1

    K_CE       = ATM - ITM_DEPTH*step                       # ITM for a call (below spot)
    RAW_UPPER  = K_CE + roundto(VWAP(K_CE)*(1+PAD), ROUND_TO)
    UPPER_LEVEL= RAW_UPPER - BASIS                          # forward -> spot

    K_PE       = ATM + ITM_DEPTH*step                       # ITM for a put (above spot)
    RAW_LOWER  = K_PE - roundto(VWAP(K_PE)*(1+PAD), ROUND_TO)
    LOWER_LEVEL= RAW_LOWER - BASIS

Unified basis rule: LEVEL = RAW - BASIS for BOTH levels (premium>0 subtracts,
discount<0 adds).

Golden (premium 10, ATM 24100, step 50, VWAP_CE 75, VWAP_PE 95):
    K_CE=24050, RAW_UPPER=24050+round(82.5,5)=24135, UPPER=24135-10=24125
    K_PE=24150, RAW_LOWER=24150-round(104.5,5)=24045, LOWER=24045-10=24035

Why ITM VWAPs (keep in code, §5.3): deep-ITM price ~= intrinsic + thin extrinsic
=> a stable ~1:1 tracker of spot (high delta) => a clean breakeven line.  The thin
extrinsic bleeds via theta through the day, so the band compresses toward spot —
which is why §5.4 must recompute it.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..mathx import round_to
from ..marketdata import MarketSnapshot
from ..schema import Reason


@dataclass(frozen=True)
class TriggerBand:
    instrument: str
    atm_strike: int
    k_ce: int
    vwap_ce: float | None
    raw_upper: float | None
    upper_level: float | None
    k_pe: int
    vwap_pe: float | None
    raw_lower: float | None
    lower_level: float | None
    basis: float
    basis_mode: str
    pad: float
    itm_depth: int
    round_to_step: float
    ok: bool
    reason: str | None


def compute_band(
    snapshot: MarketSnapshot,
    atm_strike: int,
    basis: float,
    basis_mode: str,
    step: float,
    *,
    pad_floor: float = 0.10,
    level_round_step: float = 5,
    itm_depth_strikes: int = 1,
) -> TriggerBand:
    pad = max(0.10, pad_floor)
    depth = int(itm_depth_strikes)

    k_ce = int(atm_strike - depth * step)        # ITM call (strike below spot)
    k_pe = int(atm_strike + depth * step)        # ITM put  (strike above spot)

    ce = snapshot.ce(k_ce)
    pe = snapshot.pe(k_pe)

    if ce is None or pe is None:
        return TriggerBand(
            instrument=snapshot.instrument, atm_strike=atm_strike,
            k_ce=k_ce, vwap_ce=(ce.vwap if ce else None), raw_upper=None, upper_level=None,
            k_pe=k_pe, vwap_pe=(pe.vwap if pe else None), raw_lower=None, lower_level=None,
            basis=basis, basis_mode=basis_mode, pad=pad, itm_depth=depth,
            round_to_step=level_round_step, ok=False, reason=Reason.MISSING_VWAP,
        )

    vwap_ce = ce.vwap
    vwap_pe = pe.vwap

    raw_upper = k_ce + round_to(vwap_ce * (1.0 + pad), level_round_step)
    upper_level = raw_upper - basis

    raw_lower = k_pe - round_to(vwap_pe * (1.0 + pad), level_round_step)
    lower_level = raw_lower - basis

    return TriggerBand(
        instrument=snapshot.instrument, atm_strike=atm_strike,
        k_ce=k_ce, vwap_ce=vwap_ce, raw_upper=raw_upper, upper_level=upper_level,
        k_pe=k_pe, vwap_pe=vwap_pe, raw_lower=raw_lower, lower_level=lower_level,
        basis=basis, basis_mode=basis_mode, pad=pad, itm_depth=depth,
        round_to_step=level_round_step, ok=True, reason=None,
    )


__all__ = ["TriggerBand", "compute_band"]
