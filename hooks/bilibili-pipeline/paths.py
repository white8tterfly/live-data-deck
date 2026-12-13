"""战报后期脚本的统一路径解析，Windows 旧布局与 Linux 部署共用。

支持的环境变量：

- LDD_HOME：LiveDataDeck 程序家目录，Linux 默认 /home/ubuntu/live-data-deck；
  Windows 未指定时仍查找旧版 LiveDataDeck*/config/settings.json。
- LDD_DATA_DIR：录制数据根目录；records 默认取其下的 records。
- LDD_MEDIA_ROOT：媒体根目录；成片、BGM、日志和 .state 都从这里推导。
- LDD_PNG_DIR / LDD_MP4_DIR / LDD_BGM_DIR：单独覆盖三类素材目录。
- BILI_RECORDS_ROOT：直接指定直播记录目录；优先于 LDD_DATA_DIR 和设置文件。
- BILI_COOKIE_FILE：biliup 兼容的 cookies.json。
- BILI_PUBLISH_CONFIG：发布配置；服务器通常指向 LDD_HOME/config/bili_publish.json。
- BILI_QR_PNG：扫码登录二维码图片输出位置。
- BILI_QR_STATE：扫码 key 的临时状态文件，默认放在媒体 .state 下。

未设置 LDD_MEDIA_ROOT 时，优先跟随素材目录或 settings.json 的 data_dir。
Linux 最终回退到 /home/ubuntu/live-data/media；Windows 保留 E 盘旧媒体根和
桌面旧版程序的查找逻辑，POSIX 下不会扫描或拼接 C:\\ 路径。
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path, PureWindowsPath

SCRIPTS = Path(__file__).resolve().parent
HOME = Path.home()

LINUX_HOME = Path("/home/ubuntu/live-data-deck")
LINUX_DATA = Path("/home/ubuntu/live-data")
LINUX_MEDIA_ROOT = LINUX_DATA / "media"
WINDOWS_MEDIA_ROOT = PureWindowsPath(r"E:\LiveDataDeck\战报自动发布视频")
WINDOWS_LEGACY_MEDIA_ROOT = HOME / "Desktop" / "战报自动发布视频"
WINDOWS_LEGACY_RECORDS = (
    HOME / "Desktop" / "LiveDataDeck-1.6.8-windows-x64" / "data" / "records"
)
DEFAULT_ROOT = WINDOWS_LEGACY_MEDIA_ROOT
LEGACY_RECORDS = WINDOWS_LEGACY_RECORDS

# 旧版用脚本旁的缓存记录服务目录；只有 Windows 扫描会读写它。
CACHE_FILE = SCRIPTS / ".ldd_home.txt"
WINDOWS_SEARCH_ROOTS = (
    HOME / "Desktop",
    HOME,
    Path("C:/"),
    Path("D:/"),
    Path("E:/"),
    Path("F:/"),
)


def is_windows() -> bool:
    """单独封装平台判断，便于测试 Windows 旧路径而不修改全局 os.name。"""
    return os.name == "nt"


def _clean(raw: object) -> str:
    """去掉配置值首尾空白和成对引号。"""
    return str(raw or "").strip().strip('"').strip("'").strip()


def _looks_windows_path(raw: str) -> bool:
    """识别 Windows 盘符和 UNC 路径，避免 Linux 把它们当成相对目录。"""
    if not raw:
        return False
    pure = PureWindowsPath(raw)
    return bool(pure.drive) or raw.startswith(("\\\\", "//"))


def _env_path(name: str) -> Path | None:
    """把环境变量解析为路径，相对路径按当前工作目录展开。"""
    raw = _clean(os.environ.get(name))
    if not raw:
        return None
    if not is_windows() and _looks_windows_path(raw):
        return None
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (Path.cwd() / path)


def _resolve_dir(raw: object, base: Path) -> Path | None:
    """解析设置中的目录；空值返回 None，相对路径以程序家目录为基准。"""
    value = _clean(raw)
    if not value:
        return None
    if not is_windows() and _looks_windows_path(value):
        return None
    path = Path(value).expanduser()
    return path if path.is_absolute() else base / path


def _settings_path(home: Path) -> Path:
    return home / "config" / "settings.json"


def _first_existing(candidates: list[Path]) -> Path | None:
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def _infer_windows_home() -> Path | None:
    """从旧缓存和常见磁盘位置寻找含 config/settings.json 的程序目录。"""
    try:
        if CACHE_FILE.is_file():
            cached = Path(_clean(CACHE_FILE.read_text(encoding="utf-8")))
            if _settings_path(cached).is_file():
                return cached
    except OSError:
        pass

    newest: tuple[float, Path] | None = None
    for root in WINDOWS_SEARCH_ROOTS:
        try:
            if not root.is_dir():
                continue
            for settings_file in root.glob("LiveDataDeck*/config/settings.json"):
                try:
                    mtime = settings_file.stat().st_mtime
                except OSError:
                    continue
                if newest is None or mtime > newest[0]:
                    newest = (mtime, settings_file.parent.parent)
        except OSError:
            continue

    if newest is None:
        return None
    home = newest[1]
    try:
        CACHE_FILE.write_text(str(home), encoding="utf-8")
    except OSError:
        pass
    return home


@lru_cache(maxsize=1)
def ldd_home() -> Path | None:
    """返回 LDD_HOME；Linux 有固定默认值，Windows 找不到旧程序时返回 None。"""
    env = _env_path("LDD_HOME")
    if env:
        return env
    if is_windows():
        return _infer_windows_home()
    return LINUX_HOME


@lru_cache(maxsize=1)
def settings() -> dict:
    """只读取目录相关字段；配置不存在或损坏时返回空字典。"""
    home = ldd_home()
    if not home:
        return {}
    try:
        raw = _settings_path(home).read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def data_dir() -> Path | None:
    """返回环境变量或 settings.json 显式配置的数据根目录。"""
    env = _env_path("LDD_DATA_DIR")
    if env:
        return env
    home = ldd_home()
    raw = _resolve_dir(settings().get("data_dir"), home or Path.cwd())
    if raw:
        return raw
    return None


def default_media_root(*, windows: bool | None = None) -> Path:
    """返回平台默认媒体根；Windows 旧媒体目录存在时沿用。"""
    use_windows = is_windows() if windows is None else windows
    if use_windows:
        windows_root = Path(str(WINDOWS_MEDIA_ROOT))
        if windows_root.is_dir():
            return windows_root
        if WINDOWS_LEGACY_MEDIA_ROOT.is_dir():
            return WINDOWS_LEGACY_MEDIA_ROOT
        return windows_root
    return LINUX_MEDIA_ROOT


def _media_root(png: Path, mp4: Path) -> Path:
    """取 PNG、MP4 目录的共同上级；跨盘时退回 PNG 的上级。"""
    try:
        return Path(os.path.commonpath([str(png.parent), str(mp4.parent)]))
    except ValueError:
        return png.parent


@lru_cache(maxsize=1)
def media_dirs() -> dict[str, Path]:
    """返回流水线使用的素材、产物、状态和日志目录。"""
    home = ldd_home()
    configured_data = data_dir()
    setting_png = _resolve_dir(settings().get("report_dir"), home or Path.cwd())
    setting_mp4 = _resolve_dir(
        settings().get("animated_report_dir"), home or Path.cwd()
    )

    png_env = _env_path("LDD_PNG_DIR")
    mp4_env = _env_path("LDD_MP4_DIR")
    root_env = _env_path("LDD_MEDIA_ROOT")
    fallback_root = (
        configured_data / "media"
        if configured_data
        else default_media_root()
    )

    if root_env is not None:
        root = root_env
        png = png_env or setting_png or root / "PNG"
        mp4 = mp4_env or setting_mp4 or root / "MP4"
    else:
        png = png_env or setting_png or fallback_root / "PNG"
        mp4 = mp4_env or setting_mp4 or fallback_root / "MP4"
        if png_env or mp4_env or setting_png or setting_mp4:
            root = _media_root(png, mp4)
        else:
            root = fallback_root

    bgm = _env_path("LDD_BGM_DIR")
    if bgm is None:
        candidates = [root / "BGM"]
        if is_windows():
            candidates.append(default_media_root() / "BGM")
        bgm = _first_existing(candidates) or root / "BGM"

    return {
        "root": root,
        "png": png,
        "mp4": mp4,
        "bgm": bgm,
        "state": root / ".state",
        "logs": root / "logs",
        "static_out": root / "成片",
        "static_backup": root / ".backup",
        "static_skip": root / "skipped",
        "dyn_out": root / "成片动态",
        "dyn_backup": root / ".backup_dynamic",
        "dyn_skip": root / "skipped_dynamic",
    }


@lru_cache(maxsize=1)
def records_dir() -> Path:
    """解析直播记录目录，BILI_RECORDS_ROOT 的优先级最高。"""
    explicit = _env_path("BILI_RECORDS_ROOT")
    if explicit:
        return explicit

    data = data_dir()
    subdir = _clean(settings().get("records_subdir")) or "records"
    if data:
        return data / subdir

    home = ldd_home()
    if home:
        candidate = home / "data" / subdir
        legacy = home / "data" / "records"
        if candidate.is_dir():
            return candidate
        if legacy.is_dir():
            return legacy
        if not is_windows():
            return candidate

    if is_windows():
        for root in WINDOWS_SEARCH_ROOTS:
            try:
                if not root.is_dir():
                    continue
                for found in root.glob("LiveDataDeck*/data/records"):
                    if found.is_dir():
                        return found
            except OSError:
                continue
        return WINDOWS_LEGACY_RECORDS

    return LINUX_DATA / "records"


def cookie_file() -> Path:
    """返回 biliup Cookie 文件路径，默认沿用用户主目录下的 cookies.json。"""
    return _env_path("BILI_COOKIE_FILE") or (Path.home() / "cookies.json")


def publish_config_file() -> Path:
    """查找发布配置；环境变量优先，随后兼容脚本旁、LDD_HOME 和 .state。"""
    explicit = _env_path("BILI_PUBLISH_CONFIG")
    if explicit:
        return explicit

    home = ldd_home()
    root = media_dirs()["root"]
    candidates = [SCRIPTS / "publish_config.json"]
    if home:
        candidates.append(home / "config" / "bili_publish.json")
    candidates.extend([
        root / ".state" / "publish_config.json",
        root / "publish_config.json",
    ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return SCRIPTS / "publish_config.json"


def qr_png_file() -> Path:
    """返回二维码图片路径，默认与扫码状态一起放在媒体 .state 下。"""
    return _env_path("BILI_QR_PNG") or (media_dirs()["state"] / "bili-login-qr.png")


def qr_state_file() -> Path:
    """返回扫码 key 状态路径，并兼容旧版脚本旁的 .qrcode.json。"""
    explicit = _env_path("BILI_QR_STATE")
    if explicit:
        return explicit
    legacy = SCRIPTS / ".qrcode.json"
    if legacy.is_file():
        return legacy
    return media_dirs()["state"] / ".qrcode.json"


def web_submit_cookie_file() -> Path:
    """返回网页投稿子进程的临时 Cookie 副本，运行文件统一留在 state 中。"""
    return media_dirs()["state"] / ".web_submit_cookie.json"


def reset_cache() -> None:
    """清空目录缓存；测试或同进程切换环境变量后调用。"""
    ldd_home.cache_clear()
    settings.cache_clear()
    media_dirs.cache_clear()
    records_dir.cache_clear()


def describe() -> str:
    """生成不含 Cookie 和发布密钥的路径摘要，供启动日志排查。"""
    dirs = media_dirs()
    home = ldd_home()
    source = str(home) if home else "未找到服务配置（使用内置默认）"
    return (
        f"素材 PNG={dirs['png']} | MP4={dirs['mp4']} | 根={dirs['root']} | "
        f"BGM={dirs['bgm']} | 记录={records_dir()} | 来源={source}"
    )


if __name__ == "__main__":
    for key, value in media_dirs().items():
        print(f"{key:14s} {value}")
    print(f"{'records':14s} {records_dir()}")
    print(f"{'cookie':14s} {cookie_file()}")
    print(f"{'publish':14s} {publish_config_file()}")
    print(f"{'qr_png':14s} {qr_png_file()}")
    print()
    print(describe())
