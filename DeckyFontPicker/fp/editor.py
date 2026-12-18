"""桌面编辑器 /config 路由组（1.4.33 新模块，施工单 D4/D5/D6 + §2.5 MWG 增补）。

职责（cef.Handler 分流进来）：
- 鉴权：与字体 URL 同一 token（hmac.compare_digest）；缺/错 → 页面路径 403 HTML
  引导页（不泄 token），api 路径 403 JSON（编辑器红字提示原文）。
- GET 页面 / 只读 /config/api/state；写路由 9 条 POST 逐字转发既有 RPC：
  禁兜底直调（桥未就绪/超时 30s → 503，未被调度的协程显式 coro.close()）、
  未知 POST 路径与 GET 打写路由 405、body 非 JSON 对象/缺必填键 400、
  值校验 100% 依赖 RPC 既有归一化（路由层只查「JSON 对象 + 必填键在场」）。
- /config 组响应不带 CORS 头（同源页）；/f/ 字体路由 CORS 照旧不动。
- 页面（D6 全功能镜像 + §2.5 MWG）：text-scale meta + 全 rem/em、light/dark
  双层调色板（prefers-color-scheme fallback + @supports 内 light-dark()）、
  closedby="any" + showModal + click-outside fallback、原生 range/checkbox +
  accent-color（aria-valuetext 随值更新）、单行溢出 ellipsis 全名留 DOM、
  无值 <progress>、全页一条 polite live region + 一条 role="alert"。
"""
from __future__ import annotations

import hmac
import json
import concurrent.futures
from urllib.parse import parse_qs, urlsplit

from .config import DECKY_HOST
from .fonts import _family_map, list_families
from .util import log



# --------------------------------------------------------------------------- #
# 路由表与常量
# --------------------------------------------------------------------------- #


# body 大小上限：64KB（pre.3/pre.4 同款）。超限 413 且不再读体，直接断开。
CONFIG_API_BODY_LIMIT = 64 * 1024


# 写路由表（D4）：POST 路径 → 既有 RPC 名。preview_font 转发 get_preview_font
# （其内部走 asyncio.to_thread 且登记资产，同样必须过桥，D5）。
_CONFIG_POST_ROUTES = {
    "/config/api/set_font": "set_font",
    "/config/api/set_cjk_font": "set_cjk_font",
    "/config/api/set_split_options": "set_split_options",
    "/config/api/set_italic": "set_italic",
    "/config/api/set_auto_update_map": "set_auto_update_map",
    "/config/api/set_face_cache_mb": "set_face_cache_mb",
    "/config/api/clear_font_cache": "clear_font_cache",
    "/config/api/toggle_favorite": "toggle_favorite",
    "/config/api/clear_history": "clear_history",
    "/config/api/reset_font": "reset_font",
    "/config/api/reapply": "reapply",
    "/config/api/preview_font": "preview_font",
    # 分区注入（区域字体）
    "/config/api/set_region_font": "set_region_font",
    "/config/api/set_default_font": "set_default_font",
    "/config/api/reset_region": "reset_region",
    "/config/api/reset_region_page": "reset_region_page",
    "/config/api/clear_base_font": "clear_base_font",
    "/config/api/get_region_state": "get_region_state",
    "/config/api/reset_regions_all": "reset_regions_all",
    "/config/api/set_heading_mode": "set_heading_mode",
    # 自定义区域槽（spec §6.3）：新模型读写路由
    "/config/api/list_slots": "list_slots",
    "/config/api/add_slot": "add_slot",
    "/config/api/update_slot": "update_slot",
    "/config/api/remove_slot": "remove_slot",
    "/config/api/rebuild_builtin": "rebuild_builtin",
    "/config/api/set_slot_font": "set_slot_font",
    "/config/api/reorder_slots": "reorder_slots",
    "/config/api/list_presets": "list_presets",
    "/config/api/migrate_regions_to_slots": "migrate_regions_to_slots",
    "/config/api/rollback_to_regions": "rollback_to_regions",
    # 配置导出 / 导入（备份恢复）
    "/config/api/export_config": "export_config",
    "/config/api/import_config": "import_config",
    # 手动刷新 DeckThemes class 翻译表（更新 UI 映射）
    "/config/api/refresh_translations": "refresh_translations",
    # 只读日志尾部（编辑器「复制日志」）
    "/config/api/get_recent_log": "get_recent_log",
}


# 必填键矩阵（只查「有没有」，不查「值对不对」）：= RPC 签名里无默认值的参数。
# set_split_options / set_face_cache_mb 的参数全带默认（None = 不变/回退旧值），
# 照 pre.4 口径不设必填；值归一化全在 RPC 层。
_CONFIG_REQUIRED = {
    "set_font": ("family",),
    "set_cjk_font": ("family",),
    "set_split_options": (),
    "set_italic": ("enabled",),
    "set_auto_update_map": ("enabled",),
    "set_face_cache_mb": (),
    "clear_font_cache": (),
    "toggle_favorite": ("family",),
    "clear_history": (),
    "reset_font": (),
    "reapply": (),
    "preview_font": ("family",),
    # 分区注入：page / region / script 三个枚举必填（值合法性在 RPC 层校验）；
    # set_region_font 的 family 可省（省略 = 清除该槽）
    "set_region_font": ("page", "region", "script"),
    "set_default_font": ("script",),
    "reset_region": ("page", "region"),
    "reset_region_page": ("page",),
    "clear_base_font": (),
    "get_region_state": (),
    "reset_regions_all": (),
    "set_heading_mode": ("mode",),
    # 自定义槽：family 可省（缺省/null = 清除该脚本字体）
    "list_slots": (),
    "add_slot": ("name",),
    "update_slot": ("id",),
    "remove_slot": ("id",),
    "rebuild_builtin": ("id",),
    "set_slot_font": ("id", "script"),
    "reorder_slots": ("ids",),
    "list_presets": (),
    "migrate_regions_to_slots": (),
    "rollback_to_regions": (),
    # 配置导出 / 导入：export 无参；import 必填 config（整个导出对象：app/version/config）
    "export_config": (),
    "import_config": ("config",),
    "refresh_translations": (),
    "get_recent_log": (),
}


# --------------------------------------------------------------------------- #
# URL 工具
# --------------------------------------------------------------------------- #


def config_url(server):
    """本机（loopback）编辑器 URL：与字体 URL 同 token。服务未起 / token 未定 → None。"""
    if not server.running or not server.token:
        return None
    return f"http://{DECKY_HOST}:{server.port}/config?token={server.token}"


# --------------------------------------------------------------------------- #
# /config 整组路由（cef.Handler 分流进来）
# --------------------------------------------------------------------------- #


def serve_config(server, handler, raw, head_only, post_body=None):
    """/config 整组路由（pre.2/pre.3 骨架同构）：token 校验 → POST 走写路由组，
    GET 按「页面 / 只读 state / 打写路由 405 / 未知 404」分发。响应统一 no-store
    （token 在 URL 里，绝不缓存），不带 CORS 头（同源页）。"""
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

    query = parse_qs(urlsplit(raw).query)
    token = (query.get("token") or [None])[0]
    # 鉴权：与字体 URL 同一令牌（同源派生）；错/缺一律 403。403 语义：页面路径给
    # 极简 HTML 引导页（收藏 URL 失效 → 回面板重新复制，不泄 token），api 路径回
    # JSON（编辑器红字提示原文）。二者泄露面与 pre.2 的 {"error":"token mismatch"}
    # 等同，无新增泄露。
    if not isinstance(token, str) or server.token is None or \
            not hmac.compare_digest(token, server.token):
        if raw.split("?")[0].startswith("/config/api/"):
            respond(403, '{"ok": false, "error": "token mismatch: URL 已失效,请从插件面板重新复制"}'.encode("utf-8"))
        else:
            respond(403, _EDITOR_403_HTML.encode("utf-8"), "text/html; charset=utf-8")
        return
    if post_body is not None:
        # 写路由组（D4）：9 条 POST 端点经线程桥转发既有 RPC；组内未知 POST 路径
        # 一律 405（pre.2 口径，无任何新增编辑面）。
        _serve_config_post(server, handler, raw, post_body, respond)
        return
    path = raw.split("?")[0]
    if path in ("/config", "/config/"):
        respond(200, _EDITOR_HTML.encode("utf-8"), "text/html; charset=utf-8")
        return
    if path == "/config/api/state":
        # 只读构建器内部已有多层收敛，这里再包一层兜底——任何漏网异常按 503 回，
        # 不让线程在半写响应上崩掉（pre.4 P3-b 同款）。
        try:
            data = _config_state(server)
        except Exception:
            respond(503, b'{"ok": false, "error": "config state unavailable"}')
            return
        respond(200, json.dumps(data, ensure_ascii=False).encode("utf-8"))
        return
    if path in _CONFIG_POST_ROUTES:
        # GET 打写路由 → 405（写端点只收 POST）
        respond(405, b'{"ok": false, "error": "method not allowed"}')
        return
    respond(404, b'{"ok": false, "error": "not found"}')


def _serve_config_post(server, handler, raw, post_body, respond):
    """写路由组（D4）：9 条 POST 端点逐字转发既有 RPC（经 server._bridge 调度回
    插件事件循环）。红线：
    - 写请求禁止兜底直调——循环未就绪 / 桥返回 None → 503
      {"ok":false,"error":"plugin loop not ready"}，绝不绕桥写 state；
    - bridge future 超时 30s，超时按 503 回，不悬挂；
    - 未被调度的协程显式 coro.close()，避免 "never awaited" 告警；
    - body 解析失败 / 必填键缺 → 400；值校验 100% 依赖 RPC 内既有归一化，路由层
      不新开校验（未知 family 等由 RPC 拒绝，照常 200 回 ok:false payload，与面板
      call() 同构）；
    - 成功 200 JSON：RPC 结果 + 最新状态矩阵（一次 POST 即拿到新状态，「即时生效」
      数据源）。"""
    path = raw.split("?")[0]
    rpc_name = _CONFIG_POST_ROUTES.get(path)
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
    missing = [k for k in _CONFIG_REQUIRED[rpc_name] if k not in doc]
    if missing:
        respond(400, json.dumps(
            {"ok": False, "error": f"缺少必填参数: {', '.join(missing)}"},
            ensure_ascii=False).encode("utf-8"))
        return
    plugin = server._plugin
    bridge = server._bridge
    if plugin is None or bridge is None:
        respond(503, b'{"ok": false, "error": "plugin loop not ready"}')
        return
    coro = _build_rpc_coro(plugin, rpc_name, doc)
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
        extras = _config_state(server)
    except Exception:
        extras = {}
    data = {**extras, **result}  # RPC 结果键后置覆盖（ok/error 等以结果为准）
    respond(200, json.dumps(data, ensure_ascii=False).encode("utf-8"))


def _build_rpc_coro(plugin, rpc_name, doc):
    """按路由名构造既有 RPC 协程对象（只构造、不调度；doc 值 100% 透传——
    值校验全靠 RPC 归一化，路由层不新开校验）。"""
    if rpc_name == "set_font":
        return plugin.set_font(doc.get("family"))
    if rpc_name == "set_cjk_font":
        return plugin.set_cjk_font(doc.get("family"))
    if rpc_name == "set_split_options":
        return plugin.set_split_options(
            cjk_split=doc.get("cjk_split"), synth_weight_none=doc.get("synth_weight_none"),
            preview=doc.get("preview"), preview_cache_mb=doc.get("preview_cache_mb"))
    if rpc_name == "set_italic":
        return plugin.set_italic(doc.get("enabled"))
    if rpc_name == "set_auto_update_map":
        return plugin.set_auto_update_map(doc.get("enabled"))
    if rpc_name == "set_face_cache_mb":
        return plugin.set_face_cache_mb(doc.get("value"))
    if rpc_name == "clear_font_cache":
        return plugin.clear_font_cache()
    if rpc_name == "toggle_favorite":
        return plugin.toggle_favorite(doc.get("family"))
    if rpc_name == "clear_history":
        return plugin.clear_history()
    if rpc_name == "reset_font":
        return plugin.reset_font()
    if rpc_name == "reapply":
        return plugin.reapply()
    # 分区注入：枚举值校验在 RPC 层（非法 page/region/script 一律拒绝，不静默纠正）
    if rpc_name == "set_region_font":
        return plugin.set_region_font(
            doc.get("page"), doc.get("region"), doc.get("script"), doc.get("family"))
    if rpc_name == "set_default_font":
        return plugin.set_default_font(doc.get("script"), doc.get("family"))
    if rpc_name == "reset_region":
        return plugin.reset_region(doc.get("page"), doc.get("region"))
    if rpc_name == "reset_region_page":
        return plugin.reset_region_page(doc.get("page"))
    if rpc_name == "clear_base_font":
        return plugin.clear_base_font()
    if rpc_name == "get_region_state":
        return plugin.get_region_state()
    if rpc_name == "reset_regions_all":
        return plugin.reset_regions_all()
    if rpc_name == "set_heading_mode":
        return plugin.set_heading_mode(doc.get("mode"))
    # 自定义槽：doc 值逐字透传，值校验在 RPC 层
    if rpc_name == "list_slots":
        return plugin.list_slots()
    if rpc_name == "add_slot":
        # 仅当请求显式带 preset_id 时才透传：plugin.add_slot 当前签名只收 name/page_scope/selectors
        add_kwargs = {"page_scope": doc.get("page_scope"), "selectors": doc.get("selectors"),
                      "sample": doc.get("sample")}
        if doc.get("preset_id") is not None:
            add_kwargs["preset_id"] = doc.get("preset_id")
        if "italic" in doc:
            add_kwargs["italic"] = doc.get("italic")
        return plugin.add_slot(doc.get("name"), **add_kwargs)
    if rpc_name == "update_slot":
        # 只透传请求里实际出现的字段：未提供的字段保持 plugin.update_slot 的
        # _UNSET 缺省（不能把 None 传进去清空 selectors/page_scope 等）。
        update_kwargs = {}
        for key in ("name", "selectors", "page_scope", "priority", "descendants",
                    "script_split", "enabled", "italic"):
            if key in doc:
                update_kwargs[key] = doc.get(key)
        return plugin.update_slot(doc.get("id"), **update_kwargs)
    if rpc_name == "remove_slot":
        return plugin.remove_slot(doc.get("id"))
    if rpc_name == "rebuild_builtin":
        return plugin.rebuild_builtin(doc.get("id"))
    if rpc_name == "set_slot_font":
        return plugin.set_slot_font(doc.get("id"), doc.get("script"), doc.get("family"))
    if rpc_name == "reorder_slots":
        return plugin.reorder_slots(doc.get("ids"))
    if rpc_name == "list_presets":
        return plugin.list_presets()
    if rpc_name == "migrate_regions_to_slots":
        return plugin.migrate_regions_to_slots()
    if rpc_name == "rollback_to_regions":
        return plugin.rollback_to_regions()
    # 配置导出 / 导入：config 是导出对象（app/version/config），值校验全在 RPC 层
    if rpc_name == "export_config":
        return plugin.export_config()
    if rpc_name == "import_config":
        return plugin.import_config(config=doc.get("config"))
    if rpc_name == "refresh_translations":
        return plugin.refresh_translations()
    if rpc_name == "get_recent_log":
        return plugin.get_recent_log()
    return plugin.get_preview_font(doc.get("family"), italic=bool(doc.get("italic")))  # preview_font


def _payload_bridge_coro(plugin):
    """把纯读的 _payload 包成协程对象交给线程桥（构造在此，执行在插件循环线程）。"""
    async def _coro():
        return plugin._payload()
    return _coro()


def _config_state(server):
    """/config/api/state（只读，D5）：字体状态 payload（经桥在插件事件循环上执行
    _payload；循环未就绪时兜底直调——_payload 本体是纯读实现，pre.4 口径，直调安全）
    + 字体族清单（get_fonts 同款数据，编辑器列表/搜索/收藏用）+ 模式与 URL。
    _family_map 自带双检锁，线程安全，可在 FontServer 线程直调。"""
    plugin = server._plugin
    payload = None
    bridge = server._bridge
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
    return {
        "ok": True,
        "desktop_config": True,
        **payload,
        "families": list_families(_family_map()),
        "server": {"running": server.running, "port": server.port,
                   "port_source": server.port_source},
    }


# --------------------------------------------------------------------------- #
# 页面常量（zh-CN；§2.5 MWG 全条落地）
# --------------------------------------------------------------------------- #


