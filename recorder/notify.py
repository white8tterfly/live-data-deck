"""邮件通知：SMTP 发送与登录失效告警状态机。

只依赖标准库 smtplib / email，同步发送由调用方放进线程池执行。
授权码只用于 SMTP 登录，错误消息与日志中一律替换为掩码。
"""
from __future__ import annotations

import asyncio
import json
import re
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

MAIL_SECURITY_CHOICES = ("ssl", "starttls", "none")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_RECIPIENT_SPLIT_RE = re.compile(r"[,;\n\r]+")


class MailConfigError(ValueError):
    """邮件配置缺失或格式不正确，属于用户可修正的输入问题。"""


class MailSendError(RuntimeError):
    """SMTP 连接、认证或投递失败。"""


def is_valid_email(addr: str) -> bool:
    """判断字符串是否是基本可用的邮箱地址（只做形式校验，不验证可达性）。"""
    return bool(_EMAIL_RE.match(str(addr or "").strip()))


def parse_recipients(raw: str) -> list[str]:
    """把逗号 / 分号 / 换行分隔的收件人拆成去重列表；存在非法地址时抛 MailConfigError。"""
    out: list[str] = []
    seen: set[str] = set()
    for part in _RECIPIENT_SPLIT_RE.split(str(raw or "")):
        addr = part.strip()
        if not addr:
            continue
        if not is_valid_email(addr):
            raise MailConfigError(f"收件人邮箱格式不正确：{addr}")
        key = addr.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(addr)
    return out


def validate_mail_config(settings) -> dict:
    """校验并归一化完整邮件配置，缺项或格式错误抛 MailConfigError。"""
    host = str(getattr(settings, "mail_smtp_host", "") or "").strip()
    if not host:
        raise MailConfigError("请填写 SMTP 服务器地址")
    try:
        port = int(getattr(settings, "mail_smtp_port", 0))
    except (TypeError, ValueError):
        raise MailConfigError("SMTP 端口必须是整数")
    if not 1 <= port <= 65535:
        raise MailConfigError("SMTP 端口需在 1–65535 之间")
    security = str(getattr(settings, "mail_security", "") or "").strip().lower()
    if security not in MAIL_SECURITY_CHOICES:
        raise MailConfigError(f"邮件加密方式无效，可选：{MAIL_SECURITY_CHOICES}")
    recipients = parse_recipients(getattr(settings, "mail_to", ""))
    if not recipients:
        raise MailConfigError("请填写收件人邮箱")
    username = str(getattr(settings, "mail_username", "") or "").strip()
    password = str(getattr(settings, "mail_password", "") or "")
    if username and not password.strip():
        raise MailConfigError("请填写 SMTP 授权码或密码")
    sender = str(getattr(settings, "mail_from", "") or "").strip() or username
    if not sender:
        raise MailConfigError("请填写发件人邮箱")
    if not is_valid_email(sender):
        raise MailConfigError("发件人邮箱格式不正确")
    return {
        "host": host,
        "port": port,
        "security": security,
        "username": username,
        "password": password,
        "sender": sender,
        "recipients": recipients,
    }


def send_mail(settings, subject: str, body: str, *, timeout: int = 15) -> dict:
    """按设置发送一封纯文本邮件，成功返回 {ok: True, message}。

    配置不完整抛 MailConfigError；SMTP 连接、认证或投递失败抛 MailSendError，
    错误消息中的授权码会被替换成掩码。
    """
    cfg = validate_mail_config(settings)
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["sender"]
    msg["To"] = ", ".join(cfg["recipients"])
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg.set_content(body)
    try:
        if cfg["security"] == "ssl":
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=timeout)
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=timeout)
        with server:
            if cfg["security"] == "starttls":
                server.starttls()
            if cfg["username"]:
                server.login(cfg["username"], cfg["password"])
            server.send_message(
                msg, from_addr=cfg["sender"], to_addrs=cfg["recipients"])
    except MailConfigError:
        raise
    except (smtplib.SMTPException, OSError, ValueError) as e:
        detail = str(e)
        if cfg["password"]:
            detail = detail.replace(cfg["password"], "***")
        raise MailSendError(
            f"邮件发送失败：{type(e).__name__}: {detail[:160]}") from e
    return {"ok": True, "message": f"已发送到 {len(cfg['recipients'])} 个收件人"}


