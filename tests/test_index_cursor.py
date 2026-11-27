from __future__ import annotations

import datetime as dt
import importlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import quota_logic


class IndexCursorTests(unittest.TestCase):
    def setUp(self):
        self.engine = importlib.import_module("app")
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / "sessions" / "rollout-cursor.jsonl"
        self.path.parent.mkdir()
        patch = mock.patch.object(self.engine, "DB_PATH", self.root / "monitor.sqlite3")
        patch.start()
        self.addCleanup(patch.stop)
        self.store = self.engine.Store()
        self.addCleanup(self.store.db.close)
        self.config = {"codex_home": str(self.root)}
        self.start = dt.datetime(2026, 10, 3, tzinfo=self.engine.UTC)
        self.end = self.start + dt.timedelta(days=1)

    def token(self, minute, total, last):
        usage = self.engine.blank()
        usage.update(input_tokens=total, total_tokens=total)
        recent = self.engine.blank()
        recent.update(input_tokens=last, total_tokens=last)
        return json.dumps({
            "timestamp": f"2026-10-03T04:{minute:02}:00Z", "type": "event_msg",
            "payload": {"type": "token_count", "info": {
                "total_token_usage": usage, "last_token_usage": recent,
            }},
        }) + "\n"

    def write_initial(self, inherited=0):
        meta = json.dumps({"timestamp": "2026-10-03T03:59:00Z", "type": "session_meta",
            "payload": {"id": "cursor-session", "model": "gpt-6-astra", "thread_source": "user"}}) + "\n"
        self.path.write_text(meta + self.token(0, 1000 + inherited, 1000), encoding="utf-8")

    def refresh(self):
        _, warnings, _ = self.engine.refresh_incremental_index(self.config, self.store)
        self.assertEqual(warnings, [])

    def append_during_parse(self, text):
        original = self.engine.parse_file
        appended = False

        def parse(*args, **kwargs):
            nonlocal appended
            if not appended:
                with self.path.open("a", encoding="utf-8") as output:
                    output.write(text)
                appended = True
            return original(*args, **kwargs)

        with mock.patch.object(self.engine, "parse_file", side_effect=parse):
            self.refresh()

    def assert_matches_full_parse(self):
        session = self.engine.parse_file(self.path, "sessions", [])[0]
        expected, _ = self.engine.session_events(session, self.start, self.end, [])
        # Parsing and indexing retain free review history; statistics omit it.
        expected = [event for event in expected
                    if event["kind"] != "auto-review" and event["model"] != "codex-auto-review"]
        actual = self.store.materialized_events(self.start, self.end)
        signature = lambda event: (event["time"], event["model"], event["delta"])
        self.assertEqual(sorted([signature(event) for event in actual], key=repr),
                         sorted([signature(event) for event in expected], key=repr))
        persisted = self.store.usage_snapshot(self.path)
        self.assertEqual(len(persisted.snapshots), len(session.snapshots))
        return actual

    def test_growth_at_complete_and_partial_boundaries_preserves_incremental_usage(self):
        for scenario in ("full", "incremental", "partial"):
            for inherited in (0, 1000):
                with self.subTest(scenario=scenario, inherited=inherited):
                    self.store.set("materialized_index_version", "force-test-rebuild")
                    self.write_initial(inherited)
                    cursor = self.path.stat().st_size
                    count = 1
                    next_minute = 1
                    if scenario != "full":
                        self.refresh()
                        line = self.token(1, 2000 + inherited, 1000)
                        with self.path.open("a", encoding="utf-8") as output:
                            output.write(line if scenario == "incremental" else line[:len(line) // 2])
                        if scenario == "incremental":
                            cursor = self.path.stat().st_size
                            count = 2
                            next_minute = 2
                    suffix = self.token(next_minute, (next_minute + 1) * 1000 + inherited, 1000)
                    if scenario == "partial":
                        suffix = line[len(line) // 2:]
                    suffix += json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-sol"}}) + "\n"
                    suffix += self.token(next_minute + 1, (next_minute + 2) * 1000 + inherited, 1000)
                    self.append_during_parse(suffix)
                    self.assertEqual(self.store.file_state(self.path)["offset"], cursor)
                    self.assertEqual(len(self.store.usage_snapshot(self.path).snapshots), count)
                    self.refresh()
                    self.assert_matches_full_parse()
                    with self.path.open("a", encoding="utf-8") as output:
                        output.write(self.token(4, inherited + 500, inherited + 500))
                    self.refresh()
                    actual = self.assert_matches_full_parse()
                    reset = next(event for event in actual if event["time"] == "2026-10-03T04:04:00Z")
                    self.assertEqual(reset["delta"]["total_tokens"], 500)
                    self.refresh()
                    self.assert_matches_full_parse()

    def test_version_five_polluted_index_is_rebuilt_from_source(self):
        self.write_initial()
        with self.path.open("a", encoding="utf-8") as output:
            output.write(self.token(1, 2000, 1000) + self.token(2, 3000, 1000))
        self.refresh()
        session = self.store.usage_snapshot(self.path)
        session.snapshots.extend(session.snapshots[1:])
        stat = self.path.stat()
        self.store.replace_materialized(self.path, stat, "polluted", stat.st_size, session)
        self.store.set("materialized_index_version", "5")
        self.assertEqual(len(self.store.usage_snapshot(self.path).snapshots), 5)
        self.refresh()
        self.assertEqual(str(self.store.get("materialized_index_version", None)), "6")
        self.assert_matches_full_parse()

    def test_model_changes_follow_byte_order_across_refresh_and_restart(self):
        self.path.write_text(self.token(0, 100, 100), encoding="utf-8")
        self.refresh()
        with self.path.open("a", encoding="utf-8") as output:
            output.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6-astra"}}) + "\n")
            output.write(self.token(0, 200, 100))  # The timestamp is deliberately unchanged.
        self.refresh()
        with self.path.open("a", encoding="utf-8") as output:
            output.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-sol"}}) + "\n")
        self.refresh()  # Persist a model change even though no token event follows it yet.
        self.store.db.close()
        self.store = self.engine.Store()
        self.addCleanup(self.store.db.close)
        with self.path.open("a", encoding="utf-8") as output:
            output.write(self.token(0, 400, 200))
            direct = json.loads(self.token(0, 450, 50))
            direct["payload"]["info"]["model"] = "gpt-6-astra"
            output.write(json.dumps(direct) + "\n")
            output.write(json.dumps({"type": "event_msg", "payload": {"model": "codex-auto-review"}}) + "\n")
            output.write(self.token(1, 50, 50))
        self.refresh()
        session = self.engine.parse_file(self.path, "sessions", [])[0]
        events, audit = self.engine.session_events(session, self.start, self.end, [])
        self.assertEqual([event["model"] for event in events], [self.engine.model_family(model) for model in
                         ["未知模型", "gpt-6-astra", "gpt-6.1-sol", "gpt-6-astra", "codex-auto-review"]])
        self.assertEqual([event["delta"]["total_tokens"] for event in events], [100, 100, 200, 50, 50])
        self.assertEqual(events[-1]["kind"], "auto-review")
        self.assertEqual(audit["resets"], 1)
        self.assertEqual(self.store.db.execute(
            "select total_tokens from indexed_event where kind='auto-review'"
        ).fetchall(), [(50,)])
        self.assert_matches_full_parse()
        self.refresh()
        self.assert_matches_full_parse()
        copy_path = self.path.with_name("same-session-copy.jsonl")
        copy_path.write_bytes(self.path.read_bytes())
        stat = copy_path.stat()
        self.store.replace_materialized(copy_path, stat, "duplicate", stat.st_size, session)
        self.assert_matches_full_parse()  # Copies of the same model/kind event still count once.
        with self.subTest(segment_boundary_audits=True):
            snapshots = []
            for offset, (inputs, cached, total, context) in enumerate([
                (100, 0, 100, None), (110, 120, 110, None), (120, 130, 120, None),
                (0, 0, 100, 100), (10, 20, 10, None), (20, 25, 20, None),
            ]):
                usage = self.engine.blank()
                usage.update(input_tokens=inputs, cached_input_tokens=cached, total_tokens=total)
                snapshots.append(self.engine.Snapshot(self.start + dt.timedelta(minutes=offset), usage,
                                 context, offset + 1, "session", {}, offset))
            fixture = self.engine.Session("audit-session", "gpt-6-astra", "user root", {
                quota_logic.MODEL_CHANGES_KEY: [[0, "gpt-6-astra"], [2, "gpt-6.1-sol"], [4, "gpt-6-astra"]],
            }, snapshots)
            original = next(cell.cell_contents for cell in self.engine.session_events.__closure__
                            if callable(cell.cell_contents) and cell.cell_contents.__name__ == "session_events")
            expected_warnings = []
            expected_events, expected_audit = original(fixture, self.start, self.end, expected_warnings)
            warnings = []
            events, audit = self.engine.session_events(fixture, self.start, self.end, warnings)
            self.assertEqual([(event["time"], event["delta"]) for event in events],
                             [(event["time"], event["delta"]) for event in expected_events])
            self.assertEqual(audit, expected_audit)
            self.assertEqual(warnings, expected_warnings)
            self.assertEqual(audit["markers"], 1)
            self.assertEqual(audit["cache_exceeds_input"], 2)


if __name__ == "__main__":
    unittest.main()
