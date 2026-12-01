"""B 站 SEND_GIFT_V2 礼物数据解码。

SEND_GIFT_V2 的礼物正文不是 JSON 字段，而是 `data.pb` 里 base64 包着的
protobuf（EventSendGift）。早先按 `gift_info` / 扁平字段取值，只能拿到空值，
表现为礼物件数正常、营收恒为 0。这里只解项目需要的几个字段，不引第三方
protobuf 依赖；解析失败一律按无数据处理，让主链路继续。
"""
from __future__ import annotations

import base64

__all__ = ["decode_gift_data"]

# EventSendGift / EventGiftItem 里用到的字段编号，依据真实抓包核对
_GIFT_UID = 1
_GIFT_UNAME = 2
_GIFT_ITEMS = 10
_ITEM_ID = 1
_ITEM_NAME = 2
_ITEM_NUM = 3
_ITEM_PRICE = 5
_ITEM_DISCOUNT = 6
_ITEM_TOTAL_COIN = 7
_ITEM_COIN_TYPE = 8
_ITEM_TS = 10


def decode_gift_data(data: dict) -> list[dict]:
    """从一条礼物消息的 data 解出规范化明细。

    先解 `pb`（EventSendGift 的 base64 protobuf）；解不出来时退回兼容 JSON
    结构：`gift_items` 数组，或经典 SEND_GIFT 的扁平字段（giftName 等）。

    返回每项含 uid / uname / gift_id / gift_name / num / price /
    discount_price / total_coin / coin_type / timestamp；没有可用礼物时返回
    空列表。金额口径：total_coin 优先，缺失按 price×num 兜底，银瓜子恒 0。
    """
    if not isinstance(data, dict):
        return []

    items: list[dict] = []
    uid, uname = 0, ""
    raw_b64 = data.get("pb")
    if not isinstance(raw_b64, str) and isinstance(data.get("data"), dict):
        raw_b64 = data["data"].get("pb")
    if isinstance(raw_b64, str) and raw_b64.strip():
        uid, uname, items = _decode_send_gift(_b64_to_bytes(raw_b64))

    if not items:
        raw_items = data.get("gift_items")
        if not isinstance(raw_items, list):
            raw_items = [data]
        items = [it for it in raw_items if isinstance(it, dict)]
        uid = _as_int(data.get("uid")) or uid
        uname = str(data.get("uname") or "") or uname

    out: list[dict] = []
    for it in items:
        name = str(it.get("gift_name") or it.get("giftName") or "").strip()
        if not name:
            continue
        num = max(_as_int(it.get("num") or it.get("gift_num")), 1)
        coin = str(it.get("coin_type") or it.get("coinType") or "").lower()
        total = _as_int(it.get("total_coin") or it.get("totalCoin"))
        price = _as_int(it.get("price"))
        if coin == "silver":
            total = 0
        elif total <= 0:
            total = price * num if price > 0 else _as_int(it.get("combo_total_coin"))
        out.append({
            "uid": uid,
            "uname": uname,
            "gift_id": _as_int(it.get("gift_id") or it.get("giftId")),
            "gift_name": name,
            "num": num,
            "price": price,
            "discount_price": _as_int(it.get("discount_price") or it.get("discountPrice")),
            "total_coin": total,
            "coin_type": coin,
            "timestamp": _as_int(it.get("timestamp")),
        })
    return out


def _b64_to_bytes(text: str) -> bytes:
    """容忍缺省 padding 与换行的 base64 解码；失败返回空字节。"""
    s = "".join(text.split())
    s += "=" * (-len(s) % 4)
    try:
        return base64.b64decode(s)
    except (ValueError, TypeError):
        return b""


def _decode_send_gift(buf: bytes) -> tuple[int, str, list[dict]]:
    """解 EventSendGift：返回 (uid, uname, 礼物明细列表)。"""
    uid, uname, items = 0, "", []
    if not buf:
        return uid, uname, items
    try:
        for field, wt, val in _iter_fields(buf):
            if field == _GIFT_UID and wt == 0:
                uid = val
            elif field == _GIFT_UNAME and wt == 2:
                uname = _text(val)
            elif field == _GIFT_ITEMS and wt == 2:
                item = _decode_item(val)
                if item.get("gift_name"):
                    items.append(item)
    except (IndexError, ValueError):
        return 0, "", []
    return uid, uname, items


def _decode_item(buf: bytes) -> dict:
    """解 EventGiftItem，返回带字段名的明细；未知字段直接跳过。"""
    item: dict = {"gift_id": 0, "gift_name": "", "num": 1, "price": 0,
                  "discount_price": 0, "total_coin": 0, "coin_type": "",
                  "timestamp": 0}
    names = {
        _ITEM_ID: "gift_id", _ITEM_NUM: "num", _ITEM_PRICE: "price",
        _ITEM_DISCOUNT: "discount_price", _ITEM_TOTAL_COIN: "total_coin",
        _ITEM_TS: "timestamp",
    }
    for field, wt, val in _iter_fields(buf):
        if field in names and wt == 0:
            item[names[field]] = val
        elif field == _ITEM_NAME and wt == 2:
            item["gift_name"] = _text(val)
        elif field == _ITEM_COIN_TYPE and wt == 2:
            item["coin_type"] = _text(val).lower()
    return item


def _iter_fields(buf: bytes):
    """按 protobuf wire 格式逐字段产出 (字段号, 类型, 值)。

    只返回 varint(0) 与 length-delimited(2)；fixed32(5) / fixed64(1) 直接跳过
    ——礼物明细里会夹带这类定长字段（如 f16），早期把它当坏包整条丢弃，
    导致礼物全部解不出来。其它类型视为不认识的报文，抛 ValueError 由上层兜底。
    """
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        field, wt = key >> 3, key & 7
        if wt == 0:
            val, i = _varint(buf, i)
        elif wt == 2:
            ln, i = _varint(buf, i)
            if ln < 0 or i + ln > n:
                raise ValueError("length overflow")
            val = buf[i:i + ln]
            i += ln
        elif wt == 5:
            if i + 4 > n:
                raise ValueError("fixed32 overflow")
            i += 4
            continue
        elif wt == 1:
            if i + 8 > n:
                raise ValueError("fixed64 overflow")
            i += 8
            continue
        else:
            raise ValueError(f"unsupported wire type {wt}")
        yield field, wt, val


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    """读一个 varint，返回 (值, 新下标)；越界抛 IndexError。"""
    shift = val = 0
    while True:
        if i >= len(buf) or shift > 63:
            raise ValueError("varint overflow")
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7


def _text(raw: bytes) -> str:
    """protobuf string 字段按 UTF-8 解，坏字节替换不抛异常。"""
    return raw.decode("utf-8", "replace").strip()


def _as_int(value) -> int:
    """宽松取整数：None / 非数字 / 负数一律归 0。"""
    try:
        num = int(float(value))
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0
