"""自定义区域槽的预设库（版本化常量，零运行时、零网络）。

数据来源：DeckyFontPicker-3-Region-Validation-20261212/evidence/hash-registry-VERIFIED.json
（63 条，generated=2026-12-13），按设计规格 §5 的筛选规则分桶后固化为本文件常量。
state 不存原始证据 JSON、不联网拉取；前端「从预设库添加」只读这些常量。

分桶规则（§5.1）：
- precise 且非 excluded → CORE_PRESETS / EXTENDED_PRESETS（带 precise 徽章）；
- mis-hit → 不进原语义槽，按实际命中内容归入专门槽（游戏时长 / 快捷键提示）；
- with-children / likely-container（含 excluded）→ 剔除，仅留 EXCLUDED_HASHES 作诊断；
- no-text / hidden / unverified / candidate / observed → 只进 EXTENDED_PRESETS 供手动添加，
  并如实标注 verify_result。

去重（§5.1）：31Jnn 与 31JnnW 是同一条，保留 verify_result=precise 的 31Jnn；
33cnX 与 33cnXI 同理保留 33cnX。见 MERGE_NOTES。

所有预设槽默认 enabled=False（D6）：用户不主动启用时零注入，不擅自改变现有行为。
本模块不 import region，避免循环依赖；返回给调用方的槽字典一律是深拷贝。
"""

from __future__ import annotations

import copy

PRESETS_VERSION = "slot-presets-1"
PRESETS_SOURCE = "hash-registry-VERIFIED.json"
PRESETS_CHECKED_AT = "2026-12-13"


def _v(result, note):
    """构造只读 verify 元数据（§2.2，不参与 CSS 生成）。"""
    return {
        "source": PRESETS_SOURCE,
        "verify_result": result,
        "note": note,
        "checked_at": PRESETS_CHECKED_AT,
    }


def _slot(sid, name, selectors, page_scope, verify_result, note,
          descendants=False):
    """构造一个完整预设槽模板（字段契约 §2.2，默认禁用）。"""
    return {
        "id": sid,
        "name": name,
        "enabled": False,
        "builtin": False,
        "origin": "preset",
        "page_scope": list(page_scope),
        "selectors": list(selectors),
        "descendants": bool(descendants),
        "script_split": None,
        "font_latin": None,
        "font_cjk": None,
        "verify": _v(verify_result, note),
    }


def _builtin_slot(sid, name, selectors, page_scope, verify_result, note,
                  descendants=False):
    """内置槽模板：默认启用并标记 builtin=true（一键重建后即恢复默认行为）。"""
    slot = _slot(sid, name, selectors, page_scope, verify_result, note, descendants)
    slot["enabled"] = True
    slot["builtin"] = True
    slot["origin"] = "preset"
    return slot


# --------------------------------------------------------------------------- #
# §5.2 核心预设槽（9 个，默认 enabled=false）
# --------------------------------------------------------------------------- #
# 顺序即 UI 默认展示顺序；priority 在 normalize_slots 时按数组下标补齐。
CORE_PRESETS = (
    _slot("preset_game_title", "游戏标题", ['[class*="3CRLA"]'], ["main"],
          "precise", "游戏名文字 148x24 18px/800"),
    _slot("preset_game_time", "游戏时长", ['[class*="3DR9f"]'], ["main"],
          "mis-hit", "命中 游戏时间：1,862.9 小时；mis-hit 归入专槽，不再错当标题"),
    _slot("preset_button_text", "按钮文字",
          ['[class*="31Jnn"]', '[class*="33cnX"]'], ["main"],
          "precise", "菜单/选择/返回/开始游戏 按钮文字 12px/700（31Jnn/33cnX 已去重合并）"),
    _slot("preset_hotkey_hint", "快捷键提示", ['[class*="223Oc"]'], ["main"],
          "mis-hit", "命中 F1/Enter/Esc 快捷键提示；mis-hit 归入专槽，不再错当控件"),
    _slot("preset_qam_panel_title", "QAM 面板标题",
          [".TabPanelHeader", '[class*="34nl5v"]'], ["qam"],
          "precise", "快速设置/通知 21px/700 面板标题；组合容器需 descendants=true",
          descendants=True),
    _slot("preset_qam_setting_label", "QAM 设置项", ['[class*="3jMlJm"]'], ["qam"],
          "precise", "飞行模式/Wi-Fi/自动缩放 16px/500 设置项标签"),
    _slot("preset_qam_group_title", "QAM 分组标题", [".groupName"], ["qam"],
          "precise", "音频/其他 分组标题 14px/400（语义 class 优先）"),
    _slot("preset_toast_empty", "通知空态文案", ['[class*="_1W8TyPE"]'], ["toast"],
          "precise", "没有新通知 16px/400"),
    _slot("preset_bigpic_button", "大屏字体按钮", ['[class*="dbACWB"]'], ["qam"],
          "precise", "更小/更大字体按钮基类（配合变体 hash）"),
)


