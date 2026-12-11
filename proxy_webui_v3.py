# -*- coding: utf-8 -*-
"""
proxy_webui_v3.py —— 缤纷颜色 AI 代理 · v3
架构原则（与 v2 的根本区别）：
  1) 原始字节优先：先无条件保存请求/响应的原始字节与头部，再尝试解析；解析失败照样可见。
  2) 替换永不错位：新报文 = 原文[0:span_start] + 新片段 + 原文[span_end:]，除该区间外逐字节相同。
  3) 边界语义三选一，不混用：anchors(锚点对/闭区间) / literal(整串字面) / path(结构路径)。
  4) 请求侧原子：整包拼好再一次性 POST，绝不边发边改、绝不追加。
  5) fail-open：任一条规则出错只跳过该条，转发仍用原文。

数据区：binfenconfig/（config.ini = 表单默认值+全局设置，rules.json = 规则列表）
       binfentext/（单条规则 ini，用于导出/导入/批量导入与跨机分享）
"""
import os
import re
import io
import json
import time
import copy
import logging
import ipaddress
import threading
import webbrowser
import configparser
import requests
from flask import Flask, request, Response, jsonify

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "binfenconfig")
CONFIG_FILE = os.path.join(DATA_DIR, "config.ini")
RULES_FILE = os.path.join(DATA_DIR, "rules.json")
DEVICES_FILE = os.path.join(DATA_DIR, "devices.json")
GPU_CONFIG_FILE = os.path.join(DATA_DIR, "gpu_throttle.ini")
EXPORT_DIR = os.path.join(DATA_DIR, "export")
TEXT_DIR = os.path.join(BASE_DIR, "binfentext")      # 单条规则 ini（导出/导入/批量导入）
UI_FILE = os.path.join(BASE_DIR, "webui_v3.html")

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 4010
UPSTREAM = "http://127.0.0.1:11434/v1"
LOOPBACK_IPS = {"127.0.0.1", "::1", "localhost", "0:0:0:0:0:0:0:1"}

DEBUG = True                 # 控制台详细模式（WebUI 可切）
PRINT_RAW_SSE = False        # 是否逐帧打印原始 SSE（默认只打重建后的完整回文）
EX_BUF_SIZE = 20             # 报文环形缓冲条数

DEFAULT_BLOCK_START = "## 守住世界观"
DEFAULT_BLOCK_END = "## 角色属性"

# ---- 规则表单默认值（写入 config.ini 的 [rule_default] 段）----
RULE_DEFAULTS = {
    "name": "世界书",
    "enabled": True,
    "side": "request",          # 作用域：request 请求侧 / response 响应侧
    "mode": "anchors",          # 边界方式：anchors 锚点对 / literal 整串字面 / path 结构路径
    "target": "content",        # 回文目标：content 正文 / tool_arguments tool_calls 参数
    "match_type": "model",
    "match_value": "",
    "scope": "all",
    "use_regex": False,
    "block_start": DEFAULT_BLOCK_START,
    "block_end": DEFAULT_BLOCK_END,
    "keep_marks": True,
    "require_keywords": "",
    "find": "",
    "replace": "",
    "replace_all": False,
    "path": "",
    "value": None,
    "filter_key": "",
    "filter_value": "",
    "call_filter_key": "",
    "call_filter_value": "",
    "inner": False,
    "comment": "",
    "persona_text": "",
}
# ---- 上游/外援（[upstream] 段）----
UPSTREAM_DEFAULTS = {"api_base": "", "api_key": "", "api_model": ""}
# ---- 代理自身（[proxy] 段）----
PROXY_DEFAULTS = {
    "listen_host": LISTEN_HOST,
    "listen_port": LISTEN_PORT,
    "console_debug": True,
    "print_raw_sse": False,
    "ex_buf_size": EX_BUF_SIZE,
}
DEFAULT_CONFIG = dict(RULE_DEFAULTS)
DEFAULT_CONFIG.update(PROXY_DEFAULTS)
DEFAULT_CONFIG.update(UPSTREAM_DEFAULTS)

# 布尔键写入统一 1/0（读取兼容 true/false/是/否）；整数键走 int
_BOOL_KEYS = ("use_regex", "enabled", "keep_marks", "console_debug",
              "print_raw_sse", "inner", "replace_all")
_INT_KEYS = ("listen_port", "ex_buf_size")

_lock = threading.RLock()
app = Flask(__name__)


class _ApiAccessLogFilter(logging.Filter):
    """界面每 5 秒轮询 /api/*，会把控制台刷满；只过滤这些行，/v1/* 的访问日志照常保留。"""

    def filter(self, record):
        try:
            return "/api/" not in record.getMessage()
        except Exception:
            return True


logging.getLogger("werkzeug").addFilter(_ApiAccessLogFilter())

RUN_HOST = LISTEN_HOST
RUN_PORT = LISTEN_PORT


# ============================================================
# 基础工具
# ============================================================
def _to_bool(v):
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on", "是")


def safe_filename(name):
    for ch in '\\/:*?"<>|':
        name = name.replace(ch, "_")
    return (name or "").strip() or "worldbook"


def _ensure_dirs():
    with _lock:
        os.makedirs(DATA_DIR, exist_ok=True)
        os.makedirs(EXPORT_DIR, exist_ok=True)
        os.makedirs(TEXT_DIR, exist_ok=True)


# ============================================================
# 配置：config.ini（三段式 + 每个键一行说明 + 旧键兼容读）
# ============================================================
# 内部键 → 配置文件里的键名（规则键不映射，与 rules.json 一字不差）
_GLOBAL_INI = {
    "listen_host": "proxy_listen_host",
    "listen_port": "proxy_listen_port",
    "console_debug": "proxy_console_detail",
    "print_raw_sse": "proxy_print_raw_sse",
    "ex_buf_size": "proxy_exchange_buffer",
    "api_base": "upstream_api_base",
    "api_key": "upstream_api_key",
    "api_model": "upstream_api_model",
}
_INI_TO_KEY = {v: k for k, v in _GLOBAL_INI.items()}

# 旧键名（v2 / v3 早期写法）：只做读取兼容，程序永不写回
_LEGACY_INI_ALIAS = {
    "api_base": "api_base", "api_key": "api_key", "api_model": "api_model",
    "listen_host": "listen_host", "listen_port": "listen_port",
    "console_debug": "console_debug", "console_mode": "console_debug",
    "print_raw_sse": "print_raw_sse", "ex_buf_size": "ex_buf_size",
}

# [rule_default] 键顺序 = 写入顺序 = 导出 ini 的键顺序
_RULE_INI_META = [
    ("规则名称（同时作为“导出为ini”的文件名）", "name"),
    ("启用（1 启用 / 0 停用）", "enabled"),
    ("作用域 —— request 请求侧(发给模型) / response 响应侧(模型回文)", "side"),
    ("边界方式 —— anchors 锚点对 / literal 整串字面 / path 结构路径", "mode"),
    ("回文目标（仅响应侧有效）—— content 正文 / tool_arguments tool_calls参数", "target"),
    ("匹配方式 —— none 无门禁 / keyword 消息关键词 / model 按model字段", "match_type"),
    ("匹配值（关键词逗号分隔；开了正则就按正则）", "match_value"),
    ("匹配范围（仅 keyword 模式）—— all 全部消息 / system 仅system / user 仅user", "scope"),
    ("使用正则（1 是 / 0 否）", "use_regex"),
    ("区间起始标记（anchors 模式）", "block_start"),
    ("区间结束标记（anchors 模式）", "block_end"),
    ("替换方式 —— 1 保留起止标记(只换中间) / 0 连起止标记整段替换", "keep_marks"),
    ("区间内必含关键词（AND，全部出现才替换；逗号/顿号分隔）", "require_keywords"),
    ("查找串（literal 模式，逐字节，引号空格都算原文）", "find"),
    ("替换为（literal 模式）", "replace"),
    ("出现多处时 —— 0 不改(报不唯一) / 1 全部替换", "replace_all"),
    ("路径（path 模式，如 tools[0].function；解包内层写 外层|内层）", "path"),
    ("路径筛选键 —— 路径里带 [*] 时，按元素里的哪个键挑（如 .function.name）", "filter_key"),
    ("路径筛选值 —— 该键必须等于的值（如 analyze；匹配上就覆写整个元素）", "filter_value"),
    ("新值（path 模式，JSON 字面量；字符串带引号；此处存单行 JSON）", "value"),
    ("解包被转义的 JSON —— 1 是(arguments 等) / 0 否", "inner"),
    ("调用条件键 —— 流式改 arguments 时，按当前调用对象里的哪个键判断（相对写法，如 .function.name；留空＝每个调用都改）", "call_filter_key"),
    ("调用条件值 —— 该键必须等于什么（如 analyze；键写 .type 时可填 function 之类）", "call_filter_value"),
    ("规则备注（无 WebUI 控件）", "comment"),
]
RULE_INI_FIELDS = [k for _, k in _RULE_INI_META]

_PROXY_INI_META = [
    ("修改服务地址 / 端口 → 监听地址（127.0.0.1 仅本机，0.0.0.0 局域网）", "listen_host"),
    ("修改服务地址 / 端口 → 监听端口（改完需重启程序）", "listen_port"),
    ("控制台输出模式（1 详细调试 / 0 精简）", "console_debug"),
    ("无 WebUI 控件：逐帧打印原始 SSE（排查流式问题用）", "print_raw_sse"),
    ("无 WebUI 控件：最新报文捕获缓存条数", "ex_buf_size"),
]
_UPSTREAM_INI_META = [
    ("外援API → 接口地址（OpenAI 兼容，如 http://127.0.0.1:8095/v1）", "api_base"),
    ("外援API → API密钥", "api_key"),
    ("外援API → 外援模型名（非空则覆盖报文里的 model）", "api_model"),
]


def _ini_key_to_internal(key):
    """配置文件里的键名 → 内部键名；不认识的返回 None。"""
    key = (key or "").strip()
    if key in _INI_TO_KEY:
        return _INI_TO_KEY[key]
    if key in _LEGACY_INI_ALIAS:
        return _LEGACY_INI_ALIAS[key]
    if key in RULE_INI_FIELDS or key == "persona_text":
        return key
    return None


