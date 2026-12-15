import { Fragment, useEffect, useRef, useState, type FormEvent } from "react";
import { copyText, shellArg } from "../clipboard";
import type { Account, Kind } from "../types";

function useModal(open: boolean) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const d = ref.current;
    if (!d) return;
    if (open && !d.open) d.showModal();
    if (!open && d.open) d.close();
  }, [open]);
  return ref;
}

export interface EditValues {
  label: string;
  plan: string;
  price: string;
  expires_at: string;
  cycle: string;
  auto_renew: boolean;
  note: string;
  session_key?: string;
  api_key?: string;
  admin_key?: string;
}

export function EditDialog({
  account,
  onClose,
  onSave,
  onDelete,
}: {
  account: Account | null;
  onClose: () => void;
  onSave: (a: Account, v: EditValues) => void;
  onDelete: (a: Account) => void;
}) {
  const ref = useModal(!!account);
  const [v, setV] = useState<EditValues | null>(null);

  useEffect(() => {
    if (!account) return;
    const m = account.manual || {};
    setV({
      label: account.label || "",
      plan: m.plan || "",
      price: m.price || "",
      expires_at: m.expires_at || "",
      cycle: m.cycle || "monthly",
      auto_renew: !!m.auto_renew,
      note: m.note || "",
      session_key: "",
      api_key: "",
      admin_key: "",
    });
  }, [account]);

  if (!account || !v) return <dialog ref={ref} onClose={onClose} />;
  const set = (k: keyof EditValues) => (e: { target: { value: string } }) => setV({ ...v, [k]: e.target.value });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const out: EditValues = { ...v, label: v.label.trim(), price: v.price.trim(), note: v.note.trim() };
    for (const k of ["session_key", "api_key", "admin_key"] as const) {
      if (!out[k]?.trim()) delete out[k];
    }
    onSave(account, out);
  };

  return (
    <dialog ref={ref} onClose={onClose}>
      <form onSubmit={submit}>
        <h3>编辑：{account.label || account.email}</h3>
        <div className="field">
          <label htmlFor="f-label">名称</label>
          <input id="f-label" value={v.label} maxLength={60} onChange={set("label")} />
        </div>
        <div className="row2">
          <div className="field">
            <label htmlFor="f-plan">{account.kind === "claude_desktop" ? "套餐（手动记录）" : "套餐（自动获取失败时填）"}</label>
            <select id="f-plan" value={v.plan} onChange={set("plan")}>
              <option value="">{account.kind === "claude_desktop" ? "未填写" : "自动"}</option>
              <option value="pro">Pro</option>
              <option value="max">Max</option>
              <option value="team">Team</option>
              <option value="enterprise">Enterprise</option>
              <option value="free">Free</option>
            </select>
          </div>
          <div className="field">
            <label htmlFor="f-price">价格</label>
            <input id="f-price" value={v.price} placeholder="例如 $100/月" onChange={set("price")} />
          </div>
        </div>
        <div className="row2">
          <div className="field">
            <label htmlFor="f-exp">到期 / 下次续费</label>
            <input id="f-exp" type="date" value={v.expires_at} onChange={set("expires_at")} />
          </div>
          <div className="field">
            <label htmlFor="f-cycle">计费周期</label>
            <select id="f-cycle" value={v.cycle} onChange={set("cycle")}>
              <option value="monthly">每月</option>
              <option value="yearly">每年</option>
            </select>
          </div>
        </div>
        <label className="check">
          <input type="checkbox" checked={v.auto_renew} onChange={(e) => setV({ ...v, auto_renew: e.target.checked })} />
          自动续期（过期后按周期顺延）
        </label>
        {account.kind === "claude_web" && (
          <div className="field">
            <label htmlFor="f-session">claude.ai sessionKey（可选，用于自动获取网页版用量）</label>
            <input id="f-session" type="password" autoComplete="off" placeholder="留空表示不修改" value={v.session_key} onChange={set("session_key")} />
          </div>
        )}
        {account.kind === "api" && (
          <>
            <div className="field">
              <label htmlFor="f-api">API Key（留空不修改）</label>
              <input id="f-api" type="password" autoComplete="off" value={v.api_key} onChange={set("api_key")} />
            </div>
            <div className="field">
              <label htmlFor="f-admin">Admin Key（可选，用于读取本月花费）</label>
              <input id="f-admin" type="password" autoComplete="off" value={v.admin_key} onChange={set("admin_key")} />
            </div>
          </>
        )}
        <div className="field">
          <label htmlFor="f-note">备注</label>
          <textarea id="f-note" rows={2} value={v.note} onChange={set("note")} />
        </div>
        <div className="dlg-acts">
          <button type="button" className="btn quiet danger" onClick={() => onDelete(account)}>
            移除账号
          </button>
          <button type="button" className="btn" onClick={onClose}>
            取消
          </button>
          <button type="submit" className="btn primary">
            保存
          </button>
        </div>
      </form>
    </dialog>
  );
}

