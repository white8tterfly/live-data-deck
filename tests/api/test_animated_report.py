"""动态战报：独立主题、真实数据 HTML、自动生成与目录接口。"""
from __future__ import annotations

import asyncio
import json

from recorder import manager as manager_mod
from recorder import report as report_mod
from recorder.models import RoomRuntime


def test_animated_theme_is_independent(client, manager):
    """动态主题的增改复位不影响静态主题，两个 JSON 文件分开落盘。"""
    static_before = client.get("/api/report-theme").json()["theme"]
    response = client.put("/api/animated-report-theme", json={
        "primary": "#123456", "duration": 18, "fps": 24,
        "card_danmaku": False, "show_top_sc": False,
    })
    assert response.status_code == 200
    assert response.json()["theme"]["primary"] == "#123456"
    assert response.json()["theme"]["duration"] == 18
    assert response.json()["theme"]["fps"] == 24
    assert response.json()["theme"]["card_danmaku"] is False

    assert client.get("/api/report-theme").json()["theme"] == static_before
    assert manager.theme_store.theme.primary == static_before["primary"]
    assert manager.animated_theme_store.theme.primary == "#123456"

    reset = client.delete("/api/animated-report-theme")
    assert reset.status_code == 200
    assert reset.json()["theme"]["primary"] == "#FB7299"
    assert client.get("/api/report-theme").json()["theme"] == static_before


def test_animated_theme_rejects_invalid_values(client):
    """颜色、时长、帧率和字体沿用静态校验并增加动态参数范围。"""
    assert client.put("/api/animated-report-theme",
                      json={"primary": "red"}).status_code == 400
    assert client.put("/api/animated-report-theme",
                      json={"duration": 3}).status_code == 400
    assert client.put("/api/animated-report-theme",
                      json={"duration": "abc"}).status_code == 400
    assert client.put("/api/animated-report-theme",
                      json={"fps": 60}).status_code == 400
    assert client.put("/api/animated-report-theme",
                      json={"font_regular": "Z:/missing.ttf"}).status_code == 400


def test_animated_preview_uses_unsaved_theme(client):
    """样例预览直接使用请求体，不落盘；输出内嵌数据与动态参数。"""
    response = client.post("/api/animated-report-theme/preview", json={
        "primary": "#ABCDEF", "duration": 12, "fps": 24,
        "orientation": "landscape", "width": 1920,
    })
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    assert "#ABCDEF" in html
    assert '"duration":12.0' in html
    assert '"fps":24' in html
    assert "LDDReport" in html
    assert client.get("/api/animated-report-theme").json()["theme"]["primary"] != "#ABCDEF"


def test_real_animated_report_contains_full_summary(client, sample_jsonl, monkeypatch):
    """真实场次接口保留完整曲线 / 榜单，并安全转义弹幕中的脚本闭合标签。"""
    monkeypatch.setattr(report_mod, "enrich_online", lambda s, sess="": s)
    summary = report_mod.summarize_file(sample_jsonl["path"])
    body = dict(sample_jsonl, path=str(sample_jsonl["path"]))
    response = client.post("/api/report/animated", json=body)
    assert response.status_code == 200
    html = response.text
    assert f'"room_id":{summary["room_id"]}' in html
    assert '"aud_series":[' in html
    assert '"rev_series":[' in html
    assert '"top_texts":[' in html
    assert '"medal_levels":[' in html
    assert "直播数据舱" in html
    # OFL 许可正文可以含官方网址；这里检查的是不会发起请求的远程资源引用。
    assert 'src="https://' not in html
    assert "src:url('https://" not in html
    assert "@import" not in html
    with_meta = client.post("/api/report/animated?with_meta=1", json=body)
    assert with_meta.status_code == 200
    assert with_meta.json()["meta"]["anchor"] == "主播甲"
    assert with_meta.json()["html"] == html
    tab_url = with_meta.json()["tab_url"]
    opened = client.get(tab_url)
    assert opened.status_code == 200
    assert opened.text == html
    assert client.get("/animated-report-view.html?token=missing").status_code == 404


