
import unittest

from monitor_presentation import headless_presentation, qml_summary
from native.refresh_worker import saved_window_geometry


def raw_result():
    return {
        "generated_at": "2026-11-22T08:40:00Z",
        "range": {
            "name": "week_cycle",
            "start": "2026-11-22T00:00:00Z",
            "end": "2026-11-22T08:40:00Z",
            "week_cycle": {
                "available": True,
                "start": "2026-11-22T00:00:00Z",
                "end": "2026-11-22T08:40:00Z",
                "reset_at": "2026-11-29T00:00:00Z",
                "used_percent": 12.5,
            },
        },
        "summary": {
            "usd": 0.424,
            "total_tokens": 210000,
            "events": 2,
            "models": 1,
            "estimatedQuota": "$1.63",
            "spark_excluded_tokens": 0,
        },
        "models": [{
            "model": "gpt-6.2-sol",
            "events": 2,
            "usd": 0.424,
            "total_tokens": 210000,
        }],
        "capacity": {
            "account_scope": "本机 Codex 日志。",
            "current": {
                "available": True,
                "used_percent": 13,
                "image_generations": 0,
                "image_total_available": True,
                "image_proxy_available": True,
                "image_usd_low": 0,
                "image_usd_high": 0,
                "observation_count": 1,
                "fit_point_count": 1,
                "estimate_method": "single_point",
            },
        },
    }


class NativePresentationTests(unittest.TestCase):
    def test_normal_week_presents_native_spend_quota_and_model_cost(self):
        result = qml_summary(headless_presentation(raw_result()))
        self.assertTrue(result["ready"])
        self.assertEqual(result["amount"], "$0.42")
        self.assertTrue(result["currentQuotaAvailable"])
        self.assertEqual(result["currentQuota"], "$1.63")
        self.assertEqual(result["cycleUsedFraction"], 0.125)
        self.assertEqual(result["models"][0]["usdPerCallText"], "$0.2120")

    def test_unavailable_quota_and_image_total_are_explained(self):
        raw = raw_result()
        raw["capacity"]["current"].update({
            "available": False,
            "reason": "本周期用量暂不可估算。",
            "image_total_available": False,
            "image_proxy_available": False,
        })
        raw["summary"]["estimatedQuota"] = None
        raw["range"]["week_cycle"] = {"available": False}
        result = qml_summary(headless_presentation(raw))
        self.assertFalse(result["ready"])
        self.assertEqual(result["amount"], "$—")
        self.assertFalse(result["currentQuotaAvailable"])
        self.assertEqual(result["estimateDetail"], "本周期用量暂不可估算。")

    def test_image_proxy_range_is_presented_from_capacity_metadata(self):
        raw = raw_result()
        raw["capacity"]["current"].update({
            "image_generations": 2,
            "image_usd_low": 1.2,
            "image_usd_high": 2.0,
        })
        result = qml_summary(headless_presentation(raw))
        self.assertEqual(result["imageUsdRange"], "$1.20–$2.00")
        self.assertIn("3–5 倍", result["imageProxyDetail"])

    def test_unpriced_model_remains_visible_and_labeled(self):
        raw = raw_result()
        raw["models"].append({
            "model": "future-unknown-model",
            "events": 1,
            "usd": 0,
            "total_tokens": 100,
        })
        result = qml_summary(headless_presentation(raw))
        self.assertEqual(len(result["models"]), 2)
        self.assertEqual(result["models"][1]["usdText"], "未定价")

    def test_malformed_cycle_percentage_remains_displayable(self):
        raw = raw_result()
        raw["capacity"]["current"]["used_percent"] = "bad"
        raw["range"]["week_cycle"]["used_percent"] = "bad"
        result = qml_summary(headless_presentation(raw))
        self.assertIsNone(result["cycleUsed"])
        self.assertIsNone(result["cycleUsedFraction"])
        self.assertIn("当前已用 未知", result["currentQuotaDetail"])

    def test_cycle_percentage_clamps_fill_and_uses_beijing_time(self):
        raw = raw_result()
        raw["range"]["week_cycle"]["used_percent"] = 101
        result = qml_summary(headless_presentation(raw))
        self.assertEqual(result["cycleUsed"], 101)
        self.assertEqual(result["cycleUsedFraction"], 1.0)
        self.assertEqual(result["cycleReset"], "11-29 08:00")

    def test_missing_percentage_remains_available_without_a_filled_bar(self):
        raw = raw_result()
        raw["capacity"]["current"]["used_percent"] = None
        raw["range"]["week_cycle"]["used_percent"] = None
        result = qml_summary(headless_presentation(raw))
        self.assertIsNone(result["cycleUsed"])
        self.assertIsNone(result["cycleUsedFraction"])

    def test_saved_geometry_accepts_numeric_strings_and_rejects_invalid_sizes(self):
        self.assertEqual(
            saved_window_geometry({"x": "-10", "y": "20.0", "width": "490", "height": "760"}),
            {"x": -10, "y": 20, "width": 490, "height": 760},
        )
        self.assertEqual(
            saved_window_geometry({"x": 0, "y": 0, "width": "400", "height": "500"}),
            {},
        )


if __name__ == "__main__":
    unittest.main()
