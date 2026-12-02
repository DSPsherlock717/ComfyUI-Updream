# -*- coding: utf-8 -*-
"""Updream CLI 自动下载（首次使用时按平台拉取官方二进制，SHA256 校验）。"""
import hashlib
import os
import platform
import stat
import threading
import urllib.request

CLI_VERSION = "0.2.0"
BASE_URL = f"https://boss.hdslb.com/updream/cli/{CLI_VERSION}"
BIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")

_download_lock = threading.Lock()
_download_error = None


def cli_path():
    name = "updream.exe" if os.name == "nt" else "updream"
    return os.path.join(BIN_DIR, name)


def _platform_asset():
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Windows":
        if machine not in ("amd64", "x86_64"):
            raise RuntimeError(f"Updream CLI 暂不支持 Windows/{machine}")
        return "updream-windows-amd64.exe"
    if system == "Darwin":
        return "updream-darwin-arm64" if machine == "arm64" else "updream-darwin-amd64"
    raise RuntimeError(f"Updream CLI 官方暂未提供 {system} 版本（仅 Windows / macOS），"
                       f"可自行编译后放入 {BIN_DIR}")


def _fetch(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _expected_sha256(asset):
    try:
        sums = _fetch(f"{BASE_URL}/SHA256SUMS", timeout=30).decode("utf-8", "replace")
    except Exception:
        return None
    for line in sums.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("*").endswith(asset):
            return parts[0].lower()
    return None


def ensure_cli(log=print):
    """CLI 存在则返回路径；缺失则下载（带 SHA256 校验）。失败抛异常。"""
    global _download_error
    path = cli_path()
    if os.path.exists(path):
        return path
    with _download_lock:
        if os.path.exists(path):
            return path
        if _download_error:
            raise RuntimeError(f"Updream CLI 下载此前已失败: {_download_error}")
        asset = _platform_asset()
        log(f"[Updream] 首次使用，正在下载 Updream CLI {CLI_VERSION} ({asset}) ...")
        try:
            data = _fetch(f"{BASE_URL}/{asset}", timeout=600)
            expected = _expected_sha256(asset)
            if expected:
                actual = hashlib.sha256(data).hexdigest()
                if actual != expected:
                    raise RuntimeError(f"CLI 校验失败: sha256 {actual} != {expected}")
            os.makedirs(BIN_DIR, exist_ok=True)
            tmp = path + ".download"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
            if os.name != "nt":
                os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            log(f"[Updream] CLI 下载完成: {path}")
            return path
        except Exception as e:
            _download_error = str(e)
            raise


def ensure_cli_async(log=print):
    """后台预下载，不阻塞启动。"""
    if os.path.exists(cli_path()):
        return
    t = threading.Thread(target=lambda: _safe_download(log), daemon=True)
    t.start()


def _safe_download(log):
    try:
        ensure_cli(log)
    except Exception as e:
        log(f"[Updream] CLI 预下载失败（首次生成时会重试）: {e}")
