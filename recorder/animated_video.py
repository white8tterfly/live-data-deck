"""动态战报 MP4 离线渲染。

系统 Edge / Chrome 通过 DevTools 协议打开单文件战报，Python 逐帧调用
LDDReport.renderFrame() 并取回 PNG，直接写入 ffmpeg 管道。这里不使用实时
录屏，因此导出速度不受动画播放时长影响，也不会因为后台窗口卡顿丢帧。
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Callable

from .startup import no_window_kwargs

BROWSER_WAIT_SEC = 25
READY_WAIT_SEC = 60
FRAME_TIMEOUT_SEC = 45
FFMPEG_WAIT_SEC = 240

# 同时只跑一个浏览器 + x264 任务，避免多房间同时下播把 CPU / 内存占满。
RENDER_SLOT = threading.BoundedSemaphore(1)


class VideoRenderError(RuntimeError):
    """出片链路中的可读错误；调用方直接展示给用户或写入日志。"""


def find_browser() -> dict | None:
    """查找可用于无头取帧的 Edge / Chrome；不自动下载或修改系统设置。"""
    candidates = [
        shutil.which("msedge"),
        shutil.which("chrome"),
        shutil.which("chrome.exe"),
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Google/Chrome/Application/chrome.exe",
    ]
    for item in candidates:
        if not item:
            continue
        path = Path(item)
        if path.is_file():
            name = "Microsoft Edge" if "edge" in path.name.lower() else "Google Chrome"
            return {"path": str(path), "name": name}
    return None


@lru_cache(maxsize=4)
def _has_libx264(ffmpeg_path: str) -> bool:
    """部分精简版 ffmpeg 没有 libx264，提前在设置页标明，而不是出片到一半才失败。"""
    try:
        proc = subprocess.run([ffmpeg_path, "-hide_banner", "-encoders"],
                               capture_output=True, timeout=10,
                               text=True, errors="replace", **no_window_kwargs())
        return "libx264" in (proc.stdout + proc.stderr)
    except (OSError, subprocess.SubprocessError):
        return False


def video_status() -> dict:
    """返回 ffmpeg / libx264 / 浏览器依赖状态，供设置页与 API 使用。"""
    from . import media

    if hasattr(media.find_ffmpeg, "cache_clear"):
        media.find_ffmpeg.cache_clear()
    ff = media.find_ffmpeg()
    if ff:
        ff = {**ff, "libx264": _has_libx264(ff["path"])}
    browser = find_browser()
    return {
        "ffmpeg": {"available": bool(ff), **(ff or {})},
        "browser": {"available": bool(browser), **(browser or {})},
        "ready": bool(ff and ff.get("libx264") and browser),
    }


def _free_port() -> int:
    """备用端口获取路径；正常使用 port=0，由浏览器自己写 DevToolsActivePort。"""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stop_process(proc: subprocess.Popen | None) -> None:
    """结束浏览器进程树；Chrome 主进程退出后可能仍留有渲染子进程。"""
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True, timeout=10, **no_window_kwargs())
            return
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


class _CDP:
    """只实现本功能需要的同步 DevTools 请求 / 事件跳过。"""

    def __init__(self, ws_url: str):
        from websockets.sync.client import connect

        self.ws = connect(ws_url, open_timeout=20, close_timeout=3,
                          max_size=None)
        self.next_id = 0

    def call(self, method: str, params: dict | None = None,
             timeout: float = FRAME_TIMEOUT_SEC) -> dict:
        self.next_id += 1
        msg_id = self.next_id
        self.ws.send(json.dumps({"id": msg_id, "method": method,
                                 "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise VideoRenderError(f"浏览器调试请求超时：{method}")
            try:
                raw = self.ws.recv(timeout=remaining)
            except TimeoutError as exc:
                raise VideoRenderError(f"浏览器调试请求超时：{method}") from exc
            data = json.loads(raw)
            if data.get("id") != msg_id:
                continue
            if "error" in data:
                raise VideoRenderError(
                    f"浏览器调试失败：{data['error'].get('message', method)}")
            return data.get("result", {})

    def evaluate(self, expression: str, *, timeout: float = FRAME_TIMEOUT_SEC):
        result = self.call("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": False,
        }, timeout=timeout)
        details = result.get("exceptionDetails")
        if details:
            text = (details.get("exception", {}) or {}).get("description") \
                or details.get("text") or "页面脚本异常"
            raise VideoRenderError(text[:500])
        return (result.get("result") or {}).get("value")

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def _wait_devtools(profile: Path, proc: subprocess.Popen) -> int:
    """等待 Chrome 写出调试端口；启动失败时优先报告进程退出。"""
    port_file = profile / "DevToolsActivePort"
    deadline = time.monotonic() + BROWSER_WAIT_SEC
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise VideoRenderError(
                f"浏览器启动失败，退出码 {proc.returncode}")
        try:
            first = port_file.read_text(encoding="utf-8").splitlines()[0]
            port = int(first.strip())
            if 0 < port < 65536:
                return port
        except (OSError, ValueError, IndexError):
            pass
        time.sleep(0.15)
    raise VideoRenderError("等待浏览器调试端口超时")


def _page_websocket(port: int) -> str:
    """取得 about:blank 页面的 WebSocket 地址。"""
    deadline = time.monotonic() + 10
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/json/list", timeout=3) as resp:
                targets = json.load(resp)
            pages = [t for t in targets if t.get("type") == "page"
                     and t.get("webSocketDebuggerUrl")]
            if pages:
                return pages[0]["webSocketDebuggerUrl"]
        except (OSError, ValueError) as exc:
            last_error = exc
        time.sleep(0.15)
    raise VideoRenderError(f"无法连接浏览器调试页面：{last_error or '无可用页面'}")


def _open_player(cdp: _CDP, html_path: Path) -> dict:
    """导航到单文件播放器并等待字体、封面和首帧就绪。"""
    cdp.call("Page.enable")
    cdp.call("Runtime.enable")
    url = html_path.resolve().as_uri() + "?record=1&motion=full"
    cdp.call("Page.navigate", {"url": url}, timeout=30)
    deadline = time.monotonic() + READY_WAIT_SEC
    last_error = ""
    while time.monotonic() < deadline:
        try:
            ready = cdp.evaluate(
                "!!(window.LDDReport && LDDReport.ready === true)",
                timeout=10)
            if ready:
                meta = cdp.evaluate("""(() => ({
                  frames: LDDReport.frames, fps: LDDReport.fps,
                  width: LDDReport.width, height: LDDReport.height,
                  duration: LDDReport.duration
                }))()""")
                if not meta or int(meta["frames"]) <= 0:
                    raise VideoRenderError("播放器没有可导出的帧")
                return meta
            last_error = str(cdp.evaluate(
                "document.getElementById('loading')?.textContent || ''",
                timeout=5) or "")
        except VideoRenderError as exc:
            last_error = str(exc)
        time.sleep(0.2)
    raise VideoRenderError(f"战报播放器加载超时：{last_error[:200]}")


def _stderr_tail(stderr_file, limit: int = 800) -> str:
    """ffmpeg 的诊断写在临时文件里；失败时只带尾部，避免错误消息过长。"""
    if stderr_file is None:
        return ""
    try:
        stderr_file.seek(0)
        return stderr_file.read().decode(
            "utf-8", errors="replace")[-limit:].strip()
    except (OSError, ValueError):
        return ""


def _ffmpeg_command(ffmpeg_path: str, fps: int, output: Path) -> list[str]:
    return [
        ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "image2pipe", "-vcodec", "png", "-r", str(fps),
        "-i", "-", "-an", "-c:v", "libx264", "-preset", "medium",
        "-crf", "20", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(output),
    ]


def render_mp4(html_path: Path, output_path: Path, *,
               ffmpeg_path: str | None = None,
               browser_path: str | None = None,
               progress: Callable[[int, int], None] | None = None,
               ) -> dict:
    """把已生成的单文件 HTML 渲染成 H.264 MP4。

    参数：html_path 为完整数据与主题的播放器；output_path 是最终成片路径，
    已存在时拒绝覆盖；progress(已完成帧, 总帧数) 由调用方用于任务状态。
    返回 {path, frames, fps, width, height, duration, bytes}。
    """
    from . import media

    ff = media.find_ffmpeg()
    ffmpeg_path = ffmpeg_path or (ff or {}).get("path")
    if not ffmpeg_path:
        raise VideoRenderError(
            "未检测到 ffmpeg：请安装 ffmpeg（含 libx264）并加入 PATH 后重试")
    browser_path = browser_path or (find_browser() or {}).get("path")
    if not browser_path:
        raise VideoRenderError(
            "未检测到 Edge / Chrome：请安装系统浏览器后重试")
    html_path = Path(html_path)
    output_path = Path(output_path)
    if not html_path.is_file():
        raise VideoRenderError(f"动态战报 HTML 不存在：{html_path}")
    if output_path.exists():
        raise VideoRenderError(f"MP4 已存在，拒绝覆盖：{output_path.name}")
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise VideoRenderError(
            f"无法创建 MP4 输出目录 {output_path.parent}：{exc}") from exc
    part_path = output_path.with_name(
        f".{output_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part.mp4")

    profile = Path(tempfile.mkdtemp(prefix="ldd-arp-chrome-"))
    browser_proc: subprocess.Popen | None = None
    ffmpeg_proc: subprocess.Popen | None = None
    cdp: _CDP | None = None
    stderr_file = None
    # 等待其他房间的出片任务；等待期间不启动浏览器、不占用编码器。
    acquired = RENDER_SLOT.acquire()
    try:
        browser_proc = subprocess.Popen([
            browser_path,
            "--headless=new",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--no-first-run",
            "--no-default-browser-check",
            "--hide-scrollbars",
            "--mute-audio",
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile}",
            "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **no_window_kwargs())
        port = _wait_devtools(profile, browser_proc)
        cdp = _CDP(_page_websocket(port))
        meta = _open_player(cdp, html_path)
        frames = int(meta["frames"])
        fps = int(meta["fps"])
        width = int(meta["width"])
        height = int(meta["height"])
        if width % 2 or height % 2:
            raise VideoRenderError(
                f"画布尺寸 {width}×{height} 不是偶数，无法编码 yuv420p")

        stderr_file = tempfile.TemporaryFile()
        ffmpeg_proc = subprocess.Popen(
            _ffmpeg_command(ffmpeg_path, fps, part_path),
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=stderr_file, **no_window_kwargs())
        assert ffmpeg_proc.stdin is not None

        for frame in range(frames):
            if ffmpeg_proc.poll() is not None:
                raise VideoRenderError(
                    f"ffmpeg 在第 {frame + 1}/{frames} 帧提前退出，"
                    f"退出码 {ffmpeg_proc.returncode}：{_stderr_tail(stderr_file, 400)}")
            data_url = cdp.evaluate(
                f"LDDReport.renderFrame({frame});LDDReport.toDataURL()",
                timeout=FRAME_TIMEOUT_SEC)
            if not isinstance(data_url, str) or "," not in data_url:
                raise VideoRenderError(f"第 {frame + 1} 帧没有返回 PNG")
            try:
                png = base64.b64decode(data_url.split(",", 1)[1],
                                       validate=True)
            except ValueError as exc:
                raise VideoRenderError(f"第 {frame + 1} 帧 PNG 数据损坏") from exc
            try:
                ffmpeg_proc.stdin.write(png)
            except (BrokenPipeError, OSError) as exc:
                try:
                    ffmpeg_proc.wait(timeout=3)
                except subprocess.SubprocessError:
                    pass
                detail = _stderr_tail(stderr_file, 500)
                raise VideoRenderError(
                    f"ffmpeg 无法写入第 {frame + 1} 帧：{detail or exc}") from exc
            if progress:
                progress(frame + 1, frames)

        ffmpeg_proc.stdin.close()
        ffmpeg_proc.stdin = None
        try:
            code = ffmpeg_proc.wait(timeout=FFMPEG_WAIT_SEC)
        except subprocess.TimeoutExpired as exc:
            raise VideoRenderError("ffmpeg 编码超时") from exc
        if code != 0:
            tail = _stderr_tail(stderr_file)
            raise VideoRenderError(f"ffmpeg 编码失败（{code}）：{tail}")
        if not part_path.is_file() or part_path.stat().st_size <= 0:
            raise VideoRenderError("ffmpeg 没有生成有效的 MP4 文件")
        os.replace(part_path, output_path)
        return {
            "path": str(output_path.resolve()),
            "frames": frames,
            "fps": fps,
            "width": width,
            "height": height,
            "duration": float(meta.get("duration") or frames / fps),
            "bytes": output_path.stat().st_size,
        }
    finally:
        if ffmpeg_proc is not None and ffmpeg_proc.poll() is None:
            try:
                if ffmpeg_proc.stdin:
                    ffmpeg_proc.stdin.close()
            except OSError:
                pass
            try:
                ffmpeg_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                ffmpeg_proc.kill()
        if stderr_file is not None:
            stderr_file.close()
        if cdp is not None:
            cdp.close()
        _stop_process(browser_proc)
        try:
            shutil.rmtree(profile, ignore_errors=True)
        except OSError:
            pass
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass
        if acquired:
            RENDER_SLOT.release()


def main(argv: list[str] | None = None) -> int:
    """命令行补生成入口：python -m recorder.animated_video 录制.jsonl --output out.mp4。"""
    import argparse

    parser = argparse.ArgumentParser(description="把单场录制 JSONL 渲染成动态战报 MP4")
    parser.add_argument("jsonl", type=Path, help="弹幕录制 .jsonl 文件")
    parser.add_argument("--output", type=Path, required=True, help="输出 MP4 路径")
    parser.add_argument("--keep-html", action="store_true",
                        help="同时保留同目录同名 .html，便于排查画面")
    args = parser.parse_args(argv)

    from . import animated_report, report
    from .theme import ANIMATED_THEME_FILE, ThemeStore

    try:
        summary = report.summarize_file(args.jsonl)
        report.enrich_online(summary)
        theme = ThemeStore(ANIMATED_THEME_FILE, animated=True).theme
        html_bytes = animated_report.render_html(summary, theme)
        if args.keep_html:
            html_path = args.output.with_suffix(".html")
            html_path.parent.mkdir(parents=True, exist_ok=True)
            html_path.write_bytes(html_bytes)
        else:
            temp = tempfile.NamedTemporaryFile(
                prefix="ldd-arp-input-", suffix=".html", delete=False)
            html_path = Path(temp.name)
            temp.write(html_bytes)
            temp.close()
        try:
            result = render_mp4(html_path, args.output)
        finally:
            if not args.keep_html:
                try:
                    html_path.unlink()
                except OSError:
                    pass
    except (OSError, ValueError, VideoRenderError) as exc:
        print(f"生成失败：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
