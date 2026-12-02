# -*- coding: utf-8 -*-
"""
ComfyUI-Updream 核心逻辑
通过 Updream CLI (https://www.bilibili.com/aka/cli/) 调用 Updream 创作平台，
供 V3 节点与内置 API 节点接管层共用。
"""
import io
import json
import os
import re
import subprocess
import threading
import time
import urllib.request

import numpy as np
import torch
from PIL import Image

import folder_paths

from . import credit_estimator
from .cli_download import cli_path, ensure_cli, ensure_cli_async

try:
    import comfy.model_management as mm
except Exception:
    mm = None

try:
    from comfy.utils import ProgressBar
except Exception:
    ProgressBar = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
MODELS_CACHE_PATH = os.path.join(BASE_DIR, "models_cache.json")

# ---------------------------------------------------------------------------
# 内置模型列表（启动时会尝试用 CLI 动态刷新，失败则使用此列表 / 缓存文件）
# ---------------------------------------------------------------------------
FALLBACK_MODELS = {
    "image": [
        ("qwen-image-3.0-pro", "Qwen Image 3.0 Pro"),
        ("qwen-image-3.0", "Qwen Image 3.0"),
        ("flux2.0pro", "Flux 2.0 Pro"),
        ("grok-image1.0", "Grok Image 1.0"),
        ("seedream-5.5", "Seedream 5.5"),
        ("seedream-5.0-pro", "SeeDream 5.0 Pro"),
        ("seedream-5.0-flash", "Seedream 5.0 Flash"),
        ("minimax-h3-image", "MiniMax H3 Image"),
        ("minimax-h3-image-highspeed", "MiniMax H3 Image Highspeed"),
        ("gpt-image-2-6-sunburst", "画境 2.6 (专业版)"),
        ("gpt-image-2-6-flare", "画境 2.6 (极速版)"),
        ("gpt-image-2-5-sunburst", "画境 2.5 (专业版)"),
        ("gpt-image-2-5-flare", "画境 2.5 (极速版)"),
        ("gpt-image-2", "画境 2"),
        ("b-pro", "绘梦 (专业版)"),
        ("b-2.1", "绘梦 2.1"),
        ("b-2", "绘梦 2"),
        ("cheap-b-2", "绘梦 2(限时低价)"),
        ("b-2-lite", "绘梦 2 (极速版)"),
        ("midjourney", "midjourney"),
        ("qwen", "千问"),
        ("wanx2.1-imageedit", "万相2.1图像编辑"),
    ],
    "video": [
        ("kling-v4", "Kling 4.0"),
        ("kling-v4-flash", "Kling 4.0 Flash"),
        ("vidu-q4", "VIDU Q4 Preview"),
        ("paiwo-v6max", "PixVerse V6 Max"),
        ("sed2", "Seedance 2.0"),
        ("sed2-5", "Seedance 2.5"),
        ("sed2-5-flash", "Seedance 2.5 Flash"),
        ("wan-3.0", "Wan 3.0"),
        ("wan-3.0-enhanced", "Wan 3.0 增强版"),
        ("hailuo-h3", "Hailuo H3"),
        ("minimax-h3-max", "MiniMax H3 Max"),
        ("sed2-fast", "Seedance2.0-fast"),
        ("sed2-mini", "Seedance 2.0 mini"),
        ("happyhorse-1.1", "Happyhorse 1.1"),
        ("kling-v3-omni", "Kling v3.0 Omni"),
        ("kling-v3.0-std", "Kling v3.0 Standard"),
        ("kling-o1", "Kling-o1"),
        ("kling-v2-5-turbo", "Kling 2.5 Turbo"),
        ("hailuo-2.3", "Hailuo 2.3"),
        ("happyhorse", "Happyhorse"),
        ("gemini-omni-1.1-flash", "Omni 1.1 Flash"),
        ("gemini-omni-flash", "Omni Flash"),
        ("vidu-q2-pro", "VIDU Q2 Pro"),
        ("meggy2", "meggy2"),
        ("kling-v3.0-turbo", "Kling 3.0 Turbo"),
    ],
    "text": [
        ("gemini-3.1-pro", "Gemini 3.1 Pro"),
        ("gemini-3.0-pro", "Gemini 3.0 Pro"),
        ("deepseek-v4.1-flash", "DeepSeek V4.1 Flash"),
        ("deepseek-v3.2", "DeepSeek V3.2"),
        ("huawei-responses/glm-5.2", "GLM 5.2"),
        ("qwen3-max", "Qwen3 Max"),
        ("kimi-k2.5", "Kimi K2.5"),
        ("MiniMax-M2.5", "MiniMax M2.5"),
    ],
    "audio": [
        ("speech-2.8-hd", "Speech 2.8 HD"),
        ("speech-2.8-turbo", "Speech 2.8 Turbo"),
        ("seed-audio-1.0", "Seed Audio 1.0"),
        ("sd-audio-1.5", "Seed Audio 1.5"),
        ("music-2.6", "Music 2.6"),
        ("music-2.6-free", "Music 2.6 Free"),
        ("music-cover", "Music Cover"),
        ("music-cover-free", "Music Cover Free"),
    ],
}

