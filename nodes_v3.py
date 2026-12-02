# -*- coding: utf-8 -*-
"""Updream 自有 V3 节点：右上角带 Updream 积分 badge，实际消耗显示在节点输出。"""
import asyncio
import io as pyio
import json

import numpy as np
import torch
from PIL import Image

from comfy_api.latest import io as IO
from comfy_api.latest import ui, InputImpl

from . import credit_estimator
from . import updream_core as core

UP_BADGE_EXPR = '({"type":"text","text":"⚡ Updream 积分"})'


def _updream_badge():
    return IO.PriceBadge(
        depends_on=IO.PriceBadgeDepends(widgets=["model"]),
        expr=UP_BADGE_EXPR,
    )


def _own_model_map(kind):
    """{key: key}——角标表达式用 $substringAfter(widgets.model, " | ") 取出 key 后查表。"""
    values = [core.parse_model_choice(c) for c in core.model_choices(kind)]
    return {v: v for v in values}


def _own_video_badge():
    expr, names = credit_estimator.build_video_badge(
        _own_model_map("video"),
        '$substringAfter(widgets.model, " | ")',
        '(widgets.resolution != "auto" ? widgets.resolution : "")',
        '(widgets.duration > 0 ? widgets.duration : 0)',
        ["model", "resolution", "duration"],
    )
    return IO.PriceBadge(depends_on=IO.PriceBadgeDepends(widgets=names), expr=expr)


def _own_image_badge():
    expr, names = credit_estimator.build_image_badge(
        _own_model_map("image"),
        '$substringAfter(widgets.model, " | ")',
        ["model"],
    )
    return IO.PriceBadge(depends_on=IO.PriceBadgeDepends(widgets=names), expr=expr)


class UpdreamCredits(IO.ComfyNode):
    @classmethod
    def define_schema(cls):
        return IO.Schema(
            node_id="UpdreamCredits",
            display_name="Updream 积分查询",
            category="Updream",
            description="查询 Updream 账户积分余额与会员信息",
            inputs=[],
            outputs=[IO.String.Output(display_name="积分信息")],
        )

    @classmethod
    async def execute(cls):
        def _query():
            resp = core.run_cli(["auth", "status"], timeout=60)
            data = resp.get("data", {})
            c = data.get("credits", {}) or {}
            user = data.get("user", {}) or {}
            lines = [
                f"👤 用户: {user.get('username', '?')} (ID: {user.get('id', '?')})",
                f"💎 积分余额: {c.get('balance_credits', '?')}",
                f"   · 永久积分: {c.get('permanent_credits', '?')}",
                f"   · 临时积分: {c.get('temporary_credits', '?')}",
                f"   · 冻结中: {c.get('frozen_credits', '?')}",
                f"📅 今日已用: {c.get('today_credits', '?')} / 本月已用: {c.get('month_credits', '?')}",
                f"⭐ 会员: {c.get('membership', '?')}（有效期至 {c.get('membership_end_at', '?')}）",
            ]
            if core.SESSION_SPENT["credits"]:
                lines.append(f"📊 本次 ComfyUI 会话累计消耗: {core.SESSION_SPENT['credits']}")
            text = "\n".join(lines)
            core._log(f"[Updream]\n{text}")
            return text

        text = await asyncio.to_thread(_query)
        return IO.NodeOutput(text, ui=ui.PreviewText(text))


