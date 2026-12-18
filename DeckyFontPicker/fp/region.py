"""分区注入（Region Profiles）：按「页面 × 脚本」设整页字体。

模型（2026-12-15 精简）：
- 4 个页面：main（首页）/ menu（主菜单）/ qam / toast（通知弹窗），**每页一套**
- 1 个区域：body（整页字体）——heading（标题）/ control（按钮控件）已彻底移除
- 2 个脚本槽：latin / cjk
- **底座**（面板应用字体 state.family / family_cjk）非空 = 全局最高压制：
  四页 body 都用底座，区域声明保留在 state 里不生效；底座为空时本模块
  的声明才复活。底座非空时 plugin._prepare 走 1.7.3 原路径，本模块不参与。
- body 未声明 → Steam 原生（不生成规则）
- 不做 secondary：Steam 把次级文本实现成 CSS 变量值（--color-text-body-subtitle
  之类），消费它的选择器全是哈希 class，CSS 选择器原理上无法匹配变量值。
- 不做 emphasis：只找到商店促销钩子（StoreSale*），覆盖太窄，设了大部分地方
  没反应，承诺过度。

heading_mode 取值 A/B/C 仅保留兼容，已无标题区域可影响，行为一致。
"""

from __future__ import annotations

import os
import re

from .cache import _ensure_font_file, _ensure_latin_file, _is_cache_file
from .config import (CACHE_DIR, CJK_FACE_UNICODE_RANGE, DYNAMIC_PREFIX, EMOJI_FALLBACK,
                     LATIN_FACE_UNICODE_RANGE, PREFERRED_CJK, STEAM_UI_FONT,
                     TOAST_TAB_PREFIX)
from .fonts import _pick_faces, _pick_italic_faces, _strip_variant, guard_italic_faces
from .italic_clip import italic_clip_css
from .util import _cache_key, _require_fonttools_if_needed, log
from .deckthemes import get_mapping, translate_selector

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

REGION_SCHEMA_VERSION = 1

REGION_IDS = ("body",)

REGION_PAGES = ("main", "menu", "qam", "toast")

# 槽作用域：四页 + 壳层（shell，顶栏/底栏等所有页面常驻的外壳 UI）+ 未确认
# （unknown，页面未知的元素）；这两类槽的 CSS 都会并入所有 tab。
SLOT_PAGE_SCOPES = REGION_PAGES + ("shell", "unknown")

REGION_SCRIPTS = ("latin", "cjk")

# prepared 里默认页字体的保留键（含 @，槽 id 经 _safe_slot_id 不可能撞上）
DEFAULT_PREPARED_KEY = "@default"

# --------------------------------------------------------------------------- #
# 自定义槽（slot）常量：旧 REGION_* 全部保留，供 plugin.py 旧调用点继续使用
# --------------------------------------------------------------------------- #

SLOT_SCHEMA_VERSION = 2

_SLOT_ID_BAD_RE = re.compile(r"[^a-z0-9_-]+")
_SLOT_BAD_SELECTOR_CHARS = ("{", "}", ";", "@")  # §9.4：禁止规则注入字符
_SLOT_ORIGINS = ("preset", "user", "migrated")
# 注：§9.4/D5 的「槽上限 50」尚未拍板；plugin.add_slot 当前按无上限实现，
# 故 normalize_slots 不截断，避免用户第 51 个槽写入后被视图静默丢弃。

_SLOT_PAGE_LABELS = {"main": "首页", "menu": "主菜单", "qam": "快速设置", "toast": "通知"}
_SLOT_REGION_LABELS = {"body": "整页字体"}

# 标题方案（全局，非每页）：A/B/C 取值保留兼容，行为均已统一为 selector 路径。
HEADING_MODES = ("A", "B", "C")
DEFAULT_HEADING_MODE = "B"


def active_scripts(split=True):
    """当前生效的脚本槽。开关关（cjk_split=false）时只有 latin——cjk 声明
    原样留在 state 里但不生效、不进 CSS、effective 恒 None。默认 True 保证
    任何旧调用点不破。"""
    return REGION_SCRIPTS if split else ("latin",)

# 同一元素命中多区域时的显式优先级：control 最高、body 为基础。
# CSS 生成前用它做 selector 冲突去重，不靠规则顺序碰运气。
REGION_PRIORITY = ("control", "heading", "body")

# 区域模式回退链尾：Motiva Sans 保留 Steam 自带的 PUA 图标字形，
# emoji 与通用回退与 1.7.3 分槽路径口径一致。
REGION_FALLBACK_CHAIN = (STEAM_UI_FONT,) + tuple(EMOJI_FALLBACK) + ("system-ui", "sans-serif")

# 关「按语言注入」时的回退链尾：与基础编辑器 1.4.x 单槽路径（_build_chain /
# _fallback_families 的 split_on=False 分支）同口径——PREFERRED_CJK 里挑一个
# + emoji + 通用回退，且**不含 Motiva Sans**（此时不剔字，字体自带 CJK 字形，
# PUA 图标由用户所选字体的完整版承担，不再靠 Steam 自带字体兜底）。
# region.py 的 CSS 合成拿不到 families，无法按「已安装」动态挑族，故取
# PREFERRED_CJK 首项作为稳定默认值；该项与链尾其余部分一样是纯名字，不抽取。
REGION_SINGLE_CHAIN = (PREFERRED_CJK[0],) + tuple(EMOJI_FALLBACK) + ("system-ui", "sans-serif")

# 内部族名标签：区域 × 脚本 → 唯一族名（@font-face 挂它，CSS 变量引用它）
REGION_FAMILY_TAGS = {"heading": "Heading", "body": "Body", "control": "Control"}
REGION_SCRIPT_TAGS = {"latin": "Latin", "cjk": "CJK"}

# Selector Registry：代码内版本化常量，state 不存 selector、不联网。
# 证据来源：1.6 Phase 0 探针实测（Steam client build 1794536281 /
# CEF Chrome/126.0.6478.183）；2026-12-10 复核该 build 与 CEF 版本仍与基线一致。
# body 由基线规则承担，没有 selector。heading 仅首页有语义 h1-h6（主菜单/QAM
# 全是哈希 class 的 div，无语义标题元素），selector 只在方案 B 生效。
# control 只收干净的选择器：[role=button] 实测仅命中 19 个、无文本；.Focusable
# 命中 145 个且连同后代覆盖 94% 页面（含游戏列表面板），误伤正文，已删除。
# toast 页没有 verified 的 control 选择器（弹窗骨架只有 [role=alert] 容器）。
SELECTOR_REGISTRY_VERSION = "p0-verified-2"
SELECTOR_REGISTRY = (
    {
        "selector_id": "main-control-button", "page": "main", "region": "control",
        "selector": "[role=button]", "match_count": 18,
        "steam_build": "1794536281", "cef_build": "Chrome/126.0.6478.183",
        "confidence": "verified",
        "notes": "SteamUI 框架按钮容器；采样为主页骨架态",
    },
    {
        "selector_id": "main-heading-h", "page": "main", "region": "heading",
        "selector": "h1,h2,h3,h4,h5,h6", "match_count": 3,
        "steam_build": "1794536281", "cef_build": "Chrome/126.0.6478.183",
        "confidence": "verified",
        "notes": "首页 3 个 h2 语义标题（class 首个是哈希但标签是 h2）；仅方案 B 生效",
    },
    {
        "selector_id": "menu-control-menuitem", "page": "menu", "region": "control",
        "selector": "[role=menuitem]", "match_count": 8,
        "steam_build": "1794536281", "cef_build": "Chrome/126.0.6478.183",
        "confidence": "verified",
        "notes": "菜单项容器；采样为菜单关闭态骨架",
    },
    {
        "selector_id": "qam-control-tab", "page": "qam", "region": "control",
        "selector": "[role=tab]", "match_count": 7,
        "steam_build": "1794536281", "cef_build": "Chrome/126.0.6478.183",
        "confidence": "verified",
        "notes": "QAM 页签容器；采样为 QAM 关闭态骨架",
    },
)


# --------------------------------------------------------------------------- #
# 纯函数：规范化 / 解析
# --------------------------------------------------------------------------- #

def _norm_font_name(value):
    """槽内字体名收敛：非 str / 空串 / 纯空白 → None（未设置 = 继承）。"""
    if not isinstance(value, str):
        return None
    return value if value.strip() else None


