"""设置接口测试：PUT /api/settings、凭证检测、扫码登录、LLM 探活。

安全要点：响应体绝不回传 SESSDATA / LLM Key 明文；纯空格 patch 视为「不修改」。
出网点（verify_sessdata / generate_qr / poll_qr / test_connection）均在本文件内
monkeypatch 成替身，测试结束不产生任何外网请求。
"""
from __future__ import annotations

import json

import pytest

import server.app as app_mod
from recorder import autostart as autostart_mod
from recorder import bili_login as bili_login_mod
from recorder import llm_analyze as llm_mod


@pytest.mark.tc("TC-SET-B14")
def test_settings_update_ok(client):
    """PUT /api/settings 正常改值返回 200，回显脱敏后的设置。"""
    r = client.put("/api/settings",
                   json={"record_gifts": True, "offline_poll_sec": 30})
    assert r.status_code == 200
    body = r.json()
    assert body["record_gifts"] is True
    assert body["offline_poll_sec"] == 30


def test_settings_invalid_values_400(client):
    """非法取值被拒 400：video_qn 非法档位、records_subdir 带斜杠、整数为负。"""
    assert client.put("/api/settings", json={"video_qn": 123}).status_code == 400
    assert client.put("/api/settings",
                      json={"records_subdir": "a/b"}).status_code == 400
    assert client.put("/api/settings",
                      json={"offline_poll_sec": -1}).status_code == 400


def test_auto_update_idle_default_and_persistence(client, manager, isolated_paths):
    """自动升级默认关闭，开启后保存并从磁盘重新加载仍然有效。"""
    assert client.get("/api/state").json()["settings"]["auto_update_idle"] is False
    r = client.put("/api/settings", json={"auto_update_idle": True})
    assert r.status_code == 200
    assert r.json()["auto_update_idle"] is True
    from recorder.config import SettingsStore
    assert SettingsStore().settings.auto_update_idle is True


def test_autostart_status_endpoint(client, monkeypatch):
    """自启能力接口返回平台、权限和提示；探测异常也不影响设置页。"""
    monkeypatch.setattr(autostart_mod, "info", lambda: {
        "supported": False, "platform": "linux", "enabled": False,
        "active": None, "scope": "user", "linger": False,
        "reason": "用户总线不可用", "detail": "", "command": ""})
    body = client.get("/api/autostart/status").json()
    assert body["platform"] == "linux"
    assert body["linger"] is False
    assert "用户总线" in body["reason"]


def test_settings_update_source_choices(client):
    """更新源只接受 auto / github / gitee，保存后回显。"""
    r = client.put("/api/settings", json={"update_source": "Gitee"})
    assert r.status_code == 200
    assert r.json()["update_source"] == "gitee"
    assert client.put("/api/settings",
                      json={"update_source": "ftp"}).status_code == 400


@pytest.mark.tc("TC-SET-I08")
def test_settings_response_hides_secrets(client):
    """凭证不出端：响应体不含 sessdata / llm_api_key 明文，只有 *_set 布尔。"""
    r = client.put("/api/settings", json={
        "sessdata": "SESS-SECRET-123",
        "llm_api_key": "KEY-SECRET-456",
        "llm_base_url": "https://api.example.com/v1",
        "llm_model": "demo-model",
    })
    assert r.status_code == 200
    body = r.json()
    assert "sessdata" not in body and "llm_api_key" not in body
    assert body["sessdata_set"] is True and body["llm_key_set"] is True
    assert "SESS-SECRET-123" not in r.text
    assert "KEY-SECRET-456" not in r.text


@pytest.mark.tc("TC-SET-I03")
def test_settings_whitespace_keeps_secrets(client, manager):
    """纯空格 sessdata / llm_api_key 视为「不修改」，已存值不被清空。"""
    client.put("/api/settings", json={
        "sessdata": "KEEP-SESS", "llm_api_key": "KEEP-KEY",
        "llm_base_url": "https://api.example.com/v1", "llm_model": "demo-model"})

    r = client.put("/api/settings", json={"sessdata": "   ", "llm_api_key": "  "})
    assert r.status_code == 200
    assert manager.settings.sessdata == "KEEP-SESS"
    assert manager.settings.llm_api_key == "KEEP-KEY"
    assert r.json()["sessdata_set"] is True and r.json()["llm_key_set"] is True