def _load_value_text(raw):
    """「新值」列：先按 JSON 解析；失败就按原文当字符串（方便只敲 analyze_v2）。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return raw


def _dump_value_text(v):
    """「新值」列 → 单行文本，保证 INI 里不出现换行。"""
    if v is None:
        return "null"
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    try:
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return json.dumps(str(v), ensure_ascii=False)


def _coerce_value(key, raw):
    raw = (raw or "").strip()
    if key in _BOOL_KEYS:
        return _to_bool(raw)
    if key in _INT_KEYS:
        try:
            return int(raw)
        except ValueError:
            return DEFAULT_CONFIG.get(key)
    if key == "value":
        return _load_value_text(raw)
    return raw


def parse_ini_text(text):
    """解析 config.ini / 单条规则 ini：忽略段名、支持 <<<>>> 多行块、兼容旧键名。"""
    cfg = dict(DEFAULT_CONFIG)
    lines = (text or "").splitlines()
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if not s or s.startswith(";") or s.startswith("#"):
            i += 1
            continue
        # 多行块：key = <<< ... >>>
        if "=" in s and "<<" in s.split("=", 1)[1]:
            key = _ini_key_to_internal(s.split("=", 1)[0])
            if key:
                block = []
                i += 1
                while i < len(lines) and lines[i].strip() != ">>>":
                    block.append(lines[i])
                    i += 1
                cfg[key] = "\n".join(block)
            i += 1
            continue
        if "=" in s:
            k, _, v = s.partition("=")
            key = _ini_key_to_internal(k)
            if key:
                cfg[key] = _coerce_value(key, v)
        i += 1
    return cfg


def _ini_scalar_text(key, cfg):
    v = cfg.get(key, DEFAULT_CONFIG.get(key, ""))
    if key in _BOOL_KEYS:
        return "1" if _to_bool(v) else "0"
    if key == "value":
        return _dump_value_text(v)
    return "" if v is None else str(v)


def _render_section(title, meta, cfg, commented=False):
    out = ["", "[%s]" % title]
    for comment, key in meta:
        prefix = "; " if commented else "; WebUI："
        out.append("%s%s" % (prefix, comment))
        out.append("%s = %s" % (_GLOBAL_INI.get(key, key), _ini_scalar_text(key, cfg)))
    return out


def render_ini_text(cfg):
    """生成 config.ini：三段 + 每键一行说明 + persona_text 多行块（只写一次）。"""
    out = [
        "; ============ 缤纷颜色 AI代理 v3 · 配置文件 ============",
        "; 本文件 = WebUI 上“当前表单那一套值” + 全局设置",
        "; 实际生效的多条规则在 binfenconfig/rules.json，不在本文件",
        "; 规则键名与 rules.json 完全相同；布尔统一 1/0；注释只整行写，不要写行尾",
    ]
    out += _render_section("proxy", _PROXY_INI_META, cfg)
    out += _render_section("upstream", _UPSTREAM_INI_META, cfg)
    out += _render_section("rule_default", _RULE_INI_META, cfg)
    out.append("")
    out.append("; 替换进去的人设文本（anchors 模式；起止标记之间的整块换成这段）")
    out.append("persona_text = <<<")
    out.extend((cfg.get("persona_text") or "").splitlines() or [""])
    out.append(">>>")
    return "\n".join(out) + "\n"


def read_config():
    _ensure_dirs()
    if not os.path.exists(CONFIG_FILE):
        write_config(dict(DEFAULT_CONFIG))
    try:
        with io.open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return parse_ini_text(f.read())
    except Exception:
        return dict(DEFAULT_CONFIG)


def write_config(cfg):
    _ensure_dirs()
    with _lock:
        with io.open(CONFIG_FILE, "w", encoding="utf-8") as f:
            f.write(render_ini_text(cfg))


# ============================================================
# 规则存储与归一化
# ============================================================
RULE_KEYS = [
    "id", "name", "enabled", "side", "mode", "target",
    "match_type", "match_value", "scope", "use_regex",
    "block_start", "block_end", "keep_marks", "require_keywords", "persona_text",
    "find", "replace", "path", "value", "inner", "replace_all", "comment",
    "filter_key", "filter_value", "call_filter_key", "call_filter_value",
]

# 每条模式只允许带自己那套"替换内容"字段；别的模式的残留一律清空——
# 否则一条 path 规则里躺着人设块，哪天把 mode 一改就"暗改"成另一套行为。
MODE_FIELDS = {
    "literal": ("find", "replace", "replace_all"),
    "anchors": ("block_start", "block_end", "keep_marks", "require_keywords", "persona_text"),
    "path": ("path", "filter_key", "filter_value", "value", "inner",
             "call_filter_key", "call_filter_value"),
}
MODE_BLANKS = {
    "find": "", "replace": "", "replace_all": False,
    "block_start": "", "block_end": "", "keep_marks": True,
    "require_keywords": "", "persona_text": "",
    "path": "", "filter_key": "", "filter_value": "", "value": None, "inner": False,
    "call_filter_key": "", "call_filter_value": "",
}


def _strip_inactive(rule):
    """把不属于当前模式的替换字段清空；只动"哪套内容"，不动门禁/开关/名字。"""
    keep = MODE_FIELDS.get(rule.get("mode") or "anchors") or ()
    for k, blank in MODE_BLANKS.items():
        if k not in keep:
            rule[k] = blank
    return rule


def norm_rule(r):
    """把规则归一化：补齐 v3 字段，兼容 v2 的老字段。"""
    if not isinstance(r, dict):
        return None
    out = {k: r.get(k) for k in RULE_KEYS}
    out["id"] = str(r.get("id") or ("r" + str(int(time.time() * 1000)) + str(id(r))[-4:]))
    out["name"] = str(r.get("name") or "").strip()
    out["enabled"] = _to_bool(r.get("enabled", True))
    out["side"] = r.get("side") if r.get("side") in ("request", "response") else "request"
    out["mode"] = r.get("mode") if r.get("mode") in ("anchors", "literal", "path") else "anchors"
    out["target"] = r.get("target") if r.get("target") in ("content", "tool_arguments") else "content"
    out["match_type"] = r.get("match_type") or "none"
    out["match_value"] = str(r.get("match_value") or "")
    out["scope"] = r.get("scope") or "all"
    out["use_regex"] = _to_bool(r.get("use_regex", False))
    out["block_start"] = str(r.get("block_start") or DEFAULT_BLOCK_START)
    out["block_end"] = str(r.get("block_end") or DEFAULT_BLOCK_END)
    out["keep_marks"] = _to_bool(r.get("keep_marks", True))
    out["require_keywords"] = str(r.get("require_keywords") or "")
    out["persona_text"] = r.get("persona_text") or ""
    out["find"] = r.get("find") or ""
    out["replace"] = r.get("replace") or ""
    out["path"] = r.get("path") or ""
    out["value"] = r.get("value", None)
    out["inner"] = _to_bool(r.get("inner", False))
    out["replace_all"] = _to_bool(r.get("replace_all", False))
    out["comment"] = str(r.get("comment") or "")
    out["filter_key"] = str(r.get("filter_key") or "")
    out["filter_value"] = "" if r.get("filter_value") is None else str(r.get("filter_value"))
    # 调用条件：开放式「相对键 = 值」，不绑定 function.name。
    # 老字段 call_name 兼容迁移成 call_filter_key=".function.name"。
    ck = str(r.get("call_filter_key") or "").strip()
    cv = "" if r.get("call_filter_value") is None else str(r.get("call_filter_value"))
    legacy = str(r.get("call_name") or "").strip()
    if not ck and legacy:
        ck, cv = ".function.name", legacy
    out["call_filter_key"] = ck
    out["call_filter_value"] = cv
    return _strip_inactive(out)


def load_rules():
    _ensure_dirs()
    with _lock:
        if not os.path.exists(RULES_FILE):
            return []
        try:
            with io.open(RULES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                return []
            return [r for r in (norm_rule(x) for x in data) if r]
        except Exception:
            return []


def save_rules(rules):
    _ensure_dirs()
    with _lock:
        clean = [r for r in (norm_rule(x) for x in (rules or [])) if r]
        tmp = RULES_FILE + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
        os.replace(tmp, RULES_FILE)


# ============================================================
# 设备（局域网按 IP 分流）：v3 用 JSON 存储，接口形状与 v2 一致
# ============================================================
_last_seen = {}


def load_devices():
    _ensure_dirs()
    with _lock:
        if not os.path.exists(DEVICES_FILE):
            return []
        try:
            with io.open(DEVICES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except Exception:
            return []


def save_devices(devices):
    _ensure_dirs()
    with _lock:
        tmp = DEVICES_FILE + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump(devices, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DEVICES_FILE)


def _ip_matches(pattern, ip):
    pattern = (pattern or "").strip()
    if not pattern or not ip:
        return False
    try:
        if "/" in pattern:
            return ipaddress.ip_address(ip) in ipaddress.ip_network(pattern, strict=False)
        return ipaddress.ip_address(ip) == ipaddress.ip_address(pattern)
    except ValueError:
        return pattern == ip


def find_device(ip):
    for d in load_devices():
        if d.get("enabled", True) and _ip_matches(str(d.get("ip", "")), (ip or "").strip()):
            return d
    return None


# ============================================================
# 载荷分类：文本 / 二进制 / 未知（判错不丢数据，只是展示方式不同）
# ============================================================
_TEXT_CT_PREFIXES = ("text/", "application/json", "application/x-ndjson",
                     "application/x-www-form-urlencoded", "application/xml",
                     "application/javascript", "application/graphql")
_BINARY_CT_PREFIXES = ("image/", "audio/", "video/", "application/octet-stream",
                       "application/grpc", "multipart/", "application/zip",
                       "application/pdf", "font/")


def _printable_ratio(s):
    if not s:
        return 1.0
    bad = 0
    for ch in s[:4096]:
        o = ord(ch)
        if o < 9 or (13 < o < 32) or o == 127:
            bad += 1
    return 1.0 - (bad / float(min(len(s), 4096)))


def classify_bytes(raw, content_type=""):
    """
    返回 dict: kind = text|binary|unknown, text = str|None, enc = 编码名, note = 说明
    判据顺序：Content-Type 优先 → UTF-8 严格 → GB18030 严格 + 可打印率 → 未知。
    无论哪种结果，raw 都会被完整保留（调用方负责存储）。
    """
    ct = (content_type or "").split(";")[0].strip().lower()
    if not raw:
        return {"kind": "text", "text": "", "enc": "", "note": "空载荷"}
    if ct.startswith(_BINARY_CT_PREFIXES):
        return {"kind": "binary", "text": None, "enc": "", "note": "Content-Type=%s" % ct}
    try:
        s = raw.decode("utf-8")
        return {"kind": "text", "text": s, "enc": "utf-8", "note": ""}
    except UnicodeDecodeError:
        pass
    try:
        s = raw.decode("gb18030")
        if _printable_ratio(s) >= 0.85:
            return {"kind": "text", "text": s, "enc": "gb18030", "note": "非 UTF-8，按 GB18030 解读"}
    except UnicodeDecodeError:
        pass
    lead = raw[:64]
    try:
        head = lead.decode("utf-8", "backslashreplace")
    except Exception:
        head = repr(lead)
    return {"kind": "unknown", "text": None, "enc": "",
            "note": "无法按文本解码，前64字节: %s" % head}


def _looks_like_big_blob(s):
    """超长 base64 / data URI：对分析无意义，展示时截断。"""
    if not isinstance(s, str) or len(s) < 4096:
        return False
    core = s[:4096]
    if core.startswith("data:") and "base64," in core[:80]:
        return True
    sample = re.sub(r"[\s]", "", s[:2048])
    if len(sample) < 1000:
        return False
    return re.fullmatch(r"[A-Za-z0-9+/=_-]+", sample) is not None


def short_blob(s, limit=96):
    return "%s…(已省略 %d 字节)" % (s[:limit], len(s) - limit)


# ============================================================
# JSON 位置扫描器：拿到每个值的精确字节区间（为"不错位"服务）
# ============================================================
class JNode(object):
    __slots__ = ("kind", "start", "end", "members", "items", "text")

    def __init__(self, kind, start):
        self.kind = kind
        self.start = start
        self.end = start
        self.members = []      # [(key, key_start, key_end, node)]
        self.items = []
        self.text = None

    def key_node(self, name):
        for k, ks, ke, child in self.members:
            if k == name:
                return child
        return None


def _skip_ws(t, i):
    n = len(t)
    while i < n and t[i] in " \t\r\n":
        i += 1
    return i


def _scan_string_end(t, i):
    n = len(t)
    j = i + 1
    while j < n:
        c = t[j]
        if c == "\\":
            j += 2
            continue
        if c == '"':
            return j + 1
        j += 1
    raise ValueError("字符串未闭合")


def _scan_value(t, i):
    i = _skip_ws(t, i)
    if i >= len(t):
        raise ValueError("值缺失")
    c = t[i]
    if c == '"':
        e = _scan_string_end(t, i)
        node = JNode("string", i)
        node.end = e
        node.text = json.loads(t[i:e])
        return node, e
    if c == "{":
        node = JNode("object", i)
        j = _skip_ws(t, i + 1)
        if j < len(t) and t[j] == "}":
            node.end = j + 1
            return node, j + 1
        while True:
            j = _skip_ws(t, j)
            if j >= len(t) or t[j] != '"':
                raise ValueError("对象键名缺失 @%d" % j)
            ks = j
            ke = _scan_string_end(t, j)
            key = json.loads(t[ks:ke])
            j = _skip_ws(t, ke)
            if j >= len(t) or t[j] != ":":
                raise ValueError("缺少冒号 @%d" % j)
            child, j2 = _scan_value(t, j + 1)
            node.members.append((key, ks, ke, child))
            j = _skip_ws(t, j2)
            if j >= len(t):
                raise ValueError("对象未闭合")
            if t[j] == ",":
                j += 1
                continue
            if t[j] == "}":
                node.end = j + 1
                return node, j + 1
            raise ValueError("对象分隔符异常 @%d" % j)
    if c == "[":
        node = JNode("array", i)
        j = _skip_ws(t, i + 1)
        if j < len(t) and t[j] == "]":
            node.end = j + 1
            return node, j + 1
        while True:
            child, j2 = _scan_value(t, j)
            node.items.append(child)
            j = _skip_ws(t, j2)
            if j >= len(t):
                raise ValueError("数组未闭合")
            if t[j] == ",":
                j += 1
                continue
            if t[j] == "]":
                node.end = j + 1
                return node, j + 1
            raise ValueError("数组分隔符异常 @%d" % j)
    # number / true / false / null
    j = i
    n = len(t)
    while j < n and t[j] not in ",]} \t\r\n":
        j += 1
    node = JNode("scalar", i)
    node.end = j
    raw = t[i:j]
    try:
        node.text = json.loads(raw)
    except Exception:
        node.text = raw
        node.kind = "invalid"
    return node, j


def scan_json(text):
    node, _ = _scan_value(text, 0)
    return node


def parse_path(path):
    """支持 a.b[0].c 与 a[*].b 两种写法。"""
    toks = []
    for seg in (path or "").split("."):
        seg = seg.strip()
        if not seg:
            continue
        m = re.match(r"^([^\[\]]*)((?:\[\d+\]|\[\*\])*)$", seg)
        if not m:
            raise ValueError("路径片段不合法: %s" % seg)
        name, brackets = m.group(1), m.group(2)
        if name:
            toks.append(name)
        for b in re.findall(r"\[(\d+|\*)\]", brackets or ""):
            toks.append(b)
    return toks


def resolve_path(node, toks):
    if not toks:
        return [node]
    head, rest = toks[0], toks[1:]
    out = []
    if node.kind == "object":
        child = node.key_node(head)
        if child is not None:
            out.extend(resolve_path(child, rest))
    elif node.kind == "array":
        if head == "*":
            for it in node.items:
                out.extend(resolve_path(it, rest))
        elif head.isdigit():
            idx = int(head)
            if 0 <= idx < len(node.items):
                out.extend(resolve_path(node.items[idx], rest))
    return out

# ============================================================
# 替换引擎：三种边界语义 + 区间切片（这是"不错位"的唯一实现方式）
# ============================================================
def splice(text, start, end, new):
    """只切一刀：前缀 + 新片段 + 后缀。结构完整性由"其余字节原样"保证。"""
    return text[:start] + new + text[end:]


def _json_text_of(value):
    """把新值渲染成 JSON 文本。用紧凑分隔符（`,:` 不带空格），
    与 agent 实际发出的紧凑报文一致，避免"只改两个字段却让整段每处冒号都多一个空格"。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _gate_ok(rule, ctx, text):
    mt = rule.get("match_type") or "none"
    mv = (rule.get("match_value") or "").strip()
    if mt in ("none", ""):
        return True
    if not mv:
        return True
    if mt == "model":
        model = str(ctx.get("model") or "")
        return mv.lower() in model.lower()
    if mt == "keyword":
        if rule.get("use_regex"):
            try:
                return re.search(mv, text) is not None
            except re.error:
                return False
        words = [w.strip() for w in re.split(r"[,\u3001;\uff1b]", mv) if w.strip()]
        return any(w in text for w in words)
    return True


