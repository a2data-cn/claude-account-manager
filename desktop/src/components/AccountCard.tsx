import type { Account, DesktopApp, LocalWindow, SessionsBrief, Window5, WindowKey } from "../types";
import { Ico } from "./Icon";
import { BREAKDOWN, KIND, PLAN, WINDOW_KEYS, WINDOW_MS, WINDOW_NAME, ago, dur, noReset, planTier, resetText, usd, wan } from "../format";
import { maskMail, usePrefs } from "../prefs";
import { copyText, shellArg } from "../clipboard";
import { api } from "../api";
import { useState } from "react";
import { PaceCard, PaceSvg, RingBox, SessionLine, expiryLine, quotaRings, verdict, whenShort, type Points } from "./Pace";

const PLAN_CLASS: Record<string, string> = {
  free: "p-free", pro: "p-pro", max: "p-max", team: "p-team", enterprise: "p-enterprise", api: "p-api",
};

export const nameOf = (a: Account) => a.label || a.email || a.id;

function desktopWindowExpired(a: Account, key: WindowKey, w?: Window5 | null) {
  if (!w) return true;
  if (w.resets_at) return new Date(w.resets_at).getTime() <= Date.now();
  const sampled = new Date(a.usage?.fetched_at || "").getTime();
  return !Number.isFinite(sampled) || Date.now() - sampled >= WINDOW_MS[key];
}
const desktopStale = (a: Account) => a.usage?.cache_stale || !a.usage?.fetched_at || Date.now() - new Date(a.usage.fetched_at).getTime() > 30 * 60 * 1000;
const desktopUsage = (a: Account) => a.usage?.source === "desktop_cache" || a.usage?.source === "desktop_history";

const ESTIMATE_TIP = "按本机 Claude Code 记录和当前百分比推算整个窗口，按 API 价折算（订阅不按这个收费）；这个号在别的电脑或网页上也用的话会偏高";

interface GaugeWindow {
  name: string;
  w: Window5;
  span: number; // 窗口长度（毫秒）
  local?: LocalWindow;
}

/** 要显示的额度窗口，按模型的周额度排在 7 天后面 */
function windowsOf(a: Account): GaugeWindow[] {
  const u = a.usage || {};
  const local = u.local?.windows || {};
  const out: GaugeWindow[] = [];
  for (const k of WINDOW_KEYS) {
    const w = u[k];
    if (w && (a.kind !== "claude_desktop" || (desktopUsage(a) && !desktopWindowExpired(a, k, w))))
      out.push({ name: WINDOW_NAME[k], w, span: WINDOW_MS[k], local: local[k] });
    if (k === "seven_day")
      (u.models || []).forEach((m) => out.push({ name: `7 天 · ${m.name}`, w: m, span: 7 * 86400e3, local: local[m.name] }));
  }
  return out;
}

