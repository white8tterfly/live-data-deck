"""在线自动升级：检查 GitHub / Gitee 发行版、缓存结果、下载校验升级包、退出后替换程序文件。

更新源只认本项目的两个公开仓库（GitHub 与 Gitee 镜像），不接受前端传入地址。
默认自动并发检查两端，同版本时按下载首包耗时择优；升级包必须通过发布正文里的
SHA256 校验才会被安装。自动替换只对 Windows 绿色版（PyInstaller 冻结运行）开放，
源码运行时仅提供检查结果。

替换由外部 PowerShell 脚本接力完成：正在运行的 exe 与 `_internal` 被系统占用，
升级包在程序退出前先解压到安装目录内的暂存目录（可显示进度），脚本等本进程退出后
用同盘改名完成替换，失败则回滚旧文件并重新拉起程序。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from recorder import __version__ as app_version
from recorder import config as config_mod

# GitHub 与 Gitee 的 owner 不同（Gitee 多了下划线），两个仓库发布同版本安装包
GITHUB_REPO = "white8tterfly/live-data-deck"
GITEE_REPO = "white_8tterfly/live-data-deck"
REPO = GITHUB_REPO
GITHUB_LATEST_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITEE_LATEST_API = f"https://gitee.com/api/v5/repos/{GITEE_REPO}/releases/latest"
LATEST_API = GITHUB_LATEST_API
GITHUB_RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases"
GITEE_RELEASES_PAGE = f"https://gitee.com/{GITEE_REPO}/releases"
RELEASES_PAGE = GITHUB_RELEASES_PAGE
SOURCE_PAGES = {"github": GITHUB_RELEASES_PAGE, "gitee": GITEE_RELEASES_PAGE}
SOURCE_LABELS = {"github": "GitHub", "gitee": "Gitee"}
CHECK_INTERVAL_SEC = 24 * 3600
DOWNLOAD_TIMEOUT = httpx.Timeout(30.0, connect=15.0, read=120.0)
# 自动模式并发检查两端的超时；比单源检查短，避免一端被墙时整体等太久
AUTO_CHECK_TIMEOUT = 10.0
# 测速只取下载地址开头的 64KB，够判断连通性与首包延迟，不浪费流量
PROBE_TIMEOUT = 6.0
_PROBE_BYTES = 64 * 1024

_STATE_NAME = "update_state.json"
_DOWNLOAD_DIR = "update"
_APPLY_SCRIPT = "apply_update.ps1"
_APPLY_LOG = "apply.log"
# 解压暂存目录放在安装目录内，和 _internal 同盘，替换时才能用改名代替复制
_STAGING_NAME = "_update_staging"
_STAGING_MARKER = ".ldd-staging-ready"
# 拉起脚本后等确认的时间：PowerShell 冷启动通常在 1 秒内，留足磁盘与杀软扫描的余量
_APPLY_START_TIMEOUT = 8.0
# 让子进程脱离父进程所在的作业对象，否则父进程退出时可能被连带结束
_BREAKAWAY_FROM_JOB = 0x01000000
_MAX_NOTES = 6000


class UpdateError(Exception):
    """更新流程中的可预期错误，消息直接展示给用户。"""


def state_file() -> Path:
    """检查结果缓存文件；路径按当前 CONFIG_DIR 计算，便于测试替换目录。"""
    return config_mod.CONFIG_DIR / _STATE_NAME


def download_dir() -> Path:
    """升级包与替换脚本的存放目录。"""
    return config_mod.CONFIG_DIR / _DOWNLOAD_DIR


def parse_version(text: str) -> tuple[int, ...]:
    """把 `v1.6.7` / `1.6.7` 这类标签转成可比较的数字元组。

    取标签开头的数字段，遇到预发布后缀（-beta.1）即截断；无法解析返回空元组。
    """
    m = re.match(r"^[vV]?(\d+(?:\.\d+)*)", str(text or "").strip())
    if not m:
        return ()
    return tuple(int(x) for x in m.group(1).split("."))


def is_newer(latest: str, current: str) -> bool:
    """远端版本是否严格高于本地；任一方无法解析时按「不更新」处理。"""
    a, b = parse_version(latest), parse_version(current)
    if not a or not b:
        return False
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def extract_sha256(text: str, platform_name: str | None = None) -> str:
    """提取当前平台的 SHA256；旧版正文只有一个值时仅用于 Windows。

    新发布正文用 `Windows SHA256：...`、`Linux SHA256：...` 分区。先在对应平台
    关键词附近取值，避免两个平台的包使用不同哈希时拿错。
    """
    body = text or ""
    target = (platform_name or ("windows" if os.name == "nt" else "linux")).lower()
    label = "windows" if target == "windows" else "linux"
    hash_pattern = re.compile(r"(?i)sha256[^0-9A-Fa-f]{0,30}([0-9A-Fa-f]{64})")
    bare_hash = re.compile(r"(?<![0-9A-Fa-f])([0-9A-Fa-f]{64})(?![0-9A-Fa-f])")
    labels = list(re.finditer(r"(?i)\b(windows|linux)\b", body))
    for index, found in enumerate(labels):
        name = found.group(1).lower()
        end = labels[index + 1].start() if index + 1 < len(labels) else len(body)
        # 标签后最多取到下一个平台标签；标题里的 “Windows 下载” 没有哈希会继续向后。
        chunk = body[found.end():end]
        match = hash_pattern.search(chunk) or bare_hash.search(chunk)
        if match and name == label:
            return match.group(1).lower()
    saw_platform_section = bool(labels)
    # 兼容旧发布模板：当时只有 Windows 包，不能把单一哈希误发给 Linux。
    if target == "windows" and not saw_platform_section:
        match = hash_pattern.search(body) or bare_hash.search(body)
        return match.group(1).lower() if match else ""
    return ""


def _platform_key() -> str:
    if os.name == "nt":
        return "windows-x64"
    machine = platform.machine().lower()
    if sys.platform.startswith("linux") and machine in ("x86_64", "amd64"):
        return "linux-x64"
    return ""


def pick_asset(assets: list, version: str, platform_key: str | None = None) -> dict | None:
    """挑当前平台 x64 的 zip；多个命中时优先精确带版本号的资产。"""
    key = platform_key or _platform_key()
    if key not in ("windows-x64", "linux-x64"):
        return None
    candidates = []
    for item in assets or []:
        name = str(item.get("name") or "")
        low = name.lower()
        if not low.endswith(".zip") or key not in low:
            continue
        url = str(item.get("browser_download_url") or "")
        if not url.startswith("https://"):
            continue
        candidates.append({
            "name": name,
            "size": int(item.get("size") or 0),
            "url": url,
        })
    if not candidates:
        return None
    for c in candidates:
        if f"-{version}-" in c["name"].lower():
            return c
    return candidates[0]


def configured_source() -> str:
    """读取设置里的更新源；文件缺失、损坏或取值非法时回退 auto。"""
    try:
        raw = json.loads(config_mod.SETTINGS_FILE.read_text(encoding="utf-8"))
        value = str(raw.get("update_source") or "auto").strip().lower()
    except (OSError, ValueError):
        return "auto"
    return value if value in config_mod.UPDATE_SOURCE_CHOICES else "auto"


def _get_json(url: str, headers: dict, timeout: float) -> dict:
    """请求一个 JSON 接口并做统一的网络错误映射。"""
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.get(url, headers=headers)
    except httpx.HTTPError as e:
        raise UpdateError(f"无法连接更新服务：{e}") from e
    if resp.status_code == 403:
        raise UpdateError("更新服务请求过于频繁，请稍后再试")
    if resp.status_code == 404:
        raise UpdateError("更新服务未找到发布记录")
    if resp.status_code >= 400:
        raise UpdateError(f"更新服务返回异常（HTTP {resp.status_code}）")
    try:
        data = resp.json()
    except ValueError as e:
        raise UpdateError("更新服务返回内容无法解析") from e
    if not isinstance(data, dict):
        raise UpdateError("更新服务返回内容无法解析")
    return data


def _release_info(source: str, data: dict, page: str) -> dict:
    """把两端的发行版响应整理成统一结构。

    GitHub 与 Gitee 的字段名基本一致；Gitee 没有 `published_at` 用 `created_at` 顶替，
    资产不带 `size` 时保持 0，下载阶段再以 content-length 为准。
    """
    tag = str(data.get("tag_name") or "").strip()
    version = tag.lstrip("vV")
    if not parse_version(version):
        raise UpdateError("发布标签缺少可识别的版本号")
    body = str(data.get("body") or "")
    asset = pick_asset(data.get("assets") or [], version)
    if asset:
        asset = dict(asset)
    default_page = f"{page}/tag/{tag}" if tag else page
    return {
        "source": source,
        "tag": tag,
        "version": version,
        "name": str(data.get("name") or tag),
        "published_at": str(data.get("published_at")
                            or data.get("created_at") or ""),
        "html_url": str(data.get("html_url") or default_page),
        "notes": body[:_MAX_NOTES],
        "asset": asset,
        "sha256": extract_sha256(body, "windows" if _platform_key() == "windows-x64" else "linux"),
    }


def _check_github(timeout: float = 15.0) -> dict:
    """访问 GitHub Releases 取最新版本信息。"""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"LiveDataDeck/{app_version}",
    }
    data = _get_json(GITHUB_LATEST_API, headers, timeout)
    return _release_info("github", data, GITHUB_RELEASES_PAGE)


def _check_gitee(timeout: float = 15.0) -> dict:
    """访问 Gitee 发行版接口取最新版本信息。

    Gitee 的 latest 响应自带 assets（名称 + 下载地址），不需要再查 attach_files；
    资产没有 size 字段，由 pick_asset 记 0。
    """
    headers = {"User-Agent": f"LiveDataDeck/{app_version}"}
    data = _get_json(GITEE_LATEST_API, headers, timeout)
    return _release_info("gitee", data, GITEE_RELEASES_PAGE)


def _asset_name(info: dict) -> str:
    return str(((info.get("asset") or {}).get("name")) or "")


def _upgradable(info: dict) -> bool:
    """该源的发布信息是否足以走自动升级（有包、有下载地址、有 SHA256）。"""
    asset = info.get("asset") or {}
    return bool(str(asset.get("url") or "").startswith("https://")
                and info.get("sha256"))


def _probe_latency(url: str, timeout: float = PROBE_TIMEOUT) -> float | None:
    """测下载地址首包耗时：Range 取 64KB，返回秒数，失败返回 None。

    只用于同版本时在两个镜像之间做取舍；失败不影响检查结果本身。
    """
    if not str(url).startswith("https://"):
        return None
    timeout = min(max(timeout, 1.0), PROBE_TIMEOUT)
    headers = {
        "User-Agent": f"LiveDataDeck/{app_version}",
        "Range": f"bytes=0-{_PROBE_BYTES - 1}",
    }
    start = time.monotonic()
    got = 0
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout, connect=min(timeout, 5.0)),
                          follow_redirects=True) as client:
            with client.stream("GET", url, headers=headers) as resp:
                if resp.status_code >= 400:
                    return None
                for chunk in resp.iter_bytes(16 * 1024):
                    got += len(chunk)
                    if got >= 16 * 1024:
                        break
    except httpx.HTTPError:
        return None
    return (time.monotonic() - start) if got else None


def _prefer_source(a: dict, b: dict, timeout: float) -> dict:
    """两端都检查成功时选一个：版本优先，同版本看可否升级，再比首包速度。"""
    if is_newer(b.get("version", ""), a.get("version", "")):
        return b
    if is_newer(a.get("version", ""), b.get("version", "")):
        return a
    ua, ub = _upgradable(a), _upgradable(b)
    if ua != ub:
        return a if ua else b
    if not ua:
        # 两端都缺安装包时保持 GitHub 优先，避免状态在两端之间来回跳
        return a
    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(_probe_latency, a["asset"]["url"], timeout)
        fb = pool.submit(_probe_latency, b["asset"]["url"], timeout)
        ta, tb = fa.result(), fb.result()
    if ta is None and tb is None:
        return a
    if ta is None:
        return b
    if tb is None:
        return a
    return b if tb < ta else a


def _check_auto(timeout: float = 15.0) -> dict:
    """并发检查两端，择优返回；一端失败时用另一端。"""
    budget = min(timeout, AUTO_CHECK_TIMEOUT)
    results: dict[str, dict] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            pool.submit(_check_github, budget): "github",
            pool.submit(_check_gitee, budget): "gitee",
        }
        for fut in futures:
            source = futures[fut]
            try:
                results[source] = fut.result()
            except Exception as e:
                # 单源失败只记录原因，由另一端兜底
                errors[source] = str(e) or "未知错误"
    if not results:
        detail = "；".join(
            f"{SOURCE_LABELS[s]}：{errors.get(s, '未知错误')}"
            for s in ("github", "gitee"))
        raise UpdateError(f"GitHub 与 Gitee 均无法连接（{detail}）")
    if len(results) == 1:
        return next(iter(results.values()))
    chosen = _prefer_source(results["github"], results["gitee"], timeout)
    other = results["gitee"] if chosen is results["github"] else results["github"]
    # 同版本、同名包、同 SHA 才当作可互换的镜像，下载失败时换源重试一次
    if (chosen.get("version") == other.get("version")
            and _asset_name(chosen)
            and _asset_name(chosen) == _asset_name(other)
            and chosen.get("sha256")
            and chosen.get("sha256") == other.get("sha256")):
        chosen["alternates"] = [{
            "source": other.get("source") or "",
            "asset": other.get("asset"),
            "sha256": other.get("sha256"),
        }]
    return chosen


def check_latest(source: str | None = None, timeout: float = 15.0) -> dict:
    """按更新源检查最新版本。

    source 为空时读设置；auto 会并发检查两端，github / gitee 只访问指定源。
    网络失败、限流或响应缺少版本号时抛 UpdateError。
    """
    src = source if source in config_mod.UPDATE_SOURCE_CHOICES else configured_source()
    if src == "github":
        return _check_github(timeout)
    if src == "gitee":
        return _check_gitee(timeout)
    return _check_auto(timeout)



def _load_state() -> dict:
    """读取检查缓存；文件缺失或损坏时返回空状态，不影响启动。"""
    path = state_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"last_check_at": 0.0, "latest": None}
    if not isinstance(data, dict):
        return {"last_check_at": 0.0, "latest": None}
    try:
        data["last_check_at"] = float(data.get("last_check_at") or 0)
    except (TypeError, ValueError):
        data["last_check_at"] = 0.0
    if not isinstance(data.get("latest"), dict):
        data["latest"] = None
    return data


def _save_state(data: dict) -> None:
    """原子写缓存：先写临时文件再替换，避免进程中断留下半个 JSON。"""
    path = state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


_check_lock = threading.Lock()
_checking = False


def is_checking() -> bool:
    """是否有检查请求正在进行（启动静默检查或手动检查）。"""
    with _check_lock:
        return _checking


def _perform_check() -> dict:
    """真正发起一次网络检查并把成功结果写入缓存。

    同一时刻只允许一个检查请求；启动静默检查与手动检查撞在一起时，
    后来的请求直接得到提示而不是排两个网络任务。
    """
    global _checking
    with _check_lock:
        if _checking:
            raise UpdateError("正在检查更新，请稍候")
        _checking = True
    try:
        info = check_latest(configured_source())
    finally:
        with _check_lock:
            _checking = False
    state = _load_state()
    previous = (state.get("latest") or {}).get("version")
    state["last_check_at"] = time.time()
    state["latest"] = info
    _save_state(state)
    if previous and previous != info["version"]:
        # 版本换了，上一版留下的「已就绪」状态与安装包都不再适用
        if get_job()["state"] in ("ready", "error", "idle"):
            _set_job(state="idle", progress=0, received=0, total=0,
                     version="", file_name="", message="", error="")
        _prune_downloads((info.get("asset") or {}).get("name") or "")
    return info


def start_auto_check() -> None:
    """启动时调用：距上次成功检查满 24 小时才在后台查一次，失败静默。"""
    state = _load_state()
    if time.time() - float(state.get("last_check_at") or 0) < CHECK_INTERVAL_SEC:
        return
    if is_checking():
        return

    def worker() -> None:
        try:
            _perform_check()
        except Exception:
            # 启动检查失败不打扰用户，下次启动或手动检查会重试
            pass

    threading.Thread(target=worker, daemon=True).start()


def refresh() -> dict:
    """手动检查：不受 24 小时节流限制，失败向上抛 UpdateError。"""
    _perform_check()
    return status()


_job_lock = threading.Lock()
_apply_lock = threading.Lock()
_job = {
    "state": "idle",
    "progress": 0,
    "received": 0,
    "total": 0,
    "version": "",
    "file_name": "",
    "message": "",
    "error": "",
}


def _set_job(**changes) -> None:
    """更新下载任务状态；所有字段在锁内整体覆盖，前端轮询不会读到半个状态。"""
    with _job_lock:
        _job.update(changes)


def get_job() -> dict:
    """返回下载任务状态的副本。"""
    with _job_lock:
        return dict(_job)


def _job_busy() -> bool:
    with _job_lock:
        return _job["state"] in ("downloading", "verifying", "extracting",
                                 "prepared", "applying")


def _linux_install_dir() -> Path:
    """源码部署的安装根目录；冻结 Windows 仍使用 exe 所在目录。"""
    return Path(__file__).resolve().parent.parent


def linux_managed_reason() -> str:
    """返回 Linux 受管发布目录不可自动升级的原因；空串表示支持。"""
    if not sys.platform.startswith("linux") or not _platform_key():
        if sys.platform.startswith("linux"):
            return "当前 Linux 架构暂不支持自动替换，请手动下载源码部署"
        return "当前系统暂不支持自动替换，请到发布页手动下载"
    root = _linux_install_dir()
    if (root / ".git").exists():
        return "这是 Git 源码工作区，为避免覆盖本地修改，请使用 git 手动更新"
    if not (root / ".ldd-managed-install").is_file():
        return "这是手动源码目录，未识别为受管发布包；请手动更新或改用发布包部署"
    if not os.access(root, os.W_OK):
        return "程序目录不可写，请按部署文档修复运行用户权限后再升级"
    return ""


def auto_supported() -> bool:
    """Windows 冻结版或带标记的 Linux x64 受管发布包可以自动替换。"""
    if os.name == "nt":
        return bool(getattr(sys, "frozen", False))
    return sys.platform.startswith("linux") and not linux_managed_reason()


def capability_reason() -> str:
    """解释当前部署为什么不能自动升级。"""
    if os.name == "nt":
        return "" if auto_supported() else "源码运行仅支持检查更新，请使用 Windows 绿色版自动升级"
    return linux_managed_reason()


def _public_latest(info: dict | None) -> dict | None:
    """下发前端的最新版本信息，去掉下载地址与校验值等服务端字段。"""
    if not info:
        return None
    asset = info.get("asset") or None
    return {
        "tag": info.get("tag") or "",
        "version": info.get("version") or "",
        "name": info.get("name") or "",
        "source": info.get("source") or "github",
        "published_at": info.get("published_at") or "",
        "html_url": info.get("html_url") or RELEASES_PAGE,
        "notes": info.get("notes") or "",
        "asset": ({"name": asset.get("name") or "",
                   "size": int(asset.get("size") or 0)} if asset else None),
    }


def status() -> dict:
    """汇总当前版本、缓存检查结果与下载任务，供前端渲染。"""
    state = _load_state()
    latest = state.get("latest")
    has_update = bool(latest and is_newer(latest.get("version", ""), app_version))
    asset = (latest or {}).get("asset")
    sha = (latest or {}).get("sha256") or ""
    job = get_job()
    preferred = configured_source()
    active = (latest or {}).get("source")
    if active not in SOURCE_PAGES:
        active = "gitee" if preferred == "gitee" else "github"
    return {
        "current": app_version,
        "auto_supported": auto_supported(),
        "auto_reason": capability_reason(),
        "platform": sys.platform,
        "frozen": bool(getattr(sys, "frozen", False)),
        "interval_hours": CHECK_INTERVAL_SEC // 3600,
        "last_check_at": float(state.get("last_check_at") or 0),
        "checking": is_checking(),
        "source": preferred,
        "active_source": active,
        "latest": _public_latest(latest),
        "has_update": has_update,
        "upgradable": bool(has_update and asset and sha),
        "job": job,
        "releases_page": SOURCE_PAGES[active],
    }


def _sha256_file(path: Path) -> str:
    """流式计算文件 SHA256，避免把几十 MB 的升级包一次性读进内存。"""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def start_download() -> dict:
    """开始下载当前缓存的最新版本升级包；已下载且校验通过时直接进入 ready。"""
    st = status()
    if not st["has_update"]:
        raise UpdateError("当前已是最新版本")
    if not st["upgradable"]:
        raise UpdateError("该版本缺少当前平台安装包或 SHA256，请到发布页手动下载")
    if not auto_supported():
        raise UpdateError(capability_reason() or "当前部署不支持自动升级，请到发布页手动下载")
    if _job_busy():
        raise UpdateError("升级任务正在进行")

    state = _load_state()
    info = state["latest"]
    asset = info["asset"]
    target = download_dir() / asset["name"]
    expected = str(info.get("sha256") or "").lower()

    if target.is_file() and _sha256_file(target) == expected:
        _set_job(state="ready", progress=100, received=target.stat().st_size,
                 total=target.stat().st_size, version=info["version"],
                 file_name=target.name, message="升级包已就绪", error="")
        return get_job()

    _set_job(state="downloading", progress=0, received=0,
             total=int(asset.get("size") or 0), version=info["version"],
             file_name=target.name, message="正在下载升级包", error="")
    threading.Thread(target=_download_worker, args=(info, target),
                     daemon=True).start()
    return get_job()


def _download_once(url: str, size_hint: int, part: Path) -> tuple[int, str]:
    """把升级包流式写入 .part，返回 (字节数, SHA256 十六进制)。

    只负责传输，不比对哈希；HTTP 或网络错误统一转成 UpdateError。
    """
    digest = hashlib.sha256()
    received = 0
    headers = {"User-Agent": f"LiveDataDeck/{app_version}"}
    try:
        with httpx.Client(timeout=DOWNLOAD_TIMEOUT, follow_redirects=True) as client:
            with client.stream("GET", url, headers=headers) as resp:
                if resp.status_code >= 400:
                    raise UpdateError(f"下载失败（HTTP {resp.status_code}）")
                total = int(resp.headers.get("content-length") or size_hint or 0)
                with part.open("wb") as f:
                    for chunk in resp.iter_bytes(256 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        digest.update(chunk)
                        received += len(chunk)
                        pct = int(received * 100 / total) if total else 0
                        _set_job(progress=min(pct, 99), received=received, total=total)
    except httpx.HTTPError as e:
        raise UpdateError(f"下载失败：{e}") from e
    return received, digest.hexdigest()


def _download_attempts(info: dict, expected: str) -> list[tuple[str, str]]:
    """主源在前；备用源必须同版本同包名且 SHA 一致，否则不参与重试。"""
    asset = info.get("asset") or {}
    name = str(asset.get("name") or "")
    primary = str(asset.get("url") or "")
    if not primary.startswith("https://"):
        raise UpdateError("升级包下载地址无效")
    attempts = [(primary, str(info.get("source") or ""))]
    for alt in info.get("alternates") or []:
        alt_asset = alt.get("asset") or {}
        alt_url = str(alt_asset.get("url") or "")
        if (str(alt.get("sha256") or "").lower() == expected
                and str(alt_asset.get("name") or "") == name
                and alt_url.startswith("https://")):
            attempts.append((alt_url, str(alt.get("source") or "")))
    return attempts


def _download_worker(info: dict, target: Path) -> None:
    """后台下载并校验；主源失败时改用备用源重试一次，最终失败清理半成品。"""
    asset = info["asset"]
    expected = str(info.get("sha256") or "").lower()
    part = target.with_name(target.name + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        attempts = _download_attempts(info, expected)
    except UpdateError as e:
        _set_job(state="error", message="", error=str(e))
        return

    errors: list[str] = []
    for index, (url, source) in enumerate(attempts):
        label = SOURCE_LABELS.get(source, "")
        if index == 0:
            _set_job(message=f"正在从 {label} 下载升级包" if label else "正在下载升级包")
        else:
            _set_job(message=f"正在从 {label} 重试下载" if label else "正在从备用源重试下载")
        try:
            received, digest = _download_once(url, int(asset.get("size") or 0), part)
        except UpdateError as e:
            errors.append(str(e))
            _cleanup(part)
            continue
        except Exception as e:
            errors.append(f"下载失败：{e}")
            _cleanup(part)
            continue
        _set_job(state="verifying", progress=100, message="正在校验升级包")
        if digest != expected:
            errors.append("升级包 SHA256 校验失败，已删除，请重试或到发布页手动下载")
            _cleanup(part)
            continue
        os.replace(part, target)
        _set_job(state="ready", progress=100, received=received, total=received,
                 message="升级包已下载并通过校验", error="")
        return

    _cleanup(part)
    _set_job(state="error", message="",
             error=errors[-1] if errors else "下载失败，请重试或到发布页手动下载")


def _cleanup(path: Path) -> None:
    """删除下载产生的临时文件；文件不存在视为已清理。"""
    try:
        path.unlink()
    except OSError:
        pass


def _prune_downloads(keep_name: str) -> None:
    """清掉旧版本留下的升级包，避免每次版本更迭都占几十 MB。"""
    folder = download_dir()
    if not folder.is_dir():
        return
    for path in folder.glob("*.zip"):
        if path.name != keep_name:
            _cleanup(path)


def _probe_writable(folder: Path) -> None:
    """确认安装目录可写，避免替换到一半才发现没有权限。"""
    probe = folder / ".ldd-update-probe"
    try:
        probe.write_text("probe", encoding="utf-8")
    except OSError as e:
        raise UpdateError(f"安装目录不可写，无法自动升级：{e}") from e
    finally:
        _cleanup(probe)


def _install_dir() -> Path:
    """Windows 冻结版使用 exe 目录，Linux 源码发布包使用项目根目录。"""
    if os.name == "nt" and getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return _linux_install_dir()


def _clean_dir(path: Path) -> None:
    """递归删除目录；目录不存在或个别文件被占用时忽略，交给下次覆盖。"""
    try:
        shutil.rmtree(path)
    except OSError:
        pass


# 暂存目录保留时长：覆盖「拉起替换脚本失败、稍后重试」的复用窗口，过期才清
_STAGING_KEEP_SEC = 3 * 24 * 3600


def sweep_leftovers(install_dir: Path | None = None) -> list[str]:
    """启动时清理上一次升级留下的目录，返回被清理的目录名。

    - `_update_backup_*`：替换脚本在拉起新版后本就会删，只有进程被强杀或走了
      外部手动升级才会残留。备份只在同一次替换内用于回滚，能跑到这里说明新版
      已经起来，直接删。
    - `_update_staging`：解压好的升级包，保留 _STAGING_KEEP_SEC 供重试复用，
      超过时限视为放弃的升级包再清理，避免安装目录越用越乱。
    """
    base = install_dir or _install_dir()
    if not base.is_dir():
        return []
    removed: list[str] = []
    protected_backups: set[str] = set()
    try:
        tx_path = base / "config" / "update" / "linux-transaction.json"
        tx = json.loads(tx_path.read_text(encoding="utf-8"))
        if isinstance(tx, dict) and (
                tx.get("state") == "rollback_required"
                or tx.get("rollback_ok") is False):
            name = str(tx.get("backup_dir") or "")
            if re.fullmatch(r"_update_backup_linux_[A-Za-z0-9_.-]+", name):
                protected_backups.add(name)
    except (OSError, ValueError, TypeError):
        pass
    for path in base.glob("_update_backup_*"):
        if path.name in protected_backups:
            continue
        if path.is_dir():
            _clean_dir(path)
            if not path.exists():
                removed.append(path.name)
    staging = base / _STAGING_NAME
    if staging.is_dir():
        try:
            age = time.time() - staging.stat().st_mtime
        except OSError:
            age = 0
        if age > _STAGING_KEEP_SEC:
            _clean_dir(staging)
            try:
                staging.with_name(staging.name + ".linux-ready").unlink(missing_ok=True)
            except OSError:
                pass
            if not staging.exists():
                removed.append(staging.name)
    return removed


def _staging_dir(install_dir: Path) -> Path:
    """升级包解压暂存目录，固定放在安装目录内以保证与 `_internal` 同盘。"""
    return install_dir / _STAGING_NAME


def _package_root(folder: Path) -> Path | None:
    """找到解压结果里含 `_internal` 的目录。

    发布包通常多一层 `LiveDataDeck-<版本>-windows-x64/`，也兼容直接以 `_internal`
    为根打包的情况；都找不到说明包结构不对。
    """
    if (folder / "_internal").is_dir():
        return folder
    try:
        children = [p for p in folder.iterdir() if p.is_dir()]
    except OSError:
        return None
    for child in children:
        if (child / "_internal").is_dir():
            return child
    return None


def _staging_ready(install_dir: Path, expected_sha: str) -> Path | None:
    """暂存目录已完整解压且对应同一个升级包时返回包根目录。

    就绪标记在解压全部成功后才写入；中途失败留下的半成品不会被误用。
    """
    staging = _staging_dir(install_dir)
    try:
        if (staging / _STAGING_MARKER).read_text(encoding="utf-8").strip() != expected_sha:
            return None
    except OSError:
        return None
    return _package_root(staging)


def _extract_zip(zip_path: Path, dest: Path, on_progress) -> None:
    """把升级包解压到 dest，按已解压字节数回调进度。

    标准库 zipfile 比 PowerShell 的 Expand-Archive 快得多；`ZipFile.extract`
    会清洗绝对路径与 `..` 片段，不会把文件写到 dest 之外。
    """
    with zipfile.ZipFile(zip_path) as zf:
        members = [m for m in zf.infolist() if not m.is_dir()]
        total = sum(m.file_size for m in members) or 1
        done = 0
        last = 0.0
        for member in members:
            zf.extract(member, dest)
            done += member.file_size
            now = time.monotonic()
            if now - last >= 0.2:
                last = now
                on_progress(done, total)
        on_progress(done, total)


_APPLY_PS1 = r"""param(
    [Parameter(Mandatory = $true)][int]$WaitPid,
    [Parameter(Mandatory = $true)][string]$Zip,
    [Parameter(Mandatory = $true)][string]$Staging,
    [Parameter(Mandatory = $true)][string]$InstallDir,
    [Parameter(Mandatory = $true)][string]$ExeName
)

