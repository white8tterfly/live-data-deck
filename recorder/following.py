"""B 站直播关注列表：读取「我关注的主播」及其开播状态（需要登录态）。

接口 /xlive/web-ucenter/user/following 是直播中心「我的关注」数据源，
返回当前账号关注的直播间（开播的排最前），游客调用返回 -101。
与弹幕通道不同：弹幕 WS 游客可连，关注列表属于私有数据，必须带有效 SESSDATA。

分页实测坑（2026-10-15 抓包确认）：
- page_size 只接受小值，20 合法；30/50 会被服务端**静默拒绝**——降级为 10 条/页，
  且连 page 参数一并忽略，任意页码都返回相同的第 1 页 10 条（totalPage 等字段照常，
  极具迷惑性）。因此 PAGE_SIZE 固定 20，禁止调大。
- 缺少风控 cookie（buvid3 等）时即使 page_size=10 也会触发同样的静默降级，
  请求前必须调用 P.init_risk_cookies()。
"""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx

from . import protocol as P

try:  # 可选依赖：缺失时全量搜索退化为仅原文匹配，导入功能不受影响
    from pypinyin import Style, lazy_pinyin
except ImportError:  # pragma: no cover - 正常安装 requirements 不会走到
    Style = None
    lazy_pinyin = None

FOLLOWING_URL = ("https://api.live.bilibili.com/xlive/web-ucenter/"
                 "user/following")
PAGE_SIZE = 20          # 实测合法值；30/50 会被静默降级，禁止调大
MAX_PAGE = 1000         # 参数上限保护，真实总页数由 totalPage 给出
FULL_WORKERS = 8        # 全量抓取并发；实测 8 并发下 195 页约 2~3 秒


class FollowingError(Exception):
    """关注列表拉取失败。code 为 B 站业务码（如 -101 未登录）。"""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def _norm_item(raw: dict) -> dict | None:
    """把关注接口的一条原始记录规整成前端用结构；room_id 非正数返回 None。"""
    room_id = raw.get("roomid") or raw.get("room_id")
    try:
        room_id = int(room_id)
    except (TypeError, ValueError):
        return None
    if room_id <= 0:
        return None
    return {
        "room_id": room_id,
        "uid": int(raw.get("uid") or 0),
        "uname": str(raw.get("uname") or "").strip(),
        "title": str(raw.get("title") or "").strip(),
        # 1=直播中 2=轮播中 0=未开播
        "live_status": int(raw.get("live_status") or 0),
        "face": str(raw.get("face") or "").strip(),
        "live_time": str(raw.get("live_time") or "").strip(),
    }


def _request_page(client: httpx.Client, page: int) -> dict:
    """用已初始化的 client 拉单页并规整；风控 cookie 由调用方负责。"""
    try:
        resp = client.get(FOLLOWING_URL, params={
            "page": page, "page_size": PAGE_SIZE,
        })
        body = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        raise FollowingError(f"第 {page} 页请求失败：{e}") from e

    code = body.get("code")
    if code != 0:
        if code in (-101, -111):
            raise FollowingError(
                "登录态无效或已过期，请重新到「设置」页填写 SESSDATA",
                code)
        raise FollowingError(
            f"关注列表返回错误（code={code}）："
            f"{str(body.get('message', ''))[:80]}", code)

    data = body.get("data") or {}
    raw_items = data.get("list") or data.get("rooms") or []
    items: list[dict] = []
    seen: set[int] = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        it = _norm_item(raw)
        if it and it["room_id"] not in seen:
            seen.add(it["room_id"])
            items.append(it)

    return {
        "items": items,
        "page": page,
        "page_size": PAGE_SIZE,
        "total": int(data.get("count") or 0),
        "total_page": int(data.get("total_page")
                          or data.get("totalPage") or 0),
        "live_count": int(data.get("live_count") or 0),
    }


def fetch_followed_page(sessdata: str, page: int = 1) -> dict:
    """拉取关注列表的单页数据（前端增量加载的数据源）。

    返回：{items, page, page_size, total, total_page, live_count}
    Raises FollowingError: 未登录 / 业务错误 / 网络失败 / 页码非法。
    """
    sessdata = (sessdata or "").strip()
    if not sessdata:
        raise FollowingError("未配置 SESSDATA", -101)
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0
    if not 1 <= page <= MAX_PAGE:
        raise FollowingError(f"页码非法：{page}", 400)

    with httpx.Client(
        headers=P.HEADERS,
        cookies={"SESSDATA": sessdata},
        timeout=15, follow_redirects=True,
    ) as client:
        # 必须先拿风控 cookie，缺 buvid3 时分页参数会被服务端静默忽略
        P.init_risk_cookies(client)
        return _request_page(client, page)