function Gauge({ g: { name, w, span, local }, snapshot = false, pc = null }: { g: GaugeWindow; snapshot?: boolean; pc?: Account["pace"] }) {
  const { remain } = usePrefs();
  const pct = Math.max(0, Math.min(100, w.utilization));
  const cls = pct >= 90 ? "hot" : pct >= 70 ? "warn" : "";
  // 窗口已经过去了多少时间；看剩余时进度条和竖线都换成“还剩多少”
  let elapsed: number | null = null;
  if (w.resets_at && !snapshot) {
    const left = new Date(w.resets_at).getTime() - Date.now();
    if (!isNaN(left)) elapsed = Math.max(0, Math.min(100, 100 - (left / span) * 100));
  }
  const shown = remain ? 100 - pct : pct;
  const tick = elapsed === null ? null : remain ? 100 - elapsed : elapsed;
  // 配速：已用百分比比时间多出多少；照现在的速度什么时候用完，或者到重置时大约用到多少
  let pace: { text: string; fast: boolean } | null = null;
  if (elapsed !== null && elapsed > 3 && pct >= 1) {
    const p = Math.round(pct - elapsed);
    const head = p > 0 ? `配速 +${p}%` : p < 0 ? `配速 ${p}%` : "配速持平";
    // 7 天那一条用后端按采样点算的（和账号卡、节奏图一致）
    const by = pc?.basis === "recent" ? "按最近一天的速度" : "照这个速度";
    const tail =
      pc?.state === "out" && pc.out_at !== null
        ? `${by} ${whenShort(pc.out_at)} 左右用完`
        : pc?.state === "ok"
          ? `${by}到重置约还剩 ${pc.left}%`
          : pct > elapsed
            ? `照这个速度约 ${dur((100 - pct) / (pct / ((span * elapsed) / 100)))}后用完`
            : `照这个速度到重置约用到 ${Math.round((pct * 100) / elapsed)}%`;
    pace = { text: `${head} · ${tail}`, fast: pct / elapsed > 1.15 };
  }
  let est = "";
  if (local && local.cost_usd > 0 && !snapshot) {
    const full = local.cost_usd * (100 / pct);
    est =
      pct < 5
        ? "整窗估算：用量还少，数据不足"
        : remain
          ? `还能用约 ${usd(full - local.cost_usd)} · 整窗约 ${usd(full)}`
          : `整窗约 ${usd(full)}（${wan(local.tokens * (100 / pct))} tokens）· 本机已用 ${usd(local.cost_usd)}`;
  }
  return (
    <div className="g">
      <div className="g-head">
        <span className="g-name">{name}</span>
        <span className="g-pct">
          {shown.toFixed(0)}
          <small>%{remain ? " 剩余" : ""}</small>
        </span>
        <span className="g-reset">{w.resets_at ? resetText(w.resets_at) : snapshot ? "未提供重置时间" : noReset(pct)}</span>
      </div>
      <div className="g-bar" title={snapshot ? "Claude 本地额度快照" : remain ? "竖线表示窗口还剩的时间" : "竖线表示窗口时间已过去的比例"}>
        <div className={`g-fill ${cls}`} style={{ width: `${shown}%` }} />
        {tick !== null && <div className="g-tick" style={{ left: `calc(${tick}% - 1px)` }} />}
      </div>
      {pace && <div className={`g-pace${pace.fast ? " fast" : ""}`}>{pace.text}</div>}
      {est && (
        <div className="g-est" title={ESTIMATE_TIP}>
          {est}
        </div>
      )}
    </div>
  );
}

export function PlanChip({ a }: { a: Account }) {
  const p = a.plan_display || (a.kind === "api" ? "api" : null);
  if (!p)
    return (
      <span className="chip p-unknown" title={a.kind === "claude_desktop" ? "可以在“编辑”里手动记录套餐" : "还没拿到套餐信息，可以在“编辑”里手动选"}>
        套餐未知
      </span>
    );
  return (
    <span className={`chip ${PLAN_CLASS[p] || "plan"}`}>
      {PLAN[p] || p}
      {planTier(a.rate_limit_tier, p)}
    </span>
  );
}

function dueInfo(a: Account) {
  if (a.days_left === null || a.days_left === undefined) return null;
  const d = a.days_left;
  return {
    cls: d < 0 || d <= 2 ? "due-now" : d <= 7 ? "due-soon" : "",
    short: d > 0 ? `${d} 天后到期` : d === 0 ? "今天到期" : `已过期 ${-d} 天`,
  };
}

/** Claude Code 号这份登录本身的有效期（约 30 天，Claude Code 续期不会延长，到期要重新登录）。没有这一项的（老版本存的）不显示 */
const LOGIN_SOON_DAYS = 7;
const pad2 = (n: number) => String(n).padStart(2, "0");
export function loginInfo(a: Account) {
  const n = a.login_days_left;
  if (a.kind !== "claude_code" || typeof n !== "number") return null;
  const t = new Date(a.login_expires_at || "");
  const when = isNaN(t.getTime()) ? "" : `${t.getMonth() + 1}月${t.getDate()}日 ${pad2(t.getHours())}:${pad2(t.getMinutes())}`;
  if (n <= 0) return { n, cls: "hot", tile: "登录到期了，要重新登录", text: `已经到期${when ? `（${when}）` : ""}，要重新登录才能用` };
  return { n, cls: n <= LOGIN_SOON_DAYS ? "warn" : "", tile: `登录还剩 ${n} 天`, text: `还剩 ${n} 天${when ? `（${when} 到期）` : ""}` };
}
export const reloginCmd = (a: Account) => `cam login ${shellArg(a.label || a.id)}`;