$ErrorActionPreference = "Stop"
$logDir = Join-Path $InstallDir "config\update"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = Join-Path $logDir "apply.log"

function Write-Log([string]$text) {
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $text"
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
}

Write-Log "waiter started, parent pid $WaitPid"
if ($WaitPid -gt 0) {
    $deadline = (Get-Date).AddMinutes(3)
    while ((Get-Date) -lt $deadline) {
        $proc = Get-Process -Id $WaitPid -ErrorAction SilentlyContinue
        if (-not $proc) { break }
        Start-Sleep -Milliseconds 300
    }
    if (Get-Process -Id $WaitPid -ErrorAction SilentlyContinue) {
        Write-Log "parent did not exit in time, abort"
        exit 1
    }
}
Start-Sleep -Milliseconds 800

$exePath = Join-Path $InstallDir $ExeName
$backup = Join-Path $InstallDir ("_update_backup_" + (Get-Date -Format "yyyyMMddHHmmss"))
$applied = $false

Get-ChildItem -LiteralPath $InstallDir -Directory -Filter "_update_backup_*" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

try {
    if (-not (Test-Path -LiteralPath (Join-Path $Staging "_internal"))) {
        throw "staged package incomplete"
    }
    New-Item -ItemType Directory -Force -Path $backup | Out-Null
    # 同盘改名：旧 _internal 挪进备份、暂存 _internal 挪进安装目录，都不复制文件内容
    Move-Item -LiteralPath (Join-Path $InstallDir "_internal") -Destination (Join-Path $backup "_internal")
    Copy-Item -LiteralPath $exePath -Destination (Join-Path $backup $ExeName) -Force
    Move-Item -LiteralPath (Join-Path $Staging "_internal") -Destination (Join-Path $InstallDir "_internal")
    Write-Log "old files backed up to $backup"

    $srcExe = Join-Path $Staging $ExeName
    if (-not (Test-Path -LiteralPath $srcExe)) { $srcExe = Join-Path $Staging "LiveDataDeck.exe" }
    if (-not (Test-Path -LiteralPath $srcExe)) { throw "package exe missing" }
    Copy-Item -LiteralPath $srcExe -Destination $exePath -Force
    foreach ($name in @("使用说明.txt", "LICENSE", "NOTICE")) {
        $from = Join-Path $Staging $name
        if (Test-Path -LiteralPath $from) {
            Copy-Item -LiteralPath $from -Destination (Join-Path $InstallDir $name) -Force
        }
    }
    $applied = $true
    Write-Log "update applied"
}
catch {
    Write-Log "update failed: $($_.Exception.Message)"
    if (Test-Path -LiteralPath (Join-Path $backup "_internal")) {
        Remove-Item -LiteralPath (Join-Path $InstallDir "_internal") -Recurse -Force -ErrorAction SilentlyContinue
        Move-Item -LiteralPath (Join-Path $backup "_internal") -Destination (Join-Path $InstallDir "_internal")
        Copy-Item -LiteralPath (Join-Path $backup $ExeName) -Destination $exePath -Force
        Write-Log "rolled back to previous version"
    }
}
finally {
    Remove-Item -LiteralPath $Staging -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $Zip -Force -ErrorAction SilentlyContinue
}

