from __future__ import annotations

import datetime as dt
import importlib
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock


class _CursorGuard:
    def __init__(self, cursor, sql: str):
        self._cursor = cursor
        self._sql = sql.lower()
        self.closed = False

    def fetchall(self):
        if "from indexed_event" in self._sql or "from indexed_rate" in self._sql:
            raise AssertionError("indexed reads must consume SQLite cursors incrementally")
        return self._cursor.fetchall()

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._cursor)

    def close(self):
        self.closed = True
        self._cursor.close()

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _DatabaseGuard:
    def __init__(self, connection):
        self._connection = connection
        self.last_cursor = None

    def execute(self, sql, parameters=()):
        if "from indexed_event" in sql.lower():
            plan = self._connection.execute("explain query plan " + sql, parameters).fetchall()
            self._plan = " ".join(str(row) for row in plan)
            if "indexed_event_time" not in self._plan:
                raise AssertionError(f"materialized_events must use indexed_event_time: {self._plan}")
        cursor = self._connection.execute(sql, parameters)
        self.last_cursor = _CursorGuard(cursor, sql)
        return self.last_cursor

    def __getattr__(self, name):
        return getattr(self._connection, name)


class MaterializedEventReadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = importlib.import_module("app")

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.db_path_patch = mock.patch.object(self.engine, "DB_PATH", Path(self.temporary.name) / "monitor.sqlite3")
        self.db_path_patch.start()
        self.addCleanup(self.db_path_patch.stop)
        self.store = self.engine.Store()
        self.addCleanup(self.store.db.close)
        self.start = dt.datetime(2026, 10, 5, tzinfo=self.engine.UTC)
        self.end = self.start + dt.timedelta(days=7)
        self.conn = self.store.db

    def add_event(self, stamp, model="gpt-6-sol", kind="text", session="session", tokens=1):
        self.conn.execute(
            "insert into indexed_event(path,seq,time,model,kind,session,input_tokens,cached_input_tokens,"
            "cache_write_input_tokens,output_tokens,reasoning_output_tokens,total_tokens) "
            "values(?,0,?,?,?,?,?,?,?,?,?,?)",
            (session, stamp, model, kind, session, tokens, 0, 0, 0, 0, tokens),
        )

    def test_reads_only_requested_time_range_and_preserves_dedup_and_order(self):
        # A large old history makes a table scan observable while keeping this test local.
        self.conn.executemany(
            "insert into indexed_event(path,seq,time,model,kind,session,input_tokens,cached_input_tokens,"
            "cache_write_input_tokens,output_tokens,reasoning_output_tokens,total_tokens) "
            "values(?,?,?,?,?,?,?,?,?,?,?,?)",
            [(f"history-{idx}", 0, f"2020-01-{day:02d}T00:00:00Z", "gpt-6-sol", "text", f"old-{idx}", 1, 0, 0, 0, 0, 1)
             for idx, day in enumerate(list(range(1, 29)) * 4)],
        )
        inside = self.engine.iso(self.start + dt.timedelta(hours=2))
        duplicate = (inside, "gpt-6-sol", "text", "same", 3, 0, 0, 0, 0, 3)
        self.conn.executemany(
            "insert into indexed_event(path,seq,time,model,kind,session,input_tokens,cached_input_tokens,"
            "cache_write_input_tokens,output_tokens,reasoning_output_tokens,total_tokens) "
            "values(?,?,?,?,?,?,?,?,?,?,?,?)",
            [(f"in-range-{idx}", 0, *event) for idx, event in enumerate(
                [duplicate, duplicate,
                 (inside, "gpt-6.1-sol", "text", "same", 3, 0, 0, 0, 0, 3),
                 (inside, "gpt-6-sol", "image", "same", 3, 0, 0, 0, 0, 3),
                 (inside.removesuffix("Z") + ".000000Z", "gpt-6-sol", "text", "same-format-a", 1, 0, 0, 0, 0, 1),
                 (inside, "gpt-6-sol", "text", "same-format-b", 1, 0, 0, 0, 0, 1),
                 (self.engine.iso(self.start), "gpt-6-sol", "text", "left", 1, 0, 0, 0, 0, 1),
                 (self.engine.iso(self.start + dt.timedelta(milliseconds=500)), "gpt-6-sol", "text", "left-fraction", 1, 0, 0, 0, 0, 1),
                 (self.engine.iso(self.end), "gpt-6-sol", "text", "right", 1, 0, 0, 0, 0, 1),
                 (self.engine.iso(self.end + dt.timedelta(milliseconds=500)), "gpt-6-sol", "text", "right-fraction", 1, 0, 0, 0, 0, 1),
                 ("not-a-time", "gpt-6-sol", "text", "invalid", 1, 0, 0, 0, 0, 1)])],
        )
        self.store.db = _DatabaseGuard(self.conn)
        events = self.store.materialized_events(self.start, self.end)
        self.assertEqual(len(events), 7)
        self.assertEqual({(e["model"], e["kind"]) for e in events},
                         {("gpt-6-sol", "text"), ("gpt-6.1-sol", "text"), ("gpt-6-sol", "image")})
        self.assertEqual(sum(self.engine.parse_ts(e["time"]) == self.start for e in events), 1)
        self.assertEqual(sum(self.engine.parse_ts(e["time"]) == self.start + dt.timedelta(milliseconds=500) for e in events), 1)
        same_time = [e for e in events if self.engine.parse_ts(e["time"]) == self.start + dt.timedelta(hours=2)]
        self.assertEqual(len(same_time), 5)
        self.assertEqual([e["session"] for e in same_time],
                         ["same", "same", "same", "same-format-a", "same-format-b"])
        self.assertFalse(any(e["session"] in {"right", "right-fraction"} for e in events))
        self.assertEqual([self.engine.parse_ts(e["time"]) for e in events],
                         sorted((self.engine.parse_ts(e["time"]) for e in events), reverse=True))

    def test_rate_observations_stream_rows_and_preserve_timestamp_formats_and_outliers(self):
        reset = int(self.end.timestamp())
        observations = [
            ("2026-10-05T00:00:00Z", 20),
            ("2026-10-04T20:00:00-04:00", 21),  # Same instant, alternate offset form.
            ("20261005T08:00:00Z", 22),          # Basic ISO date/time.
            ("2026-W41-1T09:00:00Z", 23),       # Extended ISO week date.
            ("2026W411T10:00:00Z", 24),          # Basic ISO week date.
            ("2026-10-05 11:00:00", 25),        # Naive ISO datetime.
            ("2026-10-12T00:00:00Z", 100),      # Inclusive cycle end.
            ("2020-01-01T00:00:00Z", 5),        # Parseable but outside the cycle.
            ("2026-10-14T00:00:00Z", 99),       # Parseable future outlier.
            ("not-a-time", 88),
        ]
        for sequence, (observed_at, percent) in enumerate(observations):
            self.conn.execute(
                "insert into indexed_rate(path,seq,observed_at,resets_at,used_percent,window_minutes) "
                "values(?,?,?,?,?,10080)",
                (f"rate-{sequence}", sequence, observed_at, reset, percent),
            )
        self.conn.execute(
            "insert into indexed_rate(path,seq,observed_at,resets_at,used_percent,window_minutes) "
            "values('other-reset',0,?,?,?,10080)",
            (self.engine.iso(self.start + dt.timedelta(hours=1)), reset + 60, 90),
        )

        reset_epoch = reset
        raw_rows = self.conn.execute(
            "select observed_at,used_percent from indexed_rate "
            "where window_minutes=10080 and resets_at between ? and ? order by observed_at,rowid",
            (reset_epoch - 5, reset_epoch + 5),
        ).fetchall()
        expected = []
        for observed_at, raw_percent in raw_rows:
            observed = self.engine.parse_ts(observed_at)
            percent = __import__("quota_logic")._integer_percent(raw_percent)
            if observed is not None and percent is not None and self.start <= observed <= self.end:
                expected.append((observed, percent))
        expected.sort(key=lambda item: item[0])
        filtered = []
        highest = -1.0
        for observed, percent in expected:
            if percent < highest - 1.0:
                filtered.clear()
                highest = -1.0
            if percent <= highest:
                continue
            highest = percent
            filtered.append((observed, percent))
        expected = filtered

        # The guard rejects fetchall for rate-index reads; production must consume
        # the same ordered rows through the cursor without changing parsed output.
        self.store.db = _DatabaseGuard(self.conn)
        database_guard = self.store.db
        actual = __import__("quota_logic")._rate_observations(
            vars(self.engine), self.store, self.start, self.end, self.end
        )
        self.assertEqual(actual, expected)
        self.assertEqual(len(actual), 4)
        self.assertTrue(database_guard.last_cursor.closed)

    def test_rate_observations_closes_cursor_when_iteration_raises(self):
        class RaisingCursor:
            closed = False

            def __iter__(self):
                return self

            def __next__(self):
                raise ValueError("simulated cursor read failure")

            def close(self):
                self.closed = True

        cursor = RaisingCursor()

        class RaisingDatabase:
            def execute(self, sql, parameters=()):
                return cursor

        self.store.db = RaisingDatabase()
        with self.assertRaisesRegex(ValueError, "simulated cursor read failure"):
            __import__("quota_logic")._rate_observations(
                vars(self.engine), self.store, self.start, self.end, self.end
            )
        self.assertTrue(cursor.closed)

    def test_materialized_event_cursor_closes_when_token_conversion_raises(self):
        self.add_event(self.engine.iso(self.start + dt.timedelta(hours=1)), tokens="not-an-integer")
        self.store.db = _DatabaseGuard(self.conn)
        database_guard = self.store.db
        with self.assertRaises(ValueError):
            self.store.materialized_events(self.start, self.end)
        self.assertTrue(database_guard.last_cursor.closed)

    def test_deepseek_is_excluded_from_weekly_statistics_without_erasing_history(self):
        now = dt.datetime.now(self.engine.UTC)
        stamp = self.engine.iso(now - dt.timedelta(minutes=1))
        reset = now + dt.timedelta(days=1)
        self.conn.execute(
            "insert into indexed_rate(path,seq,observed_at,resets_at,used_percent,window_minutes) values('quota',0,?,?,?,?)",
            (self.engine.iso(now), int(reset.timestamp()), 18, 10080),
        )
        self.add_event(stamp, tokens=1_000_000)
        baseline = self.engine.scan_indexed_current_week({}, {}, self.store)
        for model in ("deepseek/deepseek-flash", "deepseek-flash", "DeepSeek/DeepSeek-V4-Pro"):
            self.add_event(stamp, model=model, session=model, tokens=9_000_000)
        actual = self.engine.scan_indexed_current_week({}, {}, self.store)
        for key in ("summary", "models", "events", "capacity"):
            self.assertEqual(actual[key], baseline[key], key)
        self.assertTrue(actual["capacity"]["current"]["available"])
        self.assertEqual(actual["summary"]["total_tokens"], 1_000_000)
        self.assertEqual(self.conn.execute("select count(*) from indexed_event").fetchone()[0], 4)

        self.add_event(stamp, model="gpt-future-unpriced", session="unknown", tokens=100)
        unpriced = self.engine.scan_indexed_current_week({}, {}, self.store)
        self.assertFalse(unpriced["capacity"]["current"]["available"])
        self.assertEqual(unpriced["summary"]["unpriced_tokens"], 100)
        self.assertIn("未定价", unpriced["capacity"]["current"]["reason"])

    def test_free_auto_review_is_excluded_from_scan_and_preserves_index_history(self):
        now = dt.datetime.now(self.engine.UTC)
        event_time = now - dt.timedelta(minutes=1)
        stamp = self.engine.iso(event_time)
        reset = now + dt.timedelta(days=1)
        self.conn.execute(
            "insert into indexed_rate(path,seq,observed_at,resets_at,used_percent,window_minutes) values('quota',0,?,?,?,?)",
            (self.engine.iso(now), int(reset.timestamp()), 18, 10080),
        )
        self.add_event(stamp, tokens=1_000_000)
        with mock.patch("quota_logic._image_events", return_value=([event_time], True)):
            baseline = self.engine.scan_indexed_current_week({}, {}, self.store)
            for index, (model, kind) in enumerate((
                ("codex-auto-review", "text"), ("gpt-6-astra", "auto-review"),
                ("unpriced-review-backend", "auto-review"),
            )):
                self.add_event(stamp, model=model, kind=kind, session=f"auto-{index}", tokens=90_000_000)
            for include_auto in (True, False):
                with self.subTest(include_auto=include_auto):
                    self.store.set("include_auto", include_auto)
                    actual = self.engine.scan_indexed_current_week({}, {}, self.store)
                    for key in ("summary", "models", "events", "capacity"):
                        self.assertEqual(actual[key], baseline[key], key)
                    self.assertTrue(actual["capacity"]["current"]["available"])
                    self.assertEqual(actual["summary"]["total_tokens"], 1_000_000)
        history = self.conn.execute("select model,kind,total_tokens from indexed_event order by rowid").fetchall()
        self.assertEqual(len(history), 4)
        self.assertEqual(sum(row[2] for row in history), 271_000_000)

    def test_week_scan_reads_full_events_once_and_refreshes_on_next_request(self):
        now = dt.datetime.now(self.engine.UTC)
        stamp = self.engine.iso(now - dt.timedelta(minutes=1))
        self.conn.execute(
            "insert into indexed_rate(path,seq,observed_at,resets_at,used_percent,window_minutes) values('quota',0,?,?,?,?)",
            (self.engine.iso(now), int((now + dt.timedelta(days=1)).timestamp()), 18, 10080),
        )
        for index in range(205):
            self.add_event(stamp, session=f"event-{index}", tokens=1_000_000)
        self.conn.commit()
        queries = []
        self.conn.set_trace_callback(lambda sql: queries.append(sql) if sql.lower().startswith("select time,model,kind,session,") else None)
        self.addCleanup(self.conn.set_trace_callback, None)
        params = {"range": "week_cycle", "include_auto": "true"}
        with mock.patch("quota_logic._image_events", return_value=([], True)):
            first = self.engine.scan_indexed_current_week({}, params, self.store)
            self.assertEqual(len(queries), 1, queries)
            self.assertEqual(len(first["events"]), 200)
            self.assertEqual(first["summary"]["events"], 205)
            self.assertEqual(first["summary"]["total_tokens"], 205_000_000)
            self.assertEqual(first["capacity"]["current"]["priced_text_event_count"], 205)
            self.assertAlmostEqual(first["summary"]["text_usd"], 410.0)
            self.add_event(stamp, session="new-event", tokens=1_000_000)
            self.conn.commit()
            second = self.engine.scan_indexed_current_week({}, params, self.store)
        self.assertEqual(len(queries), 2)
        self.assertEqual(second["summary"]["events"], 206)
        self.assertAlmostEqual(second["summary"]["text_usd"], 412.0)

    def test_scan_event_results_are_independent_and_bounds_are_not_conflated(self):
        self.add_event(self.engine.iso(self.start), tokens=3)
        self.add_event(self.engine.iso(self.end), session="later", tokens=5)
        self.conn.commit()

        def read(config, params, store):
            first = store.materialized_events(self.start, self.end)
            first[0]["delta"]["total_tokens"] = 99
            first[0]["model"] = "mutated"
            first.clear()
            repeated = store.materialized_events(self.start, self.end)
            wider = store.materialized_events(self.start, self.end + dt.timedelta(seconds=1))
            return {"repeated": repeated, "wider": wider}

        with mock.patch("quota_logic._decorate", side_effect=lambda engine, raw, config, store: raw):
            result = self.engine.scan_indexed_current_week({}, {}, self.store, _original=read)
        self.assertEqual(result["repeated"][0]["model"], "gpt-6-sol")
        self.assertEqual(result["repeated"][0]["delta"]["total_tokens"], 3)
        self.assertEqual(sum(e["delta"]["total_tokens"] for e in result["wider"]), 8)

    def test_failed_scan_does_not_retain_event_reads(self):
        self.add_event(self.engine.iso(self.start), tokens=3)
        self.conn.commit()

        def fail(config, params, store):
            self.assertEqual(len(store.materialized_events(self.start, self.end)), 1)
            raise RuntimeError("scan failed after reading events")

        with self.assertRaisesRegex(RuntimeError, "scan failed"):
            self.engine.scan_indexed_current_week({}, {}, self.store, _original=fail)
        self.add_event(self.engine.iso(self.start), session="after-failure", tokens=5)
        self.assertEqual(len(self.store.materialized_events(self.start, self.end)), 2)
        self.assertEqual(len(self.store.materialized_events(self.start, self.end)), 2)

    def test_nested_scans_restore_the_outer_request(self):
        self.add_event(self.engine.iso(self.start), tokens=3)
        self.conn.commit()

        def nested(config, params, store):
            return len(store.materialized_events(self.start, self.end))

        def outer(config, params, store):
            before = len(store.materialized_events(self.start, self.end))
            self.add_event(self.engine.iso(self.start), session="nested-update", tokens=5)
            inner = self.engine.scan_indexed_current_week({}, {}, store, _original=nested)
            after = len(store.materialized_events(self.start, self.end))
            return before, inner, after

        with mock.patch("quota_logic._decorate", side_effect=lambda engine, raw, config, store: raw):
            result = self.engine.scan_indexed_current_week({}, {}, self.store, _original=outer)
        self.assertEqual(result, (1, 2, 2))
        self.assertEqual(len(self.store.materialized_events(self.start, self.end)), 2)

    def test_concurrent_scans_of_the_same_store_keep_separate_reads(self):
        self.add_event(self.engine.iso(self.start), tokens=3)
        self.conn.commit()
        first_ready, second_ready, first_done = (threading.Event() for _ in range(3))
        queries = []
        self.conn.set_trace_callback(lambda sql: queries.append(sql) if sql.lower().startswith("select time,model,kind,session,") else None)
        self.addCleanup(self.conn.set_trace_callback, None)

        def first(config, params, store):
            before = len(store.materialized_events(self.start, self.end))
            first_ready.set()
            self.assertTrue(second_ready.wait(3), "second scan did not reach its read")
            after = len(store.materialized_events(self.start, self.end))
            first_done.set()
            return before, after

        def second(config, params, store):
            before = len(store.materialized_events(self.start, self.end))
            second_ready.set()
            self.assertTrue(first_done.wait(3), "first scan did not finish")
            return before, len(store.materialized_events(self.start, self.end))

        with mock.patch("quota_logic._decorate", side_effect=lambda engine, raw, config, store: raw), \
             ThreadPoolExecutor(max_workers=2) as pool:
            first_scan = pool.submit(self.engine.scan_indexed_current_week, {}, {}, self.store, first)
            self.assertTrue(first_ready.wait(3), "first scan did not reach its read")
            second_scan = pool.submit(self.engine.scan_indexed_current_week, {}, {}, self.store, second)
            self.assertEqual(first_scan.result(timeout=4), (1, 1))
            self.assertEqual(second_scan.result(timeout=4), (1, 1))
        self.assertEqual(len(queries), 2)

    def test_scan_rechecks_events_after_same_connection_write(self):
        self.add_event(self.engine.iso(self.start), tokens=3)
        self.conn.commit()

        def read(config, params, store):
            before = store.materialized_events(self.start, self.end)
            self.add_event(self.engine.iso(self.start), session="during-scan", tokens=5)
            after = store.materialized_events(self.start, self.end)
            return len(before), len(after)

        with mock.patch("quota_logic._decorate", side_effect=lambda engine, raw, config, store: raw):
            result = self.engine.scan_indexed_current_week({}, {}, self.store, _original=read)
        self.assertEqual(result, (1, 2))

    def test_scan_rechecks_events_after_other_connection_commit(self):
        self.add_event(self.engine.iso(self.start), tokens=3)
        self.conn.commit()
        other = sqlite3.connect(Path(self.temporary.name) / "monitor.sqlite3")
        self.addCleanup(other.close)

        def read(config, params, store):
            before = store.materialized_events(self.start, self.end)
            other.execute("update indexed_event set total_tokens=8 where session='session'")
            other.commit()
            after = store.materialized_events(self.start, self.end)
            return before[0]["delta"]["total_tokens"], after[0]["delta"]["total_tokens"]

        with mock.patch("quota_logic._decorate", side_effect=lambda engine, raw, config, store: raw):
            result = self.engine.scan_indexed_current_week({}, {}, self.store, _original=read)
        self.assertEqual(result, (3, 8))

    def test_commit_after_fetch_cannot_tag_old_rows_with_new_revision(self):
        self.add_event(self.engine.iso(self.start), tokens=3)
        self.conn.commit()
        db_path = Path(self.temporary.name) / "monitor.sqlite3"
        writer = sqlite3.connect(db_path)
        self.addCleanup(writer.close)
        reads = []

        class CommitCursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def __iter__(self):
                for row in self.cursor:
                    yield row
                writer.execute("update indexed_event set total_tokens=8 where session='session'")
                writer.commit()

            def close(self):
                self.cursor.close()

        class RacingConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                cursor = super().execute(sql, parameters)
                if sql.lower().startswith("select time,model,kind,session,"):
                    reads.append(sql)
                    if len(reads) == 1:
                        return CommitCursor(cursor)
                return cursor

        reader = sqlite3.connect(db_path, factory=RacingConnection)
        self.addCleanup(reader.close)
        self.store.db = reader

        def read(config, params, store):
            before = store.materialized_events(self.start, self.end)
            after = store.materialized_events(self.start, self.end)
            return before[0]["delta"]["total_tokens"], after[0]["delta"]["total_tokens"]

        with mock.patch("quota_logic._decorate", side_effect=lambda engine, raw, config, store: raw):
            result = self.engine.scan_indexed_current_week({}, {}, self.store, _original=read)
        self.assertEqual(result, (3, 8))
        self.assertEqual(len(reads), 2)

    def test_rollback_and_savepoint_rollback_do_not_reuse_uncommitted_events(self):
        self.add_event(self.engine.iso(self.start), tokens=3)
        self.conn.commit()

        def read(config, params, store):
            if params["savepoint"]:
                self.conn.execute("savepoint changes")
            self.add_event(self.engine.iso(self.start), session="will-rollback", tokens=5)
            before = len(store.materialized_events(self.start, self.end))
            if params["savepoint"]:
                self.conn.execute("rollback to changes")
            else:
                self.conn.rollback()
            after = len(store.materialized_events(self.start, self.end))
            if params["savepoint"]:
                self.conn.execute("release changes")
            return before, after, self.conn.execute("select count(*) from indexed_event").fetchone()[0]

        with mock.patch("quota_logic._decorate", side_effect=lambda engine, raw, config, store: raw):
            for savepoint in (False, True):
                with self.subTest(savepoint=savepoint):
                    result = self.engine.scan_indexed_current_week({}, {"savepoint": savepoint}, self.store, _original=read)
                    self.assertEqual(result, (2, 1, 1))

    def test_event_read_parses_each_timestamp_once(self):
        self.add_event(self.engine.iso(self.start), tokens=3)
        self.add_event(self.engine.iso(self.start + dt.timedelta(seconds=1)), session="second", tokens=5)
        with mock.patch.object(self.engine, "parse_ts", wraps=self.engine.parse_ts) as parse:
            events = self.store.materialized_events(self.start, self.end)
        self.assertEqual(parse.call_count, 2)
        self.assertEqual([e["delta"]["total_tokens"] for e in events], [5, 3])


if __name__ == "__main__":
    unittest.main()
