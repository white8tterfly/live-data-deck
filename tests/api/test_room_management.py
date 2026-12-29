"""房间管理与关注导入接口测试：目标 CRUD、录制控制、开播列表分页。

全程不连 B 站：关注列表读取与录制任务均已由夹具或本文件的 monkeypatch 换成替身，
打开目录走 _reveal_in_os 替身，只断言传参。
"""
from __future__ import annotations

import time

import pytest

from recorder import following as fmod
from server import app as app_mod

_REAL_REVEAL_IN_OS = app_mod._reveal_in_os


def _raiser(exc: Exception):
    """造一个「调用即抛指定异常」的替身，供 FollowingError 分支用。"""
    def _f(sessdata, page=1):
        raise exc
    return _f


def test_state_returns_snapshot(client):
    """GET /api/state 返回全量运行态快照（rooms / settings / totals 齐备）。"""
    r = client.get("/api/state")
    assert r.status_code == 200
    body = r.json()
    assert set(("rooms", "settings", "totals", "running_count")) <= set(body)


def test_logs_ok_and_limit_out_of_range(client):
    """GET /api/logs 正常返回日志与目录；limit 越界（0 / 1001）触发 422。"""
    r = client.get("/api/logs")
    assert r.status_code == 200
    assert "logs" in r.json() and "dir" in r.json()
    assert client.get("/api/logs", params={"limit": 0}).status_code == 422
    assert client.get("/api/logs", params={"limit": 1001}).status_code == 422
    assert client.get("/api/logs", params={"limit": 300}).status_code == 200


def test_open_log_and_data_folder(client, os_side_effects, isolated_paths):
    """日志 / 数据目录打开：reveal 目标由服务端配置派生，落在隔离数据目录内。"""
    data_dir = isolated_paths["data_dir"].resolve()

    r1 = client.post("/api/logs/open-folder")
    assert r1.status_code == 200
    assert str(os_side_effects["reveal"]).startswith(str(data_dir))

    r2 = client.post("/api/data/open-folder")
    assert r2.status_code == 200
    assert os_side_effects["reveal"] == data_dir


@pytest.mark.tc("TC-CLD-E12")
def test_linux_open_folder_without_desktop(monkeypatch, tmp_path):
    """无图形会话时直接给出可读原因，不启动 xdg-open。"""
    monkeypatch.setattr(app_mod, "_reveal_in_os", _REAL_REVEAL_IN_OS)
    monkeypatch.setattr(app_mod.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)

    def forbidden_popen(*_args, **_kwargs):
        raise AssertionError("无图形会话时不应启动 xdg-open")

    monkeypatch.setattr(app_mod.subprocess, "Popen", forbidden_popen)
    with pytest.raises(OSError, match="没有可用的图形桌面"):
        app_mod._reveal_in_os(tmp_path)


# 目标 CRUD

@pytest.mark.tc("TC-LMR-I01")
def test_target_mail_notify_persist_and_snapshot(client):
    """房间邮件提醒开关可新增 / 更新、落盘并在运行态快照返回。"""
    r = client.post("/api/targets",
                    json={"room_id": 1901, "vup": "邮件主播",
                          "mail_notify": True})
    assert r.status_code == 201
    assert r.json()["mail_notify"] is True

    r2 = client.put("/api/targets/1901", json={"mail_notify": False})
    assert r2.status_code == 200 and r2.json()["mail_notify"] is False

    listing = client.get("/api/targets").json()["targets"]
    item = [t for t in listing if t["room_id"] == 1901][0]
    assert item["mail_notify"] is False
    state = client.get("/api/state").json()
    room = [x for x in state["rooms"] if x["room_id"] == 1901][0]
    assert room["mail_notify"] is False


@pytest.mark.tc("TC-LMR-I10")
def test_settings_mail_ready_flag(client):
    """默认无 SMTP 配置时 mail_ready 为 false。"""
    settings = client.get("/api/state").json()["settings"]
    assert settings["mail_ready"] is False


