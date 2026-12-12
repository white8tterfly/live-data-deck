"""Linux 受管源码更新：ZIP 安全、事务回滚、进程锁和 CLI 的隔离测试。"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from recorder import linux_update as lu

VERSION = "9.8.7"


@pytest.fixture(autouse=True)
def _skip_real_preflight(monkeypatch):
    """隔离事务测试只验证替换逻辑，不编译临时目录中的占位源码。"""
    monkeypatch.setattr(lu, "_default_preflight", lambda install: True)
    yield


def _package_files(version: str = VERSION) -> dict[str, bytes]:
    return {
        "run.py": b"print('run')\n",
        "requirements.txt": b"pytest\n",
        "recorder/__init__.py": f'__version__ = "{version}"\n'.encode(),
        "recorder/core.py": b"VALUE = 'new'\n",
        "server/app.py": b"SERVER = 'new'\n",
        "web/index.html": b"<html>new</html>\n",
        "fonts/OFL.txt": b"font license\n",
    }


def _write_zip(path: Path, files: dict[str, bytes], *,
               wrapper: str | None = "live-data-deck-9.8.7") -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            full_name = f"{wrapper}/{name}" if wrapper else name
            info = zipfile.ZipInfo(full_name)
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            info.create_system = 3
            zf.writestr(info, data)
    return path


def _make_package(root: Path, version: str = VERSION,
                  files: dict[str, bytes] | None = None) -> Path:
    for name, data in (files or _package_files(version)).items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root


def _make_install(tmp_path: Path, version: str = "1.0.0") -> Path:
    install = tmp_path / "install"
    _make_package(install, version, {
        "run.py": b"print('old')\n",
        "recorder/__init__.py": f'__version__ = "{version}"\n'.encode(),
        "recorder/core.py": b"VALUE = 'old'\n",
        "web/index.html": b"<html>old</html>\n",
    })
    (install / "config").mkdir()
    (install / "config" / "settings.json").write_text('{"token": "keep"}',
                                                       encoding="utf-8")
    (install / "data" / "room").mkdir(parents=True)
    (install / "data" / "room" / "live.jsonl").write_text("record\n",
                                                           encoding="utf-8")
    (install / ".venv" / "bin").mkdir(parents=True)
    (install / ".venv" / "bin" / "python").write_text("venv\n", encoding="utf-8")
    (install / ".env").write_text("SESSDATA=do-not-touch\n", encoding="utf-8")
    (install / "hooks" / "my-hook.py").parent.mkdir()
    (install / "hooks" / "my-hook.py").write_text("custom hook\n",
                                                   encoding="utf-8")
    (install / "fonts" / "MyCustom.ttf").parent.mkdir()
    (install / "fonts" / "MyCustom.ttf").write_bytes(b"custom-font")
    (install / "recorder" / "local_plugin.py").write_text("keep = True\n",
                                                           encoding="utf-8")
    return install


def _stage_package(install: Path, version: str = VERSION) -> Path:
    package = install / "_update_staging" / "package"
    return _make_package(package, version)


def _prepare(install: Path, version: str = VERSION, **kwargs) -> tuple[Path, dict]:
    package = kwargs.pop("package", None) or _stage_package(install, version)
    transaction = lu.prepare(install, package, version, **kwargs)
    tx_path = kwargs.get("transaction_path")
    if tx_path is None:
        tx_path = lu.default_transaction_path(install)
    else:
        tx_path = Path(tx_path)
    return tx_path, transaction


def test_extract_strips_wrapper_and_checks_required_files(tmp_path):
    archive = _write_zip(tmp_path / "release.zip", _package_files())
    dest = tmp_path / "extracted"

    root = lu.extract_package(archive, dest)

    assert root == dest.resolve()
    assert (root / "run.py").is_file()
    assert (root / "recorder" / "__init__.py").read_text(encoding="utf-8").find(
        VERSION) >= 0
    assert not (dest / "live-data-deck-9.8.7").exists()


@pytest.mark.parametrize("member", [
    "../outside.py",
    "/tmp/absolute.py",
    "recorder\\..\\outside.py",
    "config/settings.json",
    "data/records/a.jsonl",
    ".venv/pyvenv.cfg",
    ".env",
    "hooks/custom.py",
    "fonts/../../escape.ttf",
])
def test_extract_rejects_paths_and_sensitive_tops_before_write(tmp_path, member):
    work = tmp_path / "zip-case"
    work.mkdir()
    files = _package_files()
    files[member] = b"bad"
    archive = _write_zip(work / "bad.zip", files, wrapper=None)
    dest = work / "out"
    sentinel = work / "outside.py"

    with pytest.raises(lu.UpdatePackageError):
        lu.extract_package(archive, dest)

    assert not dest.exists()
    assert not sentinel.exists()
    assert not (work / "config").exists()


def test_extract_rejects_symlink_and_fifo_modes(tmp_path):
    for mode in (stat.S_IFLNK | 0o777, stat.S_IFIFO | 0o644,
                 stat.S_IFCHR | 0o644, stat.S_IFBLK | 0o644):
        files = _package_files()
        archive_path = tmp_path / f"mode-{mode:#o}.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            for name, data in files.items():
                zf.writestr(name, data)
            info = zipfile.ZipInfo("recorder/evil")
            info.create_system = 3
            info.external_attr = mode << 16
            zf.writestr(info, b"")

        with pytest.raises(lu.UpdatePackageError):
            lu.extract_package(archive_path, tmp_path / f"out-{mode:#o}")


def test_package_tree_rejects_hardlink_stat(tmp_path, monkeypatch):
    # ZIP 本身没有 hardlink 语义；解压后的目录树仍要拒绝多链接普通文件。
    package = _make_package(tmp_path / "package")
    real_scandir = os.scandir

    class LinkedEntry:
        def __init__(self, entry):
            self._entry = entry

        def __getattr__(self, name):
            return getattr(self._entry, name)

        def stat(self, *, follow_symlinks=True):
            result = self._entry.stat(follow_symlinks=follow_symlinks)
            if self.name == "run.py":
                return os.stat_result(tuple(result)[:3] + (2,) + tuple(result)[4:])
            return result

    def fake_scandir(path):
        return [LinkedEntry(entry) if entry.name == "run.py" else entry
                for entry in real_scandir(path)]

    monkeypatch.setattr(lu.os, "scandir", fake_scandir)
    with pytest.raises(lu.UpdatePackageError, match="硬链接"):
        lu.validate_package_dir(package)


def test_encrypted_metadata_rejected_before_extraction(tmp_path):
    archive = _write_zip(tmp_path / "encrypted.zip", _package_files())
    with zipfile.ZipFile(archive) as zf:
        info = zf.infolist()[0]
        info.flag_bits |= 0x1
        with pytest.raises(lu.UpdatePackageError, match="加密"):
            lu._validate_zip_entries(
                zf, lu.DEFAULT_MAX_TOTAL_SIZE, lu.DEFAULT_MAX_FILE_SIZE,
                lu.DEFAULT_MAX_ENTRIES)


def test_extract_rejects_oversized_declared_member(tmp_path):
    big = _write_zip(tmp_path / "big.zip", _package_files())
    with pytest.raises(lu.UpdatePackageError, match="单文件"):
        lu.extract_package(big, tmp_path / "big-out", max_file_size=8)


def test_extract_rejects_missing_required_file(tmp_path):
    files = _package_files()
    del files["web/index.html"]
    archive = _write_zip(tmp_path / "missing.zip", files)

    with pytest.raises(lu.UpdatePackageError, match="web/index.html"):
        lu.extract_package(archive, tmp_path / "missing-out")


def test_version_static_parse_and_mismatch(tmp_path):
    package = _make_package(tmp_path / "package", "2.3.4")
    assert lu.verify_staged_version(package, "v2.3.4") == "2.3.4"
    with pytest.raises(lu.LinuxUpdateError, match="不一致"):
        lu.verify_staged_version(package, "2.3.5")

    (package / "recorder" / "__init__.py").write_text(
        "__version__ = '1'\n__version__ = '2'\n", encoding="utf-8")
    with pytest.raises(lu.LinuxUpdateError, match="只能定义一次"):
        lu.verify_staged_version(package, "1")


def test_successful_apply_preserves_config_data_venv_and_custom_files(tmp_path):
    install = _make_install(tmp_path)
    tx_path, prepared = _prepare(install)

    result = lu.apply_pending(install, tx_path)

    assert result is not None
    assert result["state"] == "applied"
    assert result["version"] == VERSION
    assert (install / "recorder" / "core.py").read_text() == "VALUE = 'new'\n"
    assert (install / "web" / "index.html").read_text() == "<html>new</html>\n"
    assert (install / "config" / "settings.json").is_file()
    assert (install / "data" / "room" / "live.jsonl").read_text() == "record\n"
    assert (install / ".venv" / "bin" / "python").read_text() == "venv\n"
    assert (install / ".env").read_text() == "SESSDATA=do-not-touch\n"
    assert (install / "hooks" / "my-hook.py").is_file()
    assert (install / "fonts" / "MyCustom.ttf").read_bytes() == b"custom-font"
    assert (install / "recorder" / "local_plugin.py").read_text() == "keep = True\n"
    backup = install / result["backup_dir"]
    assert (backup / "old" / "recorder" / "core.py").read_text() == "VALUE = 'old'\n"
    assert tx_path.is_file()
    assert lu.apply_pending(install, tx_path) is None


def test_copy_failure_rolls_back_and_failed_transaction_is_not_reconsumed(
        tmp_path, monkeypatch):
    install = _make_install(tmp_path)
    tx_path, prepared = _prepare(install)
    original_copy2 = lu.shutil.copy2
    calls = {"count": 0}

    def fail_second_copy(source, target, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("injected copy failure")
        return original_copy2(source, target, *args, **kwargs)

    monkeypatch.setattr(lu.shutil, "copy2", fail_second_copy)
    result = lu.apply_pending(install, tx_path)

    assert result["state"] == "failed"
    assert result["rollback_ok"] is True
    assert "injected copy failure" in result["error"]
    assert (install / "run.py").read_text() == "print('old')\n"
    assert (install / "recorder" / "__init__.py").read_text() == (
        '__version__ = "1.0.0"\n')
    assert (install / "recorder" / "core.py").read_text() == "VALUE = 'old'\n"
    assert (install / "web" / "index.html").read_text() == "<html>old</html>\n"
    assert (install / "config" / "settings.json").is_file()
    assert (install / "data" / "room" / "live.jsonl").is_file()
    assert (install / ".venv" / "bin" / "python").is_file()

    monkeypatch.undo()
    assert lu.apply_pending(install, tx_path) is None
    on_disk = json.loads(tx_path.read_text(encoding="utf-8"))
    assert on_disk["state"] == "failed"
    assert on_disk["id"] == prepared["id"]


def test_interrupted_applying_transaction_is_rolled_back_once(tmp_path):
    """强杀留下的 applying 事务在下次启动恢复旧文件，之后不再重复消费。"""
    install = _make_install(tmp_path)
    tx_path, prepared = _prepare(install)
    tx = dict(prepared)
    tx.update({
        "state": "applying", "backup_dir": f"{lu.BACKUP_PREFIX}{prepared['id']}",
        "touched": ["recorder/core.py", "web/index.html"],
        "replaced": ["recorder/core.py", "web/index.html"],
    })
    backup = install / tx["backup_dir"] / "old"
    for relative, content in (
            ("recorder/core.py", "VALUE = 'old'\n"),
            ("web/index.html", "<html>old</html>\n")):
        target = backup / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    (install / "recorder" / "core.py").write_text("VALUE = 'new'\n", encoding="utf-8")
    tx_path.write_text(json.dumps(tx), encoding="utf-8")

    result = lu.apply_pending(install, tx_path)
    assert result["state"] == "failed"
    assert result["rollback_ok"] is True
    assert (install / "recorder" / "core.py").read_text() == "VALUE = 'old'\n"
    assert (install / "web" / "index.html").read_text() == "<html>old</html>\n"
    assert lu.apply_pending(install, tx_path) is None


def test_crash_before_old_file_move_preserves_original(tmp_path):
    """touched 已登记但 moved=false 时，恢复流程不能移走仍在原位的旧文件。"""
    install = _make_install(tmp_path)
    tx_path, prepared = _prepare(install)
    tx = dict(prepared)
    tx.update({
        "state": "applying", "backup_dir": f"{lu.BACKUP_PREFIX}{prepared['id']}",
        "touched": ["recorder/core.py"], "replaced": [],
        "files": {"recorder/core.py": {
            "existed": True, "moved": False, "copied": False}},
    })
    tx_path.write_text(json.dumps(tx), encoding="utf-8")

    result = lu.apply_pending(install, tx_path)

    assert result["state"] == "failed"
    assert (install / "recorder" / "core.py").read_text() == "VALUE = 'old'\n"
    assert not (install / f"{lu.BACKUP_PREFIX}{prepared['id']}" / "rejected").exists()


def test_unrecoverable_rollback_blocks_future_startup(tmp_path, monkeypatch):
    """回滚不完整时保留备份并阻断后续启动，不能运行混合版本或清理现场。"""
    install = _make_install(tmp_path)
    tx_path, prepared = _prepare(install)
    tx = dict(prepared)
    tx.update({
        "state": "applying", "backup_dir": f"{lu.BACKUP_PREFIX}{prepared['id']}",
        "touched": ["recorder/core.py"], "replaced": ["recorder/core.py"],
    })
    tx_path.write_text(json.dumps(tx), encoding="utf-8")
    monkeypatch.setattr(lu, "_rollback_files",
                        lambda *a, **k: ["回滚文件失败 recorder/core.py: denied"])
    with pytest.raises(lu.UpdateRollbackError):
        lu.apply_pending(install, tx_path)
    on_disk = json.loads(tx_path.read_text(encoding="utf-8"))
    assert on_disk["state"] == "rollback_required"
    with pytest.raises(lu.UpdateRollbackError):
        lu.apply_pending(install, tx_path)


def test_runner_failure_rolls_back(tmp_path):
    install = _make_install(tmp_path)
    tx_path, _ = _prepare(install)

    def reject(_: Path):
        raise RuntimeError("compile check failed")

    result = lu.apply_pending(install, tx_path, runner=reject)

    assert result["state"] == "failed"
    assert result["rollback_ok"] is True
    assert (install / "recorder" / "core.py").read_text() == "VALUE = 'old'\n"


def test_prepare_rejects_package_outside_staging_and_duplicate_pending(tmp_path):
    install = _make_install(tmp_path)
    outside = _make_package(tmp_path / "outside-package")
    with pytest.raises(lu.UpdateTransactionError, match="暂存区"):
        lu.prepare(install, outside, VERSION)

    first = _prepare(install)[1]
    same = lu.prepare(install, _stage_package(install), VERSION)
    assert same["id"] == first["id"]
    (install / "config" / "update" / "linux-transaction.json").write_text(
        json.dumps({**first, "version": "8.8.8"}), encoding="utf-8")
    with pytest.raises(lu.UpdateTransactionError, match="其他版本"):
        lu.prepare(install, _stage_package(install), VERSION)


def test_atomic_json_write_leaves_no_partial_file_and_replaces(tmp_path):
    path = tmp_path / "config" / "update" / "tx.json"
    lu._atomic_write_json(path, {"state": "pending", "n": 1})
    lu._atomic_write_json(path, {"state": "failed", "n": 2})

    assert json.loads(path.read_text(encoding="utf-8")) == {
        "state": "failed", "n": 2}
    assert not list(path.parent.glob("*.tmp"))


def test_concurrent_apply_consumes_transaction_once(tmp_path):
    install = _make_install(tmp_path)
    tx_path, _ = _prepare(install)
    barrier = threading.Barrier(6)
    results: list[dict | None] = []
    errors: list[BaseException] = []

    def worker():
        try:
            barrier.wait(timeout=5)
            results.append(lu.apply_pending(install, tx_path))
        except BaseException as exc:  # pragma: no cover - 失败时显示真实异常
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert not errors
    assert sum(item is not None for item in results) == 1
    assert json.loads(tx_path.read_text(encoding="utf-8"))["state"] == "applied"


def test_transaction_lock_excludes_another_process(tmp_path):
    lock_path = tmp_path / "tx.json.lock"
    entered = threading.Event()
    release = threading.Event()

    def hold_lock():
        with lu._transaction_lock(lock_path):
            entered.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert entered.wait(timeout=5)
    env = dict(os.environ)
    root = Path(__file__).resolve().parents[2]
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    code = (
        "import sys; from pathlib import Path; "
        "from recorder import linux_update as u; "
        "p=Path(sys.argv[1]); "
        "f=p.open('a+b'); "
        "import msvcrt; f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)"
        if os.name == "nt" else
        "import sys; from pathlib import Path; "
        "from recorder import linux_update as u; "
        "p=Path(sys.argv[1]); "
        "f=p.open('a+b'); "
        "import fcntl; fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)")
    try:
        result = subprocess.run(
            [sys.executable, "-c", code, str(lock_path)],
            cwd=root, env=env, capture_output=True, text=True, timeout=30)
        assert result.returncode != 0
    finally:
        release.set()
        holder.join(timeout=10)


def test_cli_apply_noop_success_and_failed_rollback_exit_zero(tmp_path):
    install = _make_install(tmp_path)
    env = dict(os.environ)
    root = Path(__file__).resolve().parents[2]
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")

    noop = subprocess.run(
        [sys.executable, "-m", "recorder.linux_update", "apply",
         "--install-dir", str(install)],
        cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert noop.returncode == 0, noop.stderr
    assert json.loads(noop.stdout)["state"] == "noop"

    _prepare(install)
    applied = subprocess.run(
        [sys.executable, "-m", "recorder.linux_update", "apply",
         "--install-dir", str(install)],
        cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert applied.returncode == 0, applied.stderr
    payload = json.loads(applied.stdout)
    assert payload["state"] == "applied"
    assert str(install) not in applied.stdout

    failed_install = _make_install(tmp_path / "failed-case")
    _prepare(failed_install)
    tx_path = lu.default_transaction_path(failed_install)
    data = json.loads(tx_path.read_text(encoding="utf-8"))
    data["package_dir"] = str(tmp_path / "missing-package")
    lu._atomic_write_json(tx_path, data)
    failed = subprocess.run(
        [sys.executable, "-m", "recorder.linux_update", "apply",
         "--install-dir", str(failed_install)],
        cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert failed.returncode == 0, failed.stderr
    assert json.loads(failed.stdout)["state"] == "failed"
    assert json.loads(tx_path.read_text(encoding="utf-8"))["state"] == "failed"


def test_failed_rollback_cannot_be_replaced_by_new_transaction(tmp_path, monkeypatch):
    install = _make_install(tmp_path)
    tx_path, _ = _prepare(install)
    monkeypatch.setattr(lu, "_rollback_files",
                        lambda *a, **k: ["restore failed"])
    monkeypatch.setattr(lu.shutil, "copy2",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("copy")))
    with pytest.raises(lu.UpdateRollbackError):
        lu.apply_pending(install, tx_path)
    on_disk = json.loads(tx_path.read_text(encoding="utf-8"))
    assert on_disk["state"] == "rollback_required"
    with pytest.raises(lu.UpdateTransactionError, match="人工恢复"):
        lu.prepare(install, _stage_package(install), VERSION)


def test_cli_returns_one_when_rollback_impossible(tmp_path, monkeypatch, capsys):
    install = _make_install(tmp_path)
    tx_path, prepared = _prepare(install)

    def broken_rollback(*args, **kwargs):
        return ["restore failed for run.py"]

    monkeypatch.setattr(lu, "_rollback_files", broken_rollback)
    monkeypatch.setattr(lu.shutil, "copy2",
                        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("copy")))
    code = lu.main(["apply", "--install-dir", str(install)])

    assert code == 78
    output = json.loads(capsys.readouterr().out)
    assert output["state"] == "rollback_required"
    assert output["rollback_ok"] is False


def test_cli_systemd_pre_defers_rollback_block_to_main_process(
        tmp_path, monkeypatch, capsys):
    install = _make_install(tmp_path)
    _prepare(install)
    monkeypatch.setattr(lu, "_rollback_files",
                        lambda *a, **k: ["restore failed"])
    monkeypatch.setattr(lu.shutil, "copy2",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("copy")))

    code = lu.main(["apply", "--systemd-pre", "--install-dir", str(install)])

    assert code == 0
    assert json.loads(capsys.readouterr().out)["state"] == "rollback_required"


def test_assist_makes_relative_install_dir_absolute(monkeypatch, tmp_path):
    install = tmp_path / "app"
    install.mkdir()
    args = SimpleNamespace(install_dir="app", wait_pid=123,
                           host="127.0.0.1", port=8787)
    launches = []
    monkeypatch.setattr(lu, "_resolved", lambda value: install)
    monkeypatch.setattr(lu, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(lu, "apply_pending", lambda path: None)

    class FakeProc:
        pass

    def fake_popen(program, **kwargs):
        launches.append((program, kwargs))
        return FakeProc()

    monkeypatch.setattr(lu.subprocess, "Popen", fake_popen)
    code = lu.run_update_assist(args)

    assert code == 0
    assert args.install_dir == str(install)
    program, kwargs = launches[0]
    assert Path(program[1]) == install / "run.py"
    assert kwargs["cwd"] == str(install)


def test_assist_restarts_old_version_after_successful_rollback(monkeypatch, tmp_path):
    install = tmp_path / "app"
    install.mkdir()
    args = SimpleNamespace(install_dir=str(install), wait_pid=123,
                           host="127.0.0.1", port=8787)
    launches = []
    monkeypatch.setattr(lu, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(lu, "apply_pending", lambda path: {
        "state": "failed", "rollback_ok": True})
    monkeypatch.setattr(lu.subprocess, "Popen",
                        lambda program, **kwargs: launches.append(program))

    assert lu.run_update_assist(args) == 0
    assert len(launches) == 1


def test_assist_does_not_start_after_incomplete_rollback(monkeypatch, tmp_path):
    install = tmp_path / "app"
    install.mkdir()
    args = SimpleNamespace(install_dir=str(install), wait_pid=123,
                           host="127.0.0.1", port=8787)
    monkeypatch.setattr(lu, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(lu, "apply_pending", lambda path: {
        "state": "rollback_required", "rollback_ok": False})
    monkeypatch.setattr(lu.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("不能启动混合版本"))

    assert lu.run_update_assist(args) == 1


def test_managed_allowlist_does_not_include_sensitive_names():
    assert "config" not in lu.MANAGED_TOP_LEVEL
    assert "data" not in lu.MANAGED_TOP_LEVEL
    assert ".venv" not in lu.MANAGED_TOP_LEVEL
    assert ".env" not in lu.MANAGED_TOP_LEVEL
    assert "hooks" not in lu.MANAGED_TOP_LEVEL
    assert {"recorder", "server", "web", "fonts"} <= lu.MANAGED_TOP_LEVEL
