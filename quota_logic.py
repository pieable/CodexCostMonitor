"""Quota accounting additions layered over the recovered scanner engine.

The archived engine is intentionally left intact. This module supplies the
user-agreed dollar-equivalent scale and derives cautious capacity estimates
from its durable local index.
"""

from __future__ import annotations

import copy
import collections
import bisect
import contextvars
import datetime as dt
import json
import math
import os
import re
import sqlite3
import statistics
from pathlib import Path
from typing import Any


WEEK = dt.timedelta(days=7)
SPARK_MODEL = "gpt-5.3-codex-spark"
IMAGE_KIND = "image_gen.generation"
IMAGE_KIND_BYTES = re.compile(br'"kind"\s*:\s*"image_gen\.generation"')
# Image-marker payloads were originally cached without recording whether an
# unparseable image event had been seen.  Version the cache separately from the
# recovered engine index so pre-proxy rows are rescanned instead of being
# mistaken for a complete no-image result.
IMAGE_MARKER_SCAN_VERSION = 2
_pending_image_suffixes: contextvars.ContextVar[dict[str, tuple[int, int, int, int, int, list[str]]] | None] = (
    contextvars.ContextVar("cost_monitor_pending_image_suffixes", default=None)
)
USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
MODEL_CHANGES_KEY = "_cost_monitor_model_changes"

# Per-million-token user-agreed dollar-equivalent scale. Spark deliberately is
# not given a price: it is a separate Codex bucket and must never influence the
# general Codex capacity estimate.
EQUIVALENT_PRICES: dict[str, Any] = {
    "version": 12,
    "name": "用户约定的用量美元等价（本地估算，不是账单）",
    "models": {
        "gpt-6.2-astra": {"input": 8.0, "cached_read": 0.4, "cache_write": 10.0, "output": 40.0},
        "gpt-6.2-sol": {"input": 2.0, "cached_read": 0.1, "cache_write": 2.5, "output": 10.0},
        "gpt-6-astra": {"input": 10.0, "cached_read": 1.0, "cache_write": 12.5, "output": 50.0},
        "gpt-6.1-sol": {"input": 2.0, "cached_read": 0.1, "cache_write": 2.5, "output": 10.0},
        "gpt-6.1-terra": {"input": 1.0, "cached_read": 0.05, "cache_write": 1.25, "output": 5.0},
        "gpt-6-sol": {"input": 2.0, "cached_read": 0.2, "cache_write": 2.5, "output": 10.0},
        "gpt-6-luna": {"input": 0.1, "cached_read": 0.01, "cache_write": 0.125, "output": 0.5},
        "gpt-5.6-sol": {"input": 4.0, "cached_read": 0.4, "cache_write": 5.0, "output": 20.0},
        "gpt-5.6-terra": {"input": 2.0, "cached_read": 0.2, "cache_write": 2.5, "output": 12.0},
        "gpt-5.6-luna": {"input": 0.2, "cached_read": 0.02, "cache_write": 0.25, "output": 1.2},
    },
}


def _safe_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _continued_usage_baseline(total: dict[str, Any], last: dict[str, Any]) -> dict[str, int]:
    """Return usage inherited from an earlier log file for the same thread."""

    baseline: dict[str, int] = {}
    for field in USAGE_FIELDS:
        try:
            inherited = int(total.get(field) or 0) - int(last.get(field) or 0)
        except (AttributeError, TypeError, ValueError):
            return {name: 0 for name in USAGE_FIELDS}
        if inherited < 0:
            return {name: 0 for name in USAGE_FIELDS}
        baseline[field] = inherited
    return baseline


def _continued_log_baseline(path: Path, read_limit: int | None = None) -> dict[str, int]:
    """Read the first token event's explicit total-versus-last usage boundary."""

    try:
        with path.open("rb") as source:
            remaining = read_limit
            while remaining is None or remaining > 0:
                line = source.readline() if remaining is None else source.readline(remaining)
                if not line:
                    break
                if remaining is not None:
                    remaining -= len(line)
                if b'"token_count"' not in line:
                    continue
                record = json.loads(line)
                payload = record.get("payload") if isinstance(record, dict) else None
                if not isinstance(payload, dict) or payload.get("type") != "token_count":
                    continue
                info = payload.get("info")
                if not isinstance(info, dict):
                    return {name: 0 for name in USAGE_FIELDS}
                total = info.get("total_token_usage")
                last = info.get("last_token_usage")
                if not isinstance(total, dict) or not isinstance(last, dict):
                    return {name: 0 for name in USAGE_FIELDS}
                return _continued_usage_baseline(total, last)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        pass
    return {name: 0 for name in USAGE_FIELDS}


