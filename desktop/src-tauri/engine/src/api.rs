//! 账号增删改与统一的 API 路由。HTTP 服务器和桌面窗口都走这里，保证行为一致。

use super::browser;
use super::claude::*;
use super::rules;
use super::store::*;
use super::usage::*;
use serde_json::{json, Value};

pub const VERSION: &str = env!("CARGO_PKG_VERSION");

fn mask(k: Option<&str>) -> Value {
    match k {
        None => Value::Null,
        Some(k) if k.chars().count() > 16 => {
            let head: String = k.chars().take(10).collect();
            let tail: String = k
                .chars()
                .rev()
                .take(4)
                .collect::<Vec<_>>()
                .into_iter()
                .rev()
                .collect();
            json!(format!("{}…{}", head, tail))
        }
        Some(_) => json!("…"),
    }
}

/// 手动填的到期日优先；没填时用接口返回的订阅到期时间（换算成本地日期）。与 cam.py 一致。
pub fn days_left_at(acc: &Value, today: chrono::NaiveDate) -> Value {
    let day = match acc
        .get("manual")
        .and_then(|m| s(m, "expires_at"))
        .filter(|m| !m.is_empty())
    {
        Some(m) => parse_day(m),
        None => acc
            .get("auto")
            .and_then(|a| s(a, "subscription_expires_at"))
            .and_then(parse_time)
            .map(|t| t.with_timezone(&chrono::Local).date_naive()),
    };
    match day {
        Some(d) => json!((d - today).num_days()),
        None => Value::Null,
    }
}

fn days_left(acc: &Value) -> Value {
    days_left_at(acc, chrono::Local::now().date_naive())
}

const HEALTH_LEVELS: [&str; 4] = ["ok", "info", "warn", "error"];

/// kind → (level, 一句话, 怎么办)。规则和 cam.py 的 account_health 一致（tests/shared/health.json）
fn health_text(kind: &str) -> (&'static str, &'static str, &'static str) {
    match kind {
        "no_credentials" => ("error", "没有保存可用的凭据", "终端运行 cam login 名字 用这个账号登录一次（会先存好当前号）；已经在 claude 里 /login 过的话点“导入当前登录”。"),
        "wrong_owner" => ("error", "保存的登录实际属于别的账号", "可能被旧的 claude 会话覆盖了。用这个账号重新登录 Claude Code 后导入，会自动修正。"),
        "login_invalid" => ("error", "登录已失效，无法续期", "用这个账号在 Claude Code 里重新登录一次（/login），会自动保存。在那之前切换到它也用不了。"),
        "session_invalid" => ("error", "sessionKey 已失效", "在浏览器里重新登录 claude.ai，复制新的 sessionKey 填到“编辑”里。"),
        "key_invalid" => ("error", "API Key 无效或没有填写", "在“编辑”里换一个有效的 Key。"),
        "pending_login" => ("info", "有一份更新的登录暂存着，还没核对", "切换到这个账号时会核对并用上；正在运行的 claude 会话退出后点“刷新”也会处理。不用重新登录。"),
        "stale" => ("info", "用量没更新：登录过期了，后台不替不常用的账号续登录", "点“刷新”会续一次；切换到这个账号时也会自动续。"),
        "live_expired" => ("info", "用量没更新：当前登录的 access token 过期了，等 Claude Code 自己续", "在 claude 里发一句话它就会续上；cam 不碰当前正在用的登录。"),
        "network" => ("warn", "用量暂时拿不到（网络或服务问题）", "稍后再刷新；和账号本身无关，不影响切换。"),
        "expired" => ("warn", "订阅已过期", "续费后在“编辑”里改到期日；没续的话这个号可能已经降级为免费版。"),
        "login_expiring" => ("warn", "登录快到期了，到期后要重新登录", "到期前用这个号重新登录一次：菜单栏 / 托盘里点这个号的“重新登录”，或终端运行 cam login 名字（只更新这个号，现在在用的登录不动）；正在用的号也可以直接在 claude 里 /login。Anthropic 规定每次登录大约 30 天有效，Claude Code 自动续期不会延长它，到期只能重新登录。"),
        "forbidden" => ("error", "访问被拒绝（HTTP 403）", "可能是账号或组织被停用、所在地区不支持，或者网络出口被拦。用这个号在浏览器登录 claude.ai 看有没有提示；出事时的出口和本机环境已经记下（账号详情、导出诊断）。"),
        "login_expired" => ("error", "登录到期了，要重新登录", "用这个号重新登录一次：菜单栏 / 托盘里点这个号的“重新登录”，或终端运行 cam login 名字（只更新这个号，现在在用的登录不动）。在那之前切换到它也用不了。Anthropic 规定每次登录大约 30 天有效，Claude Code 自动续期不会延长它，到期只能重新登录。"),
        _ => ("warn", "用量获取失败", "稍后再刷新；持续出现请把错误信息发给作者。"),
    }
}

/// 申诉入口和说明：对着 Anthropic 帮助中心《Safeguards warnings and appeals》核过（2026-12-09）。与 cam.py 一致。
pub const APPEAL_URL: &str = "https://claude.ai/restricted";
pub const APPEAL_DOC_URL: &str =
    "https://support.claude.com/en/articles/8241253-safeguards-warnings-and-appeals";

/// 出了事之后一步步怎么办（账号详情里列成 1、2、3）。只有这两种有：号可能是被停用了；别的问题是空的。
/// 那篇说明没有列申诉要准备什么材料，这里也不编。和 cam.py 的 HEALTH_STEPS 一致（tests/shared/health.json 的 steps）
pub fn health_steps(kind: &str) -> &'static [&'static str] {
    match kind {
        "login_invalid" => &[
            "先重新登录一次：终端运行 cam login 名字；正在用的号也可以直接在 claude 里 /login。大多数时候只是登录过期了，登上就好。",
            "登录时网页说账号被停用、登不上：用这个号在浏览器登录 claude.ai，再打开 claude.ai/restricted 看情况；觉得停用有误，在那一页填申诉表（要登录着才看得到）。",
            "这个号不打算用了：点“移除”。它是当前登录的号也能移除，会先退出它的登录。",
        ],
        "forbidden" => &[
            "先分清是哪一种：账号或组织被停用，出口在不支持的地区，还是这台电脑的网络出口被拦。用这个号在浏览器登录 claude.ai，再打开 claude.ai/restricted。",
            "那一页写着账号被停用：觉得有误就在那一页填申诉表（要登录着才看得到）；写的是组织被暂停，点那个组织的“Request a review”。Anthropic 说明过现在回复比平时慢。这个号的详情里记着出事时间和当时的出口，填的时候可以对着写。",
            "网页里一切正常：多半是网络出口的问题。到“环境”页看出口地区，换个网络后回来点“刷新”。",
            "这个号不打算用了：点“移除”。它是当前登录的号也能移除，会先退出它的登录。",
        ],
        _ => &[],
    }
}