def _make_record(rule, status, detail, old=None, new=None, span=None):
    return {
        "id": rule.get("id"),
        "name": rule.get("name") or "(未命名)",
        "side": rule.get("side"),
        "mode": rule.get("mode"),
        "status": status,          # hit / miss / error / skip
        "detail": detail,
        "old": old,
        "new": new,
        "span": span,
    }


def _apply_literal(text, rule):
    find = rule.get("find") or ""
    if not find:
        return text, _make_record(rule, "error", "字面模式缺少查找串")
    cnt = text.count(find)
    if cnt == 0:
        return text, _make_record(rule, "miss", "未找到字面串")
    if cnt > 1 and not rule.get("replace_all"):
        return text, _make_record(rule, "error",
                                  "字面串出现 %d 次，不唯一（如本意全改请勾选'全部替换'）" % cnt)
    new = rule.get("replace") or ""
    idx = text.find(find)
    out = splice(text, idx, idx + len(find), new)
    rec = _make_record(rule, "hit", "字面替换 %d 处" % cnt, find, new, [idx, idx + len(find)])
    rec["new_len"] = len(new)
    return out, rec


def _string_leaves(node, out):
    if node.kind == "string":
        out.append(node)
        return
    if node.kind == "object":
        for _, _, _, child in node.members:
            _string_leaves(child, out)
    elif node.kind == "array":
        for it in node.items:
            _string_leaves(it, out)


def _apply_anchors(text, rule):
    start = rule.get("block_start") or ""
    end = rule.get("block_end") or ""
    persona = rule.get("persona_text") or ""
    if not start or not end or not persona:
        return text, _make_record(rule, "error", "锚点模式缺少起止标记或替换文本")
    required = [k.strip() for k in re.split(r"[,\u3001;\uff1b]", rule.get("require_keywords") or "") if k.strip()]

    # 关键：JSON 报文里的多行文档是"转义后"的（真实换行变成 \n 两个字符）。
    # 直接在原文上按标记切会切错，所以先解出字符串值、在解码文本上定位，
    # 改完只把该字段这一段按 JSON 规则重新转义写回，其余字节一个不动。
    leaves = []
    try:
        root = scan_json(text)
        _string_leaves(root, leaves)
    except Exception:
        leaves = []

    if leaves:
        hits = [n for n in leaves if start in (n.text or "")]
        if len(hits) == 0:
            return text, _make_record(rule, "miss", "起始标记未出现在任何文本字段")
        if len(hits) > 1:
            return text, _make_record(rule, "error",
                                      "起始标记出现在 %d 个字段，不唯一" % len(hits))
        node = hits[0]
        body = node.text or ""
        sc = body.count(start)
        if sc > 1:
            return text, _make_record(rule, "error",
                                      "起始标记在同一字段出现 %d 次，不唯一" % sc)
        s_idx = body.find(start)
        e_idx = body.find(end, s_idx + len(start))
        if e_idx < 0:
            return text, _make_record(rule, "miss", "起始标记之后找不到结束标记")
        seg = body[s_idx:e_idx + len(end)]
        if required and not all(k in seg for k in required):
            return text, _make_record(rule, "miss", "区间内缺少必含关键词: %s" % ",".join(required))
        if rule.get("keep_marks", True):
            a, b = s_idx + len(start), e_idx
        else:
            a, b = s_idx, e_idx + len(end)
        old_seg = body[a:b]
        new_body = splice(body, a, b, persona)
        new_json = json.dumps(new_body, ensure_ascii=False)
        out = splice(text, node.start, node.end, new_json)
        # 外延要落在"真正被改的那一小段"上：把解码后的区间起点换算到转义后的报文坐标
        # （JSON 转义是逐字符的，所以前缀的转义长度可以直接累加）
        esc_prefix = len(json.dumps(new_body[:a], ensure_ascii=False)) - 2
        esc_old = len(json.dumps(old_seg, ensure_ascii=False)) - 2
        esc_new = len(json.dumps(persona, ensure_ascii=False)) - 2
        p_start = node.start + 1 + esc_prefix     # +1 跳过开头的引号
        rec = _make_record(rule, "hit", "锚点替换（字段解码后定位，再整体重新转义）",
                           old_seg, persona, [p_start, p_start + esc_old])
        rec["new_len"] = esc_new
        return out, rec

    # 非 JSON 文本体（纯文本 / 半结构化）：直接在原文上按标记定位
    sc = text.count(start)
    if sc == 0:
        return text, _make_record(rule, "miss", "起始标记未出现")
    if sc > 1:
        return text, _make_record(rule, "error", "起始标记出现 %d 次，不唯一" % sc)
    s_idx = text.find(start)
    e_idx = text.find(end, s_idx + len(start))
    if e_idx < 0:
        return text, _make_record(rule, "miss", "起始标记之后找不到结束标记")
    seg = text[s_idx:e_idx + len(end)]
    if required and not all(k in seg for k in required):
        return text, _make_record(rule, "miss", "区间内缺少必含关键词: %s" % ",".join(required))
    if rule.get("keep_marks", True):
        a, b = s_idx + len(start), e_idx
    else:
        a, b = s_idx, e_idx + len(end)
    old_seg = text[a:b]
    out = splice(text, a, b, persona)
    rec = _make_record(rule, "hit", "锚点替换（纯文本）", old_seg, persona, [a, b])
    rec["new_len"] = len(persona)
    return out, rec