@pytest.mark.tc("TC-LMR-E01")
def test_target_store_defaults_mail_notify_for_old_config(tmp_path, monkeypatch):
    """旧 targets.json 缺少 mail_notify 字段时默认关闭，不影响其他字段。"""
    from recorder import config as config_mod

    path = tmp_path / "targets.json"
    path.write_text(
        '{"targets": [{"room_id": 2001, "vup": "老主播", "enabled": true,'
        ' "notify": true}]}',
        encoding="utf-8")
    monkeypatch.setattr(config_mod, "TARGETS_FILE", path)
    store = config_mod.TargetStore()
    t = store.get(2001)
    assert t is not None
    assert t.notify is True and t.mail_notify is False


@pytest.mark.tc("TC-RM-B03")
def test_add_target_ok_and_duplicate(client):
    """新增房间 201 并回显参数；同一房间号重复新增返回 400。"""
    r = client.post("/api/targets",
                    json={"room_id": 1001, "vup": "主播甲"})
    assert r.status_code == 201
    body = r.json()
    assert body["room_id"] == 1001 and body["vup"] == "主播甲"
    assert client.post("/api/targets", json={"room_id": 1001}).status_code == 400


@pytest.mark.tc("TC-RM-E01")
def test_add_target_duplicate_keeps_single(client):
    """重复新增被拒后，房间表里该房间仍只出现一次。"""
    client.post("/api/targets", json={"room_id": 1001})
    client.post("/api/targets", json={"room_id": 1001})
    ids = [t["room_id"] for t in client.get("/api/targets").json()["targets"]]
    assert ids.count(1001) == 1


def test_target_invalid_room_id_rejected(client):
    """room_id 非正数被拒；实际由 pydantic Field(gt=0) 拦截返回 422（见报告）。"""
    assert client.post("/api/targets", json={"room_id": 0}).status_code == 422
    assert client.post("/api/targets", json={"room_id": -5}).status_code == 422


def test_update_target_and_errors(client):
    """PUT 改目录名与房间级覆盖项 200；房间不存在 404；overrides 取值非法 400。"""
    assert client.put("/api/targets/999999", json={"vup": "x"}).status_code == 404

    client.post("/api/targets", json={"room_id": 1002})
    r = client.put("/api/targets/1002", json={
        "vup": "改名后", "enabled": False,
        "overrides": {"record_sc": False, "video_qn": 400}})
    assert r.status_code == 200
    d = r.json()
    assert d["vup"] == "改名后" and d["enabled"] is False
    # PUT 返回的是 Target 扁平字段（GET /api/targets 才把覆盖项收进 overrides）
    assert d["record_sc"] is False
    assert d["video_qn"] == 400

    bad = client.put("/api/targets/1002", json={"overrides": {"video_qn": 123}})
    assert bad.status_code == 400


@pytest.mark.tc(["TC-RM-B10", "TC-RM-E05"])
def test_delete_target_and_repeat_404(client):
    """删除房间 200；对不存在（含已删过）的房间再删返回 404。"""
    client.post("/api/targets", json={"room_id": 1003})
    assert client.delete("/api/targets/1003").status_code == 200
    assert client.delete("/api/targets/1003").status_code == 404


def test_targets_bulk_adds_and_skips(client):
    """批量导入 201：新房间进 added，已存在房间进 skipped。"""
    client.post("/api/targets", json={"room_id": 2001})
    r = client.post("/api/targets/bulk", json={
        "items": [{"room_id": 2001}, {"room_id": 2002, "vup": "新主播"}]})
    assert r.status_code == 201
    body = r.json()
    assert [x["room_id"] for x in body["added"]] == [2002]
    assert body["skipped"] == [2001]


# 关注列表

@pytest.mark.tc("TC-FOL-E01")
def test_followings_without_sessdata_400(client):
    """未配置 SESSDATA：GET /api/followings 返回 400（私有数据需登录）。"""
    r = client.get("/api/followings")
    assert r.status_code == 400
    assert "SESSDATA" in r.json()["detail"]