/// 要记现场的那几种问题（和 cam.py 的 INCIDENT_KINDS 一致）；每个号留最近 INCIDENT_KEEP 条
const INCIDENT_KINDS: [&str; 5] = [
    "wrong_owner",
    "login_invalid",
    "session_invalid",
    "key_invalid",
    "forbidden",
];
const INCIDENT_KEEP: usize = 10;
/// 现场里记下出口的哪几项（和 cam.py 的 INCIDENT_REGION_KEYS 一致）
pub const INCIDENT_REGION_KEYS: [&str; 12] = [
    "loc",
    "ip",
    "org",
    "asn",
    "city",
    "ip_type",
    "reg_loc",
    "warp",
    "colo",
    "skew",
    "lookup_mode",
    "checked_at",
];
/// 记现场时手里的出口是 5 分钟以前测的：算旧的，之后测到新的补一份
pub const INCIDENT_EXIT_STALE: i64 = 300;
/// 出事后 30 分钟内测到的出口才补
const INCIDENT_EXIT_AFTER: i64 = 1800;

fn pick_keys(src: &Value, keys: &[&str]) -> Value {
    let mut o = serde_json::Map::new();
    for k in keys {
        o.insert((*k).into(), src.get(*k).cloned().unwrap_or(Value::Null));
    }
    Value::Object(o)
}

/// 记现场时手里的出口是 INCIDENT_EXIT_STALE 秒以前测的（后台测出口和刷新用量同时跑，出事那一刻这一轮可能还没测完；
/// 切换时查出来的更可能是好一阵以前测的）：出事后 INCIDENT_EXIT_AFTER 秒内第一次测到出口，就补进那条现场的 region_after，
/// 诊断里前后两份都列。data["region"] 是刚测到的出口。补了返回 true。
/// 和 cam.py 的 fill_incident_exits 一致（tests/shared/incidents.json）。
pub fn fill_incident_exits(data: &mut Value) -> bool {
    let reg = data.get("region").cloned().unwrap_or(Value::Null);
    let Some(got) = s(&reg, "checked_at").and_then(parse_time) else {
        return false;
    };
    if s(&reg, "loc").is_none() {
        return false;
    }
    let after = pick_keys(&reg, &INCIDENT_REGION_KEYS);
    let mut done = false;
    for a in accounts_mut(data).iter_mut() {
        let Some(list) = a.get_mut("incidents").and_then(|i| i.as_array_mut()) else {
            continue;
        };
        for inc in list.iter_mut().filter(|i| i.is_object()) {
            let filled = inc
                .get("region_after")
                .and_then(|v| v.as_object())
                .is_some_and(|o| !o.is_empty());
            if filled {
                continue;
            }
            let Some(at) = s(inc, "at").and_then(parse_time) else {
                continue;
            };
            let gap = (got - at).num_seconds();
            if !(0..=INCIDENT_EXIT_AFTER).contains(&gap) {
                continue;
            }
            let before = inc
                .get("region")
                .and_then(|r| s(r, "checked_at"))
                .and_then(parse_time);
            if before.is_some_and(|b| (at - b).num_seconds() <= INCIDENT_EXIT_STALE) {
                continue;
            }
            inc["region_after"] = after.clone();
            done = true;
        }
    }
    done
}

/// 一条现场里出口的新旧：{"exit_age": 记下的出口是出事前几秒测的（不知道是 null）,
/// "after": 出事后补测到的出口 {"loc", "ip", "org", "same"}（没补测是 null）}。
/// 和 cam.py 的 incident_exit_view 一致（tests/shared/incidents.json）。
pub fn incident_exit_view(inc: &Value) -> Value {
    let empty = json!({});
    let obj = |k: &str| inc.get(k).filter(|v| v.is_object()).unwrap_or(&empty);
    let (ir, ra) = (obj("region"), obj("region_after"));
    let at = s(inc, "at").and_then(parse_time);
    let before = s(ir, "checked_at").and_then(parse_time);
    let age = match (at, before) {
        (Some(a), Some(b)) => json!((a - b).num_seconds().max(0)),
        _ => Value::Null,
    };
    let after = if ra.as_object().is_some_and(|o| !o.is_empty()) {
        let same = ra.get("loc").unwrap_or(&Value::Null) == ir.get("loc").unwrap_or(&Value::Null)
            && ra.get("ip").unwrap_or(&Value::Null) == ir.get("ip").unwrap_or(&Value::Null);
        json!({"loc": ra.get("loc"), "ip": ra.get("ip"), "org": ra.get("org"), "same": same})
    } else {
        Value::Null
    };
    json!({"exit_age": age, "after": after})
}

/// 这次刷新是不是“刚出问题”：新结果的报错是要记的那几种，而且上一次不是同一种（同一种问题持续着不重复记）
pub fn incident_kind(acc: &Value, new_usage: &Value) -> Option<&'static str> {
    let kind = health_kind_of_error(s(new_usage, "error")?)?;
    if !INCIDENT_KINDS.contains(&kind) {
        return None;
    }
    let prev = acc.get("usage").and_then(|u| s(u, "error"));
    if prev.and_then(health_kind_of_error) == Some(kind) {
        return None;
    }
    Some(kind)
}

/// 出问题那一刻的现场：出口（IP、地区、运营商、IP 类型）、本机环境（时区、语言、代理、VPN、DNS）、几个 claude 会话在跑、环境评分。
/// 从整份数据算一次，给每个出问题的号共用；只记录不干预（和 cam.py 的 note_incident 一致）。
/// sessions 是调用方数好的会话数（claude::sessions_view）：调用方多半拿着数据锁，不在这里查进程表
pub struct IncidentScene {
    pub region: Value,
    pub env: Value,
    pub active: Option<String>,
    pub score: Value,
    pub sessions: usize,
}

pub fn incident_scene(data: &Value, sessions: usize) -> IncidentScene {
    let reg = data
        .get("region")
        .cloned()
        .filter(|v| v.is_object())
        .unwrap_or_else(|| json!({}));
    let env = reg
        .get("env")
        .cloned()
        .filter(|v| v.is_object())
        .unwrap_or_else(|| json!({}));
    let pick = pick_keys;
    let risks = super::health::risk_items(data, true, true);
    let score = super::health::risk_score(&risks)
        .get("score")
        .cloned()
        .unwrap_or(Value::Null);
    IncidentScene {
        region: pick(&reg, &INCIDENT_REGION_KEYS),
        // hosts、creds_mode：hosts 文件有没有改 Claude 的域名、凭据文件别人读不读得到（出问题时一起记下）
        env: pick(
            &env,
            &[
                "tz",
                "locale",
                "dns",
                "proxy",
                "tunnel",
                "hosts",
                "creds_mode",
            ],
        ),
        active: active_code_id(data),
        score,
        sessions,
    }
}

