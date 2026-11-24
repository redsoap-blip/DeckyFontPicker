"""字体选择器（纯 Decky 注入版，抽取嵌入）

- 字体枚举：fc-list 按 face 读取（family/style/weight/file/index/format/lang）
- 投递方式只有抽取嵌入（extract）：
  @font-face + 本地 HTTP 服务（127.0.0.1 + 随机端口 + 随机 token），
  .ttc/.otc 用 fontTools 抽出实际用到的 face，缓存到插件自己的缓存目录。
- local() 按名引用模式已完全弃用：不再生成按名引用的 @font-face，也不再做命中探测。
- 样式注入：调用 Decky 自身的 legacy 方法 inject_css_into_tab / remove_css_from_tab
  （不写 ~/homebrew/themes，不依赖 CSS Loader）；tab 发现 / 验活 / 弹窗监听一律走
  CEF 调试口——Decky Loader 本身也依赖它，无需「CEF 关闭」的探测回退，
  被移除的 legacy 兜底代码见 docs/LEGACY_FALLBACK.md
- 例外：notificationtoasts_* 弹窗窗口由 CEF 调试口的浏览器级 websocket 事件监听
  注入（见 TOAST_TAB_PREFIX 处注释）
"""

from __future__ import annotations  # PEP 563：注解惰性化为字符串，永不运行期求值（TypedDict 类体注解与内建泛型注解均不再抬高解释器地板）

import asyncio
import bisect
import concurrent.futures
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TypedDict
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

try:
    import decky

    _logger = decky.logger
except Exception:  # 本地跑测试时没有 decky 模块
    _logger = None


def log(message: str):
    if _logger is not None:
        try:
            _logger.info(f"[FontPicker] {message}")
            return
        except Exception:
            pass
    print(f"[FontPicker] {message}")


def _recent_log(limit: int = 200) -> dict:
    """读取本插件最新日志的尾部若干行（只读），供面板「复制日志」使用。"""
    try:
        names = [n for n in os.listdir(LOG_DIR) if n.endswith(".log")]
    except OSError as e:
        return {"ok": False, "error": f"日志目录不可读：{e.strerror or e}"}
    if not names:
        return {"ok": False, "error": "日志目录里还没有日志文件"}
    paths = [os.path.join(LOG_DIR, n) for n in names]
    try:
        latest = max(paths, key=os.path.getmtime)
        with open(latest, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError as e:
        return {"ok": False, "error": f"日志读取失败：{e.strerror or e}"}
    total = len(lines)
    shown = lines[-limit:] if total > limit else lines
    text = "\n".join(shown)
    if total > limit:
        text = f"（仅保留最近 {limit} 行，共 {total} 行）\n" + text
    return {
        "ok": True,
        "file": os.path.basename(latest),
        "lines": len(shown),
        "total": total,
        "text": text,
    }


HOME = os.path.expanduser("~")
PLUGIN_DIR = os.environ.get("DECKY_PLUGIN_DIR") or os.path.dirname(os.path.abspath(__file__))
# 自带 fontTools 的变体：把插件目录下的 vendor 放到 sys.path 最前。
# 走的是 PLUGIN_DIR 计算值，所以插件目录改名或移动后依然生效，
# 也不依赖系统 site-packages / user site 里有没有 fontTools。
VENDOR_DIR = os.path.join(PLUGIN_DIR, "vendor")
if os.path.isdir(VENDOR_DIR) and VENDOR_DIR not in sys.path:
    sys.path.insert(0, VENDOR_DIR)
SETTINGS_DIR = os.environ.get("DECKY_PLUGIN_SETTINGS_DIR") or os.path.join(
    HOME, "homebrew", "settings", "DeckyFontPicker"
)
RUNTIME_DIR = os.environ.get("DECKY_PLUGIN_RUNTIME_DIR") or os.path.join(
    HOME, "homebrew", "data", "DeckyFontPicker"
)
STATE_FILE = os.environ.get("FONTPICKER_STATE_FILE") or os.path.join(SETTINGS_DIR, "state.json")
# 本插件日志目录（Decky 的 logger 按插件名分目录写日志），面板「复制日志」从这里读最新文件
LOG_DIR = os.environ.get("DECKY_PLUGIN_LOG_DIR") or os.path.join(
    HOME, "homebrew", "logs", "DeckyFontPicker"
)
# 抽取出来的单 face 缓存，只放插件自己的目录
CACHE_DIR = os.environ.get("FONTPICKER_CACHE_DIR") or os.path.join(RUNTIME_DIR, "fonts")

# Decky 自己的本地服务（不是 Steam 的 CEF 调试口）
DECKY_HOST = "127.0.0.1"
DECKY_PORT = int(os.environ.get("SERVER_PORT", "1337"))

FC_FORMAT = "%{family}\t%{style}\t%{weight}\t%{file}\t%{index}\t%{fontformat}\t%{lang}\t%{spacing}\t%{charset}\n"
# 浏览器能直接用的格式（PCF/BDF/Type1 位图字体剔除）
USABLE_FORMATS = {"TrueType", "CFF", "CFF2", "WOFF", "WOFF2"}
COLLECTION_EXT = {".ttc", ".otc"}
DIRECT_EXT = {".ttf", ".otf", ".woff", ".woff2"}
MIME_BY_EXT = {
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}

# fontconfig 的 weight 数值 -> CSS font-weight
_FC_WEIGHTS = [
    (0, 100), (40, 200), (50, 300), (55, 350), (75, 400), (80, 400),
    (100, 500), (180, 600), (200, 700), (205, 800), (210, 900), (215, 950),
]
# 抽出来的单 face 小于这个体积才再压成 woff2，否则直接用 ttf
# （CJK 全字集 ttc 单 face 转 woff2 实测约 54s，得不偿失）
WOFF2_MAX_BYTES = 3 * 1024 * 1024
# 抽取缓存上限：按文件算（不是按字体/字重算）。最坏实况：西文 ttc 三字重的
# 整 face + 剔字产物共 6 个 + 中文槽 ttc 三字重 3 个 = 9，上限从 2 提到 9；
# 启动清理改为按 state 反推保护集，清理的「保护优先于上限」逻辑不变
CACHE_KEEP_FILES = 9
CACHE_EXTS = (".ttf", ".otf", ".woff", ".woff2")
# 预览子集缓存：只保留字节上限，不再限制文件数（低配机预热几十个字体时，
# 40 文件上限会把一部分挤出缓存、反复冷抽面）。字节上限默认 8MB，高级分区
# 滑块可在 1-30MB 间调节，state 的 preview_cache_mb 为准。
PREVIEW_CACHE_DEFAULT_MB = 8
# 区域模式缓存总量上限（修订 6）：区域满配保护（4 页 × 5 区域 × 双脚本 × 至多 3 字重
# + 剔字产物）。沿 1.4.23 _norm_preview_cache_mb 的收敛口径，钳制范围 [16,512] MiB；
# 文件数 LRU 保留之后若缓存目录 face 文件总字节仍超上限，从最旧的非保护文件开始删除
# （保护集绝对保留，见 _prune_font_cache 的 max_bytes）。
REGION_CACHE_MAX_MB = 96

PREFERRED_CJK = [
    "Noto Sans CJK SC",
    "Noto Sans SC",
    "Source Han Sans SC",
    "Source Han Sans CN",
    "Noto Sans CJK TC",
    "Noto Sans CJK JP",
    "WenQuanYi Micro Hei",
    "WenQuanYi Zen Hei",
    "Droid Sans Fallback",
]

EMOJI_FALLBACK = ["Twemoji", "Noto Color Emoji"]

# 注入模式：只保留抽取嵌入（local() 按名引用已弃用）
MODE_EXTRACT = "extract"
# 内部 family 名：注入时用它承载 @font-face，重新注入时旧的会被整体替换。
# 分槽注入用双族：西文槽挂 INTERNAL_FAMILY，CJK 槽挂 INTERNAL_FAMILY_CJK。
# 兜底内部族：西文槽剔字且 CJK 槽空时，西文字体的完整版 face 以这个族名
# 回填栈的 CJK 位置（@font-face 真绑定，不依赖按名系统字体解析）；
# 文件与西文槽共用同一份，不新增缓存命名。
# _build_css 一律引用这些常量（不写字面量）、payload 也从这里取，两处不会漂移。
INTERNAL_FAMILY = "DeckyFontPicker"
INTERNAL_FAMILY_CJK = "DeckyFontPicker-CJK"
INTERNAL_FAMILY_FULL = "DeckyFontPicker-Full"
STEAM_UI_FONT = "Motiva Sans"  # Steam 自带 UI 字体（PUA 图标字形在其中）。改名时改这一处，
                               # 并同步前端 dist/index.js CSS 里的两处 Motiva Sans（该文件有互指注释）。

# 列表样张懒加载：行内 / 展开块四语言样张用到的全部字符。后端按这张表把每个字体
# 抽成只含样张字形的极小子集（几 KB），经 FontServer 以 @font-face 提供给前端。
# Steam CEF 跑在 pressure-vessel 沙箱里，按 family 名引用系统字体一律 fallback，
# 只有 @font-face + 127.0.0.1 URL 这种真绑定才生效（当前全局注入已实证）。
# 子集产物放 CACHE_DIR/preview/ 子目录：主 face 的 9 文件 LRU 只扫 CACHE_DIR 顶层，
# 不会误删预览子集，预览子集也不占用那 9 个名额。
# 与前端 dist/index.js 的 SAMPLES 常量互指：改样张文本必须 bump #pv2
# （_prepare_preview_face 的缓存键盐）并同步本字符表。
PREVIEW_SAMPLE_CHARS = (
    "The quick brown fox jumps over 0123"
    "永和九年 岁在癸丑 汉字预览"
    "いろはにほへと 漢字カタカナ"
    "다람쥐 헌 쳇바퀴 한글"
)
PREVIEW_CACHE_SUBDIR = "preview"

# 方案 D：西文槽剔字掩码（基线版）。西文 face 的 cmap 命中这些区间时，
# 用 fontTools subset 剔除后再注入，保证字体栈里西文槽不会抢走中日韩字形。
# 区间由原 B 方案 CJK 表扩充而来（含 PUA）；v2 实机修订：补入谚文字母等
# 相邻区——实测谚文音节被剔后，HarfBuzz 会用保留的谚文字母（ㄷㅏㄴ）分解
# 渲染「한」，以栈首身份遮住 CJK 槽/Full 回填，故字母区必须一并剔掉。
LATIN_STRIP_RANGES_BASE = [
    (0x1100, 0x11FF),  # 谚文字母（v2）：无它则谚文音节被分解渲染，遮蔽 CJK 槽
    (0x2E80, 0x2FDF),  # CJK 部首与符号
    (0x3000, 0x312F),  # CJK 符号标点 + 平假名
    (0x3130, 0x318F),  # 谚文兼容字母
    (0x31A0, 0x31BF),  # 注音符号扩展（v2）
    (0x31C0, 0x31EF),  # CJK 笔画（v2）
    (0x31F0, 0x31FF),  # 片假名音标扩展
    (0x3400, 0x4DBF),  # CJK 扩展 A
    (0x4E00, 0x9FFF),  # CJK 统一表意文字
    (0xA960, 0xA97F),  # 谚文字母扩展-A（v2）
    (0xAC00, 0xD7FF),  # 谚文音节
    (0xF900, 0xFAFF),  # CJK 兼容表意文字
    (0xFE10, 0xFE4F),  # 竖排形式 + CJK 兼容形式（v2 起点前移）
    (0xFF00, 0xFFEF),  # 全角/半角形式
    (0x1B000, 0x1B0FF),  # 日文补充长音符号/小假名（v2）
    (0x20000, 0x2FA1F),  # CJK 扩展 B~F
    (0xE000, 0xF8FF),  # 私有区（PUA）：Steam 图标字形在自带的 Motiva Sans 内，防自装字体抢
]
# 剔字掩码版本：掩码内容变更（如 v2 补入谚文字母区）时 +1，产物文件名随之
# 变化，旧产物自然失效并按陈旧缓存清理，不需要手工清缓存
LATIN_STRIP_MASK_VERSION = 2


def _strip_variant():
    """固定使用基础剔字掩码的缓存后缀。"""
    return f".latin{LATIN_STRIP_MASK_VERSION}"

# 三个注入目标。
# 主界面标题是稳定的；QuickAccess / MainMenu 在 Steam 里永远带动态后缀
# （实测 QuickAccess_uid2 … QuickAccess_uid236，随 CEF 上下文创建自增），
# 所以这两个目标需要先发现当前 uid，再用 "QuickAccess_uid<uid>" 精确注入。
TARGETS = [
    ("main", "Home", ["Steam 大屏幕模式", "Steam Big Picture Mode", "Steam", "SP"]),
    ("menu", "MainMenu", []),
    ("qam", "QuickAccess", []),
]
DYNAMIC_PREFIX = {"menu": "MainMenu_uid", "qam": "QuickAccess_uid"}
# 兜底 tab：注入成功也不代表大屏界面真的用上了样式，状态里一律不算「已注入」。
# SharedJSContext 已从 main 候选里移除，这里只作为历史 state / 未来兜底的防御。
FALLBACK_TABS = {"SharedJSContext"}
# 弹窗（好友上线 / 正在游玩提示）是 Steam 按需创建的独立 CEF 窗口，
# 标题形如 notificationtoasts_<n>。窗口生老病死全靠事件，现有注入窗口追不上，
# 所以挂一个浏览器级 websocket 监听 targetCreated /
# targetInfoChanged / targetDestroyed，命中弹窗立即注入 / 随销毁拆除。
# 纯事件驱动、零轮询。
TOAST_TAB_PREFIX = "notificationtoasts"
TOAST_WS_BACKOFF = (2.0, 5.0, 15.0, 30.0)  # websocket 断线重连退避，用尽后按 30 s
_LIVE = None  # 当前 Plugin 实例，供 Decky 以类为 self 回调时回落
# UI 模式事件驱动的有界注入窗口：前端订阅 Steam 的 UI 模式变化（大屏 4 / 桌面 7），
# 变化那一刻三个页面的文档都会销毁重建，只在这个时刻补注入；窗口之外后台完全静默。
UI_MODE_BIG_PICTURE = 4
UI_MODE_DESKTOP = 7
WINDOW_DELAY = 2.0  # 模式切换后先等页面回调建完
WINDOW_BACKOFF = (0.5, 1.0, 2.0, 4.0, 8.0)  # 单次窗口内的重试退避，用尽后按 8 s 继续
WINDOW_TOTAL = 30.0  # 单次窗口总时长上限：覆盖大屏切换后页面创建 + 登录慢导致的短暂延迟；到期后由用户动作或下一次 UI 模式变化重开窗
# CEF 调试口：直接读 Steam 的 /json/list，一次列出全部 tab。
# 前置条件：Steam 设置 → 开发者 → 「CEF 远程调试」（底层是给 steamwebhelper 加
# --remote-debugging-port）——Decky Loader 本身也依赖该调试口。
CEF_PORTS = (8080, 8081)
CEF_TIMEOUT = 0.5
CEF_CACHE_TTL = 0.3
CEF_TAB_RE = re.compile(r"^(MainMenu|QuickAccess)_uid(\d+)$")
_CEF_CACHE = {"at": 0.0, "tabs": None, "port": None, "why": "", "state": None}
_CEF_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# fontconfig 读取
# --------------------------------------------------------------------------- #

class _KeyedError(RuntimeError):
    """面向用户的错误：message 保留中文（日志用），key/args 供前端按语言显示。"""

    def __init__(self, key, args=(), message=None):
        self.key = key
        self.args_ = list(args)
        super().__init__(message or key)


def _elapsed_ms(t0):
    """自 t0（time.monotonic()）起经过的毫秒数，用于耗时日志。"""
    return int((time.monotonic() - t0) * 1000)


def _run(args, timeout=20):
    env = None
    if os.path.isdir(VENDOR_DIR):
        env = dict(os.environ)
        prev = env.get("PYTHONPATH")
        env["PYTHONPATH"] = VENDOR_DIR + (os.pathsep + prev if prev else "")
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)


def _css_weight(fc_weight) -> int:
    try:
        value = float(fc_weight)
    except (TypeError, ValueError):
        return 400
    best = min(_FC_WEIGHTS, key=lambda item: abs(item[0] - value))
    return best[1]


def _has_zh(lang):
    for tag in (lang or "").split("|"):
        if tag == "zh" or tag.startswith("zh-") or tag in ("yue",):
            return True
    return False


# 日文 / 韩文：fontconfig 里是 ja、ko（以及可能的 ja-*、ko-* 变体）；
# 注意 "kok"（孔卡尼语）不是韩文，所以只按整词或 "ko-" 前缀匹配，不做裸前缀
def _has_ja(lang):
    for tag in (lang or "").split("|"):
        if tag == "ja" or tag.startswith("ja-"):
            return True
    return False


def _has_ko(lang):
    for tag in (lang or "").split("|"):
        if tag == "ko" or tag.startswith("ko-"):
            return True
    return False


# 主语言：优先看族名里的地区标记（Noto ... CJK JP / SC 这类），JP→ja、KR→ko、SC/TC/HK/CN→zh。
# fontconfig 的 lang 是字母序（第一条通常是 aa），不能当“主语言”，所以没有地区标记时
# 返回空串，前端再回退到 zh > ja > ko 的覆盖规则。
def _primary_lang(family):
    for token in reversed(re.findall(r"[A-Za-z]+", family or "")):
        up = token.upper()
        if up == "JP":
            return "ja"
        if up == "KR":
            return "ko"
        if up in ("SC", "TC", "HK", "CN"):
            return "zh"
    return ""


# 「含中文」判定：不是中文主字体（lang 不含 zh），但 charset 与 CJK 统一表意文字
# 的交集达到这个码位数，才算「字符集里确实带汉字」，避免只带几个汉字就误入。
ZH_EXTRA_MIN_CHARS = 500
ZH_RANGES = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF))  # 扩展 A + 基本区


def _parse_charset(spec) -> list[tuple[int, int]]:
    """解析 fontconfig 的 charset（"20-7e a0-ff 4e00-9fff" 这种区间串）。"""
    ranges = []
    for token in (spec or "").split():
        lo, sep, hi = token.partition("-")
        try:
            start = int(lo, 16)
            end = int(hi, 16) if sep else start
        except ValueError:
            continue
        if end >= start:
            ranges.append((start, end))
    return ranges


def _cjk_coverage(ranges) -> int:
    """charset 区间与 CJK 统一表意文字区间的交集码位数（同一码位只算一次）。"""
    if not ranges:
        return 0
    merged = []
    for lo, hi in sorted(ranges):
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    total = 0
    for zlo, zhi in ZH_RANGES:
        for lo, hi in merged:
            if hi < zlo or lo > zhi:
                continue
            total += min(hi, zhi) - max(lo, zlo) + 1
    return total


def _faces():
    """返回去重后的 face 列表。"""
    try:
        proc = _run(["fc-list", "-f", FC_FORMAT])
    except Exception as exc:  # pragma: no cover - 环境异常
        log(f"fc-list 失败: {exc}")
        return []
    if proc.returncode != 0:
        log(f"fc-list 返回 {proc.returncode}: {proc.stderr.strip()[:200]}")
        return []

    faces = []
    seen = set()
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        families = [f.strip() for f in parts[0].split(",") if f.strip()]
        if not families:
            continue
        path = parts[3].strip()
        ext = os.path.splitext(path)[1].lower()
        fmt = parts[5].strip()
        if not path or not os.path.isfile(path):
            continue
        # face 文件 mtime（单位：秒），用于「最新安装」排序（family 取所有 face 的最小值）
        try:
            mtime = int(os.path.getmtime(path))
        except OSError:
            mtime = 0
        if ext not in DIRECT_EXT and ext not in COLLECTION_EXT:
            continue
        if fmt and fmt not in USABLE_FORMATS:
            continue
        try:
            index = int(parts[4].strip() or 0)
        except ValueError:
            index = 0
        try:
            spacing = int(float(parts[7].strip() or 0))
        except (IndexError, ValueError):
            spacing = 0
        zh = _has_zh(parts[6].strip())
        ja = _has_ja(parts[6].strip())
        ko = _has_ko(parts[6].strip())
        charset = parts[8] if len(parts) > 8 else ""
        # 已在「中文」类的字体不再进「含中文」，两类不重叠
        zh_extra = (not zh) and _cjk_coverage(_parse_charset(charset)) >= ZH_EXTRA_MIN_CHARS
        key = (families[0], parts[1].strip(), path, index)
        if key in seen:
            continue
        seen.add(key)
        faces.append(
            {
                "family": families[0],
                "aliases": families,
                "style": parts[1].strip(),
                "weight": _css_weight(parts[2]),
                "file": path,
                "mtime": mtime,
                "index": index,
                "format": fmt,
                "zh": zh,
                "ja": ja,
                "ko": ko,
                # fontconfig 的 lang（"zh-cn|en|ja" 这种），前端直接展示覆盖范围
                "lang": parts[6].strip(),
                # fontconfig charset 原始区间串：D 预检用它免 fontTools 进程内解析（与
                # zh_extra 判定同源同列），缺失时（len(parts)<=8）为空串，预检走 fontTools 兜底
                "charset": charset,
                "zh_extra": zh_extra,
                # fontconfig 的 spacing：90 = dual、100 = mono、110 = charcell 都按等宽处理
                # （实测 JetBrains Mono、霞鹜文楷等宽 标的是 90）；0/其它 = 比例字体
                "mono": spacing in (90, 100, 110),
                "collection": ext in COLLECTION_EXT,
            }
        )
    return faces


# 系统字体目录：全部 face 都落在这些目录下时，family 视为「系统自带」
_SYSTEM_FONT_DIRS = ("/usr/share", "/usr/local/share")


def _is_system_face_path(path):
    """face 文件是否位于系统字体目录（/usr/share 或 /usr/local/share）。"""
    p = (path or "").rstrip("/")
    return any(p == d or p.startswith(d + "/") for d in _SYSTEM_FONT_DIRS)


def _family_map_build():
    """family 映射构建（走 fc-list 子进程，较慢，由 _family_map 缓存包装）。"""
    families = {}
    for face in _faces():
        entry = families.setdefault(
            face["family"],
            {"name": face["family"], "aliases": [], "faces": [], "langs": [], "zh": False, "ja": False, "ko": False, "primary": _primary_lang(face["family"]), "zh_extra": False, "mono": False, "install_mtime": None, "is_system": True},
        )
        # 每个 face 的 family 字段会带上该 face 自己的派生名（如 "Fira Sans Light"），
        # 这里按 family 合并成别名集合，仅用于前端搜索与显示，不参与选面。
        for alias in face["aliases"]:
            if alias != face["family"] and alias not in entry["aliases"]:
                entry["aliases"].append(alias)
        entry["faces"].append(face)
        # lang 覆盖按 face 顺序去重合并，保留 fontconfig 的原始顺序
        for tag in face["lang"].split("|"):
            tag = tag.strip()
            if tag and tag not in entry["langs"]:
                entry["langs"].append(tag)
        entry["zh"] = entry["zh"] or face["zh"]
        entry["ja"] = entry["ja"] or face["ja"]
        entry["ko"] = entry["ko"] or face["ko"]
        entry["zh_extra"] = entry["zh_extra"] or face["zh_extra"]
        entry["mono"] = entry["mono"] or face["mono"]
        # 安装时间取所有 face 文件 mtime 的最小值（最早出现的那个文件，单位秒）；
        # 只有全部 face 都在系统字体目录下才算系统字体
        mtime = face.get("mtime") or 0
        if mtime and (entry["install_mtime"] is None or mtime < entry["install_mtime"]):
            entry["install_mtime"] = mtime
        if not _is_system_face_path(face["file"]):
            entry["is_system"] = False
    return families


# ── fc-list 结果缓存 ──
# fc-list 子进程约 100–300ms，而 _family_map 被 set_font / 面板刷新 / 注入流程高频调用；
# TTL 内直接复用上次结果，装/删系统字体后最多 FAMILY_TTL 秒内可见，面板重开不受影响。
# 模式与 _TOKEN_CACHE / _FT_CACHE 一致：双检 + 锁，避免并发线程重复跑 fc-list。
FAMILY_TTL = 10.0
_FAMILY_CACHE = {"at": 0.0, "data": None, "lock": threading.Lock()}


def _family_map(force=False) -> "dict[str, FamilyEntry]":
    """返回 family 映射；TTL 内复用缓存，force=True 强制重跑 fc-list。"""
    now = time.time()
    if not force and _FAMILY_CACHE["data"] is not None and now - _FAMILY_CACHE["at"] < FAMILY_TTL:
        return _FAMILY_CACHE["data"]
    with _FAMILY_CACHE["lock"]:
        now = time.time()
        if not force and _FAMILY_CACHE["data"] is not None and now - _FAMILY_CACHE["at"] < FAMILY_TTL:
            return _FAMILY_CACHE["data"]
        _t0 = time.monotonic()
        _FAMILY_CACHE["data"] = _family_map_build()
        log(f"[耗时] 字体列表重建（fc-list）: {_elapsed_ms(_t0)} ms，共 {len(_FAMILY_CACHE['data'])} 个族")
        _FAMILY_CACHE["at"] = now
        return _FAMILY_CACHE["data"]


def _lang_display_order(tags) -> list:
    """lang 展示顺序：中文 → 英文 → 常见西文/日韩 → 其它（同组内保持 fontconfig 原顺序）。

    fontconfig 的 lang 按字母排序，直接截前几个只会看到 aa/ab/af 这类冷门项，
    对用户没有意义，所以只在展示层重新分组。
    """
    common = [
        "en", "de", "fr", "es", "it", "pt", "nl", "ru",
        "pl", "tr", "sv", "da", "fi", "nb", "cs", "ja", "ko",
    ]
    rank = {tag: i for i, tag in enumerate(common)}

    def group(tag):
        t = tag.lower()
        base = t.split("-")[0]
        if t == "zh" or t.startswith("zh-") or t == "yue":
            return 0
        if base == "en":
            return 1
        if base in rank:
            return 2
        return 3

    def order(tag):
        t = tag.lower()
        base = t.split("-")[0]
        return (group(tag), rank.get(base, 99))

    return sorted(tags, key=order)


# --------------------------------------------------------------------------- #
# 类型注解（纯注解，运行期无强校验）
#
# TypedDict 只给类型检查器/读者描述字典结构，运行期不做任何键或类型校验：
# 缺键、多键、类型不符都不会报错，实际行为与本文件 1.4.19 完全一致。
# 字段以下方构造点的实码为准（_faces / _family_map_build / Plugin._payload）；
# total=False 表示所有键都可能缺省（face 按条件带键、payload 失败路径才补键）。
# --------------------------------------------------------------------------- #


class FaceDict(TypedDict, total=False):
    """_faces() 构造的单个 face（_family_map_build 原样收进 entry["faces"]）。"""

    family: str  # face 自己的派生族名（如 "Fira Sans Light"），映射键
    aliases: list[str]  # 全部族名（含主名），仅用于搜索/显示，不参与选面
    style: str  # fontconfig 的样式名（Regular / Bold / Italic …）
    weight: int  # _css_weight 折算的 CSS 字重（400/500/700 …）
    file: str  # 字体文件绝对路径
    mtime: int  # 文件 mtime（秒），「最新安装」排序用，取不到为 0
    index: int  # 集合字体里的 face 序号，单文件为 0
    format: str  # fontconfig 报的格式（TrueType / CFF …）
    zh: bool  # lang 含中文
    ja: bool  # lang 含日文
    ko: bool  # lang 含韩文
    lang: str  # fontconfig 的原始 lang 串（"zh-cn|en|ja" 这种）
    charset: str  # fontconfig charset 原始区间串（"20-7e a0-ff …"），D 预检免 fontTools 解析用
    zh_extra: bool  # 非 zh 字体但 charset 带足量汉字（「含中文」类）
    mono: bool  # 等宽（fontconfig spacing 90/100/110 都算）
    collection: bool  # 是否 .ttc/.otc 集合（抽取嵌入需要 fontTools）


class FamilyEntry(TypedDict, total=False):
    """_family_map_build() 构造的 family 映射值。"""

    name: str  # 主族名（等于映射键）
    aliases: list[str]  # 按 family 合并去重后的族名集合（含主名）
    faces: list[FaceDict]  # 该族全部 face
    langs: list[str]  # 全部 face 的 lang 标签去重合并（保持 fontconfig 原顺序）
    zh: bool  # 任一 face 含中文
    ja: bool  # 任一 face 含日文
    ko: bool  # 任一 face 含韩文
    primary: str  # 族名地区标记推断的主语言（zh/ja/ko），推断不出为空串
    zh_extra: bool  # 任一 face 属「含中文」
    mono: bool  # 任一 face 等宽
    install_mtime: int | None  # 所有 face mtime 的最小值（秒），还没有 face 时 None
    is_system: bool  # 所有 face 都在系统字体目录下（缺省 True，遇外部目录置 False）


class StatePayload(TypedDict, total=False):
    """Plugin._payload() 返回的面板状态（_apply 等失败路径会再补 error* 键）。"""

    ok: bool  # _payload 恒 True；失败路径翻 False 并补 error / error_key / error_args
    inject_level: str  # _inject_status 四态：done / healed / failed / none
    inject_text: str  # 最近一次用户注入的时间戳文案
    heal_text: str  # 最近一次自动补注的时间戳文案
    mode: str  # 投递模式，恒 MODE_EXTRACT
    family: str | None  # 当前注入的族名，未注入为 None
    family_cjk: str | None  # CJK 槽族名（state 原值），未设置为 None
    has_css: bool  # 是否已有注入的 CSS
    targets: list  # 注入目标逐项状态（key/label/tab/ok/fallback）
    server: dict  # {"running": bool, "port": int}
    woff2_ok: bool  # 系统 Python 有无 brotli（woff2 压缩可用性），前端提示行用
    fallback: list  # 回退链族名列表（_detail["fallback"]，无 detail 时 []）
    zh: bool | None  # 所选族是否含中文（_detail["zh"]，未注入为 None）
    regular: dict | None  # 西文 Regular 槽 face 详情（face_info），无则 None
    medium: dict | None  # 西文 Medium 槽 face 详情，无则 None
    bold: dict | None  # 西文 Bold 槽 face 详情，无则 None
    cjk: dict | None  # CJK 槽 face 详情，无则 None
    cjk_split: bool  # 分槽注入开关
    synth_weight_none: bool  # 去掉合成粗斜体开关（缺省开）
    preview: bool  # 预览开关（档位非 0）
    preview_level: int  # 预览档位
    expand_level: int  # 预览展开档位
    preview_cache_mb: int  # 预览子集缓存字节上限（MB），1-30，默认 8（高级分区滑块）
    region: dict  # 区域模式状态块 {mode, schema_version, global, pages, heading_fallback, registry_version}（与前端 JSDoc 单点同步）
    desktop_config: bool  # 桌面配置器探针开关（state 键 desktop_config，缺省 false）
    config_url: str | None  # 桌面配置页完整 URL（开关开且 FontServer 在跑才有值，否则 None）
    strip: dict  # 剔字记账 {"done": bool, "fallback": bool}
    full_backfill: bool  # 完整版 face 是否以 Full 内部族回填
    uid: str | None  # 当前已发现的 UI uid
    favorites: list  # 收藏列表（清洗后）
    history: list  # 历史记录
    cef: dict  # {"port": int|None, "tabs": int|None, "error": str}
    # ---- 条件键：失败 / 卸载路径才出现 ----
    error: str  # 失败原因（人类可读中文）
    error_key: str  # 前端按语言显示用的错误键（err.*）
    error_args: list  # 错误键的插值参数
    removed: int  # 卸载路径删除的样式条数


def list_families(families=None) -> list[dict]:
    out = []
    for name, entry in (families if families is not None else _family_map()).items():
        weights = sorted({f["weight"] for f in entry["faces"]})
        langs = _lang_display_order(entry["langs"])
        item = {
            "family": name,
            "aliases": entry["aliases"],
            "zh": entry["zh"],
            "weights": weights,
            "has_bold": any(w >= 600 for w in weights),
            "faces": len(entry["faces"]),
            # 前几个 lang 标签 + 总数，前端一行内展示覆盖范围（完整列表太大）
            "langs": langs[:8],
            "lang_count": len(langs),
        }
        if entry["mono"]:
            item["mono"] = True  # 只在等宽时才带这个键，减小返回体
        if entry["ja"]:
            item["ja"] = True  # 同上：只在 lang 含日文时才带
        if entry["ko"]:
            item["ko"] = True  # 同上：只在 lang 含韩文时才带
        if entry["primary"]:
            item["primary"] = entry["primary"]  # 族名地区标记给出的主语言（zh / ja / ko）
        if entry["zh_extra"]:
            item["zh_extra"] = True  # 同理：只在命中「含中文」时才带这个键
        # 「最新安装」排序用的字段：
        # install_mtime = 该 family 所有 face 文件 mtime 的最小值（最早落盘的文件，单位：秒）
        if entry.get("install_mtime") is not None:
            item["install_mtime"] = int(entry["install_mtime"])
        # is_system = 所有 face 都在 /usr/share 或 /usr/local/share 下（缺省视为 false）
        if entry.get("is_system"):
            item["is_system"] = True
        out.append(item)
    # 排序：中文 → 含中文 → 其它（仅影响「全部字体」列表的先后）
    out.sort(key=lambda item: (0 if item["zh"] else 1 if item.get("zh_extra") else 2, item["family"].lower()))
    return out