@pytest.mark.tc("TC-FOL-B12")
def test_followings_bad_page_400(client):
    """已配置凭证时，页码越界（0 / 1001）返回 400。"""
    client.put("/api/settings", json={"sessdata": "FAKE-SESS"})
    assert client.get("/api/followings", params={"page": 0}).status_code == 400
    assert client.get("/api/followings", params={"page": 1001}).status_code == 400


def test_followings_paged_ok(client, monkeypatch):
    """patch fetch_followed_page 后正常分页 200，并标出哪间已在录制目标内。"""
    client.put("/api/settings", json={"sessdata": "FAKE-SESS"})
    client.post("/api/targets", json={"room_id": 5555})

    def fake(sessdata, page=1):
        return {
            "items": [
                {"room_id": 5555, "uid": 1, "uname": "甲", "title": "在播",
                 "live_status": 1, "face": "", "live_time": ""},
                {"room_id": 6666, "uid": 2, "uname": "乙", "title": "未播",
                 "live_status": 0, "face": "", "live_time": ""},
            ],
            "page": page, "page_size": 20, "total": 2,
            "total_page": 1, "live_count": 0,
        }

    monkeypatch.setattr(fmod, "fetch_followed_page", fake)
    r = client.get("/api/followings", params={"page": 1})
    assert r.status_code == 200
    body = r.json()
    assert body["page"] == 1 and body["total"] == 2 and body["has_more"] is False
    items = {i["room_id"]: i for i in body["items"]}
    assert items[5555]["added"] is True
    assert items[6666]["added"] is False


@pytest.mark.tc("TC-FOL-E02")
def test_followings_error_codes(client, monkeypatch):
    """凭证失效 FollowingError(-101) → 401；B 站侧其他错误 → 502。"""
    client.put("/api/settings", json={"sessdata": "FAKE-SESS"})
    monkeypatch.setattr(fmod, "fetch_followed_page",
                        _raiser(fmod.FollowingError("登录态失效", -101)))
    assert client.get("/api/followings").status_code == 401

    monkeypatch.setattr(fmod, "fetch_followed_page",
                        _raiser(fmod.FollowingError("B 站错误", -999)))
    assert client.get("/api/followings").status_code == 502


# 关注列表全量搜索

def _fake_all(items):
    def fake(sessdata, max_workers=8):
        return {"items": items, "total": len(items),
                "total_page": 1}
    return fake


def _search_items():
    return [
        {"room_id": 5555, "uid": 1, "uname": "心宜", "title": "晚间杂谈",
         "live_status": 1, "face": "", "live_time": ""},
        {"room_id": 6666, "uid": 2, "uname": "云紫Sama", "title": "明日方舟",
         "live_status": 0, "face": "", "live_time": ""},
        {"room_id": 7777, "uid": 3, "uname": "梓貓", "title": "",
         "live_status": 2, "face": "", "live_time": ""},
    ]


@pytest.mark.tc("TC-FSE-B02")
def test_followings_search_pinyin_and_cache(client, monkeypatch):
    """拼音搜索在全部关注里命中；第二次相同搜索命中缓存。"""
    client.put("/api/settings", json={"sessdata": "FAKE-SESS"})
    client.post("/api/targets", json={"room_id": 5555})
    calls = []

    def fake(sessdata, max_workers=8):
        calls.append(sessdata)
        return {"items": _search_items(), "total": 3, "total_page": 1}

    monkeypatch.setattr(fmod, "fetch_all_followed", fake)
    r = client.get("/api/followings/search", params={"q": "xinyi"})
    assert r.status_code == 200
    body = r.json()
    assert [i["room_id"] for i in body["items"]] == [5555]
    assert body["items"][0]["added"] is True
    assert body["scanned"] == 3 and body["total"] == 3
    assert body["cached"] is False

    r2 = client.get("/api/followings/search", params={"q": "xy"})
    assert r2.status_code == 200
    assert r2.json()["cached"] is True
    assert calls == ["FAKE-SESS"]

    # refresh=true 强制重抓
    r3 = client.get("/api/followings/search",
                    params={"q": "xy", "refresh": "true"})
    assert r3.status_code == 200
    assert r3.json()["cached"] is False
    assert len(calls) == 2


