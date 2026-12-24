# MCON

MCON（MCOn-line）是一款面向 Windows 的游戏联机辅助工具，当前支持 **游戏联机连接** 与 **《RimWorld》（环世界）Mod 同步 / Mod 对齐**。

当前版本：**v4.16**

> v4.16：修复切换主题 / 样式时窗口边缘与阴影的闪烁——原生标题栏刷新不再做 40ms 的 1px「呼吸」停顿，改为紧邻的两次尺寸刷新，中间态不会被绘制出来；浅色 / 深色切换仍即时生效。

> v4.15：修复**连不上 GitHub 时更新不可用**——更新检查改为多源兜底（GitHub 直连 → gh-proxy 加速镜像 → 仓库 `update.json` 的 raw / jsDelivr CDN 源，某个来源超时、被限流或返回非 JSON 时自动换下一个）；更新包下载同样在直连失败或 SHA-256 不符时自动切换镜像重试；仍连不上时可在「设置 → 版本与更新」点「从本地安装包更新…」，选择手动下载的 `MConVexl.exe`，校验后一键覆盖旧版、清理旧残留并重启。

> v4.14：新增**应用内更新**——启动后自动检查 GitHub 最新正式版，发现新版本时状态栏与设置页出现「一键更新」：下载并校验 SHA-256 后自动覆盖旧 EXE、清理旧版残留文件并重启（也可在「设置 → 版本与更新」中手动检查更新）。

> v4.13：修复升级后仍在使用旧版 OpenP2P 的问题——程序启动与启动隧道时会对同目录的 `openp2p.exe` 做 SHA-256 校验，与本版本随包的程序不一致就自动替换（目录不可写或被占用时退回运行目录副本）；随包的 OpenP2P 加速版同时修正了本机 IPv6 地址的选择（改用系统出站源地址），登录阶段从约 14 秒缩短到约 2 秒，并保留 v4.12 的 TCP 优先打洞。

> v4.12：优化《RimWorld》Mod 对齐的首次连接速度——对齐使用的 OpenP2P 隧道打洞改为 TCP 优先（UDP 兜底），不再在多数网络下先等满约 10 秒的 UDP 打洞超时。

> v4.11：界面视觉改版，对齐新版设计稿——更新玻璃质感 / 极简白 / 青石三套主题的配色、玻璃层次与圆角，重排联机中心、设置、Mod 管理、教程页的卡片、输入框、按钮、导航与分段控件，并统一字号与间距。

> v4.10：修复加入方 OpenP2P 就绪等待 20 秒超时——登录与建立隧道改为两段独立计时（各 30 秒），并区分「登录超时 / 已登录但隧道未建立 / 房主不在线」的提示，不再把隧道超时误报为文件传输失败。

> 后续可以扩展其他游戏的 Mod 同步与对齐支持；目前除已列出的功能外，其他游戏的专用 Mod 同步 / 对齐尚未实现。

## 功能概览

### 1. 游戏联机连接

- 基于 OpenP2P 的 UID + 端口连接方式，不需要安装虚拟网卡、不需要公网 IP、不需要改路由器。
- 房主创建房间，好友通过房主 UID 和端口加入。
- 支持自动申请管理员权限、端口占用与 Windows 保留端口检查（玩家端本地端口被占用或落在保留段时自动改用空闲端口）、断线自动重连、隧道探活、实时日志与日志折叠。
- 当前提供的完整联机教程为 **《我的世界》Java 版**：双方安装「自定义局域网联机」Mod 后，房主对局域网开放世界，好友通过 MCON 给出的本地地址连接。

### 2. 《RimWorld》Mod 同步

- 扫描本机 `ModsConfig.xml`、Steam 创意工坊 Mod、本地 `Mods` Mod，以及游戏内置 Core / 官方 DLC。
- 双方建立 Mod 对齐房间后交换 Mod 清单，按目标方的启用列表、Mod 文件和加载顺序生成同步方案。
- 双方确认方案后传输缺失或内容不一致的 Mod 文件；支持分块传输、断点续传、SHA-256 校验、重试、压缩和本地缓存复用。
- 自动写入 `ModsConfig.xml`：写前备份、临时文件校验、失败回滚，并在写入后回读实际配置做最终验证。
- 不属于目标集合的额外 Mod 文件会保留，只调整启用 / 停用状态，不会自动删除。
- 官方 DLC 不一致仅作为中性信息提示，不计入异常或失败，不阻断同步，也不会传输、安装、删除或覆盖付费 DLC；如果某个 Mod 依赖了某侧缺少的 DLC，会单独报告具体 Mod 与依赖关系。
- 支持一键复制 / 一键粘贴对齐房间信息，方便好友快速加入。

