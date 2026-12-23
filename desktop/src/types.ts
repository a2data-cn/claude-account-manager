export type Kind = "claude_code" | "claude_desktop" | "claude_web" | "api";

export interface Window5 {
  utilization: number;
  resets_at: string | null;
}

export interface Usage {
  source?: string;
  fetched_at?: string;
  checked_at?: string;
  cache_stale?: boolean;
  cache_status?: "ok" | "missing" | "expired" | "ambiguous" | "unsupported_compression";
  cache_org_uuid?: string;
  notice?: string;
  error?: string | null;
  five_hour?: Window5 | null;
  seven_day?: Window5 | null;
  seven_day_opus?: Window5 | null;
  seven_day_sonnet?: Window5 | null;
  models?: ModelWindow[]; // 按模型单独计的周额度，例如“7 天 · Fable”
  breakdown?: { key: string; name: string; percent: number }[]; // 7 天额度花在了哪里
  local?: { at: string; windows: Record<string, LocalWindow> } | null; // 本机记录里当前各窗口用了多少，键是窗口名或模型名
  cost_month_usd?: number | null;
  key_valid?: boolean;
  key_error?: string;
}

export interface ModelWindow extends Window5 {
  name: string;
}

/** 本机 Claude Code 记录里某个额度窗口的用量；tokens 不含缓存读取，cost_usd 按 API 价折算 */
export interface LocalWindow {
  tokens: number;
  cost_usd: number;
  messages: number;
}

export interface Manual {
  plan?: string | null;
  expires_at?: string | null;
  auto_renew?: boolean | null;
  cycle?: "monthly" | "yearly" | null;
  price?: string | null;
  note?: string | null;
  app_mode?: boolean | null;
}

export interface Account {
  id: string;
  kind: Kind;
  label: string | null;
  email: string | null;
  plan: string | null;
  plan_display: string | null;
  org_name: string | null;
  rate_limit_tier?: string | null; // 例如 default_claude_max_20x
  manual: Manual | null;
  usage: Usage | null;
  is_active: boolean;
  /** claude_desktop：default 表示绑定本机已有的 Claude 登录，否则是独立配置目录 */
  desktop_profile?: string | null;
  days_left: number | null;
  /** claude_code：这份登录本身什么时候到期（约 30 天一次，Claude Code 自动续期不会延长，到期要重新登录）；老版本存的没有 */
  login_expires_at?: string | null;
  /** 离登录到期还有几天（向上取整），0 是已经到期 */
  login_days_left?: number | null;
  api_key_hint?: string | null;
  has_admin_key?: boolean;
  has_session_key?: boolean;
  last_switched_at?: string | null;
  health?: AccountHealth; // 后端算的健康状态：正常 / 注意 / 异常，附原因和修复建议
  /** claude_desktop：客户端开着的是不是这个号；本机记录里的登录（cam 只读本机文件，服务端作废的看不出） */
  desktop?: { running: boolean; login: "yes" | "expired" | "no" | "never" | "unknown"; login_expires: string | null } | null;
  /** 每天的最高用量：日期（本地）→ [5 小时 %, 7 天 %]，最近 30 天，后台刷新时记的 */
  usage_days?: Record<string, [number | null, number | null]> | null;
  /** 7 天额度的节奏（后端按采样点算的，见 Pace），没有 7 天额度时为 null */
  pace?: Pace | null;
  /** 接口给的订阅信息；subscription_expires_at 是没手动填到期日时用的到期时间 */
  auto?: { subscription_expires_at?: string | null } | null;
  /** claude_code：最近 days 天用过的出口地区（地区代码，最近用的在前）和最近一次的时间；环境页“各账号”卡用。旧版后台没有 */
  recent_regions?: { days: number; locs: string[]; last_at: string | null } | null;
  /** 上次出问题的现场摘要：什么时候、什么问题、当时的出口 */
  last_incident?: { at: string; text: string; loc?: string | null; ip?: string | null; org?: string | null } | null;
}