def _face_score(face):
    """倾斜/压缩/非常规字形排在后面。"""
    style = (face.get("style") or "").lower()
    italic = 2 if ("italic" in style or "oblique" in style) else 0
    width = 1 if any(w in style for w in ("condensed", "compressed", "narrow", "expanded", "wide")) else 0
    plain = 0 if ("regular" in style or "normal" in style or "book" in style) else 1
    return (italic, width, plain)


def _pick_faces(entry, prefer_zh=True) -> "tuple[FaceDict | None, FaceDict | None, FaceDict | None]":
    """挑 Regular(≈80) / Medium(≈100) / Bold(≈200)，返回三元组。

    prefer_zh 控制是否优先在「含中文字形」的 face 里挑：CJK 槽保持 True（1.4.2 行为）；
    西文槽分槽注入时传 False —— 否则抽一个带汉字的西文字体会优先挑到它里面
    带中文的那个 face（坑 4），剔字前它会以栈首身份遮蔽中日韩回退。
    Medium 只在家族里确实有 CSS 500 的 face（fc ≈100，如 Noto Medium）时返回，
    绝不拿 400/700 凑数；与 Regular 同一个 face 时置空，不重复注册。
    """
    faces = entry["faces"]
    if prefer_zh:
        zh_faces = [f for f in faces if f["zh"]]
        pool = zh_faces or faces
    else:
        pool = faces

    def closest(target, minimum=None, exact=None):
        candidates = [f for f in pool if minimum is None or f["weight"] >= minimum]
        if exact is not None:
            candidates = [f for f in candidates if f["weight"] == exact]
        if not candidates:
            return None
        return min(
            candidates,
            key=lambda f: (abs(f["weight"] - target),) + _face_score(f) + (f["collection"],),
        )

    regular = closest(400)
    medium = closest(500, exact=500)
    bold = closest(700, minimum=600)
    if medium is not None and regular is not None and medium["file"] == regular["file"] and medium["index"] == regular["index"]:
        medium = None  # 同一个 face 不需要重复注册
    if bold is not None and regular is not None and bold["file"] == regular["file"] and bold["index"] == regular["index"]:
        bold = None  # 同一个 face 不需要重复注册
    return regular, medium, bold


def _pick_auto_cjk(families, family):
    """现行为的自动 CJK 回退：PREFERRED_CJK 里第一个已安装且非自身的族，
    兜底再挑任意一个 zh 族。返回 0 或 1 个族名的列表。"""
    for name in PREFERRED_CJK:
        if name in families and name != family:
            return [name]
    for name, entry in families.items():
        if entry["zh"] and name != family:
            return [name]
    return []


def _build_chain(families, family, has_zh):
    """1.4.2 行为的回退链：所选字体不含中文时自动补一个已安装的 CJK 族，
    再固定接 emoji 与通用回退。返回值不含内部族名。"""
    chain = _pick_auto_cjk(families, family) if not has_zh else []
    chain.extend(EMOJI_FALLBACK)
    chain.extend(["system-ui", "sans-serif"])
    return chain


def _fallback_families(families, family, has_zh, split_on=False, cjk_family=None):
    """主开关开时在现行为之上做分槽调整；关时逐字节等价于 1.4.2 的 _build_chain。

    - 分槽开 + CJK 槽已选：中日韩字形由 DeckyFontPicker-CJK 内部族承担，不再自动补；
    - 分槽开 + CJK 槽未选（跟随系统）：西文槽已剔字、不再覆盖 CJK，
      无条件自动补一个 PREFERRED_CJK（剔字后 has_zh 的前提已不成立）；
    - 分槽开（两种情况都）：追加 "Motiva Sans" —— Steam 自带字体（clientui.uifont），
      PUA 图标字形打包在它里面，剔字掩码清掉 PUA 后图标由这里兜底；
      Steam 改名时这里要跟着调整。
    - 分槽开 + CJK 槽空 + 西文槽剔字时，_prepare_extract 会把这里的自动补族
      替换为 INTERNAL_FAMILY_FULL 完整版 @font-face 回填（见该函数）。
    """
    if not split_on:
        return _build_chain(families, family, has_zh)
    if cjk_family:
        chain = []
    else:
        chain = _pick_auto_cjk(families, family)
    chain.append(STEAM_UI_FONT)
    chain.extend(EMOJI_FALLBACK)
    chain.extend(["system-ui", "sans-serif"])
    return chain


# --------------------------------------------------------------------------- #
# 字体资源：抽取 / 压缩 / 缓存
# --------------------------------------------------------------------------- #

def _system_python():
    for candidate in ("/usr/bin/python3", "/usr/bin/python", "python3"):
        if candidate.startswith("/") and os.path.exists(candidate):
            return candidate
    return "python3"


def _helper():
    return os.path.join(PLUGIN_DIR, "face_extract.py")


def _cache_key(face):
    try:
        st = os.stat(face["file"])
        stamp = f'{face["file"]}|{face["index"]}|{st.st_mtime_ns}|{st.st_size}'
    except OSError:
        stamp = f'{face["file"]}|{face["index"]}'
    return hashlib.sha1(stamp.encode("utf-8")).hexdigest()[:16]


def _touch(path):
    """刷新 mtime，作为「最近使用时间」记录。"""
    try:
        os.utime(path, None)
    except OSError:
        pass


def _human_size(size):
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _is_cache_file(path):
    if not path:
        return False
    return os.path.dirname(os.path.abspath(path)) == os.path.abspath(CACHE_DIR)


