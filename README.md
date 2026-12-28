# Claude 账号管理（cam）

在一台电脑上管理**你自己的**多个 Claude 账号：一键切换 Claude Code 的登录、给每个号开一份独立的 Claude 桌面版配置或网页窗口、看 5 小时和 7 天额度、记套餐和到期日。

有命令行 `cam`、网页面板（手机也能开）、macOS 菜单栏 / Windows 托盘小工具和桌面应用，共用同一份数据。数据只存在本机。

![账号卡，下面是选中账号的详情](docs/images/ui-accounts.png)

| 账号类型 | 能做什么 |
|---|---|
| Claude Code（命令行） | 一键切换登录，自动读取额度 |
| Claude 桌面版 | 每个号一份独立的本机配置，切换时重启客户端，额度读本地快照 |
| 网页版 claude.ai | 每个号一个独立浏览器窗口，填了 sessionKey 自动显示额度 |
| API Key | 管理 Key 和备注，填了 Admin Key 能看本月花费 |

下面三步照着复制就能用起来。每个代码块右上角有复制按钮。

## 第 1 步：安装

把代码拿到本机：

```bash
git clone https://github.com/a2data-cn/claude-account-manager.git
```

有 git.a2data.cn（Gitea）账号、配了 SSH 密钥的，也可以从那边拿，两处内容一样：

```bash
git clone git@git.a2data.cn:Jack/claude-account-manager.git
```

```bash
cd claude-account-manager
```

macOS / Linux 运行安装脚本：

```bash
bash install.sh
```

Windows 在 PowerShell 里运行：

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

不想开终端：macOS 在访达里双击 `安装.command`，Windows 双击 `安装.cmd`。想全部按默认、一句都不问，后面加 `--yes`（Windows 写 `-Yes`）。

装完**新开一个终端**，能看到版本号就装好了：

```bash
cam --version
```

还没装 Claude Code 的，用官方安装器装：

```bash
cam env install
```

安装脚本每一步做了什么、卸载、桌面版安装包：[安装、更新和卸载](docs/install.md)

## 第 2 步：把账号加进来（每个号一次）

登录第一个号，在浏览器里登录完自动保存：

```bash
cam login 工作号
```

再登录第二个号，前一个不会丢：

```bash
cam login 个人号
```

- 登录走邮箱链接或 Google 授权，由你自己在浏览器里完成，cam 不代劳
- 运行后先问一句登录地址怎么打开：直接回车，地址复制到剪贴板，你自己贴到想用的浏览器（或无痕窗口）里，这样几个号各用各的浏览器，不会登错；输入数字，用列出来的浏览器替你打开
- 名字在 6 个汉字或 12 个字母以内，菜单栏才放得下
- 不要在 `claude` 里直接 `/login` 换号，那样上一个号保存的登录会作废；换号用 `cam login`
- 桌面版、网页号、API Key 怎么加：[账号](docs/accounts.md#网页版claude-desktop-和-api-账号)

## 第 3 步：日常使用

看所有账号和额度：

```bash
cam
```

切换账号（也可以在菜单栏、托盘、面板上点一下）：

```bash
cam switch 个人号
```

有 `claude` 会话在跑，等它们结束再切：

```bash
cam switch 个人号 --wait
```

马上刷新额度（平时后台每 10 分钟刷新一次，正在用的那个号每答完一轮还会补查一次）：

```bash
cam usage
```

打开管理面板：

```bash
cam panel
```

让手机也能看和切换（手机和电脑连同一个 Wi-Fi，扫码打开）：

```bash
cam serve --lan
```

当前号额度超过 85% 时提醒：

```bash
cam rule alert 85
```

更新 cam（不会自动更新，只在你运行时更新）：

```bash
cam update
```

切换后，正在运行的 `claude` 要退出重开才会用上新账号。

**全部命令，每条都能单独复制：[命令速查](docs/commands.md)**

## 出问题了

先体检，它会逐项列出哪里有问题、怎么办：

```bash
cam doctor
```

只想看、不想改任何东西：

```bash
cam doctor --offline
```

还解决不了，导出这个号的诊断报告发给维护的人（不含任何密钥）：

```bash
cam diag 工作号 --out 诊断.md
```

常见提示是什么意思、怎么办：[快速开始 · 遇到问题](docs/QUICKSTART.md#4-遇到问题)

## 文档

| 想做的事 | 看这份 |
|---|---|
| 从零到能用，十分钟走一遍 | [快速开始](docs/QUICKSTART.md) |
| 找一条命令 | [命令速查](docs/commands.md) |
| 安装脚本做了什么、更新、卸载、桌面版安装包 | [安装、更新和卸载](docs/install.md) |
| 面板、菜单栏、托盘上每一块是什么意思 | [界面](docs/panel.md) |
| 登录、切换、切号规则、桌面版 / 网页号 / API Key、账号库与邮箱 | [账号](docs/accounts.md) |
| `cam doctor` 查什么、环境评分每一项怎么测 | [体检和环境检测](docs/environment.md) |
| 安装、卸载、清理 Claude Code，清掉第三方中转这类设置，卸完查还剩什么，卸载 Claude 桌面版 | [Claude Code 本身](docs/claude-code-env.md) |
| 数据存在哪、请求发到哪、哪些功能故意没做 | [数据、隐私和安全](docs/privacy.md) |
| 改代码：目录结构、测试、数据格式 | [开发](docs/development.md) · [设计](docs/DESIGN.md) · [账号库接口](docs/VAULT_API.md) |

## 要知道的几件事

- 所有数据都在本机的 `~/.claude-accounts/`，不上传到任何地方。cam 不显示、不导出任何登录凭据
- 这个工具是给一个人管理自己的多个号用的。按 Anthropic 的条款，账号和登录不能给别人用
- 额度用完**不会**自动换到下一个号，cam 只提醒，换不换由你一键决定。环境检测也只提醒，不拦任何操作
- 每个号的第一次登录都要你自己完成，cam 不会自动登录
