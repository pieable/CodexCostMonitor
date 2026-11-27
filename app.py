"""Source engine and compatibility entry point for the native usage monitor."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
import threading
import collections
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
_RUN_DIRECTLY = __name__ == "__main__"
DATA_DIR = APP_DIR / "data"
DB_PATH = DATA_DIR / "monitor.sqlite3"
UTC = dt.timezone.utc
SH = dt.timezone(dt.timedelta(hours=8))
USAGE_KEYS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
SPARK_MODEL = "gpt-5.3-codex-spark"
DEFAULT_PRICES = {
    "version": 12,
    "name": "用户约定的美元等价尺度（非账单）",
    "models": {
        "gpt-5.6-sol": {"input": 4.0, "cached_read": 0.4, "cache_write": 5.0, "output": 20.0},
        "gpt-5.6-terra": {"input": 2.0, "cached_read": 0.2, "cache_write": 1.25, "output": 5.0},
        "gpt-5.6-luna": {"input": 0.1, "cached_read": 0.01, "cache_write": 0.125, "output": 0.5},
        "gpt-6-astra": {"input": 10.0, "cached_read": 1.0, "cache_write": 12.5, "output": 50.0},
        "gpt-6-sol": {"input": 2.0, "cached_read": 0.2, "cache_write": 2.5, "output": 10.0},
        "gpt-6-luna": {"input": 0.1, "cached_read": 0.01, "cache_write": 0.125, "output": 0.5},
        "gpt-6.1-sol": {"input": 2.0, "cached_read": 0.1, "cache_write": 2.5, "output": 10.0},
        "gpt-6.1-terra": {"input": 1.0, "cached_read": 0.05, "cache_write": 1.25, "output": 5.0},
        "gpt-6.2-sol": {"input": 2.0, "cached_read": 0.1, "cache_write": 2.5, "output": 10.0},
        "gpt-6.2-astra": {"input": 8.0, "cached_read": 0.4, "cache_write": 10.0, "output": 40.0},
    },
}
MATERIALIZED_INDEX_VERSION = "6"


def iso(value: dt.datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    normalized = value.astimezone(UTC)
    timespec = "microseconds" if normalized.microsecond else "seconds"
    return normalized.isoformat(timespec=timespec).replace("+00:00", "Z")


def _storage_iso(value: dt.datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_ts(value: Any) -> dt.datetime | None:
    if isinstance(value, (int, float)):
        try:
            return dt.datetime.fromtimestamp(value, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=SH).astimezone(UTC)
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def ints(mapping: Any) -> dict[str, int]:
    source = mapping if isinstance(mapping, dict) else {}
    aliases = {
        "input_tokens": ("input_tokens",),
        "cached_input_tokens": ("cached_input_tokens", "cache_read_input_tokens"),
        "cache_write_input_tokens": ("cache_write_input_tokens",),
        "output_tokens": ("output_tokens",),
        "reasoning_output_tokens": ("reasoning_output_tokens",),
        "total_tokens": ("total_tokens",),
    }
    result = {}
    for key, names in aliases.items():
        try:
            result[key] = max(0, int(next((source[n] for n in names if n in source), 0)))
        except (TypeError, ValueError, OverflowError):
            result[key] = 0
    return result


def rate_limits_only(raw: Any) -> dict:
    if not isinstance(raw, dict) or raw.get("limit_id") != "codex":
        return {}
    primary = raw.get("primary")
    if not isinstance(primary, dict) or primary.get("window_minutes") != 10080:
        return {}
    value = dict(primary)
    try:
        value["used_percent"] = float(value["used_percent"])
    except (KeyError, TypeError, ValueError):
        value["used_percent"] = None
    return {"primary": value}


def add(a: dict, b: dict) -> dict:
    result = blank()
    for key in USAGE_KEYS:
        result[key] = int(a.get(key, 0)) + int(b.get(key, 0))
    return result


def blank() -> dict[str, int]:
    return dict.fromkeys(USAGE_KEYS, 0)


def model_family(model: Any) -> str:
    name = str(model or "未知模型").strip()
    return name or "未知模型"


def price_model_key(model: Any) -> str:
    return str(model or "")


def classify(model: Any, meta: dict | None) -> str:
    if str(model or "").casefold() == "codex-auto-review":
        return "auto-review"
    source = meta if isinstance(meta, dict) else {}
    if str(source.get("thread_source") or "").casefold() == "guardian_review":
        return "auto-review"
    return "text"


@dataclass
class Snapshot:
    time: dt.datetime
    usage: dict[str, int]
    context: Any
    line: int
    source: str
    meta: dict = field(default_factory=dict)
    offset: int = 0


@dataclass
class Session:
    sid: str
    model: str
    kind: str
    meta: dict
    snapshots: list[Snapshot]


def calculate_cost(delta: dict, price: dict | None) -> tuple[float, int]:
    if not price:
        return 0.0, int(delta.get("total_tokens", 0))
    cached = max(0, int(delta.get("cached_input_tokens", 0)))
    written = max(0, int(delta.get("cache_write_input_tokens", 0)))
    uncached = max(0, int(delta.get("input_tokens", 0)) - cached - written)
    cost = (
        uncached * price.get("input", 0)
        + cached * price.get("cached_read", 0)
        + written * price.get("cache_write", 0)
        + int(delta.get("output_tokens", 0)) * price.get("output", 0)
    ) / 1_000_000
    return cost, int(delta.get("total_tokens", 0))


def migrate_price_profile(profile: Any) -> tuple[Any, bool]:
    return profile, False


class Store:
    def __init__(self):
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        self.db.row_factory = None
        self.lock = threading.RLock()
        self.db.executescript("""
            create table if not exists settings(key text primary key,value text not null);
            create table if not exists file_cache(
                path text primary key,mtime_ns integer not null,size integer not null,payload text not null
            );
            create table if not exists file_state(
                path text primary key,mtime_ns integer not null default 0,size integer not null,
                prefix_hash text not null,prefix_size integer not null default 0,offset integer not null default 0,
                partial integer not null default 0,source_root text not null default ''
            );
            create table if not exists usage_snapshot(path text primary key,payload text not null);
            create table if not exists indexed_event(
                path text not null,seq integer not null,time text not null,model text not null,kind text not null,
                session text not null,input_tokens integer not null,cached_input_tokens integer not null,
                cache_write_input_tokens integer not null,output_tokens integer not null,
                reasoning_output_tokens integer not null,total_tokens integer not null,primary key(path,seq)
            );
            create index if not exists indexed_event_time on indexed_event(time);
            create table if not exists indexed_rate(
                path text not null,seq integer not null,observed_at text not null,window_minutes integer not null,
                resets_at integer not null,used_percent real,primary key(path,seq)
            );
            create index if not exists indexed_rate_observed on indexed_rate(observed_at);
        """)
        columns = {r[1] for r in self.db.execute("pragma table_info(file_state)")}
        if "prefix_size" not in columns: self.db.execute("alter table file_state add column prefix_size integer not null default 0")
        if "mtime_ns" not in columns: self.db.execute("alter table file_state add column mtime_ns integer not null default 0")
        if "source_root" not in columns: self.db.execute("alter table file_state add column source_root text not null default ''")
        self.db.commit()
        self.active_index_root: str | None = None

    def get(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("select value from settings where key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except (ValueError, TypeError):
            return default

    def set(self, key: str, value: Any) -> None:
        self.db.execute(
            "insert into settings values(?,?) on conflict(key) do update set value=excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )
        self.db.commit()

    def config(self) -> dict:
        return {
            "codex_home": self.get("codex_home", ""),
            "prices": DEFAULT_PRICES,
            "include_auto": False,
        }

    def file_state(self, path: Path) -> dict | None:
        row = self.db.execute(
            "select mtime_ns,size,prefix_hash,prefix_size,offset,partial,source_root "
            "from file_state where path=?",
            (os.path.normcase(str(Path(path).resolve())),),
        ).fetchone()
        if not row:
            return None
        names = ("mtime_ns", "size", "prefix_hash", "prefix_size", "offset", "partial", "source_root")
        return dict(zip(names, row))

    def usage_snapshot(self, path: Path) -> Session | None:
        row = self.db.execute(
            "select payload from usage_snapshot where path=?",
            (os.path.normcase(str(Path(path).resolve())),),
        ).fetchone()
        if not row:
            return None
        value = json.loads(row[0])
        snaps = [
            Snapshot(
                parse_ts(snapshot["time"]),
                snapshot["usage"],
                snapshot.get("context"),
                snapshot["line"],
                snapshot.get("source", ""),
                snapshot.get("meta", {}),
                snapshot.get("offset", 0),
            )
            for snapshot in value["snapshots"]
        ]
        return Session(value["sid"], value["model"], value["kind"], value["meta"], snaps)

    def replace_materialized(self, path: Path, stat: Any, prefix_hash: str, prefix_size: int, session: Session | None,
                             offset: int | None = None, partial: bool = False) -> None:
        path = Path(path)
        cursor = stat.st_size if offset is None else offset
        with self.lock, self.db:
            key = os.path.normcase(str(path.resolve()))
            self.db.execute("delete from indexed_event where path=?", (key,))
            self.db.execute("delete from indexed_rate where path=?", (key,))
            if session:
                payload = {
                    "sid": session.sid,
                    "model": session.model,
                    "kind": session.kind,
                    "meta": session.meta,
                    "snapshots": [
                        {
                            "time": iso(snapshot.time),
                            "usage": snapshot.usage,
                            "context": snapshot.context,
                            "line": snapshot.line,
                            "source": snapshot.source,
                            "meta": snapshot.meta,
                            "offset": snapshot.offset,
                        }
                        for snapshot in session.snapshots
                    ],
                }
                self.db.execute(
                    "insert into usage_snapshot values(?,?) "
                    "on conflict(path) do update set payload=excluded.payload",
                    (key, json.dumps(payload, separators=(",", ":"))),
                )
                events, _ = session_events(session, dt.datetime.min.replace(tzinfo=UTC), dt.datetime.max.replace(tzinfo=UTC), [])
                for sequence, event in enumerate(events):
                    delta = event["delta"]
                    self.db.execute(
                        "insert into indexed_event values(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            key,
                            sequence,
                            event["time"],
                            event["model"],
                            event["kind"],
                            event["session"],
                            *(delta[field] for field in USAGE_KEYS),
                        ),
                    )
                for sequence, rate in enumerate(session.meta.get("_rates", [])):
                    self.db.execute(
                        "insert into indexed_rate values(?,?,?,?,?,?)",
                        (key, sequence, rate[0], rate[1], rate[2], rate[3]),
                    )
            else:
                self.db.execute("delete from usage_snapshot where path=?", (key,))
            source_root = self.active_index_root or ""
            self.db.execute(
                "insert into file_state(path,mtime_ns,size,prefix_hash,prefix_size,offset,partial,source_root) "
                "values(?,?,?,?,?,?,?,?) on conflict(path) do update set "
                "mtime_ns=excluded.mtime_ns,size=excluded.size,prefix_hash=excluded.prefix_hash,"
                "prefix_size=excluded.prefix_size,offset=excluded.offset,partial=excluded.partial,"
                "source_root=excluded.source_root",
                (key, stat.st_mtime_ns, stat.st_size, prefix_hash, prefix_size, cursor, int(partial), source_root),
            )

    def ensure_index_version(self) -> None:
        old = self.get("materialized_index_version")
        if str(old) != str(MATERIALIZED_INDEX_VERSION):
            with self.db:
                for table in ("indexed_event", "indexed_rate", "file_state", "usage_snapshot", "file_cache"):
                    self.db.execute(f"delete from {table}")
                self.db.execute(
                    "insert into settings values('materialized_index_version',?) "
                    "on conflict(key) do update set value=excluded.value",
                    (MATERIALIZED_INDEX_VERSION,),
                )

    def materialized_events(self, start: dt.datetime, end: dt.datetime) -> list[dict]:
        rows = self.db.execute("select time,model,kind,session,input_tokens,cached_input_tokens,cache_write_input_tokens,output_tokens,reasoning_output_tokens,total_tokens from indexed_event order by rowid")
        out = []
        seen = set()
        for row in rows:
            stamp = parse_ts(row[0])
            key = tuple(row)
            if stamp and start <= stamp < end and key not in seen:
                seen.add(key)
                out.append({
                    "time": row[0],
                    "model": row[1],
                    "kind": row[2],
                    "session": row[3],
                    "delta": dict(zip(USAGE_KEYS, row[4:])),
                })
        return sorted(out, key=lambda event: parse_ts(event["time"]), reverse=True)


def discover_home(saved: str = "") -> Path:
    if saved:
        path = Path(saved).expanduser()
        if path.is_dir():
            return path.resolve()
        raise ValueError("configured Codex home is unavailable")
    env = os.environ.get("CODEX_HOME")
    candidates = [Path(env)] if env else []
    candidates += [Path.home() / ".codex"]
    return next((p.resolve() for p in candidates if p.is_dir()), Path.home() / ".codex")


def source_files(home: Path) -> list[Path]:
    files = []
    for folder in (Path(home) / "sessions", Path(home) / "archived_sessions"):
        if folder.is_dir():
            files.extend(folder.rglob("*.jsonl"))
    return files


def get_at(obj: Any, *keys: str, default=None):
    for key in keys:
        if not isinstance(obj, dict):
            return default
        obj = obj.get(key)
    return obj if obj is not None else default


def parse_file(path: Path, source: str, warnings: list, start_offset: int = 0, base: Any = None, read_limit: int | None = None) -> list[Session]:
    path = Path(path)
    limit = read_limit if read_limit is not None else path.stat().st_size
    with path.open("rb") as f:
        f.seek(start_offset)
        data = f.read(max(0, limit - start_offset))
    complete = data.rfind(b"\n") + 1
    data = data[:complete]
    sid = path.stem
    model = "未知模型"
    kind = "user root"
    meta = {}
    snaps = []
    if base:
        sid, model, kind = base.sid, base.model, base.kind
        meta = dict(base.meta)
        snaps = list(base.snapshots)
    rates = list(meta.get("_rates", []))
    cursor = start_offset
    for line_no, line in enumerate(data.splitlines(keepends=True), 1):
        line_start = cursor
        cursor += len(line)
        try:
            rec = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            warnings.append({"path": str(path), "reason": "无效 JSON 行"})
            continue
        if not isinstance(rec, dict):
            warnings.append({"path": str(path), "reason": "JSON 行不是对象"})
            continue
        typ = rec.get("type")
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        stamp = parse_ts(rec.get("timestamp") or rec.get("time"))
        if typ=="session_meta":
            sid = str(payload.get("id") or payload.get("session_id") or sid)
            model = str(payload.get("model") or model)
            kind = str(payload.get("thread_source") or kind)
            if payload.get("thread_source"):
                meta["thread_source"] = str(payload["thread_source"])
        if typ in ("turn_context", "session_meta"):
            model = str(payload.get("model") or get_at(payload, "thread_settings", "model", default=model) or model)
        info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
        total_usage = info.get("total_token_usage") if isinstance(info, dict) else None
        if payload.get("type")=="token_count" and stamp and isinstance(total_usage,dict):
            usage = ints(total_usage)
            last = ints(info.get("last_token_usage"))
            if info.get("model"):
                model = str(info["model"])
            snaps.append(Snapshot(stamp, usage, last or None, line_no, source, {}, line_start))
        raw_rate = payload.get("rate_limits") or info.get("rate_limits")
        if isinstance(raw_rate,dict):
            selected = rate_limits_only(raw_rate)
            primary = selected.get("primary")
            if primary and stamp:
                try:
                    reset = int(primary.get("resets_at"))
                    window = int(primary.get("window_minutes"))
                    percent = primary.get("used_percent")
                except (ValueError, TypeError):
                    continue
                rates.append((_storage_iso(stamp), window, reset, percent))
    meta["_rates"] = rates
    return [Session(sid, model, kind, meta, snaps)]


def load_sessions(home: Path, store: Store | None = None) -> list[Session]:
    out = []
    warnings = []
    for path in sorted(source_files(Path(home))):
        try:
            out.extend(parse_file(path, "sessions", warnings))
        except OSError:
            continue
    return out


def is_marker(delta: dict, snapshot: Snapshot) -> bool:
    return not any(delta.get(key, 0) for key in USAGE_KEYS)


def inherited_first_snapshot(s: Session) -> dict | None:
    if not s.snapshots:
        return None
    snapshot = s.snapshots[0]
    return snapshot.context if isinstance(snapshot.context, dict) else None


def session_events(s: Session, start: dt.datetime, end: dt.datetime, warnings: list) -> tuple[list[dict],dict]:
    events = []
    audit = {"resets": 0, "markers": 0, "cache_exceeds_input": 0}
    previous = None
    for snapshot in s.snapshots:
        current = snapshot.usage
        if previous is None:
            delta = current.copy()
        else:
            delta = {key: current[key] - previous[key] for key in USAGE_KEYS}
            if any(value < 0 for value in delta.values()):
                audit["resets"] += 1
                delta = current.copy()
        if delta["cached_input_tokens"] > delta["input_tokens"]:
            audit["cache_exceeds_input"] += 1
        total_only_marker = snapshot.context is not None and not any(
            delta[key] for key in USAGE_KEYS[:-1]
        )
        if not any(delta.values()) or total_only_marker:
            audit["markers"] += 1
            continue
        previous = current
        if start <= snapshot.time < end:
            events.append({
                "time": iso(snapshot.time),
                "model": model_family(s.model),
                "kind": classify(s.model, s.meta),
                "session": s.sid,
                "delta": delta,
            })
    return events, collections.Counter(audit)


def last_contributing_snapshot(snapshots: list[Snapshot]) -> Snapshot | None:
    previous = None
    last = None
    for snapshot in snapshots:
        current = snapshot.usage
        if previous is None:
            delta = current.copy()
        else:
            delta = {key: current[key] - previous[key] for key in USAGE_KEYS}
            if any(value < 0 for value in delta.values()):
                delta = current.copy()
        marker = not any(delta.values()) or (
            snapshot.context is not None and not any(delta[key] for key in USAGE_KEYS[:-1])
        )
        if not marker:
            previous = current
            last = snapshot
    return last


def calculate_totals(events: list, config: dict) -> dict:
    summary = {"usd": 0.0, "total_tokens": 0, "events": len(events), "models": []}
    models = {}
    prices = config.get("prices", DEFAULT_PRICES).get("models", {})
    for event in events:
        model = event["model"]
        delta = event["delta"]
        cost, _ = calculate_cost(delta, prices.get(model))
        model_summary = models.setdefault(
            model,
            {"model": model, "events": 0, "usd": 0.0, "total_tokens": 0},
        )
        model_summary["events"] += 1
        model_summary["usd"] += cost
        model_summary["total_tokens"] += delta.get("total_tokens", 0)
        summary["usd"] += cost
        summary["total_tokens"] += delta.get("total_tokens", 0)
    summary["models"] = list(models.values())
    return summary


def latest_week_cycle(store: Store, now: dt.datetime) -> dict:
    return store.materialized_cycle(now)


def refresh_incremental_index(config: dict, store: Store) -> tuple[int,list,dict]:
    store.ensure_index_version()
    root = discover_home(str(config.get("codex_home") or ""))
    warnings = []
    changed = 0
    active_root = os.path.normcase(str(root.resolve()))
    store.active_index_root = active_root
    legacy_paths = store.db.execute(
        "select path from file_state where source_root=''"
    ).fetchall()
    source_roots = tuple(
        (root / folder).resolve()
        for folder in ("sessions", "archived_sessions")
    )
    for (stored_path,) in legacy_paths:
        try:
            resolved_path = Path(stored_path).resolve()
            belongs_to_source = any(
                resolved_path.is_relative_to(source_root)
                for source_root in source_roots
            )
        except (OSError, ValueError):
            belongs_to_source = False
        if belongs_to_source:
            store.db.execute(
                "update file_state set source_root=? where path=? and source_root=''",
                (active_root, stored_path),
            )
    if legacy_paths:
        store.db.commit()
    paths = source_files(root) if root.exists() else []
    for path in paths:
        try:
            stat = path.stat()
            existing = store.file_state(path)
            if existing and existing["size"] == stat.st_size and existing["mtime_ns"] == stat.st_mtime_ns:
                if existing.get("source_root") != active_root:
                    store.db.execute(
                        "update file_state set source_root=? where path=?",
                        (active_root, os.path.normcase(str(path.resolve()))),
                    )
                    store.db.commit()
                continue
            prefix_size = min(stat.st_size, 4096)
            with path.open("rb") as file:
                prefix_hash = hashlib.sha256(file.read(prefix_size)).hexdigest()
            base = None
            start = 0
            can_append = (
                existing
                and stat.st_size >= existing["size"]
                and existing["prefix_hash"] == prefix_hash
                and existing["offset"] <= stat.st_size
            )
            if can_append:
                start = existing["offset"]
                base = store.usage_snapshot(path)
            sessions = parse_file(path, "sessions", warnings, start, base, stat.st_size)
            session = sessions[0] if sessions else None
            with path.open("rb") as file:
                data = file.read(stat.st_size)
            offset = data.rfind(b"\n") + 1
            store.replace_materialized(
                path,
                stat,
                prefix_hash,
                prefix_size,
                session,
                offset,
                offset < stat.st_size,
            )
            changed += 1
        except (OSError, sqlite3.Error) as exc:
            warnings.append({"path": str(path), "reason": str(exc)})
    return changed, warnings, {"files": len(paths)}


def _materialized_root_cycle(self: Store, now: dt.datetime) -> dict:
    active_index_root=getattr(self,"active_index_root",None)
    with self.lock:
        if active_index_root:
            cursor = self.db.execute(
                "select r.rowid,r.observed_at,r.resets_at,r.used_percent "
                "from indexed_rate r join file_state f on f.path=r.path "
                "where f.source_root=? and r.window_minutes=10080",
                (active_index_root,),
            )
        else:
            cursor = self.db.execute(
                "select rowid,observed_at,resets_at,used_percent "
                "from indexed_rate where window_minutes=10080"
            )
        try:
            rows=list(cursor)
        finally:
            cursor.close()
    valid = [
        (parsed, int(row[0]), row[1], row[2], row[3])
        for row in rows
        if (parsed := parse_ts(row[1])) is not None
    ]
    if not valid:
        return {"available": False, "reason": "尚未观测到本周通用限额记录。"}
    _, _, observed, reset, percent = max(valid, key=lambda row: (row[0], -row[1]))
    reset_at = dt.datetime.fromtimestamp(reset, UTC)
    start = reset_at - dt.timedelta(days=7)
    return {
        "available": reset_at > now,
        "observed_at": observed,
        "start": iso(start),
        "end": iso(now),
        "reset_at": iso(reset_at),
        "used_percent": percent,
    }
Store.materialized_cycle=_materialized_root_cycle


def scan_indexed_current_week(config: dict, params: dict, store: Store, _original=None) -> dict:
    if _original is not None:
        return _original(config, params, store)
    now = dt.datetime.now(UTC)
    cycle = store.materialized_cycle(now)
    if cycle.get("start"): start=parse_ts(cycle["start"])
    elif cycle.get("reset_at"): start=parse_ts(cycle["reset_at"])-dt.timedelta(days=7)
    else:start=now-dt.timedelta(days=7)
    end = min(now, parse_ts(cycle["reset_at"])) if cycle.get("reset_at") else now
    if cycle.get("available"):
        from quota_logic import _image_events
        _image_events(globals(), store, config, start, end)
    events = store.materialized_events(start, end)
    summary = calculate_totals(events, config)
    raw = {
        "generated_at": iso(now),
        "range": {"name": "week_cycle", "week_cycle": cycle},
        "summary": summary,
        "models": summary["models"],
        "events": events[:200],
        "capacity": {},
    }
    return raw


def scan_materialized(config: dict, params: dict, store: Store) -> dict:
    return scan_indexed_current_week(config, params, store)


def scan(config: dict, params: dict, store: Store) -> dict:
    return scan_indexed_current_week(config, params, store)


def main() -> int:
    return 0


import quota_logic
quota_logic.install(globals())

if _RUN_DIRECTLY:
    raise SystemExit(main())
