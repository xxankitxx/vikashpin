"""VAJRA application bootstrap.

Resolves the session expiry deterministically, opens the tape, builds the feed
source (live / replay / synthetic), wires the orchestrator, optionally starts
the dashboard, and runs.  Mirrors the spec's operator-run model; the shell
orchestrator (run_vajra.ps1 / orchestrator.sh) calls in here.
"""

from __future__ import annotations

import argparse
import sys
import threading
from datetime import date, datetime

from .config import load_config
from .expiry import ExpiryCalendar, parse_holidays, ExpiryResolution
from .tape import TapeWriter
from .orchestrator import Orchestrator
from .timeutil import IST


def build_calendar(cfg) -> ExpiryCalendar:
    holidays = set()
    for key, val in (cfg.get("expiry", default={}) or {}).items():
        if key.startswith("holidays_"):
            holidays |= parse_holidays(val)
    return ExpiryCalendar(
        holidays=holidays,
        weekly_weekday=cfg.get("expiry", "weekly_weekday", default="TUE"),
    )


def choose_synthetic_session(cal: ExpiryCalendar, base: date) -> date:
    """Pick a non-monthly weekly-expiry trading day (so is_expiry_day + IMPLIED)."""
    expiry, _ = cal.active_weekly_expiry(base)
    for _ in range(8):
        res = cal.resolve(expiry)
        if not res.is_monthly:
            return expiry
        expiry, _ = cal.active_weekly_expiry(expiry.fromordinal(expiry.toordinal() + 1))
    return expiry


def write_startup_events(tape: TapeWriter, cfg, res: ExpiryResolution, ts_ms: int):
    # Config snapshot WITHOUT secrets (§9.7).
    snap = dict(cfg.raw)
    snap.pop("breeze", None)
    tape.event("STARTUP_CONFIG", {"config": snap, "schema_version": cfg.schema_version}, ts_ms=ts_ms)
    tape.event("EXPIRY_RESOLVED", {
        "expiry_date": res.expiry_date.isoformat(), "basis_mode": res.basis_mode,
        "is_expiry_day": res.is_expiry_day, "is_monthly": res.is_monthly,
        "session_date": res.session_date.isoformat(),
        "near_month_expiry": res.near_month_expiry.isoformat() if res.near_month_expiry else None,
    }, ts_ms=ts_ms)
    if res.shifted_from_holiday:
        tape.event("HOLIDAY_DECISION", {
            "nominal_weekday": res.nominal_weekday,
            "resolved_expiry": res.expiry_date.isoformat(),
            "reason": "nominal expiry weekday was a holiday/weekend; shifted to prev trading day",
        }, ts_ms=ts_ms)
    if not cfg.thresholds_calibrated:
        tape.event("THRESHOLDS_PROVISIONAL", {
            "bias_threshold": cfg.get("decision", "bias_threshold"),
            "bias_threshold_lead": cfg.get("decision", "bias_threshold_lead"),
            "thresholds_calibrated": False,
            "note": "PROVISIONAL placeholders — calibrate on recorded tape via replay.py (§12)",
        }, ts_ms=ts_ms)
    if not bool(cfg.get("expiry", "holidays_verified", default=False)):
        tape.event("HOLIDAYS_UNVERIFIED", {
            "holidays_verified": False,
            "note": "NSE 2026 holiday calendar contains UNVERIFIED placeholders — a wrong date "
                    "silently mis-resolves expiry/basis-mode/chain. Confirm against the official NSE "
                    "circular and set expiry.holidays_verified: true.",
        }, ts_ms=ts_ms)
        print("[VAJRA WARNING] NSE 2026 holidays are UNVERIFIED — confirm against the official NSE "
              "circular and set expiry.holidays_verified: true (wrong holiday -> wrong expiry).",
              file=sys.stderr, flush=True)


def _now_ms_ist() -> int:
    return int(datetime.now(tz=IST).timestamp() * 1000)


