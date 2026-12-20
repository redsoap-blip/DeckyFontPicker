"""字体注入模型：自定义槽（slot）+ 默认页字体（default_font）。

- 4 个内置页面：main（首页）/ menu（主菜单）/ qam / toast（通知弹窗）
- 槽作用域：四页 + shell（顶栏/底栏等常驻外壳）+ unknown；另有自定义页 page_xxx
- 2 个脚本槽：latin / cjk
- **底座**（面板应用字体 state.family / family_cjk）非空 = 全局最高压制：
  槽字体不生效；底座为空时槽与默认页字体生效。
- 未设置字体 → Steam 原生（不生成规则）
"""

from __future__ import annotations

import re

from .cache import _ensure_font_file, _ensure_latin_file, _is_cache_file, cache_paths_for
from .config import (CJK_FACE_UNICODE_RANGE, DYNAMIC_PREFIX, LATIN_FACE_UNICODE_RANGE,
                     PREFERRED_CJK, STEAM_UI_FONT, TOAST_TAB_PREFIX)
from .fonts import (_pick_faces, _pick_italic_faces, _strip_variant, FULL_FALLBACK_TAIL,
                    guard_italic_faces, normal_face_weights)
from .italic_clip import italic_clip_css
from .util import _cache_key, _require_fonttools_if_needed, log
from .deckthemes import get_mapping, translate_selector

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

REGION_PAGES = ("main", "menu", "qam", "toast")

# 槽作用域：四页 + 壳层（shell，顶栏/底栏等所有页面常驻的外壳 UI）+ 未确认
# （unknown，页面未知的元素）；这两类槽的 CSS 都会并入所有 tab。
SLOT_PAGE_SCOPES = REGION_PAGES + ("shell", "unknown")

# 自定义页（收藏夹）：id 形如 page_xxxxxxxx，只是一组元素的集合，不绑定某个真实页面；
# 启用时，挂在它名下的槽按各自 target_pages（缺省 = 所有页面）注入到对应真实页面。
CUSTOM_PAGE_ID_RE = re.compile(r"^page_[a-z0-9_-]{1,32}$")

# 可做页面级启停的内置页面：默认页（缺省字体基线）+ 六个槽作用域
BUILTIN_PAGES = ("default",) + SLOT_PAGE_SCOPES

REGION_SCRIPTS = ("latin", "cjk")


def normalize_disabled_pages(raw):
    """内置页面停用列表收敛：只留合法内置页 id，去重保序。纯函数。"""
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    for item in raw:
        if isinstance(item, str) and item in BUILTIN_PAGES and item not in out:
            out.append(item)
    return out

# prepared 里默认页字体的保留键（含 @，槽 id 经 _safe_slot_id 不可能撞上）
DEFAULT_PREPARED_KEY = "@default"

# --------------------------------------------------------------------------- #
# 自定义槽（slot）常量
# --------------------------------------------------------------------------- #

SLOT_SCHEMA_VERSION = 2

_SLOT_ID_BAD_RE = re.compile(r"[^a-z0-9_-]+")
_SLOT_BAD_SELECTOR_CHARS = ("{", "}", ";", "@")  # §9.4：禁止规则注入字符
_SLOT_ORIGINS = ("preset", "user")
# 注：§9.4/D5 的「槽上限 50」尚未拍板；plugin.add_slot 当前按无上限实现，
# 故 normalize_slots 不截断，避免用户第 51 个槽写入后被视图静默丢弃。

# 槽模式回退链尾：Motiva Sans 保留 Steam 自带的 PUA 图标字形，
# emoji 与通用回退与分槽路径口径一致。
REGION_FALLBACK_CHAIN = (STEAM_UI_FONT,) + FULL_FALLBACK_TAIL

# 关「按语言注入」时的回退链尾：PREFERRED_CJK 首项 + emoji + 通用回退，
# 且不含 Motiva Sans（字体自带 CJK 字形）。
REGION_SINGLE_CHAIN = (PREFERRED_CJK[0],) + FULL_FALLBACK_TAIL


# --------------------------------------------------------------------------- #
# 纯函数：规范化 / 解析
# --------------------------------------------------------------------------- #

