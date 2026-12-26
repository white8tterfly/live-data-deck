"""单场直播战报：jsonl 聚合 + Pillow 一页 PNG 长图渲染。

数据口径：
- 人气值（popularity）来自 WS op=3 心跳应答（25s 粒度），是 B 站平台加权
  指标，非真实独立人数；旧版录制文件没有该字段，曲线区显示缺数据提示
- 营收 = SC 金额(price_rmb) + 金礼物（total_coin/1000）+ 大航海（total_coin/1000），
  银瓜子免费礼物不计；战报、分析页与弹窗共用这一口径
"""
from __future__ import annotations

import io
import json
import math
import os
import shutil
import subprocess
import sys
import time
from collections import Counter
from functools import lru_cache
from pathlib import Path

from .analysis import MEDAL_LEVEL_LABELS, medal_level_label
from .filters import record_user_key
from .startup import no_window_kwargs
from .theme import COLOR_KEYS, ReportTheme

MARGIN = 36

# 各平台常见中文字体，按优先级排列。主题里显式填写的路径永远排在这些之前，
# 这里只兜底「用户没配置字体」的默认场景，避免非 Windows 平台把中文画成方块。
_PLATFORM_FONTS = {
    "windows": {
        False: ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf"),
        True: ("C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/simhei.ttf"),
    },
    "macos": {
        False: ("/System/Library/Fonts/PingFang.ttc",
                "/System/Library/Fonts/STHeiti Light.ttc",
                "/Library/Fonts/Arial Unicode.ttf"),
        True: ("/System/Library/Fonts/PingFang.ttc",
               "/System/Library/Fonts/STHeiti Medium.ttc",
               "/Library/Fonts/Arial Unicode.ttf"),
    },
    "linux": {
        False: ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
                "/usr/share/fonts/wenquanyi/wqy-microhei/wqy-microhei.ttc",
                "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
                "/usr/share/fonts/truetype/arphic/uming.ttc"),
        True: ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
               "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Bold.ttc",
               "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
               "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
               "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
               "/usr/share/fonts/wenquanyi/wqy-microhei/wqy-microhei.ttc",
               "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
    },
}


def _current_platform() -> str:
    """当前平台名，仅用于挑选默认中文字体。"""
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


@lru_cache(maxsize=1)
def _fontconfig_cjk_files() -> tuple[str, ...]:
    """用 fontconfig 列出声明支持简体中文的字体文件；命令缺失或失败返回空。

    静态候选只覆盖常见发行版路径，用户把字体装在自定义目录时靠这一步补上。
    结果进程内缓存，避免每次出图都拉起子进程。
    """
    exe = shutil.which("fc-list")
    if not exe:
        return ()
    try:
        p = subprocess.run([exe, "-f", "%{file}\n", ":lang=zh-cn"],
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=5,
                           **no_window_kwargs())
    except (OSError, subprocess.SubprocessError):
        return ()
    if p.returncode != 0:
        return ()
    files: list[str] = []
    for line in p.stdout.splitlines():
        f = line.strip()
        if f and f not in files:
            files.append(f)
    return tuple(files)


def _platform_font_paths(bold: bool, platform: str | None = None) -> list[str]:
    """取平台中文字体候选，去重保序；platform 参数仅供测试指定。"""
    plat = platform or _current_platform()
    paths = list(_PLATFORM_FONTS.get(plat, {}).get(bold, ()))
    if plat == "linux":
        paths.extend(_fontconfig_cjk_files())
    return list(dict.fromkeys(paths))


def _hex2rgb(h: str) -> tuple[int, int, int]:
    """#RRGGBB → (r, g, b)。"""
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


class Palette:
    """主题色板（RGB tuple），属性名与 theme.COLOR_KEYS 一一对应。"""
    __slots__ = COLOR_KEYS

    def __init__(self, th: ReportTheme):
        for k in COLOR_KEYS:
            setattr(self, k, _hex2rgb(getattr(th, k)))


def _apply_font_weight(font, weight: int) -> None:
    """把可变字体的 wght 轴设为目标字重；普通字体和不兼容接口直接跳过。

    Pillow 的 axis["name"] 在不同版本可能是 b"Weight" 或 "wght"，不能只按
    OpenType 标签匹配。多轴字体的其他轴沿用默认值，目标字重限制在字体范围内。
    """
    try:
        axes = font.get_variation_axes()
        values = []
        found = False
        for axis in axes:
            name = axis.get("name", "")
            if isinstance(name, bytes):
                name = name.decode("ascii", errors="replace")
            tag = str(axis.get("tag", "")).strip().lower()
            is_weight = tag == "wght" or str(name).strip().lower() in {
                "wght", "weight"}
            if is_weight:
                minimum = float(axis.get("minimum", 100))
                maximum = float(axis.get("maximum", 900))
                values.append(min(maximum, max(minimum, float(weight))))
                found = True
            else:
                values.append(axis.get("default", axis.get("minimum")))
        if found and all(value is not None for value in values):
            font.set_variation_by_axes(values)
    except (OSError, ValueError, TypeError, AttributeError):
        return


class FontResolver:
    """按主题加载字体：自定义路径优先，其次平台中文字体候选，最后 PIL 内置默认。"""

    def __init__(self, th: ReportTheme):
        self._scale = th.font_scale
        self._regular = th.font_regular
        self._bold = th.font_bold
        self._fallbacks = {
            False: _platform_font_paths(False),
            True: _platform_font_paths(True),
        }
        # 系统只有常规字体时照样能画粗体：笔画细一点无妨，掉到无中文字形的内置字体才是问题
        self._fallbacks[True] += [p for p in self._fallbacks[False]
                                  if p not in self._fallbacks[True]]
        self._cache: dict = {}

    def get(self, size: int, bold: bool = False):
        """取字体；实际字号 = 档位 × 主题缩放，缓存按主题路径、粗体与像素字号区分。"""
        from PIL import ImageFont
        # 字号档位在加载时整体缩放，缓存按实际像素字号区分
        size = max(1, int(round(size * self._scale)))
        want = self._bold if bold else self._regular
        key = (want or "", bold, size)
        if key not in self._cache:
            font = None
            from .fonts import get_preset, resolve_font_path

            preset = get_preset(want)
            primary = resolve_font_path(want)
            noto = resolve_font_path("noto")
            platform = self._fallbacks[bold]
            if preset is not None and preset.system_only:
                # 系统字体没有可分发文件，先走平台候选，再由 Noto 兜底。
                candidates = [*platform, str(noto)]
            elif want and primary is not None:
                # 自定义路径保持用户输入原样，避免改变旧平台 / 测试路径的表示。
                selected = str(primary) if preset is not None else want
                candidates = [selected, *platform, str(noto)]
            elif preset is not None or not want:
                candidates = [str(noto), *platform]
            else:
                candidates = [*platform, str(noto)]
            candidates = list(dict.fromkeys(p for p in candidates if p))
            for p in candidates:
                try:
                    font = ImageFont.truetype(p, size)
                    _apply_font_weight(font, 700 if bold else 400)
                    break
                except OSError:
                    continue
            self._cache[key] = font or ImageFont.load_default()
        return self._cache[key]


