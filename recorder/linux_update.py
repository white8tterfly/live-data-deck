"""Linux 受管源码包的安全解包、事务替换和失败回滚。

发布包只允许携带 MANAGED_TOP_LEVEL 中的顶层条目。配置、录制数据、虚拟环境、
环境变量文件以及安装目录里的自定义脚本不在更新范围内。替换采用逐文件备份，
包内没有的旧文件会留在原地，因此 fonts 中额外加入的字体和代码目录中的本机
附加脚本不会被整目录删除。

POSIX 下会保留包内文件的 rwx 权限位，并清除 setuid/setgid 等特殊位；解压目录
本身使用普通目录权限。run.py 不额外添加可执行位，systemd 应通过 Python 解释器
启动它。Windows 仅用于跑隔离单元测试，不把这里的权限结果当成 Linux 实机验证。
"""
from __future__ import annotations

import argparse
import ast
import datetime as _dt
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

MANAGED_TOP_LEVEL = frozenset({
    "recorder",
    "server",
    "web",
    "fonts",
    "packaging",
    "run.py",
    "requirements.txt",
    "LICENSE",
    "NOTICE",
    "README.md",
    "CHANGELOG.md",
    ".ldd-managed-install",
})

REQUIRED_PACKAGE_FILES = (
    "run.py",
    "recorder/__init__.py",
    "web/index.html",
)

DEFAULT_TRANSACTION_NAME = "linux-transaction.json"
DEFAULT_STAGING_DIRNAME = "_update_staging"
_EXTRA_STAGING_DIRNAMES = ("_update_staging_linux",)
BACKUP_PREFIX = "_update_backup_linux_"

DEFAULT_MAX_TOTAL_SIZE = 512 * 1024 * 1024
DEFAULT_MAX_FILE_SIZE = 128 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 20_000
_COPY_CHUNK_SIZE = 1024 * 1024
_VERSION_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.-]+)?)$")

_PROTECTED_TOP_LEVEL = frozenset({"config", "data", ".venv", ".env", "hooks"})
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


class LinuxUpdateError(RuntimeError):
    """更新包、事务或文件替换不满足安全条件。"""


class UpdatePackageError(LinuxUpdateError):
    """ZIP 结构、路径、条目类型或大小校验失败。"""


class UpdateTransactionError(LinuxUpdateError):
    """事务内容或状态文件无法安全读写。"""


class UpdateRollbackError(LinuxUpdateError):
    """替换失败后仍有旧文件未能恢复，需要人工处理。"""

    def __init__(self, message: str, transaction: dict | None = None):
        super().__init__(message)
        self.transaction = transaction or {}


def default_transaction_path(install_dir: str | os.PathLike[str]) -> Path:
    """返回安装目录内的默认事务路径 config/update/linux-transaction.json。"""
    return Path(install_dir) / "config" / "update" / DEFAULT_TRANSACTION_NAME


def staging_dir(install_dir: str | os.PathLike[str]) -> Path:
    """返回默认更新暂存目录；它与安装目录位于同一文件系统。"""
    return Path(install_dir) / DEFAULT_STAGING_DIRNAME


def _resolved(path: str | os.PathLike[str]) -> Path:
    return Path(path).resolve(strict=False)


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _within_staging(package_dir: Path, install_dir: Path) -> bool:
    roots = [
        install_dir / DEFAULT_STAGING_DIRNAME,
        install_dir / "config" / "update",
    ]
    roots.extend(install_dir / name for name in _EXTRA_STAGING_DIRNAMES)
    for root in roots:
        # 暂存区祖先若是符号链接，resolve 后可能指向安装目录之外，不能仅凭
        # resolved 路径的前缀把它误认成安装目录内部。
        current = install_dir
        has_symlink = False
        for part in root.relative_to(install_dir).parts:
            current = current / part
            if current.is_symlink():
                has_symlink = True
                break
        if not has_symlink and _is_relative_to(
                package_dir, root.resolve(strict=False)):
            return True
    return False