def fetch_all_followed(sessdata: str,
                       max_workers: int = FULL_WORKERS) -> dict:
    """抓取账号关注的全部直播间，供前端「搜索全部关注」使用。

    先取第 1 页拿到 total_page，再用线程池并发抓剩余页。所有页共用一个
    httpx.Client（官方保证线程安全），风控 cookie 只初始化一次。

    返回：{items, total, total_page}
    Raises FollowingError: 未登录 / 任一页业务错误或网络失败 / 无凭证。
    只要有页面失败就整体报错，不返回残缺列表——否则搜索结果会静默缺人。
    """
    sessdata = (sessdata or "").strip()
    if not sessdata:
        raise FollowingError("未配置 SESSDATA", -101)
    workers = max(1, min(int(max_workers or FULL_WORKERS), 16))

    with httpx.Client(
        headers=P.HEADERS,
        cookies={"SESSDATA": sessdata},
        timeout=15, follow_redirects=True,
    ) as client:
        P.init_risk_cookies(client)
        first = _request_page(client, 1)
        total_page = max(1, first["total_page"])
        pages: dict[int, list[dict]] = {1: first["items"]}
        errors: list[str] = []

        if total_page > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(_request_page, client, p): p
                           for p in range(2, total_page + 1)}
                for fut in as_completed(futures):
                    p = futures[fut]
                    try:
                        pages[p] = fut.result()["items"]
                    except FollowingError as e:
                        errors.append(str(e))

        if errors:
            head = "；".join(errors[:3])
            more = f"（另有 {len(errors) - 3} 页失败）" if len(errors) > 3 else ""
            raise FollowingError(f"关注列表全量抓取失败：{head}{more}")

    items: list[dict] = []
    seen: set[int] = set()
    for p in range(1, total_page + 1):
        for it in pages.get(p, []):
            if it["room_id"] in seen:
                continue
            seen.add(it["room_id"])
            items.append(it)

    return {
        "items": items,
        "total": first["total"] or len(items),
        "total_page": total_page,
    }


def _normalize_pinyin(text: str) -> str:
    """拼音串去空格与标点并转小写，让「云 紫」「-梓貓-」这类名字落到同一匹配串。"""
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", text.lower())


def _pinyin_keys(text: str) -> tuple[str, str]:
    """把主播名转成全拼与首字母串；非中文字符原样保留，便于中英混排匹配。"""
    text = (text or "").strip()
    if not text or lazy_pinyin is None:
        return "", ""
    try:
        full = "".join(lazy_pinyin(text, errors="default"))
        initials = "".join(
            lazy_pinyin(text, style=Style.FIRST_LETTER, errors="default"))
    except Exception:  # 拼音库内部异常不应阻断搜索
        return "", ""
    return _normalize_pinyin(full), _normalize_pinyin(initials)


def build_search_index(items: list[dict]) -> list[dict]:
    """为每条关注记录预计算搜索键，避免每次搜索重复做拼音转换。"""
    if lazy_pinyin is None:
        logging.getLogger("ldd.following").warning(
            "未安装 pypinyin，关注搜索仅支持原文匹配；"
            "安装 requirements.txt 后可启用拼音与首字母搜索")
    index: list[dict] = []
    for it in items:
        py, ini = _pinyin_keys(it.get("uname") or "")
        index.append({
            "name": (it.get("uname") or "").lower(),
            "title": (it.get("title") or "").lower(),
            "room": str(it.get("room_id") or ""),
            "py": py,
            "ini": ini,
        })
    return index


def _near_subsequence(needle: str, haystack: str, max_gap: int = 1) -> bool:
    """needle 是否在 haystack 中按序出现且整体跨度只比自身长 max_gap。

    只允许漏 1 个字母（如 xnyi → xinyi），避免 xinyi 这种完整拼音在别人的
    长拼音里跨十几个字符凑齐，导致搜索结果被无关主播淹没。
    """
    width = len(needle) + max_gap
    for start, ch in enumerate(haystack):
        if ch != needle[0]:
            continue
        pos = start
        for c in needle[1:]:
            pos = haystack.find(c, pos + 1)
            if pos < 0 or pos - start + 1 > width:
                break
        else:
            return True
    return False


def _token_match(keys: dict, token: str) -> bool:
    """单个关键词是否命中：原文子串 / 全拼 / 首字母 / 拼音近似匹配。"""
    if token in keys["name"] or token in keys["title"] or token in keys["room"]:
        return True
    if keys["py"] and token in keys["py"]:
        return True
    if keys["ini"] and token in keys["ini"]:
        return True
    # 纯字母数字且长度够才做近似匹配，避免短词把整页都算命中
    if len(token) >= 3 and token.isascii() and token.isalnum():
        if keys["py"] and _near_subsequence(token, keys["py"]):
            return True
        if keys["ini"] and _near_subsequence(token, keys["ini"]):
            return True
    return False


def search_followings(items: list[dict], index: list[dict],
                      query: str) -> list[dict]:
    """在全部关注里按关键词过滤；多个关键词空格分隔，需同时命中（AND）。"""
    tokens = [t for t in re.split(r"\s+", (query or "").strip().lower()) if t]
    if not tokens:
        return []
    return [it for it, keys in zip(items, index)
            if all(_token_match(keys, t) for t in tokens)]