def _iter_records(path: Path):
    """逐行读 jsonl，跳过空行与坏行（单行解析失败不影响整场）。"""
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue


def summarize_file(path: Path) -> dict:
    """离线聚合单个录制文件，返回渲染战报所需的全部字段。

    header 取首条 session_header；弹幕/SC/礼物/人气逐条累加；
    dm_bars 始终按 60s 分桶，与「弹幕峰值」卡片口径一致。
    """
    header = {}
    danmaku = users_n = sc_n = gift_n = guard_n = 0
    sc_amount = gift_amount = guard_amount = 0.0
    t0 = t1 = None
    user_set: set[str] = set()
    texts: Counter = Counter()
    medal_msgs: Counter = Counter()      # 等级档位 -> 带牌弹幕条数
    medal_users: dict[str, set[str]] = {}  # 等级档位 -> 发言人集合
    badged_msgs = 0                      # 带粉丝牌的弹幕条数（含等级缺失）
    sc_users: dict[str, dict] = {}
    minutes: Counter = Counter()
    rev_minutes: dict[int, float] = {}
    pop_series: list[list[int]] = []
    aud_series: list[list[int]] = []
    watched_recorded = ""  # 录制时随人气采样落盘的「累计看过」最后值

    for rec in _iter_records(path):
        typ = rec.get("_type")
        if typ == "session_header" and not header:
            header = rec
        elif typ == "danmaku":
            danmaku += 1
            uid = record_user_key(rec)
            if uid:
                user_set.add(uid)
            ts = int(rec.get("ts", 0) or 0)
            if ts:
                t0 = ts if t0 is None else min(t0, ts)
                t1 = ts if t1 is None else max(t1, ts)
                minutes[ts - ts % 60] += 1
            if rec.get("text"):
                texts[rec["text"]] += 1
            medal = rec.get("medal")
            if isinstance(medal, dict) and medal.get("name"):
                badged_msgs += 1
                label = medal_level_label(medal.get("level"))
                if label:
                    medal_msgs[label] += 1
                    if uid:
                        medal_users.setdefault(label, set()).add(uid)
        elif typ == "super_chat":
            sc_n += 1
            sc_amount += float(rec.get("price_rmb", 0) or 0)
            ts = int(rec.get("ts", 0) or 0)
            if ts:
                t0 = ts if t0 is None else min(t0, ts)
                t1 = ts if t1 is None else max(t1, ts)
            uid = record_user_key(rec)
            if uid:
                u = sc_users.setdefault(uid, {"uname": rec.get("uname_anon", ""),
                                              "count": 0, "amount": 0.0})
                u["count"] += 1
                u["amount"] += float(rec.get("price_rmb", 0) or 0)
            price = float(rec.get("price_rmb", 0) or 0)
            if ts and price:
                m = ts - ts % 60
                rev_minutes[m] = rev_minutes.get(m, 0.0) + price
        elif typ == "gift":
            gift_n += 1
            if str(rec.get("coin_type", "")).lower() == "gold":
                amount = float(rec.get("total_coin", 0) or 0) / 1000
                gift_amount += amount
                ts = int(rec.get("ts", 0) or 0)
                if ts and amount:
                    m = ts - ts % 60
                    rev_minutes[m] = rev_minutes.get(m, 0.0) + amount
        elif typ == "guard":
            guard_n += 1
            amount = float(rec.get("total_coin", 0) or 0) / 1000
            if amount > 0:
                guard_amount += amount
                ts = int(rec.get("ts", 0) or 0)
                if ts:
                    m = ts - ts % 60
                    rev_minutes[m] = rev_minutes.get(m, 0.0) + amount
        elif typ == "popularity":
            ts = int(rec.get("ts", 0) or 0)
            val = int(rec.get("popularity", 0) or 0)
            # val<=1 为无效采样（早期版本 WS 心跳在现网固定回 1 的脏数据）
            if ts and val > 1:
                pop_series.append([ts, val])
            w = str(rec.get("watched") or "").strip()
            if w:
                watched_recorded = w

        elif typ == "audience":
            ts = int(rec.get("ts", 0) or 0)
            val = int(rec.get("audience", 0) or 0)
            if ts and val > 0:
                aud_series.append([ts, val])

    pop_series.sort(key=lambda p: p[0])
    aud_series.sort(key=lambda p: p[0])
    pop_vals = [v for _, v in pop_series]
    aud_vals = [v for _, v in aud_series]
    peak_minute = max(minutes.items(), key=lambda kv: kv[1]) if minutes else (0, 0)
    span = (t1 - t0) if t0 and t1 else 0
    date_str = ""
    if t0:
        date_str = time.strftime("%Y-%m-%d", time.localtime(t0))
    elif header.get("collected_at"):
        date_str = header["collected_at"][:10]

    # 弹幕分钟桶（始终 60s，与"弹幕峰值"卡片口径一致；长直播柱密但不合并）
    dm_bars = []
    dm_bucket = 60
    if t0 and t1 and span > 0:
        n = span // 60 + 1
        raw = [0] * n
        for m, c in minutes.items():
            idx = min(n - 1, (m - t0) // 60)
            raw[idx] += c
        dm_bars = raw

    # 营收曲线：按分钟铺满场次时间轴，没有营收的分钟补 0，折线才不会跨空档直连
    rev_series = []
    rev_keys = sorted(rev_minutes)
    if rev_keys:
        lo = min([x for x in (t0, rev_keys[0]) if x])
        hi = max([x for x in (t1, rev_keys[-1]) if x])
        base = lo - lo % 60
        for ts in range(base, hi + 1, 60):
            rev_series.append([ts, round(rev_minutes.get(ts, 0.0), 2)])
    rev_peak = max(rev_minutes.values()) if rev_minutes else 0.0

    return {
        "vup": header.get("vup") or path.parent.name,
        "anchor": header.get("anchor_name", ""),
        "title": header.get("title", ""),
        "room_id": header.get("room_id", 0),
        "cover_url": header.get("cover_url", ""),
        "live_start": header.get("live_start", ""),
        "date": date_str,
        "start_ts": t0, "end_ts": t1, "span_sec": span,
        "danmaku": danmaku,
        "users": len(user_set),
        "sc_count": sc_n,
        "sc_amount": round(sc_amount, 2),
        "gift_count": gift_n,
        "gift_amount": round(gift_amount, 2),
        "guard_count": guard_n,
        "guard_amount": round(guard_amount, 2),
        "revenue": round(sc_amount + gift_amount + guard_amount, 2),
        "pop_series": pop_series,
        "pop_peak": max(pop_vals) if pop_vals else 0,
        "pop_avg": round(sum(pop_vals) / len(pop_vals)) if pop_vals else 0,
        "has_pop": bool(pop_series),
        "aud_series": aud_series,
        "aud_peak": max(aud_vals) if aud_vals else 0,
        "has_aud": bool(aud_series),
        "rev_series": rev_series,
        "rev_peak": round(rev_peak, 2),
        "has_rev": bool(rev_minutes),
        "watched_show": "",
        "watched_recorded": watched_recorded,
        "dm_peak": {"ts": peak_minute[0], "count": peak_minute[1]},
        "dm_bars": dm_bars,
        "dm_bucket": dm_bucket,
        "top_texts": texts.most_common(10),
        "top_sc": sorted(sc_users.values(),
                         key=lambda u: u["amount"], reverse=True)[:5],
        "medal_levels": [
            {"label": label, "messages": medal_msgs[label],
             "users": len(medal_users.get(label, ()))}
            for label in MEDAL_LEVEL_LABELS if medal_msgs[label]
        ],
        "medal_badged": badged_msgs,
        "medal_rate": round(badged_msgs * 100 / danmaku, 1) if danmaku else 0.0,
    }


def enrich_online(s: dict, sessdata: str = "") -> dict:
    """尽力而为补：封面（旧文件没有）与「累计看过」文案。失败静默。

    注意（2026-10 实测）：
    - getInfoByRoom 必须带浏览器指纹 cookie + wbi 签名，否则返回 -352；
    - 「累计看过」在顶层 watched_show.text_large（旧版是 watched.show，做兼容）；
    - 该字段直播中为真实累计（如「5798人看过」），下播后会被重置成个位数的无意义值，
      因此只在 room_info.live_status==1 时采用；
    - 在线接口只能拿到房间「当前」状态，无法还原某场历史直播，旧文件补不到。
    """
    s.setdefault("live_status_now", None)
    try:
        import httpx
        from . import protocol as P
        room = s.get("room_id")
        if not room:
            return s
        cookies = {"SESSDATA": sessdata} if sessdata else None
        with httpx.Client(headers=P.HEADERS, cookies=cookies, timeout=12,
                          follow_redirects=True) as cli:
            P.init_risk_cookies(cli)
            if not s.get("cover_url"):
                info = cli.get(
                    "https://api.live.bilibili.com/room/v1/Room/get_info",
                    params={"room_id": room}).json().get("data", {})
                s["cover_url"] = (info.get("keyframe", "")
                                  or info.get("user_cover", ""))
            try:
                wbi_key = P.get_wbi_key(cli)
                params = P.wbi_sign({"room_id": room}, wbi_key)
                body = cli.get(
                    "https://api.live.bilibili.com/xlive/web-room/v1/index/getInfoByRoom",
                    params=params).json()
                if body.get("code") == 0:
                    d = body.get("data", {})
                    live_status = (d.get("room_info", {}) or {}).get("live_status")
                    s["live_status_now"] = live_status
                    # 仅直播中采用：下播后 watched_show 会被重置为个位数无意义值
                    if live_status == 1:
                        ws = d.get("watched_show") or d.get("watched") or {}
                        s["watched_show"] = ws.get("text_large") or ws.get("show") or ""
                    else:
                        s["watched_show"] = ""
            except Exception:
                pass
    except Exception:
        pass
    return s


# PNG 渲染

def _text_w(draw, txt, font) -> int:
    return int(draw.textlength(str(txt), font=font))


def _fit_font(draw, txt, fonts: "FontResolver", start_size: int, max_w: int,
              min_size: int = 11, bold: bool = False):
    """从 start_size 起逐号缩小，直到文字宽度不超过 max_w。

    保证任何内容（长数字 / 长用户名）在任何字号档位、任何列数下
    都不会画出卡片/面板边界；返回 (font, actual_size)。
    """
    size = max(1, int(start_size))
    font = fonts.get(size, bold=bold)
    while size > min_size and _text_w(draw, txt, font) > max_w:
        size -= 1
        font = fonts.get(size, bold=bold)
    return font, size


def _wrap(draw, txt, font, max_w):
    """按像素宽度折行，最多保留两行（标题区）。"""
    lines, cur = [], ""
    for ch in str(txt):
        if ch == "\n":
            lines.append(cur); cur = ""; continue
        if _text_w(draw, cur + ch, font) <= max_w:
            cur += ch
        else:
            lines.append(cur); cur = ch
    if cur:
        lines.append(cur)
    return lines[:2]  # 标题最多两行


def _panel(draw, img, x, y, w, h, pal: Palette, r=16):
    draw.rounded_rectangle([x, y, x + w, y + h], radius=r,
                           fill=pal.panel, outline=pal.border, width=1)


def _fmt_n(v) -> str:
    return f"{int(v):,}"


def _fmt_dur(sec) -> str:
    sec = int(sec or 0)
    h, m = sec // 3600, (sec % 3600) // 60
    if h:
        return f"{h}小时{m}分"
    return f"{m}分钟" if m else f"{sec}秒"


def _download_cover(url: str):
    """尽力拉取封面，任何失败（含空 url）返回 None 走占位图。"""
    if not url:
        return None
    try:
        import httpx
        from PIL import Image
        r = httpx.get(url, timeout=10, follow_redirects=True, headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://live.bilibili.com/",
        })
        if r.status_code == 200:
            return Image.open(io.BytesIO(r.content)).convert("RGB")
    except Exception:
        return None
    return None


