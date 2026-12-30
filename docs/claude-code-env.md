# Claude Code 本身：安装、卸载、清理

[← 回到 README](../README.md) · [全部命令](commands.md)

这一页讲：用 cam 安装、卸载、重装这台电脑上的 Claude Code，清理缓存，一键清理第三方中转、API Key 这类设置，以及卸载、清理之后查还剩什么（残留检查）。升级 Claude Code 见 [更新](install.md#更新) 里的“Claude Code 本身”。

所有会改东西的命令默认只列出来，确认了才做。下面每组命令放在一个代码块里方便对照；要单独复制其中一条，看 [命令速查 · Claude Code 本身](commands.md#claude-code-本身)。

## 卸载

```bash
cam env uninstall          # 卸载本机的 Claude Code：先列出每一份（官方原生 / npm / pnpm / yarn / bun / Homebrew / winget）和怎么卸，确认后卸；配置（~/.claude）不动
cam env uninstall --reinstall   # 卸完再用官方安装器装一份（不依赖 Node.js；npm、Node 出问题时用这个）
```

- 官方安装器装的：删掉 `~/.local/bin/claude` 和 `~/.local/share/claude`（Windows 上是 `%USERPROFILE%\.local\bin\claude.exe` 和 `%USERPROFILE%\.local\share\claude`），连安装器另外留下的两个小文件夹 `~/.local/state/claude`（版本锁）、`~/.cache/claude`（下载新版本用的）一起删（官方的卸载说明没提这两个；里面有别的东西时不动）；程序已经不在了（手动删过、卸到一半）、这几个文件夹还留着的，也列出来、能卸；npm 装的：用 `npm uninstall -g --prefix <那一份的目录>` 指明是哪一份；Homebrew 装的：`brew uninstall --cask claude-code`；第三方包装和看不出怎么装的不替你卸，说在哪
- pnpm、yarn、bun 全局装的官方包按它们各自放的位置认（pnpm 的启动脚本在 `<PNPM_HOME>/bin` 或 `<PNPM_HOME>` 下面，yarn 的在 `~/.yarn/bin`，bun 的在 `~/.bun/bin`），用它们自己的命令卸（`pnpm remove -g`、`yarn global remove`、`bun remove -g`）；装它的那个工具已经不在了就不替你卸，告诉你怎么办。Homebrew 装的按路径认是 `claude-code` 还是 `claude-code@latest`。Windows 上 winget 装的用 `winget uninstall --id Anthropic.ClaudeCode`
- 本机一份 Claude Code 都不剩时，顺手删掉它自己登记的 `claude-cli://` 链接处理程序（Linux 是 `~/.local/share/applications/claude-code-url-handler.desktop`，macOS 是 `~/Applications/Claude Code URL Handler.app`，Windows 是注册表 `HKCU\Software\Classes\claude-cli` 和它的浏览器集成在各个浏览器下面登记的那一项）。这些程序没了就是空指的，重装后 Claude Code 会自己再登记
- 有 `claude` 在运行时不卸（`--force` 照做）。管理面板环境页的“Claude Code 版本”卡片上也有“卸载…”“重新安装（官方）”（没装时是“安装”），点了先列出来再确认
- 环境页最下面有“常用命令”折叠栏：cam 和 Claude Code 的安装、升级、卸载、清理命令，还有一组 Anthropic 官方的写法（不经过 cam：`curl -fsSL https://claude.ai/install.sh | bash` / Windows 的 `irm https://claude.ai/install.ps1 | iex`、npm、Homebrew、`claude update`、`claude doctor`），按这台电脑的系统给，点一下就复制

## 残留检查

```bash
cam env leftovers          # 卸载、彻底清理之后，这台电脑上还剩什么和 Claude 有关的；只看，不改任何东西
cam env leftovers --json   # 给脚本用（只有路径和名字）
cam env leftovers --clean  # 按名字扫出来的那些（cam 认不出是谁的）让 cam 代劳：先列出要动什么，加 --apply 才动
cam env leftovers --undo   # 把最近一次 --clean 搬走的放回原处
cam env plugins            # 卸载编辑器里的 Claude Code 插件：先列出每个编辑器里的和怎么卸，确认后卸（-y 不问）
```

- 分三块列出来：
  - cam 能清的，每条写着用哪条命令：还在的 Claude Code 程序（`cam env uninstall`）、配置 `~/.claude` 和 `~/.claude.json`（`cam env clean --purge --apply`）、macOS 钥匙串里的登录和用 API Key 登录时存 Key 的那一条、Claude Code 登记的 `claude-cli://` 链接处理程序、还没清的中转 / API Key 设置（`cam env fix --all`）、彻底清理留下的备份（`cam env clean --drop-backups --apply`）、VS Code 这一类编辑器里的 Claude Code 插件（找得到编辑器自己的命令行时，`cam env plugins`）；macOS 和 Windows 上还有 Claude 桌面版的程序和数据（`cam desktop uninstall`，见下面“卸载 Claude 桌面版”）、卸载桌面版时搬走的数据备份；Windows 上还有注册表里 Claude 登记的几项（只看当前用户的 `HKCU`：链接关联、浏览器里登记的清单、卸载列表、开机启动）、桌面版已经不在了还留着的 `CoworkVMService` 服务
  - 要你自己删的，cam 只列出来、不动：cam 卸不了的编辑器插件（JetBrains 的、远程用的那份、找不到编辑器命令行的；插件还装着的话 `~/.claude` 会被它重新建出来）、cam 卸不了的那部分 Claude 桌面版（Linux 上的、看不出怎么装的，和它别处的数据）、macOS 钥匙串里的 `Claude Safe Storage`、Windows 注册表里 cam 认不出是谁的、名字带 Claude / Anthropic 的项、一键清理不管的那些名字带 ANTHROPIC / CLAUDE 的环境变量（Windows 用户和系统的）、shell / PowerShell 配置文件里还提到 claude / anthropic 的行（别名这类）、Windows 凭据管理器里名字带 claude / anthropic 的条目、不是官方装的 claude；最后按名字再扫一遍常见的几个目录（个人目录下的 `.config`、`.local/share`、`.local/state`、`.cache`，macOS 的 `~/Library` 里放程序数据、缓存、偏好设置、日志、开机启动项（LaunchAgents）、快捷操作的那几个文件夹和“应用程序”，Linux 的 systemd 用户服务和自启动，系统的临时目录），名字带 claude / anthropic、上面哪张清单都没列到的也报出来，分三样：后台服务和开机启动项（多半是别的程序在后台用 Claude Code，比如聊天机器人——它们还开着，清掉的配置和登录会被重新建出来）、别的文件和文件夹、临时文件。只看一层、只看名字，不打开也不删；cam 自己的不算
- `cam env leftovers --clean` 清的就是按名字扫出来的这三样，别的还是用各自那条命令。不加 `--apply` 只列清单：
  - 临时文件：直接删，只删当前用户自己的；有 `claude` 在运行（或者这次没查出来）时不动
  - 别的文件、文件夹：不删，整个搬到 `~/.claude-accounts/env-backups/<时间>-leftovers/`，`cam env leftovers --undo` 搬回原处（原处又有了同名的不覆盖，留在备份里）
  - 后台服务、开机启动项：默认不动，加 `--services` 才动，而且只动个人目录下的——先让它停下来（macOS `launchctl bootout`，Linux `systemctl --user disable --now`），再把登记文件搬到备份；系统级的要管理员权限，不动。停的是别的程序的服务（比如聊天机器人），它们会马上停止工作；还有服务没停时，清单下面会提醒“要搬走的文件夹可能就是它们的数据”。`--undo` 只把登记文件放回去，不替它启动
  - 没查的：浏览器里 claude.ai、claude.com、anthropic.com 的网站数据（Chrome 打开 `chrome://settings/content/all`、Edge 打开 `edge://settings/content/all` 搜 claude 和 anthropic 删掉；Safari 在 设置 → 隐私 → 管理网站数据），各个项目文件夹里的 `.claude/`、`CLAUDE.md`、`.mcp.json`（写在项目里的设置，跟着项目走）
- `cam env plugins` 卸编辑器插件：VS Code、VS Code Insiders、VSCodium、Cursor、Windsurf 用它们自己的命令行卸（`code --uninstall-extension anthropic.claude-code` 这样；命令行先在 PATH 里找，macOS 上再看“应用程序”里的程序包），cam 不直接删编辑器的文件夹。只卸 Claude Code 这一个插件，编辑器和别的插件不动；开着的编辑器要重新加载窗口插件才真的停用；想再用，在扩展面板里重新装。找不到命令行的、远程用的（`.vscode-server` 这类）、JetBrains 的不替你卸，写明怎么自己卸
- 只给路径和名字：配置文件里那一行写的什么、环境变量的值都不显示（里面可能有密钥）
- cam 自己保存的账号登录（`~/.claude-accounts`）是 cam 的数据，不算残留，最后提一句有几个号；不想留某个号用 `cam rm 名字 --logout`
- 卸载、清理只动这台电脑：账号和聊天记录在 Anthropic 的服务器上，不受影响
- 管理面板环境页：“Claude Code 版本”卡片上（“卸载…”旁边）、一键清理卡片上（“彻底清理…”旁边）、彻底清理刚做完的那张卡上都有“残留检查”按钮，结果列在下面一张卡里；查到桌面版还装着（或者它的数据还在）时，卡片下面多一个“卸载桌面版…”

## 卸载 Claude 桌面版

```bash
cam desktop uninstall                  # 先列出要动什么，确认了才卸；Claude Code 命令行不动
cam desktop uninstall --keep-data      # 只卸程序，数据和缓存都不动
cam desktop uninstall --undo           # 把最近一次搬走的数据搬回原处（程序要自己重装）
cam desktop uninstall --drop-backups   # 把搬走的数据备份删掉，删了搬不回来
```

- 只在 macOS 和 Windows 上做（Linux 上没有官方的桌面版，只列出来）。面板上是残留检查卡片下面的“卸载桌面版…”，点开先看清单，再点“卸载桌面版”。命令行输入 y、面板点确认，做的是同一套；搬回数据、删掉备份在面板上也有（卸载后卡片下面的“搬回桌面版数据…”“删掉桌面版数据备份…”，点了都会再问一次）
- 步骤：
  1. 退出桌面版（退不掉就停，什么都不动）
  2. 数据整个搬到 cam 的 `env-backups/<时间>-desktop/`：登录、MCP 配置 `claude_desktop_config.json`、对话缓存。macOS 是 `~/Library/Application Support/Claude`；Windows 是 `%APPDATA%\Claude`，商店版的在 `%LOCALAPPDATA%\Packages\Claude_…\LocalCache\Roaming\Claude`
  3. 卸程序：macOS 删 `Claude.app`（先把它整个改个名字再删：改不动就原样不动，不会删到一半留下半个打不开的程序；改成了但有文件删不掉，会写出剩在哪）；Windows 上老的安装器装的（`%LOCALAPPDATA%\AnthropicClaude`）跑它自己的 `Update.exe --uninstall -s`，商店包用 `Remove-AppxPackage`（只卸当前用户的这一份）；看不出怎么装的不替你卸，告诉你到“设置 → 应用”里卸
  4. 程序没卸成：把第 2 步搬走的数据放回原处，桌面版还能照常用，并写明没成的原因
  5. 卸成了：再删能再生的零碎。macOS 上是缓存、日志、偏好设置、Cookies、崩溃报告（`~/Library` 下面 `Caches`、`Logs`、`Preferences`、`HTTPStorages`、`Cookies`、`Saved Application State`、`Logs/DiagnosticReports` 里它的那几样）、开机启动项（`~/Library/LaunchAgents` 里它的 plist，删之前先让它停下）、它在各个浏览器里登记的清单（`NativeMessagingHosts/com.anthropic.claude_browser_extension.json`）；Windows 上是安装器留在桌面、开始菜单、“启动”文件夹的 `Claude.lnk`（只删确实指向 `AnthropicClaude` 的，自己建的同名快捷方式不动）
  6. 程序都卸掉了（Windows）：注册表里它登记的几项也删掉，只动当前用户的（`HKCU`）：`claude://` 链接关联、各个浏览器下面登记的清单、卸载列表里它那一条、开机启动里指向它的那个值；企业策略那一支（`Policies`）不动。Cowork 功能装的 `CoworkVMService` 服务卸完还在的话也删掉（它留着可能让桌面版重装失败）：要管理员权限，会弹一次“是否允许此应用对你的设备进行更改”，点了“否”就不删，告诉你怎么自己删
  - 数据除了第 2 步那几处，Windows 上的 `%LOCALAPPDATA%\Claude`、macOS 上按程序标识放的 `~/Library/Application Support/com.anthropic.claudefordesktop` 和 `~/Library/WebKit/com.anthropic.claudefordesktop` 也整个搬进备份（里面是什么说不准，搬走不删，能搬回来）
- 不动的：
  - cam 给各账号单独开的桌面版配置（`~/.claude-accounts/desktop-profiles`），是 cam 的数据，重装桌面版后还能接着用
  - macOS 钥匙串里的 `Claude Safe Storage`（桌面版给登录加密用的钥匙，cam 里各账号的桌面版登录可能靠它解密）。要连它一起删加 `--keychain`（面板的确认框里有一个勾），删了那些号可能要重新登录
  - 注册表里所有用户共用的那部分（`HKLM`）、企业策略（`Policies`）、所有用户共用的快捷方式：cam 只动当前用户自己的
  - Claude Code 命令行和 `~/.claude`；账号和聊天记录（在 Anthropic 的服务器上）
- cam 里用默认数据目录的桌面版账号：数据搬走后这个号还在 cam 里，但要重新登录（清单里会写是哪个号）
- 卸完 cam 里不再有“桌面版正在用的号”，所以原来那个号也能移除了
- `--undo` 只在原处没有东西时搬回去：重装后桌面版又建了一份的，不覆盖，备份留着
- Windows 这部分是按别人整理的资料写的（商店包的名字、数据放哪），还没在真机上验过；每一步做完 cam 都回头看一眼还在不在，没卸掉的照实报

## 安装

```bash
cam env install            # 没装就用官方原生安装器装（curl -fsSL https://claude.ai/install.sh | bash，Windows 用 Anthropic 官方的 install.ps1）
cam env install --npm      # 改用 npm install -g @anthropic-ai/claude-code
cam env install --force    # 已经装了也重装，可用来升级
```

运行前会显示完整的安装命令并确认，非交互环境要加 `-y`。

## 清理缓存、退出登录、彻底清理

```bash
cam env clean                      # 预演：列出将删除的缓存和大小，不改任何东西
cam env clean --apply              # 删除可以重新生成的缓存（cache、statsig、shell-snapshots、debug 等）
cam env clean --logout --apply     # 同时退出 Claude Code 登录
cam env clean --purge --apply      # 把整个 Claude Code 配置移到备份目录，相当于全新安装
cam env clean --all                # 全部清掉（卸载 Claude Code + 卸载桌面版 + 彻底清理）要动什么：只列，不改任何东西
cam env clean --all --apply        # 确认后一次做完，最后列出还剩什么
```

- 默认只删一份固定名单里的缓存。会话记录（`projects/`）、`settings.json`、`CLAUDE.md`、commands / agents / skills / plugins、`~/.claude.json` 里的项目配置、cam 自己的数据目录都不动
- `--logout` 退出前先把当前账号的最新凭据存进 cam，之后 `cam switch` 能切回来；退出前的登录状态另外备份在 `backups/`
- `--all` 是“全部清掉”：想连程序一起卸干净再重装时用，不用分三处点。按顺序做 `cam env uninstall`（卸载每一份 Claude Code）、`cam desktop uninstall`（卸载桌面版，数据搬到备份）、`--purge`（当前登录先存进 cam，配置搬到备份，别处的中转设置清掉）、收尾（Windows 上两样程序都不在了，注册表里说不准是谁的 `HKCU\Software\Anthropic` 导出一份再删），最后自动跑一遍残留检查，把还剩的、要你自己处理的列出来。每一步用的就是各自那条命令的做法：哪一步没成照实写，后面的照做；搬走的配置和桌面版数据都能放回去（`cam env clean --restore`、`cam desktop uninstall --undo`）。有 `claude` 开着时不做。不动的：cam 自己的数据（各账号的登录都在，重装后 `cam switch` 就能切回来）、各个项目文件夹里的 `.claude/`、编辑器里的 Claude Code 插件、浏览器里的网站数据（后两样会在最后列出来）。面板上在“彻底清理…”的确认框里：“全部清掉（连程序一起卸）…”，点了先给清单，确认了才动，做的时候有进度卡。安装 cam 时也能选：电脑上已经有 Claude 的，安装脚本问一句“先全部清掉吗”（默认否），回答“是”做的就是这一条，清完接着装
- `--purge` 不删除，而是把 `~/.claude/`、`~/.claude.json`、它旁边的 `.claude.json.backup`、`.claude.json.bak-…`、`.claude.json.corrupted…`（Claude Code 自己留的备份、读坏时改名留下的那份）、老版本和别的装法用过的 `~/.config/claude`、`~/.config/claude-code`、`~/.cache/claude-code`（名字写死，`~/.config` 下面别的 `claude-xxx` 不碰）、Claude Code 的浏览器集成在各个浏览器里登记的清单（`NativeMessagingHosts/com.anthropic.claude_code_browser_extension.json`）、系统缓存目录里的 `claude-cli-nodejs`（MCP 服务器的日志这类；Windows 在 `AppData\Local` 下面）（macOS 还有钥匙串里的登录，和用 API Key 登录时存 Key 的那一条“Claude Code”：内容先存进备份，恢复时放回去；读不出来就不删）整个移到 `~/.claude-accounts/env-backups/<时间>-purge/`。要么整个搬走、要么一点不动：先改名（失败隔一秒再试几次），Windows 上目录里有文件开着改不了名时，先完整复制一份再删原来的（git 的只读文件去掉只读再删）；删到一半碰到真被锁住的文件（Claude 桌面版、编辑器插件、杀毒软件开着），就把删掉的补回去、原样恢复，告诉你是哪个文件，要恢复运行 `cam env clean --restore`（现在那份改名留着，加 `.before-restore-时间`；挪不开时把备份复制回去，不删东西）。这一步会带走会话记录和设置，所以会再确认一次（`-y` 跳过）
- 搬完配置，`--purge` 接着把别处还留着的中转设置也清掉，和 `cam env fix --all` 一样（环境变量、shell / PowerShell 配置文件、托管设置，包括一键清理默认不动的那几项；Windows 上要管理员权限的几项弹一次确认），先列出来再确认，改之前都备份；`--restore` 时一起改回去
- 有 `claude` 正在运行时拒绝执行，先退出它们，或加 `--force`
- 没装 cam 的电脑：仓库的 `extras/cleanup/` 里有两个不依赖 cam 的清理脚本（macOS 一个、Windows 一个），拷过去就能用，用法见那个文件夹里的 `README.md`

## 一键清理：第三方中转、API Key 这类设置（cam env fix）

用过第三方中转、或者照着教程设过 API Key 的电脑，`claude` 会优先用那些设置，切换账号看起来就“不生效”，或者请求发到了别处。`cam env fix` 把它们找出来，告诉你每一项设在哪个文件第几行、有什么影响，确认了再一起改：

```bash
cam env fix              # 列出要改什么，交互终端里问一句再改（非交互只列出来）
cam env fix --all        # 官方支持的用法（API Key、长期令牌、云厂商）也一起清理
cam env fix --apply      # 不问，直接改
cam env fix --undo       # 把上一次一键清理原样改回去
cam env fix --defaults   # 不清理，只看“Claude Code 默认开着的”那一组，能一键关的问一句再关
cam env fix --json       # 给脚本用（不含任何密钥）
```

- 查的地方：
  - `~/.claude/settings.json` 和 `settings.local.json`：它们的 `env`，以及 `apiKeyHelper`、强制用 API 登录的 `forceLoginMethod`、不是 Claude 的 `model`
  - 写在 shell 配置文件里的环境变量：zsh、bash、fish 的配置文件，Windows 上还有 PowerShell 的配置文件（“文档”的真实位置，挪到别的盘、被个人版或公司版 OneDrive 接管的都算；VS Code、ISE 里用的；所有用户共用的）
  - Windows 的用户和系统环境变量；cmd 每次打开自动运行的命令（注册表 `Command Processor` 的 `AutoRun`）和它调用的批处理文件里 `set` 的（只提示）
  - macOS 的 `launchctl`
  - `~/.claude.json` 里存的 `primaryApiKey`
  - 系统级的托管设置 `managed-settings.json`
  - 只在当前终端里有的变量
- 查哪些变量：
  - `ANTHROPIC_BASE_URL`：指向官方地址的不算
  - `ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_API_KEY`、`CLAUDE_CODE_OAUTH_TOKEN`、`ANTHROPIC_CUSTOM_HEADERS`
  - `CLAUDE_CODE_USE_BEDROCK` / `VERTEX` / `FOUNDRY`：开着的才算
  - 模型名被改成不是 Claude 的那几个模型变量
- 装了几份：
  - npm 在同一个目录里放的 claude、claude.cmd 算一份；nvm 链接过去的目录也算一份
  - 多份时留官方原生的，没有就留官方 npm 的；多出来的 npm 版用它旁边的 npm 卸掉
  - 实际运行的 claude 不是官方的（第三方包装）只提醒，不替你卸载
- 还有：Claude Code 有新版本就用 `claude update` 升级；装了 claude-code-router 时提醒一声；可以重新生成的缓存列在可选里，默认不清
- 跟着中转教程常一起设的：`NODE_TLS_REJECT_UNAUTHORIZED=0`（关掉了 HTTPS 证书校验，能一键去掉）、`DISABLE_AUTOUPDATER`（关掉了自动更新，官方支持的用法，可选）；`NODE_EXTRA_CA_CERTS` 指向的证书文件不在了也提醒
- 只提示、不替你改的：settings.json 里钩子（hooks）、状态栏（statusLine）要运行的程序找不到，MCP 服务器（`~/.claude.json` 的用户级和项目级、项目里的 `.mcp.json`）的命令找不到或 `.mcp.json` 写坏了，配置目录里有不归你的文件（用 sudo 跑过 claude，之后登录、切号写不进去；给出 `chown` 的命令）
- 怎么改：settings 文件只去掉那几项，别的设置原样留着；shell 配置文件里只自动注释“顶格、单独一行、只设这一个变量、不在函数和 if 里”的行（加上 `# [cam env fix 日期 注释掉]`，不删），和别的命令写在一起的、只对后面那条命令生效的前缀写法、函数里的只告诉你在哪一行，自己改；Windows 用户环境变量删掉后通知系统，新开的终端就拿不到了；`~/.claude.json` 只去掉 `primaryApiKey`
- 改之前把要动的文件原样存进 `~/.claude-accounts/env-backups/<时间>-fix/`，环境变量的原值也记下来，每做完一步记一次（中途断了也撤销得了）；这个目录只有你能读，只留最近 10 次。`--undo`：文件清理后没再改过就整份放回，改过就只把清理动过的那几处改回来，你后来的改动留着；文件权限照旧。卸载、升级、清缓存改不回去，撤销时会说怎么重新装
- 多装的 npm 版用 `npm uninstall -g --prefix <那一份的目录>` 卸载，卸完核对那份真的没了、要留的那份还在；管理面板里卸载、升级只提示（面板服务看到的 PATH 可能和你的终端不一样），到终端里跑 `cam env fix`。面板上点“确认清理”时会核对要改的东西和你看到的清单一样，不一样就让你重新看
- 要管理员权限的几项（Windows 系统环境变量、托管设置、所有用户共用的 PowerShell 配置）：Windows 上也能一键清理，攒到最后一起做，只弹一次“是否允许此应用对你的设备进行更改”，点“是”；点“否”就只是这几项不改，别的照常清理。撤销时同样弹一次。管理员那一步只肯改这几个变量和文件，文件刚被别人改过就不动。托管设置可能是公司 IT 统一下发的，归到默认不动的那组。macOS、Linux 上这几项只告诉你怎么用 sudo 改。有 `claude` 在运行时，卸载、升级、清缓存这几项先跳过（`--force` 照做），别的照改，正在跑的 `claude` 重开后才用新设置
- 只提示、不打分。官方支持的用法（API Key、`apiKeyHelper`、官方长期令牌、Bedrock / Vertex / Foundry）标成“提示”，和托管设置一起归到“默认不动的”，单独列出来；想用订阅账号、用 cam 切号时加 `--all`（面板里勾上）一起清理
- 管理面板的一键清理卡片里还有“彻底清理…”：同 `cam env clean --purge`，把整个 Claude Code 配置移到备份目录（相当于重装），别处的中转设置也一起清掉，先列出会移走什么、多大、还会清掉哪些设置，再点一次“确认彻底清理”才做（有 claude 在运行时不让点）；旁边的“恢复彻底清理前的样子”同 `cam env clean --restore`，把备份放回去、清掉的设置改回去，清理后新生成的那份改名留着（彻底清理刚做完的那张卡上也有这个按钮，不用再点一次“一键清理”去找）彻底清理每次都把整个配置留一份在 cam 的备份目录里、一直不删，会话记录多的话一份就有几个 GB。确认框里有两个勾选（默认都不勾）：“同时删掉以前留下的备份（N 份，共多大）”和“这次也不留备份：清掉的配置直接删除，恢复不了”，勾了的在点“确认彻底清理”时再问一次；不做彻底清理也可以单独点“删除备份（N 份，多大）…”。删备份只删 cam 备份目录里彻底清理自己留的那几份，一键清理的备份、别处的东西不碰；当前登录照旧先存进 cam，删了不影响切号。命令行：`cam env clean --purge --apply --drop-backups`（删以前的）、`--no-backup`（这次的也不留）、`cam env clean --drop-backups --apply`（只删备份）。
- 面板上点“一键清理”“确认清理”“确认彻底清理”时会显示做到哪一步、每步用了多久（做完收成一行，点开能看）。几处本来就慢的：联网查最新版本（连不上要等 6 秒，查过会记一会儿）；量整份配置和备份的大小（几个 GB 时先写“正在量大小…”，量完自己换上，不耽误点确认）；Windows 上要管理员确认的几项（确认框常常不跳到最前面，只在任务栏上闪，页面上会写“等你在 Windows 的确认框里点‘是’”，最多等 5 分钟）；彻底清理时有程序开着配置里的文件、改名搬不动，要整个复制过去再删（页面上会写正在复制）。觉得卡的时候看是哪一步在转
- 有 claude 还开着时“确认彻底清理”点不了（开着的会把配置又写回来）。确认框里会写是哪几个：哪个项目（文件夹）、从哪个程序里开的（VS Code、Cursor、Claude 桌面版、Windows 终端、PowerShell 窗口、tmux…，认不出就不写）、多久前开的、pid。把它退掉（在它的窗口里输入 `/exit` 或者关掉那个窗口），页面每隔几秒自己重新查，退干净了按钮就能点；也可以点“替我结束它…”，问过一次以后由 cam 结束（Windows 上连它开的子程序一起）。结束了又出现的，多半是开它的程序（VS Code 的插件、Claude 桌面版、聊天机器人）又把它开起来了，先退那个程序；一直结束不掉的，可能是用管理员身份开的，要自己去关。面板要是从某个 claude 里面启动的（让 Claude Code 替你运行了 `cam serve`），那一个 cam 不替你结束：自己退掉它，面板跟着关了就在终端里重新运行 `cam serve`。进程查不出来时（PowerShell 被拦这类），勾“我已经把所有 claude 都退掉了，照样清理”才能点。卸载、恢复被拦下时，提示里也写着是哪几个
- 入口：`cam doctor` 的“本机 Claude Code”一节、管理面板环境页的“一键清理”按钮、菜单栏 / 托盘菜单“更多 → 一键清理环境…”（开一个终端跑 `cam env fix`）、安装脚本发现能清理的项时问一句（默认不改，`--yes` 时也不改）
- 清单最后单独有一组“Claude Code 默认开着的”（面板上是一键清理下面单独一张卡）：不是问题、不算分，和登录、切号没关系，只是让你知道有这回事、这台电脑上现在开着没有、想关怎么关。一共五样：
  - 替你起草反馈报告（Claude-drafted feedback）：草稿只存在本机，你点了发送才会发出去
  - 使用数据上报（遥测）：关掉以后功能开关也不再从服务器取，从别的设备远程发起、在这台电脑上跑的会话可能接不了
  - 自动更新、对话快满时自动压缩上下文（Auto-compact）：只说明，不替你关
  - 有些小任务（WebFetch 读网页、prompt 类型的钩子）用小而快的模型，不是你选的主模型：只说明
  - 前两样可以一键关：`cam env fix --defaults`（面板上那张卡自己的按钮），往 `~/.claude/settings.json` 里写 `feedbackDrafts: "off"` 和 `env` 里的 `DISABLE_TELEMETRY=1`，别的设置不动；和清理分开做，`cam env fix --apply` 不会动它们。同样先备份，`--undo` 改回去；关了之后你又改过的那一项留着不动。已经关了的（settings.json、托管设置、当前环境变量里）标成“已关”；管理员下发的设置定了的不替你改。只看托管设置和用户的 settings.json，各个项目自己的设置看不到。设置名对着 Claude Code 2.1.337 核过
