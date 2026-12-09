"""动态战报默认 Noto、自定义字体覆盖与格式隔离测试。"""
from __future__ import annotations

import base64
import io
import re

import pytest
from fontTools.ttLib import TTFont

from recorder import animated_report
from recorder.theme import (
    ANIMATED_FONT_EXT,
    FONT_EXT,
    ReportTheme,
    ThemeStore,
    coerce_theme,
)


def _summary(**extra):
    value = {
        "title": "字体测试𰻝𰻞龘",
        "anchor": "主播𠮷",
        "top_texts": [["弹幕鼗𰻝", 3]],
        "top_sc": [],
        "medal_levels": [],
    }
    value.update(extra)
    return value


def _render(theme=None, summary=None):
    return animated_report.render_html(
        summary or _summary(), theme or ReportTheme(), embed_cover=False
    ).decode("utf-8")


def _font_uris(html):
    return re.findall(r"src:url\('(data:font/[^']+)'\)", html)


def _decode_data_uri(uri):
    header, payload = uri.split(",", 1)
    return base64.b64decode(payload), header


def test_default_theme_keeps_empty_paths_and_uses_noto():
    """默认配置不写死安装路径，渲染时两个字重共用一份 Noto 子集。"""
    theme = ReportTheme()
    assert theme.font_regular == ""
    assert theme.font_bold == ""
    html = _render(theme)
    assert "font-family:'LDDReportNoto'" in html
    assert "font-weight:100 900" in html
    assert "font-family:'LDDReportRegular'" not in html
    assert "font-family:'LDDReportBold'" not in html
    assert "SIL OPEN FONT LICENSE Version 1.1" in html
    assert str(animated_report.DEFAULT_FONT_FILE) not in html
    assert len(_font_uris(html)) == 1


def test_noto_subset_contains_report_characters():
    """当场数据、品牌页脚和固定文案中的字符都进入子集。"""
    theme = ReportTheme(brand="自定义署名𰻞", footer_note="页脚鼗")
    html = _render(theme)
    uri = next(u for u in _font_uris(html) if "woff2" in u)
    data, header = _decode_data_uri(uri)
    assert header == "data:font/woff2;base64"
    font = TTFont(io.BytesIO(data))
    cmap = font.getBestCmap()
    for char in "𰻝𰻞龘鼗自定义署名页脚主播弹幕直播数据舱0123456789":
        assert ord(char) in cmap, char
    assert "fvar" in font
    assert {axis.axisTag for axis in font["fvar"].axes} == {"wght"}
    names = {name.nameID: name.toUnicode() for name in font["name"].names
             if name.platformID == 3 and name.langID == 0x409}
    assert "SIL Open Font License" in names[13]


def test_custom_regular_overrides_only_that_weight(tmp_path):
    """只配置常规字体时，粗体仍嵌入 Noto，且不重复内嵌两份 Noto。"""
    source = animated_report.DEFAULT_FONT_FILE
    custom = tmp_path / "my-regular.ttf"
    custom.write_bytes(source.read_bytes())
    animated_report._font_cache.clear()
    html = _render(ReportTheme(font_regular=str(custom)))
    assert "font-family:'LDDReportRegular'" in html
    assert "font-family:'LDDReportBold'" not in html
    assert "font-family:'LDDReportNoto'" in html
    assert str(custom) not in html
    assert len(_font_uris(html)) == 2


def test_custom_bold_overrides_only_bold(tmp_path):
    """只配置粗体时，常规字重仍由 Noto 提供。"""
    bold = tmp_path / "my-bold.ttf"
    bold.write_bytes(animated_report.DEFAULT_FONT_FILE.read_bytes())
    animated_report._font_cache.clear()
    html = _render(ReportTheme(font_bold=str(bold)))
    assert "font-family:'LDDReportRegular'" not in html
    assert "font-family:'LDDReportBold'" in html
    assert "font-family:'LDDReportNoto'" in html


def test_both_custom_fonts_skip_noto(tmp_path):
    """两项都有效时不嵌入 Noto 子集，也不附加 Noto 的 OFL 全文。"""
    source = animated_report.DEFAULT_FONT_FILE
    regular = tmp_path / "regular.otf"
    bold = tmp_path / "bold.woff2"
    regular.write_bytes(source.read_bytes())
    font = TTFont(source)
    font.flavor = "woff2"
    font.save(bold)
    animated_report._font_cache.clear()
    html = _render(ReportTheme(font_regular=str(regular), font_bold=str(bold)))
    assert "LDDReportRegular" in html
    assert "LDDReportBold" in html
    assert "font-family:'LDDReportNoto'" not in html
    assert "SIL OPEN FONT LICENSE Version 1.1" not in html
    assert "data:font/otf;base64" in html
    assert "data:font/woff2;base64" in html
    assert len(_font_uris(html)) == 2


def test_missing_and_broken_custom_fonts_fall_back_to_noto(tmp_path):
    """移动文件、空文件和伪造字体都只回退对应角色，不中断报告生成。"""
    missing = tmp_path / "moved.ttf"
    broken = tmp_path / "broken.woff2"
    broken.write_bytes(b"not a font")
    animated_report._font_cache.clear()
    html = _render(ReportTheme(font_regular=str(missing), font_bold=str(broken)))
    assert "font-family:'LDDReportRegular'" not in html
    assert "font-family:'LDDReportBold'" not in html
    assert "font-family:'LDDReportNoto'" in html
    assert len(_font_uris(html)) == 1


def test_ttc_collection_is_accepted(tmp_path):
    """TTC 需要按集合解析，不能按单个 TTFont 的字号参数误判为损坏。"""
    from fontTools.ttLib import TTCollection

    source = TTCollection()
    source.fonts.append(TTFont(animated_report.DEFAULT_FONT_FILE))
    path = tmp_path / "collection.ttc"
    source.save(path)
    animated_report._font_cache.clear()
    uri = animated_report._custom_font_uri(str(path))
    assert uri.startswith("data:font/collection;base64,")


