"""recorder 纯函数单元测试（不依赖 client、不出网、无副作用）。

覆盖房间级覆盖项校验、关心用户标识校验、战报文字入格、高能检测的分桶 /
抑制 / 相邻合并 / 三信号标签，以及文本脱敏与匿名化。
"""
from __future__ import annotations

import json

import pytest
from PIL import Image, ImageDraw

from recorder import filters
from recorder import analysis as ana
from recorder import highlights as hl
from recorder import report as rpt
from recorder.config import Target, coerce_room_overrides, validate_cared_key
from recorder.theme import ReportTheme

T0 = 1_704_099_000.0  # 60 的整数倍，弹幕桶起点与场次起点对齐


# 房间级覆盖项

def test_coerce_room_overrides_bool_and_null():
    """布尔覆盖项接受 true / false / null（null=跟随全局）。"""
    assert coerce_room_overrides({}) == {}
    assert coerce_room_overrides({"record_sc": True}) == {"record_sc": True}
    assert coerce_room_overrides({"record_sc": False}) == {"record_sc": False}
    assert coerce_room_overrides({"record_sc": None}) == {"record_sc": None}


def test_coerce_room_overrides_bool_rejects_non_bool():
    """布尔覆盖项收到数字 / 字符串应抛 ValueError。"""
    with pytest.raises(ValueError):
        coerce_room_overrides({"record_sc": 1})
    with pytest.raises(ValueError):
        coerce_room_overrides({"record_sc": "true"})


def test_coerce_room_overrides_video_qn_whitelist():
    """video_qn 白名单内整数或 null 通过，白名单外或布尔值抛 ValueError。"""
    assert coerce_room_overrides({"video_qn": 250}) == {"video_qn": 250}
    assert coerce_room_overrides({"video_qn": None}) == {"video_qn": None}
    with pytest.raises(ValueError):
        coerce_room_overrides({"video_qn": 999})
    with pytest.raises(ValueError):
        coerce_room_overrides({"video_qn": True})


def test_coerce_room_overrides_non_dict_and_setattr():
    """非 dict 抛 ValueError；返回值可直接 setattr 到 Target。"""
    with pytest.raises(ValueError):
        coerce_room_overrides(["x"])
    t = Target(room_id=1, vup="甲")
    for k, v in coerce_room_overrides(
            {"record_sc": True, "video_qn": 400}).items():
        setattr(t, k, v)
    assert t.record_sc is True
    assert t.video_qn == 400


# 关心用户标识

def test_validate_cared_key_digits_and_hex():
    """纯数字 UID 与 16 位十六进制通过（统一小写），其余抛 ValueError。"""
    assert validate_cared_key(" 12345678 ") == "12345678"
    assert validate_cared_key("0123456789ABCDEF") == "0123456789abcdef"
    with pytest.raises(ValueError):
        validate_cared_key("abc")
    with pytest.raises(ValueError):
        validate_cared_key("")
    with pytest.raises(ValueError):
        validate_cared_key("0123456789abcdef0")  # 17 位


# 战报文字入格

@pytest.mark.tc("TC-RPT-I04")
def test_fit_font_shrinks_into_box():
    """超宽文本逐号缩小直到宽度入格；足够短的文本保持起始字号。"""
    fonts = rpt.FontResolver(ReportTheme())
    draw = ImageDraw.Draw(Image.new("RGB", (400, 80)))

    short = "1,234"
    font, size = rpt._fit_font(draw, short, fonts, 20, 500)
    assert size == 20
    assert draw.textlength(short, font=font) <= 500

    long_text = "W" * 12
    w_start = draw.textlength(long_text, font=fonts.get(20))
    w_min = draw.textlength(long_text, font=fonts.get(4))
    if w_min < w_start:  # 字体随字号缩放，才能验证「缩小后入格」
        max_w = w_start - 1
        font2, size2 = rpt._fit_font(draw, long_text, fonts, 20, max_w,
                                     min_size=4)
        assert 4 <= size2 < 20
        assert draw.textlength(long_text, font=font2) <= max_w
    else:  # 极端兜底：位图字体不随字号缩放，只能一路缩到下限
        font2, size2 = rpt._fit_font(draw, long_text, fonts, 20, 1, min_size=4)
        assert size2 == 4


# 高能检测

def _write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False)
                              for r in rows) + "\n", encoding="utf-8")


def _dm(ts, i):
    return {"_type": "danmaku", "ts": ts, "uid_anon": f"{i:016x}",
            "text": f"弹幕{i}", "uname_anon": "张***"}


