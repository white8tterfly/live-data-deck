"""邮件通知与登录失效自愈：SMTP 发送、告警去重、会话降级与录制协程降级。"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from recorder import notify
from recorder import protocol as P
from recorder import room_task
from recorder.config import Settings
from recorder.models import RoomRuntime
from recorder.notify import (LoginAlertNotifier, MailConfigError, MailSendError,
                             build_login_alert, parse_recipients, send_mail,
                             validate_mail_config)
from recorder.session import LiveRoomSession


def _mail_settings(**over) -> Settings:
    base = dict(
        mail_enabled=True,
        mail_smtp_host="smtp.example.com",
        mail_smtp_port=465,
        mail_security="ssl",
        mail_username="sender@example.com",
        mail_password="AUTH-SECRET",
        mail_from="",
        mail_to="admin@example.com",
    )
    base.update(over)
    return Settings(**base)


class _FakeSMTP:
    """记录 SMTP 调用参数的替身，支持 with 上下文。"""

    def __init__(self, host, port, timeout=None, **kwargs):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.started_tls = False
        self.login_args = None
        self.sent = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        self.started_tls = True

    def login(self, user, password):
        self.login_args = (user, password)

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.sent = {"msg": msg, "from_addr": from_addr, "to_addrs": to_addrs}


def test_parse_recipients_splits_and_rejects_invalid():
    """逗号 / 分号 / 换行拆分并去重；非法地址抛 MailConfigError。"""
    assert parse_recipients("a@x.com, b@y.com; a@x.com\nc@z.com") == [
        "a@x.com", "b@y.com", "c@z.com"]
    assert parse_recipients("  ") == []
    with pytest.raises(MailConfigError):
        parse_recipients("not-an-email")


def test_validate_mail_config_defaults_sender_to_username():
    """发件人留空回退 SMTP 账号；缺服务器 / 收件人 / 授权码均报错。"""
    cfg = validate_mail_config(_mail_settings())
    assert cfg["sender"] == "sender@example.com"
    assert cfg["recipients"] == ["admin@example.com"]
    with pytest.raises(MailConfigError, match="SMTP 服务器"):
        validate_mail_config(_mail_settings(mail_smtp_host=""))
    with pytest.raises(MailConfigError, match="收件人"):
        validate_mail_config(_mail_settings(mail_to=""))
    with pytest.raises(MailConfigError, match="授权码"):
        validate_mail_config(_mail_settings(mail_password=""))
    with pytest.raises(MailConfigError, match="端口"):
        validate_mail_config(_mail_settings(mail_smtp_port=0))
    with pytest.raises(MailConfigError, match="加密方式"):
        validate_mail_config(_mail_settings(mail_security="tls"))


def test_send_mail_ssl_logs_in_and_sends(monkeypatch):
    """SSL 模式走 SMTP_SSL，带账号时执行 login，收件人与发件人正确。"""
    created = []

    def fake_ssl(host, port, timeout=None, **kw):
        s = _FakeSMTP(host, port, timeout)
        created.append(s)
        return s

    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", fake_ssl)
    res = send_mail(_mail_settings(), "主题", "正文")
    assert res["ok"] is True
    assert len(created) == 1
    s = created[0]
    assert (s.host, s.port) == ("smtp.example.com", 465)
    assert s.started_tls is False
    assert s.login_args == ("sender@example.com", "AUTH-SECRET")
    assert s.sent["from_addr"] == "sender@example.com"
    assert s.sent["to_addrs"] == ["admin@example.com"]
    assert s.sent["msg"]["Subject"] == "主题"


def test_send_mail_starttls_and_plain(monkeypatch):
    """STARTTLS 调用 starttls；none 明文；未填账号不登录。"""
    created = []

    def fake_plain(host, port, timeout=None, **kw):
        s = _FakeSMTP(host, port, timeout)
        created.append(s)
        return s

    monkeypatch.setattr(notify.smtplib, "SMTP", fake_plain)
    send_mail(_mail_settings(mail_security="starttls", mail_smtp_port=587),
              "s", "b")
    send_mail(_mail_settings(mail_security="none", mail_username="",
                             mail_password="", mail_from="from@x.com"), "s", "b")
    assert created[0].started_tls is True
    assert created[0].login_args == ("sender@example.com", "AUTH-SECRET")
    assert created[1].started_tls is False
    assert created[1].login_args is None
    assert created[1].sent["from_addr"] == "from@x.com"


def test_send_mail_failure_hides_password(monkeypatch):
    """SMTP 异常转成 MailSendError，错误消息中不出现授权码。"""

    def boom(*a, **kw):
        raise OSError("auth failed for AUTH-SECRET")

    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", boom)
    with pytest.raises(MailSendError) as ei:
        send_mail(_mail_settings(), "s", "b")
    assert "AUTH-SECRET" not in str(ei.value)
    assert "***" in str(ei.value)


def test_alert_builder_has_no_secret():
    """告警邮件标题与正文包含原因与处理建议，不含授权码。"""
    subject, body = build_login_alert(_mail_settings(), "Cookie 未登录或已过期")
    assert "登录凭证失效" in subject
    assert "Cookie 未登录或已过期" in body
    assert "AUTH-SECRET" not in body


def test_notifier_disabled_mail_skips_and_logs_once():
    """未启用邮件时不发送，同一周期只记录一次跳过日志。"""
    class Bus:
        def __init__(self):
            self.logs = []

        def log(self, level, msg, room_id=None):
            self.logs.append((level, msg))

    bus = Bus()
    n = LoginAlertNotifier()
    s = _mail_settings(mail_enabled=False)
    assert asyncio.run(n.report_invalid("失效", s, bus)) is False
    assert asyncio.run(n.report_invalid("失效", s, bus)) is False
    assert n.active is True and n.alerted is False
    assert sum("邮件通知未启用" in m for _, m in bus.logs) == 1


def test_notifier_sends_once_per_cycle_and_resets(monkeypatch):
    """同一失效周期只成功发送一封；reset 后新周期可再次发送。"""
    calls = []

    def fake_send(settings, subject, body, **kw):
        calls.append((subject, body))
        return {"ok": True, "message": "已发送到 1 个收件人"}

    monkeypatch.setattr(notify, "send_mail", fake_send)
    n = LoginAlertNotifier()
    s = _mail_settings()
    assert asyncio.run(n.report_invalid("失效", s)) is True
    assert asyncio.run(n.report_invalid("失效", s)) is False
    assert len(calls) == 1
    assert n.alerted is True

    assert n.reset_cycle() is True
    assert n.reset_cycle() is False
    assert asyncio.run(n.report_invalid("再次失效", s)) is True
    assert len(calls) == 2


def test_notifier_retry_cooldown(monkeypatch):
    """发送失败后冷却期内不重复尝试，冷却结束后重试。"""
    attempts = []

    def fail(*a, **kw):
        attempts.append(1)
        raise MailSendError("邮件发送失败：连接超时")

    monkeypatch.setattr(notify, "send_mail", fail)
    n = LoginAlertNotifier(retry_cooldown=300)
    s = _mail_settings()
    assert asyncio.run(n.report_invalid("失效", s)) is False
    assert asyncio.run(n.report_invalid("失效", s)) is False
    assert len(attempts) == 1
    assert n.alerted is False

    n._retry_cooldown = 0
    assert asyncio.run(n.report_invalid("失效", s)) is False
    assert len(attempts) == 2


def test_session_refresh_identity_and_degrade(monkeypatch):
    """刷新身份按 isLogin 更新 uid；降级游客清掉 SESSDATA 并把 uid 归零。"""
    class Resp:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class FakeClient:
        def __init__(self):
            self.cookies = httpx.Cookies()
            self.cookies.set("SESSDATA", "OLD-SESS")
            self.payload = {"code": 0, "data": {"isLogin": True, "mid": 10086}}

        def get(self, url):
            return Resp(self.payload)

    sess = object.__new__(LiveRoomSession)
    sess.sessdata = "OLD-SESS"
    sess.uid = 10086
    sess.client = FakeClient()
    assert sess.refresh_identity() == 10086

    sess.client.payload = {"code": 0, "data": {"isLogin": False, "mid": 0}}
    assert sess.refresh_identity() == 0

    monkeypatch.setattr(LiveRoomSession, "refresh_credentials", lambda self: None)
    sess.sessdata = "OLD-SESS"
    sess.uid = 10086
    sess.client.cookies.set("SESSDATA", "OLD-SESS")
    sess.degrade_to_guest()
    assert sess.sessdata == ""
    assert sess.uid == 0
    assert "SESSDATA" not in dict(sess.client.cookies)


def test_manager_login_check_alerts_and_resets(manager, monkeypatch):
    """巡检发现失效时告警一次；恢复有效后重置周期；异常不误判。"""
    from recorder import manager as manager_mod

    sent = []

    def fake_send(settings, subject, body, **kw):
        sent.append(subject)
        return {"ok": True, "message": "已发送到 1 个收件人"}

    monkeypatch.setattr(notify, "send_mail", fake_send)
    manager.settings = _mail_settings(sessdata="VALID-SESS")
    monkeypatch.setattr(manager_mod, "verify_sessdata", lambda sd: {
        "ok": False, "mid": 0, "uname": "", "message": "Cookie 未登录或已过期"})

    asyncio.run(manager._check_login_once())
    asyncio.run(manager._check_login_once())
    assert len(sent) == 1
    assert manager.login_alert.active is True

    monkeypatch.setattr(manager_mod, "verify_sessdata", lambda sd: {
        "ok": True, "mid": 1, "uname": "u", "message": "登录有效"})
    asyncio.run(manager._check_login_once())
    assert manager.login_alert.active is False

    def boom(sd):
        raise RuntimeError("网络错误")

    monkeypatch.setattr(manager_mod, "verify_sessdata", boom)
    asyncio.run(manager._check_login_once())
    assert manager.login_alert.active is False
    assert len(sent) == 1


def test_manager_login_check_skips_guest(manager, monkeypatch):
    """未配置 SESSDATA 时跳过检查，不告警。"""
    from recorder import manager as manager_mod

    called = []
    monkeypatch.setattr(manager_mod, "verify_sessdata",
                        lambda sd: called.append(sd) or {"ok": False})
    manager.settings = _mail_settings(sessdata="")
    asyncio.run(manager._check_login_once())
    assert called == []
    assert manager.login_alert.active is False


class _FakeBus:
    def __init__(self):
        self.logs = []
        self.events = []

    def log(self, level, msg, room_id=None):
        self.logs.append((level, msg))

    def emit(self, kind, data):
        self.events.append((kind, data))


class _FakeSession:
    """录制协程测试用的会话替身：登录态 uid 非 0，刷新身份后变为 0。"""

    def __init__(self, room_id, sessdata):
        self.room_id = room_id
        self.real_room_id = room_id
        self.anchor_uid = 0
        self.live_status = 1
        self.title = "测试直播"
        self.anchor_name = "测试主播"
        self.live_start_str = ""
        self.uid = 12345
        self.degraded = False

    def refresh_identity(self):
        return 0

    def degrade_to_guest(self):
        self.degraded = True
        self.uid = 0

    def get_ws_info(self):
        return "tok", ["wss://fake"]

    def auth_payload(self, token):
        return b"{}"

    def ws_cookie_header(self):
        return ""

    def refresh_info(self):
        pass

    def get_popularity(self):
        return {"popularity": 0, "watched": "", "live_status": 1}

    def get_audience(self):
        return 0

    def close(self):
        pass


class _FakeWS:
    """最小 WS 替身：可配置为立刻结束，或回一帧 auth 拒绝。"""

    def __init__(self, reply_frame=None):
        self.reply_frame = reply_frame
        self.sent = []

    async def send(self, data):
        self.sent.append(data)

    async def close(self):
        pass

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        if self.reply_frame is not None:
            yield self.reply_frame
        return

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _run_degrade_scenario(tmp_path, monkeypatch, reply_frame):
    """运行录制协程直到降级回调触发取消，返回 (bus, fake_session, reasons)。"""
    fake_session = _FakeSession(1, "SESS")
    bus = _FakeBus()
    reasons = []

    def on_auth_invalid(reason):
        reasons.append(reason)
        raise asyncio.CancelledError()

    async def fake_video(*a, **kw):
        return None

    def fake_connect(*a, **kw):
        return _FakeWS(reply_frame)

    monkeypatch.setattr(room_task, "LiveRoomSession",
                        lambda room_id, sessdata: fake_session)
    monkeypatch.setattr(room_task, "video_supervise", fake_video)
    monkeypatch.setattr(room_task.websockets, "connect", fake_connect)
    monkeypatch.setattr(room_task.asyncio, "sleep", _no_sleep)

    settings = Settings(data_dir=str(tmp_path), sessdata="SESS")
    rt = RoomRuntime(room_id=1, vup="测试")
    try:
        asyncio.run(room_task.record_room(
            rt, settings, bus, on_auth_invalid=on_auth_invalid))
    except asyncio.CancelledError:
        pass
    return bus, fake_session, reasons


async def _no_sleep(*a, **kw):
    return None


def test_record_room_degrades_on_auth_reject(tmp_path, monkeypatch):
    """auth 被拒且登录失效时切游客身份、通知一次并继续重连。"""
    reject = P.pack(8, b'{"code":-101,"message":"not login"}')
    bus, sess, reasons = _run_degrade_scenario(tmp_path, monkeypatch, reject)
    assert sess.degraded is True
    assert len(reasons) == 1
    assert any("已切换游客身份继续录制" in m for _, m in bus.logs)


def test_record_room_degrades_before_all_node_cooldown(tmp_path, monkeypatch):
    """全节点秒踢进入熔断前先检查身份，失效则降级并跳过冷却。"""
    bus, sess, reasons = _run_degrade_scenario(tmp_path, monkeypatch, None)
    assert sess.degraded is True
    assert len(reasons) == 1
    assert not any("熔断冷却" in m for _, m in bus.logs)