def normalize_heading_mode(value):
    """标题方案收敛：非 str / 不在 HEADING_MODES → DEFAULT_HEADING_MODE（B）。

    老 state 无 heading_mode 键时读到 None → B，行为与规格缺省一致。纯函数。
    """
    if not isinstance(value, str) or value not in HEADING_MODES:
        return DEFAULT_HEADING_MODE
    return value


def region_internal_family(region, script):
    """区域内部族名：DFP-<区域>-<脚本>。"""
    return f"DFP-{REGION_FAMILY_TAGS[region]}-{REGION_SCRIPT_TAGS[script]}"


def page_of_tab(tab):
    """tab 名 → 页面 key（main / menu / qam / toast）。

    menu / qam 的 tab 永远带动态 uid 后缀，按 DYNAMIC_PREFIX 前缀匹配；
    弹窗按 TOAST_TAB_PREFIX 归 toast；其余（含主界面候选）归 main。纯函数。"""
    name = tab or ""
    for key, prefix in DYNAMIC_PREFIX.items():
        if name.startswith(prefix):
            return key
    if name.startswith(TOAST_TAB_PREFIX):
        return "toast"
    return "main"


def normalize_profiles(raw):
    """把 state 里的 regions 收敛成规范形，纯函数、绝不抛异常。

    返回 {page: {region: {"latin": str|None, "cjk": str|None}}}。
    坏结构（不是 dict / 页面不是 dict / 槽不是 dict / 未知页面或区域）一律丢弃，
    不报错——区域级配置损坏不应该让插件整体起不来。"""
    out = {page: {region: {"latin": None, "cjk": None} for region in REGION_IDS}
           for page in REGION_PAGES}
    if not isinstance(raw, dict):
        return out
    for page, regions in raw.items():
        if page not in REGION_PAGES or not isinstance(regions, dict):
            continue
        for region, slot in regions.items():
            if region not in REGION_IDS or not isinstance(slot, dict):
                continue
            for script in REGION_SCRIPTS:
                name = _norm_font_name(slot.get(script))
                if name:
                    out[page][region][script] = name
    return out


def has_declarations(profiles):
    """是否有任何区域显式声明（决定 plugin 走分区路径还是报「没选字体」）。"""
    for regions in (profiles or {}).values():
        for slot in (regions or {}).values():
            for script in REGION_SCRIPTS:
                if _norm_font_name((slot or {}).get(script)):
                    return True
    return False


def normalize_default_font(raw):
    """默认页字体（state.default_font）收敛成 {"latin": str|None, "cjk": str|None}。纯函数。"""
    out = {"latin": None, "cjk": None}
    if not isinstance(raw, dict):
        return out
    for script in REGION_SCRIPTS:
        name = _norm_font_name(raw.get(script))
        if name:
            out[script] = name
    return out


def has_default_font(raw):
    """默认页是否设置了任意脚本字体。"""
    norm = normalize_default_font(raw)
    return any(norm[s] for s in REGION_SCRIPTS)


def default_internal_family(script):
    """默认页字体内部族名：DFP-Default-Latin / DFP-Default-CJK。"""
    return f"DFP-Default-{REGION_SCRIPT_TAGS[script]}"


def resolve_page(page, profiles, split=True):
    """整页解析：({region: {"latin", "cjk"}}, notes)，None = Steam 原生。

    继承只在**本页内**发生（用户拍板「每页一套」）：区域未声明 → 跟本页 body；
    本页 body 未声明 → Steam 原生。没有全局区域层，也不做跨页继承。

    split=False（关「按语言注入」）时只有一个「字体」概念：两槽都只按 latin
    解析，cjk 槽的 resolved 恒为 None（state 里的 cjk 声明原样保留、不生效）。
    """
    notes = []
    norm = normalize_profiles(profiles)
    page_slots = norm.get(page) or {region: {"latin": None, "cjk": None}
                                    for region in REGION_IDS}
    body = page_slots.get("body") or {"latin": None, "cjk": None}
    resolved = {}
    for region in REGION_IDS:
        slot = page_slots.get(region) or {}
        pair = {}
        for script in REGION_SCRIPTS:
            if not split and script == "cjk":
                # 开关关：cjk 声明不生效，resolved 恒 None；绝不删 state 原值
                pair[script] = None
                continue
            own = _norm_font_name(slot.get(script))
            if own:
                pair[script] = own
                continue
            if region == "body":
                pair[script] = None  # 正文未声明 = Steam 原生，不继承任何东西
                continue
            inherited = _norm_font_name(body.get(script))
            pair[script] = inherited
            if inherited:
                notes.append(f"{page}.{region}.{script} 未声明 → 继承本页整页字体 {inherited!r}")
        resolved[region] = pair
    return resolved, notes


def resolve_selector_rules(page, resolved, registry=SELECTOR_REGISTRY,
                           heading_mode=DEFAULT_HEADING_MODE):
    """selector registry → 该页规则清单 [(region, selector)]，纯函数。

    - 只收 confidence=="verified" 且 page 匹配的条目；
    - heading 条目只在 heading_mode == "B"（精确匹配）时生效：B 之外首页标题
      退回字重降级 / 共用族，不加 h1-h6 selector 规则；
    - body 区域条目跳过（基线规则已覆盖，生成 `html body body,…` 属模板冗余）；
    - 该区域 latin/cjk 均为 None（Steam 原生）→ 不生成规则（无字体可套）；
    - 同一 selector 命中多区域 → 按 REGION_PRIORITY 去重（前优先）；
    - 输出按优先级升序（同优先级按 selector 字典序，保证确定性）。
    没有实测证据的 selector 永远进不了清单。
    """
    if not isinstance(registry, (list, tuple)):
        return []
    resolved = resolved if isinstance(resolved, dict) else {}
    heading_mode = normalize_heading_mode(heading_mode)
    candidates = []
    for entry in registry:
        if not isinstance(entry, dict) or entry.get("confidence") != "verified":
            continue
        if entry.get("page") != page:
            continue
        region = entry.get("region")
        if region not in REGION_IDS or region == "body":
            continue
        if region == "heading" and heading_mode != "B":
            continue  # 标题 selector 仅方案 B 生效（A/C 走字重或共用族）
        selector = entry.get("selector")
        if not isinstance(selector, str) or not selector.strip():
            continue
        fonts = resolved.get(region)
        if not isinstance(fonts, dict):
            continue
        if not any(_norm_font_name(fonts.get(s)) for s in REGION_SCRIPTS):
            continue  # 该区域最终无显式字体：规则只会复述正文/原生，不生成
        candidates.append((region, selector, REGION_PRIORITY.index(region)))
    best = {}
    for region, selector, index in candidates:
        prev = best.get(selector)
        if prev is None or index < prev[1]:
            best[selector] = (region, index)
    rules = [(region, selector) for selector, (region, _i) in best.items()]
    rules.sort(key=lambda item: (REGION_PRIORITY.index(item[0]), item[1]))
    return rules


# --------------------------------------------------------------------------- #
# 字体准备（会抽取、注册、落缓存）
# --------------------------------------------------------------------------- #