def _normalize_continued_snapshots(
    sessions: list[Any], baseline: dict[str, int], start_offset: int, base: Any
) -> list[Any]:
    if not any(baseline.values()):
        return sessions
    existing = {id(snapshot) for snapshot in getattr(base, "snapshots", [])} if base is not None else set()
    for session in sessions:
        for snapshot in getattr(session, "snapshots", []):
            if id(snapshot) in existing:
                continue
            if start_offset and int(getattr(snapshot, "offset", 0) or 0) < start_offset:
                continue
            usage = getattr(snapshot, "usage", None)
            if not isinstance(usage, dict):
                continue
            snapshot.usage = {
                field: max(0, int(usage.get(field) or 0) - baseline[field])
                for field in USAGE_FIELDS
            }
    return sessions


def _log_model_changes(
    path: Path,
    start_offset: int,
    base: Any,
    engine: dict[str, Any],
    collect_images: bool = False,
    read_limit: int | None = None,
) -> tuple[list[list[Any]], tuple[int, int, int, int, int, list[str]] | None]:
    changes = [list(change) for change in getattr(base, "meta", {}).get(MODEL_CHANGES_KEY, [])
               if change[0] < start_offset] if base is not None else []
    suffix_images: list[str] = []
    suffix_complete = True
    try:
        before = path.stat() if collect_images else None
    except OSError:
        before = None
    read_end = start_offset
    with path.open("rb") as source:
        if collect_images:
            _set_low_read_priority(source)
            try:
                opened_before = os.fstat(source.fileno())
            except OSError:
                opened_before = None
        else:
            opened_before = None
        source.seek(start_offset)
        remaining = None if read_limit is None else max(0, read_limit - start_offset)
        while remaining is None or remaining > 0:
            line = source.readline() if remaining is None else source.readline(remaining)
            if not line:
                break
            if remaining is not None:
                remaining -= len(line)
            offset = source.tell() - len(line)
            read_end = source.tell()
            complete_line = line.endswith(b"\n")
            if collect_images and not complete_line:
                suffix_complete = False
            if collect_images and complete_line and IMAGE_KIND_BYTES.search(line):
                timestamp, is_image_event = _image_event_time(line, engine)
                if is_image_event:
                    if timestamp is None:
                        suffix_complete = False
                    else:
                        suffix_images.append(engine["iso"](timestamp))
            if not complete_line or b'"model"' not in line:
                continue
            try:
                record = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue  # The original parser owns invalid-line diagnostics.
            if not isinstance(record, dict):
                continue
            payload = record.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            info = payload.get("info")
            info = info if isinstance(info, dict) else {}
            model = record.get("model") or payload.get("model") or info.get("model")
            if isinstance(model, str) and model and (not changes or changes[-1][1] != model):
                changes.append([offset, model])
        if collect_images:
            try:
                opened_after = os.fstat(source.fileno())
            except OSError:
                opened_after = None
        else:
            opened_after = None
    try:
        after = path.stat() if collect_images else None
    except OSError:
        after = None
    candidate = None
    def file_identity(value: Any) -> tuple[int, int] | None:
        device = getattr(value, "st_dev", None)
        inode = getattr(value, "st_ino", None)
        try:
            return (int(device), int(inode)) if device not in (None, 0) and inode not in (None, 0) else None
        except (TypeError, ValueError):
            return None

    identity = file_identity(opened_before)
    if (suffix_complete and before is not None and after is not None and identity is not None
            and file_identity(opened_after) == identity
            and file_identity(before) == identity and file_identity(after) == identity
            and (opened_before.st_size, opened_before.st_mtime_ns) == (opened_after.st_size, opened_after.st_mtime_ns)
            and (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
            and read_end == after.st_size and after.st_size > start_offset):
        candidate = (start_offset, after.st_size, after.st_mtime_ns, identity[0], identity[1], suffix_images)
    return changes, candidate


def _integer_percent(value: Any) -> float | None:
    parsed = _safe_float(value)
    if parsed is None:
        return None
    return float(max(0, min(100, math.floor(parsed + 0.5))))


def _safe_time(engine: dict[str, Any], value: Any) -> dt.datetime | None:
    try:
        parsed = engine["parse_ts"](value)
    except (KeyError, TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dt.datetime) else None


def _utc_from_timestamp(engine: dict[str, Any], value: Any) -> dt.datetime | None:
    try:
        return dt.datetime.fromtimestamp(int(value), engine["UTC"])
    except (KeyError, OverflowError, OSError, TypeError, ValueError):
        return None


def _price_key(engine: dict[str, Any], model: str) -> str:
    key = engine["price_model_key"](model)
    return key if isinstance(key, str) else str(model)


def _is_auto_review(model: Any, kind: Any) -> bool:
    return model == "codex-auto-review" or kind == "auto-review"


def _period_totals(
    engine: dict[str, Any],
    store: Any,
    start: dt.datetime,
    end: dt.datetime,
    prices: dict[str, Any],
    include_auto: bool,
) -> dict[str, Any]:
    """Reprice paid text; include_auto is retained for caller compatibility."""

    models = prices.get("models") if isinstance(prices, dict) else None
    models = models if isinstance(models, dict) else {}
    usd = 0.0
    total_tokens = 0
    unpriced_tokens = 0
    spark_tokens = 0
    events = 0
    timeline_events: list[tuple[dt.datetime, float]] = []
    for event in store.materialized_events(start, end):
        model = str(event.get("model") or "")
        # Auto Review is free regardless of the formerly saved display option.
        if _is_auto_review(model, event.get("kind")):
            continue
        delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
        normalized_delta = engine["blank"]()
        for key, value in delta.items():
            if key in normalized_delta:
                try:
                    normalized_delta[key] = max(0, int(value or 0))
                except (TypeError, ValueError):
                    continue
        try:
            token_count = max(0, int(normalized_delta.get("total_tokens") or 0))
        except (TypeError, ValueError):
            token_count = 0
        if model == SPARK_MODEL:
            spark_tokens += token_count
            continue
        price = models.get(_price_key(engine, model))
        if not isinstance(price, dict):
            unpriced_tokens += token_count
            continue
        cost, _ = engine["calculate_cost"](normalized_delta, price)
        usd += float(cost)
        total_tokens += token_count
        events += 1
        event_time = _safe_time(engine, event.get("time"))
        if event_time is not None:
            timeline_events.append((event_time, float(cost)))
    timeline_events.sort(key=lambda item: item[0])
    running_usd = 0.0
    timeline = []
    for index, (event_time, cost) in enumerate(timeline_events):
        running_usd += cost
        timeline.append((event_time, running_usd, index + 1))
    return {
        "usd": usd,
        "total_tokens": total_tokens,
        "unpriced_tokens": unpriced_tokens,
        "spark_tokens": spark_tokens,
        "priced_text_event_count": events,
        "timeline": timeline,
    }


def _source_day(path: Path) -> dt.date | None:
    parts = path.parts
    for index in range(len(parts) - 2):
        try:
            return dt.date(int(parts[index]), int(parts[index + 1]), int(parts[index + 2]))
        except ValueError:
            continue
    match = re.search(r"rollout-(\d{4})-(\d{2})-(\d{2})T", path.name)
    if match:
        try:
            return dt.date(*map(int, match.groups()))
        except ValueError:
            pass
    return None


def _source_files(root: Path, start: dt.datetime, end: dt.datetime) -> list[Path]:
    """Limit image inspection to source day partitions that can touch a period."""

    start_day = (start - dt.timedelta(days=1)).date()
    end_day = (end + dt.timedelta(days=1)).date()
    files: list[Path] = []
    for tree_name in ("sessions", "archived_sessions"):
        tree = root / tree_name
        if not tree.exists():
            continue
        for path in tree.rglob("*.jsonl"):
            day = _source_day(path)
            if day is None or start_day <= day <= end_day:
                files.append(path)
    return files


def _indexed_source_files(store: Any, start: dt.datetime, end: dt.datetime) -> list[Path] | None:
    """Reuse the engine's durable source list instead of re-walking CODEX_HOME."""

    try:
        if getattr(store, "active_index_root", None):
            rows = store.db.execute("select path from file_state where source_root=?", (store.active_index_root,)).fetchall()
        else:
            rows = store.db.execute("select path from file_state").fetchall()
    except sqlite3.OperationalError as error:
        # A pre-index database has no durable file list yet.  Raw logs are the
        # only contract-approved source until that normal index state exists.
        if "no such table: file_state" not in str(error).lower():
            raise
        return None
    if not rows:
        return []
    start_day = (start - dt.timedelta(days=1)).date()
    end_day = (end + dt.timedelta(days=1)).date()
    files: list[Path] = []
    for (value,) in rows:
        path = Path(str(value))
        day = _source_day(path)
        if day is None or start_day <= day <= end_day:
            files.append(path)
    return files


def _image_event_time(line: bytes, engine: dict[str, Any]) -> tuple[dt.datetime | None, bool]:
    try:
        record = json.loads(line)
        payload = record.get("payload") if isinstance(record, dict) else None
        item = payload.get("item") if isinstance(payload, dict) else None
        if not isinstance(item, dict) or item.get("kind") != IMAGE_KIND:
            return None, False
        return _safe_time(engine, record.get("timestamp")), True
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None, True


def _set_low_read_priority(source: Any) -> None:
    """Apply an optional Windows low-priority hint to this read-only handle."""

    import sys

    if sys.platform != "win32":
        return
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        set_info = kernel32.SetFileInformationByHandle
        set_info.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD)
        set_info.restype = wintypes.BOOL
        # The API requires 8-byte alignment although the structure is a 4-byte enum.
        hint = ctypes.c_longlong(1)  # IoPriorityHintLow
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(source.fileno()))
        set_info(handle, 12, ctypes.byref(hint), 4)  # FileIoPriorityHintInfo
    except Exception:
        pass