class UpdreamImage(IO.ComfyNode):
    @classmethod
    def define_schema(cls):
        return IO.Schema(
            node_id="UpdreamImage",
            display_name="Updream 图片生成",
            category="Updream",
            description="使用 Updream 平台的模型生成图片，扣 Updream 积分",
            inputs=[
                IO.Combo.Input("model", options=core.model_choices("image")),
                IO.String.Input("prompt", multiline=True, default=""),
                IO.Combo.Input("ratio", options=["auto", "1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"]),
                IO.Combo.Input("resolution", options=["auto", "1K", "2K", "4K"]),
                IO.Image.Input("reference_images", optional=True,
                               tooltip="参考图（图生图/多图参考），batch 中每张都会上传"),
                IO.String.Input("extra_params", multiline=True, default="", optional=True,
                                tooltip="高级参数，每行一个 key=value，例如 num_images=2"),
            ],
            outputs=[
                IO.Image.Output(display_name="图像"),
                IO.String.Output(display_name="积分信息"),
            ],
            is_api_node=True,
            price_badge=_own_image_badge(),
        )

    @classmethod
    async def execute(cls, model, prompt, ratio, resolution,
                      reference_images=None, extra_params=None):
        def _run():
            if not prompt.strip() and reference_images is None:
                raise ValueError("提示词不能为空")
            params = core.parse_extra_params(extra_params)
            if ratio != "auto":
                params.setdefault("ratio", ratio)
            if resolution != "auto":
                params.setdefault("image_resolution", resolution)
            if reference_images is not None:
                urls = core.upload_image_tensor(reference_images)
                if urls:
                    params["reference_images"] = json.dumps(urls)

            key = core.parse_model_choice(model)
            calib = {
                "kind": "image", "model": key,
                "resolution": params.get("image_resolution", ""),
                "num_images": int(params.get("num_images", 1) or 1),
            }
            data, credit_text = core.run_generation(
                "image", key, prompt, params, timeout=1800, calib=calib
            )
            urls = core.extract_result_urls(data)
            if not urls:
                raise RuntimeError(f"生成完成但没有返回图片: {json.dumps(data, ensure_ascii=False)[:500]}")

            pil_images = []
            for url in urls:
                raw = core.download_file(url)
                pil_images.append(Image.open(pyio.BytesIO(raw)).convert("RGB"))
            w, h = pil_images[0].size
            tensors = []
            for pil in pil_images:
                if pil.size != (w, h):
                    pil = pil.resize((w, h), Image.LANCZOS)
                tensors.append(torch.from_numpy(np.asarray(pil).astype(np.float32) / 255.0))
            return torch.stack(tensors, dim=0), credit_text

        image, credit_text = await asyncio.to_thread(_run)
        return IO.NodeOutput(image, credit_text, ui=ui.PreviewText(credit_text))