def prepare_region_faces(resolved, families, server, split=True):
    """对 resolved 每区域每脚本准备 faces。

    split=False（关「按语言注入」）：latin 槽走 1.4.x 单槽语义（prefer_zh=True
    选面 + 不剔字），cjk 槽产物一律 None（声明保留但不抽取、不注册），strip
    记账恒 false。split=True 保持分槽现状。

    返回 (out, paths, strip)：
    - out[region] = {"latin", "cjk", "faces", "families", "picked", "notes"}
      faces = {script: [(url, mime, weight), ...] | None}
      families = {script: 内部族名 | None}
      picked = {script: (reg, med, bold)}  # 字重降级切区间用
    - paths：本次实际产出/复用的缓存文件路径（供缓存保护）
    - strip：{"done": bool, "fallback": bool}（剔字记账，面板提示用，绝不静默）

    降级语义：单区域/单脚本失败（字体已卸载 / 选不到面 / 抽取异常）→ 该槽按
    未设置处理（记 note），不抛异常、不中断整次准备。同 (字体, 脚本) 只准备一次，
    多区域共用同一字体时复用产物（URL 相同，不重复抽取）。
    """
    families = families if isinstance(families, dict) else {}
    source = resolved if isinstance(resolved, dict) else {}
    out = {}
    paths = []
    strip = {"done": False, "fallback": False}
    memo = {}

    def prep_one(name, script):
        key = (name, script)
        if key in memo:
            return memo[key]
        notes = []
        if name and name not in families:
            notes.append(f"字体 {name!r} 不在系统中，该槽按未设置处理")
            name = None
        if not name:
            memo[key] = (None, (None, None, None), notes)
            return memo[key]
        if not split and script == "cjk":
            # 开关关：cjk 槽不生效——声明原样留在 state，但不抽取、不注册
            memo[key] = (None, (None, None, None), notes)
            return memo[key]
        try:
            entry = families[name]
            # 关时 latin 槽 = 1.4.x 单槽（prefer_zh=True、不剔字）；
            # 开时 latin prefer_zh=False 剔字、cjk prefer_zh=True 原抽取。
            prefer_zh = (script == "cjk") or not split
            reg, med, bold = _pick_faces(entry, prefer_zh=prefer_zh)
            subset = script == "latin" and split
            _require_fonttools_if_needed([reg, med, bold], subset_needed=subset)
            triples = []
            for face, weight in zip((reg, med, bold), (400, 500, 700)):
                if face is None:
                    continue
                if subset:
                    # 仅开时的西文槽走剔字通路（掩码语义与 1.7.3 分槽路径一致），
                    # 保证字体栈里西文槽不会抢走中日韩字形；关时不剔字。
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
            log(f"区域字体准备失败 {name!r}/{script}: {exc}")
            notes.append(f"准备失败（{exc}），该槽按未设置处理")
            memo[key] = (None, (None, None, None), notes)
            return memo[key]
        memo[key] = (triples or None, (reg, med, bold), notes)
        return memo[key]

    for region in REGION_IDS:
        base = source.get(region)
        base = base if isinstance(base, dict) else {}
        slot_out = {
            "latin": _norm_font_name(base.get("latin")),
            "cjk": _norm_font_name(base.get("cjk")),
            "faces": {s: None for s in REGION_SCRIPTS},
            "families": {s: None for s in REGION_SCRIPTS},
            "picked": {s: (None, None, None) for s in REGION_SCRIPTS},
            "notes": [],
        }
        for script in REGION_SCRIPTS:
            triples, picked, notes = prep_one(slot_out[script], script)
            slot_out["notes"].extend(f"{region}.{script}：{n}" for n in notes)
            if triples:
                slot_out["faces"][script] = triples
                slot_out["families"][script] = region_internal_family(region, script)
                slot_out["picked"][script] = picked
        out[region] = slot_out
    return out, paths, strip


# --------------------------------------------------------------------------- #
# CSS 合成（纯函数）
# --------------------------------------------------------------------------- #

def _stack_name(name):
    """区域栈名字渲染：多词名加引号（"Motiva Sans"），单词名与通用关键字不加。"""
    if " " in name and name not in ("system-ui", "sans-serif", "serif", "monospace"):
        return f'"{name}"'
    return name


def _isolation_range(script, split):
    """分槽模式下的字符区间：CJK 族只服务 CJK，西文族只服务非 CJK。"""
    if not split:
        return None
    return CJK_FACE_UNICODE_RANGE if script == "cjk" else LATIN_FACE_UNICODE_RANGE


def _stack_families(parts, chain, split):
    """拼接字体栈。parts=[(script, family_name), ...]（latin 在前，cjk 在后）。

    分槽模式下未设置西文字体、只设了 CJK 时，把 Steam 原生 Motiva Sans 提到
    CJK 族前面作为西文来源；CJK 族仍由 unicode-range 限定只服务 CJK 字符。
    非分槽模式保持原顺序，不改变单字体整包语义。
    """
    quoted = [f'"{name}"' for _script, name in parts]
    chain_list = list(chain or ())
    if split:
        has_latin = any(script == "latin" for script, _name in parts)
        has_cjk = any(script == "cjk" for script, _name in parts)
        if has_cjk and not has_latin:
            if STEAM_UI_FONT in chain_list:
                chain_list.remove(STEAM_UI_FONT)
            return ([_stack_name(STEAM_UI_FONT)] + quoted
                    + [_stack_name(name) for name in chain_list])
        if has_latin and STEAM_UI_FONT not in chain_list:
            # 全局关分槽但槽级 script_split=true 时，chain 可能还是单槽链（无 Motiva）
            return (quoted + [_stack_name(STEAM_UI_FONT)]
                    + [_stack_name(name) for name in chain_list])
    return quoted + [_stack_name(name) for name in chain_list]


def _default_split_of(slots, split):
    """默认页字体是否按分槽准备：全局开，或本页存在 script_split=true 的启用槽。"""
    if split:
        return True
    for slot in slots or ():
        if not isinstance(slot, dict) or not slot.get("enabled", True):
            continue
        if _slot_split(slot, split):
            return True
    return False


