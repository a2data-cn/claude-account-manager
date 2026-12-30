# 命令速查

[← 回到 README](../README.md)

每条命令单独一个代码块，点右上角的复制按钮就能贴到终端。

- 例子里的 `工作号`、`个人号` 换成你自己的账号名；也可以写序号（`cam switch 2`）、邮箱或 id
- 会改东西的命令大多先列出来、问一句再做；`cam 命令 --help` 看这条命令的全部参数
- Windows 一键安装后同样是 `cam`；没装的用 `scripts\cam.cmd`，用法相同。macOS / Linux 没装的用 `python3 scripts/cam.py`

**目录**：[加账号](#加账号) · [看账号和额度](#看账号和额度) · [切换](#切换) · [改账号信息、移除](#改账号信息移除) · [桌面版、网页号、API Key](#桌面版网页号api-key) · [面板和手机](#面板和手机) · [切号规则和额度提醒](#切号规则和额度提醒) · [体检和诊断](#体检和诊断) · [环境评分和支持地区](#环境评分和支持地区) · [Claude Code 本身](#claude-code-本身) · [钩子](#钩子) · [更新和校验](#更新和校验) · [账号库与邮箱](#账号库与邮箱) · [命令行补全](#命令行补全)

## 加账号

登录一个 Claude Code 账号并保存（在浏览器里登录，登录完自动保存；先存好当前账号，再 `claude auth login`）：

```bash
cam login 工作号
```

再加一个，前一个不会丢：

```bash
cam login 个人号
```

在终端里运行时先问一句登录地址怎么打开：直接回车，地址复制到剪贴板，自己贴到想用的浏览器（或无痕窗口）里；输入数字，用列出来的浏览器打开（1 是默认浏览器）。不想被问，直接复制地址：

```bash
cam login 个人号 --copy
```

或者指定浏览器（`chrome` / `edge` / `firefox` / `brave` / `chromium` / `safari`，也可以写浏览器程序的路径；`default` 是默认浏览器）：

```bash
cam login 个人号 --browser edge
```

加 `--private` 开无痕（隐私）窗口：

```bash
cam login 个人号 --browser chrome --private
```

已保存的号重新登录（登录约 30 天到期；在旁边登录，现在在用的登录不动）：

```bash
cam login 工作号
```

把 Claude Code 现在登录着的号存进来：

```bash
cam import --label 工作号
```

细节见 [账号](accounts.md#第一次使用每个账号做一次)。

## 看账号和额度

列出所有账号；顺便自动保存新登录的账号：

```bash
cam
```

只列出，不联网：

```bash
cam ls
```

刷新用量并列出：

```bash
cam usage
```

现在 Claude Code 登录的是哪个号：

```bash
cam current
```

本机每天消耗了多少 token、记在哪个号上、按 API 价折算约多少钱：

```bash
cam local --days 7
```

## 切换

按名称 / 序号 / 邮箱 / id 切换：

```bash
cam switch 工作号
```

有 `claude` 会话在跑时，等它们都退出后再切（不打断正在跑的任务）：

```bash
cam switch 工作号 --wait
```

有会话在跑也不问，现在就切：

```bash
cam switch 工作号 -y
```

取消登记中的等待切换：

```bash
cam switch --cancel-wait
```

切换后正在运行的 `claude` 要退出重开才会用上新账号。细节见 [切换时不会丢的东西](accounts.md#切换时不会丢的东西) 和 [切换时有会话在跑](accounts.md#切换时有会话在跑)。

## 改账号信息、移除

改名：

```bash
cam set 1 --label 工作号
```

记到期日、自动续期和价格：

```bash
cam set 工作号 --expires 2026-11-03 --auto-renew --price '$100/月'
```

移除账号（只从 cam 里移除，凭据移到备份目录）：

```bash
cam rm 工作号
```

这个号是 Claude Code 当前登录的号：退出它的登录并移除（号已经用不了、切不走时用）：

```bash
cam rm 工作号 --logout
```

移除账号、退出登录时留下的备份（不会自动清理）：

```bash
cam backups
```

删掉放了 30 天以上的备份（删之前问一句）：

```bash
cam backups --clean
```

命令历史（zsh、bash、fish、PowerShell）里留着的密钥：在哪几个文件、各几条命令（只数，不显示密钥）：

```bash
cam history
```

去掉这几条命令，别的历史不动（去之前问一句；不留备份）：

```bash
cam history --clean
```

## 桌面版、网页号、API Key

绑定这台电脑上已经登录的 Claude 桌面版：

```bash
cam add-desktop --label 工作桌面 --current
```

另一个桌面版的号（第一次打开时在窗口里登录）：

```bash
cam add-desktop --label 家里桌面
```

退出当前的 Claude 桌面版，用这个号重新打开：

```bash
cam open 家里桌面
```

添加网页号（每个网页号一个独立的浏览器 Profile）：

```bash
cam add-web --label 家里网页号
```

打开它专属的窗口，首次或会话过期后登录：

```bash
cam open 家里网页号
```

给网页号填 sessionKey，之后自动显示额度（把 `粘贴的值` 换成从浏览器复制的那一串）：

```bash
cam set 家里网页号 --session-key 粘贴的值
```

添加 API Key 账号（填了 Admin Key 还能看本月花费）：

```bash
cam add-api --label 项目A --key sk-ant-api03-... --admin-key sk-ant-admin01-...
```

细节见 [网页版、Claude Desktop 和 API 账号](accounts.md#网页版claude-desktop-和-api-账号)。

## 面板和手机

在浏览器打开管理面板（没在运行就在后台启动，只限本机访问）：

```bash
cam panel
```

把菜单栏小工具（macOS）或托盘小工具（Windows）叫出来：没在运行就打开，在运行就让它刷新一下（也可以写 `cam tray`）：

```bash
cam menubar
```

显示不对、点了没反应时，退出再重新打开：

```bash
cam menubar --restart
```

启动面板并允许手机访问（手机和电脑连同一个 Wi-Fi，扫码或打开打印出来的链接）：

```bash
cam serve --lan
```

换一个端口：

```bash
cam serve --port 8788
```

界面上每一块是什么见 [界面](panel.md)。

## 切号规则和额度提醒

当前号 5 小时或 7 天额度超过 85% 时提醒，并告诉你多久后重置：

```bash
cam rule alert 85
```

时间规则：工作日 9 点到 18 点用工作号，进入时间段时自动切换：

```bash
cam rule add-time 工作号 --days 1-5 --start 09:00 --end 18:00
```

时间段可以跨午夜：

```bash
cam rule add-time 个人号 --days 1-5 --start 18:00 --end 09:00
```

目录规则：在 `~/work` 下用 `cam claude` 启动时自动用工作号：

```bash
cam rule add-dir ~/work 工作号
```

按目录规则切号后启动 `claude`（参数原样透传给 `claude`）：

```bash
cam claude --continue
```

列出规则：

```bash
cam rule ls
```

删除一条规则（规则编号是 `cam rule ls` 每行开头那一串）：

```bash
cam rule rm 规则编号
```

额度满了**不会**自动换下一个号，只提醒。细节见 [切号规则](accounts.md#切号规则)。

## 体检和诊断

全面体检：账号登录还能不能续、Claude 服务、本机 Claude Code、cam 自己、聊天机器人；不显示密钥：

```bash
cam doctor
```

不联网：不续登录、不刷新、不测服务，只看本机和上次的结果：

```bash
cam doctor --offline
```

这个号的诊断报告（出了什么事、疑点、出事前怎么用的、用过同一个 IP 的号、现场、出口、环境），不含密钥：

```bash
cam diag 工作号 --out 诊断.md
```

号被停用、想申诉时，把申诉表（claude.ai/restricted）两格的英文写好，带中文意思；只打印，不替你提交：

```bash
cam appeal 工作号 --purpose work --task code
```

`--purpose` 是用途（work 工作、study 学习、personal 个人项目、research 研究），`--task` 是主要做什么（code 写代码、docs 写文档、lookup 查资料、translate 翻译、data 分析数据，可以给几次），`--fact` 是符合实际才加的几句（only_me 只有我一个人用、travel 那段时间在外地、vpn 有时走公司网络或 VPN、policy 看过使用政策），`--note` 自己补一句。都不给时用途留空，自己填。

给脚本用的两条（都不含密钥）：

```bash
cam doctor --json
```

```bash
cam json
```

细节见 [体检和环境检测](environment.md) 和 [账号出问题时](accounts.md#账号出问题时现场记录和诊断报告)。

## 环境评分和支持地区

查看当前档位、阈值和缓存的分数，每条扣几分，最近几次分数是怎么变的，以及会访问哪些服务：

```bash
cam risk
```

扣分规则：每个信号扣几分，哪些只提醒不扣分：

```bash
cam risk --rules
```

Anthropic 支持哪些国家和地区，当前出口在不在里面：

```bash
cam regions
```

只查一个（也可以写代码：`cam regions JP`）：

```bash
cam regions 日本
```

调整 `cam claude` 启动前提醒的两个阈值：

```bash
cam risk --confirm 60 --strong 30
```

关掉启动前提醒（`--on` 打开）：

```bash
cam risk --off
```

关闭外部 IP 查询（可选 `auto` / `ip-api` / `off`）：

```bash
cam risk --ip-lookup off
```

配 ipapi.is 的 key（空字符串删除，`--ipinfo-token` 同理）：

```bash
cam risk --ipapi-key 你的key
```

清除缓存的出口信息、出口记录、环境评分的变化记录和每个账号的使用地区记录：

```bash
cam risk --clear-history
```

细节见 [启动前的风险提醒](environment.md#启动前的风险提醒cam-claude) 和 [隐私与数据源](privacy.md#隐私与数据源)。

## Claude Code 本身

没装就用 Anthropic 官方安装器装：

```bash
cam env install
```

改用 npm 装：

```bash
cam env install --npm
```

已经装了也重装，可用来升级：

```bash
cam env install --force
```

卸载本机的 Claude Code（先列出每一份和怎么卸，确认后卸；配置不动）：

```bash
cam env uninstall
```

卸完再用官方安装器装一份：

```bash
cam env uninstall --reinstall
```

卸载 Claude 桌面版（macOS、Windows；先列出要动什么，确认了才卸，Claude Code 命令行不动）。登录和 MCP 配置整个搬到 cam 的备份，程序没卸成会放回去：

```bash
cam desktop uninstall
```

只卸程序、数据不动加 `--keep-data`；macOS 上连钥匙串里的 `Claude Safe Storage` 一起删加 `--keychain`。把搬走的数据搬回原处：

```bash
cam desktop uninstall --undo
```

确定不要了，把搬走的数据备份删掉（删了搬不回来）：

```bash
cam desktop uninstall --drop-backups
```

残留检查：卸载、彻底清理之后，这台电脑上还剩什么和 Claude 有关的（只看，不改任何东西）：

```bash
cam env leftovers
cam env leftovers --clean            # 名字带 claude / anthropic、cam 认不出是谁的残留：先列清单
cam env leftovers --clean --apply    # 临时文件删掉，别的搬到备份；后台服务另加 --services 才停掉搬走
cam env leftovers --undo             # 把最近一次搬走的放回原处
```

卸载编辑器里的 Claude Code 插件（先列出来，确认了才卸；VS Code、Cursor、Windsurf 这一类用它们自己的命令卸，JetBrains 的只列出来）：

```bash
cam env plugins
```

清理缓存，预演（列出将删除的缓存和大小，不改任何东西）：

```bash
cam env clean
```

删除可以重新生成的缓存：

```bash
cam env clean --apply
```

同时退出 Claude Code 登录：

```bash
cam env clean --logout --apply
```

把整个 Claude Code 配置移到备份目录，相当于全新安装：

```bash
cam env clean --purge --apply
```

把最近一次彻底清理移走的配置放回去：

```bash
cam env clean --restore
```

全部清掉，一次做完（卸载 Claude Code、卸载 Claude 桌面版、配置搬到备份、清掉中转设置，最后列出还剩什么）。先看清单，不改任何东西：

```bash
cam env clean --all
```

确认了再动手（会再问一次；不想被问加 `-y`）：

```bash
cam env clean --all --apply
```

一键清理第三方中转、API Key 这类设置和多装的 `claude`（列出要改什么，问一句再改）：

```bash
cam env fix
```

不问，直接改：

```bash
cam env fix --apply
```

官方支持的用法（API Key、长期令牌、云厂商）也一起清理：

```bash
cam env fix --all
```

把上一次一键清理原样改回去：

```bash
cam env fix --undo
```

只看“Claude Code 默认开着的”那一组，能一键关的问一句再关：

```bash
cam env fix --defaults
```

细节见 [Claude Code 本身：安装、卸载、清理](claude-code-env.md)。

## 钩子

往 `~/.claude/settings.json` 加 cam 的钩子（会话页和红绿灯认“在回答 / 等你确认”的兜底，安装脚本默认装；旧版本装过的再运行一次，钩子换成快入口）：

```bash
cam hooks install
```

看装没装：

```bash
cam hooks status
```

去掉：

```bash
cam hooks remove
```

## 更新和校验

看有没有新版本、列出新改动：

```bash
cam update --check
```

更新（只在你运行时更新，不会自动更新）：

```bash
cam update
```

按 `SHA256SUMS` 校验代码文件：

```bash
cam verify
```

看版本号：

```bash
cam --version
```

细节见 [更新](install.md#更新)。

## 账号库与邮箱

从已登录的 Claude 配置补全账号邮箱：

```bash
cam identify 工作桌面
```

创建账号库并设置主密码（密码通过隐藏输入读取）：

```bash
cam vault setup
```

添加邮箱，按后缀自动选收信方式和服务器：

```bash
cam vault add --email you@gmx.com --provider auto
```

添加 Outlook 邮箱（用自己的应用 ID）：

```bash
cam vault add --email you@outlook.com --provider outlook --client-id YOUR_CLIENT_ID
```

解锁并列出账号库条目：

```bash
cam vault ls
```

等待本机浏览器完成 Gmail / Outlook 授权（`条目ID` 看 `cam vault ls`）：

```bash
cam mail connect 条目ID --open-browser
```

最近的 Claude 邮件（`--all` 看收件箱全部）：

```bash
cam mail read 条目ID
```

看一封的正文（邮件编号来自 `cam mail read`）：

```bash
cam mail show 条目ID 邮件编号
```

细节见 [本地账号库与邮箱](accounts.md#本地账号库与邮箱)。

## 命令行补全

装一次，之后 `cam sw` 按 Tab 补成 `cam switch`，`cam switch ` 后面按 Tab 列出账号名（`switch`、`use`、`open`、`set`、`rm`、`diag`、`identify` 后面都补账号名）。账号名是补全时现读的（`cam _names`，只读账号库，不联网、不改任何东西），加了号不用重装。

| shell | 加到哪里 | 加这一行 |
|---|---|---|
| bash | `~/.bashrc`（macOS 是 `~/.bash_profile`） | `eval "$(cam completion bash)"` |
| zsh（macOS 默认） | `~/.zshrc` | `source <(cam completion zsh)` |
| PowerShell | `$PROFILE`（没有就 `New-Item -Force $PROFILE` 建一个） | `cam completion powershell \| Out-String \| Invoke-Expression` |

要加的那一行，单独复制：

```bash
eval "$(cam completion bash)"
```

```zsh
source <(cam completion zsh)
```

```powershell
cam completion powershell | Out-String | Invoke-Expression
```

加完新开一个终端生效。