/** 7 天额度的节奏（usage_pace）：时间都是 Unix 秒。state：out 重置前就用完 / ok 用不完 / full 用满了 / null 窗口刚开始还不好估 */
export interface Pace {
  start: number;
  resets_at: number;
  used: number;
  even: number; // 照匀速现在应该用到的百分比
  ahead: boolean;
  basis: "recent" | "window" | null; // 速度按最近一天的采样点，还是按这个窗口开始以来的平均
  per_day: number | null;
  state: "out" | "ok" | "full" | null;
  out_at: number | null;
  early_secs: number | null;
  left: number | null; // 用不完时重置那一刻大约还剩百分之几
}

/** GET /api/usage-samples：每个有 7 天额度的号的节奏和画线用的点 [[秒, 7 天 %], …] */
export interface UsageSamples {
  now: number;
  accounts: Record<string, { pace: Pace; points: [number, number][] }>;
}

/** Claude 桌面版：装没装、版本、开着没有（running 为 null 是查不出来）、开着的是哪个号（account）、开着的实例都看得出用的哪个目录（known） */
export interface DesktopApp {
  installed: boolean;
  version: string | null;
  running: boolean | null;
  account: string | null;
  known: boolean;
}

export interface HealthIssue {
  kind: string; // no_credentials / wrong_owner / login_invalid / session_invalid / key_invalid / pending_login / stale / live_expired / network / usage_error / expired
  level: "info" | "warn" | "error";
  text: string;
  advice: string;
  detail: string | null; // 原始报错
  steps?: string[]; // 登录已失效、访问被拒绝才有：一步步怎么办
}

export interface AccountHealth {
  level: "ok" | "info" | "warn" | "error";
  label: string;
  issues: HealthIssue[];
}

/** /api/state 里的 sessions：几个会话开着、有没有在执行的、几个在回答（看不出是哪个时为 null）、几个等你确认、红绿灯那句话 */
export interface SessionsBrief {
  count: number;
  busy?: boolean;
  answering?: number | null;
  waiting?: number;
  text?: string;
}

/** 会话页的一行（/api/sessions） */
export interface SessionRow {
  id: string;
  pid: number;
  state: "busy" | "waiting" | "idle";
  matched: "registry" | "hook" | "cwd" | "newest" | "guess" | null;
  /** 状态从哪来：Claude Code 自己记的 / cam 的钩子记的 / 按记录文件和 CPU 猜的 */
  state_by: "claude_code" | "hook" | "guess";
  project?: string;
  cwd?: string | null;
  login?: string | null;
  login_text?: string | null;
  account_id?: string | null;
  account?: string | null;
  model?: string | null;
  started_at?: string | null;
  last_active?: string | null;
  turns?: number | null;
  context_used?: number | null;
  context_window?: number;
  window_exact?: boolean;
  cache_hit?: number | null;
  health?: "ok" | "high" | "full" | null;
  has_transcript?: boolean;
}

export interface SessionsView {
  known: boolean;
  count: number;
  answering: number;
  waiting: number;
  hooks?: boolean;
  sessions: SessionRow[];
}

/** 上下文组成里的一项（按记录估的） */
export interface CompItem {
  cat: "chat" | "files" | "tools" | "images";
  key: string;
  name: string;
  detail: string;
  count: number;
  tokens: number;
}

export interface SessionDetail {
  session: SessionRow;
  composition: {
    total: number;
    exact: boolean;
    scaled: boolean;
    since_compact?: boolean;
    window?: number;
    window_exact?: boolean;
    categories: Record<"chat" | "files" | "tools" | "images" | "other", number>;
    items: CompItem[];
    item_count: number;
  } | null;
}