def _norm_font_name(value):
    """槽内字体名收敛：非 str / 空串 / 纯空白 → None（未设置 = 继承）。"""
    if not isinstance(value, str):
        return None
    return value if value.strip() else None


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
    return f"DFP-Default-{'Latin' if script == 'latin' else 'CJK'}"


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


# --------------------------------------------------------------------------- #
# 自定义槽（slot）：规范化 / 视图转换 / 准备 / CSS / 摘要
# --------------------------------------------------------------------------- #
# 设计规格：DeckyFontPicker-自定义区域槽-设计规格-20261213.md §2/§3/§4/§9。
# 纯函数、零运行时（无观察器/定时器/rAF）。

def _safe_slot_id(value):
    """槽 id 规范化：[^a-z0-9_-] → _（§2.2 / §9.4，防 CSS 注入）。纯函数。"""
    raw = value if isinstance(value, str) else ""
    safe = _SLOT_ID_BAD_RE.sub("_", raw)
    return safe or "slot"


def _is_scope_id(page):
    """合法页面作用域 id：内置六页，或自定义页 id（page_xxx）。"""
    return isinstance(page, str) and (
        page in SLOT_PAGE_SCOPES or CUSTOM_PAGE_ID_RE.match(page) is not None)


def _norm_page_scope(value):
    """page_scope 校验：只留内置页面或自定义页 id，去重；空结果 = 全页 []。"""
    if not isinstance(value, (list, tuple)):
        return []
    return list(dict.fromkeys(p for p in value if _is_scope_id(p)))


def _norm_target_pages(value):
    """槽的自定义页生效范围：内置页面子集，去重；[] = 所有页面。"""
    if not isinstance(value, (list, tuple)):
        return []
    valid = [p for p in value if isinstance(p, str) and p in SLOT_PAGE_SCOPES]
    return list(dict.fromkeys(valid))


def slot_target_pages(slot):
    """槽在自定义页里的生效页面列表（[] = 所有页面）。"""
    tp = slot.get("target_pages")
    if not isinstance(tp, (list, tuple)):
        return []
    return list(tp)


def custom_page_map(custom_pages=None):
    """自定义页 id → 规范条目 的映射（过滤非法/重复项）。"""
    return {cp["id"]: cp for cp in normalize_custom_pages(custom_pages or ())}


def slot_applies_to_page(slot, page, pages):
    """槽是否在真实页面 page 生效；pages 为 custom_page_map() 的结果。"""
    scope = slot.get("page_scope")
    if not isinstance(scope, (list, tuple)) or not scope:
        return True
    targets = slot_target_pages(slot)
    for item in scope:
        if item == page:
            return True
        cp = pages.get(item)
        if cp and cp["enabled"] and (not targets or page in targets):
            return True
    return False


def normalize_custom_pages(raw):
    """把 state.custom_pages 收敛成规范列表（纯函数、绝不抛异常）。

    自定义页 = 收藏夹（元素集合），不绑定单一真实页面。每项：{id, name, enabled}
    - id 必须匹配 page_[a-z0-9_-]{1,32}，不合法或重复的条目忽略；
    - name 非空字符串，最长 40 字，缺省「自定义页面」；
    - enabled 缺省 True（新建即生效）。
    """
    if not isinstance(raw, (list, tuple)):
        return []
    out, used = [], set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        sid = item.get("id")
        if not isinstance(sid, str) or not CUSTOM_PAGE_ID_RE.match(sid) or sid in used:
            continue
        used.add(sid)
        name = item.get("name")
        name = name.strip() if isinstance(name, str) else ""
        enabled = item.get("enabled")
        if not isinstance(enabled, bool):
            enabled = True
        out.append({
            "id": sid,
            "name": name[:40] or "自定义页面",
            "enabled": enabled,
        })
    return out


def normalize_selectors(value):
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
    - origin 只接受 preset/user；page_scope/selectors 见专用规范化；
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
            "target_pages": _norm_target_pages(item.get("target_pages")),
            "selectors": normalize_selectors(item.get("selectors")),
            "descendants": item.get("descendants") is True,
            "priority": priority,
            "script_split": script_split,
            "italic": bool(item.get("italic", False)),
            "font_latin": _norm_font_name(item.get("font_latin")),
            "font_cjk": _norm_font_name(item.get("font_cjk")),
            "verify": dict(verify) if isinstance(verify, dict) else {},
        })
    return out