def build_region_css(page, prepared, slots=None, chain=None, synth_none=False, split=True,
                     heading_mode=DEFAULT_HEADING_MODE, italic_on=False,
                     italic_faces_on=None):
    """CSS 合成总入口，纯函数。

    slots=None（缺省）：旧区域路径，签名与行为与改造前完全一致（plugin.py 旧调用点不破）；
    slots 非 None：自定义槽路径，委托 build_slot_css（§4，按槽遍历、无基线分支、priority 源顺序）。

    prepared = prepare_region_faces / prepare_slot_faces 的 out（每区/槽带 faces / families / picked）。
    返回 (css, info)：info = {"heading_fallback": bool, "notes": [...]}，
    其中 heading_fallback 恒 False（字重降级路径已于 2026-12-13 删除）。

    heading_mode（全局标题方案，缺省 B）：取值 A/B/C 仅保留兼容，三者行为一致——
    heading 只走 resolve_selector_rules 的 verified selector（首页 h1-h6）生成
    自有族规则；页面无可用 selector 时不生成 heading 规则，也不造族、不降级、
    不影响正文。不改调用方 state 里的 heading_mode 值。synth_none / split 行为不变。

    split=False（关「按语言注入」）：var_parts 只加 latin 族（cjk 不进 CSS），
    链尾用 REGION_SINGLE_CHAIN（含 PREFERRED_CJK 兜底、不含 Motiva Sans）；
    split=True 保持现状。默认 True 保证旧调用点不破。

    结构（顺序固定）：
      1) @font-face：各区域自有产物（按族名去重）；
      2) :root 三个 --dfp-font-* 变量（与正文同栈的区域 = var(--dfp-font-body)）；
      3) body 基线规则（仅当本页正文有显式自有字体时才生成）；
      4) verified selector 规则（control 仅根选择器，heading 保持根 + 后代）。

    slots 非 None 时走 build_slot_css，结构见该函数 docstring。
    """
    if slots is not None:
        return build_slot_css(page, prepared, slots, chain=chain,
                              synth_none=synth_none, split=split, italic_on=italic_on,
                              italic_faces_on=italic_faces_on)
    if chain:
        chain = tuple(chain)
    else:
        chain = REGION_FALLBACK_CHAIN if split else REGION_SINGLE_CHAIN
    prepared = prepared if isinstance(prepared, dict) else {}
    notes = []

    def slot_of(region):
        slot = prepared.get(region)
        return slot if isinstance(slot, dict) else {}

    def faces_of(slot, script):
        faces = slot.get("faces")
        item = faces.get(script) if isinstance(faces, dict) else None
        return list(item) if isinstance(item, list) else []

    def family_of(slot, script):
        fams = slot.get("families")
        fam = fams.get(script) if isinstance(fams, dict) else None
        return fam or None

    def italic_faces_of(slot, script):
        faces = slot.get("italic_faces")
        item = faces.get(script) if isinstance(faces, dict) else None
        return list(item) if isinstance(item, list) else []

    def italic_on_of(slot):
        # 旧 regions 数据没有 italic 字段时按关处理，不改变老行为。
        return slot.get("italic") is True

    body_slot = slot_of("body")
    body_faces = {s: faces_of(body_slot, s) for s in REGION_SCRIPTS}
    # body_fams 只由 body 显式声明派生。
    body_fams = {s: (family_of(body_slot, s) if body_faces[s] else None)
                 for s in REGION_SCRIPTS}

    # resolved 形状（resolve_selector_rules 只看字体名）：从 prepared 反推。
    resolved = {region: {s: slot_of(region).get(s) for s in REGION_SCRIPTS}
                for region in REGION_IDS}
    rules = resolve_selector_rules(page, resolved, heading_mode="B")
    heading_fallback = False  # 兼容返回字段：字重降级路径已删除，恒 False

    def script_family_ref(region, slot, script):
        """返回 (族名 | None, 是否自有产物)；回落正文族仅用于变量去重。"""
        own = faces_of(slot, script)
        if own and own != body_faces[script]:
            return family_of(slot, script), True
        if body_fams[script]:
            return body_fams[script], False
        return None, False

    def var_parts(region):
        slot = slot_of(region)
        parts = []
        for script in active_scripts(split):
            fam, _own = script_family_ref(region, slot, script)
            if fam:
                parts.append((script, fam))
        return _stack_families(parts, chain, split)

    body_parts = var_parts("body")
    var_lines = []
    for region in REGION_IDS:
        parts = var_parts(region)
        value = ("var(--dfp-font-body)" if region != "body" and parts == body_parts
                 else ",".join(parts))
        var_lines.append(f"--dfp-font-{region}:{value}")

    fmt_of = {
        "font/woff2": "woff2",
        "font/woff": "woff",
        "font/otf": "opentype",
        "font/ttf": "truetype",
    }

    def face_rule(family, url, mime, weight_desc, style="normal", unicode_range=None):
        range_part = f"unicode-range:{unicode_range};" if unicode_range else ""
        return (
            f"@font-face{{font-family:\"{family}\";font-style:{style};font-weight:{weight_desc};"
            f"{range_part}font-display:swap;src:url(\"{url}\") format(\"{fmt_of.get(mime, 'truetype')}\");}}"
        )

    lines = []
    emitted = set()
    # 正文族先 emit：其余区域「与正文同源」的槽引用正文族、不重复 emit，
    # 所以正文自己的 @font-face 必须在这里落，否则整份 CSS 一个字体都没有。
    for script in REGION_SCRIPTS:
        fam = body_fams[script]
        if body_faces[script] and fam and fam not in emitted:
            emitted.add(fam)
            rng = _isolation_range(script, split)
            for url, mime, weight in body_faces[script]:
                lines.append(face_rule(fam, url, mime, weight, unicode_range=rng))
            if italic_on_of(body_slot):
                for url, mime, weight in italic_faces_of(body_slot, script):
                    lines.append(face_rule(fam, url, mime, weight, style="italic",
                                           unicode_range=rng))
    for region in REGION_IDS:
        slot = slot_of(region)
        for script in REGION_SCRIPTS:
            fam, own = script_family_ref(region, slot, script)
            if fam is None or not own or fam in emitted:
                continue
            emitted.add(fam)
            rng = _isolation_range(script, split)
            for url, mime, weight in faces_of(slot, script):
                lines.append(face_rule(fam, url, mime, weight, unicode_range=rng))
            if italic_on_of(slot):
                for url, mime, weight in italic_faces_of(slot, script):
                    lines.append(face_rule(fam, url, mime, weight, style="italic",
                                           unicode_range=rng))

    lines.append(":root{" + ";".join(var_lines) + "}")

    # 整页一个字体都没有（正文未声明 = Steam 原生，且没有任何 selector 规则）→
    # 返回空 CSS。注入一份只含 :root 变量的样式毫无意义，还会被 _replace_css 当作
    # 「已注入」记账，害得后续真正的注入被跳过。
    if not any(body_fams[s] for s in REGION_SCRIPTS) and not rules:
        return "", {"heading_fallback": heading_fallback, "notes": notes,
                    "empty": True}

    # body 基线规则：仅当本页正文真的有显式自有字体时生成（body_fams 只由 body 派生）。
    # 正文未声明 = Steam 原生，绝不能用回退链把原生字体顶掉。
    if any(body_fams[s] for s in REGION_SCRIPTS):
        baseline = "html body,html body *{font-family:var(--dfp-font-body)!important;"
        if synth_none:
            baseline += "font-synthesis-weight:none!important;"
        if italic_on_of(body_slot):
            baseline += "font-style:italic!important;"
        baseline += "}"
        lines.append(baseline)

    for region, selector in rules:
        # selector 可能是逗号列表；必须逐项加前缀，
        # 否则逗号后面的项裸奔成全局选择器，误伤页面其他元素。
        sels = [x.strip() for x in selector.split(",") if x.strip()]
        roots = ",".join("html body " + x for x in sels)
        descendants = ",".join("html body " + x + " *" for x in sels)
        selector_head = f"{roots},{descendants}"
        rule = (f"{selector_head}"
                f"{{font-family:var(--dfp-font-{region})!important;")
        if synth_none:
            rule += "font-synthesis-weight:none!important;"
        if italic_on_of(slot_of(region)):
            rule += "font-style:italic!important;"
        rule += "}"
        lines.append(rule)
    # 旧区域路径：只有本页实际有斜体槽时才追加墨迹裁切补偿
    if any(italic_on_of(slot_of(region)) for region in REGION_IDS):
        lines.extend(italic_clip_css())
    return "\n".join(lines), {"heading_fallback": heading_fallback, "notes": notes}


# --------------------------------------------------------------------------- #
# 缓存保护 / 摘要
# --------------------------------------------------------------------------- #

def region_cache_names(profiles, families):
    """按 regions 配置反推会用到缓存文件名（零抽取），供缓存保护集并入。

    与 prepare_region_faces 共用 _pick_faces / _cache_key 原语，键名推导规则一致。
    只做键名拼装，不抽取、不落盘。
    """
    names = []
    seen = set()
    norm = normalize_profiles(profiles)
    for page in REGION_PAGES:
        for region in REGION_IDS:
            for script in REGION_SCRIPTS:
                family = norm[page][region][script]
                if not family or (family, script) in seen:
                    continue
                seen.add((family, script))
                entry = (families or {}).get(family)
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


def region_summary(profiles, base_active, split=True,
                   heading_mode=DEFAULT_HEADING_MODE):
    """给 payload 的区域摘要（面板 / 编辑器只读展示用）。纯函数。

    base_active=True（底座非空）时 effective 全为 None——底座压制一切，
    调用方据此在界面显示「全局字体压制中」。

    split=False（关「按语言注入」）：declared 两键原样回（绝不删用户声明），
    effective.cjk 恒 None、effective.latin 照常；顶层新增 "split" 供前端定列数。
    顶层 "heading_mode" 供前端显示 / 回填当前标题方案（缺省 B）。
    """
    norm = normalize_profiles(profiles)
    pages = {}
    for page in REGION_PAGES:
        resolved, _notes = resolve_page(page, norm, split)
        regions = {}
        for region in REGION_IDS:
            declared = norm[page][region]
            regions[region] = {
                "declared": {s: declared[s] for s in REGION_SCRIPTS},
                "effective": ({"latin": None, "cjk": None} if base_active
                              else {"latin": resolved[region]["latin"],
                                    "cjk": resolved[region]["cjk"] if split else None}),
                "capability": _capability_of(page, region),
            }
        pages[page] = regions
    return {
        "schema_version": REGION_SCHEMA_VERSION,
        "base_active": bool(base_active),
        "selectors_version": SELECTOR_REGISTRY_VERSION,
        "split": bool(split),
        "heading_mode": normalize_heading_mode(heading_mode),
        "pages": pages,
    }


def _capability_of(page, region):
    """区域能力标注（界面徽章用）：如实告诉用户这个区域当前怎么生效。

    verified  = 有实测 selector，精确命中
    baseline  = 靠基线规则覆盖整页，不需要 selector
    weight    = 无 selector，靠字重区间降级
    none      = 本页没有可用 selector，设了不生成规则
    """
    if region == "body":
        return "baseline"
    if region == "heading":
        return "weight"
    for entry in SELECTOR_REGISTRY:
        if (entry["page"] == page and entry["region"] == region
                and entry["confidence"] == "verified"):
            return "verified"
    return "none"


# --------------------------------------------------------------------------- #
# 自定义区域槽（slot）：规范化 / 视图转换 / 准备 / CSS / 摘要
# --------------------------------------------------------------------------- #
# 设计规格：DeckyFontPicker-自定义区域槽-设计规格-20261213.md §2/§3/§4/§9。
# 纯函数、零运行时（无观察器/定时器/rAF）；旧 REGION_* 函数全部保留原签名，
# plugin.py 无需改动即可继续工作。