_EDITOR_403_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="text-scale" content="scale">
<title>DeckyFontPicker 桌面编辑器 · 地址已失效</title>
<style>
  :root { color-scheme: light dark; }
  body { font-family: sans-serif; line-height: 1.5; margin: 2rem auto; max-width: 36rem;
         padding: 0 1rem; }
  .box { border: 1px solid #b7dfc2; background: #e6f4ea; color: #1e7d34;
         border-radius: 0.5rem; padding: 1rem 1.25rem; }
  @media (prefers-color-scheme: dark) {
    .box { border-color: #2e4a34; background: #1d2b20; color: #4caf6d; }
  }
  @supports (color: light-dark(#000, #fff)) {
    .box { border-color: light-dark(#b7dfc2, #2e4a34);
           background: light-dark(#e6f4ea, #1d2b20);
           color: light-dark(#1e7d34, #4caf6d); }
  }
  h1 { font-size: 1.125rem; margin: 0 0 0.5rem; }
  p { margin: 0.25rem 0; font-size: 0.9375rem; }
</style>
</head>
<body>
<div class="box" role="alert">
  <h1>地址已失效</h1>
  <p>这份 /config 链接里的令牌与当前插件不一致（可能已重掷过令牌或重装过插件）。</p>
  <p>请回到 Steam 的 Decky 插件面板，在「桌面编辑器」一行重新复制地址后打开。</p>
</div>
</body>
</html>
"""


_EDITOR_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<!-- §2.5.1 respect-os-text-scale：显式 opt-in，配合全 rem/em 排版 -->
<meta name="text-scale" content="scale">
<title>DeckyFontPicker 桌面编辑器</title>
<style>
  /* ══════════ 设计语言：字体样张工坊（冷雾蓝） ══════════
     冷雾蓝纸面 + 墨蓝主体 + 冷蓝强调；标题用衬线、数据用等宽、正文用无衬线。
     宽屏按 三栏（导航/字体库/调节台）铺开，窄屏自动叠成单列。
     全站字号 rem/clamp（无 px），尊重系统文字缩放。 */

  :root {
    color-scheme: light dark;

    --font-ui: "Avenir Next", "Segoe UI", "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif;
    --font-display: "Iowan Old Style", "Palatino Linotype", "Noto Serif CJK SC", "Songti SC", Georgia, serif;
    --font-mono: "SFMono-Regular", "JetBrains Mono", "Cascadia Mono", "Noto Sans Mono CJK SC", ui-monospace, monospace;

    --paper: #f3f5f8;
    --paper-2: #e9eef5;
    --surface: #ffffff;
    --ink: #121820;
    --ink-2: #3c4a59;
    --muted: #5a6c7f;
    --line: #dce4ec;
    --line-strong: #bcc8d6;
    --control-line: #778899;
    --accent: #1f5bb8;
    --accent-soft: #e4edf9;
    --on-accent: #ffffff;
    --ok: #1c7a55;
    --ok-soft: #e1f2ea;
    --err: #c13b32;
    --err-soft: #fbe9e7;
    --flag-bg: #e8eef7;
    --flag-ink: #2c4a6b;
    --grid: rgba(18, 24, 32, 0.045);
    --shadow: 0 1px 0 rgba(18, 24, 32, 0.04), 0 18px 40px -30px rgba(18, 24, 32, 0.45);

    /* 样张卡跟随主题：亮色纸面深字 / 暗色墨底浅字 */
    --spec-bg: #edf2f8;
    --spec-ink: #121820;
    --spec-muted: #5a6c7f;
    --spec-line: #dce4ec;

    --radius: 0.5rem;
    --gap: 1rem;
  }

  /* 旧内核 fallback：先给字面值，prefers-color-scheme 覆盖 */
  @media (prefers-color-scheme: dark) {
    :root {
      --paper: #0d1319;
      --paper-2: #111a22;
      --surface: #151d26;
      --ink: #e9eff6;
      --ink-2: #b5c2d0;
      --muted: #8496a8;
      --line: #25303c;
      --line-strong: #394757;
      --control-line: #5b6b7b;
      --accent: #6ba8ff;
      --accent-soft: #14263c;
      --on-accent: #06121f;
      --ok: #63c79a;
      --ok-soft: #122a21;
      --err: #ff8c7e;
      --err-soft: #2e1a18;
      --flag-bg: #1b2a3b;
      --flag-ink: #9cc4ff;
      --grid: rgba(233, 239, 246, 0.05);
      --shadow: 0 1px 0 rgba(0, 0, 0, 0.4), 0 22px 48px -32px rgba(0, 0, 0, 0.9);
      --spec-bg: #0a1118;
      --spec-ink: #e8f1fa;
      --spec-muted: #93a5b7;
      --spec-line: #25303c;
    }
  }

  @supports (color: light-dark(#000, #fff)) {
    :root {
      --paper: light-dark(#f3f5f8, #0d1319);
      --paper-2: light-dark(#e9eef5, #111a22);
      --surface: light-dark(#ffffff, #151d26);
      --ink: light-dark(#121820, #e9eff6);
      --ink-2: light-dark(#3c4a59, #b5c2d0);
      --muted: light-dark(#5a6c7f, #8496a8);
      --line: light-dark(#dce4ec, #25303c);
      --line-strong: light-dark(#bcc8d6, #394757);
      --control-line: light-dark(#778899, #5b6b7b);
      --accent: light-dark(#1f5bb8, #6ba8ff);
      --accent-soft: light-dark(#e4edf9, #14263c);
      --on-accent: light-dark(#ffffff, #06121f);
      --ok: light-dark(#1c7a55, #63c79a);
      --ok-soft: light-dark(#e1f2ea, #122a21);
      --err: light-dark(#c13b32, #ff8c7e);
      --err-soft: light-dark(#fbe9e7, #2e1a18);
      --flag-bg: light-dark(#e8eef7, #1b2a3b);
      --flag-ink: light-dark(#2c4a6b, #9cc4ff);
      --grid: light-dark(rgba(18, 24, 32, 0.045), rgba(233, 239, 246, 0.05));
      --shadow: light-dark(0 1px 0 rgba(18, 24, 32, 0.04), 0 22px 48px -32px rgba(0, 0, 0, 0.9));
      --spec-bg: light-dark(#edf2f8, #0a1118);
      --spec-ink: light-dark(#121820, #e8f1fa);
      --spec-muted: light-dark(#5a6c7f, #93a5b7);
      --spec-line: light-dark(#dce4ec, #25303c);
    }
  }

  /* 主题三态：data-theme 覆盖系统偏好；auto 时移除属性、回到系统。
     字面值覆盖用于不支持 light-dark() 的旧内核，light-dark() 内核随 color-scheme 生效。 */
  :root[data-theme="light"] { color-scheme: light; }
  :root[data-theme="light"] {
    --paper: #f3f5f8;
    --paper-2: #e9eef5;
    --surface: #ffffff;
    --ink: #121820;
    --ink-2: #3c4a59;
    --muted: #5a6c7f;
    --line: #dce4ec;
    --line-strong: #bcc8d6;
    --control-line: #778899;
    --accent: #1f5bb8;
    --accent-soft: #e4edf9;
    --on-accent: #ffffff;
    --ok: #1c7a55;
    --ok-soft: #e1f2ea;
    --err: #c13b32;
    --err-soft: #fbe9e7;
    --flag-bg: #e8eef7;
    --flag-ink: #2c4a6b;
    --grid: rgba(18, 24, 32, 0.045);
    --shadow: 0 1px 0 rgba(18, 24, 32, 0.04), 0 18px 40px -30px rgba(18, 24, 32, 0.45);
    --spec-bg: #edf2f8;
    --spec-ink: #121820;
    --spec-muted: #5a6c7f;
    --spec-line: #dce4ec;
  }
  :root[data-theme="dark"] { color-scheme: dark; }
  :root[data-theme="dark"] {
    --paper: #0d1319;
    --paper-2: #111a22;
    --surface: #151d26;
    --ink: #e9eff6;
    --ink-2: #b5c2d0;
    --muted: #8496a8;
    --line: #25303c;
    --line-strong: #394757;
    --control-line: #5b6b7b;
    --accent: #6ba8ff;
    --accent-soft: #14263c;
    --on-accent: #06121f;
    --ok: #63c79a;
    --ok-soft: #122a21;
    --err: #ff8c7e;
    --err-soft: #2e1a18;
    --flag-bg: #1b2a3b;
    --flag-ink: #9cc4ff;
    --grid: rgba(233, 239, 246, 0.05);
    --shadow: 0 1px 0 rgba(0, 0, 0, 0.4), 0 22px 48px -32px rgba(0, 0, 0, 0.9);
    --spec-bg: #0a1118;
    --spec-ink: #e8f1fa;
    --spec-muted: #93a5b7;
    --spec-line: #25303c;
  }

  * { box-sizing: border-box; }

  body {
    margin: 0;
    block-size: 100dvh;
    overflow: hidden;
    display: grid;
    grid-template-rows: auto auto minmax(0, 1fr);
    font-family: var(--font-ui);
    line-height: 1.5;
    background: var(--paper);
    color: var(--ink);
    -webkit-text-size-adjust: 100%;
  }

  /* 纸面纹理 + 右上朱砂晕染；仅装饰，不承载信息 */
  body::before {
    content: "";
    position: fixed;
    inset: 0;
    z-index: -1;
    pointer-events: none;
    background:
      radial-gradient(60rem 30rem at 100% 0%, var(--accent-soft), transparent 70%),
      repeating-linear-gradient(90deg, transparent 0 5.9375rem, var(--grid) 5.9375rem 6rem);
  }

  /* ────────── 顶栏 ────────── */
  .masthead {
    position: relative;
    z-index: 20;
    display: grid;
    /* 两轨：品牌对齐字体库左栏，动作贴右；设置区已移入左栏 tune-panel */
    grid-template-columns: minmax(12rem, 16rem) minmax(0, 1fr);
    grid-template-areas:
      "brand actions"
      "env env";
    gap: 0.375rem var(--gap);
    align-items: center;
    padding: 0.625rem clamp(1rem, 3vw, 2.5rem);
    border-block-end: 1px solid var(--line);
    background: var(--paper);
  }
  @supports (backdrop-filter: blur(1px)) {
    .masthead {
      background: color-mix(in srgb, var(--paper) 86%, transparent);
      backdrop-filter: blur(14px) saturate(140%);
    }
  }

  .brand { grid-area: brand; display: flex; align-items: center; gap: 0.875rem; min-inline-size: 0; }
  .brand__mark {
    flex: 0 0 auto;
    display: grid;
    place-items: center;
    inline-size: 3rem;
    block-size: 3rem;
    border-radius: 0.125rem;
    background: var(--ink);
    color: var(--paper);
    font-family: var(--font-display);
    font-size: 1.5rem;
    line-height: 1;
    letter-spacing: -0.03em;
  }
  .brand__text { min-inline-size: 0; }
  .eyebrow {
    margin: 0;
    font-family: var(--font-mono);
    font-size: 0.6875rem;
    letter-spacing: 0.16em;
    text-transform: uppercase;
    color: var(--muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  h1 {
    margin: 0.125rem 0 0;
    font-family: var(--font-display);
    font-size: clamp(1.5rem, 1.1rem + 1.2vw, 2.25rem);
    line-height: 1.05;
    letter-spacing: -0.015em;
    text-wrap: balance;
  }

  /* 其他设置：从顶栏移入左栏的独立面板，沿用 .panel 外观 */
  .tune-panel {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.3rem 0.85rem;
    min-inline-size: 0;
    max-inline-size: 100%;
    padding: 0.75rem 0.875rem 0.875rem;
  }
  .tune-toggles {
    display: grid;
    gap: 0.1rem;
    flex: 0 0 auto;
    align-content: center;
  }
  .tune-toggle {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    flex: 0 0 auto;
    min-inline-size: 0;
  }
  .tune-toggle input[type="checkbox"] {
    inline-size: 1rem;
    block-size: 1rem;
    margin: 0;
    accent-color: var(--accent);
    flex: 0 0 auto;
  }
  .tune-toggle label {
    font-size: 0.78rem;
    font-weight: 650;
    color: var(--ink);
    cursor: pointer;
    white-space: nowrap;
  }
  .tune-field {
    display: grid;
    gap: 0.15rem;
    flex: 1 1 11rem;
    min-inline-size: 9rem;
    max-inline-size: 18rem;
  }
  .tune-field--face { flex-basis: 14rem; max-inline-size: 22rem; }
  .tune-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 0.15rem 0.5rem;
    min-inline-size: 0;
  }
  .tune-head > label {
    font-size: 0.7rem;
    font-weight: 650;
    color: var(--ink-2);
    white-space: nowrap;
  }
  .tune-head .scale {
    font-family: var(--font-mono);
    font-size: 0.625rem;
    font-weight: 400;
    color: var(--muted);
  }
  .tune-range {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    min-inline-size: 0;
  }
  .tune-range input[type="range"] {
    flex: 1 1 auto;
    inline-size: auto;
    min-inline-size: 4.5rem;
    block-size: 1.6rem;
    margin: 0;
    accent-color: var(--accent);
  }
  .tune-range output {
    flex: 0 0 auto;
    min-inline-size: 4.5ch;
    font-size: 0.75rem;
  }
  .tune-clear {
    flex: 0 0 auto;
    min-block-size: 1.75rem;
    padding: 0.2rem 0.5rem;
    font-size: 0.72rem;
    white-space: nowrap;
  }
  .tune-field .tune-msg { margin: 0; font-size: 0.7rem; line-height: 1.35; }
  .strip {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.25rem 0.75rem;
    margin: 0;
    padding: 0;
    list-style: none;
    min-inline-size: 0;
  }
  .strip__item {
    display: inline-flex;
    align-items: center;
    gap: 0.375rem;
    min-inline-size: 0;
    font-family: var(--font-mono);
    font-size: 0.6875rem;
    line-height: 1.5;
    letter-spacing: 0.02em;
    color: var(--ink-2);
    white-space: nowrap;
  }
  .strip__item + .strip__item {
    padding-inline-start: 0.75rem;
    border-inline-start: 1px solid var(--line);
  }
  .strip__dot {
    flex: 0 0 auto;
    inline-size: 0.4375rem;
    block-size: 0.4375rem;
    border-radius: 50%;
    background: var(--muted);
    box-shadow: 0 0 0 0.1875rem color-mix(in srgb, var(--muted) 18%, transparent);
  }
  .strip__dot[data-state="ok"] {
    background: var(--ok);
    box-shadow: 0 0 0 0.1875rem var(--ok-soft);
  }
  .strip__dot[data-state="failed"] {
    background: var(--err);
    box-shadow: 0 0 0 0.1875rem var(--err-soft);
  }
  #status {
    margin: 0;
    font-size: 0.75rem;
    font-weight: 600;
    color: var(--ok);
    overflow-wrap: anywhere;
  }
  #errbox {
    margin: 0;
    font-size: 0.75rem;
    font-weight: 600;
    color: var(--err);
    overflow-wrap: anywhere;
  }
  #status:empty, #errbox:empty { display: none; }

  /* 顶栏右侧：快捷动作 + 主题三态 */
  .masthead__actions {
    grid-area: actions;
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 0.625rem;
  }
  .masthead__config {
    gap: 0.375rem;
    flex-wrap: nowrap;
    margin-inline-end: 0.25rem;
  }
  .masthead__config button {
    min-inline-size: 0;
    padding-inline: 0.625rem;
    white-space: nowrap;
  }
  .theme {
    display: inline-flex;
    align-items: center;
    border: 1px solid var(--line);
    border-radius: 0.375rem;
    background: var(--surface);
    overflow: hidden;
    margin-inline-start: 0.125rem;
  }
  .theme__btn {
    display: grid;
    place-items: center;
    inline-size: 1.875rem;
    block-size: 1.875rem;
    padding: 0;
    border: 0;
    border-inline-start: 1px solid var(--control-line);
    background: transparent;
    color: var(--muted);
    cursor: pointer;
  }
  .theme__btn:first-child { border-inline-start: 0; }
  /* 显式管理四态：通用 button:hover 会铺 accent 底色，若颜色也取 accent 图标即隐身 */
  .theme__btn:hover { background: var(--accent-soft); color: var(--accent); }
  .theme__btn:active { background: var(--accent); color: var(--on-accent); }
  .theme__btn:focus-visible { outline: 2px solid var(--accent); outline-offset: -0.125rem; background: transparent; color: var(--ink); }
  .theme__btn svg { inline-size: 0.9375rem; block-size: 0.9375rem; }
  /* 单按钮循环：只显示当前模式的图形 */
  .theme__icon { display: none; }
  .theme__btn[data-theme-choice="light"] .theme__icon--light,
  .theme__btn[data-theme-choice="dark"] .theme__icon--dark,
  .theme__btn[data-theme-choice="auto"] .theme__icon--auto { display: block; }

  /* 顶栏环境信息 + 操作反馈：同一行左右分列（反馈贴在右上角动作按钮下方区域） */
  .masthead__meta {
    grid-area: env;
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 0.75rem;
    min-inline-size: 0;
  }
  .env {
    margin: 0;
    font-family: var(--font-mono);
    font-size: 0.6875rem;
    line-height: 1.4;
    letter-spacing: 0.02em;
    color: var(--muted);
    overflow-wrap: anywhere;
  }
  .masthead__msg {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 0.1rem;
    min-inline-size: 0;
    text-align: end;
  }

  /* ────────── 主布局：始终三栏，各栏独立滚动，整页锁在一屏 ────────── */
  .layout {
    display: grid;
    grid-template-columns: minmax(12rem, 16rem) minmax(0, 1fr) minmax(15rem, 21rem);
    grid-template-areas: "left library right";
    grid-template-rows: minmax(0, 1fr);
    gap: var(--gap);
    align-items: stretch;
    min-block-size: 0;
    block-size: 100%;
    padding: clamp(0.75rem, 1.6vw, 1.25rem) clamp(1rem, 3vw, 2.5rem)
             clamp(0.75rem, 1.6vw, 1.25rem);
    overflow: hidden;
  }
  .column {
    display: grid;
    gap: var(--gap);
    align-content: start;
    min-inline-size: 0;
    min-block-size: 0;
    overflow-y: auto;
    overscroll-behavior: contain;
    scrollbar-gutter: stable;
    scrollbar-color: var(--line-strong) transparent;
    scrollbar-width: thin;
    padding-inline-end: 0.25rem;
  }
  /* 左栏移除历史列表后只剩全局字体卡：顶部收口，不再预留滚动条槽 */
  .column--left { grid-area: left; align-content: start; scrollbar-gutter: auto; }
  .panel--library { grid-area: library; }
  .column--right { grid-area: right; align-content: start; scrollbar-gutter: auto; }

  @media (min-width: 90rem) {
    .layout { grid-template-columns: 17rem minmax(0, 1fr) 23rem; }
    .masthead { grid-template-columns: 17rem minmax(0, 1fr); }
  }

  /* 中等宽度：收窄两侧栏，避免中栏字体库被挤成窄条 */
  @media (max-width: 60rem) {
    .layout { grid-template-columns: minmax(10.5rem, 14rem) minmax(0, 1fr) minmax(12.5rem, 17rem); }
    .masthead { grid-template-columns: minmax(10.5rem, 14rem) minmax(0, 1fr); }
  }

  @media (max-width: 52rem) {
    .layout {
      grid-template-columns: minmax(0, 1fr);
      grid-template-areas: "left" "library" "right";
      grid-template-rows: none;
      align-content: start;
      overflow-y: auto;
    }
    .masthead {
      grid-template-columns: minmax(0, 1fr);
      grid-template-areas:
        "brand"
        "actions"
        "env";
    }
    .masthead__actions { justify-content: flex-start; }
    .column { overflow: visible; padding-inline-end: 0; }
    .panel--library { block-size: auto; }
    .fam-list { max-block-size: 24rem; }
  }

  /* ────────── 视图切换：标准 ARIA tabs ────────── */
  .viewbar {
    display: flex;
    align-items: flex-end;
    gap: var(--gap);
    min-inline-size: 0;
    padding: 0 clamp(1rem, 3vw, 2.5rem);
    border-block-end: 1px solid var(--line);
    background: var(--paper);
  }
  .viewbar__tabs { display: flex; gap: 0.25rem; flex: 0 0 auto; }
  .viewtab {
    min-block-size: 2.75rem;
    padding: 0.5rem 0.875rem 0.625rem;
    border: 0;
    border-block-end: 0.1875rem solid transparent;
    border-radius: 0;
    background: transparent;
    color: var(--muted);
    font-size: 0.875rem;
    font-weight: 500;
    cursor: pointer;
  }
  .viewtab:hover { background: transparent; border-color: transparent; color: var(--ink); }
  /* 选中态不只靠颜色：加粗 + 底部实线 */
  .viewtab[aria-selected="true"] {
    background: transparent;
    border-block-end-color: var(--accent);
    color: var(--ink);
    font-weight: 700;
  }
  /* .layout 自带 display:grid，需显式压过 UA 的 [hidden]{display:none} */
  .layout[hidden] { display: none; }

  /* ────────── 自定义槽视图：页面 / 槽卡片列表 ────────── */
  .region-mid { grid-area: library; }
  /* 右栏「注入区域库」：只负责列出 + 添加；预览条仍留在主栏槽卡片内。
     定义在本文件靠后位置，靠源码顺序压过上方 .layout 三轨及媒体查询。 */
  .zone-lib {
    grid-area: zonelib;
    display: grid;
    gap: var(--gap);
    align-content: start;
    min-inline-size: 0;
    min-block-size: 0;
    overflow-y: auto;
    overscroll-behavior: contain;
    scrollbar-gutter: stable;
    scrollbar-color: var(--line-strong) transparent;
    scrollbar-width: thin;
    padding-inline-end: 0.25rem;
  }
  .layout--slots {
    grid-template-columns: minmax(12rem, 15rem) minmax(0, 1fr) minmax(17rem, 23rem);
    grid-template-areas: "left library zonelib";
  }

  .region-pages { display: grid; gap: 0.1875rem; }
  .region-page {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto;
    align-items: center;
    gap: 0.5rem;
    min-block-size: 2.3rem;
    padding: 0.3rem 0.625rem;
    border: 1px solid transparent;
    border-inline-start: 0.1875rem solid transparent;
    border-radius: 0.375rem;
    cursor: pointer;
  }
  .column--left > .panel--pages { padding: 0.75rem 0.875rem; }
  .region-page:hover { background: var(--paper-2); }
  .region-page[data-selected="1"] {
    background: var(--accent-soft);
    border-color: var(--accent);
    border-inline-start-color: var(--accent);
  }
  .region-page input[type="radio"] {
    inline-size: 1.4rem;
    block-size: 1.4rem;
    margin: 0;
    accent-color: var(--accent);
  }
  .region-page__name { font-size: 0.8125rem; font-weight: 650; color: var(--ink); }
  .region-page__id { font-family: var(--font-mono); font-size: 0.6875rem; color: var(--muted); }
  .layout--slots .column--left { gap: 0.75rem; }

  /* ────────── 自定义槽视图：槽卡片列表 ────────── */
  .slot-toolbar {
    display: flex;
    flex-wrap: wrap;
    gap: 0.375rem;
    margin-block-end: 0.75rem;
  }
  .slot-toolbar button {
    min-block-size: 1.9rem;
    padding: 0.25rem 0.6rem;
    font-size: 0.75rem;
  }
  /* 自定义槽面板头：去掉标题/槽数，整行只放「重置所有页面 / 重置本页」两个按钮 */
  .panel__head.slot-head {
    align-items: center;
    justify-content: flex-start;
    gap: 0.5rem;
  }
  .slot-head button {
    min-block-size: 1.9rem;
    padding: 0.25rem 0.65rem;
    font-size: 0.75rem;
    white-space: nowrap;
  }
  .slot-list {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 17rem), 1fr));
    grid-auto-rows: 1fr;   /* 所有行等高：拖动换位时格子几何恒定，落点判定与 FLIP 不抖 */
    align-items: start;
    gap: 0.625rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .slot-card {
    display: grid;
    gap: 0.4rem;
    padding: 0.6rem 0.75rem;
    border: 1px solid var(--line);
    border-inline-start: 0.25rem solid transparent;
    border-radius: 0.5rem;
    background: var(--paper-2);
  }
  .slot-card[data-off="1"] { opacity: 0.62; }
  .slot-card__head {
    display: flex;
    flex-wrap: nowrap;
    align-items: center;
    gap: 0.35rem;
    min-inline-size: 0;
  }
  .slot-card__toggle { display: inline-flex; align-items: center; gap: 0.25rem; flex: 0 0 auto; white-space: nowrap; }
  .slot-card__toggle span { font-size: 0.75rem; }
  .slot-card__toggle input {
    inline-size: 1.25rem;
    block-size: 1.25rem;
    margin: 0;
    accent-color: var(--accent);
  }
  /* 拖拽手柄（modern-web-guidance: 专用手柄，touch-action/user-select 只作用于手柄） */
  .slot-card__tools { display: inline-flex; align-items: center; gap: 0.2rem; margin-inline-start: auto; flex: 0 0 auto; }
  .slot-drag, .slot-del {
    display: inline-flex; align-items: center; justify-content: center;
    inline-size: 1.75rem; block-size: 1.75rem; padding: 0;
    border: 1px solid var(--line-strong); border-radius: 0.375rem;
    background: transparent; color: var(--muted); cursor: pointer;
  }
  .slot-drag:hover, .slot-drag:focus-visible, .slot-del:hover, .slot-del:focus-visible {
    color: var(--ink); border-color: var(--accent); background: var(--paper-1);
  }
  .slot-del:hover, .slot-del:focus-visible { color: var(--err); border-color: var(--err); }
  .slot-drag svg, .slot-del svg { inline-size: 1.1rem; block-size: 1.1rem; fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
  .slot-drag {
    -webkit-user-select: none; user-select: none;
    touch-action: none; cursor: grab;
  }
  .slot-drag:active { cursor: grabbing; }
  /* 拖拽期间整页保持 grabbing 光标（指针离开手柄后 :active 会失效），并禁掉文字选中 */
  body.dfp-dragging, body.dfp-dragging * { cursor: grabbing !important; }
  body.dfp-dragging { -webkit-user-select: none; user-select: none; }
  /* 列表内卡：整张卡可拖，默认过渡克制；让位靠 FLIP */
  .slot-card {
    position: relative;
    cursor: grab;
    transition: border-color 160ms ease, background-color 160ms ease,
                box-shadow 160ms ease;
    will-change: transform;
  }
  /* 卡内控件保持 pointer 光标（:where 零特异性，不覆盖 .slot-drag 的 grab） */
  :where(.slot-card) button:not(.slot-drag),
  :where(.slot-card) input,
  :where(.slot-card) label,
  :where(.slot-card) select,
  :where(.slot-card) textarea,
  :where(.slot-card) a { cursor: pointer; }
  /* 兄弟卡让位：只过渡 transform（220ms easeOutCubic，和 KDE 系统一致） */
  .dfp-dragging .slot-card:not(.dfp-drag-source) {
    transition: transform 220ms cubic-bezier(0.33, 1, 0.68, 1);
  }
  /* 被拖的原卡：留在流内做占位（半透明 + 虚线框标出"会落在这里"），随落点真实移动 */
  .slot-card.dfp-drag-source {
    opacity: 0.4;
    transition: opacity 160ms ease;
    box-shadow: none !important;
    border-color: transparent !important;
    outline: 2px dashed color-mix(in srgb, var(--accent) 55%, transparent);
    outline-offset: -2px;
  }
  /* 克隆飞行体：fixed 跟手，无过渡（直接写 top/left，零延迟） */
  .dfp-drag-ghost {
    position: fixed;
    z-index: 99999;
    margin: 0 !important;
    transform-origin: center top;
    transform: scale(1.02);
    box-shadow: 0 12px 32px rgba(0,0,0,0.45),
                0 2px 4px rgba(0,0,0,0.25),
                0 0 0 1px color-mix(in srgb, var(--accent) 60%, transparent);
    border-color: var(--accent) !important;
    background: var(--paper-2) !important;
    pointer-events: none;
    will-change: transform, left, top;
    transition: none !important;
    cursor: grabbing !important;
  }
  /* 落点指示线（细、脉冲、贴边） */
  .slot-card.dfp-drop-indicator::before {
    content: "";
    position: absolute;
    left: 0.25rem; right: 0.25rem;
    height: 3px;
    background: var(--accent);
    border-radius: 2px;
    box-shadow: 0 0 0 1px color-mix(in srgb, var(--accent) 40%, transparent);
    pointer-events: none;
    animation: dfp-pulse-indicator 1.1s ease-in-out infinite;
  }
  .slot-card.dfp-drop-indicator-top::before { top: -2px; }
  .slot-card.dfp-drop-indicator-bottom::before { bottom: -2px; }
  @keyframes dfp-pulse-indicator {
    0%, 100% { opacity: 0.9; transform: scaleX(1); }
    50% { opacity: 0.55; transform: scaleX(0.96); }
  }
  /* 释放回位时的一次性过渡：ghost 飞向原位然后消失 */
  .dfp-drag-ghost.dfp-drop-home {
    transform: scale(1);
    box-shadow: 0 0 0 rgba(0,0,0,0), 0 0 0 rgba(0,0,0,0), 0 0 0 1px transparent;
    border-color: transparent !important;
    background: transparent !important;
    transition: transform 220ms cubic-bezier(0.33, 1, 0.68, 1),
                left 220ms cubic-bezier(0.33, 1, 0.68, 1),
                top 220ms cubic-bezier(0.33, 1, 0.68, 1),
                box-shadow 220ms ease, border-color 220ms ease,
                background-color 220ms ease, opacity 220ms ease !important;
    opacity: 0;
  }
  @media (prefers-reduced-motion: reduce) {
    .dfp-dragging .slot-card:not(.dfp-drag-source) { transition: none !important; }
    .slot-card.dfp-drag-source { opacity: 0.6; }
    .dfp-drag-ghost { box-shadow: 0 0 0 1px var(--accent); transform: none; }
    .dfp-drag-ghost.dfp-drop-home { transition: none; opacity: 0; }
    .slot-card.dfp-drop-indicator::before { animation: none; }
  }
  .slot-card__name--static {
    display: inline-flex; align-items: center;
    padding-inline: 0.15rem;
    border: 1px solid transparent;
    background: transparent;
    color: var(--ink);
    font-size: 0.875rem; font-weight: 650;
    min-block-size: 2rem;
  }
  .slot-card__name {
    flex: 1 1 auto;
    min-inline-size: 0;
    min-block-size: 1.9rem;
    padding: 0.2rem 0.35rem;
    font-size: 0.875rem;
    font-weight: 650;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .slot-card__badges { display: flex; flex-wrap: wrap; gap: 0.25rem; }
  .slot-card__chips {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.3rem;
    min-inline-size: 0;
  }
  .slot-chip {
    padding: 0.15rem 0.375rem;
    border: 1px solid var(--line-strong);
    border-radius: 0.1875rem;
    background: var(--surface);
    color: var(--ink-2);
    font-family: var(--font-mono);
    font-size: 0.6875rem;
    overflow-wrap: anywhere;
  }
  .slot-card__fonts { display: flex; flex-wrap: wrap; align-items: stretch; gap: 0.4rem; }
  .slot-font-box {
    position: relative;
    flex: 1 1 9rem;
    min-inline-size: 0;
    display: flex;
    min-block-size: 2.9rem;   /* 容器做大，减少点选/清除误触 */
    border: 1px solid var(--line);
    border-radius: 0.45rem;
    background: var(--paper-1);
  }
  .slot-font-box[data-set="1"] { border-color: var(--accent); padding-inline-end: 2.05rem; }
  .slot-font-box .slot-font-btn {
    flex: 1 1 auto;
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    min-inline-size: 0;
    min-block-size: 2.75rem;
    padding: 0.4rem 0.55rem;
    border: 0;
    border-radius: 0.4rem;
    background: transparent;
    font-size: 0.78rem;
    text-align: start;
  }
  .slot-font-box .slot-font-btn:hover,
  .slot-font-box .slot-font-btn:focus-visible { background: var(--accent-soft); }
  .slot-font-box .slot-font-btn b { font-weight: 650; flex: 0 0 auto; }
  .slot-clear-x {
    position: absolute;
    top: 50%;
    translate: 0 -50%;        /* 与字体行文字垂直居中对齐（独立 translate，不被 button:active 覆盖） */
    inset-inline-end: 0.3rem;
    display: grid;
    place-items: center;
    inline-size: 1.5rem;
    block-size: 1.5rem;
    min-block-size: 0;
    padding: 0;
    border: 0;
    border-radius: 0;
    background: transparent;
    color: var(--muted);
    cursor: pointer;
  }
  .slot-clear-x svg {
    inline-size: 0.85rem;
    block-size: 0.85rem;
    fill: none;
    stroke: currentColor;
    stroke-width: 2;
    stroke-linecap: round;
  }
  .slot-clear-x:hover, .slot-clear-x:focus-visible {
    background: transparent;
    color: var(--err);
  }
  .slot-clear-x:active {
    background: transparent;
    color: var(--err);
    transform: none;
  }
  .slot-clear-x:focus-visible { outline: 2px solid var(--err); outline-offset: 1px; }
  .slot-card__acts { display: flex; flex-wrap: wrap; gap: 0.375rem; }
  .slot-card__acts button {
    min-block-size: 1.75rem;
    min-inline-size: 1.75rem;
    padding: 0.2rem 0.45rem;
    font-size: 0.72rem;
    background: transparent;
    border-color: var(--line-strong);
    color: var(--ink-2);
    font-weight: 400;
  }
  .slot-card__acts button:hover {
    background: var(--accent-soft);
    border-color: var(--accent);
    color: var(--accent);
  }
  .slot-card__acts .danger { color: var(--err); border-color: var(--err); }
  .slot-advanced {
    display: grid;
    gap: 0.5rem;
    padding: 0.625rem;
    border: 1px dashed var(--line-strong);
    border-radius: 0.375rem;
    background: var(--surface);
  }
  .slot-advanced label { display: grid; gap: 0.2rem; font-size: 0.72rem; color: var(--muted); }
  .slot-empty {
    padding: 1.5rem 1rem;
    border: 1px dashed var(--line-strong);
    border-radius: 0.5rem;
    text-align: center;
    color: var(--muted);
    font-size: 0.8125rem;
  }
  .slot-empty button { margin-inline-start: 0.5rem; min-block-size: 1.9rem; font-size: 0.75rem; }
  /* 默认页卡片：单张占满列表宽，不参与拖拽 */
  .slot-card--default { grid-column: 1 / -1; cursor: default; }
  .slot-default__hint {
    margin: 0;
    color: var(--muted);
    font-size: 0.75rem;
    line-height: 1.5;
  }

  .region-badge {
    display: inline-block;
    padding: 0.1875rem 0.375rem;
    border: 1px solid var(--line-strong);
    border-radius: 0.1875rem;
    background: var(--paper-2);
    color: var(--ink-2);
    font-family: var(--font-mono);
    font-size: 0.625rem;
    letter-spacing: 0.06em;
    line-height: 1.2;
    white-space: nowrap;
  }
  .region-badge--ok { border-color: var(--ok); background: var(--ok-soft); color: var(--ok); font-weight: 700; }
  .region-badge--warn { border-color: var(--err); background: var(--err-soft); color: var(--err); font-weight: 700; }
  .region-badge--mute { color: var(--muted); }

  /* 卡片内嵌预览条：用该槽当前字体渲染其实例文字，替代已删除的独立右栏 */
  .slot-preview {
    display: grid;
    gap: 0.15rem;
    padding: 0.4rem 0.55rem;
    border: 1px solid var(--spec-line);
    border-radius: 0.375rem;
    background: var(--spec-bg);
    color: var(--spec-ink);
    text-align: start;
    inline-size: 100%;
    font-weight: 400;
  }
  .slot-preview__tag {
    font-family: var(--font-mono);
    font-size: 0.625rem;
    color: var(--spec-muted);
  }
  .slot-preview__text { margin: 0; overflow-wrap: anywhere; font-size: 0.9375rem; line-height: 1.35; }
  .slot-preview__text .cjk { margin-inline-start: 0.4rem; }
  .slot-preview[data-off="1"] .slot-preview__text { opacity: 0.55; }

  /* ────────── 自定义槽视图：编辑 selector / 预设库 dialog ────────── */
  #slotSelectorDlg { inline-size: min(92vw, 38rem); }
  .slot-dlg__head {
    display: grid;
    gap: 0.25rem;
    padding: 1rem 1.25rem 0.75rem;
    border-block-end: 1px solid var(--line);
  }
  .slot-dlg__head p { margin: 0; font-size: 0.75rem; color: var(--muted); }
  .slot-dlg__body { display: grid; gap: 0.5rem; padding: 0.75rem 1.25rem; }
  .slot-dlg__body textarea {
    inline-size: 100%;
    min-block-size: 12rem;
    resize: vertical;
    font-family: var(--font-mono);
    font-size: 0.8125rem;
    line-height: 1.5;
  }
  .slot-dlg__body select, .slot-dlg__body input[type="number"] { min-block-size: 2rem; }
  .slot-dlg__foot {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    padding: 0.625rem 1.25rem 0.875rem;
    border-block-start: 1px solid var(--line);
  }
  .zone-lib__hint { margin: 0; font-size: 0.75rem; color: var(--muted); line-height: 1.4; }
  .zone-lib__list {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 9rem), 1fr));
    align-items: start;
    gap: 0.5rem;
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .zone-item {
    display: grid;
    gap: 0.35rem;
    padding: 0.5rem 0.625rem;
    border: 1px solid var(--line);
    border-radius: 0.375rem;
  }
  .zone-item__head { display: flex; align-items: center; gap: 0.375rem; flex-wrap: wrap; }
  .zone-item__name { font-size: 0.8125rem; font-weight: 650; }
  .zone-item__sample { font-size: 0.6875rem; color: var(--muted); line-height: 1.35; overflow-wrap: anywhere; }
  .zone-item__add {
    inline-size: 2rem; block-size: 2rem; padding: 0;
    display: inline-flex; align-items: center; justify-content: center;
    font-size: 1.1rem; font-weight: 700; line-height: 1;
    color: #fff; background: var(--accent);
    border: 1px solid var(--accent); border-radius: 0.375rem;
    cursor: pointer;
  }
  .zone-item__add:hover:not([disabled]) { filter: brightness(0.92); }
  .zone-item__add[disabled] {
    color: var(--muted); background: transparent;
    border-color: var(--line-strong); cursor: default;
  }
  .zone-lib__empty { font-size: 0.75rem; color: var(--muted); }
  .zone-lib__group {
    font-size: 0.72rem; font-weight: 700; color: var(--muted);
    margin-block-start: 0.35rem; padding-block-end: 0.2rem;
    border-block-end: 1px solid var(--line, rgba(128,128,128,0.25));
    letter-spacing: 0.02em;
  }
  .slot-advanced__row { display: grid; gap: 0.25rem; }
  .slot-advanced__row input[type="checkbox"] { inline-size: 1.4rem; block-size: 1.4rem; accent-color: var(--accent); }

  @media (max-width: 52rem) {
    .layout--slots {
      grid-template-columns: minmax(0, 1fr);
      grid-template-areas: "left" "library" "zonelib";
    }
    .zone-lib { overflow: visible; padding-inline-end: 0; }
  }

  /* ────────── 字体选择 dialog（复用） ────────── */
  #regionPicker { inline-size: min(92vw, 34rem); }
  .region-picker__head {
    display: grid;
    gap: 0.25rem;
    padding: 1rem 1.25rem 0.75rem;
    border-block-end: 1px solid var(--line);
  }
  .region-picker__target { margin: 0; font-size: 0.75rem; color: var(--muted); }
  .region-picker__body {
    display: grid;
    gap: 0.5rem;
    min-block-size: 0;
    padding: 0.75rem 1.25rem;
  }
  /* 列表给足高度：9 个条目要能一次露全，不出现只露 6 项的截断 */
  .region-picker__list {
    display: grid;
    gap: 0.125rem;
    max-block-size: min(26rem, calc(88dvh - 14rem));
    margin: 0;
    padding: 0;
    list-style: none;
    overflow-y: auto;
    overscroll-behavior: contain;
    scrollbar-color: var(--line-strong) transparent;
    scrollbar-width: thin;
  }
  .region-picker__item {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 0.5rem;
    align-items: center;
    inline-size: 100%;
    min-block-size: 2.5rem;
    padding: 0.35rem 0.5rem;
    border: 1px solid transparent;
    border-radius: 0.375rem;
    background: transparent;
    color: var(--ink);
    font-size: 0.8125rem;
    font-weight: 400;
    text-align: start;
    cursor: pointer;
  }
  .region-picker__item:hover { background: var(--accent-soft); border-color: var(--accent); color: var(--ink); }
  .region-picker__item[data-current="1"] { border-color: var(--accent); font-weight: 700; }
  .region-picker__item[data-picked="1"] { background: var(--accent-soft); border-color: var(--accent); }
  .region-picker__tags { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 0.25rem; }
  .region-picker__empty { padding: 1.25rem 0.5rem; text-align: center; font-size: 0.8125rem; color: var(--muted); }
  .region-picker__foot {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    padding: 0.625rem 1.25rem 0.875rem;
    border-block-start: 1px solid var(--line);
  }

  /* ────────── 面板 ────────── */
  .panel {
    min-inline-size: 0;
    padding: 1rem 1.125rem 1.125rem;
    border: 1px solid var(--line);
    border-radius: var(--radius);
    background: var(--surface);
    box-shadow: var(--shadow);
  }
  .panel__head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 0.75rem;
    margin-block-end: 0.75rem;
    padding-block-end: 0.625rem;
    border-block-end: 1px solid var(--line);
  }
  /* 「全局字体」标题行：应用状态贴右缘、同一行垂直居中；标题不压缩/不截断 */
  .panel__head--now { align-items: center; }
  .panel__head--now #nowTitle { flex: 0 0 auto; white-space: nowrap; }
  .strip--now { flex: 0 0 auto; flex-wrap: nowrap; margin-inline-start: auto; }

  h2 {
    margin: 0;
    font-family: var(--font-display);
    font-size: 1.0625rem;
    letter-spacing: -0.01em;
    line-height: 1.2;
    text-wrap: balance;
  }
  .count {
    font-family: var(--font-mono);
    font-size: 0.6875rem;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  /* 标题行的计数贴标题，搬迁进来的操作按钮贴右缘 */
  #regionMatrixCount { margin-inline-end: auto; }
  #regionResetAllBtn, #regionResetPageBtn { min-block-size: 1.75rem; padding: 0.2rem 0.5rem; font-size: 0.72rem; white-space: nowrap; }
  /* 标题方案选择器：与重置按钮同一行、同高，标签用小字避免喧宾夺主 */

  /* ────────── 槽位卡 ────────── */
  .slots { display: grid; gap: 0.5rem; }
  /* .slot 自带 display:grid，需显式压过 UA 的 [hidden]{display:none} 覆盖 */
  .slot[hidden] { display: none; }
  .slot {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 0.25rem 0.75rem;
    align-items: center;
    padding: 0.625rem 0.75rem 0.6875rem;
    border: 1px solid var(--line);
    border-radius: 0.375rem;
    background: var(--paper);
  }
  .slot__label {
    grid-column: 1 / -1;
    margin: 0;
    font-family: var(--font-mono);
    font-size: 0.625rem;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: var(--muted);
  }
  .slot__value {
    margin: 0;
    min-inline-size: 0;
    font-size: 0.9375rem;
    font-weight: 700;
    overflow-wrap: anywhere;
  }

  .actions.now-actions {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 0.5rem;
    margin-block-start: 0.875rem;
  }
  .actions.now-actions button { min-inline-size: 0; padding-inline: 0.375rem; white-space: nowrap; }

  .badge {
    display: inline-block;
    padding: 0.1875rem 0.375rem;
    border: 1px solid var(--line);
    border-radius: 0.1875rem;
    background: var(--paper-2);
    color: var(--ink-2);
    font-family: var(--font-mono);
    font-size: 0.625rem;
    letter-spacing: 0.06em;
    line-height: 1.2;
    white-space: nowrap;
  }
  .badge.flag { border-color: var(--flag-bg); background: var(--flag-bg); color: var(--flag-ink); font-weight: 700; }

  .hint {
    margin: 0.5rem 0 0;
    font-size: 0.75rem;
    line-height: 1.45;
    color: var(--muted);
    overflow-wrap: anywhere;
  }
  .hint.err { color: var(--err); font-weight: 600; }
  #faceCacheMsg:empty { display: none; }

  /* ────────── 按钮通用 ────────── */
  button {
    font: inherit;
    font-size: 0.8125rem;
    min-block-size: 2rem;
    padding: 0.4375rem 0.75rem;
    border: 1px solid transparent;
    border-radius: 0.3125rem;
    background: var(--ink);
    color: var(--paper);
    cursor: pointer;
    transition: background-color 0.16s ease, color 0.16s ease, border-color 0.16s ease, transform 0.16s ease;
  }
  button:hover { background: var(--accent); border-color: var(--accent); color: var(--on-accent); }
  button:active { transform: translateY(0.0625rem); }
  button.ghost { background: transparent; border-color: var(--control-line); color: var(--ink); }
  button.ghost:hover { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
  button.danger { background: var(--err); border-color: var(--err); color: #fff; }
  button.danger:hover { background: var(--err); color: #fff; }
  button:disabled { opacity: 0.45; cursor: not-allowed; transform: none; }
  button:disabled:hover { background: var(--ink); border-color: transparent; color: var(--paper); }
  button.ghost:disabled:hover { background: transparent; border-color: var(--line-strong); color: var(--ink); }

  button:focus-visible,
  input:focus-visible,
  select:focus-visible,
  dialog:focus-visible {
    outline: 0.1875rem solid var(--accent);
    outline-offset: 0.1875rem;
  }

  /* ────────── 表单 ────────── */
  label { font-size: 0.75rem; color: var(--ink-2); }
  input[type="search"] {
    inline-size: 100%;
    min-block-size: 2.5rem;
    padding: 0.625rem 0.625rem;
    border: 1px solid var(--control-line);
    border-radius: 0.3125rem;
    background: var(--surface);
    color: var(--ink);
    font: inherit;
    font-size: 0.875rem;
    line-height: 1.5;
  }
  input[type="search"]::placeholder { color: var(--muted); opacity: 1; }
  select {
    inline-size: 100%;
    min-block-size: 2.25rem;
    padding: 0.4375rem 0.625rem;
    border: 1px solid var(--control-line);
    border-radius: 0.3125rem;
    background: var(--surface);
    color: var(--ink);
    font: inherit;
    font-size: 0.875rem;
  }

  /* 搜索区：标签 / 输入框 / 排序筛选行之间留出呼吸，避免输入框下沿紧贴排序行 */
  .searchbar { display: grid; gap: 0.625rem; margin-block-end: 1rem; }
  /* 排序行：与搜索框保持一段独立间距，控件仍压缩在一行 */
  .sortbar {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    flex-wrap: wrap;
    margin-block-start: 0.25rem;
    padding-block: 0.125rem;
  }
  .langbar {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    flex-wrap: wrap;
    gap: 0.375rem;
    margin-inline-start: auto;
  }
  .langpill {
    padding: 0.25rem 0.5rem;
    border: 1px solid var(--control-line);
    border-radius: 999px;
    background: transparent;
    color: var(--muted);
    font-family: var(--font-mono);
    font-size: 0.6875rem;
    letter-spacing: 0.04em;
    cursor: pointer;
  }
  .langpill:hover { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
  .langpill.is-active {
    border-color: var(--accent);
    background: var(--accent-soft);
    color: var(--accent);
  }
  .sortbar label {
    flex: 0 0 auto;
    font-family: var(--font-mono);
    font-size: 0.6875rem;
    letter-spacing: 0.1em;
    text-transform: uppercase;
    color: var(--muted);
  }
  .sortbar select {
    inline-size: auto;
    max-inline-size: 100%;
    min-block-size: 1.875rem;
    padding: 0.25rem 0.5rem;
    font-size: 0.75rem;
  }

  /* 开关行：整行可点，说明文字弱化 */
  .ctl {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr);
    gap: 0.625rem;
    align-items: start;
    padding: 0.5625rem 0.125rem;
    border-block-end: 1px dashed var(--line);
  }
  .ctl:last-of-type { border-block-end: 0; }
  .ctl input[type="checkbox"] {
    inline-size: 1.125rem;
    block-size: 1.125rem;
    margin: 0.1875rem 0 0;
    accent-color: var(--accent);
  }
  .ctl label { display: grid; gap: 0.0625rem; font-size: 0.8125rem; color: var(--ink); cursor: pointer; }
  .ctl label strong { font-weight: 650; }
  .ctl label span { font-size: 0.75rem; line-height: 1.4; color: var(--muted); }

  .field { display: grid; gap: 0.375rem; padding-block: 0.5625rem; }
  .field > label { font-size: 0.8125rem; font-weight: 650; color: var(--ink); }
  .field .scale { font-family: var(--font-mono); font-size: 0.6875rem; font-weight: 400; color: var(--muted); }

  .range-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 0.75rem; }
  input[type="range"] {
    inline-size: 100%;
    block-size: 2.5rem;
    margin: 0;
    accent-color: var(--accent);
  }
  output {
    min-inline-size: 5.5ch;
    text-align: end;
    font-family: var(--font-mono);
    font-size: 0.8125rem;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
  }

  /* ────────── 字体库 ────────── */
  .panel--library {
    display: grid;
    grid-template-rows: auto auto minmax(0, 1fr) auto;
    align-content: stretch;
    block-size: 100%;
    min-block-size: 0;
    overflow: hidden;
  }
  .fam-list {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(min(100%, 20rem), 1fr));
    grid-auto-rows: max-content;  /* 行高按内容算：窄宽度两行行不会压到下一行 */
    align-content: start;
    min-block-size: 0;
    overflow: auto;
    border-block-start: 1px solid var(--line);
    scrollbar-color: var(--line-strong) transparent;
    scrollbar-width: thin;
    overscroll-behavior: contain;
  }
  /* 字体库虚拟列表：滚动容器改块级，行由脚本绝对定位，轨道高度 = 总行数 × 实测行高 */
  #famList {
    display: block;
    position: relative;
  }
  .fam-track {
    position: relative;
    inline-size: 100%;
  }
  .fam-row {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto auto;
    gap: 0.5rem;
    align-items: center;
    inline-size: 100%;
    min-block-size: 2.75rem;
    padding: 0.5rem 0.625rem;
    border: 0;
    border-block-end: 1px solid var(--control-line);
    border-radius: 0;
    background: transparent;
    color: var(--ink);
    font-size: 0.875rem;
    text-align: start;
  }
  .fam-row:hover { background: var(--paper); }
  .fam-row:focus-visible { outline-offset: -0.1875rem; }
  .fam-row.current { background: var(--accent-soft); }

  /* 字体库行三行样张：第一行粗体族名 + 星标 + 操作，第二行西文样张，
     第三行中日韩样张（标签跟在行尾）。行高随内容收紧，不额外加行。 */
  .fam-row--samples {
    grid-template-columns: auto minmax(0, 1fr) auto;
    grid-template-areas:
      "star name actions"
      "samples samples samples";
    gap: 0.125rem 0.5rem;
    min-block-size: 0;
    padding: 0.375rem 0.5rem 0.4375rem;
  }
  .fam-row--samples .star { grid-area: star; }
  .fam-row--samples .fam-name {
    grid-area: name;
    min-inline-size: 0;
  }
  .fam-row--samples .fam-actions { grid-area: actions; }
  .fam-samples {
    grid-area: samples;
    display: grid;
    gap: 0.0625rem;
    min-inline-size: 0;
  }
  .fam-sample {
    display: block;
    min-inline-size: 0;
    font-weight: 400;
    font-synthesis-weight: none;
    font-size: 0.75rem;
    line-height: 1.3;
    color: var(--ink-2);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .fam-sample--cjk,
  .fam-sample--latin {
    display: flex;
    align-items: center;
    gap: 0.375rem;
  }
  .fam-sample__text {
    flex: 1 1 auto;
    min-inline-size: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .fam-samples .fam-tags { flex: none; margin-inline-start: auto; }

  .fam-name {
    min-inline-size: 0;
    font-weight: 600;
    font-synthesis-weight: none;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  /* 族名用字体自身渲染，同时作为「点选预览」按钮：去掉按钮默认外观 */
  button.fam-name {
    min-block-size: 0;
    padding: 0;
    border: 0;
    border-radius: 0;
    background: transparent;
    color: inherit;
    font: inherit;
    font-weight: 600;
    font-synthesis-weight: none;
    text-align: start;
    cursor: pointer;
  }
  button.fam-name:hover { background: transparent; border-color: transparent; color: var(--accent); }
  button.fam-name:active { transform: none; }
  button.fam-name:focus-visible { outline-offset: -0.0625rem; }
  .fam-row.previewed { box-shadow: inset 0.1875rem 0 0 var(--accent); }
  .fam-tags { display: flex; gap: 0.25rem; }
  .fam-actions {
    display: flex;
    gap: 0.375rem;
    opacity: 0.72;
    transition: opacity 0.16s ease;
  }
  .fam-row:hover .fam-actions,
  .fam-row:focus-within .fam-actions { opacity: 1; }
  .fam-actions button {
    min-block-size: 1.75rem;
    padding: 0.25rem 0.5rem;
    border-radius: 0.25rem;
    font-size: 0.75rem;
    flex-shrink: 0;
    white-space: nowrap;
  }

  button.star {
    display: grid;
    place-items: center;
    inline-size: 1.75rem;
    block-size: 1.75rem;
    min-block-size: 0;
    padding: 0;
    border: 1px solid var(--control-line);
    border-radius: 50%;
    background: transparent;
    color: var(--muted);
    font-size: 0.875rem;
    line-height: 1;
  }
  button.star:hover { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
  button.star[aria-pressed="true"] {
    background: var(--flag-bg);
    border-color: var(--flag-bg);
    color: var(--flag-ink);
  }

  /* ────────── 实时样张（固定墨底打样卡） ────────── */
  .panel--specimen {
    padding: 0;
    border-color: var(--spec-bg);
    background: var(--spec-bg);
    color: var(--spec-ink);
    overflow: clip;
  }
  .panel--specimen .panel__head {
    margin: 0;
    padding: 1rem 1.125rem 0.75rem;
    border-block-end-color: var(--spec-line);
  }
  .panel--specimen h2 { color: var(--spec-ink); }
  .panel--specimen progress { accent-color: var(--accent); inline-size: 7rem; block-size: 0.375rem; vertical-align: middle; }

  .specimen {
    display: grid;
    gap: 0.5rem;
    padding: 0.875rem 1.125rem 1.125rem;
  }
  .specimen__meta {
    margin: 0;
    font-family: var(--font-mono);
    font-size: 0.6875rem;
    letter-spacing: 0.04em;
    color: var(--spec-muted);
    overflow-wrap: anywhere;
  }
  .specimen__state {
    margin: 0;
    min-block-size: 1.3em;
    font-size: 0.75rem;
    color: var(--spec-muted);
  }
  /* 预览卡默认禁用合成粗体（与面板 .fp-prev/.fp-ex-line 同口径）；
     关闭「不使用合成加粗」时由 body.allow-synth 放开，700 行才允许浏览器合成 */
  .specimen__line { margin: 0; overflow-wrap: anywhere; font-synthesis-weight: none; }
  body.allow-synth .specimen__line { font-synthesis-weight: auto; }
  /* 全局斜体：样张卡所有语种行都按斜体显示（无真面时由浏览器合成 14°，与注入一致） */
  .specimen.is-italic .specimen__line,
  .specimen.is-italic .specimen__duo p { font-style: italic; }
  .specimen__line--en {
    font-size: clamp(1.5rem, 1.1rem + 1.6vw, 2.5rem);
    line-height: 1.12;
    letter-spacing: -0.02em;
  }
  .specimen__line--zh {
    font-size: clamp(1.25rem, 1rem + 1vw, 1.875rem);
    font-weight: 700;
    line-height: 1.32;
  }
  .specimen__duo {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr));
    gap: 0.25rem 1rem;
    padding-block-start: 0.625rem;
    border-block-start: 1px solid var(--spec-line);
  }
  .specimen__duo p {
    margin: 0;
    font-size: clamp(1rem, 0.9rem + 0.4vw, 1.25rem);
    line-height: 1.45;
    overflow-wrap: anywhere;
  }

  /* 三栏窄宽度（约 1020）：字体库行动作加宽后单行放不下，标签与按钮换到第二行，
     族名独占第一行剩余宽度，避免横向溢出。带样张的行三行结构固定，不参与此换行。 */
  @media (min-width: 52.0625rem) and (max-width: 64rem) {
    .fam-row:not(.fam-row--samples) {
      grid-template-columns: auto minmax(0, 1fr) auto;
      grid-template-areas:
        "star name name"
        "tags tags actions";
      gap: 0.25rem 0.5rem;
      min-block-size: 2.5rem;
      padding: 0.4375rem 0.5rem;
    }
    .fam-row:not(.fam-row--samples) .star { grid-area: star; }
    .fam-row:not(.fam-row--samples) .fam-name { grid-area: name; }
    .fam-row:not(.fam-row--samples) .fam-tags { grid-area: tags; justify-content: flex-start; flex-wrap: wrap; }
    .fam-row:not(.fam-row--samples) .fam-actions { grid-area: actions; }
  }

  .actions { display: flex; flex-wrap: wrap; gap: 0.5rem; align-items: center; }

  .sr-only {
    position: absolute;
    clip-path: inset(50%);
    overflow: hidden;
    inline-size: 1px;
    block-size: 1px;
    margin: -1px;
    padding: 0;
    border: 0;
    white-space: nowrap;
  }


  dialog {
    inline-size: min(92vw, 46rem);
    max-block-size: 88dvh;
    padding: 0;
    border: 1px solid var(--line-strong);
    border-radius: 0.625rem;
    background: var(--surface);
    color: var(--ink);
    box-shadow: 0 2rem 5rem -2.5rem rgba(12, 10, 8, 0.7);
  }
  dialog::backdrop { background: rgba(12, 10, 8, 0.58); }
  .picker__head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    padding: 1rem 1.25rem 0.75rem;
    border-block-end: 1px solid var(--line);
  }
  .picker__body {
    display: grid;
    gap: 0.5rem;
    padding: 0.75rem 1.25rem 1.25rem;
    max-block-size: calc(88dvh - 4.5rem);
    overflow: auto;
    overscroll-behavior: contain;
    scrollbar-color: var(--line-strong) transparent;
  }

  /* ────────── 入场编排（尊重减少动态偏好） ────────── */
  @media (prefers-reduced-motion: no-preference) {
    .panel { animation: rise 0.5s cubic-bezier(0.2, 0.7, 0.2, 1) both; }
    .column--left .panel:nth-child(2) { animation-delay: 0.06s; }
    .column--right .panel:nth-child(2) { animation-delay: 0.06s; }
    .column--right .panel:nth-child(3) { animation-delay: 0.12s; }

    @keyframes rise {
      from { opacity: 0; transform: translateY(0.5rem); }
      to { opacity: 1; transform: none; }
    }
  }

  /* ────────── 矮窗口：压缩顶栏与内边距，三栏仍在一屏内可用 ────────── */
  @media (max-height: 40rem) {
    .masthead { padding-block: 0.4375rem; gap: 0.25rem 1rem; }
    .brand { gap: 0.625rem; }
    .brand__mark { inline-size: 2.25rem; block-size: 2.25rem; font-size: 1.125rem; }
    .eyebrow { font-size: 0.625rem; }
    h1 { margin-block-start: 0; font-size: 1.25rem; }
    .strip { gap: 0.125rem 0.625rem; }
    .strip__item { font-size: 0.625rem; }
    .strip__item + .strip__item { padding-inline-start: 0.625rem; }
    .theme__btn { inline-size: 1.75rem; block-size: 1.75rem; }
    .layout { gap: 0.75rem; padding-block: 0.75rem; }
    .column { gap: 0.75rem; }
    .panel { padding: 0.75rem 0.875rem 0.875rem; }
    .panel__head { margin-block-end: 0.5rem; padding-block-end: 0.4375rem; }
    .slot { padding: 0.5rem 0.625rem; }
    .specimen { padding: 0.75rem 0.875rem 0.875rem; gap: 0.375rem; }
    .specimen__line--en { font-size: 1.375rem; }
    .specimen__line--zh { font-size: 1.125rem; }
  }

  /* 矮窗口：压缩分区视图左栏的上下间距，让页面列表与设置面板不用滚动即可完整显示 */
  @media (max-height: 46rem) {
    .layout--slots .column--left { gap: 0.5rem; }
    .column--left > .panel--pages { padding: 0.5rem 0.75rem; }
    .region-pages { gap: 0.125rem; }
    .region-page { min-block-size: 1.875rem; padding-block: 0.15rem; }
    .region-page input[type="radio"] { inline-size: 1.25rem; block-size: 1.25rem; }
    .tune-panel { padding: 0.55rem 0.75rem 0.625rem; gap: 0.15rem 0.75rem; }
    .tune-toggles { gap: 0.05rem; }
    .tune-toggle label { line-height: 1.35; }
    .tune-head > label { line-height: 1.25; }
    .tune-field { gap: 0.05rem; }
    .tune-range input[type="range"] { block-size: 1.3rem; }
    .tune-range output { line-height: 1.2; }
    .tune-clear { min-block-size: 1.45rem; padding-block: 0.1rem; }
  }

  @media (max-width: 40rem) {
    .brand__mark { inline-size: 2.5rem; block-size: 2.5rem; font-size: 1.25rem; }
    .fam-row { grid-template-columns: auto minmax(0, 1fr) auto; }
    .fam-actions { grid-column: 2 / -1; justify-content: flex-end; padding-block-start: 0.25rem; }
    .fam-tags { grid-column: 2 / -1; }
  }
</style>
</head>
<body>
<header class="masthead">
  <div class="brand">
    <span class="brand__mark" aria-hidden="true">Aa</span>
    <div class="brand__text">
      <p class="eyebrow">DeckyFontPicker</p>
      <h1>字体工作台</h1>
    </div>
  </div>
  <div class="masthead__actions">
    <div class="actions masthead__config">
      <button type="button" id="copyLogBtn" class="ghost">复制日志</button>
      <button type="button" id="refreshMapBtn" class="ghost">更新 UI 映射</button>
      <button type="button" id="exportConfigBtn" class="ghost">导出配置</button>
      <button type="button" id="importConfigBtn" class="ghost">导入配置</button>
      <input type="file" id="configFileInput" accept=".json,application/json" hidden>
    </div>
    <div class="theme">
      <button type="button" id="themeBtn" class="theme__btn" data-theme-choice="auto"
              title="主题：跟随系统；点击切换到亮色" aria-label="主题：跟随系统；点击切换到亮色">
        <svg class="theme__icon theme__icon--light" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M19.1 4.9l-1.4 1.4M6.3 17.7l-1.4 1.4"/></svg>
        <svg class="theme__icon theme__icon--dark" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a7 7 0 1 0 10.5 10.5Z"/></svg>
        <svg class="theme__icon theme__icon--auto" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><circle cx="12" cy="12" r="8"/><path d="M12 4v16" stroke-linecap="round"/><path d="M12 4a8 8 0 0 1 0 16Z" fill="currentColor" stroke="none"/></svg>
      </button>
    </div>
  </div>
  <div class="masthead__meta">
    <p class="env" id="env">UA 读取中…</p>
    <div class="masthead__msg">
      <p id="status" role="status" aria-live="polite"></p>
      <p id="errbox" role="alert"></p>
    </div>
  </div>
</header>

<div class="viewbar">
  <div class="viewbar__tabs" id="viewTabs" role="tablist" aria-label="编辑器视图">
    <button type="button" class="viewtab" role="tab" id="vt-basic" data-view="basic"
            aria-selected="true" aria-controls="vp-basic" tabindex="0">字体</button>
    <button type="button" class="viewtab" role="tab" id="vt-region" data-view="region"
            aria-selected="false" aria-controls="vp-region" tabindex="-1">区域字体</button>
  </div>
</div>

<main class="layout" id="vp-basic" role="tabpanel" aria-labelledby="vt-basic">
  <aside class="column column--left">
    <section class="panel" aria-labelledby="nowTitle">
      <div class="panel__head panel__head--now">
        <h2 id="nowTitle">全局字体</h2>
        <ul class="strip strip--now" aria-label="运行状态">
          <li class="strip__item" title="当前字体的应用状态"><span class="strip__dot" id="stripDot" data-state="idle" aria-hidden="true"></span><span id="stripState">读取中…</span></li>
        </ul>
      </div>
      <div class="slots">
        <div class="slot">
          <p class="slot__label" id="latinLabel" hidden>西文槽</p>
          <p class="slot__value" id="latinVal">读取中…</p>
        </div>
        <div class="slot" id="cjkSlot" hidden>
          <p class="slot__label" id="cjkLabel">中日韩槽</p>
          <p class="slot__value" id="cjkVal">读取中…</p>
        </div>
      </div>
      <div class="actions now-actions">
        <button type="button" id="reapplyBtn">重新注入</button>
        <button type="button" id="resetBtn" class="ghost">清空全局字体</button>
      </div>
    </section>

    <section class="panel tune-panel" id="tunePanel" aria-labelledby="otherTitle">
      <h2 id="otherTitle" class="sr-only">其他设置</h2>
      <div class="tune-toggles">
        <div class="tune-toggle">
          <input type="checkbox" id="ctlSplit">
          <label for="ctlSplit">按语言注入</label>
        </div>
        <div class="tune-toggle">
          <input type="checkbox" id="ctlSynth">
          <label for="ctlSynth">不使用合成加粗</label>
        </div>
        <div class="tune-toggle">
          <input type="checkbox" id="ctlItalic">
          <label for="ctlItalic">斜体</label>
        </div>
        <div class="tune-toggle" title="开启后每次启动会联网检查 DeckThemes 映射；关闭后只读本地缓存，仍可手动更新">
          <input type="checkbox" id="ctlAutoMap">
          <label for="ctlAutoMap">自动更新 UI 映射</label>
        </div>
      </div>
      <div class="tune-field">
        <div class="tune-head">
          <label for="ctlPvCache">样张缓存上限 <span class="scale">MB</span></label>
        </div>
        <div class="tune-range">
          <input type="range" id="ctlPvCache" min="1" max="30" step="1" value="8"
                 aria-valuetext="8 MB">
          <output id="ctlPvCacheOut" for="ctlPvCache">8 MB</output>
        </div>
      </div>
      <div class="tune-field tune-field--face">
        <div class="tune-head">
          <label for="faceCache">字体缓存上限 <span class="scale">MB</span></label>
          <button type="button" id="clearFaceCache" class="ghost tune-clear">清除字体缓存</button>
        </div>
        <div class="tune-range">
          <input type="range" id="faceCache" min="64" max="1024" step="1" value="256"
                 aria-valuetext="256 MB">
          <output id="faceCacheOut" for="faceCache">256 MB</output>
        </div>
        <p class="hint tune-msg" id="faceCacheMsg"></p>
      </div>
    </section>
  </aside>

  <section class="panel panel--library" aria-labelledby="libTitle">
    <div class="panel__head">
      <h2 id="libTitle">字体库</h2>
      <span id="famCount" class="count"></span>
    </div>
    <div class="searchbar">
      <input type="search" id="search" autocomplete="off" autocapitalize="none"
             spellcheck="false" placeholder="输入字体名称搜索，例如 Noto Sans CJK">
      <div class="sortbar">
        <label for="famSort">排序</label>
        <select id="famSort">
          <option value="time" selected>按时间</option>
          <option value="name">按名称</option>
        </select>
        <div class="langbar" id="famLang" role="group" aria-label="筛选分类">
          <button type="button" class="langpill is-active" data-lang="all">全部</button>
          <button type="button" class="langpill" data-lang="history">历史</button>
          <button type="button" class="langpill" data-lang="favorites">收藏</button>
          <button type="button" class="langpill" data-lang="latin">西文</button>
          <button type="button" class="langpill" data-lang="cjk">CJK</button>
        </div>
      </div>
    </div>
    <div id="famList" class="fam-list" role="list"></div>
  </section>

  <aside class="column column--right">
    <section class="panel panel--specimen" aria-labelledby="pvTitle">
      <div class="panel__head">
        <h2 id="pvTitle"></h2>
      </div>
      <div class="specimen">
        <p class="specimen__meta" id="pvFamily"></p>
        <p class="specimen__state"><progress id="pvProgress" hidden aria-label="样张加载中"></progress><span id="pvState"></span></p>
        <p class="specimen__line specimen__line--en" id="pvLine400">The quick brown fox jumps over 0123</p>
        <p class="specimen__line specimen__line--zh" id="pvLine700" style="font-weight: 700;">永和九年 岁在癸丑 汉字预览</p>
        <div class="specimen__duo">
          <p id="pvLinesJa">いろはにほへと 漢字カタカナ</p>
          <p id="pvLinesKo">다람쥐 헌 쳇바퀴 한글</p>
        </div>
      </div>
    </section>
  </aside>
</main>

<section class="layout layout--slots" id="vp-region" role="tabpanel" aria-labelledby="vt-region" hidden>
  <aside class="column column--left">
    <section class="panel panel--pages" aria-label="页面作用域">
      <div class="region-pages" role="radiogroup" aria-label="页面作用域">
        <label class="region-page">
          <input type="radio" name="regionPage" value="default">
          <span class="region-page__name">默认页</span>
          <span class="region-page__id">default</span>
        </label>
        <label class="region-page">
          <input type="radio" name="regionPage" value="main">
          <span class="region-page__name">首页</span>
          <span class="region-page__id">main</span>
        </label>
        <label class="region-page">
          <input type="radio" name="regionPage" value="menu">
          <span class="region-page__name">主菜单</span>
          <span class="region-page__id">menu</span>
        </label>
        <label class="region-page">
          <input type="radio" name="regionPage" value="qam">
          <span class="region-page__name">快捷访问</span>
          <span class="region-page__id">qam</span>
        </label>
        <label class="region-page">
          <input type="radio" name="regionPage" value="toast">
          <span class="region-page__name">通知弹窗</span>
          <span class="region-page__id">toast</span>
        </label>
        <label class="region-page">
          <input type="radio" name="regionPage" value="shell">
          <span class="region-page__name">壳层</span>
          <span class="region-page__id">shell</span>
        </label>
        <label class="region-page">
          <input type="radio" name="regionPage" value="unknown">
          <span class="region-page__name">未确认</span>
          <span class="region-page__id">unknown</span>
        </label>
      </div>
    </section>
  </aside>

  <section class="column region-mid">
    <section class="panel" aria-label="自定义槽">
      <div class="panel__head slot-head">
        <button type="button" id="resetSlotsAllBtn" class="danger">重置所有页面</button>
        <button type="button" id="resetSlotsPageBtn" class="ghost">重置本页</button>
      </div>
      <ul class="slot-list" id="slotList" role="list"></ul>
    </section>
  </section>

  <aside class="zone-lib" id="zoneLib" aria-labelledby="zoneLibTitle">
    <section class="panel" aria-labelledby="zoneLibTitle">
      <div class="panel__head">
        <h2 id="zoneLibTitle">注入区域库</h2>
        <span class="count" id="zoneLibCount"></span>
      </div>
      <p class="zone-lib__hint" id="zoneLibHint">点击 ＋ 添加到槽列表，添加后在左侧卡片查看与预览</p>
      <ul class="zone-lib__list" id="zoneLibList" role="list"></ul>
    </section>
  </aside>
</section>

<dialog id="regionPicker" closedby="any" aria-labelledby="regionPickerTarget">
  <div class="region-picker__body">
    <input type="search" id="regionPickerSearch" autocomplete="off" autocapitalize="none"
           spellcheck="false" placeholder="输入字体名称搜索，例如 Noto Sans CJK"
           aria-label="搜索字体族">
    <div class="region-picker__bar">
      <p class="region-picker__target" id="regionPickerTarget"></p>
      <div class="langbar" id="regionPickerLang" role="group" aria-label="筛选分类">
      <button type="button" class="langpill is-active" data-lang="all">全部</button>
      <button type="button" class="langpill" data-lang="history">历史</button>
      <button type="button" class="langpill" data-lang="favorites">收藏</button>
      <button type="button" class="langpill" data-lang="latin">西文</button>
      <button type="button" class="langpill" data-lang="cjk">CJK</button>
    </div>
    <ul class="region-picker__list" id="regionPickerList" role="list"></ul>
  </div>
  <div class="region-picker__foot">
    <span class="count" id="regionPickerCount"></span>
    <div class="actions">
      <button type="button" id="regionPickerCancel" class="ghost">取消</button>
      <button type="button" id="regionPickerOk">选择</button>
    </div>
  </div>
</dialog>

<dialog id="slotSelectorDlg" closedby="any" aria-labelledby="slotSelectorTitle">
  <div class="slot-dlg__head">
    <h2 id="slotSelectorTitle">编辑 selector</h2>
    <p id="slotSelectorHint">每行一条 CSS selector；逗号分隔的列表会在生成时逐项拆分。禁止 { } ; @ 等规则注入字符。</p>
  </div>
  <div class="slot-dlg__body">
    <textarea id="slotSelectorText" spellcheck="false" aria-label="selector 列表，每行一条"></textarea>
    <label>插入预设
      <select id="slotSelectorPreset" aria-label="插入预设 selector"><option value="">（选择一个预设）</option></select>
    </label>
    <span class="count" id="slotSelectorCount"></span>
  </div>
  <div class="slot-dlg__foot">
    <span class="count" id="slotSelectorStatus"></span>
    <div class="actions">
      <button type="button" id="slotSelectorCancel" class="ghost">取消</button>
      <button type="button" id="slotSelectorOk">保存</button>
    </div>
  </div>
</dialog>

<script>
(function () {
  "use strict";
  var qs = new URLSearchParams(location.search);
  var token = qs.get("token") || "";
  var latest = null;     // 最新状态矩阵：初始 GET 或任一 POST 的响应 payload
  var busy = false;      // 防双击连发
  var pvKey = null;      // 预览卡当前已加载的 family（避免重复加载）
  var pvPick = null;     // 字体库点选的预览 family（null = 跟随当前注入）
  var regionPickerTarget = null;  // 字体选择 dialog 的目标：{slot_id,script} 或 {page,region,script}
  var regionPickerPick = null;    // dialog 内当前点选的 family（null = 未选，「确定」禁用）
  var regionPickerFamLang = "all";  // dialog 内筛选：all/history/favorites/latin/cjk
  var famSort = "time";  // 字体库排序：time = 安装时间新→旧（与插件面板一致） | name = 后端默认序
  var famLang = "all";  // 筛选分类：all/history/favorites/latin/cjk，单选、默认全部
  var famRowMap = {};    // family → 列表行元素（点选高亮，不重建 DOM）
  var PV_FAMILY = "fpEditorPreview";  // FontFace 注册族名前缀（页面私有 + 序号去重）
  var pvFaceSeq = 0;
  var pvFaceNames = {};  // family → 唯一 FontFace family 名（不同字体互不覆盖）
  var pvFaceDone = {};   // family|weight → 已加载（切换回同一字体不重复加载）
  // 字体库行样张：按 family 缓存字体加载状态，行进入渲染窗口才触发加载
  var sampleState = {};  // family → {status: "loading"|"ready"|"fail", cssName, bold}
  var sampleRows = {};   // family → [{name, latin, cjk}]（行复用/回收时同步更新）
  var sampleQueue = [];     // 待加载 family 队列（限制并发，避免首屏一次抽几十个字体）
  var sampleActive = 0;
  var SAMPLE_MAX_PARALLEL = 3;

  // 样张文本与面板 SAMPLES 同源（改样张必须同步后端 _prepare_preview_face 的盐）
  var SAMPLE_EN = "The quick brown fox jumps over 0123";
  var SAMPLE_ZH = "永和九年 岁在癸丑 汉字预览";
  var SAMPLE_ZH_T = "永和九年 歲在癸丑 漢字預覽";
  var SAMPLE_JA = "いろはにほへと 漢字カタカナ";
  var SAMPLE_KO = "다람쥐 헌 쳇바퀴 한글";
  // mime → FontFace source 的 format 提示（面板 MIME_FORMAT 同款映射）
  var MIME_FORMAT = {
    "font/woff2": "woff2",
    "font/woff": "woff",
    "font/otf": "opentype",
    "font/ttf": "truetype"
  };

  function el(id) { return document.getElementById(id); }
  function node(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;  // XSS 红线：一律 textContent
    return n;
  }
  function api(name) { return "/config/api/" + name + "?token=" + encodeURIComponent(token); }
  function setStatus(text) { el("status").textContent = text || ""; }
  function setErr(text) { el("errbox").textContent = text || ""; if (text) setStatus(""); }

  // ---- 主题单按钮循环：light → dark → auto → light；localStorage 持久化 ----
  var THEME_KEY = "fp-editor-theme";
  var THEME_ORDER = ["light", "dark", "auto"];
  var THEME_LABELS = { light: "亮色", dark: "暗色", auto: "跟随系统" };
  function applyTheme(choice, persist) {
    if (THEME_ORDER.indexOf(choice) < 0) choice = "auto";
    var root = document.documentElement;
    if (choice === "light" || choice === "dark") root.setAttribute("data-theme", choice);
    else root.removeAttribute("data-theme");
    root.setAttribute("data-theme-choice", choice);
    var btn = el("themeBtn");
    if (btn) {
      btn.setAttribute("data-theme-choice", choice);
      var next = THEME_ORDER[(THEME_ORDER.indexOf(choice) + 1) % THEME_ORDER.length];
      var text = "主题：" + THEME_LABELS[choice] + "；点击切换到" + THEME_LABELS[next];
      btn.title = text;
      btn.setAttribute("aria-label", text);
    }
    if (persist) {
      try { localStorage.setItem(THEME_KEY, choice); } catch (e) { /* 隐私模式忽略 */ }
    }
  }
  var savedTheme = "auto";
  try { savedTheme = localStorage.getItem(THEME_KEY) || "auto"; } catch (e) { /* ignore */ }
  if (THEME_ORDER.indexOf(savedTheme) < 0) savedTheme = "auto";
  applyTheme(savedTheme, false);
  function absUrl(url) {
    // D6：预览字体 URL 一律相对路径（页面同源，不写死 host，换端口无需改页面）
    if (typeof url !== "string" || url.indexOf("/f/") < 0) return null;
    return location.origin + url.slice(url.indexOf("/f/"));
  }
  // 族名 → CSS font-family 值：加引号转义，缺失时回落到页面 UI 字体
  function cssFamily(family) {
    var name = String(family).replace(/\\/g, "\\\\").replace(/"/g, '\\"');
    return '"' + name + '", var(--font-ui)';
  }
  // 语言归属：有效中文 = fontconfig 标 zh 或基本汉字覆盖达标（zh_extra）。
  // 字体自报 primary 只有在该语言覆盖为真时才算数；否则按 中文→日文→韩文→西文 回退。
  // 与面板 primaryLang 同一规则，两边结果必须一致。
  function primaryLangOf(item) {
    var zh = !!(item && (item.zh || item.zh_extra));
    var declared = item && item.primary;
    if ((declared === "zh" && zh) || (declared === "ja" && item.ja) ||
        (declared === "ko" && item.ko)) {
      return declared;
    }
    if (zh) return "zh";
    if (item && item.ja) return "ja";
    if (item && item.ko) return "ko";
    return "latin";
  }
  // 地区变体：优先取字体自身声明（后端 variant / 族名 SC·TC·HK·JP·KR），
  // 再取 lang 标签里唯一地区，最后才回退语言分类；不看界面语言。
  var VARIANT_TOKENS = {
    SC: "SC", CN: "SC", HANS: "SC",
    TC: "TC", TW: "TC", HANT: "TC",
    HK: "HK", HC: "HK",
    JP: "JP", KR: "KR"
  };
  function variantOf(item) {
    var declared = String(item && item.variant || "").toUpperCase();
    if (["SC", "TC", "HK", "JP", "KR"].indexOf(declared) >= 0) return declared;
    var toks = String(item && item.family || "").match(/[A-Za-z]+/g) || [];
    for (var i = toks.length - 1; i >= 0; i--) {
      var v = VARIANT_TOKENS[toks[i].toUpperCase()];
      if (v) return v;
    }
    var langs = (item && item.langs) || [];
    var found = {};
    for (var j = 0; j < langs.length; j++) {
      var tag = String(langs[j] || "").toLowerCase().replace(/_/g, "-");
      if (tag === "zh-hk" || tag.indexOf("zh-hk-") === 0 || tag === "zh-mo" || tag.indexOf("zh-mo-") === 0) found.HK = 1;
      else if (tag === "zh-tw" || tag === "zh-hant" || tag.indexOf("zh-tw-") === 0 || tag.indexOf("zh-hant-") === 0) found.TC = 1;
      else if (tag === "zh-cn" || tag === "zh-sg" || tag === "zh-hans" || tag === "zh" ||
               tag.indexOf("zh-cn-") === 0 || tag.indexOf("zh-sg-") === 0 || tag.indexOf("zh-hans-") === 0) found.SC = 1;
      else if (tag === "ja" || tag.indexOf("ja-") === 0) found.JP = 1;
      else if (tag === "ko" || tag.indexOf("ko-") === 0) found.KR = 1;
    }
    var keys = Object.keys(found);
    if (keys.length === 1) return keys[0];
    var lang = primaryLangOf(item);
    if (lang === "zh") return "SC";
    if (lang === "ja") return "JP";
    if (lang === "ko") return "KR";
    return "";
  }
  function variantLangOf(item) {
    var v = variantOf(item);
    if (v === "TC") return "zh-TW";
    if (v === "HK") return "zh-HK";
    if (v === "JP") return "ja";
    if (v === "KR") return "ko";
    return "zh-CN";
  }
  // 只按 fontconfig 真正声明的语言显示中日韩样张行；zh_extra 只是字符集覆盖启发，
  // 不能据此给日/韩字体补中文行。
  function hasCjkOf(item) {
    return !!(item && (item.zh || item.ja || item.ko));
  }
  // 字体库排序：按安装时间（install_mtime 为字体文件落盘 ctime，新→旧）
  function sortFamilies(list) {
    var arr = list.slice();
    if (famSort === "time") {
      arr.sort(function (a, b) {
        var ta = a.install_mtime || 0, tb = b.install_mtime || 0;
        if (tb !== ta) return tb - ta;
        return a.family.toLowerCase() < b.family.toLowerCase() ? -1 : 1;
      });
    }
    return arr;
  }
  function famHit(item, q) {
    var lower = q.toLowerCase();
    if ((item.family || "").toLowerCase().indexOf(lower) >= 0) return true;
    var aliases = item.aliases || [];
    for (var i = 0; i < aliases.length; i++) {
      if (String(aliases[i] || "").toLowerCase().indexOf(lower) >= 0) return true;
    }
    return false;
  }

  // ---- 写请求：JSON.stringify + application/json；成功即用响应重渲染（pre.4 idiom）----

  function post(name, payload, okMsg, done) {
    if (busy) {
      // 并发请求被丢弃时控件可能已被乐观改动，立即拉回真实状态
      if (latest) renderAll(latest, true);
      setStatus("上一步操作进行中，已恢复控件状态");
      return;
    }
    busy = true;
    return fetch(api(name), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    }).then(function (res) {
      return res.text().then(function (txt) { return { status: res.status, txt: txt }; });
    }).then(function (r) {
      var data = null;
      try { data = JSON.parse(r.txt); } catch (e) { /* 非 JSON 响应（如网关层错误页） */ }
      if (data && data.error) {
        // 失败红字提示响应原文。以 error 键在场判失败：既有 RPC 拒绝返回
        // {"ok": false, ..., **payload} 会被 payload 的 ok:true 覆盖（面板 call()
        // 同款按 error 文本判定的口径）。
        setErr("操作失败：" + data.error);
        if (latest) renderAll(latest, true);  // 失败必须回滚乐观控件，避免 UI 与真实状态分叉
      } else if (data && data.ok === true) {
        renderAll(data);       // 即时生效：响应统一带最新状态矩阵
        renderZoneLib();       // 库的「＋/✓」跟着状态刷新（删除后取消勾选）
        setErr("");
        setStatus(okMsg || "已生效");
        if (done) done(data);
      } else {
        setErr("操作失败，请稍后重试。");
        if (latest) renderAll(latest, true);
      }
    }).catch(function (e) {
      setErr("操作失败，请稍后重试。");
      if (latest) renderAll(latest, true);
    }).then(function () {
      busy = false;
    });
  }

  // ---- 配置导出 / 导入（备份恢复）----
  // 导出复用 post 的鉴权与状态提示。export_config 响应带完整 payload，
  // post 内部 renderAll(data) 不会破坏面板；done 里再同步一次真实状态后下载。
  function exportConfig() {
    post("export_config", {}, "", function (data) {
      if (latest) renderAll(latest, true);
      try {
        var cfg = data && data.config;
        if (!cfg || typeof cfg !== "object") throw new Error("响应缺少 config");
        // 导出文件带 app/version 包装：与导入端校验 app 对应，导出→导入可原样往返
        var pack = { app: data.app, version: data.version, config: cfg };
        var blob = new Blob([JSON.stringify(pack, null, 2)], { type: "application/json" });
        var url = URL.createObjectURL(blob);
        var a = document.createElement("a");
        a.href = url;
        a.download = "DeckyFontPicker-config.json";
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(url); }, 0);
        setStatus(slotText("config.exported"));
      } catch (e) {
        setErr(slotText("config.exportFailed") + "：" + (e && e.message ? e.message : e));
      }
    });
  }

  // 导入：隐藏 file input → FileReader → JSON.parse → post("import_config", {config: obj})。
  // 成功由 post 用响应 payload 自动 renderAll 刷新；失败/解析错误走 setErr 红字提示。
  function importConfigFile(e) {
    var input = e.target;
    var file = input.files && input.files[0];
    input.value = "";  // 允许重复选同一个文件
    if (!file) return;
    var reader = new FileReader();
    reader.onload = function () {
      var obj;
      try { obj = JSON.parse(String(reader.result)); }
      catch (err) { setErr(slotText("config.badJson")); return; }
      post("import_config", { config: obj }, slotText("config.imported"), function (data) {
        if (data && data.backup) setStatus(slotText("config.importedBackup") + data.backup);
      });
    };
    reader.onerror = function () { setErr(slotText("config.readFailed")); };
    reader.readAsText(file);
  }

  // 手动刷新 DeckThemes class 翻译表：Steam 更新后旧槽 selector 失效时点按钮强制拉新表并重生成槽 CSS
  function refreshUiMap() {
    var btn = el("refreshMapBtn");
    if (!btn || btn.disabled) return;
    var label = btn.textContent;
    btn.disabled = true;
    btn.textContent = slotText("config.updatingMap");
    var p = post("refresh_translations", {}, "", function (data) {
      var t = (data && data.translations) || {};
      setStatus(slotText("config.mapUpdatedDetail")
        .replace("{aliases}", String(t.aliases || 0))
        .replace("{components}", String(t.components || 0)));
    });
    function restore() {
      btn.disabled = false;
      btn.textContent = label;
    }
    if (p && p.then) p.then(restore, restore);
    else restore();
  }

  // 复制日志：后端只读返回最新日志尾部，前端写剪贴板（与插件面板「复制日志」同源）
  function copyEditorLog() {
    var btn = el("copyLogBtn");
    if (btn && btn.disabled) return;
    if (btn) btn.disabled = true;
    var restore = function () { if (btn) btn.disabled = false; };
    fetch(api("get_recent_log"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}"
    }).then(function (res) {
      return res.json();
    }).then(function (data) {
      if (!data || data.ok === false || typeof data.text !== "string") {
        setErr(slotText("config.logFailed") + "：" + ((data && data.error) || slotText("config.logReadFail")));
        return;
      }
      var text = data.text || "";
      var done = function () {
        setErr("");
        setStatus(slotText("config.logCopied") + (data.file ? "（" + data.file + " · " + (data.lines || 0) + " 行）" : ""));
      };
      var fallback = function () {
        var area = document.createElement("textarea");
        area.value = text;
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.focus();
        area.select();
        var ok = false;
        try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
        document.body.removeChild(area);
        if (ok) done();
        else setErr(slotText("config.logFailed") + "：" + slotText("config.clipboardDenied"));
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done).catch(fallback);
      } else {
        fallback();
      }
    }).catch(function (e) {
      setErr(slotText("config.logFailed") + "：" + (e && e.message ? e.message : e));
    }).then(restore, restore);
  }

  // ---- 渲染 -------------------------------------------------------------- //

  // 面板同款口径（dist/index.js L1716/1733/1748/1766 对齐）：
  // preview_cache_mb 1-30 收敛，缺省 8。
  function previewCacheMbOf(data) {
    var mb = 8;
    if (typeof data.preview_cache_mb === "number") mb = Math.max(1, Math.min(30, data.preview_cache_mb | 0));
    return mb;
  }

  // 控件同步护栏：正在操作的控件不被稍后到达的 payload 拉回（force=true 用于失败回滚）
  function syncCheck(id, on) {
    var n = el(id);
    var force = arguments[2];
    if (force || document.activeElement !== n) n.checked = on;
  }

  function syncPvSlider(mb) {
    el("ctlPvCacheOut").textContent = mb + " MB";
    el("ctlPvCache").setAttribute("aria-valuetext", mb + " MB");
  }

  // 顶栏状态带：当前字体的应用状态（字体名在左栏槽位、数量在字体库标题，避免重复）
  function renderStrip(data) {
    var level = data.inject_level;
    var ok = level === "done" || level === "healed";
    var failed = level === "failed";
    // 分区（自定义槽）CSS 已生效且未被全局底座字体压制
    var slotActive = !!(data && data.region_mode && !data.base_active);
    el("stripDot").setAttribute("data-state", failed ? "failed" : ((slotActive || ok) ? "ok" : "idle"));
    if (slotActive) {
      el("stripState").textContent = failed ? "分区注入生效中（应用失败）" : "分区注入生效中";
    } else {
      el("stripState").textContent = failed ? "应用失败" : (ok ? "已应用" : "尚未应用");
    }
  }

  function renderAll(data, force) {
    latest = data;
    renderStrip(data);
    // 槽位行（当前选中显示全名，§2.5.6「另一处完整呈现」路线）
    el("latinVal").textContent = data.family || "未选择";
    el("cjkVal").textContent = data.family_cjk || "跟随系统";
    // 关闭「按语言注入」时只有一个全局字体槽（全部语言共用）；开启时才是西文槽 + 中日韩槽
    el("cjkSlot").hidden = !data.cjk_split;
    // 未分槽时标题已经是「全局字体」，不再重复显示槽位小字；分槽时保留「西文槽」区分
    el("latinLabel").hidden = !data.cjk_split;
    // face 缓存滑块同步（不拉回正在拖动的控件；失败回滚时 force 强制同步）
    var slider = el("faceCache");
    if (force || document.activeElement !== slider) {
      var mb = 256;
      if (typeof data.face_cache_mb === "number") mb = data.face_cache_mb;
      slider.value = String(mb);
      syncSlider(mb);
    }
    // 「按语言注入」开关与档位控件同步（D6 返工：面板 set_split_options 全集，护栏同款）
    syncCheck("ctlSplit", !!data.cjk_split, force);
    syncCheck("ctlSynth", data.synth_weight_none !== false, force);  // 缺省=开（后端口径）
    syncCheck("ctlItalic", !!data.italic, force);  // 缺省=关
    syncCheck("ctlAutoMap", !!data.auto_update_map, force);  // 缺省=关
    // 预览卡与注入同口径消费禁合成开关：开=只有真实字重面参与匹配，关=允许合成
    document.body.classList.toggle("allow-synth", data.synth_weight_none === false);
    var specBox = document.querySelector(".specimen");
    if (specBox) specBox.classList.toggle("is-italic", !!data.italic);
    var pvMb = previewCacheMbOf(data);
    if (force || document.activeElement !== el("ctlPvCache")) {
      el("ctlPvCache").value = String(pvMb);
      syncPvSlider(pvMb);
    }
    renderFamList();
    renderPreview(data);
    renderRegionView(data);
  }

  // 点选列表字体 → 右侧样张切到该字体（不改注入，仅预览）
  function previewFamily(family) {
    pvPick = family;
    var prev = el("famList").querySelector(".fam-row.previewed");
    if (prev) prev.classList.remove("previewed");
    if (famRowMap[family]) famRowMap[family].classList.add("previewed");
    if (latest) renderPreview(latest);
  }

  // 设西文 / 设中日韩 成功后：预览回到新注入的字体，避免停在点选预览上
  function afterApply() {
    pvPick = null;
    if (latest) {
      renderFamList();
      renderPreview(latest);
    }
  }

  // ---- 字体库行样张：滚进视口的行才按需加载该字体的预览子集（400 + 有则 700）----

  function loadFaceOnce(cssName, url, mime, weight, family) {
    var key = family + "|" + weight;
    if (pvFaceDone[key]) return Promise.resolve(true);
    return loadFace(cssName, url, mime, weight).then(function () {
      pvFaceDone[key] = true;
      return true;
    });
  }

  // 族名行只按字体默认命中的字重显示（常规 400，不做字重合成）。
  function applySampleFont(family) {
    var st = sampleState[family];
    if (!st || st.status !== "ready") return;
    var css = "'" + st.cssName + "', var(--font-ui)";
    var rows = sampleRows[family] || [];
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i];
      r.name.style.fontFamily = css;
      r.latin.style.fontFamily = css;
      if (r.cjk) r.cjk.style.fontFamily = css;
    }
  }

  function pumpSampleQueue() {
    while (sampleActive < SAMPLE_MAX_PARALLEL && sampleQueue.length > 0) {
      loadSampleFont(sampleQueue.shift());
    }
  }

  function loadSampleFont(family) {
    var st = sampleState[family];
    if (!st || st.status !== "loading" || st.started) return;
    st.started = true;
    sampleActive += 1;
    fetch(api("preview_font"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ family: family })
    }).then(function (res) {
      return res.text();
    }).then(function (txt) {
      var data = null;
      try { data = JSON.parse(txt); } catch (e) { /* 非 JSON 响应 */ }
      if (!data || data.ok !== true || typeof data.url !== "string") {
        throw new Error("no preview");
      }
      // 按真实字重注册全部面（400/500/600/700…），600 请求才能命中最近的真面。
      // 旧后端只给 url/bold_url 时退化为 400 + 700 两条。
      var faceList = (Array.isArray(data.faces) && data.faces.length)
        ? data.faces
        : [{ weight: 400, url: data.url, mime: data.mime }].concat(
            data.bold_url ? [{ weight: 700, url: data.bold_url, mime: data.bold_mime }] : []);
      var jobs = faceList.map(function (f) {
        return loadFaceOnce(st.cssName, f.url, f.mime, f.weight, family)
          .catch(function () { return false; });  // 单字重失败不拖垮其它面
      });
      return Promise.all(jobs).then(function () {
        st.status = "ready";
        applySampleFont(family);
      });
    }).catch(function () {
      st.status = "fail";  // 无样张字形等预期失败：保留回退字体显示，不再重试
    }).then(function () {
      sampleActive -= 1;
      pumpSampleQueue();
    });
  }

  function requestSampleFont(family) {
    if (!family || sampleState[family]) return;
    sampleState[family] = { status: "loading", cssName: faceNameOf(family), bold: false };
    sampleQueue.push(family);
    pumpSampleQueue();
  }

  // 中日韩样张：按字体地区变体取文本；SC/HK/TC/JP/KR 分别命中，
  // 繁体与香港都用繁体字样张，不再统一用简体。
  function cjkSampleOf(item) {
    var v = variantOf(item);
    if (v === "TC" || v === "HK") return SAMPLE_ZH_T;
    if (v === "JP") return SAMPLE_JA;
    if (v === "KR") return SAMPLE_KO;
    return SAMPLE_ZH;
  }

  // 行壳：虚拟列表复用同一批节点，只在绑定到不同字体或状态变化时重建内容
  function makeFamRowShell(withSamples) {
    var row = node("div", "fam-row");
    row.setAttribute("role", "listitem");
    if (withSamples) row.classList.add("fam-row--samples");
    return row;
  }

  // 填充行内容；isProbe=true 时只用于测量行高，不注册样张、不发预览请求
  function fillFamRow(row, item, favorites, currentLatin, currentCjk, previewed, withSamples, isProbe) {
    row.textContent = "";
    row.classList.toggle("previewed", !!previewed);
    row.classList.toggle("fam-row--samples", !!withSamples);
    if (withSamples) row.setAttribute("data-fam", item.family);
    else row.removeAttribute("data-fam");
    var star = node("button", "star");
    star.type = "button";
    var fav = favorites.indexOf(item.family) >= 0;
    star.setAttribute("aria-pressed", fav ? "true" : "false");
    star.setAttribute("aria-label", (fav ? "取消收藏 " : "收藏 ") + item.family);
    star.textContent = fav ? "★" : "☆";
    star.addEventListener("click", function () {
      post("toggle_favorite", { family: item.family },
        fav ? "已取消收藏 " + item.family : "已收藏 " + item.family);
    });
    row.appendChild(star);
    // 族名用该字体自身渲染（字体族名即样张）；全名留在 DOM（§2.5.6）
    var name = node("button", "fam-name", item.family);
    name.type = "button";
    name.setAttribute("aria-label", "预览 " + item.family);
    name.title = "点击在右侧预览 " + item.family;
    name.style.fontFamily = cssFamily(item.family);
    name.addEventListener("click", function () { previewFamily(item.family); });
    row.appendChild(name);
    var tags = node("span", "fam-tags");
    if (item.zh || item.zh_extra) tags.appendChild(node("span", "badge", "中"));
    if (item.ja) tags.appendChild(node("span", "badge", "日"));
    if (item.ko) tags.appendChild(node("span", "badge", "韩"));
    if (item.mono) tags.appendChild(node("span", "badge", "等宽"));
    // 粗体标签：按后端真实注册面判定（has_bold = 存在 >=600 的面），与面板同口径
    tags.appendChild(node("span", "badge", item.has_bold ? "有粗体" : "无粗体"));
    var actions = node("span", "fam-actions");
    if (latest && latest.cjk_split) {
      // 分槽开启：两个槽位各自有动作，语义与面板「应用西文 / 中日韩」一致
      var bLatin = node("button", "ghost", "设西文");
      bLatin.type = "button";
      bLatin.setAttribute("aria-label", "把 " + item.family + " 设为西文槽");
      if (item.family === currentLatin) bLatin.disabled = true;
      bLatin.addEventListener("click", function () {
        post("set_font", { family: item.family }, "已设置西文槽：" + item.family, afterApply);
      });
      actions.appendChild(bLatin);
      var bCjk = node("button", "ghost", "设中日韩");
      bCjk.type = "button";
      bCjk.setAttribute("aria-label", "把 " + item.family + " 设为中日韩槽字体");
      if (item.family === currentCjk) bCjk.disabled = true;
      bCjk.addEventListener("click", function () {
        post("set_cjk_font", { family: item.family }, "已设置中日韩槽：" + item.family, afterApply);
      });
      actions.appendChild(bCjk);
    } else {
      // 分槽关闭：只有一个全局字体，动作是整体应用（set_font），不提西文/中日韩
      var bApply = node("button", "ghost", "应用");
      bApply.type = "button";
      bApply.setAttribute("aria-label", "把 " + item.family + " 应用为全局字体（全部语言）");
      if (item.family === currentLatin) bApply.disabled = true;
      bApply.addEventListener("click", function () {
        post("set_font", { family: item.family }, "已应用全局字体：" + item.family, afterApply);
      });
      actions.appendChild(bApply);
    }
    row.appendChild(actions);
    if (!withSamples) {
      row.appendChild(tags);
      return;
    }
    // 第二、三行样张：西文 + 中日韩；无中日韩字形时标签跟在西文行尾，
    // 不额外占行（标签区含语言/等宽/粗体，随行复用重建）
    var samples = node("div", "fam-samples");
    var latin = node("span", "fam-sample fam-sample--latin");
    var latinText = node("span", "fam-sample__text", SAMPLE_EN);
    latinText.setAttribute("aria-hidden", "true");
    latin.appendChild(latinText);
    latin.style.fontFamily = cssFamily(item.family);
    samples.appendChild(latin);
    var cjk = null;
    if (hasCjkOf(item)) {
      cjk = node("span", "fam-sample fam-sample--cjk");
      var cjkText = node("span", "fam-sample__text", cjkSampleOf(item));
      cjkText.setAttribute("aria-hidden", "true");
      cjk.setAttribute("lang", variantLangOf(item));
      cjk.style.fontFamily = cssFamily(item.family);
      cjk.appendChild(cjkText);
      cjk.appendChild(tags);
      samples.appendChild(cjk);
    } else {
      latin.appendChild(tags);
    }
    row.appendChild(samples);
    if (isProbe) return;  // 测量探针不进入样张状态机
    if (row.__fam && row.__fam !== item.family && sampleRows[row.__fam]) {
      sampleRows[row.__fam] = [];  // 行被复用给别的字体，清掉旧绑定
    }
    row.__fam = item.family;
    var entry = { name: name, latin: latin, cjk: cjk };
    sampleRows[item.family] = [entry];  // 每族只保留当前行的一份引用
    if (sampleState[item.family] && sampleState[item.family].status === "ready") {
      applySampleFont(item.family);
    }
    requestSampleFont(item.family);  // 只对已渲染（视口附近）的行发请求
  }

  function famRow(item, favorites, currentLatin, currentCjk, previewed, withSamples) {
    var row = makeFamRowShell(withSamples);
    row.addEventListener("click", function (event) {
      if (event.target.closest("button")) return;  // 星标/族名/设西文/设中日韩 各自处理
      previewFamily(item.family);
    });
    fillFamRow(row, item, favorites, currentLatin, currentCjk, previewed, withSamples, false);
    return row;
  }

  // ---- 字体库虚拟列表：只渲染视口附近的行，滚动复用节点，行高按内容测得后固定 ----
  var famUserScrolled = false;  // 用户手动滚动过才在重渲染后恢复位置
  var famScrollProgram = false;  // 程序恢复滚动时区分 scroll 事件
  var famIgnoreScrollUntil = 0;   // 程序滚动后短暂忽略 scroll 事件
  var famItems = [];              // 当前筛选/排序/搜索后的条目
  var famPool = [];               // 已回收待复用的行节点
  var famMetrics = { w: -1, cols: 0, colW: 0, rowH: 0, type: "" };
  var famPendingRestore = null;   // 重构列表时要恢复的 scrollTop
  var famWindowRaf = 0;
  var FAM_BUFFER_ROWS = 2;        // 视口上下各多渲染几行

  function famTrackEl() {
    var listEl = el("famList");
    var track = listEl.firstChild;
    if (!track || track.className !== "fam-track") {
      listEl.textContent = "";
      track = node("div", "fam-track");
      track.setAttribute("role", "presentation");
      listEl.appendChild(track);
    }
    return track;
  }

  // 列宽下限与 .fam-list 的 minmax(min(100%, 20rem)) 对齐（按根字号折算 rem）
  function famColMinPx() {
    var fs = parseFloat(getComputedStyle(document.documentElement).fontSize);
    return (fs > 0 ? fs : 16) * 20;
  }

  // 用隐藏探针行实测当前宽度下的行高。全部/收藏/历史是混合集合：
  // 西文行只有西文样张（两行），CJK 行多一条中日韩样张（三行）。
  // 必须同时量两种结构取最大高度，否则会拿西文行高去套 CJK 行，
  // 第三行文字会越过固定行高和行底边框，出现分割线横穿文字。
  function measureFamRowH(colW) {
    var track = famTrackEl();
    var probes = famItems.length ? [famItems[0]] : [];
    for (var i = 0; i < famItems.length; i++) {
      if (primaryLangOf(famItems[i]) !== "latin") {
        if (probes[0] !== famItems[i]) probes.push(famItems[i]);
        break;
      }
    }
    var maxH = 0;
    for (var j = 0; j < probes.length; j++) {
      var probe = makeFamRowShell(true);
      probe.style.cssText = "position:absolute;visibility:hidden;left:0;top:0;width:" + colW + "px";
      fillFamRow(probe, probes[j], latest.favorites || [], latest.family, latest.family_cjk,
                 false, true, true);
      track.appendChild(probe);
      var h = probe.getBoundingClientRect().height;
      track.removeChild(probe);
      if (h > maxH) maxH = h;
    }
    return maxH;
  }

  function scheduleFamWindow() {
    if (famWindowRaf) return;
    famWindowRaf = requestAnimationFrame(function () {
      famWindowRaf = 0;
      renderFamWindow();
    });
  }

  function makeVirtualFamRow() {
    var row = makeFamRowShell(true);
    row.addEventListener("click", function (event) {
      if (event.target.closest("button")) return;
      if (row.__fam) previewFamily(row.__fam);
    });
    return row;
  }

  function renderFamWindow() {
    if (!latest) return;
    var listEl = el("famList");
    var track = famTrackEl();
    var w = listEl.clientWidth;
    if (w <= 0) return;  // 面板尚未布局，等 ResizeObserver 再来
    var n = famItems.length;
    // 行结构类型：latin=仅西文两行；cjk=三行；mixed=两者混排（全部/历史/收藏）
    var type = famLang === "latin" ? "latin" :
               (famLang === "cjk" ? "cjk" : "mixed");
    // 宽度/类型变化，或上次在 0 结果时把行高缓存成了 0（n>0 仍为 0）时重测；
    // 否则同语言从“0 结果”再搜到结果会一直按 0 行高渲染，列表空白。
    if (w !== famMetrics.w || type !== famMetrics.type || (n > 0 && famMetrics.rowH <= 0)) {
      var cols = Math.max(1, Math.floor(w / famColMinPx()));
      var colW = w / cols;
      var rowH = n ? measureFamRowH(colW) : 0;
      famMetrics = { w: w, cols: cols, colW: colW, rowH: rowH, type: type };
    }
    var cols2 = famMetrics.cols;
    var colW2 = famMetrics.colW;
    var rowH2 = famMetrics.rowH;
    var totalRows = rowH2 > 0 ? Math.ceil(n / cols2) : 0;
    var totalH = totalRows * rowH2;
    track.style.height = totalH + "px";
    // 与 E 一致：用户滚动过才恢复原位置，否则回到顶部；超出新内容高度时钳到末尾
    var st = famPendingRestore != null ? famPendingRestore : listEl.scrollTop;
    famPendingRestore = null;
    if (!famUserScrolled) st = 0;
    var maxScroll = Math.max(0, totalH - listEl.clientHeight);
    if (st > maxScroll) st = maxScroll;
    if (st < 0) st = 0;
    if (Math.abs(listEl.scrollTop - st) > 0.5) {
      famScrollProgram = true;
      famIgnoreScrollUntil = performance.now() + 120;
      listEl.scrollTop = st;
      famScrollProgram = false;
    }
    if (rowH2 <= 0) {
      renderFamRange(0, 0, cols2, colW2, rowH2);
      return;
    }
    var firstRow = Math.floor(listEl.scrollTop / rowH2);
    var visRows = Math.ceil(listEl.clientHeight / rowH2) + 1;
    var startRow = Math.max(0, firstRow - FAM_BUFFER_ROWS);
    var endRow = Math.min(totalRows, firstRow + visRows + FAM_BUFFER_ROWS);
    renderFamRange(startRow * cols2, Math.min(n, endRow * cols2), cols2, colW2, rowH2);
  }

  // 渲染 [start, end) 区间：保留仍在视口内的行节点，只新建/回收边界行
  function renderFamRange(start, end, cols, colW, rowH) {
    var track = famTrackEl();
    var favorites = latest.favorites || [];
    var marked = pvPick || latest.family;
    var sig = JSON.stringify(favorites) + "|" + latest.family + "|" + latest.family_cjk +
      "|" + (latest.cjk_split ? 1 : 0);
    var keep = {};
    for (var i = start; i < end; i++) keep[famItems[i].family] = true;
    for (var fam in famRowMap) {
      if (!Object.prototype.hasOwnProperty.call(famRowMap, fam) || keep[fam]) continue;
      var gone = famRowMap[fam];
      if (gone.parentNode) gone.parentNode.removeChild(gone);
      if (sampleRows[fam]) sampleRows[fam] = [];
      gone.__fam = null;
      gone.__sig = null;
      gone.__prev = null;
      famPool.push(gone);
      delete famRowMap[fam];
    }
    for (var j = start; j < end; j++) {
      var item = famItems[j];
      var row = famRowMap[item.family];
      if (!row) {
        row = famPool.pop() || makeVirtualFamRow();
        fillFamRow(row, item, favorites, latest.family, latest.family_cjk,
                   item.family === marked, true, false);
        row.__sig = sig;
        famRowMap[item.family] = row;
      } else if (row.__sig !== sig) {
        fillFamRow(row, item, favorites, latest.family, latest.family_cjk,
                   item.family === marked, true, false);
        row.__sig = sig;
      }
      var wantPrev = item.family === marked;
      if (row.__prev !== wantPrev) {
        row.classList.toggle("previewed", wantPrev);
        row.__prev = wantPrev;
      }
      row.style.position = "absolute";
      row.style.left = ((j % cols) * colW) + "px";
      row.style.top = (Math.floor(j / cols) * rowH) + "px";
      row.style.width = colW + "px";
      row.style.height = rowH + "px";
      if (row.parentNode !== track) track.appendChild(row);
    }
  }

  function renderFamList() {
    if (!latest) return;
    var listEl = el("famList");
    var all = latest.families || [];
    var families;
    if (famLang === "all") {
      families = sortFamilies(all);
    } else if (famLang === "history" || famLang === "favorites") {
      // 收藏/历史是真实 state 集合：收藏来自行内星标（toggle_favorite），历史来自 set_font 记账
      var allowed = Object.create(null);
      var source = famLang === "history" ? (latest.history || []) : (latest.favorites || []);
      for (var s = 0; s < source.length; s++) allowed[source[s]] = true;
      families = sortFamilies(all.filter(function (item) { return !!allowed[item.family]; }));
    } else if (famLang === "cjk") {
      // 入口合并为一个 CJK，但底层仍按 primaryLangOf 的 zh/ja/ko 三语判定
      families = sortFamilies(all.filter(function (item) {
        var lang = primaryLangOf(item);
        return lang === "zh" || lang === "ja" || lang === "ko";
      }));
    } else {
      families = sortFamilies(all.filter(function (item) {
        return primaryLangOf(item) === famLang;
      }));
    }
    var q = el("search").value.trim();
    famItems = [];
    for (var i = 0; i < families.length; i++) {
      if (q && !famHit(families[i], q)) continue;
      famItems.push(families[i]);
    }
    el("famCount").textContent = q
      ? "找到 " + famItems.length + " 个 / 共 " + families.length + " 个"
      : families.length + " 个字体族";
    famPendingRestore = famUserScrolled ? listEl.scrollTop : 0;
    scheduleFamWindow();
  }

  // ---- 预览卡：get_preview_font → FontFace 加载样张（URL 相对路径拼 origin）----
  // 预览不走 post()：RPC 预期失败（无样张字形等）照面板口径优雅回退显示，
  // 红字错误条只留给路由层 / HTTP 层故障；成功回包也带最新状态矩阵，一并重渲染
  // （renderAll → renderPreview 会因 pvKey 命中直接返回，不重复加载）。

  function loadFace(cssName, url, mime, weight, style) {
    var abs = absUrl(url);
    if (!abs) return Promise.reject(new Error("样张 URL 无效"));
    var fmt = MIME_FORMAT[mime] || "truetype";
    var desc = { weight: String(weight) };
    if (style && style !== "normal") desc.style = style;
    var face = new FontFace(cssName, "url(" + abs + ") format('" + fmt + "')", desc);
    return face.load().then(function (loaded) {
      document.fonts.add(loaded);
      return true;
    });
  }

  // 每个 family 一个独立 FontFace 族名：点选切换时不会互相覆盖
  function faceNameOf(family) {
    if (!pvFaceNames[family]) {
      pvFaceSeq += 1;
      pvFaceNames[family] = PV_FAMILY + pvFaceSeq;
    }
    return pvFaceNames[family];
  }

  function pvSetFaces(on, cssName) {
    ["pvLine400", "pvLine700", "pvLinesJa", "pvLinesKo"].forEach(function (id) {
      el(id).style.fontFamily = on ? "'" + cssName + "', var(--font-ui)" : "";
    });
  }

  function famItemOf(family) {
    for (var i = 0; i < famItems.length; i++) {
      if (famItems[i].family === family) return famItems[i];
    }
    return null;
  }
  function cjkSampleForFamily(family) {
    var item = famItemOf(family);
    return item ? cjkSampleOf(item) : cjkSampleOf({ family: family });
  }
  function variantLangForFamily(family) {
    var item = famItemOf(family);
    return variantLangOf(item || { family: family });
  }
  function pvSamples(family) {
    el("pvLine400").textContent = SAMPLE_EN;
    el("pvLine700").textContent = family ? cjkSampleForFamily(family) : SAMPLE_ZH;
    el("pvLine700").setAttribute("lang", family ? variantLangForFamily(family) : "zh-CN");
    el("pvLinesJa").textContent = SAMPLE_JA;
    el("pvLinesKo").textContent = SAMPLE_KO;
  }

  function renderPreview(data) {
    // 点选字体优先，否则跟随当前注入（首次进入默认展示注入字体）
    var family = pvPick || data.family;
    var pvFamily = el("pvFamily");
    var pvTitle = el("pvTitle");
    var pvStateBox = el("pvState").parentNode;
    pvFamily.textContent = "";
    if (!family) {
      pvKey = null;
      pvSetFaces(false);
      pvSamples(family);
      // 未注入时标题显示实际生效的系统 UI 字体（fontconfig 可能重定向到其他字体）
      var effective = String(data.effective_font || "").trim();
      pvTitle.textContent = effective || "系统字体";
      el("pvState").textContent = "";
      pvStateBox.hidden = true;
      el("pvProgress").hidden = true;
      return;
    }
    // 标题 = 选中的字体名称（不再固定显示「实时样张」）
    pvTitle.textContent = family;
    pvStateBox.hidden = false;
    var pickNote = (pvPick && pvPick !== data.family) ? "尚未应用（仅预览）" : "";
    pvFamily.textContent = pickNote;
    if (pvKey === family) return;  // 该字体的样张已就绪/在途
    pvKey = family;
    var cssName = faceNameOf(family);
    el("pvState").textContent = "样张准备中…";
    el("pvProgress").hidden = false;
    fetch(api("preview_font"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ family: family, italic: true })
    }).then(function (res) {
      return res.text().then(function (txt) { return { status: res.status, txt: txt }; });
    }).then(function (r) {
      if (pvKey !== family) return;  // 期间已切换到别的字体，丢弃过期回包
      var data2 = null;
      try { data2 = JSON.parse(r.txt); } catch (e) { /* 非 JSON 响应 */ }
      if (!data2) {
        pvSetFaces(false);
        pvSamples(family);
        el("pvState").textContent = "样张加载失败，暂用系统字体显示。";
        el("pvProgress").hidden = true;
        return;
      }
      renderAll(data2);  // 回包带最新状态矩阵，一并重渲染（pvKey 命中不再进入加载）
      if (data2.url) {
        el("pvState").textContent = "样张字体加载中…";
        var jobs = [];
        function addFace(url, mime, weight, style) {
          var key = family + "|" + weight + (style === "italic" ? "|italic" : "");
          if (pvFaceDone[key]) return;
          jobs.push(loadFace(cssName, url, mime, weight, style).then(function () {
            pvFaceDone[key] = true;
          }).catch(function () { /* 单字重失败不影响其它面 */ }));
        }
        var cardFaces = (Array.isArray(data2.faces) && data2.faces.length)
          ? data2.faces
          : [{ weight: 400, url: data2.url, mime: data2.mime }].concat(
              data2.bold_url ? [{ weight: 700, url: data2.bold_url, mime: data2.bold_mime }] : []);
        cardFaces.forEach(function (f) { addFace(f.url, f.mime, f.weight); });
        (Array.isArray(data2.italic_faces) ? data2.italic_faces : []).forEach(function (f) {
          addFace(f.url, f.mime, f.weight, "italic");
        });
        Promise.all(jobs).then(function () {
          if (pvKey !== family) return;
          pvSetFaces(true, cssName);
          pvSamples(family);
          el("pvState").textContent = "样张已就绪。";
        }).catch(function (e) {
          if (pvKey !== family) return;
          pvSetFaces(false);
          pvSamples(family);
          el("pvState").textContent = "样张字体加载失败，用回退字体显示。";
        });
      } else {
        // RPC 预期失败（无样张字形 / 非系统字体等）：照面板口径优雅回退，不进错误条
        pvSetFaces(false);
        pvSamples(family);
        el("pvState").textContent = "该字体不含样张字符或准备失败，用回退字体显示。";
      }
    }).catch(function (e) {
      if (pvKey !== family) return;
      pvSetFaces(false);
      pvSamples(family);
      el("pvState").textContent = "样张加载失败，暂用系统字体显示。";
      setErr("样张加载失败，请稍后重试。");
    }).then(function () {
      if (pvKey === family) el("pvProgress").hidden = true;
    });
  }

  // ---- 自定义槽视图：槽卡片列表 + 内嵌预览 ------------------------------- //

  var REGION_PAGES = [
    { id: "default", name: "默认页" },
    { id: "main", name: "首页" },
    { id: "menu", name: "主菜单" },
    { id: "qam", name: "快捷访问" },
    { id: "toast", name: "通知弹窗" },
    { id: "shell", name: "壳层" },
    { id: "unknown", name: "未确认" }
  ];
  var REGION_PAGE_BY_ID = {};
  REGION_PAGES.forEach(function (p) { REGION_PAGE_BY_ID[p.id] = p; });

  var SLOT_BUILTIN_IDS = ["builtin_body"];
  var SLOT_NATIVE = "Steam 原生";

  // 内嵌预览样本文案：只显示真实界面文案（实机 observed / 预设 note），不再用虚构的通用样张。
  // 按槽 id：旧内置槽保留拉丁 / 中文两段实测样张。
  var SLOT_SAMPLE = {
    builtin_body: { latin: "Last played today", cjk: "上次游玩：今天 09:12" },
    slot_game_title: { latin: "Elden Ring", cjk: "艾尔登法环" },
    slot_game_time: { latin: "Last played today", cjk: "上次游玩：今天" },
    slot_button_text: { latin: "PLAY / OK / Cancel", cjk: "开始 / 确定 / 取消" },
    slot_hotkey_hint: { latin: "F1  Enter  ESC", cjk: "快捷键提示" },
    slot_qam_panel_title: { latin: "Quick Settings", cjk: "快速设置" },
    slot_qam_setting_label: { latin: "Flight Mode / Wi-Fi", cjk: "飞行模式 / 无线网络" },
    slot_qam_group_title: { latin: "Audio / Other", cjk: "音频 / 其他" },
    slot_toast_empty: { latin: "No new notifications", cjk: "没有新通知" },
    slot_bigpic_button: { latin: "Smaller / Larger font", cjk: "更小 / 更大字体" }
  };
  // 按槽名：当前槽的真实界面文字（实测 observed）。写死在本地，
  // 不依赖异步加载的预设库，刷新 / 切换时文案不会跳变。
  var SLOT_SAMPLE_BY_NAME = {
    "游戏标题": "Slay the Spire",
    "卡片副标题": "过去两周：49.9 小时",
    "游戏时长": "游戏时间：1,862.9 小时",
    "按钮文字": "开始游戏",
    "快捷键提示": "F1 / Enter / Esc",
    "最后运行日期": "最后运行日期 昨天",
    "整页字体": "上次游玩：今天 09:12",
    "顶栏时钟": "20:17",
    "底栏提示文字": "菜单 / 选项 / 选择 / 返回"
  };

  // i18n（spec §7）：当前语言 → en → key。当前 html lang=zh-CN，en 首版放占位。
  var SLOT_I18N = {
    "zh-CN": {
      "slot.title": "自定义槽", "slot.add": "添加自定义槽", "slot.addFromPreset": "从预设库添加",
      "slot.migrate": "从旧配置迁移", "slot.rollback": "回滚到旧配置", "slot.rebuildBuiltin": "一键重建内置槽",
      "slot.name": "名称", "slot.enabled": "启用", "slot.selector": "selector",
      "slot.selectorEdit": "编辑 selector", "slot.selectorHint": "每行一条 CSS selector；逗号分隔的列表会在生成时逐项拆分。禁止 { } ; @ 等规则注入字符。",
      "slot.selectorEmpty": "暂无 selector（该槽不会生成规则）", "slot.selectorInsert": "插入预设",
      "slot.fontLatin": "西文", "slot.fontCjk": "中日韩", "slot.chooseFont": "选择字体", "slot.clearFont": "清除", "slot.clearFontFor": "清除{0}",
      "slot.priority": "优先级", "slot.descendants": "包含后代", "slot.pageScope": "页面作用域",
      "slot.scriptSplit": "本槽脚本覆盖", "slot.inherit": "继承全局", "slot.splitOn": "分脚本", "slot.splitOff": "不分脚本",
      "slot.italic": "斜体", "italic": "斜体", "subItalic": "斜体",
      "slot.builtin": "内置", "slot.origin.preset": "预设", "slot.origin.user": "自建", "slot.origin.migrated": "迁移",
      "slot.verify.precise": "精确命中", "slot.verify.mishit": "误伤候选", "slot.verify.unverified": "未验证",
      "slot.baseSuppressed": "全局字体压制中", "slot.native": "Steam 原生", "slot.empty": "还没有槽，添加一个或先从预设库选择。",
      "slot.moveUp": "上移", "slot.moveDown": "下移", "slot.delete": "删除",
      "slot.deleteConfirm": "确定删除这个槽？可从右侧区域库重新添加。",
      "slot.rollbackConfirm": "确定回滚到旧配置？这会删除所有自定义槽，旧 regions 配置将重新生效。",
      "slot.resetAll": "重置所有页面", "slot.resetPage": "重置本页",
      "slot.resetAllDone": "已重置所有页面槽字体，全局字体保留",
      "slot.resetPageDone": "已重置本页槽字体", "slot.resetDefault": "重置默认", "slot.resetDefaultDone": "已重置默认页字体",
      "slot.defaultTitle": "默认字体",
      "slot.defaultHint": "默认页只配置一套默认字体：其他页面的槽位未设置某脚本字体时跟随这里的设置；槽自身已设置的字体会覆盖默认，未设置的脚本继续跟随默认。",
      "slot.defaultInherited": "跟随默认页字体",
      "slot.preview": "预览", "slot.advanced": "高级", "slot.hideAdvanced": "收起高级",
      "slot.selectorCount": "共 {n} 条", "slot.selectorInvalid": "含非法字符 { } ; @，已忽略该行",
      "slot.presetTitle": "从预设库添加", "slot.presetAdd": "添加所选", "slot.presetHint": "预设来自实测证据，默认不启用；添加后可自行调整。",
      "zoneLib.title": "注入区域库", "zoneLib.hint": "点击 ＋ 添加到槽列表，添加后在左侧卡片查看与预览", "zoneLib.hintPage": " 的注入区域，点 ＋ 加入", "zoneLib.emptyPage": "此页面暂无可用区域预设",
      "zoneLib.add": "＋", "zoneLib.added": "✓", "zoneLib.empty": "暂无可用区域预设", "zoneLib.groupAny": "通用",
      "zoneLib.defaultHint": "默认页只配置默认字体", "zoneLib.defaultEmpty": "默认页只配置默认字体，无需添加槽位",
      "slot.allPages": "所有页面", "slot.save": "保存", "slot.cancel": "取消", "slot.addDone": "已添加槽",
      "err.badSlotId": "槽 id 非法", "err.builtinImmutable": "内置槽不可变",
      "err.emptySelector": "selector 不能为空", "err.badPageScope": "页面作用域非法",
      "config.export": "导出配置", "config.import": "导入配置",
      "config.exportTip": "导出收藏 / 历史 / 字体等用户配置到 JSON 文件",
      "config.importTip": "从 JSON 备份恢复用户配置（导入前自动备份当前配置）",
      "config.exported": "配置已导出", "config.imported": "配置已导入",
      "config.importedBackup": "配置已导入，原配置已备份到 ",
      "config.exportFailed": "导出配置失败", "config.badJson": "配置文件解析失败：不是合法 JSON",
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
      "config.clipboardDenied": "剪贴板不可用"
    },
    "en": {
      "slot.title": "Custom slots", "slot.add": "Add custom slot", "slot.addFromPreset": "Add from presets",
      "slot.migrate": "Migrate old config", "slot.rollback": "Roll back to old config", "slot.rebuildBuiltin": "Rebuild built-in slots",
      "slot.name": "Name", "slot.enabled": "Enabled", "slot.selector": "selector",
      "slot.selectorEdit": "Edit selectors", "slot.selectorHint": "One CSS selector per line. Rule-injection chars { } ; @ are rejected.",
      "slot.selectorEmpty": "No selectors (this slot emits no rules)", "slot.selectorInsert": "Insert preset",
      "slot.fontLatin": "Latin", "slot.fontCjk": "CJK", "slot.chooseFont": "Choose font", "slot.clearFont": "Clear", "slot.clearFontFor": "Clear {0}",
      "slot.priority": "Priority", "slot.descendants": "Include descendants", "slot.pageScope": "Page scope",
      "slot.scriptSplit": "Script override", "slot.inherit": "Inherit global", "slot.splitOn": "Split scripts", "slot.splitOff": "No split",
      "slot.italic": "Italic", "italic": "Italic", "subItalic": "Italic",
      "slot.builtin": "Built-in", "slot.origin.preset": "Preset", "slot.origin.user": "Custom", "slot.origin.migrated": "Migrated",
      "slot.verify.precise": "Precise", "slot.verify.mishit": "Mis-hit", "slot.verify.unverified": "Unverified",
      "slot.baseSuppressed": "Suppressed by global font", "slot.native": "Steam native", "slot.empty": "No slots yet. Add one or pick from presets.",
      "slot.moveUp": "Move up", "slot.moveDown": "Move down", "slot.delete": "Delete",
      "slot.deleteConfirm": "Delete this slot? You can add it again from the zone library.",
      "slot.rollbackConfirm": "Roll back to old config? All custom slots will be removed.",
      "slot.resetAll": "Reset all pages", "slot.resetPage": "Reset page",
      "slot.resetAllDone": "All page slot fonts reset; global font kept",
      "slot.resetPageDone": "This page's slot fonts reset", "slot.resetDefault": "Reset default", "slot.resetDefaultDone": "Default page fonts reset",
      "slot.defaultTitle": "Default fonts",
      "slot.defaultHint": "The Default page holds one set of default fonts: slots on other pages inherit it for any script left unset; a slot's own font overrides the default, while unset scripts still follow it.",
      "slot.defaultInherited": "Inherited from Default page",
      "slot.preview": "Preview", "slot.advanced": "Advanced", "slot.hideAdvanced": "Hide advanced",
      "slot.selectorCount": "{n} total", "slot.selectorInvalid": "Line ignored: illegal chars { } ; @",
      "slot.presetTitle": "Add from presets", "slot.presetAdd": "Add selected", "slot.presetHint": "Presets come from verified evidence and are disabled by default.",
      "zoneLib.title": "Injection zone library", "zoneLib.hint": "Click + to add a slot; view and preview it in the card after adding", "zoneLib.hintPage": " zones, click + to add", "zoneLib.emptyPage": "No presets for this page",
      "zoneLib.add": "+", "zoneLib.added": "✓", "zoneLib.empty": "No zone presets available", "zoneLib.groupAny": "Any page",
      "zoneLib.defaultHint": "The Default page only configures default fonts", "zoneLib.defaultEmpty": "The Default page only configures default fonts; no slots to add",
      "slot.allPages": "All pages", "slot.save": "Save", "slot.cancel": "Cancel", "slot.addDone": "Slot added",
      "err.badSlotId": "Invalid slot id", "err.builtinImmutable": "Built-in slot is immutable",
      "err.emptySelector": "Selector cannot be empty", "err.badPageScope": "Invalid page scope",
      "config.export": "Export config", "config.import": "Import config",
      "config.exportTip": "Export favorites / history / fonts and other user settings to a JSON file",
      "config.importTip": "Restore user settings from a JSON backup (current config is backed up first)",
      "config.exported": "Config exported", "config.imported": "Config imported",
      "config.importedBackup": "Config imported, previous config backed up to ",
      "config.exportFailed": "Failed to export config", "config.badJson": "Invalid config file: not valid JSON",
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
      "config.clipboardDenied": "Clipboard unavailable"
    }
  };
  function slotText(key, lang) {
    var l = lang || document.documentElement.lang || "zh-CN";
    var table = SLOT_I18N[l] || SLOT_I18N["zh-CN"];
    return (table && table[key]) || (SLOT_I18N["en"] && SLOT_I18N["en"][key]) || key;
  }

  // 当前选中页面（用于按 page_scope 过滤槽卡片）；F5 后从 localStorage 恢复
  var regionPage = "main";
  try {
    var savedPage = localStorage.getItem("fp-editor-page");
    if (savedPage === "default" || savedPage === "main" || savedPage === "menu" || savedPage === "qam" || savedPage === "toast" || savedPage === "shell" || savedPage === "unknown") {
      regionPage = savedPage;
    }
  } catch (e) { /* 隐私模式忽略 */ }
  var slotSel = null;               // 当前选中的槽 id（点击预览 or 卡片）
  var slotPickerTarget = null;      // 字体 dialog 目标 { slot_id, script }
  var slotPickerPick = null;        // 字体 dialog 当前点选 family
  var slotEditTarget = null;        // selector dialog 目标槽 id

  // 槽数据只读视图：优先 data.slots；兼容后端把摘要放 data.regions.slots 的情形。
  function slotStateOf(data) {
    var s = data && data.slots;
    if (s && Object.prototype.toString.call(s.slots) === "[object Array]") return s;
    var r = data && data.regions;
    if (r && Object.prototype.toString.call(r.slots) === "[object Array]") return r;
    return null;
  }
  function slotsOf(data) {
    var s = slotStateOf(data);
    return s ? s.slots : [];
  }
  function slotBaseActive(data) {
    var s = slotStateOf(data);
    if (s && typeof s.base_active === "boolean") return s.base_active;
    return !!(data && (data.family || (data.cjk_split && data.family_cjk)));
  }
  function slotSplit(data) {
    var s = slotStateOf(data);
    if (s && typeof s.split === "boolean") return s.split;
    return !!(data && data.cjk_split);
  }
  // page_scope 为空数组 = 所有页面；否则命中当前页面才显示该卡片。
  function slotsForPage(data, page) {
    return slotsOf(data).filter(function (slot) {
      var scope = slot && slot.page_scope;
      if (Object.prototype.toString.call(scope) !== "[object Array]" || !scope.length) return true;
      return scope.indexOf(page) >= 0;
    });
  }
  function slotById(data, id) {
    var list = slotsOf(data);
    for (var i = 0; i < list.length; i++) if (list[i] && list[i].id === id) return list[i];
    return null;
  }
  // 把 note 清洗成真实界面文字：去括号注解/尺寸/技术词/类型后缀。
  function cleanObserved(raw) {
    var t = String(raw || "");
    t = t.replace(/（[^）]*）/g, "");            // 去所有括号注解
    t = t.replace(/^命中\s*/, "");               // 去"命中 "前缀
    t = t.replace(/[；;].*$/, "");               // 去分号后的说明
    t = t.replace(/\d+x\d+\s*\d+px\/\d+/g, ""); // 去 148x24 18px/800
    t = t.replace(/\d+px\/\d+/g, "");            // 去 12px/700
    t = t.replace(/\s*(游戏名文字|按钮文字|面板标题|设置项标签|分组标题|快捷键提示|空态文案|字体按钮基类)\s*$/g, "");
    t = t.replace(/\s*\.?\s*$/, "").trim();
    // A/B/C → A / B / C（更易读），仅限斜杠两边是短词
    if (t.indexOf("/") >= 0 && t.length <= 40) t = t.replace(/\//g, " / ");
    return t;
  }

  function slotSample(slot) {
    if (!slot) return { latin: "", cjk: "" };
    // 优先：加槽时存下的真实 observed 样张
    if (slot.sample) {
      var t = cleanObserved(slot.sample);
      if (!t && slot.name === "游戏标题") t = "Slay the Spire";  // 首页大标题（实机）
      if (t) return { latin: t, cjk: "" };
    }
    // 其次：本地实测文案表（按槽 id，再按槽名）——不依赖预设库加载时序，文案恒定
    var byId = SLOT_SAMPLE[slot.id];
    if (byId) return byId;
    var byName = SLOT_SAMPLE_BY_NAME[slot.name];
    if (byName) return { latin: byName, cjk: "" };
    // 再按 name 从预设库反查真实 observed note（自建槽名字碰巧同名预设时）
    for (var i = 0; i < zonePresets.length; i++) {
      var pz = zonePresets[i];
      if (pz && pz.name === slot.name && (pz.note || (pz.verify || {}).note)) {
        var nt = cleanObserved(pz.note || pz.verify.note);
        if (!nt && slot.name === "游戏标题") nt = "Slay the Spire";
        if (nt) return { latin: nt, cjk: "" };
      }
    }
    // 兜底：槽自己的名字（真实文字；绝不显示虚构的通用样张）
    return { latin: String(slot.name || slot.id || ""), cjk: "" };
  }
  // 槽自身声明的字体：新结构在 declared.latin/cjk，老结构在 font_latin/font_cjk。
  function slotDeclaredFont(slot, script) {
    if (!slot) return null;
    var d = slot.declared;
    if (d && typeof d === "object" && d[script]) return d[script];
    return script === "cjk" ? (slot.font_cjk || null) : (slot.font_latin || null);
  }
  // 默认页字体（其他页槽位未设置某脚本字体时回退到它）。
  function defaultFontOf(data, script) {
    var s = slotStateOf(data);
    var d = s && s.default_font;
    if (d && typeof d === "object" && typeof d[script] === "string" && d[script]) return d[script];
    return null;
  }
  // 生效字体：槽自身声明优先，未设置时跟随默认页（后端已把默认回退写进 effective）。
  function slotFont(slot, script) {
    if (!slot) return null;
    var own = slotDeclaredFont(slot, script);
    if (own) return own;
    var e = slot.effective;
    if (e && typeof e === "object" && e[script]) return e[script];
    return null;
  }

  function slotPreviewFont(data, slot, script) {
    if (!slot || slot.enabled === false) return null;
    if (slotBaseActive(data)) {
      if (script === "cjk") return (slotSplit(data) && data.family_cjk) ? data.family_cjk : null;
      return data.family || null;
    }
    if (script === "cjk" && !slotSplit(data)) return null;
    if (script === "cjk" && slot.script_split === false) return null;
    return slotFont(slot, script) || defaultFontOf(data, script);
  }
  function slotVerifyKey(result) {
    if (result === "precise") return "slot.verify.precise";
    if (result === "mis-hit" || result === "mishit") return "slot.verify.mishit";
    return "slot.verify.unverified";
  }
  function slotBadges(host, slot) {
    var box = node("span", "slot-card__badges");
    if (slot.builtin) box.appendChild(node("span", "region-badge", slotText("slot.builtin")));
    var origin = slot.origin;
    if (origin === "preset" || origin === "user" || origin === "migrated") {
      box.appendChild(node("span", "region-badge region-badge--mute",
        slotText("slot.origin." + origin)));
    }
    var verify = slot.verify;
    var result = verify && verify.verify_result;
    var vk = slotVerifyKey(result);
    var cls = result === "precise" ? "region-badge region-badge--ok"
      : (result ? "region-badge region-badge--warn" : "region-badge region-badge--mute");
    var badge = node("span", cls, slotText(vk));
    if (verify && verify.note) badge.title = String(verify.note) +
      (verify.checked_at ? "（验证于 " + verify.checked_at + "）" : "");
    box.appendChild(badge);
    host.appendChild(box);
  }

  function renderRegionPages(data) {
    syncPageInputs();
  }
  // 只同步页面 radio 的选中态（不依赖 state，初始化时可立即调用）
  function syncPageInputs() {
    var inputs = document.querySelectorAll('input[name="regionPage"]');
    Array.prototype.forEach.call(inputs, function (input) {
      var on = input.value === regionPage;
      if (input.checked !== on) input.checked = on;
      var box = input.closest(".region-page");
      if (!box) return;
      if (on) box.setAttribute("data-selected", "1");
      else box.removeAttribute("data-selected");
    });
  }

  function legacyDeclaredFallback(data) {
    var pages = data && data.regions && data.regions.pages;
    if (!pages) return false;
    var found = false;
    Object.keys(pages).forEach(function (p) {
      var pg = pages[p] || {};
      Object.keys(pg).forEach(function (rg) {
        var d = pg[rg] && pg[rg].declared;
        if (d && (d.latin || d.cjk)) found = true;
      });
    });
    return found;
  }


  // ---- 拖拽排序：双列网格内滑动（实时换位 + 2D FLIP 过渡）----
  // 网格里卡既可横向也可纵向换位。落点按「飞行体中心落在哪个格子」判定，
  // 格子几何在拖动开始时快照（.slot-list 的 grid-auto-rows:1fr 保证行高一致、拖动期间格子不动），
  // 不读会被换位改动的 offsetTop，所以不会反复换位/狂闪。
  // 按 modern-web-guidance：专用手柄 + 指针捕获 + 布局中点判落点；
  // CEF 126 无 moveBefore()（Chrome 133+），feature-detect 后回退 insertBefore。
  var dragState = null;
  var FLIP_MS = 220;
  var FLIP_EASE = "cubic-bezier(0.33, 1, 0.68, 1)";

  function moveNode(item, reference) {
    if (reference === null) {
      if ("moveBefore" in Element.prototype) item.parentNode.moveBefore(item, null);
      else item.parentNode.appendChild(item);
    } else if ("moveBefore" in Element.prototype) {
      reference.parentNode.moveBefore(item, reference);
    } else {
      reference.parentNode.insertBefore(item, reference);
    }
  }
  function commitOrder(list) {
    var ids = Array.prototype.slice.call(list.querySelectorAll(".slot-card")).map(function (x) {
      return x.getAttribute("data-slot-id");
    });
    post("reorder_slots", { ids: ids }, "已调整槽顺序");
  }
  function listCards(list) {
    return Array.prototype.slice.call(list.querySelectorAll(".slot-card"));
  }
  // 几何快照：各格子相对列表左上角的位置/尺寸（行等高，拖动期间不变）
  function snapshotCells(list) {
    var lr = list.getBoundingClientRect();
    return listCards(list).map(function (c) {
      var r = c.getBoundingClientRect();
      return { left: r.left - lr.left, top: r.top - lr.top, width: r.width, height: r.height };
    });
  }
  // 落点判定：飞行体中心离哪个格子中心最近；带小死区，停在中线附近不来回换。
  function pickCell(cells, px, py, cur) {
    var best = -1, bestD = Infinity, i, c, dx, dy, d;
    for (i = 0; i < cells.length; i++) {
      c = cells[i];
      dx = (px - (c.left + c.width / 2)) / c.width;
      dy = (py - (c.top + c.height / 2)) / c.height;
      d = dx * dx + dy * dy;
      if (d < bestD) { bestD = d; best = i; }
    }
    if (cur >= 0 && cur < cells.length && best !== cur) {
      c = cells[cur];
      dx = (px - (c.left + c.width / 2)) / c.width;
      dy = (py - (c.top + c.height / 2)) / c.height;
      if (dx * dx + dy * dy <= bestD + 0.03) return cur;
    }
    return best;
  }
  // 把 item 移到逻辑索引 targetIndex（0..n-1）；索引与格子序号一一对应
  function moveItemToIndex(list, item, targetIndex) {
    var cards = listCards(list);
    var cur = cards.indexOf(item);
    if (cur < 0 || cur === targetIndex) return false;
    var others = cards.slice(0, cur).concat(cards.slice(cur + 1));
    var ref = targetIndex < others.length ? others[targetIndex] : null;
    moveNode(item, ref);
    return true;
  }
  // FLIP：先量当前视觉位置（含在途 transform）→ mutate → 清掉 transform 量最终布局位置
  // → 反向 translate(dx,dy) 落位后放掉。x/y 双向过渡，快速连续换位也从视觉当前位置起滑。
  function flip(list, mutate) {
    var cards = listCards(list);
    var before = cards.map(function (c) { return c.getBoundingClientRect(); });
    mutate();
    for (var i = 0; i < cards.length; i++) {
      cards[i].style.transition = "none";
      cards[i].style.transform = "";
    }
    var after = cards.map(function (c) { return c.getBoundingClientRect(); });
    var moved = [];
    for (i = 0; i < cards.length; i++) {
      var dx = before[i].left - after[i].left;
      var dy = before[i].top - after[i].top;
      if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5) continue;
      cards[i].style.transform = "translate(" + dx.toFixed(2) + "px," + dy.toFixed(2) + "px)";
      moved.push(cards[i]);
    }
    if (!moved.length) {
      for (i = 0; i < cards.length; i++) cards[i].style.transition = "";
      return;
    }
    void list.offsetHeight;                    // 强制 reflow：让反向 transform 先落地
    for (i = 0; i < cards.length; i++) {
      if (moved.indexOf(cards[i]) >= 0) {
        cards[i].style.transition = "transform " + FLIP_MS + "ms " + FLIP_EASE;
        cards[i].style.transform = "";
      } else {
        cards[i].style.transition = "";
      }
    }
  }
  function clearFlipInline(list) {
    listCards(list).forEach(function (c) {
      c.style.transition = "";
      c.style.transform = "";
    });
  }
  // 键盘换位步长：当前排有几列（首行卡片数，最少 1）
  function gridColumns(cards) {
    if (!cards.length) return 1;
    var top0 = cards[0].getBoundingClientRect().top, n = 0;
    for (var i = 0; i < cards.length; i++) {
      if (Math.abs(cards[i].getBoundingClientRect().top - top0) < 2) n++;
      else break;
    }
    return Math.max(1, n);
  }

  function setupSlotDrag(handle, item) {
    var MIN_DRAG = 6;

    // 整张卡都能拖（不必非得点左侧那个小按钮）；卡片里的控件（勾选框/按钮/输入框/
    // 下拉/链接）保持原有点击行为，不触发拖拽。
    var NODRAG = "input, button, select, textarea, a, label, [contenteditable]";
    item.addEventListener("pointerdown", function (e) {
      if (e.button !== 0) return;
      var ctl = (e.target && e.target.closest) ? e.target.closest(NODRAG) : null;
      if (ctl && !ctl.classList.contains("slot-drag")) return;
      e.preventDefault();
      item.setPointerCapture(e.pointerId);
      var rect = item.getBoundingClientRect();
      dragState = {
        id: e.pointerId, item: item, handle: handle, list: item.parentNode,
        startX: e.clientX, startY: e.clientY,
        offsetX: e.clientX - rect.left,
        offsetY: e.clientY - rect.top,
        sourceRect: rect,
        origNext: item.nextElementSibling,     // 取消（Esc / pointercancel）时回退到这里
        ghost: null, moved: false, keyboard: false,
        scroller: null, raf: null, lastX: e.clientX, lastY: e.clientY,
        cells: null, target: -1
      };
      document.addEventListener("pointermove", onMove);
      document.addEventListener("pointerup", onUp);
      document.addEventListener("pointercancel", onCancel);
    });

    function buildGhost(st) {
      var g = st.item.cloneNode(true);
      g.classList.add("dfp-drag-ghost");
      // 飞行体要保留原宽度（否则 clone 后在 body 里宽度塌掉）
      g.style.width = st.sourceRect.width + "px";
      // 清掉任何可能残留的 interactive 状态
      g.removeAttribute("data-current");
      g.removeAttribute("data-picked");
      // 飞行体里的拖拽按钮不再响应指针
      var hdl = g.querySelector(".slot-drag");
      if (hdl) hdl.style.pointerEvents = "none";
      document.body.appendChild(g);
      // 初始位置 = 原位（保证从原位"飞起来"不是瞬移到鼠标下）
      g.style.left = st.sourceRect.left + "px";
      g.style.top = st.sourceRect.top + "px";
      st.ghost = g;
    }

    // 列表所在的滚动容器（面板自身滚动时不能去滚 window）
    function findScroller(el) {
      var n = el.parentElement;
      while (n && n !== document.body) {
        var cs = getComputedStyle(n);
        if (/(auto|scroll)/.test(cs.overflowY) && n.scrollHeight > n.clientHeight + 1) return n;
        n = n.parentElement;
      }
      return document.scrollingElement || document.documentElement;
    }

    // 飞行体位置：按抓取偏移跟手，横竖都限制在列表范围内
    function ghostPos(st, clientX, clientY) {
      var lr = st.list.getBoundingClientRect();
      var w = st.sourceRect.width, h = st.sourceRect.height;
      var top = clientY - st.offsetY, left = clientX - st.offsetX;
      if (top < lr.top) top = lr.top;
      if (top > lr.bottom - h) top = lr.bottom - h;
      if (left < lr.left) left = lr.left;
      if (left > lr.right - w) left = lr.right - w;
      return { left: left, top: top };
    }

    function applyDrag(st, clientX, clientY) {
      var pos = ghostPos(st, clientX, clientY);
      st.ghost.style.left = pos.left + "px";
      st.ghost.style.top = pos.top + "px";

      // 落点：飞行体中心在网格里的位置 → 目标格索引；只在格子变化时动 DOM
      var lr = st.list.getBoundingClientRect();
      var cx = pos.left + st.sourceRect.width / 2 - lr.left;
      var cy = pos.top + st.sourceRect.height / 2 - lr.top;
      var next = pickCell(st.cells, cx, cy, st.target);
      if (next < 0 || next === st.target) return;
      st.target = next;
      flip(st.list, function () { moveItemToIndex(st.list, item, next); });
    }

    // 拖到容器上下边缘时自动滚动（长列表够不到底部时必须）
    function autoScroll() {
      var st = dragState;
      if (!st || !st.moved || !st.ghost) return;
      var edge = 72, vh = window.innerHeight, dy = 0;
      if (st.lastY < edge) dy = -Math.ceil((edge - st.lastY) / edge * 20);
      else if (st.lastY > vh - edge) dy = Math.ceil((st.lastY - (vh - edge)) / edge * 20);
      if (dy) {
        var sc = st.scroller, before = sc.scrollTop;
        sc.scrollTop += dy;
        if (sc.scrollTop !== before) applyDrag(st, st.lastX, st.lastY);
      }
      st.raf = requestAnimationFrame(autoScroll);
    }

    function onMove(e) {
      var st = dragState;
      if (!st || st.id !== e.pointerId || st.item !== item) return;
      e.preventDefault();

      // 越过 MIN_DRAG 才真拖（横向也算，避免误触）
      if (!st.moved) {
        if (Math.abs(e.clientY - st.startY) < MIN_DRAG &&
            Math.abs(e.clientX - st.startX) < MIN_DRAG) return;
        st.moved = true;
        st.scroller = findScroller(st.list);
        st.cells = snapshotCells(st.list);
        st.target = listCards(st.list).indexOf(item);
        document.body.classList.add("dfp-dragging");
        // 克隆飞行体挂 body
        buildGhost(st);
        // 原卡留在流内做占位（半透明 + 虚线框标出落点），并随落点真实移动
        item.classList.add("dfp-drag-source");
        st.raf = requestAnimationFrame(autoScroll);
      }

      st.lastX = e.clientX;
      st.lastY = e.clientY;
      applyDrag(st, e.clientX, e.clientY);
    }
    function detach() {
      document.removeEventListener("pointermove", onMove);
      document.removeEventListener("pointerup", onUp);
      document.removeEventListener("pointercancel", onCancel);
    }
    function onUp(e) {
      if (dragState && dragState.id === e.pointerId) finish(true);
    }
    function onCancel(e) {
      if (dragState && dragState.id === e.pointerId) finish(false);
    }
    handle.addEventListener("keydown", function (e) {
      if (e.key === "Escape") { finish(false); return; }
      if (e.key === " " || e.key === "Enter") {
        e.preventDefault();
        if (dragState && dragState.grabbed) { finish(true); return; }
        dragState = { id: null, item: item, list: item.parentNode, handle: handle,
                      grabbed: true, keyboard: true, moved: true, ghost: null,
                      origNext: item.nextElementSibling };
        document.body.classList.add("dfp-dragging");
        item.classList.add("dfp-dragged");
        return;
      }
      if (dragState && dragState.keyboard && dragState.grabbed &&
          (e.key === "ArrowUp" || e.key === "ArrowDown" ||
           e.key === "ArrowLeft" || e.key === "ArrowRight")) {
        e.preventDefault();
        var cards = listCards(item.parentNode);
        var idx = cards.indexOf(item);
        var cols = gridColumns(cards);
        var delta = e.key === "ArrowLeft" ? -1 : (e.key === "ArrowRight" ? 1
                  : (e.key === "ArrowUp" ? -cols : cols));
        var next = Math.max(0, Math.min(cards.length - 1, idx + delta));
        if (next === idx) return;
        flip(item.parentNode, function () { moveItemToIndex(item.parentNode, item, next); });
        item.scrollIntoView({ block: "nearest", inline: "nearest" });
        handle.focus({ preventScroll: true });
      }
    });
    function finish(commit) {
      var st = dragState;
      if (!st || st.item !== item) return;
      dragState = null;
      detach();
      if (st.raf) cancelAnimationFrame(st.raf);
      document.body.classList.remove("dfp-dragging");

      // 取消：占位卡 FLIP 滑回原位（量的是当前视觉位置，半途也能平滑回去）
      if (!commit && (st.moved || st.keyboard) && st.origNext !== item.nextElementSibling) {
        flip(st.list, function () { moveNode(item, st.origNext); });
      }

      var settle = st.ghost ? FLIP_MS + 20 : 0;
      if (st.ghost) {
        // 飞行体飞向占位卡当前位置后消失（占位卡已在最终位置）
        var r = item.getBoundingClientRect();
        var ghost = st.ghost;
        ghost.style.left = r.left + "px";
        ghost.style.top = r.top + "px";
        ghost.classList.add("dfp-drop-home");
        setTimeout(function () {
          if (ghost.parentNode) ghost.parentNode.removeChild(ghost);
        }, settle);
      }

      item.classList.remove("dfp-drag-source", "dfp-dragged");
      // 内联 transition/transform 等落位动画收完再清，避免打断进行中的 FLIP
      setTimeout(function () {
        clearFlipInline(st.list);
      }, settle);

      if (commit && (st.moved || st.keyboard)) {
        // DOM 已是最终顺序；等落位动画收完再落盘，避免重渲染打断视觉
        setTimeout(function () { commitOrder(st.list); }, settle);
      }
      handle.focus({ preventScroll: true });
    }
  }

  // 系统槽名形如「首页 · 整页字体」：左边已选页面，展示时只留区域名，避免重复信息。
  function displaySlotName(slot) {
    var n = slot && slot.name ? String(slot.name) : "";
    if (slot && slot.origin !== "user" && n.indexOf(" · ") >= 0) {
      return n.slice(n.indexOf(" · ") + 3);
    }
    return n;
  }

  function makeSlotCard(data, slot, index, total) {
    var li = node("li", "slot-card");
    li.setAttribute("data-slot-id", slot.id);
    if (slot.enabled === false) li.setAttribute("data-off", "1");

    var head = node("div", "slot-card__head");
    var toggle = node("label", "slot-card__toggle");
    var cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = slot.enabled !== false;
    cb.setAttribute("aria-label", slotText("slot.enabled") + "：" + (slot.name || slot.id));
    cb.addEventListener("change", function () {
      post("update_slot", { id: slot.id, enabled: cb.checked },
        (cb.checked ? "已启用 " : "已停用 ") + (slot.name || slot.id));
    });
    toggle.appendChild(cb);
    toggle.appendChild(node("span", null, slotText("slot.enabled")));
    head.appendChild(toggle);
    // 每槽独立斜体开关（只影响该槽规则；与全局斜体互不联动）
    var italicToggle = node("label", "slot-card__toggle");
    var italicCb = document.createElement("input");
    italicCb.type = "checkbox";
    italicCb.checked = slot.italic === true;
    italicCb.setAttribute("aria-label", slotText("slot.italic") + "：" + (slot.name || slot.id));
    italicCb.addEventListener("change", function () {
      post("update_slot", { id: slot.id, italic: italicCb.checked },
        (italicCb.checked ? "已开启斜体 " : "已关闭斜体 ") + (slot.name || slot.id));
    });
    italicToggle.appendChild(italicCb);
    italicToggle.appendChild(node("span", null, slotText("slot.italic")));
    head.appendChild(italicToggle);
    // 防错：所有槽都从库里加、名称是系统稳定标识，一律只读，避免改后忘记对应关系。
    var nameText = node("span", "slot-card__name slot-card__name--static");
    nameText.textContent = displaySlotName(slot) || slot.id || "";
    head.appendChild(nameText);
    // 右上角工具：拖拽手柄 + 删除（内联 SVG，currentColor 随主题；有 aria-label）
    var tools = node("div", "slot-card__tools");
    var drag = node("button", "slot-drag");
    drag.type = "button";
    drag.setAttribute("aria-label", "拖动排序：" + (displaySlotName(slot) || slot.id) + "（空格抓起，方向键移动，空格放下，Esc 取消）");
    // 全部用 DOM API 建 SVG，不用 innerHTML（innerHTML=0 红线）
    var dsvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    dsvg.setAttribute("viewBox", "0 0 24 24"); dsvg.setAttribute("aria-hidden", "true");
    [[9,6],[15,6],[9,12],[15,12],[9,18],[15,18]].forEach(function (pt) {
      var c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
      c.setAttribute("cx", String(pt[0])); c.setAttribute("cy", String(pt[1]));
      c.setAttribute("r", "1.6"); c.setAttribute("fill", "currentColor"); c.setAttribute("stroke", "none");
      dsvg.appendChild(c);
    });
    drag.appendChild(dsvg);
    tools.appendChild(drag);
    var del = node("button", "slot-del");
    del.type = "button";
    del.setAttribute("aria-label", "删除：" + (displaySlotName(slot) || slot.id));
    del.title = "删除";
    var xsvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    xsvg.setAttribute("viewBox", "0 0 24 24"); xsvg.setAttribute("aria-hidden", "true");
    [[5,5,19,19],[19,5,5,19]].forEach(function (ln) {
      var path = document.createElementNS("http://www.w3.org/2000/svg", "line");
      path.setAttribute("x1", String(ln[0])); path.setAttribute("y1", String(ln[1]));
      path.setAttribute("x2", String(ln[2])); path.setAttribute("y2", String(ln[3]));
      xsvg.appendChild(path);
    });
    del.appendChild(xsvg);
    del.addEventListener("click", function () {
      post("remove_slot", { id: slot.id }, "已删除 " + (displaySlotName(slot) || slot.id));
    });
    tools.appendChild(del);
    head.appendChild(tools);
    li.appendChild(head);
    setupSlotDrag(drag, li);


    var fonts = node("div", "slot-card__fonts");
    // 按语言注入关闭时只有一个全局字体槽 → 只显示一个按钮（与插件主界面同口径）
    var fontRows = slotSplit(data) ? [["latin", "slot.fontLatin"], ["cjk", "slot.fontCjk"]]
      : [["latin", "slot.fontLatin"]];
    fontRows.forEach(function (f) {
      // 口径对齐预览条：反映实际生效字体（底座压制时走全局，槽自身声明次之）
      var family = slotPreviewFont(data, slot, f[0]);
      // 按钮文案：去掉冗余的"选择字体"前缀，直接显示 脚本：字体名
      var btn = node("button", "ghost slot-font-btn");
      btn.type = "button";
      // 清按钮只对槽自身声明的字体才有意义：全局压制/默认页继承时显示生效字体但没什么可清，
      // 所以 data-set 和 clear 按钮都只看槽自身声明，不看全局继承或默认页回退
      var hasOwn = slotDeclaredFont(slot, f[0]);
      if (hasOwn) btn.setAttribute("data-set", "1");
      else if (family && !slotBaseActive(data)) btn.title = slotText("slot.defaultInherited");
      if (slotSplit(data)) btn.appendChild(node("b", null, slotText(f[1]) + "："));
      btn.appendChild(node("span", null, family || SLOT_NATIVE));
      btn.addEventListener("click", function () { openSlotPicker(slot.id, f[0]); });
      var box = node("div", "slot-font-box");
      if (hasOwn) box.setAttribute("data-set", "1");
      box.appendChild(btn);
      if (hasOwn) {
        // 容器右上角红色 ×：点它清掉该脚本槽的字体（与主按钮分离，容器做大防误触）
        var clearText = slotSplit(data)
          ? slotText("slot.clearFontFor").replace("{0}", slotText(f[1]))
          : slotText("slot.clearFont");
        var clr = node("button", "slot-clear-x");
        clr.type = "button";
        clr.title = clearText;
        clr.setAttribute("aria-label", clearText + (family ? "：" + family : ""));
        var xsvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        xsvg.setAttribute("viewBox", "0 0 12 12");
        xsvg.setAttribute("aria-hidden", "true");
        [[2,2,10,10],[10,2,2,10]].forEach(function (ln) {
          var path = document.createElementNS("http://www.w3.org/2000/svg", "line");
          path.setAttribute("x1", String(ln[0])); path.setAttribute("y1", String(ln[1]));
          path.setAttribute("x2", String(ln[2])); path.setAttribute("y2", String(ln[3]));
          xsvg.appendChild(path);
        });
        clr.appendChild(xsvg);
        clr.addEventListener("click", function () {
          post("set_slot_font", { id: slot.id, script: f[0], family: null }, "已清除字体");
        });
        box.appendChild(clr);
      }
      fonts.appendChild(box);
    });
    li.appendChild(fonts);

    // 卡片内嵌预览条：用该槽字体渲染实例文字，替代已删除的独立右栏
    var preview = node("div", "slot-preview");
    if (slot.enabled === false) preview.setAttribute("data-off", "1");
    var sample = slotSample(slot);
    var latin = slotPreviewFont(data, slot, "latin");
    var cjk = slotPreviewFont(data, slot, "cjk");
    // 顶部字体标签已并入上方按钮（按钮直接显示实际生效字体），不再重复渲染
    var text = node("p", "slot-preview__text");
    // 斜体预览与注入同口径：
    //  - 底座字体生效：全局规则覆盖一切 → 跟随 data.italic（槽斜体被底座压制）；
    //  - 底座为空：全局斜体是总开关，对所有文本生效（分区 CSS 全局规则 / 零字体兜底）；
    //    全局斜体关时，槽自己的斜体独立生效，且不依赖槽是否设了字体（Steam 原生也能斜体）。
    var previewItalic = slotBaseActive(data)
      ? !!data.italic
      : (!!data.italic || (slot.enabled !== false && slot.italic === true));
    if (previewItalic) text.style.fontStyle = "italic";
    var sl = node("span", null, sample.latin);
    if (latin) sl.style.fontFamily = cssFamily(latin);
    text.appendChild(sl);
    if (sample.cjk) {
      var sc = node("span", "cjk", sample.cjk);
      // 非分槽模式下槽的 latin 字体负责整段文字（含 CJK 回退），中文预览也用它，与注入一致
      var cjkPv = cjk || (slotSplit(data) ? null : latin);
      if (cjkPv) sc.style.fontFamily = cssFamily(cjkPv);
      text.appendChild(sc);
    }
    preview.appendChild(text);
    li.appendChild(preview);



    return li;
  }

  // 默认页卡片：一套默认字体（西文 / 中日韩）；其他页槽位未设置的脚本回退到这里。
  function makeDefaultCard(data) {
    var li = node("li", "slot-card slot-card--default");
    var head = node("div", "slot-card__head");
    var nameText = node("span", "slot-card__name slot-card__name--static");
    nameText.textContent = slotText("slot.defaultTitle");
    head.appendChild(nameText);
    li.appendChild(head);
    li.appendChild(node("p", "slot-default__hint", slotText("slot.defaultHint")));

    var fonts = node("div", "slot-card__fonts");
    var fontRows = slotSplit(data) ? [["latin", "slot.fontLatin"], ["cjk", "slot.fontCjk"]]
      : [["latin", "slot.fontLatin"]];
    fontRows.forEach(function (f) {
      var family = defaultFontOf(data, f[0]);
      var btn = node("button", "ghost slot-font-btn");
      btn.type = "button";
      if (family) btn.setAttribute("data-set", "1");
      if (slotSplit(data)) btn.appendChild(node("b", null, slotText(f[1]) + "："));
      btn.appendChild(node("span", null, family || SLOT_NATIVE));
      btn.addEventListener("click", function () { openDefaultPicker(f[0]); });
      var box = node("div", "slot-font-box");
      if (family) box.setAttribute("data-set", "1");
      box.appendChild(btn);
      if (family) {
        var clearText = slotSplit(data)
          ? slotText("slot.clearFontFor").replace("{0}", slotText(f[1]))
          : slotText("slot.clearFont");
        var clr = node("button", "slot-clear-x");
        clr.type = "button";
        clr.title = clearText;
        clr.setAttribute("aria-label", clearText + (family ? "：" + family : ""));
        var xsvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        xsvg.setAttribute("viewBox", "0 0 12 12");
        xsvg.setAttribute("aria-hidden", "true");
        [[2,2,10,10],[10,2,2,10]].forEach(function (ln) {
          var path = document.createElementNS("http://www.w3.org/2000/svg", "line");
          path.setAttribute("x1", String(ln[0])); path.setAttribute("y1", String(ln[1]));
          path.setAttribute("x2", String(ln[2])); path.setAttribute("y2", String(ln[3]));
          xsvg.appendChild(path);
        });
        clr.appendChild(xsvg);
        clr.addEventListener("click", function () {
          post("set_default_font", { script: f[0], family: null }, "已清除默认字体");
        });
        box.appendChild(clr);
      }
      fonts.appendChild(box);
    });
    li.appendChild(fonts);

    var preview = node("div", "slot-preview");
    var text = node("p", "slot-preview__text");
    if (!!data.italic) text.style.fontStyle = "italic";
    var latin = defaultFontOf(data, "latin");
    var cjk = slotSplit(data) ? defaultFontOf(data, "cjk") : null;
    var sl = node("span", null, "Last played today");
    if (latin) sl.style.fontFamily = cssFamily(latin);
    text.appendChild(sl);
    var sc = node("span", "cjk", "上次游玩：今天 09:12");
    var cjkPv = cjk || latin;
    if (cjkPv) sc.style.fontFamily = cssFamily(cjkPv);
    text.appendChild(sc);
    preview.appendChild(text);
    li.appendChild(preview);
    return li;
  }

  function renderRegionView(data) {
    if (!data) return;
    renderRegionPages(data);
    var host = el("slotList");
    host.textContent = "";
    var resetBtn = el("resetSlotsPageBtn");
    if (resetBtn) {
      resetBtn.textContent = regionPage === "default"
        ? slotText("slot.resetDefault") : slotText("slot.resetPage");
    }
    if (regionPage === "default") {
      host.appendChild(makeDefaultCard(data));
      return;
    }
    var list = slotsForPage(data, regionPage);
    if (!list.length) {
      host.appendChild(node("li", "slot-empty", slotText("slot.empty")));
      return;
    }
    list.forEach(function (slot, idx) {
      host.appendChild(makeSlotCard(data, slot, idx, list.length));
    });
  }

  // ---- 右侧常驻「注入区域库」：只列出 + 加入主栏，不含预览/字体/selector 编辑 ---- //
  var zonePresets = [];   // list_presets 的 core + extended，按后端返回顺序展示

  function zonePresetSample(preset) {
    if (!preset) return "";
    var v = preset.verify || {};
    // 取样张文字：优先 verify.note / note / example / selector
    var text = "";
    if (v.example) text = String(v.example);
    else if (v.note) text = String(v.note);
    else if (preset.example) text = String(preset.example);
    else if (preset.note) text = String(preset.note);
    else {
      var sels = preset.selectors;
      if (Object.prototype.toString.call(sels) === "[object Array]" && sels.length) text = String(sels[0]);
    }
    if (!text) return "";
    // 只显示真实文字，去掉 note 里自带的证据标注后缀（每项重复，无信息价值）
    var clean = cleanObserved(text);
    if (!clean && preset.name === "游戏标题") clean = "Slay the Spire";
    return clean || text;
  }
  function presetAdded(preset) {
    var list = slotsOf(latest);
    for (var i = 0; i < list.length; i++) {
      var s = list[i];
      if (!s) continue;
      if (preset.id && s.id === preset.id) return true;
      if (s.name && s.name === preset.name) return true;
    }
    return false;
  }
  function addPresetSlot(preset) {
    if (!preset) return;
    // 复用现有 add_slot RPC：按 name + selectors + page_scope 契约传入
    post("add_slot", {
      name: preset.name,
      selectors: preset.selectors,
      page_scope: [regionPage],  // 作用域由左侧选中页面决定，中间不再让用户勾
      sample: preset.note || ((preset.verify || {}).note) || ""  // 真实 observed 样张
    }, slotText("slot.addDone"));
  }
  function makeZoneItem(preset) {
    var added = presetAdded(preset);
    var li = node("li", "zone-item");
    var head = node("div", "zone-item__head");
    head.appendChild(node("span", "zone-item__name", preset.name || ""));
    var sample = node("div", "zone-item__sample", zonePresetSample(preset));
    if (sample.textContent) sample.title = sample.textContent;
    var add = node("button", "zone-item__add", added ? slotText("zoneLib.added") : slotText("zoneLib.add"));
    add.type = "button";
    add.setAttribute("aria-label", (added ? "" : slotText("zoneLib.add") + " ") + (preset.name || ""));
    if (added) add.disabled = true;
    else if (preset.builtin_id) {
      add.addEventListener("click", function () {
        post("rebuild_builtin", { id: preset.builtin_id }, "已恢复 " + preset.name);
      });
    } else add.addEventListener("click", function () { addPresetSlot(preset); });
    head.appendChild(add);
    li.appendChild(head);
    li.appendChild(sample);
    return li;
  }
  function renderZoneLib() {
    var host = el("zoneLibList");
    if (!host) return;
    host.textContent = "";
    // 跟随左侧选中页面：只列该页（或通用）的预设，页面即唯一作用域来源。
    var pageName = REGION_PAGE_BY_ID[regionPage] ? REGION_PAGE_BY_ID[regionPage].name : regionPage;
    el("zoneLibTitle").textContent = slotText("zoneLib.title");
    if (regionPage === "default") {
      el("zoneLibCount").textContent = pageName;
      el("zoneLibHint").textContent = slotText("zoneLib.defaultHint");
      host.appendChild(node("li", "zone-lib__empty", slotText("zoneLib.defaultEmpty")));
      return;
    }
    var items = zonePresets.filter(function (preset) {
      var scope = preset && preset.page_scope;
      if (Object.prototype.toString.call(scope) !== "[object Array]" || !scope.length) return true;
      return scope.indexOf(regionPage) >= 0;
    });
    el("zoneLibCount").textContent = pageName + " · " + items.length + " 项";
    el("zoneLibHint").textContent = pageName + slotText("zoneLib.hintPage");
    if (!items.length) {
      host.appendChild(node("li", "zone-lib__empty", slotText("zoneLib.emptyPage")));
      return;
    }
    // 基础项（整页字体）：仅内容页面（main/menu/qam/toast）显示；壳层/未确认不是页面内容，不列
    var current = slotsOf(latest).map(function (x) { return x && x.id ? String(x.id) : ""; });
    var suffix = regionPage && regionPage !== "main" ? "_" + regionPage : "";
    var basics = (regionPage === "shell" || regionPage === "unknown") ? [] : [
      ["builtin_body", "整页字体", "整页基线：决定本页整体字体"]
    ];
    var missingBasics = basics.filter(function (b) {
      var exact = b[0] + suffix;
      return !current.some(function (id) { return id === exact || id === b[0]; });
    });
    missingBasics.forEach(function (b) {
      host.appendChild(makeZoneItem({
        id: b[0], name: b[1], note: b[2],
        selectors: [], page_scope: [], builtin_id: b[0]
      }));
    });
    items.forEach(function (preset) { host.appendChild(makeZoneItem(preset)); });
  }
  function loadZoneLib() {
    // list_presets 在 POST 写路由组（_CONFIG_POST_ROUTES），GET 会 405 → 库空。
    return fetch(api("list_presets"), { method: "POST", body: "{}" }).then(function (res) {
      if (!res.ok) throw new Error("HTTP " + res.status);
      return res.json();
    }).then(function (data) {
      var core = data && data.core;
      var extended = data && data.extended;
      var list = [];
      if (Object.prototype.toString.call(core) === "[object Array]") list = list.concat(core);
      if (Object.prototype.toString.call(extended) === "[object Array]") list = list.concat(extended);
      zonePresets = list;
      renderZoneLib();
      // 预设库加载完成后重绘槽卡：同名预设反查文案的槽立即对齐，不随请求时序跳变
      if (latest) renderRegionView(latest);
    }).catch(function (e) {
      var host = el("zoneLibList");
      if (host && !host.childNodes.length) {
        host.appendChild(node("li", "zone-lib__empty", slotText("zoneLib.empty")));
      }
    });
  }

  // ---- 区域字体视图：字体选择 dialog --------------------------------------- //

  // dialog 内分类 tab 状态同步 + 首次点击事件绑定
  function syncRegionPickerLang() {
    var bar = el("regionPickerLang");
    if (!bar) return;
    var pills = bar.querySelectorAll(".langpill");
    for (var i = 0; i < pills.length; i++) {
      if (pills[i].dataset.lang === regionPickerFamLang) pills[i].classList.add("is-active");
      else pills[i].classList.remove("is-active");
    }
  }
  var regionPickerLangBound = false;
  function bindRegionPickerLangOnce() {
    if (regionPickerLangBound) return;
    var bar = el("regionPickerLang");
    if (!bar) return;
    regionPickerLangBound = true;
    bar.addEventListener("click", function (e) {
      var btn = e.target.closest(".langpill");
      if (!btn) return;
      regionPickerFamLang = btn.dataset.lang || "all";
      syncRegionPickerLang();
      renderRegionPickerList(el("regionPickerSearch").value);
    });
  }

  // 槽卡片字体按钮：复用 regionPicker dialog，目标为 slot_id，提交走 set_slot_font。
  function openSlotPicker(slot_id, script) {
    regionPickerTarget = { slot_id: slot_id, script: script };
    regionPickerPick = null;
    regionPickerFamLang = "all";
    bindRegionPickerLangOnce();
    syncRegionPickerLang();
    var slot = slotById(latest, slot_id);
    el("regionPickerTarget").textContent = (slot ? (slot.name || slot.id) : "自定义槽") +
      (slotSplit(latest) ? " · " + (script === "latin" ? "西文" : "中日韩") : "");
    var input = el("regionPickerSearch");
    input.value = "";
    renderRegionPickerList("");
    var dlg = el("regionPicker");
    if (typeof dlg.showModal === "function") dlg.showModal();
    else dlg.setAttribute("open", "");
    input.focus();
  }

  // 默认页卡片字体按钮：目标为 default_script，提交走 set_default_font。
  function openDefaultPicker(script) {
    regionPickerTarget = { default_script: script };
    regionPickerPick = null;
    regionPickerFamLang = "all";
    bindRegionPickerLangOnce();
    syncRegionPickerLang();
    var target = slotText("slot.defaultTitle");
    if (slotSplit(latest)) target += " · " + (script === "latin" ? "西文" : "中日韩");
    el("regionPickerTarget").textContent = target;
    var input = el("regionPickerSearch");
    input.value = "";
    renderRegionPickerList("");
    var dlg = el("regionPicker");
    if (typeof dlg.showModal === "function") dlg.showModal();
    else dlg.setAttribute("open", "");
    input.focus();
  }

  // 当前 picker 的目标字体：槽目标直接读槽自身声明，默认页目标读 default_font
  function pickerCurrentFamily() {
    var t = regionPickerTarget;
    if (!t) return null;
    if (t.default_script) return defaultFontOf(latest, t.default_script);
    if (t.slot_id) {
      var slot = slotById(latest, t.slot_id);
      if (!slot) return null;
      return slotDeclaredFont(slot, t.script);
    }
    var s = regionSlotOf(latest, t.page, t.region);
    return (s && s.declared && s.declared[t.script]) || null;
  }

  function openRegionPicker(page, region, script) {
    regionPickerTarget = { page: page, region: region, script: script };
    regionPickerPick = null;
    regionPickerFamLang = "all";
    bindRegionPickerLangOnce();
    syncRegionPickerLang();
    var target = REGION_PAGE_BY_ID[page].name + " · " + REGION_DEF_BY_ID[region].name;
    // 关开关时只有一个字体槽，目标说明不带脚本名
    if (regionIsSplit(latest)) {
      target += " · " + (script === "latin" ? "西文" : "中日韩");
    }
    el("regionPickerTarget").textContent = target;
    var input = el("regionPickerSearch");
    input.value = "";
    renderRegionPickerList("");
    var dlg = el("regionPicker");
    if (typeof dlg.showModal === "function") dlg.showModal();
    else dlg.setAttribute("open", "");
    input.focus();
  }

  function renderRegionPickerList(query) {
    var list = el("regionPickerList");
    list.textContent = "";
    var q = String(query || "").trim();
    var all = (latest && latest.families) || [];
    var families;
    var L = regionPickerFamLang;
    if (L === "all") {
      families = sortFamilies(all);
    } else if (L === "history" || L === "favorites") {
      var allowed = Object.create(null);
      var source = L === "history" ? (latest.history || []) : (latest.favorites || []);
      for (var s = 0; s < source.length; s++) allowed[source[s]] = true;
      families = sortFamilies(all.filter(function (item) { return !!allowed[item.family]; }));
    } else if (L === "cjk") {
      families = sortFamilies(all.filter(function (item) {
        var lang = primaryLangOf(item);
        return lang === "zh" || lang === "ja" || lang === "ko";
      }));
    } else {
      families = sortFamilies(all.filter(function (item) {
        return primaryLangOf(item) === L;
      }));
    }
    var items = families.filter(function (item) { return !q || famHit(item, q); });
    el("regionPickerCount").textContent = q
      ? "找到 " + items.length + " 个 / 共 " + families.length + " 个"
      : items.length + " 个字体族";
    el("regionPickerOk").disabled = !regionPickerPick;
    if (!items.length) {
      list.appendChild(node("li", "region-picker__empty", "没有匹配的字体"));
      return;
    }
    var current = pickerCurrentFamily();
    items.forEach(function (item) {
      var li = node("li");
      var b = node("button", "region-picker__item");
      b.type = "button";
      if (item.family === current) b.setAttribute("data-current", "1");
      if (item.family === regionPickerPick) b.setAttribute("data-picked", "1");
      var name = node("span", null, item.family);
      name.style.fontFamily = cssFamily(item.family);
      b.appendChild(name);
      var tags = node("span", "region-picker__tags");
      if (item.zh || item.zh_extra) tags.appendChild(node("span", "badge", "中"));
      if (item.ja) tags.appendChild(node("span", "badge", "日"));
      if (item.ko) tags.appendChild(node("span", "badge", "韩"));
      if (item.mono) tags.appendChild(node("span", "badge", "等宽"));
      tags.appendChild(node("span", "badge", item.has_bold ? "有粗体" : "无粗体"));
      b.appendChild(tags);
      b.addEventListener("click", function () {
        regionPickerPick = item.family;
        Array.prototype.forEach.call(list.querySelectorAll(".region-picker__item"), function (x) {
          x.removeAttribute("data-picked");
        });
        b.setAttribute("data-picked", "1");
        el("regionPickerOk").disabled = false;
      });
      li.appendChild(b);
      list.appendChild(li);
    });
  }

  function closeRegionPicker() {
    var dlg = el("regionPicker");
    if (dlg.open) dlg.close();
    regionPickerTarget = null;
    regionPickerPick = null;
  }

  function applyRegionPicker() {
    var t = regionPickerTarget;
    var family = regionPickerPick;
    if (!t || !family) return;
    closeRegionPicker();
    if (t.default_script) {
      post("set_default_font", { script: t.default_script, family: family }, "已设置默认字体 = " + family);
      return;
    }
    if (t.slot_id) {
      post("set_slot_font", { id: t.slot_id, script: t.script, family: family }, "已设置字体 = " + family);
      return;
    }
    post("set_region_font", { page: t.page, region: t.region, script: t.script, family: family },
      "已设置 " + REGION_PAGE_BY_ID[t.page].name + " · " + REGION_DEF_BY_ID[t.region].name + " · " +
      (t.script === "latin" ? "西文" : "中日韩") + " = " + family);
  }

  // ---- 区域字体视图：视图切换 --------------------------------------------- //

  function setView(id) {
    ["basic", "region"].forEach(function (v) {
      var tab = el("vt-" + v);
      var panel = el("vp-" + v);
      var on = v === id;
      tab.setAttribute("aria-selected", on ? "true" : "false");
      tab.tabIndex = on ? 0 : -1;
      panel.hidden = !on;
    });
    // 其他设置面板是同一个节点：随视图切到当前视图的左栏，保留控件状态与事件绑定
    var tunePanel = el("tunePanel");
    var leftCol = el("vp-" + id).querySelector(".column--left");
    if (leftCol && tunePanel.parentNode !== leftCol) leftCol.appendChild(tunePanel);
    if (id === "region" && latest) {
      renderRegionView(latest);
    }
    // 记住当前视图，下次打开编辑器回到上次位置（隐私模式失败则忽略）
    try { localStorage.setItem("fp-editor-view", id); } catch (e) { /* ignore */ }
  }

  // ---- 控件接线 ----------------------------------------------------------- //

  el("env").textContent = /Valve Steam Client|Steam/i.test(navigator.userAgent)
    ? "运行环境：Steam 内置浏览器"
    : "运行环境：浏览器";

  el("search").addEventListener("input", function () { renderFamList(); });
  el("famSort").addEventListener("change", function () {
    famSort = this.value === "time" ? "time" : "name";
    renderFamList();
  });
  el("famList").addEventListener("scroll", function () {
    if (!famScrollProgram && performance.now() >= famIgnoreScrollUntil) famUserScrolled = true;
    scheduleFamWindow();
  });
  if (typeof ResizeObserver === "function") {
    new ResizeObserver(function () {
      var w = el("famList").clientWidth;
      if (w !== famMetrics.w) famMetrics.w = -1;  // 宽度变了：重测列数与行高
      scheduleFamWindow();
    }).observe(el("famList"));
  }
  var langBtns = document.querySelectorAll("#famLang .langpill");
  Array.prototype.forEach.call(langBtns, function (btn) {
    btn.addEventListener("click", function () {
      famLang = this.getAttribute("data-lang") || "latin";
      Array.prototype.forEach.call(langBtns, function (b) {
        b.classList.toggle("is-active", b === btn);
      });
      renderFamList();
    });
  });
  // ---- 按语言注入开关与档位（D6 返工：面板 set_split_options 全集，传参逐字对齐面板——
  // cjk_split/synth_weight_none 传新布尔，preview_cache_mb 1-30 整数；
  // 网页固定双行样张，不再读写 preview_level（旧 state 值忽略）。
  // 值校验全靠 RPC 既有归一化，此处不预校验）----
  el("ctlSplit").addEventListener("change", function () {
    post("set_split_options", { cjk_split: this.checked },
      this.checked ? "「按语言注入」已开启" : "「按语言注入」已关闭（两个槽位已清空）");
  });
  el("ctlSynth").addEventListener("change", function () {
    post("set_split_options", { synth_weight_none: this.checked },
      this.checked ? "已关闭合成加粗" : "已允许合成加粗");
  });
  el("ctlItalic").addEventListener("change", function () {
    post("set_italic", { enabled: this.checked },
      this.checked ? "「斜体」已开启" : "「斜体」已关闭");
  });
  el("ctlAutoMap").addEventListener("change", function () {
    post("set_auto_update_map", { enabled: this.checked },
      this.checked ? "「自动更新 UI 映射」已开启" : "「自动更新 UI 映射」已关闭（仅手动更新时联网）");
  });
  // 预览缓存滑块（§2.5.4 同 face 缓存口径）：input 更新 aria-valuetext/output，change 才提交
  el("ctlPvCache").addEventListener("input", function () {
    syncPvSlider(Number(this.value));
  });
  el("ctlPvCache").addEventListener("change", function () {
    var mb = Number(this.value);
    post("set_split_options", { preview_cache_mb: mb }, "预览缓存上限已更新为 " + mb + " MB");
  });

  // face 缓存滑块（§2.5.4）：input 更新 aria-valuetext/output，change 才提交
  function syncSlider(mb) {
    el("faceCacheOut").textContent = mb + " MB";
    el("faceCache").setAttribute("aria-valuetext", mb + " MB");
  }
  el("faceCache").addEventListener("input", function () {
    syncSlider(Number(this.value));
  });
  el("faceCache").addEventListener("change", function () {
    var mb = Number(this.value);
    post("set_face_cache_mb", { value: mb }, "字体缓存上限已更新为 " + mb + " MB");
  });

  // 清除字体缓存：只删 face 缓存（当前注入所需文件由后端保护），不碰样张缓存与上限
  el("clearFaceCache").addEventListener("click", function () {
    var msg = el("faceCacheMsg");
    msg.textContent = "";
    post("clear_font_cache", {}, "字体缓存已清除", function () {
      msg.textContent = "字体缓存已清除";
    });
  });

  el("reapplyBtn").addEventListener("click", function () {
    post("reapply", {}, "已重新注入当前字体");
  });

  // 「清空全局字体」：单击直接执行（无二次确认）
  el("resetBtn").addEventListener("click", function () {
    post("clear_base_font", {}, "已清空全局字体，区域声明已生效");
  });

  // 配置导出 / 导入：按钮文案与提示走 i18n 字典（HTML 默认中文，en 环境由 JS 覆盖）
  el("exportConfigBtn").textContent = slotText("config.export");
  el("importConfigBtn").textContent = slotText("config.import");
  el("exportConfigBtn").title = slotText("config.exportTip");
  el("importConfigBtn").title = slotText("config.importTip");
  el("copyLogBtn").textContent = slotText("config.copyLog");
  el("copyLogBtn").title = slotText("config.copyLogTip");
  el("copyLogBtn").addEventListener("click", copyEditorLog);
  el("refreshMapBtn").textContent = slotText("config.updateMap");
  el("refreshMapBtn").title = slotText("config.updateMapTip");
  el("refreshMapBtn").addEventListener("click", refreshUiMap);
  el("exportConfigBtn").addEventListener("click", exportConfig);
  el("importConfigBtn").addEventListener("click", function () { el("configFileInput").click(); });
  el("configFileInput").addEventListener("change", importConfigFile);

  // 自定义槽面板头两个重置按钮：只清槽字体声明（保留槽定义），全局字体不动
  el("resetSlotsAllBtn").textContent = slotText("slot.resetAll");
  el("resetSlotsPageBtn").textContent = slotText("slot.resetPage");
  el("resetSlotsAllBtn").addEventListener("click", function () {
    post("reset_regions_all", {}, slotText("slot.resetAllDone"));
  });
  el("resetSlotsPageBtn").addEventListener("click", function () {
    var msg = regionPage === "default" ? slotText("slot.resetDefaultDone") : slotText("slot.resetPageDone");
    post("reset_region_page", { page: regionPage }, msg);
  });

  // ---- 主题单按钮：点击循环；方向键也可切换，Enter/Space 走原生 click ----
  var themeBtn = el("themeBtn");
  function cycleTheme(dir) {
    var cur = themeBtn.getAttribute("data-theme-choice") || "auto";
    var idx = THEME_ORDER.indexOf(cur);
    if (idx < 0) idx = 0;
    applyTheme(THEME_ORDER[(idx + (dir || 1) + THEME_ORDER.length) % THEME_ORDER.length], true);
  }
  themeBtn.addEventListener("click", function () { cycleTheme(1); });
  themeBtn.addEventListener("keydown", function (e) {
    if (e.key === "ArrowRight" || e.key === "ArrowDown") {
      e.preventDefault();
      cycleTheme(1);
    } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
      e.preventDefault();
      cycleTheme(-1);
    }
  });

  // ---- 区域字体视图接线 --------------------------------------------------- //

  var viewTabs = Array.prototype.slice.call(
    document.querySelectorAll('#viewTabs [role="tab"]'));
  viewTabs.forEach(function (tab) {
    tab.addEventListener("click", function () { setView(tab.getAttribute("data-view")); });
  });
  el("viewTabs").addEventListener("keydown", function (e) {
    var i = viewTabs.indexOf(document.activeElement);
    if (i < 0) return;
    var next = -1;
    if (e.key === "ArrowRight" || e.key === "ArrowDown") next = (i + 1) % viewTabs.length;
    else if (e.key === "ArrowLeft" || e.key === "ArrowUp") next = (i - 1 + viewTabs.length) % viewTabs.length;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = viewTabs.length - 1;
    if (next < 0) return;
    e.preventDefault();
    viewTabs[next].focus();
    setView(viewTabs[next].getAttribute("data-view"));
  });

  Array.prototype.forEach.call(document.querySelectorAll('input[name="regionPage"]'), function (input) {
    input.addEventListener("change", function () {
      if (!this.checked) return;
      regionPage = this.value;
      try { localStorage.setItem("fp-editor-page", regionPage); } catch (e) { /* ignore */ }
      if (latest) renderRegionView(latest);
      renderZoneLib();  // 右侧库跟随左侧页面
    });
  });

  var regionPickerDlg = el("regionPicker");
  regionPickerDlg.addEventListener("click", function (e) {
    if (e.target === regionPickerDlg) closeRegionPicker();  // closedby="any" 的兜底
  });
  regionPickerDlg.addEventListener("close", function () {
    regionPickerTarget = null;
    regionPickerPick = null;
  });
  el("regionPickerSearch").addEventListener("input", function () {
    renderRegionPickerList(this.value);
  });
  el("regionPickerCancel").addEventListener("click", closeRegionPicker);
  el("regionPickerOk").addEventListener("click", applyRegionPicker);

  // 恢复到上次使用的视图（只认 basic/region，其它值回退 basic）
  var savedView = "basic";
  try {
    var v = localStorage.getItem("fp-editor-view");
    if (v === "region" || v === "basic") savedView = v;
  } catch (e) { /* ignore */ }
  syncPageInputs();   // 用 localStorage 的页面值设置 radio，避免闪回首页
  setView(savedView);
  loadZoneLib();

  // ---- 初始加载：状态接口失败时保留错误提示 ----
  fetch(api("state")).then(function (res) {
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }).then(function (data) {
    renderAll(data);
    renderZoneLib();  // 状态到位后按真实槽列表刷新库的「已添加」状态
  }).catch(function (e) {
    setErr("状态读取失败，请稍后刷新。");
  });
})();
</script>
</body>
</html>
"""