def _meta(end_ts=T0 + 1800.0):
    return {"base": "live_20260101_1200", "start_ts": T0, "end_ts": end_ts,
            "segments": [{"file": "seg.flv", "start_ts": T0,
                          "end_ts": end_ts, "discarded": False}]}


def test_detect_highlights_buckets_and_windows(tmp_path):
    """两个相隔 10 分钟的密集桶各成一个窗口，时间轴按 60s 对齐分桶。"""
    jl = tmp_path / "live.jsonl"
    rows = ([_dm(T0 + i, i) for i in range(12)]
            + [_dm(T0 + 600 + j, 100 + j) for j in range(12)])
    _write_jsonl(jl, rows)
    res = hl.detect_highlights(jl, _meta(), 60, 8)
    assert len(res["windows"]) == 2
    assert all(w["danmaku"] == 12 for w in res["windows"])
    ts_list = [t["ts"] for t in res["timeline"]]
    assert all(t % 60 == 0 for t in ts_list)
    assert T0 in ts_list and T0 + 600 in ts_list


@pytest.mark.tc("TC-HL-I02")
def test_detect_highlights_suppresses_near_buckets(tmp_path):
    """相邻桶内的次高能窗口被 120s 互斥抑制，仅保留最强的一个。"""
    jl = tmp_path / "live.jsonl"
    rows = ([_dm(T0 + i, i) for i in range(20)]
            + [_dm(T0 + 60 + j, 100 + j) for j in range(15)])
    _write_jsonl(jl, rows)
    res = hl.detect_highlights(jl, _meta(), 60, 8)
    assert len(res["windows"]) == 1
    assert res["windows"][0]["danmaku"] == 20


@pytest.mark.tc("TC-HL-I02")
def test_detect_highlights_merges_adjacent_picks(tmp_path):
    """间隔恰为抑制边界（3 桶）的两个选中桶合并为一段，统计求和。"""
    jl = tmp_path / "live.jsonl"
    rows = ([_dm(T0 + i, i) for i in range(12)]
            + [_dm(T0 + 180 + k, 100 + k) for k in range(12)])
    _write_jsonl(jl, rows)
    res = hl.detect_highlights(jl, _meta(end_ts=T0 + 600), 60, 8)
    assert len(res["windows"]) == 1
    assert res["windows"][0]["danmaku"] == 24
    assert res["windows"][0]["duration_sec"] == 240


@pytest.mark.tc("TC-HL-I03")
def test_detect_highlights_signal_tags(tmp_path):
    """SC 窗口带「SC连击」标签，人气飙升窗口带「人气飙升」标签。"""
    jl = tmp_path / "live.jsonl"
    rows = [_dm(T0 + i, i) for i in range(12)]
    rows.append({"_type": "super_chat", "ts": T0 + 600, "text": "打钱",
                 "price_rmb": 500, "uname_anon": "李***"})
    rows.append({"_type": "popularity", "ts": T0 + 1200, "popularity": 100})
    rows.append({"_type": "popularity", "ts": T0 + 1210, "popularity": 900})
    rows += [_dm(T0 + 1200 + j, 200 + j) for j in range(12)]
    _write_jsonl(jl, rows)
    res = hl.detect_highlights(jl, _meta(), 60, 8)
    by_ts = {w["start_ts"]: w for w in res["windows"]}
    assert "SC连击" in by_ts[T0 + 600]["tags"]
    assert "人气飙升" in by_ts[T0 + 1200]["tags"]


def test_detect_highlights_empty_note(tmp_path):
    """时间窗内无弹幕 / SC 数据时返回空窗口与中文 note。"""
    jl = tmp_path / "live.jsonl"
    _write_jsonl(jl, [{"_type": "popularity", "ts": T0 + 10, "popularity": 50}])
    res = hl.detect_highlights(jl, _meta(), 60, 8)
    assert res["windows"] == []
    assert res["note"]


def test_detect_highlights_missing_jsonl_raises(tmp_path):
    """jsonl 文件不存在时抛 FileNotFoundError（供 API 层转 404）。"""
    with pytest.raises(FileNotFoundError):
        hl.detect_highlights(tmp_path / "nope.jsonl", _meta(), 60, 8)


def test_detect_highlights_requires_start_ts(tmp_path):
    """meta 缺 start_ts 时抛 ValueError。"""
    jl = tmp_path / "live.jsonl"
    _write_jsonl(jl, [_dm(T0 + i, i) for i in range(12)])
    with pytest.raises(ValueError):
        hl.detect_highlights(jl, {"base": "x", "segments": []}, 60, 8)


# 文本脱敏与匿名化