def _safe_slot_id(value):
    """槽 id 规范化：[^a-z0-9_-] → _（§2.2 / §9.4，防 CSS 注入）。纯函数。"""
    raw = value if isinstance(value, str) else ""
    safe = _SLOT_ID_BAD_RE.sub("_", raw)
    return safe or "slot"


def _norm_page_scope(value):
    """page_scope 校验：只留 SLOT_PAGE_SCOPES（四页 + shell/unknown），去重；空结果 = 全页 []。"""
    if not isinstance(value, (list, tuple)):
        return []
    return list(dict.fromkeys(p for p in value if p in SLOT_PAGE_SCOPES))


def _norm_selectors(value):
    """selector 校验：丢非 str/空/纯空白/规则注入字符，精确去重，逗号列表原样保留。"""
    if not isinstance(value, (list, tuple)):
        return []
    out, seen = [], set()
    for item in value:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text or any(ch in text for ch in _SLOT_BAD_SELECTOR_CHARS):
            continue
        if text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


def normalize_slots(raw):
    """把 state.custom_slots 收敛成规范槽列表（§2.2 字段契约），纯函数、绝不抛异常。

    - id 非法字符替换、空 id 补 'slot'、重复 id 追加 _2/_3… 保证唯一；
    - name 只接受 str（纯展示，不进 CSS）；enabled/builtin/descendants 收敛为 bool；
    - origin 只接受 preset/user/migrated；page_scope/selectors 见专用规范化；
    - priority 缺省 = 数组下标（越靠后越高）；script_split 只接受 bool/None；
    - font_latin/font_cjk 走 _norm_font_name（空 = 不注入）；
    - verify 只读字典原样保留（dict 拷贝），不参与 CSS 生成；
    - 不截断数量（D5 未拍板，与 plugin.add_slot 的无上限实现保持一致）。
    """
    if not isinstance(raw, (list, tuple)):
        return []
    out, used = [], set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        base = _safe_slot_id(item.get("id"))
        sid, suffix = base, 2
        while sid in used:
            sid = f"{base}_{suffix}"
            suffix += 1
        used.add(sid)

        enabled = item.get("enabled")
        if not isinstance(enabled, bool):
            enabled = True
        builtin = item.get("builtin")
        if not isinstance(builtin, bool):
            builtin = False
        origin = item.get("origin")
        if origin not in _SLOT_ORIGINS:
            origin = "user"
        priority = item.get("priority")
        if isinstance(priority, bool) or not isinstance(priority, (int, float)):
            priority = index
        script_split = item.get("script_split")
        if not isinstance(script_split, bool):
            script_split = None
        name = item.get("name")
        verify = item.get("verify")
        out.append({
            "id": sid,
            "name": name if isinstance(name, str) else "",
            "enabled": enabled,
            "builtin": builtin,
            "origin": origin,
            "page_scope": _norm_page_scope(item.get("page_scope")),
            "selectors": _norm_selectors(item.get("selectors")),
            "descendants": item.get("descendants") is True,
            "priority": priority,
            "script_split": script_split,
            "italic": bool(item.get("italic", False)),
            "font_latin": _norm_font_name(item.get("font_latin")),
            "font_cjk": _norm_font_name(item.get("font_cjk")),
            "verify": dict(verify) if isinstance(verify, dict) else {},
        })
    return out


def regions_to_slots(regions):
    """旧 regions → 每页一个 body 只读视图槽，纯函数、绝不写 state。

    仅供显式迁移 / 回滚使用：默认编辑器不再自动调用它生成中间列表槽。
    每个 page 生成一个槽：id=builtin_body_<page>，无 selector、page_scope=[page]，
    字体取 regions[page].body。heading / control 区域已彻底移除，不再生成槽。
    heading_mode 新模型不再参与决策（D2），本函数不读它。
    """
    norm = normalize_profiles(regions)
    slots = []
    for page in REGION_PAGES:
        for region in REGION_IDS:
            selectors = []
            for entry in SELECTOR_REGISTRY:
                if (entry.get("confidence") == "verified" and entry.get("page") == page
                        and entry.get("region") == region
                        and isinstance(entry.get("selector"), str)):
                    if entry["selector"] not in selectors:
                        selectors.append(entry["selector"])
            fonts = norm[page][region]
            slots.append({
                "id": f"builtin_{region}_{page}",
                "name": f"{_SLOT_PAGE_LABELS[page]} · {_SLOT_REGION_LABELS[region]}",
                "enabled": True,
                "builtin": True,
                "origin": "migrated",
                "page_scope": [page],
                "selectors": selectors,
                "descendants": False,
                "priority": len(slots),
                "script_split": None,
                "font_latin": fonts["latin"],
                "font_cjk": fonts["cjk"],
                "verify": {"source": "SELECTOR_REGISTRY", "verify_result": "verified"},
            })
    return normalize_slots(slots)


def resolve_view(state):
    """§3.1 读取优先级：custom_slots 是 list 则用它（权威），否则默认零槽。

    中间「自定义槽」列表默认空：不再从 regions 自动生成视图槽，用户必须从
    右侧「注入区域库」点 ＋ 显式创建。纯函数，任何情况下都不写 state。
    """
    if isinstance(state, dict):
        custom = state.get("custom_slots")
        if isinstance(custom, list):
            return normalize_slots(custom)
        return []
    return []


def _slot_split(slot, split):
    """槽级脚本覆盖（§2.2 / D7）：true=本槽双脚本；false=本槽只有 latin；null=继承全局。"""
    override = slot.get("script_split")
    if override is True:
        return True
    if override is False:
        return False
    return bool(split)


def _is_body_slot(slot):
    """是否为整页基线槽（builtin_body 或视图槽 builtin_body_<page>）。"""
    if not slot.get("builtin"):
        return False
    sid = slot.get("id") or ""
    return sid == "builtin_body" or sid.startswith("builtin_body_")


def active_slots_for_page(slots, page):
    """按 enabled + page_scope 过滤（[] = 全页），返回已规范化的槽列表。纯函数。"""
    out = []
    for slot in normalize_slots(slots):
        if not slot["enabled"]:
            continue
        scope = slot["page_scope"]
        if scope and page not in scope:
            continue
        out.append(slot)
    return out


def slot_internal_family(slot_id, script):
    """槽内部族名：DFP-Slot-<safe_id>-Latin / -CJK。"""
    tag = "Latin" if script == "latin" else "CJK"
    return f"DFP-Slot-{_safe_slot_id(slot_id)}-{tag}"


def _prep_slot_italic_face(name, script, families, server, split, normal_weights,
                           synth_none, memo, paths):
    """为斜体槽准备 italic 面：先 _pick_italic_faces 选面，再按 guard 决定是否注册。

    normal_weights 是该槽这一脚本实际注册的 normal 字重集合；守卫据此决定
    整槽回退（synth_none=True）或按字重回退（False）。无斜体面/守卫回退 → None，
    CSS 的 font-style:italic 仍由 build_slot_css 输出，浏览器合成 14°。
    """
    weights_key = tuple(sorted(w for w in (normal_weights or ()) if w is not None))
    key = ("italic", name, script, bool(synth_none), bool(split), weights_key)
    if key in memo:
        return memo[key]
    notes = []
    if (not name or name not in families or not weights_key
            or (not split and script == "cjk")):
        memo[key] = (None, notes)
        return memo[key]
    try:
        entry = families[name]
        prefer_zh = (script == "cjk") or not split
        italic_map = _pick_italic_faces(entry, prefer_zh=prefer_zh)
        guarded = guard_italic_faces(set(weights_key), italic_map, synth_none)
        if not guarded:
            memo[key] = (None, notes)
            return memo[key]
        _require_fonttools_if_needed(list(guarded.values()))
        triples = []
        for weight in sorted(guarded):
            path, mime = _ensure_font_file(guarded[weight])
            url = server.register(path, mime)
            triples.append((url, mime, weight))
            if _is_cache_file(path):
                paths.append(path)
    except Exception as exc:
        log(f"槽斜体字体准备失败 {name!r}/{script}: {exc}")
        notes.append(f"准备失败（{exc}），该槽斜体回退合成")
        memo[key] = (None, notes)
        return memo[key]
    memo[key] = (triples or None, notes)
    return memo[key]


