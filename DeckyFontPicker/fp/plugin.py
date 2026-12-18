from __future__ import annotations

import asyncio
import copy
import json
import os
import time
import uuid

from .config import (CJK_FACE_UNICODE_RANGE, DYNAMIC_PREFIX, FALLBACK_TABS,
                     INTERNAL_FAMILY, INTERNAL_FAMILY_CJK, INTERNAL_FAMILY_FULL,
                     LATIN_FACE_UNICODE_RANGE, MODE_EXTRACT, STEAM_UI_FONT, TARGETS,
                     TOAST_TAB_PREFIX, TOAST_WS_BACKOFF, UI_MODE_DESKTOP, WINDOW_BACKOFF,
                     WINDOW_DELAY, WINDOW_TOTAL, _CEF_CACHE, _FT_CACHE, _LIVE, _PREVIEW_STATS)
from .util import (_KeyedError, _elapsed_ms, _recent_log, _require_fonttools_if_needed,
                   _fonttools_refresh, log)
from .fonts import (_fallback_families, _family_map, _pick_faces, _pick_italic_faces,
                    effective_ui_font, guard_italic_faces, list_families)
from .italic_clip import italic_clip_css
from .region import (HEADING_MODES, REGION_FALLBACK_CHAIN, REGION_IDS, REGION_PAGES,
                     SLOT_PAGE_SCOPES, REGION_SCRIPTS, build_region_css, has_declarations,
                     has_default_font, normalize_default_font,
                     normalize_heading_mode, normalize_profiles, page_of_tab,
                     prepare_region_faces, region_cache_names, region_summary,
                     resolve_page, normalize_slots, regions_to_slots, slot_cache_names,
                     slots_to_summary, prepare_slot_faces)
from .presets import CORE_PRESETS, EXTENDED_PRESETS
from .state import (_clean_favorites, _expand_level_of, _face_cache_mb_of,
                    _heal_stamp, _inject_status, _norm_face_cache_mb,
                    _norm_expand, _norm_level, _norm_preview_cache_mb,
                    _preview_cache_mb_of, _preview_level_of, _push_history,
                    _read_state_with_actions, _state_path, read_state, write_state)
from .cache import (_NoSampleGlyphs, _clear_font_cache, _ensure_font_file, _ensure_latin_file,
                    _is_cache_file, _prepare_preview_face, _prepare_preview_faces,
                    _prepare_preview_italic_faces,
                    _prune_font_cache, _prune_preview_cache, _protected_cache_files)
from .cef import (DESKTOP_CONFIG_TOKEN_KEY, FontServer, _cef_fetch, _cef_port_hint,
                  _cef_titles, _remove_css, _replace_css, _scan_uid, _style_exists)
from . import deckthemes
from .editor import config_url


# --------------------------------------------------------------------------- #
# 常驻错误（后端持久化，供面板 get_font_state 带回）
# --------------------------------------------------------------------------- #

def _set_last_error(exc, family=None, font_file=None):
    """把一次失败归一化后写进 state.last_error，供前端常驻显示。

    - _KeyedError：原样带出 key/args（冷启动探测缺失走这条）。
    - 通用 fontTools 缺失：helper 子进程报的 No module named 'fontTools' 等，
      归一到 err.fonttoolsMissing，避免运行中热删 fontTools 时 _FT_CACHE
      还是旧快照、_require_fonttools_if_needed 放行后漏掉常驻提示。
    - 其它：不带 key，前端回退显示 message。
    """
    message = str(exc)
    lowered = message.lower()
    if isinstance(exc, _KeyedError):
        key, args = exc.key, list(exc.args_)
    elif ("fonttools 不可用" in lowered or
          "no module named 'fonttools'" in lowered or
          "modulenotfounderror" in lowered):
        key = "err.fonttoolsMissing"
        args = [font_file or family or ""]
    else:
        key, args = None, []
    state = read_state()
    state["last_error"] = {
        "key": key, "args": args, "message": message, "at": time.time(),
    }
    write_state(state)


def _clear_last_error():
    """清除常驻错误；没有则什么都不做。"""
    state = read_state()
    if "last_error" in state:
        state.pop("last_error", None)
        write_state(state)


# --------------------------------------------------------------------------- #
# 用户配置导出 / 导入（备份恢复）：纯函数辅助
# --------------------------------------------------------------------------- #

# 用户配置字段白名单：导出只带这些，导入只替换这些。
# 机器字段 DESKTOP_CONFIG_TOKEN_KEY / uid / inject_at / heal_at / _v 永不进出。
CONFIG_USER_FIELDS = (
    "history", "favorites", "family", "family_cjk", "cjk_split",
    "synth_weight_none", "italic", "auto_update_map", "custom_slots", "preview_level",
    "face_cache_mb", "preview_cache_mb", "heading_mode", "expand_level", "mode",
    "default_font",
)
CONFIG_APP_NAME = "DeckyFontPicker"
CONFIG_APP_VERSION = "2.3.2"


def _export_config_fields(state):
    """挑出 state 里的用户配置字段深拷贝（纯函数，不读写盘）。"""
    out = {}
    for key in CONFIG_USER_FIELDS:
        if key in state:
            out[key] = copy.deepcopy(state[key])
    return out


def _norm_name_list(raw):
    """名字列表收敛：只留非空 str、去重（纯函数）。"""
    out = []
    for name in raw:
        if isinstance(name, str) and name.strip() and name not in out:
            out.append(name)
    return out


def _normalize_config_fields(fields):
    """校验并收敛导入的用户配置字段（纯函数，不写盘）。

    - history / favorites / custom_slots 必须是 list，否则 ValueError（拒绝导入）；
    - family / family_cjk 非非空 str 收敛为 None；三个 bool 开关按 bool() 收敛；
    - 档位 / 枚举用 state._norm_* 与 region.normalize_* 收敛，非法值取缺省；
    - 返回新 dict，只含 CONFIG_USER_FIELDS 中实际出现的键。
    """
    if not isinstance(fields, dict):
        raise ValueError("配置内容必须是 JSON 对象")
    out = {}
    for key in ("history", "favorites", "custom_slots"):
        if key in fields:
            value = fields[key]
            if not isinstance(value, list):
                raise ValueError(f"配置字段 {key} 必须是数组")
            out[key] = copy.deepcopy(value)
    for key in ("family", "family_cjk"):
        if key in fields:
            value = fields[key]
            out[key] = value if isinstance(value, str) and value.strip() else None
    for key in ("cjk_split", "synth_weight_none", "italic", "auto_update_map"):
        if key in fields:
            value = fields[key]
            if isinstance(value, bool):
                out[key] = value
            elif isinstance(value, int) and value in (0, 1):
                out[key] = bool(value)
            else:
                raise ValueError(f"配置字段 {key} 必须是布尔值")
    if "preview_level" in fields:
        out["preview_level"] = _norm_level(fields["preview_level"], 2)
    if "expand_level" in fields:
        out["expand_level"] = _norm_expand(fields["expand_level"], 1)
    if "face_cache_mb" in fields:
        out["face_cache_mb"] = _norm_face_cache_mb(fields["face_cache_mb"])
    if "preview_cache_mb" in fields:
        out["preview_cache_mb"] = _norm_preview_cache_mb(fields["preview_cache_mb"])
    if "heading_mode" in fields:
        out["heading_mode"] = normalize_heading_mode(fields["heading_mode"])
    if "default_font" in fields:
        out["default_font"] = normalize_default_font(fields["default_font"])
    if "mode" in fields:
        value = fields["mode"]
        out["mode"] = value if isinstance(value, str) and value else MODE_EXTRACT
    if "history" in out:
        out["history"] = _norm_name_list(out["history"])
    if "favorites" in out:
        out["favorites"] = _norm_name_list(out["favorites"])
    if "custom_slots" in out:
        out["custom_slots"] = normalize_slots(out["custom_slots"])
    return out


def _merge_config_fields(state, fields):
    """把校验过的用户字段写进 state 副本（纯函数），机器字段保持本机原值。

    备份里出现的用户字段整体替换本机同名字段；备份里没有的字段保留本机值
    （旧备份缺新字段时无感升级，不误删当前配置）。
    """
    out = dict(state)
    for key in CONFIG_USER_FIELDS:
        if key in fields:
            out[key] = copy.deepcopy(fields[key])
    return out


def _backup_state_file():
    """把当前 state.json 按原字节复制到同目录 .bak-import-<时间戳>。

    同秒重复导入追加 -2/-3 避免覆盖；无原文件返回 None。
    """
    path = _state_path()
    if not os.path.exists(path):
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = f"{path}.bak-import-{stamp}"
    index = 2
    while os.path.exists(backup):
        backup = f"{path}.bak-import-{stamp}-{index}"
        index += 1
    with open(path, "rb") as src:
        raw = src.read()
    with open(backup, "wb") as dst:
        dst.write(raw)
    return backup


def _config_export_dir():
    """配置导出目录：~/Downloads（存在且可写）否则 ~。也作导入文件选择器起始目录。"""
    home = os.path.expanduser("~")
    downloads = os.path.join(home, "Downloads")
    return downloads if os.path.isdir(downloads) and os.access(downloads, os.W_OK) else home


# --------------------------------------------------------------------------- #
# 自定义槽：纯函数辅助（供 RPC 与注入路径共用）
# --------------------------------------------------------------------------- #

# 部分更新 RPC 的「未提供」哨兵：None 本身是合法值（如 script_split=null 继承全局），
# 不能用 None 代表「参数没传」。
_UNSET = object()

# selector 注入防护：用户只能写选择器，不能写规则体/新规则/at-rule（§9.4）。
_SELECTOR_FORBIDDEN = frozenset("{};@")

# 唯一内置槽的可重建 id（D1：可删，删后一键重建）。
BUILTIN_SLOT_IDS = ("builtin_body",)

# 内置槽模板（§2.3）：只保留 builtin_body（整页字体）。presets.py 只提供
# CORE/EXTENDED 预设，内置模板放这里；rebuild_builtin 按 id 取深拷贝重建（幂等）。
BUILTIN_SLOTS = {
    "builtin_body": {
        "id": "builtin_body", "name": "整页字体", "enabled": True, "builtin": True,
        "origin": "preset", "page_scope": [], "selectors": [], "descendants": False,
        "priority": 0, "script_split": None, "font_latin": None, "font_cjk": None,
    },
}


def _norm_page_scope(raw):
    """页面作用域收敛：只保留 SLOT_PAGE_SCOPES（main/menu/qam/toast/shell/unknown），去重；空结果 = []（全页）。"""
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    for page in raw:
        if page in SLOT_PAGE_SCOPES and page not in out:
            out.append(page)
    return out


def _norm_selectors(raw):
    """selector 列表收敛：去空白/去重/丢弃注入字符；逗号列表原样保留交给 CSS 生成器拆。

    禁止 { } ; @ —— 用户只能提供选择器，不能拼出规则体或新规则（§9.4）。
    """
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text or any(ch in text for ch in _SELECTOR_FORBIDDEN):
            continue
        if text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