### 3. 《RimWorld》Mod 对齐与检查

- 扫描并对比双方 Mod 的启用集合、版本、文件指纹、加载顺序、依赖关系和安装完整性。
- 提供 Mod 清单表格、差异详情和同步方案汇总。
- 对齐前扫描发现重复 PackageId 时支持「自动解决重复项」：先完整备份多余副本再移出扫描目录，并自动重新扫描验证；支持超长路径备份。
- 可生成 TXT / HTML 检查报告。
- 在双方都确认方案前不改动 Mod 文件或 `ModsConfig.xml`。

### 4. 其他界面功能

- 内置「使用教程」：包含《我的世界》Java 版联机教程和《RimWorld》Mod 同步 / 对齐教程。
- 支持「玻璃质感 / 极简白 / 青石 Slate」三套主题风格与浅色 / 深色模式切换。
- 支持应用内云端检查更新：自动对比 GitHub Releases 最新正式版，一键下载、校验并覆盖安装，同时清理旧版 EXE 残留与更新临时文件（设置页「版本与更新」也可手动检查）；GitHub 连不上时自动切换 gh-proxy 镜像与 jsDelivr / raw 的 `update.json` 更新清单，下载失败也会换源重试，仍无法联网可用「从本地安装包更新…」手动指定已下载的 EXE。
- 支持通过 EXE 同目录的 `ui.json` 覆盖界面尺寸与文案参数（可选）。

## 下载与运行

1. 打开本仓库的 **Releases** 页面，下载最新版本的 `MConVexl.exe`。
2. 将 `MConVexl.exe` 放到任意可写目录后双击运行。
3. 程序在 Windows 上会按需申请管理员权限（OpenP2P 建立隧道需要管理员权限），请在弹出的 UAC 提示中选择允许。
4. 首次使用时可直接查看程序内的「使用教程」。

运行要求：

- Windows 10 / 11（64 位）
- 使用《我的世界》Java 版联机时，双方都需要安装并启用「自定义局域网联机」Mod
- 使用《RimWorld》Mod 同步 / 对齐时，双方需要安装 RimWorld；开始对齐和确认同步时检测到游戏正在运行，MCON 会自动完全退出 RimWorld 并给出提示

配置文件与运行数据默认保存在：

```text
%LOCALAPPDATA%\MCOn-line\
```

其中包括设置文件 `mc_gui_settings.json`、同步备份、对齐缓存与检查报告等。

## 使用说明

### 《我的世界》Java 版联机

**房主：**

1. 双方安装并启用「自定义局域网联机」Mod。
2. 进入单人世界，按 `ESC` → 对局域网开放，设置端口并创建局域网世界。
3. 打开 MCON，在「创建房间」中填入刚才的端口，点击「启动联机」。
4. 启动成功后复制显示的 UID 发给好友。

**好友：**

1. 打开 MCON，在「加入房间」中填写房主 UID 和房间端口。
2. 点击「启动隧道」，等待出现就绪提示。
3. 在《我的世界》中通过「多人游戏」→「直接连接」输入 MCON 显示的本地地址进入游戏。

> 房主的游戏世界需要保持对局域网开放，MCON 不要提前关闭。

### 《RimWorld》Mod 同步 / Mod 对齐

1. 开始前请先保存游戏进度：检测到 RimWorld 正在运行，MCON 会自动完全退出游戏并提示，然后继续对齐。
2. 双方使用同一版本的 MCON，并打开「Mod 管理」页等待本机扫描完成。
3. 房主选择「创建对齐房间」，点击「一键复制对齐房间信息」，将配对码、房主 UID、游戏端口等信息发给好友。
4. 好友选择「加入对齐房间」，点击「一键粘贴房间信息」自动填入，检查无误后加入。
5. 连接成功后，双方选择以哪一方的 Mod 环境为准，生成同步方案。
6. 双方核对方案并分别点击确认。
7. 等待文件传输、自动配置与最终验证完成。结果页显示同步成功，且启用列表、加载顺序和文件校验一致后，再启动 RimWorld。

注意事项：

