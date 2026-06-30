"""§4 Data layer — vajra_feed: a thin feed over the self-contained Breeze wrapper.

Produces evaluation *rounds*: ``(round_ts_ms, {instrument: MarketSnapshot})``.
All instruments in one round share the round timestamp so the tape replays
deterministically (one decision per round).

Three sources (config ``feed.mode``):
  * ``live``      — LiveBreezeSource over BreezeWrapper (real websocket).
  * ``replay``    — ReplaySource over a recorded tick_tape (THE binding artifact;
                    used by replay.py / determinism gate).
  * ``synthetic`` — SyntheticSource (DEV-ONLY, non-binding — see operator note).

VWAP is mandatory for the trigger band (§4.2): if the feed does not stream VWAP
for a strike, a rolling session VWAP is computed from (price x volume) deltas and
tagged ``vwap_source="computed"``.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Iterator

from .marketdata import MarketSnapshot, StrikeQuote
from .mathx import round_to
from .timeutil import hhmm_reached, IST


class VWAPTracker:
    """Per (instrument,strike,right) rolling session VWAP from volume deltas."""

    def __init__(self):
        self._cum_pv: dict[tuple, float] = {}
        self._cum_vol: dict[tuple, float] = {}
        self._last_vol: dict[tuple, float] = {}

    def resolve(self, instrument, strike, right, ltp, volume, feed_vwap):
        if feed_vwap is not None and feed_vwap > 0:
            return float(feed_vwap), "feed"
        key = (instrument, strike, right)
        vol = float(volume or 0)
        last = self._last_vol.get(key, vol)        # first sight -> no delta
        dvol = max(0.0, vol - last)
        self._last_vol[key] = vol
        self._cum_pv[key] = self._cum_pv.get(key, 0.0) + (ltp or 0.0) * dvol
        self._cum_vol[key] = self._cum_vol.get(key, 0.0) + dvol
        if self._cum_vol[key] > 0:
            return self._cum_pv[key] / self._cum_vol[key], "computed"
        return float(ltp or 0.0), "computed"


def _snapshot_from_row(row: dict) -> MarketSnapshot:
    """Rebuild a MarketSnapshot from a tick_tape row (replay)."""
    strikes: dict[tuple[int, str], StrikeQuote] = {}
    for s in row.get("strikes", []) or []:
        q = StrikeQuote(
            strike=int(s["strike"]), right=s["right"], ltp=float(s["ltp"]),
            vwap=float(s["vwap"]), vwap_source=s["vwap_source"],
            volume=int(s["volume"]), oi=int(s["oi"]),
            bid=float(s["bid"]), ask=float(s["ask"]),
        )
        strikes[(q.strike, q.right)] = q
    return MarketSnapshot(
        ts_ms=int(row["ts"]), instrument=row["instrument"], spot=float(row["spot"]),
        vix=float(row.get("vix", 0.0)),
        future_traded=row.get("future") if row.get("basis_mode") == "ACTUAL" else None,
        strikes=strikes,
    )


# =============================================================================
# Replay source — reads a recorded tick_tape (jsonl sidecar preferred).
# =============================================================================
class ReplaySource:
    def __init__(self, partition_dir: str | Path):
        self.partition_dir = Path(partition_dir)

    def _read_rows(self) -> list[dict]:
        jsonl = self.partition_dir / "tick_tape.jsonl"
        rows: list[dict] = []
        if jsonl.exists():
            with open(jsonl, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        rows.append(json.loads(line))
        else:
            import pyarrow.parquet as pq
            table = pq.read_table(self.partition_dir / "tick_tape.parquet")
            rows = table.to_pylist()
        return rows

    def rounds(self) -> Iterator[tuple[int, dict[str, MarketSnapshot]]]:
        rows = self._read_rows()
        rows.sort(key=lambda r: (int(r["ts"]), r["instrument"]))
        cur_ts: int | None = None
        bucket: dict[str, MarketSnapshot] = {}
        for r in rows:
            ts = int(r["ts"])
            if cur_ts is None:
                cur_ts = ts
            if ts != cur_ts:
                yield cur_ts, bucket
                bucket = {}
                cur_ts = ts
            bucket[r["instrument"]] = _snapshot_from_row(r)
        if bucket and cur_ts is not None:
            yield cur_ts, bucket


# =============================================================================
# Live source — real Breeze websocket.
# =============================================================================
class LiveBreezeSource:
    def __init__(self, breeze, cfg, expiry_iso: str, basis_mode: str,
                 future_expiry_iso: str | None = None, event_sink=None):
        self.breeze = breeze
        self.cfg = cfg
        self.expiry_iso = expiry_iso                       # weekly options expiry
        # §4.1: subscribe the near-month FUTURE (the tradeable monthly contract),
        # which exists in every week as a sanity cross-check; in the monthly week
        # it equals the weekly expiry and drives ACTUAL-mode basis.
        self.future_expiry_iso = future_expiry_iso or expiry_iso
        self.basis_mode = basis_mode
        self.vwap = VWAPTracker()
        self._subscribed_options: set[tuple] = set()
        self._stop = False
        self._all_gapped = False                           # latch: FEED_GAP all-gapped fires on the edge
        self._event_sink = event_sink                      # optional (event_type, payload, ts_ms=) sink

    def stop(self):
        self._stop = True

    def _feed_event(self, event_type, payload, ts_ms):
        """Route a feed-side event (FEED_GAP / SESSION_ERROR) to the engine's tape+cockpit
        when wired; never let a logging failure unwind the feed loop."""
        if self._event_sink is None:
            return
        try:
            self._event_sink(event_type, payload, ts_ms=ts_ms)
        except Exception:
            pass

    def _snapshot_from_tick_row(self, row) -> MarketSnapshot | None:
        """Rebuild a NIFTY MarketSnapshot from a recorded tick_tape row (VAJRA's own prior live
        capture) — the proper prev-close source going forward."""
        strikes: dict[tuple[int, str], StrikeQuote] = {}
        for s in row.get("strikes", []) or []:
            if s.get("right") in ("CE", "PE") and s.get("ltp") is not None:
                k = (int(s["strike"]), s["right"])
                strikes[k] = StrikeQuote(int(s["strike"]), s["right"], float(s["ltp"]),
                                         float(s.get("vwap") or s["ltp"]), s.get("vwap_source") or "feed",
                                         int(s.get("volume") or 0), int(s.get("oi") or 0),
                                         float(s.get("bid") or 0.0), float(s.get("ask") or 0.0))
        if not strikes:
            return None
        return MarketSnapshot(ts_ms=int(row["ts"]), instrument="NIFTY", spot=float(row["spot"]),
                              vix=float(row.get("vix") or 0.0),
                              future_traded=row.get("future"), strikes=strikes)

    def prev_close_snapshot(self):
        """(operator rule a) Seed pre-open NIFTY levels from the previous trading day's close.
        Priority: (1) VAJRA's OWN most-recent prior live tick_tape (so each live day seeds from the
        last live day), then (2) the NEWEST recorded real_session file (by filename, NOT the stale
        config date). Sets self._seed_source so the orchestrator can announce it LOUDLY. Returns
        None only if nothing exists (orchestrator then emits a CRITICAL no-seed event)."""
        self._seed_source = None
        today = datetime.now(IST).date().isoformat()
        # 1) VAJRA's own prior live capture (the correct source once we've run before).
        try:
            root = self.cfg.tape_root
            days = sorted(p.name for p in root.glob("*") if p.is_dir()
                          and (p / "tick_tape.jsonl").exists() and p.name < today)
            if days:
                lastn = None
                p = root / days[-1] / "tick_tape.jsonl"
                # TAIL-read only the last few MB (the prev-close NIFTY row is at EOF). A full
                # read_text() of a multi-GB cumulative tape would OOM / hang the live startup.
                size = p.stat().st_size
                chunk = min(size, 8_000_000)                       # ~8 MB >> one round (a few KB)
                with open(p, "rb") as fh:
                    fh.seek(size - chunk)
                    tail = fh.read().decode("utf-8", errors="ignore")
                lines = tail.splitlines()
                if chunk < size and lines:
                    lines = lines[1:]                             # drop the partial first line
                for line in lines:
                    if '"NIFTY"' in line:
                        try:
                            r = json.loads(line)
                        except Exception:
                            continue
                        if r.get("instrument") == "NIFTY" and r.get("strikes"):
                            lastn = r                              # keep the LAST NIFTY row = the close
                snap = self._snapshot_from_tick_row(lastn) if lastn else None
                if snap is not None:
                    self._seed_source = f"live_tape:{days[-1]}"
                    return snap
        except Exception:
            pass
        # 2) Fall back to the NEWEST recorded real_session file (ignore the stale config date).
        try:
            from .realfeed import RealSessionSource
            ddir = Path(__file__).resolve().parent / "data"
            files = sorted(ddir.glob("real_session_*.jsonl"))
            if not files:
                return None
            newest = files[-1].stem.replace("real_session_", "")  # real_session_YYYY-MM-DD.jsonl -> date
            rs = RealSessionSource(self.cfg, session_date=newest)
            last = next((fr for fr in reversed(rs.frames) if fr.get("opts")), None)
            if last is None:
                return None
            ts = int(last["ts"]); iv = float(last.get("iv") or 0.12) or 0.12
            fut = last.get("fut")
            self._seed_source = f"recorded:{newest}(STALE — no prior live tape)"
            return rs._snap("NIFTY", last["spot"], self.cfg.strike_step("NIFTY"), ts,
                            rs._t_years(ts), iv, float(last.get("vix") or 0.0), int(last.get("vol") or 0),
                            fut=(fut if fut and fut > 0 else None),
                            real_oi=last.get("oi"), real_opts=last.get("opts"))
        except Exception:
            return None

    def _ensure_base_subscriptions(self):
        # Resolve heavyweight stock codes at runtime (get_names), with the operator override map as
        # a fallback — never guess broker codes. A subscribe/resolve failure must NOT unwind the
        # session (NIFTY resolves via INDEX_CODE independently): log a FEED_GAP and continue.
        ts0 = int(time.time_ns() // 1_000_000)
        override = self.cfg.get("breeze", "isec_override", default={}) or {}
        try:
            self.breeze.resolve_codes(self.cfg.stocks, override)
        except Exception as e:
            self._feed_event("FEED_GAP", {"stage": "code_resolution", "reason": repr(e)}, ts0)
        # Resolve the REAL near-ATM strike step per stock from the live chain (authoritative) and
        # write it into config so BOTH the feed subscriptions AND the engine's basis/band use the
        # correct strikes (stocks have wildly different steps; guessing/inferring fails -> the
        # MISSING_ATM_QUOTE flood). Indices keep their explicit config steps.
        ssteps = self.cfg.raw.setdefault("strike_step", {})
        todo = [inst for inst in self.cfg.stocks if inst not in ssteps]
        if todo:                                          # PARALLEL: 20 sequential get_option_chain_quotes
            from concurrent.futures import ThreadPoolExecutor   # took ~55s at startup -> ~5s in threads.

            def _resolve(inst):
                try:
                    return inst, self.breeze.option_step(inst, self.expiry_iso)
                except Exception:
                    return inst, None
            with ThreadPoolExecutor(max_workers=min(8, len(todo))) as ex:
                for inst, st in ex.map(_resolve, todo):
                    if st:
                        ssteps[inst] = st
                    else:
                        self._feed_event("FEED_GAP", {"instrument": inst, "stage": "step_resolution",
                                                      "reason": "no_chain"}, ts0)
        for inst in self.cfg.universe:
            try:
                self.breeze.subscribe_spot(inst)
                self.breeze.subscribe_future(inst, self.future_expiry_iso)
            except Exception as e:
                self._feed_event("FEED_GAP", {"instrument": inst, "stage": "subscription", "reason": repr(e)}, ts0)
        try:
            self.breeze.subscribe_vix()
        except Exception as e:
            self._feed_event("FEED_GAP", {"stage": "subscription_vix", "reason": repr(e)}, ts0)

    def _ensure_option_subscriptions(self, instrument, atm, step, n):
        for k in range(-n, n + 1):
            strike = int(atm + k * step)
            for right in ("CE", "PE"):
                key = (instrument, strike, right)
                if key not in self._subscribed_options:
                    self.breeze.subscribe_option(instrument, self.expiry_iso, strike, right)
                    self._subscribed_options.add(key)

    def _build_snapshot(self, instrument, ts_ms, raw=None) -> MarketSnapshot | None:
        from .breeze import INDIA_VIX_CODE
        if raw is None:                              # one snapshot_raw() per ROUND (shared across all
            raw = self.breeze.snapshot_raw()         # 23 instruments) -> 23x fewer lock grabs vs the tick firehose
        code = self.breeze.code_for(instrument)
        spot_tick = raw.get(self.breeze._key(code, "cash", None, None))
        if not spot_tick or spot_tick.get("ltp") is None:
            return None
        spot = float(spot_tick["ltp"])
        vix_tick = raw.get(self.breeze._key(INDIA_VIX_CODE, "cash", None, None))
        vix = float(vix_tick["ltp"]) if vix_tick and vix_tick.get("ltp") is not None else 0.0
        fut_tick = raw.get(self.breeze._key(code, "future", None, None))
        future = float(fut_tick["ltp"]) if fut_tick and fut_tick.get("ltp") is not None else None

        step = self.cfg.strike_step(instrument)
        n = self.cfg.strikes_each_side
        atm = int(round_to(spot, step))
        self._ensure_option_subscriptions(instrument, atm, step, n)

        strikes: dict[tuple[int, str], StrikeQuote] = {}
        for k in range(-n, n + 1):
            strike = int(atm + k * step)
            for right in ("CE", "PE"):
                t = raw.get(self.breeze._key(code, "option", strike, right))
                if not t or t.get("ltp") is None:
                    continue
                vwap, src = self.vwap.resolve(instrument, strike, right,
                                              t.get("ltp"), t.get("volume"), t.get("vwap"))
                strikes[(strike, right)] = StrikeQuote(
                    strike=strike, right=right, ltp=float(t["ltp"]),
                    vwap=float(vwap), vwap_source=src,
                    volume=int(t.get("volume") or 0), oi=int(t.get("oi") or 0),
                    bid=float(t.get("bid") or 0.0), ask=float(t.get("ask") or 0.0),
                )
        return MarketSnapshot(ts_ms=ts_ms, instrument=instrument, spot=spot,
                              vix=vix, future_traded=future, strikes=strikes)

    def rounds(self) -> Iterator[tuple[int, dict[str, MarketSnapshot]]]:
        self._ensure_base_subscriptions()
        poll = float(self.cfg.get("feed", "poll_interval_secs", default=1))
        session_close = str(self.cfg.get("expiry", "session_close", default="15:30"))
        while not self._stop:
            start = time.perf_counter()              # ADAPTIVE pacing: the round PERIOD is ~poll, not
            ts_ms = int(time.time_ns() // 1_000_000)  # poll + build (the build/process no longer stacks
            if hhmm_reached(ts_ms, session_close):    # ON TOP of a fixed sleep -> true 4/sec at 0.25s)
                break                                 # stop cleanly at 15:30 -> orchestrator finalize()
            raw = self.breeze.snapshot_raw()     # ONE lock-grab per round, shared across all instruments
            bucket: dict[str, MarketSnapshot] = {}
            for inst in self.cfg.universe:
                try:
                    snap = self._build_snapshot(inst, ts_ms, raw)
                except Exception as e:          # a malformed tick must skip ONE instrument, not kill the session
                    self._feed_event("FEED_GAP", {"instrument": inst, "stage": "build_snapshot",
                                                  "reason": repr(e)}, ts_ms)
                    snap = None
                if snap is not None:
                    bucket[inst] = snap
            if bucket:
                if self._all_gapped:             # recovered -> announce ONCE, then resume
                    self._feed_event("FEED_GAP", {"stage": "feed_recovered"}, ts_ms)
                    self._all_gapped = False
                yield ts_ms, bucket              # process_round runs here (synchronous generator)
            else:                                # a 100%-gap poll: EDGE-fire once on entry (not every
                if not self._all_gapped:         # poll), still advance the clock so a stall != a hang
                    self._feed_event("FEED_GAP", {"stage": "all_instruments_gapped"}, ts_ms)
                    self._all_gapped = True
                yield ts_ms, {}
            dt = time.perf_counter() - start     # sleep only the REMAINDER of the poll after the round's work
            if dt < poll:
                time.sleep(poll - dt)


__all__ = ["ReplaySource", "LiveBreezeSource", "VWAPTracker", "MarketSnapshot", "StrikeQuote"]