def run(config_path: str | None = None, mode: str | None = None,
        session_date: date | None = None, with_dashboard: bool | None = None) -> str:
    cfg = load_config(config_path)
    mode = mode or cfg.get("feed", "mode", default="synthetic")
    cal = build_calendar(cfg)

    # --- resolve session date + expiry ---
    real_src = None
    if mode == "real":
        from .realfeed import RealSessionSource
        real_src = RealSessionSource(cfg, session_date=session_date)   # recorded day (--date)
        session_date = real_src.session_date
    elif mode == "synthetic":
        session_date = session_date or choose_synthetic_session(cal, date(2026, 6, 1))
    elif mode == "live":
        session_date = session_date or datetime.now(tz=IST).date()
        if not cal.is_trading_day(session_date):     # don't run a live session on a weekend/holiday
            raise SystemExit(f"VAJRA: {session_date} is NOT a trading day (weekend/holiday) — aborting live run.")
    else:  # replay
        session_date = session_date or datetime.now(tz=IST).date()
    res = cal.resolve(session_date)

    tape = TapeWriter(cfg.tape_root, session_date, schema_version=cfg.schema_version)
    start_ms = _now_ms_ist()
    write_startup_events(tape, cfg, res, start_ms)

    breeze = None
    if mode == "live":
        breeze = _connect_breeze(cfg, tape, start_ms)

    orch = Orchestrator(cfg, tape, res, breeze=breeze)

    # --- dashboard ---
    server = None
    want_dash = cfg.get("server", "enable", default=True) if with_dashboard is None else with_dashboard
    if want_dash:
        server = _start_dashboard(cfg, orch)

    # --- source ---
    source = real_src if mode == "real" else _build_source(
        cfg, mode, session_date, res, breeze, event_sink=orch._emit_event)

    # Startup banner to the terminal (the operator watches this for an attended live run).
    poll = float(cfg.get("feed", "poll_interval_secs", default=1))
    dash_url = f"http://{cfg.server_host}:{cfg.server_port}" if want_dash else "(dashboard off)"
    print(f"⚡ VAJRA {mode.upper()} | {session_date} | expiry {res.expiry_date} {res.basis_mode}"
          f" | cadence {poll:g}s ({1/poll:.0f}/sec) | LIVE_ORDERS={cfg.live_orders} (paper) | {dash_url}",
          flush=True)
    if mode == "live" and poll > 0.5:                    # boot-time guard: a stale config would run slow
        print(f"  !! WARNING: live round cadence is {poll:g}s — expected 0.25s. Check vajra_config.yaml"
              f" feed.poll_interval_secs and RESTART.", flush=True)

    try:
        orch.run(source, heartbeat=(mode == "live"))
    finally:
        tape.close()
        if breeze is not None:
            breeze.disconnect()
        if server is not None:
            server.should_exit = True

    return str(tape.partition)


def _build_source(cfg, mode, session_date, res, breeze, event_sink=None):
    if mode == "replay":
        from .feed import ReplaySource
        return ReplaySource(cfg.tape_root / session_date.isoformat())
    if mode == "live":
        from .feed import LiveBreezeSource
        nm = (res.near_month_expiry or res.expiry_date).isoformat()
        return LiveBreezeSource(breeze, cfg, res.expiry_date.isoformat(), res.basis_mode,
                                future_expiry_iso=nm, event_sink=event_sink)
    # synthetic (dev-only)
    from .synthetic import generate_rounds
    rounds = generate_rounds(cfg, session_date)

    class _Static:
        def rounds(self_inner):
            yield from rounds
    return _Static()


def _connect_breeze(cfg, tape, ts_ms):
    from .breeze import BreezeWrapper, BreezeCredentials, BreezeConnectionError
    api_key = cfg.breeze_secret("api_key")
    api_secret = cfg.breeze_secret("api_secret")
    token = cfg.breeze_secret("session_token")
    if not (api_key and api_secret and token):
        tape.event("SESSION_ERROR", {"reason": "missing Breeze credentials in vajra/credentials.py"}, ts_ms=ts_ms)
        raise RuntimeError(
            "Live mode needs API_KEY / API_SECRET / SESSION_KEY filled in vajra/credentials.py "
            "(refresh SESSION_KEY daily — see the docstring there).")
    creds = BreezeCredentials(api_key, api_secret, token)
    bw = BreezeWrapper(
        creds, vix_fix=bool(cfg.get("feed", "vix_decimal_shift_fix", default=True)),
        reconnect_max_retries=int(cfg.get("breeze", "reconnect_max_retries", default=5)),
        reconnect_backoff_secs=float(cfg.get("breeze", "reconnect_backoff_secs", default=2)),
    )
    try:
        bw.connect()
    except BreezeConnectionError as e:                  # auditable connect failure, not a silent crash
        tape.event("SESSION_ERROR", {"reason": "breeze_connect_failed", "detail": str(e)}, ts_ms=ts_ms)
        raise
    return bw


def _start_dashboard(cfg, orch):
    import uvicorn
    from .dashboard import build_app
    app = build_app(orch)
    config = uvicorn.Config(app, host=cfg.server_host, port=cfg.server_port,
                            log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    return server


def main(argv=None):
    p = argparse.ArgumentParser(description="VAJRA pin-risk / gamma-explosion engine")
    p.add_argument("--config", default=None)
    p.add_argument("--mode", default=None, choices=[None, "live", "replay", "synthetic", "real"])
    p.add_argument("--date", default=None, help="session date YYYY-MM-DD (replay/synthetic)")
    p.add_argument("--no-dashboard", action="store_true")
    args = p.parse_args(argv)
    session_date = date.fromisoformat(args.date) if args.date else None
    out = run(config_path=args.config, mode=args.mode, session_date=session_date,
              with_dashboard=(False if args.no_dashboard else None))
    print(f"VAJRA session tape written to: {out}")


if __name__ == "__main__":
    main()