@pytest.mark.tc("TC-ASB-L03")
def test_autostart_default_off(client):
    """默认关闭：未传 autostart 时配置为 false，响应带平台支持标记。"""
    r = client.put("/api/settings", json={"record_sc": True})
    assert r.status_code == 200
    assert r.json()["autostart"] is False
    assert "autostart_supported" in r.json()


@pytest.mark.tc("TC-ASB-B01")
def test_autostart_enable_writes_registry(client, manager, monkeypatch):
    """开启后调用系统登记并持久化；下次保存未带该字段时不再重复写注册表。"""
    calls = []
    monkeypatch.setattr(autostart_mod, "set_enabled",
                        lambda on: calls.append(on))

    r = client.put("/api/settings", json={"autostart": True})
    assert r.status_code == 200
    assert r.json()["autostart"] is True
    assert calls == [True]
    assert manager.settings.autostart is True

    r2 = client.put("/api/settings", json={"record_sc": True})
    assert r2.status_code == 200
    assert r2.json()["autostart"] is True
    assert calls == [True]


@pytest.mark.tc("TC-ASB-B02")
def test_autostart_disable_removes_registry(client, monkeypatch):
    """关闭时同样调用系统登记（删除启动项）。"""
    calls = []
    monkeypatch.setattr(autostart_mod, "set_enabled",
                        lambda on: calls.append(on))
    client.put("/api/settings", json={"autostart": True})
    r = client.put("/api/settings", json={"autostart": False})
    assert r.status_code == 200
    assert r.json()["autostart"] is False
    assert calls == [True, False]


@pytest.mark.tc("TC-ASB-E01")
def test_autostart_write_failure_400(client, manager, monkeypatch):
    """注册表写入失败：400 且配置不落盘，仍是关闭状态。"""
    def boom(on: bool) -> None:
        raise OSError("拒绝访问")

    monkeypatch.setattr(autostart_mod, "set_enabled", boom)
    r = client.put("/api/settings", json={"autostart": True})
    assert r.status_code == 400
    assert manager.settings.autostart is False

    import json
    from recorder import config as config_mod
    if config_mod.SETTINGS_FILE.exists():
        saved = json.loads(config_mod.SETTINGS_FILE.read_text(encoding="utf-8"))
        assert saved.get("autostart", False) is False


@pytest.mark.tc("TC-SET-E01")
def test_settings_guest_mode_ok(client):
    """游客模式：未填 SESSDATA 也能保存设置，sessdata_set 为 false。"""
    r = client.put("/api/settings", json={"record_sc": False})
    assert r.status_code == 200
    assert r.json()["sessdata_set"] is False


# 凭证检测

def test_test_cookie_without_sessdata(client):
    """未填 SESSDATA：test-cookie 返回 200 且 ok=false。"""
    r = client.post("/api/settings/test-cookie", json={})
    assert r.status_code == 200
    assert r.json()["ok"] is False


@pytest.mark.tc("TC-SET-B06")
def test_test_cookie_ok(client, monkeypatch):
    """patch verify_sessdata 后正常路径返回其校验结果。"""
    monkeypatch.setattr(app_mod, "verify_sessdata", lambda sd: {
        "ok": True, "mid": 42, "uname": "测试用户",
        "is_vip": False, "message": "登录有效"})
    r = client.post("/api/settings/test-cookie", json={"sessdata": "X"})
    assert r.status_code == 200
    assert r.json()["ok"] is True and r.json()["mid"] == 42


# 扫码登录