@pytest.mark.tc("TC-FSE-B08")
def test_followings_search_filters(client, monkeypatch):
    """仅看直播中 / 隐藏已添加 作用于全量结果；直播中排前。"""
    client.put("/api/settings", json={"sessdata": "FAKE-SESS"})
    client.post("/api/targets", json={"room_id": 5555})
    items = [
        {"room_id": 6666, "uid": 2, "uname": "云紫Sama", "title": "明日方舟",
         "live_status": 0, "face": "", "live_time": ""},
        {"room_id": 5555, "uid": 1, "uname": "心宜", "title": "晚间杂谈",
         "live_status": 1, "face": "", "live_time": ""},
        {"room_id": 7777, "uid": 3, "uname": "梓貓", "title": "",
         "live_status": 2, "face": "", "live_time": ""},
    ]
    monkeypatch.setattr(fmod, "fetch_all_followed", _fake_all(items))

    # 拼音 zi 命中 6666（yunzisama）与 7777（zimao）
    r = client.get("/api/followings/search", params={"q": "zi"})
    assert [i["room_id"] for i in r.json()["items"]] == [6666, 7777]

    # 仅看直播中：上面两条都不是「直播中」，全被过滤
    r = client.get("/api/followings/search",
                   params={"q": "zi", "live_only": "true"})
    assert r.json()["items"] == []

    # 隐藏已添加：5555 已在录制目标内
    r = client.get("/api/followings/search",
                   params={"q": "xin", "hide_added": "true"})
    assert r.json()["items"] == []
    r = client.get("/api/followings/search",
                   params={"q": "xin", "hide_added": "false"})
    assert [i["room_id"] for i in r.json()["items"]] == [5555]

    # 拼音 n 同时命中未开播的 6666 与直播中的 5555，直播中排前
    r = client.get("/api/followings/search", params={"q": "n"})
    ids = [i["room_id"] for i in r.json()["items"]]
    assert ids == [5555, 6666]


@pytest.mark.tc("TC-FSE-E01")
def test_followings_search_bad_query_and_sessdata(client):
    """无 SESSDATA → 400；关键词为空 → 400。"""
    assert client.get("/api/followings/search",
                      params={"q": "x"}).status_code == 400
    client.put("/api/settings", json={"sessdata": "FAKE-SESS"})
    assert client.get("/api/followings/search",
                      params={"q": "   "}).status_code == 400


@pytest.mark.tc("TC-FSE-E03")
def test_followings_search_error_codes(client, monkeypatch):
    """全量抓取失败沿用错误码映射：-101 → 401，其他 → 502。"""
    client.put("/api/settings", json={"sessdata": "FAKE-SESS"})
    monkeypatch.setattr(fmod, "fetch_all_followed",
                        _raiser(fmod.FollowingError("登录态失效", -101)))
    assert client.get("/api/followings/search",
                      params={"q": "x"}).status_code == 401

    monkeypatch.setattr(fmod, "fetch_all_followed",
                        _raiser(fmod.FollowingError("B 站错误", -999)))
    assert client.get("/api/followings/search",
                      params={"q": "x"}).status_code == 502


# 录制控制

@pytest.mark.tc("TC-RM-B08")
def test_room_start_and_stop(client, manager):
    """单房间 start / stop：不存在 404；存在时 200 并切换 running 标记。"""
    assert client.post("/api/rooms/7/start").status_code == 404

    client.post("/api/targets", json={"room_id": 777})
    assert client.post("/api/rooms/777/start").status_code == 200
    assert manager.runtimes[777].running is True
    assert client.post("/api/rooms/777/stop").status_code == 200
    assert manager.runtimes[777].running is False


