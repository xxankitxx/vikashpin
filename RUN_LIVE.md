# VAJRA — LIVE RUN CHECKLIST (trading day)

The whole live capture is built: `vajra/feed.py` (LiveBreezeSource) subscribes to Breeze for
**NIFTY + BANKNIFTY + FINNIFTY + the 20 stocks** — spot + near-month future + the full ATM±6
option chain (ltp / bid / ask / OI / volume) per instrument — and the orchestrator writes it all
to the 7 tapes. A live session captures EVERYTHING on real data (no Black-Scholes, no N/A — those
were only the old recorded-tape replay).

> READINESS (audited 2026-06-28, 20-member panel): the live path was hardened (all 5 blockers fixed)
> but has NOT yet produced a real round. **Run tomorrow ATTENDED as a feed-capture + paper smoke
> test.** Its tape is only "proof" once a clean attended run shows real NIFTY spot + a populated
> chain. PAPER-ALWAYS: `LIVE_ORDERS=false` — VAJRA never places an ICICI order; you place orders yourself.

## 1. BEFORE 09:15 IST — refresh the Breeze session token  (#1 failure point)
API key/secret are long-lived; **SESSION_KEY expires daily** and MUST be refreshed:
  1. Open the Breeze login URL with the api_key (see `vajra/credentials.py` docstring).
  2. Log in → the redirect URL contains `apisession=XXXXXXXX`.
  3. Paste that value into `SESSION_KEY` in `vajra/credentials.py`, save.
Confirm the day is not an NSE holiday (the app now aborts on a non-trading day).

## 2. START (around 09:10–09:15)
```
python -m vajra.app --mode live
```
- Connects to Breeze, resolves stock codes at runtime, subscribes to all instruments.
- A startup banner prints: mode / expiry / basis / LIVE_ORDERS=false / dashboard URL.
- Dashboard: **http://127.0.0.1:8766** — open it and **click the 🔔 sound pill once** to unlock
  audio (browsers block sound until a click; needed for the approach/trade/exit alerts).
- A terminal heartbeat prints every ~30 rounds (instr count · NIFTY spot · state · trades · events).

## 3. WATCH AT STARTUP (first ~15s)
- Events strip shows **STARTUP_CONFIG** + **EXPIRY_RESOLVED** (right expiry + basis_mode).
- NIFTY headline shows a **real spot** and a **populated option chain** within ~10s.
  - If spot stays blank → the token is stale (redo step 1) or the feed isn't flowing.
- Pre-open the band is **seeded from the previous recorded close** (operator rule a), so you'll see
  levels before 09:20; the first live recompute is at **09:20**.

## 4. TIMING (locked)
- **09:20** first intraday level compute · **09:21** earliest entry (moved from 09:30) · NIFTY 30-min
  level interval; sisters/stocks re-anchor every 3 min.
- **15:25** flatten any open position · **15:30** the live loop stops itself, finalizes
  (force-flatten + SHUTDOWN), flushes + closes the tapes, disconnects Breeze. (Ctrl+C only if needed.)
- Exits: trailing (arms +10%, +7% min floor, 6% give) + hard stop (−12%). **No breakeven.**
- **Cooldowns:** after a hard-stop (SL_HIT) loss → no trade for **11 min** (loud, shown in cockpit);
  after a profitable exit → no trade for **2 min** (SILENT, no banner). Fresh levels recompute when each ends.
- Premium floor 45 non-expiry / 30 expiry. **Expiry-day ITM fallback is ACTIVE** (decide keep/revert —
  on the 9-day backtest it doubled expiry trades and turned them net-negative).
- NOTE: a normal Monday is NOT a weekly-expiry day (NIFTY weekly expiry is Tuesday) → floor 45, no ITM fallback.

## 5. DURING — read the dashboard
NIFTY band-hero panel (spot marker vs pins) · the scream · NIFTY lean (real sister/stock chains live)
· burst board · breach alerts · live-events strip (FEED_GAP/rejections) · trade journal · level-history
(bottom). A frozen dashboard clock = possible feed stall — cross-check the terminal heartbeat and
`tapes/<date>/event_tape.jsonl` for FEED_GAP rows.

## 6. AFTER THE CLOSE
- Captured session lives in `tapes/<date>/` (tick/level/basis/decision/signal/order parquet + event jsonl).
  `tick_tape` holds the full per-strike chains for all instruments.
- Review: `python -m vajra.app --mode replay --date <YYYY-MM-DD>`

## Failure notes
- Breeze rejects the session → token stale; redo step 1.
- A stock code won't resolve → runtime `get_names()` then the `breeze.isec_override` map; a fallback is
  logged (only that stock's bloc-bias degrades — NIFTY execution is unaffected).
- Verifiable pre-market: SDK installed, credentials present, live path imports, prev-close seed builds a
  real band. NOT verifiable until the feed is open: the actual websocket tick flow.