@pytest.mark.tc("TC-SET-B03")
def test_qrcode_generate_and_poll(client, manager, monkeypatch):
    """patch generate_qr / poll_qr 后正常 200；替换成抛错时接口 502。"""
    monkeypatch.setattr(bili_login_mod, "generate_qr", lambda: {
        "qrcode_key": "KEY-1", "qr_image": "data:image/png;base64,AA=="})
    r = client.post("/api/bili-qrcode/generate")
    assert r.status_code == 200
    assert r.json()["qrcode_key"] == "KEY-1"

    monkeypatch.setattr(bili_login_mod, "poll_qr", lambda key: {
        "status": "success", "sessdata": "QR-SECRET-S"})
    r2 = client.get("/api/bili-qrcode/poll", params={"qrcode_key": "KEY-1"})
    assert r2.status_code == 200
    assert r2.json()["status"] == "success"
    assert r2.json()["saved"] is True
    assert r2.json()["settings"]["sessdata_set"] is True
    assert "sessdata" not in r2.json()
    assert "QR-SECRET-S" not in r2.text
    assert manager.settings.sessdata == "QR-SECRET-S"


@pytest.mark.tc("TC-SEC-I01")
def test_qrcode_waiting_does_not_expose_credentials(client, monkeypatch):
    """非成功状态原样返回 waiting / expired，不触发设置保存。"""
    monkeypatch.setattr(bili_login_mod, "poll_qr", lambda key: {
        "status": "waiting", "code": 86101, "message": ""})
    r = client.get("/api/bili-qrcode/poll", params={"qrcode_key": "KEY-1"})
    assert r.status_code == 200
    assert r.json()["status"] == "waiting"
    assert "sessdata" not in r.json()


def test_qrcode_success_without_secret_returns_error(client, monkeypatch):
    """poll 异常给出 success 却没有凭证时返回 error，不保存空值。"""
    monkeypatch.setattr(bili_login_mod, "poll_qr",
                        lambda key: {"status": "success"})
    r = client.get("/api/bili-qrcode/poll", params={"qrcode_key": "KEY-1"})
    assert r.status_code == 200
    assert r.json()["status"] == "error"
    assert client.put("/api/settings", json={"record_sc": True}).json()[
        "sessdata_set"] is False


def test_qrcode_success_restarts_running_room(client, manager, monkeypatch):
    """扫码保存复用设置热更新：运行中的房间滚动重启，且只提交 sessdata。"""
    monkeypatch.delenv("SESSDATA", raising=False)
    client.post("/api/targets", json={"room_id": 5555})
    client.post("/api/rooms/5555/start")
    # 测试替身不创建 asyncio 任务；热更新按 tasks 枚举运行房间，这里登记占位。
    manager.tasks[5555] = object()
    calls = []
    real_stop = manager.stop_room
    real_start = manager.start_room

    async def stop(room_id):
        calls.append(("stop", room_id))
        await real_stop(room_id)

    async def start(room_id):
        calls.append(("start", room_id))
        await real_start(room_id)

    monkeypatch.setattr(manager, "stop_room", stop)
    monkeypatch.setattr(manager, "start_room", start)
    monkeypatch.setattr(bili_login_mod, "poll_qr", lambda key: {
        "status": "success", "sessdata": "QR-RESTART-SECRET"})
    r = client.get("/api/bili-qrcode/poll", params={"qrcode_key": "KEY-1"})
    assert r.status_code == 200
    assert calls == [("stop", 5555), ("start", 5555)]


def test_qrcode_env_override_is_reported(client, manager, monkeypatch):
    """环境变量覆盖时仍保存扫码值，但明确提示它尚未成为运行时凭证。"""
    monkeypatch.setenv("SESSDATA", "ENV-STILL-WINS")
    monkeypatch.setattr(bili_login_mod, "poll_qr", lambda key: {
        "status": "success", "sessdata": "QR-FILE-VALUE"})
    r = client.get("/api/bili-qrcode/poll", params={"qrcode_key": "KEY-1"})
    assert r.status_code == 200
    assert r.json()["env_override"] is True
    assert "仍优先" in r.json()["message"]
    assert manager.settings.sessdata == "QR-FILE-VALUE"
    assert manager.settings.effective_sessdata() == "ENV-STILL-WINS"
    assert "ENV-STILL-WINS" not in r.text
    assert "QR-FILE-VALUE" not in r.text


