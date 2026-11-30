# DeckyFontPicker 轻量版（无 fontTools）使用建议

*（插件版本：v1.4.32）*

---

## 📌 版本说明

| 对比项 | 完整版（当前） | 轻量版（本说明） |
|---|---|---|
| 包体积 | **918 KB** | **107 KB**（省 88%） |
| fontTools | ✅ 内置 4.68.0 | ❌ 无，需用户自装 |
| brotli（woff2） | ❌ 无（可选自装） | ❌ 无（可选自装） |
| 功能差异 | 零（只要 fontTools 装对） | 零（只要 fontTools 装对） |

轻量版把 fontTools 从包内移出，其余代码、逻辑、行为**和完整版完全一致**——前提是 fontTools 装好了。

---

## 🛠️ 第一步：安装 fontTools（**必须**）

fontTools 是处理 `.ttc/.otc` 集合字体、「按语言注入」分槽剔字的核心依赖，必须装。

### 按你的系统选择一种方式：

#### ✅ 【原版 SteamOS / 无包管理通用兜底】推荐所有 Steam Deck 原生用户

```bash
python3 -m pip install --user fontTools
```

**为什么选这个？**

- 无需 sudo，普通用户权限即可
- 装到 `~/.local/`，**SteamOS 系统更新绝对不会冲掉**（独立于只读系统分区）
- 全 Linux 通吃，一条命令

#### 【CachyOS / Arch 系】原生支持官方包

```bash
sudo pacman -S python-fonttools
```

**优势**：版本与 PyPI 最新对齐（4.69.1），随 `pacman -Syu` 自动更新，不用自己维护。

#### 【Fedora 系（Bazzite / Nobara）】

```bash
sudo dnf install python3-fonttools
```

#### 【openSUSE】

```bash
sudo zypper install python-FontTools
```

#### 【Debian sid】

```bash
sudo apt install python3-fonttools
```

---

## ⚡ 第二步：可选优化 — 装 brotli（提升加载速度）

brotli 用于把抽取后的字体压缩成 **woff2 格式**（比 ttf 小 50–70%，加载更快）。**不装也能用，自动降级为 ttf，不会崩。**

| 系统 | 命令 |
|---|---|
| 原版 SteamOS / 通用 | `python3 -m pip install --user brotli` |
| CachyOS | `sudo pacman -S python-brotli` |
| Fedora | `sudo dnf install python3-brotli` |
| openSUSE | `sudo zypper install python-brotli` |
| Debian | `sudo apt install python3-brotli` |

---

## ✅ 验证安装

打开终端执行：

```bash
python3 -c "import fontTools; print('fontTools OK, version:', fontTools.__version__)"
```

- 输出版本号（如 `4.69.1`）= 成功
- 报 `ModuleNotFoundError` = 没装对，重复安装步骤

### 验证 brotli（可选）

```bash
python3 -c "import brotli; print('brotli OK')"
```

---

## 🔧 安装插件（两种顺序都可）

1. 从 GitHub Releases 下载 `DeckyFontPicker-1.4.32.zip`
2. 解压到 `~/homebrew/plugins/DeckyFontPicker/`（确保最终目录有 `plugin.json`）
3. **重启 Decky Loader**（**装完依赖必须重启**——插件只在启动时探测一次 fontTools）：
   ```bash
   systemctl --user restart plugin_loader.service
   ```
4. 进 Steam 大屏 → 快捷访问菜单 → 字体选择器

---

## ⚠️ fontTools 未装时的功能降级

如果没装 fontTools，以下功能会自动降级或报错：

| 功能 | 有 fontTools | 无 fontTools |
|---|---|---|
| 单文件字体（.ttf/.otf）直接注入 | ✅ 正常 | ✅ **完全正常**（零依赖） |
| 集合字体（.ttc/.otc）抽取指定 face | ✅ 支持 | ❌ 报错「抽取嵌入需要 fontTools」 |
| 「按语言注入」分槽剔字 | ✅ 自动剔除中日韩字形 | ❌ 报错「西文剔字需要 fontTools」 |
| woff2 压缩（brotli 可选） | ✅ 压 woff2 | ❌ 自动降级 ttf（不崩） |

### 快速绕过无 fontTools 的限制

- 把 `.ttc/.otc` 先抽成单文件 `.ttf` 再装（可用完整版 DeckyFontPicker 或 `fonttools ttx` 命令）
- 关闭「按语言注入」开关

---

## ❓ 常见问题

### Q1：装完 fontTools，插件还是说「没装」？

- **原因**：插件只在启动时探测一次 fontTools，装完依赖必须重启 Decky
- **解决**：执行 `systemctl --user restart plugin_loader.service`，或直接重启 Steam

### Q2：pip 装了 fontTools，但插件探测不到？

- 确认系统 Python：`which python3`（应输出 `/usr/bin/python3`）
- 看 pip 装到哪：`python3 -m pip show fonttools`（Location 应为 `~/.local/lib/pythonX.X/site-packages`）
- 如果系统有多个 Python，用对应版本的 pip：`python3.12 -m pip install --user fontTools`

### Q3：SteamOS 更新会不会把 fontTools 冲掉？

- **pip --user 安装**：不会，装在 `/home` 独立分区，不受系统更新影响
- **pacman/dnf/zypper 安装**：会（系统更新覆盖只读根分区），但 CachyOS 会自动随系统更，其他发行版需重装

### Q4：轻量版和完整版除了体积还有啥区别？

- 功能完全一致
- 完整版 vendored fontTools 4.68.0，轻量版可装 4.61+ 的任意版本（包括最新 4.69.1）

### Q5：我装了完整版，再装轻量版会冲突吗？

- 不会——两者 `plugin.json` 里的 `name` 都是 `"Font Picker"`，Ducky Loader 按 name 识别，**后装的会覆盖前装的**，无需手动卸载旧版

---

## 🎯 推荐组合（按系统）

| 系统 | fontTools | brotli | 预期体验 |
|---|---|---|---|
| **原版 SteamOS** | ✅ pip --user | ⭕ 可选 | 功能全齐，系统更新不丢依赖 |
| **CachyOS** | ✅ pacman 系统级 | ✅ pacman 系统级 | 自动更新，最省心 |
| **Bazzite / Nobara** | ✅ dnf | ⭕ 可选 | 同 Fedora 体验 |

---

*（本建议仅针对无 fontTools 轻量版，完整版的说明见仓库 README）*
