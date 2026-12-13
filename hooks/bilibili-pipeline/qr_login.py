#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
B站扫码登录，刷新投稿用 Cookie
==============================
两阶段执行，避免阻塞：

  python qr_login.py --make           生成二维码图片 + 保存 qrcode_key
  python qr_login.py --poll [--wait N] 轮询扫码结果，成功后写回 cookies.json
  python qr_login.py --check           只读检查登录态，输出脱敏身份

成功后：
- 用新登录返回的 Set-Cookie 覆盖 SESSDATA / bili_jct / DedeUserID 等；
- 补齐 buvid3 / buvid4（设备指纹）；
- 丢弃旧会话的 sid / sec_ck（由 biliup 按新会话重新申领）；
- 原文件备份为 cookies.json.bak-<时间戳>。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import paths  # noqa: E402

COOKIE_FILE = paths.cookie_file()
STATE_FILE = paths.qr_state_file()
QR_PNG = paths.qr_png_file()
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HDR = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}

GEN = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll?qrcode_key="
SPI = "https://api.bilibili.com/x/frontend/finger/spi"
NAV = "https://api.bilibili.com/x/web-interface/nav"


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers=HDR)
    return json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))


def flatten(cfg: object) -> list[dict]:
    """兼容 biliup 的 cookie_info、Cookie 列表和普通键值 JSON。"""
    if isinstance(cfg, dict) and "cookie_info" in cfg:
        cookie_info = cfg.get("cookie_info") or {}
        cookies = cookie_info.get("cookies") if isinstance(cookie_info, dict) else []
        return [c for c in (cookies or []) if isinstance(c, dict)]
    if isinstance(cfg, list):
        return [c for c in cfg if isinstance(c, dict)]
    if isinstance(cfg, dict):
        return [{"name": k, "value": v} for k, v in cfg.items()]
    return []


def cookie_header(cfg: object) -> str:
    """只从本地 Cookie 构造请求头，不把任何值写入日志。"""
    parts = []
    for cookie in flatten(cfg):
        name = str(cookie.get("name") or "").strip()
        value = cookie.get("value")
        if name and value is not None:
            parts.append(f"{name}={value}")
    return "; ".join(parts)


def mask_uid(uid: object) -> str:
    """UID 只保留前两位和后两位；短 UID 全部掩码。"""
    text = str(uid or "").strip()
    if len(text) <= 4:
        return "*" * len(text)
    return f"{text[:2]}{'*' * (len(text) - 4)}{text[-2:]}"


def login_status() -> tuple[bool, str]:
    """只读 nav 接口检查登录态，返回是否有效及脱敏身份，不触发投稿。"""
    try:
        cfg = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
    except OSError:
        return False, "失效：Cookie 文件不存在或不可读"
    except ValueError:
        return False, "失效：Cookie JSON 格式无效"
    if not cookie_header(cfg):
        return False, "失效：Cookie 中没有可用字段"

    req = urllib.request.Request(
        NAV, headers={**HDR, "Cookie": cookie_header(cfg)}
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            body = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        return False, f"失效：登录检查请求失败（{type(exc).__name__}）"

    if not isinstance(body, dict):
        return False, "失效：登录接口响应格式异常"
    if body.get("code") != 0:
        return False, f"失效（接口码 {body.get('code')}）"
    data = body.get("data") or {}
    if not data.get("isLogin"):
        return False, "失效（接口未识别登录态）"
    uid = mask_uid(data.get("mid"))
    uname = str(data.get("uname") or "").strip()
    identity = f"DedeUserID={uid or '未知'}"
    if uname:
        identity += f" uname={uname}"
    return True, f"有效 {identity}"


def make() -> None:
    """向 B 站申请扫码 key，并把二维码和临时状态写到统一路径。"""
    d = get_json(GEN)
    if d.get("code") != 0:
        raise SystemExit(f"生成二维码失败: {d.get('code')} {d.get('message')}")
    data = d["data"]
    url, key = data["url"], data["qrcode_key"]

    import segno
    QR_PNG.parent.mkdir(parents=True, exist_ok=True)
    segno.make(url, error="m").save(str(QR_PNG), scale=8, border=3)
    QR_PNG.chmod(0o600)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps({"key": key, "url": url,
                                      "at": datetime.now().isoformat(timespec="seconds")},
                                     ensure_ascii=False), encoding="utf-8")
    STATE_FILE.chmod(0o600)
    log(f"二维码已生成: {QR_PNG}")
    log("扫码临时状态已保存，有效期内请使用二维码登录")


