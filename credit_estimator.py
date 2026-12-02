# -*- coding: utf-8 -*-
"""
积分预估与实测自动校准引擎。

置信度分级：
- calibrated：真实生成前后余额差值回写（credit_rates_calibrated.json），最优先
- verified  ：人工核实过的固定单价
- estimated ：预置经验单价，展示时带 ~ 前缀
- unknown   ：无单价数据，展示"待首次实测"

角标（price_badge）为 JSONata 表达式，由 build_*_badge 生成，
费率表在生成表达式时内嵌；实测校准后刷新页面即可看到新预估。
"""
import json
import os
import threading
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RATES_PATH = os.path.join(BASE_DIR, "credit_rates.json")
CALIBRATED_PATH = os.path.join(BASE_DIR, "credit_rates_calibrated.json")

_lock = threading.Lock()
_static = None
_calibrated = None


def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _static_rates():
    global _static
    if _static is None:
        d = _load_json(RATES_PATH, {})
        _static = {
            "video": d.get("video_rates_per_second", {}),
            "image": d.get("image_rates_per_image", {}),
        }
    return _static


def _calibrated_rates():
    global _calibrated
    if _calibrated is None:
        _calibrated = _load_json(CALIBRATED_PATH, {"video": {}, "image": {}})
        _calibrated.setdefault("video", {})
        _calibrated.setdefault("image", {})
    return _calibrated


def _save_calibrated():
    tmp = CALIBRATED_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_calibrated, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CALIBRATED_PATH)


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------
def get_video_rate(model, res_lower, audio_state="any"):
    """返回 (rate, confidence)，未命中返回 (None, 'unknown')。"""
    with _lock:
        cal = _calibrated_rates()["video"]
        for key in (f"{model}|{res_lower}|{audio_state}", f"{model}|{res_lower}|any"):
            rec = cal.get(key)
            if rec:
                return rec["credits_per_sec"], "calibrated"
    static = _static_rates()["video"].get(f"{model}|{res_lower}")
    if static:
        return static["rate"], static.get("confidence", "estimated")
    return None, "unknown"


def get_image_rate(model, res_lower=""):
    with _lock:
        cal = _calibrated_rates()["image"]
        for key in (f"{model}|{res_lower}", f"{model}|any"):
            rec = cal.get(key)
            if rec:
                return rec["credits_per_image"], "calibrated"
    static = _static_rates()["image"]
    if res_lower and f"{model}|{res_lower}" in static:
        rec = static[f"{model}|{res_lower}"]
        return rec["rate"], rec.get("confidence", "estimated")
    for k, rec in static.items():
        if k.startswith(f"{model}|"):
            return rec["rate"], rec.get("confidence", "estimated")
    return None, "unknown"


def estimate_video(model, res_lower, duration, audio_state="any"):
    rate, conf = get_video_rate(model, res_lower, audio_state)
    if rate is None:
        return None, None, "unknown"
    return round(rate * duration), rate, conf


def estimate_image(model, res_lower="", num_images=1):
    rate, conf = get_image_rate(model, res_lower)
    if rate is None:
        return None, None, "unknown"
    return round(rate * max(1, num_images)), rate, conf


# ---------------------------------------------------------------------------
# 实测校准
# ---------------------------------------------------------------------------
def record_video_sample(model, res_lower, audio_state, duration, actual_credits):
    if not (0 < actual_credits <= 50000 and duration > 0):
        return
    rate = round(actual_credits / duration, 4)
    now = datetime.now(timezone.utc).isoformat()
    with _lock:
        cal = _calibrated_rates()["video"]
        for key, state in ((f"{model}|{res_lower}|{audio_state}", audio_state),
                           (f"{model}|{res_lower}|any", "any")):
            old = cal.get(key, {})
            cal[key] = {
                "model": model,
                "resolution": res_lower,
                "audio_state": state,
                "credits_per_sec": rate,
                "last_actual_credits": actual_credits,
                "last_duration": duration,
                "samples": old.get("samples", 0) + 1,
                "updated_at": now,
            }
        _save_calibrated()


