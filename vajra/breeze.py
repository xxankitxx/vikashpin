"""Self-contained ICICI Direct BreezeConnect wrapper.

Re-implements the MYTHOS integration *patterns* independently (spec §0.7 vs the
operator's independence requirement): session handling, the websocket subscribe
layer, the India-VIX decimal-shift fix, runtime instrument-code resolution, and
option order placement.  NOTHING is imported from the MYTHOS folder.

`breeze_connect` is imported lazily inside ``connect()`` so the rest of VAJRA
(engine, tape, verify, replay) imports cleanly without the SDK or credentials.

Instrument codes (carried over from MYTHOS's verified live integration):
  * India VIX  -> "INDVIX"  (NOT a guessed code).
  * NIFTY      -> "NIFTY";  BANKNIFTY -> "CNXBAN";  FINNIFTY -> "NIFFIN".
  * Heavyweight stocks -> resolved AT RUNTIME via breeze.get_names() to the
    isec_stock_code; a guessed broker code can subscribe to the WRONG stock, so
    we never hard-code them (operator override map available as a fallback).
  * Websocket expiry format -> "DD-Mon-YYYY" (e.g. 16-Jun-2026), built from an
    explicit English month list — strftime('%b') is locale-dependent and on a
    non-English Windows locale yields e.g. 'juin', silently failing every option
    subscription (a real MYTHOS audit finding).
"""

from __future__ import annotations

import sys as _sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime

# Fixed index + VIX Breeze codes (verified live in MYTHOS).
INDEX_CODE = {"NIFTY": "NIFTY", "BANKNIFTY": "CNXBAN", "FINNIFTY": "NIFFIN"}
# Breeze WEBSOCKET ticks carry NO stock_code — only `stock_name` (e.g. "NIFTY 50") + a token
# `symbol` (e.g. "4.1!79805"). Map the stock_name back to OUR instrument so the snapshot key matches
# what _build_snapshot looks up (code_for(instrument)). Indices confirmed live 2026-06-29.
WS_NAME_TO_INSTRUMENT = {
    # indices (real ws stock_name, captured live 2026-06-29)
    "NIFTY 50": "NIFTY",
    "NIFTY BANK": "BANKNIFTY",
    "NIFTY FINANCIAL SERVICES INDEX": "FINNIFTY",
    # heavyweight stocks (real ws stock_name -> our universe symbol; code_for() resolves to the ISEC code)
    "HDFC BANK LIMITED": "HDFCBANK",
    "ICICI BANK LIMITED": "ICICIBANK",
    "RELIANCE INDUSTRIES": "RELIANCE",
    "BHARTI AIRTEL LTD": "BHARTIARTL",
    "LARSEN AND TOUBRO LIMITED": "LT",
    "INFOSYS LTD": "INFY",
    "TATA CONSULTANCY SERVICES LTD": "TCS",
    "STATE BANK OF INDIA": "SBIN",
    "AXIS BANK LIMITED": "AXISBANK",
    "KOTAK MAHINDRA BANK LTD": "KOTAKBANK",
    "ITC LIMITED": "ITC",
    "FEDERAL BANK LTD": "FEDERALBNK",
    "INDUSIND BANK LIMITED": "INDUSINDBK",
    "AU SMALL FINANCE BANK LTD": "AUBANK",
    "BANK OF BARODA": "BANKBARODA",
    "IDFC FIRST BANK LIMITED": "IDFCFIRSTB",
    "BSE LIMITED": "BSE",
    "BAJAJ FINANCE LIMITED": "BAJFINANCE",
    "SHRIRAM FINANCE LIMITED": "SHRIRAMFIN",
    "BAJAJ FINSERV LIMITED": "BAJAJFINSV",
    "SBI LIFE INSURANCE COMPANY LTD": "SBILIFE",
}
INDIA_VIX_CODE = "INDVIX"

RIGHT_TO_BREEZE = {"CE": "call", "PE": "put"}


class OrderPlacementError(RuntimeError):
    """Raised when a live Breeze order did NOT come back with a real order_id (so it must
    never be treated as a fill)."""


class BreezeConnectionError(RuntimeError):
    """Raised when the Breeze session/websocket could not be established after the configured
    retries — so the caller can log SESSION_ERROR and degrade instead of dying uncaught."""
