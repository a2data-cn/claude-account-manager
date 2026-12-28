# 安装、更新和卸载

[← 回到 README](../README.md) · [全部命令](commands.md)

这一页讲：三种用法各能做什么、安装脚本每一步做了什么、怎么更新、怎么卸载、桌面版安装包和自己编译。只想快点用起来看 [快速开始](QUICKSTART.md)。

最常用的几条：

```bash
bash install.sh
```

```bash
bash install.sh --yes
```

```bash
cam update --check
```

```bash
cam update
```

```bash
bash install.sh --uninstall
```

Windows 上对应的是双击 `安装.cmd`，或者：

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1 -Uninstall
```

## 三种用法

| | 脚本版 `cam` | 桌面版 | 手机 / 其它电脑 |
|---|---|---|---|
| 需要什么 | Python 3.8+；旧版 Python 读取 Desktop 压缩缓存需可选依赖，见 [Claude Desktop 客户端切换](accounts.md#claude-desktop-客户端切换) | 安装包 | 浏览器 |
| 切换 Claude Code 账号 | ✓ | ✓（托盘菜单一键切换） | ✓（切的是电脑上的账号） |
| 打开 / 切换 Claude Desktop 配置 | `cam open` | ✓ | ✓（重启的是电脑上的客户端） |
| 查看额度 / 到期 | 按账号类型 | 按账号类型（Desktop 为本地快照） | 按账号类型 |
| 自动发现新登录的账号 | `cam` / `cam serve` 运行时 | 后台常驻 | — |
| 时间规则自动切号 | `cam serve` 运行时 | 后台常驻 | 可设置 |
| 目录规则自动切号 | `cam claude` | 可设置（通过 `cam claude` 生效） | 可设置 |
| 额度提醒 | 终端输出 | 系统通知 | — |

## 安装

先把代码拿到本机：推荐 `git clone https://github.com/a2data-cn/claude-account-manager.git`（以后一条命令就能更新；有 git.a2data.cn 的 Gitea 账号和 SSH 密钥的，也可以用 `git clone git@git.a2data.cn:Jack/claude-account-manager.git`），也可以在 GitHub 页面点 Code → Download ZIP 下载压缩包解压。桌面版的现成安装包在 [Releases](https://github.com/a2data-cn/claude-account-manager/releases) 页面。然后：

- **macOS**：在访达里双击 `安装.command`（从网上下载的压缩包第一次可能提示无法打开：到“系统设置 → 隐私与安全性”最下面点“仍要打开”），或者在终端运行 `bash install.sh`
- **Linux**：终端运行 `bash install.sh`
- **Windows**：双击 `安装.cmd`（就是运行 `powershell -ExecutionPolicy Bypass -File install.ps1`）

安装脚本按顺序做这几件事，每一步都会说清楚做了什么：

