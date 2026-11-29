"""按场落盘录制文件：命名、同场续写与边界。

只调 storage.ensure_out_file，不经网络：LiveRoomSession 用最小替身，
refresh_info 为空操作，标题与开播时间由用例直接改。
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime

from recorder import storage as storage_mod
from recorder.models import RoomRuntime
from recorder.storage import ensure_out_file
from recorder.video_recorder import _jsonl_for_session, _unique_session_base

VUP = "主播甲"
TITLE = "测试直播"
LIVE_START = "2026-11-29 12:00:00"


class FakeSession:
    """够用的直播间替身：开播状态与场次元信息可读可改。"""

    def __init__(self, title: str = TITLE, live_start: str = LIVE_START):
        self.live_status = 1
        self.title = title
        self.live_start_str = live_start
        self.anchor_name = VUP
        self.cover_url = ""
        self.real_room_id = 12345

    def refresh_info(self) -> None:
        pass


class _FrozenDatetime(datetime):
    """固定到 2026-11-29 12:30，供撞名用例算出确定的文件名。"""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 11, 29, 12, 30, tzinfo=tz)


def _records_root(isolated_paths):
    return isolated_paths["data_dir"] / "records"


def _new_rt() -> RoomRuntime:
    return RoomRuntime(room_id=1, vup=VUP)


def _rows(path) -> list[dict]:
    return [json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines() if line]


def _write_header(path, title: str, live_start: str | None) -> None:
    header = {"_type": "session_header", "title": title}
    if live_start is not None:
        header["live_start"] = live_start
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(header, ensure_ascii=False) + "\n",
                    encoding="utf-8")


def test_new_file_named_by_session_start(isolated_paths):
    """开播后新建按场命名的文件，首行写当前场次的 session_header。"""
    rt = _new_rt()
    path = ensure_out_file(FakeSession(), rt, _records_root(isolated_paths))

    assert re.fullmatch(r"live_\d{8}_\d{4}\.jsonl", path.name)
    assert rt.current_file == path.name
    rows = _rows(path)
    assert [r["_type"] for r in rows] == ["session_header"]
    assert rows[0]["title"] == TITLE
    assert rows[0]["live_start"] == LIVE_START


def test_same_session_resumes_within_window(isolated_paths):
    """同一场短暂掉线后重新确认落盘，续写原文件且不重复写场次头。"""
    sess, rt = FakeSession(), _new_rt()
    root = _records_root(isolated_paths)

    first = ensure_out_file(sess, rt, root)
    storage_mod.append_record(first, {"_type": "danmaku", "text": "一"},
                              rt, "danmaku")
    rt.current_file = ""  # 模拟任务重启后重新确认落盘

    second = ensure_out_file(sess, rt, root)

    assert second == first
    types = [r["_type"] for r in _rows(first)]
    assert types.count("session_header") == 1
    assert types.count("danmaku") == 1


def test_different_title_creates_new_file(isolated_paths):
    """同一天两场标题不同，各写一个文件，不合并。"""
    sess, rt = FakeSession(), _new_rt()
    root = _records_root(isolated_paths)

    first = ensure_out_file(sess, rt, root)
    rt.current_file = ""
    sess.title = "第二场"

    second = ensure_out_file(sess, rt, root)

    assert second != first
    assert _rows(second)[0]["title"] == "第二场"
    assert _rows(first)[0]["title"] == TITLE


def test_same_title_different_live_start_creates_new_file(isolated_paths):
    """标题相同的两场靠开播时间区分，不续写上一场文件。"""
    sess, rt = FakeSession(), _new_rt()
    root = _records_root(isolated_paths)

    first = ensure_out_file(sess, rt, root)
    rt.current_file = ""
    sess.live_start_str = "2026-11-29 12:20:00"

    second = ensure_out_file(sess, rt, root)

    assert second != first
    assert _rows(second)[0]["live_start"] == "2026-11-29 12:20:00"


def test_stale_file_creates_new_file(isolated_paths):
    """最后写入超过 30 分钟，即使标题与开播时间一致也另起文件。"""
    sess, rt = FakeSession(), _new_rt()
    root = _records_root(isolated_paths)

    first = ensure_out_file(sess, rt, root)
    old = time.time() - storage_mod.SESSION_MERGE_WINDOW_SEC - 60
    os.utime(first, (old, old))
    rt.current_file = ""

    second = ensure_out_file(sess, rt, root)

    assert second != first


def test_same_minute_collision_gets_suffix(isolated_paths, monkeypatch):
    """同一分钟开两场，第二个文件追加 -2，不覆盖第一场。"""
    monkeypatch.setattr(storage_mod, "datetime", _FrozenDatetime)
    sess, rt = FakeSession(), _new_rt()
    root = _records_root(isolated_paths)

    first = ensure_out_file(sess, rt, root)
    assert first.name == "live_20261129_1230.jsonl"

    rt.current_file = ""
    sess.title = "第二场"
    second = ensure_out_file(sess, rt, root)

    assert second.name == "live_20261129_1230-2.jsonl"


def test_empty_collision_file_is_reused(isolated_paths, monkeypatch):
    """同名空文件（上次异常退出留下）直接复用，不追加序号。"""
    monkeypatch.setattr(storage_mod, "datetime", _FrozenDatetime)
    out_dir = _records_root(isolated_paths) / VUP
    out_dir.mkdir(parents=True, exist_ok=True)
    empty = out_dir / "live_20261129_1230.jsonl"
    empty.write_text("", encoding="utf-8")

    path = ensure_out_file(FakeSession(), _new_rt(), _records_root(isolated_paths))

    assert path == empty
    assert _rows(empty)[0]["_type"] == "session_header"


def test_legacy_day_file_resumed_for_same_session(isolated_paths):
    """升级瞬间：旧按天文件的标题与开播时间都一致时继续写，不拆场。"""
    legacy = _records_root(isolated_paths) / VUP / "live_20260101.jsonl"
    _write_header(legacy, TITLE, LIVE_START)

    rt = _new_rt()
    path = ensure_out_file(FakeSession(), rt, _records_root(isolated_paths))

    assert path == legacy
    assert rt.current_file == legacy.name


def test_legacy_header_without_live_start_resumed_by_title(isolated_paths):
    """老文件缺 live_start 时退回标题判定，仍可续写。"""
    legacy = _records_root(isolated_paths) / VUP / "live_20260101.jsonl"
    _write_header(legacy, TITLE, None)

    path = ensure_out_file(FakeSession(), _new_rt(),
                           _records_root(isolated_paths))

    assert path == legacy


def test_dedup_product_never_used_as_candidate(isolated_paths):
    """去重产物不参与续写，避免把新场次写进 .dedup.jsonl。"""
    dedup = _records_root(isolated_paths) / VUP / "live_20260101.dedup.jsonl"
    _write_header(dedup, TITLE, LIVE_START)

    path = ensure_out_file(FakeSession(), _new_rt(),
                           _records_root(isolated_paths))

    assert path != dedup
    assert not path.name.endswith(".dedup.jsonl")


def test_corrupt_header_not_reused(isolated_paths):
    """首行损坏的文件不能当作续写候选，避免把新场次追加到坏文件。"""
    broken = _records_root(isolated_paths) / VUP / "live_20260101.jsonl"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("not json\n", encoding="utf-8")

    path = ensure_out_file(FakeSession(), _new_rt(),
                           _records_root(isolated_paths))

    assert path != broken
    assert _rows(path)[0]["_type"] == "session_header"


def test_empty_header_title_not_reused(isolated_paths):
    """场次头标题为空时无法确认是同一场，一律新建。"""
    blank = _records_root(isolated_paths) / VUP / "live_20260101.jsonl"
    _write_header(blank, "", LIVE_START)

    path = ensure_out_file(FakeSession(), _new_rt(),
                           _records_root(isolated_paths))

    assert path != blank


def test_video_session_follows_current_record_file():
    """视频场次优先跟随当前弹幕文件，未落盘时才按开播时刻推算。"""
    rt = _new_rt()
    start_ts = datetime(2026, 11, 29, 12, 30).timestamp()

    assert _jsonl_for_session(rt, start_ts) == "live_20261129_1230.jsonl"

    rt.current_file = "live_20261129_1200.jsonl"
    assert _jsonl_for_session(rt, start_ts) == "live_20261129_1200.jsonl"


def test_video_session_base_avoids_same_minute_collision(tmp_path):
    """同一分钟再次开视频，基础名追加 -2、-3，不覆盖上一场。"""
    base = "live_20261129_1230"
    assert _unique_session_base(tmp_path, base) == base

    (tmp_path / f"{base}.meta.json").write_text("{}", encoding="utf-8")
    assert _unique_session_base(tmp_path, base) == f"{base}-2"

    (tmp_path / f"{base}-2.flv").write_bytes(b"FLV")
    assert _unique_session_base(tmp_path, base) == f"{base}-3"