def test_cover_failure_leaves_no_remote_url(monkeypatch):
    """封面下载失败只使用本地占位数据，不保留会发起外网请求的原始地址。"""
    from recorder.animated_report import render_html
    from recorder.theme import ReportTheme

    monkeypatch.setattr("recorder.report._download_cover",
                        lambda url: (_ for _ in ()).throw(OSError("cover offline")))
    html = render_html({
        "title": "封面失败", "cover_url": "https://covers.example.test/a.jpg",
        "top_texts": [], "top_sc": [], "medal_levels": [],
    }, ReportTheme()).decode("utf-8")
    assert "https://covers.example.test" not in html
    assert "cover_data" in html


def test_animated_report_rejects_path_outside_root(client, tmp_path):
    """动态接口与静态接口共用文件白名单和目录穿越校验。"""
    outside = tmp_path / "outside.jsonl"
    outside.write_text("{}\n", encoding="utf-8")
    response = client.post("/api/report/animated",
                           json={"kind": "records", "path": str(outside)})
    assert response.status_code in (400, 403, 404)


def test_animated_open_folder_uses_server_setting(client, manager, os_side_effects,
                                                  tmp_path):
    """目录打开接口不接受前端路径，并自动创建动态战报目录。"""
    target = tmp_path / "animated-output"
    manager.settings.animated_report_dir = str(target)
    response = client.post("/api/report/animated/open-folder")
    assert response.status_code == 200
    assert target.is_dir()
    assert os_side_effects["reveal"] == target.resolve()


def test_settings_animated_roundtrip(client, tmp_path):
    """动态开关、目录和脚本跟随统一设置保存，重启式重载不丢字段。"""
    out = tmp_path / "animated reports"
    response = client.put("/api/settings", json={
        "auto_animated_report": True,
        "animated_report_dir": f'  "{out}"  ',
        "animated_report_hook_cmd": 'python hook.py --html "{html}"',
    })
    assert response.status_code == 200
    settings = response.json()
    assert settings["auto_animated_report"] is True
    assert settings["animated_report_dir"] == str(out)
    assert settings["animated_report_hook_cmd"] == 'python hook.py --html "{html}"'
    from pathlib import Path
    assert Path(settings["animated_report_dir_effective"]) == out

    from recorder.config import SettingsStore
    reloaded = SettingsStore().settings
    assert reloaded.auto_animated_report is True
    assert reloaded.animated_report_dir == str(out)
    assert reloaded.animated_report_hook_cmd == 'python hook.py --html "{html}"'


def test_settings_reject_animated_dir_file(client, tmp_path):
    """动态目录指向文件时与静态目录一样返回 400。"""
    bad = tmp_path / "file.txt"
    bad.write_text("x", encoding="utf-8")
    response = client.put("/api/settings", json={"animated_report_dir": str(bad)})
    assert response.status_code == 400


