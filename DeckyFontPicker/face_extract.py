"""字体辅助脚本：从 .ttc/.otc 集合里抽出单个 face、把字体压成 woff2，
或按剔除码位区间生成剔字子集（方案 D：西文槽去中日韩/PUA 字形），
或按保留字符表生成极小子集（列表预览样张懒加载）。

由 main.py 用系统 python3 调用，避免依赖 Decky 内嵌解释器里是否有 fontTools。

用法：
    python3 face_extract.py extract  <集合文件> <face 序号> <输出文件>
    python3 face_extract.py woff2    <输入字体> <输出文件>
    python3 face_extract.py subset   <输入字体> <face 序号> <输出文件> <剔除区间串>
    python3 face_extract.py preview  <输入字体> <face 序号> <输出文件> <保留字符>

subset 模式的退出约定（main.py 据此判定）：
    退出码 0 + 产出文件   -> 已生成剔字子集
    退出码 0 + 无产物     -> cmap 与剔除区间无交集，无需剔字（绝大多数西文字体）
    退出码 1              -> 失败（字体损坏 / 区间串不合法 / 剔完无保留码位等）

preview 模式：只保留 <保留字符> 里出现的码位（样张四语言文本），产物是几 KB 的
裸 sfnt .ttf；让 Steam CEF 能按 @font-face 懒加载每一行预览，而不必抽出整 face。
"""

import os
import sys


def fail(message, code=1):
    sys.stderr.write(str(message) + "\n")
    sys.exit(code)


def _save_atomic(out, save, verify=False):
    """原子落盘：先写 .part，verify=True 时回读校验（失败清掉 .part 再抛），最后 replace。"""
    from fontTools.ttLib import TTFont

    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    tmp = out + ".part"
    save(tmp)
    if verify:
        try:
            TTFont(tmp, lazy=True).close()
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
    os.replace(tmp, out)


def _load_font(path, index):
    """按 index 打开字体：集合（.ttc/.otc）取第 index 个 face，单文件直接打开。"""
    from fontTools.ttLib import TTCollection, TTFont

    if path.lower().endswith((".ttc", ".otc")):
        collection = TTCollection(path, lazy=True)
        if index < 0 or index >= len(collection.fonts):
            fail(f"{os.path.basename(path)} 只有 {len(collection.fonts)} 个 face，取不到 #{index}")
        return collection.fonts[index]
    return TTFont(path, lazy=True)


def _parse_indexed(argv, usage):
    """解析 <输入字体> <face 序号> <输出文件> <附加参数> 形式参数。"""
    if len(argv) < 6:
        fail(usage)
    src, index, out, extra = argv[2], int(argv[3]), argv[4], argv[5]
    if not os.path.isfile(src):
        fail(f"找不到字体文件 {src}")
    return src, index, out, extra


def _do_subset(font, unicodes, out):
    """subset/preview 共用管线：给定保留码位表,产出裸 sfnt 子集并原子落盘。
    保存后回读一遍确保表结构可用;回读失败清掉 .part 再抛。"""
    from fontTools import subset as ft_subset

    options = ft_subset.Options()
    # 与实现前实测基线同参：保留全部 layout feature（kern 等）与全部 name 记录。
    # 注意子集后字形名会按 AGL 重生成，消费方一律按码位对齐，不要依赖字形名。
    options.layout_features = ["*"]
    options.name_IDs = ["*"]
    subsetter = ft_subset.Subsetter(options=options)
    subsetter.populate(unicodes=unicodes)
    subsetter.subset(font)
    # 输出一律为裸 sfnt（输入若是 woff/woff2，读入时 fontTools 会记下 flavor，
    # 不清掉会把 woff2 字节存进 .ttf 文件名里；ttc/woff 容器格式同样不继承），文件名固定 .ttf
    font.flavor = None

    _save_atomic(out, font.save, verify=True)
    return 0


def main(argv):
    if len(argv) < 4:
        fail("参数不足")
    mode = argv[1]

    try:
        from fontTools.ttLib import TTCollection, TTFont
    except Exception as exc:
        fail(f"fontTools 不可用: {exc}")

    if mode == "extract":
        if len(argv) < 5:
            fail("extract 模式参数不足：extract <集合文件> <face 序号> <输出文件>")
        src, index, out = argv[2], int(argv[3]), argv[4]
        if not os.path.isfile(src):
            fail(f"找不到字体文件 {src}")
        collection = TTCollection(src, lazy=True)
        if index < 0 or index >= len(collection.fonts):
            fail(f"{os.path.basename(src)} 只有 {len(collection.fonts)} 个 face，取不到 #{index}")
        font = collection.fonts[index]
        # 保存后立刻回读一遍，确保文件完整、表结构可用
        _save_atomic(out, font.save, verify=True)
        return 0

    if mode == "woff2":
        if len(argv) < 4:
            fail("woff2 模式参数不足：woff2 <输入字体> <输出文件>")
        src, out = argv[2], argv[3]
        if not os.path.isfile(src):
            fail(f"找不到字体文件 {src}")
        font = TTFont(src)
        font.flavor = "woff2"
        _save_atomic(out, font.save)
        font.close()
        return 0

    if mode == "preview":
        # 列表样张懒加载：只保留样张文本用到的码位，把 .ttc 整 face（十几 MB）
        # 变成几 KB 的子集。CEF 里按 family 名引用系统字体必然 fallback（沙箱内
        # fontconfig 看不到宿主字体），只有 @font-face + 本地 URL 才生效。
        src, index, out, chars = _parse_indexed(
            argv, "preview 模式参数不足：preview <输入字体> <face 序号> <输出文件> <保留字符>")
        unicodes = sorted({ord(ch) for ch in chars if ord(ch) >= 32})
        if not unicodes:
            fail("保留字符表为空")

        font = _load_font(src, index)
        return _do_subset(font, unicodes, out)

    if mode == "subset":
        # 方案 D 剔字：读 face 的 cmap，与剔除区间求交；交集非空才生成
        # 「cmap − 掩码」子集。掩码常量在 main.py（分基线版 / 含 CJK 标点版），
        # 这里只收区间串（"2E80-2FDF,4E00-9FFF,…" 十六进制），保持通用。
        src, index, out, ranges_arg = _parse_indexed(
            argv, "subset 模式参数不足：subset <输入字体> <face 序号> <输出文件> <剔除区间串>")
        mask = []
        for token in ranges_arg.split(","):
            token = token.strip()
            if not token:
                continue
            lo, sep, hi = token.partition("-")
            try:
                start = int(lo, 16)
                end = int(hi, 16) if sep else start
            except ValueError:
                fail(f"剔除区间串不合法: {token}")
            if end < start:
                fail(f"剔除区间串不合法（终点小于起点）: {token}")
            mask.append((start, end))
        if not mask:
            fail("剔除区间串为空")

        font = _load_font(src, index)
        cmap = font.getBestCmap()
        kept = [cp for cp in cmap if not any(lo <= cp <= hi for lo, hi in mask)]
        if len(kept) == len(cmap):
            # 交集为空：不产出文件，调用方原样使用原始 face
            print("subset: cmap 与剔除区间无交集，跳过（不产出文件）")
            return 0
        if not kept:
            fail("剔除后没有保留任何码位（该字体全部落在掩码内），拒绝产出空字体")

        return _do_subset(font, kept, out)

    fail(f"未知模式 {mode}")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