def _new_slot_id(slots):
    """生成全局唯一的稳定 id（[a-z0-9_-]+）。无数量上限（D5），只查重不设限。"""
    existing = {s.get("id") for s in slots if isinstance(s, dict)}
    while True:
        candidate = "slot_" + uuid.uuid4().hex[:12]
        if candidate not in existing:
            return candidate


def _slots_have_fonts(slots):
    """是否有任何启用槽声明了字体（决定走分区路径还是真零注入）。"""
    for slot in slots or []:
        if not isinstance(slot, dict) or not slot.get("enabled", True):
            continue
        if slot.get("font_latin") or slot.get("font_cjk"):
            return True
    return False


def _slots_have_italic(slots):
    """是否有任何启用槽勾选了斜体（槽斜体是分区注入的一部分，不依赖槽字体）。"""
    for slot in slots or []:
        if not isinstance(slot, dict) or not slot.get("enabled", True):
            continue
        if slot.get("italic"):
            return True
    return False


def _slots_have_styles(slots, default_font=None):
    """是否有任何启用槽声明了可注入样式（字体、斜体或默认页字体）。

    槽斜体即使没有槽字体也要走分区注入（Steam 原生字体上只注入 font-style），
    默认页字体即使没有任何槽字体也要注入基线，所以不能只用 _slots_have_fonts
    决定是否进入分区路径。
    """
    return (_slots_have_fonts(slots) or _slots_have_italic(slots)
            or has_default_font(default_font))


def _slots_for_page(slots, page):
    """按 page_scope 过滤 enabled 槽并按 priority 升序排列（默认 priority=数组下标）。

    返回新列表，不改入参。CSS 源顺序按此排列输出（§4.3：priority 大的在后、覆盖前者）。
    """
    active = []
    for index, slot in enumerate(slots or []):
        if not isinstance(slot, dict) or not slot.get("enabled", True):
            continue
        scope = slot.get("page_scope")
        if scope and page not in scope:
            continue
        priority = slot.get("priority")
        if not isinstance(priority, (int, float)) or isinstance(priority, bool):
            priority = index
        active.append((priority, index, slot))
    active.sort(key=lambda item: (item[0], item[1]))
    return [slot for _priority, _index, slot in active]


def _base_active_of(state):
    """底座是否非空（全局最高压制，与 _prepare 同口径）。"""
    return bool(state.get("family")) or bool(
        state.get("cjk_split") and state.get("family_cjk"))


def _slots_from_state(state):
    """读取优先级（§3.1）：custom_slots 为权威；缺失（非 list）时默认零槽。

    中间「自定义槽」列表默认空：不再从 regions 自动生成视图槽，用户必须从
    右侧「注入区域库」点 ＋ 显式创建。custom_slots 是空 list 同样 = 零槽。
    """
    raw = state.get("custom_slots")
    if isinstance(raw, list):
        return normalize_slots(raw)
    return []


def _clear_slots_fonts(state, page=None):
    """重置槽字体声明：page=None 清全部，否则只清本页可见的槽（含 page_scope=[]）。

    只动 font_latin / font_cjk / italic，保留槽定义（name/selectors/page_scope/enabled）。
    直接操作原始 custom_slots 列表，避免 normalize_slots 丢字段。返回被清的数量。
    """
    raw = state.get("custom_slots")
    if not isinstance(raw, list):
        return 0
    changed = 0
    for slot in raw:
        if not isinstance(slot, dict):
            continue
        scope = slot.get("page_scope")
        if page is not None and isinstance(scope, list) and scope and page not in scope:
            continue
        hit = False
        if slot.get("font_latin") not in (None, ""):
            slot["font_latin"] = None
            hit = True
        if slot.get("font_cjk") not in (None, ""):
            slot["font_cjk"] = None
            hit = True
        if slot.get("italic"):
            slot["italic"] = False
            hit = True
        if hit:
            changed += 1
    return changed


def _protected_slot_names(state, families):
    """按当前生效槽反推缓存保护集（零抽取），并入启动/清缓存的保护名单。"""
    return slot_cache_names(_slots_from_state(state), families,
                            synth_none=bool(state.get("synth_weight_none", True)),
                            split=bool(state.get("cjk_split")),
                            default_font=state.get("default_font"),
                            italic_on=bool(state.get("italic", False)))


# --------------------------------------------------------------------------- #
# 零字体斜体兜底 CSS（纯函数）
# --------------------------------------------------------------------------- #