def _cover_round(img_src, w, h):
    """封面等比裁剪 + 圆角。"""
    from PIL import Image, ImageDraw
    img_src = img_src.copy()
    sw, sh = img_src.size
    scale = max(w / sw, h / sh)
    nw, nh = max(w, int(sw * scale) + 1), max(h, int(sh * scale) + 1)
    img_src = img_src.resize((nw, nh))
    img_src = img_src.crop(((nw - w) // 2, (nh - h) // 2,
                            (nw + w) // 2, (nh + h) // 2))
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w, h], radius=14, fill=255)
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    out.paste(img_src, (0, 0), mask)
    return out


def _cover_placeholder(w, h, pal: Palette, fonts: FontResolver):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (w, h), pal.panel2)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, w - 1, h - 1], radius=14,
                        outline=pal.border, width=1)
    f = fonts.get(18)
    msg = "暂无封面"
    d.text((w / 2 - _text_w(d, msg, f) / 2, h / 2 - 12), msg,
           font=f, fill=pal.text3)
    return img


# 指标卡定义：key → (标签, 取值, 色板属性名)

def _card_defs(s: dict):
    """汇总结构 → 卡片列表；顺序即展示顺序。"""
    rate = round(s["danmaku"] / s["span_sec"] * 60, 1) if s["span_sec"] else 0
    return [
        ("aud_peak", "峰值房间观众",
         _fmt_n(s["aud_peak"]) if s["has_aud"] else "—", "blue"),
        ("danmaku", "弹幕总数", _fmt_n(s["danmaku"]), "text"),
        ("users", "发言观众", _fmt_n(s["users"]), "text"),
        ("pop_peak", "峰值人气",
         _fmt_n(s["pop_peak"]) if s["has_pop"] else "—", "primary"),
        ("pop_avg", "平均人气",
         _fmt_n(s["pop_avg"]) if s["has_pop"] else "—", "text"),
        ("revenue", "总营收", f"¥{_fmt_n(s['revenue'])}", "gold"),
        ("sc", "SC 条数 / 金额",
         f"{s['sc_count']} / ¥{_fmt_n(s['sc_amount'])}", "gold"),
        ("gift", "金礼物营收",
         f"¥{_fmt_n(s['gift_amount'])}（{s['gift_count']}件）", "text"),
        ("guard", "大航海营收",
         f"¥{_fmt_n(s.get('guard_amount', 0))}"
         f"（{s.get('guard_count', 0)}笔）", "text"),
        ("dm_peak", "弹幕峰值",
         f"{_fmt_n(s['dm_peak']['count'])} 条/分", "blue"),
        ("rate", "互动速率", f"{rate} 条/分", "text"),
        ("watched", "累计看过",
         s.get("watched_show") or s.get("watched_recorded") or "—", "text2"),
    ]