def _normalize_version(value: object) -> str:
    text = str(value or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    if not text or not _VERSION_RE.match(text):
        raise LinuxUpdateError(f"版本号格式无效：{text!r}")
    return text


def _read_declared_version(init_file: Path) -> str:
    """只解析 recorder/__init__.py 的顶层字面量赋值，不导入新代码。"""
    try:
        source = init_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LinuxUpdateError(f"无法读取版本文件：{init_file.name}") from exc
    try:
        tree = ast.parse(source, filename=str(init_file))
    except SyntaxError as exc:
        raise LinuxUpdateError("版本文件存在 Python 语法错误") from exc

    values = []
    for node in tree.body:
        targets = []
        value_node = None
        if isinstance(node, ast.Assign):
            targets = node.targets
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value_node = node.value
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "__version__":
                try:
                    value = ast.literal_eval(value_node)
                except (ValueError, TypeError) as exc:
                    raise LinuxUpdateError("__version__ 必须是字符串字面量") from exc
                if not isinstance(value, str):
                    raise LinuxUpdateError("__version__ 必须是字符串")
                values.append(value.strip())
    if len(values) != 1:
        raise LinuxUpdateError("版本文件必须且只能定义一次 __version__")
    return values[0]


def verify_staged_version(package_dir: str | os.PathLike[str],
                          expected_version: str) -> str:
    """核对暂存包版本，成功时返回包内版本字符串。

    expected_version 可带一个 v/V 前缀；其余部分必须与 __version__ 完全一致。
    文件缺失、语法错误、重复定义或版本不同都会抛出 LinuxUpdateError。
    """
    root = _resolved(package_dir)
    version_dir = root / "recorder"
    init_file = version_dir / "__init__.py"
    if (version_dir.is_symlink() or init_file.is_symlink()
            or not init_file.is_file()):
        raise LinuxUpdateError("暂存包缺少普通文件 recorder/__init__.py")
    actual = _read_declared_version(init_file)
    expected = _normalize_version(expected_version)
    if actual != expected:
        raise LinuxUpdateError(
            f"暂存包版本不一致：包内 {actual!r}，期望 {expected!r}")
    return actual


@dataclass(frozen=True)
class _PackageFile:
    relative: str
    absolute: Path
    size: int


def _scan_package_tree(package_dir: Path, *,
                       max_total_size: int = DEFAULT_MAX_TOTAL_SIZE,
                       max_file_size: int = DEFAULT_MAX_FILE_SIZE,
                       max_entries: int = DEFAULT_MAX_ENTRIES) -> list[_PackageFile]:
    """遍历已解压目录，拒绝符号链接、特殊文件和 allowlist 外条目。"""
    if package_dir.is_symlink() or not package_dir.is_dir():
        raise UpdatePackageError("暂存包目录无效")

    files: list[_PackageFile] = []
    seen: set[str] = set()
    total = 0
    entry_count = 0

    def walk(folder: Path, parts: tuple[str, ...]) -> None:
        nonlocal total, entry_count
        try:
            entries = list(os.scandir(folder))
        except OSError as exc:
            raise UpdatePackageError(f"无法读取暂存包目录：{folder.name}") from exc
        for entry in entries:
            entry_count += 1
            if entry_count > max_entries:
                raise UpdatePackageError("暂存包条目数量超过限制")
            path = Path(entry.path)
            rel_parts = parts + (entry.name,)
            rel = "/".join(rel_parts)
            if not rel_parts or rel_parts[0] not in MANAGED_TOP_LEVEL:
                raise UpdatePackageError(f"暂存包包含非受管顶层：{rel}")
            key = rel.casefold()
            if key in seen:
                raise UpdatePackageError(f"暂存包存在重复路径：{rel}")
            seen.add(key)
            try:
                if entry.is_symlink():
                    raise UpdatePackageError(f"暂存包不允许符号链接：{rel}")
                if entry.is_dir(follow_symlinks=False):
                    walk(path, rel_parts)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise UpdatePackageError(f"暂存包包含非普通文件：{rel}")
                stat_result = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise UpdatePackageError(f"无法检查暂存包条目：{rel}") from exc
            if stat_result.st_nlink > 1:
                raise UpdatePackageError(f"暂存包不允许硬链接：{rel}")
            if not stat.S_ISREG(stat_result.st_mode):
                raise UpdatePackageError(f"暂存包包含非普通文件：{rel}")
            size = int(stat_result.st_size)
            if size > max_file_size:
                raise UpdatePackageError(f"暂存包单文件过大：{rel}")
            total += size
            if total > max_total_size:
                raise UpdatePackageError("暂存包总大小超过限制")
            files.append(_PackageFile(rel, path, size))

    walk(package_dir, ())
    by_name = {item.relative: item for item in files}
    for required in REQUIRED_PACKAGE_FILES:
        if required not in by_name:
            raise UpdatePackageError(f"暂存包缺少必需文件：{required}")
    files.sort(key=lambda item: item.relative)
    return files


def validate_package_dir(package_dir: str | os.PathLike[str]) -> Path:
    """检查已解压包的结构，返回解析后的包根目录。

    包根必须直接包含 run.py、recorder/__init__.py 和 web/index.html；目录内
    不能有符号链接、硬链接、特殊文件或 allowlist 外顶层。
    """
    root = _resolved(package_dir)
    _scan_package_tree(root)
    return root


def _split_zip_path(info: zipfile.ZipInfo) -> tuple[str, ...]:
    name = info.filename
    if not isinstance(name, str) or not name:
        raise UpdatePackageError("ZIP 包含空文件名")
    if "\\" in name or "\x00" in name:
        raise UpdatePackageError(f"ZIP 路径包含非法字符：{name!r}")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise UpdatePackageError(f"ZIP 包含绝对路径：{name}")
    if "//" in name:
        raise UpdatePackageError(f"ZIP 包含空路径段：{name}")
    trimmed = name[:-1] if name.endswith("/") else name
    if not trimmed:
        raise UpdatePackageError("ZIP 根目录条目无效")
    raw_parts = trimmed.split("/")
    for part in raw_parts:
        if part in ("", ".."):
            raise UpdatePackageError(f"ZIP 包含路径穿越或空路径段：{name}")
        if part == ".":
            continue
        if ":" in part or any(ord(char) < 32 for char in part):
            raise UpdatePackageError(f"ZIP 包含不安全文件名字符：{name}")
        if part.endswith((" ", ".")):
            raise UpdatePackageError(f"ZIP 文件名不能以空格或句点结尾：{name}")
    return tuple(part for part in raw_parts if part != ".")


def _zip_entry_is_dir(info: zipfile.ZipInfo) -> bool:
    return info.is_dir() or bool(info.external_attr & 0x10)


def _validate_zip_entries(zf: zipfile.ZipFile, max_total_size: int,
                          max_file_size: int,
                          max_entries: int) -> list[tuple[zipfile.ZipInfo, str, bool, int]]:
    """在写出任何条目前检查完整目录、类型、大小和包结构。"""
    infos = zf.infolist()
    if not infos:
        raise UpdatePackageError("ZIP 是空包")
    if len(infos) > max_entries:
        raise UpdatePackageError("ZIP 条目数量超过限制")

    parsed: list[tuple[zipfile.ZipInfo, tuple[str, ...], bool]] = []
    for info in infos:
        parts = _split_zip_path(info)
        is_dir = _zip_entry_is_dir(info)
        mode = (info.external_attr >> 16) & 0xFFFF
        file_type = stat.S_IFMT(mode)
        if info.flag_bits & 0x1:
            raise UpdatePackageError(f"加密 ZIP 条目不受支持：{info.filename}")
        # 某些打包工具在非 Unix created-by 字段里也保留 mode；只要存在类型位
        # 就检查，不能只信任 create_system == 3。
        allowed = {0, stat.S_IFREG, stat.S_IFDIR}
        if file_type not in allowed:
            raise UpdatePackageError(
                f"ZIP 包含符号链接、设备、FIFO 或其他特殊文件：{info.filename}")
        if is_dir and file_type not in (0, stat.S_IFDIR):
            raise UpdatePackageError(f"ZIP 目录条目类型无效：{info.filename}")
        if not is_dir and file_type == stat.S_IFDIR:
            raise UpdatePackageError(f"ZIP 文件条目类型无效：{info.filename}")
        if not is_dir and info.file_size < 0:
            raise UpdatePackageError(f"ZIP 条目大小无效：{info.filename}")
        parsed.append((info, parts, is_dir))

    # 只有所有条目都位于同一个顶层目录时才剥离它。即使目录名恰好叫 recorder，
    # 只要它实际包着 run.py 和其余发布目录，也按包装目录处理。
    top_names = {parts[0] for _, parts, _ in parsed}
    wrapper = None
    if len(top_names) == 1:
        top = next(iter(top_names))
        top_is_file = any(len(parts) == 1 and not is_dir
                          for _, parts, is_dir in parsed)
        if not top_is_file:
            if top.casefold() in {name.casefold() for name in _PROTECTED_TOP_LEVEL}:
                raise UpdatePackageError(f"ZIP 外层目录名不允许为 {top}")
            wrapper = top

    entries: list[tuple[zipfile.ZipInfo, str, bool, int]] = []
    files: dict[str, str] = {}
    directories: set[str] = set()
    total_size = 0

    for info, parts, is_dir in parsed:
        relative_parts = parts[1:] if wrapper else parts
        if not relative_parts:
            continue
        if relative_parts[0] not in MANAGED_TOP_LEVEL:
            raise UpdatePackageError(
                f"ZIP 顶层不在 allowlist：{relative_parts[0]}")
        relative = "/".join(relative_parts)
        key = relative.casefold()
        unix_mode = (info.external_attr >> 16) & 0o7777
        entries.append((info, relative, is_dir, unix_mode))
        if is_dir:
            directories.add(key)
        else:
            if key in files:
                raise UpdatePackageError(f"ZIP 包含重复文件：{relative}")
            files[key] = relative
            total_size += info.file_size
            if info.file_size > max_file_size:
                raise UpdatePackageError(f"ZIP 单文件超过大小限制：{relative}")
        for index in range(1, len(relative_parts)):
            directories.add("/".join(relative_parts[:index]).casefold())

    for key, relative in files.items():
        if key in directories:
            raise UpdatePackageError(f"ZIP 文件与目录冲突：{relative}")
        parents = relative.split("/")[:-1]
        for index in range(1, len(parents) + 1):
            parent = "/".join(parents[:index]).casefold()
            if parent in files:
                raise UpdatePackageError(f"ZIP 路径与父文件冲突：{relative}")

    if total_size > max_total_size:
        raise UpdatePackageError("ZIP 解压总大小超过限制")
    actual_files = set(files.values())
    for required in REQUIRED_PACKAGE_FILES:
        if required not in actual_files:
            raise UpdatePackageError(f"ZIP 缺少必需文件：{required}")
    return entries


def _copy_zip_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo,
                     target: Path, max_total_size: int,
                     total_written: int) -> int:
    """流式写出单个条目，按实际字节数再次限制 zip bomb。"""
    written = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        source = zf.open(info, "r")
    except (RuntimeError, NotImplementedError) as exc:
        raise UpdatePackageError(f"无法解压条目：{info.filename}") from exc
    with source, target.open("xb") as output:
        while True:
            chunk = source.read(_COPY_CHUNK_SIZE)
            if not chunk:
                break
            written += len(chunk)
            total_written += len(chunk)
            if written > info.file_size or total_written > max_total_size:
                raise UpdatePackageError("ZIP 实际解压数据超过声明或大小限制")
            output.write(chunk)
    if written != info.file_size:
        raise UpdatePackageError(f"ZIP 条目长度校验失败：{info.filename}")
    return total_written