- 官方 DLC 由双方各自购买并安装，MCON 不会同步或安装付费 DLC；DLC 差异只作为普通信息提示。
- 如果结果页指出某个 Mod 缺少所需 DLC、依赖或不兼容，请按提示处理对应 Mod 后重新同步。
- 不属于目标环境的额外 Mod 会保留文件并停用，不会自动删除。
- 写入 `ModsConfig.xml` 前会自动备份；同步失败或取消时会按备份回滚。
- 若提示自动退出游戏失败或仍提示「游戏正在运行」，请手动完全关闭 RimWorld（在任务管理器确认没有 RimWorldWin64.exe / RimWorld.exe）后重试。

## 从源码运行与构建

### 环境要求

- Windows 10 / 11
- Python 3.9 - 3.13
- 依赖见 [`requirements.txt`](requirements.txt)：
  - `flet==0.28.3`
  - `flet-desktop==0.28.3`
  - `pyinstaller==6.22.3`

### 安装依赖并运行源码

在源码目录中执行：

```powershell
python -m pip install -r requirements.txt
python main.py
```

> 源码运行时同样需要 OpenP2P 隧道权限；仅做本地 Mod 扫描时可以使用 `python main.py --no-admin`。

### 打包 EXE

在源码目录中执行：

```powershell
python -m PyInstaller -F -w --name MConVexl -i icon.ico main.py --add-data "openp2p.exe;." --add-data "icon.ico;." --add-data "icon.png;." --collect-all flet_desktop --hidden-import mod_align --hidden-import mod_sync --hidden-import ui_kit --hidden-import win_titlebar --hidden-import tutorials --hidden-import tutorial_ui --hidden-import mod_table --hidden-import mod_config --distpath "..\dist" --workpath "..\build" --clean --noconfirm
```

也可以直接双击源码目录中的 `一键打包.bat`。打包完成后会生成上一级 `dist\MConVexl.exe`。

## 项目结构

| 文件 / 目录 | 说明 |
| --- | --- |
| `main.py` | 程序入口、联机中心、设置、主题与主窗口 |
| `mod_align.py` | Mod 扫描、清单交换、对齐比较、房间信息复制 / 粘贴与对齐界面 |
| `mod_sync.py` | Mod 文件传输、同步计划、缓存、校验、备份与回滚 |
| `mod_config.py` | `ModsConfig.xml` 自动配置、依赖 / 加载顺序校验与最终验证 |
| `mod_table.py` | 双方 Mod 清单表格与筛选视图 |
| `tutorials.py` | 内置教程数据（《我的世界》Java 版、Mod 同步 / 对齐） |
| `tutorial_ui.py` | 教程界面渲染 |
| `ui_kit.py` | 界面设计令牌、主题与通用控件 |
| `theme_styles.py` | 三套主题风格 × 浅色 / 深色的色板、圆角与预览色定义 |
| `win_titlebar.py` | Windows 原生标题栏深色 / 浅色适配 |
| `ui.json` | 可选的界面参数覆盖文件 |
| `update.json` | 更新清单（GitHub 无法访问时供应用内更新检查的备用源，随每次发布更新） |
| `openp2p.exe` | 随程序分发和打包的 OpenP2P 运行时 |
| `icon.ico` / `icon.png` | 程序图标 |
| `一键打包.bat` | Windows 一键打包脚本 |
| `开源声明.txt` | 第三方组件与开源许可声明 |
| `requirements.txt` | Python 依赖列表 |

## 第三方组件与许可

- **OpenP2P**：MIT License，Copyright (c) 2021 OpenP2P.cn，项目地址：<https://github.com/openp2p-cn/openp2p>。本工具以未修改的二进制形式内置分发 `openp2p.exe`，完整声明见 [`开源声明.txt`](开源声明.txt)。
- **Flet / flet-desktop**：Apache License 2.0。
- **PyInstaller**：GPL 2.0 附 bootloader 例外条款。

本仓库未添加项目自身的开源许可证；第三方组件的版权与许可声明见 `开源声明.txt`。

## 说明

- 目前正式支持的游戏联机教程为《我的世界》Java 版；其他游戏的专用教程暂未制作完成，界面中不会展示未经核实的步骤。
- 目前正式支持的 Mod 同步 / 对齐游戏为《RimWorld》。
- Minecraft 是 Mojang Studios 的商标，本项目与 Mojang 无任何关联，也未获其授权。
