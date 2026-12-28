"""过期录制文件与战报清理：范围、保留期、预览、安全边界与容错测试。"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from recorder import cleanup
from recorder.config import Settings

DAY = 86400
NOW = 1_800_000_000.0


def _make(path: Path, *, age_days: float, payload: bytes = b"x") -> Path:
    """写入一个指定修改时间的文件，返回其路径。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    ts = NOW - age_days * DAY
    os.utime(path, (ts, ts))
    return path


def _settings(tmp_path: Path) -> Settings:
    """构造一套指向临时目录的设置：媒体根为 tmp/media，下含 PNG / MP4。"""
    media = tmp_path / "media"
    return Settings(
        data_dir=str(tmp_path),
        report_dir=str(media / "PNG"),
        animated_report_dir=str(media / "MP4"),
    )


def _populate(settings: Settings) -> dict[str, Path]:
    """在临时目录里铺开各类别的新旧文件，返回关键路径。"""
    media = Path(settings.report_dir).parent
    return {
        "old_record": _make(Path(settings.records_dir) / "主播A" / "live_old.jsonl",
                            age_days=31),
        "new_record": _make(Path(settings.records_dir) / "主播A" / "live_new.jsonl",
                            age_days=5),
        "old_png": _make(Path(settings.report_dir) / "2026-11-01" / "report_old.png",
                         age_days=31),
        "new_png": _make(Path(settings.report_dir) / "2026-12-28" / "report_new.png",
                         age_days=1),
        "old_html": _make(Path(settings.report_dir) / "2026-11-01" / "report_old.html",
                          age_days=31),
        "old_mp4": _make(Path(settings.animated_report_dir) / "animated_old.mp4",
                         age_days=40),
        "new_mp4": _make(Path(settings.animated_report_dir) / "animated_new.mp4",
                         age_days=2),
        "old_final_mp4": _make(media / "成片" / "2026-11-01" / "a.mp4", age_days=31),
        "old_final_cover": _make(media / "成片" / "2026-11-01" / "a_封面.jpg", age_days=31),
        "old_final_meta": _make(media / "成片" / "2026-11-01" / "a.mp4.ldd.json", age_days=31),
        "new_final_mp4": _make(media / "成片" / "2026-12-28" / "b.mp4", age_days=1),
        "old_dyn_final": _make(media / "成片动态" / "2026-11-01" / "c.mp4", age_days=31),
    }


def test_cleanup_removes_expired_and_keeps_recent(tmp_path):
    settings = _settings(tmp_path)
    files = _populate(settings)
    summary = cleanup.cleanup_old_data(settings, days=30, now=NOW)

    assert summary["total_removed"] == 8
    assert summary["total_errors"] == 0
    assert summary["total_bytes"] > 0
    for key in ("old_record", "old_png", "old_html", "old_mp4",
                "old_final_mp4", "old_final_cover", "old_final_meta",
                "old_dyn_final"):
        assert not files[key].exists(), key
    for key in ("new_record", "new_png", "new_mp4", "new_final_mp4"):
        assert files[key].exists(), key

    # 空的日期子目录回收，清理根目录保留
    assert not (Path(settings.report_dir) / "2026-11-01").exists()
    assert (Path(settings.report_dir) / "2026-12-28").is_dir()
    assert not (Path(settings.report_dir).parent / "成片" / "2026-11-01").exists()
    assert (Path(settings.report_dir).parent / "成片" / "2026-12-28").is_dir()
    assert Path(settings.records_dir).is_dir()


def test_cleanup_preserves_unrelated_assets(tmp_path):
    settings = _settings(tmp_path)
    media = Path(settings.report_dir).parent
    protected = [
        _make(media / "BGM" / "song.mp3", age_days=60),
        _make(media / ".state" / "published.json", age_days=60),
        _make(media / ".backup" / "old" / "x.json", age_days=60),
        _make(media / "skipped" / "s.json", age_days=60),
        _make(Path(settings.data_path()) / "logs" / "app.log", age_days=60),
        _make(Path(settings.data_path()) / "config" / "settings.json", age_days=60),
    ]
    cleanup.cleanup_old_data(settings, days=30, now=NOW)
    for path in protected:
        assert path.exists(), path


def test_dry_run_reports_without_deleting(tmp_path, capsys, monkeypatch):
    settings = _settings(tmp_path)
    files = _populate(settings)
    summary = cleanup.cleanup_old_data(settings, days=30, dry_run=True, now=NOW)
    assert summary["dry_run"] is True
    assert summary["total_removed"] == 8
    for path in files.values():
        assert path.exists()

    monkeypatch.setattr(cleanup, "SettingsStore",
                        lambda: type("Store", (), {"settings": settings})())
    monkeypatch.setattr(cleanup.time, "time", lambda: NOW)
    code = cleanup.main(["--days", "30", "--dry-run"])
    assert code == 0
    out = capsys.readouterr().out
    assert "预览模式" in out and "将删除" in out
    for path in files.values():
        assert path.exists()


