"""配置持久化：config/settings.json + config/targets.json，.env 提供敏感默认值。

所有写操作走「临时文件 + replace」原子落盘，避免写一半进程退出导致 JSON 损坏。
Windows 上的 SESSDATA 与 AI Key 用当前用户的 DPAPI 加密；其它平台只尽量收紧文件权限。
"""
from __future__ import annotations

import base64
import binascii
import ctypes
import json
import logging
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

if sys.platform == "win32":
    from ctypes import wintypes

from . import autostart
from .notify import MAIL_SECURITY_CHOICES

_log = logging.getLogger("ldd.config")
_SECRET_FIELDS = ("sessdata", "llm_api_key", "mail_password")
_ENC_PREFIX = "dpapi:v1:"

# 打包成绿色版（PyInstaller 冻结）后：
#   ROOT_DIR      = exe 所在目录（可写，config/data/.env 都放这里，用户可见）
#   RESOURCE_DIR  = sys._MEIPASS（只读，存放 web 静态资源）
# 源码运行时两者都是项目根目录。
if getattr(sys, "frozen", False):
    ROOT_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", ROOT_DIR))
else:
    ROOT_DIR = Path(__file__).resolve().parent.parent
    RESOURCE_DIR = ROOT_DIR

CONFIG_DIR = ROOT_DIR / "config"
WEB_DIR = RESOURCE_DIR / "web"
FONT_DIR = RESOURCE_DIR / "fonts"
DEFAULT_DATA_DIR = ROOT_DIR / "data"

SETTINGS_FILE = CONFIG_DIR / "settings.json"
TARGETS_FILE = CONFIG_DIR / "targets.json"
ENV_FILE = ROOT_DIR / ".env"

_BOOL_FIELDS = ("record_sc", "record_gifts", "record_guards",
                "filter_pure_emoticon", "record_moderation",
                "anonymize", "sanitize_text", "auto_start", "autostart",
                "video_enabled", "llm_auto_analyze", "auto_report",
                "auto_animated_report", "auto_animated_mp4",
                "clip_auto_clean", "clip_auto_danmaku",
                "auto_update_idle", "mail_enabled")
_INT_FIELDS = ("offline_poll_sec", "idle_stop_minutes",
               "video_qn", "video_min_free_gb", "mail_smtp_port")
_STR_FIELDS = ("anon_salt", "data_dir", "records_subdir", "weak_subdir",
               "video_subdir", "video_dir", "log_dir", "report_dir",
               "animated_report_dir", "clip_dir_clean", "clip_dir_danmaku")
# 战报后置钩子是命令行原文，不能参与目录名净化
_HOOK_STR_FIELDS = ("report_hook_cmd", "animated_report_hook_cmd",
                    "animated_mp4_hook_cmd")
# AI 配置字符串字段单独成组：不参与目录名校验，仅做存取
_LLM_STR_FIELDS = ("llm_base_url", "llm_api_key", "llm_model", "llm_mode")
# 标题关键词是自由文本（逗号 / 换行分隔），同样不参与目录名校验
_TITLE_STR_FIELDS = ("title_include_keywords",)
# 更新源只做枚举校验，不参与目录名净化
_SOURCE_STR_FIELDS = ("update_source",)
# 界面字体可以是预设 ID 或本机文件路径，不能套目录名校验
_FONT_STR_FIELDS = ("ui_font",)
# 邮件通知配置：授权码同属敏感字段，随 _SECRET_FIELDS 加解密
_MAIL_STR_FIELDS = ("mail_smtp_host", "mail_security", "mail_username",
                    "mail_password", "mail_from", "mail_to")

# 房间级可覆盖项（Target 中同名字段为 None = 跟随全局默认）。
# 单一配置链：设置页全局开关=新房间默认值，房间管理可逐间覆盖，不另设第二套配置。
ROOM_BOOL_OVERRIDES = ("record_sc", "record_gifts", "record_guards",
                       "record_moderation",
                       "filter_pure_emoticon", "anonymize", "sanitize_text",
                       "llm_auto_analyze")
ROOM_INT_OVERRIDES = ("video_qn",)


