# -*- coding: utf-8 -*-
"""
内置 API 节点接管层：把 Updream 平台支持的官方 API 节点的执行改走 Updream
（扣 Updream 积分），node_id 与输入输出完全兼容，现有工作流无需修改。

每个接管项 = 官方节点类 + 一份映射 spec：
- model_map  : 官方模型显示名 -> Updream 模型 key（不在表内的选项会明确报错）
- params     : 官方字段 -> Updream 生成参数（resolution/ratio/duration 等）
- params_fn  : 特殊参数转换（如 Seedream 的 size_preset）
- images     : 官方 IMAGE 输入 -> Updream 图片参数（image=首帧 / last_image=尾帧）
- output     : "video" 或 "image"

ComfyUI 禁止自定义节点覆盖内置 node_id（加载器 ignore 机制），
因此 register_overrides() 在加载器之外直接写入 NODE_CLASS_MAPPINGS。
"""
import asyncio
import json
import re

from comfy_api.latest import io as IO
from comfy_api.latest import ui, InputImpl

from . import credit_estimator
from . import updream_core as core

# ---------------------------------------------------------------------------
# 模型映射表（只映射 Updream 明确支持的组合）
# ---------------------------------------------------------------------------
SEEDANCE2_MODELS = {
    "Seedance 2.0": "sed2",
    "Seedance 2.0 Fast": "sed2-fast",
    "Seedance 2.0 Mini": "sed2-mini",
}

SEEDREAM_MODELS = {
    "seedream 5.0 pro": "seedream-5.0-pro",
    "seedream 5.0 lite": "seedream-5.0-flash",
}

HAILUO3_MODELS = {"MiniMax H3": "hailuo-h3"}

KLING_TURBO_MODELS = {"kling-v2-5-turbo": "kling-v2-5-turbo"}

VIDU2_MODELS = {"viduq2-pro": "vidu-q2-pro"}

_RATIOS = [(1, 1), (4, 3), (3, 4), (16, 9), (9, 16), (3, 2), (2, 3), (21, 9)]


def _closest_ratio(w, h):
    target = w / h
    return min((f"{a}:{b}" for a, b in _RATIOS), key=lambda r: abs(eval(r) - target))


def _seedream_params(fields, kwargs, params):
    preset = fields.get("size_preset") or ""
    m = re.match(r"\((\dK)\).*?\((\d+:\d+)\)", preset)
    if m:
        params["image_resolution"] = m.group(1)
        params["ratio"] = m.group(2)
    elif preset.lower() == "custom":
        w = int(fields.get("width") or 2048)
        h = int(fields.get("height") or 2048)
        params["ratio"] = _closest_ratio(w, h)
        params["image_resolution"] = "1K" if max(w, h) <= 1568 else "2K"
    if fields.get("max_images"):
        params["num_images"] = str(int(fields["max_images"]))


# ---------------------------------------------------------------------------
# 通用执行器
# ---------------------------------------------------------------------------
_KLING_MODE_RE = None


def _parse_kling_mode(mode_str):
    """'pro mode / 5s duration / kling-v2-5-turbo' -> (duration, model_name)"""
    global _KLING_MODE_RE
    if _KLING_MODE_RE is None:
        _KLING_MODE_RE = re.compile(r"(\d+)s\s+duration\s*/\s*(.+)$")
    m = _KLING_MODE_RE.search(mode_str or "")
    if not m:
        raise ValueError(f"无法解析 Kling mode: {mode_str}")
    return int(m.group(1)), m.group(2).strip()


async def _upload_images(tensors, max_count=9):
    return await asyncio.to_thread(core.upload_image_tensor_list, list(tensors), max_count)