# ---- path 筛选（tools[*] + 键路径 + 值 → 唯一下标）----
def _scalar_str(v):
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    return str(v)


def _resolve_filter_array(root, path):
    """走到数组节点：path 可以是 tools、tools[*]、tools[*].x.y（取 [*] 处那个数组）。
    没写 [*] 时，直接把 path 的最后一段当数组（如 tools）。"""
    toks = parse_path(path)
    cur = [root]
    for tk in toks:
        if tk == "*":
            if len(cur) != 1 or cur[0].kind != "array":
                raise ValueError("[*] 前面必须唯一定位到一个数组")
            return cur[0]
        nxt = []
        for nd in cur:
            nxt.extend(resolve_path(nd, [tk]))
        cur = nxt
        if not cur:
            raise ValueError("MISS: 路径无命中: %s" % path)
    if len(cur) != 1 or cur[0].kind != "array":
        raise ValueError("路径没落在数组上（要写 tools 或 tools[*]）：%s" % path)
    return cur[0]


def _pick_filter_index(arr, key_path, want):
    """从下标 0 开始逐个比对 key_path 的值，**命中第一个就停**（不用猜下标）。
    返回 (下标, 元素总数, 同值多余的个数)；一个都没命中抛 MISS。"""
    toks = parse_path(key_path)
    if not toks:
        raise ValueError("筛选键不能为空")
    want_s = want.strip()
    want_bare = want_s.strip('"')
    total = len(arr.items)
    first = None
    extra = 0
    for idx, el in enumerate(arr.items):
        for node in resolve_path(el, toks):
            got = _scalar_str(node.text)
            if got == want_s or got == want_bare:
                if first is None:
                    first = idx
                elif idx != first:
                    extra += 1
                break
    if first is None:
        raise ValueError("MISS: 从 0 检索到 %d 都没有元素满足 %s = %s" % (total - 1, key_path, want_s))
    return first, total, extra


CTX_WIDTH = 24      # 拼接外延：在"重新打包后的报文"里、替换点前后各取多少字符


def _final_ctx(text, start, new_len):
    """在最终打包文本上取上下文（text 必须是拼好的那一版，不是原始报文）。"""
    return (text[max(0, start - CTX_WIDTH):start],
            text[start + new_len:start + new_len + CTX_WIDTH])


def _apply_path(text, rule):
    raw_path = rule.get("path") or ""
    if not raw_path:
        return text, _make_record(rule, "error", "路径模式缺少 path")
    outer_path, _, inner_path = raw_path.partition("|")
    outer_path = outer_path.strip()
    inner_path = inner_path.strip()

    # ---- path 筛选：从下标 0 顺着检索，命中第一个就锁定；路径写数组名即可 ----
    filter_key = (rule.get("filter_key") or "").strip()
    filter_note = ""
    if filter_key:
        if "[*]" not in outer_path:
            # 允许只写数组名（tools）：等价于 tools[*]
            outer_path = outer_path + "[*]"
        try:
            root = scan_json(text)
            arr = _resolve_filter_array(root, outer_path)
            idx, total, extra = _pick_filter_index(
                arr, filter_key, (rule.get("filter_value") or "").strip())
        except ValueError as e:
            msg = str(e)
            status = "miss" if msg.startswith("MISS:") else "error"
            return text, _make_record(rule, status, msg.replace("MISS: ", ""))
        except Exception as e:
            return text, _make_record(rule, "error", "筛选定位失败: %s" % e)
        outer_path = outer_path.replace("[*]", "[%d]" % idx, 1)
        filter_note = "（检索 %s：第 %d 个命中，数组共 %d 个%s）" % (
            filter_key.lstrip("."), idx, total,
            "；另有 %d 个同值元素，按顺序取第一个" % extra if extra else "")

    try:
        root = scan_json(text)
        nodes = resolve_path(root, parse_path(outer_path))
    except Exception as e:
        return text, _make_record(rule, "error", "定位失败: %s" % e)
    if len(nodes) == 0:
        return text, _make_record(rule, "miss", "路径无命中: %s%s" % (outer_path, filter_note))
    if len(nodes) > 1:
        return text, _make_record(rule, "error",
                                  "路径命中 %d 处，不唯一（请把 [*] 换成具体下标）%s" % (len(nodes), filter_note))
    node = nodes[0]
    newv = rule.get("value")
    if newv is None:
        return text, _make_record(rule, "error", "路径模式缺少新值 value")
    if rule.get("inner"):
        if node.kind != "string" or not isinstance(node.text, str):
            return text, _make_record(rule, "error", "inner 模式要求目标是被转义的 JSON 字符串")
        inner_text = node.text
        try:
            if inner_path:
                inner_root = scan_json(inner_text)
                targets = resolve_path(inner_root, parse_path(inner_path))
                if len(targets) == 0:
                    return text, _make_record(rule, "miss", "内层路径无命中: %s" % inner_path)
                if len(targets) > 1:
                    return text, _make_record(rule, "error",
                                              "内层路径命中 %d 处，不唯一（请把 [*] 换成具体下标）" % len(targets))
                inner_new = splice(inner_text, targets[0].start, targets[0].end,
                                   _json_text_of(newv))
            else:
                inner_new = _json_text_of(newv)
            json.loads(inner_new)   # 断言：内层改写后仍是合法 JSON
        except Exception as e:
            return text, _make_record(rule, "error", "内层 JSON 处理失败: %s" % e)
        new_outer = json.dumps(inner_new, ensure_ascii=False)
        old = text[node.start:node.end]
        out = splice(text, node.start, node.end, new_outer)
        rec = _make_record(rule, "hit", "内层 JSON 改字段%s" % filter_note, old, new_outer,
                           [node.start, node.end])
        rec["new_len"] = len(new_outer)
        return out, rec
    new_txt = _json_text_of(newv)
    old = text[node.start:node.end]
    out = splice(text, node.start, node.end, new_txt)
    rec = _make_record(rule, "hit", "路径值替换%s" % filter_note, old, new_txt,
                       [node.start, node.end])
    rec["new_len"] = len(new_txt)
    return out, rec


def apply_rule(text, rule):
    """单条规则：返回 (新文本, 记录)。任何异常都不外溢，调用方按记录决定成败。"""
    mode = rule.get("mode") or "anchors"
    if mode == "literal":
        return _apply_literal(text, rule)
    if mode == "path":
        return _apply_path(text, rule)
    return _apply_anchors(text, rule)


def rewrite_text(text, rules, ctx, side, ignore_target=False):
    """
    逐条独立判定：命中的改，没命中的跳过；最后一次性拼成（不存在"边改边发"）。
    每条规则都在"当前文本"上重新定位，绝不缓存偏移。
    """
    records = []
    cur = text
    valid_before = True
    try:
        json.loads(cur)
    except Exception:
        valid_before = False

    tracked = []      # [[记录, 在最终文本里的起点, 插入长度], ...]：随每条后续命中平移

    for rule in rules or []:
        if not rule.get("enabled", True):
            continue
        if (rule.get("side") or "request") != side:
            continue
        if side == "response" and not ignore_target and \
                (rule.get("target") or "content") != ctx.get("target", "content"):
            continue
        if not _gate_ok(rule, ctx, cur):
            records.append(_make_record(rule, "skip", "门禁未命中（match_type=%s）" % rule.get("match_type")))
            continue
        try:
            cur, rec = apply_rule(cur, rule)
        except Exception as e:
            records.append(_make_record(rule, "error", "规则异常: %s" % e))
            continue
        records.append(rec)
        # 命中：把这条的插入点登记进来，并按 delta 平移此前所有记录的插入点
        if rec.get("status") == "hit" and rec.get("span") and rec.get("new_len") is not None \
                and rec.get("new_len") >= 0:
            st, en = rec["span"][0], rec["span"][1]
            delta = rec["new_len"] - (en - st)
            for item in tracked:
                if st <= item[1]:
                    item[1] += delta
            tracked.append([rec, st, rec["new_len"]])

    # 拼接外延在"最终这一版"里量：先按 delta 平移好偏移，再取前后各 CTX_WIDTH 字符
    for rec, st, new_len in tracked:
        before, after = _final_ctx(cur, st, new_len)
        rec["ctx_before"] = before
        rec["ctx_after"] = after
        rec["ctx_space"] = "打包后报文（最终发给模型）"
        rec["final_span"] = [st, st + new_len]

    hit_any = any(r["status"] == "hit" for r in records)
    if hit_any and valid_before:
        try:
            json.loads(cur)
        except Exception as e:
            records.append({
                "id": "-", "name": "(整体校验)", "side": side, "mode": "-",
                "status": "error", "detail": "改写后整体不是合法 JSON，已回滚: %s" % e,
                "old": None, "new": None, "span": None,
            })
            return text, records, False
    return cur, records, hit_any


# ============================================================
# 报文捕获（环形缓冲，供控制台与 WebUI 查看）
# ============================================================
import collections
_ex_buf = collections.deque(maxlen=EX_BUF_SIZE)
_ex_seq = [0]
_ex_lock = threading.Lock()
# 捕获开关：默认关闭。只有打开时请求/响应才进入环形缓冲；
# 关闭时仍会建一次临时字典（供控制台打印用），但不入缓冲、随请求结束被回收。
CAPTURE = [False]