def _scan_image_file(path: Path, engine: dict[str, Any]) -> tuple[list[str], bool]:
    times: list[str] = []
    complete = True
    try:
        with path.open("rb") as source:
            _set_low_read_priority(source)
            for line in source:
                if not IMAGE_KIND_BYTES.search(line):
                    continue
                timestamp, is_image_event = _image_event_time(line, engine)
                if not is_image_event:
                    continue
                if timestamp is None:
                    complete = False
                    continue
                times.append(engine["iso"](timestamp))
    except OSError:
        return [], False
    return times, complete


def _image_events(
    engine: dict[str, Any],
    store: Any,
    config: dict[str, Any],
    start: dt.datetime,
    end: dt.datetime,
) -> tuple[list[dt.datetime], bool]:
    """Read cached image-generation completions from raw local session logs."""

    root = engine["discover_home"](str(config.get("codex_home") or ""))
    if root is None:
        return [], False
    uncertain = False
    markers: list[dt.datetime] = []
    with store.lock:
        files = _indexed_source_files(store, start, end)
        if files is None:
            files = _source_files(Path(root), start, end)
        store.db.execute(
            "create table if not exists image_marker "
            "(path text primary key,mtime_ns integer not null,size integer not null,payload text not null,"
            "scan_version integer not null)"
        )
        try:
            store.db.execute("alter table image_marker add column scan_version integer not null default 1")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
        suffix_candidates = getattr(store, "_image_suffix_candidates", {})
        for path in files:
            try:
                stat = path.stat()
            except OSError:
                uncertain = True
                continue
            row = store.db.execute(
                "select mtime_ns,size,payload,scan_version from image_marker where path=?", (str(path),)
            ).fetchone()
            payload: list[str] | None = None
            if (
                row is not None
                and int(row[0]) == stat.st_mtime_ns
                and int(row[1]) == stat.st_size
                and int(row[3]) == IMAGE_MARKER_SCAN_VERSION
            ):
                try:
                    parsed = json.loads(row[2])
                    payload = parsed if isinstance(parsed, list) else None
                except (TypeError, ValueError, json.JSONDecodeError):
                    payload = None
            if payload is None:
                candidate = suffix_candidates.get(str(path))
                if candidate is not None:
                    start_offset, size, mtime_ns, device, inode, suffix_payload = candidate
                    if (start_offset == 0 and stat.st_size == size and stat.st_mtime_ns == mtime_ns
                            and (stat.st_dev, stat.st_ino) == (device, inode)):
                        payload = suffix_payload
                        store.db.execute(
                            "insert into image_marker(path,mtime_ns,size,payload,scan_version) values(?,?,?,?,?) "
                            "on conflict(path) do update set mtime_ns=excluded.mtime_ns,size=excluded.size,"
                            "payload=excluded.payload,scan_version=excluded.scan_version",
                            (str(path), stat.st_mtime_ns, stat.st_size,
                             json.dumps(payload, separators=(",", ":")), IMAGE_MARKER_SCAN_VERSION),
                        )
            if payload is None:
                payload, ok = _scan_image_file(path, engine)
                if not ok:
                    uncertain = True
                    continue
                store.db.execute(
                    "insert into image_marker(path,mtime_ns,size,payload,scan_version) values(?,?,?,?,?) "
                    "on conflict(path) do update set mtime_ns=excluded.mtime_ns,size=excluded.size,"
                    "payload=excluded.payload,scan_version=excluded.scan_version",
                    (str(path), stat.st_mtime_ns, stat.st_size, json.dumps(payload, separators=(",", ":")), IMAGE_MARKER_SCAN_VERSION),
                )
            for value in payload:
                parsed = _safe_time(engine, value)
                if parsed is not None and start <= parsed <= end:
                    markers.append(parsed)
        store.db.commit()
        if hasattr(store, "_image_suffix_candidates"):
            store._image_suffix_candidates.clear()
    return markers, not uncertain


