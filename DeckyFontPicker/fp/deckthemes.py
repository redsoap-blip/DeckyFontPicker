"""DeckThemes CSS class 翻译表接入（参考 CSS Loader `css_inject.py` / `main.py`）。

CSS Loader 的自动修复机制：DeckThemes 把 Steam 客户端历代改名的 CSS class 收进
`https://api.deckthemes.com/stable.json`（beta 通道为 `beta.json`），结构为
`{canonical_uid: [旧别名1, 旧别名2, ..., 最新 class]}`，每条的最后一个元素是
当前版本 class。CSS Loader 把 `旧 class → 最新 class` 做成表，再用正则替换主题 CSS
里的 `.xxx` 与 `[class…="xxx"]`。

本模块照搬它的取表与建表方式：
- 拉取 stable.json（测试版用 beta.json），缓存到 `RUNTIME_DIR/css_translations.json`
  （beta 缓存为 `css_translations_beta.json`）；每个进程首次取表时后台查一次
  （不做 24h 周期轮询，Steam 更新后由用户点编辑器「更新 UI 映射」按钮走 refresh_now
  手动刷新）；离线/失败沿用缓存；state.auto_update_map=false 时不做自动联网检查
  （只读本地缓存，手动刷新不受影响）；
- 表来源按 Steam 分支自动选择（旧环境变量 `DFP_TRANSLATIONS_BETA=1` 仍兼容，仅作
  开发覆盖）：与 CSS Loader 同款读 `~/.steam/steam/package/beta`，内容不是
  `steamdeck_stable` 即按测试版处理；
- 后台拉取成功后若映射内容相对旧表有变化，通过 `set_on_change` 注册的回调通知
  插件（插件调度回事件循环重新应用槽 CSS，不用等手动按钮/重启）；
- `latest = arr[-1]`，其余别名映射到 latest；
- FontPicker 的槽 selector 常写成片段形式 `[class*="3CRLA"]`（不是完整 class），
  所以除了逐字命中，还做「别名包含该片段且最新值唯一」的反查，把片段换成最新 class；
- 只翻译 selector 里的 class token；`#header` / `#Footer` / `.groupName` 等结构或语义
  部分不动；翻译无结果时原样返回，绝不抛异常、绝不影响注入。

翻译发生在 CSS 生成时（`region.build_slot_css`），不改 state / 预设库原文；等 DeckThemes
把新一代 class 追进表后，下一次生成 CSS 自动生效，无需逐个检测元素。
"""

from __future__ import annotations

import json
import os
import re
import ssl
import threading
import time
import urllib.request

from .config import RUNTIME_DIR
from .util import log

STABLE_URL = "https://api.deckthemes.com/stable.json"
BETA_URL = "https://api.deckthemes.com/beta.json"
CACHE_FILE = os.path.join(RUNTIME_DIR, "css_translations.json")
CACHE_FILE_BETA = os.path.join(RUNTIME_DIR, "css_translations_beta.json")
STEAM_BETA_FILE = os.environ.get("DFP_STEAM_BETA_FILE") or os.path.expanduser(
    "~/.steam/steam/package/beta")
RETRY_BACKOFF = 300          # 拉取失败后 5 分钟内不再自动重试
FETCH_TIMEOUT = 6            # 单次 socket 操作超时；完整下载 2.5MB 实测可到 ~9s
WAIT_TIMEOUT = 24            # 手动刷新等待线程结束的上限（RPC 桥总超时 30s）

CHANNEL_STABLE = "stable"
CHANNEL_BETA = "beta"

_lock = threading.Lock()
_on_change = None            # 后台拉取到「内容变化」时回调（由插件注册，工作线程调用）
_state = {
    "raw": None,
    "map": {},               # 旧 class 全名 → 最新 class 全名
    "mtime": 0.0,
    "cache_path": None,      # 当前 map 来自哪个缓存文件（stable / beta 各一份）
    "last_try": 0.0,
    "last_ok_at": 0.0,       # 最近一次成功拉取时间
    "last_channel": None,    # 最近一次成功拉取所用通道（stable / beta）
    "in_flight_channel": None,  # 当前/最近一次在途拉取所用通道
    "last_error": None,      # 最近一次拉取失败原因（成功后清空）
    "loading": False,
    "checked": False,        # 本进程是否已发起过一次检查（插件启动后先查一次表）
    "thread": None,          # 当前在途的后台拉取线程（供 refresh_now_status 等待）
}

# `[class*="xxx"]` / `[class="xxx"]` / `[class^="xxx"]` 等属性选择器（双/单引号都认）
_ATTR_RE = re.compile(
    r'(?P<head>\[\s*class\s*[~|^$*]?=\s*)(?P<q>["\'])(?P<val>[^"\']+)(?P=q)(?P<tail>\s*\])')