export interface State {
  version: string;
  backend: string;
  host: string;
  platform: string;
  accounts: Account[];
  generated_at: string;
  warning?: string | null; // 后端提醒，比如凭据和 ~/.claude.json 对不上
  pending_switch?: PendingSwitch | null; // 已记录、等 claude 会话结束后由后台执行的切换
  region?: RegionInfo | null; // 后台上次检测到的出口地区，只用于提示
  risks?: ServiceCheckItem[]; // 后台缓存算出的风险提示（出口不支持 / 出口变化 / 时区 / 时钟 / 官方状态页 / 账号多地区…），只提醒不拦
  risk_score?: RiskScore | null; // 据 risks 算的环境风险评分
  risk_log?: RiskLog | null; // 环境评分最近是怎么变的（后台每次环境检测后分数变了就记一笔）
  exit_log?: ExitLog | null; // 出口记录：这台电脑测到过的出口，按 IP 去重（旧版后台没有）
  risk_rules?: RiskRules | null; // 扣分规则：每个信号扣几分，哪些只提醒不扣分（后台按实际扣分的那张表给的）
  regions?: RegionsInfo | null; // 支持地区卡：Anthropic 支持的国家和地区名单、说明（旧版后台没有）
  sessions?: SessionsBrief | null; // 本机开着的 claude 会话：几个、有没有在执行、几个在回答 / 等你确认（标题旁的红绿灯用）
  removed?: { logged_out: boolean; running: number; message: string }; // 只在移除账号那一次的回话里：退没退出 Claude Code 的登录、还有几个会话开着
  attention?: { count: number; text: string; since?: string | null } | null; // Claude Code 弹着权限确认在等你（cam 的钩子记的）
  desktop_app?: DesktopApp | null; // 有桌面版的号时才有
}

/** 环境风险评分：满分 100，≥90 低 / 70–89 中 / <70 高。只是把提醒汇总成一个数 */
export interface RiskScore {
  score: number;
  grade: "low" | "medium" | "high";
  label: string;
  advice: string;
}

/** 一次分数变化里多出来 / 没有了的一条扣分项 */
export interface RiskLogItem {
  kind?: string | null;
  text: string;
  points: number;
}

/** 环境评分的一次变化：at 为 null 是后台还没来得及记的（现在的分数和最后记的那一笔不一样） */
export interface RiskChange {
  at: string | null;
  score: number;
  grade: "low" | "medium" | "high";
  prev: number; // 变之前的分数
  added: RiskLogItem[];
  removed: RiskLogItem[];
  exit_note: string; // 这两次之间出口换了的那一句，没换是空的
}

/** 一种检查怎么测的：管哪几种提醒、怎么测、判断的依据（对着 Anthropic 公布的东西 / 本机实测 / 经验判断）、
 *  什么时候测（exit 跟着出口检测 / env 环境检测时读本机 / live 每次现算 / service 点“重新检测”时才测） */
export interface RiskMethod {
  kinds: string[];
  name: string;
  how: string;
  basis: "official" | "measured" | "judgement";
  when: "exit" | "env" | "live" | "service";
}

export interface RiskRules {
  rules: { points: number; text: string }[]; // 扣得多的在前
  notices: string[]; // 只提醒、不扣分的
  methods?: RiskMethod[]; // 每种检查怎么测的（评分卡每一行展开看）
}

export interface RiskLog {
  since: string | null; // 从什么时候开始记的；还没记过是 null
  changes: RiskChange[]; // 新的在前
}

/** 出口记录里的一个 IP：哪几处看到过（claude.ai / API / 续登录）、现在哪几处看到的是它 */
export interface ExitRow {
  ip: string;
  loc: string | null;
  hosts: string[]; // claude.ai 在前
  now_hosts: string[]; // 不是当前出口就是 []
  first_at: string | null;
  at: string | null;
  times: number;
  org: string | null;
  city: string | null;
  ip_type: string | null;
  accounts: string[]; // 当时在用的账号的名字
}

