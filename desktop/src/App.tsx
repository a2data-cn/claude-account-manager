import { Fragment, createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { Ico, IconSvg } from "./components/Icon";
import { api, command, inTauri, onEvent } from "./api";
import { copyText } from "./clipboard";
import { ago, fmtTime } from "./format";
import { AccountDetail, AccountTile, PlanChip, loginInfo, nameOf, reloginCmd } from "./components/AccountCard";
import { SummaryBar, type Points } from "./components/Pace";
import {
  AddDialog,
  ConfirmDialog,
  EditDialog,
  RemoveDialog,
  SwitchChoiceDialog,
  type AddValues,
  type ConfirmAsk,
  type EditValues,
  type SwitchChoice,
} from "./components/Dialogs";
import { LocalUsage } from "./components/LocalUsage";
import { Sessions } from "./components/Sessions";
import { maskMail, setPref, usePrefs } from "./prefs";
import { PhoneAccess } from "./components/PhoneAccess";
import { Privacy } from "./components/Privacy";
import { ThemeToggle } from "./components/ThemeToggle";
import { AccountVault, type VaultWaitFor } from "./components/AccountVault";
import type { VaultState } from "./vault";
import { Rules } from "./components/Rules";
import { StatusLight } from "./components/StatusLight";
import type { Account, CheckProgress, CheckStep, ExitLog, RegionInfo, RegionsInfo, RiskChange, ServiceCheckItem, State, SwitchResult, UsageSamples } from "./types";

/** 页签：账号 / 用量 / 会话 / 环境 / 设置，和网页面板一样；“账号资料与邮箱”是标题栏右边的按钮，打开后占整页 */
type Tab = "accounts" | "usage" | "sessions" | "env" | "settings";
const TABS: [Tab, string][] = [["accounts", "账号"], ["usage", "用量"], ["sessions", "会话"], ["env", "环境"], ["settings", "设置"]];
function savedTab(): Tab {
  try {
    const t = localStorage.getItem("cam-tab");
    return TABS.some(([v]) => v === t) ? (t as Tab) : "accounts";
  } catch {
    return "accounts";
  }
}
/** 这几项变了要整份换状态：等着的切换、后端的提醒、当前用的是哪些号 */
const headOf = (s: State) => JSON.stringify([s.pending_switch ?? null, s.warning ?? null, s.accounts.filter((a) => a.is_active).map((a) => a.id)]);
/** 红绿灯跟着走的两项：claude 会话（几个、在不在执行）、是不是弹着确认在等你 */
const lightOf = (s: State) => JSON.stringify([s.sessions ?? null, s.attention ?? null, s.exit_log ?? null]);
const KIND_ORDER = ["claude_code", "claude_desktop", "claude_web", "api"];
const CHECK_MARK: Record<ServiceCheckItem["level"], string> = { ok: "正常", bad: "异常", warn: "注意", info: "说明" };
/** 检测结果分组（和手机面板同样的分组） */
const CHECK_GROUPS: [string, string[]][] = [
  ["网络", ["dns", "region", "domain_region", "isp", "ip_origin", "ip_origin_unknown", "ipv6", "dns_servers", "proxy", "vpn", "proxy_down", "proxy_up", "region_change", "region_mismatch", "proxy_ip", "tor_exit", "ipv6_mismatch", "dns_resolver", "hosts", "warp", "wifi", "http_tamper"]],
  ["本机", ["clock", "timezone", "locale", "device", "cc_settings"]],
  ["安全", ["creds_perm", "history_key", "perm_bypass", "panel_lan", "proxy_lan", "config_perm", "remote_app", "local_ports", "auto_run", "store_exposed", "transcript_key", "claude_binary", "root_ca", "mcp_risk", "old_backups"]],
  ["服务", ["api", "web", "auth", "tls_chain", "tls_intercept", "status"]],
  ["账号", ["account_regions", "accounts"]],
];
const IP_TYPE: Record<string, string> = { residential: "家庭 / 公司宽带", hosting: "机房 / 云服务器", proxy: "代理 / VPN 出口", tor: "Tor 出口节点", mobile: "手机网络" };

/** 一条提醒带的小清单（lines，比如本机设置的前几条），一条一行；打码时里面的邮箱也打码 */
function RiskLines({ it }: { it: ServiceCheckItem }) {
  const { mask } = usePrefs();
  if (!it.lines?.length) return null;
  return (
    <ul className="rlines">
      {it.lines.map((l) => (
        <li key={l}>{maskMail(l, mask)}</li>
      ))}
    </ul>
  );
}

/** 一条提醒自己能处理的，按钮跟在建议后面。现在只有一种：命令历史里的密钥 → 清掉这几条命令（App 里的 cleanHistory） */
const HistClean = createContext<{ busy: boolean; clean: () => void } | null>(null);
const HIST_NOTE = "开着的终端里要是敲过密钥，关它之前先在里面运行 unset HISTFILE（zsh / bash），不然它退出时又把那条命令写回去";
interface HistCleanResult {
  files: { path: string; removed?: number; error?: string }[];
  removed: number;
  applied: boolean;
  state?: State;
}
function RiskBtn({ it }: { it: ServiceCheckItem }) {
  const h = useContext(HistClean);
  if (it.kind !== "history_key" || !h) return null;
  return (
    <span className="ract">
      <button type="button" className="btn" disabled={h.busy} onClick={h.clean}>
        {h.busy ? "正在清…" : "清掉这几条命令"}
      </button>
    </span>
  );
}

/** 评分卡每一行的“怎么测的”（state.risk_rules.methods，后台给的同一张表）：这一行管的几种检查各一条 */
const BASIS: Record<string, [string, string, string]> = {
  official: ["官方依据", "c-ok", "对着 Anthropic 自己公布的东西判断"],
  measured: ["本机实测", "", "本机实测到的事实"],
  judgement: ["经验判断", "b-judge", "Anthropic 没有公开说过这一条算不算，是 cam 觉得值得留意"],
};
function How({ kinds, state }: { kinds: string[]; state: State }) {
  const ms = (state.risk_rules?.methods ?? []).filter((m) => m.kinds.some((k) => kinds.includes(k)));
  if (!ms.length) return null;
  // 什么时候测的：出口那几项跟着出口检测（checked_at），本机设置是环境检测时读的（env_at：出口没查到的那几次也会读），
  // 账号这类每次现算，Claude 服务那几项点“重新检测”才测
  const reg = state.region;
  const last = (at?: string | null) => (at ? `，上次是 ${ago(at)}` : "");
  const when: Record<string, string> = {
    exit: `后台每隔几分钟查一次出口时一起测${last(reg?.checked_at)}`,
    env: `后台每隔几分钟做环境检测时读一遍本机${last(reg?.env_at || reg?.checked_at)}`,
    live: "每次打开、刷新面板时现算",
    service: "点“重新检测”时才测，查出的问题在这里留一小时",
  };
  // 这一行的几条都是同一个时候测的：时间只在最下面写一次；不一样才每条各写各的
  const same = ms.every((m) => m.when === ms[0].when);
  return (
    <details className="how">
      <summary>怎么测的</summary>
      <ul>
        {ms.map((m) => (
          <li key={m.name}>
            <span className="hd">
              <b>{m.name}</b>
              {BASIS[m.basis] && (
                <span className={`chip ${BASIS[m.basis][1]}`} title={BASIS[m.basis][2]}>
                  {BASIS[m.basis][0]}
                </span>
              )}
            </span>
            {m.how}
            {!same && <span className="w">{when[m.when] ?? ""}</span>}
          </li>
        ))}
        {same && (
          <li className="w">
            {ms.length > 1 ? "这几项都是" : ""}
            {when[ms[0].when] ?? ""}
          </li>
        )}
      </ul>
    </details>
  );
}

function CheckRow({ it, cls }: { it: ServiceCheckItem; cls?: string }) {
  return (
    <li className={`${it.level}${cls ? " " + cls : ""}`}>
      <span className="mark">{CHECK_MARK[it.level] || "说明"}</span>
      <span className="v">
        {it.text}
        {it.notice && <> <span className="chip">只提醒，不扣分</span></>}
        <RiskLines it={it} />
        {it.advice && <span className="advice">→ {it.advice}</span>}
        <RiskBtn it={it} />
      </span>
    </li>
  );
}

/** 服务检测结果：总体结论一张通栏的卡（检测范围接在它下面），其余分两列：“网络”项最多，单独占左边；别的几组叠在右边 */
function CheckList({ items }: { items: ServiceCheckItem[] }) {
  const summary = items.filter((i) => i.kind === "summary");
  const rest = items.filter((i) => i.kind !== "summary");
  const scope = summary.length ? rest.find((i) => i.kind === "scope") : undefined;
  const used = new Set<ServiceCheckItem>(scope ? [scope] : []);
  const groups = CHECK_GROUPS.map(([name, kinds]) => {
    const rows = rest.filter((i) => kinds.includes(i.kind || ""));
    rows.forEach((i) => used.add(i));
    return [name, rows] as [string, ServiceCheckItem[]];
  }).filter(([, rows]) => rows.length);
  const other = rest.filter((i) => !used.has(i));
  if (other.length) groups.push(["其它", other]);
  const cols = [groups.filter(([name]) => name === "网络"), groups.filter(([name]) => name !== "网络")].filter((c) => c.length);
  return (
    <div className="cards check-groups">
      {summary.length > 0 && (
        <div className="panel ecard wide">
          <ul className="checks">
            {summary.map((it, i) => <CheckRow key={`s${i}`} it={it} cls="summary" />)}
          </ul>
          {scope && (
            <p className="hint">
              {scope.text}。{scope.advice}
            </p>
          )}
        </div>
      )}
      {cols.map((col, n) => (
        <div className="check-col" key={n}>
          {col.map(([name, rows]) => (
            <div className="panel ecard" key={name}>
              <h3>{name}</h3>
              <ul className="checks">
                {rows.map((it, i) => <CheckRow key={`${name}${i}`} it={it} />)}
              </ul>
            </div>
          ))}
        </div>
      ))}
    </div>
  );
}

// ---- 检测进度：“重新检测”进行时，拿自己生成的 run 每 300 毫秒问一次 GET /api/progress?run=…（只有步骤名和状态），
// 画成环境页顶上的进度卡；做完后留一份收在结果上面（“检测过程”），点开还能看哪一步慢。和网页面板一致
const newRun = () => {
  const a = new Uint8Array(12);
  crypto.getRandomValues(a);
  return Array.from(a, (b) => (b % 36).toString(36)).join("");
};
const fmtMs = (ms: number) => (ms < 1 ? "不到 1 毫秒" : ms < 1000 ? `${ms} 毫秒` : `${(ms / 1000).toFixed(1)} 秒`);
const stepOpen = (s: CheckStep) => s.state === "wait" || s.state === "run";
/** 一步右边的那几个字 */
function stepStatus(s: CheckStep) {
  if (s.state === "ok") return fmtMs(s.ms || 0);
  if (s.state === "fail") return `${s.note || "没成"} · ${fmtMs(s.ms || 0)}`;
  if (s.state === "timeout") return `等了 ${fmtMs(s.ms || 0)}，没回应`;
  if (s.state === "skip") return s.note || "这次不用做";
  return s.state === "run" ? "正在测…" : "排队中";
}
function ProgressSteps({ p }: { p: CheckProgress }) {
  return (
    <ul className="pg-steps">
      {p.steps.map((s) => (
        <li key={s.key} className={`pg-step ${s.state}`}>
          <span className="pg-ico" />
          <span className="pg-name" title={s.label}>
            {s.label}
          </span>
          <span className="pg-st">{stepStatus(s)}</span>
        </li>
      ))}
    </ul>
  );
}
/** 检测进行时的进度卡 */
function ProgressCard({ title, p }: { title: string; p: CheckProgress }) {
  const fin = p.steps.filter((s) => !stepOpen(s)).length;
  return (
    <div className="panel ecard pg" role="status" aria-live="polite">
      <h3>
        <Ico name="signal" />
        {title}
        <span className="chip pg-count">{p.steps.length ? `${fin} / ${p.steps.length} 步 · ${(p.ms / 1000).toFixed(1)} 秒` : "正在开始…"}</span>
      </h3>
      <div className="pg-bar">
        <i style={{ width: `${p.steps.length ? Math.round((fin / p.steps.length) * 100) : 0}%` }} />
      </div>
      <ProgressSteps p={p} />
    </div>
  );
}
/** 做完以后收成一行，放在结果上面 */
function ProgressKept({ title, p }: { title: string; p: CheckProgress }) {
  const odd = p.steps.filter((s) => s.state === "fail" || s.state === "timeout").length;
  return (
    <details className="panel ecard pg pg-kept">
      <summary>
        {title}过程：{p.steps.length} 步，用了 {(p.ms / 1000).toFixed(1)} 秒{odd ? `，${odd} 步没连上或没等到` : ""}（点开看每一步）
      </summary>
      <ProgressSteps p={p} />
    </details>
  );
}

function useServiceCheck(toast: (m: string, bad?: boolean) => void, after?: () => void) {
  const [items, setItems] = useState<ServiceCheckItem[] | null>(null);
  const [checking, setChecking] = useState(false);
  const [progress, setProgress] = useState<CheckProgress | null>(null); // 正在检测时的进度
  const [kept, setKept] = useState<CheckProgress | null>(null); // 上一次检测的过程
  const check = async () => {
    const run = newRun();
    const ask = () => api<CheckProgress>("GET", `/api/progress?run=${run}`);
    setChecking(true);
    setKept(null);
    setProgress({ steps: [], done: false, ms: 0 });
    let live = true;
    const tick = () => {
      // 问不到就算了，检测照常进行
      ask()
        .then((p) => {
          if (live && p.steps.length) setProgress(p);
        })
        .catch(() => {});
    };
    const timer = window.setInterval(tick, 300);
    window.setTimeout(tick, 60);
    let ok = false;
    try {
      setItems((await api<{ items: ServiceCheckItem[] }>("GET", `/api/service-check?run=${run}`)).items);
      ok = true;
      after?.(); // 检测会刷新后台缓存，顶部的分数跟着更新
    } catch (e) {
      toast((e as Error).message, true);
    } finally {
      live = false;
      window.clearInterval(timer);
      const last = ok ? await ask().catch(() => null) : null;
      setKept(last && last.steps.length ? last : null);
      setProgress(null);
      setChecking(false);
    }
  };
  return {
    items,
    checking,
    progress,
    kept,
    check,
    reset: () => {
      setItems(null);
      setKept(null);
    },
    /** 某一种提醒处理掉了：展开着的检测结果里也去掉它 */
    drop: (kind: string) => setItems((p) => p && p.filter((i) => i.kind !== kind)),
  };
}

type ServiceCheckState = ReturnType<typeof useServiceCheck>;

const CHECK_TIP =
  "完整检测 DNS、出口地区（对照 Anthropic 官方名单）、IP 类型、IPv4 / IPv6、api.anthropic.com、claude.ai、续登录的地址、HTTPS 证书、代理 / VPN（设了代理的话看它在不在运行）、时区、时钟、官方状态页和账号使用地区，要等几秒钟。只提醒，不拦任何操作。";

/** 两个官方链接：claude.ai 和官方状态页（服务出问题时先看这里），用系统浏览器打开（只认 Claude / Anthropic 的 HTTPS 地址） */
const OFFICIAL_LINKS: [string, string, string][] = [
  ["https://claude.ai", "打开 claude.ai", "Claude 官网"],
  ["https://status.claude.com", "官方状态页", "Anthropic 官方状态页：Claude、API、Claude Code 现在有没有故障"],
];
function openOfficial(url: string) {
  api("POST", "/api/open-external", { url }).catch(() => window.open(url, "_blank", "noopener"));
}

function EnvActs({ label, sc: { items, checking, check, reset } }: { label: string; sc: ServiceCheckState }) {
  return (
    <span className="sec-acts env-acts">
      {OFFICIAL_LINKS.map(([url, text, tip]) => (
        <button key={url} className="btn quiet" title={tip} onClick={() => openOfficial(url)}>
          {text}
        </button>
      ))}
      {items && !checking && (
        <button className="btn quiet" onClick={reset}>
          收起
        </button>
      )}
      <button className="btn" disabled={checking} title={CHECK_TIP} onClick={check}>
        {checking ? "检测中，要等几秒…" : label}
      </button>
    </span>
  );
}

/** 国家代码变成国旗 emoji；不是两个字母的（比如 Tor 的 T1）不显示 */
const flagOf = (cc?: string | null) =>
  /^[A-Z]{2}$/.test(cc || "") ? String.fromCodePoint(...[...(cc as string)].map((ch) => 0x1f1e6 + ch.charCodeAt(0) - 65)) : "";
const regName = (code?: string | null, name?: string | null) => name || code || "未知";
function Flag({ cc }: { cc?: string | null }) {
  const f = flagOf(cc);
  return f ? <span className="flag">{f}</span> : null;
}

/** 评分卡上的行：每行归并哪些风险项；没有风险项时显示“正常”的那句 */
const ENV_ROWS: [string, string, string[]][] = [
  ["region", "出口地区", ["region", "region_unknown", "region_mismatch", "domain_region", "ipv6_mismatch", "warp"]],
  ["iptype", "IP 类型", ["tor_exit", "proxy_ip", "isp", "ip_origin", "ip_origin_unknown"]],
  ["proxy", "代理 / VPN", ["proxy", "vpn", "proxy_down"]],
  ["local", "时区 / 语言", ["timezone", "locale", "clock"]],
  ["dns", "DNS / hosts", ["dns", "dns_resolver", "dns_servers", "hosts"]],
  ["netsafe", "这张网", ["wifi", "http_tamper"]], // Wi-Fi 加没加密、没加密的网页有没有被中途改动；都没查到时没有这一行
  ["change", "出口变化", ["region_change"]],
  // 安全：凭据和配置文件的权限、命令历史里的密钥、不问就执行、对局域网开着的面板和代理、钩子和 MCP、远程控制软件
  // 后面六种是第二批（登录会不会被带出电脑、对话记录里的密钥、claude 程序、自己加的根证书、MCP 和钩子、旧备份），只有脚本版的后台查
  ["security", "安全", ["creds_perm", "history_key", "perm_bypass", "panel_lan", "proxy_lan", "config_perm", "remote_app", "local_ports", "auto_run", "store_exposed", "transcript_key", "claude_binary", "root_ca", "mcp_risk", "old_backups"]],
  // 第三方中转、API Key 这类设置和多装的 claude：只有脚本版的后台查，桌面版引擎自己测的结果里没有这一行
  ["ccset", "本机设置", ["cc_settings"]],
  ["account", "账号", ["account_regions", "accounts"]],
  ["service", "Claude 服务", ["api", "web", "tls", "status", "auth", "tls_intercept"]],
  ["stale", "检测时间", ["env_stale", "env_failed"]], // 结果是一小时前的、或者最近一次没连上才有这一行
];
const LEVEL_RANK: Record<string, number> = { bad: 3, warn: 2, info: 1, ok: 0 };

/** 出口 IP 卡：国旗 + IP、地区 / 城市 / 运营商、IP 类型、ASN、注册地、上次检测 */
function ExitCard({ reg }: { reg: RegionInfo | null | undefined }) {
  const head = (extra?: ReactNode) => (
    <h3>
      <Ico name="globe" />出口 IP{extra}
    </h3>
  );
  if (!reg?.status) {
    return (
      <div className="panel ecard c-exit">
        {head()}
        <p className="hint" style={{ margin: 0 }}>
          还没有检测过。后台每隔几分钟自动检测一次出口地区和环境风险，也可以点“立即检测”现在就测。
        </p>
      </div>
    );
  }
  const off = reg.lookup_mode === "off";
  // 最近一次检测没连上：上面留着的是以前查到的出口（从没查到过就是“查不到”），在这里说清楚是哪一次的
  const failed = !!reg.failed_at;
  const kept = failed && !!reg.loc;
  const status = (
    <>
      {reg.status === "supported" ? (
        <span className="chip c-ok">支持名单内</span>
      ) : reg.status === "unsupported" ? (
        <span className="chip st-error">不在支持名单</span>
      ) : (
        <span className="chip st-warn">查不到</span>
      )}
      {kept && <span className="chip st-warn">最近一次没连上</span>}
    </>
  );
  const source = reg.meta_source ? " · 数据来自 " + reg.meta_source : "";
  const when: ReactNode = failed ? (
    <>
      <span className="bad">{ago(reg.failed_at)}没连上</span>
      {(reg.fail_count ?? 0) > 1 ? `，连续 ${reg.fail_count} 次` : ""}
      {kept ? ` · 上面是上一次查到的（${ago(reg.checked_at)}）` : ""}
      <span className="sub">后台过一会儿自动重试，换了网络也会自动重测；也可以点“重新检测”</span>
    </>
  ) : (
    `${ago(reg.checked_at)} · 后台每隔几分钟自动检测，换了网络也会自动重测${source}`
  );
  const where = [reg.loc ? regName(reg.loc, reg.loc_name) : "", reg.city || "", reg.org || ""].filter(Boolean).join(" · ");
  const native =
    reg.reg_loc && reg.loc ? (reg.reg_loc === reg.loc ? <span className="chip c-ok">原生 IP</span> : <span className="chip st-warn">广播 IP</span>) : null;
  const rows: ([string, ReactNode] | null)[] = [
    [
      "出口",
      reg.ip ? (
        <>
          <b className="ip">
            <Flag cc={reg.loc} />
            {reg.ip}
          </b>
          {where && <span className="sub">{where}</span>}
        </>
      ) : reg.status === "unknown" ? (
        <>
          <span className="bad">查不到</span>
          <span className="sub">上次检测连不上 claude.ai 和 Cloudflare</span>
        </>
      ) : (
        <>
          <Flag cc={reg.loc} />
          {regName(reg.loc, reg.loc_name)}
        </>
      ),
    ],
    [
      "IP 类型",
      off ? (
        "外部 IP 查询已关闭"
      ) : (
        <>
          {reg.ip_type ? IP_TYPE[reg.ip_type] : "数据源没有标记"}
          {native}
        </>
      ),
    ],
    off || !reg.org ? null : ["运营商", `${reg.asn ? "AS" + reg.asn + " · " : ""}${reg.org}`],
    off || !reg.reg_loc
      ? null
      : [
          "注册地",
          <>
            <Flag cc={reg.reg_loc} />
            {regName(reg.reg_loc, reg.reg_loc_name)}
            {reg.loc ? (reg.reg_loc === reg.loc ? " · 和定位一致" : ` · 定位在 ${regName(reg.loc, reg.loc_name)}`) : ""}
          </>,
        ],
    reg.warp ? ["WARP", "出口经过 Cloudflare WARP / Zero Trust，上面是 WARP 的出口，不是本机网络的真实出口"] : null,
    ["检测", when],
  ];
  return (
    <div className="panel ecard c-exit">
      {head(status)}
      <dl className="kv">
        {rows
          .filter((r): r is [string, ReactNode] => !!r)
          .map(([k, v]) => (
            <Fragment key={k}>
              <dt>{k}</dt>
              <dd>
                <span className="v">{v}</span>
              </dd>
            </Fragment>
          ))}
      </dl>
    </div>
  );
}

/** 评分卡的每一行（ENV_ROWS 归并之后）：这一行有哪些风险项、没有时写哪句“正常”、最重的是哪一档、算不算要处理。
 *  “环境评分”卡和最上面的“总览”卡用的是同一份，两处对得上 */
interface EnvRow {
  key: string;
  title: string;
  kinds: string[];
  hits: ServiceCheckItem[];
  ok: string;
  level: string;
  hasIssue: boolean;
}
const riskIsIssue = (x: ServiceCheckItem) => x.level === "bad" || x.level === "warn" || (x.level === "info" && !!x.points);
function envModel(state: State): EnvRow[] {
  const reg = state.region;
  const risks = state.risks ?? [];
  const okText: Record<string, string> = {
    region: `${regName(reg?.loc, reg?.loc_name)} · 在 Anthropic 支持名单内${reg?.failed_at ? `（${ago(reg.checked_at)}查到的）` : ""}`,
    iptype: reg?.lookup_mode === "off" ? "外部 IP 查询已关闭，没有类型信息" : reg?.ip_type ? IP_TYPE[reg.ip_type] : "数据源没有标记",
    proxy: "未检出显式代理或默认隧道；TUN 分流仍可能生效",
    local: "没发现和出口地区不一致的设置",
    dns: "没发现问题，hosts 文件没动过 Claude 的域名",
    netsafe: [reg?.wifi?.security === "wpa" ? "Wi-Fi 已加密" : "", reg?.plain_http === true ? "没加密的网页没被中途改动" : ""].filter(Boolean).join(" · "),
    change: reg?.prev_loc && reg.changed_at ? `${ago(reg.changed_at)}从 ${reg.prev_loc} 换到 ${reg.loc}，已过了观察期` : "最近没变",
    account: "当前账号最近没在多个地区用过",
    security: reg?.status ? "命令历史里没有密钥，没设成不问就执行，面板和代理没对局域网开着" : "",
    ccset: reg?.cc_settings === 0 ? "没发现第三方中转、API Key 这类设置，也没有多装的 claude" : "",
    service: "正常",
  };
  const used = new Set<ServiceCheckItem>();
  const rows = ENV_ROWS.map(([key, title, kinds]) => {
    const hits = risks.filter((x) => kinds.includes(x.kind || ""));
    hits.forEach((x) => used.add(x));
    return { key, title, kinds, hits, ok: okText[key] ?? "" };
  });
  const other = risks.filter((x) => !used.has(x));
  if (other.length) rows.push({ key: "other", title: "其它", kinds: [], hits: other, ok: "" });
  return rows
    .filter((row) => row.hits.length || row.ok)
    .map((row) => ({
      ...row,
      level: row.hits.reduce<string>((m, x) => (LEVEL_RANK[x.level] > LEVEL_RANK[m] ? x.level : m), "ok"),
      hasIssue: row.hits.some(riskIsIssue),
    }));
}

/** “先处理”最多列几条，多出来的在“环境评分”卡里 */
const OV_TODO = 3;
/** 建议只取第一句，完整的在“环境评分”卡那一行里 */
const firstSentence = (s?: string | null) => {
  const t = (String(s || "").match(/^[^。；]*/) || [""])[0].trim();
  return t ? t + "。" : "";
};
/** 从总览点过来：找到“环境评分”卡里那一行，滚过去，亮一下 */
function gotoEnvRow(key: string) {
  const dd = Array.from(document.querySelectorAll<HTMLElement>("#env dd[data-er]")).find((d) => d.dataset.er === key);
  if (!dd) return;
  const fold = dd.closest("details");
  if (fold && !fold.open) fold.open = true;
  const calm = !!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  requestAnimationFrame(() => {
    dd.scrollIntoView({ block: "center", behavior: calm ? "auto" : "smooth" });
    dd.classList.remove("er-flash");
    void dd.offsetWidth;
    dd.classList.add("er-flash");
    window.setTimeout(() => dd.classList.remove("er-flash"), 1900);
  });
}

/** 总览卡：环境页最上面，一屏看完。只是把下面几张卡的结果汇到一处，不另外测：
 *  上面一行是分数 + 档位条、出口、合计、检测时间；中间每一组检查一格，点一格跳到“环境评分”卡里那一行；最下面是先处理的几条 */
function OverviewCard({ state }: { state: State }) {
  const sc = state.risk_score;
  const reg = state.region;
  if (!(reg?.status && sc)) return null; // 还没检测过：下面两张卡已经写着“还没有检测过”
  const rows = envModel(state);
  const flagged = rows.filter((row) => row.hasIssue);
  const passed = rows.length - flagged.length;
  const noted = rows.filter((row) => !row.hasIssue && row.hits.length).length;
  const total = (state.risks ?? []).reduce((n, x) => n + ((x.points ?? 0) > 0 ? (x.points ?? 0) : 0), 0);
  const pos = Math.max(0, Math.min(100, Number(sc.score) || 0));
  const off = reg.lookup_mode === "off";
  const failed = !!reg.failed_at;
  const kept = failed && !!reg.loc;
  const chip =
    reg.status === "supported" ? (
      <span className="chip c-ok">支持名单内</span>
    ) : reg.status === "unsupported" ? (
      <span className="chip st-error">不在支持名单</span>
    ) : null;
  const where = [reg.loc ? regName(reg.loc, reg.loc_name) : "", reg.city || "", reg.org || "", !off && reg.ip_type ? IP_TYPE[reg.ip_type] || "" : ""]
    .filter(Boolean)
    .join(" · ");
  // 先处理的几条：扣分多的在前；Anthropic 那边的状况（关注项）不扣分，排在后面。一格是一“项”，里面一句提醒是一“条”
  const rowOf = new Map<ServiceCheckItem, string>();
  rows.forEach((row) => row.hits.forEach((x) => rowOf.set(x, row.key)));
  const todo = rows
    .flatMap((row) => row.hits.filter(riskIsIssue))
    .sort((a, b) => (b.points ?? 0) - (a.points ?? 0) || LEVEL_RANK[b.level] - LEVEL_RANK[a.level]);
  const mine = todo.some((x) => !x.notice);
  const pts = total ? (
    <>
      共扣 <b>{total}</b> 分
    </>
  ) : null;
  return (
    <div className="panel ecard c-ov">
      <h3>
        <Ico name="gauge" />总览<span className="hint">下面几张卡的结果汇在这里，点一格看那一项的详情</span>
      </h3>
      <div className="ov-head">
        <div className={`ov-score ${sc.grade}`}>
          <div className="ov-num">
            <b>{sc.score}</b>
            <span className="unit">/ 100 分</span>
            <span className="g">{sc.label.split("，")[0]}</span>
          </div>
          <div className="ov-bar" title="90 分以上低风险，70–89 有风险，70 以下高风险">
            {(["high", "medium", "low"] as const).map((g) => (
              <i key={g} className={`${g}${sc.grade === g ? " on" : ""}`} />
            ))}
            <span className="pin" style={{ left: `${pos}%` }} />
          </div>
          <div className="ov-ticks" aria-hidden="true">
            <span style={{ left: 0 }}>0</span>
            <span style={{ left: "70%" }}>70</span>
            <span style={{ left: "90%" }}>90</span>
            <span style={{ left: "100%" }}>100</span>
          </div>
        </div>
        <dl className="kv">
          <dt>出口</dt>
          <dd>
            <span className="v">
              {reg.ip ? (
                <>
                  <b className="ip">
                    <Flag cc={reg.loc} />
                    {reg.ip}
                  </b>
                  {chip}
                  {where && <span className="sub">{where}</span>}
                </>
              ) : reg.loc ? (
                <>
                  <Flag cc={reg.loc} />
                  {regName(reg.loc, reg.loc_name)}
                  {chip}
                </>
              ) : (
                <>
                  <span className="bad">查不到</span>
                  <span className="sub">上次检测连不上 claude.ai 和 Cloudflare</span>
                </>
              )}
            </span>
          </dd>
          <dt>结果</dt>
          <dd>
            <span className="v">
              <span className="ov-sum">
                {flagged.length ? (
                  <>
                    <span className={sc.grade === "high" ? "bad" : "warn"}>{flagged.length} 项要处理</span>
                    {todo.length > flagged.length ? (
                      <>
                        （{todo.length} 条{pts && "，"}
                        {pts}）
                      </>
                    ) : (
                      pts && <>，{pts}</>
                    )}
                  </>
                ) : (
                  "没有要处理的"
                )}
                {` · ${passed} 项通过${noted ? `（其中 ${noted} 项带提醒，不扣分）` : ""}`}
              </span>
            </span>
          </dd>
          <dt>检测</dt>
          <dd>
            <span className="v">
              {failed ? (
                <>
                  <span className="bad">{ago(reg.failed_at)}没连上</span>
                  {kept ? `，出口是上一次查到的（${ago(reg.checked_at)}）` : ""}
                </>
              ) : (
                ago(reg.checked_at)
              )}
            </span>
          </dd>
        </dl>
      </div>
      {/* 每一组一格：扣了几分（几条）/ 有提醒不扣分 / 正常。色点和“环境评分”卡里那一行的一样 */}
      <div className="ov-grid">
        {rows.map((row) => {
          const lost = row.hits.reduce((n, x) => n + (x.points ?? 0), 0);
          const n = row.hits.filter(riskIsIssue).length;
          const cls = row.hasIssue ? (row.level === "bad" ? "bad" : "warn") : row.hits.length ? "note" : "ok";
          return (
            <button
              type="button"
              key={row.key}
              className={`ov-tile ${cls}`}
              title={row.hits.length ? row.hits.map((x) => x.text).join("；") : row.ok}
              onClick={() => gotoEnvRow(row.key)}
            >
              <span className="t">
                <i className={`dot ${row.level}`} />
                {row.title}
              </span>
              <span className="s">
                {row.hasIssue ? (
                  <>
                    {lost ? `−${lost} 分` : row.level === "bad" ? "有问题" : "要留意"}
                    {n > 1 && <small> {n} 条</small>}
                  </>
                ) : row.hits.length ? (
                  <>
                    有提醒 <small>不扣分</small>
                  </>
                ) : (
                  "正常"
                )}
              </span>
            </button>
          );
        })}
      </div>
      <div className="ov-todo">
        {todo.length ? (
          <>
            <h4>{!mine ? `要留意的 ${todo.length} 条` : todo.length > OV_TODO ? `先处理这 ${OV_TODO} 条（一共 ${todo.length} 条）` : `要处理的 ${todo.length} 条`}</h4>
            <ol>
              {todo.slice(0, OV_TODO).map((x, i) => (
                <li key={i}>
                  <span className={`pts${(x.points ?? 0) >= 20 ? " big" : x.points ? "" : " none"}`}>
                    {x.points ? `−${x.points} 分` : x.notice ? "只提醒" : "不扣分"}
                  </span>
                  <span className="v">
                    {x.text}
                    {x.advice && <span className="advice">{firstSentence(x.advice)}</span>}
                  </span>
                  <button type="button" className="btn quiet" onClick={() => gotoEnvRow(rowOf.get(x) ?? "")}>
                    看详情
                  </button>
                </li>
              ))}
            </ol>
            {todo.length > OV_TODO && <p className="more">另外 {todo.length - OV_TODO} 条在下面的“环境评分”卡里，每一条都写着扣几分、怎么处理。</p>}
          </>
        ) : (
          <p className="ov-clear">
            <i className="dot ok" />
            <span>没有要处理的问题。{noted ? `有 ${noted} 项提醒（不扣分），点上面标着“有提醒”的格子看。` : ""}</span>
          </p>
        )}
      </div>
    </div>
  );
}

/** 环境评分卡：大圆环 + 每个信号一行（有风险项就列风险项和建议，没有就一句“正常”） */
function ScoreCard({ state }: { state: State }) {
  const sc = state.risk_score;
  const reg = state.region;
  const has = !!(reg?.status && sc);
  const r = 40;
  const c = 2 * Math.PI * r;
  const pct = has && sc ? sc.score : 0;
  const risks = state.risks ?? [];
  const rows = envModel(state);
  // 圆环下面一句合计：共扣几分、几项
  const lost = risks.filter((x) => (x.points ?? 0) > 0);
  const total = lost.reduce((n, x) => n + (x.points ?? 0), 0);
  return (
    <div className="panel ecard c-score">
      <h3>
        <Ico name="shield" />环境评分 <span className="chip">只提醒，不拦任何操作</span>
      </h3>
      <div className="score-row">
        <div className="score-side">
        <div className={`score-ring ${has && sc ? sc.grade : "none"}`}>
          <svg viewBox="0 0 92 92" aria-hidden="true">
            <circle className="rt" cx="46" cy="46" r={r} />
            <circle className="rf" cx="46" cy="46" r={r} strokeDasharray={c.toFixed(2)} strokeDashoffset={(c * (1 - pct / 100)).toFixed(2)} />
            <text x="46" y="41" textAnchor="middle" dominantBaseline="central">
              {has && sc ? sc.score : "–"}
            </text>
            <text className="lab" x="46" y="61" textAnchor="middle" dominantBaseline="central">
              {has && sc ? sc.label.split("，")[0] : "还没检测"}
            </text>
          </svg>
        </div>
        {has && sc && state.risk_log && (
          <div className="score-sum">
            <b>{total ? `共扣 ${total} 分` : "没有扣分项"}</b>
            {total ? `${lost.length} 项` : ""}
            <span className="lbl">{sc.label}</span>
          </div>
        )}
        </div>
        {has ? (
          <dl className="kv">
            {rows.map(({ key, title, kinds, hits, ok, level }) => {
              return (
                <Fragment key={title}>
                  <dt>{title}</dt>
                  {/* data-er：总览卡的格子点过来时找这一行用 */}
                  <dd data-er={key}>
                    <i className={`dot ${level}`} />
                    <span className="v">
                      {hits.length
                        ? hits.map((x, i) => (
                            <div key={i}>
                              {x.text}
                              {!!x.points && <span className={`chip ${x.points >= 20 ? "st-error" : "st-warn"}`}>−{x.points} 分</span>}
                              {!x.points && x.notice && <span className="chip">只提醒，不扣分</span>}
                              <RiskLines it={x} />
                              {x.advice && <span className="advice">{x.advice}</span>}
                              <RiskBtn it={x} />
                            </div>
                          ))
                        : ok}
                      <How kinds={kinds} state={state} />
                    </span>
                  </dd>
                </Fragment>
              );
            })}
          </dl>
        ) : (
          <p className="hint" style={{ margin: 0 }}>
            检测过一次后这里按项列出：出口地区、IP 类型、代理 / VPN、时区语言、DNS、出口变化、账号地区、Claude 服务。
          </p>
        )}
      </div>
      <p className="hint">
        100 分起扣，每条后面标着扣几分；90 以上低风险，70–89 有风险，70 以下高风险。{has && sc ? sc.advice : ""}
      </p>
      {!!state.risk_rules?.rules?.length && (
        <details className="score-rules">
          <summary>扣分规则（{state.risk_rules.rules.length} 条）</summary>
          <ul>
            {state.risk_rules.rules.map((r, i) => (
              <li key={i}>
                <b>−{r.points}</b>
                <span>{r.text}</span>
              </li>
            ))}
          </ul>
          {!!state.risk_rules.notices?.length && <p className="hint">只提醒、不扣分的：{state.risk_rules.notices.join("；")}。</p>}
        </details>
      )}
    </div>
  );
}

/** 最近几次直接列出来，更早的收起来 */
const SCORE_LOG_OPEN = 3;
/** 一次分数变化：什么时候从几分变到几分，多了 / 没有了哪一条扣分，那两次之间出口换没换 */
function ScoreChange({ c }: { c: RiskChange }) {
  const cls = c.score < c.prev ? "down" : c.score > c.prev ? "up" : "";
  return (
    <li>
      {c.at ? (
        <span className="when" title={fmtTime(c.at)}>
          {ago(c.at)}
        </span>
      ) : (
        <span className="when">现在</span>
      )}
      <span className={`delta ${cls}`}>{c.score === c.prev ? `还是 ${c.score} 分，扣分的换了一条` : `${c.prev} → ${c.score}`}</span>
      {c.added.map((i, n) => (
        <div className="why" key={`a${n}`}>
          多了：<b>{i.text}</b>（−{i.points}）
        </div>
      ))}
      {c.removed.map((i, n) => (
        <div className="why" key={`r${n}`}>
          没有了：<b>{i.text}</b>（+{i.points}）
        </div>
      ))}
      {c.exit_note && <div className="why">{c.exit_note}</div>}
    </li>
  );
}

/** “分数变化”卡：后台每次环境检测后分数变了就记一笔（state.risk_log） */
function ScoreLogCard({ state }: { state: State }) {
  const log = state.risk_log;
  if (!log) return null;
  const ch = log.changes || [];
  const head = ch.slice(0, SCORE_LOG_OPEN);
  const more = ch.slice(SCORE_LOG_OPEN);
  const how = "分数一变，这里就列出从几分变到几分、多了或少了哪一条。";
  const note = !log.since
    ? "还没开始记录：下一次环境检测之后开始记。" + how
    : ch.length
      ? `从 ${fmtTime(log.since)} 开始记录，最多留 30 次。`
      : `从 ${fmtTime(log.since)} 开始记录，之后分数没变过。${how}`;
  return (
    <div className="panel ecard c-log">
      <h3>
        <Ico name="clock" />分数变化
      </h3>
      <div className="score-log">
        {head.length > 0 && <ol>{head.map((c, i) => <ScoreChange key={i} c={c} />)}</ol>}
        {more.length > 0 && (
          <details className="sl-more">
            <summary>更早的 {more.length} 次</summary>
            <ol>{more.map((c, i) => <ScoreChange key={i} c={c} />)}</ol>
          </details>
        )}
        <p className="hint">{note}</p>
      </div>
    </div>
  );
}

function Loading() {
  return (
    <div className="panel empty">
      <p className="hint">正在读取…</p>
    </div>
  );
}

/** 支持地区卡的地区中文名：浏览器自带的 Intl.DisplayNames，几个常说的按 cam 的叫法 */
const REGION_ZH: Record<string, string> = { CN: "中国大陆", HK: "香港", MO: "澳门", TW: "台湾", XK: "科索沃" };
const REGION_EXTRA = ["AQ", "EH"]; // 名单里都没有的另外两个（南极洲、西撒哈拉）：搜得到，结果是不在名单里
const REGION_WHERE: Record<string, string> = { "api.anthropic.com": "Claude Code 的请求发到这里", "platform.claude.com": "续登录走这里", "mcp-proxy.anthropic.com": "连接器（远程 MCP）走这里" };
let regionDN: { zh?: Intl.DisplayNames; en?: Intl.DisplayNames } | null = null;
function regionNames() {
  if (!regionDN) {
    regionDN = {};
    try {
      regionDN.zh = new Intl.DisplayNames(["zh-CN"], { type: "region" });
    } catch {
      /* 老浏览器没有：用代码 */
    }
    try {
      regionDN.en = new Intl.DisplayNames(["en"], { type: "region" });
    } catch {
      /* 同上 */
    }
  }
  return regionDN;
}
function regionZh(code: string): string {
  if (REGION_ZH[code]) return REGION_ZH[code];
  try {
    return regionNames().zh?.of(code) || code;
  } catch {
    return code;
  }
}
function regionEn(code: string): string {
  try {
    return regionNames().en?.of(code) || "";
  } catch {
    return "";
  }
}
function regionVerdict(info: RegionsInfo, code: string): [string, string] {
  if (info.supported.includes(code)) return ["c-ok", code === "UA" ? "支持（被占领地区除外）" : "支持"];
  if (info.dependencies.includes(code)) return ["c-ok", "支持：海外属地，按所属国家算"];
  return ["st-error", "不在支持名单"];
}
function regionMatches(info: RegionsInfo, q: string): string[] {
  q = q.trim();
  if (!q) return [];
  const all = [...new Set([...info.supported, ...info.dependencies, ...info.unsupported, ...REGION_EXTRA])];
  const up = q.toUpperCase();
  const low = q.toLowerCase();
  const score = (c: string) => {
    const zh = regionZh(c);
    const en = regionEn(c).toLowerCase();
    if (c === up) return 0;
    if (zh === q) return 1;
    if (zh.startsWith(q)) return 2;
    if (zh.includes(q)) return 3;
    if (en.startsWith(low)) return 4;
    if (low.length >= 3 && en.includes(low)) return 5;
    return 9;
  };
  return all
    .map((c) => [score(c), c] as [number, string])
    .filter(([n]) => n < 9)
    .sort((a, b) => a[0] - b[0] || a[1].localeCompare(b[1]))
    .slice(0, 8)
    .map(([, c]) => c);
}

/** 支持地区卡：当前出口在不在名单里（claude.ai、Claude Code 用的 API、续登录的地址各自看到的）、不支持的地区、查一个地区、几条说明 */
function RegionsCard({ state }: { state: State }) {
  const [q, setQ] = useState("");
  const info = state.regions;
  if (!info?.supported?.length) return null; // 旧版后台没有
  const reg = state.region;
  const doms = reg?.domains ?? [];
  const seen = (loc: string, status?: string | null) => (
    <>
      <Flag cc={loc} />
      {regionZh(loc)}（{loc}）<span className={`chip ${status === "supported" ? "c-ok" : "st-error"}`}>{status === "supported" ? "支持" : "不在名单"}</span>
    </>
  );
  const hits = regionMatches(info, q);
  return (
    <div className="cards one">
      <div className="panel ecard c-regions">
        <h3>
          <Ico name="pin" />
          支持地区 <span className="chip">{info.supported.length} 个国家和地区</span>
        </h3>
        <dl className="kv">
          <dt>claude.ai</dt>
          <dd>
            <span className="v">
              {reg?.loc ? (
                <>
                  {seen(reg.loc, reg.status)}
                  <span className="sub">{reg.ip ? `${reg.ip} · ` : ""}网页版，也是“出口 IP”卡上的那个出口</span>
                </>
              ) : (
                "还没检测过"
              )}
            </span>
          </dd>
          {doms.map((d) => (
            <Fragment key={d.host}>
              <dt>{d.host}</dt>
              <dd>
                <span className="v">
                  {seen(d.loc, d.status)}
                  {/* 这一处看到的 IP 和 claude.ai 看到的不一样（代理按域名分流）就标出来 */}
                  {!!d.ip && !!reg?.ip && d.ip !== reg.ip && <span className="chip st-warn">IP 和 claude.ai 的不一样</span>}
                  {(d.ip || REGION_WHERE[d.host]) && <span className="sub">{[d.ip, REGION_WHERE[d.host]].filter(Boolean).join(" · ")}</span>}
                </span>
              </dd>
            </Fragment>
          ))}
          {!!reg?.loc && !doms.length && (
            <>
              <dt>API、续登录</dt>
              <dd>
                <span className="v">下次检测时一起查</span>
              </dd>
            </>
          )}
          <dt>不支持</dt>
          <dd>
            <span className="v">
              <span className="rg-chips">
                {info.unsupported.map((c) => (
                  <span className="chip" key={c}>
                    <Flag cc={c} />
                    {regionZh(c)}
                  </span>
                ))}
              </span>
            </span>
          </dd>
        </dl>
        <label className="rg-search">
          <IconSvg name="search" />
          <input
            type="search"
            autoComplete="off"
            spellCheck={false}
            placeholder="查一个国家或地区：日本、Japan、JP"
            aria-label="查一个国家或地区在不在支持名单里"
            value={q}
            onChange={(e) => setQ(e.target.value)}
          />
        </label>
        <div className="rg-result" aria-live="polite">
          {!q.trim() ? (
            <p className="hint">输入国家或地区的中文名、英文名或两位代码，马上告诉你在不在名单里</p>
          ) : !hits.length ? (
            <p className="hint">没找到“{q.trim()}”：换个写法试试，比如“日本”“Japan”“JP”</p>
          ) : (
            <ul className="rg-hits">
              {hits.map((c) => {
                const [cls, txt] = regionVerdict(info, c);
                return (
                  <li key={c}>
                    <Flag cc={c} />
                    <b>{regionZh(c)}</b>
                    <small>
                      {c}
                      {regionEn(c) ? " · " + regionEn(c) : ""}
                    </small>
                    <span className={`chip ${cls}`}>{txt}</span>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
        {!!info.notes?.length && (
          <details className="rg-notes">
            <summary>几条说明（{info.notes.length} 条）</summary>
            <ul>
              {info.notes.map((n) => (
                <li key={n}>{n}</li>
              ))}
            </ul>
          </details>
        )}
        <p className="hint">
          名单 {info.checked} 对着{" "}
          <a href={info.url} target="_blank" rel="noopener">
            Anthropic 官方名单
          </a>
          核对；官方改了名单，更新 cam 就能拿到。只提醒，不拦任何操作。
        </p>
      </div>
    </div>
  );
}

/** 各账号卡：本机保存的每个 Claude Code 号一行——登录还能不能用、还剩几天，最近几天用过哪些出口地区，最近出过什么事。
 * 都是后台已经记着的（账号状态 health、recent_regions、last_incident），这里不联网。只有当前在用的号的使用地区计入环境评分 */
const HEALTH_DOT: Record<string, string> = { error: "bad", warn: "warn", info: "info", ok: "ok" };
const RELOGIN_KINDS = ["no_credentials", "wrong_owner", "login_invalid", "login_expired", "login_expiring"]; // 这几样的办法都是重新登录一次
const ACCT_COLS = ["登录", "用过的地区", "最近出的事"];
interface AcctCell {
  level: string;
  body: ReactNode;
  sub?: ReactNode;
}
function acctLogin(a: Account): AcctCell {
  const rank = (lv: string) => LEVEL_RANK[HEALTH_DOT[lv] || "info"];
  const issues = [...(a.health?.issues ?? [])].sort((x, y) => rank(y.level) - rank(x.level));
  const li = loginInfo(a);
  if (issues.length) {
    const top = issues[0];
    const level = HEALTH_DOT[top.level] || "info";
    // 一格里放不下整段建议：重新登录的给命令，别的取第一句；完整的在账号详情里
    const todo = RELOGIN_KINDS.includes(top.kind) ? `重新登录一次：${reloginCmd(a)}` : (top.advice || "").split(/[。；]/)[0];
    // 登录本身有问题时不再说还剩几天
    const left = li && level !== "bad" && !issues.some((i) => RELOGIN_KINDS.includes(i.kind)) ? "登录" + li.text : "";
    return { level, body: issues.map((i) => i.text).join("；"), sub: [left, todo].filter(Boolean).join(" · ") };
  }
  return { level: "ok", body: "登录正常" + (li ? `，${li.text}` : ""), sub: li ? "" : "没带到期时间（老版本 Claude Code 存的登录）" };
}
function acctRegions(a: Account, risks: ServiceCheckItem[]): AcctCell {
  const rr = a.recent_regions ?? { days: 7, locs: [], last_at: null };
  const locs = rr.locs ?? [];
  if (!locs.length) return { level: "info", body: `${rr.days} 天内没有记录`, sub: "切到这个号用过之后才会记" };
  const names = locs.map((c, i) => (
    <Fragment key={c}>
      {i > 0 && "、"}
      <Flag cc={c} />
      {regionZh(c)}
    </Fragment>
  ));
  const last = rr.last_at ? `最近一次 ${ago(rr.last_at)}` : "";
  if (locs.length === 1) return { level: "ok", body: <>只在 {names} 用过</>, sub: last };
  const pts = a.is_active ? risks.find((r) => r.kind === "account_regions")?.points : undefined; // 当前号的这一条计入环境评分
  return {
    level: "warn",
    body: (
      <>
        在 {locs.length} 个地区用过：{names}
        {pts ? <span className={`chip ${pts >= 20 ? "st-error" : "st-warn"}`}>−{pts} 分</span> : <span className="chip">只提醒，不扣分</span>}
      </>
    ),
    sub: [last, "不是你自己用的话，到 claude.ai 的“设置 → 账号 → 活动会话”看看登录着的设备"].filter(Boolean).join(" · "),
  };
}
function acctIncident(a: Account): AcctCell {
  const li = a.last_incident;
  if (!li) return { level: "ok", body: "没有记录" };
  const exit =
    li.loc || li.ip ? (
      <>
        当时出口 {li.loc && <Flag cc={li.loc} />}
        {[li.loc ? regionZh(li.loc) : "", li.ip || ""].filter(Boolean).join(" ")}
      </>
    ) : null;
  return { level: "info", body: `${ago(li.at)}：${li.text || "出过问题"}`, sub: exit };
}
const EXIT_HOST: Record<string, string> = { "claude.ai": "网页版", "api.anthropic.com": "API", "platform.claude.com": "续登录", "mcp-proxy.anthropic.com": "连接器" };
const EXIT_COLS = ["哪一处看到的", "运营商", "测到的时间"];

const EXIT_TOPO_MAX = 6;
const EXIT_TOPO_MCP = 3;
const EXIT_TOPO_PITCH = 50;
const EXIT_TOPO_NODE = 42;
const EXIT_USE: Record<string, string> = { "claude.ai": "登录、网页聊天", "api.anthropic.com": "对话、工具、技能", "platform.claude.com": "换新登录凭据", "mcp-proxy.anthropic.com": "claude.ai 上配的连接器（远程 MCP）" };
const EXIT_COLS_X = {
  plain: [
    [0, 16],
    [24, 60],
    [70, 100],
  ],
  via: [
    [0, 11],
    [16, 31],
    [37, 65],
    [73, 100],
  ],
};
const EXIT_STATE: Record<string, string> = { noinfo: "出口测不了", down: "这次没连上" };
/** 去向叫什么：Anthropic 那三处用固定的名字，中转、远程 MCP 按上次环境检测读到的配置叫，别的写主机名 */
function exitHostName(xl: ExitLog, h: string) {
  const m = (xl.dest?.mcp ?? []).find((x) => x.host === h);
  return EXIT_HOST[h] || (h === xl.dest?.relay ? "第三方中转" : m ? `MCP：${m.name}` : h);
}
interface TopoNode {
  title: string;
  sub: string;
  cls: string;
  ms?: string;
  loc?: string | null;
  tip?: string;
  left: number;
  width: number;
  top: number;
}

/** 连线图的排法（和网页面板的 exitTopoLayout 一样）：本机 →（代理 / VPN）→ 出口 IP → 去向。现在在走的线是实线，以前走过的是虚线；
 *  出口只测得到网页版、API、续登录三处，第三方中转、远程 MCP 服务器、别的网站画在“出口没测”后面，点线 */
function exitTopoLayout(xl: ExitLog, busy: boolean, fresh: boolean) {
  const proxy = xl.via?.proxy ?? [];
  const tunnel = xl.via?.tunnel ?? null;
  const relay = xl.dest?.relay ?? null;
  const link = Object.fromEntries((xl.links ?? []).map((l) => [l.host, l]));
  const between = proxy
    .map((p) =>
      p
        .replace(/^[A-Za-z_]+=|^系统设置 /, "")
        .replace(/^[a-z0-9]+:\/\//i, "")
        .replace(/^\*\*\*@/, ""),
    )
    .concat(tunnel ? [tunnel] : []);
  const hasVia = between.length > 0;
  const X = hasVia ? EXIT_COLS_X.via : EXIT_COLS_X.plain;
  const xe = X[X.length - 2];
  const xd = X[X.length - 1];
  const ips = xl.rows.slice(0, EXIT_TOPO_MAX);
  const seen = new Set(ips.flatMap((r) => r.hosts));
  // 测到过出口的去向（Anthropic 三处在前，然后是中转，再是别的）画成实线 / 虚线；中转、MCP 里没测到出口的留在下面，点线
  const rankHost = (h: string) => (h in EXIT_HOST ? Object.keys(EXIT_HOST).indexOf(h) : h === relay ? 10 : 11);
  const hosts = [...seen].sort((a, b) => rankHost(a) - rankHost(b) || (a < b ? -1 : 1));
  const why = (h: string) => EXIT_STATE[link[h]?.state ?? ""] || "";
  const down = (h: string) => link[h]?.state === "down";
  const relayUnk = !!relay && !seen.has(relay);
  const mcp = (xl.dest?.mcp ?? []).filter((m) => !seen.has(m.host));
  const others = (relayUnk && relay ? [{ title: "第三方中转", sub: ["对话、工具、技能", relay, why(relay)].filter(Boolean).join(" · "), cls: `unk warn${down(relay) ? " bad" : ""}` }] : [])
    .concat(mcp.slice(0, EXIT_TOPO_MCP).map((m) => ({ title: `MCP：${m.name}`, sub: [m.host, why(m.host)].filter(Boolean).join(" · "), cls: `unk${down(m.host) ? " bad" : ""}` })))
    .concat(
      mcp.length > EXIT_TOPO_MCP
        ? [
            {
              title: `另外 ${mcp.length - EXIT_TOPO_MCP} 个 MCP`,
              sub: mcp
                .slice(EXIT_TOPO_MCP)
                .map((m) => m.host)
                .join("、"),
              cls: "unk",
            },
          ]
        : [],
    )
    .concat([{ title: "别的网站", sub: "抓网页、Bash 里的联网命令", cls: "unk" }]);
  // 没设代理、没开 VPN，现在又只有一个出口：别的去向也是从它出去的，直接连到它上面，不另画“出口没测”
  const nowIdx = ips.map((r, i) => (r.now_hosts.length ? i : -1)).filter((i) => i >= 0);
  const direct = !hasVia && nowIdx.length === 1 ? nowIdx[0] : -1;
  const ne = ips.length + (direct < 0 ? 1 : 0);
  const nd = hosts.length + others.length;
  const span = (k: number) => k * EXIT_TOPO_PITCH - (EXIT_TOPO_PITCH - EXIT_TOPO_NODE);
  const H = span(Math.max(ne, nd));
  const y = (k: number, i: number) => (H - span(k)) / 2 + i * EXIT_TOPO_PITCH + EXIT_TOPO_NODE / 2;
  const curve = (x1: number, y1: number, x2: number, y2: number) => `M${x1} ${y1}C${(x1 + x2) / 2} ${y1} ${(x1 + x2) / 2} ${y2} ${x2} ${y2}`;
  const box = (x: number[], yc: number, n: Omit<TopoNode, "left" | "width" | "top">): TopoNode => ({ ...n, left: x[0], width: x[1] - x[0], top: yc - EXIT_TOPO_NODE / 2 });
  const edges: { d: string; cls: string; flow?: boolean }[] = [];
  const hostNow: Record<string, string> = {};
  const nodes: TopoNode[] = [];
  // 对话流量现在发到哪、走哪个出口：没设中转是 API 现在看到的那个 IP；设了中转、它的出口测到了就是它看到的那个，没测到走点线那条
  const API = "api.anthropic.com";
  const conv = relay ? (relayUnk ? null : relay) : API;
  const liveIp = busy && conv ? (ips.find((r) => r.now_hosts.includes(conv))?.ip ?? null) : null;
  const heads = [{ x: X[0], text: "本机" }, ...(hasVia ? [{ x: X[1], text: "代理 / VPN" }] : []), { x: xe, text: "出口" }, { x: xd, text: "去向" }].map((h) => ({ left: h.x[0], width: h.x[1] - h.x[0], text: h.text }));
  const anyNow = ips.some((r) => r.now_hosts.length > 0);
  const from = X[X.length - 3][1]; // 出口左边那一列的右沿
  nodes.push(box(X[0], H / 2, { title: "本机", sub: "这台电脑", cls: anyNow ? "now" : "" }));
  if (hasVia) {
    nodes.push(
      box(X[1], H / 2, {
        title: tunnel && proxy.length ? "代理 + VPN" : tunnel ? "VPN" : "代理",
        sub: between.join("、"),
        tip: proxy.concat(tunnel ? [`VPN 接口 ${tunnel}`] : []).join("；"),
        cls: anyNow ? "now" : "",
      }),
    );
    edges.push({ d: curve(X[0][1], H / 2, X[1][0], H / 2), cls: anyNow ? "now" : "", flow: busy && (!!liveIp || relayUnk) });
  }
  ips.forEach((r, i) => {
    const now = r.now_hosts.length > 0;
    const split = now && xl.split && !r.now_hosts.includes("claude.ai");
    const cls = now ? (split ? "now split" : "now") : "";
    const yi = y(ne, i);
    edges.push({ d: curve(from, H / 2, xe[0], yi), cls, flow: r.ip === liveIp || (i === direct && busy && relayUnk) });
    r.hosts.forEach((h) => {
      const on = r.now_hosts.includes(h);
      if (on) hostNow[h] = cls;
      edges.push({ d: curve(xe[1], yi, xd[0], y(nd, hosts.indexOf(h))), cls: on ? cls : "", flow: r.ip === liveIp && h === conv });
    });
    nodes.push(box(xe, yi, { title: r.ip, loc: r.loc, sub: [r.loc ? regionZh(r.loc) : "", r.org, now ? "" : "以前用过"].filter(Boolean).join(" · "), cls }));
  });
  const yu = y(ne, direct < 0 ? ips.length : direct);
  if (direct < 0) {
    nodes.push(box(xe, yu, { title: "出口没测", sub: "走哪个出口看代理的规则", cls: "unk" }));
    edges.push({ d: curve(from, H / 2, xe[0], yu), cls: "unk", flow: busy && relayUnk });
  }
  // 去向节点：这一处是做什么的、主机名，上次检测的延迟和 Cloudflare 入口机房；这次没连上的标红
  hosts.forEach((h, i) => {
    const l = link[h];
    const use = h === relay ? "对话、工具、技能" : relay && h === API ? "用量、资料（对话改走中转）" : EXIT_USE[h];
    nodes.push(
      box(xd, y(nd, i), {
        title: exitHostName(xl, h),
        sub: [use, EXIT_HOST[h] && !down(h) ? h : "", h in EXIT_HOST ? "" : h, l?.colo && l.state === "ok" ? `经 ${l.colo}` : "", why(h)].filter(Boolean).join(" · "),
        ms: l?.state === "ok" && l.ms != null ? `${l.ms} ms` : down(h) ? "没连上" : "",
        cls: `${hostNow[h] || ""}${h === relay ? " warn" : ""}${down(h) ? " bad" : ""}`.trim(),
      }),
    );
  });
  others.forEach((o, i) => {
    nodes.push(box(xd, y(nd, hosts.length + i), o));
    edges.push({ d: curve(xe[1], yu, xd[0], y(nd, hosts.length + i)), cls: o.cls.includes("bad") ? "unk bad" : "unk", flow: busy && relayUnk && i === 0 });
  });
  if (fresh)
    edges.forEach((e) => {
      if (e.cls.startsWith("now")) e.cls += " ping"; // 刚测完：现在在走的线闪一下
    });
  const rank = (c: string) => (c.startsWith("now") ? 2 : c ? 1 : 0);
  edges.sort((a, b) => rank(a.cls) - rank(b.cls)); // 现在在走的线画在上面
  const label = ips
    .filter((r) => r.now_hosts.length)
    .map((r) => `${r.ip} 走${r.now_hosts.map((h) => exitHostName(xl, h)).join("、")}`)
    .join("；");
  edges.push(...edges.filter((e) => e.flow).map((e) => ({ d: e.d, cls: e.cls.startsWith("now") ? "flow" : "flow dim" }))); // 流动的小点盖在线上
  return { H, nodes, edges, heads, liveIp, hasPast: ips.some((r) => !r.now_hosts.length), hasBad: nodes.some((n) => n.cls.includes("bad")), label: `出口连线图：${label || "现在的出口还没测到"}` };
}

/** 出口记录卡里的连线图。cam 不拦截流量：画的是每类流量发去哪、从哪个出口出去；本机到出口中间经过哪些节点测不到 */
function ExitTopo({ state }: { state: State }) {
  const xl = state.exit_log;
  if (!xl || !xl.rows.length) return null;
  const ss = state.sessions;
  const busy = !!ss?.busy;
  const at = state.region?.checked_at;
  const fresh = Date.now() - Date.parse(at || "") < 8000; // 出口刚测完（8 秒内）
  const t = exitTopoLayout(xl, busy, fresh);
  const dur = Math.max(0.4, 0.9 / Math.max(1, Number(ss?.answering) || 1)); // 回答中的会话越多，小点流得越快
  const relay = xl.dest?.relay ?? null;
  const row = xl.rows.find((r) => r.ip === t.liveIp);
  const links = xl.links ?? [];
  const okN = links.filter((l) => l.state === "ok").length;
  const sum = links.length ? `问了 ${links.length} 处，${okN === links.length ? "都问到了" : `${okN} 处问到了出口`}` : "";
  const out = row ? (
    <>
      ，出口 {!!row.loc && <Flag cc={row.loc} />}
      {row.ip}
      {row.loc ? ` ${regionZh(row.loc)}` : ""}
    </>
  ) : null;
  const legend = [["", "现在在走"]]
    .concat(t.hasPast ? [["past", "以前走过"]] : [])
    .concat([["unk", "出口没单独测"]])
    .concat(xl.split ? [["split", "和网页版不是同一个出口"]] : [])
    .concat(t.hasBad ? [["bad", "这次没连上"]] : [])
    .concat(busy ? [["flow", "对话流量正在走"]] : []);
  return (
    <>
      <div className={`exit-live${busy ? " on" : ""}`}>
        <span className="dot" aria-hidden="true" />
        <span>
          {busy ? (
            <>
              {ss?.answering ? `${ss.answering} 个会话在回答` : "有会话在执行"}，对话流量正走{" "}
              {relay ? (
                <>
                  第三方中转 {relay}
                  {out || "（出口没测到）"}
                </>
              ) : row ? (
                <>API{out}</>
              ) : (
                "API（它的出口还没测到）"
              )}
            </>
          ) : ss?.count ? (
            `开着 ${ss.count} 个 claude 会话，现在没有在回答的`
          ) : (
            "现在没有开着的 claude 会话"
          )}
        </span>
        <span className="sub">{[at ? `出口 ${ago(at)}测的` : "", sum].filter(Boolean).join(" · ")}</span>
      </div>
      <div className="exit-heads" aria-hidden="true">
        {t.heads.map((h) => (
          <span style={{ left: `${h.left}%`, width: `${h.width}%` }} key={h.text}>
            {h.text}
          </span>
        ))}
      </div>
    <div className="exit-topo" style={{ height: t.H, "--flow-dur": `${dur.toFixed(2)}s` } as CSSProperties} role="img" aria-label={t.label}>
      <svg viewBox={`0 0 100 ${t.H}`} preserveAspectRatio="none" aria-hidden="true">
        {t.edges.map((e, i) => (
          <path d={e.d} className={e.cls || undefined} key={i} />
        ))}
      </svg>
      {t.nodes.map((n, i) => (
        <div className={`tn${n.cls ? ` ${n.cls}` : ""}`} style={{ left: `${n.left}%`, width: `${n.width}%`, top: n.top }} title={n.tip || [n.title, n.sub].filter(Boolean).join(" · ")} key={i}>
          <b>
            {!!n.loc && <Flag cc={n.loc} />}
            {n.title}
          </b>
          {n.sub ? <span className="sub">{n.sub}</span> : null}
          {n.ms ? <span className="ms">{n.ms}</span> : null}
        </div>
      ))}
    </div>
      <div className="exit-legend" aria-hidden="true">
        {legend.map(([c, n]) => (
          <span key={n}>
            <i className={c || undefined} />
            {n}
          </span>
        ))}
      </div>
    </>
  );
}

/** 图下面：最近的出口变化（哪一处什么时候从哪个出口换到哪个） */
function ExitMoves({ xl }: { xl: ExitLog }) {
  const moves = xl.moves ?? [];
  if (!moves.length) return null;
  const side = (ip: string, loc: string | null) => (
    <>
      {!!loc && <Flag cc={loc} />}
      {ip}
      {!!loc && <span className="sub">{regionZh(loc)}</span>}
    </>
  );
  return (
    <div className="exit-moves">
      <h4>最近的出口变化</h4>
      <ul>
        {moves.map((m, i) => (
          <li key={i}>
            <span className="when">{m.at ? fmtTime(m.at) : ""}</span>
            <b>{exitHostName(xl, m.host)}</b>
            <span className="mv">
              {side(m.from_ip, m.from_loc)} → {side(m.to_ip, m.to_loc)}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** “各类流量走哪条线”的说明（和网页面板的 exitKinds 一样） */
function ExitKinds({ xl }: { xl: ExitLog }) {
  const relay = xl.dest?.relay ?? null;
  const mcp = xl.dest?.mcp ?? [];
  const items = [
    [
      "对话、调用工具的结果、技能（skill）",
      `都在发给 API（api.anthropic.com）的请求里：工具在本机执行，结果随下一次请求发出去；技能是本机的文件，自己不联网。${relay ? `现在设了第三方中转，Claude Code 的这些请求改发到 ${relay}。` : ""}`,
    ],
    ["联网搜索（WebSearch）", "在 Anthropic 那边执行，本机只发 API 请求。"],
    ["抓网页（WebFetch）、Bash 里的 curl / git / npm", "从本机直接连目标网站，走本机的代理设置；去的网站不固定，出口 cam 不测。"],
    ["MCP 服务器", `${mcp.length ? `远程的 ${mcp.length} 个直接连它们自己的地址（${mcp.map((m) => m.host).join("、")}），在 Cloudflare 后面的测得到它看到的出口；` : "没有配远程的；"}本机运行的由它自己的程序去联网，cam 看不到。`],
    ["登录、续登录", "登录走 claude.ai，续登录（换新登录凭据）走 platform.claude.com。"],
  ];
  return (
    <details className="exit-kinds">
      <summary>各类流量走哪条线</summary>
      <ul>
        {items.map(([k, v]) => (
          <li key={k}>
            <b>{k}</b>
            <span>{v}</span>
          </li>
        ))}
      </ul>
    </details>
  );
}

/** “出口记录”卡（state.exit_log）：这台电脑测到过的出口按 IP 去重，一个 IP 一行——哪几处看到过（网页版 claude.ai、
 *  Claude Code 的 API、续登录的地址，代理按域名分流时三处可能不一样）、运营商和 IP 类型、第一次和最近一次测到、当时在用的号 */
function ExitLogCard({ state }: { state: State }) {
  const { mask } = usePrefs();
  const xl = state.exit_log;
  if (!xl) return null; // 旧版后台不记
  const hostNames = (hs: string[]) => hs.map((h) => exitHostName(xl, h)).join("、");
  const d = xl.day;
  const more = xl.total - xl.rows.length;
  const note = !xl.since
    ? "还没开始记录：下一次环境检测之后开始记。"
    : `从 ${fmtTime(xl.since)} 开始记录${more > 0 ? `，这里列最近 ${xl.rows.length} 个，更早的 ${more} 个在“导出诊断”里` : ""}。`;
  return (
    <div className="cards one">
      <div className="panel ecard c-exits">
        <h3>
          <Ico name="pin" />
          出口记录 <span className="chip">{xl.total} 个 IP</span>
          {d.ips > 1 && (
            <span className={`chip${d.locs > 1 ? " st-warn" : ""}`}>
              {d.hours} 小时内 {d.ips} 个 IP{d.locs > 1 ? `、${d.locs} 个地区` : ""}
            </span>
          )}
          {xl.split && <span className="chip st-warn">几处出口不一样</span>}
        </h3>
        <ExitTopo state={state} />
        {!!xl.rows.length && <ExitMoves xl={xl} />}
        {!!xl.rows.length && <ExitKinds xl={xl} />}
        {!!xl.rows.length && (
          <div className="acct-grid">
            <div className="ag-h">出口 IP</div>
            {EXIT_COLS.map((c) => (
              <div className="ag-h" key={c}>
                {c}
              </div>
            ))}
            {xl.rows.map((r) => {
              const what = [r.org, r.city].filter(Boolean).join(" · ");
              const type = r.ip_type ? IP_TYPE[r.ip_type] || r.ip_type : "";
              const part = r.now_hosts.length && r.now_hosts.length < r.hosts.length ? `现在只有${hostNames(r.now_hosts)}走这个` : "";
              const accs = r.accounts.map((n) => maskMail(n, mask)).join("、");
              const cells = [
                { body: hostNames(r.hosts), sub: part },
                { body: what || type || "没查到", sub: what ? type : "" },
                { body: `最近 ${ago(r.at)} · ${r.times} 次`, sub: [r.first_at ? `第一次 ${fmtTime(r.first_at)}` : "", accs ? `当时在用：${accs}` : ""].filter(Boolean).join(" · ") },
              ];
              return (
                <Fragment key={r.ip}>
                  <div className="ag-name">
                    <span className="ip">
                      {!!r.loc && <Flag cc={r.loc} />}
                      {r.ip}
                    </span>
                    <span className="chips">
                      {!!r.now_hosts.length && <span className="chip live">现在的出口</span>}
                      {!!r.loc && <span className="chip">{regionZh(r.loc)}</span>}
                    </span>
                  </div>
                  {cells.map((c, i) => (
                    <div className="ag-cell" data-col={EXIT_COLS[i]} key={EXIT_COLS[i]}>
                      <span className="v">
                        {c.body}
                        {c.sub ? <span className="sub">{c.sub}</span> : null}
                      </span>
                    </div>
                  ))}
                </Fragment>
              );
            })}
          </div>
        )}
        <p className="hint">
          {xl.split ? "现在几处看到的出口 IP 不一样，多半是代理按域名分流了：各处看到的是不同的出口。" : ""}
          {note}
          {xl.rows.length
            ? `点线是出口没单独测的去向（没设代理、只有一个出口时直接连在这个出口上）；去向右上角是上次检测的延迟，“经 XXX”是 Cloudflare 接进来的机房。有 claude 会话在回答时，对话流量走的那条线上有小点在流动，回答的会话越多流得越快；出口刚测完时现在在走的线闪一下（会话状态每几秒更新一次，出口是每次环境检测时测的）${xl.rows.length > EXIT_TOPO_MAX ? `；只画最近 ${EXIT_TOPO_MAX} 个 IP` : ""}。cam 不拦截流量：图上是每类流量发去哪、从哪个出口出去，不是逐个请求的记录；本机到出口中间经过哪些节点测不到。代理、中转、MCP 是上次环境检测时读的（MCP 包括各个项目的 .mcp.json）；中转和远程 MCP 在 Cloudflare 后面才测得到出口，“外部 IP 查询”关掉时不测。`
            : ""}
          同一个 IP 只列一行；网页版（claude.ai）、API（Claude Code 的请求）、续登录、连接器（mcp-proxy）四处，加上测得到的中转和远程 MCP，分开测、分开记。运营商只查网页版看到的那个 IP。出口是
          cam 每次环境检测时记的，没开着 cam 的时候不记；“设置”里点“清除地区记录”会一起清掉。
        </p>
      </div>
    </div>
  );
}

function AccountsCard({ state }: { state: State }) {
  const { mask } = usePrefs();
  const accs = state.accounts.filter((a) => a.kind === "claude_code");
  if (!accs.length || !accs.some((a) => a.recent_regions)) return null; // 没有 Claude Code 号，或者旧版后台不给 recent_regions
  const rows = accs.map((a) => ({ a, cells: [acctLogin(a), acctRegions(a, state.risks ?? []), acctIncident(a)] }));
  const flagged = rows.filter((r) => r.cells.some((c) => c.level === "warn" || c.level === "bad")).length;
  const days = accs.find((a) => a.recent_regions)?.recent_regions?.days ?? 7;
  return (
    <div className="cards one">
      <div className="panel ecard c-accts">
        <h3>
          <Ico name="user" />各账号 <span className="chip">{accs.length} 个 Claude Code 账号</span>
          {flagged ? <span className="chip st-warn">{flagged} 个要留意</span> : <span className="chip c-ok">都正常</span>}
        </h3>
        <div className="acct-grid">
          <div className="ag-h">账号</div>
          <div className="ag-h">登录</div>
          <div className="ag-h">{days} 天内用过的地区</div>
          <div className="ag-h">最近出的事</div>
          {rows.map(({ a, cells }) => (
            <Fragment key={a.id}>
              <div className="ag-name">
                {maskMail(nameOf(a), mask)}
                <span className="chips">
                  {a.is_active && <span className="chip live">正在用</span>}
                  <PlanChip a={a} />
                </span>
              </div>
              {cells.map((c, i) => (
                <div className="ag-cell" data-col={ACCT_COLS[i]} key={ACCT_COLS[i]}>
                  <i className={`dot ${c.level}`} />
                  <span className="v">
                    {typeof c.body === "string" ? maskMail(c.body, mask) : c.body}
                    {c.sub ? <span className="sub">{typeof c.sub === "string" ? maskMail(c.sub, mask) : c.sub}</span> : null}
                  </span>
                </div>
              ))}
            </Fragment>
          ))}
        </div>
        <p className="hint">
          保存几个号都不扣分。只有正在用的号在多个地区用过才计入环境评分，其它号只列出来。地区是 cam 每次检测和切换时记的出口，没开着 cam 的时候不记。
        </p>
      </div>
    </div>
  );
}

/** 环境区块：出口 IP 一张卡、环境评分一张卡（每个信号一行），点“重新检测”在下面展开完整检测结果。只提醒，不拦 */
function EnvCard({ state, sc }: { state: State; sc: ServiceCheckState }) {
  const ready = !!(state.region?.status && state.risk_score);
  const hasLog = ready && !!state.risk_log; // 检测过才有分数可记
  // 点了“重新检测”之后结果出来时滚到它那里：结果在三张卡下面，停在页面顶上的话看不出来它出来了
  const result = useRef<HTMLDivElement>(null);
  const shown = !!sc.items;
  const wasChecking = useRef(false);
  useEffect(() => {
    if (wasChecking.current && !sc.checking && shown) {
      const el = result.current;
      const top = el ? el.getBoundingClientRect().top : 0;
      if (el && (top < 0 || top > window.innerHeight * 0.6)) el.scrollIntoView({ block: "start", behavior: "smooth" });
    }
    wasChecking.current = sc.checking;
  }, [sc.checking, shown]);
  return (
    <section className="block" id="env" aria-label="环境状态">
      <div className="sec-head">
        <h2>环境</h2>
        <span className="hint">本机能看到的信号：出口 IP、IP 类型、代理 / VPN、时区语言、出口变化、账号地区、安全项。只提醒，不拦任何操作</span>
        <EnvActs label={ready ? "重新检测" : "立即检测"} sc={sc} />
      </div>
      {sc.progress && <ProgressCard title="环境检测" p={sc.progress} />}
      <OverviewCard state={state} />
      <div className={`cards env${hasLog ? "" : " nolog"}`}>
        <ExitCard reg={state.region} />
        <ScoreCard state={state} />
        {hasLog && <ScoreLogCard state={state} />}
      </div>
      <ExitLogCard state={state} />
      <AccountsCard state={state} />
      <RegionsCard state={state} />
      <div id="env-result" ref={result}>
        {sc.items && sc.kept && <ProgressKept title="环境检测" p={sc.kept} />}
        {sc.items && <CheckList items={sc.items} />}
      </div>
    </section>
  );
}

export default function App() {
  const [state, setState] = useState<State | null>(null);
  // 7 天额度节奏线的点（/api/usage-samples）：账号数据更新了就重新要一次，问不到就不画线（节奏的结论在 state 里）
  const [paceSeries, setPaceSeries] = useState<Record<string, Points>>({});
  const stamp = state?.generated_at;
  useEffect(() => {
    if (!stamp) return;
    let stale = false;
    api<UsageSamples>("GET", "/api/usage-samples")
      .then((r) => {
        if (!stale) setPaceSeries(Object.fromEntries(Object.entries(r.accounts || {}).map(([id, v]) => [id, v.points || []])));
      })
      .catch(() => {
        if (!stale) setPaceSeries({});
      });
    return () => {
      stale = true;
    };
  }, [stamp]);
  const stateRef = useRef<State | null>(null);
  stateRef.current = state;
  const stateSeq = useRef(0); // 每次整份换状态加一：在这之前问的 /api/state 回来了也不要
  const lightPolling = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const busyRef = useRef(false);
  const [editing, setEditing] = useState<Account | null>(null);
  const [adding, setAdding] = useState(false);
  const [choice, setChoice] = useState<SwitchChoice | null>(null); // 有会话在跑时的三选一
  const [removing, setRemoving] = useState<Account | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(() => {
    try {
      return localStorage.getItem("cam-selected");
    } catch {
      return null;
    }
  });
  const select = (a: Account) => {
    setSelectedId(a.id);
    try {
      localStorage.setItem("cam-selected", a.id);
    } catch {
      /* 存不了就只在本次会话里记住 */
    }
  };
  const [tab, setTabRaw] = useState<Tab>(savedTab);
  const tabRef = useRef<Tab>(tab);
  tabRef.current = tab;
  const [vault, setVault] = useState(false); // 账号资料与邮箱：开着时占整页，页签都不选中
  const setTab = (t: Tab) => {
    setTabRaw(t);
    setVault(false);
    try {
      localStorage.setItem("cam-tab", t);
    } catch {
      /* 存不了就只在本次打开时记住 */
    }
  };
  const onTabKey = (e: React.KeyboardEvent<HTMLDivElement>) => {
    // 方向键在页签间移动并切过去，Home / End 到头尾
    const i = TABS.findIndex(([v]) => v === tab);
    const j = ({ ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: TABS.length - 1 } as Record<string, number>)[e.key];
    if (j === undefined) return;
    e.preventDefault();
    const next = TABS[(j + TABS.length) % TABS.length][0];
    setTab(next);
    e.currentTarget.querySelector<HTMLButtonElement>(`[data-tab="${next}"]`)?.focus();
  };
  const [toastMsg, setToastMsg] = useState<{ text: string; bad: boolean } | null>(null);
  const toastTimer = useRef<number>();
  const [, tick] = useState(0);
  const prefs = usePrefs();

  // ms：话长、要人看完的多留一会儿
  const toast = useCallback((text: string, bad = false, ms?: number) => {
    setToastMsg({ text, bad });
    window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToastMsg(null), ms || (bad ? 5000 : 2600));
  }, []);
  // 账号卡上点了“重新登录”：这个号绑了能收信的邮箱、账号库也解锁着，就打开“账号资料与邮箱”开始等登录邮件
  const [vaultWait, setVaultWait] = useState<VaultWaitFor | null>(null);
  useEffect(() => {
    const onRelogin = async (event: Event) => {
      const a = (event as CustomEvent<{ id: string; email: string }>).detail;
      try {
        const vs = await api<VaultState>("GET", "/api/vault");
        if (!vs.unlocked) return;
        const email = (a.email || "").toLowerCase();
        const hit = vs.entries.find((e) => (e.account_id === a.id || (!!email && e.email.toLowerCase() === email)) && e.connected && e.provider !== "credential");
        if (!hit) return;
        setVault(true);
        setVaultWait({ account_id: a.id, email: a.email || "", at: Date.now() });
        toast(`邮箱 ${hit.email} 已经开始等登录邮件，来了直接在这里点`);
      } catch {
        /* 账号库没装或读不了：只复制命令 */
      }
    };
    window.addEventListener("cam-relogin", onRelogin);
    return () => window.removeEventListener("cam-relogin", onRelogin);
  }, [toast]);

  /** 操作接口直接给回来的新状态 */
  const putState = useCallback((s: State) => {
    stateSeq.current += 1;
    setState(s);
  }, []);

  const load = useCallback(async () => {
    const seq = ++stateSeq.current;
    try {
      const s = await api<State>("GET", "/api/state");
      if (seq !== stateSeq.current) return; // 后问的那次（或某个操作的结果）已经用上了：先问后到的这份是旧的
      setState(s);
      setError(null);
    } catch (e) {
      if (seq === stateSeq.current) setError((e as Error).message);
    }
  }, []);

  // 红绿灯要跟上 Claude Code 的状态（在不在执行、是不是弹着确认等你）：窗口开着时每 15 秒问一次，变了才换，而且只换这两项，
  // generated_at 不动，本机用量和规则不会跟着重新取。等着的切换有变化、当前号换了、后端的提醒变了，才整份换掉（和手机面板一样）
  const pollLight = useCallback(async () => {
    if (document.hidden || lightPolling.current || busyRef.current) return;
    if (!stateRef.current) return void load(); // 一开始就没问到：隔一会儿再试
    lightPolling.current = true;
    const seq = stateSeq.current;
    try {
      const s = await api<State>("GET", "/api/state");
      const cur = stateRef.current;
      if (seq !== stateSeq.current || busyRef.current || !cur) return; // 这期间状态整份换过，或者正在做别的操作：这份不用了
      if (headOf(s) !== headOf(cur)) {
        putState(s);
        setError(null);
      } else if (lightOf(s) !== lightOf(cur)) {
        setState((p) => p && { ...p, sessions: s.sessions, attention: s.attention, exit_log: s.exit_log });
      }
    } catch {
      /* 这一轮没问到：灯先不动，下一轮再问 */
    } finally {
      lightPolling.current = false;
    }
  }, [load, putState]);

  // 窗口打开、回到前台时：当前账号的用量超过一分钟没更新就顺手查一次。只查当前账号、只发一个请求，
  // 刚查过没有由后端判断（刚查过就原样给回现在的状态）；没查到不打扰，数字还是上一次的
  const freshening = useRef(false);
  const freshen = useCallback(async () => {
    if (freshening.current || busyRef.current || document.hidden) return;
    freshening.current = true;
    const seq = stateSeq.current;
    try {
      const s = await api<State>("POST", "/api/refresh/current", {});
      if (!busyRef.current && seq === stateSeq.current) putState(s);
    } catch {
      /* 自动查的这一次没成 */
    } finally {
      freshening.current = false;
    }
  }, [putState]);

  useEffect(() => {
    load(); // 刚启动时后台本来就会把全部账号查一遍，这里不用再查
    const unsubs = [
      onEvent("state-changed", () => load()),
      onEvent<{ message: string; bad?: boolean }>("toast", (p) => toast(p.message, !!p.bad)),
    ];
    const t = window.setInterval(() => tick((n) => n + 1), 60000); // 倒计时每分钟更新
    const light = window.setInterval(() => void pollLight(), 15000);
    const fast = window.setInterval(() => tabRef.current === "env" && void pollLight(), 5000); // 环境页开着：连线图跟得紧一点
    const vis = () => {
      if (document.hidden) return;
      void load();
      void freshen();
    };
    document.addEventListener("visibilitychange", vis);
    // 页面上任何一段命令（<code>），点一下就复制；账号库里显示出来的密码有自己的“复制密码”按钮，不走这里
    const copyCode = (ev: MouseEvent) => {
      const c = (ev.target as HTMLElement | null)?.closest?.("code");
      if (!c || c.closest(".vault-revealed") || c.closest("button, a")) return;
      const text = c.textContent?.trim();
      if (text) void copyText(text).then((ok) => toast(ok ? `已复制：${text}` : "这里复制不了，手动选中复制吧", !ok));
    };
    document.addEventListener("click", copyCode);
    return () => {
      unsubs.forEach((p) => p.then((f) => f()));
      window.clearInterval(t);
      window.clearInterval(light);
      window.clearInterval(fast);
      document.removeEventListener("visibilitychange", vis);
      document.removeEventListener("click", copyCode);
    };
  }, [load, toast, pollLight, freshen]);

  // 当前账号最前；同类账号按 5 小时余量从多到少
  const sorted = useMemo(() => {
    if (!state) return [];
    return [...state.accounts].sort((x, y) => {
      if (x.is_active !== y.is_active) return x.is_active ? -1 : 1;
      if (x.kind !== y.kind) return KIND_ORDER.indexOf(x.kind) - KIND_ORDER.indexOf(y.kind);
      const ux = x.usage?.five_hour?.utilization ?? 999;
      const uy = y.usage?.five_hour?.utilization ?? 999;
      return ux - uy;
    });
  }, [state]);

  const selected = sorted.find((a) => a.id === selectedId) || sorted.find((a) => a.is_active) || sorted[0] || null;
  const badCount = sorted.filter((a) => a.health?.level === "error").length;
  // 环境卡的检测结果放在这里：卡片在顶部和底部之间移动时结果不丢
  const envSc = useServiceCheck(toast, load);
  // 命令历史里的密钥：先问后端有几条、在哪几个文件（不动），给人看清楚、确认了才清。不留备份：备份里还会有密钥
  const [confirmAsk, setConfirmAsk] = useState<ConfirmAsk | null>(null);
  const [histBusy, setHistBusy] = useState(false);
  const dropCheck = envSc.drop;
  const cleanHistory = useCallback(async () => {
    const apply = async () => {
      setHistBusy(true);
      try {
        const r = await api<HistCleanResult>("POST", "/api/history/clean", { apply: true });
        if (r.state) putState(r.state);
        const bad = r.files.filter((f) => f.error);
        if (!bad.length) dropCheck("history_key");
        const badText = bad.length ? `有 ${bad.length} 个文件没清成（${bad.map((f) => `${f.path}：${f.error}`).join("；")}）` : "";
        toast(
          r.removed ? `已去掉 ${r.removed} 条命令${badText ? "，" + badText : ""}。${HIST_NOTE}` : badText || "命令历史里已经没有带密钥的命令了",
          !!bad.length,
          r.removed || bad.length ? 12000 : undefined,
        );
      } catch (e) {
        toast((e as Error).message, true);
      } finally {
        setHistBusy(false);
      }
    };
    setHistBusy(true);
    try {
      const plan = await api<HistCleanResult>("POST", "/api/history/clean", {});
      const todo = plan.files.filter((f) => f.removed);
      const skip = plan.files.filter((f) => f.error).map((f) => `${f.path}：${f.error}`).join("；");
      if (!todo.length) {
        await apply(); // 没有要清的也走一遍：后端顺手把环境里那条提醒换成现在的（人已经自己清过了）
        return;
      }
      setConfirmAsk({
        title: "清掉命令历史里的密钥",
        ok: "清掉",
        danger: true,
        body:
          `会从命令历史里去掉带密钥的命令，一共 ${plan.removed} 条：\n${todo.map((f) => `· ${f.path}　${f.removed} 条`).join("\n")}\n` +
          `别的历史不动。不留备份（备份里还会有密钥），去掉了找不回来。\n${HIST_NOTE}。` +
          (skip ? `\n没法清的：${skip}` : ""),
        onOk: () => void apply(),
      });
    } catch (e) {
      toast((e as Error).message, true);
    } finally {
      setHistBusy(false);
    }
  }, [toast, putState, dropCheck]);
  const histClean = useMemo(() => ({ busy: histBusy, clean: () => void cleanHistory() }), [histBusy, cleanHistory]);
  const lastFetch = (state?.accounts ?? []).map((a) => a.usage?.fetched_at).filter((x): x is string => !!x).sort().pop();
  // 环境有风险时把环境状态卡放到最上面，没风险时放到账号详情下面
  const risky = !!(state?.risk_score && state.region?.status && state.risk_score.grade !== "low");
  const firstRisk = (state?.risks ?? []).find((x) => x.level === "bad" || x.level === "warn")?.text;
  // Anthropic 那边的严重状况（官方状态页的故障、服务端错误）不扣分，分数看不出来：单独提醒一句
  const outage = (state?.risks ?? []).find((x) => x.notice && x.level === "bad");
  // 一天之内刚降下来的：说一声是从几分降的，原因在环境页的“分数变化”里
  const lastCh = state?.risk_log?.changes?.[0];
  const scoreDrop =
    lastCh && lastCh.score < lastCh.prev && (!lastCh.at || Date.now() - new Date(lastCh.at).getTime() < 86400e3)
      ? `（${lastCh.at ? ago(lastCh.at) : "刚刚"}从 ${lastCh.prev} 分降下来）`
      : "";
  // 选中的卡不在可见范围时，把账号条滑到它
  useEffect(() => {
    const strip = document.querySelector<HTMLElement>(".strip");
    const cur = strip?.querySelector<HTMLElement>(".tile.sel");
    if (!strip || !cur) return;
    const l = cur.getBoundingClientRect().left - strip.getBoundingClientRect().left + strip.scrollLeft;
    if (l < strip.scrollLeft || l + cur.offsetWidth > strip.scrollLeft + strip.clientWidth) strip.scrollLeft = Math.max(0, l - 3);
  }, [selected?.id, tab, vault, sorted.map((a) => a.id).join(",")]); // 回到账号页、列表重新排序后也要滑到选中的卡

  const run = async (key: string, fn: () => Promise<void>) => {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(key);
    try {
      await fn();
    } catch (e) {
      toast((e as Error).message, true);
    } finally {
      busyRef.current = false;
      setBusy(null);
    }
  };

  const refresh = (id?: string) =>
    run(id || "all", async () => {
      const s = await api<State>("POST", "/api/refresh", id ? { id } : {});
      putState(s);
      const errs = s.accounts.filter((a) => (!id || a.id === id) && a.usage?.error).length;
      toast(errs ? `已刷新，${errs} 个账号没拿到用量` : id && s.accounts.find((a) => a.id === id)?.kind === "claude_desktop" ? "已重新读取本地额度记录" : "用量已更新");
    });

  const switchTo = (a: Account, mode?: "wait" | "now") =>
    run(a.id, async () => {
      const r = await api<SwitchResult>("POST", `/api/accounts/${a.id}/switch`, mode ? { mode } : undefined);
      // 有 claude 会话在跑：让用户选等会话结束再切，还是现在就切
      if (r.choice_required) {
        setChoice({ account: a, message: r.message });
        return;
      }
      toast(r.message);
      await load();
    });

  const cancelPending = () =>
    run("pending", async () => {
      putState(await api<State>("DELETE", "/api/pending-switch"));
      toast("已取消等待");
    });

  const openWeb = (a: Account) =>
    run(a.id, async () => {
      const r = await api<{ message: string }>("POST", `/api/accounts/${a.id}/open`);
      toast(r.message);
      await load();
    });

  const saveEdit = (a: Account, v: EditValues) =>
    run(a.id, async () => {
      putState(await api<State>("PATCH", `/api/accounts/${a.id}`, v));
      setEditing(null);
      toast("已保存");
    });

  // logout：当前登录的 Claude Code 号，先退出它在 Claude Code 里的登录再移除（回话的 removed 里写着退没退出、还有几个会话开着）
  const remove = (a: Account, logout = false) =>
    run(a.id, async () => {
      const { removed, ...next } = await api<State>("DELETE", `/api/accounts/${a.id}${logout ? "?logout=1" : ""}`);
      putState(next);
      setRemoving(null);
      setEditing(null);
      if (selectedId === a.id) setSelectedId(null);
      toast(removed?.message || "已移除。Claude Code 的项目和会话都还在，凭据在备份目录里", false, removed?.logged_out ? 12000 : undefined);
    });

  // 检测新登录：Claude Code 里 /login 换了号之后点一下，是新账号就保存，不是就说明已经存过（和手机面板一致）
  const detectLogin = () =>
    run("detect", async () => {
      const before = new Set((state?.accounts ?? []).map((a) => a.id));
      const s = await api<State>("POST", "/api/accounts", { kind: "claude_code" });
      putState(s);
      const added = s.accounts.find((a) => !before.has(a.id));
      const cur = s.accounts.find((a) => a.kind === "claude_code" && a.is_active);
      if (added) {
        select(added);
        toast(`发现新账号，已保存：${added.label || added.email}`);
      } else {
        toast(cur ? `Claude Code 现在登录的是"${cur.label || cur.email}"，已经保存过了` : "没有发现新登录");
      }
    });

  const add = (v: AddValues) =>
    run("add", async () => {
      putState(await api<State>("POST", "/api/accounts", v));
      setAdding(false);
      toast(
        v.kind === "claude_code"
          ? "已导入当前登录的账号"
          : v.kind === "claude_desktop"
            ? v.use_current
              ? "已绑定原有 Claude 桌面版配置。打开时会退出并重启客户端"
              : "已添加。点「切换桌面版」，首次在 Claude 窗口里登录"
            : "已添加",
      );
    });

  return (
    <div className="wrap">
      <header className="top">
        <h1>Claude 账号</h1>
        {state && <StatusLight state={state} />}
        {state && (
          <span className="host">
            {state.host}（{state.platform}）
            {state.region?.status === "supported" && <span className="reg-ok"> · 出口 {state.region.loc} ✓</span>}
            {state.region?.status === "unsupported" && (
              <span className="reg-bad"> · 出口 {state.region.loc} ⚠ 不在支持名单</span>
            )}
            {state.region?.status === "unknown" && <span> · 出口地区未知</span>}
            {state.risk_score && state.region?.status && (
              <span
                className={`risk ${state.risk_score.grade}`}
                title={`环境评分（越高越安全）：${state.risk_score.label}。${state.risk_score.advice}`}
              >
                环境 {state.risk_score.score}
              </span>
            )}
          </span>
        )}
        <span className="spacer" />
        <ThemeToggle toast={toast} />
        <button className="btn quiet" aria-pressed={vault} onClick={() => setVault(!vault)}>
          {vault ? "收起账号资料" : "账号资料与邮箱"}
        </button>
        <button className="btn" disabled={!!busy} onClick={() => refresh()}>
          {busy === "all" ? "刷新中…" : "刷新用量"}
        </button>
      </header>
      <div className="tabrow">
        <div className="tabs" role="tablist" aria-label="页面" onKeyDown={onTabKey}>
          {TABS.map(([v, t]) => (
            <button
              key={v}
              type="button"
              role="tab"
              data-tab={v}
              id={`tab-${v}`}
              aria-controls={`pane-${v}`}
              aria-selected={!vault && tab === v}
              tabIndex={tab === v ? 0 : -1}
              onClick={() => setTab(v)}
            >
              {t}
              {v === "sessions" && !!state?.sessions?.count && <span className="n">{state.sessions.count}</span>}
            </button>
          ))}
        </div>
        {lastFetch && <span className="hint">{ago(lastFetch) === "刚刚" ? "用量刚刚更新" : `用量 ${ago(lastFetch)}更新`}</span>}
      </div>

      {vault ? (
        <AccountVault accounts={state?.accounts || []} onAccountsChanged={putState} toast={toast} waitFor={vaultWait} />
      ) : tab === "usage" ? (
        <div className="pane" role="tabpanel" id="pane-usage" aria-labelledby="tab-usage">
          {state ? <LocalUsage accounts={state.accounts} stamp={state.generated_at} /> : <Loading />}
        </div>
      ) : tab === "sessions" ? (
        <div className="pane" role="tabpanel" id="pane-sessions" aria-labelledby="tab-sessions">
          <Sessions />
        </div>
      ) : tab === "env" ? (
        <div className="pane" role="tabpanel" id="pane-env" aria-labelledby="tab-env">
          {state ? (
            <HistClean.Provider value={histClean}>
              <EnvCard state={state} sc={envSc} />
            </HistClean.Provider>
          ) : (
            <Loading />
          )}
        </div>
      ) : tab === "settings" ? (
        <div className="pane" role="tabpanel" id="pane-settings" aria-labelledby="tab-settings">
          {state && <Rules accounts={state.accounts} stamp={state.generated_at} toast={toast} />}
          {inTauri && <PhoneAccess toast={toast} />}
          {inTauri && (
            <section className="block">
              <h2>数据</h2>
              <div className="panel">
                <p className="hint">
                  账号和凭据保存在 <code>~/.claude-accounts</code>，与脚本版 <code>cam</code> 共用。每次切换前的登录状态都会备份在 backups 目录，保留最近 30 份。
                </p>
                <button className="btn" onClick={() => command("open_data_dir").catch((e) => toast((e as Error).message, true))}>
                  打开数据目录
                </button>
              </div>
            </section>
          )}
          <Privacy toast={toast} onChanged={load} onCleared={envSc.reset} />
          {state && (
            <p className="hint foot">
              后端：{state.backend} {state.version}，数据更新于 {new Date(state.generated_at).toLocaleString()}
            </p>
          )}
        </div>
      ) : (
        <main className="pane" role="tabpanel" id="pane-accounts" aria-labelledby="tab-accounts" aria-live="polite">
          {state?.warning && (
            <div className="notice" role="alert">
              ⚠ {state.warning}
            </div>
          )}
          {state?.pending_switch && (
            <div className="notice pending" role="status">
              <span className="n-text">{state.pending_switch.message}</span>
              <button className="btn" disabled={!!busy} onClick={cancelPending}>
                取消等待
              </button>
            </div>
          )}
          {error && (
            <div className="panel empty">
              <h2>读取账号失败</h2>
              <p className="hint">{error}</p>
            </div>
          )}
          {state && risky && state.risk_score && (
            <div className={`notice env-brief ${state.risk_score.grade}`} role="status">
              <span className="n-text">
                环境评分 <b>{state.risk_score.score}/100</b>：{state.risk_score.label}
                {scoreDrop}
                {firstRisk ? ` · ${firstRisk}` : ""}
              </span>
              <button type="button" className="btn quiet" onClick={() => setTab("env")}>
                查看详情
              </button>
            </div>
          )}
          {outage && (
            <div className="notice env-brief medium" role="status">
              <span className="n-text">{outage.text} · 这是 Anthropic 那边的状况，不是本机环境的问题，不扣环境评分</span>
              <button type="button" className="btn quiet" onClick={() => setTab("env")}>
                查看详情
              </button>
            </div>
          )}
          {state && !state.accounts.length && (
            <div className="panel empty">
              <h2>还没有账号</h2>
              <p className="hint">先把这台电脑上当前登录的 Claude Code 账号存进来。以后你在 Claude Code 里登录新账号，这里会自动发现并保存。</p>
              <p>
                <button className="btn primary" disabled={!!busy} onClick={() => add({ kind: "claude_code" })}>
                  导入当前登录
                </button>
              </p>
              <p className="hint">
                用 Claude 桌面版、网页版 claude.ai 或 API Key：
                <button className="btn" disabled={!!busy} onClick={() => setAdding(true)}>
                  添加账号
                </button>
              </p>
            </div>
          )}
          {selected && (
            <>
              <SummaryBar accounts={sorted} />
              <div className="sec-head">
                <h2>账号 · {sorted.length} 个</h2>
                <span className="hint">
                  {badCount > 0 && <span className="bad-count">{badCount} 个异常</span>}
                  {badCount > 0 && " · "}
                  点账号卡看详情
                </span>
                <span className="sec-acts">
                  <span className="seg-mini" role="group" aria-label="额度显示">
                    <button type="button" aria-pressed={!prefs.remain} onClick={() => setPref("remain", false)}>
                      已用
                    </button>
                    <button type="button" aria-pressed={prefs.remain} onClick={() => setPref("remain", true)}>
                      剩余
                    </button>
                  </span>
                  <button
                    type="button"
                    className="btn quiet"
                    aria-pressed={prefs.mask}
                    title="截图分享时把邮箱显示成 ch***@y***.com"
                    onClick={() => setPref("mask", !prefs.mask)}
                  >
                    {prefs.mask ? "显示邮箱" : "邮箱打码"}
                  </button>
                  <button
                    className="btn quiet"
                    disabled={!!busy}
                    title="检查 Claude Code 现在登录的是不是新账号，是就保存"
                    onClick={detectLogin}
                  >
                    {busy === "detect" ? "检测中…" : "检测新登录"}
                  </button>
                  <button className="btn quiet" disabled={!!busy} onClick={() => setAdding(true)}>
                    ＋ 添加账号
                  </button>
                </span>
              </div>
              <div className="strip">
                {sorted.map((a) => (
                  <AccountTile key={a.id} a={a} selected={a.id === selected.id} onSelect={select} points={paceSeries[a.id]} sessions={state?.sessions} />
                ))}
                <button type="button" className="tile add" disabled={!!busy} onClick={() => setAdding(true)}>
                  <span className="plus">＋</span>添加账号
                </button>
              </div>
              <AccountDetail
                a={selected}
                points={paceSeries[selected.id]}
                desktopApp={state?.desktop_app}
                busy={!!busy}
                onSwitch={switchTo}
                onOpen={openWeb}
                onRefresh={(x) => refresh(x.id)}
                onEdit={setEditing}
                onRemove={setRemoving}
              />
            </>
          )}
        </main>
      )}

      <EditDialog
        account={editing}
        onClose={() => setEditing(null)}
        onSave={saveEdit}
        onDelete={(a) => {
          setEditing(null);
          setRemoving(a);
        }}
      />
      <RemoveDialog account={removing} sessions={state?.sessions?.count ?? 0} onClose={() => setRemoving(null)} onConfirm={remove} />
      <AddDialog open={adding} onClose={() => setAdding(false)} onAdd={add} />
      <ConfirmDialog ask={confirmAsk} onClose={() => setConfirmAsk(null)} />
      <SwitchChoiceDialog
        choice={choice}
        onClose={() => setChoice(null)}
        onPick={(a, mode) => {
          setChoice(null);
          switchTo(a, mode);
        }}
      />
      <div className={`toast${toastMsg ? " show" : ""}${toastMsg?.bad ? " bad" : ""}`} role="status">
        {toastMsg?.text}
      </div>
    </div>
  );
}
