"""FastAPI 服务：REST API + WebSocket 实时推送 + 静态 Web UI 托管。

应用实例由 create_app() 组装，所有路由都写在它里面；Manager 的起停挂在 lifespan 上。
安全约定：凡是「打开文件/目录」和「按路径读文件」的接口都不接受前端传路径，路径一律
由服务端配置或 meta 派生，resolve 之后再校验仍落在合法目录内，防目录穿越；SESSDATA、
LLM Key 只在服务端使用，下发给前端前一律脱敏。
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from recorder import __version__ as app_version
from recorder import activity
from recorder import analysis as analysis_mod
from recorder import auto_update as auto_update_mod
from recorder import animated_report as animated_mod
from recorder import animated_video as animated_video_mod
from recorder import autostart as autostart_mod
from recorder import dedup as dedup_mod
from recorder import highlights as highlights_mod
from recorder import llm_analyze as llm_mod
from recorder import media as media_mod
from recorder import notify as notify_mod
from recorder import onboarding_demo as onboarding_mod
from recorder import report as report_mod
from recorder import storage as storage_mod
from recorder import updater as updater_mod
from recorder import video_recorder as vr_mod
from recorder import bili_login as bili_login_mod
from recorder import danmaku_style as ds_mod
from recorder.config import LLM_MODES, WEB_DIR
from recorder.manager import RecorderManager
from recorder.session import verify_sessdata
from recorder.theme import (CARD_META, CARD_COLS_CHOICES, COLOR_META,
                            FONT_SCALES, ORIENTATION_META, ORIENTATIONS,
                            RANK_META, SECTION_META,
                            ReportTheme, WIDTH_CHOICES, coerce_theme)
from recorder import following as following_mod
from recorder import fonts as fonts_mod
from server.schemas import (AnalysisIn, CaredUserIn, CookieTestIn, DedupBatchIn,
                            DedupIn, EcgSeekIn, LlmTestIn, MailTestIn, ReportIn,
                            TargetIn, TargetPatch, TargetsBulkIn, VideoAiIn,
                            VideoCutIn, VideoSessionIn)

PREVIEW_BYTES = 256 * 1024   # 大文件只从尾部读 256KB
PREVIEW_MAX_LINES = 500

# 页内预览：单段最长 300 秒，临时 MP4 保留 2 小时；键值含源文件大小与 mtime，
# 录制中的分段续写后会自然失效重建
PREVIEW_MAX_SEC = 300
PREVIEW_TTL_SEC = 2 * 3600
_PREVIEW_ROOT = Path(tempfile.gettempdir()) / "ldd_preview"
_PREVIEW_LOCKS: dict[str, asyncio.Lock] = {}


def _preview_gc() -> None:
    """清掉过期的预览临时文件；失败不影响本次预览。"""
    cutoff = time.time() - PREVIEW_TTL_SEC
    try:
        for f in _PREVIEW_ROOT.glob("*.mp4"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                continue
    except OSError:
        return


def _preview_path(src: Path, start_sec: float, duration_sec: float) -> Path:
    """预览缓存路径：源路径 + 大小 + mtime + 区间做哈希，同源同区间复用。"""
    try:
        st = src.stat()
        raw = (f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}"
               f"|{start_sec:.1f}|{duration_sec:.1f}")
    except OSError:
        raw = f"{src.resolve()}|{start_sec:.1f}|{duration_sec:.1f}"
    key = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return _PREVIEW_ROOT / f"{key}.mp4"


def _reveal_in_os(target: Path) -> None:
    """在本机文件管理器中打开目录；给的是文件则打开父目录并选中该文件。

    本机自部署工具：仅由后端依据运行时 current_file 拼路径调用，不接受前端传路径。
    Windows 下 explorer.exe 无论成功与否退出码恒为 1，不能据此判错。
    """
    if sys.platform == "win32":
        if target.is_dir():
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["explorer.exe", f"/select,{target}"])
    elif sys.platform == "darwin":
        args = ["open", "-R", str(target)] if target.is_file() else ["open", str(target)]
        subprocess.Popen(args)
    else:
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            raise OSError("当前服务没有可用的图形桌面，请通过 SSH 隧道或文件管理器访问该目录")
        opener = shutil.which("xdg-open")
        if not opener:
            raise OSError("未找到 xdg-open，无法打开文件管理器")
        subprocess.Popen([opener, str(target.parent if target.is_file() else target)])


def _authority(value: str, *, origin: bool = False):
    """解析 Host / Origin；返回 (主机名, 端口)，畸形端口或用户信息视为无效。"""
    text = (value or "").strip()
    if not text:
        return "", None
    try:
        parsed = urlsplit(text if origin else "//" + text)
        if parsed.username is not None or parsed.password is not None:
            return "", None
        if not origin and (parsed.path or parsed.query or parsed.fragment):
            return "", None
        hostname = (parsed.hostname or "").rstrip(".").lower()
        return hostname, parsed.port
    except ValueError:
        return "", None


def _hostname(value: str) -> str:
    """从 Host / Origin / 环境变量条目中取小写主机名。"""
    return _authority(value, origin="://" in value)[0]


def _allowed_hosts(access_host: str) -> set[str]:
    """本机模式只认回环；监听局域网时额外接受私网 IP 和本机主机名。"""
    allowed = {"localhost", "127.0.0.1", "::1"}
    if access_host not in ("127.0.0.1", "::1", "localhost", "0.0.0.0", "::"):
        allowed.add(_hostname(access_host))
    if access_host not in ("127.0.0.1", "::1", "localhost"):
        allowed.add(socket.gethostname().lower().rstrip("."))
        try:
            allowed.add(socket.getfqdn().lower().rstrip("."))
        except OSError:
            pass
    extra = os.environ.get("LDD_ALLOWED_HOSTS", "")
    allowed.update(_hostname(item) for item in extra.split(",") if item.strip())
    allowed.discard("")
    return allowed


def _host_allowed(host_header: str, access_host: str, allowed: set[str]) -> bool:
    hostname = _hostname(host_header)
    if not hostname:
        return False
    if hostname in allowed:
        return True
    if access_host in ("127.0.0.1", "::1", "localhost"):
        return False
    try:
        return ipaddress.ip_address(hostname).is_private
    except ValueError:
        return False


def _origin_allowed(origin: str, host_header: str) -> bool:
    """浏览器 Origin 与当前 Host 同源才放行；无 Origin 的命令行调用不受限。"""
    if not origin or origin.lower() == "null":
        return not origin
    try:
        parsed_origin = urlsplit(origin)
    except ValueError:
        return False
    if parsed_origin.scheme not in ("http", "https"):
        return False
    origin_host, origin_port = _authority(origin, origin=True)
    host_name, host_port = _authority(host_header)
    if not origin_host or not host_name or origin_host != host_name:
        return False
    default_port = 443 if parsed_origin.scheme == "https" else 80
    return ((origin_port or default_port)
            == (host_port or default_port))


def _install_access_guard(app: FastAPI, access_host: str) -> set[str]:
    """拦掉异常 Host 和跨源请求，降低 DNS rebinding / 恶意网页调用本机接口的风险。"""
    allowed = _allowed_hosts(access_host)

    @app.middleware("http")
    async def access_guard(request, call_next):
        host = request.headers.get("host", "")
        if not _host_allowed(host, access_host, allowed):
            return JSONResponse({"detail": "非法 Host"}, status_code=400)
        origin = request.headers.get("origin", "")
        if origin and not _origin_allowed(origin, host):
            return JSONResponse({"detail": "跨站请求已拒绝"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    return allowed


def _ws_allowed(ws: WebSocket, access_host: str, allowed: set[str]) -> bool:
    host = ws.headers.get("host", "")
    origin = ws.headers.get("origin", "")
    return (_host_allowed(host, access_host, allowed)
            and (not origin or _origin_allowed(origin, host)))


def create_app(*, access_host: str = "127.0.0.1") -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        mgr = RecorderManager()
        # 上一次教程中途退出可能留下演示目录，启动先清一次
        with contextlib.suppress(OSError):
            onboarding_mod.cleanup_demo(
                mgr.settings.records_dir, mgr.settings.weak_dir,
                mgr.settings.video_path())
        await mgr.start()
        app.state.mgr = mgr
        # 开机自启动：配置为开启时按当前路径重写，程序目录移动后无需重新保存设置
        try:
            autostart_mod.sync(mgr.settings.autostart)
        except OSError as e:
            mgr.bus.log("warning", f"同步开机自启动失败：{e}")
        # 上次升级被强杀或走了手动替换时会留下备份 / 暂存目录，启动先清一遍
        with contextlib.suppress(Exception):
            updater_mod.sweep_leftovers()
        # 每天最多一次的静默更新检查；失败不影响服务，也不阻塞启动
        updater_mod.start_auto_check()
        coordinator = auto_update_mod.IdleUpdateCoordinator(
            lambda: mgr.settings, mgr.idle_reasons,
            getattr(app.state, "request_shutdown", None),
            getattr(app.state, "request_restart", None))
        app.state.update_coordinator = coordinator
        coordinator.start()
        try:
            yield
        finally:
            await coordinator.stop()
            await mgr.shutdown()

    app = FastAPI(title="B站直播弹幕录制器", version=app_version, lifespan=lifespan)

    @app.middleware("http")
    async def update_activity_guard(request, call_next):
        """登记耗时操作，并在升级最后切换前拒绝新增录制 / 生成任务。"""
        kind = activity.sensitive_request(request.method, request.url.path)
        if not kind:
            return await call_next(request)
        if not activity.try_begin(kind):
            return JSONResponse({"detail": "即将升级，请稍后再试"}, status_code=409)
        try:
            return await call_next(request)
        finally:
            activity.end(kind)

    ws_allowed_hosts = _install_access_guard(app, access_host)
    boot_id = uuid.uuid4().hex

    def mgr() -> RecorderManager:
        return app.state.mgr

    # 烧录弹幕版导出的进程内任务表：key = "<vup>/<session base>"
    _export_jobs: dict[str, dict] = {}

    # 关注列表全量缓存：全量搜索首次抓取约数秒，10 分钟内复用；SESSDATA 变更自动失效
    _follow_cache: dict = {"key": "", "at": 0.0, "items": [],
                           "index": [], "total": 0}
    _follow_lock = asyncio.Lock()
    _FOLLOW_CACHE_TTL = 600.0

    # 状态
    @app.get("/api/state")
    async def get_state():
        """全量运行态快照，前端定时轮询（房间列表、录制状态、日志条数等）。"""
        return {**mgr().snapshot(), "boot_id": boot_id}

    @app.get("/api/logs")
    async def get_logs(limit: int = Query(300, ge=1, le=1000)):
        """取最近日志，同时给出日志目录；目录取自服务端配置，不吃前端路径。"""
        return {"logs": mgr().bus.recent_logs(limit),
                "dir": str(mgr().settings.log_path())}

    @app.post("/api/logs/open-folder")
    async def open_log_folder():
        """在文件管理器中打开日志保存目录。路径由服务端配置派生，不接受前端传参。"""
        target = mgr().settings.log_path().resolve()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"日志目录无法创建：{e}")
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, _reveal_in_os, target)
        except (OSError, subprocess.SubprocessError) as e:
            raise HTTPException(status_code=500, detail=f"无法打开文件管理器：{e}")
        return {"ok": True, "path": str(target)}

    @app.post("/api/data/open-folder")
    async def open_data_folder():
        """在文件管理器中打开数据保存根目录。路径由服务端配置派生，不接受前端传参。"""
        target = mgr().settings.data_path().resolve()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"数据目录无法创建：{e}")
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, _reveal_in_os, target)
        except (OSError, subprocess.SubprocessError) as e:
            raise HTTPException(status_code=500, detail=f"无法打开文件管理器：{e}")
        return {"ok": True, "path": str(target)}

    # 字体资源：预设只接受固定 ID；自定义文件只能来自当前已保存配置。
    _FONT_MEDIA = {
        ".ttf": "font/ttf", ".otf": "font/otf", ".ttc": "font/collection",
        ".woff": "font/woff", ".woff2": "font/woff2",
    }

    def _font_response(path: Path, *, download_name: str = "") -> FileResponse:
        if not path.is_file():
            raise HTTPException(status_code=404, detail="字体文件不可用")
        return FileResponse(
            path, media_type=_FONT_MEDIA.get(path.suffix.lower(), "application/octet-stream"),
            filename=download_name or None,
            headers={"Cache-Control": "no-cache"})

    @app.get("/api/fonts/presets")
    async def font_presets():
        """四类设置共用的五款字体选项。"""
        return {"fonts": fonts_mod.preset_meta()}

    @app.get("/api/fonts/preset/{key}")
    async def preset_font_file(key: str):
        """读取固定内置字体；微软雅黑没有可下载文件。"""
        preset = fonts_mod.get_preset(key)
        if preset is None or preset.system_only or preset.path is None:
            raise HTTPException(status_code=404, detail="没有可下载的内置字体")
        return _font_response(preset.path)

    @app.get("/api/fonts/ui-file")
    async def ui_font_file():
        """只读取设置中已保存的界面字体，不接受查询参数指定路径。"""
        value = mgr().settings_store.settings.ui_font
        path = fonts_mod.resolve_font_path(value) if value else None
        if path is None or fonts_mod.get_preset(value) is not None:
            raise HTTPException(status_code=404, detail="当前没有自定义界面字体")
        return _font_response(path)

    @app.get("/api/fonts/danmaku-file")
    async def danmaku_font_file():
        """只读取弹幕样式中已保存的自定义字体。"""
        value = ds_mod.get_store().style.font_file
        if not value or fonts_mod.get_preset(value) is not None:
            raise HTTPException(status_code=404, detail="当前没有自定义弹幕字体")
        path = fonts_mod.resolve_font_path(value, default_noto=False)
        if path is None:
            raise HTTPException(status_code=404, detail="字体文件不可用")
        return _font_response(path)

    # 设置
    @app.put("/api/settings")
    async def put_settings(patch: dict):
        """按 patch 更新设置；注意空字符串=不修改（先 strip 再判真值，防纯空格清空凭证），
        校验失败 400，成功返回脱敏后的设置。"""
        try:
            s = await mgr().apply_settings(patch)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return s.public_dict()

    @app.post("/api/settings/test-cookie")
    async def test_cookie(body: CookieTestIn):
        """测试 SESSDATA 是否有效；本次没带就回退已保存的，两者皆空按「未填写」返回。"""
        sessdata = body.sessdata
        if sessdata is None:
            sessdata = mgr().settings.effective_sessdata()
        if not sessdata.strip():
            return {"ok": False, "message": "未填写 SESSDATA"}
        return await asyncio.to_thread(verify_sessdata, sessdata)

    # B 站扫码登录：凭证只在服务端流转，确认后直接保存，不回传浏览器
    @app.post("/api/bili-qrcode/generate")
    async def bili_qr_generate():
        """生成登录二维码；B 站接口异常时 502。"""
        try:
            return await asyncio.to_thread(bili_login_mod.generate_qr)
        except bili_login_mod.BiliLoginError as e:
            raise HTTPException(status_code=502, detail=str(e))

    @app.get("/api/bili-qrcode/poll")
    async def bili_qr_poll(qrcode_key: str):
        """轮询扫码状态；成功时后端立即保存凭证，响应只含状态与脱敏设置。"""
        try:
            result = await asyncio.to_thread(bili_login_mod.poll_qr, qrcode_key)
        except bili_login_mod.BiliLoginError as e:
            raise HTTPException(status_code=502, detail=str(e))
        if result.get("status") != "success":
            return result
        sessdata = str(result.pop("sessdata", "") or "")
        if not sessdata:
            return {"status": "error",
                    "message": "已确认登录但未取到 SESSDATA，请刷新二维码重试"}
        try:
            saved = await mgr().apply_settings({"sessdata": sessdata})
        except (OSError, ValueError) as e:
            raise HTTPException(
                status_code=500,
                detail=f"登录凭证保存失败：{type(e).__name__}，请检查配置目录后重试")
        finally:
            sessdata = ""
        env_override = bool(os.environ.get("SESSDATA", "").strip())
        return {"status": "success", "saved": True,
                "env_override": env_override,
                "message": ("扫码凭证已写入设置，但 .env / 环境变量 SESSDATA "
                            "仍优先，请删除该变量后重启服务才能使用新凭证"
                            if env_override else "扫码成功，登录凭证已保存"),
                "settings": saved.public_dict()}

    @app.post("/api/settings/test-llm")
    async def test_llm(body: LlmTestIn):
        """探活 OpenAI 兼容接口；Key 没传就用已保存的，缺 Key 直接回失败，
        配置不当 400，连不通只在响应体里回消息、不抛错。"""
        s = mgr().settings
        key = (body.api_key or "").strip() or s.llm_api_key
        if not key.strip():
            return {"ok": False, "message": "未填写 API Key"}
        try:
            return await llm_mod.test_connection(
                base_url=body.base_url, api_key=key, model=body.model)
        except llm_mod.LLMConfigError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except llm_mod.LLMRuntimeError as e:
            return {"ok": False, "message": str(e)}

    @app.post("/api/settings/test-mail")
    async def test_mail(body: MailTestIn):
        """按当前表单值（缺省或授权码留空回退已保存配置）试发一封测试邮件。"""
        from dataclasses import replace

        patch: dict = {}
        if body.smtp_host is not None:
            patch["mail_smtp_host"] = body.smtp_host
        if body.smtp_port is not None:
            patch["mail_smtp_port"] = body.smtp_port
        if body.security is not None:
            patch["mail_security"] = body.security
        if body.username is not None:
            patch["mail_username"] = body.username
        if body.password is not None and body.password.strip():
            patch["mail_password"] = body.password.strip()
        if body.mail_from is not None:
            patch["mail_from"] = body.mail_from
        if body.mail_to is not None:
            patch["mail_to"] = body.mail_to
        trial = replace(mgr().settings, **patch)
        try:
            return await asyncio.to_thread(
                notify_mod.send_mail, trial,
                "Live Data Deck 测试邮件",
                "这是一封来自 Live Data Deck 的测试邮件，收到说明 SMTP 配置可用。")
        except notify_mod.MailConfigError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except notify_mod.MailSendError as e:
            return {"ok": False, "message": str(e)}

    # 在线更新
    @app.get("/api/autostart/status")
    async def autostart_status():
        """返回当前平台的真实自启能力；探测失败不影响设置页其它部分。"""
        try:
            return await asyncio.to_thread(autostart_mod.info)
        except Exception as e:
            return {"supported": False, "platform": sys.platform,
                    "enabled": False, "active": None, "scope": "",
                    "linger": None, "reason": f"无法检查开机自启状态：{e}",
                    "detail": "", "command": ""}

    @app.get("/api/update/status")
    async def update_status():
        """更新状态只读本地缓存，不访问更新源，前端可放心轮询。"""
        data = updater_mod.status()
        coordinator = getattr(app.state, "update_coordinator", None)
        if coordinator is not None:
            data["auto_idle"] = coordinator.snapshot()
        else:
            data["auto_idle"] = {
                "enabled": bool(mgr().settings.auto_update_idle),
                "supported": False, "idle": True, "reasons": [],
                "idle_seconds": 0, "required_idle_seconds": 60,
                "phase": "disabled", "detail": "自动升级尚未启动",
                "retry_at": None, "maintenance": False}
        return data

    @app.post("/api/update/check")
    async def update_check():
        """手动检查更新，忽略每日节流；按设置自动或固定 GitHub / Gitee，失败按 502 返回可读提示。"""
        try:
            return await asyncio.to_thread(updater_mod.refresh)
        except updater_mod.UpdateError as e:
            raise HTTPException(status_code=502, detail=str(e))

    @app.post("/api/update/download")
    async def update_download():
        """开始后台下载并校验升级包，立即返回任务状态供前端轮询。"""
        try:
            return updater_mod.start_download()
        except updater_mod.UpdateError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/update/apply")
    async def update_apply():
        """校验升级包后启动后台解压，解压完成由后台线程拉起替换脚本并触发停机。

        替换脚本依赖 run.py 注册的优雅停机回调；没有该回调（例如被其他
        ASGI 启动器托管）时不启动脚本，要求用户手动升级，避免脚本空等到超时。
        校验含整包 SHA256，放线程池执行；解压进度通过状态接口轮询，不阻塞事件循环。
        """
        shutdown = getattr(app.state, "request_shutdown", None)
        if shutdown is None:
            raise HTTPException(status_code=400,
                                detail="当前启动方式不支持自动重启，请手动关闭程序后重新打开")
        owner = f"manual:{uuid.uuid4().hex}"

        def manual_guard() -> bool:
            if activity.active_reasons() or mgr().idle_reasons():
                return False
            if not activity.enter_maintenance(owner):
                return False
            if activity.active_reasons() or mgr().idle_reasons():
                activity.leave_maintenance(owner)
                return False
            return True

        restart = getattr(app.state, "request_restart", None)
        try:
            job = await asyncio.to_thread(
                updater_mod.apply_update, shutdown, manual_guard, restart,
                access_host, int(getattr(app.state, "listen_port", 8787)),
                lambda: activity.leave_maintenance(owner))
        except updater_mod.UpdateError as e:
            activity.leave_maintenance(owner)
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True, "job": job}

    @app.post("/api/restart")
    async def restart_service():
        """先准备独立重启进程，再由入口触发优雅停机；不支持的托管方式返回 400。"""
        restart = getattr(app.state, "request_restart", None)
        if restart is None:
            raise HTTPException(status_code=400,
                                detail="当前启动方式不支持网页重启，请手动关闭程序后重新打开")
        if getattr(app.state, "restart_requested", False):
            return {"ok": True}
        app.state.restart_requested = True
        try:
            await asyncio.to_thread(restart)
        except OSError as e:
            app.state.restart_requested = False
            raise HTTPException(status_code=500, detail=f"无法启动重启守护进程：{e}") from e
        except RuntimeError as e:
            app.state.restart_requested = False
            raise HTTPException(status_code=400, detail=str(e)) from e
        return {"ok": True}

    # 房间管理
    def _target_payload(t) -> dict:
        """Target 序列化（含房间级覆盖项；dataclass 新增字段自动带上）。"""
        from dataclasses import asdict
        d = asdict(t)
        d.pop("added_at", None)
        return d

    @app.get("/api/targets")
    async def list_targets():
        """已配置房间清单，附带各自的房间级覆盖项。"""
        return {"targets": [
            {"room_id": t.room_id, "vup": t.vup, "enabled": t.enabled,
             "record_video": t.record_video, "notify": t.notify,
             "mail_notify": t.mail_notify,
             "added_at": t.added_at,
             "overrides": {
                 "record_sc": t.record_sc,
                 "record_gifts": t.record_gifts,
                 "record_guards": t.record_guards,
                 "record_moderation": t.record_moderation,
                 "filter_pure_emoticon": t.filter_pure_emoticon,
                 "anonymize": t.anonymize,
                 "sanitize_text": t.sanitize_text,
                 "video_qn": t.video_qn,
                 "llm_auto_analyze": t.llm_auto_analyze,
             }}
            for t in mgr().target_store.targets]}

    @app.post("/api/targets", status_code=201)
    async def add_target(body: TargetIn):
        """新增一个房间（201）；room_id 非法或重复等校验失败 400。"""
        try:
            t = await mgr().add_target(
                body.room_id, body.vup.strip(), body.enabled,
                record_video=body.record_video, notify=body.notify,
                mail_notify=body.mail_notify)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return _target_payload(t)

    @app.put("/api/targets/{room_id}")
    async def update_target(room_id: int, body: TargetPatch):
        """改房间及覆盖项（overrides 里显式 null = 恢复跟随全局）；房间不存在 404，取值非法 400。"""
        try:
            t = await mgr().update_target(
                room_id, body.vup, body.enabled,
                record_video=body.record_video, notify=body.notify,
                mail_notify=body.mail_notify, overrides=body.overrides)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return _target_payload(t)

    @app.delete("/api/targets/{room_id}")
    async def delete_target(room_id: int):
        """删除房间；不在运行表中时 404。"""
        if room_id not in mgr().runtimes:
            raise HTTPException(status_code=404, detail="房间不存在")
        await mgr().remove_target(room_id)
        return {"ok": True}

    @app.post("/api/targets/bulk", status_code=201)
    async def add_targets_bulk(body: TargetsBulkIn):
        """从关注列表批量导入：跳过已存在，新增房间错峰启动。"""
        pairs = [(i.room_id, i.vup.strip()) for i in body.items]
        new, skipped, started = await mgr().add_targets_bulk(
            pairs, body.enabled)
        return {
            "added": [{"room_id": t.room_id, "vup": t.vup} for t in new],
            "skipped": skipped,
            "started": started,
        }

    # B 站关注列表（需登录态，分页）
    @app.get("/api/followings")
    async def list_followings(page: int = 1):
        """分页读关注列表，并标出哪些已加入、是否启用；未配置 SESSDATA 400，
        页码越界 400，凭证失效 401，B 站侧异常 502。"""
        sd = mgr().settings.effective_sessdata()
        if not sd.strip():
            raise HTTPException(
                status_code=400,
                detail="尚未配置 SESSDATA：关注列表属于账号私有数据，"
                       "游客模式无法读取，请先到「设置」页填写登录凭证")
        if not 1 <= page <= following_mod.MAX_PAGE:
            raise HTTPException(status_code=400, detail="页码非法")
        try:
            data = await asyncio.to_thread(
                following_mod.fetch_followed_page, sd, page)
        except following_mod.FollowingError as e:
            if e.code == 400:
                status = 400
            elif e.code in (-101, -111):
                status = 401
            else:
                status = 502
            raise HTTPException(status_code=status, detail=str(e))
        existing = {t.room_id: t for t in mgr().target_store.targets}
        out = []
        for it in data["items"]:
            t = existing.get(it["room_id"])
            out.append({**it, "added": t is not None,
                        "enabled": bool(t.enabled) if t else False})
        return {
            "page": data["page"],
            "page_size": data["page_size"],
            "total": data["total"],
            "total_page": data["total_page"],
            "live_count": data["live_count"],
            "has_more": data["page"] < data["total_page"],
            "items": out,
        }

    # 关注列表全量搜索（支持模糊、拼音与首字母）
    @app.get("/api/followings/search")
    async def search_followings(q: str = "", live_only: bool = False,
                                hide_added: bool = False,
                                refresh: bool = False):
        """在账号全部关注里搜索，不受分页已加载限制。

        首次调用会并发抓全量关注并缓存 10 分钟；refresh=true 强制重抓。
        未配置 SESSDATA 400，关键词为空 400，凭证失效 401，B 站侧异常 502。
        """
        sd = mgr().settings.effective_sessdata()
        if not sd.strip():
            raise HTTPException(
                status_code=400,
                detail="尚未配置 SESSDATA：关注列表属于账号私有数据，"
                       "游客模式无法读取，请先到「设置」页填写登录凭证")
        query = (q or "").strip()
        if not query:
            raise HTTPException(status_code=400, detail="搜索关键词不能为空")

        key = hashlib.sha256(sd.encode("utf-8")).hexdigest()
        async with _follow_lock:
            now = time.time()
            hit = (not refresh and _follow_cache["key"] == key
                   and now - _follow_cache["at"] <= _FOLLOW_CACHE_TTL)
            if not hit:
                try:
                    data = await asyncio.to_thread(
                        following_mod.fetch_all_followed, sd)
                except following_mod.FollowingError as e:
                    if e.code == 400:
                        status = 400
                    elif e.code in (-101, -111):
                        status = 401
                    else:
                        status = 502
                    raise HTTPException(status_code=status, detail=str(e))
                index = await asyncio.to_thread(
                    following_mod.build_search_index, data["items"])
                _follow_cache.update(
                    key=key, at=time.time(), items=data["items"],
                    index=index, total=data["total"])
            items = _follow_cache["items"]
            index = _follow_cache["index"]
            total = _follow_cache["total"]
            scanned_at = int(_follow_cache["at"])

        matched = following_mod.search_followings(items, index, query)
        existing = {t.room_id: t for t in mgr().target_store.targets}
        out = []
        for it in matched:
            t = existing.get(it["room_id"])
            if hide_added and t is not None:
                continue
            if live_only and it["live_status"] != 1:
                continue
            out.append({**it, "added": t is not None,
                        "enabled": bool(t.enabled) if t else False})
        # 直播中排前；sort 稳定，同状态内保持接口原始顺序
        out.sort(key=lambda x: 0 if x["live_status"] == 1 else 1)
        return {
            "items": out,
            "total_match": len(out),
            "scanned": len(items),
            "total": total,
            "cached": hit,
            "scanned_at": scanned_at,
        }

    # 录制控制
    @app.post("/api/rooms/{room_id}/start")
    async def start_room(room_id: int):
        """启动单房间的弹幕录制；房间不存在 404。"""
        if room_id not in mgr().runtimes:
            raise HTTPException(status_code=404, detail="房间不存在")
        try:
            await mgr().start_room(room_id)
        except RuntimeError as e:
            if "即将升级" in str(e):
                raise HTTPException(status_code=409, detail=str(e)) from e
            raise
        return {"ok": True}

    @app.post("/api/rooms/{room_id}/stop")
    async def stop_room(room_id: int):
        """停止单房间的弹幕录制。"""
        await mgr().stop_room(room_id)
        return {"ok": True}

    @app.post("/api/rooms/{room_id}/open-folder")
    async def open_room_folder(room_id: int):
        """打开该房间当前弹幕文件所在目录（资源管理器中选中文件）。"""
        m = mgr()
        rt = m.runtimes.get(room_id)
        if rt is None:
            raise HTTPException(status_code=404, detail="房间不存在")
        if not rt.current_file:
            raise HTTPException(status_code=409,
                                detail="该房间当前没有弹幕文件（真实开播后才会生成）")
        base = m.settings.records_dir.resolve()
        target = (base / rt.vup / rt.current_file).resolve()
        # 防目录穿越：解析后必须仍位于 records 目录之内
        if target != base and base not in target.parents:
            raise HTTPException(status_code=400, detail="文件路径越界，拒绝打开")
        if not target.exists():
            # 极端竞态（文件名已分配但尚未落盘）：退回打开主播目录
            target = target.parent
            if not target.exists():
                raise HTTPException(status_code=404, detail="文件或目录尚未生成")
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, _reveal_in_os, target)
        except (OSError, subprocess.SubprocessError) as e:
            raise HTTPException(status_code=500, detail=f"无法打开文件管理器：{e}")
        return {"ok": True, "path": str(target)}

    @app.post("/api/start-all")
    async def start_all():
        """一键启动所有已启用房间，返回实际启动的数量。"""
        started = await mgr().start_all()
        return {"ok": True, "started": started}

    @app.post("/api/stop-all")
    async def stop_all():
        """一键停止全部房间。"""
        await mgr().stop_all()
        return {"ok": True}

    # 新手引导临时演示数据：教程结束后前端会删除，服务启动时也清一次
    @app.post("/api/onboarding/demo")
    async def create_onboarding_demo():
        """为教程造演示产物：弹幕记录 + 房管弱标签 + 一份视频场次（幂等：重调直接重建）。路径由服务端配置派生。"""
        try:
            info = await asyncio.to_thread(
                onboarding_mod.write_demo, mgr().settings.records_dir,
                mgr().settings.weak_dir, mgr().settings.video_path())
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"演示数据写入失败：{e}")
        return {"ok": True, **info}

    @app.delete("/api/onboarding/demo")
    async def delete_onboarding_demo():
        """删除 records / weak / video 下的演示目录；都不存在也返回 200（removed=false）。"""
        try:
            removed = await asyncio.to_thread(
                onboarding_mod.cleanup_demo, mgr().settings.records_dir,
                mgr().settings.weak_dir, mgr().settings.video_path())
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"演示数据删除失败：{e}")
        return {"ok": True, "removed": removed}

    # 录制文件
    def _base_dir(kind: str) -> Path:
        if kind == "records":
            return mgr().settings.records_dir
        if kind == "weak":
            return mgr().settings.weak_dir
        raise HTTPException(status_code=400, detail="kind 必须是 records 或 weak")

    def _safe_file(kind: str, rel: str) -> Path:
        """把前端传来的相对路径收敛到 records/weak 目录内：越界 403，非文件 404。"""
        base = _base_dir(kind).resolve()
        p = (base / rel).resolve()
        try:
            p.relative_to(base)
        except ValueError:
            raise HTTPException(status_code=403, detail="非法路径")
        if not p.is_file():
            raise HTTPException(status_code=404, detail="文件不存在")
        return p

    @app.get("/api/files")
    async def list_files():
        """扫描 records/weak 两个目录的 jsonl，按修改时间倒序返回。"""
        result = {}
        now = time.time()
        for kind, base in (("records", mgr().settings.records_dir),
                           ("weak", mgr().settings.weak_dir)):
            items = []
            if base.exists():
                for f in sorted(base.rglob("*.jsonl")):
                    try:
                        stat = f.stat()
                        items.append({
                            "vup": f.parent.name,
                            "name": f.name,
                            "path": str(f.relative_to(base)),
                            "size": stat.st_size,
                            "mtime": stat.st_mtime,
                            "age_hour": round((now - stat.st_mtime) / 3600, 1),
                            "deduped": f.name.endswith(".dedup.jsonl"),
                        })
                    except OSError:
                        continue
            result[kind] = sorted(items, key=lambda x: x["mtime"], reverse=True)
        return result

    @app.get("/api/files/preview")
    async def preview_file(kind: str, path: str,
                           limit: int = Query(200, ge=1, le=PREVIEW_MAX_LINES)):
        """预览单个 jsonl。路径先经 _safe_file 校验（越界 403 / 非文件 404）；
        文件过大时只从尾部读 PREVIEW_BYTES。"""
        p = _safe_file(kind, path)
        try:
            if p.stat().st_size <= PREVIEW_BYTES:
                text = p.read_text(encoding="utf-8", errors="replace")
                lines = text.splitlines()
            else:
                with p.open("rb") as f:
                    f.seek(-PREVIEW_BYTES, 2)
                    chunk = f.read().decode("utf-8", errors="replace")
                lines = chunk.splitlines()[1:]  # 丢掉首行可能截断的半行
        except OSError as e:
            raise HTTPException(status_code=500, detail=str(e))
        return {"path": path, "truncated": len(lines) > limit,
                "lines": lines[-limit:]}

    @app.get("/api/files/download")
    async def download_file(kind: str, path: str):
        """下载单个 jsonl；路径先经 _safe_file 校验。"""
        p = _safe_file(kind, path)
        return FileResponse(p, filename=p.name, media_type="application/x-jsonlines")

    # 关心用户名单
    @app.get("/api/cared-users")
    async def list_cared():
        """列出关心用户名单（做去重时用来豁免重复判定）。"""
        return {"cared_users": mgr().settings_store.list_cared()}

    @app.post("/api/cared-users", status_code=201)
    async def add_cared(body: CaredUserIn):
        """新增关心用户（201）；key 不合法 400。"""
        try:
            item = mgr().settings_store.add_cared(body.key, body.note)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        mgr().settings = mgr().settings_store.settings
        return item

    @app.delete("/api/cared-users/{key}")
    async def remove_cared(key: str):
        """按 key 移除；名单里没有该 key 时 404。"""
        if not mgr().settings_store.remove_cared(key):
            raise HTTPException(status_code=404, detail="名单中无此用户")
        mgr().settings = mgr().settings_store.settings
        return {"ok": True}

    # 数据分析
    @app.post("/api/analysis")
    async def run_analysis(body: AnalysisIn):
        """对选中的若干 jsonl 做本地统计分析；路径先经 _safe_file 校验，读取失败 500。"""
        files = [_safe_file(body.kind, rel) for rel in body.paths]
        try:
            return await asyncio.to_thread(analysis_mod.analyze_files, files)
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"读取失败: {e}")

    # 后处理去重
    def _do_dedup(rel: str, kind: str, window_sec: int, write: bool) -> dict:
        src = _safe_file(kind, rel)
        if src.name.endswith(".dedup.jsonl"):
            raise HTTPException(status_code=400,
                                detail="该文件已是去重结果，无需再次去重")
        cared = mgr().settings_store.cared_key_set()
        if write:
            return dedup_mod.run_dedup(src, cared, window_sec)
        return dedup_mod.preview_dedup(src, cared, window_sec)

    @app.post("/api/dedup/preview")
    async def dedup_preview(body: DedupIn):
        """只预览不改文件：给出会被移除的弹幕数与样例。"""
        return await asyncio.to_thread(
            _do_dedup, body.path, body.kind, body.window_sec, False)

    @app.post("/api/dedup/run")
    async def dedup_run(body: DedupIn):
        """执行去重并另存为 .dedup.jsonl（原文件不动）；已是去重结果的文件 400。"""
        return await asyncio.to_thread(
            _do_dedup, body.path, body.kind, body.window_sec, True)

    # 单场直播战报
    def _theme_payload(store=None):
        store = store or mgr().theme_store
        return {
            "theme": store.theme.public_dict(),
            "defaults": ReportTheme().public_dict(),
            "presets": store.presets(),
            "meta": {
                "colors": [{"key": k, "label": l} for k, l in COLOR_META],
                "sections": [{"key": k, "label": l} for k, l in SECTION_META],
                "ranks": [{"key": k, "label": l} for k, l in RANK_META],
                "cards": [{"key": k, "label": l} for k, l in CARD_META],
                "font_scales": list(FONT_SCALES),
                "fonts": fonts_mod.preset_meta(),
                "font_extensions": list(
                    fonts_mod.WEB_FONT_EXT if store.animated else fonts_mod.FONT_EXT),
                "widths": list(WIDTH_CHOICES),
                "card_cols": list(CARD_COLS_CHOICES),
                "orientations": [
                    {"key": k, "label": ORIENTATION_META[k]["label"],
                     "widths": list(ORIENTATION_META[k]["widths"]),
                     "card_cols": list(ORIENTATION_META[k]["card_cols"]),
                     "default_width": ORIENTATION_META[k]["default_width"],
                     "default_card_cols": ORIENTATION_META[k]["default_card_cols"]}
                    for k in ORIENTATIONS
                ],
            },
        }

    @app.get("/api/report-theme")
    async def get_report_theme():
        """读取当前战报主题及可选项 meta（配色/分区/尺寸/朝向等），供设置页渲染。"""
        return _theme_payload()

    @app.put("/api/report-theme")
    async def put_report_theme(body: dict):
        """更新战报主题；取值非法 400，返回更新后的主题。"""
        try:
            th = mgr().theme_store.update(body)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"theme": th.public_dict()}

    @app.delete("/api/report-theme")
    async def reset_report_theme():
        """把战报主题恢复默认。"""
        th = mgr().theme_store.reset()
        return {"theme": th.public_dict()}

    @app.post("/api/report-theme/preview")
    async def preview_report_theme(body: dict):
        """用提交的主题（不落盘）渲染内置样例战报，供设置页即时预览。"""
        try:
            th = coerce_theme(body, mgr().theme_store.theme)
            png = await asyncio.to_thread(report_mod.render_demo_png, th)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return Response(content=png, media_type="image/png",
                        headers={"Cache-Control": "no-store"})

    @app.get("/api/animated-report-theme")
    async def get_animated_report_theme():
        """读取动态战报独立主题；meta 与静态战报共用同一套选项定义。"""
        return _theme_payload(mgr().animated_theme_store)

    @app.put("/api/animated-report-theme")
    async def put_animated_report_theme(body: dict):
        """更新动态战报主题，不触碰静态 report_theme.json。"""
        try:
            th = mgr().animated_theme_store.update(body)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"theme": th.public_dict()}

    @app.delete("/api/animated-report-theme")
    async def reset_animated_report_theme():
        """恢复动态战报默认主题，静态主题保持不变。"""
        th = mgr().animated_theme_store.reset()
        return {"theme": th.public_dict()}

    @app.post("/api/animated-report-theme/preview")
    async def preview_animated_report_theme(body: dict):
        """用未保存的动态主题生成可播放样例 HTML，不访问真实录制文件。"""
        try:
            th = coerce_theme(body, mgr().animated_theme_store.theme, animated=True)
            html = await asyncio.to_thread(animated_mod.render_demo_html, th)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return Response(content=html, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    @app.get("/api/danmaku-style")
    async def get_danmaku_style():
        """读取弹幕样式及可选项 meta。"""
        st = ds_mod.get_store()
        return {"style": st.style.public_dict(),
                "defaults": ds_mod.DanmakuStyle().public_dict(),
                "meta": ds_mod.style_meta()}

    @app.put("/api/danmaku-style")
    async def put_danmaku_style(body: dict):
        """更新弹幕样式；取值非法 400。"""
        try:
            style = ds_mod.get_store().update(body)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"style": style.public_dict(), "meta": ds_mod.style_meta()}

    @app.delete("/api/danmaku-style")
    async def reset_danmaku_style():
        """把弹幕样式恢复默认。"""
        style = ds_mod.get_store().reset()
        return {"style": style.public_dict(), "meta": ds_mod.style_meta()}

    def _build_summary(rel: str, kind: str) -> dict:
        src = _safe_file(kind, rel)
        s = report_mod.summarize_file(src)
        sess = mgr().settings_store.settings.effective_sessdata()
        report_mod.enrich_online(s, sess)
        # 前端摘要不需要原始曲线点
        s["pop_points"] = len(s.pop("pop_series", []))
        s.pop("pop_series", None)
        s.pop("dm_bars", None)
        s.pop("top_texts", None)
        s.pop("top_sc", None)
        s.pop("medal_levels", None)
        return s

    @app.post("/api/report/summary")
    async def report_summary(body: ReportIn):
        """生成单场战报摘要（前端预览用，原始曲线点已剔除）。"""
        return await asyncio.to_thread(_build_summary, body.path, body.kind)

    @app.post("/api/report/image")
    async def report_image(body: ReportIn):
        """把单场 jsonl 直接渲染成战报 PNG，按当前主题出图。"""
        def gen() -> bytes:
            src = _safe_file(body.kind, body.path)
            s = report_mod.summarize_file(src)
            report_mod.enrich_online(
                s, mgr().settings_store.settings.effective_sessdata())
            return report_mod.render_png(s, theme=mgr().theme_store.theme)
        png = await asyncio.to_thread(gen)
        return Response(content=png, media_type="image/png",
                        headers={"Cache-Control": "no-store"})

    # 新标签页不能依赖 blob: URL（noopener / 浏览器进程隔离可能得到 about:blank）。
    # HTML 只在内存保留 10 分钟，令牌用 secrets 生成；不写临时文件、不落到日志。
    animated_tab_cache: dict[str, tuple[bytes, float]] = {}
    ANIMATED_TAB_TTL_SEC = 600

    def _remember_animated_html(html: bytes) -> str:
        """清理过期预览并保存当前 HTML，返回新标签页相对地址。"""
        import secrets
        import time

        now = time.time()
        for key, (_, created) in list(animated_tab_cache.items()):
            if now - created > ANIMATED_TAB_TTL_SEC:
                animated_tab_cache.pop(key, None)
        # 每场完整数据可能有几百 KB；内存预览最多保留 20 份，超出淘汰最旧记录
        if len(animated_tab_cache) >= 20:
            oldest = min(animated_tab_cache, key=lambda k: animated_tab_cache[k][1])
            animated_tab_cache.pop(oldest, None)
        token = secrets.token_urlsafe(24)
        animated_tab_cache[token] = (html, now)
        return f"/animated-report-view.html?token={token}"

    @app.post("/api/report/animated")
    async def report_animated(body: ReportIn, with_meta: bool = False):
        """生成真实场次的单文件动态战报 HTML，使用独立动态主题。

        with_meta=1 时同时返回标题所需的少量场次信息，避免前端再请求一次摘要、
        重复解析同一个大文件。默认仍直接返回 HTML，供下载与新标签打开。
        """
        def gen() -> tuple[bytes, dict]:
            src = _safe_file(body.kind, body.path)
            summary = report_mod.summarize_file(src)
            report_mod.enrich_online(
                summary, mgr().settings_store.settings.effective_sessdata())
            html = animated_mod.render_html(
                summary, theme=mgr().animated_theme_store.theme)
            meta = {key: summary.get(key) for key in (
                "anchor", "vup", "date", "live_start", "start_ts")}
            return html, meta

        try:
            html, meta = await asyncio.to_thread(gen)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if with_meta:
            return {"html": html.decode("utf-8"), "meta": meta,
                    "tab_url": _remember_animated_html(html)}
        return Response(content=html, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    @app.post("/api/report/animated/tab")
    async def create_animated_tab(body: ReportIn):
        """为真实场次生成一次性新标签页令牌，HTML 在内存中短期保存。"""
        import secrets
        import time

        def gen() -> bytes:
            src = _safe_file(body.kind, body.path)
            summary = report_mod.summarize_file(src)
            report_mod.enrich_online(
                summary, mgr().settings_store.settings.effective_sessdata())
            return animated_mod.render_html(
                summary, theme=mgr().animated_theme_store.theme)

        try:
            html = await asyncio.to_thread(gen)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"url": _remember_animated_html(html)}

    @app.get("/api/animated-video/status")
    async def animated_video_status():
        """探测自动 / 手动 MP4 出片所需的 ffmpeg 与系统浏览器。"""
        return await asyncio.to_thread(animated_video_mod.video_status)

    # 手动 MP4 任务只保存在内存：服务重启后不恢复，关闭弹窗也不取消。
    animated_mp4_jobs: dict[str, dict] = {}
    animated_mp4_lock = threading.Lock()

    @app.post("/api/report/animated/mp4")
    async def report_animated_mp4(body: ReportIn):
        """为任意合法历史场次创建 MP4 出片任务；同一场次运行中复用任务。"""
        src = _safe_file(body.kind, body.path)
        key = str(src.resolve())
        with animated_mp4_lock:
            # queued 与 running 都视为占用中，避免汇总大文件期间重复提交。
            for job in animated_mp4_jobs.values():
                if job.get("key") == key and job.get("status") in ("queued", "running"):
                    return {"job_id": job["id"], "status": job["status"],
                            "progress": job.get("progress", 0),
                            "total": job.get("total", 0), "reused": True}
            job_id = uuid.uuid4().hex
            job = {"id": job_id, "key": key, "status": "queued",
                   "progress": 0, "total": 0, "error": "", "result": None,
                   "created": time.time()}
            animated_mp4_jobs[job_id] = job
            # 最多保留最近 30 个完成任务，避免长期运行时无限增长
            finished = [j for j in animated_mp4_jobs.values()
                        if j["status"] in ("done", "error")]
            for old in sorted(finished, key=lambda j: j["created"])[:-30]:
                animated_mp4_jobs.pop(old["id"], None)

        def work() -> None:
            import tempfile

            with activity.busy("export"):
                _run_mp4_work()

        def _run_mp4_work() -> None:
            html_path: Path | None = None
            try:
                job["status"] = "running"
                summary = report_mod.summarize_file(src)
                report_mod.enrich_online(
                    summary, mgr().settings_store.settings.effective_sessdata())
                html = animated_mod.render_html(
                    summary, mgr().animated_theme_store.theme)
                fd, name = tempfile.mkstemp(prefix="ldd-manual-arp-", suffix=".html")
                html_path = Path(name)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(html)
                out_dir = mgr().settings.animated_report_path()
                safe_stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", src.parent.name)
                safe_stem = safe_stem.strip(" ._") or "report"
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                out = out_dir / (
                    f"animated_{safe_stem}_{src.stem}_{stamp}_"
                    f"{uuid.uuid4().hex[:6]}.mp4")
                n = 2
                while out.exists():
                    out = out_dir / (
                        f"animated_{safe_stem}_{src.stem}_{stamp}_"
                        f"{uuid.uuid4().hex[:6]}_{n}.mp4")
                    n += 1

                def progress(done: int, total: int) -> None:
                    job["progress"] = done
                    job["total"] = total

                result = animated_video_mod.render_mp4(
                    html_path, out, progress=progress)
                job["result"] = result
                job["status"] = "done"
                job["progress"] = result["frames"]
                job["total"] = result["frames"]
            except Exception as exc:
                job["status"] = "error"
                job["error"] = str(exc)[:600]
            finally:
                if html_path is not None:
                    try:
                        html_path.unlink()
                    except OSError:
                        pass

        # 独立线程而不是请求事件循环里的 create_task：请求结束或测试客户端
        # 关闭事件循环都不能连带取消出片；服务退出时未完成任务不做恢复。
        threading.Thread(target=work, name=f"animated-mp4-{job_id[:8]}",
                         daemon=True).start()
        return {"job_id": job_id, "status": "queued", "progress": 0,
                "total": 0, "reused": False}

    @app.get("/api/report/animated/mp4-job")
    async def latest_animated_mp4_job(path: str, kind: str = "records"):
        """按录制文件查找最近任务，供关闭后重新打开弹窗恢复状态。"""
        src = _safe_file(kind, path)
        key = str(src.resolve())
        matches = [job for job in animated_mp4_jobs.values() if job.get("key") == key]
        if not matches:
            # 首次打开是常态，返回空状态而不是让浏览器记录一条 404 资源错误。
            return {"status": "none"}
        job = max(matches, key=lambda item: item["created"])
        return {job_key: job.get(job_key) for job_key in (
            "id", "status", "progress", "total", "error", "result")}

    @app.get("/api/report/animated/mp4/{job_id}")
    async def get_report_animated_mp4(job_id: str):
        """查询手动出片进度；只返回当前任务自己的结果和错误。"""
        job = animated_mp4_jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="出片任务不存在或已过期")
        return {key: job.get(key) for key in (
            "id", "status", "progress", "total", "error", "result")}

    @app.get("/animated-report-view.html")
    async def view_animated_tab(token: str):
        """新标签页播放器；令牌过期或不存在时给出可读提示。"""
        import time

        item = animated_tab_cache.get(token)
        if item is None or time.time() - item[1] > ANIMATED_TAB_TTL_SEC:
            raise HTTPException(status_code=404,
                                detail="动态战报页面已过期，请回到录制文件重新打开")
        return Response(content=item[0], media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    @app.post("/api/report/animated/open-folder")
    async def open_animated_report_folder():
        """打开动态战报目录；路径只从服务端设置派生。"""
        target = mgr().settings.animated_report_path().resolve()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"动态战报目录无法创建：{e}")
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, _reveal_in_os, target)
        except (OSError, subprocess.SubprocessError) as e:
            raise HTTPException(status_code=500, detail=f"无法打开文件管理器：{e}")
        return {"ok": True, "path": str(target)}

    @app.post("/api/report/open-folder")
    async def open_report_folder():
        """打开自动战报保存目录。路径由服务端配置派生，不接受前端传参。"""
        target = mgr().settings.report_path().resolve()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"战报目录无法创建：{e}")
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, _reveal_in_os, target)
        except (OSError, subprocess.SubprocessError) as e:
            raise HTTPException(status_code=500, detail=f"无法打开文件管理器：{e}")
        return {"ok": True, "path": str(target)}

    @app.post("/api/dedup/run-batch")
    async def dedup_run_batch(body: DedupBatchIn):
        """批量去重（逐个另存 .dedup.jsonl），返回各文件结果与移除总数。"""
        results = []
        for rel in body.paths:
            results.append(await asyncio.to_thread(
                _do_dedup, rel, body.kind, body.window_sec, True))
        return {"results": results,
                "total_removed": sum(r["removed"] for r in results)}

    # 视频录制
    SESSION_BASE_RE = re.compile(r"^live_\d{8}_\d{4}$")

    def _vup_dir(vup: str) -> Path:
        """把主播名收敛到视频根目录下的子目录，越界 403。"""
        base = mgr().settings.video_path().resolve()
        p = (base / vup).resolve()
        try:
            p.relative_to(base)
        except ValueError:
            raise HTTPException(status_code=403, detail="非法主播目录")
        return p

    def _load_session_meta(vup: str, session_base: str):
        """校验场次名格式后读取 meta；格式非法 400、元数据缺失 404、内容损坏 500。"""
        if not SESSION_BASE_RE.match(session_base):
            raise HTTPException(status_code=400, detail="场次名格式非法")
        d = _vup_dir(vup)
        mf = d / f"{session_base}.meta.json"
        if not mf.is_file():
            raise HTTPException(status_code=404, detail="场次元数据不存在")
        meta = vr_mod.load_meta(mf)
        if not meta or meta.get("base") != session_base:
            raise HTTPException(status_code=500, detail="场次元数据缺失或损坏")
        return d, mf, meta

    def _meta_with_live(session: str, meta: dict) -> dict:
        """进行中场次：把正在写但尚未落入 meta 的当前分段补进副本。"""
        for rt in mgr().runtimes.values():
            if (rt.video_active and rt.video_session == session
                    and rt.video_file):
                seg_names = {s.get("file")
                             for s in meta.get("segments", [])}
                if rt.video_file not in seg_names:
                    m2 = dict(meta)
                    m2["segments"] = list(meta.get("segments", [])) + [{
                        "file": rt.video_file,
                        "start_ts": rt.video_started_at,
                        "end_ts": None,
                        "discarded": False,
                    }]
                    return m2
                break
        return meta

    def _session_ass_path(vdir: Path, meta: dict) -> Path | None:
        """本场 ASS 弹幕字幕路径（meta 记录且文件存在才返回，否则 None）。"""
        ass_name = meta.get("ass")
        if not ass_name:
            return None
        p = vdir / str(ass_name)
        return p if p.is_file() else None

    def _enrich_ai_commands(vdir: Path, ai: dict,
                            ass_path: Path | None = None) -> None:
        """给 C 档 AI 补漏窗口的 seek 注入播放器命令（rule 窗口走 highlights 接口）。"""
        ff = media_mod.find_ffmpeg()
        for w in ai.get("extra_windows", []):
            seek = w.get("seek")
            if seek and seek.get("part"):
                part_path = vdir / seek["part"]
                dur = max(1, seek["end_sec"] - seek["start_sec"])
                seek["commands"] = media_mod.player_commands(
                    ff, part_path, seek["start_sec"], dur, ass_path)
        ai["ffmpeg_available"] = bool(ff)

    @app.get("/api/videos/ffmpeg")
    async def video_ffmpeg():
        """探测 ffmpeg 是否可用及版本信息。"""
        ff = media_mod.find_ffmpeg()
        return {"available": bool(ff), **(ff or {})}

    @app.get("/api/videos")
    async def list_videos():
        """汇总视频目录下每场的分段/切片/烧录产物/AI 结果，以及无 meta 归属的散片。"""
        m = mgr()
        root = m.settings.video_path()
        active = {rt.video_session: rt for rt in m.runtimes.values()
                  if rt.video_active and rt.video_session}
        targets = {t.room_id: t for t in m.target_store.targets}
        sessions: list[dict] = []
        orphans: list[dict] = []
        if root.exists():
            vdirs = (p for p in root.iterdir() if p.is_dir())
            for vdir in sorted(vdirs, key=lambda p: p.name.lower()):
                referenced: set[str] = set()
                for mf in sorted(vdir.glob("*.meta.json")):
                    meta = vr_mod.load_meta(mf)
                    if not meta:
                        continue
                    base = str(meta.get("base") or "")
                    segs, total = [], 0
                    for s in meta.get("segments", []):
                        fn = str(s.get("file") or "")
                        fp = vdir / fn if fn else None
                        exists = bool(fp and fp.is_file())
                        size = fp.stat().st_size if exists else 0
                        if fn:
                            referenced.add(fn.lower())
                        if exists and not s.get("discarded"):
                            total += size
                        segs.append({
                            "file": fn, "bytes": size, "exists": exists,
                            "discarded": bool(s.get("discarded")),
                            "start_ts": s.get("start_ts"),
                            "end_ts": s.get("end_ts"),
                            "result": s.get("result"),
                        })
                    clips = []
                    if base:
                        for cf in sorted(vdir.glob(f"{base}.clip_*.flv")):
                            referenced.add(cf.name.lower())
                            try:
                                clips.append({"file": cf.name,
                                              "size": cf.stat().st_size})
                            except OSError:
                                continue
                    # 烧录弹幕版导出产物（手动触发的 .danmaku.mp4）；
                    # 导出进行中不列出半成品（文件已在写但未完成）
                    exports = []
                    _exp_running = _export_jobs.get(
                        f"{vdir.name}/{base}", {}).get("status") == "running"
                    if base and not _exp_running:
                        for ef in sorted(vdir.glob(f"{base}*.danmaku.mp4")):
                            referenced.add(ef.name.lower())
                            try:
                                exports.append({"file": ef.name,
                                                "size": ef.stat().st_size})
                            except OSError:
                                continue
                    # AI 解读缓存（<base>.ai.json）
                    ai_info = None
                    if base:
                        ap = vdir / f"{base}.ai.json"
                        if ap.is_file():
                            try:
                                aid = json.loads(
                                    ap.read_text(encoding="utf-8"))
                                if aid.get("_type") == "ai_highlights":
                                    ai_info = {
                                        "mode": aid.get("mode"),
                                        "ts": aid.get("ts"),
                                        "model": aid.get("model"),
                                        "summary": aid.get("summary"),
                                        "picks": len(aid.get("picks") or []),
                                    }
                            except (OSError, json.JSONDecodeError):
                                pass
                    ass_name = meta.get("ass")
                    ass_exists = bool(ass_name
                                      and (vdir / ass_name).is_file())
                    jsonl_name = meta.get("jsonl") or ""
                    ongoing = base in active
                    start_ts = float(meta.get("start_ts") or mf.stat().st_mtime)
                    end_ts = meta.get("end_ts")
                    # 异常退出（进程被杀/掉电）：meta 未收尾，认回磁盘残留分段
                    recovered = False
                    if base and not ongoing and not end_ts:
                        known = {s.get("file") for s in segs}
                        last_mtime = start_ts
                        for rf in sorted(vdir.glob(f"{base}*.flv")):
                            if ".clip_" in rf.name or rf.name in known:
                                continue
                            try:
                                rst_ = rf.stat()
                            except OSError:
                                continue
                            segs.append({
                                "file": rf.name, "bytes": rst_.st_size,
                                "exists": True, "discarded": False,
                                "start_ts": rst_.st_mtime,
                                "end_ts": rst_.st_mtime,
                                "result": "recovered",
                            })
                            total += rst_.st_size
                            referenced.add(rf.name.lower())
                            last_mtime = max(last_mtime, rst_.st_mtime)
                            recovered = True
                        if recovered:
                            end_ts = last_mtime
                    duration = int((end_ts or time.time()) - start_ts)
                    tgt = targets.get(meta.get("room_id"))
                    rt_live = active.get(base)
                    # 进行中的场次：meta 尚未落盘当前分段，用运行态补上实时大小
                    if rt_live and rt_live.video_file:
                        lp = vdir / rt_live.video_file
                        lsize = (lp.stat().st_size if lp.is_file()
                                 else int(rt_live.video_bytes or 0))
                        if not any(s.get("file") == rt_live.video_file
                                   for s in segs):
                            segs.append({
                                "file": rt_live.video_file,
                                "bytes": lsize, "exists": lp.is_file(),
                                "discarded": False,
                                "start_ts": rt_live.video_started_at,
                                "end_ts": None,
                                "result": "ongoing",
                            })
                            referenced.add(rt_live.video_file.lower())
                            if lp.is_file():
                                total += lsize
                    sessions.append({
                        "vup": vdir.name,
                        "base": base,
                        "room_id": meta.get("room_id"),
                        "title": meta.get("title", ""),
                        "anchor_name": meta.get("anchor_name", ""),
                        "start_ts": start_ts,
                        "start_clock": meta.get("start_clock", ""),
                        "end_ts": end_ts,
                        "end_reason": ("aborted" if recovered
                                        else meta.get("end_reason")),
                        "recovered": recovered,
                        "ongoing": ongoing,
                        "duration_sec": max(0, duration),
                        "bytes": total,
                        "qn": meta.get("qn"),
                        "qn_label": meta.get("qn_label", ""),
                        "codec": str(meta.get("codec", "")).upper(),
                        "container": meta.get("format", "flv"),
                        "segments": segs,
                        "segment_count": sum(1 for s in segs
                                             if s["exists"]
                                             and not s["discarded"]),
                        "ass": ass_name if ass_exists else None,
                        "jsonl": jsonl_name,
                        "jsonl_exists": bool(
                            jsonl_name
                            and (m.settings.records_dir / vdir.name
                                 / jsonl_name).is_file()),
                        "clips": clips,
                        "exports": exports,
                        "exporting": _export_jobs.get(f"{vdir.name}/{base}")
                        if _export_jobs.get(f"{vdir.name}/{base}",
                                            {}).get("status") == "running" else None,
                        "ai": ai_info,
                        "record_video": bool(
                            tgt.record_video if tgt else False),
                    })
                # 没有 meta 或已不属于任何场次的散片
                for f in sorted(vdir.glob("*.flv")):
                    if f.name.lower() in referenced:
                        continue
                    try:
                        st = f.stat()
                    except OSError:
                        continue
                    orphans.append({
                        "vup": vdir.name, "file": f.name,
                        "size": st.st_size, "mtime": st.st_mtime,
                    })
        sessions.sort(key=lambda x: x["start_ts"], reverse=True)
        orphans.sort(key=lambda x: x["mtime"], reverse=True)
        return {"dir": str(root), "ffmpeg": media_mod.find_ffmpeg(),
                "sessions": sessions, "orphans": orphans}

    @app.post("/api/videos/open-folder")
    async def open_video_folder():
        """在资源管理器中打开视频保存根目录。路径由服务端配置派生，不接受前端传参。"""
        target = mgr().settings.video_path().resolve()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"视频目录无法创建：{e}")
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, _reveal_in_os, target)
        except (OSError, subprocess.SubprocessError) as e:
            raise HTTPException(status_code=500, detail=f"无法打开文件管理器：{e}")
        return {"ok": True, "path": str(target)}

    @app.post("/api/videos/clips/{kind}/open-folder")
    async def open_clip_folder(kind: str):
        """打开自动切片根目录；kind 只接受 clean / danmaku，路径由已保存配置派生。"""
        settings = mgr().settings
        roots = {
            "clean": settings.clip_clean_root,
            "danmaku": settings.clip_danmaku_root,
        }
        root_fn = roots.get(kind)
        if root_fn is None:
            raise HTTPException(status_code=404, detail="未知的切片目录类型")
        target = root_fn().resolve()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"切片目录无法创建：{e}")
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, _reveal_in_os, target)
        except (OSError, subprocess.SubprocessError) as e:
            raise HTTPException(status_code=500, detail=f"无法打开文件管理器：{e}")
        return {"ok": True, "path": str(target)}

    @app.get("/api/videos/highlights")
    async def video_highlights(vup: str, session: str,
                               window_sec: int = Query(60, ge=20, le=600),
                               top_n: int = Query(8, ge=1, le=20)):
        """按时间窗检测该场高能片段，并给出播放器 seek 命令；场次元数据缺失 404，
        参数或数据异常 400。"""
        d, _mf, meta = _load_session_meta(vup, session)
        jsonl = (mgr().settings.records_dir / vup
                 / str(meta.get("jsonl") or ""))
        # 进行中的场次：把正在写的分段补进 meta 副本，供高能窗口定位
        meta_for_detect = _meta_with_live(session, meta)
        try:
            result = await asyncio.to_thread(
                highlights_mod.detect_highlights,
                jsonl, meta_for_detect, window_sec, top_n)
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except (ValueError, OSError) as e:
            raise HTTPException(status_code=400, detail=str(e))
        ff = media_mod.find_ffmpeg()
        ass_path = _session_ass_path(d, meta)
        for w in result.get("windows", []):
            seek = w.get("seek")
            if seek and seek.get("part"):
                part_path = d / seek["part"]
                dur = max(1, seek["end_sec"] - seek["start_sec"])
                seek["commands"] = media_mod.player_commands(
                    ff, part_path, seek["start_sec"], dur, ass_path)
        result["ffmpeg"] = {"available": bool(ff), **(ff or {})}
        result["jsonl_exists"] = jsonl.exists()
        return result

    # 直播心电图
    @app.get("/api/videos/ecg")
    async def video_ecg(vup: str, session: str,
                        bucket: str = "60", points: str = "600"):
        """只读聚合：把一场直播聚合成多层情绪波形带（弹幕/SC/礼物/人气）。

        路径与分段均由服务端 meta 派生，不接受前端传路径。
        缺弹幕记录时不报错，返回空序列 + missing 清单供前端显式空态。
        bucket 非法/越界 → 400；points 超上限自动夹紧到 [60, 4000]。
        """
        try:
            bucket_sec = int(bucket)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="bucket 必须为整数秒")
        if not 10 <= bucket_sec <= 600:
            raise HTTPException(status_code=400,
                                detail="bucket 超出允许范围（10–600 秒）")
        try:
            max_points = int(points)
        except (TypeError, ValueError):
            max_points = highlights_mod.ECG_MAX_POINTS
        max_points = max(60, min(4000, max_points))

        d, _mf, meta = _load_session_meta(vup, session)
        jsonl = (mgr().settings.records_dir / vup
                 / str(meta.get("jsonl") or ""))
        meta_for = _meta_with_live(session, meta)
        try:
            result = await asyncio.to_thread(
                highlights_mod.build_ecg, jsonl, meta_for, bucket_sec, max_points)
        except (ValueError, OSError) as e:
            raise HTTPException(status_code=400, detail=str(e))
        result["segments"] = [
            {"file": s.get("file"), "start_ts": s.get("start_ts"),
             "end_ts": s.get("end_ts")}
            for s in meta_for.get("segments", [])
            if not s.get("discarded") and s.get("file")
        ]
        result["jsonl_exists"] = jsonl.exists()
        ff = media_mod.find_ffmpeg()
        result["ffmpeg"] = {"available": bool(ff), **(ff or {})}
        result["vup"] = vup
        result["session"] = session
        return result

    @app.post("/api/videos/ecg-seek")
    async def video_ecg_seek(body: EcgSeekIn):
        """时序点击定位：按 ts 找到所属视频分段与偏移，返回跳转命令（供 ECG 点击 seek）。

        分段由服务端 meta 派生；无有效分段时吸附最近分段起点，避免「无法秒切的空窗口」。
        """
        d, _mf, meta = _load_session_meta(body.vup, body.session)
        meta_for = _meta_with_live(body.session, meta)
        ts = float(body.ts)
        part = highlights_mod._locate_part(meta_for, ts)
        if not part:
            segs = [s for s in meta_for.get("segments", [])
                    if not s.get("discarded") and s.get("file")]
            if not segs:
                raise HTTPException(status_code=400,
                                    detail="本场没有可用视频分段，无法定位跳转")

            def _gap_dist(s: dict) -> float:
                a = float(s.get("start_ts") or 0)
                b = float(s.get("end_ts") or a)
                if ts < a:
                    return a - ts
                if ts > b:
                    return ts - b
                return 0.0

            part = min(segs, key=_gap_dist)
        part_start = float(part.get("start_ts") or 0)
        part_end = part.get("end_ts")
        start_sec = max(0.0, round(ts - part_start, 1))
        if part_end:
            end_sec = round(min(max(ts, part_start) + 60, part_end) - part_start, 1)
        else:
            end_sec = round(start_sec + 60, 1)
        if end_sec <= start_sec:
            end_sec = round(start_sec + 60, 1)
        ff = media_mod.find_ffmpeg()
        commands = media_mod.player_commands(
            ff, d / str(part["file"]), start_sec,
            max(1.0, end_sec - start_sec), _session_ass_path(d, meta))
        return {
            "part": part["file"],
            "start_sec": start_sec,
            "end_sec": end_sec,
            "commands": commands,
            "ffmpeg": {"available": bool(ff), **(ff or {})},
        }

    @app.get("/api/videos/ai-result")
    async def video_ai_result(vup: str, session: str):
        """读取该场已缓存的 AI 解读结果；从没跑过 AI 时 404。"""
        d, _mf, meta = _load_session_meta(vup, session)
        ai = llm_mod.load_ai(d / f"{session}.ai.json")
        if not ai:
            raise HTTPException(status_code=404, detail="本场还没有 AI 解读结果")
        _enrich_ai_commands(d, ai, _session_ass_path(d, meta))
        return ai

    @app.post("/api/videos/ai-analyze")
    async def video_ai_analyze(body: VideoAiIn):
        """跑一轮 AI 高能解读，结果缓存到 <session>.ai.json；AI 未配置/模式非法/无弹幕 400，
        模型侧异常 502。弹幕当不可信数据喂给模型，输出经校验后才渲染。"""
        m = mgr()
        if not m.settings.llm_ready():
            raise HTTPException(
                status_code=400,
                detail="AI 接口未配置完整，请先在「设置 → AI 高能解读」填写")
        mode = (body.mode or m.settings.llm_mode or "A").upper()
        if mode not in LLM_MODES:
            raise HTTPException(status_code=400,
                                detail=f"AI 分析模式无效，可选：{LLM_MODES}")
        d, _mf, meta = _load_session_meta(body.vup, body.session)
        jsonl = (m.settings.records_dir / body.vup
                 / str(meta.get("jsonl") or ""))
        if not jsonl.is_file():
            raise HTTPException(status_code=400,
                                detail="本场弹幕数据文件不存在，无法解读")
        meta_for_detect = _meta_with_live(body.session, meta)
        try:
            rule_result = await asyncio.to_thread(
                highlights_mod.detect_highlights,
                jsonl, meta_for_detect, body.window_sec, body.top_n)
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except (ValueError, OSError) as e:
            raise HTTPException(status_code=400, detail=str(e))
        ai_path = d / f"{body.session}.ai.json"
        try:
            ai = await llm_mod.analyze_session(
                settings=m.settings, jsonl_path=jsonl,
                meta=meta_for_detect, rule_result=rule_result,
                mode=mode, ai_path=ai_path, force=body.force)
        except llm_mod.LLMConfigError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except llm_mod.LLMRuntimeError as e:
            raise HTTPException(status_code=502, detail=str(e))
        _enrich_ai_commands(d, ai, _session_ass_path(d, meta))
        return ai

    @app.post("/api/videos/export-sub")
    async def video_export_sub(body: VideoSessionIn):
        """一键导出烧录弹幕版 MP4：用户显式手动触发，绝不默认烧录；原 FLV 不改动。

        流程：先备好 ASS 字幕（没有就现场从弹幕 jsonl 生成）→ 逐段后台烧录
        （libx264 重编码 + 音频流拷贝），产物 <分段名>.danmaku.mp4；
        多分段时按段起始时间平移字幕时间轴。进行中/导出中的场次 409。
        """
        d, mf, meta = _load_session_meta(body.vup, body.session)
        key = f"{body.vup}/{body.session}"
        if _export_jobs.get(key, {}).get("status") == "running":
            raise HTTPException(status_code=409, detail="该场次正在导出中，请等待完成")
        ff = media_mod.find_ffmpeg()
        if not ff:
            raise HTTPException(
                status_code=400,
                detail="未检测到 ffmpeg：请安装 ffmpeg 并加入 PATH 后重试")
        if str(meta.get("base")) in {rt.video_session
                                     for rt in mgr().runtimes.values()
                                     if rt.video_active}:
            raise HTTPException(status_code=409,
                                detail="该场次正在录制中，请等下播后再导出")
        # 1) 先备好弹幕字幕：没有就现场生成
        ass_path = _session_ass_path(d, meta)
        if not ass_path:
            jsonl = (mgr().settings.records_dir / body.vup
                     / str(meta.get("jsonl") or ""))

            def _gen() -> str | None:
                name = vr_mod.generate_ass(jsonl, d / f"{body.session}.ass", meta)
                if name:
                    meta["ass"] = name
                    vr_mod.write_meta(meta, mf)
                return name

            try:
                name = await asyncio.to_thread(_gen)
            except OSError as e:
                raise HTTPException(status_code=400, detail=str(e))
            if not name:
                raise HTTPException(
                    status_code=400,
                    detail="本场没有可生成弹幕字幕的数据（弹幕 jsonl 缺失或无弹幕）")
            ass_path = d / f"{body.session}.ass"
        # 2) 选段：meta 有效分段；meta 未收尾（硬杀残留）按前缀认回
        t0 = float(meta.get("start_ts") or 0)
        segs: list[dict] = []
        for s in meta.get("segments", []):
            fn = str(s.get("file") or "")
            if s.get("discarded") or not fn or not (d / fn).is_file():
                continue
            st = s.get("start_ts")
            et = s.get("end_ts")
            segs.append({
                "file": fn,
                "offset": max(0.0, float(st) - t0) if st else 0.0,
                "dur": float(et) - float(st) if (st and et
                                                and float(et) > float(st)) else None,
            })
        if not segs and not meta.get("end_ts"):
            for cand in sorted(d.glob(f"{body.session}*.flv")):
                if ".clip_" in cand.name:
                    continue
                segs.append({"file": cand.name, "offset": 0.0, "dur": None})
        if not segs:
            raise HTTPException(status_code=404, detail="本场没有可导出的视频分段")

        job = {"status": "running", "progress": 0, "done": 0,
               "total": len(segs), "current": segs[0]["file"],
               "outputs": [], "error": ""}
        _export_jobs[key] = job

        async def _run() -> None:
            loop = asyncio.get_running_loop()
            tmp_files: list[Path] = []
            with activity.busy("clip"):
                await _run_export()

        async def _run_export() -> None:
            try:
                for i, seg in enumerate(segs):
                    job["current"] = seg["file"]
                    src = d / seg["file"]
                    dst = d / f"{src.stem}.danmaku.mp4"
                    use_ass = ass_path
                    if seg["offset"] > 0:
                        # 多分段：按段起始偏移平移场次级字幕时间轴
                        tf = Path(tempfile.gettempdir()) / (
                            f"ldd_shift_{body.session}_{src.stem}.ass")
                        tmp_files.append(tf)
                        media_mod.shift_ass(ass_path, tf, seg["offset"])
                        use_ass = tf
                    # 未收尾场次时长未知（无 end_ts）：用 ffmpeg 解析真实时长，
                    # 否则进度一直卡 0%
                    dur = seg["dur"]
                    if dur is None:
                        dur = await loop.run_in_executor(
                            None, media_mod.probe_duration, ff, src)

                    def _cb(pct: float, _i=i, _n=len(segs)) -> None:
                        job["progress"] = int((_i + max(0, pct) / 100)
                                              / _n * 100)

                    r = await loop.run_in_executor(
                        None, media_mod.burn_subtitle, ff, src, use_ass, dst,
                        dur, _cb)
                    job["outputs"].append(r)
                    job["done"] = i + 1
                job["status"] = "done"
                job["progress"] = 100
                job["current"] = ""
            except (RuntimeError, OSError) as e:
                job["status"] = "error"
                job["error"] = str(e)
            finally:
                for tf in tmp_files:
                    try:
                        tf.unlink(missing_ok=True)
                    except OSError:
                        pass

        asyncio.create_task(_run())
        return {"ok": True, "status": "running", "segments": len(segs),
                "outputs": [f"{(d / s['file']).stem}.danmaku.mp4" for s in segs]}

    @app.get("/api/videos/export-sub")
    async def video_export_sub_status(vup: str, session: str):
        """查询导出任务状态：running(含进度) / done / error / none。"""
        job = _export_jobs.get(f"{vup}/{session}")
        return job if job else {"status": "none"}

    def _resolve_part(vup: str, session: str, part: str,
                      start_sec: float, end_sec: float,
                      max_sec: float = 900):
        """校验「某场次某分段的一段区间」，返回（场次目录, meta 文件, meta,
        源分段路径, 实际时长秒）。

        切片段与页内预览共用：起止非法 / 分段不属本场 400，路径越界 403，
        源文件缺失 404；时长分别按各自上限夹紧。
        """
        d, mf, meta = _load_session_meta(vup, session)
        if end_sec <= start_sec:
            raise HTTPException(status_code=400,
                                detail="结束秒数必须大于起始秒数")
        seg_names = {str(s.get("file")) for s in meta.get("segments", [])
                     if not s.get("discarded")}
        # 进行中的当前分段尚未写入 meta，允许对其切片/预览
        for rt0 in mgr().runtimes.values():
            if rt0.video_active and rt0.video_session == session:
                seg_names.add(rt0.video_file or "")
        if part not in seg_names:
            raise HTTPException(status_code=400,
                                detail="该分段不属于此场次或已被丢弃")
        src = (d / part).resolve()
        try:
            src.relative_to(d.resolve())
        except ValueError:
            raise HTTPException(status_code=403, detail="非法路径")
        if not src.is_file():
            raise HTTPException(status_code=404, detail="分段文件不存在")
        return d, mf, meta, src, min(end_sec - start_sec, max_sec)

    def _resolve_cut(body: VideoCutIn):
        """切片请求的公共校验：定位场次、区间、分段归属与源文件。

        返回（场次目录, meta 文件, meta, 源分段路径, 实际时长秒），时长上限 900s。
        起止非法 / 分段不属本场 400，路径越界 403，源文件缺失 404。
        """
        return _resolve_part(body.vup, body.session, body.part,
                             body.start_sec, body.end_sec, 900)

    @app.post("/api/videos/cut")
    async def video_cut(body: VideoCutIn):
        """从某个分段切出一段（最长 900s）另存为 clip；校验失败见 _resolve_cut，
        切片失败 400。"""
        d, _mf, _meta, src, duration = _resolve_cut(body)
        dst = d / f"{body.session}.clip_{int(body.start_sec)}.flv"
        try:
            r = await asyncio.to_thread(
                media_mod.cut_clip, src, dst, body.start_sec, duration)
        except (RuntimeError, FileNotFoundError, OSError) as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True, **r}

    @app.post("/api/videos/cut-sub")
    async def video_cut_sub(body: VideoCutIn):
        """带弹幕切片：把指定区间重编码为 MP4，并把本场 ASS 弹幕烧进画面。

        与无损秒切共用区间校验；字幕先按「分段相对场次偏移 + 片段在分段内起点」
        平移，再用输入定位（-ss/-t）只烧所选区间，避免多分段场次整体错位。
        原 FLV 与 ASS 不改动；产物 <场次>.clip_<起点>.danmaku.mp4。
        """
        d, mf, meta, src, duration = _resolve_cut(body)
        ff = media_mod.find_ffmpeg()
        if not ff:
            raise HTTPException(
                status_code=400,
                detail="未检测到 ffmpeg：请安装 ffmpeg 并加入 PATH 后重试")
        ass_path = _session_ass_path(d, meta)
        if not ass_path:
            jsonl = (mgr().settings.records_dir / body.vup
                     / str(meta.get("jsonl") or ""))

            def _gen() -> str | None:
                name = vr_mod.generate_ass(jsonl, d / f"{body.session}.ass", meta)
                if name:
                    meta["ass"] = name
                    vr_mod.write_meta(meta, mf)
                return name

            try:
                name = await asyncio.to_thread(_gen)
            except OSError as e:
                raise HTTPException(status_code=400, detail=str(e))
            if not name:
                raise HTTPException(
                    status_code=400,
                    detail="本场没有可生成弹幕字幕的数据（弹幕 jsonl 缺失或无弹幕）")
            ass_path = d / f"{body.session}.ass"
        # 字幕时间轴从场次开始计，片段可能位于第 N 段且不在段首
        t0 = float(meta.get("start_ts") or 0)
        part_start = None
        for s in meta.get("segments", []):
            if (not s.get("discarded")
                    and str(s.get("file")) == body.part
                    and s.get("start_ts")):
                part_start = float(s["start_ts"])
                break
        offset = (max(0.0, part_start - t0) if part_start else 0.0) \
            + max(0.0, body.start_sec)
        dst = d / f"{body.session}.clip_{int(body.start_sec)}.danmaku.mp4"
        tmp_ass: Path | None = None
        try:
            use_ass = ass_path
            if offset > 0:
                tmp_ass = Path(tempfile.gettempdir()) / (
                    f"ldd_clip_{body.session}_{src.stem}_"
                    f"{int(body.start_sec)}.ass")
                media_mod.shift_ass(ass_path, tmp_ass, offset)
                use_ass = tmp_ass
            r = await asyncio.to_thread(
                media_mod.burn_subtitle, ff, src, use_ass, dst, duration, None,
                body.start_sec, duration)
        except (RuntimeError, FileNotFoundError, OSError) as e:
            try:
                dst.unlink(missing_ok=True)
            except OSError:
                pass
            raise HTTPException(status_code=400, detail=str(e))
        finally:
            if tmp_ass:
                try:
                    tmp_ass.unlink(missing_ok=True)
                except OSError:
                    pass
        return {"ok": True, **r}

    @app.get("/api/videos/preview")
    async def video_preview(vup: str, session: str, part: str,
                            start_sec: float = Query(..., ge=0),
                            end_sec: float = Query(..., ge=0)):
        """页内预览：把窗口区间转封装成 MP4 直接返回（单段最长 300 秒）。

        与切片共用场次/分段校验；产物缓存在系统临时目录，同源同区间复用。
        FileResponse 自带 Range 支持，播放器可拖动进度。无 ffmpeg 400。
        """
        _d, _mf, _meta, src, duration = _resolve_part(
            vup, session, part, start_sec, end_sec, PREVIEW_MAX_SEC)
        if not media_mod.find_ffmpeg():
            raise HTTPException(
                status_code=400,
                detail="未检测到 ffmpeg：无法在页面内预览，可改用「高级」里的本机播放器命令")
        _PREVIEW_ROOT.mkdir(parents=True, exist_ok=True)
        _preview_gc()
        dst = _preview_path(src, start_sec, duration)
        lock = _PREVIEW_LOCKS.setdefault(dst.name, asyncio.Lock())
        async with lock:
            if not dst.is_file() or dst.stat().st_size == 0:
                try:
                    await asyncio.to_thread(
                        media_mod.make_preview, src, dst, start_sec, duration)
                except (RuntimeError, FileNotFoundError, OSError) as e:
                    raise HTTPException(status_code=400, detail=str(e))
        if not dst.is_file() or dst.stat().st_size == 0:
            raise HTTPException(status_code=400,
                                detail="该区间没有可预览的视频数据")
        return FileResponse(dst, media_type="video/mp4")

    @app.get("/api/videos/danmaku")
    async def video_danmaku(vup: str, session: str,
                            start_ts: float = Query(..., ge=0),
                            end_ts: float = Query(..., ge=0),
                            limit: int = Query(4000, ge=1, le=10000)):
        """按时间区间读取本场弹幕 / SC / 礼物，供页内预览叠加到画面上。

        区间跨度上限 900 秒；缺弹幕文件 404，参数非法 400。
        返回字段已裁剪，超出 limit 时带 truncated 标记。
        """
        if end_ts <= start_ts:
            raise HTTPException(status_code=400,
                                detail="结束时间必须大于起始时间")
        if end_ts - start_ts > 900:
            raise HTTPException(status_code=400,
                                detail="弹幕预览区间不能超过 900 秒")
        _d, _mf, meta = _load_session_meta(vup, session)
        name = str(meta.get("jsonl") or "")
        jsonl = mgr().settings.records_dir / vup / name
        if not name or not jsonl.is_file():
            raise HTTPException(status_code=404,
                                detail="本场没有弹幕记录文件")
        try:
            result = await asyncio.to_thread(
                storage_mod.read_records_range, jsonl,
                start_ts, end_ts, limit)
        except OSError as e:
            raise HTTPException(status_code=400, detail=str(e))
        result.update({"start_ts": start_ts, "end_ts": end_ts})
        return result

    @app.post("/api/videos/regenerate-ass")
    async def video_regen_ass(body: VideoSessionIn):
        """重新从弹幕 jsonl 生成该场 ASS 字幕并回写 meta；无可生成数据 400。"""
        d, mf, meta = _load_session_meta(body.vup, body.session)
        jsonl = (mgr().settings.records_dir / body.vup
                 / str(meta.get("jsonl") or ""))
        ass_path = d / f"{body.session}.ass"

        def _gen() -> str | None:
            name = vr_mod.generate_ass(jsonl, ass_path, meta)
            if name:
                meta["ass"] = name
                vr_mod.write_meta(meta, mf)
            return name

        try:
            name = await asyncio.to_thread(_gen)
        except OSError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not name:
            raise HTTPException(
                status_code=400,
                detail="本场时间窗内没有可生成字幕的弹幕/SC 记录")
        return {"ok": True, "ass": name}

    @app.get("/api/videos/download")
    async def video_download(vup: str, file: str):
        """下载场次产物，仅允许 FLV/ASS/MP4；路径越界 403，文件不存在 404，后缀不符 400。"""
        d = _vup_dir(vup).resolve()
        p = (d / file).resolve()
        try:
            p.relative_to(d)
        except ValueError:
            raise HTTPException(status_code=403, detail="非法路径")
        if not p.is_file():
            raise HTTPException(status_code=404, detail="文件不存在")
        if p.suffix.lower() not in (".flv", ".ass", ".mp4"):
            raise HTTPException(status_code=400,
                                detail="仅允许下载 FLV / ASS / MP4 文件")
        media_type = ("video/x-flv" if p.suffix.lower() == ".flv"
                      else "video/mp4" if p.suffix.lower() == ".mp4"
                      else "text/plain; charset=utf-8")
        return FileResponse(p, filename=p.name, media_type=media_type)

    @app.delete("/api/videos")
    async def delete_video(vup: str, session: str):
        """删除整场（分段、字幕、meta、AI 缓存、切片、烧录产物）；录制中或导出中 409。"""
        d, _mf, meta = _load_session_meta(vup, session)
        if str(meta.get("base")) in {
                rt.video_session for rt in mgr().runtimes.values()
                if rt.video_active}:
            raise HTTPException(status_code=409,
                                detail="该场次正在录制中，不能删除")
        if _export_jobs.get(f"{vup}/{session}", {}).get("status") == "running":
            raise HTTPException(status_code=409,
                                detail="该场次正在导出弹幕版，请等待完成后再删除")
        removed = []
        candidates = []
        for s in meta.get("segments", []):
            fn = s.get("file")
            if fn:
                candidates.append(d / fn)
        base = str(meta.get("base") or "")
        if base:
            candidates.append(d / f"{base}.ass")
            candidates.append(d / f"{base}.meta.json")
            candidates.append(d / f"{base}.meta.json.tmp")
            candidates.append(d / f"{base}.ai.json")
            candidates.append(d / f"{base}.ai.json.tmp")
            candidates.extend(d.glob(f"{base}.clip_*.flv"))
            candidates.extend(d.glob(f"{base}*.danmaku.mp4"))
            # 异常认回的分段（meta 未记录）
            if not meta.get("end_ts"):
                for rf in d.glob(f"{base}*.flv"):
                    if ".clip_" not in rf.name:
                        candidates.append(rf)
        d_resolved = d.resolve()
        for p in candidates:
            try:
                p.resolve().relative_to(d_resolved)
            except ValueError:
                continue
            try:
                if p.is_file():
                    p.unlink()
                    removed.append(p.name)
            except OSError:
                continue
        return {"ok": True, "removed": removed}

    @app.delete("/api/videos/file")
    async def delete_video_file(vup: str, file: str):
        """删除散片（无 meta 归属的 FLV）；正在写入的分段受保护。"""
        d = _vup_dir(vup).resolve()
        p = (d / file).resolve()
        try:
            p.relative_to(d)
        except ValueError:
            raise HTTPException(status_code=403, detail="非法路径")
        if p.suffix.lower() != ".flv" or not p.is_file():
            raise HTTPException(status_code=404, detail="FLV 文件不存在")
        for rt in mgr().runtimes.values():
            if rt.video_active and rt.video_file == p.name:
                raise HTTPException(status_code=409,
                                    detail="该文件正在录制中，不能删除")
        try:
            p.unlink()
        except OSError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True}

    # WebSocket
    @app.websocket("/api/ws")
    async def ws_push(ws: WebSocket):
        """实时推送通道：接入后先发一份快照加最近 100 条日志，之后持续推事件；
        断连时注销订阅。非法 Host / 跨源连接在 accept 前拒绝。"""
        if not _ws_allowed(ws, access_host, ws_allowed_hosts):
            await ws.close(code=1008)
            return
        await ws.accept()
        q = mgr().bus.subscribe()
        try:
            await ws.send_json({"type": "snapshot", "ts": time.time(),
                                "data": {**mgr().snapshot(), "boot_id": boot_id}})
            missed = mgr().bus.recent_logs(100)
            for rec in missed:
                await ws.send_json({"type": "log", "ts": rec["ts"], "data": rec})
            while True:
                evt = await q.get()
                await ws.send_json(evt)
        except WebSocketDisconnect:
            pass
        except (RuntimeError, ConnectionError):
            pass
        finally:
            mgr().bus.unsubscribe(q)

    # 静态 UI（最后注册，兜底）
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app