def _prep_slot_face(name, script, families, server, split, memo, strip, paths):
    """prepare_slot_faces 内部原语：字体名 → (faces, picked, notes)；同 (字体,脚本) memo 去重。"""
    key = (name, script)
    if key in memo:
        return memo[key]
    notes = []
    if name and name not in families:
        notes.append(f"字体 {name!r} 不在系统中，该槽按未设置处理")
        name = None
    if not name or (not split and script == "cjk"):
        memo[key] = (None, (None, None, None), notes)
        return memo[key]
    try:
        entry = families[name]
        prefer_zh = (script == "cjk") or not split
        reg, med, bold = _pick_faces(entry, prefer_zh=prefer_zh)
        subset = script == "latin" and split
        _require_fonttools_if_needed([reg, med, bold], subset_needed=subset)
        triples = []
        for face, weight in zip((reg, med, bold), (400, 500, 700)):
            if face is None:
                continue
            if subset:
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
        memo[key] = (triples or None, (reg, med, bold), notes)
    except Exception as exc:
        log(f"槽字体准备失败 {name!r}/{script}: {exc}")
        notes.append(f"准备失败（{exc}），该槽按未设置处理")
        memo[key] = (None, (None, None, None), notes)
    return memo[key]


def prepare_slot_faces(slots, families, server, split=True, synth_none=True,
                       default_font=None, italic_on=False):
    """按槽准备 faces（§4.1），返回 (out, paths, strip)。

    out[slot_id] = {"latin", "cjk", "faces", "families", "picked",
                    "italic_faces", "notes"}，
    形状与 prepare_region_faces 的每区产物一致，便于 build_slot_css 复用。
    enabled=false 的槽不准备字体（out 里留空记录）；script_split 按槽覆盖全局 split。
    同 (字体,脚本) 只准备一次，多槽共用字体复用产物。
    italic_faces 对 slot["italic"] 或全局 italic_on 为真的槽准备（都关时零额外抽取）；
    synth_none 决定守卫走整槽回退还是按字重回退。
    default_font（默认页字体）准备后挂在 out[DEFAULT_PREPARED_KEY]，供 build_slot_css
    作为各槽未设置脚本的回退字体；默认页同样按需准备 italic 面（全局斜体或任一槽
    启用斜体时），split=False 且无分槽覆盖时 cjk 不生效。
    """
    families = families if isinstance(families, dict) else {}
    out, paths = {}, []
    strip = {"done": False, "fallback": False}
    memo = {}
    italic_memo = {}
    norm_slots = normalize_slots(slots)
    default_split = _default_split_of(norm_slots, split)
    need_default_italic = bool(italic_on) or any(
        slot["italic"] for slot in norm_slots if slot["enabled"])
    for slot in norm_slots:
        sid = slot["id"]
        slot_out = {
            "latin": slot["font_latin"],
            "cjk": slot["font_cjk"],
            "faces": {s: None for s in REGION_SCRIPTS},
            "families": {s: None for s in REGION_SCRIPTS},
            "picked": {s: (None, None, None) for s in REGION_SCRIPTS},
            "italic_faces": {s: None for s in REGION_SCRIPTS},
            "notes": [],
        }
        if slot["enabled"]:
            slot_split = _slot_split(slot, split)
            for script in REGION_SCRIPTS:
                if not slot_split and script == "cjk":
                    continue
                triples, picked, notes = _prep_slot_face(
                    slot[f"font_{script}"], script, families, server, slot_split,
                    memo, strip, paths)
                slot_out["notes"].extend(f"{sid}.{script}：{n}" for n in notes)
                if triples:
                    slot_out["faces"][script] = triples
                    slot_out["families"][script] = slot_internal_family(sid, script)
                    slot_out["picked"][script] = picked
                    if slot["italic"] or italic_on:
                        normal_weights = {w for w, face in zip((400, 500, 700), picked)
                                          if face is not None}
                        it_triples, it_notes = _prep_slot_italic_face(
                            slot[f"font_{script}"], script, families, server,
                            slot_split, normal_weights, synth_none, italic_memo, paths)
                        slot_out["notes"].extend(
                            f"{sid}.{script}.italic：{n}" for n in it_notes)
                        if it_triples:
                            slot_out["italic_faces"][script] = it_triples
        out[sid] = slot_out
    default = normalize_default_font(default_font)
    default_out = {
        "latin": default["latin"],
        "cjk": default["cjk"],
        "faces": {s: None for s in REGION_SCRIPTS},
        "families": {s: None for s in REGION_SCRIPTS},
        "picked": {s: (None, None, None) for s in REGION_SCRIPTS},
        "italic_faces": {s: None for s in REGION_SCRIPTS},
        "notes": [],
    }
    default_scripts = REGION_SCRIPTS if default_split else ("latin",)
    for script in default_scripts:
        # 全局关「按语言注入」时，默认西文仍是整包字体（不剔字、不加字符区间）；
        # 只有 CJK 声明在存在分槽槽位（global split 或 script_split=true）时才准备。
        script_split = split if script == "latin" else default_split
        triples, picked, notes = _prep_slot_face(
            default[script], script, families, server, script_split, memo, strip, paths)
        default_out["notes"].extend(f"default.{script}：{n}" for n in notes)
        if triples:
            default_out["faces"][script] = triples
            default_out["families"][script] = default_internal_family(script)
            default_out["picked"][script] = picked
            if need_default_italic:
                normal_weights = {w for w, face in zip((400, 500, 700), picked)
                                  if face is not None}
                it_triples, it_notes = _prep_slot_italic_face(
                    default[script], script, families, server, script_split,
                    normal_weights, synth_none, italic_memo, paths)
                default_out["notes"].extend(
                    f"default.{script}.italic：{n}" for n in it_notes)
                if it_triples:
                    default_out["italic_faces"][script] = it_triples
    out[DEFAULT_PREPARED_KEY] = default_out
    return out, paths, strip


_FONT_MIME_FMT = {
    "font/woff2": "woff2",
    "font/woff": "woff",
    "font/otf": "opentype",
    "font/ttf": "truetype",
}