1. 检查 Python 3.8 以上（cam 只用 Python 自带的标准库）。Windows 上没有的话问一句，用系统自带的 winget 装 Python 官方的 3.13 版（只装给当前用户，不用管理员权限）
2. 按 `SHA256SUMS` 校验每个文件，有对不上的就列出来并停下，什么都不改
3. 装 `cam` 命令：macOS / Linux 在 `~/.local/bin/cam` 建一个指向代码目录的软链接（代码更新后不用重装），`~/.local/bin` 不在 PATH 里时在 `~/.zshrc` 或 `~/.bashrc`（macOS 上的 bash 是 `~/.bash_profile`）末尾加一行；Windows 把 `scripts` 目录加进用户 PATH
4. 这台电脑上已经有 Claude Code、Claude 桌面版或它们的配置时，问要不要先全部清掉、从干净的状态开始（默认不清，直接回车就跳过；什么都没有时不问）。回答“是”以后先列出要动什么，再确认一次才动手：卸载 Claude Code 和桌面版，当前登录先存进 cam，配置搬到备份，`cam env clean --restore` 能放回去。清完接着走下面几步把 Claude Code 和钩子装回来。做的就是 `cam env clean --all`，见 [清理缓存、退出登录、彻底清理](claude-code-env.md#清理缓存退出登录彻底清理)
5. 没装 Claude Code 时问要不要用官方安装器装（默认不装，以后可以 `cam env install`）
6. 问要不要装 Claude Code 钩子（默认装）：在 `~/.claude/settings.json` 里加几条 cam 的钩子，别的设置不动。会话页和红绿灯靠它认出“在回答 / 等你确认”；新版 Claude Code 自己也记着，这是给老版本兜底。不想要了运行 `cam hooks remove`，见 [菜单栏小工具](panel.md#菜单栏小工具macos推荐) 里的“等你确认”
7. macOS 问要不要装菜单栏小工具（默认装）。Linux 问要不要把 `cam serve` 装成只限本机访问的后台服务（systemd 用户服务 `cam-serve`，默认不装）：装了以后不开桌面版也会自动保存新登录、执行时间规则、刷新用量、额度快用完时提醒。Windows 问要不要装托盘小工具（默认装，见 [托盘小工具（Windows）](panel.md#托盘小工具windows)），它也做这些后台任务
8. 运行 `cam doctor`，列出要留意的地方和下一步

可以重复运行，装好的部分会跳过。参数：
- `--yes`：不提问，全部按默认选择（Windows 写 `-Yes`）；已有的 Claude 不清
- `--skip-verify`：跳过文件校验，自己改过代码时用（Windows 写 `-SkipVerify`）
- `--uninstall`：卸载，去掉 `cam` 命令、加进 shell 配置的那一行、菜单栏插件、后台服务和 Claude Code 里 cam 的钩子（Windows 写 `-Uninstall`，把 `scripts` 从 PATH 里去掉，删掉托盘小工具，去掉钩子）

安装和卸载都不碰账号数据（`~/.claude-accounts`）；Claude Code 的配置（`~/.claude`）只动 `settings.json` 里 cam 自己的那几条钩子（安装时问到“先全部清掉吗”回答了“是”的除外）。装好后，每个账号在浏览器里登录一次：`cam login 工作号`，见 [第一次使用](accounts.md#第一次使用每个账号做一次)。

**文件校验**：项目根目录的 `SHA256SUMS` 记着每个文件的 SHA-256，安装和更新时自动核对，也可以随时运行 `cam verify`，或者用系统自带的工具在项目目录核对：`shasum -a 256 -c SHA256SUMS`（macOS）、`sha256sum -c SHA256SUMS`（Linux）。改了代码要提交时，运行 `python3 scripts/gen-sums.py` 重新生成（测试会检查它是不是最新的）。桌面版的编译脚本也会在安装包旁边写一份 `SHA256SUMS`。

## 更新

不会自动更新，也不会自己定时去查，只在你要的时候更新：

- **命令行**：`cam update --check` 看有没有新版本、列出新改动；`cam update` 更新
- **macOS 菜单栏 / Windows 托盘**：点菜单里的“检查更新”，有新版本时这一行换成“更新（N 个新改动）”，点了才更新，结果用系统通知告诉你
- **网页面板**（`cam serve` / `cam panel` 打开的）：底部“软件更新”里点“检查更新”，看过改动列表再点“更新”
- **官方链接**：管理面板和桌面版的环境页标题旁有“打开 claude.ai”和“官方状态页”（status.claude.com）两个按钮，服务出问题时先看状态页
- **Claude Code 本身**：管理面板环境页有一张“Claude Code 版本”卡片，写着现在的版本、装在哪、最新版本（几个小时查一次）；页面最底下那行也写着 Claude Code 的版本；有新版本时账号页顶上提示一句，官方安装器和 npm 装的点“升级”就运行 `claude update`，Homebrew 装的给出命令。最新版本按这份是怎么装的去查，因为各家不是一个数：官方安装器装的查官方地址；npm 装的查 npm 源（`claude update` 对它查的就是 npm；`~/.npmrc` 里设了镜像就查镜像），npm 上的常常晚几个版本，这时不算“有新版本”，卡片上写明官方安装器已经到哪个版本、想用就运行 `claude install` 换成原生版；Homebrew 的看装的是 `claude-code`（稳定通道）还是 `claude-code@latest`。升级不影响开着的会话，它们还是旧版本，升完列出要重开哪几个。Windows 上开着别的 Claude Code（包括 VS Code 里的）时升不了：系统锁着正在用的 claude.exe，硬换失败还会把它弄丢。所以先列出在跑的会话，点“关掉后自动升级”，再把它们关掉，cam 看到都关了马上升级（两小时内有效），升好了托盘提醒你重新打开。升级半路失败、claude.exe 不见了只剩 `claude.exe.old…` 的，`cam env fix` 和体检会报出来，给放回去的命令
- 连代码仓库偶尔会失败（网络抖一下）：自动隔几秒重试，一共试 3 次（超时的试 2 次）；还不行会说清是连不上、超时还是要登录，以及仓库在哪台主机，方便你用浏览器打开看看

更新只对 `git clone` 下来的代码有效，过程是：
- 代码目录里有没提交的改动就不更新，列出是哪些文件，什么都不改
- 用 `git merge --ff-only` 快进到远程分支的最新版本，不做合并
- 自检：核对 `SHA256SUMS`、编译所有脚本、在临时目录里跑一遍 `cam --help` 和 `cam ls`（不碰真实账号数据）。自检没过就退回原来的版本，并说明原因
- 更新成功后，开着的 `cam serve`（面板、菜单栏 / 托盘卡片用的，Linux 上装成后台服务的也一样）几秒内自己换成新版本：它看到代码换了（手动 `git pull` 的也算），先用新代码试跑一次，起得来才重启，重启前等手上的请求、后台续登录这类做完；起不来就接着用原来的，面板不会直接没了。开着的面板页面跟着自动刷新，面板里点的“更新”会显示“正在用新版本重启后台”，好了自己刷新；重启那一两秒连不上时页面先隔一会儿重试，不马上报“连不上后端”。菜单栏小工具一分钟内就用新版本
- 更新前就开着的老版本 `cam serve` 不会自己换（页面顶上会提示）：运行 `cam panel`，或者点一下菜单栏 / 托盘小工具的卡片，会认出它是旧代码，结束它再起新的

下载压缩包装的没法这样更新：下载新版本解压，重新运行里面的安装脚本，`cam` 命令会改用新目录，账号数据不受影响。

桌面版是单独的安装包，不跟着 `cam update` 更新：重新编译安装（见下面“桌面版”），或者下载新的安装包覆盖安装，数据目录共用，不受影响。桌面版内置的面板里没有“软件更新”这一块。

## 桌面版

位于 `desktop/`，基于 Tauri 2 + React。

```bash
cd desktop
npm install
npm run tauri dev      # 开发
npm run tauri build    # 打包，产物在 src-tauri/target/release/bundle/
```

需要先安装 Rust 和 Node 20+。Linux 还要装 `libwebkit2gtk-4.1-dev libappindicator3-dev librsvg2-dev`。

**一键编译安装**：`bash scripts/build-desktop-mac.sh`（Windows：`powershell -ExecutionPolicy Bypass -File scripts\build-desktop-windows.ps1`）。脚本会自动安装缺少的 Rust，编译后把 App 装进“应用程序”。如果失败，把生成的 `build.log` 发给作者。

**不想本地编译**：到 [Releases](https://github.com/a2data-cn/claude-account-manager/releases) 页面下载现成的安装包。它们由 `.github/workflows/build.yml` 自动编出来：每次推送只跑测试，推送 `v1.3.0` 这样的标签时编 macOS（通用版）、Windows、Linux 三个平台的安装包，生成 Release 草稿，检查后发布。不打标签也想编一次：到 Actions 页面选 build → Run workflow，安装包在这次运行的 Artifacts 里。

桌面版功能：
- 关闭窗口后缩到托盘继续运行。托盘菜单列出所有账号和额度，点一下即可切换。托盘图标右下角有一个额度圆点（当前账号 5 小时额度 70% 以下绿、70–89% 黄、90% 以上红），鼠标放上去显示当前账号和 5 小时、7 天额度；macOS 菜单栏上还直接显示 5 小时用量百分比。
- 后台自动发现新登录的账号、执行时间规则、刷新用量，额度快满、用满后恢复、快到期时弹系统通知（规则和菜单栏小工具一样）。同一台电脑上桌面版、`cam serve`、菜单栏插件只有一个在做这些事，谁先启动谁做，其它的只同步显示。
- 在"设置"页的手机访问里开启 Web 面板后，手机扫二维码就能查看和切换。

安装包没有签名：macOS 第一次打开会提示无法验证开发者，到"系统设置 → 隐私与安全性"最下面点"仍要打开"（较早的 macOS 也可以右键选"打开"）；Windows 第一次运行安装包会提示"Windows 已保护你的电脑"，点"更多信息 → 仍要运行"。