export interface AddValues {
  kind: Kind;
  label?: string;
  email?: string;
  api_key?: string;
  admin_key?: string;
  use_current?: boolean;
}

export function AddDialog({ open, onClose, onAdd }: { open: boolean; onClose: () => void; onAdd: (v: AddValues) => void }) {
  const ref = useModal(open);
  const [kind, setKind] = useState<Kind>("claude_code");
  const [label, setLabel] = useState("");
  const [email, setEmail] = useState("");
  const [key, setKey] = useState("");
  const [admin, setAdmin] = useState("");
  const [useCurrent, setUseCurrent] = useState(false);

  useEffect(() => {
    if (open) {
      setKind("claude_code");
      setLabel("");
      setEmail("");
      setKey("");
      setAdmin("");
      setUseCurrent(false);
    }
  }, [open]);

  // Claude Code 号：名字拼成 cam login 名字，点“复制”贴到终端（按钮上显示两秒“已复制”）
  // 第二条带 --copy：不问，直接把登录地址复制到剪贴板，自己贴到想用的浏览器里
  const loginCmd = `cam login ${shellArg(label.trim() || "工作号")}`;
  const loginCopyCmd = `${loginCmd} --copy`;
  const [copied, setCopied] = useState("");
  const copyCmd = async (cmd: string) => {
    if (await copyText(cmd)) {
      setCopied(cmd);
      window.setTimeout(() => setCopied(""), 2000);
    }
  };

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (kind === "claude_code") return onAdd({ kind, label: label.trim() || undefined });
    onAdd({
      kind,
      label: label.trim(),
      email: kind === "claude_web" || kind === "claude_desktop" ? email.trim() : undefined,
      api_key: kind === "api" ? key.trim() : undefined,
      admin_key: kind === "api" ? admin.trim() : undefined,
      use_current: kind === "claude_desktop" ? useCurrent : undefined,
    });
  };

  return (
    <dialog ref={ref} onClose={onClose}>
      <form onSubmit={submit}>
        <h3>添加账号</h3>
        <div className="field">
          <label htmlFor="a-kind">类型</label>
          <select id="a-kind" value={kind} onChange={(e) => setKind(e.target.value as Kind)}>
            <option value="claude_code">Claude Code（命令行）</option>
            <option value="claude_desktop">Claude 桌面版</option>
            <option value="claude_web">claude.ai 网页版</option>
            <option value="api">API Key</option>
          </select>
        </div>
        {kind === "claude_code" ? (
          <div className="hint">
            <p>Claude Code 账号要在这台电脑的终端里登录一次，cam 才拿得到完整凭据。起个名字，命令就拼好了：</p>
            <div className="field">
              <label htmlFor="a-label0">名字</label>
              <input id="a-label0" value={label} maxLength={60} placeholder="工作号" onChange={(e) => setLabel(e.target.value)} />
            </div>
            <div className="cmd">
              <code>{loginCmd}</code>
              <button type="button" className="btn" onClick={() => copyCmd(loginCmd)}>
                {copied === loginCmd ? "已复制" : "复制"}
              </button>
            </div>
            <p>
              贴到终端运行：它先把当前号的登录存好，再问你登录地址怎么打开。直接回车，地址复制到剪贴板，你自己贴到想用的浏览器（或无痕窗口）里登录要加的号；输入数字，用列出来的浏览器打开。登录完回到终端就保存好了，这个窗口可以直接关。
            </p>
            <p>不想被问，用下面这条，直接复制登录地址：</p>
            <div className="cmd">
              <code>{loginCopyCmd}</code>
              <button type="button" className="btn" onClick={() => copyCmd(loginCopyCmd)}>
                {copied === loginCopyCmd ? "已复制" : "复制"}
              </button>
            </div>
            <p>
              已经在 <code>claude</code> 里 <code>/login</code> 换过号了？点下面的“导入当前登录”。
            </p>
          </div>
        ) : (
          <>
            <div className="field">
              <label htmlFor="a-label">名称</label>
              <input id="a-label" value={label} maxLength={60} onChange={(e) => setLabel(e.target.value)} />
            </div>
            {(kind === "claude_web" || kind === "claude_desktop") && (
              <div className="field">
                <label htmlFor="a-email">邮箱（可选，只用于显示）</label>
                <input id="a-email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} />
              </div>
            )}
            {kind === "claude_desktop" && (
              <div className="hint">
                <p>只用 Claude 客户端时，每个账号首次登录一次即可；读取本地额度无需登录 Code 或网页版。每个账号使用独立的本机配置，会话过期后可能需要重新登录。切换和重新打开都会退出并重启 Claude 桌面版，请先处理好其中正在运行的任务。打开 Claude 的“设置 → 用量”后可读取额度缓存更新；Claude Code 命令行账号单独切换。</p>
                <label className="check">
                  <input type="checkbox" checked={useCurrent} onChange={(e) => setUseCurrent(e.target.checked)} />
                  使用这台电脑上已经登录的 Claude（只适合第一个号）
                </label>
              </div>
            )}
            {kind === "api" && (
              <>
                <div className="field">
                  <label htmlFor="a-key">API Key</label>
                  <input id="a-key" type="password" autoComplete="off" value={key} onChange={(e) => setKey(e.target.value)} />
                </div>
                <div className="field">
                  <label htmlFor="a-admin">Admin Key（可选）</label>
                  <input id="a-admin" type="password" autoComplete="off" value={admin} onChange={(e) => setAdmin(e.target.value)} />
                </div>
              </>
            )}
          </>
        )}
        <div className="dlg-acts">
          <button type="button" className="btn" onClick={onClose}>
            取消
          </button>
          <button type="submit" className="btn primary">
            {kind === "claude_code" ? "导入当前登录" : "添加"}
          </button>
        </div>
      </form>
    </dialog>
  );
}

