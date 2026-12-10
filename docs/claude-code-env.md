# Claude Code 本身：安装、卸载、清理

[← 回到 README](../README.md) · [全部命令](commands.md)

这一页讲：用 cam 安装、卸载、重装这台电脑上的 Claude Code，清理缓存，一键清理第三方中转、API Key 这类设置，以及卸载、清理之后查还剩什么（残留检查）。升级 Claude Code 见 [更新](install.md#更新) 里的“Claude Code 本身”。

所有会改东西的命令默认只列出来，确认了才做。下面每组命令放在一个代码块里方便对照；要单独复制其中一条，看 [命令速查 · Claude Code 本身](commands.md#claude-code-本身)。

## 卸载

```bash
cam env uninstall          # 卸载本机的 Claude Code：先列出每一份（官方原生 / npm / Homebrew）和怎么卸，确认后卸；配置（~/.claude）不动
cam env uninstall --reinstall   # 卸完再用官方安装器装一份（不依赖 Node.js；npm、Node 出问题时用这个）
```

- 官方安装器装的：删掉 `~/.local/bin/claude` 和 `~/.local/share/claude`（Windows 上是 `%USERPROFILE%\.local\bin\claude.exe` 和 `%USERPROFILE%\.local\share\claude`），连安装器另外留下的两个小文件夹 `~/.local/state/claude`（版本锁）、`~/.cache/claude`（下载新版本用的）一起删（官方的卸载说明没提这两个；里面有别的东西时不动）；程序已经不在了（手动删过、卸到一半）、这几个文件夹还留着的，也列出来、能卸；npm 装的：用 `npm uninstall -g --prefix <那一份的目录>` 指明是哪一份；Homebrew 装的：`brew uninstall --cask claude-code`；第三方包装和看不出怎么装的不替你卸，说在哪
- 有 `claude` 在运行时不卸（`--force` 照做）。管理面板环境页的“Claude Code 版本”卡片上也有“卸载…”“重新安装（官方）”（没装时是“安装”），点了先列出来再确认
- 环境页最下面有“常用命令”折叠栏：cam 和 Claude Code 的安装、升级、卸载、清理命令，还有一组 Anthropic 官方的写法（不经过 cam：`curl -fsSL https://claude.ai/install.sh | bash` / Windows 的 `irm https://claude.ai/install.ps1 | iex`、npm、Homebrew、`claude update`、`claude doctor`），按这台电脑的系统给，点一下就复制

## 残留检查

```bash
cam env leftovers          # 卸载、彻底清理之后，这台电脑上还剩什么和 Claude 有关的；只看，不改任何东西
cam env leftovers --json   # 给脚本用（只有路径和名字）
```

- 分三块列出来：
  - cam 能清的，每条写着用哪条命令：还在的 Claude Code 程序（`cam env uninstall`）、配置 `~/.claude` 和 `~/.claude.json`（`cam env clean --purge --apply`）、macOS 钥匙串里的登录、还没清的中转 / API Key 设置（`cam env fix --all`）、彻底清理留下的备份（`cam env clean --drop-backups --apply`）；macOS 和 Windows 上还有 Claude 桌面版的程序和数据（`cam desktop uninstall`，见下面“卸载 Claude 桌面版”）、卸载桌面版时搬走的数据备份
  - 要你自己删的，cam 只列出来、不动：编辑器里的 Claude Code 插件（VS Code、Cursor、Windsurf 这一类和 JetBrains 的；插件还装着的话 `~/.claude` 会被它重新建出来）、cam 卸不了的那部分 Claude 桌面版（Linux 上的、看不出怎么装的，和它别处的数据）、macOS 钥匙串里的 `Claude Safe Storage`、Windows 注册表里的 `claude://` 链接关联、Windows 服务 `CoworkVMService`（桌面版的 Cowork 功能装的，cam 不动系统服务）、一键清理不管的那些名字带 ANTHROPIC / CLAUDE 的环境变量（Windows 用户和系统的）、shell / PowerShell 配置文件里还提到 claude / anthropic 的行（别名这类）、Windows 凭据管理器里名字带 claude / anthropic 的条目、不是官方装的 claude
  - 没查的：浏览器里 claude.ai、claude.com、anthropic.com 的网站数据（Chrome 打开 `chrome://settings/content/all`、Edge 打开 `edge://settings/content/all` 搜 claude 和 anthropic 删掉；Safari 在 设置 → 隐私 → 管理网站数据），各个项目文件夹里的 `.claude/`、`CLAUDE.md`、`.mcp.json`（写在项目里的设置，跟着项目走）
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
  5. 卸成了：macOS 上再删缓存、日志、偏好设置（`~/Library/Caches`、`Logs`、`Preferences` 里它的那几样，能再生）
- 不动的：
  - cam 给各账号单独开的桌面版配置（`~/.claude-accounts/desktop-profiles`），是 cam 的数据，重装桌面版后还能接着用
  - macOS 钥匙串里的 `Claude Safe Storage`（桌面版给登录加密用的钥匙，cam 里各账号的桌面版登录可能靠它解密）。要连它一起删加 `--keychain`（面板的确认框里有一个勾），删了那些号可能要重新登录
  - Windows 的系统服务和注册表：还在的话残留检查会列出来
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
```

- 默认只删一份固定名单里的缓存。会话记录（`projects/`）、`settings.json`、`CLAUDE.md`、commands / agents / skills / plugins、`~/.claude.json` 里的项目配置、cam 自己的数据目录都不动
- `--logout` 退出前先把当前账号的最新凭据存进 cam，之后 `cam switch` 能切回来；退出前的登录状态另外备份在 `backups/`
- `--purge` 不删除，而是把 `~/.claude/`、`~/.claude.json`、老版本留在它旁边的 `.claude.json.backup`、系统缓存目录里的 `claude-cli-nodejs`（MCP 服务器的日志这类；Windows 在 `AppData\Local` 下面）（macOS 还有钥匙串里的登录）整个移到 `~/.claude-accounts/env-backups/<时间>-purge/`。要么整个搬走、要么一点不动：先改名（失败隔一秒再试几次），Windows 上目录里有文件开着改不了名时，先完整复制一份再删原来的（git 的只读文件去掉只读再删）；删到一半碰到真被锁住的文件（Claude 桌面版、编辑器插件、杀毒软件开着），就把删掉的补回去、原样恢复，告诉你是哪个文件，要恢复运行 `cam env clean --restore`（现在那份改名留着，加 `.before-restore-时间`；挪不开时把备份复制回去，不删东西）。这一步会带走会话记录和设置，所以会再确认一次（`-y` 跳过）
- 搬完配置，`--purge` 接着把别处还留着的中转设置也清掉，和 `cam env fix --all` 一样（环境变量、shell / PowerShell 配置文件、托管设置，包括一键清理默认不动的那几项；Windows 上要管理员权限的几项弹一次确认），先列出来再确认，改之前都备份；`--restore` 时一起改回去
- 有 `claude` 正在运行时拒绝执行，先退出它们，或加 `--force`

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