def build_slot_css(page, prepared, slots, chain=None, synth_none=False, split=True,
                   italic_on=False, italic_faces_on=None):
    """自定义槽 CSS 合成（§4，纯函数、零运行时）。

    prepared = prepare_slot_faces 的 out（{slot_id: {faces,families,picked,...}}），
    另含 DEFAULT_PREPARED_KEY 下的默认页字体产物。
    slots 已由调用方按 page_scope + enabled 过滤更好；本函数仍再过滤一次以保证安全。

    默认页字体（默认回退）：
      - 四页（REGION_PAGES）始终输出默认字体基线（html body, html body *），
        任何未设置字体的槽/文本都跟随默认；
      - 槽自身某脚本设置了字体 → 该脚本用槽自身字体，并覆盖基线；
      - 槽只设置了一部分脚本 → 字体栈里未设置的脚本插入默认页对应字体，
        其余继续跟随默认；槽完全没设字体则只走基线。

    结构（顺序固定）：
      1) @font-face：遍历 active 槽 + 被引用的默认页字体，按族名去重 emit；
      2) :root 变量：--dfp-font-body（基线）+ 每槽 --dfp-slot-<safe_id>-font
         （与 body 同栈时取 var(--dfp-font-body)）；
      3) body 基线：内置 body 槽有字体或默认页字体非空时生成 **在槽规则之前**；
         槽规则在后，保证同特异性 !important 下覆盖基线；
      4) 槽规则：相同 selector 只留 priority 最高者；按 priority 升序输出（大的在后）；
         descendants=true 发 `根,根 *`，false 只发根（靠继承）；selector 逗号逐项拆前缀。

    方案 E 脚本隔离（仅有效 split=true）：CJK 族 @font-face 带 CJK unicode-range，
    西文族带非 CJK unicode-range；只设 CJK 时字体栈把 Motiva Sans 提到 CJK 族前，
    西文不再被 CJK 字体的拉丁字形抢走。split=false 的整包单字体槽不加区间、不改栈序。

    italic_on（全局斜体）：分区模式下同样输出全局主规则（只补 font-style，不覆盖槽字体），
    与底座路径的全局斜体同口径；槽自己的 italic 不依赖槽字体（Steam 原生也能只注入
    font-style），有字体时同时输出 font-family 与 font-style。
    italic_faces_on（斜体面准备开关）：shell/unknown 页不重复输出全局规则，但全局斜体
    仍需要槽/默认页字体的真斜体面；缺省与 italic_on 相同。

    无基线分支：builtin_body 被删且默认页字体为空时无基线规则，其它槽规则照常独立生效。
    空判定：本页无任何字体族、默认页字体、槽斜体声明且全局斜体关 → 返回空串，避免被记账为「已注入」。
    """
    if chain:
        chain = tuple(chain)
    else:
        chain = REGION_FALLBACK_CHAIN if split else REGION_SINGLE_CHAIN
    prepared = prepared if isinstance(prepared, dict) else {}
    italic_faces_needed = bool(italic_on if italic_faces_on is None else italic_faces_on)
    notes = []

    def face_rule(family, url, mime, weight_desc, style="normal", unicode_range=None):
        range_part = f"unicode-range:{unicode_range};" if unicode_range else ""
        return (
            f'@font-face{{font-family:"{family}";font-style:{style};font-weight:{weight_desc};'
            f'{range_part}font-display:swap;src:url("{url}") format("{_FONT_MIME_FMT.get(mime, "truetype")}");}}'
        )

    def global_italic_rule():
        rule = ":root, html body, html body * { font-style: italic !important;"
        if synth_none:
            rule += " font-synthesis-weight: none !important;"
        rule += " }"
        return rule

    active = active_slots_for_page(slots, page)

    def slot_of(sid):
        value = prepared.get(sid)
        return value if isinstance(value, dict) else {}

    def faces_of(slot, script):
        faces = slot.get("faces")
        item = faces.get(script) if isinstance(faces, dict) else None
        return list(item) if isinstance(item, list) else []

    def family_of(slot, script):
        fams = slot.get("families")
        fam = fams.get(script) if isinstance(fams, dict) else None
        return fam or None

    def italic_faces_of(slot, script):
        faces = slot.get("italic_faces")
        item = faces.get(script) if isinstance(faces, dict) else None
        return list(item) if isinstance(item, list) else []

    # 默认页字体：全局 split 决定基线脚本；但存在 script_split=true 的槽时，
    # 默认页 cjk 也要准备出来供该槽回退。非分槽槽位仍只吃整包 latin。
    default_raw = prepared.get(DEFAULT_PREPARED_KEY)
    default_raw = default_raw if isinstance(default_raw, dict) else {}
    default_split = _default_split_of(active, split)
    default_scripts = REGION_SCRIPTS if default_split else ("latin",)
    baseline_scripts = tuple(s for s in REGION_SCRIPTS if split or s == "latin")
    default_fams, default_faces = {}, {}
    for script in default_scripts:
        item = faces_of(default_raw, script)
        fam = family_of(default_raw, script)
        if item and fam:
            default_fams[script] = fam
            default_faces[script] = item

    # 先算每槽的生效脚本 / 自有族 / faces（族只由实际产物派生，不凭空造）
    metas = {}
    for slot in active:
        sid = slot["id"]
        slot_split = _slot_split(slot, split)
        scripts = tuple(s for s in REGION_SCRIPTS if slot_split or s == "latin")
        raw = slot_of(sid)
        fams, faces, italic_faces = {}, {}, {}
        for script in scripts:
            item = faces_of(raw, script)
            fam = family_of(raw, script)
            if item and fam:
                fams[script] = fam
                faces[script] = item
                if slot.get("italic") or italic_faces_needed:
                    italic = italic_faces_of(raw, script)
                    if italic:
                        italic_faces[script] = italic
        metas[sid] = {"slot": slot, "scripts": scripts, "split": slot_split,
                      "fams": fams, "faces": faces, "italic_faces": italic_faces}

    has_italic_slot = any(slot.get("italic") for slot in active)
    has_slot_fams = any(m["fams"] for m in metas.values())
    if not has_slot_fams and not default_fams and not has_italic_slot and not italic_on:
        return "", {"notes": notes, "empty": True, "rules": 0, "slot_count": len(active)}

    # 基线字体：body 槽自有字体优先，缺的脚本由默认页字体补齐；无 body 槽时直接用默认页字体。
    # 基线只在四页输出；shell/unknown 的 CSS 会并入四页，不重复输出基线。
    body_slot = next((s for s in active if _is_body_slot(s)), None)
    body_own_fams = {}
    if body_slot is not None:
        bm = metas[body_slot["id"]]
        for script in bm["scripts"]:
            if script in bm["fams"]:
                body_own_fams[script] = bm["fams"][script]
    baseline_fams = {}
    if page in REGION_PAGES:
        for script in baseline_scripts:
            fam = body_own_fams.get(script) or default_fams.get(script)
            if fam:
                baseline_fams[script] = fam
    has_baseline = bool(baseline_fams)
    body_parts = [(script, baseline_fams[script]) for script in baseline_scripts
                  if script in baseline_fams]
    body_names = [name for _script, name in body_parts]
    body_stack = _stack_families(body_parts, chain, split)

    if not has_baseline and not has_slot_fams and not has_italic_slot and not italic_on:
        return "", {"notes": notes, "empty": True, "rules": 0, "slot_count": len(active)}

    lines, emitted = [], set()
    # 默认页字体 @font-face：仅在会被基线或槽回退栈引用时输出
    for script in default_scripts:
        fam = default_fams.get(script)
        if not fam or fam in emitted:
            continue
        used = fam in baseline_fams.values()
        if not used:
            for slot in active:
                meta = metas[slot["id"]]
                if (meta["fams"] and script in meta["scripts"]
                        and script not in meta["fams"]):
                    used = True
                    break
        if not used:
            continue
        emitted.add(fam)
        rng = _isolation_range(
            script, split if script == "latin" else default_split)
        for url, mime, weight in default_faces.get(script, []):
            lines.append(face_rule(fam, url, mime, weight, unicode_range=rng))
        for url, mime, weight in italic_faces_of(default_raw, script):
            lines.append(face_rule(fam, url, mime, weight, style="italic",
                                   unicode_range=rng))
    for slot in active:
        meta = metas[slot["id"]]
        for script in meta["scripts"]:
            fam = meta["fams"].get(script)
            if not fam or fam in emitted:
                continue
            emitted.add(fam)
            rng = _isolation_range(script, meta["split"])
            for url, mime, weight in meta["faces"].get(script, []):
                lines.append(face_rule(fam, url, mime, weight, unicode_range=rng))
            for url, mime, weight in meta["italic_faces"].get(script, []):
                lines.append(face_rule(fam, url, mime, weight, style="italic",
                                       unicode_range=rng))

    var_lines = []
    if has_baseline:
        var_lines.append("--dfp-font-body:" + ",".join(body_stack))
    for slot in active:
        meta = metas[slot["id"]]
        if not meta["fams"]:
            continue
        # 槽自身字体优先；未设置（或没有产物）的脚本用默认页字体兜底
        parts = []
        for script in meta["scripts"]:
            fam = meta["fams"].get(script) or default_fams.get(script)
            if fam:
                parts.append((script, fam))
        part_names = [name for _script, name in parts]
        value = ("var(--dfp-font-body)"
                 if has_baseline and meta["split"] == split and part_names == body_names
                 else ",".join(_stack_families(parts, chain, meta["split"])))
        var_lines.append(f'--dfp-slot-{_safe_slot_id(slot["id"])}-font:{value}')
    if var_lines:
        lines.append(":root{" + ";".join(var_lines) + "}")
    # 全局斜体在分区模式同样是总开关：只追加 font-style，不触碰槽字体栈。
    if italic_on:
        lines.append(global_italic_rule())

    # body 基线在下（内置 body 槽有字体或默认页字体非空时）；槽规则在上，后写覆盖基线
    if has_baseline:
        baseline = "html body,html body *{font-family:var(--dfp-font-body)!important;"
        if synth_none:
            baseline += "font-synthesis-weight:none!important;"
        baseline += "}"
        lines.append(baseline)

    # 相同 selector 字符串：只保留 priority 最高者（§4.3）
    # DeckThemes 翻译：旧版 class 哈希按对照表（stable/beta.json）换成最新 class；表未覆盖的原样保留
    mapping = get_mapping()
    best = {}
    for slot in active:
        # 有字体族 → 输出字体规则；槽勾了斜体 → 即使没有槽字体也要输出只含 font-style 的规则
        if not metas[slot["id"]]["fams"] and not slot.get("italic"):
            continue
        for selector in slot["selectors"]:
            current = translate_selector(selector, mapping) if mapping else selector
            sels = [x.strip() for x in current.split(",") if x.strip()]
            if not sels:
                continue
            prev = best.get(current)
            if prev is None or slot["priority"] > prev["slot"]["priority"]:
                best[current] = {"slot": slot, "sels": sels}

    # 不同 selector 命中同节点：靠 CSS 源顺序，priority 升序输出（大的在后）
    ordered = sorted(best.values(), key=lambda e: (e["slot"]["priority"], e["slot"]["id"]))
    for entry in ordered:
        slot, sels = entry["slot"], entry["sels"]
        meta = metas[slot["id"]]
        roots = ",".join("html body " + x for x in sels)
        if slot["descendants"]:
            descendants = ",".join("html body " + x + " *" for x in sels)
            head = f"{roots},{descendants}"
        else:
            head = roots
        decls = ""
        if meta["fams"]:
            decls += f"font-family:var(--dfp-slot-{_safe_slot_id(slot['id'])}-font)!important;"
            if synth_none:
                decls += "font-synthesis-weight:none!important;"
        if slot.get("italic"):
            decls += "font-style:italic!important;"
        if not decls:
            continue
        lines.append(f"{head}{{{decls}}}")

    # 自定义槽路径：全局斜体或任一槽斜体声明开启时追加裁切补偿规则
    if italic_on or any(slot.get("italic") for slot in active):
        lines.extend(italic_clip_css())
    return "\n".join(lines), {"notes": notes, "empty": False, "rules": len(ordered),
                              "baseline": has_baseline, "slot_count": len(active)}


