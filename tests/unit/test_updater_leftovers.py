"""升级残留目录清理的单元测试。"""
from __future__ import annotations

import os
import time

from recorder import updater


def _mk(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "payload.txt").write_text("x", encoding="utf-8")


def test_sweep_removes_backups_and_stale_staging(tmp_path):
    """旧备份一律清、超过保留期的暂存目录也清，并返回目录名。"""
    backup = tmp_path / "_update_backup_20261201010100"
    staging = tmp_path / "_update_staging"
    _mk(backup)
    _mk(staging)
    old = time.time() - updater._STAGING_KEEP_SEC - 60
    os.utime(staging, (old, old))

    removed = updater.sweep_leftovers(tmp_path)

    assert not backup.exists()
    assert not staging.exists()
    assert set(removed) == {backup.name, staging.name}


def test_sweep_keeps_fresh_staging(tmp_path):
    """保留期内的暂存目录不动，留给失败重试复用。"""
    staging = tmp_path / "_update_staging"
    _mk(staging)

    assert updater.sweep_leftovers(tmp_path) == []
    assert staging.exists()


def test_sweep_missing_install_dir_is_noop(tmp_path):
    """安装目录不存在时安静返回，不抛异常。"""
    assert updater.sweep_leftovers(tmp_path / "missing") == []