pub fn push_incident(acc: &mut Value, scene: &IncidentScene, kind: &str, err: &str) {
    let id = s(acc, "id").unwrap_or_default().to_string();
    let entry = json!({
        "at": now_iso(), "kind": kind, "error": err, "region": scene.region, "env": scene.env,
        "sessions": scene.sessions, "active": scene.active.as_deref() == Some(id.as_str()), "risk_score": scene.score,
    });
    let mut list: Vec<Value> = acc
        .get("incidents")
        .and_then(|i| i.as_array())
        .cloned()
        .unwrap_or_default();
    list.insert(0, entry);
    list.truncate(INCIDENT_KEEP);
    acc["incidents"] = Value::Array(list);
}

/// 把用量报错归类成健康问题的种类；None 表示这不是问题（例如网页号本来就没填 sessionKey）。
pub(crate) fn health_kind_of_error(err: &str) -> Option<&'static str> {
    if err.contains(PENDING_HELD) {
        Some("pending_login") // 排在最前：这句话里可能带着“被服务端拒绝”，但结论还没下
    } else if err.contains("实际属于") {
        Some("wrong_owner")
    } else if err.contains("没有保存凭据") {
        Some("no_credentials")
    } else if err.contains("等 Claude Code 自己续") {
        Some("live_expired")
    } else if err.contains("登录已失效") || err.contains("没有 refresh token") {
        Some("login_invalid")
    } else if err.contains("未填写 sessionKey") {
        None
    } else if err.contains("sessionKey 已过期或无效") {
        Some("session_invalid")
    } else if err.contains("没有填写 API Key") {
        Some("key_invalid")
    } else if err.contains("后台不会替它续登录") {
        Some("stale")
    } else if ["人机验证", "网络错误", "续登录失败", "HTTP 5", "HTTP 429"]
        .iter()
        .any(|k| err.contains(k))
    {
        Some("network")
    } else if err.contains("HTTP 403") && !err.to_lowercase().contains("scope") {
        // 服务端不让这个号用：账号或组织被停用、地区不支持、出口被拦。缺权限范围（scope）的老登录报的也是 403，那个不算
        Some("forbidden")
    } else {
        Some("usage_error")
    }
}

/// 账号健康状态 {level, label, issues: [{kind, level, text, advice, detail}]}。只用于显示。
pub fn account_health(acc: &Value, has_creds: bool, days: Option<i64>) -> Value {
    let mut kinds: Vec<(&str, Option<String>)> = Vec::new();
    let u = acc.get("usage").cloned().unwrap_or(Value::Null);
    let kind = s(acc, "kind").unwrap_or("");
    if kind == "claude_code" && !has_creds {
        kinds.push(("no_credentials", None));
    }
    if let Some(err) = s(&u, "error") {
        if let Some(k) = health_kind_of_error(err) {
            if !kinds.iter().any(|(x, _)| *x == k) {
                kinds.push((k, Some(err.to_string())));
            }
        }
    }
    if kind == "api"
        && u.get("key_valid").and_then(|v| v.as_bool()) == Some(false)
        && !kinds.iter().any(|(x, _)| *x == "key_invalid")
    {
        kinds.push(("key_invalid", s(&u, "key_error").map(String::from)));
    }
    if days.is_some_and(|d| d < 0) {
        kinds.push(("expired", None));
    }
    // 登录本身的有效期（login_days_left 由 usage::with_login_expiry 算好放在账号上）：到期了就是它，
    // “登录已失效”“过期了没续”不再另说（和 cam.py 一致）
    let ld = acc
        .get("login_days_left")
        .filter(|v| v.is_i64() || v.is_u64())
        .and_then(|v| v.as_i64());
    if kind == "claude_code" {
        if let Some(n) = ld {
            if n <= 0 {
                kinds.retain(|(k, _)| !matches!(*k, "login_invalid" | "stale" | "live_expired"));
                kinds.push(("login_expired", None));
            } else if n <= super::usage::LOGIN_SOON_DAYS {
                kinds.push(("login_expiring", None));
            }
        }
    }
    let issues: Vec<Value> = kinds
        .into_iter()
        .map(|(k, detail)| {
            let (level, text, advice) = health_text(k);
            let text = if k == "expired" {
                format!("订阅已过期 {} 天", -days.unwrap_or(0))
            } else if k == "login_expiring" {
                format!("登录还剩 {} 天，到期后要重新登录", ld.unwrap_or(0))
            } else {
                text.to_string()
            };
            let mut issue = json!({"kind": k, "level": level, "text": text, "advice": advice, "detail": detail});
            if !health_steps(k).is_empty() {
                issue["steps"] = json!(health_steps(k));
            }
            issue
        })
        .collect();
    let level = issues
        .iter()
        .filter_map(|i| s(i, "level"))
        .max_by_key(|l| HEALTH_LEVELS.iter().position(|x| x == l).unwrap_or(0))
        .unwrap_or("ok")
        .to_string();
    let label = match level.as_str() {
        "error" => "异常",
        "warn" => "注意",
        _ => "正常",
    };
    json!({"level": level, "label": label, "issues": issues})
}

const PUBLIC_FIELDS: [&str; 14] = [
    "id",
    "kind",
    "label",
    "email",
    "plan",
    "org_name",
    "rate_limit_tier",
    "manual",
    "usage",
    "created_at",
    "last_switched_at",
    "auto",
    "desktop_profile",
    "usage_days",
];