def test_auto_animated_report_generates_html(manager, tmp_path, monkeypatch):
    """下播后台任务生成可离线播放 HTML，并替换独立脚本中的 {html} 与兼容 {png}。"""
    monkeypatch.setattr(manager_mod, "AUTO_REPORT_SETTLE_SEC", 0)
    monkeypatch.setattr(report_mod, "enrich_online", lambda s, sess="": s)
    src_dir = manager.settings.records_dir / "主播甲"
    src_dir.mkdir(parents=True, exist_ok=True)
    src = src_dir / "live_20260101.jsonl"
    rows = [
        {"_type": "session_header", "room_id": 1, "vup": "主播甲",
         "title": "动态自动生成", "collected_at": "2026-01-01T00:00:00+00:00"},
        {"_type": "danmaku", "text": "测试", "uid_anon": "a",
         "uname_anon": "观众", "ts": 1735660800.0},
    ]
    src.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows),
                   encoding="utf-8")

    out_dir = tmp_path / "animated"
    manager.settings.animated_report_dir = str(out_dir)
    hook_log = tmp_path / "hook.json"
    manager.settings.animated_report_hook_cmd = (
        f'python -c "import json,sys;open(r\'{hook_log}\',\'w\',encoding=\'utf-8\')'
        f'.write(json.dumps(sys.argv[1:],ensure_ascii=False))" '
        '"{html}" "{png}"'
    )
    rt = RoomRuntime(room_id=1, vup="主播甲")
    asyncio.run(manager._generate_auto_animated_report(rt, src.name))

    files = list(out_dir.glob("*.html"))
    assert len(files) == 1
    html = files[0].read_text(encoding="utf-8")
    assert "动态自动生成" in html
    args = json.loads(hook_log.read_text(encoding="utf-8"))
    assert args == [str(files[0].resolve()), str(files[0].resolve())]


def test_empty_summary_renders_without_external_resources():
    """空场次也能生成播放器；隐藏项与排序写入内嵌主题，由播放器跳过对应幕。"""
    from recorder.animated_report import render_html
    from recorder.theme import ReportTheme

    summary = {
        "title": "", "anchor": "", "vup": "", "room_id": 0,
        "danmaku": 0, "users": 0, "sc_count": 0, "sc_amount": 0,
        "gift_count": 0, "gift_amount": 0, "revenue": 0,
        "aud_series": [], "rev_series": [], "dm_bars": [],
        "top_texts": [], "top_sc": [], "medal_levels": [],
        "span_sec": 0, "date": "",
    }
    theme = ReportTheme(show_cards=False, show_top_sc=False,
                        sections=["ranklists", "summary", "cards", "aud",
                                  "revenue", "dm"])
    html = render_html(summary, theme, embed_cover=False).decode("utf-8")
    assert '"show_cards":false' in html
    assert '"show_top_sc":false' in html
    assert '"sections":["ranklists","summary","cards","aud","revenue","dm"]' in html
    assert "__REPORT_JSON__" not in html
    assert "__FONT_CSS__" not in html


def test_placeholder_text_in_danmaku_is_not_replaced():
    """用户文本里的模板标记不能在第二次 replace 时被当成占位符。"""
    from recorder.animated_report import render_html
    from recorder.theme import ReportTheme

    html = render_html({"title": "__FONT_CSS__ __REPORT_JSON__",
                        "top_texts": [], "top_sc": [], "medal_levels": []},
                       ReportTheme(), embed_cover=False).decode("utf-8")
    assert "__FONT_CSS__ __REPORT_JSON__" in html
    assert "__REPORT_JSON__" not in html.replace(
        "__FONT_CSS__ __REPORT_JSON__", "")


def test_report_script_closes_are_escaped():
    """弹幕标题即使包含 </script>，也不能提前结束内嵌数据脚本。"""
    from recorder.animated_report import _safe_json

    encoded = _safe_json({"title": "</script><script>alert(1)</script>"})
    assert "</script>" not in encoded
    assert "\\u003c/script\\u003e" in encoded