if (Test-Path -LiteralPath $exePath) {
    Start-Process -FilePath $exePath -ArgumentList '--no-startup-window' -WorkingDirectory $InstallDir
    Write-Log "restarted $ExeName"
}
# 新版本起来以后再删旧目录，缩短停机窗口
Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
if ($applied) { Write-Log "backup removed" }
Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
"""


def _write_apply_script() -> Path:
    """把替换脚本写到更新目录（UTF-8 带 BOM，PowerShell 5 才能正确读中文文件名）。"""
    folder = download_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / _APPLY_SCRIPT
    path.write_text(_APPLY_PS1, encoding="utf-8-sig")
    return path


def _launch_apply(cmd: list[str], install_dir: Path) -> subprocess.Popen:
    """以脱离父进程的方式拉起替换脚本。

    子进程必须活过父进程退出，否则脚本会在替换前被一起结束。带
    CREATE_BREAKAWAY_FROM_JOB 是为了跳出父进程所在作业对象；如果作业对象
    禁止脱离，CreateProcess 会直接报权限错误，这里转成可读提示而不是静默失效。

    不要加 DETACHED_PROCESS：PowerShell 5 在没有控制台时会直接以退出码 0
    悄悄结束，脚本一行都不执行，表现为升级反复停在「已解压，可直接重试」。
    CREATE_NO_WINDOW 已能隐藏窗口，进程照样独立存活。
    """
    flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
             | _BREAKAWAY_FROM_JOB)
    try:
        return subprocess.Popen(cmd, close_fds=True, creationflags=flags,
                                cwd=str(install_dir))
    except OSError as e:
        raise UpdateError(
            f"无法启动升级脚本（可能被安全软件或作业对象拦截）：{e}") from e


def _wait_apply_started(log_path: Path, timeout: float) -> bool:
    """等替换脚本写下第一行日志，确认它真的跑起来了。

    只认本次进程号，避免上一次失败残留的日志被误判为启动成功。
    """
    marker = f"parent pid {os.getpid()}"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = log_path.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            text = ""
        if marker in text:
            return True
        time.sleep(0.1)
    return False


def apply_update(shutdown, idle_guard=None, restart=None,
                 listen_host: str = "127.0.0.1", listen_port: int = 8787,
                 release_guard=None) -> dict:
    """校验升级包后在后台解压，解压完成即拉起替换脚本并请求停机。

    校验（含重新计算 SHA256）保持同步，失败直接抛给接口；解压与握手放到后台线程，
    接口立即返回任务状态，前端轮询查看解压进度。
    """
    if not auto_supported():
        raise UpdateError(capability_reason() or "当前部署不支持自动升级")
    if not _apply_lock.acquire(blocking=False):
        raise UpdateError("升级任务正在进行")
    try:
        return _apply_update_locked(
            shutdown, idle_guard, restart, listen_host, listen_port, release_guard)
    finally:
        _apply_lock.release()


def _apply_update_locked(shutdown, idle_guard, restart, listen_host,
                         listen_port, release_guard) -> dict:
    """在 apply 互斥锁内完成任务占用、校验和后台线程启动。"""
    if _job_busy():
        raise UpdateError("升级任务正在进行")
    job = get_job()
    if job["state"] != "ready":
        raise UpdateError("升级包尚未下载完成")

    state = _load_state()
    info = state.get("latest") or {}
    asset = info.get("asset") or {}
    expected = str(info.get("sha256") or "").lower()
    if not asset or not expected:
        raise UpdateError("发布信息不完整，请到发布页手动下载")
    zip_path = download_dir() / str(asset.get("name") or "")
    if not zip_path.is_file():
        _set_job(state="idle", progress=0, message="", error="")
        raise UpdateError("升级包不存在，请重新下载")
    if _sha256_file(zip_path) != expected:
        _cleanup(zip_path)
        _set_job(state="idle", progress=0, message="", error="")
        raise UpdateError("升级包校验失败，已删除，请重新下载")

    install_dir = _install_dir()
    _probe_writable(install_dir)
    staged = _staging_ready(install_dir, expected) is not None
    _set_job(state="prepared" if staged else "extracting",
             progress=100 if staged else 0, received=0, total=0,
             message="升级文件已解压，正在切换文件" if staged else "正在解压升级包",
             error="")
    threading.Thread(target=_prepare_and_apply,
                     args=(info, zip_path, install_dir, shutdown),
                     kwargs={"idle_guard": idle_guard, "restart": restart,
                             "listen_host": listen_host,
                             "listen_port": listen_port,
                             "release_guard": release_guard},
                     daemon=True).start()
    return get_job()


def _guard_allows(idle_guard) -> bool:
    """守卫缺失时保持旧手动行为；提供守卫后任何异常都按不允许处理。"""
    if idle_guard is None:
        return True
    try:
        return bool(idle_guard())
    except Exception:
        return False


def _wait_for_idle_or_release(idle_guard, release_guard=None) -> bool:
    """最终守卫失败时恢复可重试状态，并解除新任务闭锁。"""
    if _guard_allows(idle_guard):
        return True
    if release_guard is not None:
        release_guard()
    _set_job(state="ready", progress=100,
             message="升级包已就绪，等待录制和后台任务结束", error="")
    return False


def _prepare_and_apply(info: dict, zip_path: Path, install_dir: Path,
                       shutdown, idle_guard=None, restart=None,
                       listen_host: str = "127.0.0.1",
                       listen_port: int = 8787, release_guard=None) -> None:
    """后台线程：解压升级包（复用已完成的暂存）→ 拉起替换脚本 → 请求停机。

    任何一步失败都不停机：解压失败清掉半成品并置 error；脚本没起来则保留暂存目录，
    任务回到 ready，用户重试时不会重新解压。
    """
    expected = str(info.get("sha256") or "").lower()
    staging = _staging_dir(install_dir)
    try:
        if sys.platform.startswith("linux"):
            _prepare_linux_and_restart(
                info, zip_path, install_dir, shutdown, idle_guard, restart,
                listen_host, listen_port, release_guard)
            return
        pkg = _staging_ready(install_dir, expected)
        if pkg is None:
            _clean_dir(staging)
            staging.mkdir(parents=True, exist_ok=True)
            _set_job(state="extracting", progress=0, received=0, total=0,
                     message="正在解压升级包")

            def report(done: int, total: int) -> None:
                pct = int(done * 100 / total) if total else 99
                _set_job(progress=min(pct, 99), received=done, total=total)

            _extract_zip(zip_path, staging, report)
            pkg = _package_root(staging)
            if pkg is None:
                raise UpdateError("升级包结构不正确，缺少 _internal 目录")
            if pkg != staging:
                # 把发布包顶层目录的内容提到暂存根目录，脚本结束时能整目录清掉
                for child in list(pkg.iterdir()):
                    shutil.move(str(child), str(staging / child.name))
                pkg.rmdir()
                pkg = staging
            (staging / _STAGING_MARKER).write_text(expected, encoding="utf-8")

        _set_job(state="prepared", progress=100,
                 message="升级文件已解压，正在切换文件")
        if not _wait_for_idle_or_release(idle_guard, release_guard):
            return
        script = _write_apply_script()
        cmd = [
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-WindowStyle", "Hidden", "-File", str(script),
            "-WaitPid", str(os.getpid()),
            "-Zip", str(zip_path),
            "-Staging", str(pkg),
            "-InstallDir", str(install_dir),
            "-ExeName", Path(sys.executable).name,
        ]
        proc = _launch_apply(cmd, install_dir)
        if not _wait_apply_started(download_dir() / _APPLY_LOG, _APPLY_START_TIMEOUT):
            # 脚本没起来就不能停服务：停掉可能的僵尸子进程，保留暂存与升级包供重试
            try:
                proc.kill()
            except OSError:
                pass
            _cleanup(script)
            _set_job(state="ready", progress=100,
                     message="升级文件已解压，可直接重试", error="")
            return
        _set_job(state="applying", progress=100,
                 message="正在退出并替换文件，程序即将自动重启")
        # Windows 的 PowerShell 替换脚本负责启动新 exe，不能再调用普通重启助手。
        shutdown()
    except UpdateError as e:
        if release_guard is not None:
            release_guard()
        _clean_dir(staging)
        _set_job(state="error", progress=0, message="", error=str(e))
    except Exception as e:
        if release_guard is not None:
            release_guard()
        _clean_dir(staging)
        _set_job(state="error", progress=0, message="",
                 error=f"升级准备失败：{e}")


def _linux_update_helper_command(pid: int, host: str, port: int) -> list[str]:
    """独立 Linux 更新助手命令；它等旧进程退出后才替换并启动新版本。"""
    return [sys.executable, "-m", "recorder.linux_update", "assist",
            "--wait-pid", str(pid), "--install-dir", str(_install_dir()),
            "--host", host, "--port", str(port)]


def _prepare_linux_and_restart(info: dict, zip_path: Path, install_dir: Path,
                               shutdown, idle_guard, restart,
                               listen_host: str, listen_port: int,
                               release_guard=None) -> None:
    """安全解压 Linux 包并准备一次性事务；最后空闲复查通过后才请求重启。"""
    from recorder import autostart
    from recorder import linux_update

    staging = _staging_dir(install_dir)
    marker = staging.with_name(staging.name + ".linux-ready")
    package: Path | None = None
    transaction_ready = False
    try:
        if not marker.is_file():
            _clean_dir(staging)
            marker.unlink(missing_ok=True)
            staging.mkdir(parents=True, exist_ok=True)
            _set_job(state="extracting", progress=0, message="正在解压 Linux 升级包")
            package = linux_update.extract_package(zip_path, staging)
            marker.write_text("ready", encoding="utf-8")
        else:
            package = linux_update.validate_package_dir(staging)
        if package is None:
            raise UpdateError("Linux 升级包结构不正确")
        linux_update.verify_staged_version(package, info.get("version", ""))
        _set_job(state="prepared", progress=100,
                 message="升级文件已解压，等待最后空闲确认")
        if not _wait_for_idle_or_release(idle_guard, release_guard):
            return
        linux_update.prepare(install_dir, package, info.get("version", ""))
        transaction_ready = True
        if autostart.restart_mode() == "systemd":
            if restart is None:
                raise UpdateError("当前 systemd 部署未提供重启能力")
            restart()
        else:
            if restart is None:
                raise UpdateError("当前启动方式不支持自动重启")
            restart(update_command=_linux_update_helper_command(
                os.getpid(), listen_host, listen_port))
        _set_job(state="applying", progress=100,
                 message="正在退出并应用 Linux 更新，程序即将自动重启")
        shutdown()
    except Exception as e:
        if release_guard is not None:
            release_guard()
        # 重启请求失败时包与事务都可复用，回到 ready 让用户直接重试；
        # 解压、版本或事务准备失败仍是 error，不能假装可以重启。
        if transaction_ready and isinstance(e, (UpdateError, OSError, RuntimeError)):
            _set_job(state="ready", progress=100,
                     message="升级包已就绪，但重启请求失败，可重试",
                     error=str(e))
            return
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            pass
        _set_job(state="error", progress=0, message="",
                 error=f"Linux 升级准备失败：{e}")
        raise
