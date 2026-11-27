"""Shared pure presentation rules for the native and Qt monitor front ends."""

from __future__ import annotations

import datetime as dt
import math

from quota_logic import EQUIVALENT_PRICES, _format_money, _price_key

import app as usage_engine

BEIJING_TIME = dt.timezone(dt.timedelta(hours=8))


def finite_number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


MODEL_VISUALS = (
    ("gpt-6.2-astra", "GPT-6.2 Astra", "astra"),
    ("gpt-6.2-sol", "GPT-6.2 Sol", "sol"),
    ("gpt-6-astra", "GPT-6 Astra", "astra"),
    ("gpt-6.1-sol", "GPT-6.1 Sol", "sol"),
    ("gpt-6.1-terra", "GPT-6.1 Terra", "terra"),
    ("gpt-6-sol", "GPT-6 Sol", "sol"),
    ("gpt-6-luna", "GPT-6 Luna", "luna"),
    ("gpt-5.6-sol", "GPT-5.6 Sol", "sol"),
    ("gpt-5.6-terra", "GPT-5.6 Terra", "terra"),
    ("gpt-5.6-luna", "GPT-5.6 Luna", "luna"),
)


def model_identity(model):
    if not isinstance(model, dict):
        return ""
    return " ".join(
        str(model.get(field) or "").lower()
        for field in ("model", "fullName", "name")
    )


def present_model(model):
    """Add stable display fields without changing the underlying usage values."""
    item = dict(model)
    model_id = item.get("fullName") or item.get("model") or ""
    calls = item.get("calls") or 0
    item["usdPerCallText"] = "—"
    if _price_key(vars(usage_engine), model_id) not in EQUIVALENT_PRICES["models"]:
        item["usdText"] = "未定价"
    elif calls:
        average = item["usd"] / calls
        item["usdPerCallText"] = (
            "<$0.0001" if 0 < average < 0.0001 else f"${average:,.4f}"
        )
    identity = model_identity(item)
    for identifier, display_name, visual_key in MODEL_VISUALS:
        if identifier in identity:
            item["displayName"] = display_name
            item["visualKey"] = visual_key
            return item
    item["displayName"] = (
        item.get("name") or item.get("fullName") or item.get("model") or "未识别模型"
    )
    item["visualKey"] = "other"
    return item


def enrich_presentation(raw, result):
    """Apply the Qt wrapper's quota, image, and model display rules in place."""
    capacity = raw.get("capacity") if isinstance(raw.get("capacity"), dict) else {}
    current = capacity.get("current") if isinstance(capacity.get("current"), dict) else {}
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    image_generations = int(current.get("image_generations") or 0)
    image_proxy_available = bool(current.get("image_proxy_available"))
    image_total_available = bool(current.get("image_total_available"))
    if current.get("available"):
        result["currentQuota"] = summary.get("estimatedQuota") or "$—"
        result["currentQuotaAvailable"] = True
        method = current.get("estimate_method")
        if method == "at_limit":
            estimate_detail = "按达到 100% 时的同步用量估算"
        elif method == "single_point":
            estimate_detail = "按最新 1 点比例估算（满 6 点且跨度达 5 个百分点后采用多点拟合）"
        else:
            estimate_detail = f"按最近 {int(current.get('fit_point_count') or 0)} 点拟合估算"
        used_percent = finite_number(current.get("used_percent"))
        used_text = f"{used_percent:.0f}%" if used_percent is not None else "未知"
        result["currentQuotaDetail"] = (
            f"当前已用 {used_text}，"
            f"已积累 {int(current.get('observation_count') or 0)} 个有效观测点；"
            f"{estimate_detail}；"
            "周期早期或使用方式变化时仍可能有较大偏差"
        )
    else:
        result["currentQuota"] = "$—"
        result["currentQuotaAvailable"] = False
        result["currentQuotaDetail"] = current.get("reason") or "正在识别本周期总额度"
    result["quotaScope"] = capacity.get("account_scope") or "基于本机当前 Codex 日志，未按账户 ID 隔离。"
    result["equivalentScope"] = "用户约定的用量美元等价，不是 API 或订阅账单。"
    result["imageProxyDetail"] = (
        "每次图片生成按本周期可定价文本轮次均价的 3–5 倍估算。"
        if image_generations else ""
    )
    result["sparkExcluded"] = int(summary.get("spark_excluded_tokens") or 0)
    result["imageGenerations"] = image_generations
    result["imageProxyAvailable"] = image_proxy_available
    result["imageTotalAvailable"] = image_total_available
    result["imageUsdRange"] = (
        f"{_format_money(float(current.get('image_usd_low') or 0.0))}–"
        f"{_format_money(float(current.get('image_usd_high') or 0.0))}"
        if image_generations and image_proxy_available
        else "无法估算" if image_generations else "$—"
    )
    if not image_total_available:
        result["ready"] = False
        result["amount"] = "$—"
    result["estimateDetail"] = (
        "" if result.get("ready") else current.get("reason") or "本周期用量暂不可估算。"
    )
    result["models"] = [
        present_model(model)
        for model in result.get("models", [])
        if not any(excluded in model_identity(model)
                   for excluded in ("gpt-5.3-codex-spark", "codex-auto-review"))
    ]
    return result