def _interval_image_count(markers: list[dt.datetime], start: dt.datetime, end: dt.datetime) -> int:
    return sum(1 for marker in markers if start <= marker <= end)


def _format_money(value: float | None) -> str:
    if value is None:
        return "$—"
    if abs(value) < 1:
        return f"${value:,.3f}".rstrip("0").rstrip(".")
    if abs(value) < 10:
        return f"${value:,.2f}"
    return f"${value:,.0f}"


def _rate_observations(
    engine: dict[str, Any], store: Any, start: dt.datetime, end: dt.datetime, reset: dt.datetime
) -> list[tuple[dt.datetime, float]]:
    """Keep rising checkpoints after a same-cycle change beyond one-point jitter.

    A changed allowance can lower the percentage without changing reset_at or
    cumulative usage. Mixing checkpoints across that boundary fits two different
    percentage scales. Local records also alternate by one integer percentage
    point; retain the high-water checkpoints across those readings. A decrease
    beyond that one-point tolerance restarts calibration, keeping weekly usage.
    """
    reset_epoch = int(reset.timestamp())
    candidates: list[tuple[dt.datetime, float]] = []
    with store.lock:
        if getattr(store, "active_index_root", None):
            cursor = store.db.execute(
                "select r.observed_at,r.used_percent from indexed_rate r join file_state f on f.path=r.path "
                "where f.source_root=? and r.window_minutes=10080 and r.resets_at between ? and ? order by r.observed_at,r.rowid",
                (store.active_index_root, reset_epoch - 5, reset_epoch + 5),
            )
        else:
            cursor = store.db.execute(
                "select observed_at,used_percent from indexed_rate "
                "where window_minutes=10080 and resets_at between ? and ? order by observed_at,rowid",
                (reset_epoch - 5, reset_epoch + 5),
            )
        # Consume SQLite rows incrementally. The exact parse/filter below remains
        # authoritative for historical timestamp formats and out-of-cycle rows.
        try:
            for observed_at, raw_percent in cursor:
                observed = _safe_time(engine, observed_at)
                percent = _integer_percent(raw_percent)
                if observed is not None and percent is not None and start <= observed <= end:
                    candidates.append((observed, percent))
        finally:
            cursor.close()
    observations: list[tuple[dt.datetime, float]] = []
    highest = -1.0
    for observed, percent in sorted(candidates, key=lambda item: item[0]):
        if percent < highest - 1.0:
            observations.clear()
            highest = -1.0
        if percent <= highest:
            continue
        highest = percent
        observations.append((observed, percent))
    return observations