# 五个可排序 / 可隐藏的主区块

def _sec_summary(img, d, s, th, pal, fonts, x, y, w):
    """头图区：封面 + 标题 / 主播 / 时间 / 累计看过，返回下一区块的 y。"""
    # 封面比例约 16:9；横屏宽幅给更大封面，竖屏长图保持紧凑
    if th.orientation == "landscape":
        cover_w, cover_h = 620, 349
    else:
        cover_w, cover_h = 420, 236
    if th.show_cover:
        cover_img = _download_cover(s["cover_url"])
        cover = (_cover_round(cover_img, cover_w, cover_h) if cover_img
                 else _cover_placeholder(cover_w, cover_h, pal, fonts))
        img.paste(cover, (x, y), cover)
        rx = x + cover_w + 26
        text_w = w - cover_w - 26
    else:
        rx, text_w = x, w

    d.text((rx, y + 2), th.brand, font=fonts.get(15), fill=pal.primary)
    title = s["title"] or "（未获取到直播标题）"
    f_title = fonts.get(30, bold=True)
    lines = _wrap(d, title, f_title, text_w)
    line_h = max(1, int(44 * th.font_scale))
    ty = y + 34
    for line in lines:
        d.text((rx, ty), line, font=f_title, fill=pal.text)
        ty += line_h
    d.text((rx, ty + 8),
           f"{s['anchor'] or s['vup']}　房间号 {s['room_id'] or '—'}",
           font=fonts.get(18), fill=pal.text2)
    meta = f"{s['date'] or '日期未知'}　直播时长 {_fmt_dur(s['span_sec'])}"
    if s["live_start"]:
        meta += f"　开播 {s['live_start'][11:16]}"
    d.text((rx, ty + 42), meta, font=fonts.get(16), fill=pal.text3)
    watched = s.get("watched_show") or s.get("watched_recorded") or ""
    if watched:
        d.text((rx, ty + 74), f"累计看过：{watched}",
               font=fonts.get(16), fill=pal.gold)

    if th.show_cover:
        return y + cover_h + 24
    return ty + (74 if watched else 42) + 26 + 24


