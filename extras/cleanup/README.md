# 独立清理脚本（不用装 cam）

给没装 cam 的电脑用：把 Claude Code 和 Claude 桌面版连程序带配置清干净，方便重装。两个脚本互不依赖，也不依赖 cam，单独拷走就能用。

装了 cam 的电脑用 `cam env clean --all`（面板“彻底清理…”里的“全部清掉（连程序一起卸）…”）：做的是同一类事，搬走的东西能一条命令恢复，见 [docs/claude-code-env.md](../../docs/claude-code-env.md)。正要装 cam 的电脑不用先跑这两个脚本：安装脚本问到“先全部清掉吗”时回答“是”，做的也是那一条。

| 文件 | 系统 | 编码 |
| --- | --- | --- |
| `clean_claude_mac.sh` | macOS | UTF-8 |
| `clean_claude_win.bat` | Windows 10 / 11 | GBK，换行是 CRLF |
| `clean_claude_win_restore.ps1` | Windows | 还原程序的原文，和 `.bat` 放在一起（可以不带） |

Windows 那个 `.bat` 不要转成 UTF-8，也不要改换行：转了以后中文会乱，脚本会跑错。在网页上看它是乱码属正常。

## 用之前

1. 先把脚本拷到一个单独的、不同步的本机文件夹再运行，比如 `C:\claude-clean`、`~/claude-clean`。日志写在脚本旁边的 `logs/`，备份写在脚本旁边的 `backups/`；不要放在 OneDrive、iCloud、网盘同步的文件夹里（Windows 的桌面常常就在 OneDrive 里），不然带登录凭证的备份会被同步上去。脚本发现自己在这类文件夹里会提醒一句，不拦
2. 第一次先预演：只列出要删什么，不真删
3. 备份里有登录凭证（Windows 导出的 `.reg` 是明文）。确认不用还原以后把整个 `backups/` 删掉，不要发给别人。备份默认留最近 5 份，更早的脚本自己删
4. 两个脚本都留着 `~/.claude/projects/`（会话记录），也不动 `~/.claude-accounts/`（cam 存的账号）

## macOS

预演：

```bash
bash clean_claude_mac.sh --clean --dryrun
```

清理（先问一遍再做；清理前自动备份）：

```bash
bash clean_claude_mac.sh --clean
```

把备份还原回去（列出 `backups/` 里的各份，回车选最新的）：

```bash
bash clean_claude_mac.sh --import
```

不带参数运行是菜单：清理 / 导入备份 / 退出。别的参数：`-y` 不问直接做，`--nobackup` 不备份，`--help` 看说明。

它做的事，按顺序：关掉 Claude 的进程，卸载 Claude Code（npm / Homebrew / pnpm / yarn / bun 装的和官方装的），删 `Claude.app`，删 `~/.claude`（`projects` 除外）和 `~/.claude.json` 连同它的各份备份，删钥匙串里的登录，清桌面版的数据、缓存、偏好设置、日志、Cookies，删浏览器里登记的清单（桌面版一份、Claude Code 一份）和开机启动项，最后列出结果。

钥匙串里的登录（“Claude Code-credentials”“Claude Code”两条）不备份，删了以后要重新登录。

## Windows

双击运行是菜单：清理（再选三档力度）/ 导入备份 / 退出。命令行里：

预演（先看要删什么）：

```bat
clean_claude_win.bat /full /dryrun
```

三档力度：

```bat
clean_claude_win.bat /cache
```

```bat
clean_claude_win.bat /full
```

```bat
clean_claude_win.bat /reset
```

- `/cache`：只清缓存和日志，程序、配置、登录都留着
- `/full`：卸载程序、删残留，留着 `projects`、配置（`CLAUDE.md`、settings）和登录
- `/reset`：只留 `projects`，别的都删；要再输入一次 `RESET` 才做

把备份还原回去：

```bat
clean_claude_win.bat /import
```