def _prune_font_cache(protect=(), keep=CACHE_KEEP_FILES, max_bytes=None):
    """只保留最近使用的 keep 个缓存 face 文件，其余删除。

    protect 里的文件（正在注入/刚写入）一定保留，并计入 keep 名额。
    按 mtime 排序（命中缓存时会 _touch 刷新，所以 mtime 即最近使用时间）。
    只处理缓存目录内 *.ttf/*.otf/*.woff/*.woff2，不删目录、不碰其它目录；
    删除失败只记日志，不抛异常影响注入。返回删除数量。
    *.part 为 helper 崩溃残留的临时文件（face_extract.py 原子改名前写 out+".part"），
    超 5 分钟的在此收尾删除。
    max_bytes（修订 6）：缓存目录 face 文件总字节上限，None = 按 _norm_region_cache_mb
    收敛 REGION_CACHE_MAX_MB（96 MiB，钳制 [16,512]）。文件数 LRU 保留之后若存活总
    字节仍超上限，从最旧的非保护文件开始删除（保护集绝对保留，日志沿用既有话术）。
    """
    if max_bytes is None:
        max_bytes = _norm_region_cache_mb(REGION_CACHE_MAX_MB) * 1024 * 1024
    protected = {os.path.abspath(p) for p in protect if p}
    try:
        names = os.listdir(CACHE_DIR)
    except OSError:
        return 0
    # helper 崩溃残留的 *.part 临时文件（face_extract.py 写 out+".part"，原子改名前
    # 崩溃即残留）。不占 LRU 名额，单独按超时收尾：超过 5 分钟的删掉，新鲜的留着
    # （可能是正在写入的）。
    now_ts = time.time()
    part_removed = 0
    for name in names:
        if not name.endswith(".part"):
            continue
        part_path = os.path.join(CACHE_DIR, name)
        try:
            st = os.stat(part_path)
        except OSError:
            continue
        if not os.path.isfile(part_path) or now_ts - st.st_mtime <= 300:
            continue
        try:
            os.remove(part_path)
        except OSError as exc:
            log(f"缓存清理：残留临时文件 {name} 删除不了（{exc.strerror or exc}），先留着")
            continue
        part_removed += 1
        log(f"缓存清理：删除残留临时文件 {name}（写入未收尾超过 5 分钟）")
    entries = []
    for name in names:
        if not name.lower().endswith(CACHE_EXTS):
            continue
        path = os.path.join(CACHE_DIR, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if not os.path.isfile(path):
            continue
        entries.append((os.path.abspath(path), st))
    entries.sort(key=lambda item: item[1].st_mtime_ns, reverse=True)
    keepers = [p for p, _ in entries if p in protected]
    others = [p for p, _ in entries if p not in protected]
    slots = max(0, keep - len(keepers))
    keepers.extend(others[:slots])
    removed = 0
    for path in others[slots:]:
        name = os.path.basename(path)
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        try:
            os.remove(path)
        except OSError as exc:
            log(f"缓存清理失败：{name}（{_human_size(size)}）删除不了（{exc.strerror or exc}），先留着")
            continue
        removed += 1
        log(f"缓存清理：删除 {name}（{_human_size(size)}），原因：缓存上限 {keep} 个 face 文件，它不在最近使用之列")
    # 修订 6：文件数 LRU 之后按缓存总量 MiB 上限再收一轮（区域满配保护，常驻生效）。
    # 保护集绝对保留；只从「非保护的 LRU 保留者」（others[:slots] 尾部 = 最旧）开始删，
    # 直到总字节回落到上限内。删除失败只记日志，不抛异常。
    total_bytes = 0
    survivor_sizes = {}
    for path in keepers:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        survivor_sizes[path] = size
        total_bytes += size
    mib_removed = 0
    if total_bytes > max_bytes:
        for path in reversed(others[:slots]):
            if total_bytes <= max_bytes:
                break
            name = os.path.basename(path)
            size = survivor_sizes.get(path, 0)
            try:
                os.remove(path)
            except OSError as exc:
                log(f"缓存清理失败：{name}（{_human_size(size)}）删除不了（{exc.strerror or exc}），先留着")
                continue
            mib_removed += 1
            removed += 1
            total_bytes -= size
            log(f"缓存清理：删除 {name}（{_human_size(size)}），原因：缓存总量超过 "
                f"{max_bytes // (1024 * 1024)} MiB 上限，从最旧开始删除")
    if removed or part_removed:
        extra = f"，另有残留临时文件 {part_removed} 个" if part_removed else ""
        log(f"缓存清理：原有 {len(entries)} 个，保留 {len(keepers) - mib_removed} 个，删除 {removed} 个{extra}")
    return removed + part_removed


def _woff2_or_ttf(ttf, woff2, timed=False):
    """woff2 尾块唯一入口：合法 ttf 已在手，能压则压（成功即删 ttf），
    失败或超尺寸回退注入 ttf。返回 (路径, MIME)。"""
    if os.path.getsize(ttf) > WOFF2_MAX_BYTES:
        return ttf, "font/ttf"
    _t0 = time.monotonic()
    try:
        proc = _run([_system_python(), _helper(), "woff2", ttf, woff2], timeout=180)
    except Exception as exc:
        log(f"woff2 压缩异常（{os.path.basename(ttf)}）: {exc!r}，回退注入 ttf")
        return ttf, "font/ttf"
    if timed:
        log(f"[耗时] woff2 压缩 {os.path.basename(ttf)}: {_elapsed_ms(_t0)} ms rc={proc.returncode}")
    if proc.returncode == 0 and os.path.exists(woff2) and os.path.getsize(woff2) > 0:
        try:
            os.remove(ttf)
        except OSError:
            pass
        return woff2, "font/woff2"
    return ttf, "font/ttf"


def _ensure_font_file(face):
    """返回 (本地文件路径, MIME)。单文件直接引用系统文件，集合抽出单个 face 再缓存。"""
    path = face["file"]
    ext = os.path.splitext(path)[1].lower()
    if ext in DIRECT_EXT:
        return path, MIME_BY_EXT.get(ext, "font/ttf")

    os.makedirs(CACHE_DIR, exist_ok=True)
    key = _cache_key(face)
    ttf = os.path.join(CACHE_DIR, f"{key}.ttf")
    woff2 = os.path.join(CACHE_DIR, f"{key}.woff2")

    if os.path.exists(woff2) and os.path.getsize(woff2) > 0:
        _touch(woff2)  # 命中缓存 = 一次使用，刷新 LRU 时间
        return woff2, "font/woff2"
    if os.path.exists(ttf) and os.path.getsize(ttf) > 0:
        _touch(ttf)
    if not (os.path.exists(ttf) and os.path.getsize(ttf) > 0):
        _t0 = time.monotonic()
        proc = _run(
            [_system_python(), _helper(), "extract", path, str(face["index"]), ttf],
            timeout=180,
        )
        log(f"[耗时] 抽取 {os.path.basename(path)}#{face['index']}: {_elapsed_ms(_t0)} ms rc={proc.returncode}")
        if proc.returncode != 0 or not os.path.exists(ttf):
            raise RuntimeError(f"抽取 {os.path.basename(path)}#{face['index']} 失败: {proc.stderr.strip()[:200]}")

    return _woff2_or_ttf(ttf, woff2, timed=True)


def _ensure_latin_file(face):
    """西文槽的剔字版 face（方案 D）。返回 (路径, MIME, 剔字发生, 剔字失败)。

    - 读 face cmap 与剔除掩码求交：交集为空 → 原样使用（绝大多数西文字体，
      helper 退出码 0 且不产出文件，无剔字开销）；
    - 交集非空 → fontTools subset 剔字，产物按掩码版本命名缓存
      （{key}.latin{掩码版本}.ttf/.woff2，掩码内容变更时版本号 +1 自动重剔）；
    - 失败（退出码≠0 或产物缺失/为空）→ 回退原始 face，strip_fallback=True，
      调用方据此给面板警告，绝不静默。剔除掩码常量在模块级，区间串传给 helper。
    """
    variant = _strip_variant()
    key = _cache_key(face)
    ttf = os.path.join(CACHE_DIR, f"{key}{variant}.ttf")
    woff2 = os.path.join(CACHE_DIR, f"{key}{variant}.woff2")
    ranges = LATIN_STRIP_RANGES_BASE
    strip_arg = ",".join(f"{lo:X}-{hi:X}" if hi > lo else f"{lo:X}" for lo, hi in ranges)

    if os.path.exists(woff2) and os.path.getsize(woff2) > 0:
        _touch(woff2)  # 命中缓存 = 一次使用，刷新 LRU 时间
        return woff2, "font/woff2", True, False
    if os.path.exists(ttf) and os.path.getsize(ttf) > 0:
        _touch(ttf)
    if not (os.path.exists(ttf) and os.path.getsize(ttf) > 0):
        try:
            _t0 = time.monotonic()
            proc = _run(
                [_system_python(), _helper(), "subset", face["file"], str(face["index"]), ttf, strip_arg],
                timeout=180,
            )
            rc, err = proc.returncode, proc.stderr.strip()[:200]
            log(f"[耗时] 剔字子集 {os.path.basename(face['file'])}#{face['index']}"
                f"（基础掩码）: {_elapsed_ms(_t0)} ms rc={rc}")
        except Exception as exc:  # 起进程失败按剔字失败处理
            rc, err = 1, str(exc)
        produced = os.path.exists(ttf)
        if rc != 0 or (produced and os.path.getsize(ttf) <= 0):
            log(f"西文槽剔字失败（{os.path.basename(face['file'])}#{face['index']}）: {err}，回退原始 face")
            path, mime = _ensure_font_file(face)
            return path, mime, False, True
        if not produced:
            # helper 的约定：退出码 0 且无产物 = cmap 与掩码无交集，原样使用
            path, mime = _ensure_font_file(face)
            return path, mime, False, False

    path, mime = _woff2_or_ttf(ttf, woff2)
    return path, mime, True, False


def _preview_cache_dir():
    """预览子集专用目录：避开主 face 的 9 文件 LRU（只扫 CACHE_DIR 顶层）。"""
    return os.path.join(CACHE_DIR, PREVIEW_CACHE_SUBDIR)


def _prune_preview_cache(limit_bytes=None):
    """preview 子集缓存回收：按 mtime LRU 保留最近使用，只按字节总量上限
    （默认取 state 的 preview_cache_mb，1-30MB 可调），不再限制文件数；
    *.part 为 helper 崩溃残留,超 5 分钟收尾删除。
    只扫 CACHE_DIR/preview/ 子目录,不碰主 face 的 9 文件 LRU。返回删除数量。"""
    if limit_bytes is None:
        limit_bytes = _preview_cache_mb_of(read_state()) * 1024 * 1024
    d = _preview_cache_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    now_ts = time.time()
    removed = 0
    for name in names:
        if not name.endswith(".part"):
            continue
        path = os.path.join(d, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if not os.path.isfile(path) or now_ts - st.st_mtime <= 300:
            continue
        try:
            os.remove(path)
        except OSError as exc:
            log(f"缓存清理：残留临时文件 {name} 删除不了（{exc.strerror or exc}），先留着")
            continue
        removed += 1
        log(f"缓存清理：删除残留临时文件 {name}（写入未收尾超过 5 分钟）")
    entries = []
    for name in names:
        if not name.lower().endswith((".ttf", ".woff2")):
            continue
        path = os.path.join(d, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if not os.path.isfile(path):
            continue
        entries.append((path, st))
    entries.sort(key=lambda item: item[1].st_mtime_ns, reverse=True)
    kept_count = 0
    kept_bytes = 0
    for path, st in entries:
        if kept_bytes + st.st_size <= limit_bytes:
            kept_count += 1
            kept_bytes += st.st_size
            continue
        try:
            os.remove(path)
        except OSError as exc:
            log(f"缓存清理：preview 子集 {os.path.basename(path)} 删除不了（{exc.strerror or exc}），先留着")
            continue
        removed += 1
    if removed:
        log(f"缓存清理：preview 子集原有 {len(entries)} 个，保留 {kept_count} 个"
            f"（{_human_size(kept_bytes)} / 上限 {_human_size(limit_bytes)}），删除 {removed} 个")
    return removed


def _charset_has_sample_glyphs(charset_spec, family):
    """纯区间判定：样张字符 ∪ 族名 是否命中 charset 里至少一个非空格码位。

    数据源 = fontconfig charset（fc-list 第 9 列，_faces 已存进 face），与
    fontTools 读 cmap 是同一覆盖事实的两种描述；纯集合运算微秒级，免去 50ms–2s
    的进程内字体解析（GIL 持有会挤占事件循环与字体 HTTP 服务，真机卡顿主犯）。
    返回 True=有样张字形 / False=无 / None=不可判定（charset 缺失或解析不出区间，
    此时预检降级 fontTools 路径）。区间排序合并后逐样张码位二分，微秒级。
    """
    if not charset_spec:
        return None
    try:
        ranges = _parse_charset(charset_spec)
    except Exception:
        return None
    if not ranges:
        return None
    merged = []
    for lo, hi in sorted(ranges):
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    starts = [lo for lo, _ in merged]
    for ch in set(PREVIEW_SAMPLE_CHARS + family):
        cp = ord(ch)
        if cp == 0x20:
            continue
        i = bisect.bisect_right(starts, cp) - 1
        if i >= 0 and cp <= merged[i][1]:
            return True
    return False


# 无样张字形字体的负缓存：键 (file, index) → 该 face 是否与样张字符集无交集。
# 生命周期 = 插件进程，与预览子集缓存键 sha1(file#index#pv2) 的陈旧性语义一致：
# 都不随字体文件中途变更而失效（进程内文件被替换的概率可忽略）。fail-open
# （读取异常视为有字形）与 charset 纯区间路径的判定结果同样入缓存——同一 face
# 反复判定没有意义。
_PREVIEW_NO_GLYPH_FACES = {}


class _NoSampleGlyphs(Exception):
    """字体的 cmap 与「样张字符 + 族名」无交集：注定抽不出可用的样张子集。"""


def _face_has_sample_glyphs(face, family):
    """三级链判定 face 是否覆盖「样张字符 + 族名」中至少一个非空格码位。

    ① 优先用 face["charset"]（fontconfig charset 区间串，_faces 已存进 face）做
    纯区间判定——与 ② 读 cmap 是同一覆盖事实的两种描述，纯集合运算微秒级，免去
    50ms–2s 的 fontTools 进程内解析（持 GIL 挤占同进程事件循环与字体 HTTP 服务，
    真机 QAM/Home/MainMenu 打开卡顿主犯）；charset 缺失（旧 face dict / 裸 dict）
    或解析不出区间时返回 None（不可判定），降级到 ②。② 读原始字体文件的 cmap
    （fontTools lazy=True、仅 .ttc/.otc 传 fontNumber、close-in-finally），直接读
    原始文件而不是子集 ttf：无字形时连子集都不必抽，也能拦下 1.4.23 遗留的空字形
    woff2 缓存（检查先于缓存命中）。⚠️ 判据必须用「cmap/charset 与字符集的交集」，
    「cmap 去掉空格后为空」只对子集产物成立——原始字体（如 Noto Music）cmap 里
    另有一堆专用符号，与样张字符集照样无交集。③ ② 的读取异常一律视为有字形
    （fail-open，走原有链路），不阻塞正常字体。负缓存键 (file, index) 与语义不变：
    True=无字形 / False=有字形，fail-open 按 False（有字形）缓存；① 的判定结果
    同样入缓存。"""
    key = (face["file"], face["index"])
    cached = _PREVIEW_NO_GLYPH_FACES.get(key)
    if cached is not None:
        return not cached
    has = _charset_has_sample_glyphs(face.get("charset"), family)
    if has is None:
        charset = set(PREVIEW_SAMPLE_CHARS) | set(family)
        has = True
        try:
            from fontTools.ttLib import TTFont
            kwargs = {}
            # 仅集合字体（.ttc/.otc）需要 face 序号，单文件字体传了反而多余
            if os.path.splitext(face["file"])[1].lower() in COLLECTION_EXT:
                kwargs["fontNumber"] = face["index"]
            font = TTFont(face["file"], lazy=True, **kwargs)
            try:
                cmap = font.getBestCmap() or {}
                has = any(cp != 0x20 and chr(cp) in charset for cp in cmap)
            finally:
                font.close()
        except Exception:
            has = True
    _PREVIEW_NO_GLYPH_FACES[key] = not has
    return has


def _prepare_preview_face(family):
    """返回 (本地路径, MIME)：只含样张字符的极小子集，命中缓存直接复用。

    前端通过 get_preview_font RPC 按需调用，只有真正滚进视口的预览行才会触发；
    不像主注入那样抽整 face、也不会和缓存清理抢名额。子集失败时退回整 face
    （慢但能显示），字体不存在返回 None。
    """
    entry = _family_map().get(family)
    if entry is None:
        return None
    faces = _pick_faces(entry, prefer_zh=True)
    face = next((f for f in faces if f is not None), None)
    if face is None:
        return None

    # 无样张字形检查放在 woff2 缓存命中之前：1.4.23 遗留的空字形 woff2
    # （CEF 判定不可解析、FontFace.load() 报网络错误的那批）也永远不会再被返回。
    if not _face_has_sample_glyphs(face, family):
        log(f"预期失败：字体 {family!r} 不含样张字符（cmap 无样张码位），跳过子集与注册")
        raise _NoSampleGlyphs(family)

    key = hashlib.sha1(
        (face["file"] + "#" + str(face["index"]) + "#pv2").encode("utf-8")
    ).hexdigest()[:20]
    d = _preview_cache_dir()
    os.makedirs(d, exist_ok=True)
    ttf = os.path.join(d, key + ".ttf")
    woff2 = os.path.join(d, key + ".woff2")

    if os.path.exists(woff2) and os.path.getsize(woff2) > 0:
        return woff2, "font/woff2"
    if not (os.path.exists(ttf) and os.path.getsize(ttf) > 0):
        proc = _run(
            [_system_python(), _helper(), "preview", face["file"], str(face["index"]), ttf,
             # 保留字符 = 样张文本 + 族名：名字元素永远用自身字体渲染（字体名自成样张），
             # 子集必须覆盖族名字符；族名通常十几个字符，产物仍是几 KB。
             PREVIEW_SAMPLE_CHARS + family],
            timeout=180,
        )
        if proc.returncode != 0 or not os.path.exists(ttf) or os.path.getsize(ttf) <= 0:
            err = (proc.stderr or "").strip()[:200]
            log(f"预览子集失败（{os.path.basename(face['file'])}#{face['index']}）: {err}，回退整 face")
            return _ensure_font_file(face)

    result = _woff2_or_ttf(ttf, woff2)
    _prune_preview_cache()
    return result


def cache_files_for_state(state, families):
    """按 state 反推当前注入会用到的缓存文件名(零抽取)。
    "state → 预期缓存名"推导的唯一入口:启动保护集与准备路径的实际产物键名
    共用 _pick_faces/_cache_key 原语,规则变更只改这里(一致性由测试守护)。

    family / family_cjk（= 全局 body 兼容槽底座，方案 B）→ _pick_faces 选面 →
    _cache_key → {key}.ttf/.woff2；分槽开启时西文槽的剔字产物
    {key}.latin{掩码版本}.ttf/.woff2 一并保护（旧掩码版本的剔字产物不在保护集内，
    视为陈旧缓存照常清理）。字体已卸载则选不到 face，自然跳过；单文件字体不进
    缓存，反推不到文件名也无妨。只做键名拼装，不抽取、不落盘。
    修订 6：追加区域显式槽保护集——由 resolved profile 反推区域 faces 键名
    （_region_cache_names，从 state + families 反推，零抽取），保证缓存清理不会
    误删当前区域字体。pre.4 常驻化：区域路径恒开，该保护集无条件追加
    （state 键 region_mode 已退役，不读）。"""
    names = []

    def full_names(face):
        key = _cache_key(face)
        return (os.path.join(CACHE_DIR, f"{key}.ttf"), os.path.join(CACHE_DIR, f"{key}.woff2"))

    split_on = bool(state.get("cjk_split"))
    family = state.get("family")
    if family and family in families:
        reg, med, bold = _pick_faces(families[family], prefer_zh=not split_on)
        for face in (reg, med if split_on else None, bold):
            if face is None:
                continue
            names.extend(full_names(face))
            if split_on:
                variant = _strip_variant()
                key = _cache_key(face)
                names.append(os.path.join(CACHE_DIR, f"{key}{variant}.ttf"))
                names.append(os.path.join(CACHE_DIR, f"{key}{variant}.woff2"))
    if split_on:
        cjk_family = state.get("family_cjk")
        if cjk_family and cjk_family in families:
            reg, med, bold = _pick_faces(families[cjk_family], prefer_zh=True)
            for face in (reg, med, bold):
                if face is not None:
                    names.extend(full_names(face))
    # 修订 6：区域显式槽 faces 保护名（兼容槽名照旧一并保护；pre.4 常驻化恒追加）
    names.extend(_region_cache_names(state, families))
    return names


def _protected_cache_files(state, families):
    """启动清理的保护集(委托 cache_files_for_state)。"""
    return cache_files_for_state(state, families)


# --------------------------------------------------------------------------- #
# 本地字体 HTTP 服务
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# 桌面配置器（1.6.0-pre.3）：分区注入编辑器 + URL 稳定化。字符串常量嵌 main.py，
# 零依赖、仅中文（桌面工具，不进四字典）。本节常量：
# --------------------------------------------------------------------------- #
# 固定默认端口（范围 C URL 稳定化）：本机 `ss -tlnp | grep 21890` 于 2026-11-21
# 确认无监听（未占用）。FontServer 启动先试此端口，被占回落随机（pre.2 行为）；
# 回落时 payload 的 config_url / server.port 如实显示实际端口。
DESKTOP_CONFIG_DEFAULT_PORT = 21890
# 写路由 body 大小上限（范围 A / 施工单 §6 P3-a 顺手修）：64KB，超限 413。
CONFIG_API_BODY_LIMIT = 64 * 1024
# 桌面配置 token 的 state 持久化键（范围 C）：重启复用 → 配置页 URL 跨重启稳定
# 可收藏。与字体 URL 单 token 同源机制（FontServer 实例属性优先，无则取 state，
# 启动时未存则生成并落盘；读失败重掷，绝不因 token 崩启动）。
DESKTOP_CONFIG_TOKEN_KEY = "desktop_config_token"
# 403 页面（范围 C / §4 P3）：收藏 URL 因 token 轮换失效时的极简引导页。
_DESKTOP_CONFIG_403_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DeckyFontPicker 配置页：URL 已失效</title>
</head>
<body style="font-family: sans-serif; max-width: 560px; margin: 48px auto; color: #222; line-height: 1.6;">
<h1>URL 已失效</h1>
<p>配置页地址已随令牌轮换失效（令牌用于本机鉴权，轮换属正常安全行为）。</p>
<p>请打开 Steam 的 DeckyFontPicker 插件面板，从「桌面配置页」一行重新复制最新地址。</p>
</body>
</html>
"""

# --------------------------------------------------------------------------- #
# 编辑器页（范围 B）：中文单语、零依赖单文件。结构：
#   ① 可达性横幅（探针遗产，URL 一打开即证明 localhost 可达）
#   ② 环境信息：UA（本地取）+ region mode / registry_version（来自 state API）
#   ③ JS fetch /config/api/state 的第二重可达性证明（页面加载与 API 两条独立验证）
#   ④ 作用域选择（全局 + 4 页；pre.4 常驻化：主开关 fieldset 已删，区域注入恒开）
#   ⑤ 5 区域 × latin/cjk 槽位网格：声明值/生效值（数据来自 /config/api/state，
#      含 page_regions 每页矩阵），更换字体弹原生 <dialog> 族选择器；
#      五区域（含全局 body）同构可编辑（pre.5 body 解锁；面板应用写兼容槽 =
#      全局 body 底座，会压制包括 body 显式槽在内的全部声明，浏览器「清除面板
#      字体」可解除压制让声明复活）
#   ⑥ 即时生效：每次 POST 成功 → 用响应 payload 重渲染（写路由响应统一带最新
#      状态矩阵，无需手动刷新）；失败红字提示响应原文
# XSS 红线：全部 textContent 渲染（族名来自 fc-list 可能含特殊字符），
# 禁 innerHTML/insertAdjacentHTML；POST 一律 JSON.stringify + application/json。
# 本 <style> 是浏览器侧样式，不是注入 CSS，与 _build_css 字节门禁无关。
# token 从页面 URL 查询参数带入；写请求禁止跨源（响应无 CORS 头 + token 必带）。
# --------------------------------------------------------------------------- #
_DESKTOP_CONFIG_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DeckyFontPicker 桌面配置器 · 分区注入编辑器</title>
<style>
  body { font-family: sans-serif; margin: 24px auto; max-width: 960px; color: #222; color-scheme: light; }
  h1 { font-size: 19px; margin: 14px 0 4px; }
  h2 { font-size: 15px; margin-top: 24px; }
  h3 { font-size: 14px; margin: 0 0 6px; }
  #banner { background: #e6f4ea; color: #1e8e3e; border: 1px solid #b7dfc2;
            padding: 10px 14px; border-radius: 6px; font-size: 14px; font-weight: 600; }
  .muted { color: #777; font-size: 12px; }
  .err { color: #c0392b; font-size: 13px; min-height: 1.2em; font-weight: 600; }
  .ok { color: #1e8e3e; font-size: 13px; min-height: 1.2em; }
  .vh { position: absolute; clip-path: inset(50%); overflow: hidden; width: 1px; height: 1px;
        margin: -1px; padding: 0; border: 0; white-space: nowrap; }
  fieldset { border: 1px solid #ccc; border-radius: 6px; margin: 10px 0; padding: 8px 12px; }
  legend { font-size: 13px; font-weight: 600; padding: 0 6px; }
  label { font-size: 13px; }
  select, input[type="search"] { font: inherit; font-size: 14px; padding: 6px 8px; min-height: 32px; }
  input[type="checkbox"] { width: 18px; height: 18px; accent-color: #1e8e3e; vertical-align: middle; }
  button { font: inherit; font-size: 13px; padding: 6px 12px; min-height: 32px; border-radius: 6px;
           border: 1px solid #1976d2; background: #1976d2; color: #fff; cursor: pointer; }
  button.ghost { background: #fff; color: #1976d2; }
  button:disabled { opacity: 0.6; cursor: default; }
  button.danger { background: #c0392b; border-color: #c0392b; }
  .region { border: 1px solid #bbb; border-radius: 8px; padding: 10px 14px; margin: 10px 0; }
  .region h3 { display: flex; gap: 8px; align-items: center; }
  .region h3 .code { color: #777; font-size: 12px; font-weight: 400; }
  .region h3 button { margin-left: auto; }
  .slot { border-top: 1px dashed #ccc; padding: 8px 0 4px; }
  .slotTitle { display: flex; gap: 8px; align-items: center; font-size: 13px; font-weight: 600; }
  .slotVals { font-size: 13px; margin: 4px 0; }
  .slotVals .k { color: #777; }
  .slotVals .gap { margin-left: 14px; }
  .slotVals .val { font-weight: 600; }
  .slotVals .none { color: #999; }
  .slotActions { display: flex; gap: 8px; margin-top: 4px; }
  .badge { display: inline-block; font-size: 11px; line-height: 1; padding: 3px 5px;
           border-radius: 3px; background: #eef; border: 1px solid #99c; color: #336; }
  .badge.pageOv { background: #fff4e0; border-color: #e0b060; color: #7a5200; margin-left: 4px; }
  .badge.covered { background: #fdecea; border-color: #e0a0a0; color: #8a2b20; }
  .famList { max-height: 320px; overflow: auto; border: 1px solid #ccc; border-radius: 6px; margin: 8px 0; }
  button.fam { display: flex; gap: 6px; align-items: center; width: 100%; border: 0;
               border-bottom: 1px solid #eee; background: #fff; color: #222; border-radius: 0; text-align: left; }
  button.fam:last-child { border-bottom: 0; }
  button.fam:hover { background: #f2f6ff; }
  .famName { flex: 1 1 auto; overflow-wrap: anywhere; }
  .pickerActions { display: flex; gap: 8px; justify-content: flex-end; }
  dialog { border: 1px solid #999; border-radius: 10px; padding: 16px 18px; max-width: 480px; width: 90%; }
  dialog::backdrop { background: rgba(0, 0, 0, 0.35); }
</style>
</head>
<body>
<div id="banner">桌面配置器探针：localhost 可达</div>
<h1>DeckyFontPicker 桌面配置器（分区注入编辑器）</h1>
<p class="muted">改动即时生效：每次提交成功后页面按响应自动刷新，无需手动重载；字体短暂回退会在重注入后自愈。仅建议在桌面模式浏览器打开，改完回大屏查看。</p>
<p class="muted">五个区域（含正文 body）一律可编辑。在插件面板应用字体会让该字体成为全局正文，此时这里写好的区域设置暂不生效（设置本身保留）；点「使编辑器设置生效」即可让它们恢复生效。「清空字体注入」会清空面板字体与全部区域设置，且不注入任何字体——改由你系统的字体配置决定。</p>

<h2>环境</h2>
<p class="muted" id="env">UA 读取中…</p>

<h2>第二重可达性证明（/config/api/state）</h2>
<p id="apiState" class="muted">请求中…</p>

<form id="controls">
  <fieldset>
    <legend>编辑作用域</legend>
    <label for="scope">作用域</label>
    <select id="scope">
      <option value="global">全局（所有页面缺省）</option>
      <option value="main">主界面（main）</option>
      <option value="menu">菜单（menu）</option>
      <option value="qam">快速访问菜单（qam）</option>
      <option value="toast">弹窗通知（toast）</option>
    </select>
    <button type="button" id="resetPage" hidden>重置本页全部覆盖</button>
    <button type="button" id="clearBase" class="ghost" title="让编辑器里写好的区域设置立即生效">使编辑器设置生效</button>
    <button type="button" id="resetAll" class="ghost" title="不注入任何字体，由系统字体设置决定">清空字体注入</button>
    <p class="muted" id="gridCaption"></p>
  </fieldset>
</form>
<p id="status" role="status" aria-live="polite" class="ok"></p>
<p id="errbox" role="alert" class="err"></p>

<h2>区域槽位（5 区域 × latin/cjk）</h2>
<div id="grid"></div>
<p class="muted" id="regionMeta"></p>

<dialog id="picker" aria-labelledby="pickerTitle">
  <h2 id="pickerTitle">选择字体族</h2>
  <p class="muted" id="pickerSlotName"></p>
  <search>
    <form id="pickerSearchForm">
      <label for="pickerSearch">搜索字体族</label>
      <input type="search" id="pickerSearch" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="如：Noto Sans CJK">
    </form>
  </search>
  <div id="pickerList" class="famList"></div>
  <p class="muted" id="pickerCount"></p>
  <div class="pickerActions">
    <button type="button" id="pickerClear">清除此槽（回继承）</button>
    <button type="button" id="pickerClose">关闭</button>
  </div>
</dialog>

<script>
(function () {
  "use strict";
  var qs = new URLSearchParams(location.search);
  var token = qs.get("token") || "";
  var REGION_LABELS = { heading: "标题", body: "正文", secondary: "次要文本", control: "控件", emphasis: "强调" };
  var PAGE_LABELS = { main: "主界面", menu: "菜单", qam: "快速访问菜单", toast: "弹窗通知" };
  var SCRIPT_LABELS = { latin: "西文 latin", cjk: "中日韩 cjk" };
  var latest = null;     // 最新状态矩阵：初始 GET 或任一 POST 的响应 payload
  var scope = "global";  // 当前编辑作用域：global | main | menu | qam | toast
  var pickerCtx = null;  // 族选择器目标槽 {region, script}
  var busy = false;      // 防双击连发

  function el(id) { return document.getElementById(id); }
  function node(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;  // XSS 红线：一律 textContent
    return n;
  }
  function api(name) { return "/config/api/" + name + "?token=" + encodeURIComponent(token); }
  function setMsg(id, text, cls) { var n = el(id); if (n) { n.textContent = text; n.className = cls || "muted"; } }
  function setStatus(text) { setMsg("status", text || "", text ? "ok" : "ok"); if (!text) el("status").textContent = ""; }
  function setErr(text) { el("errbox").textContent = text || ""; if (text) setStatus(""); }
  function regionLabel(rid) { return REGION_LABELS[rid] || rid; }
  function scopeLabel(sc) { return sc === "global" ? "全局" : ((PAGE_LABELS[sc] || sc) + "（" + sc + "）"); }

  // ---- 渲染 -------------------------------------------------------------- //

  function rowsFor(sc) {
    if (!latest) return [];
    if (sc === "global") return latest.regions || [];
    var pr = latest.page_regions || {};
    return pr[sc] || [];
  }

  function renderAll(data) {
    latest = data;
    var regionBlock = data.region || {};
    // pre.4 常驻化：区域注入恒开（region.mode 字段保留 schema 兼容，恒 true），
    // 页面不再渲染主开关；meta 行只报版本与端口
    el("regionMeta").textContent = "区域注入=常驻开" +
      "，registry_version=" + regionBlock.registry_version +
      "，schema_version=" + regionBlock.schema_version +
      "，FontServer 端口=" + (data.server && data.server.port);
    renderGrid();
  }

  function renderGrid() {
    var grid = el("grid");
    grid.textContent = "";
    var rows = rowsFor(scope);
    for (var i = 0; i < rows.length; i++) grid.appendChild(regionCard(rows[i]));
    el("resetPage").hidden = (scope === "global");
    el("gridCaption").textContent = "当前作用域：" + scopeLabel(scope) +
      (scope === "global" ? "（四个页面缺省继承此配置）"
                          : "（只覆盖该页，未设置的槽继承全局）");
  }

  // pre.5 body 解锁：全局 body 卡与其余四区域同构（可换字体/可清除/可重置）。
  // 原「只读」特判函数及全部调用点已彻底删除。面板应用会压制
  // 全部声明（含 body 显式槽），「使编辑器设置生效」可解除压制让声明复活。
  // 增补范围 F3：「被面板覆盖」badge 的压制判定（前端自推，零后端改动）。底座 =
  // 面板兼容槽，方案 B 后每次现读合成进全局 body 卡声明值（split 关：两脚本底座 =
  // family；split 开：latin = family、cjk = family_cjk——后端 _compat_body_slot
  // 已把 split 口径折算进 body 槽），故直接从 latest.regions 的 body 行声明值取
  // 底座。底座该脚本非空 → 该脚本全部显式声明被压制（与后端 F1 压制视图一字对齐：
  // 全局 4 区域 + 4 页覆盖、含页面级 body 覆盖，均剥该脚本槽）。
  // pre.5：底座判定改读后端下发的 base 块（_compat_body_slot 现读）。body 解锁后
  // body 行 declared 可能是用户显式值（≠底座）——旧「从 body 行倒推」在底座空 +
  // 有显式值时误报「被面板覆盖」（用户实测）。
  function baseFor(script) {
    var b = latest ? latest.base : null;
    if (!b) return null;
    var v = b[script];
    return (typeof v === "string" && v) ? v : null;
  }
  function slotCovered(script) { return baseFor(script) != null; }

  function regionCard(row) {
    var rid = row.region;
    var card = node("section", "region");
    var h = node("h3", null, regionLabel(rid));
    h.appendChild(node("span", "code", "（" + rid + "）"));
    // pre.5：全局 body 卡与其余区域同构，重置按钮齐备
    var resetBtn = node("button", "ghost", "重置此区域");
    resetBtn.type = "button";
    resetBtn.appendChild(node("span", "vh", " " + regionLabel(rid)));
    resetBtn.addEventListener("click", function () {
      var payload = { region: rid };
      if (scope !== "global") payload.page = scope;
      post("reset_region", payload, resetBtn, "已重置区域 " + regionLabel(rid) + "（" + scopeLabel(scope) + "）");
    });
    h.appendChild(resetBtn);
    card.appendChild(h);
    card.appendChild(slotBox(row, rid, "latin"));
    card.appendChild(slotBox(row, rid, "cjk"));
    return card;
  }

  function slotBox(row, rid, script) {
    var declared = row.declared ? row.declared[script] : null;
    var effective = row.effective ? row.effective[script] : null;
    var box = node("div", "slot");
    var title = node("div", "slotTitle");
    title.appendChild(node("span", "slotName", SCRIPT_LABELS[script]));
    if (scope !== "global" && declared != null) {
      title.appendChild(node("span", "badge pageOv", "本页覆盖"));
    }
    // 增补范围 F3：声明非空且底座该脚本非空 → 该槽挂「被面板覆盖」badge
    // （声明保留在 state，仅生效值被底座压制——生效行显示的就是底座）。
    // pre.5：全局 body 卡同样参与判定（body 解锁后它也有真实声明值）。
    if (declared != null && slotCovered(script)) {
      title.appendChild(node("span", "badge covered", "被面板覆盖"));
    }
    box.appendChild(title);
    var line = node("div", "slotVals");
    line.appendChild(node("span", "k", "声明："));
    line.appendChild(node("span", declared == null ? "none" : "val",
      declared == null ? "未设置（继承）" : declared));
    line.appendChild(node("span", "k gap", "生效："));
    line.appendChild(node("span", "val", effective == null ? "Steam 原生" : effective));
    box.appendChild(line);

    var actions = node("div", "slotActions");
    var pick = node("button", null, "更换字体");
    pick.type = "button";
    pick.appendChild(node("span", "vh", " " + regionLabel(rid) + "·" + script));
    pick.addEventListener("click", function () { openPicker(rid, script); });
    actions.appendChild(pick);
    var clear = node("button", "ghost", "清除");
    clear.type = "button";
    clear.appendChild(node("span", "vh", " " + regionLabel(rid) + "·" + script));
    clear.hidden = (declared == null);  // 无声明值就没有可清的覆盖
    clear.addEventListener("click", function () {
      var payload = { region: rid, script: script, family: null };
      if (scope !== "global") payload.page = scope;
      post("set_region_font", payload, clear,
        "已清除 " + regionLabel(rid) + "·" + SCRIPT_LABELS[script] + "（" + scopeLabel(scope) + "）");
    });
    actions.appendChild(clear);
    box.appendChild(actions);
    return box;
  }

  // ---- 族选择器（原生 <dialog>：焦点圈定 / Esc 关闭 / 顶层渲染内置） ---- //

  function openPicker(rid, script) {
    pickerCtx = { region: rid, script: script };
    el("pickerSlotName").textContent = "目标槽位：" + regionLabel(rid) + "·" + SCRIPT_LABELS[script] +
      "（" + scopeLabel(scope) + "）";
    el("pickerSearch").value = "";
    renderPickerList("");
    var dlg = el("picker");
    if (!dlg.open) dlg.showModal();
    el("pickerSearch").focus();
  }

  function renderPickerList(filter) {
    var list = el("pickerList");
    list.textContent = "";
    var fams = (latest && latest.families) || [];
    var f = (filter || "").toLowerCase();
    var shown = 0;
    for (var i = 0; i < fams.length; i++) {
      var fam = fams[i];
      if (f && String(fam.family).toLowerCase().indexOf(f) < 0) continue;
      shown++;
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "fam";
      btn.appendChild(node("span", "famName", fam.family));
      if (fam.zh) btn.appendChild(node("span", "badge", "中"));
      if (fam.ja) btn.appendChild(node("span", "badge", "日"));
      if (fam.ko) btn.appendChild(node("span", "badge", "韩"));
      btn.addEventListener("click", function (ev) { pickFamily(ev.currentTarget); });
      list.appendChild(btn);
    }
    el("pickerCount").textContent = "共 " + shown + " / " + fams.length + " 个字体族（徽章：中 / 日 / 韩 = 该族有对应语言字形）";
    if (!shown) list.appendChild(node("p", "muted", "没有匹配「" + filter + "」的字体族"));
  }

  function pickFamily(btn) {
    if (!pickerCtx || !btn) return;
    var family = btn.getElementsByClassName("famName")[0].textContent;
    var payload = { region: pickerCtx.region, script: pickerCtx.script, family: family };
    if (scope !== "global") payload.page = scope;
    post("set_region_font", payload, null,
      "已设置 " + regionLabel(pickerCtx.region) + "·" + SCRIPT_LABELS[pickerCtx.script] +
      " = " + family + "（" + scopeLabel(scope) + "）");
    closePicker();
  }

  function closePicker() {
    var dlg = el("picker");
    if (dlg.open) dlg.close();
    pickerCtx = null;
  }

  // ---- 写请求：JSON.stringify + application/json；成功即用响应重渲染 ---- //

  function post(name, payload, opt_btn, okMsg) {
    if (busy) return;
    busy = true;
    if (opt_btn) opt_btn.disabled = true;
    fetch(api(name), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    }).then(function (res) {
      return res.text().then(function (txt) { return { status: res.status, txt: txt }; });
    }).then(function (r) {
      var data = null;
      try { data = JSON.parse(r.txt); } catch (e) { /* 非 JSON 响应（如网关层错误页） */ }
      if (data && data.error) {
        // 失败红字提示响应原文。以 error 键在场判失败：pre.2 既有 RPC 拒绝返回
        // {"ok": false, ..., **payload} 会被 payload 的 ok:true 覆盖（面板 call()
        // 同款按 error 文本判定的口径），这里不改 RPC 语义、同口径消费。
        setErr("失败（HTTP " + r.status + "）：" + data.error);
      } else if (data && data.ok === true) {
        renderAll(data);       // 即时生效：响应统一带最新状态矩阵
        setErr("");
        setStatus(okMsg || "已生效");
      } else {
        setErr("失败：HTTP " + r.status);
      }
    }).catch(function (e) {
      setErr("请求失败：" + e);
    }).then(function () {
      busy = false;
      if (opt_btn) opt_btn.disabled = false;
    });
  }

  // ---- 控件接线 ----------------------------------------------------------- //

  el("env").textContent = "UA：" + navigator.userAgent;

  el("scope").addEventListener("change", function () {
    scope = this.value;
    renderGrid();
    setErr("");
    setStatus("");
  });

  el("resetPage").addEventListener("click", function () {
    if (scope === "global") return;
    post("reset_region_page", { page: scope }, el("resetPage"),
      "已重置 " + scopeLabel(scope) + " 页全部覆盖");
  });

  // 增补范围 F3：全清动作的两步确认防误触——第一次点击进入确认态（5s 内
  // 再点执行；超时自动退出确认态，取简不做「点别处取消」）。执行 = POST
  // reset_all（F2 路由，body 至少 {} JSON 对象）→ 成功用响应重渲染（即时生效）
  // + 绿字提示；失败红字响应原文（post 既有口径，不另起错误链）。
  var resetAllArmed = false;
  var resetAllTimer = null;
  function disarmResetAll() {
    resetAllArmed = false;
    if (resetAllTimer) { clearTimeout(resetAllTimer); resetAllTimer = null; }
    el("resetAll").textContent = "清空字体注入";
    el("resetAll").className = "ghost";
  }
  el("resetAll").addEventListener("click", function () {
    if (busy) return;
    if (!resetAllArmed) {
      resetAllArmed = true;
      el("resetAll").textContent = "确认清空字体注入？";
      el("resetAll").className = "danger";
      resetAllTimer = setTimeout(disarmResetAll, 5000);
      return;
    }
    disarmResetAll();
    post("reset_all", {}, el("resetAll"),
      "已清空字体注入：全部字体设置已清空，未注入任何字体（系统字体设置生效）");
  });

  // pre.5 范围 A：「使编辑器设置生效」（RPC 名保留 clear_base_font）——单击执行（非破坏性：只清面板字体这一层，
  // 区域设置全部保留并立即生效），与全清动作的两步确认区分开。
  el("clearBase").addEventListener("click", function () {
    if (busy) return;
    post("clear_base_font", {}, el("clearBase"),
      "编辑器设置现已生效");
  });

  el("pickerSearchForm").addEventListener("submit", function (e) { e.preventDefault(); });
  el("pickerSearch").addEventListener("input", function () { renderPickerList(this.value); });
  el("pickerClose").addEventListener("click", closePicker);
  el("picker").addEventListener("close", function () { pickerCtx = null; });
  el("pickerClear").addEventListener("click", function () {
    if (!pickerCtx) return;
    var payload = { region: pickerCtx.region, script: pickerCtx.script, family: null };
    if (scope !== "global") payload.page = scope;
    post("set_region_font", payload, el("pickerClear"),
      "已清除槽位字体（" + scopeLabel(scope) + "）");
    closePicker();
  });

  // 第二重可达性证明：页面能打开只证明 FontServer 本身可达；这条 fetch 再独立
  // 证明 /config/api/state（含线程桥）在同源浏览器里也可达。两条链路互不依赖。
  fetch(api("state")).then(function (res) {
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }).then(function (data) {
    if (!data || data.ok !== true) throw new Error((data && data.error) || "state ok != true");
    setMsg("apiState", "API 可达：/config/api/state 返回 200（ok=" + data.ok +
      "，regions=" + (data.regions || []).length +
      "，families=" + (data.families || []).length + "）", "ok");
    renderAll(data);
  }).catch(function (e) {
    setMsg("apiState", "API 不可达：/config/api/state 请求失败：" + e, "err");
  });
})();
</script>
</body>
</html>
"""


class FontServer:
    """只绑 127.0.0.1，仅提供已注册的字体文件 + 桌面配置器 /config 路由组。

    端口（1.6.0-pre.3 范围 C）：启动先试固定默认端口 DESKTOP_CONFIG_DEFAULT_PORT，
    被占回落随机（pre.2 行为）；payload 的 URL 行如实显示实际端口。
    token（范围 C）：单 token 同源机制（字体 URL 与 /config 组共用）——实例属性
    优先，无则取 state 持久键 DESKTOP_CONFIG_TOKEN_KEY（重启复用 → URL 跨重启
    稳定可收藏），启动时未存则生成并落盘（原子写）；读失败重掷，绝不崩启动。
    /config 路由组：desktop_config 开关关时整组 404；只读端点 GET 页面 + state；
    写端点 4 条 POST（_CONFIG_POST_ROUTES）经线程桥转发既有 RPC，循环未就绪 →
    503，绝不跨线程直接碰 asyncio 对象，绝不兜底直调写 state。
    （pre.4 常驻化：set_region_mode 写路由随 RPC 一并移除，该 POST 回归 405
    未知路由口径。）"""

    # 写路由表（范围 A）：POST 路径 → 既有 RPC 名。body/参数校验 100% 依赖 RPC
    # 内既有归一化（_norm_region_font_name / region/page 枚举），路由层只做
    # 「JSON 可解析 + 必填键在场」；组内其它路径的 POST 一律 405（pre.2 口径）。
    # pre.4：set_region_mode 路由移除（区域注入常驻，无开关）。
    # 增补范围 F2：/config/api/reset_all → reset_font（重置 = 全部重置，双入口
    # 一实现；无参数端点，body 仍须为 JSON 对象——400/503 口径与既有写路由一致）。
    _CONFIG_POST_ROUTES = {
        "/config/api/set_region_font": "set_region_font",
        "/config/api/reset_region": "reset_region",
        "/config/api/reset_region_page": "reset_region_page",
        "/config/api/clear_base_font": "clear_base_font",
        "/config/api/reset_all": "reset_font",
    }

    def __init__(self):
        self._httpd = None
        self._thread = None
        self.port = None
        self.token = None
        self._assets = {}
        self._plugin = None  # 插件实例引用（Plugin.__init__ 注入），/config/api/state 用
        self._bridge = None  # (coro) -> concurrent.futures.Future，插件循环侧注入

    @property
    def running(self):
        return self._httpd is not None

    def start(self):
        if self._httpd is not None:
            return
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _cors(self):
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "*")

            def do_OPTIONS(self):
                self.send_response(204)
                self._cors()
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_HEAD(self):
                self._serve(True)

            def do_GET(self):
                self._serve(False)

            def do_POST(self):
                # /config 整组交给 _serve_config（写路由组经线程桥转发既有 RPC；
                # 组内未知 POST 路径一律 405）。其余路径维持基线行为
                #（BaseHTTPRequestHandler 缺省 501 Unsupported method），字体路径的
                # POST 语义与探针前完全一致。
                path = self.path.split("?")[0]
                if path == "/config" or path.startswith("/config/"):
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        length = 0
                    if length > CONFIG_API_BODY_LIMIT:
                        # body 大小上限（范围 A / §6 P3-a 顺手修 pre.2 的无上限读体）：
                        # 64KB，超限 413 且不再读体、直接断开（免得超大 body 挂住线程）
                        self.send_response(413)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self.send_header("Content-Length", "0")
                        self.send_header("Connection", "close")
                        self.close_connection = True
                        self.end_headers()
                        return
                    body = self.rfile.read(length) if length > 0 else b""
                    owner._serve_config(self, self.path, False, body)
                    return
                self.send_error(501, "Unsupported method ('POST')")

            def _serve(self, head_only):
                path = self.path.split("?")[0]
                # 探针：桌面配置器 /config 整组路由，先于字体路径分流
                #（开关关 → 组内 404；token 校验在 _serve_config 内做）
                if path == "/config" or path.startswith("/config/"):
                    owner._serve_config(self, self.path, head_only)
                    return
                prefix = f"/f/{owner.token}/"
                if not path.startswith(prefix):
                    self.send_response(404)
                    self._cors()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                item = owner._assets.get(path[len(prefix):])
                if item is None:
                    self.send_response(404)
                    self._cors()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                file_path, mime = item
                try:
                    size = os.path.getsize(file_path)
                except OSError:
                    self.send_response(404)
                    self._cors()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                self.end_headers()
                if head_only:
                    return
                try:
                    with open(file_path, "rb") as fp:
                        while True:
                            chunk = fp.read(256 * 1024)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        # 固定默认端口优先（范围 C URL 稳定化：跨重启 URL 可收藏）；被占回落随机
        # （pre.2 行为）。回落时 payload 的 config_url/server.port 如实显示实际端口。
        try:
            httpd = ThreadingHTTPServer((DECKY_HOST, DESKTOP_CONFIG_DEFAULT_PORT), Handler)
        except OSError:
            httpd = ThreadingHTTPServer((DECKY_HOST, 0), Handler)
            log(f"固定端口 {DESKTOP_CONFIG_DEFAULT_PORT} 被占用，字体服务回落随机端口")
        httpd.daemon_threads = True
        self._httpd = httpd
        self.port = httpd.server_address[1]
        self.token = self._resolve_token()
        self._thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        self._thread.start()
        log(f"字体服务已启动 127.0.0.1:{self.port}")

    def _resolve_token(self):
        """启动期 token 解析（范围 C 持久化）：实例已有 → 复用（stop 会清实例
        token，正常重启路径实例为空）；state 已存合法字符串 → 复用（URL 跨重启
        稳定）；否则生成并经既有 write_state 原子落盘。state 损坏/读失败 → 重掷，
        绝不因 token 读失败崩启动；落盘失败也只降级为「本进程内有效」。"""
        if self.token:
            return self.token
        stored = None
        try:
            candidate = read_state().get(DESKTOP_CONFIG_TOKEN_KEY)
            if isinstance(candidate, str) and candidate:
                stored = candidate
        except Exception:
            stored = None  # state 损坏 → 重掷
        if stored:
            return stored
        token = secrets.token_urlsafe(12)
        try:
            state = read_state()
            state[DESKTOP_CONFIG_TOKEN_KEY] = token
            write_state(state)
        except Exception:
            pass  # 落盘失败不崩启动：token 仍生效，仅跨重启不持久
        return token

    def register(self, file_path, mime):
        if self._httpd is None:
            self.start()
        ext = os.path.splitext(file_path)[1].lower() or ".bin"
        name = hashlib.sha1(file_path.encode("utf-8")).hexdigest()[:20] + ext
        self._assets[name] = (file_path, mime)
        return f"http://{DECKY_HOST}:{self.port}/f/{self.token}/{name}"

    # ---- 桌面配置器探针：/config 只读路由组 --------------------------------- #

    def _serve_config(self, handler, raw, head_only, post_body=None):
        """/config 整组路由（1.6.0-pre.3）。判定顺序沿用 pre.2 骨架：开关关 → 404
        （端点不可见，token 不参与）；开关开 → token 校验（与字体 URL 同一令牌，
        错/缺 → 403）；再按方法/路径分发：POST 走写路由组（_serve_config_post，
        未知 POST 路径维持 405），GET 打写路由 → 405，未知路径 → 404。"""
        def respond(code, body=b"", ctype="application/json; charset=utf-8"):
            handler.send_response(code)
            handler.send_header("Content-Type", ctype)
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            if body and not head_only:
                try:
                    handler.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        # pre.5 常驻化（用户裁定 2026-11-24）：桌面配置器恒开启——/config 路由组
        # 恒可见，desktop_config state 键退役（不读不写不删，region_mode 同款先例）。
        query = parse_qs(urlsplit(raw).query)
        token = (query.get("token") or [None])[0]
        # 鉴权：与字体 URL 同一令牌（同源派生）；错/缺一律 403。403 语义（范围 C
        # / §4 P3）：页面路径给极简 HTML 引导页（收藏 URL 失效 → 回面板重新复制），
        # api 路径回 JSON（编辑器红字提示原文）。二者泄露面与 pre.2 的
        # {"error":"token mismatch"} 等同，无新增泄露。
        if not isinstance(token, str) or self.token is None or \
                not hmac.compare_digest(token, self.token):
            if raw.split("?")[0].startswith("/config/api/"):
                respond(403, '{"ok": false, "error": "token mismatch: URL 已失效,请从插件面板重新复制"}'.encode("utf-8"))
            else:
                respond(403, _DESKTOP_CONFIG_403_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if post_body is not None:
            # 写路由组（范围 A + F2）：4 条 POST 端点经线程桥转发既有 RPC；组内
            # 未知 POST 路径一律 405（pre.2 口径）。
            self._serve_config_post(handler, raw, post_body, respond)
            return
        path = raw.split("?")[0]
        if path in ("/config", "/config/"):
            respond(200, _DESKTOP_CONFIG_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/config/api/state":
            # P3-b（pre.2 遗留顺手清）：_config_state 内部已有多层收敛，这里再包
            # 一层兜底——任何漏网异常按 503 回，不让线程在半写响应上崩掉。
            try:
                data = self._config_state()
            except Exception:
                respond(503, b'{"ok": false, "error": "config state unavailable"}')
                return
            respond(200, json.dumps(data, ensure_ascii=False).encode("utf-8"))
            return
        if path in self._CONFIG_POST_ROUTES:
            # GET 打写路由 → 405（写端点只收 POST）
            respond(405, b'{"ok": false, "error": "method not allowed"}')
            return
        respond(404, b'{"ok": false, "error": "not found"}')

    def _serve_config_post(self, handler, raw, post_body, respond):
        """写路由组（范围 A）：4 条 POST 端点逐字转发既有 RPC（经 _bridge_call /
        run_coroutine_threadsafe 调度回插件循环）。红线：
        - 写请求禁止兜底直调——循环未就绪 / 桥返回 None → 503
          {"ok":false,"error":"plugin loop not ready"}，绝不绕桥写 state；
        - bridge future 超时 30s，超时按 503 回，不悬挂；
        - body 解析失败 / 必填键缺 → 400；值校验 100% 依赖 RPC 内既有归一化，
          路由层不新开校验（未知 region/page/family 由 RPC 拒绝，照常 200 回
          ok:false payload，与面板 call() 同构）；
        - 成功 200 JSON：RPC 结果 + 最新状态矩阵（_config_state 与面板 _payload
          同构的超集），前端一次 POST 即拿到新状态（范围 B「即时生效」数据源）。
        （pre.4：set_region_mode 端点已移除——组内该路径 POST 回归 405。）
        （增补范围 F2：/config/api/reset_all → reset_font，无参数端点——required
          为空元组，body 仍须 JSON 对象（空体/非对象 400 口径与其余端点一致）。）"""
        path = raw.split("?")[0]
        rpc_name = self._CONFIG_POST_ROUTES.get(path)
        if rpc_name is None:
            respond(405, b'{"ok": false, "error": "method not allowed"}')
            return
        try:
            doc = json.loads(post_body.decode("utf-8")) if post_body else None
        except (UnicodeDecodeError, ValueError):
            respond(400, b'{"ok": false, "error": "invalid JSON body"}')
            return
        if not isinstance(doc, dict):
            respond(400, b'{"ok": false, "error": "body must be a JSON object"}')
            return
        # 必填键在场性检查（只查「有没有」，不查「值对不对」）；page 可省 = 全局
        required = {
            "set_region_font": ("region", "script", "family"),
            "reset_region": ("region",),
            "reset_region_page": ("page",),
            "clear_base_font": (),  # pre.5：清底座，无参数端点
            "reset_font": (),  # F2：reset_all → 清空字体注入，无参数端点
        }[rpc_name]
        missing = [k for k in required if k not in doc]
        if missing:
            respond(400, json.dumps(
                {"ok": False, "error": f"缺少必填参数: {', '.join(missing)}"},
                ensure_ascii=False).encode("utf-8"))
            return
        plugin = self._plugin
        bridge = self._bridge
        if plugin is None or bridge is None:
            respond(503, b'{"ok": false, "error": "plugin loop not ready"}')
            return
        if rpc_name == "set_region_font":
            coro = plugin.set_region_font(doc.get("region"), doc.get("script"),
                                          doc.get("family"), doc.get("page"))
        elif rpc_name == "reset_region":
            coro = plugin.reset_region(doc.get("region"), doc.get("page"))
        elif rpc_name == "reset_region_page":
            coro = plugin.reset_region_page(doc.get("page"))
        elif rpc_name == "clear_base_font":
            coro = plugin.clear_base_font()  # pre.5：清底座（声明保留，双入口一实现）
        else:
            coro = plugin.reset_font()  # F2：reset_all → 清空字体注入（双入口一实现）
        try:
            future = bridge(coro)  # 只构造协程对象，调度全在插件循环线程
        except Exception:
            future = None
        if future is None:
            coro.close()  # 未被调度的协程显式关闭，避免 "never awaited" 告警
            respond(503, b'{"ok": false, "error": "plugin loop not ready"}')
            return
        try:
            result = future.result(timeout=30)
        except concurrent.futures.TimeoutError:
            future.cancel()
            respond(503, b'{"ok": false, "error": "plugin loop not ready"}')
            return
        except Exception as exc:
            # RPC 设计上全部收敛成 ok:False dict 不抛；到这里属于插件侧意外，
            # 按 503 回原文，绝不悬挂
            respond(503, json.dumps(
                {"ok": False, "error": f"plugin rpc failed: {exc}"},
                ensure_ascii=False).encode("utf-8"))
            return
        if not isinstance(result, dict):
            respond(503, b'{"ok": false, "error": "plugin loop not ready"}')
            return
        try:
            extras = self._config_state()
        except Exception:
            extras = {}
        data = {**extras, **result}  # RPC 结果键后置覆盖（ok/error/region 等以结果为准）
        respond(200, json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _config_state(self):
        """/config/api/state（只读）：region payload 契约 + 全局/每页 5 区域声明/
        生效值矩阵 + capability 族清单。_payload 经线程桥在插件事件循环上执行
        （插件循环侧注入的 _bridge_call / run_coroutine_threadsafe）；循环未就绪
        （_main 未跑或已关）时兜底直调——_payload 本体是纯读实现（读 state 文件 +
        内存快照），直调安全。其余取数同步实现：normalize / resolve 全是纯函数；
        _family_map 自带双检锁，线程安全。
        page_regions（1.6.0-pre.3 范围 B）：每页 5 区域的声明/生效矩阵，声明值取
        该页覆盖槽（未覆盖 = None = 继承全局），生效值经 resolve_region_font 按
        「页覆盖 → 全局 → 继承链 → 全局 body」解析——编辑器据此渲染 page 作用域，
        不在前端复刻解析逻辑。写路由响应同样合入这两块矩阵（一次 POST 即拿到
        新状态，前端无需二次 GET）。
        pre.4 方案 B：全局 body 槽声明值/生效值均现读兼容槽合成
        （_profiles_with_compat_body 浅拷贝注入，不回写 state）——global.body
        显式槽在 schema 2 不落盘，面板应用（写兼容槽）即反映到本矩阵。
        增补范围 F1（压制式）：生效值走压制视图（底座非空脚本剥离全部显式槽），
        declared 声明值走展示视图（suppress_explicit=False，显式值原样保留）——
        探针口径「显式值保留但 effective = 底座」；前端据「声明值 ×
        family/family_cjk/cjk_split」推导压制态（F3 badge / F4 计数）。"""
        plugin = self._plugin
        payload = None
        bridge = self._bridge
        if plugin is not None and bridge is not None:
            try:
                # 构造协程对象不触碰事件循环；调度与执行全部发生在插件循环线程
                future = bridge(_payload_bridge_coro(plugin))
                if future is not None:
                    payload = future.result(timeout=30)
            except Exception:
                payload = None
        if payload is None and plugin is not None:
            try:
                payload = plugin._payload()
            except Exception:
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        region_block = payload.get("region")
        if not isinstance(region_block, dict):
            region_block = None
        state = read_state()
        cap = _region_capability(_family_map())
        doc = state.get("region_profiles") if isinstance(state.get("region_profiles"), dict) else None
        if doc is None:
            doc, _notes = normalize_region_profiles(state, capability=cap)
        # 方案 B + F1：两个视图均浅拷贝、不落盘——doc_resolve = 压制视图（生效值
        # 解析）；doc_display = 展示视图（declared 声明值原样保留，global.body 仅
        # 合成底座）
        doc_resolve = _profiles_with_compat_body(state, doc)
        doc_display = _profiles_with_compat_body(state, doc, suppress_explicit=False)
        global_profiles = doc_resolve.get("global") if isinstance(doc_resolve, dict) else None
        global_display = doc_display.get("global") if isinstance(doc_display, dict) else None
        regions_out = []
        for rid in REGION_IDS:
            slot = global_display.get(rid) if isinstance(global_display, dict) else None
            if not isinstance(slot, dict):
                slot = _region_slot_default(rid)
            eff_latin, eff_cjk = resolve_region_font(rid, None, global_profiles or {})
            regions_out.append({
                "region": rid,
                "declared": {"latin": slot.get("latin"), "cjk": slot.get("cjk"),
                             "inherit": slot.get("inherit")},
                "effective": {"latin": eff_latin, "cjk": eff_cjk},
            })
        pages_doc = doc_display.get("pages") if isinstance(doc_display, dict) else None
        pages_resolve = doc_resolve.get("pages") if isinstance(doc_resolve, dict) else None
        page_regions = {}
        for pid in REGION_PAGES:
            page_scope = pages_doc.get(pid) if isinstance(pages_doc, dict) else None
            page_scope = page_scope if isinstance(page_scope, dict) else {}
            page_scope_resolve = pages_resolve.get(pid) if isinstance(pages_resolve, dict) else None
            page_scope_resolve = page_scope_resolve if isinstance(page_scope_resolve, dict) else {}
            rows = []
            for rid in REGION_IDS:
                slot = page_scope.get(rid) if isinstance(page_scope.get(rid), dict) else None
                slot = slot if isinstance(slot, dict) else _region_slot_default(rid)
                eff_latin, eff_cjk = resolve_region_font(rid, page_scope_resolve,
                                                         global_profiles or {})
                rows.append({
                    "region": rid,
                    "declared": {"latin": slot.get("latin"), "cjk": slot.get("cjk"),
                                 "inherit": slot.get("inherit")},
                    "effective": {"latin": eff_latin, "cjk": eff_cjk},
                })
            page_regions[pid] = rows
        families_out = [
            {"family": name, "zh": bool(v.get("zh")), "ja": bool(v.get("ja")), "ko": bool(v.get("ko"))}
            for name, v in sorted(cap.items())
        ]
        return {
            "ok": True,
            "desktop_config": True,
            "region": region_block,
            "region_ids": list(REGION_IDS),
            "region_pages": list(REGION_PAGES),
            "regions": regions_out,
            "page_regions": page_regions,
            "families": families_out,
            "server": {"running": self.running, "port": self.port},
            # pre.5：合成底座现读（_compat_body_slot）——编辑器「被面板覆盖」badge
            # 的判定源。body 解锁后 body 行 declared 可能是用户显式值（≠底座），
            # 前端不再能从 body 行倒推底座，后端直接下发。
            "base": (lambda _st: {"latin": _st.get("latin"), "cjk": _st.get("cjk")})(
                _compat_body_slot(state)),
        }

    def stop(self):
        httpd, self._httpd = self._httpd, None
        self._assets = {}
        if httpd is None:
            return
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass
        self.port = None
        self.token = None
        log("字体服务已停止")


async def _payload_bridge_coro(plugin):
    """桌面配置器线程桥目标协程：在插件事件循环上执行 _payload()。

    FontServer 线程（/config/api/state）只构造协程对象（不触碰任何 asyncio
    对象），真正的调度交给 Plugin._bridge_call 的 run_coroutine_threadsafe，
    执行线程永远是插件循环线程。"""
    return plugin._payload()


# --------------------------------------------------------------------------- #
# Decky legacy 方法调用（走 Decky 自己的本地 HTTP 服务，不碰 CEF 调试口）
# --------------------------------------------------------------------------- #

# token 缓存：每次 RPC 都重新取一次会让请求数翻倍（320 次扫描 = 640 个请求）
_TOKEN_CACHE = {"value": None, "at": 0.0, "lock": threading.Lock()}
TOKEN_TTL = 25.0

# 同一 tab 的注入 / 移除必须串行，避免并发下写出两个 style 元素、丢掉一个 css_id
_TAB_LOCKS = {}
_TAB_LOCKS_GUARD = threading.Lock()
# 我们在每个 tab 里写过、还未移除的 style（tab -> {css_id: True}）。
# 由工作线程在写成功后立即记账：协程被取消也不会丢掉已写入那份的 css_id。
_OWNED = {}


def _tab_lock(tab):
    with _TAB_LOCKS_GUARD:
        lock = _TAB_LOCKS.get(tab)
        if lock is None:
            lock = _TAB_LOCKS[tab] = threading.Lock()
        return lock


def _decky_token(force=False):
    now = time.time()
    if not force:
        with _TOKEN_CACHE["lock"]:
            token = _TOKEN_CACHE["value"]
            if token and now - _TOKEN_CACHE["at"] < TOKEN_TTL:
                return token
    with urlopen(f"http://{DECKY_HOST}:{DECKY_PORT}/auth/token", timeout=3) as res:
        token = res.read().decode("utf-8").strip()
    with _TOKEN_CACHE["lock"]:
        _TOKEN_CACHE["value"] = token
        _TOKEN_CACHE["at"] = time.time()
    return token


def _decky_post(name, payload, token, timeout):
    base = f"http://{DECKY_HOST}:{DECKY_PORT}"
    request = Request(
        f"{base}/methods/{name}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Decky-Auth": token},
        method="POST",
    )
    with urlopen(request, timeout=timeout) as res:
        return json.loads(res.read().decode("utf-8"))


def _decky_method(name, payload, timeout=5):
    try:
        return _decky_post(name, payload, _decky_token(), timeout)
    except HTTPError as exc:
        # Decky 重启后旧 token 会 401/403，强制换一次再试；其它 HTTP 错误直接返回
        if exc.code not in (401, 403):
            return {"success": False, "result": f"HTTP {exc.code}"}
    except Exception as exc:
        return {"success": False, "result": str(exc)}
    try:
        return _decky_post(name, payload, _decky_token(force=True), timeout)
    except Exception as exc:
        return {"success": False, "result": str(exc)}


def _inject_css_locked(tab, css):
    res = _decky_method("inject_css_into_tab", {"tab": tab, "style": css})
    if res.get("success") and res.get("result"):
        return str(res["result"])
    log(f"注入 {tab} 失败: {res.get('result')}")
    return None


def _classify_remove_failure(result_text):
    """移除失败归类：gone = 样式所附着的 tab/页面/弹窗已不存在（无需移除），
    real = 真故障（必须保持大声日志，绝不静默）。Decky 3.x 对已销毁 context 的
    remove_css_from_tab 返回的 result 文本要么含 "not found"，要么是内部异常
    包装串 "exceptions must derive from BaseException"（两种实测都对应 tab 已
    不存在）。其余一律 real——Decky 改版后退化为大声日志是 fail-safe。"""
    text = str(result_text or "")
    if "not found" in text or "exceptions must derive from BaseException" in text:
        return "gone"
    return "real"


def _remove_css_locked(tab, css_id, quiet=False):
    res = _decky_method("remove_css_from_tab", {"tab": tab, "css_id": css_id})
    if not res.get("success") and not quiet:
        if _classify_remove_failure(res.get("result")) == "gone":
            log(f"移除 {tab}:样式已随页面重建/弹窗已销毁，无需移除")
        else:
            log(f"移除 {tab}/{css_id} 失败: {res.get('result')}")
    return bool(res.get("success"))


def _replace_css(tab, css):
    """先清掉本 tab 里自己留下的全部旧样式，再写唯一一份。

    两件事在同一把 tab 锁内完成，所以同一 tab 上不会出现两份并存的时刻；
    记账也在工作线程里做（而不是等协程拿到返回值再记），
    这样即便外层协程在等待期间被取消，已写进去的那份也留在 _OWNED 里，
    下一次注入会先把它清掉，不会变成没人认领的孤儿。
    """
    with _tab_lock(tab):
        for old_id in list(_OWNED.get(tab) or ()):
            _remove_css_locked(tab, old_id, quiet=True)
        _OWNED.pop(tab, None)
        css_id = _inject_css_locked(tab, css)
        if css_id:
            _OWNED[tab] = {css_id: True}
        return css_id


def _remove_css(tab, css_id, quiet=False):
    with _tab_lock(tab):
        ok = _remove_css_locked(tab, css_id, quiet=quiet)
        owned = _OWNED.get(tab)
        if owned is not None:
            owned.pop(css_id, None)
            if not owned:
                _OWNED.pop(tab, None)
    return ok


def _cef_port_hint():
    """从 steamwebhelper 的启动参数里找 --remote-debugging-port，返回 (port, 说明)。"""
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fp:
                    raw = fp.read()
            except Exception:
                continue
            if b"steamwebhelper" not in raw:
                continue
            for part in raw.split(b"\x00"):
                text = part.decode("utf-8", "ignore")
                if text.startswith("--remote-debugging-port="):
                    value = text.split("=", 1)[1]
                    if value.isdigit():
                        return int(value), "steamwebhelper 启动参数"
    except Exception:
        pass
    return None, "steamwebhelper 启动参数里没有 --remote-debugging-port"


def _cef_why_message(attempts):
    """按探测次序组装 CEF 不可用原因(纯函数)。
    attempts: [(port, source, detail), ...] 按尝试顺序,source 为 _cef_port_hint
    的说明或"回落端口",detail 为异常文本。主端口(hint/8080)失败原因优先呈现,
    回落端口并列补充;仅当没有任何主端口尝试记录时才单独报回落。"""
    mains = [(p, s, d) for p, s, d in attempts if s != "回落端口"]
    fallbacks = [(p, s, d) for p, s, d in attempts if s == "回落端口"]
    if not mains and fallbacks:
        p, _s, d = fallbacks[0]
        return f"回落端口 {p} 不可用（{d}）"
    parts = [f"主端口 {p} 无响应（{d}）" for p, _s, d in mains]
    parts += [f"回落 {p} 亦不可用" for p, _s, d in fallbacks]
    return "；".join(parts)


def _cef_fetch(force=False):
    """读 /json/list，返回 tab 列表；任何失败返回 None。结果缓存 300 ms。"""
    now = time.monotonic()
    with _CEF_LOCK:
        if not force and now - _CEF_CACHE["at"] < CEF_CACHE_TTL:
            return _CEF_CACHE["tabs"]
        ports = []
        hint, source = _cef_port_hint()
        if hint:
            ports.append((hint, source))
        for fallback in CEF_PORTS:
            if fallback not in [p for p, _ in ports]:
                ports.append((fallback, "回落端口"))
        tabs, used, why = None, None, ""
        attempts = []
        for candidate, src in ports:
            try:
                with urlopen(f"http://127.0.0.1:{candidate}/json/list", timeout=CEF_TIMEOUT) as res:
                    data = json.loads(res.read().decode("utf-8", "ignore"))
                if isinstance(data, list):
                    tabs = [t for t in data if isinstance(t, dict) and t.get("title")]
                    used = candidate
                    why = f"{src}（端口 {candidate}）列出 {len(tabs)} 个 tab"
                    break
            except Exception as exc:
                attempts.append((candidate, src, str(exc)))
        if tabs is None:
            why = _cef_why_message(attempts)
        _CEF_CACHE.update({"at": now, "tabs": tabs, "port": used, "why": why})
        return tabs


def _cef_log_state(ok, reason):
    """只在「可用 ⇄ 不可用」状态变化时打一行日志，避免每轮刷屏。"""
    prev = _CEF_CACHE.get("state")
    if prev is None or ok == prev:
        _CEF_CACHE["state"] = ok
        return
    _CEF_CACHE["state"] = ok
    if ok:
        log(f"CEF 调试口恢复：{reason}")
    else:
        log(f"CEF 调试口尚未就绪（{reason}）：注入窗口会重试，弹窗监听自动重连")


def _cef_titles():
    """返回当前 tab 标题集合；调试口尚未就绪时返回 None（调用方按退避重试）。"""
    tabs = _cef_fetch()
    if tabs is None:
        _cef_log_state(False, _CEF_CACHE.get("why") or "调试端口无响应")
        return None
    _cef_log_state(True, _CEF_CACHE.get("why") or "")
    return {t.get("title") for t in tabs}


def _eval_in_tab(tab, code):
    return _decky_method("execute_in_tab", {"tab": tab, "run_async": False, "code": code}, timeout=2)


def _style_exists(tab, css_id):
    """返回 True / False / None(无法判断)。

    execute_in_tab 对已消失的 tab 返回 HTTP 500，文本里没有 "not found"，
    单凭它分不清「tab 没了」和「RPC 出问题」；
    execute_in_tab 失败且文本含 not found 才判 False，其余记 None 不猜。
    """
    res = _eval_in_tab(tab, f"document.getElementById({json.dumps(css_id)}) !== null")
    if not res.get("success"):
        text = str(res.get("result") or "")
        if "not found" in text:
            return False
        return None
    inner = res.get("result")
    # legacy 路由会再包一层 {success, result}
    if isinstance(inner, dict):
        return bool(inner.get("success")) and inner.get("result") is True
    return inner is True


def _scan_uid(prefix):
    """从 CEF tab 标题里直接取当前 uid（menu 扫 MainMenu_uid*，qam 扫 QuickAccess_uid*）。

    调试口尚未就绪时返回 None，调用方按「没扫到」记账，随注入窗口退避重试。
    """
    titles = _cef_titles()
    if titles is None:
        return None
    best = None
    for title in titles:
        match = CEF_TAB_RE.match(title or "")
        if match and match.group(1) + "_uid" == prefix:
            value = int(match.group(2))
            best = value if best is None else max(best, value)
    return best


# --------------------------------------------------------------------------- #
# 前置条件：抽取嵌入在需要 fontTools 时才强制校验
# --------------------------------------------------------------------------- #

_FT_CACHE = {"at": 0.0, "ok": False, "version": None, "brotli_ok": False}

# 预览字体请求统计：按（字体服务端口 + family）记录 get_preview_font 调用次数与结果
_PREVIEW_STATS = {"lock": threading.Lock(), "calls": {}}


def _fonttools_refresh(force=False):
    """真正起一次子进程探测 fontTools。只允许插件加载时调用。

    插件目录下带 vendor/ 的完整版也算有。60 秒内重复调只返回旧快照。
    """
    now = time.time()
    if not force and now - _FT_CACHE["at"] < 60:
        return _FT_CACHE["ok"], _FT_CACHE["version"]
    ok, version = False, None
    try:
        proc = _run([_system_python(), "-c", "import fontTools;print(fontTools.version)"], timeout=15)
        if proc.returncode == 0:
            ok = True
            version = (proc.stdout or "").strip() or None
    except Exception:
        ok = False
    # brotli 独立探测（与 fontTools 分开、独立 try/except）：woff2 压缩静默依赖系统
    # Python 的 brotli/brotlicffi 模块（vendor 未带，见 vendor/fontTools/ttLib/woff2.py:32-40），
    # 原生 SteamOS 大概率没有；缺失时 helper woff2 步骤 rc=1，注入回退 ttf。
    # 导入顺序镜像 woff2.py：先 brotlicffi 后 brotli。
    brotli_ok = False
    try:
        proc = _run(
            [_system_python(), "-c",
             "try:\n    import brotlicffi\nexcept ImportError:\n    import brotli"],
            timeout=15,
        )
        brotli_ok = proc.returncode == 0
    except Exception:
        brotli_ok = False
    _FT_CACHE.update({"at": now, "ok": ok, "version": version, "brotli_ok": brotli_ok})
    return ok, version


def _fonttools_status():
    """只读模块级快照：这里不起进程、不落盘，面板读取一律走这条。"""
    return _FT_CACHE["ok"], _FT_CACHE["version"]


def _require_fonttools_if_needed(faces, subset_needed=False):
    """抽取嵌入时，只有选中集合字体（.ttc/.otc）才强制要求 fontTools。

    subset_needed：分槽注入的西文槽剔字要读 cmap 并跑 fontTools subset，
    与是否集合字体无关，主开关开启时一律要求。
    这个检查在 _prepare 里、拆卸旧样式之前执行，所以失败时旧 CSS 不会被拆掉。
    .ttf/.otf/.woff2 这类单文件在不开剔字时不需要 fontTools，瘦版也能用。
    """
    need = [f for f in faces if f is not None and f.get("collection")]
    reason = "collection"
    if subset_needed and not need:
        need = [f for f in faces if f is not None]
        reason = "subset"
    if not need:
        return
    ok, _version = _fonttools_status()
    if ok:
        return
    name = os.path.basename(need[0]["file"])
    if reason == "subset":
        raise _KeyedError(
            "err.fonttoolsSubset", [name],
            message=(
                f"分槽注入的西文剔字需要 fontTools，当前 Python（{_system_python()}）里没有。\n"
                f"- 本次选的 {name} 需要剔除自带的 CJK/PUA 字形后再注入\n"
                "- 换带 fontTools 的完整版，或关闭「按语言注入」后重试\n"
            ),
        )
    raise _KeyedError(
        "err.fonttoolsMissing", [name],
        message=(
            f"抽取嵌入需要 fontTools，当前 Python（{_system_python()}）里没有。\n"
            f"- 本次选的 {name} 是 .ttc/.otc 集合，必须先抽出单个 face\n"
            "- 换带 fontTools 的完整版，或改选 .ttf/.otf 单文件字体后重试\n"
        ),
    )


# --------------------------------------------------------------------------- #
# 状态
# --------------------------------------------------------------------------- #

def _state_path():
    return STATE_FILE


def read_state():
    try:
        with open(_state_path(), "r", encoding="utf-8") as fp:
            data = json.load(fp)
        if isinstance(data, dict):
            data.pop("cjk_punct", None)  # 迁移：移除旧版标点渲染开关状态
            return data
        return {}
    except Exception:
        return {}


def write_state(data):
    os.makedirs(os.path.dirname(_state_path()) or ".", exist_ok=True)
    tmp = _state_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, _state_path())


def _norm_level(value, default=0):
    """把档位参数收敛到 0/1/2，非法值回退 default。"""
    try:
        level = int(value)
    except (TypeError, ValueError):
        return default
    return level if level in (0, 1, 2) else default


def _norm_preview_cache_mb(value, default=8):
    """预览缓存字节上限（MB）收敛到 1-30，非数字/越界回退 default。"""
    try:
        mb = int(value)
    except (TypeError, ValueError):
        return default
    return mb if 1 <= mb <= 30 else default


def _norm_region_cache_mb(value, default=REGION_CACHE_MAX_MB):
    """区域模式缓存总量上限（MiB）收敛：钳制 [16,512]，非数字/越界回退 default。

    口径沿 1.4.23 _norm_preview_cache_mb（预览子集 1-30）；区域满配按
    REGION_CACHE_MAX_MB（96）兜底，范围预留为后续面板设置。"""
    try:
        mb = int(value)
    except (TypeError, ValueError):
        return default
    return mb if 16 <= mb <= 512 else default


def _preview_cache_mb_of(state):
    """预览缓存字节上限（MB）。旧 state 无 preview_cache_mb 键 = 默认 8，无感升级。"""
    return _norm_preview_cache_mb(state.get("preview_cache_mb"), PREVIEW_CACHE_DEFAULT_MB)


def _norm_expand(value, default=0):
    """C 方案开关：0 关 / 1 开；旧 2 档（内嵌）迁移为 1。"""
    try:
        level = int(value)
    except (TypeError, ValueError):
        return default
    return 0 if level <= 0 else 1


def _preview_level_of(state):
    """预览样张档位（0 关闭 / 1 方案 A / 2 方案 B），兼容旧布尔 preview 键。"""
    if state.get("preview_level") is not None:
        return _norm_level(state.get("preview_level"), 2)
    # 旧布尔迁移：preview=false → 0；缺省 / true → 2（现行方案 B 行为）
    return 0 if state.get("preview") is False else 2


def _expand_level_of(state):
    """C 方案聚焦展开开关（0 关闭 / 1 展开四语言样张，旧 2 档并入 1）。"""
    return _norm_expand(state.get("expand_level"), 0)


def _clean_favorites(state):
    """把 state 里的 favorites 规范化（去重、去空）。"""
    favorites = []
    for name in state.get("favorites") or []:
        if isinstance(name, str) and name and name not in favorites:
            favorites.append(name)
    return favorites


def _push_history(state, family):
    """把 family 记入历史：最新在前、去重、无上限。"""
    if not isinstance(family, str) or not family:
        return
    history = state.get("history") or []
    if isinstance(history, list):
        history = [name for name in history if isinstance(name, str)]
    else:
        history = []
    if family in history:
        history.remove(family)
    history.insert(0, family)
    state["history"] = history


def _inject_stamp(at):
    """注入记录的时间部分：同日 HH:MM，跨日 MM-DD HH:MM。

    纯由写入时刻决定，不做任何定时刷新。
    """
    local = time.localtime(at)
    now = time.localtime()
    same_day = (local.tm_year, local.tm_yday) == (now.tm_year, now.tm_yday)
    return time.strftime("%H:%M" if same_day else "%m-%d %H:%M", local)


def _heal_stamp(state):
    """自动补注入的时间戳；没有记录时返回空串（面板据此不显示第二行）。"""
    at = state.get("heal_at") or 0
    return _inject_stamp(at) if at else ""


def _inject_status(state) -> tuple[str, str]:
    """注入记录四态：done / healed / failed / none，返回 (level, stamp)。

    heal_at 比两个注入标记都新 = 最近一次生效注入来自自动补注，返回 healed
    （时间取补注时刻）；其余情况 stamp 只由 inject_at 决定。
    """
    at = state.get("inject_at") or 0
    failed_at = state.get("inject_failed_at") or 0
    heal_at = state.get("heal_at") or 0
    if at and at >= failed_at and at >= heal_at:
        return "done", _inject_stamp(at)
    if heal_at and heal_at > max(at, failed_at):
        return "healed", _inject_stamp(heal_at)
    if failed_at:
        return "failed", ""
    return "none", ""


# --------------------------------------------------------------------------- #
# Region Profiles：区域配置模型（纯函数，Phase 1）
# --------------------------------------------------------------------------- #
# 设计依据：task_plan_v160_region_20261120.md §5/§6/§8.2/§10 + 修订 1/2/3/4/6。
# Phase 1 边界：本分区只放常量与纯函数，不读 state 文件、不碰 FontServer /
# _prepare / _prepare_extract / _build_css / 前端与注入生命周期（Phase 2/3 接线）。
# 所有函数对入参只读，绝不原地修改，绝不抛异常吞配置（失败一律显式返回）。
#
# profiles 文档形状（设计 §5.4，本函数组的产出/输入约定）：
#   {
#     "region_schema_version": 2,     # 随文档走；幂等判断以 state 顶层键为准，此为双保险
#     "region_mode": bool,            # pre.4 常驻化：字段保留 schema 兼容，恒 true
#     "global": {区域: 槽},            # 5 区域齐全；body 槽显式值在 schema 2 不落盘
#     "pages":  {页面: {区域: 槽}},     # 4 页面齐全；页面只存显式覆盖，缺区域 = 全继承
#   }
#   槽 = {"latin": 字体名|None, "cjk": 字体名|None, "inherit": 区域 id|None}
#   None = 未设置 = 继承，不表示「强制系统默认」（设计 §5.4 约束）。
#   pre.4 方案 B：全局 body 底座 = 面板兼容槽（state.family / state.family_cjk）
#   现读合成，不落盘（见 _compat_body_slot / _profiles_with_compat_body）。

REGION_SCHEMA_VERSION = 2
# 第一版 5 个语义区域（设计 §5.1）：不再往 Tier 0-3 档位上堆功能
REGION_IDS = ("heading", "body", "secondary", "control", "emphasis")
# 第一版页面范围（设计 §5.2）：toast 独立成页，允许继承全局区域配置
REGION_PAGES = ("main", "menu", "qam", "toast")
# 同一元素命中多区域时的显式优先级（设计 §6.2）：control 最高、body 为基础、
# emphasis 最低；CSS 生成前用它做 selector 冲突去重，不靠规则顺序碰运气
REGION_PRIORITY = ("control", "heading", "secondary", "body", "emphasis")
# inherit 链深度上限：静态查环与运行时解析共用；超过即按环处理（全局 body 兜底 + note）
REGION_INHERIT_MAX_DEPTH = 8
# secondary / control / emphasis 的默认继承目标（设计 §5.1「默认继承正文」）；
# heading / body 不声明 inherit，靠链式回退（全局同区域 → 全局 body → Steam 原生）
REGION_DEFAULT_INHERIT = {"secondary": "body", "control": "body", "emphasis": "body"}

# Selector Registry（修订 4）：代码内版本化常量，state 不存 selector、不联网。
# "p0-verified-1" 证据来源（Phase 0 探针）：只读 DOM 采样在四页 Deck UI 实测，
# Steam client build 1794536281 / CEF Chrome/126.0.6478.183；menu / qam / toast
# 采样时为关闭态骨架（弹层未展开，仅结构性容器可见）。match_count 为 Phase 0
# 实测数（Phase 2 验收由指挥官提供，骨架态口径）；运行时仍以 check_region_mapping()
# （只读 evaluate，按 steam build + registry version 缓存）对当前 tab 重新计数为准
# （设计 §7.3）。false_positive_count 未经误命中抽样归档，保持 None。
# 条目字段：selector_id / page / region / selector / match_count /
# false_positive_count / steam_build / cef_build / confidence / notes。
# hash 类 heading / secondary / emphasis 候选一律不回填（provisional 默认不启用，
# 设计 §7.2）；没有实测证据的 selector 永远进不了默认启用清单。
SELECTOR_REGISTRY_VERSION = "p0-verified-1"
SELECTOR_REGISTRY_V1 = (
    {
        "selector_id": "main-body-root", "page": "main", "region": "body",
        "selector": "body", "match_count": 1, "false_positive_count": None,
        "steam_build": "1794536281", "cef_build": "Chrome/126.0.6478.183",
        "confidence": "verified",
        "notes": "主页文档根；命中数随页面内容变化，body 区域由基线规则承担，本条作为组件根证据",
    },
    {
        "selector_id": "menu-body-root", "page": "menu", "region": "body",
        "selector": "body", "match_count": 1, "false_positive_count": None,
        "steam_build": "1794536281", "cef_build": "Chrome/126.0.6478.183",
        "confidence": "verified",
        "notes": "MainMenu_uid* 文档根；采样为关闭态骨架（弹层未展开）",
    },
    {
        "selector_id": "toast-root-alert", "page": "toast", "region": "body",
        "selector": "[role=alert]", "match_count": 1, "false_positive_count": None,
        "steam_build": "1794536281", "cef_build": "Chrome/126.0.6478.183",
        "confidence": "verified",
        "notes": "notificationtoasts_* 弹窗容器 [role=alert]；采样为关闭态骨架",
    },
    {
        "selector_id": "main-control-button", "page": "main", "region": "control",
        "selector": "[role=button]", "match_count": 18, "false_positive_count": None,
        "steam_build": "1794536281", "cef_build": "Chrome/126.0.6478.183",
        "confidence": "verified",
        "notes": "SteamUI 框架按钮容器；采样为主页骨架态",
    },
    {
        "selector_id": "main-control-focusable", "page": "main", "region": "control",
        "selector": ".Focusable", "match_count": 18, "false_positive_count": None,
        "steam_build": "1794536281", "cef_build": "Chrome/126.0.6478.183",
        "confidence": "verified",
        "notes": "SteamUI 可聚焦控件容器；采样为主页骨架态",
    },
    {
        "selector_id": "menu-control-menuitem", "page": "menu", "region": "control",
        "selector": "[role=menuitem]", "match_count": 8, "false_positive_count": None,
        "steam_build": "1794536281", "cef_build": "Chrome/126.0.6478.183",
        "confidence": "verified",
        "notes": "菜单项容器；采样为菜单关闭态骨架",
    },
    {
        "selector_id": "qam-control-tab", "page": "qam", "region": "control",
        "selector": "[role=tab]", "match_count": 7, "false_positive_count": None,
        "steam_build": "1794536281", "cef_build": "Chrome/126.0.6478.183",
        "confidence": "verified",
        "notes": "QAM 页签容器；采样为 QAM 关闭态骨架",
    },
)


def _region_slot_default(region):
    """区域槽默认值：secondary/control/emphasis 显式声明继承 body（设计 §5.1）。"""
    return {"latin": None, "cjk": None, "inherit": REGION_DEFAULT_INHERIT.get(region)}


def _norm_region_font_name(value):
    """槽内字体名收敛：非 str / 空串 / 纯空白 → None（未设置 = 继承）。"""
    if not isinstance(value, str):
        return None
    return value if value.strip() else None


def _norm_region_slot(value, region, where, notes):
    """区域槽收敛成 3 键规范形（latin/cjk/inherit）。

    value=None 表示缺省 → 静默补默认（幂等补默认不算「覆盖用户新配置」）；
    其它非 dict 结构视为损坏 → 重建默认槽 + note；inherit 目标不是合法区域 id →
    回退该区域默认继承 + note。未知键（未来字段）丢弃不记 note。
    """
    default_inherit = REGION_DEFAULT_INHERIT.get(region)
    if value is None:
        return {"latin": None, "cjk": None, "inherit": default_inherit}
    if not isinstance(value, dict):
        notes.append(f"region profiles：{where}.{region} 槽不是对象，重建为默认槽")
        return {"latin": None, "cjk": None, "inherit": default_inherit}
    if "inherit" in value:
        inherit = value.get("inherit")
        if inherit is not None and (not isinstance(inherit, str) or inherit not in REGION_IDS):
            notes.append(f"region profiles：{where}.{region} inherit 目标 {inherit!r} 非法，回退默认继承")
            inherit = default_inherit
    else:
        inherit = default_inherit
    return {
        "latin": _norm_region_font_name(value.get("latin")),
        "cjk": _norm_region_font_name(value.get("cjk")),
        "inherit": inherit,
    }


def _region_reject_inherit_cycles(global_slots, notes):
    """全局作用域 inherit 链静态查环（设计 §5.4「禁止循环继承」）。

    页面槽的 inherit 目标一律解析到全局作用域（与设计 §5.2 继承链一致），
    所以环只可能出现在 global 里。按 REGION_IDS 顺序逐起点走链，链回访已见区域
    即环：环上闭合的那个槽回退继承 body（body 槽自环则清除声明，等价链式回退
    全局 body）并记 note，其余槽不动。
    """
    healed = set()
    for start in REGION_IDS:
        if start in healed:
            continue
        chain = []
        visited = set()
        cur = start
        while True:
            slot = global_slots.get(cur) if isinstance(global_slots, dict) else None
            target = slot.get("inherit") if isinstance(slot, dict) else None
            if target not in REGION_IDS:
                break
            if target in visited:
                if cur not in healed:
                    slot["inherit"] = "body" if cur != "body" else None
                    healed.add(cur)
                    # 环描述：已走链 + 闭合点（cur 未入链时补上）+ 回边目标
                    loop_repr = chain + ([cur] if cur not in visited else []) + [target]
                    notes.append(
                        f"region profiles：继承环 {'→'.join(loop_repr)}，global.{cur} 回退继承 body")
                break
            visited.add(cur)
            chain.append(cur)
            cur = target
            if len(visited) >= REGION_INHERIT_MAX_DEPTH:
                break  # 理论不可达（只有 5 个区域），防御性截断


def normalize_region_profiles(state, capability=None, compat_backfill=None):
    """规范化 region profiles / 旧 state 迁移（设计 §8.2/§10 + 修订 2/3 + pre.4
    schema 2 / 方案 B）。纯函数（不写 state；兼容槽回填经出参交调用方落盘）。

    返回 (profiles, notes)：
    - profiles：可直接写入 state["region_profiles"] 的新样式文档；顶层结构损坏时
      为 None（调用方继续用旧配置，不清空 state——设计 §10 迁移失败回滚）；
    - notes：人类可读中文迁移/healing 说明（面板状态卡与日志用，Phase 2 接线）；
    - compat_backfill（pre.4 出参，调用方传可写 dict）：schema 1 文档的
      global.body 显式值回迁面板兼容槽时填 {"family": 名, "family_cjk": 名}——
      仅对应兼容槽为空才回迁；两处都有值以兼容槽为准，body 显式值丢弃并记 note。
      本函数绝不写 state，落盘由调用方负责（_main / _region_profiles_for_write）。

    策略（schema 2 / 常驻化）：
    - global.body 显式槽退役（方案 B）：全局正文底座 = 兼容槽现读合成
      （_compat_body_slot），schema 2 文档不落盘 body 显式值；
    - state["region_profiles"] 已是 dict：
      · 版本 = 2 → 幂等保留：只补默认 / 修继承环；body 槽残留显式值（手工改出）
        → 清空 + note（「不落盘」不变量自愈）；
      · 版本 = 1（或缺标记，按 schema 1 对待）→ 升级迁移：global.body.{latin,cjk}
        显式值回迁兼容槽（经 compat_backfill）→ 清 body 显式槽；heading/secondary/
        control/emphasis 显式值与 pages 全量保留；
      · 绝不覆盖用户新配置（设计 §10 幂等）；
    - 无文档 → 按 §10 表迁移旧键：family/family_cjk 本身就是面板兼容槽（方案 B），
      不再映射进 global.body，仅记说明 note；family_title / family_page_* 映射
      照旧；zone_level 等 1.5.0 档位键照旧忽略（region_mode 常驻化后无档位语义）；
    - schema 版本声称 2 但 region_profiles 缺失/非对象 → (None, notes)：不伪造新
      配置盖掉可能存在的旧配置；
    - 槽级结构坏 → 重建默认槽 + note，保住其余健康配置。

    capability（修订 2）：{family: {"zh": bool, "ja": bool, "ko": bool}}，运行时由
    调用方从 _family_map 取族能力快照传入。仅 family_title 迁移使用：zh/ja/ko 任一
    为真 → 落 global.heading.cjk 槽；全假 → 落 global.heading.latin 槽；缺 capability
    记录（含字体已卸载）→ latin/cjk 两槽同写 + note（宁多勿丢，多余槽位由解析链
    与 Phase 2 的面准备收敛）。
    """
    notes: list[str] = []
    if not isinstance(state, dict):
        return None, ["region profiles 结构损坏：state 不是对象，跳过迁移，继续使用旧配置"]
    doc = state.get("region_profiles")

    # ---- 保留路径：已有新样式文档 → 幂等（schema 2）或升级迁移（schema 1） ----
    if isinstance(doc, dict):
        doc_version = doc.get("region_schema_version")
        if not isinstance(doc_version, int):
            doc_version = state.get("region_schema_version")
        version = doc_version if isinstance(doc_version, int) else None
        if version == REGION_SCHEMA_VERSION:
            pass  # 幂等路径：静默（版本标记齐全时不再产生补记 note）
        elif version == 1:
            notes.append(
                "region profiles 迁移 schema 1→2：global.body 显式槽退役"
                "（方案 B：全局正文底座改由面板兼容槽现读合成，显式值回迁兼容槽）")
        else:
            notes.append(
                "region profiles：region_profiles 缺 schema 版本标记，按 schema 1 对待保留升级，"
                f"补记 region_schema_version={REGION_SCHEMA_VERSION}")
        profiles = {
            "region_schema_version": REGION_SCHEMA_VERSION,
            "region_mode": True,  # 常驻化：字段保留 schema 兼容，恒 true
            "global": {},
            "pages": {},
        }
        for key, value in doc.items():
            # 未知顶层键原样保留（不销毁用户/未来 schema 的数据）
            if key not in ("region_schema_version", "region_mode", "global", "pages"):
                profiles[key] = value
        g = doc.get("global")
        if not isinstance(g, dict):
            if g is not None:
                notes.append(f"region profiles：global 不是对象（{type(g).__name__}），重建默认全局区域")
            g = {}
        for region in REGION_IDS:
            profiles["global"][region] = _norm_region_slot(g.get(region), region, "global", notes)
        for key, value in g.items():
            if key not in REGION_IDS:
                profiles["global"][key] = value  # 未知区域键保留（前向兼容）
        p = doc.get("pages")
        if not isinstance(p, dict):
            if p is not None:
                notes.append(f"region profiles：pages 不是对象（{type(p).__name__}），重建默认页面表")
            p = {}
        for page in REGION_PAGES:
            entry = p.get(page)
            if entry is None:
                profiles["pages"][page] = {}
                continue
            if not isinstance(entry, dict):
                notes.append(f"region profiles：pages.{page} 不是对象，重建为无页面覆盖")
                profiles["pages"][page] = {}
                continue
            page_out = {}
            for region in REGION_IDS:
                if region in entry:
                    page_out[region] = _norm_region_slot(entry.get(region), region, f"pages.{page}", notes)
            for key, value in entry.items():
                if key not in REGION_IDS:
                    page_out[key] = value  # 未知区域键保留
            profiles["pages"][page] = page_out
        for key, value in p.items():
            if key not in REGION_PAGES:
                profiles["pages"][key] = value  # 未知页面保留（前向兼容）
        _region_reject_inherit_cycles(profiles["global"], notes)
        # ---- global.body 显式槽退役（方案 B / schema 2）----
        body_slot = profiles["global"]["body"]
        had_body = body_slot.get("latin") is not None or body_slot.get("cjk") is not None
        if version == REGION_SCHEMA_VERSION:
            # pre.5 body 解锁：schema 2 的 global.body 显式槽恢复落盘（合法声明）。
            # 原「body 残留显式值自愈清空」逻辑删除——该值现在是用户在浏览器里
            # 写的正当声明，清掉就是静默丢配置。
            pass
        elif had_body:
            # schema 1（或缺标记）→ 升级迁移：body 显式值回迁兼容槽
            backfilled_cjk = False
            for script, slot_key in (("latin", "family"), ("cjk", "family_cjk")):
                value = body_slot.get(script)
                if value is None:
                    continue
                current = _norm_region_font_name(state.get(slot_key))
                if current is None:
                    if isinstance(compat_backfill, dict):
                        compat_backfill[slot_key] = value
                        notes.append(
                            f"region profiles 迁移 schema 1→2：global.body.{script} {value!r}"
                            f" → 兼容槽 {slot_key}（原为空，回迁）")
                        backfilled_cjk = backfilled_cjk or script == "cjk"
                    else:
                        notes.append(
                            f"region profiles 迁移 schema 1→2：global.body.{script} {value!r}"
                            f" 需回迁兼容槽 {slot_key}（原为空），调用方未提供回迁出参，"
                            "body 显式值仍按 schema 2 清除")
                else:
                    notes.append(
                        f"region profiles 迁移 schema 1→2：global.body.{script} {value!r}"
                        f" 与兼容槽 {slot_key} {current!r} 并存，以兼容槽为准，body 显式值丢弃")
                    backfilled_cjk = backfilled_cjk or script == "cjk"
            if backfilled_cjk and not bool(state.get("cjk_split")):
                notes.append(
                    "region profiles 迁移 schema 1→2：cjk_split 关闭时中文兼容槽不参与 body 底座"
                    "（1.4.x 单槽语义：state.family 全量 face 服务全部），如需分槽请开启「按语言注入」")
        # pre.5 body 解锁：schema 2 幂等路径保留 body 显式值（合法声明）。
        # 清空动作只属于 schema 1→2 迁移分支（显式值已回迁兼容槽）。
        if version != REGION_SCHEMA_VERSION and had_body:
            body_slot["latin"] = None
            body_slot["cjk"] = None
        return profiles, notes

    # ---- 结构坏：schema 声称 2 但文档缺失/坏 → 失败返回，调用方继续用旧配置 ----
    if state.get("region_schema_version") == REGION_SCHEMA_VERSION:
        return None, [
            f"region profiles 结构损坏：region_schema_version={REGION_SCHEMA_VERSION}"
            f" 但 region_profiles 缺失或不是对象（{type(doc).__name__}），继续使用旧配置"]

    # ---- 迁移路径：按设计 §10 表映射旧键，region_schema_version 置 2 ----
    if doc is not None:
        notes.append(f"region profiles：忽略非法 region_profiles（{type(doc).__name__}），按旧键迁移重建")
    profiles = {
        "region_schema_version": REGION_SCHEMA_VERSION,
        "region_mode": True,  # 常驻化：字段保留 schema 兼容，恒 true
        "global": {region: _region_slot_default(region) for region in REGION_IDS},
        "pages": {page: {} for page in REGION_PAGES},
    }
    # 方案 B（pre.4）：family / family_cjk 本身就是面板兼容槽，全局 body 底座每次
    # prepare 现读合成（_compat_body_slot），不再映射进 global.body 显式槽
    # （schema 2 下该槽不落盘）。
    family = _norm_region_font_name(state.get("family"))
    if family is not None:
        notes.append(f"region profiles 迁移：family {family!r} 保留为面板兼容槽"
                     "（全局 body.latin 现读合成）")
    family_cjk = _norm_region_font_name(state.get("family_cjk"))
    if family_cjk is not None:
        notes.append(f"region profiles 迁移：family_cjk {family_cjk!r} 保留为面板兼容槽"
                     "（全局 body.cjk 现读合成；cjk_split 关时不参与）")
    # §10 + 修订 2：family_title → global.heading，按字体能力归类落槽
    family_title = _norm_region_font_name(state.get("family_title"))
    if family_title is not None:
        cap = capability.get(family_title) if isinstance(capability, dict) else None
        if not isinstance(cap, dict):
            profiles["global"]["heading"]["latin"] = family_title
            profiles["global"]["heading"]["cjk"] = family_title
            notes.append(f"region profiles 迁移：family_title {family_title!r} 缺 capability 记录，global.heading latin/cjk 两槽同写")
        elif cap.get("zh") or cap.get("ja") or cap.get("ko"):
            profiles["global"]["heading"]["cjk"] = family_title
            notes.append(f"region profiles 迁移：family_title {family_title!r}（zh/ja/ko 能力）→ global.heading.cjk")
        else:
            profiles["global"]["heading"]["latin"] = family_title
            notes.append(f"region profiles 迁移：family_title {family_title!r}（无 CJK 能力）→ global.heading.latin")
    # §10：family_page_main/menu/qam → pages.X.body。旧页面覆盖是「整对西文/CJK
    # 正文槽替换」，故 latin/cjk 同写才忠实；只落 body（页面级 body 覆盖在
    # schema 2 仍是显式槽，方案 B 只退役全局 body），绝不复制到该页其它区域
    # （设计 §10 注意事项）。toast 无旧键，保持无覆盖（继承全局）。
    for page in ("main", "menu", "qam"):
        page_font = _norm_region_font_name(state.get(f"family_page_{page}"))
        if page_font is not None:
            body_slot = profiles["pages"][page].setdefault("body", _region_slot_default("body"))
            body_slot["latin"] = page_font
            body_slot["cjk"] = page_font
            notes.append(
                f"region profiles 迁移：family_page_{page} {page_font!r} → pages.{page}.body"
                f" latin/cjk（整对正文槽语义，仅 body）")
    # zone_level 等 1.5.0 档位残留键照旧忽略：region_mode 常驻化后无档位语义
    # （不映射、不记 note；键本身由调用方保留，本函数不删）。
    return profiles, notes


def _resolve_global_region_font(region, global_slots, notes=None, _depth=0):
    """全局作用域单区域解析：全局槽 → inherit（全局）→ 全局 body → Steam 原生。

    返回 (latin, cjk)；None = 该子槽无显式字体（Steam 原生）。inherit 目标按全局
    作用域解析（与设计 §5.2「继承全局 X」一致，不串页面覆盖）；环/超深 → 全局
    body 兜底 + note。终级兜底只取全局 body 槽的显式值，不递归 body 自身的
    inherit 声明，保证链必然终止。
    """
    slot = global_slots.get(region) if isinstance(global_slots, dict) else None
    slot = slot if isinstance(slot, dict) else {}
    latin = _norm_region_font_name(slot.get("latin"))
    cjk = _norm_region_font_name(slot.get("cjk"))
    inherit = slot.get("inherit")
    if inherit not in REGION_IDS:  # None / 非法值（normalize 已回退，这里防御）
        inherit = None
    if (latin is None or cjk is None) and inherit is not None:
        t_latin = t_cjk = None
        if inherit == region or _depth >= REGION_INHERIT_MAX_DEPTH:
            if notes is not None:
                notes.append(
                    f"region profiles：global.{region} 继承环/达到深度上限（疑似环），按全局 body 兜底")
        else:
            t_latin, t_cjk = _resolve_global_region_font(inherit, global_slots, notes, _depth + 1)
        if latin is None:
            latin = t_latin
        if cjk is None:
            cjk = t_cjk
    if region != "body" and (latin is None or cjk is None):
        body_slot = global_slots.get("body") if isinstance(global_slots, dict) else None
        body_slot = body_slot if isinstance(body_slot, dict) else {}
        if latin is None:
            latin = _norm_region_font_name(body_slot.get("latin"))
        if cjk is None:
            cjk = _norm_region_font_name(body_slot.get("cjk"))
    return latin, cjk


def resolve_region_font(region, page_profile, global_profiles, notes=None, _depth=0):
    """单区域最终字体：页面区域 → 全局同区域 → inherit（全局作用域）→ 全局 body
    → Steam 原生。返回 (latin, cjk)，None = 整条链都无显式字体（Steam 原生）。

    page_profile：该页 {region: 槽}（None/结构坏 = 无页面覆盖）；
    global_profiles：全局 {region: 槽}。latin/cjk 两个子槽独立取「第一个非 None」。
    inherit 声明取值顺序：页面槽 → 全局槽 → 区域默认（REGION_DEFAULT_INHERIT）；
    页面槽 inherit 指向自身 = 「跟随全局同区域」，交还全局解析（不是环）。
    修订 1 的 heading 字重降级路由（_title_weight_ranges_160）在 Phase 2 于本函数
    结果之上接线，本函数不感知字重。
    """
    page_slot = page_profile.get(region) if isinstance(page_profile, dict) else None
    page_slot = page_slot if isinstance(page_slot, dict) else {}
    global_slot = global_profiles.get(region) if isinstance(global_profiles, dict) else None
    global_slot = global_slot if isinstance(global_slot, dict) else {}
    latin = _norm_region_font_name(page_slot.get("latin"))
    if latin is None:
        latin = _norm_region_font_name(global_slot.get("latin"))
    cjk = _norm_region_font_name(page_slot.get("cjk"))
    if cjk is None:
        cjk = _norm_region_font_name(global_slot.get("cjk"))
    inherit = page_slot.get("inherit")
    source_is_page = inherit is not None
    if inherit is None:
        inherit = global_slot.get("inherit")
    if inherit is None:
        inherit = REGION_DEFAULT_INHERIT.get(region)
    if (latin is None or cjk is None) and inherit in REGION_IDS:
        t_latin = t_cjk = None
        if source_is_page and inherit == region:
            # 页面槽「inherit 自身」= 跟随全局同区域：显式值已在上面合并，补走全局链
            t_latin, t_cjk = _resolve_global_region_font(region, global_profiles, notes, _depth + 1)
        elif inherit == region:
            # 全局槽自环（normalize 会 heal，这里运行时防御）：按全局 body 兜底
            if notes is not None:
                notes.append(f"region profiles：global.{region} inherit 自环，按全局 body 兜底")
        elif _depth >= REGION_INHERIT_MAX_DEPTH:
            if notes is not None:
                notes.append(
                    f"region profiles：{region} 继承目标 {inherit} 解析达到深度上限"
                    f" {REGION_INHERIT_MAX_DEPTH}（疑似环），按全局 body 兜底")
        else:
            t_latin, t_cjk = _resolve_global_region_font(inherit, global_profiles, notes, _depth + 1)
        if latin is None:
            latin = t_latin
        if cjk is None:
            cjk = t_cjk
    # 终级兜底：全局 body 显式值 → Steam 原生（None 返回给上层）
    if region != "body" and (latin is None or cjk is None):
        body_slot = global_profiles.get("body") if isinstance(global_profiles, dict) else None
        body_slot = body_slot if isinstance(body_slot, dict) else {}
        if latin is None:
            latin = _norm_region_font_name(body_slot.get("latin"))
        if cjk is None:
            cjk = _norm_region_font_name(body_slot.get("cjk"))
    return latin, cjk


def resolve_page_profile(page, profiles):
    """整页解析：({region: {"latin", "cjk"}}, notes)，None = Steam 原生。

    继承链：页面区域 → 全局同区域 → inherit（全局作用域）→ 全局 body → Steam 原生。
    profiles 结构坏（非 dict / global / pages 非 dict）按空配置解析 + note，绝不抛
    异常——Phase 2 的 CSS 合成在无区域显式字体时自然退化为全局基础字体。
    """
    notes: list[str] = []
    resolved = {region: {"latin": None, "cjk": None} for region in REGION_IDS}
    if not isinstance(profiles, dict):
        notes.append("region profiles 不是对象：按空配置解析（全部回退 Steam 原生）")
        return resolved, notes
    global_slots = profiles.get("global")
    if not isinstance(global_slots, dict):
        if global_slots is None:
            notes.append("region profiles 缺 global 区域表：按空全局解析")
        else:
            notes.append(f"region profiles：global 不是对象（{type(global_slots).__name__}），按空全局解析")
        global_slots = {}
    pages = profiles.get("pages")
    if not isinstance(pages, dict):
        if pages is not None:
            notes.append(f"region profiles：pages 不是对象（{type(pages).__name__}），按无页面覆盖解析")
        pages = {}
    page_profile = pages.get(page)
    if page not in REGION_PAGES:
        # 第一版页面是闭集：范围外的页面不采纳覆盖（数据仍由 normalize 保留，前向兼容）
        notes.append(f"region profiles：页面 {page!r} 不在第一版页面范围 {REGION_PAGES}，按无覆盖解析")
        page_profile = {}
    elif page_profile is None:
        page_profile = {}
    elif not isinstance(page_profile, dict):
        notes.append(f"region profiles：pages.{page} 不是对象，按无页面覆盖解析")
        page_profile = {}
    for region in REGION_IDS:
        latin, cjk = resolve_region_font(region, page_profile, global_slots, notes)
        resolved[region] = {"latin": latin, "cjk": cjk}
    return resolved, notes


def resolve_selector_rules(page, resolved, registry=SELECTOR_REGISTRY_V1,
                           selectors_version=SELECTOR_REGISTRY_VERSION):
    """selector registry → 该页规则清单 [(region, selector, priority_index)]（修订 4）。

    - 只收 confidence=="verified" 且 page 匹配的条目；registry/version 缺省为代码内
      常量（p0-verified-1 已按修订 4 回填实测条目）；
    - built-in registry（同一常量对象）与 selectors_version 不匹配 → 返回 []
      （版本化防陈旧映射）；自定义 registry（测试 / 未来注入）不做版本比对；
    - resolved 里该区域 latin/cjk 均为 None（Steam 原生）→ 不生成规则（无字体可套）；
    - body 区域条目跳过（Phase 2 验收裁决）：基线规则
      （html body,html body * → var(--dfp-font-body)）已覆盖 body 区域，生成
      `html body body,…` 属模板冗余；registry 条目保留作文档与
      check_region_mapping 验证用；
    - 同一 selector 命中多区域 → 按 REGION_PRIORITY 去重（前优先）；
    - 输出按 priority_index 升序（同 index 按 selector 字典序，保证确定性）。
    纯函数：不读 DOM、不访问网络；没有 verified 证据的 selector 永远进不了清单。
    """
    if registry is SELECTOR_REGISTRY_V1 and selectors_version != SELECTOR_REGISTRY_VERSION:
        return []
    if not isinstance(registry, (list, tuple)):
        return []
    resolved = resolved if isinstance(resolved, dict) else {}
    candidates = []
    for entry in registry:
        if not isinstance(entry, dict):
            continue
        if entry.get("confidence") != "verified":
            continue
        if entry.get("page") != page:
            continue
        region = entry.get("region")
        if region not in REGION_IDS:
            continue
        if region == "body":
            # Phase 2 验收裁决：body 由基线规则承担，条目保留作文档/验证用
            continue
        selector = entry.get("selector")
        if not isinstance(selector, str) or not selector.strip():
            continue
        fonts = resolved.get(region)
        latin = cjk = None
        if isinstance(fonts, dict):
            latin = _norm_region_font_name(fonts.get("latin"))
            cjk = _norm_region_font_name(fonts.get("cjk"))
        elif isinstance(fonts, tuple) and len(fonts) == 2:
            latin = _norm_region_font_name(fonts[0])
            cjk = _norm_region_font_name(fonts[1])
        if latin is None and cjk is None:
            continue  # 该区域最终无显式字体：规则只会复述 body/原生，不生成
        candidates.append((region, selector, REGION_PRIORITY.index(region)))
    best: dict = {}
    for region, selector, index in candidates:
        prev = best.get(selector)
        if prev is None or index < prev[1]:
            best[selector] = (region, index)
    rules = [(region, selector, index) for selector, (region, index) in best.items()]
    rules.sort(key=lambda item: (item[2], item[1]))
    return rules


def _title_weight_ranges_160(tiers, picked_faces):
    """heading 字重降级路由的区间切分（修订 1，Phase 2 接线使用）。

    来源标注：archive 分支 v1.5.0-pre.3（31ef69c）`_title_weight_ranges` 的同语义
    重实现，按 1.6.0 Region Profiles 语义改名；不移植 zone/tier 档位代码，本函数
    仅作为 heading 区域在 selector 证据不足时的字重路由兜底。
    语义（与 archive 一致）：tiers=(lo, hi)，computed font-weight 落在 [lo, hi] 的
    元素吃 heading 字体；picked_faces 为 (reg, med, bold) 三元组（_pick_faces 顺序，
    None 槽位过滤）。落在 [lo, hi] 的 face 参与切分：face i 覆盖
    [max(lo, w_i), 下一 face 权重 - 1]，末 face 覆盖到 hi，空段丢弃，区间互不重叠；
    全部 face 在区间外时取 |w - lo| 最小者覆盖整段（路由不落空兜底）。
    返回 [(face, "lo hi"), ...]；picked_faces 空 / 全 None → []。
    """
    lo, hi = tiers
    faces = [f for f in picked_faces if f is not None]
    if not faces:
        return []
    in_range = [f for f in faces if lo <= f["weight"] <= hi]
    if not in_range:
        near = min(faces, key=lambda f: abs(f["weight"] - lo))
        return [(near, f"{lo} {hi}")]
    out = []
    for i, face in enumerate(in_range):
        start = max(lo, face["weight"])
        end = in_range[i + 1]["weight"] - 1 if i + 1 < len(in_range) else hi
        if start <= end:
            out.append((face, f"{start} {end}"))
    return out


def region_cache_keep(profiles_resolved_count, base=CACHE_KEEP_FILES):
    """区域模式的缓存文件数下限（修订 6 的文件数部分；总量 MiB 上限 Phase 2 接）。

    resolved profile 数（有显式字体的 page × region 槽位）每多一个就多一组
    latin/cjk face 产物（至多各 3 字重 + 剔字产物），按 +4 估余量；
    返回 max(base, resolved_count + 4)。非法入参（非数字/负数）按 0 处理。
    """
    try:
        count = int(profiles_resolved_count)
    except (TypeError, ValueError):
        count = 0
    if count < 0:
        count = 0
    try:
        base_n = int(base)
    except (TypeError, ValueError):
        base_n = CACHE_KEEP_FILES
    return max(base_n, count + 4)


# --------------------------------------------------------------------------- #
# Region Profiles：区域模式运行时（Phase 2：字体准备 + CSS 合成 + 接线原语）
# --------------------------------------------------------------------------- #
# 设计依据：task_plan_v160_region_20261120.md §6/§7.3/§8 + 修订 1/3/4/6/7。
# 边界（pre.4 常驻化）：区域路径是唯一运行时路径——兼容 CSS 构建器
# （Plugin._build_css / _prepare_extract / _prepare_cjk_only）休眠保留、不再被
# 运行时调用；区域 CSS 由 build_region_css 独立合成，与休眠的兼容 CSS 绝不同时
# 叠加（设计 §6.4 / §13 末条）。全局 body 底座 = 面板兼容槽现读合成（方案 B）。
# 本分区纯函数对入参只读、绝不原地修改；区域级失败一律降级 + note（修订 1/6/7），
# 不抛异常打断整次准备。

# heading 字重降级区间（修订 1）：heading 无 verified selector 规则时，heading 的
# faces 按 [lo, hi] 以字重区间描述符追加注册到正文内部族（同 1.5.0 档 1 机制，
# 区间切分见 _title_weight_ranges_160；payload 以 heading_fallback 标记显式提示，
# 禁止静默失效）。
TITLE_WEIGHT_TIERS = (700, 900)

# 区域模式回退链尾（§6.2「链尾 = 既有 fallback 词表」）：Motiva Sans 保留 Steam 自带
# 的 PUA 图标字形，emoji 与通用回退与 _fallback_families 的分槽口径一致。
REGION_FALLBACK_CHAIN = (STEAM_UI_FONT,) + tuple(EMOJI_FALLBACK) + ("system-ui", "sans-serif")

# 区域内部族命名（@font-face 真绑定，不依赖按名系统字体解析）：DFP-<区域>-<脚本>；
# 正文族 = DFP-Body-Latin / DFP-Body-CJK（§6.2 形态示例同名）。
REGION_FAMILY_TAGS = {
    "heading": "Heading", "body": "Body", "secondary": "Secondary",
    "control": "Control", "emphasis": "Emphasis",
}
REGION_SCRIPT_TAGS = {"latin": "Latin", "cjk": "CJK"}

# check_region_mapping 的只读结果缓存：按 (steam_build, SELECTOR_REGISTRY_VERSION,
# page) 命中（设计 §7.3：不要反复查询所有 selector）。
_REGION_MAP_CACHE = {"key": None, "data": None}


def _region_internal_family(region, script):
    """区域内部族名：DFP-<区域>-<脚本>。"""
    return f"DFP-{REGION_FAMILY_TAGS[region]}-{REGION_SCRIPT_TAGS[script]}"


def _compat_body_slot(state):
    """全局 body 底座现读合成（pre.4 方案 B：全局 body = 面板兼容槽）。

    1.4.23 选面语义保真（生效值链：页面显式覆盖 > 全局区域显式声明 > 全局 body =
    兼容槽 > Steam 原生）：
    - cjk_split 关（1.4.x 单槽模式）：latin = cjk = state.family，latin_full=True
      （全量 face、不剔字——1.4.x 单槽一字体服务全部；family_cjk 视为未设，
      与 1.4.23 单槽路径不读它一致）；
    - cjk_split 开：latin = state.family（latin_full=False → 剔字 face），
      cjk = state.family_cjk（未设 → body.cjk 未设）；
    - family 未设 + family_cjk 设（split 开）= 1.4.23「西文槽为空只注入中日韩」
      的等价物（区域模式：latin 无规则面，CJK 由 body.cjk 承载）；
    - 全空配置 = 双槽未设 = Steam 原生退化。
    纯函数只读 state；返回 {"latin", "cjk", "inherit", "latin_full"}。
    region_mode state 键已退役（pre.4 常驻化）：不读不删。"""
    state = state if isinstance(state, dict) else {}
    split_on = bool(state.get("cjk_split"))
    family = _norm_region_font_name(state.get("family"))
    family_cjk = _norm_region_font_name(state.get("family_cjk"))
    if not split_on:
        return {"latin": family, "cjk": family, "inherit": None, "latin_full": True}
    return {"latin": family, "cjk": family_cjk, "inherit": None, "latin_full": False}


def _region_has_declarations(state):
    """state 是否含任何区域显式声明（global 5 区域或 4 页覆盖的 latin/cjk 槽
    任一非 None）。启动短路判据用；兼容槽由调用方单独判（family）。"""
    doc = state.get("region_profiles")
    if not isinstance(doc, dict):
        return False
    g = doc.get("global")
    if isinstance(g, dict):
        for slot in g.values():
            if isinstance(slot, dict) and (slot.get("latin") is not None
                                           or slot.get("cjk") is not None):
                return True
    pages = doc.get("pages")
    if isinstance(pages, dict):
        for scope in pages.values():
            if not isinstance(scope, dict):
                continue
            for slot in scope.values():
                if isinstance(slot, dict) and (slot.get("latin") is not None
                                               or slot.get("cjk") is not None):
                    return True
    return False


def _profiles_with_compat_body(state, profiles=None, suppress_explicit=True):
    """region profiles 的 resolve 输入视图（pre.4 方案 B + 增补范围 F1 压制式）。

    global.body 槽替换为兼容槽现读合成（_compat_body_slot）；suppress_explicit=
    True（缺省，resolve 视图）再做 F1 per-script 压制：对 s ∈ {latin, cjk}，底座
    base[s] 非空（split 关：latin 与 cjk 底座均为 family 单槽双脚本；split 开：
    latin = family、cjk = family_cjk）→ 视图中剥离该脚本的全部显式槽——全局
    heading/secondary/control/emphasis 的 [s] 槽 + 4 页覆盖各区域（含页面级 body
    覆盖）的 [s] 槽——该脚本全域 = 底座字体；base[s] 空 → 该脚本显式声明照常生效
    （页 > 全局 > 底座(空) > Steam 原生），global.body[s] = 空。body 区域本身即
    底座载体，其槽在 resolve 视图恒为合成底座（pre.5 body 解锁后显式声明与合成
    值并存：resolve 读合成值 = 压制语义；展示视图读显式值 = 声明可见）。

    suppress_explicit=False（展示视图）：声明槽原样保留；global body 走 pre.5
    展示规则（显式值优先，无显式值回落合成底座）——/config/api/state 的 declared
    与 payload region 块取这一档：显式值保留可见，前端（F3「被面板覆盖」badge /
    F4 压制计数）据「声明值 × family/family_cjk/cjk_split」自行推导压制态，无需
    新增 payload 键。

    压制纯在 resolve 视图层：显式声明保留在 state 绝不销毁（底座清空即复活）。
    浅拷贝注入，绝不修改入参、绝不回写 state——global.body 显式槽在 schema 2
    不落盘，合成只发生在每次 resolve 前。profiles 缺失/损坏时按
    {"global": {body: 合成槽}} 兜底：面板兼容槽字体在任何文档状态下都参与
    body 底座（页面覆盖/显式区域声明经既有继承链消费它）。"""
    source = profiles if isinstance(profiles, dict) else {}
    out = dict(source)
    g = out.get("global")
    g = dict(g) if isinstance(g, dict) else {}
    out["global"] = g
    synth = _compat_body_slot(state)
    if not suppress_explicit:
        # pre.5 展示视图 body 规则（2026-11-24 二次修正）：declared 只显示用户
        # 真实显式值，**不再回落底座**。旧回落规则让 body 卡在无声明时假装
        # 「声明 = 底座」，badge 判定（declared 非空 + 底座非空）随之误挂
        # 「被面板覆盖」（用户实测：清空注入后面板选字，正文卡无声明却挂
        # 覆盖徽章）。如实语义：无显式值 → declared = None（「未设置」），
        # 生效值仍走 resolve 视图（底座/继承链），声明与生效各说各话。
        body = g.get("body")
        g["body"] = dict(body) if isinstance(body, dict) else {
            "latin": None, "cjk": None, "inherit": None}
        return out
    # resolve 视图 body 合成（pre.5 修正：per-script）：
    # - 底座该脚本非空 → body 该脚本生效 = 底座（压制 body 显式声明，F1 语义）；
    # - 底座该脚本空（清空字体注入/使编辑器设置生效后）→ body 该脚本显式声明
    #   复活生效（五区域一视同仁；此前无条件整体覆盖，底座空时把编辑器写的
    #   body 字体也覆盖没了——用户实测「使编辑器设置生效后正文不生效」根因）。
    # 页面级 body 覆盖仍由下方剥离循环按底座空否处理。
    body_slot = g.get("body")
    body_view = dict(body_slot) if isinstance(body_slot, dict) else {
        "latin": None, "cjk": None, "inherit": None}
    for _script in ("latin", "cjk"):
        if synth.get(_script):
            body_view[_script] = synth[_script]
    g["body"] = body_view
    # ---- F1 压制（per-script）：底座该脚本非空 → 剥离该脚本全部显式槽 ----
    pages = out.get("pages")
    pages = dict(pages) if isinstance(pages, dict) else {}
    out["pages"] = pages
    for script in ("latin", "cjk"):
        if not synth.get(script):
            continue  # 底座该脚本为空：该脚本显式声明照常生效（不剥离）
        for region in REGION_IDS:
            if region == "body":
                continue  # body = 合成底座载体（见上），不剥
            slot = g.get(region)
            if isinstance(slot, dict) and slot.get(script) is not None:
                slot = dict(slot)  # 视图内置 None；入参槽原样（声明绝不销毁）
                slot[script] = None
                g[region] = slot
        for page in REGION_PAGES:  # 4 页覆盖各区域（含页面级 body 覆盖）
            scope = pages.get(page)
            if not isinstance(scope, dict):
                continue
            scope = dict(scope)  # 页内未知前向兼容键随浅拷贝原样保留
            stripped = False
            for region in REGION_IDS:
                slot = scope.get(region)
                if isinstance(slot, dict) and slot.get(script) is not None:
                    slot = dict(slot)
                    slot[script] = None
                    scope[region] = slot
                    stripped = True
            if stripped:
                pages[page] = scope
    return out


def _region_capability(families):
    """修订 2 的 capability 快照：{family: {"zh": bool, "ja": bool, "ko": bool}}。

    运行时由 _family_map 取族能力快照传入 normalize_region_profiles
    （仅 family_title 迁移落槽归类使用）。对入参只读。"""
    cap = {}
    for name, entry in (families or {}).items():
        if isinstance(entry, dict):
            cap[name] = {
                "zh": bool(entry.get("zh")),
                "ja": bool(entry.get("ja")),
                "ko": bool(entry.get("ko")),
            }
    return cap


def _region_profiles_for_write(state, families):
    """RPC 写路径取可写的 region profiles 文档。

    已有 dict 原样返回；缺失/损坏时先 normalize 重建并补齐 state 的影子键
    （region_profiles / region_schema_version），schema 1→2 迁移产生的兼容槽回填
    一并写入 state（方案 B：body 显式值 → family/family_cjk）；重建失败返回
    None（调用方拒绝写入、保持旧配置——设计 §10 迁移失败回滚）。"""
    doc = state.get("region_profiles") if isinstance(state, dict) else None
    if isinstance(doc, dict):
        return doc
    backfill = {}
    profiles, _notes = normalize_region_profiles(state, capability=_region_capability(families),
                                                 compat_backfill=backfill)
    if profiles is None or not isinstance(state, dict):
        return None
    if backfill:
        state.update(backfill)
    state["region_profiles"] = profiles
    state["region_schema_version"] = REGION_SCHEMA_VERSION
    return profiles


def _region_stack_name(name):
    """区域栈名字渲染（§6.2 形态）：多词名加引号（"Motiva Sans"/"Noto Color Emoji"），
    单词名与通用关键字不加引号（Twemoji / system-ui / sans-serif）。"""
    if " " in name and name not in ("system-ui", "sans-serif", "serif", "monospace"):
        return f'"{name}"'
    return name


def _region_cache_names(state, families):
    """区域模式的缓存保护名反推（修订 6，零抽取）。

    由 region_profiles 解析 4 页 resolved，每个显式字体槽按 _pick_faces/_cache_key
    反推产物键名：latin 槽含剔字变体 {key}.latin{掩码版本}.*（与 prepare_region_faces
    的实际产物口径一致）；cjk 槽只推全量对。同一 (family, script) 只推一次；
    字体已卸载自然跳过。只做键名拼装，不抽取、不落盘。"""
    profiles = state.get("region_profiles") if isinstance(state, dict) else None
    if not isinstance(profiles, dict):
        return []
    names = []
    seen = set()
    for page in REGION_PAGES:
        resolved, _notes = resolve_page_profile(page, profiles)
        for region in REGION_IDS:
            slot = resolved.get(region) if isinstance(resolved, dict) else None
            slot = slot if isinstance(slot, dict) else {}
            for script in ("latin", "cjk"):
                family = slot.get(script)
                if not family or (family, script) in seen:
                    continue
                seen.add((family, script))
                entry = families.get(family) if families else None
                if entry is None:
                    continue
                reg, med, bold = _pick_faces(entry, prefer_zh=(script == "cjk"))
                for face in (reg, med, bold):
                    if face is None:
                        continue
                    key = _cache_key(face)
                    names.append(os.path.join(CACHE_DIR, f"{key}.ttf"))
                    names.append(os.path.join(CACHE_DIR, f"{key}.woff2"))
                    if script == "latin":
                        variant = _strip_variant()
                        names.append(os.path.join(CACHE_DIR, f"{key}{variant}.ttf"))
                        names.append(os.path.join(CACHE_DIR, f"{key}{variant}.woff2"))
    return names


def prepare_region_faces(resolved, families, server=None, body_latin_full=False):
    """区域字体准备（设计 §8.2 prepare_region_faces + 修订 6/7 + pre.4 方案 B）。

    对 resolved 每区域每脚本：_pick_faces（prefer_zh 语义按脚本：latin False /
    cjk True，与分槽口径一致）→ latin 槽一律 _ensure_latin_file（剔字掩码语义
    不变）/ cjk 槽 _ensure_font_file → FontServer 注册 → (url, mime, weight) 三元组。

    body_latin_full（pre.4 方案 B）：真时全局 body 的 latin 槽按 1.4.x 单槽语义
    准备——_ensure_font_file 全量 face（不剔字）+ prefer_zh=True 选面（与
    _compat_body_slot 的 cjk_split 关语义配对，复现 1.4.23 单槽路径）；区域显式槽
    （heading/secondary/control/emphasis）不受影响，修订 7 剔字通路照旧。

    返回 {"resolved", "paths", "strip"}：
    - resolved：入参的同构拷贝 + 每区域槽追加（入参绝不原地修改）：
        "faces":    {"latin": [(url, mime, weight), ...] | None, "cjk": ...}
        "families": {"latin": 内部族名 | None, "cjk": ...}
        "picked":   {"latin": (reg, med, bold), "cjk": ...}   # 字重降级切区间用
        "notes":    [str, ...]                                 # 该槽准备/降级说明
    - paths：本次实际产出/复用的缓存文件路径（供缓存保护）；
    - strip：{"done": bool, "fallback": bool}（剔字记账，面板提示用，绝不静默）。

    降级语义：单区域/单脚本失败（字体已卸载 / 选不到面 / 抽取异常）→ 该槽降级
    继承 body 的已准备产物（body 自身失败则该槽置空 = Steam 原生 + 回退链尾），
    记 note，不抛出、不中断整次准备。body 先准备（其余区域降级要继承它）。
    server 缺省取当前实例的 FontServer（测试可注入桩对象）。"""
    if server is None:
        server = (_LIVE._server if _LIVE is not None else None) or FontServer()
    families = families if isinstance(families, dict) else {}
    source = resolved if isinstance(resolved, dict) else {}
    out = {}
    paths = []
    strip = {"done": False, "fallback": False}

    def prep_one(region, script, name):
        """单槽准备：返回 (triples, family, picked, notes)。失败/缺字体返回空产物 + note。"""
        slot_notes = []
        if name and name not in families:
            slot_notes.append(
                f"region faces：{region}.{script} 字体 {name!r} 不在系统中，该槽降级继承正文")
            name = None
        if not name:
            return None, None, (None, None, None), slot_notes
        try:
            entry = families[name]
            # 方案 B：body 兼容槽底座在 latin_full 时按 1.4.x 单槽口径选面
            # （prefer_zh=True，与 1.4.23 关分槽路径一致）
            full_latin = bool(body_latin_full) and region == "body" and script == "latin"
            reg, med, bold = _pick_faces(entry, prefer_zh=(script == "cjk") or full_latin)
            triples = []
            for face, weight in zip((reg, med, bold), (400, 500, 700)):
                if face is None:
                    continue
                if script == "latin" and not full_latin:
                    # 修订 7：区域西文槽一律走剔字通路（掩码语义不变）；body 兼容槽
                    # 底座 latin_full 时除外（1.4.x 单槽全量 face，方案 B 保真）
                    path, mime, stripped, failed = _ensure_latin_file(face)
                    if stripped:
                        strip["done"] = True
                    if failed:
                        strip["fallback"] = True
                else:
                    path, mime = _ensure_font_file(face)
                url = server.register(path, mime)
                triples.append((url, mime, weight))
                if _is_cache_file(path):
                    paths.append(path)
        except Exception as exc:
            log(f"区域字体准备失败 {region}.{script}（{name!r}）: {exc}")
            slot_notes.append(
                f"region faces：{region}.{script} 准备失败（{exc}），该槽降级继承正文")
            return None, None, (None, None, None), slot_notes
        family = _region_internal_family(region, script) if triples else None
        return triples, family, (reg, med, bold), slot_notes

    # body 先准备：其余区域失败时降级继承它的产物
    for region in ("body",) + tuple(r for r in REGION_IDS if r != "body"):
        base = source.get(region)
        base = base if isinstance(base, dict) else {}
        slot_out = {
            "latin": _norm_region_font_name(base.get("latin")),
            "cjk": _norm_region_font_name(base.get("cjk")),
            "faces": {"latin": None, "cjk": None},
            "families": {"latin": None, "cjk": None},
            "picked": {"latin": (None, None, None), "cjk": (None, None, None)},
            "notes": [],
        }
        for script in ("latin", "cjk"):
            triples, family, picked, slot_notes = prep_one(region, script, slot_out[script])
            slot_out["notes"].extend(slot_notes)
            if triples:
                slot_out["faces"][script] = triples
                slot_out["families"][script] = family
                slot_out["picked"][script] = picked
            elif region != "body":
                # 降级继承正文（body 已先准备）：产物整槽搬过来
                body_slot = out["body"]
                slot_out["faces"][script] = body_slot["faces"][script]
                slot_out["families"][script] = body_slot["families"][script]
                slot_out["picked"][script] = body_slot["picked"][script]
        out[region] = slot_out
    return {"resolved": out, "paths": paths, "strip": strip}


def build_region_css(page, resolved, registry=SELECTOR_REGISTRY_V1, chain_base=None,
                     synth_none=False):
    """区域模式 CSS 合成（设计 §6.2/§8.2，Phase 2 区域模式唯一入口）。纯函数。

    返回 (css, info)：css = 该页最终注入文本；info = {"heading_fallback": bool,
    "notes": [...]}（payload 的 heading_fallback 与诊断日志取这里）。

    结构（顺序固定）：
      1) @font-face：正文族 400/500/700 + 各区域自有产物（按引用集合去重）；
         heading 降级（修订 1）：heading 无 verified 规则时，heading 自有 faces 按
         _title_weight_ranges_160(TITLE_WEIGHT_TIERS, picked) 以字重区间描述符追加
         注册到正文内部族——CSS 本身零额外规则，标记走 info["heading_fallback"]；
      2) :root 五个 --dfp-font-* 变量（§6.2 形态；与正文同栈的区域 = var(--dfp-font-body)；
         链尾 = chain_base 或 REGION_FALLBACK_CHAIN，多词名加引号、单词名/通用关键字不加）；
      3) body 基线规则 html body,html body *{font-family:var(--dfp-font-body)!important;}
         （区域模式内唯一全局规则，替代旧固定族规则——不叠加，§6.4/§13 末条）；
      4) verified selector 规则 html body <sel>,html body <sel> *{...var(--dfp-font-<region>)...}
         （组件根 + 后代；规则清单经 resolve_selector_rules 按 REGION_PRIORITY 去重，
         body 区域条目不生成规则——基线已覆盖）。

    synth_none（Phase 2 验收裁决，与兼容模式行为对齐）：真时基线规则与全部区域
    规则追加 font-synthesis-weight:none!important; 子句（禁用假加粗；缺省 False）。

    去重口径：某区域某脚本的 faces 与正文同脚本完全一致（继承/降级所致）→ 该槽
    引用正文族、不重复 emit @font-face；heading 在降级态整族挂正文族。
    resolved 里 latin/cjk/faces/families/picked 由 prepare_region_faces 供给；
    缺 faces 的裸 resolved（纯名字）按无产物解析，CSS 自然退化为基线 + 回退链尾。"""
    chain = tuple(chain_base) if chain_base else REGION_FALLBACK_CHAIN
    resolved = resolved if isinstance(resolved, dict) else {}
    notes = []

    def slot_of(region):
        slot = resolved.get(region)
        return slot if isinstance(slot, dict) else {}

    def faces_of(slot, script):
        faces = slot.get("faces")
        item = faces.get(script) if isinstance(faces, dict) else None
        return list(item) if isinstance(item, list) else []

    def family_of(slot, region, script):
        fams = slot.get("families")
        fam = fams.get(script) if isinstance(fams, dict) else None
        return fam or _region_internal_family(region, script)

    body_slot = slot_of("body")
    body_faces = {s: faces_of(body_slot, s) for s in ("latin", "cjk")}
    body_fams = {
        s: (family_of(body_slot, "body", s) if body_faces[s] else None)
        for s in ("latin", "cjk")
    }

    rules = resolve_selector_rules(page, resolved, registry)
    heading_has_rule = any(r[0] == "heading" for r in rules)

    # ---- heading 降级（修订 1）：自有 faces 按 _title_weight_ranges_160 挂正文族 ----
    range_faces = []  # (family, url, mime, "lo hi")
    heading_fallback = False
    heading_slot = slot_of("heading")
    if not heading_has_rule:
        for script in ("latin", "cjk"):
            own = faces_of(heading_slot, script)
            if not own or own == body_faces[script]:
                continue  # 无自有产物 / 与正文同源：字重降级无事可做
            picked = heading_slot.get("picked")
            live = [f for f in ((picked or {}).get(script) or ()) if f is not None]
            if not live:
                continue
            fam = body_fams[script] or _region_internal_family("body", script)
            added = 0
            for face, rng in _title_weight_ranges_160(TITLE_WEIGHT_TIERS, live):
                idx = next((i for i, f in enumerate(live) if f is face), None)
                if idx is None or idx >= len(own):
                    continue
                url, mime, _w = own[idx]
                range_faces.append((fam, url, mime, rng))
                added += 1
            if added:
                heading_fallback = True
                notes.append(
                    f"heading 无 verified selector 规则：{script} 槽 faces 按字重区间 "
                    f"{TITLE_WEIGHT_TIERS} 挂正文族 {fam}（{added} 条，修订 1 显式降级）")
                if body_fams[script] is None:
                    # 正文族因降级区间行而实际存在：正文变量必须引用它，否则区间行不可达
                    body_fams[script] = fam

    # ---- 每区域每脚本引用的内部族名（自有 vs 正文族） ----
    def script_family_ref(region, slot, script):
        """返回 (族名 | None, 是否自有产物)。降级态 heading 整族挂正文族（不引用自有族）。"""
        if region == "heading" and not heading_has_rule:
            own = None
        else:
            own = faces_of(slot, script)
        if own and own != body_faces[script]:
            return family_of(slot, region, script), True
        if body_fams[script]:
            return body_fams[script], False
        return None, False

    def var_parts(region):
        slot = slot_of(region)
        parts = []
        for script in ("latin", "cjk"):
            fam, _own = script_family_ref(region, slot, script)
            if fam:
                parts.append(f'"{fam}"')
        parts.extend(_region_stack_name(n) for n in chain)
        return parts

    body_parts = var_parts("body")
    var_lines = []
    for region in ("body", "heading", "secondary", "control", "emphasis"):
        parts = var_parts(region)
        value = "var(--dfp-font-body)" if region != "body" and parts == body_parts else ",".join(parts)
        var_lines.append(f"--dfp-font-{region}:{value}")

    # ---- @font-face（按引用集合去重；format 映射与 _build_css 同表） ----
    fmt_of = {
        "font/woff2": "woff2",
        "font/woff": "woff",
        "font/otf": "opentype",
        "font/ttf": "truetype",
    }

    def face_rule(family, url, mime, weight_desc):
        return (
            f"@font-face{{font-family:\"{family}\";font-style:normal;font-weight:{weight_desc};"
            f"font-display:swap;src:url(\"{url}\") format(\"{fmt_of.get(mime, 'truetype')}\");}}"
        )

    lines = []
    emitted = set()
    for script in ("latin", "cjk"):
        if body_faces[script] and body_fams[script] and body_fams[script] not in emitted:
            emitted.add(body_fams[script])
            for url, mime, weight in body_faces[script]:
                lines.append(face_rule(body_fams[script], url, mime, weight))
    for region in ("heading", "secondary", "control", "emphasis"):
        slot = slot_of(region)
        for script in ("latin", "cjk"):
            fam, own = script_family_ref(region, slot, script)
            if fam is None or not own or fam in emitted:
                continue
            emitted.add(fam)
            for url, mime, weight in faces_of(slot, script):
                lines.append(face_rule(fam, url, mime, weight))
    for fam, url, mime, rng in range_faces:
        lines.append(face_rule(fam, url, mime, rng))  # 字重区间描述符（"lo hi"）

    lines.append(":root{" + ";".join(var_lines) + "}")
    # body 基线规则：区域模式内唯一全局规则（替代旧固定族规则——不叠加）；
    # synth_none（裁决 1）：与兼容模式对齐的禁用假加粗子句
    baseline = "html body,html body *{font-family:var(--dfp-font-body)!important;"
    if synth_none:
        baseline += "font-synthesis-weight:none!important;"
    baseline += "}"
    lines.append(baseline)
    for region, selector, _idx in rules:
        # 组件根 + 后代（§6.2）；selector 为 registry 实测原文，不再转义
        rule = (f"html body {selector},html body {selector} *"
                f"{{font-family:var(--dfp-font-{region})!important;")
        if synth_none:
            rule += "font-synthesis-weight:none!important;"
        rule += "}"
        lines.append(rule)
    return "\n".join(lines), {"heading_fallback": heading_fallback, "notes": notes}


def _page_of_tab(tab):
    """tab 名 → 区域页面 key（main/menu/qam/toast）。

    menu/qam 的 tab 永远带动态后缀，按 DYNAMIC_PREFIX 前缀匹配；弹窗按
    TOAST_TAB_PREFIX 前缀归 toast（1.6.0 起弹窗独立成页，设计 §5.2）；主界面候选
    与其余未知 tab 归 main。纯函数，供 _css_for / check_region_mapping 调度。"""
    name = tab or ""
    for key, prefix in DYNAMIC_PREFIX.items():
        if name.startswith(prefix):
            return key
    if name.startswith(TOAST_TAB_PREFIX):
        return "toast"
    return "main"


# --------------------------------------------------------------------------- #
# 插件
# --------------------------------------------------------------------------- #

class Plugin:
    def __init__(self):
        global _LIVE
        _LIVE = self
        self._server = FontServer()
        self._hit = {}  # key -> {"tab":..., "css_id":...}
        self._css = None
        self._css_pages = {}  # page -> CSS（区域模式 4 页全覆盖；兼容模式恒空，_css_for 回落 _css）
        self._family = None
        self._detail = {}
        self._dyn_task = None
        self._uid = read_state().get("uid")
        self._scan_miss_logged = False  # 本次注入周期里是否已经打过「没扫到」，同一事件内只打一条
        self._dead_tabs = set()  # 本注入事件已确认死亡的完整 tab 名（验活续传用，事件开始清空）
        self._uid_lock = None  # asyncio.Lock，串行化 uid 发现，懒创建（__init__ 时还没有事件循环）
        self._window_task = None  # 当前注入窗口（同一时刻最多一个）
        self._window_lock = None  # asyncio.Lock，串行化开窗，懒创建
        self._apply_lock = None  # asyncio.Lock，串行化应用流程，懒创建
        self._toast_task = None  # notificationtoasts_* 弹窗 CEF 事件监听任务
        self._toasts = {}  # toast tab 名 -> css_id（弹窗注入记账）
        self._toast_ids = {}  # CEF targetId -> toast tab 名（destroyed 事件反查用）
        self._loop = None  # 插件事件循环（_main 捕获），线程桥目标；__init__ 时还没有循环
        self._server._plugin = self  # 桌面配置器 /config API 反查插件实例（与既有 RPC 同核）

    # ---- 生命周期 ----

    async def _main(self):
        plugin = _bind(self)
        # 探针：捕获本事件循环并挂线程桥。FontServer 线程（/config/api/state）经
        # _bridge_call 用 run_coroutine_threadsafe 把 _payload 调度回本循环，
        # 不跨线程直接碰任何 asyncio 对象。
        plugin._loop = asyncio.get_running_loop()
        plugin._server._bridge = plugin._bridge_call
        state = read_state()
        family = state.get("family")
        # 迁移：local() 已弃用。老 state 里存 local / 缺 mode / 存了无效值，一律纠正成
        # extract 并落盘；下面照常走一次 _apply，等于对当前字体重新注入一次，
        # 升级后的实例不会停在已不存在的模式上。
        stored = state.get("mode")
        if stored != MODE_EXTRACT:
            log(f"投递模式迁移：state 里的 mode={stored!r} → extract（local() 已弃用），重新注入一次")
            state["mode"] = MODE_EXTRACT
            write_state(state)
        log(f"启动（抽取嵌入模式），已保存字体: {family!r} self={type(self).__name__}")
        # fontTools 快照只在插件加载时刷新一次，面板读取只读快照
        await asyncio.to_thread(_fonttools_refresh, True)
        # 启动时清理一次缓存：按 state 反推保护集（双槽 + 剔字产物），其余按最近使用
        # 只留 CACHE_KEEP_FILES 个。反推零抽取（只做 fc-list 选面与键名拼装），
        # 字体已卸载自然跳过；没有它，上限提到 6 后重启也会保留旧文件、双槽首注入也常被误清
        families = await asyncio.to_thread(_family_map)
        # Region Profiles 启动迁移（修订 2/3/4 + pre.4 schema 2）：normalize/migrate
        # 结果写回 state，幂等；失败保持旧配置不清空（设计 §10）。capability 由
        # _family_map 提供（family_title 落槽归类用）；schema 1 文档的 global.body
        # 显式值经 compat_backfill 回迁面板兼容槽（方案 B，对应兼容槽为空才回迁；
        # 两处都有值以兼容槽为准）。state 键 region_mode 已退役：不读不写不删。
        region_backfill = {}
        region_profiles, region_notes = normalize_region_profiles(
            state, capability=_region_capability(families), compat_backfill=region_backfill)
        if region_profiles is not None:
            if region_backfill:
                # 方案 B：normalize 只决定回迁值，兼容槽落盘在这里
                state.update(region_backfill)
                log("region profiles 迁移 schema 1→2：global.body 显式值回迁兼容槽 "
                    + json.dumps(region_backfill, ensure_ascii=False, sort_keys=True))
            state["region_profiles"] = region_profiles
            state["region_schema_version"] = REGION_SCHEMA_VERSION
            write_state(state)
        else:
            region_notes = region_notes or ["region profiles 迁移失败：保持旧配置"]
        for note in region_notes:
            log(note)
        protect = _protected_cache_files(state, families)
        t0 = time.monotonic()
        removed = await asyncio.to_thread(_prune_font_cache, tuple(protect))
        log(f"启动缓存清理完成：反推保护 {len(protect)} 个缓存名，删除 {removed} 个，"
            f"耗时 {int((time.monotonic() - t0) * 1000)} ms")
        await asyncio.to_thread(_prune_preview_cache)
        _port, source = await asyncio.to_thread(_cef_port_hint)
        tabs = await asyncio.to_thread(_cef_fetch, True)
        if tabs is None:
            log(f"CEF 调试口尚未就绪：{_CEF_CACHE.get('why')}；注入窗口会重试，弹窗监听自动重连")
        else:
            log(f"CEF 调试口已连接：{source}（端口 {_CEF_CACHE.get('port')}，{len(tabs)} 个 tab）")
        # 弹窗监听：挂浏览器事件流（内部自动重连，失败不影响主流程）
        plugin._start_toast_watcher()
        if family and family not in families:
            log(f"已保存字体 {family!r} 不在系统中，清空西文槽选择")
            state.pop("family", None)
            state.pop("inject_at", None)
            state.pop("inject_failed_at", None)
            state.pop("heal_at", None)
            write_state(state)
            family = None
        # 主开关开时校验 CJK 槽：字体已卸载则清键（与 family 同款），不影响西文槽恢复
        if state.get("cjk_split") and state.get("family_cjk") and state["family_cjk"] not in families:
            log(f"已保存的 CJK 槽字体 {state['family_cjk']!r} 不在系统中，清空 CJK 槽选择")
            state.pop("family_cjk", None)
            write_state(state)
        # pre.5（1.4.26 行为对齐）：全空配置（兼容槽空且无任何显式声明）启动时
        # 短路——不进 _apply（零注入路径会让 _inject_main 因 css 空返回 False →
        # 记 inject_failed_at → 面板红字），与 1.4.26 的
        # `if not family and not cjk: return` 同款语义，只是判据扩展到 region
        # 声明层（pre.5 的清空动作会清全部声明）。
        # 仍有声明 / 底座 → pre.4 常驻化行为不变：恒走区域路径。
        _has_declarations = family is not None or _region_has_declarations(state)
        if not _has_declarations:
            # desktop_config 开 → FontServer 必须就绪：配置页/复制链接/预览全挂在
            # 它上面，而 server 是懒启动（register/toggle/refresh 才起）——全空时
            # 没有任何调用点会触发它，漏起 = URL 行与复制按钮消失、配置页打不开
            # （2026-11-24 用户实测）。全空 ≠ 用户不想用配置器。
            plugin._server.start()  # 桌面配置器常驻：服务恒就绪
            log("启动：配置全空 → 零注入；桌面配置器常驻，字体服务已就绪"
                f"（127.0.0.1:{plugin._server.port}）")
            return
        result = await plugin._apply(family)
        if not result.get("ok"):
            log(f"启动时恢复字体失败: {result.get('error')}")
            return
        # _apply 里的一次性注入假设「UI 已就绪」（用户动作场景成立），启动时未必：
        # 冷开机 / 服务重启时 popup 可能还没回来，扑空后原本只能静等下一次 UI 事件。
        # 接上和模式变化同款的有界窗口，按退避自动补齐；热机场景首轮验活即通过，
        # 没有额外注入。
        await plugin._start_inject_window()

    async def _unload(self):
        plugin = _bind(self)
        await plugin._stop_toast_watcher()
        await plugin._cancel_dyn()
        await plugin._stop_window()
        await plugin._remove_all()
        plugin._server.stop()

    # ---- 前端方法 ----

    async def get_fonts(self):
        # Decky 会把插件方法的返回值原样包成 {success, result}，这里直接返回数组
        families = await asyncio.to_thread(_family_map)
        return list_families(families)

    async def get_preview_font(self, family):
        """列表样张懒加载：为 family 准备一份只含样张字符的 @font-face URL。

        前端只有在实际滚进视口的预览行才调用（IntersectionObserver 驱动），
        URL 由 FontServer 注册，CEF 里 @font-face + 本地 127.0.0.1 真绑定生效；
        不调用就不抽面、不占缓存名额。返回 {ok, url, mime}。
        """
        plugin = _bind(self)
        port = getattr(getattr(plugin, "_server", None), "port", None)
        _key = (port, str(family))
        with _PREVIEW_STATS["lock"]:
            _entry = _PREVIEW_STATS["calls"].setdefault(_key, {"total": 0, "ok": 0, "fail": 0})
            _entry["total"] += 1
            _seq = _entry["total"]

        def _stat(ok: bool, note: str = ""):
            with _PREVIEW_STATS["lock"]:
                _stat_entry = _PREVIEW_STATS["calls"][_key]
                if ok:
                    _stat_entry["ok"] += 1
                else:
                    _stat_entry["fail"] += 1
                _ok, _fail = _stat_entry["ok"], _stat_entry["fail"]
            log(f"[预览统计] port={port} family={str(family)!r} 第{_seq}次 {'ok' if ok else 'fail'} "
                f"累计 ok={_ok}/fail={_fail} {note}".rstrip())

        try:
            pair = await asyncio.to_thread(_prepare_preview_face, family)
        except _NoSampleGlyphs:
            # 预期失败（如 Noto Music 等专用符号字体）：计入 fail 但注明非故障，
            # 前端按 error_key 直接永久回退，不进重试通道
            _stat(False, "预期失败：无样张字形")
            return {"ok": False, "error": f"字体 {family} 不含样张字符，已用回退字体显示",
                    "error_key": "err.noSampleGlyphs", "error_args": [family]}
        except Exception as exc:
            log(f"预览字体准备失败 {family!r}: {exc}")
            _stat(False, "prepare-exc")
            return {"ok": False, "error": str(exc)}
        if not pair:
            _stat(False, "no-family")
            return {"ok": False, "error": f"系统里没有字体 {family}", "error_key": "err.noFamily", "error_args": [family]}
        path, mime = pair
        try:
            url = plugin._server.register(path, mime)
        except Exception as exc:
            _stat(False, "register-exc")
            return {"ok": False, "error": str(exc)}
        _stat(True, "ok")
        return {"ok": True, "url": url, "mime": mime}

    async def get_font_state(self):
        plugin = _bind(self)
        return plugin._payload()

    async def set_font(self, family):
        plugin = _bind(self)
        families = await asyncio.to_thread(_family_map)
        if family not in families:
            return {"ok": False, "error": f"系统里没有字体 {family}", "error_key": "err.noFamily", "error_args": [family], **plugin._payload()}
        state = read_state()
        state["family"] = family
        _push_history(state, family)
        write_state(state)
        return await plugin._apply(family)

    async def set_cjk_font(self, family):
        """CJK 槽位选择（面板「应用中文」，写兼容槽）。

        只写 family_cjk，不动西文槽；槽位归属完全由前端按字体语言决定，后端不做判断。
        pre.4 方案 B：写完走既有 _apply 链区域重注入——body.cjk 底座现读本槽
        （cjk_split 开时；关时中文槽不参与，与 1.4.x 单槽语义一致）；西文槽为空
        时 body.cjk 独自承载（「西文槽为空只注入中日韩」的等价物）。
        """
        plugin = _bind(self)
        families = await asyncio.to_thread(_family_map)
        if family not in families:
            return {"ok": False, "error": f"系统里没有字体 {family}", "error_key": "err.noFamily", "error_args": [family], **plugin._payload()}
        state = read_state()
        state["family_cjk"] = family
        _push_history(state, family)
        write_state(state)
        # 西文槽为空时 _prepare 会只注入中日韩字体
        return await plugin._apply(state.get("family"))

    # ---- 区域模式 RPC 已退役（pre.4 常驻化：区域注入恒开，无开关可切）----

    async def refresh_desktop_config(self):
        """刷新桌面配置页 URL（范围 C，面板「刷新配置页 URL」按钮的 RPC）：
        ① 重启 FontServer——启动先重试固定端口（被占回落随机）；
        ② 重掷 token 并持久化（state 键 desktop_config_token 原子写）；
        ③ 自动触发 reapply——token 轮换使已注入 CSS 里的 /f/<旧token>/ 字体 URL
        失效（字体短暂回退），且 stop() 清空资产注册表，重注入（复用既有 _apply
        路径）后自愈并重新注册字体资产。返回最新面板 payload（config_url 已更新）。
        此行为语义供面板按钮文案与发布说明：旧收藏 URL 失效（403 引导页），新
        URL 从面板重新复制。"""
        plugin = _bind(self)
        state = read_state()
        state.pop(DESKTOP_CONFIG_TOKEN_KEY, None)  # 重掷：先清持久 token，start() 重新生成并落盘
        try:
            write_state(state)
        except Exception:
            pass
        self._server.stop()
        self._server.start()
        family = state.get("family")
        # pre.4 常驻化：区域路径恒开——无论兼容槽位是否有选择都重注入自愈
        #（token 轮换使已注入 CSS 里的字体 URL 失效，重注入后恢复）
        return await plugin._apply(family)

    def _bridge_call(self, coro):
        """FontServer 线程 → 插件事件循环桥（探针）：run_coroutine_threadsafe。
        循环未捕获（_main 未跑）或已关闭返回 None（调用方收敛成兜底直调）。
        只做调度，绝不在 FontServer 线程里直接碰 asyncio 对象。"""
        loop = self._loop
        if loop is None or loop.is_closed():
            return None
        return asyncio.run_coroutine_threadsafe(coro, loop)

    async def _apply_region_config(self):
        """区域配置写路径的统一收尾（pre.4 常驻化）：恒走区域路径重注入（不再有
        「模式关只落盘」分支），返回当前面板状态。"""
        plugin = _bind(self)
        state = read_state()
        return await plugin._apply(state.get("family"))

    async def set_region_font(self, region, script, family=None, page=None):
        """区域字体槽设置（设计 §5.4/§9）：page=None 写 global，否则写 pages.<page>；
        family=None = 清除该槽（回继承）。常驻化（pre.4）写完恒走区域路径重注入。
        pre.5 body 解锁：全局 body 槽与其余四区域同构——照常可写/可清
        （schema 2 落盘）；防呆分支已删除。面板应用仍会压制全部声明（含 body
        显式槽），浏览器「使编辑器设置生效」可解除压制。"""
        plugin = _bind(self)
        if region not in REGION_IDS:
            return {"ok": False, "error": f"未知区域 {region!r}", **plugin._payload()}
        if script not in ("latin", "cjk"):
            return {"ok": False, "error": f"未知脚本槽 {script!r}", **plugin._payload()}
        if page is not None and page not in REGION_PAGES:
            return {"ok": False, "error": f"未知页面 {page!r}", **plugin._payload()}
        families = await asyncio.to_thread(_family_map)
        if family is not None and family not in families:
            return {"ok": False, "error": f"系统里没有字体 {family}",
                    "error_key": "err.noFamily", "error_args": [family], **plugin._payload()}
        state = read_state()
        profiles = _region_profiles_for_write(state, families)
        if profiles is None:
            return {"ok": False, "error": "region profiles 结构损坏：写入被拒绝（保持旧配置）",
                    **plugin._payload()}
        if page is None:
            scope = profiles["global"]
        else:
            scope = profiles["pages"].get(page)
            if not isinstance(scope, dict):
                scope = {}
                profiles["pages"][page] = scope
        slot = scope.get(region)
        if not isinstance(slot, dict):
            slot = _region_slot_default(region)
            scope[region] = slot
        slot[script] = family  # None = 清除（未设置 = 继承，设计 §5.4 约束）
        write_state(state)
        log(f"区域字体更新：{page or 'global'}.{region}.{script} = {family!r}")
        return await plugin._apply_region_config()

    async def reset_region(self, region, page=None):
        """重置区域配置（设计 §9）：page=None 清全局该区域（回默认继承）；page 给定
        只清该页该区域覆盖（无覆盖 = 继承全局）。常驻化（pre.4）写完恒重注入。
        pre.5 body 解锁：全局 body 槽照常可清（与其余四区域同构），防呆分支已
        删除；页面级 body 覆盖照常可清。"""
        plugin = _bind(self)
        if region not in REGION_IDS:
            return {"ok": False, "error": f"未知区域 {region!r}", **plugin._payload()}
        if page is not None and page not in REGION_PAGES:
            return {"ok": False, "error": f"未知页面 {page!r}", **plugin._payload()}
        state = read_state()
        families = await asyncio.to_thread(_family_map)
        profiles = _region_profiles_for_write(state, families)
        if profiles is None:
            return {"ok": False, "error": "region profiles 结构损坏：写入被拒绝（保持旧配置）",
                    **plugin._payload()}
        if page is None:
            profiles["global"][region] = _region_slot_default(region)
        else:
            scope = profiles["pages"].get(page)
            if isinstance(scope, dict):
                scope.pop(region, None)
        write_state(state)
        log(f"区域配置已重置：{page or 'global'}.{region}")
        return await plugin._apply_region_config()

    async def reset_region_page(self, page):
        """重置整页覆盖（设计 §9）：清 pages.<page> 全部区域覆盖（全局与其它页不动）。"""
        plugin = _bind(self)
        if page not in REGION_PAGES:
            return {"ok": False, "error": f"未知页面 {page!r}", **plugin._payload()}
        state = read_state()
        families = await asyncio.to_thread(_family_map)
        profiles = _region_profiles_for_write(state, families)
        if profiles is None:
            return {"ok": False, "error": "region profiles 结构损坏：写入被拒绝（保持旧配置）",
                    **plugin._payload()}
        profiles["pages"][page] = {}
        write_state(state)
        log(f"区域页面覆盖已重置：pages.{page}")
        return await plugin._apply_region_config()

    @staticmethod
    def _pick_mapping_tab(titles):
        """映射检查的目标 tab：主界面候选 > 动态 uid tab > toast；返回 (tab, page)。

        只读；都拿不到返回 (None, None)。同步函数（内部 _scan_uid 是同步 urlopen），
        调用方须放线程里跑。"""
        main_tabs = [t for t in TARGETS[0][2] if t in titles]
        if main_tabs:
            return main_tabs[0], "main"
        for key in ("menu", "qam"):
            uid = _scan_uid(DYNAMIC_PREFIX[key])
            candidate = f"{DYNAMIC_PREFIX[key]}{uid}" if uid is not None else None
            if candidate and candidate in titles:
                return candidate, key
        toasts = sorted(t for t in titles if str(t or "").startswith(TOAST_TAB_PREFIX))
        if toasts:
            return toasts[-1], "toast"
        return None, None

    async def check_region_mapping(self):
        """区域映射检查（设计 §7.3 + 修订 4，只读不写）：经既有 CEF evaluate 通道
        （execute_in_tab，与 _style_exists 验活同款）对当前 tab 按 registry 逐条
        evaluate document.querySelectorAll(sel).length（纯读），返回 counts +
        steam build + registry version。结果按 (steam_build, SELECTOR_REGISTRY_VERSION,
        page) 缓存；任何失败返回 {ok: False, why} 不抛。"""
        plugin = _bind(self)
        try:
            titles = await asyncio.to_thread(_cef_titles)
            if titles is None:
                return {"ok": False, "why": _CEF_CACHE.get("why") or "CEF 调试口尚未就绪"}
            tab_name, page = await asyncio.to_thread(plugin._pick_mapping_tab, titles)
            if tab_name is None:
                return {"ok": False, "why": "没有可检查的 CEF tab（Steam 可能不在大屏模式）"}
            entries = [e for e in SELECTOR_REGISTRY_V1
                       if isinstance(e, dict) and e.get("page") == page
                       and e.get("confidence") == "verified"
                       and isinstance(e.get("selector"), str) and e["selector"].strip()]
            steam_build = next((str(e["steam_build"]) for e in entries if e.get("steam_build")), None)
            key = (steam_build, SELECTOR_REGISTRY_VERSION, page)
            cached = _REGION_MAP_CACHE
            if cached["key"] == key and isinstance(cached["data"], dict):
                return {"ok": True, "cached": True, **cached["data"]}
            if not entries:
                data = {"page": page, "tab": tab_name, "counts": {}, "steam_build": steam_build,
                        "registry_version": SELECTOR_REGISTRY_VERSION, "checked": 0}
                cached["key"], cached["data"] = key, data
                return {"ok": True, "cached": False, **data}
            # 一次 evaluate 读全页计数：键与查询参数都用 json.dumps 转义，纯读不写 DOM
            code = "JSON.stringify({" + ",".join(
                f"{json.dumps(e['selector'])}:document.querySelectorAll({json.dumps(e['selector'])}).length"
                for e in entries) + "})"
            res = await asyncio.to_thread(_eval_in_tab, tab_name, code)
            if not res.get("success"):
                return {"ok": False, "why": f"evaluate 失败：{res.get('result')}"}
            inner = res.get("result")
            # legacy 路由会再包一层 {success, result}（与 _style_exists 同款处理）
            if isinstance(inner, dict):
                if not inner.get("success"):
                    return {"ok": False, "why": f"evaluate 失败：{inner.get('result')}"}
                inner = inner.get("result")
            try:
                counts = json.loads(inner)
            except (TypeError, ValueError):
                return {"ok": False, "why": f"evaluate 返回不是 JSON：{inner!r}"}
            if not isinstance(counts, dict):
                return {"ok": False, "why": f"evaluate 返回不是对象：{inner!r}"}
            data = {"page": page, "tab": tab_name, "counts": counts,
                    "steam_build": steam_build, "registry_version": SELECTOR_REGISTRY_VERSION,
                    "checked": len(entries)}
            cached["key"], cached["data"] = key, data
            return {"ok": True, "cached": False, **data}
        except Exception as exc:
            return {"ok": False, "why": str(exc)}

    async def set_split_options(self, cjk_split=None, synth_weight_none=None,
                                preview_level=None, expand_level=None, preview=None,
                                preview_cache_mb=None):
        """分槽开关入口：包一层计时，实际逻辑在 _set_split_options_inner。
        （pre.4 常驻化：region_mode 形参已随开关一并移除。）"""
        plugin = _bind(self)  # Decky 3.3.1 可能把类本身当 self 传进来，先回落到实例
        t0 = time.monotonic()
        try:
            return await plugin._set_split_options_inner(
                cjk_split=cjk_split, synth_weight_none=synth_weight_none,
                preview_level=preview_level, expand_level=expand_level, preview=preview,
                preview_cache_mb=preview_cache_mb,
            )
        finally:
            log(f"[耗时] 分槽开关调用合计（cjk_split={cjk_split}）: {_elapsed_ms(t0)} ms")

    async def _set_split_options_inner(self, cjk_split=None, synth_weight_none=None,
                                preview_level=None, expand_level=None, preview=None,
                                preview_cache_mb=None):
        """分槽注入的主/子开关（持久化）。参数都可选，None = 不变。

        子开关默认值（主开关开启时）：synth_weight_none 缺省视为开。
        preview_level（预览样张档位，0 关闭 / 1 方案 A / 2 方案 B）与
        expand_level（C 方案聚焦展开开关，0 关闭 / 1 展开；旧 2 档内嵌并入 1）
        都是纯前端渲染开关，不影响注入 CSS：变化时只落盘、不重新注入。
        preview（旧布尔参数）兼容保留：true → 2（方案 B）、false → 0；
        与 preview_level 同时传入时以 preview_level 为准。
        cjk_split 切到关：清空西文 / 中日韩两个槽位（含注入记账），重开后两槽
        均为空、不自动恢复旧选择。
        preview_cache_mb（预览子集缓存字节上限 1-30MB，默认 8）是纯缓存设置：
        只落盘、不参与 changed，绝不触发按当前字体重新注入。
        pre.4 常驻化（方案 B）：影响注入 CSS 的开关变化（cjk_split /
        synth_weight_none）一律直接走区域重注入，立即生效——不再区分兼容/区域
        路径，也不再有「模式开关」分支（region_mode 形参随开关一并移除；
        region_mode state 键退役不读不删）。"""
        plugin = _bind(self)
        state = read_state()
        changed = False
        turned_off = False
        levels_changed = False
        cache_changed = False
        if cjk_split is not None:
            value = bool(cjk_split)
            turned_off = bool(state.get("cjk_split")) and not value
            changed = changed or bool(state.get("cjk_split")) != value
            state["cjk_split"] = value
            if not value:
                # 关闭「按语言注入」即清空两个槽位与注入记账，不留旧选择
                for key in ("family", "family_cjk", "inject_at", "inject_failed_at", "heal_at"):
                    state.pop(key, None)
        if synth_weight_none is not None:
            value = bool(synth_weight_none)
            changed = changed or bool(state.get("synth_weight_none", True)) != value
            state["synth_weight_none"] = value
        if preview_level is not None or preview is not None:
            if preview_level is not None:
                value = _norm_level(preview_level, _preview_level_of(state))
            else:
                # 旧布尔参数兼容：true → 2（方案 B）、false → 0
                value = 0 if not preview else 2
            levels_changed = levels_changed or _preview_level_of(state) != value
            state["preview_level"] = value
            state["preview"] = value != 0  # 旧键同步维护，兼容老前端
        if expand_level is not None:
            value = _norm_expand(expand_level, _expand_level_of(state))
            levels_changed = levels_changed or _expand_level_of(state) != value
            state["expand_level"] = value
        if preview_cache_mb is not None:
            # 纯缓存上限：归一化后落盘，用独立标志，绝不计入 changed（否则会按
            # 当前字体重新注入 CSS，对调缓存大小完全没必要）
            value = _norm_preview_cache_mb(preview_cache_mb, _preview_cache_mb_of(state))
            if _preview_cache_mb_of(state) != value:
                cache_changed = True
            state["preview_cache_mb"] = value
        if not (changed or levels_changed or cache_changed):
            return plugin._payload()
        write_state(state)
        log(f"分槽开关更新：cjk_split={state.get('cjk_split')} "
            f"synth_weight_none={state.get('synth_weight_none', True)} "
            f"preview_level={_preview_level_of(state)} expand_level={_expand_level_of(state)} "
            f"preview_cache_mb={_preview_cache_mb_of(state)}")
        if turned_off:
            # pre.4 常驻化：槽位已清空也不再拆卸——直接区域重注入（全空配置 =
            # Steam 原生退化，只剩基线规则）；兼容槽变化经同一条区域链生效（方案 B）
            log("按语言注入已关闭：西文/中日韩槽位已清空，区域 CSS 重注入")
            return await plugin._apply(None)
        if not changed:
            # 只有预览档位变化：不影响注入 CSS，无需重新注入
            return plugin._payload()
        # cjk_split / synth_weight_none 开关切换后直接走区域重注入（方案 B，立即生效）
        state_now = read_state()
        family = plugin._family or state_now.get("family")
        return await plugin._apply(family)

    async def _teardown_all(self):
        """统一拆卸序列：取消动态注入任务、停注入窗口、移除全部样式并清内存态。
        返回移除的样式条数。不停字体服务（重开开关选字时 register 会按需自起）。"""
        plugin = _bind(self)
        await plugin._cancel_dyn()
        await plugin._stop_window()
        removed = await plugin._remove_all()
        plugin._css = None
        plugin._css_pages = {}
        plugin._family = None
        plugin._detail = {}
        return removed

    async def _clear_all_font_config(self, reason):
        """「清空字体注入」的清空实现（不改注入，只清 state + 落盘）。

        清空范围（增补范围 F2 口径原样保留）：
        ① 兼容槽（state.family / family_cjk，方案 B 的 body 底座来源）；
        ② 全局 4 区域显式槽（heading/secondary/control/emphasis 的 latin/cjk/
           inherit 全清，回区域默认继承——与 reset_region 全局同款语义）；全局
           body 槽一并清（pre.5 body 解锁后它是合法声明，两个默认动作都该清）；
        ③ 4 页覆盖（pages 四页的 REGION_IDS 覆盖键移除；页内未知前向兼容键与
           未知页面原样保留）。
        先走 _region_profiles_for_write（schema 1 迁移可能回填兼容槽）再清兼容槽，
        保证迁移回填值也被本次清空。分槽三开关原样保留。
        返回 (state, profiles)；profiles 为 None 表示 region 文档结构损坏（清空
        只完成了兼容槽部分，调用方按既有口径记日志）。"""
        state = read_state()
        families = await asyncio.to_thread(_family_map)
        profiles = _region_profiles_for_write(state, families)
        if profiles is not None:
            g = profiles.get("global")
            if isinstance(g, dict):
                for region in REGION_IDS:
                    g[region] = _region_slot_default(region)
            pages = profiles.get("pages")
            if isinstance(pages, dict):
                for page in REGION_PAGES:
                    scope = pages.get(page)
                    if isinstance(scope, dict):
                        for region in REGION_IDS:
                            scope.pop(region, None)
        # ① 兼容槽最后清：schema 1 迁移回填（若发生）一并清掉，不复活旧底座
        state.pop("family", None)
        state.pop("family_cjk", None)
        write_state(state)
        if profiles is not None:
            log(f"{reason}：兼容槽 + 全局 5 区域显式槽 + 4 页覆盖已清空"
                "（未知前向兼容键保留）；被底座压制的显式声明一并销毁")
        else:
            log(f"{reason}：兼容槽已清空；region 文档结构损坏未能清区域显式槽"
                "（保持旧配置，设计 §10 失败回滚）")
        return state, profiles

    async def clear_base_font(self):
        """使编辑器设置生效（UI 名；RPC clear_base_font，pre.5 范围 A：清底座复活精修）。

        只做一件事：清空兼容槽（state.family / family_cjk = 方案 B 的 body 底座
        来源）→ 单次 `_apply(None)` 区域重注入。**绝不动** region_profiles 的任何
        显式声明、不动三个分槽开关、不 teardown、不停字体服务、不清注入记账。

        语义（三态闭环的中间态）：底座清空 → F1 压制自动解除（压制视图 per-script
        判底座空即不剥离，既有机制零改动）→ 浏览器里写好的区域显式声明复活生效。
        与「重置」（reset_font，全清：底座 + 全部声明）的区别就是声明保留。

        面板侧不加入口（手柄用户由「清空字体注入」覆盖需求——无声明时清底座 ≈ 全清
        空态，避免面板多按钮并存）；浏览器编辑器「使编辑器设置生效」按钮经
        POST /config/api/clear_base_font 调用本实现（双入口一实现）。

        兼容槽为空时幂等无害（仍走一次重注入，等于刷新）。
        返回值口径与 reset_font 一致：`_apply` 的最新面板 payload。"""
        plugin = _bind(self)
        state = read_state()
        had_latin = bool(state.get("family"))
        had_cjk = bool(state.get("family_cjk"))
        state.pop("family", None)
        state.pop("family_cjk", None)
        write_state(state)
        if had_latin or had_cjk:
            log("使编辑器设置生效（清底座）：兼容槽已清空，区域显式声明保留并复活生效")
        else:
            log("使编辑器设置生效（清底座）：兼容槽本已为空，重注入刷新")
        # pre.5（记账修正）：清底座后若声明也全空 → 全空配置 → 零注入路径。
        # 不走 _apply（空 css 会让 _inject_main 返回 False → 记 inject_failed_at
        # → 面板红字），改走 1.4.26 拆卸口径（teardown + 清记账）。
        if not _region_has_declarations(state):
            removed = await plugin._teardown_region_all()
            st = read_state()
            st.pop("inject_at", None)
            st.pop("inject_failed_at", None)
            st.pop("heal_at", None)
            write_state(st)
            payload = plugin._payload()
            payload["removed"] = removed
            log("使编辑器设置生效：声明也为空 → 全空态，零注入（系统字体设置生效）")
            return payload
        return await plugin._apply(None)


    async def reset_font(self):
        """清空字体注入（pre.5 最终语义；注入生命周期照抄 1.4.26 reset_font）。

        清空范围（声明层，同 _clear_all_font_config）：兼容槽 + 全局 5 区域显式
        槽 + 4 页覆盖——pre.5 声明清理扩展，1.4.26 只有兼容槽。

        注入生命周期（照抄 1.4.26：_teardown_all + 清记账 + 停服务）：
        ① 拆卸：停弹窗监听 / 取消动态注入任务 / 停注入窗口 / _remove_all 移除
           全部已注入样式（main + qam + menu + toasts），清内存态（_css /
           _css_pages / _family / _detail）；
        ② 清记账：inject_at / inject_failed_at / heal_at 三键全清（状态卡回
           「尚未注入」，不残留红字——1.4.26 同款）；
        ③ 停字体服务（_server.stop()）：desktop_config 关时照 1.4.26 停（重选字
           时 register 按需自起）；desktop_config 开时保留——FontServer 同时承载
           桌面配置器（/config 页、复制链接、预览），停了会把浏览器编辑器一起拆掉
           （2026-11-24 用户实测后修正）；
        ④ **不走 _apply**：1.4.26 的关键差异。经 _apply 的零注入路径会让
           `_inject_main` 因 css 为空 return False → `_mark_inject(False)` 记
           inject_failed_at → 面板挂「注入失败」红字（用户实测截图确认）。
           1.4.26 的 reset 根本不发注入，直接拆卸 + 清账返回——移植该行为。

        视觉语义：不产出任何 CSS 规则 = Steam CEF 的 font-family 不被覆盖，
        用户系统 fontconfig 的传递链原样生效（用户配的 noto sans）。
        桌面配置器 POST /config/api/reset_all 转发到本实现（双入口一实现）。"""
        plugin = _bind(self)  # Decky 可能传类（self=type，_main 有实证）——一律经
        # _bind 拿实例，后续调用全部走 plugin.*（self.* 会 TypeError，实测踩坑）
        try:
            log("reset_font 被调用（清空字体注入）")
            # 声明层清理（pre.5 扩展：含 region_profiles 全清）
            await plugin._clear_all_font_config("清空字体注入")
            # 注入生命周期（1.4.26 移植：拆卸 + 清记账 + 停服务，不走 _apply）
            removed = await plugin._teardown_region_all()
            state = read_state()
            state.pop("inject_at", None)
            state.pop("inject_failed_at", None)
            state.pop("heal_at", None)
            write_state(state)
            # pre.5 桌面配置器常驻（用户裁定）：FontServer 恒保留——承载 /config
            # 页、复制链接、预览；停服务 = 浏览器编辑器一起被拆（实测踩坑）。
            # 1.4.26 的「reset 停服务」随常驻化退役（当时无配置器概念）。
            log("桌面配置器常驻：字体服务保留（配置页与预览依赖它）")
            payload = plugin._payload()
            payload["removed"] = removed
            log(f"清空字体注入完成：拆卸 {removed} 处样式，记账已清，字体服务已停"
                "（重选字时自起）")
            return payload
        except Exception as exc:
            # 兜底：异常细节直接回到面板（不再哑失败），后端留 traceback 日志
            import traceback as _tb
            log(f"清空字体注入异常: {exc}\n{_tb.format_exc()}")
            return {"ok": False, "error": f"清空字体注入失败: {exc}",
                    **plugin._payload()}

    async def clear_history(self):
        """清空字体使用历史（持久化）。不动任何已选字体与开关。"""
        plugin = _bind(self)
        state = read_state()
        state["history"] = []
        write_state(state)
        log("字体使用历史已清空")
        return {"ok": True, **plugin._payload()}

    async def reapply(self):
        plugin = _bind(self)
        # pre.4 常驻化：区域 CSS 不依赖兼容槽位选择，恒可重注入
        return await plugin._apply(plugin._family)

    async def on_ui_loaded(self):
        """前端模块加载时的空壳回调：只记日志，不做任何注入。"""
        log("前端模块已加载（on_ui_loaded），本步不做任何注入")
        return {"ok": True}

    # ---- 日志 ----

    async def get_recent_log(self):
        """只读返回最新日志尾部内容，供面板「复制日志」写入剪贴板。"""
        return await asyncio.to_thread(_recent_log)

    # ---- 收藏夹 ----

    async def toggle_favorite(self, family):
        plugin = _bind(self)
        families = await asyncio.to_thread(_family_map)
        if family not in families:
            return {"ok": False, "error": f"系统里没有字体 {family}", "error_key": "err.noFamily", "error_args": [family], **plugin._payload()}
        state = read_state()
        favorites = _clean_favorites(state)
        added = family not in favorites
        if added:
            favorites.append(family)
        else:
            favorites.remove(family)
        # 只改 favorites，state 里其它键（含已不再使用的 groups）原样保留
        state["favorites"] = favorites
        write_state(state)
        return plugin._payload()

    # ---- 应用 / 注入 ----

    async def _apply(self, family, family_cjk=None):
        """切换字体或重新注入当前字体。

        family_cjk 省略时由 _prepare 读 state（CJK 槽归属由 set_cjk_font 预先写好）。
        顺序固定为「先检查 / 先准备，最后才拆旧样式」：
        前置条件不满足（字体不存在、缺 fontTools、抽取或起服务失败）时直接返回错误，
        已经注入的 CSS 原样保留，不会出现「先 _remove_all() 再抛异常」导致样式被拆掉。
        """
        # 后端并发兜底：前端 busy 单飞正常时不会并发进 _apply；这里防外部直接重复
        # 触发（RPC 重试 / 事件竞态）导致两次准备交错。持锁期间再来直接返回当前
        # 面板状态，不排队、不报错。
        if self._apply_lock is not None and self._apply_lock.locked():
            log("_apply 已在进行中：跳过本次重复触发，返回当前面板状态")
            return self._payload()
        async with self._apply_mutex():
            t_all = time.monotonic()
            async with self._window_mutex():
                await self._stop_window()
            try:
                t_prep = time.monotonic()
                detail = await asyncio.to_thread(self._prepare, family, family_cjk)
                log(f"[耗时] 准备字体 {family!r}: {_elapsed_ms(t_prep)} ms")
            except Exception as exc:
                log(f"准备字体 {family!r} 失败: {exc}")
                self._mark_inject(False)
                payload = self._payload()
                payload.update({"ok": False, "error": str(exc)})
                if isinstance(exc, _KeyedError):
                    payload.update({"error_key": exc.key, "error_args": exc.args_})
                return payload

            await self._remove_all()
            self._css = detail["css"]
            self._css_pages = detail.get("css_pages") or {}
            self._family = family
            self._detail = detail
            state = read_state()
            state["mode"] = MODE_EXTRACT
            write_state(state)

            # 主界面同步注入（快），QAM/MainMenu 需要发现 uid，放后台，不阻塞切换。
            # pre.5 记账修正：空 CSS（零注入态）三键全清（状态卡回「尚未注入」）——
            # 零注入是预期行为，既不是失败（红字）也不是已注入（蓝字），与
            # 1.4.26 reset_font 清账后口径一致。有 CSS 才走正常记账。
            if self._css:
                injected = await self._inject_main()
                self._mark_inject(bool(injected))
            else:
                st = read_state()
                st.pop("inject_at", None)
                st.pop("inject_failed_at", None)
                st.pop("heal_at", None)
                write_state(st)
            await self._cancel_dyn()
            self._dead_tabs.clear()
            self._dyn_task = asyncio.create_task(self._inject_dynamic_all())
            log(f"[耗时] 应用字体 {family!r} 合计（不含动态 uid 注入）: {_elapsed_ms(t_all)} ms")
            return self._payload()

    def _mark_inject(self, ok, source="user"):
        """记录注入结果，按来源分开记账，两个字段互不覆盖。

        - source="user"：用户动作（换字体 / 重新注入 / 加载时注入）
          → 成功写 inject_at，失败写 inject_failed_at
        - source="heal"：自动补注入（窗口）→ 成功写 heal_at 并清掉失败标记
          （失败已被补注恢复，面板不再挂红字），失败不记账
        """
        if source == "heal" and not ok:
            return
        state = read_state()
        if source == "heal":
            state["heal_at"] = time.time()
            state.pop("inject_failed_at", None)
        elif ok:
            state["inject_at"] = time.time()
            state.pop("inject_failed_at", None)
        else:
            state["inject_failed_at"] = time.time()
        write_state(state)

    async def _cancel_dyn(self):
        task = self._dyn_task
        self._dyn_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _inject_dynamic_all(self):
        self._scan_miss_logged = False  # 一轮用户动作注入：最多一条「没扫到」
        for key, _label, _candidates in TARGETS[1:]:
            if key in self._hit:
                continue
            await self._inject_dynamic(key)

    def _prepare(self, family, family_cjk=None):
        """把选中字体准备成一段 CSS。任何失败都直接抛异常，调用方尚未拆旧样式。

        pre.4 常驻化：永远走区域路径 _prepare_region——CSS 由 build_region_css
        合成（4 页全覆盖）；兼容单/双槽路径（_prepare_extract/_prepare_cjk_only/
        _build_css）休眠保留、不再被运行时调用（两模式不叠加，§6.4/§13）。
        全局 body 底座由 _prepare_region 从兼容槽现读合成（方案 B）：set_font /
        set_cjk_font 先写 state.family/family_cjk 再进本链，重注入即生效（静默
        无效洞闭合）。family/family_cjk 形参仅为兼容既有调用签名保留（区域路径
        以 state 为单源，不再读 state 键 region_mode——该键已退役不读不删）。
        """
        state = read_state()
        return self._prepare_region(state)

    def _prepare_region(self, state):
        """区域 CSS 准备（Phase 2 新路径，pre.4 常驻化后为唯一运行时路径，4 页全覆盖）。
        致命失败直接抛异常（调用方尚未拆旧样式，旧注入原样保留——_apply 先准备后
        拆旧顺序不变）；单区域/单脚本失败已在 prepare_region_faces 降级为继承正文
        + note，不中断。

        - 方案 B：resolve 前合成全局 body 槽——global.body 显式槽不存储/不落盘，
          每次 prepare 从兼容槽现读（_compat_body_slot / _profiles_with_compat_body，
          浅拷贝注入 resolve 输入）：面板应用（set_font/set_cjk_font 写兼容槽）→
          既有 _apply 链 → 区域 CSS 重注入即生效（静默无效洞闭合，无需新增 RPC）；
        - 增补范围 F1（压制式，per-script）：resolve 输入为压制视图（缺省
          suppress_explicit=True）——底座该脚本非空时剥离该脚本全部显式槽
          （全局 4 区域 + 4 页覆盖），该脚本全域 = 底座字体；底座该脚本为空时
          显式声明照常生效。显式声明保留在 state 绝不销毁；
        - 对 4 页：resolve_page_profile → prepare_region_faces → build_region_css
          （内部经 resolve_selector_rules 取 verified 规则）；cjk_split 关时 body
          latin 槽按 1.4.x 单槽语义走全量 face（body_latin_full）；
        - css_pages = {page: css} 全 4 页；css = main 页 CSS（兼容既有读点；
          _css_for(tab) 按 tab 归属页面调度，同一 tab 只注入一份最终 CSS）；
        - heading_fallback 标记随 detail 返回（payload 取 main 页，修订 1 显式提示）；
        - 缓存：实际产物路径保护 + region_cache_keep(显式槽数) 文件数下限 + 总量
          MiB 上限（_prune_font_cache 内置）。
        """
        families = _family_map()
        # 方案 B：全局 body 底座 = 兼容槽现读合成（浅拷贝注入，绝不写回 state）
        body_synth = _compat_body_slot(state)
        profiles = _profiles_with_compat_body(state, state.get("region_profiles"))
        body_latin_full = bool(body_synth["latin_full"])
        # 裁决 1：区域规则与兼容模式对齐禁用假加粗（synth_weight_none 缺省=开）
        synth_none = bool(state.get("synth_weight_none", True))
        css_pages = {}
        heading_flags = {}
        notes_all = []
        strip = {"done": False, "fallback": False}
        all_paths = []
        seen_paths = set()
        resolved_count = 0
        for page in REGION_PAGES:
            resolved, notes = resolve_page_profile(page, profiles)
            notes_all.extend(f"[{page}] {n}" for n in notes)
            # 修订 6 文件数部分：有显式字体的 page × region 槽位计数
            resolved_count += sum(
                1 for region in REGION_IDS
                if (resolved.get(region) or {}).get("latin")
                or (resolved.get(region) or {}).get("cjk"))
            prep = prepare_region_faces(resolved, families, body_latin_full=body_latin_full)
            prepared = prep["resolved"]
            for path in prep["paths"]:
                if path not in seen_paths:
                    seen_paths.add(path)
                    all_paths.append(path)
            strip["done"] = strip["done"] or prep["strip"]["done"]
            strip["fallback"] = strip["fallback"] or prep["strip"]["fallback"]
            for region in REGION_IDS:
                notes_all.extend(f"[{page}] {n}" for n in prepared[region]["notes"])
            css, info = build_region_css(page, prepared, synth_none=synth_none)
            css_pages[page] = css
            heading_flags[page] = bool(info["heading_fallback"])
            notes_all.extend(f"[{page}] {n}" for n in info["notes"])
        keep = region_cache_keep(resolved_count)
        _prune_font_cache([p for p in all_paths if _is_cache_file(p)], keep)
        for note in notes_all:
            log(note)
        # ---- 零注入判定（清空字体注入 = 真零注入，系统 fontconfig 生效）----
        # 全空（4 页 5 区域显式槽全空 + 兼容槽空 = 底座空）时**不产出任何 CSS 规则**：
        # Steam CEF 不被 font-family 覆盖，用户 fontconfig 的传递链原样生效
        # （1.4.26 空配置语义对齐）。此前恒发一条
        # `html body,html body *{font-family:var(--dfp-font-body)!important}`，
        # 空 faces 时 --dfp-font-body = REGION_FALLBACK_CHAIN（Motiva Sans 领头），
        # 会盖掉系统字体设置——复核报告 pre.4 §七 P3-B 记为「语义注记」，
        # 用户实测确认不视觉等效，此处修正为真零注入。
        empty_inject = (resolved_count == 0
                        and not body_synth.get("latin")
                        and not body_synth.get("cjk"))
        if empty_inject:
            css_pages = {page: "" for page in REGION_PAGES}
            log("区域模式 CSS 准备完成：全空配置 → 零注入（不覆盖系统字体设置，"
                "fontconfig 传递链原样生效）")
            return {
                "css": "",
                "css_pages": css_pages,
                "heading_fallback": False,
                "heading_fallback_pages": {page: False for page in REGION_PAGES},
                "region_resolved_count": 0,
                "region_notes": notes_all,
                "strip": strip,
                "fallback": list(REGION_FALLBACK_CHAIN),
                "empty_inject": True,
                # 兼容 payload 既有键
                "regular": None, "medium": None, "bold": None, "cjk": None,
                "full_backfill": False, "split": False,
                "synth_none": synth_none, "zh": None,
            }
        degraded_pages = sorted(p for p, flag in heading_flags.items() if flag)
        log(f"区域模式 CSS 准备完成：{len(css_pages)} 页全覆盖，显式槽位 {resolved_count} 个，"
            f"heading 字重降级页：{degraded_pages or '无'}，剔字 {'发生' if strip['done'] else '未发生'}"
            + ("（有失败回退）" if strip["fallback"] else ""))
        return {
            "css": css_pages["main"],
            "css_pages": css_pages,
            "heading_fallback": heading_flags["main"],
            "heading_fallback_pages": heading_flags,
            "region_resolved_count": resolved_count,
            "region_notes": notes_all,
            "strip": strip,
            "fallback": list(REGION_FALLBACK_CHAIN),
            # 兼容 payload 既有键（区域模式不填单槽 face 详情，payload.region 为准）
            "regular": None,
            "medium": None,
            "bold": None,
            "cjk": None,
            "full_backfill": False,
            "split": False,
            "synth_none": synth_none,
            "zh": None,
        }

    def _prepare_cjk_only(self, family_cjk, entry_cjk, synth_none):
        """休眠:pre.4 常驻化后仅区域路径在用;删除 = 合并批(与 1.4.24 D 批 noSampleGlyphs 宿主迁移同做)。

        只有中日韩槽、西文槽为空：中日韩字体单独作为主字体注入（不剔字、不回填）。

        字体栈 = [中日韩内部族, Motiva Sans, system-ui, sans-serif]。Motiva Sans 保留
        Steam 自带的 PUA 图标字形，与分槽路径的回退链一致。
        """
        reg, med, bold = _pick_faces(entry_cjk, prefer_zh=True)
        _require_fonttools_if_needed([reg, med, bold])
        faces = []
        paths = []
        details = {}
        for face, weight, slot in ((reg, 400, "regular"), (med, 500, "medium"), (bold, 700, "bold")):
            if face is None:
                details[slot] = None
                continue
            path, mime = _ensure_font_file(face)
            faces.append((self._server.register(path, mime), mime, weight))
            paths.append(path)
            details[slot] = {
                "file": face["file"],
                "index": face["index"],
                "weight": face["weight"],
                "extracted": face["collection"],
                "mime": mime,
                "bytes": os.path.getsize(path),
                "stripped": False,
            }
        inuse = [p for p in paths if _is_cache_file(p)]
        _prune_font_cache(inuse)
        chain = [STEAM_UI_FONT, "system-ui", "sans-serif"]
        css = self._build_css([], faces, [], chain, synth_none)
        log(f"西文槽为空：仅注入中日韩槽字体 {family_cjk!r}（{len(faces)} 条字重声明）")
        return {
            "css": css,
            # 西文槽为空：regular/medium/bold 留给西文，这里只放中日韩字体的信息
            "regular": None,
            "medium": None,
            "bold": None,
            "cjk": details,
            "strip": {"done": False, "fallback": False},
            "full_backfill": False,
            "split": True,
            "synth_none": synth_none,
            "fallback": chain,
            "zh": entry_cjk["zh"],
        }

    def _prepare_extract(self, family, entry, chain, split_on=False, family_cjk=None,
                         entry_cjk=None, synth_none=False):
        """休眠:pre.4 常驻化后仅区域路径在用;删除 = 合并批(与 1.4.24 D 批 noSampleGlyphs 宿主迁移同做)。

        抽取 face 并生成 CSS。

        - 主开关关：单槽 1.4.2 路径（zh 优先选面、不剔字、不注册 medium、
          无 Motiva Sans / synthesis，回退链逐字节同旧版）；
        - 主开关开：西文槽 prefer_zh=False + 方案 D 剔字（固定基础剔字掩码）
          + medium 注册；CJK 槽保持 zh 优先与原抽取流程，不做子集化（实测无收益）。
        """
        regular, medium, bold = _pick_faces(entry, prefer_zh=not split_on)
        # 集合字体 / 西文剔字才需要 fontTools；这一步在拆卸旧样式之前，失败时旧 CSS 不动
        _require_fonttools_if_needed([regular, medium, bold], subset_needed=split_on)

        # 西文槽：主开关开走剔字通路（_ensure_latin_file 内部已含失败回退），
        # 关则与 1.4.2 完全一致
        def latin_file(face):
            if split_on:
                return _ensure_latin_file(face)
            path, mime = _ensure_font_file(face)
            return path, mime, False, False

        def face_info(face, path, mime, stripped=False):
            return {
                "file": face["file"],
                "index": face["index"],
                "weight": face["weight"],
                "extracted": face["collection"],
                "mime": mime,
                "bytes": os.path.getsize(path),
                # 方案 D：该 face 是否以剔字产物注入（仅西文槽可能出现 True）
                "stripped": stripped,
            }

        reg_path, reg_mime, reg_stripped, reg_failed = latin_file(regular)
        reg_url = self._server.register(reg_path, reg_mime)
        latin_faces = [(reg_url, reg_mime, 400)]

        medium_used = medium if split_on else None
        medium_path = medium_mime = None
        med_url = None
        med_stripped = med_failed = False
        if medium_used is not None:
            medium_path, medium_mime, med_stripped, med_failed = latin_file(medium_used)
            med_url = self._server.register(medium_path, medium_mime)
            latin_faces.append((med_url, medium_mime, 500))

        bold_path = bold_mime = None
        bold_url = None
        bold_stripped = bold_failed = False
        if bold is not None:
            bold_path, bold_mime, bold_stripped, bold_failed = latin_file(bold)
            bold_url = self._server.register(bold_path, bold_mime)
            latin_faces.append((bold_url, bold_mime, 700))
        strip_done = reg_stripped or med_stripped or bold_stripped
        strip_failed = reg_failed or med_failed or bold_failed

        # CJK 槽：不做子集化，保持 1.4.2 的选面（zh 优先）与抽取流程
        cjk_detail = None
        cjk_faces = []
        cjk_paths = ()
        if split_on and entry_cjk is not None:
            cjk_reg, cjk_med, cjk_bold = _pick_faces(entry_cjk, prefer_zh=True)
            _require_fonttools_if_needed([cjk_reg, cjk_med, cjk_bold])
            cr_path, cr_mime = _ensure_font_file(cjk_reg)
            cr_url = self._server.register(cr_path, cr_mime)
            cjk_faces.append((cr_url, cr_mime, 400))
            cm_path = cm_mime = None
            cb_path = cb_mime = None
            if cjk_med is not None:
                cm_path, cm_mime = _ensure_font_file(cjk_med)
                cjk_faces.append((self._server.register(cm_path, cm_mime), cm_mime, 500))
            if cjk_bold is not None:
                cb_path, cb_mime = _ensure_font_file(cjk_bold)
                cjk_faces.append((self._server.register(cb_path, cb_mime), cb_mime, 700))
            cjk_detail = {
                "regular": face_info(cjk_reg, cr_path, cr_mime),
                "medium": face_info(cjk_med, cm_path, cm_mime) if cjk_med is not None else None,
                "bold": face_info(cjk_bold, cb_path, cb_mime) if cjk_bold is not None else None,
            }
            cjk_paths = (cr_path, cm_path, cb_path)

        # 兜底补丁（完整版 @font-face 化）：西文槽发生了剔字且 CJK 槽为空时，
        # 把西文字体的完整版 face 注册为内部族 INTERNAL_FAMILY_FULL，写进栈的
        # CJK 位置——「A 的西文 + A 的中文」确定可控（@font-face 真绑定，
        # 不依赖按名系统字体解析；Steam 的 CEF 实测不解析按名系统字体）。
        # 文件复用零新增命名：单文件字体用系统路径，ttc 用既有 {key}.ttf/.woff2
        # （_ensure_font_file 命中缓存即复用，同路径同 FontServer URL）；
        # 字重集合与西文槽一致（同文件多声明）；未剔字时不注册。
        # 原按名条目（自动 CJK / 原始族名）在此场景下被替换，不并存。
        full_faces = []
        full_paths = ()
        full_backfill = False
        if split_on and family_cjk is None and strip_done:
            for face, weight in ((regular, 400), (medium_used, 500), (bold, 700)):
                if face is None:
                    continue
                full_path, full_mime = _ensure_font_file(face)
                full_faces.append((self._server.register(full_path, full_mime), full_mime, weight))
                full_paths += (full_path,)
            # Full 族由 _build_css 放进栈（跟在 CJK 族之后），这里只负责把
            # 自动补的 CJK 族从链里去掉，避免按名条目与 Full 并存/重复
            if chain and chain[0] != STEAM_UI_FONT:
                chain = chain[1:]
            full_backfill = True
            log(f"西文槽已剔字且 CJK 槽为空：完整版 face 以 {INTERNAL_FAMILY_FULL} "
                f"回填栈（{len(full_faces)} 条字重声明）")

        # 行为保持决策:此处保护"刚写入的实际产物"(actual),不换用 cache_files_for_state
        # 的预测集——实际 ⊇ 预测在回退/兜底场景可能破,换用会把预测缺口放大成"刚写就删"。
        # 键名推导与预测共用 _pick_faces/_cache_key,一致性由 _tests_v1420 测试守护。
        # 新抽取写入后清理一次：正在用的这些文件受保护（含 Full 回填件），其余按
        # 最近使用只留 9 个
        inuse = [p for p in (reg_path, medium_path, bold_path) + cjk_paths + full_paths if _is_cache_file(p)]
        _prune_font_cache(inuse)

        css = self._build_css(latin_faces, cjk_faces, full_faces, chain, synth_none)
        return {
            "css": css,
            "regular": face_info(regular, reg_path, reg_mime, reg_stripped),
            "medium": (
                face_info(medium_used, medium_path, medium_mime, med_stripped)
                if medium_used is not None
                else None
            ),
            "bold": (
                face_info(bold, bold_path, bold_mime, bold_stripped)
                if bold is not None
                else None
            ),
            "cjk": cjk_detail,
            # 方案 D 记账：剔字是否发生 / 是否发生失败回退（面板提示用，绝不静默）
            "strip": {"done": strip_done, "fallback": strip_failed},
            # 兜底回填：是否以 INTERNAL_FAMILY_FULL 注册了完整版 face（面板/验收判断用）
            "full_backfill": full_backfill,
            "split": split_on,
            "synth_none": synth_none,
            "fallback": chain,
            "zh": entry["zh"],
        }

    @staticmethod
    def _build_css(latin_faces, cjk_faces, full_faces, chain, synth_none=False):
        """休眠:pre.4 常驻化后仅区域路径在用;删除 = 合并批(与 1.4.24 D 批 noSampleGlyphs 宿主迁移同做)。

        生成注入 CSS（休眠期仍受 8 组合字节门禁守护：休眠代码零漂移 = pre.3 = 1.4.23）。

        内部族方案：西文槽 @font-face 挂 INTERNAL_FAMILY，CJK 槽挂 INTERNAL_FAMILY_CJK；
        西文槽剔字且 CJK 槽空时，西文字体的完整版 face 额外挂 INTERNAL_FAMILY_FULL
        占据栈的 CJK 位置（@font-face 真绑定，不依赖按名系统字体解析）。
        字体栈 = [西文族, CJK族(仅分槽开), Full族(仅兜底激活), ...chain]。chain 已按
        开关拼好（分槽开时含 "Motiva Sans" —— Steam 自带字体，PUA 图标字形在它里面，
        Steam 改名时这里与 _fallback_families 要跟着调整）。
        族名必须与模块级常量一致，漏一处会出现「payload 说 A、CSS 里叫 B」。
        """
        # mime→format 映射唯一来源（后端）。前端 dist/index.js 的 FP_PREVIEW_MIME_FORMAT
        # 与此对应：新增格式时两处同改。
        fmt_of = {
            "font/woff2": "woff2",
            "font/woff": "woff",
            "font/otf": "opentype",
            "font/ttf": "truetype",
        }

        def face_rule(internal, url, mime, weight):
            return (
                f"@font-face{{font-family:\"{internal}\";font-style:normal;font-weight:{weight};"
                f"font-display:swap;src:url(\"{url}\") format(\"{fmt_of.get(mime, 'truetype')}\");}}"
            )

        lines = [face_rule(INTERNAL_FAMILY, url, mime, weight) for url, mime, weight in latin_faces]
        lines.extend(face_rule(INTERNAL_FAMILY_CJK, url, mime, weight) for url, mime, weight in cjk_faces)
        lines.extend(face_rule(INTERNAL_FAMILY_FULL, url, mime, weight) for url, mime, weight in full_faces)
        stack = []
        if latin_faces:
            stack.append(f'"{INTERNAL_FAMILY}"')
        if cjk_faces:
            stack.append(f'"{INTERNAL_FAMILY_CJK}"')
        if full_faces:
            stack.append(f'"{INTERNAL_FAMILY_FULL}"')
        stack += [
            name if name in ("system-ui", "sans-serif", "serif", "monospace") else f'"{name}"'
            for name in chain
        ]
        # 用 html body / html body * 而不是 body / body *：
        # 与 tvdeck 这类主题的 `html, body, body *` 同为 !important 时，
        # 靠更高的特异性胜出，不依赖样式注入先后顺序。
        rule = ":root, html body, html body * { font-family: " + ", ".join(stack) + " !important;"
        if synth_none:
            # 禁用假加粗（已独立于分槽主开关，无条件生效）：
            # 只关字重合成，不碰斜体合成（font-synthesis-style 一律不动）
            rule += " font-synthesis-weight: none !important;"
        rule += " }"
        lines.append(rule)
        return "\n".join(lines)

    def _css_for(self, tab):
        """per-tab CSS 调度：按 tab 名归属页面取该页 CSS（_page_of_tab）。

        pre.4 常驻化：区域路径 4 页全覆盖，每页一份 build_region_css 产物，同一
        tab 只注入一份最终 CSS（设计 §6.4/§8.3：与休眠的兼容 CSS 不同时叠加）；
        页面键缺失时回落 self._css（= main 页产物，防御分支）。"""
        page = _page_of_tab(tab)
        css = self._css_pages.get(page)
        return css if css else self._css

    async def _inject_main(self, source="user"):
        """主界面标题稳定，直接按候选注入。返回是否成功。

        source 决定成功时写哪个记账字段，见 _mark_inject。
        """
        if not self._css or "main" in self._hit:
            return "main" in self._hit
        candidates = list(TARGETS[0][2])
        # _cef_titles 内部是同步 urlopen（最多 3 个端口 × 0.5 s），必须挪出事件循环
        titles = await asyncio.to_thread(_cef_titles)
        if titles is None:
            # CEF 是硬前提（Decky Loader 自身就依赖它），拿不到 tab 列表只可能是调试口尚未就绪。
            # 不再按固定标题盲试，交给注入窗口退避重试，避免对不存在的 tab 发注定失败的 RPC。
            return False
        # 只在列表里真实存在的候选里挑，避免对不存在的 tab 发注定失败的 RPC
        candidates = [tab for tab in candidates if tab in titles]
        if "Steam" in candidates and "Steam 大屏幕模式" not in titles:
            log("CEF 列表里只有桌面 Steam tab（未见大屏 tab），按桌面注入")
        for tab in candidates:
            css_id = await asyncio.to_thread(_replace_css, tab, self._css_for(tab))
            if css_id:
                self._hit["main"] = {"tab": tab, "css_id": css_id, "alive": True}
                log(f"已注入 main -> {tab}")
                self._mark_inject(True, source)
                return True
        return False

    async def _inject_dynamic(self, key, source="user"):
        """QAM / MainMenu：标题带 uid，先按已知 uid 试，不行再扫。"""
        if not self._css or key in self._hit:
            return key in self._hit
        prefix = DYNAMIC_PREFIX[key]
        if self._uid:
            tab = f"{prefix}{self._uid}"
            css_id = await asyncio.to_thread(_replace_css, tab, self._css_for(tab))
            if css_id:
                self._hit[key] = {"tab": tab, "css_id": css_id, "alive": True}
                log(f"已注入 {key} -> {tab}")
                self._mark_inject(True, source)
                return True

        seen_uid = self._uid
        async with self._uid_mutex():
            if self._uid and self._uid != seen_uid:
                # 另一个目标刚发现新 uid，直接复用
                uid = self._uid
            else:
                uid = await asyncio.to_thread(_scan_uid, prefix)
        if not uid:
            # 同一次注入周期里只保留第一条「没扫到」：随退避重试 / 另一个动态目标失败时不再重复刷
            if not self._scan_miss_logged:
                self._scan_miss_logged = True
                log(f"没扫到 {prefix}* 的 tab（Steam 可能不在大屏模式）")
            return False
        self._uid = uid
        state = read_state()
        state["uid"] = uid
        write_state(state)
        tab = f"{prefix}{uid}"
        css_id = await asyncio.to_thread(_replace_css, tab, self._css_for(tab))
        if css_id:
            self._hit[key] = {"tab": tab, "css_id": css_id, "alive": True}
            log(f"已注入 {key} -> {tab}（uid 发现 {uid}）")
            self._mark_inject(True, source)
            return True
        return False

    async def _teardown_region_all(self):
        """1.4.26 _teardown_all 的 pre.5 等价物：常驻化后区域路径的统一拆卸。

        差异（vs 1.4.26 _teardown_all）：多停弹窗监听（1.4.26 时代 toast 注入
        是 1.4.19+ 加的，其 _teardown_all 实际也含 _stop_toast_watcher——见
        _unload 的同款序列）；多清 _css_pages（pre.5 四页 CSS 记账）。其余逐字
        对齐：_cancel_dyn → _stop_window → _remove_all → 清内存态。返回移除
        的样式条数。不停字体服务（调用方决定——reset 停，_unload 也停）。"""
        plugin = _bind(self)
        await plugin._stop_toast_watcher()
        await plugin._cancel_dyn()
        await plugin._stop_window()
        removed = await plugin._remove_all()
        plugin._css = None
        plugin._css_pages = {}
        plugin._family = None
        plugin._detail = {}
        return removed

    async def _remove_all(self):
        items = list(self._hit.items())
        self._hit = {}
        toasts = list(self._toasts.items())
        self._toasts = {}
        self._toast_ids = {}
        jobs = [
            asyncio.to_thread(_remove_css, item["tab"], item["css_id"])
            for _key, item in items
        ]
        jobs.extend(asyncio.to_thread(_remove_css, tab, css_id, True) for tab, css_id in toasts)
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        return len(items) + len(toasts)

    # ---- notificationtoasts_* 弹窗：CEF 事件监听注入 ----

    def _start_toast_watcher(self):
        if self._toast_task is not None and not self._toast_task.done():
            return
        self._toast_task = asyncio.create_task(self._toast_watcher())

    async def _stop_toast_watcher(self):
        task, self._toast_task = self._toast_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _toast_watcher(self):
        """浏览器级 CEF websocket：弹窗窗口一出现即注入当前字体 CSS。

        纯事件驱动（targetCreated / targetInfoChanged / targetDestroyed），无轮询；
        连接断开按 TOAST_WS_BACKOFF 退避重连，任何失败都不影响主注入流程。
        """
        try:
            import aiohttp
        except Exception:
            log("弹窗监听需要 aiohttp，当前运行环境缺少，已停用（不影响其它注入）")
            return
        session = aiohttp.ClientSession()
        try:
            attempt = 0
            while True:
                port = _CEF_CACHE.get("port") or _cef_port_hint()[0]
                ws_url = None
                if port:
                    try:
                        timeout = aiohttp.ClientTimeout(total=3)
                        async with session.get(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as res:
                            data = await res.json()
                        ws_url = data.get("webSocketDebuggerUrl")
                    except Exception:
                        ws_url = None
                if not ws_url:
                    await asyncio.sleep(TOAST_WS_BACKOFF[min(attempt, len(TOAST_WS_BACKOFF) - 1)])
                    attempt += 1
                    continue
                try:
                    async with session.ws_connect(ws_url, timeout=5) as ws:
                        attempt = 0
                        log("弹窗监听：已连接 CEF 浏览器事件流")
                        await ws.send_json({"id": 1, "method": "Target.setDiscoverTargets",
                                            "params": {"discover": True}})
                        async for msg in ws:
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                    break
                                continue
                            try:
                                data = msg.json()
                            except Exception:
                                continue
                            await self._on_cef_event(data)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log(f"弹窗监听：连接中断（{exc}），准备重连")
                await asyncio.sleep(TOAST_WS_BACKOFF[min(attempt, len(TOAST_WS_BACKOFF) - 1)])
                attempt += 1
        finally:
            await session.close()

    async def _on_cef_event(self, data):
        # 事件处理自隔离：任何异常只丢这一条事件并记日志，绝不冒泡到 WS 循环
        # （冒泡会被通用 except 误判为"连接中断"而断线重连）。
        try:
            if not isinstance(data, dict):
                return
            method = data.get("method")
            params = data.get("params") or {}
            if method == "Target.targetDestroyed":
                # targetDestroyed 的 targetId 直接挂在 params 下，没有 targetInfo
                destroyed_id = params.get("targetId")
                old = self._toast_ids.pop(destroyed_id, None) if destroyed_id else None
                if old and old in self._toasts:
                    css_id = self._toasts.pop(old)
                    await asyncio.to_thread(_remove_css, old, css_id, True)
                return
            info = params.get("targetInfo") or {}
            target_id = info.get("targetId")
            title = info.get("title") or ""
            if info.get("type") != "page" or not title.startswith(TOAST_TAB_PREFIX):
                return
            # 同一 targetId 的标题换了（如 notificationtoasts_1 → _2）：旧记录拆掉重注
            old_title = self._toast_ids.get(target_id)
            if old_title and old_title != title and old_title in self._toasts:
                css_id = self._toasts.pop(old_title)
                await asyncio.to_thread(_remove_css, old_title, css_id)
            self._toast_ids[target_id] = title
            await self._inject_toast_tab(title)
        except Exception as exc:
            log(f"CEF 事件处理异常（连接保持）: {exc!r}")

    async def _inject_toast_tab(self, tab):
        if not self._css or tab in self._toasts:
            return
        css_id = await asyncio.to_thread(_replace_css, tab, self._css_for(tab))
        if css_id:
            self._toasts[tab] = css_id
            log(f"已注入弹窗 -> {tab}")

    def _uid_mutex(self):
        if self._uid_lock is None:
            self._uid_lock = asyncio.Lock()
        return self._uid_lock

    # ---- UI 模式事件：有界注入窗口 ----
    # 只有前端的 UI 模式事件（大屏 4 / 桌面 7）和用户动作会开窗口；
    # 窗口之外后台没有任何自己醒来干活的东西。

    async def on_ui_mode_changed(self, mode=None):
        """前端订阅到 Steam UI 模式变化时调用（前端已过滤成 4 / 7）。

        退出大屏幕（UI_MODE_DESKTOP = 7）不做检测 / 自动补注：桌面侧不注入，
        事件直接忽略；进大屏（4，含模式未知）与用户动作的注入行为不变。
        """
        plugin = _bind(self)
        try:
            value = int(mode)
        except (TypeError, ValueError):
            value = None
        if value == UI_MODE_DESKTOP:
            log("收到 UI 模式变化事件：7（退出大屏），已按设置忽略，不做桌面补注入")
            return {"ok": True, "mode": value, "ignored": True}
        log(f"收到 UI 模式变化事件：{value}，{WINDOW_DELAY:.0f} s 后开始补注入")
        await plugin._start_inject_window(value)
        return {"ok": True, "mode": value}

    async def _start_inject_window(self, mode=None):
        """取消旧窗口，按当前模式开一个新的有界注入窗口。

        UI 模式事件可能连发：开窗必须串行，否则两个窗口会各写一份样式并存。
        """
        async with self._window_mutex():
            await self._stop_window()
            if not self._css:
                log("注入窗口：当前没有已选字体，跳过")
                return
            self._uid_mutex()
            self._window_task = asyncio.create_task(self._inject_window(mode))

    def _window_mutex(self):
        if self._window_lock is None:
            self._window_lock = asyncio.Lock()
        return self._window_lock

    def _apply_mutex(self):
        if self._apply_lock is None:
            self._apply_lock = asyncio.Lock()
        return self._apply_lock

    async def _stop_window(self):
        task = self._window_task
        self._window_task = None
        if task is not None and not task.done():
            log("注入窗口：提前结束（新的模式变化 / 用户动作 / 卸载或重置），取消")
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _inject_window(self, mode):
        """一次模式变化后的有界补注入，成功即停，最长 WINDOW_TOTAL 秒。"""
        started = time.monotonic()
        keys = self._window_targets(mode)
        try:
            await asyncio.sleep(WINDOW_DELAY)
            self._scan_miss_logged = False  # 每个窗口内最多一条「没扫到」
            self._dead_tabs.clear()
            attempt = 0
            while True:
                missing = await self._window_pass(keys)
                elapsed = time.monotonic() - started
                if not missing:
                    # 计时基准是本窗口开始那一刻（收到模式变化事件时），不是插件进程启动
                    log(f"{len(keys)} 个目标全部注入完成，用时 {elapsed:.2f} 秒")
                    return
                if elapsed >= WINDOW_TOTAL:
                    why = _CEF_CACHE.get("why") or "无"
                    log(f"注入窗口到期（{elapsed:.1f} s），仍未注入 {','.join(missing)}，本次放弃，调试口：{why}")
                    return
                delay = WINDOW_BACKOFF[min(attempt, len(WINDOW_BACKOFF) - 1)]
                attempt += 1
                if elapsed + delay > WINDOW_TOTAL:
                    delay = max(WINDOW_TOTAL - elapsed, 0.0)
                # 只读 _window_pass 刚写下的快照，不再额外探测（多一次 _cef_fetch 要多耗 0.5~1.5 s）：
                # tabs 为 None 是「CEF 根本不通」，非 None 是「CEF 通但目标 tab 还没建好」，
                # 两种卡法分开记，用户看日志就能判断该去开调试口还是该等一下。
                if _CEF_CACHE.get("tabs") is None:
                    why = _CEF_CACHE.get("why") or "调试端口无响应"
                    log(f"注入窗口：CEF 调试口尚未就绪（{why}），{delay:.1f} s 后重试（第 {attempt} 次）")
                else:
                    log(f"注入窗口：{','.join(missing)} 未注入，{delay:.1f} s 后重试（第 {attempt} 次）")
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"注入窗口异常: {exc}")

    @staticmethod
    def _window_targets(mode):
        """大屏模式（UI_MODE_BIG_PICTURE = 4，含模式未知）三个目标都要；桌面（7）只要主窗口。"""
        if mode == UI_MODE_DESKTOP:
            return ["main"]
        return [key for key, _label, _candidates in TARGETS]

    async def _window_pass(self, keys):
        """一轮全量注入，返回仍未成功的目标 key。"""
        results = await asyncio.gather(
            *(self._window_target(key) for key in keys), return_exceptions=True
        )
        missing = []
        for key, res in zip(keys, results):
            if isinstance(res, Exception):
                log(f"注入窗口：{key} 异常 {res}")
                missing.append(key)
            elif not res:
                missing.append(key)
        return missing

    async def _window_target(self, key):
        """窗口内的单个目标：样式还在就不重复注入，随页面丢了才按当前实例补注入。"""
        item = self._hit.get(key)
        if item is not None:
            # 同上：_cef_titles 是同步 urlopen，放到线程里跑，避免卡住事件循环
            titles = await asyncio.to_thread(_cef_titles)
            if titles is not None and item["tab"] not in titles:
                # tab 已经不在了：不必再发注定超时的 RPC，直接走补注入
                self._hit.pop(key, None)
                item = None
            if item is not None:
                if item["tab"] in self._dead_tabs:
                    # 本事件已确认死亡（execute_in_tab 明确 not found），跳过重复验活，
                    # 省掉重复失败 RPC 的开销
                    self._hit.pop(key, None)
                    item = None
                else:
                    alive = await asyncio.to_thread(_style_exists, item["tab"], item["css_id"])
                    if alive is True:
                        item["alive"] = True
                        return True
                    if alive is None:
                        # 读不到就当作页面还没建完：保留记录、不重复注入，下一轮再验
                        return False
                    # alive is False 意味着 execute_in_tab 失败且文本含 not found，不是猜的：
                    # 记入本事件死亡名单，后续轮次不再重复验活
                    self._dead_tabs.add(item["tab"])
                    log(f"{key} 的样式随页面重建丢了（{item['tab']}），重新注入")
                    self._hit.pop(key, None)
        if key == "main":
            return await self._inject_main("heal")
        return await self._inject_dynamic(key, "heal")

    def _payload(self) -> "StatePayload":
        targets = []
        for key, label, _candidates in TARGETS:
            item = self._hit.get(key)
            # 「已注入」= 有记录 + 上一轮复核仍存活 + 不是兜底 tab
            fallback = bool(item) and item["tab"] in FALLBACK_TABS
            targets.append(
                {
                    "key": key,
                    "label": label,
                    "tab": item["tab"] if item else None,
                    "ok": bool(item) and not fallback and item.get("alive", True),
                    "fallback": fallback,
                }
            )
        cef = {"port": None, "tabs": None, "error": ""}
        # 只读已有快照：抓取由插件加载和注入窗口负责
        tabs = _CEF_CACHE.get("tabs")
        cef["port"] = _CEF_CACHE.get("port")
        if tabs is None:
            cef["error"] = _CEF_CACHE.get("why") or "CEF 调试口尚未就绪"
        else:
            cef["tabs"] = len(tabs)
        state = read_state()
        favorites = _clean_favorites(state)
        inject_level, inject_stamp = _inject_status(state)
        # 区域模式状态块（Phase 2 契约，与前端 JSDoc 单点同步）：pre.4 常驻化后
        # mode 恒 true（字段保留 schema 兼容；state 键 region_mode 已退役，不读
        # 不删）；global/pages 为 normalize 后文档（结构损坏时 None，不伪造配置），
        # global.body 声明值现读兼容槽合成（方案 B，浅拷贝注入不落盘）；
        # heading_fallback 取最近一次区域准备的 main 页标记（修订 1 显式提示，
        # 禁止静默失效）；registry_version 取代码内常量（修订 4）。
        region_norm, _region_notes = normalize_region_profiles(state)
        if region_norm is not None:
            # 增补范围 F1：payload 的 global/pages 取展示视图（声明值原样保留 +
            # global.body 现读合成底座）——压制只作用于 resolve 视图层
            # （_prepare_region / _config_state 的 effective），前端据
            # family/family_cjk/cjk_split × 声明值自行推导压制态
            # （F3「被面板覆盖」badge / F4 压制计数）
            region_norm = _profiles_with_compat_body(state, region_norm,
                                                     suppress_explicit=False)
        region = {
            "mode": True,  # 常驻化：区域注入恒开（字段保留 schema 兼容）
            "schema_version": REGION_SCHEMA_VERSION,
            "global": region_norm["global"] if region_norm else None,
            "pages": region_norm["pages"] if region_norm else None,
            "heading_fallback": bool(self._detail.get("heading_fallback")),
            "registry_version": SELECTOR_REGISTRY_VERSION,
        }
        # 桌面配置器（探针）：开关状态 + 配置页完整 URL（开且 FontServer 在跑才有值；
        # 面板状态行直接展示这个 URL）。token 复用 FontServer 自身令牌（与字体 URL 同源）。
        # pre.5 常驻化：恒开启（desktop_config state 键退役，region_mode 同款先例）。
        desktop_config = True
        config_url = None
        if self._server.running:
            config_url = f"http://127.0.0.1:{self._server.port}/config/?token={self._server.token}"
        # 分槽开关状态：family_cjk 取 state 原值（主开关关闭时槽位即被清空，重开后为跟随系统），
        # 子开关默认值与 _prepare 同口径（synth_weight_none 缺省=开）
        return {
            "ok": True,
            "inject_level": inject_level,
            "inject_text": inject_stamp,
            "heal_text": _heal_stamp(state),
            "mode": MODE_EXTRACT,
            "family": self._family,
            "family_cjk": state.get("family_cjk"),
            "has_css": bool(self._css),
            "targets": targets,
            "server": {"running": self._server.running, "port": self._server.port},
            "woff2_ok": bool(_FT_CACHE.get("brotli_ok", False)),
            "fallback": self._detail.get("fallback", []),
            "zh": self._detail.get("zh"),
            "regular": self._detail.get("regular"),
            "medium": self._detail.get("medium"),
            "bold": self._detail.get("bold"),
            "cjk": self._detail.get("cjk"),
            "cjk_split": bool(state.get("cjk_split")),
            "synth_weight_none": bool(state.get("synth_weight_none", True)),
            "preview": bool(_preview_level_of(state) != 0),
            "preview_level": _preview_level_of(state),
            "expand_level": _expand_level_of(state),
            "preview_cache_mb": _preview_cache_mb_of(state),
            "region": region,
            "desktop_config": desktop_config,
            "config_url": config_url,
            "strip": self._detail.get("strip") or {"done": False, "fallback": False},
            "full_backfill": bool(self._detail.get("full_backfill")),
            "uid": self._uid,
            "favorites": favorites,
            "history": list(state.get("history") or []),
            "cef": cef,
        }


def _bind(obj):
    """Decky 3.3.1 的生命周期回调可能把类本身当 self 传进来，统一回落到实例。"""
    global _LIVE
    if isinstance(obj, Plugin):
        return obj
    if _LIVE is None:
        _LIVE = Plugin()
    return _LIVE
