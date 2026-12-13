#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
B站投稿模块（战报流水线后置步骤）
=================================
由 zhanbao_pipeline.py 在出片成功后调用，也可独立运行。

设计要点：
1. 用 Python 3.10 + biliup 的 BiliWeb 类投稿，而不是 biliup CLI ——
   因为 CLI 的 --desc 只传纯文本，无法生成简介里的可点击 @ 链接；
   BiliWeb 的 credits 参数会构造 desc_v2，把 @主播名 绑定到对方 UID。
2. 标题里的「主题」从 LiveDataDeck 的 records jsonl 首行 title 字段读取，
   而不是战报 PNG（PNG 无 OCR 依赖）。
3. 标签 = 固定标签 + LLM 从主题提取的关键词（LLM 走 OpenAI 兼容接口，可关闭）。
4. 所有口径放在 publish_config.json，改配置不用改代码。

用法：
  python bili_publisher.py --mp4 <成片绝对路径> [--dry-run]
  python bili_publisher.py --audit        # 只体检配置，不投稿
"""

from __future__ import annotations

import argparse
import json
import hashlib
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

#路径
_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import paths   # noqa: E402  统一路径解析（跟随服务配置）
import qr_login  # noqa: E402  复用 Cookie JSON 兼容解析

_P = paths.media_dirs()
ROOT = _P["root"]
STATE_DIR = _P["state"]
LOG_DIR = _P["logs"]
CONFIG_FILE = paths.publish_config_file()
PUBLISHED_FILE = STATE_DIR / "published.json"      # 已投稿台账 mp4 -> bvid
COOKIE_FILE = paths.cookie_file()
RECORDS_DIR = paths.records_dir()

COVER_RE = re.compile(r"cover")

# 输出 UTF-8，服务程序读取不乱码
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

_LOG_FH = None


def log(msg: str) -> None:
    global _LOG_FH
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        if _LOG_FH is None or _LOG_FH.closed:
            _LOG_FH = open(LOG_DIR / f"publish_{datetime.now():%Y-%m-%d}.log",
                           "a", encoding="utf-8")
        _LOG_FH.write(line + "\n")
        _LOG_FH.flush()
    except Exception:
        pass


def close_log() -> None:
    global _LOG_FH
    if _LOG_FH is not None and not _LOG_FH.closed:
        _LOG_FH.close()
    _LOG_FH = None


#配置
DEFAULT_CONFIG = {
    "enabled": True,
    "tid": 5,                       # 娱乐（B站旧版分区 ID）
    "upload_lines": "bda2",         # 显式上传线路；AUTO 曾选中 bldsa 并重试失败
    "min_live_minutes": 5,          # 低于该时长的场次视为无效，不生成稿件；0 表示关闭
    "publish_gap_minutes": 10,      # 任意两条投稿之间的最小间隔（静态/动态错峰）
    "max_inline_wait_minutes": 12,  # 等待超过该值则入队，由 --drain 稍后排空
    "rate_limit_cooldown_minutes": 60,
    "copyright": 1,                 # 自制
    "no_reprint": 0,
    "title_template": "{person}直播数据 | {theme}-{date}",
    "title_template_dynamic": "{person}直播数据·动态 | {theme}-{date}",
    "canonical_names": {
        "心宜不是心仪": "心宜", "思诺snow": "思诺", "乃琳Queen": "乃琳",
        "贝拉Bella": "贝拉", "贝拉kira": "贝拉",
        "嘉然今天吃什么": "嘉然", "嘉然Diana": "嘉然"
    },
    "anchor_uid": {
        "心宜不是心仪": 3537115310721181,
        "思诺snow": 3537115310721781,
        "乃琳Queen": 672342685,
        "贝拉Bella": 202268098,
        "贝拉kira": 672353429,
        "嘉然今天吃什么": 672328094
    },
    "fixed_tags": ["{person}", "ASOUL", "虚拟偶像", "直播", "数据"],
    "desc_template": "虚拟偶像@credit\n数据统计工具：直播数据仓（Live Data Deck）https://github.com/white8tterfly/live-data-deck",
    "llm": {
        "enabled": False,
        "base_url": "",
        "api_key": "",
        "model": "",
        "max_tags": 3,
        "timeout": 20
    }
}


def load_config() -> dict:
    if not CONFIG_FILE.is_file():
        return DEFAULT_CONFIG
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"[WARN] 配置解析失败，使用默认值: {e}")
        return DEFAULT_CONFIG
    # 浅合并，保证新字段有默认值
    out = dict(DEFAULT_CONFIG)
    out.update(cfg)
    out["llm"] = dict(DEFAULT_CONFIG["llm"], **cfg.get("llm", {}))
    return out


#主题提取
def _session_time(f: Path, d0: dict) -> datetime | None:
    """场次开始时间：优先 header 里的 live_start，其次解析文件名，最后退回 mtime。"""
    ls = str(d0.get("live_start") or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(ls, fmt)
        except ValueError:
            continue
    m = re.search(r"live_(\d{8})(?:_(\d{4,6}))?", f.stem)
    if m:
        hhmm = (m.group(2) or "0000")[:6].ljust(6, "0")
        try:
            return datetime.strptime(m.group(1) + hhmm, "%Y%m%d%H%M%S")
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(f.stat().st_mtime)
    except OSError:
        return None


def _ended_at(mp4: Path) -> datetime:
    """成片/战报对应的场次结束时间：取文件名里的日期+时分秒，缺失则用 mtime。

    动态战报的文件名含两个时间戳（开播 live_YYYYMMDD_HHMM 与生成 YYYYMMDD_HHMMSS），
    必须取最后一个，否则会把开播时间当成结束时间。
    """
    best = None
    for m in re.finditer(r"(\d{4})-(\d{2})-(\d{2})[_\- ]+(\d{4,6})(?!\d)", mp4.name):
        best = m
    if best is None:
        for m in re.finditer(r"(?<!\d)(\d{4})(\d{2})(\d{2})[_\- ]+(\d{4,6})(?!\d)", mp4.name):
            best = m
    if best is not None:
        hhmmss = (best.group(4) + "00")[:6]
        try:
            return datetime.strptime(
                f"{best.group(1)}{best.group(2)}{best.group(3)}{hhmmss}", "%Y%m%d%H%M%S")
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(mp4.stat().st_mtime)
    except OSError:
        return datetime.now()


def _last_ts(f: Path) -> datetime | None:
    """记录文件末条弹幕的 ts，用作直播结束时间。只读文件尾部，避免读整个大文件。"""
    try:
        with f.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 32768))
            buf = fh.read().decode("utf-8", errors="replace")
        for line in reversed(buf.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            ts = d.get("ts")
            if isinstance(ts, (int, float)) and ts > 1_000_000_000:
                return datetime.fromtimestamp(ts)
        return None
    except Exception:
        return None


def session_of(media: Path, person: str) -> tuple[datetime, datetime, str] | None:
    """匹配 media（成片或战报 PNG）对应的直播场次。

    按「场次开始时间」匹配，而不是按字符串日期：
    直播常跨零点（如 23:06 开播、次日 00:13 出片），记录文件名仍是开播当天，
    仅靠成片日期会漏匹配，导致标题缺主题。

    返回 (开播时间, 结束时间, 标题)；结束时间优先取记录文件末条弹幕时间，
    取不到则退回 media 自身时间。无法匹配时返回 None。
    """
    if not RECORDS_DIR.is_dir():
        return None
    ended = _ended_at(media)
    # 候选目录：主播显示名 + 其一层子目录；主播目录不存在时兜底扫描全部目录
    found = RECORDS_DIR / person
    dirs: list[Path] = []
    if found.is_dir():
        dirs.append(found)
        dirs += [p for p in found.iterdir() if p.is_dir()]
    else:
        dirs = [p for p in RECORDS_DIR.iterdir() if p.is_dir()]
        dirs += [sub for d in dirs for sub in d.iterdir() if sub.is_dir()]
    seen = set()
    hits: list[tuple[datetime, datetime, str, datetime | None]] = []
    for d in dirs:
        key = str(d.resolve()).lower()
        if key in seen or not d.is_dir():
            continue
        seen.add(key)
        for f in d.glob("live_*.jsonl"):
            try:
                with f.open("r", encoding="utf-8", errors="replace") as fh:
                    d0 = json.loads(fh.readline())
                title = str(d0.get("title") or "").strip()
                st = _session_time(f, d0)
                if not title or st is None:
                    continue
                hits.append((st, datetime.fromtimestamp(f.stat().st_mtime),
                             title, _last_ts(f)))
            except Exception:
                continue
    if not hits:
        log(f"[WARN] {person} 在 records 中没有任何含标题的场次记录")
        return None
    # 首选：开播早于出片、且记录文件在出片前已写完（mtime 不晚于出片后 5 分钟）。
    # 后一条可排除「刚开播、尚未结束」的新场次，避免连续两场时串标题。
    tol = timedelta(minutes=5)
    ready = [h for h in hits if h[0] <= ended and h[1] <= ended + tol]
    if ready:
        st, _, title, last = max(ready, key=lambda h: h[0])
        log(f"[THEME] {media.name} -> 场次 {st:%Y-%m-%d %H:%M} | {title}")
        return st, (last or ended), title
    # 兜底一：时钟偏差导致开播时间略晚于出片时间，仍按开播时间取最近一场
    near = [h for h in hits if h[0] <= ended + timedelta(minutes=10)]
    if near:
        st, _, title, last = max(near, key=lambda h: h[0])
        log(f"[WARN] 按开播时间就近匹配 {st:%Y-%m-%d %H:%M} | {title}")
        return st, (last or ended), title
    # 兜底二：所有记录都晚于出片时间（记录缺失/时间异常），取最早一场
    st, _, title, last = min(hits, key=lambda h: h[0])
    log(f"[WARN] 无早于成片时间的场次，退取最早一场 {st:%Y-%m-%d %H:%M} | {title}")
    return st, (last or ended), title


def theme_of(media: Path, person: str) -> str:
    info = session_of(media, person)
    return info[2] if info else ""


def live_minutes(media: Path, person: str) -> tuple[float, datetime, str] | None:
    """返回 (直播时长分钟数, 开播时间, 标题)。"""
    info = session_of(media, person)
    if not info:
        return None
    start, end, title = info
    return (end - start).total_seconds() / 60.0, start, title


def short_session(media: Path, person: str, cfg: dict,
                  info: tuple[datetime, datetime, str] | None = None) -> str:
    """时长低于 min_live_minutes 时返回原因文本，否则返回空串。

    用于过滤「开播即下播」的无效场次，避免生成无意义的战报稿件。
    min_live_minutes <= 0 表示关闭该过滤。
    """
    try:
        min_min = float(cfg.get("min_live_minutes", 5) or 0)
    except (TypeError, ValueError):
        min_min = 5.0
    if min_min <= 0:
        return ""
    if info is None:
        info = session_of(media, person)
    if not info:
        return ""
    start, end, title = info
    dur = (end - start).total_seconds() / 60.0
    # 记录文件末尾弹幕时间可能因未 flush 偏早，此时用 media 自身时间兜底。
    # 但动态战报在直播结束很久后才生成，media 时间不等于下播时间，
    # 与记录末条相差超过 30 分钟时不再采用，避免把短场算成长场。
    try:
        end_media = _ended_at(media)
        if (end_media - end).total_seconds() <= 30 * 60:
            dur = max(dur, (end_media - start).total_seconds() / 60.0)
    except Exception:
        pass
    if dur < min_min:
        return (f"场次过短 {dur:.1f} 分钟 < 阈值 {min_min:g} 分钟"
                f"（{start:%Y-%m-%d %H:%M} 开播 | {title}）")
    return ""


#LLM 标签
# 明确不希望出现的标签（含固定标签与易引战/低俗词），宁缺毋滥
BLOCK_TAGS = {
    "asoul", "虚拟偶像", "直播", "数据", "直播战报", "粉丝创作", "主播名",
    "熟女", "性感", "诱惑", "擦边", "引战", "政治", "低俗", "色情", "人身攻击",
}
RISKY_SUBSTR = ("政治", "引战", "辱骂", "色情", "低俗", "人身攻击", "敏感")


def _norm_tag(s: str) -> str:
    return re.sub(r"\s+", "", s).lower()


def llm_tags(theme: str, cfg: dict, exclude: set[str] | None = None) -> list[str]:
    lc = cfg.get("llm", {})
    if not lc.get("enabled") or not lc.get("api_key") or not lc.get("base_url"):
        return []
    if not theme:
        return []
    try:
        max_tags = max(1, min(int(lc.get("max_tags", 3) or 3), 3))
    except (TypeError, ValueError):
        max_tags = 3
    excluded = {_norm_tag(x) for x in (exclude or set()) if x}
    base = lc["base_url"].rstrip("/")
    url = base + ("/chat/completions" if not base.endswith("/chat/completions") else "")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {lc['api_key']}",
    }

    def ask(prompt: str) -> str:
        body = json.dumps({
            "model": lc.get("model", ""),
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
            "max_tokens": 200,
        }).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=lc.get("timeout", 20)) as r:
            d = json.loads(r.read().decode("utf-8"))
        return str(d["choices"][0]["message"]["content"] or "").strip()

    prompt = (
        f"从下面的B站直播标题中提取最多 {max_tags} 个视频标签，用中文逗号分隔，只输出标签本身，不要解释。\n"
        "要求：只保留与直播内容直接相关的中性客观关键词；避开敏感、引战、低俗、人身攻击、政治、夸张煽动的词；"
        "不要重复已有的固定标签（ASOUL、虚拟偶像、直播、数据和主播名）；优先输出具体、安全、能概括内容的词。\n"
        f"标题：{theme}"
    )
    try:
        text = ask(prompt)
        if not text:
            # 个别标题含敏感词时模型会直接拒答为空；用极简提示兜底并重试，本地再过滤
            for _ in range(2):
                text = ask(f"请从标题中提取最多{max_tags}个中性标签，用逗号分隔，只输出标签：标题：{theme}")
                if text:
                    break
        raw = [t.strip() for t in re.split(r"[,，、\n]", text) if t.strip()]
        tags: list[str] = []
        for t in raw:
            n = _norm_tag(t)
            if not n or n in BLOCK_TAGS or n in excluded:
                continue
            if any(bad in n for bad in RISKY_SUBSTR):
                continue
            if any(b and b in n for b in excluded):
                continue
            tags.append(t[:12])
            if len(tags) >= max_tags:
                break
        return tags
    except Exception as e:
        log(f"[WARN] LLM 提取标签失败，改用固定标签: {type(e).__name__} {e}")
        return []


#投稿
def file_sha1(p: Path) -> str:
    """整文件 SHA-1，用于跨路径识别同一条成片（防搬目录后重复投稿）。"""
    h = hashlib.sha1()
    try:
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _backfill_sha(ledger: dict) -> bool:
    """给历史台账补算 sha：搬目录后靠内容而非路径去重，需要老条目也有指纹。"""
    changed = False
    for key, val in ledger.items():
        if not isinstance(val, dict) or val.get("sha"):
            continue
        p = Path(key)
        if not p.is_file():
            continue          # 旧路径已不存在，忽略即可
        sha = file_sha1(p)
        if sha:
            val["sha"] = sha
            changed = True
    return changed


def already_published(mp4: Path, *, backfill: bool = True) -> tuple[bool, str]:
    """返回 (是否已投稿, 原因)。

    双重判据：同路径已投，或同内容已投。后者用于「整个文件夹搬走、
    相对路径变了但视频没变」的场景，避免重复发布到 B 站。
    dry-run 时把 backfill 设为 False，避免补算指纹也会改写生产台账。
    """
    try:
        d = json.loads(PUBLISHED_FILE.read_text(encoding="utf-8"))
    except Exception:
        return False, ""
    if not isinstance(d, dict):
        return False, ""

    if str(mp4.resolve()) in d:
        return True, "该文件已投稿"

    sha = file_sha1(mp4)
    if not sha:
        return False, ""

    if backfill and _backfill_sha(d):
        try:
            PUBLISHED_FILE.write_text(
                json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    for key, val in d.items():
        if isinstance(val, dict) and val.get("sha") == sha:
            return True, f"相同内容已投稿过（{Path(key).name}）"
    return False, ""


def mark_published(mp4: Path, bvid: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        d = json.loads(PUBLISHED_FILE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    d[str(mp4.resolve())] = {
        "bvid": bvid,
        "at": datetime.now().isoformat(timespec="seconds"),
        "sha": file_sha1(mp4),
    }
    PUBLISHED_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


#投稿频率限制
# B 站对短时间批量投稿会返回业务码 21566「投稿过于频繁」，此时视频已上传成功，
# 仅“提交稿件”被风控拒绝。继续硬重试只会延长限制窗口，因此记冷却期并快速跳过。
RATE_LIMIT_FILE = STATE_DIR / "rate_limit.json"
# 21564 = 明确的「投稿过于频繁，请24小时后重试」（必剪/APP 通道会直说）
# 21566 = 网页通道对同一限制的模糊包装，文案误导为「建议升级APP」
# 21567 = 同类投稿限制
RATE_CODES = (21564, 21566, 21567)
RATE_HINTS = ("投稿过于频繁", "频繁", "24小时后重试")


def load_rate_limit() -> datetime | None:
    try:
        d = json.loads(RATE_LIMIT_FILE.read_text(encoding="utf-8"))
        until = datetime.fromisoformat(str(d.get("until")))
    except Exception:
        return None
    return until if until > datetime.now() else None


def set_rate_limit(minutes: int, code: str, message: str) -> datetime:
    until = datetime.now() + timedelta(minutes=minutes)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "until": until.isoformat(timespec="seconds"),
        "code": code,
        "message": message[:200],
        "set_at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        RATE_LIMIT_FILE.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return until


def clear_rate_limit() -> None:
    try:
        RATE_LIMIT_FILE.unlink()
    except OSError:
        pass


def detect_rate_limit(detail: str) -> tuple[str, str] | None:
    """从投稿子进程输出中识别频率限制，返回 (code, message)。"""
    for c in RATE_CODES:
        if re.search(rf"(?<!\d){c}(?!\d)", detail):
            m = re.search(r"message:\s*\"([^\"]+)\"", detail)
            return str(c), (m.group(1) if m else "投稿过于频繁")
    if any(h in detail for h in RATE_HINTS) and "21566" in detail:
        return "21566", "投稿过于频繁"
    return None


#Cookie 指纹
# biliup 的「更新cookie」只回写 SESSDATA/bili_jct/DedeUserID 等字段，会把
# buvid3/buvid4 丢掉。缺少设备指纹时提交接口会返回 21566「投稿过于频繁，
# 建议升级APP」——与配额无关。因此每次投稿前自检并按需补回。
def ensure_buvid() -> bool:
    try:
        cfg = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
        cookies = qr_login.flatten(cfg)
    except Exception:
        return False
    names = {c.get("name") for c in cookies if isinstance(c, dict)}
    if {"buvid3", "buvid4"} <= names:
        return True
    try:
        req = urllib.request.Request(
            "https://api.bilibili.com/x/frontend/finger/spi",
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com"})
        d = json.loads(urllib.request.urlopen(req, timeout=15).read())
        b3 = (d.get("data") or {}).get("b_3")
        b4 = (d.get("data") or {}).get("b_4")
    except Exception as e:
        log(f"[COOKIE][WARN] 获取 buvid 失败: {type(e).__name__} {e}")
        return False
    if not b3 or not b4:
        return False
    if "buvid3" not in names:
        cookies.append({"name": "buvid3", "value": b3})
    if "buvid4" not in names:
        cookies.append({"name": "buvid4", "value": b4})
    try:
        if isinstance(cfg, dict) and "cookie_info" in cfg:
            cfg["cookie_info"]["cookies"] = cookies
        else:
            cfg = {"cookie_info": {"cookies": cookies}, "token_info": {}}
        COOKIE_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    except OSError as e:
        log(f"[COOKIE][WARN] 写回失败: {e}")
        return False
    log(f"[COOKIE] 已补回缺失的设备指纹 buvid3/buvid4（原有字段被 biliup 刷新时丢弃）")
    return True


#投稿间隔与排队
# 同一场次的静态稿与动态稿通常相差 2 分钟出片，紧挨着投稿容易触发 21566。
# 这里强制「任意两条投稿之间至少间隔 publish_gap_minutes」，第二条要么原地等待，
# 要么进队列（等待超过 max_inline_wait_minutes 时），由 --drain 或下一次流水线排空。
QUEUE_FILE = STATE_DIR / "publish_queue.json"
PUBLISH_LOCK = STATE_DIR / "publish.lock"


def last_publish_at() -> datetime | None:
    try:
        d = json.loads(PUBLISHED_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    times = []
    for v in d.values():
        if isinstance(v, dict) and v.get("at"):
            try:
                times.append(datetime.fromisoformat(str(v["at"])))
            except ValueError:
                pass
    return max(times) if times else None


def publish_due(cfg: dict) -> tuple[datetime | None, int]:
    """返回 (最早可投时间, 间隔分钟数)。无历史投稿时返回 (None, gap)。"""
    try:
        gap = int(cfg.get("publish_gap_minutes", 0) or 0)
    except (TypeError, ValueError):
        gap = 0
    if gap <= 0:
        return None, 0
    last = last_publish_at()
    if last is None:
        return None, gap
    return last + timedelta(minutes=gap), gap


def read_queue() -> list[dict]:
    try:
        d = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
        return [x for x in d if isinstance(x, dict) and x.get("mp4")] if isinstance(d, list) else []
    except Exception:
        return []


def write_queue(items: list[dict]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if not items:
            QUEUE_FILE.unlink(missing_ok=True)
            return
        QUEUE_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    except OSError:
        pass


def enqueue(mp4: Path, variant: str, due: datetime) -> None:
    key = str(mp4.resolve()).lower()
    items = [x for x in read_queue() if str(x.get("mp4", "")).lower() != key]
    items.append({"mp4": str(mp4.resolve()), "variant": variant,
                  "due": due.isoformat(timespec="seconds"),
                  "queued_at": datetime.now().isoformat(timespec="seconds")})
    write_queue(items)


def dequeue(mp4: Path) -> None:
    key = str(mp4.resolve()).lower()
    write_queue([x for x in read_queue() if str(x.get("mp4", "")).lower() != key])


class PublishLock:
    """跨进程串行化投稿，避免静态/动态并发同时提交（也是 21566 的诱因之一）。"""

    def __init__(self, timeout: float = 2400.0, stale: float = 3600.0):
        self.timeout = timeout
        self.stale = stale

    def __enter__(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self.timeout
        while True:
            try:
                fd = os.open(str(PUBLISH_LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - PUBLISH_LOCK.stat().st_mtime > self.stale:
                        PUBLISH_LOCK.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise TimeoutError(f"等待投稿锁超时: {PUBLISH_LOCK}")
                time.sleep(2)

    def __exit__(self, *exc):
        try:
            PUBLISH_LOCK.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def parse_person(mp4: Path) -> str:
    # 成片名：<主播名>_<日期>_<场次>.mp4
    return mp4.stem.split("_")[0]


def parse_date(mp4: Path) -> str:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", mp4.name)
    return m.group(1) if m else datetime.fromtimestamp(mp4.stat().st_mtime).strftime("%Y-%m-%d")


def build_payload(mp4: Path, cfg: dict,
                  info: tuple[datetime, datetime, str] | None = None,
                  variant: str = "static",
                  allow_llm: bool = True) -> dict | None:
    """组装标题、标签、简介、@绑定和封面；dry-run 可关闭 LLM 网络请求。"""
    person = parse_person(mp4)
    canonical = cfg.get("canonical_names", {}).get(person, person)
    if info is None:
        info = session_of(mp4, person)
    theme = info[2] if info else ""
    date = parse_date(mp4)
    tpl = cfg.get("title_template_dynamic", cfg["title_template"]) \
        if variant == "dynamic" else cfg["title_template"]
    if theme:
        title = tpl.format(person=canonical, theme=theme, date=date)[:80]
    else:
        # 无主题时避免出现「…直播数据 | -2026-12-04」这类残缺标题
        for frag in (" | {theme}", "｜{theme}", "{theme}-", "{theme} | ", "{theme}"):
            tpl = tpl.replace(frag, "")
        title = tpl.format(person=canonical, theme="", date=date).strip(" |-｜")[:80]
        log(f"[WARN] 未找到 {person} 对应场次的直播主题，标题退化为: {title}")

    fixed = [t.replace("{person}", canonical).replace("<主播名>", canonical)
             for t in cfg.get("fixed_tags", [])]
    extra_tags = (llm_tags(theme, cfg, exclude={_norm_tag(t) for t in fixed})
                  if allow_llm else [])
    tags = fixed + extra_tags
    uid = cfg.get("anchor_uid", {}).get(person, 0)
    # biliup 的 credits 机制要求简介里用 @credit 占位符，上传时自动替换为
    # 可点击的 @主播名（绑定对方 UID）。无 UID 时退化为纯文本。
    desc = cfg["desc_template"]
    credits = []
    if uid:
        credits = [{"username": person, "uid": uid}]
    else:
        desc = desc.replace("@credit", f"@{person}")
        log(f"[WARN] 未配置 {person} 的 UID，简介 @ 将不可点击")

    cover = mp4.with_name(mp4.stem + "_封面.jpg")
    if not cover.is_file():
        cover = None

    return {"person": person, "canonical": canonical, "theme": theme, "date": date,
            "title": title, "tags": tags, "desc": desc, "credits": credits,
            "cover": str(cover) if cover else "", "mp4": str(mp4.resolve()),
            "tid": cfg["tid"], "copyright": cfg["copyright"],
            "no_reprint": cfg["no_reprint"],
            "lines": cfg.get("upload_lines", "AUTO")}


def submit(p: dict, dry_run: bool = False, cooldown_min: int = 60) -> str:
    """在 Python 3.10 下调用 biliup 的 BiliWeb 投稿。

    返回 "ok" / "fail" / "limited"（受 B 站投稿频率限制，冷却期内不再尝试）。
    """
    if dry_run:
        log(f"[DRY] 标题: {p['title']}")
        log(f"[DRY] 标签: {','.join(p['tags'])}")
        shown = p["desc"]
        for c in p["credits"]:
            shown = shown.replace("@credit", f"@{c['username']}")
        log(f"[DRY] 简介: {shown}")
        log(f"[DRY] @绑定: {p['credits']}")
        log(f"[DRY] 分区: {p['tid']}  封面: {p['cover'] or '无'}")
        return "ok"

    if not dry_run:
        ensure_buvid()

    until = load_rate_limit()
    if until:
        left = int((until - datetime.now()).total_seconds() // 60) + 1
        log(f"[RATE][SKIP] B站投稿冷却中（解除 {until:%Y-%m-%d %H:%M}，剩余约 {left} 分钟），"
            f"本次不提交: {p['mp4']}")
        return "limited"

    # 网页投稿通道：upos 上传 + member.bilibili.com/x/vu/web/add
    # biliup 1.1.29 的 stream_gears 默认走 APP 接口 x/vu/app/add，重启后被风控
    # 返回 21566「投稿过于频繁」（实为接口风控，非账号配额）。改走与浏览器
    # 手动投稿相同的 web 接口即可正常提交。
    code = r'''
import json, sys, shutil, socket
import aiohttp
from biliup.plugins.bili_webup import BiliBili, Data
# aiohttp 3.13 默认 aiodns/AsyncResolver 在本机报 Could not contact DNS servers
_orig = aiohttp.ClientSession
def _s(*a, **kw):
    if "connector" not in kw:
        kw["connector"] = aiohttp.TCPConnector(
            resolver=aiohttp.resolver.ThreadedResolver(), family=socket.AF_INET)
    return _orig(*a, **kw)
aiohttp.ClientSession = _s
cfg = json.loads(sys.argv[1])
shutil.copy2(sys.argv[2], sys.argv[3])
desc = cfg["desc"]
for c in cfg.get("credits") or []:
    desc = desc.replace("@credit", "@" + c["username"] + "  ", 1)
video = Data()
with BiliBili(video) as bili:
    bili.login(None, sys.argv[3])
    part = bili.upload_file(cfg["mp4"], lines=cfg.get("lines") or "bda2", tasks=3)
    if not part:
        raise RuntimeError("upos upload returned no filename")
    video.append(part)
    video.title = cfg["title"][:80]
    video.desc = desc
    video.copyright = cfg["copyright"]
    video.tid = cfg["tid"]
    video.set_tag(cfg["tags"])
    if cfg.get("cover"):
        video.cover = bili.cover_up(cfg["cover"]).replace("http:", "")
    ret = bili.submit("web")
    print("WEB_SUBMIT_RESULT " + json.dumps(ret, ensure_ascii=False), flush=True)
    if ret.get("code") != 0:
        raise RuntimeError("web submit failed: " + json.dumps(ret, ensure_ascii=False))
'''
    tmp_cookie = paths.web_submit_cookie_file()
    r = subprocess.run([sys.executable, "-c", code, json.dumps(p, ensure_ascii=False),
                        str(COOKIE_FILE), str(tmp_cookie)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=3600)
    if r.returncode != 0:
        detail = (r.stderr or "")[-3000:]
        if r.stdout:
            detail += "\n[stdout] " + r.stdout[-2000:]
        hit = detect_rate_limit(detail)
        if hit:
            code, msg = hit
            until = set_rate_limit(cooldown_min, code, msg)
            log(f"[RATE] B站拒绝提交：code={code} {msg}")
            log(f"[RATE] 视频已上传、仅稿件提交被限流；已进入冷却至 {until:%Y-%m-%d %H:%M}"
                f"（{cooldown_min} 分钟），期间不再重试以免延长限制。稿件需稍后补发。")
            return "limited"
        log(f"[FAIL] 投稿失败: {detail}")
        return "fail"
    log("[OK] 投稿完成")
    clear_rate_limit()
    return "ok"


def main(argv: list[str] | None = None) -> None:
    """投稿入口；argv 供隔离测试注入参数，命令行运行时为 None。"""
    ap = argparse.ArgumentParser()
    ap.add_argument("--mp4", help="成片绝对路径")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--variant", choices=("static", "dynamic"), default="static",
                    help="static=静态战报竖屏稿；dynamic=动态战报横屏稿（换用动态标题模板）")
    ap.add_argument("--audit", action="store_true", help="只体检配置")
    ap.add_argument("--clear-limit", action="store_true",
                    help="清除 B 站投稿频率限制的冷却状态（确认限制已解除后使用）")
    ap.add_argument("--drain", action="store_true",
                    help="排空待投稿队列中已到期的稿件（流水线启动时自动调用）")
    ap.add_argument("--mark-published", action="store_true",
                    help="仅登记为已投稿（用于手动投稿后防止脚本重复投）；需配合 --mp4")
    ap.add_argument("--submit-api", choices=("web", "app", "b-cut-android", "default"), default="web",
                    help="兼容保留：投稿现固定走网页接口 web（APP 接口会触发 21566），该参数仅作日志标记")
    ap.add_argument("--bvid", default="", help="配合 --mark-published 记录稿件 BV 号")
    args = ap.parse_args(argv)

    cfg = load_config()
    if args.audit:
        log(f"配置: {CONFIG_FILE}")
        log(f"enabled={cfg['enabled']} tid={cfg['tid']} lines={cfg.get('upload_lines')} "
            f"min_live={cfg.get('min_live_minutes')}min "
            f"gap={cfg.get('publish_gap_minutes')}min "
            f"cooldown={cfg.get('rate_limit_cooldown_minutes')}min")
        log(f"标题模板(静态): {cfg['title_template']}")
        log(f"标题模板(动态): {cfg.get('title_template_dynamic')}")
        log(f"固定标签: {cfg['fixed_tags']}")
        log(f"LLM: enabled={cfg['llm']['enabled']} model={cfg['llm'].get('model')}")
        log(f"UID 映射: {cfg['anchor_uid']}")
        log(f"[PATHS] {paths.describe()}")
        log(f"Cookie: {COOKIE_FILE} exists={COOKIE_FILE.is_file()}")
        close_log()
        sys.exit(0)

    if args.mark_published:
        if not args.mp4:
            log("[FATAL] --mark-published 需要 --mp4 指定成片")
            close_log()
            sys.exit(1)
        mp4 = Path(args.mp4)
        if not mp4.is_file():
            log(f"[FATAL] 成片不存在: {mp4}")
            close_log()
            sys.exit(1)
        if args.dry_run:
            log(f"[DRY] 仅演练登记，不写 published、不出队: {mp4.name}")
            close_log()
            sys.exit(0)
        mark_published(mp4, args.bvid.strip())
        dequeue(mp4)
        log(f"[MARK] 已登记为已投稿: {mp4.name} | bvid={args.bvid.strip() or '未填'} | sha 已记录")
        close_log()
        sys.exit(0)

    if args.clear_limit:
        if args.dry_run:
            log("[DRY] 不清除限流状态")
            close_log()
            sys.exit(0)
        clear_rate_limit()
        log("[RATE] 已清除投稿频率限制的冷却状态")
        close_log()
        sys.exit(0)

    if args.drain:
        if not cfg["enabled"] and not args.dry_run:
            log("[SKIP] 投稿功能已关闭，不排空待投稿队列")
            close_log()
            sys.exit(0)
        now_str = datetime.now().isoformat(timespec="seconds")
        items = [x for x in read_queue() if str(x.get("due", "")) <= now_str]
        if not items:
            log("[QUEUE] 无到期待投稿件")
            close_log()
            sys.exit(0)
        log(f"[QUEUE] 到期 {len(items)} 条，开始排空")
        if args.dry_run:
            for item in items:
                log(f"[DRY] 不启动投稿、不出队: {Path(item['mp4']).name}")
            close_log()
            sys.exit(0)
        bad = 0
        for it in items:
            log(f"[QUEUE] 投稿: {Path(it['mp4']).name} ({it.get('variant', 'static')})")
            r = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()),
                 "--mp4", it["mp4"], "--variant", it.get("variant", "static")],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=4200,
            )
            for line in (r.stdout or "").splitlines():
                log(f"  {line}")
            if r.returncode == 0:
                dequeue(Path(it["mp4"]))
            elif r.returncode in (3, 4):
                bad += 1
                log(f"[QUEUE] 退出码 {r.returncode}，停止排空，剩余稿件稍后再试")
                break
            else:
                bad += 1
                dequeue(Path(it["mp4"]))
        close_log()
        sys.exit(1 if bad else 0)

    if not args.mp4:
        log("[FATAL] 需要 --mp4 参数")
        close_log()
        sys.exit(1)
    mp4 = Path(args.mp4)
    if not mp4.is_file():
        log(f"[FATAL] 成片不存在: {mp4}")
        close_log()
        sys.exit(1)
    if not cfg["enabled"] and not args.dry_run:
        log("[SKIP] 投稿功能已在配置中关闭")
        close_log()
        sys.exit(0)
    done, why_done = already_published(mp4, backfill=not args.dry_run)
    if done:
        log(f"[SKIP] {why_done}: {mp4.name}")
        close_log()
        sys.exit(0)

    person = parse_person(mp4)
    info = session_of(mp4, person)
    why = short_session(mp4, person, cfg, info)
    if why:
        log(f"[SKIP] {why}，不生成稿件: {mp4.name}")
        close_log()
        sys.exit(0)

    p = build_payload(mp4, cfg, info, args.variant, allow_llm=not args.dry_run)
    if p is None:
        close_log()
        sys.exit(1)
    log("[SUBMIT] 网页投稿通道 web（upos 上传 + member.bilibili.com/x/vu/web/add）")

    # ---- 投稿间隔：静态/动态错峰，避免同场次两条稿件紧挨着被风控 ----
    if not args.dry_run:
        due, gap = publish_due(cfg)
        if due and due > datetime.now():
            enqueue(mp4, args.variant, due)
            left = (due - datetime.now()).total_seconds()
            try:
                cap = float(cfg.get("max_inline_wait_minutes", 12) or 12) * 60
            except (TypeError, ValueError):
                cap = 900.0
            if left > cap:
                log(f"[GAP][DEFER] 距上一条投稿不足 {gap} 分钟，最早可投 {due:%Y-%m-%d %H:%M}；"
                    f"超过最长等待 {cap / 60:.0f} 分钟，已入队待排空: {mp4.name}")
                close_log()
                sys.exit(4)
            log(f"[GAP] 距上一条投稿不足 {gap} 分钟，等待 {left / 60:.1f} 分钟至 "
                f"{due:%H:%M:%S} 后提交 …")
            while True:
                remain = (due - datetime.now()).total_seconds()
                if remain <= 0:
                    break
                time.sleep(min(30.0, remain))
            log("[GAP] 等待结束，开始提交")
            # 等待期间可能已被其他进程投稿（例如另一条流水线），重新校验
            if already_published(mp4)[0]:
                dequeue(mp4)
                log("[SKIP] 等待期间该稿件已被提交，放弃本次")
                close_log()
                sys.exit(0)

    log(f"[PUBLISH] {mp4.name} | {p['canonical']} | 主题={p['theme'] or '无'}")
    try:
        cooldown = int(cfg.get("rate_limit_cooldown_minutes", 60) or 60)
    except (TypeError, ValueError):
        cooldown = 60
    try:
        if args.dry_run:
            status = submit(p, dry_run=True, cooldown_min=cooldown)
        else:
            with PublishLock():
                status = submit(p, args.dry_run, cooldown)
    except TimeoutError as e:
        log(f"[FAIL] {e}")
        close_log()
        sys.exit(1)
    if status == "ok" and not args.dry_run:
        mark_published(mp4, "")       # bvid 待从返回解析，先占位
        dequeue(mp4)
    elif status != "limited" and not args.dry_run:
        dequeue(mp4)                  # 真失败交由 republish_pending 按日期补，避免队列反复重试
    close_log()
    # 退出码：0 成功/跳过，1 失败，3 频率限制，4 因间隔不足入队待投
    sys.exit({"ok": 0, "fail": 1, "limited": 3}.get(status, 1))


if __name__ == "__main__":
    main()
