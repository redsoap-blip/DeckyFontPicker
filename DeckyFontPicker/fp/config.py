from __future__ import annotations

import os
import re
import sys
import threading

HOME = os.path.expanduser("~")


PLUGIN_DIR = os.environ.get("DECKY_PLUGIN_DIR") or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))
)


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


FC_FORMAT = "%{family}\t%{style}\t%{weight}\t%{file}\t%{index}\t%{fontformat}\t%{lang}\t%{spacing}\t%{charset}\t%{slant}\n"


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


CACHE_EXTS = (".ttf", ".otf", ".woff", ".woff2")


# 预览子集缓存：只保留字节上限，不再限制文件数（低配机预热几十个字体时，
# 40 文件上限会把一部分挤出缓存、反复冷抽面）。字节上限默认 8MB，高级分区
# 滑块可在 1-30MB 间调节，state 的 preview_cache_mb 为准。
PREVIEW_CACHE_DEFAULT_MB = 8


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


# 内部 family 名：注入时用它承载 @font-face，重新注入时旧的会被整体替换。
# 分槽注入用双族：西文槽挂 INTERNAL_FAMILY，CJK 槽挂 INTERNAL_FAMILY_CJK。
# 兜底内部族：西文槽剔字且 CJK 槽空时，西文字体的完整版 face 以这个族名
# 回填栈的 CJK 位置（@font-face 真绑定，不依赖按名系统字体解析）；
# 文件与西文槽共用同一份，不新增缓存命名。
# _build_css 一律引用这些常量（不写字面量）、payload 也从这里取，两处不会漂移。
INTERNAL_FAMILY = "DeckyFontPicker"


INTERNAL_FAMILY_CJK = "DeckyFontPicker-CJK"


INTERNAL_FAMILY_FULL = "DeckyFontPicker-Full"


STEAM_UI_FONT = "Motiva Sans"  # Steam 自带 UI 字体名，仅作回退链中的原生字体名保留。改名时改这一处，


# 列表样张懒加载：行内 / 展开块四语言样张用到的全部字符。后端按这张表把每个字体
# 抽成只含样张字形的极小子集（几 KB），经 FontServer 以 @font-face 提供给前端。
# Steam CEF 跑在 pressure-vessel 沙箱里，按 family 名引用系统字体一律 fallback，
# 只有 @font-face + 127.0.0.1 URL 这种真绑定才生效（当前全局注入已实证）。
# 子集产物放 CACHE_DIR/preview/ 子目录：主 face 的 9 文件 LRU 只扫 CACHE_DIR 顶层，
# 不会误删预览子集，预览子集也不占用那 9 个名额。
# 与前端 dist/index.js 的 SAMPLES 常量互指：改样张文本必须同步本字符表，
# 并让预览子集缓存键带上地区变体（_subset_preview_face 的 #pv2#变体 盐）。
PREVIEW_SAMPLE_CHARS = (
    "The quick brown fox jumps over 0123"
    "永和九年 岁在癸丑 汉字预览"
    "永和九年 歲在癸丑 漢字預覽"
    "いろはにほへと 漢字カタカナ"
    "다람쥐 헌 쳇바퀴 한글"
)


PREVIEW_CACHE_SUBDIR = "preview"


# 方案 D：西文槽剔字掩码（基线版）。西文 face 的 cmap 命中这些区间时，
# 用 fontTools subset 剔除后再注入，保证字体栈里西文槽不会抢走中日韩字形。
# 区间由原 B 方案 CJK 表扩充而来；v2 实机修订：补入谚文字母等相邻区——
# 实测谚文音节被剔后，HarfBuzz 会用保留的谚文字母（ㄷㅏㄴ）分解渲染「한」，
# 以栈首身份遮住 CJK 槽/Full 回填，故字母区必须一并剔掉。
# 2026-12-13 实测修订：PUA 不再剔除——用户字体自带的图标字形须保留；
# Steam 自身图标由 SVG/role=img 承载，不受 font-family 影响；
# Motiva Sans 经实测 cmap 无 PUA，不能作为图标回退来源。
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
]