def _forecast_capacity(points: list[tuple[float, float]]) -> tuple[float | None, int]:
    """Fit a robust local slope as percentage checkpoints accumulate."""
    if not points:
        return None, 0
    recent = points[-12:]
    latest_percent, latest_amount = recent[-1]
    if latest_percent <= 0 or latest_amount <= 0:
        return None, len(recent)
    if latest_percent >= 100:
        return latest_amount, 1
    if len(recent) < 6 or latest_percent - recent[0][0] < 5:
        return latest_amount * 100.0 / latest_percent, 1
    slopes = [
        (amount_b - amount_a) / (percent_b - percent_a)
        for index, (percent_a, amount_a) in enumerate(recent)
        for percent_b, amount_b in recent[index + 1:]
        if percent_b > percent_a
    ]
    if not slopes:
        return None, len(recent)
    slope = statistics.median(slopes)
    intercept = statistics.median(amount - slope * percent for percent, amount in recent)
    estimate = intercept + 100.0 * slope
    if not math.isfinite(estimate) or slope <= 0 or estimate < latest_amount:
        return None, len(recent)
    return estimate, len(recent)


def _calibration_points(
    observations: list[tuple[dt.datetime, float]],
    timeline: list[tuple[dt.datetime, float, int]],
    image_markers: list[dt.datetime],
    latest_percent: float,
) -> list[tuple[float, float]]:
    """Pair each quota reading with usage that had already occurred then."""
    event_times = [item[0] for item in timeline]
    image_times = sorted(image_markers)
    points: list[tuple[float, float]] = []
    for observed, percent in observations:
        # A tolerated one-point readback must not remove the retained high-water
        # checkpoint or push an otherwise ready fit back into single-point mode.
        if percent < 10 or percent > latest_percent + 1.0:
            continue
        event_index = bisect.bisect_right(event_times, observed) - 1
        if event_index < 0:
            continue
        _, text_usd, event_count = timeline[event_index]
        image_count = bisect.bisect_right(image_times, observed)
        amount = text_usd + (4.0 * image_count * text_usd / event_count if image_count else 0.0)
        if amount > 0:
            points.append((percent, amount))
    return points