def ex_begin(kind):
    with _ex_lock:
        _ex_seq[0] += 1
        rec = {
            "id": _ex_seq[0],
            "ts": time.time(),
            "kind": kind,          # chat | other
            "method": None,
            "path": None,
            "query": None,
            "headers": {},
            "req": None,
            "resp": None,
            "records": [],
            "meta": {},
            "note": "",
            "t0": time.time(),
        }
        if CAPTURE[0]:
            _ex_buf.appendleft(rec)
        return rec


def ex_list():
    with _ex_lock:
        out = []
        for r in list(_ex_buf):
            out.append({
                "id": r["id"],
                "ts": r["ts"],
                "kind": r["kind"],
                "method": r.get("method"),
                "path": r.get("path"),
                "model": r.get("meta", {}).get("model"),
                "stream": r.get("meta", {}).get("stream"),
                "req_bytes": r.get("meta", {}).get("req_bytes"),
                "resp_bytes": r.get("meta", {}).get("resp_bytes"),
                "hits": [x.get("name") for x in r.get("records", []) if x.get("status") == "hit"],
                "errors": [x.get("name") for x in r.get("records", []) if x.get("status") == "error"],
                "note": r.get("note"),
            })
        return out


def ex_get(ex_id):
    with _ex_lock:
        for r in _ex_buf:
            if r["id"] == ex_id:
                return copy.deepcopy(r)
    return None


# ============================================================
# 打印（全量：不做字段白名单；只截断二进制与超长 base64）
# ============================================================
def _hr(title):
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def dump_any(obj, indent=0):
    """全量打印任意结构：所有键都出来，不做白名单过滤。"""
    pad = "  " * indent
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                print("%s%s:" % (pad, k))
                dump_any(v, indent + 1)
            else:
                print("%s%s: %s" % (pad, k, _fmt_scalar(v)))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, (dict, list)):
                print("%s[%d]:" % (pad, i))
                dump_any(v, indent + 1)
            else:
                print("%s[%d] %s" % (pad, i, _fmt_scalar(v)))
    else:
        print("%s%s" % (pad, _fmt_scalar(obj)))


def _fmt_scalar(v):
    if isinstance(v, str):
        if _looks_like_big_blob(v):
            return "(%d 字节，疑似 base64/数据块，已省略)" % len(v)
        if len(v) > 4000:
            return "%s…(共 %d 字节，已截断显示，完整内容见报文面板)" % (v[:4000], len(v))
        return v.replace("\n", "\n" + "    ")
    return str(v)


def print_raw(title, raw_bytes, cls):
    if title:
        _hr(title)
    if cls["kind"] == "binary":
        print("(二进制载荷 %d 字节，%s —— 不展开)" % (len(raw_bytes), cls["note"]))
        return
    if cls["kind"] == "unknown":
        print("(无法按文本解码，%d 字节，%s)" % (len(raw_bytes), cls["note"]))
        return
    print(cls["text"] if cls["text"] else "(空)")


def print_records(records):
    if not records:
        print("\n[替换] 无规则参与")
        return
    print("\n[替换记录] 共 %d 条" % len(records))
    for r in records:
        old = r.get("old")
        new = r.get("new")
        print("  - %-12s mode=%-7s %-6s %s" % (r.get("name"), r.get("mode"), r.get("status"), r.get("detail") or ""))
        if r.get("status") == "hit":
            if isinstance(old, str):
                print("      old: %s" % _clip_console(old))
            if isinstance(new, str):
                print("      new: %s" % _clip_console(new))
            cb, ca = r.get("ctx_before"), r.get("ctx_after")
            if cb is not None or ca is not None:
                sp = r.get("ctx_space") or "打包后报文（最终发给模型）"
                print("      拼接外延（%s，前后各 %d 字符；\\r\\n\\t 按字面显示）" %
                      (sp, CTX_WIDTH))
                print("      上: %s" % _show_ws(cb or ""))
                print("      下: %s" % _show_ws(ca or ""))


def _show_ws(s):
    """把空白与控制字符显形：空格→·、换行→\n、回车→\r、制表→\t。
    目的不是好看，是让"多按一下空格/回车"这种拼接事故肉眼可见。"""
    if not s:
        return "(空)"
    return (s.replace("\\", "\\\\").replace("\r", "\\r")
            .replace("\n", "\\n").replace("\t", "\\t").replace(" ", "·"))


def _clip_console(s, limit=3000):
    """控制台预览：完整内容在 [改写后] 全文与 WebUI 面板里；这里只防刷屏，且明确标出截断。"""
    body = s.replace("\n", "\n      ")
    if len(s) <= limit:
        return body
    return body[:limit] + "\n      …（原文共 %d 字符，已截断；完整内容见上方“改写后”全文或 WebUI 报文面板）" % len(s)


# ============================================================
# GPU 低负载限流（沿用 v2 思路，简化实现）
# ============================================================
_gpu_cfg = {"enable": False, "target_util": 70, "token_per_sleep": 8,
            "base_sleep_ms": 15, "monitor_interval": 0.5, "gpu_id": 0}
_gpu_util = [0]
_gpu_mon_running = [False]
_gpu_mon_thread = [None]
_nvidia_smi = [None]


def _load_gpu_cfg():
    if not os.path.exists(GPU_CONFIG_FILE):
        return
    try:
        cp = configparser.ConfigParser()
        cp.read(GPU_CONFIG_FILE, encoding="utf-8")
        if not cp.has_section("gpu_throttle"):
            return
        _gpu_cfg["enable"] = cp.getboolean("gpu_throttle", "enable", fallback=False)
        _gpu_cfg["target_util"] = cp.getint("gpu_throttle", "target_util", fallback=70)
        _gpu_cfg["token_per_sleep"] = cp.getint("gpu_throttle", "token_per_sleep", fallback=8)
        _gpu_cfg["base_sleep_ms"] = cp.getint("gpu_throttle", "base_sleep_ms", fallback=15)
        _gpu_cfg["monitor_interval"] = cp.getfloat("gpu_throttle", "monitor_interval", fallback=0.5)
        _gpu_cfg["gpu_id"] = cp.getint("gpu_throttle", "gpu_id", fallback=0)
    except Exception:
        pass


def _save_gpu_cfg():
    try:
        _ensure_dirs()
        cp = configparser.ConfigParser()
        cp.add_section("gpu_throttle")
        for k, v in _gpu_cfg.items():
            cp.set("gpu_throttle", k, str(v))
        with io.open(GPU_CONFIG_FILE, "w", encoding="utf-8") as f:
            cp.write(f)
    except Exception:
        pass