def _sec_cards(img, d, s, th, pal, fonts, x, y, w):
    """指标卡区：按主题列数铺卡，文字逐号缩放入格。"""
    active = set(th.active_cards())
    cards = [c for c in _card_defs(s) if c[0] in active]
    if not cards:
        return y  # 卡片全部关闭：不占垂直空间
    cols, gap = th.card_cols, 14
    cw = (w - gap * (cols - 1)) // cols
    ch = max(1, int(96 * th.font_scale))
    pad = 16                       # 卡内左右内边距
    avail = max(1, cw - pad * 2)  # 文字可用宽度
    for i, (_, label, value, cname) in enumerate(cards):
        r, c = divmod(i, cols)
        cx = x + c * (cw + gap)
        cy = y + r * (ch + gap)
        _panel(d, img, cx, cy, cw, ch, pal, r=12)
        # 标签：14px 起步，超长自动缩小，保证单行不出格
        f_label, _ = _fit_font(d, label, fonts, 14, avail, min_size=10)
        d.text((cx + pad, cy + 13), label, font=f_label, fill=pal.text3)
        # 数值：30px 粗体起步（长串从 26px 起），逐号缩放到入格；底对齐
        vtxt = str(value)
        start = 26 if len(vtxt) > 8 else 30
        f_value, vsize = _fit_font(d, vtxt, fonts, start, avail,
                                   min_size=12, bold=True)
        try:
            ascent, descent = f_value.getmetrics()
            vh = ascent + descent
        except AttributeError:
            vh = vsize
        vy = cy + ch - 12 - vh
        d.text((cx + pad, vy), vtxt, font=f_value, fill=getattr(pal, cname))
    rows = (len(cards) + cols - 1) // cols
    return y + rows * ch + (rows - 1) * gap + 24


def _rev_breakdown_items(s):
    """营收明细四列：SC / 金礼物 / 大航海的数量与金额，最后一列为总营收。

    返回 [(标签, 取值, 是否高亮)]，静态战报营收区块与测试共用；旧 summary 缺字段按 0。
    """
    return [
        ("SC", f"{s.get('sc_count', 0)} 条 · ¥{_fmt_n(s.get('sc_amount', 0))}", False),
        ("金礼物", f"{s.get('gift_count', 0)} 件 · ¥{_fmt_n(s.get('gift_amount', 0))}", False),
        ("大航海", f"{s.get('guard_count', 0)} 笔 · ¥{_fmt_n(s.get('guard_amount', 0))}", False),
        ("总营收", f"¥{_fmt_n(s.get('revenue', 0))}", True),
    ]


def _sec_revenue(img, d, s, th, pal, fonts, x, y, w):
    """营收曲线区：顶部四列明细（SC / 金礼物 / 大航海 / 总营收），下方按分钟折线。"""
    rev_h = 458 if th.orientation == "landscape" else 366
    _panel(d, img, x, y, w, rev_h, pal)
    f_h2 = fonts.get(20, bold=True)
    title = "营收曲线"
    d.text((x + 20, y + 16), title, font=f_h2, fill=pal.text)
    # 说明文字跟在标题右侧，可用宽度按面板剩余空间算。自定义字体或大字号下
    # 先逐号缩小，缩到最小还放不下就截断加省略号，不能压到面板右边框。
    sub = "每分钟 · SC + 金礼物 + 大航海（金瓜子÷1000）"
    sub_x = x + 20 + _text_w(d, title, f_h2) + 12
    sub_max = max(24, x + w - 20 - sub_x)
    f_sub, _ = _fit_font(d, sub, fonts, 13, sub_max, min_size=9)
    if _text_w(d, sub, f_sub) > sub_max:
        while len(sub) > 1 and _text_w(d, sub + "…", f_sub) > sub_max:
            sub = sub[:-1]
        sub += "…"
    d.text((sub_x, y + 22), sub, font=f_sub, fill=pal.text3)

    # 明细条：四等分列，总营收金色突出，列间用细竖线分隔；文字超宽逐号缩小
    band_y = y + 58
    band_h = 56
    col_w = max(1.0, (w - 40) / 4)
    f_lb = fonts.get(12)
    for i, (label, value, accent) in enumerate(_rev_breakdown_items(s)):
        cx = x + 20 + i * col_w
        if i:
            d.line([(cx, band_y + 8), (cx, band_y + band_h - 8)],
                   fill=pal.border, width=1)
        pad = 12
        d.text((cx + pad, band_y + 2), label, font=f_lb, fill=pal.text3)
        f_val, _ = _fit_font(d, value, fonts, 16, col_w - pad * 2,
                             min_size=9, bold=accent)
        d.text((cx + pad, band_y + 25), value, font=f_val,
               fill=pal.gold if accent else pal.text)

    if s["has_rev"]:
        _draw_rev_curve(d, s, x + 24, y + 128, w - 48, rev_h - 160, pal, fonts,
                        _curve_domain(s))
    else:
        _draw_empty(d, x + 24, y + 132, w - 48, rev_h - 168,
                    "本场无 SC / 金礼物 / 大航海营收，暂无曲线数据", pal, fonts)
    return y + rev_h + 16


def _sec_aud(img, d, s, th, pal, fonts, x, y, w):
    """房间观众曲线区；无采样数据时画空态提示。"""
    aud_h = 360 if th.orientation == "landscape" else 280
    _panel(d, img, x, y, w, aud_h, pal)
    f_h2 = fonts.get(20, bold=True)
    title = "房间观众曲线"
    d.text((x + 20, y + 16), title, font=f_h2, fill=pal.text)
    sub = "25 秒粒度 · B站高能榜在线人数（有互动的观众，非全量在线）"
    sub_x = x + 20 + _text_w(d, title, f_h2) + 12
    sub_max = max(24, x + w - 20 - sub_x)
    f_sub, _ = _fit_font(d, sub, fonts, 13, sub_max, min_size=9)
    if _text_w(d, sub, f_sub) > sub_max:
        while len(sub) > 1 and _text_w(d, sub + "…", f_sub) > sub_max:
            sub = sub[:-1]
        sub += "…"
    d.text((sub_x, y + 22), sub, font=f_sub, fill=pal.text3)
    if s["has_aud"]:
        _draw_aud_curve(d, s, x + 24, y + 64, w - 48, aud_h - 96, pal, fonts,
                        _curve_domain(s))
    else:
        _draw_empty(d, x + 24, y + 80, w - 48, aud_h - 120,
                    "该场次无房间观众采样数据（新版录制自动采集）",
                    pal, fonts)
    return y + aud_h + 16