# 音乐模型的 generate 子命令是 music 而不是 audio
MUSIC_MODEL_VALUES = {"music-2.6", "music-2.6-free", "music-cover", "music-cover-free"}

MODELS = {k: list(v) for k, v in FALLBACK_MODELS.items()}

# 本次 ComfyUI 会话累计消耗积分
SESSION_SPENT = {"credits": 0}


def _log(text):
    """Windows GBK 控制台无法打印 emoji，做降级处理。"""
    try:
        print(text)
    except UnicodeEncodeError:
        import sys
        enc = sys.stdout.encoding or "utf-8"
        print(str(text).encode(enc, errors="replace").decode(enc, errors="replace"))


# ---------------------------------------------------------------------------
# 配置 / CLI
# ---------------------------------------------------------------------------
def _load_config():
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
    return cfg


def _save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def get_config():
    return _load_config()


def get_api_key():
    key = os.environ.get("UPDREAM_API_KEY", "").strip()
    if key:
        return key
    return str(_load_config().get("api_key", "")).strip()


def _env():
    env = dict(os.environ)
    key = get_api_key()
    if key:
        env["UPDREAM_API_KEY"] = key
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _parse_json_output(stdout):
    stdout = stdout.strip()
    try:
        return json.loads(stdout)
    except Exception:
        pass
    idx = stdout.find("{")
    if idx >= 0:
        return json.loads(stdout[idx:])
    raise RuntimeError(f"Updream CLI 输出无法解析为 JSON: {stdout[:500]}")