async def _generic_execute(spec, kwargs):
    # 模型来源：dynamic combo(dict) / 普通 widget / mode 字符串 / 固定值
    model_field = spec.get("model_field", "model")
    model_val = kwargs.get(model_field)
    if isinstance(model_val, dict):
        fields = dict(model_val)
        label = fields.get("model")
    elif spec.get("mode_field"):
        duration, label = _parse_kling_mode(kwargs.get(spec["mode_field"]))
        fields = dict(kwargs)
        fields["duration"] = duration
    else:
        fields = dict(kwargs)
        label = model_val or spec.get("fixed_model")

    key = spec["model_map"].get(label)
    if key is None:
        supported = "、".join(spec["model_map"].keys())
        raise ValueError(f"Updream 通道暂不支持模型「{label}」，该节点可用: {supported}")

    prompt = (fields.get("prompt") or kwargs.get("prompt") or "").strip()
    params = {}
    for src, dst in spec.get("params", {}).items():
        v = fields.get(src, kwargs.get(src))
        if v is None or v == "" or v == "auto":
            continue
        params[dst] = str(v)
    if spec.get("params_fn"):
        spec["params_fn"](fields, kwargs, params)

    # 音频开关 -> sound
    audio_field = spec.get("audio_field")
    audio_state = "any"
    if audio_field:
        av = fields.get(audio_field)
        if av is False:
            params["sound"] = "false"
            audio_state = "audio_off"
        elif av is True:
            audio_state = "audio_on"

    neg = fields.get("negative_prompt") or kwargs.get("negative_prompt")
    if neg and spec.get("negative_param"):
        params["negative_prompt"] = neg

    for f in spec.get("reject_fields", []):
        if kwargs.get(f) or fields.get(f):
            raise ValueError(f"Updream 通道不支持输入「{f}」，请断开后重试")

    # 首帧/尾帧等单图输入
    for field, param in spec.get("images", {}).items():
        img = kwargs.get(field)
        if img is not None:
            urls = await _upload_images([img], 1)
            if urls:
                params[param] = urls[0]

    # Autogrow 参考素材（在 dynamic dict 或 kwargs 里）
    ref_field = spec.get("ref_images_field", "reference_images")
    ref_images = fields.get(ref_field) or kwargs.get(ref_field) or {}
    ref_videos = fields.get("reference_videos") or {}
    if fields.get("reference_audios") or kwargs.get("reference_audios"):
        raise ValueError("Updream 通道不支持参考音频")
    if fields.get("reference_assets") or kwargs.get("reference_assets"):
        raise ValueError("Updream 通道不支持资产库引用，请直接连接图片/视频")
    if ref_images:
        urls = await _upload_images(list(ref_images.values()), 9)
        if urls:
            params["ref_images" if spec["output"] == "video" else "reference_images"] = json.dumps(urls)
            if spec["output"] == "video":
                params.setdefault("generate_type", "ref2v")
    if ref_videos:
        urls = []
        for v in list(ref_videos.values())[:3]:
            urls.append(await asyncio.to_thread(core.upload_video_input, v))
        params["ref_videos"] = json.dumps(urls)
        params.setdefault("generate_type", "ref2v")

    # 校准信息
    is_video = spec["output"] == "video"
    calib = {
        "kind": "video" if is_video else "image",
        "model": key,
        "resolution": params.get("resolution") or params.get("image_resolution") or spec.get("default_res", ""),
        "audio_state": audio_state,
    }
    if is_video:
        try:
            calib["duration"] = int(float(params.get("duration") or spec.get("default_dur", 5)))
        except (TypeError, ValueError):
            calib["duration"] = spec.get("default_dur", 5)
    else:
        try:
            calib["num_images"] = int(params.get("num_images") or 1)
        except (TypeError, ValueError):
            calib["num_images"] = 1

    kind = "video" if is_video else "image"
    data, credit_text = await asyncio.to_thread(
        core.run_generation, kind, key, prompt, params, 3600, calib
    )
    urls = core.extract_result_urls(data)
    if not urls:
        raise RuntimeError(f"生成完成但没有返回结果: {json.dumps(data, ensure_ascii=False)[:500]}")

    if not is_video:
        import io as pyio
        import numpy as np
        import torch
        from PIL import Image
        pils = []
        for u in urls:
            raw = await asyncio.to_thread(core.download_file, u)
            pils.append(Image.open(pyio.BytesIO(raw)).convert("RGB"))
        w, h = pils[0].size
        tensors = []
        for pil in pils:
            if pil.size != (w, h):
                pil = pil.resize((w, h), Image.LANCZOS)
            tensors.append(torch.from_numpy(np.asarray(pil).astype(np.float32) / 255.0))
        return IO.NodeOutput(torch.stack(tensors, dim=0), ui=ui.PreviewText(credit_text))

    path = await asyncio.to_thread(core.download_to_output, urls[0], ".mp4")
    return IO.NodeOutput(InputImpl.VideoFromFile(path), ui=ui.PreviewText(credit_text + f"\n📁 {path}"))


