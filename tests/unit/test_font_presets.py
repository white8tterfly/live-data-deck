"""共享字体预设、弹幕迁移、界面配置与 ffmpeg 字体目录测试。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from recorder import danmaku_style as ds_mod
from recorder import fonts
from recorder.config import SettingsStore
from recorder.media import burn_subtitle
from recorder.theme import ThemeStore


def test_five_presets_and_licenses():
    assert [f.key for f in fonts.PRESETS] == [
        "noto", "yahei", "smiley", "qingke", "kuaile"]
    for preset in fonts.PRESETS:
        if preset.system_only:
            assert preset.key == "yahei"
            assert preset.path is None
            continue
        assert preset.path and preset.path.is_file(), preset.key
        assert (fonts.FONT_DIR / preset.license_file).is_file()
        assert preset.family


def test_normalize_preset_does_not_require_path(tmp_path):
    assert fonts.normalize_font_value(" noto ", "字体") == "noto"
    assert fonts.normalize_font_value("yahei", "字体") == "yahei"
    assert fonts.normalize_font_value("", "字体") == ""
    with pytest.raises(ValueError):
        fonts.normalize_font_value("missing.ttf", "字体")
    with pytest.raises(ValueError):
        fonts.normalize_font_value("unknown", "字体")
    with pytest.raises(ValueError):
        fonts.normalize_font_value("", "字体", allow_empty=False)


def test_resolve_presets_and_custom_path(tmp_path):
    assert fonts.resolve_font_path("").name == "NotoSansSC-wght.ttf"
    assert fonts.resolve_font_path("noto").exists()
    assert fonts.resolve_font_path("yahei") is None
    custom = tmp_path / "custom.ttf"
    assert fonts.resolve_font_path(str(custom)) == custom
    assert fonts.font_directory("") is None
    assert fonts.font_directory("yahei") is None
    assert fonts.font_directory("noto") == fonts.FONT_DIR


def test_theme_accepts_all_preset_ids(tmp_path):
    for animated in (False, True):
        for key in fonts.PRESET_KEYS:
            store = ThemeStore(tmp_path / f"{animated}-{key}.json",
                               animated=animated)
            theme = store.update({"font_regular": key, "font_bold": key})
            assert theme.font_regular == key
            reloaded = ThemeStore(store.path, animated=animated)
            assert reloaded.theme.font_regular == key


def test_ui_font_settings_roundtrip_and_invalid_fallback(isolated_paths):
    store = SettingsStore()
    updated = store.update({"ui_font": "smiley"})
    assert updated.ui_font == "smiley"
    assert SettingsStore().settings.ui_font == "smiley"

    with pytest.raises(ValueError):
        store.update({"ui_font": "not-a-font"})
    assert store.settings.ui_font == "smiley"

    isolated_paths["config_dir"].joinpath("settings.json").write_text(
        json.dumps({"ui_font": "missing.ttf"}), encoding="utf-8")
    assert SettingsStore().settings.ui_font == ""


def test_static_resolver_uses_selected_preset():
    from recorder.report import FontResolver, ReportTheme

    expected = {
        "noto": "Noto Sans SC",
        "smiley": "Smiley Sans",
        "qingke": "ZCOOL QingKe HuangYou",
        "kuaile": "ZCOOL KuaiLe",
    }
    for key, family in expected.items():
        resolver = FontResolver(ReportTheme(font_regular=key, font_bold=key))
        assert family in resolver.get(20).getname()


@pytest.mark.tc("TC-RTFW-I01")
@pytest.mark.parametrize("value", ["", "noto"])
def test_static_noto_regular_and_bold_have_different_ink(value):
    """空值和 noto 都要真正应用 400 / 700，不能停在可变字体默认 Thin。"""
    from PIL import Image, ImageDraw

    from recorder.report import FontResolver, ReportTheme

    resolver = FontResolver(ReportTheme(font_regular=value, font_bold=value))

    def ink(bold: bool) -> int:
        image = Image.new("L", (520, 110), 0)
        draw = ImageDraw.Draw(image)
        draw.text((12, 12), "直播标题 Noto 123", font=resolver.get(40, bold=bold),
                  fill=255)
        return sum(level * count for level, count in enumerate(image.histogram()))

    regular_ink = ink(False)
    bold_ink = ink(True)
    assert bold_ink > regular_ink * 1.25


@pytest.mark.tc("TC-RTFW-I01")
def test_static_variation_accepts_pillow_weight_axis_name(monkeypatch):
    """Pillow 返回 b'Weight'，OpenType 标签则是 wght，两种写法都要识别。"""
    from recorder.report import FontResolver, ReportTheme

    class FakeVariableFont:
        def __init__(self, axis_name):
            self.axis_name = axis_name
            self.values = None

        def get_variation_axes(self):
            return [{"name": self.axis_name, "minimum": 100,
                     "default": 100, "maximum": 900}]

        def set_variation_by_axes(self, values):
            self.values = values

    fonts = []

    def fake_truetype(path, size):
        font = FakeVariableFont("Weight" if len(fonts) == 0 else b"wght")
        fonts.append(font)
        return font

    monkeypatch.setattr("PIL.ImageFont.truetype", fake_truetype)
    resolver = FontResolver(ReportTheme())
    resolver.get(30, bold=False)
    resolver.get(30, bold=True)
    assert [font.values for font in fonts] == [[400.0], [700.0]]


def test_broken_custom_fonts_fallback_without_crashing(tmp_path):
    from recorder.report import FontResolver, ReportTheme

    broken = tmp_path / "broken.ttf"
    broken.write_bytes(b"\x00\x01\x00\x00truncated")
    with pytest.raises(Exception):
        fonts.read_family_name(broken)

    resolver = FontResolver(ReportTheme(
        font_regular=str(broken), font_bold=str(broken)))
    assert resolver.get(20) is not None

    from recorder.animated_report import _custom_font_uri
    assert _custom_font_uri(str(broken)) == ""
    assert _custom_font_uri(str(tmp_path / "missing.ttf")) == ""


def test_missing_builtin_fonts_still_render(monkeypatch, tmp_path):
    from recorder import animated_report
    from recorder.report import FontResolver, ReportTheme

    empty = tmp_path / "empty-fonts"
    empty.mkdir()
    monkeypatch.setattr(fonts, "FONT_DIR", empty)
    monkeypatch.setattr(animated_report, "DEFAULT_FONT_FILE", empty / "missing.ttf")
    monkeypatch.setattr(animated_report, "FONT_LICENSE_FILE", empty / "OFL.txt")
    resolver = FontResolver(ReportTheme(font_regular="noto", font_bold="noto"))
    assert resolver.get(20) is not None
    html = animated_report.render_demo_html(ReportTheme(
        font_regular="noto", font_bold="noto"))
    assert b"<!DOCTYPE html>" in html


def test_dynamic_same_preset_is_embedded_once():
    from recorder import animated_report as animated
    from recorder.animated_report import render_demo_html
    from recorder.report import ReportTheme

    source = fonts.FONT_DIR / "SmileySans-Oblique.ttf"
    original_uri = animated._data_uri(source.read_bytes(), ".ttf")
    html = render_demo_html(ReportTheme(
        font_regular="smiley", font_bold="smiley")).decode("utf-8")
    assert html.count("@font-face") == 1
    assert original_uri in html
    assert "data:font/woff2;base64," not in html.split("const FONT_BOLD", 1)[0]
    assert "const FONT_BOLD_FAMILY = 'LDDReportRegular';" in html
    assert "700 32px ${FONT_BOLD_FAMILY}" in html
    assert "SmileySans-Oblique.ttf" not in html
    assert "Smiley Sans" in html or "OFL" in html


def test_danmaku_default_and_legacy_migration(client, isolated_paths):
    style = client.get("/api/danmaku-style").json()["style"]
    assert style["font_family"] == "Noto Sans SC"
    assert style["font_file"] == "noto"

    path = isolated_paths["config_dir"] / "danmaku_style.json"
    path.write_text(json.dumps({"font_family": "Microsoft YaHei", "speed": "fast"}),
                     encoding="utf-8")
    ds_mod._STORE = None
    legacy = client.get("/api/danmaku-style").json()["style"]
    assert legacy["font_family"] == "Microsoft YaHei"
    assert legacy["font_file"] == ""
    assert legacy["speed"] == "fast"


def test_danmaku_preset_updates_ass_family(client, isolated_paths):
    for key in fonts.PRESET_KEYS:
        r = client.put("/api/danmaku-style", json={"font_file": key})
        assert r.status_code == 200, r.text
        style = r.json()["style"]
        assert style["font_file"] == key
        assert style["font_family"] == fonts.get_preset(key).family

    r = client.put("/api/danmaku-style", json={"font_file": ""})
    assert r.status_code == 200
    assert r.json()["style"]["font_file"] == ""

    source = fonts.FONT_DIR / "ZCOOLKuaiLe-Regular.ttf"
    custom = client.put("/api/danmaku-style", json={
        "font_file": str(source), "font_family": ""})
    assert custom.status_code == 200, custom.text
    assert custom.json()["style"]["font_family"] == "ZCOOL KuaiLe"

    bad = client.put("/api/danmaku-style", json={"font_file": "unknown"})
    assert bad.status_code == 400
    empty = client.put("/api/danmaku-style", json={"font_family": "", "font_file": ""})
    assert empty.status_code == 400


def test_font_api_only_serves_fixed_or_saved_files(client, manager):
    assert client.get("/api/fonts/preset/noto").status_code == 200
    assert client.get("/api/fonts/preset/yahei").status_code == 404
    assert client.get("/api/fonts/preset/../../config").status_code in (404, 400)
    assert client.get("/api/fonts/ui-file").status_code == 404
    assert client.get("/api/fonts/danmaku-file").status_code == 404

    source = fonts.FONT_DIR / "ZCOOLKuaiLe-Regular.ttf"
    manager.settings_store.update({"ui_font": str(source)})
    assert client.get("/api/fonts/ui-file").status_code == 200

    client.put("/api/danmaku-style", json={"font_file": str(source)})
    response = client.get("/api/fonts/danmaku-file")
    assert response.status_code == 200
    assert response.content[:4] in (b"\x00\x01\x00\x00", b"OTTO", b"ttcf")


def test_burn_subtitle_adds_escaped_fontsdir(monkeypatch, tmp_path):
    src = tmp_path / "src.flv"
    ass = tmp_path / "弹幕.ass"
    dst = tmp_path / "out.mp4"
    src.write_bytes(b"x")
    ass.write_text("[Script Info]", encoding="utf-8")

    class FakeProcess:
        stdout = iter(())
        stderr = None
        returncode = 0

        def wait(self):
            return 0

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        dst.write_bytes(b"mp4")
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    burn_subtitle({"path": "ffmpeg"}, src, ass, dst,
                  fonts_dir=fonts.FONT_DIR)
    vf = captured["cmd"][captured["cmd"].index("-vf") + 1]
    assert "ass=" in vf
    assert "fontsdir=" in vf
    fonts_value = vf.split("fontsdir=", 1)[1]
    assert "fonts" in fonts_value
    assert "\\\\" not in fonts_value.replace("\\:", "")


def test_burn_subtitle_stages_only_saved_font_and_cleans(
        isolated_paths, monkeypatch, tmp_path):
    src = tmp_path / "src.flv"
    ass = tmp_path / "a.ass"
    dst = tmp_path / "out.mp4"
    src.write_bytes(b"x")
    ass.write_text("x", encoding="utf-8")
    source = fonts.FONT_DIR / "ZCOOLKuaiLe-Regular.ttf"
    ds_mod.get_store().update({"font_file": str(source)})
    staged_dirs = []

    class FakeProcess:
        stdout = iter(())
        stderr = None
        returncode = 0

        def wait(self):
            return 0

    def fake_popen(cmd, **kwargs):
        vf = cmd[cmd.index("-vf") + 1]
        value = vf.split("fontsdir='", 1)[1].split("'", 1)[0]
        staged_dirs.append(Path(value.replace("\\:", ":")))
        dst.write_bytes(b"mp4")
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    burn_subtitle({"path": "ffmpeg"}, src, ass, dst)
    assert len(staged_dirs) == 1
    assert staged_dirs[0].name.startswith("ldd-ass-font-")
    assert not staged_dirs[0].exists()


def test_burn_subtitle_system_font_has_no_fontsdir(
        isolated_paths, monkeypatch, tmp_path):
    src = tmp_path / "src.flv"
    ass = tmp_path / "a.ass"
    dst = tmp_path / "out.mp4"
    src.write_bytes(b"x")
    ass.write_text("x", encoding="utf-8")

    class FakeProcess:
        stdout = iter(())
        stderr = None
        returncode = 0

        def wait(self):
            return 0

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["vf"] = cmd[cmd.index("-vf") + 1]
        dst.write_bytes(b"mp4")
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    burn_subtitle({"path": "ffmpeg"}, src, ass, dst, fonts_dir="")
    assert "fontsdir" not in captured["vf"]
