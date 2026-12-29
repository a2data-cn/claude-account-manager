# 数据、隐私和安全

[← 回到 README](../README.md) · [全部命令](commands.md)

这一页讲：数据存在哪、cam 会往哪些地址发请求、环境检测用到的外部服务怎么关，以及哪些功能故意没做。

## 数据与安全

- 所有数据存在 `~/.claude-accounts/`（可用 `CAM_HOME` 改位置），目录权限 700、凭据文件权限 600，不上传任何地方
- 网络请求只发往 `api.anthropic.com`（用量、资料）、`platform.claude.com` / `console.anthropic.com`（续登录），以及你主动填了 sessionKey 时的 `claude.ai`。服务检查和后台的出口地区记录另外会访问哪些服务，见下面"隐私与数据源"，可以关闭；这些请求只带出口 IP，不带任何账号信息。账号的使用地区记录、这台电脑测到过的出口记录（网页版、API、续登录各自看到的出口 IP）和环境评分的变化记录只存在本机 `accounts.json` 里，`cam risk --clear-history` 可清除。`cam env install` 会运行 Anthropic 官方安装器（从 `claude.ai` 下载），或者用 npm 安装。`cam update` 只在你运行（或在菜单栏、面板里点）时访问代码仓库（`git fetch`）。`cam doctor` 另外会读官方状态页（`status.claude.com` / `status.anthropic.com`）和 Claude Code 官方安装器的版本号（`downloads.claude.ai`；npm 装的查 npm 源 `registry.npmjs.org` 或你在 `~/.npmrc` 里设的镜像，只取版本号），不带任何账号信息；`--offline` 时都不访问
- 用量和资料接口是 Claude Code 自己在用的接口，并非公开 API，Anthropic 改动后可能需要更新本工具；拿不到数据时界面会显示原因，不影响切换
- 删除账号时凭据会移到 backups 目录，不直接销毁
- 只有确认了"当前这份登录是谁的"才会存进对应账号：refresh token 和某个账号保存的一致，或者联网核对过。离线、或者 access token 已过期又换过 refresh token 时核对不了，就先暂存（`secrets/_pending-live.json`），不往任何账号里写，界面上会提示；联网后或切换时核对清楚再归档。这样旧会话写回的别人的 token 不会被存错账号

## 隐私与数据源

环境检测只发送这台电脑的**出口 IP**，不发送任何账号、邮箱或凭据。会访问哪些服务取决于"外部 IP 查询"设置：

| 设置 | 会访问 | 说明 |
|---|---|---|
| 关闭 `off` | `claude.ai/cdn-cgi/trace`、`status.claude.com` | 只看出口国家和官方状态，不查运营商、IP 类型、IPv6、注册国 |
| 自动 `auto`（默认） | 上面两个，加 `www.cloudflare.com/cdn-cgi/trace`（claude.ai 两秒内没回音或连不上时才问）、`cp.cloudflare.com/generate_204`（明文的 http，看没加密的网页有没有被中途改动，只取一个空白页）、`api.ipapi.is` → `ipinfo.io` → `speed.cloudflare.com`（按顺序，第一个查到的为准）、`rdap.org`、`1.1.1.1` 和 Cloudflare IPv6 | 都可以商用。ipapi.is 免费注册 key 每天 1000 次、带机房 / VPN / Tor 标记（官方写明可商用）；不配 key 每天 30 次、不带标记。ipinfo.io 免费版可商用但要求注明来源，界面上会写"数据：ipinfo.io" |
| 加上 ip-api `ip-api` | 自动的那些，并优先用 `ip-api.com` | ip-api.com 免费接口**仅限非商业用途**、只有 http，个人自用才选 |

设了第三方中转（`ANTHROPIC_BASE_URL`）或配了远程 MCP 服务器时，“自动”和“加上 ip-api”两档还会问这些地址的 `/cdn-cgi/trace`，看它们看到的出口 IP：只发一个不带账号信息的请求，不带配置里的密钥；本机、内网的地址不问；选“关闭”时不问。

`cam serve` 的面板里“浏览器这一侧”的“WebRTC 地址”是另一回事：点了“测一下”，才由你的浏览器（不是 cam）问一次 `stun.cloudflare.com`（一个 UDP 请求，不带账号信息），看网页能通过 WebRTC 看到哪个地址；结果只显示在页面上，不保存。选“关闭”时没有这个按钮。

出口 IP 没变时，运营商这些信息一天只查一次，第三方请求很少。这些第三方查询同时进行，合起来最多等 8 秒：到点还没答的那几项这次空着，不拖着出口地区和评分。

```bash
cam risk --ip-lookup off          # 关闭外部 IP 查询（auto / ip-api / off）
cam risk --ipapi-key 你的key       # 配 ipapi.is 的 key（空字符串删除），--ipinfo-token 同理
cam risk --clear-history          # 清除缓存的出口信息、出口记录、环境评分的变化记录和每个账号的使用地区记录
cam risk                          # 查看当前设置和会访问哪些服务
```

要单独复制其中一条：[命令速查 · 环境评分和支持地区](commands.md#环境评分和支持地区)

管理面板和桌面版的"设置"页里"隐私与数据源"也能改。key 存在数据目录的 `secrets` 里，不进 `accounts.json`，不显示在任何界面。环境变量 `CAM_IP_LOOKUP`、`CAM_IPAPI_IS_KEY`、`CAM_IPINFO_TOKEN` 优先于保存的设置。

**给客户用时**：建议每台电脑各注册一个免费的 ipapi.is key（一个 key 每天 1000 次，多台共用会不够），或者你买付费版统一配置；不想把出口 IP 发给第三方的客户，设成 `off` 就行，出口地区和官方名单检测照常。

## 故意没做的功能

额度满了自动换下一个号的功能**没有做**。官方条款没有明确禁止一个人拥有多个账号，但明确禁止：把账号给别人用或分享登录信息（消费者条款第 2 条）、转售或代理给别人用、被封后换号继续用、为躲避检测开多个号（使用政策 Do Not Abuse Our Platform）。“一个号额度用完马上换下一个”条款没有直接点名，但可能被认定为绕过系统或防护措施（消费者条款第 3 条），由 Anthropic 判定。所以工具只负责提醒，换不换由你一键决定。需要更多额度，官方方式是升级 Max、开额外用量，或用 API 按量计费。