pub fn public_state(store: &Store, data: &Value) -> Value {
    // points：这一条从环境评分里扣几分
    let risks: Vec<Value> = super::health::risk_items(data, true, true)
        .into_iter()
        .map(|mut r| {
            r["points"] = json!(super::health::risk_points(&r));
            r
        })
        .collect();
    let risk_score = super::health::risk_score(&risks);
    let active = active_code_id(data);
    let active_desktop = data
        .get("active")
        .and_then(|a| s(a, "claude_desktop"))
        .map(String::from);
    // 桌面版开着没有、各桌面号本机有没有登录（只读，显示用）
    let (desk_app, desk) =
        super::desktop_app::desktop_view(store, data, super::desktop_app::STATUS_MAX_AGE);
    let samples = super::pace::load_usage_samples(store);
    let now = chrono::Utc::now().timestamp();
    let accs: Vec<Value> = accounts(data)
        .iter()
        .map(|a| {
            let mut p = serde_json::Map::new();
            for k in PUBLIC_FIELDS {
                p.insert(k.into(), a.get(k).cloned().unwrap_or(Value::Null));
            }
            // 桌面版的登录独立保存，不能把旧版本误写的 API Key 错误当成账号异常。
            let mut health_account = a.clone();
            if s(a, "kind") == Some("claude_desktop") {
                if !matches!(
                    a.get("usage").and_then(|u| s(u, "source")),
                    Some("desktop_cache" | "desktop_history")
                ) {
                    p.insert("usage".into(), Value::Null);
                    health_account["usage"] = Value::Null;
                } else {
                    // 跨过重置时间后不能继续展示旧百分比（存档不动，只过滤显示）
                    p.insert(
                        "usage".into(),
                        super::desktop_usage::desktop_usage_view(&a["usage"]),
                    );
                }
            }
            let id = s(a, "id").unwrap_or_default();
            let is_active = if s(a, "kind") == Some("claude_desktop") {
                active_desktop.as_deref() == Some(id)
            } else {
                active.as_deref() == Some(id)
            };
            p.insert("is_active".into(), json!(is_active));
            // 7 天额度的节奏（按采样点推算什么时候用完）；节奏线的点在 /api/usage-samples
            let pace = if super::pace::SAMPLE_KINDS.contains(&s(a, "kind").unwrap_or_default()) {
                let shown = p.get("usage").cloned().unwrap_or(Value::Null);
                super::pace::usage_pace(samples["accounts"].get(id), &shown, now)
            } else {
                Value::Null
            };
            p.insert("pace".into(), pace);
            if s(a, "kind") == Some("claude_desktop") {
                p.insert(
                    "desktop".into(),
                    desk.get(id).cloned().unwrap_or(Value::Null),
                );
            }
            let dl = days_left(a);
            let ob = if s(a, "kind") == Some("claude_code") {
                store
                    .load_secret(id)
                    .get("claudeAiOauth")
                    .cloned()
                    .unwrap_or(Value::Null)
            } else {
                Value::Null
            };
            let has_creds = s(&ob, "refreshToken").is_some();
            // 登录本身什么时候到期（约 30 天一次，要重新登录）：没有这一项的是老版本 Claude Code 存的，不显示
            let now_ms = chrono::Utc::now().timestamp_millis();
            let login_ms = super::usage::login_expiry_ms(&ob, now_ms);
            let login_left = login_ms.map(|m| super::usage::login_days(m, now_ms));
            p.insert(
                "login_expires_at".into(),
                json!(login_ms
                    .and_then(chrono::DateTime::from_timestamp_millis)
                    .map(|t| t.to_rfc3339_opts(chrono::SecondsFormat::Secs, false))),
            );
            p.insert("login_days_left".into(), json!(login_left));
            if s(a, "kind") != Some("claude_desktop") {
                health_account["login_days_left"] = json!(login_left);
            }
            p.insert(
                "health".into(),
                account_health(&health_account, has_creds, dl.as_i64()),
            );
            p.insert("days_left".into(), dl);
            let plan = s(a, "plan").or_else(|| a.get("manual").and_then(|m| s(m, "plan")));
            p.insert("plan_display".into(), json!(plan));
            // 上次出问题的现场摘要和用过的出口：面板账号详情直接显示（和 cam.py 的 public_state 一致）
            let truthy = |v: Option<&Value>| match v {
                None | Some(Value::Null) => false,
                Some(Value::Bool(b)) => *b,
                Some(Value::String(x)) => !x.is_empty(),
                Some(Value::Array(x)) => !x.is_empty(),
                Some(Value::Object(x)) => !x.is_empty(),
                Some(Value::Number(n)) => n.as_f64() != Some(0.0),
            };
            let inc = a
                .get("incidents")
                .and_then(|i| i.as_array())
                .and_then(|i| i.first())
                .filter(|i| i.is_object());
            let last_incident = match inc {
                Some(inc) => {
                    let ir = inc.get("region").cloned().unwrap_or_else(|| json!({}));
                    let ie = inc.get("env").cloned().unwrap_or_else(|| json!({}));
                    let kind = s(inc, "kind").unwrap_or("");
                    let xv = incident_exit_view(inc);
                    json!({
                        "at": inc.get("at").cloned().unwrap_or(Value::Null),
                        "text": if INCIDENT_KINDS.contains(&kind) { health_text(kind).1 } else { kind },
                        "loc": ir.get("loc").cloned().unwrap_or(Value::Null),
                        "ip": ir.get("ip").cloned().unwrap_or(Value::Null),
                        "org": ir.get("org").cloned().unwrap_or(Value::Null),
                        "ip_type": s(&ir, "ip_type").map(super::health::ip_type_name),
                        "proxy": truthy(ie.get("proxy")), "tunnel": truthy(ie.get("tunnel")),
                        "sessions": inc.get("sessions").and_then(|v| v.as_u64()).unwrap_or(0),
                        "exit_age": xv["exit_age"], "after": xv["after"],
                    })
                }
                None => Value::Null,
            };
            p.insert("last_incident".into(), last_incident);
            let exits: Vec<Value> = a
                .get("regions")
                .and_then(|r| r.as_array())
                .map(|r| r.iter().take(3).collect::<Vec<_>>())
                .unwrap_or_default()
                .into_iter()
                .map(|r| {
                    json!({"loc": r.get("loc").cloned().unwrap_or(Value::Null), "ip": r.get("ip").cloned().unwrap_or(Value::Null),
                           "org": r.get("org").cloned().unwrap_or(Value::Null), "at": r.get("at").cloned().unwrap_or(Value::Null),
                           "times": r.get("times").and_then(|t| t.as_i64()).filter(|t| *t > 0).unwrap_or(1)})
                })
                .collect();
            p.insert("exits".into(), Value::Array(exits));
            // 最近几天用过的出口地区（环境页“各账号”卡）：只有 Claude Code 号记地区
            p.insert(
                "recent_regions".into(),
                if s(a, "kind") == Some("claude_code") {
                    super::health::account_recent_regions(a, chrono::Utc::now())
                } else {
                    Value::Null
                },
            );
            match s(a, "kind") {
                Some("api") => {
                    let sec = store.load_secret(id);
                    p.insert("api_key_hint".into(), mask(s(&sec, "api_key")));
                    p.insert(
                        "has_admin_key".into(),
                        json!(s(&sec, "admin_key").is_some()),
                    );
                }
                Some("claude_web") => {
                    let sec = store.load_secret(id);
                    p.insert(
                        "has_session_key".into(),
                        json!(s(&sec, "session_key").is_some()),
                    );
                }
                _ => {}
            }
            Value::Object(p)
        })
        .collect();
    let host = hostname::get()
        .map(|h| h.to_string_lossy().into_owned())
        .unwrap_or_default();
    let platform = match std::env::consts::OS {
        "macos" => "Darwin",
        "windows" => "Windows",
        "linux" => "Linux",
        o => o,
    };
    let brief = super::sessions::sessions_brief(); // 几个会话、几个在回答、几个等你确认
    let sessions = brief["count"].as_u64().unwrap_or(0) as usize;
    let attention = if sessions > 0 {
        // 钩子记的和 Claude Code 自己记的都现读，不用会话数的缓存：答完确认马上停
        attention_merge(attention_view(true), super::sessions::registry_waiting())
    } else {
        Value::Null
    };
    json!({
        "version": VERSION, "backend": "desktop", "host": host, "platform": platform,
        "active": data.get("active").cloned().unwrap_or(json!({})), "accounts": accs,
        "warning": data.get("live_mismatch").or_else(|| data.get("live_unverified"))
            .and_then(|m| m.get("message")).cloned().unwrap_or(Value::Null),
        "pending_switch": pending_switch_view(data),
        "region": super::health::region_view(data),
        "risks": risks,
        "risk_score": risk_score,
        "risk_log": super::health::risk_log_view(data, super::health::RISK_LOG_SHOWN),
        // 出口记录：这台电脑测到过的出口（网页版、API、续登录各自看到的），按 IP 去重
        "exit_log": super::health::exit_log_view(data, super::health::EXIT_LOG_SHOWN, chrono::Utc::now()),
        "risk_rules": super::health::risk_rules(),
        "regions": super::health::regions_info(),  // 支持地区卡：名单和说明
        "sessions": brief,  // 标题旁的红绿灯：真在执行任务才闪黄，开着等输入不算；几个在回答、几个等你确认
        "attention": attention,  // Claude Code 弹着权限确认等你：cam 的钩子记的，加上 Claude Code 自己记的
        "desktop_app": desk_app,  // 有桌面版的号时才有：装没装、版本、开着没有、开着的是哪个号
        "generated_at": now_iso()
    })
}

