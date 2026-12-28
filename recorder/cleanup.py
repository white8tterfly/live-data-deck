"""按保留天数清理过期的录制文件、战报与成片。

命令行入口：``python -m recorder.cleanup [--days 30] [--dry-run] [--media-root PATH]``。
服务端由 systemd 用户定时器每月调用一次；只处理目标目录里的过期普通文件，
BGM、投稿台账、备份、日志与配置不在清理范围内。
"""
from __future__ import annotations

import argparse
import os
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings, SettingsStore

DEFAULT_KEEP_DAYS = 30

_RECORD_SUFFIXES = (".jsonl",)
_STATIC_REPORT_SUFFIXES = (".png", ".html")
_DYNAMIC_REPORT_SUFFIXES = (".mp4", ".html")
_FINAL_VIDEO_SUFFIXES = (".mp4", ".jpg", ".json")
_SECONDS_PER_DAY = 86400


@dataclass
class CleanTarget:
    """一类清理目标：目录、允许删除的文件后缀、是否回收空子目录。"""

    name: str
    root: Path
    suffixes: tuple[str, ...]
    prune_empty_dirs: bool = True


@dataclass
class CleanResult:
    """单个清理类别的执行结果。"""

    name: str
    root: Path
    removed: list[Path] = field(default_factory=list)
    bytes_freed: int = 0
    errors: list[str] = field(default_factory=list)
    skipped: str = ""