def _remove_extraction_temp(path: Path) -> None:
    """清理临时目录；Windows 只读文件先恢复写权限。"""
    if not path.exists():
        return

    def on_error(function, target, exc_info):
        try:
            os.chmod(target, stat.S_IWRITE)
            function(target)
        except OSError:
            pass

    shutil.rmtree(path, onerror=on_error)


def extract_package(zip_path: str | os.PathLike[str],
                    dest: str | os.PathLike[str],
                    *,
                    max_total_size: int = DEFAULT_MAX_TOTAL_SIZE,
                    max_file_size: int = DEFAULT_MAX_FILE_SIZE,
                    max_entries: int = DEFAULT_MAX_ENTRIES) -> Path:
    """安全解压 Linux 发布包并返回规范化的包根目录。

    dest 必须不存在或是空目录。ZIP 的全部元数据先校验，文件只写入 dest 同盘
    的临时目录，结构和实际字节检查通过后才改名为 dest。唯一的外层包装目录会
    被剥离，因此返回目录直接包含 run.py、recorder/ 和 web/。

    大小限制包含声明值和实际解压值，单位为字节。加密条目、绝对路径、反斜杠、
    ``..``、链接和特殊文件、重复/冲突路径以及 allowlist 外顶层都会被拒绝。
    """
    archive = Path(zip_path)
    destination = _resolved(dest)
    if max_total_size <= 0 or max_file_size <= 0 or max_entries <= 0:
        raise ValueError("ZIP 大小与条目限制必须为正数")

    try:
        with zipfile.ZipFile(archive, "r") as zf:
            entries = _validate_zip_entries(
                zf, max_total_size, max_file_size, max_entries)
    except zipfile.BadZipFile as exc:
        raise UpdatePackageError("文件不是有效的 ZIP 发布包") from exc

    if destination.is_symlink():
        raise UpdatePackageError("解压目标不能是符号链接")
    if destination.exists():
        if not destination.is_dir():
            raise UpdatePackageError("解压目标已存在且不是目录")
        try:
            if any(destination.iterdir()):
                raise UpdatePackageError("解压目标目录必须为空")
        except OSError as exc:
            raise UpdatePackageError("无法检查解压目标目录") from exc

    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_root = Path(tempfile.mkdtemp(
        prefix=f".{destination.name}.extract-", dir=destination.parent))
    package_root = temp_root / "package"
    package_root.mkdir()
    total_written = 0
    try:
        with zipfile.ZipFile(archive, "r") as zf:
            for info, relative, is_dir, unix_mode in entries:
                if is_dir:
                    continue
                target = package_root.joinpath(*relative.split("/"))
                total_written = _copy_zip_member(
                    zf, info, target, max_total_size, total_written)
                if os.name == "posix" and unix_mode & 0o777:
                    os.chmod(target, unix_mode & 0o777)
        _scan_package_tree(
            package_root, max_total_size=max_total_size,
            max_file_size=max_file_size, max_entries=max_entries)
        if destination.exists():
            destination.rmdir()
        os.replace(package_root, destination)
    except zipfile.BadZipFile as exc:
        raise UpdatePackageError("ZIP 数据损坏或 CRC 校验失败") from exc
    except (RuntimeError, NotImplementedError) as exc:
        raise UpdatePackageError("ZIP 使用了不受支持的压缩或加密方式") from exc
    except OSError as exc:
        raise UpdatePackageError(f"解压或整理发布包失败：{_error_text(exc)}") from exc
    finally:
        _remove_extraction_temp(temp_root)
    return destination