def test_qrcode_save_failure_hides_exception(client, manager, monkeypatch):
    """保存失败只回固定提示，不把凭证或底层路径带进响应。"""
    monkeypatch.setattr(bili_login_mod, "poll_qr", lambda key: {
        "status": "success", "sessdata": "QR-SAVE-FAIL-SECRET"})

    async def fail(patch):
        assert patch == {"sessdata": "QR-SAVE-FAIL-SECRET"}
        raise OSError("C:\\private\\settings.json write failed")

    monkeypatch.setattr(manager, "apply_settings", fail)
    r = client.get("/api/bili-qrcode/poll", params={"qrcode_key": "KEY-1"})
    assert r.status_code == 500
    assert "QR-SAVE-FAIL-SECRET" not in r.text
    assert "C:\\private" not in r.text


def test_qrcode_redaction_covers_all_login_tickets(caplog):
    """异常成功响应写日志前，各类票据和 Cookie 都必须打码。"""
    text = ('https://passport.test/crossDomain?ticket=TICKET-SECRET'
            '&refresh_token=REFRESH-SECRET '
            'SESSDATA=SESS-SECRET; bili_jct=CSRF-SECRET '
            'Cookie: SESSDATA=OTHER-SECRET; bili_jct=OTHER-CSRF '
            + json.dumps({"SESSDATA": "JSON-SECRET",
                          "ticket": "JSON-TICKET",
                          "refresh_token": "JSON-REFRESH"}, ensure_ascii=False))
    redacted = bili_login_mod._redact_sensitive(text)
    for secret in ("TICKET-SECRET", "REFRESH-SECRET", "SESS-SECRET",
                   "CSRF-SECRET", "OTHER-SECRET", "OTHER-CSRF",
                   "JSON-SECRET", "JSON-TICKET", "JSON-REFRESH"):
        assert secret not in redacted
    assert "***" in redacted


def test_qrcode_httpx_info_logs_disabled():
    """httpx 不输出含 ticket 的请求 URL；warning 及以上仍可记录。"""
    import logging
    assert logging.getLogger("httpx").level >= logging.WARNING


def test_qrcode_errors_502(client, monkeypatch):
    """B 站侧异常（抛 BiliLoginError）时，generate / poll 均返回 502。"""
    def boom():
        raise bili_login_mod.BiliLoginError("B 站异常")

    def boom_poll(key):
        raise bili_login_mod.BiliLoginError("B 站异常")

    monkeypatch.setattr(bili_login_mod, "generate_qr", boom)
    monkeypatch.setattr(bili_login_mod, "poll_qr", boom_poll)
    assert client.post("/api/bili-qrcode/generate").status_code == 502
    assert client.get("/api/bili-qrcode/poll",
                      params={"qrcode_key": "KEY-1"}).status_code == 502


# LLM 探活

def test_test_llm_missing_key(client):
    """缺 API Key：test-llm 返回 200 且 ok=false，不发起请求。"""
    r = client.post("/api/settings/test-llm", json={
        "base_url": "https://api.example.com/v1", "model": "demo-model"})
    assert r.status_code == 200
    assert r.json()["ok"] is False


def test_test_llm_ok(client, monkeypatch):
    """patch test_connection 成功：正常返回 200 与其结果。"""
    async def fake(*, base_url, api_key, model):
        return {"ok": True, "reply": "正常", "latency_ms": 3}

    monkeypatch.setattr(llm_mod, "test_connection", fake)
    r = client.post("/api/settings/test-llm", json={
        "base_url": "https://api.example.com/v1", "api_key": "k", "model": "demo-model"})
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_test_llm_config_error_400(client, monkeypatch):
    """patch test_connection 抛 LLMConfigError → 400。"""
    async def fake(*, base_url, api_key, model):
        raise llm_mod.LLMConfigError("配置不当")

    monkeypatch.setattr(llm_mod, "test_connection", fake)
    r = client.post("/api/settings/test-llm", json={
        "base_url": "https://api.example.com/v1", "api_key": "k", "model": "demo-model"})
    assert r.status_code == 400


def test_test_llm_runtime_error_ok_false(client, monkeypatch):
    """patch test_connection 抛 LLMRuntimeError → 200 且 ok=false。"""
    async def fake(*, base_url, api_key, model):
        raise llm_mod.LLMRuntimeError("连不通")

    monkeypatch.setattr(llm_mod, "test_connection", fake)
    r = client.post("/api/settings/test-llm", json={
        "base_url": "https://api.example.com/v1", "api_key": "k", "model": "demo-model"})
    assert r.status_code == 200
    assert r.json()["ok"] is False


