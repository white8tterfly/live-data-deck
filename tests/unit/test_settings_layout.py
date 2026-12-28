"""设置页信息架构的静态回归：页签顺序、字段归属和关心名单入口位置。"""

import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "web" / "index.html"
APP = ROOT / "web" / "app.js"
ONBOARDING = ROOT / "web" / "onboarding.js"

TABS = ["base", "record", "video", "ds", "ai", "mail", "theme", "animated", "about"]
FIELD_PANELS = {
    "base": {"setSess", "setDataDir", "setLogDir", "swAutostart", "setUiFontFile"},
    "record": {
        "setSalt", "swSc", "swGifts", "swGuards", "swEmoticon", "setTitleKeywords",
        "swModeration", "swAnon", "swSanitize", "swAutoStart", "setPoll", "setIdle",
    },
    "video": {
        "swVideoEnabled", "setVideoQn", "setVideoMinFree", "setVideoDir",
        "swClipAutoClean", "setClipDirClean", "swClipAutoDanmaku", "setClipDirDanmaku",
    },
    "ai": {"swLlmAuto", "setLlmBase", "setLlmKey", "setLlmModel"},
    "mail": {
        "swMailEnabled", "setMailHost", "setMailPort", "setMailSecurity",
        "setMailUser", "setMailPwd", "setMailFrom", "setMailTo",
    },
    "theme": {"swAutoReport", "setReportDir", "setReportHook"},
    "animated": {
        "swAutoAnimatedReport", "swAutoAnimatedMp4", "setAnimatedReportDir",
        "setAnimatedReportHook", "setAnimatedMp4Hook",
    },
    "about": {"setUpdateSource", "auto-update-idle"},
}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
             "meta", "param", "source", "track", "wbr"}


class LayoutParser(HTMLParser):
    """记录节点入栈时的祖先信息，不构建完整文本树。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.nodes = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        panel = next((ancestor_attrs.get("data-panel")
                      for _, ancestor_attrs in reversed(self.stack)
                      if ancestor_attrs.get("data-panel")), None)
        classes = set((attr_map.get("class") or "").split())
        node = {"tag": tag, "attrs": attr_map, "panel": panel,
                "classes": classes, "ancestors": list(self.stack)}
        self.nodes.append(node)
        if tag not in VOID_TAGS:
            self.stack.append((tag, attr_map))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.stack.pop()

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return


def parse_index():
    parser = LayoutParser()
    parser.feed(INDEX.read_text(encoding="utf-8"))
    return parser.nodes


def test_settings_tabs_and_panels_have_fixed_order():
    nodes = parse_index()
    tabs = [n["attrs"]["data-tab"] for n in nodes
            if "st-tab" in n["classes"] and "data-tab" in n["attrs"]]
    panels = [n["attrs"]["data-panel"] for n in nodes if "data-panel" in n["attrs"]]
    assert tabs == TABS
    assert panels == TABS
    assert "cared" not in tabs
    assert "cared" not in panels


def test_every_unified_settings_field_stays_in_its_expected_panel():
    nodes = parse_index()
    by_id = {}
    for node in nodes:
        node_id = node["attrs"].get("id")
        if node_id:
            assert node_id not in by_id, f"重复元素 ID：{node_id}"
            by_id[node_id] = node

    field_source = re.search(r"const SETTINGS_FIELDS = \[(.*?)\];",
                             APP.read_text(encoding="utf-8"), re.S).group(1)
    fields = set(re.findall(r"'#([\w-]+)'", field_source))
    expected = set().union(*FIELD_PANELS.values())
    assert fields == expected

    for panel, ids in FIELD_PANELS.items():
        for element_id in ids:
            assert element_id in by_id, f"缺少控件：{element_id}"
            assert by_id[element_id]["panel"] == panel, element_id

    for element_id in ("llmModeA", "llmModeC"):
        if element_id in by_id:
            assert by_id[element_id]["panel"] == "ai"


def test_cared_list_lives_in_analysis_dedup_area_as_dialog():
    nodes = parse_index()
    by_id = {n["attrs"]["id"]: n for n in nodes if "id" in n["attrs"]}
    manage = by_id["btnManageCared"]
    assert manage["panel"] is None
    assert any("dedup-box" in attrs.get("class", "").split()
               for _, attrs in manage["ancestors"])
    assert manage["attrs"].get("aria-haspopup") == "dialog"

    for element_id in ("caredMask", "caredTitle", "caredClose", "caredKey",
                       "caredNote", "btnAddCared", "caredTable", "caredEmpty",
                       "caredCount"):
        assert element_id in by_id, f"缺少关心名单元素：{element_id}"
    assert by_id["caredMask"]["panel"] is None
    assert by_id["caredMask"]["attrs"].get("hidden") is None
    assert by_id["caredTable"]["panel"] is None


def test_style_panels_use_the_shared_bottom_save_bar():
    nodes = parse_index()
    by_id = {n["attrs"]["id"]: n for n in nodes if "id" in n["attrs"]}
    for removed in ("btnDsSave", "btnThSave", "btnAthSave"):
        assert removed not in by_id
    assert by_id["btnSaveSettings"]["panel"] is None
    save_html = INDEX.read_text(encoding="utf-8")
    assert 'id="btnSaveSettings" type="button">保存配置</button>' in save_html
    assert "ds-canvas-modes" in save_html
    assert by_id["dsCanvasModeAuto"]["attrs"]["name"] == "dsCanvasMode"

    app = APP.read_text(encoding="utf-8")
    for endpoint in ("/api/report-theme", "/api/animated-report-theme",
                     "/api/danmaku-style"):
        assert endpoint in app
    assert "discardAllSettings" in app
    assert "rememberSavedStyle" in app
    animated = (ROOT / "web" / "animated-report-settings.js").read_text(encoding="utf-8")
    assert "btnAthSave" not in animated
    assert "method: 'DELETE'" not in animated


def test_onboarding_uses_record_tab_and_no_removed_cared_tab():
    source = ONBOARDING.read_text(encoding="utf-8")
    assert "tab: 'record'" in source
    assert "tab: 'cared'" not in source
    assert "设置 · 基本设置" in source
    assert "设置 · 录制设置" in source