/** 账号被停用时看原因、申诉的地方（要用那个号登录着才看得到）和 Anthropic 帮助中心的说明；和后端的 APPEAL_URL / APPEAL_DOC_URL 一样 */
const APPEAL_URL = "https://claude.ai/restricted";
const APPEAL_DOC_URL = "https://support.claude.com/en/articles/8241253-safeguards-warnings-and-appeals";
/** 用系统浏览器打开官方地址（后端只认 Claude / Anthropic 的 HTTPS 地址）；后端没有这个接口时在新窗口打开 */
const openOfficial = (url: string) => {
  api("POST", "/api/open-external", { url }).catch(() => window.open(url, "_blank", "noopener"));
};

/** “重新登录”：浏览器登录要在终端里跑，点一下复制好命令，按钮上说一声 */
function ReloginButton({ a, primary }: { a: Account; primary: boolean }) {
  const [said, setSaid] = useState("");
  const cmd = reloginCmd(a);
  return (
    <button
      className={`btn${primary ? " primary" : ""}`}
      title={`复制 ${cmd}，到终端里运行，在浏览器里登录这个号${a.is_active ? "" : "；现在在用的登录不动"}`}
      onClick={async () => {
        setSaid((await copyText(cmd)) ? "已复制命令，到终端里运行" : `到终端里运行 ${cmd}`);
        setTimeout(() => setSaid(""), 4000);
        window.dispatchEvent(new CustomEvent("cam-relogin", { detail: { id: a.id, email: a.email || "" } })); // 绑了邮箱的号：顺便开始等登录邮件
      }}
    >
      {said || "重新登录"}
    </button>
  );
}

/** 每天的最高用量（后台刷新时记下的，最近 30 天）：一天一根小柱子，没记到的那天是一条细线。idx 0 是 5 小时，1 是 7 天 */
export function DayBars({ a, idx }: { a: Account; idx: 0 | 1 }) {
  const days = a.usage_days || {};
  const n = 30, w = 5, gap = 2, h = 22, now = new Date();
  const W = n * (w + gap) - gap;
  const bars = Array.from({ length: n }, (_, i) => {
    const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() - (n - 1 - i));
    const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    const v = days[key]?.[idx];
    const x = i * (w + gap);
    if (typeof v !== "number") return <rect key={key} x={x} y={h - 2} width={w} height={2} rx={1} fill="var(--line)" />;
    const bh = Math.max(2, Math.round((Math.min(100, v) / 100) * h));
    const fill = v >= 90 ? "var(--hot)" : v >= 70 ? "var(--warn)" : "var(--live)";
    return (
      <rect key={key} x={x} y={h - bh} width={w} height={bh} rx={1} fill={fill}>
        <title>{`${d.getMonth() + 1}月${d.getDate()}日 最高 ${Math.round(v)}%`}</title>
      </rect>
    );
  });
  return (
    <svg className="daybars" width={W} height={h} viewBox={`0 0 ${W} ${h}`} role="img" aria-label="最近 30 天每天的最高用量">
      {bars}
    </svg>
  );
}

/** 桌面号本机记录里有登录问题时的小标签（cam 只读本机文件看出来的） */
const DESK_LOGIN_CHIP: Record<string, [string, string]> = { expired: ["st-warn", "登录过期"], no: ["st-warn", "没有登录"], never: ["", "还没登录"] };

