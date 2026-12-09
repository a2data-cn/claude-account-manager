# 开发：目录结构和测试

[← 回到 README](../README.md) · [全部命令](commands.md)

这一页给改代码的人看。数据格式、切换流程和 HTTP API 见 [DESIGN](DESIGN.md)，给 AI 助手的规矩见仓库根目录的 `AGENTS.md`。编译桌面版见 [安装](install.md#桌面版)。

## 目录结构

```
install.sh            一键安装（macOS / Linux），双击用 安装.command
install.ps1           一键安装（Windows），双击用 安装.cmd
SHA256SUMS            所有文件的校验值，scripts/gen-sums.py 生成
AGENTS.md             给 AI 助手看的安装、验证和开发规矩
scripts/cam.py        脚本版（单文件，可单独拷走使用）
scripts/cam_run.py    cam 命令的快入口：把 cam.py 当模块运行，用得上编译好的字节码，每条命令快一百毫秒左右（`cam` 启动器除了 serve 都从这里进；没有它就直接运行 cam.py）
scripts/cam_hook.py   Claude Code 钩子的快入口：钩子每次工具调用都跑一遍，从这里进用得上编译好的字节码（约 30 毫秒；没有它时钩子用 cam.py hook，约 120 毫秒）
scripts/test_cam.py   脚本版端到端测试（伪造 HOME 和接口，不碰真实账号）
scripts/build-desktop-*  桌面版一键编译脚本
extras/swiftbar/      macOS 菜单栏小工具
extras/windows-tray/  Windows 托盘小工具（PowerShell 画图标和菜单，菜单内容和菜单栏小工具同一份）
web/panel.html        Web 面板（手机 / 浏览器），脚本版和桌面版共用
web/flags.woff2       国旗字体：Windows 自带的字体没有国旗，Edge、Chrome 和桌面版显示不了时面板才用它（Twemoji 国旗，CC-BY 4.0）
desktop/              Tauri 桌面版
desktop/src-tauri/engine/  核心逻辑 crate cam-engine，与 cam.py 对应的 Rust 实现，不依赖 Tauri
tests/shared/         两边共用的测试数据（身份识别、账号查找、切号规则、自动续期、编辑账号和到期日、环境检测没连上时怎么算、官方状态页、服务检测、桌面版状态、提醒、每天最高用量、7 天额度的节奏、本机消耗的汇总、会话页（上下文窗口、会话状态、记录的摘要和组成）、Windows 查询的解析）
README.md             三步上手、常用命令、文档目录
docs/QUICKSTART.md    快速开始：安装、加账号、日常使用、遇到问题怎么办
docs/commands.md      命令速查：每条命令一个可以单独复制的代码块
docs/install.md       安装脚本每一步、更新、卸载、桌面版安装包和编译
docs/panel.md         界面：管理面板、菜单栏和托盘小工具、手机访问
docs/accounts.md      账号：登录、切换、切号规则、网页号 / 桌面版 / API Key、诊断、账号库与邮箱
docs/environment.md   体检（cam doctor）和环境检测逐项说明
docs/claude-code-env.md  Claude Code 的安装、卸载、清理和一键清理
docs/privacy.md       数据存在哪、请求发到哪、故意没做的功能
docs/development.md   这一页：目录结构和测试
docs/DESIGN.md        数据格式、切换流程、锁、HTTP API
docs/VAULT_API.md     本地账号库与邮箱的接口和加密格式
docs/REVIEW.md        一次检查与更新的记录（2026-10-20）
```

## 测试

脚本、账号库、邮箱和身份识别：

```bash
python3 -m unittest discover -s scripts -p 'test_*.py'
```

Rust 核心逻辑，不需要 Tauri 的系统依赖：

```bash
cd desktop/src-tauri && cargo test -p cam-engine
```

桌面版界面的类型检查：

```bash
cd desktop && npx tsc --noEmit
```

改了 Rust 之后排版（自动编译会检查，不对就失败）：

```bash
cd desktop/src-tauri && cargo fmt --all
```

提交之前重新生成校验值：

```bash
python3 scripts/gen-sums.py
```

两边都会跑 `tests/shared/` 里的同一份数据，改规则时两边要一起改，否则测试会失败。改完任何文件、提交之前运行 `python3 scripts/gen-sums.py` 更新 `SHA256SUMS`，不然测试也会失败。
