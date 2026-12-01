"""SEND_GIFT_V2 礼物解析的单元测试。

用自造的 protobuf 字节覆盖 wire 解析，另测经典 JSON 与异常兜底；
最后走一遍 room_task._handle_message，确认落盘字段与实时事件。
"""
from __future__ import annotations

import base64
import json
import types

import pytest

from recorder import gift_pb
from recorder import room_task


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _num(field: int, value: int) -> bytes:
    return _tag(field, 0) + _varint(value)


def _fixed32(field: int, value: int = 0) -> bytes:
    return _tag(field, 5) + value.to_bytes(4, "little")


def _str(field: int, text: str) -> bytes:
    raw = text.encode("utf-8")
    return _tag(field, 2) + _varint(len(raw)) + raw


def _item(gift_id: int, name: str, num: int, price: int,
          total: int, coin: str = "gold", discount: int | None = None,
          ts: int = 1795273931) -> bytes:
    body = (_num(1, gift_id) + _str(2, name) + _num(3, num) + _num(5, price)
            + _num(6, price if discount is None else discount)
            + _num(7, total) + _str(8, coin) + _num(10, ts))
    return _tag(10, 2) + _varint(len(body)) + body


def _envelope(uid: int, uname: str, *items: bytes) -> str:
    body = _num(1, uid) + _str(2, uname) + b"".join(items)
    return base64.b64encode(body).decode()


def test_decode_v2_protobuf_multi_items():
    """真实抓包同构：两个礼物明细，金额按 total_coin 落。"""
    pb = _envelope(404659846, "Hency清缘",
                   _item(32126, "棉花糖", 6, 9000, 90000),
                   _item(32128, "爱心抱枕", 4, 16000, 60000))
    gifts = gift_pb.decode_gift_data({"pb": pb})
    assert len(gifts) == 2
    first, second = gifts
    assert first["uid"] == 404659846 and first["uname"] == "Hency清缘"
    assert first["gift_name"] == "棉花糖" and first["num"] == 6
    assert first["coin_type"] == "gold" and first["total_coin"] == 90000
    assert first["price"] == 9000 and first["discount_price"] == 9000
    assert first["timestamp"] == 1795273931
    assert second["gift_name"] == "爱心抱枕" and second["total_coin"] == 60000


def test_decode_v2_skips_fixed_width_fields():
    """明细里夹带 fixed32 / fixed64 字段时仍能解出（线上真实报文含 f16 wt=5）。"""
    body = (_num(1, 33988) + _str(2, "人气票") + _num(3, 1) + _num(5, 100)
            + _num(6, 100) + _num(7, 100) + _str(8, "gold")
            + _num(10, 1796132859) + _fixed32(16, 0)
            + _tag(17, 1) + b"\x00" * 8)
    pb = _envelope(123, "u", _tag(10, 2) + _varint(len(body)) + body)
    gifts = gift_pb.decode_gift_data({"pb": pb})
    assert len(gifts) == 1
    assert gifts[0]["gift_name"] == "人气票"
    assert gifts[0]["coin_type"] == "gold" and gifts[0]["total_coin"] == 100


def test_decode_v2_nested_pb_path():
    """pb 也可能被再包一层 data.data。"""
    pb = _envelope(7, "u", _item(1, "辣条", 1, 100, 100))
    gifts = gift_pb.decode_gift_data({"data": {"pb": pb}})
    assert gifts and gifts[0]["gift_name"] == "辣条"
    assert gifts[0]["uid"] == 7 and gifts[0]["uname"] == "u"


def test_decode_classic_json_gift():
    """经典 SEND_GIFT 是 JSON 扁平字段，camelCase 也要兼容。"""
    data = {"uid": 9, "uname": "阿伟", "giftName": "辣条", "num": 5,
            "coin_type": "gold", "total_coin": 500, "discount_price": 0,
            "price": 100}
    gifts = gift_pb.decode_gift_data(data)
    assert gifts == [{
        "uid": 9, "uname": "阿伟", "gift_id": 0, "gift_name": "辣条",
        "num": 5, "price": 100, "discount_price": 0, "total_coin": 500,
        "coin_type": "gold", "timestamp": 0,
    }]