/** 桌面号本机记录里的登录，详情里的一行 */
export function deskLoginText(a: Account): string {
  const d = a.desktop;
  const e = d?.login_expires ? new Date(d.login_expires) : null;
  const day = e ? `${e.getMonth() + 1}月${e.getDate()}日` : "";
  const text: Record<string, string> = {
    yes: `有${day ? `，${day}到期` : ""}`,
    expired: `已过期${day ? `（${day}）` : ""}，下次打开要在窗口里重新登录`,
    no: "没有，下次打开要在窗口里登录",
    never: "还没登录过，第一次打开时在窗口里登录",
    unknown: "看不出来",
  };
  return (d && text[d.login]) || "–";
}

/** 客户端：版本、开着没有、开着的是不是这个号 */
export function deskAppText(a: Account, app: DesktopApp): string {
  const ver = !app.installed ? "没找到 Claude 桌面版" : app.version ? `版本 ${app.version}` : "已安装";
  const run =
    app.running === null || app.running === undefined ? "" : !app.running ? "没开"
      : app.account === a.id ? "开着的就是这个号" : app.account ? "开着别的号" : app.known ? "开着，用的不是这里的号" : "开着，看不出用的哪个号";
  return run ? `${ver} · ${run}` : ver;
}

/** 正在用（桌面号：开着 / 上次打开、登录问题）/ 异常 / 注意 / 快到期（账号卡上到期写在最下面一行，inTile 时不放标签） */
export function StatusChips({ a, inTile = false }: { a: Account; inTile?: boolean }) {
  const h = a.health;
  const due = dueInfo(a);
  const expiredIssue = h?.issues.some((i) => i.kind === "expired");
  const login = a.kind === "claude_desktop" ? DESK_LOGIN_CHIP[a.desktop?.login ?? ""] : undefined;
  return (
    <>
      {a.kind === "claude_desktop" ? (
        a.desktop?.running ? <span className="chip live">开着</span> : a.is_active && <span className="chip">上次打开</span>
      ) : (
        a.is_active && <span className="chip live">正在用</span>
      )}
      {login && <span className={`chip ${login[0]}`}>{login[1]}</span>}
      {h?.level === "error" && <span className="chip st-error">异常</span>}
      {h?.level === "warn" && <span className="chip st-warn">注意</span>}
      {!inTile && due && due.cls && !expiredIssue && <span className={`chip ${due.cls}`}>{due.short}</span>}
    </>
  );
}

function TileMeter({ a }: { a: Account }) {
  const { remain } = usePrefs();
  const u = a.usage || {};
  if (a.kind !== "claude_desktop" && u.cost_month_usd !== undefined && u.cost_month_usd !== null)
    return (
      <span className="t-meter">
        本月花费 <b style={{ marginLeft: "auto" }}>${Number(u.cost_month_usd).toFixed(2)}</b>
      </span>
    );
  const w = u.five_hour;
  if (a.kind === "claude_desktop" && (!desktopUsage(a) || desktopWindowExpired(a, "five_hour", w))) return <span className="t-meter">暂无当前窗口的本地额度</span>;
  if (!w) return <span className="t-meter">{a.kind === "claude_web" && !a.has_session_key ? "不自动读取用量" : "还没有用量"}</span>;
  const pct = Math.max(0, Math.min(100, w.utilization));
  const cls = pct >= 90 ? "hot" : pct >= 70 ? "warn" : "";
  const shown = remain ? 100 - pct : pct;
  return (
    <span className="t-meter">
      5 小时{remain ? "剩余" : ""}
      {a.kind === "claude_desktop" ? (desktopStale(a) ? " · 旧快照" : " · 本地") : ""}
      <span className="g-bar">
        <span className={`g-fill ${cls}`} style={{ width: `${shown}%` }} />
      </span>
      <b>{shown.toFixed(0)}%</b>
    </span>
  );
}

/** 账号条里的一张卡：名称、套餐、状态；当前号几个会话在跑；额度环（5 小时、7 天、用得最多的按模型周额度）各带重置时间，
 *  7 天节奏小线，一句结论，最下面到期。点一下在下面显示详情 */