def test_sanitize_text_replaces_sensitive():
    """链接 / @提及 / QQ / UID / 手机号被替换为占位标记。"""
    assert filters.sanitize_text("看 https://ex.com/a 哦") == "看 【链接】 哦"
    assert filters.sanitize_text("你好@张三 在吗") == "你好@【用户】 在吗"
    assert filters.sanitize_text("qq号1234567") == "【QQ号】"
    assert filters.sanitize_text("uid:123456") == "【UID】"
    assert filters.sanitize_text("电话13812345678") == "电话【手机号】"


def test_is_pure_emoticon():
    """剥除 [表情] 后仅剩空白的才是纯表情弹幕。"""
    assert filters.is_pure_emoticon("[大笑]") is True
    assert filters.is_pure_emoticon("[大笑][微笑]") is True
    assert filters.is_pure_emoticon("你好[大笑]") is False
    assert filters.is_pure_emoticon("") is False


def test_anon_id_stable_and_unique():
    """同一 uid 匿名值稳定；不同 uid 不同；结果为 16 位小写十六进制。"""
    a = filters.anon_id(1001, "salt")
    assert a == filters.anon_id(1001, "salt")
    assert a != filters.anon_id(1002, "salt")
    assert len(a) == 16
    assert all(c in "0123456789abcdef" for c in a)


def test_anon_name_masks():
    """用户名掩码保留首字风格、去识别性。"""
    assert filters.anon_name("张三丰") == "张***"
    assert filters.anon_name("A") == "A***"
    assert filters.anon_name("") == ""


def test_record_user_key_prefers_uid():
    """身份键优先取 uid；uid 缺失退回掩码用户名；两者皆空返回空串。"""
    assert filters.record_user_key({"uid_anon": "abc"}) == "abc"
    assert filters.record_user_key({"uname_anon": "张三"}) == "名:张三"
    assert filters.record_user_key({}) == ""


# 关注列表全量搜索

def _follow_items():
    return [
        {"room_id": 101, "uname": "心宜", "title": "晚间杂谈", "live_status": 1},
        {"room_id": 202, "uname": "云紫Sama", "title": "明日方舟", "live_status": 0},
        {"room_id": 303, "uname": "-梓貓-", "title": "", "live_status": 2},
    ]


def test_follow_search_original_and_room():
    """原文子串：主播名、房间号、标题均可命中，未命中的不返回。"""
    from recorder import following as f
    items = _follow_items()
    idx = f.build_search_index(items)
    assert [i["room_id"] for i in f.search_followings(items, idx, "心宜")] == [101]
    assert [i["room_id"] for i in f.search_followings(items, idx, "202")] == [202]
    assert [i["room_id"] for i in f.search_followings(items, idx, "方舟")] == [202]


def test_follow_search_pinyin_and_initials():
    """全拼 xinyi、首字母 xy、大小写混合均命中「心宜」。"""
    from recorder import following as f
    items = _follow_items()
    idx = f.build_search_index(items)
    for q in ("xinyi", "XY", "XinYi"):
        assert [i["room_id"] for i in f.search_followings(items, idx, q)] == [101]


def test_follow_search_fuzzy_subsequence_and_multi_token():
    """漏字母的拼音（xnyi）按近似匹配命中；空格分词需同时命中。"""
    from recorder import following as f
    items = _follow_items()
    idx = f.build_search_index(items)
    assert [i["room_id"] for i in f.search_followings(items, idx, "xnyi")] == [101]
    assert [i["room_id"] for i in f.search_followings(items, idx, "xin yi")] == [101]
    assert f.search_followings(items, idx, "xin fangzhou") == []


def test_follow_search_fuzzy_does_not_cross_long_pinyin():
    """完整拼音不应在无关主播的长拼音里跨很远距离凑成匹配。"""
    from recorder import following as f
    items = [{"room_id": 404, "uname": "稀飯姬Kayuki",
              "title": "", "live_status": 0}]
    idx = f.build_search_index(items)
    assert f.search_followings(items, idx, "xinyi") == []


def test_follow_search_special_chars_safe():
    """百分号、下划线等按普通字符处理，不报错也不误匹配。"""
    from recorder import following as f
    items = _follow_items()
    idx = f.build_search_index(items)
    for q in ("%", "_", "+", "  "):
        assert f.search_followings(items, idx, q) == []


def test_follow_search_without_pypinyin_degrades(monkeypatch):
    """拼音库缺失时退化为原文匹配，不抛异常。"""
    from recorder import following as f
    items = _follow_items()
    monkeypatch.setattr(f, "lazy_pinyin", None)
    idx = f.build_search_index(items)
    assert [i["room_id"] for i in f.search_followings(items, idx, "心宜")] == [101]
    assert f.search_followings(items, idx, "xinyi") == []