def test_cli_prints_summary_and_help(tmp_path, capsys, monkeypatch):
    settings = _settings(tmp_path)
    _populate(settings)
    monkeypatch.setattr(cleanup, "SettingsStore",
                        lambda: type("Store", (), {"settings": settings})())
    monkeypatch.setattr(cleanup.time, "time", lambda: NOW)
    code = cleanup.main(["--days", "30"])
    assert code == 0
    out = capsys.readouterr().out
    assert "保留最近 30 天" in out
    assert "[录制文件]" in out and "[静态战报]" in out and "[动态战报]" in out
    assert "合计：已删除 8 个文件" in out

    with pytest.raises(SystemExit) as exc:
        cleanup.main(["--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    for flag in ("--days", "--dry-run", "--media-root"):
        assert flag in help_text


def test_invalid_days_rejected(tmp_path):
    settings = _settings(tmp_path)
    with pytest.raises(ValueError):
        cleanup.cleanup_old_data(settings, days=0, now=NOW)
    with pytest.raises(ValueError):
        cleanup.cleanup_old_data(settings, days=-3, now=NOW)
    assert cleanup.main(["--days", "0"]) == 2
    assert cleanup.main(["--days", "-1"]) == 2


def test_unsafe_root_rejected(tmp_path, capsys, monkeypatch):
    settings = _settings(tmp_path)
    settings.report_dir = str(Path.home())
    old_file = _make(Path(settings.records_dir) / "live_old.jsonl", age_days=40)
    summary = cleanup.cleanup_old_data(settings, days=30, now=NOW)
    report_cat = next(c for c in summary["categories"] if c["name"] == "静态战报")
    assert "拒绝" in report_cat["skipped"]
    assert summary["total_errors"] >= 1
    assert old_file.exists() is False  # 其它类别照常清理

    monkeypatch.setattr(cleanup, "SettingsStore",
                        lambda: type("Store", (), {"settings": settings})())
    monkeypatch.setattr(cleanup.time, "time", lambda: NOW)
    assert cleanup.main(["--days", "30"]) == 1
    assert "拒绝清理用户主目录" in capsys.readouterr().out


def test_missing_directory_skipped(tmp_path):
    settings = Settings(
        data_dir=str(tmp_path),
        report_dir=str(tmp_path / "no_png"),
        animated_report_dir=str(tmp_path / "no_mp4"),
    )
    summary = cleanup.cleanup_old_data(settings, days=30, now=NOW)
    assert summary["total_errors"] == 0
    assert summary["total_removed"] == 0
    assert all("目录不存在" in c["skipped"] for c in summary["categories"])


def test_media_root_fallback_note(tmp_path, monkeypatch):
    monkeypatch.delenv("LDD_MEDIA_ROOT", raising=False)
    settings = Settings(
        data_dir=str(tmp_path),
        report_dir=str(tmp_path / "a" / "PNG"),
        animated_report_dir=str(tmp_path / "b" / "MP4"),
    )
    summary = cleanup.cleanup_old_data(settings, days=30, now=NOW)
    assert "跳过成片清理" in summary["media_root_note"]
    assert not any("成片" in c["name"] for c in summary["categories"])


def test_media_root_from_env(tmp_path, monkeypatch):
    media = tmp_path / "media"
    monkeypatch.setenv("LDD_MEDIA_ROOT", str(media))
    settings = _settings(tmp_path)
    old_final = _make(media / "成片" / "2026-11-01" / "a.mp4", age_days=40)
    summary = cleanup.cleanup_old_data(settings, days=30, now=NOW)
    assert not old_final.exists()
    assert any(c["name"] == "静态成片" for c in summary["categories"])


def test_duplicate_directories_merge_suffixes(tmp_path):
    shared = tmp_path / "reports"
    settings = Settings(
        data_dir=str(tmp_path),
        report_dir=str(shared),
        animated_report_dir=str(shared),
    )
    old_png = _make(shared / "r.png", age_days=40)
    old_mp4 = _make(shared / "r.mp4", age_days=40)
    summary = cleanup.cleanup_old_data(settings, days=30, now=NOW)
    assert not old_png.exists() and not old_mp4.exists()
    shared_cats = [c for c in summary["categories"] if c["root"] == str(shared)]
    assert len(shared_cats) == 1


def test_symlinks_not_followed_or_deleted(tmp_path):
    settings = _settings(tmp_path)
    records = Path(settings.records_dir)
    records.mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_file = _make(outside_dir / "live_out.jsonl", age_days=60)
    link_file = records / "link.jsonl"
    link_dir = records / "linkdir"
    try:
        link_file.symlink_to(outside_file)
        link_dir.symlink_to(outside_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境无创建符号链接的权限")

    summary = cleanup.cleanup_old_data(settings, days=30, now=NOW)
    assert summary["total_removed"] == 0
    assert outside_file.exists()
    assert link_file.is_symlink() and link_dir.is_symlink()


def test_delete_error_continues_and_reports(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    first = _make(Path(settings.records_dir) / "a.jsonl", age_days=40)
    second = _make(Path(settings.records_dir) / "b.jsonl", age_days=40)
    original_unlink = Path.unlink

    def fake_unlink(self, *args, **kwargs):
        if self == first:
            raise PermissionError("模拟占用")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fake_unlink)
    summary = cleanup.cleanup_old_data(settings, days=30, now=NOW)
    assert first.exists() and not second.exists()
    assert summary["total_errors"] == 1
    record_cat = next(c for c in summary["categories"] if c["name"] == "录制文件")
    assert any("模拟占用" in err for err in record_cat["errors"])


def test_module_help_via_subprocess():
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-m", "recorder.cleanup", "--help"],
        cwd=root, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=30)
    assert result.returncode == 0
    assert "--dry-run" in result.stdout