def _capacity_metadata(engine: dict[str, Any], raw: dict[str, Any], config: dict[str, Any], store: Any) -> dict[str, Any]:
    now = _safe_time(engine, raw.get("generated_at")) or dt.datetime.now(engine["UTC"])
    # Never let a formerly saved custom profile replace the agreed equivalent
    # scale displayed by this monitor.
    prices = EQUIVALENT_PRICES
    cycle = (raw.get("range") or {}).get("week_cycle") or {}
    current_reset = _safe_time(engine, cycle.get("reset_at"))
    image_scan_complete = False
    current_result: dict[str, Any] = {
        "available": False,
        "reason": "尚未得到可用于估算的本周期通用限额记录。",
        "used_percent": _safe_float(cycle.get("used_percent")),
        "image_generations": 0,
        "image_total_available": False,
    }
    cycle_available = cycle.get("available")
    reset_current = current_reset is not None and current_reset > now
    if current_reset is not None and not reset_current:
        current_result["reason"] = cycle.get("reason") if isinstance(cycle.get("reason"), str) and cycle.get("reason") else "本周期限额记录已过期，暂不做总额度外推。"
    if reset_current and (cycle_available is not False):
        start = current_reset - WEEK
        end = min(now, current_reset)
        used = _integer_percent(cycle.get("used_percent"))
        totals = _period_totals(engine, store, start, end, prices, True)
        image_markers, image_scan_complete = _image_events(engine, store, config, start, end)
        image_count = _interval_image_count(image_markers, start, end)
        current_result.update(
            {
                "used_percent": used,
                "text_usd": totals["usd"],
                "image_generations": image_count,
                "image_proxy_available": image_count == 0,
                "unpriced_tokens": totals["unpriced_tokens"],
                "spark_tokens": totals["spark_tokens"],
                "priced_text_event_count": totals["priced_text_event_count"],
            }
        )
        if not image_scan_complete:
            current_result["reason"] = "无法完整检查本周期图片生成，未外推总额度。"
        elif totals["unpriced_tokens"]:
            current_result["reason"] = "本周期存在未定价文本用量，未外推总额度。"
        elif image_count and not totals["priced_text_event_count"]:
            current_result["reason"] = f"本周期检测到 {image_count} 次图片生成，但没有可定价文本轮次，无法形成生图代理估算。"
        else:
            image_low = image_center = image_high = 0.0
            if image_count:
                text_average = totals["usd"] / totals["priced_text_event_count"]
                image_low = text_average * image_count * 3.0
                image_center = text_average * image_count * 4.0
                image_high = text_average * image_count * 5.0
            amount_center = totals["usd"] + image_center
            current_result.update(
                {
                    "image_usd_low": image_low,
                    "image_usd_center": image_center,
                    "image_usd_high": image_high,
                    "total_usd": amount_center,
                    "image_proxy_available": True,
                    "image_total_available": True,
                }
            )
            if amount_center <= 0.0:
                current_result["reason"] = "本周期尚无可形成美元等价的用量。"
            elif used is None or used < 10.0:
                current_result["reason"] = "通用额度使用率未知或低于 10%，暂不做总额度外推。"
            else:
                observations = _rate_observations(engine, store, start, end, current_reset)
                points = _calibration_points(observations, totals["timeline"], image_markers, used)
                centre, fit_point_count = _forecast_capacity(points)
                if centre is None:
                    current_result["reason"] = "本周期缺少可用于校准的同步使用率与用量记录。"
                else:
                    current_result.pop("reason", None)
                    current_result.update(
                        {
                            "available": True,
                            "center": centre,
                            "observation_count": len(points),
                            "fit_point_count": fit_point_count,
                            "estimate_method": (
                                "at_limit" if points[-1][0] >= 100 else
                                "single_point" if fit_point_count == 1 else "robust_fit"
                            ),
                        }
                    )

    return {
        "current": current_result,
        "text_scope": "文本用量按用户约定美元等价尺计算；图片生成按本周期普通文本轮次均价的 3–5 倍估算。",
        "account_scope": "基于本机当前 CODEX_HOME 日志，未按账户 ID 隔离。",
        "image_scan_complete": image_scan_complete,
    }