def _slot_split(slot, split):
    """槽级脚本覆盖（§2.2 / D7）：true=本槽双脚本；false=本槽只有 latin；null=继承全局。"""
    override = slot.get("script_split")
    if override is True:
        return True
    if override is False:
        return False
    return bool(split)


def _is_body_slot(slot):
    """是否为整页基线槽（builtin_body）。"""
    return bool(slot.get("builtin")) and slot.get("id") == "builtin_body"


def active_slots_for_page(slots, page, custom_pages=None):
    """按 enabled + page_scope + target_pages 过滤，返回已规范化的槽列表。纯函数。

    - page_scope 为空 = 所有页面；
    - page_scope 直接含 page = 本页生效；
    - page_scope 含自定义页 id：该自定义页启用，且槽的 target_pages（[] = 所有页面）
      包含 page 时生效。
    """
    pages = custom_page_map(custom_pages)
    return [slot for slot in normalize_slots(slots)
            if slot["enabled"] and slot_applies_to_page(slot, page, pages)]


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
                    "italic_faces", "notes"}，供 build_slot_css 使用。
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
                        normal_weights = normal_face_weights(*picked)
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
                normal_weights = normal_face_weights(*picked)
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


def font_face_rule(family, url, mime, weight_desc, style="normal", unicode_range=None):
    """生成一条 @font-face 规则（region 槽与 plugin 底座 CSS 共用）。"""
    range_part = f"unicode-range:{unicode_range};" if unicode_range else ""
    return (
        f'@font-face{{font-family:"{family}";font-style:{style};font-weight:{weight_desc};'
        f'{range_part}font-display:swap;src:url("{url}") format("{_FONT_MIME_FMT.get(mime, "truetype")}");}}'
    )


def global_italic_rule(synth_none=False):
    """全局斜体主规则（region 槽与 plugin 底座 CSS 共用）。"""
    rule = ":root, html body, html body * { font-style: italic !important;"
    if synth_none:
        rule += " font-synthesis-weight: none !important;"
    rule += " }"
    return rule


def build_slot_css(page, prepared, slots, chain=None, synth_none=False, split=True,
                   italic_on=False, italic_faces_on=None, custom_pages=None):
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
    active = active_slots_for_page(slots, page, custom_pages)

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
            lines.append(font_face_rule(fam, url, mime, weight, unicode_range=rng))
        for url, mime, weight in italic_faces_of(default_raw, script):
            lines.append(font_face_rule(fam, url, mime, weight, style="italic",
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
                lines.append(font_face_rule(fam, url, mime, weight, unicode_range=rng))
            for url, mime, weight in meta["italic_faces"].get(script, []):
                lines.append(font_face_rule(fam, url, mime, weight, style="italic",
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
        lines.append(global_italic_rule(synth_none))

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
        lines.append(f"{head}{{{decls}}}")

    # 自定义槽路径：全局斜体或任一槽斜体声明开启时追加裁切补偿规则
    if italic_on or has_italic_slot:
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
                    names.extend(cache_paths_for(key))
                    if script == "latin":
                        names.extend(cache_paths_for(key, _strip_variant()))
            if (slot["italic"] or italic_on) and (slot_split or script == "latin"):
                ikey = (family, script, bool(synth_none), bool(slot_split))
                if ikey in italic_seen:
                    continue
                italic_seen.add(ikey)
                if picked is None:
                    picked = _pick_faces(entry, prefer_zh=prefer_zh)
                normal_weights = normal_face_weights(*picked)
                guarded = guard_italic_faces(
                    normal_weights, _pick_italic_faces(entry, prefer_zh=prefer_zh),
                    synth_none)
                for face in guarded.values():
                    names.extend(cache_paths_for(_cache_key(face)))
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
            names.extend(cache_paths_for(key))
            if script == "latin":
                names.extend(cache_paths_for(key, _strip_variant()))
        if need_default_italic:
            normal_weights = normal_face_weights(*picked)
            guarded = guard_italic_faces(
                normal_weights, _pick_italic_faces(entry, prefer_zh=prefer_zh),
                synth_none)
            for face in guarded.values():
                names.extend(cache_paths_for(_cache_key(face)))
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
    """槽摘要，纯函数、只读。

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
            "target_pages": list(slot["target_pages"]),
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
