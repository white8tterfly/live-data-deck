"""本地访问防护测试：Host / Origin、安全响应头与 WebSocket 拒绝。"""
from __future__ import annotations

import socket

import pytest
from fastapi.testclient import TestClient

import server.app as app_mod


def test_security_headers_on_api_and_page(client):
    """API 与首页都带基础防嗅探 / 防嵌套 / 不带来源头。"""
    r = client.get("/api/state")
    assert r.status_code == 200
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    assert client.get("/").headers["X-Frame-Options"] == "DENY"


@pytest.mark.parametrize("host", [
    "evil.example", "127.0.0.1.evil.com", "localhost:not-a-port",
    "localhost:99999", "localhost@evil.example",
])
def test_public_host_rejected_in_loopback_mode(client, host):
    """默认只监听本机时，伪造公网 Host 不进入业务路由。"""
    r = client.get("/api/state", headers={"host": host})
    assert r.status_code == 400
    assert "非法 Host" in r.json()["detail"]


def test_same_origin_and_headerless_requests_allowed(client):
    """同源浏览器请求和无 Origin 的本机命令行请求均可用。"""
    origin = "http://127.0.0.1:8787"
    assert client.get("/api/state", headers={"origin": origin}).status_code == 200
    r = client.put("/api/settings", json={"record_gifts": True},
                   headers={"origin": origin})
    assert r.status_code == 200
    assert client.put("/api/settings", json={"record_gifts": False}).status_code == 200


@pytest.mark.parametrize("method", ["get", "post", "put", "delete"])
def test_cross_origin_requests_rejected(client, method):
    """恶意网页的读取和写操作都不能跨源调用本地 API。"""
    kwargs = {"headers": {"origin": "https://evil.example"}}
    if method in ("post", "put"):
        kwargs["json"] = {}
    r = getattr(client, method)("/api/state", **kwargs)
    assert r.status_code == 403


def test_origin_default_port_normalization(client):
    """显式默认端口与省略端口视为同源，端口不同仍拒绝。"""
    assert app_mod._origin_allowed("http://127.0.0.1", "127.0.0.1:80")
    assert app_mod._origin_allowed("https://localhost:443", "localhost")
    assert not app_mod._origin_allowed("http://127.0.0.1:8080",
                                       "127.0.0.1:8787")


def test_null_origin_rejected(client):
    """file:// 或沙箱页面常见的 Origin: null 不放行。"""
    r = client.get("/api/state", headers={"origin": "null"})
    assert r.status_code == 403


def test_extra_allowed_host(client, manager, monkeypatch):
    """显式配置的反向代理域名可用，其他域名仍拒绝。"""
    monkeypatch.setenv("LDD_ALLOWED_HOSTS", "deck.example.test")
    app = app_mod.create_app()
    app.state.mgr = manager
    c = TestClient(app, base_url="http://127.0.0.1:8787")
    assert c.get("/api/state", headers={"host": "deck.example.test"}).status_code == 200
    assert c.get("/api/state", headers={"host": "other.example"}).status_code == 400
    c.close()


def test_lan_mode_allows_private_ip_and_hostname(monkeypatch):
    """监听局域网时接受私网 IP 与本机主机名，但不接受任意公网域名。"""
    monkeypatch.setattr(socket, "gethostname", lambda: "my-pc")
    allowed = app_mod._allowed_hosts("0.0.0.0")
    assert app_mod._host_allowed("192.168.1.20:8787", "0.0.0.0", allowed)
    assert app_mod._host_allowed("my-pc:8787", "0.0.0.0", allowed)
    assert not app_mod._host_allowed("evil.example", "0.0.0.0", allowed)


def test_websocket_cross_origin_rejected(client):
    """跨源 WebSocket 在 accept 前关闭，不进入消息循环。"""
    with pytest.raises(Exception):
        with client.websocket_connect(
                "/api/ws", headers={"origin": "https://evil.example"}):
            pass


def test_websocket_same_origin_allowed(client):
    """同源 WebSocket 能收到首份快照。"""
    with client.websocket_connect(
            "/api/ws",
            headers={"host": "127.0.0.1:8787",
                     "origin": "http://127.0.0.1:8787"}) as ws:
        msg = ws.receive_json()
        assert msg["type"] == "snapshot"
