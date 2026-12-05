"""直播标题关键词过滤：解析、匹配与配置持久化。

覆盖 spec/developing/title-keyword-recording-filter.md 的纯逻辑部分；
真实开播 / 下播的端到端行为见 docs/test_cases/developing/title-keyword-recording-filter.md。
"""
from __future__ import annotations

import pytest

from recorder.config import SettingsStore
from recorder.filters import parse_title_keywords, title_allowed
from recorder.models import RoomRuntime


@pytest.mark.tc("TC-TKF-E02")
def test_parse_title_keywords_separators_and_dedup():
    """中英文逗号 / 分号 / 换行都能拆分，空白忽略，重复项按大小写不敏感去重。"""
    raw = "歌回, 3D回，歌回、3D回；Karaoke\n  karaoke \n\n杂谈"
    assert parse_title_keywords(raw) == ["歌回", "3D回", "Karaoke", "杂谈"]


@pytest.mark.tc("TC-TKF-E03")
def test_parse_title_keywords_empty():
    """空串与纯空白 / 纯分隔符都解析为空列表。"""
    assert parse_title_keywords("") == []
    assert parse_title_keywords("  \n\t ") == []
    assert parse_title_keywords("，；,\n") == []


@pytest.mark.tc("TC-TKF-I02")
def test_title_allowed_empty_keywords_passes_all():
    """未配置关键词时不过滤，空标题也照常放行。"""
    assert title_allowed("随便什么标题", "") is True
    assert title_allowed("", "") is True


@pytest.mark.tc("TC-TKF-I04")
def test_title_allowed_any_keyword_matches():
    """多个关键词命中任意一个即通过；都不含时拒绝。"""
    assert title_allowed("今晚歌回！", "歌回, 3D回") is True
    assert title_allowed("周末3D回", "歌回，3D回") is True
    assert title_allowed("随便聊聊", "歌回, 3D回") is False


@pytest.mark.tc("TC-TKF-E04")
def test_title_allowed_case_insensitive():
    """英文关键词匹配不区分大小写。"""
    assert title_allowed("KARAOKE NIGHT", "karaoke") is True
    assert title_allowed("karaoke night", "Karaoke") is True


@pytest.mark.tc("TC-TKF-E01")
def test_title_allowed_empty_title_denied_when_filtering():
    """配置了关键词但标题为空时按未命中处理。"""
    assert title_allowed("", "歌回") is False
    assert title_allowed("   ", "歌回") is False


@pytest.mark.tc("TC-TKF-E05")
def test_title_allowed_treats_special_chars_as_plain_text():
    """关键词里的正则元字符按普通文本子串匹配，不抛异常。"""
    assert title_allowed("标题 [LIVE] 2026.12", "[LIVE] 2026.") is True
    assert title_allowed("a*b", "a*b") is True
    assert title_allowed("axb", "a*b") is False


@pytest.mark.tc("TC-TKF-L02")
def test_room_phase_reports_filtered():
    """标题未命中且尚未落盘时，房间相位为 filtered；开始落盘后回到正常相位。"""
    rt = RoomRuntime(room_id=1, vup="主播甲")
    rt.running = True
    rt.live_status = 1
    rt.title_filtered = True
    assert rt.phase() == "filtered"
    assert rt.snapshot()["title_filtered"] is True

    rt.current_file = "live_20261204_1200.jsonl"
    assert rt.phase() == "connecting"


@pytest.mark.tc("TC-TKF-I07")
def test_title_keywords_persist_across_store_reload():
    """配置写入 settings.json 后，新实例重新加载仍能读回。"""
    store = SettingsStore()
    store.update({"title_include_keywords": " 歌回，3D回 \n"})
    assert store.settings.title_include_keywords == "歌回，3D回"

    reloaded = SettingsStore()
    assert reloaded.settings.title_include_keywords == "歌回，3D回"


@pytest.mark.tc("TC-TKF-B01")
def test_settings_api_returns_title_keywords(client, manager):
    """PUT /api/settings 保存关键词并原样回显；留空保存表示清空过滤。"""
    r = client.put("/api/settings",
                   json={"title_include_keywords": "歌回, 3D回"})
    assert r.status_code == 200
    assert r.json()["title_include_keywords"] == "歌回, 3D回"
    assert manager.settings.title_include_keywords == "歌回, 3D回"

    r2 = client.put("/api/settings", json={"title_include_keywords": ""})
    assert r2.status_code == 200
    assert r2.json()["title_include_keywords"] == ""