export interface SwitchChoice {
  account: Account;
  message: string;
}

/** 有 claude 会话在跑时让用户选：等它们结束再切，还是现在就切 */
export function SwitchChoiceDialog({
  choice,
  onClose,
  onPick,
}: {
  choice: SwitchChoice | null;
  onClose: () => void;
  onPick: (a: Account, mode: "wait" | "now") => void;
}) {
  const ref = useModal(!!choice);
  return (
    <dialog ref={ref} onClose={onClose}>
      {choice && (
        <form method="dialog">
          <h3>切换账号</h3>
          <p className="dlg-text">{choice.message}</p>
          <div className="dlg-acts wrap">
            <button type="button" className="btn" onClick={onClose}>
              取消
            </button>
            <button type="button" className="btn" onClick={() => onPick(choice.account, "now")}>
              现在就切换
            </button>
            <button type="button" className="btn primary" onClick={() => onPick(choice.account, "wait")}>
              等会话结束后自动切换
            </button>
          </div>
        </form>
      )}
    </dialog>
  );
}

/** 移除账号：Claude Code 当前账号、工具上次打开的桌面版配置要先切走。 */
/** 要人点一下确认的事（重置令牌、移除资料这类），和“移除账号”一个样子，不用浏览器自带的 confirm。 */
export interface ConfirmAsk {
  title: string;
  body: string; // 里面的换行照样换行

  ok?: string;
  danger?: boolean;
  onOk: () => void;
}