export function AccountTile({
  a,
  selected,
  onSelect,
  points,
  sessions,
}: {
  a: Account;
  selected: boolean;
  onSelect: (a: Account) => void;
  points?: Points;
  sessions?: SessionsBrief | null;
}) {
  const { mask } = usePrefs();
  const sub = a.email && a.email !== a.label ? maskMail(a.email, mask) : KIND[a.kind];
  const cls = ["tile", selected && "sel", a.is_active && "live", a.health?.level === "error" && "bad"].filter(Boolean).join(" ");
  const rings = quotaRings(a);
  const v = verdict(a) || (a.kind === "claude_desktop" && rings.length ? { cls: "", text: `${desktopStale(a) ? "旧快照" : "本地额度"} · ${ago(a.usage?.fetched_at)}` } : null);
  const ex = expiryLine(a);
  const li = loginInfo(a);
  return (
    <button type="button" className={cls} aria-pressed={selected} onClick={() => onSelect(a)}>
      <span className="t-top">
        <span className="t-name">{maskMail(a.label || a.email, mask) || "未命名"}</span>
        <PlanChip a={a} />
      </span>
      <span className="t-sub">{sub}</span>
      <span className="t-chips">
        <StatusChips a={a} inTile />
      </span>
      <SessionLine a={a} sessions={sessions} />
      {rings.length ? (
        <>
          <span className="t-rings">
            {rings.map((r) => (
              <RingBox key={r.label} r={r} />
            ))}
          </span>
          {a.pace && (
            <span className="t-spark">
              <PaceSvg a={a} points={points} />
            </span>
          )}
        </>
      ) : (
        <TileMeter a={a} />
      )}
      {v && <span className={`t-verdict ${v.cls}`}>{v.text}</span>}
      {ex && <span className={`t-exp ${ex.cls}`}>{ex.text}</span>}
      {li && li.cls && <span className={`t-exp ${li.cls}`}>{li.tile}</span>}
    </button>
  );
}

export interface DetailProps {
  a: Account;
  points?: Points; // 7 天额度节奏线的点
  desktopApp?: DesktopApp | null;
  busy: boolean;
  onSwitch: (a: Account) => void;
  onOpen: (a: Account) => void;
  onRefresh: (a: Account) => void;
  onEdit: (a: Account) => void;
  onRemove: (a: Account) => void;
}