def _transaction_path(install_dir: Path,
                      transaction_path: str | os.PathLike[str] | None) -> Path:
    if transaction_path is None:
        return default_transaction_path(install_dir)
    path = Path(transaction_path)
    if not path.is_absolute():
        path = install_dir / path
    return _resolved(path)


def _check_transaction_path(install_dir: Path, path: Path) -> None:
    """防止调用者把事务 JSON 直接指向受管代码或其他受保护文件。"""
    if not _is_relative_to(path, install_dir):
        return
    try:
        relative = path.relative_to(install_dir)
    except ValueError:
        return
    parts = relative.parts
    if not parts:
        raise UpdateTransactionError("事务路径不能是安装目录")
    top = parts[0]
    if top in MANAGED_TOP_LEVEL or top in _PROTECTED_TOP_LEVEL:
        if top == "config" and len(parts) >= 3 and parts[1] == "update":
            return
        raise UpdateTransactionError(f"事务路径不能指向 {top}")


def _atomic_write_json(path: Path, data: dict) -> None:
    """同目录临时文件 + fsync + os.replace，避免留下半个事务 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(data, output, ensure_ascii=False, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        if os.name == "posix":
            os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise


def _read_transaction(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise UpdateTransactionError("事务文件无法读取或不是有效 JSON") from exc
    if not isinstance(value, dict):
        raise UpdateTransactionError("事务文件根节点必须是对象")
    return value


@contextmanager
def _transaction_lock(path: Path) -> Iterator[None]:
    """串行化同一事务路径的线程和进程；进程退出时由系统释放文件锁。"""
    key = str(path.resolve(strict=False))
    with _THREAD_LOCKS_GUARD:
        thread_lock = _THREAD_LOCKS.setdefault(key, threading.Lock())
    with thread_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            raise UpdateTransactionError("事务锁文件不能是符号链接")
        with path.open("a+b") as handle:
            if os.name == "nt":
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.05)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _new_transaction_id() -> str:
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}-{secrets.token_hex(4)}"


def prepare(install_dir: str | os.PathLike[str],
            package_dir: str | os.PathLike[str],
            expected_version: str,
            *,
            transaction_path: str | os.PathLike[str] | None = None) -> dict:
    """校验暂存包并原子写入 pending 事务，返回事务内容。

    package_dir 必须等于或位于 install_dir/_update_staging（也兼容
    _update_staging_linux），且通过结构、链接和版本检查。已有 pending 事务时
    拒绝直接覆盖；applied/failed 记录可以被新事务替换。
    """
    install = _resolved(install_dir)
    if not install.is_dir():
        raise UpdateTransactionError("安装目录不存在")
    raw_package = Path(package_dir)
    if not raw_package.is_absolute():
        raw_package = install / raw_package
    package = validate_package_dir(raw_package)
    if not _within_staging(package, install):
        raise UpdateTransactionError("package_dir 必须位于安装目录的更新暂存区")
    version = verify_staged_version(package, expected_version)
    tx_path = _transaction_path(install, transaction_path)
    _check_transaction_path(install, tx_path)

    transaction = {
        "id": _new_transaction_id(),
        "version": version,
        "package_dir": str(package),
        "install_dir": str(install),
        "state": "pending",
        "created_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "error": None,
        "backup_dir": None,
        "replaced": [],
        "rollback_ok": None,
    }
    with _transaction_lock(tx_path.with_name(tx_path.name + ".lock")):
        existing = _read_transaction(tx_path)
        if existing and (existing.get("state") == "rollback_required"
                         or existing.get("rollback_ok") is False):
            raise UpdateTransactionError(
                "上次更新需要人工恢复，已拒绝准备新事务；请先处理 config/update/linux-transaction.json")
        if existing and existing.get("state") == "applying":
            raise UpdateTransactionError("存在未完成的更新事务，请先重启服务触发恢复")
        if existing and existing.get("state") == "pending":
            same_package = str(existing.get("package_dir") or "") == str(package)
            same_version = str(existing.get("version") or "") == version
            if same_package and same_version:
                return dict(existing)
            raise UpdateTransactionError("已有其他版本的 pending 更新事务，请先完成或处理")
        _atomic_write_json(tx_path, transaction)
    return dict(transaction)


def _error_text(exc: BaseException) -> str:
    message = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


def _validate_transaction_identity(transaction: dict, install: Path) -> str:
    tx_id = str(transaction.get("id") or "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", tx_id):
        raise UpdateTransactionError("事务 id 无效")
    recorded_install = transaction.get("install_dir")
    if not recorded_install or _resolved(recorded_install) != install:
        raise UpdateTransactionError("事务缺少匹配的 install_dir")
    version = _normalize_version(transaction.get("version"))
    if transaction.get("version") != version:
        transaction["version"] = version
    return version


def _resolve_transaction_package(transaction: dict, install: Path) -> Path:
    raw = transaction.get("package_dir")
    if not raw:
        raise UpdateTransactionError("事务缺少 package_dir")
    package = Path(str(raw))
    if not package.is_absolute():
        package = install / package
    package = package.resolve(strict=False)
    if not _within_staging(package, install):
        raise UpdateTransactionError("事务包不在更新暂存区内")
    return validate_package_dir(package)


def _check_existing_targets(install: Path, files: list[_PackageFile]) -> None:
    """改动前确认目标父目录没有符号链接，文件/目录类型也不冲突。"""
    for item in files:
        relative_parts = item.relative.split("/")
        current = install
        for part in relative_parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise UpdateTransactionError(f"目标父目录是符号链接：{item.relative}")
            if current.exists() and not current.is_dir():
                raise UpdateTransactionError(f"目标父路径不是目录：{item.relative}")
        target = install.joinpath(*relative_parts)
        if target.is_symlink():
            raise UpdateTransactionError(f"目标文件不能是符号链接：{item.relative}")
        if target.exists() and not target.is_file():
            raise UpdateTransactionError(f"目标路径与包内文件类型冲突：{item.relative}")


def _move_aside(path: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.replace(path, destination)


def _rollback_files(install: Path, backup: Path, touched: list[str],
                    old_moves: list[str], progress: dict | None = None) -> list[str]:
    """逆序恢复旧文件；原先不存在的新文件移到 backup/rejected。

    进度表中的 moved 才表示旧文件已离开安装目录。只有 existed 而没有 moved
    时，旧文件可能仍在原位，必须原样保留，不能把它当新文件移走。
    """
    errors: list[str] = []
    old_set = set(old_moves)
    records = progress or {}
    for relative in reversed(touched):
        target = install.joinpath(*relative.split("/"))
        old_path = backup / "old" / relative
        has_old = old_path.exists() or old_path.is_symlink()
        record = records.get(relative) if isinstance(records, dict) else None
        existed = bool(record.get("existed")) if isinstance(record, dict) else (
            relative in old_set)
        moved = bool(record.get("moved")) if isinstance(record, dict) else (
            relative in old_set)
        try:
            # 未确认移动且备份不存在：旧文件应仍在原位，完全不碰。
            if existed and not moved and not has_old:
                continue
            # 已恢复过或旧文件已不在备份：避免重复移动目标。
            if moved and not has_old:
                continue
            if not target.exists() and not target.is_symlink():
                if has_old:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(old_path, target)
                continue
            rejected = backup / "rejected" / relative
            rejected.parent.mkdir(parents=True, exist_ok=True)
            if rejected.exists() or rejected.is_symlink():
                rejected = rejected.with_name(rejected.name + ".rollback")
            _move_aside(target, rejected)
            if has_old:
                os.replace(old_path, target)
        except Exception as exc:
            errors.append(f"回滚文件失败 {relative}: {_error_text(exc)}")
    return errors


def _mark_failed(tx_path: Path, transaction: dict, error: str,
                 rollback_ok: bool) -> None:
    transaction["state"] = "failed"
    transaction["error"] = error[:4000]
    transaction["rollback_ok"] = rollback_ok
    transaction["failed_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
    _atomic_write_json(tx_path, transaction)


def _default_preflight(install: Path) -> bool:
    """替换后先编译全部源码，再检查当前解释器的依赖；不主动联网升级。"""
    result = subprocess.run(
        [sys.executable, "-m", "compileall", "-q", "recorder", "server", "run.py"],
        cwd=install, capture_output=True, text=True, timeout=180, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-1000:]
        raise UpdateTransactionError(f"新版本语法编译失败：{detail}")
    if (install / "server" / "app.py").is_file() and (
            install / "recorder" / "config.py").is_file():
        smoke = subprocess.run(
            [sys.executable, "-c",
             "import recorder.config; import server.app"],
            cwd=install, capture_output=True, text=True, timeout=120, check=False)
        if smoke.returncode != 0:
            detail = (smoke.stderr or smoke.stdout or "").strip()[-1000:]
            raise UpdateTransactionError(f"新版本模块导入检查失败：{detail}")
    # 只有虚拟环境才检查依赖，避免把开发机全局环境的无关冲突算到更新头上。
    if sys.prefix != sys.base_prefix:
        check = subprocess.run(
            [sys.executable, "-m", "pip", "check"], cwd=install,
            capture_output=True, text=True, timeout=120, check=False)
        if check.returncode != 0:
            detail = (check.stderr or check.stdout or "").strip()[-1000:]
            raise UpdateTransactionError(
                "新版本依赖不完整，请在虚拟环境执行 "
                "python -m pip install -r requirements.txt：" + detail)
    return True


def _apply_pending_locked(install: Path, tx_path: Path,
                          transaction: dict,
                          runner: Callable[[Path], object] | None) -> dict:
    # 这些检查不改动安装目录，失败时直接消费事务，避免每次启动重复处理坏包。
    backup: Path | None = None
    try:
        version = _validate_transaction_identity(transaction, install)
        package = _resolve_transaction_package(transaction, install)
        verify_staged_version(package, version)
        files = _scan_package_tree(package)
        _check_existing_targets(install, files)
        tx_id = transaction["id"]
        backup = install / f"{BACKUP_PREFIX}{tx_id}"
        if backup.exists() or backup.is_symlink():
            raise UpdateTransactionError("本次事务的备份目录已存在，拒绝覆盖")
    except Exception as exc:
        error = _error_text(exc)
        transaction["state"] = "failed"
        transaction["error"] = error[:4000]
        transaction["rollback_ok"] = True
        try:
            _mark_failed(tx_path, transaction, error, True)
        except Exception as write_exc:
            # 尚未移动任何受管文件，不能按“无法回滚”阻断 systemd。事务仍为
            # pending 时下次启动会再次预检，这是状态文件不可写时的显式例外。
            transaction["error"] = (
                error + "；failed 状态写入失败：" + _error_text(write_exc))[:4000]
            logger.error("更新预检失败，且 failed 事务写入失败：%s",
                         _error_text(write_exc))
        return transaction

    transaction["state"] = "applying"
    transaction["backup_dir"] = backup.name
    transaction["touched"] = []
    transaction["replaced"] = []
    transaction["files"] = {}
    transaction["error"] = None
    transaction["rollback_ok"] = None
    _atomic_write_json(tx_path, transaction)

    old_moves: list[str] = []
    touched: list[str] = []
    try:
        backup.mkdir(parents=False, exist_ok=False)
        if os.name == "posix":
            os.chmod(backup, 0o700)
        for item in files:
            relative = item.relative
            target = install.joinpath(*relative.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            existed = target.exists() or target.is_symlink()
            old_path = backup / "old" / relative
            if existed:
                old_path.parent.mkdir(parents=True, exist_ok=True)
            touched.append(relative)
            transaction["touched"] = list(touched)
            transaction["files"][relative] = {
                "existed": existed, "moved": False, "copied": False}
            _atomic_write_json(tx_path, transaction)
            if existed:
                os.replace(target, old_path)
                old_moves.append(relative)
                transaction["replaced"] = list(old_moves)
                transaction["files"][relative]["moved"] = True
                _atomic_write_json(tx_path, transaction)
            shutil.copy2(item.absolute, target)
            transaction["files"][relative]["copied"] = True
            _atomic_write_json(tx_path, transaction)
            if os.name == "posix":
                mode = stat.S_IMODE(target.stat(follow_symlinks=False).st_mode)
                os.chmod(target, mode & 0o777)

        installed_version = _read_declared_version(
            install / "recorder" / "__init__.py")
        if installed_version != version:
            raise UpdateTransactionError(
                f"替换后的版本校验失败：{installed_version!r} != {version!r}")
        check_runner = _default_preflight if runner is None else runner
        if not callable(check_runner):
            raise TypeError("runner 必须可调用")
        if check_runner(install) is False:
            raise UpdateTransactionError("更新后的启动前检查返回 False")

        transaction["state"] = "applied"
        transaction["error"] = None
        transaction["rollback_ok"] = True
        transaction["applied_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
        transaction["replaced"] = old_moves
        _atomic_write_json(tx_path, transaction)
        return dict(transaction)
    except BaseException as exc:
        original = _error_text(exc)
        rollback_errors = _rollback_files(
            install, backup, touched, old_moves, transaction.get("files"))
        rollback_ok = not rollback_errors
        if rollback_errors:
            original += "；回滚错误：" + " | ".join(rollback_errors)
        transaction["replaced"] = old_moves
        transaction["state"] = "failed" if rollback_ok else "rollback_required"
        transaction["error"] = original[:4000]
        transaction["rollback_ok"] = rollback_ok
        try:
            if rollback_ok:
                _mark_failed(tx_path, transaction, original, True)
            else:
                _atomic_write_json(tx_path, transaction)
        except Exception as write_exc:
            transaction["state"] = "failed" if rollback_ok else "rollback_required"
            transaction["error"] = (
                original + "；事务状态写入失败：" + _error_text(write_exc))[:4000]
            if rollback_ok:
                logger.error("更新已回滚，但 failed 事务写入失败：%s",
                             _error_text(write_exc))
                return dict(transaction)
            raise UpdateRollbackError(
                "更新失败且 rollback_required 状态写入失败：" + _error_text(write_exc),
                transaction) from exc
        if rollback_errors:
            raise UpdateRollbackError(
                "更新失败后无法完整回滚，需要人工恢复：" + original,
                transaction) from exc
        if isinstance(exc, Exception):
            return dict(transaction)
        raise


def _recover_interrupted(install: Path, tx_path: Path,
                         transaction: dict) -> dict:
    """崩溃留下的 applying 事务按持久化清单逆序回滚。"""
    tx_id = str(transaction.get("id") or "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", tx_id):
        raise UpdateRollbackError("中断事务 id 无效，拒绝继续启动", transaction)
    backup = install / f"{BACKUP_PREFIX}{tx_id}"
    touched = [str(x) for x in transaction.get("touched") or []]
    old_moves = [str(x) for x in transaction.get("replaced") or []]
    errors = _rollback_files(
        install, backup, touched, old_moves, transaction.get("files"))
    if errors:
        transaction["state"] = "rollback_required"
        transaction["rollback_ok"] = False
        transaction["error"] = "；".join(errors)[:4000]
        try:
            _atomic_write_json(tx_path, transaction)
        except Exception:
            pass
        raise UpdateRollbackError(
            "检测到未完成更新且无法完整回滚，请人工恢复备份："
            + "；".join(errors), transaction)
    transaction["state"] = "failed"
    transaction["rollback_ok"] = True
    transaction["error"] = "更新进程中断，已恢复旧版本"
    _atomic_write_json(tx_path, transaction)
    return dict(transaction)


def apply_pending(install_dir: str | os.PathLike[str],
                  transaction_path: str | os.PathLike[str] | None = None,
                  runner: Callable[[Path], object] | None = None) -> dict | None:
    """消费一个 pending 事务；没有事务或状态不是 pending 时返回 None。

    runner 在文件复制和版本复查后调用，接收安装目录；返回 False 或抛异常都会
    触发回滚。普通复制/检查失败在恢复旧文件后写入 failed 并返回事务，之后不会
    再次消费。备份与暂存包在成功或失败后都保留。回滚无法完成时抛出
    UpdateRollbackError，调用方应按严重故障处理。
    """
    install = _resolved(install_dir)
    if not install.is_dir():
        raise UpdateTransactionError("安装目录不存在")
    tx_path = _transaction_path(install, transaction_path)
    _check_transaction_path(install, tx_path)
    lock_path = tx_path.with_name(tx_path.name + ".lock")
    with _transaction_lock(lock_path):
        try:
            transaction = _read_transaction(tx_path)
        except UpdateTransactionError as exc:
            logger.warning("忽略无法读取的 Linux 更新事务：%s", exc)
            return None
        if transaction is None:
            return None
        state = transaction.get("state")
        if state == "applying":
            return _recover_interrupted(install, tx_path, transaction)
        if state == "rollback_required" or transaction.get("rollback_ok") is False:
            raise UpdateRollbackError(
                "上次更新未能完整回滚，已阻止启动混合版本；请按事务中的备份路径人工恢复",
                transaction)
        if state != "pending":
            return None
        return _apply_pending_locked(install, tx_path, transaction, runner)


def _public_result(transaction: dict | None, install: Path,
                   state: str | None = None) -> dict:
    data = transaction or {}
    error = str(data.get("error") or "")
    if error:
        error = error.replace(str(install), "<install>")
        error = error.replace(str(Path.home()), "<home>")
        error = re.sub(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@",
                       r"\1<redacted>@", error)
        error = re.sub(
            r"(?i)\b(SESSDATA|LLM[_A-Z0-9]*KEY|API[_-]?KEY|TOKEN|"
            r"PASSWORD|PASSWD|SECRET)([\"']?\s*[:=]\s*)([\"']?)[^\s,;\"']+",
            r"\1\2\3<redacted>", error)
    return {
        "state": state or data.get("state") or "unknown",
        "id": data.get("id"),
        "version": data.get("version"),
        "rollback_ok": data.get("rollback_ok"),
        "error": error[:1000] or None,
        "backup_dir": data.get("backup_dir"),
    }


def _pid_alive(pid: int) -> bool:
    """检查旧服务是否已退出；PID 无效或无权限时不继续替换。"""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run_update_assist(args) -> int:
    """等旧进程退出后应用事务并启动新服务，供直接命令行部署使用。"""
    args.install_dir = str(_resolved(args.install_dir))
    deadline = time.monotonic() + 180
    while _pid_alive(args.wait_pid) and time.monotonic() < deadline:
        time.sleep(0.4)
    if _pid_alive(args.wait_pid):
        print("更新取消：等待旧服务退出超时", file=sys.stderr)
        return 1
    try:
        result = apply_pending(args.install_dir)
    except Exception as exc:
        print(f"更新替换失败：{_error_text(exc)}", file=sys.stderr)
        return 1
    if result is not None and result.get("state") == "failed":
        if result.get("rollback_ok") is False:
            print("更新回滚不完整，停止自动重启，请先人工处理事务", file=sys.stderr)
            return 1
        print("更新失败已回滚，重新启动旧版本", file=sys.stderr)
    elif result is not None and result.get("state") != "applied":
        print("更新未完成，停止自动重启，请检查更新事务", file=sys.stderr)
        return 1
    program = [sys.executable, str(Path(args.install_dir) / "run.py"),
               "--host", args.host, "--port", str(args.port),
               "--no-browser", "--no-startup-window"]
    try:
        log_dir = Path(args.install_dir) / "config" / "update"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_handle = (log_dir / "assistant.log").open("ab")
        try:
            subprocess.Popen(program, cwd=str(args.install_dir), close_fds=True,
                             start_new_session=True,
                             stdin=subprocess.DEVNULL,
                             stdout=log_handle,
                             stderr=subprocess.STDOUT)
        finally:
            log_handle.close()
    except OSError as exc:
        print(f"新版本启动失败：{exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """systemd ExecStartPre 入口：成功、无事务和已回滚失败均返回 0。"""
    parser = argparse.ArgumentParser(
        prog="python -m recorder.linux_update",
        description="在服务启动前应用一次 Linux 受管源码更新事务")
    subparsers = parser.add_subparsers(dest="command", required=True)
    apply_parser = subparsers.add_parser("apply", help="应用 pending 事务")
    apply_parser.add_argument("--install-dir", required=True,
                              help="Live Data Deck 安装目录")
    apply_parser.add_argument("--transaction-path", default=None,
                              help="覆盖默认 config/update/linux-transaction.json")
    apply_parser.add_argument("--systemd-pre", action="store_true",
                              help=argparse.SUPPRESS)
    assist_parser = subparsers.add_parser(
        "assist", help="等待旧进程退出后应用更新并重新启动")
    assist_parser.add_argument("--wait-pid", type=int, required=True)
    assist_parser.add_argument("--install-dir", required=True)
    assist_parser.add_argument("--host", default="127.0.0.1")
    assist_parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args(argv)

    if args.command == "assist":
        return run_update_assist(args)

    install = _resolved(args.install_dir)
    try:
        result = apply_pending(
            install, transaction_path=args.transaction_path)
    except UpdateRollbackError as exc:
        print(json.dumps(_public_result(exc.transaction, install),
                         ensure_ascii=False, sort_keys=True))
        # systemd 只对主进程应用 RestartPreventExitStatus，pre-start 的 78
        # 仍会算启动失败。放行后由 run.py 读取同一事务并以 78 退出。
        return 0 if args.systemd_pre else 78
    except Exception as exc:
        # 锁、事务读取等意外失败没有进入文件替换；返回 0 让 systemd 尝试
        # 现有代码，避免 ExecStartPre 反复失败造成重启循环。
        print(json.dumps(_public_result({
            "state": "error",
            "error": _error_text(exc),
            "rollback_ok": True,
        }, install), ensure_ascii=False, sort_keys=True))
        return 0

    if result is None:
        print(json.dumps({"state": "noop"}, ensure_ascii=False, sort_keys=True))
    else:
        print(json.dumps(_public_result(result, install),
                         ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