# --------------------------------------------------------------------------- #
# §2.3 内置默认槽（三区退化）：builtin_body / builtin_heading / builtin_control
# --------------------------------------------------------------------------- #
# 提供「一键重建」的模板（plugin.rebuild_builtin 读它）。内置槽同样是默认送的
# 预设，可删可改；这里只是来源标记，不是特权。page_scope=[] 表示全页。
BUILTIN_SLOTS = (
    _builtin_slot("builtin_body", "整页字体", [], [], "verified",
                  "整页基线：html body,html body *；无 selector，删后走无基线分支"),
    _builtin_slot("builtin_heading", "标题", ["h1,h2,h3,h4,h5,h6"], [], "verified",
                  "首页语义 h1-h6（SELECTOR_REGISTRY main-heading-h）；组合后代需穿透",
                  descendants=True),
    _builtin_slot("builtin_control", "按钮控件",
                  ["[role=button]", "[role=menuitem]", "[role=tab]"], [], "verified",
                  "按页对应的 role 按钮/菜单项/页签容器；descendants=false 靠继承"),
)


def builtin_slots():
    """返回内置槽模板的深拷贝列表。"""
    return copy.deepcopy(list(BUILTIN_SLOTS))


# --------------------------------------------------------------------------- #
# §5.3 扩展预设库（UI 可浏览、按需添加，默认不启用）
# --------------------------------------------------------------------------- #
# 每条是 {id, name, selectors, page_scope, verify_result, note, category}；
# 通过 preset_slot_from_extended() 转成与 CORE_PRESETS 同形的槽模板。
EXTENDED_PRESETS = (
    # 游戏名备选
    {"id": "ext_game_name_alt", "name": "游戏名备选", "selectors": ['[class*="1gljEI"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "Slay the Spire: The Board Game（实机 observed）", "category": "game_name"},
    {"id": "ext_game_name_alt2", "name": "游戏名备选 2", "selectors": ['[class*="3rpUks"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "艾尔登法环 黑夜君临（实机 observed）", "category": "game_name"},
    # 好友 / 玩家名
    {"id": "ext_friend_name", "name": "好友名", "selectors": ['[class*="nOdcT-"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "好友名（实机 observed）", "category": "player_name"},
    {"id": "ext_player_name", "name": "玩家名", "selectors": ['[class*="r62qz"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "playerName", "category": "player_name"},
    {"id": "ext_game_name_2", "name": "游戏名", "selectors": ['[class*="2wpap"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "gameName", "category": "player_name"},
    {"id": "ext_rich_presence", "name": "状态描述", "selectors": ['[class*="1k82N"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "richPresenceLabel", "category": "player_name"},
    # 分组 / 副标题
    {"id": "ext_section_title", "name": "分组标题（好友）", "selectors": ['[class*="3i0kop"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "好友（实机 observed）", "category": "group_title"},
    {"id": "ext_subtitle", "name": "副标题", "selectors": ['[class*="30EfXN"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "21 位好友最近玩过（实机 observed）", "category": "group_title"},
    {"id": "ext_group_title_alt", "name": "分组标题备选", "selectors": ['[class*="1cokln"]'],
     "page_scope": ["qam"], "verify_result": "unverified",
     "note": "音频/其他/显示缩放 13px/600（实机 observed）", "category": "group_title"},
    {"id": "ext_group_count", "name": "分组计数", "selectors": [".groupCount"],
     "page_scope": ["qam"], "verify_result": "unverified",
     "note": "分组计数 (1)/(6)（语义 class，12px/400）", "category": "group_title"},
    # Tab 标签
    {"id": "ext_tab_label", "name": "Tab 标签", "selectors": ['[class*="1nq0ib"]'],
     "page_scope": ["main"], "verify_result": "hidden",
     "note": "活动/好友/推荐；当前 0x0 隐藏，可见态有文字，需用户验证", "category": "tab"},
    {"id": "ext_tab_icon", "name": "纯图标 Tab（不推荐）", "selectors": ['[class*="1S76C"]'],
     "page_scope": ["qam"], "verify_result": "no-text",
     "note": "纯图标 48x64 无文字，默认不推荐注入", "category": "tab"},
    # 通知
    {"id": "ext_toast_title", "name": "通知标题", "selectors": ['[class*="BkpSl"]'],
     "page_scope": ["toast"], "verify_result": "unverified",
     "note": "shorttemplates_Title", "category": "toast"},
    {"id": "ext_toast_body", "name": "通知正文", "selectors": ['[class*="i5dFV"]'],
     "page_scope": ["toast"], "verify_result": "unverified",
     "note": "shorttemplates_Body", "category": "toast"},
    {"id": "ext_toast_content", "name": "通知内容", "selectors": ['[class*="23dSW"]'],
     "page_scope": ["toast"], "verify_result": "unverified",
     "note": "shorttemplates_Content", "category": "toast"},
    {"id": "ext_toast_short", "name": "通知短模板", "selectors": ['[class*="29NLb"]'],
     "page_scope": ["toast"], "verify_result": "unverified",
     "note": "shorttemplates_ShortTemplate", "category": "toast"},
    {"id": "ext_toast_avatar_a", "name": "通知头像状态 A", "selectors": ['[class*="1wkTz"]'],
     "page_scope": ["toast"], "verify_result": "unverified",
     "note": "shorttemplates_AvatarStatus", "category": "toast"},
    {"id": "ext_toast_avatar_b", "name": "通知头像状态 B", "selectors": ['[class*="2yhOC"]'],
     "page_scope": ["toast"], "verify_result": "unverified",
     "note": "standardtemplates_AvatarStatus", "category": "toast"},
    # 上下文菜单
    {"id": "ext_ctx_header", "name": "上下文菜单标题", "selectors": ['[class*="2Jp8B"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "BasicContextMenuHeader", "category": "context_menu"},
    {"id": "ext_ctx_item", "name": "上下文菜单项", "selectors": ['[class*="1sdvo"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "contextMenuItem", "category": "context_menu"},
    {"id": "ext_ctx_label", "name": "上下文菜单标签", "selectors": ['[class*="1WqSg"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "gamepadcontextmenu_Label", "category": "context_menu"},
    {"id": "ext_dropdown_title", "name": "下拉标题", "selectors": ['[class*="uDBZW"]'],
     "page_scope": ["main"], "verify_result": "unverified",
     "note": "DropDownLabelTitle", "category": "context_menu"},
    # 主菜单页眉
    {"id": "ext_menu_header", "name": "主菜单页眉", "selectors": ['[class*="1E_SL"]'],
     "page_scope": ["menu"], "verify_result": "unverified",
     "note": "header_Header，跨年稳定哈希", "category": "menu_header"},
    # QAM 状态文字
    {"id": "ext_qam_status_a", "name": "QAM 状态文字 A", "selectors": ['[class*="_1cB0qtF"]'],
     "page_scope": ["qam"], "verify_result": "unverified",
     "note": "上次在线状态 12px/400（实机遍历抓取）", "category": "qam_status"},
    {"id": "ext_qam_status_b", "name": "QAM 状态文字 B", "selectors": ['[class*="_2Ri005W"]'],
     "page_scope": ["qam"], "verify_result": "unverified",
     "note": "状态文字配套 class（实机遍历抓取）", "category": "qam_status"},
)


# --------------------------------------------------------------------------- #
# §5.4 明确剔除（仅诊断记录，绝不进预设）
# --------------------------------------------------------------------------- #
EXCLUDED_HASHES = (
    {"hash": "3gwMk", "reason": "with-children：外层容器含游戏名+时长"},
    {"hash": "3CKji", "reason": "mis-hit：卡片整体含时长，组合容器"},
    {"hash": "2ZDB6", "reason": "likely-container：语义含 container，excluded"},
    {"hash": "2wVxO", "reason": "likely-container：语义含 container，excluded"},
    {"hash": "ZkD6W", "reason": "likely-container：语义含 wrapper，excluded"},
    {"hash": "3bvCH", "reason": "precise 但 excluded：链接文字，范围过窄"},
    {"hash": "_3XEmWmf", "reason": "no-text 类：星标图标字符"},
)

MERGE_NOTES = (
    "31JnnW 与 31Jnn 为同一条，保留 verify_result=precise 的 31Jnn",
    "33cnXI 与 33cnX 为同一条，保留 verify_result=precise 的 33cnX",
)


def core_presets():
    """返回核心预设槽的深拷贝列表（调用方可安全改写而不污染常量）。"""
    return copy.deepcopy(list(CORE_PRESETS))


def extended_presets():
    """返回扩展预设条目的深拷贝列表。"""
    return copy.deepcopy(list(EXTENDED_PRESETS))


def preset_slot_from_extended(entry):
    """把 EXTENDED_PRESETS 条目转成与 CORE_PRESETS 同形的槽模板（默认禁用）。"""
    if not isinstance(entry, dict):
        return None
    return _slot(
        entry.get("id") or "ext_custom",
        entry.get("name") or "扩展预设",
        entry.get("selectors") or [],
        entry.get("page_scope") or [],
        entry.get("verify_result") or "unverified",
        entry.get("note") or "",
    )


def all_preset_slots():
    """核心 + 扩展的全部槽模板（深拷贝），供 list_presets RPC 使用。"""
    out = core_presets()
    for entry in EXTENDED_PRESETS:
        slot = preset_slot_from_extended(entry)
        if slot is not None:
            out.append(slot)
    return out