/** 选中账号的详情：问题和修复建议、额度、信息、操作 */
export function AccountDetail({ a, points, desktopApp, busy, onSwitch, onOpen, onRefresh, onEdit, onRemove }: DetailProps) {
  const { mask } = usePrefs();
  const u = a.usage || {};
  const m = a.manual || {};
  const windows = windowsOf(a);
  const hasCost = a.kind !== "claude_desktop" && u.cost_month_usd !== undefined && u.cost_month_usd !== null;
  let empty = "还没有用量数据，点“刷新”。";
  if (a.kind === "claude_desktop")
    empty = "暂无当前窗口的本地额度。请在这个配置的 Claude 中打开“设置 → 用量”，再点“读取本地额度”。";
  else if (a.kind === "claude_web" && !a.has_session_key)
    empty = "网页版账号默认不读取用量。填写 sessionKey 后可以自动获取，或者在“编辑”里手动记录到期日。";
  else if (a.kind === "api" && !a.has_admin_key) empty = "填写 Admin Key 后可以显示本月花费。";
  const due = dueInfo(a);
  const li = loginInfo(a);
  const issues = a.health?.issues ?? [];
  const relogin =
    a.kind === "claude_code" &&
    ((li && li.n <= LOGIN_SOON_DAYS) || issues.some((i) => ["login_invalid", "no_credentials", "login_expired"].includes(i.kind)));
  return (
    <section className="detail" aria-label={`${maskMail(nameOf(a), mask)} 的详情`}>
      <div className="d-head">
        <div className="d-title">
          <div className="name">
            {maskMail(a.label || a.email, mask) || "未命名"}
            <PlanChip a={a} />
            <StatusChips a={a} />
          </div>
          {a.email && a.email !== a.label && <div className="mail">{maskMail(a.email, mask)}</div>}
        </div>
        <div className="d-acts">
          {a.kind === "claude_code" && !a.is_active && (
            <button className="btn primary" disabled={busy} onClick={() => onSwitch(a)}>
              切换到这个账号
            </button>
          )}
          {a.kind === "claude_web" && (
            <button className="btn primary" disabled={busy} onClick={() => onOpen(a)}>
              在电脑上打开
            </button>
          )}
          {a.kind === "claude_desktop" && (
            <button className="btn primary" disabled={busy} onClick={() => onOpen(a)}>
              {a.is_active ? "重新打开" : "切换桌面版"}
            </button>
          )}
          {relogin && <ReloginButton a={a} primary={a.health?.level === "error"} />}
          <button className="btn" disabled={busy} onClick={() => onRefresh(a)}>
            {busy ? "处理中…" : a.kind === "claude_desktop" ? "读取本地额度" : "刷新"}
          </button>
          <button className="btn" disabled={busy} onClick={() => onEdit(a)}>
            编辑
          </button>
          <button className="btn quiet danger" disabled={busy} onClick={() => onRemove(a)}>
            移除
          </button>
        </div>
      </div>
      {issues.length > 0 && (
        <ul className="issues">
          {issues.map((i) => (
            <li key={i.kind} className={`issue ${i.level}`}>
              <b>{i.text}</b>
              {/* 带 steps 的问题（登录已失效、访问被拒绝）：一步步怎么办列成 1、2、3，下面是 Anthropic 的申诉页和说明；别的还是那一句建议 */}
              {i.steps?.length ? (
                <>
                  <ol className="steps">
                    {i.steps.map((t) => (
                      <li key={t}>{t.split("cam login 名字").join(maskMail(reloginCmd(a), mask) || reloginCmd(a))}</li>
                    ))}
                  </ol>
                  <span className="issue-links">
                    <a href={APPEAL_URL} onClick={(e) => (e.preventDefault(), openOfficial(APPEAL_URL))}>
                      打开申诉页 claude.ai/restricted
                    </a>
                    <a href={APPEAL_DOC_URL} onClick={(e) => (e.preventDefault(), openOfficial(APPEAL_DOC_URL))}>
                      Anthropic 的说明（英文）
                    </a>
                  </span>
                </>
              ) : (
                <span className="advice">{i.advice}</span>
              )}
              {i.detail && <span className="raw">{i.detail}</span>}
            </li>
          ))}
        </ul>
      )}
      {a.kind === "claude_desktop" && (
        <p className="hint">
          {u.notice || "额度来自这个配置的 Claude 本地记录；打开客户端用量页后可读取更新。"}
          {u.source === "desktop_history" && " 历史记录未提供重置时间。"}
          {windows.length > 0 && desktopStale(a) && " 这份快照已超过 30 分钟，请结合记录时间查看。"}
          {" 切换或重新打开会退出并重启 Claude 桌面版，请先处理好其中正在运行的任务。首次打开和会话过期后需要登录；Claude Code 命令行账号单独切换。"}
        </p>
      )}
      <div className="cards d-body">
        {a.pace && <PaceCard a={a} points={points} />}
        <div className="ecard sub">
        <h3>
          <Ico name="gauge" />额度
        </h3>
        <div className="gauges">
          {windows.map((g) => (
            <Gauge key={g.name} g={g} snapshot={a.kind === "claude_desktop"} pc={g.w === u.seven_day ? a.pace : null} />
          ))}
          {!!u.breakdown?.length && (
            <div className="g-mini g-parts" title="这个号 7 天额度花在了哪里">
              7 天构成：
              {u.breakdown.map((b) => (
                <span key={b.key}>
                  {BREAKDOWN[b.key] || b.name} <b>{Math.round(b.percent)}%</b>
                </span>
              ))}
            </div>
          )}
          {hasCost && (
            <div className="g">
              <div className="g-head">
                <span className="g-name">本月花费</span>
                <span className="g-pct">${Number(u.cost_month_usd).toFixed(2)}</span>
              </div>
            </div>
          )}
          {!windows.length && !hasCost && <div className="g-empty">{empty}</div>}
        </div>
        </div>
        <div className="ecard sub">
        <h3>
          <Ico name="user" />账号信息
        </h3>
        <dl className="kv d-info">
          <dt>类型</dt>
          <dd><span className="v">
            {KIND[a.kind]}
            {a.org_name ? ` · ${a.org_name}` : ""}
          </span></dd>
          {li && (
            <>
              <dt>登录有效期</dt>
              <dd><span className="v">
                <span className={li.cls === "hot" ? "due-now" : li.cls === "warn" ? "due-soon" : ""}>{li.text}</span>
                <span className="sub">
                  每次登录约 30 天有效，Claude Code 自动续期不会延长；{li.n > 0 ? "到期前" : ""}重新登录：<code>{reloginCmd(a)}</code>
                  {a.is_active ? "（或在 claude 里 /login）" : "（现在在用的登录不动）"}
                </span>
              </span></dd>
            </>
          )}
          {due && (
            <>
              <dt>到期</dt>
              <dd><span className="v">
                <span className={due.cls}>
                  {due.short}
                  {m.expires_at ? `（${m.expires_at}）` : ""}
                </span>
                {m.auto_renew ? " · 自动续期" : ""}
              </span></dd>
            </>
          )}
          {m.price && (
            <>
              <dt>价格</dt>
              <dd><span className="v">{m.price}</span></dd>
            </>
          )}
          {a.kind === "api" && a.api_key_hint && (
            <>
              <dt>Key</dt>
              <dd><span className="v">
                {a.api_key_hint}
                {u.key_valid === true ? " · 有效" : u.key_valid === false ? " · 无效" : ""}
              </span></dd>
            </>
          )}
          {(a.kind === "claude_code" || a.kind === "claude_desktop") && (
            <>
              <dt>{a.kind === "claude_desktop" ? "最近打开" : "最近切换"}</dt>
              <dd><span className="v">{a.last_switched_at ? ago(a.last_switched_at) : a.kind === "claude_desktop" ? "还没打开过" : "还没切换过"}</span></dd>
            </>
          )}
          {a.kind === "claude_desktop" ? (
            <>
              <dt>额度来源</dt>
              <dd><span className="v">{u.source === "desktop_history" ? "Claude 本地用量历史" : u.source === "desktop_cache" ? "Claude 本地缓存" : "等待本地记录"}</span></dd>
              <dt>记录时间</dt>
              <dd><span className="v">{ago(u.fetched_at)}</span></dd>
              <dt>本机登录</dt>
              <dd><span className="v">{deskLoginText(a)}</span></dd>
              {desktopApp && (
                <>
                  <dt>客户端</dt>
                  <dd><span className="v">{deskAppText(a, desktopApp)}</span></dd>
                </>
              )}
              <dt>最近读取</dt>
              <dd><span className="v">{ago(u.checked_at)}</span></dd>
            </>
          ) : (
            <>
              <dt>用量更新</dt>
              <dd><span className="v">{ago(u.fetched_at)}</span></dd>
            </>
          )}
          {Object.keys(a.usage_days || {}).length >= 2 && (
            <>
              <dt>5 小时 · 30 天</dt>
              <dd><span className="v"><DayBars a={a} idx={0} /></span></dd>
              <dt>7 天 · 30 天</dt>
              <dd><span className="v"><DayBars a={a} idx={1} /></span></dd>
            </>
          )}
          {m.note && (
            <>
              <dt>备注</dt>
              <dd><span className="v">{m.note}</span></dd>
            </>
          )}
        </dl>
        </div>
      </div>
    </section>
  );
}
