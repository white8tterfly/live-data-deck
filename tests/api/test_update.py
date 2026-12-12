"""在线更新测试：版本比较、发布信息解析、缓存节流、下载校验与升级接口。

所有用例都不访问外网：GitHub 请求、替换脚本与进程启动全部替换成替身。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import time
import zipfile
from pathlib import Path

import pytest

from recorder import activity, updater


@pytest.fixture(autouse=True)
def _reset_activity_state():
    """模拟停机的用例不会真的退出进程，维护锁必须逐例清理。"""
    activity.reset()
    yield
    activity.reset()


def _info(version="9.9.9", sha=None, source="github"):
    """造一份与 GitHub / Gitee 响应同构的发布信息。"""
    return {
        "source": source,
        "tag": "v" + version,
        "version": version,
        "name": "LiveDataDeck " + version,
        "published_at": "2026-11-29T00:00:00Z",
        "html_url": "https://github.com/white8tterfly/live-data-deck/releases/tag/v" + version,
        "notes": "修复若干问题",
        "asset": {
            "name": f"LiveDataDeck-{version}-windows-x64.zip",
            "size": 32,
            "url": "https://github.com/white8tterfly/live-data-deck/releases/download/"
                   f"v{version}/LiveDataDeck-{version}-windows-x64.zip",
        },
        "sha256": sha or "a" * 64,
    }


@pytest.fixture(autouse=True)
def reset_updater():
    """每个用例前重置模块级任务状态，避免下载状态串到下一个用例。"""
    updater._set_job(state="idle", progress=0, received=0, total=0,
                     version="", file_name="", message="", error="")
    updater._checking = False
    yield
    updater._set_job(state="idle", progress=0, received=0, total=0,
                     version="", file_name="", message="", error="")
    updater._checking = False


def _wait_job(state, timeout=5.0):
    """等后台下载线程进入指定状态，超时直接失败。"""
    end = time.time() + timeout
    while time.time() < end:
        job = updater.get_job()
        if job["state"] == state:
            return job
        time.sleep(0.02)
    raise AssertionError(f"任务未在 {timeout}s 内进入 {state}：{updater.get_job()}")


def _wait_until(pred, timeout=5.0):
    """等一个即时条件成立，用于等后台线程调用停机回调等非任务状态事件。"""
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


# 版本与发布信息解析

def test_parse_and_compare_versions():
    """v 前缀与数字段都能比较，预发布后缀被截断。"""
    assert updater.parse_version("v1.6.7") == (1, 6, 7)
    assert updater.parse_version("1.6") == (1, 6)
    assert updater.parse_version("v1.7.0-beta.1") == (1, 7, 0)
    assert updater.parse_version("abc") == ()
    assert updater.is_newer("1.6.7", "1.6.6") is True
    assert updater.is_newer("1.6.6", "1.6.6") is False
    assert updater.is_newer("1.6.5", "1.6.6") is False
    assert updater.is_newer("2.0", "1.9.9") is True
    assert updater.is_newer("bad", "1.6.6") is False


def test_extract_sha256_from_release_body():
    """正文里的 SHA256 标签与裸十六进制都能识别，大小写统一成小写。"""
    digest = "01B0323B45A729CB2E29217400BC291F8FBD83081350A02CA8CD2CE1D157855F"
    assert updater.extract_sha256(f"SHA256：`{digest}`") == digest.lower()
    assert updater.extract_sha256(digest) == digest.lower()
    assert updater.extract_sha256("没有校验值") == ""


def test_extract_platform_sha256_and_legacy_single_value():
    """双平台正文各取各的哈希；旧版单值不能被 Linux 误用。"""
    win = "a" * 64
    linux = "b" * 64
    body = f"### 下载\nWindows SHA256：`{win}`\nLinux SHA256：`{linux}`\n"
    assert updater.extract_sha256(body, "windows") == win
    assert updater.extract_sha256(body, "linux") == linux
    legacy = f"SHA256：`{win}`"
    assert updater.extract_sha256(legacy, "windows") == win
    assert updater.extract_sha256(legacy, "linux") == ""
    same_line = f"Windows SHA256: {win} | Linux SHA256: {linux}"
    assert updater.extract_sha256(same_line, "windows") == win
    assert updater.extract_sha256(same_line, "linux") == linux
    reversed_line = f"Linux SHA256: {linux} | Windows SHA256: {win}"
    assert updater.extract_sha256(reversed_line, "windows") == win
    assert updater.extract_sha256(reversed_line, "linux") == linux


def test_pick_linux_asset_only_for_matching_platform():
    """Linux 不会下载 Windows 包，arm64 也不会冒充 x64。"""
    assets = [
        {"name": "LiveDataDeck-9.9.9-windows-x64.zip",
         "browser_download_url": "https://x/win.zip"},
        {"name": "LiveDataDeck-9.9.9-linux-x64.zip",
         "browser_download_url": "https://x/linux.zip"},
        {"name": "LiveDataDeck-9.9.9-linux-arm64.zip",
         "browser_download_url": "https://x/arm.zip"},
    ]
    picked = updater.pick_asset(assets, "9.9.9", "linux-x64")
    assert picked and picked["name"].endswith("linux-x64.zip")
    assert updater.pick_asset(assets, "9.9.9", "linux-arm64") is None


def test_pick_asset_prefers_versioned_windows_zip():
    """只挑 Windows x64 的 zip；同名多个时优先带目标版本号的。"""
    assets = [
        {"name": "source.tar.gz", "browser_download_url": "https://x/a.tar.gz", "size": 1},
        {"name": "LiveDataDeck-9.9.8-windows-x64.zip",
         "browser_download_url": "https://x/old.zip", "size": 2},
        {"name": "LiveDataDeck-9.9.9-windows-x64.zip",
         "browser_download_url": "https://x/new.zip", "size": 3},
    ]
    picked = updater.pick_asset(assets, "9.9.9")
    assert picked and picked["name"].endswith("9.9.9-windows-x64.zip")
    assert updater.pick_asset([], "9.9.9") is None


# 缓存与节流

def test_status_reports_cached_newer_version(isolated_paths):
    """缓存里有更高版本时 status 标记 has_update 与 upgradable，且不下发下载地址。"""
    updater._save_state({"last_check_at": 1000.0, "latest": _info("9.9.9")})
    st = updater.status()
    assert st["has_update"] is True
    assert st["upgradable"] is True
    assert st["last_check_at"] == 1000.0
    text = json.dumps(st, ensure_ascii=False)
    assert "https://github.com/white8tterfly/live-data-deck/releases/download" not in text
    assert "a" * 64 not in text


def test_refresh_writes_cache(monkeypatch, isolated_paths):
    """手动检查成功后写入最新版本与检查时间。"""
    monkeypatch.setattr(updater, "check_latest",
                        lambda source=None, timeout=15.0: _info("9.9.9"))
    st = updater.refresh()
    assert st["has_update"] is True
    saved = updater._load_state()
    assert saved["latest"]["version"] == "9.9.9"
    assert saved["last_check_at"] > 0


def test_auto_check_respects_daily_interval(monkeypatch, isolated_paths):
    """24 小时内不重复请求 GitHub。"""
    calls = []
    monkeypatch.setattr(updater, "check_latest",
                        lambda source=None, timeout=15.0: calls.append(1) or _info())
    updater._save_state({"last_check_at": time.time(), "latest": _info("9.9.9")})
    updater.start_auto_check()
    time.sleep(0.15)
    assert calls == []


def test_auto_check_failure_is_silent(monkeypatch, isolated_paths):
    """启动检查失败不写检查时间，也不抛出异常到调用方。"""
    def boom(source=None, timeout=15.0):
        raise updater.UpdateError("离线")

    monkeypatch.setattr(updater, "check_latest", boom)
    updater._save_state({"last_check_at": 0.0, "latest": None})
    updater.start_auto_check()
    time.sleep(0.2)
    assert updater._load_state()["last_check_at"] == 0.0


# 下载

class _FakeStream:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload
        self.headers = {"content-length": str(len(payload))}

    def iter_bytes(self, size):
        for i in range(0, len(self.payload), size):
            yield self.payload[i:i + size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeClient:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, method, url, headers=None):
        return _FakeStream(self.payload)


def test_download_verifies_sha256(monkeypatch, isolated_paths):
    """下载内容哈希正确时任务进入 ready，文件落在 config/update。"""
    payload = b"fake-zip-content" * 100
    digest = hashlib.sha256(payload).hexdigest()
    info = _info("9.9.9", sha=digest)
    info["asset"]["size"] = len(payload)
    updater._save_state({"last_check_at": 1.0, "latest": info})
    monkeypatch.setattr(updater, "auto_supported", lambda: True)
    monkeypatch.setattr(updater.httpx, "Client", lambda **kw: _FakeClient(payload))

    updater.start_download()
    job = _wait_job("ready")
    assert job["progress"] == 100
    target = updater.download_dir() / info["asset"]["name"]
    assert target.is_file() and target.read_bytes() == payload


def test_download_rejects_bad_sha256(monkeypatch, isolated_paths):
    """哈希不匹配时报错并删除半成品，不进入可升级状态。"""
    payload = b"corrupted"
    info = _info("9.9.9", sha="b" * 64)
    updater._save_state({"last_check_at": 1.0, "latest": info})
    monkeypatch.setattr(updater, "auto_supported", lambda: True)
    monkeypatch.setattr(updater.httpx, "Client", lambda **kw: _FakeClient(payload))

    updater.start_download()
    job = _wait_job("error")
    assert "校验失败" in job["error"]
    assert not (updater.download_dir() / info["asset"]["name"]).exists()
    assert not (updater.download_dir() / (info["asset"]["name"] + ".part")).exists()


# 接口

def test_update_status_endpoint(client):
    """状态接口返回当前版本、更新源与发布页地址，不需要访问网络。"""
    body = client.get("/api/update/status").json()
    assert body["current"] == updater.app_version
    assert body["source"] == "auto"
    assert body["active_source"] == "github"
    assert body["releases_page"].endswith("/releases")
    assert body["auto_supported"] is False


def test_update_check_endpoint(client, monkeypatch):
    """手动检查走 200 并更新状态；网络错误按 502 返回可读信息。"""
    monkeypatch.setattr(updater, "check_latest",
                        lambda source=None, timeout=15.0: _info("9.9.9"))
    r = client.post("/api/update/check")
    assert r.status_code == 200
    assert r.json()["has_update"] is True

    def boom(source=None, timeout=15.0):
        raise updater.UpdateError("无法连接更新服务")

    monkeypatch.setattr(updater, "check_latest", boom)
    r = client.post("/api/update/check")
    assert r.status_code == 502
    assert "无法连接" in r.json()["detail"]


def test_update_download_requires_newer_version(client):
    """没有更新时下载接口返回 400，不启动后台任务。"""
    r = client.post("/api/update/download")
    assert r.status_code == 400
    assert "最新版本" in r.json()["detail"]


def test_update_apply_requires_shutdown_hook(client, monkeypatch):
    """缺少优雅停机回调时不启动替换脚本，返回 400。"""
    monkeypatch.setattr(updater, "auto_supported", lambda: True)
    updater._set_job(state="ready", progress=100)
    r = client.post("/api/update/apply")
    assert r.status_code == 400
    assert "不支持自动重启" in r.json()["detail"]


def _zip_bytes(version="9.9.9") -> bytes:
    """造一个与发布包同构的最小 zip：顶层版本目录 + _internal + exe。"""
    buf = io.BytesIO()
    root = f"LiveDataDeck-{version}-windows-x64/"
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(root + "_internal/base_library.zip", b"x" * 256)
        zf.writestr(root + "_internal/python310.dll", b"d" * 128)
        zf.writestr(root + "LiveDataDeck.exe", b"exe")
    return buf.getvalue()


def _ready_package(version="9.9.9"):
    """在隔离目录造一个已校验、可升级的包，并把任务置为 ready。"""
    payload = _zip_bytes(version)
    digest = hashlib.sha256(payload).hexdigest()
    info = _info(version, sha=digest)
    target = updater.download_dir() / info["asset"]["name"]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    updater._save_state({"last_check_at": 1.0, "latest": info})
    updater._set_job(state="ready", progress=100, version=version)
    return info


def _install_path(isolated_paths) -> Path:
    """测试用安装目录：与配置文件同级的临时目录。"""
    folder = Path(isolated_paths["config_dir"]).parent / "install"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def test_update_apply_spawns_and_shutdowns(client, monkeypatch, isolated_paths):
    """升级包解压完成、脚本确认启动后，才拉起并调用服务停机回调。"""
    _ready_package()
    install = _install_path(isolated_paths)

    spawned, stopped = [], []

    class _FakeProc:
        def kill(self):
            pass

    def fake_popen(cmd, **kw):
        spawned.append(cmd)
        # 模拟替换脚本起来后的首行日志，握手才会判定成功
        log = updater.download_dir() / updater._APPLY_LOG
        log.write_text(f"waiter started, parent pid {os.getpid()}\n",
                       encoding="utf-8-sig")
        return _FakeProc()

    monkeypatch.setattr(updater, "auto_supported", lambda: True)
    monkeypatch.setattr(updater, "_install_dir", lambda: install)
    monkeypatch.setattr(updater, "_probe_writable", lambda folder: None)
    monkeypatch.setattr(updater.subprocess, "Popen", fake_popen)
    client.app.state.request_shutdown = lambda: stopped.append(1)

    r = client.post("/api/update/apply")
    assert r.status_code == 200
    assert r.json()["job"]["state"] in ("extracting", "prepared", "applying")
    job = _wait_job("applying")
    assert _wait_until(lambda: bool(stopped))
    assert spawned and stopped
    assert job["message"].startswith("正在退出并替换文件")
    # 解压产物带就绪标记，供替换脚本同盘改名
    assert (install / updater._STAGING_NAME / updater._STAGING_MARKER).is_file()


def test_update_final_idle_guard_aborts_without_shutdown(client, monkeypatch, isolated_paths):
    """解压后出现录制活动时不启动替换脚本、不停机，并解除维护闭锁。"""
    info = _ready_package()
    install = _install_path(isolated_paths)
    stopped, spawned, released = [], [], []
    monkeypatch.setattr(updater, "auto_supported", lambda: True)
    monkeypatch.setattr(updater, "_install_dir", lambda: install)
    monkeypatch.setattr(updater, "_probe_writable", lambda folder: None)
    monkeypatch.setattr(updater, "_launch_apply",
                        lambda *a, **k: spawned.append(1))
    client.app.state.request_shutdown = lambda: stopped.append(1)
    guard_calls = []

    def guard():
        guard_calls.append(1)
        return False

    job = updater.apply_update(lambda: stopped.append(1), idle_guard=guard,
                               release_guard=lambda: released.append(1))
    assert job["state"] in ("extracting", "prepared")
    job = _wait_job("ready")
    assert guard_calls and released == [1]
    assert not stopped and not spawned
    assert "等待录制" in job["message"]


def test_concurrent_manual_attempt_cannot_release_first_owner(client, monkeypatch):
    """即使两个请求都进入守卫，后一个失败也不能释放前一个请求的维护锁。"""
    client.app.state.request_shutdown = lambda: None
    monkeypatch.setattr(client.app.state.mgr, "idle_reasons", lambda: [])
    releases = []
    calls = []

    def fake_apply(shutdown, idle_guard=None, restart=None,
                   listen_host="127.0.0.1", listen_port=8787,
                   release_guard=None):
        calls.append(1)
        if len(calls) == 1:
            assert idle_guard() is True
            releases.append(release_guard)
            return updater.get_job()
        assert idle_guard() is False
        # 模拟更新器发现并发任务后报错；API 会调用本次请求自己的释放回调。
        release_guard()
        raise updater.UpdateError("升级任务正在进行")

    monkeypatch.setattr(updater, "apply_update", fake_apply)

    first = client.post("/api/update/apply")
    second = client.post("/api/update/apply")

    assert first.status_code == 200
    assert second.status_code == 400
    assert activity.maintenance() is True
    releases[0]()
    assert activity.maintenance() is False


def test_update_apply_aborts_when_script_never_starts(client, monkeypatch, isolated_paths):
    """脚本没写启动日志时不能停机：清理脚本、任务回到 ready、暂存保留供重试。"""
    info = _ready_package()
    install = _install_path(isolated_paths)

    killed, stopped = [], []

    class _FakeProc:
        def kill(self):
            killed.append(1)

    monkeypatch.setattr(updater, "auto_supported", lambda: True)
    monkeypatch.setattr(updater, "_install_dir", lambda: install)
    monkeypatch.setattr(updater, "_probe_writable", lambda folder: None)
    monkeypatch.setattr(updater, "_APPLY_START_TIMEOUT", 0.2)
    monkeypatch.setattr(updater, "_launch_apply", lambda cmd, folder: _FakeProc())
    client.app.state.request_shutdown = lambda: stopped.append(1)

    r = client.post("/api/update/apply")
    assert r.status_code == 200
    job = _wait_job("ready")
    assert killed and not stopped
    assert "重试" in job["message"]
    assert not (updater.download_dir() / updater._APPLY_SCRIPT).exists()
    assert (updater.download_dir() / info["asset"]["name"]).is_file()
    assert (install / updater._STAGING_NAME / updater._STAGING_MARKER).is_file()


def test_update_apply_reuses_staged_package(client, monkeypatch, isolated_paths):
    """上次拉起脚本失败留下的暂存包可直接复用，不重复解压。"""
    info = _ready_package()
    install = _install_path(isolated_paths)
    staging = install / updater._STAGING_NAME
    pkg = staging / "LiveDataDeck-9.9.9-windows-x64"
    (pkg / "_internal").mkdir(parents=True)
    (staging / updater._STAGING_MARKER).write_text(
        info["sha256"], encoding="utf-8")

    stopped = []

    def boom(*args, **kwargs):
        raise AssertionError("已就绪的暂存包不应再次解压")

    class _FakeProc:
        def kill(self):
            pass

    def fake_popen(cmd, **kw):
        (updater.download_dir() / updater._APPLY_LOG).write_text(
            f"waiter started, parent pid {os.getpid()}\n", encoding="utf-8-sig")
        return _FakeProc()

    monkeypatch.setattr(updater, "auto_supported", lambda: True)
    monkeypatch.setattr(updater, "_install_dir", lambda: install)
    monkeypatch.setattr(updater, "_probe_writable", lambda folder: None)
    monkeypatch.setattr(updater, "_extract_zip", boom)
    monkeypatch.setattr(updater.subprocess, "Popen", fake_popen)
    client.app.state.request_shutdown = lambda: stopped.append(1)

    r = client.post("/api/update/apply")
    assert r.status_code == 200
    _wait_job("applying")
    assert _wait_until(lambda: bool(stopped))


def test_extract_zip_reports_progress(tmp_path):
    """解压按字节回调进度，结束后进度等于总大小。"""
    payload = _zip_bytes()
    zip_path = tmp_path / "pkg.zip"
    zip_path.write_bytes(payload)
    dest = tmp_path / "out"
    dest.mkdir()
    seen = []

    updater._extract_zip(zip_path, dest, lambda done, total: seen.append((done, total)))

    assert seen and seen[-1][0] == seen[-1][1]
    root = dest / "LiveDataDeck-9.9.9-windows-x64"
    assert (root / "_internal" / "base_library.zip").is_file()
    assert updater._package_root(dest) == root


def test_apply_script_uses_rename_swap():
    """替换脚本不再解压，靠同盘改名完成 _internal 交换。"""
    assert "Expand-Archive" not in updater._APPLY_PS1
    assert "$Staging" in updater._APPLY_PS1
    assert "Move-Item" in updater._APPLY_PS1


def test_launch_apply_uses_breakaway_flag(monkeypatch):
    """替换脚本以脱离作业对象的方式启动，且不能带 DETACHED_PROCESS。

    DETACHED_PROCESS 会让 PowerShell 5 在无控制台时直接以 0 退出、脚本不执行，
    导致升级反复失败；这里锁死标志组合防止回归。
    """
    seen = {}

    class _FakeProc:
        pass

    def fake_popen(cmd, **kw):
        seen.update(kw)
        return _FakeProc()

    monkeypatch.setattr(updater.subprocess, "Popen", fake_popen)
    updater._launch_apply(["powershell.exe"], Path("C:/tmp"))
    flags = seen["creationflags"]
    assert flags & updater._BREAKAWAY_FROM_JOB
    assert flags & getattr(updater.subprocess, "CREATE_NO_WINDOW", 0x08000000)
    assert not flags & 0x00000008


def test_launch_apply_reports_oserror(monkeypatch):
    """CreateProcess 失败时给出可读错误，而不是让流程继续走。"""
    def boom(cmd, **kw):
        raise OSError(5, "Access denied")

    monkeypatch.setattr(updater.subprocess, "Popen", boom)
    with pytest.raises(updater.UpdateError):
        updater._launch_apply(["powershell.exe"], Path("C:/tmp"))


def test_wait_apply_started_ignores_stale_log(tmp_path):
    """只认本次进程号，上一次失败留下的日志不能算启动成功。"""
    log = tmp_path / updater._APPLY_LOG
    log.write_text("waiter started, parent pid 12345\n", encoding="utf-8-sig")
    assert updater._wait_apply_started(log, 0.2) is False


def test_apply_script_skips_wait_for_zero_pid():
    """WaitPid=0 时脚本直接替换，便于手动补跑。"""
    assert "if ($WaitPid -gt 0)" in updater._APPLY_PS1


# 双源选择

class _JsonResp:
    def __init__(self, data, status):
        self._data = data
        self.status_code = status

    def json(self):
        return self._data


class _JsonClient:
    def __init__(self, data, status=200):
        self.data, self.status = data, status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, headers=None):
        return _JsonResp(self.data, self.status)


class _PayloadClient:
    """按下载地址返回不同内容，用于模拟主源坏包、备用源好包。"""

    def __init__(self, payloads):
        self.payloads = payloads

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, method, url, headers=None):
        return _FakeStream(self.payloads[url])


def test_configured_source_reads_settings(isolated_paths):
    """更新源从 settings.json 读取，非法值或坏文件一律回退 auto。"""
    path = isolated_paths["config_dir"] / "settings.json"
    assert updater.configured_source() == "auto"
    path.write_text(json.dumps({"update_source": "Gitee"}), encoding="utf-8")
    assert updater.configured_source() == "gitee"
    path.write_text(json.dumps({"update_source": "ftp"}), encoding="utf-8")
    assert updater.configured_source() == "auto"
    path.write_text("{bad json", encoding="utf-8")
    assert updater.configured_source() == "auto"


def test_check_gitee_parses_release_and_assets(monkeypatch):
    """Gitee 发行版自带 assets，能挑出 Windows 包并解析正文 SHA256。"""
    digest = "c" * 64
    payload = {
        "id": 1398933,
        "tag_name": "v9.9.9",
        "name": "v9.9.9",
        "body": f"SHA256：{digest}",
        "created_at": "2026-12-03T00:00:00+08:00",
        "assets": [
            {"name": "v9.9.9.zip",
             "browser_download_url": "https://gitee.com/w/r/archive/v9.9.9.zip"},
            {"name": "LiveDataDeck-9.9.9-windows-x64.zip",
             "browser_download_url": "https://gitee.com/w/r/releases/download/v9.9.9/pkg.zip"},
        ],
    }
    monkeypatch.setattr(updater.httpx, "Client", lambda **kw: _JsonClient(payload))
    info = updater._check_gitee()
    assert info["source"] == "gitee"
    assert info["version"] == "9.9.9"
    assert info["asset"]["name"] == "LiveDataDeck-9.9.9-windows-x64.zip"
    assert info["asset"]["url"].startswith("https://gitee.com/")
    assert info["html_url"] == \
        "https://gitee.com/white_8tterfly/live-data-deck/releases/tag/v9.9.9"
    assert info["sha256"] == digest


def test_check_auto_prefers_newer_version(monkeypatch):
    """两端都可用时取版本更高的一方。"""
    monkeypatch.setattr(updater, "_check_github",
                        lambda timeout=15.0: _info("9.9.8"))
    monkeypatch.setattr(updater, "_check_gitee",
                        lambda timeout=15.0: _info("9.9.9", source="gitee"))
    info = updater._check_auto()
    assert info["source"] == "gitee"
    assert info["version"] == "9.9.9"


def test_check_auto_falls_back_to_reachable_source(monkeypatch):
    """一端失败时使用另一端，不把整体检查判死。"""
    def boom(timeout=15.0):
        raise updater.UpdateError("连不上")

    monkeypatch.setattr(updater, "_check_github", boom)
    monkeypatch.setattr(updater, "_check_gitee",
                        lambda timeout=15.0: _info("9.9.9", source="gitee"))
    info = updater._check_auto()
    assert info["source"] == "gitee"


def test_check_auto_raises_when_both_fail(monkeypatch):
    """两端都失败时抛出带两端原因的 UpdateError。"""
    def boom(timeout=15.0):
        raise updater.UpdateError("超时")

    monkeypatch.setattr(updater, "_check_github", boom)
    monkeypatch.setattr(updater, "_check_gitee", boom)
    with pytest.raises(updater.UpdateError) as err:
        updater._check_auto()
    text = str(err.value)
    assert "GitHub" in text and "Gitee" in text


def test_check_auto_probes_speed_and_keeps_alternate(monkeypatch):
    """同版本时按首包耗时选源，并把另一端留作下载备用。"""
    gh = _info("9.9.9", source="github")
    ge = _info("9.9.9", source="gitee")
    ge["asset"]["url"] = "https://gitee.com/x.zip"
    monkeypatch.setattr(updater, "_check_github", lambda timeout=15.0: gh)
    monkeypatch.setattr(updater, "_check_gitee", lambda timeout=15.0: ge)
    monkeypatch.setattr(updater, "_probe_latency",
                        lambda url, timeout=6.0: 1.2 if "gitee.com" in url else 0.3)
    info = updater._check_auto()
    assert info["source"] == "github"
    assert info["alternates"][0]["source"] == "gitee"
    assert info["alternates"][0]["sha256"] == info["sha256"]


def test_check_auto_skips_alternate_when_sha_differs(monkeypatch):
    """两端同版本但 SHA 不一致时不能当镜像互换。"""
    gh = _info("9.9.9", sha="a" * 64, source="github")
    ge = _info("9.9.9", sha="b" * 64, source="gitee")
    ge["asset"]["url"] = "https://gitee.com/x.zip"
    monkeypatch.setattr(updater, "_check_github", lambda timeout=15.0: gh)
    monkeypatch.setattr(updater, "_check_gitee", lambda timeout=15.0: ge)
    monkeypatch.setattr(updater, "_probe_latency", lambda url, timeout=6.0: 0.5)
    assert "alternates" not in updater._check_auto()


def test_check_latest_fixed_source_does_not_query_other(monkeypatch):
    """固定源只访问该源，不做静默回退。"""
    calls = []
    monkeypatch.setattr(updater, "_check_github",
                        lambda timeout=15.0: calls.append("gh") or _info())
    monkeypatch.setattr(updater, "_check_gitee",
                        lambda timeout=15.0: calls.append("ge")
                        or _info(source="gitee"))
    info = updater.check_latest("gitee")
    assert info["source"] == "gitee"
    assert calls == ["ge"]


def test_check_latest_fixed_source_propagates_error(monkeypatch):
    """固定源不可用时直接报错，不偷偷换到另一端。"""
    def boom(timeout=15.0):
        raise updater.UpdateError("超时")

    monkeypatch.setattr(updater, "_check_github", boom)
    monkeypatch.setattr(updater, "_check_gitee", lambda timeout=15.0: _info())
    with pytest.raises(updater.UpdateError):
        updater.check_latest("github")


def test_status_reports_configured_and_active_source(monkeypatch, isolated_paths):
    """状态同时给出配置源与实际生效源，无缓存时按配置源给发布页。"""
    cfg = isolated_paths["config_dir"]
    (cfg / "settings.json").write_text(
        json.dumps({"update_source": "gitee"}), encoding="utf-8")
    updater._save_state({"last_check_at": 1.0,
                         "latest": _info("9.9.9", source="github")})
    st = updater.status()
    assert st["source"] == "gitee"
    assert st["active_source"] == "github"
    assert st["releases_page"].startswith("https://github.com/")

    updater._save_state({"last_check_at": 0.0, "latest": None})
    st = updater.status()
    assert st["active_source"] == "gitee"
    assert st["releases_page"].startswith("https://gitee.com/")


def test_download_retries_alternate_on_sha_mismatch(monkeypatch, isolated_paths):
    """主源下载内容哈希不对时，换同版本备用源重试并成功进入 ready。"""
    good = b"correct-zip" * 50
    info = _info("9.9.9", sha=hashlib.sha256(good).hexdigest())
    info["asset"]["size"] = len(good)
    alt_url = ("https://gitee.com/white_8tterfly/live-data-deck/releases/"
               "download/v9.9.9/pkg.zip")
    info["alternates"] = [{
        "source": "gitee",
        "asset": {"name": info["asset"]["name"], "size": len(good),
                  "url": alt_url},
        "sha256": info["sha256"],
    }]
    updater._save_state({"last_check_at": 1.0, "latest": info})
    monkeypatch.setattr(updater, "auto_supported", lambda: True)
    monkeypatch.setattr(
        updater.httpx, "Client",
        lambda **kw: _PayloadClient({info["asset"]["url"]: b"broken",
                                     alt_url: good}))

    updater.start_download()
    job = _wait_job("ready")
    assert job["error"] == ""
    target = updater.download_dir() / info["asset"]["name"]
    assert target.read_bytes() == good
