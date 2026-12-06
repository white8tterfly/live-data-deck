"""动态战报 HTML 组装。

播放器本身是 web/animated-report-player.html。这里把场次聚合数据、独立主题、
自定义字体和封面一并内嵌，生成不依赖网络与本地静态资源的单文件 HTML。
浏览器负责 Canvas 播放和 MediaRecorder 视频导出，Python 侧不引入新的编码依赖。
"""
from __future__ import annotations

import base64
import io
import json
from dataclasses import asdict
from pathlib import Path

from .config import WEB_DIR
from .theme import ReportTheme

PLAYER_FILE = WEB_DIR / "animated-report-player.html"

_FONT_MIME = {
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".ttc": "font/collection",
}
_font_cache: dict[tuple[str, int, int], str] = {}


def _font_face(path_value: str, family: str, weight: int) -> str:
    """读取用户选择的字体并转成 data URI；读取失败时回退系统字体。

    字体文件可能有十几 MB，按路径、修改时间和大小做进程内缓存。生成的 HTML
    不保留原始路径，避免把本机目录带进可分享文件。
    """
    path = Path(str(path_value).strip()).expanduser()
    try:
        stat = path.stat()
        key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
        uri = _font_cache.get(key)
        if uri is None:
            mime = _FONT_MIME.get(path.suffix.lower(), "application/octet-stream")
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
            uri = f"data:{mime};base64,{encoded}"
            _font_cache[key] = uri
    except (OSError, ValueError):
        return ""
    return (
        "@font-face{"
        f"font-family:'{family}';src:url('{uri}');"
        f"font-weight:{weight};font-style:normal;font-display:block"
        "}"
    )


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
    font_css = "\n".join(filter(None, (
        _font_face(regular_path, "LDDReportRegular", 400),
        _font_face(bold_path, "LDDReportBold", 700),
    )))

    # 先替换字体占位符，再插入用户数据；否则弹幕里恰好出现 __FONT_CSS__
    # 时会被二次替换，破坏 JSON 结构。
    html = template.replace("__FONT_CSS__", font_css)
    html = html.replace("__REPORT_JSON__", _safe_json({"summary": payload,
                                                       "theme": theme_data}))
    return html.encode("utf-8")


def render_demo_html(theme: ReportTheme) -> bytes:
    """设置页样例预览：使用与静态 PNG 相同的内置示例场次。"""
    from .report import demo_summary

    return render_html(demo_summary(), theme, embed_cover=False)
