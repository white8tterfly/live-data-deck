"""B 站后期钩子的路径、去重、进程检测与无网络演练回归。

所有路径和凭证都指向 tmp_path；测试不读取生产 Cookie、台账或录制记录。
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

HOOK_DIR = Path(__file__).resolve().parents[2] / "hooks" / "bilibili-pipeline"
if str(HOOK_DIR) not in sys.path:
    sys.path.insert(0, str(HOOK_DIR))

import paths as paths_module  # noqa: E402

_MODULE_NAMES = (
    "paths", "qr_login", "zhanbao_pipeline", "bili_publisher",
    "watch_png", "dynamic_pipeline", "republish_pending",
)


@pytest.fixture
def hook_env(tmp_path, monkeypatch):
    """为每个用例重建模块常量，避免跨用例复用导入时的路径。"""
    names = (
        "LDD_HOME", "LDD_DATA_DIR", "LDD_MEDIA_ROOT", "LDD_PNG_DIR",
        "LDD_MP4_DIR", "LDD_BGM_DIR", "BILI_RECORDS_ROOT",
        "BILI_COOKIE_FILE", "BILI_PUBLISH_CONFIG", "BILI_QR_PNG",
        "BILI_QR_STATE",
    )
    for name in names:
        monkeypatch.delenv(name, raising=False)

    home = tmp_path / "app"
    media = tmp_path / "media"
    records = tmp_path / "records"
    cookie = tmp_path / "secrets" / "cookies.json"
    config = home / "config" / "bili_publish.json"
    qr = tmp_path / "secrets" / "login-qr.png"
    for directory in (home, media, records, cookie.parent, config.parent, qr.parent):
        directory.mkdir(parents=True, exist_ok=True)

    env = {
        "LDD_HOME": home,
        "LDD_MEDIA_ROOT": media,
        "LDD_PNG_DIR": tmp_path / "custom-png",
        "LDD_MP4_DIR": tmp_path / "custom-mp4",
        "LDD_BGM_DIR": tmp_path / "custom-bgm",
        "BILI_RECORDS_ROOT": records,
        "BILI_COOKIE_FILE": cookie,
        "BILI_PUBLISH_CONFIG": config,
        "BILI_QR_PNG": qr,
        "BILI_QR_STATE": tmp_path / "secrets" / "qrcode.json",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, str(value))

    paths_module.reset_cache()
    modules = {}
    for name in _MODULE_NAMES:
        modules[name] = importlib.import_module(name)
        importlib.reload(modules[name])

    yield SimpleNamespace(
        tmp=tmp_path, home=home, media=media, records=records,
        cookie=cookie, config=config, qr=qr, **modules,
    )

    for name in _MODULE_NAMES:
        sys.modules.pop(name, None)


def test_environment_paths_are_isolated(hook_env):
    """素材、状态、记录、Cookie、配置和二维码都来自临时环境。"""
    dirs = hook_env.paths.media_dirs()

    assert dirs["root"] == hook_env.media
    assert dirs["png"] == Path(str(hook_env.tmp / "custom-png"))
    assert dirs["mp4"] == Path(str(hook_env.tmp / "custom-mp4"))
    assert dirs["bgm"] == Path(str(hook_env.tmp / "custom-bgm"))
    assert dirs["state"] == hook_env.media / ".state"
    assert dirs["logs"] == hook_env.media / "logs"
    assert hook_env.paths.records_dir() == hook_env.records
    assert hook_env.paths.cookie_file() == hook_env.cookie
    assert hook_env.paths.publish_config_file() == hook_env.config
    assert hook_env.paths.qr_png_file() == hook_env.qr
    assert hook_env.paths.qr_state_file() == Path(
        str(hook_env.tmp / "secrets" / "qrcode.json")
    )


def test_records_root_defaults_to_ldd_data_dir(hook_env, monkeypatch):
    """BILI_RECORDS_ROOT 缺省时，records 从 LDD_DATA_DIR 推导。"""
    paths = hook_env.paths
    data = hook_env.tmp / "data-root"
    monkeypatch.delenv("BILI_RECORDS_ROOT", raising=False)
    monkeypatch.setenv("LDD_DATA_DIR", str(data))
    paths.reset_cache()

    assert paths.records_dir() == data / "records"


def test_linux_ignores_legacy_windows_settings(hook_env, monkeypatch):
    """Linux 设置里的 E:\\ 旧目录不能拼成当前目录下的相对路径。"""
    paths = hook_env.paths
    settings_file = hook_env.home / "config" / "settings.json"
    settings_file.write_text(json.dumps({
        "data_dir": r"E:\LiveDataDeck\data",
        "report_dir": r"E:\LiveDataDeck\战报自动发布视频\PNG",
        "animated_report_dir": r"E:\LiveDataDeck\战报自动发布视频\MP4",
    }), encoding="utf-8")
    fallback = hook_env.tmp / "linux-media"
    monkeypatch.setattr(paths, "LINUX_MEDIA_ROOT", fallback)
    monkeypatch.setattr(paths, "LINUX_DATA", hook_env.tmp / "linux-data")
    monkeypatch.setattr(paths, "is_windows", lambda: False)
    paths.reset_cache()

    dirs = paths.media_dirs()
    assert dirs["root"] == fallback
    assert dirs["png"] == fallback / "PNG"
    assert dirs["mp4"] == fallback / "MP4"
    assert not any("LiveDataDeck" in part and ":" in part for part in dirs["root"].parts)


def test_windows_legacy_media_root_still_preferred(tmp_path, monkeypatch):
    """Windows 旧桌面媒体目录存在时继续优先使用。"""
    legacy = tmp_path / "战报自动发布视频"
    legacy.mkdir()
    monkeypatch.setattr(paths_module, "WINDOWS_MEDIA_ROOT",
                        tmp_path / "nonexistent-e-root")
    monkeypatch.setattr(paths_module, "WINDOWS_LEGACY_MEDIA_ROOT", legacy)

    assert paths_module.default_media_root(windows=True) == legacy


def test_sha1_dedup_across_path_and_name(hook_env):
    """同内容换目录和文件名仍判重，不同内容不能误判。"""
    bp = hook_env.bili_publisher
    bp.STATE_DIR.mkdir(parents=True, exist_ok=True)
    old = hook_env.tmp / "old-root" / "old-name.mp4"
    old.parent.mkdir()
    old.write_bytes(b"same video bytes")
    ledger = {
        str(old.resolve()): {"bvid": "", "sha": bp.file_sha1(old)},
    }
    bp.PUBLISHED_FILE.write_text(json.dumps(ledger), encoding="utf-8")

    moved = hook_env.media / "成片" / "2026-12-11" / "renamed.mp4"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(b"same video bytes")
    done, reason = bp.already_published(moved)
    assert done is True
    assert "相同内容" in reason

    different = moved.with_name("different.mp4")
    different.write_bytes(b"different video bytes")
    assert bp.already_published(different) == (False, "")


def test_posix_pid_alive_and_permission_branches(hook_env, monkeypatch):
    """POSIX signal 0 区分存活、不存在和无权限。"""
    watch = hook_env.watch_png
    monkeypatch.setattr(watch.paths, "is_windows", lambda: False)

    def alive(pid, signal):
        return None

    monkeypatch.setattr(watch.os, "kill", alive)
    assert watch.pid_alive(101) is True

    def missing(pid, signal):
        raise ProcessLookupError(pid)

    monkeypatch.setattr(watch.os, "kill", missing)
    assert watch.pid_alive(102) is False

    def denied(pid, signal):
        raise PermissionError(pid)

    monkeypatch.setattr(watch.os, "kill", denied)
    assert watch.pid_alive(103) is True


def test_windows_pid_branch_dispatches_to_ctypes(hook_env, monkeypatch):
    """平台分支保留 Windows API 入口。"""
    watch = hook_env.watch_png
    monkeypatch.setattr(watch.paths, "is_windows", lambda: True)
    monkeypatch.setattr(watch, "_pid_alive_windows", lambda pid: pid == 7)

    assert watch.pid_alive(7) is True
    assert watch.pid_alive(8) is False


@pytest.mark.parametrize("cfg", [
    {"cookie_info": {"cookies": [{"name": "SESSDATA", "value": "fake"}]}},
    [{"name": "SESSDATA", "value": "fake"}],
    {"SESSDATA": "fake"},
])
def test_cookie_json_variants(hook_env, cfg):
    """三种兼容结构都能解析，测试值均为假值。"""
    cookies = hook_env.qr_login.flatten(cfg)
    assert cookies == [{"name": "SESSDATA", "value": "fake"}]


def test_login_check_masks_uid_and_never_submits(hook_env, monkeypatch, capsys):
    """登录检查只读 nav，输出脱敏 UID，不回显 Cookie 或完整 UID。"""
    qr = hook_env.qr_login
    hook_env.cookie.write_text(json.dumps({
        "cookie_info": {"cookies": [
            {"name": "SESSDATA", "value": "fake-secret"},
            {"name": "DedeUserID", "value": "123456789"},
        ]}
    }), encoding="utf-8")
    requests = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({
                "code": 0,
                "data": {"isLogin": True, "mid": 123456789, "uname": "测试主播"},
            }).encode("utf-8")

    def fake_urlopen(request, timeout):
        requests.append(request)
        return FakeResponse()

    monkeypatch.setattr(qr.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(SystemExit) as exc:
        qr.main(["--check"])

    assert exc.value.code == 0
    output = capsys.readouterr().out
    assert "有效" in output
    assert "12*****89" in output
    assert "测试主播" in output
    assert "123456789" not in output
    assert "fake-secret" not in output
    assert len(requests) == 1
    assert requests[0].full_url == qr.NAV


def test_publisher_dry_run_when_disabled_is_offline_and_readonly(
    hook_env, monkeypatch, capsys
):
    """enabled=false 不阻挡演练；完整元数据链路执行但不联网、不写台账。"""
    bp = hook_env.bili_publisher
    cfg = dict(bp.DEFAULT_CONFIG)
    cfg.update({
        "enabled": False,
        "llm": {"enabled": True, "api_key": "fake-key", "base_url": "http://invalid"},
    })
    hook_env.config.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    mp4 = hook_env.media / "成片" / "2026-12-11" / "主播_2026-12-11_120000.mp4"
    mp4.parent.mkdir(parents=True)
    mp4.write_bytes(b"fake mp4")
    old = hook_env.tmp / "old.mp4"
    old.write_bytes(b"old content without sha")

    bp.STATE_DIR.mkdir(parents=True, exist_ok=True)
    published = bp.PUBLISHED_FILE
    queue = bp.QUEUE_FILE
    rate_limit = bp.RATE_LIMIT_FILE
    published.write_text(json.dumps({str(old.resolve()): {"at": "2026-12-01T00:00:00"}}),
                          encoding="utf-8")
    queue.write_text('[{"mp4": "not-touched"}]', encoding="utf-8")
    rate_limit.write_text('{"until": "2099-01-01T00:00:00"}', encoding="utf-8")
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns)
              for p in (published, queue, rate_limit)}

    info = (
        datetime(2026, 12, 11, 10, 0, 0),
        datetime(2026, 12, 11, 11, 0, 0),
        "测试直播主题",
    )
    calls = []
    real_already = bp.already_published
    real_short = bp.short_session
    real_build = bp.build_payload
    real_submit = bp.submit

    def already_spy(path, *, backfill=True):
        calls.append(("already", backfill))
        return real_already(path, backfill=backfill)

    def short_spy(path, person, config, info=None):
        calls.append(("short", person))
        return real_short(path, person, config, info)

    def build_spy(*args, **kwargs):
        calls.append(("build", kwargs.get("allow_llm")))
        return real_build(*args, **kwargs)

    def submit_spy(payload, dry_run=False, cooldown_min=60):
        calls.append(("submit", dry_run))
        return real_submit(payload, dry_run, cooldown_min)

    def forbidden(*args, **kwargs):
        raise AssertionError("dry-run 不得执行真实发布、网络请求或状态写入")

    class ForbiddenLock:
        def __init__(self, *args, **kwargs):
            raise AssertionError("dry-run 不应获取投稿锁")

    monkeypatch.setattr(bp, "session_of", lambda path, person: info)
    monkeypatch.setattr(bp, "already_published", already_spy)
    monkeypatch.setattr(bp, "short_session", short_spy)
    monkeypatch.setattr(bp, "build_payload", build_spy)
    monkeypatch.setattr(bp, "submit", submit_spy)
    monkeypatch.setattr(bp, "llm_tags", forbidden)
    monkeypatch.setattr(bp, "ensure_buvid", forbidden)
    monkeypatch.setattr(bp, "mark_published", forbidden)
    monkeypatch.setattr(bp, "dequeue", forbidden)
    monkeypatch.setattr(bp, "enqueue", forbidden)
    monkeypatch.setattr(bp, "publish_due", forbidden)
    monkeypatch.setattr(bp, "PublishLock", ForbiddenLock)
    monkeypatch.setattr(bp.subprocess, "run", forbidden)
    monkeypatch.setattr(bp.urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(bp.time, "sleep", forbidden)

    with pytest.raises(SystemExit) as exc:
        bp.main(["--mp4", str(mp4), "--dry-run"])

    assert exc.value.code == 0
    assert ("already", False) in calls
    assert ("short", "主播") in calls
    assert ("build", False) in calls
    assert ("submit", True) in calls
    output = capsys.readouterr().out
    assert "[DRY] 标题" in output
    assert "测试直播主题" in output
    assert "fake-key" not in output

    for path, (content, mtime_ns) in before.items():
        assert path.read_bytes() == content
        assert path.stat().st_mtime_ns == mtime_ns
    assert not bp.paths.web_submit_cookie_file().exists()


def test_qr_make_redacts_key_and_restricts_files(hook_env, monkeypatch, capsys):
    """二维码临时 key 不进日志，图片与状态文件仅当前用户可读写。"""
    qr = hook_env.qr_login
    secret_key = "qrcode-secret-key"
    payload = {"code": 0, "data": {"url": "https://example.invalid/qr",
                                   "qrcode_key": secret_key}}
    monkeypatch.setattr(qr, "get_json", lambda _url: payload)
    fake_segno = SimpleNamespace(make=lambda *_a, **_k: SimpleNamespace(
        save=lambda target, **_kwargs: Path(target).write_bytes(b"fake-qr")))
    monkeypatch.setitem(sys.modules, "segno", fake_segno)
    qr.make()

    assert secret_key not in capsys.readouterr().out
    state = qr.STATE_FILE
    assert json.loads(state.read_text(encoding="utf-8"))["key"] == secret_key
    if os.name == "posix":
        assert state.stat().st_mode & 0o777 == 0o600
        assert hook_env.qr.stat().st_mode & 0o777 == 0o600


def test_drain_disabled_does_not_spawn_publisher_or_dequeue(hook_env, monkeypatch):
    """总开关关闭时，即使队列到期也不能绕过检查真实投稿。"""
    bp = hook_env.bili_publisher
    cfg = dict(bp.DEFAULT_CONFIG)
    cfg["enabled"] = False
    hook_env.config.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    bp.STATE_DIR.mkdir(parents=True, exist_ok=True)
    item = {"mp4": str(hook_env.media / "pending.mp4"),
            "variant": "static", "due": "2000-01-01T00:00:00"}
    bp.QUEUE_FILE.write_text(json.dumps([item], ensure_ascii=False), encoding="utf-8")
    before = bp.QUEUE_FILE.read_bytes()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("enabled=false 时不得启动投稿子进程")

    monkeypatch.setattr(bp.subprocess, "run", forbidden)
    monkeypatch.setattr(bp, "dequeue", forbidden)
    with pytest.raises(SystemExit) as exc:
        bp.main(["--drain"])
    assert exc.value.code == 0
    assert bp.QUEUE_FILE.read_bytes() == before


def test_drain_dry_run_lists_without_spawn_or_dequeue(hook_env, monkeypatch):
    """dry-run drain 只展示到期项，不启动子进程、不出队。"""
    bp = hook_env.bili_publisher
    cfg = dict(bp.DEFAULT_CONFIG)
    cfg["enabled"] = False
    hook_env.config.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    bp.STATE_DIR.mkdir(parents=True, exist_ok=True)
    item = {"mp4": str(hook_env.media / "pending.mp4"),
            "variant": "dynamic", "due": "2000-01-01T00:00:00"}
    bp.QUEUE_FILE.write_text(json.dumps([item], ensure_ascii=False), encoding="utf-8")
    before = bp.QUEUE_FILE.read_bytes()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("dry-run 不得启动投稿子进程或出队")

    monkeypatch.setattr(bp.subprocess, "run", forbidden)
    monkeypatch.setattr(bp, "dequeue", forbidden)
    with pytest.raises(SystemExit) as exc:
        bp.main(["--drain", "--dry-run"])
    assert exc.value.code == 0
    assert bp.QUEUE_FILE.read_bytes() == before


def test_dynamic_pipeline_dry_run_skips_queue_drain(hook_env, monkeypatch):
    """动态流水线 dry-run 同样不得在锁外排空队列。"""
    dp = hook_env.dynamic_pipeline
    monkeypatch.setattr(dp, "drain_publish_queue", lambda: pytest.fail("不得排空队列"))
    monkeypatch.setattr(dp, "init_log", lambda: None)
    monkeypatch.setattr(dp, "close_log", lambda: None)

    class FakeLock:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(dp, "PipelineLock", FakeLock)
    monkeypatch.setattr(dp.zp, "find_ffmpeg", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(dp, "load_failed", lambda: {})
    monkeypatch.setattr(dp, "read_json", lambda _path: {})
    monkeypatch.setattr(dp, "audit_report", lambda *_args: {})
    monkeypatch.setattr(dp, "paths", SimpleNamespace(describe=lambda: "isolated"))
    monkeypatch.setattr(sys, "argv", ["dynamic_pipeline.py", "--dry-run", "--audit"])
    monkeypatch.setattr(dp, "log", lambda *_args, **_kwargs: None)
    dp._run()


def test_static_pipeline_dry_run_skips_queue_drain(hook_env, monkeypatch):
    """静态流水线入口在 dry-run 下不得排空历史队列。"""
    zp = hook_env.zhanbao_pipeline
    monkeypatch.setattr(zp, "drain_publish_queue", lambda: pytest.fail("不得排空队列"))
    monkeypatch.setattr(zp, "_run", lambda args: None)

    zp.main(["--dry"])
