"""One-shot headless refresh process for the native monitor host."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import stat
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

MAX_RESULT_BYTES = 1024 * 1024
MAX_ERROR_BYTES = 4096


def emit(payload: dict) -> None:
    data = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
    if len(data) > MAX_RESULT_BYTES:
        raise RuntimeError("refresh result exceeded the 1 MiB IPC limit")
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def error(message: str, code: int = 1) -> int:
    value = message.encode("utf-8", errors="replace")[:MAX_ERROR_BYTES]
    sys.stderr.buffer.write(value + b"\n")
    sys.stderr.buffer.flush()
    return code


def saved_window_geometry(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ("x", "y", "width", "height"):
        item = value.get(key)
        if isinstance(item, bool):
            return {}
        try:
            number = float(item)
        except (TypeError, ValueError, OverflowError):
            return {}
        if not math.isfinite(number) or number < -2_147_483_648 or number > 2_147_483_647:
            return {}
        if not number.is_integer():
            return {}
        result[key] = int(number)
    if result["width"] < 420 or result["height"] < 560:
        return {}
    return result


def failure_message(exc: Exception) -> str:
    if isinstance(exc, ValueError):
        return "Invalid worker scope; check the approved project path, database location, and settings."
    if isinstance(exc, PermissionError):
        return "Local refresh could not access the isolated database or Codex log directory."
    if exc.__class__.__module__ == "sqlite3":
        return "Local index refresh failed; check the isolated database file and available disk space."
    if isinstance(exc, RuntimeError):
        return "Weekly scan did not produce a complete result; check the saved Codex log source and local index."
    return "Local refresh failed; check the isolated database and Codex log access."


def ensure_rate_index(store) -> None:
    with store.lock:
        if store.db.in_transaction:
            raise RuntimeError("candidate index creation requires a completed refresh transaction")
        store.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_indexed_rate_window_reset_observed_percent "
            "ON indexed_rate(window_minutes,resets_at,observed_at,used_percent)"
        )
        store.db.commit()


def resolve_execution_scope(
    executable: Path,
    frozen: bool,
    project_root: Path,
    db_argument: Path | None,
    candidate_root_argument: Path | None,
    codex_home_argument: Path | None,
) -> dict[str, Path | str]:
    """Allow only the isolated candidate layout or the approved production layout."""
    executable = executable.resolve()
    project_root = project_root.resolve()
    candidate_root = candidate_root_argument.resolve() if candidate_root_argument else None

    if frozen:
        if executable.parent.name == "worker" and executable.parent.parent.name == "native-runtime":
            root = executable.parent.parent.parent
            if not (root / "CodexCostMonitor.exe").is_file():
                raise ValueError("production worker must be beside the installed application root")
            if candidate_root is not None:
                raise ValueError("production worker does not accept a candidate root")
            if codex_home_argument is not None:
                raise ValueError("production worker does not accept a Codex home override")
            expected_db = root / "data" / "monitor.sqlite3"
            try:
                data_info = (root / "data").stat(follow_symlinks=False)
            except OSError as exc:
                raise ValueError("production data directory must already exist") from exc
            data_path = root / "data"
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            if (
                not stat.S_ISDIR(data_info.st_mode)
                or getattr(data_info, "st_file_attributes", 0) & reparse_flag
                or data_path.resolve(strict=True) != data_path
            ):
                raise ValueError("production data directory must be a regular directory")
            try:
                file_info = expected_db.stat(follow_symlinks=False)
            except FileNotFoundError:
                file_info = None
            except OSError as exc:
                raise ValueError("production database path is inaccessible") from exc
            if file_info is not None and (
                not stat.S_ISREG(file_info.st_mode)
                or getattr(file_info, "st_file_attributes", 0) & reparse_flag
                or expected_db.resolve(strict=True) != expected_db
            ):
                raise ValueError("production database must be a regular file at the fixed path")
            if db_argument is not None:
                lexical_argument = Path(os.path.abspath(db_argument))
                resolved_argument = db_argument.resolve(strict=False)
                if lexical_argument != expected_db or resolved_argument != expected_db:
                    raise ValueError("production worker only accepts its fixed data/monitor.sqlite3 path")
            return {"mode": "production", "root": root, "db": expected_db}

        if executable.parent.name != "worker" or executable.parent.parent.name != "native":
            raise ValueError("frozen worker must run from an approved candidate or production layout")
        expected_root = executable.parents[2]
        if expected_root.parent.name != "build" or not expected_root.name.startswith("candidate-"):
            raise ValueError("frozen candidate worker must run from build/candidate-*")
        if candidate_root is not None and candidate_root != expected_root:
            raise ValueError("candidate root must be the directory containing this frozen worker")
        candidate_root = expected_root
    else:
        candidate_is_local_package = (
            project_root.name.startswith("candidate-")
            and project_root.parent.name == "build"
            and candidate_root == project_root
        )
        if candidate_is_local_package:
            candidate_root = project_root
        else:
            if candidate_root is None:
                raise ValueError("source-mode worker requires an isolated candidate root")
            project_build = (project_root / "build").resolve()
            try:
                candidate_root.relative_to(project_build)
            except ValueError as exc:
                raise ValueError("candidate root must be beneath the project build directory") from exc
            if candidate_root.parent != project_build or not candidate_root.name.startswith("candidate-"):
                raise ValueError("candidate root must be a direct build/candidate-* directory")

    if candidate_root is None:
        raise ValueError("isolated candidate root is required")
    if db_argument is None:
        raise ValueError("candidate worker requires an isolated database path")
    db_path = db_argument.resolve()
    try:
        db_common_root = Path(os.path.commonpath((str(candidate_root), str(db_path))))
    except ValueError as exc:
        raise ValueError("candidate root and database must share a volume") from exc
    if db_common_root != candidate_root:
        raise ValueError("database must be inside the isolated candidate root")
    return {"mode": "candidate", "root": candidate_root, "db": db_path}


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    result.add_argument(
        "--action",
        choices=("refresh", "ui-state", "set-stay-on-top", "save-window-geometry"),
        required=True,
    )
    result.add_argument("--db", type=Path)
    result.add_argument("--candidate-root", type=Path)
    result.add_argument("--codex-home", type=Path, help="isolated test override; normal launch uses saved settings")
    result.add_argument("--stay-on-top", choices=("0", "1"))
    result.add_argument("--x", type=int)
    result.add_argument("--y", type=int)
    result.add_argument("--width", type=int)
    result.add_argument("--height", type=int)
    return result


def run(args: argparse.Namespace) -> None:
    scope = resolve_execution_scope(
        Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__),
        bool(getattr(sys, "frozen", False)),
        PROJECT_ROOT,
        args.db,
        args.candidate_root,
        args.codex_home,
    )
    db_path = scope["db"]
    if args.action == "set-stay-on-top" and args.stay_on_top is None:
        raise ValueError("set-stay-on-top requires --stay-on-top 0 or 1")
    if args.action == "save-window-geometry" and None in (args.x, args.y, args.width, args.height):
        raise ValueError("save-window-geometry requires complete window geometry")

    import app

    app.DB_PATH = db_path
    app.DATA_DIR = db_path.parent
    store = app.Store()
    try:
        if args.action == "ui-state":
            geometry = saved_window_geometry(store.get("window_geometry", {}))
            emit({
                "ok": True,
                "protocol": 1,
                "stay_on_top": bool(store.get("stay_on_top", False)),
                "window_geometry": geometry,
            })
            return
        if args.action == "set-stay-on-top":
            store.set("stay_on_top", args.stay_on_top == "1")
            emit({"ok": True, "protocol": 1})
            return
        if args.action == "save-window-geometry":
            geometry = {
                "x": args.x,
                "y": args.y,
                "width": args.width,
                "height": args.height,
            }
            if geometry["width"] >= 420 and geometry["height"] >= 560:
                store.set("window_geometry", geometry)
            emit({"ok": True, "protocol": 1})
            return

        from monitor_presentation import BEIJING_TIME, headless_presentation, qml_summary

        config = store.config()
        if args.codex_home is not None:
            explicit_home = args.codex_home.resolve()
            if not explicit_home.is_dir():
                raise ValueError("explicit Codex home must be an existing directory")
            config["codex_home"] = str(explicit_home)
        effective_home = app.discover_home(str(config.get("codex_home") or ""))
        if args.codex_home is not None and Path(effective_home).resolve() != explicit_home:
            raise RuntimeError("scanner resolved an explicit Codex home to a different source")
        app.refresh_incremental_index(config, store)
        ensure_rate_index(store)
        raw = app.scan_indexed_current_week(config, {"range": "week_cycle"}, store)
        selected_range = raw.get("range") if isinstance(raw.get("range"), dict) else {}
        cycle = selected_range.get("week_cycle") if isinstance(selected_range.get("week_cycle"), dict) else {}
        if selected_range.get("name") != "week_cycle":
            raise RuntimeError("scanner did not return the required week_cycle range")
        if cycle.get("available") and (not cycle.get("start") or not cycle.get("end")):
            raise RuntimeError("available week_cycle is missing its time boundaries")
        result = qml_summary(headless_presentation(raw))

        saved_geometry = saved_window_geometry(store.get("window_geometry", {}))
        emit({
            "ok": True,
            "protocol": 1,
            "range": {"name": "week_cycle", "start": cycle.get("start"), "end": cycle.get("end")},
            "status": "更新于 " + dt.datetime.now(BEIJING_TIME).strftime("%m-%d %H:%M"),
            "summary": result,
            "codex_home": str(Path(effective_home).resolve()) if effective_home else "",
            "ui_state": {
                "stay_on_top": bool(store.get("stay_on_top", False)),
                "window_geometry": saved_geometry,
            },
        })
    finally:
        store.db.close()


def main() -> int:
    args = parser().parse_args()
    try:
        run(args)
        return 0
    except Exception as exc:
        return error(failure_message(exc))


if __name__ == "__main__":
    raise SystemExit(main())