# 剔字掩码版本：掩码内容变更（如 v2 补入谚文字母区、v3 移除 PUA 段）时 +1，
# 产物文件名随之变化，旧产物自然失效并按陈旧缓存清理，不需要手工清缓存
LATIN_STRIP_MASK_VERSION = 3


# 方案 E：脚本隔离 unicode-range。分槽模式下给 CJK @font-face 限定 CJK 字符区间、
# 给西文 @font-face 限定非 CJK 区间，保证西文与 CJK 在 CSS 层逐码位真实独立，
# 不依赖字体自身是否包含另一脚本的字形。与 LATIN_STRIP_RANGES_BASE 分开维护：
# 后者是字体子集剔字掩码（带缓存版本），前者只决定字符归属。
CJK_SCRIPT_RANGES = (
    (0x1100, 0x11FF),  # 谚文字母
    (0x2E80, 0x2FFF),  # CJK 部首补充、康熙部首、表意文字描述符
    (0x3000, 0x33FF),  # CJK 符号标点、假名、注音、谚文兼容字母、笔画、带圈 CJK、CJK 兼容
    (0x3400, 0x4DBF),  # CJK 扩展 A
    (0x4E00, 0x9FFF),  # CJK 统一表意文字
    (0xA960, 0xA9DF),  # 谚文字母扩展 A/B
    (0xAC00, 0xD7FF),  # 谚文音节 + 谚文字母扩展 B
    (0xF900, 0xFAFF),  # CJK 兼容表意文字
    (0xFE10, 0xFE1F),  # 竖排形式
    (0xFE30, 0xFE6F),  # CJK 兼容形式 + 小号变体
    (0xFF00, 0xFFEF),  # 全角/半角形式
    (0x16FE0, 0x16FFF),  # 表意符号与标点
    (0x1AFF0, 0x1B16F),  # 假名扩展 + 假名补充
    (0x1F200, 0x1F2FF),  # 带圈表意补充
    (0x20000, 0x323AF),  # CJK 扩展 B~H
)

# PUA 不是西文也不是 CJK 文本；两侧都保留，让用户字体里的图标字形仍能兜底命中。
_PUA_RANGES = (
    (0xE000, 0xF8FF),
    (0xF0000, 0xFFFFD),
    (0x100000, 0x10FFFD),
)


def _merge_ranges(ranges):
    """区间排序并合并重叠/相邻段，返回 tuple[(start, end)]。"""
    items = sorted((int(a), int(b)) for a, b in ranges if int(a) <= int(b))
    merged = []
    for start, end in items:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _complement_ranges(ranges, upper=0x10FFFF, excluded=()):
    """返回 [0, upper] 内不属于 ranges/excluded 的补集区间（合并相邻段）。"""
    blocked = _merge_ranges(tuple(ranges) + tuple(excluded))
    out = []
    cursor = 0
    for start, end in blocked:
        if end < 0 or start > upper:
            continue
        if start > cursor:
            out.append((cursor, min(start - 1, upper)))
        cursor = max(cursor, end + 1)
        if cursor > upper:
            break
    if cursor <= upper:
        out.append((cursor, upper))
    return tuple(out)


def _format_unicode_range(ranges):
    """区间列表 → CSS unicode-range 值（不含属性名）。"""
    parts = []
    for start, end in _merge_ranges(ranges):
        if start == end:
            parts.append(f"U+{start:X}")
        else:
            parts.append(f"U+{start:X}-{end:X}")
    return ",".join(parts)


CJK_FACE_RANGES = _merge_ranges(CJK_SCRIPT_RANGES + _PUA_RANGES)
LATIN_FACE_RANGES = _complement_ranges(
    CJK_SCRIPT_RANGES, excluded=((0xD800, 0xDFFF),))  # 排除代理区
