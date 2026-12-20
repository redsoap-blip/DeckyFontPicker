# -*- coding: utf-8 -*-
"""Font Picker 插件入口。

- 字体枚举：fc-list 按 face 读取（family/style/weight/file/index/format/lang）
- 投递方式只有抽取嵌入（extract）：
  @font-face + 本地 HTTP 服务（127.0.0.1 + 随机端口 + 随机 token），
  .ttc/.otc 用 fontTools 抽出实际用到的 face，缓存到插件自己的缓存目录。
- 样式注入：调用 Decky 自身的 legacy 方法 inject_css_into_tab / remove_css_from_tab
  （不写 ~/homebrew/themes，不依赖 CSS Loader）；tab 发现 / 验活 / 弹窗监听一律走
  CEF 调试口。
- 例外：notificationtoasts_* 弹窗窗口由 CEF 调试口的浏览器级 websocket 事件监听
  注入（见 TOAST_TAB_PREFIX 处注释）
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fp.plugin import Plugin  # noqa: E402

__all__ = ["Plugin"]