pub fn add_account(store: &Store, b: &Value) -> R<()> {
    let kind = s(b, "kind").unwrap_or("");
    if kind != "claude_web" && kind != "api" && kind != "claude_desktop" {
        return Err(
            "kind 只能是 claude_web、claude_desktop 或 api（Claude Code 账号请用导入）".into(),
        );
    }
    let api_key = s(b, "api_key").map(str::trim).filter(|x| !x.is_empty());
    let admin_key = s(b, "admin_key").map(str::trim).filter(|x| !x.is_empty());
    let session_key = s(b, "session_key").map(str::trim).filter(|x| !x.is_empty());
    if kind == "api" && api_key.is_none() && admin_key.is_none() {
        return Err("API 账号至少需要 API Key 或 Admin Key".into());
    }
    let mut label: String = s(b, "label")
        .unwrap_or("")
        .trim()
        .chars()
        .take(60)
        .collect();
    if label.is_empty() {
        label = if kind == "api" {
            "API".into()
        } else if kind == "claude_desktop" {
            "桌面账号".into()
        } else {
            "网页账号".into()
        };
    }
    let _g = store.lock()?;
    let mut data = store.load()?;
    let use_current =
        kind == "claude_desktop" && b.get("use_current").and_then(|v| v.as_bool()) == Some(true);
    if use_current
        && accounts(&data).iter().any(|a| {
            s(a, "kind") == Some("claude_desktop") && s(a, "desktop_profile") == Some("default")
        })
    {
        return Err(
            "已经有一个账号绑定了当前的 Claude 桌面版登录。其它号不要勾选，第一次打开时再登录。"
                .into(),
        );
    }
    let id = new_id();
    let desktop_profile = if kind != "claude_desktop" {
        Value::Null
    } else if use_current {
        json!("default")
    } else {
        let dir = store.root.join("desktop-profiles").join(&id);
        std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
        set_private(&dir, true);
        json!(id)
    };
    let manual = if kind == "claude_web" {
        json!({"app_mode": b.get("app_mode").and_then(|v| v.as_bool()).unwrap_or(false)})
    } else {
        json!({})
    };
    let mut sec = serde_json::Map::new();
    for (k, v) in [
        ("session_key", session_key),
        ("api_key", api_key),
        ("admin_key", admin_key),
    ] {
        if let Some(v) = v {
            sec.insert(k.into(), json!(v));
        }
    }
    if !sec.is_empty() {
        store.save_secret(&id, &Value::Object(sec))?;
    }
    let mut acc = json!({
        "id": id, "kind": kind, "label": label, "email": s(b, "email"),
        "plan": if kind == "api" { json!("api") } else { Value::Null },
        "manual": manual, "usage": null, "created_at": now_iso()
    });
    if kind == "claude_desktop" {
        acc["desktop_profile"] = desktop_profile;
    }
    accounts_mut(&mut data).push(acc);
    store.save(&mut data)
}

const MANUAL_TEXT: [&str; 3] = ["plan", "price", "note"];
const MANUAL_BOOL: [&str; 2] = ["auto_renew", "app_mode"];

/// 把要修改的字段校验后写进 acc（名称和 manual.*），出错时返回 Err 且不改 acc。
/// 规则和 cam.py 的 apply_manual 一致（tests/shared/manual.json）：
/// 文字字段只收字符串，空字符串表示清除；开关只收 true/false；到期日只收 YYYY-MM-DD。
/// 只有到期日真的变了才清掉 renew_day，所以界面整份提交表单时不会把月底扣费日弄丢。
pub fn apply_manual(acc: &mut Value, f: &Value) -> R<()> {
    let f = f.as_object().ok_or("请求体应为 JSON 对象")?;
    let mut m = acc
        .get("manual")
        .and_then(|v| v.as_object())
        .cloned()
        .unwrap_or_default();
    let mut label = acc.get("label").cloned().unwrap_or(Value::Null);
    match f.get("label") {
        None | Some(Value::Null) => {}
        Some(Value::String(l)) if l.trim().is_empty() => {}
        Some(Value::String(l)) => label = json!(l.trim().chars().take(60).collect::<String>()),
        Some(_) => return Err("名称应为文字".into()),
    }
    for k in MANUAL_TEXT
        .iter()
        .chain(MANUAL_BOOL.iter())
        .chain(["expires_at", "cycle"].iter())
    {
        let Some(v) = f.get(*k) else { continue };
        let mut v = if v.as_str() == Some("") {
            Value::Null
        } else {
            v.clone()
        };
        if MANUAL_BOOL.contains(k) {
            if !v.is_null() && !v.is_boolean() {
                return Err(format!("{} 应为 true 或 false", k));
            }
        } else if !v.is_null() && !v.is_string() {
            return Err(if *k == "expires_at" {
                "到期日格式应为 YYYY-MM-DD".into()
            } else {
                format!("{} 应为文字", k)
            });
        }
        if *k == "expires_at" {
            if let Some(x) = v.as_str() {
                if parse_day(x).is_none() {
                    return Err("到期日格式应为 YYYY-MM-DD".into());
                }
                v = json!(&x[..10]);
            }
            if m.get("expires_at").unwrap_or(&Value::Null) != &v {
                m.remove("renew_day"); // 换了到期日，扣费日按新日期重新算
            }
        }
        if *k == "cycle" && !matches!(v.as_str(), None | Some("monthly") | Some("yearly")) {
            return Err("cycle 只能是 monthly 或 yearly".into());
        }
        m.insert(k.to_string(), v);
    }
    acc["label"] = label;
    acc["manual"] = Value::Object(m);
    Ok(())
}

