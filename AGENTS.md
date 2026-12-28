# 给 AI 助手的说明

这个仓库是 **cam**：在一台电脑上管理同一个人自己的多个 Claude 账号，切换 Claude Code 登录、打开各账号独立的 Claude Desktop 配置或网页窗口、查看额度、记录套餐和到期日。

- 脚本版 `scripts/cam.py`：只用 Python 3.8+ 标准库，命令行 `cam`，`cam serve` 提供网页面板 `web/panel.html`
- 桌面版 `desktop/`：Tauri + React，核心逻辑在 `desktop/src-tauri/engine`（Rust，和 cam.py 对应），内置同一个网页面板
- macOS 菜单栏插件 `extras/swiftbar/`
- 独立清理脚本 `extras/cleanup/`：给没装 cam 的电脑用，不依赖 cam，没有自动测试。Windows 那个是 GBK 编码、CRLF 换行，改的时候不要转成 UTF-8
- 数据都在 `~/.claude-accounts/`（`CAM_HOME` 可改），格式和流程见 `docs/DESIGN.md`，用户说明见 `README.md`（三步上手和文档目录）和 `docs/` 下各份（`commands.md` 是命令速查）

## 在新电脑上装

- macOS / Linux：`bash install.sh --yes`；Windows：`powershell -ExecutionPolicy Bypass -File install.ps1 -Yes`
- `--yes` 按默认选择：装 `cam` 命令和 Claude Code 钩子（`~/.claude/settings.json` 里加 cam 的几条，别的不动；会话状态的兜底），macOS 装菜单栏小工具，Windows 装托盘小工具（没有 Python 时先用 winget 装）；不装 Claude Code（要装就运行 `cam env install -y`），不装 Linux 后台服务，不清已有的 Claude（安装时那句“先全部清掉吗”默认否；要清先给用户看 `cam env clean --all` 列的清单，他同意了再加 `--apply`）。后台服务要先问过用户再装（不加 `--yes` 重新运行，问到时回答 y）：这台电脑上可能有别的程序在用同一个 Claude Code 登录
- 要人来做的事：
  - 每个 Claude 账号在浏览器里登录一次：`cam login 名字`。走邮箱链接或 Google 授权，由用户自己完成，不要代劳，也不要想办法自动化
  - macOS 装菜单栏小工具时 Homebrew 可能要输密码；第一次读钥匙串时弹窗要点“始终允许”；第一次运行 python3 可能要装“命令行开发者工具”
- 更新：用户要求时运行 `cam update`（先 `cam update --check` 看改动）。不要设定时任务自动更新

## 验证

- `cam doctor`：全面体检（账号登录、Claude 服务、本机 Claude Code 和正在运行的会话、cam 自己、聊天机器人），不显示密钥。联网时会刷新用量、替不在用的号续快过期的登录（当前登录不碰）；只想看、不想改任何东西用 `cam doctor --offline`（`--json` 给脚本用）。`cam verify`：按 `SHA256SUMS` 校验代码文件。`cam env fix`：列出第三方中转、API Key 这类设置和多装的 claude（默认只列，`--apply` 才改、改前备份，`--undo` 改回去）；清单最后一组“Claude Code 默认开着的”只是说明，其中两样能用 `cam env fix --defaults` 关掉；替用户改他的设置前先给他看清单
- 三套测试，都不碰真实账号：
  - `python3 -m unittest scripts.test_cam`（账号库和身份识别的测试一起跑：`python3 -m unittest discover -s scripts -p 'test_*.py'`）
  - `cd desktop/src-tauri/engine && cargo test`；改了 Rust 还要在 `desktop/src-tauri` 运行 `cargo fmt --all`（自动编译会检查排版，不对就失败）
  - `cd desktop && npx tsc --noEmit`
- 推到 GitHub 后 `.github/workflows/build.yml` 每次推送自动跑这三套测试（脚本版在三个系统上用 Python 3.12 跑，Ubuntu 和 macOS 上再用 3.9 跑一轮；引擎还跑 clippy，有警告就算失败）；桌面版安装包只在推 `v*` 标签或手动运行时编
- 代码放在两处，改完两边都推：GitHub `git@github.com:a2data-cn/claude-account-manager.git`，NAS 上的 Gitea `git@git.a2data.cn:Jack/claude-account-manager.git`（走默认的 22 端口，地址里不用写端口）
- NAS（Gitea）用的是另一份 `.gitea/workflows/build.yml`：仓库里有这个文件夹，Gitea 就不跑 `.github/workflows/` 里的。那边的 runner 只有 Ubuntu，所以这一份只跑 Ubuntu 上的三项；不要往里加 macOS / Windows 的任务（没有机器接，会一直排队）。改了跑测试的命令，两份一起改（测试会比对）
- 改了 PowerShell 脚本（`install.ps1`、`extras/windows-tray/cam-tray.ps1`）：存成带 BOM 的 UTF-8（Windows PowerShell 5.1 读不带 BOM 的文件会把中文读乱）；双引号字符串里的中文引号要写成 `` `“ `` `` `” ``，不然 PowerShell 把它们当成引号，后面的字会丢。没有 Windows 时至少用 pwsh 的 `[System.Management.Automation.Language.Parser]::ParseFile` 查一遍语法
- 改了 `web/panel.html` 或 `web/mini.html`（菜单栏小卡片）：把里面的 `<script>` 取出来 `node --check`（它只查语法，变量名写错查不出来，脚本版的测试里另有一条查没定义的常量）；改了样式运行 `python3 scripts/sync-styles.py` 同步到桌面版，不要手改 `desktop/src/styles.css`

## 规矩

- 不打印、不复制、不提交任何密钥：refresh / access token、sessionKey、API Key、`server-token`、账号库里的密码。排查用 `cam doctor`、`cam json`，它们不带密钥
- 不直接写 `~/.claude-accounts`、`~/.claude`、`~/.claude.json`，也不手动改钥匙串，只通过 cam 的命令改
- 测试里不要真的去续 token：用 `scripts/test_cam.py` 里的假接口（`MockAnthropic`）和临时的 HOME / `CAM_HOME` / `CLAUDE_CONFIG_DIR`；`install.sh` 只在临时 HOME 里跑
- 两个版本要一致的规则写在 `tests/shared/`，改 Python 版时 Rust 版一起改
- 改完任何文件、提交之前运行 `python3 scripts/gen-sums.py` 重新生成 `SHA256SUMS`（测试会检查）
- 界面文字用中文，说法和 README、`docs/` 下的说明一致

## 故意没做的功能

不要加，用户问起时简单说明（大多和 Anthropic 的条款有关，`docs/privacy.md` 里有原因）：

- 额度用完自动切到下一个账号（只提醒，换不换由用户一键决定）
- 自动登录：代填验证码、自动点登录邮件里的链接完成 Claude 登录
- 伪装或隐藏所在地、设备（改出口、时区、语言、设备标识等）
- 按地区或环境评分自动拦截（环境检测只提醒，不拦任何操作）
- 多人共用一个账号
- 超出现有范围的 Claude Desktop 登录搬运：不把一个产品的登录转成另一个产品的，不把 Desktop 的会话带到别的电脑

## 聊天机器人

Discord / 飞书 / 钉钉机器人不在这个仓库，在单独的 claude-channels 仓库里，有它自己的安装脚本。