def test_fetch_all_followed_merges_pages(monkeypatch):
    """全量抓取按页序合并、按 room_id 去重；每页失败整体报错不返回残缺列表。"""
    from recorder import following as f

    calls = []

    def fake_page(client, page):
        calls.append(page)
        data = {
            1: [{"room_id": 1, "uname": "甲", "title": "", "live_status": 1}],
            2: [{"room_id": 2, "uname": "乙", "title": "", "live_status": 0},
                {"room_id": 1, "uname": "甲", "title": "", "live_status": 1}],
            3: [{"room_id": 3, "uname": "丙", "title": "", "live_status": 0}],
        }
        return {"items": data[page], "page": page, "page_size": 20,
                "total": 3, "total_page": 3, "live_count": 0}

    monkeypatch.setattr(f, "_request_page", fake_page)
    monkeypatch.setattr(f.P, "init_risk_cookies", lambda client: None)
    out = f.fetch_all_followed("FAKE", max_workers=2)
    assert [i["room_id"] for i in out["items"]] == [1, 2, 3]
    assert out["total"] == 3 and out["total_page"] == 3
    assert sorted(calls) == [1, 2, 3]

    def bad_page(client, page):
        if page == 2:
            raise f.FollowingError("第 2 页请求失败：boom")
        return {"items": [], "page": page, "page_size": 20,
                "total": 2, "total_page": 2, "live_count": 0}

    monkeypatch.setattr(f, "_request_page", bad_page)
    with pytest.raises(f.FollowingError, match="全量抓取失败"):
        f.fetch_all_followed("FAKE", max_workers=2)


# 粉丝牌等级分布

def _medal_jsonl(path):
    rows = [{"_type": "session_header", "vup": "甲", "room_id": 1}]
    for i, lv in enumerate((3, 12, 12, 25, 33, 40, 60)):
        rows.append({"_type": "danmaku", "text": f"弹幕{i}",
                     "uid_anon": f"u{i % 3}", "uname_anon": f"用户{i % 3}",
                     "ts": T0 + i, "medal": {"name": "观众团", "level": lv}})
    rows.append({"_type": "danmaku", "text": "无牌", "uid_anon": "u9",
                 "uname_anon": "路人", "ts": T0 + 10})
    rows.append({"_type": "danmaku", "text": "坏等级", "uid_anon": "u10",
                 "uname_anon": "路人二", "ts": T0 + 11,
                 "medal": {"name": "观众团", "level": None}})
    _write_jsonl(path, rows)


def test_medal_level_label_buckets():
    """等级按十级一档；Lv.40 起并入末档，非法值返回 None。"""
    assert ana.medal_level_label(1) == "Lv.1-9"
    assert ana.medal_level_label(9) == "Lv.1-9"
    assert ana.medal_level_label(10) == "Lv.10-19"
    assert ana.medal_level_label(39) == "Lv.30-39"
    assert ana.medal_level_label(40) == "Lv.40+"
    assert ana.medal_level_label(60) == "Lv.40+"
    assert ana.medal_level_label(0) is None
    assert ana.medal_level_label(-3) is None
    assert ana.medal_level_label(None) is None
    assert ana.medal_level_label("x") is None


def test_summarize_medal_levels(tmp_path):
    """战报聚合：分档条数 / 人数、戴牌率，等级缺失只进分子不进档位。"""
    jl = tmp_path / "live.jsonl"
    _medal_jsonl(jl)
    s = rpt.summarize_file(jl)
    levels = {it["label"]: it for it in s["medal_levels"]}
    assert [it["label"] for it in s["medal_levels"]] == \
        ["Lv.1-9", "Lv.10-19", "Lv.20-29", "Lv.30-39", "Lv.40+"]
    assert [it["messages"] for it in s["medal_levels"]] == [1, 2, 1, 1, 2]
    assert levels["Lv.10-19"]["users"] == 2
    assert s["danmaku"] == 9 and s["medal_badged"] == 8
    assert s["medal_rate"] == round(8 * 100 / 9, 1)
    assert "top_medals" not in s


def test_analyze_medal_levels(tmp_path):
    """数据分析聚合与战报同口径，并替换掉旧的牌子名排行字段。"""
    jl = tmp_path / "live.jsonl"
    _medal_jsonl(jl)
    d = ana.analyze_files([jl])
    assert [it["messages"] for it in d["medal_levels"]] == [1, 2, 1, 1, 2]
    assert d["medal_badged"] == 8
    assert d["medal_rate"] == round(8 * 100 / 9, 1)
    assert "top_medals" not in d