别的参数：`/y` 不问直接做，`/nobackup` 不备份，`/?` 看说明（说明里写的文件名是它原来的名字 `清理Claude.bat`，用现在的名字就行）。

所有用户共用的部分（`HKLM` 注册表、公共开始菜单、`CoworkVMService` 服务）要“以管理员身份运行”才清得掉，普通运行时跳过。企业策略（`HKLM\SOFTWARE\Policies\Anthropic`）哪种运行方式都不动。

卸载这一类（winget、商店版、npm / pnpm / yarn / bun、删服务）备份不了，要恢复只能重装。

### 还原程序有两份

还原用的是一段 PowerShell（按备份把文件拷回原处、导入 `.reg`，已有的登录不覆盖，不联网）。它在 `.bat` 里内嵌了一份（那一行很长的编码串），所以只发一个 `.bat` 也能还原。

有的公司电脑上，安全软件会拦“编码后现场执行”这种写法。把 `clean_claude_win_restore.ps1` 和 `.bat` 放在同一个文件夹，脚本就先用这份看得懂的原文；它没跑成（比如策略不许运行脚本文件）再用内嵌的那份。两份内容一样，仓库的测试会比对。

## 和 cam 的清理不一样的地方

- 脚本是删，删之前复制一份到 `backups/`；cam 是把东西搬到 `~/.claude-accounts/env-backups/`，`cam env clean --restore` 搬回去
- Mac 脚本删钥匙串里的登录不备份；cam 先存进备份再删，恢复时一起放回去
- Windows 脚本用管理员运行时会动所有用户共用的部分；cam 只动当前用户的
- 用过 cam 的电脑跑完脚本，cam 装在 `~/.claude/settings.json` 里的钩子也没了（Windows 上是 `/reset` 这一档）。重装 Claude Code 以后运行 `cam hooks install` 补回来

## 相对最初收进来的那一版改了什么

最初那一版原样留在提交 `74077ea` 里。之后改的：

- Windows：npm 卸载和桌面版的 winget 卸载原来没有真的执行（路径变量在同一个括号块里先设后用，取到的是空），改成能取到值的写法；找命令时取带扩展名的那个（`npm.cmd`，不是 npm 自带的 sh 脚本）
- Windows：开机启动项只删指向桌面版的（原来名字里带 claude 的都删），删掉的值记进日志；商店版和它的数据目录只认 Anthropic 的包（原来是名字带 Claude 的都算）
- Windows：多卸 pnpm / yarn / bun 装的 Claude Code，多清浏览器在注册表里登记的两项（当前用户的）
- Windows：还原程序多一份看得懂的原文，见上一节
- macOS：多卸 bun 装的，多清 Claude Code 在浏览器里登记的清单，多认 Chrome Beta / Canary、Arc
- macOS：钥匙串不再删“claude.ai”那一条（没找到 Claude 会写这一条的依据）
- 两个都是：脚本放在同步文件夹里时提醒

Windows 脚本的这些改动只做了文字层面的核对（编码、换行、括号和引号成对），还没在真的 Windows 上跑过：第一次用请先 `/full /dryrun` 看一遍。macOS 脚本在假的主目录里跑过预演、清理、还原，真的 Mac 上还没跑过。

## 改这两个脚本

- 它们不在 cam 的功能测试里。仓库只查三样：`.bat` 还是 GBK + CRLF，`.ps1` 和 `.bat` 里内嵌的那份一致，Mac 脚本语法没错。改了以后先在真机上用预演跑一遍
- Mac 那个要能在 macOS 自带的 bash 3.2 上跑
- Windows 那个保存时保持 GBK 和 CRLF。括号块里先设后用的变量要写成 `!变量!`，写成 `%变量%` 取到的是空
- 改还原程序要两处一起改：`clean_claude_win_restore.ps1`，和 `.bat` 里 `set "CL_PS_B64=…"` 那一串（把 `.ps1` 的内容按 base64 编码填进去）