def test_dynamic_formats_vs_static_theme_validation(tmp_path):
    """动态接受 WOFF / WOFF2，静态 PNG 主题继续拒绝这两种格式。"""
    woff2 = tmp_path / "custom.woff2"
    woff2.write_bytes(b"placeholder")
    assert ".woff" in ANIMATED_FONT_EXT and ".woff2" in ANIMATED_FONT_EXT
    with pytest.raises(ValueError, match="仅支持"):
        coerce_theme({"font_regular": str(woff2)})
    # 文件存在性先于内容解析：这里只验证后缀闸门，不读取伪字体内容。
    dynamic = coerce_theme({"font_regular": str(woff2)}, animated=True)
    assert dynamic.font_regular == str(woff2)
    for ext in FONT_EXT:
        assert ext in ANIMATED_FONT_EXT


def test_animated_store_roundtrip_woff2(tmp_path):
    """动态 Store 加载和更新都使用扩展格式，静态 Store 不接受。"""
    font_path = tmp_path / "saved.woff"
    font_path.write_bytes(b"placeholder")
    path = tmp_path / "animated.json"
    store = ThemeStore(path, animated=True)
    updated = store.update({"font_bold": f' "{font_path}" '})
    assert updated.font_bold == str(font_path)
    reloaded = ThemeStore(path, animated=True)
    assert reloaded.theme.font_bold == str(font_path)
    with pytest.raises(ValueError):
        ThemeStore(tmp_path / "static.json").update({"font_bold": str(font_path)})


def test_truncated_custom_font_falls_back(tmp_path):
    """文件头合法但后半截缺失时也不能进入浏览器，改由 Noto 兜底。"""
    source = animated_report.DEFAULT_FONT_FILE.read_bytes()
    broken = tmp_path / "truncated.ttf"
    broken.write_bytes(source[:len(source) // 2])
    animated_report._font_cache.clear()
    assert animated_report._custom_font_uri(str(broken)) == ""


def test_empty_and_landscape_report_still_render():
    """空场与横屏主题仍生成播放器和完整字体，不依赖具体榜单内容。"""
    empty = {"title": "", "top_texts": [], "top_sc": [], "medal_levels": []}
    html = _render(summary=empty, theme=ReportTheme(orientation="landscape", width=1600))
    assert "font-family:'LDDReportNoto'" in html
    assert '"orientation":"landscape"' in html
    assert '"width":1600' in html


def test_large_text_subset_remains_bounded():
    """大量不同弹幕进入子集，但体积远小于完整字体且生成过程可完成。"""
    comments = "".join(f"观众{i}弹幕鼗龘{i}\n" for i in range(3000))
    html = _render(summary=_summary(top_texts=[[comments, 1]]))
    uris = _font_uris(html)
    data, _ = _decode_data_uri(uris[0])
    assert 50_000 < len(data) < 2_000_000


def test_animated_store_missing_font_keeps_other_theme_settings(tmp_path):
    """重启加载时只清掉失效的字体项，不丢弃其余动态主题。"""
    path = tmp_path / "animated.json"
    path.write_text(__import__("json").dumps({
        "primary": "#123456", "duration": 18,
        "font_regular": str(tmp_path / "moved.ttf"),
        "font_bold": "",
    }), encoding="utf-8")
    store = ThemeStore(path, animated=True)
    assert store.theme.primary == "#123456"
    assert store.theme.duration == 18
    assert store.theme.font_regular == ""


def test_noto_failure_keeps_report_alive(monkeypatch, tmp_path):
    """内置资源缺失或子集依赖异常时仍输出播放器，由系统字体栈兜底。"""
    monkeypatch.setattr(animated_report, "DEFAULT_FONT_FILE",
                        tmp_path / "fonts" / "missing.ttf")
    animated_report._subset_cache.clear()
    html = _render()
    assert "__FONT_CSS__" not in html
    assert "font-family:'LDDReportNoto'" not in html
    assert "LDDReport" in html
    assert "missing.ttf" not in html

    def broken(*args, **kwargs):
        raise OSError("resource missing")

    monkeypatch.setattr(animated_report, "_noto_subset_uri", broken)
    html = _render()
    assert "font-family:'LDDReportNoto'" not in html


def test_hidden_sections_and_empty_order_render():
    """关闭区块或清空排序不会阻断主题与字体数据序列化。"""
    theme = ReportTheme(sections=[], show_ranklists=False, show_cards=False)
    html = _render(theme=theme)
    assert '"sections":[]' in html
    assert "font-family:'LDDReportNoto'" in html


def test_cover_data_does_not_invalidate_subset_cache():
    """封面图片字节不参与文本哈希，相同文案可复用字体子集。"""
    animated_report._subset_cache.clear()
    first = _render(summary=_summary(cover_data="data:image/jpeg;base64,AAAA"))
    first_fonts = _font_uris(first)
    cache_size = len(animated_report._subset_cache)
    second = _render(summary=_summary(cover_data="data:image/jpeg;base64,BBBB"))
    assert len(animated_report._subset_cache) == cache_size == 1
    assert _font_uris(second) == first_fonts


def test_subset_cache_separates_text(tmp_path):
    """不同当场文本生成不同子集，相同文本复用缓存。"""
    animated_report._subset_cache.clear()
    first = _render(summary=_summary(title="第一场𰻝"))
    second = _render(summary=_summary(title="第二场𰻞"))
    repeated = _render(summary=_summary(title="第一场𰻝"))
    assert animated_report._subset_cache
    assert first == repeated
    assert first != second
