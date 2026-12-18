from __future__ import annotations

import bisect
import hashlib
import os
import time

from .config import (CACHE_DIR, CACHE_EXTS, CACHE_KEEP_FILES, COLLECTION_EXT, DIRECT_EXT,
LATIN_STRIP_RANGES_BASE, MIME_BY_EXT,
                     PREVIEW_CACHE_SUBDIR, PREVIEW_SAMPLE_CHARS, WOFF2_MAX_BYTES,
                     _PREVIEW_NO_GLYPH_FACES)
from .util import (_cache_key, _elapsed_ms, _helper, _human_size, _run, _system_python,
                   _touch, log)
from .fonts import (_face_score, _family_map, _family_variant, _parse_charset, _pick_faces,
                    _pick_italic_faces, _strip_variant, guard_italic_faces)
from .state import _face_cache_mb_of, _preview_cache_mb_of, read_state


def _is_cache_file(path):
    if not path:
        return False
    return os.path.dirname(os.path.abspath(path)) == os.path.abspath(CACHE_DIR)


def _prune_font_cache(protect=(), limit_bytes=None):
    """主 face 缓存按字节预算 LRU 修剪（A1：从「9 个文件数上限」改为字节上限）。

    protect 里的文件（当前注入所需，cache_files_for_state 反推的产物）一定保留、
    且占用预算——保护集先吃额度（这与 test_cache_prune_f4 T2/T6/T10 断言一致），
    其余 face 按 mtime 降序（命中缓存会 _touch 刷新，mtime 即最近使用时间）
    逐个累加体积：累计不超剩余预算
    （face_cache_mb * 1024 * 1024）则保留，一旦累计将超预算，从该文件起全部删除
    （更旧的不再考虑保留）；单个文件自身大于预算且非保护 → 也删（下次应用重抽取，
    可接受）。
    limit_bytes 仅供测试注入；缺省从 state 读 face_cache_mb（64-1024 MB，默认 256，
    旧 state 缺键即默认）。只处理缓存目录顶层 *.ttf/*.otf/*.woff/*.woff2，不删目录、
    不碰 preview/ 子目录与其它文件；删除失败只记日志，不抛异常影响注入。
    返回删除数量（含 .part 收尾）。*.part 为 helper 崩溃残留的临时文件
    （face_extract.py 原子改名前写 out+".part"），超 5 分钟的在此收尾删除。
    """
    if limit_bytes is None:
        limit_bytes = _face_cache_mb_of(read_state()) * 1024 * 1024
    protected = {os.path.abspath(p) for p in protect if p}
    try:
        names = os.listdir(CACHE_DIR)
    except OSError:
        return 0
    # helper 崩溃残留的 *.part 临时文件（face_extract.py 写 out+".part"，原子改名前
    # 崩溃即残留）。不占字节预算，单独按超时收尾：超过 5 分钟的删掉，新鲜的留着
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
    mb = limit_bytes // (1024 * 1024)
    # 保护集体积直接取上方 os.stat 已存的 st.st_size，不再 getsize 重复 stat
    keepers = [p for p, _ in entries if p in protected]
    kept_bytes = sum(st.st_size for p, st in entries if p in protected)
    budget_left = max(0, limit_bytes - kept_bytes)
    removed = 0
    overflow = False  # 预算一旦打满，更旧的（mtime 更小）一律删，不再回补保留
    for path, st in entries:
        if path in protected:
            continue
        size = st.st_size
        if not overflow and size <= budget_left:
            keepers.append(path)
            kept_bytes += size
            budget_left -= size
            continue
        overflow = True
        name = os.path.basename(path)
        try:
            os.remove(path)
        except OSError as exc:
            log(f"缓存清理失败：{name}（{_human_size(size)}）删除不了（{exc.strerror or exc}），先留着")
            continue
        removed += 1
        log(f"缓存清理：删除 {name}（{_human_size(size)}），原因：face 缓存字节上限 {mb} MB，它不在预算内")
    if removed or part_removed:
        total_bytes = sum(st.st_size for _p, st in entries)
        extra = f"，另有残留临时文件 {part_removed} 个" if part_removed else ""
        log(f"缓存清理：原有 {len(entries)} 个共 {_human_size(total_bytes)}，"
            f"保留 {len(keepers)} 个共 {_human_size(kept_bytes)}（上限 {mb} MB）{extra}")
    return removed + part_removed


