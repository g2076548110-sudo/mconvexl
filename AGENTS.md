# AGENTS.md — MCON 项目协作指南

本文件供 DeepSeek Harness（DSH）等代码助手读取。开始修改前先阅读本文件和相关源码；如果与源码冲突，以源码和用户当次明确指令为准。

## 1. 项目概览

- 项目名：**MCON（MCOn-line）**
- 类型：Windows 桌面应用，Python + Flet 0.28.3，PyInstaller 6.22.3 打包为单文件 EXE
- 仓库：<https://github.com/g2076548110-sudo/mconvexl>（Public，主分支 `MConVexl`）
- 本地源码目录：`D:\mcjava联机测试\MCONsubfile`
- 当前版本：以 `main.py` 中 `APP_VERSION` 为准（当前工作副本为 `v4.17`）
- 运行数据目录：`%LOCALAPPDATA%\MCOn-line\`
  - 设置：`mc_gui_settings.json`
  - Mod 同步/配置备份：`mod_sync_backups\`
  - 对齐缓存与检查报告：`mod_align_cache.json`、`mod_reports\`

已实现功能：

1. 游戏联机连接：基于 OpenP2P 的 UID + 端口隧道，当前内置《我的世界》Java 版联机教程。
2. 《RimWorld》Mod 同步：双方扫描、交换清单、按目标方生成方案、并行/断点续传文件同步、自动写 `ModsConfig.xml` 与加载顺序、备份回滚和最终验证。
3. 《RimWorld》Mod 对齐与检查：扫描对比、差异详情、Mod 清单、TXT/HTML 报告、重复 PackageId 自动整理。
4. 联机中心一键复制/粘贴房间信息（房主 UID + 房间端口，本地代理端口自动跟随）。
5. 对齐房间一键复制/粘贴对齐房间信息；官方 DLC 差异仅作中性提示。
6. 三套主题风格（玻璃质感 / 极简白 / 青石 Slate）× 浅色/深色模式；设置页显示软件版本。

不要宣传或顺手实现尚未完成的其他游戏专用 Mod 同步/对齐功能。

## 2. 版本号规则（必须遵守）

- 每次**小更新**（功能补充、Bug 修复、UI 微调等）递进一个小版本：次版本号 +1，例如 `v4.9 → v4.10`、`v4.10 → v4.11`。
- 每次**大更新**（架构级升级、重要大功能）递进一个大版本：主版本号 +1，次版本号归零，例如 `v4.x → v5.0`。
- 版本号统一维护在 `main.py` 的 `APP_VERSION`，设置页自动读取。不要把版本号散落硬编码。
- 仅新增文档（如本文件）不需要版本号递增；应用功能或代码改动需要按上述规则递增并重新打包。

## 3. 常用开发与打包命令

优先使用 `main.spec` 打包，确保包含 `mod_config`、`theme_styles`、`win_titlebar`、`openp2p.exe`、图标等全部资源：

```powershell
# 必要的语法检查
python -m py_compile main.py mod_align.py mod_config.py mod_sync.py

# 打包到临时目录
python -m PyInstaller --noconfirm --clean "D:\mcjava联机测试\MCONsubfile\main.spec" `
  --distpath "D:\mcjava联机测试\dist_new" --workpath "D:\mcjava联机测试\build_new"

# 安装到发布目录并更新校验值
Copy-Item "D:\mcjava联机测试\dist_new\MConVexl.exe" "D:\mcjava联机测试\dist\MConVexl.exe" -Force
Get-FileHash "D:\mcjava联机测试\dist\MConVexl.exe" -Algorithm SHA256
# 清理 build_new / dist_new 等临时构建目录
```

- Python 环境依赖：`flet==0.28.3`、`flet-desktop==0.28.3`、`pyinstaller==6.22.3`（见 `requirements.txt`）。
- `一键打包.bat` 是较旧脚本，实际发布以 `main.spec` 的打包结果为准。
- 最终发布 EXE：`D:\mcjava联机测试\dist\MConVexl.exe`，校验文件 `MConVexl.exe.sha256`。
- `dist` 目录只保留最新版 EXE、校验文件以及运行必需的 `config.json`、`openp2p.exe`、`log`；构建完成后清理临时构建目录，不要堆积旧版 EXE。
- 用户明确要求不运行自动化/回归测试时，只做必要的 `py_compile` 语法检查和 EXE 打包；不生成测试报告、截图包、录屏或验收文档。

## 4. 代码结构与职责

| 文件 | 职责 |
| --- | --- |
| `main.py` | 程序入口、`APP_VERSION`、主界面、主题/设置、OpenP2P 联机隧道（`P2PTunnel`）、权限与运行环境 |
| `mod_align.py` | Mod 扫描器（`Scanner`）、本机环境概览、对齐房间与协议、对齐流程状态机、Mod 列表/诊断/同步 UI |
| `mod_sync.py` | 同步计划、`parallel_v2` 传输引擎、分块/断点续传/SHA-256 校验、自动配置接入与最终验证 |
| `mod_config.py` | `ModsConfig.xml` 读写与原子替换、依赖/加载顺序/循环检查、备份回滚、重复 PackageId 副本选择与自动整理 |
| `mod_table.py` | Mod 清单表格与单 Mod 详情弹窗 |
| `ui_kit.py` | 通用控件、设计令牌、布局/主题辅助 |
| `theme_styles.py` | 三套主题风格 × 浅色/深色的色板、圆角与预览色定义 |
| `win_titlebar.py` | Windows 原生标题栏主题适配 |
| `tutorials.py` / `tutorial_ui.py` | 内置教程数据与教程界面 |
| `openp2p.exe` | 随程序打包的 OpenP2P 运行时 |
| `main.spec` | PyInstaller 打包配置（本地文件，当前被 `.gitignore` 忽略） |
| `ui.json` | 可选的界面尺寸/文案参数覆盖 |
| `README.md` | 中文项目介绍与使用说明 |