def poll(wait: int) -> None:
    """轮询扫码结果；成功后合并新 Cookie，过期或超时则退出。"""
    if not STATE_FILE.is_file():
        raise SystemExit("缺少二维码状态文件，请先执行 --make")
    key = json.loads(STATE_FILE.read_text(encoding="utf-8"))["key"]

    deadline = time.time() + wait
    last = None
    while time.time() < deadline:
        req = urllib.request.Request(POLL + key, headers=HDR)
        with urllib.request.urlopen(req, timeout=20) as r:
            body = json.loads(r.read().decode("utf-8"))
            raw_cookies = r.headers.get_all("Set-Cookie") or []
        code = (body.get("data") or {}).get("code")
        if code != last:
            last = code
            log(f"扫码状态: {code} {body.get('message') or ''}")
        if code == 0:
            apply_cookies(raw_cookies, body)
            return
        if code == 86038:
            raise SystemExit("二维码已过期，请重新执行 --make")
        time.sleep(2)
    raise SystemExit("等待超时，未完成扫码")


def apply_cookies(raw_cookies: list[str], body: dict) -> None:
    """合并登录返回的 Cookie，作废旧创作者会话字段并保留本地备份。"""
    got: dict[str, str] = {}
    for line in raw_cookies:
        head = line.split(";", 1)[0]
        if "=" not in head:
            continue
        k, v = head.split("=", 1)
        if v:
            got[k.strip()] = v.strip()

    # poll 返回的 crossDomain url 里也带着关键参数，作为补充来源
    url = (body.get("data") or {}).get("url") or ""
    if "?" in url:
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(url).query)
        for k in ("SESSDATA", "bili_jct", "DedeUserID", "sid"):
            if k in q and q[k]:
                got.setdefault(k, q[k][0])

    if "SESSDATA" not in got:
        raise SystemExit("登录成功但未取得 SESSDATA，终止写回")

    # 设备指纹
    try:
        spi = get_json(SPI).get("data") or {}
        if spi.get("b_3"):
            got["buvid3"] = spi["b_3"]
        if spi.get("b_4"):
            got["buvid4"] = spi["b_4"]
    except Exception as e:
        log(f"获取 buvid 失败（可忽略）: {e}")

    cfg = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
    old = flatten(cfg)
    merged: dict[str, str] = {c["name"]: c["value"] for c in old}
    merged.update(got)
    # 旧会话的创作者中心凭证作废，交由 biliup 重新申领
    for k in ("sid", "sec_ck"):
        merged.pop(k, None)

    if COOKIE_FILE.is_file():
        bak = COOKIE_FILE.with_name(
            f"{COOKIE_FILE.name}.bak-{datetime.now():%Y%m%d-%H%M%S}"
        )
        shutil.copy2(COOKIE_FILE, bak)
        log(f"已备份: {bak.name}")

    cookies = [{"name": k, "value": v} for k, v in merged.items()]
    if isinstance(cfg, dict) and "cookie_info" in cfg:
        cfg["cookie_info"]["cookies"] = cookies
    else:
        cfg = {"cookie_info": {"cookies": cookies}, "token_info": {}}
    COOKIE_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"已写入 {len(cookies)} 个 Cookie: {list(merged.keys())}")


def main(argv: list[str] | None = None) -> None:
    """扫码登录入口；argv 供测试注入参数。"""
    ap = argparse.ArgumentParser()
    ap.add_argument("--make", action="store_true")
    ap.add_argument("--poll", action="store_true")
    ap.add_argument("--check", action="store_true",
                    help="只读检查登录态，输出脱敏 UID/uname，不扫码、不投稿")
    ap.add_argument("--wait", type=int, default=180, help="轮询等待秒数，默认 180")
    a = ap.parse_args(argv)
    if a.make:
        make()
    elif a.poll:
        poll(a.wait)
    elif a.check:
        valid, message = login_status()
        print(message, flush=True)
        sys.exit(0 if valid else 1)
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