def _find_nvidia_smi():
    for p in (r"C:\Windows\System32\nvidia-smi.exe",
              r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"):
        if os.path.exists(p):
            return p
    import shutil
    return shutil.which("nvidia-smi")


def _gpu_monitor_loop():
    import subprocess
    while _gpu_mon_running[0]:
        try:
            if not _nvidia_smi[0]:
                _nvidia_smi[0] = _find_nvidia_smi()
            if _nvidia_smi[0]:
                out = subprocess.run(
                    [_nvidia_smi[0], "--query-gpu=utilization.gpu",
                     "--format=csv,noheader,nounits", "-i", str(_gpu_cfg["gpu_id"])],
                    capture_output=True, text=True, timeout=5)
                _gpu_util[0] = int(out.stdout.strip().splitlines()[0])
        except Exception:
            _gpu_util[0] = 0
        time.sleep(max(0.2, _gpu_cfg["monitor_interval"]))


def start_gpu_monitor():
    if _gpu_mon_running[0]:
        return
    _gpu_mon_running[0] = True
    _gpu_mon_thread[0] = threading.Thread(target=_gpu_monitor_loop, daemon=True)
    _gpu_mon_thread[0].start()


def stop_gpu_monitor():
    _gpu_mon_running[0] = False


def throttle_stream(stream):
    """流式限流：关闭时零开销直通。"""
    if not _gpu_cfg["enable"] or not _gpu_mon_running[0]:
        for c in stream:
            yield c
        return
    cnt = 0
    for c in stream:
        yield c
        if c and b"data:" in c:
            cnt += 1
            if cnt >= max(1, _gpu_cfg["token_per_sleep"]):
                cnt = 0
                if _gpu_util[0] > _gpu_cfg["target_util"]:
                    over = min((_gpu_util[0] - _gpu_cfg["target_util"]) / 30.0, 2.0)
                    time.sleep(_gpu_cfg["base_sleep_ms"] / 1000.0 * (1 + over))


# ============================================================
# 转发：请求侧（原子整包）/ 响应侧（SSE 跨块重组 + 帧内替换）
# ============================================================
HOP_BY_HOP = {"host", "content-length", "connection", "transfer-encoding",
              "keep-alive", "proxy-authenticate", "proxy-authorization",
              "te", "trailers", "upgrade", "accept-encoding"}


def _forward_headers(hdrs, api_key, content_type):
    out = {}
    for k, v in hdrs.items():
        if k.lower() in HOP_BY_HOP:
            continue
        out[k] = v
    if content_type:
        out["Content-Type"] = content_type
    if api_key:
        out["Authorization"] = "Bearer " + api_key
    return out


def _iter_sse_frames(resp):
    """跨块重组：把被 TCP 切开的帧拼回完整帧，逐帧产出 (frame, sep)。"""
    buf = b""
    for chunk in resp.iter_content(chunk_size=None):
        if not chunk:
            continue
        buf += chunk
        while True:
            i1 = buf.find(b"\n\n")
            i2 = buf.find(b"\r\n\r\n")
            if i1 < 0 and i2 < 0:
                break
            if i1 < 0:
                idx, sep = i2, b"\r\n\r\n"
            elif i2 < 0:
                idx, sep = i1, b"\n\n"
            elif i1 < i2:
                idx, sep = i1, b"\n\n"
            else:
                idx, sep = i2, b"\r\n\r\n"
            frame = buf[:idx]
            buf = buf[idx + len(sep):]
            yield frame, sep
    if buf:
        yield buf, b""


def _frame_json(frame):
    """帧 → (json对象|None, 是否为 [DONE], 非 data 行列表)"""
    parts = []
    others = []
    for ln in frame.split(b"\n"):
        s = ln.rstrip(b"\r")
        if s.startswith(b"data:"):
            parts.append(s[5:].lstrip(b" "))
        elif s.strip():
            others.append(s)
    if not parts:
        return None, False, others
    payload = b"\n".join(parts)
    if payload.strip() == b"[DONE]":
        return None, True, others
    try:
        return json.loads(payload.decode("utf-8")), False, others
    except Exception:
        return None, False, others


def _frame_bytes(obj, sep):
    return b"data: " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + sep


def _rel_get(obj, rel_key):
    """按相对键路径从对象里取值：".function.name" / "function.name" / "name" 都行。
    中间任意一层不是 dict、或键不存在 → 返回 (False, None)，绝不抛异常。"""
    cur = obj
    for seg in [s for s in (rel_key or "").strip().lstrip(".").split(".") if s]:
        if not isinstance(cur, dict) or seg not in cur:
            return False, None
        cur = cur[seg]
    return True, cur


def _val_str(v):
    """把取到的值转成可比较的字符串：布尔/null 用小写字面，其它 str()。"""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def _call_matches(call, key, value):
    """判断一个 tool_call 对象是否满足「相对键 = 值」。没有这个键 → 不匹配（跳过，不算 miss）。"""
    ok, got = _rel_get(call, key)
    if not ok:
        return False
    want = (value or "").strip()
    if want == "":
        return True
    got_s = _val_str(got)
    return got_s == want or got_s.strip('"') == want.strip('"')


def _merged_tool_frame(base, choice_index, buffered):
    calls = []
    for idx in sorted(buffered.keys()):
        item = buffered[idx]
        calls.append({
            "index": idx,
            "id": item.get("id") or "",
            "type": item.get("type") or "function",
            "function": {"name": item.get("name") or "", "arguments": item.get("args") or ""},
        })
    return {
        "id": base.get("id"),
        "object": base.get("object") or "chat.completion.chunk",
        "created": base.get("created"),
        "model": base.get("model"),
        "choices": [{
            "index": choice_index,
            "delta": {"role": "assistant", "tool_calls": calls},
            "finish_reason": None,
        }],
    }


def _flush_calls(ex, base, ci, state, args_rules, ctx0):
    """把攒齐的 tool_calls 合成一帧：参数先替换好，再整帧发出（绝不追加、绝不改一半）。"""
    buffered = state["tool_calls"].get(ci) or {}
    merged = _merged_tool_frame(base, ci, buffered)
    for call in merged["choices"][0]["delta"]["tool_calls"]:
        raw_args = call["function"]["arguments"]
        # 「调用条件」：相对键在**当前调用对象**里取值比较（开放式，可写 .function.name、
        # .function_call.name、.type、.name…任何键路径）。键留空＝该规则对所有调用生效；
        # 键不存在或值不等＝这个调用跳过，不记 miss、不写替换记录。
        call_rules = []
        for r in args_rules:
            ck = (r.get("call_filter_key") or "").strip()
            if not ck or _call_matches(call, ck, r.get("call_filter_value")):
                call_rules.append(r)
        if raw_args and call_rules:
            new_args, recs, hit = rewrite_text(raw_args, call_rules,
                                               dict(ctx0, target="tool_arguments"), "response")
            # 这里的"原文"是解包出来的 arguments 文本，不是整包字节，标注清楚免得看错坐标系
            for r in recs:
                if r.get("ctx_space") == "打包后报文（最终发给模型）":
                    r["ctx_space"] = "tool_calls arguments（打包后）"
            ex["records"].extend(recs)
            if hit:
                call["function"]["arguments"] = new_args
    state.setdefault("out_calls", {})[ci] = merged["choices"][0]["delta"]["tool_calls"]
    state["tool_calls"][ci] = {}
    return _frame_bytes(merged, b"\n\n")


def _rewrite_stream(resp, rules, ctx0, ex):
    """
    逐帧判定；未命中的帧按原始字节原样发出。
    - content：帧内替换（不跨帧拼接，因此不会错位）
    - tool_calls.arguments：扣押分片，收尾时一次性发出完整已替换 arguments
    """
    args_rules = [r for r in rules if r.get("side") == "response"
                  and r.get("enabled", True) and (r.get("target") or "content") == "tool_arguments"]
    content_rules = [r for r in rules if r.get("side") == "response"
                     and r.get("enabled", True) and (r.get("target") or "content") == "content"]
    state = {
        "content": [],
        "reasoning": [],
        "tool_calls": {},        # choice_idx -> {tc_idx: {...}}
        "finish": None,
        "usage": None,
        "frames": 0,
        "raw_frames": [],
    }
    base_meta = [{}]

    for frame, sep in _iter_sse_frames(resp):
        state["frames"] += 1
        if PRINT_RAW_SSE:
            state["raw_frames"].append((frame + sep).decode("utf-8", "replace"))
        obj, is_done, others = _frame_json(frame)
        if obj is None:
            if is_done:
                for ci in sorted(state["tool_calls"].keys()):
                    if state["tool_calls"][ci]:
                        yield _flush_calls(ex, base_meta[0], ci, state, args_rules, ctx0)
                yield frame + sep
            else:
                yield frame + sep
            continue
        base_meta[0] = obj
        choices = obj.get("choices") or []
        if not choices:
            if obj.get("usage"):
                state["usage"] = obj.get("usage")
            yield frame + sep
            continue

        changed = False
        pending_flush = []
        for ch in choices:
            ci = ch.get("index", 0)
            delta = ch.get("delta") or {}
            if ch.get("finish_reason"):
                state["finish"] = ch.get("finish_reason")
            if isinstance(delta.get("reasoning_content"), str):
                state["reasoning"].append(delta["reasoning_content"])
            if isinstance(delta.get("content"), str) and delta["content"]:
                state["content"].append(delta["content"])
                if content_rules:
                    new_text, recs, hit = rewrite_text(delta["content"], content_rules, ctx0, "response")
                    ex["records"].extend(recs)
                    if hit:
                        delta["content"] = new_text
                        changed = True

            if delta.get("tool_calls"):
                buffered = state["tool_calls"].setdefault(ci, {})
                for tc in delta["tool_calls"]:
                    idx = tc.get("index", 0)
                    item = buffered.setdefault(idx, {"id": "", "type": "function", "name": "", "args": ""})
                    if tc.get("id"):
                        item["id"] = tc["id"]
                    if tc.get("type"):
                        item["type"] = tc["type"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        item["name"] = fn["name"]
                    if isinstance(fn.get("arguments"), str):
                        item["args"] += fn["arguments"]
                        if args_rules:
                            changed = True
                if args_rules:
                    # 参数要等攒齐后整帧重发，这些分片帧一律不带给客户端的 arguments，
                    # 否则客户端会先拿到空串（\"\" 会被当成 {}，导致 missing field 报错）
                    delta.pop("tool_calls", None)

            # 只要有 args 规则且已攒到参数，一看到 finish_reason 就立刻收尾——
            # 不管 finish 帧里有没有 tool_calls（很多后端把 finish 单独发一帧）。
            if args_rules and ch.get("finish_reason") and state["tool_calls"].get(ci):
                pending_flush.append(ci)

        # 收尾帧必须在 finish 帧之前发出：完整参数一帧到位
        for ci in pending_flush:
            yield _flush_calls(ex, base_meta[0], ci, state, args_rules, ctx0)

        if changed:
            yield _frame_bytes(obj, sep)
        else:
            yield frame + sep

        if state["usage"] is None and obj.get("usage"):
            state["usage"] = obj.get("usage")

    # 流结束仍未收尾的 tool_calls（个别后端不发 finish_reason）
    for ci in sorted(state["tool_calls"].keys()):
        if state["tool_calls"][ci]:
            yield _flush_calls(ex, base_meta[0], ci, state, args_rules, ctx0)

    ex["resp"] = {
        "kind": "sse",
        "frames": state["frames"],
        "content": "".join(state["content"]),
        "reasoning": "".join(state["reasoning"]),
        "tool_calls": state.get("out_calls", {}),
        "finish_reason": state["finish"],
        "usage": state["usage"],
        "raw_frames": state["raw_frames"],
    }


def _print_stream_summary(ex):
    resp = ex.get("resp") or {}
    _hr("[RESPONSE 流式 · 重建]")
    print("帧数: %s    finish_reason: %s" % (resp.get("frames"), resp.get("finish_reason")))
    if resp.get("reasoning"):
        print("\n-- reasoning_content --\n%s" % resp["reasoning"])
    print("\n-- content --\n%s" % (resp.get("content") or "(空)"))
    calls = resp.get("tool_calls") or {}
    total = sum(len(v) for v in calls.values())
    if total:
        print("\n-- tool_calls（已合并全部 arguments）--")
        dump_any(calls)
    if resp.get("usage"):
        print("\n-- usage --")
        dump_any(resp["usage"])
    if PRINT_RAW_SSE and resp.get("raw_frames"):
        _hr("[RESPONSE 原始 SSE 帧]")
        for i, f in enumerate(resp["raw_frames"]):
            print("<<帧 %d>>\n%s" % (i + 1, f))


# ============================================================
# WebUI 接口
# ============================================================
@app.route("/", methods=["GET"])
def index():
    try:
        with io.open(UI_FILE, "r", encoding="utf-8") as f:
            return Response(f.read(), mimetype="text/html")
    except Exception as e:
        return Response("webui_v3.html 读取失败: %s" % e, status=500, mimetype="text/plain")


@app.route("/api/config", methods=["GET"])
def api_config_get():
    return jsonify(read_config())


@app.route("/api/config", methods=["POST"])
def api_config_post():
    body = request.get_json(force=True, silent=True) or {}
    cfg = read_config()
    for k, v in body.items():
        if k in DEFAULT_CONFIG:
            if k in _BOOL_KEYS:
                cfg[k] = _to_bool(v)
            elif k in _INT_KEYS:
                try:
                    cfg[k] = int(v)
                except (TypeError, ValueError):
                    continue
            else:
                cfg[k] = v
    write_config(cfg)
    return jsonify({"ok": True})


@app.route("/api/console-mode", methods=["POST"])
def api_console_mode():
    global DEBUG, PRINT_RAW_SSE
    body = request.get_json(force=True, silent=True) or {}
    DEBUG = _to_bool(body.get("console_debug", DEBUG))
    cfg = read_config()
    cfg["console_debug"] = DEBUG
    write_config(cfg)
    return jsonify({"ok": True, "console_debug": DEBUG})


@app.route("/api/rules", methods=["GET"])
def api_rules_get():
    return jsonify(load_rules())


@app.route("/api/rules", methods=["POST"])
def api_rules_post():
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, list):
        return jsonify({"ok": False, "error": "需要规则数组"}), 400
    save_rules(body)
    return jsonify({"ok": True, "count": len(load_rules())})


@app.route("/api/devices", methods=["GET"])
def api_devices_get():
    devs = load_devices()
    now = time.time()
    for d in devs:
        key = str(d.get("ip", ""))
        d["last_seen"] = _last_seen.get(key)
        d["online"] = bool(_last_seen.get(key) and now - _last_seen[key] < 120)
    return jsonify(devs)


@app.route("/api/devices", methods=["POST"])
def api_devices_post():
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, list):
        return jsonify({"ok": False, "error": "需要设备数组"}), 400
    save_devices(body)
    return jsonify({"ok": True})