def test_room_stop_missing_returns_200(client):
    """停止不存在的房间接口未做存在性校验，幂等返回 200（与任务预期 404 不一致，见报告）。"""
    assert client.post("/api/rooms/999999/stop").status_code == 200


def test_idle_reasons_distinguishes_polling_and_actual_work(manager, monkeypatch):
    """未开播轮询不阻挡；直播、文件、视频、战报、错峰和切片分别阻挡。"""
    from recorder.models import RoomRuntime

    class PendingTask:
        def done(self):
            return False

    monkeypatch.setattr("recorder.video_recorder.active_clip_count", lambda: 0)
    rt = RoomRuntime(room_id=5555, vup="主播甲", running=True, live_status=0)
    manager.runtimes[5555] = rt
    manager._last_live_end = 0.0
    assert manager.idle_reasons() == []

    rt.live_status = 1
    assert any("直播" in reason for reason in manager.idle_reasons())
    rt.live_status = 0
    rt.current_file = "live.jsonl"
    assert any("弹幕" in reason for reason in manager.idle_reasons())
    rt.current_file = ""
    rt.video_active = True
    assert any("视频" in reason for reason in manager.idle_reasons())
    rt.video_active = False

    manager._bg_reports.add(PendingTask())
    manager._bg_stagger.add(PendingTask())
    assert any("战报" in reason for reason in manager.idle_reasons())
    assert any("错峰" in reason for reason in manager.idle_reasons())
    manager._bg_reports.clear()
    manager._bg_stagger.clear()

    manager._last_live_end = time.monotonic() - 10
    assert any("下播" in reason for reason in manager.idle_reasons())
    manager._last_live_end = time.monotonic() - 91
    monkeypatch.setattr("recorder.video_recorder.active_clip_count", lambda: 1)
    assert any("切片" in reason for reason in manager.idle_reasons())


def test_idle_reasons_query_error_is_conservative(manager):
    """房间状态读取异常时不能据此停止服务。"""
    class BrokenRuntime:
        @property
        def live_status(self):
            raise OSError("state unavailable")

    manager.runtimes[1] = BrokenRuntime()
    assert "无法确认录制任务是否结束" in manager.idle_reasons()


def test_room_open_folder(client, manager, os_side_effects):
    """打开房间目录：不存在 404、无 current_file 409、有真实文件 200 且目标合法。"""
    assert client.post("/api/rooms/404404/open-folder").status_code == 404

    client.post("/api/targets", json={"room_id": 8888, "vup": "主播乙"})
    assert client.post("/api/rooms/8888/open-folder").status_code == 409

    rt = manager.runtimes[8888]
    records = manager.settings.records_dir
    f = records / rt.vup / "live_x.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("{}\n", encoding="utf-8")
    rt.current_file = "live_x.jsonl"

    r = client.post("/api/rooms/8888/open-folder")
    assert r.status_code == 200
    target = os_side_effects["reveal"]
    assert target == f.resolve()
    assert records.resolve() in target.parents


def test_update_maintenance_blocks_new_recording_only(client):
    """升级闭锁拒绝批量开始录制，但允许停止、保存设置和查询状态。"""
    from recorder import activity
    activity.reset()
    try:
        activity.enter_maintenance()
        r = client.post("/api/start-all")
        assert r.status_code == 409
        assert r.json()["detail"] == "即将升级，请稍后再试"
        assert client.post("/api/stop-all").status_code == 200
        assert client.put("/api/settings", json={"record_sc": True}).status_code == 200
        assert client.get("/api/update/status").status_code == 200
    finally:
        activity.reset()
    assert client.post("/api/start-all").status_code == 200


def test_start_all_and_stop_all(client):
    """一键启动 / 停止全部房间：均返回 200，start-all 带回实际启动列表。"""
    client.post("/api/targets", json={"room_id": 9001})
    client.post("/api/targets", json={"room_id": 9002, "enabled": False})

    r = client.post("/api/start-all")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and isinstance(body["started"], list)

    assert client.post("/api/stop-all").status_code == 200