class UpdreamError(RuntimeError):
    def __init__(self, code, message, data=None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data or {}


def _check_resp(resp):
    if not resp.get("ok", False):
        err = resp.get("error", {}) or {}
        code = err.get("code", "UNKNOWN")
        msg = err.get("message", "未知错误")
        hint = {
            "INSUFFICIENT_CREDIT": "积分不足，请到 updream.cn 充值",
            "AUTH_INVALID": "API 密钥无效，请检查 config.json 中的 api_key",
            "PERMISSION_DENIED": "无权限：模型未开放或该操作不支持 API 密钥",
        }.get(code)
        if hint:
            msg = f"{msg}（{hint}）"
        raise UpdreamError(code, msg, err.get("data"))
    return resp


def run_cli(args, timeout=120):
    """同步执行 CLI，返回解析后的 JSON。"""
    proc = subprocess.run(
        [ensure_cli(_log)] + args,
        capture_output=True,
        timeout=timeout,
        env=_env(),
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    try:
        resp = _parse_json_output(stdout)
    except Exception:
        raise RuntimeError(
            f"Updream CLI 执行失败 (exit={proc.returncode})\nstdout: {stdout[:500]}\nstderr: {stderr[:500]}"
        )
    return _check_resp(resp)


def run_cli_streaming(args, timeout=3600, progress_bar=None):
    """执行 CLI 并实时解析 stderr 中的进度行（[task] poll: ... progress=NN）。"""
    proc = subprocess.Popen(
        [ensure_cli(_log)] + args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_env(),
    )
    stderr_lines = []
    progress_re = re.compile(r"progress=(\d+)")

    def _read_stderr():
        for raw in proc.stderr:
            line = raw.decode("utf-8", errors="replace").rstrip()
            stderr_lines.append(line)
            if progress_bar is not None:
                m = progress_re.search(line)
                if m:
                    try:
                        progress_bar.update_absolute(min(int(m.group(1)), 100), 100)
                    except Exception:
                        pass
            if line:
                _log(f"[Updream] {line}")

    t = threading.Thread(target=_read_stderr, daemon=True)
    t.start()

    start = time.time()
    stdout_chunks = []
    try:
        while True:
            chunk = proc.stdout.readline()
            if chunk:
                stdout_chunks.append(chunk)
            if proc.poll() is not None:
                rest = proc.stdout.read()
                if rest:
                    stdout_chunks.append(rest)
                break
            if mm is not None:
                try:
                    if mm.processing_interrupted():
                        proc.kill()
                        raise RuntimeError("用户取消了生成")
                except AttributeError:
                    pass
            if time.time() - start > timeout:
                proc.kill()
                raise RuntimeError(f"Updream CLI 执行超时（{timeout} 秒）")
            if not chunk:
                time.sleep(0.1)
    finally:
        t.join(timeout=5)

    stdout = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    try:
        resp = _parse_json_output(stdout)
    except Exception:
        raise RuntimeError(
            f"Updream CLI 执行失败 (exit={proc.returncode})\nstdout: {stdout[:500]}\nstderr: {chr(10).join(stderr_lines)[-500:]}"
        )
    return _check_resp(resp)


# ---------------------------------------------------------------------------
# 积分
# ---------------------------------------------------------------------------
def get_credits():
    """返回 credits dict，失败返回 None。"""
    try:
        resp = run_cli(["auth", "status"], timeout=60)
        return resp.get("data", {}).get("credits")
    except Exception as e:
        _log(f"[Updream] 查询积分失败: {e}")
        return None


def format_credits_text(cost, credits_after, frozen=None, estimated=None, confidence=None):
    lines = []
    if cost is not None:
        line = f"💰 本次消耗 Updream 积分: {cost}"
        if estimated is not None:
            tilde = "~" if confidence == "estimated" else ""
            line += f"（预估 {tilde}{estimated}）"
        lines.append(line)
    elif frozen:
        lines.append(f"💰 本次消耗 Updream 积分(预估): {frozen}")
    if credits_after:
        lines.append(
            f"💎 剩余积分: {credits_after.get('balance_credits', '?')}"
            f"（今日已用: {credits_after.get('today_credits', '?')}，"
            f"会员: {credits_after.get('membership', '?')}）"
        )
    if SESSION_SPENT["credits"]:
        lines.append(f"📊 本次 ComfyUI 会话累计消耗: {SESSION_SPENT['credits']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 项目
# ---------------------------------------------------------------------------
_project_checked = {"ok": False}


def ensure_project():
    cfg = _load_config()
    pid = str(cfg.get("project_id", "")).strip()
    if _project_checked["ok"] and pid:
        return pid
    if pid:
        try:
            run_cli(["project", "get", pid], timeout=60)
            _project_checked["ok"] = True
            return pid
        except Exception:
            pass
    resp = run_cli(["project", "create", "--name", "ComfyUI 生成"], timeout=60)
    pid = str(resp["data"]["project_id"])
    cfg["project_id"] = pid
    cfg["project_name"] = resp["data"].get("name", "ComfyUI 生成")
    _save_config(cfg)
    _project_checked["ok"] = True
    _log(f"[Updream] 已自动创建项目: {cfg['project_name']} ({pid})")
    return pid


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------
def _estimate_for(calib):
    """根据校准信息预估消耗，返回 (estimated, rate, confidence)；无信息返回 (None,None,'unknown')。"""
    if not calib:
        return None, None, "unknown"
    if calib.get("kind") == "video":
        return credit_estimator.estimate_video(
            calib["model"],
            (calib.get("resolution") or "default").lower(),
            calib.get("duration") or 5,
            calib.get("audio_state", "any"),
        )
    if calib.get("kind") == "image":
        return credit_estimator.estimate_image(
            calib["model"],
            (calib.get("resolution") or "").lower(),
            calib.get("num_images") or 1,
        )
    return None, None, "unknown"


def _record_calibration(calib, cost):
    if not calib or cost is None or cost <= 0:
        return
    try:
        if calib.get("kind") == "video" and calib.get("duration"):
            credit_estimator.record_video_sample(
                calib["model"],
                (calib.get("resolution") or "default").lower(),
                calib.get("audio_state", "any"),
                calib["duration"],
                cost,
            )
        elif calib.get("kind") == "image":
            credit_estimator.record_image_sample(
                calib["model"],
                (calib.get("resolution") or "").lower(),
                calib.get("num_images") or 1,
                cost,
            )
    except Exception as e:
        _log(f"[Updream] 校准记录写入失败（不影响生成）: {e}")


def run_generation(kind, model, prompt, params, timeout=3600, calib=None):
    """执行生成，返回 (data, 积分信息文本)。

    calib: 可选，{"kind": "video"/"image", "model": key, "resolution": ...,
           "duration": ..., "audio_state": ..., "num_images": ...}
           用于运行前预估/护栏与运行后实测自动校准。
    """
    pid = ensure_project()
    credits_before = get_credits()

    estimated, _, conf = _estimate_for(calib)
    if estimated is not None:
        balance = None
        if credits_before:
            try:
                balance = int(credits_before["balance_credits"])
            except Exception:
                balance = None
        tilde = "~" if conf == "estimated" else ""
        _log(f"[Updream] 预计消耗: {tilde}{estimated} 积分（{conf}）"
             + (f" | 余额: {balance}" if balance is not None else ""))
        guard = int(_load_config().get("max_credits_guard", 0) or 0)
        if guard > 0 and estimated > guard:
            raise RuntimeError(
                f"已阻断：预计消耗 {tilde}{estimated} 积分，超过 config.json 中 "
                f"max_credits_guard={guard} 的上限。如确认要生成请调高该值。"
            )
        if balance is not None and balance < estimated and conf in ("calibrated", "verified"):
            raise RuntimeError(
                f"积分不足：预计消耗 {estimated} 积分，当前余额 {balance}。请到 updream.cn 充值。"
            )

    args = [
        "generate", kind,
        "--new-node",
        "--project", pid,
        "--model", model,
        "--prompt", prompt,
        "--wait",
    ]
    for k, v in params.items():
        args += ["--param", f"{k}={v}"]

    pbar = ProgressBar(100) if ProgressBar is not None else None
    try:
        resp = run_cli_streaming(args, timeout=timeout, progress_bar=pbar)
    except UpdreamError as e:
        # 等待超时但任务仍在跑：用 task wait 继续等
        if e.code == "TASK_TIMEOUT":
            task_id = (e.data or {}).get("task_id") or ""
            if task_id:
                _log(f"[Updream] 等待超时，继续等待任务 {task_id} ...")
                resp = run_cli_streaming(
                    ["task", "wait", task_id], timeout=timeout, progress_bar=pbar
                )
            else:
                raise
        else:
            raise

    if pbar is not None:
        try:
            pbar.update_absolute(100, 100)
        except Exception:
            pass

    data = resp.get("data", {})
    task = data.get("task", {}) or {}
    status = task.get("status") or data.get("status")
    if status != "completed":
        err = task.get("error") or f"任务状态异常: {status}"
        raise RuntimeError(f"Updream 生成失败: {err}")

    credits_after = get_credits()
    cost = None
    if credits_before and credits_after:
        try:
            cost = int(credits_before["balance_credits"]) - int(credits_after["balance_credits"])
        except Exception:
            cost = None
    if cost is not None and cost > 0:
        SESSION_SPENT["credits"] += cost
    _record_calibration(calib, cost)
    text = format_credits_text(cost, credits_after, frozen=data.get("frozen_credits"),
                               estimated=estimated, confidence=conf)
    _log(f"[Updream] {text.replace(chr(10), ' | ')}")
    return data, text


def extract_result_urls(data):
    task = data.get("task", {}) or {}
    urls = list(task.get("result_urls") or [])
    if not urls:
        result = task.get("result") or {}
        for v in result.values():
            if isinstance(v, list):
                urls += [u for u in v if isinstance(u, str) and u.startswith("http")]
            elif isinstance(v, str) and v.startswith("http"):
                urls.append(v)
    return urls


def download_file(url, timeout=300):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def download_to_output(url, default_ext=".mp4", prefix="updream", timeout=900):
    ext = os.path.splitext(url.split("?")[0])[1] or default_ext
    out_dir = os.path.join(folder_paths.get_output_directory(), "updream")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{prefix}_{time.strftime('%Y%m%d_%H%M%S')}{ext}")
    with open(path, "wb") as f:
        f.write(download_file(url, timeout=timeout))
    _log(f"[Updream] 文件已保存: {path}")
    return path


# ---------------------------------------------------------------------------
# 素材上传
# ---------------------------------------------------------------------------
def tensor_to_pil(image):
    """ComfyUI IMAGE [B,H,W,C] -> list[PIL.Image]"""
    imgs = []
    arr = (image.cpu().numpy() * 255).clip(0, 255).astype(np.uint8)
    for i in range(arr.shape[0]):
        imgs.append(Image.fromarray(arr[i]))
    return imgs


def _upload_file(path):
    pid = ensure_project()
    resp = run_cli(["asset", "upload", path, "--project", pid], timeout=600)
    url = resp.get("data", {}).get("asset", {}).get("url")
    if not url:
        raise RuntimeError(f"上传素材失败: {json.dumps(resp, ensure_ascii=False)[:300]}")
    _log(f"[Updream] 素材已上传: {url}")
    return url


def upload_image_tensor(image, max_count=9):
    """上传 IMAGE 张量（batch）为参考图，返回 URL 列表。"""
    pil_images = tensor_to_pil(image)[:max_count]
    urls = []
    tmp_dir = os.path.join(BASE_DIR, "tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    for i, pil in enumerate(pil_images):
        path = os.path.join(tmp_dir, f"ref_{int(time.time()*1000)}_{i}.png")
        pil.save(path)
        try:
            urls.append(_upload_file(path))
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
    return urls


def upload_image_tensor_list(tensors, max_count=9):
    """上传多个 IMAGE 张量（每个可以是 batch），返回 URL 列表。"""
    urls = []
    for t in tensors:
        urls += upload_image_tensor(t, max_count=max_count - len(urls))
        if len(urls) >= max_count:
            break
    return urls


def upload_video_input(video):
    """把 ComfyUI VIDEO 对象保存为临时文件并上传，返回 URL。"""
    tmp_dir = os.path.join(BASE_DIR, "tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    path = os.path.join(tmp_dir, f"refv_{int(time.time()*1000)}.mp4")
    try:
        video.save_to(path)
        return _upload_file(path)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def parse_extra_params(text):
    params = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        params[k.strip()] = v.strip()
    return params


# ---------------------------------------------------------------------------
# 模型下拉框
# ---------------------------------------------------------------------------
def model_choices(kind):
    return [f"{label} | {value}" for value, label in MODELS[kind]]


def parse_model_choice(choice):
    if " | " in choice:
        return choice.rsplit(" | ", 1)[1].strip()
    return choice.strip()


def refresh_models_async():
    """后台线程：用 CLI 刷新模型列表并写入缓存。"""
    def _work():
        if not get_api_key() or not os.path.exists(cli_path()):
            return
        changed = False
        cache = {}
        for kind in ("image", "video", "text", "audio"):
            try:
                resp = run_cli(["model", "list", "--type", kind], timeout=30)
                models = [
                    (m.get("value"), m.get("label") or m.get("value"))
                    for m in resp.get("data", {}).get("models", [])
                    if m.get("value")
                ]
                if models:
                    MODELS[kind] = models
                    cache[kind] = models
                    changed = True
            except Exception as e:
                _log(f"[Updream] 刷新 {kind} 模型列表失败（使用缓存/内置列表）: {e}")
        if changed:
            try:
                with open(MODELS_CACHE_PATH, "w", encoding="utf-8") as f:
                    json.dump(cache, f, ensure_ascii=False, indent=2)
            except Exception:
                pass
            _log("[Updream] 模型列表已刷新")

    threading.Thread(target=_work, daemon=True).start()


def load_models_cache():
    if os.path.exists(MODELS_CACHE_PATH):
        try:
            with open(MODELS_CACHE_PATH, "r", encoding="utf-8") as f:
                cache = json.load(f)
            for kind, models in cache.items():
                if kind in MODELS and models:
                    MODELS[kind] = [(v, l) for v, l in models]
        except Exception:
            pass


load_models_cache()
ensure_cli_async(_log)
refresh_models_async()