pub fn update_manual(store: &Store, key: &str, f: &Value) -> R<()> {
    if !f.is_object() {
        return Err("请求体应为 JSON 对象".into());
    }
    let _g = store.lock()?;
    let mut data = store.load()?;
    let i = find_index(&data, key)?;
    let id = s(&accounts(&data)[i], "id").unwrap_or_default().to_string();
    apply_manual(&mut accounts_mut(&mut data)[i], f)?;
    let mut sec = store.load_secret(&id);
    let mut touched = false;
    for k in ["session_key", "api_key", "admin_key"] {
        match f.get(k) {
            None | Some(Value::Null) => {}
            Some(Value::String(v)) if v.trim().is_empty() => {}
            Some(Value::String(v)) => {
                sec[k] = json!(v.trim());
                touched = true;
            }
            Some(_) => return Err(format!("{} 应为文字", k)),
        }
    }
    if touched {
        store.save_secret(&id, &sec)?;
    }
    roll_renewals(&mut data);
    store.save(&mut data)
}

/// 移除账号：凭据、它的浏览器 / 桌面版配置移到备份目录，切号规则一起去掉。返回 (账号, 有没有退出 Claude Code 的登录)。
/// logout：这个号是 Claude Code 当前登录的号时，先退出它在 Claude Code 里的登录再移除——不用先切到别的号，所以有会话在跑、
/// 切换要等它们结束的时候（号已经失效、被拒绝，等也没用）也移得掉。不给 logout 时当前登录的号不让移除。与 cam.py 的 remove_account 一致。
pub fn remove_account(store: &Store, key: &str, logout: bool) -> R<(Value, bool)> {
    // 与 Python / 桌面切换共用操作锁；固定先操作锁、后数据锁，避免搬走启动中的目录。
    let _desktop = try_lock_file(&store.root.join("desktop-switch.lock"))?
        .ok_or("Claude 桌面版正在切换或移除账号，请稍后再试")?;
    let _g = store.lock()?;
    let mut data = store.load()?;
    let id = s(&accounts(&data)[find_index(&data, key)?], "id")
        .unwrap_or_default()
        .to_string();
    let mut leave = false; // 要不要退出 Claude Code 当前的登录
    if active_code_id(&data).as_deref() == Some(id.as_str()) {
        if !logout {
            return Err("这是 Claude Code 当前正在用的账号，请先切换到其它账号再删除；号已经用不了、切不走的话可以退出它的登录并移除：cam rm 名字 --logout（面板的移除对话框里也有）".into());
        }
        super::claude::live_keychain_checked()?; // 钥匙串读不出来：趁什么都没动先停下
                                                 // 最新的 token 先存回它真正的主人名下；认不出主人的新登录照常导入成新账号。
                                                 // Claude Code 里实际登录的是别的号（snapshot_live 已经把 active 改成它）：那份登录不动，只移除这个号
        leave = match super::claude::snapshot_live(store, &mut data, None, true)? {
            Some(j) => s(&accounts(&data)[j], "id") == Some(id.as_str()),
            None => true,
        };
    }
    let i = find_index(&data, &id)?;
    let acc = accounts(&data)[i].clone();
    super::desktop_app::ensure_removable(store, &acc)?;
    let d = store.new_backup_dir(&format!("removed-{}", id))?;
    let mine = |r: &Value| s(r, "account") == Some(id.as_str());
    let rules: Vec<Value> = data
        .get("rules")
        .and_then(|v| v.as_array())
        .map(|a| a.iter().filter(|r| mine(r)).cloned().collect())
        .unwrap_or_default();
    let mut saved = acc.clone();
    saved["rules"] = json!(rules);
    write_json_atomic(&d.join("account.json"), &saved, true)?;
    let mut moves: Vec<(std::path::PathBuf, std::path::PathBuf)> = Vec::new();
    let prof = store.profiles_dir().join(&id);
    if prof.is_dir() {
        // 网页账号的浏览器 Profile（含登录 Cookie）也一起移走
        moves.push((prof, d.join("browser-profile")));
    }
    // 绑定“当前已登录”的桌面版目录就是 Claude 自己的数据，只解除记录，不搬走
    if s(&acc, "kind") == Some("claude_desktop") && s(&acc, "desktop_profile") != Some("default") {
        let desk = store.root.join("desktop-profiles").join(&id);
        if desk.is_dir() {
            moves.push((desk, d.join("desktop-profile")));
        }
    }
    let sp = store.secret_path(&id);
    if sp.exists() {
        moves.push((sp, d.join("secret.json"))); // 密钥最后搬：前面哪步失败都还在原处
    }
    let mut done: Vec<(std::path::PathBuf, std::path::PathBuf)> = Vec::new();
    let put_back = |done: &[(std::path::PathBuf, std::path::PathBuf)]| {
        for (now, back) in done.iter().rev() {
            let _ = std::fs::rename(now, back);
        }
    };
    for (src, dst) in &moves {
        if let Err(e) = std::fs::rename(src, dst) {
            // 浏览器窗口还开着（Windows 锁住目录）这类：全部搬回去，账号保持原样
            put_back(&done);
            return Err(format!(
                "没能移走这个账号的文件（{}）。它的浏览器窗口或 Claude 还开着的话先关掉再试",
                e
            ));
        }
        done.push((dst.clone(), src.clone()));
    }
    if leave {
        let live_fp = super::claude::read_live()
            .ok()
            .and_then(|(c, _)| c)
            .and_then(|c| {
                s(&super::claude::oauth_block(&c), "refreshToken").map(super::claude::token_fp)
            });
        // 退出前的登录抄在同一个备份目录里（credentials.json、claude.json）
        if let Err(e) = super::claude::logout_live(store, &d) {
            put_back(&done); // 登录没退成：文件搬回去，账号保持原样
            return Err(format!(
                "没能退出这个号在 Claude Code 里的登录，账号没有移除：{}",
                e
            ));
        }
        data["active"]["claude_code"] = Value::Null;
        if let Some(o) = data.as_object_mut() {
            o.remove("live_mismatch");
        }
        // 这份登录要是还暂存着等核对（认不出主人时放的），一起丢掉：不然以后核对出来又把这个号建回来
        let pend = store.load_secret(super::claude::PENDING_ID);
        let pend_fp =
            s(&super::claude::oauth_block(&pend), "refreshToken").map(super::claude::token_fp);
        if s(&pend, "candidate") == Some(id.as_str()) || (pend_fp.is_some() && pend_fp == live_fp) {
            store.delete_secret(super::claude::PENDING_ID);
            if let Some(o) = data.as_object_mut() {
                o.remove("live_unverified");
            }
        }
    }
    if data.get("active").and_then(|a| s(a, "claude_desktop")) == Some(id.as_str()) {
        data["active"]["claude_desktop"] = Value::Null;
    }
    accounts_mut(&mut data).remove(i);
    if let Some(a) = data.get_mut("rules").and_then(|v| v.as_array_mut()) {
        a.retain(|r| !mine(r));
    }
    store.save(&mut data)?;
    Ok((acc, leave))
}

