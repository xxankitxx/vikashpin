# VAJRA — Cross-Instrument Pin-Risk / Gamma-Explosion Engine

Expiry-day specialist for Indian index options. Tracks the **whole universe**
(NIFTY / BANKNIFTY / FINNIFTY + 10 heavyweight constituents) and computes, per
instrument, the **gamma-trigger band** and the **spot-to-future basis** in real
time; when cross-instrument evidence says a **gamma-explosive move** is starting,
it expresses the trade on **NIFTY options only**. Every tick, level, basis read,
decision and order is written to an append-only, replayable **tape**.

Built to `VAJRA_PIN_RISK_ENGINE_SPEC.md`. Fully **independent** of MYTHOS (no
cross-folder imports); the Breeze integration *patterns* are re-implemented here.
Runs on **localhost:8766** (MYTHOS owns 8765).

> **Binding proof = recorded live tape.** Synthetic data and unit tests guard the
> deterministic formulas/plumbing only; they are *not* proof of trading behaviour.
> The daily recorded session tape (`tapes/<date>/`) is what gets reviewed.

---

## Quick start

```bash
pip install -r requirements.txt

# completion gate (spec §11) — must be green before any session
python verify_vajra.py

# dev smoke on synthetic (NON-BINDING) data + dashboard on http://127.0.0.1:8766
python -m vajra.app --mode synthetic

# live session (records the binding tape); fill vajra/credentials.py first
# (API_KEY / API_SECRET / SESSION_KEY — same as MYTHOS; refresh SESSION_KEY daily)
./orchestrator.sh            #  or:  .\run_vajra.ps1   on Windows

# replay a recorded session deterministically (and perturb params to tune)
python replay.py --tape tapes/2026-06-16 --out tapes_replay --set trigger.pad_floor=0.15
```

Order placement is fully built but routed to **paper** until the operator flips
`execution.LIVE_ORDERS: true` in `vajra_config.yaml`.

---

## Architecture (spec section → module)

| Spec | Module | Role |
|---|---|---|
| §3 | `nifty_weights.csv`, `vajra/config.py` | universe + weights (refreshed from NSE factsheets; not hard-coded) |
| §4 | `vajra/breeze.py`, `vajra/feed.py` | self-contained Breeze wrapper (session/ws/**VIX ÷100 fix**) + feed (live/replay/synthetic) |
| §4.3 | `vajra/expiry.py` | Tuesday-weekly mapping, holiday→Monday shift, monthly→ACTUAL |
| §5.1 | `vajra/engine/basis_engine.py` | spot-to-future basis (IMPLIED parity / ACTUAL future) |
| §5.2 | `vajra/engine/pin_locator.py` | max-gamma ATM + OI magnets |
| §5.3 | `vajra/engine/trigger_engine.py` | ITM-VWAP gamma-trigger band (basis-adjusted) |
| §5.4 | `vajra/engine/freshness_engine.py` | scheduled + linger recompute, anti-goalpost guard |
| §5.5 | `vajra/engine/basis_monitor.py` | Δbasis EWMA, ABRUPT reversal-watch, time weighting |
| §5.6 | `vajra/engine/decision_maker.py` | stateful EWMA-decaying cross-instrument bias — **the gate** |
| §5.7 | `vajra/engine/continuation_validator.py` | breach + continuation, FALSE_BREAK, per-instrument state |
| §6 | `vajra/signal.py` | FIRE routing (CONFIRM / LEAD), NIFTY-only |
| §7 | `vajra/execution.py` | ATM/ITM directional buying, invalidation, fast-exit, partial scale-outs |
| §8 | `vajra/orchestrator.py`, `vajra/timeutil.py` | expiry-day gating, late-session/flatten behaviour |
| §9 | `vajra/tape.py`, `vajra/schema.py` | 7 append-only, ms-stamped, partitioned, replayable tapes |
| §11 | `verify_vajra.py` | completion gate (no-stub / tapes / golden / expiry / determinism / default-on) |
| §9/§11.5 | `replay.py` | deterministic re-run + parameter perturbation |

### The tapes (§9) — `tapes/<YYYY-MM-DD>/`
`tick_tape`, `level_tape`, `basis_tape`, `decision_tape`, `signal_tape`,
`order_tape` (parquet + crash-safe `.jsonl` sidecar) and `event_tape.jsonl`.
Every row carries `schema_version` and an int64 millisecond `ts`. The set is
sufficient to fully replay a session offline and re-derive every decision.

---

## Signal logic (§6)

`FIRE_NIFTY(direction)` requires **all**: (1) NIFTY's own **fresh** band breached,
(2) continuation confirmed on NIFTY, (3) `|BIAS_EWMA| ≥ bias_threshold` with
matching sign, (4) no reversal-watch freeze against direction, (5) expiry-day
gating satisfied. `CONFIRM` mode (default) makes NIFTY's own break mandatory;
`LEAD` mode (opt-in) lets an overwhelming financial-bloc chorus pre-fire, tagged
for separate evaluation.

## Calibration note (§12)

`decision.bias_threshold` / `bias_threshold_lead` are spec-marked
`<calibrate_on_tape>`. They ship as **explicit PROVISIONAL** values with
`thresholds_calibrated: false`; the engine reads them (never hard-codes them),
emits a `THRESHOLDS_PROVISIONAL` event at startup, and the active threshold rides
on every `decision_tape` row. Calibrate from recorded tape via `replay.py`, set
the values, flip the flag.

## Config

Single source of truth: `vajra_config.yaml` (all spec §12 defaults verbatim).
Weights: `nifty_weights.csv` (validated against the three NSE factsheets dated
2026-05-29; betas NIFTY 1.00 / BANK 1.13 / FIN 1.18).

## Tests

```bash
python verify_vajra.py     # the binding completion gate
pytest -q                  # unit mirrors (formulas, expiry, modules, determinism)
```