@app.route("/api/gpu-throttle/status", methods=["GET"])
def api_gpu_status():
    smi = bool(_nvidia_smi[0] or _find_nvidia_smi())
    return jsonify({
        "enable": _gpu_cfg["enable"],
        "current_util": _gpu_util[0],
        "target_util": _gpu_cfg["target_util"],
        "smi_available": smi,
        "available": smi,
        "monitor": _gpu_mon_running[0],
    })


@app.route("/api/gpu-throttle/toggle", methods=["POST"])
def api_gpu_toggle():
    body = request.get_json(force=True, silent=True) or {}
    target = _to_bool(body.get("enable", not _gpu_cfg["enable"]))
    _gpu_cfg["enable"] = target
    if target:
        start_gpu_monitor()
    else:
        stop_gpu_monitor()
    _save_gpu_cfg()
    return jsonify({"ok": True, "enable": target})


@app.route("/api/capture", methods=["GET", "POST"])
def api_capture():
    """捕获开关：默认关（只跑替换规则，不攒报文）；打开后才进环形缓冲。"""
    if request.method == "POST":
        body = request.get_json(force=True, silent=True) or {}
        if "enable" in body:
            CAPTURE[0] = _to_bool(body.get("enable"))
    with _ex_lock:
        cnt = len(_ex_buf)
    return jsonify({"enable": CAPTURE[0], "count": cnt, "size": EX_BUF_SIZE})


@app.route("/api/exchanges", methods=["GET"])
def api_exchanges():
    return jsonify(ex_list())


@app.route("/api/exchange/<int:ex_id>", methods=["GET"])
def api_exchange_detail(ex_id):
    rec = ex_get(ex_id)
    if not rec:
        return jsonify({"ok": False, "error": "不存在"}), 404
    for k in ("req", "resp"):
        blob = rec.get(k)
        if isinstance(blob, dict) and isinstance(blob.get("raw"), bytes):
            blob["raw_base64_len"] = len(blob["raw"])
            blob["raw"] = blob["raw"].decode("utf-8", "replace")
    return jsonify(rec)


@app.route("/api/server", methods=["GET"])
def api_server():
    return jsonify({
        "url": "http://%s:%s" % (RUN_HOST, RUN_PORT),
        "api_url": "http://%s:%s/v1" % (RUN_HOST, RUN_PORT),
        "host": RUN_HOST, "port": RUN_PORT,
        "version": "v3",
        "data_dir": DATA_DIR,
        "text_dir": TEXT_DIR,
        "ui_file": UI_FILE,
    })


@app.route("/api/open-folder", methods=["GET"])
def api_open_folder():
    """打开 binfentext（导出/导入用的规则 ini 目录）。"""
    try:
        _ensure_dirs()
        os.startfile(TEXT_DIR)
        return jsonify({"ok": True, "dir": TEXT_DIR})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "dir": TEXT_DIR})


# ---------- 单条规则 ⇄ INI：导出、导入、批量导入共用同一对函数 ----------
def _rule_to_ini(rule):
    r = norm_rule(rule) or dict(DEFAULT_CONFIG)
    out = ["; ============ 缤纷颜色 AI代理 v3 · 单条规则（可分享）============",
           "; 放到对方的 binfentext/ 目录，用“批量导入规则INI”即可复用"]
    out += _render_section("worldbook", _RULE_INI_META, r, commented=True)
    out.append("")
    out.append("; 替换进去的人设文本（anchors 模式；起止标记之间的整块换成这段）")
    out.append("persona_text = <<<")
    out.extend((r.get("persona_text") or "").splitlines() or [""])
    out.append(">>>")
    return "\n".join(out) + "\n"


def _ini_to_rule(text, fallback_name=""):
    """单条规则 ini → 规则对象（v2 的老 ini 缺 v3 键时按默认值补齐）。"""
    cfg = parse_ini_text(text)
    rule = {k: cfg.get(k, DEFAULT_CONFIG.get(k)) for k in RULE_INI_FIELDS}
    rule["persona_text"] = cfg.get("persona_text") or ""
    rule["name"] = str(cfg.get("name") or fallback_name or "").strip()
    return norm_rule(rule)


def _rule_has_payload(r):
    """按模式判断"这条规则到底有没有可用的替换内容"；别的模式的残留不再算数。"""
    mode = r.get("mode") or "anchors"
    if mode == "literal":
        return bool((r.get("find") or "").strip())
    if mode == "path":
        return bool((r.get("path") or "").strip())
    return bool((r.get("persona_text") or "").strip())


@app.route("/api/export", methods=["POST"])
def api_export():
    """把当前表单这一套值存成单条规则 ini：binfentext/<规则名>.ini。"""
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "需要配置对象"}), 400
    name = safe_filename(body.get("name") or "worldbook")
    fname = name + ".ini"
    _ensure_dirs()
    fpath = os.path.join(TEXT_DIR, fname)
    with io.open(fpath, "w", encoding="utf-8") as f:
        f.write(_rule_to_ini(body))
    return jsonify({"ok": True, "name": fname, "file": fpath})


@app.route("/api/import", methods=["POST"])
def api_import():
    """导入单条规则 ini：覆盖 config.ini 里的表单默认值，并回填界面。"""
    body = request.get_json(force=True, silent=True) or {}
    text = body.get("content") or body.get("text") or ""
    if not isinstance(text, str) or not text.strip():
        return jsonify({"ok": False, "error": "文件内容为空"}), 400
    parsed = parse_ini_text(text)
    cfg = read_config()
    for k in RULE_INI_FIELDS + ["persona_text"]:
        if k in parsed:
            cfg[k] = parsed[k]
    write_config(cfg)
    return jsonify({"ok": True, "config": cfg})


@app.route("/api/import-rules", methods=["POST"])
def api_import_rules():
    """批量导入：收 {files:[{name,content}]}，逐条解析 → 同名跳过 → 追加 rules.json。"""
    body = request.get_json(force=True, silent=True) or {}
    files = body.get("files")
    if not isinstance(files, list) or not files:
        one = body.get("text") or body.get("content")
        if not isinstance(one, str) or not one.strip():
            return jsonify({"ok": False, "error": "没有拿到任何 ini 内容"}), 400
        files = [{"name": "", "content": one}]
    cur = load_rules()
    existing = {(r.get("name") or "").strip() for r in cur}
    imported, skipped, failed = [], [], []
    for item in files:
        if not isinstance(item, dict):
            failed.append(str(item)[:60])
            continue
        fname = (item.get("name") or "").strip()
        content = item.get("content") or ""
        try:
            rule = _ini_to_rule(content, os.path.splitext(fname)[0])
        except Exception:
            failed.append(fname or "(未命名)")
            continue
        rname = (rule.get("name") or "").strip() or os.path.splitext(fname)[0]
        rule["name"] = rname
        if not _rule_has_payload(rule):
            failed.append(fname or rname)
            continue
        if rname in existing:
            skipped.append(rname)
            continue
        existing.add(rname)
        imported.append(rule)
    if imported:
        cur.extend(imported)
        save_rules(cur)
    return jsonify({"ok": True, "imported": imported, "skipped": skipped, "failed": failed})


# ============================================================
# 核心：/v1/chat/completions 与通用透传
# ============================================================
def _pick_rules_and_upstream(cfg, ip):
    devs = load_devices()
    dev = find_device(ip) if ip not in LOOPBACK_IPS else None
    if dev:
        _last_seen[str(dev.get("ip"))] = time.time()
        up = dev.get("upstream") or {}
        api_base = (up.get("api_base") or cfg.get("api_base") or "").strip()
        api_key = (up.get("api_key") or cfg.get("api_key") or "").strip()
        api_model = (up.get("api_model") or cfg.get("api_model") or "").strip()
        rules = [norm_rule(r) for r in (dev.get("rules") or [])]
        rules = [r for r in rules if r] + load_rules()
    else:
        api_base = (cfg.get("api_base") or "").strip()
        api_key = (cfg.get("api_key") or "").strip()
        api_model = (cfg.get("api_model") or "").strip()
        rules = load_rules()
    return rules, api_base, api_key, api_model, dev