def build_login_alert(settings, reason: str) -> tuple[str, str]:
    """组装登录失效提醒邮件的标题与正文（不含任何凭证）。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    host = str(getattr(settings, "mail_from", "") or "").strip()
    subject = "Live Data Deck 登录凭证失效提醒"
    body = (
        "管理员你好：\n\n"
        f"检测到 B 站登录凭证（SESSDATA）已失效，时间：{now}。\n"
        f"原因：{reason}\n\n"
        "录制服务已自动降级为游客身份继续采集弹幕、SC、礼物与大航海数据，"
        "但游客连接更容易被风控，战报营收明细与关注导入等功能也会受限。\n\n"
        "请尽快在 Web 设置页「基本设置 → 扫码获取」重新扫码登录；"
        "登录恢复后告警周期会自动重置。\n\n"
        "此邮件由 Live Data Deck 自动发送，请勿直接回复。\n"
        + (f"发件配置：{host}\n" if host else "")
    )
    return subject, body


def build_live_alert(info: dict) -> tuple[str, str]:
    """组装开播提醒邮件的标题与正文（不含任何凭证）。"""
    name = str(info.get("anchor_name") or info.get("vup")
               or info.get("room_id") or "主播")
    room_id = info.get("room_id")
    title = str(info.get("title") or "（无标题）")
    start = str(info.get("live_start_str") or "").strip() or "刚刚"
    url = f"https://live.bilibili.com/{room_id}"
    subject = f"Live Data Deck 开播提醒：{name} 开播了"
    body = (
        f"{name} 开播了\n\n"
        f"主播：{name}\n"
        f"房间号：{room_id}\n"
        f"直播标题：{title}\n"
        f"开播时间：{start}\n"
        f"直播间：{url}\n\n"
        "此邮件由 Live Data Deck 按直播间「邮件提醒」设置自动发送，请勿直接回复。\n"
    )
    return subject, body


def live_session_key(rt, session) -> str:
    """取本场开播的去重键：优先当前场次文件名，其次开播时间字符串。"""
    name = str(getattr(rt, "current_file", "") or "").strip()
    if name:
        return f"file:{name}"
    start = str(getattr(session, "live_start_str", "") or "").strip()
    if start and not start.startswith("0000-00-00"):
        return f"live:{start}"
    return ""


class LiveMailNotifier:
    """开播邮件提醒：按房间记录已提醒场次，同一场只发一封。

    状态文件为数据目录下的 .live_mail_state.json；文件损坏或写入失败时
    退回进程内去重，不影响开播提醒与录制流程。
    """

    def __init__(self, state_path: Path) -> None:
        self._path = Path(state_path)
        self._rooms: dict = self._load()

    def _load(self) -> dict:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        rooms = raw.get("rooms") if isinstance(raw, dict) else None
        return rooms if isinstance(rooms, dict) else {}

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(
                json.dumps({"rooms": self._rooms}, ensure_ascii=False),
                encoding="utf-8")
            tmp.replace(self._path)
        except OSError:
            pass

    def claim(self, room_id: int, key: str) -> bool:
        """认领该房间该场次的开播提醒；同一场次重复调用返回 False。"""
        if not key:
            return False
        prev = self._rooms.get(str(room_id))
        if isinstance(prev, dict) and prev.get("key") == key:
            return False
        self._rooms[str(room_id)] = {"key": key, "notified_at": time.time()}
        self._save()
        return True

    async def send_live_start(self, info: dict, settings, bus=None) -> bool:
        """发送开播提醒邮件；失败只记日志并返回 False。"""
        if not getattr(settings, "mail_enabled", False):
            return False
        subject, body = build_live_alert(info)
        try:
            result = await asyncio.to_thread(send_mail, settings, subject, body)
        except MailConfigError as e:
            if bus is not None:
                bus.log("warning", f"开播提醒邮件未发送：{e}")
            return False
        except MailSendError as e:
            if bus is not None:
                bus.log("warning", f"开播提醒邮件发送失败：{e}")
            return False
        except Exception as e:
            if bus is not None:
                bus.log("warning",
                        f"开播提醒邮件发送异常：{type(e).__name__}: {str(e)[:80]}")
            return False
        if bus is not None:
            bus.log("info",
                    f"已发送开播提醒邮件：{result.get('message', '')}")
        return True


class LoginAlertNotifier:
    """登录失效告警状态机：同一失效周期只成功发送一封提醒邮件。"""

    def __init__(self, retry_cooldown: float = 300.0) -> None:
        self._active = False
        self._alerted = False
        self._last_attempt = 0.0
        self._retry_cooldown = retry_cooldown

    @property
    def active(self) -> bool:
        """当前是否处于登录失效周期。"""
        return self._active

    @property
    def alerted(self) -> bool:
        """当前失效周期是否已经成功发出提醒邮件。"""
        return self._alerted

    def reset_cycle(self, bus=None) -> bool:
        """登录恢复有效后重置告警周期；返回是否从失效周期恢复。"""
        was_active = self._active
        self._active = False
        self._alerted = False
        self._last_attempt = 0.0
        if was_active and bus is not None:
            bus.log("info", "B 站登录已恢复，登录失效告警周期已重置")
        return was_active

    async def report_invalid(self, reason: str, settings, bus=None) -> bool:
        """记录一次登录失效并按需发送告警邮件；返回本次是否实际尝试发送。"""
        first = not self._active
        self._active = True
        if first and bus is not None:
            bus.log("warning", f"检测到 B 站登录失效：{reason}")
        if self._alerted:
            return False
        if not getattr(settings, "mail_enabled", False):
            if first and bus is not None:
                bus.log("warning", "邮件通知未启用，跳过发送登录失效提醒")
            return False
        now = time.monotonic()
        if self._last_attempt and now - self._last_attempt < self._retry_cooldown:
            return False
        self._last_attempt = now
        subject, body = build_login_alert(settings, reason)
        try:
            result = await asyncio.to_thread(send_mail, settings, subject, body)
        except MailConfigError as e:
            if bus is not None:
                bus.log("warning", f"登录失效提醒未发送：{e}")
            return False
        except MailSendError as e:
            if bus is not None:
                bus.log("warning", f"登录失效提醒发送失败：{e}")
            return False
        except Exception as e:
            if bus is not None:
                bus.log("warning",
                        f"登录失效提醒发送异常：{type(e).__name__}: {str(e)[:80]}")
            return False
        self._alerted = True
        if bus is not None:
            bus.log("info",
                    f"已发送登录失效提醒邮件：{result.get('message', '')}")
        return True