# .class 选择器（仅处理精确全名命中，避免误伤 .groupName 这类语义类）
_DOT_RE = re.compile(r'\.(-?[_a-zA-Z][\w-]*)')


def steam_beta_active():
    """与 CSS Loader 同款：package/beta 存在且内容不是 steamdeck_stable 即测试版。"""
    try:
        with open(STEAM_BETA_FILE, "r", encoding="utf-8", errors="replace") as fp:
            content = fp.read().strip()
    except OSError:
        return False
    return content not in ("steamdeck_stable",)


def resolve_channel():
    """自动选择 stable / beta；旧环境变量 DFP_TRANSLATIONS_BETA=1 仍可强制 beta。"""
    env = os.environ.get("DFP_TRANSLATIONS_BETA", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return CHANNEL_BETA
    return CHANNEL_BETA if steam_beta_active() else CHANNEL_STABLE


def _translations_url(channel=None):
    channel = channel or resolve_channel()
    return BETA_URL if channel == CHANNEL_BETA else STABLE_URL


def _cache_file_for(channel):
    return CACHE_FILE_BETA if channel == CHANNEL_BETA else CACHE_FILE


def set_on_change(callback):
    """注册「后台拉取到内容变化」回调（插件传入；传 None 取消）。"""
    global _on_change
    with _lock:
        _on_change = callback


def _build_mapping(raw):
    """{canonical: [别名..., 最新]} → {旧 class: 最新 class}（与 CSS Loader 同规则）。"""
    out = {}
    if not isinstance(raw, dict):
        return out
    for _uid, arr in raw.items():
        if not isinstance(arr, (list, tuple)) or len(arr) < 2:
            continue
        latest = arr[-1]
        if not isinstance(latest, str) or not latest:
            continue
        for alias in arr[:-1]:
            if isinstance(alias, str) and alias and alias != latest:
                out[alias] = latest
    return out


def _load_cache_locked(channel=None):
    """读磁盘缓存（按通道各一份；文件被外部更新时按 mtime 重新载入）。"""
    channel = channel or resolve_channel()
    path = _cache_file_for(channel)
    try:
        st = os.stat(path)
    except OSError:
        return
    if (_state["map"] and _state.get("cache_path") == path
            and st.st_mtime <= _state["mtime"]):
        return
    try:
        with open(path, "r", encoding="utf-8") as fp:
            raw = json.load(fp)
        mapping = _build_mapping(raw)
        if not mapping:
            return
        _state["raw"] = raw
        _state["map"] = mapping
        _state["mtime"] = st.st_mtime
        _state["cache_path"] = path
        log(f"[DeckThemes] 已加载 class 翻译表（{channel}）："
            f"{len(mapping)} 条别名 / {len(raw)} 个组件")
    except Exception as exc:  # 缓存损坏不影响注入
        log(f"[DeckThemes] 读取翻译表缓存失败：{exc}")


def _ssl_context():
    """Decky 的 PluginLoader 环境里 urllib 默认 CA 路径可能不可用
    （实测报 unable to get local issuer certificate）；显式指定 certifi / 系统证书包。"""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    for path in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem"):
        if os.path.exists(path):
            try:
                return ssl.create_default_context(cafile=path)
            except Exception:
                pass
    return ssl.create_default_context()


def _refresh_worker(channel, manual=False):
    cache_file = _cache_file_for(channel)
    try:
        req = urllib.request.Request(
            _translations_url(channel), headers={"User-Agent": "DeckyFontPicker"})
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT, context=_ssl_context()) as resp:
            data = resp.read()
        raw = json.loads(data.decode("utf-8"))
        if not isinstance(raw, dict) or not raw:
            raise ValueError("翻译表为空或格式不是对象")
        mapping = _build_mapping(raw)
        os.makedirs(os.path.dirname(cache_file), exist_ok=True)
        tmp = cache_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(raw, fp, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, cache_file)
        with _lock:
            changed = mapping != _state["map"]
            _state["raw"] = raw
            _state["map"] = mapping
            _state["mtime"] = time.time()
            _state["cache_path"] = cache_file
            _state["last_try"] = time.time()
            _state["last_ok_at"] = time.time()
            _state["last_channel"] = channel
            _state["last_error"] = None
            _state["loading"] = False
            callback = _on_change if changed else None
        log(f"[DeckThemes] 已更新 class 翻译表（{channel}）："
            f"{len(mapping)} 条别名 / {len(raw)} 个组件（内容变化={changed}）")
        # 后台自动拉取到新表才回调；手动刷新由 refresh_translations 自己重应用并回包
        if callback is not None and not manual:
            try:
                callback(channel)
            except Exception as exc:
                log(f"[DeckThemes] 翻译表更新回调失败：{exc}")
    except Exception as exc:
        with _lock:
            _state["last_try"] = time.time()
            _state["last_error"] = str(exc)
            _state["loading"] = False
        log(f"[DeckThemes] 拉取翻译表失败（沿用缓存/原 selector）：{exc}")


