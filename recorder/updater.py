"""在线自动升级：检查 GitHub Releases、缓存结果、下载校验升级包、退出后替换程序文件。

更新源固定为本项目的公开仓库，不接受前端传入地址；升级包必须通过发布正文里的
SHA256 校验才会被安装。自动替换只对 Windows 绿色版（PyInstaller 冻结运行）开放，
源码运行时仅提供检查结果。

替换由外部 PowerShell 脚本接力完成：正在运行的 exe 与 `_internal` 被系统占用，
脚本等待本进程退出后解压覆盖，失败则回滚旧文件并重新拉起程序。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

from recorder import __version__ as app_version
from recorder import config as config_mod

REPO = "white8tterfly/live-data-deck"
LATEST_API = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
CHECK_INTERVAL_SEC = 24 * 3600
DOWNLOAD_TIMEOUT = httpx.Timeout(30.0, connect=15.0, read=120.0)

_STATE_NAME = "update_state.json"
_DOWNLOAD_DIR = "update"
_APPLY_SCRIPT = "apply_update.ps1"
_APPLY_LOG = "apply.log"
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


def extract_sha256(text: str) -> str:
    """从发布正文提取 SHA256。

    发布模板写的是 `SHA256：<64 位十六进制>`；先按关键词定位，找不到再退化为
    全文搜索一个独立的 64 位十六进制串，避免正文里其他链接干扰。
    """
    m = re.search(r"(?i)sha256[^0-9A-Fa-f]{0,24}([0-9A-Fa-f]{64})", text or "")
    if not m:
        m = re.search(r"(?<![0-9A-Fa-f])([0-9A-Fa-f]{64})(?![0-9A-Fa-f])", text or "")
    return m.group(1).lower() if m else ""


def pick_asset(assets: list, version: str) -> dict | None:
    """从发布资产中挑出 Windows x64 的 zip。

    只认文件名同时含 `windows-x64` 与 `.zip` 的资产；多个命中时优先精确带版本号的那个。
    """
    candidates = []
    for item in assets or []:
        name = str(item.get("name") or "")
        low = name.lower()
        if not low.endswith(".zip") or "windows-x64" not in low:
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


def check_latest(timeout: float = 15.0) -> dict:
    """访问 GitHub Releases 取最新版本信息。

    返回的字典只含更新需要的字段；网络失败、GitHub 限流、响应缺少版本号时抛 UpdateError。
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"LiveDataDeck/{app_version}",
    }
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.get(LATEST_API, headers=headers)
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

    tag = str(data.get("tag_name") or "").strip()
    version = tag.lstrip("vV")
    if not parse_version(version):
        raise UpdateError("发布标签缺少可识别的版本号")
    body = str(data.get("body") or "")
    asset = pick_asset(data.get("assets") or [], version)
    return {
        "tag": tag,
        "version": version,
        "name": str(data.get("name") or tag),
        "published_at": str(data.get("published_at") or ""),
        "html_url": str(data.get("html_url") or RELEASES_PAGE),
        "notes": body[:_MAX_NOTES],
        "asset": asset,
        "sha256": extract_sha256(body),
    }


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
        info = check_latest()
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
        return _job["state"] in ("downloading", "verifying", "applying")


def auto_supported() -> bool:
    """是否具备「退出后自动替换」条件：Windows + PyInstaller 冻结运行。"""
    return os.name == "nt" and bool(getattr(sys, "frozen", False))


