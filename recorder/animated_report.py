"""动态战报 HTML 组装。

播放器本身是 web/animated-report-player.html。这里把场次聚合数据、独立主题、
字体和封面一并内嵌，生成不依赖网络与本地静态资源的单文件 HTML。
浏览器负责 Canvas 播放和 MediaRecorder 视频导出，Python 侧不引入新的编码依赖。
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
from dataclasses import asdict
from pathlib import Path

from .config import FONT_DIR, WEB_DIR
from .theme import ReportTheme

_log = logging.getLogger("ldd.animated_report")
PLAYER_FILE = WEB_DIR / "animated-report-player.html"
DEFAULT_FONT_FILE = FONT_DIR / "NotoSansSC-wght.ttf"
FONT_LICENSE_FILE = FONT_DIR / "OFL.txt"

_FONT_MIME = {
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".ttc": "font/collection",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}
_font_cache: dict[tuple[str, int, int], str] = {}
_subset_cache: dict[str, str] = {}
_FONT_CACHE_LIMIT = 8
_SUBSET_CACHE_LIMIT = 24
# 播放器会拼接数字、日期和少量符号；JSON 字段名也要保留，避免遗漏动态文案。
_EXTRA_TEXT = (
    "0123456789"
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    ".,:：;；!！?？%％+-—–~～/\\|()（）[]【】<>《》“”‘’'\"·…↑↓→←♥★☆"
    "万千百亿亿万兆年月日时分秒天小时分钟房间主播观众弹幕营收人气峰值大航海笔件"
)


def _data_uri(data: bytes, suffix: str) -> str:
    mime = _FONT_MIME.get(suffix.lower(), "application/octet-stream")
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _font_face(uri: str, family: str, weight: str | int = 400) -> str:
    """生成单个 @font-face；调用方只传入已经可用的 data URI。"""
    return (
        "@font-face{"
        f"font-family:'{family}';src:url('{uri}');"
        f"font-weight:{weight};font-style:normal;font-display:block"
        "}"
    )


def _custom_font_uri(path_value: str) -> str:
    """读取本机或内置字体并缓存；文件不存在、移动或损坏时返回空串。"""
    from .fonts import resolve_font_path

    path = resolve_font_path(path_value)
    if path is None:
        return ""
    try:
        stat = path.stat()
        key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
        uri = _font_cache.get(key)
        if uri is None:
            data = path.read_bytes()
            # 提前识别伪造后缀和明显损坏的字体，让对应字重还能回退到 Noto。
            from fontTools.ttLib import TTFont

            if path.suffix.lower() == ".ttc":
                from fontTools.ttLib import TTCollection

                collection = TTCollection(io.BytesIO(data), lazy=True)
                if not collection.fonts:
                    raise ValueError("空字体集合")
                for item in collection.fonts:
                    item.getBestCmap()
            else:
                with TTFont(io.BytesIO(data), lazy=True) as item:
                    item.getBestCmap()
            uri = _data_uri(data, path.suffix)
            if len(_font_cache) >= _FONT_CACHE_LIMIT:
                _font_cache.pop(next(iter(_font_cache)))
            _font_cache[key] = uri
        return uri
    except Exception as exc:
        # fontTools 的损坏字体异常类型不统一；自定义字体只影响自身字重。
        _log.warning("自定义字体不可用，回退内置 Noto：%s", exc)
        return ""


def _report_text(summary: dict, theme_data: dict, template: str) -> str:
    """收集本场可能绘制的文字，供字体子集保留对应字形。"""
    # 封面 base64 不是文案；排除它，避免不同封面让相同文本反复生成子集。
    font_summary = {key: value for key, value in summary.items()
                    if key != "cover_data"}
    return "".join((
        template,
        json.dumps(font_summary, ensure_ascii=False, default=str),
        json.dumps(theme_data, ensure_ascii=False, default=str),
        _EXTRA_TEXT,
        "".join(chr(code) for code in range(32, 127)),
    ))


def _subset_font_uri(path: Path, text: str) -> str:
    """按当场文字裁剪 TTF / OTF，保留名称、许可和可变字重轴后转 WOFF2。"""
    stat = path.stat()
    source_key = f"{path.resolve()}:{stat.st_mtime_ns}:{stat.st_size}"
    digest = hashlib.sha256(
        (source_key + "\0" + text).encode("utf-8")).hexdigest()
    cached = _subset_cache.get(digest)
    if cached is not None:
        return cached

    from fontTools import subset
    from fontTools.ttLib import TTFont

    font = TTFont(path)
    options = subset.Options()
    options.flavor = "woff2"
    options.desubroutinize = True
    options.layout_features = ["*"]
    options.name_IDs = ["*"]
    options.name_legacy = True
    options.name_languages = ["*"]
    options.notdef_outline = True
    options.recommended_glyphs = True
    subsetter = subset.Subsetter(options=options)
    subsetter.populate(text=text)
    subsetter.subset(font)
    font.flavor = "woff2"
    buf = io.BytesIO()
    font.save(buf)
    uri = _data_uri(buf.getvalue(), ".woff2")
    if len(_subset_cache) >= _SUBSET_CACHE_LIMIT:
        _subset_cache.pop(next(iter(_subset_cache)))
    _subset_cache[digest] = uri
    return uri


def _noto_subset_uri(text: str) -> str:
    """保留原有测试与调用入口的 Noto 子集包装。"""
    return _subset_font_uri(DEFAULT_FONT_FILE, text)


def _license_comment(path: Path = FONT_LICENSE_FILE) -> str:
    """把随包 OFL 原文放入 HTML 注释，满足字体文档附带版权与许可的要求。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    return "/*\n" + text.replace("*/", "* /") + "\n*/\n"


