# -*- coding: utf-8 -*-
"""斜体合成墨迹裁切补偿规则（静态 CSS，仅在斜体开启时输出）。

依据：2026-12-16 研究 + 2026-12-18 在最新 Steam/CEF 上的临时样式实测。
实测最大越界 0.233em，取 0.25em 余量。CEF 隔离探针证明
`overflow:clip` + `overflow-clip-margin` 会真正扩展裁剪边界
（hidden 即使带 margin 也不生效）。

选择器按 2026-12-18 当前 Steam build 的 class 重新测定：
旧文档里的 2ADpT/26RbF/3gwMk/3x-ZK/69cJpz 在本机已 0 命中。
wClSnbWsCHk 若直接改 overflow:clip 会让离屏轮播项宽度从 53px 涨到 383px，
必须同时 `min-width:0` 保持 flex 项原宽度（实测 geoDelta=0）。
"""

ITALIC_CLIP_MARGIN = "0.25em"

# (selector, css_declarations)；同一规则只写实测通过的组合。
ITALIC_CLIP_RULES = (
    ('[class*="mD402PM9LNI"]',
     'overflow:clip!important;overflow-clip-margin:0.25em!important;'),
    ('[class*="NbIMWHffcxM"]',
     'overflow:clip!important;overflow-clip-margin:0.25em!important;'),
    ('[class*="UezQQmp7WEg"][class*="_7binBMtXv2E"]',
     'overflow:clip!important;overflow-clip-margin:0.25em!important;'),
    # 容器自身 font-size=12px，内部卡片标题是 18px：0.25em 只有 3px，盖不住 18px
    # 标题的合成斜体墨迹越界（~4px，还需盖住子层的裁剪边界），这里按 0.5em（6px）留余量。
    ('[class*="UezQQmp7WEg"][class*="wClSnbWsCHk"]',
     'overflow:clip!important;overflow-clip-margin:0.5em!important;min-width:0!important;'),
    ('[class*="UezQQmp7WEg"][class*="ZZkmNwpwp2o"]',
     'overflow:clip!important;overflow-clip-margin:0.25em!important;'),
    ('[class*="aPXbO-byVuA"]',
     'overflow:clip!important;overflow-clip-margin:0.25em!important;'),
)


def italic_clip_css():
    """返回斜体裁切补偿 CSS 行列表；规则为空时返回空列表。"""
    return [f"{selector}{{{decls}}}" for selector, decls in ITALIC_CLIP_RULES
            if selector and decls]
