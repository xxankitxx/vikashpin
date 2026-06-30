"""The tape (spec §9) — append-only, ms-timestamped, partitioned by trade date.

Design:
  * Every parquet tape gets a crash-safe ``.jsonl`` sidecar written *immediately*
    on each append (the durable source of truth for a live session).
  * The columnar ``.parquet`` is produced by appending row-groups via an open
    ParquetWriter on each ``flush()`` — genuinely append-only, no full rewrite.
  * event_tape (§9.7) is jsonl-only.
  * Every row carries ``schema_version`` and an int64 millisecond ``ts``.

Layout:  <root>/<YYYY-MM-DD>/<tape_name>.parquet  (+ .jsonl sidecar)
"""

from __future__ import annotations

import json
import time
from datetime import date
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from . import SCHEMA_VERSION
from . import schema as S


def now_ms() -> int:
    return int(time.time_ns() // 1_000_000)


class TapeWriter:
    def __init__(
        self,
        root_dir: str | Path,
        trade_date: date,
        schema_version: str = SCHEMA_VERSION,
        flush_threshold: int = 256,
    ):
        self.schema_version = schema_version
        self.partition = Path(root_dir) / trade_date.isoformat()
        self.partition.mkdir(parents=True, exist_ok=True)
        self.flush_threshold = flush_threshold

        self._buffers: dict[str, list[dict[str, Any]]] = {t: [] for t in S.PARQUET_TAPES}
        self._writers: dict[str, pq.ParquetWriter] = {}
        self._jsonl: dict[str, Any] = {}
        self._closed = False
        self._start_ms = now_ms()          # stamps backups of any prior-session parquet for this date

    # ---- internal -----------------------------------------------------------
    def _jsonl_handle(self, tape_name: str):
        if tape_name not in self._jsonl:
            path = self.partition / f"{tape_name}.jsonl"
            self._jsonl[tape_name] = open(path, "a", encoding="utf-8")
        return self._jsonl[tape_name]

    def _writer(self, tape_name: str) -> pq.ParquetWriter:
        if tape_name not in self._writers:
            path = self.partition / f"{tape_name}.parquet"
            # A same-day restart (daily Breeze token refresh / crash relaunch) opens a NEW ParquetWriter
            # which TRUNCATES the file — silently destroying the earlier session's rows while the jsonl
            # sidecar keeps appending (the two then diverge). Preserve the prior parquet instead: rename
            # it to <tape>.parquet.<startms>.bak so nothing is lost and the divergence is visible.
            if path.exists():
                # collision-safe backup name: two restarts in the SAME millisecond (or a leftover
                # .bak) must not raise FileExistsError on Windows rename -> which would otherwise be
                # swallowed by flush()'s try/except and silently DROP this session's parquet (council F10).
                bak = self.partition / f"{tape_name}.parquet.{self._start_ms}.bak"
                _n = 1
                while bak.exists():
                    bak = self.partition / f"{tape_name}.parquet.{self._start_ms}.{_n}.bak"
                    _n += 1
                path.rename(bak)
            self._writers[tape_name] = pq.ParquetWriter(str(path), S.TAPE_SCHEMAS[tape_name])
        return self._writers[tape_name]

    # ---- public API ---------------------------------------------------------
    def append(self, tape_name: str, row: dict[str, Any]) -> None:
        """Append one row to a parquet tape (with jsonl durability sidecar)."""
        if self._closed:
            raise RuntimeError("TapeWriter is closed")
        if tape_name not in self._buffers:
            raise KeyError(f"unknown parquet tape {tape_name!r}")
        row = dict(row)
        row.setdefault("schema_version", self.schema_version)
        if "ts" not in row:
            raise ValueError(f"tape row for {tape_name} missing required 'ts' (ms)")
        # Durable, immediate jsonl write.
        fh = self._jsonl_handle(tape_name)
        fh.write(json.dumps(row, separators=(",", ":"), default=_json_default) + "\n")
        fh.flush()
        # Buffer for columnar parquet row-group.
        self._buffers[tape_name].append(row)
        if len(self._buffers[tape_name]) >= self.flush_threshold:
            self.flush(tape_name)

    def event(self, event_type: str, payload: dict[str, Any], ts_ms: int | None = None) -> None:
        """Append one row to event_tape (§9.7, jsonl-only)."""
        if self._closed:
            raise RuntimeError("TapeWriter is closed")
        if event_type not in S.EVENT_TYPES:        # self-enforcing contract — no undeclared types
            raise ValueError(f"undeclared event_type {event_type!r}; add it to schema.EVENT_TYPES")
        row = {
            "ts": int(ts_ms) if ts_ms is not None else now_ms(),
            "event_type": event_type,
            "schema_version": self.schema_version,
            "payload": payload,
        }
        fh = self._jsonl_handle("event_tape")
        fh.write(json.dumps(row, separators=(",", ":"), default=_json_default) + "\n")
        fh.flush()

    def flush(self, tape_name: str | None = None) -> None:
        import logging
        names = [tape_name] if tape_name else list(self._buffers.keys())
        for name in names:
            rows = self._buffers.get(name) or []
            if not rows:
                continue
            try:
                table = pa.Table.from_pylist(rows, schema=S.TAPE_SCHEMAS[name])
                self._writer(name).write_table(table)
            except Exception as e:                    # one exotic row must NOT abort a live session;
                logging.getLogger("vajra.tape").error(  # the jsonl sidecar already has every row durably.
                    "parquet flush failed for %s (%d rows safe in jsonl): %r", name, len(rows), e)
            finally:
                self._buffers[name] = []

    def close(self) -> None:
        if self._closed:
            return
        self.flush()
        for w in self._writers.values():
            w.close()
        for fh in self._jsonl.values():
            try:
                fh.flush()
                fh.close()
            except Exception:
                pass
        self._closed = True

    def __enter__(self) -> "TapeWriter":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _json_default(o: Any):
    # Tolerate numpy scalars / dates that might sneak in.
    if hasattr(o, "item"):
        return o.item()
    if isinstance(o, date):
        return o.isoformat()
    return str(o)


__all__ = ["TapeWriter", "now_ms"]