def _clear_font_cache(protect=()):
    """清空主 face 缓存目录顶层的字体缓存，保留当前注入所需文件。

    边界与 _prune_font_cache 一致：只处理顶层 *.ttf/*.otf/*.woff/*.woff2，
    不删目录、不碰 preview/ 子目录与其它文件。protect 由 cache_files_for_state
    反推——当前已注入的字体文件必须保留，否则 CSS 里的字体 URL 会 404。
    删除失败（例如文件正被占用）只记日志并继续，返回统计供前端反馈。
    """
    protected = {os.path.abspath(p) for p in protect if p}
    try:
        names = os.listdir(CACHE_DIR)
    except OSError:
        return {"removed": 0, "freed": 0, "kept": 0, "failed": 0}
    removed = kept = failed = 0
    freed = 0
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
        if os.path.abspath(path) in protected:
            kept += 1
            continue
        try:
            os.remove(path)
        except OSError as exc:
            failed += 1
            log(f"清除字体缓存：{name} 删除失败（{exc.strerror or exc}），可能正被占用，保留")
            continue
        removed += 1
        freed += st.st_size
    log(f"清除字体缓存：删除 {removed} 个，释放 {_human_size(freed)}；"
        f"保留当前注入 {kept} 个；失败 {failed} 个")
    return {"removed": removed, "freed": freed, "kept": kept, "failed": failed}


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
    """预览子集专用目录：避开主 face 的 字节预算 LRU（只扫 CACHE_DIR 顶层）。"""
    return os.path.join(CACHE_DIR, PREVIEW_CACHE_SUBDIR)


def _prune_preview_cache(limit_bytes=None):
    """preview 子集缓存回收：按 mtime LRU 保留最近使用，只按字节总量上限
    （默认取 state 的 preview_cache_mb，1-30MB 可调），不再限制文件数；
    *.part 为 helper 崩溃残留,超 5 分钟收尾删除。
    只扫 CACHE_DIR/preview/ 子目录,不碰主 face 的 字节预算 LRU。返回删除数量。"""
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


def _preview_upright_faces(entry):
    """家族里可参与字重匹配的竖排 face：按 CSS 字重去重，每个字重取最合适的一个。"""
    faces = entry["faces"]
    zh_faces = [f for f in faces if f["zh"]]
    pool = zh_faces or faces
    upright = [f for f in pool
               if "italic" not in (f.get("style") or "").lower()
               and "oblique" not in (f.get("style") or "").lower()]
    if upright:
        pool = upright
    by_weight = {}
    for f in pool:
        w = f["weight"]
        prev = by_weight.get(w)
        if prev is None or (_face_score(f), f["collection"]) < (_face_score(prev), prev["collection"]):
            by_weight[w] = f
    return sorted(by_weight.items())


def _target_preview_weight(weights, target):
    """按 CSS 字重匹配规则取该请求最可能命中的真实字重。

    ≤500 优先向下取（400→300 而非 500），>500 优先向上取（600→700），
    与浏览器 font-weight 匹配顺序一致；只用于挑出「400 / 600 / 700」三个目标面，
    不把家族所有字重都抽一遍（面板预热是逐族进行的，全量会成倍放大）。
    """
    if target <= 500:
        below = [w for w in weights if w <= target]
        if below:
            return max(below)
        return min(weights)
    above = [w for w in weights if w >= target]
    if above:
        return min(above)
    return max(weights)