def resolve_media_root(settings: Settings,
                       override: str | Path | None = None) -> tuple[Path | None, str]:
    """推导成片目录所在的媒体根。

    优先级：命令行参数 > 环境变量 LDD_MEDIA_ROOT > 静态与动态战报目录的共同父目录。
    返回 (路径, 说明)；推不出来时路径为 None，说明文字写明跳过原因。
    """
    if override:
        return Path(override).expanduser(), "使用命令行指定的媒体根"
    env_root = os.environ.get("LDD_MEDIA_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser(), "使用环境变量 LDD_MEDIA_ROOT"
    report_parent = settings.report_path().parent
    animated_parent = settings.animated_report_path().parent
    if report_parent == animated_parent:
        return report_parent, ""
    return None, "静态与动态战报目录父目录不同且未设置 LDD_MEDIA_ROOT，跳过成片清理"


def build_targets(settings: Settings,
                  media_root: Path | None) -> list[CleanTarget]:
    """按当前设置组装清理目标；重复目录合并后缀，避免同一文件被算两次。"""
    specs: list[tuple[str, Path, tuple[str, ...], bool]] = [
        ("录制文件", settings.records_dir, _RECORD_SUFFIXES, False),
        ("静态战报", settings.report_path(), _STATIC_REPORT_SUFFIXES, True),
        ("动态战报", settings.animated_report_path(), _DYNAMIC_REPORT_SUFFIXES, True),
    ]
    if media_root is not None:
        specs.append(("静态成片", media_root / "成片", _FINAL_VIDEO_SUFFIXES, True))
        specs.append(("动态成片", media_root / "成片动态", _FINAL_VIDEO_SUFFIXES, True))

    merged: dict[str, CleanTarget] = {}
    for name, root, suffixes, prune in specs:
        key = str(root)
        existing = merged.get(key)
        if existing is None:
            merged[key] = CleanTarget(name=name, root=root,
                                      suffixes=tuple(suffixes),
                                      prune_empty_dirs=prune)
        else:
            existing.suffixes = tuple(dict.fromkeys((*existing.suffixes, *suffixes)))
            existing.prune_empty_dirs = existing.prune_empty_dirs or prune
    return list(merged.values())


def _root_rejection(root: Path) -> str:
    """检查目录能否作为清理根；返回拒绝原因，空串表示允许。"""
    try:
        resolved = root.resolve()
    except OSError as e:
        return f"无法解析目录：{e}"
    if resolved.parent == resolved:
        return "拒绝清理文件系统根目录"
    home = Path.home().resolve()
    if resolved == home or resolved in home.parents:
        return "拒绝清理用户主目录或其上级目录"
    return ""


def _iter_expired_files(root: Path, suffixes: tuple[str, ...],
                        cutoff: float):
    """产出根目录下修改时间早于 cutoff 的普通文件 (路径, 大小)。

    不进入符号链接目录，也不把符号链接本身当作待删文件。
    """
    resolved_root = root.resolve()
    for current, dirs, files in os.walk(root, followlinks=False):
        cur = Path(current)
        dirs[:] = [d for d in dirs if not (cur / d).is_symlink()]
        for name in files:
            path = cur / name
            if path.suffix.lower() not in suffixes:
                continue
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_mtime >= cutoff:
                continue
            try:
                if resolved_root not in path.resolve().parents:
                    continue
            except OSError:
                continue
            yield path, st.st_size


def _prune_empty_dirs(root: Path) -> None:
    """自底向上删除根目录下已空的子目录，根目录本身保留。"""
    for current, dirs, files in os.walk(root, topdown=False, followlinks=False):
        cur = Path(current)
        if cur == root:
            continue
        if cur.is_symlink() or files:
            continue
        try:
            cur.rmdir()
        except OSError:
            pass


def cleanup_old_data(settings: Settings, *, days: int = DEFAULT_KEEP_DAYS,
                     dry_run: bool = False, now: float | None = None,
                     media_root: str | Path | None = None) -> dict:
    """按保留天数删除过期文件，返回各类别明细与合计的汇总字典。

    days 必须为正整数；dry_run 为真时只收集待删清单，不触碰磁盘。
    删除单个文件失败只记入 errors 并继续，汇总里保留失败数量供 CLI 返回非零退出码。
    """
    if days < 1:
        raise ValueError("保留天数必须是正整数")
    now_ts = time.time() if now is None else now
    cutoff = now_ts - days * _SECONDS_PER_DAY
    media, media_note = resolve_media_root(settings, media_root)
    targets = build_targets(settings, media)

    categories: list[dict] = []
    total_removed = 0
    total_bytes = 0
    total_errors = 0

    for target in targets:
        result = CleanResult(name=target.name, root=target.root)
        if not target.root.exists():
            result.skipped = "目录不存在，跳过"
        else:
            rejection = _root_rejection(target.root)
            if rejection:
                result.skipped = rejection
                result.errors.append(rejection)
            elif not target.root.is_dir():
                result.skipped = "路径不是目录，跳过"
            else:
                for path, size in _iter_expired_files(
                        target.root, target.suffixes, cutoff):
                    if not dry_run:
                        try:
                            path.unlink()
                        except OSError as e:
                            result.errors.append(f"{path}: {e}")
                            continue
                    result.removed.append(path)
                    result.bytes_freed += size
                if target.prune_empty_dirs and not dry_run:
                    _prune_empty_dirs(target.root)

        total_removed += len(result.removed)
        total_bytes += result.bytes_freed
        total_errors += len(result.errors)
        categories.append({
            "name": result.name,
            "root": str(result.root),
            "removed": [str(p) for p in result.removed],
            "bytes_freed": result.bytes_freed,
            "errors": result.errors,
            "skipped": result.skipped,
        })

    return {
        "days": days,
        "cutoff": cutoff,
        "dry_run": dry_run,
        "categories": categories,
        "media_root_note": media_note,
        "total_removed": total_removed,
        "total_bytes": total_bytes,
        "total_errors": total_errors,
    }


def _format_size(size: int) -> str:
    """把字节数格式化为易读的 B / KB / MB / GB。"""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：解析参数、读取配置并打印清理汇总，有失败项时返回 1。"""
    parser = argparse.ArgumentParser(
        description="清理过期的录制文件、静态/动态战报与投稿成片")
    parser.add_argument("--days", type=int, default=DEFAULT_KEEP_DAYS,
                        help=f"保留最近多少天（默认 {DEFAULT_KEEP_DAYS}）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只列出将删除的文件，不真正删除")
    parser.add_argument("--media-root", default="",
                        help="成片所在媒体根目录（默认取 LDD_MEDIA_ROOT 或战报目录父目录）")
    args = parser.parse_args(argv)
    if args.days < 1:
        print("保留天数必须是正整数", file=sys.stderr)
        return 2
    try:
        settings = SettingsStore().settings
    except Exception as e:
        print(f"读取配置失败：{e}", file=sys.stderr)
        return 2

    summary = cleanup_old_data(
        settings, days=args.days, dry_run=args.dry_run,
        media_root=args.media_root or None)
    cutoff_text = time.strftime("%Y-%m-%d %H:%M",
                                time.localtime(summary["cutoff"]))
    mode = "（预览模式，不删除）" if summary["dry_run"] else ""
    print(f"保留最近 {summary['days']} 天，截止时间 {cutoff_text}{mode}")
    if summary["media_root_note"]:
        print(f"提示：{summary['media_root_note']}")
    verb = "将删除" if summary["dry_run"] else "已删除"
    for item in summary["categories"]:
        if item["skipped"]:
            print(f"[{item['name']}] {item['root']}：{item['skipped']}")
            continue
        print(f"[{item['name']}] {item['root']}：{verb} "
              f"{len(item['removed'])} 个文件，{_format_size(item['bytes_freed'])}")
        if summary["dry_run"]:
            for path in item["removed"]:
                print(f"  {path}")
        for err in item["errors"]:
            print(f"  [失败] {err}")
    print(f"合计：{verb} {summary['total_removed']} 个文件，"
          f"{_format_size(summary['total_bytes'])}")
    if summary["total_errors"]:
        print(f"有 {summary['total_errors']} 项失败或配置异常", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