def italic_only_css(state):
    """没有字体可注入时，全局斜体开关仍作为独立全局样式生效（纯函数：只读 state）。

    选择器与 _build_css 的全局规则同款（:root, html body, html body *），靠更高的
    特异性压过主题；font-synthesis-weight 与 _build_css 同口径（缺省开），只关字重
    合成、不碰斜体合成。斜体合成墨迹越界同样需要追加裁切补偿规则（与 _build_css
    斜体分支同款），否则零字体兜底路径下仍会裁切。
    """
    rule = ":root, html body, html body * { font-style: italic !important;"
    if state.get("synth_weight_none", True):
        rule += " font-synthesis-weight: none !important;"
    rule += " }"
    return "\n".join([rule] + italic_clip_css())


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
        # 分区模式：page -> CSS（四页各一份）。底座非空时恒空，_css_for 回落 self._css。
        self._css_pages = {}
        # 当前注入的是「零字体斜体兜底」CSS（不含任何 @font-face）；有字体时恒 False。
        self._italic_only = False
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

    # ---- 生命周期 ----

    def _bridge_call(self, coro):
        """FontServer 线程 → 插件事件循环桥（D5）：run_coroutine_threadsafe。
        循环未捕获（_main 未跑）或已关闭返回 None——写路由调用方据此收敛成 503，
        绝不兜底直调写路由；只做调度，绝不在 FontServer 线程里直接碰 asyncio 对象。"""
        loop = self._loop
        if loop is None or loop.is_closed():
            return None
        return asyncio.run_coroutine_threadsafe(coro, loop)

    async def _main(self):
        plugin = _bind(self)
        # 桌面编辑器布线（D1/D5）：常驻启动 FontServer（固定端口优先、持久 token，
        # URL 跨重启稳定可收藏），并把插件实例与本事件循环挂上线程桥——/config
        # 写路由经 _bridge_call 调度回本循环，不跨线程直接碰任何 asyncio 对象
        # （pre.3 L3534 同款）。start 幂等，register 自起保险丝保留。
        # 注意：Decky 3.3.1 可能把类本身当 self 传进来，一律走 _bind 后的实例。
        plugin._server._plugin = plugin  # 桌面编辑器 /config API 反查插件实例（与既有 RPC 同核）
        plugin._server._bridge = plugin._bridge_call
        plugin._loop = asyncio.get_running_loop()
        deckthemes.set_on_change(plugin._on_translations_changed)
        plugin._server.start()
        state, actions = _read_state_with_actions()
        family = state.get("family")
        # 迁移：local() 已弃用。老 state 里存 local / 缺 mode / 存了无效值，一律纠正成
        # extract 并落盘；下面照常走一次 _apply，等于对当前字体重新注入一次，
        # 升级后的实例不会停在已不存在的模式上。
        if "mode_from" in actions:
            log(f"投递模式迁移：state 里的 mode={actions['mode_from']!r} → extract（local() 已弃用），重新注入一次")
            write_state(state)
        log(f"启动（抽取嵌入模式），已保存字体: {family!r} self={type(self).__name__}")
        # fontTools 快照只在插件加载时刷新一次，面板读取只读快照
        await asyncio.to_thread(_fonttools_refresh, True)
        # 启动时清理一次缓存：按 state 反推保护集（双槽 + 剔字产物），其余按最近使用
        # 只留 CACHE_KEEP_FILES 个。反推零抽取（只做 fc-list 选面与键名拼装），
        # 字体已卸载自然跳过；没有它，上限提到 6 后重启也会保留旧文件、双槽首注入也常被误清
        families = await asyncio.to_thread(_family_map)
        # 槽声明的字体同样受保护：否则重启 / 调上限 / 清缓存会把槽字体的
        # 缓存清掉，下次注入重新抽取（慢）甚至因超上限被反复挤出
        protect = list(_protected_cache_files(state, families)) + _protected_slot_names(
            state, families)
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
        # 分区声明里指向已卸载字体的槽：启动时清掉（与两个槽位同款），避免每次注入
        # 都降级 + 刷 note。区域配置本身保留结构，只清失效的槽。
        regions = normalize_profiles(state.get("regions"))
        dropped = []
        for page in REGION_PAGES:
            for region in REGION_IDS:
                for script in REGION_SCRIPTS:
                    name = regions[page][region][script]
                    if name and name not in families:
                        dropped.append(f"{page}.{region}.{script}={name!r}")
                        regions[page][region][script] = None
        if dropped:
            log(f"区域声明里的字体已不在系统中，清空这些槽：{', '.join(dropped)}")
            state["regions"] = regions
            write_state(state)
        # 自定义槽里指向已卸载字体的槽同样清掉（与底座/区域声明同款），槽结构保留。
        if isinstance(state.get("custom_slots"), list):
            slots = plugin._slots_of(state)
            slot_dropped = []
            for slot in slots:
                for key in ("font_latin", "font_cjk"):
                    name = slot.get(key)
                    if name and name not in families:
                        slot_dropped.append(f"{slot.get('id')}.{key}={name!r}")
                        slot[key] = None
            if slot_dropped:
                log(f"自定义槽里的字体已不在系统中，清空这些槽：{', '.join(slot_dropped)}")
                state["custom_slots"] = slots
                write_state(state)
        # 默认页字体里指向已卸载字体的槽：启动时清掉（与槽字体同款）
        default_font = normalize_default_font(state.get("default_font"))
        default_dropped = []
        for script in REGION_SCRIPTS:
            name = default_font.get(script)
            if name and name not in families:
                default_dropped.append(f"default.{script}={name!r}")
                default_font[script] = None
        if default_dropped:
            log(f"默认页字体已不在系统中，清空这些槽：{', '.join(default_dropped)}")
            state["default_font"] = default_font
            write_state(state)
        if not family and not (state.get("cjk_split") and state.get("family_cjk")):
            # 底座为空：只有生效槽声明（字体、斜体或默认页字体）时才需要恢复
            if not _slots_have_styles(plugin._slots_of(state), state.get("default_font")):
                # 真正的零注入：全局斜体仍作为独立样式生效，走兜底注入并按现有模式开窗口
                if state.get("italic"):
                    log("启动恢复：零字体 + 全局斜体开，走零字体斜体兜底注入")
                    await plugin._apply_italic_only()
                    await plugin._start_inject_window()
                return
            log("底座为空但有槽声明：按分区模式恢复")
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
        deckthemes.set_on_change(None)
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

    async def get_preview_font(self, family, italic=False):
        """列表样张懒加载：为 family 准备一份只含样张字符的 @font-face URL。

        前端只有在实际滚进视口的预览行才调用（IntersectionObserver 驱动），
        URL 由 FontServer 注册，CEF 里 @font-face + 本地 127.0.0.1 真绑定生效；
        不调用就不抽面、不占缓存名额。返回 {ok, url, mime}。
        italic=True（预览卡专用）时额外返回 italic_faces，供 font-style:italic
        命中与注入同口径的真斜体面；列表行不传，避免为每族多抽斜体子集。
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
            faces = await asyncio.to_thread(_prepare_preview_faces, family)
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
        if not faces:
            _stat(False, "no-family")
            return {"ok": False, "error": f"系统里没有字体 {family}", "error_key": "err.noFamily", "error_args": [family]}
        # 按真实字重逐条注册（400/500/600/700/…），前端用同一族名挂多条 @font-face，
        # 600 请求才能按 CSS 规则挑到最接近的真面，而不是永远落到唯一 400 上。
        registered = []
        for weight, pair in faces:
            path, mime = pair
            try:
                url = plugin._server.register(path, mime)
            except Exception as exc:
                log(f"预览字重 {weight} 注册失败 {family!r}: {exc}，跳过该字重")
                continue
            registered.append({"weight": weight, "url": url, "mime": mime})
        if not registered:
            _stat(False, "register-exc")
            return {"ok": False, "error": f"字体 {family} 预览注册失败"}
        base = min(registered, key=lambda f: abs(f["weight"] - 400))
        result = {"ok": True, "url": base["url"], "mime": base["mime"], "faces": registered}
        # 兼容旧字段：bold_url 取 ≥600 中最接近 700 的真面（无则不带）。
        bold_pool = [f for f in registered if f["weight"] >= 600]
        if bold_pool:
            bold = min(bold_pool, key=lambda f: abs(f["weight"] - 700))
            if bold is not base:
                result["bold_url"] = bold["url"]
                result["bold_mime"] = bold["mime"]
        if italic:
            italic_registered = []
            try:
                italic_faces = await asyncio.to_thread(_prepare_preview_italic_faces, family)
            except Exception as exc:
                log(f"预览斜体准备失败 {family!r}: {exc}")
                italic_faces = []
            for weight, pair in (italic_faces or []):
                path, mime = pair
                try:
                    url = plugin._server.register(path, mime)
                except Exception as exc:
                    log(f"预览斜体字重 {weight} 注册失败 {family!r}: {exc}，跳过该字重")
                    continue
                italic_registered.append({"weight": weight, "url": url, "mime": mime})
            result["italic_faces"] = italic_registered
        _stat(True, "ok")
        return result

    async def get_font_state(self):
        plugin = _bind(self)
        return plugin._payload()

    async def set_font(self, family):
        plugin = _bind(self)
        families = await asyncio.to_thread(_family_map)
        if family not in families:
            return {**plugin._payload(), "ok": False, "error": f"系统里没有字体 {family}", "error_key": "err.noFamily", "error_args": [family]}
        state = read_state()
        state["family"] = family
        _push_history(state, family)
        write_state(state)
        return await plugin._apply(family)

    async def set_cjk_font(self, family):
        """CJK 槽位选择（主开关开时前端按语言归属调用）。

        只写 family_cjk，不动西文槽；槽位归属完全由前端按字体语言决定，后端不做判断。
        西文槽为空时只注入中日韩字体（见 _prepare_cjk_only）。
        """
        plugin = _bind(self)
        families = await asyncio.to_thread(_family_map)
        if family not in families:
            return {**plugin._payload(), "ok": False, "error": f"系统里没有字体 {family}", "error_key": "err.noFamily", "error_args": [family]}
        state = read_state()
        state["family_cjk"] = family
        _push_history(state, family)
        write_state(state)
        # 西文槽为空时 _prepare 会只注入中日韩字体
        return await plugin._apply(state.get("family"))

    async def set_split_options(self, cjk_split=None, synth_weight_none=None,
                                preview_level=None, expand_level=None, preview=None,
                                preview_cache_mb=None):
        """分槽开关入口：包一层计时，实际逻辑在 _set_split_options_inner。"""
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
        主开关切到关：清空西文 / 中日韩两个槽位（含注入记账）并拆除当前注入，
        重开后两槽均为空、不自动恢复旧选择。
        影响注入 CSS 的开关变化（剔字掩码版本 / Motiva Sans / synthesis 行）
        会按当前字体重新注入一次；没有已选字体时只落盘，不注入。
        preview_cache_mb（预览子集缓存字节上限 1-30MB，默认 8）是纯缓存设置：
        只落盘、不参与 changed，绝不触发按当前字体重新注入。
        """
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
        if not changed:
            # 只有预览档位变化：不影响注入 CSS，无需重新注入
            return plugin._payload()
        if turned_off:
            # 两个槽位已清空：拆除现有注入（复用 reset_font 的拆卸顺序；
            # 不停字体服务，重开开关选字时 register 会按需自起）
            removed = await plugin._teardown_all()
            log(f"按语言注入已关闭：西文/中日韩槽位已清空，注入已拆除（{removed} 处）")
            _clear_last_error()
            return plugin._payload()
        state_now = read_state()
        family = plugin._family or state_now.get("family")
        if not family and not (state_now.get("cjk_split") and state_now.get("family_cjk")):
            return plugin._payload()
        return await plugin._apply(family)

    async def set_auto_update_map(self, enabled):
        """自动更新 UI 映射开关（state.auto_update_map，默认关）。

        关闭后不在启动/生成 CSS 时自动联网拉取 DeckThemes 翻译表（只用本地缓存），
        手动「更新 UI 映射」按钮仍可随时强制刷新。重新开启时后台检查一次。
        """
        plugin = _bind(self)
        state = read_state()
        value = bool(enabled)
        changed = bool(state.get("auto_update_map", False)) != value
        if not changed:
            return plugin._payload()
        state["auto_update_map"] = value
        write_state(state)
        log(f"自动更新 UI 映射开关更新：auto_update_map={value}")
        if value:
            try:
                await asyncio.to_thread(deckthemes.trigger_auto_check)
            except Exception as exc:
                log(f"[DeckThemes] 开启自动更新后触发检查失败：{exc}")
        return plugin._payload()

    async def set_italic(self, enabled):
        """全局斜体开关（state.italic，默认关）：写盘后按当前字体重新注入。"""
        plugin = _bind(self)
        state = read_state()
        value = bool(enabled)
        changed = bool(state.get("italic", False)) != value
        if not changed:
            return plugin._payload()
        state["italic"] = value
        write_state(state)
        log(f"全局斜体开关更新：italic={value}")
        state_now = read_state()
        if not value and plugin._italic_only:
            # 关闭斜体且当前是零字体兜底：直接拆除兜底 CSS，不重新注入任何东西
            await plugin._teardown_all()
            plugin._italic_only = False
            return plugin._payload()
        family = plugin._family or state_now.get("family")
        if not family and not (state_now.get("cjk_split") and state_now.get("family_cjk")):
            # 零底座：只有槽里也没声明（字体、斜体或默认页字体）时全局斜体才走兜底
            if not _slots_have_styles(plugin._slots_of(state_now), state_now.get("default_font")):
                if value:
                    return await plugin._apply_italic_only()
                return plugin._payload()
        # 有底座或槽字体：走 _apply 重新生成含/不含全局斜体规则的 CSS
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
        plugin._italic_only = False
        return removed

    async def reset_font(self):
        plugin = _bind(self)
        removed = await plugin._teardown_all()
        state = read_state()
        # 恢复默认 = 清空两个槽位 + 全部区域声明（真零注入）；不动任何开关
        state.pop("family", None)
        state.pop("family_cjk", None)
        state.pop("regions", None)
        state.pop("default_font", None)
        state.pop("inject_at", None)
        state.pop("inject_failed_at", None)
        state.pop("heal_at", None)
        write_state(state)
        # 1.4.33 D1：不再停字体服务（桌面编辑器常驻，URL/注册表跨重置保留；
        # 旧注册表条目无害——sha1 名、CSS 无引用后无人 fetch）。仅 _unload 保留 stop。
        if state.get("italic"):
            # 恢复默认后仍是零字体：全局斜体作为独立样式保留（_apply_italic_only 内部清常驻错误）
            payload = await plugin._apply_italic_only()
        else:
            _clear_last_error()
            payload = plugin._payload()
        payload["removed"] = removed
        return payload

    # ---- 分区注入（Region Profiles）----

    def _regions_of(self, state):
        """state 里的 regions 规范化副本（写回时用）。"""
        return normalize_profiles(state.get("regions"))

    def _slots_of(self, state):
        """当前生效槽：custom_slots 权威，缺失默认零槽（不回写 state）。"""
        return _slots_from_state(state)

    async def _reapply_regions(self):
        """槽 / 区域配置变更后重新应用。

        底座非空时 _apply 走原路径（槽被压制，视觉无变化但 state 已落盘）；
        底座为空时走分区路径。两者都走同一个 _apply，不另开一条注入链路。
        """
        plugin = _bind(self)
        state = read_state()
        # 底座空 + 无任何槽声明 = 真零注入。_apply 对空槽会抛 err.noSlots，
        # 但这里是「用户主动清空/重置」的合法结果，必须走拆卸而不是报错。
        if not _base_active_of(state) and not _slots_have_styles(
                plugin._slots_of(state), state.get("default_font")):
            await plugin._teardown_all()
            if state.get("italic"):
                return await plugin._apply_italic_only()
            _clear_last_error()
            return plugin._payload()
        return await plugin._apply(state.get("family"))

    async def set_region_font(self, page, region, script, family=None):
        """设置某页某区域某脚本的字体；family 传 None / 空串 = 清除该槽（回退继承）。

        page ∈ main/menu/qam/toast，region ∈ heading/body/control，script ∈ latin/cjk。
        非法枚举一律拒绝（不静默纠正——写错键名静默丢弃会让用户以为设上了）。
        """
        plugin = _bind(self)
        if page not in REGION_PAGES:
            return {**plugin._payload(), "ok": False, "error": f"未知页面 {page!r}",
                    "error_key": "err.badPage", "error_args": [page]}
        if region not in REGION_IDS:
            return {**plugin._payload(), "ok": False, "error": f"未知区域 {region!r}",
                    "error_key": "err.badRegion", "error_args": [region]}
        if script not in REGION_SCRIPTS:
            return {**plugin._payload(), "ok": False, "error": f"未知脚本槽 {script!r}",
                    "error_key": "err.badScript", "error_args": [script]}
        name = family if isinstance(family, str) and family.strip() else None
        if name is not None:
            families = await asyncio.to_thread(_family_map)
            if name not in families:
                return {**plugin._payload(), "ok": False, "error": f"系统里没有字体 {name}",
                        "error_key": "err.noFamily", "error_args": [name]}
        state = read_state()
        regions = self._regions_of(state)
        regions[page][region][script] = name
        state["regions"] = regions
        write_state(state)
        log(f"区域字体 {page}.{region}.{script} → {name!r}")
        return await plugin._reapply_regions()

    async def reset_region(self, page, region):
        """清除某页某区域的两个脚本槽（该区域回退继承本页正文）。"""
        plugin = _bind(self)
        if page not in REGION_PAGES or region not in REGION_IDS:
            return {**plugin._payload(), "ok": False,
                    "error": f"未知页面或区域 {page!r}/{region!r}"}
        state = read_state()
        regions = self._regions_of(state)
        for script in REGION_SCRIPTS:
            regions[page][region][script] = None
        state["regions"] = regions
        write_state(state)
        log(f"区域已重置 {page}.{region}")
        return await plugin._reapply_regions()

    async def set_default_font(self, script, family=None):
        """默认页字体（state.default_font）：其他页槽位未设置某脚本字体时回退到此。

        script ∈ latin/cjk；family 传 None / 空串 = 清除该默认槽。
        """
        plugin = _bind(self)
        if script not in REGION_SCRIPTS:
            return {**plugin._payload(), "ok": False, "error": f"未知脚本槽 {script!r}",
                    "error_key": "err.badScript", "error_args": [script]}
        name = family if isinstance(family, str) and family.strip() else None
        if name is not None:
            families = await asyncio.to_thread(_family_map)
            if name not in families:
                return {**plugin._payload(), "ok": False, "error": f"系统里没有字体 {name}",
                        "error_key": "err.noFamily", "error_args": [name]}
        state = read_state()
        default_font = normalize_default_font(state.get("default_font"))
        default_font[script] = name
        state["default_font"] = default_font
        write_state(state)
        log(f"默认页字体 {script} → {name!r}")
        return await plugin._reapply_regions()

    async def reset_region_page(self, page):
        """重置本页：清该页区域声明 + 清本页可见槽的字体声明（槽定义保留）。

        page="default" 时只清空默认页字体（state.default_font）。
        """
        plugin = _bind(self)
        if page != "default" and page not in REGION_PAGES:
            return {**plugin._payload(), "ok": False, "error": f"未知页面 {page!r}"}
        state = read_state()
        if page == "default":
            state.pop("default_font", None)
            write_state(state)
            log("默认页字体已重置")
            return await plugin._reapply_regions()
        regions = self._regions_of(state)
        for region in REGION_IDS:
            for script in REGION_SCRIPTS:
                regions[page][region][script] = None
        state["regions"] = regions
        cleared = _clear_slots_fonts(state, page)
        write_state(state)
        log(f"页面区域/槽字体已重置 {page}（清槽 {cleared} 个）")
        return await plugin._reapply_regions()

    async def clear_base_font(self):
        """清空全局字体（「清空全局」按钮）：区域声明立即生效。

        只清底座（family / family_cjk），区域声明原样保留——这正是分区用户的入口：
        不点它，底座会一直压住所有区域。"""
        plugin = _bind(self)
        state = read_state()
        had = state.get("family") or state.get("family_cjk")
        state.pop("family", None)
        state.pop("family_cjk", None)
        write_state(state)
        log(f"已清空全局字体（原 {had!r}），槽声明现在生效")
        if not _slots_have_styles(plugin._slots_of(state), state.get("default_font")):
            # 底座和槽都空 = 零注入：先拆卸；全局斜体开时兜底注入斜体样式
            await plugin._teardown_all()
            if state.get("italic"):
                return await plugin._apply_italic_only()
            _clear_last_error()
            return plugin._payload()
        return await plugin._reapply_regions()

    async def reset_regions_all(self):
        """重置所有页面：清空全部区域声明 + 清全部槽字体声明（槽定义保留），全局字体原样保留。

        与 reset_font（全局+分区全清、面板「恢复默认」用）区分开——这里只动 regions/custom_slots。
        全局字体非空时重回底座单字体状态；全局也空则零注入。
        """
        plugin = _bind(self)
        state = read_state()
        had = has_declarations(state.get("regions"))
        state.pop("regions", None)
        state.pop("default_font", None)
        cleared = _clear_slots_fonts(state, None)
        write_state(state)
        log(f"已重置所有页面（原有区域声明: {had}，清槽字体 {cleared} 个），全局字体保留")
        if state.get("family") or (state.get("cjk_split") and state.get("family_cjk")):
            return await plugin._apply(state.get("family"))
        # 底座空：交给 _reapply_regions 判断当前槽是否还有声明（有则注入，无则拆卸）
        return await plugin._reapply_regions()

    async def set_heading_mode(self, mode):
        """标题方案全局切换（A 兼容旧版 / B 精确匹配 / C 按字重分）。

        非法枚举拒绝：payload 先展开，"ok"/错误键放最后覆盖 payload 的 ok:True。
        只在当前处于分区模式（_css_pages 非空）时重新应用；底座模式区域被压制，
        heading_mode 只落盘，不触发注入。
        """
        plugin = _bind(self)
        if not isinstance(mode, str) or mode not in HEADING_MODES:
            return {**plugin._payload(), "ok": False,
                    "error": f"未知标题方案 {mode!r}",
                    "error_key": "err.badHeadingMode", "error_args": [mode]}
        state = read_state()
        state["heading_mode"] = mode
        write_state(state)
        log(f"标题方案 → {mode}")
        if plugin._css_pages:
            return await plugin._reapply_regions()
        return plugin._payload()

    # ---- 自定义槽（Custom Slots）RPC（§6.3）----

    async def list_slots(self):
        """槽视图 + 预设库元数据 + 底座/分槽状态（编辑器「自定义槽」页初始化用）。"""
        plugin = _bind(self)
        state = read_state()
        base_active = _base_active_of(state)
        split = bool(state.get("cjk_split"))
        slots = plugin._slots_of(state)
        return {
            "ok": True,
            **plugin._payload(),
            "slots": slots,
            "summary": slots_to_summary(slots, base_active, split,
                                        default_font=state.get("default_font")),
            "presets": {"core": CORE_PRESETS, "extended": EXTENDED_PRESETS,
                        "builtin": BUILTIN_SLOTS},
            "base_active": base_active,
            "split": split,
            "custom_slots_active": isinstance(state.get("custom_slots"), list),
        }

    async def add_slot(self, name=None, page_scope=None, selectors=None, sample=None,
                       italic=False):
        """新建 user 槽并返回新 id。D5：无数量上限。"""
        plugin = _bind(self)
        state = read_state()
        slots = plugin._slots_of(state)
        new_id = _new_slot_id(slots)
        slot = {
            "id": new_id,
            "name": name if isinstance(name, str) and name.strip() else "自定义槽",
            "enabled": True,
            "builtin": False,
            "origin": "user",
            "page_scope": _norm_page_scope(page_scope),
            "selectors": _norm_selectors(selectors),
            "descendants": False,
            "priority": len(slots),
            "script_split": None,
            "italic": bool(italic),
            "font_latin": None,
            "font_cjk": None,
            "sample": sample if isinstance(sample, str) and sample.strip() else None,
        }
        slots.append(slot)
        state["custom_slots"] = slots
        write_state(state)
        log(f"新增自定义槽 {new_id}（name={slot['name']!r}）")
        result = await plugin._reapply_regions()
        result["id"] = new_id
        return result

    async def update_slot(self, id, name=_UNSET, selectors=_UNSET, page_scope=_UNSET,
                          priority=_UNSET, descendants=_UNSET, script_split=_UNSET,
                          enabled=_UNSET, italic=_UNSET):
        """部分更新；id 不可改。未提供字段保持不变，None 是合法值（script_split 继承）。"""
        plugin = _bind(self)
        state = read_state()
        slots = plugin._slots_of(state)
        target = next((s for s in slots if s.get("id") == id), None)
        if target is None:
            return {**plugin._payload(), "ok": False, "error": f"未知的槽 id {id!r}",
                    "error_key": "err.badSlotId", "error_args": [id]}
        changed = []
        if name is not _UNSET and isinstance(name, str):
            target["name"] = name
            changed.append("name")
        if selectors is not _UNSET:
            target["selectors"] = _norm_selectors(selectors)
            changed.append("selectors")
        if page_scope is not _UNSET:
            target["page_scope"] = _norm_page_scope(page_scope)
            changed.append("page_scope")
        if (priority is not _UNSET and isinstance(priority, (int, float))
                and not isinstance(priority, bool)):
            target["priority"] = priority
            changed.append("priority")
        if descendants is not _UNSET:
            target["descendants"] = bool(descendants)
            changed.append("descendants")
        if script_split is not _UNSET:
            target["script_split"] = None if script_split is None else bool(script_split)
            changed.append("script_split")
        if enabled is not _UNSET:
            target["enabled"] = bool(enabled)
            changed.append("enabled")
        if italic is not _UNSET:
            target["italic"] = bool(italic)
            changed.append("italic")
        state["custom_slots"] = slots
        write_state(state)
        log(f"更新槽 {id!r}：{', '.join(changed) or '无变化'}")
        return await plugin._reapply_regions()

    async def remove_slot(self, id):
        """删除槽。D1：所有槽可删，包括三个 builtin；删 builtin_body 走无基线分支。"""
        plugin = _bind(self)
        state = read_state()
        slots = plugin._slots_of(state)
        target = next((s for s in slots if s.get("id") == id), None)
        if target is None:
            return {**plugin._payload(), "ok": False, "error": f"未知的槽 id {id!r}",
                    "error_key": "err.badSlotId", "error_args": [id]}
        state["custom_slots"] = [s for s in slots if s.get("id") != id]
        write_state(state)
        log(f"删除槽 {id!r}（builtin={bool(target.get('builtin'))}）")
        return await plugin._reapply_regions()

    async def rebuild_builtin(self, id):
        """一键重建被删的内置槽；id 只接受 builtin_body，已存在则幂等返回。"""
        plugin = _bind(self)
        if id not in BUILTIN_SLOT_IDS:
            return {**plugin._payload(), "ok": False, "error": f"未知内置槽 id {id!r}",
                    "error_key": "err.badSlotId", "error_args": [id]}
        state = read_state()
        slots = plugin._slots_of(state)
        if any(s.get("id") == id for s in slots):
            return plugin._payload()  # 幂等：已存在则不写盘、不重复重建
        slot = self._builtin_template(id)
        slots.append(slot)
        state["custom_slots"] = slots
        write_state(state)
        log(f"重建内置槽 {id!r}")
        return await plugin._reapply_regions()

    @staticmethod
    def _builtin_template(id):
        """取内置槽模板（presets.BUILTIN_SLOTS），缺字段时补一份最小合法槽。"""
        source = BUILTIN_SLOTS
        if isinstance(source, dict):
            template = source.get(id)
        else:
            template = next((s for s in (source or []) if s.get("id") == id), None)
        base = copy.deepcopy(template) if isinstance(template, dict) else {}
        base.setdefault("id", id)
        base.setdefault("name", {"builtin_body": "整页字体"}.get(id, id))
        base.setdefault("enabled", True)
        base.setdefault("builtin", True)
        base.setdefault("origin", "preset")
        base.setdefault("page_scope", [])
        base.setdefault("selectors", [])
        base.setdefault("descendants", False)
        base.setdefault("priority", 0)
        base.setdefault("script_split", None)
        base.setdefault("italic", False)
        base.setdefault("font_latin", None)
        base.setdefault("font_cjk", None)
        return base

    async def set_slot_font(self, id, script, family=None):
        """设置槽的脚本字体；校验字体存在，family=null/空串清除（口径同 set_region_font）。"""
        plugin = _bind(self)
        if script not in REGION_SCRIPTS:
            return {**plugin._payload(), "ok": False, "error": f"未知脚本槽 {script!r}",
                    "error_key": "err.badScript", "error_args": [script]}
        name = family if isinstance(family, str) and family.strip() else None
        if name is not None:
            families = await asyncio.to_thread(_family_map)
            if name not in families:
                return {**plugin._payload(), "ok": False, "error": f"系统里没有字体 {name}",
                        "error_key": "err.noFamily", "error_args": [name]}
        state = read_state()
        slots = plugin._slots_of(state)
        target = next((s for s in slots if s.get("id") == id), None)
        if target is None:
            return {**plugin._payload(), "ok": False, "error": f"未知的槽 id {id!r}",
                    "error_key": "err.badSlotId", "error_args": [id]}
        target["font_latin" if script == "latin" else "font_cjk"] = name
        state["custom_slots"] = slots
        write_state(state)
        log(f"槽字体 {id!r}.{script} → {name!r}")
        return await plugin._reapply_regions()

    async def reorder_slots(self, ids=None):
        """按 ids 重排槽数组（数组顺序 = 默认优先级，决定 CSS 源顺序）。"""
        plugin = _bind(self)
        if not isinstance(ids, list):
            return {**plugin._payload(), "ok": False, "error": "ids 必须是数组"}
        state = read_state()
        slots = plugin._slots_of(state)
        by_id = {s.get("id"): s for s in slots if isinstance(s, dict)}
        ordered = []
        seen = set()
        for sid in ids:
            slot = by_id.get(sid)
            if slot is not None and sid not in seen:
                ordered.append(slot)
                seen.add(sid)
        # ids 未覆盖的槽原样追加，绝不丢数据（D5 无上限，全部保留）
        ordered.extend(s for s in slots if s.get("id") not in seen)
        for index, slot in enumerate(ordered):
            slot["priority"] = index
        state["custom_slots"] = ordered
        write_state(state)
        log(f"槽重排：{[s.get('id') for s in ordered]}")
        return await plugin._reapply_regions()

    async def set_slot_enabled(self, id, enabled=True):
        """单槽开关；false 的槽不准备字体、不生成规则、不进 active 列表。"""
        plugin = _bind(self)
        state = read_state()
        slots = plugin._slots_of(state)
        target = next((s for s in slots if s.get("id") == id), None)
        if target is None:
            return {**plugin._payload(), "ok": False, "error": f"未知的槽 id {id!r}",
                    "error_key": "err.badSlotId", "error_args": [id]}
        target["enabled"] = bool(enabled)
        state["custom_slots"] = slots
        write_state(state)
        log(f"槽开关 {id!r} → {bool(enabled)}")
        return await plugin._reapply_regions()

    async def list_presets(self):
        """预设库（§5.2 核心 + §5.3 扩展 + §2.3 内置模板），供前端「从预设库添加」。"""
        plugin = _bind(self)
        return {"ok": True, **plugin._payload(),
                "core": CORE_PRESETS, "extended": EXTENDED_PRESETS,
                "builtin": BUILTIN_SLOTS}

    async def migrate_regions_to_slots(self):
        """§3.2 显式迁移：regions 视图并入 custom_slots；regions 原样保留作回滚锚点。"""
        plugin = _bind(self)
        state = read_state()
        view = regions_to_slots(state.get("regions"))
        existing = normalize_slots(state["custom_slots"]) if isinstance(
            state.get("custom_slots"), list) else []
        merged = copy.deepcopy(existing)
        by_id = {s.get("id"): s for s in merged if isinstance(s, dict)}
        for vs in view:
            sid = vs.get("id")
            target = by_id.get(sid)
            if target is None:
                merged.append(copy.deepcopy(vs))
                by_id[sid] = merged[-1]
                continue
            # 冲突：旧 regions 的显式字体值覆盖 preset 的空值
            for key in ("font_latin", "font_cjk"):
                if not target.get(key) and vs.get(key):
                    target[key] = vs[key]
        state["custom_slots"] = merged
        write_state(state)
        log(f"迁移 regions → 槽：生成 {len(view)} 个视图槽，合并后共 {len(merged)} 槽")
        result = await plugin._reapply_regions()
        result["migrated_count"] = len(view)
        return result

    async def rollback_to_regions(self):
        """§3.3 回滚：删除 custom_slots 键，regions 原样恢复权威（二次确认由前端做）。"""
        plugin = _bind(self)
        state = read_state()
        had = "custom_slots" in state
        state.pop("custom_slots", None)
        write_state(state)
        log(f"回滚到 regions：custom_slots 已删除（原存在={had}），regions 保持原样")
        result = await plugin._reapply_regions()
        result["rolled_back"] = had
        return result

    async def get_region_state(self):
        """区域 / 槽配置只读快照（编辑器「区域字体」页初始化用）。

        "regions" 保留旧摘要兼容老前端；"slots" 是新增的槽摘要。
        """
        plugin = _bind(self)
        state = read_state()
        base_active = _base_active_of(state)
        split = bool(state.get("cjk_split"))
        return {"ok": True, "regions": region_summary(
                    state.get("regions"), base_active, split,
                    normalize_heading_mode(state.get("heading_mode"))),
                "slots": slots_to_summary(plugin._slots_of(state), base_active, split,
                                          default_font=state.get("default_font")),
                "base_active": base_active,
                "custom_slots_active": isinstance(state.get("custom_slots"), list),
                **plugin._payload()}

    async def clear_history(self):
        """清空字体使用历史（持久化）。不动任何已选字体与开关。"""
        plugin = _bind(self)
        state = read_state()
        state["history"] = []
        write_state(state)
        log("字体使用历史已清空")
        return {"ok": True, **plugin._payload()}

    async def set_face_cache_mb(self, value=None):
        """face 缓存上限（MB，64-1024，默认 256）：写 state 后立即按新预算修剪一次（A1）。

        纯缓存设置：不参与 changed、绝不触发按当前字体重新注入；修剪保护集照旧
        cache_files_for_state 反推（当前注入所需 face 永不删），与启动清理同口径。
        返回新 payload（含 face_cache_mb 供滑块回读）。
        """
        plugin = _bind(self)
        state = read_state()
        old = _face_cache_mb_of(state)
        state["face_cache_mb"] = _norm_face_cache_mb(value, old)
        write_state(state)
        new = _face_cache_mb_of(state)
        log(f"face 缓存上限更新：{old} MB → {new} MB，立即按预算修剪一次")
        families = await asyncio.to_thread(_family_map)
        # 槽声明的字体同样受保护：否则重启 / 调上限 / 清缓存会把槽字体的
        # 缓存清掉，下次注入重新抽取（慢）甚至因超上限被反复挤出
        protect = list(_protected_cache_files(state, families)) + _protected_slot_names(
            state, families)
        removed = await asyncio.to_thread(_prune_font_cache, tuple(protect))
        log(f"face 缓存上限修剪完成：反推保护 {len(protect)} 个缓存名，删除 {removed} 个")
        return plugin._payload()

    async def clear_font_cache(self):
        """清除 face 字体缓存（面板 / 网页「清除字体缓存」入口）。

        只删 CACHE_DIR 顶层 face 缓存；当前注入与选中字体反推出的保护文件保留，
        因此 CSS 里的字体 URL 不会 404，注入状态不受影响。不碰 preview/ 样张缓存，
        不改 face_cache_mb，也不触发重新注入；列表/样张下次需要时按需重建。
        删除失败（文件被占用）只记日志并在返回统计里计数，不抛异常。
        """
        plugin = _bind(self)
        state = read_state()
        families = await asyncio.to_thread(_family_map)
        # 槽声明的字体同样受保护：否则重启 / 调上限 / 清缓存会把槽字体的
        # 缓存清掉，下次注入重新抽取（慢）甚至因超上限被反复挤出
        protect = list(_protected_cache_files(state, families)) + _protected_slot_names(
            state, families)
        result = await asyncio.to_thread(_clear_font_cache, tuple(protect))
        log(f"清除字体缓存完成：反推保护 {len(protect)} 个缓存名，"
            f"删除 {result['removed']} 个，失败 {result['failed']} 个")
        return {"ok": True, **result, **plugin._payload()}

    async def reapply(self):
        plugin = _bind(self)
        if not plugin._family and not read_state().get("family_cjk"):
            return {**plugin._payload(), "ok": False, "error": "当前没有选择字体", "error_key": "err.noSelection"}
        return await plugin._apply(plugin._family)

    # ---- 配置导出 / 导入（备份恢复）----

    async def export_config(self):
        """导出用户配置：只带用户字段，不带 token/uid/注入时间/_v 等机器字段。

        返回值带 app/version 供导入端校验来源；纯读，不写盘、不触发注入。
        """
        plugin = _bind(self)
        return {
            "ok": True,
            "config": _export_config_fields(read_state()),
            "app": CONFIG_APP_NAME,
            "version": CONFIG_APP_VERSION,
            # 带完整 payload：面板 call()/编辑器 post() 成功路径会用响应刷新状态，
            # 缺字段会让 UI 误显示「未选择字体」，故与既有写 RPC 同构。
            **plugin._payload(),
        }

    async def import_config(self, config=None):
        """导入用户配置：校验来源与字段 → 备份当前 state → 替换用户字段 → 重新注入。

        机器字段（token/uid/inject_at/heal_at/_v）保持本机原值不动；
        非法输入（来源不符 / list 字段类型错 / 非 JSON 对象）直接拒绝且不写盘。
        返回 RPC payload，额外带 backup（备份文件绝对路径，未备份为 None）。
        """
        plugin = _bind(self)
        if not isinstance(config, dict):
            return {**plugin._payload(), "ok": False, "error": "配置文件必须是包含 app/config 的对象"}
        if config.get("app") != CONFIG_APP_NAME:
            return {**plugin._payload(), "ok": False, "error": "不是 DeckyFontPicker 配置文件"}
        try:
            normalized = _normalize_config_fields(config.get("config"))
        except ValueError as exc:
            return {**plugin._payload(), "ok": False, "error": str(exc)}
        backup = _backup_state_file()
        state = read_state()
        write_state(_merge_config_fields(state, normalized))
        log(f"导入配置成功：字段 {sorted(normalized)}，备份 {backup or '(无原文件)'}")
        # 按新 state 统一重注入：有底座 / 有槽字体走 _apply，二者皆空则走拆卸
        result = await plugin._reapply_regions()
        return {**result, "backup": backup}

    # ---- DeckThemes 翻译表：自动重应用 / 来源切换 ----

    def _on_translations_changed(self, channel=None):
        """deckthemes 工作线程回调（后台拉到内容有变化的新表）。

        只做线程桥调度：真正重应用回到插件事件循环执行，不阻塞拉表线程。
        """
        plugin = _bind(self)
        loop = plugin._loop
        if loop is None or loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(
                plugin._auto_reapply_translations(channel), loop)
        except Exception as exc:
            log(f"[DeckThemes] 自动重应用调度失败：{exc}")

    async def _auto_reapply_translations(self, channel=None):
        plugin = _bind(self)
        state = read_state()
        # 当前没有任何字体声明（没选字体、没槽字体、也没开斜体）：无需重注入
        if (not _base_active_of(state)
                and not _slots_have_styles(plugin._slots_of(state), state.get("default_font"))
                and not state.get("italic")):
            log(f"[DeckThemes] 翻译表已更新（{channel or '?'}），当前无字体声明，跳过重应用")
            return
        # 撞上正在进行的 _apply 时，_apply 的并发兜底会跳过本次；先等它收尾再重应用
        for _ in range(20):
            lock = plugin._apply_lock
            if lock is None or not lock.locked():
                break
            await asyncio.sleep(0.5)
        try:
            result = await plugin._reapply_regions()
            log(f"[DeckThemes] 翻译表已更新（{channel or '?'}），已自动重新应用槽 CSS"
                f"（ok={result.get('ok')}）")
        except Exception as exc:
            log(f"[DeckThemes] 自动重新应用槽 CSS 失败：{exc}")

    async def refresh_translations(self):
        """手动强制刷新 DeckThemes class 翻译表（编辑器「更新 UI 映射」按钮）。

        绕过 5 分钟退避，同步等 API（最多约 8s）；成功后按新表重生成槽 CSS。
        Steam 更新后 DeckThemes 表追上新 class 时，用它把旧 selector 立刻翻成新 class。
        """
        plugin = _bind(self)
        before = deckthemes.get_status()
        # 放线程里等网络，别阻塞插件事件循环
        after = await asyncio.to_thread(deckthemes.refresh_now_status)
        if after.get("last_error") or after.get("last_ok_at", 0.0) <= before.get("last_ok_at", 0.0):
            return {**plugin._payload(), "ok": False,
                    "error": "更新 UI 映射失败：" + str(after.get("last_error") or "未拿到新表"),
                    "translations": after}
        result = await plugin._reapply_regions()
        changed = (after.get("aliases") != before.get("aliases")
                   or after.get("components") != before.get("components"))
        log(f"[DeckThemes] 手动刷新成功：{after.get('aliases')} 条别名 / "
            f"{after.get('components')} 个组件（内容变化={changed}）")
        return {**result, "ok": True, "translations": after, "changed": changed}

    async def config_export_dir(self):
        """返回配置导出目录（同时作为 QAM 导入文件选择器的起始目录）。

        返回完整 payload，供面板 call() 安全刷新状态；dir 为绝对路径字符串。
        """
        plugin = _bind(self)
        return {**plugin._payload(), "ok": True, "dir": _config_export_dir()}

    async def export_config_file(self):
        """导出用户配置到 JSON 文件（QAM 面板用，免剪贴板/粘贴）。

        落盘到 ~/Downloads（不存在或不可写则退回 ~），文件名
        DeckyFontPicker-config-<YYYYmmdd-HHMMSS>.json；同秒重名追加 -2/-3。
        文件内容为 {app, version, config} 包装，与 import_config 的 app 校验对应。
        返回额外带 path（写入的绝对路径）。
        """
        plugin = _bind(self)
        config = _export_config_fields(read_state())
        doc = {"app": CONFIG_APP_NAME, "version": CONFIG_APP_VERSION, "config": config}
        base_dir = _config_export_dir()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = os.path.join(base_dir, f"DeckyFontPicker-config-{stamp}.json")
        index = 2
        while os.path.exists(path):
            path = os.path.join(base_dir, f"DeckyFontPicker-config-{stamp}-{index}.json")
            index += 1
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, ensure_ascii=False, indent=2)
        except OSError as exc:
            return {**plugin._payload(), "ok": False, "error": f"写入配置文件失败：{exc}"}
        log(f"导出配置到文件：{path}")
        return {**plugin._payload(), "ok": True, "path": path,
                "app": CONFIG_APP_NAME, "version": CONFIG_APP_VERSION}

    async def import_config_file(self, path=None):
        """从 JSON 文件导入用户配置（QAM 面板用）：读文件后复用 import_config。

        路径来自面板 openFilePicker；校验存在 / 普通文件 / 大小上限（1MB）/
        合法 JSON 后交给 import_config 做 app 与字段校验、备份、写盘、重注入。
        失败不写盘不备份。返回额外带 path（读取的文件路径）。
        """
        plugin = _bind(self)
        if not isinstance(path, str) or not path.strip():
            return {**plugin._payload(), "ok": False, "error": "缺少配置文件路径"}
        real = os.path.realpath(os.path.expanduser(path))
        if not os.path.isfile(real):
            return {**plugin._payload(), "ok": False, "error": "配置文件不存在"}
        try:
            if os.path.getsize(real) > 1024 * 1024:
                return {**plugin._payload(), "ok": False, "error": "配置文件过大"}
            with open(real, "r", encoding="utf-8-sig") as fh:
                obj = json.load(fh)
        except (OSError, ValueError) as exc:
            return {**plugin._payload(), "ok": False, "error": f"读取配置文件失败：{exc}"}
        result = await plugin.import_config(config=obj)
        if result.get("ok") is False or result.get("error"):
            return result
        return {**result, "path": real}

    async def refresh_desktop_config(self):
        """刷新桌面编辑器地址（面板「刷新链接」自救入口）：
        ① 重掷 token 并落盘——旧收藏/已打开地址立即 403（引导回面板复制新地址）；
        ② stop → start：重试固定端口 21890（仅被占才回落随机）；
        ③ 重启清空资产表后，若有在用字体则重注入一次，重注册资产并修复 CSS 内
           旧 token 的字体 URL（期间字体短暂回退，随后自愈）。
        返回最新 payload（config_url 随新 token / 端口更新）。"""
        plugin = _bind(self)
        state = read_state()
        state.pop(DESKTOP_CONFIG_TOKEN_KEY, None)  # 先清持久 token，start() 重新生成并原子落盘
        try:
            write_state(state)
        except Exception:
            pass
        plugin._server.stop()
        plugin._server.start()
        family = state.get("family")
        if not family and not state.get("family_cjk"):
            # 无任何槽位选择：没有已注入 CSS 可自愈，跳过重注入
            return plugin._payload()
        return await plugin._apply(family)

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
            return {**plugin._payload(), "ok": False, "error": f"系统里没有字体 {family}", "error_key": "err.noFamily", "error_args": [family]}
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
                # 先持久化再取 payload，让本次回包就带上 last_error
                _set_last_error(exc, family)
                payload = self._payload()
                payload.update({"ok": False, "error": str(exc)})
                if isinstance(exc, _KeyedError):
                    payload.update({"error_key": exc.key, "error_args": exc.args_})
                return payload

            await self._remove_all()
            self._css = detail["css"]
            # 分区模式：四页各一份 CSS；底座模式：恒空，_css_for 回落 self._css
            self._css_pages = detail.get("css_pages") or {}
            self._family = family
            self._detail = detail
            # 有字体时兜底标志必须清掉（即便上一次注入的是零字体斜体兜底）
            self._italic_only = False
            state = read_state()
            state["mode"] = MODE_EXTRACT
            write_state(state)

            # 主界面同步注入（快），QAM/MainMenu 需要发现 uid，放后台，不阻塞切换
            injected = await self._inject_main()
            self._mark_inject(bool(injected))
            await self._cancel_dyn()
            self._dead_tabs.clear()
            self._dyn_task = asyncio.create_task(self._inject_dynamic_all())
            log(f"[耗时] 应用字体 {family!r} 合计（不含动态 uid 注入）: {_elapsed_ms(t_all)} ms")
            # 成功即在 _mark_inject 之后清常驻错误，避免被回写覆盖
            _clear_last_error()
            return self._payload()

    async def _apply_italic_only(self):
        """零字体斜体兜底注入：没有字体可注入时，全局斜体作为独立全局样式生效。

        复用 _apply 的注入序列，但不走 _prepare（没有字体可准备）、不依赖字体服务。
        """
        state = read_state()
        if not state.get("italic"):
            # 关态被调用：拆除可能残留的兜底样式，彻底回到零注入
            await self._teardown_all()
            self._italic_only = False
            return self._payload()

        # 与 _apply 同款并发兜底：重复触发直接返回当前面板状态，不排队
        if self._apply_lock is not None and self._apply_lock.locked():
            log("斜体兜底注入已在进行中：跳过本次重复触发，返回当前面板状态")
            return self._payload()

        t_all = time.monotonic()
        async with self._apply_mutex():
            async with self._window_mutex():
                await self._stop_window()
            await self._remove_all()
            self._css = italic_only_css(state)
            self._css_pages = {}
            self._family = None
            self._detail = {}
            self._italic_only = True
            state["mode"] = MODE_EXTRACT
            write_state(state)
            log("零字体斜体兜底注入：无字体可注入，按全局规则注入 font-style: italic")

            injected = await self._inject_main()
            self._mark_inject(bool(injected))
            await self._cancel_dyn()
            self._dead_tabs.clear()
            self._dyn_task = asyncio.create_task(self._inject_dynamic_all())
            # toast watcher 幂等：启动链路上已有调用点时不会重复起任务
            self._start_toast_watcher()
            log(f"[耗时] 零字体斜体兜底注入合计（不含动态 uid 注入）: {_elapsed_ms(t_all)} ms")
            _clear_last_error()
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

    def _css_for(self, tab):
        """按 tab 归属页面取该页 CSS。

        分区模式（_css_pages 非空）：四页各一份，页面键缺失或该页无声明 → 空串
        （调用方据此跳过注入，不算失败）。底座模式（_css_pages 空）：回落 self._css，
        一份 CSS 服务全部 target——1.7.3 原行为逐字不变。"""
        if self._css_pages:
            return self._css_pages.get(page_of_tab(tab)) or ""
        return self._css

    def _prepare_regions(self, state, slots, synth_none):
        """槽模式准备：四页各生成一份 CSS。

        每页按 page_scope 过滤 enabled 槽（priority 由 CSS 生成器决定源顺序）→
        独立准备 faces → 独立 build CSS。单页失败只丢该页，绝不中断整次准备。
        返回 detail 形状与 _prepare_extract 对齐（_apply 认得），外加 css_pages。
        """
        families = _family_map()
        # 分区页跟着「按语言注入」开关走：关时只有 latin 槽生效（cjk 声明保留
        # 但不进 CSS），链尾也不含 Motiva Sans，与基础编辑器 split_on=False 同口径
        split_on = bool(state.get("cjk_split"))
        italic_on = bool(state.get("italic", False))
        default_font = normalize_default_font(state.get("default_font"))
        css_pages = {}
        notes = []
        paths = []
        strip = {"done": False, "fallback": False}
        for page in SLOT_PAGE_SCOPES:
            page_slots = _slots_for_page(slots, page)
            if page in ("shell", "unknown"):
                # 壳层/未确认槽只含显式写了对应 page_scope 的槽；全页 [] 槽仍按原四页路径走，
                # 避免把这些槽的规则重复拼进 merged CSS 再并到每一页
                page_slots = [s for s in page_slots if s.get("page_scope")]
            # 默认页字体基线只在四页输出；shell/unknown 没有显式槽时无需准备默认字体
            page_default = default_font if (page in REGION_PAGES or page_slots) else None
            try:
                prepared, page_paths, page_strip = prepare_slot_faces(
                    page_slots, families, self._server, split_on, synth_none=synth_none,
                    default_font=page_default, italic_on=italic_on)
                css, info = build_region_css(
                    page, prepared, page_slots, split=split_on,
                    synth_none=synth_none,
                    # 全局斜体只放进四页正式 CSS；shell/unknown 的产物会并入四页，
                    # 在那边重复输出只会制造重复全局规则
                    italic_on=italic_on and page in REGION_PAGES,
                    italic_faces_on=italic_on)
            except Exception as exc:
                # 单页准备失败：该页按零注入处理，其余页不受影响
                log(f"槽模式 {page} 页准备失败（该页零注入）: {exc}")
                notes.append(f"[{page}] 准备失败（{exc}），该页零注入")
                css, info, page_paths, page_strip = "", {"notes": []}, [], {"done": False, "fallback": False}
            css_pages[page] = css
            paths.extend(page_paths)
            strip["done"] = strip["done"] or page_strip["done"]
            strip["fallback"] = strip["fallback"] or page_strip["fallback"]
            notes.extend(f"[{page}] {n}" for n in (info.get("notes") or []))
        # 壳层（顶栏/底栏常驻 UI）与未确认（位置未知）槽的 CSS 并入每个 tab 页，放在页面自身规则之前
        shell_css = css_pages.pop("shell", "") or ""
        unknown_css = css_pages.pop("unknown", "") or ""
        merged_css = shell_css + unknown_css
        if merged_css:
            for page in REGION_PAGES:
                css_pages[page] = merged_css + (css_pages.get(page) or "")
        inuse = [p for p in paths if _is_cache_file(p)]
        if inuse:
            _prune_font_cache(inuse)
        if shell_css:
            log(f"槽模式 shell 页（壳层，并入所有页）：{len(shell_css)} 字节 CSS")
        if unknown_css:
            log(f"槽模式 unknown 页（未确认，并入所有页）：{len(unknown_css)} 字节 CSS")
        for page in REGION_PAGES:
            if css_pages[page]:
                log(f"槽模式 {page} 页：{len(css_pages[page])} 字节 CSS")
            else:
                log(f"槽模式 {page} 页：该页无生效槽，零注入")
        return {
            # _css 保留给「页面键缺失」的防御回落；分区模式下恒等于 main 页产物
            "css": css_pages.get("main") or "",
            "css_pages": css_pages,
            "region_mode": True,
            "region_notes": notes,
            "heading_fallback": False,
            "regular": None,
            "medium": None,
            "bold": None,
            "cjk": None,
            "strip": strip,
            "full_backfill": False,
            "split": bool(state.get("cjk_split")),
            "synth_none": synth_none,
            "fallback": list(REGION_FALLBACK_CHAIN),
            "zh": None,
        }

    def _prepare(self, family, family_cjk=None):
        """把选中字体准备成一段 CSS。任何失败都直接抛异常，调用方尚未拆旧样式。

        family 为 None（西文槽为空）时，若中日韩槽有字体，则只注入中日韩字体。

        底座（面板应用字体）非空 = 全局最高压制：走 1.7.3 原路径一字不改，
        state 里的区域声明保留但不生效。底座为空且有区域声明时才走分区路径。
        """
        state = read_state()
        split_on = bool(state.get("cjk_split"))
        # synth_weight_none 已独立于 cjk_split，无论主开关是否开启都读取（缺省=开）
        synth_none = bool(state.get("synth_weight_none", True))
        italic_on = bool(state.get("italic", False))
        families = _family_map()
        entry_cjk = None
        if family_cjk is None:
            family_cjk = state.get("family_cjk")
        if split_on and family_cjk:
            entry_cjk = families.get(family_cjk)
            if entry_cjk is None:
                # CJK 槽指向已卸载的字体：按「跟随系统」处理（启动校验负责清键）
                log(f"CJK 槽字体 {family_cjk!r} 不在系统中，本次按跟随系统处理")
                family_cjk = None
        # 底座非空 = 压制一切；底座为空 + 有生效槽声明 = 分区路径
        base_active = bool(family) or bool(split_on and entry_cjk is not None)
        slots = self._slots_of(state)
        if not base_active and _slots_have_styles(slots, state.get("default_font")):
            log("底座为空且有生效槽声明：走分区模式（四页各一份 CSS）")
            return self._prepare_regions(state, slots, synth_none)
        if not family:
            if split_on and entry_cjk is not None:
                return self._prepare_cjk_only(family_cjk, entry_cjk, synth_none,
                                              italic_on=italic_on)
            raise _KeyedError("err.noSlots", message="没有选择西文字体，中日韩槽也为空")
        entry = families.get(family)
        if entry is None:
            raise _KeyedError("err.noFamily", [family], message=f"系统里没有字体 {family}")
        chain = _fallback_families(
            families, family, entry["zh"], split_on=split_on, cjk_family=family_cjk
        )
        return self._prepare_extract(
            family, entry, chain,
            split_on=split_on, family_cjk=family_cjk, entry_cjk=entry_cjk,
            synth_none=synth_none, italic_on=italic_on,
        )

    def _prepare_cjk_only(self, family_cjk, entry_cjk, synth_none, italic_on=False):
        """只有中日韩槽、西文槽为空：中日韩字体单独作为主字体注入（不剔字、不回填）。

        字体栈 = [Motiva Sans, 中日韩内部族, system-ui, sans-serif]。分槽模式用
        unicode-range 把 CJK 族限定到 CJK 字符区间，西文先由 Steam 原生 Motiva Sans
        承接，避免 CJK 字体里的拉丁字形抢走西文；Motiva Sans 同时保留 PUA 图标回退。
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
        italic_faces = []
        italic_paths = []
        if italic_on:
            normal_weights = {w for w, face in zip((400, 500, 700), (reg, med, bold))
                              if face is not None}
            guarded = guard_italic_faces(
                normal_weights, _pick_italic_faces(entry_cjk, prefer_zh=True), synth_none)
            if guarded:
                _require_fonttools_if_needed(list(guarded.values()))
                for weight in sorted(guarded):
                    path, mime = _ensure_font_file(guarded[weight])
                    url = self._server.register(path, mime)
                    italic_faces.append((url, mime, weight))
                    italic_paths.append(path)
        inuse = [p for p in paths + italic_paths if _is_cache_file(p)]
        _prune_font_cache(inuse)
        chain = [STEAM_UI_FONT, "system-ui", "sans-serif"]
        css = self._build_css([], faces, [], chain, synth_none,
                              italic_on=italic_on, italic_faces=italic_faces,
                              split_mode=True)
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
                         entry_cjk=None, synth_none=False, italic_on=False):
        """抽取 face 并生成 CSS。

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

        # 全局斜体（西文主槽）：按守卫结果抽取 italic 面，走 _ensure_font_file，
        # 产物路径加入运行时 inuse；关着时零额外抽取。
        latin_italic_faces = []
        latin_italic_paths = ()
        if italic_on:
            normal_weights = {w for w, face in
                              ((400, regular), (500, medium_used), (700, bold))
                              if face is not None}
            guarded = guard_italic_faces(
                normal_weights, _pick_italic_faces(entry, prefer_zh=not split_on), synth_none)
            if guarded:
                _require_fonttools_if_needed(list(guarded.values()))
                for weight in sorted(guarded):
                    path, mime = _ensure_font_file(guarded[weight])
                    url = self._server.register(path, mime)
                    latin_italic_faces.append((url, mime, weight))
                    latin_italic_paths += (path,)

        # CJK 槽：不做子集化，保持 1.4.2 的选面（zh 优先）与抽取流程
        cjk_detail = None
        cjk_faces = []
        cjk_paths = ()
        cjk_italic_faces = []
        cjk_italic_paths = ()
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
            if italic_on:
                cjk_normal_weights = {
                    w for w, face in zip((400, 500, 700), (cjk_reg, cjk_med, cjk_bold))
                    if face is not None}
                cjk_guarded = guard_italic_faces(
                    cjk_normal_weights, _pick_italic_faces(entry_cjk, prefer_zh=True),
                    synth_none)
                if cjk_guarded:
                    _require_fonttools_if_needed(list(cjk_guarded.values()))
                    for weight in sorted(cjk_guarded):
                        path, mime = _ensure_font_file(cjk_guarded[weight])
                        url = self._server.register(path, mime)
                        cjk_italic_faces.append((url, mime, weight))
                        cjk_italic_paths += (path,)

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
        inuse = [p for p in ((reg_path, medium_path, bold_path) + latin_italic_paths
                             + cjk_paths + cjk_italic_paths + full_paths)
                 if _is_cache_file(p)]
        _prune_font_cache(inuse)

        italic_faces_arg = {}
        if latin_italic_faces:
            italic_faces_arg[INTERNAL_FAMILY] = latin_italic_faces
        if cjk_italic_faces:
            italic_faces_arg[INTERNAL_FAMILY_CJK] = cjk_italic_faces
        css = self._build_css(latin_faces, cjk_faces, full_faces, chain, synth_none,
                              italic_on=italic_on, italic_faces=italic_faces_arg,
                              split_mode=split_on)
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
    def _build_css(latin_faces, cjk_faces, full_faces, chain, synth_none=False,
                   italic_on=False, italic_faces=(), split_mode=False):
        """生成注入 CSS（唯一入口）。

        内部族方案：西文槽 @font-face 挂 INTERNAL_FAMILY，CJK 槽挂 INTERNAL_FAMILY_CJK；
        西文槽剔字且 CJK 槽空时，西文字体的完整版 face 额外挂 INTERNAL_FAMILY_FULL
        占据栈的 CJK 位置（@font-face 真绑定，不依赖按名系统字体解析）。
        字体栈 = [西文族, CJK族(仅分槽开), Full族(仅兜底激活), ...chain]。chain 已按
        开关拼好（分槽开时含 "Motiva Sans" —— Steam 自带字体，PUA 图标字形在它里面，
        Steam 改名时这里与 _fallback_families 要跟着调整）。
        族名必须与模块级常量一致，漏一处会出现「payload 说 A、CSS 里叫 B」。

        split_mode（按语言注入）：西文族加非 CJK unicode-range、CJK 族加 CJK
        unicode-range，逐码位隔离脚本；只设 CJK 时把 Motiva Sans 提到 CJK 族前。
        关闭时保持单字体整包原行为（不加区间、不改栈序）。

        italic_on / italic_faces：全局斜体开关打开时，italic_faces 以 font-style:italic
        注册到对应内部族，并在全局规则追加 font-style: italic !important。
        italic_faces 接受 [(url, mime, weight)]（配主活动族）或
        {内部族名: [(url, mime, weight)]}（西文/CJK 槽各自对应族）。
        """
        # mime→format 映射唯一来源（后端）。前端 dist/index.js 的 FP_PREVIEW_MIME_FORMAT
        # 与此对应：新增格式时两处同改。
        fmt_of = {
            "font/woff2": "woff2",
            "font/woff": "woff",
            "font/otf": "opentype",
            "font/ttf": "truetype",
        }

        def face_rule(internal, url, mime, weight, style="normal", unicode_range=None):
            range_part = f"unicode-range:{unicode_range};" if unicode_range else ""
            return (
                f"@font-face{{font-family:\"{internal}\";font-style:{style};font-weight:{weight};"
                f"{range_part}font-display:swap;src:url(\"{url}\") format(\"{fmt_of.get(mime, 'truetype')}\");}}"
            )

        def italic_entries(family):
            if not italic_on:
                return []
            if isinstance(italic_faces, dict):
                entries = italic_faces.get(family)
            else:
                # 扁平列表：挂到当前主活动族（有西文用西文，否则 CJK/Full）
                primary = (INTERNAL_FAMILY if latin_faces else
                           INTERNAL_FAMILY_CJK if cjk_faces else INTERNAL_FAMILY_FULL)
                entries = italic_faces if family == primary else None
            return list(entries) if entries else []

        latin_rng = LATIN_FACE_UNICODE_RANGE if split_mode else None
        cjk_rng = CJK_FACE_UNICODE_RANGE if split_mode else None
        lines = []
        lines.extend(face_rule(INTERNAL_FAMILY, url, mime, weight,
                               unicode_range=latin_rng)
                     for url, mime, weight in latin_faces)
        lines.extend(face_rule(INTERNAL_FAMILY, url, mime, weight, style="italic",
                               unicode_range=latin_rng)
                     for url, mime, weight in italic_entries(INTERNAL_FAMILY))
        lines.extend(face_rule(INTERNAL_FAMILY_CJK, url, mime, weight,
                               unicode_range=cjk_rng)
                     for url, mime, weight in cjk_faces)
        lines.extend(face_rule(INTERNAL_FAMILY_CJK, url, mime, weight, style="italic",
                               unicode_range=cjk_rng)
                     for url, mime, weight in italic_entries(INTERNAL_FAMILY_CJK))
        lines.extend(face_rule(INTERNAL_FAMILY_FULL, url, mime, weight)
                     for url, mime, weight in full_faces)
        lines.extend(face_rule(INTERNAL_FAMILY_FULL, url, mime, weight, style="italic")
                     for url, mime, weight in italic_entries(INTERNAL_FAMILY_FULL))
        stack = []
        chain_items = list(chain)
        if latin_faces:
            stack.append(f'"{INTERNAL_FAMILY}"')
        if cjk_faces:
            if split_mode and not latin_faces and STEAM_UI_FONT in chain_items:
                # 只设 CJK 时西文走 Steam 原生 Motiva Sans，CJK 族由 unicode-range 守门
                chain_items.remove(STEAM_UI_FONT)
                stack.append(f'"{STEAM_UI_FONT}"')
            stack.append(f'"{INTERNAL_FAMILY_CJK}"')
        if full_faces:
            stack.append(f'"{INTERNAL_FAMILY_FULL}"')
        stack += [
            name if name in ("system-ui", "sans-serif", "serif", "monospace") else f'"{name}"'
            for name in chain_items
        ]
        # 用 html body / html body * 而不是 body / body *：
        # 与 tvdeck 这类主题的 `html, body, body *` 同为 !important 时，
        # 靠更高的特异性胜出，不依赖样式注入先后顺序。
        rule = ":root, html body, html body * { font-family: " + ", ".join(stack) + " !important;"
        if synth_none:
            # 禁用假加粗（已独立于分槽主开关，无条件生效）：
            # 只关字重合成，不碰斜体合成（font-synthesis-style 一律不动）
            rule += " font-synthesis-weight: none !important;"
        if italic_on:
            rule += " font-style: italic !important;"
        rule += " }"
        lines.append(rule)
        if italic_on:
            # 斜体合成墨迹右缘会越出贴边裁剪容器；只在该路径开启斜体时追加补偿规则
            lines.extend(italic_clip_css())
        return "\n".join(lines)

    async def _inject_main(self, source="user"):
        """主界面标题稳定，直接按候选注入。返回是否成功。

        source 决定成功时写哪个记账字段，见 _mark_inject。
        分区模式下 main 页可能零注入（该页无区域声明）：此时不算失败，
        返回 True 让注入窗口不重试（payload 的 zero_pages 从 _css_pages 推导）。
        """
        if "main" in self._hit:
            return True  # 已注入过：直接算成功，不重复注入
        candidates = list(TARGETS[0][2])
        # _cef_titles 内部是同步 urlopen（最多 3 个端口 × 0.5 s），必须挪出事件循环
        titles = await asyncio.to_thread(_cef_titles)
        if titles is None:
            # CEF 是硬前提（Decky Loader 自身就依赖它），拿不到 tab 列表只可能是调试口尚未就绪。
            # 不再按固定标题盲试，交给注入窗口退避重试，避免对不存在的 tab 发注定失败的 RPC。
            return False
        # 只在列表里真实存在的候选里挑，避免对不存在的 tab 发注定失败的 RPC
        candidates = [tab for tab in candidates if tab in titles]
        for tab in candidates:
            css = self._css_for(tab)
            if not css:
                # 分区模式该页零注入：有意为之，视为「无需注入」（不算失败，窗口不重试）
                log(f"main 页无区域声明：{tab} 零注入（分区模式）")
                return True
            css_id = await asyncio.to_thread(_replace_css, tab, css)
            if css_id:
                self._hit["main"] = {"tab": tab, "css_id": css_id, "alive": True}
                log(f"已注入 main -> {tab}")
                self._mark_inject(True, source)
                return True
        return False

    async def _inject_dynamic(self, key, source="user"):
        """QAM / MainMenu：标题带 uid，先按已知 uid 试，不行再扫。"""
        if key in self._hit:
            return True  # 已注入过：直接算成功，不重复注入
        prefix = DYNAMIC_PREFIX[key]
        if self._uid:
            tab = f"{prefix}{self._uid}"
            css = self._css_for(tab)
            if not css:
                log(f"{key} 页无区域声明：{tab} 零注入（分区模式）")
                return True
            css_id = await asyncio.to_thread(_replace_css, tab, css)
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
        css = self._css_for(tab)
        if not css:
            log(f"{key} 页无区域声明：{tab} 零注入（分区模式）")
            return True
        css_id = await asyncio.to_thread(_replace_css, tab, css)
        if css_id:
            self._hit[key] = {"tab": tab, "css_id": css_id, "alive": True}
            log(f"已注入 {key} -> {tab}（uid 发现 {uid}）")
            self._mark_inject(True, source)
            return True
        return False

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
            # 大屏弹窗命名 notificationtoasts_uid*，桌面弹窗 notificationtoasts_N_desktop，
            # 本插件只服务大屏，桌面弹窗一律跳过（不入账、不注入）。
            if title.endswith("_desktop"):
                return  # 桌面模式通知弹窗不属于大屏注入范围，跳过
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
        if tab in self._toasts:
            return
        css = self._css_for(tab)
        if not css:
            # 分区模式 toast 页无区域声明：零注入（弹窗按需创建，不需要重试）
            return
        css_id = await asyncio.to_thread(_replace_css, tab, css)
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

    # ---- 桌面编辑器（1.4.33 D2）----

    async def _start_inject_window(self, mode=None):
        """取消旧窗口，按当前模式开一个新的有界注入窗口。

        UI 模式事件可能连发：开窗必须串行，否则两个窗口会各写一份样式并存。
        """
        async with self._window_mutex():
            await self._stop_window()
            if not self._css and not self._css_pages:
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
        # 分槽开关状态：family_cjk 取 state 原值（主开关关闭时槽位即被清空，重开后为跟随系统），
        # 子开关默认值与 _prepare 同口径（synth_weight_none 缺省=开）
        base_active = _base_active_of(state)
        split = bool(state.get("cjk_split"))
        return {
            "ok": True,
            "inject_level": inject_level,
            "inject_text": inject_stamp,
            "heal_text": _heal_stamp(state),
            "mode": MODE_EXTRACT,
            "family": self._family,
            "family_cjk": state.get("family_cjk"),
            "has_css": bool(self._css) or any(self._css_pages.values()),
            # 未注入时编辑器样张实际使用的系统 UI 字体族名（fontconfig 解析，60s 缓存）
            "effective_font": effective_ui_font(),
            "targets": targets,
            "server": {"running": self._server.running, "port": self._server.port},
            # 桌面编辑器（D8）：本机编辑器地址（面板展示 + 点击复制，仅 127.0.0.1）。
            # 键新增只增不改，旧前端无感。
            "config_url": config_url(self._server),
            "woff2_ok": bool(_FT_CACHE.get("brotli_ok", False)),
            "fallback": self._detail.get("fallback", []),
            "zh": self._detail.get("zh"),
            "regular": self._detail.get("regular"),
            "medium": self._detail.get("medium"),
            "bold": self._detail.get("bold"),
            "cjk": self._detail.get("cjk"),
            "cjk_split": bool(state.get("cjk_split")),
            "synth_weight_none": bool(state.get("synth_weight_none", True)),
            "italic": bool(state.get("italic", False)),
            "auto_update_map": bool(state.get("auto_update_map", False)),
            "preview": bool(_preview_level_of(state) != 0),
            "preview_level": _preview_level_of(state),
            "expand_level": _expand_level_of(state),
            "preview_cache_mb": _preview_cache_mb_of(state),
            "face_cache_mb": _face_cache_mb_of(state),
            "strip": self._detail.get("strip") or {"done": False, "fallback": False},
            "full_backfill": bool(self._detail.get("full_backfill")),
            "uid": self._uid,
            "favorites": favorites,
            "history": list(state.get("history") or []),
            "cef": cef,
            # 后端持久化的常驻错误（与瞬时 error/error_key 通道分开，互不污染）
            "last_error": state.get("last_error"),
            # 分区注入：区域配置摘要（键新增只增不改，旧前端无感）
            "regions": region_summary(
                state.get("regions"), base_active, split,
                normalize_heading_mode(state.get("heading_mode"))),
            # 自定义槽摘要（新前端用；键新增只增不改，旧前端无感）
            "slots": slots_to_summary(_slots_from_state(state), base_active, split,
                                      default_font=state.get("default_font")),
            "base_active": base_active,
            "custom_slots_active": isinstance(state.get("custom_slots"), list),
            "region_mode": bool(self._css_pages),
            "region_notes": list(self._detail.get("region_notes") or []),
            "heading_fallback": bool(self._detail.get("heading_fallback")),
            # 分区模式下「该页无区域声明 = 有意零注入」的页面（面板据此不显示「未注入」）。
            # 从 _css_pages 直接推导，不依赖注入时序（动态注入是后台任务，取 payload 时可能还没跑完）
            "zero_pages": sorted(p for p in REGION_PAGES if not self._css_pages.get(p))
                           if self._css_pages else [],
        }


def _bind(obj):
    """Decky 3.3.1 的生命周期回调可能把类本身当 self 传进来，统一回落到实例。"""
    global _LIVE
    if isinstance(obj, Plugin):
        return obj
    if _LIVE is None:
        _LIVE = Plugin()
    return _LIVE