# ---------------------------------------------------------------------------
# 角标
# ---------------------------------------------------------------------------
def _video_badge(model_map, model_expr, res_expr, dur_expr, widgets,
                 default_res="720p", default_dur=5):
    expr, names = credit_estimator.build_video_badge(
        model_map, model_expr, res_expr, dur_expr, widgets, default_res, default_dur
    )
    return IO.PriceBadge(depends_on=IO.PriceBadgeDepends(widgets=names), expr=expr)


def _image_badge(model_map, model_expr, widgets):
    expr, names = credit_estimator.build_image_badge(model_map, model_expr, widgets)
    return IO.PriceBadge(depends_on=IO.PriceBadgeDepends(widgets=names), expr=expr)


# DynamicCombo 嵌套字段的 JSONata 取法（与官方角标一致）
DC_MODEL = "widgets.model"
DC_RES = '$lookup(widgets, "model.resolution")'
DC_DUR = '$lookup(widgets, "model.duration")'

# Kling mode 字符串（'pro mode / 5s duration / kling-v2-5-turbo'）解析
KLING_MODE_MODEL = '$substringAfter($substringAfter(widgets.mode, " / "), " / ")'
KLING_MODE_DUR = '$substringBefore($substringAfter(widgets.mode, " / "), "s")'


def _specs():
    """延迟导入官方节点类，任一失败不影响其余（兼容不同 ComfyUI 版本）。"""
    specs = []

    def add(module_name, class_name, spec, badge_factory, desc):
        try:
            import importlib
            module = importlib.import_module(module_name)
            base_cls = getattr(module, class_name)
        except Exception as e:
            core._log(f"[Updream] 跳过 {class_name}（当前 ComfyUI 版本无此节点）: {e}")
            return
        spec["class_name"] = class_name
        specs.append((base_cls, spec, badge_factory, desc))

    sd2_params = {"resolution": "resolution", "ratio": "aspect_ratio", "duration": "duration"}
    sd2_badge = lambda: _video_badge(SEEDANCE2_MODELS, DC_MODEL, DC_RES, DC_DUR,
                                     ["model", "model.resolution", "model.duration"])
    sd2_spec = {"model_map": SEEDANCE2_MODELS, "params": sd2_params,
                "audio_field": "generate_audio", "output": "video",
                "default_res": "720p", "default_dur": 5}

    add("comfy_api_nodes.nodes_bytedance", "ByteDance2TextToVideoNode",
        dict(sd2_spec), sd2_badge, "Seedance 2.0 文生视频")

    add("comfy_api_nodes.nodes_bytedance", "ByteDance2ReferenceNode",
        dict(sd2_spec), sd2_badge, "Seedance 2.0 参考生视频")

    add("comfy_api_nodes.nodes_bytedance", "ByteDance2FirstLastFrameNode",
        {**sd2_spec,
         "images": {"first_frame": "image", "last_frame": "last_image"},
         "reject_fields": ["first_frame_asset_id", "last_frame_asset_id"]},
        sd2_badge, "Seedance 2.0 首尾帧生视频")

    add("comfy_api_nodes.nodes_bytedance", "ByteDanceSeedreamNodeV2",
        {"model_map": SEEDREAM_MODELS, "params": {}, "params_fn": _seedream_params,
         "ref_images_field": "images", "output": "image"},
        lambda: _image_badge(SEEDREAM_MODELS, DC_MODEL, ["model"]),
        "Seedream 5.0 图片生成")

    h3_params = {"resolution": "resolution", "ratio": "aspect_ratio", "duration": "duration"}
    h3_badge = lambda: _video_badge(HAILUO3_MODELS, DC_MODEL, DC_RES, DC_DUR,
                                    ["model", "model.resolution", "model.duration"],
                                    default_res="768p")
    h3_spec = {"model_map": HAILUO3_MODELS, "output": "video",
               "default_res": "768p", "default_dur": 5}

    add("comfy_api_nodes.nodes_minimax", "MinimaxHailuo03TextToVideoNode",
        {**h3_spec, "params": dict(h3_params)}, h3_badge, "MiniMax H3 文生视频")

    add("comfy_api_nodes.nodes_minimax", "MinimaxHailuo03FirstLastFrameNode",
        {**h3_spec,
         "params": {"resolution": "resolution", "duration": "duration"},
         "images": {"first_frame": "image", "last_frame": "last_image"}},
        h3_badge, "MiniMax H3 首尾帧生视频")

    add("comfy_api_nodes.nodes_minimax", "MinimaxHailuo03ReferenceNode",
        {**h3_spec, "params": dict(h3_params)}, h3_badge, "MiniMax H3 参考生视频")

    add("comfy_api_nodes.nodes_kling", "KlingTextToVideoNode",
        {"model_map": KLING_TURBO_MODELS, "mode_field": "mode",
         "params": {"aspect_ratio": "aspect_ratio"},
         "negative_param": True, "output": "video", "default_res": "default"},
        lambda: _video_badge(KLING_TURBO_MODELS, KLING_MODE_MODEL, '"default"',
                             KLING_MODE_DUR, ["mode"], default_res="default"),
        "Kling 2.5 Turbo 文生视频")

    add("comfy_api_nodes.nodes_kling", "KlingImage2VideoNode",
        {"model_map": KLING_TURBO_MODELS, "model_field": "model_name",
         "params": {"aspect_ratio": "aspect_ratio", "duration": "duration"},
         "images": {"start_frame": "image"},
         "negative_param": True, "output": "video", "default_res": "default"},
        lambda: _video_badge(KLING_TURBO_MODELS, "widgets.model_name", '"default"',
                             "widgets.duration", ["model_name", "duration"],
                             default_res="default"),
        "Kling 2.5 Turbo 图生视频")

    vidu_badge = lambda: _video_badge(VIDU2_MODELS, "widgets.model", "widgets.resolution",
                                      "widgets.duration", ["model", "resolution", "duration"])

    add("comfy_api_nodes.nodes_vidu", "Vidu2ImageToVideoNode",
        {"model_map": VIDU2_MODELS,
         "params": {"resolution": "resolution", "duration": "duration"},
         "images": {"image": "image"},
         "output": "video", "default_res": "720p"},
        vidu_badge, "Vidu Q2 Pro 图生视频")

    add("comfy_api_nodes.nodes_vidu", "Vidu2StartEndToVideoNode",
        {"model_map": VIDU2_MODELS,
         "params": {"resolution": "resolution", "duration": "duration"},
         "images": {"first_frame": "image", "end_frame": "last_image"},
         "output": "video", "default_res": "720p"},
        vidu_badge, "Vidu Q2 Pro 首尾帧生视频")

    return specs