def _sec_dm(img, d, s, th, pal, fonts, x, y, w):
    """弹幕时间分布柱状区。"""
    dm_h = 280 if th.orientation == "landscape" else 210
    _panel(d, img, x, y, w, dm_h, pal)
    d.text((x + 20, y + 16), "弹幕时间分布",
           font=fonts.get(20, bold=True), fill=pal.text)
    if s["dm_bars"]:
        _draw_bars(d, s["dm_bars"], x + 24, y + 58,
                   w - 48, dm_h - 84, pal, fonts,
                   t0=s["start_ts"], bucket=s["dm_bucket"])
    else:
        _draw_empty(d, x + 24, y + 66, w - 48, dm_h - 96,
                    "暂无弹幕时间数据", pal, fonts)
    return y + dm_h + 16


_RANK_DEFS = {
    "top_texts": ("高频弹幕 Top10", lambda s: _render_top_texts(s["top_texts"])),
    "top_sc": ("SC 贡献榜 Top5", lambda s: _render_top_sc(s["top_sc"])),
    "top_medals": ("粉丝牌等级分布", lambda s: _render_medal_levels(s)),
}


def _sec_ranklists(img, d, s, th, pal, fonts, x, y, w):
    """三个榜单区（高频弹幕 / SC 贡献 / 粉丝牌），按可用列数并排。"""
    keys = th.active_ranks()
    if not keys:
        return y  # 三个榜单全部关闭：不占垂直空间
    gap = 14
    n = len(keys)
    col_w = (w - gap * (n - 1)) // n
    list_h = 380 if th.orientation == "landscape" else 330
    f_h2 = fonts.get(20, bold=True)
    for i, k in enumerate(keys):
        title_s, rows = _RANK_DEFS[k][0], _RANK_DEFS[k][1](s)
        cx = x + i * (col_w + gap)
        _panel(d, img, cx, y, col_w, list_h, pal)
        d.text((cx + 18, y + 16), title_s, font=f_h2, fill=pal.text)
        ry = y + 58
        for cname, row_text in rows:
            # 每行单独 fit：长用户名 / 长弹幕在任何列宽与字号档位下都不出格
            f_body, _ = _fit_font(d, row_text, fonts, 16, col_w - 36,
                                  min_size=11)
            d.text((cx + 18, ry), row_text, font=f_body,
                   fill=getattr(pal, cname))
            ry += 26
            if ry > y + list_h - 30:
                break
    return y + list_h + 14


_SECTION_RENDERERS = {
    "summary": _sec_summary,
    "cards": _sec_cards,
    "aud": _sec_aud,
    "revenue": _sec_revenue,
    "dm": _sec_dm,
    "ranklists": _sec_ranklists,
}


def render_png(s: dict, out_path: Path | None = None,
               theme: ReportTheme | None = None) -> bytes:
    """渲染一页 PNG 战报；给定 out_path 则落盘，否则直接把字节返回。

    画布先按固定高度开，末尾按实际内容裁剪，因此宽度 / 字号 / 区块数变化都不会留白边。
    """
    from PIL import Image, ImageDraw

    th = theme or ReportTheme()
    pal = Palette(th)
    fonts = FontResolver(th)
    width = th.width

    H = 4096  # 画布预留，末尾按实际内容裁剪（宽度/字号/区块数均可变）
    img = Image.new("RGB", (width, H), pal.bg)
    d = ImageDraw.Draw(img)
    x = MARGIN
    content_w = width - MARGIN * 2
    y = MARGIN

    # 按主题中的区块顺序流式渲染；show_*=False 的区块跳过但顺序保留
    for sid in th.sections:
        if getattr(th, f"show_{sid}", True):
            y = _SECTION_RENDERERS[sid](
                img, d, s, th, pal, fonts, x, y, content_w)

    if th.show_footer:
        ts = time.strftime("%Y-%m-%d %H:%M", time.localtime())
        note = th.footer_note.strip()
        foot = (f"{note}　|　生成于 {ts}" if note else
                "直播数据舱 · 单场战报　|　营收口径：SC + 金礼物 + 大航海"
                "（金瓜子÷1000），免费礼物不计　|　"
                f"生成于 {ts}")
        d.text((MARGIN, y + 8), foot, font=fonts.get(13), fill=pal.text3)
        bottom = y + 44
    else:
        bottom = y + 24
    img = img.crop((0, 0, width, bottom))

    if out_path is None:
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG", optimize=True)
    return out_path.read_bytes()


def _render_top_texts(items):
    rows = []
    for text, cnt in items:
        shown = text if len(text) <= 16 else text[:15] + "…"
        rows.append(("text2", f"×{cnt:<4} {shown}"))
    return rows or [("text3", "暂无数据")]


def _render_top_sc(items):
    rows = []
    for u in items:
        name = u.get("uname") or "匿名"
        rows.append(("gold", f"¥{u['amount']:<8.1f} {name} ×{u['count']}"))
    return rows or [("text3", "本场无 SC")]


def _render_medal_levels(s):
    """粉丝牌等级分布：逐档人数 / 条数，末行戴牌率；无档位数据时给空态。"""
    rows = [("text2", f"{it['label']}　{it['users']} 人 / {it['messages']} 条")
            for it in s.get("medal_levels", [])]
    if not rows:
        return [("text3", "暂无粉丝牌等级数据")]
    rows.append(("text3", f"戴牌率 {s.get('medal_rate', 0):.1f}%"
                          f"（{s.get('medal_badged', 0)} / {s['danmaku']} 条）"))
    return rows


def _draw_empty(d, x, y, w, h, msg, pal: Palette, fonts: FontResolver):
    d.rounded_rectangle([x, y, x + w, y + h], radius=10, fill=pal.panel2)
    f = fonts.get(15)
    d.text((x + w / 2 - d.textlength(msg, font=f) / 2, y + h / 2 - 10),
           msg, font=f, fill=pal.text3)


def _fmt_axis(v):
    v = int(round(v))
    return f"{v / 10000:.1f}万" if v >= 10000 else str(v)


def _fmt_yuan(v):
    """营收刻度：小额保留一位小数，避免不足 1 元被取整成 0。"""
    if v >= 10000:
        return f"¥{v / 10000:.1f}万"
    if v >= 10:
        return f"¥{v:.0f}"
    return f"¥{v:.1f}"