/// 移除之后说的一句话。running：退出登录时还在跑的 claude 会话数。与 cam.py 的 removed_message 一致。
pub fn removed_message(acc: &Value, logged_out: bool, running: usize) -> String {
    let label = s(acc, "label").unwrap_or("");
    if !logged_out {
        return format!(
            "已移除 {}。Claude Code 的项目和会话都还在，凭据在备份目录里",
            label
        );
    }
    let tail = if running > 0 {
        format!("还有 {} 个 Claude Code 会话开着，用的是这个号的登录：把它们关掉，不然它们可能把这个登录写回来、又被当成新账号导入。", running)
    } else {
        String::new()
    };
    format!("已移除 {}，并退出了它在 Claude Code 里的登录（凭据在备份目录里）。{}现在 Claude Code 是没登录的状态，切换到别的账号就能接着用", label, tail)
}

/// 面板 / 桌面版的切换。有会话在跑且没指定 mode：让前端先问用户；mode=wait：登记等待；mode=now：直接切。
/// 与 cam.py 的 api_switch 一致。
pub fn api_switch(store: &Store, key: &str, mode: Option<&str>, force_guard: bool) -> R<Value> {
    let data = store.load()?;
    let target = accounts(&data)[find_index(&data, key)?].clone();
    let tid = s(&target, "id").unwrap_or_default().to_string();
    let label = s(&target, "label").unwrap_or("").to_string();
    let risks: Vec<Value> = super::health::risk_items(&data, true, true)
        .into_iter()
        .filter(|r| matches!(s(r, "level"), Some("warn") | Some("bad")))
        .collect();
    let guard = super::health::switch_guard_check(&data);
    if guard["guard"].as_bool().unwrap_or(false) && !force_guard {
        let blocked = guard["blocked"].as_array().map(|a| a.len()).unwrap_or(0);
        let warned = guard["warned"].as_array().map(|a| a.len()).unwrap_or(0);
        if blocked > 0 {
            let msgs: Vec<String> = guard["blocked"]
                .as_array()
                .unwrap_or(&vec![])
                .iter()
                .filter_map(|r| s(r, "text").map(String::from))
                .collect();
            return Ok(json!({
                "ok": false, "guard_blocked": true, "account": tid, "label": label,
                "guard": guard, "risks": risks,
                "message": format!("环境拦截：{}", msgs.join("；"))
            }));
        }
        if warned > 0 {
            return Ok(json!({
                "ok": false, "guard_warned": true, "account": tid, "label": label,
                "guard": guard, "risks": risks,
                "message": "环境有风险提醒，确认后继续切换"
            }));
        }
    }
    let procs = if active_code_id(&data).as_deref() != Some(tid.as_str()) {
        running_claude_processes()
    } else {
        Vec::new()
    };
    if !procs.is_empty() && mode != Some("now") {
        if mode != Some("wait") {
            return Ok(json!({
                "ok": false, "choice_required": true, "running_claude": procs.len(), "account": tid, "label": label,
                "risks": risks,
                "message": format!("{}。等它们结束后再切换不会打断正在跑的任务；现在就切的话它们需要重开。", running_summary(&procs))
            }));
        }
        let _g = store.lock()?;
        let mut data = store.load()?;
        defer_switch(&mut data, &tid, "manual", None);
        store.save(&mut data)?;
        return Ok(json!({
            "ok": true, "changed": false, "deferred": true, "running_claude": procs.len(), "account": tid,
            "risks": risks,
            "message": format!("有 {} 个 claude 会话在运行，等它们退出后会自动切换到 {}", procs.len(), label)
        }));
    }
    let r = switch_account(store, key, true)?; // 到这里要么没有会话在跑，要么用户选了“现在就切”
    let procs = if r.changed {
        running_claude_processes()
    } else {
        Vec::new()
    };
    let message = if r.changed {
        format!(
            "已切换到 {}。{}",
            r.label,
            running_warning(&procs).unwrap_or_else(|| "正在运行的 claude 会话需要重启".into())
        )
    } else {
        "已经是当前账号".into()
    };
    Ok(json!({
        "ok": true, "changed": r.changed, "account": r.id, "running_claude": procs.len(),
        "message": message, "backup": r.backup.map(|p| p.display().to_string()), "risks": risks
    }))
}

pub fn identify_account(store: &Store, key: &str) -> R<Value> {
    let data = store.load()?;
    let account = accounts(&data)[find_index(&data, key)?].clone();
    let id = s(&account, "id").unwrap_or_default();
    if s(&account, "kind") == Some("claude_desktop") {
        let found = super::identity::desktop_identity(store, &account)?;
        let _guard = store.lock()?;
        let mut fresh = store.load()?;
        let i = find_index(&fresh, id)?;
        // 核对读取期间登录没有被其它程序换掉。
        let verified = super::identity::desktop_identity(store, &accounts(&fresh)[i])?;
        if found != verified {
            return Err("识别期间客户端登录发生变化，请重试".into());
        }
        accounts_mut(&mut fresh)[i]["email"] = found["email"].clone();
        accounts_mut(&mut fresh)[i]["desktop_account_uuid"] = found["desktop_account_uuid"].clone();
        store.save(&mut fresh)?;
    } else if matches!(s(&account, "kind"), Some("claude_code" | "claude_web")) {
        refresh_usage(store, Some(id), false)?;
    } else {
        return Err("这个账号类型的邮箱请手动填写".into());
    }
    let data = store.load()?;
    let account = &accounts(&data)[find_index(&data, id)?];
    if s(account, "email").is_none_or(|email| email.is_empty()) {
        return Err("暂时无法识别邮箱，请确认对应账号已登录，或手动填写".into());
    }
    let mut view = public_state(store, &data);
    view["identity_message"] = json!("已从对应账号的登录资料补全邮箱");
    Ok(view)
}

