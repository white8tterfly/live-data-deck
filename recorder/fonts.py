"""字体预设、路径校验与实际字体名读取。

预设值直接保存在主题和设置里，不记录安装目录。空字符串在战报和界面设置中
表示内置 Noto；自定义值是用户本机字体文件。微软雅黑只引用系统安装，不随包分发。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import FONT_DIR

FONT_EXT = (".ttf", ".ttc", ".otf")
WEB_FONT_EXT = FONT_EXT + (".woff", ".woff2")


@dataclass(frozen=True)
class FontPreset:
    """一款可选字体的稳定标识与渲染信息。"""

    key: str
    label: str
    family: str
    filename: str = ""
    license_file: str = ""
    system_only: bool = False
    subset_allowed: bool = True

    @property
    def path(self) -> Path | None:
        """内置字体的绝对路径；系统字体没有可分发文件。"""
        return FONT_DIR / self.filename if self.filename else None


PRESETS = (
    FontPreset("noto", "Noto Sans SC（内置）", "Noto Sans SC",
               "NotoSansSC-wght.ttf", "OFL.txt"),
    FontPreset("yahei", "微软雅黑（本机系统字体）", "Microsoft YaHei",
               system_only=True),
    FontPreset("smiley", "得意黑（内置）", "Smiley Sans",
               "SmileySans-Oblique.ttf", "SmileySans-OFL.txt",
               subset_allowed=False),
    FontPreset("qingke", "站酷庆科黄油体（内置）", "ZCOOL QingKe HuangYou",
               "ZCOOLQingKeHuangYou-Regular.ttf", "ZCOOLQingKeHuangYou-OFL.txt"),
    FontPreset("kuaile", "站酷快乐体（内置）", "ZCOOL KuaiLe",
               "ZCOOLKuaiLe-Regular.ttf", "ZCOOLKuaiLe-OFL.txt"),
)
PRESET_BY_KEY = {item.key: item for item in PRESETS}
PRESET_KEYS = tuple(item.key for item in PRESETS)
DEFAULT_PRESET = "noto"


def preset_meta() -> list[dict]:
    """下发给设置页的选项；不下发服务端绝对路径。"""
    return [{
        "key": item.key,
        "label": item.label,
        "family": item.family,
        "system": item.system_only,
    } for item in PRESETS]


def get_preset(value: str) -> FontPreset | None:
    """把预设 ID 与其他字符串区分开；路径或空值返回 None。"""
    return PRESET_BY_KEY.get(str(value or "").strip())


def normalize_font_value(value, field_name: str,
                         extensions: tuple[str, ...] = FONT_EXT,
                         *, allow_empty: bool = True) -> str:
    """校验预设 ID 或本机字体文件，返回可持久化的字符串。

    空串是否合法由调用方决定；预设不检查文件是否存在，运行期再处理资源缺失。
    """
    s = str(value if value is not None else "").strip().strip('"')
    if not s:
        if allow_empty:
            return ""
        raise ValueError(f"{field_name}不能为空")
    if s in PRESET_BY_KEY:
        return s
    if not s.lower().endswith(extensions):
        raise ValueError(f"{field_name}仅支持 {', '.join(extensions)} 字体文件")
    path = Path(s).expanduser()
    if not path.is_file():
        raise ValueError(f"{field_name}不存在：{s}")
    return str(path)


def resolve_font_path(value: str, *, default_noto: bool = True) -> Path | None:
    """把空值、预设 ID 或自定义路径转成文件路径。

    微软雅黑和未知的非路径系统名称返回 None。自定义路径不在这里检查存在性，
    由具体渲染器决定回退方式。
    """
    raw = str(value or "").strip()
    if not raw:
        return PRESET_BY_KEY[DEFAULT_PRESET].path if default_noto else None
    preset = get_preset(raw)
    if preset is not None:
        return preset.path
    if raw in PRESET_KEYS or raw.lower() in {"yahei", "microsoft yahei"}:
        return None
    return Path(raw).expanduser()


def font_directory(value: str) -> Path | None:
    """给 libass fontsdir 使用的目录；系统雅黑不需要附加目录。"""
    raw = str(value or "").strip()
    if not raw:
        return None
    preset = get_preset(raw)
    if preset is not None:
        if preset.system_only:
            return None
        path = preset.path
    else:
        path = Path(raw).expanduser()
    if path is None:
        return None
    directory = path.parent if path.suffix else path
    return directory if directory.is_dir() else None


def read_family_name(path: Path | str) -> str:
    """读取字体 name 表中的家族名；TTC 默认取集合内第一款。

    调用方负责捕获字体解析异常。这里不依赖操作系统是否已安装该字体。
    """
    from fontTools.ttLib import TTCollection, TTFont

    path = Path(path)
    if path.suffix.lower() == ".ttc":
        with TTCollection(path, lazy=True) as collection:
            if not collection.fonts:
                raise ValueError("空字体集合")
            font = collection.fonts[0]
            try:
                return _best_family_name(font)
            finally:
                font.close()
    with TTFont(path, lazy=True) as font:
        return _best_family_name(font)


def _best_family_name(font) -> str:
    """优先取 Windows 中文家族名，再回退英文 nameID 1。"""
    names = font["name"].names
    for platform_id, language in ((3, 0x804), (3, 0x409), (1, 0)):
        for record in names:
            if (record.nameID == 1 and record.platformID == platform_id
                    and record.langID == language):
                value = record.toUnicode().strip()
                if value:
                    return value
    for record in names:
        if record.nameID == 1:
            value = record.toUnicode().strip()
            if value:
                return value
    raise ValueError("字体缺少家族名")