export interface ExitLog {
  since: string | null; // 从什么时候开始记的；还没记过是 null
  total: number; // 一共几个 IP（rows 只带最近几个）
  rows: ExitRow[]; // 最近测到的在前
  day: { hours: number; ips: number; locs: number }; // 最近 24 小时测到过几个 IP、几个地区
  split: boolean; // 现在几处看到的出口 IP 不一样（代理按域名分流）
  moves?: { host: string; at: string | null; from_ip: string; from_loc: string | null; to_ip: string; to_loc: string | null }[]; // 哪一处的出口什么时候从哪个 IP 换到了哪个，新的在前（旧版后台没有）
  via?: { proxy: string[]; tunnel: string | null }; // 本机和出口之间：设的代理（密码遮掉）、接管整机流量的 VPN 接口名（上次环境检测时读的）
  dest?: { relay: string | null; mcp: { name: string; host: string }[] }; // 另外会去的地方：第三方中转的主机名、远程 MCP 服务器（只有主机名）
  // 上次出口检测每一处问得怎么样（claude.ai 在最前面）：state 是 ok 问到了 / noinfo 测不了（不在 Cloudflare 后面）/ down 没连上；colo 是 Cloudflare 入口机房，ms 是延迟
  links?: { host: string; kind: "anthropic" | "relay" | "mcp"; name: string | null; state: "ok" | "noinfo" | "down"; ip: string | null; loc: string | null; colo: string | null; ms: number | null }[];
}

export interface PendingSwitch {
  account: string;
  label: string;
  reason: "manual" | "rule";
  at: string;
  message: string;
}

/** POST /api/accounts/{id}/switch 的返回；有会话在跑且没给 mode 时 choice_required 为 true */
export interface SwitchResult {
  ok: boolean;
  message: string;
  changed?: boolean;
  deferred?: boolean;
  choice_required?: boolean;
  running_claude?: number;
  account?: string;
  label?: string;
  risks?: ServiceCheckItem[]; // 切换时的风险提醒（warn / bad），不影响切换本身
}

export interface ServiceCheckItem {
  kind?: string; // summary / dns / region / isp / ip_origin / ipv6 / dns_servers / api / web / proxy / vpn / region_change / region_mismatch / proxy_ip / tor_exit / ipv6_mismatch / dns_resolver / warp / clock / status / timezone / locale / account_regions / accounts / device / scope
  level: "ok" | "bad" | "warn" | "info";
  text: string;
  advice: string; // 这意味着什么 / 建议怎么做，可能为空
  points?: number; // /api/state 的 risks 里才有：这一条从环境评分里扣几分
  lines?: string[]; // 这一条带的小清单，一条一行（本机设置的前几条）
  notice?: boolean; // 关注项：Anthropic 那边的状况（官方状态页的公告、限流、过载、服务端错误），标出来但不扣分
  score?: number; // 只有 summary 项有：实测后的评分和档位
  grade?: "low" | "medium" | "high";
}

export interface RegionInfo {
  loc: string | null;
  loc_name?: string | null; // 出口地区的中文名（名单里有的才有）
  ip?: string | null;
  asn?: number | string | null; // 出口 IP 的 ASN 号
  reg_loc?: string | null; // 出口 IP 的注册国（和 loc 不同就是广播 IP）
  reg_loc_name?: string | null;
  status: "supported" | "unsupported" | "unknown" | null; // null = 还没检测过
  checked_at: string | null;
  env_at?: string | null; // 本机设置上一次是什么时候读的（出口没查到的那几次也会读）
  message: string;
  advice: string;
  warp?: boolean; // 请求经过了 Cloudflare WARP / Zero Trust
  prev_loc?: string | null; // 上一次检测到的不同出口地区（24 小时内变过）
  changed_at?: string | null;
  org?: string | null; // 出口 IP 的运营商
  plain_http?: boolean | null; // 没加密的网页有没有被中途改动：true 没被改，false 被改了，null 没测
  wifi?: { ssid?: string | null; security: "open" | "wep" | "wpa" } | null; // 连着的 Wi-Fi 加没加密；有线、没查到是 null
  cc_settings?: number | null; // 本机的 Claude Code 设置里有几项要留意（第三方中转、API Key、多装的 claude）：0 查了没有，null 没查（桌面版引擎不查）
  domains?: { host: string; ip?: string | null; loc: string; status: "supported" | "unsupported" }[]; // Claude Code 用的 API、续登录的地址各自看到的出口
  city?: string | null;
  ip_type?: "residential" | "hosting" | "proxy" | "tor" | "mobile" | null; // 数据库判定的 IP 类型，null = 数据源没有标记
  meta_source?: string | null; // 运营商信息来自哪家（ipapi.is / ipinfo.io / Cloudflare / ip-api.com），界面上注明来源
  lookup_mode?: "auto" | "ip-api" | "off" | null; // 检测时的外部 IP 查询设置
  failed_at?: string | null; // 最近一次检测没连上的时间；有它时上面留着的是以前查到的出口
  fail_count?: number; // 连续几次没连上
}