def coerce_room_overrides(raw: dict) -> dict:
    """校验房间级覆盖项 patch。

    - 布尔项仅接受 true/false/null（null=跟随全局）
    - video_qn 仅接受 VIDEO_QN_CHOICES 内整数或 null
    返回值可直接 setattr 到 Target。
    """
    if not isinstance(raw, dict):
        raise ValueError("房间覆盖配置必须是对象")
    out: dict = {}
    for k in ROOM_BOOL_OVERRIDES:
        if k in raw:
            v = raw[k]
            if v is not None and not isinstance(v, bool):
                raise ValueError(f"{k} 必须是 true / false 或 null（跟随全局）")
            out[k] = v
    if "video_qn" in raw:
        v = raw["video_qn"]
        if v is not None:
            if isinstance(v, bool):
                raise ValueError("视频画质档位无效")
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise ValueError("视频画质必须为允许的档位编号或 null（跟随全局）")
            if v not in VIDEO_QN_CHOICES:
                raise ValueError(
                    f"画质档位无效，可选：{sorted(VIDEO_QN_CHOICES, reverse=True)}")
        out["video_qn"] = v
    return out

# 可选画质档位（qn: B 站直播流清晰度编号）
VIDEO_QN_CHOICES = (10000, 400, 250, 150, 80)
VIDEO_QN_LABELS = {10000: "原画", 400: "蓝光", 250: "超清", 150: "高清", 80: "流畅"}

# AI 高能解读模式：A=轻量解读规则 Top N；C=5 分钟段粗筛补漏+切片文案
LLM_MODES = ("A", "C")
LLM_MODE_LABELS = {"A": "A 轻量解读", "C": "C 深度策划"}

# 在线更新源：auto=GitHub / Gitee 自动测速择优，github / gitee=固定单源
UPDATE_SOURCE_CHOICES = ("auto", "github", "gitee")


def validate_cared_key(key: str) -> str:
    """校验关心用户标识：纯数字真实 UID 或 16 位十六进制 uid_anon。"""
    key = str(key).strip().lower()
    if key.isdigit():
        return key
    if len(key) == 16 and all(c in "0123456789abcdef" for c in key):
        return key
    raise ValueError("用户标识必须是纯数字 UID 或 16 位十六进制匿名 ID")