CJK_FACE_UNICODE_RANGE = _format_unicode_range(CJK_FACE_RANGES)
LATIN_FACE_UNICODE_RANGE = _format_unicode_range(LATIN_FACE_RANGES)


# 三个注入目标。
# 主界面标题是稳定的；QuickAccess / MainMenu 在 Steam 里永远带动态后缀
# （实测 QuickAccess_uid2 … QuickAccess_uid236，随 CEF 上下文创建自增），
# 所以这两个目标需要先发现当前 uid，再用 "QuickAccess_uid<uid>" 精确注入。
# 桌面主窗口标题（Steam / SP）已从 main 候选中移除，避免桌面模式被误注入；
# 大屏标题候选仍需随 Steam 语言/版本同步。
TARGETS = [
    ("main", "Home", ["Steam 大屏幕模式", "Steam Big Picture Mode"]),
    ("menu", "MainMenu", []),
    ("qam", "QuickAccess", []),
]


DYNAMIC_PREFIX = {"menu": "MainMenu_uid", "qam": "QuickAccess_uid"}


# 兜底 tab：注入成功也不代表大屏界面真的用上了样式，状态里一律不算「已注入」。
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


_FAMILY_CACHE = {"at": 0.0, "data": None, "lock": threading.Lock()}


# 无样张字形字体的负缓存：键 (file, index) → 该 face 是否与样张字符集无交集。
# 生命周期 = 插件进程，与预览子集缓存键 sha1(file#index#pv2) 的陈旧性语义一致：
# 都不随字体文件中途变更而失效（进程内文件被替换的概率可忽略）。fail-open
# （读取异常视为有字形）与 charset 纯区间路径的判定结果同样入缓存——同一 face
# 反复判定没有意义。
_PREVIEW_NO_GLYPH_FACES = {}


# token 缓存：每次 RPC 都重新取一次会让请求数翻倍（320 次扫描 = 640 个请求）
_TOKEN_CACHE = {"value": None, "at": 0.0, "lock": threading.Lock()}


# 同一 tab 的注入 / 移除必须串行，避免并发下写出两个 style 元素、丢掉一个 css_id
_TAB_LOCKS = {}


_TAB_LOCKS_GUARD = threading.Lock()


# 我们在每个 tab 里写过、还未移除的 style（tab -> {css_id: True}）。
# 由工作线程在写成功后立即记账：协程被取消也不会丢掉已写入那份的 css_id。
_OWNED = {}


_FT_CACHE = {"at": 0.0, "ok": False, "version": None, "brotli_ok": False}


# 预览字体请求统计：按（字体服务端口 + family）记录 get_preview_font 调用次数与结果
_PREVIEW_STATS = {"lock": threading.Lock(), "calls": {}}


STATE_VERSION = 1  # state.json 结构版本号；无 _v 或低于此值视为旧档


# --------------------------------------------------------------------------- #
# 自定义槽 i18n（规格 §7.2）
#
# 唯一数据源：editor.py 在 serve_config 返回页面前把本表 json.dumps 注入前端
# `var SLOT_I18N = ...;`（并把 < 转义为 \u003c，防 </script> 提前闭合）。
# 前端 JS 不再硬编码文案表；新增 / 修改文案只改这里即可同时生效前端。
# 键集合 = 原前端 JS 表（98 键，文案以前端为准）+ config 旧表独有的后端键
# （slot.sample.* 等，供 slot_text / 后端错误信息使用）。
# 回退链固定为「当前语言 → en → key 本身」，key 作最终回退，永不空白。
# 只新增键，不触碰上面的剔字掩码 / 字体链 / 注入常量。
# --------------------------------------------------------------------------- #

