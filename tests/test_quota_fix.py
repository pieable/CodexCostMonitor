from __future__ import annotations

import importlib
import datetime as dt
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import quota_logic


class QuotaFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = importlib.import_module("app")

    def test_user_equivalent_prices_include_current_models(self):
        prices = self.engine.DEFAULT_PRICES
        self.assertEqual(prices["version"], 12)
        astra = prices["models"]["gpt-6-astra"]
        self.assertEqual(astra, {"input": 10.0, "cached_read": 1.0, "cache_write": 12.5, "output": 50.0})
        current_rates = {
            "gpt-6.2-astra": {"input": 8.0, "cached_read": 0.4, "cache_write": 10.0, "output": 40.0},
            "gpt-6.2-sol": {"input": 2.0, "cached_read": 0.1, "cache_write": 2.5, "output": 10.0},
            "gpt-6.1-sol": {"input": 2.0, "cached_read": 0.1, "cache_write": 2.5, "output": 10.0},
            "gpt-6.1-terra": {"input": 1.0, "cached_read": 0.05, "cache_write": 1.25, "output": 5.0},
            "gpt-6-sol": {"input": 2.0, "cached_read": 0.2, "cache_write": 2.5, "output": 10.0},
            "gpt-6-luna": {"input": 0.1, "cached_read": 0.01, "cache_write": 0.125, "output": 0.5},
        }
        for model, rates in current_rates.items():
            with self.subTest(model=model):
                self.assertEqual(prices["models"][model], rates)
                self.assertEqual(self.engine.price_model_key(model), model)
                for token_field, rate_key in (
                    ("input_tokens", "input"),
                    ("cached_input_tokens", "cached_read"),
                    ("cache_write_input_tokens", "cache_write"),
                    ("output_tokens", "output"),
                ):
                    delta = self.engine.blank()
                    delta[token_field] = 1_000_000
                    self.assertAlmostEqual(self.engine.calculate_cost(delta, rates)[0], rates[rate_key])
        sol = prices["models"]["gpt-5.6-sol"]
        self.assertEqual(sol, {"input": 4.0, "cached_read": 0.4, "cache_write": 5.0, "output": 20.0})
        for field, expected in (
            ("input_tokens", 4.0),
            ("cached_input_tokens", 0.4),
            ("cache_write_input_tokens", 5.0),
            ("output_tokens", 20.0),
        ):
            with self.subTest(field=field):
                delta = self.engine.blank()
                delta[field] = 1_000_000
                self.assertEqual(self.engine.calculate_cost(delta, sol)[0], expected)
        for field, expected in (
            ("input_tokens", 10.0),
            ("cached_input_tokens", 1.0),
            ("cache_write_input_tokens", 12.5),
            ("output_tokens", 50.0),
        ):
            with self.subTest(field=field):
                delta = self.engine.blank()
                delta[field] = 1_000_000
                self.assertEqual(self.engine.calculate_cost(delta, astra)[0], expected)
        self.assertEqual(self.engine.price_model_key("gpt-6-astra"), "gpt-6-astra")
        self.assertEqual(prices["models"]["gpt-5.6-terra"], {"input": 2.0, "cached_read": 0.2, "cache_write": 2.5, "output": 12.0})
        self.assertEqual(prices["models"]["gpt-5.6-luna"], {"input": 0.2, "cached_read": 0.02, "cache_write": 0.25, "output": 1.2})
        self.assertNotIn("codex-auto-review", prices["models"])
        self.assertNotIn("gpt-5.3-codex-spark", prices["models"])

    def test_saved_custom_price_profile_cannot_replace_equivalent_display_prices(self):
        custom = {"version": 99, "name": "旧的自定义价格", "models": {"gpt-5.6-sol": {"input": 999}}}

        class FakeStore:
            def get(self, key, default):
                return custom if key == "prices" else default

            def set(self, key, value):
                raise AssertionError("custom profile should be left untouched, not overwritten")

        config = self.engine.Store.config(FakeStore())
        self.assertEqual(config["prices"], self.engine.DEFAULT_PRICES)

    def test_model_specific_quota_is_ignored(self):
        engine = importlib.import_module("app")
        raw = {
            "limit_id": "codex_bengalfox",
            "limit_name": "GPT-5.3-Codex-Spark",
            "primary": {"used_percent": 40, "window_minutes": 10080, "resets_at": 123},
        }
        self.assertEqual(engine.rate_limits_only(raw), {})

    def test_general_codex_quota_is_kept(self):
        engine = importlib.import_module("app")
        raw = {
            "limit_id": "codex",
            "limit_name": None,
            "primary": {"used_percent": 54, "window_minutes": 10080, "resets_at": 123},
        }
        kept = engine.rate_limits_only(raw)
        self.assertEqual(kept["primary"]["used_percent"], 54.0)
        self.assertEqual(kept["primary"]["window_minutes"], 10080)

    def test_unidentified_or_non_weekly_quota_is_rejected(self):
        engine = importlib.import_module("app")
        self.assertEqual(
            engine.rate_limits_only({"primary": {"used_percent": 54, "window_minutes": 10080, "resets_at": 123}}),
            {},
        )
        self.assertEqual(
            engine.rate_limits_only(
                {"limit_id": "codex", "primary": {"used_percent": 54, "window_minutes": 300, "resets_at": 123}}
            ),
            {},
        )

    def _test_db(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("create table indexed_rate(path text, observed_at text, window_minutes integer, resets_at integer, used_percent real)")
        db.execute("create table usage_snapshot(path text, payload text)")
        db.execute("insert into usage_snapshot values('root', ?)", (json.dumps({"kind": "user root"}),))
        db.execute("insert into usage_snapshot values('sub', ?)", (json.dumps({"kind": "subagent"}),))
        db.execute("insert into indexed_rate values('root','2026-08-30T22:37:00Z',10080,1788718275,4)")
        db.execute("insert into indexed_rate values('sub','2026-08-30T22:40:00Z',10080,1788718275,6)")
        return db

    def _assert_newer_subagent_snapshot_wins(self, engine):
        db = self._test_db()
        fake_store = type("FakeStore", (), {"db": db, "lock": __import__("threading").RLock()})()
        utc = getattr(engine, "UTC", None)
        if utc is None:
            utc = engine.usage_engine.UTC
        now = dt.datetime(2026, 8, 30, 22, 45, tzinfo=utc)
        cycle = engine._materialized_root_cycle(fake_store, now)
        self.assertEqual(cycle["used_percent"], 6.0)
        self.assertEqual(cycle["observed_at"], "2026-08-30T22:40:00Z")

    def test_week_cycle_uses_newer_subagent_general_quota(self):
        self._assert_newer_subagent_snapshot_wins(importlib.import_module("app"))

    def test_week_cycle_preserves_equal_timestamp_order_before_and_after_covering_index(self):
        engine = importlib.import_module("app")
        db = self._test_db()
        observed = "2026-08-30T22:40:00Z"
        db.execute(
            "insert into indexed_rate values('latest','2026-08-30T22:40:00Z',10080,1788718275,99)"
        )
        db.execute("create index indexed_rate_observed on indexed_rate(observed_at)")
        legacy = (
            "select observed_at,resets_at,used_percent from indexed_rate "
            "where window_minutes=10080 order by observed_at desc limit 1"
        )
        legacy_before = db.execute(legacy).fetchone()
        fake_store = type("FakeStore", (), {"db": db, "lock": __import__("threading").RLock()})()
        now = dt.datetime(2026, 8, 30, 22, 45, tzinfo=engine.UTC)
        before = engine._materialized_root_cycle(fake_store, now)
        self.assertEqual(before["used_percent"], legacy_before[2])
        self.assertEqual(before["used_percent"], 6.0)
        db.execute(
            "create index idx_indexed_rate_window_reset_observed_percent "
            "on indexed_rate(window_minutes,resets_at,observed_at,used_percent)"
        )
        legacy_after = db.execute(legacy).fetchone()
        self.assertEqual(legacy_after[2], legacy_before[2])
        after = engine._materialized_root_cycle(fake_store, now)
        self.assertEqual(after["used_percent"], before["used_percent"])
        self.assertEqual(after["observed_at"], before["observed_at"])
        self.assertEqual(after["observed_at"], observed)

    def _assert_expired_cycle_keeps_observation(self, engine):
        db = self._test_db()
        db.execute("update indexed_rate set resets_at=1")
        fake_store = type("FakeStore", (), {"db": db, "lock": __import__("threading").RLock()})()
        utc = getattr(engine, "UTC", None)
        if utc is None:
            utc = engine.usage_engine.UTC
        cycle = engine._materialized_root_cycle(fake_store, dt.datetime(2026, 8, 30, 22, 45, tzinfo=utc))
        self.assertFalse(cycle["available"])
        self.assertEqual(cycle["used_percent"], 6.0)
        self.assertEqual(cycle["observed_at"], "2026-08-30T22:40:00Z")
        self.assertIn("start", cycle)
        self.assertIn("reset_at", cycle)

    def test_expired_week_cycle_keeps_latest_observation(self):
        self._assert_expired_cycle_keeps_observation(importlib.import_module("app"))

    def test_direct_app_entry_installs_patches_before_calling_engine_main(self):
        source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
        self.assertNotIn("marshal", source)
        self.assertLess(source.index("quota_logic.install(globals())"), source.index("raise SystemExit(main())"))

    def test_continued_log_first_snapshot_counts_only_the_current_request(self):
        engine = importlib.import_module("app")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rollout-continued.jsonl"
            records = [
                {
                    "timestamp": "2026-09-20T19:59:24Z",
                    "type": "session_meta",
                    "payload": {"session_id": "continued-session", "thread_source": "user"},
                },
                {
                    "timestamp": "2026-09-20T19:59:25Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "thread_settings_applied",
                        "thread_settings": {"model": "gpt-5.6-sol"},
                    },
                },
                {
                    "timestamp": "2026-09-20T19:59:40Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 100_000,
                                "cached_input_tokens": 80_000,
                                "cache_write_input_tokens": 0,
                                "output_tokens": 10_000,
                                "reasoning_output_tokens": 4_000,
                                "total_tokens": 110_000,
                            },
                            "last_token_usage": {
                                "input_tokens": 1_000,
                                "cached_input_tokens": 800,
                                "cache_write_input_tokens": 0,
                                "output_tokens": 100,
                                "reasoning_output_tokens": 40,
                                "total_tokens": 1_100,
                            },
                        },
                    },
                },
                {
                    "timestamp": "2026-09-20T19:59:50Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 102_500,
                                "cached_input_tokens": 82_000,
                                "cache_write_input_tokens": 0,
                                "output_tokens": 10_200,
                                "reasoning_output_tokens": 4_050,
                                "total_tokens": 112_700,
                            },
                            "last_token_usage": {
                                "input_tokens": 2_500,
                                "cached_input_tokens": 2_000,
                                "cache_write_input_tokens": 0,
                                "output_tokens": 200,
                                "reasoning_output_tokens": 50,
                                "total_tokens": 2_700,
                            },
                        },
                    },
                },
            ]
            path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            sessions = engine.parse_file(path, "session", [])
            offset = path.stat().st_size
            third = {
                "timestamp": "2026-09-20T20:00:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 104_500,
                            "cached_input_tokens": 83_500,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 10_400,
                            "reasoning_output_tokens": 4_100,
                            "total_tokens": 114_900,
                        },
                        "last_token_usage": {
                            "input_tokens": 2_000,
                            "cached_input_tokens": 1_500,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 200,
                            "reasoning_output_tokens": 50,
                            "total_tokens": 2_200,
                        },
                    },
                },
            }
            with path.open("a", encoding="utf-8") as target:
                target.write(json.dumps(third) + "\n")
            incremental = engine.parse_file(path, "session", [], start_offset=offset, base=sessions[0])

        self.assertEqual(len(sessions), 1)
        self.assertEqual(len(sessions[0].snapshots), 2)
        self.assertEqual(sessions[0].snapshots[0].usage["total_tokens"], 1_100)
        self.assertEqual(sessions[0].snapshots[1].usage["total_tokens"], 3_800)
        self.assertEqual(len(incremental), 1)
        self.assertEqual(len(incremental[0].snapshots), 3)
        self.assertEqual(incremental[0].snapshots[-1].usage["total_tokens"], 6_000)

    def test_new_log_without_prior_usage_keeps_its_first_snapshot(self):
        engine = importlib.import_module("app")
        usage = engine.blank()
        usage.update({"input_tokens": 1_000, "cached_input_tokens": 800, "output_tokens": 100, "total_tokens": 1_100})
        self.assertEqual(quota_logic._continued_usage_baseline(usage, usage), engine.blank())

class CapacityEstimateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine_module = importlib.import_module("app")
        cls.engine = vars(cls.engine_module)

    def _store_with_cycles(self, used_percent=11.0, include_spark=False):
        utc = self.engine_module.UTC
        dec23 = dt.datetime(2025, 12, 23, tzinfo=utc)
        dec24 = dt.datetime(2025, 12, 24, tzinfo=utc)
        dec26 = dt.datetime(2025, 12, 26, tzinfo=utc)
        dec27 = dt.datetime(2025, 12, 27, tzinfo=utc)
        dec30 = dt.datetime(2025, 12, 30, tzinfo=utc)
        dec31 = dt.datetime(2025, 12, 31, tzinfo=utc)
        jan1 = dt.datetime(2026, 1, 1, tzinfo=utc)
        jan2 = dt.datetime(2026, 1, 2, tzinfo=utc)
        jan3 = dt.datetime(2026, 1, 3, tzinfo=utc)
        jan8 = dt.datetime(2026, 1, 8, tzinfo=utc)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("create table indexed_rate(observed_at text, resets_at integer, used_percent real, window_minutes integer)")
        for observed, reset, percent in (
            (dec23, dec30, 0), (dec26, dec30, 99),
            (dec27, jan3, 0), (dec31, jan3, 100),
            (jan1, jan8, 0), (jan2, jan8, used_percent),
        ):
            db.execute("insert into indexed_rate values(?,?,?,10080)", (self.engine_module.iso(observed), int(reset.timestamp()), percent))
        events = [
            (dec26, "gpt-5.6-luna", 55_000_000_000),  # $11,000 at the current Luna input rate
            (dec31, "gpt-5.6-luna", 65_000_000_000),  # $13,000 at 100%
            (jan2, "gpt-5.6-luna", 6_000_000_000),    # $1,200 at 11%
        ]
        if include_spark:
            events.append((jan2, quota_logic.SPARK_MODEL, 9_000_000_000))

        class FakeStore:
            lock = __import__("threading").RLock()

            def __init__(self, connection, entries):
                self.db = connection
                self.entries = entries

            def materialized_events(self, start, end):
                return [
                    {"time": when.isoformat(), "model": model,
                     "kind": "auto-review" if model == "codex-auto-review" else "user root",
                     "delta": {"input_tokens": tokens, "total_tokens": tokens}}
                    for when, model, tokens in self.entries if start <= when <= end
                ]

        raw = {
            "generated_at": self.engine_module.iso(jan2),
            "include_auto": True,
            "range": {"week_cycle": {"available": True, "reset_at": self.engine_module.iso(jan8), "used_percent": used_percent}},
            "summary": {"usd": 0.0},
        }
        config = {"prices": self.engine_module.DEFAULT_PRICES}
        return FakeStore(db, events), raw, config, jan2, dec26

    def test_single_observation_uses_aligned_amount_and_integer_percent(self):
        store, raw, config, _, _ = self._store_with_cycles()
        with mock.patch("quota_logic._image_events", return_value=([], True)):
            capacity = quota_logic._capacity_metadata(self.engine, raw, config, store)
        current = capacity["current"]
        self.assertTrue(current["available"])
        self.assertAlmostEqual(current["center"], 1200 * 100 / 11)
        self.assertEqual(current["observation_count"], 1)
        self.assertNotIn("low", current)
        self.assertNotIn("high", current)

    def test_decimal_percent_uses_the_same_rounded_integer_as_the_ui(self):
        store, raw, config, _, _ = self._store_with_cycles(used_percent=10.6)
        with mock.patch("quota_logic._image_events", return_value=([], True)):
            capacity = quota_logic._capacity_metadata(self.engine, raw, config, store)
        current = capacity["current"]
        self.assertEqual(current["used_percent"], 11.0)
        self.assertEqual(current["observation_count"], 1)

    def test_later_tokens_are_not_divided_by_earlier_percent(self):
        store, raw, config, observed, _ = self._store_with_cycles()
        store.entries.append((observed + dt.timedelta(hours=1), "gpt-5.6-luna", 1_000_000_000))
        raw["generated_at"] = self.engine_module.iso(observed + dt.timedelta(hours=2))
        with mock.patch("quota_logic._image_events", return_value=([], True)):
            current = quota_logic._capacity_metadata(self.engine, raw, config, store)["current"]
        self.assertAlmostEqual(current["text_usd"], 1400.0)
        self.assertAlmostEqual(current["center"], 1200 * 100 / 11)

    def test_free_auto_review_does_not_change_image_proxy_or_quota_for_legacy_preferences(self):
        store, raw, config, observed, _ = self._store_with_cycles()
        with mock.patch("quota_logic._image_events", return_value=([observed], True)):
            expected = quota_logic._capacity_metadata(self.engine, raw, config, store)["current"]
            store.entries.append((observed, "codex-auto-review", 90_000_000))
            for include_auto in (True, False):
                with self.subTest(include_auto=include_auto):
                    raw["include_auto"] = include_auto
                    current = quota_logic._capacity_metadata(self.engine, raw, config, store)["current"]
                    self.assertEqual(current, expected)
                    self.assertTrue(current["available"])
                    self.assertAlmostEqual(current["total_usd"], 6000.0)

    def test_period_totals_excludes_auto_review_by_model_or_kind(self):
        store, raw, _, observed, _ = self._store_with_cycles()
        paid_events = store.materialized_events(observed, observed + dt.timedelta(seconds=1))
        expected_tokens = paid_events[0]["delta"]["total_tokens"]
        auto_events = [dict(paid_events[0], model="codex-auto-review", kind="user root"),
                       dict(paid_events[0], model="gpt-6-astra", kind="auto-review"),
                       dict(paid_events[0], model="unpriced-model", kind="auto-review")]
        with mock.patch.object(store, "materialized_events", return_value=paid_events + auto_events):
            for include_auto in (True, False):
                with self.subTest(include_auto=include_auto):
                    totals = quota_logic._period_totals(
                        self.engine, store, observed, observed + dt.timedelta(seconds=1),
                        self.engine_module.DEFAULT_PRICES, include_auto)
                    self.assertEqual(totals["total_tokens"], expected_tokens)
                    self.assertEqual(totals["unpriced_tokens"], 0)
                    self.assertEqual(totals["priced_text_event_count"], 1)
                    self.assertAlmostEqual(totals["usd"], 1200.0)
                    self.assertEqual(totals["timeline"], [(observed, 1200.0, 1)])

    def test_rolling_calibration_resists_one_outlier(self):
        points = [(float(percent), float(2 + 5 * percent)) for percent in range(10, 16)]
        points.insert(3, (12.5, 500.0))
        estimate, count = quota_logic._forecast_capacity(points)
        self.assertAlmostEqual(estimate, 502.0, delta=12.0)
        self.assertEqual(count, 7)

    def test_rate_observations_restarts_on_large_drop_but_keeps_one_point_jitter(self):
        store, _, _, jan2, _ = self._store_with_cycles(used_percent=14)
        reset = dt.datetime(2026, 1, 8, tzinfo=self.engine_module.UTC)
        for hour, percent in ((1, 10), (2, 13), (3, 12), (4, 14)):
            store.db.execute("insert into indexed_rate values(?,?,?,10080)",
                             (self.engine_module.iso(jan2 + dt.timedelta(hours=hour)), int(reset.timestamp()), percent))
        found = quota_logic._rate_observations(self.engine, store, jan2, jan2 + dt.timedelta(hours=4), reset)
        self.assertEqual([percent for _, percent in found], [10.0, 13.0, 14.0])

    def test_repeated_one_point_jitter_does_not_erase_calibration(self):
        store, _, _, observed, _ = self._store_with_cycles(used_percent=40)
        reset = dt.datetime(2026, 1, 8, tzinfo=self.engine_module.UTC)
        sequence = [20, 21, 20, 21, 22, 21, 22, 23, 24, 23, 24, 25]
        for minute, percent in enumerate(sequence, 1):
            store.db.execute("insert into indexed_rate values(?,?,?,10080)",
                             (self.engine_module.iso(observed + dt.timedelta(minutes=minute)),
                              int(reset.timestamp()), percent))
        found = quota_logic._rate_observations(self.engine, store, observed,
                                              observed + dt.timedelta(minutes=len(sequence)), reset)
        self.assertEqual([percent for _, percent in found], list(map(float, range(20, 26))))
        self.assertEqual(found[1][0], observed + dt.timedelta(minutes=2))

    def test_two_step_decline_restarts_against_highwater(self):
        store, _, _, observed, _ = self._store_with_cycles(used_percent=48)
        reset = dt.datetime(2026, 1, 8, tzinfo=self.engine_module.UTC)
        for minute, percent in enumerate((47, 46, 47), 1):
            store.db.execute("insert into indexed_rate values(?,?,?,10080)",
                             (self.engine_module.iso(observed + dt.timedelta(minutes=minute)),
                              int(reset.timestamp()), percent))
        found = quota_logic._rate_observations(self.engine, store, observed,
                                              observed + dt.timedelta(minutes=3), reset)
        self.assertEqual([percent for _, percent in found], [46.0, 47.0])

    def test_observation_count_is_separate_from_estimate_point_count(self):
        for percentages, method, fit_count in (([20, 22, 24], "single_point", 1),
                                               (list(range(20, 36)), "robust_fit", 12),
                                               ([98, 99, 100], "at_limit", 1)):
            with self.subTest(method=method):
                store, raw, config, observed, _ = self._store_with_cycles(used_percent=40)
                reset = dt.datetime(2026, 1, 8, tzinfo=self.engine_module.UTC)
                store.db.execute("delete from indexed_rate where resets_at=?", (int(reset.timestamp()),))
                store.entries = []
                for hour, percent in enumerate(percentages):
                    when = observed + dt.timedelta(hours=hour)
                    store.db.execute("insert into indexed_rate values(?,?,?,10080)",
                                     (self.engine_module.iso(when), int(reset.timestamp()), percent))
                    store.entries.append((when, "gpt-5.6-luna", 10_000_000))
                raw["generated_at"] = self.engine_module.iso(when)
                raw["range"]["week_cycle"]["used_percent"] = percentages[-1]
                with mock.patch("quota_logic._image_events", return_value=([], True)):
                    current = quota_logic._capacity_metadata(self.engine, raw, config, store)["current"]
                self.assertTrue(current["available"])
                self.assertEqual(current["observation_count"], len(percentages))
                self.assertEqual(current["fit_point_count"], fit_count)
                self.assertEqual(current["estimate_method"], method)
                from monitor_presentation import headless_presentation
                detail = headless_presentation({
                    "summary": {"estimatedQuota": "$200"},
                    "capacity": {"current": current},
                })["currentQuotaDetail"]
                self.assertIn(f"已积累 {len(percentages)} 个有效观测点", detail)
                self.assertIn({"single_point": "按最新 1 点比例估算", "robust_fit": "按最近 12 点拟合估算",
                               "at_limit": "按达到 100% 时的同步用量估算"}[method], detail)

    def test_quota_doubling_recalibrates_without_losing_weekly_usage(self):
        store, raw, config, observed, _ = self._store_with_cycles(used_percent=40)
        reset = dt.datetime(2026, 1, 8, tzinfo=self.engine_module.UTC)
        store.db.execute("delete from indexed_rate where resets_at=?", (int(reset.timestamp()),))
        # Before the change: $30 / 30%, $40 / 40%. After: $40 / 20%.
        store.entries = [(observed, "gpt-5.6-luna", 150_000_000),
                         (observed + dt.timedelta(hours=1), "gpt-5.6-luna", 50_000_000)]
        for hour, percent in ((0, 30), (1, 40), (2, 20), (3, 20)):
            store.db.execute("insert into indexed_rate values(?,?,?,10080)",
                             (self.engine_module.iso(observed + dt.timedelta(hours=hour)),
                              int(reset.timestamp()), percent))
        raw["generated_at"] = self.engine_module.iso(observed + dt.timedelta(hours=3))
        raw["range"]["week_cycle"]["used_percent"] = 20
        with mock.patch("quota_logic._image_events", return_value=([], True)):
            current = quota_logic._capacity_metadata(self.engine, raw, config, store)["current"]
        self.assertTrue(current["available"])
        self.assertEqual(current["observation_count"], 1)
        self.assertAlmostEqual(current["total_usd"], 40)
        self.assertAlmostEqual(current["center"], 200)

        # Six new checkpoints use the new slope, even before the old 40% high.
        for hour, percent in enumerate(range(21, 26), 4):
            when = observed + dt.timedelta(hours=hour)
            store.entries.append((when, "gpt-5.6-luna", 10_000_000))
            store.db.execute("insert into indexed_rate values(?,?,?,10080)",
                             (self.engine_module.iso(when), int(reset.timestamp()), percent))
        raw["generated_at"] = self.engine_module.iso(when)
        raw["range"]["week_cycle"]["used_percent"] = 25
        with mock.patch("quota_logic._image_events", return_value=([], True)):
            current = quota_logic._capacity_metadata(self.engine, raw, config, store)["current"]
        self.assertEqual(current["observation_count"], 6)
        self.assertAlmostEqual(current["total_usd"], 50)
        self.assertAlmostEqual(current["center"], 200)

        # A current 25 -> 24 readback must retain all six synchronous points,
        # not let the calibration pairing step silently remove the 25% point.
        later = when + dt.timedelta(minutes=1)
        store.db.execute("insert into indexed_rate values(?,?,?,10080)",
                         (self.engine_module.iso(later), int(reset.timestamp()), 24))
        raw["generated_at"] = self.engine_module.iso(later)
        raw["range"]["week_cycle"]["used_percent"] = 24
        with mock.patch("quota_logic._image_events", return_value=([], True)):
            current = quota_logic._capacity_metadata(self.engine, raw, config, store)["current"]
        self.assertEqual(current["used_percent"], 24)
        self.assertEqual(current["observation_count"], 6)
        self.assertEqual(current["fit_point_count"], 6)
        self.assertEqual(current["estimate_method"], "robust_fit")
        self.assertAlmostEqual(current["center"], 200)

    def test_latest_drop_below_ten_does_not_reuse_older_calibration(self):
        store, raw, config, observed, _ = self._store_with_cycles(used_percent=40)
        reset = dt.datetime(2026, 1, 8, tzinfo=self.engine_module.UTC)
        later = observed + dt.timedelta(hours=1)
        store.db.execute("insert into indexed_rate values(?,?,?,10080)",
                         (self.engine_module.iso(later), int(reset.timestamp()), 8))
        raw["generated_at"] = self.engine_module.iso(later)
        raw["range"]["week_cycle"]["used_percent"] = 8
        with mock.patch("quota_logic._image_events", return_value=([], True)):
            current = quota_logic._capacity_metadata(self.engine, raw, config, store)["current"]
        self.assertFalse(current["available"])
        self.assertAlmostEqual(current["total_usd"], 1200)

    def test_same_timestamp_drop_preserves_indexed_record_order(self):
        store, raw, config, observed, _ = self._store_with_cycles(used_percent=30)
        reset = dt.datetime(2026, 1, 8, tzinfo=self.engine_module.UTC)
        later = observed + dt.timedelta(hours=1)
        for percent in (40, 20):
            store.db.execute("insert into indexed_rate values(?,?,?,10080)",
                             (self.engine_module.iso(later), int(reset.timestamp()), percent))
        found = quota_logic._rate_observations(self.engine, store, observed, later, reset)
        self.assertEqual(found, [(later, 20.0)])

    def test_rate_observations_sort_parsed_times_not_iso_text(self):
        store, _, _, jan2, _ = self._store_with_cycles(used_percent=14)
        reset = dt.datetime(2026, 1, 8, tzinfo=self.engine_module.UTC)
        half_second = jan2 + dt.timedelta(milliseconds=500)
        store.db.execute("insert into indexed_rate values(?,?,?,10080)",
                         (self.engine_module.iso(half_second), int(reset.timestamp()), 15))
        found = quota_logic._rate_observations(self.engine, store, jan2, jan2 + dt.timedelta(seconds=1), reset)
        self.assertEqual([percent for _, percent in found], [14.0, 15.0])

    def test_current_capacity_only_reads_current_interval(self):
        utc = self.engine_module.UTC
        now = dt.datetime(2026, 1, 14, tzinfo=utc)
        current_start = dt.datetime(2026, 1, 8, tzinfo=utc)
        old_start = dt.datetime(2025, 12, 1, tzinfo=utc)
        current_reset = current_start + dt.timedelta(days=7)
        groups = [
            {"start": old_start, "end": old_start + dt.timedelta(days=2), "reset": old_start + dt.timedelta(days=7), "max_used": 100.0, "latest_used": 100.0},
            {"start": current_start, "end": now, "reset": current_reset, "max_used": 11.0, "latest_used": 11.0},
        ]
        raw = {
            "generated_at": self.engine_module.iso(now),
            "include_auto": True,
            "range": {"week_cycle": {"reset_at": self.engine_module.iso(current_reset), "used_percent": 11}},
            "summary": {},
        }
        calls = []

        def totals(_, __, start, end, ___, ____):
            calls.append((start, end))
            return {"usd": 100.0, "total_tokens": 1, "unpriced_tokens": 0, "spark_tokens": 0,
                    "excluded_auto_events": 0,
                    "priced_text_event_count": 1, "timeline": [(now, 100.0, 1)]}

        with mock.patch("quota_logic._image_events", return_value=([], True)) as images, \
             mock.patch("quota_logic._period_totals", side_effect=totals), \
             mock.patch("quota_logic._rate_observations", return_value=[(now, 11.0)]):
            capacity = quota_logic._capacity_metadata(self.engine, raw, {"prices": self.engine_module.DEFAULT_PRICES}, object())
        self.assertTrue(capacity["current"]["available"])
        self.assertEqual(calls, [(current_start, now)])
        self.assertEqual(images.call_args.args[3], current_start)
        self.assertEqual(images.call_args.args[4], now)

    def test_missing_current_reset_skips_capacity_scans(self):
        store, raw, config, _, _ = self._store_with_cycles()
        raw["range"]["week_cycle"].pop("reset_at")
        with mock.patch("quota_logic._image_events") as images, mock.patch("quota_logic._period_totals") as totals:
            capacity = quota_logic._capacity_metadata(self.engine, raw, config, store)
        self.assertFalse(capacity["current"]["available"])
        self.assertFalse(capacity["image_scan_complete"])
        totals.assert_not_called()
        images.assert_not_called()

    def test_file_state_filters_old_rollout_names(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("create table file_state(path text)")
        paths = ["archived_sessions/rollout-2025-12-01T00-00-00.jsonl", "sessions/rollout-2026-01-02T00-00-00.jsonl", "sessions/unknown.jsonl"]
        db.executemany("insert into file_state values(?)", [(p,) for p in paths])
        store = type("Store", (), {"db": db, "lock": __import__("threading").RLock()})()
        found = quota_logic._indexed_source_files(store, dt.datetime(2026,1,2,tzinfo=self.engine_module.UTC), dt.datetime(2026,1,3,tzinfo=self.engine_module.UTC))
        self.assertEqual({p.name for p in found}, {"rollout-2026-01-02T00-00-00.jsonl", "unknown.jsonl"})

    def test_under_ten_percent_is_not_extrapolated(self):
        store, raw, config, current_time, _ = self._store_with_cycles(used_percent=7.0)
        with mock.patch("quota_logic._image_events", return_value=([current_time], True)):
            decorated = quota_logic._decorate(self.engine, raw, config, store)
        current = decorated["capacity"]["current"]
        self.assertFalse(current["available"])
        self.assertIn("低于 10%", current["reason"])
        self.assertTrue(current["image_proxy_available"])
        self.assertTrue(current["image_total_available"])
        self.assertAlmostEqual(current["total_usd"], 6000.0)
        self.assertAlmostEqual(decorated["summary"]["usd"], 6000.0)
        self.assertNotIn("estimatedQuota", decorated["summary"])

    def test_unknown_used_percent_still_estimates_image_total_but_not_quota(self):
        store, raw, config, current_time, _ = self._store_with_cycles(used_percent=None)
        with mock.patch("quota_logic._image_events", return_value=([current_time], True)):
            current = quota_logic._capacity_metadata(self.engine, raw, config, store)["current"]
        self.assertFalse(current["available"])
        self.assertTrue(current["image_proxy_available"])
        self.assertTrue(current["image_total_available"])
        self.assertAlmostEqual(current["total_usd"], 6000.0)

    def test_expired_current_reset_skips_capacity_scans(self):
        store, raw, config, now, _ = self._store_with_cycles()
        raw["range"]["week_cycle"]["available"] = False
        raw["range"]["week_cycle"]["reset_at"] = self.engine_module.iso(now - dt.timedelta(hours=1))
        with mock.patch("quota_logic._image_events") as images, mock.patch("quota_logic._period_totals") as totals:
            capacity = quota_logic._capacity_metadata(self.engine, raw, config, store)
        self.assertFalse(capacity["current"]["available"])
        self.assertIn("过期", capacity["current"]["reason"])
        totals.assert_not_called()
        images.assert_not_called()

    def test_image_generation_uses_text_event_proxy_in_total_and_single_quota(self):
        store, raw, config, current_time, _ = self._store_with_cycles()
        with mock.patch("quota_logic._image_events", return_value=([current_time, current_time], True)):
            capacity = quota_logic._capacity_metadata(self.engine, raw, config, store)
        current = capacity["current"]
        self.assertTrue(current["available"])
        self.assertEqual(current["priced_text_event_count"], 1)
        self.assertEqual(current["image_generations"], 2)
        self.assertAlmostEqual(current["text_usd"], 1200)
        self.assertAlmostEqual(current["image_usd_low"], 7200)
        self.assertAlmostEqual(current["image_usd_center"], 9600)
        self.assertAlmostEqual(current["image_usd_high"], 12000)
        self.assertAlmostEqual(current["total_usd"], 10800)
        self.assertAlmostEqual(current["center"], 10800 * 100 / 11)
        self.assertEqual(current["observation_count"], 1)

    def test_image_generation_without_priced_text_event_cannot_use_proxy(self):
        store, raw, config, current_time, _ = self._store_with_cycles()
        empty_totals = {"usd": 0.0, "total_tokens": 0, "unpriced_tokens": 0, "spark_tokens": 0, "excluded_auto_events": 0, "priced_text_event_count": 0}
        with mock.patch("quota_logic._period_totals", return_value=empty_totals), \
             mock.patch("quota_logic._image_events", return_value=([current_time], True)):
            capacity = quota_logic._capacity_metadata(self.engine, raw, config, store)
        self.assertFalse(capacity["current"]["available"])
        self.assertIn("没有可定价文本轮次", capacity["current"]["reason"])

    def test_unpriced_text_blocks_weekly_total_with_or_without_images(self):
        store, raw, config, current_time, _ = self._store_with_cycles()
        unpriced_totals = {"usd": 1200.0, "total_tokens": 1, "unpriced_tokens": 1, "spark_tokens": 0, "excluded_auto_events": 0, "priced_text_event_count": 1}
        for markers in ([], [current_time]):
            with self.subTest(images=len(markers)), \
                 mock.patch("quota_logic._period_totals", return_value=unpriced_totals), \
                 mock.patch("quota_logic._image_events", return_value=(markers, True)):
                raw["summary"]["usd"] = 1200.0
                decorated = quota_logic._decorate(self.engine, raw, config, store)
                current = decorated["capacity"]["current"]
                self.assertFalse(current["available"])
                self.assertIn("未定价文本", current["reason"])
                self.assertNotIn("usd", decorated["summary"])

    def test_image_scan_incomplete_still_blocks_image_proxy_estimate(self):
        store, raw, config, current_time, _ = self._store_with_cycles()
        with mock.patch("quota_logic._image_events", return_value=([current_time], False)):
            capacity = quota_logic._capacity_metadata(self.engine, raw, config, store)
        self.assertFalse(capacity["current"]["available"])
        self.assertFalse(capacity["current"]["image_total_available"])
        self.assertIn("无法完整检查", capacity["current"]["reason"])

    def test_incomplete_image_proxy_removes_partial_total_from_summary(self):
        store, raw, config, current_time, _ = self._store_with_cycles()
        raw["summary"]["usd"] = 1200.0
        with mock.patch("quota_logic._image_events", return_value=([current_time], False)):
            decorated = quota_logic._decorate(self.engine, raw, config, store)
        self.assertNotIn("usd", decorated["summary"])
        self.assertFalse(decorated["capacity"]["current"]["image_total_available"])

    def test_decorate_uses_image_proxy_total_for_amount_and_breakdown(self):
        store, raw, config, current_time, _ = self._store_with_cycles()
        with mock.patch("quota_logic._image_events", return_value=([current_time], True)):
            decorated = quota_logic._decorate(self.engine, raw, config, store)
        self.assertAlmostEqual(decorated["summary"]["usd"], 6000)
        self.assertEqual(decorated["summary"]["image_generations"], 1)
        self.assertAlmostEqual(decorated["summary"]["image_usd_low"], 3600)
        self.assertAlmostEqual(decorated["summary"]["image_usd_center"], 4800)
        self.assertAlmostEqual(decorated["summary"]["image_usd_high"], 6000)

    def test_decorate_preserves_engine_amount_without_a_current_cycle(self):
        raw = {"generated_at": "invalid", "range": {}, "summary": {"usd": 123.0}}
        decorated = quota_logic._decorate(self.engine, raw, {}, object())
        self.assertEqual(decorated["summary"]["usd"], 123.0)
        self.assertEqual(decorated["summary"]["image_generations"], 0)

    def test_spark_is_excluded_without_blocking_general_estimate(self):
        store, raw, config, _, _ = self._store_with_cycles(include_spark=True)
        with mock.patch("quota_logic._image_events", return_value=([], True)):
            capacity = quota_logic._capacity_metadata(self.engine, raw, config, store)
        self.assertTrue(capacity["current"]["available"])
        self.assertAlmostEqual(capacity["current"]["center"], 1200 * 100 / 11)
        self.assertEqual(capacity["current"]["spark_tokens"], 9_000_000_000)

    def test_astra_materialized_store_event_is_priced(self):
        self._assert_materialized_store_event_is_priced("gpt-6-astra", 10.0)

    def test_gpt61_terra_materialized_store_event_is_priced(self):
        self._assert_materialized_store_event_is_priced("gpt-6.1-terra", 1.0)

    def _assert_materialized_store_event_is_priced(self, model, expected_usd):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "synthetic-model.jsonl"
            source.write_text('{"synthetic":true}\n', encoding="utf-8")
            original_db_path = self.engine_module.DB_PATH
            store = None
            try:
                self.engine_module.DB_PATH = root / "monitor.sqlite3"
                store = self.engine_module.Store()
                timestamp = dt.datetime(2026, 1, 2, tzinfo=self.engine_module.UTC)
                usage = self.engine_module.blank()
                usage["input_tokens"] = 1_000_000
                usage["total_tokens"] = 1_000_000
                session = self.engine_module.Session(
                    "synthetic-model",
                    model,
                    "user root",
                    {},
                    [self.engine_module.Snapshot(timestamp, usage, None, 1, "synthetic")],
                )
                stat = source.stat()
                store.replace_materialized(source, stat, "synthetic", stat.st_size, session)
                events = store.materialized_events(timestamp - dt.timedelta(minutes=1), timestamp + dt.timedelta(minutes=1))
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["model"], model)
                totals = quota_logic._period_totals(
                    self.engine,
                    store,
                    timestamp - dt.timedelta(minutes=1),
                    timestamp + dt.timedelta(minutes=1),
                    self.engine_module.DEFAULT_PRICES,
                    True,
                )
                self.assertEqual(totals["unpriced_tokens"], 0)
                self.assertEqual(totals["priced_text_event_count"], 1)
                self.assertEqual(totals["usd"], expected_usd)
            finally:
                if store is not None:
                    store.db.close()
                self.engine_module.DB_PATH = original_db_path

    def test_raw_image_generation_records_are_detected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "sessions" / "2026" / "01" / "02" / "image.jsonl"
            source.parent.mkdir(parents=True)
            source.write_text(
                json.dumps({"timestamp": "2026-01-02T12:00:00Z", "type": "event_msg", "payload": {"type": "item_completed", "item": {"kind": "image_gen.generation"}}}) + "\n",
                encoding="utf-8",
            )
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            store = type("FakeStore", (), {"db": db, "lock": __import__("threading").RLock()})()
            engine = dict(self.engine)
            engine["discover_home"] = lambda _: root
            start = dt.datetime(2026, 1, 2, tzinfo=self.engine_module.UTC)
            end = start + dt.timedelta(days=1)
            markers, complete = quota_logic._image_events(engine, store, {}, start, end)
            self.assertTrue(complete)
            self.assertEqual(len(markers), 1)

    def test_full_parse_image_markers_reuse_same_refresh_scan_and_cache_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "sessions" / "2026" / "01" / "02" / "image.jsonl"
            source.parent.mkdir(parents=True)
            first = {"timestamp": "2026-01-02T12:00:00Z", "payload": {"item": {"kind": "image_gen.generation"}}}
            second = {"timestamp": "2026-01-02T12:05:00Z", "payload": {"item": {"kind": "image_gen.generation"}}}
            source.write_bytes((json.dumps(first) + "\n" + json.dumps(second) + "\n").encode())

            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            db.execute("create table file_state(path text)")
            db.execute("insert into file_state values(?)", (str(source),))
            store = type("FakeStore", (), {"db": db, "lock": __import__("threading").RLock()})()
            engine = dict(self.engine)
            engine["discover_home"] = lambda _: root
            start = dt.datetime(2026, 1, 2, tzinfo=self.engine_module.UTC)
            end = start + dt.timedelta(days=1)
            changes, candidate = quota_logic._log_model_changes(source, 0, None, engine, collect_images=True)
            self.assertEqual(changes, [])
            self.assertIsNotNone(candidate)
            self.assertEqual(candidate[0], 0)
            store._image_suffix_candidates = {str(source): candidate}
            with mock.patch("quota_logic._scan_image_file", side_effect=AssertionError("full parse output should avoid a second image scan")):
                markers, complete = quota_logic._image_events(engine, store, {}, start, end)
            self.assertTrue(complete)
            self.assertEqual(len(markers), 2)
            self.assertFalse(getattr(store, "_image_suffix_candidates", {}))
            with mock.patch("quota_logic._scan_image_file", side_effect=AssertionError("unchanged v2 cache should be reused")):
                markers, complete = quota_logic._image_events(engine, store, {}, start, end)
            self.assertTrue(complete)
            self.assertEqual(len(markers), 2)

    def test_full_parse_image_candidate_rejects_partial_tail_and_race(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "image.jsonl"
            source.write_bytes((json.dumps({"timestamp": "2026-01-02T12:00:00Z", "payload": {"item": {"kind": "image_gen.generation"}}}) + "\npartial").encode())
            _, candidate = quota_logic._log_model_changes(source, 0, None, self.engine, collect_images=True)
            self.assertIsNone(candidate)
            source.write_bytes((json.dumps({"timestamp": "2026-01-02T12:00:00Z", "payload": {"item": {"kind": "image_gen.generation"}}}) + "\n").encode())
            before = source.stat()
            changed = mock.Mock(st_size=before.st_size + 1, st_mtime_ns=before.st_mtime_ns + 1)
            with mock.patch.object(Path, "stat", side_effect=(before, changed)):
                _, candidate = quota_logic._log_model_changes(source, 0, None, self.engine, collect_images=True)
            self.assertIsNone(candidate)

    def test_full_parse_image_candidate_is_rejected_after_same_metadata_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "sessions" / "2026" / "01" / "02" / "image.jsonl"
            source.parent.mkdir(parents=True)
            image_line = (json.dumps({"timestamp": "2026-01-02T12:00:00Z", "payload": {"item": {"kind": "image_gen.generation"}}}) + "\n").encode()
            source.write_bytes(image_line)
            _, candidate = quota_logic._log_model_changes(source, 0, None, self.engine, collect_images=True)
            self.assertIsNotNone(candidate)
            replacement_record = json.dumps({"timestamp": "2026-01-02T12:00:00Z", "payload": {"item": {"kind": "other"}}}).encode()
            replacement = replacement_record + b" " * (len(image_line) - 1 - len(replacement_record)) + b"\n"
            self.assertEqual(len(replacement), len(image_line))
            temporary_source = source.with_suffix(".tmp")
            temporary_source.write_bytes(replacement)
            os.replace(temporary_source, source)
            os.utime(source, ns=(source.stat().st_atime_ns, candidate[2]))

            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            db.execute("create table file_state(path text)")
            db.execute("insert into file_state values(?)", (str(source),))
            store = type("FakeStore", (), {"db": db, "lock": __import__("threading").RLock()})()
            store._image_suffix_candidates = {str(source): candidate}
            engine = dict(self.engine)
            engine["discover_home"] = lambda _: root
            start = dt.datetime(2026, 1, 2, tzinfo=self.engine_module.UTC)
            end = start + dt.timedelta(days=1)
            with mock.patch("quota_logic._scan_image_file", wraps=quota_logic._scan_image_file) as scan:
                markers, complete = quota_logic._image_events(engine, store, {}, start, end)
            self.assertTrue(complete)
            self.assertEqual(markers, [])
            scan.assert_called_once()

    def test_image_record_with_invalid_timestamp_makes_scan_incomplete(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "sessions" / "2026" / "01" / "02" / "image.jsonl"
            source.parent.mkdir(parents=True)
            source.write_text(
                json.dumps({"timestamp": "not-a-time", "type": "event_msg", "payload": {"item": {"kind": "image_gen.generation"}}}) + "\n",
                encoding="utf-8",
            )
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            store = type("FakeStore", (), {"db": db, "lock": __import__("threading").RLock()})()
            engine = dict(self.engine)
            engine["discover_home"] = lambda _: root
            start = dt.datetime(2026, 1, 2, tzinfo=self.engine_module.UTC)
            end = start + dt.timedelta(days=1)
            markers, complete = quota_logic._image_events(engine, store, {}, start, end)
            self.assertEqual(markers, [])
            self.assertFalse(complete)

    def test_legacy_image_marker_cache_is_rescanned_for_invalid_image_timestamp(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "sessions" / "2026" / "01" / "02" / "image.jsonl"
            source.parent.mkdir(parents=True)
            source.write_text(
                json.dumps({"timestamp": "not-a-time", "type": "event_msg", "payload": {"item": {"kind": "image_gen.generation"}}}) + "\n",
                encoding="utf-8",
            )
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            db.execute("create table image_marker(path text primary key,mtime_ns integer not null,size integer not null,payload text not null)")
            stat = source.stat()
            db.execute(
                "insert into image_marker(path,mtime_ns,size,payload) values(?,?,?,?)",
                (str(source), stat.st_mtime_ns, stat.st_size, "[]"),
            )
            store = type("FakeStore", (), {"db": db, "lock": __import__("threading").RLock()})()
            engine = dict(self.engine)
            engine["discover_home"] = lambda _: root
            start = dt.datetime(2026, 1, 2, tzinfo=self.engine_module.UTC)
            end = start + dt.timedelta(days=1)
            markers, complete = quota_logic._image_events(engine, store, {}, start, end)
            self.assertEqual(markers, [])
            self.assertFalse(complete)

    def test_missing_file_state_table_uses_raw_log_scan_but_other_database_errors_propagate(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        store = type("FakeStore", (), {"db": db})()
        start = dt.datetime(2026, 1, 2, tzinfo=self.engine_module.UTC)
        end = start + dt.timedelta(days=1)
        self.assertIsNone(quota_logic._indexed_source_files(store, start, end))
        db.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            quota_logic._indexed_source_files(store, start, end)

    def test_existing_empty_file_state_does_not_fall_back_to_raw_logs(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("create table file_state(path text)")
        store = type("FakeStore", (), {"db": db})()
        start = dt.datetime(2026, 1, 2, tzinfo=self.engine_module.UTC)
        end = start + dt.timedelta(days=1)
        self.assertEqual(quota_logic._indexed_source_files(store, start, end), [])


if __name__ == "__main__":
    unittest.main()