def _decorate(engine: dict[str, Any], raw: dict[str, Any], config: dict[str, Any], store: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or store is None:
        return raw
    capacity = _capacity_metadata(engine, raw, config, store)
    raw["capacity"] = capacity
    current = capacity["current"]
    raw["summary"] = dict(raw.get("summary") or {})
    # The returned summary drives all existing renderers. Spark remains outside
    # the general card and chart, while the total includes the image proxy only
    # when every detected image has a proxy value.
    if "text_usd" in current:
        if not current.get("image_total_available"):
            raw["summary"].pop("usd", None)
        else:
            raw["summary"]["usd"] = current.get("total_usd", current["text_usd"])
    raw["summary"]["text_usd"] = float(current.get("text_usd") or 0.0)
    raw["summary"]["image_generations"] = int(current.get("image_generations") or 0)
    raw["summary"]["image_usd_low"] = float(current.get("image_usd_low") or 0.0)
    raw["summary"]["image_usd_center"] = float(current.get("image_usd_center") or 0.0)
    raw["summary"]["image_usd_high"] = float(current.get("image_usd_high") or 0.0)
    raw["summary"]["unpriced_tokens"] = int(current.get("unpriced_tokens") or 0)
    raw["summary"]["spark_excluded_tokens"] = int(current.get("spark_tokens") or 0)
    if current.get("available"):
        raw["summary"]["estimatedQuota"] = _format_money(current["center"])
    return raw


def install(engine: dict[str, Any]) -> None:
    """Install pricing and capacity wrappers into the recovered engine globals."""

    previous_config = engine["Store"].config

    def migrate_price_profile(profile: Any) -> tuple[Any, bool]:
        # The display scale is set unconditionally by equivalent_config below;
        # do not retain any legacy price-profile migration path.
        return profile, False

    previous_price_key = engine["price_model_key"]
    previous_parse_file = engine["parse_file"]
    previous_replace_materialized = engine["Store"].replace_materialized
    previous_session_events = engine["session_events"]
    event_reads = contextvars.ContextVar("cost_monitor_event_reads", default=None)

    def events_from_records(records: Any) -> list[Any]:
        return [{"time": record[0], "model": record[1], "kind": record[2], "session": record[3],
                 "delta": dict(zip(engine["USAGE_KEYS"], record[4:]))} for record in records]

    def replace_materialized(
        self: Any, path: Path, stat: Any, prefix_hash: str, prefix_size: int,
        session: Any, offset: int | None = None, partial: bool = False,
    ) -> None:
        # The scanner captures stat before parsing, but the parser reads to EOF.
        # An active log can grow between those steps. Keep the stored snapshots
        # and cursor at the same complete-line boundary; read the rest next time.
        cursor = stat.st_size if offset is None else offset
        if session is not None:
            session.snapshots = [snapshot for snapshot in session.snapshots if snapshot.offset < cursor]
            if MODEL_CHANGES_KEY in session.meta:
                session.meta = dict(session.meta)
                session.meta[MODEL_CHANGES_KEY] = [change for change in session.meta[MODEL_CHANGES_KEY]
                                                 if change[0] < cursor]
        previous_replace_materialized(self, path, stat, prefix_hash, prefix_size, session, offset, partial)
        pending = _pending_image_suffixes.get()
        candidate = pending.pop(str(Path(path)), None) if pending is not None else None
        if (candidate is not None and session is not None and not partial
                and cursor == candidate[1] == stat.st_size
                and stat.st_mtime_ns == candidate[2]
                and (stat.st_dev, stat.st_ino) == candidate[3:5]):
            with self.lock:
                verified = getattr(self, "_image_suffix_candidates", None)
                if verified is None:
                    verified = {}
                    self._image_suffix_candidates = verified
                verified[str(Path(path))] = candidate

    def session_events(session: Any, start: dt.datetime, end: dt.datetime, warnings: list[Any]) -> Any:
        if MODEL_CHANGES_KEY not in session.meta:
            return previous_session_events(session, start, end, warnings)
        changes = session.meta[MODEL_CHANGES_KEY]
        groups: list[tuple[str, list[Any]]] = []
        model = "未知模型"
        change_index = 0
        for snapshot in session.snapshots:
            while change_index < len(changes) and changes[change_index][0] <= snapshot.offset:
                model = changes[change_index][1]
                change_index += 1
            if not groups or groups[-1][0] != model:
                groups.append((model, []))
            groups[-1][1].append(snapshot)
        events: list[Any] = []
        audit = collections.Counter()
        previous = None
        for model, snapshots in groups:
            segment = copy.copy(session)
            segment.model = model
            segment.kind = engine["classify"](model, session.meta)
            segment.snapshots = ([previous] if previous is not None else []) + snapshots
            segment_warnings: list[Any] = []
            segment_events, segment_audit = previous_session_events(segment, start, end, segment_warnings)
            if previous is not None:
                # Carry the previous cumulative snapshot into each model segment,
                # then remove only the engine output caused by that prefix.
                prefix = copy.copy(segment)
                prefix.snapshots = [previous]
                prefix_warnings: list[Any] = []
                prefix_events, prefix_audit = previous_session_events(prefix, start, end, prefix_warnings)
                segment_events = segment_events[len(prefix_events):]
                segment_warnings = segment_warnings[len(prefix_warnings):]
                segment_audit.subtract(prefix_audit)
            events.extend(segment_events)
            warnings.extend(segment_warnings)
            audit.update(segment_audit)
            last_snapshot = engine.get("last_contributing_snapshot")
            contributing = last_snapshot(snapshots) if callable(last_snapshot) else snapshots[-1]
            if contributing is not None:
                previous = contributing
        return events, +audit

    def materialized_events(self: Any, start: dt.datetime, end: dt.datetime) -> list[Any]:
        request = event_reads.get()
        cache = request[1] if request is not None and request[0] is self else None
        key = (start, end)
        records = None
        timed_records: list[Any] = []
        start_utc = start.astimezone(engine["UTC"])
        end_utc = end.astimezone(engine["UTC"])
        lower_day = start_utc.replace(hour=0, minute=0, second=0, microsecond=0) - dt.timedelta(days=1)
        upper_day = end_utc.replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=1)
        with self.lock:
            revision = None
            if cache is not None:
                # SQLite counters do not change on rollback; transaction reads
                # must remain uncached so rollback/savepoint rollback is visible.
                if isinstance(self.db, sqlite3.Connection) and not self.db.in_transaction:
                    # Same-connection writes and other-connection commits both
                    # invalidate a request's previous read. Capture before SELECT
                    # so a racing commit can only cause an extra read, not reuse
                    # an old result under a newer revision.
                    revision = (self.db, self.db.total_changes,
                                self.db.execute("pragma data_version").fetchone()[0])
                    cached = cache.get(key)
                    if cached is not None and cached[0] == revision:
                        records = cached[1]
                else:
                    cache = None
            if records is None:
                if getattr(self, "active_index_root", None):
                    cursor = self.db.execute(
                        "select e.time,e.model,e.kind,e.session,e.input_tokens,e.cached_input_tokens,e.cache_write_input_tokens,"
                        "e.output_tokens,e.reasoning_output_tokens,e.total_tokens from indexed_event e "
                        "join file_state f on f.path=e.path where f.source_root=? and e.time >= ? and e.time < ? order by e.rowid",
                        (self.active_index_root, engine["iso"](lower_day), engine["iso"](upper_day)),
                    )
                else:
                    cursor = self.db.execute(
                        "select time,model,kind,session,input_tokens,cached_input_tokens,cache_write_input_tokens,"
                        "output_tokens,reasoning_output_tokens,total_tokens from indexed_event "
                        "where time >= ? and time < ? order by rowid",
                        (engine["iso"](lower_day), engine["iso"](upper_day)),
                    )
                # Keep the SQLite cursor bounded instead of retaining a second
                # full-period list of raw rows alongside the derived records.
                seen: set[Any] = set()
                try:
                    for row in cursor:
                        # Free Auto Review and external DeepSeek usage do not consume the
                        # subscription's general quota. Keep their index history intact.
                        if _is_auto_review(row[1], row[2]):
                            continue
                        model_id = str(row[1] or "").strip().casefold().rsplit("/", 1)[-1]
                        if model_id == "deepseek" or model_id.startswith("deepseek-"):
                            continue
                        stamp = engine["parse_ts"](row[0])
                        if stamp is None or not start <= stamp < end:
                            continue
                        values = tuple(int(value) for value in row[4:])
                        # Continue filtering copies across files while keeping distinct
                        # models and kinds at the same timestamp and token delta.
                        record = (*row[:4], *values)
                        if record in seen:
                            continue
                        seen.add(record)
                        timed_records.append((stamp, record))
                finally:
                    cursor.close()
                seen.clear()
                if cache is not None:
                    after_read = (self.db, self.db.total_changes,
                                  self.db.execute("pragma data_version").fetchone()[0])
                    if self.db.in_transaction or after_read != revision:
                        cache = None
        if records is not None:
            return events_from_records(records)
        timed_records.sort(key=lambda item: item[0], reverse=True)
        records = tuple(record for _, record in timed_records)
        if cache is not None:
            # The recovered summarizer may mutate its list, events or deltas.
            # Retain only immutable scalar records and give each caller fresh data.
            cache[key] = (revision, records)
        return events_from_records(records)

    def price_model_key(model: str) -> str:
        if model == SPARK_MODEL:
            return "__spark_separate_bucket__"
        return previous_price_key(model)

    def parse_file(
        path: Path,
        source: str,
        warnings: list[dict[str, str]],
        start_offset: int = 0,
        base: Any = None,
        read_limit: int | None = None,
    ) -> list[Any]:
        sessions = previous_parse_file(path, source, warnings, start_offset, base, read_limit)
        baseline = _continued_log_baseline(Path(path), read_limit)
        sessions = _normalize_continued_snapshots(sessions, baseline, start_offset, base)
        if sessions:
            collect_images = start_offset == 0 and base is None
            changes, image_candidate = _log_model_changes(
                Path(path), start_offset, base, engine, collect_images, read_limit
            )
            if collect_images and image_candidate is not None:
                pending = _pending_image_suffixes.get()
                if pending is None:
                    pending = {}
                    _pending_image_suffixes.set(pending)
                pending[str(Path(path))] = image_candidate
            for session in sessions:
                session.meta = dict(session.meta)
                session.meta[MODEL_CHANGES_KEY] = changes
        return sessions

    engine["DEFAULT_PRICES"] = copy.deepcopy(EQUIVALENT_PRICES)
    engine["migrate_price_profile"] = migrate_price_profile
    engine["price_model_key"] = price_model_key
    engine["parse_file"] = parse_file
    engine["session_events"] = session_events
    engine["MATERIALIZED_INDEX_VERSION"] = "6"
    engine["Store"].replace_materialized = replace_materialized
    engine["Store"].materialized_events = materialized_events

    def equivalent_config(self: Any) -> dict[str, Any]:
        config = dict(previous_config(self))
        config["prices"] = copy.deepcopy(EQUIVALENT_PRICES)
        return config

    engine["Store"].config = equivalent_config

    refresh = engine.get("refresh_incremental_index")
    if callable(refresh):
        def wrapped_refresh(config: dict[str, Any], store: Any) -> Any:
            if store is None:
                return refresh(config, store)
            with store.lock:
                getattr(store, "_image_suffix_candidates", {}).clear()
            token = _pending_image_suffixes.set({})
            try:
                return refresh(config, store)
            except BaseException:
                with store.lock:
                    getattr(store, "_image_suffix_candidates", {}).clear()
                raise
            finally:
                _pending_image_suffixes.reset(token)

        engine["refresh_incremental_index"] = wrapped_refresh

    for name in ("scan_indexed_current_week", "scan_materialized"):
        original = engine.get(name)
        if not callable(original):
            continue

        def wrapped(config: dict[str, Any], params: dict[str, str], store: Any, _original: Any = original) -> dict[str, Any]:
            # A scan owns its event reads only until its result/exception returns.
            # Nested scans get a separate scope; ContextVar keeps concurrent scans
            # from sharing state without replacing methods on the Store instance.
            token = event_reads.set((store, {}))
            pending_token = _pending_image_suffixes.set({})
            try:
                return _decorate(engine, _original(config, params, store), config, store)
            finally:
                event_reads.reset(token)
                _pending_image_suffixes.reset(pending_token)
                if store is not None:
                    with store.lock:
                        getattr(store, "_image_suffix_candidates", {}).clear()

        engine[name] = wrapped
