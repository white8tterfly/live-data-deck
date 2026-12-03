"""战报字体的跨平台回退：平台候选、fontconfig 探测与查找顺序。

只测纯逻辑，不要求运行环境真装中文字体：需要真实字体时用替身记录调用路径。
"""
from __future__ import annotations

import pytest

from recorder import report as rpt
from recorder.theme import ReportTheme


@pytest.mark.tc("TC-LNX-I01")
def test_platform_candidates_by_platform(monkeypatch):
    """Windows 保持微软雅黑；Linux / macOS 给出各自常见中文字体。"""
    monkeypatch.setattr(rpt, "_fontconfig_cjk_files", lambda: ())
    win = rpt._platform_font_paths(False, "windows")
    assert win[0] == "C:/Windows/Fonts/msyh.ttc"
    assert rpt._platform_font_paths(True, "windows")[0] == "C:/Windows/Fonts/msyhbd.ttc"

    linux = rpt._platform_font_paths(False, "linux")
    assert any("NotoSansCJK" in p for p in linux)
    assert any("wqy" in p for p in linux)

    mac = rpt._platform_font_paths(False, "macos")
    assert any("PingFang" in p for p in mac)


@pytest.mark.tc("TC-LNX-E02")
def test_fontconfig_results_appended_and_deduped(monkeypatch):
    """fontconfig 探测结果补在静态候选之后，并去重保序。"""
    static = rpt._platform_font_paths(False, "linux")
    monkeypatch.setattr(rpt, "_fontconfig_cjk_files",
                        lambda: (static[0], "/opt/fonts/custom.otf"))
    paths = rpt._platform_font_paths(False, "linux")
    assert paths[-1] == "/opt/fonts/custom.otf"
    assert paths.count(static[0]) == 1


@pytest.mark.tc("TC-LNX-E02")
def test_fontconfig_missing_returns_empty(monkeypatch):
    """没有 fc-list 命令时探测安全返回空，不抛异常。"""
    monkeypatch.setattr(rpt.shutil, "which", lambda _name: None)
    rpt._fontconfig_cjk_files.cache_clear()
    try:
        assert rpt._fontconfig_cjk_files() == ()
    finally:
        rpt._fontconfig_cjk_files.cache_clear()


@pytest.mark.tc("TC-LNX-I02")
def test_resolver_tries_theme_then_platform(monkeypatch):
    """主题路径失效后继续尝试平台候选，顺序为 主题 → 平台。"""
    monkeypatch.setattr(rpt, "_platform_font_paths", lambda bold: ["/plat/cjk.ttf"])
    calls: list[str] = []

    class FakeFont:
        pass

    def fake_truetype(path, size):
        calls.append(path)
        if path == "/theme/not-installed.ttf":
            raise OSError("missing")
        return FakeFont()

    monkeypatch.setattr("PIL.ImageFont.truetype", fake_truetype)

    th = ReportTheme()
    th.font_regular = "/theme/not-installed.ttf"
    font = rpt.FontResolver(th).get(16)
    assert isinstance(font, FakeFont)
    assert calls == ["/theme/not-installed.ttf", "/plat/cjk.ttf"]


@pytest.mark.tc("TC-LNX-I03")
def test_bold_falls_back_to_regular_candidates(monkeypatch):
    """平台没有粗体候选时，粗体接上常规候选，避免掉到无中文字形的内置字体。"""
    def fake_paths(bold: bool):
        return ["/plat/regular.ttf"] if not bold else []

    monkeypatch.setattr(rpt, "_platform_font_paths", fake_paths)
    resolver = rpt.FontResolver(ReportTheme())
    assert resolver._fallbacks[True] == ["/plat/regular.ttf"]
