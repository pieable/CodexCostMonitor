from __future__ import annotations

import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app


class SourceEngineTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.db_patch = mock.patch.object(app, "DB_PATH", self.root / "candidate.sqlite3")
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.store = app.Store()
        self.addCleanup(self.store.db.close)
        self.now = dt.datetime.now(app.UTC).replace(microsecond=0)

    def write_records(self, home: Path, name: str, records: list[dict]) -> Path:
        path = home / "sessions" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        return path

    def meta(self, session="source-test", source="user", model="gpt-6-sol", padding=0):
        payload = {"id": session, "model": model, "thread_source": source}
        if padding: payload["padding"] = "x" * padding
        return {"type": "session_meta", "payload": payload}

    def token(self, stamp, total, last=None):
        usage = {"input_tokens": total, "total_tokens": total}
        recent = {"input_tokens": total if last is None else last, "total_tokens": total if last is None else last}
        return {"timestamp": stamp, "type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": usage, "last_token_usage": recent,
        }}}

    def quota(self, stamp, reset, percent=25):
        return {"timestamp": stamp, "type": "event_msg", "payload": {"rate_limits": {
            "limit_id": "codex", "primary": {"window_minutes": 10080, "resets_at": reset, "used_percent": percent},
        }}}

    def test_cached_and_cache_write_tokens_are_priced_as_separate_input_buckets(self):
        delta = app.blank()
        delta.update(
            input_tokens=1_000_000,
            cached_input_tokens=800_000,
            cache_write_input_tokens=100_000,
            output_tokens=100_000,
            total_tokens=2_000_000,
        )
        self.assertEqual(
            app.calculate_cost(delta, app.DEFAULT_PRICES["models"]["gpt-6.2-sol"])[0],
            1.53,
        )

    def test_rate_bytes_appended_after_initial_stat_wait_for_next_refresh(self):
        home = self.root / "codex"
        path = self.write_records(home, "rollout.jsonl", [
            self.meta(padding=5000),
            self.token(app.iso(self.now), 100, 100),
            self.quota(app.iso(self.now), int((self.now + dt.timedelta(days=2)).timestamp()), 20),
        ])
        self.refresh(home)
        with path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(self.token(app.iso(self.now + dt.timedelta(minutes=1)), 200, 100)) + "\n")
        stat_boundary = path.stat().st_size
        appended = False
        original = app.parse_file

        def append_rate_then_parse(*args, **kwargs):
            nonlocal appended
            if not appended:
                rate = self.quota(
                    app.iso(self.now + dt.timedelta(minutes=2)),
                    int((self.now + dt.timedelta(days=2)).timestamp()),
                    30,
                )
                with path.open("a", encoding="utf-8") as output:
                    output.write(json.dumps(rate) + "\n")
                appended = True
            return original(*args, **kwargs)

        with mock.patch.object(app, "parse_file", side_effect=append_rate_then_parse):
            self.refresh(home)
        self.assertEqual(self.store.file_state(path)["offset"], stat_boundary)
        self.assertEqual(self.store.db.execute("select used_percent from indexed_rate order by seq").fetchall(), [(20.0,)])

        self.refresh(home)
        self.assertEqual(self.store.db.execute("select used_percent from indexed_rate order by seq").fetchall(), [(20.0,), (30.0,)])

    def test_total_only_snapshot_marker_survives_interleaved_model_segment(self):
        start = self.now
        first = app.blank()
        first.update(input_tokens=100, total_tokens=100)
        marker = app.blank()
        marker.update(total_tokens=10_000)
        last = app.blank()
        last.update(input_tokens=200, total_tokens=200)
        session = app.Session(
            "interleaved",
            "gpt-6-sol",
            "user",
            {"_cost_monitor_model_changes": [[0, "gpt-6-sol"], [10, "gpt-6-astra"], [20, "gpt-6-sol"]]},
            [
                app.Snapshot(start, first, {"input_tokens": 100, "total_tokens": 100}, 1, "test", {}, 0),
                app.Snapshot(start + dt.timedelta(seconds=1), marker, {"total_tokens": 9_900}, 2, "test", {}, 10),
                app.Snapshot(start + dt.timedelta(seconds=2), last, {"input_tokens": 100, "total_tokens": 100}, 3, "test", {}, 20),
            ],
        )
        events, _ = app.session_events(
            session,
            start - dt.timedelta(seconds=1),
            start + dt.timedelta(seconds=3),
            [],
        )
        self.assertEqual([event["model"] for event in events], ["gpt-6-sol", "gpt-6-sol"])
        self.assertEqual([event["delta"]["total_tokens"] for event in events], [100, 100])

    def test_valid_non_object_json_line_is_reported_and_skipped(self):
        home = self.root / "codex"
        path = self.write_records(home, "rollout.jsonl", [
            self.meta(),
            self.token(app.iso(self.now), 100, 100),
        ])
        with path.open("a", encoding="utf-8") as output:
            output.write("[]\n")
        changed, warnings, _ = app.refresh_incremental_index({"codex_home": str(home)}, self.store)
        self.assertEqual(changed, 1)
        self.assertEqual(len(warnings), 1)
        self.assertIn("不是对象", warnings[0]["reason"])
        events = self.store.materialized_events(self.now - dt.timedelta(minutes=1), self.now + dt.timedelta(minutes=1))
        self.assertEqual(len(events), 1)

    def refresh(self, home):
        result = app.refresh_incremental_index({"codex_home": str(home)}, self.store)
        self.assertEqual(result[1], [])

    def test_append_preserves_quota_observation_and_delta_baseline(self):
        home = self.root / "codex"
        reset = int((dt.datetime.now(app.UTC) + dt.timedelta(days=2)).timestamp())
        first = app.iso(self.now)
        path = self.write_records(home, "rollout.jsonl", [
            self.meta(padding=5000), self.token(first, 100, 100), self.quota(first, reset),
        ])
        self.refresh(home)
        with path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(self.token(app.iso(self.now + dt.timedelta(minutes=1)), 200, 100)) + "\n")
        self.refresh(home)
        self.assertEqual(self.store.db.execute("select used_percent from indexed_rate").fetchall(), [(25.0,)])
        events = self.store.materialized_events(self.now - dt.timedelta(days=7), self.now + dt.timedelta(minutes=5))
        self.assertEqual([event["delta"]["total_tokens"] for event in events], [100, 100])

    def test_rate_only_token_count_is_not_usage_and_guardian_review_is_free(self):
        home = self.root / "codex"
        reset = int((dt.datetime.now(app.UTC) + dt.timedelta(days=2)).timestamp())
        t0, t1, t2 = (app.iso(self.now + dt.timedelta(seconds=n)) for n in (0, 30, 60))
        self.write_records(home, "normal.jsonl", [
            self.meta("normal"), self.token(t0, 100, 100),
            {"timestamp": t1, "type": "event_msg", "payload": {
                "type": "token_count", "info": None,
                "rate_limits": {"limit_id": "codex", "primary": {"window_minutes": 10080, "resets_at": reset, "used_percent": 25}},
            }},
            self.token(t2, 200, 100),
        ])
        self.write_records(home, "review.jsonl", [
            self.meta("review", "guardian_review"),
            {"type": "turn_context", "payload": {"model": "gpt-6-sol"}},
            self.token(app.iso(self.now + dt.timedelta(seconds=90)), 400, 400),
        ])
        self.refresh(home)
        self.assertEqual(self.store.db.execute("select total_tokens from indexed_event where session='normal' order by seq").fetchall(), [(100,), (100,)])
        self.assertEqual(self.store.db.execute("select kind,total_tokens from indexed_event where session='review'").fetchall(), [("auto-review", 400)])
        events = self.store.materialized_events(self.now - dt.timedelta(days=7), self.now + dt.timedelta(minutes=5))
        self.assertEqual({event["session"] for event in events}, {"normal"})

    def test_switching_codex_home_scopes_reads_without_deleting_prior_index(self):
        home_a = self.root / "codex-a"
        home_b = self.root / "codex-b"
        home_b.mkdir()
        first = app.iso(self.now)
        self.write_records(home_a, "old.jsonl", [self.meta(), self.token(first, 700, 700), self.quota(
            first, int((dt.datetime.now(app.UTC) + dt.timedelta(days=2)).timestamp()),
        )])
        self.store.set("window_geometry", {"x": 10, "y": 10, "width": 600, "height": 700})
        self.refresh(home_a)
        prior = self.store.db.execute("select count(*) from indexed_event").fetchone()[0]
        self.refresh(home_b)
        self.assertEqual(self.store.db.execute("select count(*) from indexed_event").fetchone()[0], prior)
        events = self.store.materialized_events(self.now - dt.timedelta(days=7), self.now + dt.timedelta(minutes=5))
        self.assertEqual(events, [])
        self.assertEqual(self.store.materialized_cycle(dt.datetime.now(app.UTC))["available"], False)
        self.assertEqual(self.store.get("window_geometry", None), {"x": 10, "y": 10, "width": 600, "height": 700})

    def test_v6_legacy_index_for_deleted_rollout_is_scoped_to_its_parent_home(self):
        home = self.root / "legacy-home"
        source_folder = home / "sessions"
        source_folder.mkdir(parents=True)
        missing_rollout = source_folder / "deleted-rollout.jsonl"
        reset = int((self.now + dt.timedelta(days=2)).timestamp())
        legacy_db = self.root / "legacy-v6.sqlite3"
        db = sqlite3.connect(legacy_db)
        db.executescript("""
            create table settings(key text primary key,value text not null);
            create table file_cache(path text primary key,mtime_ns integer not null,size integer not null,payload text not null);
            create table file_state(path text primary key,mtime_ns integer not null default 0,size integer not null,prefix_hash text not null,prefix_size integer not null default 0,offset integer not null default 0,partial integer not null default 0);
            create table usage_snapshot(path text primary key,payload text not null);
            create table indexed_event(path text not null,seq integer not null,time text not null,model text not null,kind text not null,session text not null,input_tokens integer not null,cached_input_tokens integer not null,cache_write_input_tokens integer not null,output_tokens integer not null,reasoning_output_tokens integer not null,total_tokens integer not null,primary key(path,seq));
            create index indexed_event_time on indexed_event(time);
            create table indexed_rate(path text not null,seq integer not null,observed_at text not null,window_minutes integer not null,resets_at integer not null,used_percent real,primary key(path,seq));
            create index indexed_rate_observed on indexed_rate(observed_at);
        """)
        db.execute("insert into settings values('materialized_index_version','6')")
        db.execute("insert into settings values('window_geometry',?)", (json.dumps({"x": 10, "y": 10, "width": 600, "height": 700}),))
        db.execute("insert into file_state(path,size,prefix_hash,offset) values(?,0,'legacy',0)", (str(missing_rollout),))
        db.execute(
            "insert into indexed_event values(?,0,?,'gpt-6-sol','text','legacy',10,0,0,0,0,10)",
            (str(missing_rollout), app.iso(self.now)),
        )
        db.execute("insert into indexed_rate values(?,0,?,10080,?,25)", (str(missing_rollout), app._storage_iso(self.now), reset))
        db.commit()
        db.close()

        self.store.db.close()
        self.db_patch.stop()
        self.db_patch = mock.patch.object(app, "DB_PATH", legacy_db)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.store = app.Store()
        self.addCleanup(self.store.db.close)
        self.refresh(home)

        self.assertEqual(self.store.db.execute("select source_root from file_state").fetchone()[0], str(home.resolve()).casefold())
        events = self.store.materialized_events(self.now - dt.timedelta(days=1), self.now + dt.timedelta(minutes=1))
        self.assertEqual([event["delta"]["total_tokens"] for event in events], [10])
        self.assertEqual(self.store.materialized_cycle(self.now)["used_percent"], 25)
        self.assertEqual(self.store.get("window_geometry", None), {"x": 10, "y": 10, "width": 600, "height": 700})


if __name__ == "__main__":
    unittest.main()