def test_decode_json_gift_items_list():
    """JSON 结构的 gift_items 数组逐条解析。"""
    data = {"uid": 3, "uname": "x", "gift_items": [
        {"gift_id": 1, "gift_name": "小心心", "num": 2, "total_coin": 200,
         "coin_type": "gold"},
        {"gift_id": 2, "gift_name": "辣条", "num": 1, "total_coin": 100,
         "coin_type": "gold"},
    ]}
    gifts = gift_pb.decode_gift_data(data)
    assert [g["gift_name"] for g in gifts] == ["小心心", "辣条"]
    assert [g["total_coin"] for g in gifts] == [200, 100]


def test_silver_gift_counts_zero():
    """银瓜子免费礼物不计营收。"""
    data = {"gift_name": "小心心", "num": 10, "coin_type": "silver",
            "total_coin": 999}
    gifts = gift_pb.decode_gift_data(data)
    assert gifts[0]["total_coin"] == 0


def test_total_coin_fallback_price_times_num():
    """total_coin 缺失时按单价 × 数量兜底。"""
    data = {"gift_name": "辣条", "num": 5, "price": 100, "coin_type": "gold"}
    gifts = gift_pb.decode_gift_data(data)
    assert gifts[0]["total_coin"] == 500


@pytest.mark.parametrize("data", [
    {},
    {"pb": "not-base64!!"},
    {"pb": "AAAA"},
    {"gift_items": []},
])
def test_decode_bad_payload_returns_empty(data):
    """坏包或缺字段不抛异常，按无礼物处理。"""
    assert gift_pb.decode_gift_data(data) == []


def test_empty_gift_name_skipped():
    """没有礼物名的明细跳过，不落空名记录。"""
    data = {"gift_items": [{"num": 1, "total_coin": 100},
                           {"gift_name": "辣条", "num": 1, "total_coin": 100}]}
    gifts = gift_pb.decode_gift_data(data)
    assert [g["gift_name"] for g in gifts] == ["辣条"]


def _run_handle_message(monkeypatch, cmd: str, data: dict, record_gifts=True):
    written, emitted = [], []

    class _Bus:
        def emit(self, kind, payload):
            emitted.append((kind, payload))

    monkeypatch.setattr(room_task.storage, "ensure_out_file",
                        lambda *a, **k: "fake.jsonl")
    monkeypatch.setattr(room_task.storage, "append_record",
                        lambda f, rec, rt, kind: written.append((rec, kind)))
    rt = types.SimpleNamespace(room_id=1, vup="测试", counters={})
    payload = json.dumps({"cmd": cmd, "data": data}, ensure_ascii=False)
    room_task._handle_message(
        5, payload.encode(), session=None, rt=rt, state={}, bus=_Bus(),
        records_dir=None, weak_dir=None, salt="s",
        opts={"record_gifts": record_gifts, "anonymize": False},
    )
    return written, emitted


def test_handle_message_v2_records_and_emits(monkeypatch):
    """一条 V2 消息带两个明细：逐条落盘、逐条推送实时事件。"""
    pb = _envelope(404659846, "Hency清缘",
                   _item(32126, "棉花糖", 6, 9000, 90000),
                   _item(32128, "爱心抱枕", 4, 16000, 60000))
    written, emitted = _run_handle_message(monkeypatch, "SEND_GIFT_V2", {"pb": pb})
    assert len(written) == 2 and all(kind == "gift" for _, kind in written)
    rec = written[0][0]
    assert rec["_type"] == "gift" and rec["gift_name"] == "棉花糖"
    assert rec["num"] == 6 and rec["coin_type"] == "gold"
    assert rec["total_coin"] == 90000
    assert len(emitted) == 2
    assert emitted[0][1]["text"] == "赠送 棉花糖 x6"


def test_handle_message_gifts_off_writes_nothing(monkeypatch):
    """关闭礼物开关时不落盘、不推送。"""
    pb = _envelope(1, "u", _item(1, "辣条", 1, 100, 100))
    written, emitted = _run_handle_message(monkeypatch, "SEND_GIFT_V2",
                                           {"pb": pb}, record_gifts=False)
    assert written == [] and emitted == []
