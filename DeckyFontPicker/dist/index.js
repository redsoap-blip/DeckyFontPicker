// @ts-check
(function (deckyFrontendLib, React) {
    "use strict";

    // ===== 模块级动作信标(v3.1 施工单 plan_menu_apply_live_20261128 §2) =====
    // 五个改注入动作(applyToSlot / reset / reapplyFont / toggleSplit / toggleSynth)
    // 在入口写 phase:"running"、call().then 内写 phase:"done"。模块作用域跨组件卸载
    // 存活:原生菜单应用流里 onSelected 是面板卸载前旧实例的闭包,其 setInjecting 等
    // 状态写入落在死实例上零 UI 效果,但闭包仍可写本变量;重挂载的新实例靠下方组件内
    // 300ms 镜像轮询读取它,让「注入中…」在菜单流里真正可见。
    // 已知边界(如实):面板卸载→重挂载间隙(~0.5-1s)注入中不可见(无实例可渲染),
    // 属固有;闭包路径完成时 done 镜像清除最多滞后一个轮询周期(300ms),不可感知。
    var liveAction = null; // { slot, family, phase: "running"|"done", at }
    // 配置导入回包消息跨卸载：文件选择器打开时 QAM 面板卸载、关闭后重挂载，
    // 导入回调对旧实例 setConfigMsg 无效；写这里由新实例挂载时取走显示（同 liveAction 思路）。
    var liveConfigMsg = null; // { text, at }

    /**
     * 后端 payload 里单个字体族条目(与 main.py list_families 输出逐字段对齐)。
     * @typedef {Object} FontFamilyItem
     * @property {string} family
     * @property {string[]} aliases
     * @property {boolean} zh
     * @property {number[]} weights
     * @property {boolean} has_bold
     * @property {number} faces
     * @property {string[]} langs
     * @property {number} lang_count
     * @property {boolean} [mono]
     * @property {boolean} [ja]
     * @property {boolean} [ko]
     * @property {string} [primary]
     * @property {string} [variant] 样张地区变体 SC/TC/HK/JP/KR（按族名/元数据判定）
     * @property {boolean} [zh_extra]
     * @property {number} [install_mtime]  实际取该族所有 face 的 ctime（inode 变更时间，即文件落盘时间）最小值，秒
     * @property {boolean} [is_system]     仅信息用途，不参与排序
     */
    /**
     * 后端 _payload() 返回的面板状态(与 main.py Plugin._payload 返回 dict 逐字段对齐;
     * 条件键用可选标注)。错误路径另有 ok=false + error/error_key/error_args,
     * 正常路径恒有 ok=true,这里按正常路径标注、异常键用可选。
     * @typedef {Object} StatePayload
     * @property {boolean} ok
     * @property {string} inject_level
     * @property {string} inject_text
     * @property {string} heal_text
     * @property {string} mode
     * @property {string|null} family
     * @property {string|null} family_cjk
     * @property {boolean} has_css
     * @property {Array<{key: string, label: string, tab: (string|null), ok: boolean, fallback: boolean}>} targets
     * @property {{running: boolean, port: number|null}} server
     * @property {boolean} woff2_ok
     * @property {string[]} fallback
     * @property {boolean|null} zh
     * @property {Object|null} regular
     * @property {Object|null} medium
     * @property {Object|null} bold
     * @property {Object|null} cjk
     * @property {boolean} cjk_split
     * @property {boolean} synth_weight_none
     * @property {boolean} auto_update_map
     * @property {number} preview_level
     * @property {number} preview_cache_mb  预览子集缓存字节上限（MB），1-30，默认 8
     * @property {number} face_cache_mb  主 face 缓存字节上限（MB），64-1024，默认 256
     * @property {{done: boolean, fallback: boolean}} strip
     * @property {boolean} full_backfill
     * @property {string|null} uid
     * @property {string[]} favorites
     * @property {string[]} history
     * @property {{port: (number|null), tabs: (number|null), error: string}} cef
     */

    var h = React.createElement;
    var useState = React.useState;
    var useEffect = React.useEffect;
    var useMemo = React.useMemo;
    var useRef = React.useRef;

    var LIST_LIMIT = 60;

    // 预览样张的 @font-face 内部族名。Steam CEF 在 pressure-vessel 沙箱里按 family
    // 名引用系统字体一律 fallback（实测与不存在的族名同宽），只有 @font-face 真绑定
    // 才生效。族名需按 family 稳定推导：行内样式先写好这个名字，get_preview_font 拿到
    // URL 后再注入 @font-face，字体到位浏览器会自动重排，无需 React 重渲染。
    function fpPreviewSlot(family) {
        var s = String(family);
        var hash = 5381;
        for (var i = 0; i < s.length; i++) hash = ((hash << 5) + hash + s.charCodeAt(i)) >>> 0;
        return "FpPrev" + hash.toString(36);
    }
    // mime→format 映射:唯一来源在后端 main.py _build_css 内 fmt_of;新增格式两处同改。
    var FP_PREVIEW_MIME_FORMAT = {
        "font/woff2": "woff2",
        "font/woff": "woff",
        "font/otf": "opentype",
        "font/ttf": "truetype",
    };

    // 样张文本单一来源(键 exEn/exZh/exJa/exKo = 展开块短样张;prevEn/prevZh/prevZhT = 行内长样张)。
    // 改任何一条必须同步后端缓存键 #pv2 + 地区变体盐，并同步 PREVIEW_SAMPLE_CHARS(charp 表)。
    var SAMPLES = {
        exEn: "The quick brown fox 0123",
        exZh: "永和九年 岁在癸丑 汉字预览",
        exZhT: "永和九年 歲在癸丑 漢字預覽",
        exJa: "いろはにほへと 漢字カタカナ",
        exKo: "다람쥐 헌 쳇바퀴 한글",
        prevEn: "The quick brown fox jumps over 0123",
        prevZh: "永和九年 岁在癸丑 汉字预览",
        prevZhT: "永和九年 歲在癸丑 漢字預覽"
    };

    // DFL.GamepadButton: CANCEL=2(B) / SECONDARY=3(X) / OPTIONS=4(Y)
    var BTN_B = 2;
    var BTN_X = 3;
    var BTN_Y = 4;
    // DFL.GamepadButton: DIR_LEFT=11 / DIR_RIGHT=12
    var BTN_LEFT = 11;
    var BTN_RIGHT = 12;

    // ===== 运行时文案：自建字典，不接 Decky 官方 i18n、不引入构建链 =====
    // 语言只在脚本加载时读一次；Steam 切换语言会重载界面，插件重新加载后自然取到新值。
    // 这里没有任何定时器或轮询。
    function detectLang() {
        var raw = "";
        try {
            var lm = typeof window !== "undefined" ? window.LocalizationManager : null;
            var list = lm && lm.m_rgLocalesToUse;
            if (list && list.length) raw = list[0];
        } catch (e) {
            raw = "";
        }
        if (!raw && typeof navigator !== "undefined" && navigator.language) raw = navigator.language;
        return String(raw || "");
    }

    // schinese / tchinese / zh* → 中文，japanese / ja* → 日文，koreana / ko* → 韩文，其余英文
    function pickLang(raw) {
        var tag = String(raw || "").toLowerCase().replace(/_/g, "-");
        if (tag === "schinese" || tag === "tchinese" || tag.indexOf("zh") === 0) return "zh";
        if (tag === "japanese" || tag.indexOf("ja") === 0) return "ja";
        if (tag === "koreana" || tag.indexOf("ko") === 0) return "ko";
        return "en";
    }

    var DICTS = {
        zh: {
            "pluginTitle": "字体选择器",
            "alias": "别名：{0}",
            "crash": "字体选择器界面出错，已拦截，未影响其他面板。",
            "noData": "后端返回空数据",
            "callFailed": "调用 {0} 失败",
            "callFailedDetail": "调用 {0} 失败：{1}",
            "reading": "正在读取…",
            "copyFail": "复制失败：",
            "logReadFail": "读取日志失败",
            "copied": "已复制 {0} 行（{1}）",
            "latestLog": "最新日志",
            "clipboardDenied": "剪贴板不可用（写入被拒绝）",
            "cat.serif": "Serif 衬线",
            "cat.sans": "Sans 无衬线",
            "cat.mono": "Mono 等宽",
            "cat.other": "其他",
            "cat.fav": "收藏夹",
            "cat.history": "历史字体",
            "cat.all": "全部字体",
            "lang.latin": "西文",
            "lang.zh": "中文",
            "lang.ja": "日文",
            "lang.ko": "韩文",
            "lang.empty": "该分类下没有{0}字体。",
            "note.serif": "只能按 family 名启发式判断（Serif / Song / Ming / Times / 楷 等），名字里含 sans 的排除。",
            "note.sans": "名字里含明确无衬线关键词（sans / grotesk / gothic / 黑 等）。",
            "note.mono": "按 fontconfig 的 spacing 字段判定（90 / 100 / 110），或族名里含 mono / 等宽 / 等寬 / 等幅 / 고정폭 / fixed 等关键词。",
            "note.other": "既非等宽、名字里也没有明确衬线 / 无衬线关键词的字体。",
            "note.fav": "聚焦某款字体后按 X（手柄）加入/移出收藏",
            "note.history": "按最近使用时间排列，无上限，卸载的字体自动移除",
            "colon": "：",
            "injectDone": "手动注入 · {0}",
            "injectPending": "注入中…",
            "injectFailed": "注入失败",
            "injectNone": "尚未注入",
            "injectHeal": "自动注入 · {0}",
            "injectHealed": "自动注入 · {0}",
            "reapply": "重新注入",
            "notSelected": "未选择",
            "expand": "展开",
            "collapse": "收起",
            "fontChinese": "含中文",
            "fontJa": "含日文",
            "fontKo": "含韩文",
            "fontNoCjk": "无中日韩字形，自动回退",
            "boldYes": "有粗体",
            "boldNo": "无粗体",
            "monoTag": " · 等宽",
            "favTag": " · ★已收藏",
            "inUse": " · 当前使用",
            "unfavorite": "取消收藏",
            "favorite": "收藏",
            "collapseSection": "收起本分类",
            "fontsCount": " 款",
            "totalFonts": "共 {0} 款字体",
            "clearSearchHint": " · 清空搜索可回到分类浏览",
            "searchFonts": "搜索字体",
            "noResult": "没有匹配的字体（主名和别名都查过了）。",
            "loadMore": "加载更多",
            "loadMoreRemaining": "加载更多（还剩 {0} 款）",
            "restoreDefault": "恢复默认",
            "err.noFamily": "系统里没有字体 {0}",
            "err.noSelection": "当前没有选择字体",
            "err.noSlots": "没有选择西文字体，中日韩槽也为空",
            "err.fonttoolsMissing": "缺少 python-fonttools 依赖，请安装后重试（{0}）",
            "err.fonttoolsSubset": "缺少 python-fonttools 依赖，请安装后重试（{0}）",
            "err.noSampleGlyphs": "字体 {0} 不含样张字符，已使用回退字体",
            "err.badPage": "未知的注入目标页",
            "advanced": "高级",
            "cefNoPort": "CEF 调试口尚未就绪（Steam 启动或重载中），插件会在注入窗口内自动重试。",
            "cefPortInfo": "调试端口 {0} · {1} 个 tab",
            "woff2Fallback": "woff2 不可用，将注入 ttf（体积更大）",
            "previewCacheTitle": "预览缓存上限",
            "previewCacheNote": "预览子集的磁盘缓存上限（MB），默认 8MB，约可容纳 700 个以上字体预览。调大减少重复裁剪，调小更省磁盘。1–30MB。",
            "faceCacheMb": "face 缓存上限",
            "clearFontCache": "清除字体缓存",
            "fontCacheCleared": "字体缓存已清除",
            "fontCacheClearFailed": "清除字体缓存失败",
            "copyLog": "复制日志",
            "exportConfig": "导出配置",
            "importConfig": "导入配置",
            "exportConfigTip": "导出收藏 / 历史 / 字体等用户配置到 JSON 文件（保存到下载目录）",
            "importConfigTip": "选择 JSON 配置文件导入（导入前会自动备份当前配置）",
            "configExported": "配置已导出到 ",
            "configImported": "配置已导入",
            "configExportFail": "导出配置失败：",
            "configImportFail": "导入配置失败：",
            "history.empty": "暂无使用记录",
            "slotActiveNotice": "分区注入生效中",
            "refreshMap": "更新 UI 映射",
            "mapRefreshing": "更新中…",
            "mapRefreshed": "UI 映射已更新（{0} 条别名 / {1} 个组件）",
            "mapRefreshFail": "更新 UI 映射失败：",
            "splitMode": "按语言注入",
            "subSynth": "禁用假加粗",
            "subItalic": "斜体",
            "autoUpdateMap": "自动更新 UI 映射",
            "autoUpdateMapNote": "开启后每次启动会联网检查并更新 UI 映射；关闭后只读本地缓存，仍可手动点「更新 UI 映射」。",
            "previewSamples": "字体预览样张",
            "levelOff": "关闭",
            "notchA": "单行",
            "notchB": "双行",
            "exLatin": "西",
            "exZh": "中",
            "exJa": "日",
            "exKo": "韩",
            "slotLatin": "西文",
            "slotCjk": "中日韩",
            "followSystem": "跟随系统",
            "stripWarn": "西文字体剔字失败，已回退原始字体，可能遮蔽中日韩槽位（换一款纯西文字体可解决）。",
            "menuLatin": "应用西文",
            "menuCjk": "应用中文",
            "menuCancel": "按 B 返回取消，不做任何更改",
            "descLatinStrip": "仅取其西文字形（自动剔除汉字）",
            "descLatinBackfill": "仅取西文字形；中文由完整版回填",
            "descCjkNone": "该字体不含中文字形",
            "desktopTitle": "桌面编辑器",
            "desktopUrl": "编辑器地址：{0}",
            "editorUrlUnavailable": "编辑器地址暂不可用，请稍后重试。",
            "copiedUrl": "编辑器地址已复制",
            "refreshDesktop": "刷新链接",
            "refreshDesktopNote": "无特殊情况不需要刷新",
        },
        en: {
            "pluginTitle": "Font Picker",
            "alias": "Alias: {0}",
            "crash": "Font Picker UI crashed but was caught; other panels are unaffected.",
            "noData": "Backend returned no data",
            "callFailed": "Failed to call {0}",
            "callFailedDetail": "Failed to call {0}: {1}",
            "reading": "Reading…",
            "copyFail": "Copy failed: ",
            "logReadFail": "Failed to read the log",
            "copied": "Copied {0} lines ({1})",
            "latestLog": "Latest log",
            "clipboardDenied": "Clipboard unavailable (write was denied)",
            "cat.serif": "Serif",
            "cat.sans": "Sans",
            "cat.mono": "Mono",
            "cat.other": "Others",
            "cat.fav": "Favorites",
            "cat.history": "History",
            "cat.all": "All Fonts",
            "lang.latin": "Latin",
            "lang.zh": "Chinese",
            "lang.ja": "Japanese",
            "lang.ko": "Korean",
            "lang.empty": "No {0} fonts in this category.",
            "note.serif": "Heuristic match on the family name (Serif / Song / Ming / Times / Kai, etc.); names containing 'sans' are excluded.",
            "note.sans": "Family name contains an explicit sans keyword (sans / grotesk / gothic / 黑, etc.).",
            "note.mono": "Determined by fontconfig's spacing field (90 / 100 / 110), or by a family name containing keywords such as mono, 等宽, 等寬, 等幅, 고정폭 or fixed.",
            "note.other": "Neither monospace nor matched by a serif / sans keyword.",
            "note.fav": "Focus a font and press X (gamepad) to add or remove it from favorites",
            "note.history": "Ordered by most recent use, unlimited; uninstalled fonts are removed automatically",
            "colon": ": ",
            "injectDone": "Manual injection · {0}",
            "injectPending": "Injecting…",
            "injectFailed": "Injection failed",
            "injectNone": "Not injected yet",
            "injectHeal": "Auto injection · {0}",
            "injectHealed": "Auto injection · {0}",
            "reapply": "Re-inject",
            "notSelected": "None selected",
            "expand": "Expand",
            "collapse": "Collapse",
            "fontChinese": "Chinese",
            "fontJa": "Japanese",
            "fontKo": "Korean",
            "fontNoCjk": "No CJK glyphs, auto fallback",
            "boldYes": "Bold",
            "boldNo": "No bold",
            "monoTag": " · Monospace",
            "favTag": " · ★Favorite",
            "inUse": " · In use",
            "unfavorite": "Remove favorite",
            "favorite": "Add favorite",
            "collapseSection": "Collapse section",
            "fontsCount": " fonts",
            "totalFonts": "{0} fonts",
            "clearSearchHint": " · clear the search to browse categories",
            "searchFonts": "Search fonts",
            "noResult": "No matching fonts (searched both names and aliases).",
            "loadMore": "Load more",
            "loadMoreRemaining": "Load more ({0} left)",
            "restoreDefault": "Restore default",
            "err.noFamily": "Font not found on system: {0}",
            "err.noSelection": "No font selected",
            "err.noSlots": "No Latin or CJK font selected",
            "err.fonttoolsMissing": "Missing python-fonttools dependency; install it and retry ({0})",
            "err.fonttoolsSubset": "Missing python-fonttools dependency; install it and retry ({0})",
            "err.noSampleGlyphs": "Font {0} has no sample glyphs; using fallback font.",
            "err.badPage": "Unknown injection target page",
            "advanced": "Advanced",
            "cefNoPort": "CEF debug port not ready yet (Steam is starting or reloading). The plugin keeps retrying within its injection window.",
            "cefPortInfo": "Debug port {0} · {1} tabs",
            "woff2Fallback": "woff2 unavailable, injecting ttf (larger files)",
            "previewCacheTitle": "Preview cache limit",
            "previewCacheNote": "Disk cache limit for font preview subsets (MB). Default 8MB holds roughly 700+ previews. Larger = fewer re-subsets; smaller = less disk. 1-30MB.",
            "faceCacheMb": "Face cache limit",
            "clearFontCache": "Clear font cache",
            "fontCacheCleared": "Font cache cleared",
            "fontCacheClearFailed": "Failed to clear font cache",
            "copyLog": "Copy log",
            "exportConfig": "Export config",
            "importConfig": "Import config",
            "exportConfigTip": "Export favorites / history / fonts and other user settings to a JSON file (saved to Downloads)",
            "importConfigTip": "Choose a JSON config file to import (current config is backed up first)",
            "configExported": "Config exported to ",
            "configImported": "Config imported",
            "configExportFail": "Failed to export config: ",
            "configImportFail": "Failed to import config: ",
            "history.empty": "No history yet",
            "slotActiveNotice": "Slot injection active",
            "refreshMap": "Update UI mapping",
            "mapRefreshing": "Updating…",
            "mapRefreshed": "UI mapping updated ({0} aliases / {1} components)",
            "mapRefreshFail": "Failed to update UI mapping: ",
            "splitMode": "Split by language",
            "subSynth": "Disable synthetic bold",
            "subItalic": "Italic",
            "autoUpdateMap": "Auto-update UI mapping",
            "autoUpdateMapNote": "When on, checks for UI mapping updates once per launch; when off, only uses the local cache (manual update still works).",
            "previewSamples": "Font preview samples",
            "levelOff": "Off",
            "notchA": "Compact",
            "notchB": "Detailed",
            "exLatin": "EN",
            "exZh": "ZH",
            "exJa": "JA",
            "exKo": "KO",
            "slotLatin": "Latin",
            "slotCjk": "CJK",
            "followSystem": "Follow system",
            "stripWarn": "Stripping failed for the Latin font, so the original font was used; it may cover the CJK slot (picking a Latin-only font fixes this).",
            "menuLatin": "Apply to Latin",
            "menuCjk": "Apply to Chinese",
            "menuCancel": "Press B to go back and cancel without changing anything",
            "descLatinStrip": "Latin glyphs only (CJK characters stripped)",
            "descLatinBackfill": "Latin glyphs only; Chinese via full face",
            "descCjkNone": "This font has no Chinese glyphs",
            "desktopTitle": "Desktop editor",
            "desktopUrl": "Editor URL: {0}",
            "editorUrlUnavailable": "Editor URL is unavailable right now. Try again later.",
            "copiedUrl": "Editor URL copied",
            "refreshDesktop": "Refresh link",
            "refreshDesktopNote": "No need to refresh unless something is wrong",
        },
        ja: {
            "pluginTitle": "フォント選択ツール",
            "alias": "別名：{0}",
            "crash": "フォント選択ツールの画面でエラーが発生しましたが、捕捉済みです。他のパネルには影響していません。",
            "noData": "バックエンドからデータが返されませんでした",
            "callFailed": "{0} の呼び出しに失敗しました",
            "callFailedDetail": "{0} の呼び出しに失敗しました：{1}",
            "reading": "読み込み中…",
            "copyFail": "コピーに失敗しました：",
            "logReadFail": "ログの読み込みに失敗しました",
            "copied": "{0} 行をコピーしました（{1}）",
            "latestLog": "最新のログ",
            "clipboardDenied": "クリップボードを利用できません（書き込みが拒否されました）",
            "cat.serif": "Serif セリフ",
            "cat.sans": "Sans サンセリフ",
            "cat.mono": "Mono 等幅",
            "cat.other": "その他",
            "cat.fav": "お気に入り",
            "cat.history": "履歴",
            "cat.all": "すべてのフォント",
            "lang.latin": "欧文",
            "lang.zh": "中国語",
            "lang.ja": "日本語",
            "lang.ko": "韓国語",
            "lang.empty": "この分類には{0}のフォントがありません。",
            "note.serif": "ファミリー名によるヒューリスティック判定です（Serif / Song / Ming / Times / 楷 など）。名前に sans を含むものは除外されます。",
            "note.sans": "名前に明示的なサンセリフのキーワード（sans / grotesk / gothic / 黑 など）を含むものです。",
            "note.mono": "fontconfig の spacing フィールド（90 / 100 / 110）で判定します。family 名に mono・等宽・等寬・等幅・고정폭・fixed などのキーワードを含むものも対象です。",
            "note.other": "等幅でもなく、名前にセリフ / サンセリフのキーワードも含まないフォントです。",
            "note.fav": "フォントにフォーカスして X（ゲームパッド）を押すとお気に入りに追加／解除できます",
            "note.history": "最近使用した順に並び、上限なし。アンインストールしたフォントは自動的に外れます",
            "colon": "：",
            "injectDone": "手動適用 · {0}",
            "injectPending": "適用中…",
            "injectFailed": "適用に失敗",
            "injectNone": "まだ適用していません",
            "injectHeal": "自動適用 · {0}",
            "injectHealed": "自動適用 · {0}",
            "reapply": "再適用",
            "notSelected": "未選択",
            "expand": "展開",
            "collapse": "折りたたむ",
            "fontChinese": "中国語対応",
            "fontJa": "日本語対応",
            "fontKo": "韓国語対応",
            "fontNoCjk": "中日韓字形なし（自動フォールバック）",
            "boldYes": "太字あり",
            "boldNo": "太字なし",
            "monoTag": " · 等幅",
            "favTag": " · ★お気に入り",
            "inUse": " · 使用中",
            "unfavorite": "お気に入りから解除",
            "favorite": "お気に入りに追加",
            "collapseSection": "この分類を折りたたむ",
            "fontsCount": " 件",
            "totalFonts": "全 {0} 件",
            "clearSearchHint": " · 検索をクリアすると分類表示に戻ります",
            "searchFonts": "フォントを検索",
            "noResult": "一致するフォントがありません（ファミリー名と別名の両方を検索しました）。",
            "loadMore": "さらに読み込む",
            "loadMoreRemaining": "さらに読み込む（残り {0} 件）",
            "restoreDefault": "既定に戻す",
            "err.noFamily": "システムにフォント {0} がありません",
            "err.noSelection": "フォントが選択されていません",
            "err.noSlots": "欧文・中日韓のフォントがいずれも選択されていません",
            "err.fonttoolsMissing": "python-fonttools の依存関係がありません。インストールして再試行してください（{0}）",
            "err.fonttoolsSubset": "python-fonttools の依存関係がありません。インストールして再試行してください（{0}）",
            "err.noSampleGlyphs": "フォント {0} にサンプル文字の字形がなく、代替フォントで表示します",
            "err.badPage": "不明な注入対象ページ",
            "advanced": "詳細設定",
            "cefNoPort": "CEF デバッグポートがまだ準備できていません（Steam の起動中または再読み込み中）。プラグインは注入ウィンドウ内で自動的に再試行します。",
            "cefPortInfo": "デバッグポート {0} · {1} 個のタブ",
            "woff2Fallback": "woff2 が利用できないため ttf を注入します（サイズ大）",
            "previewCacheTitle": "プレビューキャッシュ上限",
            "previewCacheNote": "プレビュー用サブセットのディスクキャッシュ上限（MB）。既定 8MB で 700 個以上のプレビューを保持。大きくすると再サブセットが減り、小さくするとディスクを節約。1–30MB。",
            "faceCacheMb": "face キャッシュ上限",
            "clearFontCache": "フォントキャッシュを消去",
            "fontCacheCleared": "フォントキャッシュを消去しました",
            "fontCacheClearFailed": "フォントキャッシュの消去に失敗しました",
            "copyLog": "ログをコピー",
            "exportConfig": "Export config",
            "importConfig": "Import config",
            "exportConfigTip": "Export favorites / history / fonts and other user settings to a JSON file (saved to Downloads)",
            "importConfigTip": "Choose a JSON config file to import (current config is backed up first)",
            "configExported": "Config exported to ",
            "configImported": "Config imported",
            "configExportFail": "Failed to export config: ",
            "configImportFail": "Failed to import config: ",
            "history.empty": "記録はまだありません",
            "slotActiveNotice": "スロット注入が有効です",
            "refreshMap": "UI マッピングを更新",
            "mapRefreshing": "更新中…",
            "mapRefreshed": "UI マッピングを更新しました（{0} エイリアス / {1} コンポーネント）",
            "mapRefreshFail": "UI マッピングの更新に失敗：",
            "splitMode": "言語別に適用",
            "subSynth": "疑似太字を無効化",
            "subItalic": "",
            "autoUpdateMap": "UI マッピングを自動更新",
            "autoUpdateMapNote": "オンにすると起動ごとに UI マッピングを確認・更新します。オフの場合はローカルキャッシュのみ使用します（手動更新は可能）。",
            "previewSamples": "フォントプレビュー",
            "levelOff": "オフ",
            "notchA": "コンパクト",
            "notchB": "詳細",
            "exLatin": "英",
            "exZh": "中",
            "exJa": "日",
            "exKo": "韓",
            "slotLatin": "欧文",
            "slotCjk": "日中韓",
            "followSystem": "システムに従う",
            "stripWarn": "欧文フォントのグリフ削除に失敗したため、元のフォントに戻しました。日中韓スロットを覆い隠す可能性があります（欧文専用フォントに変えると解決します）。",
            "menuLatin": "欧文に適用",
            "menuCjk": "中国語に適用",
            "menuCancel": "B で戻ってキャンセル。変更は行われません",
            "descLatinStrip": "欧文字形のみ使用（漢字は自動的に除外）",
            "descLatinBackfill": "欧文字形のみ；中国語は完全版で代替",
            "descCjkNone": "このフォントには中国語字形がありません",
            "desktopTitle": "デスクトップエディター",
            "desktopUrl": "エディターのアドレス：{0}",
            "editorUrlUnavailable": "エディターのアドレスを取得できません。しばらくしてから再試行してください。",
            "copiedUrl": "エディターのアドレスをコピーしました",
            "refreshDesktop": "リンクを更新",
            "refreshDesktopNote": "特別な事情がなければ更新は不要です",
        },
        ko: {
            "pluginTitle": "글꼴 선택기",
            "alias": "별칭: {0}",
            "crash": "글꼴 선택기 화면에서 오류가 발생했지만 차단되었습니다. 다른 패널에는 영향을 주지 않습니다.",
            "noData": "백엔드에서 데이터를 반환하지 않았습니다",
            "callFailed": "{0} 호출에 실패했습니다",
            "callFailedDetail": "{0} 호출에 실패했습니다: {1}",
            "reading": "읽는 중…",
            "copyFail": "복사 실패: ",
            "logReadFail": "로그를 읽지 못했습니다",
            "copied": "{0}행을 복사했습니다 ({1})",
            "latestLog": "최신 로그",
            "clipboardDenied": "클립보드를 사용할 수 없습니다 (쓰기가 거부됨)",
            "cat.serif": "Serif",
            "cat.sans": "Sans",
            "cat.mono": "Mono",
            "cat.other": "기타",
            "cat.fav": "즐겨찾기",
            "cat.history": "기록",
            "cat.all": "모든 글꼴",
            "lang.latin": "라틴",
            "lang.zh": "중국어",
            "lang.ja": "일본어",
            "lang.ko": "한국어",
            "lang.empty": "이 분류에는 {0} 글꼴이 없습니다.",
            "note.serif": "패밀리 이름으로 휴리스틱 판정합니다 (Serif / Song / Ming / Times / 楷 등). 이름에 sans가 들어가면 제외됩니다.",
            "note.sans": "이름에 명확한 sans-serif 키워드(sans / grotesk / gothic / 黑 등)가 들어간 글꼴입니다.",
            "note.mono": "fontconfig의 spacing 필드(90 / 100 / 110)로 판정하며, family 이름에 mono, 等宽, 等寬, 等幅, 고정폭, fixed 등의 키워드가 들어간 글꼴도 포함합니다.",
            "note.other": "monospace도 아니고 이름에 serif / sans-serif 키워드도 없는 글꼴입니다.",
            "note.fav": "글꼴에 포커스한 뒤 X (게임패드)를 눌러 즐겨찾기에 추가/해제할 수 있습니다",
            "note.history": "최근 사용 순으로 정렬되며 제한 없음, 삭제된 글꼴은 자동으로 제외됩니다",
            "colon": ": ",
            "injectDone": "수동 적용 · {0}",
            "injectPending": "적용 중…",
            "injectFailed": "적용 실패",
            "injectNone": "아직 적용 안 됨",
            "injectHeal": "자동 적용 · {0}",
            "injectHealed": "자동 적용 · {0}",
            "reapply": "다시 적용",
            "notSelected": "선택 안 됨",
            "expand": "펼치기",
            "collapse": "접기",
            "fontChinese": "중국어 지원",
            "fontJa": "일본어 지원",
            "fontKo": "한국어 지원",
            "fontNoCjk": "중일한 글리프 없음, 자동 대체",
            "boldYes": "Bold 있음",
            "boldNo": "Bold 없음",
            "monoTag": " · 고정폭",
            "favTag": " · ★즐겨찾기",
            "inUse": " · 사용 중",
            "unfavorite": "즐겨찾기 해제",
            "favorite": "즐겨찾기 추가",
            "collapseSection": "이 분류 접기",
            "fontsCount": "개",
            "totalFonts": "총 {0}개 글꼴",
            "clearSearchHint": " · 검색을 지우면 분류 보기로 돌아갑니다",
            "searchFonts": "글꼴 검색",
            "noResult": "일치하는 글꼴이 없습니다 (이름과 별칭 모두 검색함).",
            "loadMore": "더 불러오기",
            "loadMoreRemaining": "더 불러오기 ({0}개 남음)",
            "restoreDefault": "기본값 복원",
            "err.noFamily": "시스템에 글꼴 {0}이(가) 없습니다",
            "err.noSelection": "선택된 글꼴이 없습니다",
            "err.noSlots": "라틴 또는 CJK 글꼴이 선택되지 않았습니다",
            "err.fonttoolsMissing": "python-fonttools 종속성이 없습니다. 설치한 후 다시 시도하세요 ({0})",
            "err.fonttoolsSubset": "python-fonttools 종속성이 없습니다. 설치한 후 다시 시도하세요 ({0})",
            "err.noSampleGlyphs": "글꼴 {0}에 샘플 문자가 없어 대체 글꼴로 표시합니다",
            "err.badPage": "알 수 없는 주입 대상 페이지",
            "advanced": "고급",
            "cefNoPort": "CEF 디버깅 포트가 아직 준비되지 않았습니다(Steam 시작 또는 다시 로드 중). 플러그인은 주입 창 안에서 자동으로 재시도합니다.",
            "cefPortInfo": "디버그 포트 {0} · 탭 {1}개",
            "woff2Fallback": "woff2 사용 불가, ttf 주입(용량 커짐)",
            "previewCacheTitle": "미리보기 캐시 상한",
            "previewCacheNote": "미리보기 서브셋의 디스크 캐시 상한(MB). 기본 8MB는 700개 이상의 미리보기를 담을 수 있습니다. 크게 하면 재생성이 줄고, 작게 하면 디스크를 절약합니다. 1–30MB.",
            "faceCacheMb": "face 캐시 상한",
            "clearFontCache": "글꼴 캐시 지우기",
            "fontCacheCleared": "글꼴 캐시를 지웠습니다",
            "fontCacheClearFailed": "글꼴 캐시를 지우지 못했습니다",
            "copyLog": "로그 복사",
            "exportConfig": "Export config",
            "importConfig": "Import config",
            "exportConfigTip": "Export favorites / history / fonts and other user settings to a JSON file (saved to Downloads)",
            "importConfigTip": "Choose a JSON config file to import (current config is backed up first)",
            "configExported": "Config exported to ",
            "configImported": "Config imported",
            "configExportFail": "Failed to export config: ",
            "configImportFail": "Failed to import config: ",
            "history.empty": "기록이 아직 없습니다",
            "slotActiveNotice": "슬롯 주입이 활성화됨",
            "refreshMap": "UI 매핑 업데이트",
            "mapRefreshing": "업데이트 중…",
            "mapRefreshed": "UI 매핑 업데이트됨({0}개 별칭 / {1}개 컴포넌트)",
            "mapRefreshFail": "UI 매핑 업데이트 실패: ",
            "splitMode": "언어별 적용",
            "subSynth": "가짜 굵게 사용 안 함",
            "subItalic": "",
            "autoUpdateMap": "UI 매핑 자동 업데이트",
            "autoUpdateMapNote": "켜면 시작할 때마다 UI 매핑을 확인·업데이트합니다. 끄면 로컬 캐시만 사용합니다(수동 업데이트는 가능).",
            "previewSamples": "글꼴 미리보기",
            "levelOff": "끄기",
            "notchA": "컴팩트",
            "notchB": "상세",
            "exLatin": "영",
            "exZh": "중",
            "exJa": "일",
            "exKo": "한",
            "slotLatin": "라틴",
            "slotCjk": "CJK",
            "followSystem": "시스템 따름",
            "stripWarn": "라틴 글꼴의 글리프 제거에 실패해 원래 글꼴로 되돌렸습니다. CJK 슬롯을 가릴 수 있습니다(라틴 전용 글꼴로 바꾸면 해결됩니다).",
            "menuLatin": "라틴에 적용",
            "menuCjk": "중국어에 적용",
            "menuCancel": "B로 돌아가 취소하며 변경 사항은 없습니다",
            "descLatinStrip": "라틴 글리프만 사용 (한자 자동 제거)",
            "descLatinBackfill": "라틴만 사용; 중국어는 전체 버전 사용",
            "descCjkNone": "이 글꼴에는 중국어 글리프가 없습니다",
            "desktopTitle": "데스크톱 에디터",
            "desktopUrl": "에디터 주소: {0}",
            "editorUrlUnavailable": "에디터 주소를 사용할 수 없습니다. 잠시 후 다시 시도해 주세요.",
            "copiedUrl": "에디터 주소가 복사되었습니다",
            "refreshDesktop": "링크 새로 고침",
            "refreshDesktopNote": "특별한 일이 없으면 새로 고칠 필요가 없습니다",
        }
    };

    var LANG = pickLang(detectLang());

    // 样张行 lang 属性（BCP-47）：帮助浏览器在字体 swap 前按正确语言选字形变体
    // 与回退字体（首开预热窗口的边缘缺字改善；与注入系统无关）。
    var SAMPLE_LANG_TAGS = { zh: "zh-CN", ja: "ja", ko: "ko", en: "en" };
    var UI_LANG_TAG = SAMPLE_LANG_TAGS[LANG] || "en";

    // {0} / {1} 按位置替换，方便各语言调整语序；缺词/留空回退英文，再缺就显示 key 本身
    function t(key) {
        var dict = DICTS[LANG] || DICTS.en;
        var text = dict[key];
        if (text === undefined || text === "") text = DICTS.en[key];
        if (text === undefined) return key;
        var args = arguments;
        return String(text).replace(/\{(\d)\}/g, function (m, i) {
            var value = args[Number(i) + 1];
            return value === undefined ? m : value;
        });
    }

    // Decky 会把插件方法返回值包成 {success, result}，个别版本还会多包一层，这里统一剥壳
    function unwrap(res) {
        var value = res;
        var depth = 0;
        while (value && typeof value === "object" && !Array.isArray(value) &&
               value.success === true && Object.prototype.hasOwnProperty.call(value, "result") && depth < 3) {
            value = value.result;
            depth += 1;
        }
        return value;
    }

    // 在主名之外匹配别名，返回命中的那个别名（用于显示「别名：xxx」）
    function aliasHit(font, q) {
        var aliases = font && Array.isArray(font.aliases) ? font.aliases : [];
        for (var i = 0; i < aliases.length; i++) {
            var alias = aliases[i];
            if (typeof alias === "string" && alias.toLowerCase().indexOf(q) !== -1) return alias;
        }
        return null;
    }

    function buttonOf(evt) {
        return evt && evt.detail ? evt.detail.button : null;
    }

    // 档位滑块行组件：改用 DFL 原生 SliderField（Steam CommonUIModule 原生控件）。
    // 原生组件自带手柄 ←→ 逐档调节、点击/拖拽及 Steam 原生聚焦态与外观。
    // 不再自绘轨道 + onButtonDown：DFL ButtonItem 的 ItemProps 根本不声明
    // onButtonDown，此前依赖该 prop 做方向键调档，实际被 DFL 忽略（滑块无法调节）。
    // 保留在模块层，函数引用稳定，避免父组件重渲染触发整行重挂载。
    function TierSliderRow(props) {
        var label = props.label;
        var note = props.note;
        var level = props.level;
        var setLevel = props.setLevel;
        var notches = props.notches;
        var max = notches.length - 1;
        return h(deckyFrontendLib.PanelSectionRow, { key: props.key },
            h(deckyFrontendLib.SliderField, {
                value: level,
                min: 0,
                max: max,
                step: 1,
                notchCount: notches.length,
                notchLabels: notches.map(function (txt, i) {
                    return { notchIndex: i, label: txt };
                }),
                notchTicksVisible: true,
                showValue: false,
                validValues: "steps",
                minimumDpadGranularity: 1,
                label: label,
                description: (typeof note === "string" && note.indexOf("\n") !== -1)
                    ? note.split("\n").map(function (line, i) {
                        return h("span", { key: "ln" + i, style: { display: "block" } }, line);
                    })
                    : note,
                layout: "below",
                onChange: function (v) {
                    setLevel(v);
                },
            })
        );
    }

    // Serif / Sans 只能按 family 名启发式判断
    // 判定顺序：Mono → Serif → Sans（明确无衬线关键词）→ 其他，四类互斥
    var SERIF_RE = /serif|song|ming|times|georgia|garamond|baskerville|bookman|palatino|cambria|constantia|mincho|roman|仿宋|宋体|宋|楷/;
    var SANS_RE = /sans|grotesk|grotesque|gothic|humanist|helvetica|arial|roboto|lato|inter|segoe|verdana|tahoma|ubuntu|黑/;
    function isSerif(font) {
        var name = String((font && font.family) || "").toLowerCase();
        if (!SERIF_RE.test(name)) return false;
        if (name.indexOf("sans") !== -1) return false; // "Sans Serif" 之类归 Sans
        return true;
    }

    function isSans(font) {
        var name = String((font && font.family) || "").toLowerCase();
        return SANS_RE.test(name);
    }

    // Mono：spacing 90/100/110 之外，族名含下列关键词的也算（优先于 Serif/Sans/其他）。
    // 等宽（简）/ 等寬（繁）/ 等幅（日）/ 고정폭（韩）覆盖三种 CJK 说法；
    // fixed 对应 Misc Fixed、Sony Fixed，monospace 是通用写法。
    var MONO_KEYWORDS = ["mono", "等宽", "等寬", "等幅", "고정폭", "fixed", "monospace"];
    function isMono(font) {
        if (font && font.mono) return true;
        var name = String((font && font.family) || "").toLowerCase();
        for (var i = 0; i < MONO_KEYWORDS.length; i++) {
            if (name.indexOf(MONO_KEYWORDS[i]) !== -1) return true;
        }
        return false;
    }

    // 语言胶囊：顺序固定为 西文 / 中文 / 日文 / 韩文，也是左右键循环的唯一序列
    // 没有「全部」态：未记录选择时按第一项（西文）处理，任何路径都不会回到不筛选
    var LANG_KEYS = ["latin", "zh", "ja", "ko"];

    // 有效中文 = fontconfig 标 zh 或基本汉字覆盖达标（zh_extra）。字体自报 primary
    // 只有在该语言覆盖为真时才算数；否则按 中文→日文→韩文→西文 回退。
    // 与网页编辑器 primaryLangOf 同一规则，两边结果必须一致。
    function primaryLang(font) {
        var zh = !!(font && (font.zh || font.zh_extra));
        var declared = font && font.primary;
        if ((declared === "zh" && zh) || (declared === "ja" && font.ja) ||
            (declared === "ko" && font.ko)) {
            return declared;
        }
        if (zh) return "zh";
        if (font && font.ja) return "ja";
        if (font && font.ko) return "ko";
        return "latin";
    }

    // 地区变体：优先字体自身声明（后端 variant / 族名 SC·TC·HK·JP·KR），
    // 再取 lang 标签里唯一地区，最后回退 primaryLang；不看界面语言。
    var VARIANT_TOKENS = {
        SC: "SC", CN: "SC", HANS: "SC",
        TC: "TC", TW: "TC", HANT: "TC",
        HK: "HK", HC: "HK",
        JP: "JP", KR: "KR"
    };
    function variantOf(font) {
        var declared = String(font && font.variant || "").toUpperCase();
        if (["SC", "TC", "HK", "JP", "KR"].indexOf(declared) >= 0) return declared;
        var toks = String(font && font.family || "").match(/[A-Za-z]+/g) || [];
        for (var i = toks.length - 1; i >= 0; i--) {
            var v = VARIANT_TOKENS[toks[i].toUpperCase()];
            if (v) return v;
        }
        var langs = (font && font.langs) || [];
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
        var lang = primaryLang(font);
        if (lang === "zh") return "SC";
        if (lang === "ja") return "JP";
        if (lang === "ko") return "KR";
        return "";
    }
    function variantLangOf(font) {
        var v = variantOf(font);
        if (v === "TC") return "zh-TW";
        if (v === "HK") return "zh-HK";
        if (v === "JP") return "ja";
        if (v === "KR") return "ko";
        return "zh-CN";
    }
    function cjkSampleOf(font) {
        var v = variantOf(font);
        if (v === "TC" || v === "HK") return SAMPLES.prevZhT;
        if (v === "JP") return SAMPLES.exJa;
        if (v === "KR") return SAMPLES.exKo;
        return SAMPLES.prevZh;
    }
    // 行内/展开块只显示字体 fontconfig 真正声明的语言；zh_extra 是字符集覆盖启发，
    // 不等于字体声明中文，不能据此补中文行（日文字体常带汉字而 zh/ja 标记不同）。
    function hasCjkOf(font) {
        return !!(font && (font.zh || font.ja || font.ko));
    }
    function zhLangOf(font) {
        var v = variantOf(font);
        if (v === "TC") return "zh-TW";
        if (v === "HK") return "zh-HK";
        return "zh-CN";
    }
    function exZhSampleOf(font) {
        var v = variantOf(font);
        return (v === "TC" || v === "HK") ? SAMPLES.exZhT : SAMPLES.exZh;
    }

    // DFL 导出缺失时的一次性降级说明（1.4.26 原生上下文菜单方案）：确认菜单走不了 Steam
    // 原生 Menu 时回退自绘 overlay（1.4.25 链路）。bundle 内原本没有现成 log 函数，这里用
    // console.warn 记一次（Steam CEF 控制台 / CDP 可查），只刷一次，避免每次按 A 都刷。
    var dflFallbackLogged = false;
    function logDflFallbackOnce() {
        if (dflFallbackLogged) return;
        dflFallbackLogged = true;
        var missing = [];
        if (typeof deckyFrontendLib.showContextMenu !== "function") missing.push("showContextMenu");
        if (typeof deckyFrontendLib.Menu !== "function") missing.push("Menu");
        if (typeof deckyFrontendLib.MenuItem !== "function") missing.push("MenuItem");
        try {
            console.warn("[DeckyFontPicker] DFL showContextMenu unavailable (" + missing.join(",") + "); confirm menu falls back to overlay menu.");
        } catch (e) { /* console 不可用时静默 */ }
    }

    function noteRow(text, key) {
        return h(deckyFrontendLib.PanelSectionRow, { key: key },
            // 下边距把「说明」与第一个字体条目分开
            h("div", { style: { opacity: 0.55, fontSize: "11px", lineHeight: "1.5", marginBottom: "9px" } }, text));
    }

    // 「全部字体」标题与第一条字体之间的纯布局间距：不可聚焦、不参与键盘遍历
    function gapRow(key) {
        return h(deckyFrontendLib.PanelSectionRow, { key: key },
            h("div", { "aria-hidden": "true", style: { height: "9px" } }));
    }

    function aliasLine(alias) {
        return h("div", {
            style: { opacity: 0.55, fontSize: "11px", marginTop: "-4px", paddingLeft: "2px", wordBreak: "break-all" },
        }, t("alias", alias));
    }

    // ---- 字体行（P3：React.memo 化）------------------------------------------
    // 行组件提到模块层：组件类型必须跨渲染稳定，定义在父组件内部会让 memo 失效
    // （每次渲染都是新类型 → React 全量卸载重挂）。行内容与父组件一样是纯渲染，
    // 需要的数据全部由 props 传入；事件回调统一经 props.api（ref）转发到父组件
    // 最新闭包，避免 memo 跳过重渲染时读到旧状态。

    // 行内容：档位 0=纯名 / 1=方案 A 单行样张 / 2=网页同款三行（族名粗体样张 + 西文 + 中日韩）；
    // 附带展开块：DOM 常驻但 display:none——Chromium 对隐藏内容
    // 不加载字体，聚焦时才真正渲染（懒加载）
    function fpRowContent(font, sample, previewLevel, sampleLang, synthNone, noGlyph) {
        var slot = fpPreviewSlot(font.family);
        var familyCss = '"' + slot + '"';
        // data-* 只给 IO 用：滚进视口的预览行才去后端取 @font-face URL（懒加载）
        var loadAttrs = { "data-fp-font": font.family, "data-fp-slot": slot };
        // 名字永远用自身字体渲染；字重固定为默认命中的常规字重，不做字重合成。
        var nameClass = "fp-fname fp-nm";
        var kids = [h("div", { className: nameClass, lang: UI_LANG_TAG, style: { "--fp-family": familyCss }, ...loadAttrs }, font.family)];
        if (previewLevel === 1) {
            kids.push(h("div", { className: "fp-prev fp-prev-a", lang: sampleLang, style: { "--fp-family": familyCss }, ...loadAttrs }, sample));
        } else if (previewLevel === 2) {
            // 第二、三行：西文 + 中日韩（按最终语言选样张；无中日韩字形省掉第三行）
            var latText = SAMPLES.prevEn;
            var cjkText = cjkSampleOf(font);
            var cjkLang = variantLangOf(font);
            if (noGlyph) {
                // 无样张字形（预期失败）：只保留一行错误文案，避免同一提示重复两行
                kids.push(h("div", { className: "fp-prev fp-prev-lat", lang: UI_LANG_TAG, style: { "--fp-family": familyCss }, ...loadAttrs }, t("err.noSampleGlyphs", font.family)));
            } else {
                kids.push(h("div", { className: "fp-prev fp-prev-lat", lang: "en", style: { "--fp-family": familyCss }, ...loadAttrs }, latText));
                if (hasCjkOf(font)) {
                    kids.push(h("div", { className: "fp-prev fp-prev-cjk", lang: cjkLang, style: { "--fp-family": familyCss }, ...loadAttrs }, cjkText));
                }
            }
        }
            // 展开行文本恒定 → lang 用常量；fp-ex-label 继承所在行 lang，不单独覆盖
            var lines = [
                h("div", { className: "fp-ex-line fp-ex-lat", lang: "en", style: { "--fp-family": familyCss }, ...loadAttrs },
                    h("span", { className: "fp-ex-label" }, t("exLatin")), SAMPLES.exEn)
            ];
            if (font.zh) {
                lines.push(h("div", { className: "fp-ex-line", lang: zhLangOf(font), style: { "--fp-family": familyCss }, ...loadAttrs },
                    h("span", { className: "fp-ex-label" }, t("exZh")), exZhSampleOf(font)));
            }
            if (font.ja) {
                lines.push(h("div", { className: "fp-ex-line", lang: "ja", style: { "--fp-family": familyCss }, ...loadAttrs },
                    h("span", { className: "fp-ex-label" }, t("exJa")), SAMPLES.exJa));
            }
            if (font.ko) {
                lines.push(h("div", { className: "fp-ex-line", lang: "ko", style: { "--fp-family": familyCss }, ...loadAttrs },
                    h("span", { className: "fp-ex-label" }, t("exKo")), SAMPLES.exKo));
            }
            kids.push(h("div", { className: "fp-ex" }, lines));
        // fp-font-row 标识类：只给字体行（ButtonItem 聚焦时 Steam 画白底），
        // 与档位滑块行（自绘 Focusable、深底聚焦）区分，避免聚焦态配色串味
        return h("div", { className: "fp-frow fp-font-row", style: { width: "100%", textAlign: "left" } }, kids);
    }

    function FontRowBase(props) {
        if (typeof window !== "undefined") {
            // 调试计数：验证 memo 生效（父组件重渲染而行 props 未变时此数不增）
            window.__fpRowRenders = (window.__fpRowRenders || 0) + 1;
        }
        var font = props.font;
        var alias = props.alias;
        var sectionId = props.sectionId;
        var busy = props.busy;
        var isFav = props.isFav;
        var inUse = props.inUse;
        var api = props.api;

        // 方案 B：每行常显「常规 + 粗体」双样张，粗体行带 BOLD / SYNTH 标签
        // 无样张字形（预期失败）且预览档位开启时：主样张文本换成错误文案，
        // DOM 结构与 class 不变，文案渲染在回退字体上；展开块四语样张不动。
        var noGlyph = !!props.noGlyph;
        var sampleEn = SAMPLES.prevEn;
        var sampleZh = hasCjkOf(font) ? cjkSampleOf(font) : SAMPLES.prevZh;
        if (props.previewLevel > 0 && noGlyph) {
            var noGlyphText = t("err.noSampleGlyphs", font.family);
            sampleEn = noGlyphText;
            sampleZh = noGlyphText;
        }
        var sample = hasCjkOf(font) ? sampleZh : sampleEn;
        // 替换文案是 UI 语言：该行 lang 用 UI 语言映射，勿沿用字体能力值
        var sampleLang = (props.previewLevel > 0 && noGlyph) ? UI_LANG_TAG
            : (hasCjkOf(font) ? variantLangOf(font) : "en");

        return h(deckyFrontendLib.PanelSectionRow, null,
            h(deckyFrontendLib.ButtonItem, {
                layout: "below",
                disabled: busy,
                description: (primaryLang(font) === "zh" ? t("fontChinese")
                    : primaryLang(font) === "ja" ? t("fontJa")
                    : primaryLang(font) === "ko" ? t("fontKo") : t("fontNoCjk")) +
                    " · " + (font.has_bold ? t("boldYes") : t("boldNo")) +
                    (font.mono ? t("monoTag") : "") +
                    (isFav ? t("favTag") : "") +
                    (inUse ? t("inUse") : ""),
                // 确认入口不透传 evt：showContextMenu 单参调用（对齐 CSS Loader /
                // decky-cloud-save 等生产先例），合成事件非 Steam EventTarget，无需也不应透传
                onClick: function () { api.current.choose(font.family, font); },
                onSecondaryActionDescription: isFav ? t("unfavorite") : t("favorite"),
                onOptionsActionDescription: sectionId ? t("collapseSection") : undefined,
                onButtonDown: function (evt) {
                    var btn = buttonOf(evt);
                    // 切完筛选把焦点送回本分区标题行（立即一次，不延迟补焦），保证左右键连续切换
                    if (btn === BTN_LEFT || btn === BTN_RIGHT) {
                        if (!api.current.hasLangPills(sectionId)) return false;
                        api.current.cycleLang(sectionId, btn === BTN_RIGHT ? 1 : -1);
                        api.current.focusHeaderNow(sectionId);
                        evt.stopPropagation();
                        return true;
                    }
                    if (btn === BTN_X) api.current.toggleFavorite(font.family);
                    // 在分区内就地收起，不必滚回分区标题
                    else if (btn === BTN_Y && sectionId) api.current.collapseSection(sectionId);
                },
            },
                // ↓ 档位化预览：0=纯字体名 / 1=方案 A / 2=网页同款三行；展开块常驻
                fpRowContent(font, sample, props.previewLevel, sampleLang, props.synthNone, noGlyph)
            ),
            alias ? aliasLine(alias) : null
        );
    }

    // 比较器只比数据 props：font 引用来自 fonts state（不重载时引用稳定），
    // 其余全是原始值；api 是 ref（恒定引用），函数内容经 current 取最新。
    // t() 依赖的 LANG 模块级常量（加载时定死），不随 state 变化，无需参与比较。
    function fpRowEqual(a, b) {
        return a.font === b.font &&
            a.alias === b.alias &&
            a.sectionId === b.sectionId &&
            a.busy === b.busy &&
            a.isFav === b.isFav &&
            a.inUse === b.inUse &&
            a.previewLevel === b.previewLevel &&
            a.synthNone === b.synthNone &&
            a.noGlyph === b.noGlyph &&
            a.api === b.api;
    }

    var FontRow = React.memo(FontRowBase, fpRowEqual);

    class ErrorBoundary extends React.Component {
        constructor(props) {
            super(props);
            this.state = { detail: null };
        }

        static getDerivedStateFromError(err) {
            return { detail: String((err && err.message) || err) };
        }

        render() {
            if (this.state.detail !== null) {
                return React.createElement("div", { style: { padding: "16px", fontSize: "13px", lineHeight: "1.6" } },
                    React.createElement("div", null, t("crash")),
                    React.createElement("div", { style: { opacity: 0.6, marginTop: "6px" } }, this.state.detail));
            }
            return this.props.children;
        }
    }

    function FontPickerContent(props) {
        var serverApi = props.serverApi;

        var fontsHook = useState([]);
        var fonts = fontsHook[0];
        var setFonts = fontsHook[1];

        var stateHook = useState(null);
        var state = stateHook[0];
        var setState = stateHook[1];

        var queryHook = useState("");
        var query = queryHook[0];
        var setQuery = queryHook[1];

        var busyHook = useState(false);
        var busy = busyHook[0];
        var setBusy = busyHook[1];

        // reqSeqRef 是纯前端请求代号：call() 发起前自增并捕获，settleFetch 发起前捕获；
        // reqSeqRef 不相同即说明回包已被后续动作淘汰，丢弃即可（不改返回语义）。
        var reqSeqRef = useRef(0);

        // 真正改变注入的动作在等待回包期间，顶部摘要优先显示「注入中…」
        var injectingHook = useState(false);
        var injecting = injectingHook[0];
        var setInjecting = injectingHook[1];

        // 动作进行中标志：五个真正改注入的动作在 setInjecting(true) 后置 true，
        // 各自的 RPC 回包到达（call().then）时置 false。标志为 true 期间，
        // settle 轮询拿到的「旧 done」快照不应用、也不触发提前判停——
        // 「注入中…」只由本次动作的 RPC 回包结束，绝不由 settle 回包结束。
        var actionPendingRef = useRef(false);

        // v3.1 模块级信标的本地镜像 busy:原生菜单应用流里 onSelected 是面板卸载前旧
        // 实例的闭包,setInjecting 写在死实例上零 UI 效果,只有模块级 liveAction 能跨
        // 卸载被看到(见文件顶部信标定义与下方 300ms 镜像轮询)。闭包路径(面板未卸载
        // 的环境)仍走 setInjecting/actionPendingRef 原逻辑,信标与之并存。
        var liveBusyHook = useState(false);
        var liveBusy = liveBusyHook[0];
        var setLiveBusy = liveBusyHook[1];

        // 预览缓存上限（MB）：本地 state 立即反映滑块，避免回弹；payload 到达后
        // 再同步为后端权威值。refs 记录待发送值与写入确认状态，供防抖与同步守卫用。
        var cacheMbHook = useState(8);
        var previewCacheMb = cacheMbHook[0];
        var setPreviewCacheMb = cacheMbHook[1];
        var cacheMbTimerRef = useRef(null);
        var cacheMbValueRef = useRef(8);
        var cacheMbPendingRef = useRef(false);
        // face 缓存上限（MB）：本地 state 立即反映滑块，避免回弹；payload 到达后
        // 再同步为后端权威值。refs 记录待发送值与写入确认状态，供防抖与同步守卫用。
        var faceCacheMbHook = useState(256);
        var faceCacheMb = faceCacheMbHook[0];
        var setFaceCacheMb = faceCacheMbHook[1];
        var faceCacheMbTimerRef = useRef(null);
        var faceCacheMbValueRef = useRef(256);
        var faceCacheMbPendingRef = useRef(false);
        // 清除字体缓存的反馈（独立于复制日志，落在 face 缓存按钮下方）
        var cacheClearHook = useState("");
        var cacheClearMsg = cacheClearHook[0];
        var setCacheClearMsg = cacheClearHook[1];

        // 无样张字形字体表（family -> true）：收到 err.noSampleGlyphs 后标记，
        // 触发重渲染让对应行换文案。会话内每个 family 至多触发一次状态更新，
        // 重复标记直接 return；端口变更时整体清空（与 ok/error 状态同生命周期）。
        var noGlyphHook = useState({});
        var noGlyphState = noGlyphHook[0];
        var setNoGlyphState = noGlyphHook[1];

        var messageHook = useState("");
        var message = messageHook[0];
        var setMessage = messageHook[1];

        // 动作失败常驻提示：只由动作 RPC 的失败回包写入，直到下一次动作开始
        // 或动作成功回包才清除；settled/无字形等只读回包绝不碰它。
        var lastErrorHook = useState("");
        var lastError = lastErrorHook[0];
        var setLastError = lastErrorHook[1];

        var collapsedHook = useState({});
        var collapsed = collapsedHook[0];
        var setCollapsed = collapsedHook[1];

        // 各分区各自记住所选语言；没有记录的分区按西文处理（不再有「不筛选」态）
        var langPickHook = useState({});
        var langPick = langPickHook[0];
        var setLangPick = langPickHook[1];

        function applyLangPick(sectionId, key) {
            setLangPick(function (prev) {
                var next = {};
                for (var k in prev) { if (Object.prototype.hasOwnProperty.call(prev, k)) next[k] = prev[k]; }
                next[sectionId] = key;
                return next;
            });
        }

        // 本分区当前的语言：未记录 / 空串一律算西文，展开即进入西文筛选
        function pickedLang(sectionId) {
            return langPick[sectionId] || LANG_KEYS[0];
        }

        // 分类标题与字体行上的左右键都走这里：四态首尾相接循环，
        // 顺序为「西文 → 中文 → 日文 → 韩文 → 西文」，左键反向。
        function cycleLang(sectionId, step) {
            var idx = LANG_KEYS.indexOf(pickedLang(sectionId));
            if (idx < 0) idx = 0;
            applyLangPick(sectionId, LANG_KEYS[(idx + step + LANG_KEYS.length) % LANG_KEYS.length]);
        }

        // 确认键菜单（主开关开时）：字体行 A / 点击 → 弹出「应用西文 / 应用中文」小菜单，
        // 按语言智能归属预选高亮（zh/ja/ko 预选中文，其余预选西文），A→A 两下完成；
        // B 或点空白处关闭且不写任何配置。主开关关闭时不弹菜单，确认键直接应用（1.4.2 行为）
        var menuFontHook = useState(null);
        var menuFont = menuFontHook[0];
        var setMenuFont = menuFontHook[1];
        var menuLatinRef = useRef(null);
        var menuCjkRef = useRef(null);

        useEffect(function () {
            if (!menuFont) return;
            var toCjk = primaryLang(menuFont) !== "latin";
            // force：菜单是新开的弹层，焦点要从字体行主动移进菜单选项，不受防抢占守卫约束
            focusLater(function () {
                var node = toCjk ? menuCjkRef.current : menuLatinRef.current;
                if (!node && typeof document !== "undefined") {
                    node = document.getElementById(toCjk ? "fp-menu-cjk" : "fp-menu-latin");
                }
                return node;
            }, true);
        }, [menuFont]);

        // 「加载更多」已加载条数：按 key（分区 id / search）记住；搜索词变化时重置
        var loadCountsHook = useState({});
        var loadCounts = loadCountsHook[0];
        var setLoadCounts = loadCountsHook[1];

        // 搜索词一变，已加载数量立即回到初始 60（渲染期同步调整，避免多一次空渲染）
        var lastQueryRef = useRef(query);
        if (lastQueryRef.current !== query) {
            lastQueryRef.current = query;
            setLoadCounts({});
            loadCounts = {};
        }

        function limitOf(key) {
            var n = loadCounts[key];
            return typeof n === "number" && n > LIST_LIMIT ? n : LIST_LIMIT;
        }

        function loadMore(key) {
            setLoadCounts(function (prev) {
                var counts = prev || {};
                var next = Object.assign({}, counts);
                var n = typeof counts[key] === "number" && counts[key] > LIST_LIMIT ? counts[key] : LIST_LIMIT;
                next[key] = n + LIST_LIMIT;
                return next;
            });
        }

        // 每个分区标题的 DOM 节点，用于「在分区内按 Y 收起」后把焦点送回标题
        var headerRefs = useRef({});

        // 后端面向用户的消息带 key：按当前语言翻译；没有 key 时回退到原文（日志类文本）
        function textOf(obj) {
            if (!obj) return "";
            if (obj.error_key) return t.apply(null, [obj.error_key].concat(obj.error_args || []));
            return obj.error || obj.message || "";
        }

        function applyPayload(raw) {
            var payload = unwrap(raw);
            if (!payload || typeof payload !== "object") {
                setMessage(t("noData"));
                return;
            }
            setMessage(textOf(payload));
            setState(payload);
            // 后端持久化的常驻错误（启动恢复失败 / 自动补注失败 / 运行中热删 fontTools）：
            // 有就常驻显示；没有就【不清】lastError——清错只由动作开始/成功负责，
            // 避免只读 settle 把启动错误刷掉。last_error 用的是 key，不是 error_key，
            // 所以不能直接喂给 textOf()。
            var le = payload.last_error;
            if (le && typeof le === "object") {
                var leText = le.key
                    ? t.apply(null, [le.key].concat(le.args || []))
                    : (le.message || "");
                if (leText) setLastError(leText);
            }
        }

        // 只有真正改注入的动作 RPC 才写/清常驻错误；读取类方法不参与。
        function call(method, args) {
            var ACTION_METHODS = {
                set_font: true,
                set_cjk_font: true,
                set_split_options: true,
                reapply: true,
                reset_font: true
            };
            var seq = ++reqSeqRef.current; // 发起前自增并捕获代号
            var isAction = !!ACTION_METHODS[method];
            return serverApi.callPluginMethod(method, args || {}).then(function (res) {
                var value = unwrap(res);
                if (res && res.success === false) {
                    var transportError = textOf(value) || t("callFailed", method);
                    setMessage(transportError);
                    if (isAction) setLastError(transportError);
                    return null;
                }
                if (isAction) {
                    // 回包体 ok:false / error_key 也是失败，且会被 applyPayload 清掉 message，
                    // 必须落到常驻 lastError，否则 settle 一拉权威状态红字就没了。
                    if (value && (value.ok === false || value.error_key)) {
                        setLastError(textOf(value) || t("callFailed", method));
                    } else {
                        setLastError(""); // 动作成功：清掉上一次的常驻错误
                    }
                }
                if (seq === reqSeqRef.current) applyPayload(value); // 仅最新请求回包才覆盖状态
                return value;
            }).catch(function (e) {
                var detail = t("callFailedDetail", method, String(e));
                setMessage(detail);
                if (isAction) setLastError(detail);
                return null;
            });
        }

        function refresh() {
            serverApi.callPluginMethod("get_fonts", {}).then(function (res) {
                var value = unwrap(res);
                if (Array.isArray(value)) setFonts(value);
                else if (value && Array.isArray(value.fonts)) setFonts(value.fonts);
                else setFonts([]);
            }).catch(function () { /* 忽略：下面 get_font_state 会提示 */ });
            call("get_font_state").then(function (value) {
                // 自动补注入/外部改动若发生在面板挂载之后，唯一一次只读回包可能停在旧快照
                // （targets 全 false + 注入后新端口）。回包不稳定就启动短轮询兜底再拉一次。
                if (!value || !allInjected(value)) startSettle();
            });
        }

        // 打开面板只读一次：get_fonts + get_font_state。
        // 状态一次取回；注入后只做短轮询确认三行 ok，不做任何命中探测
        // 前端不再做任何定时轮询；QAM / MainMenu 的补注入由后端注入窗口负责。
        useEffect(function () {
            refresh();
        }, []);

        // ---- 列表样张字体懒加载 ------------------------------------------------
        // 行内样张 / 展开块样张先用 fpPreviewSlot(family) 作内部族名写进 --fp-family；
        // 真正滚进视口时才向后端取该字体的极小子集 URL，注入 @font-face 后浏览器自动
        // 换字。隐藏的展开块（display:none）不会进入视口，因此不抽面、不加载字体。
        // @font-face 规则直接写专用 <style> 节点（同步注入，写完即可接着 fonts.load），
        // 不走 React state：一次滚动可新增数十条规则，走 state 会触发整面板重渲染（jank）。
        var previewStyleRef = useRef(null);
        var previewRulesRef = useRef({}); // slot -> rule 字符串，按 slot 去重
        var previewFontsRef = useRef({});
        var previewRetryRef = useRef({});
        var rootRef = useRef(null);
        var ioRef = useRef(null);
        var previewPortRef = useRef(null);
        var previewGenRef = useRef(0); // 字体服务代数:仅真实重启(端口真变更)时 +1

        // 字体行回调经 ref 转发（每次渲染更新为最新闭包）：FontRow 已 memo 化，
        // memo 跳过重渲染时子组件持有的还是上次渲染的闭包，直接传函数会读到旧状态
        // （favorites/current/categories 等）。ref 只存引用，行组件调用时取 current，
        // 永远是最新一次渲染的函数。函数声明在组件内被提升，此处赋值合法。
        var rowApiRef = useRef(null);
        rowApiRef.current = {
            choose: choose,
            toggleFavorite: toggleFavorite,
            collapseSection: collapseSection,
            cycleLang: cycleLang,
            hasLangPills: hasLangPills,
            focusHeaderNow: focusHeaderNow,
        };

        // 把 @font-face 规则增量追加进专用 style 节点（不走 state，避免全量重写 jank）。
        // 同一 slot 只写一次；用 CSSStyleSheet.insertRule 只追加新规则，不碰已加载字体的
        // 规则——旧版整段 textContent 重写会销毁全部 @font-face 触发宽度重排（放大器：
        // 每次新字体滚入都全量重建，24 条→60 条）。CEF 126 已实测 insertRule 可用，
        // 保留 textContent 写法作兜底（sheet 不可用时回退）。
        function commitPreviewRule(slot, rule) {
            if (previewRulesRef.current[slot]) return;
            previewRulesRef.current[slot] = rule;
            var node = previewStyleRef.current;
            if (!node) return;
            var sheet = node.sheet;
            if (sheet && typeof sheet.insertRule === "function") {
                try {
                    sheet.insertRule(rule, sheet.cssRules.length);
                    return;
                } catch (e) {
                    // insertRule 抛错（老引擎/无效规则）时回退到全量 textContent 写法
                }
            }
            node.textContent = Object.keys(previewRulesRef.current).map(function (k) {
                return previewRulesRef.current[k];
            }).join("");
        }

        // 标记无样张字形字体：触发重渲染让对应行换文案。不可变更新；
        // 已标记过的 family 直接复用旧对象（React 同引用即跳过渲染），会话内
        // 每个 family 至多触发一次状态更新。
        function markNoGlyphFont(family) {
            setNoGlyphState(function (prev) {
                if (prev && prev[family]) return prev;
                var next = {};
                for (var k in prev) { if (Object.prototype.hasOwnProperty.call(prev, k)) next[k] = prev[k]; }
                next[family] = true;
                return next;
            });
        }

        function ensurePreviewFont(family, slot) {
            if (!family || !slot) return;
            var seen = previewFontsRef.current;
            // 已就绪/在途/已判定永久回退：直接返回，不重复发 RPC（预热与 IO 懒加载天然去重；
            // permanent-fallback 为会话级缓存，命中后连 RPC 都不发）
            if (seen[family] === "ok" || seen[family] === "loading" || seen[family] === "permanent-fallback") return;
            // 失败态：走原有最多 1 次重试；已重试过则放弃（显示 fallback）
            var retries = previewRetryRef.current;
            if (seen[family] === "error") {
                if ((retries[family] || 0) >= 1) return;
                retries[family] = (retries[family] || 0) + 1;
            }
            seen[family] = "loading";
            var gen = previewGenRef.current;
            // 返回 promise 供全量预热队列限流；IO/rescan 等调用点忽略返回值即可
            return serverApi.callPluginMethod("get_preview_font", { family: family }).then(function (res) {
                if (gen !== previewGenRef.current) return; // 字体服务已重启（代数变化），丢弃旧代数的 URL
                var value = unwrap(res);
                if (value && value.error_key === "err.noSampleGlyphs") {
                    // 预期失败（字体不含样张字符）：永久 fallback，不进重试通道
                    seen[family] = "permanent-fallback";
                    markNoGlyphFont(family);
                    return;
                }
                if (!value || value.ok !== true || !value.url) {
                    seen[family] = "error";
                    return;
                }
                // 按真实字重注册全部面（400/500/600/700…）：600 请求才能按 CSS 规则命中最近的真面。
                var faceList = Array.isArray(value.faces) ? value.faces : [];
                var rule = "";
                for (var fi = 0; fi < faceList.length; fi++) {
                    var pf = faceList[fi];
                    var ffmt = FP_PREVIEW_MIME_FORMAT[pf.mime] || "truetype";
                    rule += '@font-face{font-family:"' + slot + '";font-style:normal;' +
                        'font-weight:' + pf.weight + ';font-display:swap;src:url("' + pf.url + '") ' +
                        'format("' + ffmt + '");}\n';
                }
                seen[family] = "ok";
                commitPreviewRule(slot, rule);
                // 触发浏览器真正下载字体子集（全量预热依赖它）；不再挂任何加载期门控回调。
                // 门控对横向跳无效且会造成字体名短暂消失的闪烁，已全撤（用户明确要求）。
                try {
                    for (var fw = 0; fw < faceList.length; fw++) {
                        var loaded = document.fonts.load(String(faceList[fw].weight) + ' 15px "' + slot + '"');
                        if (loaded && typeof loaded.catch === "function") loaded.catch(function () {});
                    }
                } catch (e) {}
            }).catch(function () {
                seen[family] = "error";
            });
        }

        // 全量预热：面板打开即把当前列表所有字体的子集预取并加载，不等滚动触发。
        // 复用 ensurePreviewFont（含去重/RPC/commitPreviewRule/fonts.load/状态机），
        // 本函数只负责「收集目标 + 限流并发」，不重写任何字体加载逻辑。
        function prewarmAllFonts() {
            var root = rootRef.current;
            if (!root) return;
            var nodes = root.querySelectorAll(".fp-nm[data-fp-font]");
            var families = [];
            var seen = {};
            for (var i = 0; i < nodes.length; i++) {
                var fam = nodes[i].getAttribute("data-fp-font");
                var slt = nodes[i].getAttribute("data-fp-slot");
                if (!fam || !slt || seen[fam]) continue;
                seen[fam] = 1;
                families.push({ family: fam, slot: slt });
            }
            if (!families.length) return;
            var LIMIT = 6; // 并发上限：60 个字体也不会瞬间打满 60 个 RPC
            var idx = 0;
            var active = 0;
            function pump() {
                while (idx < families.length && active < LIMIT) {
                    var item = families[idx++];
                    active++;
                    var p;
                    try {
                        p = ensurePreviewFont(item.family, item.slot);
                    } catch (e) {
                        p = null;
                    }
                    if (p && typeof p.then === "function") {
                        p.then(finish, finish);
                    } else {
                        Promise.resolve().then(finish); // 去重早退项也走异步，避免深递归
                    }
                }
                if (idx >= families.length && typeof window !== "undefined") {
                    window.__fpPrewarmDone = true; // 预热队列已全部入队（供探针观察）
                }
            }
            function finish() {
                active--;
                pump();
            }
            pump();
        }

        // 视口可见判定：嵌入式 CEF 的 about:blank webview 里，IntersectionObserver 对
        // 初始/新挂载即已可见的节点首帧回调不来，故用几何直接判定作同步补调依据。
        function isFpNodeVisible(el) {
            var r = el.getBoundingClientRect();
            return r.bottom > 0 && r.top < window.innerHeight;
        }

        // 视口补扫:IO 挂载与字体服务端口变更两个 useEffect 共用的节点遍历。
        // __fpObserved 保证每节点只同步补调一次;端口变更路径先清零该标记再走这里。
        function rescanNodes() {
            var io = ioRef.current;
            if (!io || !rootRef.current) return;
            var nodes = rootRef.current.querySelectorAll(".fp-nm[data-fp-font],.fp-prev[data-fp-font],.fp-ex-line[data-fp-font]");
            for (var i = 0; i < nodes.length; i++) {
                var node = nodes[i];
                if (node.__fpObserved) continue;
                node.__fpObserved = 1;
                if (isFpNodeVisible(node)) {
                    ensurePreviewFont(node.getAttribute("data-fp-font"), node.getAttribute("data-fp-slot"));
                }
                io.observe(node);
            }
        }

        useEffect(function () {
            var root = rootRef.current;
            if (!root) return;
            if (typeof IntersectionObserver === "undefined") {
                // 老引擎兜底：只取行内样张，隐藏的展开样张等聚焦后再说
                var rows = root.querySelectorAll(".fp-nm[data-fp-font],.fp-prev[data-fp-font]");
                for (var j = 0; j < rows.length; j++) {
                    ensurePreviewFont(rows[j].getAttribute("data-fp-font"), rows[j].getAttribute("data-fp-slot"));
                }
                return;
            }
            var io = new IntersectionObserver(function (entries) {
                for (var i = 0; i < entries.length; i++) {
                    if (!entries[i].isIntersecting) continue;
                    var el = entries[i].target;
                    // error 态的行不解除观察：滚出再滚回视口会再次触发本回调，
                    // ensurePreviewFont 内的重试闸门（每族整个会话一次）兜住请求频率
                    if (previewFontsRef.current[el.getAttribute("data-fp-font")] !== "error") {
                        io.unobserve(el);
                    }
                    ensurePreviewFont(el.getAttribute("data-fp-font"), el.getAttribute("data-fp-slot"));
                }
            }, { rootMargin: "300px 0px" });
            ioRef.current = io;
            var mo = new MutationObserver(function () { rescanNodes(); });
            mo.observe(root, { childList: true, subtree: true });
            rescanNodes();
            prewarmAllFonts(); // 面板打开即全量预热，不等滚动触发（异步进行，不阻塞 effect 返回）
            return function () { mo.disconnect(); io.disconnect(); ioRef.current = null; };
        }, []);

        // 字体服务重启（reset_font 后再选字）端口/token 全变，旧 @font-face URL 会 404。
        // 端口 effect 区分首次同步与真实变更：首次（挂载后首个 payload）只记端口，
        // 不清缓存——挂载 effect 的 rescanNodes 已经补调过，这里再清空会造成同族
        // 二次请求（mount 双请求）；仅真实变更才清空并重扫。
        useEffect(function () {
            var port = state && state.server && state.server.port;
            var io = ioRef.current;
            if (!port || !io || !rootRef.current) return;
            if (previewPortRef.current === port) return;
            if (previewPortRef.current === null) {
                previewPortRef.current = port; // 首次同步:只记端口
                return;
            }
            // 真实变更：旧 URL 已失效，清空重扫；代数 +1 使在途旧响应失效
            previewPortRef.current = port;
            previewGenRef.current += 1;
            previewFontsRef.current = {};
            previewRetryRef.current = {}; // 新端口 = 新机会，重试计数一并清零
            previewRulesRef.current = {}; // 同 slot 去重表一并清，允许写入新 URL 的规则
            setNoGlyphState({}); // 无字形标记与 ok/error 状态同生命周期；重开面板/端口变化后重新 RPC 会再次命中 error_key 并重新标记
            // insertRule 追加的规则挂在 sheet 上：光清 textContent 不足以删除它们，
            // 必须逐条 deleteRule，否则新端口的旧 URL 规则残留会 404。
            if (previewStyleRef.current) {
                var psheet = previewStyleRef.current.sheet;
                if (psheet && typeof psheet.deleteRule === "function") {
                    try {
                        while (psheet.cssRules.length) psheet.deleteRule(0);
                    } catch (e) {
                        previewStyleRef.current.textContent = "";
                    }
                } else {
                    previewStyleRef.current.textContent = "";
                }
            }
            // reset 后同样同步补调当前可见行：端口变了要重新取新 URL，
            // 只靠 IO 首帧回调同样会漏加载。
            var nodes = rootRef.current.querySelectorAll(".fp-nm[data-fp-font],.fp-prev[data-fp-font],.fp-ex-line[data-fp-font]");
            for (var i = 0; i < nodes.length; i++) {
                nodes[i].__fpObserved = 0;
            }
            rescanNodes();
            prewarmAllFonts(); // 端口全变、旧 URL 全部失效：重新全量预热
        }, [state && state.server && state.server.port]);

        // ---- P4 展开滚动稳定 ----------------------------------------------------
        // C 方案展开块 display:none→block 会让聚焦行高度突增（约 +110px），
        // Steam 原生滚动是在展开前算的，聚焦行可能被顶得半截可见或整个出视口
        // （表现为「往下按跳回分类」的残留场景）。
        // focusin 捕获 gpfocus 到达时机后连调三次 scrollIntoView({block:"nearest"})：
        //   同步一次（类已挂则布局立即生效）+ 0ms/120ms 各兜底一次，
        //   覆盖「Steam 先发事件后挂类」的时序差与 QAM overlay 页 rAF 节流
        //   （实测 rAF 回调在 overlay 里可能不跑，2026-11-18 探针实证）。
        // block:"nearest" 幂等：只在行不完整可见时微调，不与 Steam 自身滚动叠加。
        useEffect(function () {
            function onFpFocusIn(evt) {
                var el = evt.target;
                if (!el || !el.classList || !el.classList.contains("gpfocus")) return;
                if (!el.querySelector || !el.querySelector(".fp-font-row .fp-ex")) return;
                el.scrollIntoView({ block: "nearest" });
                setTimeout(function () { el.scrollIntoView({ block: "nearest" }); }, 0);
                setTimeout(function () { el.scrollIntoView({ block: "nearest" }); }, 120);
            }
            document.addEventListener("focusin", onFpFocusIn, true);
            return function () {
                document.removeEventListener("focusin", onFpFocusIn, true);
            };
        }, []);

        // ---- 动作后的短轮询 -----------------------------------------------------
        // 会改注入状态的动作，返回值是在「main 已注入、后台动态注入刚起步」时算出来的中间态，
        // 之后没人再取，面板就会停在中间态（必须重开 QAM 才刷新）。
        // 这里在动作后立刻取一次，再每 0.5 秒补取，最多 10 跳（约 5 秒）；
        // 三个目标全部 ok 立即收手，到上限也安静停下（不报错、不改文案）。
        // 上一跳没回来就跳过这一跳（单飞）；同一时刻只允许一个轮询。
        var SETTLE_INTERVAL = 500;
        var SETTLE_MAX_TICKS = 10;
        var settleRef = useRef({ timer: null, tick: 0, inFlight: false, token: 0 });
        var aliveRef = useRef(true);

        useEffect(function () {
            aliveRef.current = true;
            return function () {
                aliveRef.current = false;
                stopSettle();
                if (cacheMbTimerRef.current) clearTimeout(cacheMbTimerRef.current);
            };
        }, []);

        function stopSettle() {
            var s = settleRef.current;
            s.token += 1;
            if (s.timer !== null) {
                clearTimeout(s.timer);
                s.timer = null;
            }
            s.tick = 0;
        }

        function allInjected(payload) {
            if (!payload || !Array.isArray(payload.targets) || !payload.targets.length) return false;
            for (var i = 0; i < payload.targets.length; i++) {
                if (!payload.targets[i] || payload.targets[i].ok !== true) return false;
            }
            // targets 与 inject_level 存在时序差：两者都稳定才算真正注入完成，
            // 避免「targets 全 ok 但 inject_level 仍是 none」的半截状态冻结轮询。
            return payload.inject_level === "done" || payload.inject_level === "healed";
        }

        function settleFetch(token) {
            var s = settleRef.current;
            if (s.inFlight) return; // 上一跳还没回来，这一跳跳过，不叠加
            s.inFlight = true;
            var seq = reqSeqRef.current; // 发起前捕获代号（不自增）
            serverApi.callPluginMethod("get_font_state", {}).then(function (res) {
                s.inFlight = false;
                if (seq !== reqSeqRef.current) return; // 被后续动作淘汰的旧代号回包，直接丢弃
                if (!aliveRef.current || token !== s.token) return;
                if (!res || res.success === false) return;
                var value = unwrap(res);
                if (!value || typeof value !== "object") return;
                // 动作进行中：settle 拿到的任何「旧 done」回包都不应用、也不触发
                // allInjected 提前停轮询（inFlight 已在上方复位，不会卡死轮询槽）。
                // 本次注入是否完成以动作自身 RPC 回包为准。
                if (actionPendingRef.current) return;
                applyPayload(value);
                if (allInjected(value)) stopSettle();
            }).catch(function () { s.inFlight = false; });
        }

        function settleTick(token) {
            var s = settleRef.current;
            s.timer = null;
            if (!aliveRef.current || token !== s.token) return;
            settleFetch(token);
            s.tick += 1;
            if (s.tick < SETTLE_MAX_TICKS) {
                s.timer = setTimeout(function () { settleTick(token); }, SETTLE_INTERVAL);
            } else {
                // 轮询到上限仍不稳定：只解除动作屏蔽兜底，不直接碰 UI 状态；
                // 动作若仍在进行，「注入中…」由其 RPC 回包（动作 .then）负责清除
                actionPendingRef.current = false;
            }
        }

        function startSettle() {
            stopSettle(); // 新动作开始前先停掉旧的轮询
            var s = settleRef.current;
            var token = s.token;
            s.tick = 0;
            settleFetch(token); // 动作后立刻取一次，不等第一个间隔
            s.timer = setTimeout(function () { settleTick(token); }, SETTLE_INTERVAL);
        }

        // v3.1 300ms 镜像轮询 effect:mount 启动、unmount clearInterval。读模块级
        // liveAction 信标(跨卸载存活):phase "running" → 点亮 liveBusy(「注入中…」);
        // phase "done" → 熄灭 liveBusy、清信标、startSettle() 拉回权威状态(重挂载的新
        // 实例由此获得完成通知,变「手动注入 · HH:MM」,无需重进面板);陈旧保护:
        // running 且 at 距今 > 120000ms 视为孤儿旗(桥死残留),清除防「注入中」永挂。
        // 已知边界:闭包路径完成时信标 done 的镜像清除最多滞后一个轮询周期(300ms),
        // 不可感知;面板卸载→重挂载间隙(~0.5-1s)注入中不可见,属固有(无实例可渲染)。
        useEffect(function () {
            var liveTimer = setInterval(function () {
                // 导入回包消息（模块旗）：文件选择器打开期间旧实例已卸载，
                // 由重挂载后的存活实例在这里取走显示（同 liveAction 镜像思路）
                if (liveConfigMsg) {
                    var cm = liveConfigMsg;
                    liveConfigMsg = null;
                    if (Date.now() - cm.at < 20000) setConfigMsg(cm.text);
                }
                if (liveAction && liveAction.phase === "running") {
                    if (Date.now() - liveAction.at > 120000) {
                        liveAction = null; // 孤儿旗清除
                        setLiveBusy(false);
                        return;
                    }
                    setLiveBusy(true);
                    return;
                }
                if (liveAction && liveAction.phase === "done") {
                    liveAction = null;
                    setLiveBusy(false);
                    startSettle(); // 拉回权威状态(动作 RPC 的 applyPayload 已由 call 内部处理过)
                }
            }, 300);
            return function () { clearInterval(liveTimer); };
        }, []);

        // 写入槽位：复用现有 set_font / set_cjk_font，动作后照常短轮询确认三行状态
        function applyToSlot(slot, family) {
            if (busy) return;
            setLastError(""); // 新动作开始：清掉上一次的常驻错误
            setBusy(true);
            setInjecting(true);
            actionPendingRef.current = true;
            // 模块级信标 running:死实例闭包执行到这行也能写模块变量(v3.1 §2),
            // 由存活实例的 300ms 镜像轮询读取并点亮「注入中…」
            liveAction = { slot: slot, family: family, phase: "running", at: Date.now() };
            stopSettle();
            call(slot === "cjk" ? "set_cjk_font" : "set_font", { family: family }).then(function (value) {
                setBusy(false);
                actionPendingRef.current = false;
                setInjecting(false); // 「注入中…」由本次动作的 RPC 回包结束（null 也清，失败由 call 报错）
                // 信标 done:闭包路径完成时同步模块旗,轮询实例据此熄灭镜像并 startSettle 拉权威状态
                liveAction = { slot: liveAction && liveAction.slot, family: liveAction && liveAction.family, phase: "done", at: Date.now() };
                startSettle(); // 无条件兜底：回包丢失/失败也要取回权威状态
            });
        }

        // 确认键入口：主开关开 → 弹「应用西文 / 应用中文」确认（1.4.26 原生上下文菜单方案：
        // 优先 CSS Loader 同款 Steam 原生导航树 = DFL showContextMenu + Menu / MenuItem，
        // 焦点进入 / dpad 闭环 / B 取消全部原生；DFL 导出缺失时回退自绘 overlay，1.4.25
        // 全链路原样保留；按语言预选语义不变）；主开关关 → 直接应用为西文槽（set_font），
        // 与 1.4.2 行为完全一致
        function choose(family, font) {
            if (busy) return;
            if (splitOn) {
                openConfirmMenu(font || { family: family });
                return;
            }
            applyToSlot("latin", family);
        }

        // DFL 主路径确认菜单（CSS Loader 同款原生上下文菜单）：decky-loader 注入的 @decky/ui
        // showContextMenu + Steam 原生 Menu / MenuItem。弹出的菜单本身就是 Steam 原生导航树
        // 的一部分：焦点进入 / dpad 闭环 / B 取消全部由 Steam 托管（菜单自带，无需实现）——
        // 因此本函数严禁手工 focusLater / focusDomNode，也严禁手工 close（原生菜单选中后
        // 自行关闭，showContextMenu 无返回值可用）。智能预选靠排序实现：非西文字体
        // （zh/ja/ko）把「应用中文」排第一（原生菜单首项自动获得焦点，DOM 顺序即预选），
        // 西文字体则「应用西文」在前。
        function openConfirmMenu(font) {
            // 运行时判据（Phase 0 修正口径）：DFL 三件导出齐全才走原生菜单，缺一即回退
            var dflReady = typeof deckyFrontendLib.showContextMenu === "function" &&
                typeof deckyFrontendLib.Menu === "function" &&
                typeof deckyFrontendLib.MenuItem === "function";
            if (!dflReady) {
                logDflFallbackOnce();
                // fallback：既有自绘 overlay 全链路原样（menuFont state → confirmMenu 渲染）
                setMenuFont(font);
                return;
            }
            var family = font.family;
            // hasCjk / cjkEmpty 与 confirmMenu 完全同款判定（增补 1 语义原样迁移）
            var hasCjk = !!(font.zh || font.zh_extra || font.ja || font.ko);
            var cjkEmpty = !(state && state.family_cjk);
            // 三态提示（增补 1）：hasCjk 时置顶一条 disabled MenuItem 灰显（槽空=回填 /
            // 槽占用=剔字，cjkEmpty 二选一）；!hasCjk 时无置顶项（null，React 跳过），
            // descCjkNone 语义改挂在「应用中文」项 children 内以小字带出（见 cjkItem）。
            // Phase 0 实证三件齐全；MenuItem 支持 disabled（灰显不可选中，Steam 原生行为）
            var hintItem = hasCjk
                ? h(deckyFrontendLib.MenuItem, { key: "fp-dfl-hint", disabled: true },
                    cjkEmpty ? t("descLatinBackfill") : t("descLatinStrip"))
                : null;
            // 两选项：onSelected 只做 applyToSlot——原生菜单选中后自行关闭，不调任何 close；
            // MenuItem 无 desc prop，「desc 小字」需组合进 children 时用一个内联 div
            // （fontSize 10px / opacity 0.55），不引入其它样式
            var latinItem = h(deckyFrontendLib.MenuItem, {
                key: "fp-dfl-latin",
                onSelected: function () { applyToSlot("latin", family); },
            }, t("menuLatin"));
            var cjkItem = h(deckyFrontendLib.MenuItem, {
                key: "fp-dfl-cjk",
                // !hasCjk：该字体不含中文字形，「应用中文」禁用灰显，descCjkNone 小字带出
                // （语义与 fallback overlay 的 cjkDesc 一致；hasCjk 时该项可正常选中）
                disabled: !hasCjk,
                onSelected: function () { applyToSlot("cjk", family); },
            },
                t("menuCjk"),
                !hasCjk ? h("div", { style: { fontSize: "10px", opacity: 0.55 } }, t("descCjkNone")) : null);
            // 排序即智能预选：原生菜单首项自动获得焦点，DOM 顺序即预选
            var orderedItems = primaryLang(font) !== "latin" ? [cjkItem, latinItem] : [latinItem, cjkItem];
            var menu = h(deckyFrontendLib.Menu, { key: "fp-dfl-menu" },
                hintItem,        // 增补 1 三态，disabled 灰显
                orderedItems);   // primaryLang 排序
            // 单参裸调：对齐 CSS Loader / decky-cloud-save 等生产先例（showContextMenu(menu)）
            deckyFrontendLib.showContextMenu(menu);
        }

        function reset() {
            if (busy) return;
            setLastError(""); // 新动作开始：清掉上一次的常驻错误
            setBusy(true);
            setInjecting(true);
            actionPendingRef.current = true;
            // 信标 running(reset 无单槽语义,slot/family 如实记 null)
            liveAction = { slot: null, family: null, phase: "running", at: Date.now() };
            stopSettle();
            call("reset_font").then(function (value) {
                setBusy(false);
                actionPendingRef.current = false;
                setInjecting(false); // 「注入中…」由本次动作的 RPC 回包结束（null 也清，失败由 call 报错）
                liveAction = { slot: null, family: null, phase: "done", at: Date.now() };
                startSettle();
            });
        }

        // 抽取嵌入说明行 = 重新注入当前字体：复用后端已有的 reapply，不另起流程。
        // 没选字体时安静地什么都不做（不发请求、不弹提示）
        function reapplyFont() {
            if (busy || (!current && !(state && state.family_cjk))) return;
            setLastError(""); // 新动作开始：清掉上一次的常驻错误
            setBusy(true);
            setInjecting(true);
            actionPendingRef.current = true;
            // 信标 running(reapply 重新注入当前组合,slot/family 如实记 null)
            liveAction = { slot: null, family: null, phase: "running", at: Date.now() };
            stopSettle();
            call("reapply").then(function (value) {
                setBusy(false);
                actionPendingRef.current = false;
                setInjecting(false); // 「注入中…」由本次动作的 RPC 回包结束（null 也清，失败由 call 报错）
                liveAction = { slot: null, family: null, phase: "done", at: Date.now() };
                startSettle();
            });
        }

        // CEF 调试口：无 UI 开关、缺省常开；cefInfo 仅用于渲染端口状态/错误提示行
        var cefInfo = (state && state.cef) || { port: null, tabs: null, error: "" };

        // 分槽注入（按语言注入）开关状态：主开关 + 子开关（禁用假加粗），全部来自后端 payload；
        // 子开关默认值由后端口径统一（synth_weight_none 缺省=开）
        var splitOn = !!(state && state.cjk_split);
        var synthNone = !!(state && state.synth_weight_none);
        var italic = !!(state && state.italic);
        var autoUpdateMap = !!(state && state.auto_update_map);
        // 字体预览样张档位：0 关闭 / 1 方案 A / 2 方案 B
        var previewLevel = 2;
        if (state && typeof state.preview_level === "number") {
            previewLevel = Math.max(0, Math.min(2, state.preview_level | 0));
        }
        // 预览缓存字节上限（MB）：payload 为后端权威值，收敛到 1-30
        var payloadCacheMb = 8;
        if (state && typeof state.preview_cache_mb === "number") {
            payloadCacheMb = Math.max(1, Math.min(30, state.preview_cache_mb | 0));
        }
        // payload 更新（含 RPC 回包 applyPayload）后同步本地滑块值；写入未确认期间
        // 暂停同步，避免拖动中被稍后到达的旧 payload 拉回（回弹）。
        useEffect(function () {
            if (!cacheMbPendingRef.current) setPreviewCacheMb(payloadCacheMb);
        }, [payloadCacheMb]);
        // face 缓存字节上限（MB）：payload 为后端权威值，收敛到 64-1024
        var payloadFaceCacheMb = 256;
        if (state && typeof state.face_cache_mb === "number") {
            payloadFaceCacheMb = Math.max(64, Math.min(1024, state.face_cache_mb | 0));
        }
        // payload 更新（含 RPC 回包 applyPayload）后同步本地滑块值；写入未确认期间
        // 暂停同步，避免拖动中被稍后到达的旧 payload 拉回（回弹）。
        useEffect(function () {
            if (!faceCacheMbPendingRef.current) setFaceCacheMb(payloadFaceCacheMb);
        }, [payloadFaceCacheMb]);

        // 档位滑块行组件 TierSliderRow 已提到模块层（buttonOf 之后），
        // 内部改用原生 SliderField：方向键一次一档、点击拖拽即可调档。
        // 必须以 h(TierSliderRow, {...}) 调用保持实例稳定。

        // 开关变化会改变注入 CSS（剔字掩码版本 / Motiva Sans / synthesis 行），
        // 后端会按当前字体重新注入一次，所以动作后照常走一次有界轮询确认三行状态
        function toggleSplit() {
            if (busy) return;
            setLastError(""); // 新动作开始：清掉上一次的常驻错误
            setBusy(true);
            setInjecting(true);
            actionPendingRef.current = true;
            // 信标 running(开关动作无单槽语义,slot/family 如实记 null)
            liveAction = { slot: null, family: null, phase: "running", at: Date.now() };
            stopSettle();
            call("set_split_options", { cjk_split: !splitOn }).then(function (value) {
                setBusy(false);
                actionPendingRef.current = false;
                setInjecting(false); // 「注入中…」由本次动作的 RPC 回包结束（null 也清，失败由 call 报错）
                liveAction = { slot: null, family: null, phase: "done", at: Date.now() };
                startSettle();
            });
        }

        function toggleSynth() {
            if (busy) return;
            setLastError(""); // 新动作开始：清掉上一次的常驻错误
            setBusy(true);
            setInjecting(true);
            actionPendingRef.current = true;
            // 信标 running(开关动作无单槽语义,slot/family 如实记 null)
            liveAction = { slot: null, family: null, phase: "running", at: Date.now() };
            stopSettle();
            call("set_split_options", { synth_weight_none: !synthNone }).then(function (value) {
                setBusy(false);
                actionPendingRef.current = false;
                setInjecting(false); // 「注入中…」由本次动作的 RPC 回包结束（null 也清，失败由 call 报错）
                liveAction = { slot: null, family: null, phase: "done", at: Date.now() };
                startSettle();
            });
        }

        function toggleItalic() {
            if (busy) return;
            setLastError("");
            setBusy(true);
            setInjecting(true);
            actionPendingRef.current = true;
            liveAction = { slot: null, family: null, phase: "running", at: Date.now() };
            stopSettle();
            call("set_italic", { enabled: !italic }).then(function (value) {
                setBusy(false);
                actionPendingRef.current = false;
                setInjecting(false);
                liveAction = { slot: null, family: null, phase: "done", at: Date.now() };
                startSettle();
            });
        }

        function toggleAutoUpdateMap() {
            if (busy) return;
            setLastError("");
            setBusy(true);
            call("set_auto_update_map", { enabled: !autoUpdateMap }).then(function () {
                setBusy(false);
            });
        }

        // 预览样张档位：纯前端渲染开关，不改注入 CSS；后端只落盘不重新注入。
        // 档位由原生 SliderField 的 onChange 落盘（setLevels）。
        function setLevels(patch) {
            if (busy) return;
            setLastError(""); // 新动作开始：清掉上一次的常驻错误（同样走 set_split_options）
            setBusy(true);
            stopSettle();
            call("set_split_options", patch).then(function (value) {
                setBusy(false);
                startSettle();
            });
        }

        // 预览缓存上限滑块：纯缓存设置，后端只落盘、不重新注入 CSS，因此不占用
        // busy、也不走 startSettle（call 内部已 applyPayload 回写新值）。连续拖动会
        // 高频 onChange，用短防抖只送最终值，避免走 setLevels 的 busy 互斥把中间的
        // onChange 丢掉、滑块被旧 payload 拉回。本地 state 在 onChange 当下即更新。
        function setCacheMb(v) {
            var next = Math.max(1, Math.min(30, v | 0));
            cacheMbValueRef.current = next;
            cacheMbPendingRef.current = true;
            setPreviewCacheMb(next);
            if (cacheMbTimerRef.current) clearTimeout(cacheMbTimerRef.current);
            cacheMbTimerRef.current = setTimeout(function () {
                cacheMbTimerRef.current = null;
                call("set_split_options", { preview_cache_mb: cacheMbValueRef.current }).then(function () {
                    // 若期间又拖动产生了新值，保护继续有效，直到最后一次写入确认
                    if (!cacheMbTimerRef.current) cacheMbPendingRef.current = false;
                });
            }, 100);
        }
        // face 缓存上限滑块：纯缓存设置，后端只落盘、不重新注入 CSS，因此不占用
        // busy、也不走 startSettle（call 内部已 applyPayload 回写新值）。连续拖动会
        // 高频 onChange，用短防抖只送最终值，避免走 setLevels 的 busy 互斥把中间的
        // onChange 丢掉、滑块被旧 payload 拉回。本地 state 在 onChange 当下即更新。
        function pushFaceCacheMb(v) {
            var next = Math.max(64, Math.min(1024, v | 0));
            faceCacheMbValueRef.current = next;
            faceCacheMbPendingRef.current = true;
            setFaceCacheMb(next);
            if (faceCacheMbTimerRef.current) clearTimeout(faceCacheMbTimerRef.current);
            faceCacheMbTimerRef.current = setTimeout(function () {
                faceCacheMbTimerRef.current = null;
                call("set_face_cache_mb", { value: faceCacheMbValueRef.current }).then(function () {
                    // 若期间又拖动产生了新值，保护继续有效，直到最后一次写入确认
                    if (!faceCacheMbTimerRef.current) faceCacheMbPendingRef.current = false;
                });
            }, 100);
        }

        // 清除字体缓存：只删 face 缓存；后端保留当前注入所需文件，不碰样张缓存与上限
        function clearFontCache() {
            if (busy) return;
            setBusy(true);
            setCacheClearMsg("");
            call("clear_font_cache", {}).then(function (value) {
                setBusy(false);
                setCacheClearMsg(value && value.ok !== false
                    ? t("fontCacheCleared") : t("fontCacheClearFailed"));
            }).catch(function () {
                setBusy(false);
                setCacheClearMsg(t("fontCacheClearFailed"));
            });
        }

        // 复制日志：后端只读返回裁剪后的最新日志；前端写剪贴板。不占用 busy，也不动其它面板状态
        var copyHook = useState("");
        var copyMsg = copyHook[0];
        var setCopyMsg = copyHook[1];

        // 更新 UI 映射：手动强制刷新 DeckThemes class 翻译表并重生成槽 CSS
        var mapMsgHook = useState("");
        var mapMsg = mapMsgHook[0];
        var setMapMsg = mapMsgHook[1];

        function refreshMap() {
            if (busy) return;
            setBusy(true);
            setMapMsg(t("mapRefreshing"));
            serverApi.callPluginMethod("refresh_translations", {}).then(function (res) {
                setBusy(false);
                var value = unwrap(res);
                if (!res || res.success === false || !value || value.ok === false) {
                    setMapMsg(t("mapRefreshFail") + ((value && value.error) || ""));
                    return;
                }
                var tr = value.translations || {};
                setMapMsg(t("mapRefreshed", tr.aliases || 0, tr.components || 0));
            }).catch(function (e) {
                setBusy(false);
                setMapMsg(t("mapRefreshFail") + (e || ""));
            });
        }

        // 配置导出 / 导入（文件形式）：按钮反馈消息
        var configMsgHook = useState("");
        var configMsg = configMsgHook[0];
        var setConfigMsg = configMsgHook[1];

        // clipboard API 不可用或被拒时，退回隐藏 textarea + execCommand
        function copyViaTextarea(text) {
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
            return ok;
        }

        function copyLog() {
            setCopyMsg(t("reading"));
            serverApi.callPluginMethod("get_recent_log", {}).then(function (res) {
                var value = unwrap(res);
                if (!res || res.success === false || !value || !value.ok) {
                    setCopyMsg(t("copyFail") + ((value && value.error) || t("logReadFail")));
                    return;
                }
                var text = value.text || "";
                var done = function () {
                    setCopyMsg(t("copied", value.lines || 0, value.file || t("latestLog")));
                };
                var fallback = function () {
                    if (copyViaTextarea(text)) done();
                    else setCopyMsg(t("copyFail") + t("clipboardDenied"));
                };
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    navigator.clipboard.writeText(text).then(done).catch(fallback);
                } else {
                    fallback();
                }
            }).catch(function (e) {
                setCopyMsg(t("copyFail") + (e || t("logReadFail")));
            });
        }

        // 配置导出/导入反馈：同时写模块旗，面板被文件选择器卸载重挂后由新实例带回显示
        function pushConfigMsg(text) {
            liveConfigMsg = { text: text, at: Date.now() };
            setConfigMsg(text);
        }

        // 配置导出（文件形式）：后端写 JSON 到下载目录，面板显示文件路径（免剪贴板/粘贴）。
        function exportConfig() {
            if (busy) return;
            liveConfigMsg = null;
            setConfigMsg(t("reading"));
            call("export_config_file", {}).then(function (value) {
                if (!value || value.ok === false || !value.path) {
                    setConfigMsg(t("configExportFail") + ((value && value.error) || t("noData")));
                    return;
                }
                setConfigMsg(t("configExported") + value.path);
            }).catch(function (e) {
                setConfigMsg(t("configExportFail") + (e || t("noData")));
            });
        }

        // 配置导入（文件形式）：先取导出目录作起始目录，Decky 文件选择器选 .json → 后端读文件校验/备份/导入。
        function importConfig() {
            if (busy) return;
            if (!serverApi || typeof serverApi.openFilePicker !== "function") {
                setConfigMsg(t("configImportFail") + t("noData"));
                return;
            }
            liveConfigMsg = null;
            setConfigMsg(t("reading"));
            call("config_export_dir", {}).then(function (dirVal) {
                var startDir = (dirVal && dirVal.dir) || "";
                return Promise.resolve(serverApi.openFilePicker(startDir, true)).then(function (res) {
                    if (!res || !res.path) { setConfigMsg(""); return null; }  // 取消选择
                    if (busy) return null;
                    setBusy(true);
                    return call("import_config_file", { path: res.path }).then(function (value) {
                        setBusy(false);
                        if (value && value.ok !== false) {
                            pushConfigMsg(t("configImported") + (value.backup ? " (" + value.backup + ")" : ""));
                            startSettle();  // 拉一次权威 state，确保面板与后端一致
                        } else {
                            pushConfigMsg(t("configImportFail") + ((value && value.error) || t("callFailed", "import_config_file")));
                        }
                    }).catch(function (e) {
                        setBusy(false);
                        pushConfigMsg(t("configImportFail") + (e || ""));
                    });
                });
            }).catch(function (e) {
                setConfigMsg(t("configImportFail") + (e || ""));
            });
        }

        function toggleFavorite(family) {
            if (!family) return;
            if (busy) return; // 其它批量动作进行中不响应收藏切换,与上方各动作一致
            call("toggle_favorite", { family: family }).then(function () {
                startSettle();
            });
        }

        // 全部折叠是默认态：collapsed[id] 只有显式 false 才算展开
        function toggleSection(id) {
            setCollapsed(function (prev) {
                var next = {};
                for (var k in prev) { if (Object.prototype.hasOwnProperty.call(prev, k)) next[k] = prev[k]; }
                next[id] = prev[id] === false;
                return next;
            });
        }

        // 只 focus 不滚屏：标题行位于当前视口附近，focus 可见元素不触发滚动。
        // opts.force=true：主动移焦（切语言筛选），无视当前焦点直接落标题；
        // 默认（兜底补焦）：若此刻用户已把焦点挪到插件内其它元素，则放弃抢占——
        // 否则延迟补焦会在用户紧接着按 ↓ 浏览列表时把焦点拽回分类标题，
        // 实测表现为「往下按的时候焦点有时跳回分类」。
        function focusDomNode(node, opts) {
            if (!node) return;
            if (!(opts && opts.force)) {
                var act = typeof document !== "undefined" ? document.activeElement : null;
                if (act && act !== document.body && rootRef.current &&
                    rootRef.current.contains(act) && act !== node) return;
            }
            if (typeof node.focus === "function") node.focus();
        }

        // 重试几次是因为收起分区后 Steam 重新渲染 + 滚动容器归位需要一两帧。
        // force=true 传给 focusDomNode：主动移焦场景（如打开确认键菜单）无视守卫。
        function focusLater(getNode, force) {
            var delays = [0, 120, 320];
            for (var i = 0; i < delays.length; i++) {
                (function (delay) {
                    setTimeout(function () {
                        focusDomNode(getNode(), force ? { force: true } : undefined);
                    }, delay);
                })(delays[i]);
            }
        }

        // 收起后把焦点送回标题：ref 可能不被 Focusable 转发，所以再按 id 兜底查 DOM
        function focusHeader(id) {
            focusLater(function () {
                var node = headerRefs.current[id];
                if (!node && typeof document !== "undefined") {
                    node = document.getElementById("fp-sec-" + id);
                }
                return node;
            });
        }

        // 在分区内就地收起：焦点回到该分区标题，避免焦点丢失或跳到别处
        function collapseSection(id) {
            setCollapsed(function (prev) {
                var next = {};
                for (var k in prev) { if (Object.prototype.hasOwnProperty.call(prev, k)) next[k] = prev[k]; }
                next[id] = true;
                return next;
            });
            focusHeader(id);
        }

        // 切换语言筛选后把焦点移到本分区标题（立即一次，无延迟重试）：
        // 之前走 focusLater 的 120/320ms 补焦，会在用户切完筛选紧接着按 ↓ 时
        // 把焦点抢回标题行（「往下按跳回分类」的根因）。标题行此刻必然存在，
        // 一次 focus 即可，无需兜底重试。
        function focusHeaderNow(id) {
            var node = headerRefs.current[id];
            if (!node && typeof document !== "undefined") {
                node = document.getElementById("fp-sec-" + id);
            }
            focusDomNode(node, { force: true });
        }

        var current = state ? state.family : null;
        var favorites = state && Array.isArray(state.favorites) ? state.favorites : [];
        var history = state && Array.isArray(state.history) ? state.history : [];

        // 方案 D：剔字失败回退原始 face 时给可见警告（绝不静默）
        var stripFallback = !!(state && state.strip && state.strip.fallback);

        // 字体列表排序（固定为「最新安装」，无切换）：
        // 不再区分系统/非系统字体，全部统一按安装时间新→旧排：install_mtime 实为 ctime
        // （inode 变更时间，即字体文件实际落盘时间，单位秒），取该族所有 face 里最早落盘的那个；
        // 同一时间按族名字母序。Array.sort 稳定，相等元素保持原顺序。
        var sortedFonts = useMemo(function () {
            var list = Array.isArray(fonts) ? fonts.slice() : [];
            list.sort(function (a, b) {
                var ta = (a && a.install_mtime) || 0;
                var tb = (b && b.install_mtime) || 0;
                if (ta !== tb) return tb - ta;
                var na = String((a && a.family) || "").toLowerCase();
                var nb = String((b && b.family) || "").toLowerCase();
                return na < nb ? -1 : na > nb ? 1 : 0;
            });
            return list;
        }, [fonts]);

        var searchMode = query.trim().length > 0;

        var filtered = useMemo(function () {
            var q = query.trim().toLowerCase();
            var full = Array.isArray(sortedFonts) ? sortedFonts : [];
            var list = [];
            for (var i = 0; i < full.length; i++) {
                var font = full[i];
                if (!font || typeof font.family !== "string") continue;
                if (!q) {
                    list.push({ font: font, alias: null });
                    continue;
                }
                if (font.family.toLowerCase().indexOf(q) !== -1) {
                    list.push({ font: font, alias: null });
                    continue;
                }
                // 主名没命中时再匹配别名（如 "Fira Sans Light"、"文泉驛正黑"）
                var hit = aliasHit(font, q);
                if (hit !== null) list.push({ font: font, alias: hit });
            }
            return { total: list.length, items: list };
        }, [sortedFonts, query]);

        var categories = useMemo(function () {
            var full = Array.isArray(sortedFonts) ? sortedFonts : [];
            var byName = {};
            for (var i = 0; i < full.length; i++) byName[full[i].family] = full[i];

            var fav = [];
            for (var f = 0; f < favorites.length; f++) {
                if (byName[favorites[f]]) fav.push(byName[favorites[f]]);
            }

            // 历史字体：后端按最近使用时间排好序（最新在前），这里只做映射；
            // 已卸载的字体跳过（byName 里没有就不进 hist）
            var hist = [];
            for (var hi = 0; hi < history.length; hi++) {
                if (byName[history[hi]]) hist.push(byName[history[hi]]);
            }

            // 四个基础分类只按字形风格判定（Mono → Serif → Sans → 其他），四类互斥；
            // CJK 字体不再从基础类里剔除，语言归属完全交给语言胶囊处理
            var kinds = ["serif", "sans", "mono", "other"];
            var buckets = {};
            for (var k = 0; k < kinds.length; k++) buckets[kinds[k]] = [];
            for (var j = 0; j < full.length; j++) {
                var font = full[j];
                var monofl = isMono(font);
                var isSerifFont = isSerif(font);
                var kind = monofl ? "mono" : isSerifFont ? "serif" : isSans(font) ? "sans" : "other";
                buckets[kind].push(font);
            }

            var BASE_NAME = { serif: t("cat.serif"), sans: t("cat.sans"), mono: t("cat.mono"), other: t("cat.other") };
            var BASE_NOTE = {
                serif: t("note.serif"),
                sans: t("note.sans"),
                mono: t("note.mono"),
                other: t("note.other"),
            };
            var cats = [
                { id: "all", name: t("cat.all"), items: full, kind: "all", note: null },
                {
                    id: "fav", name: t("cat.fav"), items: fav, kind: "fav",
                    // 空态文案去掉，无论 0 款还是有收藏都固定显示这句操作提示
                    note: t("note.fav"),
                },
                {
                    id: "history", name: t("cat.history"), items: hist, kind: "history",
                    note: hist.length > 0 ? t("note.history") : t("history.empty"),
                },
            ];
            for (var c = 0; c < kinds.length; c++) {
                cats.push({
                    id: kinds[c],
                    name: BASE_NAME[kinds[c]],
                    items: buckets[kinds[c]],
                    kind: kinds[c],
                    note: BASE_NOTE[kinds[c]],
                });
            }

            // 四个基础分类与「全部」带语言胶囊；收藏与历史不带（胶囊条件天然跳过这两个 id）。
            // 计数跟分类一起算好并缓存，点胶囊时只做渲染期过滤，不重跑分类
            for (var p = 0; p < cats.length; p++) {
                var pillCat = cats[p];
                if (pillCat.id !== "serif" && pillCat.id !== "sans" && pillCat.id !== "mono" &&
                    pillCat.id !== "other" && pillCat.id !== "all") continue;
                var langCounts = { latin: 0, zh: 0, ja: 0, ko: 0 };
                for (var q = 0; q < pillCat.items.length; q++) langCounts[primaryLang(pillCat.items[q])] += 1;
                pillCat.langCounts = langCounts;
            }

            // 0 款的分类整块隐藏（标题也不渲染）；历史、收藏夹与「全部字体」永远保留
            return cats.filter(function (cat) {
                return cat.id === "fav" || cat.id === "history" || cat.id === "all" || cat.items.length > 0;
            });
        }, [sortedFonts, favorites, history]);

        // 该分区是否真的有可切的胶囊：收藏没有 langCounts，搜索行没有 sectionId，
        // 折叠态不渲染胶囊行，这几种情况都要把左右键交还 Steam
        function hasLangPills(sectionId) {
            if (!sectionId || collapsed[sectionId] !== false) return false;
            for (var i = 0; i < categories.length; i++) {
                if (categories[i].id === sectionId) return !!categories[i].langCounts;
            }
            return false;
        }

        // 只在整体性故障时出现的单行提示；某一路未注入已由卡内摘要行表达，不再重复
        // 常驻红字优先取动作失败文本；state.error 仅作后端已有错误的兜底。
        var problemText = lastError || (state && state.error ? String(state.error) : null);

        // 注入历史摘要：只读后端记录的「最近一次注入」结果，不做任何实时检测。
        // injecting = 本实例闭包路径(v3);liveBusy = 模块信标镜像(v3.1,菜单流死闭包
        // 写不活旧实例 setInjecting,由 300ms 轮询点亮)。两通道并存,任一为真即「注入中…」
        var summary = (function () {
            if (injecting || liveBusy) return { text: t("injectPending"), color: "#f0c674" }; // 黄色：注入中(用户 2026-11-28 裁定)
            if (!state) return null;
            var level = state.inject_level || "none";
            var stamp = state.inject_text || "";
            if (level === "done") return { text: t("injectDone", stamp), color: "#8ab4f8" };
            if (level === "healed") return { text: t("injectHealed", stamp), color: "#8fd4a8" };
            if (level === "failed") return { text: t("injectFailed"), color: "#ff9b90" };
            return { text: t("injectNone"), color: "rgba(255,255,255,0.55)" };
        })();

        // 自动补注入（UI 模式变化触发的窗口注入）单独记账，只有后端有记录时才显示第二行；
        // 主行已是 healed（补注即最近生效注入）时不重复显示
        var healSummary = (state && state.heal_text && state.inject_level !== "healed")
            ? { text: t("injectHeal", state.heal_text) }
            : null;

        // 「当前字体」卡片：标题 / 槽位摘要 / 三行状态 / 刷新图标合并为一个可聚焦容器，
        // 不再折叠、所有信息常显；确认键 / 点击 = 重新注入当前字体
        var currentSection = h(deckyFrontendLib.PanelSection, { title: undefined },
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-current:card" },
                h(deckyFrontendLib.Focusable, {
                    id: "fp-targets-reapply",
                    tabIndex: 0,
                    className: "fp-flat",
                    focusClassName: "fp-row-focus",
                    onActivate: reapplyFont,
                    onClick: reapplyFont,
                    onOKActionDescription: t("reapply"),
                    style: {
                        display: "flex",
                        alignItems: "center",
                        boxSizing: "border-box",
                        width: "100%",
                        // 不加水平留白与底色：三行 PanelSectionRow 与原始版本逐字节相同，
                        // 这层 Focusable 只做透明的点击/聚焦命中区；上下 6px 给聚焦效果留出呼吸空间
                        padding: "6px 0",
                        borderRadius: "4px",
                        outline: "none",
                        cursor: current ? "pointer" : "default",
                        transition: "background 80ms linear",
                    },
                },
                    // 左侧纵向列：顶部行（标题 + 槽位摘要）+ 三行状态
                    h("div", {
                        style: {
                            flex: "1 1 auto",
                            minWidth: 0,
                            display: "flex",
                            flexDirection: "column",
                        },
                    },
                        h("div", {
                            style: {
                                display: "flex",
                                alignItems: "center",
                                gap: "8px",
                                padding: "0 12px",
                            },
                        },
                            // 左侧：字体名块（原右侧纵列整体挪入，左对齐；字号粗细不变）
                            h("div", {
                                className: "fp-current-name",
                                style: {
                                    flex: "1 1 auto",
                                    minWidth: 0,
                                    display: "flex",
                                    flexDirection: "column",
                                    alignItems: "flex-start",
                                    lineHeight: "1.25",
                                },
                            },
                                // 槽位区：splitOn 开启时显示「西文 / 中日韩」两行带前缀；
                                // 关闭时只渲染一行纯字体名（无前缀、无置灰）
                                splitOn ? h("span", {
                                    style: {
                                        maxWidth: "100%",
                                        whiteSpace: "nowrap",
                                        overflow: "hidden",
                                        textOverflow: "ellipsis",
                                        fontWeight: 400,
                                        fontSize: "12px",
                                    },
                                }, t("slotLatin") + t("colon") + (current || t("notSelected"))) : null,
                                splitOn ? h("span", {
                                    style: {
                                        maxWidth: "100%",
                                        whiteSpace: "nowrap",
                                        overflow: "hidden",
                                        textOverflow: "ellipsis",
                                        fontWeight: 400,
                                        fontSize: "12px",
                                        opacity: 0.72,
                                    },
                                }, t("slotCjk") + t("colon") + (state && state.family_cjk ? state.family_cjk : t("followSystem"))) : h("span", {
                                    style: {
                                        maxWidth: "100%",
                                        whiteSpace: "nowrap",
                                        overflow: "hidden",
                                        textOverflow: "ellipsis",
                                        fontWeight: 400,
                                        fontSize: "12px",
                                    },
                                }, current || t("notSelected"))
                            ),
                        ),
                        // 状态块：三行状态与摘要纵列横向排列，摘要与三行垂直居中
                        h("div", { style: { display: "flex", alignItems: "center", justifyContent: "flex-start", padding: "0 12px" } },
                            // 摘要纵列：居中显示自动/手动注入的提示
                            h("div", {
                                style: {
                                    flex: "0 1 auto",
                                    minWidth: 0,
                                    display: "flex",
                                    flexDirection: "column",
                                    alignItems: "flex-start",
                                    textAlign: "left",
                                    lineHeight: "1.4",
                                },
                            },
                                summary
                                    ? h("span", {
                                        className: "fp-current-summary",
                                        style: {
                                            maxWidth: "100%",
                                            // 不截断：目标多 / 名字长时整体换行，卡片高度自适应
                                            whiteSpace: "normal",
                                            overflow: "visible",
                                            wordBreak: "break-word",
                                            textAlign: "left",
                                            fontSize: "11px",
                                            lineHeight: "1.4",
                                            fontWeight: 600,
                                            color: summary.color,
                                        },
                                    }, summary.text)
                                    : null,
                                healSummary
                                    ? h("span", {
                                        className: "fp-current-heal",
                                        style: {
                                            maxWidth: "100%",
                                            whiteSpace: "normal",
                                            overflow: "visible",
                                            wordBreak: "break-word",
                                            textAlign: "left",
                                            fontSize: "11px",
                                            lineHeight: "1.4",
                                            fontWeight: 400,
                                            color: "rgba(255,255,255,0.55)",
                                        },
                                    }, healSummary.text)
                                    : null
                            )
                        )
                    ),
                            // 刷新图标：卡片右侧，相对整张卡片垂直居中，放大到 26px
                            h("span", {
                                title: t("reapply"),
                                style: {
                                    flexShrink: 0,
                                    display: "inline-flex",
                                    alignItems: "center",
                                    marginLeft: "8px",
                                    // 距右缘留出空隙，避免图标贴边被裁
                                    marginRight: "14px",
                                    opacity: 0.8,
                                },
                            },
                                h("svg", {
                                    viewBox: "0 0 24 24", width: "26", height: "26",
                                    fill: "#c3c8cf", "aria-hidden": true,
                                },
                                    h("path", { d: "M17.65 6.35A7.958 7.958 0 0 0 12 4c-4.42 0-7.99 3.58-7.99 8s3.57 8 7.99 8c3.73 0 6.84-2.55 7.73-6h-2.08A5.99 5.99 0 0 1 12 18c-3.31 0-6-2.69-6-6s2.69-6 6-6c1.66 0 3.14.69 4.22 1.78L13 11h7V4l-2.35 2.35z" }))
                            )
                )
            ),
            // 异常提示不属于可折叠内容：任何折叠状态下都常显
            problemText
                ? h(deckyFrontendLib.PanelSectionRow, { key: "fp-current:problem" },
                    h("div", {
                        style: {
                            color: "#ff9b90",
                            fontSize: "12px",
                            fontWeight: 600,
                            // 长错误信息完整换行显示，不截断、不溢出
                            whiteSpace: "normal",
                            overflowWrap: "anywhere",
                            wordBreak: "break-word",
                            lineHeight: "1.45",
                        },
                    }, problemText))
                : null,
            // 方案 D 剔字失败回退：可见警告，绝不静默
            stripFallback
                ? h(deckyFrontendLib.PanelSectionRow, { key: "fp-current:strip" },
                    h("div", {
                        style: {
                            color: "#ff9b90",
                            fontSize: "11px",
                            whiteSpace: "normal",
                            overflowWrap: "anywhere",
                            wordBreak: "break-word",
                            lineHeight: "1.45",
                        },
                    }, t("stripWarn")))
                : null,
            message && message !== problemText
                ? h(deckyFrontendLib.PanelSectionRow, null,
                    h("div", { style: { color: "#ff8a80", whiteSpace: "normal", overflowWrap: "anywhere", wordBreak: "break-word" } }, message))
                : null
        );

        // 字体行：渲染逻辑已提到模块层 FontRow（React.memo 化），此处只组 props。
        // key 移到 FontRow 元素上；isFav/inUse 在父级算好传原始值，让比较器保持浅比较。
        function fontRow(font, alias, sectionId) {
            return h(FontRow, {
                key: font.family,
                font: font,
                alias: alias,
                sectionId: sectionId,
                busy: busy,
                isFav: favorites.indexOf(font.family) !== -1,
                // 一款字体可同时命中两个槽位（西文 + 中日韩），v1 合并显示一个「使用中」
                inUse: font.family === current || !!(state && state.family_cjk === font.family),
                previewLevel: previewLevel,
                synthNone: synthNone,
                noGlyph: !!(noGlyphState && noGlyphState[font.family]),
                api: rowApiRef,
            });
        }

        // 焦点视觉由 DOM 类驱动：Focusable 聚焦时由 Steam 加上 focusClassName，
        // 样式写在注入的 <style> 里，不用 React 状态判断（避免 blur 丢失导致状态卡住）
        function sectionHeader(cat, count) {
            var isCollapsed = collapsed[cat.id] !== false;
            var total = typeof count === "number" ? count : cat.items.length;
            // 只在用户显式点过语言胶囊时才在标题右侧显示筛选名；
            // pickedLang 有默认值（未选也算西文），不能直接用，否则永远带筛选名
            var picked = (cat.langCounts && langPick[cat.id]) ? langPick[cat.id] : "";
            return h(deckyFrontendLib.PanelSectionRow, { key: cat.id + ":header" },
                h(deckyFrontendLib.Focusable, {
                    id: "fp-sec-" + cat.id,
                    tabIndex: 0,
                    className: "fp-sec",
                    focusClassName: "fp-row-focus",
                    ref: function (el) { headerRefs.current[cat.id] = el; },
                    onActivate: function () { toggleSection(cat.id); },
                    onClick: function () { toggleSection(cat.id); },
                    onButtonDown: function (evt) {
                        var btn = buttonOf(evt);
                        // 左右键切换本分类的语言：只在展开态且本行确实有胶囊时才接管，
                        // 其余情况返回 false 且不 stopPropagation，把方向键交还 Steam 的焦点导航
                        if (!cat.langCounts || isCollapsed) return false;
                        if (btn !== BTN_LEFT && btn !== BTN_RIGHT) return false;
                        cycleLang(cat.id, btn === BTN_RIGHT ? 1 : -1);
                        evt.stopPropagation();
                        return true;
                    },
                    onOKActionDescription: isCollapsed ? t("expand") : t("collapse"),
                    style: {
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: "8px",
                        padding: "10px 12px",
                        borderRadius: "4px",
                        outline: "none",
                        fontSize: "14px",
                        fontWeight: 600,
                        transition: "background 80ms linear",
                    },
                },
                    h("span", null,
                        // 箭头必须是纯文字字形：▶/▼ 会命中 Noto Color Emoji 被画成"带底色的 emoji"，
                        // 换成没有 emoji 变体的 ▸/▾，并把方块相关的样式键全部压掉
                        h("span", {
                            className: "fp-arrow",
                            style: {
                                display: "inline-block",
                                width: "1em",
                                minWidth: 0,
                                minHeight: 0,
                                textAlign: "center",
                                flexShrink: 0,
                                padding: 0,
                                margin: 0,
                                background: "transparent",
                                border: 0,
                                boxShadow: "none",
                                borderRadius: 0,
                                fontVariantEmoji: "text",
                            },
                        }, isCollapsed ? "▸" : "▾"),
                        h("span", { style: { marginLeft: "6px" } }, cat.name)
                    ),
                    h("span", {
                        className: "fp-count",
                        style: {
                            fontSize: "12px",
                            fontWeight: 400,
                            textAlign: "right",
                            lineHeight: 1.35,
                        },
                    }, (picked ? t("lang." + picked) + " · " : "") + total + t("fontsCount"))
                )
            );
        }

        // 原生 gpfocus 落不到自绘的标题 div 上，所以焦点视觉仍由 DOM 类驱动：
        // 基础态负责未聚焦，.fp-row-focus（Steam 加的类）与 :focus 兜底负责聚焦态
        var focusCss =
            ".fp-sec{background:rgba(255,255,255,0.06)!important;" +
            "border-left:3px solid transparent!important;color:#c3c8cf!important;" +
            "box-shadow:none!important;}" +
            // 状态卡变体：无常驻底色，聚焦时才出现反馈
            ".fp-flat{background:transparent!important;" +
            "border-left:3px solid transparent!important;color:#c3c8cf!important;" +
            "box-shadow:none!important;}" +
            ".fp-sec .fp-arrow{color:rgba(255,255,255,0.55)!important;background:transparent!important;" +
            "border:0!important;box-shadow:none!important;}" +
            ".fp-sec .fp-count{color:rgba(255,255,255,0.55)!important;}" +
            ".fp-sec.fp-row-focus,.fp-sec:focus," +
            ".fp-flat.fp-row-focus,.fp-flat:focus{" +
            "background:rgba(255,255,255,0.16)!important;" +
            "border-left:3px solid #66c0f4!important;" +
            "box-shadow:inset 0 0 0 1px #66c0f4!important;" +
            "color:#ffffff!important;}" +
            ".fp-sec.fp-row-focus .fp-arrow,.fp-sec:focus .fp-arrow{color:#ffffff!important;}" +
            ".fp-sec.fp-row-focus .fp-count,.fp-sec:focus .fp-count{color:#e6f3fb!important;}" +
            // 语言胶囊行：四等分、窄屏不换行；分隔线若由伪元素画出来，只在本行内压掉
            ".fp-lang-row:before,.fp-lang-row:after," +
            ".fp-lang-row>:first-child:before,.fp-lang-row>:first-child:after{" +
            "content:none!important;display:none!important;height:0!important;" +
            "border:0!important;background:transparent!important;box-shadow:none!important;}" +
            // 胶囊行整体下移 10px，和分类标题拉开距离
            ".fp-lang-bar{display:flex;flex-wrap:nowrap;gap:6px;width:100%;min-width:0;margin-top:10px;}" +
            // 竖排两行：标签在上、计数在下；不再用省略号截断
            ".fp-lang-pill{flex:1 1 0;min-width:0;box-sizing:border-box;min-height:36px;" +
            "padding:3px 4px;border-radius:13px;background:rgba(255,255,255,0.07);" +
            "color:rgba(255,255,255,0.62);font-size:11px;font-weight:500;text-align:center;" +
            "display:flex;flex-direction:column;align-items:center;justify-content:center;gap:1px;" +
            "cursor:pointer;user-select:none;transition:background 80ms linear,color 80ms linear;}" +
            ".fp-lang-pill .fp-lang-label{display:block;white-space:nowrap;font-size:11px;line-height:14px;}" +
            ".fp-lang-pill .fp-lang-count{display:block;white-space:nowrap;font-size:10px;line-height:12px;" +
            "font-weight:500;opacity:0.7;font-variant-numeric:tabular-nums;}" +
            ".fp-lang-pill:hover{background:rgba(255,255,255,0.12);color:rgba(255,255,255,0.82);}" +
            // 选中态只借用面板现有的中性高亮
            ".fp-lang-pill.fp-lang-on,.fp-lang-pill.fp-lang-on:hover{" +
            "background:rgba(255,255,255,0.22)!important;color:#ffffff!important;font-weight:600;}" +
            ".fp-lang-pill.fp-lang-on .fp-lang-count{opacity:0.95;font-weight:600;}" +
            // 档位 2：族名粗体样张 + 西文 + 中日韩（网页同款三行）
            // 关键：选择器 html body .fp-prev 特异性 (0,1,2) 高于后端 html body * (0,0,2)，
            // 同为 !important 时本规则胜出，不依赖注入先后顺序。
            ".fp-frow{width:100%;text-align:left!important;}" +
            ".fp-fname{font-size:13px!important;font-weight:600!important;color:#ffffff!important;" +
            "line-height:1.35!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important;}" +
            // 视觉层级：统一左对齐轴 + 字体名做主角。字体名放大到 16px 纯白、
            // 样张退到 15px 灰（见下），让「哪个是名字 / 哪个是预览」一眼可分。
            // 只作用于字体列表行的字体名；档位标签已由原生 SliderField 渲染，不走这里。
            // 字体名自动换行：覆盖基线 nowrap/省略号，长名可折行（样张仍保持单行省略）。
            "html body .fp-font-row .fp-fname{font-size:16px!important;letter-spacing:0.3px!important;text-align:left!important;" +
            "white-space:normal!important;overflow:visible!important;text-overflow:clip!important;overflow-wrap:anywhere!important;}" +
            // 字体名行统一 600 且禁用合成：与网页字体库 .fam-name 保持一致；
            // 600 来自上面的 .fp-fname 基线与 ButtonItem 继承，这里不再额外覆盖。
            // 名字渲染自身字体：@font-face（极小子集）按需注入后逐字符生效；缺字形
            // 字符回退后面的 UI 默认字体链（= 继承链，实测 Motiva Sans…），观感与
            // 旧版一致，无豆腐。注意 fallback 不能写 inherit——CSS-wide 关键字混进
            // 族名列表会让整条声明在计算值阶段作废（首个实现踩坑：名字不换字体）。
            // 特异性 (0,1,2) 高于后端注入的 html body * (0,0,2)，与 .fp-prev 同策略。
            "html body .fp-nm{font-family:var(--fp-family),Motiva Sans,Arial,Helvetica,sans-serif!important;}" +
            "html body .fp-prev{" +
            "font-family:var(--fp-family)!important;font-size:15px!important;line-height:1.4!important;" +
            "color:rgba(195,200,207,0.72)!important;white-space:nowrap!important;overflow:hidden!important;" +
            "text-overflow:ellipsis!important;}" +
            "html body .fp-prev-lat{margin-top:7px!important;}" +
            "html body .fp-prev-cjk{margin-top:2px!important;}" +
            // 聚焦态配色（方案 A）：不再迁就 ButtonItem 的白底去写深色字，而是直接把白底
            // 压成深灰蓝半透明高亮 + #66c0f4 蓝框，与分区标题行 .fp-sec/.fp-flat 的聚焦
            // 样式（见 1649-1654 行）完全统一；字恢复默认浅色，在深底上清晰可读、不再刺眼。
            //
            // 【为什么直接选中 gpfocus 按钮自身，且为什么一定命中的是那一个按钮】
            // DFL 源码 ButtonItem.ts：ButtonItem 从 Steam CommonUIModule 取出，其
            // ItemProps（Item.ts）带 highlightOnFocus——聚焦时由 Steam 给该按钮元素加
            // .gpfocus 类并画高亮白底（即 Gaming Mode 的 "hover"；社区实证如 decky-nexus
            // 注释 "gpfocus is Steam's gamepad-focus class"，同平台通用压法就是
            // .xxx.gpfocus{background:...!important}）。所以白底是 gpfocus 按钮【自身】的
            // background，必须压它本身，而不是改后代文字颜色。
            // ButtonItem 不接受 focusClassName、不转发 onFocus/onBlur（只有 Focusable 支持），
            // 且按钮是 .fp-font-row 的【祖先】而非自身/后代 → 旧的
            // :focus-within 写法永不命中，已废弃；上一版仅把字改深色是"看得见但刺眼"，
            // 真正的问题是这块白底本身。
            // :has(.fp-font-row) 只命中含对应行的那一个按钮，
            // 不波及列表其它行或其它控件；Steam CEF 支持 :has（项目早有 :has 先例）。
            // 两个档位滑块已改用原生 SliderField，自带 Steam 聚焦态与高亮，
            // 不再需要本规则压白底，故移除旧自绘档位滑块的匹配分支。
            "html body .gpfocus:has(.fp-font-row){" +
            "background:rgba(255,255,255,0.16)!important;" +
            "border-left:3px solid #66c0f4!important;" +
            "box-shadow:inset 0 0 0 1px #66c0f4!important;" +
            "color:#ffffff!important;}" +
            // 兜底：若某些 Steam 版本把高亮画在按钮伪元素上，一并透明化，确保白底彻底消失
            "html body .gpfocus:has(.fp-font-row):before," +
            "html body .gpfocus:has(.fp-font-row):after{" +
            "background:transparent!important;box-shadow:none!important;}" +
            // 方案 A：单行紧凑样张
            "html body .fp-prev-a{font-size:15px!important;margin-top:4px!important;}" +
            // C 方案展开块：默认隐藏（display:none 不触发字体加载），聚焦按钮时展开；
            // 用同一套 gpfocus 祖先机制（旧的 .fp-frow:focus-within 从未触发，已移除）。
            // 纯 CSS 驱动，不经过 React 状态，避免 blur 丢失导致展开状态卡住
            "html body .fp-ex{display:none!important;margin-top:6px!important;" +
            "border-top:1px solid rgba(255,255,255,0.06)!important;padding-top:7px!important;}" +
            "html body .gpfocus .fp-font-row .fp-ex{display:block!important;}" +
            "html body .fp-ex-line{font-family:var(--fp-family)!important;font-size:18px!important;" +
            "line-height:1.4!important;color:rgba(195,200,207,0.92)!important;white-space:nowrap!important;" +
            "overflow:hidden!important;text-overflow:ellipsis!important;}" +
            "html body .fp-ex-lat{font-size:16px!important;}" +
            // 预览相关行禁用合成粗体：与后端注入的 synthesis:none 对齐，无 Bold 字体的
            // 粗样张显示 400 = Steam 实际观感；有 Bold 字体由 700 @font-face 显示真粗，
            // 合成永不参与。注入前后预览零变化（"注入前假粗、注入后细"跳变彻底消失）。
            "html body .fp-fname,html body .fp-prev,html body .fp-ex-line{" +
            "font-synthesis-weight:none!important;}" +
            // 样张声明字重与网页端统一为 400：样张展示常规阅读观感，600 只是
            // ButtonItem 标签的继承值，并非设计意图；名字行 .fp-fname 仍保留 600。
            "html body .fp-prev,html body .fp-ex-line{font-weight:400!important;}" +
            "html body .fp-ex-label{display:inline-block;width:30px!important;" +
            "font-family:\"Fira Sans\",\"Noto Sans CJK SC\",sans-serif!important;" +
            "font-size:11px!important;font-weight:600!important;letter-spacing:0.5px!important;" +
            "color:rgba(138,180,248,0.95)!important;}" +
            // 描述行注脚化：ButtonItem layout=below 的 description 由 Steam Item 组件渲染在
            // 卡片体外、Field 内，原生样式悬在卡下显得游离。调成左缩进 18px（对齐卡片水平
            // 内边距）、12px、弱化灰，成为卡片注脚。
            "html body .gamepaddialog_Field:has(.fp-font-row) .gamepaddialog_FieldDescription{" +
            "margin:6px 0 0 18px!important;font-size:12px!important;" +
            "color:rgba(235,235,245,0.62)!important;}" +
            // 行间呼吸感：字体行上下各 6px。
            "html body .gamepaddialog_Field:has(.fp-font-row){" +
            "margin-top:6px!important;margin-bottom:6px!important;}";

        // 「加载更多」行：沿用标题行的样式与 focusClassName 聚焦方案，只负责加长列表
        function loadMoreRow(remaining, key, moreKey) {
            return h(deckyFrontendLib.PanelSectionRow, { key: key },
                h(deckyFrontendLib.Focusable, {
                    tabIndex: 0,
                    className: "fp-sec",
                    focusClassName: "fp-row-focus",
                    onActivate: function () { loadMore(moreKey); },
                    onClick: function () { loadMore(moreKey); },
                    onOKActionDescription: t("loadMore"),
                    style: {
                        display: "flex",
                        alignItems: "center",
                        padding: "10px 12px",
                        borderRadius: "4px",
                        outline: "none",
                        fontSize: "13px",
                        fontWeight: 600,
                        transition: "background 80ms linear",
                    },
                }, t("loadMoreRemaining", remaining))
            );
        }

        // 语言胶囊行：四个语言等宽小胶囊横向铺满，数量取分类时算好的计数。
        // 选中只影响本分区；再点已选中的胶囊保持选中（没有「取消筛选」这个空态）。
        // 计数超过 99 一律显示 99+，避免两位数以上把竖排胶囊撑破
        function fmtCount(n) {
            return n > 99 ? "99+" : String(n);
        }

        function langPill(cat, key, picked, count) {
            return h("div", {
                key: key,
                className: "fp-lang-pill" + (picked === key ? " fp-lang-on" : ""),
                role: "button",
                "aria-pressed": picked === key ? "true" : "false",
                onClick: function () { applyLangPick(cat.id, key); },
            },
                h("span", { className: "fp-lang-label" }, t("lang." + key)),
                h("span", { className: "fp-lang-count" }, fmtCount(count))
            );
        }

        function langRow(cat) {
            var picked = pickedLang(cat.id);
            var counts = cat.langCounts || {};
            var pills = [];
            for (var i = 0; i < LANG_KEYS.length; i++) {
                var key = LANG_KEYS[i];
                pills.push(langPill(cat, key, picked, counts[key] || 0));
            }
            return h(deckyFrontendLib.PanelSectionRow, { key: cat.id + ":lang", className: "fp-lang-row" },
                h("div", { className: "fp-lang-bar" }, pills));
        }

        function categoryRows(cat) {
            // 过滤放在渲染期：不进入 categories 的 useMemo 依赖，点胶囊不重算分类
            // 有胶囊的分区默认就是西文，没有「不筛选」的分支
            var picked = cat.langCounts ? pickedLang(cat.id) : "";
            var items = cat.items;
            if (picked) {
                items = [];
                for (var fi = 0; fi < cat.items.length; fi++) {
                    if (primaryLang(cat.items[fi]) === picked) items.push(cat.items[fi]);
                }
            }
            var rows = [sectionHeader(cat, items.length)];
            if (collapsed[cat.id] !== false) return rows;
            if (cat.note) rows.push(noteRow(cat.note, cat.id + ":note"));
            // 「全部字体」没有说明行，补一条纯布局间距把标题与第一条字体分开；
            // 不可聚焦、不参与键盘遍历
            if (cat.id === "all" && cat.items.length) rows.push(gapRow("cat:all:gap"));
            if (cat.langCounts) rows.push(langRow(cat));
            if (items.length) {
                var moreKey = "cat:" + cat.id;
                var limit = limitOf(moreKey);
                var shown = items.slice(0, limit);
                for (var i = 0; i < shown.length; i++) rows.push(fontRow(shown[i], null, cat.id));
                if (items.length > limit) {
                    rows.push(loadMoreRow(items.length - limit, cat.id + ":more", moreKey));
                }
            } else if (picked) {
                // 该语言在本分类下为 0：给一行灰字提示，而不是空白列表
                rows.push(noteRow(t("lang.empty", t("lang." + picked)), cat.id + ":lang-empty"));
            }
            return rows;
        }

        var searchRows = [];
        if (searchMode) {
            var searchLimit = limitOf("search");
            var searchShown = filtered.items.slice(0, searchLimit);
            for (var si = 0; si < searchShown.length; si++) {
                searchRows.push(fontRow(searchShown[si].font, searchShown[si].alias));
            }
            if (filtered.items.length > searchLimit) {
                searchRows.push(loadMoreRow(filtered.items.length - searchLimit, "search:more", "search"));
            }
            if (!filtered.items.length) {
                searchRows.push(noteRow(t("noResult"), "no-result"));
            }
        }

        var countText = searchMode
            ? t("totalFonts", filtered.total)
            : t("totalFonts", sortedFonts.length);

        // 不再渲染「选择字体」纯文本小标题：搜索框直接接在折叠行之后
        var pickerSection = h(deckyFrontendLib.PanelSection, { title: undefined },
            h(deckyFrontendLib.PanelSectionRow, null,
                h(deckyFrontendLib.TextField, {
                    label: t("searchFonts"),
                    value: query,
                    onChange: function (e) {
                        setQuery(e && e.target ? e.target.value : e);
                    },
                })
            ),
            h(deckyFrontendLib.PanelSectionRow, null,
                h("div", { style: { opacity: 0.6, fontSize: "12px" } },
                    countText + (searchMode ? t("clearSearchHint") : ""))
            ),
            searchMode ? searchRows : []
        );

        var categorySections = searchMode ? [] : categories.map(function (cat) {
            return h(deckyFrontendLib.PanelSection, { key: "cat:" + cat.id, title: undefined },
                categoryRows(cat));
        });

        // 收藏由字体行 X 负责、重新注入由字体行 A 负责；这里保留恢复默认
        var actionSection = h(deckyFrontendLib.PanelSection, null,
            h(deckyFrontendLib.PanelSectionRow, null,
                h(deckyFrontendLib.ButtonItem, {
                    layout: "below",
                    // 西文或中日韩任一槽有字体即可恢复；只有两槽都空时才禁用
                    disabled: busy || (!current && !(state && state.family_cjk)),
                    onClick: reset,
                }, t("restoreDefault"))
            )
        );

        // 高级分区三个开关统一用 Decky 原生 ToggleField：标题在左、开关在右，
        // 说明文字作为 description 挂在标题下方，行间分隔线由 PanelSectionRow 负责。
        // useToggleRail 让开关显示为 Steam 新 UI 的小胶囊滑块（非旧版 On/Off 分段按钮）。
        // 状态后缀（：已开启 / ：已关闭）不再写进标题，由开关本身表达。
        var advancedSection = h(deckyFrontendLib.PanelSection, { title: t("advanced") },
            cefInfo.error
                ? h(deckyFrontendLib.PanelSectionRow, { key: "fp-cef:error" },
                    h("div", { style: { color: "#ff9b90", fontSize: "10px", lineHeight: "1.5", whiteSpace: "normal", overflowWrap: "anywhere", wordBreak: "break-word" } }, t("cefNoPort"))
                )
                : null,
            !cefInfo.error
                ? h(deckyFrontendLib.PanelSectionRow, { key: "fp-cef:ok" },
                    h("div", { style: { opacity: 0.55, fontSize: "10px", lineHeight: "1.5" } },
                        t("cefPortInfo", cefInfo.port || "?", cefInfo.tabs == null ? "?" : cefInfo.tabs))
                )
                : null,
            // woff2 不可用提示：后端探测系统 Python 缺 brotli 时（payload.woff2_ok === false），
            // woff2 压缩步骤会失败并自动回退注入 ttf。信息行样式沿用 cefPortInfo 行，
            // 换行属性取自 cefNoPort 错误行（长文案在窄面板能折行）。
            state && state.woff2_ok === false
                ? h(deckyFrontendLib.PanelSectionRow, { key: "fp-woff2:fallback" },
                    h("div", { style: { opacity: 0.55, fontSize: "10px", lineHeight: "1.5", whiteSpace: "normal", overflowWrap: "anywhere", wordBreak: "break-word" } }, t("woff2Fallback"))
                )
                : null,
            // 预览缓存字节上限（MB）：原生数值滑块 1-30，默认 8，显示实际数值（非档位 notch 模式）。
            // 纯缓存设置，走 setCacheMb（本地 state 立即更新，拖动不回弹）。
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-cache:row" },
                h(deckyFrontendLib.SliderField, {
                    value: previewCacheMb, min: 1, max: 30, step: 1,
                    showValue: true, validValues: "steps", minimumDpadGranularity: 1,
                    label: t("previewCacheTitle"),
                    description: t("previewCacheNote"),
                    layout: "below",
                    onChange: function (v) { setCacheMb(v); },
                })
            ),
            // face 缓存上限（MB）：原生数值滑块 64-1024，默认 256，显示实际数值（非档位 notch 模式）。
            // 纯缓存设置，走 setFaceCacheMb（本地 state 立即更新，拖动不回弹）。
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-facecache:row" },
                h(deckyFrontendLib.SliderField, {
                    value: faceCacheMb, min: 64, max: 1024, step: 1,
                    showValue: true, validValues: "steps", minimumDpadGranularity: 1,
                    label: t("faceCacheMb"),
                    layout: "below",
                    onChange: function (v) { pushFaceCacheMb(v); },
                })
            ),
            // 清除字体缓存：紧贴 face 缓存上限下方单独一行，整行按钮（与刷新链接行同款布局）
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-facecache:clear" },
                h("div", { style: { width: "100%" } },
                    h(deckyFrontendLib.ButtonItem, {
                        layout: "below",
                        disabled: busy,
                        onClick: clearFontCache,
                    }, t("clearFontCache"))
                )
            ),
            cacheClearMsg
                ? h(deckyFrontendLib.PanelSectionRow, { key: "fp-facecache:clearmsg" },
                    h("div", {
                        style: cacheClearMsg === t("fontCacheClearFailed")
                            ? { color: "#ff9b90", fontSize: "11px", lineHeight: "1.6", padding: "2px 14px 4px" }
                            : { opacity: 0.55, fontSize: "11px", lineHeight: "1.6", padding: "2px 14px 4px" },
                    }, cacheClearMsg))
                : null,
            // 字体预览样张档位滑块：0 关闭 / 1 方案 A / 2 方案 B
            h(TierSliderRow, { key: "fp-preview:row", label: t("previewSamples"), level: previewLevel,
                setLevel: function (v) { setLevels({ preview_level: v }); },
                notches: [t("levelOff"), t("notchA"), t("notchB")] }),
            // 聚焦展开块常驻（聚焦时显示）；禁用假加粗独立于分槽主开关，无条件显示
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-split:synthrow" },
                h(deckyFrontendLib.ToggleField, {
                    label: t("subSynth"),
                    checked: synthNone,
                    disabled: busy,
                    useToggleRail: true,
                    onChange: toggleSynth,
                })
            ),
            // 全局斜体：只影响全局字体路径，槽规则用各槽自己的开关
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-split:italicrow" },
                h(deckyFrontendLib.ToggleField, {
                    label: t("subItalic"),
                    checked: italic,
                    disabled: busy,
                    useToggleRail: true,
                    onChange: toggleItalic,
                })
            ),
            // 分槽注入主开关：开启后西文 / 中日韩两槽位各自选字体，确认键按语言归属落槽
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-split:row" },
                h(deckyFrontendLib.ToggleField, {
                    label: t("splitMode"),
                    checked: splitOn,
                    disabled: busy,
                    useToggleRail: true,
                    onChange: toggleSplit,
                })
            ),
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-map:autoupdate" },
                h(deckyFrontendLib.ToggleField, {
                    label: t("autoUpdateMap"),
                    description: t("autoUpdateMapNote"),
                    checked: autoUpdateMap,
                    disabled: busy,
                    useToggleRail: true,
                    onChange: toggleAutoUpdateMap,
                })
            ),
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-map:refresh" },
                h("div", { style: { marginTop: "10px" } },
                    h(deckyFrontendLib.ButtonItem, {
                        layout: "below",
                        disabled: busy,
                        onClick: refreshMap,
                    }, t("refreshMap")))
            ),
            mapMsg
                ? h(deckyFrontendLib.PanelSectionRow, { key: "fp-map:msg" },
                    h("div", {
                        style: { opacity: 0.55, fontSize: "11px", lineHeight: "1.5", whiteSpace: "normal", overflowWrap: "anywhere", wordBreak: "break-word" },
                    }, mapMsg))
                : null,
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-cef:copy" },
                // 与上方说明行拉开 10px，固定值，不随反馈文字出现/消失变化
                h("div", { style: { marginTop: "10px" } },
                    h(deckyFrontendLib.ButtonItem, {
                        layout: "below",
                        onClick: copyLog,
                    }, t("copyLog"))
                )
            ),
            copyMsg
                ? h(deckyFrontendLib.PanelSectionRow, { key: "fp-cef:copymsg" },
                    h("div", {
                        style: copyMsg.indexOf(t("copyFail")) === 0
                            ? { color: "#ff9b90", fontSize: "11px", lineHeight: "1.5" }
                            : { opacity: 0.55, fontSize: "11px", lineHeight: "1.5" },
                    }, copyMsg)
                )
                : null,
            // 配置导出 / 导入（文件形式）：备份恢复入口，紧跟「复制日志」
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-config:export" },
                h("div", { style: { marginTop: "10px", width: "100%" } },
                    h("div", { style: { opacity: 0.6, fontSize: "10px", lineHeight: "1.5" } }, t("exportConfigTip")),
                    h(deckyFrontendLib.ButtonItem, {
                        layout: "below",
                        disabled: busy,
                        onClick: exportConfig,
                    }, t("exportConfig"))
                )
            ),
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-config:import" },
                h("div", { style: { marginTop: "6px", width: "100%" } },
                    h("div", { style: { opacity: 0.6, fontSize: "10px", lineHeight: "1.5" } }, t("importConfigTip")),
                    h(deckyFrontendLib.ButtonItem, {
                        layout: "below",
                        disabled: busy,
                        onClick: importConfig,
                    }, t("importConfig"))
                )
            ),
            configMsg
                ? h(deckyFrontendLib.PanelSectionRow, { key: "fp-config:msg" },
                    h("div", {
                        style: configMsg.indexOf(t("configImportFail")) === 0 ||
                               configMsg.indexOf(t("configExportFail")) === 0
                            ? { color: "#ff9b90", fontSize: "11px", lineHeight: "1.5" }
                            : { opacity: 0.55, fontSize: "11px", lineHeight: "1.5" },
                    }, configMsg)
                )
                : null
        );

        // 桌面编辑器分区：单行——本机编辑器地址（可聚焦，点击即复制）。
        // 仅本机访问（后端恒绑 127.0.0.1），地址取 payload 的 config_url；
        // 复制走剪贴板 API，不可用时退回隐藏 textarea + execCommand。
        var desktopUrl = (state && typeof state.config_url === "string") ? state.config_url : null;
        // 复制反馈独立于日志复制（copyMsg），只落在本区地址行下方
        var desktopCopyHook = useState("");
        var desktopCopyMsg = desktopCopyHook[0];
        var setDesktopCopyMsg = desktopCopyHook[1];

        function copyDesktopUrl() {
            if (!desktopUrl) return;
            var done = function () { setDesktopCopyMsg(t("copiedUrl")); };
            var fallback = function () {
                if (copyViaTextarea(desktopUrl)) done();
                else setDesktopCopyMsg(t("copyFail") + t("clipboardDenied"));
            };
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(desktopUrl).then(done).catch(fallback);
            } else {
                fallback();
            }
        }

        var desktopSection = h(deckyFrontendLib.PanelSection, { title: t("desktopTitle") },
            // 地址行：整行可聚焦（Tab 可达，Steam 焦点态沿用 .fp-flat/.fp-row-focus），
            // A 键/点击即复制完整地址；长 URL 在窄面板折行（与 cefPortInfo 行同款属性）。
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-desktop:url" },
                h(deckyFrontendLib.Focusable, {
                    tabIndex: 0,
                    className: "fp-flat",
                    focusClassName: "fp-row-focus",
                    onActivate: copyDesktopUrl,
                    onClick: copyDesktopUrl,
                    style: {
                        display: "block",
                        padding: "12px 14px",
                        borderRadius: "4px",
                        outline: "none",
                        cursor: desktopUrl ? "pointer" : "default",
                        transition: "background 80ms linear",
                    },
                },
                    h("div", {
                        style: desktopUrl
                            ? { color: "#66c0f4", fontSize: "12px", lineHeight: "1.7", textDecoration: "underline", whiteSpace: "normal", overflowWrap: "anywhere", wordBreak: "break-word" }
                            : { opacity: 0.55, fontSize: "10px", lineHeight: "1.7", whiteSpace: "normal", overflowWrap: "anywhere", wordBreak: "break-word" },
                    }, desktopUrl ? t("desktopUrl", desktopUrl) : t("editorUrlUnavailable"))
                )
            ),
            // 刷新行：自救入口（重掷 token 并落盘、重试固定端口、自动重注入修复字体地址）
            h(deckyFrontendLib.PanelSectionRow, { key: "fp-desktop:refresh" },
                h("div", { style: { width: "100%" } },
                    h(deckyFrontendLib.ButtonItem, {
                        layout: "below",
                        disabled: busy,
                        onClick: function () {
                            if (busy) return;
                            setBusy(true);
                            // 成功后回包经 call 内部 applyPayload，上方地址行随新 payload 刷新
                            call("refresh_desktop_config", {}).then(function () {
                                setBusy(false);
                            }).catch(function () { setBusy(false); });
                        },
                    }, t("refreshDesktop")),
                    h("div", { style: { opacity: 0.55, fontSize: "10px", lineHeight: "1.5", whiteSpace: "normal", overflowWrap: "anywhere", wordBreak: "break-word" } },
                        t("refreshDesktopNote"))
                )
            ),
            desktopCopyMsg
                ? h(deckyFrontendLib.PanelSectionRow, { key: "fp-desktop:copymsg" },
                    h("div", {
                        style: desktopCopyMsg.indexOf(t("copyFail")) === 0
                            ? { color: "#ff9b90", fontSize: "11px", lineHeight: "1.6", padding: "2px 14px 4px" }
                            : { opacity: 0.55, fontSize: "11px", lineHeight: "1.6", padding: "2px 14px 4px" },
                    }, desktopCopyMsg))
                : null
        );

        // 确认键菜单：标题 + 「应用西文 / 应用中文」两选项 + 取消提示。
        // 覆盖提示三态：不含 CJK 字形的字体「应用中文」标注「该字体不含中文字形」（不禁用）；
        // 自带 CJK 的字体「应用西文」按 CJK 槽位状态二选一——槽位已被某字体占用时标注
        // 「仅取其西文字形（自动剔除汉字）」；槽位为空时标注回填版「仅取西文字形；中文由完整版回填」。
        // B 键 / 点空白处关闭，不写任何配置
        function confirmMenu() {
            if (!menuFont) return null;
            var family = menuFont.family;
            var hasCjk = !!(menuFont.zh || menuFont.zh_extra || menuFont.ja || menuFont.ko);
            // 西文槽回填提示：CJK 槽为空时选自带 CJK 的字体做西文，中文位将由该字体
            // 完整版自动回填（_fallback_families 设计行为，曾被误解为 bug，本批明示）
            var cjkEmpty = !(state && state.family_cjk);
            var latinDesc = hasCjk ? (cjkEmpty ? t("descLatinBackfill") : t("descLatinStrip")) : undefined;
            var cjkDesc = hasCjk ? undefined : t("descCjkNone");
            var option = function (key, id, refSetter, label, desc, slot) {
                return h(deckyFrontendLib.Focusable, {
                    key: key,
                    id: id,
                    tabIndex: 0,
                    className: "fp-sec",
                    focusClassName: "fp-row-focus",
                    ref: refSetter,
                    onActivate: function () { setMenuFont(null); applyToSlot(slot, family); },
                    onClick: function () { setMenuFont(null); applyToSlot(slot, family); },
                    onOKActionDescription: label,
                    onButtonDown: function (evt) {
                        // B = 取消：关闭菜单且不写任何配置
                        if (buttonOf(evt) === BTN_B) {
                            setMenuFont(null);
                            evt.stopPropagation();
                            return true;
                        }
                        return false;
                    },
                    style: {
                        display: "block",
                        padding: "9px 12px",
                        borderRadius: "4px",
                        outline: "none",
                        fontSize: "13px",
                        lineHeight: "1.4",
                        transition: "background 80ms linear",
                    },
                },
                    h("div", null, label),
                    desc
                        // H2 修复：长文案（descLatinBackfill 等）默认 nowrap 会被面板裁切，
                        // 与 @2539 family 标题同款换行三件套；换行后选项纵向自然增长
                        ? h("div", { style: { opacity: 0.55, fontSize: "10px", marginTop: "2px", whiteSpace: "normal", overflowWrap: "anywhere", wordBreak: "break-word" } }, desc)
                        : null
                );
            };
            return h("div", {
                key: "fp-confirm-menu",
                onClick: function () { setMenuFont(null); },
                style: {
                    position: "fixed", left: 0, top: 0, right: 0, bottom: 0,
                    zIndex: 2147483647, background: "rgba(0,0,0,0.55)",
                },
            },
                h("div", {
                    style: {
                        // 定位：左锚定 left 44px；宽度自适应内容，上限 calc(100% - 60px) 防右缘溢出
                        // 几何依据：100% 相对全屏 fixed 覆盖层＝视口宽（旧 92% 同基准），左锚 44px 后 92% 上限在窄视口（QAM）右缘必然出屏、长文案换行断点落屏外（H3 截图实证）；视口宽-60px＝左锚 44px＋右缘留白 16px
                        position: "absolute", left: "44px", top: "38%",
                        transform: "translateY(-50%)",
                        maxWidth: "calc(100% - 60px)", boxSizing: "border-box",
                        background: "#1b2027", borderRadius: "8px", padding: "12px",
                        boxShadow: "0 8px 28px rgba(0,0,0,0.55)",
                    },
                },
                    h("div", {
                        title: family,
                        style: { fontSize: "13px", fontWeight: 600, marginBottom: "8px", whiteSpace: "normal", overflowWrap: "anywhere", wordBreak: "break-word" },
                    }, family),
                    option("latin", "fp-menu-latin", function (el) { menuLatinRef.current = el; },
                        t("menuLatin"), latinDesc, "latin"),
                    option("cjk", "fp-menu-cjk", function (el) { menuCjkRef.current = el; },
                        t("menuCjk"), cjkDesc, "cjk"),
                    h("div", {
                        style: { opacity: 0.5, fontSize: "10px", marginTop: "8px", textAlign: "center" },
                    }, t("menuCancel"))
                )
            );
        }

        // 分区注入生效中：顶部提示（槽 CSS 已生成且底座字体未压制槽）
        var slotNotice = state && state.region_mode && !state.base_active
            ? h(deckyFrontendLib.PanelSection, { key: "fp-slot-active" },
                h(deckyFrontendLib.PanelSectionRow, null,
                    h("div", {
                        style: { display: "flex", alignItems: "center", gap: "6px", color: "#66c0f4", fontSize: "12px", lineHeight: "1.5", fontWeight: "600" },
                    },
                        h("span", { style: { width: "7px", height: "7px", borderRadius: "50%", background: "#66c0f4", flex: "0 0 auto" } }),
                        t("slotActiveNotice")
                    )
                )
            )
            : null;
        var regionErrors = state && Array.isArray(state.region_errors) ? state.region_errors : [];
        var regionErrorNotice = regionErrors.length
            ? h(deckyFrontendLib.PanelSection, { key: "fp-region-errors" },
                h(deckyFrontendLib.PanelSectionRow, null,
                    h("div", {
                        style: { color: "#ffb347", fontSize: "12px", lineHeight: "1.5", whiteSpace: "normal", overflowWrap: "anywhere" },
                    }, "部分页面字体应用失败：" + regionErrors.join("；"))
                )
            )
            : null;

        return h("div", { ref: function (el) { rootRef.current = el; } },
            h("style", { key: "fp-focus-css" }, focusCss),
            h("style", { key: "fp-preview-font-css", ref: previewStyleRef }),
            slotNotice, regionErrorNotice, currentSection, pickerSection, categorySections, actionSection, advancedSection, desktopSection,
            confirmMenu());
    }

    function FontIcon() {
        return h("svg", {
            width: "1em",
            height: "1em",
            viewBox: "0 0 24 24",
            fill: "currentColor",
            "aria-hidden": "true",
        },
            h("path", { d: "M2.5 19 L8.6 5 h2.3 L17 19 h-2.5 l-1.5-3.7 H6.4 L4.9 19 Z M7.2 13.2 h5 L9.7 7.6 Z" }),
            h("path", { d: "M18.2 15.2 h2.3 V19 h-2.3 Z" })
        );
    }

    // 模块加载时通知后端一次：只记日志，不做注入（顶层调用，不放进 useEffect）
    try {
        if (window.DeckyBackend && window.DeckyBackend.call) {
            window.DeckyBackend
                .call("loader/call_legacy_plugin_method", "Font Picker", "on_ui_loaded", {})
                .catch(function () {});
        }
    } catch (e) { /* 加载阶段后端未就绪也不影响插件 */ }

    // ===== UI 模式事件：大屏(4) / 桌面(7) 切换时让后端开一次有界注入窗口 =====
    // 只在模块顶层订阅一次（本模块活在 SharedJSContext 里，不会因页面重建重新求值），
    // 没有任何定时器：窗口之外的等待全部由后端的一次性 sleep 承担。
    // RegisterForUIModeChanged 在注册时会立刻回调一次当前值，那一次必须丢掉。
    (function subscribeUiMode() {
        var MODE_GAMEPAD = 4;
        var MODE_DESKTOP = 7;
        var primed = false;
        var last = null;
        var subscribed = false;
        var tries = 0;

        function notify(value) {
            try {
                if (window.DeckyBackend && window.DeckyBackend.call) {
                    window.DeckyBackend
                        .call("loader/call_legacy_plugin_method", "Font Picker", "on_ui_mode_changed", { mode: value })
                        .catch(function () {});
                }
            } catch (e) { /* 后端未就绪时忽略 */ }
        }

        function onMode(mode) {
            var value = Number(mode);
            if (!primed) {
                // 注册时的首次回调就是当前模式，不是变化；但如果当前已经在大屏模式，
                // 仍要通知后端开一次有界补注窗口：冷开机 / 从桌面切回大屏时前端模块
                // 会重新求值，页面样式可能已随重建丢失，不能把这唯一一次回调吞掉
                // （后端窗口先验活，样式仍在则不会重复注入）。
                primed = true;
                last = value;
                if (value === MODE_GAMEPAD) notify(value);
                return;
            }
            if (value !== MODE_GAMEPAD && value !== MODE_DESKTOP) return;
            if (value === last) return;
            last = value;
            notify(value);
        }

        function subscribe() {
            if (subscribed) return;
            try {
                var UI = window.SteamClient && window.SteamClient.UI;
                if (!UI || !UI.RegisterForUIModeChanged) {
                    // 冷开机早期 SteamClient.UI 可能还没就绪：短暂重试，不要一次失败就永久放弃
                    if (tries++ < 60) setTimeout(subscribe, 500);
                    return;
                }
                UI.RegisterForUIModeChanged(onMode);
                subscribed = true;
            } catch (e) {
                if (tries++ < 60) setTimeout(subscribe, 500);
            }
        }
        subscribe();
    })();

    var index = deckyFrontendLib.definePlugin(function (serverApi) {
        return {
            title: t("pluginTitle"),
            titleView: h("div", { className: deckyFrontendLib.staticClasses.Title }, t("pluginTitle")),
            content: h(ErrorBoundary, null, h(FontPickerContent, { serverApi: serverApi })),
            icon: h(FontIcon, null),
        };
    });

    return index;
})(DFL, SP_REACT);