# 邮件通知


MAIL_PATCH = {
    "mail_enabled": True,
    "mail_smtp_host": "smtp.example.com",
    "mail_smtp_port": 465,
    "mail_security": "ssl",
    "mail_username": "sender@example.com",
    "mail_password": "AUTH-SECRET-1",
    "mail_from": "",
    "mail_to": "admin@example.com",
}


def test_mail_settings_persist_and_hide_password(client, manager):
    """邮件配置保存并回显脱敏结果；授权码落盘加密，重新加载仍可用。"""
    r = client.put("/api/settings", json=MAIL_PATCH)
    assert r.status_code == 200
    body = r.json()
    assert body["mail_enabled"] is True
    assert body["mail_smtp_host"] == "smtp.example.com"
    assert body["mail_password_set"] is True
    assert "mail_password" not in body
    assert "AUTH-SECRET-1" not in r.text

    from recorder.config import SETTINGS_FILE, SettingsStore
    raw = SETTINGS_FILE.read_text(encoding="utf-8")
    assert "AUTH-SECRET-1" not in raw
    reloaded = SettingsStore().settings
    assert reloaded.mail_password == "AUTH-SECRET-1"
    assert reloaded.mail_to == "admin@example.com"


def test_mail_password_whitespace_keeps_saved(client, manager):
    """纯空格 mail_password 视为不修改，已保存授权码不被清空。"""
    client.put("/api/settings", json=MAIL_PATCH)
    r = client.put("/api/settings", json={"mail_password": "   "})
    assert r.status_code == 200
    assert manager.settings.mail_password == "AUTH-SECRET-1"
    assert r.json()["mail_password_set"] is True


def test_mail_settings_validation_400(client):
    """非法端口、加密方式、收件人以及启用时缺项均返回 400。"""
    assert client.put("/api/settings",
                      json={"mail_smtp_port": 0}).status_code == 400
    assert client.put("/api/settings",
                      json={"mail_security": "tls"}).status_code == 400
    assert client.put("/api/settings",
                      json={"mail_to": "bad-addr"}).status_code == 400
    assert client.put("/api/settings",
                      json={"mail_enabled": True,
                            "mail_smtp_host": "",
                            "mail_to": "admin@example.com"}).status_code == 400


def test_test_mail_endpoint_uses_form_overrides(client, manager, monkeypatch):
    """测试发送接口合并表单值，授权码留空回退已保存值。"""
    from recorder import notify as notify_mod

    client.put("/api/settings", json=MAIL_PATCH)
    captured = {}

    def fake_send(settings, subject, body, **kw):
        captured["host"] = settings.mail_smtp_host
        captured["to"] = settings.mail_to
        captured["pwd"] = settings.mail_password
        captured["subject"] = subject
        return {"ok": True, "message": "已发送到 1 个收件人"}

    monkeypatch.setattr(notify_mod, "send_mail", fake_send)
    r = client.post("/api/settings/test-mail", json={
        "smtp_host": "smtp.other.com",
        "mail_to": "ops@example.com",
        "password": "",
    })
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert captured["host"] == "smtp.other.com"
    assert captured["to"] == "ops@example.com"
    assert captured["pwd"] == "AUTH-SECRET-1"
    assert "AUTH-SECRET-1" not in r.text


def test_test_mail_endpoint_config_error_and_send_error(client, monkeypatch):
    """缺配置返回 400；SMTP 发送失败返回 200 且 ok=false。"""
    from recorder import notify as notify_mod

    r = client.post("/api/settings/test-mail", json={"mail_to": "a@b.com"})
    assert r.status_code == 400

    def fail(settings, subject, body, **kw):
        raise notify_mod.MailSendError("邮件发送失败：连接超时")

    monkeypatch.setattr(notify_mod, "send_mail", fail)
    r2 = client.post("/api/settings/test-mail", json={
        "smtp_host": "smtp.example.com",
        "username": "u@example.com",
        "password": "p",
        "mail_to": "a@b.com",
    })
    assert r2.status_code == 200
    assert r2.json()["ok"] is False
    assert "连接超时" in r2.json()["message"]