def _nice_bounds(vlo, vhi, ticks: int = 4):
    """把数据区间扩成整齐的坐标量程，返回 (lo, hi, step)。"""
    if vhi <= vlo:
        vhi = vlo + max(1.0, abs(vlo) * 0.05)
    raw = (vhi - vlo) / max(1, ticks - 1)
    mag = 10 ** math.floor(math.log10(raw))
    norm = raw / mag
    if norm < 1.5:
        unit = 1
    elif norm < 3:
        unit = 2
    elif norm < 4:
        unit = 2.5
    elif norm < 7:
        unit = 5
    else:
        unit = 10
    step = unit * mag
    lo = math.floor(vlo / step + 1e-9) * step
    hi = math.ceil(vhi / step - 1e-9) * step
    return lo, hi, step


def _downsample(points, max_n=480):
    """点太多时按段峰值保持抽样，保住尖峰不被均值抹平。"""
    if len(points) <= max_n:
        return points
    step = len(points) / max_n
    out = []
    for i in range(max_n):
        seg = points[int(i * step):int((i + 1) * step)]
        if seg:
            ts = seg[len(seg) // 2][0]
            out.append([ts, max(v for _, v in seg)])
    return out


def _curve_domain(s: dict):
    """两条曲线共用的时间轴：场次起止与两组采样的并集。

    各画各的 t0/t1 时，采样起点差几秒都会把曲线横向拉伸到不同位置，
    峰值看起来对不上；统一时间域后，两条曲线按真实时刻对齐。
    """
    ts = []
    for k in ("start_ts", "end_ts"):
        v = s.get(k)
        if v:
            ts.append(v)
    for key in ("aud_series", "rev_series"):
        ser = s.get(key) or []
        if ser:
            ts.append(ser[0][0])
            ts.append(ser[-1][0])
    return (min(ts), max(ts)) if ts else None


def _draw_rev_curve(d, s, x, y, w, h, pal: Palette, fonts: FontResolver,
                    domain=None):
    """画营收面积折线，刻度与峰值标签按元展示。"""
    _draw_area_curve(d, s["rev_series"], x, y, w, h, pal, fonts,
                     pal.gold, pal.panel2, domain, _fmt_yuan, _fmt_yuan)


def _draw_aud_curve(d, s, x, y, w, h, pal: Palette, fonts: FontResolver,
                    domain=None):
    """画房间观众面积折线，线条用主题蓝，填充走次级面板色。"""
    _draw_area_curve(d, s["aud_series"], x, y, w, h, pal, fonts,
                     pal.blue, pal.panel2, domain)


def _draw_area_curve(d, series, x, y, w, h, pal: Palette,
                     fonts: FontResolver, line_color, fill_color, domain=None,
                     fmt_axis=_fmt_axis, fmt_peak=_fmt_n):
    """通用面积折线：Y 轴量程自适应，波动窄时截断纵轴并标注。"""
    pts = _downsample(series)
    t0, t1 = domain if domain else (pts[0][0], pts[-1][0])
    span = max(1, t1 - t0)

    # Y 轴量程基于原始采样（下采样只保留段内峰值，会抬高最小值）。
    # 全程窄幅波动时，从 0 起轴会把曲线压成贴顶直线，此时截断纵轴
    # 聚焦波动区间，并标注“非从 0 起”避免误读；宽幅（含开播爬坡/掉到 0）
    # 仍保持从 0 起。
    vals = [v for _, v in series]
    vlo, vhi = min(vals), max(vals)
    if vlo > 0 and (vhi - vlo) / vhi < 0.2:
        pad = max((vhi - vlo) * 0.25, vhi * 0.02)
        ymin, ymax, step = _nice_bounds(max(0, vlo - pad), vhi + pad)
        truncated = ymin > 0
    else:
        ymin, ymax, step = _nice_bounds(0, max(vhi, 1) * 1.03)
        truncated = False

    # 网格 + Y 轴刻度。标签右对齐排在折线左侧，先按最宽刻度量出轴宽，
    # 再把绘图区整体右移，否则「10.8万」这类长刻度会压出面板左边框。
    f = fonts.get(12)
    ticks = int(round((ymax - ymin) / step))
    labels = [fmt_axis(ymin + step * i) for i in range(ticks + 1)]
    axis_w = max(d.textlength(t, font=f) for t in labels) + 10
    x += axis_w
    w = max(1, w - axis_w)
    for i, label in enumerate(labels):
        gy = y + h - (step * i) / (ymax - ymin) * h
        d.line([x, gy, x + w, gy], fill=pal.border, width=1)
        d.text((x - 6 - d.textlength(label, font=f), gy - 8),
               label, font=f, fill=pal.text3)

    if truncated:
        # 纵轴断裂标记（基线左端双折线）+ 右上角文字提示
        zx, zy = x + 12, y + h
        d.line([(zx - 5, zy + 5), (zx + 1, zy + 1),
                (zx - 3, zy - 3), (zx + 3, zy - 7)], fill=pal.text2, width=2)
        note = "纵轴聚焦 · 非从 0 起"
        d.text((x + w - d.textlength(note, font=f), y + 4),
               note, font=f, fill=pal.text3)

    def px(ts):
        return x + (ts - t0) / span * w

    def py(v):
        return y + h - (v - ymin) / (ymax - ymin) * h

    coords = [(px(ts), py(v)) for ts, v in pts]
    # 折线下方填充（按实际采样起止收边，避免共用时间轴时把空白段涂满）
    area = [(coords[0][0], y + h)] + coords + [(coords[-1][0], y + h)]
    d.polygon(area, fill=fill_color)
    # 折线
    d.line(coords, fill=line_color, width=3, joint="curve")
    # 峰值点
    peak_ts, peak_v = max(pts, key=lambda p: p[1])
    pkx, pky = px(peak_ts), py(peak_v)
    d.ellipse([pkx - 6, pky - 6, pkx + 6, pky + 6], fill=pal.red,
              outline=pal.text, width=2)
    pf = fonts.get(14, bold=True)
    peak_label = f"峰值 {fmt_peak(peak_v)}"
    tw = d.textlength(peak_label, font=pf)
    lx = max(x, min(pkx - tw - 14, x + w - tw - 4))
    ly = max(y + 2, pky - 30)
    d.text((lx, ly), peak_label, font=pf, fill=pal.red)
    # X 轴时间
    for i in range(5):
        ts = t0 + span * i / 4
        tx = x + w * i / 4
        d.text((tx - 22, y + h + 10),
               time.strftime("%H:%M", time.localtime(ts)),
               font=f, fill=pal.text3)


def _draw_bars(d, bars, x, y, w, h, pal: Palette, fonts: FontResolver,
               t0=None, bucket=60):
    """弹幕分钟柱状图；峰值柱高亮并标注折算后的条/分。"""
    vmax = max(max(bars), 1)
    n = len(bars)
    slot = w / n
    bw = max(2, slot * 0.62)
    f = fonts.get(12)
    for i, v in enumerate(bars):
        bh = max(0, v / vmax) * h
        bx = x + i * slot + (slot - bw) / 2
        by = y + h - bh
        d.rectangle([bx, by, bx + bw, y + h], fill=pal.blue)
    # 峰值只标第一根达到最大值的柱
    pk = max(range(n), key=lambda i: bars[i])
    bx = x + pk * slot + (slot - bw) / 2
    bh = max(1, bars[pk] / vmax) * h
    d.rectangle([bx, y + h - bh, bx + bw, y + h], fill=pal.red)
    per_min = bars[pk] * 60 / max(60, bucket)
    peak_txt = f"峰值约 {per_min:.0f} 条/分"
    fpk = fonts.get(13, bold=True)
    tw = d.textlength(peak_txt, font=fpk)
    # 标注放到绘图区上方并右对齐：柱顶最高可顶到 y，放在 y-4 会压住柱体
    d.text((x + w - tw, y - 24), peak_txt, font=fpk, fill=pal.red)
    # X 轴时间
    if t0:
        for i in range(5):
            ts = t0 + bucket * n * i / 4
            tx = x + w * i / 4
            d.text((tx - 22, y + h + 10),
                   time.strftime("%H:%M", time.localtime(ts)),
                   font=f, fill=pal.text3)


def demo_summary() -> dict:
    """主题预览用的内置样例数据（不读文件、不联网，封面走占位图）。"""
    t0 = int(time.time()) - 38 * 60
    n = 92
    pop_series = [
        [t0 + i * 25,
         max(0, int(101000 + 2800 * math.sin(i / 9.0)
                    + 700 * math.sin(i / 2.3) + (i % 5 - 2) * 180))]
        for i in range(n)
    ]
    dm_bars = [
        max(0, int(130 + 95 * math.sin(i / 5.0) + 45 * math.sin(i / 1.7)))
        for i in range(39)
    ]
    dm_bars[22] = 386  # 制造一个弹幕峰值
    aud_series = [
        [ts, max(0, int(v * 0.055 + 150 * math.sin(i / 3.1)))]
        for i, (ts, v) in enumerate(pop_series)
    ]
    # 营收曲线跟随人气起伏，并按卡片总额 968.5 元归一化（SC 628 + 礼物 142.5 + 大航海 198）
    rev_profile = [
        max(0.0, 1 + 0.45 * math.sin(i / 7.0) + (1.6 if i % 17 == 9 else 0))
        for i in range(n)
    ]
    rev_scale = 968.5 / max(1e-6, sum(rev_profile))
    rev_series = [[ts, round(p * rev_scale, 2)]
                  for (ts, _), p in zip(pop_series, rev_profile)]
    return {
        "vup": "示例主播Official",
        "anchor": "示例主播",
        "title": "【示例】这是一条用于预览战报样式的直播标题·可长可短自动换行",
        "room_id": 214525,
        "cover_url": "",
        "live_start": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t0)),
        "date": time.strftime("%Y-%m-%d", time.localtime(t0)),
        "start_ts": t0,
        "end_ts": t0 + 38 * 60,
        "span_sec": 38 * 60,
        "danmaku": 12847,
        "users": 3162,
        "sc_count": 18,
        "sc_amount": 628.0,
        "gift_count": 96,
        "gift_amount": 142.5,
        "guard_count": 1,
        "guard_amount": 198.0,
        "revenue": 968.5,
        "pop_series": pop_series,
        "pop_peak": max(v for _, v in pop_series),
        "pop_avg": round(sum(v for _, v in pop_series) / n),
        "has_pop": True,
        "aud_series": aud_series,
        "aud_peak": max(v for _, v in aud_series),
        "has_aud": True,
        "rev_series": rev_series,
        "rev_peak": max(v for _, v in rev_series),
        "has_rev": True,
        "watched_show": "1.2万人看过",
        "watched_recorded": "",
        "dm_peak": {"ts": t0 + 22 * 60, "count": 386},
        "dm_bars": dm_bars,
        "dm_bucket": 60,
        "top_texts": [
            ("哈哈哈哈", 328), ("主播好强", 256), ("6666", 241),
            ("来啦来啦", 198), ("好听！", 176), ("下次什么时候播", 154),
            ("点歌点歌", 133), ("晚安", 121), ("笑死", 109), ("关注了", 96),
        ],
        "top_sc": [
            {"uname": "投喂的猫", "count": 3, "amount": 198.0},
            {"uname": "匿名大佬", "count": 1, "amount": 128.0},
            {"uname": "小**光", "count": 2, "amount": 96.0},
            {"uname": "路人甲", "count": 4, "amount": 60.0},
            {"uname": "鱼**饼", "count": 1, "amount": 30.0},
        ],
        "medal_levels": [
            {"label": "Lv.1-9", "users": 620, "messages": 2140},
            {"label": "Lv.10-19", "users": 388, "messages": 1860},
            {"label": "Lv.20-29", "users": 152, "messages": 940},
            {"label": "Lv.30-39", "users": 46, "messages": 310},
            {"label": "Lv.40+", "users": 12, "messages": 88},
        ],
        "medal_badged": 5338,
        "medal_rate": 41.6,
    }


def render_demo_png(theme: ReportTheme) -> bytes:
    """用内置样例数据渲染一张预览图。"""
    return render_png(demo_summary(), theme=theme)