# ---------------------------------------------------------------------------
# 动态生成接管类并注册
# ---------------------------------------------------------------------------
def _make_override_class(base_cls, spec, badge_factory, desc):
    node_id = base_cls.GET_SCHEMA().node_id
    original_display = base_cls.GET_SCHEMA().display_name or node_id
    badge = badge_factory()

    async def execute(cls, **kwargs):
        return await _generic_execute(spec, kwargs)

    def define_schema(cls):
        s = base_cls.define_schema()
        s.display_name = f"{original_display} (Updream)"
        s.description = f"通过 Updream 平台运行（扣 Updream 积分）。{desc}。"
        s.price_badge = badge
        return s

    return node_id, type(
        f"Updream_{base_cls.__name__}",
        (base_cls,),
        {"define_schema": classmethod(define_schema),
         "execute": classmethod(execute)},
    )


def register_overrides():
    """直接写入 NODE_CLASS_MAPPINGS 完成替换（绕过加载器的内置 ID 保护）。"""
    import nodes as comfy_nodes

    for base_cls, spec, badge_factory, desc in _specs():
        try:
            node_id, override = _make_override_class(base_cls, spec, badge_factory, desc)
            override.RELATIVE_PYTHON_MODULE = "custom_nodes.ComfyUI-Updream"
            comfy_nodes.NODE_CLASS_MAPPINGS[node_id] = override
            schema = override.GET_SCHEMA()
            if schema.display_name is not None:
                comfy_nodes.NODE_DISPLAY_NAME_MAPPINGS[node_id] = schema.display_name
            core._log(f"[Updream] 已接管内置节点: {node_id}（扣 Updream 积分）")
        except Exception as e:
            core._log(f"[Updream] 接管 {spec.get('class_name')} 失败: {e}")