SLOT_I18N = {
    "zh-CN": {
        "slot.title": "自定义槽",
        "slot.add": "添加自定义槽",
        "slot.addFromPreset": "从预设库添加",
        "slot.rebuildBuiltin": "一键重建内置槽",
        "slot.name": "名称",
        "slot.enabled": "启用",
        "slot.selector": "selector",
        "slot.selectorEdit": "编辑 selector",
        "slot.selectorHint": "每行一条 CSS selector；逗号分隔的列表会在生成时逐项拆分。禁止 { } ; @ 等规则注入字符。",
        "slot.selectorEmpty": "暂无 selector（该槽不会生成规则）",
        "slot.selectorInsert": "插入预设",
        "slot.fontLatin": "西文",
        "slot.fontCjk": "中日韩",
        "slot.chooseFont": "选择字体",
        "slot.clearFont": "清除",
        "slot.clearFontFor": "清除{0}",
        "slot.priority": "优先级",
        "slot.descendants": "包含后代",
        "slot.pageScope": "页面作用域",
        "slot.scriptSplit": "本槽脚本覆盖",
        "slot.inherit": "继承全局",
        "slot.splitOn": "分脚本",
        "slot.splitOff": "不分脚本",
        "slot.italic": "斜体",
        "italic": "斜体",
        "subItalic": "斜体",
        "slot.builtin": "内置",
        "slot.origin.preset": "预设",
        "slot.origin.user": "自建",
        "slot.verify.precise": "精确命中",
        "slot.verify.mishit": "误伤候选",
        "slot.verify.unverified": "未验证",
        "slot.baseSuppressed": "全局字体压制中",
        "slot.native": "Steam 原生",
        "slot.empty": "还没有槽，添加一个或先从预设库选择。",
        "slot.moveUp": "上移",
        "slot.moveDown": "下移",
        "slot.delete": "删除",
        "slot.deleteConfirm": "确定删除这个槽？可从右侧区域库重新添加。",
        "slot.resetAll": "重置所有页面",
        "slot.resetPage": "重置本页",
        "slot.resetAllDone": "已重置所有页面槽字体，全局字体保留",
        "slot.resetPageDone": "已重置本页槽字体",
        "slot.resetDefault": "重置默认",
        "slot.resetDefaultDone": "已重置默认页字体",
        "slot.defaultTitle": "默认字体",
        "slot.defaultHint": "默认页只配置一套默认字体：其他页面的槽位未设置某脚本字体时跟随这里的设置；槽自身已设置的字体会覆盖默认，未设置的脚本继续跟随默认。",
        "slot.defaultInherited": "跟随默认页字体",
        "slot.preview": "预览",
        "slot.advanced": "高级",
        "slot.hideAdvanced": "收起高级",
        "slot.selectorCount": "共 {n} 条",
        "slot.selectorInvalid": "含非法字符 { } ; @，已忽略该行",
        "slot.presetTitle": "从预设库添加",
        "slot.presetAdd": "添加所选",
        "slot.presetHint": "预设来自实测证据，默认不启用；添加后可自行调整。",
        "zoneLib.title": "注入区域库",
        "zoneLib.hint": "点击 ＋ 添加到槽列表，添加后在左侧卡片查看与预览",
        "zoneLib.hintPage": " 的注入区域，点 ＋ 加入",
        "zoneLib.emptyPage": "此页面暂无可用区域预设",
        "zoneLib.add": "＋",
        "zoneLib.added": "✓",
        "zoneLib.empty": "暂无可用区域预设",
        "zoneLib.groupAny": "通用",
        "zoneLib.defaultHint": "默认页只配置默认字体",
        "zoneLib.defaultEmpty": "默认页只配置默认字体，无需添加槽位",
        "slot.allPages": "所有页面",
        "slot.save": "保存",
        "slot.cancel": "取消",
        "slot.addDone": "已添加槽",
        "err.badSlotId": "槽 id 非法",
        "err.builtinImmutable": "内置槽不可变",
        "err.emptySelector": "selector 不能为空",
        "err.badPageScope": "页面作用域非法",
        "config.export": "导出配置",
        "config.import": "导入配置",
        "config.exportTip": "导出收藏 / 历史 / 字体等用户配置到 JSON 文件",
        "config.importTip": "从 JSON 备份恢复用户配置（导入前自动备份当前配置）",
        "config.exported": "配置已导出",
        "config.imported": "配置已导入",
        "config.importedBackup": "配置已导入，原配置已备份到 ",
        "config.exportFailed": "导出配置失败",
        "config.badJson": "配置文件解析失败：不是合法 JSON",
        "config.readFailed": "读取配置文件失败",
        "config.updateMap": "更新 UI 映射",
        "config.updateMapTip": "从 DeckThemes 拉取最新 CSS class 翻译表并重新生成槽 CSS；Steam 更新后槽失效时点这里",
        "config.updatingMap": "更新中…",
        "config.mapUpdatedDetail": "UI 映射已更新：{aliases} 条别名 / {components} 个组件",
        "config.copyLog": "复制日志",
        "config.copyLogTip": "复制插件最新日志尾部到剪贴板",
        "config.logCopied": "日志已复制",
        "config.logFailed": "复制日志失败",
        "config.logReadFail": "日志读取失败",
        "config.clipboardDenied": "剪贴板不可用",
        # 以下为 config.py 旧表独有、原前端 JS 表没有的后端专用键（保留原值）
        "slot.sample.builtin_body": "Last played today",
        "slot.sample.preset_game_title": "游戏名",
        "slot.sample.preset_game_time": "游戏时间 12:34",
        "slot.sample.preset_button_text": "PLAY 开始游戏",
        "slot.sample.preset_hotkey_hint": "F1 / Enter / Esc",
        "slot.sample.preset_qam_panel_title": "快速设置",
        "slot.sample.preset_qam_setting_label": "飞行模式",
        "slot.sample.preset_qam_group_title": "音频 / 其他",
        "slot.sample.preset_toast_empty": "没有新通知",
        "slot.sample.preset_bigpic_button": "更小 / 更大字体",
    },
    "en": {
        "slot.title": "Custom slots",
        "slot.add": "Add custom slot",
        "slot.addFromPreset": "Add from presets",
        "slot.rebuildBuiltin": "Rebuild built-in slots",
        "slot.name": "Name",
        "slot.enabled": "Enabled",
        "slot.selector": "selector",
        "slot.selectorEdit": "Edit selectors",
        "slot.selectorHint": "One CSS selector per line. Rule-injection chars { } ; @ are rejected.",
        "slot.selectorEmpty": "No selectors (this slot emits no rules)",
        "slot.selectorInsert": "Insert preset",
        "slot.fontLatin": "Latin",
        "slot.fontCjk": "CJK",
        "slot.chooseFont": "Choose font",
        "slot.clearFont": "Clear",
        "slot.clearFontFor": "Clear {0}",
        "slot.priority": "Priority",
        "slot.descendants": "Include descendants",
        "slot.pageScope": "Page scope",
        "slot.scriptSplit": "Script override",
        "slot.inherit": "Inherit global",
        "slot.splitOn": "Split scripts",
        "slot.splitOff": "No split",
        "slot.italic": "Italic",
        "italic": "Italic",
        "subItalic": "Italic",
        "slot.builtin": "Built-in",
        "slot.origin.preset": "Preset",
        "slot.origin.user": "Custom",
        "slot.verify.precise": "Precise",
        "slot.verify.mishit": "Mis-hit",
        "slot.verify.unverified": "Unverified",
        "slot.baseSuppressed": "Suppressed by global font",
        "slot.native": "Steam native",
        "slot.empty": "No slots yet. Add one or pick from presets.",
        "slot.moveUp": "Move up",
        "slot.moveDown": "Move down",
        "slot.delete": "Delete",
        "slot.deleteConfirm": "Delete this slot? You can add it again from the zone library.",
        "slot.resetAll": "Reset all pages",
        "slot.resetPage": "Reset page",
        "slot.resetAllDone": "All page slot fonts reset; global font kept",
        "slot.resetPageDone": "This page's slot fonts reset",
        "slot.resetDefault": "Reset default",
        "slot.resetDefaultDone": "Default page fonts reset",
        "slot.defaultTitle": "Default fonts",
        "slot.defaultHint": "The Default page holds one set of default fonts: slots on other pages inherit it for any script left unset; a slot's own font overrides the default, while unset scripts still follow it.",
        "slot.defaultInherited": "Inherited from Default page",
        "slot.preview": "Preview",
        "slot.advanced": "Advanced",
        "slot.hideAdvanced": "Hide advanced",
        "slot.selectorCount": "{n} total",
        "slot.selectorInvalid": "Line ignored: illegal chars { } ; @",
        "slot.presetTitle": "Add from presets",
        "slot.presetAdd": "Add selected",
        "slot.presetHint": "Presets come from verified evidence and are disabled by default.",
        "zoneLib.title": "Injection zone library",
        "zoneLib.hint": "Click + to add a slot; view and preview it in the card after adding",
        "zoneLib.hintPage": " zones, click + to add",
        "zoneLib.emptyPage": "No presets for this page",
        "zoneLib.add": "+",
        "zoneLib.added": "✓",
        "zoneLib.empty": "No zone presets available",
        "zoneLib.groupAny": "Any page",
        "zoneLib.defaultHint": "The Default page only configures default fonts",
        "zoneLib.defaultEmpty": "The Default page only configures default fonts; no slots to add",
        "slot.allPages": "All pages",
        "slot.save": "Save",
        "slot.cancel": "Cancel",
        "slot.addDone": "Slot added",
        "err.badSlotId": "Invalid slot id",
        "err.builtinImmutable": "Built-in slot is immutable",
        "err.emptySelector": "Selector cannot be empty",
        "err.badPageScope": "Invalid page scope",
        "config.export": "Export config",
        "config.import": "Import config",
        "config.exportTip": "Export favorites / history / fonts and other user settings to a JSON file",
        "config.importTip": "Restore user settings from a JSON backup (current config is backed up first)",
        "config.exported": "Config exported",
        "config.imported": "Config imported",
        "config.importedBackup": "Config imported, previous config backed up to ",
        "config.exportFailed": "Failed to export config",
        "config.badJson": "Invalid config file: not valid JSON",
        "config.readFailed": "Failed to read config file",
        "config.updateMap": "Update UI mapping",
        "config.updateMapTip": "Fetch the latest DeckThemes CSS class translation table and regenerate slot CSS; use this when slots stop working after a Steam update",
        "config.updatingMap": "Updating…",
        "config.mapUpdatedDetail": "UI mapping updated: {aliases} aliases / {components} components",
        "config.copyLog": "Copy log",
        "config.copyLogTip": "Copy the latest plugin log tail to the clipboard",
        "config.logCopied": "Log copied",
        "config.logFailed": "Failed to copy log",
        "config.logReadFail": "Failed to read log",
        "config.clipboardDenied": "Clipboard unavailable",
        # 以下为 config.py 旧表独有、原前端 JS 表没有的后端专用键（保留原值）
        "slot.sample.builtin_body": "Last played today",
        "slot.sample.preset_game_title": "Game title",
        "slot.sample.preset_game_time": "Play time 12:34",
        "slot.sample.preset_button_text": "PLAY",
        "slot.sample.preset_hotkey_hint": "F1 / Enter / Esc",
        "slot.sample.preset_qam_panel_title": "Quick settings",
        "slot.sample.preset_qam_setting_label": "Flight mode",
        "slot.sample.preset_qam_group_title": "Audio / Other",
        "slot.sample.preset_toast_empty": "No new notifications",
        "slot.sample.preset_bigpic_button": "Smaller / Larger text",
    },
}


def slot_text(key, lang="zh-CN"):
    """取词：当前语言 → en → key 本身。key 作最终回退，永不返回空白。"""
    table = SLOT_I18N.get(lang) or SLOT_I18N["zh-CN"]
    return (table.get(key) or SLOT_I18N["en"].get(key) or key)