def test_auto_animated_failure_does_not_raise_or_block_static(manager, tmp_path,
                                                               monkeypatch):
    """动态渲染失败只记录日志；静态任务仍由独立调度执行。"""
    src_dir = manager.settings.records_dir / "主播甲"
    src_dir.mkdir(parents=True)
    src = src_dir / "live_bad.jsonl"
    src.write_text("{}\n", encoding="utf-8")
    manager.settings.animated_report_dir = str(tmp_path / "animated")
    monkeypatch.setattr(manager_mod, "AUTO_REPORT_SETTLE_SEC", 0)

    def broken_render(summary, theme, **kwargs):
        raise RuntimeError("模拟动态渲染失败")

    import recorder.animated_report as animated_mod
    monkeypatch.setattr(animated_mod, "render_html", broken_render)
    rt = RoomRuntime(room_id=1, vup="主播甲")
    asyncio.run(manager._generate_auto_animated_report(rt, src.name))
    assert any("动态战报生成失败" in rec["msg"] for rec in manager.bus.log_buffer)

    calls = []

    async def fake_static(rt, fname):
        calls.append("static")

    async def fake_animated(rt, fname):
        calls.append("animated")

    monkeypatch.setattr(manager, "_generate_auto_report", fake_static)
    monkeypatch.setattr(manager, "_generate_auto_animated_report", fake_animated)
    manager.settings.auto_report = True
    manager.settings.auto_animated_report = True

    async def schedule_both():
        manager._schedule_auto_report(rt, src.name)
        await asyncio.sleep(0)

    asyncio.run(schedule_both())
    assert set(calls) == {"static", "animated"}


def test_auto_animated_unwritable_dir_is_logged(manager, tmp_path, monkeypatch):
    """目录创建失败向日志记录，不向录制收尾协程抛异常。"""
    src_dir = manager.settings.records_dir / "主播甲"
    src_dir.mkdir(parents=True)
    src = src_dir / "live_unwritable.jsonl"
    src.write_text("{}\n", encoding="utf-8")
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    manager.settings.animated_report_dir = str(blocker / "out")
    monkeypatch.setattr(manager_mod, "AUTO_REPORT_SETTLE_SEC", 0)
    rt = RoomRuntime(room_id=1, vup="主播甲")
    asyncio.run(manager._generate_auto_animated_report(rt, src.name))
    assert any("动态战报生成失败" in rec["msg"] for rec in manager.bus.log_buffer)


def test_schedule_animated_only(manager, monkeypatch):
    """只开动态开关时只调度动态任务；两个都开时互不替代。"""
    calls = []

    async def fake_static(rt, fname):
        calls.append("static")

    async def fake_animated(rt, fname):
        calls.append("animated")

    monkeypatch.setattr(manager, "_generate_auto_report", fake_static)
    monkeypatch.setattr(manager, "_generate_auto_animated_report", fake_animated)
    manager.settings.auto_report = False
    manager.settings.auto_animated_report = True
    async def run():
        manager._schedule_auto_report(RoomRuntime(room_id=1, vup="主播甲"), "a.jsonl")
        await asyncio.sleep(0)

    asyncio.run(run())
    assert calls == ["animated"]


def test_static_and_animated_hooks_use_their_own_templates(manager, tmp_path):
    """两种产物同时存在时分别选择自己的脚本，{html} 不会误用于静态命令。"""
    static_artifact = tmp_path / "static report.png"
    animated_artifact = tmp_path / "animated report.html"
    static_artifact.write_bytes(b"png")
    animated_artifact.write_bytes(b"html")
    manager.settings.report_hook_cmd = 'static-tool "{png}"'
    manager.settings.animated_report_hook_cmd = 'animated-tool "{html}"'
    seen = []

    def fake_subprocess(cmd, **kwargs):
        seen.append(cmd)

        class Proc:
            returncode = 0
            stdout = b""
            stderr = b""

        return Proc()

    async def run():
        import asyncio as aio
        original_to_thread = aio.to_thread

        async def to_thread(func, *args, **kwargs):
            if func is manager_mod.subprocess.run:
                return fake_subprocess(*args, **kwargs)
            return await original_to_thread(func, *args, **kwargs)

        manager_mod.asyncio.to_thread = to_thread
        try:
            rt = RoomRuntime(room_id=1, vup="主播甲")
            await manager._run_report_hook(rt, static_artifact)
            await manager._run_report_hook(rt, animated_artifact, animated=True)
        finally:
            manager_mod.asyncio.to_thread = original_to_thread

    asyncio.run(run())
    assert seen == [
        f'static-tool "{static_artifact.resolve()}"',
        f'animated-tool "{animated_artifact.resolve()}"',
    ]