class UpdreamVideo(IO.ComfyNode):
    @classmethod
    def define_schema(cls):
        return IO.Schema(
            node_id="UpdreamVideo",
            display_name="Updream 视频生成",
            category="Updream",
            description="使用 Updream 平台的模型生成视频，扣 Updream 积分",
            inputs=[
                IO.Combo.Input("model", options=core.model_choices("video")),
                IO.String.Input("prompt", multiline=True, default=""),
                IO.Int.Input("duration", default=0, min=0, max=60, step=1,
                             tooltip="秒，0 = 使用模型默认时长"),
                IO.Combo.Input("resolution", options=["auto", "480p", "540p", "720p", "1080p", "2K", "4K", "4k"]),
                IO.Combo.Input("aspect_ratio", options=["auto", "16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "adaptive"]),
                IO.Image.Input("first_frame", optional=True, tooltip="首帧图片（图生视频）"),
                IO.String.Input("extra_params", multiline=True, default="", optional=True,
                                tooltip="高级参数，每行一个 key=value"),
            ],
            outputs=[
                IO.Video.Output(display_name="视频"),
                IO.String.Output(display_name="视频路径"),
                IO.String.Output(display_name="积分信息"),
            ],
            is_api_node=True,
            price_badge=_own_video_badge(),
        )

    @classmethod
    async def execute(cls, model, prompt, duration, resolution, aspect_ratio,
                      first_frame=None, extra_params=None):
        def _run():
            if not prompt.strip() and first_frame is None:
                raise ValueError("提示词不能为空")
            params = core.parse_extra_params(extra_params)
            if duration and duration > 0:
                params.setdefault("duration", str(duration))
            if resolution != "auto":
                params.setdefault("resolution", resolution)
            if aspect_ratio != "auto":
                params.setdefault("aspect_ratio", aspect_ratio)
            if first_frame is not None:
                urls = core.upload_image_tensor(first_frame, max_count=1)
                if urls:
                    params["image"] = urls[0]

            key = core.parse_model_choice(model)
            calib = {
                "kind": "video", "model": key,
                "resolution": params.get("resolution", ""),
                "duration": duration if duration > 0 else 5,
                "audio_state": "audio_off" if params.get("sound") == "false" else "any",
            }
            data, credit_text = core.run_generation(
                "video", key, prompt, params, timeout=3600, calib=calib
            )
            urls = core.extract_result_urls(data)
            if not urls:
                raise RuntimeError(f"生成完成但没有返回视频: {json.dumps(data, ensure_ascii=False)[:500]}")
            path = core.download_to_output(urls[0], ".mp4")
            return path, credit_text

        path, credit_text = await asyncio.to_thread(_run)
        video = InputImpl.VideoFromFile(path)
        return IO.NodeOutput(video, path, credit_text,
                             ui=ui.PreviewText(credit_text + f"\n📁 {path}"))


class UpdreamText(IO.ComfyNode):
    @classmethod
    def define_schema(cls):
        return IO.Schema(
            node_id="UpdreamText",
            display_name="Updream 文本生成 (LLM)",
            category="Updream",
            description="使用 Updream 平台的大语言模型生成文本，扣 Updream 积分",
            inputs=[
                IO.Combo.Input("model", options=core.model_choices("text")),
                IO.String.Input("prompt", multiline=True, default=""),
                IO.String.Input("extra_params", multiline=True, default="", optional=True),
            ],
            outputs=[
                IO.String.Output(display_name="文本"),
                IO.String.Output(display_name="积分信息"),
            ],
            is_api_node=True,
            price_badge=_updream_badge(),
        )

    @classmethod
    async def execute(cls, model, prompt, extra_params=None):
        def _run():
            if not prompt.strip():
                raise ValueError("提示词不能为空")
            params = core.parse_extra_params(extra_params)
            data, credit_text = core.run_generation(
                "text", core.parse_model_choice(model), prompt, params, timeout=600
            )
            task = data.get("task", {}) or {}
            text = (task.get("result") or {}).get("text", "")
            if not text:
                raise RuntimeError(f"生成完成但没有返回文本: {json.dumps(data, ensure_ascii=False)[:500]}")
            return text, credit_text

        text, credit_text = await asyncio.to_thread(_run)
        return IO.NodeOutput(text, credit_text, ui=ui.PreviewText(text + "\n\n" + credit_text))


class UpdreamAudio(IO.ComfyNode):
    @classmethod
    def define_schema(cls):
        return IO.Schema(
            node_id="UpdreamAudio",
            display_name="Updream 语音/音乐生成",
            category="Updream",
            description="使用 Updream 平台生成语音或音乐，扣 Updream 积分，文件保存到 output/updream",
            inputs=[
                IO.Combo.Input("model", options=core.model_choices("audio")),
                IO.String.Input("prompt", multiline=True, default="",
                                tooltip="语音模型填要朗读的文本，音乐模型填音乐描述"),
                IO.String.Input("extra_params", multiline=True, default="", optional=True),
            ],
            outputs=[
                IO.String.Output(display_name="音频路径"),
                IO.String.Output(display_name="积分信息"),
            ],
            is_api_node=True,
            price_badge=_updream_badge(),
        )

    @classmethod
    async def execute(cls, model, prompt, extra_params=None):
        def _run():
            if not prompt.strip():
                raise ValueError("提示词不能为空")
            value = core.parse_model_choice(model)
            kind = "music" if value in core.MUSIC_MODEL_VALUES else "audio"
            params = core.parse_extra_params(extra_params)
            data, credit_text = core.run_generation(kind, value, prompt, params, timeout=1800)
            urls = core.extract_result_urls(data)
            if not urls:
                raise RuntimeError(f"生成完成但没有返回音频: {json.dumps(data, ensure_ascii=False)[:500]}")
            path = core.download_to_output(urls[0], ".mp3", prefix=f"updream_{kind}", timeout=600)
            return path, credit_text

        path, credit_text = await asyncio.to_thread(_run)
        return IO.NodeOutput(path, credit_text, ui=ui.PreviewText(credit_text + f"\n📁 {path}"))


NODES = [UpdreamCredits, UpdreamImage, UpdreamVideo, UpdreamText, UpdreamAudio]