def headless_presentation(raw):
    """Project the documented scan result into the fields used by the native UI."""
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    capacity = raw.get("capacity") if isinstance(raw.get("capacity"), dict) else {}
    current = capacity.get("current") if isinstance(capacity.get("current"), dict) else {}
    total_ready = bool(current.get("image_total_available", True))
    amount_value = summary.get("usd")
    ready = amount_value is not None and total_ready
    week = (raw.get("range") or {}).get("week_cycle") or {}
    start = week.get("start")
    reset = week.get("reset_at")

    def clock(value):
        if not value:
            return "—"
        parsed = usage_engine.parse_ts(value)
        if parsed is None:
            return "—"
        return parsed.astimezone(BEIJING_TIME).strftime("%m-%d %H:%M")

    def amount_text(value):
        return "$—" if value is None else f"${float(value):,.2f}"

    models = []
    for source in raw.get("models") or []:
        model = source.get("model") or ""
        price_key = _price_key(vars(usage_engine), model)
        item = {
            "name": model,
            "fullName": model,
            "calls": source.get("events", 0),
            "usd": source.get("usd"),
        }
        item["usdText"] = amount_text(source.get("usd"))
        if price_key in EQUIVALENT_PRICES["models"]:
            pass
        else:
            item["usdText"] = "未定价"
        models.append(item)
    result = {
        "ready": ready,
        "amount": amount_text(amount_value) if ready else "$—",
        "cycleAvailable": bool(week.get("available")),
        "cycleStart": clock(start),
        "cycleReset": clock(reset),
        "cycleUsed": finite_number(week.get("used_percent")),
        "cycleUsedFraction": (
            min(1.0, max(0.0, finite_number(week.get("used_percent")) / 100.0))
            if finite_number(week.get("used_percent")) is not None else None
        ),
        "tokensExact": f"{int(summary.get('total_tokens') or 0):,}",
        "models": models,
        "currentQuota": summary.get("estimatedQuota") or "$—",
        "currentQuotaAvailable": bool(current.get("available")),
        "quotaScope": capacity.get("account_scope") or "基于本机当前 Codex 日志，未按账户 ID 隔离。",
        "imageGenerations": int(current.get("image_generations") or 0),
        "imageProxyDetail": "",
    }
    image_generations = int(current.get("image_generations") or 0)
    result["imageProxyAvailable"] = bool(current.get("image_proxy_available"))
    result["imageTotalAvailable"] = total_ready
    result["imageUsdRange"] = (
        f"{_format_money(float(current.get('image_usd_low') or 0.0))}–"
        f"{_format_money(float(current.get('image_usd_high') or 0.0))}"
        if image_generations and current.get("image_proxy_available")
        else "无法估算" if image_generations else "$—"
    )
    result["imageProxyDetail"] = (
        "每次图片生成按本周期可定价文本轮次均价的 3–5 倍估算。"
        if image_generations else ""
    )
    result["currentQuotaDetail"] = ""
    result["estimateDetail"] = ""
    return enrich_presentation(raw, result)


def qml_summary(presentation):
    """Reduce a presentation object to the public QML data contract."""
    fields = (
        "ready", "amount", "currentQuotaAvailable", "currentQuota", "cycleUsed",
        "cycleUsedFraction", "cycleAvailable", "cycleReset", "tokensExact",
        "imageGenerations", "imageUsdRange", "estimateDetail", "currentQuotaDetail",
        "quotaScope", "imageProxyDetail", "models",
    )
    result = {key: presentation.get(key) for key in fields}
    result["models"] = [
        {key: item[key] for key in ("displayName", "name", "model", "calls", "usdPerCallText", "usdText") if key in item}
        for item in presentation.get("models", [])
    ]
    return result