/// 统一路由：返回 (HTTP 状态码, JSON)。
/// 路径里的 %XX 还原（会话 id 一般用不上，和 cam.py 的 urllib.parse.unquote 对应）
fn url_decode(v: &str) -> String {
    let b = v.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' && i + 2 < b.len() && v.is_char_boundary(i + 3) {
            if let Ok(x) = u8::from_str_radix(&v[i + 1..i + 3], 16) {
                out.push(x);
                i += 3;
                continue;
            }
        }
        out.push(b[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

pub fn route(store: &Store, method: &str, path: &str, body: &Value) -> (u16, Value) {
    let (path, query) = path.split_once('?').unwrap_or((path, ""));
    let parts: Vec<&str> = path
        .trim_matches('/')
        .split('/')
        .filter(|p| !p.is_empty())
        .collect();
    let parts: &[&str] = if parts.first() == Some(&"api") {
        &parts[1..]
    } else {
        &parts[..]
    };
    let res: R<Value> = (|| match (method, parts) {
        ("GET", ["state"]) => Ok(public_state(store, &store.load()?)),
        ("GET", ["vault"]) => super::vault::status(store),
        ("POST", ["vault", "setup"]) => super::vault::setup(store, body),
        ("POST", ["vault", "unlock"]) => super::vault::unlock(store, body),
        ("POST", ["vault", "lock"]) => super::vault::lock(store),
        ("POST", ["vault", "entries"]) => super::vault::save_entry(store, body),
        ("DELETE", ["vault", "entries", id]) => super::vault::delete_entry(store, id),
        ("POST", ["vault", "entries", id, "reveal"]) => super::vault::reveal_entry(store, id),
        ("POST", ["vault", "entries", id, "connect"]) => super::mailbox::connect(store, id),
        ("GET", ["vault", "oauth", job]) => super::mailbox::oauth_status(store, job),
        ("POST", ["vault", "entries", id, "messages"]) => super::mailbox::messages(store, id, body),
        ("POST", ["vault", "entries", id, "message"]) => super::mailbox::message(store, id, body),
        ("POST", ["vault", "detect"]) => {
            super::mailbox::detect(body["email"].as_str().unwrap_or(""))
        }
        ("POST", ["vault", "entries", id, "open-verification"]) => {
            super::identity::open_verification(store, id, s(body, "url").ok_or("缺少验证地址")?)
        }
        ("POST", ["open-external"]) => {
            super::identity::open_external(s(body, "url").ok_or("缺少地址")?)?;
            Ok(json!({"ok": true}))
        }
        ("POST", ["refresh"]) => {
            // 来自用户点击“刷新”，允许替过期的账号续登录
            let d = refresh_usage(store, s(body, "id"), true)?;
            Ok(public_state(store, &d))
        }
        ("POST", ["refresh", "current"]) => {
            // 打开面板时自动来的：只查当前账号，刚查过就不查，不续登录
            let (d, _) = refresh_current_usage(store, QUICK_GAP)?;
            Ok(public_state(store, &d))
        }
        ("POST", ["history", "clean"]) => {
            // 命令历史里带密钥的命令：不带 apply 只数有几条，{"apply": true} 才去掉（界面先数给人看、确认了再清）
            let apply = body.get("apply").and_then(|v| v.as_bool()) == Some(true);
            let mut res = super::health::history_clean(apply);
            if apply {
                super::health::refresh_history_keys(store);
                let cleaned = res["removed"].as_u64().unwrap_or(0) > 0;
                res["note"] = json!(if cleaned {
                    super::health::HISTORY_CLEANED_NOTE
                } else {
                    ""
                });
                res["state"] = public_state(store, &store.load()?);
            }
            Ok(res)
        }
        ("GET", ["local-usage"]) => {
            // 管理面板：按小时 / 天 / 周 / 月的柱子、明细、热力图
            if let Some(rng) = query.split('&').find_map(|kv| kv.strip_prefix("range=")) {
                return super::local_report::local_report(&store.load()?, rng);
            }
            let days = query
                .split('&')
                .find_map(|kv| kv.strip_prefix("days="))
                .and_then(|v| v.parse::<i64>().ok())
                .unwrap_or(30)
                .clamp(1, 365);
            Ok(local_usage(&store.load()?, days))
        }
        ("GET", ["sessions"]) => Ok(super::sessions::sessions_view(&store.load()?)), // 会话页
        ("GET", ["sessions", id]) => {
            super::sessions::session_detail(&store.load()?, &url_decode(id))
        }
        ("GET", ["usage-samples"]) => {
            let only = query.split('&').find_map(|kv| kv.strip_prefix("id="));
            Ok(super::pace::usage_samples_view(
                store,
                &store.load()?,
                only,
                chrono::Utc::now().timestamp(),
            ))
        }
        ("GET", ["rules"]) => Ok(rules::rules_view(&store.load()?)),
        ("PUT", ["rules"]) => rules::save_rules(store, body),
        ("POST", ["accounts"]) => {
            if s(body, "kind") == Some("claude_code") {
                import_current(store, s(body, "label"))?;
            } else {
                add_account(store, body)?;
            }
            Ok(public_state(store, &store.load()?))
        }
        ("POST", ["accounts", id, "switch"]) => {
            let force_guard = body
                .get("force_guard")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            api_switch(store, id, s(body, "mode"), force_guard)
        }
        ("POST", ["accounts", id, "identify"]) => identify_account(store, id),
        ("GET", ["privacy"]) => super::health::privacy_view(store),
        ("PUT", ["privacy"]) => super::health::save_privacy(store, body),
        ("DELETE", ["privacy", "history"]) => super::health::clear_region_history(store),
        ("GET", ["guard"]) => {
            let p = super::health::risk_prefs(&store.load()?);
            Ok(
                json!({"switch_guard": p["switch_guard"], "switch_guard_min_score": p["switch_guard_min_score"]}),
            )
        }
        ("PUT", ["guard"]) => super::health::save_guard_prefs(store, body),
        ("DELETE", ["pending-switch"]) => {
            cancel_pending_switch(store)?;
            Ok(public_state(store, &store.load()?))
        }
        // ?run=随机串：界面拿它到 /api/progress 问做到哪一步了
        ("GET", ["service-check"]) => {
            let run = query.split('&').find_map(|kv| kv.strip_prefix("run="));
            let prog = super::health::progress_open(run);
            let items = super::health::service_check_prog(store, &prog);
            prog.close();
            Ok(json!({"items": items}))
        }
        // “重新检测”做到哪一步了：只有步骤名和状态
        ("GET", ["progress"]) => {
            let run = query.split('&').find_map(|kv| kv.strip_prefix("run="));
            Ok(super::health::progress_view(run.unwrap_or("")))
        }
        ("POST", ["accounts", id, "open"]) => {
            let d = store.load()?;
            let i = find_index(&d, id)?;
            let acc = accounts(&d)[i].clone();
            if s(&acc, "kind") == Some("claude_desktop") {
                let message = super::desktop_app::open_desktop_account(store, &acc)?;
                Ok(json!({"ok": true, "message": message}))
            } else {
                browser::open_web_account(store, &acc)?;
                Ok(json!({"ok": true, "message": "已在电脑上打开浏览器窗口"}))
            }
        }
        ("PATCH", ["accounts", id]) => {
            update_manual(store, id, body)?;
            Ok(public_state(store, &store.load()?))
        }
        ("DELETE", ["accounts", id]) => {
            // ?logout=1：当前登录的号，退出登录并移除
            let logout = query.split('&').any(|kv| kv == "logout=1");
            let (acc, out) = remove_account(store, id, logout)?;
            let running = if out {
                super::claude::running_claude_processes().len()
            } else {
                0
            };
            let mut st = public_state(store, &store.load()?);
            st["removed"] = json!({"logged_out": out, "running": running,
                                   "message": removed_message(&acc, out, running)});
            Ok(st)
        }
        _ => Err("__404__".into()),
    })();
    match res {
        Ok(v) => (200, v),
        Err(e) if e == "__404__" => (404, json!({"error": "not found"})),
        Err(e) => (400, json!({"error": e})),
    }
}