def slot_cache_names(slots, families, synth_none=True, split=True, default_font=None,
                     italic_on=False):
    """按 slots 反推会用到的缓存文件名（零抽取），供缓存保护集并入（§4.1）。

    slot["italic"] 或全局 italic_on 为真的槽额外用 _pick_italic_faces +
    guard_italic_faces 反推 italic 面的缓存名；守卫输入 normal_weights 与
    prepare_slot_faces 实际注册的 normal 字重同口径（_pick_faces 的非空字重）。
    synth_none 缺省 True（state.synth_weight_none 后端缺省值）；split 与
    prepare_slot_faces 的 split 同口径（关时西文槽 prefer_zh=True）。
    default_font（默认页字体）同样反推普通 face；有斜体需求（全局斜体或任一
    槽斜体）时一并反推默认页 italic 面缓存名。
    """
    norm_slots = normalize_slots(slots)
    default_split = _default_split_of(norm_slots, split)
    need_default_italic = bool(italic_on) or any(
        slot["italic"] for slot in norm_slots if slot["enabled"])
    names, seen, italic_seen = [], set(), set()
    for slot in norm_slots:
        if not slot["enabled"]:
            continue
        slot_split = _slot_split(slot, split)
        for script in REGION_SCRIPTS:
            family = slot[f"font_{script}"]
            if not family:
                continue
            entry = (families or {}).get(family)
            if entry is None:
                continue
            prefer_zh = (script == "cjk") or not slot_split
            picked = None
            if (family, script) not in seen:
                seen.add((family, script))
                picked = _pick_faces(entry, prefer_zh=prefer_zh)
                for face in picked:
                    if face is None:
                        continue
                    key = _cache_key(face)
                    names.append(os.path.join(CACHE_DIR, f"{key}.ttf"))
                    names.append(os.path.join(CACHE_DIR, f"{key}.woff2"))
                    if script == "latin":
                        variant = _strip_variant()
                        names.append(os.path.join(CACHE_DIR, f"{key}{variant}.ttf"))
                        names.append(os.path.join(CACHE_DIR, f"{key}{variant}.woff2"))
            if (slot["italic"] or italic_on) and (slot_split or script == "latin"):
                ikey = (family, script, bool(synth_none), bool(slot_split))
                if ikey in italic_seen:
                    continue
                italic_seen.add(ikey)
                if picked is None:
                    picked = _pick_faces(entry, prefer_zh=prefer_zh)
                normal_weights = {w for w, face in zip((400, 500, 700), picked)
                                  if face is not None}
                guarded = guard_italic_faces(
                    normal_weights, _pick_italic_faces(entry, prefer_zh=prefer_zh),
                    synth_none)
                for face in guarded.values():
                    key = _cache_key(face)
                    names.append(os.path.join(CACHE_DIR, f"{key}.ttf"))
                    names.append(os.path.join(CACHE_DIR, f"{key}.woff2"))
    default = normalize_default_font(default_font)
    default_scripts = REGION_SCRIPTS if default_split else ("latin",)
    for script in default_scripts:
        family = default[script]
        if not family:
            continue
        entry = (families or {}).get(family)
        if entry is None:
            continue
        script_split = split if script == "latin" else default_split
        prefer_zh = (script == "cjk") or not script_split
        picked = _pick_faces(entry, prefer_zh=prefer_zh)
        for face in picked:
            if face is None:
                continue
            key = _cache_key(face)
            names.append(os.path.join(CACHE_DIR, f"{key}.ttf"))
            names.append(os.path.join(CACHE_DIR, f"{key}.woff2"))
            if script == "latin":
                variant = _strip_variant()
                names.append(os.path.join(CACHE_DIR, f"{key}{variant}.ttf"))
                names.append(os.path.join(CACHE_DIR, f"{key}{variant}.woff2"))
        if need_default_italic:
            normal_weights = {w for w, face in zip((400, 500, 700), picked)
                              if face is not None}
            guarded = guard_italic_faces(
                normal_weights, _pick_italic_faces(entry, prefer_zh=prefer_zh),
                synth_none)
            for face in guarded.values():
                key = _cache_key(face)
                names.append(os.path.join(CACHE_DIR, f"{key}.ttf"))
                names.append(os.path.join(CACHE_DIR, f"{key}.woff2"))
    return names


def _capability_of_slot(slot):
    """槽能力徽章：baseline / verified / mishit / none（供 slots_to_summary / UI）。"""
    if _is_body_slot(slot):
        return "baseline"
    result = (slot.get("verify") or {}).get("verify_result")
    if result == "precise":
        return "verified"
    if result == "mis-hit":
        return "mishit"
    return "none"


def slots_to_summary(slots, base_active=False, split=True, default_font=None):
    """槽摘要（替代 region_summary 的新形态），纯函数、只读。

    每槽给 declared/effective/capability；base_active=True 时 effective 全 None
    （基座压制）；enabled=false 的槽 effective 也为 None。script_split 按槽覆盖。
    默认页字体（default_font）按脚本补进 effective：槽自身声明优先，未设置的脚本
    回退默认页字体；顶层同时回传 default_font 供编辑器默认页展示。
    """
    default = normalize_default_font(default_font)
    rows = []
    for slot in normalize_slots(slots):
        declared = {"latin": slot["font_latin"], "cjk": slot["font_cjk"]}
        slot_split = _slot_split(slot, split)
        if base_active or not slot["enabled"]:
            effective = {"latin": None, "cjk": None}
        else:
            effective = {
                "latin": declared["latin"] or default["latin"],
                "cjk": (declared["cjk"] or default["cjk"]) if slot_split else None,
            }
        rows.append({
            "id": slot["id"],
            "name": slot["name"],
            "enabled": slot["enabled"],
            "builtin": slot["builtin"],
            "origin": slot["origin"],
            "page_scope": list(slot["page_scope"]),
            "selectors": list(slot["selectors"]),
            "descendants": slot["descendants"],
            "priority": slot["priority"],
            "script_split": slot["script_split"],
            "italic": slot["italic"],
            "declared": declared,
            "effective": effective,
            "capability": _capability_of_slot(slot),
            "verify": dict(slot["verify"]),
        })
    capabilities = {}
    for row in rows:
        capabilities[row["capability"]] = capabilities.get(row["capability"], 0) + 1
    return {
        "schema_version": SLOT_SCHEMA_VERSION,
        "base_active": bool(base_active),
        "split": bool(split),
        "default_font": default,
        "count": len(rows),
        "slots": rows,
        "capabilities": capabilities,
    }