def _public_latest(info: dict | None) -> dict | None:
    """下发前端的最新版本信息，去掉下载地址与校验值等服务端字段。"""
    if not info:
        return None
    asset = info.get("asset") or None
    return {
        "tag": info.get("tag") or "",
        "version": info.get("version") or "",
        "name": info.get("name") or "",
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
    return {
        "current": app_version,
        "auto_supported": auto_supported(),
        "platform": sys.platform,
        "frozen": bool(getattr(sys, "frozen", False)),
        "interval_hours": CHECK_INTERVAL_SEC // 3600,
        "last_check_at": float(state.get("last_check_at") or 0),
        "checking": is_checking(),
        "latest": _public_latest(latest),
        "has_update": has_update,
        "upgradable": bool(has_update and asset and sha),
        "job": job,
        "releases_page": RELEASES_PAGE,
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
        raise UpdateError("该版本缺少 Windows 安装包或 SHA256，请到发布页手动下载")
    if not auto_supported():
        raise UpdateError("仅 Windows 绿色版支持自动升级，请到发布页手动下载")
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


def _download_worker(info: dict, target: Path) -> None:
    """后台下载并校验；失败时清理半成品，任务状态置 error。"""
    asset = info["asset"]
    expected = str(info.get("sha256") or "").lower()
    part = target.with_name(target.name + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    received = 0
    headers = {"User-Agent": f"LiveDataDeck/{app_version}"}
    try:
        with httpx.Client(timeout=DOWNLOAD_TIMEOUT, follow_redirects=True) as client:
            with client.stream("GET", asset["url"], headers=headers) as resp:
                if resp.status_code >= 400:
                    raise UpdateError(f"下载失败（HTTP {resp.status_code}）")
                total = int(resp.headers.get("content-length") or asset.get("size") or 0)
                with part.open("wb") as f:
                    for chunk in resp.iter_bytes(256 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        digest.update(chunk)
                        received += len(chunk)
                        pct = int(received * 100 / total) if total else 0
                        _set_job(progress=min(pct, 99), received=received, total=total)
        _set_job(state="verifying", progress=100, message="正在校验升级包")
        if digest.hexdigest() != expected:
            raise UpdateError("升级包 SHA256 校验失败，已删除，请重试或到发布页手动下载")
        os.replace(part, target)
        _set_job(state="ready", progress=100, received=received, total=received,
                 message="升级包已下载并通过校验", error="")
    except UpdateError as e:
        _cleanup(part)
        _set_job(state="error", message="", error=str(e))
    except Exception as e:
        _cleanup(part)
        _set_job(state="error", message="", error=f"下载失败：{e}")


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


_APPLY_PS1 = r"""param(
    [Parameter(Mandatory = $true)][int]$WaitPid,
    [Parameter(Mandatory = $true)][string]$Zip,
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
$tmp = Join-Path $env:TEMP ("ldd-update-" + [guid]::NewGuid().ToString("N"))
$backup = Join-Path $InstallDir ("_update_backup_" + (Get-Date -Format "yyyyMMddHHmmss"))

Get-ChildItem -LiteralPath $InstallDir -Directory -Filter "_update_backup_*" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

try {
    Expand-Archive -LiteralPath $Zip -DestinationPath $tmp -Force
    $pkg = Get-ChildItem -LiteralPath $tmp -Directory | Select-Object -First 1
    if (-not $pkg) { throw "package root folder missing" }
    $src = $pkg.FullName
    Write-Log "package extracted to $src"

    New-Item -ItemType Directory -Force -Path $backup | Out-Null
    Move-Item -LiteralPath (Join-Path $InstallDir "_internal") -Destination (Join-Path $backup "_internal")
    Copy-Item -LiteralPath $exePath -Destination (Join-Path $backup $ExeName) -Force
    Write-Log "old files backed up to $backup"

    Copy-Item -LiteralPath (Join-Path $src "_internal") -Destination (Join-Path $InstallDir "_internal") -Recurse -Force
    Copy-Item -LiteralPath (Join-Path $src "LiveDataDeck.exe") -Destination $exePath -Force
    foreach ($name in @("使用说明.txt", "LICENSE", "NOTICE")) {
        $from = Join-Path $src $name
        if (Test-Path -LiteralPath $from) {
            Copy-Item -LiteralPath $from -Destination (Join-Path $InstallDir $name) -Force
        }
    }
    Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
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
    Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
}
finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $Zip -Force -ErrorAction SilentlyContinue
}

if (Test-Path -LiteralPath $exePath) {
    Start-Process -FilePath $exePath -WorkingDirectory $InstallDir
    Write-Log "restarted $ExeName"
}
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
    """
    flags = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
             | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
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


def apply_update() -> dict:
    """校验已下载的升级包，拉起替换脚本并确认启动；调用方随后负责服务停机。"""
    if not auto_supported():
        raise UpdateError("仅 Windows 绿色版支持自动升级，请到发布页手动下载")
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

    install_dir = Path(sys.executable).resolve().parent
    _probe_writable(install_dir)
    script = _write_apply_script()
    cmd = [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-WindowStyle", "Hidden", "-File", str(script),
        "-WaitPid", str(os.getpid()),
        "-Zip", str(zip_path),
        "-InstallDir", str(install_dir),
        "-ExeName", Path(sys.executable).name,
    ]
    proc = _launch_apply(cmd, install_dir)
    if not _wait_apply_started(download_dir() / _APPLY_LOG, _APPLY_START_TIMEOUT):
        # 脚本没起来就不能停服务：停掉可能的僵尸子进程，保留升级包供重试
        try:
            proc.kill()
        except OSError:
            pass
        _cleanup(script)
        raise UpdateError("替换脚本没有成功启动，程序未退出；请重试，或到发布页手动下载升级")
    _set_job(state="applying", progress=100,
             message="正在退出并替换文件，程序即将自动重启")
    return {"ok": True, "message": "正在退出并替换文件，程序即将自动重启"}