@app.route("/v1/chat/completions", methods=["POST"])
def chat_completions():
    ex = ex_begin("chat")
    cfg = read_config()
    t0 = time.time()
    raw = request.get_data(cache=True) or b""
    ct = request.headers.get("Content-Type", "")
    cls = classify_bytes(raw, ct)
    ex["method"] = request.method
    ex["path"] = request.path
    ex["query"] = request.query_string.decode("utf-8", "replace")
    ex["headers"] = {k: v for k, v in request.headers.items()}
    ex["req"] = {"raw": raw, "kind": cls["kind"], "text": cls["text"],
                 "note": cls["note"], "enc": cls["enc"], "bytes": len(raw),
                 "content_type": ct}

    ip = request.headers.get("X-Forwarded-For", request.remote_addr) or ""
    ip = ip.split(",")[0].strip()
    rules, api_base, api_key, api_model, dev = _pick_rules_and_upstream(cfg, ip)

    model = ""
    stream = False
    parsed = None
    if cls["kind"] == "text" and cls["text"]:
        try:
            parsed = json.loads(cls["text"])
            model = str(parsed.get("model") or "")
            stream = bool(parsed.get("stream"))
        except Exception:
            parsed = None

    ex["meta"].update({"model": model, "stream": stream, "req_bytes": len(raw),
                       "device": (dev or {}).get("name")})

    # ---- 控制台：请求侧全量 ----
    if DEBUG:
        _hr("[REQUEST] %s %s  bytes=%d  model=%s stream=%s" %
            (request.method, request.path, len(raw), model or "(未解析)", stream))
        print("-- 自定义头部（全量）--")
        dump_any(ex["headers"])
        print("\n-- query --")
        print(ex["query"] or "(空)")
        print("\n-- 原始请求体（逐字节原文，%s）--" % (cls["enc"] or cls["kind"]))
        print_raw("", raw, cls)
        if parsed is not None:
            print("\n-- 解析后全量结构（所有键，无白名单）--")
            dump_any(parsed)

    # ---- 请求侧替换（全部算完再整包发送）----
    body_to_send = raw
    if cls["kind"] == "text" and cls["text"] and rules:
        ctx = {"model": model, "target": "content"}
        new_text, recs, hit = rewrite_text(cls["text"], rules, ctx, "request")
        ex["records"].extend(recs)
        if hit:
            enc = cls["enc"] or "utf-8"
            try:
                body_to_send = new_text.encode(enc)
                ex["req"]["rewritten"] = True
                if DEBUG:
                    _hr("[REQUEST 改写后 · 将整包发送]")
                    print(new_text)
            except Exception as e:
                ex["records"].append({"id": "-", "name": "(编码)", "side": "request",
                                      "mode": "-", "status": "error",
                                      "detail": "回编码失败，改用原文: %s" % e})
                body_to_send = raw
    if DEBUG and ex["records"]:
        print_records(ex["records"])

    # ---- 目标上游 ----
    base = (api_base or upstream_default()).rstrip("/")
    url = base + "/chat/completions"
    if api_model and parsed is not None and model and api_model != model:
        try:
            parsed["model"] = api_model
            body_to_send = json.dumps(parsed, ensure_ascii=False).encode("utf-8") if cls["enc"] != "gb18030" \
                else body_to_send
        except Exception:
            pass

    headers = _forward_headers(ex["headers"], api_key, ct or "application/json")
    headers["Accept"] = "text/event-stream" if stream else "application/json"

    if DEBUG:
        print("\n[转发] → %s  (整包一次发送，%d 字节)" % (url, len(body_to_send)))

    try:
        up = requests.post(url, data=body_to_send, headers=headers,
                           stream=stream, timeout=(10, 600))
    except Exception as e:
        msg = "上游请求失败: %s" % e
        print("[错误] " + msg)
        ex["note"] = msg
        return Response(json.dumps({"error": {"message": msg, "type": "proxy_error"}},
                                   ensure_ascii=False), status=502,
                        mimetype="application/json")

    ex["meta"]["upstream_status"] = up.status_code

    if stream:
        ex["resp"] = {"kind": "sse"}
        gen = _rewrite_stream(up, rules, {"model": model, "target": "content"}, ex)

        def passthrough():
            try:
                for chunk in gen:
                    yield chunk
            except Exception as e:
                print("[流式中断] %s" % e)
                ex["note"] = "流式中断: %s" % e
            finally:
                ex["meta"]["resp_bytes"] = ex["meta"].get("resp_bytes", 0)
                if DEBUG:
                    _print_stream_summary(ex)
                    print_records(ex["records"])
                up.close()

        body_gen = throttle_stream(passthrough())
        resp_headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        return Response(body_gen, status=up.status_code,
                        content_type=up.headers.get("Content-Type", "text/event-stream"),
                        headers=resp_headers)

    rbody = up.content or b""
    ex["meta"]["resp_bytes"] = len(rbody)
    rct = up.headers.get("Content-Type", "")
    rcls = classify_bytes(rbody, rct)
    ex["resp"] = {"raw": rbody, "kind": rcls["kind"], "text": rcls["text"],
                  "note": rcls["note"], "enc": rcls["enc"], "bytes": len(rbody),
                  "content_type": rct}

    final_body = rbody
    if rcls["kind"] == "text" and rcls["text"] and rules:
        new_text, recs, hit = rewrite_text(rcls["text"], rules, {"model": model}, "response",
                                          ignore_target=True)
        ex["records"].extend(recs)
        if hit:
            try:
                final_body = new_text.encode(rcls["enc"] or "utf-8")
                ex["resp"]["rewritten"] = True
            except Exception as e:
                ex["records"].append({"id": "-", "name": "(编码)", "side": "response",
                                      "mode": "-", "status": "error",
                                      "detail": "回编码失败，改用原文: %s" % e})
                final_body = rbody

    if DEBUG:
        _hr("[RESPONSE 非流式 · %d 字节]" % len(rbody))
        print_raw("", rbody, rcls)
        try:
            robj = json.loads(rcls["text"]) if rcls["kind"] == "text" and rcls["text"] else None
        except Exception:
            robj = None
        if robj is not None:
            print("\n-- 解析后全量结构（含 usage/finish_reason/tool_calls 等所有键）--")
            dump_any(robj)
        if ex["resp"].get("rewritten"):
            _hr("[RESPONSE 改写后]")
            print(final_body.decode("utf-8", "replace"))
        print_records(ex["records"])

    out_headers = {}
    if rct:
        out_headers["Content-Type"] = rct
    ex["meta"]["elapsed"] = round(time.time() - t0, 3)
    return Response(final_body, status=up.status_code, headers=out_headers)


def upstream_default():
    cfg = read_config()
    return (cfg.get("api_base") or "http://127.0.0.1:11434/v1").strip()


@app.route("/v1/<path:sub>", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def passthrough(sub):
    """
    非 chat/completions 的任意 /v1/* ：只做全量捕获与透传，不改内容。
    用于闭源/自定义接口的"先看清再说"。
    """
    ex = ex_begin("other")
    cfg = read_config()
    raw = request.get_data(cache=True) or b""
    ct = request.headers.get("Content-Type", "")
    cls = classify_bytes(raw, ct)
    ex["method"] = request.method
    ex["path"] = request.full_path
    ex["query"] = request.query_string.decode("utf-8", "replace")
    ex["headers"] = {k: v for k, v in request.headers.items()}
    ex["req"] = {"raw": raw, "kind": cls["kind"], "text": cls["text"],
                 "note": cls["note"], "enc": cls["enc"], "bytes": len(raw),
                 "content_type": ct}
    if DEBUG:
        _hr("[OTHER] %s %s  bytes=%d（原样透传，不做替换）" %
            (request.method, request.full_path, len(raw)))
        dump_any(ex["headers"])
        print_raw("", raw, cls)

    base = upstream_default().rstrip("/")
    url = base + "/" + sub
    headers = _forward_headers(ex["headers"], cfg.get("api_key"), ct)
    try:
        up = requests.request(request.method, url, data=raw, headers=headers,
                             params=request.args, stream=True, timeout=(10, 600))
    except Exception as e:
        msg = "上游请求失败: %s" % e
        print("[错误] " + msg)
        return Response(json.dumps({"error": {"message": msg}}, ensure_ascii=False),
                        status=502, mimetype="application/json")

    rbody = up.content or b"" if request.method != "HEAD" else b""
    rcls = classify_bytes(rbody, up.headers.get("Content-Type", ""))
    ex["resp"] = {"raw": rbody, "kind": rcls["kind"], "text": rcls["text"],
                  "note": rcls["note"], "bytes": len(rbody),
                  "content_type": up.headers.get("Content-Type", "")}
    ex["meta"]["resp_bytes"] = len(rbody)
    if DEBUG:
        _hr("[OTHER RESPONSE] %d 字节" % len(rbody))
        print_raw("", rbody, rcls)
        try:
            if rcls["kind"] == "text" and rcls["text"]:
                obj = json.loads(rcls["text"])
                dump_any(obj)
        except Exception:
            pass
    out_headers = {}
    rct = up.headers.get("Content-Type")
    if rct:
        out_headers["Content-Type"] = rct
    return Response(rbody, status=up.status_code, headers=out_headers)


# ============================================================
# 启动
# ============================================================
def apply_console_mode():
    global DEBUG
    cfg = read_config()
    DEBUG = _to_bool(cfg.get("console_debug", True))
    return DEBUG


def _open_webui_url(host, port):
    """本机浏览器打开 WebUI。0.0.0.0 / :: 这类通配地址换成本机回环，否则浏览器打不开。"""
    h = str(host or "").strip()
    if h in ("", "0.0.0.0", "::", "[::]"):
        h = "127.0.0.1"
    return "http://%s:%s/" % (h, port)


def open_webui_later(host, port, delay=5.0):
    """启动后延迟几秒再打开 WebUI：等服务真正在监听，避免浏览器先报“无法访问”。"""
    url = _open_webui_url(host, port)

    def _run():
        time.sleep(delay)
        try:
            ok = webbrowser.open_new_tab(url)
            print(" 已打开界面: %s%s" % (url, "" if ok else "（系统未报告成功，可手动打开）"))
        except Exception as e:
            print(" 自动打开界面失败: %s（请手动访问 %s）" % (e, url))

    t = threading.Thread(target=_run, name="open-webui", daemon=True)
    t.start()
    return t


def main():
    global RUN_HOST, RUN_PORT, LISTEN_HOST, LISTEN_PORT, PRINT_RAW_SSE
    cfg = read_config()
    app_cfg = apply_console_mode()
    PRINT_RAW_SSE = _to_bool(cfg.get("print_raw_sse", False))
    _load_gpu_cfg()
    try:
        LISTEN_HOST = str(cfg.get("listen_host") or "127.0.0.1")
        LISTEN_PORT = int(cfg.get("listen_port") or 4010)
    except Exception:
        pass
    RUN_HOST, RUN_PORT = LISTEN_HOST, LISTEN_PORT
    if _gpu_cfg["enable"]:
        start_gpu_monitor()

    print("=" * 72)
    print(" 缤纷颜色 AI 代理 · v3（原始字节优先 / 区间切片替换）")
    print("=" * 72)
    print(" 监听      : http://%s:%s      WebUI: http://%s:%s/" %
          (RUN_HOST, RUN_PORT, RUN_HOST, RUN_PORT))
    print(" 上游默认  : %s" % (cfg.get("api_base") or "http://127.0.0.1:11434/v1"))
    print(" 数据目录  : %s" % DATA_DIR)
    print(" 界面文件  : %s" % UI_FILE)
    print(" 控制台    : %s（详细模式）  原始SSE帧: %s" %
          ("开" if app_cfg else "关", "打印" if PRINT_RAW_SSE else "不打印"))
    print(" 规则      : %d 条（%s）" % (len(load_rules()), RULES_FILE))
    print("=" * 72)

    # 启动 5 秒后按「修改服务地址 / 端口」里配置的地址自动打开 WebUI
    open_webui_later(RUN_HOST, RUN_PORT, 5)

    app.run(host=RUN_HOST, port=RUN_PORT, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