_MONTHS_EN = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def ws_expiry(iso_date: str) -> str:
    """Breeze websocket/REST expiry format: 16-Jun-2026.

    Built from an explicit English month list — strftime('%b') is LOCALE-
    dependent and on a non-English Windows locale would yield e.g. 'juin',
    making every option subscription silently fail to resolve a token.
    """
    dt = datetime.strptime(iso_date, "%Y-%m-%d")
    return f"{dt.day:02d}-{_MONTHS_EN[dt.month]}-{dt.year}"


@dataclass
class BreezeCredentials:
    api_key: str
    api_secret: str
    session_token: str


def normalize_vix(raw: float, apply_fix: bool = True) -> float:
    """Carry-over of the MYTHOS India-VIX decimal-shift fix.

    Breeze streams India VIX shifted by /100 (e.g. 0.25 for a true 25.0).
    India VIX realistically lives in ~8..90, so a value below 5 is the shifted
    form and is multiplied by 100; an already-correct value is passed through.
    """
    if raw is None:
        return float("nan")
    if apply_fix and 0 < raw < 5.0:
        return raw * 100.0
    return float(raw)


class BreezeWrapper:
    def __init__(self, creds: BreezeCredentials, vix_fix: bool = True,
                 reconnect_max_retries: int = 5, reconnect_backoff_secs: float = 2.0):
        self.creds = creds
        self.vix_fix = vix_fix
        self.reconnect_max_retries = reconnect_max_retries
        self.reconnect_backoff_secs = reconnect_backoff_secs
        self._breeze = None
        self._lock = threading.Lock()
        self.latest: dict[str, dict] = {}              # normalized ticks by routing key
        self._stock_codes: dict[str, str] = {}         # symbol -> resolved isec_stock_code
        self._code_source: dict[str, str] = {}         # symbol -> get_names | override | symbol_fallback
        self._unmapped_warned: set = set()             # ws names already warned-about (one warning each)
        self._connected = False

    # ---- session ------------------------------------------------------------
    def connect(self):
        """Generate the Breeze session and open the websocket (lazy import), retrying with
        backoff. Raises BreezeConnectionError once the configured retries are exhausted so the
        caller can log SESSION_ERROR and degrade instead of dying on an uncaught exception."""
        last_err = None
        attempts = max(1, self.reconnect_max_retries)
        for attempt in range(1, attempts + 1):
            try:
                from breeze_connect import BreezeConnect  # lazy — only needed live
                self._breeze = BreezeConnect(api_key=self.creds.api_key)
                self._breeze.generate_session(
                    api_secret=self.creds.api_secret,
                    session_token=self.creds.session_token,
                )
                self._breeze.on_ticks = self._on_ticks
                self._breeze.ws_connect()
                self._connected = True
                return self
            except Exception as e:                      # broker / network / token failure
                last_err = e
                self._connected = False
                if attempt < attempts:                  # linear backoff between attempts
                    time.sleep(self.reconnect_backoff_secs * attempt)
        raise BreezeConnectionError(
            f"Breeze connect failed after {attempts} attempt(s): {last_err!r}")

    @property
    def connected(self) -> bool:
        return self._connected

    # ---- instrument-code resolution ----------------------------------------
    def resolve_codes(self, stocks: list[str], isec_override: dict | None = None) -> dict[str, str]:
        """Resolve heavyweight stock codes at runtime via get_names().

        Falls back to the operator override map, then to the symbol itself.  A
        wrong code subscribes to the wrong stock, so we never guess silently.
        """
        import logging
        log = logging.getLogger("vajra.breeze")
        override = dict(isec_override or {})
        for sym in stocks:
            isec = None
            try:
                r = self._breeze.get_names(exchange_code="NSE", stock_code=sym)
                if isinstance(r, dict) and r.get("isec_stock_code"):
                    isec = r["isec_stock_code"]
            except Exception as e:
                log.warning("get_names failed for %s: %r", sym, e)
            resolved = isec or override.get(sym) or sym
            source = "get_names" if isec else ("override" if override.get(sym) else "symbol_fallback")
            self._stock_codes[sym] = resolved
            self._code_source[sym] = source
            if source != "get_names":               # audit: a fallback may subscribe to the wrong stock
                log.warning("code resolution for %s used %s -> %s (verify if its bloc-bias matters)",
                            sym, source, resolved)
        return dict(self._stock_codes)

    def code_for(self, instrument: str) -> str:
        if instrument in INDEX_CODE:
            return INDEX_CODE[instrument]
        return self._stock_codes.get(instrument, instrument)

    def option_step(self, instrument: str, expiry_iso: str) -> float | None:
        """Authoritative near-ATM strike spacing for an instrument, from the LIVE option chain
        (get_option_chain_quotes). Stocks have wildly different steps (RELIANCE 10, HDFCBANK 5,
        BSE 50, ITC ~2.5) that cannot be guessed — query the real strikes and take the modal
        spacing of the strikes nearest the chain centre. Returns None on any failure."""
        try:
            r = self._breeze.get_option_chain_quotes(
                stock_code=self.code_for(instrument), exchange_code="NFO", product_type="options",
                expiry_date=ws_expiry(expiry_iso), right="call")
            rows = (r or {}).get("Success") or []
            ks = sorted({float(x["strike_price"]) for x in rows if x.get("strike_price")})
            if len(ks) < 3:
                return None
            mid = ks[len(ks) // 2]                              # chain centre ≈ ATM
            near = sorted(sorted(ks, key=lambda k: abs(k - mid))[:11])
            from collections import Counter
            diffs = Counter(round(near[i + 1] - near[i], 2) for i in range(len(near) - 1))
            step = diffs.most_common(1)[0][0]
            return step if step > 0 else None
        except Exception:
            return None

    # ---- subscriptions ------------------------------------------------------
    @staticmethod
    def _key(stock_code: str, kind: str, strike=None, right=None) -> str:
        return f"{stock_code}|{kind}|{strike}|{right}"

    def subscribe_spot(self, instrument: str):
        self._breeze.subscribe_feeds(
            exchange_code="NSE", stock_code=self.code_for(instrument), product_type="cash",
            get_exchange_quotes=True, get_market_depth=False,
        )

    def subscribe_vix(self):
        self._breeze.subscribe_feeds(
            exchange_code="NSE", stock_code=INDIA_VIX_CODE, product_type="cash",
            get_exchange_quotes=True, get_market_depth=False,
        )

    def subscribe_future(self, instrument: str, expiry_iso: str):
        self._breeze.subscribe_feeds(
            exchange_code="NFO", stock_code=self.code_for(instrument), product_type="futures",
            expiry_date=ws_expiry(expiry_iso), get_exchange_quotes=True, get_market_depth=False,
        )

    def subscribe_option(self, instrument: str, expiry_iso: str, strike: int, right: str):
        # get_market_depth=False: depth ticks carry the order book but NO `last` price, and they
        # were clobbering the quote tick in `latest` -> the strike's LTP vanished every other tick
        # (the ATM flickered to "—"). Exchange quotes already give us ltp/bid/ask/oi/vol.
        self._breeze.subscribe_feeds(
            exchange_code="NFO", stock_code=self.code_for(instrument), product_type="options",
            expiry_date=ws_expiry(expiry_iso), strike_price=str(strike),
            right=RIGHT_TO_BREEZE[right], get_exchange_quotes=True, get_market_depth=False,
        )

    # ---- tick handling ------------------------------------------------------
    def _on_ticks(self, ticks):
        if isinstance(ticks, dict):
            ticks = [ticks]
        with self._lock:
            for t in ticks:
                norm = self._normalize_tick(t)
                if norm is None:
                    continue
                k = norm["_key"]
                prev = self.latest.get(k)
                if prev is not None:            # carry forward last-known-good values a partial/price-
                    for fld in ("ltp", "vwap", "volume", "oi", "bid", "ask"):   # less tick would blank out
                        if not norm.get(fld) and prev.get(fld):
                            norm[fld] = prev[fld]
                self.latest[k] = norm

    def _normalize_tick(self, t: dict) -> dict | None:
        stock = t.get("stock_code") or t.get("symbol")
        name = (t.get("stock_name") or "").strip()
        if not stock and not name:
            return None
        ltp = _f(t.get("last") or t.get("ltp") or t.get("close"))
        product = (t.get("product_type") or "").lower()
        strike = t.get("strike_price")
        right_raw = (t.get("right") or "").lower()
        right = "CE" if right_raw in ("call", "ce") else ("PE" if right_raw in ("put", "pe") else None)
        kind = "option" if product == "options" else ("future" if product == "futures" else "cash")

        # The ws gives stock_name, not stock_code — map it to OUR canonical code so the key matches.
        is_vix = ("VIX" in name.upper()) or stock == INDIA_VIX_CODE
        inst = WS_NAME_TO_INSTRUMENT.get(name) or WS_NAME_TO_INSTRUMENT.get(name.upper())
        if is_vix:
            key_code = INDIA_VIX_CODE
        elif inst:
            key_code = self.code_for(inst)                      # index -> e.g. NIFTY / CNXBAN / NIFFIN
        else:
            # An unmapped ws stock_name is keyed under name.upper(), which _build_snapshot's
            # code_for() lookup will never match -> the instrument silently vanishes from the
            # universe. Warn ONCE per name so the hole is visible (council: 21 stock names unverified).
            if name and name.upper() not in self._unmapped_warned:
                self._unmapped_warned.add(name.upper())
                _sys.stderr.write(f"[VAJRA WARNING] ws tick stock_name {name!r} maps to NO tracked "
                                  f"instrument (WS_NAME_TO_INSTRUMENT) — it is silently absent from the "
                                  f"universe. Capture its real name and add it to the map.\n")
                _sys.stderr.flush()
            key_code = name.upper() or stock                    # stock best-effort key
        out = {
            "stock_code": key_code,
            "kind": kind,
            "strike": int(float(strike)) if strike not in (None, "") else None,
            "right": right,
            "ltp": normalize_vix(ltp, self.vix_fix) if is_vix else ltp,
            "vwap": _f(t.get("vwap") or t.get("avgPrice") or t.get("average_price") or t.get("ltq_vwap")),
            "volume": _i(t.get("volume") or t.get("ttq") or t.get("total_quantity_traded") or t.get("ltq")),
            "oi": _i(t.get("OI") or t.get("open_interest") or t.get("oi")),
            "bid": _f(t.get("bPrice") or t.get("best_bid_price") or t.get("bid")),
            "ask": _f(t.get("sPrice") or t.get("best_ask_price") or t.get("ask")),
        }
        out["_key"] = self._key(key_code, kind, out["strike"], out["right"])
        return out

    def snapshot_raw(self) -> dict[str, dict]:
        with self._lock:
            return dict(self.latest)

    # ---- orders -------------------------------------------------------------
    def place_option_order(self, side: str, strike: int, right: str, qty: int,
                           expiry_iso: str | None, product: str = "options",
                           order_type: str = "market", price: float = 0.0,
                           instrument: str = "NIFTY") -> str:
        """Place a NIFTY option order (BUY/SELL).  Reached only when LIVE_ORDERS."""
        if self._breeze is None:
            raise RuntimeError("Breeze not connected — cannot place a live order")
        resp = self._breeze.place_order(
            stock_code=self.code_for(instrument), exchange_code="NFO", product=product,
            action=side.lower(), order_type=order_type, stoploss="",
            quantity=str(int(qty)), price=str(price) if order_type == "limit" else "",
            validity="day", expiry_date=ws_expiry(expiry_iso) if expiry_iso else "",
            right=RIGHT_TO_BREEZE[right], strike_price=str(int(strike)),
        )
        try:
            oid = resp["Success"]["order_id"]
        except (KeyError, TypeError, IndexError):
            # NOT a fill — a failed broker order must never be returned as a phantom order_id.
            raise OrderPlacementError(f"Breeze order rejected/failed: {resp!r}")
        return str(oid)

    def disconnect(self):
        if self._breeze is not None:
            try:
                self._breeze.ws_disconnect()
            except Exception:
                pass
        self._connected = False


def _f(x) -> float | None:
    if x is None or x == "":
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _i(x) -> int | None:
    v = _f(x)
    return int(v) if v is not None else None


__all__ = ["BreezeWrapper", "BreezeCredentials", "OrderPlacementError", "BreezeConnectionError",
           "normalize_vix", "ws_expiry", "INDEX_CODE", "INDIA_VIX_CODE"]