def _system_font_face(family: str, alias: str, weight: int) -> str:
    """只引用查看设备已安装的系统字体，不复制字体文件。"""
    return (f"@font-face{{font-family:'{alias}';"
            f"src:local('{family}');font-weight:{weight};"
            "font-style:normal;font-display:block}")


def _font_css(summary: dict, theme_data: dict, template: str,
              regular_path: str, bold_path: str) -> tuple[str, str]:
    """返回字体样式和粗体首选家族；缺失角色由 Noto 补齐。"""
    from .fonts import get_preset, resolve_font_path

    roles = ((regular_path, "LDDReportRegular", 400),
             (bold_path, "LDDReportBold", 700))
    faces: list[str] = []
    licenses: list[Path] = []
    embedded: dict[str, str] = {}
    bold_family = "LDDReportNoto"
    missing_noto = False
    noto_requested = False
    text = ""

    for index, (value, alias, weight) in enumerate(roles):
        preset = get_preset(value)
        if preset is not None and preset.system_only:
            faces.append(_system_font_face(preset.family, alias, weight))
            missing_noto = True
            if index == 1:
                bold_family = alias
            continue
        if value == "noto" or not value:
            noto_requested = True
            if index == 1:
                bold_family = "LDDReportNoto"
            continue

        path = resolve_font_path(value)
        if path is None:
            missing_noto = True
            continue
        path_key = str(path)
        if path_key in embedded:
            if index == 1:
                bold_family = embedded[path_key]
            continue

        uri = ""
        can_subset = (preset is not None and preset.subset_allowed
                      and path.suffix.lower() in (".ttf", ".otf"))
        if can_subset:
            try:
                if not text:
                    text = _report_text(summary, theme_data, template)
                uri = _subset_font_uri(path, text)
            except Exception as exc:
                _log.warning("字体子集失败，尝试完整嵌入：%s", exc)
        if preset is not None and not preset.system_only and preset.license_file:
            licenses.append(FONT_DIR / preset.license_file)
        if not uri:
            uri = _custom_font_uri(value)
        if uri:
            faces.append(_font_face(uri, alias, weight))
            embedded[path_key] = alias
            if index == 1:
                bold_family = alias
        else:
            missing_noto = True

    if missing_noto or noto_requested:
        try:
            if not text:
                text = _report_text(summary, theme_data, template)
            noto_uri = _noto_subset_uri(text)
            # 可变字体只需一份数据；100 900 范围覆盖常规 400 与粗体 700。
            faces.append(_font_face(noto_uri, "LDDReportNoto", "100 900"))
            licenses.append(FONT_LICENSE_FILE)
        except Exception as exc:
            # 字体是增强项：资源缺失、依赖损坏或解析失败不应让整场报告消失。
            _log.warning("内置 Noto 字体加载失败，改用系统中文字体：%s", exc)

    comments = []
    for license_path in dict.fromkeys(licenses):
        comment = _license_comment(license_path)
        if comment:
            comments.append(comment)
    return "\n".join(comments + faces), bold_family


def _cover_data_uri(url: str) -> str:
    """下载封面并压成 JPEG data URI；失败时返回空串，由播放器画占位封面。"""
    if not url:
        return ""
    try:
        from PIL import Image

        from .report import _download_cover

        image = _download_cover(url)
        if image is None:
            return ""
        image = image.convert("RGB")
        image.thumbnail((960, 540), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=86, optimize=True)
        encoded = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"
    except Exception:
        return ""


def _safe_json(value: dict) -> str:
    """JSON 放进 <script> 前转义尖括号，防止弹幕文本提前闭合脚本标签。"""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (text.replace("<", "\\u003c")
                .replace(">", "\\u003e")
                .replace("&", "\\u0026")
                .replace("\u2028", "\\u2028")
                .replace("\u2029", "\\u2029"))


def render_html(summary: dict, theme: ReportTheme,
                *, embed_cover: bool = True) -> bytes:
    """把聚合数据和动态主题注入播放器，返回 UTF-8 HTML 字节。

    summary 必须保留完整曲线和榜单，不能使用 /api/report/summary 的裁剪结果。
    embed_cover=False 时不访问网络，主要供测试和已经内嵌封面的场景使用。
    """
    template = PLAYER_FILE.read_text(encoding="utf-8")
    payload = dict(summary)
    payload["cover_data"] = _cover_data_uri(str(summary.get("cover_url") or "")) \
        if embed_cover else ""
    payload.pop("cover_url", None)

    theme_data = asdict(theme)
    regular_path = theme_data.pop("font_regular", "")
    bold_path = theme_data.pop("font_bold", "")
    font_css, bold_family = _font_css(
        payload, theme_data, template, regular_path, bold_path)

    # 先替换字体占位符，再插入用户数据；否则弹幕里恰好出现 __FONT_CSS__
    # 时会被二次替换，破坏 JSON 结构。
    html = template.replace("__FONT_CSS__", font_css)
    html = html.replace("__FONT_BOLD_FAMILY__", bold_family)
    html = html.replace("__REPORT_JSON__", _safe_json({"summary": payload,
                                                       "theme": theme_data}))
    return html.encode("utf-8")


def render_demo_html(theme: ReportTheme) -> bytes:
    """设置页样例预览：使用与静态 PNG 相同的内置示例场次。"""
    from .report import demo_summary

    return render_html(demo_summary(), theme, embed_cover=False)