export function ConfirmDialog({ ask, onClose }: { ask: ConfirmAsk | null; onClose: () => void }) {
  const ref = useModal(!!ask);
  return (
    <dialog ref={ref} onClose={onClose}>
      {ask && (
        <form method="dialog" onSubmit={(e) => e.preventDefault()}>
          <h3>{ask.title}</h3>
          <div className="dlg-text">
            {ask.body.split("\n").map((l, i) => (
              <Fragment key={i}>
                {i > 0 && <br />}
                {l}
              </Fragment>
            ))}
          </div>
          <div className="dlg-acts">
            <button type="button" className="btn" onClick={onClose}>
              取消
            </button>
            <button
              type="button"
              className={`btn ${ask.danger ? "danger-fill" : "primary"}`}
              onClick={() => {
                const go = ask.onOk;
                onClose();
                go();
              }}
            >
              {ask.ok || "确定"}
            </button>
          </div>
        </form>
      )}
    </dialog>
  );
}

/** 移除账号。当前登录的 Claude Code 号也能移除：先退出它在 Claude Code 里的登录再移除（onConfirm 的 logout），不用先切到别的号——
 *  号已经失效、有会话在跑切不走的时候就靠这个。桌面版账号还是要先换到别的。sessions：现在开着几个 Claude Code 会话 */
export function RemoveDialog({
  account,
  sessions = 0,
  onClose,
  onConfirm,
}: {
  account: Account | null;
  sessions?: number;
  onClose: () => void;
  onConfirm: (a: Account, logout: boolean) => void;
}) {
  const ref = useModal(!!account);
  const blocked = !!account && account.kind === "claude_desktop" && account.is_active;
  const logout = !!account && account.kind === "claude_code" && account.is_active;
  const what =
    account?.kind === "api"
      ? " API Key"
      : account?.kind === "claude_web"
        ? " sessionKey 和独立浏览器窗口的登录状态"
        : account?.kind === "claude_desktop"
          ? account.desktop_profile === "default"
            ? " 和桌面版的对应关系（不会删掉 Claude 自己的登录数据）"
            : " 这个号单独的桌面版登录配置"
          : "登录凭据";
  return (
    <dialog ref={ref} onClose={onClose}>
      {account && (
        <form method="dialog" onSubmit={(e) => e.preventDefault()}>
          <h3>移除“{account.label || account.email || account.id}”？</h3>
          <div className="dlg-text">
            只从这个工具里移除，不会动 Claude 本身：
            <ul className="rm-list">
              <li className="keep">保留：Claude Code 的项目、会话记录、设置和 MCP 配置（~/.claude 里的都不动）</li>
              <li className="keep">保留：这个账号在 Anthropic 那边的订阅、对话和数据</li>
              <li className="drop">移除：这里保存的{what}、它的切号规则（都移到备份目录，可以找回）</li>
              {logout && <li className="drop">退出：它在 Claude Code 里的登录（退出前的登录也放进备份目录）</li>}
            </ul>
            {blocked && <div className="rm-block">这是工具上次打开的桌面版配置，请先用工具打开其它桌面版账号再移除。</div>}
            {logout && (
              <div className="rm-note">
                这是 Claude Code 正在用的账号，不用先切走：移除时先退出它的登录。移除后 Claude Code 是没登录的状态，切换到别的账号就能接着用。
                {sessions > 0 && (
                  <>
                    <br />
                    现在有 {sessions} 个 Claude Code 会话开着，用的是这个登录：移除后把它们关掉重开；不关的话它们可能把这个登录写回来，又被当成新账号导入。
                  </>
                )}
                {account.health?.level !== "error" && (
                  <>
                    <br />
                    这个号现在是正常的：只是想换个号用，点取消，直接切换到别的账号就行。
                  </>
                )}
              </div>
            )}
          </div>
          <div className="dlg-acts">
            <button type="button" className="btn" onClick={onClose}>
              取消
            </button>
            <button type="button" className="btn danger-fill" disabled={blocked} onClick={() => onConfirm(account, logout)}>
              {logout ? "退出登录并移除" : "移除"}
            </button>
          </div>
        </form>
      )}
    </dialog>
  );
}
