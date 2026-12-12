# 独立清理脚本（不用装 cam）

给没装 cam 的电脑用：把 Claude Code 和 Claude 桌面版连程序带配置清干净，方便重装。两个脚本互不依赖，也不依赖 cam，单独拷走就能用。

装了 cam 的电脑用 `cam env clean --all`（面板“彻底清理…”里的“全部清掉（连程序一起卸）…”）：做的是同一类事，搬走的东西能一条命令恢复，见 [docs/claude-code-env.md](../../docs/claude-code-env.md)。

| 文件 | 系统 | 编码 |
| --- | --- | --- |
| `clean_claude_mac.sh` | macOS | UTF-8 |
| `clean_claude_win.bat` | Windows 10 / 11 | GBK，换行是 CRLF |

Windows 那个不要转成 UTF-8，也不要改换行：转了以后中文会乱，脚本会跑错。在网页上看它是乱码属正常。

## 用之前

1. 先把脚本拷到一个单独的、不同步的本机文件夹再运行，比如 `C:\claude-clean`、`~/claude-clean`。日志写在脚本旁边的 `logs/`，备份写在脚本旁边的 `backups/`；不要放在 OneDrive、iCloud、网盘同步的文件夹里（Windows 的桌面常常就在 OneDrive 里），不然带登录凭证的备份会被同步上去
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

它做的事，按顺序：关掉 Claude 的进程，卸载 Claude Code（npm / Homebrew / pnpm / yarn 装的和官方装的），删 `Claude.app`，删 `~/.claude`（`projects` 除外）和 `~/.claude.json` 连同它的各份备份，删钥匙串里的登录，清桌面版的数据、缓存、偏好设置、日志、Cookies，删浏览器里登记的清单和开机启动项，最后列出结果。

钥匙串里的登录不备份，删了以后要重新登录。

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

卸载这一类（winget、商店版、npm、删服务）备份不了，要恢复只能重装。

脚本里有一行很长的编码串，是还原用的 PowerShell 程序（按备份把文件拷回原处、导入 `.reg`，已有的登录不覆盖），不联网。想自己看的话，把 `set "CL_PS_B64=…"` 引号里的内容按 base64 解开就是原文。

## 和 cam 的清理不一样的地方

- 脚本是删，删之前复制一份到 `backups/`；cam 是把东西搬到 `~/.claude-accounts/env-backups/`，`cam env clean --restore` 搬回去
- Mac 脚本删钥匙串里叫“Claude Code-credentials”“Claude Code”“claude.ai”的登录，不备份；cam 把前两条先存进备份再删，不动“claude.ai”
- Windows 脚本用管理员运行时会动所有用户共用的部分；cam 只动当前用户的
- 用过 cam 的电脑跑完脚本，cam 装在 `~/.claude/settings.json` 里的钩子也没了（Windows 上是 `/reset` 这一档）。重装 Claude Code 以后运行 `cam hooks install` 补回来

## 改这两个脚本

它们没有自动测试，cam 的测试也不覆盖它们。改了以后先在真机上用预演跑一遍。Mac 那个要能在 macOS 自带的 bash 3.2 上跑；Windows 那个保存时保持 GBK 和 CRLF。