## 5. 关键业务约束与不变量

### 联机与 OpenP2P

- 不要随意修改 OpenP2P 协议、UID 持久化、端口转发与隧道生命周期；保持现有联机功能正常。
- 点击停止应真正结束连接并释放隧道/端口，避免下次端口占用；不要破坏已有修复。
- 房间信息分享格式保持向后兼容；新增字段必须兼容旧版本。
- 玩家端本地端口被占用或落在 Windows 保留端口段时，应自动改用空闲端口并提示。

### RimWorld Mod 同步与对齐

- 对齐方向由用户明确选择：
  - `host`：以房主目标环境为准；
  - `guest`：以好友目标环境为准。
- 只有双方确认计划后才允许写入 Mod 文件或 `ModsConfig.xml`。
- 不属于目标集合的额外 Mod **只调整启用/停用状态，绝不自动删除文件**。
- 写入 `ModsConfig.xml` 必须：检查配置路径、完整备份、临时文件写入并重新解析校验、原子替换、失败回滚；最终验证必须重新读取实际配置并重新扫描 Mod 目录，不能只看写入成功。
- 官方 DLC 差异只是中性信息提示，不计入异常/失败，不阻断对齐，也不参与文件传输、安装、删除或覆盖。若某个 Mod 因缺少对应 DLC 无法运行，必须单独报告具体 Mod 与缺少的 DLC/依赖关系。
- 加载顺序必须尊重 Core、官方 DLC、依赖关系和目标方顺序，不能简单按字母排序。
- 扫描要覆盖 `ModsConfig.xml`、Steam Workshop（含多库）、本地 `Mods`（含多个 Mods 根目录）及游戏目录；不要静默丢弃未启用或异常项。
- 同 PackageId 多副本：按确定性规则选主（有效优先，workshop > mods > data，目录名排序），多余副本先完整备份到 `mod_sync_backups\<时间>_dedup\mods_dedup` 再移出扫描目录，然后重新扫描验证。
- Windows 下备份/复制/删除超长路径必须使用 `\\?\` 长路径前缀（见 `mod_config._fs_long_path`），避免 `WinError 3`；失败时清理不完整备份目录，错误提示保持简短可读。
- 传输失败或部分失败必须如实展示失败 Mod/原因，不能显示“对齐成功”掩盖问题。
- 游戏运行期间执行对齐/同步：当前版本会在开始对齐和确认同步时检测并自动完全退出 RimWorld，再给出提示；不要绕过该安全保护。

### UI 与交互

- 保持现有 MCON 视觉风格、配色、圆角与三套主题兼容；浅色/深色下都要清晰。
- Flet 0.28.3 Windows 下不要给 `page.window.bgcolor` 赋色（会导致整体窗口阴影/边框异常），保留 `page.window.shadow = False`。
- 页面外层布局不要加固定占位或过宽左右留白，保持满宽、紧凑对称的自适应内边距。
- 新增大按钮/提示必须真实接入业务逻辑，不做假交互、假进度或假成功状态。
- 异步任务要正确置忙、禁用按钮、支持取消，并在 `finally` 中复位状态；不能在异常后让 `_busy` 永远为 True。

## 6. 安全、Git 与发布约定

- 不提交或上传密钥、账号密码、私人配置、`mc_gui_settings.json`、`.env`、本地日志等。
- EXE 只放 GitHub Releases，不放进源码仓库；源码仓库只包含源码、资源、文档和必要的 `openp2p.exe`。
- 不擅自添加开源许可证；不强制覆盖已有远程仓库或已有提交历史。
- 修改前先看 `git status`；保留用户或其他工具尚未提交的改动，不要执行 `git reset --hard`、`git clean` 或大范围覆盖。
- 更新 GitHub 时：先检查 `git diff` 与敏感信息，提交必要源码到 `MConVexl`，再按版本规则打 tag 并创建 Release，上传 `MConVexl.exe` 与 `MConVexl.exe.sha256`，并同步更新仓库根的 `update.json` 更新清单（GitHub 无法访问时应用内更新检查的备用源）；验证仓库、Release 和下载链接可用并核对 SHA256。
- 当前远程：`https://github.com/g2076548110-sudo/mconvexl.git`。

## 7. 交付与协作风格

- 使用中文回复；用户偏好简洁、直接、低认知负荷的说明。
- 代码改动保持增量、低风险，不顺手重构无关模块，不修改传输协议/扫描核心除非需求明确要求。
- 完成后简要说明：改了什么、影响的文件、新 EXE 路径与 SHA256（若打包）；不要堆砌无关文档或测试报告。
- 修改已有文件前先读取真实代码；不要凭记忆或旧摘要猜测函数签名和文件状态。