def _auto_update_enabled():
    """state.auto_update_map（缺省关）；读 state 失败时按关处理，不联网。"""
    try:
        from .state import read_state
        return bool(read_state().get("auto_update_map", False))
    except Exception:
        return False


def trigger_auto_check():
    """重新开启自动更新时调用：重置本进程检查标记并立即后台查一次（受失败退避约束）。"""
    with _lock:
        _state["checked"] = False
    return get_mapping()


def get_mapping(refresh=False, wait=False):
    """返回当前映射快照。每个进程首次调用时后台查一次表（非周期轮询）；
    refresh=True（手动按钮/refresh_now）强制拉一次。不阻塞 CSS 生成。
    state.auto_update_map=false 时跳过自动联网检查，仍加载本地缓存。"""
    channel = resolve_channel()
    auto = _auto_update_enabled()
    for attempt in range(2):
        now = time.time()
        with _lock:
            _load_cache_locked(channel)
            retry_ok = (now - _state["last_try"] > RETRY_BACKOFF)
            manual = bool(refresh)
            # 只在「本进程还没查过」且允许自动更新时后台查一次；不再按 24h TTL 周期刷新
            need = manual or (auto and (not _state["checked"]) and retry_ok)
            if need and not _state["loading"]:
                _state["loading"] = True
                _state["checked"] = True
                _state["last_try"] = now
                _state["in_flight_channel"] = channel
                thread = threading.Thread(
                    target=_refresh_worker, args=(channel, manual),
                    daemon=True, name="dfp-deckthemes")
                _state["thread"] = thread
                thread.start()
            join_target = _state["thread"] if wait else None
        if join_target is not None and join_target.is_alive():
            # join 不能占着 _lock：worker 收尾也要拿锁
            join_target.join(WAIT_TIMEOUT)
        with _lock:
            # 切换来源时若撞上另一通道的在途自动拉取：等完它再为新通道拉一次
            if (manual and attempt == 0 and not _state["loading"]
                    and _state.get("in_flight_channel") != channel):
                continue
            return _state["map"]


def get_status():
    """翻译表状态快照（供编辑器按钮显示结果/测试用）。"""
    channel = resolve_channel()
    with _lock:
        _load_cache_locked(channel)
        raw = _state["raw"]
        return {
            "aliases": len(_state["map"]),
            "components": len(raw) if isinstance(raw, dict) else 0,
            "cache_mtime": _state["mtime"],
            "last_try": _state["last_try"],
            "last_ok_at": _state["last_ok_at"],
            "last_error": _state["last_error"],
            "loading": bool(_state["loading"]),
            "channel": channel,
            "last_channel": _state.get("last_channel"),
            "steam_beta": steam_beta_active(),
            "auto_update": _auto_update_enabled(),
        }


def refresh_now():
    """强制同步刷新（手动更新按钮/测试用）；返回最新映射。"""
    return get_mapping(refresh=True, wait=True)


def refresh_now_status():
    """强制同步刷新；返回刷新后的 get_status() 快照。"""
    get_mapping(refresh=True, wait=True)
    return get_status()


def _resolve_value(value, mapping):
    """把 selector 里的 class 片段解析为最新 class；无把握时返回 None。"""
    if not value:
        return None
    direct = mapping.get(value)
    if direct:
        return direct
    latest_hits = {}
    for old, new in mapping.items():
        if value in old:
            latest_hits[new] = latest_hits.get(new, 0) + 1
    if len(latest_hits) == 1:
        return next(iter(latest_hits))
    return None  # 0 个：表中没有；多个不同最新值：有歧义，宁可不翻


def translate_selector(selector, mapping=None):
    """把 selector 中能查到映射的 class token 换成当前版本 class（失败原样返回）。"""
    if not isinstance(selector, str) or not selector:
        return selector
    if mapping is None:
        mapping = get_mapping()
    if not mapping:
        return selector

    def repl_attr(match):
        value = match.group("val")
        new = _resolve_value(value, mapping)
        if not new or new == value:
            return match.group(0)
        return match.group("head") + match.group("q") + new + match.group("q") + match.group("tail")

    out = _ATTR_RE.sub(repl_attr, selector)

    def repl_dot(match):
        token = match.group(1)
        new = mapping.get(token)
        if not new or new == token:
            return match.group(0)
        return "." + new

    return _DOT_RE.sub(repl_dot, out)