/** GET / PUT /api/privacy：外部 IP 查询设置和会访问哪些服务 */
export interface PrivacyInfo {
  ip_lookup: "auto" | "ip-api" | "off";
  modes: { value: string; label: string; title?: string; desc?: string }[];
  env_override: boolean;
  has_ipapi_key: boolean;
  has_ipinfo_token: boolean;
  meta_ttl_hours: number;
  sources: { name: string; what: string; group?: "anthropic" | "third"; warn?: boolean }[];
  history: { accounts: number; checked_at: string | null };
}

export interface LocalRow {
  date: string;
  account_id: string;
  input: number;
  output: number;
  cache_write: number;
  cache_read: number;
  messages: number;
  cost_usd?: number; // 按 API 价折算
}

/** 本机用量里的一组数：四种 tokens、消息条数、按 API 价折算的金额 */
export interface UsageRec {
  input: number;
  output: number;
  cache_write: number;
  cache_read: number;
  messages: number;
  cost_usd: number;
}

/** /api/local-usage?range=…：管理面板“本机 Claude Code 消耗”。buckets 是按顺序的柱子（含空的），series 只列有数的 */
export interface LocalReport {
  range: "today" | "7" | "30" | "all";
  unit: "hour" | "day" | "week" | "month";
  start: string;
  buckets: string[];
  series: (UsageRec & { bucket: string; account_id: string })[];
  model_series: (UsageRec & { bucket: string; model: string })[];
  totals: UsageRec & { sessions: number; cache_hit: number | null };
  accounts: (UsageRec & { account_id: string; sessions: number; top_model: string | null })[];
  model_totals: (UsageRec & { model: string; sessions: number; top_account: string | null })[];
  /** 最近 days 天 星期几（周一 = 0）× 钟点 的消息条数 */
  heatmap: { metric: "messages"; days: number; start: string; cells: number[][] };
}

export interface Settings {
  server_enabled: boolean;
  lan: boolean;
  port: number;
  auto_refresh_min: number;
}

export interface ServerInfo {
  running: boolean;
  port?: number;
  lan?: boolean;
  urls: string[];
  settings: Settings;
}

export type WindowKey = "five_hour" | "seven_day" | "seven_day_opus" | "seven_day_sonnet";

/** 检测进度里的一步（GET /api/progress?run=…）：只有步骤名和状态，不带检测到的内容 */
export interface CheckStep {
  key: string;
  label: string;
  /** wait 在等 / run 在做 / ok 做完 / fail 没连上、没查到 / timeout 超过时限没等到 / skip 这次不用做 */
  state: "wait" | "run" | "ok" | "fail" | "timeout" | "skip";
  ms: number | null;
  note: string;
}
export interface CheckProgress {
  steps: CheckStep[];
  done: boolean;
  ms: number;
}

/** 支持地区卡用的名单和说明（代码都是 ISO 3166-1 两位字母） */
export interface RegionsInfo {
  supported: string[]; // Anthropic 官方名单里的国家和地区
  dependencies: string[]; // 支持国家的海外属地，按所属国家算
  unsupported: string[]; // 不在名单里的（卡上列出来）
  notes: string[]; // 几条说明
  checked: string; // 哪个月对着官方名单核对的
  url: string; // 官方名单的地址
}
