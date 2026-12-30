#!/usr/bin/env python3
"""cam — Claude 多账号管理（脚本版）

只依赖 Python 3.8+ 标准库，macOS / Windows / Linux 通用。
与桌面版共享数据目录 ~/.claude-accounts（可用 CAM_HOME 覆盖）。

常用命令：
  cam import [--label 名字]        把当前 Claude Code 登录的账号存进来
  cam login [名字]                 登录另一个账号并存进来（先存好当前账号，再 claude auth login）
  cam login <已保存的号>           重新登录这个号（每次登录约 30 天到期）；不在用的号在旁边登录，现在的登录不动
  cam login 名字 --copy            不问，只把登录地址复制到剪贴板，自己贴到想用的浏览器里（终端里直接回车也是这个）
  cam login 名字 --browser edge    用指定的浏览器登录（chrome / edge / firefox…，加 --private 开无痕窗口）
  cam ls                           列出所有账号和用量
  cam switch <账号>                切换 Claude Code 账号（id / 序号 / 名字 / 邮箱）
  cam usage                        刷新并显示用量
  cam set <账号> --expires 2026-11-03 --auto-renew
  cam add-desktop --label 名字 [--current]   添加 Claude 桌面版账号（--current：绑定本机已经登录的那个）
  cam add-web --label 名字         添加网页版账号（独立浏览器 Profile）
  cam open <账号>                  切换 Claude 桌面版账号，或打开网页版账号窗口
  cam add-api --label 名字 --key sk-ant-... [--admin-key sk-ant-admin...]
  cam serve [--lan] [--port 8787]  启动 Web 面板（手机也能看）
  cam panel                        在浏览器打开 Web 面板（没在运行就在后台启动，只限本机）
  cam menubar [--restart]          把菜单栏小工具（macOS）/ 托盘小工具（Windows）叫出来（也可以写 cam tray）
  cam local [--days 30]            本地 Claude Code token 消耗统计
  cam env install                  用官方安装器安装 Claude Code
  cam env clean [--logout|--purge] 清理 Claude Code 环境（默认只预演，加 --apply 执行）
  cam update [--check]             手动更新（git 快进；更新后自检不过就退回原来的版本）
  cam verify                       按 SHA256SUMS 校验代码文件是否完整
  cam doctor [--json] [--offline]  全面体检：账号登录、Claude 服务、本机 Claude Code、cam 自己、聊天机器人
  cam regions [日本|JP]            Anthropic 支持哪些国家和地区，当前出口在不在里面

第一次用：docs/QUICKSTART.md（快速开始）
"""
from __future__ import annotations

import json
import os
import sys
import time

# --------------------------------------------------------------------------- Claude Code 钩子（快路径）
# Claude Code 弹权限确认（yes / no）时告诉 cam，红绿灯三盏灯一起闪。cam hooks install 往 ~/.claude/settings.json 加
# 几条钩子（见后面的 hooks_install），事件 JSON 从 stdin 进来：PermissionRequest（要问你权限了）记下这个会话在等你；
# 工具跑完、拒绝了、你又发了消息、会话结束就清掉。
# 钩子每次工具调用都跑一遍，所以这一段只用上面四个模块、写在其余 import 之前：作为钩子运行时到这一段结尾就退出，
# 不加载后面的东西（ssl、http、argparse 这些要多花近一百毫秒）。
ATTENTION_FILE = "attention.json"  # CAM_HOME 下：哪些会话在等你确认
ATTENTION_MAX_AGE = 2 * 3600  # 秒：等了这么久还没动静就不算了（会话早关了、清的钩子没来得及跑）
HOOK_SET_EVENTS = ("PermissionRequest",)
HOOK_CLEAR_EVENTS = ("PostToolUse", "PostToolUseFailure", "PermissionDenied", "UserPromptSubmit", "Stop", "SessionEnd")
HOOK_EVENTS = HOOK_SET_EVENTS + HOOK_CLEAR_EVENTS
# 每个会话现在在干什么（会话页、红绿灯的“几个在回答”用）：同一批钩子顺便记在 CAM_HOME/session-state.json。
# 只在状态变的时候写：你发消息 → 在回答，答完 → 空闲，弹权限确认 → 等你确认，确认后工具跑完 → 又在回答，会话结束 → 删掉。
# 每次工具跑完来的事件，只有这个会话正在等你确认时才写；其余的读一下就走（没有这个文件时连读都不读）。
SESSION_STATE_FILE = "session-state.json"
SESSION_STATE_KEEP = 3 * 86400  # 秒：这么久没事件的记录（会话被强关、SessionEnd 没来）写的时候顺手删掉
HOOK_STATE = {"UserPromptSubmit": "busy", "Stop": "idle", "PermissionRequest": "waiting", "SessionEnd": None}
HOOK_RESUME_EVENTS = ("PostToolUse", "PostToolUseFailure", "PermissionDenied")  # 等你确认 → 答过了，接着跑
# 让会话不走订阅登录的几样环境变量。钩子是会话自己起的，带着它的环境变量：写上面那条记录时顺便记下这几样有没有
# （"env"，只记名字，不读值）和它是从哪儿开的（"entry"），会话页拿它认“这个会话用的是 Key 还是订阅登录”（session_login_env）。
# macOS / Windows 上读不到别的进程的环境变量，只有这一个办法；Linux 上 /proc 里看不到写在 settings.json 的 env 里的，也靠它补上
SESSION_SECRET_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def home() -> str:
    return os.path.expanduser("~")


def cam_home() -> str:
    return os.environ.get("CAM_HOME") or os.path.join(home(), ".claude-accounts")


def attention_path():
    return os.path.join(cam_home(), ATTENTION_FILE)


def _load_attention():
    try:
        with open(attention_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and isinstance(data.get("sessions"), dict) else {"sessions": {}}
    except (OSError, ValueError):
        return {"sessions": {}}


def _save_attention(data):
    os.makedirs(cam_home(), exist_ok=True)
    tmp = attention_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, attention_path())


def _lock_attention():
    """拿 CAM_HOME/attention.lock 上的独占锁（等到拿到为止），返回要交给 _unlock_attention 的 fd；锁用不了时照常往下做。

    几个工具并行跑完、几个会话同时有动静时，钩子是好几个进程一起来的；读—改—写不加锁，后写的会把先写的盖掉。
    """
    try:
        os.makedirs(cam_home(), exist_ok=True)
        fd = os.open(os.path.join(cam_home(), "attention.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    deadline = time.time() + 5  # 拿着锁的那一下只有几毫秒；钩子自己 10 秒超时
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # LK_LOCK 没拿到要睡一整秒再试，自己短间隔地试
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX)
            return fd
        except OSError:
            if os.name != "nt" or time.time() > deadline:
                return fd
            time.sleep(0.02)


def _unlock_attention(fd):
    if fd is None:
        return
    if os.name == "nt":
        try:
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    os.close(fd)  # Unix 上关闭文件即释放 flock


def session_state_path():
    return os.path.join(cam_home(), SESSION_STATE_FILE)


def _load_session_state():
    try:
        with open(session_state_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and isinstance(data.get("sessions"), dict) else {"sessions": {}}
    except (OSError, ValueError):
        return {"sessions": {}}


def _hook_pids():
    """钩子是 claude 起的（中间一般隔一层 shell）：记下父进程和祖父进程的 pid，会话页拿它对上正在跑的 claude。
    Linux 读 /proc 拿祖父进程（几十微秒）；别的系统只记父进程，对不上时按工作目录对。"""
    pids = []
    try:
        ppid = os.getppid()
        pids.append(ppid)
        if os.path.isdir("/proc/self"):
            with open(f"/proc/{ppid}/stat", "rb") as f:
                stat = f.read()
            pids.append(int(stat[stat.rfind(b")") + 2:].split()[1]))  # 进程名后面依次是 state ppid …
    except (OSError, ValueError, IndexError):
        pass
    return [p for p in pids if p > 1]


def _note_session_state(event, name, sid, now):
    """把这个会话现在在干什么记进 session-state.json（见 SESSION_STATE_FILE 处的说明）。只在状态变的时候写。"""
    if name in HOOK_STATE:
        new = HOOK_STATE[name]
        if new is None and not os.path.exists(session_state_path()):
            return
    elif name in HOOK_RESUME_EVENTS:
        if not os.path.exists(session_state_path()):
            return
        rec = _load_session_state()["sessions"].get(sid)
        if not isinstance(rec, dict) or rec.get("state") != "waiting":
            return  # 绝大多数工具事件到这里就结束：不拿锁、不写文件
        new = "busy"
    else:
        return
    lock = _lock_attention()  # 和 attention.json 共用一把锁：几个会话同时有动静时读—改—写不互相盖掉
    try:
        data = _load_session_state()
        sessions = data["sessions"]
        for k in list(sessions):
            if not isinstance(sessions[k], dict) or now - float(sessions[k].get("last_ts") or 0) > SESSION_STATE_KEEP:
                del sessions[k]
        if new is None:
            sessions.pop(sid, None)
        else:
            rec = sessions.get(sid) or {}
            if rec.get("state") != new:
                rec["since_ts"] = now
            rec.setdefault("first_ts", now)
            rec.update(state=new, last_ts=now, pids=_hook_pids() or rec.get("pids") or [],
                       cwd=str(event.get("cwd") or rec.get("cwd") or ""),
                       transcript=str(event.get("transcript_path") or rec.get("transcript") or ""),
                       env=[k for k in SESSION_SECRET_ENV if os.environ.get(k)],
                       entry=str(os.environ.get("CLAUDE_CODE_ENTRYPOINT") or "")[:40])
            sessions[sid] = rec
        path = session_state_path()
        if not sessions:
            try:
                os.remove(path)
            except OSError:
                pass
            return
        os.makedirs(cam_home(), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        _unlock_attention(lock)


def hook_event(event):
    """Claude Code 的钩子来了一个事件（stdin 的 JSON 已解析）：要问权限 → 记下这个会话在等你确认；答过了、会话结束 → 清掉。
    顺便记下这个会话现在是在回答、空闲还是等你确认（_note_session_state）。"""
    if not isinstance(event, dict):
        return
    name, sid = event.get("hook_event_name"), str(event.get("session_id") or "")
    if not sid or name not in HOOK_EVENTS:
        return
    try:
        _note_session_state(event, name, sid, time.time())
    except (OSError, ValueError, TypeError):
        pass
    if name not in HOOK_SET_EVENTS and not os.path.exists(attention_path()):
        return  # 没有会话在等：绝大多数事件（每次工具调用跑完都来一个）到这里就结束，不拿锁、不写文件
    lock = _lock_attention()
    try:
        data = _load_attention()
        sessions, now = data["sessions"], time.time()
        before = json.dumps(sessions, sort_keys=True)
        for k in list(sessions):  # 顺手把过期的扫掉
            if not isinstance(sessions[k], dict) or now - float(sessions[k].get("since_ts") or 0) > ATTENTION_MAX_AGE:
                del sessions[k]
        if name in HOOK_SET_EVENTS:
            ti = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
            what = ti.get("description") if isinstance(ti.get("description"), str) else ""  # 只记说明，不记命令本身（可能带密钥）
            sessions[sid] = {"since": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now)), "since_ts": now,
                             "transcript": str(event.get("transcript_path") or ""), "cwd": str(event.get("cwd") or ""),
                             "tool": str(event.get("tool_name") or ""), "what": what[:80]}
        else:
            sessions.pop(sid, None)
        if not sessions:  # 没有会话在等了：文件删掉，下一个事件一看没有文件就走了
            try:
                os.remove(attention_path())
            except OSError:
                pass
        elif json.dumps(sessions, sort_keys=True) != before:
            _save_attention(data)
    finally:
        _unlock_attention(lock)


def cmd_hook():
    """Claude Code 的钩子调用：事件 JSON 从 stdin 进来。什么都不输出、永远返回 0，不能影响 Claude Code。"""
    try:
        raw = sys.stdin.read()
        hook_event(json.loads(raw) if raw.strip() else {})
    except Exception:  # noqa: BLE001
        pass
    return 0


if __name__ == "__main__" and sys.argv[1:2] == ["hook"]:
    sys.exit(cmd_hook())

import argparse
import base64
import calendar
import codecs
import contextlib
import datetime as dt
import getpass
import glob
import hashlib
import io
import itertools
import shlex
import math
import platform
import re
import secrets as pysecrets
import shutil
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import unicodedata
import urllib.error
import urllib.parse
import warnings

# http.client、http.server、socketserver、ssl、urllib.request、concurrent.futures 不在这里加载：它们连带的 email、logging 等
# 要多花五十毫秒左右，而 cam ls / switch / json 这些命令不联网、也不开线程池。用到它们的函数在开头自己 import。


def ThreadPoolExecutor(*args, **kw):
    """concurrent.futures.ThreadPoolExecutor，第一次用到时才加载。"""
    from concurrent.futures import ThreadPoolExecutor as Pool  # noqa: PLC0415
    return Pool(*args, **kw)


if os.name == "nt":
    import msvcrt
else:
    import fcntl

VERSION = "1.3.1"


def code_files():
    """后台 cam serve 运行时从磁盘读的代码：cam.py、它用到时才加载的几个模块、面板和卡片的页面（每次请求都从磁盘读）。"""
    here = os.path.dirname(os.path.realpath(__file__))
    pages = [os.path.join(d, n) for d in (os.path.join(here, "..", "web"), here) for n in ("panel.html", "mini.html")]
    return [os.path.realpath(__file__), *sorted(glob.glob(os.path.join(here, "cam_*.py"))), *pages]


def code_stamp_now():
    """这份代码现在的修改时间：code_files() 里最新的一个（秒）。cam.py 暂时不在（git 正在替换）是 None。"""
    files = code_files()
    try:
        stamps = [int(os.path.getmtime(files[0]))]
    except OSError:
        return None
    for path in files[1:]:
        try:
            stamps.append(int(os.path.getmtime(path)))
        except OSError:
            pass
    return str(max(stamps))


# 启动时这份代码的修改时间：菜单栏 / 托盘用它认出后台跑的 cam serve 是不是旧代码，后台的 cam serve 用它发现自己的代码换了（watch_code），
# 面板页面看到它变了就整页刷新
CODE_STAMP = code_stamp_now()

# --------------------------------------------------------------------------- 路径

IS_MAC = sys.platform == "darwin"
IS_WIN = os.name == "nt"
# Windows：运行 powershell、taskkill、git 这类控制台程序时不给它开窗口。cam 在没有窗口的进程里跑时（后台面板服务、托盘小工具、
# 桌面版），不加这个，每调一次 Windows 就给它新开一个控制台窗口，屏幕上闪一下蓝框（PowerShell）或黑框
NO_WINDOW = {"creationflags": 0x08000000} if IS_WIN else {}  # CREATE_NO_WINDOW
# 后台起的 cam 进程（面板服务、环境检测）：带一个看不见的控制台、单独一个进程组（终端里按 Ctrl+C、关掉终端都不影响它）。
# 不用 DETACHED_PROCESS：那样它没有控制台，它再起的每个控制台程序都会各自弹出窗口
BG_FLAGS = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP

KEYCHAIN_SERVICE = "Claude Code-credentials"
KEYCHAIN_API_KEY = "Claude Code"  # 钥匙串里另一条：用 API Key（Console 账号）登录时 Claude Code 把 Key 存在这
OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
API_BASE = os.environ.get("CAM_API_BASE", "https://api.anthropic.com")
TOKEN_URLS = [u for u in os.environ.get(
    "CAM_TOKEN_URLS",
    "https://platform.claude.com/v1/oauth/token,https://console.anthropic.com/v1/oauth/token",
).split(",") if u]
CLAUDE_WEB_BASE = os.environ.get("CAM_CLAUDE_WEB_BASE", "https://claude.ai")
# claude.ai 上配的连接器（远程 MCP）经过的 Anthropic 地址：出口检测时也问一次。API 地址被换掉时（测试、自己搭的环境）不问，
# 除非用 CAM_MCP_PROXY_BASE 指定；设成空字符串就是不问
MCP_PROXY_BASE = os.environ.get("CAM_MCP_PROXY_BASE", "https://mcp-proxy.anthropic.com" if API_BASE == "https://api.anthropic.com" else "")
USER_AGENT = f"claude-account-manager/{VERSION}"
BACKUP_KEEP = 30


def claude_config_dir() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home(), ".claude")


def claude_credentials_file() -> str:
    return os.path.join(claude_config_dir(), ".credentials.json")


def claude_json_file() -> str:
    # 自定义 CLAUDE_CONFIG_DIR 时 .claude.json 在该目录内，否则在用户主目录
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        return os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".claude.json")
    return os.path.join(home(), ".claude.json")


def use_keychain() -> bool:
    if os.environ.get("CAM_NO_KEYCHAIN") == "1":
        return False
    return IS_MAC and not os.environ.get("CLAUDE_CONFIG_DIR")


# --------------------------------------------------------------------------- 小工具

def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _iso_for_python(s):
    """把 ISO 时间整理成各版本 Python 的 fromisoformat 都认的写法：Z 写成 +00:00，小数秒凑成 6 位。

    Python 3.10 及以前只认 3 位或 6 位小数秒；桌面版（Rust）写的时间是 9 位，不整理的话在那些版本上只剩日期，
    几点钟就丢了，“多久以前”能差出一天。
    """
    s = s.strip().replace("Z", "+00:00").replace("z", "+00:00")
    return re.sub(r"(?<=:\d\d)[.,](\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)


def parse_iso(s):
    if not s or not isinstance(s, str):
        return None
    try:
        s = _iso_for_python(s)
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d
    except ValueError:
        try:
            d = dt.datetime.strptime(s[:10], "%Y-%m-%d")
            return d.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            return None


def parse_day(s):
    """严格的 YYYY-MM-DD（后面可以跟 T 或空格开头的时间），返回 date；其它写法返回 None。

    到期日两边都按这个规则认，避免一边能存、另一边读不出来。
    """
    if not isinstance(s, str) or len(s) < 10 or (len(s) > 10 and s[10] not in "T "):
        return None
    head = s[:10]
    # 只认 ASCII 数字：str.isdigit 也认全角数字，Rust 版不认，存下去 Rust 版就读不出来了
    if not (head.isascii() and head[:4].isdigit() and head[4] == "-" and head[5:7].isdigit() and head[7] == "-" and head[8:].isdigit()):
        return None
    try:
        return dt.date(int(head[:4]), int(head[5:7]), int(head[8:]))
    except ValueError:
        return None


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except PermissionError:
        raise CamError(*unreadable_message(path))
    except json.JSONDecodeError as e:
        raise CamError(f"文件损坏，无法解析：{path}（{e}）")


def read_bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None
    except PermissionError:
        raise CamError(*unreadable_message(path))


def unreadable_message(path):
    """没有权限读某个文件时的说明和修法：属主是谁、权限多少、当前用户是谁。

    常见原因是用 sudo 跑过 claude，~/.claude.json 之类的文件就归了 root；属主不是自己时给 chown，是自己时给 chmod。
    返回 (说明, 怎么办)，正好是 CamError 的两个参数。
    """
    me = getpass.getuser()
    try:
        st = os.stat(path)
    except OSError:
        return f"没有权限读 {path}（当前用户 {me}）", f"ls -l {path} 看看它的属主和权限"
    mode = f"0{st.st_mode & 0o777:o}"
    owner = None
    if not IS_WIN:
        try:
            import pwd
            owner = pwd.getpwuid(st.st_uid).pw_name
        except (ImportError, KeyError):
            owner = str(st.st_uid)
    if owner is not None and owner != me:
        return (f"没有权限读 {path}（属主 {owner}，权限 {mode}；当前用户 {me}）",
                f"这个文件应该归你，用 sudo 跑过 claude 会变成 root 的：sudo chown {me} {path}")
    return f"没有权限读 {path}（权限 {mode}，当前用户 {me}）", f"chmod u+rw {path}"


def write_json_atomic(path, data, private=False, compact=False):
    # 目标是符号链接（比如 dotfiles 管理的 ~/.claude.json）时写到链接指向的文件，保留链接本身。
    # compact：一行写完、不缩进（usage-samples.json 是一大串数字，缩进的话每个数字占一行）
    path = os.path.realpath(path)
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if compact:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            else:
                json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        if private and not IS_WIN:
            os.chmod(tmp, 0o600)
        elif not IS_WIN and os.path.exists(path):
            os.chmod(tmp, os.stat(path).st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class CamError(Exception):
    """给用户看的错误。advice 是“→ 怎么办”，体检和命令行都会单独显示。"""

    def __init__(self, msg, advice=""):
        super().__init__(msg)
        self.advice = advice


class FileLock:
    """跨进程锁：Unix 用 flock，Windows 用 LockFileEx（Rust 版 File::lock 用的是同一种锁）。

    锁由操作系统持有，进程退出或崩溃时自动释放，不会留下残留锁，也不会被别人误删。
    每次加锁都单独打开文件，所以同一进程里的不同线程之间也互斥。
    """

    def __init__(self, path, timeout=30.0):
        self.path = path
        self.timeout = timeout
        self.fd = None

    def try_acquire(self):
        """不等待，拿到锁返回 True。"""
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if IS_WIN:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self):
        if self.fd is None:
            return
        if IS_WIN:
            try:
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(self.fd)  # Unix 上关闭文件即释放 flock
        self.fd = None

    def __enter__(self):
        deadline = time.monotonic() + self.timeout
        while not self.try_acquire():
            if time.monotonic() > deadline:
                raise CamError(f"数据目录被占用（{self.path}），请稍后重试")
            time.sleep(0.05)
        return self

    def __exit__(self, *a):
        self.release()


# --------------------------------------------------------------------------- 存储

class Store:
    def __init__(self, root=None):
        self.root = root or cam_home()
        self.accounts_path = os.path.join(self.root, "accounts.json")
        self.secrets_dir = os.path.join(self.root, "secrets")
        self.backups_dir = os.path.join(self.root, "backups")
        self.profiles_dir = os.path.join(self.root, "browser-profiles")
        os.makedirs(self.root, exist_ok=True)
        if not IS_WIN:
            try:
                os.chmod(self.root, 0o700)
            except OSError:
                pass

    def lock(self):
        # 旧版本用的是 .lock（独占创建文件），换成新文件名，避免旧版把新锁当残留删掉
        return FileLock(os.path.join(self.root, "accounts.lock"))

    def background_lock(self):
        """后台任务（自动导入、时间规则、定时刷新）只让一个进程做：桌面版、cam serve、菜单栏插件谁先拿到谁做。"""
        return FileLock(os.path.join(self.root, "background.lock"), timeout=0)

    def load(self):
        data = read_json(self.accounts_path, None) or {}
        data.setdefault("version", 1)
        data.setdefault("active", {})
        data.setdefault("accounts", [])
        data.setdefault("switch_log", [])
        data.setdefault("rules", [])
        for a in data["accounts"]:
            a.setdefault("manual", {})
            a.setdefault("usage", None)
        return data

    def save(self, data):
        data["switch_log"] = data.get("switch_log", [])[-2000:]
        write_json_atomic(self.accounts_path, data)

    def secret_path(self, acc_id):
        return os.path.join(self.secrets_dir, f"{acc_id}.json")

    def load_secret(self, acc_id):
        return read_json(self.secret_path(acc_id), {}) or {}

    def save_secret(self, acc_id, secret):
        os.makedirs(self.secrets_dir, exist_ok=True)
        if not IS_WIN:
            try:
                os.chmod(self.secrets_dir, 0o700)
            except OSError:
                pass
        write_json_atomic(self.secret_path(acc_id), secret, private=True)

    def delete_secret(self, acc_id):
        try:
            os.remove(self.secret_path(acc_id))
        except FileNotFoundError:
            pass

    def new_backup_dir(self, tag):
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        d = os.path.join(self.backups_dir, f"{stamp}-{tag}")
        i = 1
        while os.path.exists(d):
            d = os.path.join(self.backups_dir, f"{stamp}-{tag}-{i}")
            i += 1
        os.makedirs(d)
        if not IS_WIN:
            os.chmod(d, 0o700)
        return d

    def prune_backups(self):
        """只清理切换前的现场备份（<时间戳>-before-<id>），保留最近 BACKUP_KEEP 份。

        删除账号、退出登录留下的备份里有唯一一份凭据，不自动清理。
        """
        try:
            items = sorted(n for n in os.listdir(self.backups_dir) if n[16:].startswith("before-"))
        except FileNotFoundError:
            return
        for name in items[:-BACKUP_KEEP]:
            shutil.rmtree(os.path.join(self.backups_dir, name), ignore_errors=True)


def new_id():
    return pysecrets.token_hex(4)


def find_account(data, key):
    accs = data["accounts"]
    if key is None:
        raise CamError("需要指定账号")
    key = str(key).strip()
    if key.isdigit() and 1 <= int(key) <= len(accs) and not any(a["id"] == key for a in accs):
        return accs[int(key) - 1]
    for field in ("id", "label", "email"):
        hits = [a for a in accs if (a.get(field) or "").lower() == key.lower()]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise CamError(f"“{key}”匹配到多个账号，请用 id")
    hits = [a for a in accs if a["id"].startswith(key)]
    if len(hits) == 1:
        return hits[0]
    raise CamError(f"找不到账号：{key}（用 cam ls 查看）")


# --------------------------------------------------------------------------- Claude Code 凭据

def keychain_read(service=KEYCHAIN_SERVICE):
    """读不出来（没有条目、被拒绝、超时）都返回 None。service 默认是 Claude Code 平常用的那一条。"""
    # 有些版本 account 不是用户名，查不到时退一步只按 service 查
    for by_user in (["-a", getpass.getuser()], []):
        try:
            r = subprocess.run(["security", "find-generic-password", "-s", service, *by_user, "-w"],
                               capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r.returncode == 0:
            break
    else:
        return None
    raw = r.stdout.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        try:  # 某些情况下以十六进制返回
            return json.loads(bytes.fromhex(raw).decode())
        except Exception:
            return None


def keychain_exists():
    """钥匙串里有没有 Claude Code 的条目（只查是否存在，不读内容，不会弹授权窗）。查不了时按“有”算，宁可不删。"""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE],
                           capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return True
    return r.returncode == 0


def keychain_read_raw(service):
    """钥匙串里这一条的内容，原样的字符串（不当 JSON 解）；没有、被拒绝、超时都是 None。"""
    for by_user in (["-a", getpass.getuser()], []):
        try:
            r = subprocess.run(["security", "find-generic-password", "-s", service, *by_user, "-w"],
                               capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r.returncode == 0:
            return r.stdout.rstrip("\n") or None
    return None


def keychain_write(obj):
    keychain_write_raw(KEYCHAIN_SERVICE, json.dumps(obj, separators=(",", ":")))


def keychain_write_raw(service, value):
    payload = value.encode().hex()
    user = getpass.getuser().replace('"', '')
    # 通过 stdin 交互模式写入，密钥不会出现在进程参数里
    cmd = f'add-generic-password -U -a "{user}" -s "{service}" -X {payload}\n'
    try:
        r = subprocess.run(["security", "-i"], input=cmd, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        raise CamError("写入钥匙串超时（可能在等授权弹窗）。重新运行，弹窗时点“始终允许”")
    except OSError as e:
        raise CamError(f"无法调用 security：{e}")
    if r.returncode != 0 or "error" in (r.stderr or "").lower():
        raise CamError(f"写入钥匙串失败：{r.stderr.strip() or r.returncode}")


def read_live_credentials():
    """返回 (creds_dict or None, where)。"""
    if use_keychain():
        kc = keychain_read()
        if kc:
            return kc, "keychain"
        if keychain_exists():  # 钥匙串里有条目但这次没读出来（锁着、授权窗没点）：不能退回去读旧的文件版本，当这次没读到
            return None, None
    data = read_json(claude_credentials_file(), None)
    if data:
        return data, "file"
    return None, None


def write_live_credentials(creds, where_hint=None):
    target = where_hint
    if target is None or use_keychain():  # macOS 上 Claude Code 只认钥匙串：就算这次是从文件读出来的，也不能只写文件
        target = "keychain" if use_keychain() else "file"
    if target == "keychain":
        keychain_write(creds)
        # 同时存在文件版本时一并更新，避免 Claude Code 读到旧文件
        if os.path.exists(claude_credentials_file()):
            write_json_atomic(claude_credentials_file(), creds, private=True)
    else:
        write_json_atomic(claude_credentials_file(), creds, private=True)


def read_oauth_account():
    cj = read_json(claude_json_file(), {}) or {}
    return cj.get("oauthAccount")


def update_json_file(path, mutate, attempts=5):
    """读-改-写一个别人也会写的 JSON 文件（~/.claude.json，Claude Code 运行时也会写）。

    写入前再读一次，内容变了就重新合并；写完再读回来确认改动还在。这样不会用旧内容覆盖掉
    Claude Code 刚写进去的项目设置。
    """
    real = os.path.realpath(path)
    for _ in range(attempts):
        before = read_bytes(real)
        try:
            obj = json.loads(before) if before and before.strip() else {}
        except json.JSONDecodeError as e:
            raise CamError(f"文件损坏，无法解析：{path}（{e}）")
        if not isinstance(obj, dict):
            obj = {}
        want = mutate(obj)
        if read_bytes(real) != before:
            continue
        write_json_atomic(real, obj)
        if want is None or want((read_json(real, {}) or {})):
            return obj
    raise CamError(f"{path} 一直在被其它程序改写，请先退出正在运行的 claude 再试")


def write_oauth_account(oauth_account):
    def mutate(cj):
        if oauth_account is None:
            cj.pop("oauthAccount", None)
        else:
            cj["oauthAccount"] = oauth_account
        return lambda now: now.get("oauthAccount") == oauth_account
    update_json_file(claude_json_file(), mutate)


def oauth_block(creds):
    return (creds or {}).get("claudeAiOauth") or {}


def token_fp(rt):
    return hashlib.sha256(rt.encode()).hexdigest()[:16]


def match_identity(accs, uuid=None, email=None):
    """按 accountUuid、邮箱在账号列表里找人。"""
    if uuid:
        for a in accs:
            if a.get("account_uuid") == uuid:
                return a
    email = (email or "").lower()
    if email:
        for a in accs:
            if (a.get("email") or "").lower() == email:
                return a
    return None


def identity_agrees(acc, uuid=None, email=None):
    """账号已知的身份和给出的身份是否一致；任何一方缺信息时视为一致。"""
    if acc.get("account_uuid") and uuid:
        return acc["account_uuid"] == uuid
    if acc.get("email") and email:
        return acc["email"].lower() == email.lower()
    return True


def identify_code_account(data, oauth_account, creds):
    """找出当前登录属于哪个已保存账号。

    先比 refresh token 指纹：token 本身就是凭据，比 ~/.claude.json 里的 oauthAccount 可靠
    （oauthAccount 可能和凭据对不上，比如切换前打开的 claude 会话刷新后把旧账号的 token 写回了）。
    token 换过（刷新或重新登录）时才退回到 accountUuid / 邮箱。
    """
    code_accs = [a for a in data["accounts"] if a["kind"] == "claude_code"]
    rt = oauth_block(creds).get("refreshToken")
    if rt:
        fp = token_fp(rt)
        for a in code_accs:
            if a.get("token_fp") == fp:
                return a
    oa = oauth_account or {}
    return match_identity(code_accs, oa.get("accountUuid"), oa.get("emailAddress"))


def probe_token_owner(access_token, timeout=6):
    """用 /api/oauth/profile 问出这个 access token 真正属于谁。

    返回 (HTTP 状态, {"uuid","email"} 或 None)。状态 0 表示根本没连上（离线），和服务端明确说
    “不认识这个 token”不是一回事：前者只是暂时核对不了，后者是答案。
    """
    st, prof = http_json("GET", f"{API_BASE}/api/oauth/profile", headers=oauth_headers(access_token),
                         timeout=timeout)
    if st != 200 or not isinstance(prof, dict):
        return st, None
    a = prof.get("account") or {}
    if not (a.get("uuid") or a.get("email")):
        return st, None
    return st, {"uuid": a.get("uuid"), "email": a.get("email")}


def token_owner(access_token, timeout=6):
    return probe_token_owner(access_token, timeout)[1]


def apply_oauth_account_meta(acc, oauth_account, creds):
    oa = oauth_account or {}
    ob = oauth_block(creds)
    if oa.get("accountUuid"):
        acc["account_uuid"] = oa["accountUuid"]
    if oa.get("emailAddress"):
        acc["email"] = oa["emailAddress"]
    if oa.get("organizationName"):
        acc["org_name"] = oa["organizationName"]
    if ob.get("subscriptionType"):
        acc["plan"] = ob["subscriptionType"]
    if ob.get("refreshToken"):
        acc["token_fp"] = token_fp(ob["refreshToken"])


PENDING_ID = "_pending-live"  # secrets 目录里暂存“还没认出主人”的那份登录；账号 id 是 8 位十六进制，不会撞名
PENDING_MAX_DAYS = 7


def access_token_fresh(ob):
    """access token 本地看还没过期。过期了 /api/oauth/profile 必然 401，不必白跑一趟。"""
    return (ob.get("expiresAt") or 0) > time.time() * 1000


def file_credentials(store, acc, ob, creds, where, oauth_account=None):
    """把一份已确认属于 acc 的登录存进它名下。oauth_account 只在它描述的就是 acc 时传入。

    saved_at 记的是这个 refresh token 是什么时候拿到的：token 没换就沿用原来的时间，
    这样才能和暂存的登录比谁更新（见 _file_pending）。
    """
    prev = store.load_secret(acc["id"])
    same_rt = (prev.get("claudeAiOauth") or {}).get("refreshToken") == ob.get("refreshToken")
    apply_oauth_account_meta(acc, oauth_account, creds)
    store.save_secret(acc["id"], {
        "claudeAiOauth": ob, "oauthAccount": oauth_account if oauth_account else prev.get("oauthAccount"),
        "raw": creds, "store": where,
        "saved_at": prev.get("saved_at") if same_rt and prev.get("saved_at") else now_iso(),
    })


def park_unverified(store, data, candidate, ob, creds, where, oa):
    """认不出这份登录是谁的（离线，或 access token 已过期而 refresh token 又换过）时调用：
    原样暂存，不往任何账号里写。~/.claude.json 里的名字可能是旧会话写回时留下的别人的名字，
    信了就会把 A 的 token 存进 B。能核对时再归档（resolve_pending / adopt_pending_for）。
    """
    prev = store.load_secret(PENDING_ID)
    same_rt = (prev.get("claudeAiOauth") or {}).get("refreshToken") == ob.get("refreshToken")
    at = prev.get("at") if same_rt and prev.get("at") else now_iso()
    cid = candidate["id"] if candidate else None
    store.save_secret(PENDING_ID, {"claudeAiOauth": ob, "oauthAccount": oa or None, "raw": creds,
                                   "store": where, "candidate": cid, "at": at})
    who = f"可能是“{candidate['label']}”，" if candidate else ""
    data["live_unverified"] = {
        "at": at, "candidate": cid,
        "message": (f"Claude Code 当前的登录暂时无法确认属于哪个账号（{who}离线或登录已过期，核对不了），"
                    "这次没有保存。启动一次 claude 或联网后会自动处理。"),
    }


def _newer(a, b):
    """时间戳 a 晚于 b（两边后端写的格式可能略有差异，解析后再比）。"""
    ta, tb = parse_iso(a), parse_iso(b)
    return bool(ta and tb and ta > tb)


def _pending_is_stale(p):
    at = parse_iso(p.get("at"))
    return at is None or dt.datetime.now(dt.timezone.utc) - at > dt.timedelta(days=PENDING_MAX_DAYS)


def _file_pending(store, data, p, ob, owner):
    """暂存的登录已核对出主人：归到它名下；账号里已有更新的就不覆盖；没有这个账号就新建。"""
    code_accs = [a for a in data["accounts"] if a["kind"] == "claude_code"]
    acc = match_identity(code_accs, owner["uuid"], owner["email"])
    if acc is None:
        acc = {
            "id": new_id(), "kind": "claude_code", "label": owner.get("email") or "未命名账号",
            "email": owner.get("email"), "plan": None, "org_name": None, "account_uuid": owner.get("uuid"),
            "manual": {}, "usage": None, "created_at": now_iso(), "last_switched_at": now_iso(),
        }
        data["accounts"].append(acc)
    elif _newer(store.load_secret(acc["id"]).get("saved_at"), p.get("at")):
        return acc
    oa = p.get("oauthAccount") or {}
    oa_ok = bool(oa) and identity_agrees(acc, oa.get("accountUuid"), oa.get("emailAddress"))
    file_credentials(store, acc, ob, p.get("raw"), p.get("store"), oa if oa_ok else None)
    return acc


def resolve_pending(store, data, live_fp=None):
    """处理之前暂存的登录：已有账号存着同一个 token、或放了太久就丢掉；能联网核对了就归档。"""
    p = store.load_secret(PENDING_ID)
    if not p:
        return
    ob = p.get("claudeAiOauth") or {}
    fp = token_fp(ob.get("refreshToken") or "")
    if live_fp is not None and fp == live_fp:
        if p.pop("released_at", None):  # 又成了当前登录（旧会话写回来的）
            store.save_secret(PENDING_ID, p)
        return  # 就是当前生效的这份登录，走 snapshot_live 的正常流程
    if _pending_is_stale(p) or any(a.get("token_fp") == fp for a in data["accounts"] if a["kind"] == "claude_code"):
        store.delete_secret(PENDING_ID)
        return
    if live_fp is not None:
        release_pending(store, p)
    if not access_token_fresh(ob):
        return  # 核对要 access token 还有效；切换到候选账号时会用 refresh token 换一个再核对
    st, owner = probe_token_owner(ob.get("accessToken") or "")
    if owner:
        _file_pending(store, data, p, ob, owner)
        store.delete_secret(PENDING_ID)
    elif st == 401 and ob.get("refreshToken"):
        # 服务端不认这个 access token 了（比本地算的过期得早，或者已经被换掉）。refresh token 也许还能用：
        # 记成已过期留着，切换到它、手动刷新时用 refresh token 换一个再核对（见 adopt_pending_for）
        ob = dict(ob, expiresAt=0)
        p["claudeAiOauth"] = ob
        if isinstance(p.get("raw"), dict):
            p["raw"] = dict(p["raw"], claudeAiOauth=ob)
        store.save_secret(PENDING_ID, p)
    elif st == 401:
        store.delete_secret(PENDING_ID)  # 没有 refresh token，access token 又不认了，留着也没用；限流、5xx 只是这次核对不了，留着下次再问


def release_pending(store, p=None):
    """记下暂存的登录从现在起不是当前登录了：这之后才启动的 claude 会话读到的是别的登录（见 pending_holders）。"""
    p = p or store.load_secret(PENDING_ID)
    if p and not p.get("released_at"):
        p["released_at"] = now_iso()
        store.save_secret(PENDING_ID, p)


def _etime_secs(text):
    """ps 的 etime（[[天-]时:]分:秒）换成秒；看不懂返回 None。"""
    days, _, rest = text.rpartition("-")
    try:
        total = int(days) * 24 if days else 0
        parts = [int(x) for x in rest.split(":")]
    except ValueError:
        return None
    if not 2 <= len(parts) <= 3:
        return None
    if len(parts) == 3:
        total += parts.pop(0)
    return total * 3600 + parts[0] * 60 + parts[1]


def pending_holders(p):
    """可能还拿着暂存的这份登录的 claude 进程有几个；进程没查出来时返回 None（当作有）。

    替它换 token 之前问这个：还有会话拿着它的话，两边各换一次 refresh token 会互相顶掉。
    它不再是当前登录之后（released_at）才启动的会话读到的是别的登录，不算；Linux 上还看得出会话用的不是本机登录
    （自带 token、API Key、别的配置目录），也不算。启动时间看不出来的（Windows）都算。
    """
    procs = running_claude_processes()
    if isinstance(procs, ProcsUnknown):
        return None
    released = parse_iso(p.get("released_at"))
    if not procs or released is None:
        return len(procs)
    since = (dt.datetime.now(dt.timezone.utc) - released).total_seconds() - 5  # 运行了不到这么久的，是它让位之后才启动的
    sessions = claude_sessions()
    if sessions is not None:
        known = {x["pid"]: x for x in sessions}
        age = {pid: x["secs"] for pid, x in known.items()}
    else:
        known = {}
        age = {pid: _etime_secs(t) for pid, t in _ps_etimes([pid for pid, _ in procs]).items()}
    n = 0
    for pid, _ in procs:
        if (known.get(pid) or {}).get("login") in ("own_token", "api_key", "config_dir"):
            continue
        if age.get(pid) is not None and age[pid] < since:
            continue
        n += 1
    return n


PENDING_HELD = "登录还暂存着没核对"  # 报错里带这句的归成 pending_login（见 _health_kind_of_error），不是登录失效


def _pending_why(reason, switching=False):
    """暂存的登录这次为什么没核对成（adopt_pending_for 的返回值），换成给人看的话。"""
    if reason == "sessions":
        return ("有 claude 会话可能还在用它。等这些会话退出后再切换，或者切换时选“现在就切”" if switching
                else "有 claude 会话可能还在用它，等它们退出后再刷新，或者直接切换到这个账号")
    if reason == "live":
        return ("它就是 Claude Code 现在用的登录。在 claude 里发一句话让它续上，再切换" if switching
                else "它就是 Claude Code 现在用的登录，在 claude 里发一句话它就会续上")
    return f"这次没核对成（{reason}），稍后再试"


def pending_held_error(reason, sure=True):
    """替账号续登录时暂存的登录没核对成，给的说法。网络问题照网络问题报；别的归成 pending_login，不说登录失效。

    sure=False：暂存的那份不一定是这个账号的（它保存的登录被服务端拒绝了，才想到可能是被暂存的那份顶掉的）。
    """
    if reason.startswith("续登录失败"):
        return reason
    head = (f"这个账号更新的一份{PENDING_HELD}" if sure
            else f"保存的那份登录被服务端拒绝了，不过还有一份{PENDING_HELD}，可能就是这个账号更新的那份")
    return f"{head}：{_pending_why(reason)}。先不用重新登录"


def adopt_pending_for(store, data, target, force=False, only_candidate=True):
    """替 target 续登录、切换到 target 之前：暂存的登录可能是它的、又比它保存的新，现在核对一下。

    access token 过期就用 refresh token 换一个再问。换之前要确认没有 claude 会话还拿着它（pending_holders）；
    force=True 是用户明说“现在就切”（已经告诉过他正在运行的会话要重开），不再等。
    核对出来是谁的就归到谁名下：真是 target 的，接下来就用上最新的 token；其实是别人的，也不会写进 target。
    only_candidate=False：暂存时猜的不是 target 也核对（target 保存的登录刚被服务端拒绝，可能就是被这份顶掉的：
    旧会话写回登录时 ~/.claude.json 里留的是别人的名字，猜的人就不对）。

    返回空串表示处理完了（或者没有和 target 有关的暂存）；否则是这次没核对成的原因：sessions、live、
    “续登录失败…”（网络）或“问不出这份登录是谁的”，暂存还留着。这时 target 自己保存的 refresh token 多半已经被
    暂存的那份顶掉了，调用方不要再拿它去续：服务端会拒绝，看起来就像登录失效了。
    """
    p = store.load_secret(PENDING_ID)
    if not p or (only_candidate and p.get("candidate") != target["id"]):
        return ""
    if _newer(store.load_secret(target["id"]).get("saved_at"), p.get("at")):
        return ""  # target 后来又拿到过更新的 token，暂存的这份对它没用了
    ob = dict(p.get("claudeAiOauth") or {})
    owner = token_owner(ob["accessToken"]) if access_token_fresh(ob) and ob.get("accessToken") else None
    if not owner and not ob.get("refreshToken"):
        return ""  # 没有 refresh token 的登录顶不掉 target 保存的那份，也没法换新再核对：留着等 resolve_pending
    if not owner:
        if token_fp(ob["refreshToken"]) == token_fp(oauth_block(read_live_credentials()[0]).get("refreshToken") or ""):
            return "live"  # 当前登录从不替它续
        if not force and pending_holders(p) != 0:
            return "sessions"
        try:
            tok = refresh_oauth(ob["refreshToken"])
        except CamError as e:
            if "登录已失效" in str(e):  # refresh token 本身已作废，这份登录没用了
                store.delete_secret(PENDING_ID)
                return ""
            return str(e)
        ob["accessToken"] = tok["access_token"]
        if tok.get("refresh_token"):
            ob["refreshToken"] = tok["refresh_token"]
        ob["expiresAt"] = int((time.time() + (tok.get("expires_in") or 28800)) * 1000)
        set_renewed_login_expiry(ob, tok)
        raw = dict(p.get("raw") or {})
        raw["claudeAiOauth"] = ob
        p["raw"], p["claudeAiOauth"] = raw, ob
        store.save_secret(PENDING_ID, p)  # 旧的 refresh token 已作废：新的先存回暂存，下面核对失败也不能丢这份登录
        owner = token_owner(ob["accessToken"])
    if not owner:
        return "问不出这份登录是谁的"  # 还是核对不了：暂存留着
    _file_pending(store, data, p, ob, owner)
    store.delete_secret(PENDING_ID)
    return ""


def snapshot_live(store, data, label=None, create_if_unknown=True):
    """把当前生效的 Claude Code 登录保存回对应账号；未知账号自动导入。返回账号或 None。

    只有确认了这份登录是谁的才会存进账号：refresh token 指纹和某个账号保存的一致，或者联网用
    /api/oauth/profile 问出了主人。两样都做不到（离线、access token 过期）时暂存起来，不碰任何账号。
    凭据和 ~/.claude.json 里的 oauthAccount 对不上时，以凭据为准：token 存进它真正的主人名下，
    不会覆盖别的账号，并在 data["live_mismatch"] 里留下说明。
    """
    creds, where = read_live_credentials()
    ob = oauth_block(creds)
    if not creds or not ob.get("accessToken"):
        return None
    oa = read_oauth_account() or {}
    code_accs = [a for a in data["accounts"] if a["kind"] == "claude_code"]
    live_fp = token_fp(ob.get("refreshToken") or "")
    resolve_pending(store, data, live_fp)
    acc = identify_code_account(data, oa, creds)
    by_token = acc is not None and acc.get("token_fp") == live_fp
    oa_uuid, oa_email = oa.get("accountUuid"), oa.get("emailAddress")
    owner, unreachable = None, False
    if not by_token:
        # token 换过了，只能靠 oauthAccount 认人；先联网核对一下这份凭据到底是谁的
        if access_token_fresh(ob):
            st, owner = probe_token_owner(ob["accessToken"])
            unreachable = owner is None and st != 401  # 离线、限流、5xx 都是“这次核对不了”：不能按 ~/.claude.json 里的名字把它存进别人名下；只有 401 是服务端明确不认
        else:
            unreachable = True  # 过期了，问也是 401
        if owner and (acc is None or not identity_agrees(acc, owner["uuid"], owner["email"])):
            acc = match_identity(code_accs, owner["uuid"], owner["email"])
    if not (by_token or owner) and unreachable and code_accs:
        park_unverified(store, data, acc, ob, creds, where, oa)
        if acc is not None:
            data["active"]["claude_code"] = acc["id"]  # 只是显示用的最佳猜测
        return acc
    data.pop("live_unverified", None)
    pend = store.load_secret(PENDING_ID)
    if pend and token_fp((pend.get("claudeAiOauth") or {}).get("refreshToken") or "") == live_fp:
        store.delete_secret(PENDING_ID)  # 暂存的就是这份，现在认出来了
    # oauthAccount 是否描述的就是这份凭据的主人
    if acc is not None:
        oa_ok = bool(oa) and identity_agrees(acc, oa_uuid, oa_email)
    else:
        oa_ok = bool(oa) and (owner is None or identity_agrees(
            {"account_uuid": owner["uuid"], "email": owner["email"]}, oa_uuid, oa_email))
    if acc is None:
        if not create_if_unknown:
            return None
        email = (owner or {}).get("email") or (oa_email if oa_ok else None)
        acc = {
            "id": new_id(), "kind": "claude_code",
            "label": label or email or "未命名账号",
            "email": email, "plan": None, "org_name": None, "account_uuid": (owner or {}).get("uuid"),
            "manual": {}, "usage": None, "created_at": now_iso(), "last_switched_at": now_iso(),
        }
        data["accounts"].append(acc)
        # 首次导入时记一条切换日志，便于本地用量归属
        if data["active"].get("claude_code") is None:
            data["switch_log"].append({"id": acc["id"], "at": now_iso()})
    elif label:
        acc["label"] = label
    if oa_ok:
        data.pop("live_mismatch", None)
    elif oa:
        # oauthAccount 是别人的：不用它改这个账号的资料，也不把它存进这个账号
        data["live_mismatch"] = {
            "at": now_iso(), "account": acc["id"], "claude_json_email": oa_email,
            "message": (f"Claude Code 实际在用的登录属于“{acc['label']}”，但 ~/.claude.json 里写的是 {oa_email}。"
                        "通常是切换前打开的 claude 会话刷新 token 后写回了旧账号。退出所有 claude 会话后重新切换一次即可。"),
        }
    else:
        data.pop("live_mismatch", None)  # ~/.claude.json 里根本没有 oauthAccount，谈不上对不上
    file_credentials(store, acc, ob, creds, where, oa if oa_ok else None)
    data["active"]["claude_code"] = acc["id"]
    return acc


def auto_import(store):
    """检测 Claude Code 当前登录；是新账号就自动保存。返回新账号或 None。"""
    with store.lock():
        data = store.load()
        before = {a["id"] for a in data["accounts"]}
        acc = snapshot_live(store, data)
        store.save(data)
    if acc and acc["id"] not in before:
        return acc
    return None


def live_fingerprint():
    """登录状态的指纹：文件修改时间；macOS 钥匙串取内容哈希。"""
    parts = []
    for p in (claude_credentials_file(), claude_json_file()):
        try:
            parts.append(str(os.path.getmtime(p)))
        except OSError:
            parts.append("-")
    if use_keychain():
        kc = keychain_read()
        rt = oauth_block(kc).get("refreshToken") if kc else None
        parts.append(hashlib.sha256((rt or "").encode()).hexdigest()[:12])
    return "|".join(parts)


def backup_live(store, tag, into=None):
    """把 Claude Code 当前的登录（凭据、~/.claude.json）抄一份到备份目录。into 给了就抄进这个已有的目录，不另建。"""
    d = into or store.new_backup_dir(tag)
    creds, where = read_live_credentials()
    if creds:
        write_json_atomic(os.path.join(d, "credentials.json"), {"store": where, "data": creds}, private=True)
    if os.path.exists(claude_json_file()):
        shutil.copy2(claude_json_file(), os.path.join(d, "claude.json"))
        if not IS_WIN:
            os.chmod(os.path.join(d, "claude.json"), 0o600)
    store.prune_backups()
    return d


KEYCHAIN_UNREADABLE = ("钥匙串里有 Claude Code 的登录，但读取失败（被拒绝或超时）。为了不丢掉最新的登录，"
                       "这次什么都没改。重新运行，弹窗时点“始终允许”")


def live_keychain_checked():
    """要删钥匙串里的登录之前先读一遍：读得出来才删（返回读到的，没有钥匙串或里面没有这一条是 None）。
    有这一条却读不出来就报错，什么都不动——读不出来就删，最新的 refresh token 就没了。"""
    if not use_keychain():
        return None
    kc = keychain_read()
    if not kc and keychain_exists():
        raise CamError(KEYCHAIN_UNREADABLE)
    return kc


def logout_live(store, tag, into=None):
    """退出 Claude Code 当前的登录：先备份（backup_live），再删掉钥匙串里的那条、凭据文件和 ~/.claude.json 里的 oauthAccount
    （和 Claude Code 自己的 /logout 清掉的一样；项目、会话记录、设置都不动）。返回备份目录。
    调用方先把最新的 token 存回账号（snapshot_live），之后自己改 active（mark_logged_out，或者手里的 data）。"""
    kc = live_keychain_checked()
    backup = backup_live(store, tag, into)
    if kc:
        keychain_delete()
    if os.path.exists(claude_credentials_file()):
        os.unlink(claude_credentials_file())
    if os.path.exists(claude_json_file()):
        write_oauth_account(None)
    return backup


def _is_claude_cmd(argv0, cmdline):
    """argv0 是可执行文件（或进程名），cmdline 是完整命令行。"""
    exe = argv0.replace("\\", "/")
    name = exe.rsplit("/", 1)[-1]
    low_exe = exe.lower()
    # Claude 桌面 App（macOS 上叫 Claude，Windows 上装在 AnthropicClaude 下）不算
    if "/claude.app/" in low_exe or "anthropicclaude" in low_exe or "/windowsapps/" in low_exe:
        return False
    if re.search(r"(?:^|\s)--type(?:=|\s)", cmdline or ""):  # Electron 的子进程（渲染、GPU…）：桌面版的，不是 Claude Code
        return False
    if name in ("claude", "claude.exe") or "/claude/versions/" in exe:  # 原生安装版
        return not _is_desktop_cmd(cmdline)  # Linux 上桌面版的可执行文件也叫 claude
    if name.lower() in ("node", "node.exe", "bun", "bun.exe"):  # npm 安装版
        low = cmdline.replace("\\", "/").lower()
        return "@anthropic-ai/claude-code" in low or "claude-code/cli" in low
    return False


class ProcsUnknown(list):
    """进程没查出来（ps / PowerShell 出错或超时）时 running_claude_processes 返回的空列表。

    显示上当 0 个；要据此做决定的地方（自动切换、替暂存的登录换 token）用 claude_may_be_running，把“没查出来”当成“可能有”。
    """


# ---- Windows 上查进程、查系统设置都要起一次 PowerShell（每次大约半秒 CPU）：几处要用的合并成一次，结果几秒内共用

WIN_PROCS_SECS = 3  # 只是显示的地方（桌面版开着没有、体检）几秒内共用一次进程表
WIN_PROCS_REUSE = 1  # 数 Claude Code 会话（切换前也要看）只用一秒内查过的：PowerShell 查一次本身就要半秒多
# 每行：pid、程序路径、名字、启动时间（Unix 秒，拿不到是空的）、命令行；命令行放最后，里面有 Tab 也不怕
WIN_PROCS_PS = ("$ErrorActionPreference='Stop'; Get-CimInstance Win32_Process | ForEach-Object { $t = ''; "
                "try { if ($_.CreationDate) { $t = ([DateTimeOffset]$_.CreationDate).ToUnixTimeSeconds() } } catch {}; "
                "\"$($_.ProcessId)`t$($_.ExecutablePath)`t$($_.Name)`t$t`t$($_.CommandLine)\" }")
_WIN_PROCS = {"t": 0.0, "rows": None}
_WIN_PROCS_LOCK = threading.Lock()


def parse_windows_processes(text):
    """WIN_PROCS_PS 的输出 → [(pid, 程序路径（可能是空的）, 名字, 命令行, 启动时间（Unix 秒）或 None)]。
    规则和 Rust 版 health::parse_windows_processes 一致（tests/shared/windows_env.json）。"""
    rows = []
    for line in str(text or "").splitlines():
        parts = line.rstrip("\r").split("\t", 4)
        if len(parts) == 5 and parts[0].strip().isdigit():
            st = parts[3].strip()
            rows.append((int(parts[0].strip()), parts[1].strip(), parts[2].strip(), parts[4].strip(),
                         int(st) if st.isdigit() and int(st) > 0 else None))
    return rows


def windows_processes(max_age=0):
    """Windows 上的全部进程 [(pid, 程序路径, 名字, 命令行, 启动时间)]：Claude Code 会话、桌面版、cam 自己的面板服务共用一次 PowerShell 查询，
    max_age 秒内查过的直接用（0 是现查：切换、退出桌面版这些要据此做决定的地方）。查不出来抛 OSError。"""
    with _WIN_PROCS_LOCK:
        if max_age > 0 and _WIN_PROCS["rows"] is not None and time.monotonic() - _WIN_PROCS["t"] < max_age:
            return _WIN_PROCS["rows"]
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", WIN_PROCS_PS], capture_output=True, timeout=20,
                               **NO_WINDOW)
        except subprocess.SubprocessError as e:
            raise OSError(f"PowerShell 查进程超时：{e}") from e
        if r.returncode != 0:  # PowerShell 自己出错了：不是“没有进程”
            raise OSError("PowerShell 查进程出错")
        rows = parse_windows_processes(decode_output(r.stdout))
        _WIN_PROCS.update(t=time.monotonic(), rows=rows)
        return rows


WIN_ENV_SECS = 5  # 一次环境检测里 DNS、系统语言、默认路由三处共用一次 PowerShell
WIN_ENV_PS = ("$ErrorActionPreference='SilentlyContinue'; "
              "$dns = @(Get-DnsClientServerAddress | ForEach-Object { $_.ServerAddresses }); "
              "$r = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -AddressFamily IPv4 | Sort-Object RouteMetric, InterfaceMetric "
              "| Select-Object -First 1; $a = $null; if ($r) { $a = Get-NetAdapter -InterfaceIndex $r.InterfaceIndex }; "
              "$w = ''; try { $w = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes((netsh wlan show interfaces | Out-String))) } catch {}; "
              "[pscustomobject]@{ dns = $dns; culture = (Get-Culture).Name; route = \"$($r.InterfaceAlias)\"; "
              "route_desc = \"$($a.InterfaceDescription)\"; wlan = $w } | ConvertTo-Json -Compress")
_WIN_ENV = {"t": 0.0, "v": None}


def parse_windows_env(text):
    """WIN_ENV_PS 的输出（ConvertTo-Json）→ {"dns": [...], "culture", "route", "route_desc", "wlan"}；前后有别的输出也认，解析不了的项是空的。
    wlan 是 netsh wlan show interfaces 的原文（脚本里转成了 base64，中文系统的代码页过管道不会乱）。
    规则和 Rust 版 health::parse_windows_env 一致（tests/shared/windows_env.json）。"""
    t = str(text or "")
    i, j = t.find("{"), t.rfind("}")
    try:
        v = json.loads(t[i:j + 1]) if 0 <= i < j else None
    except ValueError:
        v = None
    v = v if isinstance(v, dict) else {}
    dns = v.get("dns")
    dns = [dns] if isinstance(dns, str) else dns if isinstance(dns, list) else []
    text_of = lambda k: v.get(k).strip() if isinstance(v.get(k), str) else ""  # noqa: E731
    try:
        wlan = base64.b64decode(text_of("wlan"), validate=True).decode("utf-8", "replace") if text_of("wlan") else ""
    except ValueError:
        wlan = ""
    return {"dns": [d.strip() for d in dns if isinstance(d, str) and d.strip()],
            "culture": text_of("culture"), "route": text_of("route"), "route_desc": text_of("route_desc"), "wlan": wlan}


def windows_env(max_age=WIN_ENV_SECS):
    """Windows 上的 DNS 服务器、系统语言、默认路由用的网卡：一次 PowerShell 查出来，max_age 秒内共用。"""
    if _WIN_ENV["v"] is not None and time.monotonic() - _WIN_ENV["t"] < max_age:
        return _WIN_ENV["v"]
    v = parse_windows_env(_run_text(["powershell", "-NoProfile", "-Command", WIN_ENV_PS], timeout=20))
    _WIN_ENV.update(t=time.monotonic(), v=v)
    return v


def claude_may_be_running(procs=None):
    """有 claude 进程在跑，或者这次没查出来。自动替用户做事之前用这个问，不用 bool(running_claude_processes())。"""
    if procs is None:
        procs = running_claude_processes()
    return bool(procs) or isinstance(procs, ProcsUnknown)


def running_claude_processes():
    """正在运行的 Claude Code 进程 [(pid, 命令行)]，不含本进程。查不到时返回空的 ProcsUnknown。

    切换账号后，这些进程内存里还是旧账号的 token，刷新后还可能把旧账号写回凭据文件。
    Windows 上和桌面版、面板服务共用一次进程表（WIN_PROCS_REUSE 秒内查过的直接用：PowerShell 本身就要查半秒多）。
    """
    me = os.getpid()
    found = []
    try:
        if IS_WIN:
            # 用完整路径而不是 Name：桌面 App 的判断看的是路径，只给文件名的话
            # Claude 桌面 App（AnthropicClaude\…\claude.exe）会被当成 Claude Code
            for pid, exe, name, cmd, _ in windows_processes(WIN_PROCS_REUSE):
                if pid != me and name.lower() in ("claude.exe", "node.exe", "bun.exe") and _is_claude_cmd(exe or name, cmd):
                    found.append((pid, cmd or exe or name))
        elif proc_root():  # Linux 的 /proc（测试里 CAM_TEST_PROC_ROOT 指向一个假的）
            root = proc_root()
            for pid in os.listdir(root):
                if not pid.isdigit() or int(pid) == me:
                    continue
                try:
                    with open(os.path.join(root, pid, "cmdline"), "rb") as f:
                        argv = f.read().split(b"\0")
                except OSError:
                    continue
                argv = [a.decode("utf-8", "replace") for a in argv if a]
                if argv and _is_claude_cmd(argv[0], " ".join(argv)):
                    found.append((int(pid), " ".join(argv)))
        else:
            # macOS：comm 是可执行文件完整路径（可能带空格），args 是完整命令行
            def ps(field):
                r = subprocess.run(["ps", "-A", "-o", f"pid=,{field}="], capture_output=True, text=True, timeout=10)
                out = {}
                for line in r.stdout.splitlines():
                    pid, _, rest = line.strip().partition(" ")
                    if pid.isdigit():
                        out[int(pid)] = rest.strip()
                return out
            comm, args = ps("comm"), ps("args")
            if not comm:  # ps 至少会列出它自己；一行都没有就是没查成
                return ProcsUnknown()
            for pid, exe in comm.items():
                if pid != me and _is_claude_cmd(exe, args.get(pid, exe)):
                    found.append((pid, args.get(pid, exe)))
    except (OSError, subprocess.SubprocessError):
        return ProcsUnknown()
    return found


def running_summary(procs):
    pids = "、".join(str(p) for p, _ in procs[:5]) + ("…" if len(procs) > 5 else "")
    return f"有 {len(procs)} 个 claude 进程正在运行（pid {pids}）"


def running_warning(procs):
    if not procs:
        return ""
    return (running_summary(procs) + "，它们还在用切换前的账号，"
            "并可能在刷新 token 后把旧账号写回。请退出这些会话后重开（可用 claude --continue 接着聊）。")


# ---- 彻底清理、卸载、恢复都要先退掉 claude：说清楚还开着的是哪几个、从哪个程序里开的；面板上点过确认以后替人把它们结束掉

# 从 claude 进程往上一层层找父进程，碰到这些程序就知道它是从哪开的。每项：（说法，进程名的正则或 None，程序路径的正则或 None），
# 进程名去掉目录、开头的 -（登录 shell）和 .exe，都按小写、正斜杠比
LAUNCHER_APPS = (
    ("Claude 桌面版里开的", None, r"anthropicclaude/|/claude\.app/|/windowsapps/[^/]*claude"),
    ("Cursor 里开的", r"cursor( helper.*)?", r"/cursor\.app/|/\.cursor-server/"),
    ("Windsurf 里开的", r"windsurf( helper.*)?", r"/windsurf\.app/|/\.windsurf-server/"),
    ("VS Code 里开的", r"code( - insiders)?|code helper.*|codium|vscodium", r"/visual studio code[^/]*\.app/|/microsoft vs code[^/]*/|/\.vscode-server/"),
    ("JetBrains 的编辑器里开的", r"(idea|pycharm|webstorm|goland|clion|rider|phpstorm|rubymine|datagrip|studio)(64)?", None),
    ("Windows 终端里开的", r"windowsterminal|openconsole", None),
    ("iTerm 里开的", r"iterm2?", None),
    ("“终端”App 里开的", r"terminal", r"/terminal\.app/"),
    ("终端窗口里开的", r"gnome-terminal.*|konsole|xterm|xfce4-terminal|kitty|alacritty|wezterm.*|ghostty|foot|tilix|terminator|warp|tabby|hyper", None),
    ("tmux 里开的", r"tmux.*", None),
    ("screen 里开的", r"screen", None),
    ("SSH 远程登录后开的", r"sshd.*", None),
)
LAUNCHER_SHELLS = (
    ("PowerShell 窗口里开的", r"powershell|pwsh"),
    ("命令提示符（cmd）窗口里开的", r"cmd"),
    ("终端里开的", r"(ba|z|fi|da|k|tc|c)?sh|nu|login"),
)
LAUNCHED_BY_CAM = "cam 自己开的（查版本、升级用，一会儿就退）"
NO_PROJECT = "看不出是哪个项目"
# 每行：pid、父进程 pid、启动时间（Unix 秒，拿不到是空的）、程序路径（拿不到就是名字）；路径放最后
WIN_PARENTS_PS = ("$ErrorActionPreference='Stop'; Get-CimInstance Win32_Process | ForEach-Object { $t = ''; "
                  "try { if ($_.CreationDate) { $t = ([DateTimeOffset]$_.CreationDate).ToUnixTimeSeconds() } } catch {}; "
                  "$n = $_.ExecutablePath; if (-not $n) { $n = $_.Name }; "
                  "\"$($_.ProcessId)`t$($_.ParentProcessId)`t$t`t$n\" }")


def parse_process_parents(text):
    """WIN_PARENTS_PS 的输出 → {pid: (父进程 pid, 程序路径或名字, 启动时间（Unix 秒）或 None)}，不成样子的行跳过。"""
    out = {}
    for line in str(text or "").splitlines():
        parts = line.rstrip("\r").split("\t", 3)
        if len(parts) == 4 and parts[0].strip().isdigit() and parts[1].strip().isdigit():
            st = parts[2].strip()
            out[int(parts[0].strip())] = (int(parts[1].strip()), parts[3].strip(), int(st) if st.isdigit() and int(st) > 0 else None)
    return out


def process_parents():
    """本机每个进程的 {pid: (父进程 pid, 程序路径或名字, 启动时间或 None)}，查不出来是空的。
    只用来说“这个 claude 是从哪个程序里开的”、认出面板服务自己的上级；结束谁不看它，看 running_claude_processes。"""
    root = proc_root()
    out = {}
    if root:
        try:
            pids = [p for p in os.listdir(root) if p.isdigit()]
        except OSError:
            return out
        for pid in pids:
            stat = _proc_file(root, pid, "stat")
            if not stat:
                continue
            try:  # 进程名里可能有空格和括号：从最后一个 ) 后面数，第 2 项是父进程，第 20 项是启动时间（时钟周期）
                head, tail = stat.rsplit(b")", 1)
                f = tail.split()
                ppid, start = int(f[1]), int(f[19])
                comm = head.split(b"(", 1)[1].decode("utf-8", "replace")
            except (IndexError, ValueError):
                continue
            argv = [a for a in (_proc_file(root, pid, "cmdline") or b"").split(b"\0") if a]
            out[int(pid)] = (ppid, argv[0].decode("utf-8", "replace") if argv else comm, start)
        return out
    try:
        if IS_WIN:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", WIN_PARENTS_PS], capture_output=True, timeout=20, **NO_WINDOW)
            return parse_process_parents(decode_output(r.stdout)) if r.returncode == 0 else out
        txt = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return out
    for line in txt.splitlines():
        p = line.strip().split(None, 2)  # comm 是程序的完整路径，里面可能有空格
        if len(p) == 3 and p[0].isdigit() and p[1].isdigit():
            out[int(p[0])] = (int(p[1]), p[2].strip(), None)
    return out


def _launcher_phrase(path):
    """一个父进程的程序路径（或名字）→ (说法, 是不是认识的程序)；shell 只算“哪种窗口”，不认识的是 ("", False)。"""
    low = str(path or "").replace("\\", "/").lower()
    name = low.split(": ", 1)[0].rsplit("/", 1)[-1].lstrip("-")  # “sshd: me@pts/0”这类自己改过标题的：冒号前面才是名字
    name = name[:-4] if name.endswith(".exe") else name
    for phrase, names, paths in LAUNCHER_APPS:
        if (names and re.fullmatch(names, name)) or (paths and re.search(paths, low)):
            return phrase, True
    for phrase, names in LAUNCHER_SHELLS:
        if re.fullmatch(names, name):
            return phrase, False
    return "", False


def process_ancestors(pid, table):
    """pid 的上级进程（父、祖父…）的 pid，按 process_parents() 的表往上数；不含它自己。
    Windows 上父进程退了以后 pid 会被别的程序拿去用：“父进程”比它还晚启动的不算，到此为止。"""
    out, cur = [], pid
    for _ in range(16):
        row = table.get(cur)
        if not row:
            break
        ppid = row[0]
        parent = table.get(ppid)
        if not parent or ppid <= 0 or ppid == pid or ppid in out:
            break
        if IS_WIN and row[2] and parent[2] and parent[2] > row[2] + 2:
            break
        out.append(ppid)
        cur = ppid
    return out


def launched_from(pid, table, me=None):
    """pid 这个进程是从哪个程序里开的（“VS Code 里开的”“Windows 终端里开的”…），看不出来是空串。
    往上先碰到认识的程序（LAUNCHER_APPS）算数；一路只有 shell 就说是哪种窗口——几层 shell 套着的算最外面那层
    （PowerShell 窗口里经 cmd 的包装脚本开的，人看到的是 PowerShell 窗口）；上级是 cam 自己（me）就说是 cam 开的。"""
    me = os.getpid() if me is None else me
    shell = ""
    for ppid in process_ancestors(pid, table):
        if ppid == me:
            return LAUNCHED_BY_CAM
        phrase, app = _launcher_phrase(table[ppid][1])
        if app:
            return phrase
        shell = phrase or shell
    return shell


_FROM_SEEN = {}  # (pid, 命令行) → (从哪开的, 是不是面板服务自己的上级, 程序路径)：同一个进程只往上找一次（Windows 上要起一次 PowerShell）
_FROM_LOCK = threading.Lock()


def running_claude_view(procs=None):
    """还开着的 Claude Code 一行一个，给人看清楚是哪几个：[{"pid", "project", "cwd", "started_at", "from", "exe", "host"}]。
    project（文件夹名，聊天机器人的写是哪个机器人）/ cwd / started_at 和会话页的说法一样（看不出来是 None）；from 是从哪个程序里开的（launched_from）；exe 是它的程序路径
    （只有路径，不带参数：命令行里可能有提示词）；host 为真是这个 cam 进程自己就在它里面跑（结束它 cam 也跟着退，不替人结束）。
    进程没查出来（ProcsUnknown）返回 None。"""
    procs = running_claude_processes() if procs is None else procs
    if isinstance(procs, ProcsUnknown):
        return None
    keys = [(pid, cmd) for pid, cmd in procs]
    with _FROM_LOCK:
        for k in [k for k in _FROM_SEEN if k not in keys]:
            del _FROM_SEEN[k]
        if any(k not in _FROM_SEEN for k in keys):
            table = _quiet(process_parents)[0] or {}
            mine = set(process_ancestors(os.getpid(), table))
            for pid, cmd in (keys if table else ()):  # 这次没查出来就不记，下次再查
                path = (table.get(pid) or (0, ""))[1]
                _FROM_SEEN[(pid, cmd)] = (launched_from(pid, table), pid in mine,
                                          short_path(path) if re.search(r"[\\/]", path) else "")
        seen = dict(_FROM_SEEN)
    # 工作目录、启动时间：系统看得出的 + Claude Code 自己记的 + 钩子记的（和会话页同一套，但不去读会话记录的内容：那个慢）
    info = _quiet(claude_proc_info, procs)[0] or {}
    recs = {pid: rec for pid, _, rec, _, _ in (_quiet(lambda: match_sessions(procs, info, _load_session_state()["sessions"]))[0] or [])}
    h = home().replace("\\", "/").rstrip("/")
    out = []
    for pid, cmd in keys:
        inf, rec = info.get(pid) or {}, recs.get(pid) or {}
        cwd = str(inf.get("cwd") or rec.get("cwd") or "").replace("\\", "/").rstrip("/")
        shown = "~" + cwd[len(h):] if h and (cwd == h or cwd.startswith(h + "/")) else cwd
        started = None
        if inf.get("secs") is not None:
            started = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=inf["secs"])
        elif isinstance(rec.get("first_ts"), (int, float)) and rec["first_ts"] > 0:
            started = dt.datetime.fromtimestamp(float(rec["first_ts"]), dt.timezone.utc)
        frm, host, exe = seen.get((pid, cmd), ("", False, ""))
        bot = inf.get("bot")
        out.append({"pid": pid, "project": bot_label(*bot) if bot else (os.path.basename(cwd) or None), "cwd": shown or None,
                    "started_at": started.replace(microsecond=0).isoformat() if started else None,
                    "from": frm, "exe": exe, "host": host})
    return out


def running_row_text(r):
    """running_claude_view 的一行写成一句：“alpha（~/work/alpha）· VS Code 里开的 · pid 1234”。项目看不出来时写程序路径。"""
    what = r.get("project") or ""
    if r.get("cwd") and r["cwd"] != what:
        what += f"（{r['cwd']}）" if what else r["cwd"]
    return " · ".join(x for x in (what or r.get("exe") or "", r.get("from") or "", f"pid {r['pid']}") if x)


def running_block(procs=None):
    """“有 claude 在运行，所以这件事先不做”那句话的前半句：有几个、是哪几个；查不出来就说看不出来。"""
    procs = running_claude_processes() if procs is None else procs
    if isinstance(procs, ProcsUnknown):
        return "看不出有没有 claude 在运行（这次没查出进程）"
    rows = _quiet(running_claude_view, procs)[0] or [{"pid": pid} for pid, _ in procs]
    return (f"有 {len(procs)} 个 claude 在运行（" + "；".join(running_row_text(r) for r in rows[:3])
            + ("…" if len(rows) > 3 else "") + "）")


def env_purge_running(procs=None):
    """{"running": 几个 claude 开着（查不出来是 None）, "procs": 是哪几个（running_claude_view）}：
    “彻底清理”确认框里那一段；面板在等人退掉 claude 时隔几秒单独问一次（GET /api/env-purge?running=1）。"""
    procs = running_claude_processes() if procs is None else procs
    if isinstance(procs, ProcsUnknown):
        return {"running": None, "procs": None}
    return {"running": len(procs), "procs": running_claude_view(procs)}


QUIT_WAIT = 8  # 结束 claude 以后最多等几秒看它们退干净没有


def _kill_pid(pid, hard=False):
    """结束一个进程。Windows 上连它开的子进程一起强制结束（控制台程序收不到“请退出”）；别的系统先 SIGTERM，hard 时 SIGKILL。
    测试里整个换掉，不会真的去结束谁。"""
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15, **NO_WINDOW)
    else:
        os.kill(pid, signal.SIGKILL if hard else signal.SIGTERM)


def quit_claude_processes(wait=QUIT_WAIT):
    """结束还开着的 Claude Code（面板上“结束它们”，人点过确认）。现查一遍进程再动手，不用页面上那份可能过时的 pid；
    结束后等它们退干净（别的系统上等到一半还没退的改用 SIGKILL）。cam 自己所在的那个 claude 不动（它退了 cam 也跟着退）；
    cam 在某个 claude 里面跑（环境变量 CLAUDECODE）、进程的上下级又没查出来时认不出是哪个，抛 CamError，什么都不结束。
    返回 {"ended": 退掉了几个, "running", "procs"}，后两样是现在还开着的（同 env_purge_running：没退掉的、又被开起来的、没动的）。
    进程查不出来时抛 CamError，什么都不结束。"""
    procs = running_claude_processes()
    if isinstance(procs, ProcsUnknown):
        raise CamError("这次没查出有哪些进程在运行，什么都没结束。过几秒再试，或者自己把 claude 退掉")
    table = _quiet(process_parents)[0] or {}
    if not table and os.environ.get("CLAUDECODE"):  # cam 是从一个 claude 里面启动的，又认不出是哪个：一结束就可能把自己也带走
        raise CamError("这个面板是从一个 claude 里面启动的，这次又没查出是哪一个，所以什么都没结束。过几秒再试，或者自己把 claude 退掉")
    mine = set(process_ancestors(os.getpid(), table)) | {os.getpid()}
    targets = [pid for pid, _ in procs if pid not in mine]
    for pid in targets:
        _quiet(_kill_pid, pid)
    end = time.monotonic() + wait
    hard_at = None if IS_WIN else time.monotonic() + wait / 2
    left, alive = procs, set(targets)
    while targets:
        time.sleep(0.3)
        left = running_claude_processes()
        if not isinstance(left, ProcsUnknown):
            alive = {p for p, _ in left} & set(targets)
            if not alive:
                break
        now = time.monotonic()
        if hard_at is not None and now >= hard_at:  # 先于“到时限了”：电脑忙、这一圈睡过了头也照样补这一下
            hard_at = None
            for pid in alive:
                _quiet(_kill_pid, pid, True)
        if now >= end:
            break
    return {"ended": len(targets) - len(alive), **env_purge_running(left)}


def repair_oauth_account(store, data, acc):
    """当前登录已经是 acc，但 ~/.claude.json 里的 oauthAccount 不是它的（上次切换只完成了一半，
    或旧会话把凭据写回了）：用 acc 保存的 oauthAccount 改回来。返回是否改了。"""
    oa = read_oauth_account() or {}
    if oa and identity_agrees(acc, oa.get("accountUuid"), oa.get("emailAddress")):
        return False
    saved = store.load_secret(acc["id"]).get("oauthAccount")
    if not saved:
        return False
    write_oauth_account(saved)
    data.pop("live_mismatch", None)
    return True


SWITCH_RENEW_SECS = 300  # Claude Code 在 access token 过期前 5 分钟就自己续；切换前按同一个标准先替目标账号续好


def switch_pending_error(label, reason, sure=True):
    """目标账号更新的一份登录还暂存着、这次没核对成：保存的那份多半已经被它顶掉，切过去用不久，所以不切。

    sure=False：暂存的那份不一定是它的（见 pending_held_error）。
    """
    if reason.startswith("续登录失败"):
        return f"没有切换：“{label}”更新的一份登录还暂存着，切换前要先核对一下，但{reason}。当前登录没有动"
    head = (f"“{label}”更新的一份{PENDING_HELD}" if sure
            else f"“{label}”保存的那份登录被服务端拒绝了，不过还有一份{PENDING_HELD}，可能就是它更新的那份")
    return f"没有切换：{head}。{_pending_why(reason, switching=True)}。当前登录没有动，先不用重新登录"


def switch_renew_error(label, err):
    """切换前替目标账号续登录没成功时给用户看的话：说清楚没切、当前登录没动、怎么办。"""
    if "登录已失效" in str(err):
        return (f"没有切换：“{label}”保存的登录已失效（refresh token 被服务端拒绝），切过去 Claude Code 也用不了。"
                "当前登录没有动。用这个账号重新登录一次再切换：运行 cam login（或在 claude 里 /login 后运行 cam import）")
    return f"没有切换：“{label}”保存的登录过期了，切换前要先续一下，但{err}。当前登录没有动"


def _saved_login_rejected(store, target, ob):
    """target 保存的登录本地看还没过期，但有一份更新的登录暂存着没核对（暂存时猜的是别的账号）：问一下服务端还认不认它。

    旧会话把 target 换过的登录写回来、~/.claude.json 里留的却是别人的名字时就是这样：target 名下那份已经被顶掉，
    照着切过去，Claude Code 一续就被拒绝。只有服务端明确不认（401）才算；离线、限流都当它还好，不耽误切换。
    """
    p = store.load_secret(PENDING_ID)
    if not (p.get("claudeAiOauth") or {}).get("refreshToken") or p.get("candidate") == target["id"]:
        return False
    if _newer(store.load_secret(target["id"]).get("saved_at"), p.get("at")):
        return False
    return probe_token_owner(ob.get("accessToken") or "")[0] == 401


def _login_for_switch(store, data, target, force):
    """切换前拿到 target 能用的登录（oauth 块）；拿不到就抛 CamError，当前登录一个字都没动。调用方持有数据锁。

    暂存着的更新登录先核对、归档（adopt_pending_for）；保存的登录快过期了就用它自己的 refresh token 续上再切
    （它不是当前登录，没人跟它抢）。续不上就不切：refresh token 作废了的话，切过去 Claude Code 也用不了，
    还把能用的当前登录换掉了。
    """
    held = adopt_pending_for(store, data, target, force)
    if held:  # 保存的那份多半已经被暂存的顶掉：access token 就算还没过期，切过去也用不久
        raise CamError(switch_pending_error(target["label"], held))
    err = None
    for retry in (True, False):
        ob = store.load_secret(target["id"]).get("claudeAiOauth")
        if not ob or not ob.get("refreshToken"):
            raise CamError("该账号没有保存可用的凭据，请先用这个账号登录 Claude Code 后执行 cam import")
        if (ob.get("expiresAt") or 0) > (time.time() + SWITCH_RENEW_SECS) * 1000 and not (
                retry and _saved_login_rejected(store, target, ob)):
            return ob
        try:
            return renew_saved_login(store, target)
        except CamError as e:
            err = e
        if not (retry and "登录已失效" in str(err)):
            break
        # 被拒绝的也许只是旧的那份：还有登录暂存着没核对的话（当时猜的是别的账号），看看是不是 target 更新的登录
        held = adopt_pending_for(store, data, target, force, only_candidate=False)
        if held:
            raise CamError(switch_pending_error(target["label"], held, sure=False))
        if (store.load_secret(target["id"]).get("claudeAiOauth") or {}).get("refreshToken") == ob["refreshToken"]:
            break  # 没有暂存，或者暂存的是别人的：这个号的登录确实失效了
    if "登录已失效" in str(err):
        if (data.get("pending_switch") or {}).get("account") == target["id"]:
            data.pop("pending_switch", None)  # 等下去也切不过去，登记作废
        note_login_rejected(data, target, str(err))  # 账号状态改成“登录已失效”，记下这一刻的现场
    raise CamError(switch_renew_error(target["label"], err))


def switch_code_account(store, key, force=False):
    """切换 Claude Code 登录到 key 指的账号，返回 (账号, 备份目录, 是否真的切了)。

    force=True：用户已经确认“现在就切”（或者没有 claude 会话在跑），目标账号暂存的登录不用等会话退出就核对。
    """
    with store.lock():
        data = store.load()
        target = find_account(data, key)
        if target["kind"] != "claude_code":
            raise CamError("只有 Claude Code 账号需要切换；网页账号请用 cam open，API 账号无需切换")
        current = snapshot_live(store, data)  # 第 1、2 步：快照并回写
        if current and current["id"] == target["id"]:
            repair_oauth_account(store, data, target)
            data.pop("pending_switch", None)
            store.save(data)
            return target, None, False
        try:
            ob = _login_for_switch(store, data, target, force)  # 第 3 步
        except CamError:
            store.save(data)  # 快照可能刚导入了新账号、回写了当前账号的 token，先存下；等待中的切换也留着
            raise
        secret = store.load_secret(target["id"])
        backup = backup_live(store, f"before-{target['id']}")  # 第 4 步
        live, where = read_live_credentials()
        # 只换 claudeAiOauth：凭据里的其它内容（例如 mcpOAuth，MCP 服务器的登录）保持现在的样子，
        # 不拿目标账号当初保存的旧副本整个覆盖
        creds = dict(live) if isinstance(live, dict) else {}
        creds["claudeAiOauth"] = ob
        # 第 5 步：先写 ~/.claude.json 再写凭据，凭据写失败就把 oauthAccount 改回去。
        # 万一中途崩溃，凭据还是原来那个号的，再切一次就能完成；反过来的话会被当成“已经是当前账号”。
        prev_oa = read_oauth_account()
        write_oauth_account(secret.get("oauthAccount"))
        try:
            write_live_credentials(creds, where)
        except BaseException:
            try:
                write_oauth_account(prev_oa)
            except Exception:  # noqa: BLE001  回滚失败时保留原来的错误
                pass
            raise
        release_pending(store)  # 还暂存着的登录（别的账号的）从这时起不是当前登录了
        data.pop("live_mismatch", None)  # 凭据和 oauthAccount 现在是同一个账号的
        data.pop("live_unverified", None)  # 现在生效的登录是我们刚写的，当然认识
        data.pop("pending_switch", None)  # 这次切换优先于之前登记的等待切换
        data["active"]["claude_code"] = target["id"]  # 第 6 步
        target["last_switched_at"] = now_iso()
        data["switch_log"].append({"id": target["id"], "at": now_iso()})
        note_account_region(data, target["id"], cached_region_loc(data), data.get("region"))  # 给风险提示和诊断记一笔地区
        store.save(data)
        return target, backup, True


# --------------------------------------------------------------------------- 网络

# 默认证书一张都没加载到时，按顺序试这些（macOS 自带 /etc/ssl/cert.pem；后面是各 Linux 发行版和 Homebrew 的位置）
CA_FALLBACKS = ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                "/etc/ssl/ca-bundle.pem", "/opt/homebrew/etc/openssl@3/cert.pem", "/usr/local/etc/openssl@3/cert.pem",
                "/usr/local/etc/openssl/cert.pem")


def make_ssl_context():
    """返回 (SSLContext, 改用的证书文件或 None)。

    python.org 装的 Python（macOS 常见）默认不带根证书，所有 https 都会 CERTIFICATE_VERIFY_FAILED，
    要手动运行一次 Install Certificates.command。这里在默认证书一张都没加载到时，依次改用 SSL_CERT_FILE、
    certifi（装了的话）和系统自带的证书文件，开箱即用。证书照常校验，不会关掉校验。
    """
    import ssl  # noqa: PLC0415  用到才加载，见文件开头 import 处的说明
    ctx = ssl.create_default_context()
    if ctx.cert_store_stats().get("x509_ca"):
        return ctx, None
    paths = ssl.get_default_verify_paths()
    try:  # 按目录存放的证书要用到时才读进来，统计是 0 也可能是好的
        if paths.capath and os.path.isdir(paths.capath) and os.listdir(paths.capath):
            return ctx, None
    except OSError:
        pass
    cands = [os.environ.get("SSL_CERT_FILE")]
    try:
        import certifi  # noqa: PLC0415  不是必需的依赖
        cands.append(certifi.where())
    except ImportError:
        pass
    for f in cands + list(CA_FALLBACKS):
        if f and os.path.isfile(f):
            try:
                ctx.load_verify_locations(cafile=f)
                return ctx, f
            except (ssl.SSLError, OSError):
                continue
    return ctx, None


_SSL = None
_SSL_LOCK = threading.Lock()


def ssl_state():
    """(SSLContext, 改用的证书文件或 None)。第一次联网时才建：读进几百张根证书要十毫秒左右，不联网的命令用不着。
    几个线程同时第一次联网（各项检查是并行的）时只建一份。"""
    global _SSL
    if _SSL is None:
        with _SSL_LOCK:
            if _SSL is None:
                _SSL = make_ssl_context()
    return _SSL


def is_cert_error(msg):
    return "CERTIFICATE_VERIFY_FAILED" in (msg or "")


CERT_ADVICE = ("本机 Python 不认识 HTTPS 证书（python.org 版 Python 常见）。运行一次 "
               f'open "/Applications/Python {sys.version_info.major}.{sys.version_info.minor}/Install Certificates.command"'
               "，或设置环境变量 SSL_CERT_FILE 指向证书文件")


def http_json(method, url, headers=None, body=None, timeout=20):
    import http.client  # noqa: PLC0415  用到才加载，见文件开头 import 处的说明
    import urllib.request  # noqa: PLC0415
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_state()[0]) as r:
            txt = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(txt) if txt.strip() else {})
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        try:
            body = json.loads(txt)
        except json.JSONDecodeError:
            body = None
        if isinstance(body, dict):
            return e.code, body
        # 不是接口自己答的 JSON（代理、网关、验证页）：_not_json 让调用方分得清（见 _token_answer_dead）
        return e.code, {"error": {"message": txt[:200]}, "_not_json": True}
    except (urllib.error.URLError, socket.timeout, OSError, http.client.HTTPException, ValueError) as e:
        return 0, {"error": {"message": f"网络错误：{getattr(e, 'reason', e)}"}}


def err_msg(status, body):
    if isinstance(body, dict):
        e = body.get("error")
        if isinstance(e, dict) and e.get("message"):
            return f"HTTP {status}：{e['message']}"
        if isinstance(e, str):
            return f"HTTP {status}：{e}"
    return f"HTTP {status}"


def oauth_headers(token):
    return {"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20",
            "anthropic-version": "2023-06-01"}


OAUTH_REQUEST_ERRORS = ("invalid_client", "unauthorized_client", "unsupported_grant_type", "invalid_scope")


def _token_answer_dead(st, body):
    """token 接口这次的回答是不是在说“这个 refresh token 不能用了”。规则和 Rust 版 usage::token_answer_dead 一致。

    只认它自己答的 400 / 401（JSON）。代理、网关、验证页回的 400 / 401 不是它答的；报的是请求本身不对
    （client_id、grant_type、scope）也和这个账号的登录无关。这两种都不能说“登录已失效”，否则好好的账号被标成异常。
    """
    if st not in (400, 401) or not isinstance(body, dict) or body.get("_not_json"):
        return False
    e = body.get("error")
    if isinstance(e, dict):
        e = f"{e.get('type') or ''} {e.get('message') or ''}"
    return not any(c in str(e or "") for c in OAUTH_REQUEST_ERRORS)


def refresh_oauth(refresh_token):
    last = None
    for url in TOKEN_URLS:
        # 在数据锁里调用，超时设短一些，别让其它操作等太久
        st, body = http_json("POST", url, timeout=8, body={
            "grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": OAUTH_CLIENT_ID})
        if st == 200 and isinstance(body, dict) and body.get("access_token"):
            return body
        last = err_msg(st, body)
        if _token_answer_dead(st, body):  # refresh token 本身无效，换地址也没用
            raise CamError(f"登录已失效（{last}），需要用这个账号重新登录 Claude Code 后 cam import")
    raise CamError(f"续登录失败（{last}），稍后再试")


def _usable_token(store, data, acc):
    """不联网能拿到的 access token：当前账号读 Claude Code 正在用的；其它账号读保存的、且没过期的。"""
    if data["active"].get("claude_code") == acc["id"]:
        creds, _ = read_live_credentials()
        ob = oauth_block(creds)
        if not (ob.get("accessToken") and identify_code_account(data, read_oauth_account(), creds) is acc):
            ob = dict(store.load_secret(acc["id"]).get("claudeAiOauth") or {})
            if not ob.get("accessToken"):
                raise CamError("没有保存凭据")
        if not access_token_fresh(ob):  # 当前账号从不在这里刷新，交给 Claude Code；过期了就等它下次运行自己续，不白跑一趟拿 401
            raise CamError("当前登录的 access token 过期了，等 Claude Code 自己续")
        return ob["accessToken"], ob
    ob = dict(store.load_secret(acc["id"]).get("claudeAiOauth") or {})
    if not ob.get("accessToken"):
        raise CamError("没有保存凭据")
    if (ob.get("expiresAt") or 0) > (time.time() + 120) * 1000:
        return ob["accessToken"], ob
    return None


def ensure_fresh_token(store, acc_id, allow_refresh=True, rejected=None):
    """返回 (access token, oauth 块)。

    当前生效账号只读不刷新，由 Claude Code 自己刷新。其它账号的 token 过期时，在数据锁里重新确认
    “它仍然不是当前账号”后再换新，和切换操作互斥：不会出现刚切过去、Claude Code 和这里拿着同一个
    refresh token 各刷一次、把账号弄成需要重新登录的情况。
    allow_refresh=False 时（后台定时任务）不换 token，只用还没过期的。
    rejected：服务端刚对这个 access token 答了 401（本地看还没过期）。不是当前登录的话当它过期了，续一次。

    换之前先看暂存的登录（adopt_pending_for）：这个号更新的一份登录可能还暂存着（Claude Code 换过 token，
    当时核对不了）。它保存的那份 refresh token 这时已经被顶掉，拿去续会被拒绝，账号就被错标成“登录已失效”，
    而切换到它（那时会核对暂存）又是好的。所以核对成了就用暂存的那份；核对不成就不续，报 pending_login。
    """
    def usable(data, acc):
        got = _usable_token(store, data, acc)
        if got and rejected and got[0] == rejected and data["active"].get("claude_code") != acc["id"]:
            return None
        return got

    def saved_rt(acc):
        return (store.load_secret(acc["id"]).get("claudeAiOauth") or {}).get("refreshToken")

    data = store.load()
    acc = next((a for a in data["accounts"] if a["id"] == acc_id), None)
    if acc is None:
        raise CamError("账号已被删除")
    got = usable(data, acc)
    if got:
        return got
    if not allow_refresh:
        raise CamError("登录已过期。后台不会替它续登录（避免和 Claude Code 抢 refresh token），"
                       "手动刷新一次或切换到这个账号即可")
    with store.lock():
        data = store.load()
        acc = next((a for a in data["accounts"] if a["id"] == acc_id), None)
        if acc is None:
            raise CamError("账号已被删除")
        got = usable(data, acc)  # 等锁期间可能已切成当前账号，或已被别的进程刷新
        if got:
            return got
        held = adopt_pending_for(store, data, acc)
        store.save(data)
        if held:
            raise CamError(pending_held_error(held))
        for retry in (True, False):
            got = usable(data, acc)
            if got:
                return got
            before = saved_rt(acc)
            try:
                ob = renew_saved_login(store, acc)
                break
            except CamError as e:
                if not (retry and "登录已失效" in str(e)):
                    raise
                # 被拒绝的也许只是旧的那份：还有登录暂存着没核对的话（当时猜的是别的账号），看看是不是这个号更新的登录
                held = adopt_pending_for(store, data, acc, only_candidate=False)
                store.save(data)
                if held:
                    raise CamError(pending_held_error(held, sure=False)) from None
                if saved_rt(acc) == before:
                    raise  # 没有暂存，或者暂存的是别人的：这个号的登录确实失效了
        store.save(data)
        return ob["accessToken"], ob


def renew_saved_login(store, acc):
    """用 acc 自己保存的 refresh token 换一个新的 access token，存回它名下，返回新的 oauth 块。

    调用方持有数据锁，并且已经确认 acc 不是当前生效的登录（没有 Claude Code 跟它抢这个 refresh token），
    还要负责保存 data（acc 的 token_fp 改了）。refresh token 已作废或连不上时抛 CamError（见 refresh_oauth）。
    """
    secret = store.load_secret(acc["id"])
    ob = dict(secret.get("claudeAiOauth") or {})
    if not ob.get("refreshToken"):
        raise CamError("登录已过期且没有 refresh token")
    tok = refresh_oauth(ob["refreshToken"])
    ob["accessToken"] = tok["access_token"]
    if tok.get("refresh_token"):
        ob["refreshToken"] = tok["refresh_token"]
    ob["expiresAt"] = int((time.time() + int(tok.get("expires_in") or 28800)) * 1000)
    set_renewed_login_expiry(ob, tok)
    secret["claudeAiOauth"] = ob
    if isinstance(secret.get("raw"), dict):
        secret["raw"]["claudeAiOauth"] = ob
    secret["saved_at"] = now_iso()
    store.save_secret(acc["id"], secret)
    acc["token_fp"] = token_fp(ob["refreshToken"])
    return ob


def pick_window(body, key):
    w = body.get(key)
    if not isinstance(w, dict):
        return None
    u = w.get("utilization")
    if u is None:
        return None
    return {"utilization": float(u), "resets_at": w.get("resets_at")}


def scoped_windows(body):
    """单独计算的周额度，例如“7 天 · Fable”。接口在 limits 里按模型（或产品）给出。"""
    out = []
    for lim in body.get("limits") or []:
        if not isinstance(lim, dict) or lim.get("kind") != "weekly_scoped":
            continue
        scope = lim.get("scope") or {}
        name = ((scope.get("model") or {}).get("display_name") or (scope.get("surface") or {}).get("display_name"))
        pct = lim.get("percent")
        if not name or isinstance(pct, bool) or not isinstance(pct, (int, float)):
            continue
        out.append({"name": str(name), "utilization": float(pct), "resets_at": lim.get("resets_at")})
    return out


def week_breakdown(body):
    """7 天额度花在了哪里：Claude Code / 网页聊天 / Cowork…，只留占比大于 0 的。"""
    b = body.get("seven_day_breakdown")
    out = []
    for r in (b.get("rows") if isinstance(b, dict) else None) or []:
        pct = r.get("percent") if isinstance(r, dict) else None
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) or pct <= 0:
            continue
        out.append({"key": r.get("key"), "name": r.get("display_name") or r.get("key"), "percent": float(pct)})
    return out


def parse_usage_body(body, source):
    """把 /api/oauth/usage（或 claude.ai 的 usage）响应整理成存下来的格式。"""
    usage = {"source": source}
    for k in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"):
        usage[k] = pick_window(body, k)
    models = scoped_windows(body)
    if models:
        usage["models"] = models
        # 新接口里 Opus / Sonnet 的周额度也在 limits 里，别显示两遍
        names = {m["name"].lower() for m in models}
        for k, n in (("seven_day_opus", "opus"), ("seven_day_sonnet", "sonnet")):
            if n in names:
                usage[k] = None
    parts = week_breakdown(body)
    if parts:
        usage["breakdown"] = parts
    extra = body.get("extra_usage")
    if isinstance(extra, dict) and extra.get("is_enabled"):
        usage["extra_usage"] = {k: extra.get(k) for k in ("monthly_limit", "used_credits", "utilization")}
    return usage


# 按 API 标价折算的价格（美元 / 百万 token）：输入、输出、缓存读取。缓存写入是输入价的 1.25 倍（5 分钟）
# 或 2 倍（1 小时）。订阅账号不按这个收费，这里只用来比较用量大小、推算额度窗口。按前缀匹配，长的在前。
PRICES = (
    ("fable-5-1", 10, 50, 0.25), ("mythos-5-1", 10, 50, 0.25), ("fable-5", 10, 50, 1.0), ("mythos-5", 10, 50, 1.0),
    ("opus-5-5", 4, 20, 0.20), ("opus-5", 5, 25, 0.50), ("opus-4-8", 5, 25, 0.50), ("opus-4-7", 5, 25, 0.50),
    ("opus-4-6", 5, 25, 0.50), ("opus-4-5", 5, 25, 0.50), ("opus-4", 15, 75, 1.50),
    ("sonnet-5", 2, 10, 0.20), ("sonnet-4", 3, 15, 0.30), ("haiku-5-5", 0.10, 0.50, 0.01), ("haiku-4-5", 1, 5, 0.10),
)


def message_cost(model, u):
    """一条消息按 API 价折算多少美元；不认识的模型返回 None。"""
    m = (model or "").lower()
    i = m.find("claude-")
    m = m[i + 7:] if i >= 0 else m
    rate = next((r for r in PRICES if m.startswith(r[0])), None)
    if not rate:
        return None
    n = lambda k: int(u.get(k) or 0)
    cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else None
    if cc:
        w5, w1 = int(cc.get("ephemeral_5m_input_tokens") or 0), int(cc.get("ephemeral_1h_input_tokens") or 0)
    else:
        w5, w1 = n("cache_creation_input_tokens"), 0
    inp, out, cr = rate[1], rate[2], rate[3]
    # Haiku 5.5 的提示超过 10 万 token 时整条按 5 倍价
    if rate[0] == "haiku-5-5" and n("input_tokens") + n("cache_read_input_tokens") + w5 + w1 > 100_000:
        inp, out, cr = inp * 5, out * 5, cr * 5
    return (n("input_tokens") * inp + n("output_tokens") * out + n("cache_read_input_tokens") * cr
            + w5 * inp * 1.25 + w1 * inp * 2) / 1e6


USAGE_TIMEOUT = 12  # 秒：读账号资料、读用量各最多等多久（只读的小请求；续登录那一步不用这个数，照旧等足 20 秒）
USAGE_GIVE_UP = 5   # 秒：读资料等了这么久还没连上，就不接着读用量了


def fetch_code_usage(store, acc, allow_refresh=True, light=False):
    """light=True（两次定时刷新之间的补查，见 usage_quick_due）：只问用量这一个接口，不问账号资料；
    这份登录是谁的，定时那一轮刚核对过。"""
    token, ob = ensure_fresh_token(store, acc["id"], allow_refresh)
    if light:
        st, body = http_json("GET", f"{API_BASE}/api/oauth/usage", headers=oauth_headers(token), timeout=USAGE_TIMEOUT)
        if st != 200:
            raise CamError(err_msg(st, body))
        return parse_usage_body(body, "oauth")
    # 先拿账号资料：既用来补邮箱、套餐，也用来核对这份凭据是不是这个账号的
    t0 = time.monotonic()
    st2, prof = http_json("GET", f"{API_BASE}/api/oauth/profile", headers=oauth_headers(token), timeout=USAGE_TIMEOUT)
    if st2 == 0 and time.monotonic() - t0 >= USAGE_GIVE_UP:
        # 等了好几秒都没连上（断网、代理节点挂了）：接着读用量也是白等同样久。一下就失败的（连接被重置）才接着试
        raise CamError(err_msg(st2, prof))
    if st2 == 401 and allow_refresh and not (isinstance(prof, dict) and prof.get("_not_json")):
        # 本地看还没过期，服务端却不认：这份登录在别处被续过（旧的 access token 跟着作废），或者本机的钟慢了。
        # 不是当前登录的话续一次再试；当前登录原样返回，留给 Claude Code 自己续
        again, ob = ensure_fresh_token(store, acc["id"], True, rejected=token)
        if again != token:
            token = again
            st2, prof = http_json("GET", f"{API_BASE}/api/oauth/profile", headers=oauth_headers(token), timeout=USAGE_TIMEOUT)
    if st2 == 200 and isinstance(prof, dict):
        a = prof.get("account") or {}
        if not identity_agrees(acc, a.get("uuid"), a.get("email")):
            raise CamError(f"这个账号保存的登录实际属于 {a.get('email') or a.get('uuid')}，"
                           "可能被旧的 claude 会话覆盖了。请用这个账号重新登录 Claude Code 后 cam import")
    st, body = http_json("GET", f"{API_BASE}/api/oauth/usage", headers=oauth_headers(token), timeout=USAGE_TIMEOUT)
    if st != 200:
        raise CamError(err_msg(st, body))
    usage = parse_usage_body(body, "oauth")
    # 账号资料（邮箱、套餐），失败不影响用量
    if st2 == 200 and isinstance(prof, dict):
        a = prof.get("account") or {}
        o = prof.get("organization") or {}
        if a.get("uuid") and not acc.get("account_uuid"):
            acc["account_uuid"] = a["uuid"]
        if a.get("email"):
            acc["email"] = a["email"]
        if o.get("name"):
            acc["org_name"] = o["name"]
        plan = None
        if a.get("has_claude_max"):
            plan = "max"
        elif a.get("has_claude_pro"):
            plan = "pro"
        elif o.get("organization_type") in ("claude_team", "claude_enterprise"):
            plan = o["organization_type"].replace("claude_", "")
        if plan:
            acc["plan"] = plan
        if o.get("rate_limit_tier"):
            acc["rate_limit_tier"] = o["rate_limit_tier"]
        for k in ("subscription_status", "subscription_expires_at", "billing_type"):
            if o.get(k):
                acc.setdefault("auto", {})[k] = o[k]
    elif ob.get("subscriptionType") and not acc.get("plan"):
        acc["plan"] = ob["subscriptionType"]
    return usage


# 浏览器样式的请求头：带上这些后 claude.ai 更不容易把请求当成机器人。
# 这仍然是用用户自己的登录态做只读查询，不绕过任何验证。
WEB_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")


def web_get(path, sk, timeout=20):
    """向 claude.ai 发起只读请求。返回 (状态码, 解析后的 JSON 或 None, 原始文本)。"""
    import http.client  # noqa: PLC0415  用到才加载，见文件开头 import 处的说明
    import urllib.request  # noqa: PLC0415
    url = f"{CLAUDE_WEB_BASE}{path}"
    h = {
        "User-Agent": WEB_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": f"{CLAUDE_WEB_BASE}/",
        "Origin": CLAUDE_WEB_BASE,
        "Cookie": f"sessionKey={sk}",
    }
    req = urllib.request.Request(url, headers=h, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_state()[0]) as r:
            raw = r.read().decode("utf-8", "replace")
            code = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        code = e.code
    except (urllib.error.URLError, socket.timeout, OSError, http.client.HTTPException, ValueError) as e:
        return 0, None, f"网络错误：{getattr(e, 'reason', e)}"
    try:
        return code, json.loads(raw), raw
    except json.JSONDecodeError:
        return code, None, raw


def is_cloudflare(raw):
    low = (raw or "").lower()
    return any(s in low for s in ("just a moment", "cf-chl", "cloudflare", "challenge-platform", "/cdn-cgi/"))


def web_error(code, body, raw):
    """把 claude.ai 的失败翻译成一句人话。"""
    if is_cloudflare(raw):
        return "claude.ai 返回了人机验证页（通常是网络被公司管控拦截，和账号无关）。可换个网络，或只手动记录到期日。"
    if code in (401, 403):
        return "sessionKey 已过期或无效，请在浏览器里重新复制一次（见 cam set -h）。"
    if code == 0:
        return (body or {}).get("message") if isinstance(body, dict) else str(raw)
    return err_msg(code, body or {"error": {"message": (raw or "")[:120]}})


def plan_from_caps(caps):
    for p in ("claude_max", "claude_pro", "claude_team", "claude_enterprise"):
        if p in (caps or []):
            return p.replace("claude_", "")
    return None


def fetch_web_usage(store, acc):
    sk = store.load_secret(acc["id"]).get("session_key")
    if not sk:
        raise CamError("未填写 sessionKey。在浏览器登录 claude.ai 后复制 sessionKey，运行 "
                       f"cam set {acc['id']} --session-key <值>；或只手动记录到期日。")
    code, orgs, raw = web_get("/api/organizations", sk)
    if code != 200 or not isinstance(orgs, list) or not orgs:
        raise CamError(web_error(code, orgs, raw))
    # 优先选个人订阅那个组织（有 claude_pro / claude_max 能力的）
    org = next((o for o in orgs if plan_from_caps(o.get("capabilities"))), orgs[0])
    if org.get("name"):
        acc["org_name"] = org["name"]
    plan = plan_from_caps(org.get("capabilities"))
    if plan:
        acc["plan"] = plan
    if org.get("rate_limit_tier"):
        acc["rate_limit_tier"] = org["rate_limit_tier"]

    # 账号邮箱，失败不影响用量
    code_a, acct, _ = web_get("/api/account", sk)
    if code_a == 200 and isinstance(acct, dict):
        email = acct.get("email_address") or (acct.get("account") or {}).get("email_address")
        if email:
            acc["email"] = email

    code, body, raw = web_get(f"/api/organizations/{org['uuid']}/usage", sk)
    if code != 200 or not isinstance(body, dict):
        raise CamError(web_error(code, body, raw))
    return parse_usage_body(body, "claude.ai")


def month_start_utc():
    n = dt.datetime.now(dt.timezone.utc)
    return n.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def fetch_api_usage(store, acc):
    sec = store.load_secret(acc["id"])
    usage = {"source": "api"}
    key = sec.get("api_key")
    if key:
        st, body = http_json("GET", f"{API_BASE}/v1/models?limit=1",
                             headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
        usage["key_valid"] = st == 200
        if st != 200:
            usage["key_error"] = err_msg(st, body)
    admin = sec.get("admin_key")
    if admin:
        h = {"x-api-key": admin, "anthropic-version": "2023-06-01"}
        start = month_start_utc().strftime("%Y-%m-%dT%H:%M:%SZ")
        total = 0.0
        page = None
        for _ in range(20):
            q = {"starting_at": start, "limit": 31}
            if page:
                q["page"] = page
            st, body = http_json("GET", f"{API_BASE}/v1/organizations/cost_report?" + urllib.parse.urlencode(q),
                                 headers=h)
            if st != 200:
                raise CamError(err_msg(st, body))
            for bucket in body.get("data", []):
                for r in bucket.get("results", []):
                    try:
                        total += float(r.get("amount") or 0)  # 单位：美分
                    except (TypeError, ValueError):
                        pass
            if not body.get("has_more"):
                break
            page = body.get("next_page")
        usage["cost_month_usd"] = round(total / 100.0, 2)
    if not key and not admin:
        raise CamError("没有填写 API Key")
    return usage


_DESKTOP_CACHE_LIMIT = 64 * 1024
_DESKTOP_USAGE_LIMIT = 4 * 1024 * 1024
_DESKTOP_USAGE_URL = re.compile(r"(?:1/0/)?https://claude\.ai/api/organizations/"
                              r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
                              r"/usage")
_DESKTOP_HISTORY_KEYS = {"fh": "five_hour", "sd": "seven_day", "so": "seven_day_opus", "sn": "seven_day_sonnet",
                         "oa": "seven_day_oauth_apps", "cw": "seven_day_cowork", "om": "seven_day_omelette",
                         "op": "omelette_promotional"}
_DESKTOP_WINDOWS = tuple(_DESKTOP_HISTORY_KEYS.values())


def _desktop_usage_result(source, status, notice, **fields):
    return {"source": source, "cache_status": status, "notice": notice, "checked_at": now_iso(),
            "fetched_at": None, "cache_org_uuid": None, "cache_stale": status != "ok",
            **{key: None for key in _DESKTOP_WINDOWS}, **fields}


def _desktop_percent(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= 100 and math.isfinite(value))


def _desktop_uuid(value):
    return (value.lower() if isinstance(value, str) and
            re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value) else None)


def _desktop_decode_usage(payload):
    if payload.startswith(b"\x28\xb5\x2f\xfd"):
        try:
            try:
                from compression import zstd
            except ImportError:
                import zstandard
                with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(payload), read_across_frames=False) as reader:
                    payload = reader.read(_DESKTOP_USAGE_LIMIT + 1)
            else:
                decoder = zstd.ZstdDecompressor()
                payload = decoder.decompress(payload, max_length=_DESKTOP_USAGE_LIMIT + 1)
                if not decoder.eof:
                    raise ValueError("zstd 响应不完整或超过读取上限")
        except ImportError as e:
            raise CamError("unsupported_compression") from e
    if len(payload) > _DESKTOP_USAGE_LIMIT:
        raise ValueError("桌面版用量缓存超过读取上限")
    raw = payload.decode("utf-8", "replace").lstrip()
    # Chromium 在 body 后附加二进制 EOF 和元数据；只解析第一个 JSON 对象。
    parsed, _ = json.JSONDecoder().raw_decode(raw)
    if not isinstance(parsed, dict) or not any(key in parsed for key in _DESKTOP_WINDOWS):
        raise ValueError("不是额度响应")
    return parsed


def _desktop_cached_usage(directory, org_hint):
    now = dt.datetime.now(dt.timezone.utc)
    entries = []
    unsupported = False
    cache = os.path.join(directory, "Cache", "Cache_Data")
    for path in glob.glob(os.path.join(cache, "*_0")):
        try:
            with open(path, "rb") as f:
                blob = f.read(_DESKTOP_CACHE_LIMIT + 1)
            if len(blob) > _DESKTOP_CACHE_LIMIT or len(blob) < 24:
                continue
            if blob[:8] != bytes.fromhex("305c72a71b6dfbfc"):
                continue
            key_len = struct.unpack_from("<I", blob, 12)[0]
            if not key_len or key_len > 8192 or key_len >= len(blob) - 24:
                continue
            key = blob[24:24 + key_len].decode("utf-8", "strict")
            match = _DESKTOP_USAGE_URL.fullmatch(key)
            if not match:
                continue
            org = match.group(1).lower()
            if org_hint and org != org_hint:
                continue
            sampled = dt.datetime.fromtimestamp(os.path.getmtime(path), dt.timezone.utc)
            if sampled.timestamp() <= 0 or sampled > now + dt.timedelta(minutes=5):
                continue
            try:
                body = _desktop_decode_usage(blob[24 + key_len:])
            except CamError as e:
                unsupported = unsupported or str(e) == "unsupported_compression"
                continue
            if not any(isinstance(body.get(k), dict) and _desktop_percent(body[k].get("utilization")) and
                       (body[k].get("resets_at") is None or parse_iso(body[k].get("resets_at"))) for k in _DESKTOP_WINDOWS):
                continue
            entries.append((sampled, org, body))
        except (OSError, UnicodeError, ValueError, OverflowError, struct.error):
            continue
        except Exception:
            # 损坏的单个 Chromium cache entry 不应中断其它条目或其它账号。
            continue
    if not entries:
        return _desktop_usage_result("desktop_cache", "unsupported_compression" if unsupported else "missing",
                                     "未能解压桌面版用量缓存，请安装 scripts/requirements-desktop.txt。" if unsupported else
                                     "还没有桌面版额度缓存，请打开对应账号的 Claude，在设置中查看用量后刷新。")
    if len({org for _, org, _ in entries}) > 1 and not org_hint:
        return _desktop_usage_result("desktop_cache", "ambiguous", "发现多个组织的额度缓存，无法确认当前组织；请在 Claude 中查看目标组织的用量。")
    sampled, org, body = max(entries, key=lambda row: row[0])
    windows = {}
    for key in _DESKTOP_WINDOWS:
        window = body.get(key)
        if not isinstance(window, dict) or not _desktop_percent(window.get("utilization")):
            windows[key] = None
            continue
        resets = parse_iso(window.get("resets_at"))
        without_reset = (window.get("resets_at") is None and
                         (now - sampled).total_seconds() < (5 * 3600 if key == "five_hour" else 7 * 86400))
        windows[key] = ({"utilization": window["utilization"], "resets_at": window.get("resets_at")}
                        if (resets and resets > now) or without_reset else None)
    available = any(windows.values())
    return _desktop_usage_result("desktop_cache", "ok" if available else "expired",
                                 "来自 Claude 桌面版的本地额度缓存；在客户端查看用量后可更新。" if available else
                                 "桌面版额度缓存已过重置时间，请在 Claude 设置中查看用量后刷新。",
                                 fetched_at=sampled.isoformat(), cache_org_uuid=org,
                                 cache_stale=(now - sampled).total_seconds() > 1800, **windows)


def _desktop_history_usage(directory, org_hint):
    path = os.path.join(directory, "plan-usage-history.json")
    try:
        with open(path, "rb") as f:
            raw = f.read(_DESKTOP_USAGE_LIMIT + 1)
        if len(raw) > _DESKTOP_USAGE_LIMIT:
            return None
        history = json.loads(raw)
        version = history.get("version")
        if isinstance(version, bool) or version not in (1, 2) or not isinstance(history.get("samples"), list):
            return None
    except (OSError, UnicodeError, ValueError, AttributeError):
        return None
    now = dt.datetime.now(dt.timezone.utc)
    samples = []
    for sample in history["samples"]:
        if not isinstance(sample, dict):
            continue
        timestamp = sample.get("t")
        if (not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool)
                or not 0 < timestamp <= (now.timestamp() + 300) * 1000 or not math.isfinite(timestamp)):
            continue
        try:
            sampled = dt.datetime.fromtimestamp(timestamp / 1000, dt.timezone.utc)
        except (ValueError, OverflowError, OSError):
            continue
        if timestamp <= 0 or sampled > now + dt.timedelta(minutes=5):
            continue
        raw_org = sample.get("org") if version == 2 else None
        org = _desktop_uuid(raw_org)
        if raw_org is not None and org is None:
            continue
        if org_hint and org != org_hint:
            continue
        values = sample.get("u") if version == 2 else sample
        if not isinstance(values, dict):
            continue
        windows = {}
        for short, key in _DESKTOP_HISTORY_KEYS.items():
            age_limit = 5 * 3600 if short == "fh" else 7 * 86400
            value = values.get(short)
            windows[key] = ({"utilization": value, "resets_at": None}
                            if _desktop_percent(value) and (now - sampled).total_seconds() < age_limit else None)
        if any(_desktop_percent(values.get(short)) for short in _DESKTOP_HISTORY_KEYS):
            samples.append((sampled, org, windows))
    if not samples:
        return None
    if len({org for _, org, _ in samples if org}) > 1 and not org_hint:
        return _desktop_usage_result("desktop_history", "ambiguous", "用量历史包含多个组织，无法确认当前组织；请打开 Claude 查看用量。")
    sampled, org, windows = max(samples, key=lambda row: row[0])
    available = any(windows.values())
    return _desktop_usage_result("desktop_history", "ok" if available else "expired",
                                 "来自 Claude 桌面版的历史采样，未提供重置时间；请以客户端当前用量为准。" if available else
                                 "本地额度历史已过期，请在 Claude 设置中查看用量后刷新。",
                                 fetched_at=sampled.isoformat(), cache_org_uuid=org,
                                 cache_stale=(now - sampled).total_seconds() > 1800, **windows)


def fetch_desktop_usage(store, acc):
    directory = desktop_profile_dir(store, acc)
    try:
        config = read_json(os.path.join(directory, "config.json"), {}) or {}
    except (CamError, OSError, UnicodeError):
        return _desktop_usage_result("desktop_cache", "missing", "桌面配置暂时无法读取，请打开 Claude 确认登录后刷新。")
    if not isinstance(config, dict):
        return _desktop_usage_result("desktop_cache", "missing", "桌面配置格式无法识别，请打开 Claude 确认登录后刷新。")
    actual = config.get("lastKnownAccountUuid") if isinstance(config, dict) else None
    expected = acc.get("desktop_account_uuid")
    if expected and actual and actual != expected:
        return _desktop_usage_result("desktop_cache", "missing", "这个桌面配置已登录为另一个账号，未读取旧额度缓存；请确认账号对应关系。")
    if actual and isinstance(actual, str):
        acc["desktop_account_uuid"] = actual
    # lastActiveOrg 是加密 Cookie，不猜不存在的 config org 字段。
    org_hint = _desktop_uuid(acc.get("org_uuid"))
    cached = _desktop_cached_usage(directory, org_hint)
    if cached["cache_status"] == "ambiguous":
        return cached
    history = _desktop_history_usage(directory, org_hint)
    if history and history["cache_status"] == "ambiguous":
        return history
    if (not org_hint and history and cached.get("cache_org_uuid") and history.get("cache_org_uuid") and
            cached["cache_org_uuid"] != history["cache_org_uuid"]):
        return _desktop_usage_result("desktop_cache", "ambiguous", "本地缓存和历史记录属于不同组织，无法确认当前组织；请在 Claude 中确认目标组织。")
    if cached["cache_status"] in ("ok", "expired"):
        # 已过重置时间的较新响应不能被旧历史重新显示为可用额度。
        if (history and history["cache_status"] in ("ok", "expired") and
                parse_iso(history.get("fetched_at")) > parse_iso(cached.get("fetched_at"))):
            return history
        return cached
    return history or cached


def _desktop_usage_view(usage):
    """只过滤对外显示，保留存档的原采样时间；跨过重置时间后不能继续展示旧百分比。"""
    shown = dict(usage)
    now = dt.datetime.now(dt.timezone.utc)
    sampled = parse_iso(usage.get("fetched_at"))
    age = (now - sampled).total_seconds() if sampled else float("inf")
    shown["cache_stale"] = age > 1800
    had_windows = any(usage.get(k) for k in _DESKTOP_WINDOWS)
    for key in _DESKTOP_WINDOWS:
        window = usage.get(key)
        if not isinstance(window, dict) or not _desktop_percent(window.get("utilization")):
            shown[key] = None
            continue
        resets = parse_iso(window.get("resets_at"))
        lifetime = 5 * 3600 if key == "five_hour" else 7 * 86400
        valid = resets > now if resets else window.get("resets_at") is None and age < lifetime
        shown[key] = window if valid else None
    if had_windows and not any(shown.get(k) for k in _DESKTOP_WINDOWS):
        shown["cache_status"] = "expired"
        shown["notice"] = "本地额度快照已过期，请在 Claude 设置中查看用量后刷新。"
    return shown


def refresh_usage(store, only_id=None, allow_token_refresh=True, quick=False):
    """拉取用量。网络请求在锁外进行，最后合并写回；只有换 token 那一步在锁内（见 ensure_fresh_token）。

    后台定时任务传 allow_token_refresh=False：不常用的账号 token 过期后就不再替它续，
    少一些和 Claude Code 抢 refresh token 的机会，也少一些多账号同时在线的请求。
    quick=True（两次定时刷新之间给当前账号补查，见 refresh_current_usage）：Claude Code 号只问用量一个接口；
    没查到的什么都不记（数字、错误都还是上一次的，账号有没有问题留给定时那一轮说）；不记节奏线的采样点
    （一分钟一个点的话，一个号留的 SAMPLES_MAX 个点撑不到 7 天）。
    """
    with store.lock():
        data = store.load()
        # 顺手把 Claude Code 刚刷新过的 token 回写；新登录的账号自动导入
        snapshot_live(store, data)
        store.save(data)
    targets = [a for a in data["accounts"] if only_id in (None, a["id"])]
    results = {}

    def work(acc):
        try:
            if acc["kind"] == "claude_code":
                u = fetch_code_usage(store, acc, allow_token_refresh, light=quick)
            elif acc["kind"] == "claude_web":
                u = fetch_web_usage(store, acc)
            elif acc["kind"] == "claude_desktop":
                u = fetch_desktop_usage(store, acc)
            else:
                u = fetch_api_usage(store, acc)
            u["error"] = None
        except CamError as e:
            u = dict(acc.get("usage") or {})
            u["error"] = str(e)
        except Exception as e:  # 不让单个账号拖垮整体
            u = dict(acc.get("usage") or {})
            u["error"] = f"{type(e).__name__}: {e}"
        if quick and u["error"]:
            return
        if acc["kind"] != "claude_desktop":  # 桌面版的两个时间由 fetch_desktop_usage 自己记，意思一样
            u["checked_at"] = now_iso()  # 什么时候查的
            if not u["error"]:
                u["fetched_at"] = u["checked_at"]  # 这些数字是什么时候的：没取到就还是上次那份的时间，不把旧数字说成刚更新的
        meta = {k: acc.get(k) for k in ("email", "plan", "org_name", "rate_limit_tier", "auto", "account_uuid", "desktop_account_uuid")
                if acc.get(k)}
        results[acc["id"]] = (u, meta)

    threads = [threading.Thread(target=work, args=(a,)) for a in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # 本机记录里每个 Claude Code 号当前窗口用了多少，和刚拉到的百分比对照着看
    fetched = {aid: u for aid, (u, _) in results.items()
               if not u.get("error") and next((a["kind"] for a in targets if a["id"] == aid), None) == "claude_code"}
    try:
        local = local_window_usage(data, fetched)
    except Exception:  # 统计失败不影响用量本身
        local = {}
    for aid, u in fetched.items():
        u["local"] = local.get(aid)
    with store.lock():
        fresh = store.load()
        for a in fresh["accounts"]:
            if a.get("kind") == "claude_desktop" and (a.get("usage") or {}).get("source") not in ("desktop_cache", "desktop_history"):
                # 旧版本误把桌面账号交给 API 用量读取器；桌面登录目录不提供此接口。
                a["usage"] = None
            if a["id"] in results:
                u, meta = results[a["id"]]
                keep_login_invalid(a, u)
                note_incident(fresh, a, u)
                a["usage"] = u
                a.update(meta)
                note_usage_day(a)
        roll_renewals(fresh)
        store.save(fresh)
        if quick:
            return fresh
        try:  # 7 天额度的节奏线要用的采样点；记不下来不影响用量本身
            save_usage_samples(store, note_usage_samples(load_usage_samples(store), fresh["accounts"], time.time()))
        except Exception:  # noqa: BLE001
            pass
        return fresh


SAMPLES_FILE = "usage-samples.json"  # 每次刷新记下的用量点，画 7 天额度的节奏线、算“按现在的速度什么时候用完”
SAMPLES_KEEP_SECS = 8 * 86400  # 只留最近 8 天（比一个 7 天窗口多一天）
SAMPLES_MAX = 1200  # 每个号最多这么多个点
SAMPLE_KINDS = ("claude_code", "claude_web", "claude_desktop")  # 有 5 小时 / 7 天额度的号
WEEK_SECS = 7 * 86400
PACE_RECENT_SECS = 24 * 3600  # 按最近一天的速度往后推
PACE_MIN_SPAN = 3 * 3600  # 最近一天的点不到 3 小时：不够算速度，改按窗口开始以来的平均速度
PACE_MIN_ELAPSED = 6 * 3600  # 窗口开始还不到 6 小时：平均速度也不准，不推算
PACE_SERIES_POINTS = 240  # 给界面画线的点最多这么多


def _pct1(v):
    """百分比保留一位小数，四舍五入（和 Rust 版一样用 floor(x*10+0.5)/10）；不是数字时 None。"""
    return math.floor(float(v) * 10 + 0.5) / 10 if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _epoch(v):
    t = parse_iso(v)
    return math.floor(t.timestamp()) if t else None


def _sample_ok(p):
    return isinstance(p, list) and len(p) == 5 and isinstance(p[0], int) and not isinstance(p[0], bool)


def usage_sample(acc):
    """这个号刚取到的用量变成一个点 [取到的时间, 5 小时 %, 7 天 %, 5 小时重置, 7 天重置]（时间都是 Unix 秒，没有的是 None）。
    不是有额度的号、这次有错误（数字是上一次的）、两项都没有数字时返回 None。"""
    if acc.get("kind") not in SAMPLE_KINDS:
        return None
    u = acc.get("usage")
    if not isinstance(u, dict) or u.get("error"):
        return None
    t = _epoch(u.get("fetched_at"))
    w5 = u.get("five_hour") if isinstance(u.get("five_hour"), dict) else {}
    w7 = u.get("seven_day") if isinstance(u.get("seven_day"), dict) else {}
    p5, p7 = _pct1(w5.get("utilization")), _pct1(w7.get("utilization"))
    if t is None or (p5 is None and p7 is None):
        return None
    return [t, p5, p7, _epoch(w5.get("resets_at")), _epoch(w7.get("resets_at"))]


def _same_sample(a, b):
    return all((x is None and y is None) or (x is not None and y is not None and float(x) == float(y)) for x, y in zip(a[1:], b[1:]))


def note_usage_samples(samples, accounts, now):
    """把各个号刚取到的用量记进采样点，返回新的 {"version": 1, "accounts": {账号 id: [点, …]}}（不改传进来的）。

    - 点的时间是用量取到的时间（fetched_at），不比上一个点新的不记（桌面版的本地记录可能还是上次那份）
    - 和上一个点一样的：上一个点也和再前一个一样时只把它的时间往后挪（一段没变化只留头尾两个点），否则照记
    - 只留最近 SAMPLES_KEEP_SECS、每个号最多 SAMPLES_MAX 个点；已经删掉的号不留
    规则和 Rust 版 pace::note_usage_samples 一致（tests/shared/pace.json）。"""
    now = math.floor(now)
    old = (samples or {}).get("accounts") if isinstance(samples, dict) else None
    old = old if isinstance(old, dict) else {}
    out = {}
    for a in accounts or []:
        aid = a.get("id")
        if not isinstance(aid, str):
            continue
        pts = [list(p) for p in (old.get(aid) or []) if _sample_ok(p)] if isinstance(old.get(aid), list) else []
        p = usage_sample(a)
        if p and p[0] <= now + 300 and (not pts or p[0] > pts[-1][0]):
            if pts and _same_sample(pts[-1], p) and len(pts) >= 2 and _same_sample(pts[-2], p):
                pts[-1] = p
            else:
                pts.append(p)
        pts = [q for q in pts if q[0] >= now - SAMPLES_KEEP_SECS][-SAMPLES_MAX:]
        if pts:
            out[aid] = pts
    return {"version": 1, "accounts": out}


def load_usage_samples(store):
    """读采样点；没有这个文件或者读不出来时是空的（不建文件）。"""
    try:
        d = read_json(os.path.join(store.root, SAMPLES_FILE), None)
    except CamError:
        d = None
    if not isinstance(d, dict) or not isinstance(d.get("accounts"), dict):
        return {"version": 1, "accounts": {}}
    return d


def save_usage_samples(store, samples):
    """有变化才写（一个点都没有、文件也不在时不建文件）。调用方持有数据锁。"""
    path = os.path.join(store.root, SAMPLES_FILE)
    if samples == load_usage_samples(store) and (samples["accounts"] or not os.path.exists(path)):
        return
    write_json_atomic(path, samples, compact=True)


def usage_pace(points, usage, now):
    """7 天额度的节奏：窗口（重置时间往前 7 天）过去了多少、照匀速应该用到多少、比匀速快没有，
    以及按速度往后推：重置前就用完（state "out"，out_at 几点、early_secs 比重置早多久），还是用不完（"ok"，left 重置时大约还剩百分之几）。
    速度先按最近一天的采样点算（basis "recent"）；最近一天的点不到 PACE_MIN_SPAN 就按窗口开始以来的平均（"window"）；
    窗口开始还不到 PACE_MIN_ELAPSED 就不推（state None）。已经用满了是 "full"。没有 7 天额度或重置时间时返回 None。
    时间都是 Unix 秒。只用来显示，不会因此做任何操作。规则和 Rust 版 pace::usage_pace 一致（tests/shared/pace.json）。"""
    u = usage if isinstance(usage, dict) else {}
    w = u.get("seven_day") if isinstance(u.get("seven_day"), dict) else {}
    used, reset, now = _pct1(w.get("utilization")), _epoch(w.get("resets_at")), math.floor(now)
    if used is None or reset is None:
        return None
    start = reset - WEEK_SECS
    if not start <= now < reset:
        return None
    used = min(100.0, max(0.0, used))
    at = _epoch(u.get("fetched_at"))  # 这个数字是什么时候取到的：速度按它算
    at = now if at is None or at > now or at < start else at
    even = _pct1((now - start) / WEEK_SECS * 100)
    out = {"start": start, "resets_at": reset, "used": used, "even": even, "ahead": used > even,
           "basis": None, "per_day": None, "state": None, "out_at": None, "early_secs": None, "left": None}
    if used >= EXHAUSTED_AT:
        out["state"] = "full"
        return out
    pts = [(p[0], float(p[2])) for p in points or [] if _sample_ok(p) and isinstance(p[2], (int, float))
           and not isinstance(p[2], bool) and start <= p[0] <= at]
    base = next((p for p in pts if p[0] >= at - PACE_RECENT_SECS), None)
    if base and at - base[0] >= PACE_MIN_SPAN and used >= base[1]:
        rate, out["basis"] = (used - base[1]) / (at - base[0]), "recent"
    elif at - start >= PACE_MIN_ELAPSED:
        rate, out["basis"] = used / (at - start), "window"
    else:
        return out
    out["per_day"] = _pct1(rate * 86400)
    if rate > 0:
        hit = math.floor(at + (100 - used) / rate)
        if hit < reset:
            out.update(state="out", out_at=hit, early_secs=reset - hit)
            return out
    out.update(state="ok", left=max(0, math.floor(100 - used - rate * (reset - at) + 0.5)))
    return out


def pace_series(points, pace, now):
    """界面画节奏线用的点 [[时间, 7 天 %], …]：只要这个 7 天窗口里的，最多 PACE_SERIES_POINTS 个（均匀抽，留最后一个）。"""
    if not pace:
        return []
    pts = [[p[0], p[2]] for p in points or [] if _sample_ok(p) and p[2] is not None and pace["start"] <= p[0] <= math.floor(now)]
    if len(pts) > PACE_SERIES_POINTS:
        step = -(-len(pts) // PACE_SERIES_POINTS)
        pts = [q for i, q in enumerate(pts) if i % step == 0] + ([pts[-1]] if (len(pts) - 1) % step else [])
    return pts


def usage_samples_view(store, data, only=None, now=None):
    """GET /api/usage-samples：每个有 7 天额度的号 {"pace": …, "points": [[时间, 7 天 %], …]}，给界面画节奏线。只读。"""
    now = time.time() if now is None else now
    samples = load_usage_samples(store)["accounts"]
    out = {}
    for a in data["accounts"]:
        if a.get("kind") not in SAMPLE_KINDS or only not in (None, a["id"]):
            continue
        pace = usage_pace(samples.get(a["id"]), _shown_usage(a), now)
        if pace:
            out[a["id"]] = {"pace": pace, "points": pace_series(samples.get(a["id"]), pace, now)}
    return {"now": math.floor(now), "accounts": out}


USAGE_DAYS_KEEP = 30  # 每个号记最近几天的每天最高用量


def note_usage_day(acc, today=None):
    """把这个号刚取到的 5 小时 / 7 天已用百分比记进 usage_days[那天]（当天的最高值），只留最近 USAGE_DAYS_KEEP 天。
    这次没取到（有错误，数字还是上一次的）、或者数字不是今天取到的（桌面版的本地记录可能是几天前的）就不记。
    规则和 Rust 版 usage::note_usage_day 一致（tests/shared/usage_days.json）。"""
    u = acc.get("usage") or {}
    when = parse_iso(u.get("fetched_at"))
    day = (today or dt.date.today())
    if u.get("error") or not when or when.astimezone().date() != day:
        return
    vals = []
    for key in ("five_hour", "seven_day"):
        p = (u.get(key) or {}).get("utilization")
        # 保留一位小数，四舍五入（不用 round：它是“四舍六入五成双”，和 Rust 版对不上）
        vals.append(math.floor(float(p) * 10 + 0.5) / 10 if isinstance(p, (int, float)) and not isinstance(p, bool) else None)
    if vals == [None, None]:
        return
    days = dict(acc.get("usage_days") or {})
    old = days.get(day.isoformat())
    old = old if isinstance(old, list) and len(old) == 2 else [None, None]
    days[day.isoformat()] = [float(max(x for x in (o, v) if isinstance(x, (int, float)))) if any(
        isinstance(x, (int, float)) for x in (o, v)) else None for o, v in zip(old, vals)]
    acc["usage_days"] = {k: days[k] for k in sorted(days)[-USAGE_DAYS_KEEP:]}


def keep_login_invalid(acc, new_usage):
    """“登录已失效”查出来以后不让后台那轮盖掉。规则和 Rust 版 usage::keep_login_invalid 一致。

    后台不替不常用的号续登录，登录过期的号只会得到“登录过期了”（stale，算正常）。上次手动刷新已经查出它的
    refresh token 被服务端拒绝、之后保存的登录也没换过（error_fp 记着当时的 token 指纹）的话，结论还是失效：
    不然状态一会儿异常、一会儿正常，下次手动刷新又报一遍。重新登录、导入后指纹变了，就按新的结果来。
    """
    if acc.get("kind") != "claude_code":
        return
    prev = acc.get("usage") or {}
    err, was = new_usage.get("error"), prev.get("error")
    kind = _health_kind_of_error("claude_code", err) if err else None
    fp = prev.get("error_fp")
    new_usage.pop("error_fp", None)
    if kind == "stale" and was and fp and fp == acc.get("token_fp") and _health_kind_of_error("claude_code", was) == "login_invalid":
        new_usage["error"], kind = was, "login_invalid"
    if kind == "login_invalid" and acc.get("token_fp"):
        new_usage["error_fp"] = acc["token_fp"]


INCIDENT_KINDS = ("wrong_owner", "login_invalid", "session_invalid", "key_invalid", "forbidden")  # 这几种算“账号出事了”，要记现场
INCIDENT_KEEP = 10
INCIDENT_REGION_KEYS = ("loc", "ip", "org", "asn", "city", "ip_type", "reg_loc", "warp", "colo", "skew", "lookup_mode", "checked_at")
INCIDENT_EXIT_STALE = 300  # 记现场时手里的出口是 5 分钟以前测的：算旧的，之后测到新的补一份
INCIDENT_EXIT_AFTER = 1800  # 出事后 30 分钟内测到的出口才补


def note_incident(data, acc, new_usage):
    """账号刚出问题的那一刻把现场记下来：出口（IP、地区、运营商、IP 类型）、本机环境（时区、语言、代理、VPN、DNS）、
    几个 claude 会话在跑、环境评分。同一种问题持续着不重复记；每个号留最近 INCIDENT_KEEP 条。给“导出诊断”用，只记录不干预。"""
    err = (new_usage or {}).get("error")
    kind = _health_kind_of_error(acc.get("kind"), err) if err else None
    if kind not in INCIDENT_KINDS:
        return
    prev = (acc.get("usage") or {}).get("error")
    if prev and _health_kind_of_error(acc.get("kind"), prev) == kind:
        return
    reg = data.get("region") or {}
    env = reg.get("env") or {}
    try:
        score = risk_score(risk_items(data))["score"]
    except Exception:  # noqa: BLE001  评分算不出来也要记
        score = None
    acc.setdefault("incidents", []).insert(0, {
        "at": now_iso(), "kind": kind, "error": err,
        "region": {k: reg.get(k) for k in INCIDENT_REGION_KEYS},
        # hosts、creds_mode：hosts 文件有没有改 Claude 的域名、凭据文件别人读不读得到（出问题时一起记下）
        "env": {k: env.get(k) for k in ("tz", "locale", "dns", "proxy", "tunnel", "hosts", "creds_mode")},
        "sessions": session_count(), "active": (data.get("active") or {}).get("claude_code") == acc["id"], "risk_score": score})
    acc["incidents"] = acc["incidents"][:INCIDENT_KEEP]


def fill_incident_exits(data):
    """记现场时手里的出口是 INCIDENT_EXIT_STALE 秒以前测的（后台测出口和刷新用量同时跑，出事那一刻这一轮可能还没测完；
    切换时查出来的更可能是好一阵以前测的）：出事后 INCIDENT_EXIT_AFTER 秒内第一次测到出口，就补进那条现场的 region_after，
    诊断里前后两份都列，出口换没换看得出来。data["region"] 是刚测到的出口。补了返回 True。
    规则和 Rust 版 api::fill_incident_exits 一致（tests/shared/incidents.json）。"""
    reg = data.get("region") or {}
    got = parse_iso(reg.get("checked_at"))
    if not (reg.get("loc") and got):
        return False
    done = False
    for a in data.get("accounts") or []:
        for inc in a.get("incidents") or []:
            if not isinstance(inc, dict) or (isinstance(inc.get("region_after"), dict) and inc["region_after"]):
                continue
            at = parse_iso(inc.get("at"))
            if not at or not 0 <= (got - at).total_seconds() <= INCIDENT_EXIT_AFTER:
                continue
            before = parse_iso(((inc.get("region") if isinstance(inc.get("region"), dict) else None) or {}).get("checked_at"))
            if before and (at - before).total_seconds() <= INCIDENT_EXIT_STALE:
                continue
            inc["region_after"] = {k: reg.get(k) for k in INCIDENT_REGION_KEYS}
            done = True
    return done


def incident_exit_view(inc):
    """一条现场里出口的新旧：{"exit_age": 记下的出口是出事前几秒测的（不知道是 None）,
    "after": 出事后补测到的出口 {"loc", "ip", "org", "same": 和记下的是不是同一个}（没补测是 None）}。
    面板据此说“出口是出事前多久测的”“出事后重测换成了哪里”。规则和 Rust 版 api::incident_exit_view 一致（tests/shared/incidents.json）。"""
    ir = inc.get("region") if isinstance(inc.get("region"), dict) else {}
    ra = inc.get("region_after") if isinstance(inc.get("region_after"), dict) else {}
    at, before = parse_iso(inc.get("at")), parse_iso(ir.get("checked_at"))
    age = max(0, math.floor((at - before).total_seconds())) if at and before else None
    after = ({"loc": ra.get("loc"), "ip": ra.get("ip"), "org": ra.get("org"),
              "same": (ra.get("loc"), ra.get("ip")) == (ir.get("loc"), ir.get("ip"))} if ra else None)
    return {"exit_age": age, "after": after}


def note_login_rejected(data, acc, err):
    """切换前替它续登录，refresh token 被服务端拒绝了（登录已失效）：和刷新用量查出来的一样记进它的用量报错，
    账号状态变成“登录已失效”，这一刻的现场也记下（note_incident）。调用方持有数据锁、负责保存。
    规则和 Rust 版 claude::note_login_rejected 一致。"""
    u = dict(acc.get("usage") or {})
    u.update(error=err, checked_at=now_iso())
    keep_login_invalid(acc, u)
    note_incident(data, acc, u)
    acc["usage"] = u


def add_months(d: dt.date, n: int, day=None) -> dt.date:
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    return dt.date(y, m, min(day or d.day, calendar.monthrange(y, m)[1]))


def roll_renewals(data, today=None):
    """自动续期：到期日已过且标记自动续期时，顺延一个月（年付则一年）。"""
    today = today or dt.date.today()
    for a in data["accounts"]:
        m = a.get("manual") or {}
        d = parse_day(m.get("expires_at"))
        if not d or m.get("auto_renew") is not True:
            continue
        step = 12 if m.get("cycle") == "yearly" else 1
        # 记住原始扣费日，避免 1 月 31 日顺延到 2 月 28 日后一直停在 28 日
        anchor = m.get("renew_day")
        if not (isinstance(anchor, int) and not isinstance(anchor, bool) and 1 <= anchor <= 31):
            anchor = d.day
        changed = False
        while d < today:
            d = add_months(d, step, anchor)
            changed = True
        if changed:
            m["expires_at"] = d.isoformat()
            m["renew_day"] = anchor


# --------------------------------------------------------------------------- 切号规则
#
# rules: [{"id","type":"dir","path":"~/work","account":"<id>"},
#         {"id","type":"time","days":[1,2,3,4,5],"start":"09:00","end":"18:00","account":"<id>"}]
# 时间规则只在“进入/离开时间段”的那一刻切换，时间段内你手动换号不会被改回去。

DEFAULT_ALERT = 90


def norm_path(p):
    p = os.path.realpath(os.path.expanduser(p))
    return os.path.normcase(p)


def parse_hhmm(v):
    try:
        h, m = str(v).split(":")
        h, m = int(h), int(m)
        if 0 <= h <= 24 and 0 <= m < 60 and h * 60 + m <= 1440:
            return h * 60 + m
    except (ValueError, AttributeError):
        pass
    raise CamError(f"时间格式应为 HH:MM：{v}")


def parse_days(v):
    """'1-5' / '1,3,5' / [1,2] → 排好序的星期列表（1=周一）。"""
    if isinstance(v, list):
        days = [int(x) for x in v]
    else:
        days = []
        for part in str(v).replace("，", ",").split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                a, b = (int(x) for x in part.split("-", 1))
                if not (1 <= a <= b <= 7):  # 先校验再展开，"1-4000000000" 不能先撑爆内存
                    raise CamError("星期需在 1–7 之间，1 是周一")
                days += list(range(a, b + 1))
            else:
                days.append(int(part))
    days = sorted(set(days))
    if not days or any(d < 1 or d > 7 for d in days):
        raise CamError("星期需在 1–7 之间，1 是周一")
    return days


def validate_rules(data, rules):
    ids = {a["id"] for a in data["accounts"] if a["kind"] == "claude_code"}
    out = []
    for r in rules or []:
        if not isinstance(r, dict):
            raise CamError("规则格式不对")
        if r.get("account") not in ids:
            raise CamError("规则里的账号不存在或不是 Claude Code 账号")
        rid = r.get("id") or new_id()
        if r.get("type") == "dir":
            path = str(r.get("path") or "").strip()
            if not path:
                raise CamError("目录规则需要填写目录")
            out.append({"id": rid, "type": "dir", "path": path, "account": r["account"]})
        elif r.get("type") == "time":
            st, en = parse_hhmm(r.get("start")), parse_hhmm(r.get("end"))
            if st == en:
                raise CamError("开始和结束时间不能相同")
            out.append({"id": rid, "type": "time", "days": parse_days(r.get("days") or "1-7"),
                        "start": f"{st // 60:02d}:{st % 60:02d}", "end": f"{en // 60:02d}:{en % 60:02d}",
                        "account": r["account"]})
        else:
            raise CamError("规则类型只能是 dir 或 time")
    return out


def live_rules(data):
    """指向现存 Claude Code 账号的规则。账号被删掉后留下的规则（旧版本删账号时不清理）一律忽略，
    下次保存规则时自然就去掉了。"""
    ids = {a["id"] for a in data["accounts"] if a["kind"] == "claude_code"}
    return [r for r in data.get("rules", []) if isinstance(r, dict) and r.get("account") in ids]


def match_dir_rule(data, cwd):
    """最长前缀匹配。"""
    cwd = norm_path(cwd)
    best = None
    for r in live_rules(data):
        if r.get("type") != "dir":
            continue
        root = norm_path(r["path"])
        if cwd == root or cwd.startswith(root.rstrip(os.sep) + os.sep):
            if best is None or len(root) > len(norm_path(best["path"])):
                best = r
    return best


def match_time_rule(data, when=None):
    when = when or dt.datetime.now()
    wd = when.isoweekday()
    mins = when.hour * 60 + when.minute
    for r in live_rules(data):
        if r.get("type") != "time":
            continue
        st, en = parse_hhmm(r["start"]), parse_hhmm(r["end"])
        if st < en:
            if wd in r["days"] and st <= mins < en:
                return r
        else:  # 跨午夜，例如 22:00–02:00：按开始那天算星期
            if (wd in r["days"] and mins >= st) or (((wd - 2) % 7 + 1) in r["days"] and mins < en):
                return r
    return None


WAIT_POLL_SECS = 5
PENDING_SWITCH_HOURS = 6  # 手动登记的等待切换放多久：过了还没等到会话结束就作废，免得几小时后突然换号


def pending_switch_expired(p, now=None):
    """手动登记的等待切换放太久了。时间规则的登记跟着时间段作废，不看这个。"""
    if p.get("reason") == "rule":
        return False
    at = parse_iso(p.get("at"))
    now = now or dt.datetime.now(dt.timezone.utc)
    return at is None or now - at > dt.timedelta(hours=PENDING_SWITCH_HOURS)


def pending_switch_view(data):
    """登记中的“等会话结束再切换”，给界面显示用；没有、已过期或目标账号已删除则 None。"""
    p = data.get("pending_switch")
    if not p or pending_switch_expired(p):
        return None
    acc = next((a for a in data["accounts"] if a["id"] == p.get("account")), None)
    if not acc:
        return None
    return {"account": acc["id"], "label": acc["label"], "reason": p.get("reason"), "at": p.get("at"),
            "message": f"等当前 claude 会话结束后自动切换到“{acc['label']}”"
                       + ("（时间规则）" if p.get("reason") == "rule" else "")}


def defer_switch(data, acc_id, reason="manual", rule_id=None):
    """记下“等 claude 会话都退出后切到 acc_id”。调用方持有锁并负责保存。"""
    data["pending_switch"] = {"account": acc_id, "reason": reason, "rule": rule_id, "at": now_iso()}


def cancel_pending_switch(store):
    with store.lock():
        data = store.load()
        had = data.pop("pending_switch", None) is not None
        store.save(data)
        return had


def apply_pending_switch(store, when=None):
    """后台每轮调用：登记过的等待切换，在没有 claude 会话运行时执行。

    返回 (账号, 备份目录, reason)，没切则 None。目标账号没了、已经是当前账号、手动登记放了 PENDING_SWITCH_HOURS
    小时还没等到、或时间规则的时间段已经过了，就作废（过期的不等会话退出，马上清掉）。
    切换本身走 switch_code_account，它会清掉登记。
    """
    data = store.load()
    p = data.get("pending_switch")
    if not p:
        return None
    if not pending_switch_expired(p) and claude_may_be_running():  # 进程没查出来也当作有：宁可晚点切
        return None
    with store.lock():
        data = store.load()
        p = data.get("pending_switch")
        if not p:
            return None
        known = any(a["id"] == p.get("account") for a in data["accounts"])
        drop = not known or data["active"].get("claude_code") == p["account"] or pending_switch_expired(p)
        if not drop and p.get("reason") == "rule":
            r = match_time_rule(data, when)
            drop = not r or r["id"] != p.get("rule")  # 时间段已经过了，或规则变了
        if drop:
            data.pop("pending_switch", None)
            store.save(data)
            return None
    acc, backup, changed = switch_code_account(store, p["account"])
    return (acc, backup, p.get("reason")) if changed else None


def apply_time_rules(store, when=None):
    """进入新的时间段时切到对应账号。返回切换结果或 None。

    有 claude 会话在跑时不打断它：登记成等待切换，由 apply_pending_switch 在会话退出后执行；
    等到时间段过了还没切成就作废。
    """
    with store.lock():
        data = store.load()
        r = match_time_rule(data, when)
        rid = r["id"] if r else None
        st = data.setdefault("rule_state", {})
        if st.get("time_rule") == rid:
            return None
        st["time_rule"] = rid
        store.save(data)
    if not r or data["active"].get("claude_code") == r["account"]:
        return None
    if claude_may_be_running():
        with store.lock():
            data = store.load()
            defer_switch(data, r["account"], "rule", r["id"])
            store.save(data)
        return None
    return switch_code_account(store, r["account"])


def rules_view(data):
    return {"rules": live_rules(data),
            "alert_threshold": (data.get("prefs") or {}).get("alert_threshold", DEFAULT_ALERT)}


def save_rules(store, body):
    with store.lock():
        data = store.load()
        if "rules" in body:
            data["rules"] = validate_rules(data, body["rules"])
            data.setdefault("rule_state", {})["time_rule"] = None  # 规则变了，下次检查时按新规则执行
        if "alert_threshold" in body:
            try:
                t = int(body["alert_threshold"])
            except (TypeError, ValueError):
                raise CamError("提醒阈值应为 1–100 的整数")
            if not 1 <= t <= 100:
                raise CamError("提醒阈值应为 1–100 的整数")
            data.setdefault("prefs", {})["alert_threshold"] = t
        store.save(data)
        return rules_view(data)


RISK_PROMPT_DEFAULTS = {"risk_prompt": True, "risk_confirm_below": 60, "risk_strong_below": 30,
                        "guard_on": False, "guard_min_score": 70}

GUARD_BLOCK_KINDS = frozenset(("region", "dns_leak", "udp_exit", "tor_exit", "tls_intercept", "domain_region"))
GUARD_WARN_KINDS = frozenset(("isp", "proxy_ip", "timezone", "region_change", "region_mismatch", "account_regions",
                              "ipv6_mismatch", "http_tamper", "wifi",
                              "ip_abuse", "ip_unstable", "ip_segment",
                              "rtt_mismatch", "proxy_header", "asn_proxy", "port_scan", "doh_leak", "sessions_many"))


def risk_prefs(data):
    p = dict(RISK_PROMPT_DEFAULTS)
    p.update({k: v for k, v in (data.get("prefs") or {}).items() if k in RISK_PROMPT_DEFAULTS})
    return p


def save_risk_prefs(store, prompt=None, confirm=None, strong=None):
    with store.lock():
        data = store.load()
        prefs = data.setdefault("prefs", {})
        cur = risk_prefs(data)
        confirm = cur["risk_confirm_below"] if confirm is None else confirm
        strong = cur["risk_strong_below"] if strong is None else strong
        for name, v in (("confirm", confirm), ("strong", strong)):
            if not isinstance(v, int) or not 0 <= v <= 100:
                raise CamError(f"{name} 阈值应为 0–100 的整数")
        if strong > confirm:
            raise CamError("strong 阈值不能高于 confirm 阈值")
        prefs["risk_confirm_below"], prefs["risk_strong_below"] = confirm, strong
        if prompt is not None:
            prefs["risk_prompt"] = bool(prompt)
        store.save(data)
        return risk_prefs(data)


def save_guard_prefs(store, on=None, min_score=None):
    with store.lock():
        data = store.load()
        prefs = data.setdefault("prefs", {})
        cur = risk_prefs(data)
        if on is not None:
            prefs["guard_on"] = bool(on)
        if min_score is not None:
            if not isinstance(min_score, int) or not 0 <= min_score <= 100:
                raise CamError("guard_min_score should be 0-100")
            prefs["guard_min_score"] = min_score
        store.save(data)
        return risk_prefs(data)


def switch_guard_check(data):
    """Check environment before switching accounts. Returns:
    {"ok": True} if guard is off or environment is clean,
    {"ok": False, "blocked": [...], "warned": [...], "score": int, "min_score": int} if issues found.
    blocked items are hard-block (switch denied), warned items are soft-block (need confirmation).
    """
    prefs = risk_prefs(data)
    if not prefs["guard_on"]:
        return {"ok": True}
    items = (data.get("region") or {}).get("risk_items") or []
    score_data = data.get("region") or {}
    score = score_data.get("score")
    if score is None:
        score = 100
    blocked, warned = [], []
    for item in items:
        kind, level = item.get("kind"), item.get("level")
        if level not in ("warn", "bad"):
            continue
        if kind in GUARD_BLOCK_KINDS:
            blocked.append(item)
        elif kind in GUARD_WARN_KINDS:
            warned.append(item)
    min_score = prefs["guard_min_score"]
    if score < min_score:
        if not blocked:
            warned.insert(0, {"kind": "low_score", "level": "warn",
                              "text": f"环境评分 {score} 低于阈值 {min_score}"})
    if blocked or warned:
        return {"ok": False, "blocked": blocked, "warned": warned,
                "score": score, "min_score": min_score}
    return {"ok": True}


def launch_tier(score, region_status_, prefs):
    """启动前的提醒档位：ok（一行带过）/ remind（打印提醒）/ confirm（问 y/N）/ strong（要输入“继续”）。
    出口不在支持名单内时不看分数，直接最高档。"""
    if region_status_ == "unsupported" or score < prefs["risk_strong_below"]:
        return "strong"
    if score < prefs["risk_confirm_below"]:
        return "confirm"
    return "remind" if score < 90 else "ok"


def with_quick_region(data, q):
    """把快速检测到的出口套到一份数据副本上（不保存），用来算启动前的提醒。出口 IP 变了时，旧的运营商信息不再适用。"""
    data = json.loads(json.dumps(data))
    reg = dict(data.get("region") or {})
    now = now_iso()
    if reg.get("loc") and q.get("loc") and reg["loc"] != q["loc"]:
        reg["prev_loc"], reg["changed_at"] = reg["loc"], now
    if reg.get("ip") != q.get("ip"):
        for k in META_FIELDS + STACK_FIELDS:
            reg.pop(k, None)
    reg.update({k: q.get(k) for k in ("loc", "ip", "colo", "ms", "warp", "skew")}, checked_at=now)
    for k in ("failed_at", "fail_count"):
        reg.pop(k, None)
    data["region"] = reg
    return data


def spawn_background_check():
    """另起一个后台进程做完整的环境检测（cam.py _check-region），不等它。CAM_NO_BG_CHECK=1 时不起。"""
    if os.environ.get("CAM_NO_BG_CHECK"):
        return False
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True}
    if IS_WIN:
        kw["creationflags"] = BG_FLAGS
    else:
        kw["start_new_session"] = True
    try:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "_check-region"], **kw)
        return True
    except OSError:
        return False


def background_region_check(store):
    """后台进程的入口：同一时间只跑一个，一分钟内查过就不再查。"""
    lock = FileLock(os.path.join(store.root, "region-check.lock"), timeout=0)
    if not lock.try_acquire():
        return
    try:
        check_region(store, max_age=60)
    finally:
        lock.release()


def privacy_sources(cfg):
    """当前设置下会访问哪些外部服务、各发了什么。只发出口 IP，不发任何账号信息。"""
    def src(name, what, group="third", warn=False):
        return {"name": name, "what": what, "group": group, "warn": warn}

    out = [src("claude.ai/cdn-cgi/trace", "出口国家、IP、时钟。访问 Claude 时它本来就看得到", "anthropic"),
           src("status.claude.com", "官方状态页（连不上时换 status.anthropic.com），不带任何本机信息", "anthropic")]
    if cfg["mode"] == "off":
        return out
    if cfg["mode"] == "ip-api":
        out.append(src("ip-api.com（http）", "运营商、城市、机房 / 代理标记。免费接口仅限非商业用途", warn=True))
    out += [src("api.ipapi.is", "运营商、城市" + ("、机房 / VPN / Tor 标记" if cfg["ipapi_key"] else "（没配 key：每天 30 次，不带类型标记）")),
            src("ipinfo.io", "上一家查不到时：运营商、城市"),
            src("speed.cloudflare.com", "再查不到时：运营商、城市"),
            src("rdap.org", "出口 IP 的注册国"),
            src("1.1.1.1 / Cloudflare IPv6", "分别测 IPv4、IPv6 出口"),
            src("www.cloudflare.com", "claude.ai 连不上或两秒没回音时，代替它看出口国家"),
            src("cp.cloudflare.com（http）", "看没加密的网页有没有被中途改动：只取一个空白页，不带任何本机信息"),
            src("第三方中转、远程 MCP 服务器的 /cdn-cgi/trace", "设了中转、配了远程 MCP 才问：它们看到的出口 IP。不带账号信息，也不带配置里的密钥")]
    if cfg.get("abuseipdb_key"):
        out.append(src("api.abuseipdb.com", "出口 IP 的滥用举报记录（需要 key，免费每天 1000 次）"))
    return out


def privacy_view(store):
    cfg = ip_lookup_config(store)
    data = store.load()
    return {"ip_lookup": cfg["mode"],
            "modes": [{"value": k, "label": v, "title": IP_LOOKUP_TITLES[k][0], "desc": IP_LOOKUP_TITLES[k][1]}
                      for k, v in IP_LOOKUP_MODES.items()],
            "env_override": bool(os.environ.get("CAM_IP_LOOKUP")),
            "has_ipapi_key": bool(cfg["ipapi_key"]), "has_ipinfo_token": bool(cfg["ipinfo_token"]),
            "has_abuseipdb_key": bool(cfg["abuseipdb_key"]),
            "meta_ttl_hours": round(META_TTL / 3600, 1), "sources": privacy_sources(cfg),
            "history": {"accounts": sum(1 for a in data["accounts"] if a.get("regions")),
                        "checked_at": (data.get("region") or {}).get("checked_at")}}


def _drop_meta(data):
    reg = data.get("region")
    if isinstance(reg, dict):
        for k in META_FIELDS + STACK_FIELDS:
            reg.pop(k, None)


def save_privacy(store, body):
    """改外部 IP 查询的设置：{"ip_lookup": auto / ip-api / off, "ipapi_key": "…", "ipinfo_token": "…"}，key 传空字符串表示删除。
    改了数据源或 key，缓存的运营商信息作废，下次检测重新查。规则和 Rust 版 health::save_privacy 一致。"""
    mode = body.get("ip_lookup")
    if mode is not None and mode not in IP_LOOKUP_MODES:
        raise CamError("外部 IP 查询应为 auto / ip-api / off")
    with store.lock():
        data = store.load()
        changed = False
        if mode is not None and mode != (data.get("prefs") or {}).get("ip_lookup", "auto"):
            data.setdefault("prefs", {})["ip_lookup"] = mode
            changed = True
        sec = store.load_secret(LOOKUP_SECRET_ID)
        sec_changed = False
        for k in ("ipapi_key", "ipinfo_token", "abuseipdb_key"):
            v = body.get(k)
            if isinstance(v, str):
                v = v.strip()
                if v != (sec.get(k) or ""):
                    if v:
                        sec[k] = v
                    else:
                        sec.pop(k, None)
                    sec_changed = True
        if sec_changed:
            store.save_secret(LOOKUP_SECRET_ID, sec)
        if changed or sec_changed:
            _drop_meta(data)
            store.save(data)
    return privacy_view(store)


def clear_region_history(store):
    """清掉缓存的出口信息、出口记录、环境评分的变化记录和每个账号的使用地区记录。"""
    with store.lock():
        data = store.load()
        data.pop("region", None)
        data.pop("status_page", None)
        data.pop("risk_log", None)  # 分数变化的说明里带着出口地区，一起清
        data.pop("exit_log", None)
        data.pop("exit_moves", None)
        for a in data["accounts"]:
            a.pop("regions", None)
            a.pop("region_moves", None)
        store.save(data)
    return privacy_view(store)


def risk_prompt_before_launch(store, ask=input, interactive=None):
    """启动 claude 前把环境风险打出来；分数低时让用户确认。只提醒、只问，不拦：返回 False 表示用户自己选择了不启动。

    CAM_NO_RISK_PROMPT=1 或 cam risk --off 可关掉。非交互环境（脚本、CI）只打印不问。
    """
    if os.environ.get("CAM_NO_RISK_PROMPT"):
        return True
    data = store.load()
    prefs = risk_prefs(data)
    if not prefs["risk_prompt"]:
        return True
    if not region_trusted(data):
        # 一小时内没检测过、上次没连上、或者本机换了网络：完整检测放到后台进程里做，这里只花最多 3 秒问一次 claude.ai 的出口，不拖慢启动
        spawn_background_check()
        q = quick_trace(3)
        if q:
            data = with_quick_region(data, q)
        else:
            print(color("[cam] 3 秒内没测到出口地区，先按上次的结果提醒；完整检测在后台进行", "d"), file=sys.stderr)
    risks = risk_items(data)
    sc = risk_score(risks)
    tier = launch_tier(sc["score"], region_view(data)["status"], prefs)
    err = sys.stderr
    if tier == "ok":
        print(color(f"[cam] 环境评分 {sc['score']}/100：{sc['label']}", "d"), file=err)
        for r in risks:  # 官方状态页有公告：不扣分，启动前还是说一声（不然撞上官方故障会以为是自己这边的问题）
            if r["kind"] == "status" and r["level"] in ("warn", "bad"):
                print(color(f"[cam]   · {r['text']}。{r['advice']}", "y"), file=err)
        return True
    print(color(f"[cam] 环境评分 {sc['score']}/100：{sc['label']}", "r" if tier == "strong" else "y"), file=err)
    for r in risks:
        if r["level"] in ("warn", "bad") or risk_points(r):
            pts = f"（−{risk_points(r)} 分）" if risk_points(r) else ""
            print(color(f"[cam]   ! {r['text']}{pts}。{r['advice']}", "y"), file=err)
    print(color("[cam]   cam doctor 查看完整的服务检查；cam risk 看每条扣几分、分数什么时候变的，调整提醒阈值", "d"), file=err)
    if tier == "remind":
        return True
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        print(color("[cam] 非交互环境，不能确认，照常启动", "d"), file=err)
        return True
    try:
        if tier == "confirm":
            go = ask("[cam] 是否继续启动 claude？[y/N]：").strip().lower() == "y"
        else:
            go = ask("[cam] 不建议在当前环境使用。确认继续请输入「继续」，直接回车取消：").strip() == "继续"
    except (EOFError, KeyboardInterrupt):
        print(file=err)
        go = False
    if not go:
        print(color("[cam] 已取消启动", "d"), file=err)
    return go


def run_claude(store, args):
    """按目录规则切号后启动 claude，参数原样透传。启动前按环境风险提醒并（分数低时）让用户确认。"""
    exe = shutil.which("claude")
    if not exe:
        raise CamError("找不到 claude 命令，请确认 Claude Code 已安装")
    if not risk_prompt_before_launch(store):  # 先问，不然按规则切完了用户又不启动，号已经换掉了
        return 1
    data = store.load()
    r = match_dir_rule(data, os.getcwd())
    if r:
        try:
            acc, _, changed = switch_code_account(store, r["account"])
        except CamError as e:  # 规则指向的号登录失效、离线：提醒一句，用现在的登录照常启动
            print(color(f"[cam] 按目录规则切换失败：{e}，先用当前登录启动", "y"), file=sys.stderr)
            changed = False
        if changed:
            print(color(f"[cam] 按目录规则切换到 {acc['label']}", "d"), file=sys.stderr)
            warn = running_warning(running_claude_processes())
            if warn:
                print(color(f"[cam] {warn}", "y"), file=sys.stderr)
    if IS_WIN:
        return subprocess.call([exe] + args)
    os.execv(exe, [exe] + args)


# --------------------------------------------------------------------------- 本地用量统计

_LOCAL_CACHE = {}  # 日志文件 -> [读到的字节位置, 文件大小, mtime, [(时间, 模型, usage, 去重键, 会话)]]
_LOCAL_CACHE_LOCK = threading.Lock()


USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
CACHE_WRITE_KEYS = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")


def _slim_usage(u):
    """一条消息的 usage 只留算用量和金额要用的几个数（message_cost、_usage_add 看的那些）。记录里还带着工具调用次数、
    服务分层这些，用不上；记录多的电脑上有十几万条，都留着很占内存，存盘的扫描结果也大好几倍。"""
    out = {k: u[k] for k in USAGE_KEYS if k in u}
    cc = u.get("cache_creation")
    if isinstance(cc, dict) and cc:  # 有这一项时金额按它分 5 分钟 / 1 小时两种缓存算，没有才看 cache_creation_input_tokens
        out["cache_creation"] = {k: cc.get(k) or 0 for k in CACHE_WRITE_KEYS}
    return out


def _scan_jsonl(path, entry):
    """从 entry 记录的位置接着读 path 到最后一个完整的行，带用量的消息追加进 entry；文件变小（被重写）就从头读。

    Claude Code 的记录是只追加的，正在写的最后一行可能还没写完：没换行符就留到下次（文件一分钟没动过的除外）。
    """
    st = os.stat(path)
    if entry is None or st.st_size < entry[0]:
        entry = [0, 0, 0.0, []]
    if st.st_size == entry[1] and st.st_mtime == entry[2]:
        return entry
    stale = time.time() - st.st_mtime > 60
    pos = entry[0]
    file_session = os.path.splitext(os.path.basename(path))[0]  # 记录里没写会话 id 时用文件名（Claude Code 一个会话一个文件）
    with open(path, "rb") as f:
        f.seek(pos)
        for raw in f:
            if not raw.endswith(b"\n") and not stale:
                break
            pos += len(raw)
            if b'"usage"' not in raw:
                continue
            try:
                ev = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            msg = ev.get("message") if isinstance(ev, dict) else None
            if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                continue
            ts = parse_iso(ev.get("timestamp"))
            if not ts:
                continue
            entry[3].append((ts, msg.get("model") or "", _slim_usage(msg["usage"]), (msg.get("id"), ev.get("requestId")),
                             str(ev.get("sessionId") or file_session)))
    entry[0], entry[1], entry[2] = pos, st.st_size, st.st_mtime
    return entry


# ---- 扫描结果存盘：进程里的缓存（_LOCAL_CACHE）一重启就没了，记录多的电脑上（几百 MB 到上 GB）重启后第一次要从头读十几秒。
# 每份记录的扫描结果另存一个文件（CAM_HOME/scan-cache/<配置目录>/<记录路径的哈希>.json），下一个进程接着它读新加的部分。
# 里面只有每条消息的时间、模型名、用量数字、消息和会话的 id，没有聊天内容。CAM_NO_SCAN_CACHE=1 关掉。
SCAN_CACHE_VERSION = 1
SCAN_CACHE_MIN_BYTES = 256 * 1024   # 小于这么大的记录读一遍用不了几毫秒，不存
SCAN_CACHE_GROW = 1024 * 1024       # 上次存盘之后又读了这么多字节：马上再存
SCAN_CACHE_SAVE_SECS = 120          # 没读够那么多：隔这么久再存（常驻的 cam serve 不用每次都重写）
SCAN_HEAD_BYTES = 4096              # 认“还是不是同一份记录”看开头这么多字节
_SCAN_SAVED = {}  # 日志文件 -> (存盘时读到的字节位置, 存盘的时间)；从盘上读回来的记成 (位置, 0)
_SCAN_PRUNED = set()  # 已经清过没用的缓存文件的配置目录（一个进程清一次）


def scan_cache_on():
    return os.environ.get("CAM_NO_SCAN_CACHE") != "1"


def scan_cache_dir(root):
    """root（Claude Code 的 projects 目录）下面那些记录的扫描结果存在哪：换了配置目录（CLAUDE_CONFIG_DIR）各存各的。"""
    return os.path.join(cam_home(), "scan-cache", hashlib.sha1(os.path.abspath(root).encode("utf-8")).hexdigest()[:12])


def scan_cache_file(root, path):
    return os.path.join(scan_cache_dir(root), hashlib.sha1(os.path.abspath(path).encode("utf-8")).hexdigest()[:20] + ".json")


def _scan_head(path, pos):
    """记录开头一小段的指纹：Claude Code 的记录只往后追加，开头没变、文件没变短，就是同一份记录接着写的。"""
    with open(path, "rb") as f:
        return hashlib.sha1(f.read(min(pos, SCAN_HEAD_BYTES))).hexdigest()


_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
_MICRO = dt.timedelta(microseconds=1)


def _scan_cache_load(root, path):
    """上一个进程存下来的这份记录的扫描结果 [位置, 大小, mtime, 事件]；没存过、存的不是这份记录（被重写过、变短了）、
    读不懂，都返回 None（照常从头读）。存的格式见 _scan_cache_save。"""
    try:
        with open(scan_cache_file(root, path), encoding="utf-8") as f:
            c = json.load(f)
        pos = int(c["pos"])
        if (c.get("v") != SCAN_CACHE_VERSION or c.get("path") != os.path.abspath(path)
                or not 0 < pos <= os.path.getsize(path) or c.get("head") != _scan_head(path, pos)):
            return None
        models, file_session = c["models"], os.path.splitext(os.path.basename(path))[0]
        events = []
        for us, mi, i, o, cw, cr, w5, w1, mid, rid, sess in c["events"]:
            u = {k: v for k, v in zip(USAGE_KEYS, (i, o, cw, cr)) if v is not None}
            if w5 is not None:
                u["cache_creation"] = dict(zip(CACHE_WRITE_KEYS, (w5, w1)))
            events.append((_EPOCH + int(us) * _MICRO, models[mi], u, (mid, rid), file_session if sess is None else sess))
        return [pos, int(c["size"]), float(c["mtime"]), events]
    except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError):
        return None


def _scan_cache_save(root, path, entry):
    """把这份记录读到现在的结果存盘（先写临时文件再换上去；写不了就算了，下次从头读而已）。
    每条消息一行数组：[时间（1970 年起的微秒）, 模型在 models 里的序号, 输入, 输出, 缓存写入, 缓存读取, 5 分钟缓存, 1 小时缓存,
    消息 id, 请求 id, 会话 id（和文件名一样的记成 null）]。记录多的电脑上有十几万条，写成这样比原样存 usage 小好几倍。"""
    try:
        file_session, models, rows = os.path.splitext(os.path.basename(path))[0], {}, []
        for t, model, u, key, sess in entry[3]:
            cc = u.get("cache_creation") or {}
            rows.append([(t - _EPOCH) // _MICRO, models.setdefault(model, len(models)), *(u.get(k) for k in USAGE_KEYS),
                         *((cc.get(k) or 0 for k in CACHE_WRITE_KEYS) if cc else (None, None)),
                         key[0], key[1], None if sess == file_session else sess])
        data = {"v": SCAN_CACHE_VERSION, "path": os.path.abspath(path), "head": _scan_head(path, entry[0]),
                "pos": entry[0], "size": entry[1], "mtime": entry[2], "models": list(models), "events": rows}
        for d in (os.path.dirname(scan_cache_dir(root)), scan_cache_dir(root)):  # 两层都只有自己能进
            os.makedirs(d, mode=0o700, exist_ok=True)
        write_json_atomic(scan_cache_file(root, path), data, private=True, compact=True)
    except (OSError, ValueError, TypeError):
        pass


def _scan_cache_prune(root, paths):
    """已经不在了的记录，它们存的扫描结果也删掉（一个进程里每个配置目录清一次）。"""
    if root in _SCAN_PRUNED:
        return
    _SCAN_PRUNED.add(root)
    keep = {os.path.basename(scan_cache_file(root, p)) for p in paths}
    try:
        for name in os.listdir(scan_cache_dir(root)):
            if name.endswith(".json") and name not in keep:
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(scan_cache_dir(root), name))
    except OSError:
        pass


def _scan_cached(root, path):
    """这份记录读到最新（_scan_jsonl），进程里没有时先接上存盘的结果，读了够多新内容就再存一次。调用方拿着 _LOCAL_CACHE_LOCK。"""
    entry = _LOCAL_CACHE.get(path)
    cache = scan_cache_on()
    if entry is None and cache:
        entry = _scan_cache_load(root, path)
        if entry is not None:
            _SCAN_SAVED[path] = (entry[0], 0.0)
    entry = _LOCAL_CACHE[path] = _scan_jsonl(path, entry)
    if cache and entry[1] >= SCAN_CACHE_MIN_BYTES:
        pos, at = _SCAN_SAVED.get(path, (0, 0.0))
        if entry[0] < pos:  # 文件被重写过、从头读的
            pos = 0
        if entry[0] > pos and (entry[0] - pos >= SCAN_CACHE_GROW or time.time() - at >= SCAN_CACHE_SAVE_SECS):
            _scan_cache_save(root, path, entry)
            _SCAN_SAVED[path] = (entry[0], time.time())
    return entry


def local_events(since, sessions=False):
    """本机 Claude Code 记录里每条带用量的消息：(时间, 模型, usage)，sessions=True 时后面再加会话 id。同一条消息只算一次。

    按文件缓存在进程里：没变的文件不重读，只追加了的只读新加的部分。cam serve 常驻，卡片小面板每两分钟要一次今天的
    消耗，一天的记录几百 MB，每次从头读要一两秒，会把整个服务拖住。大一点的记录读到哪、读出了什么还存一份在盘上
    （见上面“扫描结果存盘”），重启后、别的 cam 进程（cam refresh、菜单栏小工具的后台那一轮）接着读，不用从头来。
    """
    root = os.path.join(claude_config_dir(), "projects")
    seen = set()
    paths = glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)
    with _LOCAL_CACHE_LOCK:
        for gone in set(_LOCAL_CACHE) - set(paths):
            del _LOCAL_CACHE[gone]
            _SCAN_SAVED.pop(gone, None)
        if scan_cache_on():
            _scan_cache_prune(root, paths)
    for path in paths:
        try:
            if dt.datetime.fromtimestamp(os.path.getmtime(path), dt.timezone.utc) < since:
                continue
            with _LOCAL_CACHE_LOCK:
                entry = _scan_cached(root, path)
                events = list(entry[3])
        except OSError:
            continue
        for ts, model, u, key, sess in events:
            if ts < since:
                continue
            if key != (None, None):
                if key in seen:
                    continue
                seen.add(key)
            yield (ts, model, u, sess) if sessions else (ts, model, u)


def owner_finder(data):
    """按切换记录找某个时刻登录的是哪个号。从没切换过时都算当前账号；最早一次切换之前的算不出来，返回 None。"""
    log = sorted(((parse_iso(e["at"]), e["id"]) for e in data.get("switch_log", []) if parse_iso(e.get("at"))),
                 key=lambda x: x[0])
    active = (data.get("active") or {}).get("claude_code")

    def owner(ts):
        if not log:
            return active
        found = None
        for at, aid in log:
            if at > ts:
                break
            found = aid
        return found
    return owner


def _usage_rec():
    return {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "messages": 0, "cost_usd": 0.0}


def _usage_add(rec, u, cost):
    rec["input"] += int(u.get("input_tokens") or 0)
    rec["output"] += int(u.get("output_tokens") or 0)
    rec["cache_write"] += int(u.get("cache_creation_input_tokens") or 0)
    rec["cache_read"] += int(u.get("cache_read_input_tokens") or 0)
    rec["messages"] += 1
    rec["cost_usd"] += cost


def local_usage(data, days=30):
    """本机 Claude Code 记录按天汇总：rows 按 (日期, 账号)，models 按 (日期, 模型)。卡片小面板的“本机今天”、cam local 用；
    管理面板的“本机 Claude Code 消耗”用 local_report。"""
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    owner_of = owner_finder(data)
    daily, by_model = {}, {}  # (date, acc_id) -> dict；(date, model) -> dict
    for ts, model, u in local_events(since):
        day = ts.astimezone().date().isoformat()
        cost = message_cost(model, u) or 0.0
        _usage_add(daily.setdefault((day, owner_of(ts) or "unattributed"), _usage_rec()), u, cost)
        _usage_add(by_model.setdefault((day, model or "unknown"), _usage_rec()), u, cost)
    rows = [{"date": d, "account_id": a, **v, "cost_usd": round(v["cost_usd"], 4)} for (d, a), v in sorted(daily.items())]
    models = [{"date": d, "model": m, **v, "cost_usd": round(v["cost_usd"], 4)} for (d, m), v in sorted(by_model.items())]
    return {"days": days, "rows": rows, "models": models}


LOCAL_RANGES = ("today", "7", "30", "all")  # 管理面板“本机 Claude Code 消耗”的时间范围
LOCAL_HEAT_DAYS = 28  # 热力图看最近几天：4 周，每个星期几正好 4 天
LOCAL_MAX_BARS = 60   # “全部”最多画多少根柱子：按天超过了就按周，按周还超过就按月


def _report_buckets(rng, today, first_day):
    """柱子怎么分：(单位, 第一根柱子的起点, 所有柱子的键, 本地时间 -> 键)。今天按小时，7 天 / 30 天按天；
    全部从最早一条记录那天起，按天不超过 LOCAL_MAX_BARS 根就按天，否则按周（周一起），再多就按月。"""
    if rng == "today":
        return "hour", today, [f"{today.isoformat()}T{h:02d}" for h in range(24)], lambda t: t.strftime("%Y-%m-%dT%H")
    monday = lambda d: d - dt.timedelta(days=d.weekday())  # noqa: E731
    if rng in ("7", "30"):
        start, unit = today - dt.timedelta(days=int(rng) - 1), "day"
    else:
        start = min(first_day or today, today)
        if (today - start).days + 1 <= LOCAL_MAX_BARS:
            unit = "day"
        elif (monday(today) - monday(start)).days // 7 + 1 <= LOCAL_MAX_BARS:
            unit = "week"
        else:
            unit = "month"
    if unit == "day":
        return unit, start, [(start + dt.timedelta(days=i)).isoformat() for i in range((today - start).days + 1)], \
            lambda t: t.date().isoformat()
    if unit == "week":
        start = monday(start)
        n = (monday(today) - start).days // 7 + 1
        return unit, start, [(start + dt.timedelta(days=7 * i)).isoformat() for i in range(n)], \
            lambda t: monday(t.date()).isoformat()
    start = start.replace(day=1)
    keys, y, m = [], start.year, start.month
    while (y, m) <= (today.year, today.month):
        keys.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return unit, start, keys, lambda t: t.strftime("%Y-%m")


def _most(counts):
    """次数最多的那个；一样多时取名字排在前面的。"""
    best = None
    for k in sorted(counts):
        if best is None or counts[k] > counts[best]:
            best = k
    return best


def usage_report(events, rng, now_local):
    """管理面板“本机 Claude Code 消耗”要的汇总，纯计算（tests/shared/local_usage.json，与 Rust 版 local_report::usage_report 一致）。

    events：[(本地时间（不带时区）, 模型, usage, 会话 id, 账号 id 或 None)]，同一条消息已经去过重；now_local：现在的本地时间。
    series / model_series：每根柱子里按账号、按模型的用量；totals：整个范围的合计、会话数、缓存命中率（缓存读取 ÷ 全部输入）；
    accounts / model_totals：明细；heatmap：最近 LOCAL_HEAT_DAYS 天按 星期几（周一是 0）× 钟点 的消息条数，和所选范围无关。"""
    if rng not in LOCAL_RANGES:
        raise CamError("时间范围只能是 today、7、30 或 all")
    today = now_local.date()
    first = min((e[0].date() for e in events), default=None) if rng == "all" else None
    unit, start, keys, key_of = _report_buckets(rng, today, first)
    want = set(keys)
    heat_start = today - dt.timedelta(days=LOCAL_HEAT_DAYS - 1)
    heat = [[0] * 24 for _ in range(7)]
    series, mseries, accs, models, total = {}, {}, {}, {}, _usage_rec()
    sessions, acc_sess, model_sess, acc_models, model_accs = set(), {}, {}, {}, {}
    for t, model, u, sess, owner in events:
        if heat_start <= t.date() <= today:
            heat[t.weekday()][t.hour] += 1
        k = key_of(t)
        if k not in want:
            continue
        cost = message_cost(model, u) or 0.0
        aid, m = owner or "unattributed", model or "unknown"
        for rec in (series.setdefault((k, aid), _usage_rec()), mseries.setdefault((k, m), _usage_rec()),
                    accs.setdefault(aid, _usage_rec()), models.setdefault(m, _usage_rec()), total):
            _usage_add(rec, u, cost)
        sessions.add(sess)
        acc_sess.setdefault(aid, set()).add(sess)
        model_sess.setdefault(m, set()).add(sess)
        acc_models.setdefault(aid, {})[m] = acc_models.get(aid, {}).get(m, 0) + 1
        model_accs.setdefault(m, {})[aid] = model_accs.get(m, {}).get(aid, 0) + 1

    def out(rec):
        return {**rec, "cost_usd": round(rec["cost_usd"], 4)}
    read = total["input"] + total["cache_write"] + total["cache_read"]
    return {
        "range": rng, "unit": unit, "start": start.isoformat(), "buckets": keys,
        "series": [{"bucket": k, "account_id": a, **out(v)} for (k, a), v in sorted(series.items())],
        "model_series": [{"bucket": k, "model": m, **out(v)} for (k, m), v in sorted(mseries.items())],
        "totals": {**out(total), "sessions": len(sessions), "cache_hit": round(total["cache_read"] / read, 4) if read else None},
        "accounts": [{"account_id": a, **out(v), "sessions": len(acc_sess[a]), "top_model": _most(acc_models[a])}
                     for a, v in sorted(accs.items())],
        "model_totals": [{"model": m, **out(v), "sessions": len(model_sess[m]), "top_account": _most(model_accs[m])}
                         for m, v in sorted(models.items())],
        "heatmap": {"metric": "messages", "days": LOCAL_HEAT_DAYS, "start": heat_start.isoformat(), "cells": heat},
    }


def local_report(data, rng, now=None):
    """读本机记录、按切换记录归到账号，交给 usage_report。“全部”读能找到的所有记录（Claude Code 默认只留 30 天）。"""
    if rng not in LOCAL_RANGES:
        raise CamError("时间范围只能是 today、7、30 或 all")
    now = now or dt.datetime.now(dt.timezone.utc)
    since = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) if rng == "all" else now - dt.timedelta(days=max(LOCAL_HEAT_DAYS, 30) + 2)
    owner_of = owner_finder(data)
    events = [(ts.astimezone().replace(tzinfo=None), model, u, sess, owner_of(ts))
              for ts, model, u, sess in local_events(since, sessions=True)]
    return usage_report(events, rng, now.astimezone().replace(tzinfo=None))


WINDOW_SECS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}


def local_window_usage(data, usages, now=None):
    """每个 Claude Code 账号当前额度窗口里，本机记录到的用量和按 API 价折算的金额。

    usages 是 {账号 id: 刚拉到的 usage}。窗口起点 = 重置时间 - 窗口长度（按模型的周额度也是 7 天）。
    界面拿它和接口给的百分比对照，推算整个窗口大约能用多少。返回 {账号 id: {...}}。
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    spans = {}  # 账号 id -> [(名字, 模型名或 None, 起点)]
    for aid, u in usages.items():
        for key, secs in WINDOW_SECS.items():
            r = parse_iso(((u or {}).get(key) or {}).get("resets_at"))
            if r:
                spans.setdefault(aid, []).append((key, None, r - dt.timedelta(seconds=secs)))
        for m in (u or {}).get("models") or []:
            r = parse_iso(m.get("resets_at"))
            if r:
                spans.setdefault(aid, []).append((m["name"], m["name"].lower(), r - dt.timedelta(days=7)))
    if not spans:
        return {}
    owner_of = owner_finder(data)
    out = {aid: {"at": now.isoformat(), "windows": {}} for aid in spans}
    for ts, model, u in local_events(min(start for v in spans.values() for _, _, start in v)):
        aid = owner_of(ts)
        if aid not in spans or ts > now:
            continue
        cost = message_cost(model, u)
        tokens = sum(int(u.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens"))
        for name, family, start in spans[aid]:
            if ts < start or (family and family not in model.lower()):
                continue
            w = out[aid]["windows"].setdefault(name, {"tokens": 0, "cost_usd": 0.0, "messages": 0})
            w["tokens"] += tokens
            w["cost_usd"] += cost or 0.0
            w["messages"] += 1
    for v in out.values():
        for w in v["windows"].values():
            w["cost_usd"] = round(w["cost_usd"], 4)
    return out


# --------------------------------------------------------------------------- 网页版账号

def find_browser():
    env = os.environ.get("CAM_BROWSER")
    if env:
        return env
    cands = []
    if IS_MAC:
        cands = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                 "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
                 "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    elif IS_WIN:
        pf = [os.environ.get(k, "") for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        for base in pf:
            cands += [os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                      os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                      os.path.join(base, "BraveSoftware", "Brave-Browser", "Application", "brave.exe")]
    else:
        for n in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge",
                  "brave-browser"):
            p = shutil.which(n)
            if p:
                cands.append(p)
    for c in cands:
        if c and os.path.exists(c):
            return c
    return None


def open_web_account(store, acc, url=None):
    if acc["kind"] != "claude_web":
        raise CamError("只有网页版账号可以打开浏览器窗口")
    browser = find_browser()
    if not browser:
        raise CamError("没找到 Chrome / Edge / Brave，可用环境变量 CAM_BROWSER 指定浏览器路径")
    prof = os.path.join(store.profiles_dir, acc["id"])
    os.makedirs(prof, exist_ok=True)
    target = url or "https://claude.ai"
    app_mode = (acc.get("manual") or {}).get("app_mode")
    args = [browser, f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check",
            f"--app={target}" if app_mode else target]
    kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL}
    if IS_WIN:
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen(args, **kw)
    return prof


# --------------------------------------------------------------------------- Claude 桌面版
# 登录不在 Claude Code 的钥匙串里，而在桌面版自己的用户数据目录（加密的 oauth 缓存和 Cookie）。
# 每个账号一份目录。第一次打开时在窗口里点一次邮箱；之后切换会退出当前的 Claude，再用那份目录打开。

def default_desktop_user_data():
    env = os.environ.get("CAM_CLAUDE_DESKTOP_DATA")
    if env:
        return env
    if IS_MAC:
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "Claude")
    if IS_WIN:
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "Claude")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "Claude")


def desktop_profile_dir(store, acc):
    if acc.get("desktop_profile") == "default":
        return default_desktop_user_data()
    return os.path.join(store.root, "desktop-profiles", acc["id"])


@contextlib.contextmanager
def desktop_operation_lock(store):
    """与 Rust 共用，覆盖退出、备份、启动和移除；始终先于 accounts.lock 获取。"""
    lock = FileLock(os.path.join(store.root, "desktop-switch.lock"), timeout=0)
    if not lock.try_acquire():
        raise CamError("Claude 桌面版正在切换或移除账号，请稍后重试")
    try:
        yield
    finally:
        lock.release()


def _desktop_has_login(path):
    cfg = os.path.join(path, "config.json")
    if os.path.isfile(cfg):
        try:
            with open(cfg, encoding="utf-8") as f:
                data = json.load(f)
            if any(data.get(k) for k in ("oauth:tokenCache", "oauth:tokenCacheV2", "lastKnownAccountUuid")):
                return True
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
    return any(os.path.isfile(os.path.join(path, name)) and os.path.getsize(os.path.join(path, name)) > 0
               for name in ("Cookies", os.path.join("Network", "Cookies")))


def _desktop_candidates():
    t = os.environ.get("CAM_TEST_DESKTOP_APPS")  # 测试用：桌面版可能装在哪（用系统的路径分隔符隔开，空字符串：哪都没有），不看本机真装着的那份
    if t is not None:
        return [p for p in t.split(os.pathsep) if p]
    if IS_MAC:
        return ["/Applications/Claude.app", os.path.expanduser("~/Applications/Claude.app")]
    if IS_WIN:
        local = os.environ.get("LOCALAPPDATA") or ""
        cands = [os.path.join(local, "Programs", "Claude", "Claude.exe")]
        for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)")):
            if base:
                cands.append(os.path.join(base, "Claude", "Claude.exe"))
        cands += sorted(glob.glob(os.path.join(local, "AnthropicClaude", "app-*", "claude.exe")), reverse=True)
        cands.append(os.path.join(local, "AnthropicClaude", "claude.exe"))
        return cands
    return ["/usr/bin/claude-desktop", "/opt/Claude/claude", "/usr/lib/claude-desktop/claude"]


def _desktop_executable(app):
    return os.path.join(app, "Contents", "MacOS", "Claude") if app.endswith(".app") else app


def _is_desktop_cmd(cmd):
    c = (cmd or "").strip().replace("\\", "/")
    if re.search(r"(?:^|\s)--type(?:=|\s)", c):
        return False  # Electron helper，不把它当成可切换的主进程
    candidates = _desktop_candidates()
    if os.environ.get("CAM_CLAUDE_DESKTOP"):
        candidates.append(os.environ["CAM_CLAUDE_DESKTOP"])
    for app in candidates:
        for executable in (_desktop_executable(app), os.path.realpath(_desktop_executable(app))):
            exe = executable.replace("\\", "/")
            flags = re.IGNORECASE if IS_WIN else 0
            if re.match(r'^"?' + re.escape(exe) + r'"?(?:\s|$)', c, flags):
                return True
    if IS_WIN:
        # 安装版本号不固定；只匹配明确的 Claude 安装目录，不能按 claude.exe 的名字杀进程。
        return bool(re.match(r'^"?[a-z]:/(?:[^"\n]*/)?(?:anthropicclaude/app-[^/]+|'
                             r'program files/windowsapps/anthropicpbc\.claude[^/]+)/claude\.exe"?(?:\s|$)',
                             c, re.IGNORECASE))
    return bool(re.match(r'^"?/[^\n]*?/Claude\.app/Contents/MacOS/Claude"?(?:\s|$)', c)) if IS_MAC else False


def _desktop_profile_from_command(command):
    match = re.search(r'(?:^|\s)--user-data-dir(?:=|\s+)("[^"]+"|\x27[^\x27]+\x27|.*?)(?=\s+--[A-Za-z-]|$)',
                      command or "")
    if not match:
        return None
    path = match.group(1).strip().strip('"\x27')
    return os.path.normcase(os.path.realpath(path)) if path else None


def _desktop_profile_from_files(pid):
    """macOS ps 可能不保留启动参数，用主进程已打开的登录文件核对目录。"""
    try:
        out = subprocess.run(["lsof", "-a", "-p", str(pid), "-Fn"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    profiles = set()
    for line in out.stdout.splitlines():
        if not line.startswith("n/"):
            continue
        path = line[1:]
        markers = _LOGIN_FILES + (os.path.join("Local Storage", "leveldb", "LOCK"), os.path.join("Session Storage", "LOCK"))
        for name in sorted(markers, key=len, reverse=True):
            suffix = os.sep + name
            if path.endswith(suffix):
                profiles.add(os.path.normcase(os.path.realpath(path[:-len(suffix)])))
                break
    return next(iter(profiles)) if len(profiles) == 1 else None


def _desktop_processes():
    """返回 [(pid, profile 或 None)]。查不到进程列表时必须报错，不能当作已退出。"""
    return [(pid, profile) for pid, _, profile in _desktop_scan()]


def _desktop_scan(max_age=0):
    """返回 [(pid, 命令行, profile 或 None)]。查不到进程列表时报错（CamError）。
    max_age：Windows 上可以用几秒内查过的进程表（只有显示状态时这样用；切换、退出、移除都现查）。"""
    if os.environ.get("CAM_DESKTOP_DRY_RUN") == "1":
        return []
    found = []
    try:
        if IS_WIN:
            rows = [(str(pid), f"{exe} {cmd}") for pid, exe, _, cmd, _ in windows_processes(max_age)]
        else:
            out = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, timeout=10)
            if out.returncode != 0:
                raise CamError("无法检测 Claude 桌面版进程，未执行切换或删除；请先确认进程查询权限")
            rows = [tuple(line.strip().split(None, 1)) for line in out.stdout.splitlines()]
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CamError(f"无法检测 Claude 桌面版进程，未执行切换或删除：{e}") from e
    seen = set()
    for parts in rows:
        if len(parts) != 2:
            continue
        pid, cmd = parts
        if _is_desktop_cmd(cmd):
            try:
                pid = int(pid.strip())
            except ValueError:
                continue
            profile = _desktop_profile_from_command(cmd)
            if profile is None and IS_MAC:
                profile = _desktop_profile_cached(pid, cmd)
            seen.add(pid)
            found.append((pid, cmd, profile))
    for key in [k for k in _LSOF_PROFILES if k[0] not in seen]:  # 退出了的进程不再记着
        _LSOF_PROFILES.pop(key, None)
    return found


_LSOF_PROFILES = {}  # (pid, 命令行) -> 数据目录：macOS 上 lsof 要几百毫秒，同一个进程用的目录不会变，查到一次就记着


def _desktop_profile_cached(pid, cmd):
    """_desktop_profile_from_files 的结果按进程记着；没查到的不记（刚启动还没打开登录文件时下次再查）。"""
    key = (pid, cmd)
    if key not in _LSOF_PROFILES:
        profile = _desktop_profile_from_files(pid)
        if profile is None:
            return None
        _LSOF_PROFILES[key] = profile
    return _LSOF_PROFILES[key]


def _desktop_pids():
    return [pid for pid, _ in _desktop_processes()]


# ---- 桌面版的状态（装没装、版本、开着没有、开着的是哪个号、各号本机有没有登录）：只读，给面板、小组件、体检显示用。
# 切换和移除前的判断不走这里，用 _desktop_processes 现查。

def desktop_version_from_path(path):
    """安装路径里带的版本号：Windows 的 AnthropicClaude/app-0.14.10/claude.exe（反斜杠也行）、商店版的 AnthropicPBC.Claude_1.0.734.0_x64__…。
    没有返回 None。规则和 Rust 版 desktop_app::version_from_path 一致（tests/shared/desktop_status.json）。"""
    m = re.search(r"(?:[/\\]app-|anthropic(?:pbc)?\.claude_)(\d+(?:\.\d+)+)", str(path or ""), re.IGNORECASE)
    return m.group(1) if m else None


def _desktop_installed():
    """(安装位置, 版本号)；没装返回 (None, None)。macOS 读 Claude.app 的 Info.plist，Windows 看安装目录名。"""
    app = None
    try:
        app = _find_claude_desktop()
    except CamError:
        return None, None
    if app.endswith(".app"):
        import plistlib  # noqa: PLC0415
        try:
            with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
                v = plistlib.load(f).get("CFBundleShortVersionString")
            return app, str(v) if v else None
        except (OSError, ValueError, AttributeError):
            return app, None
    v = desktop_version_from_path(app)
    if not v and not IS_MAC and not IS_WIN and shutil.which("dpkg-query"):  # Linux 上社区打的 deb 包：版本看包管理器
        v = _run_text(["dpkg-query", "-W", "-f=${Version}", "claude-desktop"], timeout=3).strip() or None
    return app, v


DESKTOP_STATUS_SECS = 20  # 桌面版开着没有：缓存多久（查进程表要几百毫秒，Windows 上一秒多）
_DESKTOP_STATUS = {"t": 0.0, "v": None}
_DESKTOP_STATUS_LOCK = threading.Lock()


def _scan_desktop_status():
    app, version = _desktop_installed()
    try:
        rows = _desktop_scan(max_age=WIN_PROCS_SECS)
        running = bool(rows)
    except CamError:
        rows, running = [], None  # 查不出来
    if not version:  # 商店版不在固定位置：从正在运行的那个程序的路径看
        version = next((v for v in (desktop_version_from_path(cmd) for _, cmd, _ in rows) if v), None)
    profiles = []
    for _, cmd, profile in rows:
        if profile is None and not IS_MAC and "--user-data-dir" not in cmd:
            profile = os.path.normcase(os.path.realpath(default_desktop_user_data()))  # 没带参数就是 Electron 的默认目录
        profiles.append(profile)
    return {"installed": bool(app or rows), "app": app, "version": version, "running": running, "profiles": profiles}


def desktop_app_status(max_age=DESKTOP_STATUS_SECS):
    """{"installed", "app", "version", "running"（None 是查不出来）, "profiles"（开着的实例用的数据目录，看不出的是 None）}。
    缓存 max_age 秒；过期了先给上次的、在后台重查（和 session_count 一样），还没查过和 max_age=0 时当场查。"""
    now = time.monotonic()
    if _DESKTOP_STATUS["v"] is not None and now - _DESKTOP_STATUS["t"] < max_age:
        return _DESKTOP_STATUS["v"]
    if _DESKTOP_STATUS["v"] is None or max_age <= 0:
        _DESKTOP_STATUS.update(t=now, v=_scan_desktop_status())
        return _DESKTOP_STATUS["v"]
    if _DESKTOP_STATUS_LOCK.acquire(blocking=False):
        _DESKTOP_STATUS["t"] = now

        def bg():
            try:
                _DESKTOP_STATUS.update(t=time.monotonic(), v=_scan_desktop_status())
            except Exception:  # noqa: BLE001  查不出来就沿用上次的
                pass
            finally:
                _DESKTOP_STATUS_LOCK.release()
        threading.Thread(target=bg, daemon=True).start()
    return _DESKTOP_STATUS["v"]


# Chromium 的 Cookie 时间从 1601-01-01 起算，单位微秒
_CHROME_EPOCH = 11644473600


def _desktop_cookie_dbs(directory):
    dbs = [os.path.join(directory, "Cookies"), os.path.join(directory, "Network", "Cookies")]
    dbs += sorted(glob.glob(os.path.join(directory, "Partitions", "*", "Cookies")))
    dbs += sorted(glob.glob(os.path.join(directory, "Partitions", "*", "Network", "Cookies")))
    return [db for db in dbs if os.path.isfile(db)]


def _desktop_session_cookies(directory):
    """这个数据目录里 claude.ai 登录 Cookie（sessionKey）的到期时间 [Unix 秒，会话 Cookie 是 0]；一个 Cookie 库都读不了返回 None。
    只读名字、域名和到期时间，不读 Cookie 的值；用只读、不加锁的方式打开（客户端开着也能读，不影响它）。"""
    import sqlite3  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415
    found, readable = [], False
    for db in _desktop_cookie_dbs(directory):
        try:
            con = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1)
            try:
                rows = con.execute("SELECT expires_utc FROM cookies WHERE name = 'sessionKey' AND "
                                   "(host_key = 'claude.ai' OR host_key LIKE '%.claude.ai')").fetchall()
            finally:
                con.close()
        except (sqlite3.Error, ValueError, OSError):
            continue
        readable = True
        found += [max(0, int(r[0] or 0) // 1_000_000 - _CHROME_EPOCH) if r[0] else 0 for r in rows]
    return found if readable else None


def _desktop_token_cache(directory):
    """config.json 里有没有客户端存的登录缓存（只看有没有这一项，不读内容）。"""
    try:
        with open(os.path.join(directory, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return False, False
    if not isinstance(cfg, dict):
        return False, False
    return any(cfg.get(k) for k in ("oauth:tokenCache", "oauth:tokenCacheV2")), bool(cfg.get("lastKnownAccountUuid"))


def desktop_login_state(dir_exists, token_cache, known_account, cookies, cookie_files, now):
    """本机记录里这个桌面号的登录：{"login": yes / expired / no / never / unknown, "expires": Unix 秒或 None}。
    cookies：claude.ai 登录 Cookie（sessionKey）的到期时间列表（0 是会话 Cookie），Cookie 库都读不了或者没有是 None；
    cookie_files：目录里有没有 Cookie 库文件。
    yes：有没过期的登录 Cookie，或者有客户端的登录缓存；expired：登录 Cookie 都过期了；
    no：Cookie 库读得到但没有登录 Cookie，或者记着上次登录的账号；never：目录还没有、或者里面还没有 Cookie 库（第一次打开时要登录）；
    unknown：有 Cookie 库但读不了。只是本机记录：服务端那边作废了的登录这里看不出来。
    规则和 Rust 版 desktop_app::login_state 一致（tests/shared/desktop_status.json）。"""
    if not dir_exists:
        return {"login": "never", "expires": None}
    live = [c for c in cookies or [] if c == 0 or c > now]
    if live or token_cache:
        dated = [c for c in live if c > 0]
        return {"login": "yes", "expires": max(dated) if dated and not any(c == 0 for c in live) else None}
    if cookies:
        return {"login": "expired", "expires": max(cookies)}
    if cookies is not None or known_account:
        return {"login": "no", "expires": None}
    return {"login": "unknown" if cookie_files else "never", "expires": None}


_DESKTOP_LOGIN = {}  # 数据目录 -> (查的时间, 结果)：菜单栏流式模式每 0.25 秒画一帧，不用每帧都读 Cookie 库


def desktop_login(store, acc, now=None, max_age=DESKTOP_STATUS_SECS):
    """这个桌面号本机记录里的登录（desktop_login_state 的结果，expires 换成时间文字），缓存 max_age 秒。只读文件，不碰登录。"""
    directory = desktop_profile_dir(store, acc)
    hit = _DESKTOP_LOGIN.get(directory)
    if hit and max_age > 0 and now is None and time.monotonic() - hit[0] < max_age:
        return hit[1]
    res = _desktop_login_now(directory, now)
    _DESKTOP_LOGIN[directory] = (time.monotonic(), res)
    return res


def _desktop_login_now(directory, now=None):
    """desktop_login 不看缓存的那一次。"""
    exists = os.path.isdir(directory)
    token, known = _desktop_token_cache(directory) if exists else (False, False)
    st = desktop_login_state(exists, token, known, _desktop_session_cookies(directory) if exists else None,
                             exists and bool(_desktop_cookie_dbs(directory)), int(time.time() if now is None else now))
    exp = st["expires"]
    return {"login": st["login"],
            "login_expires": dt.datetime.fromtimestamp(exp, dt.timezone.utc).isoformat() if exp else None}


def desktop_view(store, data, max_age=DESKTOP_STATUS_SECS):
    """面板、小组件、体检看的桌面版状态：({"installed", "version", "running", "account", "known"}, {账号 id: {"running", "login", "login_expires"}})。
    account：开着的实例用的是哪个桌面号；known：开着的实例都看得出用的哪个目录。没有桌面号时返回 (None, {})，不去查进程。"""
    desk = [a for a in data.get("accounts") or [] if a.get("kind") == "claude_desktop"]
    if not desk:
        return None, {}
    st = desktop_app_status(max_age)
    profiles = st["profiles"]
    per = {}
    running_ids = []
    for a in desk:
        key = os.path.normcase(os.path.realpath(desktop_profile_dir(store, a)))
        on = key in profiles
        if on:
            running_ids.append(a["id"])
        per[a["id"]] = dict(desktop_login(store, a, max_age=max_age), running=on)
    app = {"installed": st["installed"], "version": st["version"], "running": st["running"],
           "account": running_ids[0] if len(running_ids) == 1 else None,
           "known": bool(profiles) and None not in profiles}
    return app, per


def _find_claude_desktop():
    env = os.environ.get("CAM_CLAUDE_DESKTOP")
    if env:
        if os.path.exists(env):
            return env
        raise CamError(f"CAM_CLAUDE_DESKTOP 指向的文件不存在：{env}")
    for c in _desktop_candidates():
        if c and os.path.exists(c):
            return c
    raise CamError("没找到 Claude 桌面版。请先安装 Claude，再切换。")


def _quit_claude_desktop():
    if not _desktop_pids():
        return
    try:
        if IS_MAC:
            subprocess.run(["osascript", "-e", 'tell application "Claude" to quit'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=True)
        else:
            for pid in _desktop_pids():
                cmd = ["taskkill", "/PID", str(pid)] if IS_WIN else ["kill", str(pid)]
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=True, **NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        raise CamError(f"无法正常退出 Claude 桌面版，请手动退出后重试：{e}") from e
    deadline = time.time() + 8
    while _desktop_pids():
        if time.time() > deadline:
            raise CamError("Claude 桌面版还在运行。请先手动退出它，再切换，否则会继续用原来的登录。")
        time.sleep(0.25)


def _launch_claude_desktop(app, directory):
    arg = f"--user-data-dir={directory}"
    if IS_MAC and app.endswith(".app"):
        cmd = ["open", "-n", "-a", app, "--args", arg]
    else:
        cmd = [app, arg]
    kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL}
    if IS_WIN:
        kw["creationflags"] = 0x00000008 | 0x00000200
    else:
        kw["start_new_session"] = True
    try:
        launcher = subprocess.Popen(cmd, **kw)
        is_open = IS_MAC and app.endswith(".app")
        if is_open and launcher.wait(timeout=15) != 0:
            raise CamError("macOS 没能启动 Claude 桌面版")
        expected = os.path.normcase(os.path.realpath(directory))
        deadline = time.monotonic() + 10
        verified_since = None
        while True:
            status = launcher.poll()
            if status is not None and (status != 0 or not is_open):
                raise CamError(f"Claude 桌面版启动后退出（状态 {status}）")
            processes = _desktop_processes()
            now = time.monotonic()
            if processes and all(profile == expected for _, profile in processes):
                if verified_since is None:
                    verified_since = now
                elif now - verified_since >= 0.5:
                    return
            else:
                verified_since = None
            if now >= deadline:
                raise CamError("未能确认 Claude 桌面版使用了目标登录目录，请手动检查后重试")
            time.sleep(0.2)
    except (OSError, subprocess.SubprocessError) as e:
        raise CamError(f"无法启动 Claude 桌面版：{e}") from e


def _remember_desktop(store, acc_id):
    with store.lock():
        data = store.load()
        acc = find_account(data, acc_id)
        data.setdefault("active", {})["claude_desktop"] = acc["id"]
        acc["last_switched_at"] = now_iso()
        store.save(data)


_LOGIN_FILES = ("config.json", "config.json.journal", "config.json-wal", "config.json-shm",
                "Cookies", "Cookies-journal", "Cookies-wal", "Cookies-shm",
                "Local State", "Preferences", os.path.join("Network", "Cookies"), os.path.join("Network", "Cookies-journal"),
                os.path.join("Network", "Cookies-wal"), os.path.join("Network", "Cookies-shm"))


def _backup_desktop_login(store, directory):
    """只备份登录文件。对话和虚拟机留在原目录，不整份拷走，也不写进别的号。"""
    if not os.path.isdir(directory):
        return
    dest = store.new_backup_dir("before-desktop")
    for name in _LOGIN_FILES:
        src = os.path.join(directory, name)
        if os.path.isfile(src):
            dst = os.path.join(dest, name)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            os.chmod(dst, 0o600)
    store.prune_backups()


def _leaving_desktop_profile(store, data, processes):
    profiles = {profile for _, profile in processes}
    if None in profiles or len(profiles) > 1:
        raise CamError("无法确认正在运行的 Claude 桌面版登录目录，请先手动退出 Claude 再切换")
    if profiles:
        return next(iter(profiles))
    cur = (data.get("active") or {}).get("claude_desktop")
    if cur:
        try:
            acc = find_account(data, cur)
            if acc.get("kind") == "claude_desktop":
                return desktop_profile_dir(store, acc)
        except CamError:
            pass
    return default_desktop_user_data()


def _restore_desktop_active(store, profile):
    """回退后只标记已验证的目录；无法恢复或未绑定的目录不假装仍是旧账号。"""
    with store.lock():
        data = store.load()
        expected = os.path.normcase(os.path.realpath(profile)) if profile else None
        current = next((a for a in data["accounts"] if a.get("kind") == "claude_desktop" and expected is not None
                        and os.path.normcase(os.path.realpath(desktop_profile_dir(store, a))) == expected), None)
        data["active"]["claude_desktop"] = current["id"] if current else None
        store.save(data)


def open_desktop_account(store, acc):
    with desktop_operation_lock(store):
        return _open_desktop_account_locked(store, acc)


def _open_desktop_account_locked(store, acc):
    """正常退出、备份，再启动并核验目标目录；成功后才更新 active。"""
    # 获取桌面锁后重读，防止排队期间账号已被另一个进程删除或更改。
    acc = find_account(store.load(), acc["id"])
    if acc.get("kind") != "claude_desktop":
        raise CamError("只有 Claude 桌面版账号可以这样切换")
    directory = desktop_profile_dir(store, acc)
    dry = os.environ.get("CAM_DESKTOP_DRY_RUN") == "1"
    data = store.load()
    processes = [] if dry else _desktop_processes()
    previous = _leaving_desktop_profile(store, data, processes)
    existed = os.path.isdir(directory)
    os.makedirs(directory, exist_ok=True)
    # 只收紧我们自己建的目录。绑定“当前已登录”时目录是 Claude 自己的，不改权限。
    if not existed or directory.startswith(store.root + os.sep):
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    label = acc.get("label") or "未命名"
    fresh = not _desktop_has_login(directory)
    msg = f"已切换到 {label}。每个号的登录和对话都留在自己的目录里，不会覆盖别的号，也不会动 Claude Code 的项目和会话。"
    if fresh:
        msg += "这个配置还没登录过，请在窗口里点一次邮箱。登录有效期间可直接切换；失效后需要重新登录。"
    if dry:
        _backup_desktop_login(store, previous)
        _remember_desktop(store, acc["id"])
        return msg
    app = _find_claude_desktop()
    _quit_claude_desktop()
    try:
        _backup_desktop_login(store, previous)
        _launch_claude_desktop(app, directory)
        _remember_desktop(store, acc["id"])
    except Exception as e:
        recovered = False
        try:
            _quit_claude_desktop()
            _launch_claude_desktop(app, previous)
            recovered = True
            recovery = "已重新打开原来的登录目录。"
        except Exception as rollback_error:
            recovery = f"也没能重新打开原来的登录目录，请手动打开 Claude。恢复失败：{rollback_error}。"
        try:
            _restore_desktop_active(store, previous if recovered else None)
        except Exception as state_error:
            recovery += f"当前账号记录无法保存：{state_error}。"
        raise CamError(f"没能打开 {label}。{recovery}原来的登录和对话都还在。{e}") from e
    return msg


# --------------------------------------------------------------------------- 对外视图

PUBLIC_FIELDS = ("id", "kind", "label", "email", "plan", "org_name", "rate_limit_tier", "manual", "usage",
                 "created_at", "last_switched_at", "auto", "desktop_profile", "usage_days")


def days_left(acc, today=None):
    """手动填的到期日优先；没填时用接口返回的订阅到期时间（换算成本地日期）。"""
    manual = (acc.get("manual") or {}).get("expires_at")
    if isinstance(manual, str) and manual:
        d = parse_day(manual)
    else:
        t = parse_iso((acc.get("auto") or {}).get("subscription_expires_at"))
        d = t.astimezone().date() if t else None
    if not d:
        return None
    return (d - (today or dt.date.today())).days


# ---- 登录本身的有效期：Claude Code 登录时存下 refreshTokenExpiresAt（约 30 天），续 access token 时只取新旧两个里更早的，
# 不会往后延，到期只能重新登录（/login 或 cam login 名字）。Claude Code 只在剩 3 天以内提醒正在用的号；cam 每个号都看
LOGIN_SOON_DAYS = 7  # 登录还剩这么多天以内：账号标“注意”
LOGIN_ALERT_DAYS = 3  # 还剩这么多天以内发一次通知，剩 1 天再发一次，到期了再发一次
DAY_MS = 86400000
LOGIN_EXP_MIN_MS = 1735689600000  # 2025-01-01（UTC）：比这早的不是真的到期时间。和 Claude Code 的判断一样，另外不超过 10 年后
LOGIN_EXPIRY_ADVICE = "Anthropic 规定每次登录大约 30 天有效，Claude Code 自动续期不会延长它，到期只能重新登录。"


def login_exp_valid(v, now=None):
    """refreshTokenExpiresAt 是不是一个像样的到期时间（毫秒）：数字，2025 年以后、10 年以内。和 Claude Code 的判断一致。"""
    now = time.time() if now is None else now
    return (not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
            and LOGIN_EXP_MIN_MS <= v <= now * 1000 + 3650 * DAY_MS)


def login_expiry_ms(ob, now=None):
    """这份登录什么时候到期（毫秒）。没有这一项（老版本 Claude Code 存的），或者 access token 比它还晚 3 天以上才过期
    （Claude Code 这时也不提醒）：None。"""
    ob = ob if isinstance(ob, dict) else {}
    v = ob.get("refreshTokenExpiresAt")
    if not login_exp_valid(v, now):
        return None
    exp = ob.get("expiresAt")
    if not isinstance(exp, bool) and isinstance(exp, (int, float)) and exp > v + 3 * DAY_MS:
        return None
    return int(v)


def login_days(exp_ms, now=None):
    """离登录到期还有几天，向上取整（和 Claude Code 的“expires in N days”一样）；已经到期是 0。"""
    now = time.time() if now is None else now
    left = exp_ms - now * 1000
    return 0 if left <= 0 else math.ceil(left / DAY_MS)


def login_until_text(exp_ms):
    """到期时间给人看：12月15日 23:37（本地时间）。"""
    t = dt.datetime.fromtimestamp(exp_ms / 1000, dt.timezone.utc).astimezone()
    return f"{t.month}月{t.day}日 {t:%H:%M}"


def renewed_login_expiry(old_ob, tok, now=None):
    """续 access token 之后这份登录的到期时间：和 Claude Code 一样取原来的和接口新给的里更早的那个，
    原来没有（或不像样）就还是没有。返回毫秒或 None。"""
    now = time.time() if now is None else now
    old = (old_ob or {}).get("refreshTokenExpiresAt")
    if not login_exp_valid(old, now):
        return None
    sec = (tok or {}).get("refresh_token_expires_in")
    new = int((now + sec) * 1000) if not isinstance(sec, bool) and isinstance(sec, (int, float)) and math.isfinite(sec) else None
    if new is None or not login_exp_valid(new, now):
        return int(old)
    return int(min(old, new))


def set_renewed_login_expiry(ob, tok):
    """续过 access token 的 oauth 块（ob 里还是原来的 refreshTokenExpiresAt）改成续后的到期时间，见 renewed_login_expiry。"""
    rexp = renewed_login_expiry(ob, tok)
    if rexp is None:
        ob.pop("refreshTokenExpiresAt", None)
    else:
        ob["refreshTokenExpiresAt"] = rexp


def with_login_expiry(store, data, now=None):
    """data 的副本：每个 Claude Code 号带上 login_expires_at（毫秒，没有是 None）和 login_days_left（见 login_days）。
    数据在各号保存的登录里（secrets），提醒和账号状态要用，accounts.json 里不存。"""
    accs = []
    for a in data.get("accounts") or []:
        if a.get("kind") == "claude_code":
            ms = login_expiry_ms(store.load_secret(a["id"]).get("claudeAiOauth"), now)
            a = dict(a, login_expires_at=ms, login_days_left=None if ms is None else login_days(ms, now))
        accs.append(a)
    return dict(data, accounts=accs)


HEALTH_LEVELS = ("ok", "info", "warn", "error")
HEALTH_LABEL = {"ok": "正常", "info": "正常", "warn": "注意", "error": "异常"}
HEALTH_TEXT = {  # kind → (level, 一句话, 怎么办)。规则和 Rust 版 api::account_health 一致（tests/shared/health.json）
    "no_credentials": ("error", "没有保存可用的凭据", "终端运行 cam login 名字 用这个账号登录一次（会先存好当前号）；已经在 claude 里 /login 过的话点“导入当前登录”。"),
    "wrong_owner": ("error", "保存的登录实际属于别的账号", "可能被旧的 claude 会话覆盖了。用这个账号重新登录 Claude Code 后导入，会自动修正。"),
    "login_invalid": ("error", "登录已失效，无法续期", "用这个账号在 Claude Code 里重新登录一次（/login），会自动保存。在那之前切换到它也用不了。"),
    "session_invalid": ("error", "sessionKey 已失效", "在浏览器里重新登录 claude.ai，复制新的 sessionKey 填到“编辑”里。"),
    "key_invalid": ("error", "API Key 无效或没有填写", "在“编辑”里换一个有效的 Key。"),
    "pending_login": ("info", "有一份更新的登录暂存着，还没核对", "切换到这个账号时会核对并用上；正在运行的 claude 会话退出后点“刷新”也会处理。不用重新登录。"),
    "stale": ("info", "用量没更新：登录过期了，后台不替不常用的账号续登录", "点“刷新”会续一次；切换到这个账号时也会自动续。"),
    "live_expired": ("info", "用量没更新：当前登录的 access token 过期了，等 Claude Code 自己续", "在 claude 里发一句话它就会续上；cam 不碰当前正在用的登录。"),
    "network": ("warn", "用量暂时拿不到（网络或服务问题）", "稍后再刷新；和账号本身无关，不影响切换。"),
    "usage_error": ("warn", "用量获取失败", "稍后再刷新；持续出现请把错误信息发给作者。"),
    "forbidden": ("error", "访问被拒绝（HTTP 403）",
                  "可能是账号或组织被停用、所在地区不支持，或者网络出口被拦。用这个号在浏览器登录 claude.ai 看有没有提示；"
                  "出事时的出口和本机环境已经记下（账号详情、导出诊断）。"),
    "expired": ("warn", "订阅已过期", "续费后在“编辑”里改到期日；没续的话这个号可能已经降级为免费版。"),
    # 怎么办放在前面：菜单栏 / 托盘子菜单里这一句只放得下前 80 个字
    "login_expiring": ("warn", "登录快到期了，到期后要重新登录",
                       "到期前用这个号重新登录一次：菜单栏 / 托盘里点这个号的“重新登录”，或终端运行 cam login 名字"
                       "（只更新这个号，现在在用的登录不动）；正在用的号也可以直接在 claude 里 /login。" + LOGIN_EXPIRY_ADVICE),
    "login_expired": ("error", "登录到期了，要重新登录",
                      "用这个号重新登录一次：菜单栏 / 托盘里点这个号的“重新登录”，或终端运行 cam login 名字"
                      "（只更新这个号，现在在用的登录不动）。在那之前切换到它也用不了。" + LOGIN_EXPIRY_ADVICE),
}


# 出了事之后一步步怎么办（账号详情里列成 1、2、3；菜单里放不下，还是用上面那一句）。只有这两种有：号可能是被停用了。
# 申诉入口对着 Anthropic 帮助中心《Safeguards warnings and appeals》核过（2026-12-09）：用被停用的号登录 claude.ai，
# 打开 claude.ai/restricted 填申诉表，要登录着才看得到；组织被暂停在同一页点 Request a review；回复比平时慢。
# 那篇说明没有列申诉要准备什么材料，这里也不编。和 Rust 版 health_steps 一致（tests/shared/health.json 的 steps）
APPEAL_URL = "https://claude.ai/restricted"
APPEAL_DOC_URL = "https://support.claude.com/en/articles/8241253-safeguards-warnings-and-appeals"
HEALTH_STEPS = {
    "login_invalid": (
        "先重新登录一次：终端运行 cam login 名字；正在用的号也可以直接在 claude 里 /login。大多数时候只是登录过期了，登上就好。",
        "登录时网页说账号被停用、登不上：用这个号在浏览器登录 claude.ai，再打开 claude.ai/restricted 看情况；觉得停用有误，在那一页填申诉表（要登录着才看得到）。",
        "这个号不打算用了：点“移除”。它是当前登录的号也能移除，会先退出它的登录。",
    ),
    "forbidden": (
        "先分清是哪一种：账号或组织被停用，出口在不支持的地区，还是这台电脑的网络出口被拦。用这个号在浏览器登录 claude.ai，再打开 claude.ai/restricted。",
        "那一页写着账号被停用：觉得有误就在那一页填申诉表（要登录着才看得到）；写的是组织被暂停，点那个组织的“Request a review”。Anthropic 说明过现在回复比平时慢。这个号的详情里记着出事时间和当时的出口，填的时候可以对着写。",
        "网页里一切正常：多半是网络出口的问题。到“环境”页看出口地区，换个网络后回来点“刷新”。",
        "这个号不打算用了：点“移除”。它是当前登录的号也能移除，会先退出它的登录。",
    ),
}


# 申诉怎么写（cam appeal 名字、面板账号详情里的“写申诉…”）。Anthropic 的申诉不是发邮件：用被停用的号登录 claude.ai，
# 在 claude.ai/restricted 填表（上面的 APPEAL_URL）。表要登录着才看得到，这里核对不了它有哪几格；照用户分享的写法是两格：
# What do you use your account for? 和 Anything else we should know?，页面上不一样时以页面为准。
# cam 把这两格的英文写好，每句带中文意思。只写两类内容：人自己勾的（用途、实际情况，真假由勾的人负责）和 cam 自己记着的事实
# （这个号是这台电脑上 Claude Code 用的号、哪天出的事）。别的一概不编：不替人说在哪个国家、用没用过代理、有没有违规。
APPEAL_FIELDS = (("use", "What do you use your account for?", "你用这个号做什么"),
                 ("more", "Anything else we should know?", "还有什么要说明的"))
APPEAL_PURPOSES = (("work", "for my work", "工作上用"), ("study", "for my studies", "学习上用"),
                   ("personal", "for my personal projects", "做个人项目用"), ("research", "for research", "做研究用"))
APPEAL_TASKS = (("code", "programming", "写代码"), ("docs", "writing documents", "写文档"), ("lookup", "research", "查资料"),
                ("translate", "translation", "翻译"), ("data", "data analysis", "分析数据"))
APPEAL_FACTS = (("only_me", "I am the only person who uses this account.", "这个号只有我一个人在用。"),
                ("travel", "Around that time I was travelling, so I was on a different network than usual.", "那段时间我在外地，用的不是平时的网络。"),
                ("vpn", "I sometimes connect through a company network or a VPN, so my IP address can change.", "我有时通过公司网络或 VPN 上网，IP 地址会变。"),
                ("policy", "I have read the Usage Policy and I believe my use is consistent with it.", "我看过使用政策，认为自己的用法符合它。"))
APPEAL_WHAT = {"login_invalid": ("the sign-in for this account on my computer stopped working", "这个号在我电脑上的登录失效了"),
               "forbidden": ("requests from this account started to be refused (HTTP 403)", "这个号的请求开始被拒绝（HTTP 403）")}
APPEAL_USE_BLANK = ("[describe what you use Claude for]", "【这里写你实际用它做什么】")
APPEAL_NOTE_MAX = 600
APPEAL_STEPS = (
    "用这个号登录 claude.ai（号被停用了也能登录），再打开 claude.ai/restricted。",
    "页面上哪一格问什么，就把对应的那段英文贴进去。格子和这里写的不一样时，以页面上的为准。",
    "提交以后等邮件回复。Anthropic 说明过现在回复比平时慢。",
)
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")


def _en_list(xs):
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]


def appeal_draft(data, key, opts=None):
    """申诉表两格的草稿：{"account", "fields": [{"key", "label", "label_zh", "en", "zh"}], "needs_input"（用途还空着）,
    "incident"（用到的那次出事：{"at", "kind"}）, "options"（能勾的：purposes / tasks / facts，每个 {"key", "zh"}）,
    "picked", "steps", "url", "doc"}。opts：{"purpose", "tasks": [], "facts": [], "note"}，不认识的忽略。不含任何密钥。"""
    acc = find_account(data, key)
    if acc.get("kind") == "api":
        raise CamError("API Key 的号不走 claude.ai 的申诉表：到 Anthropic Console（console.anthropic.com）里看账号状态、联系支持")
    o = opts if isinstance(opts, dict) else {}
    as_list = lambda v: v if isinstance(v, list) else []  # noqa: E731
    purpose = next((x for x in APPEAL_PURPOSES if x[0] == o.get("purpose")), None)
    tasks = [x for x in APPEAL_TASKS if x[0] in as_list(o.get("tasks"))]
    facts = [x for x in APPEAL_FACTS if x[0] in as_list(o.get("facts"))]
    note = " ".join(str(o.get("note") or "").split())[:APPEAL_NOTE_MAX]
    # 第 1 格：用途。没勾的时候留一个一眼看得出要改的空
    if purpose or tasks:
        use_en = "I use Claude" + (" " + purpose[1] if purpose else "") + (", mainly for " + _en_list([t[1] for t in tasks]) if tasks else "") + "."
        use_zh = "我" + (purpose[2] if purpose else "用") + " Claude" + ("，主要是" + "、".join(t[2] for t in tasks) if tasks else "") + "。"
    else:
        use_en, use_zh = f"I use Claude for {APPEAL_USE_BLANK[0]}.", f"我用 Claude 来{APPEAL_USE_BLANK[1]}。"
    switched = any(e.get("id") == acc["id"] for e in data.get("switch_log") or [])
    if acc.get("kind") == "claude_code" and (switched or acc.get("last_switched_at") or (data.get("active") or {}).get("claude_code") == acc["id"]):
        use_en += " I use this account with Claude Code on my computer."  # cam 记着的：这台电脑上的 Claude Code 登录过这个号
        use_zh += "这个号我在自己电脑上的 Claude Code 里用。"
    # 第 2 格：请求复核 + 哪天出的事（cam 记的）+ 人勾的实际情况 + 人自己补的一句
    more_en = ["I would like to ask for a review of my account. I believe it may have been disabled by mistake."]
    more_zh = ["想请你们复核一下我的账号，我认为它可能是被误停用的。"]
    inc = next((i for i in acc.get("incidents") or [] if isinstance(i, dict) and i.get("kind") in APPEAL_WHAT and parse_iso(i.get("at"))), None)
    if inc:
        at = parse_iso(inc["at"]).astimezone(dt.timezone.utc)
        more_en.append(f"On {_MONTHS[at.month - 1]} {at.day}, {at.year} (UTC), {APPEAL_WHAT[inc['kind']][0]}.")
        more_zh.append(f"{at.year} 年 {at.month} 月 {at.day} 日（UTC），{APPEAL_WHAT[inc['kind']][1]}。")
    more_en += [f[1] for f in facts]
    more_zh += [f[2] for f in facts]
    if note:
        more_en.append(note)
        more_zh.append(f"（你补的这句原样放进去：{note}）")
    more_en.append("If any particular activity raised concerns, please let me know and I will be glad to explain or provide more details. Thank you for your time.")
    more_zh.append("如果是哪项具体的使用引起了疑问，请告诉我，我愿意说明或补充材料。谢谢。")
    texts = {"use": (use_en, use_zh), "more": (" ".join(more_en), "".join(more_zh))}
    return {"account": acc["label"],
            "fields": [{"key": k, "label": en, "label_zh": zh, "en": texts[k][0], "zh": texts[k][1]} for k, en, zh in APPEAL_FIELDS],
            "needs_input": not (purpose or tasks),
            "incident": {"at": inc["at"], "kind": inc["kind"]} if inc else None,
            "options": {"purposes": [{"key": k, "zh": zh} for k, _, zh in APPEAL_PURPOSES],
                        "tasks": [{"key": k, "zh": zh} for k, _, zh in APPEAL_TASKS],
                        "facts": [{"key": k, "zh": zh} for k, _, zh in APPEAL_FACTS]},
            "picked": {"purpose": purpose[0] if purpose else None, "tasks": [t[0] for t in tasks], "facts": [f[0] for f in facts], "note": note},
            "steps": list(APPEAL_STEPS), "url": APPEAL_URL, "doc": APPEAL_DOC_URL}


def appeal_text(d):
    """命令行里怎么显示这份草稿。"""
    L = [f"申诉怎么写 · {d['account']}", "只是草稿：提交前自己看一遍，只留符合实际的话。"]
    for i, f in enumerate(d["fields"], 1):
        L += ["", f"第 {i} 格  {f['label']}（{f['label_zh']}）", f["en"], f"  中文意思：{f['zh']}"]
    if d["needs_input"]:
        L += ["", f"第 1 格还空着用途：把 {APPEAL_USE_BLANK[0]} 换成你的实际用途，或者加 --purpose / --task 让 cam 写"]
    L += ["", "怎么提交"] + [f"  {i}. {t}" for i, t in enumerate(d["steps"], 1)]
    L += ["", f"申诉表：{d['url']}", f"Anthropic 的说明（英文）：{d['doc']}"]
    return "\n".join(L)


def cmd_appeal(store, args):
    """cam appeal 名字 [--purpose …] [--task …] [--fact …] [--note …] [--json]：把申诉表两格的英文写好，只打印，不提交。"""
    d = appeal_draft(store.load(), args.account, {"purpose": args.purpose, "tasks": args.task or [], "facts": args.fact or [], "note": args.note})
    print(json.dumps(d, ensure_ascii=False, indent=2) if args.json else appeal_text(d))
    return 0


def _health_kind_of_error(kind, err):
    """把用量报错归类成健康问题的种类；None 表示这不是问题（例如网页号本来就没填 sessionKey）。"""
    if PENDING_HELD in err:  # 排在最前：这句话里可能带着“被服务端拒绝”，但结论还没下
        return "pending_login"
    if "实际属于" in err:
        return "wrong_owner"
    if "没有保存凭据" in err:
        return "no_credentials"
    if "等 Claude Code 自己续" in err:
        return "live_expired"
    if "登录已失效" in err or "没有 refresh token" in err:
        return "login_invalid"
    if "未填写 sessionKey" in err:
        return None
    if "sessionKey 已过期或无效" in err:
        return "session_invalid"
    if "没有填写 API Key" in err:
        return "key_invalid"
    if "后台不会替它续登录" in err:
        return "stale"
    if any(k in err for k in ("人机验证", "网络错误", "续登录失败", "HTTP 5", "HTTP 429")):
        return "network"
    if "HTTP 403" in err and "scope" not in err.lower():
        # 服务端不让这个号用：账号或组织被停用、地区不支持、出口被拦。缺权限范围（scope）的老登录报的也是 403，那个不算
        return "forbidden"
    return "usage_error"


def account_health(acc, has_creds, days):
    """账号健康状态 {"level", "label", "issues": [{"kind", "level", "text", "advice", "detail"}]}。只用于显示。
    “登录已失效”“访问被拒绝”这两种的 issue 多一个 steps：一步步怎么办（HEALTH_STEPS）。"""
    kinds = []
    u = acc.get("usage") or {}
    if acc.get("kind") == "claude_code" and not has_creds:
        kinds.append(("no_credentials", None))
    err = u.get("error")
    if err:
        k = _health_kind_of_error(acc.get("kind"), err)
        if k and k not in [x for x, _ in kinds]:
            kinds.append((k, err))
    if acc.get("kind") == "api" and u.get("key_valid") is False and "key_invalid" not in [x for x, _ in kinds]:
        kinds.append(("key_invalid", u.get("key_error")))
    if isinstance(days, int) and days < 0:
        kinds.append(("expired", None))
    # 登录本身的有效期（login_days_left 由 with_login_expiry 算好放在账号上）：到期了就是它，“登录已失效”“过期了没续”不再另说
    ld = acc.get("login_days_left")
    if acc.get("kind") == "claude_code" and isinstance(ld, int) and not isinstance(ld, bool):
        if ld <= 0:
            kinds = [x for x in kinds if x[0] not in ("login_invalid", "stale", "live_expired")] + [("login_expired", None)]
        elif ld <= LOGIN_SOON_DAYS:
            kinds.append(("login_expiring", None))
    issues = []
    for k, detail in kinds:
        level, text, advice = HEALTH_TEXT[k]
        if k == "expired":
            text = f"订阅已过期 {-days} 天"
        elif k == "login_expiring":
            text = f"登录还剩 {ld} 天，到期后要重新登录"
        issues.append({"kind": k, "level": level, "text": text, "advice": advice, "detail": detail})
        if k in HEALTH_STEPS:
            issues[-1]["steps"] = list(HEALTH_STEPS[k])
    level = max((i["level"] for i in issues), key=HEALTH_LEVELS.index, default="ok")
    return {"level": level, "label": HEALTH_LABEL[level], "issues": issues}


def _shown_usage(a):
    """界面上显示的用量：桌面号过了重置时间的窗口不显示（_desktop_usage_view），旧版本误写的不显示。"""
    if a.get("kind") != "claude_desktop":
        return a.get("usage")
    if (a.get("usage") or {}).get("source") not in ("desktop_cache", "desktop_history"):
        return None
    return _desktop_usage_view(a["usage"])


def public_state(store, data):
    risks = [dict(r, points=risk_points(r)) for r in risk_items(data)]  # points：这一条从环境评分里扣几分
    accs = []
    samples = load_usage_samples(store)["accounts"]
    now = time.time()
    active = data["active"].get("claude_code")
    active_desktop = data["active"].get("claude_desktop")
    try:
        desk_app, desk = desktop_view(store, data)
    except Exception:  # noqa: BLE001  桌面版的状态只是显示用，出错不影响别的
        desk_app, desk = None, {}
    for a in data["accounts"]:
        p = {k: a.get(k) for k in PUBLIC_FIELDS}
        legacy_desktop = (a.get("kind") == "claude_desktop" and
                          (a.get("usage") or {}).get("source") not in ("desktop_cache", "desktop_history"))
        if legacy_desktop:
            p["usage"] = None
        elif a.get("kind") == "claude_desktop":
            p["usage"] = _desktop_usage_view(a["usage"])
        if a.get("kind") == "claude_desktop":
            p["desktop"] = desk.get(a["id"])
        p["is_active"] = a["id"] == (active_desktop if a.get("kind") == "claude_desktop" else active)
        # 7 天额度的节奏（按采样点推算什么时候用完）；节奏线的点在 /api/usage-samples
        p["pace"] = usage_pace(samples.get(a["id"]), p["usage"], now) if a.get("kind") in SAMPLE_KINDS else None
        p["days_left"] = days_left(a)
        p["plan_display"] = a.get("plan") or (a.get("manual") or {}).get("plan")
        has_creds, login_ms = False, None
        if a["kind"] == "claude_code":
            ob = store.load_secret(a["id"]).get("claudeAiOauth") or {}
            has_creds, login_ms = bool(ob.get("refreshToken")), login_expiry_ms(ob, now)
        # 登录本身什么时候到期（约 30 天一次，要重新登录）：没有这一项的是老版本 Claude Code 存的，不显示
        p["login_expires_at"] = (dt.datetime.fromtimestamp(login_ms / 1000, dt.timezone.utc).replace(microsecond=0).isoformat()
                                 if login_ms else None)
        p["login_days_left"] = login_days(login_ms, now) if login_ms else None
        p["health"] = account_health(dict(a, usage=None) if legacy_desktop else dict(a, login_days_left=p["login_days_left"]),
                                     has_creds, p["days_left"])
        inc = (a.get("incidents") or [None])[0]  # 上次出问题的现场摘要，面板账号详情直接显示；完整的在“导出诊断”里
        ir, ie = (inc or {}).get("region") or {}, (inc or {}).get("env") or {}
        p["last_incident"] = dict({"at": inc["at"], "text": HEALTH_TEXT.get(inc["kind"], ("", inc["kind"], ""))[1], "loc": ir.get("loc"),
                                   "ip": ir.get("ip"), "org": ir.get("org"), "ip_type": IP_TYPE_NAMES.get(ir.get("ip_type")),
                                   "proxy": bool(ie.get("proxy")), "tunnel": bool(ie.get("tunnel")), "sessions": inc.get("sessions") or 0},
                                  **incident_exit_view(inc)) if inc else None
        p["exits"] = [{"loc": r.get("loc"), "ip": r.get("ip"), "org": r.get("org"), "at": r.get("at"), "times": r.get("times") or 1}
                      for r in (a.get("regions") or [])[:3]]
        # 最近几天用过的出口地区（环境页“各账号”卡）：只有 Claude Code 号记地区
        p["recent_regions"] = account_recent_regions(a) if a["kind"] == "claude_code" else None
        if a["kind"] == "api":
            sec = store.load_secret(a["id"])
            p["api_key_hint"] = mask(sec.get("api_key"))
            p["has_admin_key"] = bool(sec.get("admin_key"))
        if a["kind"] == "claude_web":
            p["has_session_key"] = bool(store.load_secret(a["id"]).get("session_key"))
        accs.append(p)
    # code_stamp：页面看到它变了（后台用新代码重启了）就自己刷新；code_watch：后台会不会自己换新代码，老版本没有这一项
    return {"version": VERSION, "backend": "python", "code_stamp": CODE_STAMP, "code_watch": code_watch_on(), "host": socket.gethostname(),
            "platform": platform.system(), "active": data["active"], "accounts": accs,
            "warning": (data.get("live_mismatch") or data.get("live_unverified") or {}).get("message"),
            "pending_switch": pending_switch_view(data), "region": region_view(data), "risks": risks,
            "risk_score": risk_score(risks), "risk_log": risk_log_view(data), "exit_log": exit_log_view(data), "risk_rules": risk_rules(), "regions": regions_info(), "sessions": sessions_brief(),
            "desktop_app": desk_app, "attention": attention_view(), "generated_at": now_iso()}


_SESSION_CACHE = [0.0, 0]  # [上次数的时间, 个数]
_SESSION_PIDS = []  # 上次数到的 claude 进程，registry_waiting 现读它们的状态用
_SESSION_COUNTING = threading.Lock()  # 后台线程正在数：同一时间只起一个


def _count_sessions(now):
    try:
        procs = running_claude_processes()
        if isinstance(procs, ProcsUnknown):  # 这次没查出来：沿用上次的数
            _SESSION_CACHE[0] = now
            return
        _SESSION_PIDS[:] = [p for p, _ in procs]
        _SESSION_BUSY[0] = claude_activity([p for p, _ in procs], max_age=0)
        try:  # 各会话分开看：几个在回答、几个在等你确认（钩子记的 + 每个会话自己的记录文件和 CPU）
            rows = _session_rows(procs)
            _SESSION_STATES.update(answering=sum(r["state"] == "busy" for r in rows),
                                   waiting=sum(r["state"] == "waiting" for r in rows),
                                   sure=bool(rows) and all(r["state_by"] != "guess" for r in rows))
        except Exception:  # noqa: BLE001  分不开就只说“正在回答”
            _SESSION_STATES.update(answering=None, waiting=0, sure=False)
        _SESSION_CACHE[:] = [now, len(procs)]
    except Exception:  # noqa: BLE001  数不出来就沿用上次的
        _SESSION_CACHE[0] = now


def _count_sessions_bg(now):
    try:
        _count_sessions(now)
    finally:
        _SESSION_COUNTING.release()


def session_count(max_age=20):
    """正在运行的 Claude Code 会话数，给面板和卡片小面板的红绿灯显示用。

    查进程表要几百毫秒（Windows 上要一秒多），所以缓存 max_age 秒。过期了先把上次的数给出去、在后台线程重数，
    不让 /api/state 等它（点开卡片小面板第一下就卡在这上面）；还没数过和 max_age=0 时当场数。
    切换前的判断不走这里，用 running_claude_processes 现查。
    """
    now = time.monotonic()
    last = _SESSION_CACHE[1]
    # 没数过（或要现数）：当场数，放在看缓存新不新之前——有的系统上 monotonic 从进程启动时算起，刚启动那 20 秒里“0.0（没数过）”看着像刚数过。
    # <= 是因为 Windows 的 monotonic 一格 15 毫秒，max_age=0 时两次调用可能在同一格里
    if not _SESSION_CACHE[0] or max_age <= 0:
        _count_sessions(now or 1e-9)
        return _SESSION_CACHE[1]
    if now - _SESSION_CACHE[0] < max_age:
        return last
    if _SESSION_COUNTING.acquire(blocking=False):
        _SESSION_CACHE[0] = now  # 先把时间记上：数的这几百毫秒里再来的请求直接拿旧数，不再起线程
        threading.Thread(target=_count_sessions_bg, args=(now,), daemon=True).start()
    return last


def session_busy():
    """session_count 数到的会话里有没有真的在执行任务的（和 session_count 一起更新，先调它）。
    每个会话的状态都有记录（不是猜的）时只看有没有在回答的：后台挂着的命令吃 CPU 不算。"""
    if _SESSION_STATES.get("sure"):
        return bool(_SESSION_STATES.get("answering"))
    return _SESSION_BUSY[0] or bool(_SESSION_STATES.get("answering"))


def session_counts():
    """session_count 数到的会话里几个在回答、几个在等你确认（和 session_count 一起更新，先调它）：{"answering", "waiting"}。
    answering 是 None 时看不出是哪个在回答（只知道有在执行的）。"""
    answering = _SESSION_STATES.get("answering")
    if not answering and _SESSION_BUSY[0] and not _SESSION_STATES.get("sure"):
        answering = None
    return {"answering": answering, "waiting": _SESSION_STATES.get("waiting") or 0}


def sessions_brief():
    """/api/state 里的 sessions：{"count", "busy", "answering", "waiting", "text"}。"""
    n = session_count()
    busy, c = session_busy(), session_counts()
    return {"count": n, "busy": busy, **c, "text": session_phrase(n, busy, c["answering"], c["waiting"]) if n else ""}


# ---- 本机 Claude Code 是不是真的在执行任务（不只是开着窗口等你输入）：红绿灯只在真执行时闪黄
ACTIVE_WINDOW = 20  # 秒：会话记录文件这么久内写过就算在执行（跑着的时候每条消息、每个工具结果都往里追加；等你输入时不写）
CPU_BUSY = 0.02  # claude 进程和它的子进程这段时间平均占 CPU 超过 2% 就算在执行（算 token、画界面、跑工具）；闲着等输入时接近 0
_SESSION_BUSY = [False]
_SESSION_STATES = {"answering": 0, "waiting": 0, "sure": False}  # 和 _SESSION_CACHE 一起更新：几个在回答、几个在等你确认；
# sure：每个会话的状态都不是猜的（Claude Code 自己记的或钩子记的），这时只看它们，不再按整体 CPU 说“正在回答”
_ACTIVITY = {"t": 0.0, "cpu": None, "busy": False, "rates": {}}  # 上次采样：时间、每个 claude 进程（含子进程）的累计 CPU 秒、结论
_ACTIVITY_LOCK = threading.Lock()


def _cpu_seconds(text):
    """ps 的 cputime 换成秒：macOS 是 m:ss.cc，Linux 是 [d-]hh:mm:ss。"""
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        days = int(d) if d.isdigit() else 0
    total = 0.0
    try:
        for part in text.split(":"):
            total = total * 60 + float(part)
    except ValueError:
        return 0.0
    return days * 86400 + total


def claude_cpu_seconds(pids):
    """每个进程连同它的子孙进程累计用掉的 CPU 秒数 {pid: 秒}。Linux 读 /proc（精确到 10 毫秒），macOS 用 ps；
    Windows 不支持，返回 None。"""
    if IS_WIN:
        return None
    children, cpu = {}, {}
    try:
        if os.path.isdir("/proc/self"):
            tick = os.sysconf("SC_CLK_TCK")
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                try:
                    with open(f"/proc/{pid}/stat") as f:
                        stat = f.read()
                except OSError:
                    continue
                fields = stat[stat.rfind(")") + 2:].split()  # 进程名后面依次是 state ppid … utime stime（第 14、15 个字段）
                if len(fields) < 13:
                    continue
                children.setdefault(int(fields[1]), []).append(int(pid))
                cpu[int(pid)] = (int(fields[11]) + int(fields[12])) / tick
        else:
            r = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,cputime="], capture_output=True, text=True, timeout=10)
            for line in r.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
                    children.setdefault(int(parts[1]), []).append(int(parts[0]))
                    cpu[int(parts[0])] = _cpu_seconds(parts[2])
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    out = {}
    for root in pids:
        total, stack, seen = 0.0, [root], set()
        while stack:
            p = stack.pop()
            if p in seen:
                continue
            seen.add(p)
            total += cpu.get(p, 0.0)
            stack.extend(children.get(p, []))
        out[root] = total
    return out


def transcript_written_ago():
    """本机 Claude Code 会话记录（~/.claude/projects 下的 .jsonl，含子目录）最近一次写入是几秒前；没有记录时 None。"""
    newest, stack = 0.0, [os.path.join(claude_config_dir(), "projects")]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.name.endswith(".jsonl"):
                            newest = max(newest, e.stat().st_mtime)
                    except OSError:
                        pass
        except OSError:
            pass
    return (time.time() - newest) if newest else None


def claude_activity(pids, max_age=5):
    """这些 claude 进程是不是真的在执行任务（不只是开着等你输入）：最近 ACTIVE_WINDOW 秒内往会话记录里写过，或者进程和
    子进程这段时间在吃 CPU。结果缓存 max_age 秒；CPU 占用要两次采样才算得出（只比两次都在的进程），第一次只看记录文件。"""
    now = time.monotonic()
    with _ACTIVITY_LOCK:
        if _ACTIVITY["t"] and now - _ACTIVITY["t"] < max_age:
            return _ACTIVITY["busy"]
        if not pids:
            _ACTIVITY.update(t=now, cpu=None, busy=False, rates={})
            return False
        written = transcript_written_ago()
        cpu, last, dt = claude_cpu_seconds(pids), _ACTIVITY["cpu"], now - _ACTIVITY["t"]
        rate, rates = None, {}
        if cpu is not None and last is not None and dt >= 1:
            rates = {p: max(0.0, cpu[p] - last[p]) / dt for p in cpu if p in last}  # 每个会话各自的（会话页分开看）
            rate = sum(rates.values())
        busy = (written is not None and written < ACTIVE_WINDOW) or (rate is not None and rate > CPU_BUSY)
        _ACTIVITY.update(t=now, cpu=cpu, busy=busy, rates=rates)
        return busy


# ---- Claude Code 在等你确认（权限提示 yes / no）：钩子怎么装、等着的会话怎么看。记事件的那一半（hook_event、cmd_hook、
# ATTENTION_* / HOOK_* 常量）在文件最前面的快路径里
HOOK_MARK = re.compile(r"(cam\.py[\"']? hook|cam_hook\.py[\"']?)$")  # settings.json 里哪条钩子是 cam 装的


def claude_settings_file():
    return os.path.join(claude_config_dir(), "settings.json")


def hook_command(fast=True):
    """钩子里写的命令：用现在这个 python 跑旁边的 cam_hook.py（快入口：用得上编译好的字节码，见那个文件）。

    旁边没有它（单独拷走了 cam.py）或 fast=False 时是 cam.py hook：做的事一样，每次多花一百毫秒左右重新编译。
    """
    cam_py = os.path.abspath(__file__)
    shim = os.path.join(os.path.dirname(cam_py), "cam_hook.py")
    script, tail = (shim, "") if fast and os.path.isfile(shim) else (cam_py, " hook")
    if IS_WIN:
        return f'"{sys.executable}" "{script}"{tail}'
    return f"{shlex.quote(sys.executable)} {shlex.quote(script)}{tail}"


def _is_cam_hook(group):
    if not isinstance(group, dict):
        return False
    return any(isinstance(h, dict) and HOOK_MARK.search(str(h.get("command", ""))) for h in (group.get("hooks") or []))


def _read_settings(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise CamError(f"读不了 {path}：{e}")
    if not isinstance(data, dict):
        raise CamError(f"{path} 不是 JSON 对象")
    return data


def _write_settings(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".cam-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def hooks_status():
    """cam 的钩子装没装：每个事件都有一条指向现在这份代码和 python 的才算装了；有但指向别处（代码搬过家、换了 python）算过期。

    旧版本装的是 cam.py hook，照样能用，只是每次慢一百毫秒左右：算装了，slow 标出来，重新装一次就换成快入口。
    """
    path = claude_settings_file()
    try:
        hooks = _read_settings(path).get("hooks") or {}
    except CamError:
        hooks = {}
    cmd, legacy = hook_command(), hook_command(fast=False)
    have = stale = slow = 0
    for ev in HOOK_EVENTS:
        groups = [g for g in (hooks.get(ev) or []) if _is_cam_hook(g)] if isinstance(hooks, dict) else []
        if groups:
            have += 1
            cmds = [h.get("command") for g in groups for h in g.get("hooks") or [] if isinstance(h, dict)]
            if cmd in cmds:
                continue
            if legacy in cmds:
                slow += 1
            else:
                stale += 1
    return {"installed": have == len(HOOK_EVENTS) and not stale, "partial": 0 < have < len(HOOK_EVENTS), "stale": stale > 0,
            "slow": slow > 0, "settings": path, "command": cmd}


def hooks_install():
    """往 Claude Code 的 settings.json 加 cam 的钩子（别的钩子不动；cam 自己旧的先去掉，所以重复装不会重复）。正在跑的 claude 要重开才加载。"""
    path = claude_settings_file()
    data = _read_settings(path)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    cmd = hook_command()
    for ev in HOOK_EVENTS:
        groups = [g for g in (hooks.get(ev) or []) if not _is_cam_hook(g)]
        groups.append({"hooks": [{"type": "command", "command": cmd, "timeout": 10, "async": True}]})  # async：不让 claude 等它
        hooks[ev] = groups
    data["hooks"] = hooks
    _write_settings(path, data)
    return hooks_status()


def hooks_remove():
    """从 settings.json 去掉 cam 的钩子，别的钩子不动。"""
    path = claude_settings_file()
    data = _read_settings(path)
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        for ev in list(hooks):
            groups = [g for g in (hooks.get(ev) or []) if not _is_cam_hook(g)]
            if groups:
                hooks[ev] = groups
            else:
                del hooks[ev]
        if not hooks:
            del data["hooks"]
        _write_settings(path, data)
    return hooks_status()


def hook_items():
    """体检里“钩子”那一行，装了 cam 的钩子才有。只读 settings.json。

    代码搬过家、换过 python 以后钩子还指着原来的地方：Claude Code 每次工具调用都白起一个跑不起来的命令，
    红绿灯也不闪，别处看不出来。
    """
    st = hooks_status()
    if not (st["installed"] or st["partial"] or st["stale"]):
        return []
    try:
        hooks = _read_settings(st["settings"]).get("hooks") or {}
    except CamError:
        return []
    cmds = sorted({str(h.get("command")) for ev in HOOK_EVENTS for g in (hooks.get(ev) or []) if _is_cam_hook(g)
                   for h in g.get("hooks") or [] if isinstance(h, dict) and HOOK_MARK.search(str(h.get("command", "")))})
    redo = "cam hooks install（重新装一次；正在跑的 claude 要重开才加载）"
    for cmd in cmds:
        try:
            argv = [a.strip('"') for a in shlex.split(cmd, posix=not IS_WIN)]
        except ValueError:
            argv = []
        gone = [a for a in argv[:2] if not (os.path.exists(a) or shutil.which(a))]
        if len(argv) < 2 or gone:
            return [ck("warn", f"Claude Code 的钩子指向的 {gone[0] if gone else cmd} 已经不在了（代码搬过家或换过 python），"
                               "弹权限确认时红绿灯不会闪", redo)]
    if st["partial"]:
        return [ck("warn", "Claude Code 的钩子只装了一部分，等你确认的提示可能记不上或清不掉", redo)]
    if st["stale"]:
        return [ck("info", "Claude Code 的钩子用的是另一份 cam 或另一个 python，能跑：" + "；".join(cmds), "想让它用现在这份：" + redo)]
    if st["slow"]:
        return [ck("info", "Claude Code 的钩子是旧版本装的写法，能用，每次工具调用多花一百毫秒左右", "cam hooks install（重新装一次，换成快入口）")]
    return [ck("ok", "Claude Code 的钩子已装：弹权限确认时红绿灯三盏灯一起闪")]


def attention_view():
    """有没有 Claude Code 会话在等你确认（权限提示）：钩子记下来的，去掉答过的（会话记录在那之后又写了）和过期的；
    没有 claude 进程在跑也不算。再和 Claude Code 自己记的“等你确认”（没装钩子也有，registry_waiting 现读）合起来（attention_merge）。
    两边都现读、不用 session_count 缓存的会话状态：答完确认红绿灯马上停。给红绿灯和面板用：{"count", "text", "since"}，没有就 None。"""
    if not session_count():
        return None
    return attention_merge(_hook_attention(), registry_waiting())


def registry_waiting():
    """上次数到的 claude 进程里，Claude Code 自己记着在等你确认的有几个：现读 <配置目录>/sessions/<pid>.json（几个小文件），
    不等 session_count 的缓存（最多 20 秒前的）。和 Rust 版 sessions::registry_waiting 一致。"""
    return sum(e.get("state") == "waiting" for e in claude_session_registry(list(_SESSION_PIDS)).values())


def attention_merge(hook, waiting):
    """钩子记的（_hook_attention，没有是 None）和 Claude Code 自己记着在等你确认的个数（registry_waiting）合起来：钩子记的不比它少就用钩子的（写得出是哪个工具），
    少了就只写个数。规则和 Rust 版 claude::attention_merge 一致（tests/shared/sessions.json）。"""
    have = (hook or {}).get("count") or 0
    n = max(have, waiting or 0)
    if not n:
        return None
    if hook and have >= n:
        return hook
    return {"count": n, "text": f"{n} 个 Claude Code 会话在等你确认" if n > 1 else "Claude Code 在等你确认",
            "since": (hook or {}).get("since")}


def _hook_attention():
    sessions = _load_attention()["sessions"]
    if not sessions:
        return None
    now, live = time.time(), []
    for s in sessions.values():
        if not isinstance(s, dict):
            continue
        since = float(s.get("since_ts") or 0)
        if now - since > ATTENTION_MAX_AGE:
            continue
        try:  # 提示出现之后会话记录又写了：答过了（工具跑了，或者拒绝的消息进去了）。钩子可能比写文件早一点，放 2 秒
            if os.path.getmtime(s.get("transcript") or "") > since + 2:
                continue
        except OSError:
            pass
        live.append(s)
    if not live:
        return None
    live.sort(key=lambda s: s.get("since_ts") or 0)
    first = live[0]
    what = (first.get("tool") or "") + (f"：{first['what']}" if first.get("what") else "")
    if len(live) > 1:
        text = f"{len(live)} 个 Claude Code 会话在等你确认"
    else:
        text = f"Claude Code 在等你确认 · {what}" if what else "Claude Code 在等你确认"
    return {"count": len(live), "text": text, "since": first.get("since")}


# --------------------------------------------------------------------------- 会话页：这台电脑上正在跑的 Claude Code
# 进程表找出在跑的 claude，对上它的会话记录（钩子记的 pid → 同一个工作目录 → 那个目录里最新的记录文件），再从记录里读出
# 用的模型、聊了几轮、上下文用了多少、按内容估的组成。只读本机文件；只看用量、元数据、工具名和文件路径，消息内容不读出来、
# 不返回、不记日志。规则和 Rust 版 sessions.rs 一致（tests/shared/sessions.json）。

SESSION_BUSY_QUIET = 600  # 秒：钩子说在回答、但这么久记录没写、进程也没吃 CPU（按 Esc 打断时 Stop 不来）就当空闲了
CONTEXT_HIGH, CONTEXT_FULL = 0.70, 0.90  # 上下文用到窗口的这么多：快满了 / 很满
CONTEXT_DEFAULT = 200000  # 认不出的模型按这个算，界面写“约”
# 模型的上下文窗口，按前缀找、前面的先比（具体的写在前面）。来源：Claude API 文档的模型表（2026-11）：
# Fable / Mythos / Opus 5.x / Sonnet 5.x / Haiku 5.5 / Opus 4.6–4.8 / Sonnet 4.6 是 1M，Haiku 4.5、Opus 4.5 及更早、Sonnet 4.5 及更早是 200K
CONTEXT_WINDOWS = (
    ("claude-haiku-4-5", 200000), ("claude-opus-4-5", 200000), ("claude-opus-4-1", 200000), ("claude-sonnet-4-5", 200000),
    ("claude-opus-4-6", 1000000), ("claude-opus-4-7", 1000000), ("claude-opus-4-8", 1000000), ("claude-sonnet-4-6", 1000000),
    ("claude-opus-4", 200000), ("claude-sonnet-4", 200000), ("claude-3", 200000),
    ("claude-fable", 1000000), ("claude-mythos", 1000000), ("claude-opus-5", 1000000), ("claude-sonnet-5", 1000000),
    ("claude-haiku-5", 1000000),
)
IMAGE_TOKENS = 1600  # 一张图按这么多 token 估（文档：1092×1092 的图约 1590）
COMPOSITION_TOP = 60  # 组成里列出占得最多的这么多项
# 你发的消息里这些开头的不算一轮：斜杠命令、命令的输出、打断、! 跑的命令
NOT_PROMPT_PREFIXES = ("<command-", "<local-command-", "[Request interrupted", "<bash-input>", "<bash-stdout>", "<bash-stderr>")
SESSION_STATE_NAMES = {"busy": "在回答", "waiting": "等你确认", "idle": "空闲"}
CONTEXT_HEALTH_NAMES = {"ok": "健康", "high": "快满了", "full": "很满"}


def context_window(model):
    """(上下文窗口大小, 准不准)。带 [1m] 的是 1M；认不出来的按 CONTEXT_DEFAULT 算，准不准为 False（界面写“约”）。"""
    m = (model or "").strip().lower()
    if m.endswith("[1m]"):
        return 1000000, True
    i = m.find("claude-")
    m = m[i:] if i >= 0 else m
    for prefix, size in CONTEXT_WINDOWS:
        if m.startswith(prefix):
            return size, True
    return CONTEXT_DEFAULT, False


def context_health(used, window):
    """上下文用了多少：ok（健康）/ high（快满了）/ full（很满）；算不出来是 None。"""
    if used is None or not window:
        return None
    r = used / window
    return "full" if r >= CONTEXT_FULL else "high" if r >= CONTEXT_HIGH else "ok"


def project_dir_name(cwd):
    """Claude Code 存会话记录的目录名：工作目录里不是英文字母、数字的字符都换成 -。"""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd or "")


def session_state(rec, waiting, written_ago, cpu, now):
    """一个会话现在是 busy（在回答）/ waiting（等你确认）/ idle（空闲）。

    rec 是钩子记的（session-state.json 里这个会话的那条，没有是 None），waiting 是它弹着权限确认，written_ago 是记录文件
    几秒前写过，cpu 是这个 claude 进程连同子进程最近平均占几个核（算不出来是 None）。
    有钩子的记录：在回答 / 空闲以它为准；它说在回答但 SESSION_BUSY_QUIET 秒都没动静、也没吃 CPU，当空闲（被打断了）；
    它说空闲但之后记录又写了，当在回答。没有钩子的：最近 ACTIVE_WINDOW 秒写过记录或在吃 CPU 就算在回答。
    """
    if waiting:
        return "waiting"
    recent = written_ago is not None and written_ago < ACTIVE_WINDOW
    eating = cpu is not None and cpu > CPU_BUSY
    st = rec.get("state") if isinstance(rec, dict) else None
    last = float((rec or {}).get("last_ts") or 0) if st else 0.0
    if st in ("busy", "waiting"):
        quiet = now - last
        if written_ago is not None:
            quiet = min(quiet, written_ago)
        return "busy" if quiet < SESSION_BUSY_QUIET or eating else "idle"
    if st == "idle":
        return "busy" if recent and now - written_ago > last + 5 else "idle"
    return "busy" if recent or eating else "idle"


def _est_tokens(nbytes):
    """估 token：UTF-8 字节数除以 4（向上取整）。英文大致一个词一个多 token，中文一个字不到一个 token，只用来比大小。"""
    return (nbytes + 3) // 4


def _text_bytes(s):
    return len(s.encode("utf-8")) if isinstance(s, str) else 0


def _leaf_bytes(v):
    """工具参数里所有字符串值加起来多少字节（键名不算，数字和真假不算）。"""
    if isinstance(v, str):
        return len(v.encode("utf-8"))
    if isinstance(v, dict):
        return sum(_leaf_bytes(x) for x in v.values())
    if isinstance(v, list):
        return sum(_leaf_bytes(x) for x in v)
    return 0


def _is_prompt(ev):
    """记录里的这一行是不是你发的一条消息（算一轮）：不是工具结果、不是系统塞进来的、不是压缩后的摘要、不是斜杠命令和打断。"""
    msg = ev.get("message")
    if ev.get("type") != "user" or ev.get("isMeta") or ev.get("isCompactSummary") or ev.get("isSidechain") \
            or not isinstance(msg, dict):
        return False
    c = msg.get("content")
    if isinstance(c, str):
        texts, other = [c], False
    elif isinstance(c, list):
        blocks = [b for b in c if isinstance(b, dict)]
        if any(b.get("type") == "tool_result" for b in blocks):
            return False
        texts = [b["text"] for b in blocks if b.get("type") == "text" and isinstance(b.get("text"), str)]
        other = any(b.get("type") == "image" for b in blocks)
    else:
        return False
    if not texts:
        return other
    return not texts[0].lstrip().startswith(NOT_PROMPT_PREFIXES)


def _json_line(raw):
    try:
        ev = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return ev if isinstance(ev, dict) else None


_TS_RE = re.compile(rb'"timestamp": ?"([^"]+)"')
_CWD_RE = re.compile(rb'"cwd": ?"((?:[^"\\]|\\.)*)"')


def _has_kv(raw, key, val):
    """这一行里有没有 "key":val（Claude Code 写的是紧凑的 JSON，冒号后面也认一个空格）。按字节找，不解析。"""
    return (b'"' + key + b'":' + val) in raw or (b'"' + key + b'": ' + val) in raw
_SESSION_META = {}  # 记录文件 -> 读到哪了和读出来的东西（见 _scan_session_meta）
_SESSION_COMP = {}  # 记录文件 -> 从最后一次压缩往后累计的组成（见 _scan_composition）
_SESSION_SCAN_LOCK = threading.Lock()


def _scan_session_meta(path, entry):
    """接着上次读到的地方往下读：几轮、第一条的时间、工作目录、最后几条带用量的回复在哪、最后一次压缩在哪。

    几百 MB 的记录也只在第一次从头扫一遍（每行先按字节找关键字，大多数行不解析），之后只读新追加的。
    """
    st = os.stat(path)
    if entry is None or st.st_size < entry["pos"]:
        entry = {"pos": 0, "size": -1, "mtime": 0.0, "turns": 0, "first_ts": None, "cwd": None, "assist": [],
                 "boundary": None, "turns_at_boundary": 0, "last": None}
    if st.st_size == entry["size"] and st.st_mtime == entry["mtime"]:
        return entry
    stale = time.time() - st.st_mtime > 60
    pos = entry["pos"]
    with open(path, "rb") as f:
        f.seek(pos)
        for raw in f:
            if not raw.endswith(b"\n") and not stale:
                break
            start, pos = pos, pos + len(raw)
            if _has_kv(raw, b"isSidechain", b"true"):
                continue
            if entry["first_ts"] is None:
                m = _TS_RE.search(raw)
                if m:
                    entry["first_ts"] = m.group(1).decode("utf-8", "replace")
            if entry["cwd"] is None:
                m = _CWD_RE.search(raw)
                if m:
                    try:
                        entry["cwd"] = json.loads(b'"' + m.group(1) + b'"')
                    except ValueError:
                        pass
            if b'"compact_boundary"' in raw:
                ev = _json_line(raw)
                if ev and ev.get("type") == "system" and ev.get("subtype") == "compact_boundary":
                    entry["boundary"], entry["turns_at_boundary"] = start, entry["turns"]
                continue
            if _has_kv(raw, b"type", b'"assistant"') and b'"usage"' in raw:
                entry["assist"] = (entry["assist"] + [(start, len(raw))])[-6:]
                continue
            if _has_kv(raw, b"type", b'"user"') and b'"tool_result"' not in raw:
                ev = _json_line(raw)
                if ev and _is_prompt(ev):
                    entry["turns"] += 1
    entry["pos"], entry["size"], entry["mtime"] = pos, st.st_size, st.st_mtime
    entry["last"] = None
    with open(path, "rb") as f:  # 最后一条真回复（出错时 Claude Code 写的 <synthetic> 不算）的模型和用量
        for start, n in reversed(entry["assist"]):
            f.seek(start)
            ev = _json_line(f.read(n))
            msg = (ev or {}).get("message")
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict) and msg.get("model") != "<synthetic>":
                entry["last"] = {"model": msg.get("model") or "", "usage": msg["usage"]}
                break
    return entry


def transcript_meta(path):
    """一个会话记录的摘要：{"turns", "first_ts", "cwd", "model", "context_used", "cache_hit", "boundary", "turns_at_boundary"}。

    context_used：最后一条回复的 输入 + 缓存读取 + 缓存写入 + 输出（这条回复本身也已经在上下文里了）；cache_hit：那一次请求的
    输入里有多少是从缓存读的。读不了时返回 None。"""
    try:
        with _SESSION_SCAN_LOCK:
            e = _SESSION_META[path] = _scan_session_meta(path, _SESSION_META.get(path))
            e["used_at"] = time.time()
            e = dict(e)
    except OSError:
        return None
    last = e.get("last") or {}
    u = last.get("usage") or {}
    n = lambda k: int(u.get(k) or 0)  # noqa: E731
    used = n("input_tokens") + n("cache_read_input_tokens") + n("cache_creation_input_tokens") + n("output_tokens") if u else None
    inp = n("input_tokens") + n("cache_read_input_tokens") + n("cache_creation_input_tokens")
    return {"turns": e["turns"], "first_ts": e["first_ts"], "cwd": e["cwd"], "model": last.get("model") or None,
            "context_used": used, "cache_hit": round(n("cache_read_input_tokens") / inp, 4) if inp else None,
            "boundary": e["boundary"], "turns_at_boundary": e["turns_at_boundary"]}


def _comp_add(acc, key, cat, name, detail, tokens, count=0):
    it = acc.get(key)
    if it is None:
        it = acc[key] = {"cat": cat, "key": key, "name": name, "detail": detail, "count": 0, "tokens": 0}
    it["tokens"] += tokens
    it["count"] += count


def _short_dir(path, cwd):
    """读过的文件显示成 文件名 + 短目录：在工作目录里的写相对目录，在家目录里的写 ~/…"""
    d = os.path.dirname(path.replace("\\", "/"))
    base = (cwd or "").replace("\\", "/").rstrip("/")
    if base and (d == base or d.startswith(base + "/")):
        rel = d[len(base):].strip("/")
        return rel + "/" if rel else ""
    h = home().replace("\\", "/").rstrip("/")
    if h and (d == h or d.startswith(h + "/")):
        d = "~" + d[len(h):]
    return d + "/" if d else ""


def _comp_line(c, ev, cwd):
    """把记录里的一行算进组成（c 是 _scan_composition 的累计）。"""
    typ, msg = ev.get("type"), ev.get("message")
    if ev.get("isSidechain") or typ not in ("user", "assistant") or not isinstance(msg, dict):
        return
    acc = c["acc"]
    content = msg.get("content")
    if typ == "user" and _is_prompt(ev):
        c["turn"] += 1

    def chat(nbytes):
        if ev.get("isCompactSummary"):
            _comp_add(acc, "summary", "chat", "压缩后的摘要", "", _est_tokens(nbytes))
        elif c["turn"] > 0:
            _comp_add(acc, f"turn:{c['turn']}", "chat", f"第 {c['turn']} 轮", "", _est_tokens(nbytes))
        else:
            _comp_add(acc, "start", "chat", "开头", "", _est_tokens(nbytes))

    if isinstance(content, str):
        chat(_text_bytes(content))
        return
    if not isinstance(content, list):
        return
    for b in content:
        if not isinstance(b, dict):
            continue
        bt = b.get("type")
        if bt == "text":
            chat(_text_bytes(b.get("text")))
        elif bt == "thinking":
            chat(_text_bytes(b.get("thinking")))
        elif bt == "image" and typ == "user":
            _comp_add(acc, "img:you", "images", "你发的图片", "", IMAGE_TOKENS, 1)
        elif bt == "tool_use" and typ == "assistant":
            name = str(b.get("name") or "?")
            inp = b.get("input") if isinstance(b.get("input"), dict) else {}
            fp = inp.get("file_path") if name == "Read" and isinstance(inp.get("file_path"), str) else None
            c["tools"][str(b.get("id") or "")] = [name, fp]
            if fp:
                _comp_add(acc, f"file:{fp}", "files", os.path.basename(fp.replace("\\", "/")) or fp, _short_dir(fp, cwd),
                          _est_tokens(_leaf_bytes(inp)), 1)
            else:
                _comp_add(acc, f"tool:{name}", "tools", name, "", _est_tokens(_leaf_bytes(inp)), 1)
        elif bt == "tool_result" and typ == "user":
            name, fp = c["tools"].get(str(b.get("tool_use_id") or ""), ["?", None])
            res = b.get("content")
            nbytes = 0
            if isinstance(res, str):
                nbytes = _text_bytes(res)
            elif isinstance(res, list):
                for r in res:
                    if not isinstance(r, dict):
                        continue
                    if r.get("type") == "text":
                        nbytes += _text_bytes(r.get("text"))
                    elif r.get("type") == "image":
                        _comp_add(acc, f"img:{name}", "images", f"{name} 返回的图片", "", IMAGE_TOKENS, 1)
            if fp:
                _comp_add(acc, f"file:{fp}", "files", os.path.basename(fp.replace("\\", "/")) or fp, _short_dir(fp, cwd),
                          _est_tokens(nbytes))
            else:
                _comp_add(acc, f"tool:{name}", "tools", name, "", _est_tokens(nbytes))


def _scan_composition(path, entry, start, turns_before, cwd):
    """从最后一次压缩（start；没压缩过是 0）往后，接着上次读到的地方把组成累计下去；压缩的位置变了就从新位置重来。"""
    st = os.stat(path)
    if entry is None or entry["start"] != start or st.st_size < entry["pos"]:
        entry = {"start": start, "pos": start, "size": -1, "mtime": 0.0, "turn": turns_before, "acc": {}, "tools": {}}
    if st.st_size == entry["size"] and st.st_mtime == entry["mtime"]:
        return entry
    stale = time.time() - st.st_mtime > 60
    pos = entry["pos"]
    with open(path, "rb") as f:
        f.seek(pos)
        for raw in f:
            if not raw.endswith(b"\n") and not stale:
                break
            pos += len(raw)
            if _has_kv(raw, b"isSidechain", b"true") or not (_has_kv(raw, b"type", b'"user"') or _has_kv(raw, b"type", b'"assistant"')):
                continue
            ev = _json_line(raw)
            if ev:
                _comp_line(entry, ev, cwd)
    entry["pos"], entry["size"], entry["mtime"] = pos, st.st_size, st.st_mtime
    return entry


def composition_view(acc, total, top=COMPOSITION_TOP):
    """把累计的条目整理成界面要的：分类合计、占得最多的 top 项。total 是上下文实际用了多少（最后一条回复的用量）；
    估出来的加起来比它多时按比例缩到它，剩下的是“其他”（系统提示词、工具定义、记忆文件这些记录里没有的）。"""
    items = [dict(it) for it in acc.values() if it["tokens"] > 0 or it["count"] > 0]
    counted = sum(it["tokens"] for it in items)
    exact = total is not None
    if total is None:
        total = counted
    scaled = counted > total > 0 or (counted > 0 and total == 0)
    if scaled:
        for it in items:
            it["tokens"] = it["tokens"] * total // counted
        counted = sum(it["tokens"] for it in items)
    cats = {k: 0 for k in ("chat", "files", "tools", "images")}
    for it in items:
        cats[it["cat"]] += it["tokens"]
    cats["other"] = max(0, total - counted)
    items.sort(key=lambda it: (-it["tokens"], it["key"]))
    return {"total": total, "exact": exact, "scaled": scaled, "categories": cats, "items": items[:top], "item_count": len(items)}


def transcript_composition(path, meta=None, top=COMPOSITION_TOP):
    """一个会话记录现在的上下文按内容估的组成（只看最后一次压缩之后）。读不了时返回 None。"""
    meta = meta or transcript_meta(path)
    if meta is None:
        return None
    try:
        with _SESSION_SCAN_LOCK:
            e = _SESSION_COMP[path] = _scan_composition(path, _SESSION_COMP.get(path), meta["boundary"] or 0,
                                                        meta["turns_at_boundary"] if meta["boundary"] is not None else 0,
                                                        meta.get("cwd"))
            e["used_at"] = time.time()
            acc = {k: dict(v) for k, v in e["acc"].items()}
    except OSError:
        return None
    out = composition_view(acc, meta["context_used"], top)
    out["since_compact"] = meta["boundary"] is not None
    return out


def _prune_session_caches(keep):
    """不在跑的会话的缓存：十分钟没用到就扔掉（缓存里只有数字和文件路径，但几百个会话攒着也占内存）。"""
    now = time.time()
    with _SESSION_SCAN_LOCK:
        for cache in (_SESSION_META, _SESSION_COMP):
            for p in [p for p, e in cache.items() if p not in keep and now - e.get("used_at", 0) > 600]:
                del cache[p]


_MAC_CWDS = {}  # (pid, 命令行) -> 工作目录：macOS 上 lsof 要几十到几百毫秒，同一个进程的工作目录不会变，查到就记着


# Claude Code 自己在 sessions/<pid>.json 里记的状态 → 会话页的状态。shell 是这一轮答完了、后台还挂着命令
# （Monitor、后台跑的服务，能挂好几天），不算在回答；它自己界面上也只把 busy 当在干活、waiting 当要你处理
REGISTRY_STATES = {"busy": "busy", "waiting": "waiting", "idle": "idle", "shell": "idle"}


def registry_entry(v, pid):
    """Claude Code（新版）给每个正在跑的会话记的 <配置目录>/sessions/<pid>.json → {"sid", "cwd", "started"（Unix 秒）, "state"}，
    看不出来的是 None；不是这个 pid 的、格式不对的返回 None。规则和 Rust 版 sessions::registry_entry 一致（tests/shared/sessions.json）。"""
    if not isinstance(v, dict) or type(v.get("pid")) is not int or v["pid"] != pid:
        return None
    txt = lambda k: v[k].strip() if isinstance(v.get(k), str) and v[k].strip() else None  # noqa: E731
    st = v.get("startedAt")
    ok = isinstance(st, (int, float)) and not isinstance(st, bool) and st > 0
    status = v.get("status")
    return {"sid": txt("sessionId"), "cwd": txt("cwd"), "started": st / 1000 if ok else None,
            "state": REGISTRY_STATES.get(status) if isinstance(status, str) else None}


def merge_registry(info, e, now):
    """把 registry_entry 并进 claude_proc_info 的一项：只补看不出来的工作目录、运行时长，再加上会话 id（"sid"）和状态（"state"）。
    看得出运行时长、又和文件里的启动时间差 5 分钟以上：文件是以前一个同 pid 的进程留下的，不用。"""
    if not e:
        return info
    secs = info.get("secs")
    if secs is not None and e["started"] is not None and abs((now - secs) - e["started"]) > 300:
        return info
    out = dict(info)
    if not out.get("cwd") and e["cwd"]:
        out["cwd"] = e["cwd"]
    if secs is None and e["started"] is not None and e["started"] <= now + 60:
        out["secs"] = max(0.0, now - e["started"])
    if e["sid"]:
        out["sid"] = e["sid"]
    if e.get("state"):
        out["state"] = e["state"]
    if e.get("entry") and not out.get("entry"):
        out["entry"] = e["entry"]
    return out


def claude_session_registry(pids):
    """这些 pid 在 <配置目录>/sessions/ 里的记录：{pid: registry_entry}。没有这个目录（老版本 Claude Code）、读不了的跳过。"""
    d = os.path.join(claude_config_dir(), "sessions")
    if not os.path.isdir(d):
        return {}
    out = {}
    for pid in pids:
        try:
            v = read_json(os.path.join(d, f"{pid}.json"), None)
            e = registry_entry(v, pid)
        except (CamError, OSError, ValueError):  # Claude Code 正在写，读到一半
            e = None
        if e:
            if isinstance(v.get("entrypoint"), str) and v["entrypoint"].strip():  # 从哪儿开的（cli、sdk-cli…）：认登录用，见 session_login_env
                e["entry"] = v["entrypoint"].strip()[:40]
            out[pid] = e
    return out


def claude_proc_info(procs):
    """正在跑的 claude 进程各自的 {"cwd", "secs"（已经跑了几秒）, "bot", "login", "sid", "state"}，看不出来的不填。
    先看系统：Linux 读 /proc（都看得出）；macOS 用 ps 看运行时长、lsof 看工作目录；Windows 只看得出运行时长（进程表里的启动时间）。
    再用 Claude Code 自己记的 <配置目录>/sessions/<pid>.json 补上工作目录、运行时长，加上会话 id 和状态（"state"）。"""
    out = _proc_info_os(procs)
    if procs:
        now = time.time()
        for pid, e in claude_session_registry(list(out)).items():
            out[pid] = merge_registry(out[pid], e, now)
    return out


def _proc_info_os(procs):
    out = {pid: {} for pid, _ in procs}
    if not procs:
        return out
    if proc_root():
        for s in claude_sessions() or []:
            if s["pid"] in out:
                out[s["pid"]] = {k: s[k] for k in ("cwd", "secs", "bot", "login", "env", "config", "entry")}
        return out
    if IS_WIN:
        # 和 running_claude_processes 共用一次进程表；有了运行时长，才能按切换记录认出会话用的是哪个号
        try:
            started = {pid: st for pid, _, _, _, st in windows_processes(WIN_PROCS_REUSE)}
        except OSError:
            return out
        now = time.time()
        for pid in out:
            st = started.get(pid)
            if st and st <= now + 60:
                out[pid]["secs"] = max(0.0, now - st)
        return out
    for pid, et in _ps_etimes(list(out)).items():
        if pid in out:
            out[pid]["secs"] = _etime_secs(et)
    cmds = dict(procs)
    need = [pid for pid in out if (pid, cmds[pid]) not in _MAC_CWDS]
    if need:
        try:
            txt = subprocess.run(["lsof", "-a", "-d", "cwd", "-p", ",".join(str(p) for p in need), "-Fn"],
                                 capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            txt = ""
        pid = None
        for line in txt.splitlines():
            if line.startswith("p") and line[1:].isdigit():
                pid = int(line[1:])
            elif line.startswith("n") and pid in out:
                _MAC_CWDS[(pid, cmds[pid])] = line[1:]
    for k in [k for k in _MAC_CWDS if k[0] not in out]:
        del _MAC_CWDS[k]
    for pid in out:
        if (pid, cmds[pid]) in _MAC_CWDS:
            out[pid]["cwd"] = _MAC_CWDS[(pid, cmds[pid])]
    return out


def _waiting_sessions(running):
    """弹着权限确认、还没答的会话 id（规则和 attention_view 一样）。"""
    if not running:
        return set()
    now, out = time.time(), set()
    for sid, s in _load_attention()["sessions"].items():
        if not isinstance(s, dict):
            continue
        since = float(s.get("since_ts") or 0)
        if now - since > ATTENTION_MAX_AGE:
            continue
        try:
            if os.path.getmtime(s.get("transcript") or "") > since + 2:
                continue
        except OSError:
            pass
        out.add(sid)
    return out


def _project_transcripts(cwd):
    """工作目录对应的会话记录 [(修改时间, 路径)]，新的在前。只看那个目录这一层（子目录里是子 agent 的记录）。"""
    if not cwd:
        return []
    d = os.path.join(claude_config_dir(), "projects", project_dir_name(cwd))
    out = []
    try:
        with os.scandir(d) as it:
            for e in it:
                if e.name.endswith(".jsonl"):
                    try:
                        out.append((e.stat().st_mtime, e.path))
                    except OSError:
                        pass
    except OSError:
        return []
    return sorted(out, reverse=True)


def match_sessions(procs, info, recs):
    """把正在跑的 claude 进程对上会话：[(pid, 会话 id, 钩子记录, 记录文件, 怎么对上的)]。

    先用 Claude Code 自己记的会话 id（<配置目录>/sessions/<pid>.json，claude_proc_info 放在 "sid"），再按钩子记的 pid
    （Linux 记得到父进程和祖父进程），再按工作目录对钩子记录，最后用那个工作目录里最新的、还没被别的进程占走的记录文件。
    Windows 看不出工作目录（老版本 Claude Code 没有那个文件时）：剩下的钩子记录按最近有动静的先后分给还没对上的进程。"""
    rec_items = sorted(((sid, r) for sid, r in recs.items() if isinstance(r, dict)),
                       key=lambda x: -float(x[1].get("last_ts") or 0))
    by_pid = {}
    for sid, r in rec_items:
        for p in r.get("pids") or []:
            by_pid.setdefault(p, []).append(sid)
    used_sids, used_files, out = set(), set(), {}
    for pid, _ in procs:  # 0. Claude Code 自己记的
        sid = (info.get(pid) or {}).get("sid")
        if sid and sid not in used_sids:
            used_sids.add(sid)
            out[pid] = [sid, "registry"]
    for pid, _ in procs:  # 1. pid
        if pid in out:
            continue
        sid = next((s for s in by_pid.get(pid, []) if s not in used_sids), None)
        if sid:
            used_sids.add(sid)
            out[pid] = [sid, "hook"]
    for pid, _ in procs:  # 2. 工作目录 → 钩子记录
        cwd = (info.get(pid) or {}).get("cwd")
        if pid in out or not cwd:
            continue
        sid = next((s for s, r in rec_items if s not in used_sids and r.get("cwd") == cwd), None)
        if sid:
            used_sids.add(sid)
            out[pid] = [sid, "cwd"]
    rows = []
    for pid, _ in procs:
        sid, how = out.get(pid, [None, None])
        rec = recs.get(sid) if sid else None
        path = (rec or {}).get("transcript") or None
        if sid and not path:
            cwd = (info.get(pid) or {}).get("cwd") or (rec or {}).get("cwd")
            cand = os.path.join(claude_config_dir(), "projects", project_dir_name(cwd), sid + ".jsonl") if cwd else None
            path = cand if cand and os.path.exists(cand) else None
        if path:
            used_files.add(os.path.normcase(os.path.abspath(path)))
        rows.append([pid, sid, rec, path, how])
    for row in rows:  # 3. 工作目录里最新的记录文件
        if row[1]:
            continue
        cwd = (info.get(row[0]) or {}).get("cwd")
        for _, p in _project_transcripts(cwd):
            key = os.path.normcase(os.path.abspath(p))
            if key in used_files:
                continue
            used_files.add(key)
            sid = os.path.splitext(os.path.basename(p))[0]
            row[1:] = [sid, recs.get(sid) if sid not in used_sids else None, p, "newest"]
            used_sids.add(sid)
            break
    if IS_WIN:  # 4. 看不出工作目录：剩下的钩子记录按先后分
        left = [(s, r) for s, r in rec_items if s not in used_sids]
        for row in rows:
            if row[1] or not left:
                continue
            sid, rec = left.pop(0)
            used_sids.add(sid)
            row[1:] = [sid, rec, rec.get("transcript") or None, "guess"]
    return [tuple(r) for r in rows]


def _mtime(path):
    try:
        return os.path.getmtime(path) if path else None
    except OSError:
        return None


def sole_claude_code_account(data):
    """只有一个 Claude Code 号、它就是当前登录时返回它的 id：用本机登录的会话认不出时间（Windows 上拿不到启动时间、
    会话比第一条切换记录还早）也只可能是它。和 Rust 版 sessions::sole_claude_code_account 一致。"""
    ids = [a.get("id") for a in (data or {}).get("accounts", []) if a.get("kind") == "claude_code"]
    active = ((data or {}).get("active") or {}).get("claude_code")
    return active if len(ids) == 1 and ids[0] == active else None


def _session_rows(procs, data=None, detail=False):
    """正在跑的会话一行一个（见 sessions_view）。detail=False 时只算状态（红绿灯数“几个在回答”用，不读记录内容）。"""
    pids = [p for p, _ in procs]
    info = claude_proc_info(procs)
    recs = _load_session_state()["sessions"]
    waiting = _waiting_sessions(bool(procs))
    act_t = _ACTIVITY.get("t") or 0
    rates = (_ACTIVITY.get("rates") or {}) if act_t and time.monotonic() - act_t < 30 else {}
    now = time.time()
    owner_of = owner_finder(data) if data else None
    names = {a["id"]: a.get("label") or a.get("email") or a["id"] for a in (data or {}).get("accounts", [])}
    only_cc = sole_claude_code_account(data)
    out = []
    matched = match_sessions(procs, info, recs)
    for pid, sid, rec, path, how in matched:
        inf = info.get(pid) or {}
        mt = _mtime(path)
        hooked = bool(sid) and sid in waiting
        state, by = inf.get("state"), "claude_code"  # Claude Code 自己记的为准；没有再看钩子记的，再没有才按记录文件和 CPU 猜
        if not state:
            state = session_state(rec, hooked, (now - mt) if mt else None, rates.get(pid), now)
            by = "hook" if hooked or (isinstance(rec, dict) and rec.get("state") in SESSION_STATE_NAMES) else "guess"
        row = {"id": sid or f"pid-{pid}", "pid": pid, "state": state, "state_by": by, "matched": how}
        if detail:
            meta = transcript_meta(path) if path else None
            cwd = inf.get("cwd") or (rec or {}).get("cwd") or (meta or {}).get("cwd") or ""
            secs = inf.get("secs")
            started = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=secs)) if secs is not None \
                else parse_iso((meta or {}).get("first_ts")) \
                or (dt.datetime.fromtimestamp(float(rec["first_ts"]), dt.timezone.utc) if (rec or {}).get("first_ts") else None)
            model = (meta or {}).get("model")
            win, exact = context_window(model)
            used = (meta or {}).get("context_used")
            login = refine_login(inf, rec)
            acc_id = None
            if login in (None, "machine", "unknown") and owner_of:
                acc_id = (owner_of(started) if started else None) or only_cc
            bot = inf.get("bot")
            h = home().replace("\\", "/").rstrip("/")
            shown = cwd.replace("\\", "/")
            if h and (shown == h or shown.startswith(h + "/")):
                shown = "~" + shown[len(h):]
            row.update({
                "project": bot_label(*bot) if bot else (os.path.basename(cwd.replace("\\", "/").rstrip("/")) or shown or NO_PROJECT),
                "cwd": shown or None, "login": login, "login_text": LOGIN_TEXT.get(login) if login and login != "machine" else None,
                "account_id": acc_id, "account": names.get(acc_id) if acc_id else None,
                "model": model, "started_at": started.replace(microsecond=0).isoformat() if started else None,
                "last_active": dt.datetime.fromtimestamp(mt, dt.timezone.utc).replace(microsecond=0).isoformat() if mt else None,
                "turns": (meta or {}).get("turns"), "context_used": used, "context_window": win, "window_exact": exact,
                "cache_hit": (meta or {}).get("cache_hit"), "health": context_health(used, win),
                "has_transcript": meta is not None, "_path": path})
        out.append(row)
    if detail:
        _prune_session_caches({p for *_, p, _ in matched if p})
    order = {"waiting": 0, "busy": 1, "idle": 2}
    out.sort(key=lambda r: (order[r["state"]], -(parse_iso(r.get("last_active")) or dt.datetime.min.replace(tzinfo=dt.timezone.utc)).timestamp()))
    return out


def sessions_view(data):
    """GET /api/sessions：这台电脑上正在跑的 Claude Code，一个会话一行。只读本机的进程表、钩子记录和会话记录。"""
    procs = running_claude_processes()
    if isinstance(procs, ProcsUnknown):
        return {"known": False, "sessions": [], "count": 0, "answering": 0, "waiting": 0}
    claude_activity([p for p, _ in procs])  # 顺便采一次 CPU（缓存几秒），每个会话在不在吃 CPU 用得上
    rows = _session_rows(procs, data, detail=True)
    for r in rows:
        r.pop("_path", None)
    return {"known": True, "sessions": rows, "count": len(rows), "answering": sum(r["state"] == "busy" for r in rows),
            "waiting": sum(r["state"] == "waiting" for r in rows),
            "hooks": bool(hooks_status().get("installed")), "platform": platform.system(),
            "generated_at": now_iso()}


def session_detail(data, sid):
    """GET /api/sessions/<id>：这个会话现在的上下文按内容估的组成（最后一次压缩之后）。会话不在跑了就报错。"""
    procs = running_claude_processes()
    if isinstance(procs, ProcsUnknown):
        raise CamError("这次没查到正在运行的进程，稍后再试")
    claude_activity([p for p, _ in procs])
    rows = _session_rows(procs, data, detail=True)
    row = next((r for r in rows if r["id"] == sid), None)
    if row is None:
        raise CamError("这个会话已经结束了")
    path = row.pop("_path", None)
    comp = transcript_composition(path) if path else None
    if comp is not None:
        comp["window"], comp["window_exact"] = row["context_window"], row["window_exact"]
    return {"session": row, "composition": comp}


def session_phrase(n, busy, answering=None, waiting=0):
    """“3 个会话 · 1 个在回答 · 1 个等你确认”。answering 为 None（看不出是哪个在回答）时只写“正在回答”。"""
    parts = [f"{n} 个会话"]
    if answering:
        parts.append(f"{answering} 个在回答")
    elif busy:
        parts.append("正在回答")
    if waiting:
        parts.append(f"{waiting} 个等你确认")
    return " · ".join(parts)


def cmd_hooks(args):
    act = args.action or "status"
    if act == "install":
        st = hooks_install()
        print(f"已写入 {st['settings']}：{'、'.join(HOOK_EVENTS)} 各一条钩子，命令是 {st['command']}")
        print("正在跑的 claude 要重开一次才会加载钩子。以后 Claude Code 弹权限确认（yes / no）时，菜单栏红绿灯三盏灯一起闪，卡片和面板的红绿灯写着在等你确认。")
    elif act == "remove":
        before = hooks_status()
        if not (before["installed"] or before["partial"] or before["stale"]):
            print(f"{before['settings']} 里没有 cam 的钩子。")
            return 0
        st = hooks_remove()
        print(f"已从 {st['settings']} 去掉 cam 的钩子（别的钩子没动）。")
    else:
        st = hooks_status()
        if getattr(args, "check", False):  # 安装脚本用：装好了（而且是现在这份代码的快入口）退出码 0，否则 1，不打印
            return 0 if st["installed"] and not st["slow"] else 1
        state = ("已装（旧写法，能用；重新 cam hooks install 换成快一些的入口）" if st["installed"] and st["slow"]
                 else "已装" if st["installed"] else "过期：指向别的 cam.py 或 python，重新 cam hooks install" if st["stale"]
                 else "只装了一部分，重新 cam hooks install" if st["partial"] else "没装（cam hooks install）")
        print(f"Claude Code 钩子：{state}\n  配置文件：{st['settings']}\n  命令：{st['command']}")
    return 0


KIND_NAMES = {"claude_code": "Claude Code", "claude_web": "claude.ai 网页版", "claude_desktop": "Claude 桌面版", "api": "API Key"}
PLAN_NAMES = {"free": "Free", "pro": "Pro", "max": "Max", "team": "Team", "enterprise": "Enterprise", "api": "API"}


def _when(iso):
    """ISO 时间 → 本机时区的“2026-10-29 15:40”。"""
    t = parse_iso(iso) if iso else None
    return t.astimezone().strftime("%Y-%m-%d %H:%M") if t else "–"


DIAG_USAGE_DAYS = 7   # 诊断里“出事前怎么用的”往前看几天
DIAG_NEAR_HOURS = 24  # 别的号在这个号出事前后多少小时内也出了事，算“同一段时间出事”
DIAG_HEAD_LINES = 40  # 找会话入口（entrypoint）时每份记录最多读开头几行
ENTRYPOINT_NAMES = {  # Claude Code 记录里的 entrypoint：这个会话是从哪儿开的
    "cli": "命令行（人在终端里用）", "sdk-cli": "脚本自动跑（claude -p）", "sdk-ts": "程序调用（TypeScript Agent SDK）",
    "sdk-py": "程序调用（Python Agent SDK）", "claude-vscode": "VS Code 插件", "claude-jetbrains": "JetBrains 插件",
    "claude-desktop": "Claude 桌面版", "mcp": "被别的程序当 MCP 服务调用"}


def entrypoint_name(e):
    return ENTRYPOINT_NAMES.get(e) or (f"其他（{e}）" if e else "看不出来（老版本 Claude Code 没记）")


def _session_heads(since, want):
    """这些会话是从哪儿开的（entrypoint：命令行、claude -p、SDK、IDE 插件）、用的哪个版本的 Claude Code。
    每份记录只读开头几行里的这两个字段，不碰对话内容。返回 {会话 id: (entrypoint, version)}。"""
    out = {}
    root = os.path.join(claude_config_dir(), "projects")
    for path in glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True):
        try:
            if dt.datetime.fromtimestamp(os.path.getmtime(path), dt.timezone.utc) < since:
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in itertools.islice(f, DIAG_HEAD_LINES):
                    if '"entrypoint"' not in line and '"version"' not in line:
                        continue
                    try:
                        j = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(j, dict) or not (j.get("entrypoint") or j.get("version")):
                        continue
                    sid = j.get("sessionId") or os.path.splitext(os.path.basename(path))[0]
                    if sid in want and sid not in out:
                        out[sid] = (j.get("entrypoint"), j.get("version"))
                    break
        except OSError:
            continue
    return out


def usage_before(data, acc, end, days=DIAG_USAGE_DAYS):
    """出事前（没出过事就是现在之前）days 天，这个号在这台电脑的 Claude Code 里是怎么用的：每天多少、几个会话、
    同一个小时里最多几个会话一起用、最长连着用了几个小时、半夜用没用、从哪儿用的（命令行 / 脚本 / SDK / IDE 插件）、
    最后一次用是什么时候。只看本机记录里的时间、模型、用量和入口，不看对话内容；按 cam 的切换记录把记录归到号上。"""
    if acc.get("kind") != "claude_code":
        return {"supported": False}
    start = end - dt.timedelta(days=days)
    owner_of = owner_finder(data)
    days_, hours, sess, last = {}, {}, set(), None
    night = {"messages": 0, "days": set()}
    total = _usage_rec()
    for ts, model, u, sid in local_events(start, sessions=True):
        if ts > end or owner_of(ts) != acc["id"]:
            continue
        lt = ts.astimezone()
        cost = message_cost(model, u) or 0.0
        day = days_.setdefault(lt.date().isoformat(), {"rec": _usage_rec(), "sessions": set(), "models": {}})
        _usage_add(day["rec"], u, cost)
        _usage_add(total, u, cost)
        day["sessions"].add(sid)
        day["models"][model or "unknown"] = day["models"].get(model or "unknown", 0) + 1
        hours.setdefault(lt.replace(minute=0, second=0, microsecond=0), set()).add(sid)
        sess.add(sid)
        if lt.hour < 6:
            night["messages"] += 1
            night["days"].add(lt.date())
        if last is None or ts > last[0]:
            last = (ts, model)
    tok = lambda r: r["input"] + r["output"] + r["cache_write"] + r["cache_read"]  # noqa: E731
    peak = max(hours.items(), key=lambda kv: (len(kv[1]), kv[0]), default=None)
    run, best = None, None  # 最长连着几个小时都有用量：[起点, 小时数]
    for h in sorted(hours):
        run = [run[0], run[1] + 1] if run and h - run[0] == dt.timedelta(hours=run[1]) else [h, 1]
        if best is None or run[1] > best[1]:
            best = list(run)
    heads = _session_heads(start, sess) if sess else {}
    entry, versions = {}, set()
    for sid in sess:
        e, v = heads.get(sid, (None, None))
        entry[e] = entry.get(e, 0) + 1
        if v:
            versions.add(v)
    return {
        "supported": True, "start": start.isoformat(), "end": end.isoformat(), "days": days,
        "messages": total["messages"], "tokens": tok(total), "output": total["output"], "cost_usd": round(total["cost_usd"], 2),
        "sessions": len(sess),
        "per_day": [{"date": d, "messages": v["rec"]["messages"], "tokens": tok(v["rec"]), "output": v["rec"]["output"],
                     "cost_usd": round(v["rec"]["cost_usd"], 2), "sessions": len(v["sessions"]),
                     "models": sorted(v["models"], key=lambda m: -v["models"][m])} for d, v in sorted(days_.items())],
        "peak_sessions": len(peak[1]) if peak else 0, "peak_at": peak[0].isoformat() if peak else None,
        "longest_hours": best[1] if best else 0, "longest_from": best[0].isoformat() if best else None,
        "night_messages": night["messages"], "night_days": len(night["days"]),
        "last_at": last[0].isoformat() if last else None, "last_model": last[1] if last else None,
        "entrypoints": [{"entrypoint": e, "name": entrypoint_name(e), "sessions": n}
                        for e, n in sorted(entry.items(), key=lambda kv: (-kv[1], kv[0] or "~"))],
        "versions": sorted(versions, key=lambda v: _version_key(v) or (0, 0, 0)),
    }


def account_ips(acc):
    """这个号用过的出口 IP：用过的出口（每个地区最近几个）、出事时的出口、出事后重测的出口。"""
    ips = set()
    for r in acc.get("regions") or []:
        ips.update(x for x in [r.get("ip")] + list(r.get("ips") or []) if isinstance(x, str) and x)
    for inc in acc.get("incidents") or []:
        for reg in (inc.get("region"), inc.get("region_after")):
            if isinstance(reg, dict) and isinstance(reg.get("ip"), str) and reg["ip"]:
                ips.add(reg["ip"])
    return ips


def _ip_sort(ip):
    try:
        import ipaddress
        a = ipaddress.ip_address(ip)
        return (a.version, int(a))
    except ValueError:
        return (9, 0)


def related_accounts(data, acc, pubs=None):
    """和这个号用过同一个出口 IP、或者在它出事前后 DIAG_NEAR_HOURS 小时内也出了事的别的号。
    给诊断看是不是几个号一起被关联了：events 是这几个号（含它自己）出过的事按时间排，first 是最先出事的那条。
    只用本机记下的，不联网。pubs 是 public_state 里的账号（看现在的状态），没给就不写。"""
    mine = account_ips(acc)
    incs = acc.get("incidents") or []
    t0 = parse_iso(incs[0].get("at")) if incs else None
    near = dt.timedelta(hours=DIAG_NEAR_HOURS)
    state = {p["id"]: p.get("health") or {} for p in pubs or []}
    rows = []
    events = [{"id": acc["id"], "label": acc.get("label"), "at": i["at"], "kind": i.get("kind"), "this": True}
              for i in incs if parse_iso(i.get("at"))]
    for a in data.get("accounts") or []:
        if a["id"] == acc["id"]:
            continue
        shared = sorted(mine & account_ips(a), key=_ip_sort)
        theirs = [i for i in a.get("incidents") or [] if parse_iso(i.get("at"))]
        close = [i for i in theirs if t0 and abs(parse_iso(i["at"]) - t0) <= near]
        if not shared and not close:
            continue
        h = state.get(a["id"])
        rows.append({"id": a["id"], "label": a.get("label"), "shared_ips": shared, "near": bool(close),
                     "incidents": [{"at": i["at"], "kind": i.get("kind"), "near": i in close} for i in theirs[:3]],
                     "health": {"level": h.get("level"), "issues": [i["text"] for i in h.get("issues") or []
                                                                    if i.get("level") == "error"]} if h else None})
        events += [{"id": a["id"], "label": a.get("label"), "at": i["at"], "kind": i.get("kind"), "this": False} for i in theirs]
    if t0:  # 只看这个号出事前后一周里的：太早的事和这次多半没关系
        events = [e for e in events if abs(parse_iso(e["at"]) - t0) <= dt.timedelta(days=7)]
    events.sort(key=lambda e: parse_iso(e["at"]))
    multi = len({e["id"] for e in events}) > 1
    rows.sort(key=lambda r: (not r["shared_ips"] and not r["near"], min((parse_iso(i["at"]) for i in r["incidents"]),
                                                                         default=dt.datetime.max.replace(tzinfo=dt.timezone.utc))))
    return {"ips": sorted(mine, key=_ip_sort), "accounts": rows, "events": events, "first": events[0] if multi else None}


DIAG_PEAK_SESSIONS = 3    # 同一个小时里这么多个会话一起用，诊断里算疑点
DIAG_NONSTOP_HOURS = 12   # 连着这么多个小时都在用，算疑点
DIAG_NIGHT_DAYS = 3       # 这么多天半夜（0–6 点）都在用，算疑点
DIAG_SHARED_ACCOUNTS = 3  # 同一个出口 IP 上用过这么多个号（含自己），算疑点；共用的号里有也出过事的，两个就算
RISKY_IP_TYPES = ("hosting", "proxy", "tor", "vpn", "residential_proxy", "datacenter_proxy", "mobile_proxy")
SCRIPT_ENTRYPOINTS = ("sdk-cli", "sdk-ts", "sdk-py")


def red_flags(rep):
    """诊断报告里的“疑点”：把 cam 已经记下的东西里不对劲的地方直接点出来，每条 {"key", "flag": 一句话, "detail": 细节}。
    只用报告里已有的记录（用过的出口、换地区的记录、出事现场、同出口的号、本机用量），不联网、不另外探测；
    只说看到了什么：具体因为哪一条被处理的只有 Anthropic 知道。"""
    out = []

    def add(key, flag, detail):
        out.append({"key": key, "flag": flag, "detail": detail})

    regs = [r for r in rep.get("regions") or [] if isinstance(r, dict) and r.get("loc")]
    moves = [m for m in rep.get("region_moves") or [] if isinstance(m, dict) and m.get("from") and m.get("to")]
    inc = (rep.get("incidents") or [None])[0] or {}
    inc_reg, inc_after = inc.get("region") or {}, inc.get("region_after") or {}
    t0 = parse_iso(inc.get("at"))
    name = lambda loc: region_name(loc) or loc  # noqa: E731
    day = lambda iso: _when(iso)[:10]  # noqa: E731

    # 1. 出口到过不支持的地区
    bad = [r for r in regs if region_status(r["loc"]) == "unsupported"]
    if bad:
        add("unsupported_region", "出口到过不在支持名单里的地区：" + "、".join(region_label(r["loc"]) for r in bad),
            "；".join(f"{name(r['loc'])} {r.get('times') or 1} 次，最近 {_when(r.get('at'))}" for r in bad)
            + "。Anthropic 只在公布的支持国家和地区提供服务")

    # 2. 在几个国家 / 地区用过，来回换没换、最快多久换一次
    locs = list(dict.fromkeys(r["loc"] for r in regs))
    if len(locs) > 1:
        detail = "；".join(f"{name(r['loc'])} {day(r.get('first_at') or r.get('at'))} 到 {day(r.get('at'))}、{r.get('times') or 1} 次" for r in regs)
        if moves:
            pairs = {(m["from"], m["to"]) for m in moves}
            back = sorted({tuple(sorted(p)) for p in pairs if (p[1], p[0]) in pairs})
            detail += f"。最近记下 {len(moves)} 次换地区"
            if back:
                detail += "，来回换的有 " + "、".join(f"{name(a)} ⇄ {name(b)}" for a, b in back)
            gaps = [(parse_iso(m["at"]) - parse_iso(m["last_at"]), m) for m in moves if parse_iso(m.get("at")) and parse_iso(m.get("last_at"))]
            if gaps:
                gap, m = min(gaps, key=lambda g: g[0])
                detail += (f"；最快的一次：{_when(m['last_at'])} 还在{name(m['from'])}，{_when(m['at'])} 已经在{name(m['to'])}，"
                           f"隔了 {fmt_span(gap.total_seconds())}")
        else:  # 老记录没有逐次记：两个地区用的时间段有交叉，说明中间来回换过
            def span(r):
                return parse_iso(r.get("first_at") or r.get("at")), parse_iso(r.get("at"))
            crossed = [(a, b) for i, a in enumerate(regs) for b in regs[i + 1:]
                       if all(span(a)) and all(span(b)) and span(a)[0] < span(b)[1] and span(b)[0] < span(a)[1]]
            if crossed:
                detail += "。" + "、".join(f"{name(a['loc'])}和{name(b['loc'])}" for a, b in crossed) + "的时间段有交叉，中间来回换过"
        add("multi_region", f"这个号在 {len(locs)} 个国家 / 地区用过：" + "、".join(region_label(x) for x in locs),
            detail + "。同一个账号在几个地区之间换（出差、VPN、多人共用）是常见的风控触发点")

    # 3. 出事前刚换过地区、出事时的出口不是平时用的、出事前后出口换了地区
    if t0:
        recent = [m for m in moves if parse_iso(m.get("at")) and dt.timedelta(0) <= t0 - parse_iso(m["at"]) <= dt.timedelta(hours=DIAG_NEAR_HOURS)]
        if recent:
            add("moved_before_incident", f"出事前 {DIAG_NEAR_HOURS} 小时内换过 {len(recent)} 次地区",
                "；".join(f"{_when(m['at'])} {name(m['from'])} → {name(m['to'])}" for m in recent))
    usual = max(regs, key=lambda r: r.get("times") or 0, default=None)
    if inc_reg.get("loc") and usual and usual["loc"] != inc_reg["loc"]:
        add("incident_exit", f"出事时出口在{name(inc_reg['loc'])}，这个号平时主要在{name(usual['loc'])}用",
            f"用过的出口里{name(usual['loc'])}次数最多（{usual.get('times') or 1} 次），出事时记下的出口是 "
            + " ".join(x for x in (region_label(inc_reg["loc"]), inc_reg.get("ip")) if x))
    if inc_reg.get("loc") and inc_after.get("loc") and inc_after["loc"] != inc_reg["loc"]:
        add("exit_changed", f"出事前后出口换了地区：{name(inc_reg['loc'])} → {name(inc_after['loc'])}",
            "出事时记下的出口是 " + " ".join(x for x in (region_label(inc_reg["loc"]), inc_reg.get("ip")) if x)
            + "，出事后重测是 " + " ".join(x for x in (region_label(inc_after["loc"]), inc_after.get("ip")) if x))

    # 4. 机房 / 代理一类的出口
    seen, rows = set(), []
    for where, r in [("出事时", inc_reg), ("出事后重测", inc_after)] + [("", r) for r in regs]:
        if r.get("ip_type") in RISKY_IP_TYPES:
            k = r.get("ip") or (r.get("loc"), r["ip_type"])
            if k not in seen:
                seen.add(k)
                rows.append((where, r))
    if rows:
        kinds = list(dict.fromkeys(IP_TYPE_NAMES[r["ip_type"]] for _, r in rows))
        add("ip_type", f"出事时的出口是{IP_TYPE_NAMES[inc_reg['ip_type']]}" if inc_reg.get("ip_type") in RISKY_IP_TYPES
            else "用过的出口里有：" + "、".join(kinds),
            "；".join((where + "：" if where else "") + " ".join(x for x in (region_label(r.get("loc")), r.get("ip")) if x)
                      + f"（{r.get('org') or '运营商未知'}，{IP_TYPE_NAMES[r['ip_type']]}）" for where, r in rows)
            + "。这类出口通常被当作 VPN / 代理流量看待")

    # 5. 同一个出口 IP 上的号
    shared = [r for r in (rep.get("related") or {}).get("accounts") or [] if r.get("shared_ips")]
    hit = [r for r in shared if r.get("incidents")]
    if hit or len(shared) + 1 >= DIAG_SHARED_ACCOUNTS:
        ips = sorted({ip for r in shared for ip in r["shared_ips"]}, key=_ip_sort)
        add("shared_ip", f"同一个出口 IP 上用过 {len(shared) + 1} 个号" + (f"，另外有 {len(hit)} 个也出过事" if hit else ""),
            f"和{'、'.join('“' + str(r.get('label')) + '”' for r in shared)}共用过 {'、'.join(ips)}"
            + ("；也出过事的：" + "、".join(f"“{r.get('label')}”" for r in hit) if hit else "")
            + "。见下面“用过同一个出口 IP 的号”")

    # 6. 用法：会话太多、不停、半夜、脚本
    ub = rep.get("usage_before") or {}
    if ub.get("supported") and ub.get("messages"):
        if ub["peak_sessions"] >= DIAG_PEAK_SESSIONS:
            add("parallel", f"同一个小时里 {ub['peak_sessions']} 个会话一起在用", f"{_when(ub['peak_at'])} 那个小时")
        if ub["longest_hours"] >= DIAG_NONSTOP_HOURS:
            add("nonstop", f"连着 {ub['longest_hours']} 个小时没停过", f"从 {_when(ub['longest_from'])} 起，每个小时都有用量")
        if ub["night_days"] >= DIAG_NIGHT_DAYS:
            add("night", f"{ub['night_days']} 天半夜（0–6 点）都在用", f"共 {ub['night_messages']} 条回复")
        auto = [e for e in ub.get("entrypoints") or [] if e.get("entrypoint") in SCRIPT_ENTRYPOINTS]
        if auto:
            add("scripted", "有脚本 / 程序在自动跑", "、".join(f"{e['name']} {e['sessions']} 个会话" for e in auto))

    # 7. 系统时区和出口对不上（出过事看出事那一刻的，没出过事看现在的）
    cur = rep.get("env") or {}
    env, loc = (inc.get("env") or {}, inc_reg.get("loc")) if inc else (cur, (rep.get("region") or {}).get("loc"))
    tz = env.get("tz")
    ccs = (env.get("tz_cc") or (cur.get("tz_cc") if cur.get("tz") == tz else None) or timezone_countries(tz)) if tz else []
    if loc and ccs and loc not in ccs:
        add("timezone", ("出事时" if inc else "") + f"系统时区 {tz} 指向{name(ccs[0])}，出口在{name(loc)}",
            "时区指向不支持的地区。Anthropic 按人实际所在地判断，不按出口 IP" if region_status(ccs[0]) == "unsupported"
            else "出差或者经过代理都会这样")
    return out


def account_diagnostic(store, data, key):
    """一个账号的诊断报告（不含任何密钥）：资料和现在的问题、出了什么事（Anthropic 回的原话）、疑点（red_flags）、
    出事前怎么用的、用过同一个出口 IP / 同一段时间出事的号、出问题时的现场、用过的出口和换地区的记录、
    当前环境和全部风险项、最近切换、本机。"""
    acc = find_account(data, key)
    pubs = public_state(store, data)["accounts"]
    pub = next(a for a in pubs if a["id"] == acc["id"])
    names = {a["id"]: a["label"] for a in data["accounts"]}
    risks = risk_items(data)
    incs = acc.get("incidents") or []
    end = parse_iso(incs[0].get("at")) if incs else None
    rep = {"generated_at": now_iso(), "cam_version": VERSION, "host": socket.gethostname(), "platform": platform.platform(),
           "account": pub, "incidents": incs, "regions": acc.get("regions") or [],
           "region_moves": acc.get("region_moves") or [],
           "usage_before": dict(usage_before(data, acc, end or dt.datetime.now(dt.timezone.utc)), after_incident=bool(end)),
           "related": related_accounts(data, acc, pubs),
           "region": region_view(data), "env": (data.get("region") or {}).get("env") or {},
           "risks": [dict(r, points=risk_points(r)) for r in risks if r.get("kind") != "summary"], "risk_score": risk_score(risks),
           "risk_log": risk_log_view(data, RISK_LOG_KEEP),
           "exit_log": exit_log_view(data, EXIT_LOG_KEEP),
           "status_page": data.get("status_page"), "sessions": session_count(), "pending_switch": pending_switch_view(data),
           "switches": [{"at": e["at"], "to": names.get(e["id"], e["id"]), "this": e["id"] == acc["id"]}
                        for e in data.get("switch_log", [])[-30:] if e.get("at")]}
    rep["red_flags"] = red_flags(rep)
    return rep


def diagnostic_filename(rep):
    label = re.sub(r"[\\/:*?\"<>|\s]+", "_", rep["account"].get("label") or "账号")[:30]
    return f"cam-诊断-{label}-{_when(rep['generated_at']).replace(' ', '-').replace(':', '')}.md"


def export_dir():
    """导出给人看的文件放哪：桌面（Windows 按系统设置找，桌面可能被 OneDrive 接管；Linux 按 xdg-user-dir，中文系统叫“桌面”），
    没有桌面放“下载”，再没有放主目录。"""
    home = os.path.expanduser("~")
    cands = []
    if IS_WIN:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
                cands.append(os.path.expandvars(winreg.QueryValueEx(k, "Desktop")[0]))
        except (ImportError, OSError):
            pass
    elif not IS_MAC:
        try:
            r = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
            if r.returncode == 0 and r.stdout.strip() not in ("", home):
                cands.append(r.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass
    cands += [os.path.join(home, "Desktop"), os.path.join(home, "Downloads")]
    return next((d for d in cands if d and os.path.isdir(d)), home)


def export_diagnostic(store, key, folder=None):
    """一个号的诊断报告（不含密钥）存成文件，返回路径。菜单栏 / 托盘里的“导出诊断”用，默认存到桌面。"""
    rep = account_diagnostic(store, store.load(), key)
    path = os.path.join(folder or export_dir(), diagnostic_filename(rep))
    with open(path, "w", encoding="utf-8") as f:
        f.write(diagnostic_text(rep))
    return path


def reveal_file(path):
    """在访达 / 资源管理器里打开文件所在的文件夹并选中它（Linux 只打开文件夹）。打不开不算错：文件已经存好了。"""
    try:
        if IS_WIN:  # explorer 要 /select,"路径" 这样写，拆成列表交给 Popen 会被整个加引号，带空格的路径就选不中
            subprocess.Popen(f'explorer /select,"{path}"', stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True)
        else:
            subprocess.Popen(["open", "-R", path] if IS_MAC else ["xdg-open", os.path.dirname(path)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
    except OSError:
        return False
    return True


def dns_name(d):
    """DNS 条目（local_env 里是 {ip, name, country}）→ “8.8.8.8（Google）”。"""
    if not isinstance(d, dict):
        return str(d)
    return (d.get("ip") or "?") + (f"（{d['name']}）" if d.get("name") else "")


def diagnostic_text(rep):
    """诊断报告的 Markdown，给人看、也方便发给别人。"""
    a, reg, env, sc = rep["account"], rep["region"], rep["env"], rep["risk_score"]

    def exit_line(r):  # 旧版本记的出口只有地区，没有 IP；检测失败的现场可能什么都没有
        ip_type = IP_TYPE_NAMES.get(r.get("ip_type"), r.get("ip_type") or "类型未知")
        head = " ".join(x for x in (region_label(r.get("loc")), r.get("ip")) if x)
        reg_loc = f"，注册在 {region_label(r['reg_loc'])}" if r.get("reg_loc") and r.get("reg_loc") != r.get("loc") else ""
        return (f"{head}（{r.get('org') or '运营商未知'}" + (f"，{asn_label(r['asn'])}" if r.get("asn") else "") + f"，{ip_type}"
                + (f"，{r['city']}" if r.get("city") else "") + reg_loc + "）")

    def env_line(e):
        px = e.get("proxy") or []
        tun = e.get("tunnel")
        line = (f"时区 {e.get('tz') or '未知'} · 语言 {e.get('locale') or '未知'} · 代理 {'；'.join(px) if px else '无'} · "
                f"VPN {tun[0] + '（' + tun[1] + '）' if tun else '无'} · DNS {'、'.join(dns_name(d) for d in e.get('dns') or []) or '未知'}")
        if "hosts" in e:  # 旧版本记的现场没有这两项，没有就不写
            hs = [h for h in e.get("hosts") or [] if isinstance(h, dict)]
            line += " · hosts 文件" + ("把 " + "、".join(f"{h.get('host')} 指到了 {h.get('ip')}" for h in hs) if hs else "没动 Claude 的域名")
        if e.get("creds_mode"):
            line += f" · 凭据文件权限 0{e['creds_mode']}（别的用户读得到）"
        return line

    L = [f"# cam 账号诊断：{a['label']}" + (f"（{a['email']}）" if a.get("email") and a["email"] != a["label"] else ""),
         f"生成于 {_when(rep['generated_at'])} · 本机 {rep['host']}（{rep['platform']}）· cam {rep['cam_version']} · 不含任何密钥", "",
         "## 账号"]
    plan = PLAN_NAMES.get(a.get("plan_display"), a.get("plan_display") or "未知") + (f" {plan_tier(a)}" if plan_tier(a) else "")
    L.append(f"- 类型 {KIND_NAMES.get(a['kind'], a['kind'])} · 套餐 {plan}" + (f" · 组织 {a['org_name']}" if a.get("org_name") else "")
             + (" · 正在用" if a.get("is_active") else ""))
    L.append(f"- 添加于 {_when(a.get('created_at'))} · 最近切换 {_when(a.get('last_switched_at'))}")
    u = a.get("usage") or {}
    for key, name in (("five_hour", "5 小时"), ("seven_day", "7 天")):
        w = u.get(key) or {}
        if w.get("utilization") is not None:
            L.append(f"- {name}额度已用 {w['utilization']:.0f}%，{_when(w.get('resets_at'))} 重置")
    if u.get("fetched_at"):
        L.append(f"- 用量更新于 {_when(u['fetched_at'])}" + (f"，之后没取到：{u['error']}" if u.get("error") else ""))
    elif u.get("error"):
        L.append(f"- 用量没取到：{u['error']}")
    rel = rep.get("related") or {}
    kind_text = lambda k: HEALTH_TEXT.get(k, ("", k or "出了问题", ""))[1]  # noqa: E731
    if rep["incidents"]:
        inc = rep["incidents"][0]
        L += ["", "## 出了什么事", f"- {_when(inc['at'])} {kind_text(inc.get('kind'))}"
              + (f"（之前还出过 {len(rep['incidents']) - 1} 次，见下面“出问题时的现场”）" if len(rep["incidents"]) > 1 else ""),
              f"- Anthropic 回的原话：{inc.get('error') or '没记下'}"]
        n_ip = sum(1 for r in rel.get("accounts") or [] if r["shared_ips"] and r["near"])
        n_near = sum(1 for r in rel.get("accounts") or [] if r["near"])
        if n_near:
            first = rel.get("first") or {}
            same = ("，而且和这个号用过同一个出口 IP" if n_ip == n_near == 1 else "，都和这个号用过同一个出口 IP" if n_ip == n_near
                    else f"，其中 {n_ip} 个和这个号用过同一个出口 IP" if n_ip else "")
            L.append(f"- 前后 {DIAG_NEAR_HOURS} 小时内这台电脑上还有 {n_near} 个号也出了事{same}"
                     + (f"；最先出事的是“{first.get('label')}”（{_when(first.get('at'))}）" if first else "") + "。见下面“用过同一个出口 IP 的号”")
    flags = rep.get("red_flags") or []
    L += ["", "## 疑点"]
    L += [f"- **{f['flag']}**：{f['detail']}" for f in flags]
    L.append("- 这些是 cam 在这台电脑上记到的不对劲的地方；具体因为哪一条被处理的只有 Anthropic 知道，以它发的邮件为准" if flags
             else "- cam 记到的东西里没有明显不对劲的地方（只代表这台电脑上记到的）")
    L += ["", "## 现在的问题"]
    issues = (a.get("health") or {}).get("issues") or []
    L += [f"- [{ {'error': '异常', 'warn': '注意', 'info': '提示'}.get(i['level'], i['level'])}] {i['text']}"
          + (f"：{i['detail']}" if i.get("detail") and not str(i["detail"]).startswith(i["text"]) else "")
          + (f"\n  怎么办：{i['advice']}" if i.get("advice") else "")
          + "".join(f"\n  下一步 {n}：{t}" for n, t in enumerate(i.get("steps") or [], 1)) for i in issues] or ["- 没有发现问题"]
    ub = rep.get("usage_before") or {}
    if ub.get("supported"):
        head = (f"出事前 {ub['days']} 天怎么用的（{_when(ub['start'])} 到出事）" if ub.get("after_incident")
                else f"最近 {ub['days']} 天怎么用的")
        L += ["", f"## {head}",
              "- 只算这台电脑上的 Claude Code，按 cam 的切换记录归到这个号；只看时间、模型、用量和入口，不看对话内容"]
        if not ub["messages"]:
            L.append("- 这段时间本机没有这个号的记录：可能是在别的电脑上用的，或者记录已经被 Claude Code 清掉了（默认只留 30 天）")
        else:
            L.append(f"- 共 {ub['messages']} 条回复、{ub['sessions']} 个会话，{fmt_count(ub['tokens'])} token（含缓存读写；其中输出 {fmt_count(ub['output'])}），"
                     f"按 API 价约 ${ub['cost_usd']:.2f}")
            L.append("- 从哪儿用的：" + " · ".join(f"{e['name']} {e['sessions']} 个会话" for e in ub["entrypoints"])
                     + (f" · Claude Code {'、'.join(ub['versions'])}" if ub.get("versions") else ""))
            L.append(f"- 同一个小时里最多 {ub['peak_sessions']} 个会话一起用（{_when(ub['peak_at'])} 那个小时）")
            L.append(f"- 最长连着 {ub['longest_hours']} 个小时都在用（从 {_when(ub['longest_from'])} 起）")
            L.append(f"- 半夜 0–6 点：{ub['night_days']} 天有用，共 {ub['night_messages']} 条" if ub["night_messages"] else "- 半夜 0–6 点没用过")
            t_last, t_end = parse_iso(ub["last_at"]), parse_iso(ub["end"])
            L.append(f"- 最后一次用：{_when(ub['last_at'])}" + (f"，出事前 {fmt_span((t_end - t_last).total_seconds())}" if ub.get("after_incident") and t_last and t_end else "")
                     + (f"（{ub['last_model']}）" if ub.get("last_model") else ""))
            L.append("- 每天：")
            L += [f"  - {d['date']}：{d['messages']} 条 · {d['sessions']} 个会话 · {fmt_count(d['tokens'])} token · ${d['cost_usd']:.2f}"
                  + (f" · {'、'.join(d['models'][:3])}" if d["models"] else "") for d in ub["per_day"]]
    L += ["", "## 用过同一个出口 IP 的号"]
    L.append(f"- 这个号用过的出口 IP：{'、'.join(rel.get('ips') or []) or '还没有记录'}")
    for r in rel.get("accounts") or []:
        what = "；".join(f"{_when(i['at'])} {kind_text(i['kind'])}" + ("（前后脚）" if i["near"] else "") for i in r["incidents"]) or "没出过事"
        first = rel.get("first") or {}
        h = r.get("health")
        now = ("" if not h else " · 现在：" + ("异常（" + "、".join(h["issues"]) + "）" if h.get("issues") else "正常"))
        L.append(f"- {r['label']}：" + (f"共用过 {'、'.join(r['shared_ips'])}" if r["shared_ips"] else "没共用过出口")
                 + f" · {what}" + (" · 最先出事" if first.get("id") == r["id"] else "") + now)
    if not rel.get("accounts"):
        L.append(f"- 这台电脑上没有别的号用过同样的出口 IP，前后 {DIAG_NEAR_HOURS} 小时内也没有别的号出事")
    elif rel.get("first"):
        f0 = rel["first"]
        L.append("- 时间线：" + " → ".join(f"{_when(e['at'])} {e['label']} {kind_text(e['kind'])}" for e in rel["events"][:8]))
        who = "就是这个号" if f0.get("this") else f"是“{f0.get('label')}”"
        L.append(f"- 几个号前后脚出事，多半是被关联了（同一个出口 IP、同一台设备或同一种付款方式）。最先出事的{who}，"
                 "先查它是因为什么：看它邮箱里 Anthropic 发的邮件")
    L.append("- IP 是 cam 在号正在用、检测出口时记下的，没记到的对不上")
    L += ["", f"## 出问题时的现场（最近 {len(rep['incidents'])} 次）"]
    for inc in rep["incidents"]:
        L.append(f"- {_when(inc['at'])} {HEALTH_TEXT.get(inc['kind'], ('', inc['kind'], ''))[1]}：{inc.get('error') or ''}")
        L.append(f"  出口 {exit_line(inc.get('region') or {})} · WARP {'是' if (inc.get('region') or {}).get('warp') else '否'}"
                 f" · {env_line(inc.get('env') or {})} · {inc.get('sessions') or 0} 个 claude 会话在跑"
                 + (f" · 环境评分 {inc['risk_score']}/100" if inc.get("risk_score") is not None else "")
                 + ("" if inc.get("active") else " · 当时不是正在用的号"))
        xv = incident_exit_view(inc)
        if xv["after"]:
            t0, t1 = parse_iso(inc.get("at")), parse_iso(inc["region_after"].get("checked_at"))
            gap = f" {fmt_span((t1 - t0).total_seconds())}" if t0 and t1 else ""
            L.append(f"  出事后{gap}重测的出口：" + ("和上面是同一个" if xv["after"]["same"] else exit_line(inc["region_after"]) + "（换了）"))
        elif xv["exit_age"] is not None and xv["exit_age"] > INCIDENT_EXIT_STALE:
            L.append(f"  上面的出口是出事前 {fmt_span(xv['exit_age'])}测的，出事后没有重测到")
    if not rep["incidents"]:
        L.append("- 还没有记录（账号出问题那一刻才会记）")
    L += ["", "## 这个账号用过的出口"]
    L += [f"- {exit_line(r)} · 最近 {_when(r.get('at'))} · 首次 {_when(r.get('first_at') or r.get('at'))} · {r.get('times') or 1} 次"
          + (f" · 这个地区用过的 IP：{'、'.join(r['ips'])}" if len(r.get("ips") or []) > 1 else "")
          for r in rep["regions"]] or ["- 还没有记录"]
    seen = [r for r in rep["regions"] if parse_iso(r.get("at"))]
    if seen:  # 记到多少次、隔多久一次：次数少的话，“一直在同一个地区”就没那么可靠
        total = sum(int(r.get("times") or 1) for r in seen)
        t_first = min(parse_iso(r.get("first_at")) or parse_iso(r["at"]) for r in seen)
        t_last = max(parse_iso(r["at"]) for r in seen)
        span = (t_last - t_first).total_seconds()
        L.append(f"- 出口是这个号正在用、cam 在后台开着时测的：{_when(t_first.isoformat())} 到 {_when(t_last.isoformat())} 共记到 {total} 次"
                 + (f"（平均约 {fmt_span(span / (total - 1))}一次）" if total > 1 and span > 0 else "")
                 + "；cam 没开的时候出口变了记不到")
    mv = rep.get("region_moves") or []
    if mv:
        L.append(f"- 换地区的记录（最近 {len(mv[:10])} 次）：" + "；".join(
            f"{_when(m.get('at'))} {region_label(m.get('from'))} → {region_label(m.get('to'))}" for m in mv[:10]))
    xl = rep.get("exit_log") or {}
    L += ["", "## 这台电脑测到过的出口（去重，不分账号）"]
    if xl.get("rows"):
        L.append(f"- {exit_log_summary(xl)}；网页版、API、续登录、连接器四处分开记，同一个 IP 合成一行")
        L += ["- " + line for line in exit_log_lines(xl)]
        L += ["- " + line.strip() for line in exit_route_lines(xl)]
    else:
        L.append("- 还没有记录（下一次环境检测之后开始记）")
    L += ["", "## 当前环境"]
    if reg.get("checked_at"):
        L.append(f"- 出口 {exit_line(reg)} · WARP {'是' if reg.get('warp') else '否'} · 查询方式 {reg.get('lookup_mode') or '自动'} · 检测于 {_when(reg['checked_at'])}"
                 + (f" · 最近一次没连上（{_when(reg['failed_at'])}）" if reg.get("failed_at") else ""))
        L.append(f"- {reg.get('message') or ''}" + (f"（{reg['advice']}）" if reg.get("advice") else ""))
    else:
        L.append("- 还没有检测过出口地区")
    L.append(f"- {env_line(env)}")
    L.append(f"- 环境评分 {sc['score']}/100（{sc['label']}）")
    L += [f"- [{ {'bad': '风险', 'warn': '注意', 'info': '提示', 'ok': '正常'}.get(r['level'], r['level'])}] {r['text']}"
          + ("：" + "；".join(r["lines"]) if r.get("lines") else "")  # 本机设置的前几条（不带密钥）
          + (f" −{r['points']} 分" if r.get("points") else " 只提醒，不扣分" if r.get("notice") else "")
          + (f"（{r['advice']}）" if r.get("advice") else "") for r in rep["risks"]]
    sp = rep.get("status_page") or {}
    if sp.get("text") or sp.get("description"):
        L.append(f"- Anthropic 状态页：{sp.get('text') or sp.get('description')}")
    rl = rep.get("risk_log") or {}
    L += ["", "## 环境评分的变化"]  # 分数什么时候变的、多了 / 少了哪条、当时出口换没换：账号出问题时对着时间看
    L += [f"- {_when(c['at']) if c.get('at') else '现在'}：{risk_change_line(c)}" for c in rl.get("changes") or []]
    L.append(f"- 从 {_when(rl['since'])} 开始记录" + ("" if rl.get("changes") else "，之后分数没变过") if rl.get("since")
             else "- 还没开始记录（开着 cam serve、桌面版或菜单栏 / 托盘小工具时，每次环境检测后分数变了就记一笔）")
    L += ["", "## 最近切换"]
    L += [f"- {_when(e['at'])} → {e['to']}" + ("（这个号）" if e.get("this") else "") for e in rep["switches"][-15:]] or ["- 没有切换记录"]
    L += ["", "## 本机", f"- 正在跑的 claude 会话：{rep.get('sessions') or 0} 个"
          + (f" · 等待中的切换：{rep['pending_switch']['message']}" if rep.get("pending_switch") else "")]
    L.append("- 导出的 IP 是 cam 检测到的这台电脑的出口；Anthropic 那边的记录拿不到。只记录、只导出，不拦任何操作。")
    return "\n".join(L) + "\n"


def mask(s):
    if not s:
        return None
    return s[:10] + "…" + s[-4:] if len(s) > 16 else "…"


MANUAL_TEXT = ("plan", "price", "note")
MANUAL_BOOL = ("auto_renew", "app_mode")
SECRET_FIELDS = ("session_key", "api_key", "admin_key")


def apply_manual(acc, fields):
    """把要修改的字段校验后写进 acc（名称和 manual.*），出错时抛 CamError 且不改 acc。

    规则和 Rust 版 api::apply_manual 一致（tests/shared/manual.json）：
    文字字段只收字符串，空字符串表示清除；开关只收 true/false；到期日只收 YYYY-MM-DD。
    只有到期日真的变了才清掉 renew_day，所以界面整份提交表单时不会把月底扣费日弄丢。
    """
    m = dict(acc.get("manual") or {})
    label = acc.get("label")
    if fields.get("label") is not None:
        if not isinstance(fields["label"], str):
            raise CamError("名称应为文字")
        if fields["label"].strip():
            label = fields["label"].strip()[:60]
    for k in MANUAL_TEXT + MANUAL_BOOL + ("expires_at", "cycle"):
        if k not in fields:
            continue
        v = fields[k]
        if v == "":
            v = None
        if k in MANUAL_BOOL:
            if v is not None and not isinstance(v, bool):
                raise CamError(f"{k} 应为 true 或 false")
        elif v is not None and not isinstance(v, str):
            raise CamError("到期日格式应为 YYYY-MM-DD" if k == "expires_at" else f"{k} 应为文字")
        if k == "expires_at" and v is not None:
            if not parse_day(v):
                raise CamError("到期日格式应为 YYYY-MM-DD")
            v = v[:10]
        if k == "expires_at" and v != m.get("expires_at"):
            m.pop("renew_day", None)  # 换了到期日，扣费日按新日期重新算
        if k == "cycle" and v not in (None, "monthly", "yearly"):
            raise CamError("cycle 只能是 monthly 或 yearly")
        m[k] = v
    acc["label"] = label
    acc["manual"] = m


def update_manual(store, key, fields):
    if not isinstance(fields, dict):
        raise CamError("请求体应为 JSON 对象")
    with store.lock():
        data = store.load()
        acc = find_account(data, key)
        apply_manual(acc, fields)
        for k in SECRET_FIELDS:
            v = fields.get(k)
            if v is not None and not isinstance(v, str):
                raise CamError(f"{k} 应为文字")
            if v and v.strip():
                sec = store.load_secret(acc["id"])
                sec[k] = v.strip()
                store.save_secret(acc["id"], sec)
        roll_renewals(data)
        store.save(data)
        return acc


def ensure_desktop_removable(store, acc, data):
    """调用方持有 desktop-switch.lock 和 accounts.lock；绝不搬走活跃的登录目录。"""
    if acc.get("kind") != "claude_desktop":
        return
    if data.get("active", {}).get("claude_desktop") == acc["id"]:
        raise CamError("这是 Claude 桌面版当前使用的账号，请先切换到其它桌面版账号再移除")
    if acc.get("desktop_profile") == "default":
        return  # 仅解除绑定，不搬动 Claude 自己的默认目录
    expected = os.path.normcase(os.path.realpath(desktop_profile_dir(store, acc)))
    if any(profile is None or profile == expected for _, profile in _desktop_processes()):
        raise CamError("这个桌面版登录目录可能仍在使用，请先手动退出 Claude 再移除")


def remove_account(store, key, logout=False):
    """移除账号：凭据、它的浏览器 / 桌面版配置移到备份目录，切号规则一起去掉。返回 (账号, 备份目录, 有没有退出 Claude Code 的登录)。
    logout：这个号是 Claude Code 当前登录的号时，先退出它在 Claude Code 里的登录再移除——不用先切到别的号，所以有会话在跑、
    切换要等它们结束的时候（号已经失效、被拒绝，等也没用）也移得掉。不给 logout 时当前登录的号不让移除。"""
    with desktop_operation_lock(store):
        return _remove_account_locked(store, key, logout)


def _remove_account_locked(store, key, logout=False):
    with store.lock():
        data = store.load()
        acc = find_account(data, key)
        leave = False  # 要不要退出 Claude Code 当前的登录
        if data["active"].get("claude_code") == acc["id"]:
            if not logout:
                raise CamError("这是 Claude Code 当前正在用的账号，请先切换到其它账号再删除；"
                               "号已经用不了、切不走的话可以退出它的登录并移除：cam rm 名字 --logout（面板的移除对话框里也有）")
            live_keychain_checked()  # 钥匙串读不出来：趁什么都没动先停下
            live = snapshot_live(store, data)  # 最新的 token 先存回它真正的主人名下；认不出主人的新登录照常导入成新账号
            # Claude Code 里实际登录的是别的号（snapshot_live 已经把 active 改成它）：那份登录不动，只移除这个号
            leave = live is None or live["id"] == acc["id"]
        ensure_desktop_removable(store, acc, data)
        d = store.new_backup_dir(f"removed-{acc['id']}")
        rules = [r for r in data.get("rules", []) if r.get("account") == acc["id"]]
        write_json_atomic(os.path.join(d, "account.json"), dict(acc, rules=rules), private=True)
        moves = []
        prof = os.path.join(store.profiles_dir, acc["id"])
        if os.path.isdir(prof):  # 网页账号的浏览器 Profile（含登录 Cookie）也一起移走
            moves.append((prof, os.path.join(d, "browser-profile")))
        # 绑定“当前已登录”的桌面版目录就是 Claude 自己的数据，只解除记录，不搬走
        if acc.get("kind") == "claude_desktop" and acc.get("desktop_profile") != "default":
            desk = os.path.join(store.root, "desktop-profiles", acc["id"])
            if os.path.isdir(desk):
                moves.append((desk, os.path.join(d, "desktop-profile")))
        sp = store.secret_path(acc["id"])
        if os.path.exists(sp):
            moves.append((sp, os.path.join(d, "secret.json")))  # 密钥最后搬：前面哪步失败都还在原处
        done = []

        def put_back():
            for src, back in reversed(done):
                try:
                    shutil.move(src, back)
                except OSError:
                    pass
        try:
            for src, dst in moves:
                shutil.move(src, dst)
                done.append((dst, src))
        except OSError as e:  # 浏览器窗口还开着（Windows 锁住目录）这类：全部搬回去，账号保持原样
            put_back()
            raise CamError(f"没能移走这个账号的文件（{e}）。它的浏览器窗口或 Claude 还开着的话先关掉再试")
        if leave:
            try:
                live_fp = token_fp(oauth_block(read_live_credentials()[0]).get("refreshToken") or "")
                logout_live(store, "", into=d)  # 退出前的登录抄在同一个备份目录里（credentials.json、claude.json）
            except (CamError, OSError) as e:  # 登录没退成：文件搬回去，账号保持原样
                put_back()
                raise CamError(f"没能退出这个号在 Claude Code 里的登录，账号没有移除：{e}")
            data["active"]["claude_code"] = None
            data.pop("live_mismatch", None)
            # 这份登录要是还暂存着等核对（认不出主人时放的），一起丢掉：不然以后核对出来又把这个号建回来
            pend = store.load_secret(PENDING_ID)
            if pend and (pend.get("candidate") == acc["id"]
                         or token_fp((pend.get("claudeAiOauth") or {}).get("refreshToken") or "") == live_fp):
                store.delete_secret(PENDING_ID)
                data.pop("live_unverified", None)
        if data["active"].get("claude_desktop") == acc["id"]:
            data["active"]["claude_desktop"] = None
        data["accounts"] = [a for a in data["accounts"] if a["id"] != acc["id"]]
        data["rules"] = [r for r in data.get("rules", []) if r.get("account") != acc["id"]]
        store.save(data)
        return acc, d, leave


def removed_message(acc, logged_out, running=0):
    """移除之后说的一句话（面板的提示和命令行共用）。running：退出登录时还在跑的 claude 会话数。"""
    if not logged_out:
        return f"已移除 {acc['label']}。Claude Code 的项目和会话都还在，凭据在备份目录里"
    tail = (f"还有 {running} 个 Claude Code 会话开着，用的是这个号的登录：把它们关掉，不然它们可能把这个登录写回来、又被当成新账号导入。"
            if running else "")
    return (f"已移除 {acc['label']}，并退出了它在 Claude Code 里的登录（凭据在备份目录里）。"
            f"{tail}现在 Claude Code 是没登录的状态，切换到别的账号就能接着用")


# --------------------------------------------------------------------------- Web 服务

def panel_html(name="panel.html"):
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "..", "web", name), os.path.join(here, name)):
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                return f.read()
    return f"<h1>{name} not found</h1><p>请把 web/{name} 放在 cam.py 旁边。</p>"


def mini_html():
    """菜单栏小工具点开的卡片小面板（SwiftBar 的 webview），和面板用同一套接口。"""
    return panel_html("mini.html")


def flag_font():
    """面板用的国旗字体 web/flags.woff2（Twemoji 国旗，CC-BY 4.0）：Windows 自带的字体显示不了国旗时面板才来取。找不到返回 None。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "..", "web", "flags.woff2"), os.path.join(here, "flags.woff2")):
        try:
            with open(p, "rb") as f:
                return f.read()
        except OSError:
            continue
    return None


def server_token(store):
    p = os.path.join(store.root, "server-token")
    try:
        with open(p) as f:
            t = f.read().strip()
            if t:
                return t
    except FileNotFoundError:
        pass
    t = pysecrets.token_urlsafe(24)
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # 建文件时就只有自己能读，不留先建再改权限的窗口
    except FileExistsError:  # 已有但是空的：照常覆盖
        fd = os.open(p, os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(t)
    if not IS_WIN:
        os.chmod(p, 0o600)
    return t


def identify_account(store, key):
    import cam_identity
    account = find_account(store.load(), key)
    if account.get("kind") == "claude_desktop":
        try:
            found = cam_identity.read_desktop_identity(desktop_profile_dir(store, account), account.get("desktop_account_uuid"))
            with store.lock():
                fresh = store.load()
                current = find_account(fresh, account["id"])
                verified = cam_identity.read_desktop_identity(desktop_profile_dir(store, current), current.get("desktop_account_uuid"))
                if found != verified:
                    raise CamError("识别期间客户端登录发生变化，请重试")
                current.update(found)
                store.save(fresh)
        except cam_identity.IdentityError as error:
            raise CamError(str(error)) from error
    elif account.get("kind") in ("claude_code", "claude_web"):
        refresh_usage(store, account["id"], allow_token_refresh=False)
    else:
        raise CamError("这个账号类型的邮箱请手动填写")
    data = store.load()
    if not find_account(data, account["id"]).get("email"):
        raise CamError("暂时无法识别邮箱，请确认对应账号已登录，或手动填写")
    result = public_state(store, data)
    result["identity_message"] = "已从对应账号的登录资料补全邮箱"
    return result


def vault_route(store, method, parts, body=None):
    """可选账号库模块按需加载，未安装加密依赖时不影响其它功能。"""
    try:
        import cam_vault
        import cam_mailbox
    except ImportError as error:
        raise CamError("账号库需要安装依赖：python3 -m pip install -r scripts/requirements-vault.txt") from error
    body = body or {}
    try:
        if method == "GET" and parts == ["vault"]:
            return cam_vault.status(store)
        if method == "POST" and parts in (["vault", "setup"], ["vault", "unlock"]):
            return getattr(cam_vault, parts[1])(store, body)
        if method == "POST" and parts == ["vault", "lock"]:
            return cam_vault.lock(store)
        if method == "POST" and parts == ["vault", "entries"]:
            return cam_vault.save_entry(store, body)
        if method == "POST" and parts == ["vault", "detect"]:
            return cam_mailbox.detect((body or {}).get("email"))
        if len(parts) == 3 and parts[:2] == ["vault", "oauth"] and method == "GET":
            return cam_mailbox.oauth_status(store, parts[2])
        if len(parts) >= 3 and parts[:2] == ["vault", "entries"]:
            if len(parts) == 3 and method == "DELETE":
                return cam_vault.delete_entry(store, parts[2])
            if len(parts) == 4 and method == "POST":
                if parts[3] == "reveal":
                    return cam_vault.reveal_entry(store, parts[2])
                if parts[3] == "connect":
                    return cam_mailbox.connect(store, parts[2])
                if parts[3] == "messages":
                    return cam_mailbox.messages(store, parts[2], body)
                if parts[3] == "message":
                    return cam_mailbox.message(store, parts[2], body)
                if parts[3] == "open-verification":
                    return open_verification_url(store, parts[2], body.get("url"))
        raise CamError("未找到账号库接口")
    except (cam_vault.VaultError, cam_mailbox.MailboxError) as error:
        raise CamError(str(error)) from error


def open_in_browser(url):
    """用系统默认浏览器打开地址。调用方自己负责检查地址是否可信。"""
    if IS_MAC:
        command = ["open", url]
    elif IS_WIN:
        command = ["rundll32.exe", "url.dll,FileProtocolHandler", url]
    else:
        command = ["xdg-open", url]
    try:
        subprocess.run(command, check=True, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        raise CamError("系统浏览器未打开，请复制地址重试") from error


def open_external_url(url):
    import cam_identity
    if not cam_identity.allowed_external_url(url):
        raise CamError("只允许打开 Google / Microsoft 授权页或 Claude / Anthropic 的 HTTPS 验证地址")
    open_in_browser(url)
    return {"ok": True}


def open_verification_url(store, entry_id, url):
    import cam_identity
    import cam_vault
    if not cam_identity.allowed_external_url(url):
        raise CamError("验证链接必须是 Claude / Anthropic 官方 HTTPS 地址")
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if not any(host == domain or host.endswith("." + domain) for domain in ("claude.ai", "claude.com", "anthropic.com")):
        raise CamError("验证链接必须是 Claude / Anthropic 官方 HTTPS 地址")
    with desktop_operation_lock(store):
        entry = cam_vault.get_entry(store, entry_id)
        if entry.get("account_id"):
            account = find_account(store.load(), entry["account_id"])
            if account.get("email") and entry.get("email") and account["email"].casefold() != entry["email"].casefold():
                raise CamError("绑定的 Claude 账号与邮箱条目不一致，请先核对绑定关系")
            if account.get("kind") == "claude_web":
                open_web_account(store, account, url=url)
                return {"ok": True, "message": "已在绑定账号的独立浏览器窗口打开验证链接"}
            if account.get("kind") == "claude_desktop":
                expected = os.path.normcase(os.path.realpath(desktop_profile_dir(store, account)))
                processes = _desktop_processes()
                if not processes or any(profile != expected for _, profile in processes):
                    raise CamError("请先打开绑定的 Claude 桌面版账号，并在那个窗口发起邮箱登录，再打开验证链接；验证时不会重启客户端。")
        open_external_url(url)
        return {"ok": True, "message": "已在本机浏览器打开验证链接，客户端保持运行"}


def make_handler(store, token):
    import http.server  # noqa: PLC0415  用到才加载，见文件开头 import 处的说明

    class H(http.server.BaseHTTPRequestHandler):
        server_version = f"cam/{VERSION}"
        timeout = 30  # 一条连接最多等 30 秒：不让谁开着连接不说话把线程占住

        def log_message(self, fmt, *args):
            if os.environ.get("CAM_VERBOSE"):
                super().log_message(fmt, *args)

        def _send(self, code, obj=None, ctype="application/json; charset=utf-8", raw=None, cache="no-store"):
            body = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode()
            gz = len(body) > GZIP_MIN_BYTES and not ctype.startswith("font/") and accepts_gzip(self.headers.get("Accept-Encoding"))
            if gz:  # 面板页面 180 多 KB，压缩后 60 多 KB：手机、隔着 Tailscale 打开快不少
                import gzip  # noqa: PLC0415
                body = gzip.compress(body, 5)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")  # 面板记着令牌：不能被别的网页用 iframe 套起来骗点
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _authed(self):
            h = self.headers.get("Authorization", "")
            got = h[7:] if h.startswith("Bearer ") else ""
            return pysecrets.compare_digest(got.encode(), token.encode())

        def _body(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise CamError("Content-Length 不是数字")
            if n < 0 or n > 1_000_000:  # 负数会让 read(-1) 一直等到对方断开
                raise CamError("请求过大")
            if not n:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode())
            except json.JSONDecodeError:
                raise CamError("请求体不是合法 JSON")

        def _route(self, method):
            path = urllib.parse.urlparse(self.path).path
            if method == "GET" and path in ("/", "/index.html"):
                return self._send(200, raw=panel_html().encode(), ctype="text/html; charset=utf-8")
            if method == "GET" and path == "/mini":
                return self._send(200, raw=mini_html().encode(), ctype="text/html; charset=utf-8")
            if method == "GET" and path == "/manifest.webmanifest":
                return self._send(200, MANIFEST, ctype="application/manifest+json")
            if method == "GET" and path == "/flags.woff2":  # 国旗字体：不带密钥，不用令牌；woff2 本来就压缩过，不再 gzip，浏览器缓存一天
                font = flag_font()
                if font is None:
                    return self._send(404, {"error": "not found"})
                return self._send(200, raw=font, ctype="font/woff2", cache="public, max-age=86400")
            if not path.startswith("/api/"):
                return self._send(404, {"error": "not found"})
            if not self._authed():
                return self._send(401, {"error": "需要访问令牌"})
            parts = [p for p in path.split("/") if p][1:]
            try:
                if parts[:1] == ["vault"]:
                    return self._send(200, vault_route(store, method, parts, self._body() if method == "POST" else {}))
                if method == "POST" and parts == ["open-external"]:
                    return self._send(200, open_external_url(self._body().get("url")))
                if method == "POST" and parts == ["open-panel"]:  # 卡片小面板里点“管理面板”：在这台电脑的浏览器里打开，带上要看的页签
                    body = self._body()
                    tab = body.get("tab") if isinstance(body, dict) else None
                    return self._send(200, {"ok": True, "url": open_panel(store, self.server.server_address[1], tab)})
                if method == "GET" and parts == ["state"]:
                    return self._send(200, public_state(store, store.load()))
                if method == "POST" and parts == ["refresh"]:
                    data = refresh_usage(store, self._body().get("id"))
                    return self._send(200, public_state(store, data))
                if method == "POST" and parts == ["refresh", "current"]:
                    # 打开面板、点开卡片时自动来的：只查当前账号，刚查过就不查，不续登录（单独一个地址：老版本的后端不认识它，不会当成“全部刷新”）
                    return self._send(200, public_state(store, refresh_current_usage(store)[0]))
                if method == "POST" and parts == ["history", "clean"]:
                    # 命令历史里带密钥的命令：不带 apply 只数有几条，{"apply": true} 才去掉（面板先数给人看、确认了再清）
                    return self._send(200, history_clean_view(store, self._body().get("apply") is True))
                if method == "GET" and parts == ["local-usage"]:
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    if q.get("range"):  # 管理面板：按小时 / 天 / 周 / 月的柱子、明细、热力图
                        return self._send(200, local_report(store.load(), q["range"][0]))
                    try:
                        days = max(1, min(365, int((q.get("days") or ["30"])[0])))
                    except ValueError:
                        raise CamError("days 要是天数")
                    return self._send(200, local_usage(store.load(), days))
                if method == "GET" and parts == ["sessions"]:  # 会话页：这台电脑上正在跑的 Claude Code
                    return self._send(200, sessions_view(store.load()))
                if method == "GET" and len(parts) == 2 and parts[0] == "sessions":  # 一个会话的上下文组成（估的）
                    return self._send(200, session_detail(store.load(), urllib.parse.unquote(parts[1])))
                if method == "GET" and parts == ["usage-samples"]:  # 7 天额度的节奏线
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    return self._send(200, usage_samples_view(store, store.load(), (q.get("id") or [None])[0]))
                if method == "GET" and parts == ["menubar"]:  # 卡片小面板的“设置”页
                    return self._send(200, menubar_settings(store))
                if method == "PUT" and parts == ["menubar"]:
                    return self._send(200, save_menubar_settings(store, self._body()))
                if method == "GET" and parts == ["rules"]:
                    return self._send(200, rules_view(store.load()))
                if method == "PUT" and parts == ["rules"]:
                    return self._send(200, save_rules(store, self._body()))
                if method == "DELETE" and parts == ["pending-switch"]:
                    cancel_pending_switch(store)
                    return self._send(200, public_state(store, store.load()))
                if method == "GET" and parts == ["service-check"]:  # ?run=随机串：界面拿它到 /api/progress 问做到哪一步了
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    prog = progress_open((q.get("run") or [None])[0])
                    try:
                        res = {"items": service_check(store, prog)}
                    finally:  # 先把进度记成做完再回结果：页面一拿到结果就来问最后一次进度
                        if prog:
                            prog.close()
                    return self._send(200, res)
                if method == "GET" and parts == ["progress"]:  # “重新检测”“全面体检”做到哪一步了：只有步骤名和状态
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    return self._send(200, progress_view((q.get("run") or [None])[0]))
                if method == "GET" and parts == ["checkup"]:  # 全面体检，同 cam doctor --json。只有脚本版有：桌面版返回 404，面板据此隐藏按钮
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    if (q.get("probe") or [""])[0]:
                        return self._send(200, {"ok": True})
                    prog = progress_open((q.get("run") or [None])[0])  # ?run=随机串：进度到 /api/progress 问
                    try:
                        res = full_checkup(store, offline=bool((q.get("offline") or [""])[0]), prog=prog)
                    finally:
                        if prog:
                            prog.close()
                    return self._send(200, res)
                if method == "GET" and parts == ["env-fix"]:  # 一键清理要改什么。只有脚本版有：桌面版返回 404，面板据此隐藏按钮
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    if (q.get("probe") or [""])[0]:
                        return self._send(200, {"ok": True})
                    # ?run=随机串：做到哪一步到 /api/progress 问（面板的进度卡）。联网查版本和读本机设置同时做
                    prog = progress_open((q.get("run") or [None])[0]) or NO_PROGRESS
                    for k, label in ENV_FIX_STEPS:
                        prog.add(k, label)
                    try:
                        # 面板：服务进程的 PATH 可能和你的终端不一样，卸载、升级只提示，到终端里跑 cam env fix
                        plan = env_fix_plan(_latest_soon(prog, bool((q.get("offline") or [""])[0])), auto_install=False, prog=prog)
                        res = env_plan_view(store, plan)
                    finally:
                        prog.close()
                    return self._send(200, res)
                if method == "POST" and parts == ["env-fix"]:
                    # {"apply": true, "digest", "force"?, "optional"?}：当场重新算一遍要改什么（不信请求里的），和面板上确认过的那份
                    # （digest）不一样就不改，让人重新看；{"apply": true, "only": "defaults", "digest_defaults"}：只关默认开着的那几项；
                    # {"undo": true} 撤销上一次
                    b = self._body()
                    if b.get("undo"):
                        return self._send(200, env_fix_undo(store))
                    if b.get("apply") is not True:
                        raise CamError("要改请带 apply: true")
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    prog = progress_open((q.get("run") or [None])[0]) or NO_PROGRESS
                    for k, label in ENV_APPLY_STEPS:
                        prog.add(k, label)
                    try:
                        # 这里不联网查最新版本：面板上升级只提示、不替人做（auto_install=False），查到查不到要改的东西都一样，
                        # 连不上时白等几秒
                        plan = tracked(prog, "recheck", lambda: env_fix_plan(None, auto_install=False))()
                        if b.get("only") == "defaults":  # 只关“Claude Code 默认开着的”里能关的几项，不做清理
                            if b.get("digest_defaults") != plan["digest_defaults"]:
                                raise CamError("要改的东西和你刚才看到的不一样了（有人改了配置），重新点一次“一键清理”看清单")
                            res = env_fix_apply(store, plan, only="defaults", prog=prog)
                        elif b.get("digest") != plan["digest"] or (b.get("optional") is True and b.get("digest_optional") != plan["digest_optional"]):
                            raise CamError("要改的东西和你刚才看到的不一样了（有人改了配置或环境变量），重新点一次“一键清理”看清单")
                        else:
                            res = env_fix_apply(store, plan, force=bool(b.get("force")), optional=b.get("optional") is True, prog=prog)
                    finally:
                        prog.close()
                    return self._send(200, res)
                if method == "GET" and parts == ["claude-version"]:  # 面板的 Claude Code 版本卡片。只有脚本版有：桌面版 404，面板不显示
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    return self._send(200, cc_version_view(store, refresh=bool((q.get("refresh") or [""])[0])))
                if method == "POST" and parts == ["claude-update"]:  # {"when_closed"?: 关掉后自动升级, "cancel"?: 取消}
                    b = self._body()
                    return self._send(200, claude_update_run(store, when_closed=b.get("when_closed") is True, cancel=b.get("cancel") is True))
                if method == "GET" and parts == ["claude-uninstall"]:  # 卸载前给人看的：每一份在哪、怎么卸
                    return self._send(200, {"targets": [{k: (short_path(v) if k == "path" else v) for k, v in t.items() if k in ("path", "kind", "how", "auto")}
                                                        for t in uninstall_targets()],
                                            "extras": uninstall_extras_text(uninstall_extras())})
                if method == "POST" and parts == ["claude-uninstall"]:  # {"reinstall"?}：卸载（配置不动），reinstall 时卸完用官方安装器装一份
                    b = self._body()
                    res = env_uninstall()
                    if b.get("reinstall") is True and not res["failed"]:
                        ok, msg = env_native_install()
                        res["installed_ok"], res["install_message"] = ok, msg
                    return self._send(200, {**res, "version": cc_version_view(store, refresh=True)})
                if method == "POST" and parts == ["claude-install"]:  # 没装时用官方安装器装一份
                    if claude_installs():
                        raise CamError("已经装了 Claude Code；要重装用“重新安装”")
                    ok, msg = env_native_install()
                    if not ok:
                        raise CamError(f"安装没成功：{msg}")
                    return self._send(200, {"message": msg or "安装完成", "version": cc_version_view(store, refresh=True)})
                if method == "GET" and parts == ["desktop-uninstall"]:  # 卸载桌面版要动什么，只看不改。只有脚本版有
                    return self._send(200, desktop_uninstall_view(store))
                if method == "POST" and parts == ["desktop-uninstall"]:  # {"keep_data"?, "keychain"?}：卸载桌面版，数据搬到备份
                    b = self._body()                                      # {"undo": true}：把搬走的数据搬回去；{"drop_backups": true}：删掉数据备份
                    if b.get("undo") is True:
                        return self._send(200, desktop_uninstall_undo(store))
                    if b.get("drop_backups") is True:
                        return self._send(200, desktop_uninstall_drop_backups(store))
                    return self._send(200, desktop_uninstall(store, keep_data=b.get("keep_data") is True, keychain=b.get("keychain") is True))
                if method == "GET" and parts == ["env-wipe"]:  # “全部清掉”要动什么，只看不改。只有脚本版有
                    return self._send(200, env_wipe_plan(store))
                if method == "POST" and parts == ["env-wipe"]:  # {"confirm": "全部清掉", "force"?}：一步一步做完，回每一步的结果和还剩什么
                    b = self._body()
                    if b.get("confirm") != WIPE_CONFIRM:
                        raise CamError(f"要全部清掉请带 confirm: “{WIPE_CONFIRM}”")
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    prog = progress_open((q.get("run") or [None])[0]) or NO_PROGRESS
                    for k, label in ENV_WIPE_STEPS:
                        prog.add(k, label)
                    try:
                        force = b.get("force") is True and isinstance(running_claude_processes(), ProcsUnknown)
                        res = env_wipe(store, force=force, prog=prog)
                    finally:
                        prog.close()
                    return self._send(200, res)
                if method == "GET" and parts == ["env-leftovers"]:  # 残留检查：还剩什么和 Claude 有关的，只看不改。只有脚本版有
                    return self._send(200, env_leftovers(store))
                if method == "GET" and parts == ["env-purge"]:  # 彻底清理要先给人看的：移走哪些、能不能恢复
                    # 大小限时量，没量完的是空的、"sizing" 为真：面板隔两秒带 ?sizes=1 再问（只回大小那几样）
                    # 有 claude 开着时确认按钮点不了：面板隔几秒带 ?running=1 再问（只回还有几个开着、是哪几个），退干净了按钮自己亮
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    if (q.get("running") or [""])[0]:
                        return self._send(200, env_purge_running())
                    return self._send(200, env_purge_view(store, sizes_only=bool((q.get("sizes") or [""])[0])))
                if method == "POST" and parts == ["env-purge"]:
                    # {"purge": true, "confirm": "彻底清理"}：移走整个 Claude Code 配置（要带上这四个字，免得误点），
                    # 再带 drop_backups: true 把以前留下的备份删掉、no_backup: true 这次的也不留（都恢复不了）；
                    # {"restore": true}：放回去；{"drop_backups": true, "confirm": "删除备份"}：只删以前留下的备份，不清理；
                    # {"quit_running": true, "confirm": "结束 claude"}：把还开着的 claude 结束掉（不清理），回还剩哪几个；
                    # 清理时再带 force: true：进程查不出来、人说已经都退了，照样清理（查得出有 claude 开着时不认）
                    b = self._body()
                    if b.get("restore") is True:
                        return self._send(200, env_purge_restore(store))
                    if b.get("purge") is not True and b.get("quit_running") is True:
                        if b.get("confirm") != "结束 claude":
                            raise CamError("要结束还开着的 claude 请带 quit_running: true 和 confirm: “结束 claude”")
                        return self._send(200, quit_claude_processes())
                    if b.get("purge") is not True and b.get("drop_backups") is True:
                        if b.get("confirm") != "删除备份":
                            raise CamError("要删除备份请带 drop_backups: true 和 confirm: “删除备份”")
                        return self._send(200, {"dropped": env_purge_drop_backups(store)})
                    if b.get("purge") is not True or b.get("confirm") != "彻底清理":
                        raise CamError("要彻底清理请带 purge: true 和 confirm: “彻底清理”")
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    prog = progress_open((q.get("run") or [None])[0]) or NO_PROGRESS
                    for k, label in ENV_PURGE_STEPS:
                        prog.add(k, label)
                    try:
                        force = b.get("force") is True and isinstance(running_claude_processes(), ProcsUnknown)
                        res = env_purge_run(store, force=force, drop_backups=b.get("drop_backups") is True,
                                            keep_backup=b.get("no_backup") is not True, prog=prog)
                    finally:
                        prog.close()
                    return self._send(200, res)
                if method == "GET" and parts == ["update"]:  # 只有脚本版有：桌面版的服务返回 404，面板据此隐藏“检查更新”
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    if (q.get("saved") or [""])[0]:
                        return self._send(200, saved_update_check() or {"checked_at": None, "version": VERSION})
                    return self._send(200, update_check())
                if method == "POST" and parts == ["update"]:
                    res = apply_update(restart_later=True)
                    # 更新了：这个服务几秒内自己用新代码重启（watch_code），页面等它回来就刷新
                    return self._send(200, dict(res, restarting=bool(res.get("updated")) and code_watch_on()
                                                and code_stamp_now() != CODE_STAMP))
                if method == "GET" and parts == ["privacy"]:
                    return self._send(200, privacy_view(store))
                if method == "PUT" and parts == ["privacy"]:
                    return self._send(200, save_privacy(store, self._body()))
                if method == "DELETE" and parts == ["privacy", "history"]:
                    return self._send(200, clear_region_history(store))
                if method == "GET" and parts == ["guard"]:
                    p = risk_prefs(store.load())
                    return self._send(200, {"guard_on": p["guard_on"], "guard_min_score": p["guard_min_score"]})
                if method == "PUT" and parts == ["guard"]:
                    b = self._body()
                    p = save_guard_prefs(store, on=b.get("guard_on"), min_score=b.get("guard_min_score"))
                    return self._send(200, {"guard_on": p["guard_on"], "guard_min_score": p["guard_min_score"]})
                if method == "POST" and parts == ["accounts"]:
                    b = self._body()
                    label = label_arg(b.get("label"))
                    if b.get("kind") == "claude_code":
                        import_current(store, label)
                    else:
                        add_account(store, b.get("kind"), label, email=b.get("email"),
                                    session_key=b.get("session_key"), api_key=b.get("api_key"),
                                    admin_key=b.get("admin_key"), app_mode=b.get("app_mode"),
                                    use_current=b.get("use_current"))
                    return self._send(200, public_state(store, store.load()))
                if len(parts) >= 2 and parts[0] == "accounts":
                    aid = parts[1]
                    if method == "GET" and parts[2:] == ["diagnostic"]:  # 面板“导出诊断”：报告 + Markdown + 文件名
                        rep = account_diagnostic(store, store.load(), aid)
                        return self._send(200, {"report": rep, "text": diagnostic_text(rep), "filename": diagnostic_filename(rep)})
                    if method == "POST" and parts[2:] == ["appeal"]:  # 申诉表两格的草稿，{"purpose", "tasks", "facts", "note"} 都可以不带。只有脚本版有
                        return self._send(200, appeal_draft(store.load(), aid, self._body()))
                    if method == "POST" and parts[2:] == ["identify"]:
                        return self._send(200, identify_account(store, aid))
                    if method == "POST" and parts[2:] == ["switch"]:
                        b = self._body()
                        return self._send(200, api_switch(store, aid, b.get("mode"), force_guard=bool(b.get("force_guard"))))
                    if method == "POST" and parts[2:] == ["open"]:
                        acc = find_account(store.load(), aid)
                        if acc.get("kind") == "claude_desktop":
                            return self._send(200, {"ok": True, "message": open_desktop_account(store, acc)})
                        open_web_account(store, acc)
                        return self._send(200, {"ok": True, "message": "已在电脑上打开浏览器窗口"})
                    if method == "PATCH" and len(parts) == 2:
                        update_manual(store, aid, self._body())
                        return self._send(200, public_state(store, store.load()))
                    if method == "DELETE" and len(parts) == 2:  # ?logout=1：当前登录的号，退出登录并移除
                        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                        acc, _, out = remove_account(store, aid, logout=(q.get("logout") or [""])[0] == "1")
                        running = len(running_claude_processes()) if out else 0
                        return self._send(200, dict(public_state(store, store.load()),
                                                    removed={"logged_out": out, "running": running,
                                                             "message": removed_message(acc, out, running)}))
                return self._send(404, {"error": "not found"})
            except CamError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def do_GET(self):
            with SERVE_BUSY.hold():  # 用新代码重启前等手上的请求做完
                self._route("GET")

        def do_POST(self):
            with SERVE_BUSY.hold():
                self._route("POST")

        def do_PATCH(self):
            with SERVE_BUSY.hold():
                self._route("PATCH")

        def do_DELETE(self):
            with SERVE_BUSY.hold():
                self._route("DELETE")

        def do_PUT(self):
            with SERVE_BUSY.hold():
                self._route("PUT")

    return H


MANIFEST = {"name": "Claude 账号管理", "short_name": "Claude 账号", "start_url": "/", "display": "standalone",
            "background_color": "#F4F2EC", "theme_color": "#F4F2EC"}


def lan_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


def ThreadingServer(address, handler):
    """面板用的 HTTP 服务，每个请求一个线程。"""
    import http.server  # noqa: PLC0415  用到才加载，见文件开头 import 处的说明
    import socketserver  # noqa: PLC0415

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def handle_error(self, request, client_address):
            # 对面没等回答就断开了（关掉面板、卡片收起、刷新页面）：不是出错，不往日志里打一屏调用栈
            if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
                return
            super().handle_error(request, client_address)

    return Server(address, handler)


def api_switch(store, aid, mode=None, force_guard=False):
    """面板 / 桌面版的切换。有会话在跑且没指定 mode：让前端先问用户；mode=wait：登记等待；mode=now：直接切。
    force_guard=True 跳过切换拦截。"""
    data = store.load()
    target = find_account(data, aid)
    if not force_guard:
        guard = switch_guard_check(data)
        if not guard["ok"]:
            if guard.get("blocked"):
                return {"ok": False, "guard_blocked": True, "blocked": guard["blocked"],
                        "warned": guard.get("warned", []), "score": guard["score"],
                        "account": target["id"], "label": target["label"]}
            if guard.get("warned"):
                return {"ok": False, "guard_warned": True, "warned": guard["warned"],
                        "score": guard["score"], "account": target["id"], "label": target["label"]}
    risks = [r for r in risk_items(data) if r["level"] in ("warn", "bad")]  # 只提醒，不拦
    procs = running_claude_processes() if target["id"] != data["active"].get("claude_code") else []
    if procs and mode != "now":
        if mode != "wait":
            return {"ok": False, "choice_required": True, "running_claude": len(procs), "account": target["id"],
                    "label": target["label"], "risks": risks,
                    "message": running_summary(procs) + "。等它们结束后再切换不会打断正在跑的任务；现在就切的话它们需要重开。"}
        with store.lock():
            data = store.load()
            defer_switch(data, target["id"], "manual")
            store.save(data)
        return {"ok": True, "changed": False, "deferred": True, "running_claude": len(procs), "account": target["id"],
                "risks": risks,
                "message": f"有 {len(procs)} 个 claude 会话在运行，等它们退出后会自动切换到 {target['label']}"}
    acc, backup, changed = switch_code_account(store, aid, force=True)  # 到这里：没有会话在跑，或用户选了“现在就切”
    procs = running_claude_processes() if changed else []
    msg = (f"已切换到 {acc['label']}。" + (running_warning(procs) or "正在运行的 claude 会话需要重启")
           if changed else "已经是当前账号")
    risk_check = None
    if changed:
        try:
            check_region(store, max_age=0)
            data = store.load()
            sc = risk_score(risk_items(data))
            risk_check = {"score": sc["score"], "grade": sc["grade"], "label": sc["label"]}
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "changed": changed, "account": acc["id"], "running_claude": len(procs), "message": msg,
            "backup": backup, "risks": risks, "risk_check": risk_check}


def notify(title, body):
    """弹一条系统通知：macOS 用 osascript，其它系统有 notify-send 就用它，都没有就不弹。出错不影响调用方。

    标题和正文作为参数传给脚本，不拼进 AppleScript 源码，引号、中文都不用转义。CAM_NO_NOTIFY=1 可关掉。
    """
    if os.environ.get("CAM_NO_NOTIFY"):
        return
    if IS_MAC:
        cmd = ["osascript", "-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
               "-e", "end run", title, body]
    elif not IS_WIN and shutil.which("notify-send"):
        cmd = ["notify-send", title, body]
    else:
        return
    try:
        subprocess.run(cmd, timeout=5, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass


ALERT_SOON_DAYS = 3  # 到期日前几天提醒
EXHAUSTED_AT = 99.5  # 某个额度窗口用到这么多算用满了，过了重置时间提醒一声“恢复了”
ALERT_WINDOWS = (("five_hour", "5 小时"), ("seven_day", "7 天"))


def due_alerts(data, st, now=None, today=None):
    """后台每轮刷新用量之后要弹的通知 [(标题, 正文)]。st 记着提醒过的（warned）和用满了等恢复的（exhausted），调用方负责保存。

    - 当前 Claude Code 号和有额度的网页号：5 小时、7 天额度超过阈值（cam rule alert，默认 90%）各提醒一次，每个额度窗口一次
    - 有额度的号（Claude Code、网页、桌面版）某个窗口用满了先记下来，过了它的重置时间提醒一次“恢复了”
    - 手动填了到期日、没勾自动续期的号：还剩 ALERT_SOON_DAYS 天以内提醒一次，过了到期日再提醒一次
    - Claude Code 号的登录（账号上的 login_expires_at，见 with_login_expiry）：还剩 LOGIN_ALERT_DAYS 天以内、剩 1 天、
      到期了各提醒一次；不在用的号也提醒（Claude Code 只提醒正在用的）。重新登录后到期时间变了，重新算
    规则和 Rust 版 alerts::due_alerts 一致（tests/shared/alerts.json）。"""
    now = time.time() if now is None else now
    today = today or dt.date.today()
    limit = rules_view(data)["alert_threshold"]
    act = (data.get("active") or {}).get("claude_code")
    accs = data.get("accounts") or []
    warned = list(st.get("warned") or [])
    exhausted = dict(st.get("exhausted") or {})
    out = []
    name_of = lambda a: a.get("label") or a.get("email") or a["id"]  # noqa: E731
    for a in accs:
        u = a.get("usage") or {}
        for key, wname in ALERT_WINDOWS:
            w = u.get(key) or {}
            pct = w.get("utilization")
            if isinstance(pct, bool) or not isinstance(pct, (int, float)):
                continue
            resets = w.get("resets_at")
            if (a["id"] == act or a.get("kind") == "claude_web") and pct >= limit:
                k = f"{a['id']}|{resets}" if key == "five_hour" else f"{a['id']}|7d|{resets}"
                if k not in warned:
                    warned.append(k)
                    out.append((f"{name_of(a)} 的 {wname}额度已用 {pct:.0f}%", fmt_reset(resets)))
            t = parse_iso(resets)
            if pct >= EXHAUSTED_AT and t and t.timestamp() > now and a.get("kind") in ("claude_code", "claude_web", "claude_desktop"):
                exhausted.setdefault(f"{a['id']}|{key}|{resets}", {"id": a["id"], "window": key, "resets_at": resets})
    for k, e in list(exhausted.items()):
        t = parse_iso(e.get("resets_at"))
        if t and t.timestamp() > now:
            continue
        del exhausted[k]
        acc = next((a for a in accs if a["id"] == e.get("id")), None)
        if acc and t:
            wname = dict(ALERT_WINDOWS).get(e.get("window"), "")
            out.append((f"{name_of(acc)} 的 {wname}额度恢复了", f"{wname}额度已经重置，这个号可以接着用了"))
    for a in accs:
        m = a.get("manual") or {}
        if not m.get("expires_at") or m.get("auto_renew"):
            continue
        n = days_left(a, today)
        stage = None if n is None else "over" if n < 0 else "soon" if n <= ALERT_SOON_DAYS else None
        if not stage:
            continue
        k = f"{a['id']}|exp|{m['expires_at']}|{stage}"
        if k in warned:
            continue
        warned.append(k)
        if stage == "over":
            out.append((f"{name_of(a)} 已经过了到期日（{m['expires_at']}）", "续费了的话，在“编辑”里把到期日改一下"))
        else:
            out.append((f"{name_of(a)} 今天到期" if n == 0 else f"{name_of(a)} 还有 {n} 天到期（{m['expires_at']}）",
                        "要接着用就记得续费；续了在“编辑”里改到期日，或者勾上“自动续期”"))
    for a in accs:
        ms = a.get("login_expires_at")
        if a.get("kind") != "claude_code" or isinstance(ms, bool) or not isinstance(ms, (int, float)):
            continue
        n = login_days(ms, now)
        stage = "over" if n <= 0 else "1" if n <= 1 else str(LOGIN_ALERT_DAYS) if n <= LOGIN_ALERT_DAYS else None
        if not stage:
            continue
        k = f"{a['id']}|login|{int(ms)}|{stage}"
        if k in warned:
            continue
        warned.append(k)
        how = "菜单栏 / 托盘里点这个号的“重新登录”，或终端运行 cam login 加上它的名字（现在在用的登录不动）"
        if stage == "over":
            out.append((f"{name_of(a)} 的登录到期了", f"要重新登录才能接着用：{how}"))
        else:
            out.append((f"{name_of(a)} 的登录还剩 {n} 天", f"{LOGIN_EXPIRY_ADVICE}到期前重新登录一次：{how}"))
    st["warned"] = warned[-80:]
    st["exhausted"] = dict(list(exhausted.items())[-50:])
    return out


def errtext(e):
    """错误的一句话；CamError 带的“怎么办”也接在后面。"""
    advice = getattr(e, "advice", "")
    return f"{e}。{advice}" if advice else str(e)


# ---- 用了就查：两次定时刷新之间，当前 Claude Code 账号有新动静时补查一次它的用量（别的号照旧只在定时那一轮查）
QUICK_GAP = 60  # 秒：补查最快多久一次
QUICK_SETTLE = 5  # 秒：刚答完一轮先等这么久再查（Anthropic 那边记账要一点时间，查早了拿到的还是旧数字）
QUICK_FAIL_WAIT = 300  # 秒：补查没查到（断网、被限流）：歇这么久再试，定时那一轮照旧
_QUICK_LOCK = threading.Lock()
_QUICK_LAST = {"at": 0.0, "failed": False}  # 这个进程上一次补查是什么时候、查没查到（没查到时账号库里什么都不记）


def usage_quick_due(sessions, fetched, checked, failed, resets, now):
    """两次定时刷新之间，要不要现在给当前 Claude Code 账号补查一次用量。

    sessions：现在的各个会话（quick_sessions：钩子记的、Claude Code 自己记的）[{"state": "idle" / "busy" / "waiting",
    "since": 进入这个状态的时间, "written": 会话记录文件最后写入的时间}]；fetched：手上这份数字是什么时候取到的；checked：上一次去查是什么时候
    （没查到也算）；failed：上一次没查到；resets：这个号各额度窗口的重置时间。时间都是 Unix 秒，没有的是 None。

    - 还没取到过数字的不补查（留给定时那一轮：账号可能有问题）
    - 离上一次查不到 QUICK_GAP 秒的不查；上一次没查到的要歇 QUICK_FAIL_WAIT 秒
    - 取到数字之后有会话答完了一轮（状态变成“空闲”）、或者有额度窗口到了重置时间：补查。最近的那一下过去还不到
      QUICK_SETTLE 秒时先等等
    - 取到数字之后有会话的记录文件又写过（一轮还没答完，或者被打断了、没有“答完”的信号）：也补查
    规则和 Rust 版 usage::usage_quick_due 一致（tests/shared/usage_quick.json）。"""
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)  # noqa: E731
    if not num(fetched):
        return False
    if num(checked) and now - checked < (QUICK_FAIL_WAIT if failed else QUICK_GAP):
        return False
    sessions = [x for x in sessions or [] if isinstance(x, dict)]
    marks = [x.get("since") for x in sessions if x.get("state") == "idle"] + list(resets or [])
    marks = [t for t in marks if num(t) and fetched < t <= now]
    if marks:
        return now - max(marks) >= QUICK_SETTLE
    return any(num(x.get("written")) and x["written"] > fetched for x in sessions)


def refresh_current_usage(store, max_age=QUICK_GAP):
    """只查当前 Claude Code 账号的用量：后台“用了就查”（usage_quick_round）、打开面板或点开卡片时（/api/refresh/current）用。

    手上的数字是 max_age 秒以内取到的就不查；还没取到过数字的也不查（留给定时那一轮和“刷新用量”按钮，它们会把原因写出来）。
    返回 (数据, 结果)：True 查到了、False 没查到、None 没去查。只发一个请求，不续登录；没查到时账号库里什么都不记
    （见 refresh_usage 的 quick），记在这个进程里歇 QUICK_FAIL_WAIT 秒。"""
    with _QUICK_LOCK:  # 面板、卡片、后台同时来的排队：后到的看到刚查过，直接拿结果
        data = store.load()
        cur = (data.get("active") or {}).get("claude_code")
        acc = next((a for a in data["accounts"] if a["id"] == cur and a.get("kind") == "claude_code"), None)
        before = ((acc or {}).get("usage") or {}).get("fetched_at")
        got, now = _epoch(before), time.time()
        if got is None or now - got < max_age:
            return data, None
        if _QUICK_LAST["failed"] and 0 <= now - _QUICK_LAST["at"] < QUICK_FAIL_WAIT:
            return data, None
        data = refresh_usage(store, cur, allow_token_refresh=False, quick=True)
        after = next((a for a in data["accounts"] if a["id"] == cur), None)
        ok = bool(after) and ((after.get("usage") or {}).get("fetched_at") or before) != before
        _QUICK_LAST.update(at=now, failed=not ok)
        return data, ok


QUICK_REGISTRY_KEEP = 86400  # 秒：Claude Code 自己记的会话文件这么久没动过的不看（早就退出的会话留下的）


def quick_registry_entry(v, mtime):
    """Claude Code（新版）自己记的 <配置目录>/sessions/<pid>.json → usage_quick_due 要的 {"state", "since", "sid", "cwd"}。
    state 按 REGISTRY_STATES 换（shell 是答完了、后台还挂着命令，算空闲），不认识的是 None；since 是进入这个状态的时间：
    文件里的 statusUpdatedAt（毫秒），没有就用文件的修改时间 mtime。不是对象的返回 None。
    规则和 Rust 版 sessions::quick_registry_entry 一致（tests/shared/usage_quick.json）。"""
    if not isinstance(v, dict):
        return None
    ms = v.get("statusUpdatedAt")
    ok = isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms > 0
    txt = lambda k: v[k].strip() if isinstance(v.get(k), str) and v[k].strip() else None  # noqa: E731
    status = v.get("status")
    return {"state": REGISTRY_STATES.get(status) if isinstance(status, str) else None,
            "since": ms / 1000 if ok else mtime, "sid": txt("sessionId"), "cwd": txt("cwd")}


def quick_sessions():
    """现在有哪些会话、各自在干什么，整理成 usage_quick_due 要的样子：[{"state", "since", "written"}]。

    两个来源都看：cam 的钩子记的 session-state.json，和新版 Claude Code 自己记的 <配置目录>/sessions/<pid>.json
    （没装钩子也有）。同一个会话两边都有也没关系，规则只看“有没有哪个会话刚答完、记录又写过”。早就退出的会话留下的
    记录不用管：它们的时间都在取数之前。只读几个小文件和会话记录文件的修改时间，不数进程。"""
    out = []
    for rec in _load_session_state()["sessions"].values():
        if not isinstance(rec, dict):
            continue
        written = None
        if rec.get("transcript"):
            try:
                written = os.path.getmtime(rec["transcript"])
            except OSError:
                pass
        out.append({"state": rec.get("state"), "since": rec.get("since_ts"), "written": written})
    base = claude_config_dir()
    cutoff = time.time() - QUICK_REGISTRY_KEEP
    try:
        files = [e for e in os.scandir(os.path.join(base, "sessions")) if e.name.endswith(".json") and e.name[:-5].isdigit()]
    except OSError:
        files = []
    for f in files:
        try:
            mtime = f.stat().st_mtime
            if mtime < cutoff:
                continue
            e = quick_registry_entry(read_json(f.path, None), mtime)
        except (CamError, OSError, ValueError):  # Claude Code 正在写，读到一半
            continue
        if not e:
            continue
        written = None
        if e["cwd"] and e["sid"] and re.fullmatch(r"[A-Za-z0-9_-]+", e["sid"]):
            try:
                written = os.path.getmtime(os.path.join(base, "projects", project_dir_name(e["cwd"]), e["sid"] + ".jsonl"))
            except OSError:
                pass
        out.append({"state": e["state"], "since": e["since"], "written": written})
    return out


def usage_quick_round(store, st, tell):
    """后台两次定时刷新之间看一眼：当前 Claude Code 账号有新动静就补查一次用量（规则见 usage_quick_due），查到了顺便看要不要弹额度提醒。

    cam serve 每 5 秒来一次：平时只读账号库、钩子的记录文件和几个会话记录文件的修改时间，不联网、不数进程；
    到了要查的时候才发一个请求。st 里记上一次补查的时间和结果（菜单栏插件每分钟是个新进程，靠它记着）。返回补查到了没有。"""
    data = store.load()
    cur = (data.get("active") or {}).get("claude_code")
    acc = next((a for a in data["accounts"] if a["id"] == cur and a.get("kind") == "claude_code"), None)
    u = (acc or {}).get("usage") or {}
    fetched = _epoch(u.get("fetched_at"))
    if fetched is None:
        return False
    # 上一次去查：定时那一轮（checked_at）、别的进程的补查（st）、这个进程的补查，取最近的一次
    tried, bad = max((_epoch(u.get("checked_at")) or 0, bool(u.get("error"))),
                     (float(st.get("quick_at") or 0), bool(st.get("quick_failed"))),
                     (_QUICK_LAST["at"], _QUICK_LAST["failed"]))
    checked, failed = (tried, bad) if tried > fetched else (fetched, False)
    resets = [_epoch(w.get("resets_at")) for w in (u.get("five_hour"), u.get("seven_day")) if isinstance(w, dict)]
    now = time.time()
    if not usage_quick_due(quick_sessions(), fetched, checked, failed, resets, now):
        return False
    data, ok = refresh_current_usage(store, max_age=0)
    if ok is None:
        return False
    st["quick_at"], st["quick_failed"] = now, not ok
    if ok:
        for title, body in due_alerts(with_login_expiry(store, data), st):
            tell(title, body)
    return bool(ok)


def background_round(store, st, refresh_min, tell, import_live=True):
    """后台任务跑一轮：自动导入新登录、时间规则、等待切换、定时刷新用量和额度提醒。

    菜单栏插件每次运行跑一轮，cam serve 每隔几秒跑一轮，两边弹的通知一样（tell(标题, 正文)）。
    st 记两轮之间的状态（last_refresh、warned、last_error），调用方负责保存。任何一步出错都只记进
    last_error，不影响后面的步骤；last_error 留到下一次整轮（连刷新在内）都没出错才清掉。
    import_live=False 跳过自动导入（cam serve 在登录状态没变时用它省掉读钥匙串）。
    """
    failed = []

    def fail(step, e):
        failed.append(step)
        st["last_error"] = f"{step}：{errtext(e)}"

    if import_live:
        try:
            acc = auto_import(store)
            if acc:
                tell("发现新账号", f"已自动保存：{acc['label']}")
                st["last_refresh"] = 0
        except Exception as e:  # noqa: BLE001
            fail("自动导入", e)
    try:
        res = apply_time_rules(store)
        if res and res[2]:
            warn = running_warning(running_claude_processes()) or "正在运行的会话需要重启。"
            tell("已按规则切换账号", f"Claude Code 已切换到 {res[0]['label']}。{warn}")
    except Exception as e:  # noqa: BLE001
        fail("时间规则", e)
    try:
        res = apply_pending_switch(store)
        if res:
            tell("已切换账号", f"claude 会话已退出，Claude Code 已切换到 {res[0]['label']}"
                 + ("（时间规则）" if res[2] == "rule" else ""))
    except Exception as e:  # noqa: BLE001
        fail("等待切换", e)
        try:
            if not store.load().get("pending_switch"):  # 登记已作废（目标账号的登录失效了），不会再试，告诉用户一声
                tell("等待中的切换没有完成", str(e))
        except Exception:  # noqa: BLE001
            pass
    now = time.time()
    due = refresh_min > 0 and now - float(st.get("last_refresh") or 0) >= refresh_min * 60
    if refresh_min > 0 and not due:
        try:  # 两次定时刷新之间：本机换了网络、或者上次环境检测没连上到了重试的时候，补测一次
            if region_recheck_due(store.load(), st, refresh_min, now):
                check_region(store, max_age=0)
        except Exception as e:  # noqa: BLE001
            fail("环境检测", e)
        try:  # 两次定时刷新之间：当前账号刚用过（答完一轮、会话记录在写）就补查一次它的用量
            usage_quick_round(store, st, tell)
        except Exception as e:  # noqa: BLE001
            fail("补查用量", e)
    if due:
        st["last_refresh"] = now
        st["net"] = net_fingerprint() or st.get("net")  # 这一轮本来就要测，记下现在连的是哪张网
        try:
            env_err = []

            def env_check():
                try:
                    check_region(store)  # 界面常显的出口地区，随用量刷新一起更新
                except Exception as e:  # noqa: BLE001  检测出错不影响刷新用量
                    env_err.append(e)

            # 环境检测和刷新用量同时进行，互不等待（各自只在最后合并写回时加锁）
            t = threading.Thread(target=env_check, daemon=True)
            t.start()
            # 定时刷新不替不常用的账号续登录，见 refresh_usage
            data = refresh_usage(store, allow_token_refresh=False)
            t.join(REGION_CHECK_BUDGET + 2)
            if env_err:
                fail("环境检测", env_err[0])
            if not failed:  # 这一轮前面有哪步出过错就留着，体检里的“后台上一轮出错”才看得到
                st.pop("last_error", None)
            # 额度快满、用满后恢复、快到期、登录快到期：见 due_alerts（登录到期时间在各号保存的登录里，先带上）
            for title, body in due_alerts(with_login_expiry(store, data), st):
                tell(title, body)
        except Exception as e:  # noqa: BLE001
            fail("刷新用量", e)
    return st


GZIP_MIN_BYTES = 1024  # 比这小的回复不压缩


def accepts_gzip(header):
    """请求头 Accept-Encoding 里有没有 gzip（q=0 表示不要）。规则和 Rust 版 web::accepts_gzip 一致。"""
    for part in str(header or "").split(","):
        name, _, params = part.strip().partition(";")
        if name.strip().lower() in ("gzip", "*"):
            q = params.strip().lower()
            if q.startswith("q="):
                try:
                    if float(q[2:]) == 0:
                        continue
                except ValueError:
                    continue
            return True
    return False


def save_serve_state(store, st, refresh_min):
    """cam serve 后台的心跳（至多一分钟写一次）：cam doctor 据此说上一轮是多久前、有没有出错。不含密钥。"""
    lr = st.get("last_refresh")
    try:
        write_json_atomic(os.path.join(store.root, SERVE_STATE), {
            "pid": os.getpid(), "at": now_iso(), "refresh_min": refresh_min, "last_error": st.get("last_error"),
            "last_refresh": dt.datetime.fromtimestamp(lr, dt.timezone.utc).replace(microsecond=0).isoformat() if lr else None})
    except OSError:
        pass


PROC_ROLE = "cli"  # 这个进程是什么：cli（命令行）或 serve（后台的面板服务，见 serve）


SERVE_TICK = 5  # 秒：cam serve 的后台多久看一眼
SERVE_ROUND_KEYCHAIN = 30  # 秒：macOS 上整轮后台任务多久跑一次（每轮要读一次钥匙串；别的系统每次看一眼都是整轮）


def serve(store, host, port, auto_refresh_min):
    global PROC_ROLE
    PROC_ROLE = "serve"
    token = server_token(store)
    srv = ThreadingServer((host, port), make_handler(store, token))
    if not _SESSION_CACHE[0]:  # 先在后台把 claude 会话数数好：卡片第一次打开时 /api/state 不用等 ps
        threading.Thread(target=session_count, daemon=True).start()
    print(f"Web 面板已启动（Ctrl+C 退出）")
    print(f"  本机：  http://127.0.0.1:{port}/?t={token}")
    if host == "0.0.0.0":
        for ip in lan_ips():
            print(f"  局域网：http://{ip}:{port}/?t={token}")
        print("  手机和电脑在同一网络下打开上面的地址即可；在外网访问建议用 Tailscale 等组网工具，不要直接暴露端口。")
    def tell(title, body):
        print(f"[通知] {title}：{body}")
        notify(title, body)

    def watch():
        """后台：发现新登录自动导入；按间隔自动刷新用量；快用完时提醒。

        同一台电脑上只让一个进程做这些事（桌面版、cam serve、菜单栏插件谁先拿到后台锁谁做），
        避免几个进程同时轮询、同时刷新。拿到后台锁后菜单栏插件就不弹通知了，所以这里弹同样的系统通知
        （和插件走同一个 background_round），不只是打印出来：从菜单栏“打开管理面板”起的 cam serve 没有终端。
        """
        lease = store.background_lock()
        told = False
        last_fp = None
        st = {}
        last_err = last_exc = None
        beat, beat_key = 0.0, None
        whole = None  # 上一次跑整轮的时间
        while True:
            try:
                if lease.fd is None and not lease.try_acquire():
                    if not told:
                        told = True
                        print("[后台] 桌面版或另一个 cam serve 正在执行后台任务，这里只提供面板")
                    time.sleep(30)
                    continue
                if told:
                    told = False
                    print("[后台] 已接手后台任务")
                if whole is None or time.monotonic() - whole >= (SERVE_ROUND_KEYCHAIN if use_keychain() else 0):
                    whole = time.monotonic()
                    fp = live_fingerprint()
                    with SERVE_BUSY.hold():  # 续登录、写数据的半路上不让“代码换了”的重启把进程换掉
                        background_round(store, st, auto_refresh_min, tell, import_live=fp != last_fp)
                    last_fp = fp
                elif auto_refresh_min > 0:
                    # macOS 上整轮要读钥匙串，所以 SERVE_ROUND_KEYCHAIN 秒才跑一次；中间只看一眼当前账号要不要补查用量，
                    # 不然答完一轮最多要等半分钟菜单栏上的数字才动
                    with SERVE_BUSY.hold():
                        usage_quick_round(store, st, tell)
                if time.time() - beat >= 60 or (st.get("last_refresh"), st.get("last_error")) != beat_key:
                    beat, beat_key = time.time(), (st.get("last_refresh"), st.get("last_error"))
                    save_serve_state(store, st, auto_refresh_min)
                if st.get("last_error") != last_err:
                    last_err = st.get("last_error")
                    if last_err:
                        print(f"[后台] {last_err}", file=sys.stderr)
            except Exception as e:
                print("后台任务出错：", e, file=sys.stderr)
                if str(e) != last_exc:  # 每几秒一轮，同样的错只记一笔
                    last_exc = str(e)
                    bg_log(store, "cam serve", "后台任务出错：" + exc_brief())
            time.sleep(SERVE_TICK)

    def thread_died(a):
        """后台线程没接住的错：记进后台日志（菜单栏、托盘起的 cam serve 没有终端，不记就没人知道）。"""
        if not issubclass(a.exc_type, SystemExit):
            bg_log(store, "cam serve", f"线程 {getattr(a.thread, 'name', '?')} 出错退出：{a.exc_type.__name__}: {a.exc_value}")
        old_hook(a)

    old_hook = threading.excepthook
    threading.excepthook = thread_died
    threading.Thread(target=watch, daemon=True).start()
    threading.Thread(target=claude_update_waiter, args=(store,), daemon=True, name="claude-update-waiter").start()
    restart = threading.Event()
    if code_watch_on():
        threading.Thread(target=watch_code, args=(lambda: (restart.set(), srv.shutdown()),), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    except Exception:
        bg_log(store, "cam serve", "面板服务出错退出：" + exc_brief())
        raise
    if restart.is_set():
        bg_log(store, "cam serve", "代码换了新版本，用新代码重启", level="info")
        SERVE_BUSY.close(RESTART_WAIT)  # 已经不收新请求了；后台那一轮也不再开始，等手上的做完
        srv.server_close()
        relaunch_serve()


# ---- 代码换了新版本（面板里点的更新、cam update、git pull）：后台的 cam serve 用新代码重启自己。
# 不重启的话页面每次都从磁盘读最新的 panel.html，刷新后就是新页面配旧后端：新页面要的接口旧后端没有（404），整块不显示或报错
CODE_WATCH_SEC = float(os.environ.get("CAM_CODE_WATCH_SEC") or 3)  # 多久看一次自己的代码有没有换（测试里调短）
RESTART_WAIT = 90  # 重启前最多等正在处理的请求、后台那一轮做完多少秒


class ServeBusy:
    """面板服务手上正在做的事（处理中的请求、后台那一轮）：用新代码重启前等它们做完，不在续登录、写数据的半路上换掉进程。"""

    def __init__(self):
        self.n = 0
        self.closed = False
        self.cv = threading.Condition()

    @contextlib.contextmanager
    def hold(self):
        with self.cv:
            while self.closed:  # 正在换新代码：新的活不开始了，等着进程被换掉（请求那边就是连不上，页面会重试）
                self.cv.wait()
            self.n += 1
        try:
            yield
        finally:
            with self.cv:
                self.n -= 1
                self.cv.notify_all()

    def wait_idle(self, timeout):
        with self.cv:
            return self.cv.wait_for(lambda: self.n == 0, timeout)

    def close(self, timeout):
        """不再开始新的活，等手上的做完（最多 timeout 秒）。返回是不是都做完了。"""
        with self.cv:
            self.closed = True
            return self.cv.wait_for(lambda: self.n == 0, timeout)


SERVE_BUSY = ServeBusy()


def code_watch_on():
    return os.environ.get("CAM_NO_CODE_WATCH") != "1"


def update_running():
    """有 cam update 正在进行（拿着 update.lock）：快进、自检、不过就退回，这中间代码会变来变去，先别重启。"""
    lock = FileLock(os.path.join(cam_home(), "update.lock"))
    try:
        if not lock.try_acquire():
            return True
    except OSError:
        return False
    lock.release()
    return False


def new_code_problem():
    """磁盘上的新代码起不起得来：用它跑一次 cam --help。起得来返回 None，起不来返回原因（这时不重启，接着用旧代码）。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", CAM_NO_BG_CHECK="1", CAM_NO_NOTIFY="1")
    try:
        r = subprocess.run([sys.executable, os.path.abspath(__file__), "--help"], env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL, **NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    return None if r.returncode == 0 else brief(r.stderr or r.stdout, last=True) or f"退出码 {r.returncode}"


def watch_code(restart, interval=CODE_WATCH_SEC, rounds=None):
    """后台：代码换了（code_stamp_now() 和启动时的 CODE_STAMP 不一样）就调 restart() 用新代码重启。

    要连着两轮看到同一个新版本（git 写完了）、没有 cam update 正在进行（自检没过会退回），
    再用新代码跑一次 cam --help 起得来，才重启；起不来就接着用旧代码服务，免得面板直接没了，文件再变时再试。
    rounds 只给测试用：看几轮就返回。返回有没有调 restart。
    """
    seen = bad = None
    n = 0
    while rounds is None or n < rounds:
        n += 1
        time.sleep(interval)
        st = code_stamp_now()
        if st is None or st == CODE_STAMP or st == bad:
            seen = None
            continue
        if st != seen or update_running():
            seen = st
            continue
        problem = new_code_problem()
        if problem:
            bad = st
            print(f"[面板] 代码换了，但新代码起不来，先接着用现在的：{problem}", file=sys.stderr, flush=True)
            continue
        print("[面板] 代码换了新版本，用新代码重启", flush=True)
        restart()
        return True
    return False


def serve_relaunch_args():
    """重启自己用的命令行：同一个 Python、同样的解释器选项（-X utf8 这类）和参数，脚本换成绝对路径。"""
    orig = list(getattr(sys, "orig_argv", None) or [])  # Python 3.10+：[解释器, 选项…, 脚本, 参数…]
    flags = orig[1:len(orig) - len(sys.argv)] if len(orig) > len(sys.argv) else []
    return [sys.executable, *flags, os.path.abspath(__file__), *sys.argv[1:]]


def relaunch_serve():
    """用磁盘上的新代码重新起这个 cam serve：同样的参数、同一个端口。调用前已经关掉监听的端口。

    macOS / Linux：exec 换掉自己，进程号不变（systemd 的服务、终端里开的都还是它，锁跟着旧的文件句柄一起释放）。
    Windows 没有真正的 exec：起一个新的再退出自己；在终端里开的，新的接着往同一个窗口里输出。
    """
    args = serve_relaunch_args()
    for s in (sys.stdout, sys.stderr):
        try:
            s.flush()
        except (AttributeError, OSError, ValueError):
            pass
    if not IS_WIN:
        try:
            os.execv(sys.executable, args)
        except OSError as e:  # 换不过去：和 Windows 一样起一个新的再退出
            print(f"[面板] 没能原地换成新代码（{e}），另起一个", file=sys.stderr, flush=True)
    try:
        tty = sys.stdout.isatty()
    except (AttributeError, OSError, ValueError):
        tty = False
    kw = {"stdin": subprocess.DEVNULL, "close_fds": True}
    if not tty:  # 托盘、cam panel 在后台起的：和 ensure_panel 起的一样，不给它开窗口
        kw.update(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=BG_FLAGS)
    subprocess.Popen(args, **kw)
    os._exit(0)


def _panel_get(port, path, token=None, timeout=2):
    """向本机 port 上的面板发一个 GET，不走代理。返回 (状态码, 正文)；没连上是 (0, "")。"""
    import http.client  # noqa: PLC0415  用到才加载，见文件开头 import 处的说明
    import urllib.request  # noqa: PLC0415
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read().decode("utf-8", "replace")
        except OSError:
            return e.code, ""
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
        return 0, ""


def cam_panel_at(port, timeout=2):
    """本机 port 上听着的是不是 cam 的面板（cam serve 或桌面版）：不带令牌问一下，只有它会这样回 401。

    令牌只发给认出来的面板：端口被别的程序先占了，不能把令牌送上门。不走代理。
    """
    code, txt = _panel_get(port, "/api/state", timeout=timeout)
    if code != 401:
        return False  # 不要令牌就给看（或者没连上）：不是我们的
    try:
        return json.loads(txt).get("error") == "需要访问令牌"
    except (ValueError, AttributeError):
        return False


def panel_running(port, token, timeout=2):
    """本机 port 上是不是已经有一个用同一令牌的面板（cam serve 或桌面版开的）。不走代理。"""
    return cam_panel_at(port, timeout) and _panel_get(port, "/api/state", token, timeout)[0] == 200


def port_free(port):
    """本机 port 上能不能起 cam serve。

    macOS / Linux 带上 SO_REUSEADDR，和 cam serve 自己绑端口时一样：刚结束的服务留下的 TIME_WAIT 连接（开着的页面连过它）
    不算占用。不带的话，结束旧代码的 cam serve 之后要等一分钟才认为端口空了，这期间托盘 / cam panel 起不了新的，页面一直连不上。
    Windows 上这个选项的意思不一样（能绑上别人正在听的端口），不加。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if not IS_WIN:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def ensure_panel(store, port=8787, need_mini=False):
    """确保本机有面板在跑（cam serve 或桌面版），返回 (端口, 令牌)。

    没有就在后台起一个只监听 127.0.0.1 的 cam serve，它一直运行到注销或重启。端口被别的程序占了就往后找。
    need_mini：要的是有卡片小面板页（/mini）的面板——在跑的是桌面版的服务时跳过它，在下一个空端口起一个 cam serve。
    在跑的是旧代码的 cam serve（代码更新了它没换）：结束它，在同一个端口起新的。
    """
    token = server_token(store)
    for p in range(port, port + 10):
        running = panel_running(p, token)
        if not running and not port_free(p):
            # 端口有人在听却没在 2 秒内答上：可能就是我们的面板，只是电脑刚睡醒、正忙。多等一会儿再问一次，
            # 不然会在旁边的端口再起一个 cam serve，两个一起跑
            running = panel_running(p, token, timeout=10)
            if not running:
                continue
        if running:
            if serve_outdated(p, token) and restart_stale_serve(store, p, token):
                pass  # 跑的是旧代码的 cam serve（更新前开的，那时还不会自己换新代码）：结束了，下面在同一个端口起新的
            elif need_mini and not mini_available(p, token):
                continue
            else:
                return p, token
        if not port_free(p):
            continue
        kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
              "close_fds": True}
        if IS_WIN:
            kw["creationflags"] = BG_FLAGS
        else:
            kw["start_new_session"] = True
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "serve", "--port", str(p)], **kw)
        for _ in range(40):
            time.sleep(0.25)
            if panel_running(p, token):
                bg_log(store, "面板", f"没有在跑的面板，在端口 {p} 起了一个 cam serve", level="info")
                return p, token
        bg_log(store, "面板", f"在端口 {p} 起 cam serve，10 秒还没起来")
        raise CamError("面板没能启动。在终端运行 cam serve 看看报错")
    raise CamError(f"{port}–{port + 9} 端口都被别的程序占用了，用 cam panel --port 换一个")


def mini_available(port, token):
    """本机 port 上的面板有没有卡片小面板页（只有脚本版的 cam serve 有；桌面版的服务没有）。"""
    return _panel_get(port, "/mini", token)[0] == 200


def serve_outdated(port, token):
    """本机 port 上跑的脚本版 cam serve 用的是不是旧代码（git pull / cam update 之后没重启）。
    桌面版的服务、连不上、回答里没有 code_stamp 的老版本：桌面版和连不上算“不是”，老版本算“是”。

    和磁盘上现在的代码比（code_stamp_now），不和问的这个进程启动时的比：常驻的菜单栏插件只在 cam.py 和它自己变了时
    才重新加载，只换了面板页面时它记的还是旧时间，拿它比会把刚用新代码重启好的 cam serve 当成旧的，每分钟结束一次。"""
    now = code_stamp_now()
    if now is None:  # 代码正在被替换：这一轮不算
        return False
    code, txt = _panel_get(port, "/api/state", token, timeout=3)
    try:
        st = json.loads(txt) if code == 200 else None
    except ValueError:
        st = None
    return isinstance(st, dict) and st.get("backend") == "python" and st.get("code_stamp") != now


def restart_stale_serve(store, port, token):
    """port 上在跑的是旧代码的 cam serve（没有 /mini 页）：代码更新后它没重启。

    只动 cam serve（桌面版的服务不碰）：按进程表里的命令行（cam.py serve --port 这个端口）找到它的 pid，结束它并等端口空出来。
    心跳文件里的 pid 不能用来找它：只有拿到后台锁的 serve 才写心跳，流式模式的菜单栏插件拿着锁时它一次都没写过。
    返回有没有结束掉，调用方再用 ensure_panel 起新的。
    """
    code, txt = _panel_get(port, "/api/state", token)
    try:
        if code != 200 or json.loads(txt).get("backend") != "python":
            return False
    except (ValueError, AttributeError):
        return False
    pid = serve_pid_on(port)
    if not pid:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    for _ in range(40):
        if port_free(port):
            return True
        time.sleep(0.25)
    return False


PANEL_TABS = ("accounts", "usage", "sessions", "env", "settings")  # 管理面板的页签，地址 # 后面写哪个就打开哪页


def open_panel(store, port=8787, tab=None):
    """在浏览器打开 Web 面板（菜单栏的“打开管理面板”）。tab 是 PANEL_TABS 里的一个时打开到那一页，别的值不管。返回打开的地址。"""
    p, token = ensure_panel(store, port)
    url = f"http://127.0.0.1:{p}/?t={token}" + (f"#{tab}" if tab in PANEL_TABS else "")
    open_in_browser(url)
    return url


# --------------------------------------------------------------------------- 命令行输出

def color(s, c):
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        return s
    codes = {"g": "32", "y": "33", "r": "31", "d": "2", "b": "1", "c": "36"}
    return f"\033[{codes[c]}m{s}\033[0m"


def bar(pct, width=10):
    pct = max(0.0, min(100.0, pct))
    n = int(round(pct / 100 * width))
    s = "█" * n + "░" * (width - n)
    return color(s, "r" if pct >= 90 else "y" if pct >= 70 else "g")


def fmt_reset(s):
    d = parse_iso(s)
    if not d:
        return ""
    delta = d - dt.datetime.now(dt.timezone.utc)
    secs = int(delta.total_seconds())
    if secs <= 0:
        return "已重置"
    h, m = divmod(secs // 60, 60)
    local = d.astimezone()
    if h >= 24:
        return f"{h // 24}天{h % 24}小时后重置（{local.month}月{local.day}日 {local:%H:%M}）"
    return (f"{h}小时{m}分后重置" if h else f"{m}分后重置") + f"（{local:%H:%M}）"


KIND_NAME = {"claude_code": "Code", "claude_web": "网页", "claude_desktop": "桌面版", "api": "API"}
BREAKDOWN_NAME = {"claude_code": "Claude Code", "chat": "网页聊天", "cowork": "Cowork", "other": "其它"}


def plan_tier(acc):
    """Max 的档位（5x / 20x），从接口给的 rate_limit_tier 里取；不是 Max 或拿不到时返回空。"""
    m = re.search(r"max_(\d+)x", acc.get("rate_limit_tier") or "")
    plan = acc.get("plan_display") or acc.get("plan") or (acc.get("manual") or {}).get("plan")
    return f"{m.group(1)}x" if m and plan == "max" else ""


def usage_windows(u):
    """要显示的额度窗口：(名字, 窗口, 窗口秒数, 本机记录)。按模型的周额度排在 7 天后面。"""
    local = ((u.get("local") or {}).get("windows")) or {}
    out = []
    for k, name in (("five_hour", "5小时"), ("seven_day", "7天"), ("seven_day_opus", "Opus"), ("seven_day_sonnet", "Sonnet")):
        if u.get(k):
            out.append((name, u[k], WINDOW_SECS.get(k, 7 * 86400), local.get(k)))
        if k == "seven_day":
            out += [(m["name"], m, 7 * 86400, local.get(m["name"])) for m in u.get("models") or []]
    return out


def window_pace(w, secs, now=None):
    """已用百分比比窗口已过去的时间多出多少个百分点；窗口刚开始（过去不到 3%）时不算。"""
    r = parse_iso(w.get("resets_at"))
    if not r:
        return None
    now = now or dt.datetime.now(dt.timezone.utc)
    elapsed = 100 - (r - now).total_seconds() / secs * 100
    if elapsed <= 3 or elapsed > 100:
        return None
    return w["utilization"] - elapsed


def window_estimate(w, local):
    """“整窗约 $1009 · 640 万 tokens”：本机这个窗口用掉的 ÷ 已用百分比。用得太少时不估。"""
    if not local or not local.get("cost_usd"):
        return ""
    if w["utilization"] < 5:
        return "整窗估算：用量还少，数据不足"
    k = 100 / w["utilization"]
    return f"整窗约 ${local['cost_usd'] * k:,.0f} · {fmt_count(local['tokens'] * k)} tokens（本机已用 ${local['cost_usd']:,.2f}，按 API 价折算）"


def text_width(s):
    """终端里占几列：中文等宽字符算两列。"""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def fmt_count(n):
    return f"{n / 1e8:.1f} 亿" if n >= 1e8 else f"{n / 1e4:.0f} 万" if n >= 1e5 else f"{n / 1e4:.1f} 万" if n >= 1e4 else f"{n:.0f}"


def print_accounts(store, data):
    st = public_state(store, data)
    if not st["accounts"]:
        print("还没有账号。")
        print("  用 Claude Code：先运行 claude 登录，再运行 cam，会自动保存")
        print("  用网页版：cam add-web --label 名字，然后 cam open 名字")
        print("  找不到原因：cam doctor")
        return
    for i, a in enumerate(st["accounts"], 1):
        mark = color("●", "g") if a["is_active"] else " "
        plan = (a.get("plan_display") or "").upper() + (f" {plan_tier(a)}" if plan_tier(a) else "")
        head = f"{mark} {i}. {color(a['label'] or '-', 'b')}  [{KIND_NAME[a['kind']]}]"
        if plan:
            head += f" {color(plan, 'c')}"
        if a.get("email") and a["email"] != a["label"]:
            head += color(f"  {a['email']}", "d")
        if a["kind"] == "claude_desktop" and a["is_active"]:
            head += color("  [上次打开]", "d")
        print(head + color(f"  id={a['id']}", "d"))
        dl = a.get("days_left")
        if dl is not None:
            exp = (a.get("manual") or {}).get("expires_at")
            tag = f"{dl} 天后到期（{exp}）" if dl >= 0 else f"已过期 {-dl} 天（{exp}）"
            if (a.get("manual") or {}).get("auto_renew"):
                tag += " 自动续期"
            print("     " + color(tag, "r" if dl < 3 else "y" if dl < 7 else "d"))
        ld = a.get("login_days_left")
        if ld and ld > LOGIN_SOON_DAYS:  # 快到期、到期了的在下面的“注意 / 异常”里说
            print("     " + color(f"登录还剩 {ld} 天（每次登录约 30 天有效）", "d"))
        u = a.get("usage") or {}
        if a["kind"] == "claude_desktop":
            source = {"desktop_cache": "桌面本地缓存", "desktop_history": "桌面历史快照"}.get(u.get("source"), "尚无桌面额度快照")
            sampled = parse_iso(u.get("fetched_at"))
            record = sampled.astimezone().strftime("%Y-%m-%d %H:%M:%S") if sampled else "尚未采样"
            old = " · 旧快照（超过 30 分钟）" if u.get("cache_stale") and sampled else ""
            print("     " + color(f"{source} · 记录时间 {record}{old}", "d"))
            if u.get("notice"):
                print("     " + color(u["notice"], "d"))
        for name, w, secs, local in usage_windows(u):
            pace = window_pace(w, secs) if a["kind"] != "claude_desktop" else None
            tail = fmt_reset(w.get("resets_at"))
            if pace is not None and abs(pace) >= 1:
                tail += f" · 配速 {pace:+.0f}%"
            print(f"     {name}{' ' * max(1, 7 - text_width(name))}{bar(w['utilization'])} {w['utilization']:5.1f}%  {color(tail, 'y' if (pace or 0) >= 15 else 'd')}")
            est = window_estimate(w, local)
            if est:
                print("            " + color(est, "d"))
        if u.get("breakdown"):
            print("     " + color("7 天构成：" + " · ".join(f"{BREAKDOWN_NAME.get(b['key'], b['name'])} {b['percent']:.0f}%"
                                                         for b in u["breakdown"]), "d"))
        if u.get("cost_month_usd") is not None:
            print(f"     本月花费 ${u['cost_month_usd']:.2f}")
        if a["kind"] == "api" and a.get("api_key_hint"):
            ok = u.get("key_valid")
            print(f"     Key {a['api_key_hint']} " + ("" if ok is None else color("有效", "g") if ok else color("无效", "r")))
        for iss in (a.get("health") or {}).get("issues") or []:
            c = {"error": "r", "warn": "y"}.get(iss["level"], "d")
            print("     " + color(f"{'✗ 异常' if iss['level'] == 'error' else '⚠ 注意' if iss['level'] == 'warn' else '·'}：{iss['text']}。{iss['advice']}", c))
        if (a.get("manual") or {}).get("note"):
            print("     " + color("备注：" + a["manual"]["note"], "d"))
    if st.get("warning"):
        print("\n" + color("⚠ " + st["warning"], "y"))
    pend = st.get("pending_switch")
    if pend:
        tail = "" if pend.get("reason") == "rule" else f"；{PENDING_SWITCH_HOURS} 小时内没等到就作废"
        print("\n" + color(f"⏳ {pend['message']}（cam switch --cancel-wait 取消{tail}）", "c"))
    risks = [r for r in st.get("risks") or [] if r["level"] in ("warn", "bad")]
    for i, r in enumerate(risks):
        pts = f"（−{r['points']} 分）" if r.get("points") else ""
        print(("\n" if i == 0 else "") + color(f"! {r['text']}{pts}。{r['advice']}", "y"))
    sc = st.get("risk_score") or {}
    if sc and (st.get("region") or {}).get("status"):  # 后台检测过才有意义
        c = {"low": "g", "medium": "y", "high": "r"}[sc["grade"]]
        print(("" if risks else "\n") + color(f"环境评分 {sc['score']}/100：{sc['label']}", c)
              + color(f"（{fmt_ago(st['region'].get('checked_at')) or '后台'}检测"
                      + ("，最近一次没连上" if st["region"].get("failed_at") else "") + "；cam doctor 实测并查看完整的服务检查）", "d"))


# --------------------------------------------------------------------------- 命令

def label_arg(v):
    """接口和命令行传来的账号名：只收文字，去掉首尾空白、最多 60 个字；空的当没传（和“编辑”里的规则一致）。"""
    if v is None:
        return None
    if not isinstance(v, str):
        raise CamError("名称要是文字")
    return v.strip()[:60] or None


def import_current(store, label=None):
    label = label_arg(label)
    with store.lock():
        data = store.load()
        acc = snapshot_live(store, data, label=label)
        if data.get("live_unverified"):
            store.save(data)
            raise CamError(data["live_unverified"]["message"])
        if not acc:
            raise CamError("当前没有登录 Claude Code。请先运行 claude 并登录，再导入")
        if label:
            acc["label"] = label
        store.save(data)
        return acc


def add_account(store, kind, label, email=None, session_key=None, api_key=None, admin_key=None, app_mode=False,
                use_current=False):
    if kind not in ("claude_web", "api", "claude_desktop"):
        raise CamError("kind 只能是 claude_web、claude_desktop 或 api（Claude Code 账号请用导入）")
    if kind == "api" and not api_key and not admin_key:
        raise CamError("API 账号至少需要 API Key 或 Admin Key")
    label = (label or "").strip()[:60] or ("API" if kind == "api" else "桌面账号" if kind == "claude_desktop" else "网页账号")
    with store.lock():
        data = store.load()
        if kind == "claude_desktop" and use_current and any(
                a.get("kind") == "claude_desktop" and a.get("desktop_profile") == "default" for a in data["accounts"]):
            raise CamError("已经有一个账号绑定了当前的 Claude 桌面版登录。其它号不要勾选，第一次打开时再登录。")
        acc = {"id": new_id(), "kind": kind, "label": label, "email": email or None,
               "plan": "api" if kind == "api" else None, "manual": {"app_mode": bool(app_mode)} if kind == "claude_web" else {},
               "usage": None, "created_at": now_iso()}
        if kind == "claude_desktop":
            if use_current:
                acc["desktop_profile"] = "default"
            else:
                acc["desktop_profile"] = acc["id"]
                profile = os.path.join(store.root, "desktop-profiles", acc["id"])
                os.makedirs(profile, mode=0o700, exist_ok=True)
                os.chmod(profile, 0o700)
        sec = {k: v.strip() for k, v in (("session_key", session_key), ("api_key", api_key), ("admin_key", admin_key)) if v}
        if sec:
            store.save_secret(acc["id"], sec)
        data["accounts"].append(acc)
        store.save(data)
        return acc


def cmd_import(store, args):
    acc = import_current(store, args.label)
    print(f"已保存：{acc['label']}（{acc.get('email') or '-'}）id={acc['id']}")
    print("要添加另一个账号：运行 cam login 名字。它会先把当前账号最新的登录存好，再打开浏览器登录新账号，之前的账号不会丢。")


# --------------------------------------------------------------------------- cam login：用哪个浏览器登录
# claude auth login 自己只会开默认浏览器：默认浏览器里登着 A 号，想加 B 号就得先在那里退出 A，容易加错。
# 这里在终端里问一句：直接回车只把登录地址复制到剪贴板，自己贴到想用的浏览器里；输入数字用那个浏览器打开
# （默认浏览器，或本机装的 Chrome / Edge / Firefox…，可以是无痕窗口）。登录还是你自己在浏览器里完成，cam 只管把地址交过去。
# 地址从两处拿。一是 macOS / Linux 上把 BROWSER 环境变量指到一个只记地址的小脚本：Claude Code 开浏览器时认这个变量
# （2.1.347 在 Linux 上实测过），拿到的地址登录完自动回到这台电脑，默认浏览器也不再弹。二是 claude auth login 打印的
# “If the browser didn't open, visit:” 后面那个（登录完页面给一段代码，贴回终端）：前一处没拿到时用它，Windows 上只用它。
LOGIN_BROWSERS = (  # 名字、显示名、无痕窗口的参数、无痕窗口的叫法
    ("chrome", "Chrome", "--incognito", "无痕窗口"),
    ("edge", "Edge", "--inprivate", "InPrivate 窗口"),
    ("firefox", "Firefox", "--private-window", "隐私窗口"),
    ("brave", "Brave", "--incognito", "无痕窗口"),
    ("chromium", "Chromium", "--incognito", "无痕窗口"),
    ("safari", "Safari", None, None),
)
LOGIN_BROWSER_MAC = {"chrome": "Google Chrome", "edge": "Microsoft Edge", "firefox": "Firefox", "brave": "Brave Browser",
                     "chromium": "Chromium", "safari": "Safari"}
LOGIN_BROWSER_LINUX = {"chrome": ("google-chrome", "google-chrome-stable"), "edge": ("microsoft-edge", "microsoft-edge-stable"),
                       "firefox": ("firefox",), "brave": ("brave-browser", "brave"), "chromium": ("chromium", "chromium-browser")}
LOGIN_BROWSER_WIN = {"chrome": ("Google", "Chrome", "Application", "chrome.exe"),
                     "edge": ("Microsoft", "Edge", "Application", "msedge.exe"),
                     "firefox": ("Mozilla Firefox", "firefox.exe"),
                     "brave": ("BraveSoftware", "Brave-Browser", "Application", "brave.exe")}
LOGIN_URL_WAIT = 2.0  # 秒：看到打印出来的地址后，再等这么久那个小脚本（它拿到的地址登录完自动回来，不用贴代码）
LOGIN_OSC8 = re.compile(r"\x1b\]8;[^\x07\x1b]*(?:\x07|\x1b\\)")
LOGIN_URL_RE = re.compile(r"(https://[^\s\x07\x1b]*oauth[^\s\x07\x1b]*)\s")


def login_browser_argv(name, private=False):
    """本机装了这个浏览器：用它打开一个网址的命令（网址接在最后）；没装、或者它开不了无痕窗口：None。"""
    flag = next((b[2] for b in LOGIN_BROWSERS if b[0] == name), None)
    if private and not flag:
        return None
    extra = [flag] if private else []
    if IS_MAC:
        app = LOGIN_BROWSER_MAC.get(name)
        if not app or not any(os.path.exists(os.path.join(base, app + ".app"))
                              for base in ("/Applications", os.path.join(home(), "Applications"))):
            return None
        # open -a：浏览器已经开着就在它里面开；要带参数（无痕窗口）得用 -n … --args
        return ["open", "-na", app, "--args"] + extra if private else ["open", "-a", app]
    if IS_WIN:
        rel = LOGIN_BROWSER_WIN.get(name)
        for base in (os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")):
            exe = os.path.join(base, *rel) if base and rel else None
            if exe and os.path.exists(exe):
                return [exe] + extra
        return None
    for n in LOGIN_BROWSER_LINUX.get(name, ()):
        exe = shutil.which(n)
        if exe:
            return [exe] + extra
    return None


def login_browser_choices():
    """本机能选的浏览器：[{"mode": "open", "name": 显示名, "argv": 命令}]，装了的每个一项，能开无痕窗口的再加一项。"""
    out = []
    for name, shown, flag, private_name in LOGIN_BROWSERS:
        argv = login_browser_argv(name)
        if not argv:
            continue
        out.append({"mode": "open", "name": shown, "argv": argv})
        if flag:
            out.append({"mode": "open", "name": f"{shown} {private_name}", "argv": login_browser_argv(name, True)})
    return out


def login_browser_named(want, private=False):
    """--browser 给的名字（chrome / edge / firefox / brave / chromium / safari / default）或浏览器程序的路径 → 怎么开。
    default 返回 None：让 claude auth login 自己开默认浏览器。"""
    key = str(want).strip().lower()
    known = {b[0]: b for b in LOGIN_BROWSERS}
    if key in ("default", "默认"):
        if private:
            raise CamError("默认浏览器没法指定开无痕窗口：--private 要和具体的浏览器一起用，比如 --browser chrome --private")
        return None
    if key in known:
        _, shown, flag, private_name = known[key]
        if private and not flag:
            raise CamError(f"{shown} 不能从命令行开无痕窗口：用 --copy 复制登录地址，自己贴到无痕窗口里")
        argv = login_browser_argv(key, private)
        if not argv:
            have = "、".join(b[1] for b in LOGIN_BROWSERS if login_browser_argv(b[0])) or "一个都没找到"
            raise CamError(f"这台电脑上没找到 {shown}（找到的：{have}）。也可以给浏览器程序的完整路径，或用 --copy 只复制登录地址")
        return {"mode": "open", "name": f"{shown} {private_name}" if private else shown, "argv": argv}
    path = os.path.expanduser(str(want).strip())
    exe = path if os.path.exists(path) else shutil.which(path)
    if not exe:
        raise CamError(f"没找到浏览器 {want}。能写的名字：{'、'.join(known)}、default；也可以给浏览器程序的完整路径，"
                       "或用 --copy 只复制登录地址")
    if private:
        raise CamError("--private 只认这几个名字的浏览器：" + "、".join(b[0] for b in LOGIN_BROWSERS if b[2])
                       + "；自己给路径的，用 --copy 复制登录地址再贴到无痕窗口")
    if IS_MAC and exe.rstrip("/").endswith(".app"):
        return {"mode": "open", "name": os.path.basename(exe.rstrip("/"))[:-4], "argv": ["open", "-a", exe]}
    return {"mode": "open", "name": os.path.basename(exe), "argv": [exe]}


def login_flags(args):
    """cam login 的 --copy / --browser / --private → (说了没有, 怎么登录)。怎么登录：None = 让 claude auth login 自己开
    默认浏览器（和以前一样）；{"mode": "copy"} = 不开浏览器，只把登录地址复制到剪贴板；{"mode": "open", "name", "argv"} =
    用这个浏览器打开。写错了抛 CamError。"""
    want, private = getattr(args, "browser", None), bool(getattr(args, "private", False))
    if getattr(args, "copy", False):
        if want or private:
            raise CamError("--copy 是只复制登录地址、不开浏览器，不和 --browser / --private 一起用")
        return True, {"mode": "copy"}
    if want:
        return True, login_browser_named(want, private)
    if private:
        raise CamError("--private 要和 --browser 一起用，比如 cam login 名字 --browser chrome --private")
    return False, None


def ask_login_browser():
    """在终端里问一句登录地址怎么打开。直接回车：只复制到剪贴板，自己贴到想用的浏览器里；数字：用那个浏览器打开，
    1 是默认浏览器（返回 None，让 claude auth login 自己开），后面是本机装的。"""
    choices = [None] + login_browser_choices()
    print("登录地址怎么打开？直接回车：复制到剪贴板，你自己贴到想用的浏览器（或无痕窗口）里。输入数字：用这个浏览器打开。")
    print("  回车  只复制登录地址")
    for i, c in enumerate(choices, 1):
        print(f"  {i:<4}  {c['name'] if c else '默认浏览器'}")
    while True:
        try:
            ans = input("选哪个（直接回车 = 复制）：").strip()
        except EOFError:
            ans = ""
        if not ans:
            return {"mode": "copy"}
        if ans.isdigit() and 1 <= int(ans) <= len(choices):
            return choices[int(ans) - 1]
        print(f"  输入 1–{len(choices)}，或直接回车")


def login_how(args):
    """这次登录用哪个浏览器（见 login_flags）：命令行上说了就照办；没说、又是在终端里，问一句（直接回车是只复制登录地址）；
    脚本里没人来贴地址，不问，用默认浏览器。"""
    said, how = login_flags(args)
    if said or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return how
    return ask_login_browser()


def copy_to_clipboard(text):
    """把一段文字放进剪贴板。没有能用的工具、或者没成功：False。"""
    if IS_MAC:
        cmds = [["pbcopy"]]
    elif IS_WIN:
        cmds = [["clip"]]
    else:
        cmds = []
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            cmds.append(["wl-copy"])
        if os.environ.get("DISPLAY"):
            cmds += [c for c in (["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]) if shutil.which(c[0])]
    for cmd in cmds:
        try:
            r = subprocess.run(cmd, input=text.encode("utf-8"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            if r.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


def open_login_url(argv, url):
    """用选好的浏览器打开登录地址。起不来、或者马上报错退出：False。"""
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if IS_WIN:
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    try:
        p = subprocess.Popen(list(argv) + [url], **kw)
    except OSError:
        return False
    try:
        return p.wait(timeout=1.5) == 0
    except subprocess.TimeoutExpired:
        return True  # 还开着：浏览器起来了


def login_plain(text):
    """claude auth login 把地址打印成终端超链接（OSC 8）：去掉转义只留看得见的字，不认它的终端里才不出乱码。
    返回 (现在能打印的, 留到下一块再看的半截转义)。"""
    text = LOGIN_OSC8.sub("", text)
    i = text.rfind("\x1b]")
    if i >= 0 and len(text) - i < 4096 and not re.search(r"\x07|\x1b\\", text[i + 2:]):
        return text[:i], text[i:]
    if text.endswith("\x1b"):
        return text[:-1], text[-1:]
    return text, ""


def hand_login_url(url, local, how, remote=False, default_opened=False):
    """登录地址到手：交给选好的浏览器，或者复制到剪贴板；说清楚接下来在哪儿登录、登录完要不要贴代码。
    local：这个地址登录完自动回到这台电脑（不用贴代码），只能在这台电脑的浏览器里用。"""
    after = "登录完这里自动继续。" if local else "登录完把页面上给的那段代码贴回这里，回车。"
    lines, done = [], False
    if how.get("mode") == "open":
        if open_login_url(how["argv"], url):
            lines.append(color(f"✓ 已在 {how['name']} 里打开登录页", "g") + f"：在那里登录要用的账号，{after}")
            done = True
        else:
            lines.append(color(f"⚠ 没能打开 {how['name']}，改成复制登录地址。", "y"))
    if not done:
        if remote:
            lines.append("这是远程登录（SSH）的终端：把上面 visit: 后面那个地址拿到你自己电脑的浏览器里打开，" + after)
        elif copy_to_clipboard(url):
            lines.append(color("✓ 登录地址已复制到剪贴板", "g")
                         + f"：打开你要用的浏览器（或它的无痕窗口），粘贴到地址栏，登录要用的账号，{after}")
        else:
            lines.append("没能复制到剪贴板。手动复制下面这个地址，到你要用的浏览器（或它的无痕窗口）里打开，" + after)
            lines.append("  " + url)
    if local and not done:  # 自己贴的才用得着知道
        lines.append(color("  这个地址只能在这台电脑的浏览器里用。要在别的电脑或手机上登录：用上面 visit: 后面那个，"
                           "登录完把页面给的代码贴回这里。", "d"))
    if default_opened:
        lines.append(color("  默认浏览器也弹出了登录页：里面登着的不是要用的那个号，就把那一页关掉，别在那里点授权。", "y"))
    print("\n".join(lines), flush=True)


def login_with_url(cmd, env, how):
    """运行 claude auth login（cmd），登录地址由 cam 交给选好的浏览器或剪贴板（how，见 login_flags）。返回退出码。
    它的输出照样显示（标准输出经这里转一道），贴代码的输入还是直接进它。临时目录里只有那个记地址的小脚本和记下的地址，
    结束就删。"""
    env = dict(os.environ if env is None else env)
    work = tempfile.mkdtemp(prefix="cam-login-")
    url_file = os.path.join(work, "url")
    # 远程登录的终端里“只复制”：剪贴板、浏览器都在你自己的电脑上，用打印出来的那个地址（贴代码），不接管开浏览器
    remote = how.get("mode") == "copy" and bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"))
    helper = None
    if not IS_WIN and not remote:
        helper = os.path.join(work, "open-url")
        with open(helper, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n"
                    "# cam login 临时放的：Claude Code 要开浏览器时运行它。它只把登录地址记下来，由 cam 交给你选的浏览器。\n"
                    'printf \'%s\' "$1" > "$CAM_LOGIN_URL_FILE.part" && mv "$CAM_LOGIN_URL_FILE.part" "$CAM_LOGIN_URL_FILE"\n')
        os.chmod(helper, 0o700)
        env["BROWSER"] = helper
        env["CAM_LOGIN_URL_FILE"] = url_file
    proc = None
    try:
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE)
        fd = proc.stdout.fileno()
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        shown, held, manual, seen_at, handed = "", "", None, 0.0, False
        if helper:
            import select
        while True:
            if helper:  # 一边等输出，一边看那个小脚本有没有记下地址
                chunk = os.read(fd, 4096) if select.select([fd], [], [], 0.2)[0] else None
            else:
                chunk = os.read(fd, 4096)
            if chunk == b"":
                break
            if chunk:
                text, held = login_plain(held + dec.decode(chunk))
                if text:
                    sys.stdout.write(text)
                    sys.stdout.flush()
                    shown = (shown + text)[-8000:]
                if not manual:
                    m = LOGIN_URL_RE.search(shown)
                    if m:
                        manual, seen_at = m.group(1), time.time()
            if handed:
                continue
            local = None
            if helper and os.path.exists(url_file):
                with open(url_file, encoding="utf-8", errors="replace") as f:
                    local = f.read().strip() or None
            if local or (manual and (not helper or time.time() - seen_at >= LOGIN_URL_WAIT)):
                handed = True
                prompt = shown.rsplit("\n", 1)[-1]  # 它的提示符（“Paste code here if prompted > ”）没换行：先换行，说完再补上
                if prompt:
                    print()
                hand_login_url(local or manual, bool(local), how, remote=remote, default_opened=IS_WIN)
                if prompt:
                    sys.stdout.write(prompt)
                    sys.stdout.flush()
        if held:
            sys.stdout.write(held)
            sys.stdout.flush()
        return proc.wait()
    finally:
        if proc is not None and proc.poll() is None:  # 被打断（Ctrl-C）：别把它留在后台
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        if proc is not None and proc.stdout:
            proc.stdout.close()
        shutil.rmtree(work, ignore_errors=True)


def claude_auth_login(exe, env=None, how=None):
    """在当前终端里运行 claude auth login（浏览器登录）。返回退出码。
    env 不传：替换 Claude Code 当前的登录；传了带 CLAUDE_CONFIG_DIR 的环境：登录存进那个目录，当前登录不动（见 relogin_aside）。
    how：用哪个浏览器（见 login_flags）；不传就让它自己开默认浏览器。"""
    if not how:
        return subprocess.call([exe, "auth", "login"], env=env)
    return login_with_url([exe, "auth", "login"], env, how)


RELOGIN_DIR = "relogin"  # 数据目录下：重新登录不在用的号时，claude auth login 用的临时配置目录放这里，登录完就删
RELOGIN_STALE_SECS = 3600


def relogin_target(data, key):
    """cam login 后面给的名字（或 id、邮箱）正好是一个已保存的 Claude Code 号：返回它，这次是重新登录它；否则是添加新号。
    只认完全一样的，不按开头猜，免得新号的名字碰巧是哪个老号名字的开头。"""
    if not key:
        return None
    k = str(key).strip().lower()
    for field in ("id", "label", "email"):
        hits = [a for a in data["accounts"] if a.get("kind") == "claude_code" and (a.get(field) or "").lower() == k]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise CamError(f"“{key}”匹配到多个账号，请用 id（cam ls 查看）")
    return None


def isolated_keychain_service(config_dir):
    """macOS 上 Claude Code 给自定义配置目录的登录用的钥匙串条目名：平常那个名字后面加 - 和目录路径 sha256 的前 8 位。
    cam 同时设了 CLAUDE_SECURESTORAGE_CONFIG_DIR，新版本按它算，老版本按 CLAUDE_CONFIG_DIR 算，两个是同一个路径。"""
    h = hashlib.sha256(unicodedata.normalize("NFC", config_dir).encode()).hexdigest()[:8]
    return f"{KEYCHAIN_SERVICE}-{h}"


def read_isolated_login(config_dir):
    """claude auth login 在临时配置目录里存下的登录：(creds, where)，没读到是 (None, None)。macOS 先看钥匙串，再看目录里的文件。"""
    if IS_MAC and os.environ.get("CAM_NO_KEYCHAIN") != "1":
        kc = keychain_read(isolated_keychain_service(config_dir))
        if kc:
            return kc, "keychain"
    got = read_json(os.path.join(config_dir, ".credentials.json"), None)
    if got:
        return got, "file"
    return None, None


def drop_isolated_login(config_dir):
    """删掉临时配置目录和（macOS）它在钥匙串里的那一条。出错不报：不影响已经存好的登录。"""
    shutil.rmtree(config_dir, ignore_errors=True)
    if IS_MAC and os.environ.get("CAM_NO_KEYCHAIN") != "1":
        try:
            keychain_delete(isolated_keychain_service(config_dir))
        except CamError:
            pass


def relogin_aside(store, acc, exe, how=None):
    """重新登录一个不在用的号：claude auth login 在数据目录下的临时配置目录里跑，登录存进那里，cam 读出来存进这个号，
    再把临时目录（和钥匙串里那一条）删掉。Claude Code 现在的登录、正在跑的会话都不动，不用切过去再切回来。
    浏览器里登录的不是这个号：不保存，说一声。返回存好后的账号。"""
    label = acc.get("label") or acc["id"]
    root = os.path.join(store.root, RELOGIN_DIR)
    os.makedirs(root, exist_ok=True)
    if not IS_WIN:
        os.chmod(root, 0o700)
    for n in os.listdir(root):  # 上次中途被打断留下的（里面有登录）：放了一小时以上的删掉
        old = os.path.join(root, n)
        try:
            if time.time() - os.path.getmtime(old) > RELOGIN_STALE_SECS:
                drop_isolated_login(old)
        except OSError:
            pass
    d = os.path.realpath(tempfile.mkdtemp(prefix="login-", dir=root))
    env = dict(os.environ, CLAUDE_CONFIG_DIR=d, CLAUDE_SECURESTORAGE_CONFIG_DIR=d)
    who = acc.get("email") or label
    print(f"正在重新登录 {label}：按提示在浏览器里登录 {who}。", flush=True)
    print(color("  Claude Code 现在的登录和正在跑的 claude 会话都不受影响，登录完只更新这个号。", "d"), flush=True)
    try:
        rc = claude_auth_login(exe, env=env, **({"how": how} if how else {}))
        if rc != 0:
            raise CamError(f"claude auth login 没有完成（退出码 {rc}），{label} 保存的登录没有变。"
                           "Claude Code 太旧没有这个命令的话，先运行 claude update")
        creds, where = read_isolated_login(d)
        ob = oauth_block(creds) if creds else {}
        if not ob.get("refreshToken"):
            raise CamError(f"登录好像完成了，但 cam 没读到新的登录，{label} 保存的登录没有变。"
                           f"可以改用：cam switch {label} 切过去，再在 claude 里 /login")
        oa = (read_json(os.path.join(d, ".claude.json"), {}) or {}).get("oauthAccount") or {}
        uuid, email = oa.get("accountUuid"), oa.get("emailAddress")
        if not (uuid or email) and ob.get("accessToken"):
            owner = token_owner(ob["accessToken"])
            uuid, email = (owner or {}).get("uuid"), (owner or {}).get("email")
        if not (uuid or email):
            raise CamError(f"登录完成了，但问不出登录的是哪个号（网络不通？），这次没有保存。稍后再运行一次 cam login {label}")
        with store.lock():
            data = store.load()
            cur = next((a for a in data["accounts"] if a["id"] == acc["id"]), None)
            if cur is None:
                raise CamError("账号已被删除")
            if not (cur.get("account_uuid") or cur.get("email")) or not identity_agrees(cur, uuid, email):
                raise CamError(f"浏览器里登录的是 {email or uuid}，不是 {label}（{cur.get('email') or '-'}），这次没有保存。"
                               f"重新运行 cam login {label}，登录时选这个号")
            if data["active"].get("claude_code") == cur["id"]:
                raise CamError(f"登录期间 {label} 变成了当前账号，这次没有保存。直接在 claude 里 /login 就行")
            file_credentials(store, cur, ob, creds, where, oauth_account=oa or None)
            store.save(data)
            return cur
    finally:
        drop_isolated_login(d)


def cmd_login(store, args):
    """登录一个 Claude Code 账号并存进来：先把当前登录存回它的账号，再 claude auth login，最后导入新登录。

    直接在 claude 里 /login 的话，当前账号在上次保存之后续过的 token 还没存进来，换号后就丢了，这个号就得重新登录。
    """
    exe = shutil.which("claude")
    if not exe:
        raise CamError("找不到 claude 命令，请先安装 Claude Code（cam env install）")
    login_flags(args)  # --copy / --browser 写错了：什么都没动之前就说
    data = store.load()
    target = relogin_target(data, args.label)
    if target and target["id"] != data["active"].get("claude_code"):
        # 重新登录一个不在用的号（登录约 30 天到期）：在临时目录里登录，现在的登录和会话不动
        acc = relogin_aside(store, target, exe, login_how(args))
        ms = login_expiry_ms(store.load_secret(acc["id"]).get("claudeAiOauth"))
        until = f"，登录有效期到 {login_until_text(ms)}（还剩 {login_days(ms)} 天）" if ms else ""
        print(color(f"✓ 已重新登录 {acc['label']}（{acc.get('email') or '-'}）{until}", "g"))
        print("  Claude Code 现在的登录没有动；要用这个号时 cam switch " + acc["label"])
        return
    with store.lock():
        data = store.load()
        before = {a["id"] for a in data["accounts"]}
        cur = snapshot_live(store, data)  # 和运行 cam 时一样：最新 token 存回它的账号，没见过的号自动导入
        unverified = data.get("live_unverified")
        store.save(data)
    if unverified:
        raise CamError(unverified["message"] + "为了不丢掉它，这次没有换号登录，处理好后再运行 cam login。")
    if cur:
        print(("已保存当前登录：" if cur["id"] in before else "当前登录的是新账号，已保存：")
              + f"{cur['label']}（{cur.get('email') or '-'}）")
    how = login_how(args)
    print("正在运行 claude auth login，按提示在浏览器里登录要添加的账号…", flush=True)
    rc = claude_auth_login(exe, **({"how": how} if how else {}))
    if rc != 0:
        raise CamError(f"claude auth login 没有完成（退出码 {rc}），之前的账号都已保存。"
                       "Claude Code 太旧没有这个命令的话，先运行 claude update")
    before = {a["id"] for a in store.load()["accounts"]}
    acc = import_current(store, None if target else args.label)  # 重新登录当前号：给的可能是 id、邮箱，不拿来改名字
    print(color(f"✓ {'已添加' if acc['id'] not in before else '已更新'}：{acc['label']}（{acc.get('email') or '-'}）"
                f"id={acc['id']}", "g"))
    print("  Claude Code 现在登录的就是这个账号；cam switch <账号> 可以切回其它账号")
    warn = running_warning(running_claude_processes())
    if warn:
        print(color("  ⚠ " + warn, "y"))


def cmd_add_web(store, args):
    acc = add_account(store, "claude_web", args.label, email=args.email, session_key=args.session_key, app_mode=args.app)
    print(f"已添加网页账号 {acc['label']}，id={acc['id']}")
    print(f"运行 cam open {acc['id']} 打开它专属的浏览器窗口并登录一次，以后登录状态会一直保留。")


def cmd_add_api(store, args):
    acc = add_account(store, "api", args.label, api_key=args.key, admin_key=args.admin_key)
    print(f"已添加 API 账号 {acc['label']}，id={acc['id']}")


def confirm(question):
    """交互终端里问一句 y/N；非交互（脚本、管道）时返回 False。"""
    if not sys.stdin.isatty():
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def ask_choice(options, default):
    """options: [(键, 说明)]。返回选中的键；直接回车或输入结束用默认值。"""
    legend = " / ".join(f"[{k}] {t}" for k, t in options)
    keys = {k for k, _ in options}
    while True:
        try:
            ans = input(f"{legend}（默认 {default}）：").strip().lower()
        except EOFError:
            return default
        if not ans:
            return default
        if ans in keys:
            return ans


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def wait_and_switch(store, target, procs):
    """登记等待切换，然后在这里等到 claude 会话都退出再切。
    桌面版 / cam serve / 菜单栏插件也在跑的话，谁先发现会话退出谁切，这里只是报告结果。

    Ctrl-C、关掉终端（SIGHUP）、被 kill（SIGTERM）都撤掉登记：这里等着的人走了，不该留一个看不见的登记，
    几小时后突然把号换掉。出错时也撤掉。
    """
    old = {}
    for name in ("SIGHUP", "SIGTERM", "SIGBREAK"):  # SIGBREAK 是 Windows 上的 Ctrl-Break
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                old[sig] = signal.signal(sig, _interrupt)
            except (ValueError, OSError):  # 不在主线程里设不了，只能靠 Ctrl-C
                pass
    try:
        with store.lock():
            data = store.load()
            defer_switch(data, target["id"], "manual")
            store.save(data)
        print(f"等 {len(procs)} 个 claude 会话退出后自动切换到 {target['label']}…（Ctrl-C 或关掉终端都会取消）")
        shown = len(procs)
        while True:
            res = apply_pending_switch(store)
            if res:
                acc, backup, _ = res
                print(color(f"✓ 已切换到 {acc['label']}（{acc.get('email') or '-'}）", "g"))
                print(color(f"  切换前的登录状态已备份到 {backup}", "d"))
                return
            data = store.load()
            if not data.get("pending_switch"):
                if data["active"].get("claude_code") == target["id"]:
                    print(color(f"✓ 已切换到 {target['label']}", "g"))
                else:
                    print(f"等待已被取消（或超过 {PENDING_SWITCH_HOURS} 小时作废），没有切换")
                return
            n = len(running_claude_processes())
            if n != shown:
                shown = n
                print(f"  还有 {n} 个会话在运行…")
            time.sleep(WAIT_POLL_SECS)
    except KeyboardInterrupt:
        cancel_pending_switch(store)
        try:
            print("\n已取消，没有切换")
        except OSError:  # 终端已经关了
            pass
    except CamError:
        cancel_pending_switch(store)  # 这次没切成：登记一起撤掉，免得后台过一会儿又悄悄去切
        raise
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def cmd_switch(store, args):
    if args.cancel_wait:
        print("已取消等待中的切换" if cancel_pending_switch(store) else "没有等待中的切换")
        return
    if not args.account:
        raise CamError("请指定要切换到的账号")
    data = store.load()
    target = find_account(data, args.account)
    if not getattr(args, "yes", False):
        guard = switch_guard_check(data)
        if not guard["ok"]:
            if guard.get("blocked"):
                print(color("x 切换拦截：以下问题必须先解决", "r"))
                for item in guard["blocked"]:
                    print(color(f"  - {item['text']}", "r"))
                for item in guard.get("warned", []):
                    print(color(f"  - {item['text']}", "y"))
                raise CamError("环境存在严重风险，切换已拦截。用 cam use --yes 可强制跳过")
            if guard.get("warned"):
                print(color("! 切换警告：", "y"))
                for item in guard["warned"]:
                    print(color(f"  - {item['text']}", "y"))
                if sys.stdin.isatty():
                    ans = input("确定要切换吗？(y/N) ").strip().lower()
                    if ans != "y":
                        print("已取消")
                        return
                else:
                    raise CamError("环境有警告且无法交互确认。用 cam use --yes 可强制跳过")
    for r in risk_items(data):  # 只提醒，不拦
        if r["level"] in ("warn", "bad"):
            print(color(f"! {r['text']}。{r['advice']}", "y"))
    procs = running_claude_processes() if target["id"] != data["active"].get("claude_code") else []
    wait = args.wait
    asked = False
    if procs and not wait and not args.yes and not sys.stdin.isatty():
        # 没有终端可问（菜单栏、脚本）：不打断正在跑的会话，和面板里选“等”一样，登记后马上返回，
        # 由桌面版、cam serve 或菜单栏插件在会话都退出后切换
        r = api_switch(store, target["id"], "wait")
        print(r["message"] + ("（cam switch --cancel-wait 可取消）" if r.get("deferred") else ""))
        return
    if procs and not wait and not args.yes:
        asked = True
        print(color("⚠ " + running_summary(procs) + "。等它们结束后再切不会打断正在跑的任务；现在就切的话它们需要重开。", "y"))
        choice = ask_choice([("w", "等它们结束后再切换"), ("y", "现在就切换"), ("n", "取消")], "w")
        if choice == "n":
            print("已取消")
            return
        wait = choice == "w"
    if procs and wait:
        wait_and_switch(store, target, procs)
        return
    acc, backup, changed = switch_code_account(store, args.account, force=True)  # 到这里：没有会话在跑，或用户选了现在就切
    if not changed:
        print(f"已经是当前账号：{acc['label']}")
        return
    print(color(f"✓ 已切换到 {acc['label']}（{acc.get('email') or '-'}）", "g"))
    print(color(f"  切换前的登录状态已备份到 {backup}", "d"))
    print("  会话记录、项目、设置都没有动；正在运行的 claude 需要退出重开，可用 claude --continue 接着聊。")
    if not asked:
        # 记录里的 active 可能过时（切换时的快照才会修正），所以真切换了就再查一次
        warn = running_warning(procs or running_claude_processes())
        if warn:
            print(color("  ⚠ " + warn, "y"))
    try:
        print(color("  正在检测新账号的环境...", "d"), end="", flush=True)
        check_region(store, max_age=0)
        data = store.load()
        sc = risk_score(risk_items(data))
        print(color(f"\r  环境评分：{sc['score']} 分（{sc['label']}）", "g" if sc["grade"] == "low" else "y" if sc["grade"] == "medium" else "r"))
    except Exception:  # noqa: BLE001
        print(color("\r  环境检测跳过（网络不通）", "d"))


def cmd_set(store, args):
    fields = {}
    for k in ("label", "plan", "price", "note", "cycle", "session_key", "api_key", "admin_key"):
        v = getattr(args, k, None)
        if v is not None:
            fields[k] = v
    if args.expires is not None:
        fields["expires_at"] = args.expires
    if args.auto_renew:
        fields["auto_renew"] = True
    if args.no_auto_renew:
        fields["auto_renew"] = False
    if not fields:
        raise CamError("没有要修改的内容，见 cam set -h")
    acc = update_manual(store, args.account, fields)
    print(f"已更新 {acc['label']}")


def cmd_backups(store, args):
    """cam backups：列出不会自动清理的备份（移除账号、退出登录、清理设置时留下的，里面可能有还能用的登录）。
    --clean 删掉放了 --older 天以上的（默认 OLD_BACKUP_DAYS，0 是全删）；删之前问一句，-y 不问。删了找不回来。"""
    items = kept_backups()
    if not items:
        print(f"没有要手动清理的备份（切换前的现场备份只留最近 {BACKUP_KEEP} 份，自己会清）")
        return 0
    root = store.backups_dir
    days = OLD_BACKUP_DAYS if args.older is None else max(0, args.older)
    row = lambda n, d: f"  {n}  放了 {d} 天，{human_size(path_size(os.path.join(root, n)))}"  # noqa: E731
    if not args.clean:
        print(f"不会自动清理的备份 {len(items)} 份，在 {short_path(root)}：")
        for n, d in items:
            print(row(n, d))
        print(f"里面可能有还能用的登录。确认用不着了再清：cam backups --clean（删放了 {OLD_BACKUP_DAYS} 天以上的；加 --older 0 全删）")
        return 0
    old = [(n, d) for n, d in items if d >= days]
    if not old:
        print(f"没有放了 {days} 天以上的备份")
        return 0
    print(f"要删除 {len(old)} 份放了 {days} 天以上的备份，删了找不回来（移除账号时留下的那份，可能是这个号的登录仅有的一份）：")
    for n, d in old:
        print(row(n, d))
    if not (args.yes or confirm("确认删除？")):
        print("没有删除（非交互环境要加 -y）")
        return 1
    for n, _ in old:
        shutil.rmtree(os.path.join(root, n), ignore_errors=True)
    left = [n for n, _ in old if os.path.lexists(os.path.join(root, n))]
    print(f"✓ 已删除 {len(old) - len(left)} 份" + (f"；{len(left)} 份没删掉（{'、'.join(left)}），看一下权限后自己删" if left else ""))
    return 1 if left else 0


def cmd_regions(store, args):
    """cam regions [名字或代码]：Anthropic 支持哪些国家和地区、当前出口在不在里面；跟一个词就只查那一个。不联网。"""
    q = (args.query or "").strip()
    if q:
        code = region_lookup(q)
        if not code:
            print(f"认不出“{q}”：用两位国家 / 地区代码查，比如 JP、SG、US、HK")
            return 1
        how = ("在 Anthropic 支持名单内" if code in SUPPORTED_REGIONS else
               "是支持国家的海外属地，按所属国家算，支持" if code in REGION_DEPENDENCIES else "不在 Anthropic 支持名单内")
        print(f"{region_label(code)} {how}")
        if code == "UA":
            print(UA_REGION_NOTE)
        return 0
    info = regions_info()
    print(f"Anthropic 支持的国家和地区：{len(info['supported'])} 个（{REGIONS_CHECKED} 对着官方名单核对：{REGIONS_URL}）")
    print("不支持：" + "、".join(region_label(c) for c in REGIONS_UNSUPPORTED))
    v = region_view(store.load())
    if v["status"]:
        print(f"当前出口（{fmt_ago(v['checked_at'])}检测的）：claude.ai 看到 {region_label(v['loc'])}，"
              + ("支持" if v["status"] == "supported" else "不支持" if v["status"] == "unsupported" else "查不到"))
        for d in v["domains"]:
            print(f"  {d['host']} 看到 {region_label(d['loc'])}，" + ("支持" if d["status"] == "supported" else "不支持"))
    else:
        print("当前出口：还没检测过（cam doctor 或面板里点“重新检测”）")
    print()
    for n in REGION_NOTES:
        print("· " + n)
    print("查某一个地区：cam regions 日本（或者 cam regions JP）")
    return 0


def cmd_risk(store, args):
    """查看 / 设置 cam claude 启动前的风险提醒档位，以及外部 IP 查询（隐私）设置。"""
    if getattr(args, "rules", False):  # 扣分规则：每个信号扣几分，哪些只提醒不扣分
        rr = risk_rules()
        print("环境评分 100 分起扣，每个信号扣几分（只提醒，不拦任何操作）：")
        for r in rr["rules"]:
            print(f"  −{r['points']:<3} {r['text']}")
        print("只提醒、不扣分的：")
        for t in rr["notices"]:
            print(f"  · {t}")
        return
    guard_val = getattr(args, "guard", None)
    min_score_val = getattr(args, "min_score", None)
    if guard_val is not None or min_score_val is not None:
        g_on = True if guard_val == "on" else False if guard_val == "off" else None
        save_guard_prefs(store, on=g_on, min_score=int(min_score_val) if min_score_val is not None else None)
        print("切换拦截设置已保存。")
    if args.on or args.off or args.confirm is not None or args.strong is not None:
        p = save_risk_prefs(store, prompt=True if args.on else False if args.off else None,
                            confirm=args.confirm, strong=args.strong)
        print("已保存。", end="")
    body = {k: v for k, v in (("ip_lookup", args.ip_lookup), ("ipapi_key", args.ipapi_key),
                                 ("ipinfo_token", args.ipinfo_token),
                                 ("abuseipdb_key", getattr(args, "abuseipdb_key", None))) if v is not None}
    if body:
        save_privacy(store, body)
        print("已保存外部 IP 查询设置。")
    if args.clear_history:
        clear_region_history(store)
        print("已清除出口信息、出口记录、环境评分的变化记录和账号使用地区记录。")
    data = store.load()
    p = risk_prefs(data)
    sc = risk_score(risk_items(data))
    reg = region_view(data)
    state = "开" if p["risk_prompt"] else "关"
    print(f"启动前风险提醒：{state}（CAM_NO_RISK_PROMPT=1 也可临时关掉）")
    print(f"  90 分以上：一行带过，直接启动")
    print(f"  {p['risk_confirm_below']}–89 分：打印提醒，直接启动")
    print(f"  {p['risk_strong_below']}–{p['risk_confirm_below'] - 1} 分：问“是否继续 [y/N]”")
    print(f"  {p['risk_strong_below']} 分以下，或出口不在支持名单内：要输入“继续”才启动")
    if reg["status"]:
        print(f"当前（{fmt_ago(reg['checked_at'])}检测）：{sc['score']}/100，{sc['label']}；档位 {launch_tier(sc['score'], reg['status'], p)}")
        if reg["failed_at"]:
            print(f"  最近一次检测没连上（{fmt_ago(reg['failed_at'])}），上面是上一次查到的结果")
        if not cached_region_loc(data):
            print("  " + ENV_STALE_ADVICE)
        lost = [(risk_points(r), r) for r in risk_items(data) if risk_points(r)]
        for pts, r in lost:
            print(f"  −{pts:<3} {r['text']}")
        if not lost:
            print("  没有扣分的项")
        for r in risk_items(data):  # 关注项：Anthropic 那边的状况，标出来但不扣分
            if r.get("notice"):
                print(f"  关注 {r['text']}（只提醒，不扣分）")
        rl = risk_log_view(data)
        if rl["changes"]:
            print("最近的分数变化（新的在前）：")
            for c in rl["changes"]:
                print(f"  {_when(c['at']) if c['at'] else '现在':<16}  {risk_change_line(c)}")
        elif rl["since"]:
            print(f"分数变化：从 {_when(rl['since'])} 开始记录，之后没变过")
        else:
            print("分数变化：还没开始记录（开着 cam serve、桌面版或菜单栏 / 托盘小工具时，每次环境检测后分数变了就记一笔）")
    else:
        print("当前：还没有检测过，运行 cam doctor 或 cam claude 时会检测")
    xl = exit_log_view(store.load())
    if xl["rows"]:
        print(f"\n出口记录（去重，共 {xl['total']} 个 IP）：{exit_log_summary(xl)}")
        for line in exit_log_lines(xl) + exit_route_lines(xl):
            print("  " + line)
    pv = privacy_view(store)
    print(f"\n外部 IP 查询：{pv['ip_lookup']}（{IP_LOOKUP_MODES[pv['ip_lookup']]}）"
          + ("，被环境变量 CAM_IP_LOOKUP 覆盖" if pv["env_override"] else ""))
    print(f"  ipapi.is key：{'已配置' if pv['has_ipapi_key'] else '没配'}；ipinfo token：{'已配置' if pv['has_ipinfo_token'] else '没配'}"
          f"；AbuseIPDB key：{'已配置' if pv.get('has_abuseipdb_key') else '没配'}"
          f"；出口 IP 没变时运营商信息 {pv['meta_ttl_hours']:g} 小时内不重查")
    print("  会访问：" + "；".join(s["name"] for s in pv["sources"]) + "（只发出口 IP，不发账号信息）")
    print("  改法：cam risk --ip-lookup auto|ip-api|off，--ipapi-key KEY，--ipinfo-token TOKEN，--abuseipdb-key KEY（空字符串删除），--clear-history")
    print(f"\n切换拦截：{'开' if p['guard_on'] else '关'}（默认关）")
    if p["guard_on"]:
        print(f"  评分低于 {p['guard_min_score']} 或有严重问题时拦截切换，有警告时需确认")
        print("  严重拦截：出口不支持、DNS 泄漏、UDP 泄漏、Tor 出口、HTTPS 解密、域名地区不一致")
        print("  警告确认：机房 IP、时区不一致、地区变化、IPv6 不一致、HTTP 篡改、Wi-Fi 不安全、IP 信誉差、IP 频繁变化、网段有出事记录")
    print("  改法：cam risk --guard on|off，--min-score 70")


def cmd_rule(store, args):
    data = store.load()
    rc = args.rule_cmd or "ls"
    if rc == "ls":
        names = {a["id"]: a["label"] for a in data["accounts"]}
        rv = rules_view(data)
        if not rv["rules"]:
            print("还没有规则。例：cam rule add-dir ~/work 工作号；cam rule add-time 工作号 --days 1-5 --start 09:00 --end 18:00")
        cur = match_time_rule(data)
        for r in rv["rules"]:
            who = names.get(r["account"], r["account"])
            if r["type"] == "dir":
                print(f"{r['id']}  目录 {r['path']} → {who}")
            else:
                mark = color("  ← 当前时间段", "g") if cur and cur["id"] == r["id"] else ""
                days = ",".join(str(d) for d in r["days"])
                print(f"{r['id']}  时间 周{days} {r['start']}–{r['end']} → {who}{mark}")
        print(color(f"额度提醒阈值：{rv['alert_threshold']}%", "d"))
        return
    rules = rules_view(data)["rules"]
    if rc == "add-dir":
        acc = find_account(data, args.account)
        rules.append({"type": "dir", "path": args.path, "account": acc["id"]})
    elif rc == "add-time":
        acc = find_account(data, args.account)
        rules.append({"type": "time", "days": args.days, "start": args.start, "end": args.end, "account": acc["id"]})
    elif rc == "rm":
        n = len(rules)
        rules = [r for r in rules if r.get("id") != args.rule_id]
        if len(rules) == n:
            raise CamError(f"找不到规则 {args.rule_id}")
    elif rc == "alert":
        save_rules(store, {"alert_threshold": args.percent})
        print(f"已设置：5 小时额度超过 {args.percent}% 时提醒")
        return
    save_rules(store, {"rules": rules})
    print("规则已保存")
    if rc == "add-time":
        res = apply_time_rules(store)
        if res and res[2]:
            print(f"当前正处于该时间段，已切换到 {res[0]['label']}")


# --------------------------------------------------------------------------- Claude Code 环境：检查、安装、清理

NATIVE_INSTALL_SH = "https://claude.ai/install.sh"
NATIVE_INSTALL_PS1 = "https://claude.ai/install.ps1"
# 可以重新生成的缓存。按名字逐个删除，不用通配符，名单以外的东西一概不动
CACHE_ITEMS = ("cache", "statsig", "shell-snapshots", "session-env", "debug", "ide", "telemetry", "paste-cache",
               "downloads", ".last-cleanup", ".last-update-result.json")


def claude_version(exe):
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20, **NO_WINDOW)
        return (r.stdout or r.stderr).strip().splitlines()[0] if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, IndexError):
        return None


VERSION_TTL = 30  # 列清单时同一份 claude 的版本号记多久（秒）
_VERSIONS, _VERSIONS_LOCK = {}, threading.Lock()


def claude_version_soon(exe, ttl=VERSION_TTL):
    """同 claude_version，列清单用：同一份程序 ttl 秒内问过就不再起一次进程问。Windows 上起一次 claude 要一两秒，
    面板上点一次“一键清理”，列清单、“彻底清理”那一块、点确认时各要问一遍。那份程序的文件变了（升级、重装）就重问；
    没问到的不记。cam 自己卸载、升级、安装之后调 versions_forget。"""
    try:
        st = os.stat(exe)
        key = (os.path.normcase(os.path.abspath(exe)), os.path.realpath(exe), st.st_mtime_ns, st.st_size)
    except OSError:
        return claude_version(exe)
    with _VERSIONS_LOCK:
        got = _VERSIONS.get(key)
    if got and time.monotonic() - got[0] < ttl:
        return got[1]
    ver = claude_version(exe)
    if ver:
        with _VERSIONS_LOCK:
            _VERSIONS[key] = (time.monotonic(), ver)
    return ver


def versions_forget():
    """记着的版本号都作废（卸载、升级、安装之后）。"""
    with _VERSIONS_LOCK:
        _VERSIONS.clear()


# ---- 本机 Claude Code 的环境：第三方中转、API Key 这类设置在哪、装了几份；一键清理（cam env fix）和撤销

# 会让 Claude Code 不用订阅登录（切换账号看起来“不生效”）、或者把请求发到别处的设置。第三方中转一般就是 BASE_URL + AUTH_TOKEN。
# 只看有没有、不打印值（BASE_URL 只说主机名，模型名照写）
RELAY_ENV = (
    ("ANTHROPIC_BASE_URL", "把请求发到别的地址（第三方中转常用）"),
    ("ANTHROPIC_AUTH_TOKEN", "用这个令牌代替订阅登录（第三方中转常用）"),
    ("ANTHROPIC_API_KEY", "用 API Key 代替订阅登录（按量计费）"),
    ("CLAUDE_CODE_OAUTH_TOKEN", "用这个长期令牌代替本机的登录"),
    ("ANTHROPIC_CUSTOM_HEADERS", "每个请求多带几个请求头（第三方中转常用）"),
    ("CLAUDE_CODE_USE_BEDROCK", "改走 Amazon Bedrock"),
    ("CLAUDE_CODE_USE_VERTEX", "改走 Google Vertex AI"),
    ("CLAUDE_CODE_USE_FOUNDRY", "改走 Microsoft Foundry"),
)
# 模型名：第三方中转常改成别家的模型（glm、kimi、deepseek 这类），用订阅登录时请求会出错。是 Claude 的模型名就不管
MODEL_ENV = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
             "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL")
OVERRIDE_ENV = tuple(k for k, _ in RELAY_ENV)
# 不是改登录、但常跟着中转教程一起设的：关掉 HTTPS 证书校验（有被中间人窃听的风险）、关掉自动更新（版本一直停在旧的）
EXTRA_ENV = (("NODE_TLS_REJECT_UNAUTHORIZED", "关掉了 HTTPS 证书校验：所有 HTTPS 连接都不验证证书，可能被中间人窃听（有的中转教程会让这么设）"),
             ("DISABLE_AUTOUPDATER", "关掉了 Claude Code 的自动更新：版本会一直停在旧的"))
SCAN_ENV = OVERRIDE_ENV + MODEL_ENV + tuple(k for k, _ in EXTRA_ENV)
ENV_WHAT = dict(RELAY_ENV, **dict(EXTRA_ENV), **{k: "模型名不是 Claude 的（第三方中转的设置）" for k in MODEL_ENV})
# 官方支持的用法：按量计费的 API Key、claude setup-token 的长期令牌、走云厂商。只是用了它们 cam 切号不生效，
# 所以标成“提示”、一键清理默认不动，列成“可选”，要用订阅账号切号时再勾上（cam env fix --all）
SUPPORTED_ENV = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                 "CLAUDE_CODE_USE_FOUNDRY", "DISABLE_AUTOUPDATER")
SUPPORTED_ADVICE = "官方支持的用法，本来就这么用的话留着；想用订阅账号（cam 切号）就去掉它"
ENV_ADVICE = {"CLAUDE_CODE_OAUTH_TOKEN": "官方的长期令牌（claude setup-token 生成的），用它就固定用那一个号；想用 cam 切号就去掉它",
              "DISABLE_AUTOUPDATER": "想让它自己更新就去掉它；公司统一管版本的话留着",
              "NODE_TLS_REJECT_UNAUTHORIZED": "去掉它。公司网络要用自己的根证书的话，改用 NODE_EXTRA_CA_CERTS 指向证书文件，不用关掉校验",
              **{k: SUPPORTED_ADVICE for k in SUPPORTED_ENV if k not in ("CLAUDE_CODE_OAUTH_TOKEN", "DISABLE_AUTOUPDATER")}}
# 写在 shell 配置文件里的环境变量：zsh、bash、fish 的，Windows 上 Git Bash 也读 ~/.bashrc
SHELL_FILES = ("~/.zshenv", "~/.zprofile", "~/.zshrc", "~/.bash_profile", "~/.bash_login", "~/.bashrc", "~/.profile",
               "~/.config/fish/config.fish")
ENV_FIX_MARK = "# [cam env fix {date} 注释掉] "


def short_path(p):
    """说明里的路径写短一点：主目录写成 ~。"""
    h = home().rstrip("/\\")
    return "~" + p[len(h):] if h and (p == h or p.startswith(h + os.sep) or p.startswith(h + "/")) else p


def is_claude_model(v):
    """Claude 的模型名或别名：claude-…、Bedrock 的 anthropic.claude-…（带 us. / us-gov. / eu. 这类区域前缀）和推理配置 ARN、
    Vertex 的 claude-…@日期、sonnet / opus / haiku / fable / opusplan / default。"""
    v = str(v or "").strip().lower()
    return bool(re.match(r"^([a-z]{2,6}(-gov)?\.)?(anthropic\.)?claude", v) or "anthropic.claude" in v
                or v.startswith("arn:aws:bedrock:") or v.startswith("arn:aws-us-gov:bedrock:")
                or re.fullmatch(r"(sonnet|opus|haiku|fable|opusplan|default|best)(\[1m\])?", v))


def env_value_matters(name, value):
    """这个值会不会让 Claude Code 偏离订阅登录。BASE_URL 指向官方、开关是 0、模型是 Claude 的，都不算。值看不出来（shell 里写的是 $(…)）当算。"""
    if value is None:
        return True
    v = str(value).strip().strip("'\"")
    if not v:
        return False
    if name == "ANTHROPIC_BASE_URL":
        host = (urllib.parse.urlparse(v if "://" in v else "https://" + v).hostname or "").lower()
        return not (host == "anthropic.com" or host.endswith(".anthropic.com"))
    if name.startswith("CLAUDE_CODE_USE_") or name == "DISABLE_AUTOUPDATER":
        return v.lower() not in ("0", "false", "no", "off")
    if name == "NODE_TLS_REJECT_UNAUTHORIZED":
        return v == "0"
    if name in MODEL_ENV:
        return "$" in v or not is_claude_model(v)
    return True


def env_shown(name, value):
    """说明里怎么写这个变量：BASE_URL 写主机名，模型写名字，令牌、Key 一律不写值。"""
    v = str(value or "").strip().strip("'\"")
    if name == "ANTHROPIC_BASE_URL" and v and "$" not in v:
        host = urllib.parse.urlparse(v if "://" in v else "https://" + v).hostname
        return f"{name}（指向 {host}）" if host else name
    if name in MODEL_ENV and v and "$" not in v:
        return f"{name}={v}"
    return name


def managed_settings_paths():
    """系统级的托管设置（企业管理员下发，优先级最高，普通用户改不了）。测试用 CAM_MANAGED_SETTINGS 指过去。"""
    t = os.environ.get("CAM_MANAGED_SETTINGS")
    if t is not None:
        return [p for p in t.split(os.pathsep) if p]
    if IS_MAC:
        return ["/Library/Application Support/ClaudeCode/managed-settings.json"]
    if IS_WIN:
        return [os.path.join(os.environ.get("ProgramFiles") or r"C:\Program Files", "ClaudeCode", "managed-settings.json"),
                os.path.join(os.environ.get("ProgramData") or r"C:\ProgramData", "ClaudeCode", "managed-settings.json")]
    return ["/etc/claude-code/managed-settings.json"]


def _finding(level, text, advice="", fix=None, optional=False):
    """一条发现：level 和体检一样；fix 是一键清理怎么改（None 就是要人自己处理，advice 说怎么做）；
    optional：官方支持的用法，一键清理默认不动（要勾上 / --all 才改）。"""
    return {"level": level, "text": text, "advice": advice, "fix": fix, "optional": optional}


def cloud_on():
    """开着 Bedrock / Vertex / Foundry（当前进程、settings.json 的 env 里任一处）：这时模型名本来就是云厂商那边的写法，
    模型变量不算第三方中转的设置，当官方支持的用法（可选，默认不动）。"""
    envs = [os.environ]
    for n in ("settings.json", "settings.local.json"):
        try:
            st = read_json(os.path.join(claude_config_dir(), n), {}) or {}
        except CamError:
            continue
        if isinstance(st, dict) and isinstance(st.get("env"), dict):
            envs.append(st["env"])
    return any(env_value_matters(k, e.get(k)) for e in envs for k in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                                                                       "CLAUDE_CODE_USE_FOUNDRY") if e.get(k))


def _env_finding(k, text, default_advice, fix, cloud=False):
    """一个环境变量的发现：官方支持的用法是“提示”、可选，第三方中转的是“注意”。开着云厂商时模型变量也算官方支持的用法。"""
    sup = k in SUPPORTED_ENV or (cloud and k in MODEL_ENV)
    return _finding("info" if sup else "warn", text, SUPPORTED_ADVICE if (cloud and k in MODEL_ENV) else ENV_ADVICE.get(k, default_advice),
                    fix, sup)


MANAGED_ADVICE = ("系统级托管设置，可能是公司 IT 统一下发的，所以默认不动；是你自己或中转教程加的就勾上一起清理，"
                  "清理时 Windows 会弹窗要管理员确认，点“是”")


def settings_findings():
    """settings.json / settings.local.json：写坏了、env 里的中转设置、apiKeyHelper、强制用 API 登录、非 Claude 的模型名；
    系统级托管设置里的同样几项：Windows 上能一键清理（弹窗要管理员确认），但可能是公司 IT 下发的，归到默认不动的那组；
    别的系统上只提醒（要 sudo 改）。返回 (发现, {变量名: 在哪设的})。"""
    out, where = [], {}
    cloud, admin = cloud_on(), admin_fix_ok()
    files = [(p, False) for p in (os.path.join(claude_config_dir(), n) for n in ("settings.json", "settings.local.json"))]
    files += [(p, True) for p in managed_settings_paths()]
    for path, managed in files:
        if not os.path.isfile(path):
            continue
        try:
            s = read_json(path, {})
        except CamError as e:
            out.append(_finding("bad", f"{short_path(path)} 不是合法的 JSON：Claude Code 会忽略整个文件，里面的设置都不生效（{str(e).split('（')[-1].rstrip('）')}）",
                                "用编辑器打开改好（常见是多了逗号、少了引号），或者先挪走让 Claude Code 重新生成"))
            continue
        if not isinstance(s, dict):
            continue
        who = f"系统级托管设置 {path}" if managed else short_path(path)
        manual = f"这是管理员下发的设置，要管理员权限才能改：{path}" if managed and not admin else ""

        def fx(key, env=False, path=path, managed=managed):  # 托管设置：Windows 上走管理员确认，别的系统只提示
            if managed and not admin:
                return None
            return dict({"type": "json_key", "path": path, "env": env, "key": key}, **({"admin": True} if managed else {}))
        mine = []
        env = s.get("env") if isinstance(s.get("env"), dict) else {}
        for k in SCAN_ENV:
            if k in env and env_value_matters(k, env[k]):
                where.setdefault(k, who)
                f = _env_finding(k, f"{who} 的 env 里设置了 {env_shown(k, env[k])}：{ENV_WHAT[k]}", "不用第三方中转的话去掉它",
                                 fx(k, True), cloud)
                if manual:
                    f["advice"] = manual
                mine.append(f)
        if s.get("apiKeyHelper"):
            mine.append(_finding("info", f"{who} 里设置了 apiKeyHelper：用脚本给出的 Key 代替订阅登录", manual or SUPPORTED_ADVICE,
                                 fx("apiKeyHelper"), True))
        if s.get("forceLoginMethod") == "console":
            mine.append(_finding("info", f"{who} 里设置了 forceLoginMethod=console：只能用 API 账号登录，订阅登录不了", manual or SUPPORTED_ADVICE,
                                 fx("forceLoginMethod"), True))
        if isinstance(s.get("model"), str) and s["model"] and not is_claude_model(s["model"]):
            mine.append(_finding("info" if cloud else "warn",
                                 f"{who} 里的 model={s['model']} 不是 Claude 的模型名" + ("（开着云厂商，可能是那边的写法）" if cloud else
                                                                                    "（第三方中转的设置），用订阅登录时会出错"),
                                 manual or (SUPPORTED_ADVICE if cloud else "去掉它，或者改成 sonnet / opus"),
                                 fx("model"), cloud))
        if managed and admin:  # 可能是公司 IT 下发的：能清，但默认不动
            for f in mine:
                f["optional"], f["advice"] = True, MANAGED_ADVICE
        out += mine
    return out, where


def shell_syntax(path):
    low = path.lower()
    return "fish" if low.endswith(".fish") else "ps" if low.endswith(".ps1") else "sh"


def shell_env_lines(path, names, text=None, syntax=None):
    """配置文件里给这些变量赋值的地方：[(行号, 变量名, 值或 None, simple)]。认 sh/zsh/bash 的 export / 赋值、fish 的 set、
    csh 的 setenv、PowerShell 的 $env:X = 和 SetEnvironmentVariable("X"。值是 $(…) 这类算不出来的给 None，PowerShell 的 $null 当空。
    只认“语句开头”的赋值：alias、echo 里的字、引号里的不算；heredoc 里的跳过。
    simple 表示这一行可以放心整行注释掉：顶格写、只给这一个变量赋值（可以带行尾注释）、不在函数 / if / 循环里、上一行不是续行。
    其它（一行里还有别的命令、只对后面那条命令生效的前缀、缩进在块里的）只提示、不替人改。"""
    if text is None:
        text = read_text_file(path)[0]
        if text is None:
            return []
    syntax = syntax or shell_syntax(path)
    is_fish, is_ps = syntax == "fish", syntax == "ps"
    out, depth, heredoc, cont = [], 0, None, False
    val = r"(\"[^\"]*\"|'[^']*'|[^\s;&|#]*)"
    all_lines = text.splitlines()
    closer = re.compile(r"(\}|fi|done|esac|end)\b")

    def next_is_closer(i):  # 下一条有内容的行是块的结尾：这一行可能是块里唯一的一句，注释掉会让 bash 报语法错
        for ln in all_lines[i:]:
            t = ln.strip()
            if t and not t.startswith("#"):
                return bool(closer.match(t))
        return False
    for n, line in enumerate(all_lines, 1):
        if n == 1:
            line = line.lstrip("﻿")
        s = line.strip()
        prev_cont, cont = cont, line.rstrip().endswith("\\") or (is_ps and line.rstrip().endswith("`"))
        if heredoc is not None:
            if s == heredoc:
                heredoc = None
            continue
        if not s or s.startswith("#"):
            continue
        m = re.search(r"(?<!<)<<-?(?!<)\s*['\"]?([A-Za-z_]\w*)['\"]?", s)
        if m and not is_ps and "((" not in s:
            heredoc = m.group(1)
        nc = re.sub(r"\s+#.*$", "", s)  # 去掉行尾注释再认块的开头结尾（“relay() {  # 中转” 也是函数开头）
        if is_fish:
            net = len(re.findall(r"(?:^|;)\s*(if|for|while|function|switch|begin)\b", nc)) - len(re.findall(r"(?:^|;)\s*end\b", nc))
        elif is_ps:
            net = nc.count("{") - nc.count("}")
        else:
            net = (len(re.findall(r"(?:^|;|&&|\|\||\bthen\b|\bdo\b)\s*(if|while|until|for|case|select)\b", nc))
                   - len(re.findall(r"(?:^|;|&&|\|\|)\s*(fi|done|esac)\b", nc))
                   + (1 if nc.endswith("{") else 0) - (1 if nc.startswith("}") else 0))
        top = depth == 0 and not prev_cont and line[:1] not in (" ", "\t") and not next_is_closer(n)
        for k in names:
            sm = smp = None
            if is_ps:
                sm = re.search(rf"(?:^|;)\s*\$env:{k}\s*=\s*{val}", s, re.I) or \
                    re.search(rf"SetEnvironmentVariable\(\s*['\"]{k}['\"]\s*,\s*(\"[^\"]*\"|'[^']*'|[^,)]+)", s, re.I)
                smp = re.fullmatch(rf"\$env:{k}\s*=\s*{val}\s*(#.*)?", s, re.I)
            elif is_fish:
                sm = re.search(rf"(?:^|;)\s*set\s+(?:-\w+\s+)*{k}\s+{val}", s)
                smp = re.fullmatch(rf"set\s+(?:-\w+\s+)*{k}\s+{val}\s*(#.*)?", s)
            else:
                sm = (re.search(rf"(?:^|;|&&|\|\||\bthen\b|\bdo\b|\{{)\s*(?:export\s+|declare\s+-x\s+|local\s+)?"
                                rf"(?:[A-Za-z_]\w*={val}\s+)*{k}={val}", s)
                      or re.search(rf"(?:^|;)\s*setenv\s+{k}\s+{val}", s))
                smp = (re.fullmatch(rf"(?:export\s+)?{k}={val}\s*(#.*)?", s)
                       or re.fullmatch(rf"setenv\s+{k}\s+{val}\s*(#.*)?", s))
            if not sm:
                continue
            v = sm.group(sm.lastindex).strip("'\"") if sm.lastindex else ""
            if is_ps and v.lower() == "$null":
                v = ""
            out.append((n, k, None if ("$" in v or "`" in v) else v, bool(smp) and top))
        depth = max(0, depth + net)
    return out


PS_PROFILE_NAMES = ("Microsoft.PowerShell_profile.ps1", "profile.ps1", "Microsoft.VSCode_profile.ps1",
                    "Microsoft.PowerShellISE_profile.ps1")


def _norm(p):
    """比较路径用：绝对路径，Windows 上不分大小写。"""
    return os.path.normcase(os.path.abspath(p))


def _real(p):
    """比较“是不是同一个文件”用：先解开符号链接和 Windows 的短文件名（C:\\Users\\RUNNER~1\\…），再按 _norm 的规矩比。
    一键清理记下的是文件的真实路径（real），拿它去对名单时名单那边也要解开，不然 macOS 的 /var → /private/var 这类就对不上。"""
    return os.path.normcase(os.path.realpath(p))


def documents_dirs():
    """“文档”文件夹在哪：注册表里记的真实位置（可能挪到了别的盘、被 OneDrive 接管），再加上常见的几处：
    ~/Documents、个人版 ~/OneDrive/Documents、公司版 ~/OneDrive - 公司名/Documents。测试（CAM_TEST_PS_PROFILES）不读注册表。"""
    out = []
    if IS_WIN and not os.environ.get("CAM_TEST_PS_PROFILES"):
        try:
            import winreg  # noqa: PLC0415
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                v = winreg.QueryValueEx(key, "Personal")[0]
            if v:
                out.append(os.path.expandvars(str(v)))
        except (ImportError, OSError):
            pass
    out += [os.path.join(home(), "Documents"), os.path.join(home(), "OneDrive", "Documents")]
    with contextlib.suppress(OSError):
        out += [os.path.join(home(), n, "Documents") for n in sorted(os.listdir(home())) if n.startswith("OneDrive - ")]
    seen, uniq = set(), []
    for d in out:
        if _norm(d) not in seen:
            seen.add(_norm(d))
            uniq.append(d)
    return uniq


def powershell_profiles():
    """Windows PowerShell 5.1 和 PowerShell 7 的个人配置文件（包括 VS Code、ISE 里用的），“文档”可能在好几处，都看。"""
    return [os.path.join(docs, sub, name) for docs in documents_dirs() for sub in ("WindowsPowerShell", "PowerShell")
            for name in PS_PROFILE_NAMES]


def powershell_system_profiles():
    """所有用户共用的 PowerShell 配置（改要管理员权限）：Windows PowerShell 5.1 的在 System32 下面，PowerShell 7 的在 Program Files 下面。
    测试用 CAM_TEST_PS_SYSTEM 指过去；只设了 CAM_TEST_PS_PROFILES 时不看本机真的。"""
    t = os.environ.get("CAM_TEST_PS_SYSTEM")
    if t is not None:
        return [p for p in t.split(os.pathsep) if p]
    if not IS_WIN or os.environ.get("CAM_TEST_PS_PROFILES"):
        return []
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
    return [os.path.join(d, n) for d in (os.path.join(root, "System32", "WindowsPowerShell", "v1.0"), os.path.join(pf, "PowerShell", "7"))
            for n in ("profile.ps1", "Microsoft.PowerShell_profile.ps1")]


def shell_findings():
    """shell / PowerShell 配置文件里设的中转变量。单独一行、顶格的，一键清理把那一行注释掉（不删，加个标记，能撤销）；
    和别的命令写在一起、在函数或 if 里的，只提示在哪，让人自己改（整行注释掉会连带别的设置，或者让 bash 报语法错）。"""
    out, where = [], {}
    files = [os.path.expanduser(p) for p in SHELL_FILES]
    if IS_WIN or os.environ.get("CAM_TEST_PS_PROFILES"):
        files += powershell_profiles()
    shared = powershell_system_profiles()  # 所有用户共用的：要管理员权限才能改
    files += shared
    shared = {_norm(p) for p in shared}
    names = SCAN_ENV
    cloud, seen, admin = cloud_on(), set(), admin_fix_ok()
    for path in files:
        real = os.path.realpath(path)
        if not os.path.isfile(path) or real in seen:  # 两个名字指向同一个文件（链接）只查一次
            continue
        seen.add(real)
        for n, k, v, simple in shell_env_lines(path, names):
            if not env_value_matters(k, v):
                continue
            where.setdefault(k, f"{short_path(path)} 第 {n} 行")
            common = _norm(path) in shared
            text = ("所有用户共用的 PowerShell 配置 " if common else "") + f"{short_path(path)} 第 {n} 行设置了 {env_shown(k, v)}：{ENV_WHAT[k]}"
            if simple and common and not admin:
                f = _env_finding(k, text, "", None, cloud)
                f["advice"] = f"要管理员权限：用管理员身份打开记事本编辑 {path}，把第 {n} 行删掉，或者在行首加 #"
                out.append(f)
            elif simple:
                fix = {"type": "comment", "path": real, "line": n, "key": k, "syntax": shell_syntax(path)}
                if common:
                    fix["admin"] = True
                f = _env_finding(k, text, "不用第三方中转的话把这一行注释掉", fix, cloud)
                if common:
                    f["advice"] += "（所有用户共用的配置：清理时 Windows 会弹窗要管理员确认，点“是”）"
                out.append(f)
            else:
                f = _env_finding(k, text, "", None, cloud)
                f["advice"] = (f"这一行还有别的内容（或者在函数、if 里面），cam 不替你改：打开 {short_path(path)}，"
                               f"把第 {n} 行里 {k} 那部分删掉" + ("（官方支持的用法，本来就这么用的话留着）" if f["optional"] else ""))
                out.append(f)
    return out, where


WIN_USER_ENV = "Environment"
WIN_SYSTEM_ENV = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"


def win_env_values(system=False):
    """Windows 注册表里的用户（或系统）环境变量：{名字: (值, 类型)}。不是 Windows、读不了时是空的。"""
    try:
        import winreg  # noqa: PLC0415
    except ImportError:
        return {}
    root = winreg.HKEY_LOCAL_MACHINE if system else winreg.HKEY_CURRENT_USER
    out = {}
    try:
        with winreg.OpenKey(root, WIN_SYSTEM_ENV if system else WIN_USER_ENV) as key:
            i = 0
            while True:
                try:
                    name, value, kind = winreg.EnumValue(key, i)
                except OSError:
                    break
                out[name.upper()] = (value, kind)
                i += 1
    except OSError:
        pass
    return out


def win_env_findings():
    """Windows 注册表里的用户、系统环境变量。系统的（setx /M、“编辑系统环境变量”里加的，所有用户都带）要管理员权限才能删：
    一键清理时弹一次 Windows 的管理员确认（admin_ops_run）。"""
    out, where = [], {}
    cloud, admin = cloud_on(), admin_fix_ok()
    for system in (False, True):
        vals = win_env_values(system)
        for k in SCAN_ENV:
            if k in vals and env_value_matters(k, vals[k][0]):
                scope = "系统环境变量" if system else "用户环境变量"
                where.setdefault(k, scope)
                fix = {"type": "win_env", "key": k, "system": True} if system else {"type": "win_env", "key": k}
                f = _env_finding(k, f"Windows {scope}里设置了 {env_shown(k, vals[k][0])}：{ENV_WHAT[k]}", "不用第三方中转的话删掉它",
                                 fix if admin or not system else None, cloud)
                if system:
                    f["advice"] = (f"{f['advice']}。这是系统变量：清理时 Windows 会弹窗要管理员确认，点“是”" if admin else
                                   "要管理员权限：开始菜单搜“编辑系统环境变量” → 环境变量 → 下面的“系统变量”里删掉它")
                out.append(f)
    return out, where


def cmd_autorun_findings():
    """cmd 每次打开都会先运行的命令（注册表 Command Processor 的 AutoRun，当前用户和所有用户的）：命令里直接 set 的变量，
    或者它调用的 .bat / .cmd 里 set 的。只提示在哪，不替你改。"""
    out, where = [], {}
    try:
        import winreg  # noqa: PLC0415
    except ImportError:
        return out, where
    cloud = None
    for root, scope in ((winreg.HKEY_CURRENT_USER, "当前用户"), (winreg.HKEY_LOCAL_MACHINE, "所有用户")):
        try:
            with winreg.OpenKey(root, r"Software\Microsoft\Command Processor") as key:
                cmd = str(winreg.QueryValueEx(key, "AutoRun")[0] or "")
        except OSError:
            continue
        sources = [(f"cmd 的自动运行命令（{scope}，注册表 Command Processor 的 AutoRun）", cmd, False)]
        for m in re.finditer(r'"?([A-Za-z]:\\[^"&|<>]*?\.(?:bat|cmd))\b"?', os.path.expandvars(cmd), re.I):
            text = read_text_file(m.group(1))[0]
            if text:
                sources.append((f"cmd 自动运行的 {short_path(m.group(1))}", text, True))
        for who, text, is_file in sources:
            for n, line in enumerate(text.splitlines(), 1):
                for part in re.split(r"&&|\|\||&", line):
                    sm = re.match(r'\s*@?set\s+"?([A-Za-z_]\w*)=([^"]*?)"?\s*$', part, re.I)
                    k = sm.group(1).upper() if sm else ""
                    if k not in SCAN_ENV or not env_value_matters(k, sm.group(2)):
                        continue
                    cloud = cloud_on() if cloud is None else cloud
                    where.setdefault(k, who)
                    f = _env_finding(k, f"{who}{f' 第 {n} 行' if is_file else ''}设置了 {env_shown(k, sm.group(2))}：{ENV_WHAT[k]}",
                                     "", None, cloud)
                    f["advice"] = ("cmd 每次打开都会运行它：不用第三方中转的话把这一句删掉（批处理文件里也可以在行首加 REM）"
                                   + ("" if is_file else "；在注册表编辑器里改 Command Processor 的 AutoRun"))
                    out.append(f)
    return out, where


def launchctl_value(name):
    try:
        r = subprocess.run(["launchctl", "getenv", name], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return (r.stdout.strip() or None) if r.returncode == 0 else None


def launchctl_findings():
    """macOS：launchctl setenv 设的变量，从 Dock、访达打开的程序都会带上。"""
    out, where = [], {}
    if not IS_MAC:
        return out, where
    for k in SCAN_ENV:
        v = launchctl_value(k)
        if v and env_value_matters(k, v):
            where.setdefault(k, "launchctl")
            out.append(_env_finding(k, f"launchctl 里设置了 {env_shown(k, v)}：{ENV_WHAT[k]}（从程序坞打开的程序都会带上）",
                                    "不用第三方中转的话去掉它", {"type": "launchctl", "key": k}, cloud_on()))
    return out, where


def claude_json_findings():
    out = []
    try:
        cj = read_json(claude_json_file(), {}) or {}
    except CamError:
        return out  # 写坏了的情况“本机 Claude Code”那几行已经报过
    if isinstance(cj, dict) and cj.get("primaryApiKey"):
        out.append(_finding("info", f"{short_path(claude_json_file())} 里存着 API Key（primaryApiKey）：Claude Code 会优先用它，不用订阅登录",
                            SUPPORTED_ADVICE, {"type": "json_key", "path": claude_json_file(), "env": False, "key": "primaryApiKey"}, True))
    return out


def relay_tool_findings():
    """第三方路由工具（claude-code-router）：用 ccr code 启动时请求走它，不走订阅。只提醒，不替你卸载别人的工具。"""
    out = []
    cfg = os.path.join(home(), ".claude-code-router", "config.json")
    if os.path.isfile(cfg) or shutil.which("ccr"):
        out.append(_finding("info", "装了 claude-code-router（第三方路由工具）：用 ccr code 启动时请求走它，不走订阅登录",
                            "不用的话卸载它：npm uninstall -g @musistudio/claude-code-router"))
    return out


def _cmd_missing(cmd):
    """钩子、状态栏、MCP 的命令找不到：返回找不到的那个程序 / 脚本，找得到或者看不出来（管道、$(…)、项目里的相对路径）返回 None。
    “bash /x/y.sh”“python3 x.py”“node x.js” 这类连脚本一起看。"""
    cmd = str(cmd or "").strip()
    if not cmd or any(t in cmd for t in ("|", "&&", "||", ";", "$(", "`", "CLAUDE_PROJECT_DIR", "${")):
        return None
    try:
        parts = shlex.split(cmd, posix=not IS_WIN)
    except ValueError:
        return None
    if not parts:
        return None

    def missing(tok):
        tok = os.path.expandvars(os.path.expanduser(tok.strip('"')))
        if os.sep in tok or "/" in tok:
            return tok if not os.path.exists(tok) else None
        return tok if not shutil.which(tok) else None
    first = missing(parts[0])
    if first:
        return first
    base = os.path.basename(parts[0]).lower()
    if re.match(r"(ba|z|da)?sh$|python[\d.]*$|node(\.exe)?$|pwsh|powershell", base) and len(parts) > 1 and not parts[1].startswith("-"):
        p = os.path.expandvars(os.path.expanduser(parts[1]))
        if (os.sep in p or "/" in p) and os.path.isabs(p) and not os.path.exists(p):
            return p
    return None


def hook_findings():
    """settings.json 里的钩子（hooks）、状态栏（statusLine）指向的程序不在了：Claude Code 每次跑到它都会报错。只提示，不替人删。"""
    out = []
    for n in ("settings.json", "settings.local.json"):
        path = os.path.join(claude_config_dir(), n)
        try:
            st = read_json(path, {}) or {}
        except CamError:
            continue  # 写坏了的情况 settings_findings 已经报过
        if not isinstance(st, dict):
            continue
        cmds = []
        for event, groups in (st.get("hooks") or {}).items() if isinstance(st.get("hooks"), dict) else ():
            for g in groups if isinstance(groups, list) else ():
                for h in (g.get("hooks") or []) if isinstance(g, dict) else ():
                    if isinstance(h, dict) and h.get("type", "command") == "command" and h.get("command"):
                        cmds.append((f"钩子 {event}", h["command"]))
        sl = st.get("statusLine")
        if isinstance(sl, dict) and sl.get("type", "command") == "command" and sl.get("command"):
            cmds.append(("状态栏 statusLine", sl["command"]))
        for what, cmd in cmds:
            gone = _cmd_missing(cmd)
            if gone:
                out.append(_finding("warn", f"{short_path(path)} 的{what}要运行的 {short_path(gone)} 找不到：Claude Code 每次跑到它都会报错",
                                    "改对路径，或者在 /hooks（状态栏在 /statusline）里去掉它"))
    return out


MCP_PROJECTS_MAX = 50  # 最多看几个项目的 .mcp.json（~/.claude.json 里记着用过的项目，可能很多）


def mcp_findings():
    """MCP 服务器的命令找不到、项目里的 .mcp.json 写坏了：Claude Code 启动时这几个 MCP 连不上。只提示。"""
    out = []
    try:
        cj = read_json(claude_json_file(), {}) or {}
    except CamError:
        return out
    if not isinstance(cj, dict):
        return out
    where = [("用户级", short_path(claude_json_file()), cj.get("mcpServers"))]
    projects = cj.get("projects") if isinstance(cj.get("projects"), dict) else {}
    for proj, conf in list(projects.items())[:MCP_PROJECTS_MAX]:
        if isinstance(conf, dict) and conf.get("mcpServers"):
            where.append((f"项目 {short_path(proj)} 的本地", short_path(claude_json_file()), conf["mcpServers"]))
        mj = os.path.join(proj, ".mcp.json")
        if os.path.isfile(mj):
            try:
                m = read_json(mj, {}) or {}
            except CamError:
                out.append(_finding("warn", f"{short_path(mj)} 不是合法的 JSON：这个项目里的 MCP 服务器都不会加载", "用编辑器打开改好"))
                continue
            if isinstance(m, dict):
                where.append((f"项目 {short_path(proj)}", short_path(mj), m.get("mcpServers")))
    for scope, file, servers in where:
        for name, conf in (servers or {}).items() if isinstance(servers, dict) else ():
            if not isinstance(conf, dict) or not conf.get("command") or conf.get("type") in ("http", "sse"):
                continue
            cmd = " ".join([str(conf["command"])] + [shlex.quote(str(a)) for a in (conf.get("args") or [])[:1]])
            gone = _cmd_missing(cmd)
            if gone:
                out.append(_finding("warn", f"MCP 服务器 {name}（{scope}，{file}）要运行的 {short_path(gone)} 找不到：Claude Code 里它连不上",
                                    f"装上它，或者改对命令；不用了就 claude mcp remove {name}"))
    return out


def ca_findings():
    """NODE_EXTRA_CA_CERTS 指向的证书文件不在了：Claude Code 启动时会报错。看当前进程和 settings.json 的 env。"""
    out = []
    srcs = [("环境变量", os.environ)]
    for n in ("settings.json", "settings.local.json"):
        path = os.path.join(claude_config_dir(), n)
        try:
            st = read_json(path, {}) or {}
        except CamError:
            continue
        if isinstance(st, dict) and isinstance(st.get("env"), dict):
            srcs.append((f"{short_path(path)} 的 env", st["env"]))
    for who, env in srcs:
        v = env.get("NODE_EXTRA_CA_CERTS")
        if v and not os.path.isfile(os.path.expanduser(str(v))):
            out.append(_finding("warn", f"{who}里的 NODE_EXTRA_CA_CERTS 指向的 {short_path(str(v))} 不存在：Claude Code 启动时会报错",
                                "改成正确的证书文件路径；不需要了就去掉它"))
    return out


OWNER_SCAN_MAX = 3000  # 查归属时最多看多少个文件（会话记录很多的话不全看）


def owner_findings():
    """配置目录、~/.claude.json 里有不归自己的文件（用 sudo 跑过 claude 会变成 root 的）：之后登录、切号写不进去。只在 macOS / Linux 上查。"""
    if IS_WIN or not hasattr(os, "getuid"):
        return []
    me, bad, seen = os.getuid(), [], 0
    cfg = claude_config_dir()
    paths = [cfg, claude_json_file()]
    for root, dirs, files in os.walk(cfg):
        dirs[:] = [d for d in dirs if d != "node_modules"]
        for n in dirs + files:
            paths.append(os.path.join(root, n))
            seen += 1
        if seen > OWNER_SCAN_MAX:
            break
    for p in paths:
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if st.st_uid != me:
            bad.append(p)
    if not bad:
        return []
    try:
        import pwd  # noqa: PLC0415
        owner = pwd.getpwuid(os.lstat(bad[0]).st_uid).pw_name
    except (ImportError, KeyError, OSError):
        owner = "别的用户"
    return [_finding("warn", f"Claude Code 的配置里有 {len(bad)} 个文件归 {owner}（比如 {short_path(bad[0])}）：多半是用 sudo 跑过 claude，"
                     "之后登录、切号可能写不进去",
                     f"sudo chown -R {getpass.getuser()} {shlex.quote(cfg)} {shlex.quote(claude_json_file())}")]


def env_removed_by_fix():
    """一键清理从 Windows 用户环境变量里删掉过（还没撤销）的变量名：进程身上还有它们，就是删之前启动、带着的旧值。"""
    keys = set()
    for _, m in env_fix_backups(Store()):
        for it in m.get("items") or []:
            if it.get("type") == "win_env" and not it.get("undone") and not m.get("undone_at"):
                keys.add(it.get("key"))
    return keys


# shell / PowerShell 配置里给 claude 起的别名、同名函数：bash / zsh 的 alias claude=…、claude() {…}、function claude…，
# fish 的 alias claude …、function claude，PowerShell 的 function claude、Set-Alias / New-Alias claude
CLAUDE_WRAP_RE = re.compile(
    r"^\s*(?:(?P<alias>alias\s+(?:-g\s+)?claude(?:=|\s)|(?:Set|New)-Alias\s+(?:-Name\s+)?claude(?:\s|$))"
    r"|(?:function\s+)?claude\s*\(\s*\)|function\s+claude(?:\s|\{|$))", re.I)
CLAUDE_WRAP_OURS_RE = re.compile(r"\bcam(?:\.py|\.cmd)?[\"']?\s+claude\b")  # 指到 cam claude 的是 cam 自己的用法，不提


def claude_wrap_findings():
    """终端配置里给 claude 定义的别名、同名函数：在终端里敲 claude，运行的是它，不是直接运行 Claude Code。
    很多是自己加的（自己的项目、常用参数），所以只是“提示”：说在哪个文件第几行，不显示内容（里面可能带着 Key）；
    指到 cam claude 的不提。函数看定义那行和后面几行。"""
    files = [os.path.expanduser(p) for p in SHELL_FILES]
    if IS_WIN or os.environ.get("CAM_TEST_PS_PROFILES"):
        files += powershell_profiles()
    files += powershell_system_profiles()
    out, seen = [], set()
    for path in files:
        real = os.path.realpath(path)
        if not os.path.isfile(path) or real in seen:
            continue
        seen.add(real)
        lines = (read_text_file(path)[0] or "").splitlines()
        for n, line in enumerate(lines, 1):
            m = CLAUDE_WRAP_RE.match(line)
            if not m:
                continue
            body = [line]
            if not m.group("alias"):  # 函数：看到它的右花括号（fish / PowerShell 的 end、}）为止，最多十几行
                for nxt in lines[n:n + 12]:
                    body.append(nxt)
                    if nxt.strip() in ("}", "end"):
                        break
            if CLAUDE_WRAP_OURS_RE.search(" ".join(body)):
                continue
            kind = "别名" if m.group("alias") else "同名函数"
            out.append(_finding("info", f"{short_path(path)} 第 {n} 行给 claude 定义了{kind}：在终端里敲 claude，运行的是它，不是直接运行 Claude Code",
                                "是你自己加的（自己的项目、常用参数）就没事；不记得加过的话打开这个文件看看它做了什么，不认识就把这一行删掉"))
    return out


def override_findings():
    """会让 Claude Code 不用订阅登录的设置，一句一条（cam doctor、cam env install 用）。"""
    return [f["text"] for f in env_findings()[0] if f["fix"] is not None or f["level"] != "info"]


def env_findings():
    """一键清理和体检看的全部发现：会让 Claude Code 偏离订阅登录的设置（login_override_findings），加上证书、钩子、MCP、
    文件归属、第三方路由工具、给 claude 包的一层。返回 (发现, 当前进程里还带着的变量名)。"""
    out, live = login_override_findings()
    return (out + ca_findings() + hook_findings() + mcp_findings() + owner_findings() + relay_tool_findings()
            + claude_wrap_findings()), live


def login_override_findings():
    """本机所有会让 Claude Code 偏离订阅登录的设置，按来源查：settings.json（含托管设置）、shell / PowerShell 配置文件、
    Windows 注册表、macOS launchctl、~/.claude.json，最后是只在当前进程里有的（这次手动 export 的，或者启动它的程序带的）。
    返回 (发现, 当前进程里还带着的变量名)。"""
    out, where = [], {}
    for fn in (settings_findings, shell_findings, win_env_findings, cmd_autorun_findings, launchctl_findings):
        items, w = fn()
        out += items
        for k, v in w.items():
            where.setdefault(k, v)
    out += claude_json_findings()
    live = [k for k in SCAN_ENV if os.environ.get(k) and env_value_matters(k, os.environ.get(k))]
    reg = set(win_env_values()) | set(win_env_values(True)) if IS_WIN else set()
    removed = env_removed_by_fix() if IS_WIN else set()
    for k in list(live):
        # 只认 cam env fix 从 Windows 用户环境变量里删掉过的：没删过的可能是这个终端里自己 set 的，照旧提示
        if k not in where and IS_WIN and k.upper() not in reg and k in removed:
            # Windows 系统里已经没有了（比如刚一键清理掉）：这个进程是删之前启动的，身上带着旧值。面板服务直接把它从自己身上去掉
            # （它起的 claude、跑的检查都不会再带上）；终端里只提示，新开一个就没了
            if PROC_ROLE == "serve":
                os.environ.pop(k, None)
                live.remove(k)
                continue
            out.append(_finding("info", f"环境变量 {k} 在 Windows 系统里已经删掉了，但这个终端是删之前打开的，还带着旧值",
                                "新开一个终端就没了（托盘和面板服务会自己去掉）"))
            where[k] = "旧进程"
    for k in live:
        if k not in where:
            f = _env_finding(k, f"环境变量 {env_shown(k, os.environ.get(k))} 只在当前这个终端里有：{ENV_WHAT[k]}", "", None, cloud_on())
            f["advice"] = "不是在配置文件里设的（可能是这次手动 export 的，或者打开终端的程序带的）：关掉终端重开就没了，重开还在就看看是哪个程序设的"
            out.append(f)
    return out, live


def install_kind(real):
    """这份 claude 是怎么装的：原生（官方安装器：~/.local/share/claude/ 里的版本，Windows 上是 claude.exe）、
    npm（官方的 @anthropic-ai/claude-code 包，包括装在 Homebrew 的 Node 下面的）、Homebrew（brew 的 cask）、
    第三方（npm 里别的包，比如中转工具自带的 claude 包装）或其它（~/.local/bin 里别的脚本这类，看不出来的）。
    Windows 上 npm 的是 claude.cmd 这类启动脚本，看脚本里指向哪个包。"""
    low = real.replace("\\", "/").lower()
    if "node_modules" in low:
        return "npm" if "@anthropic-ai/claude-code" in low else "第三方"
    if "/.local/share/claude/" in low or (low.endswith("/.local/bin/claude.exe") and IS_WIN):
        return "原生"
    if "homebrew" in low or "/cellar/" in low or "caskroom" in low:
        return "Homebrew"
    if "/.claude/local/" in low:
        return "npm（本地）"
    if not low.endswith(".exe"):
        head = (read_text_file(real)[0] or "")[:4096].replace("\\", "/").lower()
        pkg = os.path.isdir(os.path.join(os.path.dirname(real), "node_modules", "@anthropic-ai", "claude-code"))
        if "@anthropic-ai/claude-code" in head and pkg:  # npm 的启动脚本（Windows 的 claude.cmd 这类）：旁边就是装好的包
            return "npm"
        if "node_modules" in head and "@anthropic-ai/claude-code" not in head:  # 指向 npm 里别的包：第三方包装
            return "第三方"
    return "其它"


def claude_installs():
    """PATH 里所有的 claude，排在前面的是实际会运行的那个。返回 [(路径, 真实路径, 安装方式)]。
    一个目录算一份：npm 在同一个目录里放 claude、claude.cmd、claude.ps1 几个启动脚本（Windows 上以前会误报成“2 份”）；
    nvm 这类用链接指过去的目录按真实路径去重。"""
    names = ("claude.exe", "claude.cmd", "claude") if IS_WIN else ("claude",)
    seen, out = set(), []
    dirs = os.environ.get("PATH", "").split(os.pathsep)
    native_bin = os.path.join(home(), ".local", "bin")  # 官方安装器装在这里；菜单栏 / 托盘起的面板服务 PATH 可能没有它，排在最后也看一眼
    if native_bin not in dirs:
        dirs.append(native_bin)
    for d in dirs:
        if not d:
            continue
        for n in names:
            p = os.path.join(d, n)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                real = os.path.realpath(p)
                key = os.path.normcase(os.path.dirname(real)) if IS_WIN else real
                if key not in seen:
                    seen.add(key)
                    out.append((p, real, install_kind(real)))
                break  # 同一个目录里的几个启动脚本只算第一个
    return out


def npm_next_to(path):
    """卸载 npm 版 claude 要用的 (npm, 前缀)：前缀按 claude 放在哪推（Unix 是 前缀/bin/claude，Windows 是 前缀\\claude.cmd），
    卸载时用 --prefix 明确指给 npm，不按它自己配置里的前缀（不然可能卸到另一份上）。前缀下面确实有官方的包才算；npm 优先用同一个目录里的。"""
    d = os.path.dirname(path)
    prefix = d if IS_WIN else os.path.dirname(d)
    pkg = os.path.join(prefix, "node_modules" if IS_WIN else os.path.join("lib", "node_modules"), "@anthropic-ai", "claude-code")
    if not os.path.isdir(pkg):
        return None
    for n in (("npm.cmd", "npm.exe") if IS_WIN else ("npm",)):
        p = os.path.join(d, n)
        if os.path.isfile(p):
            return p, prefix
    npm = shutil.which("npm")
    return (npm, prefix) if npm else None


def channel_label(latest):
    """最新版本是从哪查来的，一句话：“latest 渠道”“npm 上的 latest”“Homebrew 的 stable”。latest 是 latest_claude_version 的结果。"""
    src = latest[2] if len(latest) > 2 else ""
    return f"npm 上的 {latest[0]}" if src == "npm" else f"Homebrew 的 {latest[0]}" if src == "Homebrew" else f"{latest[0]} 渠道"


def brew_upgrade_cmd(inst):
    """Homebrew 装的那份怎么升：装的是哪个包就升哪个（claude-code 跟 stable，claude-code@latest 跟 latest）。"""
    return "brew upgrade claude-code@latest" if update_source(inst)[1] == "latest" else "brew upgrade claude-code"


def install_findings(latest=None, auto=True):
    """装了几份、实际跑的是哪份、是不是官方的、是不是最新的。返回 (发现, 实际运行的那份或 None, 它的版本号)。

    多份时只留一份：官方原生的 > 官方 npm / Homebrew 的 > 现在实际运行的那份；多出来的 npm 版用 npm uninstall --prefix 卸掉
    （前缀按那份 claude 放在哪推，见 npm_next_to），别的（Homebrew、第三方包装、看不出来的）只提醒。升级只对留下的那份、
    而且是官方的才做。auto=False（面板：服务进程看到的 PATH 可能和你的终端不一样）时卸载、升级都只提示，到终端里跑 cam env fix。"""
    out = lost_exe_findings()
    found = claude_installs()
    if not found:
        return out + [_finding("bad", "Claude Code 命令：没找到", "运行 cam env install 用官方安装器安装")], None, None
    p, real, kind = found[0]
    ver = claude_version_soon(p)
    if ver and "claude code" not in ver.lower():
        out.append(_finding("warn", f"实际运行的 claude（{short_path(p)}）报的版本是“{ver[:60]}”，不像官方的 Claude Code（官方的写着 Claude Code）",
                            "可能是第三方工具的包装。不用的话卸载它，再运行 cam env install 装官方的"))
    if kind == "第三方":
        out.append(_finding("warn", f"实际运行的 claude（{short_path(p)}）是第三方的 npm 包，不是官方的 @anthropic-ai/claude-code",
                            "不用的话卸载它，再运行 cam env install 装官方的"))
    keep, keep_ver = found[0], ver
    terminal = "在终端里运行 cam env fix 处理（面板看到的 PATH 可能和你的终端不一样）"
    if len(found) > 1:
        keep = kept_install(found)
        keep_ver = ver if keep == found[0] else claude_version_soon(keep[0])
        extra = [f for f in found if f != keep]
        npm = {q: npm_next_to(q) for q, r, k in extra if k == "npm"}
        items = [{"npm": npm[q][0], "prefix": npm[q][1], "path": q, "keep": keep[0]} for q, r, k in extra if npm.get(q)]
        by_hand = [(q, k) for q, r, k in extra if not npm.get(q)]
        how = "；".join(f"{short_path(q)}：" + ("Homebrew 装的用 brew uninstall --cask claude-code 卸载" if k == "Homebrew" else "不用的话手动删掉它")
                       for q, k in by_hand)
        text = (f"PATH 里有 {len(found)} 份 claude，实际运行的是第一个："
                + "；".join(f"{short_path(q)}（{k}）" + (f" → {short_path(r)}" if r != q else "") for q, r, k in found))
        advice = f"多份并存容易出现“升级了却没生效”，保留 {short_path(keep[0])}（{keep[2]}）"
        if items and not by_hand and auto:  # 多出来的都是 npm 装的：一键清理用 npm 卸掉
            out.append(_finding("warn", text, advice + "，别的用 npm 卸掉", {"type": "npm_uninstall", "items": items}))
        else:
            out.append(_finding("warn", text, advice + (f"。{how}" if how else "") + ("" if auto or not items else f"。{terminal}")))
            for a in items if auto else []:
                out.append(_finding("info", f"多出来的一份：{short_path(a['path'])}（npm）", "一键清理会用 npm 卸掉",
                                    {"type": "npm_uninstall", "items": [a]}))
    cur = re.search(r"\d+\.\d+\.\d+", keep_ver or "")
    src = update_source(keep)
    if latest and len(latest) > 2 and latest[2] != src[0]:  # 查来的不是这份升级时跟的那个来源（npm 的和官方安装器的不是一个数）：不比
        latest = None
    if latest and cur and _version_key(latest[1]) and _version_key(cur.group(0)) and _version_key(latest[1]) > _version_key(cur.group(0)):
        text = f"Claude Code 有新版本 {latest[1]}（现在是 {cur.group(0)}，{channel_label(latest)}）"
        if keep[2] == "Homebrew":
            out.append(_finding("warn", text, brew_upgrade_cmd(keep)))
        elif keep[2] in ("原生", "npm", "npm（本地）") and auto:
            out.append(_finding("warn", text, "运行 claude update 更新", {"type": "update", "exe": keep[0]}))
        else:
            out.append(_finding("warn", text, "运行 claude update 更新" + ("" if keep[2] in ("原生", "npm", "npm（本地）") else "（这份不是官方装的，先确认它是什么）")))
    return out, found[0], ver


def cache_finding():
    """可以重新生成的缓存：可选（默认不清）。配置目录看着不像 Claude Code 的（没有 projects / settings.json / 凭据，或者就是主目录）时不碰，
    免得 CLAUDE_CONFIG_DIR 指错了把同名的别的文件夹删了（大小写不敏感的 Mac 上 downloads 就是“下载”）。"""
    cfg = claude_config_dir()
    if os.path.realpath(cfg) == os.path.realpath(home()) or not any(
            os.path.exists(os.path.join(cfg, n)) for n in ("projects", "settings.json", ".credentials.json", "statsig")):
        return []
    cache = [os.path.join(cfg, n) for n in CACHE_ITEMS if os.path.lexists(os.path.join(cfg, n))]
    if not cache:
        return []
    size = sum(path_size(p) for p in cache)
    return [_finding("info", f"Claude Code 的缓存 {len(cache)} 项（{human_size(size)}）：可以重新生成，清掉能排除旧缓存引起的怪问题",
                     "和 cam env clean 一样，会话记录、设置不动（可选，默认不清）", {"type": "cache", "paths": cache}, True)]


# ---- Claude Code 默认开着的几样：不是问题、不算分，和登录也没关系。列出来让人知道有这回事、这台电脑上现在开着没有、想关怎么关。
# 设置名和判断都对着 Claude Code 2.1.337 的程序核过（设置说明里的原话、读环境变量的那几行），以后的版本改了名字这里要跟着改；
# 核不到的不写。能用一个官方设置关掉的两样（起草反馈、使用数据上报）可以替人写进用户的 settings.json：
# cam env fix --defaults，和“一键清理”分开做、改前备份、--undo 能撤销；别的只说明
def _env_flag_on(name, value):
    """这个环境变量算不算“设了”，照 Claude Code 自己的判断：DISABLE_TELEMETRY、CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC
    只要不是空的就算；别的（DO_NOT_TRACK、DISABLE_AUTOUPDATER 这类）写成 0 / false / no / off 不算。"""
    v = "" if value is None or value is False else "1" if value is True else str(value).strip()
    if name in ("DISABLE_TELEMETRY", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"):
        return bool(v)
    return bool(v) and v.lower() not in ("0", "false", "no", "off")


def default_findings():
    """Claude Code 默认开着的几样，这台电脑上的情况：[{"key", "on", "text", "advice", "fix", "done"}]。
    on：True 开着，False 已经关了，None 没有开关（只是说明）。fix：cam 能替人关的才有（往用户的 settings.json 写一项），
    done 是关完之后说的那句。只看托管设置和用户的 settings.json（各个项目自己的设置这里看不到）、当前进程带的环境变量。"""
    cfg = claude_config_dir()
    user = os.path.join(cfg, "settings.json")
    layers, writable = [], os.path.isdir(cfg)  # [(写在哪, 是不是托管设置, 内容)]，托管的优先级高，排前面
    for path, managed in [(p, True) for p in managed_settings_paths()] + [(user, False)]:
        if not os.path.isfile(path):
            continue
        try:
            st = read_json(path, {})
        except CamError:
            writable = writable and managed  # 用户的 settings.json 写坏了：不往里写（“一键清理”那边会报）
            continue
        if isinstance(st, dict):
            layers.append((f"系统级托管设置 {path}" if managed else short_path(path), managed, st))
    try:
        cj = read_json(claude_json_file(), {}) or {}
    except CamError:
        cj = {}
    cj = cj if isinstance(cj, dict) else {}

    def setting(key):
        """这一项设置最后算数的是哪一层的：(值, 写在哪, 是不是托管设置)；都没写是 (None, "", False)。"""
        return next(((st[key], who, managed) for who, managed, st in layers if key in st), (None, "", False))

    def env_hit(*names):
        """这几个环境变量有没有哪个设了：先看 settings 的 env，再看当前进程带的。(变量名, "在哪里") 或 None。"""
        for who, _, st in layers:
            env = st.get("env") if isinstance(st.get("env"), dict) else {}
            for n in names:
                if _env_flag_on(n, env.get(n)):
                    return n, f"{who} 的 env 里"
        return next(((n, "当前环境变量里") for n in names if _env_flag_on(n, os.environ.get(n))), None)

    out = []

    def add(key, on, text, advice="", fix=None, done=""):
        out.append({"key": key, "on": on, "level": "info", "text": text, "advice": advice, "fix": fix if writable else None, "done": done})

    def set_fix(key, value, env=False):
        return {"type": "json_set", "path": user, "env": env, "key": key, "value": value}

    # 1. 起草反馈。程序里的原话：Drafts live only on this machine and are never sent without you. Unsent drafts expire after 30 days.
    v, who, managed = setting("feedbackDrafts")
    if v == "off":
        add("feedback", False, f"替你起草反馈（Claude-drafted feedback）：已经关了，{who} 里 feedbackDrafts 是 off")
    else:
        add("feedback", True, "Claude Code 会替你起草反馈报告（Claude-drafted feedback）：草稿只存在这台电脑上，你点了发送才会发给 Anthropic，30 天没发的自动过期",
            f"这一项是 {who} 定的，要管理员改" if managed else
            "不想让它起草：在 Claude Code 里输入 /config，把 Claude-drafted feedback 关掉；让 cam 关的话，是把 settings.json 里的 feedbackDrafts 设成 off",
            None if managed else set_fix("feedbackDrafts", "off"), f"关掉了替你起草反馈：{short_path(user)} 里 feedbackDrafts 设成了 off")
    # 2. 使用数据上报。DISABLE_TELEMETRY / DO_NOT_TRACK 设了以后功能开关也不再从服务器取，远程发起的会话接不了（程序里的提示原话）
    hit = env_hit("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY", "DO_NOT_TRACK")
    if hit:
        add("telemetry", False, f"使用数据上报（遥测）：已经关了，{hit[1]}设了 {hit[0]}")
    else:
        add("telemetry", True, "Claude Code 默认向 Anthropic 上报使用数据（遥测）",
            "想关掉：设环境变量 DISABLE_TELEMETRY=1；让 cam 关的话，是写进 settings.json 的 env 里。连带影响：关掉后功能开关也不再从服务器取，"
            "从别的设备远程发起、在这台电脑上跑的会话可能接不了，在意这个就留着",
            set_fix("DISABLE_TELEMETRY", "1", env=True), f"关掉了使用数据上报：{short_path(user)} 的 env 里加了 DISABLE_TELEMETRY=1")
    # 3. 自动更新：只说明。关的办法有，但版本会停在旧的，不替人关
    hit = env_hit("DISABLE_UPDATES", "DISABLE_AUTOUPDATER", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")
    if not hit and cj.get("autoUpdates") is False and (cj.get("installMethod") != "native" or cj.get("autoUpdatesProtectedForNative") is not True):
        hit = ("autoUpdates=false", f"{short_path(claude_json_file())} 里")
    if hit:
        add("update", False, f"自动更新：已经关了，{hit[1]}设了 {hit[0]}，版本会一直停在现在这个")
    else:
        add("update", True, "Claude Code 会自己更新到新版本" + ("（现在跟的是 stable 稳定通道）" if setting("autoUpdatesChannel")[0] == "stable" else ""),
            "一般留着。想晚一点再拿到新版本：settings.json 里把 autoUpdatesChannel 设成 stable；完全关掉是环境变量 DISABLE_AUTOUPDATER=1，"
            "版本会一直停在旧的，不建议")
    # 4. 自动压缩上下文：只说明。设置说明原话：Automatically compact conversation when context fills
    hit = env_hit("DISABLE_COMPACT", "DISABLE_AUTO_COMPACT")
    v, who, _ = setting("autoCompactEnabled")
    if not hit and v is False:
        hit = ("autoCompactEnabled=false", f"{who} 里")
    if not hit and v is None and cj.get("autoCompactEnabled") is False:  # 老版本存在 ~/.claude.json 里的
        hit = ("autoCompactEnabled=false", f"{short_path(claude_json_file())} 里")
    if hit:
        add("compact", False, f"自动压缩上下文（Auto-compact）：已经关了，{hit[1]}设了 {hit[0]}")
    else:
        add("compact", True, "对话快把上下文占满时，Claude Code 会自动压缩前面的内容（Auto-compact）：压缩之后，早先的细节只剩一份摘要",
            "为的是长对话能接着聊，一般留着。想自己决定什么时候压缩：在 Claude Code 里输入 /config 关掉 Auto-compact，需要时手动输入 /compact")
    # 5. 小模型：没有开关，只说明。工具说明原话：using a small fast model；钩子说明：If not specified, uses the default small fast model
    add("smallmodel", None, "有些小任务用的不是你选的主模型，是一个小而快的模型：WebFetch 读网页内容、prompt 类型的钩子默认都是",
        "这是本来的设计，不是把你的对话悄悄降级；主对话现在用哪个模型，在 Claude Code 里输入 /model 看。"
        "另外，启动时加 --fallback-model 可以指定主模型繁忙时换用哪个备用模型")
    return out


def env_fix_plan(latest=None, with_cache=True, auto_install=True, prog=None):
    """一键清理要做什么：{"fix": [默认就改的], "optional": [官方支持的用法、缓存，勾上才改], "manual": [要人自己处理的],
    "defaults": [Claude Code 默认开着的几样，见 default_findings；不属于清理，单独做],
    "live": [当前进程里还带着的变量], "running": 在跑的 claude 数（查不出来是 None，当作有）, "digest": 清单的指纹}。
    每条 {"level", "text", "advice", "fix", "optional"}，fix 是怎么改（不含任何值）。auto_install 见 install_findings。
    latest 也可以是个取结果的函数（in_background 给的：联网查版本和读本机设置同时做，用到时才等它）；
    prog 给了就把每一步记进去（ENV_FIX_STEPS，面板的进度卡用）。"""
    prog = prog or NO_PROGRESS
    step = lambda key, fn: tracked(prog, key, fn)()  # noqa: E731
    items, live = step("settings", env_findings)
    if callable(latest):
        latest = latest()
    inst = step("installs", lambda: install_findings(latest, auto_install)[0])
    items = inst + items + (step("cache", cache_finding) if with_cache else [])
    procs = step("procs", running_claude_processes)
    plan = {"fix": [i for i in items if i["fix"] and not i["optional"]], "optional": [i for i in items if i["fix"] and i["optional"]],
            "manual": [i for i in items if not i["fix"] and i["level"] != "ok"],
            "live": live, "running": None if isinstance(procs, ProcsUnknown) else len(procs)}
    plan["digest"], plan["digest_optional"] = env_plan_digest(plan["fix"]), env_plan_digest(plan["optional"])
    plan["defaults"] = step("defaults", default_findings)
    plan["digest_defaults"] = env_plan_digest([f for f in plan["defaults"] if f["fix"]])
    return plan


def env_plan_digest(items):
    """要改的东西的指纹：面板确认的清单和真正执行时重新算的清单要一样，不一样就不改（比如刚好查到了新版本，多出一条升级）。
    只看“怎么改”（哪个文件哪一项、哪一行），不看说明文字：缓存的大小一直在变，算进去就几乎每次都对不上。"""
    raw = json.dumps([f["fix"] for f in items], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _broadcast_env_change():
    """Windows：告诉资源管理器环境变量改了，之后新开的终端才拿到新值（已经开着的不变）。"""
    try:
        import ctypes  # noqa: PLC0415
        res = ctypes.c_ulong()
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, ctypes.byref(res))
    except (ImportError, AttributeError, OSError):
        pass


def _win_env_set(name, value, kind):
    import winreg  # noqa: PLC0415
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WIN_USER_ENV, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, name, 0, kind, value)


# ---- 要管理员权限的几项：Windows 系统环境变量、系统级托管设置、所有用户共用的 PowerShell 配置。
# 一键清理（和撤销）时攒到最后一起做，弹一次 Windows 的管理员确认（UAC）；点“否”就只是这几项没做，别的照常

def admin_fix_ok():
    """要管理员权限的几项能不能一键清理：Windows 上能（弹窗确认），别的系统上只提示怎么用 sudo 改。测试里换掉它。"""
    return IS_WIN


def win_is_admin():
    """这个进程是不是已经有管理员权限（用管理员身份打开的终端）：是的话直接做，不用再弹窗。"""
    try:
        import ctypes  # noqa: PLC0415
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (ImportError, AttributeError, OSError):
        return False


def admin_files():
    """管理员那一步只肯改这几个文件。"""
    return managed_settings_paths() + powershell_system_profiles()


ADMIN_JOB, ADMIN_RESULT = "admin-job.json", "admin-result.json"
ADMIN_TIMEOUT = 300  # 等弹窗、等它做完最多几秒


def _admin_do(ops, workdir):
    """真正动手的那一步（已经有管理员权限）。ops 每项是
    {"op": "reg_del" | "reg_set", "key", "value"?, "kind"?}：系统环境变量，只认 cam 查的那几个名字；
    {"op": "write", "path", "src", "expect"}：把 workdir 里准备好的 src 换上去，只认 admin_files 里的文件，
    文件现在的指纹得是 expect（不是就说明刚被别人改过，不动）。返回每项的结果：None 是做成了，不然是原因。"""
    allowed = {_real(p) for p in admin_files()}
    out = []
    for op in ops:
        try:
            kind = op.get("op")
            if kind in ("reg_del", "reg_set"):
                if op.get("key") not in SCAN_ENV:
                    raise CamError("不是 cam 会清理的变量，没动")
                import winreg  # noqa: PLC0415
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WIN_SYSTEM_ENV, 0, winreg.KEY_SET_VALUE) as key:
                    if kind == "reg_del":
                        with contextlib.suppress(FileNotFoundError):
                            winreg.DeleteValue(key, op["key"])
                    else:
                        winreg.SetValueEx(key, op["key"], 0, int(op["kind"]), op["value"])
            elif kind == "write":
                path, data = op.get("path") or "", op.get("src") or ""
                if _real(path) not in allowed:
                    raise CamError("不是 cam 会改的文件，没动")
                if os.path.dirname(_real(data)) != _real(workdir):
                    raise CamError("要换上的内容不在这次的备份目录里，没动")
                if _sha(read_bytes(path)) != op.get("expect"):
                    raise CamError("文件刚被别的程序改过，没动（重新清理一次）")
                with open(data, "rb") as f:
                    write_bytes_atomic(path, f.read())
            elif kind == "svc_del":
                if op.get("name") != DESKTOP_SERVICE:
                    raise CamError("不是 cam 会动的服务，没动")
                subprocess.run(["sc.exe", "stop", DESKTOP_SERVICE], capture_output=True, timeout=60, stdin=subprocess.DEVNULL, **NO_WINDOW)
                r = subprocess.run(["sc.exe", "delete", DESKTOP_SERVICE], capture_output=True, timeout=60, stdin=subprocess.DEVNULL, **NO_WINDOW)
                if r.returncode not in (0, 1060, 1072):  # 1060：已经没有这个服务；1072：已经标成删除，重启后消失
                    raise CamError(last_line_of(decode_output(r.stdout), decode_output(r.stderr)) or f"sc.exe 的退出码是 {r.returncode}")
            else:
                raise CamError("不认识的操作")
            out.append(None)
        except ImportError:
            out.append("这台电脑不是 Windows")
        except PermissionError:
            out.append("没有管理员权限，改不了")
        except (OSError, CamError, KeyError, TypeError, ValueError) as e:
            out.append(str(e) or type(e).__name__)
    return out


def _run_elevated(args, timeout):
    """Windows：用管理员权限运行 args（弹 UAC 确认，窗口不显示），等它结束，返回退出码；弹窗里点了“否”返回 None。"""
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS：拿到进程句柄，等它做完
    info.lpVerb, info.lpFile, info.lpParameters, info.nShow = "runas", args[0], subprocess.list2cmdline(args[1:]), 0
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        err = ctypes.get_last_error()
        if err == 1223:  # ERROR_CANCELLED：弹窗里点了“否”
            return None
        raise CamError(f"没能用管理员权限启动（Windows 错误 {err}）")
    if not info.hProcess:
        raise CamError("没能用管理员权限启动")
    try:
        if kernel32.WaitForSingleObject(info.hProcess, int(timeout * 1000)) != 0:
            raise CamError("管理员那一步太久没做完")
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return code.value
    finally:
        kernel32.CloseHandle(info.hProcess)


def admin_ops_run(ops, workdir):
    """要管理员权限的几项一起做。已经是管理员就直接做；不是就把要做的写进 workdir 里的 admin-job.json，弹一次 UAC，
    起一个看不见的管理员进程（cam env admin-job）做完、写回结果。点了“否”、超时这类，每项都记成没做成。返回每项的结果（同 _admin_do）。"""
    if not ops:
        return []
    if win_is_admin():
        return _admin_do(ops, workdir)
    job, res = os.path.join(workdir, ADMIN_JOB), os.path.join(workdir, ADMIN_RESULT)
    write_json_atomic(job, {"ops": ops}, private=True)
    with contextlib.suppress(OSError):
        os.unlink(res)
    try:
        code = _run_elevated([sys.executable, os.path.abspath(__file__), "env", "admin-job", job], ADMIN_TIMEOUT)
        if code is None:
            out = ["没给管理员权限（Windows 弹窗里点了“否”）"] * len(ops)
        else:
            got = (_read_json_quiet(res) or {}).get("results")
            out = got if isinstance(got, list) and len(got) == len(ops) else [f"管理员那一步没做完（退出码 {code}）"] * len(ops)
    except CamError as e:
        out = [str(e)] * len(ops)
    except (OSError, ImportError, AttributeError, ValueError):
        out = ["没能用管理员权限启动"] * len(ops)
    finally:
        for p in (job, res):  # 撤销时 job 里有原值，用完就删
            with contextlib.suppress(OSError):
                os.unlink(p)
    return out


def cmd_env_admin_job(path):
    """cam env admin-job：admin_ops_run 弹 UAC 起的管理员进程。做 admin-job.json 里的事，结果写到旁边的 admin-result.json。"""
    job = os.path.abspath(path)
    if os.path.basename(job) != ADMIN_JOB:
        return 2
    try:
        ops = (read_json(job, {}) or {}).get("ops") or []
    except CamError:
        return 2
    write_json_atomic(os.path.join(os.path.dirname(job), ADMIN_RESULT), {"results": _admin_do(ops, os.path.dirname(job))}, private=True)
    return 0


ENV_FIX_SLOW = ("npm_uninstall", "update", "cache")  # 有 claude 在跑时先不做的（文件正被占用、会话会出错）


def read_text_file(path):
    """读文本配置文件：(文本, (BOM, 编码))。认 UTF-8（带不带 BOM）和 UTF-16（Windows PowerShell 5.1 的 Out-File 默认写这个）；
    UTF-8 里的坏字节原样保留（surrogateescape），写回去一个字节不差。读不了返回 (None, None)。"""
    try:
        raw = read_bytes(path)
    except CamError:
        return None, None
    if raw is None:
        return None, None
    for bom, codec in ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
        if raw.startswith(bom):
            body = raw[len(bom):]
            break
    else:
        bom, codec, body = b"", "utf-8", raw
    try:
        return body.decode(codec, errors="surrogateescape" if codec == "utf-8" else "strict"), (bom, codec)
    except UnicodeDecodeError:
        return None, None


def write_bytes_atomic(path, data):
    """先写同目录的临时文件再换过去（写到一半断电也不会留下半个文件），权限照原来的。链接写到它指向的文件。"""
    real = os.path.realpath(path)
    try:
        st = os.stat(real)
        mode = st.st_mode & 0o7777
    except OSError:
        st, mode = None, None
    if st is not None and st.st_nlink > 1:  # 硬链接（dotfiles 工具常这么管）：换成新文件会断开链接，只能原地写
        with open(real, "r+b") as f:
            f.write(data)
            f.truncate()
            f.flush()
            os.fsync(f.fileno())
        return
    fd, tmp = tempfile.mkstemp(prefix=".tmp-cam-", dir=os.path.dirname(real))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None and not IS_WIN:
            os.chmod(tmp, mode)
        os.replace(tmp, real)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _encode_text(text, fmt):
    bom, codec = fmt
    return bom + text.encode(codec, errors="surrogateescape" if codec == "utf-8" else "strict")


def write_text_file(path, text, fmt):
    """按 read_text_file 读出来的格式写回去：同样的 BOM 和编码。"""
    write_bytes_atomic(path, _encode_text(text, fmt))


def _json_obj(raw, path):
    """JSON 文件的内容（字节）解析成对象；空的当 {}，不是对象的也当 {}。"""
    try:
        obj = json.loads(raw) if raw and raw.strip() else {}
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise CamError(f"文件损坏，无法解析：{path}（{e}）")
    return obj if isinstance(obj, dict) else {}


def _json_bytes(obj):
    """和 write_json_atomic 写出来的一样。"""
    return json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")


def _write_private(path, data):
    with open(path, "wb") as f:
        f.write(data or b"")
    if not IS_WIN:
        os.chmod(path, 0o600)


def _sha(data):
    return hashlib.sha256(data or b"").hexdigest()


ENV_FIX_KEEP = 10  # 一键清理的备份留最近几次（里面有整份配置文件，可能带着别的密钥，不一直攒着）


def env_fix_apply(store, plan, force=False, optional=False, only=None, prog=None):
    """按 env_fix_plan 的结果改，同一时间只让一个清理在跑。only="defaults"：不清理，只把“Claude Code 默认开着的”里能关的几项关掉。

    改之前把要动的文件原样存进 cam 的 env-backups/时间-fix/（只有自己能读），清单 manifest.json 每做完一步就写一次
    （中途断电、被结束也撤销得了）：文件记改完后的指纹和改了哪几处（去掉的键和原值、加了标记的行），环境变量记原值；
    撤销时文件没再动过就整份放回，动过就只把改的那几处改回来（不盖掉之后的改动）。卸载、升级、清缓存记一笔，改不回去时说怎么重新装。
    有 claude 在跑（或者查不出来）时卸载、升级、清缓存先不做（force 照做）。
    返回 {"done", "failed": [{"text", "error"}], "skipped", "backup", "next"}。"""
    lock = FileLock(os.path.join(store.root, "env-fix.lock"), timeout=0)
    if not lock.try_acquire():
        raise CamError("另一个一键清理正在进行，等它做完再试")
    try:
        with sizes_paused():  # 后台正在量大小的先停：清缓存要删配置目录里的东西（Windows 上有人列着目录就删不掉）
            return _env_fix_apply(store, plan, force, optional, only, prog or NO_PROGRESS)
    finally:
        lock.release()


def _env_fix_apply(store, plan, force, optional, only=None, prog=None):
    prog = prog or NO_PROGRESS
    prog.start("files")
    # 目录名带到微秒：一秒里清理两次也各是各的备份（同名的话后一次会盖掉前一次的清单，前一次就撤销不了了）
    bdir = os.path.join(store.root, "env-backups", dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-fix")
    os.makedirs(bdir)
    if not IS_WIN:
        os.chmod(bdir, 0o700)
    manifest = {"at": now_iso(), "items": []}
    done, failed, skipped = [], [], []
    busy = (plan.get("running") is None or plan.get("running")) and not force
    stamp = dt.date.today().isoformat()
    mark = ENV_FIX_MARK.format(date=stamp)

    def save():
        write_json_atomic(os.path.join(bdir, "manifest.json"), manifest, private=True)

    def backup_file(real):
        saved = f"file-{len(manifest['items'])}"
        data = read_bytes(real)
        with open(os.path.join(bdir, saved), "wb") as f:
            f.write(data or b"")
        if not IS_WIN:
            os.chmod(os.path.join(bdir, saved), 0o600)
        item = {"type": "file", "path": real, "saved": saved, "before": _sha(data)}
        if data is None:
            item["absent"] = True  # 改之前没有这个文件：撤销时删掉，不留一个空文件
        manifest["items"].append(item)
        save()
        return item

    todo = [f for f in plan.get("defaults") or [] if f["fix"]] if only == "defaults" else \
        plan["fix"] + (plan.get("optional") or [] if optional else [])
    said = lambda f: f.get("done") or f["text"]  # noqa: E731  做完之后说的那句
    by_file = {}
    for f in todo:
        if f["fix"]["type"] in ("json_key", "json_set", "comment"):
            real = os.path.realpath(f["fix"]["path"])
            by_file.setdefault((f["fix"]["type"], real), []).append(f)
    admin_ops, admin_items = [], []  # 要管理员权限的几项：攒到最后一起做，只弹一次确认。[(清单里那一项, 这几条发现)]
    for (t, real), fs in by_file.items():
        admin = any(f["fix"].get("admin") for f in fs)
        try:
            item = backup_file(real)
            if t == "json_key":
                removed = []

                def mutate(obj, fs=fs, removed=removed):
                    removed.clear()
                    for f in fs:
                        k = f["fix"]["key"]
                        box = obj.get("env") if f["fix"]["env"] else obj
                        if isinstance(box, dict) and k in box:
                            removed.append({"env": f["fix"]["env"], "key": k, "value": box.pop(k)})
                    if isinstance(obj.get("env"), dict) and not obj["env"] and any(r["env"] for r in removed):
                        obj.pop("env")
                    return lambda now: all(k not in ((now.get("env") or {}) if e else now) for e, k in
                                           ((f["fix"]["env"], f["fix"]["key"]) for f in fs))
                if admin:  # 要管理员权限的文件：这里只算好改完的内容，最后由管理员那一步换上去
                    obj = _json_obj(read_bytes(real), real)
                    mutate(obj)
                    new = _json_bytes(obj)
                else:
                    update_json_file(real, mutate)
                item["changes"] = {"kind": "json", "removed": removed}
            elif t == "json_set":  # 往里写一项（原来有值就记下原值）；撤销时只在还是这个值的时候改回去
                was = []

                def mutate(obj, fs=fs, was=was):
                    was.clear()
                    for f in fs:
                        fx = f["fix"]
                        box = obj.setdefault("env", {}) if fx["env"] else obj
                        if not isinstance(box, dict):
                            raise CamError("里面的 env 不是一组键值，没改")
                        was.append(dict({"env": fx["env"], "key": fx["key"], "value": fx["value"]},
                                        **({"old": box[fx["key"]]} if fx["key"] in box else {})))
                        box[fx["key"]] = fx["value"]
                    return lambda now: all(isinstance(b, dict) and b.get(w["key"]) == w["value"] for w, b in
                                           ((w, now.get("env") if w["env"] else now) for w in was))
                update_json_file(real, mutate)
                item["changes"] = {"kind": "json", "removed": [], "set": was}
            else:
                text, fmt = read_text_file(real)
                if text is None:
                    raise CamError("读不了这个文件（编码认不出来或者没有权限）")
                lines = text.splitlines(keepends=True)
                ok = {(n, k) for n, k, _, simple in shell_env_lines(real, SCAN_ENV, text, fs[0]["fix"].get("syntax")) if simple}
                hit, orig = [], []
                for f in fs:
                    n = f["fix"]["line"]
                    if (n, f["fix"]["key"]) not in ok:
                        raise CamError(f"第 {n} 行变了，没改")
                    if n not in hit:
                        orig.append([n, lines[n - 1].rstrip("\r\n")])
                        lines[n - 1] = mark + lines[n - 1]
                        hit.append(n)
                new = _encode_text("".join(lines), fmt)
                if not admin:
                    write_bytes_atomic(real, new)
                item["changes"] = {"kind": "comment", "marker": mark, "lines": hit, "orig": orig}
            if admin:
                item["admin"], item["new"] = True, f"new-{len(manifest['items'])}"
                _write_private(os.path.join(bdir, item["new"]), new)
                save()
                admin_ops.append({"op": "write", "path": real, "src": os.path.join(bdir, item["new"]), "expect": item["before"]})
                admin_items.append((item, fs))
                continue
            item["after"] = _sha(read_bytes(real))
            save()
            done += [said(f) for f in fs]
        except (OSError, CamError, UnicodeError) as e:
            failed += [{"text": f["text"], "error": str(e) or type(e).__name__} for f in fs]
    for f in todo:
        t, fx = f["fix"]["type"], f["fix"]
        if t in ("json_key", "json_set", "comment"):
            continue
        if busy and t in ENV_FIX_SLOW:
            skipped.append(f["text"])
            continue
        slow = f"slow-{t}" if t in ENV_FIX_SLOW else None
        if slow:  # 卸载、升级、清缓存：可能要很久，进度卡上单独一步
            prog.add(slow, SLOW_STEP_LABELS[t], rank=1)
            prog.start(slow)
        n_failed = len(failed)
        try:
            if t == "win_env" and fx.get("system"):  # 系统环境变量：先记下原值，删要管理员权限，攒到最后
                import winreg  # noqa: PLC0415
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WIN_SYSTEM_ENV) as key:
                    value, kind = winreg.QueryValueEx(key, fx["key"])
                it = {"type": "win_env", "key": fx["key"], "value": value, "kind": kind, "system": True}
                manifest["items"].append(it)
                save()
                admin_ops.append({"op": "reg_del", "key": fx["key"]})
                admin_items.append((it, [f]))
                continue
            if t == "win_env":
                import winreg  # noqa: PLC0415
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WIN_USER_ENV, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                    value, kind = winreg.QueryValueEx(key, fx["key"])
                    manifest["items"].append({"type": "win_env", "key": fx["key"], "value": value, "kind": kind})
                    save()  # 先记下原值再删：删了之后进程没了，值也不会丢
                    winreg.DeleteValue(key, fx["key"])
            elif t == "launchctl":
                r = subprocess.run(["launchctl", "getenv", fx["key"]], capture_output=True, text=True, timeout=5)
                if r.returncode != 0:
                    raise CamError(f"读不到 {fx['key']} 原来的值，没改（launchctl 退出码 {r.returncode}）")
                if r.stdout.strip():
                    manifest["items"].append({"type": "launchctl", "key": fx["key"], "value": r.stdout.strip()})
                    save()
                r = subprocess.run(["launchctl", "unsetenv", fx["key"]], timeout=10, capture_output=True)
                if r.returncode != 0:
                    raise CamError(f"launchctl unsetenv 失败（退出码 {r.returncode}）")
            elif t == "npm_uninstall":
                versions_forget()
                for one in fx["items"]:
                    r = subprocess.run([one["npm"], "uninstall", "-g", "--prefix", one["prefix"], "@anthropic-ai/claude-code"],
                                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
                                       stdin=subprocess.DEVNULL, **NO_WINDOW)
                    if r.returncode != 0:
                        raise CamError(f"{short_path(one['path'])}：" + (last_line_of(r.stderr, r.stdout) or f"npm 退出码 {r.returncode}"))
                    manifest["items"].append({"type": "note", "text": f"卸载了 {short_path(one['path'])}：要的话重新装，"
                                              f"npm install -g --prefix \"{one['prefix']}\" @anthropic-ai/claude-code"})
                    save()
                    if os.path.lexists(one["path"]):
                        raise CamError(f"npm 说卸好了，但 {short_path(one['path'])} 还在")
                    if one.get("keep") and (not os.path.exists(one["keep"]) or not claude_version(one["keep"])):
                        raise CamError(f"要留下的 {short_path(one['keep'])} 运行不了了：运行 cam env install 重新装一份")
            elif t == "update":
                versions_forget()
                r = subprocess.run([fx["exe"], "update"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=600, stdin=subprocess.DEVNULL, **NO_WINDOW)
                if r.returncode != 0:
                    raise CamError(last_line_of(r.stderr, r.stdout) or f"claude update 退出码 {r.returncode}")
                manifest["items"].append({"type": "note", "text": "升级了 Claude Code（升级改不回去，一般也不用）"})
            elif t == "cache":
                for p in fx["paths"]:
                    if os.path.lexists(p):
                        remove_path(p)
                manifest["items"].append({"type": "note", "text": "清了缓存（会自己重新生成）"})
            save()
            done.append(f["text"])
        except ImportError:
            failed.append({"text": f["text"], "error": "这台电脑不是 Windows"})
        except subprocess.TimeoutExpired:
            failed.append({"text": f["text"], "error": "超时了"})
        except (OSError, CamError, subprocess.SubprocessError) as e:
            failed.append({"text": f["text"], "error": str(e) or type(e).__name__})
        if slow:
            prog.finish(slow, len(failed) == n_failed, "没做成")
    prog.finish("files")
    if admin_ops:
        # 要弹 Windows 的管理员确认：面板是后台程序，确认框常常不跳到最前面，页面上明说在等什么（不然看着就是一直转）
        prog.add("admin", f"{ADMIN_STEP}（{len(admin_ops)} 项）", rank=2)
        prog.start("admin")
        if not win_is_admin():
            prog.note("admin", ADMIN_WAIT_NOTE)
        admin_res = admin_ops_run(admin_ops, bdir)
        prog.finish("admin", all(e is None for e in admin_res), next((e for e in admin_res if e), ""))
        for (it, fs), err in zip(admin_items, admin_res):
            new = os.path.join(bdir, it.pop("new")) if it.get("new") else None
            if err is None:
                if new:  # 换上去的就是准备好的那份
                    it["after"] = _sha(read_bytes(new))
                done += [f["text"] for f in fs]
            else:  # 没做成：原样没动，没有要撤销的
                manifest["items"].remove(it)
                if it.get("saved"):
                    with contextlib.suppress(OSError):
                        os.unlink(os.path.join(bdir, it["saved"]))
                failed += [{"text": f["text"], "error": err} for f in fs]
            if new:
                with contextlib.suppress(OSError):
                    os.unlink(new)
        save()
    if any(i["type"] == "win_env" for i in manifest["items"]):
        _broadcast_env_change()
    if not manifest["items"]:
        shutil.rmtree(bdir, ignore_errors=True)
    prune_env_fix_backups(store)
    nxt = []
    if only != "defaults" and [k for k in plan.get("live") or [] if os.environ.get(k)] and done:
        nxt.append("这个终端里还带着旧的设置：新开一个终端再用 claude")
    if plan.get("running") is None or plan.get("running"):
        nxt.append("正在跑的 claude 要退出重开才用新设置" + ("；卸载、升级、清缓存等它们都退出后再运行一次 cam env fix" if skipped else ""))
    return {"done": done, "failed": failed, "skipped": skipped, "backup": bdir if manifest["items"] else None, "next": nxt}


def prune_env_fix_backups(store):
    """一键清理的备份留最近 ENV_FIX_KEEP 次；再早的只删撤销完了的、或者没有能撤销的东西的（只记了卸载、升级、清缓存）。
    还没撤销的文件、环境变量备份一直留着，不然以后想改回去就没得改了。"""
    for d, m in env_fix_backups(store)[ENV_FIX_KEEP:]:
        if m.get("undone_at") or all(i.get("type") == "note" or i.get("undone") for i in m.get("items") or []):
            shutil.rmtree(d, ignore_errors=True)


def last_line_of(*texts):
    for t in texts:
        rows = [r.strip() for r in (t or "").splitlines() if r.strip()]
        if rows:
            return rows[-1][:240]
    return ""


def env_fix_backups(store):
    """一键清理留下的备份，新的在前：[(目录, 清单)]。"""
    root = os.path.join(store.root, "env-backups")
    out = []
    try:
        names = sorted((n for n in os.listdir(root) if n.endswith("-fix")), reverse=True)
    except OSError:
        return out
    for n in names:
        try:
            m = read_json(os.path.join(root, n, "manifest.json"))
        except CamError:
            continue
        if isinstance(m, dict):
            out.append((os.path.join(root, n), m))
    return out


def env_fix_undo(store, which=None):
    """把最近一次还没撤销完的一键清理改回去（which：指定是哪一次的备份目录，恢复彻底清理时用）。文件：清理后没再动过就整份放回
    （权限照现在的），动过就只把改的那几处改回来（去掉的键放回去、加了标记的行去掉标记），不盖掉之后的改动；环境变量：现在没有才设回原值。
    要管理员权限的几项（系统环境变量、托管设置、共用的 PowerShell 配置）攒到最后一起做，弹一次确认。卸载、升级、清缓存改不回去，照清单说一声。
    每一项撤销完就记下，有失败的下次再撤销时只做剩下的。返回 {"restored", "failed", "notes", "backup"}；没有可撤销的抛 CamError。"""
    lock = FileLock(os.path.join(store.root, "env-fix.lock"), timeout=0)
    if not lock.try_acquire():
        raise CamError("一键清理正在进行，等它做完再撤销")
    try:
        todo = next(((d, m) for d, m in env_fix_backups(store) if not m.get("undone_at") and (not which or _norm(d) == _norm(which))), None)
        if not todo:
            raise CamError("没有可以撤销的一键清理（cam env fix 改过的东西都在 cam 数据目录的 env-backups 里）")
        bdir, m = todo
        restored, failed, notes = [], [], []
        win = False
        admin_ops, admin_items = [], []
        for it in reversed(m.get("items") or []):
            if it.get("undone"):
                continue
            try:
                if it["type"] == "file" and it.get("admin"):
                    data, desc = _undo_file(bdir, it, collect=True)
                    if data is not None:
                        src = os.path.join(bdir, f"undo-{len(admin_ops)}")
                        _write_private(src, data)
                        admin_ops.append({"op": "write", "path": it["path"], "src": src, "expect": _sha(read_bytes(it["path"]))})
                        admin_items.append((it, desc))
                        continue
                    restored.append(desc)
                elif it["type"] == "file":
                    restored.append(_undo_file(bdir, it))
                elif it["type"] == "win_env" and it.get("system"):
                    if it["key"].upper() in win_env_values(True):
                        notes.append(f"系统环境变量 {it['key']} 现在又有值了，没动它")
                    else:
                        admin_ops.append({"op": "reg_set", "key": it["key"], "value": it["value"], "kind": it["kind"]})
                        admin_items.append((it, f"系统环境变量 {it['key']}"))
                        continue
                elif it["type"] == "win_env":
                    if it["key"].upper() in win_env_values():
                        notes.append(f"用户环境变量 {it['key']} 现在又有值了，没动它")
                    else:
                        _win_env_set(it["key"], it["value"], it["kind"])
                        win = True
                        restored.append(f"用户环境变量 {it['key']}")
                elif it["type"] == "launchctl":
                    r = subprocess.run(["launchctl", "setenv", it["key"], it["value"]], timeout=10, capture_output=True)
                    if r.returncode != 0:  # 报错里不能带命令行：里面有原值
                        raise CamError(f"launchctl setenv 失败（退出码 {r.returncode}）")
                    restored.append(f"launchctl 的 {it['key']}")
                elif it["type"] == "note":
                    notes.append(it["text"])
                it["undone"] = True
            except subprocess.TimeoutExpired:
                failed.append({"text": it.get("key") or it["type"], "error": "超时了"})
            except (OSError, KeyError, CamError, UnicodeError, ImportError) as e:
                failed.append({"text": short_path(it.get("path") or "") or it.get("key") or it["type"], "error": str(e) or type(e).__name__})
            write_json_atomic(os.path.join(bdir, "manifest.json"), m, private=True)
        if admin_ops:
            for (it, desc), err in zip(admin_items, admin_ops_run(admin_ops, bdir)):
                if err is None:
                    it["undone"] = True
                    restored.append(desc)
                    win = win or it["type"] == "win_env"
                else:
                    failed.append({"text": desc, "error": err})
            for op in admin_ops:
                if op["op"] == "write":
                    with contextlib.suppress(OSError):
                        os.unlink(op["src"])
            write_json_atomic(os.path.join(bdir, "manifest.json"), m, private=True)
        if win:
            _broadcast_env_change()
        if all(i.get("undone") for i in m.get("items") or []):
            m["undone_at"] = now_iso()
            write_json_atomic(os.path.join(bdir, "manifest.json"), m, private=True)
        return {"restored": restored, "failed": failed, "notes": notes, "backup": bdir}
    finally:
        lock.release()


def _undo_file(bdir, it, collect=False):
    """撤销一个文件的改动，返回说明。collect：不自己写（文件要管理员权限才能改），返回 (要换上的内容或 None, 说明)。"""
    path, saved = it["path"], os.path.join(bdir, it["saved"])
    cur = read_bytes(path)
    ch = it.get("changes") or {}

    def put(data, desc):
        if collect:
            return data, desc
        if data is not None:
            write_bytes_atomic(path, data)
        return desc
    if not it.get("after"):  # 那次这个文件没改成（中途出错）：没东西要撤销，也不能拿旧备份盖掉现在的内容
        return put(None, f"{short_path(path)}（那次没改成，不用撤销）")
    if cur is None or _sha(cur) == it["after"]:
        if it.get("absent") and not collect:  # 改之前没有这个文件：删掉它，不留一个空文件
            if cur is not None:
                os.unlink(path)
            return short_path(path)
        with open(saved, "rb") as f:
            return put(f.read(), short_path(path))
    if ch.get("kind") == "json":
        desc = f"{short_path(path)}（文件" + ("之后又改过：只把 cam 写进去的几项改回去" if ch.get("set") else "清理后又改过：只把去掉的几项放回去") + "，你后来的改动留着）"

        def mutate(obj):
            for r in ch.get("removed") or []:
                box = obj.setdefault("env", {}) if r["env"] else obj
                if isinstance(box, dict) and r["key"] not in box:
                    box[r["key"]] = r["value"]
            for w in ch.get("set") or []:  # cam 写进去的：还是那个值才动（之后被人改成别的了就留着）
                box = obj.get("env") if w["env"] else obj
                if not isinstance(box, dict) or w["key"] not in box or box[w["key"]] != w["value"]:
                    continue
                if "old" in w:
                    box[w["key"]] = w["old"]
                else:
                    box.pop(w["key"])
                    if w["env"] and not box:
                        obj.pop("env")
        if collect:
            obj = _json_obj(cur, path)
            mutate(obj)
            return put(_json_bytes(obj), desc)
        update_json_file(path, mutate)
        return desc
    if ch.get("kind") == "comment":
        text, fmt = read_text_file(path)
        if text is None:
            raise CamError("读不了这个文件")
        lines = text.splitlines(keepends=True)
        marker, new = ch.get("marker") or "", list(lines)
        for n, orig in ch.get("orig") or []:  # 这次加了标记的每一行原文：先看原来那一行，挪了位置就按内容找
            want = marker + orig
            idx = n - 1 if 0 < n <= len(new) and new[n - 1].rstrip("\r\n") == want else \
                next((i for i, ln in enumerate(new) if ln.rstrip("\r\n") == want), None)
            if idx is not None:
                new[idx] = new[idx][len(marker):]
        return put(_encode_text("".join(new), fmt) if new != lines else None,
                   f"{short_path(path)}（文件清理后又改过：只去掉 cam 加的注释标记，你后来的改动留着）")
    with open(saved, "rb") as f:
        return put(f.read(), short_path(path))


def path_size(p, stop=None):
    """p 占多少字节：文件就是它自己，目录是里面所有文件加起来（链接不跟过去）。
    用 scandir 而不是 walk + lstat：Windows 上列目录时就带着每个文件的大小，不用再逐个文件问一次系统，
    几万个文件的会话记录、整份配置的备份量起来快很多（面板上点“一键清理”就卡在这）。
    stop 给了（无参函数）就边量边问：它说停就马上放开手里的目录，返回 None（后台量大小时有人要搬、要删这个目录）。"""
    if not os.path.isdir(p) or os.path.islink(p):
        try:
            return os.lstat(p).st_size
        except OSError:
            return 0
    total, stack, seen = 0, [p], 0
    while stack:
        if stop and stop():
            return None
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    seen += 1
                    if stop and seen % 256 == 0 and stop():
                        return None
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


SIZE_TTL = 120   # 面板上显示的大小记多久（秒）：会话记录一直在长，差一点不要紧
SIZE_WAIT = 2.5  # 面板问大小时最多让它等几秒：没量完先回“还在量”，后台接着量，量完记下，下次问直接给
SIZE_STOP_WAIT = 5  # 要搬、要删目录之前，最多等正在量的几秒让它们停下
_SIZES, _SIZING, _SIZES_LOCK, _SIZES_GEN, _SIZES_HOLD = {}, {}, threading.Lock(), [0], [0]


def sizes_soon(items, wait=SIZE_WAIT, ttl=SIZE_TTL):
    """几个路径各占多少字节，给面板用：一共最多等 wait 秒，到时还没量完的那个是 None（后台线程接着量，量完记着）。
    items 是 [(路径, 记号)]：记号是 None 的按时间认新旧（ttl 秒内量过的直接用）；给了记号的只要记号没变就一直用
    （彻底清理留下的备份：内容不会再变，不用每次重量）。几个路径同时量。
    有人正在搬、删这些目录时（sizes_paused）不开始量，没量过的直接是 None。"""
    now, end = time.monotonic(), time.monotonic() + max(0, wait)
    threads = []
    with _SIZES_LOCK:
        gen = _SIZES_GEN[0]
        for path, stamp in items:
            key = os.path.normcase(os.path.abspath(path))
            got = _SIZES.get(key)
            fresh = got is not None and (got["stamp"] == stamp if stamp is not None else got["stamp"] is None and now - got["t"] < ttl)
            th = None if fresh else _SIZING.get(key)
            if not fresh and (th is None or not th.is_alive()) and not _SIZES_HOLD[0]:
                def work(path=path, key=key, stamp=stamp, gen=gen):
                    try:
                        n = path_size(path, stop=lambda: gen != _SIZES_GEN[0])
                    except Exception:  # noqa: BLE001  量不出来：不记，下次问再量
                        n = None
                    with _SIZES_LOCK:
                        if gen != _SIZES_GEN[0]:  # 量的时候目录被清理 / 恢复过（sizes_forget）：这个数不作数了
                            return
                        if n is not None:
                            _SIZES[key] = {"bytes": n, "t": time.monotonic(), "stamp": stamp}
                        if _SIZING.get(key) is threading.current_thread():
                            del _SIZING[key]
                th = _SIZING[key] = threading.Thread(target=work, daemon=True)
                th.start()
            threads.append((key, stamp, th, fresh))
    out = []
    for key, stamp, th, fresh in threads:
        if th is not None:
            th.join(max(0, end - time.monotonic()))
        with _SIZES_LOCK:
            got = _SIZES.get(key)
        ok = got is not None and got["stamp"] == stamp and (fresh or got["t"] >= now)  # 本来就新的，或者刚量出来的
        out.append(got["bytes"] if ok else None)
    return out


def sizes_forget(wait=0):
    """量过的大小都作废（清理、删备份、恢复之后目录变了）；正在量的让它们停，wait 秒内等它们放开手里的目录。"""
    with _SIZES_LOCK:
        _SIZES_GEN[0] += 1
        _SIZES.clear()
        running = list(_SIZING.values())
        _SIZING.clear()
    end = time.monotonic() + max(0, wait)
    for th in running:
        if th is not threading.current_thread():
            th.join(max(0, end - time.monotonic()))


@contextlib.contextmanager
def sizes_paused(wait=SIZE_STOP_WAIT):
    """要搬、要删目录的时候包在外面：先让正在量大小的停下、放开目录，这段时间里也不再开始量；出来时量过的都作废。
    Windows 上只要有人正列着一个目录，它和它上面的目录就改不了名、删不掉：不停下来的话，彻底清理会以为“有程序开着里面的文件”，
    改成整个复制（几个 GB 要几分钟），或者干脆删不掉。"""
    with _SIZES_LOCK:
        _SIZES_HOLD[0] += 1
    try:
        sizes_forget(wait)
        yield
    finally:
        with _SIZES_LOCK:
            _SIZES_HOLD[0] -= 1
        sizes_forget()


def _sizes_paused(fn):
    """装饰器：这个函数做的时候量大小先停（见 sizes_paused）。"""
    def run(*args, **kwargs):
        with sizes_paused():
            return fn(*args, **kwargs)
    run.__name__, run.__doc__ = fn.__name__, fn.__doc__
    return run


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def remove_path(p):
    if os.path.isdir(p) and not os.path.islink(p):
        shutil.rmtree(p)
    else:
        os.unlink(p)


def keychain_delete(service=KEYCHAIN_SERVICE):
    try:
        r = subprocess.run(["security", "delete-generic-password", "-s", service, "-a", getpass.getuser()],
                           capture_output=True, timeout=15)
        if r.returncode != 0:  # 和 keychain_read 一样，account 不是用户名时只按 service 删
            subprocess.run(["security", "delete-generic-password", "-s", service],
                           capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        raise CamError("删除钥匙串里的 Claude Code 登录超时（可能在等授权弹窗）。重新运行，弹窗时点“始终允许”")
    except OSError as e:
        raise CamError(f"无法调用 security：{e}")


def native_install_cmd():
    """官方原生安装器的命令：(命令, 显示给人看的那一行)。不依赖 Node.js。"""
    if IS_WIN:
        shown = f"irm {NATIVE_INSTALL_PS1} | iex"
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", shown], shown
    if not shutil.which("curl"):
        raise CamError("没找到 curl，请先安装 curl，或加 --npm 用 npm 安装")
    shown = f"curl -fsSL {NATIVE_INSTALL_SH} | bash"
    return ["bash", "-c", shown], shown


NATIVE_GONE = "原生，程序已经不在了"


def native_installer_dirs():
    """官方安装器在程序之外留下的两个小文件夹：放版本锁的 ~/.local/state/claude、下载新版本时用的 ~/.cache/claude
    （Windows 上同样在用户目录下面）。官方的卸载说明只提了 ~/.local/bin/claude 和 ~/.local/share/claude，这两个卸了程序就没用了。
    只认空的、或者里面只有 locks / staging 的：放了别的东西的不像是安装器留下的，不替人删。
    返回 (能删的, 里面有别的东西所以不动的)，都是现在有的路径。"""
    ok, other = [], []
    for parts, known in (((".local", "state", "claude"), {"locks"}), ((".cache", "claude"), {"staging"})):
        p = os.path.join(home(), *parts)
        if os.path.islink(p) or not os.path.isdir(p):
            continue
        try:
            names = set(os.listdir(p))
        except OSError:
            continue
        (ok if names <= known else other).append(p)
    return ok, other


CC_PACKAGE = "@anthropic-ai/claude-code"
PKG_MANAGER_CMDS = {"pnpm": ["remove", "-g", CC_PACKAGE], "yarn": ["global", "remove", CC_PACKAGE], "bun": ["remove", "-g", CC_PACKAGE]}
WINGET_ID = "Anthropic.ClaudeCode"
URL_HANDLER_APP, URL_HANDLER_DESKTOP = "Claude Code URL Handler.app", "claude-code-url-handler.desktop"


def pkg_manager_of(real):
    """这份 claude 是不是 pnpm / yarn / bun 全局装的官方包：返回 "pnpm" / "yarn" / "bun"，不是返回 None。按它放在哪认：
    yarn：~/.yarn/bin/claude 是链接，指到 …/yarn/global/node_modules/@anthropic-ai/claude-code/ 里；
    bun：~/.bun/bin/claude 是链接，指到 …/.bun/install/global/node_modules/@anthropic-ai/claude-code/ 里；
    pnpm：<PNPM_HOME>/bin/claude（老版本直接在 <PNPM_HOME> 下）是个启动脚本，里面写着
    …/pnpm/global/…/node_modules/@anthropic-ai/claude-code/…；Windows 上 yarn 的也是启动脚本（claude.cmd）。"""
    low = real.replace("\\", "/").lower()
    pkg = "node_modules/" + CC_PACKAGE

    def which(text):
        if "/yarn/" in text and "/global/node_modules/" in text:
            return "yarn"
        if "/.bun/" in text and "/install/global/node_modules/" in text:
            return "bun"
        return "pnpm" if "/pnpm/global/" in text else None
    if pkg in low:
        return which(low)
    if low.endswith(".exe"):
        return None
    try:
        with open(real, "rb") as f:
            text = f.read(65536).decode("utf-8", "replace").replace("\\", "/").lower()
    except OSError:
        return None
    return which(text) if pkg in text else None


def url_handler_paths():
    """Claude Code 给 claude-cli:// 链接登记的处理程序，现在有的：Linux 是 ~/.local/share/applications 里的一个 .desktop 文件，
    macOS 是 ~/Applications 里的一个小程序；Windows 上登记在注册表里（见 win_claude_registry）。Claude Code 每次启动会自己再登记。"""
    h = home()
    if IS_MAC:
        return _existing([os.path.join(h, "Applications", URL_HANDLER_APP)])
    if IS_WIN:
        return []
    return _existing([os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(h, ".local", "share"), "applications", URL_HANDLER_DESKTOP)])


def uninstall_extras():
    """本机一份 Claude Code 都不剩时顺手删掉的（它自己登记的，程序没了就是空指的；重装后它会自己再登记）：
    {"paths": [链接处理程序], "registry": [Windows 注册表里它登记的，见 win_claude_registry]}。"""
    return {"paths": url_handler_paths(), "registry": win_claude_registry("code")}


def uninstall_extras_text(extras):
    """上面那些，一条一句（给命令行和面板的确认框用）。"""
    return [f"{short_path(x)}（claude-cli:// 链接的处理程序）" for x in extras["paths"]] + [f"注册表 {it['key']}（{it['what']}）" for it in extras["registry"]]


def uninstall_targets():
    """本机每一份 Claude Code 怎么卸：[{"path", "kind", "how", "cmd"（要跑的命令）或 "remove"（要删的路径），"auto"}]。
    官方原生的删程序和 ~/.local/share/claude（官方文档的卸载方法），连安装器留下的两个小文件夹（native_installer_dirs）；
    npm 的用 npm uninstall --prefix 指明是哪一份；pnpm / yarn / bun 全局装的用它们自己的卸载命令（pkg_manager_of）；
    Homebrew 的 brew uninstall（装的是 claude-code 还是 claude-code@latest 按路径认）；Windows 上 winget 装的用 winget uninstall；
    第三方包装和看不出怎么装的不替人卸（auto=False），说怎么办。配置（~/.claude）都不动。
    程序已经不在了（手动删过、卸到一半）、安装器的文件夹还留着的，单独算一份。"""
    out = []
    share = os.path.join(home(), ".local", "share", "claude")
    native_bin = os.path.join(home(), ".local", "bin", "claude.exe" if IS_WIN else "claude")
    side, native = native_installer_dirs()[0], False
    for p, real, kind in claude_installs():
        t = {"path": p, "kind": kind, "auto": False}
        low = real.replace("\\", "/").lower()
        pm = pkg_manager_of(real) if kind != "原生" else None
        if pm:
            tool = shutil.which(pm)
            t["kind"] = f"{pm} 装的"
            if tool:
                t.update(cmd=[tool, *PKG_MANAGER_CMDS[pm]], auto=True, how=f"{pm} {' '.join(PKG_MANAGER_CMDS[pm])}")
            else:
                t["how"] = (f"是 {pm} 全局装的，但现在找不到 {pm} 命令，cam 没法替你卸：装回 {pm} 后运行 "
                            f"{pm} {' '.join(PKG_MANAGER_CMDS[pm])}，或者确认不用了手动删掉 {short_path(p)}")
        elif IS_WIN and "/winget/packages/" + WINGET_ID.lower() in low:
            t["kind"] = "winget 装的"
            if shutil.which("winget"):
                args = ["uninstall", "--id", WINGET_ID, "--exact", "--silent", "--disable-interactivity"]
                t.update(cmd=[shutil.which("winget"), *args], auto=True, how="winget " + " ".join(args))
        elif kind == "原生":
            native = True
            rm = [x for x in (p if (os.path.islink(p) or os.path.normcase(p) == os.path.normcase(native_bin)) else None,
                              share if os.path.isdir(share) else None) if x]
            if rm:
                rm += side
                t.update(remove=rm, auto=True, how="删掉 " + "、".join(short_path(x) for x in rm))
        elif kind == "npm":
            n = npm_next_to(p)
            if n:
                t.update(cmd=[n[0], "uninstall", "-g", "--prefix", n[1], "@anthropic-ai/claude-code"], auto=True,
                         how=f"npm uninstall -g --prefix {short_path(n[1])} @anthropic-ai/claude-code")
        elif kind == "Homebrew" and shutil.which("brew"):
            cask = "claude-code@latest" if "/claude-code@latest/" in low else "claude-code"
            t.update(cmd=[shutil.which("brew"), "uninstall", "--cask", cask], auto=True, how=f"brew uninstall --cask {cask}")
        if not t["auto"] and "how" not in t:
            t["how"] = ("不是官方装的（或者看不出怎么装的），cam 不替你卸：确认它是什么之后手动删掉 " + short_path(p))
        out.append(t)
    if not native and not os.path.lexists(native_bin):
        rm = ([share] if os.path.isdir(share) else []) + side
        if rm:
            out.append({"path": rm[0], "kind": NATIVE_GONE, "auto": True, "remove": rm,
                        "how": "删掉官方安装器留下的 " + "、".join(short_path(x) for x in rm)})
    return out


def env_uninstall(force=False):
    """卸载本机能自动卸的每一份 Claude Code（见 uninstall_targets），配置不动。有 claude 在运行（或者看不出来）时拒绝（force 照做）。
    返回 {"done": [说明], "failed": [{"path", "error"}], "manual": [说明], "left": 卸完还剩的 claude 路径}。"""
    procs = running_claude_processes()
    if claude_may_be_running(procs) and not force:
        raise CamError(running_block(procs) + "：先退出所有 claude 再卸载，不然文件正被占用、会卸不干净")
    versions_forget()
    done, failed, manual = [], [], []
    for t in uninstall_targets():
        if not t["auto"]:
            manual.append(t["how"])
            continue
        try:
            if t.get("cmd"):
                r = subprocess.run(t["cmd"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
                                   stdin=subprocess.DEVNULL, **NO_WINDOW)
                if r.returncode != 0:
                    raise CamError(last_line_of(r.stderr, r.stdout) or f"退出码 {r.returncode}")
            for x in t.get("remove") or []:
                if os.path.lexists(x):
                    remove_path(x)
            if os.path.lexists(t["path"]) and t["kind"] != "Homebrew":
                raise CamError(f"跑完了，但 {short_path(t['path'])} 还在")
            done.append(f"{short_path(t['path'])}（{t['kind']}）：{t['how']}")
        except subprocess.TimeoutExpired:
            failed.append({"path": short_path(t["path"]), "error": "超时了"})
        except (OSError, CamError) as e:
            failed.append({"path": short_path(t["path"]), "error": str(e) or type(e).__name__})
    left = [short_path(p) for p, _, _ in claude_installs()]
    if not left:  # 一份都不剩了：它自己登记的链接处理程序、注册表里的几项也没用了
        extras = uninstall_extras()
        for x in extras["paths"]:
            try:
                remove_path(x)
                done.append(f"{short_path(x)}：claude-cli:// 链接的处理程序，程序没了就没用了")
            except OSError as e:
                failed.append({"path": short_path(x), "error": e.strerror or str(e)})
        d2, f2 = win_registry_delete(extras["registry"])
        done += d2
        failed += f2
    return {"done": done, "failed": failed, "manual": manual, "left": left}


def env_native_install(capture=True):
    """用官方原生安装器装一份（不依赖 Node.js）。capture=False 时输出直接打到终端。返回 (成功, 最后一行输出)。"""
    cmd, _ = native_install_cmd()
    versions_forget()
    try:
        if not capture:
            return subprocess.call(cmd) == 0, ""
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
                           stdin=subprocess.DEVNULL, **NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, "安装超过 15 分钟还没完成，网络可能太慢"
    except OSError as e:
        return False, str(e)
    return r.returncode == 0, last_line_of(r.stdout, r.stderr)


def cmd_env_uninstall(store, args):
    """cam env uninstall [--reinstall]：先列出每一份怎么卸，确认后卸；--reinstall 卸完再用官方安装器装一份。配置（~/.claude）不动。"""
    targets = uninstall_targets()
    if not targets:
        print("没找到 Claude Code，不用卸载" + ("；用官方安装器装一份：" if args.reinstall else ""))
        if not args.reinstall:
            return 0
    else:
        print(color("本机的 Claude Code：", "b"))
        for t in targets:
            print(f"  · {short_path(t['path'])}（{t['kind']}）")
            print(color(f"     → {t['how']}", "d" if t["auto"] else "y"))
        for x in uninstall_extras_text(uninstall_extras()):
            print(color(f"  · 卸完一份都不剩的话，顺手删掉 {x}", "d"))
        print(color("配置（~/.claude：会话记录、设置、登录）不动；要连配置一起清，另外运行 cam env clean --purge --apply", "d"))
    if args.reinstall:
        print(f"卸完再运行 Anthropic 官方安装命令（不依赖 Node.js）：{native_install_cmd()[1]}")
    if not args.apply and not confirm("\n继续？"):
        print(color("没有改任何东西。要卸载就加 --apply（或 -y）", "y"))
        return 0
    if targets:
        r = env_uninstall(force=args.force)
        for x in r["done"]:
            print(color("✓ 卸掉了：", "g") + x)
        for x in r["failed"]:
            print(color("✗ ", "r") + f"{x['path']}：{x['error']}")
        for x in r["manual"]:
            print(color("· ", "y") + x)
        if r["failed"]:
            return 1
        if not args.reinstall:
            print(color("看还剩什么和 Claude 有关的：cam env leftovers", "d"))
    if args.reinstall:
        ok, _ = env_native_install(capture=False)
        if not ok:
            raise CamError("安装命令没成功，见上面的输出；网络不好时稍后再运行 cam env install")
        found = claude_installs()
        print(color("✓ ", "g") + (f"已安装：{found[0][0]}（{claude_version(found[0][0]) or '版本未知'}）" if found else "安装命令跑完了，但 PATH 里还没找到 claude：重开终端再看"))
        print("下一步：运行 claude 登录（原来的登录如果还在就不用），然后运行 cam")
    return 0


# --------------------------------------------------------------------------- 残留检查
# 卸载、彻底清理之后，这台电脑上还剩什么和 Claude 有关的。只看，不改任何东西；只给路径和名字，不给任何值（里面可能有密钥）。
# 分三块：cam 能清的（写用哪条命令）、要人自己删的（桌面版、编辑器插件、一键清理不管的变量这些，cam 不动）、没查的。
LEFT_WORD = re.compile(r"claude|anthropic", re.IGNORECASE)
LEFT_NAME = re.compile(r"\b(?:ANTHROPIC|CLAUDE)[A-Z0-9_]*\b")
DESKTOP_KEYCHAIN = "Claude Safe Storage"  # 桌面版（Electron）给登录加密用的钥匙
EDITOR_NAMES = {".vscode": "VS Code", ".vscode-insiders": "VS Code Insiders", ".vscode-server": "VS Code（远程）",
                ".vscode-oss": "VSCodium", ".cursor": "Cursor", ".cursor-server": "Cursor（远程）", ".windsurf": "Windsurf"}
LEFT_NOTES = (
    "浏览器里 claude.ai、claude.com、anthropic.com 的网站数据（登录状态、缓存）：cam 不碰你平时用的浏览器。"
    "Chrome 打开 chrome://settings/content/all、Edge 打开 edge://settings/content/all，搜 claude 和 anthropic 逐个删；"
    "Safari 在 设置 → 隐私 → 管理网站数据",
    "各个项目文件夹里的 .claude/、CLAUDE.md、.mcp.json：写在项目里的设置和说明，跟着项目走，cam 不找也不删",
)


def keychain_has(service):
    """macOS 钥匙串里有没有这个名字的条目：True / False，查不了是 None。只查在不在，不读内容，不会弹授权窗。"""
    if not IS_MAC or os.environ.get("CAM_NO_KEYCHAIN") == "1":
        return False
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", service], capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.returncode == 0


def editor_plugin_leftovers():
    """编辑器里还装着的 Claude Code 插件：[(编辑器, [路径])]。VS Code 这一类（Cursor、Windsurf 等）的在
    ~/.<编辑器>/extensions/anthropic.claude-code-…；JetBrains 的在各产品的插件目录里，名字带 claude。只看在不在。"""
    out, h = [], home()
    try:
        dots = sorted(n for n in os.listdir(h) if n.startswith("."))
    except OSError:
        dots = []
    for n in dots:
        ext = os.path.join(h, n, "extensions")
        try:
            hits = sorted(x for x in os.listdir(ext) if x.lower().startswith("anthropic.claude-code"))
        except OSError:
            continue
        if hits:
            out.append((EDITOR_NAMES.get(n, n.lstrip(".")), [os.path.join(ext, x) for x in hits]))
    if IS_MAC:
        base = os.path.join(h, "Library", "Application Support")
    elif IS_WIN:
        base = os.environ.get("APPDATA") or os.path.join(h, "AppData", "Roaming")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(h, ".local", "share")
    for vendor in ("JetBrains", "Google"):  # Google：Android Studio
        root = os.path.join(base, vendor)
        try:
            products = sorted(os.listdir(root))
        except OSError:
            continue
        for prod in products:
            hits = []
            for d in (os.path.join(root, prod, "plugins"), os.path.join(root, prod)):  # Linux 上插件直接放在产品目录里
                with contextlib.suppress(OSError):
                    hits += [os.path.join(d, x) for x in sorted(os.listdir(d)) if "claude" in x.lower()]
            if hits:
                out.append((f"JetBrains（{prod}）", hits))
    return out


EDITOR_PLUGIN_ID = "anthropic.claude-code"  # Claude Code 插件在 VS Code 这一类编辑器里的名字
# VS Code 这一类编辑器自己的命令行（能用它卸插件）：~ 下面的文件夹名 → (命令名, macOS 上程序包里那个命令的位置)
EDITOR_CLIS = {".vscode": ("code", "Visual Studio Code.app/Contents/Resources/app/bin/code"),
               ".vscode-insiders": ("code-insiders", "Visual Studio Code - Insiders.app/Contents/Resources/app/bin/code-insiders"),
               ".vscode-oss": ("codium", "VSCodium.app/Contents/Resources/app/bin/codium"),
               ".cursor": ("cursor", "Cursor.app/Contents/Resources/app/bin/cursor"),
               ".windsurf": ("windsurf", "Windsurf.app/Contents/Resources/app/bin/windsurf")}
EDITOR_KEYS = {v: k for k, v in EDITOR_NAMES.items()}


def editor_cli(key):
    """这个编辑器自己的命令行在哪（key 是 ~ 下面的文件夹名，比如 .vscode）：先看 PATH，macOS 上再看“应用程序”里的程序包。
    没有（没装“在 PATH 中安装 code 命令”、远程用的那份、不认识的编辑器）返回 None。"""
    names = EDITOR_CLIS.get(key)
    if not names:
        return None
    found = shutil.which(names[0])
    if found:
        return found
    if IS_MAC:
        for apps in ("/Applications", os.path.join(home(), "Applications")):
            p = os.path.join(apps, names[1])
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    return None


def editor_plugin_targets():
    """编辑器里还装着的 Claude Code 插件，各自怎么卸：[{"editor", "paths", "auto", "cmd", "how"}]。
    VS Code 这一类找得到它自己命令行的，用 <命令> --uninstall-extension anthropic.claude-code 卸（auto）；
    找不到命令行的、远程用的那份、JetBrains 的不替你卸，how 里写怎么自己卸。"""
    out = []
    for editor, paths in editor_plugin_leftovers():
        t = {"editor": editor, "paths": paths, "auto": False, "cmd": None}
        if editor.startswith("JetBrains"):
            t["how"] = "设置 → Plugins 里卸载“Claude Code”"
        else:
            cli = editor_cli(EDITOR_KEYS.get(editor))
            if cli:
                t.update(auto=True, cmd=[cli, "--uninstall-extension", EDITOR_PLUGIN_ID],
                         how=f"{short_path(cli)} --uninstall-extension {EDITOR_PLUGIN_ID}")
            else:
                t["how"] = "在编辑器的扩展面板里卸载“Claude Code”（没找到这个编辑器的命令行，cam 不直接删它的文件夹）"
        out.append(t)
    return out


def env_plugins_uninstall():
    """把能自动卸的编辑器插件卸掉（见 editor_plugin_targets）：用编辑器自己的命令行卸，不直接删它的文件夹。
    返回 {"done": [说明], "failed": [{"path", "error"}], "manual": [说明]}。编辑器开着也能卸，它要重新加载窗口才真的停用。"""
    done, failed, manual = [], [], []
    for t in editor_plugin_targets():
        if not t["auto"]:
            manual.append(f"{t['editor']}：{t['how']}")
            continue
        try:
            r = subprocess.run(t["cmd"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                               stdin=subprocess.DEVNULL, **NO_WINDOW)
            if r.returncode != 0:
                raise CamError(last_line_of(r.stderr, r.stdout) or f"退出码 {r.returncode}")
            done.append(f"{t['editor']}：{t['how']}")
        except subprocess.TimeoutExpired:
            failed.append({"path": t["editor"], "error": "超时了"})
        except (OSError, CamError) as e:
            failed.append({"path": t["editor"], "error": str(e) or type(e).__name__})
    return {"done": done, "failed": failed, "manual": manual}


def cmd_env_plugins(store, args):
    """cam env plugins [--apply]：列出编辑器里还装着的 Claude Code 插件和各自怎么卸，确认后把能卸的卸掉。"""
    targets = editor_plugin_targets()
    if getattr(args, "json", False):
        print(json.dumps([{"editor": t["editor"], "paths": t["paths"], "auto": t["auto"], "how": t["how"]} for t in targets],
                         ensure_ascii=False, indent=2))
        return 0
    if not targets:
        print("编辑器里没找到 Claude Code 插件（看了 VS Code 这一类和 JetBrains 的），不用卸")
        return 0
    print(color("编辑器里的 Claude Code 插件：", "b"))
    for t in targets:
        more = f" 等 {len(t['paths'])} 个" if len(t["paths"]) > 1 else ""
        print(f"  · {t['editor']}：{short_path(t['paths'][0])}{more}")
        print(color(f"     → {t['how']}", "d" if t["auto"] else "y"))
    print(color("插件还装着的话，~/.claude 会被它重新建出来。只卸插件，编辑器本身和它别的插件不动；想再用，在编辑器的扩展面板里重新装", "d"))
    if not any(t["auto"] for t in targets):
        print(color("这几个 cam 卸不了，照上面写的自己卸", "y"))
        return 0
    if not args.apply and not confirm("\n把能卸的卸掉？"):
        print(color("没有改任何东西。要卸就加 --apply（或 -y）", "y"))
        return 0
    r = env_plugins_uninstall()
    for x in r["done"]:
        print(color("✓ 卸掉了：", "g") + x)
    for x in r["failed"]:
        print(color("✗ ", "r") + f"{x['path']}：{x['error']}")
    for x in r["manual"]:
        print(color("· 要自己卸：", "y") + x)
    if r["done"]:
        print(color("开着的编辑器要重新加载窗口（或者重开）插件才真的停用", "d"))
    return 1 if r["failed"] else 0


def desktop_leftover_paths():
    """Claude 桌面版自己的数据、缓存这类，现在有的 [路径]（和卸载桌面版时动的是同一份清单，见 desktop_data_dirs、desktop_junk_paths）。
    cam 给各账号单独开的桌面版配置在 cam 的数据目录里，不算在这。"""
    c = [default_desktop_user_data()] + desktop_data_dirs() + desktop_junk_paths()
    if IS_WIN and not IS_MAC:
        local = os.environ.get("LOCALAPPDATA") or os.path.join(home(), "AppData", "Local")
        c += [os.path.join(local, "AnthropicClaude")] + sorted(glob.glob(os.path.join(local, "Packages", "*Claude*")))  # 商店版的数据
    return _existing(c)


WIN_BROWSER_REG = (r"Software\Google\Chrome", r"Software\Microsoft\Edge", r"Software\BraveSoftware\Brave-Browser", r"Software\Chromium",
                   r"Software\Vivaldi", r"Software\Opera Software\Opera Stable", r"Software\ArcBrowser\Arc")
WIN_UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WIN_REG_SHARED = r"Software\Anthropic"  # 说不准是谁的：Claude Code 和桌面版都不在了才动，动之前先导出


def _hkcu_values(sub):
    """HKCU\\<sub> 下面的值：[(名字, 内容)]；没有这一项、读不了是空的。"""
    import winreg  # noqa: PLC0415
    out = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub) as key:
            i = 0
            while True:
                try:
                    name, data, _ = winreg.EnumValue(key, i)
                except OSError:
                    break
                out.append((name, data))
                i += 1
    except OSError:
        pass
    return out


def _hkcu_subkeys(sub):
    """HKCU\\<sub> 下面的子项名字；没有这一项返回 None。"""
    import winreg  # noqa: PLC0415
    out = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub) as key:
            i = 0
            while True:
                try:
                    out.append(winreg.EnumKey(key, i))
                except OSError:
                    break
                i += 1
    except OSError:
        return None
    return out


def win_claude_registry(owner):
    """Windows 注册表里（只看当前用户的 HKCU）owner 登记的几项，现在有的：[{"key": "HKCU\\…", "value"?: 只删这一个值, "what": 是什么}]。
    owner 是 "desktop"（桌面版：claude:// 链接关联、浏览器里登记的清单、卸载列表里它那一条、开机启动的那个值）、
    "code"（Claude Code：claude-cli:// 链接关联、它的浏览器集成登记的清单）或 "shared"（HKCU\\Software\\Anthropic）。
    企业策略（Software\\Policies 下面的）不在这，不动。不是 Windows 是空的。
    测试里设了 CAM_TEST_REGISTRY 就不读本机真的注册表（要测的用例自己把这个函数换掉）。"""
    if not IS_WIN or "CAM_TEST_REGISTRY" in os.environ:
        return []
    try:
        import winreg  # noqa: F401, PLC0415
    except ImportError:
        return []
    out = []

    def key(sub, what):
        if _hkcu_subkeys(sub) is not None:
            out.append({"key": "HKCU\\" + sub, "what": what})
    if owner == "shared":
        key(WIN_REG_SHARED, "Anthropic 的程序留下的设置")
        return out
    proto, host = ("claude", DESKTOP_NATIVE_HOST) if owner == "desktop" else ("claude-cli", CC_NATIVE_HOST)
    key("Software\\Classes\\" + proto, f"{proto}:// 链接的关联")
    for b in WIN_BROWSER_REG:
        key(f"{b}\\NativeMessagingHosts\\{host}", "浏览器里登记的清单")
    if owner == "desktop":
        for name in _hkcu_subkeys(WIN_UNINSTALL_KEY) or []:
            vals = {k.lower(): v for k, v in _hkcu_values(WIN_UNINSTALL_KEY + "\\" + name) if isinstance(v, str)}
            shown = vals.get("displayname", "").strip().lower()
            if (shown == "claude" or shown.startswith("claude ")) and not shown.startswith("claude code") and "anthropic" in vals.get("publisher", "").lower():
                out.append({"key": f"HKCU\\{WIN_UNINSTALL_KEY}\\{name}", "what": "卸载列表里的那一条"})
        for name, data in _hkcu_values(WIN_RUN_KEY):
            if isinstance(data, str) and LNK_MARK.lower() in data.lower():
                out.append({"key": "HKCU\\" + WIN_RUN_KEY, "value": name, "what": "开机启动"})
    return out


def win_registry_delete(items, export_dir=None):
    """把 win_claude_registry 给的几项删掉（reg.exe）。export_dir 给了的话，整项删之前先导出成 .reg 放进去（双击它或 reg import 能放回去），
    导不出来就不删。返回 ([删掉的说明], [{"path", "error"}])。只认 HKCU\\ 开头的。"""
    done, failed = [], []
    for i, it in enumerate(items or []):
        k, v = it.get("key") or "", it.get("value")
        shown = f"注册表 {k}" + (f" 里的 {v}" if v is not None else "")
        try:
            if not k.upper().startswith("HKCU\\SOFTWARE\\"):
                raise CamError("不是当前用户的注册表项，没动")
            if v is None and export_dir:
                dest = os.path.join(export_dir, f"registry-{i}.reg")
                code, msg = _reg_exe("export", k, dest, "/y")
                if code != 0:
                    raise CamError(f"删之前没能先导出一份，没删（{msg or code}）")
            code, msg = _reg_exe("delete", k, "/f") if v is None else _reg_exe("delete", k, "/v", v, "/f")
            if code != 0:
                raise CamError(msg or f"reg.exe 的退出码是 {code}")
            done.append(f"删掉了{shown}（{it.get('what') or ''}）")
        except (OSError, subprocess.SubprocessError) as e:
            failed.append({"path": shown, "error": str(e) or type(e).__name__})
        except CamError as e:
            failed.append({"path": shown, "error": str(e)})
    return done, failed


def _reg_exe(*args):
    """跑一次 reg.exe：(退出码, 最后一行输出)。测试里（CAM_TEST_REGISTRY）不跑真的。"""
    if "CAM_TEST_REGISTRY" in os.environ:
        raise CamError("测试里不动本机的注册表")
    r = subprocess.run(["reg.exe", *args], capture_output=True, timeout=30, stdin=subprocess.DEVNULL, **NO_WINDOW)
    return r.returncode, last_line_of(decode_output(r.stderr), decode_output(r.stdout))


def win_registry_leftovers():
    """Windows 注册表里和 Claude 有关的：claude:// 链接关联（HKCU\\Software\\Classes\\claude，桌面版装的）、
    HKCU\\Software 下面名字带 Anthropic / Claude 的项。返回 [注册表路径]；不是 Windows、读不了时是空的。"""
    try:
        import winreg  # noqa: PLC0415
    except ImportError:
        return []
    out = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\claude"):
            out.append(r"HKCU\Software\Classes\claude")
    except OSError:
        pass
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Software") as key:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(key, i)
                except OSError:
                    break
                if LEFT_WORD.search(name):
                    out.append("HKCU\\Software\\" + name)
                i += 1
    except OSError:
        pass
    return out


def parse_cmdkey_targets(text):
    """cmdkey /list 的输出里名字带 claude / anthropic 的条目：每条一行“目标: LegacyGeneric:target=名字”（“目标”两个字跟系统语言走，
    target= 不变）。只要名字。"""
    out = []
    for line in (text or "").splitlines():
        m = re.search(r"target=(.+)$", line.strip(), re.IGNORECASE)
        if m and LEFT_WORD.search(m.group(1)):
            out.append(m.group(1).strip())
    return sorted(dict.fromkeys(out))


def win_credential_leftovers():
    """Windows 凭据管理器里名字带 claude / anthropic 的条目，只有名字。不是 Windows 是空的，查不了是 None。"""
    if not IS_WIN:
        return []
    try:
        r = subprocess.run(["cmdkey", "/list"], capture_output=True, timeout=15, stdin=subprocess.DEVNULL, **NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_cmdkey_targets(r.stdout.decode("utf-8", "replace"))


def win_env_leftover_names():
    """Windows 用户、系统环境变量里名字带 ANTHROPIC / CLAUDE、又不归一键清理管的：(用户的, 系统的)。只有名字。"""
    def pick(vals):
        return sorted(k for k in vals if LEFT_NAME.search(k) and k not in SCAN_ENV)
    return pick(win_env_values(False)), pick(win_env_values(True))


def profile_mentions():
    """shell / PowerShell 配置文件里还提到 claude / anthropic 的行：[(文件, [行号], [是什么：变量名、“alias 名字”])]。
    注释、cam 自己的（cam claude、.claude-accounts）不算；一行里只有一键清理管的那几个变量的也不算，它们在一键清理的清单里。
    只给行号和名字，不给那一行的内容。"""
    files = [os.path.expanduser(p) for p in SHELL_FILES]
    if IS_WIN or os.environ.get("CAM_TEST_PS_PROFILES"):
        files += powershell_profiles()
    files += powershell_system_profiles()
    out, seen = [], set()
    for path in files:
        real = os.path.realpath(path)
        if not os.path.isfile(path) or real in seen:
            continue
        seen.add(real)
        text = read_text_file(path)[0]
        lines, whats = [], []
        for n, line in enumerate((text or "").splitlines(), 1):
            t = line.strip().lstrip("﻿")
            if not t or t.startswith("#") or not LEFT_WORD.search(t):
                continue
            if re.search(r"claude-accounts|claude-account-manager|\bcam\b", t, re.IGNORECASE):
                continue
            names = [k for k in dict.fromkeys(LEFT_NAME.findall(t)) if k not in SCAN_ENV]
            alias = re.match(r"(?:alias\s+(?:-g\s+)?|Set-Alias\s+(?:-Name\s+)?)([\w.:-]+)", t, re.IGNORECASE)
            if not names and not alias and not LEFT_WORD.search(LEFT_NAME.sub("", t)):
                continue
            lines.append(n)
            whats += names + (["alias " + alias.group(1)] if alias else [])
        if lines:
            out.append((path, lines, list(dict.fromkeys(whats))))
    return out


# ---- 按名字再扫一遍：上面几张清单是“已知 Claude 会放东西的地方”，这里把常见的几个目录逐个列一遍，名字带 claude / anthropic、
# 又不在那些清单里的都报出来（别的程序装的后台服务、快捷操作、临时文件夹这些）。只看一层、只看名字，不打开、不删；cam 认不出是谁的，
# 一律归到“要你自己删的”。cam 自己的（账号库目录、桌面版 Claude Accounts）不算
LEFT_OWN = re.compile(r"claude[-_ ]accounts|dev\.cam\.", re.IGNORECASE)
LEFT_SWEEP_SHOW = 5  # 一个目录里最多写出几个名字，多的只说个数
LEFT_SERVICE_ADVICE = ("cam 认不出是谁装的，没动。多半是别的程序（比如聊天机器人）在后台用 Claude Code：它们还开着的话，清掉的配置、登录会被重新建出来。"
                       "不用了就按那个程序自己的办法卸掉")
LEFT_TEMP_ADVICE = "Claude Code 和用它的程序运行时放的临时文件。claude 都退了以后可以直接删；不删的话重启电脑后系统自己会清"
LEFT_OTHER_ADVICE = "cam 认不出是谁的，没动：打开看一眼，确认没用再删"


def left_sweep_dirs():
    """按名字扫哪些目录：[(目录, 组)]，组是 service（后台服务、开机启动项）、temp（临时文件夹）、other。
    个人目录下面的跟着 HOME 走；系统的那几个测试时用 CAM_TEST_SWEEP_SYSTEM 换掉（系统的路径分隔符隔开，都算 other；空字符串：不扫）。"""
    h = home()
    out = [(os.path.join(h, ".config"), "other"), (os.path.join(h, ".local", "share"), "other"),
           (os.path.join(h, ".local", "state"), "other"), (os.path.join(h, ".cache"), "other")]
    if IS_MAC:
        lib = os.path.join(h, "Library")
        out += [(os.path.join(lib, "LaunchAgents"), "service")]
        out += [(os.path.join(lib, *x), "other") for x in (
            ("Application Support",), ("Caches",), ("Preferences",), ("Preferences", "ByHost"), ("Logs",), ("HTTPStorages",),
            ("Saved Application State",), ("WebKit",), ("Cookies",), ("Services",), ("Application Scripts",))]
        out.append((os.path.join(h, "Applications"), "other"))
    elif not IS_WIN:
        out += [(os.path.join(h, ".config", "systemd", "user"), "service"), (os.path.join(h, ".config", "autostart"), "service"),
                (os.path.join(h, ".local", "share", "applications"), "other")]
    t = os.environ.get("CAM_TEST_SWEEP_SYSTEM")
    if t is not None:
        return out + [(x, "other") for x in t.split(os.pathsep) if x]
    if IS_MAC:
        out += [("/Library/LaunchAgents", "service"), ("/Library/LaunchDaemons", "service"), ("/Applications", "other")]
    if not IS_WIN:
        out += [(x, "temp") for x in dict.fromkeys(os.path.realpath(x) for x in (tempfile.gettempdir(), "/tmp"))]
    return out


def left_sweep(known):
    """left_sweep_dirs 那些目录里名字带 claude / anthropic、又不在 known（已经列进别的清单的路径）里的：{"service": [路径], "temp": [...], "other": [...]}。
    个人目录本身只看 .claude、.anthropic 开头的。只列目录，不读里面的内容。"""
    skip = {_norm(x) for x in known if x}
    out, seen = {"service": [], "temp": [], "other": []}, set()

    def look(folder, group, want):
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return
        for n in names:
            full = os.path.join(folder, n)
            if want(n) and not LEFT_OWN.search(n) and _norm(full) not in skip and _norm(full) not in seen:
                seen.add(_norm(full))
                out[group].append(full)
    look(home(), "other", lambda n: n.lower().startswith((".claude", ".anthropic")))
    for folder, group in left_sweep_dirs():
        look(folder, group, lambda n: bool(LEFT_WORD.search(n)))
    return out


def _left_names(paths):
    """按所在目录归到一起写：“~/Library/LaunchAgents 里 16 个（a、b、c 等）”；一个目录最多写 LEFT_SWEEP_SHOW 个名字。"""
    by = {}
    for x in paths:
        by.setdefault(os.path.dirname(x), []).append(os.path.basename(x))
    return "；".join(f"{short_path(d)} 里 {len(ns)} 个（{'、'.join(ns[:LEFT_SWEEP_SHOW])}{' 等' if len(ns) > LEFT_SWEEP_SHOW else ''}）"
                    for d, ns in by.items())


def env_leftovers(store):
    """残留检查：{"cam": [cam 能清的], "manual": [要人自己删的], "notes": [没查的、说明], "clean": 前两块都空}。
    每条 {"text", "advice"}。只看不改；只有路径和名字。"""
    cam, manual, notes = [], [], list(LEFT_NOTES)

    def add(group, text, advice):
        group.append({"text": text, "advice": advice})
    cc_targets = uninstall_targets()
    for t in cc_targets:
        if not t["auto"]:
            add(manual, f"有一份 claude，cam 不替你卸：{short_path(t['path'])}（{t['kind']}）", t["how"])
        elif t["kind"] == NATIVE_GONE:
            add(cam, "官方安装器留下的文件夹还在：" + "、".join(short_path(x) for x in t["remove"]), "cam env uninstall")
        else:
            add(cam, f"Claude Code 程序还在：{short_path(t['path'])}（{t['kind']}）",
                "cam env uninstall（面板：“Claude Code 版本”卡片上的“卸载…”）")
    moved = [short_path(p) for p, _ in purge_targets()]
    if moved:
        add(cam, "Claude Code 的配置还在：" + "、".join(moved) + "（设置、会话记录、登录都在里面）",
            "cam env clean --purge --apply（面板：“一键清理”→“彻底清理…”）：整个搬到备份目录，能恢复")
    kc = keychain_has(KEYCHAIN_SERVICE)
    if kc:
        add(cam, f"钥匙串里还有 Claude Code 的登录（{KEYCHAIN_SERVICE}）",
            "彻底清理会把它一起带走；只想退出登录：cam env clean --logout --apply（登录先存进 cam，能切回来）")
    if keychain_has(KEYCHAIN_API_KEY):
        add(cam, f"钥匙串里还有“{KEYCHAIN_API_KEY}”这一条（用 API Key 登录时 Claude Code 存的 Key）",
            "彻底清理会把它一起带走（先存进备份，恢复时放回去）：cam env clean --purge --apply")
    try:
        plan = env_fix_plan(None, with_cache=False, auto_install=False)
        n = len(plan["fix"]) + len(plan["optional"])
        if n:
            add(cam, f"第三方中转、API Key 这类设置还有 {n} 项（settings.json、环境变量、shell 配置文件里的）",
                "cam env fix --all 看清单，确认了再清（面板：“一键清理”）")
    except CamError as e:
        notes.append(f"一键清理的清单这次没查出来（{e}）：运行 cam env fix 单独看")
    kept = len(env_purge_backups(store))
    if kept:
        add(cam, f"彻底清理留下的备份还有 {kept} 份：清理前的整份配置，包括会话记录和当时的登录",
            "留着是为了能恢复；确定不要了：cam env clean --drop-backups --apply（面板：“删除备份…”），删了恢复不了")
    for p in native_installer_dirs()[1]:
        add(manual, f"{short_path(p)} 里有官方安装器以外的东西，cam 没动", "打开看一眼，确认没用就删掉")
    for t in editor_plugin_targets():  # 找得到编辑器命令行的 cam 能卸，别的要人自己卸
        more = f" 等 {len(t['paths'])} 个" if len(t["paths"]) > 1 else ""
        add(cam if t["auto"] else manual, f"{t['editor']} 里的 Claude Code 插件还装着：{short_path(t['paths'][0])}{more}",
            ("cam env plugins：先列出来，确认了用编辑器自己的命令卸" if t["auto"] else t["how"])
            + "。它还装着的话，~/.claude 会被它重新建出来")
    # 桌面版：macOS / Windows 上 cam 能卸（cam desktop uninstall），别的系统、看不出怎么装的要人自己来
    can_desk = IS_MAC or IS_WIN
    desk_cmd = "cam desktop uninstall（面板：这张卡片上的“卸载桌面版…”）：先列出要动什么，确认了才卸；数据搬到备份，能搬回来"
    targets, desk_notes = desktop_program_targets()
    notes += desk_notes
    auto = [t for t in targets if t["auto"]]
    if auto:
        add(cam, "Claude 桌面版还装着：" + "、".join(f"{short_path(t['path'])}（{t['kind']}）" for t in auto),
            desk_cmd + "。它开着的时候也会往 ~/.claude 里写")
    for t in targets:
        if not t["auto"]:
            add(manual, f"Claude 桌面版还装着：{short_path(t['path'])}（{t['kind']}）", t["how"])
    mine = {_norm(x) for x in desktop_data_dirs() + desktop_junk_paths()} if can_desk else set()
    mine |= {_norm(x) for t in auto for x in t.get("remove") or []}
    rest = desktop_leftover_paths()
    data = [x for x in rest if _norm(x) in mine and not any(_norm(x) == _norm(y) for t in auto for y in t.get("remove") or [])]
    other = [x for x in rest if _norm(x) not in mine]
    if data:
        add(cam, "Claude 桌面版的数据还在：" + "、".join(short_path(x) for x in data) + f"（{DESKTOP_DATA_WHAT}）", desk_cmd)
    if other:
        add(manual, "Claude 桌面版的数据还在：" + "、".join(short_path(x) for x in other),
            "里面可能有桌面版的登录和 MCP 配置（claude_desktop_config.json），要留的先复制出来；卸载桌面版以后再删这些文件夹")
    # 按名字再扫一遍：不在上面任何一张清单里的
    known = [p for p, _ in purge_targets()] + [store.root] + list(rest) + url_handler_paths()
    for t in cc_targets + targets:
        known += [t["path"]] + list(t.get("remove") or [])
    for group in native_installer_dirs():
        known += list(group)
    swept = left_sweep(known)
    if swept["service"]:
        add(manual, "名字带 Claude / Anthropic 的后台服务、开机启动项还在：" + _left_names(swept["service"]), LEFT_SERVICE_ADVICE)
    if swept["other"]:
        add(manual, "名字带 Claude / Anthropic 的文件、文件夹还有：" + _left_names(swept["other"]), LEFT_OTHER_ADVICE)
    if swept["temp"]:
        add(manual, "名字带 Claude / Anthropic 的临时文件还有：" + _left_names(swept["temp"]), LEFT_TEMP_ADVICE)
    kept_desk = len(desktop_uninstall_backups(store))
    if kept_desk:
        add(cam, f"卸载桌面版时搬走的数据备份还有 {kept_desk} 份（里面有桌面版的登录和 MCP 配置）",
            "要用回去：cam desktop uninstall --undo；确定不要了：cam desktop uninstall --drop-backups，删了搬不回来"
            "（面板：这张卡片上的“搬回桌面版数据…”“删掉桌面版数据备份…”）")
    svc_orphan = False
    if win_service_exists(DESKTOP_SERVICE):
        if targets:
            add(manual, f"Windows 服务 {DESKTOP_SERVICE} 还在（桌面版的 Cowork 功能装的）",
                "桌面版还装着，它在是正常的；卸载桌面版时 cam 会顺手把它删掉（要管理员权限，会弹一次确认）")
        else:
            svc_orphan = can_desk
            add(cam if can_desk else manual, f"Windows 服务 {DESKTOP_SERVICE} 还在（桌面版的 Cowork 功能装的），桌面版已经不在了",
                "它留着，有人反馈会让桌面版重装失败。" + desk_cmd + f"（删服务要管理员权限，会弹一次确认；自己删：管理员身份的 PowerShell 里运行 sc.exe delete {DESKTOP_SERVICE}）")
    if keychain_has(DESKTOP_KEYCHAIN):
        add(manual, f"钥匙串里还有“{DESKTOP_KEYCHAIN}”（桌面版给登录加密用的钥匙）",
            "卸载桌面版以后，在“钥匙串访问”里搜它删掉。cam 里各账号的桌面版登录可能也靠它解密，删了那些号可能要重新登录")
    reg_desk, reg_code, reg_shared = win_claude_registry("desktop"), win_claude_registry("code"), win_claude_registry("shared")
    if reg_desk:
        add(cam, "注册表里还有桌面版登记的：" + "、".join(sorted({it["key"] for it in reg_desk})), desk_cmd)
    if reg_code:
        add(cam, "注册表里还有 Claude Code 登记的：" + "、".join(sorted({it["key"] for it in reg_code})),
            "cam env uninstall：本机一份 Claude Code 都不剩时一起删（还在用就留着，它每次启动会自己再登记）")
    if reg_shared:
        add(cam, "注册表里还有 " + "、".join(it["key"] for it in reg_shared), "cam env clean --all：全部清掉时先导出一份再删")
    known = {it["key"].lower() for it in reg_desk + reg_code + reg_shared}
    reg = [k for k in win_registry_leftovers() if k.lower() not in known]
    if reg:
        add(manual, "注册表里还有名字带 Claude / Anthropic 的：" + "、".join(reg),
            "cam 认不出是谁的，没动：用注册表编辑器（regedit）打开看一眼，确认没用再删")
    hs = url_handler_paths()
    if hs and not cc_targets:
        add(cam, "claude-cli:// 链接的处理程序还在：" + "、".join(short_path(x) for x in hs), "cam env uninstall")
    user, system = win_env_leftover_names()
    if user:
        add(manual, "Windows 用户环境变量里还有：" + "、".join(user) + "（一键清理不管这几个）",
            "开始菜单搜“编辑账户的环境变量”，不用了就删掉")
    if system:
        add(manual, "Windows 系统环境变量里还有：" + "、".join(system) + "（一键清理不管这几个）",
            "开始菜单搜“编辑系统环境变量”，不用了就删掉（要管理员权限）")
    for path, lines, whats in profile_mentions():
        add(manual, f"{short_path(path)} 第 {'、'.join(str(n) for n in lines[:8])}{' 等' if len(lines) > 8 else ''} 行还提到 claude / anthropic"
            + (f"：{'、'.join(whats[:8])}" if whats else ""),
            "用文本编辑器打开看一眼，不用了就删掉那几行，再重开终端（这里不显示那几行的内容，里面可能有密钥）")
    creds = win_credential_leftovers()
    if creds:
        add(manual, "Windows 凭据管理器里还有：" + "、".join(creds), "开始菜单搜“凭据管理器”→ Windows 凭据，删掉这几条")
    elif creds is None:
        notes.append("Windows 凭据管理器这次没查成：开始菜单搜“凭据管理器”→ Windows 凭据，看有没有名字带 claude 或 anthropic 的")
    if kc is None:
        notes.append("钥匙串这次没查成：在“钥匙串访问”里搜 Claude，看有没有 Claude Code-credentials、Claude Safe Storage")
    n = len(store.load().get("accounts") or [])
    notes.append(f"cam 自己的数据（{short_path(store.root)}）：保存的 {n} 个账号的登录、各账号的网页窗口和桌面版配置、备份。"
                 "这是 cam 的东西，不算残留；不想留某个号：cam rm 名字 --logout")
    notes.append("卸载、清理只动这台电脑：账号和聊天记录在 Anthropic 的服务器上，不受影响")
    return {"cam": cam, "manual": manual, "notes": notes, "clean": not cam and not manual,
            "desktop_uninstall": bool(can_desk and (auto or data or reg_desk or svc_orphan)),  # 面板上要不要给“卸载桌面版…”
            "desktop_backups": kept_desk}                            # 要不要给“搬回桌面版数据…”“删掉桌面版数据备份…”


def cmd_env_leftovers(store, args):
    """cam env leftovers [--json]：残留检查，只看不改。"""
    r = env_leftovers(store)
    if getattr(args, "json", False):
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0
    print(color("残留检查：这台电脑上还剩什么和 Claude 有关的（只看，不改任何东西）", "b"))
    if r["clean"]:
        print(color("✓ ", "g") + "没发现残留：Claude Code 的程序、配置、登录、中转设置，编辑器插件、桌面版都不在了")
    for key, title, mark in (("cam", "cam 能清的", "y"), ("manual", "要你自己删的（cam 不动）", "y"), ("notes", "没查的", "d")):
        if not r[key]:
            continue
        print()
        print(color(title + (f"（{len(r[key])} 项）" if key != "notes" else ""), "b"))
        for x in r[key]:
            if key == "notes":
                print(color("  · " + x, "d"))
                continue
            print(color("  · ", mark) + x["text"])
            print(color(f"     → {x['advice']}", "d"))
    return 0


# --------------------------------------------------------------------------- 全部清掉
# 一次做完：卸载 Claude Code、卸载桌面版、彻底清理配置、收尾，最后跑一遍残留检查。每一步用的还是上面各自的那一套
# （先存登录、能搬备份的搬备份），只是不用分三处点。哪一步没成照实记，接着做后面的。

ENV_WIPE_STEPS = (
    ("cc", "卸载 Claude Code"),
    ("desktop", "卸载 Claude 桌面版（数据搬到备份）"),
    ("purge", "把 Claude Code 的配置搬到备份，清掉别处的中转设置"),
    ("sweep", "收尾"),
    ("check", "检查还剩什么"),
)
WIPE_CONFIRM = "全部清掉"


def _purge_needed():
    """彻底清理那一步有没有东西要动。"""
    try:
        env = purge_env_items()
    except CamError:
        env = [True]  # 清单没查出来：照做，让那一步自己报
    return bool(purge_targets() or env or (use_keychain() and keychain_exists()) or keychain_has(KEYCHAIN_API_KEY))


def env_wipe_have(store):
    """这台电脑上有哪几样是“全部清掉”会动的：“Claude Code 程序”“Claude 桌面版”“Claude Code 的配置”里的几样，没有是空的。
    只看不改，也不算大小，比 env_wipe_plan 快：安装脚本靠它决定要不要问“先全部清掉吗”（cam env clean --all --check）。
    三样的判断和 env_wipe 里各步“有没有要做的”是同一套。"""
    have, extras = [], uninstall_extras()
    if uninstall_targets() or extras["paths"] or extras["registry"]:
        have.append("Claude Code 程序")
    if (IS_MAC or IS_WIN) and not desktop_uninstall_plan(store)["nothing"]:
        have.append("Claude 桌面版")
    if _purge_needed():
        have.append("Claude Code 的配置")
    return have


def env_wipe_plan(store):
    """“全部清掉”要动什么，只看不改：{"cc": [每一份 Claude Code 怎么卸], "cc_extras": [一份都不剩时顺手删的],
    "desktop": 卸载桌面版的清单（desktop_uninstall_view；没有桌面版、这个系统不支持是 None）, "purge": 彻底清理的清单（env_purge_view）,
    "registry": [收尾时导出后删掉的注册表项], "keeps": [不动的], "nothing": 什么都没有,
    "running" / "procs" / "unknown"：有没有 claude 开着（同 env_purge_running）}。"""
    cc = [{k: (short_path(v) if k == "path" else v) for k, v in t.items() if k in ("path", "kind", "how", "auto")} for t in uninstall_targets()]
    extras = uninstall_extras_text(uninstall_extras())
    desk = desktop_uninstall_view(store) if (IS_MAC or IS_WIN) else None
    if desk and desk["nothing"]:
        desk = None
    purge = env_purge_view(store)
    shared = [it["key"] for it in win_claude_registry("shared")]
    keeps = [f"cam 自己的数据（{short_path(store.root)}）：保存的各个账号的登录都在，清完重装后用 cam switch 就能切回来",
             "搬走的配置和桌面版数据：在 cam 的备份里，cam env clean --restore、cam desktop uninstall --undo 能放回去",
             "账号和聊天记录：在 Anthropic 的服务器上，不受影响",
             "各个项目文件夹里的 .claude/、CLAUDE.md、.mcp.json；编辑器里的 Claude Code 插件（清完会列出来，VS Code 这一类的用 cam env plugins 卸）、浏览器里的网站数据（清完会列出来，要自己删）"]
    if desk and desk.get("keychain"):
        keeps.append(f"钥匙串里的“{DESKTOP_KEYCHAIN}”（桌面版给登录加密用的钥匙）：cam 里各账号的桌面版登录可能靠它解密")
    nothing = not (cc or extras or desk or purge["move"] or purge["env"] or purge["keychain"] or purge["keychain_key"] or shared)
    return {"cc": cc, "cc_extras": extras, "desktop": desk, "purge": purge, "registry": shared, "keeps": keeps, "nothing": nothing,
            **{k: purge.get(k) for k in ("running", "procs", "unknown") if k in purge}}


def env_wipe(store, force=False, prog=None):
    """全部清掉（cam env clean --all --apply、面板的“全部清掉…”），一步一步做，哪一步没成照实记、接着做后面的：
    1. 卸载本机每一份 Claude Code（env_uninstall）；2. 卸载桌面版，数据搬到备份（desktop_uninstall）；
    3. 彻底清理：当前登录先存进 cam，配置整个搬到备份，别处的中转设置清掉（env_purge）；
    4. 收尾：两样程序都不在了，注册表里说不准是谁的那一项导出一份再删；5. 跑一遍残留检查。
    有 claude 在运行（或者看不出来）时拒绝，force 照做。返回 {"steps": [{"key", "title", "ok"（None 是这一步没有要做的）,
    "done": [说明], "failed": [{"path", "error"}], "manual": [要人自己做的]}], "purge_backup", "desktop_backup"（备份在哪，没有是 None）,
    "leftovers": 残留检查的结果（没查成是 None）}。"""
    prog = prog or NO_PROGRESS
    procs = running_claude_processes()
    if claude_may_be_running(procs) and not force:
        raise CamError(running_block(procs) + "：先退出所有 claude 再清，不然文件正被占用，它们还会把配置写回来")
    titles, steps, out = dict(ENV_WIPE_STEPS), [], {"purge_backup": None, "desktop_backup": None}

    def step(key, ok, done=(), failed=(), manual=()):
        steps.append({"key": key, "title": titles[key], "ok": ok, "done": list(done), "failed": list(failed), "manual": list(manual)})
        if ok is None:
            prog.skip(key, "没有要做的")
        else:
            prog.finish(key, ok, "有几项没成")

    def fail(key, what, e):
        step(key, False, failed=[{"path": what, "error": str(e) or type(e).__name__}])
    extras = uninstall_extras()
    if uninstall_targets() or extras["paths"] or extras["registry"]:
        prog.start("cc")
        try:
            r = env_uninstall(force=True)  # 有没有 claude 开着上面已经查过了
            step("cc", not r["failed"], r["done"], r["failed"], r["manual"])
        except (CamError, OSError) as e:
            fail("cc", "Claude Code", e)
    else:
        step("cc", None)
    if (IS_MAC or IS_WIN) and not desktop_uninstall_plan(store)["nothing"]:
        prog.start("desktop")
        try:
            r = desktop_uninstall(store)
            out["desktop_backup"] = r.get("backup_short")
            step("desktop", not r["failed"], r["done"], r["failed"], r["manual"])
        except (CamError, OSError) as e:
            fail("desktop", "Claude 桌面版", e)
    else:
        step("desktop", None)
    if _purge_needed():
        prog.start("purge")
        try:
            cfg, root = os.path.realpath(claude_config_dir()), os.path.realpath(store.root)
            if root == cfg or root.startswith(cfg + os.sep):
                raise CamError(f"cam 的数据目录 {short_path(store.root)} 在 Claude Code 的配置目录里面，不能整个搬走：这一步没做")
            dest = env_purge(store, force=True)
            env = purge_env_result(dest)
            out["purge_backup"] = short_path(dest)
            step("purge", not env["failed"], [f"当前登录存进了 cam，配置搬到了 {short_path(dest)}"] + env["done"],
                 [{"path": x["text"], "error": x["error"]} for x in env["failed"]])
        except (CamError, OSError) as e:
            fail("purge", "Claude Code 的配置", e)
    else:
        step("purge", None)
    shared = win_claude_registry("shared")
    if shared:
        prog.start("sweep")
        if claude_installs() or desktop_program_targets()[0]:
            step("sweep", True, manual=["注册表 " + "、".join(it["key"] for it in shared) + " 没动：还有程序没卸掉，可能还在用它"])
        else:
            exp = os.path.join(store.root, "env-backups", dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-registry")
            os.makedirs(exp)
            done, failed = win_registry_delete(shared, export_dir=exp)
            if done:
                done.append(f"删之前导出了一份在 {short_path(exp)}：双击里面的 .reg 文件能放回去")
            else:
                _rmtree_quiet(exp)
            step("sweep", not failed, done, failed)
    else:
        step("sweep", None)
    prog.start("check")
    try:
        out["leftovers"] = env_leftovers(store)
        step("check", True)
    except (CamError, OSError) as e:
        out["leftovers"] = None
        fail("check", "残留检查", e)
    return {"steps": steps, **out}


def cmd_env_wipe(store, args):
    """cam env clean --all [--apply] [-y] [--force]：先列出要动什么；--apply 才动（不是 -y 的话再问一次）。
    --check 给安装脚本用：只输出一行有哪几样可清（没有是空行），有的话退出码 1。"""
    if getattr(args, "check", False):
        have = env_wipe_have(store)
        print("、".join(have))
        return 1 if have else 0
    plan = env_wipe_plan(store)
    if plan["nothing"]:
        print("这台电脑上没有 Claude Code、Claude 桌面版，也没有它们的配置：不用清。")
        print(color("想看有没有别的零碎：cam env leftovers", "d"))
        return 0
    print(color("全部清掉：卸载 Claude Code、卸载 Claude 桌面版、把配置搬到备份、清掉中转设置。要动这些：", "b"))
    n = 0
    if plan["cc"] or plan["cc_extras"]:
        n += 1
        print(color(f"\n{n}. Claude Code 程序", "b"))
        for t in plan["cc"]:
            print(f"  · {t['path']}（{t['kind']}）")
            print(color(f"     → {t['how']}", "d" if t["auto"] else "y"))
        for x in plan["cc_extras"]:
            print(f"  · {x}")
    desk = plan["desktop"]
    if desk:
        n += 1
        print(color(f"\n{n}. Claude 桌面版", "b"))
        for t in desk["program"]:
            print(f"  · {t['path']}（{t['kind']}）")
            print(color(f"     → {t['how']}", "d" if t["auto"] else "y"))
        for x in desk["data"]:
            print(f"  · {x}（数据：{desk['data_what']}）→ 整个搬到备份，能搬回来")
        for x in desk["junk"]:
            print(f"  · {x} → 删掉（缓存、日志这类，能再生）")
        for x in desk.get("registry") or []:
            print(f"  · 注册表 {x} → 删掉")
        if desk.get("service"):
            print(f"  · Windows 服务 {desk['service']} → 卸完还在的话删掉" + color("  [要管理员确认]", "y"))
    purge = plan["purge"]
    if purge["move"] or purge["env"] or purge["keychain"] or purge["keychain_key"]:
        n += 1
        print(color(f"\n{n}. Claude Code 的配置（搬到备份，能恢复）", "b"))
        for m in purge["move"]:
            print(f"  · {m['path']}" + (f"（{m['size']}）" if m["size"] else ""))
        if purge["keychain"]:
            print("  · 钥匙串里的 Claude Code 登录（内容先存进备份）")
        if purge["keychain_key"]:
            print(f"  · 钥匙串里的“{KEYCHAIN_API_KEY}”（用 API Key 登录时存的那一条，内容先存进备份）")
        for f in purge["env"]:
            print(f"  · {f['text']}" + (color("  [要管理员确认]", "y") if f["admin"] else ""))
    for x in plan["registry"]:
        print(f"  · 注册表 {x} → 两样程序都卸掉以后，导出一份再删")
    print(color("\n不动的：", "b"))
    for x in plan["keeps"]:
        print(color(f"  · {x}", "d"))
    if not args.apply:
        print(color("\n没有改任何东西。要动手就加 --apply：cam env clean --all --apply", "y"))
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            raise CamError("非交互环境请加 -y 确认")
        if not confirm("\n确定全部清掉？"):
            print("已取消")
            return 0
    res = env_wipe(store, force=args.force)
    bad = False
    for st in res["steps"]:
        mark = color("· ", "d") if st["ok"] is None else color("✓ ", "g") if st["ok"] else color("✗ ", "r")
        print(mark + st["title"] + ("：没有要做的" if st["ok"] is None else ""))
        for x in st["done"]:
            print(color("    ✓ ", "g") + x)
        for x in st["failed"]:
            bad = True
            print(color("    ✗ ", "r") + f"{x['path']}：{x['error']}")
        for x in st["manual"]:
            print(color("    · ", "y") + x)
    left = res["leftovers"]
    if left:
        rest = left["cam"] + left["manual"]
        print(color("\n还剩这些：" if rest else "\n✓ 和 Claude 有关的都清掉了", "b" if rest else "g"))
        for x in rest:
            print(f"  · {x['text']}")
            print(color(f"     → {x['advice']}", "d"))
    print(color("\n要装回来：cam env install；装好后 cam switch 名字 切回原来的号。要把配置放回去：cam env clean --restore", "d"))
    return 1 if bad else 0


# --------------------------------------------------------------------------- 卸载 Claude 桌面版
# cam desktop uninstall、面板残留检查卡片上的“卸载桌面版…”。只管桌面版，Claude Code 命令行不动。先列出要动什么，确认了才动：
#   1. 退出桌面版；
#   2. 数据（登录、MCP 配置、对话缓存）整个搬到 cam 的 env-backups/<时间>-desktop/，能搬回来（--undo）；keep_data 时不动；
#   3. 卸程序：macOS 删 Claude.app（先整个改名再删，改不动就原样不动）；Windows 老的安装器装的（%LOCALAPPDATA%\AnthropicClaude）跑它自己的 Update.exe --uninstall，
#      商店包（MSIX，包名 Claude）用 Remove-AppxPackage；看不出怎么装的不替人卸；
#   4. 程序没卸成：把第 2 步搬走的放回去，报原因；卸成了再删缓存、日志、偏好设置这类能再生的。
# 不动的：cam 给各账号单独开的桌面版配置（desktop-profiles/，是 cam 的数据）；macOS 钥匙串里的“Claude Safe Storage”
# （cam 里各账号的桌面版登录可能靠它解密），要删得明说（keychain=True）；Windows 的系统服务和注册表。
# Windows 上的路径和包名来自别人整理的资料，没在真机上验过：每一步做完都回头看一眼还在不在，没卸掉的照实报。
# Linux 没有官方的桌面版，不自动卸。
DESKTOP_BUNDLE_ID = "com.anthropic.claudefordesktop"
DESKTOP_APPX_FULL = re.compile(r"^(?:AnthropicPBC\.)?Claude_[A-Za-z0-9._-]+$")              # 商店包的全名：Claude_1.3109.0.0_x64__pzs8sxrjxfjjc
DESKTOP_APPX_DIR = re.compile(r"^(?:AnthropicPBC\.)?Claude_[a-z0-9]+$", re.IGNORECASE)      # %LOCALAPPDATA%\Packages 下面它的数据目录
WIN_APPX_PS = ("Get-AppxPackage | Where-Object { $_.Name -match '^(AnthropicPBC\\.)?Claude$' } | "
               "ForEach-Object { $_.PackageFullName + '|' + $_.InstallLocation }")
DESKTOP_SERVICE = "CoworkVMService"  # 桌面版 Cowork 功能装的 Windows 服务，cam 只看不动
DESKTOP_DATA_WHAT = "登录、MCP 配置 claude_desktop_config.json、对话缓存"


def _existing(paths):
    """现在有的那些，去掉重复的。"""
    seen, out = set(), []
    for x in paths:
        if x and os.path.lexists(x) and _norm(x) not in seen:
            seen.add(_norm(x))
            out.append(x)
    return out


def parse_appx_lines(text):
    """WIN_APPX_PS 的输出，每行“包全名|安装位置”：[(包全名, 安装位置)]。全名不像 Claude 包的不要（后面要拼进命令里）。"""
    out = []
    for line in (text or "").splitlines():
        full, _, loc = line.strip().partition("|")
        if DESKTOP_APPX_FULL.match(full):
            out.append((full, loc.strip()))
    return out


def desktop_appx_packages():
    """Windows 商店包（MSIX）的 Claude 桌面版：[(包全名, 安装位置)]。不是 Windows 是空的，查不了是 None。"""
    if not IS_WIN:
        return []
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", WIN_APPX_PS], capture_output=True, timeout=40,
                           stdin=subprocess.DEVNULL, **NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_appx_lines(decode_output(r.stdout)) if r.returncode == 0 else None


def win_service_exists(name):
    """Windows 上有没有这个系统服务：True / False，查不了是 None。不是 Windows 是 False。"""
    if not IS_WIN:
        return False
    try:
        r = subprocess.run(["sc.exe", "query", name], capture_output=True, timeout=15, stdin=subprocess.DEVNULL, **NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    return True if r.returncode == 0 else False if r.returncode == 1060 else None  # 1060：指定的服务不存在


def desktop_data_dirs():
    """桌面版自己的数据目录（登录、MCP 配置、对话缓存），现在有的。卸载时整个搬进备份。
    Windows 商店包的数据不在 %APPDATA%\\Claude，在它自己的包目录里（Packages\\Claude_…\\LocalCache\\Roaming\\Claude）；
    %LOCALAPPDATA%\\Claude、macOS 上按程序标识放的那两个（Application Support、WebKit 下面的）也算数据：里面是什么说不准，搬走不删。"""
    c = [default_desktop_user_data()]
    if IS_MAC:
        lib = os.path.join(home(), "Library")
        c += [os.path.join(lib, "Application Support", DESKTOP_BUNDLE_ID), os.path.join(lib, "WebKit", DESKTOP_BUNDLE_ID)]
    elif IS_WIN:
        local = os.environ.get("LOCALAPPDATA") or os.path.join(home(), "AppData", "Local")
        pk = os.path.join(local, "Packages")
        with contextlib.suppress(OSError):
            c += [os.path.join(pk, n, "LocalCache", "Roaming", "Claude") for n in sorted(os.listdir(pk)) if DESKTOP_APPX_DIR.match(n)]
        c.append(os.path.join(local, "Claude"))
    return [x for x in _existing(c) if os.path.isdir(x) and not os.path.islink(x)]


DESKTOP_AGENTS = (DESKTOP_BUNDLE_ID, DESKTOP_BUNDLE_ID + ".helper")  # 桌面版可能登记的开机启动项（~/Library/LaunchAgents/<名字>.plist）
LNK_MARK = "AnthropicClaude"  # 安装器建的快捷方式都指向 %LOCALAPPDATA%\AnthropicClaude 里的程序


def desktop_launch_agents():
    """macOS：桌面版登记的开机启动项，现在有的 [plist 路径]。"""
    if not IS_MAC:
        return []
    return _existing(os.path.join(home(), "Library", "LaunchAgents", n + ".plist") for n in DESKTOP_AGENTS)


def lnk_points_to_claude(path):
    """这个快捷方式（.lnk）是不是指向安装器装的桌面版：文件里写着目标路径（单字节一份、UTF-16 一份），找里面有没有 AnthropicClaude。
    读不了、太大（快捷方式只有几 KB）都算不是：名字叫 Claude 但指向别处的（自己建的网页快捷方式这类）不动。"""
    try:
        if os.path.getsize(path) > 1024 * 1024:
            return False
        with open(path, "rb") as f:
            raw = f.read().lower()
    except OSError:
        return False
    mark = LNK_MARK.lower()
    return mark.encode() in raw or mark.encode("utf-16-le") in raw


def desktop_shortcuts():
    """Windows：安装器在桌面、开始菜单、“启动”文件夹留下的 Claude 快捷方式，现在有的、确实指向桌面版的。只看当前用户自己的。"""
    if not IS_WIN:
        return []
    h = home()
    menu = os.path.join(os.environ.get("APPDATA") or os.path.join(h, "AppData", "Roaming"), "Microsoft", "Windows", "Start Menu", "Programs")
    c = [os.path.join(d, "Desktop", "Claude.lnk") for d in (h, os.environ.get("OneDrive") or "") if d]
    c += [os.path.join(menu, "Claude.lnk"), os.path.join(menu, "Anthropic", "Claude.lnk"), os.path.join(menu, "Anthropic PBC", "Claude.lnk"),
          os.path.join(menu, "Startup", "Claude.lnk")]
    return [x for x in _existing(c) if os.path.isfile(x) and lnk_points_to_claude(x)]


def desktop_junk_paths():
    """桌面版留下的缓存、日志、偏好设置、开机启动项、快捷方式、浏览器里登记的清单（能再生，不放进备份，卸载时直接删），现在有的。"""
    if not IS_MAC:
        return desktop_shortcuts() if IS_WIN else []
    hosts = browser_host_manifests(DESKTOP_NATIVE_HOST)
    lib, bid = os.path.join(home(), "Library"), DESKTOP_BUNDLE_ID
    c = [os.path.join(lib, "Caches", bid), os.path.join(lib, "Caches", bid + ".ShipIt"), os.path.join(lib, "Caches", "Claude"),
         os.path.join(lib, "Application Support", "Caches", bid),
         os.path.join(lib, "HTTPStorages", bid), os.path.join(lib, "HTTPStorages", bid + ".binarycookies"),
         os.path.join(lib, "Cookies", bid + ".binarycookies"),
         os.path.join(lib, "Preferences", bid + ".plist"), os.path.join(lib, "Preferences", bid + ".helper.plist"),
         os.path.join(lib, "Saved Application State", bid + ".savedState"),
         os.path.join(lib, "Logs", "Claude"), os.path.join(lib, "Logs", bid)]
    c += sorted(glob.glob(os.path.join(lib, "Preferences", "ByHost", bid + "*.plist")))
    for ext in ("ips", "crash", "diag"):  # 崩溃报告：进程名就叫 Claude 的（Claude-日期….ips）
        c += sorted(glob.glob(os.path.join(lib, "Logs", "DiagnosticReports", "Claude-*." + ext)))
    return _existing(c + desktop_launch_agents() + hosts)


def desktop_agents_unload(paths):
    """macOS：删开机启动项之前先让它停下（launchctl bootout），不然删了文件它这次登录里还在跑。只对 DESKTOP_AGENTS 里的名字做，失败不管。"""
    if not IS_MAC:
        return
    for x in paths:
        label = os.path.basename(x)[:-len(".plist")]
        if label in DESKTOP_AGENTS:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True, timeout=15, stdin=subprocess.DEVNULL)


def win_squirrel_dir():
    """Windows 老的安装器把桌面版装在这（%LOCALAPPDATA%\\AnthropicClaude），里面的 Update.exe 也是它的卸载程序。"""
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(home(), "AppData", "Local"), "AnthropicClaude")


def desktop_program_targets():
    """本机每一份 Claude 桌面版怎么卸：([{"path", "kind", "how", "auto", "remove"?（要删的路径）, "cmd"?（要跑的命令）,
    "appx"?（商店包全名）}], [没查成的说明])。看不出怎么装的 auto=False，不替人卸。"""
    out, notes = [], []
    apps = _existing(_desktop_candidates())
    if IS_MAC:
        return [{"path": a, "kind": "应用程序", "auto": True, "remove": [a], "how": f"删掉 {short_path(a)}"} for a in apps], notes
    if not IS_WIN:
        return [{"path": a, "kind": "不是官方装的", "auto": False,
                 "how": "Linux 上没有官方的桌面版，这一份是别处打的包：用装它的那个办法卸载"} for a in apps], notes
    sq = win_squirrel_dir()
    upd = os.path.join(sq, "Update.exe")
    if os.path.isfile(upd):
        out.append({"path": sq, "kind": "安装器装的", "auto": True, "cmd": [upd, "--uninstall", "-s"], "remove": [sq],
                    "how": f"运行它自己的卸载程序（{short_path(upd)} --uninstall -s），再删掉 {short_path(sq)}"})
    elif os.path.isdir(sq):
        out.append({"path": sq, "kind": "安装器留下的文件夹", "auto": True, "remove": [sq], "how": f"删掉 {short_path(sq)}"})
    pk = desktop_appx_packages()
    if pk is None:
        notes.append("商店版的 Claude 这次没查成（PowerShell 没答）：到 设置 → 应用 → 已安装的应用 里看有没有 Claude")
    for full, loc in pk or []:
        out.append({"path": loc or full, "kind": "商店包", "auto": True, "appx": full,
                    "how": f"Remove-AppxPackage -Package {full}（只卸当前用户的这一份）"})
    inside = _norm(sq) + os.sep
    for a in apps:
        if not (_norm(a) + os.sep).startswith(inside) and not any(t.get("appx") and t["path"] and _norm(a).startswith(_norm(t["path"])) for t in out):
            out.append({"path": a, "kind": "看不出怎么装的", "auto": False,
                        "how": "cam 不替你卸：到 设置 → 应用 → 已安装的应用 里卸载 Claude"})
    return out, notes


def desktop_uninstall_plan(store):
    """卸载桌面版要动什么，只看不改：{"supported", "targets", "notes", "running"（开着几个，None 是查不出来）,
    "data": [要搬进备份的目录], "junk": [要删的缓存这类], "keychain"（macOS 钥匙串里有没有 Claude Safe Storage，None 查不了）,
    "accounts": {"default": [用默认数据目录的 cam 桌面版账号名字], "own": 单独开配置的有几个}, "nothing": 什么都没有}。"""
    targets, notes = desktop_program_targets()
    try:
        running = len(_desktop_pids())
    except CamError:
        running = None
    accs = [a for a in store.load().get("accounts") or [] if a.get("kind") == "claude_desktop"]
    data, junk = desktop_data_dirs(), desktop_junk_paths()
    reg, svc = win_claude_registry("desktop"), bool(win_service_exists(DESKTOP_SERVICE))
    return {"supported": IS_MAC or IS_WIN, "targets": targets, "notes": notes, "running": running, "data": data, "junk": junk,
            "registry": reg, "service": svc,
            "keychain": keychain_has(DESKTOP_KEYCHAIN),
            "accounts": {"default": [a.get("label") or a["id"] for a in accs if a.get("desktop_profile") == "default"],
                         "own": sum(1 for a in accs if a.get("desktop_profile") != "default")},
            "nothing": not targets and not data and not junk and not reg and not svc}


def desktop_uninstall_keeps(store, plan, keep_data=False, keychain=False):
    """卸载时不动的东西，一条一句（给命令行和面板的确认框用）。"""
    out = []
    if keep_data and (plan["data"] or plan["junk"]):
        out.append("桌面版的数据和缓存（你选了只卸程序）：" + "、".join(short_path(x) for x in plan["data"] + plan["junk"]))
    if plan["accounts"]["own"]:
        out.append(f"cam 给 {plan['accounts']['own']} 个桌面版账号单独开的配置（{short_path(os.path.join(store.root, 'desktop-profiles'))}）："
                   "是 cam 的数据，重装桌面版后还能接着用")
    if plan["keychain"] and not keychain:
        out.append(f"钥匙串里的“{DESKTOP_KEYCHAIN}”（桌面版给登录加密用的钥匙）：cam 里各账号的桌面版登录可能靠它解密")
    out.append("Claude Code 命令行和它的配置（~/.claude）：这里只卸桌面版")
    out.append("账号和聊天记录：在 Anthropic 的服务器上，卸载不影响")
    return out


def _remove_retry(path, tries=5):
    """删一个路径，被占用就隔一秒再试（卸载程序刚退出时它自己的文件还锁着一小会）。"""
    last = None
    for i in range(tries):
        try:
            if os.path.lexists(path):
                remove_path(path)
            return
        except OSError as e:
            last = e
            if i + 1 < tries:
                time.sleep(1)
    raise last


def _remove_app_bundle(app):
    """删 macOS 的 Claude.app：先在原地整个改个名字（一步：要么改成、要么原样不动），再删改了名的那份。
    直接逐个文件删的话，删到一半没权限会留下半个打不开的程序，还没法说“没卸成、照常能用”。
    改名失败抛 OSError（程序原样没动）；改成了但没删干净，返回还剩的那个路径，删干净了返回 None。"""
    stage = os.path.join(os.path.dirname(app), f".{os.path.basename(app)}.cam-removing")
    if os.path.lexists(stage):
        _rmtree_quiet(stage)  # 上次没删干净的
    os.rename(app, stage)
    _rmtree_quiet(stage)
    return stage if os.path.lexists(stage) else None


def _desktop_remove_target(t):
    """按 desktop_program_targets 给的办法卸一份，返回 [卸掉了、但还要人收尾的说明]。
    没卸成抛 CamError / OSError / subprocess.TimeoutExpired（这时程序还在、还能用）。"""
    notes = []
    if t.get("cmd"):
        r = subprocess.run(t["cmd"], capture_output=True, timeout=300, stdin=subprocess.DEVNULL, **NO_WINDOW)
        if r.returncode != 0:
            raise CamError(last_line_of(decode_output(r.stderr), decode_output(r.stdout)) or f"卸载程序的退出码是 {r.returncode}")
    if t.get("appx"):
        if not DESKTOP_APPX_FULL.match(t["appx"]):
            raise CamError("包名不对，没有动")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", f"Remove-AppxPackage -Package '{t['appx']}' -ErrorAction Stop"],
                           capture_output=True, timeout=300, stdin=subprocess.DEVNULL, **NO_WINDOW)
        if r.returncode != 0:
            raise CamError(last_line_of(decode_output(r.stderr), decode_output(r.stdout)) or f"Remove-AppxPackage 的退出码是 {r.returncode}")
        left = desktop_appx_packages()
        if left is None or any(full == t["appx"] for full, _ in left):
            raise CamError("Remove-AppxPackage 跑完了，但这个包还登记着：到 设置 → 应用 → 已安装的应用 里卸载 Claude")
    for x in t.get("remove") or []:
        try:
            if IS_MAC and x.endswith(".app") and os.path.isdir(x) and not os.path.islink(x):
                rest = _remove_app_bundle(x)
                if rest:
                    notes.append(f"{short_path(x)} 已经卸掉了，但有些文件没删干净，剩在 {rest}："
                                 "在访达里按 Shift+Command+G 粘贴这个路径，把它拖进废纸篓")
            else:
                _remove_retry(x)
        except PermissionError as e:
            raise CamError(f"没有权限删 {short_path(x)}（{e.strerror or e}），程序没有动："
                           + ("在访达的“应用程序”里把 Claude 拖进废纸篓（会问密码）" if IS_MAC else "先确认桌面版退干净了，再手动删掉这个文件夹")) from e
    return notes


def desktop_uninstall(store, keep_data=False, keychain=False):
    """卸载 Claude 桌面版（步骤见这一节开头的说明）。keep_data：只卸程序，数据和缓存不动；keychain：macOS 上连钥匙串里的
    Claude Safe Storage 一起删。返回 {"done": [说明], "failed": [{"path", "error"}], "manual": [要人自己做的],
    "backup": 数据搬到了哪（没搬是 None）, "backup_size", "put_back": 程序没卸成、数据放回去了, "left": 卸完还在的程序}。"""
    if not (IS_MAC or IS_WIN):
        raise CamError("Linux 上没有官方的 Claude 桌面版，cam 不自动卸：用装它的那个办法卸载")
    with desktop_operation_lock(store):
        targets, notes = desktop_program_targets()
        data = [] if keep_data else desktop_data_dirs()
        junk = [] if keep_data else desktop_junk_paths()
        if not targets and not data and not junk and not win_claude_registry("desktop") and not win_service_exists(DESKTOP_SERVICE):
            raise CamError("没找到 Claude 桌面版，也没有它的数据，不用卸载")
        try:
            _quit_claude_desktop()
        except CamError as e:
            raise CamError(f"Claude 桌面版没退出成，什么都没动：先手动退出它再试（{e}）") from e
        done, failed, manual, bdir, moved = [], [], list(notes), None, []
        if data:
            bdir = os.path.join(store.root, "env-backups", dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-desktop")
            os.makedirs(bdir)
            if not IS_WIN:
                os.chmod(bdir, 0o700)
            meta = {"at": now_iso(), "moved": []}
            try:
                for i, src in enumerate(data):
                    name = f"{i}-{os.path.basename(src)}"
                    _move_whole(src, os.path.join(bdir, name))
                    moved.append((src, os.path.join(bdir, name)))
                    meta["moved"].append([src, name])
                    write_json_atomic(os.path.join(bdir, "desktop.json"), meta, private=True)
            except (CamError, OSError) as e:
                for src, dst in reversed(moved):  # 已经搬走的放回去
                    with contextlib.suppress(OSError, CamError):
                        _move_whole(dst, src)
                _rmtree_quiet(bdir)
                raise CamError(f"桌面版的数据没搬成，什么都没动：{e}。多半是桌面版还开着（托盘、程序坞里看一眼），退出它再试") from e
        for t in targets:
            if not t["auto"]:
                manual.append(f"{short_path(t['path'])}（{t['kind']}）：{t['how']}")
                continue
            try:
                manual += _desktop_remove_target(t)
                done.append(f"卸掉了 {short_path(t['path'])}（{t['kind']}）")
            except subprocess.TimeoutExpired:
                failed.append({"path": short_path(t["path"]), "error": "等了 5 分钟还没卸完"})
            except (OSError, CamError) as e:
                failed.append({"path": short_path(t["path"]), "error": str(e) or type(e).__name__})
        put_back = False
        if failed and moved:  # 程序还在：数据放回去，它还能照常用
            put_back = True
            for src, dst in reversed(moved):
                try:
                    if os.path.isdir(os.path.dirname(src)) and not os.path.lexists(src):
                        _move_whole(dst, src)
                except (OSError, CamError):
                    put_back = False
            if put_back:
                _rmtree_quiet(bdir)
                bdir = None
        elif moved:
            done.append(f"数据搬到了备份：{'、'.join(short_path(src) for src, _ in moved)}")
        if not failed:
            desktop_agents_unload([x for x in junk if x in desktop_launch_agents()])
            for x in junk:
                _rmtree_quiet(x)
                (failed.append({"path": short_path(x), "error": "没删掉（有程序开着里面的文件）"}) if os.path.lexists(x)
                 else done.append(f"删掉了 {short_path(x)}"))
            if keychain and IS_MAC and keychain_has(DESKTOP_KEYCHAIN) is not False:
                with contextlib.suppress(CamError):
                    keychain_delete(DESKTOP_KEYCHAIN)
                (failed.append({"path": f"钥匙串里的“{DESKTOP_KEYCHAIN}”", "error": "没删掉：在“钥匙串访问”里搜它手动删"})
                 if keychain_has(DESKTOP_KEYCHAIN) else done.append(f"删掉了钥匙串里的“{DESKTOP_KEYCHAIN}”"))
        left = [short_path(a) for a in _existing(_desktop_candidates())] + [full for full, _ in desktop_appx_packages() or []]
        if not failed and not left:  # 程序都卸掉了：注册表里它登记的几项、还留着的 Cowork 服务也收掉
            d2, f2 = win_registry_delete(win_claude_registry("desktop"))
            done += d2
            failed += f2
            if win_service_exists(DESKTOP_SERVICE):
                err = desktop_service_remove(store)
                (manual.append(f"Windows 服务 {DESKTOP_SERVICE} 没删成（{err}）：它留着可能让桌面版重装失败，"
                               f"用管理员身份打开 PowerShell 运行 sc.exe delete {DESKTOP_SERVICE}")
                 if err else done.append(f"删掉了 Windows 服务 {DESKTOP_SERVICE}（桌面版的 Cowork 功能装的）"))
        if not left:  # 桌面版没了：cam 里不再有“桌面版正在用的号”，不然那个号移除不了
            with store.lock():
                d = store.load()
                if (d.get("active") or {}).get("claude_desktop"):
                    d["active"]["claude_desktop"] = None
                    store.save(d)
        _DESKTOP_STATUS.update(t=0.0, v=None)
        return {"done": done, "failed": failed, "manual": manual, "backup": bdir, "backup_short": short_path(bdir) if bdir else None,
                "backup_size": human_size(path_size(bdir) or 0) if bdir else None, "put_back": put_back, "left": left}


def desktop_service_remove(store):
    """Windows：把桌面版留下的 CoworkVMService 服务停掉、删掉（要管理员权限，弹一次确认）。返回 None（删掉了）或没删成的原因。"""
    work = os.path.join(store.root, "env-backups", dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-service")
    os.makedirs(work)
    try:
        return admin_ops_run([{"op": "svc_del", "name": DESKTOP_SERVICE}], work)[0]
    finally:
        _rmtree_quiet(work)


def desktop_uninstall_backups(store):
    """卸载桌面版时搬走的数据，新的在前：[(目录, 记录)]。只认 env-backups 正下方、名字以 -desktop 结尾、里面有 desktop.json 的真目录。"""
    root, out = os.path.join(store.root, "env-backups"), []
    try:
        names = sorted(os.listdir(root), reverse=True)
    except OSError:
        return out
    for n in names:
        d = os.path.join(root, n)
        if n.endswith("-desktop") and os.path.isdir(d) and not os.path.islink(d):
            m = _read_json_quiet(os.path.join(d, "desktop.json"))
            if isinstance(m.get("moved"), list):
                out.append((d, m))
    return out


def desktop_uninstall_undo(store):
    """把最近一次卸载桌面版时搬走的数据搬回原处（程序要自己重装）。原处已经有东西的（重装后桌面版又建了一份）不覆盖，留在备份里。
    返回 {"restored": [搬回去的], "skipped": [原处已经有东西的], "backup": 还留着的备份目录或 None}。"""
    with desktop_operation_lock(store):
        backups = desktop_uninstall_backups(store)
        if not backups:
            raise CamError("没有可以搬回去的桌面版数据（卸载桌面版时搬走的都在 cam 数据目录的 env-backups 里）")
        if _desktop_pids():
            raise CamError("Claude 桌面版开着：先退出它，再搬回数据")
        d, meta = backups[0]
        restored, skipped = [], []
        for item in meta["moved"]:
            if not (isinstance(item, list) and len(item) == 2 and all(isinstance(x, str) and x for x in item)) or os.path.basename(item[1]) != item[1]:
                continue
            src, dst = item[0], os.path.join(d, item[1])
            if not os.path.lexists(dst):
                continue
            if os.path.isdir(src) and not os.path.islink(src) and not os.listdir(src):
                os.rmdir(src)  # 空目录不算有东西
            if os.path.lexists(src):
                skipped.append(short_path(src))
                continue
            os.makedirs(os.path.dirname(src), exist_ok=True)
            _move_whole(dst, src)
            restored.append(short_path(src))
        if not skipped:
            _rmtree_quiet(d)
        _DESKTOP_STATUS.update(t=0.0, v=None)
        return {"restored": restored, "skipped": skipped, "backup": d if skipped else None}


def desktop_uninstall_drop_backups(store):
    """把卸载桌面版时搬走的数据备份删掉（删了搬不回来）。返回 {"removed": 几份, "freed": 多大, "left": [没删掉的]}。"""
    root = os.path.realpath(os.path.join(store.root, "env-backups"))
    removed, freed, left = 0, 0, []
    for d, _ in desktop_uninstall_backups(store):
        if os.path.dirname(os.path.realpath(d)) != root:
            left.append(short_path(d))
            continue
        size = path_size(d) or 0
        _rmtree_quiet(d)
        if os.path.lexists(d):
            left.append(short_path(d))
        else:
            removed, freed = removed + 1, freed + size
    return {"removed": removed, "freed": human_size(freed), "left": left}


def desktop_uninstall_view(store):
    """面板确认框和 cam desktop uninstall --json 用的：要动什么，路径都缩成 ~ 开头的。"""
    p = desktop_uninstall_plan(store)
    return {"supported": p["supported"], "nothing": p["nothing"], "running": p["running"],
            "program": [{"path": short_path(t["path"]), "kind": t["kind"], "how": t["how"], "auto": t["auto"]} for t in p["targets"]],
            "data": [short_path(x) for x in p["data"]], "data_what": DESKTOP_DATA_WHAT, "junk": [short_path(x) for x in p["junk"]],
            "registry": [it["key"] + (f" 里的 {it['value']}" if it.get("value") is not None else "") for it in p["registry"]],
            "service": DESKTOP_SERVICE if p["service"] else None,
            "keychain": bool(p["keychain"]), "default_accounts": p["accounts"]["default"], "notes": p["notes"],
            "keeps": desktop_uninstall_keeps(store, p, keychain=True),  # 钥匙串那一条面板跟着勾选自己写
            "backups": len(desktop_uninstall_backups(store)),
            "backup_root": short_path(os.path.join(store.root, "env-backups"))}


def cmd_desktop_uninstall(store, args):
    """cam desktop uninstall [--keep-data] [--keychain] [--apply]：先列出要动什么，确认后卸。
    --undo：把上次搬走的数据搬回去；--drop-backups：删掉搬走的数据备份；--json：只输出要动什么。"""
    if args.undo:
        r = desktop_uninstall_undo(store)
        for x in r["restored"]:
            print(color("✓ 搬回去了：", "g") + x)
        for x in r["skipped"]:
            print(color("· ", "y") + f"{x} 那里已经有东西了，没有覆盖；这一份还留在备份里：{short_path(r['backup'])}")
        if not r["restored"] and not r["skipped"]:
            print("备份里没有要搬回去的东西")
        elif r["restored"]:
            print("程序要自己重装：https://claude.ai/download")
        return 0
    if args.drop_backups:
        n = len(desktop_uninstall_backups(store))
        if not n:
            print("没有卸载桌面版时留下的数据备份")
            return 0
        print(f"卸载桌面版时搬走的数据备份有 {n} 份（里面有桌面版的登录和 MCP 配置），删了搬不回来。")
        if not args.apply and not confirm("删掉？"):
            print(color("没有改任何东西", "y"))
            return 0
        r = desktop_uninstall_drop_backups(store)
        print(color("✓ ", "g") + f"删掉了 {r['removed']} 份，腾出 {r['freed']}")
        for x in r["left"]:
            print(color("✗ ", "r") + f"没删掉：{x}")
        return 1 if r["left"] else 0
    plan = desktop_uninstall_plan(store)
    if args.json:
        print(json.dumps(desktop_uninstall_view(store), ensure_ascii=False, indent=2))
        return 0
    print(color("卸载 Claude 桌面版（Claude Code 命令行不动）", "b"))
    if plan["nothing"]:
        print("没找到 Claude 桌面版，也没有它的数据，不用卸载")
        return 0
    if plan["targets"]:
        print(color("程序：", "b"))
        for t in plan["targets"]:
            print(f"  · {short_path(t['path'])}（{t['kind']}）")
            print(color(f"     → {t['how']}", "d" if t["auto"] else "y"))
    else:
        print("程序已经不在了，只剩下面这些")
    if not plan["supported"]:
        print(color("Linux 上没有官方的桌面版，cam 不自动卸、也不动它的数据。", "y"))
        return 0
    if plan["data"] and not args.keep_data:
        print(color(f"数据（{DESKTOP_DATA_WHAT}）：整个搬到 cam 的备份，能搬回来", "b"))
        for x in plan["data"]:
            print(f"  · {short_path(x)}")
        if plan["accounts"]["default"]:
            print(color(f"     cam 里的桌面版账号“{'、'.join(plan['accounts']['default'])}”用的就是这份数据：搬走后这个号还在 cam 里，但要重新登录", "y"))
    if plan["junk"] and not args.keep_data:
        print(color("缓存、日志、偏好设置（能再生，直接删）：", "b"))
        for x in plan["junk"]:
            print(f"  · {short_path(x)}")
    if args.keychain and plan["keychain"]:
        print(color(f"钥匙串里的“{DESKTOP_KEYCHAIN}”也删掉：cam 里各账号的桌面版登录可能要重新登录", "y"))
    print(color("不动的：", "b"))
    for x in desktop_uninstall_keeps(store, plan, args.keep_data, args.keychain):
        print(color(f"  · {x}", "d"))
    for x in plan["notes"]:
        print(color("· ", "y") + x)
    if plan["running"]:
        print(color(f"桌面版正开着（{plan['running']} 个）：会先退出它，里面在跑的先处理好", "y"))
    if not args.apply and not confirm("\n继续？"):
        print(color("没有改任何东西。要卸载就加 --apply（或 -y）", "y"))
        return 0
    r = desktop_uninstall(store, keep_data=args.keep_data, keychain=args.keychain)
    for x in r["done"]:
        print(color("✓ ", "g") + x)
    for x in r["failed"]:
        print(color("✗ ", "r") + f"{x['path']}：{x['error']}")
    for x in r["manual"]:
        print(color("· ", "y") + x)
    if r["put_back"]:
        print(color("程序没卸成，搬走的数据已经放回原处，桌面版还能照常用", "y"))
    if r["backup"]:
        print(f"数据在 {short_path(r['backup'])}（{r['backup_size']}）。要用回去：cam desktop uninstall --undo；"
              "确定不要了：cam desktop uninstall --drop-backups")
    if not r["failed"] and not r["left"]:
        print("要重装：https://claude.ai/download 。看还剩什么：cam env leftovers")
    return 1 if r["failed"] else 0


def cmd_env_install(store, args):
    ok = color("✓", "g")
    found = claude_installs()
    if found and not args.force:
        print(f"{ok} 已经装好了：{found[0][0]}（{install_kind(found[0][1])}，{claude_version(found[0][0]) or '版本未知'}）")
        print("  要重新安装或升级，加 --force")
        print_install_conflicts(found)
        return
    if args.npm:
        npm = shutil.which("npm")
        if not npm:
            raise CamError("没找到 npm。请先装 Node.js 18 以上，或去掉 --npm 改用官方原生安装器")
        cmd, shown = [npm, "install", "-g", "@anthropic-ai/claude-code"], "npm install -g @anthropic-ai/claude-code"
    else:
        cmd, shown = native_install_cmd()
    print(f"将运行 Anthropic 官方安装命令：{shown}")
    if not args.yes:
        if not sys.stdin.isatty():
            raise CamError("非交互环境请加 -y 确认")
        if not confirm("继续？"):
            print("已取消")
            return
    rc = subprocess.call(cmd)
    if rc != 0:
        raise CamError(f"安装命令失败（退出码 {rc}），见上面的输出")
    found = claude_installs()
    if not found:
        local = os.path.join(home(), ".local", "bin", "claude.exe" if IS_WIN else "claude")
        if not os.path.exists(local):
            raise CamError("安装命令跑完了，但没找到 claude，见上面的输出")
        print(f"{ok} 已安装到 {local}（{claude_version(local) or '版本未知'}）")
        print(color(f"  但 {os.path.dirname(local)} 不在 PATH 里，把它加进 PATH 后重开终端", "y"))
    else:
        print(f"{ok} 已安装：{found[0][0]}（{claude_version(found[0][0]) or '版本未知'}）")
        print_install_conflicts(found)
    print("下一步：运行 claude 登录，然后运行 cam，会自动保存这个账号")


def print_install_conflicts(found):
    if len(found) <= 1:
        return
    print(color(f"⚠ PATH 里有 {len(found)} 份 claude，实际运行的是第一个：", "y"))
    for p, real, kind in found:
        print(f"    {p}（{kind}）" + (f" → {real}" if real != p else ""))
    print("  多份并存容易出现“升级了却没生效”。保留一份即可，npm 版可用 npm uninstall -g @anthropic-ai/claude-code 卸载")


def mark_logged_out(store):
    with store.lock():
        data = store.load()
        data["active"]["claude_code"] = None
        data.pop("live_mismatch", None)
        store.save(data)


def claude_cache_dir():
    """Claude Code 放在系统缓存目录里的东西（MCP 服务器的日志这类），文件夹叫 claude-cli-nodejs：Windows 在 AppData\\Local 下面，
    macOS 在 ~/Library/Caches 下面，Linux 在 ~/.cache（设了 XDG_CACHE_HOME 就是它）下面。"""
    if IS_WIN:
        base = os.path.join(home(), "AppData", "Local")
    elif IS_MAC:
        base = os.path.join(home(), "Library", "Caches")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.join(home(), ".cache")
    return os.path.join(base, "claude-cli-nodejs")


CLAUDE_JSON_SIDE = (".backup", ".bak", ".corrupted")  # ~/.claude.json 旁边 Claude Code 自己留的备份、读坏时改名留下的那份
CC_NATIVE_HOST = "com.anthropic.claude_code_browser_extension"  # Claude Code 的浏览器集成在各个浏览器里登记的名字
DESKTOP_NATIVE_HOST = "com.anthropic.claude_browser_extension"  # 桌面版登记的那个
BROWSER_DIRS_MAC = ("Google/Chrome", "Google/Chrome Beta", "Google/Chrome Canary", "Chromium", "Microsoft Edge",
                    "BraveSoftware/Brave-Browser", "Vivaldi", "com.operasoftware.Opera", "Arc/User Data")
BROWSER_DIRS_LINUX = ("google-chrome", "google-chrome-beta", "chromium", "microsoft-edge", "BraveSoftware/Brave-Browser",
                      "vivaldi", "opera")


def browser_host_dirs():
    """Chrome 这一类浏览器放“本机程序清单”的文件夹（NativeMessagingHosts），当前用户自己的那几个。
    Windows 上清单登记在注册表里（见 win_claude_registry），不在这。"""
    if IS_MAC:
        base, names = os.path.join(home(), "Library", "Application Support"), BROWSER_DIRS_MAC
    elif IS_WIN:
        return []
    else:
        base, names = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home(), ".config"), BROWSER_DIRS_LINUX
    return [os.path.join(base, *n.split("/"), "NativeMessagingHosts") for n in names]


def browser_host_manifests(host):
    """各个浏览器里登记的这份清单（<名字>.json），现在有的。"""
    return _existing(os.path.join(d, host + ".json") for d in browser_host_dirs())


def purge_extra_paths():
    """彻底清理另外搬走的几样，现在有的：老版本、别的装法用过的 ~/.config/claude、~/.config/claude-code、~/.cache/claude-code，
    Claude Code 的浏览器集成在各个浏览器里登记的清单（指向 ~/.claude 里的程序，配置搬走后就是空指的）。
    名字都是写死的：~/.config 下面别的 claude-xxx（聊天机器人的配置这类）不碰；正好是桌面版数据目录的（Linux 上的 ~/.config/Claude
    在不分大小写的盘上和 ~/.config/claude 是同一个）也不碰。"""
    h = home()
    c = [os.path.join(h, ".config", "claude"), os.path.join(h, ".config", "claude-code"), os.path.join(h, ".cache", "claude-code")]
    desk = default_desktop_user_data()

    def is_desktop(x):
        try:
            return os.path.samefile(x, desk)
        except OSError:
            return False
    return [x for x in _existing(c) if not is_desktop(x)] + browser_host_manifests(CC_NATIVE_HOST)


def purge_targets():
    """彻底清理整个搬走的：[(原来的位置, 备份里叫什么)]，现在有的才算。~/.claude、~/.claude.json，
    它旁边的 .claude.json.backup、.claude.json.bak-…、.claude.json.corrupted… 这类，系统缓存目录里的 claude-cli-nodejs，
    再加 purge_extra_paths 那几样。"""
    cfg, cj = claude_config_dir(), claude_json_file()
    out = [(cfg, "claude-config"), (cj, "claude.json")]
    side = tuple(os.path.basename(cj) + x for x in CLAUDE_JSON_SIDE)
    with contextlib.suppress(OSError):
        out += [(os.path.join(os.path.dirname(cj), n), n.lstrip(".")) for n in sorted(os.listdir(os.path.dirname(cj)))
                if n.startswith(side)]
    out.append((claude_cache_dir(), "claude-cli-nodejs"))
    out += [(x, f"extra-{i}-{os.path.basename(x)}") for i, x in enumerate(purge_extra_paths())]
    seen, res = set(), []
    for x, n in out:
        if os.path.lexists(x) and _norm(x) not in seen:
            seen.add(_norm(x))
            res.append((x, n))
    return res


def _under(p, roots):
    p = os.path.normcase(os.path.realpath(p))
    return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in (os.path.normcase(os.path.realpath(x)) for x in roots))


def purge_env_items():
    """彻底清理第二步会清掉的（先给人看）：一键清理的清单，连默认不动的一起，去掉在整个搬走的文件里的那些。"""
    plan = env_fix_plan(None, with_cache=False, auto_install=False)
    gone = [p for p, _ in purge_targets()]
    return [f for f in plan["fix"] + plan["optional"] if not ((f["fix"] or {}).get("path") and _under(f["fix"]["path"], gone))]


def _purge_env(store, prog=None):
    """彻底清理的第二步（配置已经搬走了）：别处还留着的中转设置也清掉，环境变量（Windows 的用户和系统的、macOS 的 launchctl）、
    shell / PowerShell 配置文件、托管设置，包括一键清理默认不动的那几项；走一键清理那一套，先备份，要管理员权限的弹一次确认。
    返回 {"done", "failed", "backup"}。"""
    try:
        plan = env_fix_plan(None, with_cache=False, auto_install=False)
        if not plan["fix"] and not plan["optional"]:
            return {"done": [], "failed": [], "backup": None}
        r = env_fix_apply(store, plan, force=True, optional=True, prog=prog)
    except CamError as e:
        return {"done": [], "failed": [{"text": "别处的中转设置（环境变量、配置文件）", "error": str(e)}], "backup": None}
    return {"done": r["done"], "failed": r["failed"], "backup": r["backup"]}


def purge_env_result(dest):
    """彻底清理第二步的结果（记在 purge.json 里）：{"done", "failed"}。"""
    env = (_read_json_quiet(os.path.join(dest, "purge.json")) or {}).get("env") or {}
    return {"done": env.get("done") or [], "failed": env.get("failed") or []}


@_sizes_paused
def _env_purge_move(store, kc=None, prog=None, kc_key=None):
    """彻底清理（调用方已经确认过、存好了当前登录）：
    1. purge_targets 里的整个移进 env-backups/<时间>-purge/（要么都搬走、要么一点不动），macOS 钥匙串里的登录先存进去再删；
    2. 再把别处还留着的中转设置清掉（_purge_env）。
    purge.json 记移的是哪儿、第二步的备份在哪，恢复时都按它放回去。返回备份目录。"""
    prog = prog or NO_PROGRESS
    cfg, cj = claude_config_dir(), claude_json_file()
    targets = purge_targets()
    dest = os.path.join(store.root, "env-backups", dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-purge")
    os.makedirs(dest)
    if not IS_WIN:
        os.chmod(dest, 0o700)
    meta = {"at": now_iso(), "config_dir": cfg, "claude_json": cj, "keychain": bool(kc), "moved": [[p, n] for p, n in targets]}
    write_json_atomic(os.path.join(dest, "purge.json"), meta, private=True)
    # 要么整个搬走，要么一点不动（见 _move_whole）。不用 shutil.move：它改名失败时先复制再删，Windows 上删到只读或被占用的文件
    # （插件目录里的 git 文件）就停在半路，原来的配置只剩一部分
    moved = []
    prog.start("move")
    try:
        for src, name in targets:
            if os.path.lexists(src):
                _move_whole(src, os.path.join(dest, name),
                            on_copy=lambda src=src: prog.note("move", f"{short_path(src)} 改名搬不动（有程序开着里面的文件），"
                                                              "正在整个复制过去，几个 GB 的话要几分钟"))
                moved.append((src, os.path.join(dest, name)))
    except CamError:
        prog.note("move", "没搬成，正在放回原样")
        for src, dst in reversed(moved):  # 已经搬走的放回去
            with contextlib.suppress(OSError, CamError):
                _move_whole(dst, src)
        _rmtree_quiet(dest)
        prog.finish("move", False, "没搬成，原来的配置没动")
        raise
    prog.finish("move")
    if kc:  # 文件都搬好了再动钥匙串
        write_json_atomic(os.path.join(dest, "keychain.json"), kc, private=True)
        keychain_delete()
    if kc_key:  # 存 API Key 的那一条：也先存进备份（恢复时放回去）再删
        write_json_atomic(os.path.join(dest, PURGE_KEY_FILE), {"service": KEYCHAIN_API_KEY, "value": kc_key}, private=True)
        with contextlib.suppress(CamError):
            keychain_delete(KEYCHAIN_API_KEY)
        meta["keychain_key"] = True
    mark_logged_out(store)
    prog.start("env")
    env = _purge_env(store, prog)
    prog.finish("env", not env["failed"], "有几项没清掉")
    meta["fix_backup"], meta["env"] = env.pop("backup"), env
    write_json_atomic(os.path.join(dest, "purge.json"), meta, private=True)
    return dest


PURGE_KEY_FILE = "keychain-key.json"  # 彻底清理时钥匙串里存 API Key 的那一条存在备份里的这个文件
PURGE_RENAME_TRIES = 3  # 整个改名失败时隔一秒再试几次（杀毒软件、索引服务扫描时的临时占用一般一两秒就过去）


def _force_rm(func, path, *_):
    """删只读文件：Windows 不让删只读文件（git 的对象文件就是只读的），去掉只读再删一次。"""
    with contextlib.suppress(OSError):
        os.chmod(path, os.stat(path).st_mode | 0o200)
    func(path)


def _rmtree_quiet(path):
    """删 cam 自己复制出来的那份（半截的备份）：目录先改成可写，只读文件去掉只读再删，还删不掉的就算了。"""
    if not os.path.isdir(path) or os.path.islink(path):
        with contextlib.suppress(OSError):
            os.unlink(path)
        return
    for root, dirs, _ in os.walk(path):
        for n in dirs:
            with contextlib.suppress(OSError):
                os.chmod(os.path.join(root, n), 0o700)

    def quiet(func, p, *_):
        with contextlib.suppress(OSError):
            _force_rm(func, p)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=quiet)
    else:
        shutil.rmtree(path, onerror=quiet)


def _move_whole(src, dst, on_copy=None):
    """把 src（文件或目录）整个搬到 dst，要么成功、要么 src 原样不动：
    1. 改名（同一个盘上就是一步），失败了隔一秒再试，一共 PURGE_RENAME_TRIES 次；都不行、要走第 2 步之前调一次 on_copy；
    2. 还不行（Windows 上目录里有文件开着就改不了名）：先完整复制到 dst，再删 src，只读的去掉只读再删；
    3. 删到一半删不动（文件真被锁住）：把 dst 里的复制回 src，补回删掉的，src 恢复原样，dst 删掉，报是哪个文件。"""
    last = None
    for i in range(PURGE_RENAME_TRIES):
        try:
            os.rename(src, dst)
            return
        except OSError as e:
            last = e
            if getattr(e, "errno", None) == 18:  # 不在同一个盘：重试也没用，直接复制
                break
            if i + 1 < PURGE_RENAME_TRIES:
                time.sleep(1)
    if on_copy:  # 要整个复制了（可能很久）：让调用方在进度里说一声
        on_copy()
    try:
        if os.path.isdir(src) and not os.path.islink(src):
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)
    except (OSError, shutil.Error) as e:
        if os.path.lexists(dst):
            _rmtree_quiet(dst)
        raise CamError(purge_busy_message(src, last or e))
    try:
        if os.path.isdir(src) and not os.path.islink(src):
            if sys.version_info >= (3, 12):
                shutil.rmtree(src, onexc=_force_rm)
            else:
                shutil.rmtree(src, onerror=_force_rm)
        else:
            _force_rm(os.unlink, src)
    except OSError as e:
        stuck = getattr(e, "filename", None) or src
        try:
            _copy_over(dst, src)  # 补回已经删掉的
        except (OSError, shutil.Error):
            raise CamError(f"删 {short_path(stuck)} 时被拒绝（{e.strerror or e}），已经删掉的没能全补回去：完整的一份在 {dst}，"
                           f"把里面的复制回 {short_path(src)} 就行（缺的补上）")
        _rmtree_quiet(dst)
        raise CamError(f"{short_path(stuck)} 被别的程序锁着，删不掉（{e.strerror or e}）。已经把删掉的补回去了，原来的配置原样没动。"
                       "多半是 Claude 桌面版、编辑器里的 Claude 插件（VS Code / JetBrains）、正在跑的 claude，或者杀毒软件：先把它们都退出，"
                       "等一两分钟再试；还不行就重启电脑后先做这一步")


def purge_busy_message(src, e):
    if getattr(e, "errno", None) == 18:  # EXDEV：不在同一个盘
        return (f"没法把 {short_path(src)} 整个搬走：cam 的数据目录和它不在同一个盘上。这次什么都没改；"
                f"要彻底清理的话自己把它挪到别处（相当于重装）")
    return (f"没法把 {short_path(src)} 整个搬走（{e.strerror or e}）：多半是有程序正开着里面的文件——Claude 桌面版、"
            f"编辑器里的 Claude 插件（VS Code / JetBrains）、正在跑的 claude，或者杀毒软件正在扫描。先把它们都退出再试。这次什么都没改")


def _copy_over(src, dst):
    """把 src 复制到 dst（文件或整个目录），已有的同名文件用 src 的盖掉（只读的先去掉只读），dst 里别的东西不删。"""
    def one(s, d):
        if os.path.exists(d) and not os.access(d, os.W_OK):
            os.chmod(d, os.stat(d).st_mode | 0o600)
        return shutil.copy2(s, d)
    if os.path.isdir(src):
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True, copy_function=one)
    else:
        one(src, dst)


def env_purge_view(store, wait=None, sizes_only=False):
    """面板“彻底清理”要先给人看的：会移走哪些（多大），还会清掉别处的哪些中转设置（哪几项要管理员确认），
    有没有能恢复的上一次，有没有 claude 在跑（"running" 几个、"procs" 是哪几个，见 env_purge_running）。wait：量大小最多等几秒（默认 SIZE_WAIT），没量完的大小是 None、"sizing" 为真。
    sizes_only：只回大小那几样（"move"、"backups"、"sizing"），面板等大小量完时隔两秒问一次用，不重查别的。"""
    wait = SIZE_WAIT if wait is None else wait
    end = time.monotonic() + wait
    targets = [p for p, _ in purge_targets()]
    backups = env_purge_backups(store)  # 以前留下的备份：几份、多大（确认框里可以勾“同时删掉”，也可以单独删）
    # 大小限时量：整份配置、每一份备份都可能是几个 GB、几万个文件，Windows 上逐个量要很久。到时没量完的先空着
    # （"sizing": true，面板写“正在量大小”，过一会儿再问），不让整张清单等它。先让它们量着，同时查别的
    items = [(p, None) for p in targets] + [(d, _backup_stamp(d)) for d, _ in backups]
    sizes_soon(items, 0)
    rest = {}
    if not sizes_only:
        last = next(((d, m) for d, m in backups if not (m or {}).get("restored_at")), None)
        procs = running_claude_processes()
        rest = {"env": [{"text": f["text"], "admin": needs_admin(f)} for f in purge_env_items()],
                "keychain": use_keychain() and keychain_exists(), "keychain_key": bool(keychain_has(KEYCHAIN_API_KEY)),
                "restore_at": (last[1] or {}).get("at") if last else None,
                **env_purge_running(procs)}
    sizes = sizes_soon(items, max(0, end - time.monotonic()))
    tsz, bsz = sizes[:len(targets)], sizes[len(targets):]
    move = [{"path": short_path(p), "size": None if n is None else human_size(n)} for p, n in zip(targets, tsz)]
    return {"move": move, **rest, "sizing": any(n is None for n in sizes),
            "backups": {"count": len(backups), "size": None if any(n is None for n in bsz) else human_size(sum(bsz))}}


def _backup_stamp(d):
    """一份彻底清理的备份变没变过的记号：目录和它的 purge.json 的修改时间（恢复、删除会动到）。"""
    out = []
    for p in (d, os.path.join(d, "purge.json")):
        try:
            out.append(os.lstat(p).st_mtime_ns)
        except OSError:
            out.append(0)
    return tuple(out)


def env_purge(store, force=False, prog=None):
    """彻底清理（面板用，同 cam env clean --purge --apply -y）：先把当前登录存进 cam，再把整个 Claude Code 配置移进备份目录。返回备份目录。
    prog 给了就把每一步记进去（ENV_PURGE_STEPS）。"""
    prog = prog or NO_PROGRESS
    procs = running_claude_processes()
    if claude_may_be_running(procs) and not force:
        raise CamError(running_block(procs) + "：先退出所有 claude 再彻底清理，不然它们会把配置又写回来")
    kc = None
    if use_keychain():
        kc = keychain_read()
        if not kc and keychain_exists():
            raise CamError("钥匙串里有 Claude Code 的登录，但读取失败（被拒绝或超时）。为了不丢掉最新的登录，这次什么都没改")
    kc_key = keychain_read_raw(KEYCHAIN_API_KEY) if keychain_has(KEYCHAIN_API_KEY) else None  # 读不出来（弹窗里点了拒绝）就不删它
    prog.start("save")
    with store.lock():
        data = store.load()
        snapshot_live(store, data)  # 先把当前账号的最新 token 存好，以后 cam switch 能切回来
        store.save(data)
    prog.finish("save")
    return _env_purge_move(store, kc, prog, kc_key)


def env_purge_backups(store):
    """彻底清理留下的备份，新的在前：[(目录, 记录)]。老版本留下的（目录名只有时间、没有 purge.json）也认。"""
    root = os.path.join(store.root, "env-backups")
    out = []
    try:
        names = sorted(os.listdir(root), reverse=True)
    except OSError:
        return out
    for n in names:
        d = os.path.join(root, n)
        if n.endswith("-fix") or not os.path.isdir(d):
            continue
        m = _read_json_quiet(os.path.join(d, "purge.json"))
        if m or os.path.lexists(os.path.join(d, "claude-config")) or os.path.lexists(os.path.join(d, "claude.json")):
            out.append((d, m))
    return out


def purge_backup_size(store):
    """彻底清理留下的备份一共几份、多大：{"count", "bytes", "size"}。每次彻底清理都把整个配置搬进去、一直留着，
    会话记录多的话一份就是几个 GB。"""
    dirs = [d for d, _ in env_purge_backups(store)]
    total = sum(path_size(d) for d in dirs)
    return {"count": len(dirs), "bytes": total, "size": human_size(total)}


@_sizes_paused
def env_purge_drop_backups(store, keep=()):
    """把彻底清理留下的备份删掉（删了恢复不了）：env-backups 里每一份彻底清理的备份，连同它第二步留的那份 -fix 备份
    （别处的中转设置改之前的样子）。keep 里的目录不删。只删 cam 数据目录 env-backups 正下方、env_purge_backups 认得的真目录，
    是链接的、不在那下面的一律不碰。返回 {"removed": 几份, "freed": 多大, "left": [没删掉的]}。"""
    root = os.path.realpath(os.path.join(store.root, "env-backups"))

    def ours(d):
        return os.path.isdir(d) and not os.path.islink(d) and os.path.dirname(os.path.realpath(d)) == root
    removed, freed, left = 0, 0, []
    keep = {os.path.realpath(k) for k in keep if k}
    for d, m in env_purge_backups(store):
        if os.path.realpath(d) in keep:
            continue
        if not ours(d):
            left.append(short_path(d))
            continue
        size, fb = path_size(d), (m or {}).get("fix_backup")
        _rmtree_quiet(d)
        if os.path.lexists(d):  # 里面有文件被占用，没删干净
            left.append(short_path(d))
            continue
        removed, freed = removed + 1, freed + size
        if fb and str(fb).endswith("-fix") and ours(fb) and os.path.realpath(fb) not in keep:
            freed += path_size(fb)
            _rmtree_quiet(fb)
    return {"removed": removed, "freed": human_size(freed), "left": left}


def env_purge_run(store, force=False, drop_backups=False, keep_backup=True, prog=None):
    """面板的“确认彻底清理”：env_purge，再按勾选的删备份。drop_backups：把以前留下的备份删掉；keep_backup=False：这次的也不留
    （搬进备份目录的配置、第二步的备份都删掉，恢复不了；当前登录已经先存进 cam 了）。
    返回 {"backup": 备份目录或 None, "done", "failed", "dropped": {...} 或 None, "kept_backup"}。"""
    prog = prog or NO_PROGRESS
    if drop_backups or not keep_backup:
        prog.add("drop", "删掉备份" if keep_backup else "删掉备份（这次的也不留）", rank=3)
    dest = env_purge(store, force, prog)
    res = {"backup": dest, **purge_env_result(dest), "dropped": None, "kept_backup": True}
    if drop_backups or not keep_backup:
        prog.start("drop")
        res["dropped"] = env_purge_drop_backups(store, keep=(dest,) if keep_backup else ())
        prog.finish("drop", not res["dropped"]["left"], "有几份没删干净")
    if not keep_backup:
        res["kept_backup"] = os.path.lexists(dest)  # 删不掉（文件被占用）时那一份还在
        if not res["kept_backup"]:
            res["backup"] = None
    return res


@_sizes_paused
def env_purge_restore(store, force=False):
    """把最近一次彻底清理移走的放回去，第二步清掉的中转设置也改回去（env_fix_undo 那一次）。现在那份（清理后新生成的）不删，
    改名留着（加 .before-restore-时间）。返回 {"restored": [...], "kept": [...], "failed": [...], "notes": [...], "backup"}。"""
    procs = running_claude_processes()
    if claude_may_be_running(procs) and not force:
        raise CamError(running_block(procs) + "：先退出所有 claude 再恢复")
    last = next(((d, m) for d, m in env_purge_backups(store) if not (m or {}).get("restored_at")), None)
    if not last:
        raise CamError("没有可以恢复的彻底清理（cam env clean --purge 移走的配置都在 cam 数据目录的 env-backups 里）")
    d, m = last
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    restored, kept = [], []
    pairs = [(os.path.join(d, n), p) for p, n in (m or {}).get("moved") or []] or [  # 老版本的 purge.json 只记了这两样
        (os.path.join(d, "claude-config"), (m or {}).get("config_dir") or claude_config_dir()),
        (os.path.join(d, "claude.json"), (m or {}).get("claude_json") or claude_json_file())]
    for src, dst in pairs:
        if not os.path.lexists(src):
            continue
        with contextlib.suppress(OSError):  # 原来所在的文件夹后来没了（浏览器卸了这类）：先建回来
            os.makedirs(os.path.dirname(dst), exist_ok=True)
        # 同样只用改名；现在那份挪不开（有文件被占用），或者备份搬不回去，就把备份里的复制回去：缺的补上、同名的用备份盖掉，
        # 不删任何东西，备份留着
        if os.path.lexists(dst):
            aside = f"{dst}.before-restore-{stamp}"
            try:
                os.rename(dst, aside)
                kept.append(short_path(aside))
            except OSError:
                _copy_over(src, dst)
                restored.append(f"{short_path(dst)}（有文件被占用，没法整个换：把备份里的复制回去了，备份留着）")
                continue
        try:
            os.rename(src, dst)
            restored.append(short_path(dst))
        except OSError:
            _copy_over(src, dst)
            restored.append(f"{short_path(dst)}（复制回去的，备份留着）")
    kc = _read_json_quiet(os.path.join(d, "keychain.json"))
    if kc and use_keychain():
        cur = keychain_read()
        if cur:
            write_json_atomic(os.path.join(d, f"keychain-before-restore-{stamp}.json"), cur, private=True)
        keychain_write(kc)
        restored.append("钥匙串里的 Claude Code 登录")
    kk = _read_json_quiet(os.path.join(d, PURGE_KEY_FILE))
    if kk.get("service") == KEYCHAIN_API_KEY and isinstance(kk.get("value"), str) and kk["value"] and use_keychain():
        keychain_write_raw(KEYCHAIN_API_KEY, kk["value"])
        restored.append(f"钥匙串里的“{KEYCHAIN_API_KEY}”（用 API Key 登录时存的那一条）")
    failed, notes = [], []
    fb = (m or {}).get("fix_backup")
    if fb and os.path.isdir(fb):  # 第二步清掉的中转设置也改回去
        try:
            r = env_fix_undo(store, fb)
            restored += r["restored"]
            failed, notes = r["failed"], r["notes"]
        except CamError:
            pass  # 已经撤销过了（点过“撤销上次清理”）
        if failed:
            notes.append("没改回去的几项可以再点“撤销上次清理”（cam env fix --undo）")
    m = dict(m or {"at": None}, restored_at=now_iso())
    write_json_atomic(os.path.join(d, "purge.json"), m, private=True)
    return {"restored": restored, "kept": kept, "failed": failed, "notes": notes, "backup": d}


# ---- 面板的 Claude Code 版本卡片：装的哪份、什么版本，官方最新版本（几个小时查一次）；一键 claude update

CLAUDE_VER_FILE = "claude-version.json"
CLAUDE_VER_TTL = 6 * 3600


def claude_version_info(store, refresh=False):
    """{"installed": {"path", "kind", "version"} 或 None, "latest": {"channel", "version", "checked_at"} 或 None, "outdated",
    "can_update", "advice"}。装的版本按程序文件的修改时间缓存（不用每次都跑 claude --version）；最新版本 CLAUDE_VER_TTL 内查过就不再联网
    （refresh 时现查），查不到就用上次的。只看实际运行的那份（PATH 里第一个）。"""
    path = os.path.join(store.root, CLAUDE_VER_FILE)
    cache = _read_json_quiet(path)
    found = claude_installs()
    inst = None
    if found:
        p, real, kind = found[0]
        try:
            mt = os.path.getmtime(real)
        except OSError:
            mt = 0
        old = cache.get("installed") or {}
        if old.get("real") == real and old.get("mtime") == mt and old.get("version"):
            ver = old["version"]
        else:
            m = re.search(r"\d+\.\d+\.\d+", claude_version(p) or "")
            ver = m.group(0) if m else None
        inst = {"path": p, "real": real, "kind": kind, "version": ver, "mtime": mt}
    # 最新版本按这份是怎么装的去查（update_source）：npm 装的和 npm 源比，不然会一直提示一个 claude update 升不到的版本。
    # 换了安装方式或渠道，上次查的就不算数了
    src = update_source(found[0] if found else None)
    latest = cache.get("latest")
    if latest and (latest.get("source") or "官方安装器", latest.get("channel")) != src:
        latest = None
    if refresh or not latest or time.time() - float(latest.get("checked_ts") or 0) > CLAUDE_VER_TTL:
        got = _quiet(lambda: latest_claude_version(inst=found[0] if found else None))[0]
        if got:
            latest = {"channel": got[0], "version": got[1], "source": got[2], "checked_at": now_iso(), "checked_ts": time.time()}
            if got[2] == "npm":  # npm 上的常常晚几个版本：顺带看一眼官方安装器到哪了，落后时告诉用户怎么换
                nat = _quiet(lambda: latest_claude_version(inst=found[0], source="官方安装器"))[0]
                latest["native"] = nat[1] if nat else None
    with contextlib.suppress(OSError):
        write_json_atomic(path, {"installed": inst, "latest": latest})
    v_in = _version_key((inst or {}).get("version"))
    v_new = _version_key((latest or {}).get("version"))
    v_nat = _version_key((latest or {}).get("native"))
    outdated = bool(v_in and v_new and v_new > v_in)
    can = bool(inst and inst["kind"] in ("原生", "npm", "npm（本地）"))
    advice = ""
    if outdated and not can:
        advice = (brew_upgrade_cmd(found[0]) if inst["kind"] == "Homebrew"
                  else "这份 claude 不是官方安装器或 npm 装的，先确认它是什么；要装官方的运行 cam env install")
    elif inst and latest and latest.get("source") == "npm" and v_nat and v_nat > max(v_new or v_nat, v_in or v_nat):
        # npm 上还没有、官方安装器已经有的版本：claude update 升不到，不算“有新版本”，只说清楚怎么拿到
        advice = (f"npm 上的 {latest['channel']} 现在是 {latest['version']}，官方安装器已经到 {latest['native']}：npm 装的用 claude update 升不到它，"
                  "过几天 npm 会跟上。想现在就用：终端里运行 claude install 换成官方原生版，换完运行 cam env fix 看看有没有多出来的一份")
    return {"installed": {k: inst[k] for k in ("path", "kind", "version")} if inst else None,
            "latest": {k: latest.get(k) for k in ("channel", "version", "source", "native", "checked_at")} if latest else None,
            "outdated": outdated, "can_update": outdated and can, "advice": advice}


def update_locks_running_exe():
    """升级换不了正在运行的程序文件：Windows 锁着在跑的 claude.exe，开着别的 Claude Code 时 claude update 会失败
    （“claude.exe in use”），硬换（改名挪开再放新的）失败时还会把 claude.exe 弄丢。测试里换成 True 模拟 Windows。"""
    return IS_WIN


def running_session_names(procs):
    """在跑的 Claude Code 按项目名列出来（升级前告诉用户要关哪几个）。列不出来就是空的。"""
    try:
        return [r.get("project") or f"pid {r['pid']}" for r in _session_rows(procs, None, detail=True)]
    except Exception:  # noqa: BLE001  列不出名字不影响升级
        return []


def names_text(names, n=None):
    """“（cam、shifen，另外 2 个）”：最多写 5 个名字，n 是一共几个；一个名字都没有时是空的。"""
    if not names:
        return ""
    rest = max(len(names), n or 0) - min(len(names), 5)
    return "（" + "、".join(names[:5]) + (f"，另外 {rest} 个" if rest > 0 else "") + "）"


def lost_claude_exe():
    """Windows 上升级换到一半失败：Claude Code 自己的升级先把 claude.exe 改名成 claude.exe.old.<时间> 挪开，新的没放进去，
    目录里只剩 .old、没有 claude.exe，之后 claude 打不开。返回 [(目录, 最新的那个 .old)]。看官方安装器的 ~/.local/bin
    和 npm 装的包里的 bin。"""
    dirs = [os.path.join(home(), ".local", "bin")]
    for p, _, kind in claude_installs():
        if kind == "npm":
            dirs.append(os.path.join(os.path.dirname(p), "node_modules", "@anthropic-ai", "claude-code", "bin"))
    out = []
    for d in dict.fromkeys(dirs):
        try:
            olds = [os.path.join(d, n) for n in os.listdir(d) if n.lower().startswith("claude.exe.old")]
        except OSError:
            continue
        if olds and not os.path.exists(os.path.join(d, "claude.exe")):
            out.append((d, max(olds, key=_mtime)))
    return out


def lost_exe_findings():
    return [_finding("bad", f"上次升级没装完：{short_path(d)} 里的 claude.exe 不见了，只剩旧的 {os.path.basename(old)}，claude 打不开",
                     f'先关掉所有 Claude Code，在 PowerShell 里运行 Copy-Item "{old}" "{os.path.join(d, "claude.exe")}" 把旧的放回去，'
                     "再运行 claude update 升级")
            for d, old in lost_claude_exe()]


# ---- 面板的“升级”。Windows 上开着别的 Claude Code 时升不了（见 update_locks_running_exe）：先列出在跑的会话，
# 用户点“关掉后自动升级”就记下来（CC_UPDATE_PENDING），cam serve 看到都关了马上升级（claude_update_waiter_step），
# 只升这一次，CC_UPDATE_WAIT 秒没等到就作废；结果记在 CC_UPDATE_RESULT，面板显示，托盘弹一条通知（claude_update_news）
CC_UPDATE_PENDING = "claude-update-pending.json"
CC_UPDATE_RUNNING = "claude-update-running.json"
CC_UPDATE_RESULT = "claude-update-result.json"
CC_UPDATE_WAIT = 2 * 3600
CC_UPDATE_POLL = 15
CC_UPDATE_SHOW = 24 * 3600  # 自动升级的结果在面板上留多久


def _claude_update_now(store, inst):
    """对这份 claude 跑一次 claude update。返回 (成功没有, 说法)。退出码是 0 但版本没变也算没升上去。"""
    before = inst.get("version")
    versions_forget()
    try:
        r = subprocess.run([inst["path"], "update"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=600, stdin=subprocess.DEVNULL, **NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, "claude update 十分钟还没完成，网络可能太慢，稍后再试"
    except OSError as e:
        return False, f"运行不了 {short_path(inst['path'])}：{e}"
    msg = last_line_of(r.stdout, r.stderr)
    lost = lost_claude_exe()
    if lost:
        return False, (f"claude update 没装完，{short_path(lost[0][0])} 里的 claude.exe 不见了（只剩 {os.path.basename(lost[0][1])}）："
                       "运行 cam env fix 看怎么放回去")
    if r.returncode != 0:
        if update_locks_running_exe() and re.search(r"in use|EBUSY|EPERM|locked|being used", msg or "", re.I):
            return False, "claude.exe 正被别的 Claude Code 用着，换不了：把它们都关掉再升级"
        return False, f"claude update 没成功：{msg or f'退出码 {r.returncode}'}"
    info = claude_version_info(store)
    if info["outdated"] and before and (info["installed"] or {}).get("version") == before:
        return False, f"claude update 跑完了，版本还是 {before}：{msg or '没有输出'}"
    return True, msg or "升级完成"


def claude_update_run(store, when_closed=False, cancel=False):
    """面板的“升级”：对实际运行的那份跑 claude update（官方安装器和 npm 装的都认这个命令）。返回 {"message", **claude_version_info}。

    Windows 上有别的 Claude Code 在跑时不硬升：返回 {"blocked": True, "sessions": [项目名], "count"}，面板列出来；
    when_closed=True 记下“关掉后自动升级”，cancel=True 取消。别的系统直接升，开着的会话还是旧版本，说一声重开才用上新的。"""
    pend = os.path.join(store.root, CC_UPDATE_PENDING)
    if cancel:
        with contextlib.suppress(OSError):
            os.remove(pend)
        return {"message": "已取消自动升级", **cc_version_view(store)}
    info = claude_version_info(store)
    inst = info["installed"]
    if not inst:
        raise CamError("没找到 Claude Code：运行 cam env install 用官方安装器安装")
    if inst["kind"] not in ("原生", "npm", "npm（本地）"):
        raise CamError(info["advice"] or "这份 claude 不是官方安装器或 npm 装的，没法自动升级")
    procs = running_claude_processes()
    if update_locks_running_exe() and claude_may_be_running(procs):
        if when_closed:
            write_json_atomic(pend, {"at": now_iso(), "ts": time.time(), "from": inst.get("version"),
                                     "to": (info.get("latest") or {}).get("version")})
            return {"message": "好的，把 Claude Code 都关掉后会自动升级（两个小时内有效）", **cc_version_view(store)}
        names = running_session_names(procs) if procs else []
        who = (f"有 {len(procs)} 个 Claude Code 在跑{names_text(names, len(procs))}" if procs
               else "看不出有没有 Claude Code 在跑")
        return {"blocked": True, "known": not isinstance(procs, ProcsUnknown), "count": len(procs), "sessions": names,
                "message": who + "：Windows 上换不了正在用的 claude.exe，要先把它们都关掉（包括 VS Code 里的）", **info}
    ok, msg = _claude_update_now(store, inst)
    if not ok:
        raise CamError(msg)
    with contextlib.suppress(OSError):
        os.remove(pend)
    if procs:
        msg += f"。开着的 {len(procs)} 个会话{names_text(running_session_names(procs), len(procs))}还是旧版本，重开后用新版本"
    return {"message": msg, **cc_version_view(store)}


def _cc_update_result(store, ok, message, version=None):
    with contextlib.suppress(OSError):
        write_json_atomic(os.path.join(store.root, CC_UPDATE_RESULT),
                          {"at": now_iso(), "ok": ok, "message": message, "version": version, "told": False})


def claude_update_waiter_step(store, now=None):
    """cam serve 每 CC_UPDATE_POLL 秒调一次：用户点过“关掉后自动升级”、现在一个 Claude Code 都没在跑，就升级。
    返回这一步做了什么（None 没在等、waiting、expired、done、failed、retry）。几个 cam serve 同时在等时，
    把等待记录改名成“正在升级”的那个进程来升（改名只有一个能成）。升到一半又有人打开了 Claude Code 就放回去，下次都关了再试。"""
    pend = os.path.join(store.root, CC_UPDATE_PENDING)
    p = _read_json_quiet(pend)
    if not p:
        return None
    now = time.time() if now is None else now
    if now - float(p.get("ts") or 0) > CC_UPDATE_WAIT:
        with contextlib.suppress(OSError):
            os.remove(pend)
        _cc_update_result(store, False, "两个小时里没等到 Claude Code 都关掉，自动升级取消了；要升级再点一次")
        return "expired"
    if claude_may_be_running(running_claude_processes()):
        return "waiting"
    run = os.path.join(store.root, CC_UPDATE_RUNNING)
    try:
        os.replace(pend, run)
    except OSError:
        return None
    try:
        inst = claude_version_info(store)["installed"]
        if not inst or inst["kind"] not in ("原生", "npm", "npm（本地）"):
            ok, msg = False, "没找到官方装的 Claude Code，没法自动升级"
        else:
            with SERVE_BUSY.hold():  # 升级的半路上不让“代码换了”的重启把进程换掉
                ok, msg = _claude_update_now(store, inst)
        if not ok and claude_may_be_running(running_claude_processes()) and not lost_claude_exe():
            with contextlib.suppress(OSError):
                write_json_atomic(pend, p)
            return "retry"
        ver = (claude_version_info(store)["installed"] or {}).get("version")
        _cc_update_result(store, ok, msg, ver if ok else None)
        return "done" if ok else "failed"
    finally:
        with contextlib.suppress(OSError):
            os.remove(run)


def claude_update_waiter(store):
    """cam serve 的后台线程：没在等的时候只看一眼文件在不在。"""
    while True:
        try:
            claude_update_waiter_step(store)
        except Exception:  # noqa: BLE001
            bg_log(store, "cam serve", "关掉后自动升级出错：" + exc_brief())
        time.sleep(CC_UPDATE_POLL)


def claude_update_state(store, now=None):
    """面板版本卡片上的自动升级状态：{"pending": {since, until, count, sessions} 或 None, "updating", "last_auto": 最近一天的结果或 None}。"""
    now = time.time() if now is None else now
    out = {"pending": None, "updating": False, "last_auto": None}
    p = _read_json_quiet(os.path.join(store.root, CC_UPDATE_PENDING))
    if p:
        procs = running_claude_processes()
        out["pending"] = {"since": p.get("at"), "until": dt.datetime.fromtimestamp(float(p.get("ts") or now) + CC_UPDATE_WAIT,
                                                                                    dt.timezone.utc).replace(microsecond=0).isoformat(),
                          "count": len(procs), "known": not isinstance(procs, ProcsUnknown),
                          "sessions": running_session_names(procs) if procs else []}
    run = os.path.join(store.root, CC_UPDATE_RUNNING)
    out["updating"] = os.path.exists(run) and now - _mtime(run) < 900
    r = _read_json_quiet(os.path.join(store.root, CC_UPDATE_RESULT))
    t = parse_iso(r.get("at")) if r else None
    if t and now - t.timestamp() < CC_UPDATE_SHOW:
        out["last_auto"] = {k: r.get(k) for k in ("at", "ok", "message", "version")}
    return out


def cc_version_view(store, refresh=False):
    """GET /api/claude-version：版本卡片（claude_version_info）加上自动升级的状态（claude_update_state）。"""
    return {**claude_version_info(store, refresh=refresh), **claude_update_state(store)}


def claude_update_news(store):
    """自动升级的结果还没通知过的：[(标题, 正文)]，取了就记成通知过（Windows 托盘每分钟取一次弹出来）。"""
    path = os.path.join(store.root, CC_UPDATE_RESULT)
    r = _read_json_quiet(path)
    if not r or r.get("told"):
        return []
    r["told"] = True
    try:
        write_json_atomic(path, r)
    except OSError:
        return []
    if r.get("ok"):
        return [(f"Claude Code 已升级到 {r.get('version') or '新版本'}", "重新打开 Claude Code 窗口就是新版本")]
    return [("Claude Code 没升级成", str(r.get("message") or ""))]


def print_env_plan(plan):
    print(color("本机 Claude Code 的配置和安装：第三方中转、API Key 这类设置在哪、装了几份、版本、缓存（只提示，不打分）", "d"))
    tag = lambda f: color("  [要管理员确认]", "y") if needs_admin(f) else ""  # noqa: E731
    if plan["fix"]:
        print("\n" + color(f"可以一键清理的（{len(plan['fix'])} 项）：", "b"))
        for n, f in enumerate(plan["fix"], 1):
            print(f"  {n}. {f['text']}{tag(f)}")
            if f.get("advice"):
                print(color(f"     → {f['advice']}", "d"))
    if plan.get("optional"):
        corp = "、可能是公司 IT 下发的托管设置" if any(needs_admin(f) and f["fix"]["type"] == "json_key" for f in plan["optional"]) else ""
        print("\n" + color(f"默认不动的（{len(plan['optional'])} 项：官方支持的用法{corp}；想用订阅账号切号就加 --all 一起清理）：", "b"))
        for f in plan["optional"]:
            print(f"  · {f['text']}{tag(f)}")
            if f.get("advice"):
                print(color(f"     → {f['advice']}", "d"))
    if plan["manual"]:
        print("\n" + color(f"要你自己处理的（{len(plan['manual'])} 项）：", "b"))
        for f in plan["manual"]:
            print(f"  · {f['text']}")
            if f.get("advice"):
                print(color(f"     → {f['advice']}", "d"))
    if not plan["fix"] and not plan["manual"] and not plan.get("optional"):
        print(color("✓ 没有第三方中转、API Key 这类设置，也只装了一份 Claude Code，不用清理", "g"))
    if (plan["running"] is None or plan["running"]) and any(f["fix"]["type"] in ENV_FIX_SLOW for f in plan["fix"] + plan.get("optional", [])):
        who = "看不出有没有 claude 在运行" if plan["running"] is None else f"有 {plan['running']} 个 claude 在运行"
        print(color(f"\n{who}：卸载、升级、清缓存这几项先跳过（确认都退出了可以加 --force 照做），别的照常改", "y"))


DEFAULTS_TITLE = "Claude Code 默认开着的"
DEFAULTS_NOTE = "不是问题，不算分，和登录、切号没关系；知道有这回事就行，想关的可以关"


def print_env_defaults(plan, hint=True):
    """“Claude Code 默认开着的”那一组：每条现在开着没有、想关怎么关。能让 cam 关的标出来，hint 时末尾说一句怎么关。"""
    items = plan.get("defaults") or []
    if not items:
        return
    print("\n" + color(f"{DEFAULTS_TITLE}（{len(items)} 项：{DEFAULTS_NOTE}）：", "b"))
    for f in items:
        mark = color("  [可以一键关]", "y") if f["fix"] else ""
        print(f"  · {f['text']}{mark}")
        if f.get("advice"):
            print(color(f"     → {f['advice']}", "d"))
    n = sum(1 for f in items if f["fix"])
    if hint and n:
        print(color(f"\n标着“可以一键关”的 {n} 项：cam env fix --defaults（只关这几项，不做上面的清理；改前备份，--undo 能改回去）", "d"))


def cmd_env_fix(store, args):
    """一键清理本机 Claude Code 的环境：第三方中转、API Key 这类设置，多装的几份，旧版本，缓存。默认只列出来；
    交互终端里问一句再改，--apply 直接改。改之前都备份，--undo 改回去。"""
    if args.undo:
        r = env_fix_undo(store)
        for x in r["restored"]:
            print(color("✓ ", "g") + f"改回去了：{x}")
        for x in r["failed"]:
            print(color("✗ ", "r") + f"没改回去：{x['text']}（{x['error']}）")
        for x in r["notes"]:
            print(color("· ", "d") + x)
        print(f"用的是 {r['backup']} 里的备份。新开一个终端、正在跑的 claude 重开后生效")
        return 1 if r["failed"] else 0
    latest = None if args.offline else _quiet(latest_claude_version)[0]
    plan = env_fix_plan(latest)
    if args.json:
        print(json.dumps(env_plan_view(store, plan), ensure_ascii=False, indent=2))
        return 0
    if args.check:  # 给安装脚本用：有可以一键清理的就退出码 1
        print(len(plan["fix"]))
        return 1 if plan["fix"] else 0
    if args.defaults:  # 只管“Claude Code 默认开着的”那一组，不做清理
        todo = [f for f in plan["defaults"] if f["fix"]]
        print_env_defaults(plan, hint=False)
        if not todo:
            print(color("\n这一组里现在没有能一键关的（已经关了，或者只是说明）", "d"))
            return 0
        if not args.apply and not confirm(f"\n把标着“可以一键关”的 {len(todo)} 项关掉吗？改之前会先备份，cam env fix --undo 能改回去"):
            print(color("\n没有改任何东西。要关就运行 cam env fix --defaults --apply", "y"))
            return 0
        res = env_fix_apply(store, plan, only="defaults")
        print()
        for x in res["done"]:
            print(color("✓ ", "g") + x)
        for x in res["failed"]:
            print(color("✗ ", "r") + f"{x['text']}：{x['error']}")
        if res["backup"]:
            print(color(f"\n改之前的样子备份在 {res['backup']}，要改回去：cam env fix --undo", "d"))
        for x in res["next"]:
            print(color("→ ", "y") + x)
        return 1 if res["failed"] else 0
    print_env_plan(plan)
    # “Claude Code 默认开着的”那一组放在最后说：清理问完、做完之后（放前面的话“现在清理吗”像是也在问它们）
    code = _cmd_env_fix_clean(store, args, plan)
    print_env_defaults({"defaults": default_findings()})  # 重新看一遍：清理可能刚去掉了其中一项的设置（比如 DISABLE_AUTOUPDATER）
    return code


def _cmd_env_fix_clean(store, args, plan):
    if not plan["fix"] and not (args.all and plan.get("optional")):
        if plan.get("optional") and not args.all:
            print(color("\n默认要清理的没有。官方支持的那几项想去掉的话：cam env fix --all", "d"))
        return 0
    if not args.apply:
        if not confirm("\n现在清理吗？改之前会先备份，cam env fix --undo 能改回去"):
            print(color("\n没有改任何东西。要清理就运行 cam env fix --apply", "y"))
            return 0
    n_admin = sum(needs_admin(f) for f in plan["fix"] + (plan.get("optional") or [] if args.all else []))
    if n_admin:
        print(color(f"\n有 {n_admin} 项要管理员权限：Windows 会弹一次“是否允许此应用对你的设备进行更改”，点“是”", "y"))
    res = env_fix_apply(store, plan, force=args.force, optional=args.all)
    print()
    for x in res["done"]:
        print(color("✓ 已处理：", "g") + x)
    for x in res["skipped"]:
        print(color("· 先跳过（有 claude 在运行）：", "y") + x)
    for x in res["failed"]:
        print(color("✗ ", "r") + f"{x['text']}：{x['error']}")
    if res["backup"]:
        print(color(f"\n改之前的样子备份在 {res['backup']}，要改回去：cam env fix --undo", "d"))
    for x in res["next"]:
        print(color("→ ", "y") + x)
    return 1 if res["failed"] else 0


def needs_admin(f):
    """这一项改的时候要不要管理员权限（Windows 上会弹窗确认）。"""
    fx = f.get("fix") or {}
    return bool(fx.get("system") or fx.get("admin"))


def env_plan_view(store, plan):
    """给面板的：每条只带文字、怎么办、扣几分，不带路径以外的任何值；还有没有能撤销的备份。"""
    def one(f):
        return {"level": f["level"], "text": f["text"], "advice": f.get("advice") or "",
                "slow": bool(f.get("fix")) and f["fix"]["type"] in ENV_FIX_SLOW, "admin": needs_admin(f)}
    undo = next((m.get("at") for _, m in env_fix_backups(store) if not m.get("undone_at")), None)
    return {"fix": [one(f) for f in plan["fix"]], "optional": [one(f) for f in plan.get("optional") or []],
            "manual": [one(f) for f in plan["manual"]], "running": plan["running"], "undo_at": undo,
            "digest": plan["digest"], "digest_optional": plan["digest_optional"],
            "defaults": [{"key": f["key"], "on": f["on"], "text": f["text"], "advice": f.get("advice") or "", "fixable": bool(f["fix"])}
                         for f in plan.get("defaults") or []],
            "digest_defaults": plan.get("digest_defaults") or ""}


def cmd_env_clean(store, args):
    """分层清理。默认只预演；--apply 才执行。会话记录、设置、CLAUDE.md、插件和 cam 自己的数据永远不动（--purge、--all 除外）。"""
    if getattr(args, "wipe_all", False):
        if args.restore or args.purge or args.logout or getattr(args, "drop_backups", False) or getattr(args, "no_backup", False):
            raise CamError("--all 单独用（它已经包括彻底清理）；要恢复用 cam env clean --restore")
        return cmd_env_wipe(store, args)
    if getattr(args, "check", False):
        raise CamError("--check 要和 --all 一起用")
    if args.restore:
        r = env_purge_restore(store, force=args.force)
        for x in r["restored"]:
            print(color("✓ ", "g") + f"放回去了：{x}")
        for x in r["kept"]:
            print(color("· ", "d") + f"清理后新生成的那份改名留着：{x}")
        for x in r["failed"]:
            print(color("✗ ", "r") + f"没改回去：{x['text']}（{x['error']}）")
        for x in r["notes"]:
            print(color("· ", "d") + x)
        print("新开一个终端再用 claude；当前登录是彻底清理前的那个号")
        return
    drop, no_backup = getattr(args, "drop_backups", False), getattr(args, "no_backup", False)
    if no_backup and not args.purge:
        raise CamError("--no-backup 要和 --purge 一起用")
    if drop and not args.purge:  # 只删以前彻底清理留下的备份，不清理
        b = purge_backup_size(store)
        if not b["count"]:
            print("没有彻底清理留下的备份。")
            return
        print(f"将删除以前彻底清理留下的 {b['count']} 份备份（共 {b['size']}），删了恢复不了：")
        for d, _ in env_purge_backups(store):
            print(f"  {d}")
        if not args.apply:
            print(color("\n这只是预演，加 --apply 才会执行。", "y"))
            return
        if not args.yes:
            if not sys.stdin.isatty():
                raise CamError("非交互环境请加 -y 确认")
            if not confirm("确定删除这些备份？删了恢复不了"):
                print("已取消")
                return
        r = env_purge_drop_backups(store)
        print(color(f"✓ 已删除 {r['removed']} 份备份，腾出 {r['freed']}", "g"))
        for x in r["left"]:
            print(color("✗ ", "r") + f"没删掉（里面有文件被占用）：{x}")
        return
    cfg = claude_config_dir()
    cache = [os.path.join(cfg, n) for n in CACHE_ITEMS if os.path.lexists(os.path.join(cfg, n))]
    if args.purge:
        root_real = os.path.realpath(store.root)
        if root_real == os.path.realpath(cfg) or root_real.startswith(os.path.realpath(cfg) + os.sep):
            raise CamError(f"cam 的数据目录 {store.root} 在 {cfg} 里面，不能整体移走")
        print("将把整个 Claude Code 配置直接删除（--no-backup：不留备份，恢复不了）：" if no_backup
              else "将把整个 Claude Code 配置移到备份目录（不删除，随时可以移回来）：")
        for p, _ in purge_targets():
            print(f"  {p}（{human_size(path_size(p))}）")
        if use_keychain():
            print("  钥匙串里的 Claude Code 登录（内容先存进备份）")
        if keychain_has(KEYCHAIN_API_KEY):
            print(f"  钥匙串里的“{KEYCHAIN_API_KEY}”（用 API Key 登录时存的那一条，内容先存进备份）")
        print("包括会话记录、项目设置、CLAUDE.md、插件——相当于全新安装。已保存的账号凭据会先存进 cam，以后能切回来。")
        env_items = purge_env_items()
        if env_items:
            print("\n还会清掉别处的这些设置（先备份，--restore 时一起改回去）：")
            for f in env_items:
                print(f"  · {f['text']}" + (color("  [要管理员确认]", "y") if needs_admin(f) else ""))
            if any(needs_admin(f) for f in env_items):
                print(color("  要管理员权限的几项：Windows 会弹一次“是否允许此应用对你的设备进行更改”，点“是”", "y"))
        if drop:
            b = purge_backup_size(store)
            print(f"\n还会删掉以前彻底清理留下的 {b['count']} 份备份（共 {b['size']}），删了恢复不了。" if b["count"]
                  else "\n没有以前留下的备份要删。")
        if no_backup:
            print(color("这次清掉的也不留备份：删了恢复不了，cam env clean --restore 也放不回来。", "y"))
    else:
        print("将删除这些可以重新生成的缓存：" if cache else "没有需要清理的缓存。")
        for p in cache:
            print(f"  {p}（{human_size(path_size(p))}）")
        if args.logout:
            print("将退出 Claude Code 登录：删除凭据" + ("（含钥匙串）" if use_keychain() else "")
                  + "，并去掉 ~/.claude.json 里的 oauthAccount。当前账号的最新凭据会先存进 cam，可以随时切回来。")
        print(color("不会动：会话记录（projects/）、settings.json、CLAUDE.md、commands/agents/skills/plugins、"
                    "~/.claude.json 里的项目配置、cam 的数据目录。", "d"))
    if not args.apply:
        print(color("\n这只是预演，加 --apply 才会执行。", "y"))
        return
    procs = running_claude_processes()
    if procs and not args.force:
        raise CamError(f"有 {len(procs)} 个 claude 进程正在运行，清理可能弄坏它们。请先退出，或加 --force")
    if args.purge and not args.yes:
        if not sys.stdin.isatty():
            raise CamError("非交互环境请加 -y 确认")
        if not confirm("确定要把整个 Claude Code 配置删除、不留备份？恢复不了" if no_backup else "确定要把整个 Claude Code 配置移走？"):
            print("已取消")
            return
    kc = live_keychain_checked() if args.logout or args.purge else None  # 读不出来就删，最新的 refresh token 就没了
    if args.logout or args.purge:
        with store.lock():
            data = store.load()
            snapshot_live(store, data)  # 先把当前账号的最新 token 存好
            store.save(data)
    if args.purge:
        kc_key = keychain_read_raw(KEYCHAIN_API_KEY) if keychain_has(KEYCHAIN_API_KEY) else None
        dest = _env_purge_move(store, kc, kc_key=kc_key)
        print(color(f"✓ 已移到 {dest}", "g"))
        env = purge_env_result(dest)
        for x in env["done"]:
            print(color("✓ 已清理：", "g") + x)
        for x in env["failed"]:
            print(color("✗ ", "r") + f"{x['text']}：{x['error']}")
        if drop or no_backup:  # 删备份：以前留下的，--no-backup 时连这次的
            r = env_purge_drop_backups(store, keep=() if no_backup else (dest,))
            print(color(f"✓ 已删除 {r['removed']} 份备份，腾出 {r['freed']}", "g"))
            for x in r["left"]:
                print(color("✗ ", "r") + f"没删掉（里面有文件被占用）：{x}")
        if no_backup and not os.path.lexists(dest):
            print("  这次没留备份，恢复不了；当前登录已经存进 cam，cam switch 能切回来")
            return
        print("  要恢复：cam env clean --restore（或者自己把里面的 claude-config 移回 " + cfg + "，claude.json 移回 " + claude_json_file() + "）")
        return
    for p in cache:
        remove_path(p)
    if cache:
        print(color(f"✓ 已清理 {len(cache)} 项缓存", "g"))
    if args.logout:
        backup = logout_live(store, "env-logout")
        mark_logged_out(store)
        print(color(f"✓ 已退出登录，退出前的登录状态备份在 {backup}", "g"))
        print("  运行 claude 重新登录，或 cam switch <账号> 切回已保存的账号")


def http_text(url, timeout=8):
    """GET 纯文本。返回 (状态, 文本)；状态 0 表示没连上。"""
    import http.client  # noqa: PLC0415  用到才加载，见文件开头 import 处的说明
    import urllib.request  # noqa: PLC0415
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_state()[0]) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except (urllib.error.URLError, socket.timeout, OSError, http.client.HTTPException, ValueError) as e:
        return 0, f"网络错误：{getattr(e, 'reason', e)}"


# Anthropic 官方公布的支持国家/地区（https://www.anthropic.com/supported-countries，2026-10 抓取），
# ISO 3166-1 alpha-2。名单会变，变了改这里。这里的判断只用来提示，不拦任何操作。
SUPPORTED_REGIONS = set("""
AL DZ AD AO AG AR AM AU AT AZ BS BH BD BB BE BZ BJ BT BO BA BW BR BN BG BF BI CV KH CM CA CF TD CL CO KM CG CD
CR CI HR CY CZ DK DJ DM DO EC EG SV GQ ER EE SZ ET FJ FI FR GA GM GE DE GH GR GD GT GN GW GY HT HN HU IS IN ID
IQ IE IL IT JM JP JO KZ KE KI KW KG LA LV LB LS LR LY LI LT LU MG MW MY MV ML MT MH MR MU MX FM MD MC MN ME MA
MZ NA NR NP NL NZ NI NE NG MK NO OM PK PW PS PA PG PY PE PH PL PT QA RO RW KN LC VC WS SM ST SA SN RS SC SL SG
SK SI SO SB ZA KR SS ES LK SD SR SE CH TW TJ TZ TH TL TG TO TT TN TR TM TV UG UA AE GB US UY UZ VU VA VN ZM ZW
""".split())
# 官方名单写的是国家；这些属地按所属国家看待（美国、英国、法国、荷兰、丹麦、芬兰、挪威、新西兰、澳大利亚）。
# 香港、澳门不是属地，不在名单里就是不支持
REGION_DEPENDENCIES = set("""
PR GU VI AS MP UM GI IM JE GG BM KY FK VG AI MS TC SH IO PN GS RE GP MQ GF YT NC PF PM WF BL MF TF AW CW SX BQ GL FO AX
SJ BV CK NU TK CX CC NF HM
""".split())
REGIONS_CHECKED = "2026-10"  # 上面的名单是哪个月对着官方页面核对的
REGIONS_URL = "https://www.anthropic.com/supported-countries"
# 地区卡上的几条说明（cam regions 也打印）。和 Rust 版 REGION_NOTES 一致（tests/shared/regions.json）
REGION_NOTES = (
    "名单以 Anthropic 官方公布的为准，claude.ai、Claude Code 和 API 用同一份；没在名单里的就是不支持。",
    "支持国家的海外属地（波多黎各、关岛、直布罗陀等）按所属国家算；香港、澳门不在名单里，不支持。",
    "乌克兰在名单里，但被占领的克里米亚、顿涅茨克、卢甘斯克、赫尔松、扎波罗热地区不支持；IP 只能定位到国家，这里分不出来。",
    "2025 年 9 月 4 日起，被不支持地区的公司直接或间接控股超过 50% 的企业也不能用；这是账号层面的，本机查不出来。",
    "Anthropic 按使用者实际所在地判断，不只看出口 IP；这里只看本机能看到的出口，只提醒，不拦任何操作。",
)
REGIONS_UNSUPPORTED = ("CN", "HK", "MO", "RU", "BY", "IR", "KP", "SY", "CU", "VE", "AF", "MM", "YE", "XK")  # 不在名单里的国家和地区
UA_REGION_NOTE = "乌克兰被占领的克里米亚、顿涅茨克、卢甘斯克、赫尔松、扎波罗热地区不在支持范围内；IP 只能定位到国家，这里分不出来。"
# 给提示用的中文名，只收常见的
REGION_NAMES = {"CN": "中国大陆", "HK": "香港", "MO": "澳门", "RU": "俄罗斯", "IR": "伊朗", "KP": "朝鲜", "SY": "叙利亚",
                "CU": "古巴", "BY": "白俄罗斯", "VE": "委内瑞拉", "AF": "阿富汗", "MM": "缅甸", "YE": "也门", "XK": "科索沃",
                "UA": "乌克兰", "T1": "Tor 出口",
                "US": "美国", "JP": "日本", "SG": "新加坡", "TW": "台湾", "KR": "韩国", "GB": "英国", "DE": "德国",
                "FR": "法国", "NL": "荷兰", "CA": "加拿大", "AU": "澳大利亚", "MY": "马来西亚", "TH": "泰国", "VN": "越南",
                "ID": "印尼", "PH": "菲律宾", "IN": "印度", "AE": "阿联酋", "TR": "土耳其"}
REGION_ADVICE = {
    "supported": "出口 IP 这一项没问题。Anthropic 结合 IP 和其他信号综合判断所在地，下面的代理 / VPN、时区、出口变化等就是这些信号里本机能看到的部分。",
    "unsupported": "按 Anthropic 政策这个地区不提供服务，继续使用可能导致账号被限制或封禁。Anthropic 按使用者实际所在地判断，不按出口 IP：人在支持地区的话，多半是代理 / VPN 把出口带到了这里，查一下它的设置。",
    "unknown": "连不上 Cloudflare，判断不了出口地区。检查网络或代理后重新检测。",
}
DOMAIN_REGION_ADVICE = ("Claude Code 的请求发往 api.anthropic.com，续登录走 platform.claude.com，Anthropic 在这几处看到的是各自的出口。"
                        "多半是代理按域名分流了，或者 IPv4 / IPv6 走了不同出口。几个出口都在支持地区就不影响使用；"
                        "同一账号的请求来自不同地区，是常见的风控信号之一。")
DOMAIN_REGION_BAD_ADVICE = ("Claude Code 的请求发往 api.anthropic.com，续登录走 platform.claude.com，这里看到的出口不在支持名单内，"
                            "按 Anthropic 政策这个地区不提供服务。Anthropic 按使用者实际所在地判断：人在支持地区的话，"
                            "多半是代理 / VPN 只接管了一部分地址，查一下它的设置；人在不支持地区的话，风险与出口无关。")


STATUS_URL = os.environ.get("CAM_STATUS_URL", "https://status.anthropic.com/api/v2/status.json")
CF_META_URL = os.environ.get("CAM_CF_META_URL", "https://speed.cloudflare.com/meta")  # 出口 IP 的运营商、城市
IPINFO_URL = os.environ.get("CAM_IPINFO_URL", "https://ipinfo.io/json")  # Cloudflare 的 meta 接口拒绝时退到这里
# 出口 IP 的运营商 / 城市 / 类型。默认顺序 ipapi.is → ipinfo.io → Cloudflare，都可以商用：
#   ipapi.is 免费注册 key 每天 1000 次、带机房 / VPN / Tor 标记，官方写明可商用；不带 key 每天 30 次、不带标记
#   ipinfo.io 免费版可商用但要求注明来源（界面上标“数据：ipinfo.io”），不带类型标记
# ip-api.com 免费接口仅限非商业用途、只有 http，只在设置里选了“ip-api”时才用
IPAPI_IS_URL = os.environ.get("CAM_IPAPI_IS_URL", "https://api.ipapi.is/")
IPAPI_URL = os.environ.get("CAM_IPAPI_URL",
                           "http://ip-api.com/json/?fields=status,countryCode,city,regionName,isp,org,as,mobile,proxy,hosting,query")
ABUSEIPDB_URL = os.environ.get("CAM_ABUSEIPDB_URL", "https://api.abuseipdb.com/api/v2/check")
ABUSEIPDB_TIMEOUT = 4
IP_LOOKUP_MODES = {
    "auto": "自动：ipapi.is → ipinfo.io → Cloudflare（都可以商用）",
    "ip-api": "自动，并优先用 ip-api.com（带机房 / 代理标记；仅限非商业用途，只有 http）",
    "off": "关闭：只查 claude.ai 自己的出口信息和 Anthropic 状态页，不查运营商和 IP 类型",
}
IP_LOOKUP_TITLES = {  # 界面上的短标题和一句话说明，和 Rust 版 health::IP_LOOKUP_TITLES 一致
    "auto": ("自动（推荐）", "ipapi.is → ipinfo.io → Cloudflare，都可以商用"),
    "ip-api": ("加上 ip-api.com", "多一个带机房 / 代理标记的来源；仅限非商业用途，只有 http"),
    "off": ("关闭", "只看出口国家和官方状态，不查运营商和 IP 类型"),
}
LOOKUP_SECRET_ID = "_ip-lookup"  # ipapi.is 的 key、ipinfo 的 token 存在 secrets 目录，不进 accounts.json
META_TTL = int(os.environ.get("CAM_META_TTL", "86400"))  # 出口 IP 没变时，运营商 / 类型 / 注册国多久重查一次（秒）
META_FIELDS = ("asn", "org", "city", "meta_loc", "ip_type", "reg_loc", "meta_source", "meta_at")
STACK_FIELDS = ("v4_ip", "v4_loc", "v6_ip", "v6_loc")
RDAP_URL = os.environ.get("CAM_RDAP_URL", "https://rdap.org/ip/")  # IP 的注册国（原生 / 广播 IP）；空字符串表示不查
CF_TRACE4_URL = os.environ.get("CAM_CF_TRACE4_URL", "https://1.1.1.1/cdn-cgi/trace")  # 只走 IPv4 的出口
CF_TRACE6_URL = os.environ.get("CAM_CF_TRACE6_URL", "https://[2606:4700:4700::1111]/cdn-cgi/trace")  # 只走 IPv6 的出口
# claude.ai 的 trace 没回音时改问 Cloudflare 自己的（同一个出口，看到的一样）；空字符串表示不问
CF_TRACE_URL = os.environ.get("CAM_CF_TRACE_URL", "https://www.cloudflare.com/cdn-cgi/trace")
IP_TYPE_NAMES = {"residential": "家庭 / 公司宽带", "hosting": "机房 / 云服务器", "proxy": "代理 / VPN 出口", "tor": "Tor 出口节点",
                 "mobile": "手机网络", "vpn": "VPN 出口", "residential_proxy": "住宅代理",
                 "datacenter_proxy": "机房代理", "mobile_proxy": "移动代理"}
# 公共 DNS → (名称, 国家)。Google / Cloudflare / Quad9 这类任播的全球都有节点，国家记 None，不拿来判断位置
KNOWN_DNS = {
    "8.8.8.8": ("Google", None), "8.8.4.4": ("Google", None), "2001:4860:4860::8888": ("Google", None),
    "2001:4860:4860::8844": ("Google", None), "1.1.1.1": ("Cloudflare", None), "1.0.0.1": ("Cloudflare", None),
    "2606:4700:4700::1111": ("Cloudflare", None), "2606:4700:4700::1001": ("Cloudflare", None), "9.9.9.9": ("Quad9", None),
    "149.112.112.112": ("Quad9", None), "208.67.222.222": ("OpenDNS", None), "208.67.220.220": ("OpenDNS", None),
    "223.5.5.5": ("阿里 DNS", "CN"), "223.6.6.6": ("阿里 DNS", "CN"), "2400:3200::1": ("阿里 DNS", "CN"),
    "2400:3200:baba::1": ("阿里 DNS", "CN"), "119.29.29.29": ("腾讯 DNSPod", "CN"), "182.254.116.116": ("腾讯 DNSPod", "CN"),
    "114.114.114.114": ("114DNS", "CN"), "114.114.115.115": ("114DNS", "CN"), "180.76.76.76": ("百度 DNS", "CN"),
    "1.2.4.8": ("CNNIC", "CN"), "210.2.4.8": ("CNNIC", "CN"), "168.95.1.1": ("中华电信 HiNet", "TW"),
    "168.95.192.1": ("中华电信 HiNet", "TW"), "168.126.63.1": ("KT", "KR"), "168.126.63.2": ("KT", "KR"),
    "77.88.8.8": ("Yandex", "RU"), "77.88.8.1": ("Yandex", "RU"),
}
# 出口 IP 的运营商名里有这些就当作云服务商 / 机房（不是家庭或公司宽带）
HOSTING_WORDS = ("hosting", "cloud", "data center", "datacenter", "server", "vps", "dedicated", "colocation",
                 "amazon", "aws", "google llc", "google cloud", "microsoft corporation", "azure", "digitalocean", "linode",
                 "akamai", "vultr", "choopa", "ovh", "hetzner", "alibaba", "aliyun", "tencent", "huawei", "oracle", "m247",
                 "datacamp", "leaseweb", "contabo", "scaleway", "upcloud", "hostinger", "psychz", "quadranet",
                 "colocrossing", "zenlayer", "gcore", "g-core", "cloudflare", "packethub", "clouvider", "performive",
                 "bandwagon", "racknerd", "ucloud", "kamatera", "ionos", "fly.io", "oneprovider", "hostpapa")
# Cloudflare 节点代码 → 所在国家（IATA 机场代码，常见的几十个）。用来和出口国家比对：
# 节点在日本、出口 IP 在美国 → 流量通过代理绕了远路，Cloudflare 按真实连接位置选节点
COLO_COUNTRIES = {
    "NRT": "JP", "KIX": "JP", "HND": "JP", "FUK": "JP", "OKA": "JP",
    "HKG": "HK", "TPE": "TW", "ICN": "KR", "GMP": "KR",
    "SIN": "SG", "BKK": "TH", "CGK": "ID", "MNL": "PH", "SGN": "VN", "HAN": "VN",
    "BOM": "IN", "DEL": "IN", "MAA": "IN", "CCU": "IN", "HYD": "IN",
    "KUL": "MY", "PNH": "KH", "RGN": "MM", "CMB": "LK",
    "LAX": "US", "SFO": "US", "SJC": "US", "SEA": "US", "ORD": "US", "IAD": "US",
    "EWR": "US", "MIA": "US", "DFW": "US", "ATL": "US", "DEN": "US", "PHX": "US",
    "IAH": "US", "MSP": "US", "BOS": "US", "CLT": "US", "DTW": "US",
    "YYZ": "CA", "YVR": "CA", "YUL": "CA", "YOW": "CA",
    "LHR": "GB", "MAN": "GB", "EDI": "GB",
    "CDG": "FR", "MRS": "FR", "LYS": "FR",
    "FRA": "DE", "HAM": "DE", "DUS": "DE", "MUC": "DE", "TXL": "DE",
    "AMS": "NL", "ARN": "SE", "HEL": "FI", "WAW": "PL", "CPH": "DK", "OSL": "NO",
    "VIE": "AT", "ZRH": "CH", "MXP": "IT", "FCO": "IT", "LIN": "IT",
    "MAD": "ES", "BCN": "ES", "LIS": "PT", "PRG": "CZ", "BUD": "HU",
    "BRU": "BE", "DUB": "IE", "SOF": "BG", "OTP": "RO", "KBP": "UA",
    "GRU": "BR", "GIG": "BR", "SCL": "CL", "BOG": "CO", "MEX": "MX",
    "EZE": "AR", "LIM": "PE", "UIO": "EC",
    "SYD": "AU", "MEL": "AU", "PER": "AU", "AKL": "NZ",
    "JNB": "ZA", "CPT": "ZA", "NBO": "KE", "LOS": "NG", "ACC": "GH",
    "DXB": "AE", "DOH": "QA", "BAH": "BH", "KWI": "KW", "RUH": "SA", "JED": "SA",
    "TLV": "IL", "AMM": "JO",
}
# 国家 → 大洲（粗分，用来判断 Cloudflare 节点和出口是不是在同一大洲）
REGION_CONTINENTS = {
    "US": "NA", "CA": "NA", "MX": "NA", "PR": "NA", "GT": "NA", "BZ": "NA",
    "HN": "NA", "SV": "NA", "NI": "NA", "CR": "NA", "PA": "NA", "CU": "NA",
    "JM": "NA", "HT": "NA", "DO": "NA", "TT": "NA", "BS": "NA", "BB": "NA",
    "BR": "SA", "AR": "SA", "CL": "SA", "CO": "SA", "PE": "SA", "VE": "SA",
    "EC": "SA", "BO": "SA", "PY": "SA", "UY": "SA", "GY": "SA", "SR": "SA",
    "GB": "EU", "DE": "EU", "FR": "EU", "NL": "EU", "BE": "EU", "IT": "EU",
    "ES": "EU", "PT": "EU", "SE": "EU", "NO": "EU", "DK": "EU", "FI": "EU",
    "PL": "EU", "CZ": "EU", "AT": "EU", "CH": "EU", "IE": "EU", "HU": "EU",
    "RO": "EU", "BG": "EU", "HR": "EU", "SK": "EU", "SI": "EU", "LT": "EU",
    "LV": "EU", "EE": "EU", "LU": "EU", "MT": "EU", "CY": "EU", "IS": "EU",
    "AL": "EU", "RS": "EU", "BA": "EU", "ME": "EU", "MK": "EU", "MD": "EU",
    "UA": "EU", "BY": "EU", "GR": "EU",
    "JP": "AS", "KR": "AS", "CN": "AS", "HK": "AS", "TW": "AS", "MO": "AS",
    "SG": "AS", "TH": "AS", "VN": "AS", "MY": "AS", "ID": "AS", "PH": "AS",
    "MM": "AS", "KH": "AS", "LA": "AS", "BN": "AS",
    "IN": "AS", "PK": "AS", "BD": "AS", "LK": "AS", "NP": "AS",
    "KZ": "AS", "UZ": "AS", "MN": "AS",
    "AU": "OC", "NZ": "OC", "FJ": "OC", "PG": "OC",
    "RU": "EU",  # 欧洲部分的节点多，算欧洲
    "TR": "AS",
    "ZA": "AF", "NG": "AF", "KE": "AF", "GH": "AF", "EG": "AF", "MA": "AF",
    "TN": "AF", "ET": "AF", "TZ": "AF", "UG": "AF", "SN": "AF", "CI": "AF",
    "AE": "ME", "SA": "ME", "IL": "ME", "QA": "ME", "BH": "ME", "KW": "ME",
    "OM": "ME", "JO": "ME", "LB": "ME", "IQ": "ME", "IR": "ME",
}
# 以代理 / VPN 托管闻名的 ASN：这些 ASN 的大部分流量是 VPN / 代理出口。
# 和 HOSTING_WORDS 不同：HOSTING_WORDS 是按运营商名字判断的通用机房，这里是以代理业务为主的网络。
PROXY_PROVIDER_ASNS = {
    9009: "M247（NordVPN、Surfshark 等）",
    212238: "Datacamp Limited",
    209854: "Frantech / BuyVM",
    53667: "FranTech Solutions",
    62904: "Eonix",
    49981: "WorldStream",
    42708: "GCore",
    206092: "Zenlayer",
    7979: "Servers.com",
    35916: "Multacom",
    30633: "Leaseweb",
    58212: "DataKeepers",
}
REGION_CHANGE_HOURS = 24      # 出口地区变了以后，提醒保留多久
ACCOUNT_REGION_DAYS = 7       # 同一账号几天内从多个地区使用过就提醒
ACCOUNT_REGION_KEEP = 8       # 每个账号最多记几个地区
REGION_IPS_KEEP = 6           # 每个地区记最近几个出口 IP（诊断里找“用过同一个 IP 的号”）
REGION_MOVES_KEEP = 20        # 每个账号记最近几次”换地区”（诊断里看来回换了几次、最快多久换一次）
EXIT_LOG_KEEP = 90            # 这台电脑测到过的出口（哪一处看到的 + IP）最多记几条
EXIT_LOG_SHOWN = 12           # 界面上列最近几个出口 IP
EXIT_ACCOUNTS_KEEP = 8        # 每条出口记最近几个当时在用的账号
EXIT_LOG_HOURS = 24           # “最近用过几个出口”看多少小时
EXIT_MOVES_KEEP = 40          # 哪一处的出口从哪个 IP 换到了哪个，最多记几次
EXIT_MOVES_SHOWN = 8          # 界面上列最近几次
MCP_REMOTE_KEEP = 12          # 远程 MCP 服务器（连到别的地址的）最多记几个
MCP_PROJECTS_SCAN = 60        # 最多看几个项目文件夹里的 .mcp.json
PROBE_KINDS = ("anthropic", "relay", "mcp")  # 出口检测时问的地址是哪一类：Anthropic 自己的、第三方中转、远程 MCP 服务器
PROBE_STATES = ("ok", "noinfo", "down")      # 问到了；有回答但不是 trace（不在 Cloudflare 后面，测不了）；没连上
EXIT_MAIN_HOST = "claude.ai"  # 出口记录里网页版那一处的名字（API、续登录用各自的主机名）
IP_CHANGES_KEEP = 20          # 全局记最近几次”换 IP”（评估 IP 稳定性）
IP_UNSTABLE_WARN = 4          # 24 小时内换了这么多次 IP 就算”不稳定”（warn）
IP_UNSTABLE_INFO = 2          # 24 小时内换了这么多次 IP 就提示（info）
CLOCK_SKEW_WARN = 120         # 本机时钟与服务器相差超过这么多秒就提醒
REGION_FRESH_SECS = 3600      # 切换账号时，多久以内的出口地区检测结果算有效
TRACE_HEDGE_SECS = 2          # claude.ai 的 trace 这么久没回音，就同时问 Cloudflare 自己的，谁先答用谁的
META_BUDGET_SECS = 8          # 运营商 / 注册国 / IPv4 / IPv6 这几项第三方查询加起来最多等多久，到点没答的当作查不到
META_SOURCE_TIMEOUT = 4       # 其中每个运营商数据源最多等多久
REGION_CHECK_BUDGET = 6 + META_BUDGET_SECS + 2  # 一次完整的环境检测最多等多久（出口 6 秒 + 第三方 + 一点余量）
REGION_RETRY_SECS = 60        # 环境检测没连上时，最快多久以后重试；连续失败每次翻一倍
NET_RECHECK_SECS = 30         # 发现本机换了网络就补测一次，最多这么久一次
SERVICE_DNS_SECS = 5          # 服务检测里解析一个域名最多等多久
SERVICE_PROBE_SECS = 10       # 服务检测里连 api.anthropic.com、claude.ai 各最多等多久
PROXY_PROBE_SECS = 3          # 服务检测里看本机设的代理在不在运行：连它的端口最多等多久（Windows 连一个没人听的本机端口要重试两秒左右才报“拒绝”）
TLS_PROBE_SECS = 6            # 服务检测里看 api.anthropic.com 的证书是谁签的：每次连接最多等多久
# 常见的公共证书机构（证书颁发者的组织名、通用名里有这些字）：api.anthropic.com、claude.ai 正常拿到的证书都是它们签的。
# 不是它们签的，多半是网络里有设备在解密 HTTPS。和 Rust 版 PUBLIC_CA_WORDS 一致（tests/shared/service.json）
PUBLIC_CA_WORDS = ("google trust services", "let's encrypt", "isrg", "digicert", "amazon", "sectigo", "comodo", "usertrust",
                   "globalsign", "cloudflare", "microsoft", "entrust", "godaddy", "starfield", "zerossl", "ssl.com",
                   "ssl corporation", "certainly", "identrust", "baltimore", "geotrust", "thawte", "rapidssl", "buypass",
                   "harica", "actalis")
TLS_INTERCEPT_ADVICE = ("多半是公司的安全网关、杀毒软件的“HTTPS 扫描 / 网页防护”，或者开着抓包工具。Claude Code 不认这个证书时会报 "
                        "SELF_SIGNED_CERT_IN_CHAIN 或 unable to get local issuer certificate：向网络管理员要这个根证书"
                        "（杀毒软件的话在它的设置里关掉 HTTPS 扫描），再把环境变量 NODE_EXTRA_CA_CERTS 设成证书文件的路径。")
AUTH_PARTIAL_ADVICE = ("Claude Code 续登录用的正好是连不上的那个地址时就续不上，表现为突然要重新登录、cam 显示“需要登录”。"
                       "检查网络或代理有没有拦这个域名（公司网络、代理的规则都可能拦）。")
AUTH_DOWN_ADVICE = ("登录大约每 8 小时要续一次，这些地址连不上就续不上：Claude Code 会要求重新登录，cam 显示“需要登录”。"
                    "先检查网络或代理设置。")
PROXY_DOWN_ADVICE = ("代理软件多半没开、已经退出，或者端口改了。设着代理但它没在运行时，走它的请求（Claude Code、cam）都会失败。"
                     "打开代理软件，或者把这个代理设置去掉（环境变量在启动终端的配置文件里删，系统代理在系统的网络设置里关）。")
RATE_LIMIT_ADVICE = "Anthropic 那边在限流（短时间请求太多），不是网络或账号的问题，只提醒、不扣环境评分；过几分钟再试。"
OVERLOAD_ADVICE = "Anthropic 那边负载太高，不是网络或账号的问题，只提醒、不扣环境评分；稍后再试，可查看 status.claude.com。"
SERVER_ERROR_ADVICE = "多半是 Anthropic 那边的故障，不是本机环境的问题，只提醒、不扣环境评分；稍后再试，可查看 status.claude.com。"
DNS_VIA_PROXY_ADVICE = "请求走的是代理，域名由代理解析，本机解析不了不影响使用，不扣分。"
STATUS_ADVICE = "这是 Anthropic 那边的故障，不是本机或账号的问题，只提醒、不扣环境评分；等恢复后再试，详情见 status.claude.com。"
# 默认路由走这些接口就当作 VPN / 隧道（macOS utun、Linux tun/wg、各家 VPN 客户端）
TUNNEL_PREFIXES = ("utun", "tun", "tap", "wg", "ppp", "ipsec", "tailscale", "zt", "nebula", "proton", "nordlynx",
                   "mullvad", "clash", "mihomo", "sing", "hysteria", "surge")
TUNNEL_WORDS = ("tap", "tun", "wintun", "wireguard", "vpn", "tunnel", "nordlynx", "clash", "mihomo", "sing-box",
                "surge", "shadowsocks", "v2ray", "hysteria", "tailscale", "zerotier", "anyconnect", "fortinet",
                "globalprotect", "pulse secure", "openvpn", "expressvpn", "mullvad", "proton")


def region_label(loc):
    return f"{loc}（{REGION_NAMES[loc]}）" if loc in REGION_NAMES else (loc or "未知")


def region_name(loc):
    """地区的中文名（界面上单独显示用），名单里没有的返回 None。"""
    return REGION_NAMES.get(loc) if loc else None


def region_status(loc):
    """supported / unsupported / unknown。"""
    if not loc:
        return "unknown"
    return "supported" if loc in SUPPORTED_REGIONS or loc in REGION_DEPENDENCIES else "unsupported"


def regions_info():
    """支持地区卡用的名单和说明（不联网）：{"supported", "dependencies", "unsupported", "notes", "checked", "url"}，
    代码都是 ISO 3166-1 两位字母。和 Rust 版 health::regions_info 一致（tests/shared/regions.json）。"""
    return {"supported": sorted(SUPPORTED_REGIONS), "dependencies": sorted(REGION_DEPENDENCIES), "unsupported": list(REGIONS_UNSUPPORTED),
            "notes": list(REGION_NOTES), "checked": REGIONS_CHECKED, "url": REGIONS_URL}


def region_lookup(q):
    """cam regions 后面跟的词 → 地区代码：两位字母当代码，否则按 REGION_NAMES 里的中文名找（可以只写开头）。认不出返回 None。"""
    q = str(q or "").strip()
    if re.fullmatch(r"[A-Za-z]{2}", q):
        return q.upper()
    return next((c for c, n in REGION_NAMES.items() if q and (n == q or n.startswith(q))), None)


def region_message(loc, status):
    if status == "unknown":
        return "出口地区：查不到"
    return f"出口地区 {region_label(loc)} " + ("在 Anthropic 支持名单内" if status == "supported" else "不在 Anthropic 支持名单内")


def fmt_ago(s):
    d = parse_iso(s)
    if not d:
        return ""
    secs = max(0, int((dt.datetime.now(dt.timezone.utc) - d).total_seconds()))
    if secs < 60:
        return "刚刚"
    h, m = divmod(secs // 60, 60)
    if h >= 24:
        return f"{h // 24} 天前"
    return f"{h} 小时前" if h else f"{m} 分钟前"


def parse_trace(txt, t0):
    kv = dict(line.split("=", 1) for line in txt.splitlines() if "=" in line)
    skew = None
    try:
        skew = int(round(time.time() - float(kv["ts"])))
    except (KeyError, ValueError):
        pass
    return {"loc": (kv.get("loc") or "").strip().upper() or None, "ip": kv.get("ip"), "colo": kv.get("colo"),
            "ms": int((time.time() - t0) * 1000),
            "warp": kv.get("warp", "off").strip() in ("on", "plus") or kv.get("gateway", "off").strip() == "on",
            "skew": skew}


def quick_trace(timeout=3):
    """只问 claude.ai 一次出口信息（启动 claude 前用，最多等 timeout 秒）。查不到返回 None。"""
    t0 = time.time()
    st, txt = http_text(f"{CLAUDE_WEB_BASE}/cdn-cgi/trace", timeout)
    if st != 200 or "loc=" not in txt:
        return None
    return parse_trace(txt, t0)


def _age_secs(iso):
    t = parse_iso(iso)
    return (dt.datetime.now(dt.timezone.utc) - t).total_seconds() if t else None


# --------------------------------------------------------------------------- 检测进度
# “重新检测”要走的步骤（界面上进度卡的每一行）：键 → 写给人看的名字，顺序就是显示的顺序。两个版本一致（tests/shared/progress.json）
SERVICE_STEPS = (
    ("local", "本机设置和安全项：时区、语言、DNS、hosts、代理、Wi-Fi、命令历史、钩子"),
    ("dns", "解析 Claude 的域名"),
    ("exit", "出口 IP 和地区"),
    ("domains", "Claude Code 的 API、续登录的地址看到的地区"),
    ("isp", "运营商、IP 类型、注册国"),
    ("stack", "IPv4 / IPv6 出口"),
    ("plain", "没加密的网页有没有被改动"),
    ("stun", "STUN / UDP 出口"),
    ("dns_leak", "DNS 出口"),
    ("network", "网络指纹：延迟、MTU、TTL、代理头"),
    ("api", "连接 api.anthropic.com"),
    ("web", "连接 claude.ai"),
    ("auth", "续登录的地址"),
    ("tls", "HTTPS 证书是谁签的"),
    ("proxy", "本机设的代理在不在运行"),
    ("status", "Anthropic 官方状态页"),
    ("score", "汇总结果，算环境评分"),
)
LOOKUP_STEPS = ("isp", "stack", "plain", "stun", "dns_leak", "network")  # “外部 IP 查询”关掉时不做的几步
REGION_STEPS = ("local", "exit", "domains", "isp", "stack", "plain", "status")  # check_region 里做的几步
PROGRESS_KEEP = 6  # 留着最近几次检测的进度
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,40}$")


def service_steps(lookup_off=False, has_proxy=False):
    """这次“重新检测”要走哪几步 [(键, 名字)]：外部 IP 查询关了就没有问第三方的那几步，没设代理就没有代理那一步。"""
    return [(k, v) for k, v in SERVICE_STEPS if not (lookup_off and k in LOOKUP_STEPS) and (has_proxy or k != "proxy")]


class CheckProgress:
    """一次检测（或者一次清理）的进度，给界面的进度卡用：每一步是在等（wait）、在做（run）、做完了（ok，带用了多少毫秒）、
    没连上 / 没查到（fail）、超过时限没等到（timeout），还是这次不用做（skip）。
    只有步骤名和状态，不带任何检测到的内容。一步里可以有几件事同时做（start 几次、finish 几次），全做完才算完，有一件没成就是 fail。
    几件事在不同线程里做，所以带锁；已经有了结论的步骤，晚到的 finish 不再改它（超时以后才回来的那件）。"""

    def __init__(self, steps=()):
        self._lock = threading.Lock()
        self._t0 = time.monotonic()
        self._steps = {}
        self._total = None
        for key, label in steps:
            self.add(key, label)

    def add(self, key, label, rank=0):
        """登记一步；已经有了就不动。rank 小的排前面，一样的按登记的先后。"""
        with self._lock:
            if key not in self._steps:
                self._steps[key] = {"label": label, "state": "wait", "ms": None, "note": "", "rank": rank,
                                    "seq": len(self._steps), "t0": None, "pending": 0, "ok": True}

    def start(self, key):
        with self._lock:
            s = self._steps.get(key)
            if not s or s["state"] not in ("wait", "run"):
                return
            if s["state"] == "wait":
                s.update(state="run", t0=time.monotonic())
            s["pending"] += 1

    def finish(self, key, ok=True, note=""):
        """这一步里的一件事做完了；ok 为假时 note 写一句是怎么没成的（“没连上”“解析失败”）。"""
        with self._lock:
            s = self._steps.get(key)
            if not s or s["state"] != "run":
                return
            s["pending"] -= 1
            if not ok:
                s["ok"], s["note"] = False, note or s["note"]
            if s["pending"] <= 0:
                s.update(state="ok" if s["ok"] else "fail", ms=int((time.monotonic() - s["t0"]) * 1000))

    def note(self, key, text):
        """正在做的这一步现在在干什么（“等你点管理员确认”“改名不成，正在整个复制”）：界面把它写在这一步后面。"""
        with self._lock:
            s = self._steps.get(key)
            if s and s["state"] == "run":
                s["doing"] = str(text or "")

    def skip(self, key, note=""):
        """这一步这次不用做（还没开始的才算）。"""
        with self._lock:
            s = self._steps.get(key)
            if s and s["state"] == "wait":
                s.update(state="skip", note=note)

    def expire(self, keys):
        """到时限了：这几步里还在做的记成没等到。"""
        with self._lock:
            for key in keys:
                s = self._steps.get(key)
                if s and s["state"] == "run":
                    s.update(state="timeout", ms=int((time.monotonic() - s["t0"]) * 1000))

    def close(self):
        """整次检测结束：还在做的记成没等到，没轮到的记成没做。"""
        self.expire(list(self._steps))
        with self._lock:
            for s in self._steps.values():
                if s["state"] == "wait":
                    s["state"] = "skip"
            if self._total is None:
                self._total = int((time.monotonic() - self._t0) * 1000)

    def view(self):
        """{"steps": [{"key", "label", "state", "ms", "note"}], "done", "ms"}，ms 是到现在（或到结束）一共用了多久。"""
        with self._lock:
            rows = sorted(self._steps.items(), key=lambda kv: (kv[1]["rank"], kv[1]["seq"]))
            # 正在做的那一步，note 是它现在在干什么（note() 写的）；做完以后只留“怎么没成的”
            return {"steps": [{"key": k, "label": s["label"], "state": s["state"], "ms": s["ms"],
                               "note": s.get("doing") or "" if s["state"] == "run" else s["note"]} for k, s in rows],
                    "done": self._total is not None,
                    "ms": self._total if self._total is not None else int((time.monotonic() - self._t0) * 1000)}


class _NoProgress:
    """没人看进度时用的空壳：一样的方法，什么都不记。"""

    def add(self, *a, **k):
        pass

    start = finish = skip = expire = close = note = add


NO_PROGRESS = _NoProgress()
_PROGRESS = {}  # 界面生成的 run → CheckProgress，只留最近 PROGRESS_KEEP 次
_PROGRESS_LOCK = threading.Lock()


def progress_open(run):
    """给一次检测开一份进度记录。run 是界面自己生成的随机串（字母数字 4–40 位），没给或者不合规矩就不记，返回 None。"""
    if not isinstance(run, str) or not RUN_ID_RE.fullmatch(run):
        return None
    prog = CheckProgress()
    with _PROGRESS_LOCK:
        _PROGRESS.pop(run, None)
        _PROGRESS[run] = prog
        while len(_PROGRESS) > PROGRESS_KEEP:
            _PROGRESS.pop(next(iter(_PROGRESS)))
    return prog


def progress_view(run):
    """GET /api/progress?run=…：那次检测现在做到哪了。没有这次（还没开始、太久以前的）返回空的步骤表。"""
    with _PROGRESS_LOCK:
        prog = _PROGRESS.get(run) if isinstance(run, str) else None
    return prog.view() if prog else {"steps": [], "done": False, "ms": 0}


# 面板上“一键清理”“确认清理”“彻底清理”的进度卡：做到哪一步、每步用了多久。慢在哪一步（量大小、等管理员确认、整个复制）一眼看得出
ENV_FIX_STEPS = (
    ("latest", "查 Claude Code 最新版本（联网）"),
    ("settings", "读设置、环境变量和配置文件"),
    ("installs", "看装了几份 claude、各是什么版本"),
    ("cache", "量缓存有多大"),
    ("procs", "看有没有 claude 在运行"),
    ("defaults", "看 Claude Code 默认开着的几样"),
)
ENV_APPLY_STEPS = (
    ("recheck", "重新核对要改什么"),
    ("files", "先备份，再改设置、环境变量和配置文件"),
)
ENV_PURGE_STEPS = (
    ("save", "把当前登录存进 cam"),
    ("move", "把整个 Claude Code 配置搬到备份目录"),
    ("env", "清掉别处还留着的中转设置"),
)
ADMIN_STEP = "要管理员权限的几项"
ADMIN_WAIT_NOTE = "等你在 Windows 的确认框里点“是”（确认框可能没跳到最前面：看任务栏上闪的那个图标）"
SLOW_STEP_LABELS = {"npm_uninstall": "卸载多装的 claude（npm）", "update": "升级 Claude Code（可能要几分钟）", "cache": "清缓存"}


LATEST_TTL = (600, 60)  # 面板列清单时查到的最新版本记多久（秒）：查到了的、没查到的（连不上时不让每次点都再等一遍）
_LATEST_SEEN = {}


def _latest_soon(prog, offline):
    """面板列清单时用：现在就开始联网查最新版本（offline 时不查），返回取结果的函数，交给 env_fix_plan。
    刚查过的（LATEST_TTL，按 PATH 里留下的那份 claude 跟的来源和渠道记）直接用，不再联网。"""
    if offline:
        prog.skip("latest", "这次不联网")
        return None

    def ask():
        key = _quiet(lambda: update_source(kept_install(claude_installs())))[0]
        got = _LATEST_SEEN.get("got")
        if got and got[0] == key and time.monotonic() - got[1] < LATEST_TTL[0 if got[2] else 1]:
            return got[2]
        v = _quiet(latest_claude_version)[0]
        _LATEST_SEEN["got"] = (key, time.monotonic(), v)
        return v
    return in_background(tracked(prog, "latest", ask, good=bool, note="没查到"))


def in_background(fn):
    """现在就在另一个线程里开始做 fn，返回取结果的函数：调用它时等 fn 做完，fn 抛的错这时原样抛出。
    用来把联网查版本和读本机设置同时做。"""
    box = {}

    def work():
        try:
            box["v"] = fn()
        except BaseException as e:  # noqa: BLE001  留到取结果时再抛
            box["e"] = e
    th = threading.Thread(target=work, daemon=True)
    th.start()

    def get():
        th.join()
        if "e" in box:
            raise box["e"]
        return box.get("v")
    return get


def tracked(prog, key, fn, good=None, note=""):
    """把一件事包一层记进度：现在就算开始，做完时按 good(结果) 记成做完还是没成（note 写怎么没成的）；抛错也算没成。"""
    prog.start(key)

    def run():
        try:
            res = fn()
        except Exception:
            prog.finish(key, False, note)
            raise
        prog.finish(key, good(res) if good else True, note)
        return res
    return run


def run_parallel(jobs, budget, limits=None):
    """同时做几件互不相干的事（{名字: 无参函数}），总共最多等 budget 秒；limits 可以给其中某件定更短的时限。
    返回 {名字: 结果}，没等到的那件是 None；哪件抛了错，等其它的收齐后原样抛出。
    用 daemon 线程而不是线程池：卡在连不上的网络里的那件（域名解析没有超时可设）不拖着调用方，也不拦着进程退出。"""
    import queue  # noqa: PLC0415
    q = queue.Queue()

    def run(name, fn):
        try:
            q.put((name, fn(), None))
        except Exception as e:  # noqa: BLE001
            q.put((name, None, e))

    for name, fn in jobs.items():
        threading.Thread(target=run, args=(name, fn), daemon=True).start()
    out, err, left = dict.fromkeys(jobs), None, set(jobs)
    t0 = time.monotonic()
    while left:
        end = t0 + max(min(budget, (limits or {}).get(n, budget)) for n in left)
        try:
            name, val, e = q.get(timeout=max(0.0, end - time.monotonic()))
        except queue.Empty:
            break
        left.discard(name)
        out[name], err = val, err or e
    if err:
        raise err
    return out


def exit_trace(timeout=6, fallback=True):
    """出口信息（parse_trace 的结果）或 None。先问 claude.ai；它答不上来、或者 TRACE_HEDGE_SECS 秒还没回音，
    就同时问 Cloudflare 自己的 trace（fallback=False 时不问），谁先给出结果用谁的。总共最多等 timeout 秒。"""
    import queue  # noqa: PLC0415
    q = queue.Queue()

    def ask(url, secs):
        def run():
            t0 = time.time()
            try:
                st, txt = http_text(url, secs)
                q.put(parse_trace(txt, t0) if st == 200 and "loc=" in txt else None)
            except Exception:  # noqa: BLE001
                q.put(None)
        threading.Thread(target=run, daemon=True).start()

    start = time.monotonic()
    ask(f"{CLAUDE_WEB_BASE}/cdn-cgi/trace", timeout)
    pending, spare = 1, bool(fallback and CF_TRACE_URL)
    while True:
        end = start + (min(TRACE_HEDGE_SECS, timeout) if spare else timeout)
        try:
            got = q.get(timeout=max(0.0, end - time.monotonic()))
            pending -= 1
            if got:
                return got
        except queue.Empty:
            if not spare:
                return None
        if spare:
            spare = False
            left = start + timeout - time.monotonic()
            if left > 0.2:
                ask(CF_TRACE_URL, left)
                pending += 1
        if not pending:
            return None


def detect_region(timeout=6, cfg=None, prev=None, prog=None):
    """从 Cloudflare 看出口地区（claude.ai 在它后面，它看到的就是 claude.ai 看到的），再并行查运营商 / 类型 / 注册国 /
    IPv4 / IPv6 出口。出口 IP 和数据源都没变、且 META_TTL 内查过时，运营商那几项直接沿用 prev，不再问第三方。
    设置为 off 时只查 claude.ai。返回 dict 或 None（claude.ai 和 Cloudflare 都没回音）。
    最多等 timeout + META_BUDGET_SECS 秒：第三方那几项到时限还没答的当作查不到，不拖着出口地区。
    prog（CheckProgress）给了就把 exit / isp / stack 这几步做到哪了记进去。"""
    cfg = cfg or ip_lookup_config()
    off = cfg["mode"] == "off"
    prog = prog or NO_PROGRESS
    prog.start("exit")
    out = exit_trace(timeout, fallback=not off)
    prog.finish("exit", bool(out), "没查到")
    if not out:
        for k in ("domains", "isp", "stack"):
            prog.skip(k, "出口没查到，这一步没做")
        return None
    out.update({k: None for k in META_FIELDS + STACK_FIELDS})
    out["lookup_mode"] = cfg["mode"]
    # Claude Code 用的 API、续登录的地址各自看到的出口地区：问的是 Anthropic 自己的地址，“外部 IP 查询”关掉也照问
    doms = domain_trace_urls()
    dom_jobs = {f"dom:{h}": tracked(prog, "domains", lambda u=u: trace_probe(u), lambda v: bool(v and v.get("loc")), "没查到")
                for h, u in doms}
    if not doms:
        prog.skip("domains", "没有别的地址要问")
    # 第三方中转、远程 MCP 服务器看到的出口：不是 Anthropic 的地址，“外部 IP 查询”关掉时不问。只发一个不带账号信息的请求
    asked = {EXIT_MAIN_HOST} | {h for h, _ in doms}
    extra = [] if off else [t for t in probe_targets(traffic_dest()) if t["host"] not in asked]
    ext_jobs = {f"ext:{t['host']}": (lambda h=t["host"]: trace_probe(probe_url(h))) for t in extra}

    def domains(res):
        return [{"host": h, "ip": res[f"dom:{h}"]["ip"], "loc": res[f"dom:{h}"]["loc"]} for h, _ in doms
                if res.get(f"dom:{h}") and res[f"dom:{h}"].get("loc")]

    def probes(res):  # 每一处问得怎么样（延迟、Cloudflare 入口机房、没连上的也留着）；没等到的算没连上
        down = trace_result(0, "")
        return ([dict(res.get(f"dom:{h}") or down, host=h, kind="anthropic", name=None) for h, _ in doms]
                + [dict(res.get(f"ext:{t['host']}") or down, **t) for t in extra])
    if off:
        try:
            res = run_parallel(dom_jobs, META_BUDGET_SECS) if dom_jobs else {}
        finally:
            prog.expire(("domains",))
        out["domains"], out["probes"] = domains(res), probes(res)
        return out
    prev = prev or {}
    age = _age_secs(prev.get("meta_at"))
    reuse = (bool(out["ip"]) and prev.get("ip") == out["ip"] and prev.get("lookup_mode") == cfg["mode"]
             and age is not None and age < META_TTL)
    t0 = time.monotonic()
    # 没有 IPv6 的网络很常见，IPv6 那一问答不上来不算这一步没成
    jobs = {"v4": tracked(prog, "stack", lambda: trace_only(CF_TRACE4_URL), bool, "没查到"),
            "v6": tracked(prog, "stack", lambda: trace_only(CF_TRACE6_URL)), **dom_jobs, **ext_jobs}
    if not reuse:
        jobs["meta"] = tracked(prog, "isp", lambda: fetch_exit_meta(cfg), bool, "没查到")
        if not cfg["ipapi_key"]:  # 带 key 的 ipapi.is 自己会给注册国
            jobs["rdap"] = tracked(prog, "isp", lambda: fetch_ip_registration(out["ip"]))  # 注册国常常查不到，不算没成
    else:
        prog.skip("isp", "出口 IP 没变，沿用上次查到的")
    if cfg.get("abuseipdb_key") and out.get("ip") and not reuse:
        jobs["abuse"] = lambda: abuseipdb_check(out["ip"], cfg["abuseipdb_key"])
    try:
        res = run_parallel(jobs, META_BUDGET_SECS)
    finally:
        prog.expire(("domains", "isp", "stack"))
    out["domains"], out["probes"] = domains(res), probes(res)
    if reuse:
        out.update({k: prev.get(k) for k in META_FIELDS})
    else:
        if res["meta"]:
            out.update(res["meta"])
        if not out["reg_loc"]:
            if "rdap" in res:
                out["reg_loc"] = res["rdap"]
            else:  # 带了 key 但 ipapi.is 这次没给注册国：时限里还有剩才补问 RDAP
                left = META_BUDGET_SECS - (time.monotonic() - t0)
                out["reg_loc"] = fetch_ip_registration(out["ip"], min(5, left)) if left >= 1 else None
        if out["org"] or out["meta_loc"]:  # 查到了才缓存；全失败的话下次重查
            out["meta_at"] = now_iso()
    if res["v4"]:
        out["v4_ip"], out["v4_loc"] = res["v4"]
    if res["v6"]:
        out["v6_ip"], out["v6_loc"] = res["v6"]
    abuse = res.get("abuse")
    if isinstance(abuse, dict):
        out["abuse_score"] = abuse.get("score")
        out["abuse_reports"] = abuse.get("reports")
        out["abuse_usage"] = abuse.get("usage") or ""
    return out


def ip_lookup_config(store=None):
    """外部 IP 查询的设置 {"mode", "ipapi_key", "ipinfo_token", "abuseipdb_key"}。环境变量 CAM_IP_LOOKUP / CAM_IPAPI_IS_KEY /
    CAM_IPINFO_TOKEN / CAM_ABUSEIPDB_KEY 优先于保存的设置。"""
    mode, key, tok, abuse_key = "auto", "", "", ""
    if store is not None:
        try:
            mode = (store.load().get("prefs") or {}).get("ip_lookup") or "auto"
            sec = store.load_secret(LOOKUP_SECRET_ID)
            key, tok = sec.get("ipapi_key") or "", sec.get("ipinfo_token") or ""
            abuse_key = sec.get("abuseipdb_key") or ""
        except Exception:  # noqa: BLE001  读不到设置就用默认值
            pass
    mode = os.environ.get("CAM_IP_LOOKUP") or mode
    return {"mode": mode if mode in IP_LOOKUP_MODES else "auto",
            "ipapi_key": os.environ.get("CAM_IPAPI_IS_KEY") or key,
            "ipinfo_token": os.environ.get("CAM_IPINFO_TOKEN") or tok,
            "abuseipdb_key": os.environ.get("CAM_ABUSEIPDB_KEY") or abuse_key}


def _with_param(url, name, value):
    if not value:
        return url
    return f"{url}{'&' if '?' in url else '?'}{name}={urllib.parse.quote(value)}"


def meta_sources(cfg):
    """按顺序要问的运营商数据源 [(名字, 地址)]；off 时为空。"""
    if cfg["mode"] == "off":
        return []
    out = [("ip-api.com", IPAPI_URL)] if cfg["mode"] == "ip-api" else []
    return out + [("ipapi.is", _with_param(IPAPI_IS_URL, "key", cfg["ipapi_key"])),
                  ("ipinfo.io", _with_param(IPINFO_URL, "token", cfg["ipinfo_token"])),
                  ("Cloudflare", CF_META_URL)]


def fetch_exit_meta(cfg=None, timeout=None, budget=None):
    """出口 IP 的 ASN、运营商、城市、国家和类型，按 meta_sources 的顺序问，第一个查到的为准。查不到返回 None。
    每个数据源最多等 timeout 秒（默认 META_SOURCE_TIMEOUT），加起来不超过 budget 秒（默认 META_BUDGET_SECS）：
    前面的卡住了，后面的就少等或不问。"""
    timeout = META_SOURCE_TIMEOUT if timeout is None else timeout
    end = time.monotonic() + (META_BUDGET_SECS if budget is None else budget)
    for name, url in meta_sources(cfg or ip_lookup_config()):
        if not url:
            continue
        left = end - time.monotonic()
        if left < min(0.5, timeout):
            break
        st, txt = http_text(url, min(timeout, left))
        if st != 200:
            continue
        try:
            m = parse_exit_meta(json.loads(txt))
        except json.JSONDecodeError:
            m = None
        if m:
            m["meta_source"] = name
            return m
    return None


def parse_exit_meta(j):
    """统一几种格式：ipapi.is {asn:{asn,org,country}, company:{type}, is_datacenter, is_vpn, is_proxy, is_tor, is_mobile, location:{…}}、
    ip-api.com {as, isp, org, countryCode, city, regionName, hosting, proxy, mobile}、
    Cloudflare {asn, asOrganization, city, region, country}、ipinfo {org: "AS7922 Comcast…", city, region, country}。
    返回 {asn, org, city, meta_loc, ip_type, reg_loc}；ip_type 为 residential / hosting / proxy / tor / mobile / None（这个来源不带标记）。"""
    if not isinstance(j, dict) or j.get("status") == "fail":
        return None
    asn, org, ip_type, reg_loc = None, None, None, None
    loc_src = j.get("location") if isinstance(j.get("location"), dict) else j
    if isinstance(j.get("asn"), dict):  # ipapi.is
        asn = j["asn"].get("asn")
        org = j["asn"].get("org") or (j.get("company") or {}).get("name")
        reg_loc = str(j["asn"].get("country") or "").strip().upper() or None
        ctype = (j.get("company") or {}).get("type")
        if j.get("is_tor"):
            ip_type = "tor"
        elif j.get("is_mobile") and (j.get("is_proxy") or j.get("is_vpn")):
            ip_type = "mobile_proxy"
        elif j.get("is_vpn"):
            ip_type = "vpn"
        elif j.get("is_proxy"):
            ip_type = "datacenter_proxy" if (j.get("is_datacenter") or ctype == "hosting") else "residential_proxy"
        elif j.get("is_datacenter") or ctype == "hosting":
            ip_type = "hosting"
        elif j.get("is_mobile"):
            ip_type = "mobile"
        elif ctype:
            ip_type = "residential"
    else:
        asn = j.get("asn") if isinstance(j.get("asn"), int) else None
        org = j.get("asOrganization") or j.get("isp") or None
        as_field = (j.get("as") if isinstance(j.get("as"), str) else j.get("asn") if isinstance(j.get("asn"), str)
                    else (j.get("org") if not org else None))
        if as_field:
            head, _, rest = str(as_field).partition(" ")
            if head.startswith("AS") and head[2:].isdigit():
                asn = asn or int(head[2:])
                org = org or rest.strip() or None
            else:
                org = org or str(as_field)
        if not org and isinstance(j.get("company"), str):  # ipapi.is 不带 key 的简版
            org = j["company"]
        if "hosting" in j or "proxy" in j:  # ip-api.com
            ip_type = "proxy" if j.get("proxy") else "hosting" if j.get("hosting") else "mobile" if j.get("mobile") else "residential"
    city = ", ".join(x for x in (loc_src.get("city"), loc_src.get("region") or loc_src.get("regionName") or loc_src.get("state")) if x)
    country = loc_src.get("country_code") or j.get("countryCode") or loc_src.get("country") or ""
    loc = str(country).strip().upper() if len(str(country).strip()) == 2 else None
    if not org and not loc:
        return None
    return {"asn": asn, "org": org, "city": city or None, "meta_loc": loc, "ip_type": ip_type, "reg_loc": reg_loc}


def fetch_ip_registration(ip, timeout=5):
    """IP 在 RIR 登记的国家（RDAP）。查不到返回 None（ARIN 的分配记录常常没写国家）。"""
    if not RDAP_URL or not ip:
        return None
    st, txt = http_text(f"{RDAP_URL}{ip}", timeout)
    if st != 200:
        return None
    try:
        j = json.loads(txt)
    except json.JSONDecodeError:
        return None
    c = str((j or {}).get("country") or "").strip().upper() if isinstance(j, dict) else ""
    return c if len(c) == 2 else None


def abuseipdb_check(ip, key, timeout=None):
    """AbuseIPDB 信誉查询。返回 {"score": 0-100, "reports": N, "usage": "..."} 或 None。
    需要 API key（免费注册每天 1000 次）。测试用 CAM_TEST_ABUSEIPDB（JSON 或空=跳过）。"""
    test = os.environ.get("CAM_TEST_ABUSEIPDB")
    if test is not None:
        if not test:
            return None
        try:
            j = json.loads(test)
            d = j.get("data") or j
            return {"score": d.get("abuseConfidenceScore", 0), "reports": d.get("totalReports", 0),
                    "usage": d.get("usageType") or ""}
        except (json.JSONDecodeError, KeyError, TypeError):
            return None
    if not ip or not key or not ABUSEIPDB_URL:
        return None
    timeout = timeout or ABUSEIPDB_TIMEOUT
    url = f"{ABUSEIPDB_URL}?ipAddress={urllib.parse.quote(ip)}&maxAgeInDays=90"
    try:
        req = urllib.request.Request(url, headers={"Key": key, "Accept": "application/json"})
        ctx = ssl_context()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = json.loads(resp.read(65536))
    except Exception:  # noqa: BLE001
        return None
    d = body.get("data") if isinstance(body, dict) else None
    if not isinstance(d, dict):
        return None
    return {"score": d.get("abuseConfidenceScore", 0), "reports": d.get("totalReports", 0),
            "usage": d.get("usageType") or ""}


def domain_trace_urls():
    """除了 claude.ai，还要问出口地区的 Anthropic 地址 [(主机, trace 地址)]：Claude Code 用的 API、续登录的地址、
    连接器（远程 MCP）经过的 mcp-proxy（MCP_PROXY_BASE，没有就不问）。
    代理可能按域名分流，Anthropic 在这几处看到的出口不一定一样。和 claude.ai（或彼此）是同一个地址的不重复问。"""
    seen = {urllib.parse.urlparse(CLAUDE_WEB_BASE).netloc}
    out = []
    for base in (API_BASE, TOKEN_URLS[0] if TOKEN_URLS else "", MCP_PROXY_BASE):
        u = urllib.parse.urlparse(base)
        if u.scheme in ("http", "https") and u.netloc and u.netloc not in seen:
            seen.add(u.netloc)
            out.append((u.hostname, f"{u.scheme}://{u.netloc}/cdn-cgi/trace"))
    return out


def is_local_host(host):
    """主机名是不是本机或内网的（localhost、.local 这类、不带点的名字、内网 IP）：这种地址不从出口出去，不测。"""
    h = str(host or "").strip().lower()
    return (not h or h == "localhost" or h.endswith((".local", ".localhost", ".internal", ".lan"))
            or ("." not in h and ":" not in h) or is_private_ip(h))


def probe_targets(dest):
    """出口检测时另外要问的地址 [{"host", "kind", "name"}]：第三方中转在前，然后是远程 MCP 服务器（同一台主机只问一次，
    名字用排在前面的那个）。本机、内网的地址不问。dest 是 traffic_dest() 的结果。和 Rust 版 probe_targets 一致。"""
    dest = dest if isinstance(dest, dict) else {}
    items = [("relay", None, dest.get("relay"))]
    items += [("mcp", m.get("name"), m.get("host")) for m in (dest.get("mcp") if isinstance(dest.get("mcp"), list) else [])
              if isinstance(m, dict)]
    out = []
    for kind, name, host in items:
        if isinstance(host, str) and host and not is_local_host(host) and not any(o["host"] == host for o in out):
            out.append({"host": host, "kind": kind, "name": name if isinstance(name, str) and name else None})
    return out


def trace_result(status, text, ms=None):
    """一次 /cdn-cgi/trace 的回答读成 {"state", "ip", "loc", "colo", "ms"}：ok 问到了出口 IP；noinfo 有回答但不是 trace
    （这个地址不在 Cloudflare 后面，测不了）；down 没连上（status 是 0）。和 Rust 版 trace_result 一致。"""
    out = {"state": "down", "ip": None, "loc": None, "colo": None, "ms": None}
    if not status:
        return out
    kv = dict(line.split("=", 1) for line in (text if isinstance(text, str) else "").splitlines() if "=" in line)
    get = lambda k: (kv.get(k) or "").strip() or None  # noqa: E731
    if status != 200 or not get("ip"):
        return dict(out, state="noinfo")
    return {"state": "ok", "ip": get("ip"), "loc": (get("loc") or "").upper() or None, "colo": get("colo"), "ms": ms}


def trace_probe(url, timeout=4):
    """问一个地址的 /cdn-cgi/trace，带上花了多少毫秒。返回 trace_result 的那一份。"""
    t0 = time.time()
    st, txt = http_text(url, timeout)
    return trace_result(st, txt, int((time.time() - t0) * 1000))


def probe_url(host):
    """第三方中转、远程 MCP 服务器的 trace 地址：只知道主机名，按 https 问。"""
    return f"https://{'[' + host + ']' if ':' in host else host}/cdn-cgi/trace"


def trace_only(url, timeout=4):
    """只用某一个协议（IPv4 或 IPv6 的 IP 直连）访问 Cloudflare trace，返回 (ip, loc) 或 None（该协议不可用）。"""
    if not url:
        return None
    st, txt = http_text(url, timeout)
    if st != 200 or "loc=" not in txt:
        return None
    kv = dict(line.split("=", 1) for line in txt.splitlines() if "=" in line)
    return kv.get("ip"), (kv.get("loc") or "").strip().upper() or None


def is_private_ip(ip):
    import ipaddress
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    return a.is_private or a.is_loopback or a.is_link_local


def system_dns_servers():
    """本机配置的 DNS 服务器 [{"ip", "name", "country", "private"}]。只读本机配置，不往外发任何探测。
    测试用 CAM_TEST_DNS="8.8.8.8,223.5.5.5"（空字符串表示查不到）。"""
    t = os.environ.get("CAM_TEST_DNS")
    ips = []
    if t is not None:
        ips = [x.strip() for x in t.split(",") if x.strip()]
    elif IS_WIN:
        ips = list(windows_env()["dns"])
    elif IS_MAC:
        for line in _run_text(["scutil", "--dns"]).splitlines():
            line = line.strip()
            if line.startswith("nameserver[") and ":" in line:
                ips.append(line.split(":", 1)[1].strip())
    else:
        try:
            with open("/etc/resolv.conf", encoding="utf-8") as f:
                ips = [l.split()[1] for l in f if l.startswith("nameserver") and len(l.split()) > 1]
        except OSError:
            ips = []
        if any(ip.startswith("127.0.0.53") for ip in ips):  # systemd-resolved 的本机代理，真正的上游看 resolvectl
            for line in _run_text(["resolvectl", "status"]).splitlines():
                if "DNS Servers:" in line or "Current DNS Server:" in line:
                    ips.extend(line.split(":", 1)[1].split())
    out, seen = [], set()
    for ip in ips:
        ip = ip.strip().split("%")[0]
        if not ip or ip in seen or ip.startswith("127.0.0.53"):
            continue
        seen.add(ip)
        name, country = KNOWN_DNS.get(ip, (None, None))
        out.append({"ip": ip, "name": name, "country": country, "private": is_private_ip(ip)})
    return out[:6]


PROXY_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy")


def mask_proxy(v):
    """代理地址里的账号密码不露出来：http://user:pass@host:port → http://***@host:port。这些字会进面板、通知和导出的诊断。

    按字符串处理、不解析 URL：端口不是数字这类怪地址也照样遮，不能因为解析失败把密码原样放出去。和 Rust 版 mask_proxy 一致。
    """
    v = str(v or "")
    scheme, rest = (v.split("://", 1)[0] + "://", v.split("://", 1)[1]) if "://" in v else ("", v)
    auth = rest.split("/", 1)[0]
    at = auth.rfind("@")
    return v if at < 0 else f"{scheme}***@{auth[at + 1:]}"


def proxy_parts():
    """当前生效的代理：环境变量 + 系统设置，例如 ["HTTPS_PROXY=…", "系统设置 HTTPS 127.0.0.1:7890"]。账号密码遮掉。"""
    return ([f"{k}={mask_proxy(os.environ[k])}" for k in PROXY_ENV_KEYS if os.environ.get(k)]
            + [f"系统设置 {mask_proxy(p)}" for p in system_proxy()])


# ---- 域名有没有被人动过手脚（木马、来路不明的“加速器 / 中转工具”常改 hosts 文件，把 Claude 的域名指到自己的服务器，
# 流量连同登录凭据就送过去了）。只读本机，不改任何东西
# 这几个域名和它们的子域名：Claude Code 官方文档“Network access requirements”里 Anthropic 自己的那几个
# （api.anthropic.com、claude.ai、claude.com、platform.claude.com、downloads.claude.ai、bridge.claudeusercontent.com…）
CLAUDE_DOMAINS = ("anthropic.com", "claude.ai", "claude.com", "claudeusercontent.com")
HOSTS_MAX = 8  # hosts 文件里最多记几条
HOSTS_ADVICE = ("正常用不着这样设：发往这个域名的请求（带着登录凭据）会被送到那个地址。可能是第三方中转 / 加速工具写的，也可能是恶意软件改的。"
                "不是你自己设的就把这几行删掉（Windows：C:\\Windows\\System32\\drivers\\etc\\hosts；macOS / Linux：/etc/hosts，要管理员权限），"
                "再用杀毒软件查一遍。")
HOSTS_LOCAL_ADVICE = ("指到本机，一般是你自己装的本机中转、抓包 / 调试工具在接这个域名：发往它的请求（带着登录凭据）先交给本机那个程序，再由它转出去。是"
                      "你自己设的、信得过那个程序就不用管，这 10 分只是提醒；不是你设的就把这几行删掉（Wind"
                      "ows：C:\\Windows\\System32\\drivers\\etc\\hosts；macOS / Linux：/etc/hosts，要管理员权限），再查一下本机是哪个程序在接。")


def is_loopback(ip):
    """地址是不是本机（127.x、::1）。"""
    a = str(ip or "").strip().lower()
    return a.startswith("127.") or a == "::1"


DNS_SPECIAL_ADVICE = ("装了代理软件（TUN / fake-ip）、安全软件或者家长控制时会这样：是它们在替你解析，不扣分。"
                      "你没装这类软件的话，检查 hosts 文件和系统的 DNS 设置。")


def hosts_file_path():
    """系统的 hosts 文件在哪。测试用 CAM_TEST_HOSTS 指过去（空字符串：当没有）。"""
    t = os.environ.get("CAM_TEST_HOSTS")
    if t is not None:
        return t or None
    if IS_WIN:
        return os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "drivers", "etc", "hosts")
    return "/etc/hosts"


def parse_hosts(text):
    """hosts 文件里指到 Claude / Anthropic 域名（CLAUDE_DOMAINS 和它们的子域名）的条目 [{"host", "ip"}]，最多 HOSTS_MAX 条。
    同一个域名只留第一条（系统用的就是第一条）；# 后面是注释。和 Rust 版 health::parse_hosts 一致（tests/shared/hosts.json）。"""
    out, seen = [], set()
    for line in text.splitlines():
        parts = line.split("#", 1)[0].split()
        if len(parts) < 2:
            continue
        for name in parts[1:]:
            h = name.lower().rstrip(".")
            if h not in seen and any(h == d or h.endswith("." + d) for d in CLAUDE_DOMAINS):
                seen.add(h)
                out.append({"host": h, "ip": parts[0]})
    return out[:HOSTS_MAX]


def hosts_overrides():
    """这台电脑的 hosts 文件里把 Claude / Anthropic 的域名指到了哪（parse_hosts）；没有、读不了返回 []。"""
    path = hosts_file_path()
    if not path:
        return []
    try:
        with open(path, "rb") as f:
            return parse_hosts(f.read(1_000_000).decode("utf-8", errors="replace"))
    except OSError:
        return []


def addr_special(ip):
    """解析出来的地址是不是内网 / 保留地址：回环、私有、链路本地、运营商内网（100.64.0.0/10）、测试用的 198.18.0.0/15、
    0 开头和 224 以上，IPv6 的 ::、::1、fc00::/7、fe80::/10（映射的 IPv4 按 IPv4 看）。Claude 的域名解析成这样，
    是解析被本机的软件接管了。和 Rust 版 health::addr_special 一致（tests/shared/hosts.json）。"""
    import ipaddress  # noqa: PLC0415  用到才加载
    try:
        a = ipaddress.ip_address(str(ip).split("%", 1)[0])
    except ValueError:
        return False
    if a.version == 6:
        if a.ipv4_mapped is None:
            n = int(a)
            return n <= 1 or (n >> 121) == 0x7E or (n >> 118) == 0x3FA  # ::、::1；fc00::/7；fe80::/10
        a = a.ipv4_mapped
    b = a.packed
    return (b[0] in (0, 10, 127) or b[0] >= 224 or (b[0] == 100 and 64 <= b[1] <= 127) or (b[0] == 169 and b[1] == 254)
            or (b[0] == 172 and 16 <= b[1] <= 31) or (b[0] == 192 and b[1] == 168) or (b[0] == 198 and b[1] in (18, 19)))


CREDS_PERM_ADVICE = ("凭据文件里是登录用的令牌，别的用户读到就能用你的账号。改成只有自己能读：chmod 600 {path}"
                     "（Claude Code 自己写这个文件时就是 600；被改宽多半是复制、解压或者同步工具造成的）。")


def creds_file_mode():
    """Claude Code 的登录凭据文件（.credentials.json）这台电脑上别的用户读不读得到：读得到返回它的权限（"644" 这样），
    只有自己能读、没有这个文件（macOS 上登录存在钥匙串里）、Windows（权限不是这么管的）返回 None。只看，不改。"""
    if IS_WIN:
        return None
    try:
        mode = os.stat(claude_credentials_file()).st_mode & 0o777
    except OSError:
        return None
    return f"{mode:o}" if mode & 0o077 else None


# ---- 安全项（只看、不改、不显示内容）：命令历史里留着的密钥、Claude Code 设成不问就执行、会自动运行命令的钩子和 MCP 服务器、
# ~/.claude.json 的权限、正在运行的远程控制软件、对局域网开放的 cam 面板和本机代理。都在 local_env 里查，和出口一起缓存。
# 规则和 Rust 版一致（tests/shared/security.json）
KEY_RE = re.compile(r"sk-ant-([a-z]+)[0-9]{0,3}-[A-Za-z0-9_-]{16,}")
KEY_KINDS = {"api": "API Key", "admin": "管理 Key", "sid": "网页登录凭据", "oat": "登录凭据", "ort": "登录凭据"}
HISTORY_SCAN_BYTES = 4 * 1024 * 1024  # 每个历史文件只看最后这么多
HISTORY_FILES = (".bash_history", ".zsh_history", ".histfile", ".sh_history", ".local/share/fish/fish_history",
                 ".local/share/powershell/PSReadLine/ConsoleHost_history.txt")
HOOK_RUNNERS = ("python", "python3", "py", "node", "bash", "sh", "zsh", "fish", "pwsh", "powershell", "cmd", "npx", "npm",
                "uvx", "uv", "bunx", "bun", "deno", "env", "sudo", "exec", "nohup", "run")
# 远程控制软件：(进程名，小写、不带 .exe) → 给人看的名字
REMOTE_APPS = (("todesk", "ToDesk"), ("todesk_service", "ToDesk"), ("sunloginclient", "向日葵"), ("awesun", "向日葵"),
               ("teamviewer", "TeamViewer"), ("teamviewer_service", "TeamViewer"), ("teamviewerd", "TeamViewer"),
               ("anydesk", "AnyDesk"), ("rustdesk", "RustDesk"), ("quickassist", "Windows 快速助手"),
               ("remoting_host", "Chrome 远程桌面"), ("remoting_me2me_host", "Chrome 远程桌面"), ("srserver", "Splashtop"),
               ("parsecd", "Parsec"), ("winvnc", "VNC"), ("tvnserver", "VNC"), ("x11vnc", "VNC"), ("xrdp", "xrdp"))
LAN_PROBE_SECS = 1  # 拿本机的局域网地址连面板、代理的端口，最多等多久
AUTO_RUN_SHOWN = 6  # 钩子、MCP 服务器各列几个名字
ACTIVE_SESSIONS_TIP = "到 claude.ai 的“设置 → 账号 → 活动会话”（claude.ai/settings/account）看看登录着的设备，有不认识的就结束它。"
HISTORY_KEY_ADVICE = ("在命令行里直接写的密钥会被记进历史文件，拿到这台电脑、备份或同步盘的人都能看到。清掉：点“清掉这几条命令”，"
                      "或者运行 cam history --clean，只去掉带密钥的那几条命令，别的历史不动。开着的终端里敲过密钥的，关它之前先在里面运行 "
                      "unset HISTFILE（zsh / bash），不然它退出时又写回去。以后不留：用 read -s 名字 输入密钥再 export 名字（PowerShell 用 Read-Host）。"
                      "API Key 和管理 Key 长期有效，不放心就到发 Key 的地方作废后新建一个；"
                      "登录凭据会自动过期换新，不放心就" + ACTIVE_SESSIONS_TIP[:-1] + "，再重新登录。")
HISTORY_CLEANED_NOTE = "开着的终端里要是敲过密钥，关它之前先在里面运行 unset HISTFILE（zsh / bash），不然它退出时又把那条命令写回去"
PERM_BYPASS_ADVICE = ("这样 Claude Code 跑任何命令、改任何文件都不再问你。它读到的网页、文件、代码仓库里要是藏着恶意指令（提示注入），"
                      "可能直接删文件或把密钥发出去。只在虚拟机、容器这类隔离环境里这样用；平时去掉这一项，常用的命令在 permissions.allow 里单独放行。")
PANEL_LAN_ADVICE = ("面板走的是没加密的 HTTP，地址里带着访问令牌，拿到令牌就能查看、切换你的账号。没加密的 Wi-Fi 上别人能截到；"
                    "有加密的网络上同一个网络的人也能打开面板的页面（没有令牌进不去）。不用手机看就关掉局域网访问"
                    "（cam serve 不加 --lan，桌面版在设置里关掉“允许局域网访问”）；在外面要用，换成 Tailscale 这类组网工具。")
PROXY_LAN_ADVICE = ("代理软件里的“允许局域网连接（Allow LAN）”开着：同一个网络里的人能借你的代理上网，流量从你的出口出去。"
                    "家里、公司的网络一般不要紧，只提醒、不扣分；连公共 Wi-Fi 时最好关掉，要给手机用就给代理设上用户名和密码。")
CONFIG_PERM_ADVICE = ("这个文件里有账号邮箱、组织、项目列表和 MCP 服务器的配置（可能带着密钥）。电脑只有你自己用就不要紧，只提醒、不扣分；"
                      "要收紧的话：chmod 600 {path}")
AUTO_RUN_ADVICE = ("钩子会在 Claude Code 的特定时刻自动运行命令，MCP 服务器是 Claude Code 能调用的外部程序。"
                   "MCP 服务器拥有的权限取决于它的实现：有的能读写你的文件、执行命令、访问网络、调用第三方 API，"
                   "甚至能用你的身份操作（浏览器插件、邮件客户端等）——装之前要确认来源可信。"
                   "看看有没有不是你自己加的：钩子在 Claude Code 的 settings.json 的 hooks 里（在 Claude Code 里输入 /hooks 也能看），"
                   "MCP 服务器用 claude mcp list 查、claude mcp remove 名字 删。只列出来，不扣分。")
REMOTE_APP_ADVICE = ("远程控制软件开着时，别人拿到设备代码和密码就能连进来，直接用你登录着的 Claude 网页和 Claude Code。不用时退出，"
                     "别把代码和密码告诉别人；自称客服、要你装远程软件“帮你处理”的，多半是骗子。只列出来，不扣分。")

CC_SETTINGS_SHOWN = 3  # 评分卡上最多写出几条本机设置，其余只说个数；完整清单在“一键清理”里
STORE_EXPOSED_ADVICE = ("里面是能直接用的登录，传到云端、推送出去别人就能拿到。把目录挪回本机的普通位置（cam 的账号库默认在 ~/.claude-accounts）；在 git 仓库里的加进 .gitignore，已经提交过的要从历史里清掉，并把涉及的账号重新登录一次。")
OLD_BACKUPS_ADVICE = ("移除账号、退出登录时留下的备份不会自动清理。确认用不着了：cam backups 看清单，cam backups --clean 清掉（删了找不回来）。")
ROOT_CA_ADVICE = ("根证书的主人可以解密这台电脑上的 HTTPS，包括登录。公司的安全网关、杀毒软件、抓包工具都会装，认识的不用管；不认识的到系统的证书管理里看一下来历，不需要就删掉。cam 认不出是谁装的。")
MCP_RISK_ADVICE = ("http 地址：内容在路上没有加密，能换成 https 就换。没锁版本：上游的包被人动了手脚，下次启动就会在你的电脑上运行，把版本写死（包名@版本号）。别人能改的钩子脚本：收紧权限（chmod go-w 文件和所在目录）。")
TRANSCRIPT_KEY_ADVICE = ("对话记录是明文存在这台电脑上的。最稳妥的是到 Claude Console 把这把密钥作废、换一把新的；示例里的假密钥也会被算进来，确认是假的就不用管。cam 只数有几处，不保存密钥。")
CLAUDE_BINARY_ADVICE = ("校验和对不上：可能是下载不完整，也可能被别的工具改过（有些“汉化”“破解”补丁会改它），重新装一份官方的：claude install --force。PATH 里谁都能写的目录：别人在里面放一个也叫 claude 的程序，你运行到的就是它，把这个目录从 PATH 里拿掉或者收紧权限。")


def security2_items(env, env_old=""):
    """安全项第二批 → 提醒条目（env 是 local_env() 的结果，用里面的 security2）。规则和 Rust 版 health::security2_items 一致
    （tests/shared/environment_risk.json）。"""
    s2 = (env or {}).get("security2")
    if not isinstance(s2, dict):
        return []
    num = lambda v: v if isinstance(v, int) and not isinstance(v, bool) else 0  # noqa: E731
    strs = lambda v: [x for x in v if isinstance(x, str) and x] if isinstance(v, list) else []  # noqa: E731
    more = lambda lines: lines[:SECURITY2_SHOWN] + ([f"另有 {len(lines) - SECURITY2_SHOWN} 处"] if len(lines) > SECURITY2_SHOWN else [])  # noqa: E731
    out = []
    ex = [e for e in s2.get("exposed") or [] if isinstance(e, dict) and isinstance(e.get("path"), str) and e["path"]] if isinstance(s2.get("exposed"), list) else []
    if ex:
        def line(e):
            what = "cam 的账号库" if e.get("what") == "cam" else "Claude Code 的登录凭据"
            if e.get("how") == "sync":
                return f"{what}在 {e.get('name') or '网盘'} 的同步目录里：{e['path']}"
            if e.get("how") == "git_tracked":
                return f"{what}已经被 git 记录，推送出去就带着它：{e['path']}"
            return f"{what}在一个 git 仓库的目录里，没有被忽略：{e['path']}"
        serious = any(e.get("how") in ("sync", "git_tracked") for e in ex)
        out.append({"kind": "store_exposed", "level": "warn" if serious else "info",
                    "text": ("保存的登录会被带出这台电脑" if serious else "保存的登录放在 git 仓库的目录里") + env_old,
                    "lines": more([line(e) for e in ex]), "advice": STORE_EXPOSED_ADVICE})
    ob = s2.get("old_backups")
    if isinstance(ob, dict) and num(ob.get("n")) > 0:
        out.append({"kind": "old_backups", "level": "info",
                    "text": f"备份目录里有 {ob['n']} 份放了 {OLD_BACKUP_DAYS} 天以上的备份（最早的是 {num(ob.get('days'))} 天前），里面可能有还能用的登录" + env_old,
                    "advice": OLD_BACKUPS_ADVICE})
    rc = s2.get("root_cas")
    if isinstance(rc, dict) and num(rc.get("n")) > 0:
        names = strs(rc.get("names"))
        out.append({"kind": "root_ca", "level": "info",
                    "text": f"这台电脑上有 {rc['n']} 张自己加的根证书" + (f"：{'、'.join(names)}{' 等' if rc['n'] > len(names) else ''}" if names else "") + env_old,
                    "advice": ROOT_CA_ADVICE})
    mr = s2.get("mcp_risk")
    if isinstance(mr, dict):
        lines = ([f"MCP {x} 用的是没加密的 http 地址" for x in strs(mr.get("http"))]
                 + [f"MCP {x} 每次启动都从网上拉最新版（没锁版本）" for x in strs(mr.get("unpinned"))]
                 + [f"钩子脚本 {x} 这台电脑上别的用户也能改" for x in strs(mr.get("hook_writable"))])
        if lines:
            out.append({"kind": "mcp_risk", "level": "info", "text": f"MCP 和钩子里有 {len(lines)} 处要留意" + env_old,
                        "lines": more(lines), "advice": MCP_RISK_ADVICE})
    tk = s2.get("transcript_keys")
    if isinstance(tk, dict) and num(tk.get("hits")) > 0:
        projects = strs(tk.get("projects"))
        out.append({"kind": "transcript_key", "level": "warn",
                    "text": f"Claude Code 的对话记录里有 {tk['hits']} 处像 Claude 密钥的内容（{num(tk.get('files'))} 个会话文件"
                            + (f"，在 {'、'.join(projects)}" if projects else "") + "）" + ("，还没扫完" if tk.get("partial") is True else "") + env_old,
                    "advice": TRANSCRIPT_KEY_ADVICE})
    cb = s2.get("claude_bin")
    if isinstance(cb, dict):
        mm = cb.get("mismatch")
        lines = ([f"{mm['path']} 的校验和，和 Anthropic 公布的 {mm.get('version') or '这个版本'} 对不上"]
                 if isinstance(mm, dict) and isinstance(mm.get("path"), str) and mm["path"] else [])
        lines += [f"PATH 里排在 claude 前面的 {d} 谁都能往里放文件" for d in strs(cb.get("path_writable"))]
        if cb.get("path_relative") is True:
            lines.append("PATH 里排在 claude 前面的有“当前目录”：在别人给的文件夹里运行 claude，可能运行到里面的同名程序")
        if lines:
            out.append({"kind": "claude_binary", "level": "warn", "text": f"运行的 claude 程序有 {len(lines)} 处要留意" + env_old,
                        "lines": more(lines), "advice": CLAUDE_BINARY_ADVICE})
    return out


CC_SETTINGS_ADVICE = ("第三方中转、API Key 这类设置会让 Claude Code 不用订阅登录、或者把请求发到别处，切换账号可能看起来不生效；"
                      "多装的 claude 容易出现“升级了却没生效”。完整清单在环境页的“一键清理”里（命令行：cam env fix），默认只列出来，"
                      "确认了才改。是你自己设的（公司网关、按量计费的 API Key）就不用管。")


KEY_ENV_KIND = "环境变量里设的 Key"  # 把 Key 直接写进 SESSION_SECRET_ENV 那几样环境变量的命令（中转的 Key 不是 sk-ant- 开头，靠这个认）
KEY_VALUE_MIN = 8  # 值至少这么长才当它是写死的 Key
_KEY_NAME_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
_KEY_BLANK, _KEY_QUOTE = frozenset(b" \t"), frozenset(b"\"'")
_KEY_NOT_LITERAL = frozenset(b"$%<({`")   # 值以这些开头的是引用别的变量、命令的结果、模板，不是写死的 Key
_KEY_VALUE_END = frozenset(b" \t\"';|&<>)")


def _key_setter_before(head):
    """名字前面是不是 setx / set（fish 的 set -gx 名字 值，cmd 的 setx 名字 值）：往前跳过 -x、/M 这样的选项，看前一个词。
    词里 ; & | ( 之后的才算（“: 1700000000:0;setx”是 zsh 带时间的历史）。"""
    for tok in reversed(head.replace(b"\t", b" ").split(b" ")):
        if not tok or tok[:1] in (b"-", b"/"):
            continue
        for c in b";&|(":
            tok = tok[tok.rfind(bytes([c])) + 1:]
        return tok.lower() in (b"set", b"setx")
    return False


def _key_assignment(b):
    """key_assignment 的本体，按字节看（和 Rust 版逐字节一样）。"""
    n = len(b)
    for name in SESSION_SECRET_ENV:
        nb, start = name.encode(), 0
        while True:
            i = b.find(nb, start)
            if i < 0:
                break
            j = start = i + len(nb)
            if (i > 0 and b[i - 1] in _KEY_NAME_BYTES) or (j < n and b[j] in _KEY_NAME_BYTES):
                continue  # 是别的名字的一部分（MY_ANTHROPIC_API_KEY、ANTHROPIC_API_KEY_FILE）
            if j < n and b[j] in _KEY_QUOTE:  # "名字": …、("名字", …
                j += 1
            k = j
            while k < n and b[k] in _KEY_BLANK:
                k += 1
            if k < n and b[k] in b"=:,":
                v = k + 1
                while v < n and b[v] in _KEY_BLANK:
                    v += 1
                quoted = v < n and b[v] in _KEY_QUOTE
                # 冒号、逗号后面的，等号后面隔了空格的：带引号才是写死的值（PowerShell 里不带引号的是命令，sh 里“名字= 值”是另一回事）
                if (b[k] != ord("=") or v > k + 1) and not quoted:
                    continue
                v += quoted
            elif k > j and _key_setter_before(b[:i]):
                v = k + (b[k] in _KEY_QUOTE if k < n else 0)
            else:
                continue
            if v < n and b[v] not in _KEY_NOT_LITERAL:
                e = v
                while e < n and b[e] not in _KEY_VALUE_END:
                    e += 1
                if e - v >= KEY_VALUE_MIN:
                    return True
    return False


def key_assignment(line):
    """这一行是不是把 Key 直接写进了那几样环境变量（SESSION_SECRET_ENV）：export 名字=值、名字=值 claude、$env:名字 = "值"、
    set 名字=值、setx 名字 值、fish 的 set -gx 名字 值、JSON 里的 "名字": "值"、SetEnvironmentVariable("名字", "值")。
    值要像个写死的 Key：至少 KEY_VALUE_MIN 个字符，不是 $变量、%变量%、$(命令) 这类引用。只说是不是，值不出这个函数。
    规则和 Rust 版 health::key_assignment 一致（tests/shared/security.json 的 key_assignment）。"""
    return _key_assignment(str(line or "").encode("utf-8", "replace"))


def scan_keys(text):
    """一段文字里有几行带着密钥、都是哪几类：{"count", "kinds"}（去重排好序）。两种：Claude 的密钥（sk-ant- 开头，KEY_KINDS 里的说法），
    和把 Key 直接写进环境变量的命令（key_assignment，记成 KEY_ENV_KIND；这一行已经有 sk-ant- 的就不重复记）。
    只数不留：密钥本身不出这个函数。"""
    count, kinds = 0, set()
    for line in str(text or "").splitlines():
        found = KEY_RE.findall(line)
        if found:
            count += 1
            kinds.update(KEY_KINDS.get(k, "密钥") for k in found)
        elif key_assignment(line):
            count += 1
            kinds.add(KEY_ENV_KIND)
    return {"count": count, "kinds": sorted(kinds)}


KEY_RE_B = re.compile(KEY_RE.pattern.encode())
HISTORY_CLEAN_MAX = 64 * 1024 * 1024  # 比这还大的历史文件不替人改


def history_flavor(path):
    """历史文件是哪种写法（一条命令占几行各不一样）：fish / powershell / sh（bash、zsh 和别的）。"""
    name = os.path.basename(str(path)).lower()
    return "fish" if name == "fish_history" else "powershell" if name == "consolehost_history.txt" else "sh"


def clean_history(raw, flavor):
    """命令历史文件的内容（bytes）去掉带密钥的那几条命令：(新内容, 去掉了几条)。别的行一个字节都不动。
    一条命令可能占好几行，整条去掉，不留半截：

    - sh（bash / zsh）：行尾是单数个反斜杠的接着下一行；bash 记了时间的，命令前面那行“#一串数字”跟着一起去掉
    - powershell：行尾是反引号的接着下一行
    - fish：从“- cmd:”到下一个“- cmd:”之前（后面跟着的 when、paths 一起）

    哪一行算带密钥：有 sk-ant- 开头的密钥（KEY_RE），或者把 Key 直接写进环境变量（key_assignment）。
    和 Rust 版 health::clean_history 一致（tests/shared/security.json 的 clean_history）。"""
    parts = raw.split(b"\n")
    segs = [x + b"\n" for x in parts[:-1]] + ([parts[-1]] if parts[-1] else [])
    body = _strip_eol
    stamp = lambda x: len(x) >= 10 and x[:1] == b"#" and x[1:].isdigit()  # noqa: E731
    if flavor == "powershell":
        goes_on = lambda x: x.endswith(b"`")  # noqa: E731
    else:
        goes_on = lambda x: (len(x) - len(x.rstrip(b"\\"))) % 2 == 1  # noqa: E731
    out, removed, i, n = [], 0, 0, len(segs)
    while i < n:
        if flavor == "fish":
            j = i + 1
            while j < n and not segs[j].startswith(b"- cmd:"):
                j += 1
        else:
            j = i + 1 if flavor == "sh" and i + 1 < n and stamp(body(segs[i])) else i
            while j + 1 < n and goes_on(body(segs[j])):
                j += 1
            j += 1
        if any(KEY_RE_B.search(x) or _key_assignment(x) for x in map(body, segs[i:j])):
            removed += 1
        else:
            out.extend(segs[i:j])
        i = j
    return b"".join(out), removed


def _strip_eol(seg):
    """一行去掉行尾的换行（\\n 或 \\r\\n）。"""
    seg = seg[:-1] if seg.endswith(b"\n") else seg
    return seg[:-1] if seg.endswith(b"\r") else seg


def history_clean(apply=False):
    """命令历史里带密钥的命令：{"files": [{"path", "removed"} 或 {"path", "error"}], "removed": 一共几条, "applied"}，
    只列带着的文件。apply=True 才真的改：只去掉那几条命令（clean_history），别的不动；不留备份（备份里还会有密钥）。

    写的时候先写到旁边的临时文件再换上去，权限照原来的；从读完到换上去之间文件又变了（终端刚好在写）就重来，
    三次都不行就不动它。符号链接改的是它指向的那个文件。开着的终端内存里还有那条命令，退出时可能又写回去，
    cam 管不到：清完再提醒一次（HISTORY_CLEANED_NOTE）。"""
    files, total, seen = [], 0, set()
    for p in history_files():
        real = os.path.realpath(p)
        if real in seen:
            continue
        seen.add(real)
        try:
            st = os.stat(real)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > HISTORY_CLEAN_MAX:
            if history_keys_in(real):
                files.append({"path": short_path(p), "error": f"文件太大（{st.st_size // 1024 // 1024} MB），没动它，要自己清"})
            continue
        flavor, n, err = history_flavor(real), 0, None
        for _ in range(3):
            try:
                st = os.stat(real)
                with open(real, "rb") as f:
                    raw = f.read()
            except OSError as e:
                err = errtext(e)
                break
            new, n = clean_history(raw, flavor)
            err = None
            if not n or not apply:
                break
            tmp = real + ".cam-tmp"
            try:
                if os.path.lexists(tmp):
                    os.remove(tmp)  # 上次没清完留下的
                # 只新建：那个位置要是又有了东西（哪怕是个链接）就不写，不跟着它走
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(new)
                    f.flush()
                    os.fsync(f.fileno())  # 先落盘再换上去：换完马上断电也不会剩一个空文件
                if not IS_WIN:
                    os.chmod(tmp, stat.S_IMODE(st.st_mode))
                now = os.stat(real)
                if (now.st_size, now.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
                    err = "清的时候它一直在变（有终端正在写），没动它，稍后再试"
                    os.remove(tmp)
                    continue
                os.replace(tmp, real)
                break
            except OSError as e:
                err = errtext(e)
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                break
        if err:
            files.append({"path": short_path(p), "error": err})
        elif n:
            files.append({"path": short_path(p), "removed": n})
            total += n
    return {"files": files, "removed": total, "applied": bool(apply)}


def refresh_history_keys(store):
    """清完命令历史以后：缓存的环境检测里 history_keys 那一项换成现在的（不重跑整套检测），评分变了就记一笔。返回最新的数据。
    没变就什么都不写。"""
    now = history_keys()
    env = (store.load().get("region") or {}).get("env")
    if not isinstance(env, dict) or env.get("history_keys", now) == now:  # 先不加锁看一眼
        return store.load()
    with store.lock():
        data = store.load()
        env = (data.get("region") or {}).get("env")
        if isinstance(env, dict) and "history_keys" in env:
            env["history_keys"] = now
            store.save(data)
    note_risk(store)
    return store.load()


def history_clean_view(store, apply):
    """POST /api/history/clean：{"apply": true} 才真的清；返回 history_clean 的结果，清了的话带上 note 和最新的 state。"""
    res = history_clean(apply=bool(apply))
    if res["applied"]:
        res["note"] = HISTORY_CLEANED_NOTE if res["removed"] else ""
        res["state"] = public_state(store, refresh_history_keys(store))
    return res


def cmd_history(store, args):
    """cam history：命令历史里留着的密钥在哪些文件、各有几条命令。--clean 去掉这几条命令（别的历史不动，不留备份：
    备份里还会有密钥）；去之前问一句，-y 不问。"""
    plan = history_clean(apply=False)
    for f in plan["files"]:
        if f.get("error"):
            print(color(f"  {f['path']}：{f['error']}", "y"))
    todo = [f for f in plan["files"] if f.get("removed")]
    if not todo:
        if not plan["files"]:
            refresh_history_keys(store)  # 人自己清过了：环境里那条提醒跟着换成现在的
        print("命令历史里没有找到密钥（看的是 sk-ant- 开头的，和把 Key 直接写进 ANTHROPIC_API_KEY 这类环境变量的命令）")
        return 0
    print(f"命令历史里有 {plan['removed']} 条命令带着密钥：")
    for f in todo:
        print(f"  {f['path']}  {f['removed']} 条")
    if not args.clean:
        print("清掉：cam history --clean（只去掉这几条命令，别的历史不动；不留备份，备份里还会有密钥）")
        return 0
    if not (args.yes or confirm(f"去掉这 {plan['removed']} 条命令？去掉了找不回来")):
        print("没有动（非交互环境要加 -y）")
        return 1
    res = history_clean(apply=True)
    refresh_history_keys(store)
    bad = [f for f in res["files"] if f.get("error")]
    for f in res["files"]:
        print(color(f"  ✗ {f['path']}：{f['error']}", "r") if f.get("error") else f"  ✓ {f['path']}  去掉 {f['removed']} 条")
    print(f"✓ 已去掉 {res['removed']} 条命令" + (f"；{len(bad)} 个文件没清成" if bad else ""))
    if res["removed"]:
        print(HISTORY_CLEANED_NOTE)
        print("长期有效的 Key（API Key、中转的 Key）要是不放心，到发 Key 的地方作废后新建一个。")
    return 1 if bad else 0


def history_keys_in(path):
    """这个历史文件最后 HISTORY_SCAN_BYTES 里有几行带着密钥（history_keys 的一个文件）。读不了是 0。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - HISTORY_SCAN_BYTES))
            return scan_keys(f.read().decode("utf-8", "replace"))["count"]
    except OSError:
        return 0


def history_files():
    """要看的命令历史文件：bash / zsh / fish / PowerShell 的，HISTFILE 指的，macOS 终端按窗口存的 ~/.zsh_sessions。
    测试用 CAM_TEST_HISTORY 直接给文件列表（用系统的路径分隔符隔开，空字符串：一个都不看）。"""
    t = os.environ.get("CAM_TEST_HISTORY")
    if t is not None:
        return [p for p in t.split(os.pathsep) if p]
    h = home()
    paths = [os.path.join(h, *n.split("/")) for n in HISTORY_FILES]
    if os.environ.get("HISTFILE"):
        paths.append(os.path.expanduser(os.environ["HISTFILE"]))
    if IS_WIN and os.environ.get("APPDATA"):
        paths.append(os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "PowerShell", "PSReadLine", "ConsoleHost_history.txt"))
    try:
        sessions = sorted(n for n in os.listdir(os.path.join(h, ".zsh_sessions")) if n.endswith(".history"))
    except OSError:
        sessions = []
    paths += [os.path.join(h, ".zsh_sessions", n) for n in sessions[:50]]
    return list(dict.fromkeys(paths))


def history_keys():
    """命令历史里留着 Claude 密钥的文件：[{"path", "count", "kinds"}]，没有是 []。每个文件只读最后 HISTORY_SCAN_BYTES。"""
    out = []
    for p in history_files():
        try:
            with open(p, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - HISTORY_SCAN_BYTES))
                raw = f.read()
        except OSError:
            continue
        r = scan_keys(raw.decode("utf-8", "replace"))
        if r["count"]:
            out.append({"path": short_path(p), "count": r["count"], "kinds": r["kinds"]})
    return out


def hook_name(cmd):
    """钩子命令给人看的名字：跳过解释器（python3、node、bash…）、选项和 X=1 这样的变量，取第一个真正的程序 / 脚本的文件名。
    命令里别的东西（参数里可能有密钥）不显示。"""
    for tok in str(cmd or "").split():
        t = tok.strip("\"'")
        if not t or t.startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            continue
        base = re.split(r"[\\/]", t)[-1]
        low = base.lower()
        low = low[:-4] if low.endswith(".exe") else low
        if low in HOOK_RUNNERS or re.fullmatch(r"python3\.[0-9]+", low):
            continue
        return base[:40] or "?"
    return "?"


def settings_security(docs):
    """Claude Code 的几份设置（[(路径, 内容)]）里和安全有关的：(设成不问就执行的那份的路径或 None, ["事件 → 钩子名"]（去重，
    cam 自己装的红绿灯钩子不算）)。"""
    bypass, hooks = None, []
    for path, s in docs:
        if not isinstance(s, dict):
            continue
        perms = s.get("permissions")
        if bypass is None and isinstance(perms, dict) and perms.get("defaultMode") == "bypassPermissions":
            bypass = path
        hk = s.get("hooks")
        for event, groups in (hk.items() if isinstance(hk, dict) else ()):
            for g in groups if isinstance(groups, list) else ():
                for h in (g.get("hooks") if isinstance(g, dict) else None) or ():
                    cmd = h.get("command") if isinstance(h, dict) and h.get("type", "command") == "command" else None
                    if cmd and not HOOK_MARK.search(str(cmd)):  # cam 自己装的（红绿灯）不算
                        hooks.append(f"{event} → {hook_name(cmd)}")
    return bypass, list(dict.fromkeys(hooks))


def mcp_servers(d):
    """~/.claude.json 的内容里配的 MCP 服务器：([所有项目都能用的名字]（排好序）, 只在某个项目里用的个数)。"""
    if not isinstance(d, dict):
        return [], 0
    names = sorted(d["mcpServers"]) if isinstance(d.get("mcpServers"), dict) else []
    projects = d.get("projects") if isinstance(d.get("projects"), dict) else {}
    local = sum(len(p["mcpServers"]) for p in projects.values() if isinstance(p, dict) and isinstance(p.get("mcpServers"), dict))
    return names, local


def auto_run_info():
    """Claude Code 会自动运行的东西：{"hooks": [前几个], "hooks_n", "mcp": [前几个], "mcp_n", "mcp_local"}；都没有是 None。"""
    docs = []
    for p in [os.path.join(claude_config_dir(), n) for n in ("settings.json", "settings.local.json")] + managed_settings_paths():
        try:
            docs.append((short_path(p), read_json(p, None)))
        except CamError:
            continue
    bypass, hooks = settings_security(docs)
    try:
        names, local = mcp_servers(read_json(claude_json_file(), {}))
    except CamError:
        names, local = [], 0
    info = None
    if hooks or names or local:
        info = {"hooks": hooks[:AUTO_RUN_SHOWN], "hooks_n": len(hooks), "mcp": names[:AUTO_RUN_SHOWN], "mcp_n": len(names),
                "mcp_local": local}
    return bypass, info


def config_file_mode():
    """~/.claude.json 这台电脑上别的用户读不读得到：读得到返回它的权限（"644" 这样），否则 None（Windows 不看）。只看，不改。"""
    if IS_WIN:
        return None
    try:
        mode = os.stat(claude_json_file()).st_mode & 0o777
    except OSError:
        return None
    return f"{mode:o}" if mode & 0o077 else None


def remote_apps(names):
    """进程名 → 正在运行的远程控制软件（REMOTE_APPS 里的说法，去重，按表里的顺序）。进程名不分大小写、可以带路径和 .exe；
    Linux 的进程名最长 15 个字，被截短的也认。"""
    seen = set()
    for n in names:
        b = re.split(r"[\\/]", str(n or "").strip())[-1].lower()
        b = b[:-4] if b.endswith(".exe") else b
        for key, label in REMOTE_APPS:
            if b and (b == key or (len(b) == 15 and key.startswith(b))):
                seen.add(label)
    return [label for label in dict.fromkeys(label for _, label in REMOTE_APPS) if label in seen]


# 本机开着的代理端口：代理软件默认用的端口 → 常见是谁。只从 127.0.0.1 去连，连得上就算开着。和 Rust 版一致（tests/shared/security.json）
LOCAL_PROXY_PORTS = (
    (1080, "SOCKS"), (1086, "Shadowsocks"), (1087, "Shadowsocks / V2Ray"), (2080, "sing-box"), (6152, "Surge"), (6153, "Surge SOCKS"), (7890, "Clash"), (7891, "Clash SOCKS"),
    (7897, "Clash Verge"), (9050, "Tor"), (9150, "Tor 浏览器"), (10808, "V2Ray SOCKS"), (10809, "V2Ray"), (20170, "v2rayA SOCKS"), (20171, "v2rayA"),
)
LOCAL_PORT_SECS = 0.3
LOCAL_PORTS_ADVICE = ("本机在听哪些端口、是哪个程序开的，装在这台电脑上的程序都查得出来（Claude 的客户端也是本机的程序），所以代理软件开没开瞒不住。这里按进"
                      "程名和代理软件默认的端口认，别的软件碰巧用同一个端口也会列上。代理软件不用时退出就没有了；“对所有网卡开着”的，同一个网络里的人也连得到。想看全部：macOS "
                      "用 lsof -nP -iTCP -sTCP:LISTEN，Linux 用 ss -ltnp，Windows 用 netstat -ano。cam 不关它，也不替你藏。扣 5 分：和“默认路由走 VPN / 隧道”一样算一个轻的信号，代理软件退出以后就不扣了。")
# 代理软件的进程名（小写、不带路径和 .exe）：以这些开头的 / 正好是这些的。和 Rust 版一致
PROXY_PROCS_PREFIX = ("clash", "mihomo", "verge-mihomo", "v2ray", "xray", "sing-box", "surge", "shadowsocks", "ss-local", "sslocal",
                      "trojan", "naive", "hysteria", "nekoray", "nekobox", "stash")
PROXY_PROCS_EXACT = ("tor", "brook", "tuic", "privoxy", "gost")
LISTEN_WIDE = ("*", "0.0.0.0", "::", "")  # 在所有网卡上听


def is_proxy_proc(name):
    """进程名像不像代理软件。可以带路径和 .exe，不分大小写。"""
    b = re.split(r"[\\/]", str(name or "").strip())[-1].lower()
    b = b[:-4] if b.endswith(".exe") else b
    return bool(b) and (b in PROXY_PROCS_EXACT or b.startswith(PROXY_PROCS_PREFIX))


def parse_listen(text, flavor):
    """系统命令的输出 → 在听的端口 [{port, addr, proc}]。flavor：lsof（lsof -nP +c 0 -iTCP -sTCP:LISTEN）、ss（ss -ltnp）、
    netstat（Windows 的 netstat -ano -p TCP，proc 是进程号）；UDP 的是 lsof-udp（lsof -nP +c 0 -iUDP）、ss-udp（ss -lunp）、
    netstat-udp（netstat -ano -p UDP），这几种每条多一个 udp: True，已经连到对方的（地址里带 ->）不算。
    addr 去掉方括号和 %网卡；看不懂的行跳过。"""
    out = []
    for line in str(text or "").splitlines():
        f = line.split()
        local = proc = None
        if flavor == "lsof":
            if len(f) >= 3 and f[-1] == "(LISTEN)":
                local, proc = f[-2], f[0].replace("\\x20", " ")
        elif flavor == "ss":
            if len(f) >= 5 and f[0] == "LISTEN":
                m = re.search(r'users:\(\("([^"]*)"', line)
                local, proc = f[3], m.group(1) if m else ""
        elif flavor == "netstat":
            if len(f) >= 5 and f[0].upper() == "TCP" and f[2] in ("0.0.0.0:0", "[::]:0"):
                local, proc = f[1], f[4]
        elif flavor == "lsof-udp":
            if len(f) >= 3 and f[-2] == "UDP":
                local, proc = f[-1], f[0].replace("\\x20", " ")
        elif flavor == "ss-udp":
            if len(f) >= 5 and f[0] == "UNCONN":
                m = re.search(r'users:\(\("([^"]*)"', line)
                local, proc = f[3], m.group(1) if m else ""
        elif flavor == "netstat-udp":
            if len(f) >= 4 and f[0].upper() == "UDP" and f[2] == "*:*":
                local, proc = f[1], f[3]
        if not local or ":" not in local or "->" in local:
            continue
        addr, _, port = local.rpartition(":")
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 0 < int(port) < 65536:
            continue
        out.append({"port": int(port), "addr": addr.strip("[]").split("%")[0], "proc": proc})
        if flavor.endswith("-udp"):
            out[-1]["udp"] = True
    return out


def listen_summary(socks):
    """在听的端口 → {n: 一共几个 TCP 端口, proxy: [{port, name, proc, wide}]}。proxy 只留代理软件的：进程名像（is_proxy_proc）或者端口是
    LOCAL_PROXY_PORTS 里的；一个端口一条，按端口号排；wide：在所有网卡上听。UDP 的（udp: True）只看进程名（默认端口说的是 TCP），
    留下的带 udp: True，排在同号的 TCP 后面，不算进 n。"""
    names = dict(LOCAL_PROXY_PORTS)
    by = {}
    for x in socks:
        udp = x.get("udp") is True
        e = by.setdefault((x["port"], udp), {"port": x["port"], "name": "" if udp else names.get(x["port"], ""), "proc": "", "wide": False})
        e["proc"] = e["proc"] or x["proc"]
        e["wide"] = e["wide"] or x["addr"] in LISTEN_WIDE
        if udp:
            e["udp"] = True
    return {"n": sum(1 for _, udp in by if not udp),
            "proxy": [e for _, e in sorted(by.items()) if e["name"] or is_proxy_proc(e["proc"])]}


def listen_entries(env):
    """环境快照里的 listen → 要列出来的 [{port, name, proc, wide}]：名字按 LOCAL_PROXY_PORTS 重新对一遍，既不是默认端口、
    也没有进程名的不要，按端口号排。"""
    names = dict(LOCAL_PROXY_PORTS)
    by = {}
    for p in (env or {}).get("listen") or []:
        port = p.get("port") if isinstance(p, dict) else None
        if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
            continue
        udp = p.get("udp") is True
        e = {"port": port, "name": "" if udp else names.get(port, ""), "proc": p["proc"] if isinstance(p.get("proc"), str) else "",
             "wide": p.get("wide") is True, "udp": udp}
        if e["name"] or e["proc"]:
            by[(port, udp)] = e
    return [by[k] for k in sorted(by)]


def listen_text(env):
    """“本机开着的代理端口”那一条的正文，没有要列的是 ""。"""
    parts = []
    for e in listen_entries(env):
        bits = ["UDP"] if e["udp"] else [e["name"]] if e["name"] else []
        if e["proc"]:
            bits.append("进程 " + e["proc"])
        if e["wide"]:
            bits.append("对所有网卡开着")
        parts.append(f"{e['port']}（{'，'.join(bits)}）")
    if not parts:
        return ""
    n = (env or {}).get("listen_n")
    more = f"；这次看到本机一共 {n} 个端口在听" if isinstance(n, int) and not isinstance(n, bool) and n > 0 else ""
    return "本机开着代理软件的端口：" + "、".join(parts) + more


def listen_sockets():
    """问系统现在哪些端口在听（TCP 和 UDP），[{port, addr, proc}]，UDP 的带 udp: True；查不出来是 []。
    不是管理员时别的用户的进程看不到。"""
    def ask(cmd, flavor):
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=10, **NO_WINDOW)
        return parse_listen(r.stdout, flavor)

    try:
        if IS_WIN:
            socks = ask(["netstat", "-ano", "-p", "TCP"], "netstat") + ask(["netstat", "-ano", "-p", "UDP"], "netstat-udp")
            try:
                names = {str(pid): name for pid, _, name, *_ in windows_processes(WIN_PROCS_SECS)}
            except OSError:
                names = {}
            for x in socks:
                x["proc"] = names.get(x["proc"], "")
            return socks
        if IS_MAC:
            return ask(["lsof", "-nP", "+c", "0", "-iTCP", "-sTCP:LISTEN"], "lsof") + ask(["lsof", "-nP", "+c", "0", "-iUDP"], "lsof-udp")
        return ask(["ss", "-ltnp"], "ss") + ask(["ss", "-lunp"], "ss-udp")
    except (OSError, subprocess.SubprocessError):
        return []


def local_port_labels(ports):
    """端口号 → [{port, name}]：只留 LOCAL_PROXY_PORTS 里有的，去重，按端口号从小到大。"""
    names = dict(LOCAL_PROXY_PORTS)
    return [{"port": p, "name": names[p]} for p in sorted({p for p in ports if isinstance(p, int) and not isinstance(p, bool) and p in names})]


def local_ports():
    """本机开着的代理端口：(要列的 [{port, name, proc, wide}], 一共几个端口在听 或 None)。先问系统（listen_sockets），
    再从 127.0.0.1 把默认端口连一遍（别的用户开的进程系统不给看），连得上、前面又没有的补上。只连一下，不发数据。
    测试用 CAM_TEST_LISTEN="7890,1080"（空字符串：都没开），这时不问系统。"""
    t = os.environ.get("CAM_TEST_LISTEN")
    if t is not None:
        return [dict(p, proc="", wide=False) for p in local_port_labels([int(x) for x in t.split(",") if x.strip().isdigit()])], None

    def _open(port):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=LOCAL_PORT_SECS):
                return port
        except OSError:
            return None

    summary = listen_summary(listen_sockets())
    have = {e["port"] for e in summary["proxy"] if not e.get("udp")}
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
    with ThreadPoolExecutor(max_workers=len(LOCAL_PROXY_PORTS)) as pool:
        extra = local_port_labels([p for p in pool.map(_open, [p for p, _ in LOCAL_PROXY_PORTS]) if p and p not in have])
    out = sorted(summary["proxy"] + [dict(p, proc="", wide=False) for p in extra], key=lambda e: (e["port"], e.get("udp") is True))
    return out, summary["n"] or None


def process_names():
    """本机在跑的进程名（远程控制软件那一项用），查不出来是 []。测试用 CAM_TEST_PROCS="ToDesk.exe,foo"。"""
    t = os.environ.get("CAM_TEST_PROCS")
    if t is not None:
        return [x for x in t.split(",") if x]
    try:
        if IS_WIN:
            return [name for _, _, name, *_ in windows_processes(WIN_PROCS_SECS)]
        return subprocess.run(["ps", "-A", "-o", "comm="], capture_output=True, text=True, timeout=10).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def lan_exposed():
    """对局域网开放的 cam 面板和本机代理：{"panel": 端口或 None, "proxy": ["127.0.0.1:7890", …]}。
    面板的候选：桌面版设置里开着内置面板和局域网访问的端口、带 --lan 的 cam serve；代理的候选：设在本机（127.0.0.1 / localhost）的。
    拿本机的局域网地址去连这些端口，连得上就是对局域网开着（防火墙拦不拦这里看不出来）。
    测试用 CAM_TEST_LAN_IP 指定局域网地址（空字符串：没有局域网地址），这时不看进程表里的 cam serve。"""
    test_ip = os.environ.get("CAM_TEST_LAN_IP")
    ips = ([test_ip] if test_ip else []) if test_ip is not None else lan_ips()
    out = {"panel": None, "proxy": []}
    if not ips:
        return out
    panel = []
    try:
        d = read_json(os.path.join(cam_home(), "desktop.json"), {})
        if isinstance(d, dict) and d.get("server_enabled") and d.get("lan", True):
            panel.append(int(d.get("port") or 8787))
    except (CamError, ValueError, TypeError):
        pass
    if test_ip is None:
        panel += [serve_port_of(cmd) for _, cmd in process_table() if _is_cam_serve(cmd) and re.search(r"\s--lan(\s|$)", cmd)]
    eps = proxy_endpoints([(k, os.environ[k]) for k in PROXY_ENV_KEYS if os.environ.get(k)] + [("系统设置", p) for p in system_proxy()])
    proxy = [(h, p) for _, h, p in eps if h.lower() in ("127.0.0.1", "localhost", "::1")]
    jobs = {f"panel:{p}": (lambda p=p: port_open(ips[0], p, LAN_PROBE_SECS)) for p in dict.fromkeys(panel)}
    jobs.update({f"proxy:{h}:{p}": (lambda p=p: port_open(ips[0], p, LAN_PROBE_SECS)) for h, p in proxy})
    if not jobs:
        return out
    res = run_parallel(jobs, LAN_PROBE_SECS + 1)
    out["panel"] = next((p for p in dict.fromkeys(panel) if res.get(f"panel:{p}") == ""), None)
    out["proxy"] = [f"{h}:{p}" for h, p in proxy if res.get(f"proxy:{h}:{p}") == ""]
    return out


# ---- 连着的 Wi-Fi 加没加密：开放网络（不要密码）和早就被破解的 WEP，同一个 Wi-Fi 上的人能看到、改动没加密的流量。
# 只读系统自己报的连接信息：Linux 问 NetworkManager（nmcli），macOS 问 system_profiler，Windows 问 netsh；
# 有线、没连 Wi-Fi、读不出来都是 None（不显示，不乱报）。规则和 Rust 版一致（tests/shared/wifi.json）
WIFI_SECS = 8
WIFI_REUSE_SECS = 600  # 同一张网上多久之内不重查（macOS 的 system_profiler 要一两秒）
WIFI_OPEN_WORDS = ("open", "none", "--", "开放", "开放式", "无", "offen", "ouvert", "ouverte", "abierta", "abierto", "aperta", "aberta")
WIFI_ADVICE = ("同一个 Wi-Fi 上的人能看到、改动没加密的流量。公司、商场那种连上后要在网页里登录的 Wi-Fi，系统里也显示没加密，所以只扣 5 分。"
               "Claude 的连接是 HTTPS、有证书校验，内容看不到也改不了；但别在这种网络上忽略证书警告，也别开着 cam 面板的局域网访问。"
               "条件允许就换成要密码的 Wi-Fi，或者用手机热点。")
_WIFI = {"net": None, "t": 0.0, "v": None}


def wifi_security_class(raw):
    """系统报的加密方式归成三类："open"（没加密）、"wep"、"wpa"（WPA / WPA2 / WPA3、企业版 802.1X、OWE 都算加密了）；
    认不出来返回 None。"""
    v = str(raw or "").strip().lower()
    if not v:
        return None
    if "wep" in v:
        return "wep"
    if any(k in v for k in ("wpa", "sae", "802.1x", "rsn", "eap", "owe", "wapi")):
        return "wpa"
    return "open" if v in WIFI_OPEN_WORDS or v.endswith("_none") else None


def parse_nmcli_wifi(text):
    """nmcli -t -f ACTIVE,SSID,SECURITY dev wifi 的输出里正连着的那一行 → {"ssid", "security"}；没有返回 None。
    每行 yes:名字:WPA2 这样，名字里的冒号写成 \\:；SECURITY 是空的或 -- 就是开放网络。"""
    for line in str(text or "").splitlines():
        f = [x.replace("\\:", ":").replace("\\\\", "\\") for x in re.split(r"(?<!\\):", line)]
        if len(f) >= 3 and f[0].strip().lower() == "yes":
            sec = f[2].strip()
            cls = "open" if sec in ("", "--") else wifi_security_class(sec)
            return {"ssid": f[1] or None, "security": cls} if cls else None
    return None


def parse_netsh_wlan(text):
    """netsh wlan show interfaces 的输出里第一块连着的网卡 → {"ssid", "security"}；没连、认不出来返回 None。
    各行的名字跟着系统语言变（Authentication / 身份验证），所以不看名字，看 SSID 那行后面几行的值：
    SSID、BSSID、网络类型、无线电类型、身份验证、密码，第一个认得出加密方式的值就是。"""
    ssid, started, left = None, False, 6
    for line in str(text or "").splitlines():
        k, sep, v = line.partition(":")
        k, v = k.strip(), v.strip()
        if not line.strip():
            if started:
                break
            continue
        if not sep:
            continue
        if not started:
            if k.upper() == "SSID":
                ssid, started = v or None, True
            continue
        if "BSSID" in k.upper():
            continue
        cls = wifi_security_class(v)
        if cls:
            return {"ssid": ssid, "security": cls}
        left -= 1
        if left <= 0:
            break
    return None


def parse_airport_json(text):
    """system_profiler SPAirPortDataType -json 的输出里正连着的网络 → {"ssid", "security"}；没连、认不出来返回 None。
    新版 macOS 没给定位权限时名字是 <redacted>，当作不知道名字。"""
    try:
        d = json.loads(text or "")
    except ValueError:
        return None
    for top in (d.get("SPAirPortDataType") if isinstance(d, dict) else None) or []:
        for iface in (top.get("spairport_airport_interfaces") if isinstance(top, dict) else None) or []:
            cur = iface.get("spairport_current_network_information") if isinstance(iface, dict) else None
            cls = wifi_security_class(cur.get("spairport_security_mode")) if isinstance(cur, dict) else None
            if cls:
                name = cur.get("_name")
                return {"ssid": name if isinstance(name, str) and name and "redacted" not in name.lower() else None, "security": cls}
    return None


def mac_wifi_devices(text):
    """networksetup -listallhardwareports 的输出 → 无线网卡的设备名（["en1"]）；没有无线网卡是空列表。"""
    out, wifi = [], False
    for line in (text or "").splitlines():
        key, _, val = line.partition(":")
        key, val = key.strip().lower(), val.strip()
        if key == "hardware port":
            wifi = "wi-fi" in val.lower() or "airport" in val.lower()
        elif key == "device" and wifi and val:
            out.append(val)
    return out


def mac_wifi_idle():
    """macOS：确定没连着 Wi-Fi（没有无线网卡，或者无线网卡都没连上）返回 True，这时不用去问 system_profiler（它一次要好几秒）。
    网卡列不出来、状态读不出来返回 False，照常去问。"""
    ports = _run_text(["networksetup", "-listallhardwareports"])
    if "hardware port" not in ports.lower():
        return False
    for dev in mac_wifi_devices(ports):
        st = _run_text(["ifconfig", dev])
        if not st.strip() or "status: active" in st:
            return False
    return True


def wifi_info():
    """现在连着的 Wi-Fi：{"ssid": 名字或 None, "security": "open" | "wep" | "wpa"}；有线、没连、读不出来返回 None。
    同一张网上 WIFI_REUSE_SECS 秒内不重查。测试用 CAM_TEST_WIFI="open:CafeFree"（空字符串：没连 Wi-Fi）。"""
    t = os.environ.get("CAM_TEST_WIFI")
    if t is not None:
        sec, _, ssid = t.partition(":")
        return {"ssid": ssid or None, "security": sec} if sec in ("open", "wep", "wpa") else None
    net = net_fingerprint()
    if _WIFI["net"] == net and time.monotonic() - _WIFI["t"] < WIFI_REUSE_SECS:
        return _WIFI["v"]
    try:
        if IS_WIN:
            v = parse_netsh_wlan(windows_env()["wlan"])
        elif IS_MAC:
            v = None if mac_wifi_idle() else parse_airport_json(_run_text(["system_profiler", "SPAirPortDataType", "-json"], timeout=WIFI_SECS))
        else:
            env = dict(os.environ, LC_ALL="C")  # ACTIVE 那一列在别的语言下不是 yes / no
            v = parse_nmcli_wifi(decode_output(subprocess.run(["nmcli", "-t", "-f", "ACTIVE,SSID,SECURITY", "dev", "wifi"],
                                                              capture_output=True, timeout=WIFI_SECS, env=env).stdout))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        v = None
    _WIFI.update(net=net, t=time.monotonic(), v=v)
    return v


# ---- 明文网页有没有被中途改动：取一个内容固定的明文地址（Cloudflare 的 generate_204，本该回一个空的 204），拿到别的东西
# 就是路上有设备在改没加密的流量——要登录的公共 Wi-Fi 的门户页，或者有人往里塞东西。Claude 自己的连接都是 HTTPS、有证书校验，
# 这一项说的是这张网可不可信。直连、不走代理、不跟着跳转，只发一个空请求。“外部 IP 查询”关掉时不做
PLAIN_HTTP_URL = os.environ.get("CAM_PLAIN_HTTP_URL", "http://cp.cloudflare.com/generate_204")
PLAIN_HTTP_SECS = 4
HTTP_TAMPER_ADVICE = ("常见于要先登录的公共 Wi-Fi（门户页），也可能是网络里有人往没加密的流量里塞东西。先在浏览器里完成这个 Wi-Fi 的登录再重新检测；"
                      "登录后还这样，就别在这张网上处理要紧的事。Claude 的连接是 HTTPS、有证书校验，内容改不了，但千万别忽略任何证书警告。")


def plain_http_probe(url=None, timeout=PLAIN_HTTP_SECS):
    """取一下 PLAIN_HTTP_URL：(状态码, Location, 正文开头)；连不上、地址不是 http:// 返回 None。"""
    import http.client  # noqa: PLC0415  用到才加载
    u = urllib.parse.urlsplit(url or PLAIN_HTTP_URL)
    if u.scheme != "http" or not u.hostname:
        return None
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        conn.request("GET", u.path or "/", headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        r = conn.getresponse()
        return r.status, r.getheader("Location") or "", r.read(200).decode("utf-8", "replace")
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()


def plain_http_verdict(status, location, body):
    """plain_http_probe 拿到的东西对不对：空的 204 是 {"ok": True}；不是就是被改了，{"ok": False, "got": 拿到了什么}。
    和 Rust 版 health::plain_http_verdict 一致（tests/shared/service.json）。"""
    if status == 204 and not (body or "").strip():
        return {"ok": True}
    if 300 <= status < 400 and location:
        host = urllib.parse.urlsplit(location if "://" in location else "http://" + location).hostname or location[:60]
        return {"ok": False, "got": f"被带去了 {host}（HTTP {status}）"}
    if (body or "").strip():
        return {"ok": False, "got": f"HTTP {status}，回来的是一段内容（本该是空的）"}
    return {"ok": False, "got": f"HTTP {status}（本该是 204）"}


def plain_http_check():
    """明文网页有没有被中途改动（plain_http_probe + plain_http_verdict）；连不上返回 None（不知道）。"""
    got = plain_http_probe()
    return plain_http_verdict(*got) if got else None


STUN_SERVERS = [("stun.l.google.com", 19302), ("stun.cloudflare.com", 3478)]
STUN_TIMEOUT = 3
STUN_MAGIC = 0x2112A442


def _stun_binding_request():
    import struct, os as _os
    tid = _os.urandom(12)
    return struct.pack("!HHI", 0x0001, 0, STUN_MAGIC) + tid, tid


def _stun_parse_response(data, tid):
    import struct
    if len(data) < 20:
        return None
    msg_type, msg_len, magic = struct.unpack_from("!HHI", data)
    if msg_type != 0x0101 or magic != STUN_MAGIC or data[8:20] != tid:
        return None
    pos = 20
    while pos + 4 <= len(data):
        attr_type, attr_len = struct.unpack_from("!HH", data, pos)
        val = data[pos + 4:pos + 4 + attr_len]
        if attr_type == 0x0020 and len(val) >= 8:  # XOR-MAPPED-ADDRESS
            family = val[1]
            if family == 0x01:  # IPv4
                port = struct.unpack_from("!H", val, 2)[0] ^ (STUN_MAGIC >> 16)
                ip_bytes = bytes(b ^ m for b, m in zip(val[4:8], struct.pack("!I", STUN_MAGIC)))
                return ".".join(str(b) for b in ip_bytes), port
        elif attr_type == 0x0001 and len(val) >= 8:  # MAPPED-ADDRESS (fallback)
            family = val[1]
            if family == 0x01:
                port = struct.unpack_from("!H", val, 2)[0]
                return ".".join(str(b) for b in val[4:8]), port
        pos += 4 + attr_len + (4 - attr_len % 4) % 4
    return None


def stun_probe(servers=None, timeout=STUN_TIMEOUT):
    test_val = os.environ.get("CAM_TEST_STUN")
    if test_val is not None:
        if test_val:
            parts = test_val.split(":")
            return {"ip": parts[0], "port": int(parts[1]) if len(parts) > 1 else 0, "server": "test", "ms": 0}
        return None
    pkt, tid = _stun_binding_request()
    for host, port in (servers or STUN_SERVERS):
        t0 = time.monotonic()
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(timeout)
            sock.sendto(pkt, (host, port))
            resp, _ = sock.recvfrom(1024)
            parsed = _stun_parse_response(resp, tid)
            if parsed:
                ms = int((time.monotonic() - t0) * 1000)
                return {"ip": parsed[0], "port": parsed[1], "server": f"{host}:{port}", "ms": ms}
        except (OSError, socket.timeout):
            pass
        finally:
            try:
                sock.close()
            except Exception:
                pass
    return None


DNS_LEAK_SERVERS = [("208.67.222.222", 53), ("208.67.220.220", 53)]
DNS_LEAK_TIMEOUT = 3


def _build_dns_query(domain):
    import struct, os as _os
    tid = _os.urandom(2)
    header = struct.pack("!HHHHHH", struct.unpack("!H", tid)[0], 0x0100, 1, 0, 0, 0)
    question = b""
    for label in domain.split("."):
        question += bytes([len(label)]) + label.encode()
    question += b"\x00" + struct.pack("!HH", 1, 1)  # A record, IN class
    return header, tid


def _parse_dns_a_response(data, tid):
    import struct
    if len(data) < 12:
        return None
    resp_id = data[:2]
    if resp_id != tid:
        return None
    ancount = struct.unpack_from("!H", data, 6)[0]
    if ancount == 0:
        return None
    pos = 12
    while pos < len(data) and data[pos] != 0:
        pos += 1 + data[pos]
    pos += 5  # skip null + QTYPE + QCLASS
    for _ in range(ancount):
        if pos + 12 > len(data):
            break
        if data[pos] & 0xC0 == 0xC0:
            pos += 2
        else:
            while pos < len(data) and data[pos] != 0:
                pos += 1 + data[pos]
            pos += 1
        if pos + 10 > len(data):
            break
        rtype, rclass, _, rdlen = struct.unpack_from("!HHIH", data, pos)
        pos += 10
        if rtype == 1 and rclass == 1 and rdlen == 4 and pos + 4 <= len(data):
            return ".".join(str(b) for b in data[pos:pos + 4])
        pos += rdlen
    return None


def dns_leak_probe(servers=None, timeout=DNS_LEAK_TIMEOUT):
    test_val = os.environ.get("CAM_TEST_DNS_LEAK")
    if test_val is not None:
        if test_val:
            return {"ip": test_val, "server": "test", "ms": 0}
        return None
    pkt, tid = _build_dns_query("myip.opendns.com")
    for host, port in (servers or DNS_LEAK_SERVERS):
        t0 = time.monotonic()
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(timeout)
            sock.sendto(pkt, (host, port))
            resp, _ = sock.recvfrom(1024)
            ip = _parse_dns_a_response(resp, tid)
            if ip:
                ms = int((time.monotonic() - t0) * 1000)
                return {"ip": ip, "server": f"{host}:{port}", "ms": ms}
        except (OSError, socket.timeout):
            pass
        finally:
            try:
                sock.close()
            except Exception:
                pass
    return None


PROXY_RESPONSE_HEADERS = ("via", "x-forwarded-for", "x-real-ip", "forwarded",
                          "proxy-connection", "x-proxy-id", "x-via")
PROXY_HEADER_IGNORE = ("cloudflare", "1.1 vegur", "1.1 varnish")  # CDN 自己加的 Via 不算代理


def http_head_check(url, timeout=4):
    """HEAD 请求，返回 (状态, {小写头名: 值}) 或 (0, {})。用来检查代理头。"""
    import http.client, urllib.request  # noqa: PLC0415,E401
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_state()[0]) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}
    except (urllib.error.HTTPError, urllib.error.URLError, socket.timeout, OSError, http.client.HTTPException, ValueError):
        return 0, {}


def proxy_header_check(timeout=4):
    """检查到 claude.ai 的响应里有没有代理头。测试用 CAM_TEST_PROXY_HEADERS（JSON 或空字符串跳过）。
    返回 {"headers": {头名: 值}, "detected": bool} 或 None。"""
    t = os.environ.get("CAM_TEST_PROXY_HEADERS")
    if t is not None:
        if not t:
            return None
        try:
            h = json.loads(t)
            return {"headers": h, "detected": bool(h)}
        except json.JSONDecodeError:
            return None
    st, headers = http_head_check(f"{CLAUDE_WEB_BASE}/cdn-cgi/trace", timeout)
    if st == 0:
        return None
    found = {}
    for name in PROXY_RESPONSE_HEADERS:
        val = headers.get(name)
        if val and not any(ig in val.lower() for ig in PROXY_HEADER_IGNORE):
            found[name] = val
    return {"headers": found, "detected": bool(found)}


def mtu_probe():
    """默认路由的 MTU。测试用 CAM_TEST_MTU（数字或空字符串跳过）。VPN 隧道通常把 MTU 从 1500 降到 1400 左右。
    返回 int 或 None（查不到）。"""
    t = os.environ.get("CAM_TEST_MTU")
    if t is not None:
        return int(t) if t.strip().isdigit() else None
    try:
        if IS_MAC:
            txt = _run_text(["route", "-n", "get", "default"])
            for line in txt.splitlines():
                line = line.strip()
                if line.lower().startswith("mtu:"):
                    return int(line.split(":", 1)[1].strip())
        elif IS_WIN:
            txt = _run_text(["netsh", "interface", "ipv4", "show", "interface"])
            for line in txt.splitlines():
                parts = line.split()
                if len(parts) >= 4 and parts[-1].lower() in ("ethernet", "wi-fi", "wlan"):
                    try:
                        return int(parts[0])
                    except ValueError:
                        pass
        else:  # Linux
            txt = _run_text(["ip", "route", "get", "1.1.1.1"])
            parts = txt.split()
            for i, w in enumerate(parts):
                if w == "mtu" and i + 1 < len(parts):
                    return int(parts[i + 1])
            txt = _run_text(["ip", "link", "show"])
            for line in txt.splitlines():
                if "state UP" in line and "mtu" in line:
                    for i, w in enumerate(line.split()):
                        if w == "mtu" and i + 1 < len(line.split()):
                            try:
                                return int(line.split()[i + 1])
                            except ValueError:
                                pass
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def ttl_check(host="1.1.1.1", timeout=3):
    """ping 一次 Cloudflare，解析回包的 TTL 和耗时。测试用 CAM_TEST_TTL（"ttl=52,ms=15" 或空字符串跳过）。
    返回 {"ttl": int, "ms": int, "hops": int} 或 None。"""
    t = os.environ.get("CAM_TEST_TTL")
    if t is not None:
        if not t:
            return None
        kv = dict(p.split("=", 1) for p in t.split(",") if "=" in p)
        ttl = int(kv.get("ttl", "0"))
        ms = int(kv.get("ms", "0"))
        initial = 128 if ttl > 64 else 64
        return {"ttl": ttl, "ms": ms, "hops": initial - ttl}
    try:
        if IS_WIN:
            txt = _run_text(["ping", "-n", "1", "-w", str(timeout * 1000), host])
        else:
            txt = _run_text(["ping", "-c", "1", "-W", str(timeout), host])
    except (OSError, subprocess.SubprocessError):
        return None
    ttl, ms = None, None
    for line in txt.lower().splitlines():
        if "ttl=" in line:
            for part in line.replace("=", "= ").split():
                if part.startswith("ttl="):
                    try:
                        ttl = int(part[4:].strip())
                    except ValueError:
                        pass
            for part in line.replace("=", "= ").split():
                if part.startswith("time=") or part.startswith("time<"):
                    try:
                        ms = int(float(part[5:].strip()))
                    except ValueError:
                        pass
    if ttl is None:
        return None
    initial = 128 if ttl > 64 else 64
    return {"ttl": ttl, "ms": ms or 0, "hops": initial - ttl}


PROXY_SCAN_PORTS = (
    (1080, "SOCKS"), (1081, "SOCKS"), (3128, "Squid"), (8080, "HTTP 代理"), (8888, "HTTP 代理"),
    (9050, "Tor SOCKS"), (7890, "Clash HTTP"), (7891, "Clash SOCKS"),
    (10808, "V2Ray SOCKS"), (10809, "V2Ray HTTP"), (20170, "Trojan"), (10080, "常见代理"),
)
PROXY_SCAN_TIMEOUT = 2


def proxy_port_scan(ip, timeout=PROXY_SCAN_TIMEOUT):
    """扫描出口 IP 上的常见代理端口。测试用 CAM_TEST_PORT_SCAN（JSON 或空字符串跳过）。
    返回 {"open": [{"port", "name"}], "scanned": int} 或 None。"""
    t = os.environ.get("CAM_TEST_PORT_SCAN")
    if t is not None:
        if not t:
            return None
        try:
            return {"open": json.loads(t), "scanned": len(PROXY_SCAN_PORTS)}
        except json.JSONDecodeError:
            return None
    if not ip:
        return None

    def _check(port, name):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(timeout)
            result = s.connect_ex((ip, port))
            s.close()
            return {"port": port, "name": name} if result == 0 else None
        except OSError:
            return None

    from concurrent.futures import ThreadPoolExecutor, as_completed  # noqa: PLC0415
    with ThreadPoolExecutor(max_workers=len(PROXY_SCAN_PORTS)) as pool:
        futs = {pool.submit(_check, p, n): (p, n) for p, n in PROXY_SCAN_PORTS}
        open_ports = []
        for fut in as_completed(futs, timeout=timeout + 1):
            try:
                r = fut.result()
                if r:
                    open_ports.append(r)
            except Exception:  # noqa: BLE001
                pass
    return {"open": sorted(open_ports, key=lambda x: x["port"]), "scanned": len(PROXY_SCAN_PORTS)}


def tls_client_info(host=None, port=443, timeout=4):
    """连到 host 看 TLS 握手用了什么版本和密码套件。测试用 CAM_TEST_TLS_FP（JSON 或空字符串跳过）。
    返回 {"version", "cipher", "bits"} 或 None。"""
    import ssl  # noqa: PLC0415
    t = os.environ.get("CAM_TEST_TLS_FP")
    if t is not None:
        if not t:
            return None
        try:
            return json.loads(t)
        except json.JSONDecodeError:
            return None
    host = host or urllib.parse.urlparse(CLAUDE_WEB_BASE).hostname or "claude.ai"
    try:
        ctx = ssl.create_default_context()
        ctx.set_alpn_protocols(["h2", "http/1.1"])
        with socket.create_connection((host, port), timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                cipher_info = ssock.cipher()
                return {
                    "version": ssock.version() or "unknown",
                    "cipher": cipher_info[0] if cipher_info else "unknown",
                    "bits": cipher_info[2] if cipher_info else 0,
                    "alpn": ssock.selected_alpn_protocol() or "http/1.1",
                    "compression": ssock.compression() or "none",
                }
    except Exception:  # noqa: BLE001
        return None


DOH_LEAK_URL = os.environ.get("CAM_DOH_URL", "https://cloudflare-dns.com/dns-query?name=myip.opendns.com&type=A")
DOH_LEAK_TIMEOUT = 4


def doh_leak_probe(exit_ip=None, timeout=DOH_LEAK_TIMEOUT):
    """DNS-over-HTTPS 泄漏探测：通过 Cloudflare DoH 查 myip.opendns.com，拿到 DoH 看到的出口 IP，
    和 HTTP 出口比对。测试用 CAM_TEST_DOH_LEAK（IP 或空字符串跳过）。
    返回 {"ip": str, "leaked": bool, "ms": int} 或 None。"""
    t = os.environ.get("CAM_TEST_DOH_LEAK")
    if t is not None:
        if not t:
            return None
        return {"ip": t, "leaked": bool(exit_ip and t != exit_ip), "ms": 0}
    t0 = time.time()
    try:
        req = urllib.request.Request(DOH_LEAK_URL, headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read(4096))
    except Exception:  # noqa: BLE001
        return None
    answers = body.get("Answer") or []
    ip = None
    for a in answers:
        if a.get("type") == 1 and a.get("data"):
            ip = a["data"]
            break
    if not ip:
        return None
    ms = int((time.time() - t0) * 1000)
    return {"ip": ip, "leaked": bool(exit_ip and ip != exit_ip), "ms": ms}


REGION_UTC_OFFSETS = {
    "US": -5, "CA": -5, "MX": -6, "BR": -3, "CL": -4, "CO": -5, "AR": -3, "PE": -5,
    "GB": 0, "DE": 1, "FR": 1, "NL": 1, "BE": 1, "AT": 1, "CH": 1, "IT": 1, "ES": 1, "PT": 0,
    "SE": 1, "NO": 1, "DK": 1, "FI": 2, "PL": 1, "CZ": 1, "IE": 0, "LU": 1, "RO": 2, "BG": 2,
    "HR": 1, "HU": 1, "GR": 2, "SK": 1, "SI": 1, "EE": 2, "LV": 2, "LT": 2,
    "JP": 9, "KR": 9, "CN": 8, "HK": 8, "TW": 8, "SG": 8, "MY": 8, "PH": 8,
    "TH": 7, "VN": 7, "ID": 7, "IN": 5, "PK": 5, "BD": 6, "LK": 5,
    "AU": 10, "NZ": 12,
    "ZA": 2, "KE": 3, "NG": 1, "EG": 2, "MA": 1, "GH": 0,
    "AE": 4, "SA": 3, "QA": 3, "BH": 3, "KW": 3, "OM": 4, "IL": 2, "TR": 3,
    "RU": 3, "UA": 2, "BY": 3, "KZ": 6,
}


def usage_time_check(loc):
    """出口地区现在是几点，是不是凌晨（2-6 点）。返回 {"hour": int, "late": bool} 或 None。"""
    off = REGION_UTC_OFFSETS.get(loc)
    if off is None:
        return None
    utc_hour = dt.datetime.now(dt.timezone.utc).hour
    local_hour = (utc_hour + off) % 24
    return {"hour": local_hour, "late": 2 <= local_hour <= 6}


VPN_PROCESS_NAMES = {
    "openvpn": "OpenVPN", "wireguard-go": "WireGuard", "wg-quick": "WireGuard", "wg": "WireGuard",
    "nordvpn": "NordVPN", "nordlynx": "NordVPN",
    "expressvpn": "ExpressVPN", "expressvpnd": "ExpressVPN", "lightway": "ExpressVPN",
    "surfshark": "Surfshark",
    "protonvpn": "ProtonVPN", "pvpn-cli": "ProtonVPN", "protonwire": "ProtonVPN",
    "mullvad-daemon": "Mullvad", "mullvad-vpn": "Mullvad",
    "clash": "Clash", "clash-meta": "Clash Meta", "mihomo": "mihomo (Clash)",
    "v2ray": "V2Ray", "xray": "Xray",
    "sing-box": "sing-box", "hysteria": "Hysteria",
    "trojan": "Trojan", "trojan-go": "Trojan-Go",
    "ss-local": "Shadowsocks", "sslocal": "Shadowsocks",
    "shadowsocks-libev": "Shadowsocks", "shadowsocks-rust": "Shadowsocks",
    "surge-cli": "Surge",
    "clashx": "ClashX", "cfw": "Clash for Windows",
    "v2rayn": "V2RayN", "v2raya": "V2RayA",
    "nekoray": "NekoRay", "nekobox": "NekoBox", "hiddify": "Hiddify",
    "tailscaled": "Tailscale", "tailscale": "Tailscale",
    "zerotier-one": "ZeroTier", "zerotier-cli": "ZeroTier",
    "windscribe": "Windscribe", "cyberghost": "CyberGhost",
    "pia-daemon": "Private Internet Access", "privateinternetaccess": "Private Internet Access",
    "tunnelblick": "Tunnelblick", "viscosity": "Viscosity",
}


def vpn_processes(names):
    """进程名 → 在跑的 VPN / 代理客户端 [{"process": 认出它的那个名字, "name": 显示名}]，同一个显示名只列一次。
    先对 VPN_PROCESS_NAMES（进程名不分大小写、可以带路径和 .exe；Linux 的进程名最长 15 个字，被截短的也认）；表里没有、
    但进程名像代理软件的（is_proxy_proc，比如 verge-mihomo、ClashX Pro）也算，显示名就用进程名。和 Rust 版一致。"""
    seen = {}
    for n in names:
        b = re.split(r"[\\/]", str(n or "").strip())[-1].lower()
        b = b[:-4] if b.endswith(".exe") else b
        if not b:
            continue
        hit = False
        for key, label in VPN_PROCESS_NAMES.items():
            if b == key or (len(b) == 15 and key.startswith(b)):
                hit = True
                seen.setdefault(label, key)
        if not hit and is_proxy_proc(b):
            seen.setdefault(b, b)
    return [{"process": proc, "name": label} for label, proc in seen.items()]


def vpn_process_scan(names=None):
    """本机在跑的 VPN / 代理客户端（vpn_processes）。测试用 CAM_TEST_VPN_PROCS="clash,v2ray"（空字符串跳过）。"""
    t = os.environ.get("CAM_TEST_VPN_PROCS")
    if t is not None:
        if not t:
            return []
        return [{"process": x, "name": VPN_PROCESS_NAMES.get(x, x)} for x in t.split(",") if x]
    return vpn_processes(process_names() if names is None else names)


def iface_names(text, flavor):
    """系统命令的输出 → 网卡名。flavor：netsh（Windows 的 netsh interface show interface，第四列起是名字）、
    ifconfig（macOS 的 ifconfig -l）、ip（Linux 的 ip -o link show）。"""
    out = []
    for line in str(text or "").splitlines():
        if flavor == "netsh":
            parts = line.split()
            if len(parts) >= 4:
                out.append(" ".join(parts[3:]))
        elif flavor == "ifconfig":
            out.extend(line.split())
        elif flavor == "ip" and ":" in line:
            out.append(line.split(":")[1].strip().split("@")[0])
    return out


def virtual_nics(names):
    """网卡名 → 像 VPN / 隧道接口的 [{"name", "type"}]（tunnel_kind）。"""
    return [{"name": n, "type": tunnel_kind(n)} for n in names if tunnel_kind(n)]


def virtual_interfaces():
    """虚拟网卡（VPN / 隧道接口）[{"name": "wg0", "type": "WireGuard"}]。
    测试用 CAM_TEST_INTERFACES="wg0:WireGuard,tun0:VPN"（空字符串跳过）。"""
    t = os.environ.get("CAM_TEST_INTERFACES")
    if t is not None:
        if not t:
            return []
        return [{"name": p.split(":")[0], "type": p.split(":", 1)[1] if ":" in p else "unknown"} for p in t.split(",") if p]
    try:
        if IS_WIN:
            return virtual_nics(iface_names(_run_text(["netsh", "interface", "show", "interface"]), "netsh"))
        if IS_MAC:
            return virtual_nics(iface_names(_run_text(["ifconfig", "-l"]), "ifconfig"))
        return virtual_nics(iface_names(_run_text(["ip", "-o", "link", "show"]), "ip"))
    except (OSError, subprocess.SubprocessError):
        return []


KEYBOARD_EN_WORDS = ("abc", "us", "u.s.", "british", "australian", "dvorak", "colemak")


def parse_keyboard(text, flavor):
    """系统命令的输出 → 键盘布局 {"layout", "lang"} 或 None。flavor：mac（defaults read com.apple.HIToolbox AppleSelectedInputSources）、
    win（PowerShell 拼出来的“名字|语言标签”）、linux（setxkbmap -query）。lang 认不出来是 None。和 Rust 版一致。"""
    text = str(text or "")
    if flavor == "mac":
        for line in text.splitlines():
            line = line.strip().strip('"').strip(",").strip('"')
            if "KeyboardLayout Name" in line or "Input Mode" in line:
                name = line.split("=", 1)[1].strip().strip(";").strip().strip('"') if "=" in line else line
                low = name.lower()
                words = [w for w in re.split(r"[^a-z.]+", low) if w]
                lang = ("zh" if any(w in low for w in ("chinese", "pinyin", "wubi", "cangjie", "zhuyin", ".scim.", ".tcim.")) else
                        "ja" if "japanese" in low or "kana" in low else
                        "ko" if "korean" in low or "hangul" in low else
                        "en" if any(w in words for w in KEYBOARD_EN_WORDS) else None)
                return {"layout": name, "lang": lang}
    elif flavor == "win":
        if "|" in text:
            name, tag = text.strip().split("|", 1)
            return {"layout": name, "lang": tag.split("-")[0].lower() or None}
    elif flavor == "linux":
        layout = None
        for line in text.splitlines():
            if line.strip().startswith("layout:"):
                layout = line.split(":", 1)[1].strip()
        if layout:
            lang = ("zh" if "cn" in layout else "ja" if "jp" in layout else "ko" if "kr" in layout else
                    "en" if layout in ("us", "gb", "dvorak", "colemak") else None)
            return {"layout": layout, "lang": lang}
    return None


def keyboard_layout():
    """本机键盘布局 {"layout": "...", "lang": "zh"} 或 None（parse_keyboard）。
    测试用 CAM_TEST_KEYBOARD="Chinese - Pinyin:zh"（空字符串跳过）。"""
    t = os.environ.get("CAM_TEST_KEYBOARD")
    if t is not None:
        if not t:
            return None
        name, _, lang = t.partition(":")
        return {"layout": name, "lang": lang or None}
    try:
        if IS_MAC:
            return parse_keyboard(_run_text(["defaults", "read", "com.apple.HIToolbox", "AppleSelectedInputSources"]), "mac")
        if IS_WIN:
            return parse_keyboard(_run_text(["powershell", "-NoProfile", "-Command", KEYBOARD_PS]), "win")
        return parse_keyboard(_run_text(["setxkbmap", "-query"]), "linux")
    except (OSError, subprocess.SubprocessError):
        return None


KEYBOARD_PS = "(Get-WinUserLanguageList)[0].LocalizedName + '|' + (Get-WinUserLanguageList)[0].LanguageTag"
VPN_PROCESS_ADVICE = "列出本机正在运行的 VPN 和代理客户端进程。服务端看不到进程列表，但能通过 IP 类型、TLS 指纹等间接判断。"
VIRTUAL_NIC_ADVICE = "虚拟网卡通常是 VPN / 隧道接口。默认路由是否走虚拟网卡见上方 VPN 检测项。"
KEYBOARD_ADVICE = "键盘布局反映使用者的语言习惯。与出口地区的常用语言不一致时仅作参考，不扣分。"


def env_extra_items(env):
    """环境快照里的 VPN / 代理客户端进程、虚拟网卡、键盘布局 → 三条说明（都不扣分），没有的不出。和 Rust 版一致。"""
    env = env if isinstance(env, dict) else {}
    out = []
    procs = [p for p in env.get("vpn_procs") or [] if isinstance(p, dict) and p.get("name")]
    if procs:
        out.append({"kind": "vpn_process", "level": "info", "advice": VPN_PROCESS_ADVICE,
                    "text": "检测到 VPN / 代理客户端在运行：" + ", ".join(str(p["name"]) for p in procs[:5])})
    nics = [n for n in env.get("virtual_nics") or [] if isinstance(n, dict) and n.get("name")]
    if nics:
        out.append({"kind": "virtual_nic", "level": "info", "advice": VIRTUAL_NIC_ADVICE,
                    "text": "检测到虚拟网卡：" + ", ".join(f"{n['name']}({n.get('type')})" for n in nics[:5])})
    kb = env.get("keyboard")
    if isinstance(kb, dict) and kb.get("layout"):
        out.append({"kind": "keyboard", "level": "info", "advice": KEYBOARD_ADVICE,
                    "text": f"键盘布局：{kb['layout']}" + (f"({kb['lang']})" if kb.get("lang") else "")})
    return out


TCP_PROBE_SECS = 5  # 服务检测里直连一下 api.anthropic.com、claude.ai 的端口（只建 TCP 连接，不发数据）最多等多久


def stuck_stage(host, proxied, dns_ok, tcp_why, tls_ok):
    """连不上 host 时卡在哪一层，写成一句接在“连不上”后面（没测出来是空字符串）。
    proxied：请求走的是代理（这时本机直连 host 的情况说明不了问题）；dns_ok：本机解析得出来；
    tcp_why：直连 host 端口没连上的原因（连上了是 ""，没测是 None）；tls_ok：TLS 握手成没成（没测是 None）。
    和 Rust 版 health::stuck_stage 一致（tests/shared/service.json）。"""
    if proxied:
        return f"请求走的是代理，问题在代理这一段：看代理软件有没有开、它连不连得到 {host}"
    if not dns_ok:
        return f"卡在域名解析这一步：系统解析不出 {host}"
    if tcp_why is None:
        return ""
    if tcp_why:
        return f"域名解析得出来，卡在建 TCP 连接这一步（{tcp_why}）：多半是网络或防火墙拦了"
    if tls_ok is None:
        return "TCP 连得上，卡在 TLS 握手或等服务端回应这一步"
    if not tls_ok:
        return "TCP 连得上，卡在 TLS 握手这一步：多半是网络里有设备在干扰加密连接"
    return "TCP 连接和 TLS 握手都通，卡在等服务端回应这一步"


def resolve_host(host):
    """系统解析 host 得到的地址（去重、排好序）。服务检测的 DNS 实测用；单独一个函数，测试好换掉。"""
    return sorted({ai[4][0] for ai in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})


def is_ip_literal(host):
    """host 本身就是一个 IP 地址（不是域名）：这时没有“解析”这回事。"""
    import ipaddress  # noqa: PLC0415
    try:
        ipaddress.ip_address(str(host).strip("[]"))
        return True
    except ValueError:
        return False


def cc_settings_summary():
    """本机会让 Claude Code 偏离订阅登录的设置、第三方路由工具和多装的 claude，给环境评分卡用的摘要：
    {"n": 一共几项, "relay": 其中第三方中转这类的有几项, "texts": [前几条的说明，不带密钥]}；没发现是 n = 0，没查成是 None。
    和“一键清理”是同一次扫描里的那一部分（login_override_findings，只留能清理的和不只是说明的）；钩子、MCP、证书那些不算在这里
    （钩子和 MCP 另有“会自动运行的”一项）。装了几份只看 PATH，不去运行它们。
    测试用 CAM_TEST_CC_SETTINGS：设了就不扫这台电脑（空字符串当作没查，否则是一段 JSON）。"""
    t = os.environ.get("CAM_TEST_CC_SETTINGS")
    if t is not None:
        return json.loads(t) if t else None
    try:
        found = [f for f in login_override_findings()[0] if f["fix"] is not None or f["level"] != "info"]
        relay = sum(1 for f in found if f["level"] == "warn")  # 这一段里标“注意”的就是第三方中转的变量和别家的模型名
        texts = [f["text"] for f in found + relay_tool_findings()]
        inst = claude_installs()
        if len(inst) > 1:
            texts.append(f"PATH 里有 {len(inst)} 份 claude，实际运行的是 {short_path(inst[0][0])}（{inst[0][2]}）")
        elif inst and inst[0][2] == "第三方":
            texts.append(f"实际运行的 claude（{short_path(inst[0][0])}）是第三方的 npm 包，不是官方的")
    except Exception:  # noqa: BLE001  这一项只是提醒，扫描出错不能拖垮整次环境检测
        return None
    return {"n": len(texts), "relay": relay, "texts": texts[:CC_SETTINGS_SHOWN]}


# ---- 安全项第二批：保存的登录会不会被带出这台电脑、旧备份里留着的登录、自己加进系统的根证书、MCP 和钩子的风险、
# 对话记录里的密钥、运行的 claude 程序本身。都只看、不改，只记名字和个数，不记密钥。
# 只有脚本版的后台查（结果放在 region.env.security2，桌面版引擎照着缓存显示）。规则见 security2_items。
# 测试用 CAM_TEST_SECURITY2：JSON 直接当结果，空字符串表示都没有
SYNC_DIR_NAMES = (  # (真实路径里某一段的名字（小写）, 给人看的名字)。只认常见的几家，名字对不上的认不出来
    ("mobile documents", "iCloud 云盘"), ("dropbox", "Dropbox"), ("onedrive", "OneDrive"),
    ("google drive", "Google 云端硬盘"), ("googledrive", "Google 云端硬盘"), ("nutstore files", "坚果云"), ("nutstore", "坚果云"),
    ("我的坚果云", "坚果云"), ("坚果云", "坚果云"), ("synologydrive", "Synology Drive"), ("nextcloud", "Nextcloud"),
    ("baidusyncdisk", "百度网盘同步空间"),
)
OLD_BACKUP_DAYS = 30                      # 备份放了这么多天还在就提醒一句
SECURITY2_SHOWN = 6                       # 名字、路径最多列几个
TRANSCRIPT_SCAN_BUDGET = 1024 * 1024 * 1024  # 一次检测最多新读这么多对话记录，读不完的下次接着读
TRANSCRIPT_SCAN_SECS = 3                  # 也最多读这么多秒（磁盘慢的电脑读不到上面那么多）
TRANSCRIPT_CHUNK = 1 << 20                # 对话记录一块一块读，每块这么大
SECURITY2_SECS = 6                        # 安全项第二批总共最多等这么多秒；哪一项没等到，这次沿用上次的结果
MCP_FETCHERS = ("npx", "bunx", "pnpx", "uvx")  # 每次启动都去网上取包来运行的几个命令
LOCAL_CA_DIRS = ("/usr/local/share/ca-certificates", "/etc/pki/ca-trust/source/anchors", "/etc/ca-certificates/trust-source/anchors")
WIN_USER_ROOTS_PS = ("Get-ChildItem Cert:\\CurrentUser\\Root | Where-Object { -not (Test-Path ('Cert:\\LocalMachine\\Root\\' + $_.Thumbprint)) }"
                     " | ForEach-Object { $_.Subject }")


def synced_by(path):
    """这个目录在不在网盘的同步目录里：在的话返回是哪一家，不在返回 None。按真实路径里每一段的名字认（SYNC_DIR_NAMES），
    macOS 新版把各家网盘放在 ~/Library/CloudStorage/<网盘名>-<账号> 下面，按下一段的名字说是哪家。"""
    parts = [x for x in re.split(r"[\\/]+", os.path.realpath(path)) if x]
    for i, part in enumerate(parts):
        low = part.lower()
        if low == "cloudstorage" and i + 1 < len(parts):
            return re.split(r"[-\s]", parts[i + 1])[0] or "网盘"
        for key, name in SYNC_DIR_NAMES:
            if low == key or (key == "onedrive" and low.startswith(("onedrive - ", "onedrive-"))):
                return name
    return None


def _git(root, *args):
    """在 root 里运行一条只读的 git 命令：(退出码, 输出)；没装 git、超时是 (None, "")。"""
    try:
        r = subprocess.run(["git", "-C", root, *args], capture_output=True, timeout=5, **NO_WINDOW)
        return r.returncode, decode_output(r.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, ""


def git_state(target):
    """这个文件 / 目录是不是在某个 git 仓库的工作区里：None 不在、被忽略了、或者问不了 git；"tracked" 已经被 git 记录
    （推送出去就带着它）；"untracked" 在仓库里、没被忽略、还没被记录（一句 git add . 就带上了）。往上找 .git，找到了再问 git。"""
    real = os.path.realpath(target)
    d = real if os.path.isdir(real) else os.path.dirname(real)
    while not os.path.exists(os.path.join(d, ".git")):
        up = os.path.dirname(d)
        if up == d:
            return None
        d = up
    rc, out = _git(d, "ls-files", "--", real)
    if rc != 0:
        return None
    if out.strip():
        return "tracked"
    rc, _ = _git(d, "check-ignore", "-q", "--", real)
    return "untracked" if rc == 1 else None


def store_exposure():
    """保存的登录会不会被带出这台电脑：[{"what": cam / claude, "path", "how": sync / git_tracked / git, "name": 哪家网盘}]。
    看 cam 的账号库目录和 Claude Code 的凭据文件（macOS 上登录在钥匙串里，没有这个文件就不看）。"""
    targets = [("cam", cam_home(), cam_home())]
    if os.path.exists(claude_credentials_file()):
        targets.append(("claude", claude_config_dir(), claude_credentials_file()))
    out = []
    for what, folder, target in targets:
        if not os.path.exists(folder):
            continue
        name = synced_by(folder)
        if name:
            out.append({"what": what, "path": short_path(os.path.realpath(folder)), "how": "sync", "name": name})
            continue
        g = git_state(target)
        if g:
            out.append({"what": what, "path": short_path(os.path.realpath(target)), "how": "git_tracked" if g == "tracked" else "git", "name": ""})
    return out


def kept_backups(now=None):
    """不会自动清理的备份（移除账号、退出登录、清理设置时留下的）：[(名字, 放了几天)]，旧的在前。
    切换前的现场备份（…-before-…）只留最近 BACKUP_KEEP 份、自己会清，不算。"""
    root = os.path.join(cam_home(), "backups")
    now = time.time() if now is None else now
    out = []
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for n in names:
        p = os.path.join(root, n)
        if n[16:].startswith("before-") or not os.path.isdir(p):
            continue
        try:
            out.append((n, max(0, int((now - os.path.getmtime(p)) // 86400))))
        except OSError:
            continue
    return sorted(out, key=lambda x: -x[1])


def old_login_backups(now=None):
    """放了 OLD_BACKUP_DAYS 天以上、不会自动清理的备份：{"n": 几份, "days": 最早的放了几天}，没有是 None。"""
    old = [d for _, d in kept_backups(now) if d >= OLD_BACKUP_DAYS]
    return {"n": len(old), "days": max(old)} if old else None


def pem_cert_names(text):
    """一段 PEM 里每张证书的名字（组织名，没有就用通用名；自签的根证书颁发者就是它自己）。解析不了的那张叫“?”。"""
    out = []
    for b64 in re.findall(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", str(text or ""), re.S):
        try:
            who = der_issuer(base64.b64decode("".join(b64.split()))) or {}
        except (ValueError, IndexError, TypeError):
            who = {}
        out.append((who.get("org") or who.get("cn") or "?")[:60])
    return out


def parse_trust_settings(text):
    """macOS `security dump-trust-settings` 的输出里列的证书名（“Cert 0: 名字”那几行）。"""
    return [m.strip()[:60] for m in re.findall(r"^Cert \d+:\s*(.+)$", str(text or ""), re.M) if m.strip()]


def parse_cert_subjects(text):
    """Windows 证书的 Subject（一行一个，“CN=名字, O=…”）→ 名字：有 O 用 O，没有用 CN，都没有用整行。"""
    out = []
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.search(r"(?:^|,\s*)O=([^,]+)", line) or re.search(r"(?:^|,\s*)CN=([^,]+)", line)
        out.append((m.group(1) if m else line).strip().strip('"')[:60])
    return out


def extra_ca_files():
    """NODE_EXTRA_CA_CERTS 指的证书文件（当前进程的环境变量和 settings.json 的 env 里的），存在的才算，去重。"""
    vals = [os.environ.get("NODE_EXTRA_CA_CERTS")]
    for n in ("settings.json", "settings.local.json"):
        try:
            st = read_json(os.path.join(claude_config_dir(), n), {}) or {}
        except CamError:
            continue
        if isinstance(st, dict) and isinstance(st.get("env"), dict):
            vals.append(st["env"].get("NODE_EXTRA_CA_CERTS"))
    files = [os.path.expanduser(str(v)) for v in vals if v]
    return [f for f in dict.fromkeys(files) if os.path.isfile(f)]


def local_root_cas(dirs=None):
    """自己加进信任名单的根证书（系统自带的不算）：{"n": 几张, "names": [前几张的名字]}，没有是 None。
    Linux：本机添加证书的几个目录（LOCAL_CA_DIRS）里的；macOS：`security dump-trust-settings` 列的（当前用户的和管理员加的）；
    Windows：当前用户的“受信任的根证书颁发机构”里、本机证书库里没有的。另外算上 NODE_EXTRA_CA_CERTS 指的文件里的（Claude Code 额外信任它们）。
    只说有哪些，认不出谁装的、是好是坏。"""
    names = []
    if dirs is not None or not (IS_MAC or IS_WIN):
        for d in LOCAL_CA_DIRS if dirs is None else dirs:
            try:
                files = sorted(os.listdir(d))
            except OSError:
                continue
            for f in files:
                if f.lower().endswith((".crt", ".pem", ".cer")):
                    names += pem_cert_names(read_text_file(os.path.join(d, f))[0] or "")
    elif IS_MAC:
        names += parse_trust_settings(_run_text(["security", "dump-trust-settings"]))
        names += parse_trust_settings(_run_text(["security", "dump-trust-settings", "-d"]))
    else:
        names += parse_cert_subjects(_run_text(["powershell", "-NoProfile", "-Command", WIN_USER_ROOTS_PS], timeout=15))
    for f in extra_ca_files():
        names += pem_cert_names(read_text_file(f)[0] or "")
    names = list(dict.fromkeys(names))
    return {"n": len(names), "names": names[:SECURITY2_SHOWN]} if names else None


def mcp_entry_risk(cfg):
    """一个 MCP 服务器的配置有没有这两种情况："http" 用没加密的 http 地址连别的机器；"unpinned" 用 npx / uvx 这类命令
    每次启动都从网上取包，而且没写死版本（或写的是 @latest）。都没有返回 None。"""
    if not isinstance(cfg, dict):
        return None
    url = cfg.get("url")
    if isinstance(url, str) and url.lower().startswith("http://"):
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if host not in ("localhost", "127.0.0.1", "::1") and not host.endswith(".localhost"):
            return "http"
    cmd = re.split(r"[\\/]", str(cfg.get("command") or ""))[-1].lower()
    cmd = re.sub(r"\.(cmd|exe|ps1)$", "", cmd)
    if cmd not in MCP_FETCHERS:
        return None
    args = [str(a) for a in cfg.get("args") or []] if isinstance(cfg.get("args"), list) else []
    spec, i = None, 0
    while i < len(args):
        a = args[i]
        if a in ("-p", "--package", "--from") and i + 1 < len(args):
            spec = args[i + 1]
            break
        if not a.startswith("-"):
            spec = a
            break
        i += 1
    if not spec or spec.startswith((".", "/", "~")) or re.match(r"^[A-Za-z]:[\\/]", spec):  # 本机上的路径：不是从网上取的
        return None
    pinned = bool(re.search(r"(?<!^)@\d", spec) or re.search(r"==\s*\d", spec))
    return None if pinned else "unpinned"


def hook_writable_file(cmd):
    """钩子命令里指向的那个脚本文件，这台电脑上别的用户能不能改：能改返回它的路径，否则 None（Windows 不看）。
    “能改”：文件本身对所有人可写，或者它所在的目录对所有人可写（可以把它换成另一个文件；/tmp 那种带粘滞位的目录不算）。"""
    if IS_WIN:
        return None
    try:
        toks = shlex.split(str(cmd or ""))
    except ValueError:
        toks = str(cmd or "").split()
    for t in toks:
        p = os.path.expanduser(os.path.expandvars(t))
        if os.path.isabs(p) and os.path.isfile(p):
            try:
                dm = os.stat(os.path.dirname(p)).st_mode
                if os.stat(p).st_mode & 0o002 or (dm & 0o002 and not dm & 0o1000):  # 带粘滞位的目录（/tmp 那种）里别人换不掉你的文件
                    return p
            except OSError:
                pass
    return None


def mcp_risks():
    """MCP 和钩子里要留意的：{"http": [MCP 名], "unpinned": [MCP 名], "hook_writable": [脚本路径]}，都没有是 None。
    MCP 看 ~/.claude.json 里所有项目都能用的和各个项目自己的，加上用过的项目目录里的 .mcp.json（最多 MCP_PROJECTS_MAX 个项目）；
    钩子看用户设置和系统统一设置里 command 类型的（cam 自己装的不算）。"""
    http, unpinned, hooks = [], [], []
    try:
        cj = read_json(claude_json_file(), {}) or {}
    except CamError:
        cj = {}
    groups = [cj.get("mcpServers")] if isinstance(cj, dict) else []
    projects = cj.get("projects") if isinstance(cj, dict) and isinstance(cj.get("projects"), dict) else {}
    groups += [p.get("mcpServers") for p in projects.values() if isinstance(p, dict)]
    for proj in list(projects)[:MCP_PROJECTS_MAX]:  # 项目目录里的 .mcp.json，和 mcp_findings 看的是同一批
        try:
            m = read_json(os.path.join(str(proj), ".mcp.json"), None)
        except CamError:
            continue
        if isinstance(m, dict):
            groups.append(m.get("mcpServers"))
    for g in groups:
        for name, cfg in (g.items() if isinstance(g, dict) else ()):
            r = mcp_entry_risk(cfg)
            if r:
                (http if r == "http" else unpinned).append(str(name)[:40])
    for p in [os.path.join(claude_config_dir(), n) for n in ("settings.json", "settings.local.json")] + managed_settings_paths():
        try:
            st = read_json(p, None)
        except CamError:
            continue
        hk = st.get("hooks") if isinstance(st, dict) else None
        for groups_ in (hk.values() if isinstance(hk, dict) else ()):
            for g in groups_ if isinstance(groups_, list) else ():
                for h in (g.get("hooks") if isinstance(g, dict) else None) or ():
                    cmd = h.get("command") if isinstance(h, dict) and h.get("type", "command") == "command" else None
                    if cmd and not HOOK_MARK.search(str(cmd)):
                        f = hook_writable_file(cmd)
                        if f:
                            hooks.append(short_path(f))
    out = {"http": sorted(set(http)), "unpinned": sorted(set(unpinned)), "hook_writable": sorted(set(hooks))}
    return out if any(out.values()) else None


def real_key_lines(raw):
    """一行对话记录（字节）里有没有像真密钥的东西。占位的写法（sk-ant-api03-xxxxxxxx 这类，后半截翻来覆去就几个字符）不算。"""
    if b"sk-ant-" not in raw:
        return 0
    for m in KEY_RE.finditer(raw.decode("utf-8", "replace")):
        if len(set(m.group(0).split("-", 3)[-1])) >= 8:
            return 1
    return 0


def transcript_keys(budget=None, secs=None):
    """Claude Code 的对话记录（配置目录下 projects 里的 .jsonl）里有多少处像 Claude 密钥的内容：
    {"files": 几个会话文件, "hits": 几处（一条消息算一处）, "projects": [前几个项目目录名], "partial": 还没扫完}，没有是 None。
    每个文件记着读到哪、数到几处（CAM_HOME/scan-cache/keys-….json：[读到的位置, 修改时间, 几处, 读完了没有]，只有数，没有密钥）：
    没变的不重读；上次读到一半的接着读；里面没有密钥、只是变长了的只读新加的部分（对话记录是往后追加的）；
    别的情况（新文件、变短了、数到过密钥的又变了）从头读——所以把密钥从记录里删掉以后，下次检测这条就没了。
    一次最多新读 budget 字节（默认 TRANSCRIPT_SCAN_BUDGET）、secs 秒（默认 TRANSCRIPT_SCAN_SECS），新的先读，读不完的下次接着读。"""
    root = os.path.join(claude_config_dir(), "projects")
    left = TRANSCRIPT_SCAN_BUDGET if budget is None else budget
    deadline = time.monotonic() + (TRANSCRIPT_SCAN_SECS if secs is None else secs)
    cache_file = os.path.join(cam_home(), "scan-cache", "keys-" + hashlib.sha1(os.path.abspath(root).encode("utf-8")).hexdigest()[:12] + ".json")
    try:
        old = read_json(cache_file, {}) or {}
    except CamError:
        old = {}
    old = old.get("files") if isinstance(old, dict) and isinstance(old.get("files"), dict) else {}
    found = []
    for base, _, names in os.walk(root):
        for n in names:
            if n.endswith(".jsonl"):
                p = os.path.join(base, n)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                found.append((st.st_mtime, os.path.relpath(p, root), st.st_size))
    new, partial, stop = {}, False, False
    for mtime, rel, size in sorted(found, reverse=True):
        c = old.get(rel)
        c = c if isinstance(c, list) and len(c) == 4 and all(isinstance(x, int) and not isinstance(x, bool) for x in c) else None
        if c and c[3] and c[0] == size and c[1] == int(mtime):
            new[rel] = c
            continue
        if stop:  # 这一轮的额度用完了：上次数到的先留着
            partial = True
            if c:
                new[rel] = c
            continue
        if c and not c[3] and size >= c[0]:
            start, hits = c[0], c[2]  # 上次读到一半
        elif c and c[3] and not c[2] and size > c[0]:
            start, hits = c[0], 0  # 没有密钥的记录变长了：只读新加的
        else:
            start, hits = 0, 0
        pos, done, carry = start, False, b""
        try:
            with open(os.path.join(root, rel), "rb") as f:
                f.seek(start)
                while True:
                    chunk = f.read(TRANSCRIPT_CHUNK)
                    if not chunk:
                        hits += real_key_lines(carry)  # 最后一行没有换行符也算
                        pos, done = pos + len(carry), True
                        break
                    buf = carry + chunk
                    cut = buf.rfind(b"\n") + 1
                    whole, carry = buf[:cut], buf[cut:]
                    if b"sk-ant-" in whole:
                        hits += sum(real_key_lines(line) for line in whole.split(b"\n") if b"sk-ant-" in line)
                    pos += len(whole)
                    left -= len(chunk)
                    if whole and (left <= 0 or time.monotonic() > deadline):  # 只在整行的边上停，下次从这里接着读
                        break
        except OSError:
            continue
        new[rel] = [pos, int(mtime), hits, 1 if done else 0]
        if not done or left <= 0 or time.monotonic() > deadline:
            stop = True
            partial = partial or not done
    if new != old:
        try:
            os.makedirs(os.path.dirname(cache_file), exist_ok=True)
            write_json_atomic(cache_file, {"files": new}, private=True, compact=True)
        except (OSError, CamError):
            pass
    hit = {rel: c[2] for rel, c in new.items() if c[2]}
    if not hit:
        return None
    short = lambda n: n if len(n) <= 32 else "…" + n[-31:]  # noqa: E731
    projects = list(dict.fromkeys(short(re.split(r"[\\/]", rel)[0]) for rel in sorted(hit, key=lambda r: -hit[r])))
    return {"files": len(hit), "hits": sum(hit.values()), "projects": projects[:3], "partial": partial}


def release_checksums(version, cache):
    """Anthropic 公布的这个版本各个平台的程序校验和（SHA256，releases 地址下 <版本>/manifest.json 的 platforms.*.checksum）。
    查到的记在 cache["sums"] 里不再问；没查到返回 None，一小时内不重复问。"""
    sums = cache.setdefault("sums", {})
    if isinstance(sums.get(version), list) and sums[version]:
        return sums[version]
    tried = cache.setdefault("tried", {})
    if time.time() - float(tried.get(version) or 0) < 3600:
        return None
    tried[version] = time.time()
    st, txt = http_text(f"{CLAUDE_RELEASES_URL}/{version}/manifest.json", 6)
    try:
        plats = json.loads(txt).get("platforms") if st == 200 else None
    except (ValueError, AttributeError):
        plats = None
    got = [str(v["checksum"]).lower() for v in (plats or {}).values() if isinstance(v, dict) and re.fullmatch(r"[0-9a-fA-F]{64}", str(v.get("checksum") or ""))]
    if not got:
        return None
    sums[version] = got
    return got


def claude_bin_check():
    """运行的 claude 程序本身：{"mismatch": {"path", "version"} 或 None, "path_writable": [目录], "path_relative": bool}，都没有是 None。
    mismatch：官方安装器装的那份，SHA256 和 Anthropic 公布的这个版本的校验和（任何一个平台的）都对不上。只查“原生”这种装法；
    文件没变（大小、修改时间）就用上次算的（CAM_HOME/scan-cache/claude-bin.json）。清单走 HTTPS 取，没有另外验它的 GPG 签名。
    path_writable：PATH 里排在 claude 所在目录前面（含它自己）、谁都能往里放文件的目录；path_relative：前面有“当前目录”。Windows 不看这两样。"""
    inst = claude_installs()
    if not inst:
        return None
    path, real, kind = inst[0]
    out = {"mismatch": None, "path_writable": [], "path_relative": False}
    if not IS_WIN:
        here = os.path.realpath(os.path.dirname(path))
        for d in os.environ.get("PATH", "").split(os.pathsep):
            if d in ("", "."):
                out["path_relative"] = True
                continue
            try:
                if os.stat(d).st_mode & 0o002:
                    out["path_writable"].append(short_path(d))
            except OSError:
                pass
            if os.path.realpath(d) == here:
                break
    if kind == "原生":
        base = os.path.basename(real)
        ver = base if re.fullmatch(r"\d+\.\d+\.\d+", base) else (re.search(r"\d+\.\d+\.\d+", claude_version(path) or "") or [None])[0]
        cache_file = os.path.join(cam_home(), "scan-cache", "claude-bin.json")
        try:
            cache = read_json(cache_file, {}) or {}
        except CamError:
            cache = {}
        cache = cache if isinstance(cache, dict) else {}
        before = json.dumps(cache, sort_keys=True)
        try:
            st = os.stat(real)
            sums = release_checksums(ver, cache) if ver else None
            if sums:
                key = [real, st.st_size, int(st.st_mtime)]
                if cache.get("file") != key or not cache.get("sha"):
                    h = hashlib.sha256()
                    with open(real, "rb") as f:
                        for chunk in iter(lambda: f.read(1 << 20), b""):
                            h.update(chunk)
                    cache["file"], cache["sha"] = key, h.hexdigest()
                if cache["sha"] not in sums:
                    out["mismatch"] = {"path": short_path(real), "version": ver}
        except OSError:
            pass
        if json.dumps(cache, sort_keys=True) != before:
            try:
                os.makedirs(os.path.dirname(cache_file), exist_ok=True)
                write_json_atomic(cache_file, cache, private=True, compact=True)
            except (OSError, CamError):
                pass
    return out if out["mismatch"] or out["path_writable"] or out["path_relative"] else None


def security2_scan(prev=None):
    """安全项第二批的结果：{"exposed", "old_backups", "root_cas", "mcp_risk", "transcript_keys", "claude_bin"}。
    六项同时查，总共最多等 SECURITY2_SECS 秒（系统命令慢、清单取不到的时候不拖着整次环境检测）；
    哪一项出了错或者没等到，这次沿用 prev（上次的结果）里的那一项，没有上次就是 None，不影响别的。"""
    t = os.environ.get("CAM_TEST_SECURITY2")
    if t is not None:
        return json.loads(t) if t else {}
    scans = {"exposed": store_exposure, "old_backups": old_login_backups, "root_cas": local_root_cas,
             "mcp_risk": mcp_risks, "transcript_keys": transcript_keys, "claude_bin": claude_bin_check}

    def guarded(fn):
        def run():
            try:
                return (fn(),)
            except Exception:  # noqa: BLE001
                return None
        return run
    res = run_parallel({k: guarded(fn) for k, fn in scans.items()}, SECURITY2_SECS)
    prev = prev if isinstance(prev, dict) else {}
    return {k: res[k][0] if res[k] else prev.get(k) for k in scans}


def local_env():
    """本机的区域设置、代理和 VPN 快照，和出口一起缓存，免得界面每次刷新都去跑系统命令。
    顶部环境卡和服务检测都用这一份，两边的分数才一致。hosts：hosts 文件里把 Claude 的域名指到了哪（没有是 []）；
    creds_mode：登录凭据文件别的用户也读得到时是它的权限，正常是 None；wifi：连着的 Wi-Fi 的名字和加没加密，有线、没查到是 None。
    安全项：history_keys（命令历史里留着密钥的文件）、perm_bypass（设成不问就执行的那份设置）、auto_run（钩子和 MCP 服务器）、
    config_mode（~/.claude.json 别人也读得到时的权限）、remote（在跑的远程控制软件）、lan（对局域网开放的面板和代理）、
    listen（本机开着的代理端口）、listen_n（一共几个端口在听，没问到是 None）。
    cc_settings：第三方中转、API Key 这类设置和多装的 claude 的摘要（cc_settings_summary；只有脚本版查，桌面版引擎没有这一项）。
    安全项第二批（security2）不在这里查：它们慢一些，check_region 另起一件事去查（security2_scan），查完放进同一份 env。"""
    tz = system_timezone()
    lc = system_locale()
    tun = default_route_tunnel()
    bypass, auto_run = auto_run_info()
    procs = process_names()
    listen, listen_n = local_ports()
    return {"tz": tz[0] if tz else None, "tz_cc": tz[1] if tz else [],
            "locale": lc[0] if lc else None, "locale_cc": lc[1] if lc else None, "dns": system_dns_servers(),
            "proxy": proxy_parts(), "tunnel": list(tun) if tun else None, "hosts": hosts_overrides(),
            "creds_mode": creds_file_mode(), "wifi": wifi_info(), "history_keys": history_keys(), "perm_bypass": bypass,
            "auto_run": auto_run, "config_mode": config_file_mode(), "remote": remote_apps(procs), "lan": lan_exposed(),
            "listen": listen, "listen_n": listen_n,
            "vpn_procs": vpn_process_scan(procs), "virtual_nics": virtual_interfaces(), "keyboard": keyboard_layout(),
            "cc_settings": cc_settings_summary(), "dest": traffic_dest()}


def proxy_vpn_items(env):
    """代理、VPN 两行（服务检测和顶部环境卡共用）。env 是 local_env() 的结果。"""
    out = []
    parts = env.get("proxy") or []
    out.append({"kind": "proxy", "level": "info" if parts else "ok", "text": "代理：" + ("；".join(parts) if parts else "未配置显式代理"),
                "advice": "请求经过代理，上面的出口地区是代理的出口，不是本机网络的出口" if parts else "没有代理环境变量或系统代理设置；TUN、透明代理仍可能接管流量，不能据此判断为直连"})
    tun = env.get("tunnel")
    if tun:
        out.append({"kind": "vpn", "level": "info", "text": f"VPN：默认路由走 {tun[0]}（{tun[1]}）",
                    "advice": "出口地区是 VPN 的出口，不代表本机所在地；Anthropic 按使用者实际所在地判断是否支持。"})
    else:
        out.append({"kind": "vpn", "level": "ok", "text": "VPN / TUN：默认路由未检出隧道",
                    "advice": "只检查默认路由；TUN 可以通过更具体的路由接管流量，未检出不代表 TUN 未开启。透明代理和路由器上的 VPN 也可能无法识别"})
    return out


LOCALE_ADVICE = ("系统语言只代表语言习惯，不代表所在地，所以只作参考、扣 2 分。想让它和所在地一致：在系统设置的“语言与地区”里"
                 "把“地区”改成你实际所在的国家（语言可以继续用中文）。")


def asn_label(asn):
    return f"AS{asn}" if asn else "AS?"


def hosting_exit(org):
    """运营商名像云服务商 / 机房时为 True（这类出口通常被当作 VPN / 代理流量）。"""
    low = (org or "").lower()
    return bool(low) and any(w in low for w in HOSTING_WORDS)


def system_locale():
    """本机系统语言 / 区域 (名称, 国家代码) 或 None。测试用 CAM_TEST_LOCALE="zh_CN"（空字符串表示查不到）。"""
    t = os.environ.get("CAM_TEST_LOCALE")
    if t is not None:
        name = t
    elif IS_MAC:
        name = _run_text(["defaults", "read", "-g", "AppleLocale"]).strip()
    elif IS_WIN:
        name = windows_env()["culture"]
    else:
        name = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG") or ""
    name = name.split(".", 1)[0].split("@", 1)[0].strip()
    if not name or name.upper() in ("C", "POSIX"):
        return None
    parts = name.replace("-", "_").split("_")
    cc = next((p.upper() for p in parts[1:] if len(p) == 2 and p.isalpha()), None)
    return name, cc


def fetch_status_page(timeout=6):
    """官方状态页，按 data["status_page"] 存的样子：先要 summary.json（各组件和没解决的事件，只留和这里有关的，见 parse_status_summary），
    连不上再要 status.json 的总体状态 {indicator, description}（这种没有 components，status_risk 按总体算）。
    都连不上返回 None。总共最多等 timeout 秒。"""
    end = time.monotonic() + timeout
    s = fetch_status_summary(timeout, end)
    if s:
        return s
    left = end - time.monotonic()
    if left < 0.5:
        return None
    st, txt = http_text(STATUS_URL, left)
    if st != 200:
        return None
    try:
        status = (json.loads(txt) or {}).get("status") or {}
    except (json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(status, dict) or not status.get("indicator"):
        return None
    return {"indicator": str(status["indicator"]), "description": str(status.get("description") or "")}


def system_timezone():
    """本机时区 (时区名, [国家代码]) 或 None。国家代码来自 tzdata 的 zone1970.tab，Windows 上来自 WINDOWS_ZONES，查不到时为空列表。

    测试用 CAM_TEST_TZ="Asia/Hong_Kong=HK"（空字符串表示查不到）。
    """
    t = os.environ.get("CAM_TEST_TZ")
    if t is not None:
        if not t:
            return None
        zone, _, cc = t.partition("=")
        return zone, [c for c in cc.split(",") if c]
    zone = (os.environ.get("TZ") or "").lstrip(":")
    if not zone and not IS_WIN:
        try:
            link = os.readlink("/etc/localtime")
            zone = link.split("zoneinfo/", 1)[1] if "zoneinfo/" in link else ""
        except OSError:
            zone = ""
    if not zone and IS_WIN:
        try:
            zone = subprocess.run(["tzutil", "/g"], capture_output=True, text=True, timeout=5, **NO_WINDOW).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            zone = ""
    if not zone:
        return None
    return zone, timezone_countries(zone)


# Windows 的时区名（tzutil /g 给的）→ 用在哪些国家 / 地区，主要的那个在前。取自 Unicode CLDR 的 windowsZones.xml，
# 和 Rust 版 health::WINDOWS_ZONES 是同一张表（tests/shared/windows_zones.json）。Windows 上没有 tzdata，时区对应的国家靠它认
WINDOWS_ZONES = {k: [c for c in v.split(",") if c] for k, _, v in (e.partition("=") for e in """
AUS Central Standard Time=AU;AUS Eastern Standard Time=AU;Afghanistan Standard Time=AF;Alaskan Standard Time=US;Alberta Standard Time=CA
Aleutian Standard Time=US;Altai Standard Time=RU;Arab Standard Time=SA,BH,KW,QA,YE;Arabian Standard Time=AE,OM;Arabic Standard Time=IQ
Argentina Standard Time=AR;Astrakhan Standard Time=RU;Atlantic Standard Time=CA,BM,GL;Aus Central W. Standard Time=AU
Azerbaijan Standard Time=AZ;Azores Standard Time=PT,GL;Bahia Standard Time=BR;Bangladesh Standard Time=BD,BT;Belarus Standard Time=BY
Bougainville Standard Time=PG;British Columbia Standard Time=CA;Canada Central Standard Time=CA;Cape Verde Standard Time=CV
Caucasus Standard Time=AM;Cen. Australia Standard Time=AU;Central America Standard Time=GT,BZ,CR,EC,HN,NI,SV
Central Asia Standard Time=KG,AQ,CN,IO;Central Brazilian Standard Time=BR;Central Europe Standard Time=HU,AL,CZ,ME,RS,SI,SK
Central European Standard Time=PL,BA,HR,MK;Central Pacific Standard Time=SB,AQ,FM,NC,VU;Central Standard Time=US,CA,MX
Central Standard Time (Mexico)=MX;Chatham Islands Standard Time=NZ;China Standard Time=CN,HK,MO;Cuba Standard Time=CU
Dateline Standard Time=;E. Africa Standard Time=KE,AQ,DJ,ER,ET,KM,MG,SO,TZ,UG,YT;E. Australia Standard Time=AU;E. Europe Standard Time=MD
E. South America Standard Time=BR;Easter Island Standard Time=CL;Eastern Standard Time=US,BS,CA;Eastern Standard Time (Mexico)=MX
Egypt Standard Time=EG;Ekaterinburg Standard Time=RU;FLE Standard Time=UA,AX,BG,EE,FI,LT,LV;Fiji Standard Time=FJ
GMT Standard Time=GB,ES,FO,GG,IE,IM,JE,PT;GTB Standard Time=RO,CY,GR;Georgian Standard Time=GE;Greenland Standard Time=GL
Greenwich Standard Time=IS,BF,CI,GH,GL,GM,GN,GW,LR,ML,MR,SH,SL,SN,TG;Haiti Standard Time=HT;Hawaiian Standard Time=US,CK,PF
India Standard Time=IN;Iran Standard Time=IR;Israel Standard Time=IL;Jordan Standard Time=JO;Kaliningrad Standard Time=RU
Korea Standard Time=KR;Libya Standard Time=LY;Line Islands Standard Time=KI;Lord Howe Standard Time=AU;Magadan Standard Time=RU
Magallanes Standard Time=CL;Manitoba Standard Time=CA;Marquesas Standard Time=PF;Mauritius Standard Time=MU,RE,SC
Middle East Standard Time=LB;Montevideo Standard Time=UY;Morocco Standard Time=MA,EH;Mountain Standard Time=US,CA,MX
Mountain Standard Time (Mexico)=MX;Myanmar Standard Time=MM,CC;N. Central Asia Standard Time=RU;Namibia Standard Time=NA
Nepal Standard Time=NP;New Zealand Standard Time=NZ,AQ;Newfoundland Standard Time=CA;Norfolk Standard Time=NF
North Asia East Standard Time=RU;North Asia Standard Time=RU;North Korea Standard Time=KP;Omsk Standard Time=RU;Pacific SA Standard Time=CL
Pacific Standard Time=US,CA;Pacific Standard Time (Mexico)=MX;Pakistan Standard Time=PK;Paraguay Standard Time=PY;Qyzylorda Standard Time=KZ
Romance Standard Time=FR,BE,DK,ES;Russia Time Zone 10=RU;Russia Time Zone 11=RU;Russia Time Zone 3=RU;Russian Standard Time=RU,UA
SA Eastern Standard Time=GF,AQ,BR,FK,SR;SA Pacific Standard Time=CO,BR,CA,EC,JM,KY,PA,PE
SA Western Standard Time=BO,AG,AI,AW,BB,BL,BQ,BR,CA,CW,DM,DO,GD,GP,GY,KN,LC,MF,MQ,MS,PR,SX,TT,VC,VG,VI
SE Asia Standard Time=TH,AQ,CX,ID,KH,LA,VN;Saint Pierre Standard Time=PM;Sakhalin Standard Time=RU;Samoa Standard Time=WS
Sao Tome Standard Time=ST;Saratov Standard Time=RU;Singapore Standard Time=SG,BN,ID,MY,PH
South Africa Standard Time=ZA,BI,BW,CD,LS,MW,MZ,RW,SZ,ZM,ZW;South Sudan Standard Time=SS;Sri Lanka Standard Time=LK;Sudan Standard Time=SD
Syria Standard Time=SY;Taipei Standard Time=TW;Tasmania Standard Time=AU;Tocantins Standard Time=BR;Tokyo Standard Time=JP,ID,PW,TL
Tomsk Standard Time=RU;Tonga Standard Time=TO;Transbaikal Standard Time=RU;Turkey Standard Time=TR;Turks And Caicos Standard Time=TC
US Eastern Standard Time=US;US Mountain Standard Time=US,CA,MX;UTC=;UTC+12=KI,MH,NR,TV,UM,WF;UTC+13=KI,TK;UTC-02=BR,GS;UTC-08=PN;UTC-09=PF
UTC-11=AS,NU,UM;Ulaanbaatar Standard Time=MN;Venezuela Standard Time=VE;Vladivostok Standard Time=RU;Volgograd Standard Time=RU
W. Australia Standard Time=AU;W. Central Africa Standard Time=NG,AO,BJ,CD,CF,CG,CM,DZ,GA,GQ,NE,TD,TN
W. Europe Standard Time=DE,AD,AT,CH,GI,IT,LI,LU,MC,MT,NL,NO,SE,SJ,SM,VA;W. Mongolia Standard Time=MN
West Asia Standard Time=UZ,AQ,KZ,MV,TF,TJ,TM;West Bank Standard Time=PS;West Pacific Standard Time=PG,AQ,FM,GU,MP;Yakutsk Standard Time=RU
Yukon Standard Time=CA
""".replace("\n", ";").split(";") if e)}


def windows_zone_countries(zone):
    """Windows 的时区名用在哪些国家（主要的在前），不认识的为空列表。关了“自动调整夏令时”时名字后面带 _dstoff，照样认。"""
    zone = (zone or "").strip()
    return list(WINDOWS_ZONES.get(zone[:-7] if zone.endswith("_dstoff") else zone, []))


def timezone_countries(zone):
    """时区名用在哪些国家：Asia/Singapore 这种查 tzdata 的 zone1970.tab，Windows 的时区名（China Standard Time 这种）查
    WINDOWS_ZONES；都查不到为空列表。"""
    for tab in ("/usr/share/zoneinfo/zone1970.tab", "/var/db/timezone/zoneinfo/zone1970.tab",
                "/usr/share/zoneinfo/zone.tab", "/var/db/timezone/zoneinfo/zone.tab"):
        try:
            with open(tab, encoding="utf-8") as f:
                for line in f:
                    parts = line.rstrip("\n").split("\t")
                    if not line.startswith("#") and len(parts) >= 3 and parts[2] == zone:
                        countries = [c for c in parts[0].split(",") if c]
                        if countries:
                            return countries
                        break
        except OSError:
            continue
    return windows_zone_countries(zone)


def decode_output(b):
    """子进程输出：先按 UTF-8，不行再按系统编码（Windows 上常是 GBK / OEM 代码页），解不了的字符用替换符，不抛异常。"""
    if not b:
        return ""
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        import locale  # noqa: PLC0415
        return b.decode(locale.getpreferredencoding(False) or "utf-8", errors="replace")


def _run_text(cmd, timeout=8):
    try:
        return decode_output(subprocess.run(cmd, capture_output=True, timeout=timeout, **NO_WINDOW).stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def system_proxy():
    """系统级代理设置（不是环境变量）：["HTTPS 127.0.0.1:7890", "PAC http://…"] 之类，没有时为空列表。
    测试用 CAM_TEST_PROXY="HTTPS 127.0.0.1:7890"（空字符串表示没有）。"""
    t = os.environ.get("CAM_TEST_PROXY")
    if t is not None:
        return [x for x in t.split(",") if x]
    out = []
    if IS_MAC:
        kv = {}
        for line in _run_text(["scutil", "--proxy"]).splitlines():
            if " : " in line:
                k, _, v = line.strip().partition(" : ")
                kv[k] = v.strip()
        for name, key in (("HTTPS", "HTTPS"), ("HTTP", "HTTP"), ("SOCKS", "SOCKS")):
            if kv.get(f"{key}Enable") == "1" and kv.get(f"{key}Proxy"):
                out.append(f"{name} {kv[f'{key}Proxy']}:{kv.get(f'{key}Port', '')}")
        if kv.get("ProxyAutoConfigEnable") == "1":
            out.append(f"PAC {kv.get('ProxyAutoConfigURLString', '')}")
    elif IS_WIN:
        key = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        txt = _run_text(["reg", "query", key])
        kv = {}
        for line in txt.splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3 and parts[1].startswith("REG_"):
                kv[parts[0]] = parts[2].strip()
        if kv.get("ProxyEnable", "").lower() in ("0x1", "1") and kv.get("ProxyServer"):
            out.append(f"系统代理 {kv['ProxyServer']}")
        if kv.get("AutoConfigURL"):
            out.append(f"PAC {kv['AutoConfigURL']}")
    elif shutil.which("gsettings"):
        mode = _run_text(["gsettings", "get", "org.gnome.system.proxy", "mode"]).strip().strip("'")
        if mode == "manual":
            host = _run_text(["gsettings", "get", "org.gnome.system.proxy.https", "host"]).strip().strip("'")
            port = _run_text(["gsettings", "get", "org.gnome.system.proxy.https", "port"]).strip()
            out.append(f"HTTPS {host}:{port}" if host else "系统代理（手动）")
        elif mode == "auto":
            out.append("PAC " + _run_text(["gsettings", "get", "org.gnome.system.proxy", "autoconfig-url"]).strip().strip("'"))
    return out


def tunnel_kind(name, desc=""):
    """接口名 / 描述看起来是 VPN 或隧道时返回说明，否则 None。"""
    low = (name or "").lower()
    if any(low.startswith(p) for p in TUNNEL_PREFIXES):
        return "VPN / 隧道接口"
    d = (desc or "").lower()
    if any(w in d for w in TUNNEL_WORDS):
        return "VPN / 隧道适配器"
    return None


def default_route_tunnel():
    """默认路由走的接口像 VPN / 隧道时返回 (接口名, 说明)，否则 None。只看默认路由，透明代理和路由器上的 VPN 看不出来。

    测试用 CAM_TEST_ROUTE_IF="utun4"（空字符串表示没有）。
    """
    t = os.environ.get("CAM_TEST_ROUTE_IF")
    if t is not None:
        k = tunnel_kind(t)
        return (t, k) if t and k else None
    name, desc = "", ""
    if IS_WIN:
        w = windows_env()
        name, desc = w["route"], w["route_desc"]
    elif IS_MAC:
        for line in _run_text(["route", "-n", "get", "default"]).splitlines():
            if line.strip().startswith("interface:"):
                name = line.split(":", 1)[1].strip()
    else:
        words = _run_text(["ip", "route", "show", "default"]).split()
        if "dev" in words:
            name = words[words.index("dev") + 1] if words.index("dev") + 1 < len(words) else ""
    k = tunnel_kind(name, desc)
    return (name, k) if name and k else None


def account_recent_regions(acc, now=None):
    """这个账号最近 ACCOUNT_REGION_DAYS 天用过的出口地区：{"days", "locs": [地区代码，最近用的在前], "last_at": 最近一次的时间}。
    环境评分里“当前账号在多个地区用过”和环境页的“各账号”卡用的是这同一份。
    规则和 Rust 版 health::account_recent_regions 一致（tests/shared/account_regions.json 的 recent）。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=ACCOUNT_REGION_DAYS)
    hits = [r for r in acc.get("regions") or []
            if isinstance(r, dict) and r.get("loc") and parse_iso(r.get("at")) and parse_iso(r["at"]) >= cutoff]
    return {"days": ACCOUNT_REGION_DAYS, "locs": [r["loc"] for r in hits], "last_at": hits[0]["at"] if hits else None}


def note_account_region(data, acc_id, loc, reg=None):
    """记一笔“这个账号在这个出口地区用过”，给风险提示和诊断导出用（每个账号只留最近几个地区）。

    reg 是当时的出口检测结果，有的话把 IP、运营商、城市、IP 类型一起记下；同一地区只留一条，次数累加、首次时间不变。
    ips 是这个地区最近用过的几个 IP（新的在前、不重复）：同一个地区换过 IP，诊断里照样对得上“用过同一个 IP 的号”。
    和上次用的地区不一样时另记一笔“换地区”（region_moves：at、from、to、last_at 上次在原地区的时间，新的在前）：
    诊断的“疑点”靠它看来回换了几次、最快多久换一次。
    规则和 Rust 版 health::note_account_region 一致（tests/shared/account_regions.json）。
    """
    if not acc_id or not loc:
        return
    for a in data.get("accounts") or []:
        if a["id"] == acc_id:
            old = next((r for r in (a.get("regions") or []) if r.get("loc") == loc), None) or {}
            regs = [r for r in (a.get("regions") or []) if r.get("loc") != loc]
            now = now_iso()
            prev = (a.get("regions") or [None])[0] or {}  # 最前面那条是上次用的地区
            if prev.get("loc") and prev["loc"] != loc:  # 换了地区：从哪到哪、上次在原来那个地区是什么时候
                move = {"at": now, "from": prev["loc"], "to": loc}
                if prev.get("at"):
                    move["last_at"] = prev["at"]
                a["region_moves"] = ([move] + list(a.get("region_moves") or []))[:REGION_MOVES_KEEP]
            entry = {"loc": loc, "at": now, "first_at": old.get("first_at") or old.get("at") or now,
                     "times": int(old.get("times") or 0) + 1}
            for k in ("ip", "org", "city", "ip_type"):
                v = (reg or {}).get(k) or old.get(k)
                if v:
                    entry[k] = v
            seen = [(reg or {}).get("ip")] + list(old.get("ips") or [old.get("ip")])  # 老版本记的只有 ip
            ips = list(dict.fromkeys(x for x in seen if isinstance(x, str) and x))[:REGION_IPS_KEEP]
            if ips:
                entry["ips"] = ips
            regs.insert(0, entry)
            a["regions"] = regs[:ACCOUNT_REGION_KEEP]


def exit_sightings(reg):
    """一次出口检测里各处看到的出口 [(哪一处, ip, 地区)]：claude.ai（EXIT_MAIN_HOST）在前，后面是 Claude Code 的 API、
    续登录的地址（reg["domains"]），再后面是测到了的第三方中转、远程 MCP 服务器（reg["probes"] 里 kind 是 relay / mcp 的）。
    没拿到 IP 的不算。"""
    reg = reg if isinstance(reg, dict) else {}
    seen = [(EXIT_MAIN_HOST, reg.get("ip"), reg.get("loc"))]
    seen += [(d.get("host"), d.get("ip"), d.get("loc")) for d in reg.get("domains") or [] if isinstance(d, dict)]
    seen += [(p.get("host"), p.get("ip"), p.get("loc")) for p in (reg.get("probes") if isinstance(reg.get("probes"), list) else [])
             if isinstance(p, dict) and p.get("kind") in ("relay", "mcp")]
    out = []
    for host, ip, loc in seen:
        if isinstance(host, str) and host and isinstance(ip, str) and ip and not any(o[0] == host for o in out):
            out.append((host, ip, loc if isinstance(loc, str) and loc else None))
    return out


def note_exits(data, reg, acc_id=None, at=None):
    """把这次检测各处看到的出口记进 data["exit_log"]（这台电脑测到过的出口，不分账号）：同一处、同一个 IP 只留一条
    {host, ip, loc, at 最近一次, first_at 第一次, times 次数, org / city / ip_type, accounts 当时在用的账号}，
    再测到就挪到最前面、次数加一；最多留 EXIT_LOG_KEEP 条。运营商、城市、IP 类型只查了 claude.ai 看到的那个 IP，
    别处看到的 IP 和它一样才带上。acc_id 是当时在用的 Claude Code 账号（没有就不记）。
    规则和 Rust 版 health::note_exits 一致（tests/shared/exit_log.json）。"""
    reg = reg if isinstance(reg, dict) else {}
    seen = exit_sightings(reg)
    if not seen:
        return
    at = at or now_iso()
    log = [e for e in (data.get("exit_log") if isinstance(data.get("exit_log"), list) else []) if isinstance(e, dict)]
    moves = []
    for host, ip, loc in reversed(seen):  # 倒着放：记完以后 claude.ai 那条在最前面
        prev = next((e for e in log if e.get("host") == host), None)  # 这一处上一次看到的出口
        if prev and isinstance(prev.get("ip"), str) and prev["ip"] and prev["ip"] != ip:
            mv = {"host": host, "at": at, "from_ip": prev["ip"], "to_ip": ip}
            for k, v in (("from_loc", prev.get("loc")), ("to_loc", loc)):
                if isinstance(v, str) and v:
                    mv[k] = v
            moves.insert(0, mv)
        old = next((e for e in log if e.get("host") == host and e.get("ip") == ip), None) or {}
        log = [e for e in log if not (e.get("host") == host and e.get("ip") == ip)]
        entry = {"host": host, "ip": ip, "at": at, "first_at": old.get("first_at") or old.get("at") or at,
                 "times": int(old.get("times") or 0) + 1}
        if loc or old.get("loc"):
            entry["loc"] = loc or old.get("loc")
        for k in ("org", "city", "ip_type"):
            v = (reg.get(k) if ip == reg.get("ip") else None) or old.get(k)
            if isinstance(v, str) and v:
                entry[k] = v
        accs = list(dict.fromkeys(x for x in [acc_id] + list(old.get("accounts") or []) if isinstance(x, str) and x))
        if accs:
            entry["accounts"] = accs[:EXIT_ACCOUNTS_KEEP]
        log.insert(0, entry)
    data["exit_log"] = log[:EXIT_LOG_KEEP]
    if moves:
        olds = [m for m in (data.get("exit_moves") if isinstance(data.get("exit_moves"), list) else []) if isinstance(m, dict)]
        data["exit_moves"] = (moves + olds)[:EXIT_MOVES_KEEP]


def url_host(v):
    """地址里的主机名（小写）：去掉协议、账号密码、端口、路径；看不出来返回 None。按字符串处理，和 Rust 版 url_host 一致。"""
    v = str(v or "").strip()
    rest = v.split("://", 1)[1] if "://" in v else v
    for c in "/?#":
        rest = rest.split(c, 1)[0]
    rest = rest.rsplit("@", 1)[-1]
    if rest.startswith("["):
        host = rest[1:].split("]", 1)[0] if "]" in rest else ""
    else:
        host = rest.split(":", 1)[0]
    host = host.strip().lower()
    return host if host and " " not in host else None


def relay_host(value):
    """ANTHROPIC_BASE_URL 指到了哪台不是 Anthropic 的主机（第三方中转）：返回主机名；没设、指向官方、看不出来（写的是 $…）返回 None。"""
    v = str(value or "").strip().strip("'\"")
    if not v or "$" in v:
        return None
    host = url_host(v)
    return None if not host or host == "anthropic.com" or host.endswith(".anthropic.com") else host


def mcp_remote_hosts(d):
    """~/.claude.json 的内容里连到别的地址的 MCP 服务器（配了 url 的）：[{"name", "host"}]，只留主机名（地址里可能带令牌），
    所有项目都能用的和各个项目自己的都算，同名同主机只留一个，按名字排，最多 MCP_REMOTE_KEEP 个。本机运行的（command）不算。"""
    if not isinstance(d, dict):
        return []
    groups = [d.get("mcpServers")]
    projects = d.get("projects") if isinstance(d.get("projects"), dict) else {}
    groups += [p.get("mcpServers") for p in projects.values() if isinstance(p, dict)]
    out = []
    for g in groups:
        for name, cfg in (g.items() if isinstance(g, dict) else ()):
            host = url_host(cfg.get("url")) if isinstance(cfg, dict) and isinstance(cfg.get("url"), str) else None
            item = {"name": str(name)[:40], "host": host}
            if host and item not in out:
                out.append(item)
    return sorted(out, key=lambda x: (x["name"], x["host"]))[:MCP_REMOTE_KEEP]


def traffic_dest():
    """Claude Code 的流量除了 Anthropic 那三处还会去哪：{"relay": 第三方中转的主机名或 None, "mcp": 远程 MCP 服务器 [{"name", "host"}]}。
    中转看环境变量 ANTHROPIC_BASE_URL，没有再看用户设置和系统统一设置里的 env；只读，不改。"""
    base = os.environ.get("ANTHROPIC_BASE_URL")
    for p in [os.path.join(claude_config_dir(), n) for n in ("settings.json", "settings.local.json")] + managed_settings_paths():
        if base:
            break
        try:
            st = read_json(p, None)
        except CamError:
            continue
        env = st.get("env") if isinstance(st, dict) else None
        base = env.get("ANTHROPIC_BASE_URL") if isinstance(env, dict) and isinstance(env.get("ANTHROPIC_BASE_URL"), str) else None
    try:
        mcp = mcp_remote_hosts(with_project_mcp(read_json(claude_json_file(), {})))
    except CamError:
        mcp = []
    return {"relay": relay_host(base), "mcp": mcp}


def with_project_mcp(d):
    """~/.claude.json 的内容，加上它记着的各个项目文件夹里 .mcp.json 配的 MCP 服务器（当成那个项目自己的）。
    最多看 MCP_PROJECTS_SCAN 个项目；读不了、坏掉的跳过。只读。"""
    if not isinstance(d, dict) or not isinstance(d.get("projects"), dict):
        return d
    projects = dict(d["projects"])
    for path in list(d["projects"])[:MCP_PROJECTS_SCAN]:
        f = os.path.join(str(path), ".mcp.json")
        try:
            j = read_json(f, None) if os.path.isfile(f) else None
        except (CamError, OSError, ValueError):
            continue
        if isinstance(j, dict) and isinstance(j.get("mcpServers"), dict):
            projects[f] = {"mcpServers": j["mcpServers"]}
    return dict(d, projects=projects)


def exit_log_view(data, limit=EXIT_LOG_SHOWN, now=None):
    """界面上的“出口记录”：这台电脑测到过的出口按 IP 去重，一个 IP 一行，最近测到的在前。
    {"since": 从什么时候开始记的, "total": 一共几个 IP, "rows": [最多 limit 行], "day": {"hours", "ips", "locs"} 最近
    EXIT_LOG_HOURS 小时测到过几个 IP、几个地区, "split": 现在几处看到的出口 IP 不一样（代理按域名分流）,
    "moves": 哪一处的出口什么时候从哪个 IP 换到了哪个（最近 EXIT_MOVES_SHOWN 次）[{"host", "at", "from_ip", "from_loc", "to_ip", "to_loc"}],
    "via": 本机和出口之间 {"proxy": 设的代理（密码遮掉）, "tunnel": 接管整机流量的 VPN 接口名},
    "dest": 另外会去的地方 {"relay": 第三方中转的主机名, "mcp": 远程 MCP 服务器 [{"name", "host"}]}（via、dest 是上次环境检测时读的）,
    "links": 上次出口检测每一处问得怎么样 [{"host", "kind": anthropic / relay / mcp, "name", "state": ok / noinfo（测不了）/ down（没连上）,
    "ip", "loc", "colo": Cloudflare 入口机房, "ms": 延迟}]（claude.ai 在最前面；还没检测过是 []）}。
    每行 {"ip", "loc", "hosts": 哪几处看到过（claude.ai 在前）, "now_hosts": 现在哪几处看到的是它（不是当前出口就是 []）,
    "first_at", "at", "times", "org", "city", "ip_type", "accounts": 当时在用的账号的名字}。
    规则和 Rust 版 health::exit_log_view 一致（tests/shared/exit_log.json）。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    log = [e for e in (data.get("exit_log") if isinstance(data.get("exit_log"), list) else [])
           if isinstance(e, dict) and isinstance(e.get("host"), str) and e["host"] and isinstance(e.get("ip"), str) and e["ip"]]
    reg = data.get("region") if isinstance(data.get("region"), dict) else {}
    cur = exit_sightings(reg) if reg.get("checked_at") else []
    names = {a.get("id"): a.get("label") for a in data.get("accounts") or [] if isinstance(a, dict)}
    order = lambda hosts: sorted(dict.fromkeys(hosts), key=lambda h: (h != EXIT_MAIN_HOST, h))  # noqa: E731
    groups = {}
    for e in log:  # 新的在前：每个 IP 最先碰到的那条就是最近测到的
        groups.setdefault(e["ip"], []).append(e)
    rows = []
    for ip, es in groups.items():
        firsts = [(parse_iso(e.get("first_at") or e.get("at")), e.get("first_at") or e.get("at")) for e in es]
        firsts = [f for f in firsts if f[0]]
        ids = list(dict.fromkeys(x for e in es for x in e.get("accounts") or [] if isinstance(x, str)))
        row = {"ip": ip, "loc": next((e["loc"] for e in es if e.get("loc")), None),
               "hosts": order(e["host"] for e in es), "now_hosts": order(h for h, i, _ in cur if i == ip),
               "first_at": min(firsts, key=lambda f: f[0])[1] if firsts else None, "at": es[0].get("at"),
               "times": max(int(e.get("times") or 1) for e in es),
               "accounts": [names[i] for i in ids if names.get(i)]}
        for k in ("org", "city", "ip_type"):
            row[k] = next((e[k] for e in es if e.get(k)), None)
        rows.append(row)
    cutoff = now - dt.timedelta(hours=EXIT_LOG_HOURS)
    recent = [e for e in log if parse_iso(e.get("at")) and parse_iso(e["at"]) >= cutoff]
    since = [r["first_at"] for r in rows if r["first_at"]]
    text = lambda v: v if isinstance(v, str) and v else None  # noqa: E731
    moves = [{"host": m["host"], "at": text(m.get("at")), "from_ip": m["from_ip"], "from_loc": text(m.get("from_loc")),
              "to_ip": m["to_ip"], "to_loc": text(m.get("to_loc"))}
             for m in (data.get("exit_moves") if isinstance(data.get("exit_moves"), list) else [])
             if isinstance(m, dict) and all(text(m.get(k)) for k in ("host", "from_ip", "to_ip"))]
    env = reg.get("env") if isinstance(reg.get("env"), dict) else {}
    tun = env.get("tunnel")
    dest = env.get("dest") if isinstance(env.get("dest"), dict) else {}
    via = {"proxy": [p for p in env.get("proxy") or [] if text(p)] if isinstance(env.get("proxy"), list) else [],
           "tunnel": text(tun[0]) if isinstance(tun, list) and tun else None}
    dest = {"relay": text(dest.get("relay")),
            "mcp": [{"name": m["name"], "host": m["host"]} for m in (dest.get("mcp") if isinstance(dest.get("mcp"), list) else [])
                    if isinstance(m, dict) and text(m.get("name")) and text(m.get("host"))]}
    num = lambda v: v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None  # noqa: E731
    links = []
    if reg.get("checked_at"):
        links.append({"host": EXIT_MAIN_HOST, "kind": "anthropic", "name": None, "state": "ok" if text(reg.get("ip")) else "down",
                      "ip": text(reg.get("ip")), "loc": text(reg.get("loc")), "colo": text(reg.get("colo")), "ms": num(reg.get("ms"))})
        for p in (reg.get("probes") if isinstance(reg.get("probes"), list) else []):
            if (isinstance(p, dict) and text(p.get("host")) and p.get("kind") in PROBE_KINDS and p.get("state") in PROBE_STATES
                    and not any(x["host"] == p["host"] for x in links)):
                links.append({"host": p["host"], "kind": p["kind"], "name": text(p.get("name")), "state": p["state"],
                              "ip": text(p.get("ip")), "loc": text(p.get("loc")), "colo": text(p.get("colo")), "ms": num(p.get("ms"))})
    return {"moves": moves[:EXIT_MOVES_SHOWN], "via": via, "dest": dest, "links": links,
            "since": min(since, key=parse_iso) if since else None, "total": len(rows), "rows": rows[:limit],
            "day": {"hours": EXIT_LOG_HOURS, "ips": len({e["ip"] for e in recent}), "locs": len({e["loc"] for e in recent if e.get("loc")})},
            "split": len({i for _, i, _ in cur}) > 1}


EXIT_HOST_NAMES = {EXIT_MAIN_HOST: "网页版", "api.anthropic.com": "API", "platform.claude.com": "续登录", "mcp-proxy.anthropic.com": "连接器"}


def exit_log_lines(view):
    """出口记录写成几行（命令行、诊断报告用）：一个 IP 一行，哪几处看到过、运营商、第一次和最近一次、次数。"""
    def when(v):
        t = parse_iso(v)
        return t.astimezone().strftime("%m-%d %H:%M") if t else "?"
    out = []
    for r in view["rows"]:
        hosts = "、".join(EXIT_HOST_NAMES.get(h, h) for h in r["hosts"])
        what = " · ".join(x for x in (r.get("org"), r.get("city"), IP_TYPE_NAMES.get(r.get("ip_type"))) if x)
        out.append(f"{region_label(r['loc']) if r.get('loc') else '?'} {r['ip']}（{hosts}）" + (f" · {what}" if what else "")
                   + f" · 首次 {when(r['first_at'])} · 最近 {when(r['at'])} · {r['times']} 次"
                   + (f" · 当时在用：{'、'.join(r['accounts'])}" if r["accounts"] else "")
                   + ("  ← 现在的出口" if r["now_hosts"] else ""))
    return out


def exit_moves_lines(view):
    """出口变化写成几行：哪一处、什么时候、从哪个出口换到哪个。"""
    def when(v):
        t = parse_iso(v)
        return t.astimezone().strftime("%m-%d %H:%M") if t else "?"
    side = lambda ip, loc: f"{region_label(loc) + ' ' if loc else ''}{ip}"  # noqa: E731
    return [f"{when(m['at'])} {EXIT_HOST_NAMES.get(m['host'], m['host'])}：{side(m['from_ip'], m['from_loc'])} → {side(m['to_ip'], m['to_loc'])}"
            for m in view.get("moves") or []]


def exit_route_lines(view):
    """出口记录下面补的几行：本机和出口之间隔着什么、另外会去的地方（第三方中转、远程 MCP 服务器）、最近的出口变化。没有的不写。"""
    via, dest = view.get("via") or {}, view.get("dest") or {}
    out = []
    between = list(via.get("proxy") or []) + ([f"VPN 接口 {via['tunnel']}"] if via.get("tunnel") else [])
    if between:
        out.append("本机和出口之间：" + "；".join(between))
    links = {x["host"]: x for x in view.get("links") or []}

    def exit_of(host):
        x = links.get(host)
        if not x:
            return "出口没测"
        if x["state"] == "ok":
            return (f"出口 {region_label(x['loc']) + ' ' if x.get('loc') else ''}{x['ip']}"
                    + (f"，{x['ms']} 毫秒" if x.get("ms") is not None else ""))
        return "出口测不了：这个地址不在 Cloudflare 后面" if x["state"] == "noinfo" else "这次没连上"
    if dest.get("relay"):
        out.append(f"第三方中转：{dest['relay']}（Claude Code 的对话请求发到这里，不直接到 api.anthropic.com；{exit_of(dest['relay'])}）")
    if dest.get("mcp"):
        out.append("远程 MCP 服务器（直接连它们自己的地址）：" + "、".join(f"{m['name']}（{m['host']}，{exit_of(m['host'])}）" for m in dest["mcp"]))
    own = [x for x in links.values() if x["kind"] == "anthropic"]
    if any(x["state"] != "ok" or x.get("ms") is not None for x in own):
        out.append("上次检测各处的情况：" + "、".join(
            f"{EXIT_HOST_NAMES.get(x['host'], x['host'])} " + ((f"{x['ms']} 毫秒" if x.get("ms") is not None else "通")
                                                             + (f"（经 {x['colo']}）" if x.get("colo") else "")
                                                             if x["state"] == "ok" else "没连上") for x in own))
    moves = exit_moves_lines(view)
    if moves:
        out.append("最近的出口变化：")
        out += ["  " + m for m in moves]
    return out


def exit_log_summary(view):
    """出口记录上面那一句：最近 24 小时测到过几个 IP、几个地区；现在几处看到的不一样就说一声。"""
    d = view["day"]
    return (f"最近 {d['hours']} 小时测到过 {d['ips']} 个出口 IP、{d['locs']} 个地区"
            + ("；现在几处看到的出口 IP 不一样（代理按域名分流了）" if view["split"] else ""))


ENV_STALE_ADVICE = ("重新检测：运行 cam doctor，或在面板的“环境”里点“重新检测”。"
                    "开着面板（cam serve）、桌面版或菜单栏小工具时会定时自动检测。")
ENV_FAILED_ADVICE = ("多半是网络刚好断了一下，或者代理在换节点。开着面板（cam serve）、桌面版或菜单栏小工具时过一会儿会自动重试，"
                     "连上就恢复；想马上重测：运行 cam doctor，或在面板的“环境”里点“重新检测”。")


def cached_region_loc(data, max_age=REGION_FRESH_SECS):
    """后台最近一次检测到的出口地区；超过 max_age 秒或没检测过时为 None。"""
    reg = data.get("region") or {}
    at = parse_iso(reg.get("checked_at"))
    if reg.get("loc") and at and (dt.datetime.now(dt.timezone.utc) - at).total_seconds() <= max_age:
        return reg["loc"]
    return None


def region_view(data):
    """界面常显用的出口地区状态（不联网，用后台上次检测的结果）。没检测过时 status 为 None。
    failed_at / fail_count：最近一次检测没连上（这时其它字段还是上一次查到的，checked_at 是那一次的时间）。"""
    c = data.get("region") or {}
    if not c.get("checked_at"):
        return {"loc": None, "loc_name": None, "ip": None, "status": None, "checked_at": None, "message": "还没有检测过出口地区", "advice": "",
                "warp": False, "prev_loc": None, "changed_at": None, "org": None, "asn": None, "city": None, "ip_type": None,
                "reg_loc": None, "reg_loc_name": None, "meta_source": None, "lookup_mode": None, "failed_at": None, "fail_count": 0,
                "plain_http": None, "wifi": None, "cc_settings": None, "domains": [], "env_at": None, "tz": None, "locale": None}
    status = region_status(c.get("loc"))
    return {"loc": c.get("loc"), "loc_name": region_name(c.get("loc")), "ip": c.get("ip"), "status": status, "checked_at": c["checked_at"],
            "message": region_message(c.get("loc"), status), "advice": REGION_ADVICE[status],
            "warp": bool(c.get("warp")), "prev_loc": c.get("prev_loc"), "changed_at": c.get("changed_at"),
            "org": c.get("org"), "asn": c.get("asn"), "city": c.get("city"), "ip_type": c.get("ip_type"),
            "reg_loc": c.get("reg_loc"), "reg_loc_name": region_name(c.get("reg_loc")),
            "meta_source": c.get("meta_source"), "lookup_mode": c.get("lookup_mode"),
            "failed_at": c.get("failed_at"), "fail_count": int(c.get("fail_count") or 0),
            # 本机设置（时区、代理、hosts、安全项这些）上一次是什么时候读的；出口没查到的那几次它也会更新，所以和 checked_at 可能不一样
            "env_at": c.get("env_at") if isinstance(c.get("env_at"), str) else None,
            # 系统的时区和语言（上次环境检测读的，没读到是 None）：面板拿来和浏览器自己的比
            "tz": (lambda e: e.get("tz") if isinstance(e.get("tz"), str) else None)(c.get("env") if isinstance(c.get("env"), dict) else {}),
            "locale": (lambda e: e.get("locale") if isinstance(e.get("locale"), str) else None)(c.get("env") if isinstance(c.get("env"), dict) else {}),
            # 明文网页有没有被中途改动：True 没被改，False 被改了，None 没测（关掉了外部查询、或者没连上）
            "plain_http": (c.get("plain_http") or {}).get("ok") if isinstance(c.get("plain_http"), dict) else None,
            # 连着的 Wi-Fi：{"ssid", "security": open / wep / wpa}；有线、没查到是 None
            "wifi": (lambda w: {"ssid": w.get("ssid"), "security": w.get("security")} if isinstance(w, dict) and w.get("security") else None)(
                (c.get("env") or {}).get("wifi") if isinstance(c.get("env"), dict) else None),
            # 本机的 Claude Code 设置里有几项要留意（第三方中转、API Key、多装的 claude）：0 是查了没有，None 是没查（旧缓存、桌面版引擎）
            "cc_settings": (lambda v: v["n"] if isinstance(v, dict) and isinstance(v.get("n"), int) and not isinstance(v["n"], bool) else None)(
                (c.get("env") or {}).get("cc_settings") if isinstance(c.get("env"), dict) else None),
            # Claude Code 用的 API、续登录的地址各自看到的出口：[{"host", "ip", "loc", "status"}]，没问到是 []
            "domains": [dict(d, status=region_status(d["loc"])) for d in c.get("domains") or []
                        if isinstance(d, dict) and d.get("loc") and d.get("host")]}


def net_fingerprint():
    """本机现在连的是哪张网（短哈希，只在本机比较用）：默认路由用的本机地址，IPv6 只取前 64 位（后半截隔一阵自己会换）。
    换 Wi-Fi、插拔网线、开关接管整机流量的 VPN 时会变；代理换节点在本机看不出来，那种靠定时检测。
    不发任何数据包（UDP 的 connect 只让系统选路）。没有网络时返回 ""。"""
    fake = os.environ.get("CAM_TEST_NET")
    if fake is not None:
        return fake
    addrs = []
    for fam, host in ((socket.AF_INET, "1.1.1.1"), (socket.AF_INET6, "2606:4700:4700::1111")):
        try:
            with socket.socket(fam, socket.SOCK_DGRAM) as s:
                s.connect((host, 53))
                addrs.append(s.getsockname()[0])
        except (OSError, ValueError):
            continue
    return net_fingerprint_of(addrs)


def net_fingerprint_of(addrs):
    """net_fingerprint 的计算部分：addrs 是默认路由用的本机地址（文字形式，IPv4 在前、IPv6 在后）。
    IPv6 只取前 64 位；链路本地地址（fe80::/10）哪张网都是它，不算。一个能用的都没有返回 ""。
    两个版本读写同一个 region.net，算出来的必须是同一个值：规则和 Rust 版 health::net_fingerprint_of 一致
    （tests/shared/region_check.json）。"""
    parts = []
    for ip in addrs:
        if ":" not in ip:
            parts.append(ip)
            continue
        try:
            raw = socket.inet_pton(socket.AF_INET6, ip.split("%")[0])
        except (OSError, ValueError):
            continue
        if not (raw[0] == 0xfe and raw[1] & 0xc0 == 0x80):
            parts.append(raw[:8].hex())
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:12] if parts else ""


def region_trusted(data):
    """上次环境检测的结果现在还能直接用：一小时内查到的，之后没有失败过，本机也没换网络。"""
    reg = data.get("region") or {}
    if not cached_region_loc(data) or reg.get("failed_at"):
        return False
    fp = net_fingerprint()
    return not (fp and reg.get("net") and fp != reg["net"])


def region_check_fresh(age, fage, max_age, moved):
    """check_region 这一次可以跳过：max_age 秒内查到过，本机没换网络；上次没连上的话只看离那次失败有没有到
    REGION_RETRY_SECS 秒（max_age 更短就按它）。age / fage：离上次查到 / 上次没连上过了几秒，没有过是 None。
    规则和 Rust 版 health::region_check_fresh 一致（tests/shared/region_check.json）。"""
    if fage is not None:
        return fage < min(max_age, REGION_RETRY_SECS)
    return age is not None and age < max_age and not moved


def region_retry_wait(fail_count, refresh_min):
    """环境检测没连上之后隔几秒重试：从 REGION_RETRY_SECS 起每连着失败一次翻一倍（最多翻四次），
    最长不超过定时检测的间隔。规则和 Rust 版 health::region_retry_wait 一致（tests/shared/region_check.json）。"""
    n = max(1, int(fail_count or 1))
    return min(REGION_RETRY_SECS * 2 ** min(n - 1, 4), max(REGION_RETRY_SECS, refresh_min * 60))


def region_recheck_due(data, st, refresh_min, now=None):
    """两次定时检测之间要不要补测一次环境（background_round 每轮问一次，st 是它的状态）：
    本机换了网络（net_fingerprint 和上次不一样；NET_RECHECK_SECS 秒内最多补测一次），
    或者上次没连上、到了重试的时候（从 REGION_RETRY_SECS 起每失败一次翻一倍，最长不超过定时检测的间隔）。"""
    now = time.time() if now is None else now
    reg = data.get("region") or {}
    fp, seen = net_fingerprint(), st.get("net") or reg.get("net")
    if fp and fp != seen and (not seen or now - float(st.get("net_at") or 0) >= NET_RECHECK_SECS):
        st["net"], st["net_at"] = fp, now
        if seen:
            return True
    if reg.get("failed_at"):
        age = _age_secs(reg["failed_at"])
        return age is None or age >= region_retry_wait(reg.get("fail_count"), refresh_min)
    return False


def check_region(store, max_age=300, note=True, prog=None):
    """后台定时调用：检测出口地区（连带 WARP、时钟偏差）和 Anthropic 官方状态页，记到 data["region"] / data["status_page"]，
    并给当前账号记一笔地区。max_age 秒内查到过就跳过（本机换了网络的不跳）；上次没连上的话 REGION_RETRY_SECS 秒内不重试
    （max_age 更短就按它）。

    这次没连上、以前查到过：出口那一份留着不动（checked_at 还是查到那次的时间），只记 failed_at / fail_count，
    界面据此说“最近一次没连上，先用上一次的结果”；连上了就清掉。从没查到过的还是记成查不到。
    本机设置（代理、VPN、时区、DNS）不用联网，每次都更新。只记录，不干预任何操作。
    做完后评分变了就记一笔（note_risk）；note=False 不记：服务检测先调这里、自己还要接着测别的，等它全做完一起记，不然一次检测记成两笔。
    prog（CheckProgress）给了就把 REGION_STEPS 这几步做到哪了记进去。"""
    prog = prog or NO_PROGRESS
    data = store.load()
    old = data.get("region") or {}
    fp = net_fingerprint()
    moved = bool(fp and old.get("net") and fp != old["net"])  # 本机换了网络：上次查到的是另一张网的，没到 max_age 也重测
    if region_check_fresh(_age_secs(old.get("checked_at")), _age_secs(old.get("failed_at")), max_age, moved):
        for k in REGION_STEPS:
            prog.skip(k, "刚测过，沿用上次的结果")
        if note:
            note_risk(store)  # 这次没重测，分数也可能变了（出口变化的观察期过了、切了账号）
        return region_view(data)
    cfg = ip_lookup_config(store)
    # 出口、状态页、本机设置几件事并行，互不等待
    jobs = {"r": lambda: detect_region(6, cfg, old, prog), "sp": tracked(prog, "status", fetch_status_page, bool, "没查到"),
            "env": tracked(prog, "local", local_env), "net": net_fingerprint, "proxy": lambda: proxies_back(data),
            "sec2": lambda: security2_scan((old.get("env") or {}).get("security2"))}
    if cfg["mode"] != "off":  # 明文网页有没有被改：要访问一个 Anthropic 以外的地址，“外部 IP 查询”关掉时不做
        jobs["plain"] = tracked(prog, "plain", plain_http_check, lambda v: v is not None, "没连上")
    try:
        res = run_parallel(jobs, REGION_CHECK_BUDGET, {"sp": 7, "env": 10, "net": 2, "proxy": PROXY_PROBE_SECS + 1, "plain": PLAIN_HTTP_SECS + 1,
                                                         "sec2": SECURITY2_SECS + 1})
    finally:
        prog.expire(REGION_STEPS)
    r, sp, env, back = res["r"] or {}, res["sp"], res["env"], res["proxy"] or set()
    if env is not None:  # 安全项第二批放进同一份本机设置里；这次没等到就沿用上次的
        prev_env = old.get("env") if isinstance(old.get("env"), dict) else {}
        env["security2"] = res["sec2"] if res["sec2"] is not None else prev_env.get("security2")
    with store.lock():
        data = store.load()
        old = data.get("region") or {}
        now = now_iso()
        if r.get("loc") or not old.get("loc"):
            reg = {k: r.get(k) for k in ("loc", "ip", "colo", "ms", "skew") + META_FIELDS + STACK_FIELDS}
            reg["domains"] = r.get("domains") or []
            reg["probes"] = r.get("probes") or []
            for ak in ("abuse_score", "abuse_reports", "abuse_usage"):
                if r.get(ak) is not None:
                    reg[ak] = r[ak]
            reg.update(warp=bool(r.get("warp")), lookup_mode=cfg["mode"], env=old.get("env"), env_at=old.get("env_at"),
                       checked_at=now, net=res["net"] or "")
            last = old.get("loc") or old.get("last_loc")  # 中间失败过一次也和最后一次知道的出口比
            reg["last_loc"] = reg["loc"] or last
            if last and reg["loc"] and last != reg["loc"]:
                reg["prev_loc"], reg["changed_at"] = last, now
            elif old.get("prev_loc"):
                reg["prev_loc"], reg["changed_at"] = old["prev_loc"], old.get("changed_at")
        else:  # 这次没连上，手里有以前查到的：留着那一份
            reg = dict(old)
        if not r.get("loc"):
            reg.update(failed_at=now, fail_count=int(old.get("fail_count") or 0) + 1)
        if env is not None:
            reg.update(env=env, env_at=now)
        if res.get("plain"):  # 这次测到了：记下；没测、没连上就当不知道，不留上一次的
            reg["plain_http"] = res["plain"]
        else:
            reg.pop("plain_http", None)
        new_ip = r.get("ip")
        old_ip = old.get("ip")
        ip_changes = list(old.get("ip_changes") or [])
        if new_ip and old_ip and new_ip != old_ip:
            ip_changes.insert(0, {"ip": new_ip, "from_ip": old_ip, "at": now})
            ip_changes = ip_changes[:IP_CHANGES_KEEP]
        reg["ip_changes"] = ip_changes
        data["region"] = reg
        if sp:  # 状态页这次没连上就留着上次的（它自己带时间，过一小时不再算数）
            data["status_page"] = dict(sp, checked_at=now)
        if r.get("loc"):
            note_account_region(data, (data.get("active") or {}).get("claude_code"), reg["loc"], reg)
            note_exits(data, reg, (data.get("active") or {}).get("claude_code"), now)  # 各处看到的出口（含 API、续登录）记进出口记录
            fill_incident_exits(data)  # 刚出过事、当时记下的出口是旧的：把这次测到的补进现场
        ss = data.get("service_status")
        if isinstance(ss, dict):
            # 连得上 claude.ai 了：只清掉它能证明已经好了的（DNS、证书、claude.ai 连不上）；代理又连得上了的也清掉
            ss["items"] = [i for i in ss.get("items") or []
                           if not (r.get("loc") and resolved_by_trace(i)) and proxy_key(i) not in back]
            if not ss["items"]:
                data.pop("service_status", None)
        store.save(data)
    if note:
        note_risk(store)
    return region_view(data)


def region_fail_item(reg):
    """最近一次环境检测没连上、手里还有以前查到的出口时的那一条提示；顶部环境卡（risk_items）和服务检测共用，两边扣分才一致。
    那份结果还新（一小时内）：只说一声，不扣分；已经旧了：出口现在是哪里说不准，按“查不到”提醒。
    上一次查到的出口不在支持名单时也只说一声：“不在名单”那条已经提醒并扣过分了，不再叠一条。没失败过返回 None。"""
    if not (reg.get("failed_at") and reg.get("loc") and reg.get("checked_at")):
        return None
    age = _age_secs(reg["checked_at"])
    if (age is not None and age <= REGION_FRESH_SECS) or region_status(reg["loc"]) == "unsupported":
        return {"kind": "env_failed", "level": "info",
                "text": f"最近一次环境检测没连上（{fmt_ago(reg['failed_at'])}），先用上一次查到的结果（{fmt_ago(reg['checked_at'])}）",
                "advice": ENV_FAILED_ADVICE}
    n = int(reg.get("fail_count") or 1)
    return {"kind": "region_unknown", "level": "warn",
            "text": f"出口地区现在查不到：{f'连续 {n} 次检测都' if n > 1 else '最近一次检测'}没连上 claude.ai 和 Cloudflare，"
                    f"上一次查到是 {region_label(reg['loc'])}（{fmt_ago(reg['checked_at'])}）",
            "advice": REGION_ADVICE["unknown"]}


def proxy_key(item):
    """服务检测记下的“代理连不上”那一条对应的 (主机, 端口)；别的条目返回 None。"""
    return (item.get("host"), item.get("port")) if item.get("kind") == "proxy_down" and item.get("host") else None


def proxies_back(data):
    """上次服务检测记下连不上的代理，现在又连得上了的：{(主机, 端口)}。只连一下本机设的代理端口，不发别的。"""
    keys = {proxy_key(i) for i in (data.get("service_status") or {}).get("items") or []} - {None}
    return {k for k in keys if isinstance(k[1], int) and port_open(k[0], k[1], PROXY_PROBE_SECS) == ""}


def resolved_by_trace(item):
    """后台连上了 claude.ai 的 trace，就能证明这条服务检测问题已经好了：DNS、证书、claude.ai 连不上。
    人机验证、服务端错误、api.anthropic.com 的问题证明不了，留到下次服务检测或一小时后过期。"""
    k = item.get("kind")
    return k in ("dns", "tls") or (k == "web" and "连不上" in (item.get("text") or ""))


def ip_change_rate(reg):
    """24 小时内 IP 换了几次。"""
    changes = reg.get("ip_changes") or []
    cutoff = time.time() - 86400
    return sum(1 for c in changes if isinstance(c, dict) and parse_iso(c.get("at")) and parse_iso(c["at"]).timestamp() > cutoff)


def segment_risk(ip, data):
    """当前 IP 的 /24 网段有没有出过事。返回 {"count": N, "ips": [...]} 或 None。"""
    if not ip or ":" in ip:
        return None
    parts = ip.rsplit(".", 1)
    if len(parts) != 2:
        return None
    prefix = parts[0] + "."
    incident_ips = set()
    for a in data.get("accounts") or []:
        for inc in a.get("incidents") or []:
            iip = ((inc.get("region") or {}).get("ip") or "")
            if iip and iip != ip and iip.startswith(prefix) and ":" not in iip:
                incident_ips.add(iip)
    if not incident_ips:
        return None
    return {"count": len(incident_ips), "ips": sorted(incident_ips)}


def risk_items(data, include_region=True, note_age=True):
    """根据后台缓存和本机设置算出的风险提示（不联网）：[{"kind", "level", "text", "advice"}]。

    只提示，不拦任何操作；界面把 warn / bad 的常显在顶部，info 只在服务检查里列出。
    上次环境检测超过一小时（后台没在跑时会这样）：从那次结果里算出来的每一条后面标上是多久以前测的，
    再加一条 env_stale 说明怎么重新检测；官方状态页的故障过了一小时不再算数。note_age=False 不标（调用方自己说了是多久前的）。
    最近一次检测没连上（failed_at）：出口还按上一次查到的算，另加一条 region_fail_item 说明。
    """
    out = []
    now = dt.datetime.now(dt.timezone.utc)
    reg = data.get("region") or {}
    age = _age_secs(reg.get("checked_at"))
    old = f"（{fmt_ago(reg['checked_at'])}检测的）" if note_age and age is not None and age > REGION_FRESH_SECS else ""
    env_at = reg.get("env_at") or reg.get("checked_at")  # 本机设置每次都更新，出口没连上那次也是
    env_age = _age_secs(env_at)
    env_old = f"（{fmt_ago(env_at)}检测的）" if note_age and env_age is not None and env_age > REGION_FRESH_SECS else ""

    def add(kind, level, text, advice="", cached=True):
        # cached：这一条是从上次环境检测的结果里算出来的，结果旧了要标出来；自己带时间或不靠那次检测的传 False
        out.append({"kind": kind, "level": level, "text": text + (old if cached else ""), "advice": advice})

    loc = reg.get("loc") if reg.get("checked_at") else None
    if include_region and loc and region_status(loc) == "unsupported":
        add("region", "warn", region_message(loc, "unsupported"), REGION_ADVICE["unsupported"])
    if include_region and reg.get("checked_at") and not loc:
        add("region_unknown", "warn", "出口地区查不到：上次检测连不上 claude.ai 和 Cloudflare", REGION_ADVICE["unknown"])
    fail = region_fail_item(reg)
    if fail and include_region:
        out.append(fail)
    if include_region and reg.get("checked_at"):  # 代理 / VPN：和服务检测用同一份缓存，扣分一致
        e = reg.get("env") if isinstance(reg.get("env"), dict) else {}
        if "proxy" in e:
            out.extend(dict(i, text=i["text"] + env_old) for i in proxy_vpn_items(e) if i["level"] != "ok")
    if include_region:  # 最近一次服务检测发现的连接问题（后台检测到网络恢复后会清掉）
        ss = data.get("service_status") or {}
        at = parse_iso(ss.get("checked_at"))
        if at and (now - at).total_seconds() < 3600:
            for it in ss.get("items") or []:
                add(it["kind"], it["level"], it["text"], it.get("advice", ""), cached=False)
                if it.get("notice"):
                    out[-1]["notice"] = True
    changed = parse_iso(reg.get("changed_at"))
    if reg.get("prev_loc") and loc and changed and (now - changed).total_seconds() < REGION_CHANGE_HOURS * 3600:
        # 网络探测不等于账号登录；当前出口已支持时只保留历史，避免恢复后仍因旧出口扣分。
        supported_change = region_status(loc) == "supported"
        add("region_change", "info" if supported_change else "warn",
            f"出口地区变化：{region_label(reg['prev_loc'])} → {region_label(loc)}（{fmt_ago(reg['changed_at'])}）",
            "当前出口在支持名单内。换网络、出差或开关 TUN / 代理都可能造成变化；这是网络检测记录，不等于账号异地登录。"
            "保留 24 小时供排查，不额外扣分；账号使用地区另列提示。" if supported_change else
            "网络检测出口发生变化，当前出口不在支持名单内。请结合当前出口地区和 Claude 服务实测判断；"
            "这条记录不等于账号异地登录，账号使用地区另列提示。", cached=False)
    if loc and reg.get("meta_loc") and reg["meta_loc"] != loc:
        add("region_mismatch", "warn",
            f"出口地区判定不一致：trace 接口看到 {region_label(loc)}，meta 接口看到 {region_label(reg['meta_loc'])}",
            "多半是 IPv4 和 IPv6 走了不同出口，或代理只分流了一部分流量。这种情况下服务端看到的地区可能和你以为的不一样，"
            "先统一出口再判断。")
    doms = [d for d in reg.get("domains") or [] if isinstance(d, dict) and d.get("loc") and d.get("host")]
    diff = [d for d in doms if loc and d["loc"] != loc]
    if diff:  # Claude Code 用的 API、续登录的地址看到的出口和 claude.ai 看到的不一样
        bad = region_status(loc) == "supported" and any(region_status(d["loc"]) != "supported" for d in diff)
        seen = "，".join(f"{d['host']} 看到的是 {region_label(d['loc'])}" for d in diff)
        add("domain_region", "bad" if bad else "warn",
            f"Anthropic 几处地址看到的出口地区不一样：claude.ai 看到的是 {region_label(loc)}，{seen}" + ("，不在支持名单内" if bad else ""),
            DOMAIN_REGION_BAD_ADVICE if bad else DOMAIN_REGION_ADVICE)
    ip_type = reg.get("ip_type")
    proxy_types = ("proxy", "vpn", "residential_proxy", "datacenter_proxy", "mobile_proxy")
    if ip_type == "tor":
        add("tor_exit", "warn", f"出口 IP 是 Tor 出口节点（{reg.get('org') or '?'}）",
            "Tor 出口几乎一定会被当作高风险流量，账号很容易被限制；人所在地仍按实际位置判断。")
    elif ip_type in proxy_types:
        type_name = IP_TYPE_NAMES.get(ip_type, ip_type)
        add("proxy_ip", "warn", f"出口 IP 被数据库标记为{type_name}（{reg.get('org') or '?'}，{asn_label(reg.get('asn'))}）",
            "服务端的 IP 库同样能查到这个标记，这是最常见的风控信号之一；人所在地仍按实际位置判断。"
            + ("住宅代理比机房代理更难识别，但并非不可识别。" if ip_type == "residential_proxy" else ""))
    elif ip_type == "hosting" or (ip_type is None and hosting_exit(reg.get("org"))):
        add("isp", "warn", f"出口 IP 属于 {reg.get('org') or '?'}（{asn_label(reg.get('asn'))}），是机房 / 云服务器，不是家庭或公司宽带",
            "这类出口通常被当作 VPN / 代理流量看待，是常见的风控信号之一；人所在地仍按实际位置判断。")
    if reg.get("reg_loc") and loc and reg["reg_loc"] != loc:
        add("ip_origin", "info", f"出口 IP 注册在 {region_label(reg['reg_loc'])}，定位在 {region_label(loc)}（广播 IP）",
            "不同地理库可能把它判到不同国家，服务端看到的国家不一定和这里一致。")
    if reg.get("v4_loc") and reg.get("v6_loc") and reg["v4_loc"] != reg["v6_loc"]:
        add("ipv6_mismatch", "warn",
            f"IPv4 出口在 {region_label(reg['v4_loc'])}，IPv6 出口在 {region_label(reg['v6_loc'])}（{reg.get('v6_ip')}），两个协议走了不同的出口",
            "VPN / 代理通常只接管 IPv4，IPv6 直接从本机网络出去，服务端通过 IPv6 看到的就是本机网络的真实出口。"
            "如果 IPv6 这边在不支持地区，政策按实际所在地判断，风险与 IPv4 出口无关。")
    rate = ip_change_rate(reg)
    if rate >= IP_UNSTABLE_WARN:
        add("ip_unstable", "warn", f"24 小时内出口 IP 换了 {rate} 次，变化频繁",
            "IP 频繁变化可能表示代理节点不稳定，或运营商动态分配 IP；对于使用代理的场景，这是服务端的常见风控信号。")
    elif rate >= IP_UNSTABLE_INFO:
        add("ip_unstable", "info", f"24 小时内出口 IP 换了 {rate} 次",
            "IP 有变化但不算频繁，注意观察。")
    seg = segment_risk(reg.get("ip"), data)
    if seg:
        prefix = reg["ip"].rsplit(".", 1)[0] + ".0/24"
        add("ip_segment", "warn", f"当前 IP 所在网段（{prefix}）有 {seg['count']} 个出事时用过的 IP",
            "同一个 /24 网段内有账号出过事，说明这个网段可能被标记过。建议换一个不同网段的出口。"
            f"相关 IP：{'、'.join(seg['ips'][:5])}" + (f" 等 {seg['count']} 个" if seg["count"] > 5 else ""))
    abuse = reg.get("abuse_score")
    if isinstance(abuse, int) and abuse >= 50:
        reports = reg.get("abuse_reports") or 0
        usage = reg.get("abuse_usage") or ""
        add("ip_abuse", "warn", f"出口 IP 在 AbuseIPDB 的滥用指数为 {abuse}/100（{reports} 条举报" + (f"，类型：{usage}" if usage else "") + "）",
            "这个 IP 被多人举报过滥用行为（垃圾邮件、扫描、攻击等），服务端的风控系统很可能也能查到。"
            "建议换一个信誉更好的出口。")
    elif isinstance(abuse, int) and abuse >= 25:
        add("ip_abuse", "info", f"出口 IP 在 AbuseIPDB 有少量举报（滥用指数 {abuse}/100，{reg.get('abuse_reports') or 0} 条）",
            "有一些举报但不算严重，暂不扣分，注意观察。")
    env = reg.get("env") if isinstance(reg.get("env"), dict) else None  # 旧版缓存没有这一段，就当作不知道
    for d in (env or {}).get("dns") or []:
        if d.get("country") and loc and d["country"] != loc:
            text = f"系统 DNS 配置 {d['ip']}（{d.get('name') or '公共 DNS'}，{region_label(d['country'])}）与出口地区 {region_label(loc)} 不一致（仅配置）"
            add("dns_resolver", "info", text,
                "TUN / 代理可能接管 DNS；这里只读取系统配置，未测实际解析出口，不能据此判断 DNS 泄漏或所在地，不扣分。"
                "解析是否成功请看 DNS 实测项；需要排查旧的手动配置时，可在系统网络设置中恢复自动获取。")
            break
    hosts = [h for h in (env or {}).get("hosts") or [] if isinstance(h, dict) and h.get("host")]
    if hosts:  # hosts 文件把 Claude 的域名指到了别处：流量（带着登录凭据）被送去那个地址
        more = f"（另有 {len(hosts) - 1} 条）" if len(hosts) > 1 else ""
        if all(is_loopback(h.get("ip")) for h in hosts):  # 全都指到本机：多半是自己装的本机中转、调试工具，按轻的算
            out.append({"kind": "hosts", "level": "info", "advice": HOSTS_LOCAL_ADVICE,
                        "text": f"hosts 文件把 {hosts[0]['host']} 指到了本机（{hosts[0].get('ip')}）{more}" + env_old})
        else:
            out.append({"kind": "hosts", "level": "warn", "text": f"hosts 文件把 {hosts[0]['host']} 指到了 {hosts[0].get('ip')}{more}" + env_old,
                        "advice": HOSTS_ADVICE})
    wifi = (env or {}).get("wifi")
    if isinstance(wifi, dict) and wifi.get("security") in ("open", "wep"):  # 连着的 Wi-Fi 没加密，或者是 WEP
        name = f"“{wifi['ssid']}”" if wifi.get("ssid") else ""
        text = (f"连着的 Wi-Fi{name}没有加密（开放网络）" if wifi["security"] == "open"
                else f"连着的 Wi-Fi{name}用的是 WEP 加密：早就被破解了，和没加密差不多")
        out.append({"kind": "wifi", "level": "warn", "text": text + env_old, "advice": WIFI_ADVICE})
    ph = reg.get("plain_http")
    if isinstance(ph, dict) and ph.get("ok") is False:  # 明文网页被中途改动了
        add("http_tamper", "warn", f"这张网在改动没加密的网页：{ph.get('got') or '拿到的不是原样'}", HTTP_TAMPER_ADVICE)
    creds_mode = (env or {}).get("creds_mode")
    if creds_mode:  # 登录凭据文件别的用户也读得到
        out.append({"kind": "creds_perm", "level": "warn",
                    "text": f"Claude Code 的登录凭据文件权限是 0{creds_mode}，这台电脑上的其他用户也读得到" + env_old,
                    "advice": CREDS_PERM_ADVICE.format(path=short_path(claude_credentials_file()))})
    hist = [h for h in (env or {}).get("history_keys") or [] if isinstance(h, dict) and h.get("count")]
    if hist:  # 命令历史里留着密钥：只说在哪、几处，不显示内容
        kinds = sorted({k for h in hist for k in h.get("kinds") or []})
        where = "、".join(f"{h.get('path')}（{h['count']} 处）" for h in hist[:3]) + (f"等 {len(hist)} 个文件" if len(hist) > 3 else "")
        what = f"（{'、'.join(kinds)}）" if kinds else ""
        out.append({"kind": "history_key", "level": "warn", "text": f"命令历史里留着 Claude 的密钥{what}：{where}" + env_old,
                    "advice": HISTORY_KEY_ADVICE})
    if (env or {}).get("perm_bypass"):
        out.append({"kind": "perm_bypass", "level": "warn",
                    "text": f"Claude Code 设成了不问就执行：{env['perm_bypass']} 里 permissions.defaultMode 是 bypassPermissions" + env_old,
                    "advice": PERM_BYPASS_ADVICE})
    lan = (env or {}).get("lan") if isinstance((env or {}).get("lan"), dict) else {}
    if lan.get("panel"):  # 面板地址里带着令牌、走的是 HTTP：Wi-Fi 没加密时同一网络的人能截到
        open_wifi = isinstance(wifi, dict) and wifi.get("security") in ("open", "wep")
        out.append({"kind": "panel_lan", "level": "warn" if open_wifi else "info",
                    "text": f"cam 面板（{lan['panel']} 端口）开着局域网访问" + ("，连着的 Wi-Fi 又没加密" if open_wifi else "") + env_old,
                    "advice": PANEL_LAN_ADVICE})
    if lan.get("proxy"):
        out.append({"kind": "proxy_lan", "level": "info",
                    "text": f"本机代理 {'、'.join(lan['proxy'])} 对局域网开放：同一个网络里的人能借它上网" + env_old, "advice": PROXY_LAN_ADVICE})
    if (env or {}).get("config_mode"):
        out.append({"kind": "config_perm", "level": "info",
                    "text": f"{short_path(claude_json_file())} 的权限是 0{env['config_mode']}，这台电脑上的其他用户也读得到" + env_old,
                    "advice": CONFIG_PERM_ADVICE.format(path=short_path(claude_json_file()))})
    ar = (env or {}).get("auto_run")
    if isinstance(ar, dict) and (ar.get("hooks_n") or ar.get("mcp_n") or ar.get("mcp_local")):
        parts = []
        for n, names, what in ((ar.get("hooks_n"), ar.get("hooks"), "个钩子"), (ar.get("mcp_n"), ar.get("mcp"), "个 MCP 服务器")):
            if n:
                names = names or []
                parts.append(f"{n} {what}（{'、'.join(names)}{' 等' if n > len(names) else ''}）")
        if ar.get("mcp_local"):
            parts.append(f"另有 {ar['mcp_local']} 个只在某个项目里用的 MCP 服务器")
        out.append({"kind": "auto_run", "level": "info", "text": "Claude Code 会自动运行的：" + "；".join(parts) + env_old,
                    "advice": AUTO_RUN_ADVICE})
    if (env or {}).get("remote"):
        out.append({"kind": "remote_app", "level": "info", "text": f"正在运行远程控制软件：{'、'.join(env['remote'])}" + env_old,
                    "advice": REMOTE_APP_ADVICE})
    if listen_text(env):
        out.append({"kind": "local_ports", "level": "info", "advice": LOCAL_PORTS_ADVICE, "text": listen_text(env) + env_old})
    cs = (env or {}).get("cc_settings")
    if isinstance(cs, dict) and isinstance(cs.get("n"), int) and not isinstance(cs["n"], bool) and cs["n"] > 0:
        # 本机的 Claude Code 设置（第三方中转、API Key、多装的 claude）：只列出来，算“说明”，不扣分——是你自己设的就没事，
        # 一直在的设置也不该盖过别的提醒。lines：前几条各是什么（界面上一条一行），写不下的只说个数；完整清单在“一键清理”里
        n, relay = cs["n"], cs.get("relay") if isinstance(cs.get("relay"), int) and not isinstance(cs.get("relay"), bool) else 0
        texts = [t for t in cs.get("texts") or [] if isinstance(t, str) and t]
        out.append({"kind": "cc_settings", "level": "info",
                    "text": f"本机的 Claude Code 设置里有 {n} 项要留意" + (f"，其中 {relay} 项是第三方中转这类" if relay > 0 else "") + env_old,
                    "lines": texts + ([f"另有 {n - len(texts)} 项" if texts else f"共 {n} 项"] if n > len(texts) else []),
                    "advice": CC_SETTINGS_ADVICE})
    out.extend(security2_items(env, env_old))
    if reg.get("warp"):
        add("warp", "info", "出口经过 Cloudflare WARP / Zero Trust",
            "上面的出口地区是 WARP 的出口，不是本机网络的真实出口；Anthropic 按使用者所在地判断。")
    skew = reg.get("skew")
    if isinstance(skew, (int, float)) and abs(skew) > CLOCK_SKEW_WARN:
        add("clock", "warn", f"本机时钟与服务器相差 {int(skew):+d} 秒",
            "时钟偏差大会让登录续期和 HTTPS 校验失败，也是常见的风控信号。打开系统的自动校时。")
    sp = data.get("status_page") or {}
    sp_age = _age_secs(sp.get("checked_at") or reg.get("checked_at"))  # 旧版没单独记时间，和出口是同一次查的
    risk = status_risk(sp) if sp_age is not None and sp_age <= REGION_FRESH_SECS else None  # 一小时前的故障现在多半已经恢复，不再提
    if risk:
        add("status", risk[0], risk[1], STATUS_ADVICE, cached=False)
        out[-1]["notice"] = True  # 关注项：只提醒，不扣分
    tz = (env["tz"], env.get("tz_cc") or []) if loc and env and env.get("tz") else None
    if tz and loc and tz[1] and loc not in tz[1]:
        zone, home = tz[0], tz[1][0]
        text = f"系统时区 {zone} 指向 {region_label(home)}，与出口地区 {region_label(loc)} 不一致"
        if region_status(home) == "unsupported":
            add("timezone", "warn", text,
                "出口在支持地区，但本机设置显示人可能在不支持地区。Anthropic 按使用者实际所在地判断，不按出口 IP；"
                "人确实在不支持地区的话，风险与出口无关。")
        else:
            add("timezone", "info", text, "出差或经过代理都会这样；人所在地在支持名单内就没问题。"
                "想让它和所在地一致：在系统设置的“日期与时间”里按所在城市选时区。")
    lc = (env["locale"], env.get("locale_cc")) if loc and env and env.get("locale") else None
    if lc and loc and lc[1] and lc[1] != loc:
        name, home = lc
        text = f"系统语言 / 区域 {name} 指向 {region_label(home)}，与出口地区 {region_label(loc)} 不一致"
        # 语言设置只代表语言习惯（新加坡、美国很多人也用 zh_CN），不代表所在地：只做参考，扣 2 分
        add("locale", "info", text, LOCALE_ADVICE)
    act = (data.get("active") or {}).get("claude_code")
    acc = next((a for a in data.get("accounts") or [] if a["id"] == act), None)
    if acc:
        locs = account_recent_regions(acc, now)["locs"]
        if len(locs) > 1:
            add("account_regions", "warn",
                f"当前账号“{acc['label']}”{ACCOUNT_REGION_DAYS} 天内从 {len(locs)} 个地区使用过：{'、'.join(region_label(l) for l in locs)}",
                "同一账号短时间在多个地区使用（出差、VPN、多人共用）是常见的风控触发点，可能被要求重新验证或限制使用。"
                "不是你自己用的话，" + ACTIVE_SESSIONS_TIP, cached=False)
    n = sum(1 for a in data.get("accounts") or [] if a.get("kind") == "claude_code")
    if n >= 2:  # 只提醒、不扣分，几个号都一样：管多个号就是 cam 的用途，条款也没有按数量划线
        add("accounts", "info", f"本机保存了 {n} 个 Claude Code 账号",
            "按 Anthropic 消费者条款，账号和登录信息不能给别人用或分享；一个人自己用多个号条款没有明确禁止。", cached=False)
    if old and not fail:  # 没连上那一条已经说了结果是多久前的、怎么重新检测
        add("env_stale", "info", f"环境检测结果是 {fmt_ago(reg['checked_at'])}的，出口、代理、时区这些可能已经变了",
            ENV_STALE_ADVICE, cached=False)
    return out


# 环境风险评分：满分 100，按 (kind, level) 扣分；没列出的 warn 扣 10、bad 扣 30。只是把提醒汇总成一个数，不拦任何操作。
# 官方状态页的公告（status）不扣分：那是 Anthropic 那边的事，不是这台电脑环境的风险，只当关注项列出来。
RISK_WEIGHTS = {
    ("region", "warn"): 60, ("region_unknown", "warn"): 30, ("tls", "bad"): 0, ("account_regions", "warn"): 20, ("region_change", "warn"): 15, ("isp", "warn"): 10,
    ("region_mismatch", "warn"): 15, ("timezone", "warn"): 25, ("timezone", "info"): 5,
    ("locale", "info"): 2, ("clock", "warn"): 10, ("warp", "info"): 0, ("vpn", "info"): 5, ("proxy", "info"): 0,
    ("status", "bad"): 0, ("status", "warn"): 0, ("api", "bad"): 40, ("api", "warn"): 5, ("web", "bad"): 10,
    ("web", "warn"): 5, ("dns", "bad"): 20, ("accounts", "info"): 0, ("device", "info"): 0, ("scope", "info"): 0,
    ("tor_exit", "warn"): 40, ("proxy_ip", "warn"): 15, ("ipv6_mismatch", "warn"): 15,
    ("dns_resolver", "info"): 0, ("ip_origin", "info"): 5, ("dns_servers", "info"): 0,
    ("auth", "bad"): 20, ("auth", "warn"): 5, ("proxy_down", "bad"): 0, ("tls_intercept", "warn"): 0,
    ("hosts", "warn"): 20, ("hosts", "info"): 10, ("creds_perm", "warn"): 15, ("http_tamper", "warn"): 10, ("wifi", "warn"): 5,
    ("domain_region", "bad"): 60, ("domain_region", "warn"): 15, ("history_key", "warn"): 5, ("perm_bypass", "warn"): 5,
    ("panel_lan", "warn"): 5, ("panel_lan", "info"): 0, ("proxy_lan", "info"): 0, ("config_perm", "info"): 0,
    ("auto_run", "info"): 0, ("remote_app", "info"): 0, ("local_ports", "info"): 5,
    ("udp_exit", "warn"): 15, ("udp_exit", "ok"): 0, ("udp_exit", "info"): 0,
    ("dns_leak", "warn"): 20, ("dns_leak", "ok"): 0, ("dns_leak", "info"): 0,
    ("ip_abuse", "warn"): 20, ("ip_abuse", "info"): 0,
    ("ip_unstable", "warn"): 15, ("ip_unstable", "info"): 0,
    ("ip_segment", "warn"): 15, ("ip_segment", "info"): 0,
    ("rtt_mismatch", "warn"): 15, ("rtt_mismatch", "info"): 0,
    ("conn_quality", "warn"): 10, ("conn_quality", "info"): 0,
    ("proxy_header", "warn"): 5, ("proxy_header", "info"): 0,
    ("asn_proxy", "warn"): 5, ("asn_proxy", "info"): 0,
    ("mtu_low", "info"): 0, ("ttl_hops", "info"): 0,
    ("port_scan", "warn"): 10, ("port_scan", "ok"): 0, ("port_scan", "info"): 0,
    ("tls_version", "warn"): 10, ("tls_version", "info"): 0, ("tls_version", "ok"): 0,
    ("doh_leak", "warn"): 15, ("doh_leak", "ok"): 0, ("doh_leak", "info"): 0,
    ("usage_time", "info"): 0, ("sessions_many", "warn"): 10, ("sessions_many", "info"): 0,
    ("vpn_process", "info"): 0, ("virtual_nic", "info"): 0, ("keyboard", "info"): 0,
    ("cc_settings", "info"): 0,
    # 安全项第二批：六项都只提醒、不扣分（靠目录名、文件内容的样子认，认不准；有的提醒了也没法一下子消掉）
    ("store_exposed", "warn"): 0, ("store_exposed", "info"): 0, ("transcript_key", "warn"): 0, ("old_backups", "info"): 0,
    ("root_ca", "info"): 0, ("mcp_risk", "info"): 0, ("claude_binary", "warn"): 0,
}
# 扣分规则写给人看的说法（面板评分卡里的“扣分规则”、cam risk --rules）：每条对应 RISK_WEIGHTS 里扣分的一项，分数从那里取，
# 所以界面上列的和实际扣的不会对不上。和 Rust 版 RISK_RULES / RISK_NOTICES 一致（tests/shared/risk_rules.json）
RISK_RULES = (
    ("region", "warn", "出口地区不在 Anthropic 支持名单"),
    ("domain_region", "bad", "Claude Code 用的 API 或续登录的地址看到的出口不在支持名单（claude.ai 看到的在）"),
    ("tor_exit", "warn", "出口 IP 是 Tor 出口节点"),
    ("api", "bad", "api.anthropic.com 连不上，或者拒绝访问"),
    ("region_unknown", "warn", "出口地区查不到（连不上 claude.ai 和 Cloudflare）"),
    ("proxy_ip", "warn", "出口 IP 被数据库标记为代理 / VPN 出口"),
    ("timezone", "warn", "系统时区指向不支持的地区，出口却在支持地区"),
    ("isp", "warn", "出口 IP 是机房 / 云服务器"),
    ("account_regions", "warn", "当前账号 7 天内在多个地区用过"),
    ("auth", "bad", "续登录的地址都连不上"),
    ("dns", "bad", "Claude 的域名解析不了，也确实连不上"),
    ("hosts", "warn", "hosts 文件把 Claude / Anthropic 的域名指到了别处"),
    ("creds_perm", "warn", "Claude Code 的登录凭据文件别的用户也读得到"),
    ("dns_leak", "warn", "DNS 出口与 HTTP 出口不一致，DNS 查询可能绕过了代理"),
    ("ip_abuse", "warn", "出口 IP 在 AbuseIPDB 的滥用指数较高（被多人举报过）"),
    ("udp_exit", "warn", "UDP 出口（STUN）与 HTTP 出口不一致，UDP 流量可能绕过了代理"),
    ("ipv6_mismatch", "warn", "IPv4 和 IPv6 的出口不在同一个地区"),
    ("ip_unstable", "warn", "24 小时内出口 IP 变化频繁"),
    ("ip_segment", "warn", "当前 IP 所在 /24 网段有账号出过事"),
    ("port_scan", "warn", "出口 IP 上有常见代理端口开着，这个 IP 在运行代理服务"),
    ("rtt_mismatch", "warn", "Cloudflare 节点和出口 IP 不在同一大洲，延迟高，流量经过了远程代理"),
    ("region_mismatch", "warn", "两个接口看到的出口地区不一致"),
    ("region_change", "warn", "24 小时内出口换到了不支持的地区"),
    ("domain_region", "warn", "Anthropic 几处地址（claude.ai、API、续登录）看到的出口地区不一样"),
    ("clock", "warn", "本机时钟和服务器相差 2 分钟以上"),
    ("wifi", "warn", "连着的 Wi-Fi 没有加密（开放网络，包括要在网页里登录的），或者用的是 WEP"),
    ("history_key", "warn", "命令历史里留着 Claude 的密钥（sk-ant- 开头的，或者直接写进环境变量的）"),
    ("perm_bypass", "warn", "Claude Code 设成了不问就执行（bypassPermissions）"),
    ("panel_lan", "warn", "cam 面板开着局域网访问，连着的 Wi-Fi 又没加密"),
    ("hosts", "info", "hosts 文件把 Claude / Anthropic 的域名指到了本机（127.0.0.1，本机的中转 / 调试工具）"),
    ("http_tamper", "warn", "这张网在改动没加密的网页（公共 Wi-Fi 的登录页，或者有人往里塞东西）"),
    ("conn_quality", "warn", "到 Cloudflare 延迟过高，连接质量差"),
    ("proxy_header", "warn", "HTTP 响应里有代理头（Via、X-Forwarded-For 等），经过了透明代理"),
    ("asn_proxy", "warn", "出口 IP 的 ASN 属于已知的代理 / VPN 托管商"),
    ("tls_version", "warn", "TLS 版本低于 1.2，可能被中间设备降级"),
    ("doh_leak", "warn", "DNS-over-HTTPS 出口与 HTTP 出口不一致，DoH 查询绕过了代理"),
    ("sessions_many", "warn", "同时运行的 Claude Code 会话数量异常多"),
    ("vpn", "info", "默认路由走 VPN / 隧道"),
    ("local_ports", "info", "本机开着代理软件的端口（7890 这类默认端口，或者开端口的进程是代理软件）"),
    ("web", "bad", "claude.ai 连不上，或者拒绝访问"),
    ("proxy", "info", "设了代理（环境变量或系统代理）"),
    ("warp", "info", "出口经过 Cloudflare WARP / Zero Trust"),
    ("timezone", "info", "系统时区和出口地区不一致（两边都在支持地区）"),
    ("locale", "info", "系统语言 / 区域和出口地区不一致"),
    ("ip_origin", "info", "出口 IP 的注册地和定位不一致（广播 IP）"),
    ("auth", "warn", "续登录的地址有的连不上"),
    ("web", "warn", "claude.ai 返回人机验证页，或者少见的状态"),
    ("api", "warn", "api.anthropic.com 返回少见的状态"),
)
# 只提醒、不扣分的（关注项和说明）：不是这台电脑环境的风险
RISK_NOTICES = (
    "Anthropic 官方状态页的公告",
    "官方限流（429）、服务过载（529）、服务端错误（5xx）",
    "当前登录已过期（账号的事，运行一次 claude 会自动续上）",
    "出口在支持地区之间变化、系统配的 DNS 和出口地区不一致",
    "本机解析不了域名但实际连得上（请求走代理）、域名解析成内网 / 保留地址（被本机的软件接管）",
    "STUN / DNS 探测没有回应（UDP 被防火墙拦截或 OpenDNS 连不上）、AbuseIPDB 没配 key 或连不上、MTU / TTL / 延迟分析参考值、代理端口扫描没发现开放端口、TLS 1.3 正常",
    "HTTPS 被公司网关或安全软件解密、本机设的代理没开（连不上的那几项已经扣了）",
    "cam 面板开着局域网访问（Wi-Fi 有加密时）、本机代理对局域网开放、~/.claude.json 别的用户也读得到",
    "会自动运行命令的钩子和 MCP 服务器、正在运行的远程控制软件（只列出来，看看有没有不是你装的）",
    "出口地区当前是凌晨（使用时间段参考）、键盘布局、检测到的 VPN 进程和虚拟网卡（只列出来，不扣分）",
    "本机保存了几个 Claude Code 账号（几个都不扣分；账号不能给别人用）",
    "本机的 Claude Code 设置：第三方中转、API Key 这类和多装的 claude（只列出来，清不清由你定）",
    "保存的登录在不在网盘同步目录或 git 仓库里、对话记录里像密钥的内容、放了很久的备份、自己加的根证书、MCP 和钩子里要留意的地方、claude 程序的校验和与 PATH（只列出来，不扣分）",
)


# 每种检查怎么测的（评分卡每一行展开看）：(管哪几种提醒, 名字, 判断的依据, 什么时候测, 怎么测)。
# 依据：official 对着 Anthropic 自己公布的东西（支持名单、状态页）；measured 本机实测到的事实；
#       judgement 经验判断（Anthropic 没有公开说过这一条算不算，是 cam 觉得值得留意）。
# 什么时候：exit 跟着出口检测（region.checked_at）；env 环境检测时读本机（region.env_at）；live 每次现算；service 点“重新检测”时才测。
# 写的是代码里真实的测法，改了测法这里一起改；没写到的检查界面上就没有“怎么测的”。
# 和 Rust 版 RISK_METHODS 一致（tests/shared/risk_rules.json 的 methods）
RISK_METHODS = (
    (("region", "region_unknown"), "出口地区", "official", "exit",
     "请求 claude.ai/cdn-cgi/trace，读回答里的 loc（Cloudflare 看到的出口国家）；2 秒没回应再问 www.cloudflare.com 的同一个地址。拿这个国家代码对 Anthropic 公布的支持国家 / 地区名单（anthropic.com/supported-countries；cam 里带的名单是 2026-10 对着官方页面核对的）。"),
    (("domain_region",), "各域名看到的出口", "judgement", "exit",
     "用同样的办法分别问 api.anthropic.com、platform.claude.com 和 mcp-proxy.anthropic.com（Claude Code 调接口、续登录、连接器用的域名），看它们看到的出口国家和上面是不是同一个。不一样就提醒；其中有落在支持名单之外的，扣得和“不支持的地区”一样多。"),
    (("region_mismatch",), "两个来源的国家对不上", "judgement", "exit",
     "出口国家（Cloudflare 的 loc）和 IP 资料库给这个 IP 标的国家不一样时提醒。IP 资料库本身会有出入。"),
    (("ipv6_mismatch",), "IPv4 / IPv6 出口", "judgement", "exit",
     "分别请求 1.1.1.1 和 Cloudflare 的 IPv6 地址（2606:4700:4700::1111）的 /cdn-cgi/trace，两边都问到、国家不一样时提醒。关掉外部 IP 查询时不测。"),
    (("warp",), "WARP", "measured", "exit",
     "同一份 trace 回答里 warp 或 gateway 字段是开着的。只说明，不扣分。"),
    (("isp", "proxy_ip", "tor_exit"), "IP 类型", "judgement", "exit",
     "向第三方 IP 资料库问“我现在的出口是什么”：依次问 ipapi.is、ipinfo.io、Cloudflare，第一个答上来的算数；关掉外部 IP 查询时不问。机房、代理 / VPN、Tor 的标记是 ipapi.is 给的，而且要配了它的 key 才带（设置里选 ip-api 时由 ip-api.com 给机房、代理标记），cam 自己没有名单。没有标记时，运营商名字里有 Amazon、Alibaba、VPS 这类词按机房算。出口 IP 没变时一天内不重复问。这类标记会有错。"),
    (("ip_origin", "ip_origin_unknown"), "IP 注册地", "judgement", "exit",
     "这个 IP 登记在哪个国家：用 ipapi.is 给的 ASN 国家，它没给时查 rdap.org 的登记记录。和出口国家不一样时提醒；查不到只说明，不扣分。"),
    (("proxy", "proxy_down"), "代理设置", "measured", "env",
     "读 cam 自己进程里的 HTTPS_PROXY / ALL_PROXY / HTTP_PROXY 环境变量，加系统的代理设置（macOS scutil --proxy，Windows 注册表里的 Internet Settings，Linux gsettings）。设了只说明，不扣分。“代理连不上”是点“重新检测”时对设的代理端口试连一次。"),
    (("vpn",), "默认路由", "judgement", "env",
     "看系统默认路由走哪块网卡（Linux ip route，macOS route -n get default，Windows Get-NetRoute）：网卡名是 utun、tun、wg、tailscale 这类隧道名时提醒。只看默认路由，按规则分流的代理这里看不出来。"),
    (("timezone",), "系统时区", "judgement", "env",
     "读系统时区（TZ 环境变量、/etc/localtime 指向哪个，Windows 用 tzutil），按系统自带的时区表查它属于哪些国家，出口国家不在里面就提醒。时区所属的国家在支持名单之外时扣得更多。"),
    (("locale",), "系统语言 / 地区", "judgement", "env",
     "读系统的地区设置（macOS AppleLocale，Windows Get-Culture，Linux 的 LC_ALL / LANG），取里面的国家代码（zh_CN 取 CN），和出口国家不一样时提醒。"),
    (("clock",), "系统时钟", "judgement", "exit",
     "trace 回答里带着 Cloudflare 的时间，和本机时间差 2 分钟以上提醒。差值里含这次请求路上花的时间。"),
    (("dns",), "域名解析", "measured", "service",
     "用系统的解析器解析 api.anthropic.com 和 claude.ai（最多等 5 秒）：解析不出来、网页也连不上算问题；解析到内网 / 保留地址只说明，不扣分。"),
    (("dns_servers", "dns_resolver"), "DNS 服务器", "judgement", "env",
     "读系统配置的 DNS 服务器（Linux /etc/resolv.conf 和 resolvectl，macOS scutil --dns，Windows Get-DnsClientServerAddress），只读配置，不发探测。服务器在 cam 自带的常见公共 DNS 表里、那一家所在的国家和出口不一样时提醒，不扣分。"),
    (("hosts",), "hosts 文件", "measured", "env",
     "读 /etc/hosts（Windows 是 System32\\drivers\\etc\\hosts），里面有 anthropic.com、claude.ai、claude.com、claudeusercontent.com 或它们的子域名就提醒，不管指到哪个地址。全都指到本机（127.x、::1）的按轻的算，扣 10 分；有指到别的地址的扣 20 分。"),
    (("wifi",), "Wi-Fi 加密", "measured", "env",
     "问系统现在连着的 Wi-Fi 是什么加密（Linux nmcli，macOS system_profiler，Windows netsh wlan）：不要密码的开放网络和 WEP 提醒。有线、读不出来时不显示。"),
    (("http_tamper",), "没加密的网页有没有被改", "measured", "env",
     "不走代理，直接请求一个没加密的测试地址 http://cp.cloudflare.com/generate_204，正常回的是空白的 204；回了别的就算中途被改动。关掉外部 IP 查询时不测。"),
    (("region_change",), "出口变化", "judgement", "exit",
     "每次查到出口国家都和上一次记下的比，变了就记下时间，之后 24 小时内提醒。现在的出口在支持名单内只提醒不扣分，不在名单内才扣分。"),
    (("creds_perm", "config_perm"), "凭据 / 配置文件的权限", "measured", "env",
     "看 Claude Code 的凭据文件（.credentials.json）和 ~/.claude.json 的文件权限：这台电脑上别的用户也读得到时提醒。只看不改；Windows 不看，macOS 上登录存在钥匙串里时没有凭据文件。"),
    (("history_key",), "命令历史里的密钥", "measured", "env",
     "读 bash、zsh、fish、PowerShell 的命令历史文件（每个只看最后 4 MB），数有几行长得像 Anthropic 的密钥（sk-ant- 开头），或者把 Key 直接写进了 ANTHROPIC_API_KEY、ANTHROPIC_AUTH_TOKEN、CLAUDE_CODE_OAUTH_TOKEN（中转的 Key 靠这个认；$变量 这类引用不算）。只记文件名和行数，不保存密钥。要清掉：点这一条下面的“清掉这几条命令”，或者运行 cam history --clean。"),
    (("perm_bypass",), "不问就执行", "measured", "env",
     "看 Claude Code 的用户设置（settings.json、settings.local.json）和系统统一设置里 permissions.defaultMode 是不是 bypassPermissions。项目里的设置和启动参数不看。"),
    (("panel_lan", "proxy_lan"), "对局域网开着的端口", "measured", "env",
     "先找候选：桌面版设置里开了局域网访问的面板端口、带 --lan 的 cam serve、设在本机（127.0.0.1）的代理端口；再从本机的局域网地址去连，连得上就算对局域网开着。防火墙拦不拦这里看不出来。"),
    (("auto_run",), "钩子和 MCP", "measured", "env",
     "数 Claude Code 设置里 command 类型的钩子（cam 自己装的不算）和 ~/.claude.json 里的 MCP 服务器。只列出来让你知道哪些会自动运行，不扣分。"),
    (("remote_app",), "远程控制软件", "measured", "env",
     "看进程列表里有没有 ToDesk、向日葵、TeamViewer、AnyDesk、RustDesk 这类远程控制软件在运行。只说明，不扣分。"),
    (("local_ports",), "本机开着的代理端口", "measured", "env",
     "问系统现在有哪些端口在听、各是哪个程序开的（macOS 用 lsof，Linux 用 ss，Windows 用 netstat；UDP 的只看进程名是代理软件的），按进程名（Clash、mihomo、V2Ray、Xray、sing-box、Surge 这类）和代理软件默认的端口（7890、10808、6152 这类）认出代理软件；别的用户的进程看不到，所以再从 127.0.0.1 把默认端口连一遍，不发数据。有就扣 5 分。"),
    (("store_exposed",), "保存的登录放在哪", "measured", "env",
     "看 cam 的账号库目录和 Claude Code 的凭据文件（macOS 上登录在钥匙串里，没有这个文件就不看）的真实路径：路径里有 Dropbox、OneDrive、iCloud 云盘、坚果云这类网盘目录的名字，就算在同步目录里，只认常见的几家。再往上找有没有 .git，有就问 git 它是不是已经被记录、有没有被忽略。"),
    (("old_backups",), "放了很久的备份", "measured", "env",
     "看 cam 备份目录里不会自动清理的那些（移除账号、退出登录、清理设置时留下的），按文件夹的修改时间算放了几天，30 天以上的算进来。切换前的现场备份只留最近 30 份、自己会清，不算。"),
    (("root_ca",), "自己加的根证书", "measured", "env",
     "Linux 看本机添加证书的目录（/usr/local/share/ca-certificates 等三处）；macOS 问 security dump-trust-settings（当前用户的和管理员加的）；Windows 看当前用户的“受信任的根证书颁发机构”里、本机证书库里没有的。另外算上 NODE_EXTRA_CA_CERTS 指的证书文件。只列名字，认不出是谁装的、是好是坏。"),
    (("mcp_risk",), "MCP 和钩子的风险", "measured", "env",
     "读 ~/.claude.json 里的 MCP 服务器（所有项目都能用的和各项目自己的）和用过的项目目录里的 .mcp.json：地址是 http:// 开头、又不是本机的，算没加密；命令是 npx、bunx、pnpx、uvx，包名后面没写死版本的，算每次拉最新版。钩子看用户设置和系统统一设置里 command 类型的（cam 自己装的不算）：脚本文件所有人可写，或者它所在的目录所有人可写（/tmp 那种不算）就提醒，Windows 不看。"),
    (("transcript_key",), "对话记录里的密钥", "measured", "env",
     "读 Claude Code 配置目录 projects 里的对话记录（.jsonl），数有几条消息里有长得像 Claude 密钥的内容（sk-ant- 开头；后半截翻来覆去就几个字符的占位写法不算）。只记个数，不保存密钥。读过的不重读，每次检测最多新读 3 秒，记录多的话头几次检测会写“还没扫完”。"),
    (("claude_binary",), "claude 程序本身", "official", "env",
     "官方安装器装的那份：算它的 SHA256，和 Anthropic 公布的这个版本的校验和比（downloads.claude.ai 上 <版本>/manifest.json 里各平台的，对上任何一个就算对）。清单走 HTTPS 取，没有另外验它的签名；npm、Homebrew 装的不查。另外看 PATH 里排在 claude 前面的目录是不是所有人可写、有没有“当前目录”，Windows 不看这两样。"),
    (("cc_settings",), "Claude Code 的登录相关设置", "measured", "env",
     "和 cam env fix 用的是同一套检查：Claude Code 设置、shell 配置、系统环境变量里指向第三方中转或带 API Key 的设置，claude-code-router，PATH 里多装的 claude。只有脚本版的后台查，不扣分。"),
    (("account_regions",), "当前账号用过的地区", "judgement", "live",
     "每次查到出口国家，就记在当时登录着的那个 Claude Code 账号名下；当前账号最近 7 天记到过不止一个国家时提醒。只看 cam 自己记的，不问 Anthropic。"),
    (("accounts",), "账号数量", "measured", "live",
     "数这里保存了几个 Claude Code 账号，2 个以上时说明一句，不扣分。"),
    (("api",), "API", "measured", "service",
     "请求 api.anthropic.com：有当前登录就用它查一次账号资料，没有就不带登录请求用量接口，看回的状态码。连不上、403 或回答里提到地区限制算问题；429、5xx 是 Anthropic 那边的状况，只提醒不扣分。"),
    (("web",), "claude.ai 网页", "measured", "service",
     "不带登录请求 claude.ai/api/organizations，看能不能连上、是不是被 Cloudflare 的人机验证挡住、回答里有没有提到地区限制。"),
    (("auth",), "登录 / 续期地址", "measured", "service",
     "不带任何凭据请求两个续登录的地址（platform.claude.com 和 console.anthropic.com 的 /v1/oauth/token），只看连不连得上、有没有被拦，不会真的去续登录。"),
    (("tls", "tls_intercept"), "HTTPS 证书", "measured", "service",
     "看连 Claude 服务时拿到的 HTTPS 证书是谁签发的：不是公共证书机构签的，说明网络里有设备在解密 HTTPS（公司安全网关、杀毒软件、抓包工具）。证书校验失败也在这里报。"),
    (("status",), "官方状态页", "official", "env",
     "读 Anthropic 的状态页（status.claude.com），只看 Claude Code、API、claude.ai、Console 这几个组件和还没解决的事件。这是 Anthropic 那边的状况，只提醒不扣分。"),
    (("env_stale", "env_failed"), "检测时间", "measured", "live",
     "上面这些结果超过一小时没更新、或者最近一次检测没连上时在这里说明，不扣分。"),
)


def risk_rules():
    """给人看的扣分规则：{"rules": [{"points", "text"}]（扣得多的在前，同分按表里的顺序）, "notices": [只提醒不扣分的],
    "methods": [{"kinds", "name", "basis", "when", "how"}]（每种检查怎么测的，RISK_METHODS）}。"""
    rules = [{"points": RISK_WEIGHTS[(k, level)], "text": text} for k, level, text in RISK_RULES if RISK_WEIGHTS[(k, level)] > 0]
    return {"rules": sorted(rules, key=lambda r: -r["points"]), "notices": list(RISK_NOTICES),
            "methods": [{"kinds": list(k), "name": n, "basis": b, "when": w, "how": h} for k, n, b, w, h in RISK_METHODS]}


# 服务检测发现的这些问题记进 data["service_status"]，界面顶部的环境卡也列出来（一小时内，或者后台检测证明已经好了为止）
SERVICE_STATUS_KINDS = ("api", "web", "dns", "tls", "auth", "proxy_down", "tls_intercept")
RISK_GRADES = (  # (最低分, 档位, 说明)
    (90, "low", "风险低，可以使用"),
    (70, "medium", "有风险，建议先处理提醒项再使用"),
    (0, "high", "风险高，不建议在当前环境使用；是否继续由你决定"),
)
RISK_SCORE_ADVICE = "评分只汇总本机能看到的信号，满分也不代表一定合规；低于 90 时逐条看提醒和建议。"


RISK_LOG_KEEP = 30   # 环境评分的变化最多记几次
RISK_LOG_SHOWN = 8   # 界面上列最近几次


def risk_points(item):
    """这一条从环境评分里扣几分（不扣是 0）。带 notice 的是关注项：Anthropic 那边的状况（官方状态页的公告、限流、过载、
    服务端错误），不是这台电脑环境的风险，照样标出来但不扣分。规则和 Rust 版 health::risk_points 一致（tests/shared/risk_log.json）。"""
    if item.get("kind") == "summary" or item.get("notice"):
        return 0
    level = item.get("level")
    return RISK_WEIGHTS.get((item.get("kind"), level), {"warn": 10, "bad": 30}.get(level, 0))


def risk_score(items):
    """把风险项汇总成 {score, grade, label, advice}。只用于提示。"""
    score = max(0, 100 - sum(risk_points(it) for it in items))
    grade, label = next((g, l) for floor, g, l in RISK_GRADES if score >= floor)
    return {"score": score, "grade": grade, "label": label, "advice": RISK_SCORE_ADVICE}


def strip_ago(text):
    """去掉文字里的“（3 分钟前）”“（刚刚）”这类相对时间：记进分数变化里的说明过几天再看，这些就不对了。"""
    return re.sub(r"（(?:刚刚|\d+ (?:分钟|小时|天)前)）", "", text or "")


def risk_snapshot(data):
    """现在的环境评分和扣分的是哪几条：{"score", "grade", "exit": {"loc", "ip", "org"}, "items": [{"kind", "level", "text", "points"}]}。
    还没检测过返回 None。exit 是当时的出口；文字不带“多久前检测的”这类相对时间（strip_ago）。"""
    reg = data.get("region") or {}
    if not reg.get("checked_at"):
        return None
    items = risk_items(data, note_age=False)
    sc = risk_score(items)
    return {"score": sc["score"], "grade": sc["grade"], "exit": {k: reg.get(k) for k in ("loc", "ip", "org")},
            "items": [{"kind": i.get("kind"), "level": i.get("level"), "text": strip_ago(i.get("text")), "points": risk_points(i)}
                      for i in items if risk_points(i) > 0]}


def exit_note(prev, cur):
    """两次之间出口换没换，写成一句（没换、或者有一边没记是空字符串）：分数变了多半是因为出口换了，一起说出来才看得懂。
    规则和 Rust 版 health::exit_note 一致（tests/shared/risk_log.json）。"""
    prev, cur = prev or {}, cur or {}
    org = f"（{cur['org']}）" if cur.get("org") and cur.get("org") != prev.get("org") else ""
    if prev.get("loc") and cur.get("loc") and prev["loc"] != cur["loc"]:
        return f"出口从 {region_label(prev['loc'])} 换到了 {region_label(cur['loc'])}{org}"
    if prev.get("ip") and cur.get("ip") and prev["ip"] != cur["ip"]:
        return f"出口 IP 换了：{prev['ip']} → {cur['ip']}{org}"
    return ""


def risk_same(a, b):
    """两次的评分算不算一样：分数一样，扣分的也是同样的几条（按 kind + level 比，文字里的毫秒数、时间不算）。"""
    key = lambda s: (s.get("score"), sorted((str(i.get("kind")), str(i.get("level"))) for i in s.get("items") or []))  # noqa: E731
    return key(a) == key(b)


def note_risk_in(data, at=None):
    """环境评分变了（分数变了，或者扣分的换了几条）就在 data["risk_log"] 最前面记一笔 {at, score, grade, exit, items}，最多留
    RISK_LOG_KEEP 笔；第一笔是开始记的时候。记了返回 True，没变（或者还没检测过）返回 False。
    规则和 Rust 版 health::note_risk_in 一致（tests/shared/risk_log.json）。"""
    snap = risk_snapshot(data)
    log = data.get("risk_log") if isinstance(data.get("risk_log"), list) else []
    if not snap or (log and risk_same(log[0], snap)):
        return False
    data["risk_log"] = ([dict(snap, at=at or now_iso())] + log)[:RISK_LOG_KEEP]
    return True


def note_risk(store):
    """环境检测、服务检测每次做完都调一次：评分变了就记一笔（note_risk_in），没变什么都不写。只记录，不干预任何操作。
    分数变了弹一条系统通知（risk_notify）；第一笔是开始记录，不算变化，不弹。"""
    if not note_risk_in(store.load()):  # 先不加锁看一眼，绝大多数时候没变
        return
    change = None
    with store.lock():
        data = store.load()
        prev = (data.get("risk_log") or [None])[0]
        if note_risk_in(data):
            store.save(data)
            change = (prev, data["risk_log"][0])
    if change and change[0]:  # 通知放在锁外面：弹通知要起一个进程，最多等几秒
        risk_notify(*change)


def risk_notify(prev, cur):
    """分数变了弹一条系统通知：分数降了说明有新问题，升了说明问题解除了。异常时给出建议。"""
    if not cur:
        return
    score = cur.get("score", 100)
    grade = cur.get("grade", "low")
    prev_score = prev.get("score", 100) if prev else 100
    added = risk_diff(prev or {}, cur)[0]
    if score < prev_score:
        top = added[0]["text"] if added else ""
        body = f"环境评分 {prev_score} → {score}" + (f"\n{top}" if top else "")
        if grade == "high":
            body += "\n⚠ 建议现在处理：cam doctor 查看详情"
        elif grade == "medium":
            body += "\nℹ 注意观察，cam doctor 查看详情"
        notify("cam · 环境评分下降", body)
    elif score > prev_score:
        notify("cam · 环境评分恢复", f"环境评分 {prev_score} → {score}")


def risk_diff(old, new):
    """new 比 old 多出来的扣分项、没有了的扣分项：(多出来的, 没有了的)。同一种（kind + level）有几条就按条数比。"""
    def extra(a, b):  # a 里有、b 里没有的
        left = {}
        for i in b.get("items") or []:
            k = (i.get("kind"), i.get("level"))
            left[k] = left.get(k, 0) + 1
        out = []
        for i in a.get("items") or []:
            k = (i.get("kind"), i.get("level"))
            if left.get(k, 0) > 0:
                left[k] -= 1
            else:
                out.append({"kind": i.get("kind"), "text": i.get("text") or "", "points": int(i.get("points") or 0)})
        return out
    return extra(new, old), extra(old, new)


def risk_log_view(data, limit=RISK_LOG_SHOWN):
    """界面上的“分数变化”：{"since": 从什么时候开始记的, "changes": [{"at", "score", "grade", "prev", "added", "removed", "exit_note"}]}，
    新的在前，最多 limit 次。prev 是变之前的分数；added / removed 是和变之前比多出来、没有了的扣分项 [{"kind", "text", "points"}]；
    exit_note 是这两次之间出口换了的那一句（没换是空的）。
    现在的分数和最后记的那一笔不一样（后台还没来得及记）时，最前面补一条 at 为 None 的。还没记过：since 是 None。"""
    log = [e for e in (data.get("risk_log") if isinstance(data.get("risk_log"), list) else []) if isinstance(e, dict)]
    if not log:
        return {"since": None, "changes": []}
    snap = risk_snapshot(data)
    seq = ([dict(snap, at=None)] if snap and not risk_same(log[0], snap) else []) + log
    changes = []
    for new, old in zip(seq, seq[1:]):
        added, removed = risk_diff(old, new)
        changes.append({"at": new.get("at"), "score": new.get("score"), "grade": new.get("grade"), "prev": old.get("score"),
                        "added": added, "removed": removed, "exit_note": exit_note(old.get("exit"), new.get("exit"))})
    return {"since": log[-1].get("at"), "changes": changes[:limit]}


def risk_change_line(c):
    """一次分数变化写成一行（命令行、诊断报告用）：95 → 80：多了 出口地区变化…（−15）；没有了 …（+5）。"""
    parts = ([f"多了 {i['text']}（−{i['points']}）" for i in c["added"]]
             + [f"没有了 {i['text']}（+{i['points']}）" for i in c["removed"]])
    if c.get("exit_note"):
        parts.append(c["exit_note"])
    head = f"{c['prev']} → {c['score']}" if c["prev"] != c["score"] else f"还是 {c['score']}，扣分的换了"
    return head + ("：" + "；".join(parts) if parts else "")


def region_denied(msg):
    low = (msg or "").lower()
    return any(k in low for k in ("region", "country", "not available", "unsupported", "not allowed", "地区"))


def proxy_endpoints(entries):
    """[(来源, 设置值)] → [(来源, 主机, 端口)]：本机设的代理要连的地址，服务检测拿来看它在不在运行。最多 4 个，同一个地址只留一次；
    PAC 和没写端口的不看。来源是环境变量名或“系统设置”；设置值是环境变量的值（http://user:pass@127.0.0.1:7890），
    或 system_proxy() 的一项（“HTTPS 127.0.0.1:7890”“系统代理 http=127.0.0.1:7890;https=127.0.0.1:7890”，前面的说明去掉）。
    规则和 Rust 版 health::proxy_endpoints 一致（tests/shared/service.json）。"""
    out, seen = [], set()
    for src, v in entries:
        v = str(v or "").strip()
        if src == "系统设置":
            if v.upper().startswith("PAC"):
                continue
            v = v.rsplit(" ", 1)[-1]
        for part in v.split(";"):
            part = part.strip()
            if "=" in part.split("://", 1)[0]:  # Windows 的 http=…;https=…
                part = part.split("=", 1)[1]
            part = part.split("://", 1)[-1]
            part = part[part.rfind("@") + 1:].split("/", 1)[0]  # 账号密码、路径都不要
            if part.startswith("["):
                host, _, rest = part[1:].partition("]")
                port = rest[1:] if rest.startswith(":") else ""
            else:
                host, _, port = part.rpartition(":")
            if not host or not port.isdigit() or not 0 < int(port) < 65536:
                continue
            if (host.lower(), int(port)) not in seen:
                seen.add((host.lower(), int(port)))
                out.append((src, host, int(port)))
    return out[:4]


def port_open(host, port, timeout):
    """连一下 host:port（只建 TCP 连接，马上断开，不发数据）：连上了返回 ""，没连上返回原因。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return ""
    except socket.timeout:
        return f"超过 {timeout} 秒没有回应"
    except ConnectionRefusedError:
        return "连接被拒绝"
    except OSError as e:
        return str(e.strerror or e)


def proxy_down_item(src, host, port, why):
    """本机设的代理连不上的那一条；host / port 记着，后台检测时再连一下，连上了就清掉。规则和 Rust 版一致。"""
    return {"kind": "proxy_down", "level": "bad", "text": f"代理 {host}:{port}（{src}）连不上：{why}",
            "advice": PROXY_DOWN_ADVICE, "host": host, "port": port}


def auth_item(results):
    """续登录的地址（TOKEN_URLS：Claude Code 和 cam 续登录都用）连不连得上，汇总成一条 {kind: auth}。
    results：[(域名, HTTP 状态, 返回的文字, 毫秒)]，状态 0 是没连上。这里不带登录、用的是 GET，回什么状态都算连得上（正常是 405）；
    回人机验证页、因为地区拒绝的算被拦住了。规则和 Rust 版 health::auth_item 一致（tests/shared/service.json）。"""
    good, bad = [], []
    for host, st, txt, ms in results:
        if st == 0:
            bad.append(f"{host} 连不上")
        elif st in (403, 503) and is_cloudflare(txt):
            bad.append(f"{host} 返回人机验证页")
        elif st == 403 and region_denied(txt):
            bad.append(f"{host} 拒绝访问（HTTP 403）")
        else:
            good.append(f"{host}（{ms} ms）")
    if not bad:
        return {"kind": "auth", "level": "ok", "text": "续登录的地址连得上：" + "、".join(good), "advice": ""}
    if good:
        return {"kind": "auth", "level": "warn", "text": f"续登录的地址有的连不上：{'、'.join(bad)}；{'、'.join(good)}连得上",
                "advice": AUTH_PARTIAL_ADVICE}
    return {"kind": "auth", "level": "bad", "text": "续登录的地址都连不上：" + "、".join(bad), "advice": AUTH_DOWN_ADVICE}


def der_issuer(der):
    """X.509 证书（DER）里颁发者的组织名和通用名 {"org", "cn"}（有哪个给哪个），解析不了返回 None。只读这两项，不做任何校验。
    和 Rust 版 health::der_issuer 一致（tests/shared/service.json）。"""
    def tlv(i):  # (标签, 内容开始, 内容结束)
        tag, n = der[i], der[i + 1]
        i += 2
        if n & 0x80:
            k = n & 0x7F
            if not 0 < k <= 4:
                raise ValueError("长度")
            n, i = int.from_bytes(der[i:i + k], "big"), i + k
        if i + n > len(der):
            raise ValueError("越界")
        return tag, i, i + n
    names = {b"\x55\x04\x0a": "org", b"\x55\x04\x03": "cn"}  # 2.5.4.10、2.5.4.3
    try:
        _, s, _ = tlv(0)  # Certificate
        _, s, _ = tlv(s)  # tbsCertificate
        tag, _, e = tlv(s)
        if tag == 0xA0:  # [0] 版本
            _, _, e = tlv(e)
        _, _, e = tlv(e)  # 签名算法（序列号在上一步跳过了）
        tag, j, end = tlv(e)  # 颁发者
        if tag != 0x30:
            return None
        out = {}
        while j < end:
            _, k, j = tlv(j)  # SET
            while k < j:
                _, a, k = tlv(k)  # 一项属性
                _, os_, oe = tlv(a)
                vt, vs, ve = tlv(oe)
                key = names.get(bytes(der[os_:oe]))
                if key and key not in out:
                    out[key] = bytes(der[vs:ve]).decode("utf-16-be" if vt == 0x1E else "utf-8", "replace")
        return out or None
    except (ValueError, IndexError):
        return None


def peer_issuer(host, port=443, timeout=TLS_PROBE_SECS):
    """host 现在拿到的 HTTPS 证书是谁签的：(颁发者 {"org", "cn"}, 本机 Python 认不认它)；连不上、走的是 SOCKS 代理看不了、
    证书解析不了时返回 None。和 urllib 一样走代理（环境变量或系统设置里的 http:// 代理，用 CONNECT 打通道，不在代理那头解密）。
    先按本机 Python 的证书校验着连；校验不过再不校验地连一次，只为看颁发者。只握手，不发任何请求。"""
    import http.client  # noqa: PLC0415  用到才加载，见文件开头 import 处的说明
    import ssl  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415
    proxy = urllib.request.getproxies().get("https")
    if proxy and urllib.request.proxy_bypass(host):
        proxy = None

    def cert(ctx):
        if proxy:
            u = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
            if u.scheme != "http" or not u.hostname:
                return None
            hdr = {}
            if u.username:
                cred = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}"
                hdr["Proxy-Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
            conn = http.client.HTTPSConnection(u.hostname, u.port or 80, timeout=timeout, context=ctx)
            conn.set_tunnel(host, port, headers=hdr)
        else:
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
        try:
            conn.connect()
            return conn.sock.getpeercert(binary_form=True)
        finally:
            conn.close()

    try:
        der, ok = cert(ssl_state()[0]), True
    except ssl.SSLCertVerificationError:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        try:
            der, ok = cert(ctx), False
        except (OSError, http.client.HTTPException, ValueError):
            return None
    except (OSError, http.client.HTTPException, ValueError):
        return None
    issuer = der_issuer(der) if der else None
    return (issuer, ok) if issuer else None


def tls_issuer_item(host, issuer, verified):
    """证书颁发者 → 一条结果。公共证书机构签的：正常；不是的话网络里有设备在解密 HTTPS（公司安全网关、杀毒软件、抓包工具）。
    verified：本机这一方认不认它（Python 版是 Python 的证书库，Rust 版是系统的证书库）。
    规则和 Rust 版 health::tls_issuer_item 一致（tests/shared/service.json）。"""
    name = issuer.get("org") or issuer.get("cn") or "?"
    low = " ".join(v for v in (issuer.get("org"), issuer.get("cn")) if v).lower()
    if any(w in low for w in PUBLIC_CA_WORDS):
        return {"kind": "tls_chain", "level": "ok", "text": f"HTTPS 证书：{host} 由 {name} 签发（公共证书机构，没有被中间设备解密）",
                "advice": ""}
    return {"kind": "tls_intercept", "level": "warn",
            "text": f"HTTPS 证书：{host} 由 {name} 签发，不是公共证书机构：网络里有设备在解密 HTTPS" + ("" if verified else "，本机不认它"),
            "advice": TLS_INTERCEPT_ADVICE}


def service_check(store=None, prog=None):
    """检测 Claude 相关服务和使用环境：DNS、出口地区、api.anthropic.com、claude.ai、续登录的地址、HTTPS 证书是谁签的、
    代理（设了的话它在不在运行）、VPN，再加上 risk_items 的各项（出口变化、时钟、官方状态页、时区、账号地区）。

    返回 [{"kind", "level", "text", "advice"}]，级别为 ok / bad / warn / info，第一项是总体结论。
    不打印任何密钥，不干预任何操作。传了 store 会顺便刷新界面常显的缓存。
    prog（CheckProgress）给了就把每一步做到哪了记进去（界面的进度卡）；结束时不替调用方 close。
    """
    out = []
    prog = prog or NO_PROGRESS

    def add(kind, level, text, advice="", notice=False):
        out.append({"kind": kind, "level": level, "text": text, "advice": advice})
        if notice:  # 关注项：Anthropic 那边的状况，标出来但不扣环境评分（risk_points）
            out[-1]["notice"] = True

    proxies = {k: os.environ[k] for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy")
               if os.environ.get(k)}
    api_host = urllib.parse.urlparse(API_BASE).hostname or API_BASE
    web_host = urllib.parse.urlparse(CLAUDE_WEB_BASE).hostname or CLAUDE_WEB_BASE
    hosts = list(dict.fromkeys((api_host, web_host)))
    # 有登录就用当前登录实测 api.anthropic.com；读登录可能要问钥匙串，留在主线程做
    creds = read_live_credentials()[0] if store is not None else None
    at = oauth_block(creds).get("accessToken") if creds else None

    def resolve(host):  # (地址, 出错原因, 用了多少毫秒)
        t0 = time.time()
        try:
            return resolve_host(host), None, int((time.time() - t0) * 1000)
        except OSError as e:
            return None, e, int((time.time() - t0) * 1000)

    def region():
        if store is None:
            return detect_region(cfg=ip_lookup_config(), prog=prog) or {}
        check_region(store, max_age=0, note=False, prog=prog)  # 顺便更新界面常显的缓存和账号的地区记录；评分的变化等下面全测完一起记
        return {}

    def probe_api():
        t0 = time.time()
        if at:
            st, body = http_json("GET", f"{API_BASE}/api/oauth/profile", headers=oauth_headers(at), timeout=SERVICE_PROBE_SECS)
        else:
            st, body = http_json("GET", f"{API_BASE}/api/oauth/usage", timeout=SERVICE_PROBE_SECS)
        return st, body, int((time.time() - t0) * 1000)

    def probe_web():
        t0 = time.time()
        code, body, raw = web_get("/api/organizations", "", timeout=SERVICE_PROBE_SECS)
        return code, body, raw, int((time.time() - t0) * 1000)

    def probe_url(url):
        t0 = time.time()
        st, txt = http_text(url, SERVICE_PROBE_SECS)
        return st, txt, int((time.time() - t0) * 1000)

    # 解析域名、出口地区、api.anthropic.com、claude.ai、续登录的地址、证书、本机代理这几件事同时做，各有各的时限：
    # 哪件卡住了都不拖着别的
    proxy_eps = proxy_endpoints([(k, os.environ[k]) for k in PROXY_ENV_KEYS if os.environ.get(k)]
                                + [("系统设置", p) for p in system_proxy()])
    auth_keys = [f"auth:{u}" for u in TOKEN_URLS]
    proxy_keys = [f"proxy:{h}:{p}" for _, h, p in proxy_eps]
    cfg = ip_lookup_config(store) if store is not None else ip_lookup_config()
    lookup_off = cfg["mode"] == "off"
    for k, label in service_steps(lookup_off, bool(proxy_eps)):
        prog.add(k, label, 10)

    def answered(v):  # 有回应（哪怕是 4xx / 5xx）就算这一步做完了，结果在下面的清单里说
        return bool(v[0])

    jobs = {f"dns:{h}": tracked(prog, "dns", lambda h=h: resolve(h), answered, "解析失败") for h in hosts}
    jobs.update(region=region, api=tracked(prog, "api", probe_api, answered, "没连上"),
                web=tracked(prog, "web", probe_web, answered, "没连上"))
    if API_BASE.startswith("https://"):
        jobs["tls"] = tracked(prog, "tls", lambda: peer_issuer(api_host), lambda v: v is not None, "没取到证书")
    else:
        prog.skip("tls", "不是 HTTPS 地址")
        jobs["tls"] = lambda: None
    jobs.update({k: tracked(prog, "auth", lambda u=u: probe_url(u), answered, "没连上") for k, u in zip(auth_keys, TOKEN_URLS)})
    jobs.update({k: tracked(prog, "proxy", lambda h=h, p=p: port_open(h, p, PROXY_PROBE_SECS), lambda v: v == "", "连不上")
                 for k, (_, h, p) in zip(proxy_keys, proxy_eps)})
    # 没走代理时再直连一下这两个地址的端口（只建 TCP 连接）：连不上的时候好说清楚卡在解析、TCP、TLS 还是等回应（stuck_stage）
    proxied = bool(proxies or proxy_eps)
    ports = {}
    for base in (API_BASE, CLAUDE_WEB_BASE):
        u = urllib.parse.urlparse(base)
        if u.hostname:
            ports.setdefault(u.hostname, u.port or (80 if u.scheme == "http" else 443))
    if cfg["mode"] != "off":
        jobs["stun"] = tracked(prog, "stun", stun_probe, bool, "没连上")
        jobs["dns_leak"] = tracked(prog, "dns_leak", dns_leak_probe, bool, "没连上")
        def _network_probes():
            return {"proxy_headers": proxy_header_check(), "mtu": mtu_probe(), "ttl": ttl_check(), "tls_fp": tls_client_info()}
        jobs["network"] = tracked(prog, "network", _network_probes, bool, "跳过")
    else:
        prog.skip("stun", "外部 IP 查询已关")
        prog.skip("dns_leak", "外部 IP 查询已关")
        prog.skip("network", "外部 IP 查询已关")
    if not proxied:
        jobs.update({f"tcp:{h}": (lambda h=h: port_open(h, ports[h], TCP_PROBE_SECS)) for h in hosts if h in ports})
    limits = dict.fromkeys((f"dns:{h}" for h in hosts), SERVICE_DNS_SECS)
    limits.update(api=SERVICE_PROBE_SECS + 1, web=SERVICE_PROBE_SECS + 1, tls=TLS_PROBE_SECS * 2 + 1)
    limits.update(dict.fromkeys(auth_keys, SERVICE_PROBE_SECS + 1))
    limits.update(dict.fromkeys(proxy_keys, PROXY_PROBE_SECS + 1))
    limits.update(dict.fromkeys((f"tcp:{h}" for h in hosts), TCP_PROBE_SECS + 1))
    if "stun" in jobs:
        limits.update(stun=STUN_TIMEOUT + 1, dns_leak=DNS_LEAK_TIMEOUT + 1, network=10)
    try:
        res = run_parallel(jobs, REGION_CHECK_BUDGET + 2, limits)
    finally:
        prog.expire([k for k, _ in SERVICE_STEPS if k != "score"])
    prog.start("score")
    dns_ok = {h: bool((res[f"dns:{h}"] or (None,))[0]) for h in hosts}

    def stage(host, tls_ok=None):  # 连不上 host 时接在后面的那一句
        why = res.get(f"tcp:{host}") if f"tcp:{host}" in jobs else None
        if f"tcp:{host}" in jobs and why is None:  # 到时限还没连上
            why = f"超过 {TCP_PROBE_SECS} 秒没有回应"
        text = stuck_stage(host, proxied, dns_ok.get(host, False), why, tls_ok)
        return f"；{text}" if text else ""
    dns_advice = "检查本机 DNS 或代理设置" + ("；设了代理的话通常由代理解析，可忽略" if proxies else "")
    # 本机解析不了、但这个域名实际连得上（请求走的是代理，域名由代理解析）：不是问题，只说明一下
    up = {api_host: bool((res["api"] or (0,))[0])}
    up[web_host] = up.get(web_host, False) or bool((res["web"] or (0,))[0])
    for host in hosts:
        ips, e, ms = res[f"dns:{host}"] or (None, None, None)
        if ips and not is_ip_literal(host) and any(addr_special(i) for i in ips):  # 解析成了内网 / 保留地址：解析被本机的软件接管了，说明一下
            add("dns", "info", f"DNS：{host} → {', '.join(ips[:3])}（{ms} ms）是内网 / 保留地址，解析被本机的代理或安全软件接管了", DNS_SPECIAL_ADVICE)
            continue
        if ips:
            add("dns", "ok", f"DNS：{host} → {', '.join(ips[:3])}（{ms} ms）")
            continue
        why = f"解析失败（{e}）" if e is not None else f"解析超过 {SERVICE_DNS_SECS} 秒没有回应"
        if up.get(host):
            add("dns", "info", f"DNS：{host} 本机{why}，但 {host} 连得上", DNS_VIA_PROXY_ADVICE)
        else:
            add("dns", "bad", f"DNS：{host} {why}", dns_advice)
    # 出口地区：claude.ai 在 Cloudflare 后面，/cdn-cgi/trace 会返回它看到的访问者信息
    data = {}
    if store is not None:
        data = store.load()
        r = data.get("region") or {}
    else:
        r = res["region"] or {}
    if r.get("loc"):
        status = region_status(r["loc"])
        kept = f"；这次没连上，这是{fmt_ago(r['checked_at'])}查到的" if r.get("failed_at") and r.get("checked_at") else ""
        add("region", "ok" if status == "supported" else "warn",
            f"{region_message(r['loc'], status)}（IP {r.get('ip')}" + (f"，{r['city']}" if r.get("city") else "")
            + f"，Cloudflare 节点 {r.get('colo')}，{r.get('ms')} ms{kept}）",
            REGION_ADVICE[status] + (UA_REGION_NOTE if r["loc"] == "UA" else ""))
        doms = [d for d in r.get("domains") or [] if isinstance(d, dict) and d.get("loc")]
        if doms and all(d["loc"] == r["loc"] for d in doms):  # 不一样的那条由 risk_items 给（domain_region）
            add("domain_region", "ok", f"{'、'.join(d['host'] for d in doms)} 看到的出口地区也是 {region_label(r['loc'])}",
                "Claude Code 的请求发往 api.anthropic.com，续登录走 platform.claude.com；这几处看到的地区和 claude.ai 一致。")
        fail = region_fail_item(r)
        if fail:  # 和顶部环境卡同一条，两边分数才一致
            out.append(fail)
    else:
        add("region_unknown", "warn", "出口地区：查不到（连不上 claude.ai 和 Cloudflare 的 trace 接口）", REGION_ADVICE["unknown"])
    ip_type = r.get("ip_type")
    src_note = f"（数据：{r['meta_source']}）" if r.get("meta_source") else ""
    if r.get("lookup_mode") == "off":
        add("isp", "info", "网络服务商 / IP 类型：外部 IP 查询已关闭",
            "出口地区照常检测；想看运营商、IP 类型、IPv6 和注册国，在设置里把“外部 IP 查询”改回自动（cam risk --ip-lookup auto）")
    elif r.get("org") and ip_type in ("residential", "mobile"):
        add("isp", "info", f"网络服务商：{r['org']}（{asn_label(r.get('asn'))}），IP 类型：{IP_TYPE_NAMES[ip_type]}{src_note}",
            "数据库判定为普通宽带或运营商网络，不是机房 / 代理出口" if ip_type == "residential" else "手机网络的出口 IP 会变，地区判定也可能跳动")
    elif r.get("org") and ip_type is None and not hosting_exit(r["org"]):
        add("isp", "info", f"网络服务商：{r['org']}（{asn_label(r.get('asn'))}），IP 类型：数据源没给标记{src_note}",
            "按运营商名看不像机房。想要数据库判定：到 ipapi.is 免费注册一个 key（每天 1000 次，可商用），cam risk --ipapi-key 填进去")
    elif not r.get("org"):
        add("isp", "info", "网络服务商：查不到（IP 信息接口都连不上）", "判断不了出口是不是机房 / 代理；不影响其它检查")
    if r.get("lookup_mode") == "off":
        pass
    elif r.get("reg_loc") and r.get("loc") and r["reg_loc"] == r["loc"]:
        add("ip_origin", "ok", f"IP 归属：注册在 {region_label(r['reg_loc'])}，与定位一致（原生 IP）")
    elif r.get("loc") and not r.get("reg_loc"):
        add("ip_origin_unknown", "info", "IP 归属：注册国查不到（RDAP 记录没写国家）", "美国 ARIN 的记录常常不写，不影响其它检查，不扣分")
    abuse = r.get("abuse_score")
    if isinstance(abuse, int):
        reports = r.get("abuse_reports") or 0
        usage = r.get("abuse_usage") or ""
        if abuse >= 50:
            pass  # risk_items 里会出 ip_abuse warn
        elif abuse >= 25:
            pass  # risk_items 里会出 ip_abuse info
        else:
            add("ip_abuse", "ok", f"IP 信誉：AbuseIPDB 滥用指数 {abuse}/100（{reports} 条举报），信誉良好")
    elif r.get("lookup_mode") != "off" and not cfg.get("abuseipdb_key"):
        add("ip_abuse", "info", "IP 信誉：没配 AbuseIPDB key，跳过",
            "免费注册 AbuseIPDB 账号，每天可查 1000 次。cam risk --abuseipdb-key KEY")
    if r.get("lookup_mode") == "off":
        pass
    elif r.get("v4_loc") and r.get("v6_loc") and r["v4_loc"] == r["v6_loc"]:
        add("ipv6", "ok", f"IPv6：可用，出口 {r.get('v6_ip')}，地区与 IPv4 一致")
    elif r.get("loc") and not r.get("v6_loc"):
        add("ipv6", "ok", "IPv6：不可用，只有 IPv4 出口", "不会出现 IPv6 漏出真实出口的问题")
    dns = (r.get("env") or {}).get("dns") or []
    if dns:
        parts = [f"{d['ip']}（{'局域网 / 本机' if d['private'] else d.get('name') or '公共 DNS'}{'，' + region_label(d['country']) if d.get('country') else ''}）" for d in dns]
        add("dns_servers", "info", "系统 DNS 配置：" + "；".join(parts),
            "这是系统配置中的解析器，不一定是请求实际使用的 DNS；TUN / 代理可能接管解析。未做 DNS 出口或泄漏探测，"
            "不能用解析器的登记地区推断所在地；解析是否成功请看 DNS 实测项。")
    # STUN / UDP 出口和 DNS 出口：与 HTTP 出口比对，不一致就是泄漏
    exit_ip = r.get("ip")
    stun_res = res.get("stun")
    dns_leak_res = res.get("dns_leak")
    if stun_res:
        if exit_ip and stun_res["ip"] != exit_ip:
            add("udp_exit", "warn",
                f"UDP 出口（STUN）{stun_res['ip']} 与 HTTP 出口 {exit_ip} 不一致，UDP 流量可能绕过了代理",
                "说明 UDP 没有走代理 / VPN 隧道，直接从本机网络出去了。如果用的是代理而不是全局 VPN，UDP 漏出本机真实 IP 是正常的；"
                "全局 VPN 下不一致则说明 VPN 没有接管 UDP，建议检查 VPN 的 UDP 转发或 Kill Switch 设置。")
        else:
            add("udp_exit", "ok", f"UDP 出口（STUN）{stun_res['ip']}（{stun_res['ms']} ms）"
                + (f"，与 HTTP 出口一致" if exit_ip else ""))
    elif "stun" in jobs:
        add("udp_exit", "info", "STUN 探测没有回应（UDP 可能被防火墙拦截），无法判断 UDP 出口",
            "公司网络或防火墙可能屏蔽了 UDP 外发；这不影响 Claude 的正常使用，但无法确认 UDP 出口是否泄漏。")
    if dns_leak_res:
        if exit_ip and dns_leak_res["ip"] != exit_ip:
            add("dns_leak", "warn",
                f"DNS 出口 {dns_leak_res['ip']} 与 HTTP 出口 {exit_ip} 不一致，DNS 查询可能绕过了代理",
                "DNS 查询没有走代理 / VPN 隧道：域名请求从本机真实网络发出，对方 DNS 服务器看到的是你的真实 IP。"
                "全局 VPN 应当接管 DNS；如果只是 HTTP 代理，DNS 走本机是预期行为。")
        else:
            add("dns_leak", "ok", f"DNS 出口 {dns_leak_res['ip']}（{dns_leak_res['ms']} ms）"
                + (f"，与 HTTP 出口一致" if exit_ip else ""))
    elif "dns_leak" in jobs:
        add("dns_leak", "info", "DNS 泄漏探测没有回应，无法判断 DNS 出口",
            "OpenDNS 的测试地址连不上（可能被防火墙拦截或网络限制），不影响正常使用。")
    # 网络指纹：RTT / colo 验证、代理头、MTU、TTL、连接质量、ASN 信誉
    net_probes = res.get("network") or {}
    # 1. RTT 延迟 + colo 验证：Cloudflare 节点和出口是不是在同一大洲
    colo = r.get("colo")
    trace_ms = r.get("ms")
    exit_loc = r.get("loc")
    if colo and exit_loc and colo in COLO_COUNTRIES:
        colo_cc = COLO_COUNTRIES[colo]
        colo_cont = REGION_CONTINENTS.get(colo_cc)
        loc_cont = REGION_CONTINENTS.get(exit_loc)
        if colo_cont and loc_cont and colo_cont != loc_cont:
            colo_name = region_label(colo_cc)
            if isinstance(trace_ms, (int, float)) and trace_ms > 150:
                add("rtt_mismatch", "warn",
                    f"延迟分析：到 Cloudflare {colo} 节点 {trace_ms} ms，节点在{colo_name}，出口 IP 在{region_label(exit_loc)}（不同大洲），流量经过了远程代理",
                    "Cloudflare 按真实连接位置选节点。节点和出口不在同一大洲，说明流量绕了远路，"
                    "延迟又高，几乎可以确定是通过远程代理连接。这个信号很难伪造。")
            else:
                add("rtt_mismatch", "info",
                    f"Cloudflare {colo} 节点在{colo_name}，出口 IP 在{region_label(exit_loc)}（不同大洲），但延迟只有 {trace_ms} ms",
                    "节点和出口不在同一大洲，但延迟很低，可能是正常的 anycast 路由或跨区 CDN。")
    elif colo and exit_loc and colo in COLO_COUNTRIES:
        pass  # 同一大洲：正常
    if isinstance(trace_ms, (int, float)):
        if trace_ms > 500:
            add("conn_quality", "warn",
                f"到 Cloudflare 延迟 {trace_ms} ms，连接质量差（正常应在 200 ms 以内）",
                "高延迟通常表示经过了多跳代理、网络拥塞或不稳定的隧道。如果不是临时的网络波动，"
                "建议检查代理链路或换一个延迟更低的节点。")
        elif trace_ms > 300:
            add("conn_quality", "info",
                f"到 Cloudflare 延迟 {trace_ms} ms，偏高（正常在 200 ms 以内）",
                "偏高的延迟可能是跨洲代理、网络拥塞或共享隧道带宽不足。临时波动可以忽略。")
    # 2. 代理头检测
    ph = net_probes.get("proxy_headers")
    if isinstance(ph, dict) and ph.get("detected"):
        hdr_text = "、".join(f"{k}: {v[:60]}" for k, v in list(ph["headers"].items())[:3])
        add("proxy_header", "warn",
            f"HTTP 响应里有代理头：{hdr_text}",
            "正常的 HTTPS 响应不应该有 Via、X-Forwarded-For 等头。这些头说明请求经过了透明代理或中间层，"
            "代理链路信息可能泄漏给服务端。")
    elif isinstance(ph, dict):
        add("proxy_header", "ok", "HTTP 响应里没有代理头")
    # 3. ASN 信誉
    asn = r.get("asn")
    if isinstance(asn, int) and asn in PROXY_PROVIDER_ASNS and ip_type not in ("residential", "mobile"):
        provider = PROXY_PROVIDER_ASNS[asn]
        add("asn_proxy", "warn",
            f"出口 IP 的 ASN（AS{asn}）属于已知的代理托管商 {provider}",
            "这个 ASN 以提供 VPN / 代理服务闻名，大部分流量是代理出口。"
            "服务端的 ASN 信誉库同样能识别。")
    # 4. MTU 探测
    mtu = net_probes.get("mtu")
    if isinstance(mtu, int):
        if mtu < 1500:
            add("mtu_low", "info",
                f"默认路由 MTU 为 {mtu}（标准以太网是 1500），可能经过了 VPN 隧道",
                "VPN / 隧道封装会增加包头，所以要降低 MTU 避免分片。MTU 在 1300-1420 之间是 VPN 的典型值。"
                "这只是辅助判断：某些运营商的 PPPoE 也会把 MTU 降到 1492。")
        else:
            add("mtu_low", "ok", f"默认路由 MTU 为 {mtu}（正常）")
    # 5. TTL 分析
    ttl_res = net_probes.get("ttl")
    if isinstance(ttl_res, dict) and ttl_res.get("ttl"):
        hops = ttl_res["hops"]
        if hops > 20:
            add("ttl_hops", "info",
                f"到 Cloudflare 经过了约 {hops} 跳（TTL={ttl_res['ttl']}），比一般网络多",
                "直连通常 10-15 跳，超过 20 跳说明经过了多层封装（VPN 套 VPN、多跳代理等）。")
        else:
            add("ttl_hops", "ok", f"TTL 分析：约 {hops} 跳到达 Cloudflare（TTL={ttl_res['ttl']}，正常）")
    # 6. 代理端口扫描：出口 IP 上有没有常见代理端口开着
    if exit_ip and cfg["mode"] != "off":
        port_scan = proxy_port_scan(exit_ip)
        if isinstance(port_scan, dict):
            if port_scan["open"]:
                ports_text = "、".join(f"{p['port']}（{p['name']}）" for p in port_scan["open"][:5])
                add("port_scan", "warn",
                    f"出口 IP {exit_ip} 上有代理端口开着：{ports_text}",
                    "出口 IP 自身在运行代理服务，几乎可以确定这是一个公开的代理 / VPN 出口节点。"
                    "服务端同样可以扫描这些端口来判断。")
            else:
                add("port_scan", "ok", f"出口 IP 上没有发现常见代理端口（扫了 {port_scan['scanned']} 个）")
    # 7. TLS 客户端指纹：握手用了什么版本、密码套件、ALPN 协议
    tls_fp = net_probes.get("tls_fp")
    if isinstance(tls_fp, dict):
        ver = tls_fp.get("version") or "unknown"
        cipher = tls_fp.get("cipher") or "unknown"
        bits = tls_fp.get("bits") or 0
        alpn = tls_fp.get("alpn") or "http/1.1"
        compression = tls_fp.get("compression") or "none"
        fp_detail = f"{ver}，{cipher}（{bits} 位），{alpn.upper()}" + (f"，压缩 {compression}" if compression != "none" else "")
        if "1.3" not in ver and "1.2" not in ver:
            add("tls_version", "warn",
                f"TLS 客户端指纹：{fp_detail}——低于 TLS 1.2，安全级别不足",
                "正常情况下 Python 和浏览器都会协商 TLS 1.3 或 1.2。版本更低说明中间设备（代理、防火墙、企业网关）降级了 TLS，"
                "这会改变客户端的 TLS 指纹，服务端能检测到。")
        elif "1.3" not in ver:
            add("tls_version", "info",
                f"TLS 客户端指纹：{fp_detail}——TLS 1.2，不是最新",
                "大多数现代客户端协商 TLS 1.3。用 1.2 可能是服务端不支持、代理降级了、或者 Python 版本较老。"
                "不影响安全性，但 TLS 指纹会和最新客户端不同。")
        else:
            add("tls_version", "ok", f"TLS 客户端指纹：{fp_detail}")
    # 8. DoH 泄漏探测：DNS-over-HTTPS 是否绕过了代理
    if exit_ip and cfg["mode"] != "off":
        doh_res = doh_leak_probe(exit_ip)
        if isinstance(doh_res, dict):
            if doh_res["leaked"]:
                add("doh_leak", "warn",
                    f"DNS-over-HTTPS 出口 {doh_res['ip']} 与 HTTP 出口 {exit_ip} 不一致，DoH 查询绕过了代理",
                    "Cloudflare DoH（cloudflare-dns.com）看到的出口和 HTTP 出口不同，说明 HTTPS 加密的 DNS 查询没有走代理隧道。"
                    "浏览器默认启用的 DoH 可能绕过 VPN / 代理的 DNS 劫持，泄漏真实出口。")
            else:
                add("doh_leak", "ok", f"DNS-over-HTTPS 出口 {doh_res['ip']}（{doh_res['ms']} ms），与 HTTP 出口一致")
        else:
            add("doh_leak", "info", "DNS-over-HTTPS 探测没有回应（Cloudflare DoH 连不上），跳过",
                "cloudflare-dns.com 连不上，可能是网络限制。不影响正常使用。")
    # 9. 使用时间分析：出口地区当前是几点
    if exit_loc:
        time_info = usage_time_check(exit_loc)
        if isinstance(time_info, dict) and time_info["late"]:
            add("usage_time", "info",
                f"出口地区（{region_label(exit_loc)}）当前是凌晨 {time_info['hour']}:00，不是通常的使用时间段",
                "凌晨 2-6 点使用不常见，不会直接扣分。但如果出口地区和实际所在地不一致，这可能说明时区对不上。")
    # 10. 会话数分析
    n_sessions = session_count(max_age=0)
    if n_sessions > 10:
        add("sessions_many", "warn",
            f"当前有 {n_sessions} 个 Claude Code 会话在运行，数量异常多",
            "同时运行大量会话会被视为自动化或滥用信号。Anthropic 可以看到同一账号的并发会话数。")
    elif n_sessions > 5:
        add("sessions_many", "info",
            f"当前有 {n_sessions} 个 Claude Code 会话在运行",
            "会话数较多。正常开发工作通常 2-4 个会话；数量太多可能引起注意。")
    # api.anthropic.com
    no_answer = f"超过 {SERVICE_PROBE_SECS} 秒没有回应"
    st, body, ms = res["api"] or (0, {"error": {"message": no_answer}}, None)
    msg = ((body or {}).get("error") or {}).get("message", "") if isinstance(body, dict) else ""
    region_hint = "通常是出口地区不在 Anthropic 支持范围。Anthropic 按使用者实际所在地判断；人在支持地区的话，查一下代理 / VPN 把出口带到了哪里"
    if st == 0:
        tls_ok = (res["tls"] is not None) if API_BASE.startswith("https://") else None
        add("api", "bad", f"{api_host}：连不上（{msg}）{stage(api_host, tls_ok)}", "检查网络或代理；公司网络可能屏蔽了这个域名")
    elif st == 403 or region_denied(msg):
        add("api", "bad", f"{api_host}：拒绝访问（HTTP {st}：{msg or '-'}）", region_hint)
    elif at and st == 200:
        add("api", "ok", f"{api_host}：服务正常，当前登录可用（{ms} ms）")
    elif at and st == 401:
        # 登录过期是账号的事（每 8 小时左右就会过期一次，运行 claude 时自己续上），不是环境的风险：只作说明，不扣分
        add("api", "info", f"{api_host}：服务可达，但当前登录已过期或无效（{ms} ms）", "运行一次 claude 会自动续登录，不影响切换账号；不扣环境评分")
    elif st == 401:
        add("api", "ok", f"{api_host}：服务可达（未登录，{ms} ms）")
    elif st == 429:
        add("api", "warn", f"{api_host}：官方在限流（HTTP 429，{ms} ms）", RATE_LIMIT_ADVICE, notice=True)
    elif st == 529:
        add("api", "warn", f"{api_host}：官方服务过载（HTTP 529，{ms} ms）", OVERLOAD_ADVICE, notice=True)
    elif st >= 500:
        add("api", "bad", f"{api_host}：服务端错误（HTTP {st}）", SERVER_ERROR_ADVICE, notice=True)
    else:
        add("api", "warn", f"{api_host}：HTTP {st}（{msg or '-'}，{ms} ms）", "少见的返回，稍后重试；持续出现请把这一行发给作者")
    if st:
        out[-1]["ms"] = ms  # 延迟，cam doctor 单列一行
    # claude.ai：不带登录，看可达性和有没有被网络管控拦截
    code, body, raw, ms = res["web"] or (0, None, no_answer, None)
    msg = ((body or {}).get("error") or {}).get("message", "") if isinstance(body, dict) else ""
    if code == 0:
        add("web", "bad", f"{web_host}：连不上（{raw}）{stage(web_host)}", "检查网络或代理")
    elif is_cloudflare(raw):
        add("web", "warn", f"{web_host}：返回人机验证页（{ms} ms）",
            "公司网络或代理触发了 Cloudflare 人机验证；只影响网页账号读取额度，不影响 Claude Code 切换")
    elif region_denied(msg):
        add("web", "bad", f"{web_host}：拒绝访问（HTTP {code}：{msg}）", region_hint)
    elif code in (200, 401, 403):
        add("web", "ok", f"{web_host}：可达（{ms} ms）")
    elif code == 429:
        add("web", "warn", f"{web_host}：官方在限流（HTTP 429，{ms} ms）", RATE_LIMIT_ADVICE, notice=True)
    elif code >= 500:
        add("web", "bad", f"{web_host}：服务端错误（HTTP {code}）", SERVER_ERROR_ADVICE, notice=True)
    else:
        add("web", "warn", f"{web_host}：HTTP {code}（{msg or (raw or '')[:80]}，{ms} ms）", "少见的返回，稍后重试")
    if code:
        out[-1]["ms"] = ms
    # 续登录的地址：Claude Code 和 cam 续登录都用，连不上的话登录到期后续不上
    out.append(auth_item([(urllib.parse.urlparse(u).hostname or u,) + (res[k] or (0, no_answer, None))
                          for k, u in zip(auth_keys, TOKEN_URLS)]))
    # 证书是谁签的：不是公共证书机构的话，网络里有设备在解密 HTTPS
    if res["tls"]:
        out.append(tls_issuer_item(api_host, *res["tls"]))
    # 代理：环境变量 + 系统设置（设了的话看它在不在运行）；VPN：默认路由
    env = r.get("env") if isinstance(r.get("env"), dict) and "proxy" in r.get("env", {}) else local_env()
    out.extend(proxy_vpn_items(env))
    # VPN / 代理客户端进程、虚拟网卡、键盘布局：只列出来
    out.extend(env_extra_items(env))
    up = []
    for k, (src, h, p) in zip(proxy_keys, proxy_eps):
        why = res[k] if res[k] is not None else f"超过 {PROXY_PROBE_SECS} 秒没有回应"
        if why:
            out.append(proxy_down_item(src, h, p, why))
        else:
            up.append(f"{h}:{p}")
    if up:
        add("proxy_up", "ok", "代理在运行：" + "、".join(up))
    out.extend(risk_items(data, include_region=False))
    intercepted = any(i["kind"] == "tls_intercept" for i in out)
    if any(is_cert_error(i["text"]) for i in out):
        add("tls", "bad", "HTTPS 证书校验失败（CERTIFICATE_VERIFY_FAILED），上面连不上的几项都是这个原因",
            "是上面说的 HTTPS 解密造成的。" + TLS_INTERCEPT_ADVICE if intercepted else CERT_ADVICE)
    elif ssl_state()[1]:
        add("tls", "info", f"证书：本机 Python 没带根证书，已自动改用 {ssl_state()[1]}", "证书照常校验；想用 Python 自己的证书可以运行一次 Install Certificates.command")
    add("device", "info", f"设备：{platform.system()} {platform.release()}，{platform.machine()}，Python {platform.python_version()}",
        "设备类型、系统、时区、语言这些设备环境信息 Anthropic 会收集；这里只是列出来，本工具不会改动或伪装任何设备标识。")
    add("scope", "info", "检测范围：本机能看到的信号（出口 IP、IP 类型、IPv4 / IPv6、注册国、运营商、代理 / VPN、WARP、DNS 配置、时钟、时区、系统语言、账号使用地区）",
        "按 Anthropic 官方说明，所在地是结合 IP 和其他信号综合判断的；账号侧本机看不到的信号不在检测范围内，"
        "所以“没有发现风险点”不等于一定合规，只表示本机能查到的都正常。")
    # 总体结论放最前面：评分 + 档位 + 最严重的一条。关注项（Anthropic 那边的状况）不扣分、不算本机这边的问题：
    # 本机这边有问题时说最严重的那条，那边也有状况就接在后面；本机这边没问题而那边有状况，写明“本机环境没问题，那边有状况”，级别是“注意”
    sc = risk_score(out)
    flagged = [i for i in out if i["level"] in ("bad", "warn")]
    mine, theirs = [i for i in flagged if not i.get("notice")], [i for i in flagged if i.get("notice")]
    worst = next((i for i in mine if i["level"] == "bad"), None) or (mine[0] if mine else None)
    notice = next((i for i in theirs if i["level"] == "bad"), None) or (theirs[0] if theirs else None)
    head = f"总体：{sc['score']}/100，{sc['label']}"
    if (worst and worst["level"] == "bad") or sc["grade"] == "high":
        level = "bad"
    elif worst or notice or sc["grade"] == "medium":
        level = "warn"
    else:
        level = "ok"
    failed = any(i["kind"] == "env_failed" for i in out)  # 出口这次没测到，别说成“在支持名单内”
    fine = "这次没测到出口地区，先按上一次查到的算，其它没有发现风险点" if failed else "出口地区在支持名单内，没有发现风险点"
    theirs_text = f"Anthropic 那边有状况（只提醒，不扣分）：{notice['text']}" if notice else ""
    if worst:
        text, advice = f"{head} —— {worst['text']}" + (f"；另外{theirs_text}" if notice else ""), worst["advice"]
    elif notice:
        text, advice = f"{head}；本机环境这边{fine}。{theirs_text}", notice["advice"]
    else:
        text, advice = f"{head}；Claude 服务{'连得上' if failed else '正常'}，{fine}", RISK_SCORE_ADVICE
    out.insert(0, {"kind": "summary", "level": level, "score": sc["score"], "grade": sc["grade"], "text": text, "advice": advice})
    if store is not None:  # 连接问题记下来，界面顶部的环境卡和这里的分数保持一致
        bad = [i for i in out if i["kind"] in SERVICE_STATUS_KINDS and i["level"] in ("warn", "bad")]
        with store.lock():
            d = store.load()
            if bad:
                d["service_status"] = {"checked_at": now_iso(), "items": bad}
            else:
                d.pop("service_status", None)
            store.save(d)
        note_risk(store)
    prog.finish("score")
    return out


# --------------------------------------------------------------------------- 全面体检（cam doctor）

STATUS_SUMMARY_URLS = [u for u in os.environ.get(
    "CAM_STATUS_SUMMARY_URLS",
    "https://status.claude.com/api/v2/summary.json,https://status.anthropic.com/api/v2/summary.json",
).split(",") if u]
# 官方原生安装器取版本号的地方（claude.ai/install.sh 里的 DOWNLOAD_BASE_URL），<渠道> 文件里就是版本号；空字符串表示不查
CLAUDE_RELEASES_URL = os.environ.get("CAM_CLAUDE_RELEASES_URL", "https://downloads.claude.ai/claude-code-releases")
# npm 装的 Claude Code 升级时查的是 npm 源：<源>/-/package/<包名>/dist-tags 里的 latest / stable（官方源和国内几个镜像都有这个地址）。
# 对着 Claude Code 2.1.340 的程序核过：npm 装的 claude update 运行 npm view <包名>@<渠道> version，原生的查官方安装器那个地址
CLAUDE_NPM_PACKAGE = "@anthropic-ai/claude-code"
NPM_REGISTRY = "https://registry.npmjs.org"
# 状态页里和这里有关的组件：Claude Code、API、claude.ai，再加上续登录用的 Console（platform.claude.com）。按词比，见 status_relevant
STATUS_COMPONENT_WORDS = ("claude code", "api", "claude.ai", "console", "api.anthropic.com", "platform.claude.com")
# 有关的组件出了这些状态就提醒：部分 / 严重故障是“要处理”，性能下降、维护中是“留意”
COMPONENT_LEVEL = {"partial_outage": "bad", "major_outage": "bad", "degraded_performance": "warn", "under_maintenance": "warn"}
INCIDENT_STATUS = {"investigating": "调查中", "identified": "已找到原因", "monitoring": "已修复，观察中",
                   "scheduled": "已安排", "in_progress": "进行中", "verifying": "验证中"}
COMPONENT_STATUS = {"degraded_performance": "性能下降", "partial_outage": "部分故障", "major_outage": "严重故障",
                    "under_maintenance": "维护中"}
BOT_CLIS = (("claude-discord", "discord"), ("claude-feishu", "feishu"), ("claude-dingtalk", "dingtalk"))  # claude-channels 装在 ~/.local/bin
BOT_NAMES = {"discord": "Discord", "feishu": "飞书", "dingtalk": "钉钉"}
BOT_DOCTOR_TIMEOUT = 60
USAGE_STALE_SECS = 1800  # 有后台在跑时，用量多久没更新算“没在刷新”
MENUBAR_STATE = ".menubar-state.json"  # 菜单栏插件每轮跑完存的状态（extras/swiftbar/cam_menu.py，Windows 托盘也用它）
MENU_TOOL = "托盘小工具" if IS_WIN else "菜单栏插件"  # macOS 的菜单栏插件和 Windows 的托盘小工具跑的是同一份后台任务
SERVE_STATE = ".serve-state.json"  # cam serve 后台每分钟记一次心跳
BG_LOG = ".background.log"  # 后台进程（菜单栏插件、托盘、cam serve）没料到的出错和自己被重新拉起，见 bg_log
BG_LOG_MAX = 64 * 1024  # 超过就只留后一半


def _bg_scrub(text):
    """写进日志前去掉像密钥的东西：面板令牌（?t=…、Bearer …）、sk-ant- 开头的。出错信息本来不带这些，这里是兜底。"""
    text = re.sub(r"sk-ant-[A-Za-z0-9_\-]+", "sk-ant-…", text)
    text = re.sub(r"([?&]t=)[A-Za-z0-9_\-]+", r"\1…", text)
    return re.sub(r"(Bearer\s+)\S+", r"\1…", text)


def bg_log(store, who, text, level="error"):
    """后台进程记一笔：没料到的出错（level="error"）、发现另一个进程没了重新起了一个（level="info"）。

    这些进程是菜单栏插件、托盘在后台起的，输出没人看；掉线了靠这个文件事后查原因，cam doctor 会提最近的出错。
    只追加一行（多行的错误折成一行），超过 BG_LOG_MAX 只留后一半；不含密钥。写不进去就算了，不能因为记日志再出错。
    """
    root = getattr(store, "root", store)
    path = os.path.join(root, BG_LOG)
    line = f"{now_iso()} {level} [{who}] {_bg_scrub(' | '.join(l.strip() for l in str(text).strip().splitlines() if l.strip()))}\n"
    try:
        if os.path.getsize(path) > BG_LOG_MAX:
            with open(path, "rb") as f:
                f.seek(-BG_LOG_MAX // 2, os.SEEK_END)
                keep = f.read().split(b"\n", 1)[-1]
            with open(path, "wb") as f:
                f.write(keep)
    except OSError:
        pass
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def bg_log_recent(store, secs=3 * 86400, level="error"):
    """最近 secs 秒里记的 level 级别的条目：[(时间, 谁, 内容)]，旧的在前。"""
    try:
        with open(os.path.join(store.root, BG_LOG), encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    now = dt.datetime.now(dt.timezone.utc)
    out = []
    for l in lines:
        m = re.match(r"(\S+) (\w+) \[([^\]]*)\] (.*)", l)
        t = parse_iso(m.group(1)) if m else None
        if t and m.group(2) == level and (now - t).total_seconds() <= secs:
            out.append((t, m.group(3), m.group(4)))
    return out


def exc_brief(limit=6):
    """当前正在处理的异常：类型、信息，加最后几层调用的位置（文件名:行号 函数），给 bg_log 用。"""
    import traceback  # noqa: PLC0415
    et, ev, tb = sys.exc_info()
    where = " < ".join(f"{os.path.basename(fr.filename)}:{fr.lineno} {fr.name}"
                       for fr in reversed(traceback.extract_tb(tb)[-limit:]))
    return f"{et.__name__ if et else '?'}: {ev}" + (f"（{where}）" if where else "")
SESSION_INFO_ENV = ("TMUX", "FEISHU_SESSION", "DINGTALK_SESSION", "DISCORD_STATE_DIR", "CLAUDE_CONFIG_DIR")
LOGIN_TEXT = {"machine": "本机登录，切号会跟着换", "own_token": "用自己的号（CLAUDE_CODE_OAUTH_TOKEN），切号不影响",
              "api_key": "用 API Key（环境变量），不走订阅登录，切号不影响",
              "api_key_maybe": "环境变量里有 API Key，看不出这个会话用没用它（在会话里运行 /status 能看到）",
              "config_dir": "用单独的配置目录（CLAUDE_CONFIG_DIR），切号不影响",
              "unknown": "读不到它的环境变量，看不出用的哪个登录"}
PLAN_NAME = {"pro": "Pro", "max": "Max", "team": "Team", "enterprise": "Enterprise", "free": "Free", "api": "API"}
KIND_LONG = {"claude_code": "Claude Code", "claude_web": "网页版", "claude_desktop": "桌面版", "api": "API"}
HEALTH_TO_CHECK = {"error": "bad", "warn": "warn", "info": "info", "ok": "ok"}
CHECK_MARKS = {"ok": ("✓", "g"), "warn": ("!", "y"), "bad": ("✗", "r"), "info": ("·", "d")}


def ck(level, text, advice="", **extra):
    """体检的一条结果。level：ok ✓ / warn ! / bad ✗ / info ·；advice 是出了问题时的“→ 怎么办”。"""
    return {"level": level, "text": text, "advice": advice or "", **extra}


def fmt_span(secs):
    """一段时长：“2 天 3 小时”“3 小时 12 分”“12 分钟”。"""
    m = max(0, int(secs)) // 60
    h, m = divmod(m, 60)
    d, h = divmod(h, 24)
    if d:
        return f"{d} 天 {h} 小时" if h else f"{d} 天"
    if h:
        return f"{h} 小时 {m} 分" if m else f"{h} 小时"
    return f"{m} 分钟" if m else "不到 1 分钟"


def _version_key(v):
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", v or "")
    return tuple(int(x) for x in m.groups()) if m else None


def kept_install(found):
    """PATH 里几份 claude 留哪一份（install_findings 的规则）：官方原生的 > 官方 npm / Homebrew 的 > 实际运行的那份。没装是 None。"""
    if not found:
        return None
    return (next((f for f in found if f[2] == "原生"), None)
            or next((f for f in found if f[2] in ("npm", "npm（本地）", "Homebrew")), found[0]))


def npm_registry():
    """npm 用的源（npm view 查的就是它）：环境变量 npm_config_registry，其次 ~/.npmrc 里的 registry=，都没有就是官方的。
    只认 http(s) 地址；.npmrc 里别的行（可能有令牌）不看。测试用 CAM_NPM_REGISTRY（空字符串 = 不查）。"""
    t = os.environ.get("CAM_NPM_REGISTRY")
    if t is not None:
        return t.rstrip("/")
    v = os.environ.get("npm_config_registry") or os.environ.get("NPM_CONFIG_REGISTRY") or ""
    if not v:
        m = re.search(r"(?m)^[ \t]*registry[ \t]*=[ \t]*[\"']?([^\s\"']+)", read_text_file(os.path.join(home(), ".npmrc"))[0] or "")
        v = m.group(1) if m else ""
    return v.rstrip("/") if re.match(r"https?://[^\s/]+", v) else NPM_REGISTRY


def update_source(inst):
    """这份 claude（claude_installs 里的一项）升级时跟的是哪里的版本号：(来源, 渠道)。
    npm 装的：来源 "npm"，claude update 对它运行的是 npm view @anthropic-ai/claude-code@<渠道> version，查的是 npm 源，
    和官方安装器的不是一个数（npm 的 latest 常常晚几个版本）。Homebrew 的：claude-code 这个包跟 stable，claude-code@latest 跟 latest，
    版本号和官方安装器同一个渠道的一样。别的（原生的、看不出来的、没装）：来源 "官方安装器"。
    渠道除了 Homebrew 都按 settings.json 的 autoUpdatesChannel（默认 latest）。"""
    kind, real = (inst[2], inst[1]) if inst else ("", "")
    if kind == "Homebrew":
        return "Homebrew", "latest" if "claude-code@latest" in real.replace("\\", "/").lower() else "stable"
    try:
        st = read_json(os.path.join(claude_config_dir(), "settings.json"), {}) or {}
    except CamError:
        st = {}
    ch = "stable" if isinstance(st, dict) and st.get("autoUpdatesChannel") == "stable" else "latest"
    return ("npm" if kind in ("npm", "npm（本地）") else "官方安装器"), ch


def latest_claude_version(timeout=6, inst=None, source=None):
    """这份 claude 能升到的最新版本：(渠道, 版本号, 来源)，来源和渠道见 update_source。inst 不给就看 PATH 里留下的那份（kept_install）；
    source 给了就按它查（"官方安装器"：不管怎么装的，看官方安装器到哪个版本了）。查不到返回 None。"""
    src, ch = update_source(inst if inst is not None else kept_install(claude_installs()))
    src = source or src
    if src == "npm":
        reg = npm_registry()
        if not reg:
            return None
        st, txt = http_text(f"{reg}/-/package/{CLAUDE_NPM_PACKAGE}/dist-tags", timeout)
        try:
            v = json.loads(txt).get(ch) if st == 200 else None
        except (ValueError, AttributeError):
            v = None
    else:
        if not CLAUDE_RELEASES_URL:
            return None
        st, txt = http_text(f"{CLAUDE_RELEASES_URL.rstrip('/')}/{ch}", timeout)
        v = txt.strip() if st == 200 else ""
    return (ch, v, src) if isinstance(v, str) and re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", v) else None


def status_relevant(name):
    """状态页上的组件 / 事件名和这里有关（Claude Code、API、claude.ai、Console）。按词比，“rapid” 里的 api 不算。
    规则和 Rust 版 health::status_relevant 一致（tests/shared/status_page.json）。"""
    words = [w.strip(".") for w in re.sub(r"[^a-z0-9.]+", " ", str(name or "").lower()).split()]
    text = " " + " ".join(w for w in words if w) + " "
    return any(f" {w} " in text for w in STATUS_COMPONENT_WORDS)


def parse_status_summary(j):
    """Statuspage 的 summary.json → {indicator, description, incidents: [{name, status}], components: [{name, status}]}。

    只留和这里有关（status_relevant）的：不正常的组件，没解决的事件（名字有关，或者影响到的组件里有有关的）。
    indicator / description 是整个状态页的。格式不对返回 None。规则和 Rust 版一致（tests/shared/status_page.json）。
    """
    st = j.get("status") if isinstance(j, dict) else None
    if not isinstance(st, dict) or not st.get("indicator"):
        return None
    incidents = [{"name": str(i.get("name") or "?"), "status": str(i.get("status") or "")}
                 for i in j.get("incidents") or [] if isinstance(i, dict) and i.get("status") not in ("resolved", "postmortem")
                 and (status_relevant(i.get("name"))
                      or any(isinstance(c, dict) and status_relevant(c.get("name")) for c in i.get("components") or []))]
    comps = [{"name": str(c["name"]), "status": str(c["status"])}
             for c in j.get("components") or [] if isinstance(c, dict) and c.get("name") and c.get("status")
             and c["status"] != "operational" and status_relevant(c["name"])]
    return {"indicator": str(st["indicator"]), "description": str(st.get("description") or ""),
            "incidents": incidents, "components": comps}


def status_risk(sp):
    """官方状态页这一条提醒：(级别, 文字) 或 None。sp 是 data["status_page"] 或 fetch_status_summary 的结果。

    有 components（来自 summary.json）：只看和这里有关的组件和事件，别的组件（Chrome 插件、Cowork 之类）出故障不提醒；
    有关的组件部分 / 严重故障是 bad，性能下降、维护中，或者只有没解决的事件是 warn。
    没有 components（status.json 的总体状态，或者旧版本记的）：按总体 indicator 算。
    规则和 Rust 版 health::status_risk 一致（tests/shared/status_page.json）。"""
    if not isinstance(sp, dict):
        return None
    if "components" not in sp:
        ind = sp.get("indicator")
        if not ind or ind == "none":
            return None
        return ("bad" if ind in ("major", "critical") else "warn"), f"Anthropic 官方状态页：{sp.get('description') or ind}（{ind}）"
    comps = [c for c in sp.get("components") or [] if c.get("status") in COMPONENT_LEVEL]
    incs = sp.get("incidents") or []
    if not comps and not incs:
        return None
    level = "bad" if any(COMPONENT_LEVEL[c["status"]] == "bad" for c in comps) else "warn"
    parts = [f"{c['name']} {COMPONENT_STATUS[c['status']]}" for c in comps]
    if incs:
        parts.append(f"{incs[0]['name']}（{INCIDENT_STATUS.get(incs[0]['status'], incs[0]['status'])}）")
    return level, "Anthropic 官方状态页：" + "；".join(parts)


def fetch_status_summary(timeout=6, end=None):
    """官方状态页的摘要：先 status.claude.com，连不上再 status.anthropic.com。都不行返回 None。
    每个地址最多等 timeout 秒；给了 end（time.monotonic() 的时刻）就总共不超过它。"""
    for url in STATUS_SUMMARY_URLS:
        left = timeout if end is None else min(timeout, end - time.monotonic())
        if left < 0.5:
            break
        st, txt = http_text(url, left)
        if st != 200:
            continue
        try:
            s = parse_status_summary(json.loads(txt))
        except (json.JSONDecodeError, ValueError):
            continue
        if s:
            return dict(s, page=urllib.parse.urlparse(url).hostname or url)
    return None


def status_summary_items(s):
    if s is None:
        hosts = "、".join(dict.fromkeys(urllib.parse.urlparse(u).hostname or u for u in STATUS_SUMMARY_URLS))
        return [ck("warn", f"官方状态页连不上（{hosts}）", "不影响别的检查；需要时在浏览器里打开 status.claude.com 看")]
    risk = status_risk(s)
    if risk:  # 有关的组件、事件都写在这一行里（第一件事件也在）
        out = [ck(risk[0], risk[1].replace("Anthropic 官方状态页", "官方状态页", 1),
                  f"这是 Anthropic 那边的故障，不是本机或账号的问题；等恢复后再试，详情见 {s['page']}")]
    elif s["indicator"] != "none":
        out = [ck("ok", f"官方状态页：Claude Code、API、claude.ai 都正常（别的服务有故障：{s['description'] or s['indicator']}；"
                        f"{s['page']}）")]
    else:
        out = [ck("ok", f"官方状态页：全部正常（{s['page']}）")]
    for i in s["incidents"][1:]:
        out.append(ck("info", f"没解决的事件：{i['name']}（{INCIDENT_STATUS.get(i['status'], i['status'])}）"))
    return out


def proc_root():
    """Linux 的 /proc（测试用 CAM_TEST_PROC_ROOT 指向一个假的）；别的系统返回 None。"""
    root = os.environ.get("CAM_TEST_PROC_ROOT")
    if root:
        return root
    return "/proc" if os.path.isdir("/proc/self") else None


def _proc_file(root, pid, name):
    try:
        with open(os.path.join(root, str(pid), name), "rb") as f:
            return f.read()
    except OSError:
        return None


def process_table():
    """本机进程 [(pid, 命令行)]，查不到时返回空列表。用来认出 cam serve、桌面版。"""
    root = proc_root()
    out = []
    if root:
        try:
            pids = [p for p in os.listdir(root) if p.isdigit()]
        except OSError:
            return []
        for pid in pids:
            argv = [a.decode("utf-8", "replace") for a in (_proc_file(root, pid, "cmdline") or b"").split(b"\0") if a]
            if argv:
                out.append((int(pid), " ".join(argv)))
        return out
    try:
        if IS_WIN:  # 和会话数、桌面版共用一次进程表
            txt = "\n".join(f"{pid}\t{cmd}" for pid, _, _, cmd, _ in windows_processes(WIN_PROCS_SECS))
        else:
            txt = subprocess.run(["ps", "-A", "-o", "pid=,args="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    for line in txt.splitlines():
        pid, _, cmd = line.strip().replace("\t", " ", 1).partition(" ")
        if pid.isdigit() and cmd.strip():
            out.append((int(pid), cmd.strip()))
    return out


def _is_cam_serve(cmd):
    return bool(re.search(r"cam\.py[\"']?\s+serve(\s|$)", cmd))


def serve_port_of(cmd):
    """cam serve 命令行里听的端口（没写 --port 就是默认的 8787）。"""
    m = re.search(r"--port[=\s]+(\d+)", cmd)
    return int(m.group(1)) if m else 8787


def serve_pid_on(port):
    """本机 port 上那个 cam serve 的 pid（按进程表里的命令行找），没有就是 None。"""
    for pid, cmd in process_table():
        if _is_cam_serve(cmd) and serve_port_of(cmd) == port:
            return pid
    return None


def _is_cam_desktop(cmd):
    low = cmd.replace("\\", "/").lower()
    return "/claude accounts.app/" in low or bool(re.search(r"(^|/)(claude-accounts|claude accounts)(\.exe)?([\s\"]|$)", low))


def session_bot(env):
    """会话是不是聊天机器人的：(discord / feishu / dingtalk, 会话名) 或 None。

    先看机器人启动脚本设的 FEISHU_SESSION / DINGTALK_SESSION / DISCORD_STATE_DIR，再看 tmux 的 socket 名（claude-discord-<名称>）。
    """
    for key, bot in (("FEISHU_SESSION", "feishu"), ("DINGTALK_SESSION", "dingtalk")):
        if env.get(key):
            return bot, env[key]
    base = os.path.basename((env.get("DISCORD_STATE_DIR") or "").rstrip("/"))
    if base == "discord" or base.startswith("discord-"):
        return "discord", base[8:] or "main"
    sock = os.path.basename((env.get("TMUX") or "").split(",")[0])
    m = re.fullmatch(r"claude-(discord|feishu|dingtalk)(?:-([\w.-]+))?", sock)
    return (m.group(1), m.group(2) or "main") if m else None


def bot_name(bot):
    """“Discord 机器人”“飞书机器人”。"""
    return BOT_NAMES[bot] + (" " if BOT_NAMES[bot].isascii() else "") + "机器人"


def bot_label(bot, name):
    """“Discord 机器人主会话”“飞书机器人 shop”。"""
    return bot_name(bot) + ("主会话" if name == "main" else f" {name}")


def session_login_env(has, entry, approved, rejected):
    """会话带着的那几样环境变量（has：SESSION_SECRET_ENV 里的名字）让它用的哪种登录：api_key / api_key_maybe / own_token；
    都不是返回 None（接着看配置目录、本机登录）。先后按 Claude Code 自己的规矩（官方文档的 Authentication precedence）：

    - ANTHROPIC_AUTH_TOKEN：一定用
    - ANTHROPIC_API_KEY：脚本里（entry 不是 cli，比如 claude -p 的 sdk-cli）一定用；人在终端里用（cli）时 Claude Code 先问一次
      用不用，回答记在 .claude.json 的 customApiKeyResponses 里。approved / rejected 是同意过的、拒绝过的各有几条（读不了是 None）：
      一条同意过的都没有 → 没在用，接着往下看；只有同意过的 → 在用；两样都有、或者读不了 → api_key_maybe（看不出这一个是哪种）。
      entry 看不出来（None）时不知道问没问过：没有拒绝过的算在用，有就是 api_key_maybe
    - CLAUDE_CODE_OAUTH_TOKEN：own_token

    只看名字和条数，不读值。和 Rust 版 claude::session_login_env 一致（tests/shared/sessions.json 的 login）。"""
    has = set(has or ())
    if "ANTHROPIC_AUTH_TOKEN" in has:
        return "api_key"
    if "ANTHROPIC_API_KEY" in has:
        if entry and entry != "cli":
            return "api_key"
        if type(approved) is not int or type(rejected) is not int:
            return "api_key_maybe"
        if not rejected and (approved or not entry):
            return "api_key"
        if approved or not entry:
            return "api_key_maybe"
    if "CLAUDE_CODE_OAUTH_TOKEN" in has:
        return "own_token"
    return None


_KEY_ANSWERS = {}  # .claude.json 的路径 -> ((修改时间, 大小), (同意过几条, 拒绝过几条))：这个文件可以很大，没变就不重读


def api_key_answers(cfg_dir=None):
    """Claude Code 问“用不用环境变量里的这个 API Key”时记下的回答各有几条：(同意过的, 拒绝过的)；文件读不了是 (None, None)，
    没有这个文件、没问过是 (0, 0)。cfg_dir 是会话自己的配置目录（没有就是本机的）。只数条数，不看内容（里面是 Key 的末尾 20 位）。"""
    path = os.path.join(cfg_dir, ".claude.json") if cfg_dir else claude_json_file()
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return (0, 0)
    except OSError:
        return (None, None)
    mark = (st.st_mtime_ns, st.st_size)
    hit = _KEY_ANSWERS.get(path)
    if hit and hit[0] == mark:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
        r = r.get("customApiKeyResponses") if isinstance(r, dict) else None
        out = tuple(len(r[k]) if isinstance(r, dict) and isinstance(r.get(k), list) else 0 for k in ("approved", "rejected"))
    except (OSError, ValueError):  # Claude Code 正在写、写坏了
        return (None, None)
    if len(_KEY_ANSWERS) > 50:
        _KEY_ANSWERS.clear()
    _KEY_ANSWERS[path] = (mark, out)
    return out


def session_login(has, entry, cfg_dir=None):
    """session_login_env，用得上那两个条数时才去读 .claude.json（绝大多数会话不带 Key，到不了这一步）。"""
    has = set(has or ())
    need = "ANTHROPIC_API_KEY" in has and "ANTHROPIC_AUTH_TOKEN" not in has and (not entry or entry == "cli")
    return session_login_env(has, entry, *(api_key_answers(cfg_dir) if need else (0, 0)))


def registry_entrypoint(pid, cfg_dir=None):
    """Claude Code 自己记的这个会话是从哪儿开的（<配置目录>/sessions/<pid>.json 的 entrypoint：cli、sdk-cli…），没记、读不了是 None。"""
    try:
        with open(os.path.join(cfg_dir or claude_config_dir(), "sessions", f"{pid}.json"), encoding="utf-8") as f:
            v = json.load(f)
    except (OSError, ValueError):
        return None
    e = v.get("entrypoint") if isinstance(v, dict) and v.get("pid") == pid else None
    return e.strip()[:40] or None if isinstance(e, str) else None


def refine_login(inf, rec):
    """系统看出来的（inf，claude_proc_info 的一项）加上钩子记的那几样环境变量（rec，session-state.json 里这个会话的那条）：
    这个会话用的哪种登录。钩子没记（老钩子、还没发过第一条消息）就是系统看出来的那个；macOS / Windows 上系统看不出，是 None。"""
    env = rec.get("env") if isinstance(rec, dict) else None
    base = inf.get("login")
    if not isinstance(env, list):
        return base
    entry = inf.get("entry") or (rec["entry"] if isinstance(rec.get("entry"), str) and rec["entry"] else None)
    via = session_login({k for k in env if k in SESSION_SECRET_ENV} | set(inf.get("env") or ()), entry, inf.get("config"))
    if via:
        return via
    # 钩子看到的比 /proc 全：/proc 那边当它在用 Key、其实没同意用的，退回配置目录 / 本机登录
    return ("config_dir" if inf.get("config") else "machine") if base in ("api_key", "api_key_maybe", "own_token") else base


def _session_env(raw):
    """从 environ 里只挑要用的：机器人标记留原值，CLAUDE_CODE_OAUTH_TOKEN 这类只记有没有，值当场丢掉。"""
    env, has = {}, set()
    for kv in (raw or b"").split(b"\0"):
        k, _, v = kv.partition(b"=")
        k = k.decode("utf-8", "replace")
        if k in SESSION_SECRET_ENV:
            if v:
                has.add(k)
        elif k in SESSION_INFO_ENV:
            env[k] = v.decode("utf-8", "replace")
    return env, has


def claude_sessions():
    """正在运行的 Claude Code 会话（读 /proc，只有 Linux）：[{"pid", "cwd", "secs", "bot", "login", "env", "config", "entry"}]；
    别的系统返回 None。

    login 是 LOGIN_TEXT 里的一种（规则见 session_login_env）。环境变量只看有没有，不读出值（"env" 是带着的那几样的名字）；
    CLAUDE_CONFIG_DIR 的值只用来和本机的配置目录比，不显示（"config" 是它自己的配置目录，就是本机的那个时是 None）。
    """
    root = proc_root()
    if not root:
        return None
    try:
        with open(os.path.join(root, "uptime")) as f:
            uptime = float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        uptime = None
    ticks = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    mine = os.path.realpath(claude_config_dir())
    out = []
    try:
        pids = sorted(int(p) for p in os.listdir(root) if p.isdigit())
    except OSError:
        return []
    for pid in pids:
        if pid == os.getpid():
            continue
        argv = [a.decode("utf-8", "replace") for a in (_proc_file(root, pid, "cmdline") or b"").split(b"\0") if a]
        if not argv or not _is_claude_cmd(argv[0], " ".join(argv)):
            continue
        raw = _proc_file(root, pid, "environ")
        env, has = _session_env(raw)
        config = os.path.realpath(os.path.expanduser(env["CLAUDE_CONFIG_DIR"])) if env.get("CLAUDE_CONFIG_DIR") else mine
        config = None if config == mine else config
        entry = registry_entrypoint(pid, config) if "ANTHROPIC_API_KEY" in has else None
        if raw is None:
            login = "unknown"
        else:
            login = session_login(has, entry, config) or ("config_dir" if config else "machine")
        try:
            cwd = os.readlink(os.path.join(root, str(pid), "cwd"))
        except OSError:
            cwd = None
        secs, stat = None, _proc_file(root, pid, "stat")
        if uptime is not None and stat:
            try:  # 第 22 项是开机后多少个时钟周期启动的；进程名里可能有空格，从最后一个 ) 后面数
                secs = max(0.0, uptime - int(stat.rsplit(b")", 1)[1].split()[19]) / ticks)
            except (IndexError, ValueError):
                pass
        out.append({"pid": pid, "cwd": cwd, "secs": secs, "bot": session_bot(env), "login": login,
                    "env": sorted(has), "config": config, "entry": entry})
    return out


def _ps_etimes(pids):
    """macOS 等：ps 给的运行时长（[[天-]时:]分:秒）。"""
    if not pids or IS_WIN:
        return {}
    try:
        txt = subprocess.run(["ps", "-o", "pid=,etime=", "-p", ",".join(str(p) for p in pids)],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return {int(p[0]): p[1] for p in (l.split() for l in txt.splitlines()) if len(p) == 2 and p[0].isdigit()}


def session_items():
    sessions = claude_sessions()
    if sessions is None:  # macOS / Windows：列出 ps 给的东西，看不出用的哪个登录
        procs = running_claude_processes()
        out = [ck("info", f"正在运行的 claude 会话：{len(procs)} 个" + ("（切换账号后需要重开）" if procs else ""))]
        etimes = _ps_etimes([p for p, _ in procs])
        for pid, cmd in procs[:20]:
            out.append(ck("info", f"pid {pid}" + (f" · 已运行 {etimes[pid]}" if pid in etimes else "") + f" · {cmd[:120]}",
                          "用的哪个登录看不出来（只有 Linux 能读到会话的环境变量）"))
        return out
    machine = sum(1 for s in sessions if s["login"] == "machine")
    out = [ck("info", f"正在运行的 claude 会话：{len(sessions)} 个"
              + (f"（{machine} 个用本机登录：切换账号后它们还拿着旧账号的 token，要重开）" if machine else ""))]
    for s in sessions:
        parts = [f"pid {s['pid']}"]
        if s["bot"]:
            parts.append(bot_label(*s["bot"]))
        parts.append(s["cwd"] or "工作目录读不到")
        if s["secs"] is not None:
            parts.append(f"已运行 {fmt_span(s['secs'])}")
        parts.append(LOGIN_TEXT[s["login"]])
        advice = ""
        if s["bot"] and s["login"] == "machine":
            bot, name = s["bot"]
            advice = f"想让它一直用同一个号、不跟着切换：在聊天里发 /account（没有别的号先 /account add 接入一个），或在电脑上运行 claude-{bot} account {name} set"
        out.append(ck("info", " · ".join(parts), advice))
    return out


# ---- 1. 账号

def _account_group(p):
    """账号小标题：名字、邮箱（和 cam ls 一样，名字就是邮箱时不重复）、类型、套餐、当前登录。"""
    bits = [KIND_LONG.get(p["kind"], p["kind"])]
    plan = p.get("plan_display")
    if plan:
        bits.append(PLAN_NAME.get(plan, plan) + (f" {plan_tier(p)}" if plan_tier(p) else ""))
    elif p["kind"] in ("claude_code", "claude_web"):
        bits.append("套餐未知")
    if p.get("is_active"):
        bits.append("上次打开" if p["kind"] == "claude_desktop" else "当前登录")
    email = f" {p['email']}" if p.get("email") and p["email"] != p.get("label") else ""
    return f"{p.get('label') or p['id']}{email}（{'，'.join(bits)}）"


def _usage_brief(u):
    """体检里一句话的用量。窗口早该重置而数字还是上次取的（很久没刷新）：标出来，不拿旧数字当现在的。"""
    parts, now = [], dt.datetime.now(dt.timezone.utc)
    for k, n in (("five_hour", "5 小时"), ("seven_day", "7 天")):
        w = u.get(k)
        if isinstance(w, dict) and w.get("utilization") is not None:
            resets = parse_iso(w.get("resets_at"))
            parts.append(f"{n}已用 {w['utilization']:.0f}%" + ("（这个窗口已经重置，是旧数字）" if resets and resets <= now else ""))
    return "，".join(parts)


def checkup_account(store, p, live_ob, before_exp, offline):
    """一个账号：登录还能不能续、到期日、用量（上次出错）、健康状态。p 是 public_state 里的账号。"""
    out = []
    label, kind, u = p.get("label") or p["id"], p["kind"], p.get("usage") or {}
    err = u.get("error")
    covered = {"expired"}  # 下面单独写过的问题，健康状态里不再重复
    relogin = (f"cam login {label}（在浏览器里重新登录这个号，登录完自动保存）；也可以直接在 claude 里 /login" if p.get("is_active")
               else f"cam login {label}（在浏览器里重新登录这个号，登录完自动保存；现在在用的登录不动）")
    seen = u.get("checked_at") or u.get("fetched_at")  # 这个结论是什么时候查出来的
    when = f"（{fmt_ago(seen)}）" if offline and seen else ""
    left = 0
    if kind == "claude_code":
        ob = live_ob or store.load_secret(p["id"]).get("claudeAiOauth") or {}
        left = (ob.get("expiresAt") or 0) / 1000 - time.time()
        # 登录本身的到期时间：当前号看 Claude Code 手上那份（刚 /login 过、还没存进来的也算），其它号看保存的
        pe = parse_iso(p.get("login_expires_at"))
        login_ms = login_expiry_ms(ob) or (int(pe.timestamp() * 1000) if pe else None)
        login_left = login_days(login_ms) if login_ms else None
        if not ob.get("refreshToken"):
            covered.add("no_credentials")
            out.append(ck("bad", "没有保存可用的凭据，切换到它也用不了", relogin))
        elif login_left == 0:  # 登录本身到期了（约 30 天一次）：续不了，只能重新登录；“登录已失效”就是它引起的，不另说
            covered.update({"login_expired", "login_invalid", "stale", "live_expired"})
            out.append(ck("bad", f"登录到期了（{login_until_text(login_ms) if login_ms else '-'}），要重新登录才能用",
                          f"{LOGIN_EXPIRY_ADVICE}{relogin}"))
        elif p.get("is_active"):  # 当前登录从不替它续，交给 Claude Code
            out.append(ck("ok", f"当前登录：access token {fmt_span(left)}后过期，Claude Code 会自己续") if left > 0 else
                       ck("info", "当前登录：access token 已过期，Claude Code 下次运行时会自己续（cam 从不替当前登录续）"))
        elif err and PENDING_HELD in err:
            covered.add("pending_login")
            out.append(ck("info", err.rstrip("。"), "切换到这个账号时会核对并用上；不用重新登录"))
        elif err and ("登录已失效" in err or "没有 refresh token" in err):
            covered.add("login_invalid")
            out.append(ck("bad", "登录已失效：保存的 refresh token 被服务端拒绝，切换到它也用不了", relogin))
        elif err and "续登录失败" in err:
            covered.add("network")
            out.append(ck("warn", f"保存的登录过期了，替它续一次没成功：{err}", "多半是网络问题，稍后再运行 cam doctor"))
        elif offline:
            out.append(ck("info", f"保存的登录：access token {fmt_span(left)}后过期") if left > 120 else
                       ck("info", "保存的 access token 已过期：刷新用量或切换到它时会用它自己的 refresh token 续（离线没测能不能续）"))
        elif before_exp is not None and (ob.get("expiresAt") or 0) > before_exp:
            out.append(ck("ok", f"保存的登录还能续：刚用它自己的 refresh token 续了一次，新的 access token {fmt_span(left)}后过期"))
        elif not err:
            out.append(ck("ok", f"保存的登录有效：access token {fmt_span(left)}后过期"))
    if kind == "claude_code" and login_left:
        n, until = login_left, login_until_text(login_ms)
        if n <= LOGIN_SOON_DAYS:
            covered.add("login_expiring")
            out.append(ck("warn", f"登录还剩 {n} 天（{until} 到期），到期后要重新登录", f"{LOGIN_EXPIRY_ADVICE}到期前运行 {relogin}"))
        else:
            out.append(ck("ok", f"登录还剩 {n} 天（{until} 到期；每次登录约 30 天有效，到期前 cam 会提醒）"))
    # 用量：网页号就是 sessionKey 能不能用，API 号是 Key 能不能用
    hk = _health_kind_of_error(kind, err) if err else None
    if kind == "claude_desktop":
        out += desktop_login_items(p, label)
        if u.get("cache_status") == "ok":
            out.append(ck("ok" if not u.get("cache_stale") else "info", f"本地额度：记录于 {fmt_ago(u.get('fetched_at'))}"
                          + ("（超过 30 分钟的旧快照）" if u.get("cache_stale") else "")))
        else:
            out.append(ck("info", u.get("notice") or "还没有桌面版的本地额度记录"))
    elif kind == "claude_web" and not p.get("has_session_key"):
        out.append(ck("info", "没填 sessionKey，不自动读取用量（只记到期日也可以）"))
    elif err and hk not in covered:
        covered.add(hk)
        if "HTTP 429" in err:
            out.append(ck("warn", f"用量接口限流（HTTP 429）{when}", "过几分钟再刷新；和账号本身无关，不影响切换"))
        elif "HTTP 401" in err and kind == "claude_code":
            if p.get("is_active") and left <= 0:
                out.append(ck("info", "用量接口返回 401：access token 过期了，等 Claude Code 自己续"))
            else:
                out.append(ck("warn", f"用量接口不认这个登录（HTTP 401）{when}",
                              "在 claude 里发一句话让它续一次；还不行就 /login 重新登录" if p.get("is_active")
                              else "切换过去时 Claude Code 会试着续；续不上就 " + relogin))
        elif hk == "live_expired":  # 当前登录过期了：cam 从不替它续，不算出错
            out.append(ck("info", HEALTH_TEXT[hk][1], HEALTH_TEXT[hk][2]))
        elif hk:
            level, _, advice = HEALTH_TEXT[hk]
            out.append(ck(HEALTH_TO_CHECK[level], f"{'上次' if offline else ''}取用量出错{when}：{err}",
                          relogin if hk in ("login_invalid", "wrong_owner") else advice))
    elif kind == "api":
        kv = u.get("key_valid")
        if kv is False:
            covered.add("key_invalid")
            out.append(ck("bad", f"API Key 无效{when}：{u.get('key_error') or ''}", f"cam set {label} --api-key 新的 Key"))
        elif kv is True:
            out.append(ck("ok", f"API Key 有效{when}"))
        if u.get("cost_month_usd") is not None:
            out.append(ck("info", f"本月花费 ${u['cost_month_usd']:.2f}"))
    elif u.get("fetched_at"):
        brief = _usage_brief(u)
        head = ("sessionKey 有效，" if kind == "claude_web" else "") + (f"用量上次刷新 {fmt_ago(u['fetched_at'])}" if offline else "用量接口正常")
        out.append(ck("ok", head + (f"：{brief}" if brief else "")))
    else:
        out.append(ck("info", "还没取过用量" + ("（离线模式没测）" if offline else "")))
    # 到期日：7 天内提醒，过了算要处理；自动续期的只是告诉一声
    d = p.get("days_left")
    if d is not None:
        m = p.get("manual") or {}
        date = f"（{m['expires_at']}）" if m.get("expires_at") else ""
        auto = m.get("auto_renew") is True
        if d < 0:
            out.append(ck("bad", f"订阅已过期 {-d} 天{date}",
                          f"续费后运行 cam set {label} --expires 新的到期日；没续的话这个号可能已经降级为免费版"))
        elif d <= 7 and not auto:
            out.append(ck("warn", ("今天到期" if d == 0 else f"{d} 天后到期") + date,
                          f"要续的话记得续费；续了以后 cam set {label} --expires 新的到期日（每月自动扣费的加 --auto-renew）"))
        else:
            out.append(ck("info", f"{d} 天后{'自动续期' if auto else '到期'}{date}"))
    out += incident_checks(p, label)
    h = p.get("health") or {}
    for i in h.get("issues") or []:
        if i["kind"] not in covered:
            out.append(ck(HEALTH_TO_CHECK[i["level"]], i["text"], i["advice"]))
    out.append(ck("ok", "账号状态：正常") if h.get("level") in (None, "ok", "info")
               else ck("info", f"账号状态：{h['label']}（见上面几条）"))
    return out


def incident_checks(p, label, days=7):
    """体检里一个账号最近 days 天出过的事（public_state 的 last_incident）：什么时候、什么问题、当时的出口。只是记录，现在的状态看别的几条。"""
    li = p.get("last_incident") or {}
    t = parse_iso(li.get("at"))
    if not t or (dt.datetime.now(dt.timezone.utc) - t).total_seconds() > days * 86400:
        return []
    ex = " ".join(x for x in (region_label(li.get("loc")), li.get("ip")) if x)
    ex += f"（{li['org']}）" if li.get("org") else ""
    af = li.get("after")
    if af and not af.get("same"):
        ex += f"，出事后重测换成了 {region_label(af.get('loc'))}" + (f" {af['ip']}" if af.get("ip") else "")
    elif not af and (li.get("exit_age") or 0) > INCIDENT_EXIT_STALE:
        ex += f"（出事前 {fmt_span(li['exit_age'])}测的）"
    ex += ("，有代理" if li.get("proxy") else "") + ("，有 VPN" if li.get("tunnel") else "")
    return [ck("info", f"{fmt_ago(li['at'])}出过事：{li.get('text') or '?'}；当时出口 {ex}",
               f"完整现场（出口、代理、VPN、DNS、时区、几个会话在跑）：cam diag {label}")]


def desktop_login_items(p, label):
    """体检里一个桌面号的“开着没有、本机有没有登录”。p 是 public_state 里的账号。只是本机记录，服务端作废的登录看不出。"""
    d = p.get("desktop") or {}
    out = [ck("ok", "Claude 桌面版现在开着的就是这个号")] if d.get("running") else []
    exp = parse_iso(d.get("login_expires"))
    left = (exp - dt.datetime.now(dt.timezone.utc)).total_seconds() if exp else None
    reopen = f"cam open {label}，在打开的 Claude 窗口里登录（邮箱链接或 Google）"
    login = d.get("login")
    if login == "yes":
        out.append(ck("info" if left is not None and left < 3 * 86400 else "ok",
                      "本机登录：有" + (f"，{fmt_span(left)}后到期，到期后打开要重新登录" if left is not None else "")))
    elif login == "expired":
        out.append(ck("warn", f"本机登录：已过期（{fmt_ago(d.get('login_expires'))}），下次打开要重新登录", reopen))
    elif login == "no":
        out.append(ck("warn", "本机登录：没有（可能在客户端里退出了），下次打开要重新登录", reopen))
    elif login == "never":
        out.append(ck("info", "本机登录：还没登录过，第一次打开时在 Claude 窗口里登录一次", reopen))
    elif login == "unknown":
        out.append(ck("info", "本机登录：看不出来（客户端的本机记录读不了）"))
    return out


def desktop_app_items(store, data):
    """体检第 3 节里 Claude 桌面版那几行：装在哪、版本、开着没有、开着的是哪个号。没有桌面号也没装时不写。"""
    app, _ = desktop_view(store, data, max_age=0)
    if app is None:
        st = desktop_app_status(0)
        if not st["installed"]:
            return []
        app = {"installed": True, "version": st["version"], "running": st["running"], "account": None, "known": False}
        path = st["app"]
    else:
        path = desktop_app_status()["app"]
    if not app["installed"]:
        return [ck("warn", "Claude 桌面版：没找到", "到 claude.ai/download 下载安装；装在别处的话设环境变量 CAM_CLAUDE_DESKTOP 指向它")]
    out = [ck("ok", f"Claude 桌面版：{path or '在运行（商店版，装在系统目录）'}（{'版本 ' + app['version'] if app['version'] else '版本看不出'}）")]
    names = {a["id"]: a.get("label") or a.get("email") or a["id"] for a in data.get("accounts") or []}
    if app["running"] is None:
        out.append(ck("info", "Claude 桌面版开没开：查不出来（读不了进程列表）"))
    elif not app["running"]:
        out.append(ck("info", "Claude 桌面版：没开"))
    elif app["account"]:
        out.append(ck("ok", f"Claude 桌面版正开着，用的是“{names.get(app['account'], app['account'])}”"))
    elif app["known"]:
        out.append(ck("info", "Claude 桌面版正开着，用的不是 cam 里登记的号", "想用 cam 管它：cam add-desktop --label 名字 --current 绑定本机已经登录的那份"))
    else:
        out.append(ck("info", "Claude 桌面版正开着，看不出用的哪个号"))
    return out


def checkup_accounts(store, before_exp, offline, refresh_error=None):
    data = store.load()
    if any(a.get("kind") == "claude_desktop" for a in data.get("accounts") or []):
        desktop_app_status(0)  # 体检要现查：桌面版开没开、用的哪个号
        _DESKTOP_LOGIN.clear()
    st = public_state(store, data)
    out = []
    if refresh_error:
        out.append(ck("warn", f"刷新用量没有完成：{refresh_error}", "稍后再运行 cam doctor"))
    if not st["accounts"]:
        out.append(ck("info", "还没有保存账号", "Claude Code：cam login 名字（每个账号各登录一次）；网页版：cam add-web --label 名字"))
        return out
    try:
        creds, _ = read_live_credentials()
        live = identify_code_account(data, read_oauth_account(), creds) if creds else None
    except CamError:  # 文件损坏：第 3 节会报，这里当作认不出当前登录
        creds, live = None, None
    for p in st["accounts"]:
        group = _account_group(p)
        live_ob = oauth_block(creds) if live and live["id"] == p["id"] and p.get("is_active") else None
        for it in checkup_account(store, p, live_ob, before_exp.get(p["id"]), offline):
            it["group"] = group
            out.append(it)
    return out


# ---- 2. Claude 服务

def checkup_service(store, offline, svc=None, summary=None):
    if offline:  # 不联网：用后台上次检测的缓存
        data = store.load()
        reg = region_view(data)
        out = [ck("info", "离线模式：没有实测 Claude 服务，下面是后台上次检测的结果"
                  + (f"（{fmt_ago(reg['checked_at'])}" + ("；之后还测过一次，没连上" if reg.get("failed_at") else "") + "）"
                     if reg.get("checked_at") else "（还没检测过）"))]
        if reg.get("status"):
            ok = reg["status"] == "supported"
            out.append(ck("ok" if ok else "warn", reg["message"], "" if ok else reg["advice"], kind="region"))
        # 本机设置那一条不放这里：下面“本机 Claude Code”一节逐条列着同一批设置，不重复
        out += [ck(r["level"], r["text"], r["advice"], kind=r["kind"]) for r in risk_items(data, note_age=False) if r["kind"] != "cc_settings"]
        if ssl_state()[1]:
            out.append(ck("info", f"证书：本机 Python 没带根证书，已自动改用 {ssl_state()[1]}（证书照常校验）"))
        return out
    items = [dict(i) for i in svc or [] if i.get("kind") != "cc_settings"]  # 本机设置：下面“本机 Claude Code”一节逐条列着，不重复
    if summary is not None:  # 下面有状态页的完整摘要，服务检查里那一行就不重复了
        items = [i for i in items if i.get("kind") != "status"]
    hosts = {"api": urllib.parse.urlparse(API_BASE).hostname or API_BASE,
             "web": urllib.parse.urlparse(CLAUDE_WEB_BASE).hostname or CLAUDE_WEB_BASE}
    lat = [(hosts[i["kind"]], i["ms"]) for i in items if i.get("kind") in hosts and i.get("ms") is not None]
    if lat:  # 放在 api / web 两行后面
        slow = max(ms for _, ms in lat) >= 3000
        at = max(n for n, i in enumerate(items) if i.get("kind") in hosts) + 1
        items.insert(at, ck("warn" if slow else "ok", "延迟：" + "，".join(f"{h} {ms} ms" for h, ms in lat),
                            "超过 3 秒多半是网络或代理慢，Claude Code 会觉得卡" if slow else "", kind="latency"))
    return items + status_summary_items(summary)


# ---- 3. 本机 Claude Code

def checkup_local_claude(store, latest=None):
    out = []
    inst, first, ver = install_findings(latest)
    if first:
        out.append(ck("ok", f"Claude Code 命令：{first[0]}（{first[2]}，{ver or '版本未知'}）"))
        cur = re.search(r"\d+\.\d+\.\d+", ver or "")
        if latest and cur and _version_key(latest[1]) and _version_key(cur.group(0)) \
                and _version_key(latest[1]) <= _version_key(cur.group(0)):
            out.append(ck("ok", f"Claude Code 已是最新版本（{channel_label(latest)} {latest[1]}）"))
    found = inst + env_findings()[0]
    for f in found:  # 第三方中转、API Key 这类设置，多装的、旧版本：能一键清理的带上 fix，面板和 cam doctor 据此提示
        tail = "" if not f["fix"] else "（想去掉的话 cam env fix --all 一起清理）" if f["optional"] else "（cam env fix 可以一键清理）"
        out.append(ck(f["level"], f["text"], f["advice"] + tail, fix=bool(f["fix"]) and not f["optional"]))
    cfg = claude_config_dir()
    out.append(ck("info", f"配置目录：{cfg}" + ("" if os.path.isdir(cfg) else "（不存在）")))
    f = claude_credentials_file()
    if os.path.exists(f):
        try:
            has = bool(oauth_block(read_json(f, {}) or {}).get("refreshToken"))
            out.append(ck("ok" if has else "bad", f"凭据文件：{f}" + ("" if has else "（里面没有登录信息）"),
                          "" if has else "运行 claude 登录一次"))
        except CamError as e:
            out.append(ck("bad", str(e), e.advice or "在 claude 里 /login 重新登录一次会重写这个文件"))
        try:
            mode = os.stat(f).st_mode & 0o777
        except OSError:
            mode = 0
        if not IS_WIN and mode & 0o077:
            out.append(ck("warn", f"凭据文件的权限是 0{mode:o}，同一台电脑上的其他用户可能读得到", f"chmod 600 {f}"))
    else:
        out.append(ck("info", "凭据文件：不存在" + ("（macOS 一般存在钥匙串里，正常）" if IS_MAC else "")))
    if IS_MAC:
        if not use_keychain():
            out.append(ck("info", "钥匙串：已跳过（设置了 CLAUDE_CONFIG_DIR 或 CAM_NO_KEYCHAIN）"))
        else:
            kc = keychain_read()
            if kc and oauth_block(kc).get("refreshToken"):
                out.append(ck("ok", "钥匙串：有 Claude Code 登录信息"))
            elif kc:
                out.append(ck("bad", "钥匙串：有条目但没有登录信息", "运行 claude 登录一次"))
            elif keychain_exists():
                out.append(ck("bad", "钥匙串：条目存在但读取被拒绝", "重新运行时如果弹窗，请点“始终允许”"))
            else:
                out.append(ck("bad", "钥匙串：没有 Claude Code 登录信息", "运行 claude 登录一次"))
    try:
        creds = read_live_credentials()[0]
    except CamError:
        creds = None  # 上面已经报过凭据文件损坏
    try:
        oa = read_oauth_account() or {}
    except CamError as e:
        oa = {}
        out.append(ck("bad", str(e), e.advice or "这个文件是 Claude Code 写的；在 claude 里 /login 一次通常会修好"))
    out.append(ck("ok", f"当前登录邮箱：{oa['emailAddress']}") if oa.get("emailAddress") else
               ck("bad", "当前登录邮箱：无（Claude Code 还没登录）", "运行 claude 登录一次"))
    data = store.load()
    if creds and oauth_block(creds).get("accessToken"):
        acc = identify_code_account(data, oa, creds)
        out.append(ck("ok", f"当前登录已保存为“{acc['label']}”") if acc else
                   ck("bad", "当前登录还没保存", "运行 cam（或 cam import）会自动保存"))
    for key in ("live_mismatch", "live_unverified"):
        if (data.get(key) or {}).get("message"):
            out.append(ck("warn", data[key]["message"]))
    try:
        out += desktop_app_items(store, data)
    except Exception as e:  # noqa: BLE001  桌面版这几行出错不影响别的
        out.append(ck("info", f"Claude 桌面版：没查完（{e}）"))
    return out + session_items()


# ---- 4. cam 自己

def _read_json_quiet(path):
    try:
        j = read_json(path, {})
    except CamError:
        return {}
    return j if isinstance(j, dict) else {}


def background_status(store, data):
    """谁在做后台任务（桌面版 / cam serve / 菜单栏插件）、上一轮什么时候。返回 (是否有人在做, 刷新间隔分钟或 None, 条目)。

    后台锁（background.lock）被拿着就是有人在做；不拿锁试一下就看不出来，试完马上放掉。
    """
    lease = store.background_lock()
    held = False
    if os.path.exists(lease.path):  # 锁文件都没有：还没有谁做过后台任务。不为了看一眼去建它（体检离线模式什么都不改）
        held = not lease.try_acquire()
        if not held:
            lease.release()
    procs = process_table()
    serve = [pid for pid, cmd in procs if _is_cam_serve(cmd)]
    desk = [pid for pid, cmd in procs if _is_cam_desktop(cmd)]
    sv = _read_json_quiet(os.path.join(store.root, SERVE_STATE))
    mb_path = os.path.join(store.root, MENUBAR_STATE)
    try:
        mb_age = time.time() - os.path.getmtime(mb_path)
    except OSError:
        mb_age = None
    mb = _read_json_quiet(mb_path) if mb_age is not None else {}
    beat = parse_iso(sv.get("at")) if sv.get("pid") in serve else None
    out, refresh_min, err = [], None, None
    if held and beat:
        refresh_min, err = sv.get("refresh_min"), sv.get("last_error")
        age = (dt.datetime.now(dt.timezone.utc) - beat).total_seconds()
        out.append(ck("ok" if age < 300 else "warn", f"后台任务：cam serve 在做（pid {sv['pid']}），上一轮 {fmt_span(age)}前",
                      "" if age < 300 else "后台好几分钟没跑一轮了，可能卡住了；重启 cam serve 试试"))
    elif held and desk:
        out.append(ck("ok", f"后台任务：桌面版在做（pid {'、'.join(map(str, desk))}）",
                      "桌面版不记每一轮的时间，看下面各账号的用量刷新时间"))
    elif held and serve:
        out.append(ck("ok", f"后台任务：cam serve 在做（pid {'、'.join(map(str, serve))}）"))
    elif mb_age is not None and mb_age < 180:
        err = mb.get("last_error")  # 刷新间隔是插件自己的设置（默认 10 分钟），这里不知道，按 30 分钟判断
        out.append(ck("ok", f"后台任务：{MENU_TOOL}每分钟做一轮，上一轮 {fmt_span(mb_age)}前"))
    elif held:
        out.append(ck("ok", "后台任务：有程序拿着后台锁在做（没认出是哪个）"))
    else:
        busy = data.get("pending_switch") or any(r.get("type") == "time" for r in data.get("rules") or [])
        how = ("重新运行 安装.cmd 可以装托盘小工具" if IS_WIN else "装菜单栏小工具：bash extras/swiftbar/install.sh" if IS_MAC
               else "重新运行 install.sh 可以装成后台服务")
        out.append(ck("warn" if busy else "info", f"后台任务：没有程序在做（桌面版、cam serve、{MENU_TOOL}都没在运行）"
                      + ("，时间规则和等待中的切换没人执行" if busy else ""),
                      f"不会自动保存新登录、定时刷新用量、执行时间规则。需要时运行 cam serve 或 cam panel；{how}"))
    if not IS_WIN and not IS_MAC and os.path.exists(serve_unit_file()) and not serve:
        out.append(ck("warn", f"装了后台服务 {SERVE_UNIT}，但它没在运行",
                      f"systemctl --user restart {SERVE_UNIT}；看报错：journalctl --user -u {SERVE_UNIT} -n 50"))
    if err:
        out.append(ck("warn", f"后台上一轮出错：{err}", "偶尔一次不要紧；一直出现的话按错误信息处理"))
    crashes = bg_log_recent(store)
    if crashes:
        t, who, msg = crashes[-1]
        age = (dt.datetime.now(dt.timezone.utc) - t).total_seconds()
        out.append(ck("warn" if age < 86400 else "info",
                      f"后台进程最近 3 天出过 {len(crashes)} 次没料到的错，最近一次 {fmt_span(age)}前（{who}）：{msg[:200]}",
                      f"出错后会自己接着跑；完整记录在 {os.path.join(store.root, BG_LOG)}（不含密钥），一直出现的话把它发给维护的人"))
    return bool(held or (mb_age is not None and mb_age < 180)), refresh_min, out


def usage_freshness(data, running, refresh_min):
    """各账号上次刷新用量是什么时候（体检之前的，不算这次体检自己刷新的）。有后台在跑时超过 30 分钟算没在刷新。"""
    if refresh_min == 0:
        return [ck("info", "后台没开定时刷新用量（刷新间隔设成了 0）")]
    limit = max(USAGE_STALE_SECS, (refresh_min or 0) * 120)
    now = dt.datetime.now(dt.timezone.utc)
    out = []
    for a in data["accounts"]:
        u = a.get("usage") or {}
        if a["kind"] == "claude_web" and (not u or "未填写 sessionKey" in (u.get("error") or "")):
            continue  # 没填 sessionKey 的网页号本来就不读用量
        # 看的是“后台有没有在查”：用查的时间（没取到也算查过）；旧版本没记 checked_at，那时 fetched_at 就是查的时间
        t = parse_iso(u.get("checked_at") if a["kind"] == "claude_desktop" else u.get("checked_at") or u.get("fetched_at"))
        name = a.get("label") or a["id"]
        if t is None:
            out.append(ck("info", f"{name}：还没刷新过用量"))
        elif running and (now - t).total_seconds() > limit:
            out.append(ck("warn", f"{name}：用量上次刷新 {fmt_ago(t.isoformat())}，后台没在刷新它",
                          "有后台在跑时一般每 10 分钟左右刷新一次；看看上面后台任务有没有出错，手动刷新：cam usage"))
        else:
            out.append(ck("ok" if running else "info", f"{name}：用量上次刷新 {fmt_ago(t.isoformat())}"))
    return out


def checkup_cam(store, data):
    out = [ck("info", f"数据目录：{store.root}，已保存 {len(data['accounts'])} 个账号")]
    running, refresh_min, items = background_status(store, data)
    out += items + usage_freshness(data, running, refresh_min) + panel_items(store) + hook_items()
    pend = pending_switch_view(data)
    if pend:
        out.append(ck("info", pend["message"], "cam switch --cancel-wait 可取消"))
    upd = saved_update_check()
    if upd is None:
        out.append(ck("info", "还没检查过更新", "cam update --check 联网看看有没有新版本（菜单栏、面板里也能点）"))
    elif not upd.get("checkout"):
        out.append(ck("info", "这份代码不是用 git 下载的，没法用 cam update 更新", upd.get("message") or ""))
    else:
        ago = fmt_ago(upd.get("checked_at"))
        if upd.get("failed"):
            out.append(ck("warn", f"上次更新后自检没过，已经退回原来的版本：{upd['failed']}"))
        if upd.get("behind"):
            blocked = upd.get("ahead") or upd.get("dirty")
            out.append(ck("warn", f"有 {upd['behind']} 个新改动可以更新（{ago}检查的）",
                          upd.get("message", "") if blocked else "cam update（先 cam update --check 看改了什么）"))
        else:
            out.append(ck("ok", f"更新：{upd.get('message') or '已经是最新版本'}（{ago}检查的）"))
        if upd.get("dirty"):
            out.append(ck("info", f"代码目录里有 {len(upd['dirty'])} 个文件改过没提交（检查更新时看到的）",
                          "有新版本时要先提交或撤销这些改动才能 cam update"))
    try:
        n, bad = verify_sums()
        out.append(ck("bad", f"{len(bad)} 个文件和 {SUMS_FILE} 对不上：" + "、".join(bad[:3]) + ("…" if len(bad) > 3 else ""),
                      "代码不完整或被改过：重新下载一份完整的代码；确认是自己改的，在项目目录运行 python3 scripts/gen-sums.py")
                   if bad else ck("ok", f"代码文件完整：{n} 个文件都和 {SUMS_FILE} 一致"))
    except CamError as e:
        out.append(ck("warn", str(e)))
    out += permission_items(store)
    return out + backup_items(store)


def panel_items(store, first=8787):
    """体检里的“面板”一行：本机哪个端口上有面板（cam serve / 桌面版）、菜单栏 / 托盘的卡片能不能用、后台的 cam serve 是不是旧代码。

    只问本机端口，不起新的，不显示令牌；令牌文件也不新建（--offline 不改任何东西）。
    """
    try:
        with open(os.path.join(store.root, "server-token")) as f:
            token = f.read().strip()
    except OSError:
        token = ""
    for p in range(first, first + 10):
        if not cam_panel_at(p):
            continue
        if not panel_running(p, token):
            return [ck("warn", f"本机 {p} 端口上有个面板，但不认这台电脑的访问令牌",
                       "可能是另一个用户或另一份数据目录（CAM_HOME）开的；cam panel 会往后找空端口再开一个")]
        if serve_outdated(p, token):
            return [ck("warn", f"后台的 cam serve（{p} 端口）跑的还是旧代码：更新代码后它没重启",
                       "运行 cam panel 或者点一下菜单栏 / 托盘小工具的卡片会自动把它换掉；还不行就结束它再 cam panel 重开（macOS / Linux：pkill -f 'cam.py serve'）")]
        if mini_available(p, token):
            return [ck("ok", f"面板：cam serve 在 {p} 端口，卡片小面板可用")]
        return [ck("ok", f"面板：桌面版的服务在 {p} 端口（菜单栏 / 托盘的卡片会在下一个端口另开一个 cam serve）")]
    return []


def permission_items(store):
    """数据目录和密钥文件只能自己读：目录 0700，secrets 里的文件和 server-token 0600。"""
    if IS_WIN:
        return []
    paths = [(store.root, 0o700), (store.secrets_dir, 0o700), (os.path.join(store.root, "server-token"), 0o600)]
    paths += [(p, 0o600) for p in sorted(glob.glob(os.path.join(store.secrets_dir, "*.json")))]
    bad = []
    for path, want in paths:
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            continue
        if mode & ~want:
            bad.append((path, mode, want))
    if not bad:
        return [ck("ok", "数据目录权限正常：目录只有自己能进（0700），密钥文件只有自己能读（0600）")]
    out = [ck("warn", f"{path} 的权限是 0{mode:o}，同一台电脑上的其他用户可能读得到", f"chmod {want:o} {path}")
           for path, mode, want in bad[:5]]
    if len(bad) > 5:
        out.append(ck("warn", f"还有 {len(bad) - 5} 个文件权限也太宽", f"chmod 600 {store.secrets_dir}/*.json"))
    return out


def backup_items(store):
    try:
        names = [n for n in os.listdir(store.backups_dir) if os.path.isdir(os.path.join(store.backups_dir, n))]
    except OSError:
        names = []
    if not names:
        return [ck("info", "备份：还没有（每次切换前会自动备份当前登录）")]
    newest = max(names, key=lambda n: os.path.getmtime(os.path.join(store.backups_dir, n)))
    at = dt.datetime.fromtimestamp(os.path.getmtime(os.path.join(store.backups_dir, newest)))
    return [ck("info", f"备份：{len(names)} 份，最新 {at:%Y-%m-%d %H:%M}（{newest}），共 {human_size(path_size(store.backups_dir))}",
               f"在 {store.backups_dir}；切换前的现场备份只留最近 {BACKUP_KEEP} 份，删除账号、退出登录留下的不会自动清理")]


# ---- 5. 聊天机器人（claude-channels 装的 claude-discord / claude-feishu / claude-dingtalk）

def installed_bots():
    out = []
    for cli, bot in BOT_CLIS:
        path = os.path.join(home(), ".local", "bin", cli)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            out.append((cli, bot, path))
    return out


def run_bot_doctor(path):
    """运行 <机器人命令> doctor，返回 (退出码, 输出)；超时退出码是 None。"""
    try:
        r = subprocess.run([path, "doctor"], capture_output=True, timeout=BOT_DOCTOR_TIMEOUT, stdin=subprocess.DEVNULL,
                           **NO_WINDOW)
    except subprocess.TimeoutExpired:
        return None, ""
    except OSError as e:
        return -1, str(e)
    return r.returncode, decode_output(r.stdout) + decode_output(r.stderr)


def bot_doctor_items(cli, bot, rc, text):
    """从机器人自检的输出里挑出 ✗ 的行（下一行“→ …”是怎么办）；没有就是全部正常。"""
    name = bot_name(bot)
    lines = [re.sub(r"\x1b\[[0-9;]*m", "", l).strip() for l in (text or "").splitlines()]
    out = []
    for i, line in enumerate(lines):
        if line.startswith("✗"):
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            out.append(ck("bad", f"{name}：{line[1:].strip()}", nxt[1:].strip() if nxt.startswith("→") else f"运行 {cli} doctor 看详情"))
    if rc is None:
        out.append(ck("warn", f"{name}：{cli} doctor 超过 {BOT_DOCTOR_TIMEOUT} 秒没跑完", f"手动运行 {cli} doctor 看看卡在哪"))
    elif not out and rc != 0:
        out.append(ck("warn", f"{name}：{cli} doctor 出错（退出码 {rc}）：{brief(text, last=True)}", f"手动运行 {cli} doctor 看完整输出"))
    elif not out:
        out.append(ck("ok", f"{name}：全部正常（{cli} doctor）"))
    return out


def checkup_bots(offline, results):
    bots = installed_bots()
    if not bots:
        return None  # 没装就不显示这一节
    out = []
    for cli, bot, _ in bots:
        if offline:
            out.append(ck("info", f"{bot_name(bot)}：离线模式没有运行 {cli} doctor（它要联网）"))
        else:
            out += bot_doctor_items(cli, bot, *results.get(cli, (-1, "没有运行")))
    return out


# ---- 汇总

def _quiet(fn, *args):
    """在线程里跑一项检查：出错时返回 (None, 错误)，不让一项拖垮整个体检。"""
    try:
        return fn(*args), None
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}" if not isinstance(e, CamError) else str(e)


# “全面体检”在“重新检测”那些步骤之外的几步（进度卡上的名字）：联网的几件事同时做，最后几步是整理报告
CHECKUP_STEPS = {
    "usage": "刷新各账号的用量，看登录还能不能续",
    "release": "查 Claude Code 的最新版本",
    "bots": "聊天机器人自检",
    "accounts": "整理：账号",
    "claude_code": "整理：本机 Claude Code 和正在运行的会话",
    "cam": "整理：cam 自己（后台任务、更新、文件校验）",
}


def full_checkup(store, offline=False, prog=None):
    """cam doctor：全面体检。返回 {"version", "generated_at", "offline", "header", "sections": [{"key", "title", "items"}],
    "summary": {"bad", "warn", "text", "first"}}，每条 {"level", "text", "advice"}（账号的条目多一个 "group"）。不含任何密钥。

    联网时（不加 --offline）几件事并行：刷新所有账号的用量（和 cam usage 一样，不在用的 Claude Code 号 access token
    快过期了就用它自己的 refresh token 续一次，续不上就是登录失效了；当前登录从不替它续，交给 Claude Code）、
    实测 Claude 服务、官方状态页、查 Claude Code 新版本、运行聊天机器人的自检。
    prog（CheckProgress）给了就把每一步做到哪了记进去（界面的进度卡）；结束时不替调用方 close。
    """
    prog = prog or NO_PROGRESS
    before = store.load()  # 体检之前的样子：看后台有没有在刷新、哪个号是这次续的
    active = before["active"].get("claude_code")
    before_exp = {a["id"]: ((_quiet(store.load_secret, a["id"])[0] or {}).get("claudeAiOauth") or {}).get("expiresAt") or 0
                  for a in before["accounts"] if a["kind"] == "claude_code" and a["id"] != active}
    svc = summary = latest = refresh_error = None
    bot_results = {}
    bots = [] if offline else installed_bots()
    # 步骤先按顺序登记好：刷新用量（0）→ 服务检测自己的那些步骤（10，它开始时登记）→ 新版本、机器人（20）→ 整理报告（30）。
    # 状态页的摘要和服务检测里“官方状态页”那一步问的是同一个地址，进度卡上不另列一行
    for rank, keys in ((0, () if offline else ("usage",)), (20, () if offline else ("release",) + (("bots",) if bots else ())),
                       (30, ("accounts", "claude_code", "cam"))):
        for k in keys:
            prog.add(k, CHECKUP_STEPS[k], rank)
    if not offline:
        def ok(v):  # _quiet 的结果 (值, 出错原因)
            return v[1] is None

        with ThreadPoolExecutor(max_workers=4 + len(bots)) as ex:
            f_ref = ex.submit(tracked(prog, "usage", lambda: _quiet(refresh_usage, store), ok, "没刷新成"))
            f_svc = ex.submit(_quiet, service_check, store, prog)
            f_sum = ex.submit(_quiet, fetch_status_summary)
            f_rel = ex.submit(tracked(prog, "release", lambda: _quiet(latest_claude_version), lambda v: bool(v[0]), "没查到"))
            f_bots = {cli: ex.submit(tracked(prog, "bots", lambda path=path: run_bot_doctor(path))) for cli, _, path in bots}
            refresh_error = f_ref.result()[1]
            svc, svc_err = f_svc.result()
            if svc_err:
                svc = [ck("bad", f"服务检查出错：{svc_err}", "稍后再运行 cam doctor")]
            summary, latest = f_sum.result()[0], f_rel.result()[0]
            bot_results = {cli: f.result() for cli, f in f_bots.items()}

    def section(key, title, fn, *args):  # 一节出错只影响这一节
        prog.start(key)
        items, err = _quiet(fn, *args)
        prog.finish(key, err is None, "没查完")
        return {"key": key, "title": title, "items": items if err is None else [ck("bad", f"这一节没查完：{err}", "把这一行发给作者")]}

    sections = [section("accounts", "账号", checkup_accounts, store, before_exp, offline, refresh_error),
                section("service", "Claude 服务", checkup_service, store, offline, svc, summary),
                section("claude_code", "本机 Claude Code", checkup_local_claude, store, latest),
                section("cam", "cam 自己", checkup_cam, store, before)]
    bots = checkup_bots(offline, bot_results)
    if bots is not None:
        sections.append({"key": "bots", "title": "聊天机器人", "items": bots})
    counted = [i for s in sections for i in s["items"] if i.get("kind") != "summary"]  # 服务检查的总体结论是重复的，不计数
    bad = [i for i in counted if i["level"] == "bad"]
    warn = [i for i in counted if i["level"] == "warn"]
    first = (bad or warn or [None])[0]  # 菜单栏通知里说的“第一项”，带上账号名
    fixable = sum(1 for i in counted if i.get("fix"))
    return {"version": VERSION, "generated_at": now_iso(), "offline": bool(offline),
            "header": checkup_header(),
            "sections": sections,
            "summary": {"bad": len(bad), "warn": len(warn), "fixable": fixable, "text": f"{len(bad)} 项要处理，{len(warn)} 项留意",
                        "first": ((f"{first['group']}：" if first.get("group") else "") + first["text"]) if first else None}}


def checkup_header():
    return f"cam {VERSION}，Python {platform.python_version()}，{platform.system()} {platform.release()}"


def checkup_brief(summary):
    """一句话结论（菜单栏通知用）：一切正常 / N 项要处理：第一项 / M 项留意：第一项。"""
    if summary["bad"]:
        return f"{summary['bad']} 项要处理：{summary['first']}"
    if summary["warn"]:
        return f"{summary['warn']} 项留意：{summary['first']}"
    return "一切正常"


def print_checkup(res):
    for n, sec in enumerate(res["sections"], 1):
        print("\n" + color(f"{n}. {sec['title']}", "b"))
        group = None
        for it in sec["items"]:
            if it.get("group") and it["group"] != group:
                group = it["group"]
                print(color(f"[{group}]", "c"))
            mark, c = CHECK_MARKS[it["level"]]
            print(f"{color(mark, c)} {it['text']}")  # 标记顶格：install.sh 按 ^(✗|!) 挑出要留意的行
            if it.get("advice"):
                print(color(f"    → {it['advice']}", "d"))
    s = res["summary"]
    print("\n" + color(f"总结：{s['text']}" + ("，一切正常" if not s["bad"] and not s["warn"] else ""),
                       "r" if s["bad"] else "y" if s["warn"] else "g"))
    if s.get("fixable"):
        print(color(f"其中 {s['fixable']} 项可以一键清理：运行 cam env fix（先列出要改什么，确认了才改，改之前都备份）", "y"))


def cmd_doctor(store, as_json=False, offline=False):
    """全面体检，逐项列出 ✓ / ! / ✗ / ·，有问题的带一句怎么办。不打印任何密钥。"""
    if as_json:
        print(json.dumps(full_checkup(store, offline), ensure_ascii=False, indent=2))
        return 0
    print(checkup_header())  # 第一行：install.sh 安装完会把它显示出来
    if not offline:
        print(color("正在体检：刷新各账号的用量（不在用的号快过期了会替它续一次）、实测 Claude 服务，要十几秒…", "d"), flush=True)
    print_checkup(full_checkup(store, offline))
    return 0


# --------------------------------------------------------------------------- 文件校验与手动更新

SUMS_FILE = "SHA256SUMS"  # 项目根目录的校验清单，scripts/gen-sums.py 生成，sha256sum -c / shasum -a 256 -c 也能直接用
UPDATE_CHECK_FILE = "update-check.json"  # 数据目录里存上次检查更新的结果，菜单栏和面板据它显示“更新（N 个新改动）”
FETCH_TIMEOUT = 60
SERVE_UNIT = "cam-serve.service"  # install.sh 在 Linux 上装的后台 cam serve（systemd 用户服务）
NOT_CHECKOUT = ("这份代码不是用 git 下载的（没有 .git 目录），没法用 cam update 更新。下载新版本的完整代码，解压后重新运行"
                "里面的安装脚本（macOS 双击“安装.command”，Linux 运行 bash install.sh，Windows 双击“安装.cmd”），"
                "cam 命令会改用新目录；账号数据在 ~/.claude-accounts，不受影响。")


MENUBAR_PLUGIN = "Claude 账号.1m.sh"  # SwiftBar 插件目录里的启动脚本（extras/swiftbar/install.sh 写的）
# 菜单栏图标：信号格、红绿灯（竖的三盏灯）、圆环（5 小时用了多少）、双环（外圈 5 小时、内圈 7 天）、两根小条（上 5 小时、下 7 天）、
# lampbadge（红绿灯 + 数字方块：右边上下两块写着 5 小时 % 和 7 天 %，只有 Mac 菜单栏有）；
# badge（数字方块：图标里上下写 5 小时 % 和 7 天 %）只有 Windows 托盘有，那边图标旁边不能写字。macOS 和 Windows 共用 prefs.menu_icon 这一项
ICON_STYLES = ("bars", "lamp", "ring", "rings", "twobar", "lampbadge", "badge")
# 菜单栏图标旁边写什么（prefs.menu_text，按这个顺序）：名字、5 小时 %、7 天 %、在回答的会话数。默认名字 + 5 小时
MENU_TEXT = ("name", "five", "seven", "sessions")
MENU_TEXT_DEFAULT = ("name", "five")


def menu_text_items(prefs):
    """prefs 里记的菜单栏文字项，按 MENU_TEXT 的顺序；没记过（或记的不是列表）就是默认的名字 + 5 小时，记了空列表就是只要图标。"""
    t = (prefs or {}).get("menu_text")
    if not isinstance(t, list):
        return list(MENU_TEXT_DEFAULT)
    return [k for k in MENU_TEXT if k in t]
MENU_MODES = ("classic", "stream")


def swiftbar_plugin_dir():
    """SwiftBar 的插件目录：测试用 CAM_SWIFTBAR_DIR 指到临时目录；macOS 上问 SwiftBar 的设置，没设过就是默认目录。"""
    d = os.environ.get("CAM_SWIFTBAR_DIR")
    if not d and IS_MAC:
        d = _run_text(["defaults", "read", "com.ameba.SwiftBar", "PluginDirectory"]).strip()
    return os.path.expanduser(d or "~/Library/Application Support/SwiftBar/Plugins")


def menubar_settings(store):
    """菜单栏小工具的设置，给卡片小面板和管理面板的“设置”页：装没装、动画模式（看启动脚本里有没有 streamable）、
    图标样式和图标旁边写什么（prefs.menu_icon、prefs.menu_text）。tray：这是 Windows，设置页显示“托盘图标”（只有样式能选）。"""
    path = os.path.join(swiftbar_plugin_dir(), MENUBAR_PLUGIN)
    installed = os.path.isfile(path)
    mode = None
    if installed:
        try:
            with open(path, encoding="utf-8") as f:
                mode = "stream" if "<swiftbar.type>streamable</swiftbar.type>" in f.read() else "classic"
        except OSError:
            mode = None
    prefs = store.load().get("prefs") or {}
    available = IS_MAC or bool(os.environ.get("CAM_SWIFTBAR_DIR"))
    tray = IS_WIN or os.environ.get("CAM_TRAY_TEST") == "1"  # Windows 托盘小工具：只有图标样式这一项（extras/windows-tray）
    icon = prefs.get("menu_icon")
    if icon == "lampbadge" and not available:
        icon = "lamp"  # 红绿灯 + 数字方块只有 Mac 菜单栏有；Windows 托盘的红绿灯本来就写着两行数字
    if icon not in ICON_STYLES or (icon == "badge" and (available or not tray)):
        icon = "bars" if available or not tray else "badge"  # 没选过：菜单栏默认信号格，Windows 托盘默认数字方块（以前的样子）
    return {"available": available, "tray": tray, "installed": installed, "mode": mode, "icon": icon, "text": menu_text_items(prefs),
            "confirm_switch": bool(prefs.get("confirm_switch")), "plugin": path,  # confirm_switch：卡片里点其它号先问一句再切
            "hooks": hooks_status()["installed"]}  # hooks：Claude Code 的钩子装没装（等你确认时三盏灯一起闪）


def save_menubar_settings(store, body):
    """改图标样式和旁边写什么（记到 prefs，插件下次渲染就换）、卡片的“切换前确认”开关（prefs）、改动画模式（重跑 extras/swiftbar/install.sh 改写启动脚本，再重开 SwiftBar）。"""
    if not isinstance(body, dict):
        raise CamError("请求体应为 JSON 对象")
    restarting = False
    if "hooks" in body:
        if not isinstance(body["hooks"], bool):
            raise CamError("hooks 只能是 true 或 false")
        hooks_install() if body["hooks"] else hooks_remove()
    if "confirm_switch" in body:
        if not isinstance(body["confirm_switch"], bool):
            raise CamError("confirm_switch 只能是 true 或 false")
        with store.lock():
            data = store.load()
            data.setdefault("prefs", {})["confirm_switch"] = body["confirm_switch"]
            store.save(data)
    if "icon" in body:
        if body["icon"] not in ICON_STYLES:
            raise CamError("图标样式只能是 bars（信号格）、lamp（红绿灯）、ring（圆环）、rings（双环）、twobar（两根小条）、"
                           "lampbadge（红绿灯 + 数字方块，Mac 菜单栏才有）或 badge（数字方块，Windows 托盘才有）")
        with store.lock():
            data = store.load()
            data.setdefault("prefs", {})["menu_icon"] = body["icon"]
            store.save(data)
    if "text" in body:
        t = body["text"]
        if not isinstance(t, list) or any(k not in MENU_TEXT for k in t):
            raise CamError("菜单栏文字只能从 name（名字）、five（5 小时）、seven（7 天）、sessions（在回答的会话数）里选，可以一个都不选")
        with store.lock():
            data = store.load()
            data.setdefault("prefs", {})["menu_text"] = [k for k in MENU_TEXT if k in t]
            store.save(data)
    if "mode" in body:
        if body["mode"] not in MENU_MODES:
            raise CamError("动画模式只能是 classic（经典）或 stream（流式）")
        cur = menubar_settings(store)
        if not cur["installed"]:
            raise CamError("还没装菜单栏小工具（bash extras/swiftbar/install.sh）")  # 不然安装脚本会去装 SwiftBar
        if cur["mode"] != body["mode"]:
            script = os.path.join(code_root(), "extras", "swiftbar", "install.sh")
            env = dict(os.environ, CAM_PYTHON=sys.executable)  # 插件继续用现在这个 python，不让脚本在 SwiftBar 的短 PATH 里重找
            try:
                r = subprocess.run(["bash", script, f"--{body['mode']}"], capture_output=True, text=True, timeout=180, env=env)
            except (OSError, subprocess.SubprocessError) as e:
                raise CamError(f"改启动脚本失败：{e}")
            if r.returncode != 0:
                raise CamError("改启动脚本失败：" + (r.stderr or r.stdout).strip()[-300:])
            if IS_MAC:  # SwiftBar 只在加载插件时看类型：退出再打开；放到独立进程里，不跟着本进程走
                subprocess.Popen(["bash", "-c", "sleep 1; osascript -e 'quit app \"SwiftBar\"'; sleep 1; open -a SwiftBar"],
                                 start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            restarting = True
    return {"ok": True, "restarting": restarting, **menubar_settings(store)}


# 退出 SwiftBar 再打开：先正常结束（SIGTERM），5 秒还没退就强制结束，再打开。流式插件在 SwiftBar 关掉后写不出去就自己退出
SWIFTBAR_RESTART = ("sleep 0.5; killall SwiftBar 2>/dev/null; "
                    "i=0; while pgrep -xq SwiftBar && [ $i -lt 20 ]; do sleep 0.25; i=$((i+1)); done; "
                    "pgrep -xq SwiftBar && killall -9 SwiftBar 2>/dev/null; sleep 0.5; open -a SwiftBar")
HOTKEY_SIGNS = {"CTRL": "⌃", "CONTROL": "⌃", "OPTION": "⌥", "ALT": "⌥", "SHIFT": "⇧", "CMD": "⌘", "COMMAND": "⌘"}
TRAY_LINK = "Claude 账号托盘.lnk"  # Windows“启动”文件夹里的快捷方式（install.ps1 放的）：登录后自动运行托盘小工具


def swiftbar_running():
    try:
        return subprocess.run(["pgrep", "-xq", "SwiftBar"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def restart_swiftbar():
    """退出 SwiftBar 再打开，插件跟着重新起。在新的会话里跑（start_new_session）：SwiftBar 退出、终端关掉都不会把它带走。"""
    subprocess.Popen(["/bin/sh", "-c", SWIFTBAR_RESTART], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


def menubar_hotkey(plugin):
    """打开菜单的全局快捷键，写成 ⌃⌥⌘C 这样；不注册（启动脚本里设成空的）是 ""。
    前缀默认 CTRL+OPTION+CMD，启动脚本里 export CAM_MENU_HOTKEY=… 改过就用改过的（最后一行算数）。"""
    prefix = "CTRL+OPTION+CMD"
    try:
        with open(plugin, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"\s*export\s+CAM_MENU_HOTKEY=(.*)$", line)
                if m:
                    prefix = m.group(1).split("#")[0].strip().strip("'\"")
    except (OSError, ValueError):
        pass
    if not prefix:
        return ""
    return "".join(HOTKEY_SIGNS.get(k.strip().upper(), k.strip() + "+") for k in prefix.split("+") if k.strip()) + "C"


def tray_script():
    return os.path.join(code_root(), "extras", "windows-tray", "cam-tray.ps1")


def tray_pids():
    """正在运行的 Windows 托盘小工具的 pid：命令行里带 cam-tray.ps1 的 PowerShell（和 install.ps1 的认法一样）。查不出来抛 OSError。"""
    return [pid for pid, _path, name, cmdline, _t in windows_processes()
            if name.lower() in ("powershell.exe", "pwsh.exe") and "cam-tray.ps1" in cmdline.lower()]


def start_tray():
    """起 Windows 托盘小工具，和 install.ps1 放进“启动”文件夹的那条一样：conhost --headless 在后台跑 Windows PowerShell，
    不弹窗口。已经有一个在运行时，新起的这个自己退出（cam-tray.ps1 里“只许一个在运行”的锁），不会多出一个图标。"""
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
    cmd = [os.path.join(windir, "System32", "conhost.exe"), "--headless",
           os.path.join(windir, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
           "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", tray_script()]
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                     creationflags=BG_FLAGS)


def cmd_menubar(args):
    """cam menubar（也可以写 cam tray）：把菜单栏小工具（macOS）/ 托盘小工具（Windows）叫出来。
    没在运行就打开；在运行就让它马上重画一次；--restart 是退出再打开（显示不对、点了没反应时用）。"""
    restart = bool(getattr(args, "restart", False))
    if IS_WIN:
        if not os.path.isfile(tray_script()):
            raise CamError(f"找不到托盘小工具的脚本：{tray_script()}", advice="重新下载完整的代码，再运行里面的“安装.cmd”")
        if restart:
            try:
                pids = tray_pids()
            except OSError as e:
                raise CamError(f"没查出托盘小工具在不在运行（{e}），没有重启", advice="在托盘图标的右键菜单最下面点“重启托盘小工具”")
            for pid in pids:
                try:
                    subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=15, **NO_WINDOW)
                except (OSError, subprocess.SubprocessError):
                    pass
            for _ in range(10):  # 等它真的退出、放开“只许一个在运行”的锁，新的才起得来
                try:
                    if not tray_pids():
                        break
                except OSError:
                    break
                time.sleep(0.3)
        try:
            start_tray()
        except OSError as e:
            raise CamError(f"托盘小工具没起来：{e}")
        print("已重启托盘小工具" if restart else "已启动托盘小工具（已经在运行的话不会多开一个）")
        print("图标在任务栏右下角，没看到就点一下那个向上的小箭头。左键点是卡片，右键是菜单")
        startup = os.path.join(os.environ.get("APPDATA") or "", "Microsoft", "Windows", "Start Menu", "Programs", "Startup", TRAY_LINK)
        if os.environ.get("APPDATA") and not os.path.isfile(startup):
            print(color("这次是手动启动的：没有放进“启动”文件夹，下次登录 Windows 不会自己运行。要它自己运行，重新运行一次“安装.cmd”", "d"))
        return 0
    if not IS_MAC:
        raise CamError("这台电脑上没有菜单栏小工具：只有 macOS（菜单栏）和 Windows（托盘）有", advice="cam panel 在浏览器打开管理面板")
    plugin = os.path.join(swiftbar_plugin_dir(), MENUBAR_PLUGIN)
    installer = "bash " + shlex.quote(os.path.join(code_root(), "extras", "swiftbar", "install.sh"))
    if not os.path.isfile(plugin):
        raise CamError("还没装菜单栏小工具", advice=installer)
    running = swiftbar_running()
    if restart and running:
        try:
            restart_swiftbar()
        except OSError as e:
            raise CamError(f"没能重启菜单栏小工具：{e}")
        print("正在重启菜单栏小工具（退出 SwiftBar 再打开），几秒后图标回到菜单栏")
        return 0
    try:
        if running:  # 让插件马上重画一次；不用 open -a：对着已经开着的 SwiftBar 再开一次没有用处
            subprocess.run(["open", "-g", "swiftbar://refreshallplugins"], capture_output=True, timeout=20)
            print("菜单栏小工具已经在运行，刷新了一下")
        else:
            r = subprocess.run(["open", "-a", "SwiftBar"], capture_output=True, timeout=20)
            if r.returncode != 0:
                raise CamError("没能打开 SwiftBar：" + (decode_output(r.stderr).strip() or f"open 退出码 {r.returncode}"),
                               advice=f"重新装一次：{installer}")
            print("已打开菜单栏小工具（SwiftBar）")
    except (OSError, subprocess.SubprocessError) as e:
        raise CamError(f"没能打开 SwiftBar：{e}")
    key = menubar_hotkey(plugin)
    print("图标在屏幕右上角的菜单栏里。左键点是卡片，右键是菜单" + (f"；在任何应用里按 {key} 打开菜单" if key else ""))
    return 0


def code_root():
    """cam.py 所在的项目目录（scripts 的上一级）。install.sh 装的 cam 命令、菜单栏插件、cam serve 用的都是这份代码。"""
    return os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_sums(root=None):
    """按项目根目录的 SHA256SUMS 逐个核对文件。

    返回 (核对了几个文件, [对不上的文件和原因])。只核对清单里列出的文件，多出来的不管；没有 SHA256SUMS 抛 CamError。
    """
    root = root or code_root()
    try:
        with open(os.path.join(root, SUMS_FILE), "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        raise CamError(f"没找到 {SUMS_FILE}，没法校验。代码可能不完整，重新下载一份")
    n, bad = 0, []
    for line in lines:
        if not line.strip():
            continue
        m = re.match(r"([0-9a-fA-F]{64}) [ *](.+)$", line)
        parts = m.group(2).split("/") if m else []
        if not m or not parts[0] or ":" in parts[0] or ".." in parts or "\\" in m.group(2):  # 只认项目里的相对路径
            bad.append(f"{SUMS_FILE} 里有一行看不懂：{line[:80]}")
            continue
        n += 1
        try:
            same = file_sha256(os.path.join(root, *parts)) == m.group(1).lower()
        except FileNotFoundError:
            bad.append(f"{m.group(2)}（缺少这个文件）")
            continue
        except OSError as e:
            bad.append(f"{m.group(2)}（读不了：{e.strerror or e}）")
            continue
        if not same:
            bad.append(f"{m.group(2)}（内容不一致）")
    return n, bad


# 后面跟账号名的子命令：Tab 补全时补账号名
ACCOUNT_ARG_CMDS = ("switch", "use", "open", "set", "rm", "remove", "diag", "identify", "appeal")


def print_account_names():
    """每行一个账号名（没起名的用邮箱），给 Tab 补全用。只读，不导入、不联网；读不了就什么都不输出。"""
    try:
        data = read_json(os.path.join(cam_home(), "accounts.json"), {}) or {}
    except Exception:  # noqa: BLE001
        return 0
    for a in data.get("accounts") or []:
        name = a.get("label") or a.get("email")
        if name and "\n" not in name:
            print(name)
    return 0


def completion_script(shell, cmds):
    """Tab 补全脚本：第一个词补子命令，switch / open / set 这些后面补账号名（来自 cam _names）。"""
    words = " ".join(cmds)
    acc = " ".join(ACCOUNT_ARG_CMDS)
    if shell == "bash":
        return f"""# cam 的 Tab 补全：在 ~/.bashrc 里加一行  eval "$(cam completion bash)"
_cam_complete() {{
  local cur="${{COMP_WORDS[COMP_CWORD]}}"
  if [ "$COMP_CWORD" -eq 1 ]; then
    COMPREPLY=( $(compgen -W "{words}" -- "$cur") )
    return
  fi
  case " {acc} " in
    *" ${{COMP_WORDS[1]}} "*)
      if [ "$COMP_CWORD" -eq 2 ]; then
        local IFS=$'\\n'
        COMPREPLY=( $(compgen -W "$(cam _names 2>/dev/null)" -- "$cur") )
      fi ;;
  esac
}}
complete -o default -F _cam_complete cam"""
    if shell == "zsh":
        return f"""# cam 的 Tab 补全：在 ~/.zshrc 里加一行  source <(cam completion zsh)
_cam_complete() {{
  if (( CURRENT == 2 )); then
    compadd -- {words}
  elif (( CURRENT == 3 )) && [[ " {acc} " == *" ${{words[2]}} "* ]]; then
    compadd -- ${{(f)"$(cam _names 2>/dev/null)"}}
  else
    _files
  fi
}}
autoload -Uz compinit 2>/dev/null
(( $+functions[compdef] )) || compinit
compdef _cam_complete cam"""
    return f"""# cam 的 Tab 补全：在 PowerShell 的 $PROFILE 里加一行  cam completion powershell | Out-String | Invoke-Expression
Register-ArgumentCompleter -Native -CommandName cam -ScriptBlock {{
  param($wordToComplete, $commandAst, $cursorPosition)
  $words = @($commandAst.CommandElements | ForEach-Object {{ $_.ToString() }})
  $n = $words.Count
  if ($wordToComplete -ne '') {{ $n = $n - 1 }}
  if ($n -le 1) {{
    $list = '{words}' -split ' '
  }} elseif ($n -eq 2 -and (' {acc} ' -like "* $($words[1]) *")) {{
    $list = @(cam _names 2>$null)
  }} else {{
    return
  }}
  $list | Where-Object {{ $_ -like "$wordToComplete*" }} | ForEach-Object {{
    [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_)
  }}
}}"""


def cmd_verify():
    n, bad = verify_sums()
    if bad:
        print(color(f"✗ 有 {len(bad)} 个文件和 {SUMS_FILE} 对不上：", "r"))
        for b in bad:
            print(f"    {b}")
        print("  代码不完整或被改过：重新下载一份完整的代码。确认是你自己改的，在项目目录运行 python3 scripts/gen-sums.py 重新生成")
        return 1
    print(color("✓", "g") + f" {n} 个文件都和 {SUMS_FILE} 一致")
    return 0


def brief(text, last=False):
    """报错里最有用的一行：git 的看开头（ssh / fatal 那行），Python 的看最后一行（异常类型和说明）。"""
    lines = [l.strip() for l in (text or "").splitlines() if l.strip() and not l.strip().startswith("hint:")]
    if not lines:
        return "没有输出"
    return (lines[-1] if last else lines[0])[:300]


def git(root, *args, timeout=30):
    """在代码目录里跑 git。不弹账号密码输入（没有终端时直接失败），超时抛 CamError。"""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        return subprocess.run(["git", "-C", root, "-c", "core.quotepath=false", *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, env=env, stdin=subprocess.DEVNULL,
                              **NO_WINDOW)
    except OSError:
        raise CamError("没找到 git 命令，先安装 git 再试")
    except subprocess.TimeoutExpired:
        raise CamError(f"git {args[0]} 超过 {timeout} 秒没完成，检查网络后重试")


FETCH_TRIES, FETCH_RETRY_WAIT = 3, 3  # 连代码仓库偶尔会失败（网络抖一下）：隔几秒再试，一共试 3 次；超时的最多试 2 次（每次就要等一分钟）
# 网络问题（值得重试）：域名解析不了、连不上、被重置、TLS 握手失败、传到一半断了
FETCH_NET_ERRORS = ("could not resolve", "failed to connect", "couldn't connect", "connection timed out", "connection reset",
                    "connection refused", "operation timed out", "unable to access", "ssl", "tls", "gnutls", "schannel",
                    "early eof", "rpc failed", "recv failure", "remote end hung up", "network is unreachable",
                    "could not read from remote repository")
FETCH_AUTH_ERRORS = ("authentication failed", "permission denied", "could not read username", "repository not found",
                     "terminal prompts disabled", "host key verification failed")


def remote_host(root, upstream):
    """上游分支（origin/main）对应的远程仓库在哪台主机：https://github.com/… 或 git@github.com:… 都取出 github.com。"""
    url = git_out(root, "remote", "get-url", (upstream or "origin").split("/", 1)[0]) if upstream else ""
    if "://" in url:
        return urllib.parse.urlparse(url).hostname or url
    m = re.match(r"(?:[^@/]+@)?([^:/]+):", url)
    return m.group(1) if m else (url or "代码仓库")


def git_fetch(root, upstream=None):
    """git fetch，网络问题时隔几秒重试（一共 FETCH_TRIES 次，超时的最多 2 次）。都不行抛 CamError，说清是连不上、超时还是要登录、该怎么办。"""
    last, kind, timeouts = "", "other", 0
    for i in range(FETCH_TRIES):
        if i:
            time.sleep(FETCH_RETRY_WAIT * i)
        try:
            r = git(root, "fetch", "--quiet", timeout=FETCH_TIMEOUT)
        except CamError as e:
            if "没找到 git" in str(e):
                raise
            kind, timeouts = "timeout", timeouts + 1
            if timeouts >= 2:
                break
            continue
        if r.returncode == 0:
            return i + 1
        last = r.stderr or r.stdout
        low = last.lower()
        kind = "auth" if any(w in low for w in FETCH_AUTH_ERRORS) else "net" if any(w in low for w in FETCH_NET_ERRORS) else "other"
        if kind != "net":  # 要登录、仓库不对这类重试也没用
            break
    host = remote_host(root, upstream)
    tries = f"试了 {i + 1} 次"
    if kind == "timeout":
        raise CamError(f"连 {host} 一直超时（{tries}，每次等 {FETCH_TIMEOUT} 秒）：网络太慢或者连不上。稍后再试；"
                       f"一直不行的话，看看这台电脑的浏览器能不能打开 {host}")
    if kind == "net":
        raise CamError(f"连不上 {host}（{tries}）：{brief(last)}。多半是网络抖了一下，稍后再试；一直不行的话，看看这台电脑的浏览器能不能打开 {host}")
    if kind == "auth":
        raise CamError(f"{host} 上的代码仓库要登录才能拉（{brief(last)}）：在代码目录 {root} 里运行一次 git fetch，按提示登录好再试")
    raise CamError(f"git fetch 失败：{brief(last)}")


def git_out(root, *args, timeout=30):
    r = git(root, *args, timeout=timeout)
    if r.returncode != 0:
        raise CamError(f"git {args[0]} 失败：{brief(r.stderr or r.stdout)}")
    return r.stdout.rstrip()


def is_git_checkout(root):
    """root 是不是一个 git 仓库的根目录（git clone 下来的代码）。下载的压缩包没有 .git，不算。"""
    if not os.path.exists(os.path.join(root, ".git")):
        return False
    r = git(root, "rev-parse", "--show-toplevel")
    return r.returncode == 0 and os.path.normcase(os.path.realpath(r.stdout.strip())) == os.path.normcase(os.path.realpath(root))


def local_changes(root):
    """代码目录里没提交的改动，git status 的格式。只看 git 管理的文件：新建的文件不影响快进，也不会被退回时删掉。"""
    return [l for l in git_out(root, "status", "--porcelain", "--untracked-files=no").splitlines() if l.strip()]


def update_state_path():
    return os.path.join(cam_home(), UPDATE_CHECK_FILE)


def save_update_check(res):
    try:
        write_json_atomic(update_state_path(), res)
    except OSError:
        pass
    return res


def saved_update_check(root=None):
    """上次检查更新的结果，不联网。代码已经不是检查时那个版本（比如自己 git pull 过）时，不再说“有新改动”。"""
    root = root or code_root()
    try:
        res = read_json(update_state_path(), None)
    except CamError:
        return None
    if not isinstance(res, dict) or res.get("root") != root:
        return None
    if res.get("behind"):
        try:
            head = git_out(root, "rev-parse", "HEAD")
        except CamError:
            head = None
        if head != res.get("head"):
            res = dict(res, behind=0, commits=[], stale=True, message="代码在检查之后变过了，重新检查一下")
    return res


def update_check(root=None):
    """联网检查有没有新版本（git fetch，最多等 FETCH_TIMEOUT 秒），只看不改。

    返回并保存 {"checkout", "upstream", "head", "behind", "ahead", "commits": [{"hash", "date", "subject"}], "dirty", "message"}。
    不是 git 仓库时 checkout=False，message 说明怎么换新版本；没有上游、fetch 失败抛 CamError。
    """
    root = root or code_root()
    res = {"checked_at": now_iso(), "version": VERSION, "root": root, "checkout": False, "behind": 0, "ahead": 0,
           "commits": [], "dirty": []}
    if not is_git_checkout(root):
        res["message"] = NOT_CHECKOUT
        return save_update_check(res)
    res["checkout"] = True
    r = git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if r.returncode != 0:
        raise CamError("当前分支没有对应的远程分支，没法检查更新。在代码目录运行 git branch -u origin/main 设好后再试")
    res["upstream"] = r.stdout.strip()
    git_fetch(root, res["upstream"])
    res["head"] = git_out(root, "rev-parse", "HEAD")
    res["behind"] = int(git_out(root, "rev-list", "--count", "HEAD..@{u}") or 0)
    res["ahead"] = int(git_out(root, "rev-list", "--count", "@{u}..HEAD") or 0)
    log = git_out(root, "log", "-n", "50", "--format=%h%x1f%cI%x1f%s", "HEAD..@{u}")
    res["commits"] = [dict(zip(("hash", "date", "subject"), l.split("\x1f", 2))) for l in log.splitlines() if l]
    res["dirty"] = local_changes(root)
    if not res["behind"]:
        res["message"] = f"已经是最新版本（{res['upstream']}，{res['head'][:7]}）"
    elif res["ahead"]:
        res["message"] = (f"有 {res['behind']} 个新改动，但本地有 {res['ahead']} 个提交不在 {res['upstream']} 上，没法直接快进。"
                          "在代码目录自己合并（git pull --rebase）")
    elif res["dirty"]:
        res["message"] = f"有 {res['behind']} 个新改动；代码目录里有没提交的改动，先提交或撤销才能更新"
    else:
        res["message"] = f"有 {res['behind']} 个新改动可以更新"
    return save_update_check(res)


def update_self_check(root):
    """更新后的自检，不碰真实数据。返回没通过的原因，通过返回 None。

    1. 文件和 SHA256SUMS 一致；2. scripts/*.py 都能编译；3. 用临时的 HOME、数据目录、Claude 配置目录跑 cam --help 和 cam ls。
    """
    try:
        _, bad = verify_sums(root)
    except CamError as e:
        return str(e)
    if bad:
        return f"{len(bad)} 个文件和 {SUMS_FILE} 对不上：" + "、".join(bad[:5]) + ("…" if len(bad) > 5 else "")
    for path in sorted(glob.glob(os.path.join(root, "scripts", "*.py"))):
        try:
            with open(path, "rb") as f, warnings.catch_warnings():
                warnings.simplefilter("ignore")  # 只看编不编得过；新版 Python 对旧写法的提醒（SyntaxWarning）别打到终端上像出错
                compile(f.read(), path, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as e:
            return f"scripts/{os.path.basename(path)} 编译不过：{e}"
    tmp = tempfile.mkdtemp(prefix="cam-selfcheck-")
    try:
        env = dict(os.environ, HOME=tmp, USERPROFILE=tmp, CAM_HOME=os.path.join(tmp, "cam"),
                   CLAUDE_CONFIG_DIR=os.path.join(tmp, "claude"), CAM_NO_KEYCHAIN="1", CAM_NO_NOTIFY="1",
                   CAM_NO_BG_CHECK="1", NO_COLOR="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        for args in (["--help"], ["ls"]):
            shown = "cam " + " ".join(args)
            try:
                r = subprocess.run([sys.executable, os.path.join(root, "scripts", "cam.py"), *args], env=env, cwd=tmp,
                                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                                   stdin=subprocess.DEVNULL, **NO_WINDOW)
            except (OSError, subprocess.SubprocessError) as e:
                return f"{shown} 没能运行：{e}"
            if r.returncode != 0:
                return f"{shown} 出错（退出码 {r.returncode}）：{brief(r.stderr or r.stdout, last=True)}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return None


def serve_unit_file():
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home(), ".config"), "systemd", "user", SERVE_UNIT)


def restart_serve_service(later=False):
    """重启 install.sh 装的后台 cam serve，让它用上新代码。没在运行就不动它。

    later=True：发起更新的可能就是这个服务自己（面板里点的更新）。是它自己就不用 systemd 重启，它看到代码换了会自己用新代码重启
    （watch_code）；不是它（比如 cam panel 另开的一个），先把结果返回给页面，一秒后再请 systemd 重启那个。
    """
    env = dict(os.environ)  # 延后执行时也用现在的环境

    def run(*args, timeout=30):
        try:
            return subprocess.run(["systemctl", "--user", *args], capture_output=True, timeout=timeout, env=env).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    if not run("is-active", "--quiet", SERVE_UNIT, timeout=10):
        return "后台的 cam serve 服务没在运行，下次启动时就是新版本"
    if later:
        if code_watch_on() and serve_unit_pid() == os.getpid():
            return "后台的 cam serve 服务几秒内自己用新版本重启，页面跟着自动刷新"
        threading.Timer(1.0, run, ("--no-block", "try-restart", SERVE_UNIT)).start()
        return "后台的 cam serve 服务马上重启，开着的页面几秒后自动刷新"
    if run("try-restart", SERVE_UNIT):
        return "已重启后台的 cam serve 服务"
    return f"后台的 cam serve 服务没能重启，手动运行 systemctl --user restart {SERVE_UNIT}"


def serve_unit_pid():
    """systemd 里 cam-serve.service 的主进程号，看不出来是 None。"""
    try:
        r = subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value", SERVE_UNIT],
                           capture_output=True, text=True, timeout=10)
        return int(r.stdout.strip() or 0) or None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def update_restart_notes(later=False):
    """更新后哪些正在运行的东西要重开才用上新版本。"""
    notes = []
    if not IS_WIN and not IS_MAC and os.path.exists(serve_unit_file()) and shutil.which("systemctl"):
        notes.append(restart_serve_service(later))
    if IS_MAC:
        notes.append("菜单栏小工具下次刷新（一分钟内）就是新版本")
    notes.append("开着的 cam serve（面板、托盘 / 菜单栏卡片用的）几秒内自己换成新版本，开着的页面跟着自动刷新")
    notes.append("桌面版是单独的安装包，不跟着更新，要更新就重新编译安装")
    return notes


def apply_update(root=None, restart_later=False):
    """cam update：快进到远程分支的最新版本，自检通过才算数，不通过就退回原来的版本。

    只在代码目录没有未提交的改动时才动手，所以退回用 git reset --hard 不会丢东西。不碰数据目录。
    同一时间只让一个更新在跑（命令行、菜单栏、面板都可能发起）。
    """
    root = root or code_root()
    lease = FileLock(os.path.join(cam_home(), "update.lock"))
    if not lease.try_acquire():
        raise CamError("另一个更新正在进行，稍后再试")
    try:
        return _apply_update(root, restart_later)
    finally:
        lease.release()


def _apply_update(root, restart_later):
    if not is_git_checkout(root):
        raise CamError(NOT_CHECKOUT)
    dirty = local_changes(root)
    if dirty:
        raise CamError("代码目录里有没提交的改动，没有更新，什么都没改：\n    " + "\n    ".join(dirty[:20])
                       + ("\n    …" if len(dirty) > 20 else "")
                       + f"\n  先在 {root} 里提交或撤销这些改动（git stash 可以先收起来），再更新")
    res = update_check(root)
    if not res["behind"]:
        return dict(res, updated=False, restart=[])
    if res["ahead"]:
        raise CamError(res["message"] + "。什么都没改")
    old = res["head"]
    r = git(root, "merge", "--ff-only", "--quiet", "@{u}", timeout=120)
    if r.returncode != 0:
        raise CamError(f"快进合并没成功，什么都没改：{brief(r.stderr or r.stdout)}")
    problem = update_self_check(root)
    if problem:
        r = git(root, "reset", "--hard", "--quiet", old)
        if r.returncode != 0:
            raise CamError(f"更新后自检没过（{problem}），退回原来的版本也失败了：{brief(r.stderr)}。"
                           f"在 {root} 里运行 git reset --hard {old[:12]} 手动退回")
        save_update_check(dict(res, failed=problem))
        raise CamError(f"更新后自检没过，已经退回原来的版本：{problem}")
    new = git_out(root, "rev-parse", "HEAD")
    save_update_check(dict(res, checked_at=now_iso(), head=new, behind=0, commits=[],
                           message=f"已经是最新版本（{res['upstream']}，{new[:7]}）"))
    return dict(res, updated=True, old=old, new=new, restart=update_restart_notes(restart_later),
                message=f"已更新到 {new[:7]}（原来是 {old[:7]}），{res['behind']} 个新改动，自检通过")


def print_commits(res):
    for c in res["commits"]:
        print(f"    {color(c['hash'], 'c')} {c['date'][:10]}  {c['subject']}")
    if res["behind"] > len(res["commits"]):
        print(f"    …还有 {res['behind'] - len(res['commits'])} 个")


def cmd_update(args):
    """cam update [--check] [--json]。只在用户运行时联网，从不自动更新。"""
    if args.json:
        try:
            res = update_check() if args.check else apply_update()
        except CamError as e:
            print(json.dumps({"error": str(e)}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["checkout"] else 1
    print(color("正在检查更新（git fetch）…", "d"), flush=True)
    res = update_check() if args.check else apply_update()
    if not res["checkout"]:
        print(res["message"])
        return 1
    if not res["behind"]:
        print(color("✓", "g") + f" {res['message']}")
    elif args.check:
        print(f"{res['upstream']} 上有 {res['behind']} 个新改动：")
        print_commits(res)
        print(color(res["message"], "y") if res["ahead"] or res["dirty"]
              else "运行 cam update 更新（只做快进；更新后自检没过会自动退回原来的版本）")
    else:
        print(color("✓", "g") + f" {res['message']}。这次的改动：")
        print_commits(res)
        for note in res["restart"]:
            print(color(f"  · {note}", "d"))
    return 0


def cmd_vault(store, args):
    state = vault_route(store, "GET", ["vault"])
    if args.vault_cmd == "setup":
        password = getpass.getpass("设置本地账号库主密码（至少 8 字符）：")
        if password != getpass.getpass("再次输入主密码："):
            raise CamError("两次主密码不一致")
        vault_route(store, "POST", ["vault", "setup"], {"master_password": password})
        print("本地账号库已创建，密码和邮箱授权将加密保存。")
        return
    if not state["initialized"]:
        raise CamError("先运行 cam vault setup 创建本地账号库")
    if not state["unlocked"]:
        state = vault_route(store, "POST", ["vault", "unlock"], {"master_password": getpass.getpass("账号库主密码：")})
    if args.cmd == "mail":
        if args.mail_cmd == "read":
            body = {"since": args.since} if args.since else {}
            if args.all:
                body["all"] = True
                body.setdefault("since", (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)).isoformat())
            result = vault_route(store, "POST", ["vault", "entries", args.entry, "messages"], body)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.mail_cmd == "show":
            result = vault_route(store, "POST", ["vault", "entries", args.entry, "message"], {"id": args.message})
            print(f"{result.get('subject') or '（无标题）'}\n{result.get('sender_name') or ''} <{result.get('sender')}>  {result.get('received_at') or ''}\n")
            print(result.get("text") or "（这封信只有网页格式，到面板里点开看）")
        else:
            result = vault_route(store, "POST", ["vault", "entries", args.entry, "connect"])
            print("请在本机系统浏览器打开此地址完成邮箱授权：\n" + result["authorization_url"])
            if args.open_browser:
                open_external_url(result["authorization_url"])
            while True:
                status = vault_route(store, "GET", ["vault", "oauth", result["job_id"]])
                if status["status"] != "pending":
                    if status["status"] == "error":
                        raise CamError(status.get("message") or "邮箱授权未完成")
                    print(status.get("message") or "邮箱已连接")
                    break
                time.sleep(0.5)
        return
    if args.vault_cmd in (None, "ls"):
        for entry in state["entries"]:
            print(f"{entry['id']}  {entry['label']}  {entry['email']}  [{entry['provider']}]" + (" 已连接" if entry["connected"] else ""))
        if not state["entries"]:
            print("账号库还没有条目，可在管理界面的“账号库与邮箱”里添加。")
    elif args.vault_cmd == "add":
        found = vault_route(store, "POST", ["vault", "detect"], {"email": args.email}) if args.provider == "auto" else None
        if found:
            args.provider = found["provider"]
            args.imap_host = args.imap_host or found["imap_host"]
            print(f"认出是 {found['name'] or '其它邮箱'}：{found['note']}")
        body = {"label": args.label or args.email, "email": args.email, "provider": args.provider,
                "account_id": find_account(store.load(), args.account)["id"] if args.account else None,
                "config": {"client_id": args.client_id or "", "tenant": args.tenant,
                           "imap_host": args.imap_host or "", "imap_port": args.imap_port,
                           "imap_username": args.username or args.email}}
        if args.provider in ("credential", "imap"):
            body["password"] = getpass.getpass("账号密码 / 邮箱应用专用密码（可留空）：")
        if args.provider == "gmail":
            body["client_secret"] = getpass.getpass("Google 桌面应用 client secret（可留空）：")
        result = vault_route(store, "POST", ["vault", "entries"], body)
        print("已加密保存。")
        for entry in result["entries"]:
            print(f"{entry['id']}  {entry['email']}  [{entry['provider']}]")
    elif args.vault_cmd == "rm":
        vault_route(store, "DELETE", ["vault", "entries", args.entry])
        print("已移除账号库条目，Claude 账号配置保持原样。")
    elif args.vault_cmd == "reveal":
        print(vault_route(store, "POST", ["vault", "entries", args.entry, "reveal"])["password"])


def main(argv=None):
    if os.name == "nt":  # Windows 上输出到管道时按系统代码页编码，英文系统（cp1252）遇到中文会直接报错；托盘和测试都按 UTF-8 读
        for stream in (sys.stdout, sys.stderr):
            if not stream.isatty() and hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="cam", description="Claude 多账号管理（脚本版）",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("identify", help="从已登录的 Claude 配置补全账号邮箱")
    s.add_argument("account")
    s = sub.add_parser("vault", help="本地加密账号库，密码通过隐藏输入读取")
    vsub = s.add_subparsers(dest="vault_cmd")
    vsub.add_parser("setup", help="创建账号库并设置主密码")
    vsub.add_parser("ls", help="解锁并列出账号库条目")
    v = vsub.add_parser("add", help="添加账号资料或邮箱连接")
    v.add_argument("--email", required=True)
    v.add_argument("--provider", choices=("auto", "credential", "gmail", "outlook", "imap"), default="credential",
                   help="auto：按邮箱后缀自动选收信方式和服务器")
    v.add_argument("--label")
    v.add_argument("--account", help="绑定已有的 Claude 账号")
    v.add_argument("--client-id")
    v.add_argument("--tenant", default="common")
    v.add_argument("--imap-host")
    v.add_argument("--imap-port", type=int, default=993)
    v.add_argument("--username")
    for name in ("rm", "reveal"):
        v = vsub.add_parser(name, help="移除条目" if name == "rm" else "明确显示已保存的账号密码")
        v.add_argument("entry")
    s = sub.add_parser("mail", help="授权邮箱或读取 Claude 登录验证码")
    msub = s.add_subparsers(dest="mail_cmd", required=True)
    m = msub.add_parser("connect", help="等待本机浏览器完成 Gmail / Outlook 授权")
    m.add_argument("entry")
    m.add_argument("--open-browser", action="store_true")
    m = msub.add_parser("read", help="只读获取近期 Claude 邮件（--all 看收件箱全部邮件）")
    m.add_argument("entry")
    m.add_argument("--since")
    m.add_argument("--all", action="store_true", help="收件箱里最近 7 天的全部邮件，不只 Claude 发的")
    m = msub.add_parser("show", help="看一封邮件的正文（编号来自 cam mail read）")
    m.add_argument("entry")
    m.add_argument("message")

    s = sub.add_parser("import", help="保存当前 Claude Code 登录的账号")
    s.add_argument("--label")
    s = sub.add_parser("login", help="登录另一个 Claude Code 账号并保存（先存好当前账号，再 claude auth login）；"
                                     "给的是已保存的号：重新登录它（登录约 30 天到期），现在在用的登录不动")
    s.add_argument("label", nargs="?", help="给新账号起的名字（可选）；已保存的号的名字、id 或邮箱：重新登录这个号")
    s.add_argument("--copy", action="store_true",
                   help="不问，只把登录地址复制到剪贴板：自己贴到想用的浏览器（或无痕窗口）里登录（在终端里直接回车也是这个）")
    s.add_argument("--browser", metavar="浏览器",
                   help="用哪个浏览器登录：chrome / edge / firefox / brave / chromium / safari，或浏览器程序的路径；"
                        "default 是默认浏览器。--copy 和它都不写的话，在终端里会问")
    s.add_argument("--private", action="store_true", help="和 --browser 一起用：开无痕（隐私）窗口登录")
    sub.add_parser("ls", aliases=["list"], help="列出账号（不联网）")
    s = sub.add_parser("usage", help="刷新用量并列出")
    s.add_argument("account", nargs="?")
    s = sub.add_parser("switch", aliases=["use"], help="切换 Claude Code 账号")
    s.add_argument("account", nargs="?")
    s.add_argument("-y", "--yes", "--now", action="store_true",
                   help="有 claude 正在运行时也不再确认，直接切（不加时：终端里会问；没有终端时登记成等它们退出后再切）")
    s.add_argument("-w", "--wait", action="store_true", help="有 claude 正在运行时等它们都退出后再切（本命令会一直等）")
    s.add_argument("--cancel-wait", action="store_true", help="取消登记中的等待切换")
    sub.add_parser("current", aliases=["whoami"], help="显示当前 Claude Code 账号")
    s = sub.add_parser("add-web", help="添加网页版账号")
    s.add_argument("--label", required=True)
    s.add_argument("--email")
    s.add_argument("--session-key", help="可选，claude.ai 的 sessionKey Cookie，用于自动获取用量")
    s.add_argument("--app", action="store_true", help="以独立应用窗口打开")
    s = sub.add_parser("add-desktop", help="添加 Claude 桌面版账号（每个号一份登录，第一次点一次邮箱）")
    s.add_argument("--label", required=True)
    s.add_argument("--email")
    s.add_argument("--current", action="store_true", help="绑定这台电脑上已经登录的 Claude 桌面版（只适合第一个号）")
    s = sub.add_parser("open", help="打开网页版窗口，或切换 Claude 桌面版账号")
    s.add_argument("account")
    s = sub.add_parser("add-api", help="添加 API Key 账号")
    s.add_argument("--label", required=True)
    s.add_argument("--key")
    s.add_argument("--admin-key")
    s = sub.add_parser("set", help="手动补齐账号信息")
    s.add_argument("account")
    s.add_argument("--label")
    s.add_argument("--plan")
    s.add_argument("--expires", help="到期/续费日 YYYY-MM-DD，传空字符串清除")
    s.add_argument("--auto-renew", action="store_true")
    s.add_argument("--no-auto-renew", action="store_true")
    s.add_argument("--cycle", choices=["monthly", "yearly"])
    s.add_argument("--price")
    s.add_argument("--note")
    s.add_argument("--session-key")
    s.add_argument("--api-key")
    s.add_argument("--admin-key")
    s = sub.add_parser("rm", aliases=["remove"], help="删除账号（凭据移入备份）")
    s.add_argument("account")
    s.add_argument("--logout", action="store_true",
                   help="这个号是 Claude Code 当前登录的号时：退出它的登录并移除（不用先切到别的号；号已经用不了、切不走时用）")
    s = sub.add_parser("local", help="本地 Claude Code token 消耗统计")
    s.add_argument("--days", type=int, default=7)
    s = sub.add_parser("diag", help="一个账号的诊断报告：现在的问题、出问题时的现场（出口 IP、环境）、用过的出口、当前环境，不含密钥")
    s.add_argument("account", help="账号名字、序号或邮箱")
    s.add_argument("--json", action="store_true", help="输出 JSON 而不是 Markdown")
    s.add_argument("--out", help="存成文件")
    s = sub.add_parser("desktop", help="Claude 桌面版：卸载（先列出要动什么再确认；数据搬到备份，能搬回来）")
    dsub = s.add_subparsers(dest="desktop_cmd")
    d = dsub.add_parser("uninstall", help="卸载这台电脑上的 Claude 桌面版（Claude Code 命令行不动）；macOS 和 Windows")
    d.add_argument("--apply", "-y", "--yes", dest="apply", action="store_true", help="不问，直接做")
    d.add_argument("--keep-data", action="store_true", help="只卸程序，数据（登录、MCP 配置）和缓存都不动")
    d.add_argument("--keychain", action="store_true", help="macOS：连钥匙串里的“Claude Safe Storage”一起删（cam 里各账号的桌面版登录可能要重新登录）")
    d.add_argument("--undo", action="store_true", help="把最近一次卸载时搬走的数据搬回原处")
    d.add_argument("--drop-backups", action="store_true", help="把卸载时搬走的数据备份删掉（删了搬不回来）")
    d.add_argument("--json", action="store_true", help="只输出要动什么（JSON），不做")
    s = sub.add_parser("appeal", help="申诉怎么写：把 claude.ai/restricted 申诉表两格的英文写好（带中文意思），只打印，不替你提交")
    s.add_argument("account", help="账号名字、序号或邮箱")
    s.add_argument("--purpose", choices=[k for k, _, _ in APPEAL_PURPOSES], help="用途：" + "、".join(f"{k}（{zh}）" for k, _, zh in APPEAL_PURPOSES))
    s.add_argument("--task", action="append", choices=[k for k, _, _ in APPEAL_TASKS], metavar="做什么",
                   help="主要做什么，可以给几次：" + "、".join(f"{k}（{zh}）" for k, _, zh in APPEAL_TASKS))
    s.add_argument("--fact", action="append", choices=[k for k, _, _ in APPEAL_FACTS], metavar="情况",
                   help="符合实际才加，可以给几次：" + "、".join(f"{k}（{zh.rstrip('。')}）" for k, _, zh in APPEAL_FACTS))
    s.add_argument("--note", help="自己补的一句，原样放进第 2 格（最好写英文）")
    s.add_argument("--json", action="store_true", help="输出 JSON")
    s = sub.add_parser("serve", help="启动 Web 面板")
    s.add_argument("--lan", action="store_true", help="允许局域网（手机）访问")
    s.add_argument("--port", type=int, default=8787)
    s.add_argument("--refresh-every", type=int, default=10, help="自动刷新用量间隔（分钟，0 关闭）")
    s = sub.add_parser("panel", help="在浏览器打开 Web 面板（没在运行就在后台启动，只限本机访问）")
    s.add_argument("--port", type=int, default=8787)
    s = sub.add_parser("menubar", aliases=["tray"],
                       help="把菜单栏小工具（macOS）/ 托盘小工具（Windows）叫出来：没在运行就打开，在运行就刷新一下")
    s.add_argument("--restart", action="store_true", help="退出再重新打开（显示不对、点了没反应时用）")
    s = sub.add_parser("json", help="输出账号状态 JSON（给其它脚本用）")
    sub.add_parser("claude", help="按目录规则切号后启动 claude（参数原样透传）")
    s = sub.add_parser("doctor", help="全面体检：账号登录、Claude 服务、本机 Claude Code、cam 自己、聊天机器人（不显示密钥）")
    s.add_argument("--json", action="store_true", help="输出 JSON（给菜单栏、脚本用）：分区 → 每条 {level, text, advice}")
    s.add_argument("--offline", action="store_true", help="不联网：不续登录、不刷新用量、不测服务，只看本机和上次的结果")
    s = sub.add_parser("update", help="手动更新 cam：git 快进到最新版本，更新后自检不过就退回（从不自动更新）")
    s.add_argument("--check", action="store_true", help="只检查有没有新版本，列出新改动，不更新")
    s.add_argument("--json", action="store_true", help="输出 JSON（给菜单栏、脚本用）")
    sub.add_parser("verify", help="按 SHA256SUMS 校验代码文件是否完整（安装和更新时会自动做）")
    s = sub.add_parser("completion", help="输出 Tab 补全脚本（子命令和账号名），见 docs/commands.md“命令行补全”")
    s.add_argument("shell", choices=["bash", "zsh", "powershell"])
    s = sub.add_parser("hooks", help="Claude Code 钩子：会话页和红绿灯靠它认出“在回答 / 等你确认”，新版 Claude Code 自己也记着，"
                                     "这是给老版本兜底（status / install / remove）")
    s.add_argument("action", nargs="?", choices=["status", "install", "remove"], default="status")
    s.add_argument("--check", action="store_true", help="只用退出码说装没装好（0 装好了，1 没有），给安装脚本用")
    sub.add_parser("hook", help="（Claude Code 的钩子调用的，不用手动运行）从 stdin 读事件")
    s = sub.add_parser("env", help="Claude Code 环境：检查 / 安装 / 清理")
    esub = s.add_subparsers(dest="env_cmd")
    e = esub.add_parser("doctor", aliases=["check"], help="同 cam doctor：全面体检")
    e.add_argument("--json", action="store_true", help="输出 JSON")
    e.add_argument("--offline", action="store_true", help="不联网")
    e = esub.add_parser("install", help="用 Anthropic 官方安装器安装 Claude Code")
    e.add_argument("--npm", action="store_true", help="改用 npm 全局安装")
    e.add_argument("--force", action="store_true", help="已经装了也重新安装（可用来升级）")
    e.add_argument("-y", "--yes", action="store_true", help="不再确认")
    e = esub.add_parser("uninstall", help="卸载本机的 Claude Code（每一份按各自的装法卸，配置不动；先列出来再确认）")
    e.add_argument("--apply", "-y", "--yes", dest="apply", action="store_true", help="不问，直接卸")
    e.add_argument("--reinstall", action="store_true", help="卸完再用官方安装器装一份（不依赖 Node.js）")
    e.add_argument("--force", action="store_true", help="有 claude 正在运行时也卸")
    e = esub.add_parser("plugins", help="卸载编辑器里的 Claude Code 插件（VS Code 这一类用它自己的命令卸；先列出来再确认）")
    e.add_argument("--apply", "-y", "--yes", dest="apply", action="store_true", help="不问，直接卸")
    e.add_argument("--json", action="store_true", help="输出 JSON（只列，不卸）")
    e = esub.add_parser("leftovers", help="残留检查：卸载、彻底清理之后，这台电脑上还剩什么和 Claude 有关的（只看不改）")
    e.add_argument("--json", action="store_true", help="输出 JSON（只有路径和名字，不含任何密钥）")
    e = esub.add_parser("clean", help="清理 Claude Code 环境（默认只预演，不改任何东西）")
    e.add_argument("--logout", action="store_true", help="同时退出登录（凭据先存进 cam，随时能切回来）")
    e.add_argument("--purge", action="store_true",
                   help="把整个 Claude Code 配置（含会话记录、设置）移到 cam 的 env-backups 目录，相当于全新安装")
    e.add_argument("--apply", action="store_true", help="真正执行；不加只显示将要做什么")
    e.add_argument("--force", action="store_true", help="有 claude 正在运行时也执行")
    e.add_argument("-y", "--yes", action="store_true", help="--purge 时不再确认")
    e.add_argument("--restore", action="store_true", help="把最近一次 --purge 移走的配置放回去（现在那份改名留着）")
    e.add_argument("--drop-backups", action="store_true",
                   help="把以前彻底清理留下的备份删掉（删了恢复不了）；可以和 --purge 一起用，也可以单独用")
    e.add_argument("--no-backup", action="store_true", help="和 --purge 一起用：这次清掉的配置也不留备份，直接删除（恢复不了）")
    e.add_argument("--all", dest="wipe_all", action="store_true",
                   help="全部清掉：卸载 Claude Code、卸载桌面版、配置搬到备份、清中转设置，最后列出还剩什么（先列清单，加 --apply 才动）")
    e.add_argument("--check", action="store_true", help="和 --all 一起用：只输出有哪几样可清，有的话退出码 1（给安装脚本用）")
    e = esub.add_parser("admin-job", help="（cam 弹出管理员确认后自己调用的，不用手动运行）")
    e.add_argument("job")
    e = esub.add_parser("fix", help="一键清理：第三方中转、API Key 这类设置，多装的几份，旧版本，缓存（先列出来，确认了才改）")
    e.add_argument("--apply", "-y", "--yes", dest="apply", action="store_true", help="不问，直接改")
    e.add_argument("--force", action="store_true", help="有 claude 正在运行时也卸载、升级、清缓存")
    e.add_argument("--undo", action="store_true", help="把上一次一键清理改回去")
    e.add_argument("--all", action="store_true", help="官方支持的用法（API Key、长期令牌、云厂商）也一起清理（默认不动）")
    e.add_argument("--defaults", action="store_true",
                   help="不清理，只看“Claude Code 默认开着的”那一组（起草反馈、使用数据上报、自动更新、自动压缩上下文、小模型），能一键关的问一句再关")
    e.add_argument("--offline", action="store_true", help="不联网（不查新版本）")
    e.add_argument("--check", action="store_true", help="只输出能一键清理的项数，有的话退出码 1（给安装脚本用）")
    e.add_argument("--json", action="store_true", help="输出 JSON（不含任何密钥）")
    s = sub.add_parser("risk", help="cam claude 启动前的环境风险提醒档位（只提醒和确认，不拦截）")
    s.add_argument("--confirm", type=int, metavar="分", help="低于这个分数时问“是否继续 [y/N]”（默认 60）")
    s.add_argument("--strong", type=int, metavar="分", help="低于这个分数时要输入“继续”才启动（默认 30）")
    s.add_argument("--on", action="store_true", help="开启启动前提醒（默认开）")
    s.add_argument("--off", action="store_true", help="关闭启动前提醒")
    s.add_argument("--ip-lookup", choices=list(IP_LOOKUP_MODES), help="外部 IP 查询：auto（默认，可商用的数据源）/ ip-api（加上 ip-api.com，仅限非商业）/ off（关闭）")
    s.add_argument("--ipapi-key", metavar="KEY", help="ipapi.is 的 key（免费注册，每天 1000 次，可商用），空字符串删除")
    s.add_argument("--ipinfo-token", metavar="TOKEN", help="ipinfo.io 的 token，空字符串删除")
    s.add_argument("--abuseipdb-key", metavar="KEY", help="AbuseIPDB 的 key（免费注册，每天 1000 次），空字符串删除")
    s.add_argument("--clear-history", action="store_true", help="清除缓存的出口信息、出口记录、环境评分的变化记录和账号使用地区记录")
    s.add_argument("--rules", action="store_true", help="列出环境评分的扣分规则：每个信号扣几分，哪些只提醒不扣分")
    s.add_argument("--guard", choices=["on", "off"], help="切换拦截：on 开启（环境有严重问题时拦截切换账号），off 关闭（默认关）")
    s.add_argument("--min-score", type=int, metavar="分", help="切换拦截的最低评分（默认 70），低于这个分数也拦截")
    s = sub.add_parser("history", help="命令历史（zsh、bash、fish、PowerShell）里留着的密钥：列出在哪、几条；--clean 去掉那几条命令")
    s.add_argument("--clean", action="store_true", help="去掉带密钥的那几条命令，别的历史不动（去之前问一句；不留备份）")
    s.add_argument("-y", "--yes", action="store_true", help="不问，直接去掉")
    s = sub.add_parser("backups", help="列出不会自动清理的备份（移除账号、退出登录时留下的）；--clean 删掉放了很久的")
    s.add_argument("--clean", action="store_true", help="删掉放了 --older 天以上的（删之前问一句）")
    s.add_argument("--older", type=int, metavar="天", help=f"配合 --clean：放了多少天以上的才删（默认 {OLD_BACKUP_DAYS}，0 是全删）")
    s.add_argument("-y", "--yes", action="store_true", help="不问，直接删")
    s = sub.add_parser("regions", help="Anthropic 支持哪些国家和地区，当前出口在不在里面（跟一个名字或代码只查那一个）")
    s.add_argument("query", nargs="?", help="国家 / 地区名或两位代码，比如 日本、JP")
    s = sub.add_parser("rule", help="切号规则")
    rsub = s.add_subparsers(dest="rule_cmd")
    rsub.add_parser("ls", help="列出规则")
    r = rsub.add_parser("add-dir", help="目录规则：在该目录（含子目录）里用 cam claude 时自动切到指定账号")
    r.add_argument("path")
    r.add_argument("account")
    r = rsub.add_parser("add-time", help="时间规则：进入时间段时自动切到指定账号")
    r.add_argument("account")
    r.add_argument("--days", default="1-5", help="星期，1=周一，例如 1-5 或 6,7（默认 1-5）")
    r.add_argument("--start", required=True, help="HH:MM")
    r.add_argument("--end", required=True, help="HH:MM，可以跨午夜")
    r = rsub.add_parser("rm", help="删除规则")
    r.add_argument("rule_id")
    r = rsub.add_parser("alert", help="设置额度提醒阈值（百分比）")
    r.add_argument("percent", type=int)

    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_check-region"]:  # 启动 claude 前另起的后台检测进程
        background_region_check(Store())
        return 0
    # cam claude …：后面的参数原样交给 claude，不经过 argparse
    if argv[:1] == ["claude"]:
        try:
            return run_claude(Store(), argv[1:]) or 0
        except CamError as e:
            print(color("错误：", "r") + str(e), file=sys.stderr)
            return 1
    if argv[:1] == ["_names"]:  # Tab 补全要的账号名：只读账号库，什么都不改
        return print_account_names()
    args = p.parse_args(argv)
    if args.cmd == "hook":  # Claude Code 的钩子：每个事件都跑一次，不碰账号库，不能出错
        return cmd_hook()
    if args.cmd == "env" and args.env_cmd == "admin-job":  # 管理员进程：只做清单里的事，不碰账号库
        return cmd_env_admin_job(args.job)
    if args.cmd == "completion":
        print(completion_script(args.shell, sorted(n for n in sub.choices if n != "hook")))
        return 0
    if args.cmd in ("menubar", "tray"):  # 只是打开菜单栏 / 托盘小工具，不碰账号库
        try:
            return cmd_menubar(args)
        except CamError as e:
            print(color("错误：", "r") + str(e), file=sys.stderr)
            if e.advice:
                print("  → " + e.advice, file=sys.stderr)
            return 1
    if args.cmd in ("verify", "hooks"):  # 只读代码目录 / 只改 Claude Code 的 settings.json，不建数据目录
        try:
            return cmd_verify() if args.cmd == "verify" else cmd_hooks(args)
        except CamError as e:
            print(color("错误：", "r") + str(e), file=sys.stderr)
            return 1
    store = Store()
    try:
        c = args.cmd
        if c == "mail":
            args.vault_cmd = None
        if c in (None, "ls", "list", "json"):
            acc = auto_import(store)
            if acc and c != "json":
                print(color(f"发现新登录的账号，已自动保存：{acc['label']}\n", "g"))
        if c in ("vault", "mail"):
            cmd_vault(store, args)
        elif c == "identify":
            result = identify_account(store, args.account)
            print(result["identity_message"])
        elif c is None:
            print_accounts(store, store.load())
            print(color("\n提示：cam usage 刷新用量，cam switch <账号> 切换，cam -h 查看全部命令", "d"))
        elif c == "import":
            cmd_import(store, args)
        elif c == "login":
            cmd_login(store, args)
        elif c in ("ls", "list"):
            print_accounts(store, store.load())
        elif c == "usage":
            data = refresh_usage(store, find_account(store.load(), args.account)["id"] if args.account else None)
            print_accounts(store, data)
        elif c in ("switch", "use"):
            cmd_switch(store, args)
        elif c in ("current", "whoami"):
            with store.lock():
                data = store.load()
                acc = snapshot_live(store, data, create_if_unknown=False)
                store.save(data)
            if acc:
                print(f"{acc['label']}（{acc.get('email') or '-'}）id={acc['id']}")
            else:
                oa = read_oauth_account()
                print("当前登录的账号还没保存，运行 cam import" if oa else "Claude Code 当前未登录")
        elif c == "add-web":
            cmd_add_web(store, args)
        elif c == "add-desktop":
            acc = add_account(store, "claude_desktop", args.label, email=args.email, use_current=args.current)
            print(f"已添加桌面版账号 {acc['label']}，id={acc['id']}")
            print(f"运行 cam open {acc['label']} 切换。第一次会在窗口里点一次邮箱，之后不用再点。")
        elif c == "open":
            acc = find_account(store.load(), args.account)
            if acc.get("kind") == "claude_desktop":
                print(open_desktop_account(store, acc))
            else:
                open_web_account(store, acc)
                print(f"已打开 {acc['label']} 的浏览器窗口")
        elif c == "add-api":
            cmd_add_api(store, args)
        elif c == "set":
            cmd_set(store, args)
        elif c in ("rm", "remove"):
            acc, d, out = remove_account(store, args.account, logout=args.logout)
            print(removed_message(acc, out, len(running_claude_processes()) if out else 0) if out
                  else f"已删除 {acc['label']}，凭据已移到 {d}")
            if out:
                print(f"备份目录：{d}")
        elif c == "local":
            data = store.load()
            names = {a["id"]: a["label"] for a in data["accounts"]}
            rep = local_usage(data, args.days)
            if not rep["rows"]:
                print("最近没有本地使用记录")
            for r in rep["rows"]:
                tot = r["input"] + r["output"] + r["cache_write"]
                print(f"{r['date']}  {names.get(r['account_id'], '未归属'):<16} 消息 {r['messages']:>5}  "
                      f"输入 {r['input']:>10,}  输出 {r['output']:>9,}  缓存写 {r['cache_write']:>10,}  "
                      f"缓存读 {r['cache_read']:>12,}  合计(不含缓存读) {tot:>11,}  ≈ ${r['cost_usd']:,.2f}")
            if rep["rows"]:
                print(color(f"合计 ≈ ${sum(r['cost_usd'] for r in rep['rows']):,.2f}（按 API 价折算，订阅不按这个收费，只用来比较用量）", "d"))
        elif c == "appeal":
            return cmd_appeal(store, args)
        elif c == "desktop":
            if args.desktop_cmd != "uninstall":
                raise CamError("用法：cam desktop uninstall（卸载 Claude 桌面版，先列出要动什么再确认）")
            return cmd_desktop_uninstall(store, args)
        elif c == "diag":
            rep = account_diagnostic(store, store.load(), args.account)
            text = json.dumps(rep, ensure_ascii=False, indent=2) if args.json else diagnostic_text(rep)
            if args.out:
                with open(args.out, "w", encoding="utf-8") as f:
                    f.write(text)
                print(f"已写入 {args.out}")
            else:
                print(text)
        elif c == "serve":
            serve(store, "0.0.0.0" if args.lan else "127.0.0.1", args.port, args.refresh_every)
        elif c == "panel":
            print(f"已在浏览器打开管理面板：{open_panel(store, args.port)}")
        elif c == "doctor" or (c == "env" and args.env_cmd in (None, "doctor", "check")):
            return cmd_doctor(store, getattr(args, "json", False), getattr(args, "offline", False))
        elif c == "env" and args.env_cmd == "install":
            cmd_env_install(store, args)
        elif c == "env" and args.env_cmd == "clean":
            return cmd_env_clean(store, args) or 0  # 只有 --all 那一支带退出码（有步骤没成、--check 有东西可清是 1）
        elif c == "env" and args.env_cmd == "uninstall":
            return cmd_env_uninstall(store, args)
        elif c == "env" and args.env_cmd == "fix":
            return cmd_env_fix(store, args)
        elif c == "env" and args.env_cmd == "leftovers":
            return cmd_env_leftovers(store, args)
        elif c == "env" and args.env_cmd == "plugins":
            return cmd_env_plugins(store, args)
        elif c == "rule":
            cmd_rule(store, args)
        elif c == "risk":
            cmd_risk(store, args)
        elif c == "backups":
            return cmd_backups(store, args)
        elif c == "history":
            return cmd_history(store, args)
        elif c == "regions":
            return cmd_regions(store, args)
        elif c == "json":
            print(json.dumps(public_state(store, store.load()), ensure_ascii=False, indent=2))
        elif c == "update":
            return cmd_update(args)
        return 0
    except CamError as e:
        print(color("错误：", "r") + str(e), file=sys.stderr)
        if e.advice:
            print("  → " + e.advice, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
