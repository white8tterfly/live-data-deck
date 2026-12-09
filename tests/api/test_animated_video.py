"""动态战报 MP4：依赖检测、任务 API、自动调度、脚本与失败清理。"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from recorder import animated_video
from recorder import manager as manager_mod
from recorder.models import RoomRuntime


def test_video_status_reports_missing_dependencies(monkeypatch):
    monkeypatch.setattr("recorder.media.find_ffmpeg", lambda: None)
    monkeypatch.setattr(animated_video, "find_browser", lambda: None)
    status = animated_video.video_status()
    assert status["ready"] is False
    assert status["ffmpeg"]["available"] is False
    assert status["browser"]["available"] is False


def test_render_requires_ffmpeg_and_does_not_touch_output(tmp_path, monkeypatch):
    monkeypatch.setattr("recorder.media.find_ffmpeg", lambda: None)
    html = tmp_path / "report.html"
    html.write_text("<html></html>", encoding="utf-8")
    out = tmp_path / "report.mp4"
    with pytest.raises(animated_video.VideoRenderError, match="ffmpeg"):
        animated_video.render_mp4(html, out)
    assert not out.exists()
    assert not list(tmp_path.glob("*.part.mp4"))


def test_render_rejects_existing_output(tmp_path, monkeypatch):
    monkeypatch.setattr("recorder.media.find_ffmpeg",
                        lambda: {"path": "ffmpeg", "version": "test"})
    monkeypatch.setattr(animated_video, "find_browser",
                        lambda: {"path": "browser", "name": "Test"})
    html = tmp_path / "report.html"
    html.write_text("<html></html>", encoding="utf-8")
    out = tmp_path / "report.mp4"
    out.write_bytes(b"old")
    with pytest.raises(animated_video.VideoRenderError, match="拒绝覆盖"):
        animated_video.render_mp4(html, out)
    assert out.read_bytes() == b"old"


class _FakeCDP:
    """模拟播放器两帧与 PNG 返回，避免单元测试启动浏览器。"""

    frames = 2

    def __init__(self, ws_url):
        self.expressions = []

    def call(self, *args, **kwargs):
        return {}

    def evaluate(self, expression, **kwargs):
        self.expressions.append(expression)
        if "LDDReport.ready" in expression:
            return True
        if "LDDReport.frames" in expression:
            return {"frames": self.frames, "fps": 24, "width": 1080,
                    "height": 1920, "duration": self.frames / 24}
        if "toDataURL" in expression:
            # 1×1 透明 PNG，ffmpeg 在该测试中也是替身，不关心图像内容。
            return "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        return None

    def close(self):
        pass


class _FakeFfmpeg:
    def __init__(self, command, **kwargs):
        self.command = command
        self.stdin = type("Stdin", (), {
            "write": lambda self, data: len(data),
            "close": lambda self: None,
        })()
        self.returncode = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 0
        return 0


def test_render_pipes_frames_and_returns_metadata(tmp_path, monkeypatch):
    html = tmp_path / "report.html"
    html.write_text("<html></html>", encoding="utf-8")
    out = tmp_path / "report.mp4"

    def fake_popen(command, **kwargs):
        # 模拟 ffmpeg 成功落盘；真正的编码由本机浏览器冒烟测试验证。
        Path(command[-1]).write_bytes(b"mp4-content")
        return _FakeFfmpeg(command, **kwargs)

    monkeypatch.setattr("recorder.media.find_ffmpeg",
                        lambda: {"path": "ffmpeg", "version": "test"})
    monkeypatch.setattr(animated_video, "find_browser",
                        lambda: {"path": "browser", "name": "Test"})
    monkeypatch.setattr(animated_video, "_wait_devtools", lambda *a: 9222)
    monkeypatch.setattr(animated_video, "_page_websocket", lambda port: "ws://test")
    monkeypatch.setattr(animated_video, "_CDP", _FakeCDP)
    monkeypatch.setattr(animated_video.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(animated_video, "_stop_process", lambda proc: None)
    progress = []
    result = animated_video.render_mp4(
        html, out, progress=lambda done, total: progress.append((done, total)))
    assert out.read_bytes() == b"mp4-content"
    assert result["frames"] == 2
    assert result["width"] == 1080 and result["height"] == 1920
    assert progress == [(1, 2), (2, 2)]
    assert not list(tmp_path.glob(".*.part.mp4"))


def test_settings_persist_mp4_fields(client, manager, tmp_path):
    response = client.put("/api/settings", json={
        "auto_animated_mp4": True,
        "animated_mp4_hook_cmd": 'publish.exe --video "{mp4}"',
    })
    assert response.status_code == 200
    data = response.json()
    assert data["auto_animated_mp4"] is True
    assert data["animated_mp4_hook_cmd"] == 'publish.exe --video "{mp4}"'

    manager.settings_store = manager_mod.SettingsStore()
    manager.settings = manager.settings_store.settings
    assert manager.settings.auto_animated_mp4 is True
    assert manager.settings.animated_mp4_hook_cmd == 'publish.exe --video "{mp4}"'


def test_status_api(client):
    response = client.get("/api/animated-video/status")
    assert response.status_code == 200
    assert set(response.json()) == {"ffmpeg", "browser", "ready"}


def test_manual_job_dedup_and_query(client, sample_jsonl, monkeypatch):
    """同一场次运行中复用 job；完成后可按 id 和文件路径查询。"""
    started = asyncio.Event()
    release = asyncio.Event()

    def fake_render(html, out, progress=None):
        if progress:
            progress(1, 10)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-mp4")
        return {"path": str(out), "frames": 10, "fps": 24,
                "width": 1080, "height": 1920, "duration": 10,
                "bytes": out.stat().st_size}

    monkeypatch.setattr(animated_video, "render_mp4", fake_render)
    monkeypatch.setattr("recorder.report.summarize_file",
                        lambda src: {"room_id": 1, "anchor": "测试"})
    monkeypatch.setattr("recorder.report.enrich_online", lambda s, sess="": s)

    body = dict(sample_jsonl, path=str(sample_jsonl["path"]))
    first = client.post("/api/report/animated/mp4", json=body)
    assert first.status_code == 200
    job_id = first.json()["job_id"]
    second = client.post("/api/report/animated/mp4", json=body)
    assert second.status_code == 200

    deadline = time.time() + 5
    while time.time() < deadline:
        job = client.get(f"/api/report/animated/mp4/{job_id}").json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert job["status"] == "done", job
    assert job["result"]["frames"] == 10
    latest = client.get("/api/report/animated/mp4-job", params={
        "kind": body["kind"], "path": body["path"]}).json()
    assert latest["status"] == "done"
    assert latest["result"]["frames"] == 10
    assert client.get("/api/report/animated/mp4/not-exists").status_code == 404

    # 同一场次再次生成是新任务，输出另一个文件，不覆盖上一次结果。
    third = client.post("/api/report/animated/mp4", json=body).json()
    assert third["job_id"] != job_id
    deadline = time.time() + 5
    while time.time() < deadline:
        third_job = client.get(f"/api/report/animated/mp4/{third['job_id']}").json()
        if third_job["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert third_job["status"] == "done", third_job
    assert third_job["result"]["path"] != job["result"]["path"]
    assert Path(third_job["result"]["path"]).is_file()


def test_running_manual_job_is_reused(client, sample_jsonl, monkeypatch):
    release = threading.Event()
    entered = threading.Event()

    def slow_render(html, out, progress=None):
        entered.set()
        assert release.wait(timeout=5)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-mp4")
        return {"path": str(out), "frames": 2, "fps": 24,
                "width": 1080, "height": 1920, "duration": 2,
                "bytes": 8}

    monkeypatch.setattr(animated_video, "render_mp4", slow_render)
    monkeypatch.setattr("recorder.report.summarize_file",
                        lambda src: {"room_id": 1, "anchor": "测试"})
    monkeypatch.setattr("recorder.report.enrich_online", lambda s, sess="": s)
    body = dict(sample_jsonl, path=str(sample_jsonl["path"]))
    first = client.post("/api/report/animated/mp4", json=body).json()
    assert entered.wait(timeout=5)
    second = client.post("/api/report/animated/mp4", json=body).json()
    assert second["job_id"] == first["job_id"]
    assert second["reused"] is True
    release.set()
    deadline = time.time() + 5
    while time.time() < deadline:
        job = client.get(f"/api/report/animated/mp4/{first['job_id']}").json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert job["status"] == "done", job


def test_manual_job_reports_render_error(client, sample_jsonl, monkeypatch):
    monkeypatch.setattr("recorder.report.summarize_file",
                        lambda src: {"room_id": 1, "anchor": "测试"})
    monkeypatch.setattr("recorder.report.enrich_online", lambda s, sess="": s)

    def fail(html, out, progress=None):
        raise animated_video.VideoRenderError("ffmpeg 测试失败")

    monkeypatch.setattr(animated_video, "render_mp4", fail)
    body = dict(sample_jsonl, path=str(sample_jsonl["path"]))
    job_id = client.post("/api/report/animated/mp4", json=body).json()["job_id"]
    deadline = time.time() + 5
    while time.time() < deadline:
        job = client.get(f"/api/report/animated/mp4/{job_id}").json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert job["status"] == "error"
    assert "ffmpeg 测试失败" in job["error"]


def test_schedule_separates_html_and_mp4(manager):
    calls = []

    async def fake_html(rt, fname, **kwargs):
        calls.append(("html", kwargs))

    async def fake_mp4(rt, fname):
        calls.append(("mp4", {}))

    manager._generate_auto_animated_report = fake_html
    manager._generate_auto_animated_mp4 = fake_mp4
    rt = RoomRuntime(room_id=1, vup="主播")

    async def run(auto_html, auto_mp4):
        calls.clear()
        manager.settings.auto_report = False
        manager.settings.auto_animated_report = auto_html
        manager.settings.auto_animated_mp4 = auto_mp4
        manager._schedule_auto_report(rt, "live.jsonl")
        await asyncio.sleep(0)

    asyncio.run(run(True, True))
    assert calls == [("html", {"include_mp4": True})]
    asyncio.run(run(False, True))
    assert calls == [("mp4", {})]
    asyncio.run(run(False, False))
    assert calls == []


def test_auto_mp4_only_creates_and_cleans_temp_html(manager, tmp_path, monkeypatch):
    src_dir = manager.settings.records_dir / "主播"
    src_dir.mkdir(parents=True)
    src = src_dir / "live.jsonl"
    src.write_text("{}\n", encoding="utf-8")
    manager.settings.animated_report_dir = str(tmp_path / "animated")
    seen = {}

    def summarize(path):
        return {"room_id": 1, "title": "自动 MP4"}

    def render_html(summary, theme):
        return b"<html>temp</html>"

    def render_mp4(html, out, progress=None):
        seen["html_exists_during_render"] = html.exists()
        seen["html_suffix"] = html.suffix
        seen["html_path"] = html
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"video")
        return {"path": str(out), "frames": 1, "fps": 24,
                "width": 1080, "height": 1920, "duration": 8,
                "bytes": 5}

    monkeypatch.setattr("recorder.report.summarize_file", summarize)
    monkeypatch.setattr("recorder.report.enrich_online", lambda s, sess="": s)
    monkeypatch.setattr("recorder.animated_report.render_html", render_html)
    monkeypatch.setattr(animated_video, "render_mp4", render_mp4)
    monkeypatch.setattr(manager_mod, "AUTO_REPORT_SETTLE_SEC", 0)

    rt = RoomRuntime(room_id=1, vup="主播")
    asyncio.run(manager._generate_auto_animated_mp4(rt, "live.jsonl"))
    outputs = list((tmp_path / "animated").glob("*.mp4"))
    assert len(outputs) == 1
    assert outputs[0].read_bytes() == b"video"
    assert seen["html_exists_during_render"] is True
    assert seen["html_suffix"] == ".html"
    assert not seen["html_path"].exists()


def test_auto_html_and_mp4_share_html(manager, tmp_path, monkeypatch):
    src_dir = manager.settings.records_dir / "主播"
    src_dir.mkdir(parents=True)
    (src_dir / "live.jsonl").write_text("{}\n", encoding="utf-8")
    manager.settings.animated_report_dir = str(tmp_path / "animated")
    calls = []

    monkeypatch.setattr("recorder.report.summarize_file",
                        lambda path: calls.append("summarize") or {"title": "x"})
    monkeypatch.setattr("recorder.report.enrich_online", lambda s, sess="": s)
    monkeypatch.setattr("recorder.animated_report.render_html",
                        lambda summary, theme: b"<html>shared</html>")
    monkeypatch.setattr(manager_mod, "AUTO_REPORT_SETTLE_SEC", 0)

    async def fake_mp4(rt, html, out):
        calls.append(("mp4", html.read_bytes(), out.suffix))

    monkeypatch.setattr(manager, "_render_auto_mp4", fake_mp4)
    rt = RoomRuntime(room_id=1, vup="主播")
    asyncio.run(manager._generate_auto_animated_report(
        rt, "live.jsonl", include_mp4=True))
    assert calls[0] == "summarize"
    assert ("mp4", b"<html>shared</html>", ".mp4") in calls
    assert len(list((tmp_path / "animated").glob("*.html"))) == 1


def test_manual_job_html_has_no_secrets_and_rejects_traversal(
        client, sample_jsonl, monkeypatch):
    """临时渲染 HTML 只含战报数据，不带设置中的凭证；非法路径不能创建任务。"""
    manager = client.app.state.mgr
    manager.settings.sessdata = "SECRET_SESSDATA_VALUE"
    manager.settings.llm_api_key = "SECRET_LLM_KEY_VALUE"
    captured = {}

    def fake_render(html, out, progress=None):
        captured["html"] = html.read_bytes()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"video")
        return {"path": str(out), "frames": 1, "fps": 24,
                "width": 1080, "height": 1920, "duration": 8, "bytes": 5}

    monkeypatch.setattr(animated_video, "render_mp4", fake_render)
    body = dict(sample_jsonl, path=str(sample_jsonl["path"]))
    job_id = client.post("/api/report/animated/mp4", json=body).json()["job_id"]
    deadline = time.time() + 5
    while time.time() < deadline:
        job = client.get(f"/api/report/animated/mp4/{job_id}").json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert job["status"] == "done", job
    assert b"SECRET_SESSDATA_VALUE" not in captured["html"]
    assert b"SECRET_LLM_KEY_VALUE" not in captured["html"]

    bad = client.post("/api/report/animated/mp4",
                      json={"kind": "records", "path": "..\\..\\settings.json"})
    assert bad.status_code in (400, 403, 404)


def test_render_slot_serializes_concurrent_jobs():
    """两个房间同时下播时，第二个渲染在锁外等待，不并发启动浏览器。"""
    active = 0
    maximum = 0
    guard = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def worker():
        nonlocal active, maximum
        with animated_video.RENDER_SLOT:
            with guard:
                active += 1
                maximum = max(maximum, active)
            entered.set()
            assert release.wait(timeout=5)
            with guard:
                active -= 1

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    assert entered.wait(timeout=5)
    second.start()
    time.sleep(0.15)
    assert second.is_alive() and maximum == 1
    release.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert not first.is_alive() and not second.is_alive()
    assert maximum == 1


def test_output_directory_creation_failure_is_readable(tmp_path, monkeypatch):
    html = tmp_path / "report.html"
    html.write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr("recorder.media.find_ffmpeg",
                        lambda: {"path": "ffmpeg", "version": "test"})
    monkeypatch.setattr(animated_video, "find_browser",
                        lambda: {"path": "browser", "name": "Test"})

    def deny_mkdir(self, *args, **kwargs):
        raise PermissionError("injected access denied")

    monkeypatch.setattr(Path, "mkdir", deny_mkdir)
    out = tmp_path / "locked" / "report.mp4"
    with pytest.raises(animated_video.VideoRenderError, match="无法创建 MP4 输出目录"):
        animated_video.render_mp4(html, out)
    assert not out.exists()


class _TimeoutCDP(_FakeCDP):
    def evaluate(self, expression, **kwargs):
        if "toDataURL" in expression:
            raise animated_video.VideoRenderError("浏览器调试请求超时：Runtime.evaluate")
        return super().evaluate(expression, **kwargs)


def test_frame_timeout_cleans_browser_and_part(tmp_path, monkeypatch):
    html = tmp_path / "report.html"
    html.write_text("<html></html>", encoding="utf-8")
    out = tmp_path / "report.mp4"
    stopped = []

    class BrowserProc:
        returncode = None

        def poll(self):
            return None

    def fake_popen(command, **kwargs):
        if "image2pipe" in command:
            Path(command[-1]).write_bytes(b"partial")
            return _FakeFfmpeg(command, **kwargs)
        return BrowserProc()

    monkeypatch.setattr("recorder.media.find_ffmpeg",
                        lambda: {"path": "ffmpeg", "version": "test"})
    monkeypatch.setattr(animated_video, "find_browser",
                        lambda: {"path": "browser", "name": "Test"})
    monkeypatch.setattr(animated_video, "_wait_devtools", lambda *a: 9222)
    monkeypatch.setattr(animated_video, "_page_websocket", lambda port: "ws://test")
    monkeypatch.setattr(animated_video, "_CDP", _TimeoutCDP)
    monkeypatch.setattr(animated_video.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(animated_video, "_stop_process",
                        lambda proc: stopped.append(proc))
    with pytest.raises(animated_video.VideoRenderError, match="超时"):
        animated_video.render_mp4(html, out)
    assert stopped and isinstance(stopped[0], BrowserProc)
    assert not out.exists()
    assert not list(tmp_path.glob(".*.part.mp4"))


def test_cli_default_removes_temp_html_and_returns_failure_code(
        tmp_path, monkeypatch):
    from types import SimpleNamespace

    import recorder.theme as theme_mod

    src = tmp_path / "live.jsonl"
    src.write_text("{}\n", encoding="utf-8")
    out = tmp_path / "cli.mp4"
    seen = {}

    monkeypatch.setattr("recorder.report.summarize_file", lambda path: {"title": "cli"})
    monkeypatch.setattr("recorder.report.enrich_online", lambda summary: summary)
    def fake_store(path, **kwargs):
        seen["store_kwargs"] = kwargs
        return SimpleNamespace(theme=object())

    monkeypatch.setattr(theme_mod, "ThemeStore", fake_store)
    monkeypatch.setattr("recorder.animated_report.render_html",
                        lambda summary, theme: b"<html>cli</html>")

    def success(html, output, progress=None):
        seen["html"] = html
        output.write_bytes(b"mp4")
        return {"path": str(output), "frames": 1, "fps": 24,
                "width": 1080, "height": 1920, "duration": 8, "bytes": 3}

    monkeypatch.setattr(animated_video, "render_mp4", success)
    code = animated_video.main([str(src), "--output", str(out)])
    assert code == 0 and out.read_bytes() == b"mp4"
    assert seen["store_kwargs"] == {"animated": True}
    assert not seen["html"].exists()

    def fail(html, output, progress=None):
        raise animated_video.VideoRenderError("injected cli failure")

    monkeypatch.setattr(animated_video, "render_mp4", fail)
    failed_out = tmp_path / "failed.mp4"
    assert animated_video.main([str(src), "--output", str(failed_out)]) == 1
    assert not failed_out.exists()


def test_video_status_requires_libx264(monkeypatch):
    monkeypatch.setattr("recorder.media.find_ffmpeg",
                        lambda: {"path": "ffmpeg", "version": "test"})
    monkeypatch.setattr(animated_video, "find_browser",
                        lambda: {"path": "browser", "name": "Test"})
    monkeypatch.setattr(animated_video, "_has_libx264", lambda path: False)
    status = animated_video.video_status()
    assert status["ready"] is False
    assert status["ffmpeg"]["libx264"] is False


def test_mp4_hook_only_replaces_mp4(manager, tmp_path):
    artifact = tmp_path / "video.mp4"
    artifact.write_bytes(b"mp4")
    manager.settings.animated_mp4_hook_cmd = (
        'tool --video "{mp4}" --html "{html}" --png "{png}"')
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)

        class Proc:
            returncode = 0
            stdout = b""
            stderr = b""

        return Proc()

    original_to_thread = asyncio.to_thread

    async def to_thread(func, *args, **kwargs):
        if func is manager_mod.subprocess.run:
            return fake_run(*args, **kwargs)
        return await original_to_thread(func, *args, **kwargs)

    async def run():
        manager_mod.asyncio.to_thread = to_thread
        try:
            await manager._run_report_hook(
                RoomRuntime(room_id=1, vup="主播"), artifact, kind="mp4")
        finally:
            manager_mod.asyncio.to_thread = original_to_thread

    asyncio.run(run())
    path = str(artifact.resolve())
    assert seen == [f'tool --video "{path}" --html "{{html}}" --png "{{png}}"']