if sys.platform == "win32":
    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob), wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(_DataBlob)]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(_DataBlob)]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    def _blob(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
        buf = ctypes.create_string_buffer(data)
        return _DataBlob(len(data), ctypes.cast(
            buf, ctypes.POINTER(ctypes.c_char))), buf

    def _dpapi(data: bytes, decrypt: bool) -> bytes:
        source, _keepalive = _blob(data)
        out = _DataBlob()
        if decrypt:
            ok = _crypt32.CryptUnprotectData(
                ctypes.byref(source), None, None, None, None, 0,
                ctypes.byref(out))
        else:
            ok = _crypt32.CryptProtectData(
                ctypes.byref(source), "Live Data Deck credential", None,
                None, None, 0, ctypes.byref(out))
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(out.pbData)


def _encrypt_secret(value: str) -> str:
    """加密单个凭证；系统接口不可用时保留明文，不能因此挡住全部设置保存。"""
    if not value or sys.platform != "win32":
        return value
    try:
        return _ENC_PREFIX + base64.b64encode(
            _dpapi(value.encode("utf-8"), False)).decode("ascii")
    except (OSError, ValueError, AttributeError) as e:
        _log.warning("Windows 凭证加密不可用，本次仍按明文保存：%s",
                     type(e).__name__)
        return value


def _decrypt_secret(value: str, field: str) -> str:
    """解密配置中的凭证；旧明文原样返回，损坏或跨用户密文按未配置处理。"""
    if not value.startswith(_ENC_PREFIX):
        return value
    if sys.platform != "win32":
        _log.warning("%s 使用 Windows 加密，当前系统无法解密；请重新填写", field)
        return ""
    try:
        raw = base64.b64decode(value[len(_ENC_PREFIX):], validate=True)
        return _dpapi(raw, True).decode("utf-8")
    except (OSError, ValueError, UnicodeError, binascii.Error) as e:
        _log.warning("%s 无法解密（%s），按未配置处理；请重新填写",
                     field, type(e).__name__)
        return ""


def _restrict_private_file(path: Path) -> None:
    """尽量把设置文件限制为当前用户可读写；失败只告警，不影响配置落盘。

    Windows 的凭证本身已由 DPAPI 加密，这里不再依赖不同系统语言下的 icacls 输出。
    """
    try:
        if sys.platform != "win32":
            os.chmod(path, 0o600)
    except OSError as e:
        _log.warning("无法收紧设置文件权限：%s", e)


def _atomic_write_json(path: Path, obj, *, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.touch(exist_ok=True)
    if private:
        # 先收紧临时文件再写入，避免 POSIX 下明文在 replace 前短暂可被同机用户读取。
        try:
            _restrict_private_file(tmp)
        except OSError as e:
            _log.warning("无法收紧设置临时文件权限：%s", type(e).__name__)
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(path)


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(ENV_FILE)
    except ImportError:
        pass


@dataclass
class Settings:
    """全局录制设置，持久化在 config/settings.json。

    涵盖凭证、存储目录、录制开关、视频直录、AI 解读与调度几块；改动统一走
    SettingsStore.update() 校验后整体提交，不直接改字段。
    """
    # 凭证
    sessdata: str = ""
    anon_salt: str = "meowmod-default-salt"
    # 存储
    data_dir: str = ""  # 空串=项目内 data/
    # 子目录名可配置：兼容旧版录制器的 raw/weak_label 目录布局
    records_subdir: str = "records"
    weak_subdir: str = "weak_label"
    video_subdir: str = "video"
    # 视频独立保存目录：空串=跟随 数据目录/video_subdir；
    # 非空=独立绝对路径（或相对运行目录的路径，支持 ~ 展开），视频体积大时可指向其他盘
    video_dir: str = ""
    # 运行日志目录：空串=数据目录下 logs/；非空=独立路径（支持 ~ 展开）
    log_dir: str = ""
    # 下播后自动切片：无弹幕原片与弹幕烧录版各自独立开关（默认关）与存放根目录
    clip_auto_clean: bool = False
    clip_auto_danmaku: bool = False
    clip_dir_clean: str = ""
    clip_dir_danmaku: str = ""
    # 战报输出：下播后自动生成 PNG 开关（默认关）+ 保存目录（空=数据目录下 reports/）+ 生成后命令
    auto_report: bool = False
    report_dir: str = ""
    # 自动战报落盘后执行的自定义命令；{png} 替换为战报绝对路径，空=不执行
    report_hook_cmd: str = ""
    # 动态战报输出：HTML / MP4 可分别开启，共用目录，后置脚本互不混用
    auto_animated_report: bool = False
    auto_animated_mp4: bool = False
    animated_report_dir: str = ""
    animated_report_hook_cmd: str = ""
    animated_mp4_hook_cmd: str = ""
    # 录制开关
    record_sc: bool = True               # SC（醒目留言）事件，默认录
    record_gifts: bool = False           # 礼物事件（默认不录，信息密度低）
    record_guards: bool = True           # 大航海（舰长/提督/总督），事件稀疏且计入总营收，默认录
    filter_pure_emoticon: bool = True    # 纯大表情弹幕不录（文字+表情保留）
    record_moderation: bool = True       # 房管拉黑/禁言弱标签回捞
    anonymize: bool = True               # uid 哈希 + 用户名掩码
    sanitize_text: bool = True           # 链接/@/QQ/UID/手机号脱敏
    # 按直播标题过滤场次：逗号 / 分号 / 换行分隔的关键词，空=不过滤
    title_include_keywords: str = ""
    # 视频录制（附加功能，默认关闭；还需房间自身 record_video 开关同时打开）
    video_enabled: bool = False
    video_qn: int = 10000                # 期望画质；游客/无权限时 B 站自动降档
    video_min_free_gb: int = 5           # 磁盘剩余低于该值自动停录并告警
    # AI 高能解读（OpenAI 兼容接口；Key 仅存服务端不下发浏览器）
    llm_base_url: str = ""               # 如 https://api.deepseek.com/v1
    llm_api_key: str = ""
    llm_model: str = ""                  # 如 deepseek-chat / qwen-plus / qwen2.5:14b
    llm_mode: str = "A"                  # 默认分析模式 A/C
    llm_auto_analyze: bool = False       # 场次结束后自动解读（默认手动按钮触发）
    # 邮件通知：登录失效等异常时提醒管理员；授权码仅存服务端并加密
    mail_enabled: bool = False
    mail_smtp_host: str = ""
    mail_smtp_port: int = 465
    mail_security: str = "ssl"           # ssl / starttls / none
    mail_username: str = ""
    mail_password: str = ""
    mail_from: str = ""                  # 留空使用账号本身作为发件人
    mail_to: str = ""                    # 多个收件人用逗号 / 分号 / 换行分隔
    # 调度
    offline_poll_sec: int = 45           # 未开播轮询间隔
    idle_stop_minutes: int = 0           # 全部关播 N 分钟后自动停止（0=不启用）
    auto_start: bool = True              # 服务启动后自动录制 enabled 房间
    autostart: bool = False              # 登录 Windows 后自动起服务（默认关）
    # 在线更新源：auto=两端自动测速择优，github / gitee=固定单源
    update_source: str = "auto"
    # 只在实际录制与后期任务结束后自动升级；默认关闭，避免无人确认时重启
    auto_update_idle: bool = False
    # 主界面与原生启动窗字体：空串=内置 Noto，预设 ID 或本机字体文件路径
    ui_font: str = ""
    # 后处理去重：关心用户名单（全量保留，不去重）
    # key: 纯数字=真实 UID；16 位十六进制=录制文件里的 uid_anon
    cared_users: list[dict] = field(default_factory=list)

    def data_path(self) -> Path:
        """数据根目录：data_dir 为空时落到项目内 data/。"""
        return Path(self.data_dir).expanduser() if self.data_dir else DEFAULT_DATA_DIR

    @property
    def records_dir(self) -> Path:
        """弹幕记录目录；子目录名留空时回退默认 records。"""
        return self.data_path() / (self.records_subdir.strip() or "records")

    @property
    def weak_dir(self) -> Path:
        """房管弱标签目录；子目录名留空时回退默认 weak_label。"""
        return self.data_path() / (self.weak_subdir.strip() or "weak_label")

    def video_path(self) -> Path:
        """视频落盘根目录。

        - video_dir 非空：独立目录（支持 ~ 展开），与弹幕数据目录解耦，可指向其他盘
        - 为空：跟随 数据目录 / video_subdir（向后兼容）
        """
        custom = self.video_dir.strip()
        if custom:
            return Path(custom).expanduser()
        return self.data_path() / (self.video_subdir.strip() or "video")

    def log_path(self) -> Path:
        """运行日志落盘目录。

        - log_dir 非空：独立目录（支持 ~ 展开），与数据目录解耦
        - 为空：数据目录 / logs（向后兼容）
        """
        custom = self.log_dir.strip()
        if custom:
            return Path(custom).expanduser()
        return self.data_path() / "logs"

    def clip_clean_root(self) -> Path:
        """下播自动切片的无弹幕原片根目录（其下再按主播分目录）。"""
        custom = self.clip_dir_clean.strip()
        if custom:
            return Path(custom).expanduser()
        return self.video_path() / "clips" / "clean"

    def clip_danmaku_root(self) -> Path:
        """下播自动切片的弹幕烧录版根目录（其下再按主播分目录）。"""
        custom = self.clip_dir_danmaku.strip()
        if custom:
            return Path(custom).expanduser()
        return self.video_path() / "clips" / "danmaku"

    def report_path(self) -> Path:
        """自动战报落盘目录。

        - report_dir 非空：独立目录（支持 ~ 展开），可指向其他盘
        - 为空：数据目录 / reports（向后兼容，首次生成时自动创建）
        """
        custom = self.report_dir.strip()
        if custom:
            return Path(custom).expanduser()
        return self.data_path() / "reports"

    def animated_report_path(self) -> Path:
        """动态战报目录；留空为数据目录 / animated_reports，与静态 PNG 分开。"""
        custom = self.animated_report_dir.strip()
        if custom:
            return Path(custom).expanduser()
        return self.data_path() / "animated_reports"

    def effective_sessdata(self) -> str:
        """环境变量 SESSDATA 优先（兼容 .env / 系统环境变量用法）。"""
        return os.environ.get("SESSDATA", "").strip() or self.sessdata.strip()

    def effective_salt(self) -> str:
        """匿名盐：环境变量 DANMAKU_ANON_SALT 优先，其次配置，最后内置默认。"""
        return (os.environ.get("DANMAKU_ANON_SALT", "").strip()
                or self.anon_salt.strip() or "meowmod-default-salt")

    def llm_ready(self) -> bool:
        """AI 解读三项配置是否齐全（Key 允许本地 Ollama 随意填，但字段需非空）。"""
        return bool(self.llm_base_url.strip()
                    and self.llm_api_key.strip()
                    and self.llm_model.strip())

    def mail_ready(self) -> bool:
        """邮件通知配置是否完整可用（不判断 mail_enabled 开关）。"""
        from .notify import MailConfigError, validate_mail_config

        try:
            validate_mail_config(self)
        except MailConfigError:
            return False
        return True

    def public_dict(self) -> dict:
        """给前端的视图：不回传 SESSDATA / LLM Key 明文。"""
        d = asdict(self)
        d["sessdata_set"] = bool(self.effective_sessdata())
        d.pop("sessdata", None)
        d["llm_key_set"] = bool(self.llm_api_key.strip())
        d.pop("llm_api_key", None)
        d["llm_ready"] = self.llm_ready()
        d["mail_password_set"] = bool(self.mail_password.strip())
        d.pop("mail_password", None)
        d["mail_ready"] = self.mail_ready()
        d["data_dir_effective"] = str(self.data_path())
        d["video_dir_effective"] = str(self.video_path())
        d["log_dir_effective"] = str(self.log_path())
        d["report_dir_effective"] = str(self.report_path())
        d["animated_report_dir_effective"] = str(self.animated_report_path())
        d["clip_clean_dir_effective"] = str(self.clip_clean_root())
        d["clip_danmaku_dir_effective"] = str(self.clip_danmaku_root())
        d["autostart_supported"] = autostart.is_supported()
        return d


@dataclass
class Target:
    """单个录制目标（直播间）。

    room_id 为直播间真实数字号，vup 兼作落盘目录名；下方的房间级覆盖字段为 None
    表示跟随设置页全局默认。
    """
    room_id: int
    vup: str
    enabled: bool = True
    record_video: bool = False        # 该房间是否同时录制直播视频（默认关）
    notify: bool = False              # 该房间开播时是否发送浏览器系统通知
    mail_notify: bool = False         # 该房间开播时是否发送邮件提醒（复用设置页 SMTP）
    # 房间级覆盖（None=跟随设置页全局默认）
    record_sc: bool | None = None
    record_gifts: bool | None = None
    record_guards: bool | None = None
    record_moderation: bool | None = None
    filter_pure_emoticon: bool | None = None
    anonymize: bool | None = None
    sanitize_text: bool | None = None
    video_qn: int | None = None
    llm_auto_analyze: bool | None = None
    added_at: float = field(default_factory=lambda: time.time())


class SettingsStore:
    """settings.json 的读写与校验入口，进程内单份实例。"""

    def __init__(self) -> None:
        _load_dotenv()
        self.settings = self._load()

    def _load(self) -> Settings:
        """从 settings.json 读入已知字段，并对关心名单做容错清洗；文件损坏回退默认。"""
        kwargs: dict = {}
        if SETTINGS_FILE.exists():
            try:
                raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                for k in (*_BOOL_FIELDS, *_INT_FIELDS, *_STR_FIELDS,
                          *_HOOK_STR_FIELDS, *_LLM_STR_FIELDS,
                          *_TITLE_STR_FIELDS,
                          *_SOURCE_STR_FIELDS, *_FONT_STR_FIELDS,
                          *_MAIL_STR_FIELDS, "sessdata"):
                    if k in raw:
                        kwargs[k] = raw[k]
            except (json.JSONDecodeError, OSError):
                pass
        # 关心名单做容错清洗（坏数据不影响启动）
        raw_cared = kwargs.pop("cared_users", None)
        if isinstance(raw_cared, list):
            cleaned = []
            seen = set()
            for item in raw_cared:
                if not isinstance(item, dict):
                    continue
                try:
                    key = validate_cared_key(item.get("key", ""))
                except ValueError:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                cleaned.append({
                    "key": key,
                    "note": str(item.get("note", ""))[:60],
                    "added_at": float(item.get("added_at") or time.time()),
                })
            kwargs["cared_users"] = cleaned
        for secret_field in _SECRET_FIELDS:
            value = kwargs.get(secret_field)
            if isinstance(value, str):
                kwargs[secret_field] = _decrypt_secret(value, secret_field)
        s = Settings(**kwargs)
        if s.ui_font:
            from .fonts import FONT_EXT, normalize_font_value

            try:
                s.ui_font = normalize_font_value(s.ui_font, "界面字体", FONT_EXT)
            except ValueError as exc:
                _log.warning("界面字体不可用，回退内置 Noto：%s", exc)
                s.ui_font = ""
        # SESSDATA 环境变量由 effective_sessdata() 优先读取，不复制进文件。
        env_salt = os.environ.get("DANMAKU_ANON_SALT", "").strip()
        if env_salt:
            s.anon_salt = env_salt
        return s

    def update(self, patch: dict) -> Settings:
        """合并校验更新。返回更新后的 settings。

        在副本上修改并做完全部校验，通过后才提交：任何 ValueError 都不会污染
        当前运行配置（旧实现原地改值、末尾才校验，失败会留下半截非法配置）。
        """
        s = replace(self.settings)
        for k in _BOOL_FIELDS:
            if k in patch:
                setattr(s, k, bool(patch[k]))
        # 子目录名做基础净化：只允许单层目录名，防止注入路径分隔
        _sub_defaults = {"records_subdir": "records", "weak_subdir": "weak_label",
                         "video_subdir": "video"}
        for k in _sub_defaults:
            if patch.get(k) is not None:
                v = str(patch[k]).strip().replace("/", "").replace("\\", "")
                setattr(s, k, v or _sub_defaults[k])
        for k in _INT_FIELDS:
            if patch.get(k) is not None:
                try:
                    v = int(patch[k])
                except (TypeError, ValueError):
                    raise ValueError(f"{k} 必须是整数")
                if v < 0:
                    raise ValueError(f"{k} 不能为负数")
                setattr(s, k, v if v >= 0 else 0)
        for k in ("anon_salt", "data_dir"):
            if patch.get(k) is not None:
                setattr(s, k, str(patch[k]).strip())
        if patch.get("video_dir") is not None:
            # 兼容粘贴带首尾引号的 Windows 路径
            s.video_dir = str(patch["video_dir"]).strip().strip('"').strip()
        if patch.get("log_dir") is not None:
            s.log_dir = str(patch["log_dir"]).strip().strip('"').strip()
        if patch.get("report_dir") is not None:
            s.report_dir = str(patch["report_dir"]).strip().strip('"').strip()
        if patch.get("animated_report_dir") is not None:
            s.animated_report_dir = (str(patch["animated_report_dir"])
                                     .strip().strip('"').strip())
        if patch.get("clip_dir_clean") is not None:
            s.clip_dir_clean = str(patch["clip_dir_clean"]).strip().strip('"').strip()
        if patch.get("clip_dir_danmaku") is not None:
            s.clip_dir_danmaku = (str(patch["clip_dir_danmaku"]).strip()
                                  .strip('"').strip())
        if patch.get("report_hook_cmd") is not None:
            s.report_hook_cmd = str(patch["report_hook_cmd"]).strip()
        if patch.get("animated_report_hook_cmd") is not None:
            s.animated_report_hook_cmd = str(
                patch["animated_report_hook_cmd"]).strip()
        if patch.get("animated_mp4_hook_cmd") is not None:
            s.animated_mp4_hook_cmd = str(
                patch["animated_mp4_hook_cmd"]).strip()
        if patch.get("title_include_keywords") is not None:
            s.title_include_keywords = str(
                patch["title_include_keywords"]).strip()
        for k in ("records_subdir", "weak_subdir", "video_subdir"):
            if patch.get(k) is not None:
                v = str(patch[k]).strip().replace("\\", "/").strip("/")
                # 只允许单层目录名，防止路径穿越到数据根目录之外
                if not v or "/" in v or v in (".", "..") or ":" in v:
                    raise ValueError(f"{k} 必须是单层目录名（如 raw）")
                setattr(s, k, v)
        if "sessdata" in patch and patch["sessdata"] is not None:
            val = str(patch["sessdata"]).strip()
            # 空串视为「不修改」（表单留空保存）；清空凭证请直接删 settings.json
            if val:
                s.sessdata = val
        # AI 解读配置
        if patch.get("llm_base_url") is not None:
            s.llm_base_url = str(patch["llm_base_url"]).strip().rstrip("/")
        if patch.get("llm_model") is not None:
            s.llm_model = str(patch["llm_model"]).strip()
        if patch.get("llm_api_key") is not None:
            # 空串/纯空格=保持原 Key（与 SESSDATA 相同的交互约定）
            val = str(patch["llm_api_key"]).strip()
            if val:
                s.llm_api_key = val
        if patch.get("llm_mode") is not None:
            m = str(patch["llm_mode"]).strip().upper()
            if m not in LLM_MODES:
                raise ValueError(f"AI 分析模式无效，可选：{LLM_MODES}")
            s.llm_mode = m
        if patch.get("update_source") is not None:
            src = str(patch["update_source"]).strip().lower()
            if src not in UPDATE_SOURCE_CHOICES:
                raise ValueError(f"更新源无效，可选：{UPDATE_SOURCE_CHOICES}")
            s.update_source = src
        if patch.get("ui_font") is not None:
            from .fonts import FONT_EXT, normalize_font_value

            s.ui_font = normalize_font_value(
                patch["ui_font"], "界面字体", FONT_EXT)
        # 邮件通知配置
        if patch.get("mail_smtp_host") is not None:
            s.mail_smtp_host = str(patch["mail_smtp_host"]).strip()
        if patch.get("mail_security") is not None:
            sec = str(patch["mail_security"]).strip().lower()
            if sec not in MAIL_SECURITY_CHOICES:
                raise ValueError(
                    f"邮件加密方式无效，可选：{MAIL_SECURITY_CHOICES}")
            s.mail_security = sec
        if patch.get("mail_username") is not None:
            s.mail_username = str(patch["mail_username"]).strip()
        if patch.get("mail_from") is not None:
            s.mail_from = str(patch["mail_from"]).strip()
        if patch.get("mail_to") is not None:
            s.mail_to = str(patch["mail_to"]).strip()
        if patch.get("mail_password") is not None:
            # 空串/纯空格=保持原授权码（与 SESSDATA 相同的交互约定）
            val = str(patch["mail_password"]).strip()
            if val:
                s.mail_password = val
        if not 1 <= s.mail_smtp_port <= 65535:
            raise ValueError("SMTP 端口需在 1–65535 之间")
        from .notify import (MailConfigError, is_valid_email,
                             parse_recipients, validate_mail_config)
        try:
            if s.mail_to:
                parse_recipients(s.mail_to)
            if s.mail_from and not is_valid_email(s.mail_from):
                raise MailConfigError("发件人邮箱格式不正确")
            if s.mail_enabled:
                validate_mail_config(s)
        except MailConfigError as e:
            raise ValueError(str(e))
        if s.llm_base_url and not re.match(r"^https?://", s.llm_base_url):
            raise ValueError("AI 接口地址必须以 http:// 或 https:// 开头")
        # 输出目录合法性：数据目录 + 视频/日志自定义目录（可能指向别的盘，必须可创建/可写）
        for label, p in (("数据目录", s.data_path()),
                         ("视频保存目录", s.video_path()),
                         ("日志保存目录", s.log_path()),
                         ("战报保存目录", s.report_path()),
                         ("动态战报保存目录", s.animated_report_path()),
                         ("无弹幕切片目录", s.clip_clean_root()),
                         ("弹幕切片目录", s.clip_danmaku_root())):
            try:
                p.mkdir(parents=True, exist_ok=True)
                test_file = p / ".write_test"
                test_file.write_text("x", encoding="utf-8")
                test_file.unlink(missing_ok=True)
            except OSError as e:
                raise ValueError(f"{label}不可写：{p}（{e}）")
        if s.offline_poll_sec < 10:
            s.offline_poll_sec = 10
        if s.video_qn not in VIDEO_QN_CHOICES:
            raise ValueError(f"画质档位无效，可选：{VIDEO_QN_CHOICES}")
        s.video_min_free_gb = min(max(s.video_min_free_gb, 1), 1000)
        # 启动项属于系统副作用，写完再落配置：写失败时配置保持原值，避免「显示已开、实际没生效」
        if "autostart" in patch:
            try:
                autostart.set_enabled(s.autostart)
            except OSError as e:
                raise ValueError(f"开机自启动设置失败：{e}")
        self.settings = s
        self.save()
        return s

    def save(self) -> None:
        """把当前设置原子写入 settings.json，凭证在序列化副本中加密。"""
        data = asdict(self.settings)
        for secret_field in _SECRET_FIELDS:
            value = data.get(secret_field)
            if isinstance(value, str):
                data[secret_field] = _encrypt_secret(value)
        _atomic_write_json(SETTINGS_FILE, data, private=True)

    # 关心用户名单
    def list_cared(self) -> list[dict]:
        """关心名单的列表副本（增删走 add_cared / remove_cared）。"""
        return list(self.settings.cared_users)

    def add_cared(self, key: str, note: str = "") -> dict:
        """加入关心名单并返回该条目；已存在时不给 note 会报错，给了 note 则更新备注。"""
        key = validate_cared_key(key)
        for item in self.settings.cared_users:
            if item["key"] == key:
                if note:
                    item["note"] = note[:60]
                    self.save()
                    return item
                raise ValueError("该用户已在关心名单中")
        item = {"key": key, "note": note.strip()[:60],
                "added_at": time.time()}
        self.settings.cared_users.append(item)
        self.save()
        return item

    def remove_cared(self, key: str) -> bool:
        """按 key 移除，返回是否真的删掉了（key 不存在返回 False 且不落盘）。"""
        key = str(key).strip().lower()
        before = len(self.settings.cared_users)
        self.settings.cared_users = [
            i for i in self.settings.cared_users if i["key"] != key]
        if len(self.settings.cared_users) == before:
            return False
        self.save()
        return True

    def cared_key_set(self) -> set[str]:
        """关心名单的 key 集合，供后处理去重时快速命中。"""
        return {i["key"] for i in self.settings.cared_users}


class TargetStore:
    """targets.json 的读写入口；targets 为内存列表，任何变更立即原子落盘。"""

    def __init__(self) -> None:
        self.targets: list[Target] = self._load()

    def _load(self) -> list[Target]:
        """读取 targets.json；覆盖项做宽容解析，单条坏数据跳过而非整体失败。"""
        if not TARGETS_FILE.exists():
            return []
        try:
            raw = json.loads(TARGETS_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []
        out: list[Target] = []
        for item in raw.get("targets", []):
            try:
                t = Target(
                    room_id=int(item["room_id"]),
                    vup=str(item.get("vup") or f"room_{item['room_id']}").strip(),
                    enabled=bool(item.get("enabled", True)),
                    record_video=bool(item.get("record_video", False)),
                    notify=bool(item.get("notify", False)),
                    mail_notify=bool(item.get("mail_notify", False)),
                    added_at=float(item.get("added_at") or time.time()),
                )
                # 覆盖项做宽容解析：缺失/类型错误一律视为「跟随全局」
                for k in ROOM_BOOL_OVERRIDES:
                    v = item.get(k)
                    if isinstance(v, bool):
                        setattr(t, k, v)
                qn = item.get("video_qn")
                if isinstance(qn, int) and not isinstance(qn, bool) \
                        and qn in VIDEO_QN_CHOICES:
                    t.video_qn = qn
                out.append(t)
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def save(self) -> None:
        """把目标列表原子写入 targets.json（保留 _说明 字段供手工编辑者参考）。"""
        _atomic_write_json(TARGETS_FILE, {
            "_说明": "录制目标（也可在 Web 界面「房间管理」中维护）。"
                    "room_id=直播间URL中的数字；vup=保存目录名。",
            "targets": [asdict(t) for t in self.targets],
        })

    def get(self, room_id: int) -> Target | None:
        """按 room_id 查目标，不存在返回 None。"""
        return next((t for t in self.targets if t.room_id == room_id), None)

    def add(self, room_id: int, vup: str, enabled: bool = True,
            record_video: bool = False, notify: bool = False,
            mail_notify: bool = False) -> Target:
        """新增一个目标；房间已存在时抛 ValueError。立即落盘。"""
        if self.get(room_id):
            raise ValueError(f"房间 {room_id} 已存在")
        t = Target(room_id=room_id, vup=vup or f"room_{room_id}",
                   enabled=enabled, record_video=record_video, notify=notify,
                   mail_notify=mail_notify)
        self.targets.append(t)
        self.save()
        return t

    def bulk_add(self, pairs: list[tuple[int, str]],
                 enabled: bool = True,
                 record_video: bool = False,
                 notify: bool = False
                 ) -> tuple[list[Target], list[int]]:
        """批量加入房间（单次落盘）。返回 (新增目标, 已存在被跳过的 room_id)。"""
        new: list[Target] = []
        skipped: list[int] = []
        for room_id, vup in pairs:
            if self.get(room_id):
                skipped.append(room_id)
                continue
            t = Target(room_id=room_id,
                       vup=(vup or "").strip() or f"room_{room_id}",
                       enabled=enabled, record_video=record_video,
                       notify=notify)
            self.targets.append(t)
            new.append(t)
        if new:
            self.save()
        return new, skipped

    def update(self, room_id: int, vup: str | None = None,
               enabled: bool | None = None,
               record_video: bool | None = None,
               notify: bool | None = None,
               mail_notify: bool | None = None,
               overrides: dict | None = None) -> Target:
        """按传入字段局部更新目标；overrides 经 coerce_room_overrides 校验后写入。

        房间不存在抛 KeyError；None 表示该字段不动。
        """
        t = self.get(room_id)
        if not t:
            raise KeyError(f"房间 {room_id} 不存在")
        if vup is not None:
            t.vup = vup.strip() or f"room_{room_id}"
        if enabled is not None:
            t.enabled = bool(enabled)
        if record_video is not None:
            t.record_video = bool(record_video)
        if notify is not None:
            t.notify = bool(notify)
        if mail_notify is not None:
            t.mail_notify = bool(mail_notify)
        if overrides is not None:
            clean = coerce_room_overrides(overrides)
            for k, v in clean.items():
                setattr(t, k, v)
        self.save()
        return t

    def remove(self, room_id: int) -> None:
        """删除目标（不存在时静默无操作）并落盘。"""
        self.targets = [t for t in self.targets if t.room_id != room_id]
        self.save()