def record_image_sample(model, res_lower, num_images, actual_credits):
    if not (0 < actual_credits <= 50000):
        return
    rate = round(actual_credits / max(1, num_images), 4)
    now = datetime.now(timezone.utc).isoformat()
    with _lock:
        cal = _calibrated_rates()["image"]
        key = f"{model}|{res_lower or 'any'}"
        old = cal.get(key, {})
        cal[key] = {
            "model": model,
            "resolution": res_lower or "any",
            "credits_per_image": rate,
            "last_actual_credits": actual_credits,
            "samples": old.get("samples", 0) + 1,
            "updated_at": now,
        }
        _save_calibrated()


# ---------------------------------------------------------------------------
# 角标 JSONata 表达式生成
# ---------------------------------------------------------------------------
def _js_str(s):
    return json.dumps(str(s), ensure_ascii=False)


def _fmt_rate(rate):
    return str(int(rate)) if float(rate) == int(rate) else str(rate)


def build_video_badge(model_map, model_expr, res_expr, dur_expr,
                      widget_names, default_res="720p", default_dur=5):
    """
    model_map: {官方模型显示名: updream key}
    model_expr/res_expr/dur_expr: JSONata 表达式（如 widgets.model / $lookup(widgets,"model.resolution")）
    widget_names: depends_on 的 widget id 列表
    返回 (expr, widget_names)
    """
    with _lock:
        cal = dict(_calibrated_rates()["video"])
    entries = {}
    static = _static_rates()["video"]
    mapped = set(model_map.values())
    for k, rec in static.items():
        m = k.split("|", 1)[0]
        if m in mapped:
            entries[k] = (_fmt_rate(rec["rate"]), rec.get("confidence", "estimated")[0])
    for k, rec in cal.items():
        parts = k.split("|")
        if parts[0] in mapped and parts[-1] == "any":
            entries[f"{parts[0]}|{parts[1]}"] = (_fmt_rate(rec["credits_per_sec"]), "c")

    rates_js = ",".join(f'{_js_str(k)}:[{r},{_js_str(c)}]' for k, (r, c) in entries.items())
    # 前端 normalizeWidgetValue 会把 DynamicCombo 类 widget 值转小写，键统一小写匹配
    model_js = ",".join(f'{_js_str(k.lower())}:{_js_str(v)}' for k, v in model_map.items())

    expr = f"""
(
  $modelMap := {{{model_js}}};
  $rates := {{{rates_js}}};
  $m := $lookup($modelMap, $lowercase({model_expr}));
  $resRaw := {res_expr};
  $res := $resRaw ? $lowercase($resRaw) : {_js_str(default_res)};
  $durRaw := {dur_expr};
  $dur := $durRaw ? $number($durRaw) : {default_dur};
  $r := $lookup($rates, $m & "|" & $res);
  $exists($m)
    ? ($r
        ? {{"type":"text","text": ($r[1]="e" ? "~" : "") & $round($r[0] * $dur) & " 积分"}}
        : {{"type":"text","text":"⚡ 积分待首次实测"}})
    : {{"type":"text","text":"⚡ Updream 不支持该模型"}}
)
"""
    return expr.strip(), widget_names


def build_image_badge(model_map, model_expr, widget_names):
    """图片模型：按每张单价展示（分辨率取该模型已知费率中的最优记录）。"""
    with _lock:
        cal = dict(_calibrated_rates()["image"])
    static = _static_rates()["image"]
    mapped = set(model_map.values())
    per_model = {}
    for k, rec in static.items():
        m, res = k.split("|", 1)
        if m in mapped and m not in per_model:
            per_model[m] = (_fmt_rate(rec["rate"]), rec.get("confidence", "estimated")[0])
    for k, rec in cal.items():
        m = k.split("|", 1)[0]
        if m in mapped:
            per_model[m] = (_fmt_rate(rec["credits_per_image"]), "c")

    rates_js = ",".join(f'{_js_str(k)}:[{r},{_js_str(c)}]' for k, (r, c) in per_model.items())
    model_js = ",".join(f'{_js_str(k.lower())}:{_js_str(v)}' for k, v in model_map.items())

    expr = f"""
(
  $modelMap := {{{model_js}}};
  $rates := {{{rates_js}}};
  $m := $lookup($modelMap, $lowercase({model_expr}));
  $r := $lookup($rates, $m);
  $exists($m)
    ? ($r
        ? {{"type":"text","text": ($r[1]="e" ? "~" : "") & $r[0] & " 积分/张"}}
        : {{"type":"text","text":"⚡ 积分待首次实测"}})
    : {{"type":"text","text":"⚡ Updream 不支持该模型"}}
)
"""
    return expr.strip(), widget_names