def _subset_preview_face(face, family, variant=""):
    # 子集缓存键 = face 文件 + 实例 + 文本盐 + 地区变体。变体必须进键：
    # 同一 face 文件可能以 SC/TC/HK 等族名暴露，简繁样张字形不能互相复用。
    key_salt = "#pv2" + ("#" + variant if variant else "")
    key = hashlib.sha1(
        (face["file"] + "#" + str(face["index"]) + key_salt).encode("utf-8")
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


def _prepare_preview_faces(family):
    """返回 [(css_weight, (path, mime)), ...]：只含样张字符的极小子集，按真实字重升序。

    为「400 / 600 / 700 三个请求挑最接近的真实面」准备候选：从家族竖排 face 里
    按 CSS 匹配规则各取一个目标面（最多 3 条）。600 有真 SemiBold 时命中 600，
    没有时按规则命中最近的真粗；不会把家族所有字重都抽一遍（面板预热逐族进行，
    全量会成倍放大）。仍只对当前滚进视口的 family 调用，不预取其它字体。
    """
    entry = _family_map().get(family)
    if entry is None:
        return None
    variant = _family_variant(family, entry)
    choices = _preview_upright_faces(entry)
    if not choices:
        return None
    weights = [w for w, _ in choices]
    targets = {_target_preview_weight(weights, 400),
               _target_preview_weight(weights, 600),
               _target_preview_weight(weights, 700)}
    choices = [(w, f) for w, f in choices if w in targets]
    base_weight = _target_preview_weight(weights, 400)
    base = dict(choices)[base_weight]

    # 无样张字形检查放在 woff2 缓存命中之前：1.4.23 遗留的空字形 woff2
    # （CEF 判定不可解析、FontFace.load() 报网络错误的那批）也永远不会再被返回。
    if not _face_has_sample_glyphs(base, family):
        log(f"预期失败：字体 {family!r} 不含样张字符（cmap 无样张码位），跳过子集与注册")
        raise _NoSampleGlyphs(family)

    out = []
    seen = set()
    for weight, face in choices:
        ident = (face["file"], face["index"])
        if ident in seen:
            continue
        seen.add(ident)
        if face is not base and not _face_has_sample_glyphs(face, family):
            log(f"预期失败：字体 {family!r} 的字重 {weight} 面不含样张字符，跳过")
            continue
        try:
            pair = _subset_preview_face(face, family, variant)
        except Exception as exc:
            if face is base:
                raise
            log(f"预览子集失败（{os.path.basename(face['file'])}#{face['index']}）: {exc}，跳过该字重")
            continue
        out.append((weight, pair))
    return out or None


def _prepare_preview_italic_faces(family):
    """预览卡真实斜体面：按注入同款守卫选面并抽极小子集，返回 [(css_weight, (path, mime)), ...]。

    与注入口径一致：先 `_pick_italic_faces` 取 400/500/700 斜体面，再用
    `guard_italic_faces`（synth_weight_none 缺省开）决定是否注册真斜体；
    无斜体面或缺面回退时返回 []，前端只加 font-style:italic 由浏览器合成 14°。
    """
    entry = _family_map().get(family)
    if entry is None:
        return []
    italic_map = _pick_italic_faces(entry, prefer_zh=True)
    if not italic_map:
        return []
    synth_none = bool(read_state().get("synth_weight_none", True))
    reg, med, bold = _pick_faces(entry, prefer_zh=True)
    normal_weights = {w for w, face in zip((400, 500, 700), (reg, med, bold)) if face is not None}
    guarded = guard_italic_faces(normal_weights, italic_map, synth_none)
    if not guarded:
        return []
    variant = _family_variant(family, entry)
    out = []
    seen = set()
    for weight in sorted(guarded):
        face = guarded[weight]
        ident = (face["file"], face["index"])
        if ident in seen:
            continue
        seen.add(ident)
        if not _face_has_sample_glyphs(face, family):
            log(f"预览斜体 {family!r} 字重 {weight} 面不含样张字符，跳过")
            continue
        try:
            pair = _subset_preview_face(face, family, variant)
        except Exception as exc:
            log(f"预览斜体子集失败（{os.path.basename(face['file'])}#{face['index']}）: {exc}，跳过该字重")
            continue
        out.append((weight, pair))
    return out


def _prepare_preview_face(family):
    """兼容旧调用：返回 (regular, bold) 两个 pair；bold 取 ≥600 中最接近 700 的真面。"""
    faces = _prepare_preview_faces(family)
    if not faces:
        return None
    by_weight = dict(faces)
    base_weight = min(by_weight, key=lambda w: abs(w - 400))
    bold_weight = None
    bold_candidates = [w for w in by_weight if w >= 600]
    if bold_candidates:
        bold_weight = min(bold_candidates, key=lambda w: abs(w - 700))
    bold = by_weight.get(bold_weight) if bold_weight is not None and bold_weight != base_weight else None
    return by_weight[base_weight], bold


def cache_files_for_state(state, families):
    """按 state 反推当前注入会用到的缓存文件名(零抽取)。
    "state → 预期缓存名"推导的唯一入口:启动保护集与 _prepare_extract 的实际产物键名
    共用 _pick_faces/_cache_key 原语,规则变更只改这里(一致性由 _tests_v1420 测试守护)。

    family / family_cjk → _pick_faces 选面 → _cache_key → {key}.ttf/.woff2；
    主开关开启时西文槽的剔字产物 {key}.latin{掩码版本}.ttf/.woff2 一并保护
    （旧掩码版本的剔字产物不在保护集内，视为陈旧缓存照常清理）。
    字体已卸载则选不到 face，自然跳过；单文件字体不进缓存，反推不到文件名也无妨。
    只做键名拼装，不抽取、不落盘。
    """
    names = []

    def full_names(face):
        key = _cache_key(face)
        return (os.path.join(CACHE_DIR, f"{key}.ttf"), os.path.join(CACHE_DIR, f"{key}.woff2"))

    split_on = bool(state.get("cjk_split"))
    synth_none = bool(state.get("synth_weight_none", True))
    italic_on = bool(state.get("italic", False))
    family = state.get("family")
    if family and family in families:
        entry = families[family]
        reg, med, bold = _pick_faces(entry, prefer_zh=not split_on)
        registered = (reg, med if split_on else None, bold)
        for face in registered:
            if face is None:
                continue
            names.extend(full_names(face))
            if split_on:
                variant = _strip_variant()
                key = _cache_key(face)
                names.append(os.path.join(CACHE_DIR, f"{key}{variant}.ttf"))
                names.append(os.path.join(CACHE_DIR, f"{key}{variant}.woff2"))
        if italic_on:
            normal_weights = {w for w, face in zip((400, 500, 700), registered)
                              if face is not None}
            guarded = guard_italic_faces(
                normal_weights, _pick_italic_faces(entry, prefer_zh=not split_on),
                synth_none)
            for face in guarded.values():
                names.extend(full_names(face))
    if split_on:
        cjk_family = state.get("family_cjk")
        if cjk_family and cjk_family in families:
            entry = families[cjk_family]
            reg, med, bold = _pick_faces(entry, prefer_zh=True)
            picked = (reg, med, bold)
            for face in picked:
                if face is not None:
                    names.extend(full_names(face))
            if italic_on:
                normal_weights = {w for w, face in zip((400, 500, 700), picked)
                                  if face is not None}
                guarded = guard_italic_faces(
                    normal_weights, _pick_italic_faces(entry, prefer_zh=True), synth_none)
                for face in guarded.values():
                    names.extend(full_names(face))
    return names


def _protected_cache_files(state, families):
    """启动清理的保护集(委托 cache_files_for_state)。"""
    return cache_files_for_state(state, families)
