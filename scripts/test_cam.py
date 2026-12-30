"""cam.py 的端到端测试：伪造 HOME、伪造 Anthropic 接口，不碰真实账号。

运行：python3 scripts/test_cam.py
"""
import argparse
import http.server
import importlib
import base64
import contextlib
import datetime as dt
import getpass
import glob
import io
import signal
import socket
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import types
import time
import unittest
import urllib.request
import warnings
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


class MockAnthropic(http.server.BaseHTTPRequestHandler):
    calls = []
    # access token -> 账号资料
    tokens = {}
    refresh_map = {}
    # sessionKey -> 网页账号资料；cloudflare=True 时所有网页请求返回挑战页
    web_keys = {}
    cloudflare = False
    plain_http = "ok"  # 明文网页那个地址怎么回：ok（空的 204）/ portal（跳去登录页）/ inject（回一个带脚本的网页）
    plain_calls = 0
    trace_loc = "US"
    trace_warp = False
    trace_ts_offset = 0  # 服务器时间相对本机的偏差（秒）
    meta_org = "Comcast Cable Communications, LLC"  # /meta 和 /ipapi 返回的运营商
    meta_country = None  # /meta 和 /ipapi 返回的国家，None 表示和 trace 一致
    ipapi_type = "residential"  # /ipapiis（ipapi.is）和 /ipapi（ip-api.com）的 IP 类型：residential / hosting / proxy / tor / mobile / None=查询失败
    trace_ip = "1.2.3.4"  # /cdn-cgi/trace 返回的出口 IP
    rdap_country = "US"  # /rdap/<ip> 返回的注册国，None 表示记录没写
    trace6_loc = None  # /trace6 的地区，None 表示 IPv6 不可用
    status_indicator = "none"  # 官方状态页：none / minor / major / critical
    status_summary = "operational"  # 状态页摘要 /summary.json：operational / incident / other（只有无关的 Cowork 坏了）；/summary-down.json 总是 503
    usage_code = None  # 设了就让 /api/oauth/usage 返回这个状态码（比如 429 限流）
    release_latest = "2.1.0"  # /releases/latest：Claude Code 原生安装器的最新版本号
    release_manifests = {}  # /releases/<版本>/manifest.json：{"platforms": {"linux-x64": {"checksum": …}}}
    npm_tags = {"latest": "2.1.0", "stable": "2.0.9", "next": "2.1.1"}  # /npm/-/package/@anthropic-ai/claude-code/dist-tags：npm 源上的版本
    down = ()  # 这些路径（按前缀）一律回 503：接口连得上但答不上来
    slow = {}  # 路径前缀 -> 秒：收到请求先等这么久再回（卡住的接口）；hold.set() 让等着的马上放行
    hold = threading.Event()
    active = 0  # 正在处理的请求数
    active_lock = threading.Lock()

    def log_message(self, *a):
        pass

    def handle(self):
        with MockAnthropic.active_lock:
            MockAnthropic.active += 1
        try:
            super().handle()
        finally:
            with MockAnthropic.active_lock:
                MockAnthropic.active -= 1

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _send_html(self, code, html):
        b = html.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _cookie_key(self):
        c = self.headers.get("Cookie") or ""
        for part in c.split(";"):
            part = part.strip()
            if part.startswith("sessionKey="):
                return part[len("sessionKey="):]
        return None

    def _web(self):
        """返回 True 表示已处理网页接口。"""
        if self.cloudflare:
            self._send_html(403, "<html><body>Just a moment...<script>cf-chl</script></body></html>")
            return True
        sk = self._cookie_key()
        who = self.web_keys.get(sk)
        if self.path == "/api/organizations":
            if not who:
                return self._send(403, {"error": {"message": "unauthorized"}}) or True
            caps = ["chat"] + ([f"claude_{who['plan']}"] if who.get("plan") else [])
            return self._send(200, [{"uuid": "org-web", "name": who.get("org", "Web Org"), "capabilities": caps}]) or True
        if self.path == "/api/account":
            if not who:
                return self._send(403, {"error": {"message": "unauthorized"}}) or True
            return self._send(200, {"email_address": who["email"]}) or True
        if self.path.startswith("/api/organizations/") and self.path.endswith("/usage"):
            if not who:
                return self._send(403, {"error": {"message": "unauthorized"}}) or True
            return self._send(200, {
                "five_hour": {"utilization": who["u5"], "resets_at": "2099-01-01T00:00:00Z"},
                "seven_day": {"utilization": who["u7"], "resets_at": "2099-01-05T00:00:00Z"},
            }) or True
        return False

    def do_GET(self):
        if self.path == "/generate_204":  # 明文网页有没有被改的那个地址（不记进 calls：别的用例数的是另外那些请求）
            MockAnthropic.plain_calls += 1
            if self.plain_http == "portal":  # 公共 Wi-Fi 的门户页：跳走
                self.send_response(302)
                self.send_header("Location", "http://portal.hotel.example/login")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            if self.plain_http == "inject":  # 有人往里塞东西
                return self._send_html(200, "<html><script src=//evil.example/x.js></script></html>")
            self.send_response(204)
            return self.end_headers()
        MockAnthropic.calls.append(("GET", self.path, self.headers.get("Authorization") or self.headers.get("x-api-key")))
        if self.path in ("/api/organizations", "/api/account") or (
                self.path.startswith("/api/organizations/") and self.path.endswith("/usage")):
            if self._web():
                return
        auth = (self.headers.get("Authorization") or "")[7:]
        secs = next((s for p, s in MockAnthropic.slow.items() if self.path.startswith(p)), 0)
        if secs:
            MockAnthropic.hold.wait(secs)
        if self.path.startswith(tuple(MockAnthropic.down)):
            return self._send(503, {"error": {"message": "down"}})
        if self.path in ("/cdn-cgi/trace", "/cf/cdn-cgi/trace"):  # /cf/…：Cloudflare 自己的 trace（claude.ai 没回音时的备用），节点写成 LAX 好区分
            colo = "LAX" if self.path.startswith("/cf/") else "SJC"
            return self._send_html(200, f"fl=1\nip={self.trace_ip}\nts={time.time() + self.trace_ts_offset:.3f}\n"
                                        f"loc={self.trace_loc}\ncolo={colo}\nwarp={'on' if self.trace_warp else 'off'}\n")
        if self.path.startswith("/ipapiis"):  # ipapi.is：带 key 返回完整信息和标记，不带 key 只有简版
            t = self.ipapi_type
            if t is None:
                return self._send(429, {"error": "quota"})
            if "key=" not in self.path:
                return self._send(200, {"ip": self.trace_ip, "company": self.meta_org, "asn": f"AS7922 {self.meta_org}",
                                        "city": "San Jose", "region": "California", "country": "United States"})
            asn = {"asn": 7922, "org": self.meta_org}
            if self.rdap_country:
                asn["country"] = self.rdap_country.lower()
            return self._send(200, {"ip": self.trace_ip, "is_datacenter": t == "hosting", "is_vpn": t == "proxy", "is_proxy": False,
                                    "is_tor": t == "tor", "is_mobile": t == "mobile", "asn": asn,
                                    "company": {"name": self.meta_org, "type": "hosting" if t == "hosting" else "isp"},
                                    "location": {"country_code": self.meta_country or self.trace_loc, "city": "San Jose",
                                                 "state": "California"}})
        if self.path.startswith("/ipinfo"):
            return self._send(200, {"ip": self.trace_ip, "org": f"AS7922 {self.meta_org}", "city": "San Jose",
                                    "region": "California", "country": self.meta_country or self.trace_loc})
        if self.path.startswith("/ipapi"):
            if self.ipapi_type is None:
                return self._send(200, {"status": "fail", "message": "quota"})
            return self._send(200, {"status": "success", "countryCode": self.meta_country or self.trace_loc, "city": "San Jose",
                                    "regionName": "California", "isp": self.meta_org, "org": self.meta_org,
                                    "as": f"AS7922 {self.meta_org}", "mobile": self.ipapi_type == "mobile",
                                    "proxy": self.ipapi_type == "proxy", "hosting": self.ipapi_type == "hosting",
                                    "query": "1.2.3.4"})
        if self.path.startswith("/rdap/"):
            return self._send(200, {"handle": "NET-1", "country": self.rdap_country} if self.rdap_country
                              else {"handle": "NET-1"})
        if self.path == "/trace4":
            return self._send_html(200, f"ip=1.2.3.4\nloc={self.trace_loc}\ncolo=SJC\n")
        if self.path == "/trace6":
            if not self.trace6_loc:
                return self._send(404, {})
            return self._send_html(200, f"ip=2001:db8::1\nloc={self.trace6_loc}\ncolo=HKG\n")
        if self.path == "/meta":
            return self._send(200, {"clientIp": "1.2.3.4", "asn": 7922, "asOrganization": self.meta_org, "city": "San Jose",
                                    "region": "California", "country": self.meta_country or self.trace_loc})
        if self.path == "/status.json":
            desc = {"none": "All Systems Operational", "minor": "Degraded Performance", "major": "Partial System Outage",
                    "critical": "Major System Outage"}[self.status_indicator]
            return self._send(200, {"status": {"indicator": self.status_indicator, "description": desc}})
        if self.path == "/summary.json":
            comps = [{"name": n, "status": "operational"} for n in
                     ("claude.ai", "Claude API (api.anthropic.com)", "Claude Code", "Claude Cowork")]
            status, incidents = {"indicator": "none", "description": "All Systems Operational"}, []
            if self.status_summary == "incident":
                comps[2]["status"] = "partial_outage"
                comps[3]["status"] = "major_outage"  # 和这里无关的组件，不列出来
                status = {"indicator": "major", "description": "Partial System Outage"}
                incidents = [{"name": "Elevated errors on Claude Code", "status": "identified", "impact": "major"},
                             {"name": "Earlier issue", "status": "resolved", "impact": "minor"}]
            elif self.status_summary == "other":
                comps[3]["status"] = "major_outage"
                status = {"indicator": "major", "description": "Partial System Outage"}
                incidents = [{"name": "Cowork sessions failing", "status": "identified", "components": [{"name": "Claude Cowork"}]}]
            return self._send(200, {"page": {"name": "Claude"}, "status": status, "components": comps, "incidents": incidents})
        if self.path == "/summary-down.json":
            return self._send(503, {"error": "down"})
        if self.path in ("/releases/latest", "/releases/stable"):
            return self._send_html(200, self.release_latest + "\n")
        if self.path.startswith("/releases/") and self.path.endswith("/manifest.json"):  # 某个版本各平台程序的校验和
            m = self.release_manifests.get(self.path.split("/")[2])
            return self._send(200, m) if m else self._send(404, {"error": "no such version"})
        if self.path in ("/npm/-/package/@anthropic-ai/claude-code/dist-tags", "/npm2/-/package/@anthropic-ai/claude-code/dist-tags"):
            return self._send(200, self.npm_tags)
        if self.path == "/api/oauth/usage" and self.usage_code:
            return self._send(self.usage_code, {"error": {"message": "rate limited"}})
        if self.path == "/api/oauth/usage":
            who = self.tokens.get(auth)
            if not who:
                return self._send(401, {"error": {"message": "invalid token"}})
            return self._send(200, {
                "five_hour": {"utilization": who["u5"], "resets_at": "2099-01-01T00:00:00Z"},
                "seven_day": {"utilization": who["u7"], "resets_at": "2099-01-05T00:00:00Z"},
                "seven_day_opus": None,
            })
        if self.path == "/api/oauth/profile":
            who = self.tokens.get(auth)
            if not who:
                return self._send(401, {"error": {"message": "invalid token"}})
            return self._send(200, {"account": {"email": who["email"], "has_claude_max": who["plan"] == "max",
                                                "has_claude_pro": who["plan"] == "pro"},
                                    "organization": {"name": who["email"] + "'s Org", "rate_limit_tier": "tier_x"}})
        if self.path.startswith("/v1/models"):
            ok = self.headers.get("x-api-key") == "sk-ant-api-good"
            return self._send(200 if ok else 401, {"data": []} if ok else {"error": {"message": "bad key"}})
        if self.path.startswith("/v1/organizations/cost_report"):
            if "page=p2" in self.path:
                return self._send(200, {"data": [{"results": [{"amount": "250"}]}], "has_more": False})
            return self._send(200, {"data": [{"results": [{"amount": "1000.5"}, {"amount": "49.5"}]}],
                                    "has_more": True, "next_page": "p2"})
        self._send(404, {"error": {"message": "nope"}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        MockAnthropic.calls.append(("POST", self.path, body.get("refresh_token")))
        if self.path == "/v1/oauth/token":
            new = self.refresh_map.get(body.get("refresh_token"))
            if not new:
                return self._send(400, {"error": {"message": "invalid_grant"}})
            return self._send(200, {"access_token": new[0], "refresh_token": new[1], "expires_in": 28800})
        self._send(404, {})


def free_port():
    """本机一个现在没人在听的端口（测“连不上”用）。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def creds(at, rt, expires_ms, sub="max"):
    return {"claudeAiOauth": {"accessToken": at, "refreshToken": rt, "expiresAt": expires_ms,
                              "scopes": ["user:inference", "user:profile"], "subscriptionType": sub}}


def oauth_account(uuid, email):
    return {"accountUuid": uuid, "emailAddress": email, "organizationUuid": "org-" + uuid,
            "organizationName": email + " org", "displayName": email.split("@")[0]}


class QuietServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return  # 测超时的用例里客户端等不及先走了，不用打一屏报错
        super().handle_error(request, client_address)


class CamTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = QuietServer(("127.0.0.1", 0), MockAnthropic)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        os.environ["CAM_API_BASE"] = base
        os.environ["CAM_CLAUDE_WEB_BASE"] = base
        os.environ["CAM_TOKEN_URLS"] = base + "/v1/oauth/token"
        os.environ["CAM_STATUS_URL"] = base + "/status.json"
        os.environ["CAM_STATUS_SUMMARY_URLS"] = base + "/summary.json"
        os.environ["CAM_CLAUDE_RELEASES_URL"] = base + "/releases"
        os.environ["CAM_NPM_REGISTRY"] = base + "/npm"  # npm 装的 Claude Code 查最新版本用的源：不读这台电脑的 .npmrc，不连真的 npm
        os.environ["CAM_CF_META_URL"] = base + "/meta"
        os.environ["CAM_IPAPI_URL"] = base + "/ipapi"
        os.environ["CAM_IPAPI_IS_URL"] = base + "/ipapiis"
        os.environ["CAM_IPAPI_IS_KEY"] = "test-key"  # 默认按“配了 key”测，带类型标记
        os.environ["CAM_IPINFO_URL"] = base + "/ipinfo"
        os.environ["CAM_META_TTL"] = "0"  # 测试里每次都重查运营商；缓存单独测
        os.environ["CAM_NO_BG_CHECK"] = "1"  # 不起后台检测进程
        os.environ.pop("CAM_IP_LOOKUP", None)
        os.environ["CAM_RDAP_URL"] = base + "/rdap/"
        os.environ["CAM_PLAIN_HTTP_URL"] = base + "/generate_204"
        os.environ["CAM_CF_TRACE4_URL"] = base + "/trace4"
        os.environ["CAM_CF_TRACE6_URL"] = base + "/trace6"
        os.environ["CAM_CF_TRACE_URL"] = base + "/cf/cdn-cgi/trace"
        os.environ["CAM_TEST_NET"] = "net-a"  # 本机连的是哪张网：固定住，要测换网络的用例自己改
        os.environ["CAM_TEST_LOCALE"] = "en_US"
        os.environ["CAM_TEST_DNS"] = "192.168.1.1"
        os.environ["CAM_TEST_HOSTS"] = ""  # 不读这台电脑真的 hosts 文件
        os.environ["CAM_TEST_WIFI"] = ""  # 不查这台电脑真的 Wi-Fi
        os.environ["CAM_TEST_PROCS"] = ""  # 不看这台电脑真的进程（远程控制软件那一项）
        os.environ["CAM_TEST_LISTEN"] = ""  # 不连这台电脑真的端口（本机开着的代理端口那一项）
        os.environ["CAM_TEST_SWEEP_SYSTEM"] = ""  # 残留检查按名字扫的时候不看这台电脑的 /Applications、临时目录这些
        os.environ["CAM_TEST_LAN_IP"] = ""  # 不拿真的局域网地址去连面板、代理的端口
        os.environ["CAM_TEST_STUN"] = ""  # 不往外发 STUN 请求
        os.environ["CAM_TEST_DNS_LEAK"] = ""  # 不往外发 DNS 泄漏探测
        os.environ["CAM_TEST_ABUSEIPDB"] = ""  # 不往外发 AbuseIPDB 请求
        os.environ["CAM_TEST_PROXY_HEADERS"] = ""  # 不往外发代理头检测
        os.environ["CAM_TEST_MTU"] = ""  # 不读本机 MTU
        os.environ["CAM_TEST_TTL"] = ""  # 不 ping
        os.environ["CAM_TEST_PORT_SCAN"] = ""  # 不扫描端口
        os.environ["CAM_TEST_TLS_FP"] = ""  # 不做 TLS 指纹检测
        os.environ["CAM_TEST_DOH_LEAK"] = ""  # 不做 DoH 泄漏探测
        os.environ["CAM_TEST_VPN_PROCS"] = ""  # 不扫描 VPN 进程
        os.environ["CAM_TEST_INTERFACES"] = ""  # 不扫描虚拟网卡
        os.environ["CAM_TEST_KEYBOARD"] = ""  # 不检测键盘布局
        os.environ["CAM_TEST_CC_SETTINGS"] = ""  # 不扫这台电脑真的 Claude Code 设置和 PATH 里装了几份（评分卡“本机设置”一行）
        os.environ["CAM_TEST_SECURITY2"] = ""  # 安全项第二批也不扫这台电脑（证书目录、对话记录、claude 程序）
        os.environ.pop("HISTFILE", None)  # 命令历史只看临时主目录里的
        os.environ["CAM_TEST_PROXY"] = ""  # 不读本机的系统代理设置（macOS 上开着系统代理时结果会变）
        os.environ["CAM_TEST_TZ"] = "America/New_York=US"  # 跑测试的机器时区不定，固定成和 mock 出口一致
        os.environ["CAM_TEST_ROUTE_IF"] = ""
        os.environ["CAM_NO_KEYCHAIN"] = "1"
        os.environ["CAM_NO_NOTIFY"] = "1"  # 不弹真的系统通知；要测的地方单独换掉
        os.environ["NO_COLOR"] = "1"
        os.environ["CAM_TEST_REGISTRY"] = ""  # 不读、不删这台电脑真的注册表（Windows）
        # XDG_* 指着这台电脑真的目录：清理、卸载的用例只许动临时主目录里的
        for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "OneDrive"):
            os.environ.pop(k, None)
        os.environ["CAM_TEST_PS_PROFILES"] = "1"  # PowerShell 配置只看临时主目录，不读注册表里“文档”的真实位置
        os.environ["CAM_TEST_PS_SYSTEM"] = ""  # 所有用户共用的 PowerShell 配置：不看本机真的
        sys.path.insert(0, HERE)
        import cam
        cls.cam = importlib.reload(cam)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["HOME"] = self.tmp
        os.environ["USERPROFILE"] = self.tmp
        os.environ.pop("CAM_HOME", None)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        os.makedirs(os.path.join(self.tmp, ".claude", "projects", "proj1"))
        self.creds_path = os.path.join(self.tmp, ".claude", ".credentials.json")
        self.cj_path = os.path.join(self.tmp, ".claude.json")
        with open(self.cj_path, "w") as f:
            json.dump({"numStartups": 42, "projects": {"/work/x": {"allowedTools": ["Bash"]}},
                       "mcpServers": {"m": {"command": "x"}}}, f)
        os.chmod(self.cj_path, 0o600)  # Claude Code 自己写这个文件时就是 600
        MockAnthropic.calls = []
        MockAnthropic.tokens = {}
        MockAnthropic.refresh_map = {}
        MockAnthropic.web_keys = {}
        MockAnthropic.cloudflare = False
        MockAnthropic.plain_http = "ok"
        MockAnthropic.plain_calls = 0
        MockAnthropic.trace_loc = "US"
        MockAnthropic.trace_warp = False
        MockAnthropic.trace_ts_offset = 0
        MockAnthropic.status_indicator = "none"
        MockAnthropic.status_summary = "operational"
        MockAnthropic.usage_code = None
        MockAnthropic.release_latest = "2.1.0"
        MockAnthropic.npm_tags = {"latest": "2.1.0", "stable": "2.0.9", "next": "2.1.1"}
        MockAnthropic.meta_org = "Comcast Cable Communications, LLC"
        MockAnthropic.meta_country = None
        MockAnthropic.ipapi_type = "residential"
        MockAnthropic.rdap_country = "US"
        MockAnthropic.trace6_loc = None
        MockAnthropic.trace_ip = "1.2.3.4"
        MockAnthropic.down = ()
        MockAnthropic.slow = {}
        os.environ["CAM_TEST_NET"] = "net-a"
        self.cam._DESKTOP_STATUS.update(t=0.0, v=None)  # 桌面版状态的缓存不跨用例
        self.cam._DESKTOP_LOGIN.clear()
        self.cam._FROM_SEEN.clear()  # “这个 claude 是从哪开的”按 pid 记着，不跨用例
        # 跑测试的机器上可能真有 claude 在运行，测试里统一当作没有；cam doctor 读的 /proc 换成一个空的假目录
        self._real_procs = self.cam.running_claude_processes
        self.cam.running_claude_processes = lambda: []
        # 要管理员权限的几项（Windows 系统环境变量、托管设置、共用的 PowerShell 配置）默认只提示：Windows 上跑测试也不会去改本机真的
        self._real_admin_ok = self.cam.admin_fix_ok
        self.cam.admin_fix_ok = lambda: False
        os.environ["CAM_TEST_PROC_ROOT"] = os.path.join(self.tmp, "proc")
        os.makedirs(os.environ["CAM_TEST_PROC_ROOT"])

    def tearDown(self):
        self.drain()
        self.cam.running_claude_processes = self._real_procs
        self.cam.admin_fix_ok = self._real_admin_ok
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- helpers
    def login(self, at, rt, uuid, email, expires_ms=None, sub="max"):
        """模拟用户在 Claude Code 里 /login。"""
        self.write_creds(at, rt, expires_ms, sub)
        with open(self.cj_path) as f:
            cj = json.load(f)
        cj["oauthAccount"] = oauth_account(uuid, email)
        with open(self.cj_path, "w") as f:
            json.dump(cj, f)

    def write_creds(self, at, rt, expires_ms=None, sub="max"):
        """只改凭据文件，不动 ~/.claude.json（模拟正在运行的 claude 刷新 token 后写回）。"""
        if expires_ms is None:
            expires_ms = int((time.time() + 3600) * 1000)
        with open(self.creds_path, "w") as f:
            json.dump(creds(at, rt, expires_ms, sub), f)
        if os.name != "nt":
            os.chmod(self.creds_path, 0o600)  # Claude Code 自己写这个文件时就是只有自己能读

    def live(self):
        with open(self.creds_path) as f, open(self.cj_path) as g:
            return json.load(f)["claudeAiOauth"], json.load(g)

    def run_cam(self, *args):
        return self.cam.main(list(args))

    def run_cam_out(self, *args):
        """跑一个 cam 命令，返回 (退出码, 输出)。"""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = self.cam.main(list(args))
        return code, buf.getvalue()

    def data(self):
        return self.cam.Store().load()

    def drain(self):
        """让 mock 里还卡着的请求马上放行、等它们走完，免得拖进下一个用例。"""
        MockAnthropic.slow = {}
        MockAnthropic.hold.set()
        end = time.time() + 5
        while MockAnthropic.active and time.time() < end:
            time.sleep(0.01)
        MockAnthropic.hold = threading.Event()

    # ---- tests
    def test_import_switch_keeps_everything(self):
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.assertEqual(self.run_cam("import", "--label", "A"), 0)
        self.login("at-B1", "rt-B1", "uuid-B", "b@x.com", sub="pro")
        self.assertEqual(self.run_cam("import", "--label", "B"), 0)
        d = self.data()
        self.assertEqual([a["label"] for a in d["accounts"]], ["A", "B"])
        b_id = d["accounts"][1]["id"]
        self.assertEqual(d["active"]["claude_code"], b_id)
        self.assertEqual(d["accounts"][1]["plan"], "pro")

        # 会话记录（不应被触碰）
        hist = os.path.join(self.tmp, ".claude", "projects", "proj1", "s.jsonl")
        open(hist, "w").write('{"x":1}\n')

        # Claude Code 运行期间自己刷新了 B 的 token
        self.login("at-B2", "rt-B2", "uuid-B", "b@x.com", sub="pro")

        self.assertEqual(self.run_cam("switch", "A"), 0)
        live, cj = self.live()
        self.assertEqual(live["accessToken"], "at-A1")
        self.assertEqual(cj["oauthAccount"]["emailAddress"], "a@x.com")
        # .claude.json 其它字段原样保留
        self.assertEqual(cj["numStartups"], 42)
        self.assertEqual(cj["mcpServers"], {"m": {"command": "x"}})
        self.assertEqual(open(hist).read(), '{"x":1}\n')
        # B 的最新 token 被回写，没有丢
        sec_b = self.cam.Store().load_secret(b_id)
        self.assertEqual(sec_b["claudeAiOauth"]["refreshToken"], "rt-B2")
        # 有备份
        backups = os.listdir(os.path.join(self.tmp, ".claude-accounts", "backups"))
        self.assertEqual(len(backups), 1)
        bk = json.load(open(os.path.join(self.tmp, ".claude-accounts", "backups", backups[0], "credentials.json")))
        self.assertEqual(bk["data"]["claudeAiOauth"]["accessToken"], "at-B2")

        # 切回 B，拿到的是刷新后的 token
        self.assertEqual(self.run_cam("switch", "2"), 0)
        live, _ = self.live()
        self.assertEqual(live["refreshToken"], "rt-B2")
        # 再切到 B：无变化
        self.assertEqual(self.run_cam("switch", "b@x.com"), 0)
        self.assertEqual(len(os.listdir(os.path.join(self.tmp, ".claude-accounts", "backups"))), 2)

        if os.name != "nt":
            mode = os.stat(self.creds_path).st_mode & 0o777
            self.assertEqual(mode, 0o600)
            mode = os.stat(self.cam.Store().secret_path(b_id)).st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_unknown_live_account_is_auto_imported_before_switch(self):
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.run_cam("import", "--label", "A")
        # 用户没 import 就直接 /login 了另一个账号 C
        self.login("at-C1", "rt-C1", "uuid-C", "c@x.com")
        self.assertEqual(self.run_cam("switch", "A"), 0)
        d = self.data()
        self.assertIn("c@x.com", [a.get("email") for a in d["accounts"]])
        c = [a for a in d["accounts"] if a.get("email") == "c@x.com"][0]
        self.assertEqual(self.cam.Store().load_secret(c["id"])["claudeAiOauth"]["refreshToken"], "rt-C1")

    def test_switch_errors(self):
        self.assertEqual(self.run_cam("switch", "nobody"), 1)
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.run_cam("import")
        self.run_cam("add-web", "--label", "W")
        self.assertEqual(self.run_cam("switch", "W"), 1)
        # 当前账号不能删
        self.assertEqual(self.run_cam("rm", "a@x.com"), 1)
        self.assertEqual(self.run_cam("rm", "W"), 0)

    def test_remove_current_account_logs_out_first(self):
        """当前登录的号也移得掉：退出它在 Claude Code 里的登录再移除，不用先切到别的号——号已经失效、有会话在跑切不走时就靠这个。
        凭据和退出前的登录都在备份目录里；别的号、Claude Code 的项目和设置不动。"""
        cam = self.cam
        a_id, b_id = self._two_accounts()  # 当前登录是 B
        store = cam.Store()
        self.assertEqual(self.run_cam("rule", "add-dir", self.tmp, "B"), 0)
        with open(self.cj_path, encoding="utf-8") as f:
            cj = json.load(f)
        cj["projects"] = {"/work": {"x": 1}}
        with open(self.cj_path, "w", encoding="utf-8") as f:
            json.dump(cj, f)
        # 不说退出登录：照旧不让移除，什么都没动，报错里写着怎么办
        with self.assertRaisesRegex(cam.CamError, "cam rm 名字 --logout"):
            cam.remove_account(store, b_id)
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B1")
        # 退出没成（钥匙串删不掉这类）：文件搬回去，账号保持原样
        with mock.patch.object(cam, "logout_live", side_effect=cam.CamError("boom")):
            with self.assertRaisesRegex(cam.CamError, "账号没有移除"):
                cam.remove_account(store, b_id, logout=True)
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B1")
        self.assertEqual(store.load()["active"]["claude_code"], b_id)
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B1")
        # 这份登录还暂存着等核对：移除时一起丢掉，不然以后核对出来又把这个号建回来
        store.save_secret(cam.PENDING_ID, {"claudeAiOauth": {"accessToken": "at-B9", "refreshToken": "rt-B9"}, "candidate": b_id, "at": cam.now_iso()})
        d = store.load()
        d["live_unverified"] = {"at": cam.now_iso(), "candidate": b_id, "message": "x"}
        store.save(d)
        with mock.patch.object(cam, "running_claude_processes", return_value=[(11, "claude"), (12, "claude")]):
            code, out = self.run_cam_out("rm", "B", "--logout")
        self.assertEqual(code, 0)
        self.assertIn("退出了它在 Claude Code 里的登录", out)
        self.assertIn("还有 2 个 Claude Code 会话开着", out)
        for secret in ("rt-B1", "at-B1"):
            self.assertNotIn(secret, out)
        d = store.load()
        self.assertEqual([a["id"] for a in d["accounts"]], [a_id])
        self.assertIsNone(d["active"]["claude_code"])
        self.assertEqual(d.get("rules"), [])
        self.assertNotIn("live_unverified", d)
        self.assertFalse(store.load_secret(cam.PENDING_ID))
        self.assertFalse(os.path.exists(self.creds_path))  # Claude Code 里的登录退出了
        with open(self.cj_path, encoding="utf-8") as f:
            cj = json.load(f)
        self.assertNotIn("oauthAccount", cj)
        self.assertEqual(cj["projects"], {"/work": {"x": 1}})  # ~/.claude.json 别的内容不动
        backup = max((os.path.join(store.backups_dir, n) for n in os.listdir(store.backups_dir) if "removed-" + b_id in n), key=os.path.getmtime)
        with open(os.path.join(backup, "secret.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["claudeAiOauth"]["refreshToken"], "rt-B1")
        with open(os.path.join(backup, "credentials.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["data"]["claudeAiOauth"]["refreshToken"], "rt-B1")  # 退出前的登录
        with open(os.path.join(backup, "account.json"), encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)["rules"]), 1)
        self.assertTrue(os.path.exists(os.path.join(backup, "claude.json")))
        self.assertEqual(store.load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A1")  # 别的号不动
        self.assertEqual(self.run_cam("switch", "A"), 0)  # 之后切到别的号就能接着用
        self.assertEqual(self.live()[0]["refreshToken"], "rt-A1")
        self.assertEqual(self.data()["active"]["claude_code"], a_id)

    def test_remove_with_logout_keeps_a_login_that_is_someone_elses(self):
        """cam 记着当前是 B，Claude Code 里实际登录的已经是 A（在 claude 里自己换过）：移除 B 时那份登录不动；接口带 ?logout=1。"""
        cam = self.cam
        a_id, b_id = self._two_accounts()
        store = cam.Store()
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")  # cam 还没看到
        self.assertEqual(store.load()["active"]["claude_code"], b_id)
        token = cam.server_token(store)
        srv = cam.ThreadingServer(("127.0.0.1", 0), cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def delete(aid, query=""):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/accounts/{aid}{query}", method="DELETE",
                                         headers={"Authorization": "Bearer " + token})
            try:
                with opener.open(req) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)
        st, body = delete(b_id, "?logout=1")
        self.assertEqual(st, 200)
        self.assertEqual((body["removed"]["logged_out"], body["removed"]["running"]), (False, 0))
        self.assertEqual([a["id"] for a in body["accounts"]], [a_id])
        self.assertEqual(self.live()[0]["refreshToken"], "rt-A1")  # A 的登录还在
        self.assertEqual(self.data()["active"]["claude_code"], a_id)
        # 现在 A 是当前登录：不带 logout 不让移除；带上就退出并移除，回话里写着还有几个会话开着
        st, body = delete(a_id)
        self.assertEqual(st, 400)
        self.assertIn("--logout", body["error"])
        with mock.patch.object(cam, "running_claude_processes", return_value=[(11, "claude")]):
            st, body = delete(a_id, "?logout=1")
        self.assertEqual((st, body["removed"]["logged_out"], body["removed"]["running"]), (200, True, 1))
        self.assertIn("还有 1 个 Claude Code 会话开着", body["removed"]["message"])
        self.assertEqual(body["accounts"], [])
        self.assertFalse(os.path.exists(self.creds_path))

    # ---- 切换前核对目标账号的登录、只换凭据里的 Claude 登录

    def test_switch_renews_expired_target_first(self):
        a_id, b_id = self._two_accounts(a_expires=self._expired_ms())  # A 保存的 access token 已过期，当前是 B
        MockAnthropic.refresh_map = {"rt-A1": ("at-A2", "rt-A2")}
        self.assertEqual(self.run_cam("switch", "A"), 0)
        live, cj = self.live()
        self.assertEqual((live["accessToken"], live["refreshToken"]), ("at-A2", "rt-A2"))
        self.assertEqual(cj["oauthAccount"]["emailAddress"], "a@x.com")
        self.assertEqual(self.cam.Store().load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A2")
        self.assertEqual([c for c in MockAnthropic.calls if c[1] == "/v1/oauth/token"],
                         [("POST", "/v1/oauth/token", "rt-A1")])  # 当前登录（B）从不替它续

    def test_switch_to_dead_login_keeps_live_login(self):
        a_id, b_id = self._two_accounts(a_expires=self._expired_ms())  # 假接口不认 rt-A1：A 的 refresh token 已作废
        store = self.cam.Store()

        def live_files():
            with open(self.creds_path, "rb") as f, open(self.cj_path, "rb") as g:
                return f.read(), g.read()

        before = live_files()
        # 有会话在跑时登记了等它切到 A；会话退出后切不过去，登记作废，不会一直重试
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        self.cam.api_switch(store, a_id, "wait")
        self.cam.running_claude_processes = lambda: []
        with self.assertRaises(self.cam.CamError) as cm:
            self.cam.apply_pending_switch(store)
        self.assertIn("已失效", str(cm.exception))
        self.assertIn("当前登录没有动", str(cm.exception))
        self.assertNotIn("pending_switch", self.data())
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.run_cam("switch", "A"), 1)
        self.assertIn("cam login", err.getvalue())
        self.assertEqual(live_files(), before)
        self.assertEqual(self.data()["active"]["claude_code"], b_id)
        self.assertFalse(os.path.isdir(os.path.join(self.tmp, ".claude-accounts", "backups")))
        # 连不上 token 接口：同样不切
        urls = self.cam.TOKEN_URLS
        self.cam.TOKEN_URLS = ["http://127.0.0.1:1/v1/oauth/token"]
        try:
            with self.assertRaises(self.cam.CamError) as cm:
                self.cam.switch_code_account(store, "A")
        finally:
            self.cam.TOKEN_URLS = urls
        self.assertIn("续登录失败", str(cm.exception))
        self.assertIn("当前登录没有动", str(cm.exception))
        self.assertEqual(live_files(), before)

    def test_switch_replaces_only_the_claude_login_in_credentials(self):
        def add(**extra):
            with open(self.creds_path) as f:
                c = json.load(f)
            c.update(extra)
            with open(self.creds_path, "w") as f:
                json.dump(c, f)

        def creds_now():
            with open(self.creds_path) as f:
                return json.load(f)

        # A 导入时凭据里有一份 MCP 服务器的登录；后来（B 在用时）MCP 重新登录过，还多了别的字段
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        add(mcpOAuth={"srv": {"accessToken": "mcp-old"}})
        self.run_cam("import", "--label", "A")
        self.login("at-B1", "rt-B1", "uuid-B", "b@x.com")
        self.run_cam("import", "--label", "B")
        add(mcpOAuth={"srv": {"accessToken": "mcp-new"}}, otherKey=1)
        self.assertEqual(self.run_cam("switch", "A"), 0)
        c = creds_now()
        self.assertEqual(c["claudeAiOauth"]["refreshToken"], "rt-A1")
        self.assertEqual(c["mcpOAuth"], {"srv": {"accessToken": "mcp-new"}})  # 不退回 A 当初那份
        self.assertEqual(c["otherKey"], 1)
        self.assertEqual(self.run_cam("switch", "B"), 0)
        c = creds_now()
        self.assertEqual(c["claudeAiOauth"]["refreshToken"], "rt-B1")
        self.assertEqual((c["mcpOAuth"], c["otherKey"]), ({"srv": {"accessToken": "mcp-new"}}, 1))

    def test_pace_is_read_only_and_follows_samples(self):
        """面板和小面板要的 7 天节奏：/api/state 带结论，/api/usage-samples 给画线的点；只读，不建采样文件。"""
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.run_cam("import", "--label", "A")
        store = self.cam.Store()
        now = time.time()
        iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()  # noqa: E731
        with store.lock():
            d = store.load()
            d["accounts"][0]["usage"] = {"five_hour": {"utilization": 30, "resets_at": iso(now + 3600)},
                                         "seven_day": {"utilization": 50, "resets_at": iso(now + 3 * 86400)},
                                         "fetched_at": iso(now - 60), "error": None}
            store.save(d)
        path = os.path.join(store.root, "usage-samples.json")
        st = self.cam.public_state(store, store.load())
        pace = st["accounts"][0]["pace"]
        # 窗口过去 4 天（57%），用了 50%：没有采样点时按窗口平均（每天 12.5%），重置前用不完
        self.assertEqual((pace["even"], pace["ahead"], pace["basis"], pace["state"]), (57.1, False, "window", "ok"))
        self.assertFalse(os.path.exists(path))
        # 最近一天从 30% 涨到 50%：按最近一天的速度（每天 20%），重置前就用完
        aid = d["accounts"][0]["id"]
        self.cam.save_usage_samples(store, {"version": 1, "accounts": {aid: [[int(now - 86400), 5.0, 30.0, None, None]]}})
        pace = self.cam.public_state(store, store.load())["accounts"][0]["pace"]
        self.assertEqual((pace["basis"], pace["state"]), ("recent", "out"))
        self.assertLess(pace["out_at"], pace["resets_at"])
        view = self.cam.usage_samples_view(store, store.load())
        self.assertEqual(view["accounts"][aid]["points"], [[int(now - 86400), 30.0]])
        self.assertEqual(self.cam.usage_samples_view(store, store.load(), only="nope")["accounts"], {})

    def test_usage_refresh_active_and_inactive(self):
        past = int((time.time() - 60) * 1000)
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com", expires_ms=past)
        self.run_cam("import", "--label", "A")
        self.login("at-B1", "rt-B1", "uuid-B", "b@x.com")
        self.run_cam("import", "--label", "B")
        MockAnthropic.tokens = {"at-A2": {"u5": 10.0, "u7": 20.0, "email": "a@x.com", "plan": "max"},
                                "at-B1": {"u5": 95.0, "u7": 50.0, "email": "b@x.com", "plan": "pro"}}
        MockAnthropic.refresh_map = {"rt-A1": ("at-A2", "rt-A2")}
        self.assertEqual(self.run_cam("usage"), 0)
        d = self.data()
        a, b = d["accounts"]
        self.assertIsNone(a["usage"]["error"], a["usage"])
        self.assertEqual(a["usage"]["five_hour"]["utilization"], 10.0)
        self.assertEqual(b["usage"]["five_hour"]["utilization"], 95.0)
        self.assertEqual(a["plan"], "max")
        self.assertEqual(b["org_name"], "b@x.com's Org")
        # 每天的最高用量记下了，面板拿得到
        today = dt.date.today().isoformat()
        self.assertEqual((a["usage_days"][today], b["usage_days"][today]), ([10.0, 20.0], [95.0, 50.0]))
        self.assertEqual(self.cam.public_state(self.cam.Store(), d)["accounts"][1]["usage_days"], {today: [95.0, 50.0]})
        # 7 天额度的节奏：每次刷新给每个号记一个采样点，单独存在 usage-samples.json（不在 accounts.json 里）
        samples_path = os.path.join(self.cam.Store().root, "usage-samples.json")
        with open(samples_path) as f:
            samples = json.load(f)
        self.assertEqual([p[1:] for p in samples["accounts"][a["id"]]],
                         [[10.0, 20.0, 4070908800, 4071254400]])
        self.assertNotIn("usage-samples", json.dumps(d))
        # 重置时间在 2099 年，现在还不在那个 7 天窗口里：不推算
        self.assertIsNone(self.cam.public_state(self.cam.Store(), d)["accounts"][0]["pace"])
        # 非当前账号刷新后，轮换的 refresh token 被保存
        self.assertEqual(self.cam.Store().load_secret(a["id"])["claudeAiOauth"]["refreshToken"], "rt-A2")
        # 当前账号从不刷新
        self.assertNotIn(("POST", "/v1/oauth/token", "rt-B1"), MockAnthropic.calls)
        # 切回 A，用的是刷新后的 token
        self.run_cam("switch", "A")
        self.assertEqual(self.live()[0]["accessToken"], "at-A2")

    def test_usage_error_is_kept_per_account(self):
        self.login("at-bad", "rt-bad", "uuid-A", "a@x.com")
        self.run_cam("import")
        self.run_cam("usage")
        u = self.data()["accounts"][0]["usage"]
        self.assertIn("401", u["error"])

    def test_web_account_usage(self):
        self.run_cam("add-web", "--label", "网页号")
        wid = self.data()["accounts"][0]["id"]
        # 没填 sessionKey：友好提示，不报错崩溃
        self.run_cam("usage")
        u = self.data()["accounts"][0]["usage"]
        self.assertIn("sessionKey", u["error"])

        # 填入 sessionKey 后自动拿到额度、邮箱、套餐
        MockAnthropic.web_keys = {"sk-ant-sid-xyz": {"u5": 42.0, "u7": 15.0, "email": "web@x.com",
                                                     "plan": "pro", "org": "我的组织"}}
        self.run_cam("set", wid, "--session-key", "sk-ant-sid-xyz")
        self.run_cam("usage")
        a = self.data()["accounts"][0]
        self.assertIsNone(a["usage"]["error"], a["usage"])
        self.assertEqual(a["usage"]["five_hour"]["utilization"], 42.0)
        self.assertEqual(a["email"], "web@x.com")
        self.assertEqual(a["plan"], "pro")

        # sessionKey 过期：提示重新复制
        MockAnthropic.web_keys = {}
        self.run_cam("usage")
        self.assertIn("过期", self.data()["accounts"][0]["usage"]["error"])

        # Cloudflare 挑战页：提示是网络拦截，不是账号问题
        MockAnthropic.web_keys = {"sk-ant-sid-xyz": {"u5": 1.0, "u7": 1.0, "email": "web@x.com", "plan": "pro"}}
        MockAnthropic.cloudflare = True
        self.run_cam("usage")
        self.assertIn("验证", self.data()["accounts"][0]["usage"]["error"])

    def test_api_account(self):
        self.run_cam("add-api", "--label", "API", "--key", "sk-ant-api-good", "--admin-key", "sk-ant-admin-x")
        self.run_cam("usage")
        u = self.data()["accounts"][0]["usage"]
        self.assertTrue(u["key_valid"])
        self.assertEqual(u["cost_month_usd"], 13.0)  # (1000.5+49.5+250) 美分

    def test_manual_fields_and_renewal(self):
        self.run_cam("add-web", "--label", "W")
        self.assertEqual(self.run_cam("set", "W", "--expires", "2020-01-31", "--auto-renew", "--price", "$20"), 0)
        acc = self.data()["accounts"][0]
        import datetime as dt
        exp = dt.date.fromisoformat(acc["manual"]["expires_at"])
        self.assertGreaterEqual(exp, dt.date.today())
        self.assertLess((exp - dt.date.today()).days, 32)
        self.assertEqual(self.run_cam("set", "W", "--expires", "bad"), 1)

    def test_local_usage_attribution(self):
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.run_cam("import", "--label", "A")
        d = self.data()
        a_id = d["accounts"][0]["id"]
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        d["switch_log"] = [{"id": a_id, "at": (now - dt.timedelta(hours=5)).isoformat()},
                           {"id": "bbbb", "at": (now - dt.timedelta(hours=1)).isoformat()}]
        self.cam.Store().save(d)

        def ev(mid, hours_ago, out, model="claude-opus-4-1-20250805"):
            return json.dumps({"type": "assistant", "requestId": "r" + mid,
                               "timestamp": (now - dt.timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z"),
                               "message": {"id": mid, "model": model, "usage": {"input_tokens": 1, "output_tokens": out,
                                                                                "cache_read_input_tokens": 5}}})
        p = os.path.join(self.tmp, ".claude", "projects", "proj1", "x.jsonl")
        with open(p, "w") as f:
            f.write("\n".join([ev("m1", 3, 100), ev("m1", 3, 100), ev("m2", 0.5, 7), ev("m0", 10, 1000, "claude-sonnet-4-5"),
                               "not json", '{"type":"user"}']) + "\n")
        rep = self.cam.local_usage(self.data(), 7)
        by = {}
        for r in rep["rows"]:
            by.setdefault(r["account_id"], 0)
            by[r["account_id"]] += r["output"]
        self.assertEqual(by.get(a_id), 100)  # 去重
        self.assertEqual(by.get("bbbb"), 7)
        self.assertEqual(by.get("unattributed"), 1000)
        # 按模型的分布（给面板画占比），同样去重、同样按天
        by_model = {}
        for r in rep["models"]:
            by_model[r["model"]] = by_model.get(r["model"], 0) + r["output"]
        self.assertEqual(by_model, {"claude-opus-4-1-20250805": 107, "claude-sonnet-4-5": 1000})

    def test_local_report_reads_sessions_and_owners(self):
        """管理面板的本机消耗：会话按记录里的 sessionId 数，没写的按文件名；同一条消息在两个文件里只算一次；按切换记录归账号。"""
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.run_cam("import", "--label", "A")
        d = self.data()
        a_id = d["accounts"][0]["id"]
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        d["switch_log"] = [{"id": a_id, "at": (now - dt.timedelta(days=3)).isoformat()}]
        self.cam.Store().save(d)

        def ev(mid, minutes_ago, out, sess=None):
            e = {"type": "assistant", "requestId": "r" + mid,
                 "timestamp": (now - dt.timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z"),
                 "message": {"id": mid, "model": "claude-opus-5-5", "usage": {"input_tokens": 1, "output_tokens": out}}}
            if sess:
                e["sessionId"] = sess
            return json.dumps(e)
        root = os.path.join(self.tmp, ".claude", "projects")
        os.makedirs(os.path.join(root, "p1"), exist_ok=True)
        os.makedirs(os.path.join(root, "p2"), exist_ok=True)
        with open(os.path.join(root, "p1", "file-one.jsonl"), "w") as f:
            f.write("\n".join([ev("m1", 5, 10, "sess-A"), ev("m2", 4, 20, "sess-A")]) + "\n")
        with open(os.path.join(root, "p2", "file-two.jsonl"), "w") as f:  # 没写 sessionId：按文件名算一个会话；m2 是复制过来的
            f.write("\n".join([ev("m2", 4, 20), ev("m3", 3, 30)]) + "\n")
        old = os.path.join(root, "p2", "old.jsonl")
        with open(old, "w") as f:  # 五天前、第一次切换之前：未归属
            f.write(ev("m0", 5 * 24 * 60, 7, "sess-0") + "\n")
        rep = self.cam.local_report(self.data(), "7")
        self.assertEqual((rep["unit"], len(rep["buckets"])), ("day", 7))
        self.assertEqual((rep["totals"]["messages"], rep["totals"]["output"], rep["totals"]["sessions"]), (4, 67, 3))
        by = {a["account_id"]: (a["output"], a["sessions"], a["top_model"]) for a in rep["accounts"]}
        self.assertEqual(by, {a_id: (60, 2, "claude-opus-5-5"), "unattributed": (7, 1, "claude-opus-5-5")})
        self.assertEqual(sum(map(sum, rep["heatmap"]["cells"])), 4)
        today = self.cam.local_report(self.data(), "today")
        self.assertEqual((today["unit"], len(today["buckets"])), ("hour", 24))
        self.assertEqual(self.cam.local_report(self.data(), "all")["totals"]["messages"], 4)
        with self.assertRaises(self.cam.CamError):
            self.cam.local_report(self.data(), "week")

    def test_local_events_cache_reads_only_new_lines(self):
        """日志按文件缓存：没变不重读，追加了只读新加的行，没写完的最后一行留到下次，文件被重写就从头读。"""
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)

        def ev(mid, out):
            return json.dumps({"type": "assistant", "requestId": "r" + mid, "timestamp": now.isoformat().replace("+00:00", "Z"),
                               "message": {"id": mid, "model": "claude-opus-4-1-20250805", "usage": {"input_tokens": 1, "output_tokens": out}}})
        p = os.path.join(self.tmp, ".claude", "projects", "proj2", "y.jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        since = now - dt.timedelta(days=1)
        self.cam._LOCAL_CACHE.clear()
        outs = lambda: sorted(u["output_tokens"] for _, _, u in self.cam.local_events(since))  # noqa: E731
        with open(p, "w") as f:
            f.write(ev("a", 10) + "\n" + ev("b", 20))  # 第二行还没写完（没有换行）
        self.assertEqual(outs(), [10])
        with open(p, "a") as f:
            f.write("\n" + ev("c", 30) + "\n")
        self.assertEqual(outs(), [10, 20, 30])
        self.assertEqual(self.cam._LOCAL_CACHE[p][0], os.path.getsize(p))  # 读到了文件末尾
        with mock.patch.object(self.cam, "open", create=True, side_effect=AssertionError("文件没变不该重读")):
            self.assertEqual(outs(), [10, 20, 30])
        with open(p, "w") as f:  # 文件被重写、变短：从头读
            f.write(ev("d", 40) + "\n")
        self.assertEqual(outs(), [40])
        os.remove(p)
        self.assertEqual(outs(), [])
        self.assertNotIn(p, self.cam._LOCAL_CACHE)  # 删掉的文件不留在缓存里

    def test_local_scan_results_are_kept_on_disk_between_processes(self):
        """大一点的记录读到哪、读出了什么存一份在盘上：下一个进程（重启后的 cam serve、cam refresh）接着读新加的部分，
        结果和从头读一样；记录被重写、缓存坏了就不用它；里面没有聊天内容。"""
        import datetime as dt
        cam = self.cam
        now = dt.datetime.now(dt.timezone.utc)

        def ev(mid, out, sess=None, secret="SECRET-CHAT-TEXT"):
            return json.dumps({"type": "assistant", "requestId": "r" + mid, "sessionId": sess,
                               "timestamp": (now - dt.timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
                               "message": {"id": mid, "model": "claude-opus-4-1-20250805", "content": [{"type": "text", "text": secret}],
                                           "usage": {"input_tokens": 1, "output_tokens": out, "cache_read_input_tokens": 7,
                                                     "cache_creation_input_tokens": 30, "service_tier": "standard",
                                                     "cache_creation": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20}}}})
        root = os.path.join(self.tmp, ".claude", "projects")
        p = os.path.join(root, "proj3", "sess-1.jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        since = now - dt.timedelta(days=1)
        rows = lambda: sorted((ts.isoformat(), m, json.dumps(u, sort_keys=True), s) for ts, m, u, s in cam.local_events(since, sessions=True))  # noqa: E731

        def restart():  # 换了一个进程：进程里记的都没了
            cam._LOCAL_CACHE.clear()
            cam._SCAN_SAVED.clear()
            cam._SCAN_PRUNED.clear()
        restart()
        cache = cam.scan_cache_file(root, p)
        starts, real_scan = [], cam._scan_jsonl

        def spy(path, entry):  # 记下每次是从哪个位置接着读的（None：从头读）
            starts.append(None if entry is None else entry[0])
            return real_scan(path, entry)
        with mock.patch.object(cam, "SCAN_CACHE_MIN_BYTES", 0), mock.patch.object(cam, "_scan_jsonl", spy):
            with open(p, "w") as f:
                f.write(ev("a", 10) + "\n" + ev("b", 20, sess="other-session") + "\n")
            first = rows()
            self.assertEqual(len(first), 2)
            self.assertTrue(os.path.exists(cache))
            with open(cache, encoding="utf-8") as f:
                raw = f.read()
            self.assertNotIn("SECRET-CHAT-TEXT", raw)  # 只有时间、模型、数字和 id
            self.assertNotIn("service_tier", raw)
            if os.name != "nt":
                self.assertEqual(os.stat(cache).st_mode & 0o777, 0o600)
                self.assertEqual(os.stat(os.path.dirname(cache)).st_mode & 0o777, 0o700)
            # 重启后：不从头读，接着存盘的位置读新加的一条；结果和从头读一样（金额也一样：5 分钟 / 1 小时两种缓存分开记着）
            size = os.path.getsize(p)
            with open(p, "a") as f:
                f.write(ev("c", 30) + "\n")
            restart()
            second = rows()
            self.assertEqual(starts[-1], size)  # 交给 _scan_jsonl 的是存盘的那份：从上次读到的位置接着读
            restart()
            with mock.patch.dict(os.environ, {"CAM_NO_SCAN_CACHE": "1"}):
                fresh = rows()
            self.assertEqual(second, fresh)
            self.assertEqual(len(second), 3)
            self.assertEqual(sorted(s for _, _, _, s in second), ["other-session", "sess-1", "sess-1"])
            u = json.loads(second[0][2])
            self.assertEqual(cam.message_cost("claude-opus-4-1-20250805", u), cam.message_cost("claude-opus-4-1-20250805", json.loads(ev("a", u["output_tokens"]))["message"]["usage"]))
            # 文件没变：重启后也不用再读记录本身
            restart()
            with mock.patch.object(cam, "json", mock.Mock(wraps=json)) as js:
                self.assertEqual(rows(), second)
            self.assertEqual(starts[-1], os.path.getsize(p))
            self.assertEqual(js.loads.call_count, 0)  # 记录里的行一行都没再解析
            # 记录被重写了（开头变了，还更长）：存盘的那份对不上，从头读
            with open(p, "w") as f:
                f.write(ev("x", 1) + "\n" + ev("y", 2) + "\n" + ev("z", 3) + "\n" + ev("w", 4) + "\n")
            restart()
            self.assertEqual(sorted(json.loads(u)["output_tokens"] for _, _, u, _ in rows()), [1, 2, 3, 4])
            self.assertIsNone(starts[-1])
            # 缓存文件坏了：当没有
            with open(cache, "w", encoding="utf-8") as f:
                f.write("{不是 json")
            restart()
            self.assertEqual(len(rows()), 4)
            # 关掉：不读也不写
            os.unlink(cache)
            restart()
            with mock.patch.dict(os.environ, {"CAM_NO_SCAN_CACHE": "1"}):
                self.assertEqual(len(rows()), 4)
            self.assertFalse(os.path.exists(cache))
            # 记录删掉了：下一个进程把它存的那份也清掉
            restart()
            rows()
            self.assertTrue(os.path.exists(cache))
            os.remove(p)
            restart()
            self.assertEqual(rows(), [])
            self.assertFalse(os.path.exists(cache))
        # 小记录不存（读一遍用不了几毫秒）
        with open(p, "w") as f:
            f.write(ev("s", 5) + "\n")
        restart()
        self.assertEqual(len(rows()), 1)
        self.assertFalse(os.path.exists(cache))
        restart()

    def test_incident_and_diagnostic(self):
        """账号刚出问题那一刻记现场（出口 IP、环境、会话数），同一问题持续着不重复记；用过的出口补 IP 和次数；导出的诊断不含密钥。"""
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.run_cam("import", "--label", "A")
        d = self.data()
        aid = d["accounts"][0]["id"]
        d["region"] = {"loc": "SG", "ip": "1.2.3.4", "org": "Singtel", "city": "Singapore", "ip_type": "residential", "warp": False,
                       "checked_at": self.cam.now_iso(), "env": {"tz": "Asia/Shanghai", "locale": "zh_CN", "proxy": [], "tunnel": None, "dns": [{"ip": "8.8.8.8", "name": "Google", "country": None}]}}
        self.cam.note_account_region(d, aid, "SG", d["region"])
        self.cam.note_account_region(d, aid, "SG", d["region"])
        self.cam.Store().save(d)
        with mock.patch.object(self.cam, "fetch_code_usage", side_effect=self.cam.CamError("登录已失效，无法续期")):
            self.cam.refresh_usage(self.cam.Store(), aid)
            self.cam.refresh_usage(self.cam.Store(), aid)
        acc = self.data()["accounts"][0]
        self.assertEqual(len(acc["incidents"]), 1, acc["incidents"])
        inc = acc["incidents"][0]
        self.assertEqual((inc["kind"], inc["region"]["ip"], inc["region"]["org"], inc["env"]["tz"], inc["sessions"]),
                         ("login_invalid", "1.2.3.4", "Singtel", "Asia/Shanghai", 0))
        self.assertEqual((acc["regions"][0]["loc"], acc["regions"][0]["ip"], acc["regions"][0]["times"]), ("SG", "1.2.3.4", 2))
        store = self.cam.Store()
        rep = self.cam.account_diagnostic(store, store.load(), "A")
        text = self.cam.diagnostic_text(rep)
        for secret in ("rt-A1", "at-A1", "refreshToken", "accessToken"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, json.dumps(rep, ensure_ascii=False))
        for s in ("# cam 账号诊断：A", "登录已失效", "1.2.3.4", "Singtel", "家庭 / 公司宽带", "Asia/Shanghai", "出问题时的现场（最近 1 次）"):
            self.assertIn(s, text)
        # 旧版本记的出口只有地区没有 IP、检测失败时现场是空的：报告照样生成
        d = self.data()
        d["accounts"][0]["regions"].append({"loc": "US", "at": self.cam.now_iso()})
        d["accounts"][0]["incidents"].append({"at": self.cam.now_iso(), "kind": "login_invalid", "error": "x", "region": {}, "env": {}, "sessions": 0})
        store.save(d)
        bare = self.cam.diagnostic_text(self.cam.account_diagnostic(store, store.load(), "A"))
        self.assertIn("US（美国）（运营商未知，类型未知）", bare)
        # 代理地址里的账号密码不进报告、不进面板
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://alice:S3cretPass@proxy.local:8080"}):
            parts = self.cam.proxy_parts()
        self.assertTrue(any(p == "HTTPS_PROXY=http://***@proxy.local:8080" for p in parts), parts)
        self.assertFalse(any("S3cretPass" in p for p in parts))
        self.assertEqual(self.cam.mask_proxy("user:pw@10.0.0.1:3128"), "***@10.0.0.1:3128")
        self.assertEqual(self.cam.mask_proxy("HTTPS 127.0.0.1:7890"), "HTTPS 127.0.0.1:7890")
        self.assertTrue(self.cam.diagnostic_filename(rep).startswith("cam-诊断-A-"))
        pub = self.cam.public_state(store, store.load())["accounts"][0]  # 面板账号详情里直接显示的摘要
        self.assertEqual((pub["last_incident"]["ip"], pub["last_incident"]["text"], pub["exits"][0]["ip"], pub["exits"][0]["times"]),
                         ("1.2.3.4", "登录已失效，无法续期", "1.2.3.4", 2))
        # 命令行和接口
        self.assertEqual(self.run_cam("diag", "A"), 0)
        out = os.path.join(self.tmp, "diag.md")
        self.assertEqual(self.run_cam("diag", "1", "--out", out), 0)
        self.assertIn("## 当前环境", open(out, encoding="utf-8").read())
        token = self.cam.server_token(store)
        srv = self.cam.ThreadingServer(("127.0.0.1", 0), self.cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/accounts/{aid}/diagnostic",
                                     headers={"Authorization": "Bearer " + token})
        with opener.open(req) as r:
            body = json.load(r)
        self.assertIn("1.2.3.4", body["text"])
        self.assertTrue(body["filename"].endswith(".md"))

    def test_diagnostic_usage_before_and_related(self):
        """诊断里：出了什么事（Anthropic 回的原话）、出事前 7 天怎么用的（量、会话、入口、连着用了多久，不含对话内容）、
        用过同一个出口 IP / 前后脚出事的号和最先出事的是谁。"""
        import datetime as dt
        a_id, b_id = self._two_accounts()
        self.login("at-C1", "rt-C1", "uuid-C", "c@x.com")
        self.run_cam("import", "--label", "C")
        store = self.cam.Store()
        d = self.data()
        c_id = d["accounts"][2]["id"]
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        iso = lambda delta: (now - delta).isoformat()  # noqa: E731
        d["switch_log"] = [{"at": iso(dt.timedelta(days=3)), "id": a_id}]
        accs = {a["id"]: a for a in d["accounts"]}
        accs[a_id]["regions"] = [{"loc": "SG", "at": iso(dt.timedelta(hours=2)), "times": 5, "ip": "1.1.1.1", "ips": ["1.1.1.1", "2.2.2.2"]}]
        accs[a_id]["incidents"] = [{"at": iso(dt.timedelta(hours=1)), "kind": "forbidden", "error": "HTTP 403：This organization has been disabled.",
                                    "region": {"ip": "1.1.1.1", "loc": "SG"}, "env": {}, "sessions": 2}]
        accs[b_id]["regions"] = [{"loc": "US", "at": iso(dt.timedelta(days=1)), "times": 2, "ip": "2.2.2.2"}]
        accs[b_id]["incidents"] = [{"at": iso(dt.timedelta(hours=2)), "kind": "login_invalid", "error": "x", "region": {"ip": "2.2.2.2"}, "env": {}}]
        accs[c_id]["regions"] = [{"loc": "JP", "at": iso(dt.timedelta(days=1)), "times": 1, "ip": "3.3.3.3"}]
        accs[c_id]["incidents"] = [{"at": iso(dt.timedelta(minutes=30)), "kind": "forbidden", "error": "y", "region": {"ip": "3.3.3.3"}, "env": {}}]
        store.save(d)
        root = os.path.join(self.tmp, ".claude", "projects", "p1")
        os.makedirs(root, exist_ok=True)

        def ev(mid, ago, sid, out=10):
            return json.dumps({"type": "assistant", "requestId": "r" + mid, "sessionId": sid,
                               "timestamp": (now - ago).isoformat().replace("+00:00", "Z"),
                               "message": {"id": mid, "model": "claude-opus-5-5", "usage": {"input_tokens": 100, "output_tokens": out}}})

        def head(sid, entry):
            return json.dumps({"type": "user", "sessionId": sid, "entrypoint": entry, "version": "2.1.0",
                               "message": {"role": "user", "content": "TOPSECRET-PROMPT"}})
        h = dt.timedelta(hours=1)
        with open(os.path.join(root, "s-cli.jsonl"), "w") as f:  # 人在终端里用：连着 3 个小时，出事后那条不算，10 天前的不算
            f.write("\n".join([head("s-cli", "cli"), ev("m1", 5 * h, "s-cli"), ev("m2", 4 * h, "s-cli"), ev("m3", 3 * h, "s-cli"),
                               ev("m4", h / 2, "s-cli"), ev("m0", 240 * h, "s-cli")]) + "\n")
        with open(os.path.join(root, "s-bot.jsonl"), "w") as f:  # 脚本自动跑，和上面同一个小时
            f.write("\n".join([head("s-bot", "sdk-cli"), ev("b1", 4 * h, "s-bot", 50)]) + "\n")
        rep = self.cam.account_diagnostic(store, store.load(), "A")
        ub = rep["usage_before"]
        self.assertEqual((ub["messages"], ub["sessions"], ub["output"], ub["peak_sessions"], ub["longest_hours"], ub["after_incident"]),
                         (4, 2, 80, 2, 3, True))
        self.assertEqual({e["entrypoint"]: e["sessions"] for e in ub["entrypoints"]}, {"cli": 1, "sdk-cli": 1})
        self.assertEqual((ub["versions"], ub["last_at"]), (["2.1.0"], (now - 3 * h).isoformat()))
        rel = rep["related"]
        self.assertEqual(rel["ips"], ["1.1.1.1", "2.2.2.2"])
        self.assertEqual([(r["label"], r["shared_ips"], r["near"]) for r in rel["accounts"]], [("B", ["2.2.2.2"], True), ("C", [], True)])
        self.assertEqual((rel["first"]["label"], [e["label"] for e in rel["events"]]), ("B", ["B", "A", "C"]))
        text = self.cam.diagnostic_text(rep)
        for want in ("## 出了什么事", "Anthropic 回的原话：HTTP 403：This organization has been disabled.",
                     "前后 24 小时内这台电脑上还有 2 个号也出了事，其中 1 个和这个号用过同一个出口 IP；最先出事的是“B”",
                     "## 出事前 7 天怎么用的", "共 4 条回复、2 个会话", "命令行（人在终端里用） 1 个会话", "脚本自动跑（claude -p） 1 个会话",
                     "Claude Code 2.1.0", "同一个小时里最多 2 个会话一起用", "最长连着 3 个小时都在用", "出事前 2 小时",
                     "## 用过同一个出口 IP 的号", "这个号用过的出口 IP：1.1.1.1、2.2.2.2", "B：共用过 2.2.2.2", "· 最先出事",
                     "C：没共用过出口", "最先出事的是“B”", "这个地区用过的 IP：1.1.1.1、2.2.2.2",
                     "## 疑点", "**同一个出口 IP 上用过 2 个号，另外有 1 个也出过事**：和“B”共用过 2.2.2.2",
                     "共记到 5 次；cam 没开的时候出口变了记不到",
                     "**有脚本 / 程序在自动跑**：脚本自动跑（claude -p） 1 个会话", "具体因为哪一条被处理的只有 Anthropic 知道"):
            self.assertIn(want, text)
        self.assertEqual([f["key"] for f in rep["red_flags"]], ["shared_ip", "scripted"])
        self.assertLess(text.index("## 出了什么事"), text.index("## 疑点"))
        self.assertLess(text.index("## 疑点"), text.index("## 现在的问题"))
        for secret in ("TOPSECRET-PROMPT", "rt-A1", "at-A1"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, json.dumps(rep, ensure_ascii=False))
        # 没出过事、也没有别的号相关：照样生成，说清楚
        d = self.data()
        for a in d["accounts"]:
            a.pop("incidents", None)
            a["regions"] = []
        d["switch_log"] = []
        store.save(d)
        text = self.cam.diagnostic_text(self.cam.account_diagnostic(store, store.load(), "B"))
        self.assertNotIn("## 出了什么事", text)
        self.assertIn("## 最近 7 天怎么用的", text)
        self.assertIn("这段时间本机没有这个号的记录", text)
        self.assertIn("这台电脑上没有别的号用过同样的出口 IP", text)
        self.assertIn("## 疑点\n- cam 记到的东西里没有明显不对劲的地方", text)

    def test_diagnostic_red_flags(self):
        """诊断里的“疑点”：只用已经记下的东西，把不对劲的地方直接点出来：到过不支持的地区、几个地区来回换（换了几次、最快隔多久）、
        出事前刚换过地区、出事时的出口不是平时用的、出事前后出口换了地区、机房 IP、同一个出口 IP 上的号、用法反常、时区和出口对不上。"""
        import datetime as dt
        now = dt.datetime(2026, 12, 5, 12, 0, tzinfo=dt.timezone.utc)
        iso = lambda **kw: (now - dt.timedelta(**kw)).isoformat()  # noqa: E731
        rep = {
            "regions": [
                {"loc": "US", "at": iso(hours=1), "first_at": iso(days=6), "times": 4, "ip": "5.5.5.5", "org": "Vultr", "ip_type": "hosting"},
                {"loc": "SG", "at": iso(hours=3), "first_at": iso(days=20), "times": 30, "ip": "1.1.1.1", "org": "Singtel", "ip_type": "residential"},
                {"loc": "HK", "at": iso(days=2), "first_at": iso(days=2), "times": 1}],
            "region_moves": [{"at": iso(hours=1), "from": "SG", "to": "US", "last_at": iso(hours=3)},
                             {"at": iso(days=1), "from": "US", "to": "SG", "last_at": iso(days=1, hours=5)},
                             {"at": iso(days=2), "from": "SG", "to": "HK", "last_at": iso(days=3)}],
            "incidents": [{"at": iso(minutes=30), "kind": "forbidden", "env": {"tz": "Asia/Shanghai"},
                           "region": {"loc": "US", "ip": "5.5.5.5", "org": "Vultr", "ip_type": "hosting"},
                           "region_after": {"loc": "JP", "ip": "7.7.7.7"}}],
            "related": {"accounts": [{"id": "b", "label": "B", "shared_ips": ["5.5.5.5"], "incidents": [], "near": False},
                                     {"id": "c", "label": "C", "shared_ips": ["5.5.5.5", "1.1.1.1"], "incidents": [], "near": False},
                                     {"id": "d", "label": "D", "shared_ips": [], "incidents": [{"at": iso(hours=2), "kind": "forbidden"}], "near": True}]},
            "usage_before": {"supported": True, "messages": 900, "peak_sessions": 4, "peak_at": iso(hours=5), "longest_hours": 14,
                             "longest_from": iso(hours=20), "night_days": 3, "night_messages": 120,
                             "entrypoints": [{"entrypoint": "cli", "name": "命令行（人在终端里用）", "sessions": 3},
                                             {"entrypoint": "sdk-cli", "name": "脚本自动跑（claude -p）", "sessions": 5}]},
            "env": {"tz": "Asia/Shanghai", "tz_cc": ["CN"]}, "region": {"loc": "US"}}
        flags = {f["key"]: f for f in self.cam.red_flags(rep)}
        self.assertEqual(list(flags), ["unsupported_region", "multi_region", "moved_before_incident", "incident_exit", "exit_changed",
                                       "ip_type", "shared_ip", "parallel", "nonstop", "night", "scripted", "timezone"])
        self.assertEqual(flags["unsupported_region"]["flag"], "出口到过不在支持名单里的地区：HK（香港）")
        self.assertEqual(flags["multi_region"]["flag"], "这个号在 3 个国家 / 地区用过：US（美国）、SG（新加坡）、HK（香港）")
        for want in ("最近记下 3 次换地区，来回换的有 新加坡 ⇄ 美国", "已经在美国，隔了 2 小时"):
            self.assertIn(want, flags["multi_region"]["detail"])
        self.assertEqual(flags["moved_before_incident"]["flag"], "出事前 24 小时内换过 2 次地区")
        self.assertEqual(flags["incident_exit"]["flag"], "出事时出口在美国，这个号平时主要在新加坡用")
        self.assertEqual(flags["exit_changed"]["flag"], "出事前后出口换了地区：美国 → 日本")
        self.assertEqual(flags["ip_type"]["flag"], "出事时的出口是机房 / 云服务器")
        self.assertIn("出事时：US（美国） 5.5.5.5（Vultr，机房 / 云服务器）", flags["ip_type"]["detail"])
        self.assertEqual(flags["shared_ip"]["flag"], "同一个出口 IP 上用过 3 个号")  # D 没共用过出口，不算
        self.assertIn("和“B”、“C”共用过 1.1.1.1、5.5.5.5", flags["shared_ip"]["detail"])
        self.assertEqual([flags[k]["flag"] for k in ("parallel", "nonstop", "night", "scripted")],
                         ["同一个小时里 4 个会话一起在用", "连着 14 个小时没停过", "3 天半夜（0–6 点）都在用", "有脚本 / 程序在自动跑"])
        self.assertEqual(flags["timezone"]["flag"], "出事时系统时区 Asia/Shanghai 指向中国大陆，出口在美国")  # 现场没记国家：时区没变就用现在的
        self.assertIn("Anthropic 按人实际所在地判断", flags["timezone"]["detail"])
        # 老记录没有逐次的换地区：两个地区用的时间段有交叉，也看得出来回换过
        old = dict(rep, region_moves=[], incidents=[], related={}, usage_before={}, env={},
                   regions=[{"loc": "TW", "at": iso(hours=1), "first_at": iso(days=9), "times": 6},
                            {"loc": "SG", "at": iso(days=2), "first_at": iso(days=5), "times": 3}])
        flags = self.cam.red_flags(old)
        self.assertEqual([f["key"] for f in flags], ["multi_region"])
        self.assertIn("台湾和新加坡的时间段有交叉，中间来回换过", flags[0]["detail"])
        # 先后用的（时间段不交叉）不说来回换；没出过事看现在的时区和出口
        seq = dict(old, env={"tz": "Asia/Taipei", "tz_cc": ["TW"]}, region={"loc": "SG"},
                   regions=[{"loc": "SG", "at": iso(hours=1), "first_at": iso(days=2), "times": 6},
                            {"loc": "TW", "at": iso(days=3), "first_at": iso(days=9), "times": 3}])
        flags = self.cam.red_flags(seq)
        self.assertEqual([f["key"] for f in flags], ["multi_region", "timezone"])
        self.assertNotIn("来回换", flags[0]["detail"])
        self.assertEqual((flags[1]["flag"], flags[1]["detail"]), ("系统时区 Asia/Taipei 指向台湾，出口在新加坡", "出差或者经过代理都会这样"))
        # 一个地区、家庭宽带、两个号共用出口但都没出过事、用得不多：没有疑点
        calm = {"regions": [{"loc": "SG", "at": iso(hours=1), "times": 9, "ip": "1.1.1.1", "ip_type": "residential"}],
                "incidents": [{"at": iso(hours=1), "kind": "login_invalid", "region": {"loc": "SG", "ip": "1.1.1.1", "ip_type": "residential"},
                               "env": {"tz": "Asia/Singapore"}}],
                "related": {"accounts": [{"id": "b", "label": "B", "shared_ips": ["1.1.1.1"], "incidents": [], "near": False}]},
                "usage_before": {"supported": True, "messages": 20, "peak_sessions": 2, "peak_at": iso(hours=5), "longest_hours": 3,
                                 "longest_from": iso(hours=6), "night_days": 1, "night_messages": 2,
                                 "entrypoints": [{"entrypoint": "cli", "name": "命令行（人在终端里用）", "sessions": 2}]},
                "env": {"tz": "Asia/Singapore", "tz_cc": ["SG"]}, "region": {"loc": "SG"}}
        self.assertEqual(self.cam.red_flags(calm), [])

    def test_incident_forbidden_switch_and_fresh_exit(self):
        """403 被拒、切换时才发现登录失效，都记现场；出事时手里的出口是旧的，出事后测到出口补一份，面板、诊断、体检都说出来。"""
        import datetime as dt
        a_id, _ = self._two_accounts()  # 当前是 B，A 不在用
        store = self.cam.Store()
        d = self.data()
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20)).replace(microsecond=0).isoformat()
        d["region"] = {"loc": "SG", "ip": "9.9.9.9", "org": "Singtel", "ip_type": "residential", "checked_at": old,
                       "env": {"tz": "Asia/Shanghai", "proxy": ["HTTPS_PROXY=http://127.0.0.1:7890"], "tunnel": None}}
        store.save(d)
        # 1. 用量接口答 403：单独一种“访问被拒绝”，标异常，记现场；出口是 20 分钟前测的
        with mock.patch.object(self.cam, "fetch_code_usage", side_effect=self.cam.CamError("HTTP 403：This organization has been disabled.")):
            self.cam.refresh_usage(store, a_id)
            self.cam.refresh_usage(store, a_id)  # 同一个问题持续着，不重复记
        acc = self._acc(a_id)
        self.assertEqual([i["kind"] for i in acc["incidents"]], ["forbidden"])
        self.assertEqual((acc["incidents"][0]["region"]["ip"], acc["incidents"][0]["region"]["checked_at"]), ("9.9.9.9", old))
        pub = next(p for p in self.cam.public_state(store, store.load())["accounts"] if p["id"] == a_id)
        self.assertEqual([i["kind"] for i in pub["health"]["issues"]], ["forbidden"])
        self.assertEqual(pub["health"]["level"], "error")
        li = pub["last_incident"]
        self.assertEqual((li["text"], li["ip"], li["after"]), ("访问被拒绝（HTTP 403）", "9.9.9.9", None))
        self.assertGreaterEqual(li["exit_age"], 1199)
        line = self.cam.incident_checks(pub, "A")[0]
        self.assertIn("出过事：访问被拒绝（HTTP 403）；当时出口 SG（新加坡） 9.9.9.9（Singtel）（出事前 ", line["text"])
        self.assertIn("有代理", line["text"])
        self.assertIn("cam diag A", line["advice"])
        text = self.cam.diagnostic_text(self.cam.account_diagnostic(store, store.load(), "A"))
        self.assertIn("出事后没有重测到", text)
        # 2. 出事后测到出口（换成了 US 1.2.3.4）：补进这条现场，面板 / 诊断 / 体检都说换了
        self.cam.check_region(store, max_age=0)
        inc = self._acc(a_id)["incidents"][0]
        self.assertEqual((inc["region"]["ip"], inc["region_after"]["ip"], inc["region_after"]["loc"]), ("9.9.9.9", "1.2.3.4", "US"))
        self.assertEqual(list(inc["region_after"]), list(self.cam.INCIDENT_REGION_KEYS))
        pub = next(p for p in self.cam.public_state(store, store.load())["accounts"] if p["id"] == a_id)
        self.assertEqual({k: pub["last_incident"]["after"][k] for k in ("loc", "ip", "same")}, {"loc": "US", "ip": "1.2.3.4", "same": False})
        self.assertIn("出事后重测换成了 US（美国） 1.2.3.4", self.cam.incident_checks(pub, "A")[0]["text"])
        text = self.cam.diagnostic_text(self.cam.account_diagnostic(store, store.load(), "A"))
        self.assertIn("重测的出口：US（美国） 1.2.3.4", text)
        self.assertIn("（换了）", text)
        self.cam.check_region(store, max_age=0)  # 再测一次：已经补过的不动
        self.assertEqual(self._acc(a_id)["incidents"][0]["region_after"], inc["region_after"])
        # 3. 切换时才发现 A 的登录失效（refresh token 被拒绝）：没切，A 的状态变成“登录已失效”，这一刻也记现场
        sec = store.load_secret(a_id)
        sec["claudeAiOauth"]["expiresAt"] = self._expired_ms()
        store.save_secret(a_id, sec)
        MockAnthropic.refresh_map = {}
        with self.assertRaises(self.cam.CamError) as cm:
            self.cam.switch_code_account(store, a_id, force=True)
        self.assertIn("没有切换", str(cm.exception))
        acc = self._acc(a_id)
        self.assertEqual([i["kind"] for i in acc["incidents"]], ["login_invalid", "forbidden"])
        self.assertIn("登录已失效", acc["usage"]["error"])
        self.assertEqual(acc["usage"]["error_fp"], acc["token_fp"])
        self.assertEqual(acc["incidents"][0]["region"]["ip"], "1.2.3.4")  # 这时手里的出口是刚测的
        self.assertNotEqual(self.data()["active"]["claude_code"], a_id)
        pub = next(p for p in self.cam.public_state(store, store.load())["accounts"] if p["id"] == a_id)
        self.assertIn("login_invalid", [i["kind"] for i in pub["health"]["issues"]])
        # 后台那一轮（不替它续）只会得到“登录过期了”，盖不掉“登录已失效”，也不再记一笔
        self.cam.refresh_usage(store, a_id, allow_token_refresh=False)
        acc = self._acc(a_id)
        self.assertIn("登录已失效", acc["usage"]["error"])
        self.assertEqual(len(acc["incidents"]), 2)

    def test_panel_responses_are_gzipped_when_the_browser_accepts_it(self):
        """面板页面和接口回复：浏览器说能收 gzip 就压缩（手机、隔着 Tailscale 打开快很多）；不收的照旧，小回复不压。"""
        import gzip
        store = self.cam.Store()
        for i in range(4):  # 几个账号，状态接口的回复才够大
            self.cam.add_account(store, "claude_web", f"网页号{i}")
        token = self.cam.server_token(store)
        srv = self.cam.ThreadingServer(("127.0.0.1", 0), self.cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        def get(path, enc=None, auth=False):
            h = {"Accept-Encoding": enc} if enc else {}
            if auth:
                h["Authorization"] = "Bearer " + token
            try:
                with opener.open(urllib.request.Request(base + path, headers=h)) as r:
                    return r.headers.get("Content-Encoding"), r.headers.get("Vary"), r.read()
            except urllib.error.HTTPError as e:  # 404 这类：也看头
                return e.headers.get("Content-Encoding"), e.headers.get("Vary"), e.read()
        enc, vary, body = get("/", "gzip, deflate, br")
        self.assertEqual((enc, vary), ("gzip", "Accept-Encoding"))
        html = gzip.decompress(body)
        self.assertIn(b"<html", html[:500].lower())
        self.assertLess(len(body), len(html) / 2)
        enc, _, plain = get("/")
        self.assertIsNone(enc)
        self.assertEqual(plain, html)
        enc, _, body = get("/api/state", "gzip", auth=True)
        self.assertEqual(enc, "gzip")
        self.assertIn("accounts", json.loads(gzip.decompress(body)))
        enc, _, _ = get("/api/nope", "gzip", auth=True)  # 小回复不压
        self.assertIsNone(enc)
        self.assertTrue(self.cam.accepts_gzip("gzip;q=1.0, br"))
        self.assertTrue(self.cam.accepts_gzip("*"))
        self.assertFalse(self.cam.accepts_gzip("gzip;q=0, br"))
        self.assertFalse(self.cam.accepts_gzip("deflate, br"))
        self.assertFalse(self.cam.accepts_gzip(None))

    def test_flag_font_for_browsers_without_flags(self):
        """Windows 上的 Edge、Chrome 和桌面版显示不了国旗：面板先在画布上试，显示不了才去取自带的国旗字体。
        字体不用令牌、不再 gzip、能缓存；桌面版的面板服务和桌面版界面用的是同一个文件。"""
        store = self.cam.Store()
        token = self.cam.server_token(store)
        srv = self.cam.ThreadingServer(("127.0.0.1", 0), self.cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/flags.woff2", headers={"Accept-Encoding": "gzip"})
        with opener.open(req) as r:
            body, h = r.read(), r.headers
        with open(os.path.join(ROOT, "web", "flags.woff2"), "rb") as f:
            self.assertEqual(body, f.read())
        self.assertTrue(body.startswith(b"wOF2"))
        self.assertEqual(h.get("Content-Type"), "font/woff2")
        self.assertIsNone(h.get("Content-Encoding"))
        self.assertIn("max-age", h.get("Cache-Control"))
        panel = self.cam.panel_html()
        self.assertIn('url("/flags.woff2")', panel)
        self.assertIn('classList.add("flagfont")', panel)
        self.assertIn('.flagfont .flag { font-family: "CamFlags"', panel)
        with open(os.path.join(ROOT, "desktop", "src-tauri", "src", "server.rs"), encoding="utf-8") as f:
            rs = f.read()
        self.assertIn('include_bytes!("../../../web/flags.woff2")', rs)
        self.assertIn('path == "/flags.woff2"', rs)
        with open(os.path.join(ROOT, "desktop", "src", "flags.ts"), encoding="utf-8") as f:
            self.assertIn('from "../../web/flags.woff2"', f.read())
        with open(os.path.join(ROOT, "desktop", "src", "main.tsx"), encoding="utf-8") as f:
            self.assertIn("loadFlagFontIfNeeded();", f.read())

    def test_completion_scripts_and_account_names(self):
        """Tab 补全：第一个词补子命令，switch / open 这些后面补账号名（cam _names，只读账号库）。"""
        store = self.cam.Store()
        self.cam.add_account(store, "claude_web", "网页号")
        self.cam.add_account(store, "claude_desktop", "桌面号")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.cam.main(["_names"]), 0)
        self.assertEqual(out.getvalue().splitlines(), ["网页号", "桌面号"])
        for shell, marker in (("bash", "complete -o default -F _cam_complete cam"), ("zsh", "compdef _cam_complete cam"),
                              ("powershell", "Register-ArgumentCompleter -Native -CommandName cam")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.cam.main(["completion", shell]), 0)
            text = out.getvalue()
            self.assertIn(marker, text)
            self.assertIn("switch", text)
            self.assertIn("cam _names", text)
            self.assertNotIn(" hook ", text)
        bash = shutil.which("bash")
        if bash and not self.cam.IS_WIN:
            script = os.path.join(self.tmp, "c.bash")
            with open(script, "w", encoding="utf-8") as f:
                f.write(self.cam.completion_script("bash", ["switch", "usage", "open"]))
            self.assertEqual(subprocess.run([bash, "-n", script]).returncode, 0)
            r = subprocess.run([bash, "-c", f'source "{script}"; COMP_WORDS=(cam sw); COMP_CWORD=1; _cam_complete; echo "${{COMPREPLY[@]}}"'],
                               capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), "switch")

    def test_desktop_lsof_lookup_is_remembered_per_process(self):
        """macOS 上认桌面版用的哪个目录要调 lsof（几百毫秒）：同一个进程查到一次就记着；没查到的下次再查，退出了的就忘掉。"""
        calls = []

        def fake(pid):
            calls.append(pid)
            return "/profiles/a" if pid == 7 else None
        self.cam._LSOF_PROFILES.clear()
        with mock.patch.object(self.cam, "_desktop_profile_from_files", side_effect=fake):
            self.assertEqual(self.cam._desktop_profile_cached(7, "Claude"), "/profiles/a")
            self.assertEqual(self.cam._desktop_profile_cached(7, "Claude"), "/profiles/a")
            self.assertIsNone(self.cam._desktop_profile_cached(8, "Claude"))
            self.assertIsNone(self.cam._desktop_profile_cached(8, "Claude"))
        self.assertEqual(calls, [7, 8, 8])
        self.cam._LSOF_PROFILES.clear()

    @unittest.skipUnless(os.name == "nt", "只在 Windows 上真跑一次合并后的 PowerShell 查询")
    def test_windows_merged_powershell_queries_really_work(self):
        rows = self.cam.windows_processes(0)
        self.assertIn(os.getpid(), [r[0] for r in rows])
        me = next(r for r in rows if r[0] == os.getpid())
        self.assertTrue(me[1].lower().endswith(".exe"), me)
        env = self.cam.windows_env(0)
        self.assertTrue(env["culture"], env)
        self.assertIsInstance(env["dns"], list)

    def test_process_parents_and_kill_really_work_on_this_machine(self):
        """真查一次这台机器的父进程表（Linux 读 /proc，macOS 用 ps，Windows 用 PowerShell），再真结束一个进程：
        只动测试自己刚开的那个子进程。"""
        cam = self.cam
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        try:
            with mock.patch.dict(os.environ):
                os.environ.pop("CAM_TEST_PROC_ROOT", None)  # 这一条看真的进程表，不看 setUp 里那个假的 /proc
                table = cam.process_parents()
            self.assertIn(os.getpid(), table)
            self.assertEqual(table[child.pid][0], os.getpid(), table.get(child.pid))
            self.assertTrue(table[child.pid][1], table[child.pid])
            self.assertEqual(cam.process_ancestors(child.pid, table)[0], os.getpid())
            self.assertEqual(cam.launched_from(child.pid, table), cam.LAUNCHED_BY_CAM)  # 上级就是这个进程自己
            cam._kill_pid(child.pid)
            child.wait(timeout=30)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_alerts_in_the_background_round(self):
        """后台一轮里的提醒：7 天额度快满、用满的号过了重置时间说“恢复了”、快到期，都只提醒一次。"""
        a_id, b_id = self._two_accounts()  # 当前登录 B
        store = self.cam.Store()
        soon = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=2)).isoformat()
        later = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=3)).isoformat()
        with store.lock():
            d = store.load()
            for acc in d["accounts"]:
                if acc["id"] == a_id:  # 不是当前号，5 小时用满了，两秒后重置
                    acc["usage"] = {"five_hour": {"utilization": 100, "resets_at": soon}}
                    acc["manual"] = {"expires_at": (dt.date.today() + dt.timedelta(days=1)).isoformat()}
                else:  # 当前号 7 天快满
                    acc["usage"] = {"seven_day": {"utilization": 93, "resets_at": later}}
            store.save(d)
        st = {}
        first = [t for t, _ in self.cam.due_alerts(store.load(), st)]
        self.assertEqual(first, ["B 的 7 天额度已用 93%", "A 还有 1 天到期（" + (dt.date.today() + dt.timedelta(days=1)).isoformat() + "）"])
        self.assertEqual(list(st["exhausted"]), [f"{a_id}|five_hour|{soon}"])
        self.assertEqual(self.cam.due_alerts(store.load(), st), [])  # 都提醒过了
        later_now = time.time() + 5
        self.assertEqual([t for t, _ in self.cam.due_alerts(store.load(), st, now=later_now)], ["A 的 5 小时额度恢复了"])
        self.assertEqual(st["exhausted"], {})
        self.assertEqual(self.cam.due_alerts(store.load(), st, now=later_now), [])

    def test_menubar_launcher_fix(self):
        """老版本写的启动脚本（弹窗不常驻，点一下卡半秒）：插件按当时的模式重跑一次安装脚本改写；没装、已是新版的不动，失败也只试一次。"""
        plugins = os.path.join(self.tmp, "plugins")
        os.makedirs(plugins)
        store = self.cam.Store()
        cam_menu = self._menu_plugin()
        path = os.path.join(plugins, self.cam.MENUBAR_PLUGIN)
        runs = []

        def fake_run(cmd, **kw):
            runs.append((cmd, kw.get("env", {}).get("CAM_PYTHON")))
            return mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.dict(os.environ, {"CAM_SWIFTBAR_DIR": plugins}), mock.patch.object(cam_menu.subprocess, "run", side_effect=fake_run):
            st = {}
            cam_menu.launcher_fix(store, st)  # 没装
            self.assertEqual(runs, [])
            with open(path, "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\n# <swiftbar.persistentWebView>false</swiftbar.persistentWebView>\n# <swiftbar.type>streamable</swiftbar.type>\nexec python3 cam_menu.py stream\n")
            cam_menu.launcher_fix(store, st)
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0][0][2], "--stream")  # 保持它现在的模式
            self.assertTrue(runs[0][0][1].endswith(os.path.join("swiftbar", "install.sh")), runs[0])
            self.assertEqual(runs[0][1], sys.executable)
            cam_menu.launcher_fix(store, st)  # 假的安装脚本没改文件：不再重跑
            cam_menu.launcher_fix(store, cam_menu.load_state(store))  # 下一分钟的新进程从状态文件里知道试过了
            self.assertEqual(len(runs), 1)
            with open(path, "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\n# <swiftbar.persistentWebView>true</swiftbar.persistentWebView>\nexec python3 cam_menu.py\n")
            cam_menu.launcher_fix(store, {})  # 新版的启动脚本不动
            self.assertEqual(len(runs), 1)

    def test_menubar_settings(self):
        """卡片小面板“设置”页：动画模式看启动脚本、图标样式记在 prefs；改模式重跑安装脚本（这里不真跑）。"""
        plugins = os.path.join(self.tmp, "plugins")
        os.makedirs(plugins)
        store = self.cam.Store()
        with mock.patch.dict(os.environ, {"CAM_SWIFTBAR_DIR": plugins}):
            st = self.cam.menubar_settings(store)
            self.assertEqual((st["available"], st["installed"], st["mode"], st["icon"]), (True, False, None, "bars"))
            with open(os.path.join(plugins, self.cam.MENUBAR_PLUGIN), "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\n# <swiftbar.type>streamable</swiftbar.type>\nexec python3 cam_menu.py stream\n")
            self.assertEqual(self.cam.menubar_settings(store)["mode"], "stream")
            r = self.cam.save_menubar_settings(store, {"icon": "lamp"})
            self.assertEqual((r["icon"], store.load()["prefs"]["menu_icon"], r["restarting"]), ("lamp", "lamp", False))
            with self.assertRaises(self.cam.CamError):
                self.cam.save_menubar_settings(store, {"icon": "neon"})
            for icon in ("ring", "rings", "twobar", "lampbadge", "bars"):  # 六种图标都能选
                self.assertEqual(self.cam.save_menubar_settings(store, {"icon": icon})["icon"], icon)
            # 图标旁边写什么：默认名字 + 5 小时；按固定顺序存、去掉重复；空列表是只要图标；不认识的项不收
            self.assertEqual(st["text"], ["name", "five"])
            r = self.cam.save_menubar_settings(store, {"text": ["sessions", "seven", "name", "name"]})
            self.assertEqual((r["text"], store.load()["prefs"]["menu_text"]), (["name", "seven", "sessions"], ["name", "seven", "sessions"]))
            self.assertEqual(self.cam.save_menubar_settings(store, {"text": []})["text"], [])
            for bad in (["name", "color"], "name", None):
                with self.assertRaises(self.cam.CamError):
                    self.cam.save_menubar_settings(store, {"text": bad})
            self.assertEqual(store.load()["prefs"]["menu_text"], [])
            self.assertEqual(self.cam.menu_text_items({"menu_text": "x"}), ["name", "five"])  # 记坏了当默认
            self.cam.save_menubar_settings(store, {"icon": "lamp", "text": ["name", "five"]})
            self.assertFalse(self.cam.save_menubar_settings(store, {"mode": "stream"})["restarting"])  # 已经是流式，不动
            ran = []
            fake = lambda cmd, **kw: (ran.append(cmd), types.SimpleNamespace(returncode=0, stdout="", stderr=""))[1]  # noqa: E731
            # 安装脚本和重启应用都必须模拟：真实 Popen 会把临时 HOME / 假接口带进 SwiftBar，
            # 再由插件启动测试目录里的后台面板，测试结束后仍占着真实端口。
            with mock.patch.object(self.cam.subprocess, "run", side_effect=fake), \
                    mock.patch.object(self.cam.subprocess, "Popen") as restart:
                r = self.cam.save_menubar_settings(store, {"mode": "classic"})
            self.assertEqual(restart.call_count, int(self.cam.IS_MAC))
            if self.cam.IS_MAC:
                args, kwargs = restart.call_args
                self.assertEqual(args[0][:2], ["bash", "-c"])
                self.assertIn('open -a SwiftBar', args[0][2])
                self.assertTrue(kwargs["start_new_session"])
            self.assertTrue(r["restarting"])
            self.assertTrue(ran and ran[0][0] == "bash" and ran[0][1].replace("\\", "/").endswith("extras/swiftbar/install.sh")
                            and ran[0][2] == "--classic", ran)  # Windows 上是反斜杠
            fail = lambda cmd, **kw: types.SimpleNamespace(returncode=1, stdout="", stderr="没装 SwiftBar")  # noqa: E731
            with mock.patch.object(self.cam.subprocess, "run", side_effect=fail), self.assertRaises(self.cam.CamError):
                self.cam.save_menubar_settings(store, {"mode": "classic"})

    def test_menubar_command(self):
        """cam menubar（cam tray）：把菜单栏 / 托盘小工具叫出来；--restart 退出再打开。这里不真的打开任何东西。"""
        cam = self.cam
        plugins = os.path.join(self.tmp, "plugins")
        os.makedirs(plugins)
        plugin = os.path.join(plugins, cam.MENUBAR_PLUGIN)

        def go(argv, running=False, open_rc=0):
            runs, started, out, err = [], [], io.StringIO(), io.StringIO()

            def fake_run(cmd, **kw):
                runs.append(list(cmd))
                return subprocess.CompletedProcess(cmd, open_rc, b"", b"Unable to find application named 'SwiftBar'" if open_rc else b"")

            with mock.patch.object(cam, "swiftbar_running", lambda: running), \
                    mock.patch.object(cam.subprocess, "run", fake_run), \
                    mock.patch.object(cam.subprocess, "Popen", lambda *a, **k: started.append((a, k))), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cam.main(argv)
            return rc, runs, started, out.getvalue(), err.getvalue()

        # Linux：没有这个小工具，告诉用户用面板
        with mock.patch.object(cam, "IS_MAC", False), mock.patch.object(cam, "IS_WIN", False):
            rc, runs, started, out, err = go(["menubar"])
        self.assertEqual((rc, runs, started), (1, [], []))
        self.assertIn("cam panel", err)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".claude-accounts")), "这个命令不碰账号库")

        with mock.patch.object(cam, "IS_MAC", True), mock.patch.object(cam, "IS_WIN", False), \
                mock.patch.dict(os.environ, {"CAM_SWIFTBAR_DIR": plugins}):
            rc, runs, started, out, err = go(["menubar"])  # 还没装：说怎么装，不去打开 SwiftBar
            self.assertEqual((rc, runs, started), (1, [], []))
            self.assertIn("还没装菜单栏小工具", err)
            self.assertIn(os.path.join("extras", "swiftbar", "install.sh"), err)
            with open(plugin, "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\nexec python3 cam_menu.py\n")
            rc, runs, started, out, err = go(["menubar"])  # 装了、没在运行：打开
            self.assertEqual((rc, runs, started), (0, [["open", "-a", "SwiftBar"]], []))
            self.assertIn("已打开菜单栏小工具", out)
            self.assertIn("按 ⌃⌥⌘C 打开菜单", out)
            rc, runs, started, out, err = go(["tray"], running=True)  # 在运行：只让它重画一次；tray 是同一个命令
            self.assertEqual((rc, runs, started), (0, [["open", "-g", "swiftbar://refreshallplugins"]], []))
            self.assertIn("已经在运行", out)
            rc, runs, started, out, err = go(["menubar", "--restart"], running=True)  # 退出再打开，放在新会话里跑
            self.assertEqual((rc, runs), (0, []))
            (cmd,), kw = started[0]
            self.assertEqual(cmd, ["/bin/sh", "-c", cam.SWIFTBAR_RESTART])
            self.assertTrue(kw["start_new_session"])
            self.assertIn("正在重启", out)
            rc, runs, started, out, err = go(["menubar", "--restart"])  # 本来就没在运行：打开就行
            self.assertEqual((rc, runs, started), (0, [["open", "-a", "SwiftBar"]], []))
            rc, runs, started, out, err = go(["menubar"], open_rc=1)  # SwiftBar 被删了：说清楚，不装作打开了
            self.assertEqual(rc, 1)
            self.assertIn("没能打开 SwiftBar", err)
            self.assertIn("Unable to find application", err)
            self.assertNotIn("已打开", out)
            # 快捷键的前缀在启动脚本里改过：照改过的说；设成空的是不注册，就不提
            with open(plugin, "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\nexport CAM_MENU_HOTKEY=CTRL+SHIFT+CMD  # 和别的程序撞了\nexec python3 cam_menu.py\n")
            self.assertIn("按 ⌃⇧⌘C 打开菜单", go(["menubar"])[3])
            with open(plugin, "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\nexport CAM_MENU_HOTKEY=\nexec python3 cam_menu.py\n")
            out = go(["menubar"])[3]
            self.assertTrue(out.endswith("右键是菜单\n"), out)
            self.assertNotIn("在任何应用里按", out)
        if os.name != "nt":
            self.assertEqual(subprocess.run(["sh", "-n", "-c", cam.SWIFTBAR_RESTART]).returncode, 0)  # 语法对

        # Windows：和安装脚本放进“启动”文件夹的是同一条命令；--restart 先结束正在运行的那个
        tray = [(4321, r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", "powershell.exe",
                 r'powershell.exe -NoProfile -File "C:\cam\extras\windows-tray\cam-tray.ps1"', None),
                (77, r"C:\Python\python.exe", "python.exe", r"python cam.py serve", None)]
        left = []
        win = {"WINDIR": r"C:\Windows", "APPDATA": os.path.join(self.tmp, "appdata")}
        with mock.patch.object(cam, "IS_MAC", False), mock.patch.object(cam, "IS_WIN", True), \
                mock.patch.object(cam, "BG_FLAGS", 0), mock.patch.object(cam, "NO_WINDOW", {}), \
                mock.patch.object(cam.time, "sleep", lambda s: None), mock.patch.dict(os.environ, win), \
                mock.patch.object(cam, "windows_processes", lambda max_age=0: left.pop(0) if left else []):
            rc, runs, started, out, err = go(["menubar"])
            self.assertEqual((rc, runs), (0, []))  # 不查进程：已经在运行的话新起的那个自己退出
            (cmd,), kw = started[0]
            self.assertTrue(cmd[0].endswith("conhost.exe"), cmd)
            self.assertEqual(cmd[1], "--headless")
            self.assertTrue(cmd[2].endswith("powershell.exe"), cmd)
            self.assertEqual(cmd[3:10], ["-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", cam.tray_script()])
            self.assertTrue(os.path.isfile(cam.tray_script()))
            self.assertIn("已启动托盘小工具", out)
            self.assertIn("不会自己运行", out)  # “启动”文件夹里没有那个快捷方式
            startup = os.path.join(win["APPDATA"], "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
            os.makedirs(startup)
            open(os.path.join(startup, cam.TRAY_LINK), "w").close()
            left[:] = [tray, tray, []]  # 结束以后第二次看才没了
            rc, runs, started, out, err = go(["tray", "--restart"])
            self.assertEqual((rc, runs), (0, [["taskkill", "/PID", "4321", "/F"]]))  # 只结束托盘那一个
            self.assertEqual(len(started), 1)
            self.assertIn("已重启托盘小工具", out)
            self.assertNotIn("不会自己运行", out)

            def broken(max_age=0):
                raise OSError("PowerShell 查进程出错")

            with mock.patch.object(cam, "windows_processes", broken):
                rc, runs, started, out, err = go(["menubar", "--restart"])
            self.assertEqual((rc, runs, started), (1, [], []))  # 查不出来就不乱动
            self.assertIn("没有重启", err)
            self.assertIn("重启托盘小工具", err)
        # 补全里有它
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cam.main(["completion", "bash"]), 0)
        self.assertIn(" menubar ", out.getvalue())

    def test_local_window_usage(self):
        """当前窗口里本机用了多少：按切换记录归属、按窗口起点截断、按模型的周额度只算那个模型。"""
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.run_cam("import", "--label", "A")
        d = self.data()
        a_id = d["accounts"][0]["id"]
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)

        def ev(mid, hours_ago, model, out, cache_read=0):
            return json.dumps({"type": "assistant", "requestId": "r" + mid,
                               "timestamp": (now - dt.timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z"),
                               "message": {"id": mid, "model": model,
                                           "usage": {"input_tokens": 10, "output_tokens": out, "cache_read_input_tokens": cache_read}}})
        p = os.path.join(self.tmp, ".claude", "projects", "proj1", "w.jsonl")
        with open(p, "w") as f:
            f.write("\n".join([ev("m1", 1, "claude-opus-5-5", 1000, 100000), ev("m1", 1, "claude-opus-5-5", 1000, 100000),
                               ev("m2", 2, "claude-fable-5-1", 2000), ev("m3", 30, "claude-fable-5-1", 500),
                               ev("m4", 200, "claude-opus-5-5", 9999)]) + "\n")
        usage = {"five_hour": {"utilization": 20, "resets_at": (now + dt.timedelta(hours=2.5)).isoformat()},
                 "seven_day": {"utilization": 10, "resets_at": (now + dt.timedelta(days=5)).isoformat()},
                 "models": [{"name": "Fable", "utilization": 8, "resets_at": (now + dt.timedelta(days=5)).isoformat()}]}
        # 没有切换记录：都算当前账号
        d["switch_log"] = []
        got = self.cam.local_window_usage(d, {a_id: usage}, now)[a_id]["windows"]
        self.assertEqual(got["five_hour"]["messages"], 2)          # m1（去重）、m2；m3 在 5 小时窗口之前
        self.assertEqual(got["five_hour"]["tokens"], 3020)
        self.assertAlmostEqual(got["five_hour"]["cost_usd"], (10 * 4 + 1000 * 20 + 100000 * 0.2 + 10 * 10 + 2000 * 50) / 1e6, places=4)
        self.assertEqual(got["seven_day"]["messages"], 3)          # m4 在 7 天窗口之前
        self.assertEqual(got["Fable"]["messages"], 2)              # 只算 Fable 的
        self.assertEqual(got["Fable"]["tokens"], 2520)
        # 一小时前切到了别的号：之后的消息不算 A 的，最早一次切换之前的算不出来
        d["switch_log"] = [{"id": a_id, "at": (now - dt.timedelta(hours=10)).isoformat()},
                           {"id": "bbbb", "at": (now - dt.timedelta(hours=1.5)).isoformat()}]
        got = self.cam.local_window_usage(d, {a_id: usage}, now)[a_id]["windows"]
        self.assertEqual(got["five_hour"]["messages"], 1)          # 只有 m2
        self.assertEqual(got["seven_day"]["messages"], 1)          # m3 在第一次切换之前
        self.assertEqual(self.cam.local_window_usage(d, {a_id: {"five_hour": None}}, now), {})

    def test_auto_import_on_ls(self):
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.assertEqual(self.run_cam("ls"), 0)
        self.login("at-B1", "rt-B1", "uuid-B", "b@x.com")
        self.assertEqual(self.run_cam(), 0)
        d = self.data()
        self.assertEqual(sorted(a["email"] for a in d["accounts"]), ["a@x.com", "b@x.com"])
        # 再运行不会重复导入
        self.run_cam("ls")
        self.assertEqual(len(self.data()["accounts"]), 2)

    def test_renewal_keeps_original_day(self):
        import datetime as dt
        self.run_cam("add-web", "--label", "W")
        self.run_cam("set", "W", "--expires", "2025-01-31", "--auto-renew")
        m = self.data()["accounts"][0]["manual"]
        self.assertEqual(m["renew_day"], 31)
        d = dt.date.fromisoformat(m["expires_at"])
        import calendar
        self.assertEqual(d.day, min(31, calendar.monthrange(d.year, d.month)[1]))

    def _two_accounts(self, a_expires=None):
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com", expires_ms=a_expires)
        self.run_cam("import", "--label", "A")
        self.login("at-B1", "rt-B1", "uuid-B", "b@x.com")
        self.run_cam("import", "--label", "B")
        d = self.data()
        return d["accounts"][0]["id"], d["accounts"][1]["id"]

    def test_rules_dir_and_time(self):
        import datetime as dt
        a_id, b_id = self._two_accounts()
        work = os.path.join(self.tmp, "work")
        os.makedirs(os.path.join(work, "proj", "sub"))
        os.makedirs(os.path.join(self.tmp, "workshop"))
        self.assertEqual(self.run_cam("rule", "add-dir", work, "A"), 0)
        self.assertEqual(self.run_cam("rule", "add-dir", os.path.join(work, "proj"), "B"), 0)
        self.assertEqual(self.run_cam("rule", "add-dir", work, "nobody"), 1)
        d = self.data()
        self.assertEqual(self.cam.match_dir_rule(d, os.path.join(work, "x"))["account"], a_id) if os.path.isdir(os.path.join(work, "x")) else None
        self.assertEqual(self.cam.match_dir_rule(d, work)["account"], a_id)
        self.assertEqual(self.cam.match_dir_rule(d, os.path.join(work, "proj", "sub"))["account"], b_id)  # 最长匹配
        self.assertIsNone(self.cam.match_dir_rule(d, os.path.join(self.tmp, "workshop")))  # 不是前缀误判

        # 时间规则：周一到周五 9-18 用 A；22:00-02:00（跨午夜）用 B
        store = self.cam.Store()
        self.cam.save_rules(store, {"rules": d["rules"] + [
            {"type": "time", "days": "1-5", "start": "09:00", "end": "18:00", "account": a_id},
            {"type": "time", "days": [5], "start": "22:00", "end": "02:00", "account": b_id}]})
        d = self.data()
        mon10 = dt.datetime(2026, 10, 12, 10, 0)  # 周一
        sat10 = dt.datetime(2026, 10, 17, 10, 0)
        fri23 = dt.datetime(2026, 10, 16, 23, 0)
        sat01 = dt.datetime(2026, 10, 17, 1, 0)
        sun01 = dt.datetime(2026, 10, 18, 1, 0)
        self.assertEqual(self.cam.match_time_rule(d, mon10)["account"], a_id)
        self.assertIsNone(self.cam.match_time_rule(d, sat10))
        self.assertEqual(self.cam.match_time_rule(d, fri23)["account"], b_id)
        self.assertEqual(self.cam.match_time_rule(d, sat01)["account"], b_id)
        self.assertIsNone(self.cam.match_time_rule(d, sun01))

        # 当前是 B；进入周一 10 点的时间段 → 切到 A
        res = self.cam.apply_time_rules(store, mon10)
        self.assertTrue(res and res[2])
        self.assertEqual(self.live()[0]["accessToken"], "at-A1")
        # 时间段内手动切回 B，规则不会再改回去
        self.run_cam("switch", "B")
        self.assertIsNone(self.cam.apply_time_rules(store, mon10.replace(hour=11)))
        self.assertEqual(self.live()[0]["accessToken"], "at-B1")
        # 离开时间段再进入，才会再次生效
        self.cam.apply_time_rules(store, sat10)
        res = self.cam.apply_time_rules(store, mon10)
        self.assertEqual(self.live()[0]["accessToken"], "at-A1")

        with self.assertRaises(self.cam.CamError):
            self.cam.save_rules(store, {"rules": [{"type": "time", "days": "8", "start": "1:00", "end": "2:00", "account": a_id}]})
        with self.assertRaises(self.cam.CamError):
            self.cam.save_rules(store, {"rules": [{"type": "time", "days": "1", "start": "25:00", "end": "2:00", "account": a_id}]})
        with self.assertRaises(self.cam.CamError):
            self.cam.save_rules(store, {"alert_threshold": 0})
        self.assertEqual(self.run_cam("rule", "ls"), 0)

    @unittest.skipIf(os.name == "nt", "用 sh 脚本模拟 claude，Windows 上跳过")
    def test_cam_claude_wrapper_args(self):
        a_id, b_id = self._two_accounts()
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        fake = os.path.join(bindir, "claude")
        out = os.path.join(self.tmp, "args.txt")
        with open(fake, "w") as f:
            f.write(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {out}\n")
        os.chmod(fake, 0o755)
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        self.run_cam("rule", "add-dir", work, "A")
        import subprocess
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ.get("PATH", ""))
        r = subprocess.run([sys.executable, os.path.join(HERE, "cam.py"), "claude", "--resume", "-p", "hi there"],
                           cwd=work, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(open(out).read().splitlines(), ["--resume", "-p", "hi there"])
        self.assertEqual(self.live()[0]["accessToken"], "at-A1")

    def test_launch_prompt_mentions_official_incident_without_deducting(self):
        """官方状态页有公告：不扣环境评分，启动 claude 前照样说一声（不然撞上官方故障会以为是自己这边的问题），不问、直接启动。"""
        self._two_accounts()
        store = self.cam.Store()
        MockAnthropic.status_summary = "incident"
        self.cam.check_region(store, max_age=0)
        d = self.data()
        self.assertIn(next(r for r in self.cam.risk_items(d) if r["kind"] == "status")["level"], ("warn", "bad"))
        self.assertEqual(self.cam.risk_score(self.cam.risk_items(d))["score"], 100)
        self.assertEqual([e["score"] for e in d["risk_log"]], [100])  # 不扣分，也就不记成一次分数变化
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertTrue(self.cam.risk_prompt_before_launch(store, ask=lambda _: self.fail("不该问"), interactive=True))
        self.assertIn("环境评分 100/100", err.getvalue())
        self.assertIn("Anthropic 官方状态页", err.getvalue())
        self.assertIn("不扣环境评分", err.getvalue())

    def test_launch_risk_prompt_tiers(self):
        a_id, b_id = self._two_accounts()
        store = self.cam.Store()
        asked = []

        def ask_with(answer):
            def ask(prompt):
                asked.append(prompt)
                return answer
            return ask

        # 100 分：不问，直接启动。没检测过时只快速问一次 claude.ai 的出口，完整检测交给后台进程（测试里关掉了）
        MockAnthropic.calls = []
        self.assertTrue(self.cam.risk_prompt_before_launch(store, ask=ask_with(""), interactive=True))
        self.assertEqual(asked, [])
        self.assertEqual([c[1] for c in MockAnthropic.calls], ["/cdn-cgi/trace"])
        self.assertIsNone(self.data().get("region"))
        # 出口不在名单：不看分数，要输入“继续”
        MockAnthropic.trace_loc = "CN"
        self.cam.check_region(store, max_age=0)
        self.assertFalse(self.cam.risk_prompt_before_launch(store, ask=ask_with(""), interactive=True))
        self.assertFalse(self.cam.risk_prompt_before_launch(store, ask=ask_with("y"), interactive=True))
        self.assertTrue(self.cam.risk_prompt_before_launch(store, ask=ask_with("继续"), interactive=True))
        self.assertIn("输入「继续」", asked[-1])
        # 非交互：只打印，照常启动
        self.assertTrue(self.cam.risk_prompt_before_launch(store, ask=ask_with(""), interactive=False))
        # 关掉提醒 / 环境变量临时关掉
        self.assertEqual(self.run_cam("risk", "--off"), 0)
        self.assertFalse(self.cam.risk_prefs(self.data())["risk_prompt"])
        self.assertTrue(self.cam.risk_prompt_before_launch(store, ask=ask_with(""), interactive=True))
        self.assertEqual(self.run_cam("risk", "--on"), 0)
        os.environ["CAM_NO_RISK_PROMPT"] = "1"
        try:
            self.assertTrue(self.cam.risk_prompt_before_launch(store, ask=ask_with(""), interactive=True))
        finally:
            os.environ.pop("CAM_NO_RISK_PROMPT")
        # 出口回到美国但时区指向香港：历史出口变化只记录，时区和账号地区仍扣分，继续验证各档提醒
        MockAnthropic.trace_loc = "US"
        os.environ["CAM_TEST_TZ"] = "Asia/Hong_Kong=HK"
        self.cam.check_region(store, max_age=0)  # 时区随出口一起缓存，改了要重新检测
        try:
            sc = self.cam.risk_score(self.cam.risk_items(self.data()))
            self.assertEqual(sc["score"], 55)  # 时区指向不支持地区 25 + 当前账号两地使用 20；恢复后的出口变化不扣分
            prefs = self.cam.risk_prefs(self.data())
            self.assertEqual(self.cam.launch_tier(60, "supported", prefs), "remind")
            self.assertEqual(self.cam.launch_tier(59, "supported", prefs), "confirm")
            self.assertEqual(self.cam.launch_tier(29, "supported", prefs), "strong")
            self.assertEqual(self.cam.launch_tier(100, "unsupported", prefs), "strong")
            self.assertEqual(self.cam.launch_tier(95, "supported", prefs), "ok")
            # 55 分：默认 60 以下问 y/N，默认不继续
            asked.clear()
            self.assertFalse(self.cam.risk_prompt_before_launch(store, ask=ask_with("n"), interactive=True))
            self.assertTrue(self.cam.risk_prompt_before_launch(store, ask=ask_with("Y"), interactive=True))
            self.assertIn("[y/N]", asked[-1])
            # 阈值调到 confirm 30 / strong 20 后，55 分只提醒不问
            self.assertEqual(self.run_cam("risk", "--confirm", "30", "--strong", "20"), 0)
            asked.clear()
            self.assertTrue(self.cam.risk_prompt_before_launch(store, ask=ask_with(""), interactive=True))
            self.assertEqual(asked, [])
            self.assertEqual(self.run_cam("risk", "--confirm", "70", "--strong", "80"), 1)  # strong 不能高于 confirm
            self.assertEqual(self.run_cam("risk"), 0)
        finally:
            os.environ["CAM_TEST_TZ"] = "America/New_York=US"

    def test_menubar_plugin(self):
        os.environ["CAM_MENU_NO_NOTIFY"] = "1"
        os.environ["CAM_MENU_REFRESH_MIN"] = "0"
        os.environ["CAM_MENU_MINI"] = "0"  # 测试里不去起 cam serve（卡片小面板要它）
        sys.path.insert(0, os.path.join(HERE, "..", "extras", "swiftbar"))
        import cam_menu
        cam_menu = importlib.reload(cam_menu)
        cam_menu.cam = self.cam
        store = self.cam.Store()
        lines = []
        cam_menu.render(store, cam_menu.background_work(store), out=lines.append, rich=False)  # 这里测文字版；图形版见 test_menubar_rich_layout
        self.assertTrue(lines[0].startswith("Claude ⚠"))
        # 没账号时给两个点了就在终端里跑的入口：存下当前登录（cam import）、登录另一个号（cam login）
        self.assertTrue(any('param2="import" terminal=true' in l for l in lines), lines)
        self.assertTrue(any('param2="login" terminal=true' in l for l in lines), lines)
        # 后台归 cam serve 做时，它记的错误也显示出来：没账号时放在最上面，截短、完整内容在悬停提示里
        write(os.path.join(store.root, self.cam.SERVE_STATE), json.dumps({"pid": 1, "last_error": "自动导入：没有权限读 x。sudo chown me x"}))
        lines = []
        cam_menu.render(store, {"bg_owner": "other"}, out=lines.append, rich=False)
        self.assertIn(f"⚠ 自动导入：没有权限读 x。sudo chown me x | color={cam_menu.RED} length={cam_menu.LINE}", lines)
        os.remove(os.path.join(store.root, self.cam.SERVE_STATE))
        # 登录后插件运行一次就自动保存，标题显示账号
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.login_then = None
        lines = []
        cam_menu.render(store, cam_menu.background_work(store), out=lines.append, rich=False)
        self.assertIn("a@x.com", lines[0])
        self.login("at-B1", "rt-B1", "uuid-B", "b@x.com")
        lines = []
        cam_menu.render(store, cam_menu.background_work(store), out=lines.append, rich=False)
        switch_lines = [l for l in lines if 'param2="switch"' in l]
        self.assertTrue(switch_lines, lines)
        self.assertTrue(all("|" in l for l in lines if l != "---"))

    def test_menubar_rich_layout(self):
        # macOS 上菜单栏图标是额度环、每个账号下面一行进度条图：SwiftBar 的 image 参数，浅色、深色两张 PNG，
        # 画两倍像素再用 width / height 定成点数（Retina 上才清楚）；套餐放进 badge。Windows 托盘不认这些，仍用文字进度条
        cam_menu = self._menu_plugin()
        MockAnthropic.tokens = {"at-A1": {"u5": 10.0, "u7": 5.0, "email": "a@x.com", "plan": "max"},
                                "at-B1": {"u5": 75.0, "u7": 30.0, "email": "b@x.com", "plan": "max"}}
        self._two_accounts()  # 当前是 B
        self.assertEqual(self.run_cam("usage"), 0)
        store = self.cam.Store()
        lines = []
        cam_menu.render(store, {}, out=lines.append, rich=True)
        title = lines[0]
        self.assertTrue(title.startswith("B 75% | image="), title)  # 百分比是文字（系统字体清楚），图标只是四格信号
        self.assertIn(" width=16 height=16", title)
        pics = re.search(r"image=(\S+)", title).group(1).split(",")
        self.assertEqual(len(pics), 2)
        for pic in pics:
            png = base64.b64decode(pic)
            self.assertTrue(png.startswith(b"\x89PNG"))
            self.assertEqual(struct.unpack(">II", png[16:24]), (16 * cam_menu.SCALE, 16 * cam_menu.SCALE))  # 16 点 × 像素倍数
            self.assertIn(b"pHYs", png)
        # 红绿灯：没会话在跑、没问题时标题只有一行（右下角绿点），菜单第一行写“空闲 · 一切正常”
        self.assertEqual(lines[1], "---")
        self.assertTrue(lines[2].startswith("● 空闲 · 一切正常 | size=12 color=" + cam_menu.GREEN), lines[2])
        # 开着 claude 但没在执行（等你输入）：还是绿的，标题一行，第一行写着几个会话开着
        with mock.patch.object(self.cam, "running_claude_processes", return_value=[(1, "claude"), (2, "claude")]), \
                mock.patch.object(self.cam, "claude_activity", return_value=False):
            idle = []
            cam_menu.render(store, {}, out=idle.append, rich=True)
        self.assertEqual(idle[1], "---", idle[:3])
        self.assertTrue(idle[2].startswith("● 空闲 · 2 个 claude 会话开着 | size=12 color=" + cam_menu.GREEN), idle[2])
        # 有 claude 会话真在执行任务：橙点，标题两行实心 / 空心交替（SwiftBar 每 5 秒换一张），第二行不进下拉菜单、不带快捷键
        with mock.patch.object(self.cam, "running_claude_processes", return_value=[(1, "claude"), (2, "claude")]), \
                mock.patch.object(self.cam, "claude_activity", return_value=True):
            busy = []
            cam_menu.render(store, {}, out=busy.append, rich=True)
        self.assertEqual(busy[2], "---", busy[:3])
        self.assertTrue(busy[0].startswith("B 75% | image=") and busy[1].startswith("B 75% | image="), busy[:2])
        self.assertNotEqual(busy[0].split("image=")[1].split()[0], busy[1].split("image=")[1].split()[0])  # 两张图不一样
        self.assertTrue(all(" dropdown=false" in l for l in busy[:2]), busy[:2])
        self.assertIn(" shortcut=", busy[0])
        self.assertNotIn(" shortcut=", busy[1])
        self.assertNotIn("dropdown=false", lines[0])
        self.assertTrue(busy[3].startswith("● 2 个会话 · 正在回答 | size=12 color=" + cam_menu.YELLOW), busy[3])  # 看不出是哪个在回答
        # 流式模式：一帧就是整份菜单，标题只有一行；工作中时相邻两帧的图标不一样（橙灯呼吸），空闲时每帧都一样
        cam_menu.STREAMING = True
        try:
            with mock.patch.object(self.cam, "running_claude_processes", return_value=[(1, "claude")]), \
                    mock.patch.object(self.cam, "claude_activity", return_value=True):
                f0, f1 = cam_menu.stream_frame(store, {}, 0.0), cam_menu.stream_frame(store, {}, 0.25)
            self.assertEqual(cam_menu.LAST_LIGHT[2], "pulse")
            self.assertNotEqual(f0, f1)
            self.assertEqual(f0.split("\n---\n")[0].count("\n"), 0)  # 第一个 --- 前只有一行标题
            self.assertNotIn(" dropdown=false", f0)
            self.assertTrue(f0.startswith("B 75% | image="), f0[:40])
            # 模式两行当开关：打勾的是现在的模式，另一行点了就切
            self.assertIn('param2="mode" param3="classic"', f0)
            self.assertIn("--流式：插件常驻，动画顺滑 | size=12 checked=true", f0)  # 模式和样式收在“更多”子菜单里
            self.assertTrue(any('param2="mode" param3="stream"' in l for l in lines), lines[-8:])
            self.assertTrue(any(l.startswith("--经典") and l.endswith(" checked=true") for l in lines), lines[-8:])
            # 图标样式两行当开关：默认信号格打勾；选红绿灯后记在账号库 prefs 里，标题的图换了、红绿灯那行打勾
            self.assertTrue(any(l.startswith("--信号格") and l.endswith(" checked=true") for l in lines), lines[-4:])
            self.assertTrue(any('param2="icon" param3="lamp"' in l for l in lines), lines[-4:])
            self.assertEqual(cam_menu.set_icon_from_menu(store, "lamp"), 0)
            self.assertEqual(store.load()["prefs"]["menu_icon"], "lamp")
            lamp = []
            cam_menu.render(store, {}, out=lamp.append, rich=True)
            self.assertNotEqual(lamp[0].split("image=")[1].split()[0], lines[0].split("image=")[1].split()[0])
            self.assertTrue(any(l.startswith("--红绿灯") and l.endswith(" checked=true") for l in lamp), lamp[-4:])
            cam_menu.set_icon_from_menu(store, "bars")
            i0, i1 = cam_menu.stream_frame(store, {}, 0.0), cam_menu.stream_frame(store, {}, 0.25)
            self.assertEqual(cam_menu.LAST_LIGHT[2], "")
            self.assertEqual(i0, i1)
        finally:
            cam_menu.STREAMING = False
        rows = [l for l in lines[2:] if l.startswith(("A |", "B |"))]  # 从 --- 后面数，不算标题行
        self.assertEqual(len(rows), 2, lines)
        self.assertTrue(all('badge="Max' in l for l in rows), rows)
        # 全局快捷键：标题行 +C 打开菜单；账号行 +1 / +2 按添加顺序（当前号 B 排在最前，但它是第二个加的）
        self.assertTrue(title.endswith(" shortcut=CTRL+OPTION+CMD+C"), title)
        # 标题行带卡片小面板的 href + webview（本机 cam serve 的 /mini）；CAM_MENU_MINI=0、起不来或是桌面版的服务就不带
        self.assertNotIn("webview=", title)
        cam_menu.MINI = True
        fresh = mock.patch.object(cam_menu.cam, "serve_outdated", return_value=False)  # 后台 cam serve 的代码不旧
        fresh.start()
        self.addCleanup(fresh.stop)
        try:
            with mock.patch.object(cam_menu.cam, "ensure_panel", return_value=(8787, "tok")), \
                 mock.patch.object(cam_menu.cam, "mini_available", return_value=True):
                lines2 = []
                cam_menu.render(store, {}, out=lines2.append, rich=True)
            w, h = cam_menu.mini_size(store.load()["accounts"])
            self.assertIn(f" href=http://127.0.0.1:8787/mini?t=tok webview=true webvieww={w} webviewh={h} shortcut=", lines2[0])
            # 弹窗高度按“额度”“用量”“会话”页签里最高的那个算（换页签时弹窗变不了大小）。“额度”页：当前的 Claude Code 号一张大卡，
            # 其余的号一行两张，两个号以上多一块汇总；到上限就整页上下滑；API、网页号不在卡片里。“用量”页每个 Claude Code 号一行（最多算四行）
            M = cam_menu
            code = {"kind": "claude_code"}
            usage = lambda n: M.MINI_USAGE + M.MINI_UROW * max(1, min(4, n))
            size = lambda quota, n=1: min(M.MINI_MAX, M.MINI_BASE + M.MINI_TABS + max(quota, usage(n), M.MINI_SESSIONS))
            self.assertEqual(M.mini_usage_height([code] * 9), usage(4))
            self.assertEqual(M.mini_usage_height([{"kind": "claude_desktop"}]), usage(1))
            one = cam_menu.mini_size([code])[1]
            self.assertEqual(w, cam_menu.MINI_WIDTH)
            self.assertEqual(M.mini_quota_height([code]), M.MINI_BIG)
            self.assertEqual(one, size(M.MINI_BIG))
            self.assertEqual(cam_menu.mini_size([code, {"kind": "api"}])[1], one)
            self.assertEqual(M.mini_quota_height([code] * 2), M.MINI_BIG + M.MINI_ROW + M.MINI_SUM)  # 大卡下面一行小卡，多的是汇总
            self.assertEqual(M.mini_quota_height([code] * 3), M.MINI_BIG + M.MINI_ROW + M.MINI_SUM)  # 另外两个号同一行
            self.assertEqual(M.mini_quota_height([code] * 4), M.MINI_BIG + 2 * M.MINI_ROW + M.MINI_SUM)
            self.assertLessEqual(cam_menu.mini_size([code] * 3)[1], M.MINI_MAX)  # 大卡加一行两个小号放得下，不用滑
            self.assertEqual(cam_menu.mini_size([code] * 40)[1], cam_menu.MINI_MAX)
            web, desk = {"kind": "claude_web"}, {"kind": "claude_desktop"}
            self.assertEqual(cam_menu.mini_size([code, web])[1], one)  # 网页号不进卡片
            self.assertEqual(M.mini_quota_height([code, desk]), M.MINI_BIG + M.MINI_ROW + M.MINI_SUM)  # 桌面号是小卡，和其余 Code 号排在一起
            self.assertEqual(M.mini_quota_height([code, code, desk]), M.MINI_BIG + M.MINI_ROW + M.MINI_SUM)
            self.assertEqual(M.mini_quota_height([desk]), M.MINI_ROW)  # 没有 Code 号：没有大卡，都是小卡
            self.assertEqual(M.mini_quota_height([desk, desk]), M.MINI_ROW + M.MINI_SUM)
            self.assertEqual(M.mini_quota_height([]), M.MINI_ROW)  # 一个号都没有：放一行“还没有账号”
            self.assertEqual(cam_menu.mini_size([desk])[1], size(M.MINI_ROW))
            # 8787 上是桌面版的服务（没有 /mini 页）：在下一个空端口另起一个 cam serve 给卡片用，不是干脆不给卡片；桌面版的服务不动
            told = []
            cam_menu.notify = lambda title, body: told.append(title)
            ensure = lambda store, port=8787, need_mini=False: (8788, "tok") if need_mini else (8787, "tok")
            with mock.patch.object(cam_menu.cam, "ensure_panel", side_effect=ensure), \
                 mock.patch.object(cam_menu.cam, "mini_available", lambda port, token: port == 8788), \
                 mock.patch.object(cam_menu.cam, "restart_stale_serve", return_value=False) as rs:
                lines2 = []
                cam_menu.render(store, {}, out=lines2.append, rich=True)
            self.assertIn("href=http://127.0.0.1:8788/mini?t=tok webview=true", lines2[0])
            self.assertFalse(rs.called)
            self.assertEqual(told, [])
            # 后台 cam serve 的代码过时（code_stamp 对不上）：结束它、起新的，通知一次
            with mock.patch.object(cam_menu.cam, "ensure_panel", return_value=(8787, "tok")), \
                 mock.patch.object(cam_menu.cam, "mini_available", return_value=True), \
                 mock.patch.object(cam_menu.cam, "serve_outdated", return_value=True), \
                 mock.patch.object(cam_menu.cam, "restart_stale_serve", return_value=True) as rs:
                lines2 = []
                cam_menu.render(store, {}, out=lines2.append, rich=True)
            self.assertTrue(rs.called)
            self.assertIn("webview=true", lines2[0])
            self.assertEqual(told, ["面板已更新"])
            # 过时但没能重启（找不到它的进程）：先用旧的那份卡片，提醒一次怎么手动弄，之后不再每轮提醒；不是干脆不给卡片
            told.clear()
            cam_menu._STALE_TOLD = False
            for _ in range(2):
                with mock.patch.object(cam_menu.cam, "ensure_panel", return_value=(8787, "tok")), \
                     mock.patch.object(cam_menu.cam, "mini_available", return_value=True), \
                     mock.patch.object(cam_menu.cam, "serve_outdated", return_value=True), \
                     mock.patch.object(cam_menu.cam, "restart_stale_serve", return_value=False):
                    lines2 = []
                    cam_menu.render(store, {}, out=lines2.append, rich=True)
                self.assertIn("href=http://127.0.0.1:8787/mini?t=tok webview=true", lines2[0])
            self.assertEqual(told, ["卡片用的还是旧代码"])
            cam_menu._STALE_TOLD = False
            # 流式模式靠源文件的修改时间认出代码更新
            self.assertEqual(len(cam_menu.source_stamp()), 2)
            with mock.patch.object(cam_menu.cam, "ensure_panel", side_effect=self.cam.CamError("起不来")):
                lines2 = []
                cam_menu.render(store, {}, out=lines2.append, rich=True)
            self.assertNotIn("webview=", lines2[0])
        finally:
            cam_menu.MINI = False
        self.assertTrue(rows[0].startswith("B |") and rows[0].endswith(" shortcut=CTRL+OPTION+CMD+2"), rows)
        self.assertTrue(rows[1].endswith(" shortcut=CTRL+OPTION+CMD+1"), rows)
        self.assertFalse(any("alternate=true" in l for l in lines), lines)  # 不再有按 Option 才显示的邮箱行：macOS 26 上会和正常行一起显示
        # 名字宽度规则：汉字算 2、字母算 1，12 以内直接显示；邮箱或太宽就显示序号
        for label, numbered in (("工作号", False), ("Pro号-CC", False), ("主力Max号", False), ("一二三四五六", False),
                                ("一二三四五六七", True), ("abcdefghijklm", True), ("b@x.com", True), ("", True)):
            self.assertEqual(cam_menu.needs_number({"label": label}), numbered, label)
        bars = [l for l in lines if "size=11" in l and "| image=" in l]
        self.assertEqual(len(bars), 2, lines)
        self.assertTrue(any(l.startswith("5 小时 75%，") and "7 天 30%" in l for l in bars), bars)
        self.assertTrue(all(" width=56 height=6" in l for l in bars), bars)
        self.assertNotIn("▰", "\n".join(lines))
        # macOS 26 上 SwiftBar 高亮时会给带 color 的行重排标题，图标、图片就丢了：rich 模式里带图的行一律不带 color
        for l in lines[1:]:  # 标题行是菜单栏按钮，不是菜单项，带 color 没事
            text, _, params = l.partition(" | ")
            if "image=" in params:
                self.assertFalse(re.search(r"(^| )color=", params), l)
        # 菜单栏放不下长名字：名字是邮箱或超过 6 个字时显示序号（和 cam 列表、快捷键的数字一致），账号行前面也标上序号
        self.assertEqual(cam_menu.title_name({"label": "工作号"}, 1), "工作号")
        self.assertEqual(cam_menu.title_name({"label": "a@x.com", "email": "a@x.com"}, 2), "2号")
        self.assertEqual(cam_menu.title_name({"label": "一二三四五六七"}, 3), "3号")
        self.assertEqual(self.run_cam("set", "B", "--label", "b@x.com"), 0)
        lines = []
        cam_menu.render(store, {}, out=lines.append, rich=True)
        self.assertTrue(lines[0].startswith("2号 75% | image="), lines[0])
        self.assertTrue(any(l.startswith("--起个短名") and 'param2="panel"' in l for l in lines), lines)  # 显示序号时账号子菜单里提示起名
        self.assertTrue(any(l.startswith("2 · b@x.com | sfimage=checkmark.circle.fill") and "shortcut=CTRL+OPTION+CMD+2" in l for l in lines), lines)
        self.assertEqual(self.run_cam("set", "2", "--label", "B"), 0)
        self.assertEqual([cam_menu.level_of(p) for p in (10, 70, 90)], ["ok", "warn", "bad"])
        self.assertNotEqual(cam_menu.quota_ring(10, 0), cam_menu.quota_ring(90, 0))
        self.assertNotEqual(cam_menu.quota_bar(75, 0), cam_menu.quota_bar(75, 1))  # 深色模式另一张
        # 不传 rich：macOS 上开，别处关
        lines = []
        cam_menu.render(store, {}, out=lines.append)
        self.assertEqual("| image=" in lines[0], self.cam.IS_MAC)  # sfimage= 里也有 image=，要连竖线一起比
        if not self.cam.IS_MAC:
            self.assertIn("▰", "\n".join(lines))
        # CAM_MENU_HOTKEY 设成空就一个快捷键都不注册
        cam_menu.HOTKEY = ""
        lines = []
        cam_menu.render(store, {}, out=lines.append, rich=True)
        self.assertNotIn("shortcut=", "\n".join(lines))

    def test_menubar_lamp_icon(self):
        """红绿灯（三盏灯）样式：图标 10×18 点、按 2 倍像素画（SwiftBar 在 Retina 上按 2 倍重画，一个图像素对一个屏幕像素）；
        呼吸和闪的每一帧亮着的灯都看得清（不会暗到和灯体一个颜色），没亮的灯只是淡淡的；信号格呼吸时每格渐亮。"""
        import zlib
        cam_menu = self._menu_plugin()

        def pixels(png):  # 解开自己写的 PNG：每行开头一个过滤字节 0，后面是 RGBA
            w, h = struct.unpack(">II", png[16:24])
            pos, idat = 8, b""
            while pos < len(png):
                n, tag = struct.unpack(">I4s", png[pos:pos + 8])
                if tag == b"IDAT":
                    idat += png[pos + 8:pos + 8 + n]
                pos += 12 + n
            raw, stride = zlib.decompress(idat), 1 + w * 4
            return w, h, lambda x, y: tuple(raw[y * stride + 1 + x * 4:y * stride + 5 + x * 4])

        S = cam_menu.SCALE
        self.assertEqual(S, 2)
        self.assertEqual((cam_menu.icon_size("lamp"), cam_menu.icon_size("bars")), ((12, 20), (16, 16)))
        orange = lambda px: px[0] >= 200 and 100 <= px[1] <= 200 and px[2] <= 110 and px[3] >= 240  # noqa: E731
        # 黄闪：工作中亮半秒灭半秒（phase 0–0.25 亮、0.25–0.5 灭，再来一遍），等你确认快一倍；灭的时候是淡淡的橙（镜片的颜色）
        for kind, phase, lit in (("", 0, True), ("pulse", 0, True), ("pulse", 0.3, False), ("pulse", 0.5, True), ("pulse", 0.375, False),
                                 ("blink", 0, True), ("blink", 0.125, False), ("blink", 0.375, False), ("blink", 0.5, True)):
            for dark in (0, 1):
                w, h, px = pixels(cam_menu.status_icon(dark, "busy", kind, phase, "lamp"))
                self.assertEqual((w, h), (12 * S, 20 * S))
                mid = px(6 * S, 10 * S)  # 中间那盏（橙）的圆心
                self.assertTrue(orange(mid) if lit else mid[0] >= 200 and mid[2] <= 110 and 60 <= mid[3] <= 120, (kind, phase, dark, mid))
                top = px(6 * S, round(4.2 * S))  # 上面那盏（红）没亮：和线框一个颜色的淡点（不是红的），不是全透明也不是实心
                if kind != "blink":  # 等你确认时三盏一起闪，下面单独查
                    self.assertEqual((top[0], top[1], top[2]), tuple(cam_menu.GLYPH[dark][:3]), (kind, phase, dark, top))
                    self.assertTrue(40 <= top[3] <= 110, (kind, phase, dark, top))
                self.assertEqual(px(0, 0)[3], 0, (kind, phase, dark))  # 圆角外面是透明的
                self.assertGreaterEqual(px(round(0.6 * S), 10 * S)[3], 180, (kind, phase, dark))  # 左边的线框
                self.assertEqual(px(round(2.2 * S), 10 * S)[3], 0, (kind, phase, dark))  # 线框和灯之间是空的
        # 等你确认（blink）：三盏灯一起闪——亮的那拍红、橙、绿都是实心，灭的那拍三盏都只剩淡淡的镜片色
        for dark in (0, 1):
            w, h, px = pixels(cam_menu.status_icon(dark, "busy", "blink", 0, "lamp"))
            r, g = px(6 * S, round(4.2 * S)), px(6 * S, round(15.8 * S))
            self.assertTrue(r[0] >= 200 and r[1] <= 120 and r[3] >= 240, r)
            self.assertTrue(g[1] >= 180 and g[0] <= 120 and g[3] >= 240, g)
            w, h, px = pixels(cam_menu.status_icon(dark, "busy", "blink", 0.125, "lamp"))
            r, g = px(6 * S, round(4.2 * S)), px(6 * S, round(15.8 * S))
            self.assertTrue(r[0] >= 200 and 60 <= r[3] <= 120 and g[1] >= 180 and 60 <= g[3] <= 120, (r, g))
        w, h, px = pixels(cam_menu.status_icon(0, "ok", "", 0, "lamp"))
        g = px(6 * S, round(15.8 * S))
        self.assertTrue(g[1] >= 180 and g[0] <= 110, g)  # 空闲：下面那盏绿灯亮
        # 信号格呼吸到一半：前两格全亮、第三格半亮、第四格没亮
        w, h, px = pixels(cam_menu.status_icon(0, "busy", "pulse", 0.5, "bars"))
        y = 16 * S - 3 * S
        bars = [px(round(i * 4 * S + 1.5 * S), y) for i in range(4)]
        self.assertTrue(orange(bars[0]) and orange(bars[1]), bars)
        self.assertLess(bars[3][3], 100, bars)
        self.assertTrue(bars[3][3] < bars[2][3] < bars[0][3], bars)
        # 选了三盏灯样式：标题里的图按 10×18 点显示
        MockAnthropic.tokens = {"at-A1": {"u5": 10.0, "u7": 5.0, "email": "a@x.com", "plan": "max"},
                                "at-B1": {"u5": 75.0, "u7": 30.0, "email": "b@x.com", "plan": "max"}}
        self._two_accounts()
        self.assertEqual(self.run_cam("usage"), 0)
        store = self.cam.Store()
        self.assertEqual(cam_menu.set_icon_from_menu(store, "lamp"), 0)
        lines = []
        cam_menu.render(store, {}, out=lines.append, rich=True)
        self.assertIn(" width=12 height=20", lines[0])
        png = base64.b64decode(re.search(r"image=(\S+)", lines[0]).group(1).split(",")[0])
        self.assertEqual(struct.unpack(">II", png[16:24]), (12 * S, 20 * S))

    def test_menubar_quota_icons_and_title_text(self):
        """菜单栏的圆环、双环、两根小条：颜色是状态、长短是额度（5 小时用状态色，7 天用文字色），按 2 倍像素画、按参数缓存；
        工作中彩色那段每秒一亮一暗，等你确认整个图标快一倍地闪（经典模式的两帧 0 / 0.375 一亮一暗）。
        标题文字按 prefs.menu_text 拼；菜单“更多”里能逐项勾选。"""
        import zlib
        cam_menu = self._menu_plugin()

        def pixels(png):
            w, h = struct.unpack(">II", png[16:24])
            pos, idat = 8, b""
            while pos < len(png):
                n, tag = struct.unpack(">I4s", png[pos:pos + 8])
                if tag == b"IDAT":
                    idat += png[pos + 8:pos + 8 + n]
                pos += 12 + n
            raw, stride = zlib.decompress(idat), 1 + w * 4
            return w, h, lambda x, y: tuple(raw[y * stride + 1 + x * 4:y * stride + 5 + x * 4])

        S, icon = cam_menu.SCALE, cam_menu.status_icon
        orange = lambda px, lo=240: px[0] >= 200 and 100 <= px[1] <= 200 and px[2] <= 110 and px[3] >= lo  # noqa: E731
        faint = lambda px: px[3] <= 70  # noqa: E731  底环 / 底条：淡淡的（深色栏的底是白色 24%）
        self.assertEqual([k for k, _ in cam_menu.ICON_STYLES], ["bars", "lamp", "ring", "rings", "twobar", "lampbadge"])
        self.assertEqual([cam_menu.icon_size(k) for k in ("ring", "rings", "twobar", "lampbadge")], [(16, 16), (16, 16), (22, 14), (34, 20)])
        # 圆环：一半 → 3 点钟方向是彩色，9 点钟是底环，中间是空的
        w, h, px = pixels(icon(0, "busy", "", 0.0, "ring", 50))
        self.assertEqual((w, h), (16 * S, 16 * S))
        right, left = (16 + 12, 16), (16 - 12, 16)
        self.assertTrue(orange(px(*right)), px(*right))
        self.assertTrue(faint(px(*left)) and px(*left)[3] > 0, px(*left))
        self.assertEqual(px(16, 16)[3], 0)
        _, _, px = pixels(icon(0, "busy", "", 0.0, "ring", 0))  # 0%：只有底环
        self.assertTrue(faint(px(*right)), px(*right))
        _, _, px = pixels(icon(0, "ok", "", 0.0, "ring", None))  # 还没有 5 小时的数：画满一圈，只当状态灯
        g = px(*left)
        self.assertTrue(g[1] >= 180 and g[0] <= 110 and g[3] >= 240, g)
        # 工作中：彩色那段亮一拍暗一拍（暗的时候还是橙的，只是淡）；等你确认：整个图标一起暗，底环也暗
        for style, at in (("ring", right), ("rings", right), ("twobar", (10, 7))):
            _, _, on = pixels(icon(0, "busy", "pulse", 0.0, style, 50, 50))
            _, _, off = pixels(icon(0, "busy", "pulse", 0.375, style, 50, 50))
            self.assertTrue(orange(on(*at)), (style, on(*at)))
            self.assertTrue(orange(off(*at), 0) and 60 <= off(*at)[3] <= 120, (style, off(*at)))
            _, _, b_on = pixels(icon(0, "busy", "blink", 0.0, style, 50, 50))
            _, _, b_off = pixels(icon(0, "busy", "blink", 0.375, style, 50, 50))
            self.assertTrue(orange(b_on(*at)), (style, b_on(*at)))
            self.assertLessEqual(b_off(*at)[3], 70, (style, b_off(*at)))
            self.assertNotEqual(icon(0, "busy", "blink", 0.0, style, 50, 50), icon(0, "busy", "blink", 0.125, style, 50, 50))  # 等你确认快一倍
            self.assertEqual(icon(0, "busy", "pulse", 0.0, style, 50, 50), icon(0, "busy", "pulse", 0.125, style, 50, 50))
        # 双环：内圈是 7 天，用菜单栏文字的颜色（浅色栏黑、深色栏白）
        for dark in (0, 1):
            _, _, px = pixels(icon(dark, "ok", "", 0.0, "rings", 80, 50))
            inner_r, inner_l = px(16 + 7, 16), px(16 - 7, 16)
            self.assertEqual(inner_r[:3], tuple(cam_menu.GLYPH[dark][:3]), inner_r)
            self.assertGreaterEqual(inner_r[3], 180)
            self.assertTrue(faint(inner_l), inner_l)
        # 两根小条：22×14 点；上面 5 小时到一半，下面 7 天到三成
        w, h, px = pixels(icon(1, "bad", "", 0.0, "twobar", 50, 30))
        self.assertEqual((w, h), (22 * S, 14 * S))
        top_on, top_off, low_on, low_off = px(10, 7), px(35, 7), px(6, 21), px(30, 21)
        self.assertTrue(top_on[0] >= 200 and top_on[1] <= 130 and top_on[3] >= 240, top_on)  # 红
        self.assertTrue(faint(top_off) and faint(low_off), (top_off, low_off))
        self.assertEqual(low_on[:3], tuple(cam_menu.GLYPH[1][:3]))
        # 红绿灯 + 数字方块：左边红绿灯（12×20 点），空 3 点，右边上 5 小时、下 7 天两块，各按自己的额度上色（和 Windows 托盘同色），
        # 块里白字写百分比；还没有 7 天的数时下面那块是淡淡的底色、不写字
        w, h, px = pixels(icon(0, "ok", "", 0.0, "lampbadge", 42, 95))
        self.assertEqual((w, h), (34 * S, 20 * S))
        x0 = (12 + 3) * S  # 数字方块从这儿开始
        self.assertEqual(px(x0 - 3, 10)[3], 0)  # 红绿灯和方块之间是空的
        self.assertEqual(px(x0 + 1, 9)[:3], cam_menu.BADGE_FILL["ok"])  # 上：42% 绿
        self.assertEqual(px(x0 + 1, 30)[:3], cam_menu.BADGE_FILL["bad"])  # 下：95% 红
        white = lambda x0_, y0_, y1_: sum(px(x, y)[:3] == (255, 255, 255) for x in range(x0_, w) for y in range(y0_, y1_))  # noqa: E731
        self.assertGreater(white(x0, 0, 19), 20)  # 两块里都写着字
        self.assertGreater(white(x0, 21, 40), 20)
        _, _, px = pixels(icon(1, "ok", "", 0.0, "lampbadge", 42, None))
        self.assertTrue(faint(px(x0 + 1, 30)) and px(x0 + 1, 30)[3] > 0, px(x0 + 1, 30))
        self.assertFalse(any(px(x, y)[:3] == (255, 255, 255) and px(x, y)[3] > 200 for x in range(x0, w) for y in range(21, 40)))
        # 十个数字各不一样、都画得出来；用满写 100
        shapes = set()
        for ch in "0123456789":
            inside = cam_menu._digits(ch, 10, 10, 14, 3, 40)
            shapes.add(tuple(inside(x + 0.5, y + 0.5) for x in range(20) for y in range(20)))
        self.assertEqual(len(shapes), 10)
        self.assertTrue(all(any(sh) for sh in shapes))
        _, _, full = pixels(icon(0, "ok", "", 0.0, "lampbadge", 100, 100))
        self.assertEqual(full(x0 + 1, 9)[:3], cam_menu.BADGE_FILL["bad"])
        # 动画只在红绿灯上：工作中两拍的数字方块一模一样（按参数缓存，流式模式每帧只重画红绿灯），红绿灯那边不一样
        _, _, on = pixels(icon(0, "busy", "pulse", 0.0, "lampbadge", 42, 95))
        _, _, off = pixels(icon(0, "busy", "pulse", 0.375, "lampbadge", 42, 95))
        self.assertTrue(all(on(x, y) == off(x, y) for x in range(x0, w) for y in range(h)))
        self.assertTrue(any(on(x, y) != off(x, y) for x in range(12 * S) for y in range(h)))
        # 按参数缓存：同样的参数不重画
        before = icon.cache_info().hits
        icon(0, "busy", "pulse", 0.0, "ring", 50, 50)
        self.assertEqual(icon.cache_info().hits, before + 1)
        # 标题文字
        tt = cam_menu.title_text
        self.assertEqual(tt(["name", "five"], "工作号", 64.4, 30, 0), "工作号 64%")
        self.assertEqual(tt(["name", "five", "seven", "sessions"], "工作号", 64, 30.2, 2), "工作号 64% · 30% ● 2")
        self.assertEqual(tt(["seven"], "工作号", 64, 30, 2), "30%")
        self.assertEqual(tt(["name", "sessions"], "工作号", None, None, True), "工作号 ●")  # 看不出几个在回答
        self.assertEqual(tt(["five", "seven"], "工作号", None, None, 0), "")  # 没有用量：什么都不写
        self.assertEqual(tt([], "工作号", 64, 30, 2), "")
        # 渲染：按 prefs 写标题，图的大小跟着样式；菜单“更多”里四项可勾选
        MockAnthropic.tokens = {"at-A1": {"u5": 10.0, "u7": 5.0, "email": "a@x.com", "plan": "max"},
                                "at-B1": {"u5": 75.0, "u7": 30.0, "email": "b@x.com", "plan": "max"}}
        self._two_accounts()
        self.assertEqual(self.run_cam("usage"), 0)
        store = self.cam.Store()

        def title(icon_style, text):
            self.cam.save_menubar_settings(store, {"icon": icon_style, "text": text})
            lines = []
            with mock.patch.object(self.cam, "session_counts", return_value={"answering": 2, "waiting": 0}):
                cam_menu.render(store, {}, out=lines.append, rich=True)
            return lines

        lines = title("ring", ["name", "five", "seven"])
        self.assertTrue(lines[0].startswith("B 75% · 30% | image="), lines[0][:40])
        self.assertIn(" width=16 height=16", lines[0])
        self.assertTrue(any(l.startswith("--名字 | ") and l.endswith(" checked=true") for l in lines), lines[-12:])
        self.assertTrue(any(l.startswith("--在回答的会话数 | ") and 'param2="text" param3="sessions"' in l and not l.endswith("checked=true") for l in lines))
        self.assertTrue(any(l.startswith("--圆环") and l.endswith(" checked=true") for l in lines))
        lines = title("twobar", [])
        self.assertTrue(lines[0].startswith("| image="), lines[0][:30])  # 只要图标
        self.assertIn(" width=22 height=14", lines[0])
        lines = title("rings", ["sessions"])
        self.assertTrue(lines[0].startswith("● 2 | image="), lines[0][:30])  # 两个会话在回答
        # 红绿灯 + 数字方块：图里写着 5 小时 / 7 天，旁边不再重复写，“图标旁边写什么”里也不列这两项（记着的不动，换回别的样式还在）
        lines = title("lampbadge", ["name", "five", "seven"])
        self.assertTrue(lines[0].startswith("B | image="), lines[0][:30])
        self.assertIn(" width=34 height=20", lines[0])
        self.assertTrue(any(l.startswith("--名字 | ") for l in lines))
        self.assertFalse(any(l.startswith(("--5 小时 %", "--7 天 %")) for l in lines))
        self.assertEqual(store.load()["prefs"]["menu_text"], ["name", "five", "seven"])
        self.assertTrue(any(l.startswith("--红绿灯 + 数字方块") and l.endswith(" checked=true") for l in lines))
        # 菜单里点一项：勾上的去掉、没勾的勾上，按固定顺序存
        self.cam.save_menubar_settings(store, {"text": ["name", "five"]})
        self.assertEqual(cam_menu.toggle_text_from_menu(store, "seven"), 0)
        self.assertEqual(store.load()["prefs"]["menu_text"], ["name", "five", "seven"])
        cam_menu.toggle_text_from_menu(store, "name")
        self.assertEqual(store.load()["prefs"]["menu_text"], ["five", "seven"])

    def test_claude_activity(self):
        """红绿灯只在 claude 真的在执行任务时闪黄：最近 20 秒内写过会话记录，或者进程（含子进程）在吃 CPU；开着等输入不算。"""
        cam = self.cam
        self.assertEqual(cam._cpu_seconds("0:01.23"), 1.23)
        self.assertEqual(cam._cpu_seconds("01:02:03"), 3723.0)
        self.assertEqual(cam._cpu_seconds("1-00:00:01"), 86401.0)
        self.assertEqual(cam._cpu_seconds("x"), 0.0)
        root = os.path.join(cam.claude_config_dir(), "projects", "p", "sub")
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, "s.jsonl")
        with open(path, "w") as f:
            f.write("{}\n")
        reset = lambda: cam._ACTIVITY.update(t=0.0, cpu=None, busy=False)  # noqa: E731
        with mock.patch.object(cam, "claude_cpu_seconds", return_value={1: 0.0}):
            reset()
            self.assertTrue(cam.claude_activity([1], max_age=0))  # 刚写过记录
            old = time.time() - 60
            os.utime(path, (old, old))
            reset()
            self.assertFalse(cam.claude_activity([1], max_age=0))  # 记录是一分钟前的，CPU 第一次采样比不了
            self.assertFalse(cam.claude_activity([], max_age=0))  # 没有进程
        # CPU：两次采样之间进程（含子进程）用了 1 秒 CPU，10 秒里就是 10%，算在执行；新出现的进程（上次没有）不比
        cam._ACTIVITY.update(t=time.monotonic() - 10, cpu={1: 5.0}, busy=False)
        with mock.patch.object(cam, "claude_cpu_seconds", return_value={1: 6.0, 2: 100.0}):
            self.assertTrue(cam.claude_activity([1, 2], max_age=0))
        cam._ACTIVITY.update(t=time.monotonic() - 10, cpu={1: 5.0}, busy=False)
        with mock.patch.object(cam, "claude_cpu_seconds", return_value={1: 5.1, 2: 100.0}):
            self.assertFalse(cam.claude_activity([1, 2], max_age=0))  # 1%：闲着
            self.assertFalse(cam.claude_activity([1, 2], max_age=5))  # 缓存里的结论
        real = cam.claude_cpu_seconds([os.getpid()])  # 真的采一次：本进程的 CPU 时间，格式都认得
        if real is not None:
            self.assertGreaterEqual(real[os.getpid()], 0.0)
        # session_count 数进程时一起判断，session_busy 给面板和红绿灯用
        cam._SESSION_CACHE[:] = [0.0, 0]
        with mock.patch.object(cam, "running_claude_processes", return_value=[(1, "claude")]), \
                mock.patch.object(cam, "claude_activity", return_value=True):
            self.assertEqual(cam.session_count(max_age=0), 1)
            self.assertTrue(cam.session_busy())
        with mock.patch.object(cam, "running_claude_processes", return_value=[]):
            self.assertEqual(cam.session_count(max_age=0), 0)
            self.assertFalse(cam.session_busy())
        reset()

    def test_hooks_and_attention(self):
        """Claude Code 弹权限确认时红绿灯三盏灯一起闪：cam hooks install 往 settings.json 加钩子（别的钩子不动，重复装不重复）；
        钩子事件由 cam hook 从 stdin 读，PermissionRequest 记下会话、答过了 / 会话结束清掉；记录文件在提示之后又写了也算答过了。"""
        cam = self.cam
        path = cam.claude_settings_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"theme": "dark", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]}}, f)
        self.assertFalse(cam.hooks_status()["installed"])
        st = cam.hooks_install()
        self.assertTrue(st["installed"])
        with open(path, encoding="utf-8") as f:
            s = json.load(f)
        self.assertEqual(s["theme"], "dark")
        self.assertEqual(len(s["hooks"]["Stop"]), 2)  # 用户自己的那条还在
        self.assertEqual(s["hooks"]["Stop"][0]["hooks"][0]["command"], "say done")
        ours = s["hooks"]["PermissionRequest"][0]["hooks"][0]
        self.assertTrue(cam.HOOK_MARK.search(ours["command"]) and ours["async"] and ours["type"] == "command", ours)
        self.assertEqual(sorted(s["hooks"]), sorted(set(cam.HOOK_EVENTS) | {"Stop"}))
        cam.hooks_install()  # 再装一次不重复
        with open(path, encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)["hooks"]["Stop"]), 2)
        self.assertEqual(self.run_cam("hooks"), 0)
        # 钩子事件：PermissionRequest 记下来（只记工具和说明，不记命令本身）
        tr = os.path.join(self.tmp, ".claude", "projects", "p", "s1.jsonl")
        os.makedirs(os.path.dirname(tr), exist_ok=True)
        with open(tr, "w") as f:
            f.write("{}\n")
        old = time.time() - 30
        os.utime(tr, (old, old))
        ev = lambda name, **kw: json.dumps({"hook_event_name": name, "session_id": "s1", "transcript_path": tr, "cwd": "/x", **kw})  # noqa: E731
        with mock.patch.object(sys, "stdin", io.StringIO(ev("PermissionRequest", tool_name="Bash",
                                                            tool_input={"command": "rm -rf node_modules", "description": "删掉 node_modules"}))):
            self.assertEqual(cam.main(["hook"]), 0)
        with open(cam.attention_path(), encoding="utf-8") as f:
            rec = json.load(f)["sessions"]["s1"]
        self.assertEqual((rec["tool"], rec["what"], rec["transcript"]), ("Bash", "删掉 node_modules", tr))
        self.assertNotIn("rm -rf", json.dumps(rec))
        cam._SESSION_CACHE[:] = [0.0, 0]
        with mock.patch.object(cam, "running_claude_processes", return_value=[(1, "claude")]), \
                mock.patch.object(cam, "claude_activity", return_value=False):
            att = cam.attention_view()
            self.assertEqual((att["count"], att["text"]), (1, "Claude Code 在等你确认 · Bash：删掉 node_modules"))
            later = time.time() + 5  # 记录文件在提示之后又写了：答过了
            os.utime(tr, (later, later))
            self.assertIsNone(cam.attention_view())
            os.utime(tr, (old, old))
            self.assertIsNotNone(cam.attention_view())
            with mock.patch.object(sys, "stdin", io.StringIO(ev("Stop"))):  # 会话结束：清掉
                self.assertEqual(cam.main(["hook"]), 0)
            self.assertIsNone(cam.attention_view())
            with mock.patch.object(sys, "stdin", io.StringIO(ev("PermissionRequest", tool_name="Edit"))):
                cam.main(["hook"])
            self.assertEqual(cam.attention_view()["text"], "Claude Code 在等你确认 · Edit")
            data = cam._load_attention()
            data["sessions"]["s1"]["since_ts"] -= 3 * 3600  # 过期的不算
            cam._save_attention(data)
            self.assertIsNone(cam.attention_view())
            with mock.patch.object(sys, "stdin", io.StringIO("not json")):  # 坏的输入不报错、不输出
                self.assertEqual(cam.main(["hook"]), 0)
            with mock.patch.object(sys, "stdin", io.StringIO(ev("PermissionRequest", tool_name="Bash"))):
                cam.main(["hook"])
            # 菜单栏：等你确认 → 三盏灯一起闪（标题两帧）、第一行写着在等你确认；卡片 / 面板从 /api/state 的 attention 拿同一句
            cam_menu = self._menu_plugin()
            MockAnthropic.tokens = {"at-A1": {"u5": 10.0, "u7": 5.0, "email": "a@x.com", "plan": "max"},
                                    "at-B1": {"u5": 75.0, "u7": 30.0, "email": "b@x.com", "plan": "max"}}
            self._two_accounts()
            self.assertEqual(self.run_cam("usage"), 0)
            store = cam.Store()
            lines = []
            cam_menu.render(store, {}, out=lines.append, rich=True)
            self.assertEqual(lines[2], "---", lines[:3])
            self.assertTrue(lines[3].startswith("● Claude Code 在等你确认 · Bash | size=12 color=" + cam_menu.YELLOW), lines[3])
            self.assertEqual(cam.public_state(store, store.load())["attention"]["text"], "Claude Code 在等你确认 · Bash")
        with mock.patch.object(cam, "running_claude_processes", return_value=[]):
            cam._SESSION_CACHE[:] = [0.0, 0]
            self.assertIsNone(cam.attention_view())  # 没有 claude 进程在跑
        # 设置页的开关
        store = cam.Store()
        self.assertTrue(cam.menubar_settings(store)["hooks"])
        self.assertFalse(cam.save_menubar_settings(store, {"hooks": False})["hooks"])
        with open(path, encoding="utf-8") as f:
            s = json.load(f)
        self.assertEqual((list(s["hooks"]), len(s["hooks"]["Stop"]), s["theme"]), (["Stop"], 1, "dark"))  # 只剩用户自己的
        self.assertEqual(self.run_cam("hooks", "remove"), 0)
        self.assertTrue(cam.save_menubar_settings(store, {"hooks": True})["hooks"])

    def test_hook_fast_entry_lock_and_legacy_command(self):
        """钩子每次工具调用都跑一遍：走 cam_hook.py 这个快入口；没有会话在等时什么都不写；几个钩子同时来不互相盖掉；
        旧版本装的 cam.py hook 照样算装了，重新装一次换成快入口。"""
        cam = self.cam
        shim = os.path.join(HERE, "cam_hook.py")
        fast, legacy = cam.hook_command(), cam.hook_command(fast=False)
        self.assertTrue(fast.rstrip("\"'").endswith("cam_hook.py"), fast)
        self.assertTrue(legacy.endswith(" hook") and "cam.py" in legacy, legacy)
        self.assertTrue(cam.HOOK_MARK.search(fast) and cam.HOOK_MARK.search(legacy))
        with mock.patch.object(cam.os.path, "isfile", lambda p: False):  # 单独拷走了 cam.py，旁边没有 cam_hook.py
            self.assertEqual(cam.hook_command(), legacy)
        # 旧版本装的命令：算装了，标出 slow；重新装一次就换掉，不留两条
        path = cam.claude_settings_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        group = lambda cmd: [{"hooks": [{"type": "command", "command": cmd, "timeout": 10, "async": True}]}]  # noqa: E731

        def flags():
            st = cam.hooks_status()
            return st["installed"], st["slow"], st["stale"]

        with open(path, "w", encoding="utf-8") as f:
            json.dump({"hooks": {ev: group(legacy) for ev in cam.HOOK_EVENTS}}, f)
        self.assertEqual(flags(), (True, True, False))
        self.assertEqual([(i["level"], i["advice"]) for i in cam.hook_items()], [("info", "cam hooks install（重新装一次，换成快入口）")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.run_cam("hooks"), 0)
        self.assertIn("旧写法", out.getvalue())
        cam.hooks_install()
        self.assertEqual(flags(), (True, False, False))
        self.assertEqual([(i["level"], i["text"]) for i in cam.hook_items()], [("ok", "Claude Code 的钩子已装：弹权限确认时红绿灯三盏灯一起闪")])
        self.assertIn(cam.hook_items()[0], cam.checkup_cam(cam.Store(), cam.Store().load()))  # 体检里有这一行
        with open(path, encoding="utf-8") as f:
            hooks = json.load(f)["hooks"]
        self.assertTrue(all(len(hooks[ev]) == 1 and hooks[ev][0]["hooks"][0]["command"] == fast for ev in cam.HOOK_EVENTS), hooks)
        with open(path, "w", encoding="utf-8") as f:  # 指向别处的（代码搬过家、换了 python）才算过期
            json.dump({"hooks": {ev: group("/old/python3 /old/place/cam.py hook") for ev in cam.HOOK_EVENTS}}, f)
        self.assertEqual(flags(), (False, False, True))
        item = cam.hook_items()[0]  # 体检：指向的文件不在了，钩子其实不起作用
        self.assertEqual(item["level"], "warn")
        self.assertIn("/old/python3 已经不在了", item["text"])
        other = os.path.join(self.tmp, "elsewhere", "cam.py")  # 另一份 cam，文件都在：能跑，只是告诉一声
        write(other, "")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"hooks": {ev: group(f'"{sys.executable}" "{other}" hook') for ev in cam.HOOK_EVENTS}}, f)
        self.assertEqual((flags(), cam.hook_items()[0]["level"]), ((False, False, True), "info"))
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"hooks": {"Stop": group(fast)}}, f)
        self.assertEqual((cam.hook_items()[0]["level"], "只装了一部分" in cam.hook_items()[0]["text"]), ("warn", True))
        os.remove(path)
        self.assertEqual(cam.hook_items(), [])  # 没装钩子：体检里不提
        shutil.rmtree(cam.cam_home())  # 上面跑体检时建的
        # 没有会话在等：清除事件（每次工具跑完都来一个）不建目录、不写文件
        ev = lambda name, sid="s1", **kw: {"hook_event_name": name, "session_id": sid, **kw}  # noqa: E731
        cam.hook_event(ev("PostToolUse"))
        self.assertFalse(os.path.exists(cam.cam_home()))
        cam.hook_event(ev("PermissionRequest", tool_name="Bash"))
        cam.hook_event(ev("PermissionRequest", "s2", tool_name="Edit"))
        self.assertEqual(sorted(cam._load_attention()["sessions"]), ["s1", "s2"])
        with mock.patch.object(cam, "_save_attention", side_effect=AssertionError("没变化不该重写文件")):
            cam.hook_event(ev("PostToolUse", "s3"))  # 别的会话的事件
        cam.hook_event(ev("Stop"))
        self.assertEqual(sorted(cam._load_attention()["sessions"]), ["s2"])
        cam.hook_event(ev("SessionEnd", "s2"))
        self.assertFalse(os.path.exists(cam.attention_path()))  # 没有会话在等了：文件删掉，下一个事件一看没有就走
        # 真的当钩子跑：两个入口都不输出、返回 0；同时来的 8 个事件一个都不丢
        env = dict(os.environ, CAM_HOME=os.path.join(self.tmp, "hookhome"))
        att = os.path.join(env["CAM_HOME"], cam.ATTENTION_FILE)

        def start(argv):
            return subprocess.Popen([sys.executable] + argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)

        def finish(proc, payload):
            out, err = proc.communicate(payload if isinstance(payload, bytes) else json.dumps(payload).encode(), timeout=60)
            self.assertEqual((proc.returncode, out, err), (0, b"", b""))

        finish(start([shim]), b"not json")
        self.assertFalse(os.path.exists(env["CAM_HOME"]))
        procs = [start([shim]) for _ in range(8)]
        for i, proc in enumerate(procs):  # 先都喂进去，再一起等：读—改—写撞在一起
            proc.stdin.write(json.dumps(ev("PermissionRequest", f"c{i}", tool_name="Bash",
                                           tool_input={"command": "secret-cmd", "description": "跑测试"})).encode())
            proc.stdin.close()
        for proc in procs:
            self.assertEqual(proc.wait(timeout=60), 0)
            self.assertEqual(proc.stdout.read() + proc.stderr.read(), b"")
            proc.stdout.close()
            proc.stderr.close()
        with open(att, encoding="utf-8") as f:
            raw = f.read()
        self.assertEqual(sorted(json.loads(raw)["sessions"]), [f"c{i}" for i in range(8)])
        self.assertEqual(json.loads(raw)["sessions"]["c3"]["what"], "跑测试")
        self.assertNotIn("secret-cmd", raw)
        self.assertIsNotNone(cam.parse_iso(json.loads(raw)["sessions"]["c3"]["since"]))
        finish(start([os.path.join(HERE, "cam.py"), "hook"]), ev("Stop", "c0"))  # 旧写法的入口：同一段代码
        with open(att, encoding="utf-8") as f:
            self.assertEqual(sorted(json.load(f)["sessions"]), [f"c{i}" for i in range(1, 8)])

    def test_session_scan_is_incremental(self):
        """会话记录只追加：第二次只读新加的；最后一行还没写完不算；文件被重写（变小）从头读；压缩以后组成从压缩处重来。"""
        cam = self.cam
        lines = shared("sessions.json")["transcripts"][1]["lines"]  # 带压缩的那段
        dump = lambda ls: "".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) + "\n" for x in ls)  # noqa: E731
        path = os.path.join(self.tmp, "inc.jsonl")
        write(path, dump(lines[:3]))
        first = cam.transcript_meta(path)
        self.assertEqual((first["turns"], first["boundary"]), (2, None))
        self.assertEqual(cam.transcript_composition(path)["categories"]["chat"], 4 + 1000 + 4)  # 还没压缩：第 1、2 轮都在
        with open(path, "a", encoding="utf-8") as f:
            f.write(dump(lines[3:]))
            f.write('{"type":"user","message":{"role":"user","content":"还没写完')  # 正在写的最后一行
        m = cam.transcript_meta(path)
        whole = os.path.join(self.tmp, "whole.jsonl")
        write(whole, dump(lines))
        ref = cam.transcript_meta(whole)
        self.assertEqual({k: m[k] for k in ("turns", "model", "context_used", "turns_at_boundary")},
                         {k: ref[k] for k in ("turns", "model", "context_used", "turns_at_boundary")})
        self.assertEqual(cam.transcript_composition(path)["categories"], cam.transcript_composition(whole)["categories"])
        write(path, dump(lines[:1]))  # 重写成更短的：从头读
        self.assertEqual(cam.transcript_meta(path)["turns"], 1)

    def test_usage_quick_refresh(self):
        """用了就查：两次定时刷新之间，钩子记下有会话答完了一轮（或者会话记录还在写），后台只给当前账号补查一次用量，
        只问用量一个接口、不记节奏线的点；没查到的什么都不记，歇五分钟再试；打开面板时自动来的那次（/api/refresh/current）走同一条路。"""
        cam = self.cam
        a_id, b_id = self._two_accounts()  # 当前是 B
        store = cam.Store()
        st, told = {}, []
        tell = lambda title, body: told.append(title)  # noqa: E731
        MockAnthropic.tokens = {"at-A1": {"u5": 10.0, "u7": 1.0, "email": "a@x.com", "plan": "max"},
                                "at-B1": {"u5": 20.0, "u7": 2.0, "email": "b@x.com", "plan": "max"}}
        asked = lambda: [(c[1], c[2]) for c in MockAnthropic.calls if c[1].startswith("/api/oauth/")]  # noqa: E731
        acc = lambda aid: next(a for a in self.data()["accounts"] if a["id"] == aid)  # noqa: E731
        pct = lambda aid: acc(aid)["usage"]["five_hour"]["utilization"]  # noqa: E731
        points = lambda: len(cam.load_usage_samples(store)["accounts"].get(b_id) or [])  # noqa: E731
        log = os.path.join(self.tmp, "s1.jsonl")
        self.addCleanup(cam._QUICK_LAST.update, at=0.0, failed=False)
        cam._QUICK_LAST.update(at=0.0, failed=False)

        def ago(secs):  # 时间往后拨 secs 秒：当前账号的数字、上一次补查都变成 secs 秒之前的事
            with store.lock():
                d = store.load()
                u = next(a for a in d["accounts"] if a["id"] == b_id)["usage"]
                for k in ("fetched_at", "checked_at"):
                    u[k] = (cam.parse_iso(u[k]) - dt.timedelta(seconds=secs)).isoformat()
                store.save(d)
            if st.get("quick_at"):
                st["quick_at"] -= secs
            if cam._QUICK_LAST["at"]:
                cam._QUICK_LAST["at"] -= secs

        def session(state, since_ago, written_ago=None):  # 钩子记的一个会话；written_ago：会话记录几秒前写过
            now = time.time()
            if written_ago is not None:
                with open(log, "a") as f:
                    f.write("{}\n")
                os.utime(log, (now - written_ago, now - written_ago))
            cam.write_json_atomic(cam.session_state_path(), {"sessions": {"s1": {
                "state": state, "since_ts": now - since_ago, "last_ts": now - since_ago,
                "transcript": log if written_ago is not None else ""}}})

        def round_():
            MockAnthropic.calls = []
            cam.background_round(store, st, 10, tell)
            return asked()

        self.assertEqual(len(round_()), 4)  # 定时那一轮：两个号都查，各问资料和用量
        self.assertEqual((pct(a_id), pct(b_id)), (10.0, 20.0))
        n = points()
        MockAnthropic.tokens["at-A1"]["u5"], MockAnthropic.tokens["at-B1"]["u5"] = 15.0, 31.0
        # 没有会话的动静：两次定时刷新之间什么都不问
        ago(120)
        self.assertEqual(round_(), [])
        # 取数之前就答完的那一轮不算；之后答完的（10 秒前）：只给当前账号补查，只问用量一个接口
        session("idle", 300)
        self.assertEqual(round_(), [])
        session("idle", 10)
        self.assertEqual(round_(), [("/api/oauth/usage", "Bearer at-B1")])
        self.assertEqual((pct(a_id), pct(b_id)), (10.0, 31.0))
        self.assertEqual((st["quick_failed"], points()), (False, n))  # 补查不记节奏线的点
        self.assertEqual(round_(), [])  # 同一下动静不查第二次
        # 刚答完 2 秒：先等等
        ago(120)
        session("idle", 2)
        self.assertEqual(round_(), [])
        # 一轮还没答完，会话记录在取数之后又写过：离上次查不到一分钟不查，满一分钟查
        MockAnthropic.tokens["at-B1"]["u5"] = 33.0
        session("idle", 300)
        self.assertEqual(round_(), [])
        session("busy", 400, written_ago=1)
        self.assertEqual(round_(), [("/api/oauth/usage", "Bearer at-B1")])
        self.assertEqual(pct(b_id), 33.0)
        session("busy", 400, written_ago=0)
        self.assertEqual(round_(), [])  # 刚查过
        ago(61)
        session("busy", 400, written_ago=1)
        MockAnthropic.tokens["at-B1"]["u5"] = 34.0
        self.assertEqual(len(round_()), 1)
        self.assertEqual(pct(b_id), 34.0)
        # 没查到（被限流）：数字、取到的时间、状态都不动，不记错误；五分钟内不再试，过了再试
        MockAnthropic.usage_code = 429
        ago(61)
        session("idle", 10)
        before = acc(b_id)["usage"]
        self.assertEqual(len(round_()), 1)
        self.assertEqual(acc(b_id)["usage"], before)
        self.assertFalse(before.get("error"))
        self.assertTrue(st["quick_failed"])
        self.assertNotIn("last_error", st)
        MockAnthropic.usage_code = None
        ago(200)
        self.assertEqual(round_(), [])
        ago(101)
        MockAnthropic.tokens["at-B1"]["u5"] = 95.0
        told.clear()
        self.assertEqual(len(round_()), 1)
        self.assertEqual((pct(b_id), st["quick_failed"]), (95.0, False))
        self.assertEqual(told, ["B 的 5 小时额度已用 95%"])  # 补查到的数字过了阈值：提醒当场就弹，不用等定时那一轮
        # 额度窗口到了重置时间：没有会话也补查一次
        os.remove(cam.session_state_path())
        with store.lock():
            d = store.load()
            u = next(a for a in d["accounts"] if a["id"] == b_id)["usage"]
            u["five_hour"]["resets_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30)).isoformat()
            store.save(d)
        ago(120)
        self.assertEqual(len(round_()), 1)
        self.assertEqual(acc(b_id)["usage"]["five_hour"]["resets_at"], "2099-01-01T00:00:00Z")
        self.assertEqual(round_(), [])
        # 没装钩子：新版 Claude Code 自己记的 sessions/<pid>.json 说这个会话 10 秒前答完了，一样补查；
        # 它说在回答、会话记录（projects/<目录>/<会话 id>.jsonl）在取数之后写过，也查；早就没动过的文件不看
        reg = os.path.join(self.tmp, ".claude", "sessions")
        os.makedirs(reg)
        cc_log = os.path.join(self.tmp, ".claude", "projects", cam.project_dir_name("/w/p"), "sid-9.jsonl")
        os.makedirs(os.path.dirname(cc_log))

        def registry(status, since_ago, file_ago=0, written_ago=None):
            now = time.time()
            path = os.path.join(reg, "4242.json")
            with open(path, "w") as f:
                json.dump({"pid": 4242, "sessionId": "sid-9", "cwd": "/w/p", "status": status,
                           "statusUpdatedAt": int((now - since_ago) * 1000)}, f)
            os.utime(path, (now - file_ago, now - file_ago))
            if written_ago is not None:
                with open(cc_log, "a") as f:
                    f.write("{}\n")
                os.utime(cc_log, (now - written_ago, now - written_ago))

        with open(os.path.join(reg, "4242.abcdef.key"), "w") as f:  # 旁边别的文件不读
            f.write("x")
        ago(120)
        registry("idle", 300)
        self.assertEqual(round_(), [])
        registry("idle", 10)
        self.assertEqual(round_(), [("/api/oauth/usage", "Bearer at-B1")])
        ago(120)
        registry("busy", 400)
        self.assertEqual(round_(), [])
        registry("busy", 400, written_ago=1)
        self.assertEqual(len(round_()), 1)
        ago(120)
        registry("idle", 10, file_ago=2 * 86400)
        self.assertEqual(round_(), [])
        shutil.rmtree(reg)
        # 关掉了定时刷新的（refresh_min=0）也不补查
        ago(120)
        session("idle", 10)
        MockAnthropic.calls = []
        cam.background_round(store, st, 0, tell)
        self.assertEqual(asked(), [])
        # 打开面板、点开卡片：数字是一分钟内取到的不查，超过了只查当前账号；还没取到过数字的号不查
        token = cam.server_token(store)
        srv = cam.ThreadingServer(("127.0.0.1", 0), cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def open_panel():
            MockAnthropic.calls = []
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/refresh/current", method="POST",
                                         data=b"{}",
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            with opener.open(req) as r:
                body = json.loads(r.read().decode())
            return asked(), next(a for a in body["accounts"] if a["id"] == b_id)["usage"]["five_hour"]["utilization"]

        MockAnthropic.tokens["at-B1"]["u5"] = 96.0
        with store.lock():  # 手上的数字是半分钟前取到的
            d = store.load()
            u = next(a for a in d["accounts"] if a["id"] == b_id)["usage"]
            u["fetched_at"] = u["checked_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30)).isoformat()
            store.save(d)
        self.assertEqual(open_panel(), ([], 95.0))
        ago(61)
        self.assertEqual(open_panel(), ([("/api/oauth/usage", "Bearer at-B1")], 96.0))
        self.assertEqual(pct(a_id), 10.0)  # 别的号没动
        with store.lock():
            d = store.load()
            next(a for a in d["accounts"] if a["id"] == b_id)["usage"] = None
            store.save(d)
        self.assertEqual(cam.refresh_current_usage(store, 0)[1], None)

    def test_session_state_hook(self):
        """钩子顺便记下每个会话在干什么：发消息 → 在回答，弹确认 → 等你确认，确认后工具跑完 → 在回答，答完 → 空闲，结束 → 删掉。
        没在等确认时，工具跑完的事件读一下就走，不拿锁、不写文件；没有记录文件时连读都不读。"""
        cam = self.cam
        ev = lambda name, sid="s1", **kw: {"hook_event_name": name, "session_id": sid, "cwd": "/w/p",  # noqa: E731
                                           "transcript_path": "/t/s1.jsonl", **kw}
        state = lambda: cam._load_session_state()["sessions"]  # noqa: E731
        cam.hook_event(ev("PostToolUse"))
        self.assertFalse(os.path.exists(cam.session_state_path()))
        cam.hook_event(ev("UserPromptSubmit"))
        rec = state()["s1"]
        self.assertEqual((rec["state"], rec["cwd"], rec["transcript"]), ("busy", "/w/p", "/t/s1.jsonl"))
        self.assertIn(os.getppid(), rec["pids"])  # 钩子的父进程（这里是跑测试的进程的父进程）
        with mock.patch.object(cam, "_lock_attention", side_effect=AssertionError("没变化不该拿锁")):
            cam.hook_event(ev("PostToolUse"))
            cam.hook_event(ev("PostToolUse", "s2"))
        cam.hook_event(ev("PermissionRequest", tool_name="Bash"))
        self.assertEqual(state()["s1"]["state"], "waiting")
        cam.hook_event(ev("PostToolUse"))
        self.assertEqual(state()["s1"]["state"], "busy")
        cam.hook_event(ev("Stop", "s2"))
        cam.hook_event(ev("Stop"))
        self.assertEqual({k: v["state"] for k, v in state().items()}, {"s1": "idle", "s2": "idle"})
        data = cam._load_session_state()
        data["sessions"]["s2"]["last_ts"] -= cam.SESSION_STATE_KEEP + 10  # 好几天没动静：下次写的时候扔掉
        write(cam.session_state_path(), json.dumps(data))
        cam.hook_event(ev("UserPromptSubmit"))
        self.assertEqual(list(state()), ["s1"])
        cam.hook_event(ev("SessionEnd"))
        self.assertFalse(os.path.exists(cam.session_state_path()))
        # 顺便记下会话带着哪几样让它不走订阅登录的环境变量：只记名字，值不进文件；还有它是从哪儿开的
        none = {**{k: "" for k in cam.SESSION_SECRET_ENV}, "CLAUDE_CODE_ENTRYPOINT": ""}  # 跑测试的环境里可能本来就带着
        with mock.patch.dict(os.environ, none):
            cam.hook_event(ev("UserPromptSubmit", "s3"))
        rec = state()["s3"]
        self.assertEqual((rec["env"], rec["entry"]), ([], ""))
        with mock.patch.dict(os.environ, {**none, "ANTHROPIC_API_KEY": "sk-ant-api03-SECRET-KEY-VALUE",
                                          "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-SECRET-TOKEN", "ANTHROPIC_BASE_URL": "https://relay.example",
                                          "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            cam.hook_event(ev("Stop", "s3"))
        rec = state()["s3"]
        self.assertEqual((rec["env"], rec["entry"]), (["CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"], "sdk-cli"))  # 空的不算
        with open(cam.session_state_path(), encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("SECRET", raw)
        self.assertNotIn("relay.example", raw)

    def test_sessions_know_key_logins_from_the_hook(self):
        """macOS / Windows 读不到别的进程的环境变量：会话用的是 Key 还是订阅登录，按钩子记的那几样环境变量认。
        ANTHROPIC_AUTH_TOKEN 一定用；ANTHROPIC_API_KEY 在脚本里一定用，人在终端里用时看 Claude Code 记的回答
        （.claude.json 的 customApiKeyResponses，只数条数）：没同意过就还是订阅登录，照旧按启动时间认是哪个号。"""
        import datetime as dt
        cam = self.cam
        now = time.time()
        iso = lambda secs: dt.datetime.fromtimestamp(now - secs, dt.timezone.utc).isoformat()  # noqa: E731
        table = [(p, "C:\\bin\\claude.exe", "claude.exe", "claude", int(now - 3600)) for p in (301, 302, 303, 304, 305)]
        procs = [(p, c) for p, _, _, c, _ in table]
        rec = lambda pid, env, entry: {"state": "idle", "last_ts": now - 30, "pids": [pid], "cwd": "", "transcript": "",  # noqa: E731
                                       **({} if env is None else {"env": env, "entry": entry})}
        write(cam.session_state_path(), json.dumps({"sessions": {
            "s-token": rec(301, ["ANTHROPIC_AUTH_TOKEN"], "cli"), "s-script": rec(302, ["ANTHROPIC_API_KEY"], "sdk-cli"),
            "s-asked": rec(303, ["ANTHROPIC_API_KEY"], "cli"), "s-old-hook": rec(304, None, None),
            "s-plain": rec(305, [], "cli")}}))
        data = {"accounts": [{"id": "a1", "kind": "claude_code", "label": "个人号"}, {"id": "b1", "kind": "claude_code", "label": "工作号"}],
                "active": {"claude_code": "a1"}, "switch_log": [{"at": iso(10000), "id": "b1"}, {"at": iso(600), "id": "a1"}]}

        def answers(approved, rejected):
            cam._KEY_ANSWERS.clear()
            write(cam.claude_json_file(), json.dumps({"customApiKeyResponses": {"approved": approved, "rejected": rejected},
                                                      "oauthAccount": {"emailAddress": "x@example.com"}}))

        def rows():
            return {r["pid"]: (r["login"], r["account"]) for r in cam.sessions_view(data)["sessions"]}
        cam._ACTIVITY["rates"] = {}
        with mock.patch.object(cam, "IS_WIN", True), mock.patch.object(cam, "proc_root", lambda: None), \
                mock.patch.object(cam, "windows_processes", lambda max_age=0: table), \
                mock.patch.object(cam, "running_claude_processes", lambda: procs), \
                mock.patch.object(cam, "claude_activity", return_value=False):
            cam._KEY_ANSWERS.clear()  # 还没有 .claude.json：没问过
            got = rows()
            self.assertEqual(got[301], ("api_key", None))
            self.assertEqual(got[302], ("api_key", None))
            self.assertEqual(got[303], (None, "工作号"))  # 终端里、没同意过：还是订阅登录，一小时前登录的是工作号
            self.assertEqual(got[304], (None, "工作号"))  # 老钩子没记：照旧
            self.assertEqual(got[305], (None, "工作号"))
            answers([], ["TAIL-OF-REJECTED-KEY"])
            self.assertEqual(rows()[303], (None, "工作号"))
            answers(["TAIL-OF-APPROVED-KEY"], [])
            self.assertEqual(rows()[303], ("api_key", None))
            answers(["TAIL-OF-APPROVED-KEY"], ["TAIL-OF-REJECTED-KEY"])
            self.assertEqual(rows()[303], ("api_key_maybe", None))
            view = cam.sessions_view(data)
            texts = {r["pid"]: r["login_text"] for r in view["sessions"]}
            self.assertIn("API Key", texts[301])
            self.assertIn("/status", texts[303])
            self.assertIsNone(texts[305])
            self.assertNotIn("TAIL-OF", json.dumps(view, ensure_ascii=False))
            write(cam.claude_json_file(), "{ 写了一半")
            cam._KEY_ANSWERS.clear()
            self.assertEqual(rows()[303], ("api_key_maybe", None))  # 读不了：不猜

    @unittest.skipIf(os.name == "nt", "用假的 /proc 当进程表（Linux 的做法）；Windows 上会话页看的是系统的进程表，那条路在上一条用例里测")
    def test_linux_sessions_combine_proc_and_hook_for_key_logins(self):
        """Linux：/proc 里看得到启动时就带着的环境变量，写在 settings.json 的 env 里的看不到，靠钩子记的补上；
        带着 API Key 但在终端里没同意用的，还是本机登录（切号时要算它一个）。"""
        cam = self.cam
        now = time.time()
        cfg = cam.claude_config_dir()
        self._fake_proc(401, ["claude"], {"PATH": "/bin"}, cwd="/w/relay", age=600)  # key 写在 settings.json 里
        self._fake_proc(402, ["claude"], {"ANTHROPIC_API_KEY": "sk-ant-api03-SECRET"}, cwd="/w/declined", age=600)
        self._fake_proc(403, ["claude", "-p", "x"], {"ANTHROPIC_API_KEY": "sk-ant-api03-SECRET"}, cwd="/w/script", age=600)
        self._fake_proc(404, ["claude"], {"ANTHROPIC_API_KEY": "sk-ant-api03-SECRET"}, cwd="/w/unknown", age=600)
        for pid, entry in ((402, "cli"), (403, "sdk-cli")):
            write(os.path.join(cfg, "sessions", f"{pid}.json"), json.dumps(
                {"pid": pid, "sessionId": f"sid-{pid}", "cwd": "/w", "startedAt": int((now - 600) * 1000), "entrypoint": entry}))
        write(cam.claude_json_file(), json.dumps({"customApiKeyResponses": {"approved": [], "rejected": ["TAIL"]}}))
        write(cam.session_state_path(), json.dumps({"sessions": {
            "s-relay": {"state": "idle", "last_ts": now - 5, "pids": [401], "cwd": "/w/relay", "transcript": "",
                        "env": ["ANTHROPIC_AUTH_TOKEN"], "entry": "cli"}}}))
        cam._KEY_ANSWERS.clear()
        sessions = {s["pid"]: s for s in cam.claude_sessions()}
        self.assertEqual({p: s["login"] for p, s in sessions.items()},
                         {401: "machine", 402: "machine", 403: "api_key", 404: "api_key_maybe"})
        self.assertEqual(sessions[402]["env"], ["ANTHROPIC_API_KEY"])
        self.assertNotIn("SECRET", json.dumps(sessions))
        cam._ACTIVITY["rates"] = {}
        cam.running_claude_processes = self._real_procs
        with mock.patch.object(cam, "claude_activity", return_value=False):
            rows = {r["pid"]: r["login"] for r in cam.sessions_view({"accounts": [], "active": {}})["sessions"]}
        self.assertEqual(rows, {401: "api_key", 402: "machine", 403: "api_key", 404: "api_key_maybe"})
        # 切号时“还有谁拿着旧登录”：没同意用 Key 的那个算，脚本里用 Key 的不算，看不出的算
        released = (__import__("datetime").datetime.now(__import__("datetime").timezone.utc)).isoformat()
        self.assertEqual(cam.pending_holders({"released_at": released}), 3)

    def test_match_sessions_without_cwd_guesses_by_recent_activity(self):
        """Windows 看不出进程的工作目录：先按钩子记的 pid 对，剩下的钩子记录按最近有动静的先后分给没对上的进程，标 guess；
        别的系统不猜，对不上就空着。"""
        cam = self.cam
        procs = [(301, "claude"), (302, "claude"), (303, "claude")]
        info = {301: {}, 302: {}, 303: {}}
        recs = {"s-old": {"last_ts": 100, "pids": [], "transcript": ""},
                "s-new": {"last_ts": 300, "pids": [], "transcript": ""},
                "s-pid": {"last_ts": 200, "pids": [302], "transcript": ""}}
        pick = lambda: {r[0]: (r[1], r[4]) for r in cam.match_sessions(procs, info, recs)}  # noqa: E731
        with mock.patch.object(cam, "IS_WIN", True):
            self.assertEqual(pick(), {301: ("s-new", "guess"), 302: ("s-pid", "hook"), 303: ("s-old", "guess")})
        with mock.patch.object(cam, "IS_WIN", False):
            self.assertEqual(pick(), {301: (None, None), 302: ("s-pid", "hook"), 303: (None, None)})

    def test_windows_sessions_know_which_account(self):
        """Windows：进程表里带着启动时间，会话按它对切换记录认出用的是哪个号；认不出时间（进程表里没有、比第一条切换记录还早）
        而只有一个 Claude Code 号、它就是当前登录时，写这个号。"""
        import datetime as dt
        cam = self.cam
        now = time.time()
        iso = lambda secs: dt.datetime.fromtimestamp(now - secs, dt.timezone.utc).isoformat()  # noqa: E731
        table = [(301, "C:\\npm\\node.exe", "node.exe", "node C:\\npm\\claude\\cli.js", int(now - 3600)),
                 (302, "C:\\bin\\claude.exe", "claude.exe", "claude --resume", None),
                 (303, "C:\\bin\\claude.exe", "claude.exe", "claude", int(now - 60))]
        procs = [(p, c) for p, _, _, c, _ in table]
        cam._ACTIVITY["rates"] = {}
        with mock.patch.object(cam, "IS_WIN", True), mock.patch.object(cam, "proc_root", lambda: None), \
                mock.patch.object(cam, "windows_processes", lambda max_age=0: table), \
                mock.patch.object(cam, "running_claude_processes", lambda: procs), \
                mock.patch.object(cam, "claude_activity", return_value=False):
            info = cam.claude_proc_info(procs)
            self.assertAlmostEqual(info[301]["secs"], 3600, delta=5)
            self.assertNotIn("secs", info[302])
            two = {"accounts": [{"id": "a1", "kind": "claude_code", "label": "个人号"},
                                {"id": "b1", "kind": "claude_code", "label": "工作号"}],
                   "active": {"claude_code": "a1"}, "switch_log": [{"at": iso(10000), "id": "b1"}, {"at": iso(600), "id": "a1"}]}
            rows = {r["pid"]: r for r in cam.sessions_view(two)["sessions"]}
            self.assertEqual(rows[301]["account"], "工作号")  # 一小时前启动：那时登录的是工作号
            self.assertEqual(rows[303]["account"], "个人号")
            self.assertIsNone(rows[302]["account_id"])  # 两个号、不知道什么时候启动的：不猜
            one = {"accounts": [{"id": "a1", "kind": "claude_code", "label": "个人号"},
                                {"id": "w1", "kind": "web", "label": "网页号"}],
                   "active": {"claude_code": "a1"}, "switch_log": [{"at": iso(60 * 5), "id": "a1"}]}  # 五分钟前才导入
            rows = {r["pid"]: r for r in cam.sessions_view(one)["sessions"]}
            self.assertEqual({p: r["account"] for p, r in rows.items()}, {301: "个人号", 302: "个人号", 303: "个人号"})
            one["active"]["claude_code"] = None  # 退出登录了：不算它的
            rows = {r["pid"]: r for r in cam.sessions_view(one)["sessions"]}
            self.assertEqual(rows[302]["account_id"], None)

    def test_sessions_use_claude_code_own_registry(self):
        """Claude Code（新版）自己记的 <配置目录>/sessions/<pid>.json：Windows 上看不出工作目录、没装钩子，也能对上会话，
        读出项目、模型、上下文；启动时间也从这里来。文件对不上的进程照旧。"""
        cam = self.cam
        now = time.time()
        proj = os.path.join(self.tmp, "work", "shop")
        os.makedirs(proj)
        cfg = cam.claude_config_dir()
        tr = os.path.join(cfg, "projects", cam.project_dir_name(proj), "sid-shop.jsonl")
        write(tr, json.dumps({"type": "user", "message": {"role": "user", "content": "SECRET"}, "cwd": proj,
                              "timestamp": "2026-11-26T01:00:00Z"}) + "\n" +
              json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5",
                                                           "usage": {"input_tokens": 5, "cache_read_input_tokens": 1000,
                                                                     "cache_creation_input_tokens": 10, "output_tokens": 3},
                                                           "content": [{"type": "text", "text": "SECRET"}]}}) + "\n")
        write(os.path.join(cfg, "projects", cam.project_dir_name(proj), "newer-other.jsonl"), "")  # 同目录里更新的别的记录：不能抢
        write(os.path.join(cfg, "sessions", "401.json"), json.dumps(
            {"pid": 401, "sessionId": "sid-shop", "cwd": proj, "startedAt": int((now - 7200) * 1000), "status": "idle"}))
        write(os.path.join(cfg, "sessions", "402.json"), "{\"pid\": 402, \"sessionId\"")  # 正在写、读到一半
        write(os.path.join(cfg, "sessions", "403.json"), json.dumps(  # 弹着权限确认，没装钩子
            {"pid": 403, "sessionId": "sid-wait", "cwd": os.path.join(self.tmp, "work", "blog"), "status": "waiting"}))
        table = [(401, "C:\\bin\\claude.exe", "claude.exe", "claude", None),
                 (402, "C:\\bin\\claude.exe", "claude.exe", "claude", int(now - 60)),
                 (403, "C:\\bin\\claude.exe", "claude.exe", "claude", int(now - 30))]
        procs = [(p, c) for p, _, _, c, _ in table]
        data = {"accounts": [{"id": "a1", "kind": "claude_code", "label": "个人号"},
                             {"id": "b1", "kind": "claude_code", "label": "工作号"}],
                "active": {"claude_code": "a1"},
                "switch_log": [{"at": dt.datetime.fromtimestamp(now - 10000, dt.timezone.utc).isoformat(), "id": "b1"},
                               {"at": dt.datetime.fromtimestamp(now - 600, dt.timezone.utc).isoformat(), "id": "a1"}]}
        cam._ACTIVITY["rates"] = {}
        with mock.patch.object(cam, "IS_WIN", True), mock.patch.object(cam, "proc_root", lambda: None), \
                mock.patch.object(cam, "windows_processes", lambda max_age=0: table), \
                mock.patch.object(cam, "running_claude_processes", lambda: procs), \
                mock.patch.object(cam, "claude_activity", return_value=False):
            view = cam.sessions_view(data)
            cam._SESSION_CACHE[:] = [0.0, 0]
            att = cam.attention_view()  # 红绿灯：没装钩子也知道有一个在等你确认
            wait = os.path.join(cfg, "sessions", "403.json")
            with open(wait, encoding="utf-8") as f:
                waiting_file = f.read()
            write(wait, waiting_file.replace('"waiting"', '"busy"'))  # 答完确认：红绿灯马上停，不等会话数的缓存
            answered = cam.attention_view()
            write(wait, waiting_file)
        self.assertIsNone(answered)
        rows = {r["pid"]: r for r in view["sessions"]}
        a = rows[401]
        self.assertEqual((a["id"], a["matched"], a["project"], a["model"], a["turns"], a["account"]),
                         ("sid-shop", "registry", "shop", "claude-opus-5-5", 1, "工作号"))  # 两小时前启动：那时是工作号
        self.assertEqual(a["context_used"], 1018)
        self.assertEqual((rows[402]["matched"], rows[402]["account"]), (None, "个人号"))
        self.assertNotIn("SECRET", json.dumps(view, ensure_ascii=False))
        # 状态：Claude Code 自己记的为准，记不了的才猜；等你确认的排最前面
        self.assertEqual([(r["pid"], r["state"], r["state_by"]) for r in view["sessions"]],
                         [(403, "waiting", "claude_code"), (401, "idle", "claude_code"), (402, "idle", "guess")])
        self.assertEqual((rows[403]["project"], view["waiting"]), ("blog", 1))
        self.assertEqual(att, {"count": 1, "text": "Claude Code 在等你确认", "since": None})

        # 每个会话都有记录时，后台挂着的命令吃 CPU 不算“正在回答”；有猜的会话时照旧按 CPU 说
        def counts():
            with mock.patch.object(cam, "IS_WIN", True), mock.patch.object(cam, "proc_root", lambda: None), \
                    mock.patch.object(cam, "windows_processes", lambda max_age=0: table), \
                    mock.patch.object(cam, "running_claude_processes", lambda: procs), \
                    mock.patch.object(cam, "claude_activity", return_value=True):  # 整体看在吃 CPU
                cam._SESSION_CACHE[:] = [0.0, 0]
                self.assertEqual(cam.session_count(), 3)
                return cam.session_busy(), cam.session_counts()

        write(os.path.join(cfg, "sessions", "402.json"), json.dumps({"pid": 402, "sessionId": "sid-bg", "status": "shell"}))
        self.assertEqual(counts(), (False, {"answering": 0, "waiting": 1}))
        os.remove(os.path.join(cfg, "sessions", "402.json"))
        self.assertEqual(counts(), (True, {"answering": None, "waiting": 1}))

    def test_windows_console_programs_run_without_window(self):
        """Windows：后台起的 cam 进程（面板服务、环境检测）带一个看不见的控制台，不用 DETACHED_PROCESS（没有控制台时它再调
        powershell 每次都会弹一个蓝框）；查进程、读系统设置、git 这些控制台程序都加 CREATE_NO_WINDOW。"""
        cam = self.cam
        calls = []

        def fake_run(cmd, **kw):
            calls.append((cmd[0], kw.get("creationflags")))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        hide = {"creationflags": 0x08000000}
        with mock.patch.object(cam, "NO_WINDOW", hide), mock.patch.object(cam.subprocess, "run", fake_run):
            cam._run_text(["reg", "query", "HKCU"])
            cam.windows_processes()
            cam.claude_version("claude")
            cam.git(self.tmp, "status")
        self.assertEqual(calls, [("reg", 0x08000000), ("powershell", 0x08000000), ("claude", 0x08000000),
                                 ("git", 0x08000000)])

        spawned = []
        with mock.patch.object(cam, "IS_WIN", True), mock.patch.dict(os.environ, {"CAM_NO_BG_CHECK": ""}), \
                mock.patch.object(cam.subprocess, "Popen", lambda cmd, **kw: spawned.append(kw["creationflags"])):
            self.assertTrue(cam.spawn_background_check())
        self.assertEqual(spawned, [cam.BG_FLAGS])
        self.assertTrue(cam.BG_FLAGS & 0x08000000)  # CREATE_NO_WINDOW
        self.assertFalse(cam.BG_FLAGS & 0x00000008)  # 不是 DETACHED_PROCESS
        if os.name != "nt":
            self.assertEqual(cam.NO_WINDOW, {})  # 别的系统上 subprocess 不认 creationflags，传了会报错

    @unittest.skipIf(os.name == "nt", "假的 /proc 用符号链接记工作目录（Linux 的做法），Windows 上读回来的路径带 \\\\?\\ 前缀，对不上")
    def test_sessions_view(self):
        """会话页：进程对上会话（钩子记的 pid → 工作目录 → 那个目录里最新的记录），读出状态、模型、几轮、上下文；
        组成只给还在跑的会话；红绿灯数几个在回答、几个等你确认。消息内容不出现在返回里。"""
        import datetime as dt
        cam = self.cam
        now = time.time()
        proj_a, proj_b = os.path.join(self.tmp, "work", "alpha"), os.path.join(self.tmp, "work", "beta")
        for d in (proj_a, proj_b):
            os.makedirs(d)
        root = os.path.join(self.tmp, ".claude", "projects")
        dump = lambda ls: "".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) + "\n" for x in ls)  # noqa: E731
        u = lambda cr, out: {"input_tokens": 5, "cache_read_input_tokens": cr, "cache_creation_input_tokens": 100, "output_tokens": out}  # noqa: E731

        def transcript(cwd, sid, model, cr, prompts, age):
            p = os.path.join(root, cam.project_dir_name(cwd), sid + ".jsonl")
            lines = []
            for i in range(prompts):
                lines.append({"type": "user", "message": {"role": "user", "content": f"SECRET-PROMPT-{i}"}, "cwd": cwd,
                              "timestamp": "2026-11-18T01:00:00Z"})
                lines.append({"type": "assistant", "message": {"role": "assistant", "model": model, "usage": u(cr, 50),
                                                               "content": [{"type": "text", "text": "SECRET-REPLY"}]}})
            write(p, dump(lines))
            os.utime(p, (now - age, now - age))
            return p

        ta = transcript(proj_a, "sess-a", "claude-opus-5-5", 300000, 3, 400)
        transcript(proj_a, "sess-a2", "claude-sonnet-5-5", 150000, 1, 5)
        transcript(proj_b, "old-b", "claude-opus-5-5", 1000, 1, 9000)
        transcript(proj_b, "sess-b", "claude-haiku-4-5", 170000, 2, 600)
        self._fake_proc(201, ["claude"], {}, cwd=proj_a, age=3600)
        self._fake_proc(202, ["claude", "--resume"], {}, cwd=proj_b, age=7200)
        self._fake_proc(203, ["claude"], {"CLAUDE_CODE_OAUTH_TOKEN": "tok"}, cwd=proj_a, age=60)
        self._fake_proc(209, ["python3", "x.py"], {}, cwd=proj_a, age=60)  # 不是 claude
        write(cam.session_state_path(), json.dumps({"sessions": {
            "sess-a": {"state": "busy", "last_ts": now - 30, "pids": [9999, 201], "cwd": proj_a, "transcript": ta},
            "sess-a2": {"state": "busy", "last_ts": now - 20, "pids": [9998], "cwd": proj_a, "transcript": ""},
            "gone": {"state": "busy", "last_ts": now - 10, "pids": [12345], "cwd": "/elsewhere", "transcript": ""}}}))
        write(cam.attention_path(), json.dumps({"sessions": {"sess-a2": {"since_ts": now - 3, "since": "x", "transcript": "", "tool": "Bash"}}}))
        iso = lambda secs: dt.datetime.fromtimestamp(now - secs, dt.timezone.utc).isoformat()  # noqa: E731
        data = {"accounts": [{"id": "a1", "label": "个人号"}, {"id": "b1", "label": "工作号"}],
                "active": {"claude_code": "a1"}, "switch_log": [{"at": iso(10000), "id": "b1"}, {"at": iso(5000), "id": "a1"}]}
        cam._ACTIVITY["rates"] = {}
        cam.running_claude_processes = self._real_procs  # 读上面那个假的 /proc（tearDown 换回去）
        with mock.patch.object(cam, "claude_activity", return_value=False):
            view = cam.sessions_view(data)
            rows = {r["pid"]: r for r in view["sessions"]}
            self.assertEqual((view["known"], view["count"], view["answering"], view["waiting"]), (True, 3, 1, 1))
            self.assertEqual([r["pid"] for r in view["sessions"]], [203, 201, 202])  # 等你确认的在前，然后在回答的，然后空闲的
            a, b, c = rows[201], rows[202], rows[203]
            self.assertEqual((a["id"], a["matched"], a["state"], a["project"], a["turns"], a["model"]),
                             ("sess-a", "hook", "busy", "alpha", 3, "claude-opus-5-5"))
            self.assertEqual((a["account_id"], a["account"]), ("a1", "个人号"))  # 一小时前启动：那时登录的是个人号
            self.assertEqual((a["context_used"], a["context_window"], a["window_exact"], a["health"]),
                             (300155, 1000000, True, "ok"))
            self.assertEqual(a["cache_hit"], round(300000 / 300105, 4))
            self.assertTrue(a["cwd"].startswith("~/") and a["cwd"].endswith("work/alpha"), a["cwd"])
            self.assertEqual((c["id"], c["matched"], c["state"], c["account_id"], c["login"]), ("sess-a2", "cwd", "waiting", None, "own_token"))
            self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", c["login_text"])
            self.assertEqual((b["id"], b["matched"], b["state"], b["account_id"]), ("sess-b", "newest", "idle", "b1"))
            self.assertEqual((b["context_window"], b["health"]), (200000, "high"))  # 17 万 / 20 万
            self.assertNotIn("SECRET", json.dumps(view, ensure_ascii=False))
            det = cam.session_detail(data, "sess-a")
            self.assertEqual(det["session"]["id"], "sess-a")
            comp = det["composition"]
            self.assertEqual((comp["total"], comp["window"], comp["exact"]), (300155, 1000000, True))
            self.assertEqual(sorted(i["name"] for i in comp["items"]), ["第 1 轮", "第 2 轮", "第 3 轮"])
            self.assertEqual(sum(comp["categories"].values()), 300155)
            self.assertNotIn("SECRET", json.dumps(det, ensure_ascii=False))
            with self.assertRaises(cam.CamError):
                cam.session_detail(data, "gone")
            # 红绿灯：几个在回答、几个等你确认
            cam._SESSION_CACHE[:] = [0.0, 0]
            self.assertEqual(cam.session_count(max_age=0), 3)
            self.assertEqual(cam.session_counts(), {"answering": 1, "waiting": 1})
            self.assertEqual(cam.sessions_brief()["text"], "3 个会话 · 1 个在回答 · 1 个等你确认")
        with mock.patch.object(cam, "running_claude_processes", return_value=cam.ProcsUnknown()):
            self.assertEqual(cam.sessions_view(data)["known"], False)

    def test_usage_time_is_when_the_numbers_are_from(self):
        """用量没取到时（断网、限流、登录过期而后台不替它续）旧数字留着，“用量更新”的时间也还是旧数字的时间，不写成刚刚；
        另记 checked_at（什么时候查的），体检用它看后台有没有在查。"""
        cam = self.cam
        a_id, b_id = self._two_accounts()
        MockAnthropic.tokens = {"at-A1": {"u5": 10.0, "u7": 5.0, "email": "a@x.com", "plan": "max"},
                                "at-B1": {"u5": 75.0, "u7": 30.0, "email": "b@x.com", "plan": "max"}}
        self.assertEqual(self.run_cam("usage"), 0)
        store = cam.Store()
        u = next(a for a in store.load()["accounts"] if a["id"] == a_id)["usage"]
        self.assertEqual((u["error"], u["fetched_at"]), (None, u["checked_at"]))
        old = "2026-01-01T00:00:00+00:00"
        with store.lock():
            d = store.load()
            for a in d["accounts"]:
                a["usage"]["fetched_at"] = a["usage"]["checked_at"] = old
            store.save(d)
        MockAnthropic.usage_code = 429
        cam.refresh_usage(store)
        d = store.load()
        u = next(a for a in d["accounts"] if a["id"] == a_id)["usage"]
        self.assertIn("429", u["error"])
        self.assertEqual((u["five_hour"]["utilization"], u["fetched_at"]), (10.0, old))  # 数字和它的时间都是上次那份
        self.assertGreater(cam.parse_iso(u["checked_at"]), cam.parse_iso(old))
        fresh = [(i["level"], i["text"]) for i in cam.usage_freshness(d, True, 10)]
        self.assertEqual(fresh, [("ok", "A：用量上次刷新 刚刚"), ("ok", "B：用量上次刷新 刚刚")])  # 查是查了的，没取到另有一条说
        MockAnthropic.usage_code = None
        cam.refresh_usage(store)
        u = next(a for a in store.load()["accounts"] if a["id"] == a_id)["usage"]
        self.assertEqual((u["error"], u["fetched_at"]), (None, u["checked_at"]))
        self.assertGreater(cam.parse_iso(u["fetched_at"]), cam.parse_iso(old))
        # 体检里的一句话：窗口早就重置了的数字要标出来
        self.assertEqual(cam._usage_brief({"five_hour": {"utilization": 8, "resets_at": "2020-01-01T00:00:00Z"},
                                           "seven_day": {"utilization": 11, "resets_at": "2999-01-01T00:00:00Z"}}),
                         "5 小时已用 8%（这个窗口已经重置，是旧数字），7 天已用 11%")
        self.assertEqual(cam._usage_brief({"five_hour": {"utilization": 3, "resets_at": None}}), "5 小时已用 3%")

    def test_parse_iso_fractional_seconds(self):
        """桌面版（Rust）写的时间带 9 位小数秒；Python 3.10 及以前的 fromisoformat 只认 3 位或 6 位，先凑成 6 位再解析。"""
        cam = self.cam
        self.assertEqual(cam._iso_for_python("2026-11-10T12:24:19.123456789+00:00"), "2026-11-10T12:24:19.123456+00:00")
        self.assertEqual(cam._iso_for_python("2026-11-10T12:24:19.5Z"), "2026-11-10T12:24:19.500000+00:00")
        self.assertEqual(cam._iso_for_python("2026-11-10T12:24:19+08:00"), "2026-11-10T12:24:19+08:00")
        for raw, micro in (("2026-11-10T12:24:19.123456789+00:00", 123456), ("2026-11-10T12:24:19.5Z", 500000),
                           ("2026-11-10T12:24:19.12+00:00", 120000), ("2026-11-10T12:24:19Z", 0), ("2026-11-10 12:24:19.1234", 123400)):
            d = cam.parse_iso(raw)
            self.assertEqual((d.hour, d.minute, d.second, d.microsecond, d.utcoffset()), (12, 24, 19, micro, dt.timedelta(0)), raw)
        self.assertEqual(cam.parse_iso("2026-11-10T20:24:19.25+08:00"), cam.parse_iso("2026-11-10T12:24:19.250Z"))
        self.assertEqual(cam.parse_iso("2026-11-10").isoformat(), "2026-11-10T00:00:00+00:00")
        self.assertIsNone(cam.parse_iso("不是时间"))
        self.assertIsNone(cam.parse_iso(None))

    def test_server_does_not_log_client_disconnects(self):
        # 面板关掉、卡片收起时请求半路断开：不算出错，日志里不打调用栈；别的异常照常打
        srv = self.cam.ThreadingServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
        try:
            for exc, noisy in ((ConnectionResetError(104, "reset"), False), (BrokenPipeError(32, "pipe"), False), (ValueError("x"), True)):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    try:
                        raise exc
                    except Exception:  # noqa: BLE001
                        srv.handle_error(None, ("127.0.0.1", 1))
                self.assertEqual(bool(err.getvalue()), noisy, exc)
        finally:
            srv.server_close()

    # ---- 锁

    def test_lock_excludes_threads_and_is_released_when_process_dies(self):
        store = self.cam.Store()
        with store.lock():
            other = self.cam.FileLock(os.path.join(store.root, "accounts.lock"))
            self.assertFalse(other.try_acquire())  # 同一进程的另一次加锁也要等
        self.assertTrue(other.try_acquire())
        other.release()
        # 子进程拿着锁时被强杀：锁由系统回收，不用等 60 秒
        code = ("import sys,time; sys.path.insert(0, sys.argv[1]); import cam; "
                "l = cam.Store().lock(); l.__enter__(); print('locked', flush=True); time.sleep(60)")
        p = subprocess.Popen([sys.executable, "-c", code, HERE], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(p.stdout.readline().strip(), "locked")
            self.assertFalse(other.try_acquire())
        finally:
            p.kill()
            p.wait()
            p.stdout.close()
        t0 = time.monotonic()
        with store.lock():
            pass
        self.assertLess(time.monotonic() - t0, 2)

    def test_background_work_has_single_owner(self):
        store = self.cam.Store()
        lease = store.background_lock()
        self.assertTrue(lease.try_acquire())
        try:
            self.assertFalse(store.background_lock().try_acquire())
            os.environ["CAM_MENU_NO_NOTIFY"] = "1"
            sys.path.insert(0, os.path.join(HERE, "..", "extras", "swiftbar"))
            import cam_menu
            cam_menu = importlib.reload(cam_menu)
            cam_menu.cam = self.cam
            self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
            st = cam_menu.background_work(store)
            self.assertEqual(st.get("bg_owner"), "other")
            self.assertEqual(self.data()["accounts"], [])  # 后台任务归别人，这里没动数据
        finally:
            lease.release()
        self.assertIsNone(cam_menu.background_work(store).get("bg_owner"))
        self.assertEqual(len(self.data()["accounts"]), 1)

    # ---- 通知：菜单栏点切换、cam serve 的后台任务

    def _menu_plugin(self):
        os.environ["CAM_MENU_NO_NOTIFY"] = "1"
        os.environ["CAM_MENU_REFRESH_MIN"] = "0"
        os.environ["CAM_MENU_MINI"] = "0"  # 测试里不去起 cam serve（卡片小面板要它）
        sys.path.insert(0, os.path.join(HERE, "..", "extras", "swiftbar"))
        import cam_menu
        cam_menu = importlib.reload(cam_menu)
        cam_menu.cam = self.cam
        return cam_menu

    def test_menubar_stream_survives_errors(self):
        # 流式插件常驻，SwiftBar 不会重启退出了的流式插件：里面出了没料到的错不能退出，记日志、菜单栏显示“出错了”，歇一会儿从头再跑
        cam_menu = self._menu_plugin()
        store = self.cam.Store()
        os.makedirs(store.root, exist_ok=True)
        tries, naps = [], []

        def flaky(st):
            tries.append(1)
            if len(tries) < 4:
                raise KeyError("boom")
            return None  # SwiftBar 关了：正常返回

        out = io.StringIO()
        with mock.patch.object(cam_menu, "_stream", flaky), mock.patch.object(cam_menu.time, "sleep", naps.append), \
                mock.patch.object(sys, "stdout", out):
            self.assertIsNone(cam_menu.stream(store))
        self.assertEqual(len(tries), 4)
        self.assertEqual(naps, [5, 10, 15])  # 连着出错越歇越久
        self.assertEqual(out.getvalue().count("~~~\nClaude ⚠"), 3)
        errs = self.cam.bg_log_recent(store)
        self.assertEqual(len(errs), 3)
        self.assertTrue(errs[0][2].startswith("流式插件出错，稍后从头再跑：KeyError: 'boom'"), errs[0])
        # 菜单画不出来：每帧都会再错一次，同样的错只记一笔
        with mock.patch.object(cam_menu, "render", side_effect=ValueError("坏了")):
            for _ in range(5):
                self.assertIn("出错了：坏了", cam_menu.stream_frame(store, {}, 0.0))
        self.assertEqual(len(self.cam.bg_log_recent(store)), 4)
        # SwiftBar 已经关了（写 stdout 失败）：出错后不再重试，直接退出
        with mock.patch.object(cam_menu, "_stream", side_effect=KeyError("boom")), \
                mock.patch.object(sys, "stdout", mock.Mock(write=mock.Mock(side_effect=BrokenPipeError))):
            self.assertIsNone(cam_menu.stream(store))

    def test_menubar_stream_refreshes_beside_the_frames(self):
        # 流式模式第一轮后台任务在前台做（第一帧就有数据），之后的在旁边的线程里做：刷新用量、测环境网不好时要十几秒，
        # 这期间照常推帧（动画、灯不停）；做完换上新的状态；还在做时代码换了也先不换进程，等它做完
        cam_menu = self._menu_plugin()
        store = self.cam.Store()
        release, returned = threading.Event(), threading.Event()
        rounds, seen, execs = [], [], []
        clock, loops = [0.0], [0]
        real_sleep = time.sleep

        def bg(s):
            rounds.append(1)
            if len(rounds) == 2:
                release.wait(5)
                returned.set()
            return {"n": len(rounds)}

        def nap(sec):
            if sec == 1:  # 代码换了之后等一秒再换
                return
            loops[0] += 1
            clock[0] += 61 if loops[0] == 1 else 1
            if loops[0] == 5:
                release.set()
                returned.wait(5)
                real_sleep(0.2)  # 等旁边的线程把结果放好

        with mock.patch.object(cam_menu, "background_work", bg), \
                mock.patch.object(cam_menu, "stream_frame", lambda s, st, ph: seen.append(st.get("n")) or f"f{len(seen)}\n"), \
                mock.patch.object(cam_menu, "launcher_fix", lambda s, st: None), \
                mock.patch.object(cam_menu, "source_stamp", lambda: "old" if loops[0] < 2 else "new"), \
                mock.patch.object(cam_menu, "source_ok", lambda: True), \
                mock.patch.object(cam_menu.os, "execv", lambda *a: execs.append(loops[0])), \
                mock.patch.object(cam_menu.os, "getppid", lambda: 1 if loops[0] >= 7 else 4242), \
                mock.patch.object(cam_menu.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(cam_menu.time, "sleep", nap), \
                mock.patch.object(sys, "stdout", io.StringIO()):
            self.assertIsNone(cam_menu._stream(store))
        self.assertEqual(len(rounds), 2)
        self.assertEqual(seen, [1, 1, 1, 1, 1, 2, 2])  # 第二轮在做的那几帧照常推（用上一轮的数据），做完换上新的
        self.assertEqual(execs, [5])  # 代码在第 2 帧后就换了，等后台那一轮做完才换进程

    def test_menubar_stream_notices_dead_serve_quickly(self):
        # 流式模式一分钟才完整探测一次卡片用的 cam serve；它中途没了（崩了、被结束了）不能等满一分钟：5 秒看一眼端口，没人听就马上重新探测
        cam_menu = self._menu_plugin()
        store = self.cam.Store()
        clock = [1000.0]
        probes, alive = [], [True]
        with mock.patch.object(cam_menu, "MINI", True), mock.patch.object(cam_menu, "STREAMING", True), \
                mock.patch.object(cam_menu.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(cam_menu, "_probe_mini", lambda s: probes.append(clock[0]) or (8787, "t")), \
                mock.patch.object(cam_menu, "_listening", lambda p: alive[0]), \
                mock.patch.object(cam_menu, "_MINI_CACHE", [0.0, None]), mock.patch.object(cam_menu, "_MINI_ALIVE", [0.0]):
            self.assertEqual(cam_menu.mini_endpoint(store), (8787, "t"))
            for dt_ in (0.25, 3, 6, 20):  # 还在听：一分钟内不重新探测
                clock[0] = 1000 + dt_
                cam_menu.mini_endpoint(store)
            self.assertEqual(len(probes), 1)
            alive[0] = False
            clock[0] = 1022  # 刚看过端口不到 5 秒：先不看
            cam_menu.mini_endpoint(store)
            self.assertEqual(len(probes), 1)
            clock[0] = 1026
            cam_menu.mini_endpoint(store)
            self.assertEqual(probes, [1000.0, 1026])  # 端口没人听了：马上重新探测（它会再起一个 cam serve）
        with mock.patch.object(cam_menu, "_probe_mini", lambda s: probes.append(0) or None), \
                mock.patch.object(cam_menu, "_MINI_CACHE", [0.0, None]):
            self.assertIsNone(cam_menu.mini_endpoint(store))  # 经典模式（每分钟一个新进程）照旧每次都探测
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        self.addCleanup(sock.close)
        self.assertTrue(cam_menu._listening(sock.getsockname()[1]))
        free = sock.getsockname()[1]
        sock.close()
        self.assertFalse(cam_menu._listening(free))

    def test_menubar_switch_reports_result_by_notification(self):
        a_id, b_id = self._two_accounts()  # 当前是 B
        cam_menu = self._menu_plugin()
        store = self.cam.Store()
        sent = []
        with mock.patch.object(self.cam, "notify", lambda t, b: sent.append((t, b))), \
                mock.patch.dict(os.environ, {"CAM_MENU_NO_NOTIFY": ""}):
            cam_menu.notify("标题", "正文")  # 插件和 cam serve 用同一个实现
        self.assertEqual(sent, [("标题", "正文")])
        told = []
        cam_menu.notify = lambda title, body: told.append((title, body))
        # 点切换跑的是插件自己的 switch 命令：SwiftBar 没有终端，cam 的输出没人看得到
        lines = []
        cam_menu.render(store, {}, out=lines.append)
        clicks = [l for l in lines if 'param2="switch"' in l]
        self.assertTrue(clicks and all(f'param1="{menu_arg(cam_menu.MENU_PY)}"' in l for l in clicks), clicks)
        # 有会话在跑：不打断，登记等待并通知
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        self.assertEqual(cam_menu.switch_from_menu(store, a_id), 0)
        self.assertEqual(told[-1][0], "等会话结束后切换")
        d = self.data()
        self.assertEqual((d["active"]["claude_code"], d["pending_switch"]["account"]), (b_id, a_id))
        # 会话退出后，插件下一轮切过去，再通知一次
        self.cam.running_claude_processes = lambda: []
        cam_menu.background_work(store)
        self.assertEqual(told[-1][0], "已切换账号")
        self.assertEqual(self.data()["active"]["claude_code"], a_id)
        # 没有会话：直接切；出错也通知
        self.assertEqual(cam_menu.switch_from_menu(store, b_id), 0)
        self.assertEqual(told[-1][0], "已切换账号")
        self.assertEqual(cam_menu.switch_from_menu(store, "nobody"), 1)
        self.assertEqual(told[-1][0], "切换失败")
        self.assertIn("找不到账号", told[-1][1])

    def test_export_diagnostic_from_menu_and_tray(self):
        """出事的号：菜单栏 / 托盘子菜单里直接有“导出诊断（存到桌面）”，点了存到桌面、弹通知、打开所在文件夹；没事的号不出这一项。"""
        a_id, b_id = self._two_accounts()  # 当前是 B
        cam_menu = self._menu_plugin()
        store = self.cam.Store()
        with mock.patch.object(self.cam, "fetch_code_usage", side_effect=self.cam.CamError("HTTP 403：This organization has been disabled.")):
            self.cam.refresh_usage(store, a_id)
        lines = []
        cam_menu.render(store, {}, out=lines.append)
        diag = [l for l in lines if cam_menu.DIAG_ITEM in l]
        self.assertEqual(len(diag), 1, diag)  # 只有出事的 A 有，B 没有
        self.assertIn(f'param3="{a_id}"', diag[0])
        self.assertIn('param2="diag"', diag[0])
        self.assertIn(f'param1="{menu_arg(cam_menu.MENU_PY)}"', diag[0])
        self.assertTrue(diag[0].startswith("--"))  # 在子菜单里
        # 桌面：有桌面放桌面，没有放“下载”，再没有放主目录（Windows 按注册表找，这里不测）
        if os.name != "nt":
            os.makedirs(os.path.join(self.tmp, "Downloads"))
            self.assertEqual(os.path.realpath(self.cam.export_dir()), os.path.realpath(os.path.join(self.tmp, "Downloads")))
            os.makedirs(os.path.join(self.tmp, "Desktop"))
            self.assertEqual(os.path.realpath(self.cam.export_dir()), os.path.realpath(os.path.join(self.tmp, "Desktop")))
        out_dir = os.path.join(self.tmp, "out")
        os.makedirs(out_dir)
        told, shown = [], []
        cam_menu.notify = lambda title, body: told.append((title, body))
        with mock.patch.object(self.cam, "export_dir", lambda: out_dir), mock.patch.object(self.cam, "reveal_file", shown.append):
            self.assertEqual(cam_menu.diag_from_menu(store, a_id), 0)
            self.assertEqual(told[-1][0], "诊断报告已导出")
            self.assertEqual(len(shown), 1)
            self.assertEqual(os.path.dirname(shown[0]), out_dir)
            self.assertTrue(os.path.basename(shown[0]).startswith("cam-诊断-A-"))
            text = open(shown[0], encoding="utf-8").read()
            self.assertIn("访问被拒绝（HTTP 403）", text)
            for secret in ("rt-A1", "at-A1"):
                self.assertNotIn(secret, text)
            self.assertEqual(cam_menu.diag_from_menu(store, "nobody"), 1)
            self.assertEqual(told[-1][0], "导出诊断没有完成")
            self.assertEqual(len(shown), 1)
            # Windows 托盘：同一项，点了走插件的 diag
            tray = self._tray()
            tray.cam_menu.notify = cam_menu.notify
            items = tray.menu(store, tray.Notes())["items"]
            runs = [c.get("run") for it in items for c in it.get("children", []) if c.get("text", "").startswith("导出诊断")]
            self.assertEqual(runs, [["menu", "diag", a_id]])
            notes = tray.Notes()
            self.assertEqual(tray.do(store, "menu", ["diag", a_id], notes), 0)
            self.assertEqual(len(shown), 2)
            self.assertEqual(tray.do(store, "menu", ["diag"], notes), 2)

    # ---- Windows 托盘小工具（extras/windows-tray）：菜单和 macOS 菜单栏小工具是同一份

    def _tray(self):
        self._menu_plugin()
        sys.path.insert(0, os.path.join(HERE, "..", "extras", "windows-tray"))
        import cam_tray
        return importlib.reload(cam_tray)

    def test_windows_tray_menu_matches_menubar(self):
        tray = self._tray()
        store = self.cam.Store()
        out = tray.menu(store, tray.Notes())
        self.assertEqual((out["badge"], out["level"]), ("!", "gray"))  # 还没有账号
        MockAnthropic.tokens = {"at-A1": {"u5": 10.0, "u7": 5.0, "email": "a@x.com", "plan": "max"},
                                "at-B1": {"u5": 75.0, "u7": 30.0, "email": "b@x.com", "plan": "max"}}
        a_id, b_id = self._two_accounts()  # 当前是 B
        self.assertEqual(self.run_cam("usage"), 0)
        out = tray.menu(store, tray.Notes())
        dumped = json.dumps(out, ensure_ascii=False)  # 原样交给 cam-tray.ps1
        # 图标：当前账号 5 小时额度的数字，70–89% 黄底；下面一块是 7 天的（30%，绿底）。提示里两个数都写
        self.assertEqual((out["badge"], out["level"]), ("75", "yellow"))
        self.assertEqual({k: out["icon"].get(k) for k in ("text", "level", "text2", "level2")},
                         {"text": "75", "level": "yellow", "text2": "30", "level2": "green"})
        self.assertIn("B", out["tip"])
        self.assertIn("5 小时已用 75% · 7 天已用 30%", out["tip"])
        # 数直接从账号库来，不从菜单标题的字里抠：“图标旁边写什么”只勾 7 天、或一项都不勾，图标照样是 5 小时 / 7 天
        for text in (["seven"], []):
            with self.cam.Store().lock():
                data = store.load()
                data.setdefault("prefs", {})["menu_text"] = text
                store.save(data)
            got = tray.menu(store, tray.Notes(), full=False)
            self.assertEqual((got["badge"], got["icon"]["text2"]), ("75", "30"), text)
        rows = [i for i in out["items"] if i.get("children")]
        a_row = next(r for r in rows if r["text"].startswith("A"))
        b_row = next(r for r in rows if r["text"].startswith("B"))
        self.assertTrue(b_row.get("checked"))
        self.assertFalse(a_row.get("checked"))
        self.assertEqual([i["text"] for i in out["items"] if i.get("checked")], [b_row["text"]])  # 只勾当前账号
        # 账号行：左边名字，右边对齐写额度（不再带一串方块进度条，菜单窄一半），名字下面画 5 小时的额度条（颜色按额度）；
        # 套餐放进子菜单第一行；额度高低看额度条，名字不整行上色
        self.assertEqual((a_row["text"], a_row["right"], a_row["bar"], a_row["barColor"]), ("A", "10% · 7天 5%", 10.0, "#1F8A4C"))
        self.assertEqual((b_row["right"], b_row["barColor"], b_row["barColorDark"]), ("75% · 7天 30%", "#B87A08", "#E0A93B"))
        self.assertNotIn("color", b_row)
        self.assertEqual(a_row["children"][0], {"text": "Max", "dim": True})
        self.assertNotIn("▰", dumped)
        self.assertNotIn("■", dumped)
        # 菜单不能太宽：超过 WIDTH 的说明拆成几行（续行缩进），能点的截短、全文放提示
        def walk(xs):
            for x in xs:
                yield x
                yield from walk(x.get("children") or [])
        widest = max(tray.width(x.get("text", "")) for x in walk(out["items"]))
        self.assertLessEqual(widest, tray.WIDTH + 2)
        self.assertEqual(tray.wrap("按最近一天的速度，7 天额度 11-20 07:44 左右用完（比重置早 4 天 3 小时）", 30),
                         ["按最近一天的速度，", "7 天额度 11-20 07:44 左右用完", "（比重置早 4 天 3 小时）"])
        self.assertEqual(tray.wrap("没续的话这个号可能已经降级为免费版。", 34), ["没续的话这个号可能已经降级为免费版。"])  # 不留一个孤零零的“。”
        long = tray.fit([{"text": "七天额度" * 12, "run": ["cam", "usage"]}, {"text": "说明，" * 15}])
        self.assertTrue(long[0]["text"].endswith("…") and long[0]["tip"] == "七天额度" * 12)
        self.assertGreater(len(long), 2)
        self.assertTrue(all(x["text"].startswith("　") for x in long[2:]))
        # 切换在子菜单里，交给菜单栏小工具自己的 switch（结果用通知告诉用户），切完刷新菜单
        self.assertIn({"text": "切换到这个账号", "run": ["menu", "switch", a_id], "refresh": True}, a_row["children"])
        # 按住 Option 才显示的邮箱行没带过来；分隔线不连着、不在末尾
        self.assertFalse(any(i.get("text", "").startswith("a@x.com") for i in out["items"]))
        seps = [n for n, i in enumerate(out["items"]) if i.get("sep")]
        self.assertTrue(seps and all(b - a > 1 for a, b in zip(seps, seps[1:])), seps)
        self.assertFalse(out["items"][-1].get("sep"))
        self.assertIsNone(out["mini"])  # 测试里 CAM_MENU_MINI=0：没有卡片页，左键退回弹菜单
        acts = {i["text"]: i["run"] for i in out["items"] if i.get("run")}
        self.assertEqual(acts["打开管理面板"], ["cam", "panel"])
        self.assertEqual(acts["刷新用量"], ["cam", "usage"])
        self.assertEqual(acts["全面体检"], ["menu", "checkup"])
        more = next(i for i in out["items"] if i.get("text") == "更多")  # 不常用的收在“更多”里
        self.assertTrue(any(c.get("text") == "在终端看完整体检结果" and c.get("run") == ["terminal", "doctor"] for c in more["children"]), more)
        self.assertTrue(any(c.get("text") == "一键清理环境…" and c.get("run") == ["terminal", "env", "fix"] for c in more["children"]), more)
        # 90% 以上红底，用满写“满”；后台定时刷新发现超过提醒阈值，通知交给托盘弹
        MockAnthropic.tokens["at-B1"]["u5"] = 100.0
        tray.cam_menu.REFRESH_MIN = 10
        out = tray.menu(store, tray.Notes())
        self.assertEqual((out["badge"], out["level"]), ("满", "red"))
        self.assertEqual((out["icon"]["text2"], out["icon"]["level2"]), ("30", "green"))  # 两块各按自己的额度上色
        self.assertTrue(out["notes"])
        self.assertEqual(tray.parse_params('bash="/a b/py" param1="x \\"y\\"" refresh=true'),
                         {"bash": "/a b/py", "param1": 'x "y"', "refresh": "true"})

    def test_windows_tray_actions(self):
        a_id, b_id = self._two_accounts()  # 当前是 B
        tray = self._tray()
        store = self.cam.Store()
        notes = tray.Notes()
        self.assertEqual(tray.do(store, "menu", ["switch", a_id], notes), 0)
        self.assertEqual(notes.items[-1]["title"], "已切换账号")
        self.assertEqual(self.data()["active"]["claude_code"], a_id)
        self.assertEqual(tray.do(store, "menu", ["switch"], notes), 2)
        self.assertEqual(tray.do(store, "nothing", [], notes), 2)
        # cam 命令出错：最后一行报错写进通知
        self.assertEqual(tray.do(store, "cam", ["open", "nobody"], notes), 1)
        self.assertEqual(notes.items[-1]["title"], "没有完成")
        self.assertIn("nobody", notes.items[-1]["body"])
        # 新开终端：cmd /k 后面整串再包一层引号，路径里有空格也不会被拆开
        with mock.patch.object(tray.subprocess, "Popen") as popen:
            self.assertEqual(tray.do(store, "terminal", ["doctor"], notes), 0)
        line = popen.call_args[0][0]
        self.assertTrue(line.startswith('cmd.exe /s /c "') and line.endswith(' doctor & echo. & pause"'), line)  # 跑完按任意键关窗口
        self.assertEqual(popen.call_args[1]["creationflags"], tray.CREATE_NEW_CONSOLE)
        # 命令行入口：输出一行 JSON
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            self.assertEqual(tray.main(["do", "menu", "switch", b_id]), 0)
        self.assertEqual(json.loads(buf.getvalue())["notes"][-1]["title"], "已切换账号")

    def test_windows_tray_icon_styles_and_animation(self):
        """托盘图标：没选过是数字方块（cam-tray.ps1 自己写字）；选了别的样式由 cam_tray.py 按托盘的实际像素画成 PNG，
        和 macOS 菜单栏同一套画法；工作中 / 等你确认时 8 帧两秒一圈。light 只给图标不带菜单；样式在“更多”里换。"""
        import struct as st_
        icons = os.path.join(self.tmp, "tray-icons")
        MockAnthropic.tokens = {"at-A1": {"u5": 10.0, "u7": 5.0, "email": "a@x.com", "plan": "max"},
                                "at-B1": {"u5": 42.0, "u7": 61.0, "email": "b@x.com", "plan": "max"}}
        a_id, b_id = self._two_accounts()  # 当前是 B
        self.assertEqual(self.run_cam("usage"), 0)
        tray = self._tray()
        store = self.cam.Store()

        def size(path):  # PNG 的宽高
            with open(path, "rb") as f:
                return st_.unpack(">II", f.read()[16:24])

        with mock.patch.dict(os.environ, {"CAM_TRAY_ICONS": icons, "CAM_TRAY_DARK": "1"}):
            out = tray.menu(store, tray.Notes(), 24)
            self.assertEqual(out["icon"], {"style": "badge", "kind": "", "ms": 250, "text": "42", "level": "green",
                                           "text2": "61", "level2": "green"})  # 上 5 小时、下 7 天
            with mock.patch.object(tray.cam_menu, "pct", lambda a, k: 42 if k == "five_hour" else None):  # 还不知道 7 天的：只写 5 小时
                self.assertEqual(tray.menu(store, tray.Notes(), 24, full=False)["icon"],
                                 {"style": "badge", "kind": "", "ms": 250, "text": "42", "level": "green"})
            self.assertFalse(out["watch"])  # 没有 claude 会话：不用 20 秒看一次
            self.assertIn("\n空闲", out["tip"])  # 第二行是红绿灯那句
            more = next(i for i in out["items"] if i.get("text") == "更多")
            styles = [c for c in more["children"] if c.get("run", [""])[0] == "icon" or c.get("checked")]
            self.assertEqual([c["text"].split("（")[0] for c in styles], ["数字方块", "信号格", "红绿灯", "圆环", "双环", "两根小条"])
            self.assertEqual(tray.tray_style({"prefs": {"menu_icon": "lampbadge"}}), "lamp")  # Mac 才有的红绿灯 + 数字方块：托盘上当红绿灯
            self.assertTrue(styles[0]["checked"])
            self.assertEqual(styles[2]["run"], ["icon", "lamp"])
            # 换成红绿灯：托盘上画成左边三颗小灯（整格 24×24 的 PNG）+ 右边的数字（5 小时用了 42%，cam-tray.ps1 写）；
            # 在回答时 8 帧，亮暗轮着
            notes = tray.Notes()
            self.assertEqual(tray.do(store, "icon", ["lamp"], notes), 0)
            self.assertEqual(tray.do(store, "icon", ["neon"], notes), 2)
            out = tray.menu(store, tray.Notes(), 24)
            icon = out["icon"]
            self.assertEqual((icon["style"], len(icon["frames"]), icon["text"], icon["text2"], icon["dark"]), ("lamp", 1, "42", "61", True))
            self.assertEqual(size(icon["frames"][0]), (24, 24))
            self.assertTrue(icon["frames"][0].startswith(icons))
            self.assertTrue(6 < icon["text_at"] < 9)  # 小灯占左边三分之一不到，数字在右边
            self.assertIn("红绿灯（三颗小灯 + 5 小时 / 7 天 %）", json.dumps(out["items"], ensure_ascii=False))
            with mock.patch.object(tray.cam_menu, "pct", lambda *a: 100):
                self.assertEqual(tray.menu(store, tray.Notes(), 24, full=False)["icon"]["text"], "满")
            with mock.patch.object(tray.cam_menu, "pct", lambda *a: None):  # 还没有额度的数：原来的大红绿灯（竖的，14×24），不写字
                icon = tray.menu(store, tray.Notes(), 24, full=False)["icon"]
            self.assertNotIn("text", icon)
            self.assertEqual(size(icon["frames"][0]), (14, 24))
            busy = ("busy", "1 个会话 · 正在回答", "pulse", 0)
            with mock.patch.object(tray.cam_menu, "status_light", lambda *a: busy):
                out = tray.menu(store, tray.Notes(), 24, full=False)
            self.assertNotIn("items", out)  # light：不带菜单
            self.assertTrue(out["watch"])
            frames = out["icon"]["frames"]
            self.assertEqual(len(frames), 8)
            with open(frames[0], "rb") as f0, open(frames[2], "rb") as f2, open(frames[4], "rb") as f4:
                lit, dim, lit2 = f0.read(), f2.read(), f4.read()
            self.assertNotEqual(lit, dim)  # 亮半秒、暗半秒
            self.assertEqual(lit, lit2)
            self.assertEqual(out["icon"]["text"], "42")  # 数字不闪：每帧都写
            # 三颗小灯：工作中只有中间那颗（橙）亮，等你确认时三颗都是彩色；按像素看灯心的颜色
            def dots(png):
                import zlib
                pos, raw = 8, b""
                while pos < len(png):
                    n, tag = st_.unpack(">I", png[pos:pos + 4])[0], png[pos + 4:pos + 8]
                    if tag == b"IDAT":
                        raw += png[pos + 8:pos + 8 + n]
                    pos += 12 + n
                rows, w = zlib.decompress(raw), 24
                dia, cx, _ = tray.lamp_layout(24)
                gap = (24 - 3 * dia) / 2
                return [tuple(rows[int(dia / 2 + i * (dia + gap)) * (1 + w * 4) + 1 + int(cx) * 4:][:4]) for i in range(3)]
            red, amber, green = dots(lit)
            self.assertEqual(amber[:3], tray.cam_menu.FILL["warn"][1])
            self.assertLess(red[3], 128)  # 没亮的是淡淡的点
            self.assertLess(green[3], 128)
            waiting = ("busy", "等你确认", "blink", 0)
            with mock.patch.object(tray.cam_menu, "status_light", lambda *a: waiting):
                out = tray.menu(store, tray.Notes(), 24, full=False)
            with open(out["icon"]["frames"][0], "rb") as f0:
                self.assertTrue(all(d[3] > 200 for d in dots(f0.read())))
            # 画额度的样式按 5 小时 / 7 天的数画；横的两根小条按宽 24 画
            self.cam.save_menubar_settings(store, {"icon": "twobar"})
            out = tray.menu(store, tray.Notes(), 24)
            self.assertEqual(size(out["icon"]["frames"][0]), (24, 15))
            self.assertIn("-42-61-d-24.png", out["icon"]["frames"][0])
            # 命令行：light 输出一行 JSON
            buf = io.StringIO()
            with mock.patch.object(sys, "stdout", buf):
                self.assertEqual(tray.main(["light", "20"]), 0)
            got = json.loads(buf.getvalue())
            self.assertEqual((got["icon"]["style"], "items" in got), ("twobar", False))
        # 菜单栏插件那边不认数字方块：退回信号格
        with mock.patch.dict(os.environ, {"CAM_SWIFTBAR_DIR": os.path.join(self.tmp, "sb")}):
            self.cam.save_menubar_settings(store, {"icon": "badge"})
            self.assertEqual(self.cam.menubar_settings(store)["icon"], "bars")
        # Windows 的设置页：没有菜单栏小工具，只有托盘；没选过时是数字方块
        with mock.patch.dict(os.environ, {"CAM_TRAY_TEST": "1", "CAM_SWIFTBAR_DIR": ""}), mock.patch.object(self.cam, "IS_MAC", False):
            s = self.cam.menubar_settings(store)
            self.assertEqual((s["available"], s["tray"], s["icon"]), (False, True, "badge"))
            self.cam.save_menubar_settings(store, {"icon": "lampbadge"})
            self.assertEqual(self.cam.menubar_settings(store)["icon"], "lamp")
            self.cam.save_menubar_settings(store, {"icon": "badge"})
            with self.cam.Store().lock():
                data = store.load()
                data["prefs"].pop("menu_icon")
                store.save(data)
            self.assertEqual(self.cam.menubar_settings(store)["icon"], "badge")

    def test_windows_tray_menu_can_restart_itself(self):
        """托盘右键菜单最下面有“重启托盘小工具”和“退出托盘小工具”。重启：先放开“只许一个在运行”的锁、起一个新的，再退出自己；
        文件更新后自己重启走的是同一条路。退出、重启、换菜单都等菜单收起以后再做；漏接的异常变成通知，不弹对话框。
        文件存成带 BOM 的 UTF-8（Windows PowerShell 5.1 读不带 BOM 的会把中文读乱）。"""
        with open(os.path.join(HERE, "..", "extras", "windows-tray", "cam-tray.ps1"), "rb") as f:
            raw = f.read()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        text = raw.decode("utf-8-sig")
        self.assertLess(text.index('ToolStripMenuItem("重启托盘小工具")'), text.index('ToolStripMenuItem("退出托盘小工具")'))
        # 点了菜单项不当场退出 / 重启，菜单的 Closed 里也不当场换菜单：WinForms 接着还要收起子菜单，那时已经释放了就弹
        # “无法访问已释放的对象（ToolStripDropDownMenu）”的错误框（用户在 Windows 上遇到过）。都交给菜单收起以后的单次定时器
        self.assertIn('$again.Add_Click({ Invoke-AfterMenu "restart" })', text)
        self.assertIn('$quit.Add_Click({ Invoke-AfterMenu "quit" })', text)
        closed = text[text.index("$script:menu.Add_Closed("):]
        closed = closed[:closed.index("\n")]
        self.assertIn("Invoke-AfterMenu", closed)
        self.assertNotIn("Set-Menu", closed)
        after = text[text.index("$script:afterMenu.Add_Tick("):text.index("function Invoke-AfterMenu")]
        for call in ("Stop-Tray", "Restart-Tray", "Set-Menu $items", "if ($script:menu.Visible) { return }"):
            self.assertIn(call, after)
        # 兜底：漏接的异常不弹 WinForms 的“未处理的异常”对话框，记成通知；要在建菜单之前设
        self.assertLess(text.index("SetUnhandledExceptionMode"), text.index("New-Object System.Windows.Forms.ContextMenuStrip"))
        self.assertIn("add_ThreadException(", text)
        restart = text[text.index("function Restart-Tray {"):text.index("function Restart-IfUpdated {")]
        self.assertLess(restart.index("$Mutex.ReleaseMutex()"), restart.index("Start-Process"))
        self.assertLess(restart.index("Start-Process"), restart.index("Stop-Tray"))
        updated = text[text.index("function Restart-IfUpdated {"):]
        updated = updated[:updated.index("\n}\n")]
        self.assertIn("Restart-Tray", updated)
        self.assertNotIn("Start-Process", updated)
        self.assertLess(updated.index("$script:menu.Visible"), updated.index("Restart-Tray"))  # 菜单开着时不自己重启
        # 左键开 / 关卡片小窗：按标题“含”卡片名找（应用模式窗口的标题可能多带一截，还在加载时是网址），不按“等于”找，
        # 不然找不到就一点一个（用户在 Windows 上遇到过）；刚点开、窗口还没出来时再点不再开一个；最小化了就恢复出来
        toggle = text[text.index("function Toggle-Card {"):text.index("function Update-Icon(")]
        self.assertIn('FindWindows($CardTitle, "/mini?t=")', toggle)
        self.assertNotIn("FindWindow($null", toggle)
        self.assertIn("$script:cardAt", toggle)
        self.assertIn("IsIconic", toggle)
        self.assertIn("public static IntPtr[] FindWindows(string part, string part2)", text)

    @unittest.skipUnless(os.name == "nt", "只在 Windows 上用 PowerShell 真跑")
    def test_windows_tray_powershell_draws_icons(self):
        """PowerShell 脚本的语法（install.ps1、cam-tray.ps1），再把 cam-tray.ps1 里画图标的几个函数取出来真跑一遍：
        数字方块（写字、半透明的暗拍）、cam_tray.py 画的 PNG 摆到正中、按动画种类排帧、换图标时释放旧的；
        右键菜单：编译菜单的画法（C# 5），用真的菜单内容浅色 / 深色各画一遍（主菜单和账号的子菜单），不能太宽。"""
        MockAnthropic.tokens = {"at-A1": {"u5": 10.0, "u7": 5.0, "email": "a@x.com", "plan": "max"},
                                "at-B1": {"u5": 75.0, "u7": 30.0, "email": "b@x.com", "plan": "max"}}
        self._two_accounts()
        self.assertEqual(self.run_cam("usage"), 0)
        tray = self._tray()
        cam_menu = tray.cam_menu
        items = os.path.join(self.tmp, "items.json")
        with open(items, "w", encoding="utf-8") as f:
            json.dump(tray.menu(self.cam.Store(), tray.Notes(), 24)["items"], f, ensure_ascii=False)
        png = os.path.join(self.tmp, "lamp.png")
        with open(png, "wb") as f:
            f.write(cam_menu.status_icon(1, "busy", "pulse", 0, "lamp", k=1.2))
        q = lambda p: "'" + os.path.abspath(p).replace("'", "''") + "'"  # noqa: E731
        tray_ps1 = os.path.join(HERE, "..", "extras", "windows-tray", "cam-tray.ps1")
        with open(tray_ps1, encoding="utf-8-sig") as f:
            src = f.read()
        native = src[src.index("-MemberDefinition @'\n") + len("-MemberDefinition @'\n"):src.index("\n'@", src.index("-MemberDefinition @'"))]
        native_file = os.path.join(self.tmp, "native.cs")
        with open(native_file, "w", encoding="utf-8") as f:
            f.write(native)
        script = f"""
$ErrorActionPreference = 'Stop'
foreach ($p in @({q(os.path.join(HERE, "..", "install.ps1"))}, {q(tray_ps1)})) {{
  $errs = $null
  [void][System.Management.Automation.Language.Parser]::ParseFile($p, [ref]$null, [ref]$errs)
  if ($errs) {{ $errs | ForEach-Object {{ "$p : $_" }}; exit 3 }}
}}
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -Namespace CamTray -Name Native -MemberDefinition (Get-Content -Raw -Encoding UTF8 -LiteralPath {q(native_file)})
# 找卡片小窗：标题含卡片名就算（应用模式窗口的标题可能多带一截），看不见的不算；找不到是空的
$form = New-Object System.Windows.Forms.Form
$form.Text = 'Claude ' + [string][char]0x8D26 + [char]0x53F7 + [char]0x5361 + [char]0x7247 + ' - Microsoft Edge'
$form.ShowInTaskbar = $false
$form.Show()
$hits = @([CamTray.Native]::FindWindows('Claude ' + [string][char]0x8D26 + [char]0x53F7 + [char]0x5361 + [char]0x7247, '/mini?t='))
$none = @([CamTray.Native]::FindWindows('no-such-window-' + [guid]::NewGuid(), ''))
$form.Close()
"find card $($hits.Count) none $($none.Count)"
if ($hits.Count -lt 1 -or $none.Count -ne 0) {{ 'find card window'; exit 12 }}
$ast = [System.Management.Automation.Language.Parser]::ParseFile({q(tray_ps1)}, [ref]$null, [ref]$null)
$names = @('New-Frame', 'Get-LevelColor', 'New-RoundRect', 'Write-IconText', 'New-BadgeFrame', 'Add-TrayText', 'New-PngFrame', 'Remove-Frames', 'Set-TrayIcon', 'Add-MenuLook', 'Set-MenuLook', 'Get-MenuColor', 'Add-MenuItems', 'Write-BgLog', 'Add-Note')
foreach ($f in $ast.FindAll({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }}, $true)) {{
  if ($names -contains $f.Name) {{ . ([scriptblock]::Create($f.Extent.Text)) }}
}}
# 托盘自己出的错：除了气泡，还记进 cam 的后台日志（和 cam.py 的 bg_log 同一个文件、同样的格式）；别的通知不记
$script:notes = New-Object System.Collections.Queue
$env:CAM_HOME = {q(self.cam.Store().root)}
Add-Note '托盘小工具出错了' ('第一行' + "`n" + 'http://127.0.0.1:8787/mini?t=SECRET9')
Add-Note '额度提醒' '不是出错，不记'
if ($script:notes.Count -ne 2) {{ 'notes'; exit 13 }}
$IconPx = 24
$script:notify = New-Object System.Windows.Forms.NotifyIcon
$script:anim = New-Object System.Windows.Forms.Timer
$script:ownFrames = @()
$script:frames = @()
Set-TrayIcon @{{ style = 'badge'; kind = 'pulse'; ms = 250; text = '42'; level = 'green' }}
if ($script:frames.Count -ne 8 -or $script:ownFrames.Count -ne 2) {{ 'badge pulse frames'; exit 4 }}
Set-TrayIcon @{{ style = 'badge'; kind = 'blink'; ms = 250; text = ([string][char]0x6EE1); level = 'red' }}
# 两块：上 5 小时、下 7 天，各按自己的额度上色；16 和 24 像素都画一遍，上面那块的颜色是 5 小时的、下面是 7 天的
foreach ($px in @(16, 24)) {{
  $IconPx = $px
  $f = New-BadgeFrame 'yellow' '75' 1.0 1.0 '30' 'green'
  $b = $f.icon.ToBitmap()
  $top = $b.GetPixel([int]($px / 2), 0); $bottom = $b.GetPixel([int]($px / 2), $px - 1)
  "two-block $px top=$top bottom=$bottom"
  if ($b.Width -ne $px -or $top.R -lt 150 -or $top.G -lt 100 -or $bottom.G -lt 120 -or $bottom.R -gt 60) {{ 'two-block colors'; exit 9 }}
  $b.Dispose(); Remove-Frames @($f)
}}
$IconPx = 24
Set-TrayIcon @{{ style = 'badge'; kind = 'pulse'; ms = 250; text = '75'; level = 'yellow'; text2 = '30'; level2 = 'green' }}
if ($script:frames.Count -ne 8 -or $script:ownFrames.Count -ne 2) {{ 'two-block pulse frames'; exit 10 }}
Set-TrayIcon ('{{"style":"lamp","kind":"pulse","ms":250,"frames":[' + (@(1..8 | ForEach-Object {{ ({q(png)} | ConvertTo-Json) }}) -join ',') + ']}}' | ConvertFrom-Json)
if ($script:frames.Count -ne 8 -or $script:ownFrames.Count -ne 1 -or $script:notify.Icon.Width -ne 24) {{ 'png frames'; exit 5 }}
# 红绿灯 + 两行数字（cam-tray.ps1 写字）
Set-TrayIcon ('{{"style":"lamp","kind":"","ms":250,"text":"42","text2":"61","text_at":8,"dark":true,"frames":[' + ({q(png)} | ConvertTo-Json) + ']}}' | ConvertFrom-Json)
if ($script:frames.Count -ne 1) {{ 'lamp text frames'; exit 11 }}
Set-TrayIcon @{{ style = 'badge'; kind = ''; ms = 250; text = 'C'; level = 'gray' }}
if ($script:frames.Count -ne 1 -or $script:anim.Enabled) {{ 'still'; exit 6 }}
Remove-Frames $script:ownFrames
Add-MenuLook
$script:menuFont = New-Object System.Drawing.Font('Microsoft YaHei UI', 9)
$data = (Get-Content -Raw -Encoding UTF8 -LiteralPath {q(items)}) | ConvertFrom-Json
foreach ($dark in @($false, $true)) {{
  $script:darkMenu = $dark
  $script:renderer = New-Object CamTray.MenuRenderer($dark)
  $menu = New-Object System.Windows.Forms.ContextMenuStrip
  Set-MenuLook $menu
  [CamTray.Look]::Round($menu)
  Add-MenuItems $menu.Items $data
  $bars = @($menu.Items | Where-Object {{ $_ -is [CamTray.BarItem] }})
  if ($bars.Count -ne 2 -or -not $bars[0].ShortcutKeyDisplayString) {{ 'bar items'; exit 7 }}
  foreach ($dd in @($menu, $bars[0].DropDown)) {{
    $sz = $dd.GetPreferredSize([System.Drawing.Size]::Empty)
    "size $($sz.Width)x$($sz.Height)"
    if ($sz.Width -gt 520) {{ 'too wide'; exit 8 }}
    $dd.Size = $sz
    $bmp = New-Object System.Drawing.Bitmap($sz.Width, $sz.Height)
    $dd.DrawToBitmap($bmp, (New-Object System.Drawing.Rectangle(0, 0, $sz.Width, $sz.Height)))
    $bmp.Dispose()
  }}
  $menu.Dispose()
}}
'ok'
"""
        check = os.path.join(self.tmp, "check.ps1")
        with open(check, "w", encoding="utf-8-sig") as f:  # Windows PowerShell 5.1 认带 BOM 的 UTF-8
            f.write(script)
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", check],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual((r.returncode, r.stdout.strip().splitlines()[-1:] if r.stdout.strip() else []), (0, ["ok"]),
                         r.stdout + r.stderr)
        logged = [(w, m) for _, w, m in self.cam.bg_log_recent(self.cam.Store())]
        self.assertEqual(logged, [("托盘小工具", "托盘小工具出错了：第一行 | http://127.0.0.1:8787/mini?t=…")])

    def test_icon_scale_for_windows_tray(self):
        """同一个图标按 k（一点画几个像素）画：菜单栏 2 倍，Windows 托盘按实际像素。"""
        import struct as st_
        cam_menu = self._menu_plugin()
        wh = lambda png: st_.unpack(">II", png[16:24])  # noqa: E731
        self.assertEqual(wh(cam_menu.status_icon(1, "ok", "", 0, "lamp")), (24, 40))
        self.assertEqual(wh(cam_menu.status_icon(1, "ok", "", 0, "lamp", k=0.8)), (10, 16))
        self.assertEqual(wh(cam_menu.status_icon(1, "ok", "", 0, "ring", 50, None, k=1.5)), (24, 24))
        self.assertEqual(wh(cam_menu.status_icon(1, "ok", "", 0, "bars", k=1)), (16, 16))

    def test_background_round_notifies_like_menubar(self):
        a_id, b_id = self._two_accounts()  # 当前是 B
        store = self.cam.Store()
        told, st = [], {}

        def tell(title, body):
            told.append(title)

        # 新登录的账号、额度超过阈值
        MockAnthropic.tokens = {"at-C1": {"u5": 95.0, "u7": 1.0, "email": "c@x.com", "plan": "max"}}
        self.login("at-C1", "rt-C1", "uuid-C", "c@x.com")
        self.cam.background_round(store, st, 10, tell)
        self.assertEqual(told, ["发现新账号", "c@x.com 的 5 小时额度已用 95%"])
        # 同一个额度窗口不重复提醒；等待中的切换完成了要说一声
        told.clear()
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        self.cam.api_switch(store, a_id, "wait")
        self.cam.running_claude_processes = lambda: []
        st["last_refresh"] = 0
        self.cam.background_round(store, st, 10, tell)
        self.assertEqual(told, ["已切换账号"])
        # 等待中的切换切不过去（目标账号的登录作废了）：登记作废，告诉用户
        told.clear()
        sec = store.load_secret(b_id)
        sec["claudeAiOauth"]["expiresAt"] = self._expired_ms()
        store.save_secret(b_id, sec)
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        self.cam.api_switch(store, b_id, "wait")
        self.cam.running_claude_processes = lambda: []
        self.cam.background_round(store, st, 10, tell)
        self.assertEqual(told, ["等待中的切换没有完成"])
        self.assertIn("已失效", st["last_error"])
        self.assertNotIn("pending_switch", self.data())
        # macOS：标题和正文作为参数交给 osascript，不拼进脚本
        calls = []
        with mock.patch.object(self.cam, "IS_MAC", True), mock.patch.dict(os.environ, {"CAM_NO_NOTIFY": ""}), \
                mock.patch.object(self.cam.subprocess, "run", lambda cmd, **kw: calls.append(cmd)):
            self.cam.notify('带"引号的标题', "正文")
        self.assertEqual((calls[0][0], calls[0][-2:]), ("osascript", ['带"引号的标题', "正文"]))

    @unittest.skipUnless(sys.platform.startswith("linux"), "用假的 notify-send 验证，只在 Linux 上跑")
    def test_serve_sends_system_notifications(self):
        self._two_accounts()
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        sent = os.path.join(self.tmp, "notify.txt")
        with open(os.path.join(bindir, "notify-send"), "w") as f:
            f.write(f"#!/bin/sh\nprintf '%s|%s\\n' \"$1\" \"$2\" >> {sent}\n")
        os.chmod(os.path.join(bindir, "notify-send"), 0o755)
        # cam serve 拿着后台锁时菜单栏插件不再跑后台任务，通知要由 serve 自己弹出来
        MockAnthropic.tokens = {"at-C1": {"u5": 1.0, "u7": 1.0, "email": "c@x.com", "plan": "max"}}
        self.login("at-C1", "rt-C1", "uuid-C", "c@x.com")
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ.get("PATH", ""), PYTHONUNBUFFERED="1")
        env.pop("CAM_NO_NOTIFY", None)
        log = open(os.path.join(self.tmp, "serve.log"), "w")
        p = subprocess.Popen([sys.executable, os.path.join(HERE, "cam.py"), "serve", "--port", "0", "--refresh-every", "0"],
                             env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and not os.path.exists(sent):
                time.sleep(0.1)
        finally:
            p.terminate()
            p.wait(10)
            log.close()
        with open(os.path.join(self.tmp, "serve.log")) as f:
            out = f.read()
        self.assertTrue(os.path.exists(sent), out)
        with open(sent) as f:
            self.assertEqual(f.read().splitlines(), ["发现新账号|已自动保存：c@x.com"])
        self.assertIn("[通知] 发现新账号：已自动保存：c@x.com", out)

    # ---- 账号识别：凭据和 oauthAccount 对不上时不能把 token 存错账号

    def _switched_to_b(self):
        a_id, b_id = self._two_accounts()
        self.run_cam("switch", "A")
        self.run_cam("switch", "B")
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B1")
        return a_id, b_id

    def test_old_session_writes_back_unchanged_token(self):
        a_id, b_id = self._switched_to_b()
        # 切换前开着的 claude 会话把 A 的凭据原样写回了；~/.claude.json 仍然写着 B
        self.write_creds("at-A1", "rt-A1")
        self.run_cam("ls")
        store, d = self.cam.Store(), self.data()
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B1")
        self.assertEqual(store.load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A1")
        self.assertEqual(store.load_secret(a_id)["oauthAccount"]["emailAddress"], "a@x.com")
        self.assertEqual(d["active"]["claude_code"], a_id)  # 实际生效的是 A
        self.assertIn("“A”", d["live_mismatch"]["message"])
        self.assertIn("b@x.com", d["live_mismatch"]["message"])
        b = [a for a in d["accounts"] if a["id"] == b_id][0]
        self.assertEqual(b["email"], "b@x.com")
        # 重新切到 B 后恢复一致，提醒消失
        self.run_cam("switch", "B")
        self.assertNotIn("live_mismatch", self.data())
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B1")

    def test_old_session_writes_back_refreshed_token(self):
        a_id, b_id = self._switched_to_b()
        # 旧会话刷新了 A 的 token 后写回：指纹对不上，靠 profile 接口认出是 A
        MockAnthropic.tokens = {"at-A2": {"u5": 1.0, "u7": 1.0, "email": "a@x.com", "plan": "max"}}
        self.write_creds("at-A2", "rt-A2")
        self.run_cam("ls")
        store, d = self.cam.Store(), self.data()
        self.assertEqual(store.load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A2")
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B1")
        self.assertEqual(d["active"]["claude_code"], a_id)
        self.assertIn("live_mismatch", d)

    @staticmethod
    def _expired_ms():
        return int((time.time() - 60) * 1000)

    def test_unverifiable_login_is_parked_not_filed(self):
        a_id, b_id = self._switched_to_b()
        # 旧会话刷新了 A 的 token 后写回，等到 cam 运行时 access token 已过期：核对不了，不能信 ~/.claude.json 里的 B
        self.write_creds("at-A2", "rt-A2", expires_ms=self._expired_ms())
        MockAnthropic.calls = []
        self.run_cam("ls")
        self.assertFalse([c for c in MockAnthropic.calls if c[1] == "/api/oauth/profile"])  # 过期了不用白问
        store, d = self.cam.Store(), self.data()
        self.assertEqual(store.load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A1")
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B1")  # 没被 A 的 token 覆盖
        pend = store.load_secret(self.cam.PENDING_ID)
        self.assertEqual(pend["claudeAiOauth"]["refreshToken"], "rt-A2")
        self.assertEqual(pend["candidate"], b_id)
        self.assertEqual(d["active"]["claude_code"], b_id)  # 显示上先按 ~/.claude.json 猜
        self.assertIn("无法确认", self.cam.public_state(store, d)["warning"])
        with self.assertRaises(self.cam.CamError):
            self.cam.import_current(store, label="X")  # 认不出是谁的，不能导入
        # 旧会话又续了一次 access token（refresh token 没换）：现在能核对，归到 A 名下，B 不动，暂存清掉
        MockAnthropic.tokens = {"at-A3": {"u5": 1.0, "u7": 1.0, "email": "a@x.com", "plan": "max"}}
        self.write_creds("at-A3", "rt-A2")
        self.run_cam("ls")
        store, d = self.cam.Store(), self.data()
        self.assertEqual(store.load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A2")
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B1")
        self.assertEqual(store.load_secret(self.cam.PENDING_ID), {})
        self.assertEqual(d["active"]["claude_code"], a_id)
        self.assertIn("live_mismatch", d)
        self.assertNotIn("live_unverified", d)

    def test_offline_login_is_parked_until_online(self):
        a_id, b_id = self._switched_to_b()
        # B 自己换了 token（正常轮换），但这会儿没网
        self.write_creds("at-B2", "rt-B2")
        base = self.cam.API_BASE
        self.cam.API_BASE = "http://127.0.0.1:1"
        try:
            self.run_cam("ls")
        finally:
            self.cam.API_BASE = base
        store = self.cam.Store()
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B1")
        self.assertEqual(store.load_secret(self.cam.PENDING_ID)["candidate"], b_id)
        self.assertIn("live_unverified", self.data())
        # 网络恢复后自动归档到 B，提醒消失
        MockAnthropic.tokens = {"at-B2": {"u5": 1.0, "u7": 1.0, "email": "b@x.com", "plan": "max"}}
        self.run_cam("ls")
        store, d = self.cam.Store(), self.data()
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B2")
        self.assertEqual(store.load_secret(self.cam.PENDING_ID), {})
        self.assertNotIn("live_unverified", d)
        self.assertNotIn("live_mismatch", d)

    def test_switch_adopts_parked_login_after_refresh(self):
        a_id, b_id = self._switched_to_b()
        # B 换过 token，但 cam 运行时 access token 已过期：先暂存；随后切走，B 换过的 token 只剩暂存这一份
        self.write_creds("at-B2", "rt-B2", expires_ms=self._expired_ms())
        MockAnthropic.tokens = {"at-A1": {"u5": 1.0, "u7": 1.0, "email": "a@x.com", "plan": "max"}}  # A 保存的登录是好的
        self.run_cam("switch", "A")
        store = self.cam.Store()
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B1")
        self.assertEqual(self.live()[0]["refreshToken"], "rt-A1")
        # 切回 B：用暂存的 refresh token 换新并核对，确认是 B 的才存进 B，切换就用上最新的
        MockAnthropic.refresh_map = {"rt-B2": ("at-B3", "rt-B3")}
        MockAnthropic.tokens = {"at-B3": {"u5": 1.0, "u7": 1.0, "email": "b@x.com", "plan": "max"}}
        self.run_cam("switch", "B")
        store, d = self.cam.Store(), self.data()
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B3")
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B3")
        self.assertEqual(store.load_secret(self.cam.PENDING_ID), {})
        self.assertNotIn("live_unverified", d)

    def test_switch_files_parked_login_under_its_real_owner(self):
        a_id, b_id = self._switched_to_b()
        # 暂存的其实是旧会话写回的 A 的 token，但 ~/.claude.json 说是 B
        self.write_creds("at-A2", "rt-A2", expires_ms=self._expired_ms())
        # A 保存的那份 access token 服务端还认（认不认由服务端定；不认的情况见 test_parked_login_guessed_for_another_account）
        MockAnthropic.tokens = {"at-A1": {"u5": 1.0, "u7": 1.0, "email": "a@x.com", "plan": "max"}}
        self.run_cam("switch", "A")
        MockAnthropic.refresh_map = {"rt-A2": ("at-A3", "rt-A3")}
        MockAnthropic.tokens = {"at-A3": {"u5": 1.0, "u7": 1.0, "email": "a@x.com", "plan": "max"}}
        self.run_cam("switch", "B")
        store = self.cam.Store()
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B1")  # B 用的是自己保存的
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B1")
        self.assertEqual(store.load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A3")  # 换新后归到 A
        self.assertEqual(store.load_secret(self.cam.PENDING_ID), {})

    # ---- 暂存着更新的登录时，不在用的号不能被报成“登录已失效”；切换前先核对

    A_OK = {"u5": 1.0, "u7": 1.0, "email": "a@x.com", "plan": "max"}
    B_OK = {"u5": 7.0, "u7": 8.0, "email": "b@x.com", "plan": "max"}

    def _acc(self, acc_id):
        return next(a for a in self.data()["accounts"] if a["id"] == acc_id)

    def _token_calls(self):
        return [c[2] for c in MockAnthropic.calls if c[:2] == ("POST", "/v1/oauth/token")]  # 服务检测会 GET 一下看连不连得上，不算

    def _parked_b_then_on_a(self, released_secs_ago=None):
        """B 换过 token（rt-B2），cam 运行时核对不了，暂存着；随后切到 A。B 名下保存的还是被顶掉的 rt-B1。
        服务端只认 rt-B2（换出 at-B3 / rt-B3）和 A 的 at-A1。"""
        a_id, b_id = self._switched_to_b()
        self.write_creds("at-B2", "rt-B2", expires_ms=self._expired_ms())
        MockAnthropic.tokens = {"at-A1": self.A_OK}
        self.run_cam("switch", "A")
        self.assertEqual(self.live()[0]["refreshToken"], "rt-A1")
        store = self.cam.Store()
        pend = store.load_secret(self.cam.PENDING_ID)
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B1")
        self.assertEqual((pend["candidate"], pend["claudeAiOauth"]["refreshToken"]), (b_id, "rt-B2"))
        self.assertTrue(pend.get("released_at"))  # 切走时记下：它从这时起不是当前登录
        if released_secs_ago:
            ago = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=released_secs_ago)
            pend["released_at"] = ago.isoformat(timespec="seconds")
            store.save_secret(self.cam.PENDING_ID, pend)
        MockAnthropic.refresh_map = {"rt-B2": ("at-B3", "rt-B3")}
        MockAnthropic.tokens = {"at-A1": self.A_OK, "at-B3": self.B_OK}
        MockAnthropic.calls = []
        return a_id, b_id

    def _one_session(self, etime):
        """当作有一个 claude 会话在跑（pid 4321，已经运行了 etime）；看不出它用的哪个登录（macOS / Windows 就是这样）。"""
        self.cam.running_claude_processes = lambda: [(4321, "claude")]
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(self.cam, "claude_sessions", return_value=None))
        stack.enter_context(mock.patch.object(self.cam, "_ps_etimes", return_value={4321: etime}))
        return stack

    def test_refresh_uses_parked_login_not_the_superseded_one(self):
        # 保存的 access token 本地看还没过期（服务端已经不认）
        a_id, b_id = self._parked_b_then_on_a()
        self.cam.refresh_usage(self.cam.Store())
        store, b = self.cam.Store(), self._acc(b_id)
        self.assertIsNone(b["usage"]["error"])
        self.assertEqual(b["usage"]["five_hour"]["utilization"], 7.0)
        self.assertEqual(self.cam.account_health(b, True, None)["level"], "ok")
        self.assertFalse(b.get("incidents"))
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B3")
        self.assertEqual(store.load_secret(self.cam.PENDING_ID), {})
        self.assertEqual(self._token_calls(), ["rt-B2"])  # 被顶掉的 rt-B1 一次都没拿去续
        self.assertEqual(self.live()[0]["refreshToken"], "rt-A1")  # 当前登录没动
        self.assertNotIn("live_unverified", self.data())

    def test_refresh_uses_parked_login_when_saved_one_expired(self):
        # 保存的 access token 也过期了（隔了几个小时再打开面板）：cam doctor 同样不报失效
        a_id, b_id = self._parked_b_then_on_a()
        store = self.cam.Store()
        sec = store.load_secret(b_id)
        sec["claudeAiOauth"]["expiresAt"] = self._expired_ms()
        store.save_secret(b_id, sec)
        b = self._group(self._section(self._checkup(), "accounts"), "B")
        self.assertFalse([i for i in b if i["level"] in ("bad", "warn")], b)
        self.assertEqual(b[-1]["text"], "账号状态：正常")
        self.assertEqual(self.cam.Store().load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B3")
        self.assertEqual(self._token_calls(), ["rt-B2"])

    def test_parked_login_held_by_session_is_not_login_invalid(self):
        a_id, b_id = self._parked_b_then_on_a(released_secs_ago=3600)
        # 这个会话在 B 让位之前就开着（跑了两小时），可能还拿着 rt-B2：两个 refresh token 都不去换，也不说登录失效
        with self._one_session("02:00:00"):
            self.cam.refresh_usage(self.cam.Store())
            b = self._acc(b_id)
            err = b["usage"]["error"]
            self.assertIn(self.cam.PENDING_HELD, err)
            self.assertIn("先不用重新登录", err)
            self.assertNotIn("登录已失效", err)
            h = self.cam.account_health(b, True, None)
            self.assertEqual((h["level"], h["label"], [i["kind"] for i in h["issues"]]), ("info", "正常", ["pending_login"]))
            self.assertFalse(b.get("incidents"))
            self.assertEqual(self._token_calls(), [])
            self.assertEqual(self.cam.Store().load_secret(self.cam.PENDING_ID)["claudeAiOauth"]["refreshToken"], "rt-B2")
            # cam doctor：一条说明，不是“要处理”
            items = self._group(self._section(self._checkup(), "accounts"), "B")
            self.assertFalse([i for i in items if i["level"] in ("bad", "warn")], items)
            self.assertTrue([i for i in items if self.cam.PENDING_HELD in i["text"] and "不用重新登录" in i["advice"]], items)
            self.assertEqual(self._token_calls(), [])
        # 进程没查出来（ps 出错、超时）：当作可能有，同样不换
        self.cam.running_claude_processes = lambda: self.cam.ProcsUnknown()
        self.cam.refresh_usage(self.cam.Store())
        self.assertIn(self.cam.PENDING_HELD, self._acc(b_id)["usage"]["error"])
        self.assertEqual(self._token_calls(), [])
        # 会话是 B 让位之后才开的（只跑了十分钟，读到的是 A 的登录）：不算，照常核对并用上
        with self._one_session("10:00"):
            self.cam.refresh_usage(self.cam.Store())
        self.assertIsNone(self._acc(b_id)["usage"]["error"])
        self.assertEqual(self.cam.Store().load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B3")
        self.assertEqual(self._token_calls(), ["rt-B2"])

    def test_pending_holders_skips_sessions_with_their_own_login(self):
        cam = self.cam
        self.assertEqual([cam._etime_secs(t) for t in ("00:05", "10:00", "02:00:00", "1-00:00:01", "x", "1:2:3:4")],
                         [5, 600, 7200, 86401, None, None])
        ago = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).isoformat(timespec="seconds")
        self.assertEqual(cam.pending_holders({"released_at": ago}), 0)
        cam.running_claude_processes = lambda: [(1, "claude"), (2, "claude"), (3, "claude"), (4, "claude")]
        sessions = [{"pid": 1, "secs": 7200, "login": "machine"}, {"pid": 2, "secs": 7200, "login": "own_token"},
                    {"pid": 3, "secs": 60, "login": "machine"}, {"pid": 4, "secs": 7200, "login": "unknown"}]
        with mock.patch.object(cam, "claude_sessions", return_value=sessions):
            self.assertEqual(cam.pending_holders({"released_at": ago}), 2)  # 自带 token 的、让位之后才开的不算
            self.assertEqual(cam.pending_holders({}), 4)  # 还是当前登录（没让位过）：都算
        cam.running_claude_processes = lambda: cam.ProcsUnknown()
        self.assertIsNone(cam.pending_holders({"released_at": ago}))

    def test_switch_checks_parked_login_first(self):
        a_id, b_id = self._parked_b_then_on_a()
        store = self.cam.Store()
        with self._one_session("02:00:00"):
            # 自动的切换（规则、等待中的切换）不替它换 token：不切，当前登录不动，也不让人去重新登录
            with self.assertRaises(self.cam.CamError) as cm:
                self.cam.switch_code_account(store, b_id)
            msg = str(cm.exception)
            self.assertTrue(msg.startswith("没有切换：“B”更新的一份登录还暂存着没核对"), msg)
            self.assertIn("现在就切", msg)
            self.assertIn("先不用重新登录", msg)
            self.assertEqual(self.live()[0]["refreshToken"], "rt-A1")
            self.assertEqual(self.data()["active"]["claude_code"], a_id)
            self.assertEqual(self._token_calls(), [])
            # 用户说现在就切（面板的“现在就切”、cam switch -y）：核对暂存的那份并用上
            r = self.cam.api_switch(store, b_id, "now")
            self.assertTrue(r["ok"] and r["changed"], r)
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B3")
        self.assertEqual(self.cam.Store().load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B3")
        self.assertEqual(self.cam.Store().load_secret(self.cam.PENDING_ID), {})
        self.assertEqual(self._token_calls(), ["rt-B2"])

    def test_switch_network_error_while_checking_parked_login(self):
        a_id, b_id = self._parked_b_then_on_a()
        with mock.patch.object(self.cam, "TOKEN_URLS", ["http://127.0.0.1:1/v1/oauth/token"]):
            with self.assertRaises(self.cam.CamError) as cm:
                self.cam.switch_code_account(self.cam.Store(), b_id, force=True)
        msg = str(cm.exception)
        self.assertIn("续登录失败", msg)  # 网络问题照网络问题说
        self.assertIn("当前登录没有动", msg)
        self.assertNotIn("重新登录", msg)
        self.assertEqual(self.live()[0]["refreshToken"], "rt-A1")
        self.assertEqual(self.cam.Store().load_secret(self.cam.PENDING_ID)["claudeAiOauth"]["refreshToken"], "rt-B2")
        self.assertEqual(self.cam._health_kind_of_error("claude_code", self.cam.pending_held_error("续登录失败（网络错误：x），稍后再试")), "network")

    def test_parked_login_guessed_for_another_account(self):
        a_id, b_id = self._switched_to_b()
        self.run_cam("switch", "A")
        # 切到 A 之前就开着的会话续了 B 的登录、写回凭据文件；~/.claude.json 里还是 A，cam 运行时又核对不了：暂存，猜的是 A
        self.write_creds("at-B2", "rt-B2", expires_ms=self._expired_ms())
        self.run_cam("ls")
        store = self.cam.Store()
        self.assertEqual(store.load_secret(self.cam.PENDING_ID)["candidate"], a_id)
        MockAnthropic.refresh_map = {"rt-B2": ("at-B3", "rt-B3")}
        MockAnthropic.tokens = {"at-A1": self.A_OK, "at-B3": self.B_OK}
        MockAnthropic.calls = []
        # 刷新：B 保存的那份被拒绝了，但暂存的那份就是 Claude Code 现在用的登录，不能替它换：不下“失效”的结论
        self.cam.refresh_usage(store)
        err = self._acc(b_id)["usage"]["error"]
        self.assertIn("保存的那份登录被服务端拒绝了", err)
        self.assertIn(self.cam.PENDING_HELD, err)
        self.assertEqual(self.cam.account_health(self._acc(b_id), True, None)["level"], "info")
        self.assertNotIn("rt-B2", self._token_calls())
        # 切到 B：保存的 access token 本地看没过期，但服务端不认；照着切过去 Claude Code 一续就要重新登录，所以不切
        MockAnthropic.calls = []
        with self.assertRaises(self.cam.CamError) as cm:
            self.cam.switch_code_account(store, b_id, force=True)
        self.assertIn("没有切换：“B”保存的那份登录被服务端拒绝了", str(cm.exception))
        self.assertIn("在 claude 里发一句话", str(cm.exception))
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B2")
        # Claude Code 换成了别的登录（重新登录了 A）：暂存的那份不再是当前登录，再切 B 时核对出是 B 的，用上
        self.login("at-A9", "rt-A9", "uuid-A", "a@x.com")
        MockAnthropic.tokens["at-A9"] = self.A_OK
        MockAnthropic.calls = []
        acc, _, changed = self.cam.switch_code_account(self.cam.Store(), b_id, force=True)
        self.assertTrue(changed)
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B3")
        store = self.cam.Store()
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B3")
        self.assertEqual(store.load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A9")
        self.assertEqual(store.load_secret(self.cam.PENDING_ID), {})

    def test_rejected_access_token_is_renewed_once(self):
        a_id, b_id = self._two_accounts()  # B 是当前登录；A 保存的 access token 本地看没过期
        MockAnthropic.tokens = {"at-B1": self.B_OK, "at-A2": self.A_OK}  # 服务端不认 at-A1 了
        MockAnthropic.refresh_map = {"rt-A1": ("at-A2", "rt-A2")}
        self.cam.refresh_usage(self.cam.Store())
        a = self._acc(a_id)
        self.assertIsNone(a["usage"]["error"])
        self.assertEqual(self.cam.Store().load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A2")
        self.assertEqual(self._token_calls(), ["rt-A1"])
        # 当前登录被拒绝：从不替它续，原样报
        MockAnthropic.tokens = {"at-A2": self.A_OK}
        MockAnthropic.refresh_map = {"rt-B1": ("at-B2", "rt-B2")}
        MockAnthropic.calls = []
        self.cam.refresh_usage(self.cam.Store())
        self.assertIn("401", self._acc(b_id)["usage"]["error"])
        self.assertEqual(self._token_calls(), [])
        # 后台那轮（不许换 token）也不续
        MockAnthropic.tokens = {"at-B1": self.B_OK}
        MockAnthropic.refresh_map = {"rt-A2": ("at-A3", "rt-A3")}
        MockAnthropic.calls = []
        self.cam.refresh_usage(self.cam.Store(), allow_token_refresh=False)
        self.assertEqual(self._token_calls(), [])

    def test_token_endpoint_answers_that_do_not_mean_dead(self):
        cam = self.cam
        dead = cam._token_answer_dead
        self.assertTrue(dead(400, {"error": "invalid_grant", "error_description": "Refresh token not found or invalid"}))
        self.assertTrue(dead(400, {"error": {"type": "invalid_request_error", "message": "invalid_grant"}}))
        self.assertTrue(dead(401, {"error": {"message": "revoked"}}))
        self.assertFalse(dead(400, {"error": {"message": "<html>Bad Request</html>"}, "_not_json": True}))  # 代理、网关回的
        self.assertFalse(dead(400, {"error": "invalid_client"}))  # 请求本身不对，和这个账号的登录无关
        self.assertFalse(dead(400, {"error": {"type": "invalid_request_error", "message": "unsupported_grant_type"}}))
        self.assertFalse(dead(403, {"error": {"message": "forbidden"}}))
        self.assertFalse(dead(400, ["x"]))
        self.assertFalse(dead(500, {"error": "invalid_grant"}))
        for st, body in ((400, {"error": {"message": "<html>blocked</html>"}, "_not_json": True}), (400, {"error": "invalid_client"})):
            with mock.patch.object(cam, "http_json", return_value=(st, body)):
                with self.assertRaises(cam.CamError) as cm:
                    cam.refresh_oauth("rt")
            self.assertIn("续登录失败", str(cm.exception))
            self.assertEqual(cam._health_kind_of_error("claude_code", str(cm.exception)), "network")
        with mock.patch.object(cam, "http_json", return_value=(400, {"error": "invalid_grant"})):
            with self.assertRaises(cam.CamError) as cm:
                cam.refresh_oauth("rt")
        self.assertEqual(cam._health_kind_of_error("claude_code", str(cm.exception)), "login_invalid")

    def test_http_json_marks_non_json_error_bodies(self):
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = b"<html>Bad Request</html>" if self.path == "/html" else b'["x"]'
                self.send_response(400)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            for path in ("/html", "/list"):
                st, body = self.cam.http_json("POST", base + path, body={"a": 1})
                self.assertEqual(st, 400)
                self.assertTrue(isinstance(body, dict) and body.get("_not_json"), body)
                self.assertFalse(self.cam._token_answer_dead(st, body))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_login_invalid_survives_background_round(self):
        a_id, b_id = self._two_accounts(a_expires=self._expired_ms())  # 假接口不认 rt-A1：A 的登录确实作废了
        MockAnthropic.tokens = {"at-B1": self.B_OK}
        store = self.cam.Store()
        self.cam.refresh_usage(store)
        a = self._acc(a_id)
        self.assertEqual(self.cam.account_health(a, True, None)["level"], "error")
        self.assertEqual(a["usage"]["error_fp"], a["token_fp"])
        self.assertEqual(len(a["incidents"]), 1)
        # 后台那轮不替它续，只会得到“登录过期了”：结论还是失效，现场也不重复记
        self.cam.refresh_usage(store, allow_token_refresh=False)
        a = self._acc(a_id)
        self.assertIn("登录已失效", a["usage"]["error"])
        self.assertEqual(self.cam.account_health(a, True, None)["level"], "error")
        self.assertEqual(len(a["incidents"]), 1)
        # 重新登录 A 并保存后（token 换了）按新的结果来
        self.login("at-A5", "rt-A5", "uuid-A", "a@x.com")
        MockAnthropic.tokens["at-A5"] = self.A_OK
        self.cam.refresh_usage(store, allow_token_refresh=False)
        a = self._acc(a_id)
        self.assertIsNone(a["usage"]["error"])
        self.assertNotIn("error_fp", a["usage"])
        # 没查出过失效的号，后台那轮的“登录过期了”还是提示，不是异常
        keep = self.cam.keep_login_invalid
        u = {"error": "登录已过期。后台不会替它续登录（避免和 Claude Code 抢 refresh token），手动刷新一次或切换到这个账号即可"}
        acc = {"kind": "claude_code", "token_fp": "f1", "usage": {"error": "登录已失效（x）", "error_fp": "f0"}}
        keep(acc, u)
        self.assertNotIn("登录已失效", u["error"])  # 之后保存的登录换过：不沿用
        self.assertNotIn("error_fp", u)

    def test_unknown_process_list_defers_automatic_switch(self):
        cam = self.cam
        a_id, b_id = self._two_accounts()
        store = cam.Store()
        self.assertFalse(cam.claude_may_be_running([]))
        self.assertTrue(cam.claude_may_be_running([(1, "claude")]))
        self.assertTrue(cam.claude_may_be_running(cam.ProcsUnknown()))
        with store.lock():
            data = store.load()
            cam.defer_switch(data, a_id, "manual")
            store.save(data)
        cam.running_claude_processes = lambda: cam.ProcsUnknown()
        self.assertIsNone(cam.apply_pending_switch(store))  # 没查出来：当作有会话，先不切
        self.assertEqual(self.data()["active"]["claude_code"], b_id)
        self.assertTrue(self.data().get("pending_switch"))
        cam.running_claude_processes = lambda: []
        self.assertEqual(cam.apply_pending_switch(store)[0]["id"], a_id)
        # 面板上的会话数：这次没查出来就沿用上次的，不归零
        cam.running_claude_processes = lambda: [(1, "claude"), (2, "claude")]
        self.assertEqual(cam.session_count(max_age=0), 2)
        cam.running_claude_processes = lambda: cam.ProcsUnknown()
        self.assertEqual(cam.session_count(max_age=0), 2)

    # ---- cam login：先存好当前账号，再换号登录

    def _fake_claude_login(self, fn):
        """把 cam login 里的 claude auth login 换成 fn（模拟在浏览器里登录），claude 命令当作已安装。"""
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(self.cam, "claude_auth_login", fn))
        # 在终端里跑测试时 cam login 会问登录地址怎么打开：这里当作选了默认浏览器
        stack.enter_context(mock.patch.object(self.cam, "ask_login_browser", lambda: None))
        stack.enter_context(mock.patch.object(self.cam.shutil, "which",
                                              lambda name, *a, **k: "/fake/bin/claude" if name == "claude" else None))
        return stack

    def test_login_saves_current_login_before_adding_new(self):
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.run_cam("import", "--label", "A")
        a_id = self.data()["accounts"][0]["id"]
        # import 之后 Claude Code 自己续过 A 的 token：cam 还只存着 rt-A1，它在服务端已经作废了
        self.write_creds("at-A2", "rt-A2")
        MockAnthropic.tokens = {t: {"u5": 1.0, "u7": 1.0, "email": e, "plan": "max"}
                                for t, e in (("at-A2", "a@x.com"), ("at-B1", "b@x.com"), ("at-B2", "b@x.com"))}
        logins = []

        def login_b(exe):
            logins.append(exe)
            self.assertEqual(self.cam.Store().load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A2")  # 换号前已存好
            self.login("at-B1", "rt-B1", "uuid-B", "b@x.com")  # 浏览器里登录了 B，替换当前登录
            return 0

        out = io.StringIO()
        with self._fake_claude_login(login_b), contextlib.redirect_stdout(out):
            self.assertEqual(self.run_cam("login", "B"), 0)
        self.assertEqual(logins, ["/fake/bin/claude"])
        self.assertIn("已添加：B", out.getvalue())
        d = self.data()
        b = [a for a in d["accounts"] if a.get("email") == "b@x.com"][0]
        self.assertEqual((b["label"], d["active"]["claude_code"]), ("B", b["id"]))
        self.assertEqual(self.cam.Store().load_secret(b["id"])["claudeAiOauth"]["refreshToken"], "rt-B1")
        # 切回 A 用的是续过的那份
        self.assertEqual(self.run_cam("switch", "A"), 0)
        self.assertEqual(self.live()[0]["refreshToken"], "rt-A2")
        # 重新登录已有的账号：更新它，不重复添加
        with self._fake_claude_login(lambda exe: self.login("at-B2", "rt-B2", "uuid-B", "b@x.com") or 0):
            self.assertEqual(self.run_cam("login"), 0)
        self.assertEqual(len(self.data()["accounts"]), 2)
        self.assertEqual(self.cam.Store().load_secret(b["id"])["claudeAiOauth"]["refreshToken"], "rt-B2")
        # claude auth login 没完成（取消、太旧没有这个命令）：报错，数据不动
        with self._fake_claude_login(lambda exe: 1), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.run_cam("login"), 1)
        self.assertEqual(len(self.data()["accounts"]), 2)

    def test_login_refuses_when_current_login_cannot_be_verified(self):
        a_id, b_id = self._switched_to_b()
        # B 换过 token，access token 又过期了：认不出是谁的，这时换号登录就会把它丢掉
        self.write_creds("at-B2", "rt-B2", expires_ms=self._expired_ms())
        called = []
        err = io.StringIO()
        with self._fake_claude_login(lambda exe: called.append(exe) or 0), contextlib.redirect_stderr(err):
            self.assertEqual(self.run_cam("login"), 1)
        self.assertEqual(called, [])
        self.assertIn("没有换号登录", err.getvalue())
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B2")
        self.assertEqual(self.cam.Store().load_secret(self.cam.PENDING_ID)["claudeAiOauth"]["refreshToken"], "rt-B2")

    # ---- 登录本身的有效期（约 30 天，续期不延长）：显示、提醒、在旁边重新登录

    def _set_login_expiry(self, acc_id, ms):
        store = self.cam.Store()
        sec = store.load_secret(acc_id)
        sec["claudeAiOauth"]["refreshTokenExpiresAt"] = ms
        store.save_secret(acc_id, sec)

    def test_login_expiry_shows_and_reminds(self):
        a_id, b_id = self._two_accounts()  # 当前是 B
        now_ms = int(time.time() * 1000)
        self._set_login_expiry(a_id, now_ms + 2 * 86400000 - 60000)
        store = self.cam.Store()
        st = self.cam.public_state(store, store.load())
        a = next(x for x in st["accounts"] if x["id"] == a_id)
        b = next(x for x in st["accounts"] if x["id"] == b_id)
        self.assertEqual(a["login_days_left"], 2)
        self.assertTrue(a["login_expires_at"].endswith("+00:00"))
        self.assertEqual([i["kind"] for i in a["health"]["issues"]], ["login_expiring"])
        self.assertEqual(a["health"]["issues"][0]["text"], "登录还剩 2 天，到期后要重新登录")
        self.assertEqual((b["login_days_left"], b["login_expires_at"], b["health"]["level"]), (None, None, "ok"))  # 老版本存的没有这一项
        # 后台提醒：不在用的号也提醒，提醒过的不重复
        mem = {}
        got = self.cam.due_alerts(self.cam.with_login_expiry(store, store.load()), mem)
        self.assertEqual([t for t, _ in got], ["A 的登录还剩 2 天"])
        self.assertEqual(self.cam.due_alerts(self.cam.with_login_expiry(store, store.load()), mem), [])
        # cam ls、体检里都看得到
        code, out = self.run_cam_out("ls")
        self.assertIn("登录还剩 2 天，到期后要重新登录", out)
        code, out = self.run_cam_out("doctor", "--offline")
        self.assertIn("登录还剩 2 天（", out)
        self.assertIn("cam login A", out)
        # 到期了：异常，不再另报“登录已失效”
        self._set_login_expiry(a_id, now_ms - 1000)
        st = self.cam.public_state(store, store.load())
        a = next(x for x in st["accounts"] if x["id"] == a_id)
        self.assertEqual((a["login_days_left"], a["health"]["level"]), (0, "error"))
        self.assertEqual([i["kind"] for i in a["health"]["issues"]], ["login_expired"])
        self.assertEqual([t for t, _ in self.cam.due_alerts(self.cam.with_login_expiry(store, store.load()), mem)], ["A 的登录到期了"])
        code, out = self.run_cam_out("doctor", "--offline")
        self.assertIn("登录到期了（", out)

    def test_renew_keeps_the_earlier_login_expiry(self):
        """替不在用的号续 access token：登录本身的到期时间只取更早的，和 Claude Code 一样不会往后延。"""
        a_id, b_id = self._two_accounts(a_expires=self._expired_ms())
        now_ms = int(time.time() * 1000)
        self._set_login_expiry(a_id, now_ms + 10 * 86400000)
        MockAnthropic.refresh_map = {"rt-A1": ("at-A2", "rt-A2")}
        MockAnthropic.tokens = {"at-A2": {"u5": 1.0, "u7": 1.0, "email": "a@x.com", "plan": "max"},
                                "at-B1": {"u5": 1.0, "u7": 1.0, "email": "b@x.com", "plan": "max"}}
        self.assertEqual(self.run_cam("usage", "A"), 0)
        ob = self.cam.Store().load_secret(a_id)["claudeAiOauth"]
        self.assertEqual(ob["refreshToken"], "rt-A2")
        self.assertEqual(ob["refreshTokenExpiresAt"], now_ms + 10 * 86400000)

    def _relogin_writes(self, uuid, email, rt, days=30):
        """假的 claude auth login：只能往 cam 给的临时配置目录里写（不碰 Claude Code 现在的登录），记下它拿到的目录。"""
        seen = {}

        def fn(exe, env=None):
            d = env["CLAUDE_CONFIG_DIR"]
            seen["dir"] = d
            self.assertEqual(env.get("CLAUDE_SECURESTORAGE_CONFIG_DIR"), d)
            self.assertTrue(d.startswith(os.path.realpath(os.path.join(self.cam.Store().root, "relogin"))))
            c = creds("at-" + rt, rt, int((time.time() + 3600) * 1000))
            c["claudeAiOauth"]["refreshTokenExpiresAt"] = int((time.time() + days * 86400) * 1000)
            with open(os.path.join(d, ".credentials.json"), "w") as f:
                json.dump(c, f)
            with open(os.path.join(d, ".claude.json"), "w") as f:
                json.dump({"oauthAccount": oauth_account(uuid, email)}, f)
            return 0
        return fn, seen

    def test_relogin_inactive_account_keeps_current_login(self):
        a_id, b_id = self._two_accounts()  # 当前是 B，正在用
        live_before = self.live()
        fn, seen = self._relogin_writes("uuid-A", "a@x.com", "rt-A9")
        out = io.StringIO()
        with self._fake_claude_login(fn), contextlib.redirect_stdout(out):
            self.assertEqual(self.run_cam("login", "A"), 0)
        self.assertIn("已重新登录 A", out.getvalue())
        self.assertIn("还剩 30 天", out.getvalue())
        self.assertEqual(self.live(), live_before)  # Claude Code 现在的登录一点没动
        self.assertEqual(self.data()["active"]["claude_code"], b_id)
        ob = self.cam.Store().load_secret(a_id)["claudeAiOauth"]
        self.assertEqual(ob["refreshToken"], "rt-A9")
        self.assertEqual(self.cam.login_days(ob["refreshTokenExpiresAt"]), 30)
        self.assertFalse(os.path.exists(seen["dir"]))  # 临时目录（里面有登录）用完就删
        # 切过去用的就是新登录
        self.assertEqual(self.run_cam("switch", "A"), 0)
        self.assertEqual(self.live()[0]["refreshToken"], "rt-A9")

    def test_relogin_refuses_another_account_and_failed_login(self):
        a_id, b_id = self._two_accounts()
        before = self.cam.Store().load_secret(a_id)
        # 浏览器里登录成了 B：不存进 A
        fn, seen = self._relogin_writes("uuid-B", "b@x.com", "rt-B9")
        err = io.StringIO()
        with self._fake_claude_login(fn), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_cam("login", a_id), 1)
        self.assertIn("不是 A", err.getvalue())
        self.assertEqual(self.cam.Store().load_secret(a_id), before)
        self.assertFalse(os.path.exists(seen["dir"]))
        # claude auth login 没完成：什么都不变
        with self._fake_claude_login(lambda exe, env=None: 1), contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_cam("login", "a@x.com"), 1)
        self.assertEqual(self.cam.Store().load_secret(a_id), before)
        self.assertEqual(os.listdir(os.path.join(self.cam.Store().root, "relogin")), [])
        # 上次中途被打断留下的临时目录：一小时以上的下次重新登录时删掉
        stale = os.path.join(self.cam.Store().root, "relogin", "login-old")
        os.makedirs(stale)
        os.utime(stale, (time.time() - 7200, time.time() - 7200))
        fn, _ = self._relogin_writes("uuid-A", "a@x.com", "rt-A9")
        with self._fake_claude_login(fn), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_cam("login", "A"), 0)
        self.assertFalse(os.path.exists(stale))
        # 重新登录当前号（给的是 id）：照常替换当前登录，名字不改成 id
        with self._fake_claude_login(lambda exe, env=None: self.login("at-B2", "rt-B2", "uuid-B", "b@x.com") or 0), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_cam("login", b_id), 0)
        b = next(x for x in self.data()["accounts"] if x["id"] == b_id)
        self.assertEqual((b["label"], self.cam.Store().load_secret(b_id)["claudeAiOauth"]["refreshToken"]), ("B", "rt-B2"))
        self.assertEqual(len(self.data()["accounts"]), 2)

    # ---- cam login：用哪个浏览器登录（--copy / --browser），登录地址交给谁

    def test_login_flags_pick_the_browser(self):
        cam = self.cam
        ns = lambda **k: argparse.Namespace(**{"copy": False, "browser": None, "private": False, **k})
        self.assertEqual(cam.login_flags(ns()), (False, None))  # 没说：终端里问一句，脚本里用默认浏览器
        self.assertEqual(cam.login_flags(ns(copy=True)), (True, {"mode": "copy"}))
        self.assertEqual(cam.login_flags(ns(browser="default")), (True, None))
        for bad in (ns(copy=True, browser="chrome"), ns(copy=True, private=True), ns(private=True),
                    ns(browser="default", private=True), ns(browser="safari", private=True),
                    ns(browser="no-such-browser-here")):
            with self.assertRaises(cam.CamError, msg=bad):
                cam.login_flags(bad)
        # 认名字：装了的给出打开它的命令（无痕窗口带各家的参数），没装的说清楚找到了哪些
        installed = {"chrome": ["/x/chrome"], "firefox": ["/x/firefox"]}
        flags = {b[0]: b[2] for b in cam.LOGIN_BROWSERS}

        def argv(name, private=False):
            if name not in installed or (private and not flags[name]):
                return None
            return installed[name] + ([flags[name]] if private else [])
        with mock.patch.object(cam, "login_browser_argv", argv):
            self.assertEqual(cam.login_flags(ns(browser="Chrome")),
                             (True, {"mode": "open", "name": "Chrome", "argv": ["/x/chrome"]}))
            self.assertEqual(cam.login_flags(ns(browser="firefox", private=True)),
                             (True, {"mode": "open", "name": "Firefox 隐私窗口", "argv": ["/x/firefox", "--private-window"]}))
            with self.assertRaises(cam.CamError) as e:
                cam.login_flags(ns(browser="edge"))
            self.assertIn("Chrome、Firefox", str(e.exception))
            self.assertEqual([c["name"] for c in cam.login_browser_choices()],
                             ["Chrome", "Chrome 无痕窗口", "Firefox", "Firefox 隐私窗口"])
            # 终端里问：直接回车 = 只复制登录地址；数字 = 浏览器，1 是默认浏览器（None），后面是本机装的
            for typed, want in (("", {"mode": "copy"}), ("1", None),
                                ("3", {"mode": "open", "name": "Chrome 无痕窗口", "argv": ["/x/chrome", "--incognito"]})):
                asked = io.StringIO()
                with mock.patch("builtins.input", lambda *_a, typed=typed: typed), contextlib.redirect_stdout(asked):
                    self.assertEqual(cam.ask_login_browser(), want, typed)
            self.assertEqual([l.split()[1] for l in asked.getvalue().splitlines()[1:]],
                             ["只复制登录地址", "默认浏览器", "Chrome", "Chrome", "Firefox", "Firefox"])
            answers = iter(["9", "x", "0", "4"])  # 写错了再问
            with mock.patch("builtins.input", lambda *_a: next(answers)), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cam.ask_login_browser()["name"], "Firefox")

            def no_more_input(*_a):  # 输入结束（Ctrl-D）：当作直接回车
                raise EOFError
            with mock.patch("builtins.input", no_more_input), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cam.ask_login_browser(), {"mode": "copy"})
        # 自己给浏览器程序的路径
        exe = os.path.join(self.tmp, "my-browser")
        open(exe, "w").close()
        self.assertEqual(cam.login_flags(ns(browser=exe)), (True, {"mode": "open", "name": "my-browser", "argv": [exe]}))
        with self.assertRaises(cam.CamError):
            cam.login_flags(ns(browser=exe, private=True))

    def test_login_passes_the_browser_choice_on(self):
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.run_cam("import", "--label", "A")
        MockAnthropic.tokens = {t: {"u5": 1.0, "u7": 1.0, "email": e, "plan": "max"}
                                for t, e in (("at-A1", "a@x.com"), ("at-B1", "b@x.com"))}
        seen = []

        def login_b(exe, env=None, how=None):
            seen.append(how)
            self.login("at-B1", "rt-B1", "uuid-B", "b@x.com")
            return 0
        with self._fake_claude_login(login_b), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_cam("login", "B", "--copy"), 0)
        self.assertEqual(seen, [{"mode": "copy"}])
        # 写错了：登录没开始，什么都没动
        with self._fake_claude_login(login_b), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_cam("login", "C", "--copy", "--browser", "chrome"), 1)
        self.assertIn("--copy", err.getvalue())
        self.assertEqual(len(seen), 1)
        # 重新登录不在用的号也一样
        fn, _ = self._relogin_writes("uuid-A", "a@x.com", "rt-A9")

        def relogin_a(exe, env=None, how=None):
            seen.append(how)
            return fn(exe, env)
        with self._fake_claude_login(relogin_a), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_cam("login", "A", "--copy"), 0)
        self.assertEqual(seen[-1], {"mode": "copy"})

    def _fake_auth_login(self, calls_browser):
        """假的 claude auth login（一个 Python 脚本）：打印的和真的一样（地址是终端超链接），calls_browser 时像真的那样
        运行 $BROWSER 交出“登录完自动回来”的地址；然后等 done 这个文件出现（当作浏览器里登录完了）再退出。"""
        script, done = os.path.join(self.tmp, "fake_auth_login.py"), os.path.join(self.tmp, "login-done")
        with open(script, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(r"""
                import os, subprocess, sys, time
                out = sys.stdout.buffer
                manual = "https://claude.ai/oauth/authorize?abcDEF123"
                out.write("Opening browser to sign in…\n".encode("utf-8")); out.flush()
                if os.environ.get("BROWSER") and %r:
                    subprocess.call([os.environ["BROWSER"], "https://claude.com/cai/oauth/authorize?code=true&redirect_uri=http%%3A%%2F%%2Flocalhost%%3A1%%2Fcallback&state=xyz"])
                out.write(("If the browser didn't open, visit:\n\x1b]8;;" + manual + "\x07" + manual + "\x1b]8;;\x07\n").encode("utf-8"))
                out.write(b"Paste code here if prompted > "); out.flush()
                for _ in range(300):
                    if os.path.exists(%r):
                        sys.exit(0)
                    time.sleep(0.05)
                sys.exit(3)
            """ % (calls_browser, done)))
        return [sys.executable, script, "auth", "login"], done

    def test_login_hands_the_address_to_the_clipboard_or_the_chosen_browser(self):
        cam = self.cam
        made = []
        real_mkdtemp = cam.tempfile.mkdtemp

        def mkdtemp(*a, **k):
            made.append(real_mkdtemp(*a, **k))
            return made[-1]

        def run(calls_browser, how, copy_ok=True, open_ok=True):
            cmd, done = self._fake_auth_login(calls_browser)
            if os.path.exists(done):
                os.remove(done)
            got = {}

            def copy(text):
                got["copied"] = text
                open(done, "w").close()
                return copy_ok

            def opened(argv, url):
                got["opened"] = (argv, url)
                if open_ok:
                    open(done, "w").close()
                return open_ok
            out = io.StringIO()
            env = {k: v for k, v in os.environ.items() if k not in ("SSH_CONNECTION", "SSH_TTY", "BROWSER")}
            with mock.patch.object(cam, "copy_to_clipboard", copy), mock.patch.object(cam, "open_login_url", opened), \
                    mock.patch.object(cam.tempfile, "mkdtemp", mkdtemp), mock.patch.object(cam, "LOGIN_URL_WAIT", 0.2), \
                    mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out):
                rc = cam.login_with_url(cmd, None, how)
            self.assertEqual(rc, 0, out.getvalue())
            self.assertFalse(os.path.exists(made[-1]))  # 记地址的临时目录用完就删
            self.assertNotIn("\x1b]8", out.getvalue())  # 超链接的转义不原样打出来
            self.assertIn("visit:\nhttps://claude.ai/oauth/authorize?abcDEF123\n", out.getvalue())
            return got, out.getvalue()

        local = "https://claude.com/cai/oauth/authorize?code=true&redirect_uri=http%3A%2F%2Flocalhost%3A1%2Fcallback&state=xyz"
        manual = "https://claude.ai/oauth/authorize?abcDEF123"
        takes_over = not cam.IS_WIN  # macOS / Linux：cam 接管开浏览器，拿到登录完自动回来的地址；Windows 上用打印出来的那个
        # 只复制
        got, text = run(True, {"mode": "copy"})
        self.assertEqual(got, {"copied": local if takes_over else manual})
        self.assertIn("已复制到剪贴板", text)
        self.assertIn("自动继续" if takes_over else "代码贴回这里", text)
        self.assertEqual("默认浏览器也弹出了登录页" in text, cam.IS_WIN)
        self.assertTrue(text.endswith("Paste code here if prompted > "), text[-80:])  # 说完把它的提示符补上
        # Claude Code 没来叫 cam 的小脚本（哪天它不认 BROWSER 了）：用打印出来的地址，登录完要贴代码
        got, text = run(False, {"mode": "copy"})
        self.assertEqual(got, {"copied": manual})
        self.assertIn("代码贴回这里", text)
        self.assertNotIn("只能在这台电脑", text)
        # 剪贴板用不了：把地址打出来
        got, text = run(True, {"mode": "copy"}, copy_ok=False)
        self.assertIn("没能复制到剪贴板", text)
        self.assertIn("  " + (local if takes_over else manual), text)
        # 用选好的浏览器开
        how = {"mode": "open", "name": "Edge InPrivate 窗口", "argv": ["/x/msedge", "--inprivate"]}
        got, text = run(True, how)
        self.assertEqual(got, {"opened": (["/x/msedge", "--inprivate"], local if takes_over else manual)})
        self.assertIn("已在 Edge InPrivate 窗口 里打开登录页", text)
        self.assertNotIn("只能在这台电脑", text)  # 浏览器已经替你开了，不用讲这个
        # 浏览器没起来：改成复制
        got, text = run(True, how, open_ok=False)
        self.assertEqual(got["copied"], got["opened"][1])
        self.assertIn("没能打开 Edge InPrivate 窗口", text)
        self.assertIn("已复制到剪贴板", text)

    def test_login_over_ssh_copy_points_at_the_printed_address(self):
        cam = self.cam
        cmd, done = self._fake_auth_login(True)
        got = []
        out = io.StringIO()
        open(done, "w").close()  # 假的登录马上“完成”
        with mock.patch.object(cam, "copy_to_clipboard", lambda t: got.append(t) or True), \
                mock.patch.dict(os.environ, {"SSH_CONNECTION": "10.0.0.2 50000 10.0.0.1 22"}), contextlib.redirect_stdout(out):
            self.assertEqual(cam.login_with_url(cmd, None, {"mode": "copy"}), 0)
        self.assertEqual(got, [])  # 远程机器的剪贴板没用，不去复制
        self.assertIn("远程登录（SSH）", out.getvalue())
        self.assertIn("代码贴回这里", out.getvalue())

    def test_login_plain_strips_terminal_links_across_chunks(self):
        cam = self.cam
        link = "\x1b]8;;https://a.example/x?y\x07https://a.example/x?y\x1b]8;;\x07"
        self.assertEqual(cam.login_plain("visit:\n" + link + "\n> "), ("visit:\nhttps://a.example/x?y\n> ", ""))
        for cut in range(1, len(link)):  # 转义从哪儿断开都一样
            text, held = cam.login_plain(link[:cut])
            more, held = cam.login_plain(held + link[cut:])
            self.assertEqual((text + more, held), ("https://a.example/x?y", ""), cut)
        self.assertEqual(cam.login_plain("\x1b[32mok\x1b[0m"), ("\x1b[32mok\x1b[0m", ""))  # 颜色不动

    # ---- 等会话结束再切换

    def test_switch_waits_for_running_sessions(self):
        a_id, b_id = self._two_accounts()  # 当前是 B
        calls = {"n": 0}

        def procs():
            calls["n"] += 1
            return [(4242, "claude")] if calls["n"] <= 2 else []

        self.cam.running_claude_processes = procs
        self.cam.WAIT_POLL_SECS = 0
        self.addCleanup(setattr, self.cam, "WAIT_POLL_SECS", 5)
        self.run_cam("switch", "A", "--wait")
        d = self.data()
        self.assertEqual(d["active"]["claude_code"], a_id)
        self.assertNotIn("pending_switch", d)
        self.assertEqual(self.live()[0]["refreshToken"], "rt-A1")

    def test_api_switch_choice_wait_and_background_apply(self):
        a_id, b_id = self._two_accounts()
        store = self.cam.Store()
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        r = self.cam.api_switch(store, a_id)
        self.assertTrue(r["choice_required"])
        self.assertEqual(r["running_claude"], 1)
        self.assertNotIn("pending_switch", self.data())
        r = self.cam.api_switch(store, a_id, "wait")
        self.assertTrue(r["deferred"])
        st = self.cam.public_state(store, self.data())
        self.assertEqual(st["pending_switch"]["account"], a_id)
        self.assertIn("“A”", st["pending_switch"]["message"])
        self.assertIsNone(self.cam.apply_pending_switch(store))  # 会话还在，不切
        self.assertEqual(self.data()["active"]["claude_code"], b_id)
        self.cam.running_claude_processes = lambda: []
        res = self.cam.apply_pending_switch(store)
        self.assertEqual((res[0]["id"], res[2]), (a_id, "manual"))
        d = self.data()
        self.assertEqual(d["active"]["claude_code"], a_id)
        self.assertNotIn("pending_switch", d)
        self.assertIsNone(self.cam.public_state(store, d)["pending_switch"])
        # mode=now 直接切；取消登记
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        r = self.cam.api_switch(store, b_id, "now")
        self.assertTrue(r["changed"])
        self.assertEqual(self.data()["active"]["claude_code"], b_id)
        self.cam.api_switch(store, a_id, "wait")
        self.assertTrue(self.cam.cancel_pending_switch(store))
        self.assertNotIn("pending_switch", self.data())
        self.assertFalse(self.cam.cancel_pending_switch(store))

    def test_manual_switch_clears_pending_switch(self):
        a_id, b_id = self._two_accounts()
        store = self.cam.Store()
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        self.cam.api_switch(store, a_id, "wait")
        self.assertIn("pending_switch", self.data())
        self.run_cam("switch", "A", "-y")  # 现在就切
        d = self.data()
        self.assertEqual(d["active"]["claude_code"], a_id)
        self.assertNotIn("pending_switch", d)
        self.run_cam("switch", "--cancel-wait")  # 没有等待中的也不报错

    def test_time_rule_waits_for_session_and_expires_with_window(self):
        import datetime as dt
        a_id, b_id = self._two_accounts()  # 当前是 B
        store = self.cam.Store()
        self.cam.save_rules(store, {"rules": [
            {"type": "time", "days": "1-5", "start": "09:00", "end": "18:00", "account": a_id}]})
        mon10 = dt.datetime(2026, 10, 19, 10, 0)  # 周一
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        self.assertIsNone(self.cam.apply_time_rules(store, mon10))  # 有会话在跑：先登记
        d = self.data()
        self.assertEqual((d["pending_switch"]["account"], d["pending_switch"]["reason"]), (a_id, "rule"))
        self.assertEqual(d["active"]["claude_code"], b_id)
        self.assertIsNone(self.cam.apply_time_rules(store, mon10.replace(hour=11)))  # 同一时间段不重复
        self.assertIsNone(self.cam.apply_pending_switch(store, mon10.replace(hour=11)))  # 会话还在
        # 时间段过了还没切成：作废
        self.cam.running_claude_processes = lambda: []
        self.assertIsNone(self.cam.apply_pending_switch(store, mon10.replace(hour=19)))
        d = self.data()
        self.assertNotIn("pending_switch", d)
        self.assertEqual(d["active"]["claude_code"], b_id)
        # 第二天再进入时间段：会话退出后切过去
        self.cam.apply_time_rules(store, mon10.replace(hour=20))  # 离开时间段
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        tue10 = mon10 + dt.timedelta(days=1)
        self.assertIsNone(self.cam.apply_time_rules(store, tue10))
        self.assertIn("pending_switch", self.data())
        self.cam.running_claude_processes = lambda: []
        res = self.cam.apply_pending_switch(store, tue10)
        self.assertEqual((res[0]["id"], res[2]), (a_id, "rule"))
        self.assertEqual(self.data()["active"]["claude_code"], a_id)

    def test_switch_without_terminal_waits_instead(self):
        a_id, b_id = self._two_accounts()  # 当前是 B
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO()), contextlib.redirect_stdout(out):  # 没有终端（菜单栏、脚本）
            self.assertEqual(self.run_cam("switch", "A"), 0)
        d = self.data()
        self.assertEqual((d["active"]["claude_code"], d["pending_switch"]["account"]), (b_id, a_id))  # 没打断会话
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B1")
        self.assertIn("等它们退出后会自动切换到 A", out.getvalue())
        self.assertIn("cam switch --cancel-wait", out.getvalue())
        # --now（同 -y）照常马上切
        with mock.patch.object(sys, "stdin", io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_cam("switch", "A", "--now"), 0)
        d = self.data()
        self.assertEqual(d["active"]["claude_code"], a_id)
        self.assertNotIn("pending_switch", d)

    def test_manual_pending_switch_expires_and_is_listed(self):
        a_id, b_id = self._two_accounts()
        store = self.cam.Store()
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        self.cam.api_switch(store, a_id, "wait")
        # cam / cam ls 里看得到，并说明怎么取消
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.run_cam("ls"), 0)
        self.assertIn("自动切换到“A”", out.getvalue())
        self.assertIn("cam switch --cancel-wait", out.getvalue())

        def registered_hours_ago(h):
            with store.lock():
                d = store.load()
                d["pending_switch"]["at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=h)).isoformat()
                store.save(d)

        # 放了 7 小时：不再显示；会话还在也马上清掉，之后不会再切
        registered_hours_ago(7)
        self.assertIsNone(self.cam.public_state(store, self.data())["pending_switch"])
        self.assertIsNone(self.cam.apply_pending_switch(store))
        self.assertNotIn("pending_switch", self.data())
        self.cam.running_claude_processes = lambda: []
        self.assertIsNone(self.cam.apply_pending_switch(store))
        self.assertEqual(self.data()["active"]["claude_code"], b_id)
        # 5 小时的照常等，会话退出后切过去
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        self.cam.api_switch(store, a_id, "wait")
        registered_hours_ago(5)
        self.assertEqual(self.cam.public_state(store, self.data())["pending_switch"]["account"], a_id)
        self.cam.running_claude_processes = lambda: []
        self.assertEqual(self.cam.apply_pending_switch(store)[0]["id"], a_id)
        # 时间规则的登记跟着时间段作废，不按这个过期
        self.assertFalse(self.cam.pending_switch_expired({"reason": "rule", "at": "2000-01-01T00:00:00+00:00"}))

    @unittest.skipIf(os.name == "nt", "Windows 没有 SIGHUP")
    def test_wait_is_cancelled_when_terminal_closes(self):
        a_id, b_id = self._two_accounts()  # 当前是 B
        self.cam.WAIT_POLL_SECS = 0
        self.addCleanup(setattr, self.cam, "WAIT_POLL_SECS", 5)
        handler = signal.getsignal(signal.SIGHUP)
        for sig in (signal.SIGHUP, signal.SIGTERM):
            seen = []

            def procs():
                seen.append(1)
                if len(seen) == 3:  # 等了一会儿：终端被关掉（SIGHUP）/ 进程被 kill（SIGTERM）
                    os.kill(os.getpid(), sig)
                return [(4242, "claude")]

            self.cam.running_claude_processes = procs
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.run_cam("switch", "A", "--wait"), 0)
            d = self.data()
            self.assertNotIn("pending_switch", d)  # 没留下一个看不见的登记
            self.assertEqual(d["active"]["claude_code"], b_id)
        self.assertEqual(signal.getsignal(signal.SIGHUP), handler)  # 等完恢复原来的处理

    # ---- 服务检查

    def test_service_check(self):
        a_id, b_id = self._two_accounts()  # 当前登录 B
        MockAnthropic.tokens = {"at-B1": {"u5": 1.0, "u7": 1.0, "email": "b@x.com", "plan": "max"}}
        items = self.cam.service_check(self.cam.Store())
        text = "\n".join(i["text"] for i in items)
        self.assertEqual(items[0]["level"], "ok")
        self.assertIn("Claude 服务正常", items[0]["text"])
        self.assertIn("出口地区 US（美国） 在 Anthropic 支持名单内", text)
        self.assertIn("服务正常，当前登录可用", text)
        self.assertIn("可达", text)
        self.assertTrue(all(set(i) - {"ms"} == {"kind", "level", "text", "advice"} for i in items[1:]))
        self.assertTrue(all(isinstance(i["ms"], int) for i in items if i["kind"] in ("api", "web")))  # 延迟，cam doctor 单列
        self.assertEqual(set(items[0]), {"kind", "level", "text", "advice", "score", "grade"})
        # 不在支持名单内：提醒并给建议，总体结论跟着变
        self.assertEqual((items[0]["score"], items[0]["grade"]), (100, "low"))
        self.assertIn("100/100，风险低，可以使用", items[0]["text"])
        MockAnthropic.trace_loc = "CN"
        items = self.cam.service_check(self.cam.Store())
        # 不在名单 60 + 出口从 US 变到 CN 15 + 当前账号两地使用 20 + 时区指向美国 5 → 0 分，风险高
        self.assertEqual(items[0]["level"], "bad")
        self.assertEqual((items[0]["score"], items[0]["grade"]), (0, "high"))
        self.assertIn("0/100，风险高，不建议在当前环境使用", items[0]["text"])
        self.assertIn("出口地区 CN", items[0]["text"])
        reg = next(i for i in items if i["text"].startswith("出口地区"))
        self.assertEqual(reg["level"], "warn")
        self.assertIn("CN（中国大陆） 不在 Anthropic 支持名单内", reg["text"])
        self.assertIn("封禁", reg["advice"])
        # 属地按所属国家看待
        MockAnthropic.trace_loc = "PR"
        items = self.cam.service_check(self.cam.Store())
        self.assertEqual(next(i for i in items if i["text"].startswith("出口地区"))["level"], "ok")
        # 没登录：只看可达性
        os.remove(self.creds_path)
        MockAnthropic.trace_loc = "US"
        text = "\n".join(i["text"] for i in self.cam.service_check(self.cam.Store()))
        self.assertIn("服务可达（未登录", text)
        # 被人机验证拦截：有建议说明只影响网页账号
        MockAnthropic.cloudflare = True
        items = self.cam.service_check(None)
        cf = next(i for i in items if "人机验证" in i["text"])
        self.assertEqual(cf["level"], "warn")
        self.assertIn("不影响 Claude Code 切换", cf["advice"])

    def test_service_check_login_endpoint_proxy_and_rate_limit(self):
        """服务检测新加的几项：续登录的地址、本机设的代理在不在运行、官方限流 / 过载。"""
        store = self.cam.Store()
        items = self.cam.service_check(store)
        auth = next(i for i in items if i["kind"] == "auth")
        self.assertEqual(auth["level"], "ok")
        self.assertRegex(auth["text"], r"^续登录的地址连得上：127\.0\.0\.1（\d+ ms）$")
        self.assertFalse([i for i in items if i["kind"] in ("proxy_down", "proxy_up")])  # 没设代理
        # 续登录的地址连不上：要处理，记进 service_status，顶部环境卡也列出来
        with mock.patch.object(self.cam, "TOKEN_URLS", [f"http://127.0.0.1:{free_port()}/v1/oauth/token"]):
            items = self.cam.service_check(store)
        auth = next(i for i in items if i["kind"] == "auth")
        self.assertEqual((auth["level"], auth["text"]), ("bad", "续登录的地址都连不上：127.0.0.1 连不上"))
        self.assertIn("需要登录", auth["advice"])
        self.assertIn("auth", [i["kind"] for i in self.data()["service_status"]["items"]])
        self.assertIn("auth", [r["kind"] for r in self.cam.risk_items(self.data())])
        self.assertEqual(items[0]["score"], self.cam.public_state(store, self.data())["risk_score"]["score"])  # 两边分数一致
        # 系统设置里的代理没在运行：说清楚是哪个；代理开起来以后，后台检测把这一条清掉
        port = free_port()
        with mock.patch.dict(os.environ, {"CAM_TEST_PROXY": f"HTTPS 127.0.0.1:{port}"}):
            items = self.cam.service_check(store)
            down = next(i for i in items if i["kind"] == "proxy_down")
            self.assertEqual(down["level"], "bad")
            why = "连接被拒绝" if not self.cam.IS_WIN else down["text"].rsplit("：", 1)[-1]  # Windows 上偶尔重试到超时
            self.assertEqual(down["text"], f"代理 127.0.0.1:{port}（系统设置）连不上：{why}")
            self.assertIn(why, ("连接被拒绝", f"超过 {self.cam.PROXY_PROBE_SECS} 秒没有回应"))
            self.assertIn("代理软件", down["advice"])
            self.assertIn("proxy_down", [r["kind"] for r in self.cam.risk_items(self.data())])
            with socket.socket() as srv:
                srv.bind(("127.0.0.1", port))
                srv.listen()
                self.cam.check_region(store, max_age=0)
                self.assertNotIn("proxy_down", [r["kind"] for r in self.cam.risk_items(self.data())])
                items = self.cam.service_check(store)
                self.assertEqual(next(i for i in items if i["kind"] == "proxy_up")["text"], f"代理在运行：127.0.0.1:{port}")
                self.assertFalse([i for i in items if i["kind"] == "proxy_down"])
        # 官方限流、过载：留意，说清楚不是网络或账号的问题
        for code, word in ((429, "官方在限流（HTTP 429"), (529, "官方服务过载（HTTP 529")):
            MockAnthropic.usage_code = code
            items = self.cam.service_check(None)
            api = next(i for i in items if i["kind"] == "api")
            self.assertEqual(api["level"], "warn", code)
            self.assertIn(word, api["text"])
            self.assertIn("不是网络或账号的问题", api["advice"])
            # 关注项：Anthropic 那边的状况，标出来但不扣环境评分；总体结论里单独说
            self.assertTrue(api.get("notice"))
            self.assertEqual(self.cam.risk_points(api), 0)
            self.assertIn("不扣环境评分", api["advice"])
            self.assertIn("Anthropic 那边有状况（只提醒，不扣分）：", items[0]["text"])
            self.assertEqual(items[0]["score"], self.cam.risk_score([i for i in items if i is not api])["score"])
        MockAnthropic.usage_code = 500  # 服务端错误：也是 Anthropic 那边的，以前扣 40 分
        items = self.cam.service_check(None)
        api = next(i for i in items if i["kind"] == "api")
        self.assertEqual((api["level"], api.get("notice"), self.cam.risk_points(api)), ("bad", True, 0))
        self.assertIn("服务端错误（HTTP 500）", api["text"])
        self.assertIn("本机环境这边", items[0]["text"])  # 本机这边没问题：结论是“注意”，不是“异常”
        self.assertEqual((items[0]["level"], items[0]["score"]), ("warn", 100))
        MockAnthropic.usage_code = None
        # 存进 service_status 再回到顶部环境卡时，关注项的标记还在：/api/state 里也是 0 分
        store = self.cam.Store()
        MockAnthropic.usage_code = 529
        self.cam.service_check(store)
        st = self.cam.public_state(store, self.data())
        api = next(r for r in st["risks"] if r["kind"] == "api")
        self.assertEqual((api.get("notice"), api["points"]), (True, 0))
        self.assertEqual(st["risk_score"]["score"], 100)
        self.assertGreater(len(st["risk_rules"]["rules"]), 20)
        MockAnthropic.usage_code = None

    def test_dns_check_tells_real_problems_from_harmless_ones(self):
        """DNS 实测：解析不了又连不上才是问题（扣分）；解析不了但实际连得上（请求走代理）、解析成内网 / 保留地址（被本机的软件接管）只说明。"""
        cam = self.cam
        named = cam.API_BASE.replace("127.0.0.1", "localhost")  # 用域名才有“解析”这回事

        def dns_items(resolve, base=named):
            with mock.patch.object(cam, "API_BASE", base), mock.patch.object(cam, "CLAUDE_WEB_BASE", base), \
                    mock.patch.object(cam, "resolve_host", resolve):
                return [i for i in cam.service_check(None) if i["kind"] == "dns"]

        def fail(host):
            raise OSError("Name or service not known")
        # 正常：写出地址和用了多少毫秒
        [ok] = dns_items(lambda h: ["160.79.104.10"])
        self.assertEqual(ok["level"], "ok")
        self.assertRegex(ok["text"], r"^DNS：localhost → 160\.79\.104\.10（\d+ ms）$")
        # 本机解析不了，但这个域名实际连得上：只说明，不扣分
        [via] = dns_items(fail)
        self.assertEqual((via["level"], cam.risk_points(via)), ("info", 0))
        self.assertIn("本机解析失败（Name or service not known），但 localhost 连得上", via["text"])
        self.assertIn("不扣分", via["advice"])
        # 解析不了、也连不上：异常，扣 20 分
        dead = f"http://localhost:{free_port()}"
        [bad] = dns_items(fail, dead)
        self.assertEqual((bad["level"], cam.risk_points(bad)), ("bad", 20))
        self.assertIn("DNS：localhost 解析失败", bad["text"])
        # 连不上时写明卡在哪一层：解析得出来，但那个端口没人听 → 卡在建 TCP 连接
        with mock.patch.object(cam, "API_BASE", dead), mock.patch.object(cam, "CLAUDE_WEB_BASE", dead), \
                mock.patch.object(cam, "resolve_host", lambda h: ["127.0.0.1"]):
            api = next(i for i in cam.service_check(None) if i["kind"] == "api")
        self.assertEqual(api["level"], "bad")
        self.assertIn("连不上（", api["text"])
        self.assertIn("域名解析得出来，卡在建 TCP 连接这一步（连接被拒绝）", api["text"])
        # 解析也不行：卡在域名解析
        with mock.patch.object(cam, "API_BASE", dead), mock.patch.object(cam, "CLAUDE_WEB_BASE", dead), \
                mock.patch.object(cam, "resolve_host", fail):
            api = next(i for i in cam.service_check(None) if i["kind"] == "api")
        self.assertIn("卡在域名解析这一步：系统解析不出 localhost", api["text"])
        # 解析成了内网 / 保留地址：解析被本机的软件接管了，说明一下
        [fake] = dns_items(lambda h: ["198.18.0.5"])
        self.assertEqual((fake["level"], cam.risk_points(fake)), ("info", 0))
        self.assertIn("是内网 / 保留地址", fake["text"])
        # 地址本身就是 IP（测试里的假服务器）：没有解析这回事，不这么说
        [lit] = dns_items(lambda h: ["127.0.0.1"], cam.API_BASE)
        self.assertEqual(lit["level"], "ok")

    def test_status_page_counts_only_claude_components(self):
        """官方状态页按组件看：别的组件出故障不提醒、不扣分；summary.json 连不上时退回 status.json 的总体状态。"""
        store = self.cam.Store()
        MockAnthropic.status_summary = "other"
        self.cam.check_region(store, max_age=0)
        d = self.data()
        self.assertEqual((d["status_page"]["indicator"], d["status_page"]["components"], d["status_page"]["incidents"]),
                         ("major", [], []))
        self.assertNotIn("status", [r["kind"] for r in self.cam.risk_items(d)])
        items = self.cam.status_summary_items(self.cam.fetch_status_summary())
        self.assertEqual([(i["level"], i["text"]) for i in items],
                         [("ok", "官方状态页：Claude Code、API、claude.ai 都正常（别的服务有故障：Partial System Outage；127.0.0.1）")])
        MockAnthropic.status_indicator = "minor"
        base = os.environ["CAM_API_BASE"]
        with mock.patch.object(self.cam, "STATUS_SUMMARY_URLS", [base + "/summary-down.json"]):
            self.cam.check_region(store, max_age=0)
        d = self.data()
        self.assertNotIn("components", d["status_page"])
        st = next(r for r in self.cam.risk_items(d) if r["kind"] == "status")
        self.assertEqual((st["level"], st["text"]), ("warn", "Anthropic 官方状态页：Degraded Performance（minor）"))

    def test_peer_issuer_direct_and_through_proxy(self):
        """证书是谁签的：直连、经过 http 代理（CONNECT 打通道）都看得到；本机不认的证书也能看到颁发者。只握手，不发请求。"""
        import ssl
        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("没有 openssl 命令，造不了测试证书")
        cert, key = os.path.join(self.tmp, "c.pem"), os.path.join(self.tmp, "k.pem")
        r = subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert, "-days", "1",
                            "-subj", "/O=Fortinet/CN=FortiGate CA"], capture_output=True)
        if r.returncode or not os.path.exists(cert):
            self.skipTest("openssl 造测试证书失败")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        listeners = []

        def listen(handle):
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            s.listen(8)
            listeners.append(s)

            def loop():
                while True:
                    try:
                        c, _ = s.accept()
                    except OSError:
                        return
                    threading.Thread(target=handle, args=(c,), daemon=True).start()
            threading.Thread(target=loop, daemon=True).start()
            return s.getsockname()[1]

        def tls_server(c):
            try:
                with ctx.wrap_socket(c, server_side=True) as t:
                    t.recv(1)
            except OSError:
                pass

        connects = []

        def pump(a, b):
            try:
                while True:
                    chunk = a.recv(4096)
                    if not chunk:
                        break
                    b.sendall(chunk)
            except OSError:
                pass

        def connect_proxy(c):
            with c:
                req = b""
                while b"\r\n\r\n" not in req:
                    chunk = c.recv(1024)
                    if not chunk:
                        return
                    req += chunk
                line = req.split(b"\r\n")[0].decode()
                connects.append(line)
                host, _, p = line.split(" ")[1].rpartition(":")
                with socket.create_connection((host, int(p))) as up:
                    c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    threading.Thread(target=pump, args=(up, c), daemon=True).start()
                    pump(c, up)

        try:
            port = listen(tls_server)
            want = ({"org": "Fortinet", "cn": "FortiGate CA"}, False)
            self.assertEqual(self.cam.peer_issuer("127.0.0.1", port, 5), want)
            pport = listen(connect_proxy)
            with mock.patch.dict(os.environ, {"HTTPS_PROXY": f"http://127.0.0.1:{pport}", "https_proxy": f"http://127.0.0.1:{pport}"}):
                self.assertEqual(self.cam.peer_issuer("127.0.0.1", port, 5), want)
            self.assertTrue(connects and all(c.startswith(f"CONNECT 127.0.0.1:{port} ") for c in connects), connects)
            self.assertIsNone(self.cam.peer_issuer("127.0.0.1", free_port(), 2))  # 连不上
            item = self.cam.tls_issuer_item("api.anthropic.com", *want)
            self.assertEqual(item["kind"], "tls_intercept")
            self.assertIn("NODE_EXTRA_CA_CERTS", item["advice"])
        finally:
            for s in listeners:
                s.close()

    def test_risk_log_records_score_changes(self):
        """环境评分变了记一笔：面板、cam risk 都看得到从几分变到几分、多了哪条；没变不写盘；清除地区记录时一起清。"""
        self._two_accounts()
        store = self.cam.Store()
        self.cam.check_region(store)
        log = self.data()["risk_log"]
        self.assertEqual([(e["score"], e["items"]) for e in log], [(100, [])])  # 第一笔是开始记的时候
        self.assertEqual(log[0]["exit"]["loc"], "US")
        st = self.cam.public_state(store, self.data())
        self.assertEqual(st["risk_log"], {"since": log[0]["at"], "changes": []})
        self.assertTrue(all(r["points"] == 0 for r in st["risks"]))
        code, out = self.run_cam_out("risk")
        self.assertIn("没有扣分的项", out)
        self.assertIn("之后没变过", out)
        # 没变：不多记，也不写盘
        before = os.stat(store.accounts_path).st_mtime_ns
        self.cam.note_risk(store)
        self.assertEqual(os.stat(store.accounts_path).st_mtime_ns, before)
        self.cam.check_region(store, max_age=0)
        self.assertEqual(len(self.data()["risk_log"]), 1)
        # 出口走了 WARP：0 分（正规企业工具），只提示不扣分，不影响评分日志
        MockAnthropic.trace_warp = True
        self.cam.check_region(store, max_age=0)
        d = self.data()
        self.assertEqual([e["score"] for e in d["risk_log"]], [100])
        st = self.cam.public_state(store, d)
        self.assertEqual({r["kind"]: r["points"] for r in st["risks"]}["warp"], 0)
        code, out = self.run_cam_out("risk")
        self.assertNotIn("−0", out)  # warp 是 0 分，不会出现在扣分列表里
        # 诊断报告里也有（warp 0 分不影响评分，所以没有变化记录）
        rep = self.cam.account_diagnostic(store, d, d["accounts"][0]["id"])
        self.assertEqual(len(rep["risk_log"]["changes"]), 0)
        # 没到重测时间、直接用缓存的那条路也记：分数不重测也会变（出口变化的观察期过了、切了账号）
        with store.lock():
            d = store.load()
            d["region"]["warp"] = False
            store.save(d)
        MockAnthropic.calls = []
        self.cam.check_region(store, max_age=3600)
        self.assertFalse([c for c in MockAnthropic.calls if c[1] == "/cdn-cgi/trace"])
        self.assertEqual([e["score"] for e in self.data()["risk_log"]], [100])
        # 后台还没来得及记：界面最前面补一条没有时间的
        d = self.data()
        d["region"]["skew"] = 900
        ch = self.cam.risk_log_view(d)["changes"][0]
        self.assertEqual((ch["at"], ch["prev"], ch["score"], [i["kind"] for i in ch["added"]]), (None, 100, 90, ["clock"]))
        # 面板的“重新检测”（service_check）：出口和服务都测完才记，一次检测只记一笔（出口走了 WARP −5，claude.ai 返回人机验证页 −5）
        MockAnthropic.cloudflare = True
        self.cam.service_check(store)
        log = self.data()["risk_log"]
        self.assertEqual([e["score"] for e in log], [95, 100])
        self.assertIn("web", [i["kind"] for i in log[0]["items"]])
        MockAnthropic.cloudflare = False
        # 最多留 RISK_LOG_KEEP 笔，界面上列最近 RISK_LOG_SHOWN 次
        d = self.data()
        for n in range(self.cam.RISK_LOG_KEEP + 5):
            d["region"]["skew"] = 0 if d["region"].get("skew") else 500
            self.assertTrue(self.cam.note_risk_in(d))
        self.assertEqual(len(d["risk_log"]), self.cam.RISK_LOG_KEEP)
        self.assertEqual(len(self.cam.risk_log_view(d)["changes"]), self.cam.RISK_LOG_SHOWN)
        # 清除地区记录：一起清掉
        self.cam.clear_region_history(store)
        self.assertNotIn("risk_log", self.data())
        self.assertEqual(self.cam.public_state(store, self.data())["risk_log"], {"since": None, "changes": []})

    def test_risk_items_and_reminders(self):
        a_id, b_id = self._two_accounts()  # 当前登录 B
        store = self.cam.Store()
        self.cam.check_region(store)
        # 没有风险时只有两条 info：~/.claude.json 里配着 MCP 服务器 m（只列出来），账号数
        st = self.cam.public_state(store, self.data())
        risks = st["risks"]
        self.assertEqual([r["kind"] for r in risks], ["auto_run", "accounts"])
        self.assertEqual((st["risk_score"]["score"], st["risk_score"]["grade"]), (100, "low"))
        self.assertTrue(all(set(r) == {"kind", "level", "text", "advice", "points"} for r in risks))
        # 出口从 US 变到 HK：不在名单 + 出口变化；当前账号 B 记了两个地区
        MockAnthropic.trace_loc = "HK"
        self.cam.check_region(store, max_age=0)
        d = self.data()
        kinds = {r["kind"]: r for r in self.cam.risk_items(d)}
        self.assertEqual(kinds["region"]["level"], "warn")
        self.assertIn("HK（香港） 不在 Anthropic 支持名单内", kinds["region"]["text"])
        self.assertEqual(kinds["region_change"]["level"], "warn")
        self.assertIn("US（美国） → HK（香港）", kinds["region_change"]["text"])
        self.assertIn("刚刚", kinds["region_change"]["text"])
        self.assertIn("2 个地区使用过：HK（香港）、US（美国）", kinds["account_regions"]["text"])
        self.assertEqual(d["region"]["prev_loc"], "US")
        sc = self.cam.public_state(store, d)["risk_score"]  # 不在名单 60 + 出口变化 15 + 多地区 20 + 时区指向美国 5 → 0 分
        self.assertEqual((sc["score"], sc["grade"]), (0, "high"))
        self.assertIn("不建议", sc["label"])
        # 变化提示在 24 小时内保留，再次检测到同一地区不会丢
        self.cam.check_region(store, max_age=0)
        self.assertEqual(self.data()["region"]["prev_loc"], "US")
        # 时区指向不支持地区而出口在支持地区：warn；指向支持地区：info；一致：不提
        MockAnthropic.trace_loc = "SG"
        self.cam.check_region(store, max_age=0)
        def risks_with(**env):  # 本机设置随出口一起缓存，改了环境变量要重新检测一次
            for k, v in env.items():
                os.environ[k] = v
            self.cam.check_region(store, max_age=0)
            return {r["kind"]: r for r in self.cam.risk_items(self.data())}

        try:
            tz = risks_with(CAM_TEST_TZ="Asia/Hong_Kong=HK")["timezone"]
            self.assertEqual(tz["level"], "warn")
            self.assertIn("Asia/Hong_Kong 指向 HK（香港），与出口地区 SG（新加坡） 不一致", tz["text"])
            self.assertEqual(risks_with(CAM_TEST_TZ="Asia/Tokyo=JP")["timezone"]["level"], "info")
            self.assertNotIn("timezone", risks_with(CAM_TEST_TZ="Asia/Singapore=SG,MY"))
        finally:
            os.environ["CAM_TEST_TZ"] = "America/New_York=US"
        # 系统语言指向不支持地区：warn；指向支持地区：info
        try:
            lc = risks_with(CAM_TEST_LOCALE="zh_CN.UTF-8")["locale"]
            self.assertEqual(lc["level"], "info")  # 语言只代表语言习惯，只作参考
            self.assertEqual(self.cam.risk_score([lc])["score"], 98)
            self.assertIn("zh_CN 指向 CN（中国大陆），与出口地区 SG（新加坡） 不一致", lc["text"])
            self.assertEqual(risks_with(CAM_TEST_LOCALE="ja-JP")["locale"]["level"], "info")
        finally:
            os.environ["CAM_TEST_LOCALE"] = "en_US"
        # DNS 配置不代表实际解析出口：地区不一致仅记录，不扣分；局域网、任播、同国不提
        try:
            self.assertNotIn("dns_resolver", risks_with(CAM_TEST_DNS="192.168.1.1,8.8.8.8"))
            d = risks_with(CAM_TEST_DNS="192.168.1.1,223.5.5.5")["dns_resolver"]
            self.assertEqual(d["level"], "info")
            self.assertEqual(self.cam.risk_score([d])["score"], 100)
            self.assertIn("223.5.5.5（阿里 DNS，CN（中国大陆））与出口地区 SG（新加坡） 不一致", d["text"])
            self.assertEqual(risks_with(CAM_TEST_DNS="168.95.1.1")["dns_resolver"]["level"], "info")
        finally:
            os.environ["CAM_TEST_DNS"] = "192.168.1.1"
            os.environ["CAM_TEST_HOSTS"] = ""  # 不读这台电脑真的 hosts 文件
            os.environ["CAM_TEST_WIFI"] = ""  # 不查这台电脑真的 Wi-Fi
        self.cam.check_region(store, max_age=0)
        # IP 类型：数据库标记为代理 → warn；机房 → warn；手机 → 不提；IPv6 出口和 IPv4 不同 → warn；注册国不同 → info
        MockAnthropic.ipapi_type = "proxy"
        MockAnthropic.trace6_loc = "HK"
        MockAnthropic.rdap_country = "CA"
        self.cam.check_region(store, max_age=0)
        kinds = {r["kind"]: r for r in self.cam.risk_items(self.data())}
        self.assertEqual(kinds["proxy_ip"]["level"], "warn")
        self.assertIn("被数据库标记为VPN 出口", kinds["proxy_ip"]["text"])
        self.assertEqual(kinds["ipv6_mismatch"]["level"], "warn")
        self.assertIn("IPv4 出口在 SG（新加坡），IPv6 出口在 HK（香港）（2001:db8::1）", kinds["ipv6_mismatch"]["text"])
        self.assertEqual(kinds["ip_origin"]["level"], "info")
        self.assertIn("注册在 CA（加拿大），定位在 SG（新加坡）（广播 IP）", kinds["ip_origin"]["text"])
        self.assertEqual(self.data()["region"]["ip_type"], "vpn")
        MockAnthropic.ipapi_type = "mobile"
        MockAnthropic.trace6_loc = None
        MockAnthropic.rdap_country = "SG"
        self.cam.check_region(store, max_age=0)
        kinds = {r["kind"]: r for r in self.cam.risk_items(self.data())}
        self.assertFalse({"proxy_ip", "isp", "ipv6_mismatch", "ip_origin"} & set(kinds))
        items = self.cam.service_check(store)
        self.assertIn("IP 类型：手机网络", next(i for i in items if i["kind"] == "isp")["text"])
        self.assertIn("IPv6：不可用", next(i for i in items if i["kind"] == "ipv6")["text"])
        self.assertEqual(next(i for i in items if i["kind"] == "ip_origin")["level"], "ok")
        self.assertIn("192.168.1.1（局域网 / 本机）", next(i for i in items if i["kind"] == "dns_servers")["text"])
        MockAnthropic.ipapi_type = "residential"
        # 机房出口（数据库标记）+ 两个接口看到的国家不一致；数据源没有标记时按运营商名判断
        MockAnthropic.meta_org = "DigitalOcean, LLC"
        MockAnthropic.meta_country = "CA"
        MockAnthropic.ipapi_type = "hosting"
        self.cam.check_region(store, max_age=0)
        kinds = {r["kind"]: r for r in self.cam.risk_items(self.data())}
        self.assertEqual(kinds["isp"]["level"], "warn")
        self.assertIn("DigitalOcean, LLC（AS7922），是机房 / 云服务器", kinds["isp"]["text"])
        MockAnthropic.ipapi_type = None  # ipapi.is 查询失败 → 退到 ipinfo.io（没有标记）→ 按运营商名判断
        self.cam.check_region(store, max_age=0)
        self.assertIsNone(self.data()["region"]["ip_type"])
        self.assertEqual(self.data()["region"]["meta_source"], "ipinfo.io")
        self.assertEqual({r["kind"]: r for r in self.cam.risk_items(self.data())}["isp"]["level"], "warn")
        MockAnthropic.ipapi_type = "residential"
        self.assertEqual(kinds["region_mismatch"]["level"], "warn")
        self.assertIn("trace 接口看到 SG（新加坡），meta 接口看到 CA（加拿大）", kinds["region_mismatch"]["text"])
        MockAnthropic.meta_org = "Comcast Cable Communications, LLC"
        MockAnthropic.meta_country = None
        # WARP、时钟偏差、官方状态页
        MockAnthropic.trace_warp = True
        MockAnthropic.trace_ts_offset = -600
        MockAnthropic.status_summary = "incident"
        self.cam.check_region(store, max_age=0)
        d = self.data()
        kinds = {r["kind"]: r for r in self.cam.risk_items(d)}
        self.assertEqual(kinds["warp"]["level"], "info")
        self.assertEqual(kinds["clock"]["level"], "warn")
        self.assertIn("+600 秒", kinds["clock"]["text"])
        self.assertEqual(kinds["status"]["level"], "bad")
        self.assertEqual(kinds["status"]["text"],
                         "Anthropic 官方状态页：Claude Code 部分故障；Elevated errors on Claude Code（已找到原因）")
        self.assertEqual(d["status_page"]["indicator"], "major")
        # 服务检查把风险项都列出来，总体结论跟着最严重的走；出口地区只出现一次
        items = self.cam.service_check(store)
        self.assertEqual(items[0]["level"], "bad")
        self.assertIn("Anthropic 官方状态页", items[0]["text"])
        self.assertEqual(items[0]["grade"], "high")
        self.assertLess(items[0]["score"], 70)
        # 评分单独算：中档
        sc = self.cam.risk_score([{"kind": "timezone", "level": "warn"}, {"kind": "clock", "level": "warn"}])
        self.assertEqual((sc["score"], sc["grade"]), (65, "high"))
        sc = self.cam.risk_score([{"kind": "region_change", "level": "warn"}, {"kind": "warp", "level": "info"}])
        self.assertEqual((sc["score"], sc["grade"]), (85, "medium"))
        self.assertEqual(self.cam.risk_score([{"kind": "new_kind", "level": "warn"}])["score"], 90)
        kinds = [i["kind"] for i in items]
        self.assertEqual(kinds.count("region"), 1)
        for k in ("summary", "dns", "region", "isp", "ip_origin", "ipv6", "dns_servers", "api", "web", "proxy", "vpn",
                  "region_change", "warp", "clock", "status", "accounts", "device", "scope"):
            self.assertIn(k, kinds)
        reg = next(i for i in items if i["kind"] == "region")
        self.assertIn("San Jose, California", reg["text"])
        self.assertIn("Comcast", next(i for i in items if i["kind"] == "isp")["text"])
        self.assertEqual(kinds[-1], "scope")
        self.assertIn("不等于一定合规", items[-1]["advice"])
        # 状态恢复后缓存里的状态页记录也清掉
        MockAnthropic.status_summary = "operational"
        MockAnthropic.trace_warp = False
        MockAnthropic.trace_ts_offset = 0
        self.cam.check_region(store, max_age=0)
        self.assertFalse([r for r in self.cam.risk_items(self.data()) if r["kind"] in ("status", "warp", "clock")])
        # 切换接口带上提醒，但照样切；切过去的账号也记了一笔当前地区
        res = self.cam.api_switch(store, "A")
        self.assertTrue(res["changed"])
        self.assertNotIn("region_change", [r["kind"] for r in res["risks"]])  # 切换接口只带 warn / bad
        self.assertIn("account_regions", [r["kind"] for r in res["risks"]])
        change = next(r for r in self.cam.risk_items(self.data()) if r["kind"] == "region_change")
        self.assertEqual(change["level"], "info")  # 面板仍保留网络变化记录
        self.assertEqual(self.data()["active"]["claude_code"], a_id)
        a = next(x for x in self.data()["accounts"] if x["id"] == a_id)
        self.assertEqual(a["regions"][0]["loc"], "SG")
        # 运营商信息的几种来源格式
        self.assertEqual(self.cam.parse_exit_meta({"org": "AS7922 Comcast Cable", "city": "Denver", "country": "us"}),
                         {"asn": 7922, "org": "Comcast Cable", "city": "Denver", "meta_loc": "US", "ip_type": None, "reg_loc": None})
        self.assertEqual(self.cam.parse_exit_meta({"asn": 14061, "asOrganization": "DigitalOcean, LLC", "country": "SG"})["asn"], 14061)
        self.assertIsNone(self.cam.parse_exit_meta({"ip": "1.2.3.4"}))
        self.assertIsNone(self.cam.parse_exit_meta({"status": "fail", "message": "quota"}))
        m = self.cam.parse_exit_meta({"status": "success", "countryCode": "HK", "city": "Hong Kong", "regionName": "",
                                      "isp": "Choopa", "as": "AS20473 The Constant Company", "hosting": True, "proxy": False, "mobile": False})
        self.assertEqual((m["asn"], m["org"], m["meta_loc"], m["ip_type"], m["city"]), (20473, "Choopa", "HK", "hosting", "Hong Kong"))
        m = self.cam.parse_exit_meta({"ip": "1.2.3.4", "is_tor": True, "is_vpn": False, "is_datacenter": True,
                                      "asn": {"asn": 4134, "org": "Chinanet", "country": "cn"}, "company": {"name": "Chinanet", "type": "isp"},
                                      "location": {"country_code": "SG", "city": "Singapore", "state": "Central"}})
        self.assertEqual((m["asn"], m["org"], m["meta_loc"], m["ip_type"], m["reg_loc"], m["city"]),
                         (4134, "Chinanet", "SG", "tor", "CN", "Singapore, Central"))
        # DNS 服务器分类
        os.environ["CAM_TEST_DNS"] = "10.0.0.1,8.8.8.8,223.5.5.5,fe80::1%en0,1.2.3.4"
        try:
            dns = self.cam.system_dns_servers()
        finally:
            os.environ["CAM_TEST_DNS"] = "192.168.1.1"
            os.environ["CAM_TEST_HOSTS"] = ""  # 不读这台电脑真的 hosts 文件
            os.environ["CAM_TEST_WIFI"] = ""  # 不查这台电脑真的 Wi-Fi
        self.assertEqual([(d["ip"], d["private"], d["name"], d["country"]) for d in dns],
                         [("10.0.0.1", True, None, None), ("8.8.8.8", False, "Google", None), ("223.5.5.5", False, "阿里 DNS", "CN"),
                          ("fe80::1", True, None, None), ("1.2.3.4", False, None, None)])
        # VPN / 隧道判断
        self.assertTrue(self.cam.tunnel_kind("utun4"))
        self.assertTrue(self.cam.tunnel_kind("Ethernet 2", "TAP-Windows Adapter V9"))
        self.assertIsNone(self.cam.tunnel_kind("en0", "Apple Ethernet"))
        os.environ["CAM_TEST_ROUTE_IF"] = "wg0"
        try:
            v = next(i for i in self.cam.service_check(None) if i["kind"] == "vpn")
            self.assertEqual(v["level"], "info")
            self.assertIn("wg0", v["text"])
        finally:
            os.environ["CAM_TEST_ROUTE_IF"] = ""

    def test_ip_lookup_sources_and_privacy(self):
        a_id, b_id = self._two_accounts()
        store = self.cam.Store()
        hits = lambda prefix: [c[1] for c in MockAnthropic.calls if c[1].startswith(prefix)]
        # 默认：ipapi.is（带 key，有类型标记），不碰 ip-api.com
        MockAnthropic.calls = []
        self.cam.check_region(store, max_age=0)
        reg = self.data()["region"]
        self.assertEqual((reg["meta_source"], reg["ip_type"], reg["lookup_mode"]), ("ipapi.is", "residential", "auto"))
        self.assertEqual(hits("/ipapiis"), ["/ipapiis?key=test-key"])
        self.assertFalse([p for p in hits("/ipapi") if not p.startswith("/ipapiis")])
        self.assertFalse(hits("/rdap/"))  # 带 key 的 ipapi.is 自己给注册国
        self.assertIn("（数据：ipapi.is）", next(i for i in self.cam.service_check(store) if i["kind"] == "isp")["text"])
        # 没配 key：ipapi.is 简版，没有类型标记，另查 RDAP 拿注册国
        os.environ["CAM_IPAPI_IS_KEY"] = ""
        try:
            MockAnthropic.calls = []
            self.cam.check_region(store, max_age=0)
            reg = self.data()["region"]
            self.assertEqual((reg["meta_source"], reg["ip_type"], reg["org"], reg["asn"]),
                             ("ipapi.is", None, "Comcast Cable Communications, LLC", 7922))
            self.assertEqual(hits("/ipapiis"), ["/ipapiis"])
            self.assertEqual(len(hits("/rdap/")), 1)
            # 保存的 key 生效，且不写进 accounts.json
            pv = self.cam.save_privacy(store, {"ipapi_key": "saved-key", "ipinfo_token": "tok"})
            self.assertTrue(pv["has_ipapi_key"] and pv["has_ipinfo_token"])
            self.assertNotIn("saved-key", open(store.accounts_path, encoding="utf-8").read())
            self.assertIsNone(self.data()["region"].get("meta_at"))  # 换了 key，缓存的运营商信息作废
            MockAnthropic.calls = []
            self.cam.check_region(store, max_age=0)
            self.assertEqual(hits("/ipapiis"), ["/ipapiis?key=saved-key"])
            self.assertFalse(self.cam.save_privacy(store, {"ipapi_key": ""})["has_ipapi_key"])
        finally:
            os.environ["CAM_IPAPI_IS_KEY"] = "test-key"
        # ip-api 模式：先问 ip-api.com
        pv = self.cam.save_privacy(store, {"ip_lookup": "ip-api"})
        self.assertEqual(pv["ip_lookup"], "ip-api")
        self.assertTrue(any("ip-api.com" in s["name"] and s["warn"] for s in pv["sources"]))
        self.cam.check_region(store, max_age=0)
        self.assertEqual(self.data()["region"]["meta_source"], "ip-api.com")
        # 关闭：只问 claude.ai 和状态页
        pv = self.cam.save_privacy(store, {"ip_lookup": "off"})
        self.assertEqual([s["name"] for s in pv["sources"]], ["claude.ai/cdn-cgi/trace", "status.claude.com"])
        self.assertEqual({s["group"] for s in pv["sources"]}, {"anthropic"})
        self.assertEqual([m["title"] for m in pv["modes"]], ["自动（推荐）", "加上 ip-api.com", "关闭"])
        MockAnthropic.calls = []
        self.cam.check_region(store, max_age=0)
        self.assertEqual(sorted({c[1] for c in MockAnthropic.calls}), ["/cdn-cgi/trace", "/summary.json"])
        reg = self.data()["region"]
        self.assertEqual((reg["loc"], reg["lookup_mode"], reg["org"], reg["ip_type"]), ("US", "off", None, None))
        items = self.cam.service_check(store)
        self.assertIn("外部 IP 查询已关闭", next(i for i in items if i["kind"] == "isp")["text"])
        self.assertFalse([i for i in items if i["kind"] in ("ipv6", "ip_origin")])
        self.assertEqual(self.cam.public_state(store, self.data())["region"]["lookup_mode"], "off")
        with self.assertRaises(self.cam.CamError):
            self.cam.save_privacy(store, {"ip_lookup": "everything"})
        self.cam.save_privacy(store, {"ip_lookup": "auto"})
        # 清除地区记录
        self.cam.check_region(store, max_age=0)
        self.assertTrue(any(a.get("regions") for a in self.data()["accounts"]))
        d = store.load()
        d["accounts"][0]["region_moves"] = [{"at": "2026-12-01T00:00:00+00:00", "from": "SG", "to": "US"}]
        store.save(d)
        pv = self.cam.clear_region_history(store)
        self.assertEqual(pv["history"], {"accounts": 0, "checked_at": None})
        self.assertFalse(any(a.get("regions") or a.get("region_moves") for a in self.data()["accounts"]))  # 换地区的记录一起清
        self.assertNotIn("region", self.data())
        # 命令行
        self.assertEqual(self.run_cam("risk", "--ip-lookup", "off"), 0)
        self.assertEqual(self.cam.privacy_view(store)["ip_lookup"], "off")
        self.assertEqual(self.run_cam("risk", "--ip-lookup", "auto", "--clear-history"), 0)
        self.assertEqual(self.cam.privacy_view(store)["ip_lookup"], "auto")

    def test_meta_cached_while_exit_ip_unchanged(self):
        self._two_accounts()
        store = self.cam.Store()
        old_ttl = self.cam.META_TTL
        self.cam.META_TTL = 86400
        try:
            MockAnthropic.calls = []
            self.cam.check_region(store, max_age=0)
            self.cam.check_region(store, max_age=0)
            self.assertEqual(len([c for c in MockAnthropic.calls if c[1].startswith("/ipapiis")]), 1)
            self.assertEqual(self.data()["region"]["org"], "Comcast Cable Communications, LLC")
            MockAnthropic.trace_ip = "5.6.7.8"  # 出口 IP 变了才重查
            self.cam.check_region(store, max_age=0)
            self.assertEqual(len([c for c in MockAnthropic.calls if c[1].startswith("/ipapiis")]), 2)
        finally:
            self.cam.META_TTL = old_ttl

    def test_stale_environment_results_are_labelled(self):
        """后台没在跑时环境检测结果会很旧：从那次结果算出来的提示标上是多久以前测的，旧的官方故障不再提，并说怎么重新检测。"""
        self._two_accounts()
        store = self.cam.Store()

        def put(checked_at, sp_at="same"):
            with store.lock():
                d = store.load()
                d["region"] = {"loc": "US", "ip": "1.2.3.4", "org": "Amazon.com, Inc.", "asn": 16509, "ip_type": "hosting", "skew": 300,
                               "warp": False, "checked_at": checked_at,
                               "env": {"tz": "America/New_York", "tz_cc": ["US"], "locale": None, "locale_cc": None, "dns": [],
                                       "proxy": ["HTTPS_PROXY=http://127.0.0.1:7890"], "tunnel": None}}
                d["status_page"] = {"indicator": "major", "description": "Partial System Outage"}
                if sp_at:
                    d["status_page"]["checked_at"] = checked_at if sp_at == "same" else sp_at
                store.save(d)
            return self.data()

        def kinds(items):
            return [r["kind"] for r in items]

        ago = lambda **kw: (dt.datetime.now(dt.timezone.utc) - dt.timedelta(**kw)).replace(microsecond=0).isoformat()
        # 刚测的：原样，官方故障照常提
        fresh = self.cam.risk_items(put(self.cam.now_iso()))
        self.assertEqual(kinds(fresh), ["proxy", "isp", "clock", "status", "accounts"])
        self.assertFalse([r for r in fresh if "检测的）" in r["text"]])
        self.assertEqual(self.cam.risk_score(fresh)["score"], 100 - 0 - 10 - 10)  # proxy 0分、isp 10分、clock 10分；官方故障只提醒不扣分
        status = next(r for r in fresh if r["kind"] == "status")
        self.assertEqual((status["level"], self.cam.risk_points(status)), ("bad", 0))
        self.assertIn("不扣环境评分", status["advice"])
        # 两天前测的：每条标出来，两天前的故障不算，多一条 env_stale；分数没变（故障本来就不扣分）
        old = self.cam.risk_items(put(ago(days=2)))
        self.assertEqual(kinds(old), ["proxy", "isp", "clock", "accounts", "env_stale"])
        by = {r["kind"]: r for r in old}
        for k in ("proxy", "isp", "clock"):
            self.assertTrue(by[k]["text"].endswith("（2 天前检测的）"), by[k]["text"])
        self.assertNotIn("检测的）", by["accounts"]["text"])
        self.assertEqual((by["env_stale"]["level"], by["env_stale"]["text"]),
                         ("info", "环境检测结果是 2 天前的，出口、代理、时区这些可能已经变了"))
        self.assertIn("cam doctor", by["env_stale"]["advice"])
        self.assertEqual(self.cam.risk_score(old)["score"], 100 - 0 - 10 - 10)
        # 调用方自己说了是多久前的（离线体检）：不标、不加 env_stale，旧故障同样不提
        plain = self.cam.risk_items(self.data(), note_age=False)
        self.assertEqual(kinds(plain), ["proxy", "isp", "clock", "accounts"])
        self.assertFalse([r for r in plain if "检测的）" in r["text"]])
        # 旧版的状态页没单独记时间：按出口那次检测的时间算
        self.assertIn("status", kinds(self.cam.risk_items(put(self.cam.now_iso(), sp_at=None))))
        self.assertNotIn("status", kinds(self.cam.risk_items(put(ago(hours=3), sp_at=None))))
        # 出口刚测过、状态页是更早那次的（不该出现，出现了也不提旧故障）
        self.assertNotIn("status", kinds(self.cam.risk_items(put(self.cam.now_iso(), sp_at=ago(hours=2)))))
        # 一小时以内不算旧
        self.assertNotIn("env_stale", kinds(self.cam.risk_items(put(ago(minutes=50)))))
        # cam status / cam risk / 切换时的提醒都带上时间；离线体检开头说一次，下面每条不重复
        put(ago(days=2))

        def printed(*args):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.run_cam(*args)
            return buf.getvalue()

        out = printed("ls")
        self.assertIn("（2 天前检测的）", out)
        self.assertIn("（2 天前检测；cam doctor 实测并查看完整的服务检查）", out)
        out = printed("risk")
        self.assertIn("当前（2 天前检测）：", out)
        self.assertIn("重新检测：运行 cam doctor", out)
        res = self.cam.checkup_service(store, offline=True)
        self.assertIn("（2 天前）", res[0]["text"])
        self.assertFalse([i for i in res if "检测的）" in i["text"] or i.get("kind") == "env_stale"])
        self.assertIn("isp", [i.get("kind") for i in res])
        # 启动 claude 前的快速检测把出口换成刚测的：不再标旧
        d2 = self.cam.with_quick_region(self.data(), {"loc": "US", "ip": "1.2.3.4", "colo": "SJC", "ms": 10, "warp": False, "skew": 0})
        self.assertFalse([r for r in self.cam.risk_items(d2) if "检测的）" in r["text"] or r["kind"] == "env_stale"])

    def test_background_error_is_not_wiped_by_the_same_round(self):
        """后台一轮里环境检测（或更前面的步骤）出了错，后面刷新用量成功也不把这条错误清掉；下一次整轮都没出错才清。"""
        self._two_accounts()
        store = self.cam.Store()
        MockAnthropic.tokens = {"at-B1": {"u5": 1.0, "u7": 1.0, "email": "b@x.com", "plan": "max"}}
        st, told = {}, []
        tell = lambda title, body: told.append(title)
        with mock.patch.object(self.cam, "check_region", side_effect=OSError("boom")):
            self.cam.background_round(store, st, 10, tell)
        self.assertEqual(st.get("last_error"), "环境检测：boom")
        self.assertTrue((self.data()["accounts"][1].get("usage") or {}).get("five_hour"))  # 用量照样刷新了
        # 没到刷新时间的轮次不动它
        self.cam.background_round(store, st, 10, tell)
        self.assertEqual(st.get("last_error"), "环境检测：boom")
        # 下一次刷新整轮没出错：清掉
        st["last_refresh"] = 0
        self.cam.background_round(store, st, 10, tell)
        self.assertNotIn("last_error", st)
        # 更前面的步骤（时间规则）出错，同一轮刷新成功：也留着
        st["last_refresh"] = 0
        with mock.patch.object(self.cam, "apply_time_rules", side_effect=self.cam.CamError("规则坏了")):
            self.cam.background_round(store, st, 10, tell)
        self.assertEqual(st.get("last_error"), "时间规则：规则坏了")
        # 刷新用量自己出错：记的是它
        st["last_refresh"] = 0
        with mock.patch.object(self.cam, "refresh_usage", side_effect=self.cam.CamError("读不了")):
            self.cam.background_round(store, st, 10, tell)
        self.assertEqual(st.get("last_error"), "刷新用量：读不了")

    def test_quick_region_for_launch(self):
        self._two_accounts()
        store = self.cam.Store()
        self.assertFalse(self.cam.spawn_background_check())  # 测试里关掉了后台进程
        MockAnthropic.trace_loc = "HK"
        self.cam.check_region(store, max_age=0)
        with store.lock():
            d = store.load()
            d["region"]["checked_at"] = "2020-01-01T00:00:00+00:00"  # 很久以前查的
            store.save(d)
        MockAnthropic.trace_loc, MockAnthropic.trace_ip = "US", "5.6.7.8"
        q = self.cam.quick_trace(3)
        self.assertEqual((q["loc"], q["ip"]), ("US", "5.6.7.8"))
        d2 = self.cam.with_quick_region(self.data(), q)
        self.assertEqual((d2["region"]["loc"], d2["region"]["prev_loc"]), ("US", "HK"))
        self.assertNotIn("org", d2["region"])  # 出口 IP 变了，旧运营商信息不再适用
        self.assertEqual(self.data()["region"]["loc"], "HK")  # 只是副本，不保存
        self.assertIn("region_change", [r["kind"] for r in self.cam.risk_items(d2)])
        MockAnthropic.calls = []
        self.cam.risk_prompt_before_launch(store, ask=lambda _: "y", interactive=True)
        self.assertEqual([c[1] for c in MockAnthropic.calls], ["/cdn-cgi/trace"])
        # 后台进程的入口会做完整检测并保存
        self.cam.background_region_check(store)
        self.assertEqual(self.data()["region"]["ip"], "5.6.7.8")

    def test_ssl_fallback_and_consistent_scores(self):
        import ssl
        # python.org 版 Python 没带根证书：默认一张都没加载到时，改用系统自带的证书文件，照常校验
        real = (ssl.create_default_context, ssl.get_default_verify_paths, self.cam.CA_FALLBACKS)
        bundle = next((f for f in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem", "/etc/pki/tls/certs/ca-bundle.crt")
                       if os.path.isfile(f)), None)
        if bundle:
            empty = os.path.join(self.tmp, "no-such-dir")
            try:
                ssl.create_default_context = lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ssl.get_default_verify_paths = lambda: real[1]()._replace(capath=empty, cafile=None)
                self.cam.CA_FALLBACKS = ("/nonexistent/cert.pem", bundle)
                env = {k: v for k, v in os.environ.items() if k != "SSL_CERT_FILE"}
                with mock.patch.dict(os.environ, env, clear=True), mock.patch.dict(sys.modules, {"certifi": None}):
                    ctx, used = self.cam.make_ssl_context()  # 没有 certifi：用系统证书文件
                self.assertEqual(used, bundle)
                self.assertGreater(ctx.cert_store_stats()["x509_ca"], 0)
                fake = type(sys)("certifi")
                fake.where = lambda: bundle
                self.cam.CA_FALLBACKS = ("/nonexistent/cert.pem",)
                with mock.patch.dict(os.environ, env, clear=True), mock.patch.dict(sys.modules, {"certifi": fake}):
                    ctx, used = self.cam.make_ssl_context()  # 装了 certifi：优先用它
                self.assertEqual(used, bundle)
                with mock.patch.dict(os.environ, dict(env, SSL_CERT_FILE=bundle), clear=True), \
                        mock.patch.dict(sys.modules, {"certifi": None}):
                    self.assertEqual(self.cam.make_ssl_context()[1], bundle)  # SSL_CERT_FILE 最优先
            finally:
                ssl.create_default_context, ssl.get_default_verify_paths, self.cam.CA_FALLBACKS = real
        self.assertTrue(self.cam.is_cert_error("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"))
        # 出口查不到：顶部分数不再是 100，并单独扣分（不按“不在名单”扣 60）
        self._two_accounts()
        store = self.cam.Store()
        with store.lock():
            d = store.load()
            d["region"] = {"loc": None, "checked_at": self.cam.now_iso()}
            store.save(d)
        risks = self.cam.risk_items(self.data())
        self.assertIn("region_unknown", [r["kind"] for r in risks])
        self.assertEqual(self.cam.risk_score(risks)["score"], 70)
        # 服务检测发现 api / claude.ai 连不上：记下来，顶部分数和服务检测一致
        MockAnthropic.tokens = {"at-B1": {"u5": 1.0, "u7": 1.0, "email": "b@x.com", "plan": "max"}}  # 当前登录可用
        MockAnthropic.cloudflare = True  # claude.ai 返回人机验证页 → web warn
        items = self.cam.service_check(store)
        ss = self.data().get("service_status") or {}
        self.assertEqual([i["kind"] for i in ss.get("items", [])], ["web"])
        self.assertIn("web", [r["kind"] for r in self.cam.risk_items(self.data())])
        self.assertEqual(self.cam.risk_score(self.cam.risk_items(self.data()))["score"], items[0]["score"])
        # 后台连上 claude.ai 的 trace 证明不了人机验证已经没了：这条留着，顶部分数仍和服务检测一致
        self.cam.check_region(store, max_age=0)
        self.assertEqual([i["kind"] for i in self.data()["service_status"]["items"]], ["web"])
        self.assertEqual(self.cam.risk_score(self.cam.risk_items(self.data()))["score"], items[0]["score"])
        # 下一次服务检测发现已经好了，才清掉
        MockAnthropic.cloudflare = False
        self.cam.service_check(store)
        self.assertNotIn("service_status", self.data())
        self.assertEqual(self.cam.risk_score(self.cam.risk_items(self.data()))["score"], 100)
        # “连不上”这一类，后台连上 claude.ai 就能证明好了，直接清掉
        with store.lock():
            d = store.load()
            d["service_status"] = {"checked_at": self.cam.now_iso(), "items": [
                {"kind": "web", "level": "bad", "text": "claude.ai：连不上（网络错误）", "advice": ""},
                {"kind": "dns", "level": "bad", "text": "DNS：claude.ai 解析失败", "advice": ""},
                {"kind": "api", "level": "bad", "text": "api.anthropic.com：连不上", "advice": ""}]}
            store.save(d)
        self.cam.check_region(store, max_age=0)
        self.assertEqual([i["kind"] for i in self.data()["service_status"]["items"]], ["api"])

    def test_failed_check_keeps_last_good_result(self):
        """环境检测这次没连上：上次查到的出口留着不动，只记一笔“最近一次没连上”；那份结果旧了才按查不到提醒。"""
        import datetime as dt
        self._two_accounts()
        store = self.cam.Store()
        MockAnthropic.tokens = {"at-B1": {"u5": 1.0, "u7": 1.0, "email": "b@x.com", "plan": "max"}}
        both = ("/cdn-cgi/trace", "/cf/cdn-cgi/trace")
        score = lambda: self.cam.risk_score(self.cam.risk_items(self.data()))["score"]
        kinds = lambda items: [i["kind"] for i in items]
        self.cam.check_region(store, max_age=0)
        good = self.data()["region"]
        self.assertEqual((good["loc"], good["ip"], good["net"], good.get("failed_at")), ("US", "1.2.3.4", "net-a", None))
        self.assertEqual(score(), 100)
        # claude.ai 和 Cloudflare 的 trace 都答不上来
        MockAnthropic.down = both
        MockAnthropic.calls = []
        view = self.cam.check_region(store, max_age=0)
        self.assertTrue(set(both) <= {c[1] for c in MockAnthropic.calls})  # 两边都问过
        reg = self.data()["region"]
        for k in ("loc", "ip", "colo", "org", "ip_type", "checked_at", "net", "meta_at"):
            self.assertEqual(reg.get(k), good.get(k), k)
        self.assertTrue(reg["failed_at"])
        self.assertEqual(reg["fail_count"], 1)
        self.assertTrue(reg["env_at"])  # 本机设置不用联网，照常更新
        self.assertEqual((view["loc"], view["status"], view["fail_count"], view["failed_at"]),
                         ("US", "supported", 1, reg["failed_at"]))
        self.assertEqual(self.cam.public_state(store, self.data())["region"]["fail_count"], 1)
        risks = self.cam.risk_items(self.data())
        fail = [r for r in risks if r["kind"] == "env_failed"]
        self.assertEqual(len(fail), 1)
        self.assertEqual(fail[0]["level"], "info")
        self.assertIn("最近一次环境检测没连上", fail[0]["text"])
        self.assertNotIn("region_unknown", kinds(risks))
        self.assertEqual(self.cam.risk_score(risks)["score"], 100)  # 上次的结果还新：只说一声，不扣分
        # 刚失败过：定时的那种检测一分钟内不重试；手动的（max_age=0）马上重试
        MockAnthropic.calls = []
        self.cam.check_region(store)
        self.assertEqual(MockAnthropic.calls, [])
        self.cam.check_region(store, max_age=0)
        self.assertEqual(self.data()["region"]["fail_count"], 2)
        # 服务检测：出口那行说明是上次查到的，同一条提示，分数和顶部一致；总体结论不说“出口在支持名单内”
        items = self.cam.service_check(store)
        row = next(i for i in items if i["kind"] == "region")
        self.assertEqual(row["level"], "ok")
        self.assertIn("这次没连上", row["text"])
        self.assertEqual(kinds(items).count("env_failed"), 1)
        self.assertEqual(items[0]["score"], score())
        self.assertIn("这次没测到出口地区", items[0]["text"])
        self.assertNotIn("出口地区在支持名单内", items[0]["text"])
        self.assertEqual(self.data()["region"]["fail_count"], 3)

        def backdate(hours):
            with store.lock():
                d = store.load()
                d["region"]["checked_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).replace(microsecond=0).isoformat()
                store.save(d)

        # 上次查到的已经是两小时前的：出口现在在哪说不准，按“查不到”提醒并扣分，不再另报一条“结果旧了”
        backdate(2)
        risks = self.cam.risk_items(self.data())
        self.assertEqual(kinds(risks).count("region_unknown"), 1)
        self.assertNotIn("env_failed", kinds(risks))
        self.assertNotIn("env_stale", kinds(risks))
        unknown = next(r for r in risks if r["kind"] == "region_unknown")
        self.assertIn("连续 3 次检测都没连上", unknown["text"])
        self.assertIn("上一次查到是", unknown["text"])
        self.assertEqual(self.cam.risk_score(risks)["score"], 70)
        items = self.cam.service_check(store)
        self.assertEqual(kinds(items).count("region_unknown"), 1)
        self.assertNotIn("env_stale", kinds(items))
        self.assertEqual((items[0]["score"], score()), (70, 70))
        # 上次查到的出口不在支持名单：“不在名单”那条已经扣过分，没连上只说一声，不叠一条“查不到”
        with store.lock():
            d = store.load()
            d["region"]["loc"] = "CN"
            store.save(d)
        risks = self.cam.risk_items(self.data())
        self.assertEqual((kinds(risks).count("region"), kinds(risks).count("env_failed")), (1, 1))
        self.assertNotIn("region_unknown", kinds(risks))
        self.assertEqual(next(r for r in risks if r["kind"] == "env_failed")["level"], "info")
        # 连上了：失败记录清掉，换成新查到的
        MockAnthropic.down = ()
        self.cam.check_region(store, max_age=0)
        reg = self.data()["region"]
        self.assertEqual((reg["loc"], reg["prev_loc"]), ("US", "CN"))
        self.assertNotIn("failed_at", reg)
        self.assertNotIn("fail_count", reg)
        self.assertEqual(self.cam.public_state(store, self.data())["region"]["fail_count"], 0)
        self.assertNotIn("env_failed", kinds(self.cam.risk_items(self.data())))
        # 从来没查到过的：还是记成查不到
        with store.lock():
            d = store.load()
            d.pop("region")
            store.save(d)
        MockAnthropic.down = both
        self.cam.check_region(store, max_age=0)
        reg = self.data()["region"]
        self.assertIsNone(reg["loc"])
        self.assertEqual(reg["fail_count"], 1)
        risks = self.cam.risk_items(self.data())
        self.assertEqual(kinds(risks).count("region_unknown"), 1)
        self.assertIn("出口地区查不到", next(r for r in risks if r["kind"] == "region_unknown")["text"])
        self.assertEqual(self.cam.risk_score(risks)["score"], 70)

    def test_exit_trace_asks_cloudflare_when_claude_ai_is_slow(self):
        """claude.ai 的 trace 两秒没回音（这里调成 0.2 秒）或者答不上来：同时问 Cloudflare，谁先给出结果用谁的。"""
        paths = lambda: [c[1] for c in MockAnthropic.calls]

        def timed(fn):
            t0 = time.monotonic()
            return fn(), time.monotonic() - t0

        with mock.patch.object(self.cam, "TRACE_HEDGE_SECS", 0.2):
            # 正常：只问 claude.ai
            got = self.cam.exit_trace(3)
            self.assertEqual((got["loc"], got["colo"]), ("US", "SJC"))
            self.assertEqual(paths(), ["/cdn-cgi/trace"])
            # claude.ai 卡住：0.2 秒后同时问 Cloudflare，用它的结果，不等满 3 秒
            MockAnthropic.calls = []
            MockAnthropic.slow = {"/cdn-cgi/trace": 30}
            got, took = timed(lambda: self.cam.exit_trace(3))
            self.assertEqual((got["loc"], got["colo"]), ("US", "LAX"))
            self.assertLess(took, 2)
            self.assertEqual(paths(), ["/cdn-cgi/trace", "/cf/cdn-cgi/trace"])
            self.drain()
            # 设置里关了外部查询（fallback=False）：只问 claude.ai，到时限返回 None
            MockAnthropic.calls = []
            MockAnthropic.slow = {"/cdn-cgi/trace": 30}
            got, took = timed(lambda: self.cam.exit_trace(0.6, fallback=False))
            self.assertIsNone(got)
            self.assertLess(took, 2)
            self.assertEqual(paths(), ["/cdn-cgi/trace"])
            self.drain()
            # 两边都卡住：等到时限返回 None，不会更久
            MockAnthropic.calls = []
            MockAnthropic.slow = {"/cdn-cgi/trace": 30, "/cf/cdn-cgi/trace": 30}
            got, took = timed(lambda: self.cam.exit_trace(0.8))
            self.assertIsNone(got)
            self.assertGreaterEqual(took, 0.7)
            self.assertLess(took, 2.5)
            self.assertEqual(sorted(paths()), ["/cdn-cgi/trace", "/cf/cdn-cgi/trace"])
            self.drain()
        with mock.patch.object(self.cam, "TRACE_HEDGE_SECS", 5):
            # claude.ai 一下就答不上来（503）：不等那 5 秒，马上问 Cloudflare
            MockAnthropic.calls = []
            MockAnthropic.down = ("/cdn-cgi/trace",)
            got, took = timed(lambda: self.cam.exit_trace(6))
            self.assertEqual(got["colo"], "LAX")
            self.assertLess(took, 2)
            # 两边都答不上来：马上返回 None
            MockAnthropic.down = ("/cdn-cgi/trace", "/cf/cdn-cgi/trace")
            got, took = timed(lambda: self.cam.exit_trace(6))
            self.assertIsNone(got)
            self.assertLess(took, 2)
            # 启动 claude 前的快速检测只问 claude.ai，不问别家
            MockAnthropic.calls = []
            self.assertIsNone(self.cam.quick_trace(3))
            self.assertEqual(paths(), ["/cdn-cgi/trace"])

    def test_stuck_third_parties_do_not_hold_up_the_exit_check(self):
        """查运营商、注册国、IPv4 / IPv6 出口的第三方接口卡住：到时限当作查不到，出口地区照样记下来，不算检测失败。"""
        self._two_accounts()
        store = self.cam.Store()
        MockAnthropic.slow = dict.fromkeys(("/ipapiis", "/ipinfo", "/ipapi", "/meta", "/rdap", "/trace4", "/trace6"), 30)
        with mock.patch.object(self.cam, "META_BUDGET_SECS", 0.6), mock.patch.object(self.cam, "META_SOURCE_TIMEOUT", 0.25):
            t0 = time.monotonic()
            self.cam.check_region(store, max_age=0)
            took = time.monotonic() - t0
        self.assertLess(took, 3)
        reg = self.data()["region"]
        self.assertEqual((reg["loc"], reg["ip"], reg.get("org"), reg.get("v4_loc"), reg.get("failed_at")),
                         ("US", "1.2.3.4", None, None, None))
        self.assertIsNone(reg.get("meta_at"))  # 运营商没查到：不缓存，下次重查
        paths = [c[1] for c in MockAnthropic.calls]
        self.assertEqual(len([p for p in paths if p.startswith("/ipapiis")]), 1)
        self.assertNotIn("/meta", paths)  # 前两个数据源把时限用完了，后面的不再问
        self.assertEqual(self.cam.risk_score(self.cam.risk_items(self.data()))["score"], 100)
        self.drain()
        # 接口恢复后下一次就补上
        self.cam.check_region(store, max_age=0)
        reg = self.data()["region"]
        self.assertEqual((reg["org"], reg["v4_loc"]), ("Comcast Cable Communications, LLC", "US"))

    def test_run_parallel_budget_and_limits(self):
        rp = self.cam.run_parallel
        stop = threading.Event()
        self.addCleanup(stop.set)
        stuck = lambda: stop.wait(30)
        self.assertEqual(rp({"a": lambda: 1, "b": lambda: "x"}, 2), {"a": 1, "b": "x"})
        self.assertEqual(rp({}, 2), {})
        # 到了总时限还没做完的那件是 None，不接着等
        t0 = time.monotonic()
        self.assertEqual(rp({"fast": lambda: 1, "stuck": stuck}, 0.3), {"fast": 1, "stuck": None})
        self.assertLess(time.monotonic() - t0, 2)
        # 某一件有自己更短的时限：别的都做完了就只等它到那个时限
        t0 = time.monotonic()
        self.assertEqual(rp({"fast": lambda: 1, "stuck": stuck}, 20, {"stuck": 0.2}), {"fast": 1, "stuck": None})
        self.assertLess(time.monotonic() - t0, 2)
        # 它的时限不影响别的：慢一点但在总时限内的照样等到
        self.assertEqual(rp({"slowish": lambda: time.sleep(0.3) or "done", "stuck": stuck}, 5, {"stuck": 0.1}),
                         {"slowish": "done", "stuck": None})
        # 哪件抛了错原样抛出
        with self.assertRaises(ZeroDivisionError):
            rp({"ok": lambda: 1, "boom": lambda: 1 // 0}, 2)

    def test_background_rechecks_on_network_change_and_retries_failures(self):
        """两次定时检测之间：本机换了网络马上补测一次；上次没连上的过一分钟重试，再失败间隔翻倍。"""
        import datetime as dt
        self._two_accounts()
        store = self.cam.Store()
        MockAnthropic.tokens = {"at-B1": {"u5": 1.0, "u7": 1.0, "email": "b@x.com", "plan": "max"}}
        st, told = {}, []
        tell = lambda title, body: told.append(title)

        def traces_in_round(refresh_min=10):
            MockAnthropic.calls = []
            self.cam.background_round(store, st, refresh_min, tell)
            return len([c for c in MockAnthropic.calls if c[1] == "/cdn-cgi/trace"])

        self.assertEqual(traces_in_round(), 1)  # 第一轮：定时检测
        self.assertEqual((st["net"], self.data()["region"]["net"]), ("net-a", "net-a"))
        self.assertEqual(traces_in_round(), 0)  # 没到时间、网络也没变：不测
        # 换了网络（换 Wi-Fi、开关接管整机的 VPN）：马上补测一次
        os.environ["CAM_TEST_NET"] = "net-b"
        MockAnthropic.trace_ip = "5.6.7.8"
        self.assertEqual(traces_in_round(), 1)
        reg = self.data()["region"]
        self.assertEqual((reg["ip"], reg["net"], st["net"]), ("5.6.7.8", "net-b", "net-b"))
        self.assertEqual(traces_in_round(), 0)
        # 半分钟内又变了一次：先不测（切换网络时地址会连着变几回），过了半分钟才测
        os.environ["CAM_TEST_NET"] = "net-c"
        self.assertEqual(traces_in_round(), 0)
        self.assertEqual(st["net"], "net-b")
        st["net_at"] -= 31
        self.assertEqual(traces_in_round(), 1)
        self.assertEqual((st["net"], self.data()["region"]["net"]), ("net-c", "net-c"))
        # 断网（没有可用的路由）不算换了网络
        os.environ["CAM_TEST_NET"] = ""
        st["net_at"] -= 31
        self.assertEqual(traces_in_round(), 0)
        self.assertEqual(st["net"], "net-c")
        # 关掉了定时刷新（refresh_min=0）的也不补测
        os.environ["CAM_TEST_NET"] = "net-d"
        self.assertEqual(traces_in_round(0), 0)
        # 轮到定时检测那一轮、刚好又换了网络：不因为“五分钟内测过”跳过；网络没变的才跳过
        st["last_refresh"] = 0
        self.assertEqual(traces_in_round(), 1)
        self.assertEqual((st["net"], self.data()["region"]["net"]), ("net-d", "net-d"))
        st["last_refresh"] = 0
        self.assertEqual(traces_in_round(), 0)

        def fail_age(secs):
            with store.lock():
                d = store.load()
                d["region"]["failed_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=secs)).replace(microsecond=0).isoformat()
                store.save(d)

        # 检测没连上：一分钟内不重试
        MockAnthropic.down = ("/cdn-cgi/trace", "/cf/cdn-cgi/trace")
        self.cam.check_region(store, max_age=0)
        self.assertEqual(self.data()["region"]["fail_count"], 1)
        self.assertEqual(traces_in_round(), 0)
        fail_age(61)
        self.assertEqual(traces_in_round(), 1)
        self.assertEqual(self.data()["region"]["fail_count"], 2)
        # 第二次失败后等两分钟，第三次后等四分钟……最长不超过定时检测的间隔
        fail_age(61)
        self.assertEqual(traces_in_round(), 0)
        fail_age(121)
        self.assertEqual(traces_in_round(), 1)
        self.assertEqual(self.data()["region"]["fail_count"], 3)
        fail_age(121)
        self.assertEqual(traces_in_round(), 0)
        self.assertEqual(traces_in_round(2), 1)  # 两分钟一轮的话最长等两分钟
        self.assertEqual(self.data()["region"]["fail_count"], 4)
        self.assertEqual(self.data()["region"]["loc"], "US")  # 一直留着上次查到的
        # 连上了：恢复正常，不算后台出错，也不弹通知
        MockAnthropic.down = ()
        fail_age(1000)
        self.assertEqual(traces_in_round(), 1)
        self.assertNotIn("failed_at", self.data()["region"])
        self.assertEqual(traces_in_round(), 0)
        self.assertNotIn("last_error", st)
        self.assertEqual(told, [])

    def test_launch_prompt_rechecks_after_network_change_or_failure(self):
        """启动 claude 前：刚测过、网络没变就不联网；换了网络或上次没连上，花一次快速检测看现在的出口。"""
        self._two_accounts()
        store = self.cam.Store()
        self.cam.check_region(store, max_age=0)

        def launch_calls():
            MockAnthropic.calls = []
            self.assertTrue(self.cam.risk_prompt_before_launch(store, ask=lambda _: "y", interactive=True))
            return [c[1] for c in MockAnthropic.calls]

        self.assertEqual(launch_calls(), [])
        os.environ["CAM_TEST_NET"] = "net-b"
        self.assertEqual(launch_calls(), ["/cdn-cgi/trace"])
        self.assertEqual(self.data()["region"]["net"], "net-a")  # 快速检测只用来算这次的提醒，不保存
        # 后台那次完整检测（这里直接调它的入口）不因为“一分钟内测过”跳过
        MockAnthropic.calls = []
        self.cam.background_region_check(store)
        self.assertEqual(self.data()["region"]["net"], "net-b")
        self.assertEqual(launch_calls(), [])
        # 上次没连上：留着的结果不直接信
        MockAnthropic.down = ("/cdn-cgi/trace", "/cf/cdn-cgi/trace")
        self.cam.check_region(store, max_age=0)
        MockAnthropic.down = ()
        self.assertEqual(launch_calls(), ["/cdn-cgi/trace"])
        d2 = self.cam.with_quick_region(self.data(), self.cam.quick_trace(3))
        self.assertNotIn("failed_at", d2["region"])
        self.assertNotIn("env_failed", [r["kind"] for r in self.cam.risk_items(d2)])
        self.assertTrue(self.data()["region"]["failed_at"])  # 只是副本

    def test_usage_gives_up_when_the_network_hangs(self):
        """读账号资料等了好几秒都没连上：不接着读用量（同样要白等那么久）；一下就失败的才接着试。"""
        a_id, b_id = self._two_accounts()
        store = self.cam.Store()
        acc = next(a for a in self.data()["accounts"] if a["id"] == b_id)
        seen = []

        def hang(method, url, headers=None, body=None, timeout=20):
            seen.append((url.rsplit("/", 1)[-1], timeout))
            time.sleep(0.15)
            return 0, {"error": {"message": "timed out"}}

        with mock.patch.object(self.cam, "USAGE_GIVE_UP", 0.1), mock.patch.object(self.cam, "http_json", hang):
            with self.assertRaises(self.cam.CamError):
                self.cam.fetch_code_usage(store, dict(acc), allow_refresh=False)
        self.assertEqual(seen, [("profile", self.cam.USAGE_TIMEOUT)])
        self.assertLess(self.cam.USAGE_TIMEOUT, 20)
        seen.clear()

        def reset(method, url, headers=None, body=None, timeout=20):
            seen.append((url.rsplit("/", 1)[-1], timeout))
            if url.endswith("/profile"):
                return 0, {"error": {"message": "connection reset"}}
            return 200, {"five_hour": {"utilization": 12.0, "resets_at": "2099-01-01T00:00:00Z"},
                         "seven_day": {"utilization": 3.0, "resets_at": "2099-01-05T00:00:00Z"}}

        with mock.patch.object(self.cam, "http_json", reset):
            usage = self.cam.fetch_code_usage(store, dict(acc), allow_refresh=False)
        self.assertEqual(seen, [("profile", self.cam.USAGE_TIMEOUT), ("usage", self.cam.USAGE_TIMEOUT)])
        self.assertEqual(usage["five_hour"]["utilization"], 12.0)

    def test_header_score_matches_service_check(self):
        self._two_accounts()
        store = self.cam.Store()
        MockAnthropic.tokens = {"at-B1": {"u5": 1.0, "u7": 1.0, "email": "b@x.com", "plan": "max"}}
        for route, proxy in (("", ""), ("wg0", ""), ("utun4", "http://127.0.0.1:7890")):
            os.environ["CAM_TEST_ROUTE_IF"] = route
            if proxy:
                os.environ["HTTPS_PROXY"] = proxy
                os.environ["NO_PROXY"] = "127.0.0.1,localhost"
            try:
                items = self.cam.service_check(store)
                header = self.cam.risk_score(self.cam.risk_items(self.data()))["score"]
                self.assertEqual(items[0]["score"], header, (route, proxy, [i["kind"] for i in items]))
            finally:
                os.environ["CAM_TEST_ROUTE_IF"] = ""
                os.environ.pop("HTTPS_PROXY", None)
                os.environ.pop("NO_PROXY", None)
        self.assertEqual(self.data()["region"]["env"]["tunnel"], ["utun4", "VPN / 隧道接口"])  # 最后一轮的缓存

    def test_review_regressions(self):
        self._two_accounts()
        store = self.cam.Store()
        old_ttl = self.cam.META_TTL
        self.cam.META_TTL = 86400
        try:
            # IP 信息全部查失败：不缓存，下次重查
            MockAnthropic.ipapi_type = None  # ipapi.is 返回 429
            real_ipinfo = self.cam.IPINFO_URL
            self.cam.IPINFO_URL, self.cam.CF_META_URL = "", ""
            self.cam.check_region(store, max_age=0)
            self.assertIsNone(self.data()["region"].get("meta_at"))
            self.cam.IPINFO_URL = real_ipinfo
            MockAnthropic.ipapi_type = "residential"
            MockAnthropic.calls = []
            self.cam.check_region(store, max_age=0)
            self.assertEqual(len([c for c in MockAnthropic.calls if c[1].startswith("/ipapiis")]), 1)
            self.assertEqual(self.data()["region"]["org"], "Comcast Cable Communications, LLC")
        finally:
            self.cam.META_TTL = old_ttl
            self.cam.CF_META_URL = os.environ["CAM_CF_META_URL"]
        # 中间失败过一次，下一次成功时仍能发现出口变了（US → 失败 → HK）
        real_base = self.cam.CLAUDE_WEB_BASE
        try:
            self.cam.CLAUDE_WEB_BASE = "http://127.0.0.1:9"  # 连不上
            real_trace = self.cam.http_text
            self.cam.http_text = lambda url, timeout=8: (0, "网络错误") if "cdn-cgi/trace" in url else real_trace(url, timeout)
            self.cam.check_region(store, max_age=0)
            reg = self.data()["region"]
            self.assertEqual((reg["loc"], reg["last_loc"], reg["fail_count"]), ("US", "US", 1))  # 留着上次查到的，记一笔没连上
            self.assertTrue(reg["failed_at"])
        finally:
            self.cam.CLAUDE_WEB_BASE = real_base
            self.cam.http_text = real_trace
        MockAnthropic.trace_loc = "HK"
        self.cam.check_region(store, max_age=0)
        self.assertEqual((self.data()["region"]["prev_loc"], self.data()["region"]["loc"]), ("US", "HK"))
        # 子进程输出不是 UTF-8 时不崩（Windows 上的 GBK）
        self.assertEqual(self.cam.decode_output("以太网".encode("utf-8")), "以太网")
        self.assertIsInstance(self.cam.decode_output("以太网".encode("gbk")), str)
        self.assertEqual(self.cam.asn_label(None), "AS?")
        # 顶部状态只算一次风险，不现场跑系统命令
        calls = []
        real_env = self.cam.local_env
        self.cam.local_env = lambda: calls.append(1) or real_env()
        try:
            with store.lock():
                d = store.load()
                d["region"].pop("env", None)  # 旧版缓存
                store.save(d)
            self.cam.public_state(store, self.data())
            self.assertEqual(calls, [])
        finally:
            self.cam.local_env = real_env

    def test_region_cached_for_display(self):
        self._two_accounts()
        store = self.cam.Store()
        self.assertIsNone(self.cam.public_state(store, self.data())["region"]["status"])
        self.cam.check_region(store)
        reg = self.cam.public_state(store, self.data())["region"]
        self.assertEqual((reg["loc"], reg["status"]), ("US", "supported"))
        self.assertIn("在 Anthropic 支持名单内", reg["message"])
        # 缓存期内不再联网
        MockAnthropic.trace_loc = "CN"
        MockAnthropic.calls = []
        self.cam.check_region(store)
        self.assertFalse([c for c in MockAnthropic.calls if c[1] == "/cdn-cgi/trace"])
        self.assertEqual(self.cam.public_state(store, self.data())["region"]["status"], "supported")
        # 过期后重新检测：不在名单内只是提示，账号和切换都不受影响
        self.cam.check_region(store, max_age=0)
        reg = self.cam.public_state(store, self.data())["region"]
        self.assertEqual(reg["status"], "unsupported")
        self.assertIn("实际所在地", reg["advice"])
        self.assertTrue(self.cam.switch_code_account(store, "A")[2])

    def test_new_login_before_claude_json_updated(self):
        a_id, b_id = self._two_accounts()
        # 新登录 C：凭据已写入，~/.claude.json 还没来得及更新
        MockAnthropic.tokens = {"at-C1": {"u5": 1.0, "u7": 1.0, "email": "c@x.com", "plan": "pro"}}
        self.write_creds("at-C1", "rt-C1")
        self.run_cam("ls")
        store, d = self.cam.Store(), self.data()
        self.assertEqual(store.load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B1")
        c = [a for a in d["accounts"] if a.get("email") == "c@x.com"]
        self.assertEqual(len(c), 1)
        self.assertEqual(store.load_secret(c[0]["id"])["claudeAiOauth"]["refreshToken"], "rt-C1")

    def test_usage_refuses_credentials_of_another_account(self):
        a_id, b_id = self._two_accounts()
        # A 保存的 token 实际上是 B 的（以前版本可能存错过）
        store = self.cam.Store()
        sec = store.load_secret(a_id)
        sec["claudeAiOauth"]["accessToken"] = "at-B1"
        store.save_secret(a_id, sec)
        MockAnthropic.tokens = {"at-B1": {"u5": 5.0, "u7": 5.0, "email": "b@x.com", "plan": "pro"}}
        self.run_cam("usage")
        a = [x for x in self.data()["accounts"] if x["id"] == a_id][0]
        self.assertIn("b@x.com", a["usage"]["error"])
        self.assertEqual(a["email"], "a@x.com")

    # ---- token 刷新

    def test_background_refresh_never_rotates_tokens(self):
        past = int((time.time() - 60) * 1000)
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com", expires_ms=past)
        self.run_cam("import", "--label", "A")
        self.login("at-B1", "rt-B1", "uuid-B", "b@x.com")
        self.run_cam("import", "--label", "B")
        MockAnthropic.refresh_map = {"rt-A1": ("at-A2", "rt-A2")}
        d = self.cam.refresh_usage(self.cam.Store(), allow_token_refresh=False)
        self.assertNotIn(("POST", "/v1/oauth/token", "rt-A1"), MockAnthropic.calls)
        self.assertIn("过期", d["accounts"][0]["usage"]["error"])

    def test_refresh_rechecks_active_account_inside_lock(self):
        past = int((time.time() - 60) * 1000)
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com", expires_ms=past)
        self.run_cam("import", "--label", "A")
        self.login("at-B1", "rt-B1", "uuid-B", "b@x.com")
        self.run_cam("import", "--label", "B")
        a_id = self.data()["accounts"][0]["id"]
        MockAnthropic.refresh_map = {"rt-A1": ("at-A2", "rt-A2")}
        store = self.cam.Store()
        out = {}
        def go():
            try:
                out["tok"] = self.cam.ensure_fresh_token(store, a_id)
            except self.cam.CamError as e:
                out["err"] = str(e)
        with store.lock():
            t = threading.Thread(target=go)
            t.start()
            time.sleep(0.3)  # 线程发现 A 过期，正在等锁
            # 等锁期间切到了 A（相当于 switch_code_account 做的事）
            d = store.load()
            d["active"]["claude_code"] = a_id
            store.save(d)
            self.login("at-A1", "rt-A1", "uuid-A", "a@x.com", expires_ms=past)
        t.join(10)
        # 现在 A 是当前账号而且登录过期了：不替它续（交给 Claude Code），也不拿过期的 token 白跑一趟
        self.assertIn("等 Claude Code 自己续", out.get("err", ""), out)
        self.assertNotIn(("POST", "/v1/oauth/token", "rt-A1"), MockAnthropic.calls)

    def test_invalid_refresh_token_says_relogin(self):
        past = int((time.time() - 60) * 1000)
        self.login("at-A1", "rt-dead", "uuid-A", "a@x.com", expires_ms=past)
        self.run_cam("import", "--label", "A")
        self.login("at-B1", "rt-B1", "uuid-B", "b@x.com")
        self.run_cam("import", "--label", "B")
        self.run_cam("usage")
        self.assertIn("重新登录", self.data()["accounts"][0]["usage"]["error"])

    # ---- ~/.claude.json

    @unittest.skipIf(os.name == "nt", "Windows 上创建符号链接需要权限")
    def test_claude_json_symlink_is_kept(self):
        dot = os.path.join(self.tmp, "dotfiles")
        os.makedirs(dot)
        target = os.path.join(dot, "claude.json")
        shutil.move(self.cj_path, target)
        os.symlink(target, self.cj_path)
        self._two_accounts()
        self.run_cam("switch", "A")
        self.assertTrue(os.path.islink(self.cj_path))
        with open(target) as f:
            self.assertEqual(json.load(f)["oauthAccount"]["emailAddress"], "a@x.com")

    def test_claude_json_concurrent_write_is_merged(self):
        calls = []

        def mutate(cj):
            calls.append(1)
            if len(calls) == 1:
                # 我们读完之后、写入之前，Claude Code 改了文件
                with open(self.cj_path) as f:
                    other = json.load(f)
                other["projects"]["/work/new"] = {"allowedTools": []}
                with open(self.cj_path, "w") as f:
                    json.dump(other, f)
            cj["oauthAccount"] = {"emailAddress": "z@x.com"}

        self.cam.update_json_file(self.cj_path, mutate)
        with open(self.cj_path) as f:
            cj = json.load(f)
        self.assertEqual(len(calls), 2)
        self.assertIn("/work/new", cj["projects"])  # Claude Code 的改动还在
        self.assertEqual(cj["oauthAccount"]["emailAddress"], "z@x.com")
        self.assertEqual(cj["numStartups"], 42)

    # ---- 环境检查与清理

    def _fake_claude_env(self):
        cfg = os.path.join(self.tmp, ".claude")
        for d in ("cache", "shell-snapshots", "statsig", "commands", "skills"):
            os.makedirs(os.path.join(cfg, d), exist_ok=True)
        for f in ("cache/x", "shell-snapshots/s.sh", "statsig/a", "commands/c.md", "skills/s.md",
                  "settings.json", "CLAUDE.md", "projects/proj1/s.jsonl", ".last-cleanup"):
            with open(os.path.join(cfg, f), "w") as fh:
                fh.write("{}" if f.endswith(".json") else "x")
        return cfg

    def test_env_clean_cache_is_dry_run_by_default_and_whitelisted(self):
        cfg = self._fake_claude_env()
        self.assertEqual(self.run_cam("env", "clean"), 0)
        self.assertTrue(os.path.exists(os.path.join(cfg, "cache", "x")))  # 预演不删
        self.assertEqual(self.run_cam("env", "clean", "--apply"), 0)
        for gone in ("cache", "shell-snapshots", "statsig", ".last-cleanup"):
            self.assertFalse(os.path.exists(os.path.join(cfg, gone)), gone)
        for kept in ("commands/c.md", "skills/s.md", "settings.json", "CLAUDE.md", "projects/proj1/s.jsonl"):
            self.assertTrue(os.path.exists(os.path.join(cfg, kept)), kept)

    def test_env_clean_refuses_while_claude_runs(self):
        self._fake_claude_env()
        self.cam.running_claude_processes = lambda: [(123, "claude")]
        self.assertEqual(self.run_cam("env", "clean", "--apply"), 1)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, ".claude", "cache")))
        self.assertEqual(self.run_cam("env", "clean", "--apply", "--force"), 0)

    def test_env_clean_logout_keeps_projects_and_can_switch_back(self):
        self._fake_claude_env()
        a_id, b_id = self._two_accounts()
        self.write_creds("at-B2", "rt-B2")  # Claude Code 刚刷新过 B
        self.assertEqual(self.run_cam("env", "clean", "--logout", "--apply"), 0)
        self.assertFalse(os.path.exists(self.creds_path))
        with open(self.cj_path) as f:
            cj = json.load(f)
        self.assertNotIn("oauthAccount", cj)
        self.assertEqual(cj["projects"], {"/work/x": {"allowedTools": ["Bash"]}})
        self.assertIsNone(self.data()["active"]["claude_code"])
        self.assertEqual(self.cam.Store().load_secret(b_id)["claudeAiOauth"]["refreshToken"], "rt-B2")
        self.assertEqual(self.run_cam("switch", "B"), 0)
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B2")

    def test_env_clean_purge_moves_everything_to_backup(self):
        cfg = self._fake_claude_env()
        a_id, _ = self._two_accounts()
        import io
        with mock.patch.object(sys, "stdin", io.StringIO()):  # 在终端里跑测试时 stdin 是交互的，这里固定成非交互
            self.assertEqual(self.run_cam("env", "clean", "--purge", "--apply"), 1)  # 非交互必须 -y
        self.assertTrue(os.path.isdir(cfg))
        self.assertEqual(self.run_cam("env", "clean", "--purge", "--apply", "-y"), 0)
        self.assertFalse(os.path.exists(cfg))
        self.assertFalse(os.path.exists(self.cj_path))
        root = os.path.join(self.tmp, ".claude-accounts", "env-backups")
        dest = os.path.join(root, os.listdir(root)[0])
        self.assertTrue(os.path.exists(os.path.join(dest, "claude-config", "projects", "proj1", "s.jsonl")))
        with open(os.path.join(dest, "claude.json")) as f:
            self.assertEqual(json.load(f)["numStartups"], 42)
        self.assertEqual(len(self.data()["accounts"]), 2)  # cam 的数据不动

    def test_doctor_reports_overrides_and_duplicate_installs(self):
        import contextlib
        import io
        bins = []
        for name in ("a", "b"):
            d = os.path.join(self.tmp, "bin-" + name)
            os.makedirs(d)
            p = os.path.join(d, "claude.cmd" if os.name == "nt" else "claude")
            with open(p, "w") as f:
                f.write("#!/bin/sh\necho 9.9.9\n")
            os.chmod(p, 0o755)
            bins.append(d)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = os.pathsep.join(bins)  # 不带系统 PATH，免得算上本机真装的 claude
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-x"
        with open(os.path.join(self.tmp, ".claude", "settings.json"), "w") as f:
            json.dump({"apiKeyHelper": "/bin/echo"}, f)
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                self.cam.cmd_doctor(self.cam.Store())
                self.cam.cmd_env_install(self.cam.Store(), self.cam.argparse.Namespace(force=False, npm=False, yes=False))
        finally:
            os.environ["PATH"] = old_path
            os.environ.pop("ANTHROPIC_API_KEY")
        out = buf.getvalue()
        self.assertIn("ANTHROPIC_API_KEY", out)
        self.assertIn("apiKeyHelper", out)
        self.assertIn("2 份 claude", out)
        self.assertIn("已经装好了", out)
        self.assertNotIn("sk-ant-x", out)

    # ---- 一键清理（cam env fix）：第三方中转、API Key 这类设置在哪、多装的几份；改之前备份，--undo 改回去

    def _relay_setup(self):
        """一套“用过第三方中转”的配置：settings.json 的 env、settings.local.json 的 apiKeyHelper、托管设置、.bashrc、fish、
        PowerShell 配置文件、~/.claude.json 的 primaryApiKey，再加一个只在当前进程里的变量。值里都带 SECRET，测试看它们不出现。"""
        cfg = os.path.join(self.tmp, ".claude")
        with open(os.path.join(cfg, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"env": {"ANTHROPIC_BASE_URL": "https://relay.example.net/api", "ANTHROPIC_AUTH_TOKEN": "SECRET-1",
                               "ANTHROPIC_MODEL": "glm-4.6", "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5",
                               "DISABLE_TELEMETRY": "1"},
                       "model": "kimi-k2", "forceLoginMethod": "console", "theme": "dark"}, f)
        with open(os.path.join(cfg, "settings.local.json"), "w", encoding="utf-8") as f:
            json.dump({"apiKeyHelper": "/bin/echo SECRET-2", "env": {"CLAUDE_CODE_USE_BEDROCK": "0"}}, f)
        managed = os.path.join(self.tmp, "managed-settings.json")
        with open(managed, "w", encoding="utf-8") as f:
            json.dump({"env": {"ANTHROPIC_BASE_URL": "https://corp-relay.example.org"}}, f)
        bashrc = os.path.join(self.tmp, ".bashrc")
        with open(bashrc, "w", newline="", encoding="utf-8") as f:
            f.write('export PATH=$HOME/bin:$PATH\r\nexport ANTHROPIC_AUTH_TOKEN="SECRET-3"\r\n# export ANTHROPIC_API_KEY=SECRET-x\r\n'
                    "export ANTHROPIC_BASE_URL=https://api.anthropic.com\r\nANTHROPIC_API_KEY=$(cat ~/.key) claude\r\n")
        fish = os.path.join(self.tmp, ".config", "fish", "config.fish")
        os.makedirs(os.path.dirname(fish))
        with open(fish, "w", encoding="utf-8") as f:
            f.write("set -gx ANTHROPIC_BASE_URL https://relay2.example.net\n")
        ps = os.path.join(self.tmp, "Documents", "PowerShell", "Microsoft.PowerShell_profile.ps1")
        os.makedirs(os.path.dirname(ps))
        with open(ps, "w", encoding="utf-8-sig") as f:
            f.write('$env:ANTHROPIC_AUTH_TOKEN = "SECRET-4"\n$env:ANTHROPIC_MODEL = "claude-opus-5-5"\n')
        with open(self.cj_path, encoding="utf-8") as f:
            cj = json.load(f)
        cj.update(primaryApiKey="SECRET-5", oauthAccount=oauth_account("u-1", "a@x.com"))
        with open(self.cj_path, "w", encoding="utf-8") as f:
            json.dump(cj, f)
        patcher = mock.patch.dict(os.environ, {"CAM_MANAGED_SETTINGS": managed, "CAM_TEST_PS_PROFILES": "1",
                                               "CLAUDE_CODE_OAUTH_TOKEN": "SECRET-6"})
        patcher.start()
        self.addCleanup(patcher.stop)
        for k in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL"):
            if k in os.environ:
                p2 = mock.patch.dict(os.environ)
                p2.start()
                self.addCleanup(p2.stop)
                os.environ.pop(k)
        return {"settings": os.path.join(cfg, "settings.json"), "local": os.path.join(cfg, "settings.local.json"),
                "bashrc": bashrc, "fish": fish, "ps": ps, "cj": self.cj_path, "managed": managed}

    def test_env_fix_finds_relay_settings_everywhere_and_undo_restores_bytes(self):
        cam = self.cam
        files = self._relay_setup()
        before = {k: _rb(p) for k, p in files.items()}
        plan = cam.env_fix_plan(None)
        dumped = json.dumps(plan, ensure_ascii=False)
        self.assertNotIn("SECRET", dumped)  # 令牌、Key 的值一个都不出现（apiKeyHelper 的命令也不写）
        texts = [f["text"] for f in plan["fix"]]
        opt = [f["text"] for f in plan["optional"]]  # 官方支持的用法：一键清理默认不动
        manual = [f["text"] for f in plan["manual"]]
        has = lambda xs, *words: any(all(w in t for w in words) for t in xs)  # noqa: E731
        self.assertTrue(has(texts, "settings.json 的 env", "ANTHROPIC_BASE_URL（指向 relay.example.net）"), texts)
        self.assertTrue(has(texts, "settings.json 的 env", "ANTHROPIC_AUTH_TOKEN"))
        self.assertTrue(has(texts, "ANTHROPIC_MODEL=glm-4.6"))
        self.assertFalse(has(texts + manual, "ANTHROPIC_DEFAULT_SONNET_MODEL"))  # Claude 的模型名不管
        self.assertTrue(has(texts, "model=kimi-k2"))
        self.assertTrue(has(opt, "forceLoginMethod=console"))
        self.assertTrue(has(opt, "settings.local.json", "apiKeyHelper"))
        self.assertFalse(has(texts + opt + manual, "CLAUDE_CODE_USE_BEDROCK"))  # 关着的开关不算
        self.assertTrue(has(texts, ".bashrc 第 2 行", "ANTHROPIC_AUTH_TOKEN"))
        # 只对后面那条命令生效的前缀写法：只提示在哪，不替人改（整行注释掉会连那条命令一起没了）；值是 $(…) 看不出来，当作有
        self.assertTrue(has(manual, ".bashrc 第 5 行", "ANTHROPIC_API_KEY"))
        self.assertFalse(has(texts + manual, ".bashrc 第 3 行"))  # 注释掉的不算
        self.assertFalse(has(texts + manual, ".bashrc 第 4 行"))  # 指向官方的 BASE_URL 不算
        self.assertTrue(has(texts, "config.fish 第 1 行", "relay2.example.net"))
        self.assertTrue(has(texts, "Microsoft.PowerShell_profile.ps1 第 1 行", "ANTHROPIC_AUTH_TOKEN"))
        self.assertFalse(has(texts + manual, "Microsoft.PowerShell_profile.ps1 第 2 行"))
        self.assertTrue(has(opt, "primaryApiKey"))
        self.assertTrue(all(f["level"] == "info" for f in plan["optional"]))  # 官方支持的用法：只是提示
        self.assertTrue(has(manual, "系统级托管设置", "corp-relay.example.org"))  # 托管设置只提醒：要管理员改
        self.assertTrue(has(manual, "CLAUDE_CODE_OAUTH_TOKEN", "只在当前这个终端里有"))
        # 改：settings 只去掉那几项，别的设置原样留着；shell 那几行加标记注释掉（Windows 的换行原样保留）；~/.claude.json 只去掉 primaryApiKey
        res = cam.env_fix_apply(cam.Store(), plan, optional=True)  # 连官方支持的用法一起清（--all）
        self.assertEqual(res["failed"], [])
        self.assertNotIn("SECRET", json.dumps(res, ensure_ascii=False))
        with open(files["settings"], encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5", "DISABLE_TELEMETRY": "1"},
                                            "theme": "dark"})
        with open(files["local"], encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"env": {"CLAUDE_CODE_USE_BEDROCK": "0"}})
        with open(files["bashrc"], newline="", encoding="utf-8") as f:
            rows = f.read().split("\r\n")
        self.assertTrue(rows[1].startswith("# [cam env fix ") and rows[1].endswith('export ANTHROPIC_AUTH_TOKEN="SECRET-3"'), rows)
        self.assertEqual(rows[4], "ANTHROPIC_API_KEY=$(cat ~/.key) claude")  # 前缀命令只提示，不动
        self.assertEqual(rows[3], "export ANTHROPIC_BASE_URL=https://api.anthropic.com")
        with open(files["cj"], encoding="utf-8") as f:
            cj = json.load(f)
        self.assertNotIn("primaryApiKey", cj)
        self.assertEqual(cj["oauthAccount"]["emailAddress"], "a@x.com")
        self.assertEqual(_rb(files["managed"]), before["managed"])  # 托管设置不碰
        bdir = res["backup"]
        self.assertTrue(bdir and bdir.startswith(os.path.join(self.tmp, ".claude-accounts", "env-backups")))
        if os.name != "nt":
            self.assertEqual(os.stat(bdir).st_mode & 0o777, 0o700)
            self.assertTrue(all(os.stat(os.path.join(bdir, n)).st_mode & 0o077 == 0 for n in os.listdir(bdir)))
        after = cam.env_fix_plan(None)
        self.assertEqual([f["text"] for f in after["fix"] + after["optional"] if f["fix"]["type"] != "cache"], [])
        view = cam.env_plan_view(cam.Store(), after)
        self.assertTrue(view["undo_at"])
        # 撤销：每个文件和原来一个字节都不差；再撤销就没有了
        r = cam.env_fix_undo(cam.Store())
        self.assertEqual(r["failed"], [])
        for k, p in files.items():
            self.assertEqual(_rb(p), before[k], k)
        with self.assertRaises(cam.CamError):
            cam.env_fix_undo(cam.Store())
        self.assertIsNone(cam.env_plan_view(cam.Store(), cam.env_fix_plan(None))["undo_at"])

    def _admin_setup(self):
        """Windows 上要管理员权限的几项：系统环境变量（还有一个用户环境变量）、托管设置、所有用户共用的 PowerShell 配置，
        cmd 的 AutoRun 里 set 的。注册表换成假的；“弹 UAC 起管理员进程”换成在本进程里跑 cam env admin-job，记下弹了几次。"""
        cam = self.cam
        reg = FakeReg()
        reg.put("HKLM", cam.WIN_SYSTEM_ENV, "ANTHROPIC_AUTH_TOKEN", "SECRET-sys", 2)
        reg.put("HKLM", cam.WIN_SYSTEM_ENV, "Path", r"C:\Windows", 2)
        reg.put("HKCU", cam.WIN_USER_ENV, "ANTHROPIC_MODEL", "glm-4.6", 1)
        reg.put("HKCU", r"Software\Microsoft\Command Processor", "AutoRun", "set ANTHROPIC_API_KEY=SECRET-ar && doskey ls=dir")
        managed = os.path.join(self.tmp, "ProgramData", "managed-settings.json")
        os.makedirs(os.path.dirname(managed))
        with open(managed, "w", encoding="utf-8") as f:
            json.dump({"env": {"ANTHROPIC_BASE_URL": "https://corp-relay.example.org"}, "permissions": {"deny": ["Bash(rm:*)"]}}, f)
        sysps = os.path.join(self.tmp, "PowerShell7", "profile.ps1")
        os.makedirs(os.path.dirname(sysps))
        with open(sysps, "w", encoding="utf-8-sig", newline="") as f:
            f.write('Set-PSReadLineOption -EditMode Emacs\r\n$env:ANTHROPIC_BASE_URL = "https://relay3.example.net"\r\n')
        elevations = []

        def fake_elevated(args, timeout):  # 弹窗点“是”：管理员进程就是 cam env admin-job
            elevations.append(args)
            self.assertEqual(args[2:4], ["env", "admin-job"])
            self.assertNotIn("SECRET", " ".join(args))
            return cam.main(args[2:])
        for p in (mock.patch.dict(sys.modules, {"winreg": reg.module()}),
                  mock.patch.dict(os.environ, {"CAM_MANAGED_SETTINGS": managed, "CAM_TEST_PS_SYSTEM": sysps}),
                  mock.patch.object(cam, "admin_fix_ok", lambda: True), mock.patch.object(cam, "win_is_admin", lambda: False),
                  mock.patch.object(cam, "_run_elevated", fake_elevated)):
            p.start()
            self.addCleanup(p.stop)
        return reg, managed, sysps, elevations

    def test_cc_settings_summary_feeds_the_score_card_without_secrets(self):
        """环境评分卡的“本机设置”一行：只算会让 Claude Code 偏离订阅登录的设置、第三方路由工具和多装的 claude，不带密钥；
        只是“说明”，不扣分，也不把环境检测的总结论带成“注意”。"""
        import datetime as dt
        cam = self.cam
        self.assertIsNone(cam.cc_settings_summary())  # 别的测试里不扫这台电脑（CAM_TEST_CC_SETTINGS=""）
        with mock.patch.dict(os.environ):
            os.environ.pop("CAM_TEST_CC_SETTINGS")
            installs = cam.claude_installs()
            extra = (1 if len(installs) > 1 or (installs and installs[0][2] == "第三方") else 0) + len(cam.relay_tool_findings())  # 这台机器上本来就有的
            found = lambda: [f for f in cam.login_override_findings()[0] if f["fix"] is not None or f["level"] != "info"]  # noqa: E731
            clean = cam.cc_settings_summary()
            self.assertEqual((clean["n"], clean["relay"]), (len(found()) + extra, sum(f["level"] == "warn" for f in found())))
            self._relay_setup()
            s = cam.cc_settings_summary()
            self.assertEqual(s["n"], len(found()) + extra)
            self.assertGreater(s["n"], clean["n"] + cam.CC_SETTINGS_SHOWN)
            self.assertEqual(s["relay"], sum(f["level"] == "warn" for f in found()))
            self.assertGreater(s["relay"], 0)  # 第三方中转的那几条
            self.assertEqual(len(s["texts"]), cam.CC_SETTINGS_SHOWN)
            self.assertNotIn("SECRET", json.dumps(s, ensure_ascii=False))
            self.assertFalse(any("MCP" in t or "钩子" in t for t in cam.cc_settings_summary()["texts"]))  # 钩子、MCP 不算在这一行
            self.assertEqual(cam.local_env()["cc_settings"], s)  # 和出口一起缓存，界面刷新时不重新扫
            with mock.patch.object(cam, "login_override_findings", side_effect=RuntimeError("boom")):  # 扫描出错：当作没查
                self.assertIsNone(cam.cc_settings_summary())
        data = {"region": {"loc": "US", "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                           "env": {"proxy": [], "tunnel": None, "cc_settings": s}}}
        item = next(i for i in cam.risk_items(data) if i["kind"] == "cc_settings")
        self.assertEqual((item["level"], cam.risk_points(item)), ("info", 0))
        self.assertIn(f"有 {s['n']} 项要留意，其中 {s['relay']} 项是第三方中转这类", item["text"])
        self.assertEqual(item["lines"], s["texts"] + [f"另有 {s['n'] - cam.CC_SETTINGS_SHOWN} 项"])
        self.assertEqual(cam.region_view(data)["cc_settings"], s["n"])
        self.assertIsNone(cam.region_view({"region": {"loc": "US", "checked_at": data["region"]["checked_at"], "env": {}}})["cc_settings"])

    def test_env_fix_admin_items_go_through_one_windows_confirmation(self):
        """Windows 系统环境变量、托管设置、所有用户共用的 PowerShell 配置：一键清理能清了，要管理员权限的几项攒到最后，
        只弹一次确认（UAC）；撤销也弹一次，全都原样放回去。托管设置可能是公司 IT 下发的，归到默认不动的那组。"""
        cam = self.cam
        reg, managed, sysps, elevations = self._admin_setup()
        before = {"managed": _rb(managed), "sysps": _rb(sysps)}
        plan = cam.env_fix_plan(None)
        self.assertNotIn("SECRET", json.dumps(plan, ensure_ascii=False))
        has = lambda xs, *words: [f for f in xs if all(w in f["text"] for w in words)]  # noqa: E731
        [sys_env] = has(plan["fix"], "Windows 系统环境变量", "ANTHROPIC_AUTH_TOKEN")
        self.assertTrue(cam.needs_admin(sys_env))
        self.assertIn("管理员确认", sys_env["advice"])
        [user_env] = has(plan["fix"], "Windows 用户环境变量", "ANTHROPIC_MODEL=glm-4.6")
        self.assertFalse(cam.needs_admin(user_env))
        [ps] = has(plan["fix"], "所有用户共用的 PowerShell 配置", "第 2 行", "relay3.example.net")
        self.assertTrue(cam.needs_admin(ps))
        [mg] = has(plan["optional"], "系统级托管设置", "corp-relay.example.org")  # 可能是公司下发的：能清，默认不动
        self.assertTrue(cam.needs_admin(mg))
        self.assertIn("公司", mg["advice"])
        self.assertTrue(has(plan["manual"], "cmd 的自动运行命令", "ANTHROPIC_API_KEY"))  # AutoRun 只提示
        view = cam.env_plan_view(cam.Store(), plan)
        self.assertEqual(sorted(f["admin"] for f in view["fix"]), [False, True, True])
        self.assertEqual([f["admin"] for f in view["optional"]], [True])
        code, out = self.run_cam_out("env", "fix", "--offline")  # 预演：标出哪几项要管理员确认
        self.assertIn("[要管理员确认]", out)
        self.assertIn("默认不动的", out)
        self.assertIn("公司 IT", out)
        self.assertEqual(elevations, [])
        # 清理（连默认不动的一起）：只弹一次。进度里单独一步，等确认的时候写明在等什么
        # （面板是后台程序，Windows 的确认框常常不跳到最前面，页面上不说的话看着就是一直转）
        prog = cam.CheckProgress(cam.ENV_APPLY_STEPS)
        waiting = []
        real_admin = cam.admin_ops_run

        def watched(ops, workdir):
            waiting.append({x["key"]: (x["state"], x["note"]) for x in prog.view()["steps"]})
            return real_admin(ops, workdir)
        with mock.patch.object(cam, "admin_ops_run", watched):
            res = cam.env_fix_apply(cam.Store(), plan, optional=True, prog=prog)
        self.assertEqual(waiting[0]["files"][0], "ok")
        self.assertEqual(waiting[0]["admin"], ("run", cam.ADMIN_WAIT_NOTE))
        self.assertIn("任务栏", cam.ADMIN_WAIT_NOTE)
        after = {x["key"]: (x["state"], x["note"], x["label"]) for x in prog.view()["steps"]}
        self.assertEqual(after["admin"], ("ok", "", f"{cam.ADMIN_STEP}（3 项）"))
        self.assertEqual(res["failed"], [])
        self.assertEqual(len(res["done"]), 4)
        self.assertEqual(len(elevations), 1)
        self.assertNotIn("SECRET", json.dumps(res, ensure_ascii=False))
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", reg.values("HKLM", cam.WIN_SYSTEM_ENV))
        self.assertIn("Path", reg.values("HKLM", cam.WIN_SYSTEM_ENV))  # 别的系统变量不动
        self.assertNotIn("ANTHROPIC_MODEL", reg.values("HKCU", cam.WIN_USER_ENV))
        with open(managed, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"permissions": {"deny": ["Bash(rm:*)"]}})  # 只去掉那一项
        with open(sysps, encoding="utf-8-sig", newline="") as f:
            rows = f.read().split("\r\n")
        self.assertEqual(rows[0], "Set-PSReadLineOption -EditMode Emacs")
        self.assertTrue(rows[1].startswith("# [cam env fix ") and rows[1].endswith("relay3.example.net\""), rows)
        left = sorted(os.listdir(res["backup"]))
        self.assertFalse([n for n in left if n.startswith("new-") or n.startswith("admin-")], left)  # 准备好的内容、任务单用完就删
        self.assertIn("ANTHROPIC_AUTH_TOKEN", cam.env_removed_by_fix())  # 旧终端里带着的旧值：系统变量删掉的也算
        after = cam.env_fix_plan(None)
        self.assertFalse([f for f in after["fix"] + after["optional"] if f["fix"]["type"] != "cache"])
        # 管理员那一步只肯改自己该改的：别的变量、别的文件都不动
        bad = os.path.join(res["backup"], "x")
        with open(bad, "wb") as f:
            f.write(b"evil")
        errs = cam._admin_do([{"op": "reg_del", "key": "Path"},
                              {"op": "write", "path": os.path.join(self.tmp, ".bashrc"), "src": bad, "expect": cam._sha(None)},
                              {"op": "write", "path": managed, "src": os.path.join(self.tmp, "elsewhere"), "expect": cam._sha(_rb(managed))},
                              {"op": "write", "path": managed, "src": bad, "expect": "0" * 64}], res["backup"])
        self.assertTrue(all(errs), errs)
        self.assertIn("Path", reg.values("HKLM", cam.WIN_SYSTEM_ENV))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".bashrc")))
        os.unlink(bad)
        # 撤销：也只弹一次，全都原样放回去（值和类型）
        r = cam.env_fix_undo(cam.Store())
        self.assertEqual(r["failed"], [])
        self.assertEqual(len(elevations), 2)
        self.assertEqual(reg.values("HKLM", cam.WIN_SYSTEM_ENV)["ANTHROPIC_AUTH_TOKEN"], ("SECRET-sys", 2))
        self.assertEqual(reg.values("HKCU", cam.WIN_USER_ENV)["ANTHROPIC_MODEL"], ("glm-4.6", 1))
        self.assertEqual(_rb(managed), before["managed"])
        self.assertEqual(_rb(sysps), before["sysps"])
        self.assertFalse([n for n in os.listdir(r["backup"]) if n.startswith("undo-") or n.startswith("admin-")])

    def test_env_fix_admin_items_skipped_when_confirmation_declined(self):
        """Windows 弹窗里点了“否”：要管理员权限的几项原样没动、记成没做成（不留要撤销的东西），别的照常清理、照常撤销。"""
        cam = self.cam
        reg, managed, sysps, elevations = self._admin_setup()
        before = {"managed": _rb(managed), "sysps": _rb(sysps)}
        with mock.patch.object(cam, "_run_elevated", lambda args, timeout: elevations.append(args)):  # 返回 None：点了“否”
            res = cam.env_fix_apply(cam.Store(), cam.env_fix_plan(None), optional=True)
        self.assertEqual(len(elevations), 1)
        self.assertEqual(len(res["failed"]), 3)
        self.assertTrue(all("点了“否”" in x["error"] for x in res["failed"]), res["failed"])
        self.assertEqual(len(res["done"]), 1)  # 用户环境变量不用管理员权限，照常删
        self.assertIn("ANTHROPIC_AUTH_TOKEN", reg.values("HKLM", cam.WIN_SYSTEM_ENV))
        self.assertEqual((_rb(managed), _rb(sysps)), (before["managed"], before["sysps"]))
        with open(os.path.join(res["backup"], "manifest.json"), encoding="utf-8") as f:
            self.assertEqual([i["type"] for i in json.load(f)["items"]], ["win_env"])
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", cam.env_removed_by_fix())
        r = cam.env_fix_undo(cam.Store())
        self.assertEqual((r["failed"], len(elevations)), ([], 1))  # 只撤销用户环境变量，不用再弹窗
        self.assertIn("ANTHROPIC_MODEL", reg.values("HKCU", cam.WIN_USER_ENV))

    def test_env_purge_also_cleans_relay_settings_elsewhere_and_restore_puts_them_back(self):
        """彻底清理不只搬走 ~/.claude、~/.claude.json：旁边的 .claude.json.backup、系统缓存目录里的 claude-cli-nodejs 也带走；
        别处的中转设置（环境变量、shell 配置文件）也清掉，先列出来给人看；恢复时全都放回去。"""
        cam = self.cam
        reg = FakeReg()
        reg.put("HKCU", cam.WIN_USER_ENV, "ANTHROPIC_BASE_URL", "https://relay.example.net", 1)
        bashrc = os.path.join(self.tmp, ".bashrc")
        with open(bashrc, "w", encoding="utf-8") as f:
            f.write('export ANTHROPIC_AUTH_TOKEN="SECRET-b"\n')
        with open(os.path.join(self.tmp, ".claude", "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"env": {"ANTHROPIC_AUTH_TOKEN": "SECRET-s"}}, f)  # 在要搬走的配置里：跟着搬走，不另外改
        with open(self.cj_path + ".backup", "w", encoding="utf-8") as f:
            f.write("{}")
        logs = os.path.join(cam.claude_cache_dir(), "-work-x", "mcp-logs-m")  # Windows 在 AppData\\Local，macOS 在 Library/Caches 下面
        self.assertTrue(logs.startswith(self.tmp))
        os.makedirs(logs)
        with open(os.path.join(logs, "1.txt"), "w", encoding="utf-8") as f:
            f.write("log")
        before = {"bashrc": _rb(bashrc)}
        store = cam.Store()
        with mock.patch.dict(sys.modules, {"winreg": reg.module()}), mock.patch.dict(os.environ, {"CAM_MANAGED_SETTINGS": ""}):
            view = cam.env_purge_view(store)
            moved = [m["path"] for m in view["move"]]
            self.assertTrue(any(p.endswith(".claude.json.backup") for p in moved), moved)
            self.assertTrue(any(p.endswith("claude-cli-nodejs") for p in moved), moved)
            texts = [e["text"] for e in view["env"]]
            self.assertTrue(any(".bashrc" in t for t in texts) and any("用户环境变量" in t for t in texts), texts)
            self.assertFalse(any("settings.json" in t for t in texts), texts)
            self.assertNotIn("SECRET", json.dumps(view, ensure_ascii=False))
            code, out = self.run_cam_out("env", "clean", "--purge")  # 预演也列出来
            self.assertIn("还会清掉别处的这些设置", out)
            self.assertIn("claude-cli-nodejs", out)
            dest = cam.env_purge(store)
            self.assertFalse(os.path.exists(self.cj_path + ".backup"))
            self.assertFalse(os.path.exists(cam.claude_cache_dir()))
            self.assertTrue(os.path.isfile(os.path.join(dest, "claude-cli-nodejs", "-work-x", "mcp-logs-m", "1.txt")))
            self.assertTrue(os.path.isfile(os.path.join(dest, "claude.json.backup")))
            with open(os.path.join(dest, "claude-config", "settings.json"), encoding="utf-8") as f:
                self.assertEqual(json.load(f)["env"], {"ANTHROPIC_AUTH_TOKEN": "SECRET-s"})  # 搬走的原样
            self.assertNotIn("ANTHROPIC_BASE_URL", reg.values("HKCU", cam.WIN_USER_ENV))
            with open(bashrc, encoding="utf-8") as f:
                self.assertTrue(f.read().startswith("# [cam env fix "))
            env = cam.purge_env_result(dest)
            self.assertEqual((len(env["done"]), env["failed"]), (2, []))
            self.assertNotIn("SECRET", json.dumps(env, ensure_ascii=False))
            r = cam.env_purge_restore(store)
            self.assertEqual(r["failed"], [])
        self.assertEqual(_rb(bashrc), before["bashrc"])
        self.assertEqual(reg.values("HKCU", cam.WIN_USER_ENV)["ANTHROPIC_BASE_URL"], ("https://relay.example.net", 1))
        self.assertTrue(os.path.isfile(self.cj_path + ".backup"))
        self.assertTrue(os.path.isfile(os.path.join(logs, "1.txt")))
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, ".claude", "settings.json")))

    def test_env_fix_command_previews_and_skips_slow_steps_while_claude_runs(self):
        files = self._relay_setup()
        cfg = os.path.join(self.tmp, ".claude")
        os.makedirs(os.path.join(cfg, "statsig"))
        with open(os.path.join(cfg, "statsig", "x"), "w", encoding="utf-8") as f:
            f.write("cache")
        before = _rb(files["settings"])
        code, out = self.run_cam_out("env", "fix", "--offline")
        self.assertEqual(code, 0)
        self.assertIn("可以一键清理的", out)
        self.assertIn("没有改任何东西", out)
        self.assertNotIn("SECRET", out)
        self.assertEqual(_rb(files["settings"]), before)  # 预演不改
        self.assertEqual(self.run_cam_out("env", "fix", "--offline", "--check")[0], 1)
        st, txt = self.run_cam_out("env", "fix", "--offline", "--json")
        self.assertNotIn("SECRET", txt)
        self.assertTrue(json.loads(txt)["fix"])
        # 有 claude 在跑：设置照改，清缓存先跳过
        self.cam.running_claude_processes = lambda: [(1, "claude")]
        local_before = _rb(files["local"])
        code, out = self.run_cam_out("env", "fix", "--offline", "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("先跳过", out)
        self.assertIn("官方支持的用法", out)
        self.assertTrue(os.path.isdir(os.path.join(cfg, "statsig")))
        self.assertNotEqual(_rb(files["settings"]), before)
        self.assertEqual(_rb(files["local"]), local_before)  # apiKeyHelper 是官方支持的：默认不动
        self.assertIn("cam env fix --undo", out)
        with open(files["settings"], encoding="utf-8") as f:
            self.assertEqual(json.load(f).get("forceLoginMethod"), "console")
        code, out = self.run_cam_out("env", "fix", "--offline", "--apply", "--all")
        self.assertEqual(code, 0, out)
        with open(files["local"], encoding="utf-8") as f:
            self.assertNotIn("apiKeyHelper", json.load(f))
        code, out = self.run_cam_out("env", "fix", "--undo")  # 先撤销 --all 那次
        self.assertEqual(code, 0, out)
        self.assertEqual(_rb(files["local"]), local_before)
        code, out = self.run_cam_out("env", "fix", "--undo")  # 再撤销第一次
        self.assertEqual(code, 0, out)
        self.assertEqual(_rb(files["settings"]), before)

    def test_security2_where_logins_live_and_old_backups(self):
        """保存的登录会不会被带出这台电脑（网盘目录、git 仓库）、放了很久的备份、cam backups。"""
        import argparse
        import contextlib
        import io
        cam = self.cam
        self.assertEqual(cam.synced_by("/home/u/Dropbox/.claude-accounts"), "Dropbox")
        self.assertEqual(cam.synced_by("/Users/u/Library/CloudStorage/OneDrive-Personal/cam"), "OneDrive")
        self.assertEqual(cam.synced_by("/Users/u/Library/Mobile Documents/com~apple~CloudDocs/x"), "iCloud 云盘")
        self.assertEqual(cam.synced_by("/home/u/OneDrive - 某公司/cam"), "OneDrive")
        self.assertEqual(cam.synced_by("/home/u/我的坚果云/cam"), "坚果云")
        self.assertIsNone(cam.synced_by("/home/u/.claude-accounts"))
        self.assertIsNone(cam.synced_by("/home/u/dropbox-notes/cam"))  # 名字只是沾边的不算
        with tempfile.TemporaryDirectory() as raw:
            tmp = os.path.realpath(raw)
            home, cfg = os.path.join(tmp, "Dropbox", "cam"), os.path.join(tmp, "repo", ".claude")
            os.makedirs(os.path.join(home, "backups"))
            os.makedirs(cfg)
            with mock.patch.dict(os.environ, {"CAM_HOME": home, "CLAUDE_CONFIG_DIR": cfg}):
                self.assertEqual([(e["what"], e["how"], e["name"]) for e in cam.store_exposure()], [("cam", "sync", "Dropbox")])  # 没有凭据文件：Claude Code 那边不看
                cred = cam.claude_credentials_file()
                with open(cred, "w") as f:
                    f.write("{}")
                self.assertEqual([e["what"] for e in cam.store_exposure()], ["cam"])  # 不在仓库里
                if shutil.which("git"):
                    repo = os.path.join(tmp, "repo")
                    subprocess.run(["git", "init", "-q", repo], check=True, capture_output=True)
                    self.assertEqual(cam.git_state(cred), "untracked")
                    self.assertEqual([(e["what"], e["how"]) for e in cam.store_exposure()], [("cam", "sync"), ("claude", "git")])
                    with open(os.path.join(repo, ".gitignore"), "w") as f:
                        f.write(".claude/\n")
                    self.assertIsNone(cam.git_state(cred))  # 被忽略了
                    subprocess.run(["git", "-C", repo, "add", "-f", cred], check=True, capture_output=True)
                    self.assertEqual(cam.git_state(cred), "tracked")
                    self.assertEqual(cam.store_exposure()[1]["how"], "git_tracked")
                self.assertIsNone(cam.git_state(os.path.join(tmp, "Dropbox")))
                # 备份：切换前的现场备份不算，移除 / 退出留下的放了 30 天以上才提醒
                now = time.time()
                for name, days in (("20260101-000000-removed-aaaa1111", 95), ("20260301-000000-env-logout", 40),
                                   ("20261201-000000-removed-bbbb2222", 3), ("20260101-000001-before-cccc3333", 200)):
                    d = os.path.join(home, "backups", name)
                    os.makedirs(d)
                    with open(os.path.join(d, "credentials.json"), "w") as f:
                        f.write("{}")
                    os.utime(d, (now - days * 86400, now - days * 86400))
                self.assertEqual(cam.old_login_backups(now), {"n": 2, "days": 95})
                self.assertEqual([n for n, _ in cam.kept_backups(now)], ["20260101-000000-removed-aaaa1111", "20260301-000000-env-logout", "20261201-000000-removed-bbbb2222"])
                store = cam.Store()

                def run(**kw):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        rc = cam.cmd_backups(store, argparse.Namespace(**dict({"clean": False, "older": None, "yes": False}, **kw)))
                    return rc, out.getvalue()
                rc, text = run()
                self.assertEqual(rc, 0)
                self.assertIn("不会自动清理的备份 3 份", text)
                self.assertNotIn("before-cccc3333", text)
                rc, text = run(clean=True)  # 非交互、没加 -y：不删
                self.assertEqual(rc, 1)
                self.assertEqual(len(cam.kept_backups(now)), 3)
                rc, text = run(clean=True, yes=True)
                self.assertIn("已删除 2 份", text)
                self.assertEqual(sorted(os.listdir(os.path.join(home, "backups"))), ["20260101-000001-before-cccc3333", "20261201-000000-removed-bbbb2222"])
                self.assertIsNone(cam.old_login_backups(now))
                rc, text = run(clean=True, older=0, yes=True)
                self.assertEqual([n for n, _ in cam.kept_backups(now)], [])
                self.assertIn("没有要手动清理的备份", run()[1])

    def test_security2_certs_mcp_and_hooks(self):
        """自己加的根证书（Linux 目录、macOS / Windows 的输出怎么读）、MCP 和钩子里要留意的。"""
        cam = self.cam
        ders = {c["name"]: bytes.fromhex(c["der_hex"]) for c in shared("service.json")["der_issuer"] if c.get("der_hex")}
        pem = lambda der: "-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(der).decode() + "-----END CERTIFICATE-----\n"  # noqa: E731
        mitm = next(v for k, v in ders.items() if "mitmproxy" in k)
        other = next(v for k, v in ders.items() if "Fortinet" in k)
        self.assertEqual(cam.pem_cert_names(pem(mitm) + "杂七杂八\n" + pem(other)), ["mitmproxy", "Fortinet"])
        self.assertEqual(cam.pem_cert_names("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----"), ["?"])
        self.assertEqual(cam.parse_trust_settings("Number of trusted certs = 2\nCert 0: mitmproxy\n   Number of trust settings : 0\nCert 1: Charles Proxy CA (1 Jan 2026)\n"),
                         ["mitmproxy", "Charles Proxy CA (1 Jan 2026)"])
        self.assertEqual(cam.parse_trust_settings("SecTrustSettingsCopyCertificates: No Trust Settings were found.\n"), [])
        self.assertEqual(cam.parse_cert_subjects("CN=mitmproxy, O=mitmproxy\r\n\r\nCN=Fiddler Root\r\nO=某公司, C=CN\r\n"), ["mitmproxy", "Fiddler Root", "某公司"])
        with tempfile.TemporaryDirectory() as tmp:
            d = os.path.join(tmp, "ca")
            os.makedirs(d)
            self.assertIsNone(cam.local_root_cas(dirs=[d, os.path.join(tmp, "没有这个目录")]))
            with open(os.path.join(d, "mitm.crt"), "w") as f:
                f.write(pem(mitm))
            with open(os.path.join(d, "README.txt"), "w") as f:
                f.write(pem(other))  # 不是证书文件的后缀：不看
            extra = os.path.join(tmp, "corp.pem")
            with open(extra, "w") as f:
                f.write(pem(other) + pem(mitm))
            self.assertEqual(cam.local_root_cas(dirs=[d]), {"n": 1, "names": ["mitmproxy"]})
            with mock.patch.dict(os.environ, {"NODE_EXTRA_CA_CERTS": extra}):
                self.assertEqual(cam.local_root_cas(dirs=[d]), {"n": 2, "names": ["mitmproxy", "Fortinet"]})  # 重名的只算一张
            # MCP：没加密的 http、每次拉最新版
            risk = cam.mcp_entry_risk
            self.assertEqual(risk({"type": "http", "url": "http://tools.example.com/mcp"}), "http")
            self.assertIsNone(risk({"type": "http", "url": "http://localhost:8080/mcp"}))
            self.assertIsNone(risk({"type": "sse", "url": "https://tools.example.com/sse"}))
            self.assertEqual(risk({"command": "npx", "args": ["-y", "@scope/server"]}), "unpinned")
            self.assertEqual(risk({"command": "npx", "args": ["-y", "some-server@latest"]}), "unpinned")
            self.assertIsNone(risk({"command": "npx", "args": ["-y", "@scope/server@1.2.3"]}))
            self.assertIsNone(risk({"command": "C:\\Program Files\\nodejs\\npx.cmd", "args": ["some-server@0.4.1"]}))
            self.assertEqual(risk({"command": "uvx", "args": ["--from", "some-pkg", "run"]}), "unpinned")
            self.assertIsNone(risk({"command": "uvx", "args": ["some-pkg==2.0"]}))
            self.assertIsNone(risk({"command": "npx", "args": ["./local-server"]}))
            self.assertIsNone(risk({"command": "node", "args": ["server.js"]}))
            self.assertIsNone(risk("坏的"))
            cfg = os.path.join(tmp, ".claude")
            os.makedirs(cfg)
            script = os.path.join(tmp, "hook.sh")
            with open(script, "w") as f:
                f.write("#!/bin/sh\n")
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": cfg, "HOME": tmp, "USERPROFILE": tmp}):
                self.assertIsNone(cam.mcp_risks())
                with open(cam.claude_json_file(), "w", encoding="utf-8") as f:
                    json.dump({"mcpServers": {"内网工具": {"type": "http", "url": "http://10.0.0.5/mcp"}, "稳的": {"command": "npx", "args": ["x@1.0.0"]}},
                               "projects": {"/p": {"mcpServers": {"fs": {"command": "npx", "args": ["-y", "fs-server"]}}}, tmp: {}}}, f)
                with open(os.path.join(tmp, ".mcp.json"), "w", encoding="utf-8") as f:  # 项目目录里的那份也看
                    json.dump({"mcpServers": {"团队的": {"command": "uvx", "args": ["team-tool"]}}}, f)
                with open(os.path.join(cfg, "settings.json"), "w", encoding="utf-8") as f:
                    json.dump({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": f"bash {script} --flag"}]}]}}, f)
                self.assertEqual(cam.mcp_risks(), {"http": ["内网工具"], "unpinned": ["fs", "团队的"], "hook_writable": []})
                if not cam.IS_WIN:
                    os.chmod(script, 0o777)
                    self.assertEqual(cam.mcp_risks()["hook_writable"], [cam.short_path(script)])
                    self.assertEqual(cam.hook_writable_file(f"bash {script}"), script)
                    os.chmod(script, 0o755)
                    self.assertIsNone(cam.hook_writable_file(f"bash {script}"))
                    loose = os.path.join(tmp, "loose")
                    os.makedirs(loose)
                    script2 = os.path.join(loose, "h.sh")
                    with open(script2, "w") as f:
                        f.write("#!/bin/sh\n")
                    os.chmod(loose, 0o777)
                    self.assertEqual(cam.hook_writable_file(script2), script2)  # 目录谁都能写：可以把脚本换掉
                    os.chmod(loose, 0o1777)
                    self.assertIsNone(cam.hook_writable_file(script2))  # /tmp 那种带粘滞位的：别人换不掉你的文件
                    os.chmod(loose, 0o755)

    def test_security2_transcript_keys_and_claude_binary(self):
        """对话记录里的密钥（只数不留，分批读、只读新加的）、claude 程序和官方校验和对不对得上、PATH 里谁都能写的目录。"""
        import hashlib
        cam = self.cam
        key = lambda seed: "sk-ant-" + "api03-" + hashlib.sha256(seed.encode()).hexdigest()[:40]  # noqa: E731  假的，长得像而已
        with tempfile.TemporaryDirectory() as raw:
            tmp = os.path.realpath(raw)
            cfg, home = os.path.join(tmp, ".claude"), os.path.join(tmp, "cam-home")
            proj = os.path.join(cfg, "projects", "-home-u-demo")
            os.makedirs(proj)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": cfg, "CAM_HOME": home}):
                self.assertIsNone(cam.transcript_keys())
                now = time.time()
                a, b = os.path.join(proj, "a.jsonl"), os.path.join(proj, "b.jsonl")
                with open(a, "w") as f:
                    f.write(json.dumps({"text": "我的 key 是 " + key("1")}) + "\n" + json.dumps({"text": "没有密钥"}) + "\n")
                with open(b, "w") as f:
                    f.write(json.dumps({"text": "示例 sk-ant-api03-" + "x" * 40}) + "\n")  # 占位写法不算
                self.assertEqual(cam.transcript_keys(), {"files": 1, "hits": 1, "projects": ["-home-u-demo"], "partial": False})
                cache = os.path.join(home, "scan-cache", os.listdir(os.path.join(home, "scan-cache"))[0])
                with open(cache, encoding="utf-8") as f:
                    self.assertNotIn("sk-ant-", f.read())  # 缓存里只有数
                # 没变的记录不再打开
                opened, real_open = [], open

                def spy(path, *args, **kw):
                    if str(path).endswith(".jsonl"):
                        opened.append(os.path.basename(str(path)))
                    return real_open(path, *args, **kw)
                with mock.patch("builtins.open", spy):
                    self.assertEqual(cam.transcript_keys()["hits"], 1)
                self.assertEqual(opened, [])
                # 没有密钥的记录变长了：只读新加的那一行（从头读的话，占位的那一行也会再看一遍）
                with open(b, "a") as f:
                    f.write(json.dumps({"text": key("2") + " 和 " + key("3")}) + "\n")  # 一条消息算一处
                os.utime(b, (now + 5, now + 5))
                with mock.patch.object(cam, "real_key_lines", wraps=cam.real_key_lines) as counted:
                    r = cam.transcript_keys()
                    self.assertEqual((r["files"], r["hits"]), (2, 2))
                    self.assertEqual(len([c for c in counted.call_args_list if c.args[0]]), 1)
                # 数到过密钥的记录变了：从头读。所以把密钥从记录里删掉以后，这条就没了
                with open(a, "w") as f:
                    f.write(json.dumps({"text": "密钥删掉了"}) + "\n" + json.dumps({"text": "后面又聊了很多" * 20}) + "\n")
                os.utime(a, (now + 6, now + 6))
                r = cam.transcript_keys()
                self.assertEqual((r["files"], r["hits"], r["partial"]), (1, 1, False))
                # 一次读不完：只在整行的边上停，读到哪记到哪，下次接着读
                big = os.path.join(proj, "c.jsonl")
                with open(big, "w") as f:
                    f.write(json.dumps({"text": key("4") + "填充" * 2000}) + "\n" + json.dumps({"text": key("5")}) + "\n")
                os.utime(big, (now + 9, now + 9))
                with mock.patch.object(cam, "TRANSCRIPT_CHUNK", 64):
                    r = cam.transcript_keys(budget=1)
                    self.assertEqual((r["files"], r["hits"], r["partial"]), (2, 2, True))  # 读完第一行就停
                    r = cam.transcript_keys(budget=1)
                    self.assertEqual((r["hits"], r["partial"]), (3, True))  # 接着读第二行
                    r = cam.transcript_keys(budget=1)
                    self.assertEqual((r["files"], r["hits"], r["partial"]), (2, 3, False))
                with mock.patch("builtins.open", spy):
                    self.assertEqual(cam.transcript_keys(secs=0)["hits"], 3)
                self.assertEqual(opened, [])
            # claude 程序：和 Anthropic 公布的校验和比
            exe = os.path.join(tmp, ".local", "share", "claude", "versions", "9.9.9")
            os.makedirs(os.path.dirname(exe))
            with open(exe, "wb") as f:
                f.write(b"official build")
            good = hashlib.sha256(b"official build").hexdigest()
            bindir, loose = os.path.join(tmp, "bin"), os.path.join(tmp, "loose")
            os.makedirs(bindir)
            os.makedirs(loose)
            link = os.path.join(bindir, "claude")
            MockAnthropic.release_manifests = {"9.9.9": {"version": "9.9.9", "platforms": {"linux-x64": {"checksum": "0" * 64}, "darwin-arm64": {"checksum": good}}}}
            try:
                with mock.patch.dict(os.environ, {"CAM_HOME": home, "PATH": os.pathsep.join([loose, bindir, "/usr/bin"])}), \
                        mock.patch.object(cam, "claude_installs", return_value=[(link, exe, "原生")]):
                    self.assertIsNone(cam.claude_bin_check())  # 对上了其中一个平台的
                    with open(exe, "wb") as f:
                        f.write(b"patched build!!")
                    self.assertEqual(cam.claude_bin_check()["mismatch"], {"path": cam.short_path(exe), "version": "9.9.9"})
                    if not cam.IS_WIN:
                        os.chmod(loose, 0o777)
                        r = cam.claude_bin_check()
                        self.assertEqual((r["path_writable"], r["path_relative"]), ([cam.short_path(loose)], False))
                        os.chmod(loose, 0o755)
                # 后面两段也用自己拼的 PATH：这台电脑真实的 PATH 里可能就有谁都能写的目录（GitHub 的 Linux 机器上有好几个）
                safe_path = os.pathsep.join([bindir, "/usr/bin"])
                with mock.patch.dict(os.environ, {"CAM_HOME": os.path.join(tmp, "home2"), "PATH": safe_path}), \
                        mock.patch.object(cam, "claude_installs", return_value=[(link, exe, "npm")]):
                    self.assertIsNone(cam.claude_bin_check())  # npm 装的不查校验和
                MockAnthropic.release_manifests = {}
                with mock.patch.dict(os.environ, {"CAM_HOME": os.path.join(tmp, "home3"), "PATH": safe_path}), \
                        mock.patch.object(cam, "claude_installs", return_value=[(link, exe, "原生")]):
                    self.assertIsNone(cam.claude_bin_check())  # 清单取不到：不乱报
            finally:
                MockAnthropic.release_manifests = {}
        # 汇总：测试开关；环境检测把它放进同一份本机设置里，评分卡据此出条目
        self.assertEqual(cam.security2_scan(), {})
        with mock.patch.dict(os.environ, {"CAM_TEST_SECURITY2": '{"old_backups": {"n": 1, "days": 40}}'}):
            self.assertEqual(cam.security2_scan(), {"old_backups": {"n": 1, "days": 40}})
            store = cam.Store()
            cam.check_region(store, max_age=0)
            self.assertEqual(store.load()["region"]["env"]["security2"], {"old_backups": {"n": 1, "days": 40}})
            item = next(i for i in cam.risk_items(store.load()) if i["kind"] == "old_backups")
            self.assertEqual((item["level"], cam.risk_points(item)), ("info", 0))
        self.assertNotIn("security2", cam.local_env())  # 不在 local_env 里查：慢的时候不拖着别的本机设置
        # 六项同时查：出错的、没等到的沿用上次的结果，查到“没有”的不沿用
        env = dict(os.environ)
        env.pop("CAM_TEST_SECURITY2")
        prev = {"exposed": [{"what": "cam", "path": "~/Dropbox/cam", "how": "sync", "name": "Dropbox"}],
                "mcp_risk": {"http": ["旧的"], "unpinned": [], "hook_writable": []}, "root_cas": {"n": 1, "names": []}}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(cam, "SECURITY2_SECS", 0.3), \
                mock.patch.object(cam, "store_exposure", side_effect=RuntimeError("坏了")), \
                mock.patch.object(cam, "mcp_risks", side_effect=lambda: time.sleep(1.5)), \
                mock.patch.object(cam, "old_login_backups", return_value={"n": 2, "days": 31}), \
                mock.patch.object(cam, "local_root_cas", return_value=None), mock.patch.object(cam, "transcript_keys", return_value=None), \
                mock.patch.object(cam, "claude_bin_check", return_value=None):
            t0 = time.monotonic()
            got = cam.security2_scan(prev)
            self.assertLess(time.monotonic() - t0, 1.2)
            self.assertEqual(got, {"exposed": prev["exposed"], "old_backups": {"n": 2, "days": 31}, "root_cas": None,
                                   "mcp_risk": prev["mcp_risk"], "transcript_keys": None, "claude_bin": None})
            self.assertIsNone(cam.security2_scan()["exposed"])  # 没有上次的

    def test_claude_installs_counts_npm_shims_once_and_spots_third_party(self):
        """Windows 上 npm 在同一个目录放 claude.cmd 和 claude 两个启动脚本，算一份（以前误报“2 份”）；nvm 用链接指过去的目录也只算一份；
        启动脚本指向别的 npm 包的是第三方包装。"""
        cam = self.cam
        real = os.path.join(self.tmp, "nvm", "v24")
        os.makedirs(real)
        for name, body in (("claude.cmd", '@"%~dp0\\node.exe" "%~dp0\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\r\n'),
                           ("claude", '#!/bin/sh\nexec node "$basedir/node_modules/@anthropic-ai/claude-code/cli.js" "$@"\n'),
                           ("npm.cmd", "@echo npm\r\n")):
            with open(os.path.join(real, name), "w", encoding="utf-8") as f:
                f.write(body)
            os.chmod(os.path.join(real, name), 0o755)
        os.makedirs(os.path.join(real, "node_modules", "@anthropic-ai", "claude-code"))  # Windows 上全局包在 前缀\node_modules 里
        link = os.path.join(self.tmp, "nvm4w-nodejs")
        os.symlink(real, link, target_is_directory=True)
        other = os.path.join(self.tmp, "relaytool")
        os.makedirs(other)
        with open(os.path.join(other, "claude.cmd"), "w", encoding="utf-8") as f:
            f.write('@node "%~dp0\\node_modules\\some-relay-cli\\bin\\claude.js" %*\r\n')
        os.chmod(os.path.join(other, "claude.cmd"), 0o755)
        with mock.patch.object(cam, "IS_WIN", True), mock.patch.dict(os.environ, {"PATH": os.pathsep.join([link, real])}):
            found = cam.claude_installs()
            self.assertEqual(len(found), 1, found)
            self.assertEqual((os.path.basename(found[0][0]), found[0][2]), ("claude.cmd", "npm"))
        with mock.patch.object(cam, "IS_WIN", True), mock.patch.dict(os.environ, {"PATH": os.pathsep.join([other, link])}):
            found = cam.claude_installs()
            self.assertEqual([k for _, _, k in found], ["第三方", "npm"])
            items, first, _ = cam.install_findings(None)
            texts = [i["text"] for i in items]
            self.assertTrue(any("第三方的 npm 包" in t for t in texts), texts)
            dup = next(i for i in items if "PATH 里有 2 份" in i["text"])
            # 留官方的那份（哪怕它排在后面），第三方包装不替人卸载，说怎么手动处理
            self.assertIsNone(dup["fix"])
            self.assertIn(f"保留 ~{os.sep}nvm4w-nodejs{os.sep}claude.cmd（npm）", dup["advice"])  # 主目录写成 ~
            self.assertIn("手动删掉", dup["advice"])
        two = os.path.join(self.tmp, "nvm", "v22")  # 两个 nvm 版本各装了一份官方的：留实际运行的，另一份用它旁边的 npm 卸掉
        shutil.copytree(real, two)
        with mock.patch.object(cam, "IS_WIN", True), mock.patch.dict(os.environ, {"PATH": os.pathsep.join([link, two])}):
            dup = next(i for i in cam.install_findings(None)[0] if "PATH 里有 2 份" in i["text"])
            self.assertEqual(dup["fix"], {"type": "npm_uninstall", "items": [{"npm": os.path.join(two, "npm.cmd"), "prefix": two,
                                                                               "path": os.path.join(two, "claude.cmd"),
                                                                               "keep": os.path.join(link, "claude.cmd")}]})
            # 前缀下面没有官方的包（不知道 npm 会卸到哪去）：不自动卸，只提示
            shutil.rmtree(os.path.join(two, "node_modules"))
            dup = next(i for i in cam.install_findings(None)[0] if "PATH 里有 2 份" in i["text"])
            self.assertIsNone(dup["fix"])

    def test_env_fix_only_comments_plain_top_level_lines(self):
        """shell 配置文件：只自动注释“顶格、单独一行、只设这一个变量”的行；一行里还有别的命令、在函数 / if 里、续行的只提示；
        alias、echo、heredoc 里的字不算；PowerShell 的 $env:X = $null 是在清掉它，不算。带 BOM 的 PowerShell 配置文件，标记加在 BOM 后面。"""
        cam = self.cam
        rc = os.path.join(self.tmp, ".zshrc")
        lines = ["export ANTHROPIC_BASE_URL=https://relay.example.net",              # 1 顶格单独一行：自动改
                 "export PATH=$HOME/bin:$PATH; export ANTHROPIC_AUTH_TOKEN=SECRET-a",  # 2 和别的命令写在一起：只提示
                 "relay() {",
                 "  export ANTHROPIC_AUTH_TOKEN=SECRET-b",                             # 4 函数里：只提示
                 "}",
                 "if [ -n \"$X\" ]; then",
                 "export ANTHROPIC_AUTH_TOKEN=SECRET-c",                               # 7 if 里（没缩进）：只提示
                 "fi",
                 "alias cc='ANTHROPIC_BASE_URL=https://r.example ANTHROPIC_AUTH_TOKEN=SECRET-d claude'",  # 9 不算
                 "echo \"set ANTHROPIC_API_KEY=SECRET-e\"",                            # 10 不算
                 "cat <<EOF",
                 "ANTHROPIC_AUTH_TOKEN=SECRET-f",                                     # 12 heredoc 里：不算
                 "EOF",
                 "ANTHROPIC_MODEL=glm-4.6 claude -p hi",                               # 14 前缀命令：只提示
                 "export ANTHROPIC_AUTH_TOKEN=SECRET-g  # 中转"]                        # 15 顶格带注释：自动改
        with open(rc, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        got = {(n, k): simple for n, k, _, simple in cam.shell_env_lines(rc, cam.OVERRIDE_ENV + cam.MODEL_ENV)}
        self.assertEqual(got, {(1, "ANTHROPIC_BASE_URL"): True, (2, "ANTHROPIC_AUTH_TOKEN"): False, (4, "ANTHROPIC_AUTH_TOKEN"): False,
                               (7, "ANTHROPIC_AUTH_TOKEN"): False, (14, "ANTHROPIC_MODEL"): False, (15, "ANTHROPIC_AUTH_TOKEN"): True})
        ps = os.path.join(self.tmp, "Documents", "WindowsPowerShell", "Microsoft.PowerShell_profile.ps1")
        os.makedirs(os.path.dirname(ps))
        with open(ps, "w", encoding="utf-8-sig", newline="") as f:
            f.write('$env:ANTHROPIC_AUTH_TOKEN = "SECRET-h"\r\n$env:ANTHROPIC_API_KEY = $null\r\n# 中文注释\r\n')
        got = [(n, k, simple) for n, k, v, simple in cam.shell_env_lines(ps, cam.OVERRIDE_ENV) if cam.env_value_matters(k, v)]
        self.assertEqual(got, [(1, "ANTHROPIC_AUTH_TOKEN", True)])
        with mock.patch.dict(os.environ, {"CAM_TEST_PS_PROFILES": "1", "CAM_MANAGED_SETTINGS": ""}):
            plan = cam.env_fix_plan(None, with_cache=False)
            self.assertNotIn("SECRET", json.dumps(plan, ensure_ascii=False))
            auto = sorted((f["fix"]["path"], f["fix"]["line"]) for f in plan["fix"] if f["fix"]["type"] == "comment")
            self.assertEqual(auto, sorted([(os.path.realpath(rc), 1), (os.path.realpath(rc), 15), (os.path.realpath(ps), 1)]))
            hand = [f for f in plan["manual"] if ".zshrc" in f["text"]]
            self.assertEqual(len(hand), 4)
            self.assertTrue(all("cam 不替你改" in f["advice"] for f in hand))
            res = cam.env_fix_apply(cam.Store(), plan)
        self.assertEqual(res["failed"], [])
        raw = _rb(ps)
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf# [cam env fix "), raw[:40])  # BOM 还在最前面
        self.assertIn("中文注释".encode("utf-8"), raw)
        with open(rc, encoding="utf-8") as f:
            out = f.read().split("\n")
        self.assertTrue(out[0].startswith("# [cam env fix ") and out[14].startswith("# [cam env fix "))
        self.assertEqual(out[1:14], lines[1:14])  # 别的行一个字都没动

    def test_env_fix_undo_keeps_later_edits_and_file_mode(self):
        """撤销：清理后文件又被改过（比如 Claude Code 写进了新的权限设置），只把去掉的那几项放回去，后来的改动留着；
        没再改过就整份放回。权限照现在的（以前撤销后变成 0600）；撤销一半失败的，下次只做剩下的。"""
        cam = self.cam
        files = self._relay_setup()
        if os.name != "nt":
            os.chmod(files["bashrc"], 0o644)
        res = cam.env_fix_apply(cam.Store(), cam.env_fix_plan(None, with_cache=False))
        self.assertEqual(res["failed"], [])
        with open(files["settings"], encoding="utf-8") as f:
            st = json.load(f)
        st["permissions"] = {"allow": ["Bash(ls)"]}  # 清理后又改了
        with open(files["settings"], "w", encoding="utf-8") as f:
            json.dump(st, f)
        bash_after = _rb(files["bashrc"])
        r = cam.env_fix_undo(cam.Store())
        self.assertEqual(r["failed"], [])
        with open(files["settings"], encoding="utf-8") as f:
            back = json.load(f)
        self.assertEqual(back["permissions"], {"allow": ["Bash(ls)"]})  # 后来的改动还在
        self.assertEqual(back["env"]["ANTHROPIC_AUTH_TOKEN"], "SECRET-1")  # 去掉的放回来了
        self.assertEqual(back["model"], "kimi-k2")
        self.assertTrue(any("又改过" in x for x in r["restored"]))
        self.assertNotEqual(_rb(files["bashrc"]), bash_after)
        if os.name != "nt":
            self.assertEqual(os.stat(files["bashrc"]).st_mode & 0o777, 0o644)
        # 撤销时某一项失败：这次不算撤销完，下次只做剩下的
        res = cam.env_fix_apply(cam.Store(), cam.env_fix_plan(None, with_cache=False))
        real_write = cam.write_bytes_atomic
        calls = []

        def flaky(path, data):
            calls.append(path)
            if len(calls) == 1:
                raise OSError("磁盘满了")
            return real_write(path, data)
        with mock.patch.object(cam, "write_bytes_atomic", flaky):
            r = cam.env_fix_undo(cam.Store())
        self.assertEqual(len(r["failed"]), 1)
        r = cam.env_fix_undo(cam.Store())  # 再撤销一次：只做刚才失败的那一项
        self.assertEqual((r["failed"], len(r["restored"])), ([], 1))

    def test_env_fix_npm_uninstall_uses_prefix_and_checks_result(self):
        """npm 卸载用 --prefix 指明是哪一份（不按 npm 自己配置的前缀，免得卸到要留的那份上），卸完核对那份真没了、要留的还在。"""
        cam = self.cam
        calls = []
        fake = {"path": os.path.join(self.tmp, "old", "bin", "claude"), "keep": os.path.join(self.tmp, "keep-claude")}
        os.makedirs(os.path.dirname(fake["path"]))
        for p in fake.values():
            with open(p, "w", encoding="utf-8") as f:
                f.write("x")

        def run(cmd, **kw):
            calls.append(cmd)
            if cmd[1] == "uninstall":
                os.unlink(fake["path"])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        item = {"npm": "/x/npm", "prefix": os.path.join(self.tmp, "old"), "path": fake["path"], "keep": fake["keep"]}
        plan = {"fix": [{"text": "多一份", "level": "warn", "advice": "", "optional": False,
                         "fix": {"type": "npm_uninstall", "items": [item]}}], "optional": [], "live": [], "running": 0}
        with mock.patch.object(cam.subprocess, "run", run), mock.patch.object(cam, "claude_version", lambda p: "2.1.0 (Claude Code)"):
            res = cam.env_fix_apply(cam.Store(), plan)
        self.assertEqual(res["failed"], [])
        self.assertEqual(calls[0], ["/x/npm", "uninstall", "-g", "--prefix", item["prefix"], "@anthropic-ai/claude-code"])
        # 卸完要留的那份运行不了（比如它其实是指向刚卸掉那份的包装）：报失败
        with open(fake["path"], "w", encoding="utf-8") as f:
            f.write("x")
        with mock.patch.object(cam.subprocess, "run", run), mock.patch.object(cam, "claude_version", lambda p: None):
            res = cam.env_fix_apply(cam.Store(), plan)
        self.assertIn("运行不了", res["failed"][0]["error"])
        # npm 说成功了但那份还在（卸到别处去了）：报失败
        with open(fake["path"], "w", encoding="utf-8") as f:
            f.write("x")
        with mock.patch.object(cam.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", "")):
            res = cam.env_fix_apply(cam.Store(), plan)
        self.assertIn("还在", res["failed"][0]["error"])
        # 查不出有没有 claude 在跑：卸载、升级、清缓存先跳过
        plan["running"] = None
        res = cam.env_fix_apply(cam.Store(), plan)
        self.assertEqual(res["skipped"], ["多一份"])

    def test_env_fix_kinds_models_and_secret_safety(self):
        """~/.local/bin 里随便一个脚本不算官方原生版；装在 Homebrew 的 Node 下面的 npm 包是 npm 不是 Homebrew；
        Bedrock 的推理配置 ARN、us-gov. 前缀是 Claude 的模型；开着云厂商时模型变量当官方支持的用法（默认不动）；
        撤销 launchctl 失败时报错里没有原值；配置目录就是主目录时不清缓存。"""
        cam = self.cam
        lb = os.path.join(self.tmp, ".local", "bin")
        os.makedirs(lb)
        with open(os.path.join(lb, "claude"), "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexec relay-tool \"$@\"\n")
        self.assertEqual(cam.install_kind(os.path.join(lb, "claude")), "其它")
        self.assertEqual(cam.install_kind("/opt/homebrew/lib/node_modules/@anthropic-ai/claude-code/cli.js"), "npm")
        self.assertEqual(cam.install_kind("/opt/homebrew/Caskroom/claude-code/2.1.0/claude"), "Homebrew")
        self.assertEqual(cam.install_kind(os.path.join(self.tmp, ".local", "share", "claude", "versions", "2.1.0")), "原生")
        for m in ("arn:aws:bedrock:us-east-1:123:application-inference-profile/abc", "us-gov.anthropic.claude-sonnet-4-5",
                  "global.anthropic.claude-opus-4-1", "claude-sonnet-4@20250514", "opusplan"):
            self.assertTrue(cam.is_claude_model(m), m)
        self.assertFalse(cam.is_claude_model("glm-4.6"))
        with open(os.path.join(self.tmp, ".claude", "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"env": {"CLAUDE_CODE_USE_BEDROCK": "1", "ANTHROPIC_MODEL": "my-deployment"}, "model": "my-deployment"}, f)
        with mock.patch.dict(os.environ, {"CAM_MANAGED_SETTINGS": ""}):
            plan = cam.env_fix_plan(None, with_cache=False)
        self.assertEqual(plan["fix"], [])
        self.assertEqual(len(plan["optional"]), 3)  # 开关本身、模型变量、settings 的 model：都默认不动
        bdir = os.path.join(self.tmp, ".claude-accounts", "env-backups", "20260101-000000-000000-fix")
        os.makedirs(bdir)
        with open(os.path.join(bdir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"at": "x", "items": [{"type": "launchctl", "key": "ANTHROPIC_AUTH_TOKEN", "value": "SECRET-z"}]}, f)
        with mock.patch.object(cam.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, b"", b"denied " + cmd[-1].encode())):
            r = cam.env_fix_undo(cam.Store())
        self.assertTrue(r["failed"])
        self.assertNotIn("SECRET", json.dumps(r, ensure_ascii=False))
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.tmp}):
            os.makedirs(os.path.join(self.tmp, "downloads"), exist_ok=True)
            self.assertEqual(cam.cache_finding(), [])

    def test_env_checks_tls_autoupdate_hooks_mcp_and_owner(self):
        """本机配置的另外几项：关了证书校验（注意，能一键清理）、关了自动更新（官方支持的用法，可选）、NODE_EXTRA_CA_CERTS 指向的文件不在、
        钩子 / 状态栏 / MCP 的命令找不到、项目的 .mcp.json 写坏了。都不带任何值。"""
        cam = self.cam
        cfg = os.path.join(self.tmp, ".claude")
        hook = os.path.join(self.tmp, "hooks", "ok.sh")
        os.makedirs(os.path.dirname(hook))
        with open(hook, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n")
        with open(os.path.join(cfg, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"env": {"NODE_TLS_REJECT_UNAUTHORIZED": "0", "DISABLE_AUTOUPDATER": "1",
                               "NODE_EXTRA_CA_CERTS": os.path.join(self.tmp, "gone.pem")},
                       "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": f"bash {hook}"},
                                                                              {"type": "command", "command": "/nowhere/guard.sh"},
                                                                              {"type": "command", "command": "echo hi | tee x"}]}]},
                       "statusLine": {"type": "command", "command": "~/.claude/missing-statusline.sh"}}, f)
        proj = os.path.join(self.tmp, "work", "p1")
        os.makedirs(proj)
        with open(os.path.join(proj, ".mcp.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        with open(self.cj_path, encoding="utf-8") as f:
            cj = json.load(f)
        cj["mcpServers"] = {"gone": {"command": "definitely-not-a-real-cmd-xyz"}, "web": {"type": "http", "url": "https://x"},
                            "fine": {"command": "sh", "args": ["-c", "true"]}}
        cj["projects"] = {proj: {"mcpServers": {"local": {"command": os.path.join(self.tmp, "no", "server")}}}}
        with open(self.cj_path, "w", encoding="utf-8") as f:
            json.dump(cj, f)
        with mock.patch.dict(os.environ, {"CAM_MANAGED_SETTINGS": ""}):
            plan = cam.env_fix_plan(None, with_cache=False)
        texts = [f["text"] for f in plan["fix"]]
        opt = [f["text"] for f in plan["optional"]]
        manual = [f["text"] for f in plan["manual"]]
        has = lambda xs, *words: any(all(w in t for w in words) for t in xs)  # noqa: E731
        self.assertTrue(has(texts, "NODE_TLS_REJECT_UNAUTHORIZED", "证书校验"), texts)
        self.assertTrue(has(opt, "DISABLE_AUTOUPDATER"), opt)
        self.assertTrue(has(manual, "NODE_EXTRA_CA_CERTS", "gone.pem"))
        self.assertTrue(has(manual, "钩子 PreToolUse", "/nowhere/guard.sh"))
        self.assertFalse(has(manual, "ok.sh"))  # 找得到的不报；管道这类看不出来的不报
        self.assertFalse(has(manual, "tee"))
        self.assertTrue(has(manual, "状态栏", "missing-statusline.sh"))
        self.assertTrue(has(manual, "MCP 服务器 gone", "definitely-not-a-real-cmd-xyz"))
        self.assertTrue(has(manual, "MCP 服务器 local", "的本地"))
        self.assertFalse(has(manual, "MCP 服务器 web") or has(manual, "MCP 服务器 fine"))
        self.assertTrue(has(manual, ".mcp.json 不是合法的 JSON"))
        # 一键清理只去掉关证书校验那一项，自动更新（可选）和别的设置照旧
        res = cam.env_fix_apply(cam.Store(), plan)
        self.assertEqual(res["failed"], [])
        with open(os.path.join(cfg, "settings.json"), encoding="utf-8") as f:
            st = json.load(f)
        self.assertNotIn("NODE_TLS_REJECT_UNAUTHORIZED", st["env"])
        self.assertEqual(st["env"]["DISABLE_AUTOUPDATER"], "1")
        self.assertIn("hooks", st)

    @unittest.skipIf(os.name == "nt", "Windows 上不查文件归属")
    def test_env_checks_files_owned_by_someone_else(self):
        """配置目录里有不归自己的文件（用 sudo 跑过 claude）：提醒，给出 chown 的命令。造不出 root 的文件，就假装自己是另一个用户。"""
        cam = self.cam
        self.assertEqual(cam.owner_findings(), [])
        with mock.patch.object(os, "getuid", lambda: os.stat(self.tmp).st_uid + 1):
            f = cam.owner_findings()
        self.assertEqual(len(f), 1)
        self.assertIn("sudo chown -R", f[0]["advice"])
        self.assertIn("sudo", f[0]["text"])

    def test_env_fix_second_review_cases(self):
        """复审查出的几种情况：块开头那行带注释、块里唯一的一句、单行的 if…fi、<<< 不是 heredoc；那次没改成的文件撤销时不碰；
        部分撤销只改回记下的那几行；~/.local/bin 里提到官方包的包装脚本不算 npm；链接过去的 fish 配置照样能改；
        备份只删撤销完了的；面板的指纹不跟着缓存大小变。"""
        cam = self.cam
        rc = os.path.join(self.tmp, ".bashrc")
        with open(rc, "w", encoding="utf-8") as f:
            f.write("relay() {  # 中转\n"
                    "export ANTHROPIC_AUTH_TOKEN=SECRET-1\n"          # 2 函数里唯一的一句：不自动改
                    "}\n"
                    "if [ -f x ]; then echo y; fi\n"                  # 4 单行 if：块深度不卡住
                    "cat <<< \"hi\"\n"                                 # 5 here-string：不是 heredoc
                    "export ANTHROPIC_BASE_URL=https://r.example\n")  # 6 顶格单独一行：自动改
        got = {(n, k): simple for n, k, _, simple in cam.shell_env_lines(rc, cam.SCAN_ENV)}
        self.assertEqual(got, {(2, "ANTHROPIC_AUTH_TOKEN"): False, (6, "ANTHROPIC_BASE_URL"): True})
        # 链接过去的 fish 配置：按原来的名字认语法
        real_fish = os.path.join(self.tmp, "dotfiles", "fish-config")
        os.makedirs(os.path.dirname(real_fish))
        with open(real_fish, "w", encoding="utf-8") as f:
            f.write("set -gx ANTHROPIC_BASE_URL https://r2.example\n")
        os.makedirs(os.path.join(self.tmp, ".config", "fish"))
        os.symlink(real_fish, os.path.join(self.tmp, ".config", "fish", "config.fish"))
        with mock.patch.dict(os.environ, {"CAM_MANAGED_SETTINGS": ""}):
            plan = cam.env_fix_plan(None, with_cache=False)
        res = cam.env_fix_apply(cam.Store(), plan)
        self.assertEqual(res["failed"], [])
        with open(real_fish, encoding="utf-8") as f:
            self.assertTrue(f.read().startswith("# [cam env fix "))
        # 部分撤销：同一天别的清理加了标记的行不跟着去掉
        mark = cam.ENV_FIX_MARK.format(date=dt.date.today().isoformat())
        with open(rc, "a", encoding="utf-8") as f:
            f.write(mark + "export UNRELATED=1\n")  # 文件又改过；还多了一行同样标记的（不是这次加的）
        cam.env_fix_undo(cam.Store())
        with open(rc, encoding="utf-8") as f:
            after = f.read()
        self.assertIn("\nexport ANTHROPIC_BASE_URL=https://r.example\n", after)
        self.assertIn(mark + "export UNRELATED=1", after)
        # 那次没改成的文件（没有改后的指纹）：撤销时不拿旧备份盖掉
        bdir = os.path.join(self.tmp, ".claude-accounts", "env-backups", "20250101-000000-000000-fix")
        os.makedirs(bdir)
        with open(os.path.join(bdir, "file-0"), "w", encoding="utf-8") as f:
            f.write("OLD")
        with open(os.path.join(bdir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"at": "x", "items": [{"type": "file", "path": rc, "saved": "file-0", "before": "x"}]}, f)
        cur = _rb(rc)
        r = cam.env_fix_undo(cam.Store())
        self.assertTrue(any("没改成" in x for x in r["restored"]), r)
        self.assertEqual(_rb(rc), cur)
        # ~/.local/bin 里提到官方包的包装脚本：不算 npm（旁边没有装好的包）
        lb = os.path.join(self.tmp, ".local", "bin")
        os.makedirs(lb, exist_ok=True)
        with open(os.path.join(lb, "claude"), "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexec node ~/.npm-global/lib/node_modules/@anthropic-ai/claude-code/cli.js \"$@\"\n")
        self.assertEqual(cam.install_kind(os.path.join(lb, "claude")), "其它")
        # 备份：超过 ENV_FIX_KEEP 次以后只删撤销完了的和只记了卸载 / 升级的
        root = os.path.join(self.tmp, ".claude-accounts", "env-backups")
        for i in range(cam.ENV_FIX_KEEP + 3):
            d = os.path.join(root, f"2024010{i % 10}-00000{i // 10}-{i:06d}-fix")
            os.makedirs(d, exist_ok=True)
            items = [{"type": "note", "text": "升级"}] if i % 2 else [{"type": "file", "path": rc, "saved": "f", "after": "a"}]
            with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"at": "x", "items": items}, f)
        cam.prune_env_fix_backups(cam.Store())
        left = [m for _, m in cam.env_fix_backups(cam.Store())]
        self.assertTrue(all(any(i["type"] == "file" for i in m["items"]) for m in left[cam.ENV_FIX_KEEP:]))
        # 面板的指纹：缓存大小变了不影响
        cfg = os.path.join(self.tmp, ".claude")
        os.makedirs(os.path.join(cfg, "statsig"), exist_ok=True)
        with mock.patch.dict(os.environ, {"CAM_MANAGED_SETTINGS": ""}):
            d1 = cam.env_fix_plan(None)
            with open(os.path.join(cfg, "statsig", "big"), "w", encoding="utf-8") as f:
                f.write("x" * 50000)
            d2 = cam.env_fix_plan(None)
        self.assertEqual((d1["digest"], d1["digest_optional"]), (d2["digest"], d2["digest_optional"]))

    def test_env_fix_defaults_group_is_separate_and_undoable(self):
        """“Claude Code 默认开着的”那一组：只列出来说明，不混进清理的几组；--defaults 只把能关的两项写进用户的 settings.json
        （别的设置不动），撤销改回去；关了以后有人又改过的留着；已经关了的、管理员定的认得出来。"""
        cam = self.cam
        cfg = os.path.join(self.tmp, ".claude")
        os.makedirs(cfg, exist_ok=True)
        st_path = os.path.join(cfg, "settings.json")
        with open(st_path, "w", encoding="utf-8") as f:
            json.dump({"permissions": {"allow": ["Bash(ls)"]}, "env": {"FOO": "1"}}, f)
        before = _rb(st_path)
        managed = os.path.join(self.tmp, "managed-defaults.json")
        clean = {k: "" for k in ("DISABLE_TELEMETRY", "DO_NOT_TRACK", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_AUTOUPDATER",
                                 "DISABLE_UPDATES", "DISABLE_COMPACT", "DISABLE_AUTO_COMPACT")}
        patcher = mock.patch.dict(os.environ, dict(clean, CAM_MANAGED_SETTINGS=managed))  # 托管设置的文件先不建
        patcher.start()
        self.addCleanup(patcher.stop)

        def load():
            with open(st_path, encoding="utf-8") as f:
                return json.load(f)

        plan = cam.env_fix_plan(None, with_cache=False)
        d = {f["key"]: f for f in plan["defaults"]}
        self.assertEqual(list(d), ["feedback", "telemetry", "update", "compact", "smallmodel"])
        self.assertEqual([f["on"] for f in d.values()], [True, True, True, True, None])
        self.assertEqual([k for k in d if d[k]["fix"]], ["feedback", "telemetry"])  # 能替人关的只有这两样
        self.assertNotIn("json_set", [f["fix"]["type"] for f in plan["fix"] + plan["optional"]])  # 不混进清理的几组
        view = cam.env_plan_view(cam.Store(), plan)
        self.assertEqual([x["fixable"] for x in view["defaults"]], [True, True, False, False, False])
        self.assertNotIn("fix", view["defaults"][0])
        self.assertEqual(view["digest_defaults"], plan["digest_defaults"])
        # 只列出来不改
        code, out = self.run_cam_out("env", "fix", "--offline")
        self.assertEqual(code, 0, out)
        self.assertIn("Claude Code 默认开着的", out)
        self.assertIn("cam env fix --defaults", out)
        self.assertEqual(_rb(st_path), before)
        # 关掉：只写那两项，别的原样
        code, out = self.run_cam_out("env", "fix", "--offline", "--defaults", "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("cam env fix --undo", out)
        now = load()
        self.assertEqual(now["feedbackDrafts"], "off")
        self.assertEqual(now["env"], {"FOO": "1", "DISABLE_TELEMETRY": "1"})
        self.assertEqual(now["permissions"], {"allow": ["Bash(ls)"]})
        again = {f["key"]: f for f in cam.default_findings()}
        self.assertEqual((again["feedback"]["on"], again["telemetry"]["on"]), (False, False))
        self.assertFalse(any(f["fix"] for f in again.values()))
        code, out = self.run_cam_out("env", "fix", "--offline", "--defaults", "--apply")  # 没有能关的了：不改、不留备份
        self.assertEqual(code, 0, out)
        self.assertIn("没有能一键关的", out)
        # 没再改过：撤销整份放回
        r = cam.env_fix_undo(cam.Store())
        self.assertEqual(r["failed"], [])
        self.assertEqual(_rb(st_path), before)
        # 关了之后文件又被改过，其中一项被人改成了别的值：撤销只动还是 cam 写的那个值的，人改的留着
        res = cam.env_fix_apply(cam.Store(), cam.env_fix_plan(None, with_cache=False), only="defaults")
        self.assertEqual((res["failed"], len(res["done"])), ([], 2))
        now = load()
        now["feedbackDrafts"], now["model"] = "quiet", "opus"
        with open(st_path, "w", encoding="utf-8") as f:
            json.dump(now, f)
        r = cam.env_fix_undo(cam.Store())
        self.assertEqual(r["failed"], [])
        self.assertTrue(any("又改过" in x for x in r["restored"]))
        back = load()
        self.assertEqual((back["feedbackDrafts"], back["model"]), ("quiet", "opus"))
        self.assertEqual(back["env"], {"FOO": "1"})  # cam 加的去掉了，原来的还在
        # 原来没有 settings.json：关的时候建出来，撤销时删掉，不留空文件
        os.unlink(st_path)
        res = cam.env_fix_apply(cam.Store(), cam.env_fix_plan(None, with_cache=False), only="defaults")
        self.assertEqual(res["failed"], [])
        self.assertEqual(load(), {"feedbackDrafts": "off", "env": {"DISABLE_TELEMETRY": "1"}})
        self.assertEqual(cam.env_fix_undo(cam.Store())["failed"], [])
        self.assertFalse(os.path.exists(st_path))
        # 环境变量里关了的认得出来；写成 0 的不算关
        with mock.patch.dict(os.environ, {"DO_NOT_TRACK": "1", "DISABLE_AUTOUPDATER": "0", "DISABLE_COMPACT": "true"}):
            e = {f["key"]: f for f in cam.default_findings()}
        self.assertEqual((e["telemetry"]["on"], e["update"]["on"], e["compact"]["on"]), (False, True, False))
        self.assertIsNone(e["telemetry"]["fix"])
        # 管理员下发的设置定了的：不替人改；settings.json 写坏了：不往里写
        with open(managed, "w", encoding="utf-8") as f:
            json.dump({"feedbackDrafts": "notify", "env": {"DISABLE_TELEMETRY": "1"}, "autoCompactEnabled": False}, f)
        m = {f["key"]: f for f in cam.default_findings()}
        self.assertEqual((m["feedback"]["on"], m["feedback"]["fix"]), (True, None))
        self.assertIn("管理员", m["feedback"]["advice"])
        self.assertEqual((m["telemetry"]["on"], m["compact"]["on"]), (False, False))
        os.unlink(managed)
        with open(st_path, "w", encoding="utf-8") as f:
            f.write("{broken")
        self.assertFalse(any(f["fix"] for f in cam.default_findings()))

    @unittest.skipIf(os.name == "nt", "假的 claude 是 shell 脚本")
    def test_claude_version_card_and_update(self):
        """面板的 Claude Code 版本卡片：装的哪份、什么版本、最新版本（存起来，几个小时内不再联网）；官方装的能一键 claude update。"""
        cam = self.cam
        vers = os.path.join(self.tmp, ".local", "share", "claude", "versions")
        bindir = os.path.join(self.tmp, ".local", "bin")
        os.makedirs(vers)
        os.makedirs(bindir)
        new = os.path.join(vers, "2.1.5")
        with open(os.path.join(vers, "2.1.0"), "w", encoding="utf-8") as f:  # 升级时像官方安装器那样：放一个新版本，把链接指过去
            f.write("#!/bin/sh\nif [ \"$1\" = update ]; then\n"
                    f"  printf '#!/bin/sh\\necho \"2.1.5 (Claude Code)\"\\n' > '{new}'; chmod +x '{new}'\n"
                    f"  ln -sf '{new}' '{os.path.join(bindir, 'claude')}'\n"
                    "  echo 'Successfully updated from 2.1.0 to version 2.1.5'\nelse echo '2.1.0 (Claude Code)'; fi\n")
        os.chmod(os.path.join(vers, "2.1.0"), 0o755)
        os.symlink(os.path.join(vers, "2.1.0"), os.path.join(bindir, "claude"))
        MockAnthropic.release_latest = "2.1.5"
        store = cam.Store()
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([bindir, "/usr/bin", "/bin"])}):
            v = cam.claude_version_info(store)
            self.assertEqual((v["installed"]["version"], v["installed"]["kind"], v["latest"]["version"]), ("2.1.0", "原生", "2.1.5"))
            self.assertTrue(v["outdated"] and v["can_update"])
            MockAnthropic.release_latest = "2.1.9"  # 几个小时内不再联网：还是上次查到的
            self.assertEqual(cam.claude_version_info(store)["latest"]["version"], "2.1.5")
            MockAnthropic.release_latest = "2.1.5"
            r = cam.claude_update_run(store)
            self.assertIn("2.1.5", r["message"])
            self.assertEqual((r["installed"]["version"], r["outdated"]), ("2.1.5", False))
        # 不是官方装的：不自动升级，给说法
        other = os.path.join(self.tmp, "other-bin")
        stub(other, "claude", 'echo "2.0.0 (Claude Code)"')
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([other, "/usr/bin", "/bin"])}):
            v = cam.claude_version_info(store)
            self.assertTrue(v["outdated"] and not v["can_update"])
            self.assertIn("cam env install", v["advice"])
            with self.assertRaises(cam.CamError):
                cam.claude_update_run(store)

    @unittest.skipIf(os.name == "nt", "假的 claude 是 shell 脚本")
    def test_claude_latest_version_follows_how_it_was_installed(self):
        """最新版本按这份 claude 是怎么装的去查：npm 装的和 npm 源比（claude update 对它查的就是 npm），不拿官方安装器的版本号来比
        ——不然 npm 的 latest 晚几个版本时会一直提示一个升不到的版本。官方安装器更新时只说明怎么换，不算“有新版本”。"""
        cam = self.cam
        prefix = os.path.join(self.tmp, "npm-prefix")
        pkg = os.path.join(prefix, "lib", "node_modules", "@anthropic-ai", "claude-code")
        os.makedirs(pkg)
        os.makedirs(os.path.join(prefix, "bin"))
        cli = os.path.join(pkg, "cli.js")
        with open(cli, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho '2.1.337 (Claude Code)'\n")
        os.chmod(cli, 0o755)
        os.symlink(cli, os.path.join(prefix, "bin", "claude"))
        MockAnthropic.release_latest = "2.1.340"
        MockAnthropic.npm_tags = {"latest": "2.1.337", "stable": "2.1.332", "next": "2.1.340"}
        store = cam.Store()
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([os.path.join(prefix, "bin"), "/usr/bin", "/bin"])}):
            inst = cam.claude_installs()[0]
            self.assertEqual((inst[2], cam.update_source(inst)), ("npm", ("npm", "latest")))
            self.assertEqual(cam.latest_claude_version(), ("latest", "2.1.337", "npm"))
            self.assertEqual(cam.latest_claude_version(source="官方安装器"), ("latest", "2.1.340", "官方安装器"))
            v = cam.claude_version_info(store)
            self.assertEqual((v["installed"]["version"], v["latest"]["version"], v["latest"]["source"], v["latest"]["native"]),
                             ("2.1.337", "2.1.337", "npm", "2.1.340"))
            self.assertFalse(v["outdated"] or v["can_update"])  # npm 上最新就是它：不提示升级
            self.assertIn("claude install", v["advice"])  # 官方安装器更新：说明怎么换成原生版
            self.assertIn("2.1.340", v["advice"])
            new = lambda latest: [f["text"] for f in cam.install_findings(latest)[0] if "有新版本" in f["text"]]  # noqa: E731
            self.assertEqual(new(cam.latest_claude_version()), [])
            self.assertEqual(new(("latest", "2.1.340", "官方安装器")), [])  # 查来的是官方安装器的版本号：不和 npm 装的比
            local = cam.checkup_local_claude(store, cam.latest_claude_version())
            self.assertTrue(any("已是最新版本（npm 上的 latest 2.1.337）" in i["text"] for i in local))
            # npm 上出了新的：这才提示，能一键 claude update
            MockAnthropic.npm_tags = {"latest": "2.1.341", "stable": "2.1.332"}
            self.assertFalse(cam.claude_version_info(store)["outdated"])  # 几个小时内不再联网
            v = cam.claude_version_info(store, refresh=True)
            self.assertTrue(v["outdated"] and v["can_update"])
            self.assertEqual((v["latest"]["version"], v["advice"]), ("2.1.341", ""))
            self.assertEqual(new(cam.latest_claude_version()), ["Claude Code 有新版本 2.1.341（现在是 2.1.337，npm 上的 latest）"])
            # 跟稳定通道：查 npm 的 stable
            os.makedirs(cam.claude_config_dir(), exist_ok=True)
            with open(os.path.join(cam.claude_config_dir(), "settings.json"), "w", encoding="utf-8") as f:
                json.dump({"autoUpdatesChannel": "stable"}, f)
            self.assertEqual(cam.latest_claude_version(), ("stable", "2.1.332", "npm"))
            self.assertEqual(cam.claude_version_info(store)["latest"]["channel"], "stable")  # 渠道换了，上次查的不算数
            os.remove(os.path.join(cam.claude_config_dir(), "settings.json"))
            # npm 源查不到（答的不是版本号、连不上、不查）：没有最新版本，不提示
            MockAnthropic.npm_tags = {"latest": "not a version"}
            self.assertIsNone(cam.latest_claude_version())
            with mock.patch.dict(os.environ, {"CAM_NPM_REGISTRY": ""}):
                self.assertIsNone(cam.latest_claude_version())
            # npm 用的源：环境变量 > ~/.npmrc 的 registry= > 官方源；.npmrc 里别的行（令牌）不看
            base = os.environ["CAM_NPM_REGISTRY"][:-len("/npm")]
            os.environ.pop("CAM_NPM_REGISTRY")
            try:
                self.assertEqual(cam.npm_registry(), "https://registry.npmjs.org")
                with open(os.path.join(self.tmp, ".npmrc"), "w", encoding="utf-8") as f:
                    f.write(f"//registry.example.com/:_authToken=SECRET-NPM-TOKEN\n@scope:registry=https://other.example.com/\n registry = {base}/npm2/\n")
                self.assertEqual(cam.npm_registry(), base + "/npm2")
                MockAnthropic.npm_tags = {"latest": "2.1.338"}
                self.assertEqual(cam.latest_claude_version(), ("latest", "2.1.338", "npm"))
                with mock.patch.dict(os.environ, {"npm_config_registry": "https://mirror.example.com/npm/"}):
                    self.assertEqual(cam.npm_registry(), "https://mirror.example.com/npm")
                with open(os.path.join(self.tmp, ".npmrc"), "w", encoding="utf-8") as f:
                    f.write("registry=file:///etc/passwd\n")
                self.assertEqual(cam.npm_registry(), "https://registry.npmjs.org")  # 只认 http(s)
            finally:
                os.environ["CAM_NPM_REGISTRY"] = base + "/npm"
        # Homebrew：装的是哪个包就跟哪个渠道，升级命令也对着它
        stable = ("/opt/homebrew/bin/claude", "/opt/homebrew/Caskroom/claude-code/2.1.332/claude", "Homebrew")
        newest = ("/opt/homebrew/bin/claude", "/opt/homebrew/Caskroom/claude-code@latest/2.1.340/claude", "Homebrew")
        self.assertEqual((cam.update_source(stable), cam.brew_upgrade_cmd(stable)), (("Homebrew", "stable"), "brew upgrade claude-code"))
        self.assertEqual((cam.update_source(newest), cam.brew_upgrade_cmd(newest)), (("Homebrew", "latest"), "brew upgrade claude-code@latest"))
        self.assertEqual(cam.channel_label(("stable", "2.1.332", "Homebrew")), "Homebrew 的 stable")
        self.assertEqual(cam.update_source(None), ("官方安装器", "latest"))
        # 留哪一份：原生的 > npm / Homebrew 的 > 实际运行的
        a, b, c = ("/x/claude", "/x/claude", "其它"), ("/n/claude", "/n/lib/node_modules/@anthropic-ai/claude-code/cli.js", "npm"), ("/h/.local/bin/claude", "/h/.local/share/claude/versions/1", "原生")
        self.assertEqual((cam.kept_install([a, b, c]), cam.kept_install([a, b]), cam.kept_install([a]), cam.kept_install([])), (c, b, a, None))

    @unittest.skipIf(os.name == "nt", "假的 claude 是 shell 脚本")
    def test_claude_update_waits_until_sessions_are_closed(self):
        """Windows 上开着别的 Claude Code 时不硬升（换不了正在用的 claude.exe，硬换会弄丢）：列出在跑的会话；点了“关掉后自动升级”，
        cam serve 看到都关了马上升（只一次，两小时作废），托盘弹一次通知；升到一半又有人打开就放回去等下次。别的系统直接升、提醒重开。
        升级半路失败把 claude.exe 弄丢（只剩 .old）时环境检查报出来、给放回去的命令。"""
        cam = self.cam
        vers = os.path.join(self.tmp, ".local", "share", "claude", "versions")
        bindir = os.path.join(self.tmp, ".local", "bin")
        os.makedirs(vers)
        os.makedirs(bindir)
        old, new = os.path.join(vers, "2.1.0"), os.path.join(vers, "2.1.5")
        link = os.path.join(bindir, "claude")
        good = ("#!/bin/sh\nif [ \"$1\" = update ]; then\n"
                f"  printf '#!/bin/sh\\necho \"2.1.5 (Claude Code)\"\\n' > '{new}'; chmod +x '{new}'\n"
                f"  ln -sf '{new}' '{link}'\n"
                "  echo 'Successfully updated from 2.1.0 to version 2.1.5'\nelse echo '2.1.0 (Claude Code)'; fi\n")

        def fresh(script=good):  # 回到 2.1.0
            with contextlib.suppress(FileNotFoundError):
                os.remove(new)
            with open(old, "w", encoding="utf-8") as f:
                f.write(script)
            os.chmod(old, 0o755)
            with contextlib.suppress(FileNotFoundError):
                os.remove(link)
            os.symlink(old, link)

        fresh()
        proj = os.path.join(self.tmp, "work", "shifen")
        os.makedirs(proj)
        self._fake_proc(4242, ["claude"], {}, cwd=proj, age=600)
        cam.running_claude_processes = self._real_procs  # 读上面那个假的 /proc（tearDown 换回去）
        MockAnthropic.release_latest = "2.1.5"
        store = cam.Store()
        pend = os.path.join(store.root, cam.CC_UPDATE_PENDING)
        ver = lambda: cam.cc_version_view(store)["installed"]["version"]  # noqa: E731
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([bindir, "/usr/bin", "/bin"])}), \
                mock.patch.object(cam, "update_locks_running_exe", return_value=True):
            r = cam.claude_update_run(store)
            self.assertTrue(r["blocked"])
            self.assertEqual((r["count"], r["sessions"], ver()), (1, ["shifen"], "2.1.0"))
            self.assertIn("有 1 个 Claude Code 在跑（shifen）", r["message"])
            self.assertIsNone(cam.claude_update_waiter_step(store))  # 没点“关掉后自动升级”就什么都不做
            r = cam.claude_update_run(store, when_closed=True)
            self.assertIn("自动升级", r["message"])
            self.assertEqual((r["pending"]["count"], r["pending"]["sessions"], r["updating"]), (1, ["shifen"], False))
            self.assertEqual(cam.claude_update_waiter_step(store), "waiting")
            self.assertEqual(ver(), "2.1.0")
            r = cam.claude_update_run(store, cancel=True)
            self.assertIsNone(r["pending"])
            # 两个小时没关完：作废，托盘弹一次“没升级成”
            cam.claude_update_run(store, when_closed=True)
            self.assertEqual(cam.claude_update_waiter_step(store, now=time.time() + cam.CC_UPDATE_WAIT + 5), "expired")
            self.assertFalse(os.path.exists(pend))
            self.assertEqual([t for t, _ in cam.claude_update_news(store)], ["Claude Code 没升级成"])
            self.assertEqual(cam.claude_update_news(store), [])
            # 都关了马上升；升的时候又有人打开了 Claude Code（升级报 claude.exe in use）：放回去，等下次都关了
            cam.claude_update_run(store, when_closed=True)
            shutil.rmtree(os.path.join(os.environ["CAM_TEST_PROC_ROOT"], "4242"))
            busy = os.path.join(os.environ["CAM_TEST_PROC_ROOT"], "5555")
            fresh("#!/bin/sh\nif [ \"$1\" = update ]; then\n"
                  f"  mkdir -p '{busy}'; printf 'claude\\0' > '{busy}/cmdline'\n"
                  "  echo 'Auto-update failed: claude.exe in use (close other Claude Code sessions, including VS Code)' >&2; exit 1\n"
                  "else echo '2.1.0 (Claude Code)'; fi\n")
            self.assertEqual(cam.claude_update_waiter_step(store), "retry")
            self.assertTrue(os.path.exists(pend))
            self.assertFalse(os.path.exists(os.path.join(store.root, cam.CC_UPDATE_RUNNING)))
            shutil.rmtree(busy)
            fresh()
            self.assertEqual(cam.claude_update_waiter_step(store), "done")
            v = cam.cc_version_view(store)
            self.assertEqual((v["installed"]["version"], v["pending"], v["last_auto"]["ok"], v["last_auto"]["version"]),
                             ("2.1.5", None, True, "2.1.5"))
            self.assertEqual(cam.claude_update_news(store), [("Claude Code 已升级到 2.1.5", "重新打开 Claude Code 窗口就是新版本")])
            # 没有别的在跑：点“升级”直接升
            fresh()
            MockAnthropic.release_latest = "2.1.5"
            self.assertEqual(cam.claude_update_run(store)["installed"]["version"], "2.1.5")
        # 别的系统：开着会话也直接升，说一声这几个要重开
        fresh()
        self._fake_proc(4243, ["claude"], {}, cwd=proj, age=600)
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([bindir, "/usr/bin", "/bin"])}), \
                mock.patch.object(cam, "update_locks_running_exe", return_value=False):
            r = cam.claude_update_run(store)
            self.assertNotIn("blocked", r)
            self.assertEqual(r["installed"]["version"], "2.1.5")
            self.assertIn("开着的 1 个会话（shifen）还是旧版本，重开后用新版本", r["message"])
            # 升级半路失败，claude.exe 不见了、只剩 .old：环境检查报出来，给放回去的命令
            stale = os.path.join(bindir, "claude.exe.old.1764000000000")
            write(stale, "old exe")
            bad = [f for f in cam.install_findings(None)[0] if f["level"] == "bad"]
            self.assertEqual(len(bad), 1)
            self.assertIn("claude.exe 不见了", bad[0]["text"])
            self.assertIn(f'Copy-Item "{stale}" "{os.path.join(bindir, "claude.exe")}"', bad[0]["advice"])
            write(os.path.join(bindir, "claude.exe"), "new exe")
            self.assertEqual(cam.lost_claude_exe(), [])

    def test_env_purge_never_leaves_half_moved_config(self):
        """彻底清理要么整个搬走、要么一点不动：改名失败（Windows 上目录里有文件开着）就先完整复制、再删原来的（只读的去掉只读再删）；
        删到一半碰到真被锁住的文件，就把删掉的补回去、原样恢复，报是哪个文件。恢复时现在那份挪不开，就把备份复制回去，不删东西。"""
        cam = self.cam
        cfg = os.path.join(self.tmp, ".claude")
        with open(os.path.join(cfg, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"theme": "dark"}, f)
        os.makedirs(os.path.join(cfg, "plugins", "pack"))
        with open(os.path.join(cfg, "plugins", "pack", "a.idx"), "w", encoding="utf-8") as f:
            f.write("git")
        os.chmod(os.path.join(cfg, "plugins", "pack", "a.idx"), 0o444)  # 只读的（git 的对象文件就是这样）
        store = cam.Store()
        real_rename = os.rename

        def no_rename(a, b):
            if os.path.abspath(a) in (os.path.abspath(cfg), os.path.abspath(self.cj_path)):
                raise PermissionError(13, "拒绝访问")
            return real_rename(a, b)
        with mock.patch.object(cam.os, "rename", no_rename), mock.patch.object(cam.time, "sleep", lambda s: None):
            # 1. 有一个子目录里的文件删不掉（真被锁住）：删掉的补回去，原样恢复，不留备份
            locked = os.path.join(cfg, "zz-locked")
            os.makedirs(locked)
            with open(os.path.join(locked, "busy.log"), "w", encoding="utf-8") as f:
                f.write("x")
            os.chmod(locked, 0o500)
            try:
                if os.name != "nt" and os.geteuid() != 0:
                    with self.assertRaises(cam.CamError) as e:
                        cam.env_purge(store)
                    self.assertIn("锁着", str(e.exception))
                    self.assertIn("原样没动", str(e.exception))
                    with open(os.path.join(cfg, "settings.json"), encoding="utf-8") as f:
                        self.assertEqual(json.load(f), {"theme": "dark"})  # 删掉的补回来了
                    self.assertTrue(os.path.isfile(os.path.join(cfg, "plugins", "pack", "a.idx")))
                    self.assertTrue(os.path.isfile(self.cj_path))
                    self.assertEqual(cam.env_purge_backups(store), [])
            finally:
                os.chmod(locked, 0o700)
            # 2. 改名不行但都删得掉（只读的也删）：复制过去再删，清理成功。进度里说明是在整个复制（几个 GB 要几分钟，不能光转圈）
            prog = cam.CheckProgress(cam.ENV_PURGE_STEPS)
            copying = []
            real_copytree = shutil.copytree

            def watched(*a, **k):
                copying.append({x["key"]: (x["state"], x["note"]) for x in prog.view()["steps"]}["move"])
                return real_copytree(*a, **k)
            with mock.patch.object(cam.shutil, "copytree", watched):
                dest = cam.env_purge(store, prog=prog)
            self.assertEqual(copying[0][0], "run")
            self.assertIn("整个复制", copying[0][1])
            self.assertEqual([(x["key"], x["state"], x["note"]) for x in prog.view()["steps"]],
                             [("save", "ok", ""), ("move", "ok", ""), ("env", "ok", "")])
        self.assertFalse(os.path.exists(cfg))
        self.assertFalse(os.path.exists(self.cj_path))
        with open(os.path.join(dest, "claude-config", "settings.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"theme": "dark"})
        self.assertTrue(os.path.isfile(os.path.join(dest, "claude-config", "plugins", "pack", "a.idx")))
        # 3. 恢复时现在那份挪不开：把备份复制回去，缺的补上，备份留着
        os.makedirs(os.path.join(cfg, "projects"))
        with mock.patch.object(cam.os, "rename", lambda a, b: (_ for _ in ()).throw(PermissionError(13, "拒绝访问"))
                               if os.path.abspath(a) == os.path.abspath(cfg) else real_rename(a, b)):
            r = cam.env_purge_restore(store)
        self.assertTrue(any("复制回去" in x for x in r["restored"]), r)
        with open(os.path.join(cfg, "settings.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"theme": "dark"})
        self.assertTrue(os.path.isdir(os.path.join(dest, "claude-config")))

    def test_stale_env_left_in_old_processes(self):
        """Windows：变量已经从系统里删掉（一键清理过），但进程是删之前启动的还带着旧值。终端里只提示“新开一个就没了”，
        面板服务直接把它从自己身上去掉；托盘起 Python 时也去掉（cam-tray.ps1 的变量名单和 SCAN_ENV 一致）。"""
        cam = self.cam
        with mock.patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "SECRET-old", "CAM_MANAGED_SETTINGS": ""}), \
                mock.patch.object(cam, "IS_WIN", True), mock.patch.object(cam, "win_env_values", lambda system=False: {}):
            # 没被 cam env fix 删过的（可能是这个终端里自己 set 的）：照旧说“只在当前这个终端里有”
            items, live = cam.env_findings()
            self.assertTrue(any("只在当前这个终端里有" in i["text"] for i in items if "ANTHROPIC_AUTH_TOKEN" in i["text"]))
            bdir = os.path.join(self.tmp, ".claude-accounts", "env-backups", "20260101-000000-000000-fix")
            os.makedirs(bdir)
            with open(os.path.join(bdir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"at": "x", "items": [{"type": "win_env", "key": "ANTHROPIC_AUTH_TOKEN", "value": "SECRET-old", "kind": 1}]}, f)
            items, live = cam.env_findings()
            f = next(i for i in items if "ANTHROPIC_AUTH_TOKEN" in i["text"])
            self.assertEqual(f["level"], "info")
            self.assertIn("删之前打开的", f["text"])
            self.assertNotIn("SECRET", json.dumps(items, ensure_ascii=False))
            with mock.patch.object(cam, "PROC_ROLE", "serve"):
                items, live = cam.env_findings()
                self.assertFalse(any("ANTHROPIC_AUTH_TOKEN" in i["text"] for i in items))
                self.assertNotIn("ANTHROPIC_AUTH_TOKEN", os.environ)
        with open(os.path.join(HERE, "..", "extras", "windows-tray", "cam-tray.ps1"), encoding="utf-8-sig") as f:
            ps = f.read()
        names = re.search(r"\$RelayEnv = @\(([^)]*)\)", ps).group(1)
        self.assertEqual(re.findall(r'"([A-Z_]+)"', names), list(cam.SCAN_ENV))

    @unittest.skipIf(os.name == "nt", "假的 claude / npm 是 shell 脚本，官方安装器的位置按 macOS / Linux 摆")
    def test_env_uninstall_and_reinstall(self):
        """卸载：官方安装器装的删程序和 ~/.local/share/claude，npm 装的用 npm uninstall --prefix 指明那一份，第三方的不替人卸；
        配置（~/.claude）不动；有 claude 在运行时拒绝。重新安装：卸完用官方安装器装一份。PATH 里没有 ~/.local/bin 也找得到官方装的。"""
        cam = self.cam
        share = os.path.join(self.tmp, ".local", "share", "claude", "versions")
        bindir = os.path.join(self.tmp, ".local", "bin")
        os.makedirs(share)
        os.makedirs(bindir)
        with open(os.path.join(share, "2.1.0"), "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho '2.1.0 (Claude Code)'\n")
        os.chmod(os.path.join(share, "2.1.0"), 0o755)
        os.symlink(os.path.join(share, "2.1.0"), os.path.join(bindir, "claude"))
        prefix = os.path.join(self.tmp, "npm-global")  # npm 装的一份：前缀/bin/claude → 前缀/lib/node_modules/@anthropic-ai/claude-code/cli.js
        pkg = os.path.join(prefix, "lib", "node_modules", "@anthropic-ai", "claude-code")
        os.makedirs(pkg)
        os.makedirs(os.path.join(prefix, "bin"))
        with open(os.path.join(pkg, "cli.js"), "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho '2.0.9 (Claude Code)'\n")
        os.chmod(os.path.join(pkg, "cli.js"), 0o755)
        os.symlink(os.path.join(pkg, "cli.js"), os.path.join(prefix, "bin", "claude"))
        log = os.path.join(self.tmp, "npm.log")
        with open(os.path.join(prefix, "bin", "npm"), "w", encoding="utf-8") as f:  # 假的 npm：记下参数，真去删那一份
            f.write(f"#!/bin/sh\necho \"$@\" >> '{log}'\nrm -f '{os.path.join(prefix, 'bin', 'claude')}'\n")
        os.chmod(os.path.join(prefix, "bin", "npm"), 0o755)
        relay = os.path.join(self.tmp, "relay-bin")
        stub(relay, "claude", 'echo "relay 1.0"')
        path = os.pathsep.join([relay, os.path.join(prefix, "bin"), "/usr/bin", "/bin"])  # 故意不带 ~/.local/bin
        with mock.patch.dict(os.environ, {"PATH": path}):
            ts = {t["kind"]: t for t in cam.uninstall_targets()}
            self.assertEqual(set(ts), {"其它", "npm", "原生"})
            self.assertFalse(ts["其它"]["auto"])
            self.assertEqual(ts["npm"]["cmd"][-4:], ["-g", "--prefix", prefix, "@anthropic-ai/claude-code"])
            self.assertEqual(sorted(ts["原生"]["remove"]), sorted([os.path.join(bindir, "claude"), os.path.dirname(share)]))
            with mock.patch.object(cam, "running_claude_processes", lambda: [(1, "claude")]):
                with self.assertRaises(cam.CamError):
                    cam.env_uninstall()
            r = cam.env_uninstall()
            self.assertEqual(r["failed"], [])
            self.assertEqual(len(r["done"]), 2)
            self.assertEqual(len(r["manual"]), 1)
            self.assertFalse(os.path.lexists(os.path.join(bindir, "claude")))
            self.assertFalse(os.path.exists(os.path.dirname(share)))
            with open(log, encoding="utf-8") as f:
                self.assertIn(f"uninstall -g --prefix {prefix} @anthropic-ai/claude-code", f.read())
            self.assertTrue(os.path.isdir(os.path.join(self.tmp, ".claude")))  # 配置不动
            # 重新安装：卸完用官方安装器装一份（这里换成一个假的安装命令）
            fake = ["sh", "-c", f"mkdir -p '{share}' && printf '#!/bin/sh\\necho \"2.1.9 (Claude Code)\"\\n' > '{share}/2.1.9' && "
                                f"chmod +x '{share}/2.1.9' && ln -sf '{share}/2.1.9' '{bindir}/claude' && echo 'Claude Code installed'"]
            with mock.patch.object(cam, "native_install_cmd", lambda: (fake, "curl … | bash")):
                ok, msg = cam.env_native_install()
            self.assertTrue(ok, msg)
            self.assertIn("原生", [k for _, _, k in cam.claude_installs()])  # 第三方那份还在 PATH 最前面（没替人卸），官方的装回来了
            self.assertIn("2.1.9", cam.claude_version(os.path.join(bindir, "claude")))

    @unittest.skipIf(os.name == "nt", "假的 claude 是 shell 脚本，官方安装器的位置按 macOS / Linux 摆")
    def test_uninstall_also_removes_what_the_native_installer_left(self):
        """官方安装器在程序之外还留下 ~/.local/state/claude（版本锁）和 ~/.cache/claude（下载新版本用的），卸载时一起删；
        里面有别的东西的不动。程序已经不在了、文件夹还留着的也能卸。"""
        cam = self.cam
        share = os.path.join(self.tmp, ".local", "share", "claude")
        state = os.path.join(self.tmp, ".local", "state", "claude")
        cache = os.path.join(self.tmp, ".cache", "claude")
        bindir = os.path.join(self.tmp, ".local", "bin")

        def install():
            write(os.path.join(share, "versions", "2.1.0"), "#!/bin/sh\necho '2.1.0 (Claude Code)'\n")
            os.chmod(os.path.join(share, "versions", "2.1.0"), 0o755)
            os.makedirs(bindir, exist_ok=True)
            os.symlink(os.path.join(share, "versions", "2.1.0"), os.path.join(bindir, "claude"))
            write(os.path.join(state, "locks", "2.1.0.lock"), "1")
            os.makedirs(os.path.join(cache, "staging"), exist_ok=True)
        empty = os.path.join(self.tmp, "empty-bin")
        os.makedirs(empty)
        with mock.patch.dict(os.environ, {"PATH": empty}):
            install()
            self.assertEqual(cam.native_installer_dirs(), ([state, cache], []))
            (t,) = cam.uninstall_targets()
            self.assertEqual(sorted(t["remove"]), sorted([os.path.join(bindir, "claude"), share, state, cache]))
            self.assertIn("~/.local/state/claude", t["how"])
            write(os.path.join(cache, "notes.txt"), "别的程序放的")  # 里面有安装器以外的东西：不替人删
            self.assertEqual(cam.native_installer_dirs(), ([state], [cache]))
            self.assertNotIn(cache, cam.uninstall_targets()[0]["remove"])
            r = cam.env_uninstall()
            self.assertEqual((r["failed"], r["left"]), ([], []))
            self.assertFalse(os.path.exists(share) or os.path.exists(state) or os.path.lexists(os.path.join(bindir, "claude")))
            self.assertTrue(os.path.isfile(os.path.join(cache, "notes.txt")))
            self.assertEqual(cam.uninstall_targets(), [])  # 剩下那个文件夹不归 cam 管，残留检查里提一句
            os.remove(os.path.join(cache, "notes.txt"))
            # 程序已经不在了（手动删过、卸到一半），文件夹还留着：单独算一份，能卸
            install()
            os.remove(os.path.join(bindir, "claude"))
            (t,) = cam.uninstall_targets()
            self.assertEqual((t["kind"], t["auto"], t["remove"]), (cam.NATIVE_GONE, True, [share, state, cache]))
            code, out = self.run_cam_out("env", "uninstall", "--apply")
            self.assertEqual(code, 0, out)
            self.assertFalse(os.path.exists(share) or os.path.exists(state) or os.path.exists(cache))
            # ~/.local/bin/claude 还在、只是认不出是不是官方的：文件夹可能还在用，不当成没人要的
            install()
            os.remove(os.path.join(bindir, "claude"))
            stub(bindir, "claude", 'echo "别的东西"')
            self.assertEqual([t["kind"] for t in cam.uninstall_targets()], ["其它"])
            self.assertTrue(os.path.isdir(share))

    @unittest.skipIf(os.name == "nt", "用 sh 脚本当假的编辑器命令行")
    def test_env_plugins_uninstalls_with_the_editors_own_cli(self):
        """cam env plugins：编辑器里的 Claude Code 插件，找得到编辑器自己命令行的用它卸（不直接删文件夹），
        找不到的、远程用的、JetBrains 的只列出来；不加 --apply 在非交互环境里什么都不动。残留检查里能卸的归到“cam 能清的”。"""
        cam, home = self.cam, self.tmp
        bindir = os.path.join(home, "fake-bin")
        os.makedirs(bindir)
        log = os.path.join(home, "code-calls.txt")
        fake = os.path.join(bindir, "code")
        write(fake, f'#!/bin/sh\necho "$@" >> "{log}"\nrm -rf "{home}"/.vscode/extensions/anthropic.claude-code-*\n')
        os.chmod(fake, 0o755)
        bad = os.path.join(bindir, "windsurf")
        write(bad, "#!/bin/sh\necho 卸不了 >&2\nexit 3\n")
        os.chmod(bad, 0o755)
        for d in (".vscode", ".cursor", ".windsurf", ".vscode-server"):
            os.makedirs(os.path.join(home, d, "extensions", "anthropic.claude-code-2.1.0"))
        os.makedirs(os.path.join(home, ".vscode", "extensions", "ms-python.python-1.0"))
        real_cli = cam.editor_cli
        only_path = lambda key: real_cli(key) if key in (".vscode", ".windsurf") else None  # noqa: E731  这台电脑上真装着的不算
        with mock.patch.dict(os.environ, {"PATH": bindir + os.pathsep + "/usr/bin:/bin"}), mock.patch.object(cam, "editor_cli", only_path), \
                mock.patch.object(cam, "IS_MAC", False):
            ts = {t["editor"]: t for t in cam.editor_plugin_targets()}
            self.assertEqual({k: t["auto"] for k, t in ts.items()},
                             {"VS Code": True, "Windsurf": True, "Cursor": False, "VS Code（远程）": False})
            self.assertEqual(ts["VS Code"]["cmd"], [fake, "--uninstall-extension", "anthropic.claude-code"])
            self.assertIn("扩展面板", ts["Cursor"]["how"])
            store = cam.Store()
            left = cam.env_leftovers(store)
            self.assertTrue(any(x["text"].startswith("VS Code 里的") and "cam env plugins" in x["advice"] for x in left["cam"]), left["cam"])
            self.assertTrue(any(x["text"].startswith("Cursor 里的") for x in left["manual"]), left["manual"])
            args = mock.Mock(apply=False, json=False)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(sys, "stdin", io.StringIO("")):
                self.assertEqual(cam.cmd_env_plugins(store, args), 0)
            self.assertIn("没有改任何东西", out.getvalue())
            self.assertFalse(os.path.exists(log))  # 没确认：编辑器的命令一次都没跑
            args.apply = True
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cam.cmd_env_plugins(store, args), 1)  # Windsurf 那个没卸成
            text = out.getvalue()
            self.assertIn("卸掉了：VS Code", text)
            self.assertIn("Windsurf：卸不了", text)
            self.assertIn("要自己卸：Cursor", text)
            with open(log, encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "--uninstall-extension anthropic.claude-code")
            self.assertTrue(os.path.isdir(os.path.join(home, ".vscode", "extensions", "ms-python.python-1.0")))  # 别的插件不动
            self.assertTrue(os.path.isdir(os.path.join(home, ".cursor", "extensions", "anthropic.claude-code-2.1.0")))  # cam 自己不删文件夹
            self.assertNotIn("VS Code", [t["editor"] for t in cam.editor_plugin_targets()])

    def test_leftovers_lists_what_is_left_without_showing_values(self):
        """残留检查（cam env leftovers，面板的 /api/env-leftovers）：只看不改。cam 能清的写用哪条命令，桌面版、编辑器插件、
        一键清理不管的变量只列出来；只给路径和名字，配置文件里那一行的内容、变量的值都不出现。"""
        cam = self.cam
        home = self.tmp
        empty = os.path.join(home, "empty-bin")
        os.makedirs(empty)
        sp = cam.short_path  # Windows 上写出来是 ~\.claude
        path = empty + (os.pathsep + os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32") if os.name == "nt" else "")
        env = {"PATH": path, "CAM_MANAGED_SETTINGS": "", "APPDATA": os.path.join(home, "AppData", "Roaming"),
               "LOCALAPPDATA": os.path.join(home, "AppData", "Local"), "CAM_CLAUDE_DESKTOP_DATA": os.path.join(home, "desk-data")}
        nothing = {"_desktop_candidates": lambda: [], "win_registry_leftovers": lambda: [], "win_credential_leftovers": lambda: [],
                   "win_env_values": lambda system=False: {}, "keychain_has": lambda service: False,
                   "desktop_appx_packages": lambda: [], "win_service_exists": lambda name: False,
                   "editor_cli": lambda key: None}  # 这台电脑上真装着的编辑器不算
        patches = [mock.patch.dict(os.environ, env)] + [mock.patch.object(cam, k, v) for k, v in nothing.items()]
        for k in ("XDG_DATA_HOME", "XDG_CONFIG_HOME"):
            os.environ.pop(k, None)
        with contextlib.ExitStack() as stack:
            for x in patches:
                stack.enter_context(x)
            store = cam.Store()
            before = sorted(os.listdir(home))
            r = cam.env_leftovers(store)
            self.assertEqual(sorted(os.listdir(home)), before)  # 只看不改
            self.assertFalse(r["clean"])
            self.assertEqual(r["manual"], [])
            (cfg,) = r["cam"]  # setUp 摆的那份配置
            self.assertIn(f"{sp(os.path.join(home, '.claude'))}、{sp(os.path.join(home, '.claude.json'))}", cfg["text"])
            self.assertIn("cam env clean --purge --apply", cfg["advice"])
            self.assertTrue(any("浏览器" in n for n in r["notes"]) and any("cam 自己的数据" in n for n in r["notes"]))

            # 中转设置、shell 配置文件、编辑器插件、彻底清理留下的备份
            write(os.path.join(home, ".claude", "settings.json"),
                  json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://relay.example.com", "ANTHROPIC_AUTH_TOKEN": "sk-SECRET-1"}}))
            write(os.path.join(home, ".zshrc"),
                  "export ANTHROPIC_AUTH_TOKEN=sk-SECRET-2\n"            # 一键清理管的：不在这里重复列
                  "export CLAUDE_CONFIG_DIR=/secret/place\n"
                  "# alias claude=old\n"
                  "alias cc='claude --flag sk-SECRET-3'\n"
                  "alias camc='cam claude'\n"                           # cam 自己的用法
                  "export EDITOR=vim\n"
                  'export PATH="$HOME/.claude/local:$PATH"\n')
            for n in ("anthropic.claude-code-2.0.9-linux-x64", "anthropic.claude-code-2.1.0-linux-x64", "ms-python.python-1.0"):
                os.makedirs(os.path.join(home, ".vscode", "extensions", n))
            os.makedirs(os.path.join(home, ".cursor", "extensions", "Anthropic.claude-code-2.1.0"))
            jb = (os.path.join(home, "Library", "Application Support", "JetBrains", "PyCharm2026.1", "plugins") if cam.IS_MAC
                  else os.path.join(home, "AppData", "Roaming", "JetBrains", "PyCharm2026.1", "plugins") if cam.IS_WIN
                  else os.path.join(home, ".local", "share", "JetBrains", "PyCharm2026.1"))
            os.makedirs(os.path.join(jb, "claude-code-jetbrains-plugin"))
            os.makedirs(os.path.join(jb, "some-other-plugin"))
            write(os.path.join(store.root, "env-backups", "20261201-000000-000000-purge", "purge.json"), '{"at": "2026-12-01T00:00:00+00:00"}')
            write(os.path.join(home, ".cache", "claude", "notes.txt"), "别的程序放的")
            r = cam.env_leftovers(store)
            texts = [x["text"] for x in r["cam"]]
            self.assertTrue(any(re.search(r"第三方中转、API Key 这类设置还有 [23] 项", t) for t in texts), texts)
            self.assertTrue(any("彻底清理留下的备份还有 1 份" in t for t in texts), texts)
            man = {x["text"]: x["advice"] for x in r["manual"]}
            zsh = next(t for t in man if ".zshrc" in t)
            self.assertIn("第 2、4、7 行", zsh)
            self.assertIn("CLAUDE_CONFIG_DIR、alias cc", zsh)
            vs = next(t for t in man if t.startswith("VS Code 里的 Claude Code 插件"))
            self.assertIn("等 2 个", vs)
            self.assertIn("~/.claude 会被它重新建出来", man[vs])
            self.assertTrue(any(t.startswith("Cursor 里的") for t in man), man)
            self.assertTrue(any(t.startswith("JetBrains（PyCharm2026.1）") and "claude-code-jetbrains-plugin" in t for t in man), man)
            self.assertFalse(any("some-other-plugin" in t or "ms-python" in t for t in man))
            self.assertTrue(any(sp(os.path.join(home, ".cache", "claude")) + " 里有官方安装器以外的东西" in t for t in man), man)
            dump = json.dumps(r, ensure_ascii=False)
            for secret in ("sk-SECRET", "/secret/place", "relay.example.com", "--flag"):
                self.assertNotIn(secret, dump)

            # 别的系统上才有的几样：桌面版、钥匙串、注册表、环境变量、凭据管理器（这里换成假的）
            app = os.path.join(home, "Claude.app")
            os.makedirs(app)
            os.makedirs(env["CAM_CLAUDE_DESKTOP_DATA"])
            win_env = lambda system=False: ({"ANTHROPIC_LOG": ("debug", 1)} if system  # noqa: E731
                                            else {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": ("SECRET-VALUE", 1), "ANTHROPIC_BASE_URL": ("https://api.anthropic.com", 1)})
            with mock.patch.object(cam, "_desktop_candidates", lambda: [app]), mock.patch.object(cam, "keychain_has", lambda service: True), \
                    mock.patch.object(cam, "win_registry_leftovers", lambda: ["HKCU\\Software\\Classes\\claude"]), \
                    mock.patch.object(cam, "win_env_values", win_env), mock.patch.object(cam, "win_credential_leftovers", lambda: None):
                r = cam.env_leftovers(store)
            man = [x["text"] for x in r["manual"]]
            both = [x["text"] for x in r["cam"] + r["manual"]]  # 桌面版：macOS / Windows 上 cam 能卸的那部分在“cam 能清的”里
            for want in ("Claude 桌面版还装着：" + sp(app), "Claude 桌面版的数据还在：" + sp(env["CAM_CLAUDE_DESKTOP_DATA"])):
                self.assertTrue(any(t.startswith(want) for t in both), (want, both))
            self.assertEqual(r["desktop_uninstall"], cam.IS_MAC or cam.IS_WIN)
            self.assertEqual(any("cam desktop uninstall" in x["advice"] for x in r["cam"]), cam.IS_MAC or cam.IS_WIN)
            for want in ("钥匙串里还有“Claude Safe Storage”",
                         "注册表里还有名字带 Claude / Anthropic 的：HKCU\\Software\\Classes\\claude",
                         "Windows 用户环境变量里还有：CLAUDE_CODE_MAX_OUTPUT_TOKENS（", "Windows 系统环境变量里还有：ANTHROPIC_LOG（"):
                self.assertTrue(any(t.startswith(want) for t in man), (want, man))
            self.assertTrue(any("钥匙串里还有 Claude Code 的登录" in x["text"] for x in r["cam"]))
            self.assertTrue(any("凭据管理器这次没查成" in n for n in r["notes"]))
            self.assertNotIn("SECRET-VALUE", json.dumps(r, ensure_ascii=False))
            self.assertEqual(cam.parse_cmdkey_targets(
                "\r\n当前保存的凭据:\r\n\r\n    目标: LegacyGeneric:target=git:https://github.com\r\n    类型: 普通\r\n    用户: me\r\n\r\n"
                "    目标: LegacyGeneric:target=Claude Code-credentials\r\n    类型: 普通\r\n\r\n"
                "    Target: Domain:target=anthropic-proxy\r\n    Type: Domain Password\r\n"), ["Claude Code-credentials", "anthropic-proxy"])

            # 命令行和面板的接口给的是同一份
            code, out = self.run_cam_out("env", "leftovers")
            self.assertEqual(code, 0)
            for want in ("cam 能清的", "要你自己删的", "没查的", "VS Code 里的 Claude Code 插件"):
                self.assertIn(want, out)
            self.assertNotIn("sk-SECRET", out)
            code, out = self.run_cam_out("env", "leftovers", "--json")
            self.assertEqual(json.loads(out)["clean"], False)
            token = cam.server_token(store)
            srv = cam.ThreadingServer(("127.0.0.1", 0), cam.make_handler(store, token))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/env-leftovers",
                                             headers={"Authorization": f"Bearer {token}"})
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=60) as resp:
                    v = json.loads(resp.read().decode())
            finally:
                srv.shutdown()
                srv.server_close()
            self.assertEqual(sorted(v), ["cam", "clean", "desktop_backups", "desktop_uninstall", "manual", "notes"])
            self.assertEqual([x["text"] for x in v["manual"]], [x["text"] for x in cam.env_leftovers(store)["manual"]])

            # 都清掉以后：什么都不剩
            for x in (".claude", os.path.join(".vscode", "extensions"), os.path.join(".cursor", "extensions"), os.path.join(".cache", "claude"),
                      "Library", "AppData", os.path.join(".local", "share", "JetBrains"), "desk-data"):
                shutil.rmtree(os.path.join(home, x), ignore_errors=True)
            shutil.rmtree(os.path.join(store.root, "env-backups"))
            os.remove(os.path.join(home, ".claude.json"))
            os.remove(os.path.join(home, ".zshrc"))
            r = cam.env_leftovers(store)
            self.assertEqual((r["clean"], r["cam"], r["manual"]), (True, [], []))
            # 按名字再扫一遍：不在任何清单里、名字带 claude / anthropic 的也报出来（别的程序留下的），cam 自己的不算；只列名字，不动
            extra = os.path.join(home, "sys")
            for x in (os.path.join(home, ".config", "claude-bot"), os.path.join(home, ".config", "claude-accounts-x"),
                      os.path.join(home, ".config", "other"), os.path.join(extra, "Anthropic Helper"), os.path.join(home, ".claude-old")):
                os.makedirs(x)
            with mock.patch.dict(os.environ, {"CAM_TEST_SWEEP_SYSTEM": extra}):
                r = cam.env_leftovers(store)
            self.assertEqual((r["clean"], r["cam"], len(r["manual"])), (False, [], 1))
            self.assertEqual(r["manual"][0]["text"], "名字带 Claude / Anthropic 的文件、文件夹还有："
                             f"{sp(home)} 里 1 个（.claude-old）；{sp(os.path.join(home, '.config'))} 里 1 个（claude-bot）；{sp(extra)} 里 1 个（Anthropic Helper）")
            self.assertIn("cam 认不出是谁的，没动", r["manual"][0]["advice"])
            self.assertTrue(all(os.path.isdir(x) for x in (os.path.join(home, ".config", "claude-bot"), os.path.join(extra, "Anthropic Helper"))))
            groups = dict(cam.left_sweep_dirs())
            if cam.IS_MAC:
                self.assertEqual(groups[os.path.join(home, "Library", "LaunchAgents")], "service")
            elif not cam.IS_WIN:
                self.assertEqual(groups[os.path.join(home, ".config", "systemd", "user")], "service")
            for x in (os.path.join(home, ".config"), extra, os.path.join(home, ".claude-old")):
                shutil.rmtree(x)
            code, out = self.run_cam_out("env", "leftovers")
            self.assertIn("没发现残留", out)

    def test_leftovers_clean_lists_first_moves_to_a_backup_and_can_put_it_back(self):
        """cam env leftovers --clean：按名字扫出来的残留，先列清单、--apply 才动。临时文件删掉（有 claude 在运行时不动），
        别的搬到备份、--undo 搬回去；后台服务加了 --services 才停掉搬走，系统级的不动。"""
        cam = self.cam
        home = self.tmp
        bot, tmpd, agents, sysd = (os.path.join(home, ".config", "claude-bot"), os.path.join(home, "t"),
                                   os.path.join(home, "agents"), os.path.join(home, "sysagents"))
        for d in (bot, os.path.join(tmpd, "claude-run-1"), agents, sysd):
            os.makedirs(d)
        write(os.path.join(bot, "config.json"), "{}\n")
        write(os.path.join(tmpd, "claude-note.txt"), "x")
        write(os.path.join(tmpd, "other.txt"), "x")
        plist, sysplist = os.path.join(agents, "com.x.claude-bot.plist"), os.path.join(sysd, "com.x.claude-daemon.plist")
        write(plist, "<plist/>")
        write(sysplist, "<plist/>")
        dirs = [(os.path.join(home, ".config"), "other"), (tmpd, "temp"), (agents, "service"), (sysd, "service")]
        procs, stopped = [(1, "claude")], []
        store = cam.Store()
        with mock.patch.object(cam, "left_sweep_dirs", lambda: dirs), mock.patch.object(cam, "running_claude_processes", lambda: list(procs)), \
                mock.patch.object(cam, "_service_stop", stopped.append), \
                mock.patch.object(cam, "_under_home", lambda x: not x.startswith(sysd)), \
                mock.patch.object(cam, "_desktop_candidates", lambda: []), mock.patch.object(cam, "keychain_has", lambda service: False):
            plan = cam.left_clean_plan(store)
            self.assertEqual((plan["temp"], plan["move"], plan["service"]), ([], [bot], []))
            why = dict(plan["skip"])
            self.assertIn("有 1 个 claude 在运行", why[os.path.join(tmpd, "claude-run-1")])
            self.assertIn("加 --services", why[plist])
            self.assertIn("要管理员权限", why[sysplist])
            # 只列清单：什么都没动
            code, out = self.run_cam_out("env", "leftovers", "--clean")
            self.assertEqual(code, 0)
            self.assertIn("没有改任何东西", out)
            self.assertIn("后台服务没停", out)
            self.assertTrue(os.path.isdir(bot) and os.path.isfile(plist))
            # claude 都退了：临时文件删掉，文件夹搬到备份；后台服务没加 --services 不动
            procs.clear()
            r = cam.left_clean_run(store)
            self.assertEqual((sorted(r["deleted"]), r["moved"], r["stopped"], r["failed"]),
                             (sorted([os.path.join(tmpd, "claude-run-1"), os.path.join(tmpd, "claude-note.txt")]), [bot], [], []))
            self.assertEqual(sorted(os.listdir(tmpd)), ["other.txt"])  # 名字不带 claude 的不碰
            self.assertFalse(os.path.exists(bot))
            self.assertTrue(os.path.isfile(plist) and os.path.isfile(sysplist) and not stopped)
            self.assertTrue(r["backup"].endswith("-leftovers") and os.path.isfile(os.path.join(r["backup"], "leftovers.json")))
            self.assertEqual(len(cam.left_clean_backups(store)), 1)
            self.assertEqual(cam.env_purge_backups(store), [])  # 不算彻底清理的备份
            # 放回去
            u = cam.left_clean_undo(store)
            self.assertEqual((u["restored"], u["kept"]), ([bot], []))
            self.assertTrue(os.path.isfile(os.path.join(bot, "config.json")) and not os.path.exists(r["backup"]))
            with self.assertRaises(cam.CamError):
                cam.left_clean_undo(store)
            # --services：个人目录下的先停掉再搬走，系统级的还是不动
            self.assertEqual(self.run_cam("env", "leftovers", "--clean", "--services", "--apply", "-y"), 0)
            self.assertEqual(stopped, [plist])
            self.assertFalse(os.path.exists(plist) or os.path.exists(bot))
            self.assertTrue(os.path.isfile(sysplist))
            # 原处又有了同名的：不覆盖，留在备份里
            os.makedirs(bot)
            u = cam.left_clean_undo(store)
            self.assertEqual((u["restored"], [x for x, _ in u["kept"]]), ([plist], [bot]))
            self.assertTrue(os.path.isdir(u["backup"]))

    def test_desktop_uninstall_lists_first_moves_data_to_a_backup_and_can_put_it_back(self):
        """卸载 Claude 桌面版（cam desktop uninstall、面板的“卸载桌面版…”）：先列出要动什么；退出桌面版，数据整个搬进备份（能搬回来），
        再卸程序、删缓存；程序没卸成就把数据放回去。cam 给各账号单独开的配置和钥匙串里的 Claude Safe Storage 默认不动。
        这里按 macOS 的摆法测（假的 Claude.app、假的退出和钥匙串）。"""
        cam = self.cam
        home, sp, bid = self.tmp, self.cam.short_path, self.cam.DESKTOP_BUNDLE_ID

        def read(path):
            with open(path, encoding="utf-8") as f:
                return f.read()
        app = os.path.join(home, "Applications", "Claude.app")
        data_dir = os.path.join(home, "Library", "Application Support", "Claude")
        lib = os.path.join(home, "Library")
        junk = [os.path.join(lib, "Caches", bid), os.path.join(lib, "Logs", "Claude"), os.path.join(lib, "Preferences", bid + ".plist")]
        store = cam.Store()
        own = os.path.join(store.root, "desktop-profiles", "d2")

        def lay(with_app=True):
            if with_app:
                write(os.path.join(app, "Contents", "Info.plist"), "plist")
            write(os.path.join(data_dir, "claude_desktop_config.json"), '{"mcpServers": {"x": {}}}')
            write(os.path.join(data_dir, "Cookies"), "COOKIE-SECRET")
            write(os.path.join(junk[0], "c.bin"), "cache")
            write(os.path.join(junk[1], "main.log"), "log")
            write(junk[2], "prefs")
        lay()
        write(os.path.join(own, "config.json"), "{}")
        with store.lock():
            d = store.load()
            d["accounts"] += [{"id": "d1", "label": "桌面甲", "kind": "claude_desktop", "desktop_profile": "default"},
                              {"id": "d2", "label": "桌面乙", "kind": "claude_desktop"}]
            d["active"]["claude_desktop"] = "d1"
            store.save(d)
        quits, kc = [], {"has": True}
        fakes = {"IS_MAC": True, "_desktop_candidates": lambda: [os.path.join(home, "nowhere", "Claude.app"), app],
                 "_quit_claude_desktop": lambda: quits.append(1), "_desktop_pids": lambda: [],
                 "keychain_has": lambda service: kc["has"] if service == cam.DESKTOP_KEYCHAIN else False,
                 "keychain_delete": lambda service=None: kc.update(has=False),
                 "desktop_appx_packages": lambda: [], "win_service_exists": lambda name: False}
        backups = os.path.join(store.root, "env-backups")
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {"CAM_CLAUDE_DESKTOP_DATA": data_dir, "LOCALAPPDATA": os.path.join(home, "AppData", "Local")}))
            for k, v in fakes.items():
                stack.enter_context(mock.patch.object(cam, k, v))

            # 1. 只看：列出程序、数据、缓存和不动的；什么都没改
            v = cam.desktop_uninstall_view(store)
            self.assertTrue(v["supported"] and not v["nothing"])
            self.assertEqual([(t["path"], t["kind"], t["auto"]) for t in v["program"]], [(sp(app), "应用程序", True)])
            self.assertEqual((v["data"], sorted(v["junk"])), ([sp(data_dir)], sorted(sp(x) for x in junk)))
            self.assertEqual((v["keychain"], v["default_accounts"]), (True, ["桌面甲"]))
            self.assertIn("1 个桌面版账号单独开的配置", " ".join(v["keeps"]))
            plan = cam.desktop_uninstall_plan(store)
            self.assertIn("Claude Safe Storage", " ".join(cam.desktop_uninstall_keeps(store, plan)))            # 默认不动钥匙串
            self.assertNotIn("Claude Safe Storage", " ".join(cam.desktop_uninstall_keeps(store, plan, keychain=True)))
            self.assertIn("你选了只卸程序", " ".join(cam.desktop_uninstall_keeps(store, plan, keep_data=True)))
            code, out = self.run_cam_out("desktop", "uninstall")  # 不是交互终端：只列，不做
            self.assertEqual(code, 0)
            for want in ("卸载 Claude 桌面版", sp(app), sp(data_dir), "桌面甲", "不动的", "没有改任何东西"):
                self.assertIn(want, out)
            self.assertNotIn("COOKIE-SECRET", out + json.dumps(v, ensure_ascii=False))
            self.assertTrue(os.path.isdir(app) and os.path.isdir(data_dir) and not quits)

            # 2. 程序没卸成（没权限动它）：程序原样没动（先整个改名再删，改不动就不删），数据放回原处，缓存不删，备份不留，照实报
            real_rename = os.rename

            def no_rename(src, dst, *a, **kw):
                if src == app:
                    raise PermissionError(1, "Operation not permitted")
                return real_rename(src, dst, *a, **kw)
            with mock.patch.object(cam.os, "rename", no_rename):
                r = cam.desktop_uninstall(store)
            self.assertEqual(len(r["failed"]), 1)
            self.assertIn("没有权限删", r["failed"][0]["error"])
            self.assertIn("程序没有动", r["failed"][0]["error"])
            self.assertEqual(read(os.path.join(app, "Contents", "Info.plist")), "plist")
            self.assertTrue(r["put_back"] and r["backup"] is None and r["left"] == [sp(app)])
            self.assertEqual(read(os.path.join(data_dir, "Cookies")), "COOKIE-SECRET")
            self.assertTrue(all(os.path.lexists(x) for x in junk))
            self.assertEqual(cam.desktop_uninstall_backups(store), [])
            self.assertEqual(self.data()["active"]["claude_desktop"], "d1")
            self.assertEqual(len(quits), 1)

            # 2b. 程序挪走了、但里面有文件删不掉：算卸掉了（“应用程序”里已经没有它），数据留在备份里，剩下的那个路径写出来让人收尾
            stage = os.path.join(os.path.dirname(app), ".Claude.app.cam-removing")
            real_quiet = cam._rmtree_quiet
            with mock.patch.object(cam, "_rmtree_quiet", lambda path: None if path == stage else real_quiet(path)):
                r = cam.desktop_uninstall(store)
            self.assertEqual((r["failed"], r["left"], r["put_back"]), ([], [], False))
            self.assertTrue(any(stage in m and "没删干净" in m for m in r["manual"]), r["manual"])
            self.assertTrue(os.path.isdir(stage) and not os.path.lexists(app) and r["backup"])
            cam.desktop_uninstall_undo(store)
            self.assertEqual(self.data()["active"]["claude_desktop"], None)
            with store.lock():
                d = store.load()
                d["active"]["claude_desktop"] = "d1"
                store.save(d)
            lay()  # 重新摆一份；上次剩下的那个改了名的文件夹，下一次卸载时顺手删掉

            # 3. 卸成：程序和缓存没了，数据在备份里，钥匙串、cam 自己的配置没动，cam 里不再有“桌面版正在用的号”
            r = cam.desktop_uninstall(store)
            self.assertEqual((r["failed"], r["left"], r["put_back"]), ([], [], False))
            self.assertFalse(os.path.lexists(app) or os.path.lexists(data_dir) or any(os.path.lexists(x) for x in junk))
            self.assertFalse(os.path.lexists(stage))
            self.assertEqual(r["manual"], [])
            self.assertEqual(os.path.dirname(r["backup"]), backups)
            self.assertTrue(r["backup"].endswith("-desktop") and r["backup_size"])
            self.assertEqual(read(os.path.join(r["backup"], "0-Claude", "Cookies")), "COOKIE-SECRET")
            self.assertTrue(kc["has"] and os.path.isfile(os.path.join(own, "config.json")))
            self.assertIsNone(self.data()["active"]["claude_desktop"])
            self.assertEqual([a["id"] for a in self.data()["accounts"] if a["kind"] == "claude_desktop"], ["d1", "d2"])  # 账号还在 cam 里
            if os.name != "nt":
                self.assertEqual(os.stat(r["backup"]).st_mode & 0o777, 0o700)
            with self.assertRaises(cam.CamError) as cm:  # 什么都没有了：不用卸
                cam.desktop_uninstall(store)
            self.assertIn("不用卸载", str(cm.exception))

            # 4. 搬回去：原处没有东西才搬；桌面版开着不搬
            with mock.patch.object(cam, "_desktop_pids", lambda: [4242]), self.assertRaises(cam.CamError):
                cam.desktop_uninstall_undo(store)
            code, out = self.run_cam_out("desktop", "uninstall", "--undo")
            self.assertEqual(code, 0)
            self.assertIn("搬回去了：" + sp(data_dir), out)
            self.assertEqual(read(os.path.join(data_dir, "Cookies")), "COOKIE-SECRET")
            self.assertEqual(cam.desktop_uninstall_backups(store), [])
            with self.assertRaises(cam.CamError):
                cam.desktop_uninstall_undo(store)

            # 5. 只卸程序（--keep-data），连钥匙串一起删（--keychain）
            lay()
            code, out = self.run_cam_out("desktop", "uninstall", "--apply", "--keep-data", "--keychain")
            self.assertEqual(code, 0, out)
            self.assertFalse(os.path.lexists(app))
            self.assertTrue(os.path.isdir(data_dir) and all(os.path.lexists(x) for x in junk))
            self.assertFalse(kc["has"])
            self.assertIn("删掉了钥匙串里的“Claude Safe Storage”", out)
            self.assertEqual(cam.desktop_uninstall_backups(store), [])

            # 6. 程序已经不在了、只剩数据：照样能清。重装后原处又有了新的一份：搬回时不覆盖，备份留着；确定不要了再删
            code, out = self.run_cam_out("desktop", "uninstall", "-y")
            self.assertEqual(code, 0, out)
            self.assertIn("cam desktop uninstall --undo", out)
            self.assertFalse(os.path.lexists(data_dir))
            write(os.path.join(data_dir, "Cookies"), "NEW")
            r = cam.desktop_uninstall_undo(store)
            self.assertEqual((r["restored"], r["skipped"]), ([], [sp(data_dir)]))
            self.assertEqual(read(os.path.join(data_dir, "Cookies")), "NEW")
            self.assertEqual(len(cam.desktop_uninstall_backups(store)), 1)
            code, out = self.run_cam_out("desktop", "uninstall", "--drop-backups")  # 不是交互终端：不删
            self.assertEqual(len(cam.desktop_uninstall_backups(store)), 1)
            code, out = self.run_cam_out("desktop", "uninstall", "--drop-backups", "--apply")
            self.assertEqual(code, 0)
            self.assertIn("删掉了 1 份", out)
            self.assertEqual(cam.desktop_uninstall_backups(store), [])
            shutil.rmtree(data_dir)

            # 7. 面板的接口：GET 只看，POST 才卸
            lay()
            token = cam.server_token(store)
            srv = cam.ThreadingServer(("127.0.0.1", 0), cam.make_handler(store, token))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def call(method, body=None):
                req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/desktop-uninstall", method=method,
                                             data=None if body is None else json.dumps(body).encode(),
                                             headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
                with opener.open(req, timeout=60) as resp:
                    return json.loads(resp.read().decode())
            try:
                self.assertEqual(call("GET")["program"][0]["path"], sp(app))
                self.assertTrue(os.path.isdir(app))
                r = call("POST", {})
                self.assertEqual((r["failed"], r["left"]), ([], []))
                self.assertFalse(os.path.lexists(app) or os.path.lexists(data_dir))
                self.assertEqual(len(cam.desktop_uninstall_backups(store)), 1)
                # 面板上的“删掉桌面版数据备份…”“搬回桌面版数据…”：和命令行的 --drop-backups、--undo 是同一套
                self.assertEqual(call("POST", {"drop_backups": True})["removed"], 1)
                self.assertEqual(cam.desktop_uninstall_backups(store), [])
                lay()
                call("POST", {})
                u = call("POST", {"undo": True})
                self.assertEqual((u["restored"], u["skipped"], u["backup"]), ([sp(data_dir)], [], None))
                self.assertEqual(read(os.path.join(data_dir, "Cookies")), "COOKIE-SECRET")
                self.assertTrue(os.path.isdir(data_dir) and not os.path.lexists(app))  # 只搬回数据，程序要自己重装
                call("POST", {})  # 程序不在了、只剩数据：再清一次，留一份备份给下面的残留检查看
                self.assertEqual(len(cam.desktop_uninstall_backups(store)), 1)
            finally:
                srv.shutdown()
                srv.server_close()

        # 备份留着的时候，残留检查会提它；Linux 上不自动卸
        left = cam.env_leftovers(store) if not (cam.IS_MAC or cam.IS_WIN) else None
        if left:
            self.assertTrue(any("卸载桌面版时搬走的数据备份还有 1 份" in x["text"] and "--drop-backups" in x["advice"] for x in left["cam"]), left["cam"])
            self.assertEqual((left["desktop_backups"], left["desktop_uninstall"]), (1, False))
        with mock.patch.object(cam, "IS_MAC", False), mock.patch.object(cam, "IS_WIN", False), self.assertRaises(cam.CamError) as cm:
            cam.desktop_uninstall(store)
        self.assertIn("Linux", str(cm.exception))

    def test_desktop_uninstall_on_windows_handles_the_old_installer_and_the_store_package(self):
        """Windows 上桌面版有两种装法：老的安装器（%LOCALAPPDATA%\\AnthropicClaude，用它自己的 Update.exe 卸）和商店包
        （MSIX，Remove-AppxPackage）。这里只测怎么认、跑什么命令、没卸掉怎么报（假的文件夹和假的命令，不碰真的）。"""
        cam = self.cam
        home = self.tmp
        local, roaming = os.path.join(home, "AppData", "Local"), os.path.join(home, "AppData", "Roaming")
        sq = os.path.join(local, "AnthropicClaude")
        full = "Claude_1.3109.0.0_x64__pzs8sxrjxfjjc"
        loc = os.path.join(home, "WindowsApps", full)
        write(os.path.join(sq, "Update.exe"), "exe")
        write(os.path.join(sq, "app-0.14.10", "claude.exe"), "exe")
        write(os.path.join(local, "Programs", "Claude", "Claude.exe"), "exe")  # 看不出怎么装的
        write(os.path.join(roaming, "Claude", "config.json"), "{}")
        write(os.path.join(local, "Packages", "Claude_pzs8sxrjxfjjc", "LocalCache", "Roaming", "Claude", "config.json"), "{}")
        write(os.path.join(local, "Packages", "ClaudeNotes_abc123", "LocalCache", "Roaming", "Claude", "config.json"), "{}")  # 别人的包
        self.assertEqual(cam.parse_appx_lines(f"{full}|C:\\Program Files\\WindowsApps\\{full}\r\n\r\nClaudeNotes_1.0_x64__abc|C:\\x\r\n"
                                              "AnthropicPBC.Claude_1.0.734.0_x64__abc|\r\nClaude_1'; rm -rf|C:\\y\r\n"),
                         [(full, f"C:\\Program Files\\WindowsApps\\{full}"), ("AnthropicPBC.Claude_1.0.734.0_x64__abc", "")])
        pkgs, calls = [(full, loc)], []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[0].endswith("Update.exe"):
                shutil.rmtree(os.path.join(sq, "app-0.14.10"))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        env = {"LOCALAPPDATA": local, "APPDATA": roaming, "PROGRAMFILES": os.path.join(home, "pf"), "PROGRAMFILES(X86)": os.path.join(home, "pf86")}
        with mock.patch.dict(os.environ, env), mock.patch.object(cam, "IS_WIN", True), mock.patch.object(cam, "IS_MAC", False), \
                mock.patch.object(cam, "desktop_appx_packages", lambda: list(pkgs)), mock.patch.object(cam.subprocess, "run", fake_run):
            os.environ.pop("CAM_CLAUDE_DESKTOP_DATA", None)
            targets, notes = cam.desktop_program_targets()
            self.assertEqual(notes, [])
            self.assertEqual([(t["kind"], t["auto"]) for t in targets], [("安装器装的", True), ("商店包", True), ("看不出怎么装的", False)])
            self.assertEqual(targets[0]["cmd"], [os.path.join(sq, "Update.exe"), "--uninstall", "-s"])
            self.assertEqual(targets[1]["appx"], full)
            self.assertEqual(targets[2]["path"], os.path.join(local, "Programs", "Claude", "Claude.exe"))
            self.assertEqual(cam.desktop_data_dirs(), [os.path.join(roaming, "Claude"),
                                                       os.path.join(local, "Packages", "Claude_pzs8sxrjxfjjc", "LocalCache", "Roaming", "Claude")])
            # 老安装器：跑它自己的卸载程序，剩下的文件夹删掉
            self.assertEqual(cam._desktop_remove_target(targets[0]), [])
            self.assertEqual(calls[-1], [os.path.join(sq, "Update.exe"), "--uninstall", "-s"])
            self.assertFalse(os.path.lexists(sq))
            # 商店包：命令跑完了、包还登记着，算没卸成；真没了才算
            with self.assertRaises(cam.CamError) as cm:
                cam._desktop_remove_target(targets[1])
            self.assertIn("还登记着", str(cm.exception))
            self.assertEqual(calls[-1][:3], ["powershell", "-NoProfile", "-Command"])
            self.assertEqual(calls[-1][3], f"Remove-AppxPackage -Package '{full}' -ErrorAction Stop")
            pkgs.clear()
            cam._desktop_remove_target(targets[1])
            with self.assertRaises(cam.CamError):  # 名字不像 Claude 包的不往命令里拼
                cam._desktop_remove_target({"appx": "Claude_1'; Remove-Item C:\\ -Recurse"})
            # 卸载程序报错：把它最后一行话带出来
            with mock.patch.object(cam.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, b"", b"line1\nDeployment failed 0x80073CFA\n")), \
                    self.assertRaises(cam.CamError) as cm:
                cam._desktop_remove_target({"appx": full})
            self.assertIn("0x80073CFA", str(cm.exception))
            # 查不了商店包：说一声，不当成没有
            with mock.patch.object(cam, "desktop_appx_packages", lambda: None):
                self.assertTrue(any("没查成" in n for n in cam.desktop_program_targets()[1]))

    def test_purge_also_moves_side_backups_old_config_dirs_and_the_browser_manifest(self):
        """彻底清理还会搬走：~/.claude.json 旁边的 .bak-… / .corrupted… 备份、老版本和别的装法用过的 ~/.config/claude、
        ~/.config/claude-code、~/.cache/claude-code、Claude Code 的浏览器集成在浏览器里登记的清单；恢复时都放回原处。
        名字像但不是的（~/.config/claude-discord 这类机器人的配置、桌面版登记的清单）不动。"""
        cam = self.cam
        home, j = self.tmp, os.path.join
        moved = [j(home, ".claude.json.backup"), j(home, ".claude.json.bak-20261201"), j(home, ".claude.json.corrupted.1765000000"),
                 j(home, ".config", "claude", "settings.json"), j(home, ".config", "claude-code", "x.json"), j(home, ".cache", "claude-code", "c.bin")]
        kept = [j(home, ".claude.jsonx"), j(home, ".config", "claude-discord", "access.json"), j(home, ".config", "claude-feishu", "a.json")]
        hosts = cam.browser_host_dirs()  # Windows 上是空的：清单登记在注册表里
        if hosts:
            self.assertTrue(all(h.startswith(home) for h in hosts), hosts)
            moved.append(j(hosts[0], cam.CC_NATIVE_HOST + ".json"))
            kept += [j(hosts[0], cam.DESKTOP_NATIVE_HOST + ".json"), j(hosts[-1], "com.example.other.json")]
        for i, x in enumerate(moved + kept):
            write(x, f"content-{i}")
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.assertEqual(self.run_cam("import", "--label", "A"), 0)
        store = cam.Store()
        listed = [m["path"] for m in cam.env_purge_view(store)["move"]]
        tops = {cam.short_path(x) for x in moved[:3] + [j(home, ".config", "claude"), j(home, ".config", "claude-code"), j(home, ".cache", "claude-code")] + moved[6:]}
        self.assertTrue(tops <= set(listed), (tops - set(listed), listed))
        self.assertFalse(any("claude-discord" in x or "claude-feishu" in x or cam.DESKTOP_NATIVE_HOST in x for x in listed), listed)
        code, out = self.run_cam_out("env", "clean", "--purge")  # 不是交互终端：只列
        self.assertEqual(code, 0, out)
        self.assertIn(".claude.json.bak-20261201", out)
        self.assertTrue(all(os.path.isfile(x) for x in moved))
        dest = cam.env_purge(store)
        self.assertEqual([x for x in moved if os.path.lexists(x)], [])
        self.assertFalse(os.path.lexists(j(home, ".config", "claude")) or os.path.lexists(j(home, ".cache", "claude-code")))
        for i, x in enumerate(kept, len(moved)):
            with open(x, encoding="utf-8") as f:
                self.assertEqual(f.read(), f"content-{i}")
        names = [n for _, n in cam._read_json_quiet(j(dest, "purge.json"))["moved"]]
        self.assertEqual(len(names), len(set(names)))  # 备份里不重名
        r = cam.env_purge_restore(store)
        self.assertEqual(r["failed"], [])
        for i, x in enumerate(moved):
            with open(x, encoding="utf-8") as f:
                self.assertEqual(f.read(), f"content-{i}")

    def test_purge_saves_the_api_key_keychain_item_before_deleting_it(self):
        """macOS 钥匙串里除了登录还可能有一条“Claude Code”（用 API Key 登录时存的 Key）：彻底清理先把它存进备份再删，
        恢复时放回去；读不出来（弹窗里点了拒绝）就不删。清单、残留检查里只说有这一条，不带内容。"""
        cam = self.cam
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.assertEqual(self.run_cam("import", "--label", "A"), 0)
        store = cam.Store()
        kc = {"items": {cam.KEYCHAIN_API_KEY: "sk-ant-api03-KEYCHAIN-SECRET"}, "deleted": [], "wrote": []}
        fakes = {"keychain_has": lambda service: service in kc["items"],
                 "keychain_read_raw": lambda service: kc["items"].get(service) if kc.get("readable", True) else None,
                 "keychain_delete": lambda service=cam.KEYCHAIN_SERVICE: (kc["deleted"].append(service), kc["items"].pop(service, None)),
                 "keychain_write_raw": lambda service, value: (kc["wrote"].append(service), kc["items"].update({service: value})),
                 # 残留检查别的部分不看这台电脑真的
                 "_desktop_candidates": lambda: [], "win_registry_leftovers": lambda: [], "win_credential_leftovers": lambda: [],
                 "win_env_values": lambda system=False: {}, "desktop_appx_packages": lambda: [], "win_service_exists": lambda name: False}
        with contextlib.ExitStack() as stack:
            for k, v in fakes.items():
                stack.enter_context(mock.patch.object(cam, k, v))
            stack.enter_context(mock.patch.object(cam, "use_keychain", lambda: False))  # 登录还是走文件，只测那一条
            view = cam.env_purge_view(store)
            self.assertTrue(view["keychain_key"])
            left = cam.env_leftovers(store)
            self.assertTrue(any("钥匙串里还有“Claude Code”这一条" in x["text"] for x in left["cam"]), left["cam"])
            self.assertNotIn("KEYCHAIN-SECRET", json.dumps([view, left], ensure_ascii=False))
            kc["readable"] = False  # 读不出来：不删
            dest = cam.env_purge(store)
            self.assertEqual((kc["deleted"], os.path.lexists(os.path.join(dest, cam.PURGE_KEY_FILE))), ([], False))
            cam.env_purge_restore(store)
            kc["readable"] = True
            dest = cam.env_purge(store)
            self.assertEqual(kc["deleted"], [cam.KEYCHAIN_API_KEY])
            self.assertEqual(cam._read_json_quiet(os.path.join(dest, cam.PURGE_KEY_FILE))["value"], "sk-ant-api03-KEYCHAIN-SECRET")
            if os.name != "nt":
                self.assertEqual(os.stat(os.path.join(dest, cam.PURGE_KEY_FILE)).st_mode & 0o077, 0)
            self.assertFalse(cam.env_purge_view(store)["keychain_key"])
            with mock.patch.object(cam, "use_keychain", lambda: True), mock.patch.object(cam, "keychain_read", lambda service=None: None), \
                    mock.patch.object(cam, "keychain_write", lambda obj: None):
                r = cam.env_purge_restore(store)
            self.assertEqual(kc["wrote"], [cam.KEYCHAIN_API_KEY])
            self.assertEqual(kc["items"][cam.KEYCHAIN_API_KEY], "sk-ant-api03-KEYCHAIN-SECRET")
            self.assertTrue(any("用 API Key 登录时存的那一条" in x for x in r["restored"]), r)
            self.assertNotIn("KEYCHAIN-SECRET", json.dumps(r, ensure_ascii=False))

    @unittest.skipIf(os.name == "nt", "假的 claude 和假的包管理器是 shell 脚本和符号链接，按 macOS / Linux 摆")
    def test_uninstall_knows_pnpm_yarn_and_bun_installs_and_removes_the_link_handler(self):
        """pnpm / yarn / bun 全局装的官方包：按各自放的位置认出来（位置是实际装了一遍看的），用它们自己的卸载命令卸；
        装它的工具找不到时不乱卸、说清楚。一份都不剩时顺手删掉 Claude Code 登记的 claude-cli:// 链接处理程序。"""
        cam = self.cam
        home, j = self.tmp, os.path.join
        pkg = j("node_modules", "@anthropic-ai", "claude-code")
        self.assertEqual(cam.pkg_manager_of(j(home, ".config", "yarn", "global", pkg, "cli.js")), "yarn")
        self.assertEqual(cam.pkg_manager_of(j(home, ".bun", "install", "global", pkg, "cli.js")), "bun")
        self.assertEqual(cam.pkg_manager_of("C:\\Users\\me\\AppData\\Local\\Yarn\\Data\\global\\node_modules\\@anthropic-ai\\claude-code\\cli.js"), "yarn")
        self.assertIsNone(cam.pkg_manager_of(j(home, ".nvm", "versions", "node", "v22", "lib", pkg, "cli.js")))            # npm 装的
        self.assertIsNone(cam.pkg_manager_of(j(home, "Library", "pnpm", "nodejs", "22.1.0", "lib", pkg, "cli.js")))        # pnpm 管的 Node 里用 npm 装的
        self.assertIsNone(cam.pkg_manager_of(j(home, ".config", "yarn", "global", "node_modules", "other-claude", "cli.js")))  # 别的包
        tools, pnpm_bin, ybin, bbin = j(home, "tools"), j(home, ".local", "share", "pnpm", "bin"), j(home, ".yarn", "bin"), j(home, ".bun", "bin")
        handler = cam.url_handler_paths
        hpath = (j(home, "Applications", cam.URL_HANDLER_APP, "Contents", "Info.plist") if cam.IS_MAC
                 else j(home, ".local", "share", "applications", cam.URL_HANDLER_DESKTOP))
        log = j(home, "calls.log")

        def lay():
            target = j(home, ".local", "share", "pnpm", "global", "v11", "abc123", pkg, "cli.js")
            write(target, "#!/usr/bin/env node\n")
            stub(pnpm_bin, "claude", "# 很长的启动脚本\n" + "# x\n" * 2500 + f'# cmd-shim-target={target}\nexec node "{target}" "$@"')  # 目标写在 4 KB 以后
            for bindir, real in ((ybin, j(home, ".config", "yarn", "global", pkg, "cli.js")), (bbin, j(home, ".bun", "install", "global", pkg, "cli.js"))):
                write(real, "#!/bin/sh\necho '2.1.0 (Claude Code)'\n")
                os.chmod(real, 0o755)
                os.makedirs(bindir, exist_ok=True)
                if not os.path.lexists(j(bindir, "claude")):
                    os.symlink(real, j(bindir, "claude"))
            write(hpath, "handler")
        for name, shim in (("pnpm", j(pnpm_bin, "claude")), ("yarn", j(ybin, "claude")), ("bun", j(bbin, "claude"))):
            stub(tools, name, f'echo "{name} $*" >> "{log}"\nrm -f "{shim}"')
        lay()
        self.assertEqual(cam.pkg_manager_of(j(pnpm_bin, "claude")), "pnpm")
        path = os.pathsep.join([pnpm_bin, ybin, bbin, tools, "/usr/bin", "/bin"])
        with mock.patch.dict(os.environ, {"PATH": path}):
            ts = cam.uninstall_targets()
            self.assertEqual([(t["kind"], t["auto"]) for t in ts], [("pnpm 装的", True), ("yarn 装的", True), ("bun 装的", True)])
            self.assertEqual([t["cmd"][1:] for t in ts], [["remove", "-g", "@anthropic-ai/claude-code"], ["global", "remove", "@anthropic-ai/claude-code"],
                                                          ["remove", "-g", "@anthropic-ai/claude-code"]])
            self.assertEqual(len(handler()), 1)
            self.assertTrue(any("链接的处理程序" in x for x in cam.uninstall_extras_text(cam.uninstall_extras())))
            r = cam.env_uninstall()
            self.assertEqual((r["failed"], r["manual"], r["left"]), ([], [], []), r)
            with open(log, encoding="utf-8") as f:
                self.assertEqual(f.read().splitlines(), ["pnpm remove -g @anthropic-ai/claude-code", "yarn global remove @anthropic-ai/claude-code",
                                                         "bun remove -g @anthropic-ai/claude-code"])
            self.assertEqual(handler(), [])  # 一份都不剩：链接处理程序也删了
            self.assertTrue(any("链接的处理程序" in x for x in r["done"]), r["done"])
        # 装它的工具不在了：不替人卸，说清楚；还剩着一份，链接处理程序留着
        lay()
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([pnpm_bin, "/usr/bin", "/bin"])}), mock.patch.object(cam.shutil, "which", lambda name, **kw: None):
            (t,) = cam.uninstall_targets()
            self.assertEqual((t["kind"], t["auto"]), ("pnpm 装的", False))
            self.assertIn("找不到 pnpm 命令", t["how"])
            r = cam.env_uninstall()
            self.assertEqual((r["done"], len(r["manual"]), len(r["left"])), ([], 1, 1))
            self.assertEqual(len(handler()), 1)
            left = cam.env_leftovers(cam.Store())
            self.assertTrue(any("pnpm 装的" in x["text"] for x in left["manual"]), left["manual"])
        # 程序都没了、只剩链接处理程序：残留检查里归到 cam 能清的
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([j(home, "empty"), "/usr/bin", "/bin"])}):
            left = cam.env_leftovers(cam.Store())
            self.assertTrue(any("链接的处理程序还在" in x["text"] for x in left["cam"]), left["cam"])

    def test_desktop_uninstall_on_mac_also_clears_what_the_old_list_missed(self):
        """卸载桌面版（macOS 的摆法）还会清掉：~/Library/Caches/Claude、helper 的偏好设置、按程序标识放的日志、Cookies、崩溃报告、
        开机启动项（删之前先让它停下）、桌面版在浏览器里登记的清单；按程序标识放在 Application Support、WebKit 下面的算数据，搬进备份、能搬回来。
        Claude Code 登记的清单、别的程序的崩溃报告不动。"""
        cam = self.cam
        home, j, bid = self.tmp, os.path.join, self.cam.DESKTOP_BUNDLE_ID
        lib = j(home, "Library")
        app, data_dir = j(home, "Applications", "Claude.app"), j(lib, "Application Support", "Claude")
        chrome = j(lib, "Application Support", "Google", "Chrome", "NativeMessagingHosts")
        junk = [j(lib, "Caches", "Claude", "c.bin"), j(lib, "Application Support", "Caches", bid, "u.bin"), j(lib, "Preferences", bid + ".helper.plist"),
                j(lib, "Logs", bid, "main.log"), j(lib, "HTTPStorages", bid + ".binarycookies"), j(lib, "Cookies", bid + ".binarycookies"),
                j(lib, "Logs", "DiagnosticReports", "Claude-2026-12-01-101010.ips"), j(lib, "LaunchAgents", bid + ".plist"),
                j(chrome, cam.DESKTOP_NATIVE_HOST + ".json")]
        more_data = [j(lib, "Application Support", bid, "state.json"), j(lib, "WebKit", bid, "WebsiteData", "x.db")]
        kept = [j(chrome, cam.CC_NATIVE_HOST + ".json"), j(lib, "Logs", "DiagnosticReports", "Claude Helper-2026-12-01.ips"),
                j(lib, "Logs", "DiagnosticReports", "Clauded-2026.ips"), j(lib, "LaunchAgents", "com.example.other.plist")]
        write(j(app, "Contents", "Info.plist"), "plist")
        write(j(data_dir, "Cookies"), "COOKIE-SECRET")
        for x in junk + more_data + kept:
            write(x, "x")
        store, unloaded = cam.Store(), []
        fakes = {"IS_MAC": True, "_desktop_candidates": lambda: [app], "_quit_claude_desktop": lambda: None, "_desktop_pids": lambda: [],
                 "keychain_has": lambda service: False, "desktop_appx_packages": lambda: [], "win_service_exists": lambda name: False,
                 "win_registry_leftovers": lambda: [], "win_credential_leftovers": lambda: [], "win_env_values": lambda system=False: {},
                 "desktop_agents_unload": lambda paths: unloaded.extend(paths)}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {"CAM_CLAUDE_DESKTOP_DATA": data_dir, "LOCALAPPDATA": j(home, "AppData", "Local")}))
            for k, v in fakes.items():
                stack.enter_context(mock.patch.object(cam, k, v))
            v = cam.desktop_uninstall_view(store)
            tops = [j(lib, "Caches", "Claude"), j(lib, "Application Support", "Caches", bid), j(lib, "Logs", bid)] + junk[2:3] + junk[4:]
            self.assertEqual(sorted(v["junk"]), sorted(cam.short_path(x) for x in tops))
            self.assertEqual(sorted(v["data"]), sorted(cam.short_path(x) for x in [data_dir, j(lib, "Application Support", bid), j(lib, "WebKit", bid)]))
            self.assertNotIn(cam.CC_NATIVE_HOST, json.dumps(v, ensure_ascii=False))
            left = cam.env_leftovers(store)  # 残留检查和卸载用的是同一份清单
            self.assertTrue(any("Claude 桌面版的数据还在" in x["text"] and "Caches/Claude" in x["text"].replace("\\", "/") for x in left["cam"]), left["cam"])
            r = cam.desktop_uninstall(store)
            self.assertEqual((r["failed"], r["left"]), ([], []), r)
            self.assertEqual(unloaded, [j(lib, "LaunchAgents", bid + ".plist")])
            self.assertEqual([x for x in tops + [app, data_dir] + [os.path.dirname(more_data[0]), j(lib, "WebKit", bid)] if os.path.lexists(x)], [])
            self.assertTrue(all(os.path.isfile(x) for x in kept))
            self.assertEqual(len(os.listdir(r["backup"])), 4)  # 三个数据目录 + desktop.json
            u = cam.desktop_uninstall_undo(store)
            self.assertEqual(len(u["restored"]), 3)
            self.assertTrue(all(os.path.isfile(x) for x in more_data) and os.path.isfile(j(data_dir, "Cookies")))

    def test_desktop_uninstall_on_windows_clears_shortcuts_registry_and_the_leftover_service(self):
        """Windows 上卸载桌面版还会收掉：安装器留在桌面、开始菜单、启动文件夹的快捷方式（只删确实指向桌面版的，自己建的同名快捷方式不动）、
        %LOCALAPPDATA%\\Claude（搬进备份）、注册表里它登记的几项（只动当前用户的）、卸完还留着的 CoworkVMService（要管理员确认）。
        这里用假的文件夹、假的注册表和假的命令，不碰真的。"""
        cam = self.cam
        home, j = self.tmp, os.path.join
        local, roaming = j(home, "AppData", "Local"), j(home, "AppData", "Roaming")
        sq, menu = j(local, "AnthropicClaude"), j(roaming, "Microsoft", "Windows", "Start Menu", "Programs")
        target = "C:\\Users\\me\\AppData\\Local\\AnthropicClaude\\claude.exe"
        mine = [j(home, "Desktop", "Claude.lnk"), j(menu, "Claude.lnk"), j(menu, "Startup", "Claude.lnk")]
        other = j(menu, "Anthropic", "Claude.lnk")  # 自己建的：指向网页
        for x, body in zip(mine, (b"L\x00" + target.encode("utf-16-le"), b"L\x00" + target.encode("ascii"), b"L\x00" + target.upper().encode("utf-16-le"))):
            os.makedirs(os.path.dirname(x), exist_ok=True)
            with open(x, "wb") as f:
                f.write(body)
        os.makedirs(os.path.dirname(other))
        with open(other, "wb") as f:
            f.write(b"L\x00" + "https://claude.ai".encode("utf-16-le"))
        write(j(sq, "Update.exe"), "exe")
        write(j(roaming, "Claude", "config.json"), "{}")
        write(j(local, "Claude", "state.json"), "{}")
        self.assertTrue(cam.lnk_points_to_claude(mine[0]) and cam.lnk_points_to_claude(mine[1]) and not cam.lnk_points_to_claude(other))
        self.assertFalse(cam.lnk_points_to_claude(j(home, "nowhere.lnk")))
        reg = [{"key": "HKCU\\Software\\Classes\\claude", "what": "claude:// 链接的关联"},
               {"key": "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run", "value": "com.squirrel.AnthropicClaude.claude", "what": "开机启动"}]
        state, calls, admin = {"reg": list(reg), "svc": True}, [], []

        def fake_reg(*args):
            calls.append(list(args))
            state["reg"] = [it for it in state["reg"] if not (it["key"] == args[1] and (it.get("value") is None or it.get("value") in args))]
            return 0, ""

        def fake_admin(ops, workdir):
            admin.append(ops)
            self.assertTrue(os.path.isdir(workdir))
            state["svc"] = False
            return [None]

        def fake_run(cmd, **kw):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        fakes = {"IS_WIN": True, "IS_MAC": False, "desktop_appx_packages": lambda: [], "_quit_claude_desktop": lambda: None, "_desktop_pids": lambda: [],
                 "_desktop_candidates": lambda: [j(sq, "claude.exe")], "keychain_has": lambda service: False,
                 "win_claude_registry": lambda owner: list(state["reg"]) if owner == "desktop" else [], "_reg_exe": fake_reg,
                 "win_service_exists": lambda name: state["svc"], "admin_ops_run": fake_admin}
        store = cam.Store()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {"LOCALAPPDATA": local, "APPDATA": roaming}))
            os.environ.pop("CAM_CLAUDE_DESKTOP_DATA", None)
            for k, v in fakes.items():
                stack.enter_context(mock.patch.object(cam, k, v))
            stack.enter_context(mock.patch.object(cam.subprocess, "run", fake_run))
            if os.name != "nt":  # 别的系统上装成 Windows 跑：文件锁用的 msvcrt 给一个什么都不做的
                stack.enter_context(mock.patch.object(cam, "msvcrt", types.SimpleNamespace(
                    locking=lambda *a: None, LK_NBLCK=2, LK_LOCK=1, LK_UNLCK=0), create=True))
            v = cam.desktop_uninstall_view(store)
            self.assertEqual(sorted(v["junk"]), sorted(cam.short_path(x) for x in mine))
            self.assertEqual(sorted(v["data"]), sorted(cam.short_path(x) for x in (j(roaming, "Claude"), j(local, "Claude"))))
            self.assertEqual(v["registry"], ["HKCU\\Software\\Classes\\claude",
                                             "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run 里的 com.squirrel.AnthropicClaude.claude"])
            self.assertEqual(v["service"], "CoworkVMService")
            r = cam.desktop_uninstall(store)
            self.assertEqual((r["failed"], r["manual"]), ([], []), r)
            self.assertEqual([x for x in mine + [sq, j(roaming, "Claude"), j(local, "Claude")] if os.path.lexists(x)], [])
            self.assertTrue(os.path.isfile(other))
            self.assertIn(["delete", "HKCU\\Software\\Classes\\claude", "/f"], calls)
            self.assertIn(["delete", "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run", "/v", "com.squirrel.AnthropicClaude.claude", "/f"], calls)
            self.assertEqual(admin, [[{"op": "svc_del", "name": "CoworkVMService"}]])
            self.assertTrue(any("CoworkVMService" in x for x in r["done"]) and any("注册表" in x for x in r["done"]), r["done"])
            # 管理员那一步没给权限：照实说，告诉人怎么自己删
            write(j(roaming, "Claude", "config.json"), "{}")
            state["svc"] = True
            with mock.patch.object(cam, "admin_ops_run", lambda ops, workdir: ["没给管理员权限（Windows 弹窗里点了“否”）"]), \
                    mock.patch.object(cam, "_desktop_candidates", lambda: []):
                r = cam.desktop_uninstall(store)
            self.assertTrue(any("sc.exe delete CoworkVMService" in x and "没给管理员权限" in x for x in r["manual"]), r)
        # 管理员那一步只认这一个服务名；不是当前用户的注册表项不删
        self.assertEqual(cam._admin_do([{"op": "svc_del", "name": "Spooler"}], self.tmp), ["不是 cam 会动的服务，没动"])
        with mock.patch.object(cam, "_reg_exe", fake_reg):
            done, failed = cam.win_registry_delete([{"key": "HKLM\\Software\\Classes\\claude", "what": "x"}, {"key": "HKCU\\Environment", "what": "x"}])
        self.assertEqual((done, len(failed)), ([], 2))

    @unittest.skipIf(os.name == "nt", "假的 claude 是 shell 脚本和符号链接，官方安装器的位置按 macOS / Linux 摆")
    def test_wipe_everything_in_one_go_then_restore(self):
        """全部清掉（cam env clean --all、面板的“全部清掉…”）：先列清单、不动手；确认后卸载 Claude Code、把配置搬进备份、清掉中转设置，
        最后带一份残留检查。哪一步没成照实记，后面的照做；搬走的能恢复；有 claude 开着时不做；名字像但不是的不动。"""
        cam = self.cam
        home, j = self.tmp, os.path.join
        share, bindir = j(home, ".local", "share", "claude"), j(home, ".local", "bin")
        hpath = (j(home, "Applications", cam.URL_HANDLER_APP, "Contents", "Info.plist") if cam.IS_MAC
                 else j(home, ".local", "share", "applications", cam.URL_HANDLER_DESKTOP))

        def install():
            write(j(share, "versions", "2.1.0"), "#!/bin/sh\necho '2.1.0 (Claude Code)'\n")
            os.chmod(j(share, "versions", "2.1.0"), 0o755)
            os.makedirs(bindir, exist_ok=True)
            if not os.path.lexists(j(bindir, "claude")):
                os.symlink(j(share, "versions", "2.1.0"), j(bindir, "claude"))
            write(hpath, "handler")
        install()
        write(j(home, ".zshrc"), "export ANTHROPIC_BASE_URL=https://relay.example.com\n")
        write(j(home, ".claude.json.bak-1"), "{}")
        write(j(home, ".config", "claude-discord", "access.json"), "{}")
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.assertEqual(self.run_cam("import", "--label", "A"), 0)
        empty = j(home, "empty-bin")
        os.makedirs(empty)
        env = {"PATH": os.pathsep.join([empty, "/usr/bin", "/bin"]), "CAM_MANAGED_SETTINGS": "", "CAM_CLAUDE_DESKTOP_DATA": j(home, "no-desktop")}
        fakes = {"_desktop_candidates": lambda: [], "_desktop_pids": lambda: [], "keychain_has": lambda service: False,
                 "desktop_appx_packages": lambda: [], "win_service_exists": lambda name: False}
        cfg, prog_bin = j(home, ".claude"), j(bindir, "claude")
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env))
            for k, v in fakes.items():
                stack.enter_context(mock.patch.object(cam, k, v))
            store = cam.Store()
            plan = cam.env_wipe_plan(store)
            self.assertFalse(plan["nothing"])
            self.assertIsNone(plan["desktop"])
            self.assertEqual([(t["kind"], t["auto"]) for t in plan["cc"]], [("原生", True)])
            self.assertTrue(any("链接的处理程序" in x for x in plan["cc_extras"]), plan["cc_extras"])
            self.assertTrue(any(m["path"].endswith(".claude.json.bak-1") for m in plan["purge"]["move"]))
            self.assertTrue(any("ANTHROPIC_BASE_URL" in f["text"] for f in plan["purge"]["env"]))
            self.assertNotIn("claude-discord", json.dumps(plan, ensure_ascii=False))
            # 不加 --apply 只列；非交互环境不带 -y 不动手；--all 不和别的清理选项混用
            code, out = self.run_cam_out("env", "clean", "--all")
            self.assertEqual(code, 0, out)
            for want in ("全部清掉", "1. Claude Code 程序", "2. Claude Code 的配置", ".claude.json.bak-1", "不动的", "没有改任何东西"):
                self.assertIn(want, out)
            self.assertNotEqual(self.run_cam("env", "clean", "--all", "--apply"), 0)
            self.assertNotEqual(self.run_cam("env", "clean", "--all", "--purge"), 0)
            # --check（安装脚本靠它决定问不问“先全部清掉吗”）：只说有哪几样可清，有就退出码 1，什么都不改；要和 --all 一起用
            code, out = self.run_cam_out("env", "clean", "--all", "--check")
            self.assertEqual((code, out.strip()), (1, "Claude Code 程序、Claude Code 的配置"))
            self.assertNotEqual(self.run_cam("env", "clean", "--check"), 0)
            self.assertTrue(os.path.isdir(cfg) and os.path.lexists(prog_bin) and os.path.isfile(hpath))
            with mock.patch.object(cam, "running_claude_processes", lambda: [(1, "claude")]), self.assertRaises(cam.CamError):
                cam.env_wipe(store)
            self.assertTrue(os.path.isdir(cfg) and os.path.lexists(prog_bin))
            # 一步没成（程序删不掉）：照实记，后面的照做，残留检查里还列着它
            with mock.patch.object(cam, "remove_path", mock.Mock(side_effect=PermissionError(13, "Permission denied"))):
                r = cam.env_wipe(store)
            steps = {x["key"]: x for x in r["steps"]}
            self.assertEqual([x["key"] for x in r["steps"]], [k for k, _ in cam.ENV_WIPE_STEPS])
            self.assertEqual((steps["cc"]["ok"], steps["desktop"]["ok"], steps["purge"]["ok"], steps["sweep"]["ok"], steps["check"]["ok"]),
                             (False, None, True, None, True))
            self.assertTrue(steps["cc"]["failed"] and os.path.lexists(prog_bin) and not os.path.exists(cfg))
            self.assertTrue(any("Claude Code 程序还在" in x["text"] for x in r["leftovers"]["cam"]), r["leftovers"]["cam"])
            self.assertTrue(r["purge_backup"] and r["desktop_backup"] is None)
            self.assertEqual(cam.env_purge_restore(store)["failed"], [])
            self.assertTrue(os.path.isdir(cfg))
            # 命令行一次做完
            code, out = self.run_cam_out("env", "clean", "--all", "--apply", "-y")
            self.assertEqual(code, 0, out)
            for want in ("✓ 卸载 Claude Code", "链接的处理程序", "配置搬到了", "ANTHROPIC_BASE_URL", "还剩这些", "cam env clean --restore"):
                self.assertIn(want, out)
            self.assertEqual([x for x in (cfg, prog_bin, share, hpath, j(home, ".claude.json"), j(home, ".claude.json.bak-1")) if os.path.lexists(x)], [])
            self.assertTrue(os.path.isfile(j(home, ".config", "claude-discord", "access.json")))
            with open(j(home, ".zshrc"), encoding="utf-8") as f:
                self.assertTrue(f.read().startswith("#"))
            self.assertTrue(any(a["label"] == "A" for a in self.data()["accounts"]))  # 账号还在 cam 里，能切回来
            code, out = self.run_cam_out("env", "clean", "--all")  # 清完再看：只剩不用清的
            self.assertEqual(code, 0, out)
            self.assertIn("不用清", out)
            code, out = self.run_cam_out("env", "clean", "--all", "--check")
            self.assertEqual((code, out.strip()), (0, ""))
            self.assertEqual(self.run_cam("env", "clean", "--restore"), 0)
            self.assertTrue(os.path.isdir(cfg) and os.path.isfile(j(home, ".claude.json.bak-1")))
            with open(j(home, ".zshrc"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "export ANTHROPIC_BASE_URL=https://relay.example.com\n")

    def test_windows_registry_items_are_told_apart_and_only_the_users_own_are_deleted(self):
        """Windows 注册表里 Claude 登记的几项（只看当前用户的 HKCU）：桌面版的（claude:// 关联、浏览器里登记的清单、卸载列表里它那一条、
        开机启动的那个值）和 Claude Code 的（claude-cli:// 关联、它的浏览器集成登记的清单）分开认；名字像但不是的不算。
        这里用假的注册表；测试里平时一律不读不删真的（CAM_TEST_REGISTRY）。"""
        cam = self.cam
        un, run = cam.WIN_UNINSTALL_KEY, cam.WIN_RUN_KEY
        keys = {"Software\\Classes\\claude": [], "Software\\Classes\\claude-cli": [], "Software\\Anthropic": [],
                "Software\\Google\\Chrome\\NativeMessagingHosts\\" + cam.DESKTOP_NATIVE_HOST: [],
                "Software\\Microsoft\\Edge\\NativeMessagingHosts\\" + cam.CC_NATIVE_HOST: [],
                un: [], un + "\\AnthropicClaude": [("DisplayName", "Claude"), ("Publisher", "Anthropic PBC")],
                un + "\\ClaudeCode": [("DisplayName", "Claude Code"), ("Publisher", "Anthropic PBC")],
                un + "\\Other": [("DisplayName", "Claude"), ("Publisher", "Someone Else")],
                un + "\\Notes": [("DisplayName", "Claudette Notes"), ("Publisher", "Anthropic fans")],
                run: [("com.squirrel.AnthropicClaude.claude", '"C:\\Users\\me\\AppData\\Local\\AnthropicClaude\\Update.exe" --processStart claude.exe'),
                      ("OneDrive", '"C:\\Program Files\\OneDrive\\OneDrive.exe" /background'), ("Num", 1)]}

        def subkeys(sub):
            if sub not in keys:
                return None
            return sorted({k[len(sub) + 1:].split("\\")[0] for k in keys if k.startswith(sub + "\\")})
        self.assertEqual(cam.win_claude_registry("desktop"), [])  # 测试里不读真的
        with mock.patch.object(cam, "IS_WIN", True), mock.patch.dict(sys.modules, {"winreg": types.SimpleNamespace()}), \
                mock.patch.object(cam, "_hkcu_subkeys", subkeys), mock.patch.object(cam, "_hkcu_values", lambda sub: list(keys.get(sub, []))), \
                mock.patch.dict(os.environ):
            os.environ.pop("CAM_TEST_REGISTRY")
            desk = cam.win_claude_registry("desktop")
            self.assertEqual([(it["key"], it.get("value")) for it in desk],
                             [("HKCU\\Software\\Classes\\claude", None),
                              ("HKCU\\Software\\Google\\Chrome\\NativeMessagingHosts\\" + cam.DESKTOP_NATIVE_HOST, None),
                              ("HKCU\\" + un + "\\AnthropicClaude", None), ("HKCU\\" + run, "com.squirrel.AnthropicClaude.claude")])
            self.assertEqual([it["key"] for it in cam.win_claude_registry("code")],
                             ["HKCU\\Software\\Classes\\claude-cli", "HKCU\\Software\\Microsoft\\Edge\\NativeMessagingHosts\\" + cam.CC_NATIVE_HOST])
            self.assertEqual([it["key"] for it in cam.win_claude_registry("shared")], ["HKCU\\Software\\Anthropic"])
            calls = []

            def fake_reg(*args):
                calls.append(list(args))
                return (1, "拒绝访问。") if "claude-cli" in args[1] else (0, "")
            with mock.patch.object(cam, "_reg_exe", fake_reg):
                done, failed = cam.win_registry_delete(desk + cam.win_claude_registry("code")[:1], export_dir=self.tmp)
            self.assertEqual(len(done), 4)
            self.assertEqual(failed, [{"path": "注册表 HKCU\\Software\\Classes\\claude-cli", "error": "删之前没能先导出一份，没删（拒绝访问。）"}])
            self.assertEqual(calls[0], ["export", "HKCU\\Software\\Classes\\claude", os.path.join(self.tmp, "registry-0.reg"), "/y"])
            self.assertEqual(calls[1], ["delete", "HKCU\\Software\\Classes\\claude", "/f"])
            self.assertIn(["delete", "HKCU\\" + run, "/v", "com.squirrel.AnthropicClaude.claude", "/f"], calls)  # 开机启动只删那一个值，不导出
            self.assertFalse(any(c[0] == "delete" and "claude-cli" in c[1] for c in calls))  # 没导出成的不删

    @unittest.skipUnless(os.name == "nt", "只在 Windows 上用真的 reg.exe 跑一遍，动的是临时建的一项")
    def test_windows_registry_delete_really_works_on_a_scratch_key(self):
        """真的 reg.exe：在 HKCU\\Software 下面临时建一项（名字带进程号），读得出来、导出一份、整项删掉；再建一项只删其中一个值。"""
        import winreg
        cam = self.cam
        sub = f"Software\\CamTest-{os.getpid()}"
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, sub + "\\Child") as k:
                winreg.SetValueEx(k, "x", 0, winreg.REG_SZ, "1")
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, sub) as k:
                winreg.SetValueEx(k, "keep", 0, winreg.REG_SZ, "a")
                winreg.SetValueEx(k, "drop", 0, winreg.REG_SZ, "b")
            self.assertEqual(cam._hkcu_subkeys(sub), ["Child"])
            self.assertEqual(sorted(cam._hkcu_values(sub)), [("drop", "b"), ("keep", "a")])
            self.assertIsNone(cam._hkcu_subkeys(sub + "\\Nope"))
            with mock.patch.dict(os.environ):
                os.environ.pop("CAM_TEST_REGISTRY")
                done, failed = cam.win_registry_delete([{"key": "HKCU\\" + sub, "value": "drop", "what": "测试"}])
                self.assertEqual((len(done), failed), (1, []))
                self.assertEqual(cam._hkcu_values(sub), [("keep", "a")])
                done, failed = cam.win_registry_delete([{"key": "HKCU\\" + sub, "what": "测试"}], export_dir=self.tmp)
                self.assertEqual((len(done), failed), (1, []))
            self.assertIsNone(cam._hkcu_subkeys(sub))
            self.assertGreater(os.path.getsize(os.path.join(self.tmp, "registry-0.reg")), 0)
        finally:
            for x in (sub + "\\Child", sub):
                with contextlib.suppress(OSError):
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, x)

    def test_appeal_draft_only_says_what_cam_knows_or_the_person_picked(self):
        """申诉怎么写（cam appeal、面板的“写申诉…”）：把 claude.ai/restricted 申诉表两格的英文写好，带中文意思。
        只写人勾的和 cam 记着的事实，别的不编；不带邮箱和任何密钥；只打印，不提交。"""
        cam = self.cam
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.assertEqual(self.run_cam("import", "--label", "A"), 0)
        store = cam.Store()
        d = cam.appeal_draft(store.load(), "A")
        self.assertEqual([f["key"] for f in d["fields"]], ["use", "more"])
        use, more = d["fields"]
        self.assertTrue(d["needs_input"])  # 用途没勾：留一个一眼看得出要改的空，不替人编
        self.assertIn(cam.APPEAL_USE_BLANK[0], use["en"])
        self.assertIn(cam.APPEAL_USE_BLANK[1], use["zh"])
        self.assertIn("I use this account with Claude Code on my computer.", use["en"])  # cam 记着的：它是这台电脑上 Claude Code 登录的号
        self.assertIsNone(d["incident"])
        self.assertNotIn("(UTC)", more["en"])  # 没出过事：不写哪天
        for fact in cam.APPEAL_FACTS:  # 没勾的情况一句都不带
            self.assertNotIn(fact[1], more["en"])
        self.assertEqual((d["url"], d["doc"]), (cam.APPEAL_URL, cam.APPEAL_DOC_URL))
        dump = json.dumps(d, ensure_ascii=False)
        for secret in ("a@x.com", "at-A1", "rt-A1", "uuid-A"):
            self.assertNotIn(secret, dump)

        # 勾了的才写；不认识的忽略；自己补的一句原样放进去（压成一行，限长）
        with store.lock():
            data = store.load()
            data["accounts"][0]["incidents"] = [
                {"at": "2026-12-09T10:00:00+00:00", "kind": "wrong_owner", "error": "x"},      # 不是停用这一类：不拿它说事
                {"at": "2026-12-09T07:30:00+08:00", "kind": "forbidden", "error": "HTTP 403"}]  # 北京时间 9 日早上 = UTC 8 日
            store.save(data)
        d = cam.appeal_draft(store.load(), "A", {"purpose": "study", "tasks": ["data", "code", "translate", "bogus"],
                                                 "facts": ["vpn", "nope"], "note": "  My plan renewed\non December 1.  " + "x" * 900})
        use, more = d["fields"]
        self.assertFalse(d["needs_input"])
        self.assertTrue(use["en"].startswith("I use Claude for my studies, mainly for programming, translation and data analysis."), use["en"])
        self.assertTrue(use["zh"].startswith("我学习上用 Claude，主要是写代码、翻译、分析数据。"), use["zh"])
        self.assertIn("On December 8, 2026 (UTC), requests from this account started to be refused (HTTP 403).", more["en"])
        self.assertIn("2026 年 12 月 8 日（UTC），这个号的请求开始被拒绝（HTTP 403）。", more["zh"])
        self.assertEqual(d["incident"]["kind"], "forbidden")
        facts = dict((k, en) for k, en, _ in cam.APPEAL_FACTS)
        self.assertIn(facts["vpn"], more["en"])
        self.assertNotIn(facts["only_me"], more["en"])
        self.assertIn("My plan renewed on December 1. xxx", more["en"])
        self.assertEqual(len(d["picked"]["note"]), cam.APPEAL_NOTE_MAX)
        self.assertEqual((d["picked"]["purpose"], d["picked"]["tasks"], d["picked"]["facts"]), ("study", ["code", "translate", "data"], ["vpn"]))
        self.assertEqual(cam.appeal_draft(store.load(), "A", {"tasks": "code", "facts": None, "purpose": 3})["needs_input"], True)  # 乱给的当没给

        # 不是这台电脑的 Claude Code 用的号：不说那句；API Key 的号不走这张表
        other = {"accounts": [{"id": "w1", "label": "网页号", "kind": "claude_web"}, {"id": "k1", "label": "K", "kind": "api"}]}
        self.assertNotIn("Claude Code", cam.appeal_draft(other, "w1", {"purpose": "work"})["fields"][0]["en"])
        with self.assertRaises(cam.CamError):
            cam.appeal_draft(other, "k1")

        # 命令行和面板的接口
        code, out = self.run_cam_out("appeal", "A", "--purpose", "work", "--task", "code", "--fact", "only_me")
        self.assertEqual(code, 0)
        for want in ("第 1 格  What do you use your account for?", "I use Claude for my work, mainly for programming.", "中文意思：",
                     facts["only_me"], "怎么提交", cam.APPEAL_URL):
            self.assertIn(want, out)
        self.assertNotIn("a@x.com", out)
        code, out = self.run_cam_out("appeal", "A", "--json")
        self.assertEqual(json.loads(out)["needs_input"], True)
        token = cam.server_token(store)
        srv = cam.ThreadingServer(("127.0.0.1", 0), cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(body):
            aid = store.load()["accounts"][0]["id"]
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/accounts/{aid}/appeal", method="POST",
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            with opener.open(req, timeout=60) as r:
                return json.loads(r.read().decode())
        try:
            self.assertTrue(call(None)["needs_input"])
            v = call({"purpose": "personal", "tasks": ["docs"], "facts": ["policy"]})
            self.assertEqual(v["fields"][0]["en"].split(". ")[0], "I use Claude for my personal projects, mainly for writing documents")
            self.assertIn(facts["policy"], v["fields"][1]["en"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_purge_says_which_claude_is_running_and_can_end_it(self):
        """有 claude 开着时“彻底清理”点不了：说清楚是哪几个、从哪个程序里开的，能单独再问一次还有没有；
        人点了确认才替他结束（现查进程，不动 cam 自己所在的那个）；查不出进程时要人说“已经都退了”才清。"""
        cam = self.cam
        # 往上找父进程：先碰到认识的程序算数，一路只有 shell 就说是哪种窗口，上级是 cam 自己就说是 cam 开的
        table = cam.parse_process_parents(
            "4\t0\t\tSystem\r\n"
            "100\t4\t1000\tC:\\Windows\\explorer.exe\r\n"
            "200\t100\t1100\tC:\\Users\\me\\AppData\\Local\\Programs\\Microsoft VS Code\\Code.exe\r\n"
            "210\t200\t1200\tC:\\Windows\\System32\\cmd.exe\r\n"
            "211\t210\t1300\tC:\\Users\\me\\.local\\bin\\claude.exe\r\n"
            "300\t100\t1100\tC:\\Program Files\\WindowsApps\\Microsoft.WindowsTerminal_1.2\\WindowsTerminal.exe\r\n"
            "310\t300\t1200\tC:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe\r\n"
            "311\t310\t1300\tC:\\Users\\me\\.local\\bin\\claude.exe\r\n"
            "410\t100\t1200\tC:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe\r\n"
            "411\t410\t1300\tC:\\Users\\me\\.local\\bin\\claude.exe\r\n"
            "420\t100\t1200\tC:\\Program Files\\PowerShell\\7\\pwsh.exe\r\n"
            "421\t420\t1250\tC:\\Windows\\System32\\cmd.exe\r\n"
            "422\t421\t1300\tC:\\Program Files\\nodejs\\node.exe\r\n"
            "500\t100\t1100\tC:\\Users\\me\\AppData\\Local\\AnthropicClaude\\app-1.2.3\\claude.exe\r\n"
            "511\t500\t1300\tC:\\Users\\me\\AppData\\Roaming\\Claude\\claude-code\\2.1.0\\claude.exe\r\n"
            "611\t9999\t1300\tclaude.exe\r\n"
            "700\t100\t5000\tC:\\Windows\\System32\\cmd.exe\r\n"
            "711\t700\t1300\tC:\\Users\\me\\.local\\bin\\claude.exe\r\n"
            "800\t100\t1000\tC:\\Python312\\python.exe\r\n"
            "811\t800\t1300\tC:\\Users\\me\\.local\\bin\\claude.exe\r\n"
            "不是进程表的一行\r\n\r\n")
        self.assertEqual((len(table), table[4], table[211]), (20, (0, "System", None), (210, "C:\\Users\\me\\.local\\bin\\claude.exe", 1300)))
        self.assertEqual(cam.process_ancestors(211, table), [210, 200, 100, 4])
        frm = lambda pid: cam.launched_from(pid, table, me=800)  # noqa: E731
        self.assertEqual([frm(p) for p in (211, 311, 411, 511, 611, 811)],
                         ["VS Code 里开的", "Windows 终端里开的", "PowerShell 窗口里开的", "Claude 桌面版里开的", "", cam.LAUNCHED_BY_CAM])
        self.assertEqual(frm(422), "PowerShell 窗口里开的")  # 几层 shell 套着（PowerShell 窗口里经 cmd 的包装脚本）：算最外面那层，人看到的是那个窗口
        # Windows 上父进程退了以后 pid 会被别的程序拿去用：“父进程”比它还晚启动的不算
        with mock.patch.object(cam, "IS_WIN", True):
            self.assertEqual((frm(711), frm(211)), ("", "VS Code 里开的"))
        with mock.patch.object(cam, "IS_WIN", False):
            self.assertEqual(frm(711), "命令提示符（cmd）窗口里开的")
        for path, want in (("/usr/share/code/code", "VS Code 里开的"), ("C:\\Program Files\\cursor\\Cursor.exe", "Cursor 里开的"),
                           ("/Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper (Plugin).app/Contents/MacOS/Code Helper (Plugin)", "VS Code 里开的"),
                           ("/Applications/Claude.app/Contents/MacOS/Claude", "Claude 桌面版里开的"), ("tmux", "tmux 里开的"),
                           ("-zsh", "终端里开的"), ("sshd: me@pts/0", "SSH 远程登录后开的"),
                           ("/Applications/iTerm.app/Contents/MacOS/iTerm2", "iTerm 里开的"),
                           ("/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal", "“终端”App 里开的"),
                           ("/usr/bin/python3", ""), ("C:\\Windows\\explorer.exe", ""), ("", "")):
            self.assertEqual(cam._launcher_phrase(path)[0], want, path)
        self.assertEqual(cam.running_row_text({"pid": 7, "project": "alpha", "cwd": "~/work/alpha", "from": "VS Code 里开的"}),
                         "alpha（~/work/alpha） · VS Code 里开的 · pid 7")
        self.assertEqual(cam.running_row_text({"pid": 7, "project": None, "cwd": None, "from": "", "exe": "~/.local/bin/claude.exe"}),
                         "~/.local/bin/claude.exe · pid 7")
        self.assertEqual(cam.running_row_text({"pid": 7}), "pid 7")

        # 结束：现查一遍进程再动手；cam 自己所在的那个 claude（13）不动；先客气地结束，等一半时间还没退的改用强制
        alive, killed = {11: "claude", 12: "claude --resume", 13: "claude"}, []
        cam.running_claude_processes = lambda: list(alive.items())
        parents = {1: (0, "/sbin/init", None), 11: (1, "claude", None), 12: (1, "claude", None), 13: (1, "claude", None),
                   os.getpid(): (13, "python3", None)}

        def kill(pid, hard=False):
            killed.append((pid, hard))
            if pid != 12 or hard:
                alive.pop(pid, None)

        with mock.patch.object(cam, "_kill_pid", kill), mock.patch.object(cam, "process_parents", lambda: dict(parents)), \
                mock.patch.object(cam, "IS_WIN", False):
            rows = {r["pid"]: r for r in cam.running_claude_view()}
            self.assertEqual([rows[p]["host"] for p in (11, 12, 13)], [False, False, True])
            r = cam.quit_claude_processes(wait=1.2)
            self.assertEqual(killed, [(11, False), (12, False), (12, True)])
            self.assertEqual((r["ended"], r["running"], [(p["pid"], p["host"]) for p in r["procs"]]), (2, 1, [(13, True)]))
            # 退不掉的（没有权限、又被开起来）：等到时限，照实说还剩哪个
            alive.update({14: "claude"})
            parents[14] = (1, "claude", None)
            killed.clear()
            with mock.patch.object(cam, "_kill_pid", lambda pid, hard=False: killed.append((pid, hard))):
                t0 = time.monotonic()
                r = cam.quit_claude_processes(wait=0.8)
                self.assertLess(time.monotonic() - t0, 5)
            self.assertEqual((r["ended"], r["running"], sorted(killed)), (0, 2, [(14, False), (14, True)]))
            alive.pop(14)
            # 进程的上下级没查出来，cam 又是从某个 claude 里面启动的（CLAUDECODE）：认不出是哪个，什么都不结束；不在 claude 里面就照常结束
            alive.update({15: "claude"})
            killed.clear()
            with mock.patch.object(cam, "process_parents", lambda: {}):
                with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
                    with self.assertRaises(cam.CamError) as cm:
                        cam.quit_claude_processes(wait=0.5)
                    self.assertIn("什么都没结束", str(cm.exception))
                    self.assertEqual((killed, sorted(alive)), ([], [13, 15]))
                env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
                with mock.patch.dict(os.environ, env, clear=True):
                    r = cam.quit_claude_processes(wait=1.2)
                self.assertEqual((r["ended"], sorted(killed), sorted(alive)), (2, [(13, False), (15, False)], []))
            alive.update({13: "claude"})
            # 进程表查不出来：什么都不结束
            killed.clear()
            cam.running_claude_processes = lambda: cam.ProcsUnknown()
            with self.assertRaises(cam.CamError) as cm:
                cam.quit_claude_processes(wait=0.5)
            self.assertIn("什么都没结束", str(cm.exception))
            self.assertEqual(killed, [])
            self.assertEqual((cam.env_purge_running(), cam.running_claude_view()), ({"running": None, "procs": None}, None))
            self.assertIn("看不出有没有 claude 在运行", cam.running_block())

        # 面板走的接口
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.assertEqual(self.run_cam("import", "--label", "A"), 0)
        cfg = os.path.join(self.tmp, ".claude")
        write(os.path.join(cfg, "settings.json"), "{}")
        store = cam.Store()
        token = cam.server_token(store)
        srv = cam.ThreadingServer(("127.0.0.1", 0), cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method, path, body=None):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}", method=method,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            try:
                with opener.open(req, timeout=60) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.loads(e.read().decode() or "{}")

        alive.clear()
        alive[21] = "claude --resume SECRET-PROMPT"
        cam.running_claude_processes = lambda: list(alive.items())
        killed.clear()
        try:
            with mock.patch.object(cam, "_kill_pid", kill), \
                    mock.patch.object(cam, "process_parents", lambda: {1: (0, "/sbin/init", None), 20: (1, "/usr/share/code/code", None),
                                                                      21: (20, "/home/me/.local/bin/claude", None)}):
                st, v = call("GET", "/api/env-purge")
                self.assertEqual((st, v["running"]), (200, 1))
                self.assertEqual(v["procs"], [{"pid": 21, "project": None, "cwd": None, "started_at": None, "from": "VS Code 里开的",
                                               "exe": "/home/me/.local/bin/claude", "host": False}])
                self.assertNotIn("SECRET", json.dumps(v, ensure_ascii=False))  # 只给程序路径，不给命令行
                self.assertEqual(call("GET", "/api/env-purge?running=1"), (200, {"running": 1, "procs": v["procs"]}))
                # 有 claude 开着：清不了（带 force 也不认），错误里写着是哪个
                for body in ({"purge": True, "confirm": "彻底清理"}, {"purge": True, "confirm": "彻底清理", "force": True}):
                    st, res = call("POST", "/api/env-purge", body)
                    self.assertEqual(st, 400)
                    self.assertIn("有 1 个 claude 在运行（/home/me/.local/bin/claude · VS Code 里开的 · pid 21）：先退出所有 claude 再彻底清理", res["error"])
                self.assertTrue(os.path.isdir(cfg))
                # 结束它：要带确认词；结束完回还剩几个
                st, res = call("POST", "/api/env-purge", {"quit_running": True})
                self.assertEqual((st, killed), (400, []))
                self.assertIn("结束 claude", res["error"])
                self.assertEqual(call("POST", "/api/env-purge", {"quit_running": True, "confirm": "结束 claude"}),
                                 (200, {"ended": 1, "running": 0, "procs": []}))
                self.assertEqual(killed, [(21, False)])
                self.assertEqual(call("GET", "/api/env-purge?running=1"), (200, {"running": 0, "procs": []}))
                # 进程查不出来：不带 force 不清；人勾了“已经都退掉了”（force）才清
                cam.running_claude_processes = lambda: cam.ProcsUnknown()
                self.assertEqual(call("GET", "/api/env-purge?running=1"), (200, {"running": None, "procs": None}))
                st, res = call("POST", "/api/env-purge", {"quit_running": True, "confirm": "结束 claude"})
                self.assertEqual(st, 400)
                self.assertIn("什么都没结束", res["error"])
                st, res = call("POST", "/api/env-purge", {"purge": True, "confirm": "彻底清理"})
                self.assertEqual(st, 400)
                self.assertIn("看不出有没有 claude 在运行", res["error"])
                self.assertTrue(os.path.isdir(cfg))
                st, res = call("POST", "/api/env-purge", {"purge": True, "confirm": "彻底清理", "force": True})
                self.assertEqual(st, 200, res)
                self.assertFalse(os.path.exists(cfg))
        finally:
            srv.shutdown()
            srv.server_close()

    @unittest.skipIf(os.name == "nt", "假的 /proc 用符号链接记工作目录（Linux 的做法），Windows 上跳过")
    def test_running_claude_view_reads_project_and_launcher_from_proc(self):
        """“还开着的是哪个 claude”：哪个项目（文件夹）、多久前开的、从哪个程序里开的，都从进程表里读；cam 自己所在的那个标出来。"""
        cam = self.cam
        proj = os.path.join(self.tmp, "work", "alpha")
        os.makedirs(proj)
        self._fake_proc(1, ["/sbin/init"], age=90000)
        self._fake_proc(40, ["/usr/share/code/code", "--unity-launch"], age=5000, parent=1)
        self._fake_proc(41, ["/bin/bash"], age=4000, parent=40)
        self._fake_proc(42, ["claude"], {}, cwd=proj, age=600, parent=41)
        self._fake_proc(50, ["tmux", "new-session"], age=5000, parent=1)
        self._fake_proc(51, ["-bash"], age=4000, parent=50)
        self._fake_proc(52, ["claude", "--resume"], {"DISCORD_STATE_DIR": "/x/discord"}, cwd=self.tmp, age=60, parent=51)
        self._fake_proc(53, ["/opt/claude/versions/2.1.0", "-p", "SECRET-PROMPT"], age=30, parent=51)  # 读不到工作目录
        self._fake_proc(os.getpid(), ["python3", "cam.py", "serve"], age=20, parent=52)  # 这个 cam 就在 52 那个 claude 里面跑
        cam.running_claude_processes = self._real_procs  # 读上面那个假的 /proc（tearDown 换回去）
        table = cam.process_parents()
        self.assertEqual((table[42][:2], table[41][:2], table[1][0]), ((41, "claude"), (40, "/bin/bash"), 0))
        self.assertEqual(cam.process_ancestors(os.getpid(), table), [52, 51, 50, 1])
        v = cam.env_purge_running()
        rows = {r["pid"]: r for r in v["procs"]}
        self.assertEqual((v["running"], sorted(rows)), (3, [42, 52, 53]))
        a, b, c = rows[42], rows[52], rows[53]
        self.assertEqual((a["project"], a["from"], a["host"], a["exe"]), ("alpha", "VS Code 里开的", False, ""))
        self.assertTrue(a["cwd"].startswith("~/") and a["cwd"].endswith("work/alpha"), a["cwd"])
        age = time.time() - cam.parse_iso(a["started_at"]).timestamp()
        self.assertTrue(590 <= age <= 620, age)
        self.assertEqual((b["project"], b["cwd"], b["from"], b["host"]), ("Discord 机器人主会话", "~", "tmux 里开的", True))
        self.assertEqual((c["project"], c["cwd"], c["from"], c["exe"]), (None, None, "tmux 里开的", "/opt/claude/versions/2.1.0"))
        self.assertEqual(cam.running_row_text(c), "/opt/claude/versions/2.1.0 · tmux 里开的 · pid 53")
        msg = cam.running_block()
        self.assertTrue(msg.startswith("有 3 个 claude 在运行（"), msg)
        self.assertIn(f"alpha（{a['cwd']}） · VS Code 里开的 · pid 42", msg)
        self.assertNotIn("SECRET", json.dumps(v, ensure_ascii=False) + msg)
        with self.assertRaises(cam.CamError) as cm:
            cam.env_purge(cam.Store())
        self.assertIn("pid 42", str(cm.exception))
        self.assertIn("先退出所有 claude 再彻底清理", str(cm.exception))
        # 同一个进程只往上找一次父进程（Windows 上那是一次 PowerShell）；面板隔几秒问一次，不该每次都查
        with mock.patch.object(cam, "process_parents", side_effect=AssertionError("不该再查")):
            self.assertEqual(cam.env_purge_running()["procs"][0]["pid"], v["procs"][0]["pid"])
        # 结束：52 是 cam 自己所在的，不动
        killed = []

        def kill(pid, hard=False):
            killed.append(pid)
            shutil.rmtree(os.path.join(os.environ["CAM_TEST_PROC_ROOT"], str(pid)))

        with mock.patch.object(cam, "_kill_pid", kill):
            r = cam.quit_claude_processes(wait=2)
        self.assertEqual((sorted(killed), r["ended"], r["running"], [p["pid"] for p in r["procs"]]), ([42, 53], 2, 1, [52]))

    def test_env_purge_and_restore(self):
        """彻底清理：整个 Claude Code 配置移进备份目录（相当于重装），当前登录先存进 cam；恢复时放回去，清理后新生成的那份改名留着。"""
        cam = self.cam
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.assertEqual(self.run_cam("import", "--label", "A"), 0)
        cfg = os.path.join(self.tmp, ".claude")
        with open(os.path.join(cfg, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"theme": "dark"}, f)
        store = cam.Store()
        view = cam.env_purge_view(store)
        self.assertTrue(any(m["path"].endswith(".claude") for m in view["move"]))
        self.assertIsNone(view["restore_at"])
        with mock.patch.object(cam, "running_claude_processes", lambda: [(1, "claude")]):
            with self.assertRaises(cam.CamError):
                cam.env_purge(store)
        dest = cam.env_purge(store)
        self.assertFalse(os.path.exists(cfg))
        self.assertFalse(os.path.exists(self.cj_path))
        self.assertTrue(os.path.isfile(os.path.join(dest, "claude-config", "settings.json")))
        self.assertIsNone(self.data()["active"]["claude_code"])  # 退出了登录；账号还在 cam 里，能切回来
        self.assertTrue(any(a["label"] == "A" for a in self.data()["accounts"]))
        os.makedirs(cfg)  # 之后又运行了 claude：生成了一份新的
        with open(os.path.join(cfg, "settings.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        self.assertTrue(cam.env_purge_view(store)["restore_at"])
        r = cam.env_purge_restore(store)
        with open(os.path.join(cfg, "settings.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"theme": "dark"})
        self.assertTrue(os.path.exists(self.cj_path))
        self.assertTrue(r["kept"] and os.path.isdir(os.path.join(self.tmp, os.path.basename(r["kept"][0]))))
        with self.assertRaises(cam.CamError):
            cam.env_purge_restore(store)  # 恢复过了
        # 命令行：--purge 之后 --restore
        self.assertEqual(self.run_cam("env", "clean", "--purge", "--apply", "-y"), 0)
        self.assertFalse(os.path.exists(cfg))
        self.assertEqual(self.run_cam("env", "clean", "--restore"), 0)
        self.assertTrue(os.path.isfile(os.path.join(cfg, "settings.json")))

    def test_open_wifi_shows_up_after_a_check(self):
        """连着开放 Wi-Fi 时环境检测记下来、面板的状态里带着；换到加密的就没有这一条。"""
        cam = self.cam
        self._two_accounts()
        store = cam.Store()
        with mock.patch.dict(os.environ, {"CAM_TEST_WIFI": "open:Cafe Free"}):
            self.assertEqual(cam.wifi_info(), {"ssid": "Cafe Free", "security": "open"})
            cam.check_region(store, max_age=0)
        st = cam.public_state(store, self.data())
        item = next(r for r in st["risks"] if r["kind"] == "wifi")
        self.assertEqual((item["level"], item["points"]), ("warn", 5))
        self.assertIn("“Cafe Free”没有加密", item["text"])
        self.assertEqual(st["region"]["wifi"], {"ssid": "Cafe Free", "security": "open"})
        with mock.patch.dict(os.environ, {"CAM_TEST_WIFI": "wpa:Home"}):
            cam.check_region(store, max_age=0)
        st = cam.public_state(store, self.data())
        self.assertFalse([r for r in st["risks"] if r["kind"] == "wifi"])
        self.assertEqual(st["region"]["wifi"], {"ssid": "Home", "security": "wpa"})
        cam.check_region(store, max_age=0)  # 测试里默认：没连 Wi-Fi
        self.assertIsNone(cam.public_state(store, self.data())["region"]["wifi"])

    def test_history_clean_removes_only_commands_with_keys(self):
        """cam history：命令历史里带密钥的命令在哪些文件、各几条；--clean（面板上是“清掉这几条命令”）只去掉那几条，别的一个字节不动，
        权限照旧、不留备份和临时文件；清的时候文件一直在变就不动它；密钥不出现在任何输出里。清完环境里那条提醒跟着没了。"""
        cam = self.cam
        self._two_accounts()
        store = cam.Store()
        key, relay = "sk-ant-api03-" + "q" * 24, "relay-SECRET-0001"
        zsh = os.path.join(self.tmp, ".zsh_history")
        bash = os.path.join(self.tmp, ".bash_history")
        fish = os.path.join(self.tmp, ".local", "share", "fish", "fish_history")
        clean = os.path.join(self.tmp, ".sh_history")
        zsh_keep = ": 1700000000:0;echo 你好\n: 1700000003:0;read -s ANTHROPIC_API_KEY\n: 1700000004:0;claude\n"

        def fill():
            write(zsh, ": 1700000000:0;echo 你好\n"
                       f": 1700000001:0;export ANTHROPIC_API_KEY={key}\n"
                       f": 1700000002:0;curl https://relay.example \\\n  -H 'Authorization: Bearer x' \\\n  -d ANTHROPIC_AUTH_TOKEN={relay}\n"
                       ": 1700000003:0;read -s ANTHROPIC_API_KEY\n: 1700000004:0;claude\n")
            write(bash, f"#1700000000\nls\n#1700000001\nexport ANTHROPIC_AUTH_TOKEN={relay}\n")
            write(fish, f"- cmd: ls\n  when: 1700000000\n- cmd: set -gx ANTHROPIC_API_KEY {relay}\n  when: 1700000001\n")
            write(clean, "ls\nunset ANTHROPIC_API_KEY\n")
            if os.name != "nt":
                os.chmod(zsh, 0o600)
                os.chmod(bash, 0o640)
        fill()
        # 只看这几个文件：这台电脑自己的 HISTFILE、PowerShell 的历史不碰
        only = mock.patch.dict(os.environ, {"CAM_TEST_HISTORY": os.pathsep.join([bash, zsh, fish, clean, os.path.join(self.tmp, "没有这个文件")])})
        only.start()
        self.addCleanup(only.stop)
        raw = lambda p: open(p, "rb").read().decode("utf-8")  # noqa: E731
        slash = lambda files: [dict(f, path=f["path"].replace("\\", "/")) for f in files]  # noqa: E731
        before = {p: raw(p) for p in (zsh, bash, fish, clean)}
        plan = cam.history_clean()
        self.assertEqual((slash(plan["files"]), plan["removed"], plan["applied"]),
                         ([{"path": "~/.bash_history", "removed": 1}, {"path": "~/.zsh_history", "removed": 2},
                           {"path": "~/.local/share/fish/fish_history", "removed": 1}], 4, False))
        self.assertEqual({p: raw(p) for p in before}, before)  # 只数，不动
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cam.main(["history"]), 0)
        self.assertIn("4 条命令带着密钥", out.getvalue())
        self.assertIn("cam history --clean", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cam.main(["history", "--clean"]), 1)  # 非交互、没加 -y：不动
        self.assertEqual({p: raw(p) for p in before}, before)
        # 清的时候有终端一直在往里写：三次都对不上就不动它，别的文件照清
        real_clean = cam.clean_history

        def busy(data, flavor):
            if flavor == "sh" and data.startswith(b"#1700000000"):
                with open(bash, "ab") as f:
                    f.write(b"pwd\n")
            return real_clean(data, flavor)
        with mock.patch.object(cam, "clean_history", busy):
            res = cam.history_clean(apply=True)
        by = {f["path"]: f for f in slash(res["files"])}
        self.assertIn("一直在变", by["~/.bash_history"]["error"])
        self.assertIn(relay, raw(bash))
        self.assertEqual((by["~/.zsh_history"].get("removed"), res["removed"]), (2, 3))
        self.assertEqual(raw(zsh), zsh_keep)
        self.assertEqual(raw(fish), "- cmd: ls\n  when: 1700000000\n")
        self.assertEqual(raw(clean), before[clean])
        if os.name != "nt":
            self.assertEqual(os.stat(zsh).st_mode & 0o777, 0o600)
        left = [n for n in os.listdir(self.tmp) if n.endswith((".cam-tmp", ".bak"))]
        self.assertEqual(left, [])
        # 命令行真的清：剩下的那个文件。上次没清完留下的临时文件不碍事
        fill()
        write(bash + ".cam-tmp", "上次留下的\n")
        cam.check_region(store, max_age=0)
        self.assertIn("history_key", [r["kind"] for r in cam.public_state(store, self.data())["risks"]])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cam.main(["history", "--clean", "-y"]), 0)
        text = out.getvalue()
        self.assertIn("已去掉 4 条命令", text)
        self.assertIn("unset HISTFILE", text)
        self.assertNotIn(key, text)
        self.assertNotIn(relay, text)
        self.assertEqual(raw(bash), "#1700000000\nls\n")
        if os.name != "nt":
            self.assertEqual(os.stat(bash).st_mode & 0o777, 0o640)
        self.assertEqual(cam.history_clean()["files"], [])
        self.assertNotIn("history_key", [r["kind"] for r in cam.public_state(store, self.data())["risks"]])  # 不用重新检测，提醒跟着没了
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cam.main(["history", "--clean", "-y"]), 0)
        self.assertIn("没有找到密钥", out.getvalue())
        # 人自己清的（没经过 cam）：cam history 看到没有了，环境里那条提醒跟着没了
        fill()
        cam.check_region(store, max_age=0)
        for p in (zsh, bash, fish):
            write(p, "ls\n")
        self.assertIn("history_key", [r["kind"] for r in cam.public_state(store, self.data())["risks"]])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cam.main(["history"]), 0)
        self.assertNotIn("history_key", [r["kind"] for r in cam.public_state(store, self.data())["risks"]])
        # 面板：先数给人看，确认了才清，回来的状态里那条提醒没了
        fill()
        cam.check_region(store, max_age=0)
        token = cam.server_token(store)
        srv = cam.ThreadingServer(("127.0.0.1", 0), cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def post(body):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/history/clean", method="POST",
                                         data=json.dumps(body).encode(),
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            with opener.open(req) as r:
                return r.read().decode()
        got = json.loads(post({}))
        self.assertEqual((got["removed"], got["applied"], "state" in got), (4, False, False))
        self.assertIn(key, raw(zsh))
        text = post({"apply": True})
        got = json.loads(text)
        self.assertEqual((got["removed"], got["applied"]), (4, True))
        self.assertIn("unset HISTFILE", got["note"])
        self.assertNotIn("history_key", [r["kind"] for r in got["state"]["risks"]])
        self.assertNotIn(key, text)
        self.assertNotIn(relay, text)
        self.assertEqual(raw(zsh), zsh_keep)
        if os.name != "nt":  # 符号链接（dotfiles 管着的）：改的是它指向的文件，链接还在
            target = os.path.join(self.tmp, "dotfiles-history")
            write(target, f"ls\nexport ANTHROPIC_API_KEY={relay}\n")
            os.remove(zsh)
            os.symlink(target, zsh)
            self.assertEqual(cam.history_clean(apply=True)["removed"], 1)
            self.assertTrue(os.path.islink(zsh))
            self.assertEqual(raw(target), "ls\n")

    def test_security_checks_show_up_after_a_check(self):
        """命令历史里的密钥、不问就执行、钩子和 MCP、远程控制软件：环境检测记下来、面板的状态里带着、按规则扣分；
        密钥本身、钩子命令的参数都不出现在结果里。去掉以后再检测就没有了。"""
        cam = self.cam
        self._two_accounts()
        store = cam.Store()
        fake = "sk-ant-api03-" + "q" * 24
        hist = os.path.join(self.tmp, ".zsh_history")
        with open(hist, "w") as f:
            f.write(f": 1700000000:0;export ANTHROPIC_API_KEY={fake}\n: 1700000001:0;claude\n")
        settings = os.path.join(self.tmp, ".claude", "settings.json")
        with open(settings, "w") as f:
            json.dump({"permissions": {"defaultMode": "bypassPermissions"},
                       "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python3 ~/hooks/done.py --token abc123"}]}]}}, f)
        with mock.patch.dict(os.environ, {"CAM_TEST_PROCS": "explorer.exe,ToDesk.exe", "CAM_TEST_LISTEN": "7890,22"}):
            cam.check_region(store, max_age=0)
        st = cam.public_state(store, self.data())
        got = {r["kind"]: r for r in st["risks"]}
        self.assertEqual((got["history_key"]["level"], got["history_key"]["points"]), ("warn", 5))
        self.assertIn("命令历史里留着 Claude 的密钥（API Key）：", got["history_key"]["text"])
        self.assertIn(".zsh_history（1 处）", got["history_key"]["text"])
        self.assertIn("cam history --clean", got["history_key"]["advice"])
        self.assertEqual((got["perm_bypass"]["level"], got["perm_bypass"]["points"]), ("warn", 5))
        self.assertEqual((got["auto_run"]["level"], got["auto_run"]["points"]), ("info", 0))
        self.assertIn("1 个钩子（Stop → done.py）；1 个 MCP 服务器（m）", got["auto_run"]["text"])
        self.assertEqual((got["remote_app"]["level"], got["remote_app"]["text"]), ("info", "正在运行远程控制软件：ToDesk"))
        self.assertEqual((got["local_ports"]["points"], got["local_ports"]["text"]), (5, "本机开着代理软件的端口：7890（Clash）"))
        dumped = json.dumps(st, ensure_ascii=False)
        self.assertNotIn(fake, dumped)
        self.assertNotIn("abc123", dumped)
        self.assertEqual(st["risk_score"]["score"], 85)
        os.remove(hist)
        with open(settings, "w") as f:
            json.dump({}, f)
        cam.check_region(store, max_age=0)
        kinds = {r["kind"] for r in cam.public_state(store, self.data())["risks"]}
        self.assertFalse(kinds & {"history_key", "perm_bypass", "remote_app", "local_ports"})
        self.assertIn("auto_run", kinds)  # ~/.claude.json 里还配着 MCP 服务器 m

    def test_lan_exposed_panel_and_proxy(self):
        """对局域网开着的面板和本机代理：拿本机的局域网地址连得上才算，只听 127.0.0.1 的不算；
        桌面版设置里关了局域网访问的面板不算。"""
        cam = self.cam
        ips = cam.lan_ips()
        if not ips:
            self.skipTest("这台电脑没有局域网地址")

        def listener(host):
            s = socket.socket()
            s.bind((host, 0))
            s.listen(5)
            self.addCleanup(s.close)
            return s.getsockname()[1]
        open_port, local_only, panel_port = listener("0.0.0.0"), listener("127.0.0.1"), listener("0.0.0.0")
        os.makedirs(cam.cam_home(), exist_ok=True)
        desk = os.path.join(cam.cam_home(), "desktop.json")
        with open(desk, "w") as f:
            json.dump({"server_enabled": True, "port": panel_port}, f)  # 没写 lan：桌面版默认开着
        env = {"CAM_TEST_LAN_IP": ips[0], "HTTPS_PROXY": f"http://127.0.0.1:{open_port}", "ALL_PROXY": f"socks5://127.0.0.1:{local_only}"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(cam.lan_exposed(), {"panel": panel_port, "proxy": [f"127.0.0.1:{open_port}"]})
            with open(desk, "w") as f:
                json.dump({"server_enabled": True, "lan": False, "port": panel_port}, f)
            self.assertEqual(cam.lan_exposed()["panel"], None)
        self.assertEqual(cam.lan_exposed(), {"panel": None, "proxy": []})  # 测试里默认没有局域网地址

    def test_api_sees_a_different_region(self):
        """Claude Code 用的 API 地址看到的出口和 claude.ai 不一样：记下来，不在名单里的扣 60 分；一样的话服务检测里说一声。"""
        cam = self.cam
        self._two_accounts()
        store = cam.Store()

        class OtherExit(MockAnthropic):
            trace_loc = "CN"
        srv = QuietServer(("127.0.0.1", 0), OtherExit)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        other = f"http://127.0.0.1:{srv.server_address[1]}"
        with mock.patch.object(cam, "API_BASE", other):
            self.assertEqual(cam.domain_trace_urls(), [("127.0.0.1", other + "/cdn-cgi/trace")])
            cam.check_region(store, max_age=0)
            st = cam.public_state(store, self.data())
            self.assertEqual(st["region"]["domains"], [{"host": "127.0.0.1", "ip": "1.2.3.4", "loc": "CN", "status": "unsupported"}])
            item = next(r for r in st["risks"] if r["kind"] == "domain_region")
            self.assertEqual((item["level"], item["points"]), ("bad", 60))
            self.assertIn("claude.ai 看到的是 US（美国），127.0.0.1 看到的是 CN（中国大陆），不在支持名单内", item["text"])
            OtherExit.trace_loc = "US"
            items = cam.service_check(store)
            ok = next(i for i in items if i["kind"] == "domain_region")
            self.assertEqual((ok["level"], ok["text"]), ("ok", "127.0.0.1 看到的出口地区也是 US（美国）"))
        self.assertEqual(cam.domain_trace_urls(), [])  # 测试里 API、续登录和 claude.ai 是同一个地址：不重复问

    def test_service_check_reports_progress(self):
        """“重新检测”的进度：带着 run 检测时，/api/progress 说得出每一步在做还是做完了；做完后每一步都有结论。
        只有步骤名和状态，不带检测到的内容；关了外部 IP 查询就没有问第三方的那几步。"""
        cam = self.cam
        self._two_accounts()
        store = cam.Store()
        token = cam.server_token(store)
        srv = cam.ThreadingServer(("127.0.0.1", 0), cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def get(path):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}", headers={"Authorization": f"Bearer {token}"})
            with opener.open(req, timeout=60) as resp:
                return json.load(resp)

        def states(run):
            v = get(f"/api/progress?run={run}")
            return v, {s["key"]: s["state"] for s in v["steps"]}

        # 没有这次检测（还没开始、太久以前的）：空的步骤表
        self.assertEqual(get("/api/progress?run=nothing-yet"), {"steps": [], "done": False, "ms": 0})
        # 官方状态页卡住：别的步骤都做完了，它还在做，汇总评分那一步还没轮到
        MockAnthropic.slow = {"/summary.json": 30}
        res = {}
        th = threading.Thread(target=lambda: res.update(v=get("/api/service-check?run=flow-run-1")), daemon=True)
        th.start()
        quick = ("local", "dns", "exit", "isp", "stack", "plain", "api", "web", "auth")
        v, st = {}, {}
        end = time.time() + 15
        while time.time() < end:
            v, st = states("flow-run-1")
            if st and all(st[k] == "ok" for k in quick):
                break
            time.sleep(0.05)
        self.assertEqual({k: st.get(k) for k in quick}, dict.fromkeys(quick, "ok"))
        self.assertIn(st.get("stun"), ("ok", "fail"))  # STUN/DNS leak 在测试里探测失败是正常的
        self.assertIn(st.get("dns_leak"), ("ok", "fail"))
        self.assertIn(st.get("network"), ("ok", "fail", "skip"))  # 网络指纹探测在测试里可能跳过
        self.assertEqual((st["status"], st["score"], st["tls"], v["done"]), ("run", "wait", "skip", False))
        MockAnthropic.hold.set()  # 放行
        th.join(30)
        self.assertTrue(res["v"]["items"])
        v, st = states("flow-run-1")
        self.assertTrue(v["done"])
        # 测试里的假接口不是 HTTPS；API、续登录和 claude.ai 是同一个地址，不用另问出口；STUN/DNS leak 在测试里探测失败
        actual_st = {s["key"]: s["state"] for s in v["steps"]}
        want = [(k, "skip" if k in ("tls", "domains") else "fail" if k in ("stun", "dns_leak")
                 else actual_st.get(k, "ok") if k == "network" else "ok") for k, _ in cam.service_steps(False, False)]
        self.assertEqual([(s["key"], s["state"]) for s in v["steps"]], want)
        self.assertEqual([s["label"] for s in v["steps"]], [label for _, label in cam.service_steps(False, False)])
        for s in v["steps"]:
            self.assertEqual(sorted(s), ["key", "label", "ms", "note", "state"])
            if s["state"] == "ok":
                self.assertIsInstance(s["ms"], int, s)
        self.assertNotIn("1.2.3.4", json.dumps(v))  # 出口 IP 这类检测到的内容不在进度里
        # 不带 run、run 不合规矩：照常检测，只是不记进度
        self.assertTrue(get("/api/service-check")["items"])
        self.assertTrue(get("/api/service-check?run=a%20b")["items"])
        self.assertEqual(get("/api/progress?run=a%20b")["steps"], [])
        # 关掉外部 IP 查询：没有问第三方的那几步（Anthropic 几处地址看到的出口照问）
        self.assertEqual(self.run_cam("risk", "--ip-lookup", "off"), 0)
        get("/api/service-check?run=flow-run-2")
        v, st = states("flow-run-2")
        self.assertEqual(list(st), ["local", "dns", "exit", "domains", "api", "web", "auth", "tls", "status", "score"])
        self.assertTrue(v["done"])

    def test_plain_http_tampering_is_flagged(self):
        """明文网页有没有被中途改动：取一个本该是空 204 的地址，被带去登录页、被塞了内容就标“注意”、扣 10 分；
        原样就没有这一条；“外部 IP 查询”关掉时不测。"""
        cam = self.cam
        self._two_accounts()
        store = cam.Store()
        for c in shared("service.json")["plain_http"]:
            self.assertEqual(cam.plain_http_verdict(c["status"], c["location"], c["body"]), c["expect"], c["name"])
        cam.check_region(store, max_age=0)
        self.assertEqual(MockAnthropic.plain_calls, 1)
        self.assertEqual(self.data()["region"]["plain_http"], {"ok": True})
        st = cam.public_state(store, self.data())
        self.assertIs(st["region"]["plain_http"], True)
        self.assertFalse([r for r in st["risks"] if r["kind"] == "http_tamper"])
        # 公共 Wi-Fi 的门户页
        MockAnthropic.plain_http = "portal"
        cam.check_region(store, max_age=0)
        st = cam.public_state(store, self.data())
        item = next(r for r in st["risks"] if r["kind"] == "http_tamper")
        self.assertEqual((item["level"], item["points"]), ("warn", 10))
        self.assertEqual(item["text"], "这张网在改动没加密的网页：被带去了 portal.hotel.example（HTTP 302）")
        self.assertIn("证书警告", item["advice"])
        self.assertIs(st["region"]["plain_http"], False)
        self.assertEqual(st["risk_score"]["score"], 90)
        # 被塞了内容
        MockAnthropic.plain_http = "inject"
        cam.check_region(store, max_age=0)
        item = next(r for r in cam.risk_items(self.data()) if r["kind"] == "http_tamper")
        self.assertIn("回来的是一段内容（本该是空的）", item["text"])
        # 那个地址连不上：不知道，不留上一次的结论
        with mock.patch.object(cam, "PLAIN_HTTP_URL", f"http://127.0.0.1:{free_port()}/generate_204"):
            cam.check_region(store, max_age=0)
        self.assertNotIn("plain_http", self.data()["region"])
        self.assertIsNone(cam.public_state(store, self.data())["region"]["plain_http"])
        # 关掉外部 IP 查询：不测，“会访问的服务”里也没有它
        n = MockAnthropic.plain_calls
        cam.save_privacy(store, {"ip_lookup": "off"})
        cam.check_region(store, max_age=0)
        self.assertEqual(MockAnthropic.plain_calls, n)
        self.assertFalse([x for x in cam.privacy_view(store)["sources"] if "cp.cloudflare.com" in x["name"]])
        cam.save_privacy(store, {"ip_lookup": "auto"})
        self.assertTrue([x for x in cam.privacy_view(store)["sources"] if "cp.cloudflare.com" in x["name"]])

    def test_claude_alias_in_shell_config_is_only_a_notice(self):
        """终端配置里给 claude 起的别名、同名函数：只提示在哪一行（不显示内容，里面可能带 Key），不算问题、一键清理不动它；
        指到 cam claude 的不提。"""
        cam = self.cam
        with open(os.path.join(self.tmp, ".zshrc"), "w", encoding="utf-8") as f:
            f.write("export PATH=$HOME/bin:$PATH\n"
                    "alias claude='ANTHROPIC_API_KEY=SECRET-in-alias claude --verbose'\n"
                    "# alias claude=old\n"
                    "alias cc=claude\n")
        with open(os.path.join(self.tmp, ".bashrc"), "w", encoding="utf-8") as f:
            f.write("claude() {\n  /opt/tools/wrap.sh \"$@\"\n}\n"
                    "function claude {\n  cam claude \"$@\"\n}\n"
                    "alias claude=\"cam claude\"\n")
        got = cam.claude_wrap_findings()
        self.assertEqual([(f["level"], f["fix"], f["optional"]) for f in got], [("info", None, False)] * 2)
        texts = sorted(f["text"] for f in got)
        self.assertIn("~/.bashrc 第 1 行给 claude 定义了同名函数", texts[0])
        self.assertIn("~/.zshrc 第 2 行给 claude 定义了别名", texts[1])
        self.assertNotIn("SECRET", json.dumps(got, ensure_ascii=False))
        self.assertIn("是你自己加的", got[0]["advice"])
        plan = cam.env_fix_plan(None, with_cache=False)
        self.assertFalse(plan["fix"])  # 一键清理不动它
        self.assertEqual(len([f for f in plan["manual"] if "给 claude 定义了" in f["text"]]), 2)
        self.assertFalse([t for t in cam.override_findings() if "给 claude 定义了" in t])  # 不算“让 Claude Code 不用订阅登录的设置”

    def test_credentials_file_readable_by_others_is_flagged(self):
        """Claude Code 的登录凭据文件别的用户也读得到：环境里标“注意”、扣 15 分，诊断报告里也写；只有自己能读就没有这一条。只看，不改。"""
        if os.name == "nt":
            self.skipTest("Windows 的权限不是这么管的")
        cam = self.cam
        self._two_accounts()
        store = cam.Store()
        self.assertIsNone(cam.creds_file_mode())  # Claude Code 自己写的：600
        os.chmod(self.creds_path, 0o644)
        self.assertEqual(cam.creds_file_mode(), "644")
        cam.check_region(store, max_age=0)
        d = self.data()
        item = next(r for r in cam.risk_items(d) if r["kind"] == "creds_perm")
        self.assertEqual((item["level"], cam.risk_points(item)), ("warn", 15))
        self.assertIn("权限是 0644", item["text"])
        self.assertIn("chmod 600 ~/.claude/.credentials.json", item["advice"])
        self.assertEqual(os.stat(self.creds_path).st_mode & 0o777, 0o644)  # 只看，不改
        rep = cam.account_diagnostic(store, d, d["accounts"][0]["id"])
        text = cam.diagnostic_text(rep)
        self.assertIn("凭据文件权限 0644（别的用户读得到）", text)
        self.assertIn("hosts 文件没动 Claude 的域名", text)
        self.assertIn("## 环境评分的变化", text)
        self.assertIn("−15 分", text)
        os.chmod(self.creds_path, 0o600)
        cam.check_region(store, max_age=0)
        self.assertFalse([r for r in cam.risk_items(self.data()) if r["kind"] == "creds_perm"])

    @unittest.skipIf(os.name == "nt", "假的 claude 是 shell 脚本")
    def test_claude_version_is_asked_once_while_listing(self):
        """列清单时问 claude 的版本：同一份程序刚问过就不再起一次进程（Windows 上起一次要一两秒，点一次“一键清理”前后要问好几遍）；
        程序文件变了（升级、重装）、或者 cam 自己卸载 / 升级 / 安装之后重问；没问到的不记。"""
        cam = self.cam
        cam.versions_forget()
        bindir, log = os.path.join(self.tmp, "ver-bin"), os.path.join(self.tmp, "ver.log")
        exe = os.path.join(bindir, "claude")
        stub(bindir, "claude", f'echo x >> "{log}"\necho "2.1.0 (Claude Code)"')

        def asked():
            with open(log, encoding="utf-8") as f:
                return len(f.read().split())
        self.assertEqual(cam.claude_version_soon(exe), "2.1.0 (Claude Code)")
        self.assertEqual(cam.claude_version_soon(exe), "2.1.0 (Claude Code)")
        self.assertEqual(asked(), 1)
        self.assertEqual(cam.claude_version(exe), "2.1.0 (Claude Code)")  # 不带“记着”的那个每次都真问（升级后核对用）
        self.assertEqual(asked(), 2)
        self.assertEqual(cam.claude_version_soon(exe, ttl=0), "2.1.0 (Claude Code)")  # 过了时限
        self.assertEqual(asked(), 3)
        stub(bindir, "claude", f'echo x >> "{log}"\necho "2.1.10 (Claude Code)"')  # 文件变了：重问
        self.assertEqual(cam.claude_version_soon(exe), "2.1.10 (Claude Code)")
        self.assertEqual(asked(), 4)
        cam.versions_forget()
        self.assertEqual(cam.claude_version_soon(exe), "2.1.10 (Claude Code)")
        self.assertEqual(asked(), 5)
        # 列清单（两遍）：只起一次进程
        cam.versions_forget()
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([bindir, "/usr/bin", "/bin"])}):
            cam.env_fix_plan(None, auto_install=False)
            cam.purge_env_items()
        self.assertEqual(asked(), 6)
        # 没问到的（坏了的程序）不记：修好就能马上问到
        cam.versions_forget()
        stub(bindir, "claude", "exit 3")
        self.assertIsNone(cam.claude_version_soon(exe))
        self.assertEqual(cam._VERSIONS, {})
        self.assertIsNone(cam.claude_version_soon(os.path.join(bindir, "nope")))

    def test_sizes_are_measured_fast_cached_and_never_hold_up_the_purge_view(self):
        """量大小：目录里所有文件加起来，链接不跟过去。面板问“彻底清理”那一块时限时量：没量完的先空着（"sizing"），
        后台接着量，量完记着——整份配置按时间认新旧，备份按变没变过认；清理、删备份、恢复之后作废重量。"""
        cam = self.cam
        cam.sizes_forget()
        d = os.path.join(self.tmp, "sized")
        os.makedirs(os.path.join(d, "a", "b"))
        for rel, n in (("one", 10), (os.path.join("a", "two"), 200), (os.path.join("a", "b", "three"), 3000)):
            with open(os.path.join(d, rel), "wb") as f:
                f.write(b"x" * n)
        self.assertEqual(cam.path_size(d), 3210)
        self.assertEqual(cam.path_size(os.path.join(d, "one")), 10)
        self.assertEqual(cam.path_size(os.path.join(d, "nope")), 0)
        if os.name != "nt":
            os.symlink(os.path.join(d, "a"), os.path.join(d, "again"))  # 指到目录的链接：不跟过去再算一遍
            self.assertLess(cam.path_size(d), 3210 + 200)
            os.unlink(os.path.join(d, "again"))
        real, calls, gate = cam.path_size, [], threading.Event()

        def slow(p, stop=None):
            calls.append(p)
            gate.wait(10)
            return real(p)
        with mock.patch.object(cam, "path_size", slow):
            self.assertEqual(cam.sizes_soon([(d, None)], wait=0.05), [None])  # 没量完：先空着
            self.assertEqual(cam.sizes_soon([(d, None)], wait=0.05), [None])  # 还在量：不另起一个
            self.assertEqual(len(calls), 1)
            gate.set()
            self.assertEqual(cam.sizes_soon([(d, None)], wait=10), [3210])
            self.assertEqual(cam.sizes_soon([(d, None)], wait=0), [3210])  # 记着：不再量
            self.assertEqual(len(calls), 1)
            self.assertEqual(cam.sizes_soon([(d, None)], wait=10, ttl=0), [3210])  # 过了时限：重量
            self.assertEqual(len(calls), 2)
            # 给了记号的（备份）：记号不变一直用，变了才重量
            self.assertEqual(cam.sizes_soon([(d, (1, 1))], wait=10), [3210])
            self.assertEqual(cam.sizes_soon([(d, (1, 1))], wait=10, ttl=0), [3210])
            self.assertEqual(len(calls), 3)
            self.assertEqual(cam.sizes_soon([(d, (2, 1))], wait=10), [3210])
            self.assertEqual(len(calls), 4)
            cam.sizes_forget()
            self.assertEqual(cam.sizes_soon([(d, (2, 1))], wait=10), [3210])
            self.assertEqual(len(calls), 5)
        # 量到一半目录被清理 / 恢复过（sizes_forget）：那次量出来的数不作数，重新量
        gate2, n2 = threading.Event(), []

        def late(p, stop=None):
            n2.append(p)
            if len(n2) == 1:
                gate2.wait(10)
                return 999
            return real(p)
        with mock.patch.object(cam, "path_size", late):
            cam.sizes_forget()
            self.assertEqual(cam.sizes_soon([(d, None)], wait=0.05), [None])
            old = cam._SIZING[os.path.normcase(os.path.abspath(d))]
            cam.sizes_forget()
            gate2.set()
            old.join(10)
            self.assertEqual(cam.sizes_soon([(d, None)], wait=10), [3210])
        # 要搬、要删目录时（sizes_paused）：正在量的马上停下、放开目录（Windows 上有人列着目录就搬不动），这段时间里不再开始量；
        # 出来以后照常量。量到一半叫停返回 None
        self.assertIsNone(cam.path_size(d, stop=lambda: True))
        self.assertEqual(cam.path_size(d, stop=lambda: False), 3210)
        walking, seen_stop = threading.Event(), []

        def walker(p, stop=None):
            walking.set()
            for _ in range(1000):
                if stop():
                    seen_stop.append(1)
                    return None
                time.sleep(0.01)
            return real(p)
        with mock.patch.object(cam, "path_size", walker):
            cam.sizes_forget()
            self.assertEqual(cam.sizes_soon([(d, None)], wait=0.05), [None])
            self.assertTrue(walking.wait(5))
            th = cam._SIZING[os.path.normcase(os.path.abspath(d))]
            t0 = time.monotonic()
            with cam.sizes_paused():
                self.assertFalse(th.is_alive())  # 进来时已经等它停了
                self.assertLess(time.monotonic() - t0, 4)
                self.assertEqual(seen_stop, [1])
                self.assertEqual(cam.sizes_soon([(d, None)], wait=0.2), [None])  # 这段时间不开始量
                self.assertEqual(cam._SIZING, {})
                with cam.sizes_paused():  # 可以套着用（彻底清理里面还有一次一键清理）
                    pass
                self.assertEqual(cam.sizes_soon([(d, None)], wait=0.2), [None])
        self.assertEqual(cam.sizes_soon([(d, None)], wait=10), [3210])
        # 量的时候出了意想不到的错：不记，不卡住，下次问再量
        with mock.patch.object(cam, "path_size", lambda p, stop=None: (_ for _ in ()).throw(RuntimeError("boom"))):
            cam.sizes_forget()
            self.assertEqual(cam.sizes_soon([(d, None)], wait=10), [None])
        self.assertEqual(cam.sizes_soon([(d, None)], wait=10), [3210])
        # “彻底清理”那一块：量不完也马上回，清单照样有；量完了下次就带上大小
        store = cam.Store()
        cam.sizes_forget()
        v = cam.env_purge_view(store)
        self.assertFalse(v["sizing"])
        self.assertTrue(v["move"] and all(isinstance(m["size"], str) for m in v["move"]))
        self.assertEqual(v["backups"], {"count": 0, "size": "0 B"})
        first = cam.env_purge(store)  # 留下一份备份
        os.makedirs(os.path.join(self.tmp, ".claude"))
        with open(os.path.join(self.tmp, ".claude", "settings.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        hold = threading.Event()

        def stuck(p, stop=None):
            hold.wait(10)
            return real(p)
        try:
            with mock.patch.object(cam, "path_size", stuck):
                t0 = time.monotonic()
                v = cam.env_purge_view(store, wait=0.05)
                self.assertLess(time.monotonic() - t0, 5)
                self.assertTrue(v["sizing"])
                self.assertTrue(v["move"] and all(m["size"] is None for m in v["move"]))
                self.assertEqual(v["backups"], {"count": 1, "size": None})
                self.assertTrue(v["restore_at"])
                # 面板等大小时隔两秒问一次：只回大小那几样，别的不重查
                with mock.patch.object(cam, "purge_env_items", lambda: (_ for _ in ()).throw(AssertionError("只问大小时不该重查清单"))):
                    self.assertEqual(sorted(cam.env_purge_view(store, wait=0.05, sizes_only=True)), ["backups", "move", "sizing"])
                hold.set()
                for _ in range(100):
                    v = cam.env_purge_view(store, wait=0.2)
                    if not v["sizing"]:
                        break
            self.assertFalse(v["sizing"])
            self.assertRegex(v["backups"]["size"], r"^\d")
            self.assertTrue(all(isinstance(m["size"], str) for m in v["move"]))
        finally:
            hold.set()
        # 彻底清理、恢复、一键清理、删备份动手的时候量大小都是停着的，做完放开
        def held_while(name, do, result=None):
            seen, orig = [], getattr(cam, name)
            with mock.patch.object(cam, name, lambda *a, **k: (seen.append(cam._SIZES_HOLD[0]), orig(*a, **k) if result is None else result)[1]):
                out = do()
            self.assertTrue(seen and all(n >= 1 for n in seen), (name, seen))
            self.assertEqual(cam._SIZES_HOLD[0], 0)
            return out
        second = held_while("_move_whole", lambda: cam.env_purge(store))
        held_while("now_iso", lambda: cam.env_purge_restore(store))
        held_while("_env_fix_apply", lambda: cam.env_fix_apply(store, cam.env_fix_plan(None)),
                   result={"done": [], "failed": [], "skipped": [], "backup": None, "next": []})
        held_while("_rmtree_quiet", lambda: cam.env_purge_drop_backups(store, keep=(first,)))
        self.assertFalse(os.path.exists(second))
        # 备份没变过：再问不重量（换成一量就出错的也没事）；删掉以后作废
        self.assertRegex(cam.env_purge_view(store)["backups"]["size"], r"^\d")  # 上面动过目录，量过的作废了：先量一遍
        with mock.patch.object(cam, "path_size", lambda p, stop=None: (_ for _ in ()).throw(AssertionError("不该再量备份"))
                               if os.path.abspath(p) == os.path.abspath(first) else real(p)):
            self.assertRegex(cam.env_purge_view(store)["backups"]["size"], r"^\d")
        cam.env_purge_drop_backups(store)
        self.assertEqual(cam.env_purge_view(store)["backups"], {"count": 0, "size": "0 B"})

    def test_env_purge_can_delete_backups(self):
        """彻底清理留下的备份可以删：确认时勾“同时删掉以前的”、勾“这次也不留”，或者单独删。只删 cam 备份目录里自己的那几份，
        一键清理的备份（-fix）、目录外面的东西不碰；删了就恢复不了，账号还在 cam 里。"""
        cam = self.cam
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.assertEqual(self.run_cam("import", "--label", "A"), 0)
        cfg = os.path.join(self.tmp, ".claude")
        store = cam.Store()
        root = os.path.join(store.root, "env-backups")

        def fresh_config(mark):  # 清理之后又运行了 claude：生成一份新的
            os.makedirs(cfg, exist_ok=True)
            with open(os.path.join(cfg, "settings.json"), "w", encoding="utf-8") as f:
                json.dump({"mark": mark}, f)
        purges = lambda: sorted(n for n in os.listdir(root) if n.endswith("-purge"))  # noqa: E731
        fresh_config(1)
        self.assertEqual(cam.env_purge_view(store)["backups"]["count"], 0)
        first = cam.env_purge(store)
        fresh_config(2)
        second = cam.env_purge(store)
        fix = os.path.join(root, "20260101-000000-000000-fix")  # 一键清理自己的备份：不归这里管
        os.makedirs(fix)
        with open(os.path.join(fix, "manifest.json"), "w") as f:
            f.write("{}")
        outside = os.path.join(self.tmp, "elsewhere")  # 备份目录里一个指到外面的链接：不跟过去删
        os.makedirs(os.path.join(outside, "claude-config"))
        if os.name != "nt":
            os.symlink(outside, os.path.join(root, "20260102-000000-000000-purge"))
        b = cam.env_purge_view(store)["backups"]
        self.assertEqual(b["count"], 2 if os.name == "nt" else 3)
        self.assertRegex(b["size"], r"^\d")
        # 1. 确认彻底清理时勾“同时删掉以前留下的备份”：以前的两份没了，这次的留着，还能恢复
        fresh_config(3)
        r = cam.env_purge_run(store, drop_backups=True)
        self.assertEqual((r["dropped"]["removed"], r["kept_backup"]), (2, True))
        self.assertFalse(os.path.exists(first) or os.path.exists(second))
        self.assertTrue(os.path.isfile(os.path.join(r["backup"], "claude-config", "settings.json")))
        self.assertTrue(os.path.isdir(fix))
        self.assertTrue(os.path.isdir(os.path.join(outside, "claude-config")))  # 链接指到的外面那份原样
        if os.name != "nt":
            self.assertEqual(r["dropped"]["left"], [cam.short_path(os.path.join(root, "20260102-000000-000000-purge"))])
            os.unlink(os.path.join(root, "20260102-000000-000000-purge"))
        self.assertEqual(purges(), [os.path.basename(r["backup"])])
        self.assertTrue(cam.env_purge_view(store)["restore_at"])
        # 2. 勾“这次也不留备份”：清掉的配置直接删了，备份目录里一份彻底清理的都不剩，恢复不了；账号还在 cam 里
        fresh_config(4)
        r = cam.env_purge_run(store, keep_backup=False)
        self.assertEqual((r["backup"], r["kept_backup"], r["dropped"]["removed"]), (None, False, 2))
        self.assertFalse(os.path.exists(cfg))
        self.assertEqual(purges(), [])
        self.assertIsNone(cam.env_purge_view(store)["restore_at"])
        with self.assertRaises(cam.CamError):
            cam.env_purge_restore(store)
        self.assertTrue(any(a["label"] == "A" for a in self.data()["accounts"]))
        self.assertTrue(os.path.isdir(fix))
        # 3. 单独删（命令行）：先预演，--apply -y 才删
        fresh_config(5)
        kept = cam.env_purge(store)
        code, out = self.run_cam_out("env", "clean", "--drop-backups")
        self.assertIn("将删除以前彻底清理留下的 1 份备份", out)
        self.assertIn("这只是预演", out)
        self.assertTrue(os.path.isdir(kept))
        code, out = self.run_cam_out("env", "clean", "--drop-backups", "--apply", "-y")
        self.assertIn("已删除 1 份备份", out)
        self.assertFalse(os.path.exists(kept))
        code, out = self.run_cam_out("env", "clean", "--drop-backups", "--apply", "-y")
        self.assertIn("没有彻底清理留下的备份", out)
        self.assertNotEqual(self.run_cam("env", "clean", "--no-backup", "--apply", "-y"), 0)  # 要和 --purge 一起用
        # 命令行的 --purge --no-backup
        fresh_config(6)
        code, out = self.run_cam_out("env", "clean", "--purge", "--no-backup", "--apply", "-y")
        self.assertIn("不留备份", out)
        self.assertIn("恢复不了", out)
        self.assertFalse(os.path.exists(cfg))
        self.assertEqual(purges(), [])
        # 面板的接口：只删备份要带“删除备份”四个字
        fresh_config(7)
        last = cam.env_purge(store)
        token = cam.server_token(store)
        srv = cam.ThreadingServer(("127.0.0.1", 0), cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def post(body):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/env-purge", method="POST", data=json.dumps(body).encode(),
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            try:
                with opener.open(req, timeout=20) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)
        self.assertEqual(post({"drop_backups": True})[0], 400)
        self.assertTrue(os.path.isdir(last))
        code, body = post({"drop_backups": True, "confirm": "删除备份"})
        self.assertEqual((code, body["dropped"]["removed"], body["dropped"]["left"]), (200, 1, []))
        self.assertFalse(os.path.exists(last))

    def test_env_fix_http_api(self):
        files = self._relay_setup()
        before = _rb(files["settings"])
        store = self.cam.Store()
        token = self.cam.server_token(store)
        srv = self.cam.ThreadingServer(("127.0.0.1", 0), self.cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method, path, body=None):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}", method=method,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            try:
                with opener.open(req, timeout=60) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.loads(e.read().decode() or "{}")

        try:
            self.assertEqual(call("GET", "/api/env-fix?probe=1"), (200, {"ok": True}))
            st, plan = call("GET", "/api/env-fix?offline=1")
            self.assertEqual(st, 200)
            self.assertNotIn("SECRET", json.dumps(plan, ensure_ascii=False))
            self.assertTrue(plan["fix"] and plan["optional"] and plan["undo_at"] is None)
            self.assertNotIn("score", plan)  # 本机配置只提示，不打分
            self.assertNotIn("fix", plan["fix"][0])  # 给面板的不带怎么改的细节
            self.assertEqual(call("POST", "/api/env-fix", {})[0], 400)  # 要带 apply: true
            # 和面板上确认过的清单（digest）不一样：不改
            st, res = call("POST", "/api/env-fix?offline=1", {"apply": True, "digest": "0" * 16})
            self.assertEqual(st, 400)
            self.assertIn("不一样", res.get("error", ""))
            self.assertEqual(_rb(files["settings"]), before)
            st, res = call("POST", "/api/env-fix?offline=1&run=apply-run-1", {"apply": True, "digest": plan["digest"]})
            self.assertEqual((st, res["failed"]), (200, []))
            self.assertNotEqual(_rb(files["settings"]), before)
            # 进度卡：列清单、确认清理各有哪几步，做完了都记着用时（页面上看得出慢在哪一步）
            pv = call("GET", "/api/progress?run=apply-run-1")[1]
            self.assertEqual([(x["key"], x["state"]) for x in pv["steps"]], [("recheck", "ok"), ("files", "ok")])
            self.assertTrue(pv["done"])
            self.assertTrue(call("GET", "/api/env-fix?offline=1&run=list-run-1")[1]["undo_at"])
            pv = call("GET", "/api/progress?run=list-run-1")[1]
            self.assertEqual([x["key"] for x in pv["steps"]], [k for k, _ in self.cam.ENV_FIX_STEPS])
            self.assertEqual({x["key"]: x["state"] for x in pv["steps"]}["latest"], "skip")  # ?offline=1：不联网查版本
            self.assertTrue(all(x["state"] == "ok" and isinstance(x["ms"], int) for x in pv["steps"] if x["key"] != "latest"), pv)
            self.assertTrue(pv["done"])
            st, res = call("POST", "/api/env-fix", {"undo": True})
            self.assertEqual((st, res["failed"]), (200, []))
            self.assertEqual(_rb(files["settings"]), before)
            # “Claude Code 默认开着的”单独做：指纹不对不改；对了只写能关的那项，中转设置不动；撤销改回去。
            # 这套配置的 settings.json 里本来就有 DISABLE_TELEMETRY=1：使用数据上报认成已经关了，能关的只剩起草反馈
            plan = call("GET", "/api/env-fix?offline=1")[1]
            self.assertEqual({x["key"]: x["on"] for x in plan["defaults"]}["telemetry"], False)
            self.assertEqual([x["key"] for x in plan["defaults"] if x["fixable"]], ["feedback"])
            st, res = call("POST", "/api/env-fix?offline=1", {"apply": True, "only": "defaults", "digest_defaults": "0" * 16})
            self.assertEqual(st, 400)
            self.assertEqual(_rb(files["settings"]), before)
            st, res = call("POST", "/api/env-fix?offline=1", {"apply": True, "only": "defaults", "digest_defaults": plan["digest_defaults"]})
            self.assertEqual((st, res["failed"], len(res["done"])), (200, [], 1))
            with open(files["settings"], encoding="utf-8") as f:
                now = json.load(f)
            self.assertEqual(now["feedbackDrafts"], "off")
            self.assertEqual(now["env"]["ANTHROPIC_AUTH_TOKEN"], "SECRET-1")  # 清理那几组的没动
            st, res = call("POST", "/api/env-fix", {"undo": True})
            self.assertEqual((st, res["failed"]), (200, []))
            self.assertEqual(_rb(files["settings"]), before)
            # 联网查最新版本：列清单时查一次、记一会儿（连不上时不让每点一次都再等一遍）；点“确认清理”不查
            # （面板上升级只提示、不替人做，查到查不到要改的东西都一样）
            asked = []
            self.cam._LATEST_SEEN.clear()
            with mock.patch.object(self.cam, "latest_claude_version", lambda *a, **k: asked.append(1)):  # 返回 None：没查到
                self.assertEqual(call("GET", "/api/env-fix?run=net-run-1")[0], 200)
                self.assertEqual(len(asked), 1)
                pv = call("GET", "/api/progress?run=net-run-1")[1]
                self.assertEqual({x["key"]: (x["state"], x["note"]) for x in pv["steps"]}["latest"], ("fail", "没查到"))
                self.assertEqual(call("GET", "/api/env-fix")[0], 200)
                self.assertEqual(len(asked), 1)
                st, res = call("POST", "/api/env-fix", {"apply": True, "only": "defaults", "digest_defaults": "0" * 16})
                self.assertEqual(st, 400)
                self.assertEqual(len(asked), 1)
                self.cam._LATEST_SEEN.clear()
                st, res = call("POST", "/api/env-fix", {"apply": True, "only": "defaults", "digest_defaults": "0" * 16})
                self.assertEqual((st, len(asked)), (400, 1))
            self.cam._LATEST_SEEN.clear()
            self.assertEqual(_rb(files["settings"]), before)
            self.assertEqual(call("POST", "/api/env-purge", {"purge": True})[0], 400)  # 没带“彻底清理”四个字：不动
            self.assertTrue(os.path.isdir(os.path.join(self.tmp, ".claude")))
            st, v = call("GET", "/api/env-purge")
            self.assertEqual(st, 200)
            self.assertTrue(v["move"])
            self.assertFalse(v["sizing"])  # 这点东西一下就量完了
            self.assertTrue(all(isinstance(m["size"], str) for m in v["move"]))
            self.assertEqual(sorted(call("GET", "/api/env-purge?sizes=1")[1]), ["backups", "move", "sizing"])
            st, v = call("GET", "/api/claude-version")
            self.assertEqual(st, 200)
            self.assertIn("outdated", v)
        finally:
            srv.shutdown()
            srv.server_close()

    # ---- 全面体检（cam doctor）

    def _stub_claude(self, version="2.1.0"):
        """PATH 里放一个假的 claude，不运行本机真装的那个。"""
        bindir = os.path.join(self.tmp, "stub-bin")
        stub(bindir, "claude", f'echo "{version} (Claude Code)"')
        patcher = mock.patch.dict(os.environ, {"PATH": os.pathsep.join([bindir, "/usr/bin", "/bin"])})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _checkup(self, offline=False):
        self._stub_claude()
        return self.cam.full_checkup(self.cam.Store(), offline)

    @staticmethod
    def _section(res, key):
        return next(s["items"] for s in res["sections"] if s["key"] == key)

    @staticmethod
    def _group(items, label):
        return [i for i in items if (i.get("group") or "").startswith((label + " ", label + "（"))]

    def _fake_proc(self, pid, argv, env=None, cwd=None, age=None, parent=0):
        """在假的 /proc 里放一个进程：命令行、环境变量、工作目录、启动了多久（秒）、父进程（和启动时间一起记在 stat 里）。"""
        root = os.environ["CAM_TEST_PROC_ROOT"]
        d = os.path.join(root, str(pid))
        os.makedirs(d)
        with open(os.path.join(d, "cmdline"), "wb") as f:
            f.write(b"\0".join(a.encode() for a in argv) + b"\0")
        if env is not None:
            with open(os.path.join(d, "environ"), "wb") as f:
                f.write(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")
        if cwd:
            os.symlink(cwd, os.path.join(d, "cwd"))
        if age is not None:
            ticks = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
            write(os.path.join(root, "uptime"), "100000.00 50.00\n")
            fields = ["S", str(parent)] + ["0"] * 17 + [str(int((100000 - age) * ticks)), "0", "0"]
            write(os.path.join(d, "stat"), f"{pid} (claude code) " + " ".join(fields) + "\n")

    def test_checkup_reports_progress(self):
        """“全面体检”的进度：刷新用量、服务检测的那些步骤、查新版本、整理报告，一步一行，做完后每一步都有结论；
        不联网的体检只有整理报告那几步。"""
        cam = self.cam
        self._two_accounts()
        self._stub_claude()
        prog = cam.CheckProgress()
        res = cam.full_checkup(cam.Store(), prog=prog)
        prog.close()
        self.assertEqual([s["key"] for s in res["sections"]][:4], ["accounts", "service", "claude_code", "cam"])
        v = prog.view()
        self.assertTrue(v["done"])
        self.assertEqual([s["key"] for s in v["steps"]],
                         ["usage"] + [k for k, _ in cam.service_steps(False, False)] + ["release", "accounts", "claude_code", "cam"])
        self.assertEqual({s["key"]: s["state"] for s in v["steps"] if s["state"] != "ok"},
                         {"tls": "skip", "domains": "skip", "stun": "fail", "dns_leak": "fail"})
        self.assertEqual(len({s["label"] for s in v["steps"]}), len(v["steps"]))  # 没有两行同名的
        prog = cam.CheckProgress()
        cam.full_checkup(cam.Store(), offline=True, prog=prog)
        prog.close()
        self.assertEqual([(s["key"], s["state"]) for s in prog.view()["steps"]], [("accounts", "ok"), ("claude_code", "ok"), ("cam", "ok")])

    def test_checkup_renews_saved_login_but_never_the_live_one(self):
        a_id, b_id = self._two_accounts(a_expires=self._expired_ms())  # A 不在用，保存的 access token 过期了；B 是当前登录
        self.write_creds("at-B1", "rt-B1", self._expired_ms())  # 当前登录的 access token 也过期了
        MockAnthropic.refresh_map = {"rt-A1": ("at-A2", "rt-A2"), "rt-B1": ("at-B2", "rt-B2")}
        MockAnthropic.tokens = {"at-A2": {"u5": 12.0, "u7": 40.0, "email": "a@x.com", "plan": "max"}}
        acc = self._section(self._checkup(), "accounts")
        a, b = self._group(acc, "A"), self._group(acc, "B")
        self.assertTrue(a and b, acc)
        self.assertEqual(a[0]["level"], "ok")
        self.assertIn("刚用它自己的 refresh token 续了一次", a[0]["text"])
        self.assertIn("用量接口正常：5 小时已用 12%，7 天已用 40%", [i["text"] for i in a])
        self.assertEqual(a[-1]["text"], "账号状态：正常")
        self.assertEqual(self.cam.Store().load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A2")
        # 当前登录从不替它续：只说过期了，用量接口的 401 也只是提示
        self.assertEqual([c for c in MockAnthropic.calls if c[:2] == ("POST", "/v1/oauth/token")], [("POST", "/v1/oauth/token", "rt-A1")])
        self.assertEqual(self.live()[0]["refreshToken"], "rt-B1")
        self.assertIn("（Claude Code，Max，当前登录）", b[0]["group"])
        self.assertIn("当前登录：access token 已过期", b[0]["text"])
        self.assertIn("用量没更新：当前登录的 access token 过期了，等 Claude Code 自己续", [i["text"] for i in b])
        self.assertTrue(all(i["level"] in ("ok", "info") for i in b), b)

    def test_checkup_flags_revoked_saved_login(self):
        a_id, b_id = self._two_accounts(a_expires=self._expired_ms())  # 假接口不认 rt-A1：A 的登录已作废
        MockAnthropic.tokens = {"at-B1": {"u5": 1.0, "u7": 2.0, "email": "b@x.com", "plan": "max"}}
        res = self._checkup()
        acc = self._section(res, "accounts")
        a = self._group(acc, "A")
        bad = [i for i in a if i["level"] == "bad"]
        self.assertEqual(len(bad), 1, a)  # 只报一次，健康状态里不重复
        self.assertIn("登录已失效", bad[0]["text"])
        self.assertTrue(bad[0]["advice"].startswith("cam login A"), bad[0])
        self.assertEqual(a[-1]["text"], "账号状态：异常（见上面几条）")
        self.assertTrue(res["summary"]["first"].startswith("A a@x.com"), res["summary"])
        self.assertTrue(self.cam.checkup_brief(res["summary"]).startswith(f"{res['summary']['bad']} 项要处理：A a@x.com"))
        b = self._group(acc, "B")
        self.assertEqual(b[0]["level"], "ok")
        self.assertIn("当前登录：access token", b[0]["text"])
        self.assertIn("用量接口正常：5 小时已用 1%，7 天已用 2%", [i["text"] for i in b])
        self.assertNotIn(("POST", "/v1/oauth/token", "rt-B1"), MockAnthropic.calls)
        self.assertEqual(self.cam.checkup_brief({"bad": 0, "warn": 0, "first": None}), "一切正常")
        self.assertEqual(self.cam.checkup_brief({"bad": 0, "warn": 3, "first": "x"}), "3 项留意：x")

    def test_checkup_expiry_rate_limit_web_and_api(self):
        a_id, b_id = self._two_accounts()
        MockAnthropic.tokens = {"at-B1": {"u5": 1.0, "u7": 2.0, "email": "b@x.com", "plan": "max"}}  # 不认 A 的 access token
        MockAnthropic.refresh_map = {"rt-A1": ("at-A2", "rt-A2")}  # 替它续一次（A 不是当前登录），换来的还是不认
        today = dt.date.today()
        self.run_cam("set", "A", "--expires", (today + dt.timedelta(days=3)).isoformat())
        self.run_cam("set", "B", "--expires", (today - dt.timedelta(days=2)).isoformat())
        self.run_cam("add-web", "--label", "W", "--session-key", "sk-web-secret")
        self.run_cam("add-web", "--label", "W2")
        self.run_cam("add-api", "--label", "K", "--key", "sk-ant-api-badkey1234567890")
        MockAnthropic.web_keys = {"sk-web-secret": {"email": "w@x.com", "plan": "pro", "u5": 5.0, "u7": 6.0}}
        acc = self._section(self._checkup(), "accounts")
        pick = lambda label: [(i["level"], i["text"]) for i in self._group(acc, label)]
        a, b = pick("A"), pick("B")
        self.assertIn(("warn", "用量接口不认这个登录（HTTP 401）"), a)
        self.assertEqual([c[2] for c in MockAnthropic.calls if c[:2] == ("POST", "/v1/oauth/token")], ["rt-A1"])  # 只续一次，不反复试
        self.assertIn(("warn", f"3 天后到期（{(today + dt.timedelta(days=3)).isoformat()}）"), a)
        self.assertIn(("bad", f"订阅已过期 2 天（{(today - dt.timedelta(days=2)).isoformat()}）"), b)
        self.assertEqual(sum(1 for _, t in b if "订阅已过期" in t), 1)  # 健康状态里不重复
        self.assertIn(("ok", "sessionKey 有效，用量接口正常：5 小时已用 5%，7 天已用 6%"), pick("W"))
        self.assertIn(("info", "没填 sessionKey，不自动读取用量（只记到期日也可以）"), pick("W2"))
        k = self._group(acc, "K")
        self.assertEqual((k[0]["level"], k[0]["advice"]), ("bad", "cam set K --api-key 新的 Key"))
        self.assertIn("API Key 无效", k[0]["text"])
        # 用量接口限流：只是留意，健康状态不重复报
        MockAnthropic.usage_code = 429
        b = [i for i in self._group(self._section(self._checkup(), "accounts"), "B") if "429" in i["text"]]
        self.assertEqual([(i["level"], i["text"]) for i in b], [("warn", "用量接口限流（HTTP 429）")])

    def test_checkup_status_page(self):
        base = os.environ["CAM_API_BASE"]
        items = self.cam.status_summary_items(self.cam.fetch_status_summary())
        self.assertEqual([(i["level"], i["text"]) for i in items], [("ok", "官方状态页：全部正常（127.0.0.1）")])
        MockAnthropic.status_summary = "incident"
        s = self.cam.fetch_status_summary()
        self.assertEqual(s["incidents"], [{"name": "Elevated errors on Claude Code", "status": "identified"}])  # 已解决的不列
        self.assertEqual(s["components"], [{"name": "Claude Code", "status": "partial_outage"}])  # Cowork 和这里无关
        items = self.cam.status_summary_items(s)
        self.assertEqual([(i["level"], i["text"]) for i in items], [
            ("bad", "官方状态页：Claude Code 部分故障；Elevated errors on Claude Code（已找到原因）")])
        self.assertIsNone(self.cam.parse_status_summary({"status": {}}))
        self.assertIsNone(self.cam.parse_status_summary(["x"]))
        # 第一个地址连不上就换下一个；都连不上只是“留意”，不算要处理
        with mock.patch.object(self.cam, "STATUS_SUMMARY_URLS", [base + "/summary-down.json", base + "/summary.json"]):
            self.assertEqual(self.cam.fetch_status_summary()["indicator"], "major")
        with mock.patch.object(self.cam, "STATUS_SUMMARY_URLS", [base + "/summary-down.json"]):
            items = self.cam.status_summary_items(self.cam.fetch_status_summary())
        self.assertEqual(items[0]["level"], "warn")
        self.assertIn("官方状态页连不上", items[0]["text"])
        # 体检里：状态页的完整摘要代替服务检查里那一行；api / web 后面有一行延迟
        MockAnthropic.status_indicator = "major"
        svc = self._section(self._checkup(), "service")
        self.assertEqual([i for i in svc if i.get("kind") == "status"], [])
        self.assertIn("官方状态页：Claude Code 部分故障；Elevated errors on Claude Code（已找到原因）", [i["text"] for i in svc])
        lat = [i for i in svc if i.get("kind") == "latency"]
        self.assertRegex(lat[0]["text"], r"^延迟：127\.0\.0\.1 \d+ ms，127\.0\.0\.1 \d+ ms$")
        self.assertEqual(svc[[i.get("kind") for i in svc].index("latency") - 1]["kind"], "web")

    def test_checkup_lists_sessions_and_which_login_they_use(self):
        self._fake_proc(101, ["claude", "--session-id", "s1", "--channels", "plugin:discord"],
                        {"TMUX": "/tmp/tmux-1000/claude-discord,99,0", "PATH": "/bin"}, "/work/main", 7500)
        self._fake_proc(102, ["/home/u/.local/share/claude/versions/2.1.0", "--resume", "s2"],
                        {"FEISHU_SESSION": "shop", "FEISHU_STATE_DIR": "/h/.claude/channels/feishu-shop",
                         "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-SECRETVALUE"}, "/work/shop", 90)
        self._fake_proc(103, ["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"],
                        {"DISCORD_STATE_DIR": "/h/.claude/channels/discord-ops"}, "/work/ops", 3 * 86400 + 3600)
        self._fake_proc(104, ["claude"], {"TMUX": "/tmp/tmux-1000/claude-dingtalk-hr,5,0", "ANTHROPIC_API_KEY": "sk-ant-api-SECRET2"})
        self._fake_proc(105, ["claude"], {"CLAUDE_CONFIG_DIR": os.path.join(self.tmp, "other-claude")})
        self._fake_proc(106, ["claude"], {"CLAUDE_CONFIG_DIR": os.path.join(self.tmp, ".claude")})  # 就是本机的配置目录
        self._fake_proc(107, ["claude"])  # 别的用户的进程：读不到环境变量
        self._fake_proc(108, ["python3", "x.py"], {"CLAUDE_CODE_OAUTH_TOKEN": "nope"})  # 不是 claude
        sessions = {s["pid"]: s for s in self.cam.claude_sessions()}
        self.assertEqual(sorted(sessions), [101, 102, 103, 104, 105, 106, 107])
        self.assertEqual({p: s["login"] for p, s in sessions.items()},
                         {101: "machine", 102: "own_token", 103: "machine", 104: "api_key", 105: "config_dir",
                          106: "machine", 107: "unknown"})
        self.assertEqual({p: s["bot"] for p, s in sessions.items()},
                         {101: ("discord", "main"), 102: ("feishu", "shop"), 103: ("discord", "ops"),
                          104: ("dingtalk", "hr"), 105: None, 106: None, 107: None})
        items = self.cam.session_items()
        texts = [i["text"] for i in items]
        self.assertEqual(texts[0], "正在运行的 claude 会话：7 个（3 个用本机登录：切换账号后它们还拿着旧账号的 token，要重开）")
        self.assertEqual(texts[1], "pid 101 · Discord 机器人主会话 · /work/main · 已运行 2 小时 5 分 · 本机登录，切号会跟着换")
        self.assertEqual(items[1]["advice"], "想让它一直用同一个号、不跟着切换：在聊天里发 /account（没有别的号先 /account add 接入一个），或在电脑上运行 claude-discord account main set")
        self.assertEqual(texts[2], "pid 102 · 飞书机器人 shop · /work/shop · 已运行 1 分钟 · 用自己的号（CLAUDE_CODE_OAUTH_TOKEN），切号不影响")
        self.assertEqual(items[2]["advice"], "")
        self.assertIn("pid 103 · Discord 机器人 ops · /work/ops · 已运行 3 天 1 小时 · 本机登录", texts[3])
        self.assertIn("钉钉机器人 hr", texts[4])
        self.assertIn("用 API Key", texts[4])
        self.assertIn("用单独的配置目录", texts[5])
        self.assertIn("读不到它的环境变量", texts[7])
        dump = json.dumps(self._checkup(offline=True), ensure_ascii=False)
        self.assertIn("飞书机器人 shop", dump)
        for secret in ("SECRETVALUE", "SECRET2", "nope", "other-claude"):  # 只看有没有，不读出值
            self.assertNotIn(secret, dump)
        # 别的系统：列出 ps 给的东西，说看不出用的哪个登录
        with mock.patch.object(self.cam, "proc_root", lambda: None), \
                mock.patch.object(self.cam, "_ps_etimes", lambda pids: {7: "01:02:03"}):
            self.cam.running_claude_processes = lambda: [(7, "claude --resume x")]
            items = self.cam.session_items()
        self.assertEqual(items[1]["text"], "pid 7 · 已运行 01:02:03 · claude --resume x")
        self.assertIn("看不出来", items[1]["advice"])

    def test_checkup_cam_section(self):
        a_id, b_id = self._two_accounts()
        store = self.cam.Store()
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).isoformat()
        with store.lock():
            d = store.load()
            for a in d["accounts"]:
                a["usage"] = {"fetched_at": old, "error": None}
            store.save(d)
        texts = lambda items: [(i["level"], i["text"]) for i in items]
        items = texts(self.cam.checkup_cam(store, store.load()))
        self.assertIn(("info", f"后台任务：没有程序在做（桌面版、cam serve、{self.cam.MENU_TOOL}都没在运行）"), items)
        self.assertIn(("info", "A：用量上次刷新 2 小时前"), items)  # 没有后台在跑，不算没在刷新
        # cam serve 拿着后台锁，心跳记在数据目录里
        self._fake_proc(110, ["python3", "/x/scripts/cam.py", "serve", "--port", "8787"])
        write(os.path.join(store.root, ".serve-state.json"), json.dumps(
            {"pid": 110, "at": self.cam.now_iso(), "refresh_min": 10, "last_error": "刷新用量：boom"}))
        lease = store.background_lock()
        self.assertTrue(lease.try_acquire())
        try:
            items = texts(self.cam.checkup_cam(store, store.load()))
        finally:
            lease.release()
        self.assertTrue(any(lv == "ok" and t.startswith("后台任务：cam serve 在做（pid 110），上一轮") for lv, t in items), items)
        self.assertIn(("warn", "后台上一轮出错：刷新用量：boom"), items)
        self.assertIn(("warn", "A：用量上次刷新 2 小时前，后台没在刷新它"), items)
        # 菜单栏插件：每分钟跑一轮，看它的状态文件
        write(os.path.join(store.root, ".menubar-state.json"), "{}")
        self.assertTrue(any(t.startswith(f"后台任务：{self.cam.MENU_TOOL}每分钟做一轮") for _, t in texts(self.cam.checkup_cam(store, store.load()))))
        # 有新版本、代码目录有改动、文件对不上
        upd = {"checkout": True, "behind": 2, "ahead": 0, "dirty": [" M README.md"], "checked_at": self.cam.now_iso(), "message": "x"}
        with mock.patch.object(self.cam, "saved_update_check", lambda: upd), \
                mock.patch.object(self.cam, "verify_sums", lambda: (5, ["x.py（内容不一致）"])):
            items = self.cam.checkup_cam(store, store.load())
        got = texts(items)
        self.assertIn(("warn", "有 2 个新改动可以更新（刚刚检查的）"), got)
        self.assertIn(("info", "代码目录里有 1 个文件改过没提交（检查更新时看到的）"), got)
        self.assertIn(("bad", "1 个文件和 SHA256SUMS 对不上：x.py（内容不一致）"), got)
        # 备份：切换一次就有一份
        self.assertEqual(self.run_cam("switch", "A"), 0)
        self.assertTrue(any(t.startswith("备份：1 份，最新") for _, t in texts(self.cam.backup_items(store))))
        if os.name == "nt":
            return
        # 权限：目录 0700，密钥文件 0600；凭据文件 0600
        self.assertEqual(texts(self.cam.permission_items(store))[0][0], "ok")
        os.chmod(store.secrets_dir, 0o755)
        os.chmod(store.secret_path(a_id), 0o644)
        perm = self.cam.permission_items(store)
        self.assertEqual([(i["level"], i["advice"]) for i in perm],
                         [("warn", f"chmod 700 {store.secrets_dir}"), ("warn", f"chmod 600 {store.secret_path(a_id)}")])
        self.assertIn("的权限是 0755", perm[0]["text"])
        os.chmod(self.creds_path, 0o644)
        self._stub_claude()
        local = self.cam.checkup_local_claude(store)
        self.assertIn(("warn", f"chmod 600 {self.creds_path}"), [(i["level"], i["advice"]) for i in local])

    def test_checkup_survives_corrupt_files(self):
        self._two_accounts()
        with open(self.creds_path, "w", encoding="utf-8") as f:
            f.write("{坏了")
        res = self._checkup(offline=True)
        local = [(i["level"], i["text"]) for i in self._section(res, "claude_code")]
        self.assertEqual(sum(1 for lv, t in local if "文件损坏" in t), 1, local)  # 报一次，其它几节照常
        self.assertTrue(self._group(self._section(res, "accounts"), "A"))
        # 一节出错只影响这一节
        with mock.patch.object(self.cam, "verify_sums", mock.Mock(side_effect=RuntimeError("炸了"))):
            res = self._checkup(offline=True)
        self.assertEqual([(i["level"], i["text"]) for i in self._section(res, "cam")], [("bad", "这一节没查完：RuntimeError: 炸了")])
        self.assertTrue(self._section(res, "accounts"))

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "靠文件权限制造读不了的情况，Windows 和 root 下不成立")
    def test_checkup_explains_unreadable_claude_json(self):
        # 2026-10-29 Mac 上 ~/.claude.json 读不了，体检整节只报 "这一节没查完：PermissionError"。要说清哪个文件、属主、怎么修
        self._two_accounts()
        me = getpass.getuser()
        os.chmod(self.cj_path, 0)
        try:
            with self.assertRaises(self.cam.CamError) as cm:
                self.cam.read_json(self.cj_path)
            self.assertEqual(str(cm.exception), f"没有权限读 {self.cj_path}（权限 00，当前用户 {me}）")
            self.assertEqual(cm.exception.advice, f"chmod u+rw {self.cj_path}")
            # 属主是别人（用 sudo 跑过 claude）时给 chown
            with mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_name="root")):
                msg, fix = self.cam.unreadable_message(self.cj_path)
            self.assertEqual(msg, f"没有权限读 {self.cj_path}（属主 root，权限 00；当前用户 {me}）")
            self.assertIn(f"sudo chown {me} {self.cj_path}", fix)
            res = self._checkup(offline=True)
            for key in ("accounts", "service", "claude_code", "cam"):
                self.assertFalse(any("没查完" in i["text"] for i in self._section(res, key)), (key, self._section(res, key)))
            local = self._section(res, "claude_code")
            self.assertEqual([(i["level"], i["advice"]) for i in local if "没有权限读" in i["text"]],
                             [("bad", f"chmod u+rw {self.cj_path}")], local)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = self.cam.main(["current"])
            self.assertEqual(rc, 1, err.getvalue())
            self.assertIn("没有权限读", err.getvalue())
            self.assertIn(f"→ chmod u+rw {self.cj_path}", err.getvalue())
        finally:
            os.chmod(self.cj_path, 0o600)

    @unittest.skipIf(os.name == "nt", "用 sh 脚本模拟机器人命令，Windows 上跳过")
    def test_checkup_runs_chat_bot_doctors(self):
        bindir = os.path.join(self.tmp, ".local", "bin")
        ran = os.path.join(self.tmp, "ran.txt")
        stub(bindir, "claude-discord", f"""echo "discord $*" >> "{ran}"
cat <<'OUT'
工具
  ✓ claude
  ✗ 没有机器人 token
    → 在 Claude Code 里运行 /discord:configure <token>
  ✗ 还没配对 Discord 账号
    → 私信机器人任意一句话
OUT
exit 2""")
        stub(bindir, "claude-feishu", f'echo "feishu $*" >> "{ran}"\necho "  ✓ 全部正常"')
        stub(bindir, "claude-dingtalk", f'echo "dingtalk $*" >> "{ran}"\nexec sleep 5')
        with mock.patch.object(self.cam, "BOT_DOCTOR_TIMEOUT", 1):
            bots = self._section(self._checkup(), "bots")
        self.assertEqual([(i["level"], i["text"], i["advice"]) for i in bots], [
            ("bad", "Discord 机器人：没有机器人 token", "在 Claude Code 里运行 /discord:configure <token>"),
            ("bad", "Discord 机器人：还没配对 Discord 账号", "私信机器人任意一句话"),
            ("ok", "飞书机器人：全部正常（claude-feishu doctor）", ""),
            ("warn", "钉钉机器人：claude-dingtalk doctor 超过 1 秒没跑完", "手动运行 claude-dingtalk doctor 看看卡在哪"),
        ])
        with open(ran) as f:
            self.assertEqual(sorted(f.read().split("\n")[:-1]), ["dingtalk doctor", "discord doctor", "feishu doctor"])
        # 离线不跑（它们要联网）；一个都没装就没有这一节
        os.remove(ran)
        bots = self._section(self._checkup(offline=True), "bots")
        self.assertEqual(bots[0]["text"], "Discord 机器人：离线模式没有运行 claude-discord doctor（它要联网）")
        self.assertFalse(os.path.exists(ran))
        shutil.rmtree(bindir)
        self.assertNotIn("bots", [s["key"] for s in self._checkup(offline=True)["sections"]])

    def test_doctor_json_and_offline(self):
        a_id, b_id = self._two_accounts(a_expires=self._expired_ms())
        MockAnthropic.refresh_map = {"rt-A1": ("at-A2", "rt-A2")}
        MockAnthropic.tokens = {"at-A2": {"u5": 1.0, "u7": 2.0, "email": "a@x.com", "plan": "max"},
                                "at-B1": {"u5": 3.0, "u7": 4.0, "email": "b@x.com", "plan": "max"}}
        self.run_cam("add-api", "--label", "K", "--key", "sk-ant-api-supersecretvalue1234")
        self.run_cam("add-web", "--label", "W", "--session-key", "sk-web-secret")
        self._stub_claude()
        ran = os.path.join(self.tmp, "ran.txt")
        stub(os.path.join(self.tmp, ".local", "bin"), "claude-feishu", f'echo ran >> "{ran}"')

        def doctor(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.run_cam("doctor", *args), 0)
            txt = out.getvalue()
            for secret in ("rt-A1", "rt-A2", "at-A2", "at-B1", "rt-B1", "supersecretvalue", "sk-web-secret"):
                self.assertNotIn(secret, txt)
            return txt

        # 离线：不续登录、不联网、不跑机器人自检
        MockAnthropic.calls = []
        res = json.loads(doctor("--offline", "--json"))
        self.assertTrue(res["offline"])
        self.assertEqual(MockAnthropic.calls, [])
        self.assertFalse(os.path.exists(ran))
        self.assertFalse(os.path.exists(os.path.join(self.cam.Store().root, "background.lock")))  # 看一眼后台锁，不为这个去建它
        a = self._group(self._section(res, "accounts"), "A")
        self.assertIn("离线没测能不能续", a[0]["text"])
        self.assertTrue(self._section(res, "service")[0]["text"].startswith("离线模式"))
        # 评分卡的“本机设置”一行不进体检的“Claude 服务”一节：“本机 Claude Code”一节逐条列着同一批设置
        store = self.cam.Store()
        data = store.load()
        data["region"] = {"loc": "US", "checked_at": self.cam.now_iso(),
                          "env": {"proxy": [], "tunnel": None, "cc_settings": {"n": 2, "relay": 1, "texts": ["甲", "乙"]}}}
        store.save(data)
        self.assertIn("cc_settings", [r["kind"] for r in self.cam.risk_items(store.load())])
        off = json.loads(doctor("--offline", "--json"))
        self.assertNotIn("cc_settings", [i.get("kind") for i in self._section(off, "service")])
        self.assertEqual(self.cam.Store().load_secret(a_id)["claudeAiOauth"]["refreshToken"], "rt-A1")
        # 联网
        res = json.loads(doctor("--json"))
        self.assertEqual(set(res), {"version", "generated_at", "offline", "header", "sections", "summary"})
        self.assertFalse(res["offline"])
        self.assertEqual([s["key"] for s in res["sections"]], ["accounts", "service", "claude_code", "cam", "bots"])
        self.assertEqual([s["title"] for s in res["sections"]], ["账号", "Claude 服务", "本机 Claude Code", "cam 自己", "聊天机器人"])
        for sec in res["sections"]:
            self.assertEqual(set(sec), {"key", "title", "items"})
            for it in sec["items"]:
                self.assertIn(it["level"], ("ok", "warn", "bad", "info"))
                self.assertTrue(isinstance(it["text"], str) and it["text"] and isinstance(it["advice"], str), it)
                self.assertLessEqual(set(it), {"level", "text", "advice", "group", "kind", "score", "grade", "ms", "fix"})  # fix：cam env fix 能一键改
        s = res["summary"]
        self.assertEqual(set(s), {"bad", "warn", "fixable", "text", "first"})  # fixable：本机 Claude Code 里 cam env fix 能一键改的
        items = [i for sec in res["sections"] for i in sec["items"] if i.get("kind") != "summary"]
        self.assertEqual((s["bad"], s["warn"]), (sum(i["level"] == "bad" for i in items), sum(i["level"] == "warn" for i in items)))
        self.assertEqual(s["text"], f"{s['bad']} 项要处理，{s['warn']} 项留意")
        if os.name != "nt":  # 机器人命令是 sh 脚本模拟的，Windows 上跑不了
            self.assertTrue(os.path.exists(ran))
        # 文字版：标记顶格（install.sh 按 ^(✗|!) 挑出要留意的行），第一行是版本，最后一行是总结
        lines = doctor().splitlines()
        self.assertTrue(lines[0].startswith("cam "))
        self.assertTrue(lines[-1].startswith("总结："))
        self.assertIn("1. 账号", lines)
        self.assertTrue(any(l.startswith("[A a@x.com（Claude Code") for l in lines))
        self.assertTrue(any(l[:2] in ("✓ ", "! ", "✗ ", "· ") for l in lines))
        self.assertTrue(all(l.startswith("    → ") for l in lines if l.lstrip().startswith("→")), lines)

    def test_checkup_http_api_and_menu(self):
        self._two_accounts()
        MockAnthropic.tokens = {"at-B1": {"u5": 1.0, "u7": 2.0, "email": "b@x.com", "plan": "max"}}
        self._stub_claude()
        store = self.cam.Store()
        token = self.cam.server_token(store)
        srv = self.cam.ThreadingServer(("127.0.0.1", 0), self.cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(path, tok=token):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}", headers={"Authorization": f"Bearer {tok}"})
            try:
                with opener.open(req, timeout=60) as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, e.read().decode()

        try:
            self.assertEqual(call("/api/checkup?probe=1", tok="wrong")[0], 401)
            self.assertEqual(call("/api/checkup", tok="")[0], 401)
            self.assertEqual(call("/api/checkup?probe=1"), (200, '{"ok": true}'))  # 面板据此显示“全面体检”按钮
            st, txt = call("/api/checkup?offline=1")
            self.assertEqual(st, 200)
            self.assertTrue(json.loads(txt)["offline"])
            st, txt = call("/api/checkup")
            self.assertEqual(st, 200, txt)
            res = json.loads(txt)
            self.assertFalse(res["offline"])
            self.assertEqual(res["sections"][0]["key"], "accounts")
            for secret in ("rt-A1", "at-B1", "rt-B1"):
                self.assertNotIn(secret, txt)
        finally:
            srv.shutdown()
            srv.server_close()
        # 菜单栏：“全面体检”在后台跑 cam doctor --json 并通知；另一项在终端里看完整结果
        cam_menu = self._menu_plugin()
        told = []
        cam_menu.notify = lambda title, body: told.append((title, body))
        lines = []
        cam_menu.render(store, {}, out=lines.append)
        item = next(l for l in lines if l.startswith("全面体检 |"))
        self.assertIn(f'param1="{menu_arg(cam_menu.MENU_PY)}" param2="checkup"', item)
        self.assertIn("terminal=false", item)
        term = next(l for l in lines if l.startswith("--在终端看完整体检结果 |"))
        self.assertIn(f'param1="{menu_arg(cam_menu.CAM_PY)}" param2="doctor" terminal=true', term)
        self.assertEqual(cam_menu.checkup_from_menu(), 0)
        self.assertEqual(told[-1][0], "全面体检")
        self.assertRegex(told[-1][1], r"^(一切正常|\d+ 项要处理：.+|\d+ 项留意：.+)$")
        with mock.patch.object(cam_menu, "CAM_PY", os.path.join(self.tmp, "nope.py")):
            self.assertEqual(cam_menu.checkup_from_menu(), 1)
        self.assertEqual(told[-1][0], "全面体检没有完成")
        # “检查更新”在顶层；菜单栏（rich）最下面有“重启菜单栏小工具”，托盘（rich=False）没有，它自己加“重启托盘小工具”
        tray_lines = []
        cam_menu.render(store, {}, out=tray_lines.append, rich=False)
        for ls in (lines, tray_lines):
            self.assertTrue(any(l.startswith("检查更新 |") for l in ls), ls[-12:])
            self.assertFalse(any(l.startswith("--检查更新") for l in ls))
        self.assertFalse(any("重启菜单栏小工具" in l for l in tray_lines))
        bar = []
        cam_menu.render(store, {}, out=bar.append, rich=True)
        self.assertEqual(bar[-2], "---")
        self.assertTrue(bar[-1].startswith("重启菜单栏小工具 |"), bar[-3:])
        self.assertIn(f'param1="{menu_arg(cam_menu.MENU_PY)}" param2="restart"', bar[-1])
        self.assertNotIn("refresh=true", bar[-1])
        self.assertIn('tooltip="退出 SwiftBar 再重新打开', bar[-1])
        started = []
        with mock.patch.object(cam_menu.cam, "IS_MAC", True), \
                mock.patch.object(cam_menu.subprocess, "Popen", lambda *a, **k: started.append((a, k))):
            self.assertEqual(cam_menu.restart_from_menu(), 0)  # 退出 SwiftBar 再打开，放在新会话里跑，SwiftBar 退出时不带走它
        (cmd,), kw = started[0]
        self.assertEqual(cmd[:2], ["/bin/sh", "-c"])
        self.assertIn("killall SwiftBar", cmd[2])
        self.assertTrue(cmd[2].endswith("open -a SwiftBar"), cmd[2])
        self.assertTrue(kw["start_new_session"])
        if os.name != "nt":
            self.assertEqual(subprocess.run(["sh", "-n", "-c", cmd[2]]).returncode, 0)  # 语法对
        with mock.patch.object(cam_menu.cam, "IS_MAC", False):
            self.assertEqual(cam_menu.restart_from_menu(), 1)
        self.assertEqual(told[-1][0], "没有重启")

    def test_http_api(self):
        self.login("at-A1", "rt-A1", "uuid-A", "a@x.com")
        self.run_cam("import", "--label", "A")
        self.login("at-B1", "rt-B1", "uuid-B", "b@x.com")
        self.run_cam("import", "--label", "B")
        self.run_cam("add-api", "--label", "API", "--key", "sk-ant-api-supersecretvalue1234")
        store = self.cam.Store()
        token = self.cam.server_token(store)
        srv = self.cam.ThreadingServer(("127.0.0.1", 0), self.cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method, path, body=None, tok=token):
            req = urllib.request.Request(base + path, method=method,
                                         data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
            try:
                with opener.open(req) as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()

        try:
            st, html = call("GET", "/", tok="")
            self.assertEqual(st, 200)
            self.assertIn("<html", html.lower())
            self.assertEqual(call("GET", "/api/state", tok="wrong")[0], 401)
            st, txt = call("GET", "/api/state")
            self.assertEqual(st, 200)
            for secret in ("rt-A1", "at-B1", "supersecretvalue"):
                self.assertNotIn(secret, txt)
            state = json.loads(txt)
            a_id = state["accounts"][0]["id"]
            st, txt = call("POST", f"/api/accounts/{a_id}/switch")
            self.assertEqual(st, 200, txt)
            self.assertEqual(self.live()[0]["accessToken"], "at-A1")
            st, txt = call("PATCH", f"/api/accounts/{a_id}", {"expires_at": "2099-12-31", "note": "工作用"})
            self.assertEqual(st, 200, txt)
            acc = json.loads(txt)["accounts"][0]
            self.assertEqual(acc["manual"]["note"], "工作用")
            self.assertGreater(acc["days_left"], 1000)
            self.assertEqual(call("PATCH", f"/api/accounts/{a_id}", {"expires_at": "nope"})[0], 400)
            self.assertEqual(call("GET", "/api/local-usage?days=3")[0], 200)
            st, txt = call("GET", "/api/local-usage?range=30")
            self.assertEqual((st, json.loads(txt)["unit"], len(json.loads(txt)["buckets"])), (200, "day", 30))
            st, txt = call("GET", "/api/usage-samples")
            self.assertEqual((st, json.loads(txt)["accounts"]), (200, {}))  # 还没有 7 天额度：没有节奏
            self.assertEqual(call("DELETE", f"/api/accounts/{a_id}")[0], 400)  # 当前账号
            st, txt = call("PUT", "/api/rules", {"rules": [{"type": "time", "days": [1, 2], "start": "9:00",
                                                             "end": "18:30", "account": a_id}], "alert_threshold": 80})
            self.assertEqual(st, 200, txt)
            rv = json.loads(call("GET", "/api/rules")[1])
            self.assertEqual(rv["alert_threshold"], 80)
            self.assertEqual(rv["rules"][0]["start"], "09:00")
            self.assertEqual(call("PUT", "/api/rules", {"rules": [{"type": "dir", "path": "", "account": a_id}]})[0], 400)
        finally:
            srv.shutdown()


    def test_desktop_profile_switch(self):
        os.environ["CAM_DESKTOP_DRY_RUN"] = "1"
        data_dir = os.path.join(self.tmp, "claude-desktop")
        os.makedirs(data_dir)
        with open(os.path.join(data_dir, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"lastKnownAccountUuid": "abc"}, f)
        os.environ["CAM_CLAUDE_DESKTOP_DATA"] = data_dir
        try:
            store = self.cam.Store()
            cur = self.cam.add_account(store, "claude_desktop", "当前", use_current=True)
            self.assertEqual(cur["desktop_profile"], "default")
            msg = self.cam.open_desktop_account(store, cur)
            self.assertNotIn("点一次邮箱", msg)
            with self.assertRaises(self.cam.CamError):
                self.cam.add_account(store, "claude_desktop", "重复", use_current=True)
            other = self.cam.add_account(store, "claude_desktop", "第二个")
            self.assertNotEqual(other["desktop_profile"], "default")
            self.assertTrue(os.path.isdir(os.path.join(store.root, "desktop-profiles", other["id"])))
            msg = self.cam.open_desktop_account(store, other)
            self.assertIn("点一次邮箱", msg)
            self.assertIn("不会覆盖", msg)
            backups = [n for n in os.listdir(store.backups_dir) if "before-desktop" in n]
            self.assertTrue(backups)
            with open(os.path.join(store.backups_dir, backups[-1], "config.json"), encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["lastKnownAccountUuid"], "abc")
            # 原来的登录文件还在，备份不是把内容搬走
            self.assertTrue(os.path.isfile(os.path.join(data_dir, "config.json")))
            data = store.load()
            self.assertEqual(data["active"]["claude_desktop"], other["id"])
            view = self.cam.public_state(store, data)
            marked = next(a for a in view["accounts"] if a["id"] == other["id"])
            self.assertTrue(marked["is_active"])
            current = next(a for a in view["accounts"] if a["id"] == cur["id"])
            self.assertFalse(current["is_active"])
        finally:
            os.environ.pop("CAM_DESKTOP_DRY_RUN", None)
            os.environ.pop("CAM_CLAUDE_DESKTOP_DATA", None)


    def test_desktop_status_running_account_and_local_login(self):
        """桌面版的状态：版本、开着的是哪个号、各号本机记录里有没有登录（只读名字和到期时间，不读 Cookie 的值，也不写 Cookie 库）。"""
        import sqlite3
        data_dir = os.path.join(self.tmp, "Claude Default")
        os.makedirs(data_dir)
        app = os.path.join(self.tmp, "AnthropicClaude", "app-1.2.3", "claude.exe")
        os.makedirs(os.path.dirname(app))
        open(app, "w").close()

        def cookies(d, rows):
            os.makedirs(os.path.join(d, "Network"), exist_ok=True)
            con = sqlite3.connect(os.path.join(d, "Network", "Cookies"))
            con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, expires_utc INTEGER)")
            con.executemany("INSERT INTO cookies VALUES (?, ?, '', x'00', ?)",
                            [(h, n, (e + 11644473600) * 10 ** 6 if e else 0) for h, n, e in rows])
            con.commit()
            con.close()
        now = int(time.time())
        with mock.patch.dict(os.environ, {"CAM_CLAUDE_DESKTOP_DATA": data_dir, "CAM_CLAUDE_DESKTOP": app}):
            store = self.cam.Store()
            cur = self.cam.add_account(store, "claude_desktop", "当前", use_current=True)
            other = self.cam.add_account(store, "claude_desktop", "第二个")
            third = self.cam.add_account(store, "claude_desktop", "第三个")
            cookies(data_dir, [(".claude.ai", "sessionKey", now + 10 * 86400), (".claude.ai", "other", now + 99 * 86400)])
            cookies(self.cam.desktop_profile_dir(store, other), [("claude.ai", "sessionKey", now - 86400)])
            running = os.path.normcase(os.path.realpath(data_dir))
            with mock.patch.object(self.cam, "_desktop_scan", return_value=[(42, app, running)]):
                st = self.cam.public_state(store, store.load())
                self.assertEqual(st["desktop_app"], {"installed": True, "version": "1.2.3", "running": True,
                                                     "account": cur["id"], "known": True})
                desk = {a["id"]: a["desktop"] for a in st["accounts"]}
                self.assertEqual((desk[cur["id"]]["running"], desk[cur["id"]]["login"]), (True, "yes"))
                self.assertTrue(desk[cur["id"]]["login_expires"])
                self.assertEqual((desk[other["id"]]["running"], desk[other["id"]]["login"]), (False, "expired"))
                self.assertEqual(desk[third["id"]]["login"], "never")  # 目录有了，还没登录过
                # 体检：这几行
                by = {a["id"]: a for a in st["accounts"]}
                self.assertEqual([(i["level"], i["text"]) for i in self.cam.desktop_login_items(by[cur["id"]], "当前")][0],
                                 ("ok", "Claude 桌面版现在开着的就是这个号"))
                lines = self.cam.desktop_login_items(by[other["id"]], "第二个")
                self.assertEqual(lines[0]["level"], "warn")
                self.assertIn("已过期", lines[0]["text"])
                self.assertIn("cam open 第二个", lines[0]["advice"])
                self.assertIn("第一次打开", self.cam.desktop_login_items(by[third["id"]], "第三个")[0]["text"])
                local = [i["text"] for i in self.cam.desktop_app_items(store, store.load())]
                self.assertIn(f"Claude 桌面版：{app}（版本 1.2.3）", local)
                self.assertIn("Claude 桌面版正开着，用的是“当前”", local)
                # 菜单栏：开着的、登录过期的都标出来
                cam_menu = self._menu_plugin()
                out = []
                cam_menu.render(store, {}, out=out.append, rich=False)
                text = "\n".join(out)
                self.assertIn("当前 · 开着", text)
                self.assertIn("第二个 · 登录过期", text)
                self.assertIn("第三个 · 还没登录", text)
            # 只读：Cookie 库没被改、旁边没多出日志文件
            self.assertEqual(sorted(os.listdir(os.path.join(data_dir, "Network"))), ["Cookies"])
            # 没开、查不出来
            with mock.patch.object(self.cam, "_desktop_scan", return_value=[]):
                app_st, per = self.cam.desktop_view(store, store.load(), max_age=0)
                self.assertEqual((app_st["running"], app_st["account"]), (False, None))
                self.assertFalse(any(d["running"] for d in per.values()))
                self.assertIn("Claude 桌面版：没开", [i["text"] for i in self.cam.desktop_app_items(store, store.load())])
            with mock.patch.object(self.cam, "_desktop_scan", side_effect=self.cam.CamError("ps 不让读")):
                self.assertIsNone(self.cam.desktop_view(store, store.load(), max_age=0)[0]["running"])
            # 用的不是这里登记的目录
            with mock.patch.object(self.cam, "_desktop_scan", return_value=[(7, app, "/somewhere/else")]):
                app_st, _ = self.cam.desktop_view(store, store.load(), max_age=0)
                self.assertEqual((app_st["running"], app_st["account"], app_st["known"]), (True, None, True))

    def test_desktop_refresh_skips_api_and_hides_old_errors(self):
        store = self.cam.Store()
        acc = self.cam.add_account(store, "claude_desktop", "桌面")
        data = store.load()
        data["accounts"][0]["usage"] = {"error": "没有填写 API Key", "key_valid": False}
        store.save(data)
        view = self.cam.public_state(store, data)["accounts"][0]
        self.assertIsNone(view["usage"])
        self.assertEqual(view["health"]["level"], "ok")
        with mock.patch.object(self.cam, "snapshot_live"), mock.patch.object(self.cam, "fetch_api_usage") as fetch:
            data = self.cam.refresh_usage(store, acc["id"])
        fetch.assert_not_called()
        self.assertEqual(data["accounts"][0]["usage"]["cache_status"], "missing")
        self.assertIsNone(data["accounts"][0]["usage"]["error"])

    def test_desktop_main_process_matching_and_profile_parsing(self):
        with mock.patch.dict(os.environ, {"CAM_CLAUDE_DESKTOP": "/custom/desktop-app"}):
            with mock.patch.object(self.cam, "IS_MAC", False), mock.patch.object(self.cam, "IS_WIN", False):
                for cmd in ("/usr/bin/claude-desktop", "/opt/Claude/claude --user-data-dir=/tmp/a",
                            "/custom/desktop-app --user-data-dir=/tmp/a"):
                    self.assertTrue(self.cam._is_desktop_cmd(cmd), cmd)
                for cmd in ("/usr/local/bin/claude", "node /tmp/@anthropic-ai/claude-code/cli.js",
                            "/opt/Claude/claude --type=renderer", "sh -c /usr/bin/claude-desktop"):
                    self.assertFalse(self.cam._is_desktop_cmd(cmd), cmd)
            with mock.patch.object(self.cam, "IS_MAC", True), mock.patch.object(self.cam, "IS_WIN", False):
                self.assertTrue(self.cam._is_desktop_cmd("/Applications/Claude.app/Contents/MacOS/Claude"))
                self.assertFalse(self.cam._is_desktop_cmd("/Applications/Claude.app/Contents/Frameworks/Claude Helper"))
            with mock.patch.object(self.cam, "IS_MAC", False), mock.patch.object(self.cam, "IS_WIN", True):
                self.assertTrue(self.cam._is_desktop_cmd(r'C:\Users\me\AppData\Local\AnthropicClaude\app-1.2\claude.exe'))
                self.assertTrue(self.cam._is_desktop_cmd(r'"C:\Program Files\WindowsApps\AnthropicPBC.Claude_1.2\Claude.exe"'))
                self.assertFalse(self.cam._is_desktop_cmd(r'C:\Users\me\.local\bin\claude.exe'))
        given = os.path.realpath(os.path.join(self.tmp, "with spaces"))
        expected = os.path.normcase(given)  # Windows 上统一成小写比较
        for flag in (f'--user-data-dir="{given}"', f'--user-data-dir "{given}" --other-flag',
                     f'--user-data-dir={given}'):
            self.assertEqual(self.cam._desktop_profile_from_command("Claude " + flag), expected)
        self.assertIsNone(self.cam._desktop_profile_from_command("Claude"))

    @unittest.skipIf(os.name == "nt", "模拟的是 ps 和 lsof 的输出，Windows 上走的是 PowerShell")
    def test_desktop_process_query_failures_and_macos_file_evidence(self):
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="permission denied")
        with mock.patch.object(self.cam.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(self.cam.CamError, "无法检测"):
                self.cam._desktop_processes()
        with mock.patch.object(self.cam.subprocess, "run", side_effect=OSError("no ps")):
            with self.assertRaisesRegex(self.cam.CamError, "无法检测"):
                self.cam._desktop_processes()
        root = os.path.realpath(os.path.join(self.tmp, "profile"))
        ps = subprocess.CompletedProcess([], 0, stdout=" 101 /Applications/Claude.app/Contents/MacOS/Claude\n")
        files = subprocess.CompletedProcess([], 0, stdout=f"p101\nn{root}/Network/Cookies\nn{root}/config.json\n")
        with mock.patch.object(self.cam, "IS_MAC", True), mock.patch.object(self.cam, "IS_WIN", False), \
                mock.patch.object(self.cam.subprocess, "run", side_effect=[ps, files]):
            self.assertEqual(self.cam._desktop_processes(), [(101, root)])

    def test_desktop_same_account_restarts_and_backs_up_after_quit(self):
        store = self.cam.Store()
        acc = self.cam.add_account(store, "claude_desktop", "A")
        directory = self.cam.desktop_profile_dir(store, acc)
        data = store.load()
        data["active"]["claude_desktop"] = acc["id"]
        store.save(data)
        events = []
        def quit_app():
            events.append("quit")
            with open(os.path.join(directory, "config.json"), "w") as f:
                json.dump({"oauth:tokenCacheV2": "after-quit"}, f)
        real_backup = self.cam._backup_desktop_login
        def backup(s, path):
            events.append("backup")
            return real_backup(s, path)
        with mock.patch.object(self.cam, "_desktop_processes", return_value=[(101, directory)]), \
                mock.patch.object(self.cam, "_find_claude_desktop", return_value="/fake/Claude"), \
                mock.patch.object(self.cam, "_quit_claude_desktop", side_effect=quit_app), \
                mock.patch.object(self.cam, "_backup_desktop_login", side_effect=backup), \
                mock.patch.object(self.cam, "_launch_claude_desktop", side_effect=lambda *a: events.append("launch")):
            self.cam.open_desktop_account(store, acc)
        self.assertEqual(events, ["quit", "backup", "launch"])
        backups = os.listdir(store.backups_dir)
        with open(os.path.join(store.backups_dir, backups[0], "config.json")) as f:
            self.assertEqual(json.load(f)["oauth:tokenCacheV2"], "after-quit")

    def test_desktop_unknown_profile_blocks_switch_before_exit(self):
        store = self.cam.Store()
        acc = self.cam.add_account(store, "claude_desktop", "A")
        with mock.patch.object(self.cam, "_desktop_processes", return_value=[(101, None)]), \
                mock.patch.object(self.cam, "_quit_claude_desktop") as quit_app:
            with self.assertRaisesRegex(self.cam.CamError, "无法确认"):
                self.cam.open_desktop_account(store, acc)
        quit_app.assert_not_called()
        self.assertIsNone(store.load()["active"].get("claude_desktop"))

    def test_desktop_operation_lock_blocks_switch_and_removal(self):
        store = self.cam.Store()
        acc = self.cam.add_account(store, "claude_desktop", "A")
        lock = self.cam.FileLock(os.path.join(store.root, "desktop-switch.lock"))
        self.assertTrue(lock.try_acquire())
        try:
            with self.assertRaisesRegex(self.cam.CamError, "正在切换或移除"):
                self.cam.open_desktop_account(store, acc)
            with self.assertRaisesRegex(self.cam.CamError, "正在切换或移除"):
                self.cam.remove_account(store, acc["id"])
        finally:
            lock.release()

    def test_desktop_failed_launch_recovers_actual_profile_and_reports_failure(self):
        store = self.cam.Store()
        acc = self.cam.add_account(store, "claude_desktop", "A")
        previous = os.path.join(self.tmp, "actually-running")
        with mock.patch.object(self.cam, "_desktop_processes", return_value=[(101, previous)]), \
                mock.patch.object(self.cam, "_find_claude_desktop", return_value="/fake/Claude"), \
                mock.patch.object(self.cam, "_quit_claude_desktop") as quit_app, \
                mock.patch.object(self.cam, "_launch_claude_desktop", side_effect=[self.cam.CamError("target failed"), None]) as launch:
            with self.assertRaisesRegex(self.cam.CamError, "已重新打开原来的登录目录"):
                self.cam.open_desktop_account(store, acc)
        self.assertEqual(quit_app.call_count, 2)
        self.assertEqual(launch.call_args_list[-1].args, ("/fake/Claude", previous))
        self.assertIsNone(store.load()["active"].get("claude_desktop"))
        with mock.patch.object(self.cam, "_desktop_processes", return_value=[]), \
                mock.patch.object(self.cam, "_find_claude_desktop", return_value="/fake/Claude"), \
                mock.patch.object(self.cam, "_quit_claude_desktop"), \
                mock.patch.object(self.cam, "_launch_claude_desktop", side_effect=self.cam.CamError("failed")) as launch:
            with self.assertRaisesRegex(self.cam.CamError, "也没能重新打开"):
                self.cam.open_desktop_account(store, acc)
        self.assertEqual(launch.call_args_list[-1].args[1], self.cam.default_desktop_user_data())

    def test_desktop_backup_and_state_failures_also_restore_previous_profile(self):
        store = self.cam.Store()
        previous = self.cam.add_account(store, "claude_desktop", "old")
        target = self.cam.add_account(store, "claude_desktop", "new")
        previous_dir = self.cam.desktop_profile_dir(store, previous)
        for failure in ("_backup_desktop_login", "_remember_desktop"):
            with mock.patch.object(self.cam, "_desktop_processes", return_value=[(101, previous_dir)]), \
                    mock.patch.object(self.cam, "_find_claude_desktop", return_value="/fake/Claude"), \
                    mock.patch.object(self.cam, "_quit_claude_desktop") as quit_app, \
                    mock.patch.object(self.cam, "_launch_claude_desktop") as launch, \
                    mock.patch.object(self.cam, failure, side_effect=OSError("disk error")):
                with self.assertRaisesRegex(self.cam.CamError, "已重新打开原来的登录目录"):
                    self.cam.open_desktop_account(store, target)
            self.assertEqual(quit_app.call_count, 2)
            self.assertEqual(launch.call_args_list[-1].args, ("/fake/Claude", previous_dir))
            self.assertEqual(store.load()["active"]["claude_desktop"], previous["id"])

    def test_desktop_launcher_checks_exit_and_real_profile(self):
        directory = os.path.realpath(os.path.join(self.tmp, "profile"))
        launcher = mock.Mock()
        launcher.wait.return_value = 1
        with mock.patch.object(self.cam, "IS_MAC", True), mock.patch.object(self.cam.subprocess, "Popen", return_value=launcher) as popen:
            with self.assertRaisesRegex(self.cam.CamError, "macOS 没能启动"):
                self.cam._launch_claude_desktop("/fake/Claude.app", directory)
            self.assertEqual(popen.call_args.args[0][:2], ["open", "-n"])
        launcher.wait.return_value = 0
        launcher.poll.return_value = 0
        with mock.patch.object(self.cam, "IS_MAC", True), \
                mock.patch.object(self.cam.subprocess, "Popen", return_value=launcher), \
                mock.patch.object(self.cam, "_desktop_processes", return_value=[(101, None)]), \
                mock.patch.object(self.cam.time, "monotonic", side_effect=[0, 11]):
            with self.assertRaisesRegex(self.cam.CamError, "未能确认"):
                self.cam._launch_claude_desktop("/fake/Claude.app", directory)
        with mock.patch.object(self.cam, "IS_MAC", False), mock.patch.object(self.cam, "IS_WIN", False), \
                mock.patch.object(self.cam.subprocess, "Popen", return_value=launcher):
            with self.assertRaisesRegex(self.cam.CamError, "启动后退出"):
                self.cam._launch_claude_desktop("/fake/Claude", directory)
        launcher.poll.return_value = None
        with mock.patch.object(self.cam, "IS_MAC", False), mock.patch.object(self.cam, "IS_WIN", False), \
                mock.patch.object(self.cam.subprocess, "Popen", return_value=launcher), \
                mock.patch.object(self.cam, "_desktop_processes", return_value=[(101, os.path.normcase(directory))]):
            self.cam._launch_claude_desktop("/fake/Claude", directory)

    def test_desktop_removal_preserves_active_and_running_profiles(self):
        store = self.cam.Store()
        acc = self.cam.add_account(store, "claude_desktop", "A")
        directory = os.path.realpath(self.cam.desktop_profile_dir(store, acc))
        if os.name != "nt":
            self.assertEqual(os.stat(directory).st_mode & 0o777, 0o700)
        data = store.load()
        data["active"]["claude_desktop"] = acc["id"]
        store.save(data)
        with self.assertRaisesRegex(self.cam.CamError, "当前使用"):
            self.cam.remove_account(store, acc["id"])
        data["active"].pop("claude_desktop")
        store.save(data)
        for profile in (os.path.normcase(directory), None):  # _desktop_processes 返回的路径是 normcase 过的
            with mock.patch.object(self.cam, "_desktop_processes", return_value=[(101, profile)]):
                with self.assertRaisesRegex(self.cam.CamError, "可能仍在使用"):
                    self.cam.remove_account(store, acc["id"])
            self.assertTrue(os.path.isdir(directory))
            self.assertTrue(self.cam.find_account(store.load(), acc["id"]))
        with mock.patch.object(self.cam, "_desktop_processes", return_value=[(101, os.path.join(self.tmp, "other"))]):
            _, backup, _ = self.cam.remove_account(store, acc["id"])
        self.assertFalse(os.path.exists(directory))
        self.assertTrue(os.path.isdir(os.path.join(backup, "desktop-profile")))

    def test_desktop_network_cookie_login_and_backup(self):
        store = self.cam.Store()
        directory = os.path.join(self.tmp, "desktop-data")
        os.makedirs(os.path.join(directory, "Network"))
        for name in ("Cookies", "Cookies-wal", "Cookies-shm"):
            with open(os.path.join(directory, "Network", name), "w") as f:
                f.write("login cache")
        self.assertTrue(self.cam._desktop_has_login(directory))
        self.cam._backup_desktop_login(store, directory)
        backup = os.path.join(store.backups_dir, os.listdir(store.backups_dir)[0], "Network")
        self.assertEqual(sorted(os.listdir(backup)), ["Cookies", "Cookies-shm", "Cookies-wal"])

    def _desktop_quota_setup(self):
        store = self.cam.Store()
        acc = self.cam.add_account(store, "claude_desktop", "quota")
        directory = self.cam.desktop_profile_dir(store, acc)
        fixture = shared("desktop_usage.json")
        return store, acc, directory, fixture

    def _desktop_cache_entry(self, directory, fixture, body=None, org=None, name="sample_0", age=0, raw=None, url=None):
        key = ("1/0/" + (url or f"https://claude.ai/api/organizations/{org or fixture['org_uuid']}/usage")).encode()
        header = bytes.fromhex("305c72a71b6dfbfc") + (5).to_bytes(4, "little") + len(key).to_bytes(4, "little") + bytes(8)
        payload = raw if raw is not None else json.dumps(body or fixture["body"]).encode() + bytes([171]) * 32
        path = os.path.join(directory, "Cache", "Cache_Data", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(header + key + payload)
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def _desktop_history(self, directory, samples, version=2):
        with open(os.path.join(directory, "plan-usage-history.json"), "w") as f:
            json.dump({"version": version, "samples": samples}, f)

    @staticmethod
    def _has_zstd():
        """这个 Python 解不解得开 zstd：3.14+ 自带，更早的要装可选依赖（scripts/requirements-desktop.txt）。没有时压缩缓存那几步跳过。"""
        import importlib.util
        try:
            return bool(importlib.util.find_spec("compression.zstd") or importlib.util.find_spec("zstandard"))
        except (ImportError, ValueError):
            return bool(importlib.util.find_spec("zstandard"))

    def test_desktop_quota_reads_plain_and_zstd_cache_with_eof(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        path = os.path.join(directory, "Cache", "Cache_Data", "sample_0")
        os.makedirs(os.path.dirname(path))
        for field in ("plain_entry_base64", "zstd_entry_base64") if self._has_zstd() else ("plain_entry_base64",):
            with open(path, "wb") as f:
                f.write(base64.b64decode(fixture[field]))
            result = self.cam.fetch_desktop_usage(store, acc)
            self.assertEqual(result["source"], "desktop_cache")
            self.assertEqual(result["cache_status"], "ok")
            self.assertEqual(result["five_hour"], fixture["body"]["five_hour"])
            self.assertEqual(result["seven_day_sonnet"], fixture["body"]["seven_day_sonnet"])
            self.assertEqual(result["cache_org_uuid"], fixture["org_uuid"])

    def test_desktop_quota_refresh_preserves_sample_time_and_account_binding(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        path = self._desktop_cache_entry(directory, fixture, age=120)
        with open(os.path.join(directory, "config.json"), "w") as f:
            json.dump({"lastKnownAccountUuid": "owner-A"}, f)
        self._desktop_history(directory, [{"t": (time.time() - 300) * 1000, "org": fixture["org_uuid"], "u": {"fh": 90}}])
        with mock.patch.object(self.cam, "snapshot_live"), mock.patch.object(self.cam, "web_get") as web:
            data = self.cam.refresh_usage(store, acc["id"])
        web.assert_not_called()
        saved = data["accounts"][0]
        self.assertEqual(saved["desktop_account_uuid"], "owner-A")
        self.assertEqual(saved["usage"]["five_hour"]["utilization"], 37.5)
        self.assertAlmostEqual(self.cam.parse_iso(saved["usage"]["fetched_at"]).timestamp(), os.path.getmtime(path), places=3)
        self.assertGreater(self.cam.parse_iso(saved["usage"]["checked_at"]), self.cam.parse_iso(saved["usage"]["fetched_at"]))
        self.assertEqual(self.cam.public_state(store, data)["accounts"][0]["usage"]["source"], "desktop_cache")

    def test_desktop_quota_organization_ambiguity_and_explicit_hint(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        self._desktop_cache_entry(directory, fixture, name="first_0")
        self._desktop_cache_entry(directory, fixture, org=fixture["other_org_uuid"], name="second_0")
        self._desktop_history(directory, [{"t": time.time() * 1000, "org": fixture["org_uuid"], "u": {"fh": 90}}])
        # 这些 config 字段并非客户端实际的组织来源，不能用来解除歧义。
        with open(os.path.join(directory, "config.json"), "w") as f:
            json.dump({"lastKnownOrgUuid": fixture["org_uuid"], "deploymentOrganizationUuid": fixture["org_uuid"]}, f)
        result = self.cam.fetch_desktop_usage(store, acc)
        self.assertEqual(result["cache_status"], "ambiguous")
        self.assertIsNone(result["five_hour"])
        acc["org_uuid"] = fixture["org_uuid"]
        self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_org_uuid"], fixture["org_uuid"])

    def test_desktop_quota_rejects_expired_invalid_and_future_cache(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        body = {"five_hour": {"utilization": 10, "resets_at": "2000-01-01T00:00:00Z"},
                "seven_day": {"utilization": float("nan"), "resets_at": "2099-01-01T00:00:00Z"},
                "seven_day_opus": {"utilization": True, "resets_at": "2099-01-01T00:00:00Z"},
                "seven_day_sonnet": {"utilization": 101, "resets_at": "2099-01-01T00:00:00Z"}}
        self._desktop_cache_entry(directory, fixture, body=body)
        result = self.cam.fetch_desktop_usage(store, acc)
        self.assertEqual(result["cache_status"], "expired")
        self.assertTrue(all(result[k] is None for k in self.cam._DESKTOP_WINDOWS))
        self._desktop_cache_entry(directory, fixture, age=-600)
        self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_status"], "missing")

    def test_desktop_quota_without_reset_uses_window_age_and_stale_flag(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        self._desktop_cache_entry(directory, fixture, body={"five_hour": {"utilization": 10}, "seven_day": {"utilization": 20}}, age=6 * 3600)
        result = self.cam.fetch_desktop_usage(store, acc)
        self.assertTrue(result["cache_stale"])
        self.assertIsNone(result["five_hour"])
        self.assertEqual(result["seven_day"], {"utilization": 20, "resets_at": None})

    def test_desktop_quota_strict_cache_url_and_input_limit(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        for url in (f"https://evil.test/https://claude.ai/api/organizations/{fixture['org_uuid']}/usage",
                    f"https://claude.ai.evil.test/api/organizations/{fixture['org_uuid']}/usage",
                    f"https://claude.ai/api/organizations/{fixture['org_uuid']}/usage-other"):
            self._desktop_cache_entry(directory, fixture, url=url)
            self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_status"], "missing", url)
        self._desktop_cache_entry(directory, fixture, raw=b" " * (64 * 1024))
        self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_status"], "missing")

    def test_desktop_quota_zstd_output_limit_and_missing_decoder(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        if self._has_zstd():  # 没有解压库时上限那一步测不了；“没有解压库怎么说”照测
            with self.assertRaisesRegex(ValueError, "超过读取上限"):
                self.cam._desktop_decode_usage(base64.b64decode(fixture["oversize_zstd_base64"]))
        path = self._desktop_cache_entry(directory, fixture)
        with open(path, "wb") as f:
            f.write(base64.b64decode(fixture["zstd_entry_base64"]))
        original_import = __import__
        def without_zstd(name, *args, **kwargs):
            if name in ("compression", "zstandard"):
                raise ImportError(name)
            return original_import(name, *args, **kwargs)
        with mock.patch("builtins.__import__", side_effect=without_zstd):
            result = self.cam.fetch_desktop_usage(store, acc)
        self.assertEqual(result["cache_status"], "unsupported_compression")
        self.assertIsNone(result["five_hour"])

    def test_desktop_quota_history_v1_v2_and_aging(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        sampled = (time.time() - 6 * 3600) * 1000
        self._desktop_history(directory, [{"t": sampled, "fh": 22, "sd": 44}], version=1)
        result = self.cam.fetch_desktop_usage(store, acc)
        self.assertEqual(result["source"], "desktop_history")
        self.assertIsNone(result["five_hour"])
        self.assertEqual(result["seven_day"], {"utilization": 44, "resets_at": None})
        self.assertIsNone(result["cache_org_uuid"])
        self._desktop_history(directory, [{"t": time.time() * 1000, "org": fixture["org_uuid"],
                                           "u": {"fh": 12, "sd": 23, "so": 34, "sn": 45}}])
        result = self.cam.fetch_desktop_usage(store, acc)
        self.assertEqual(result["five_hour"]["utilization"], 12)
        self.assertEqual(result["seven_day_opus"]["utilization"], 34)
        self.assertEqual(result["cache_org_uuid"], fixture["org_uuid"])

    def test_desktop_quota_history_ambiguity_future_and_size_limit(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        samples = [{"t": time.time() * 1000, "org": org, "u": {"fh": 22}} for org in (fixture["org_uuid"], fixture["other_org_uuid"])]
        self._desktop_history(directory, samples)
        self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_status"], "ambiguous")
        acc["org_uuid"] = fixture["org_uuid"]
        self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_status"], "ok")
        self._desktop_history(directory, [{"t": (time.time() + 600) * 1000, "u": {"fh": 22}}])
        self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_status"], "missing")
        with open(os.path.join(directory, "plan-usage-history.json"), "wb") as f:
            f.write(b" " * (4 * 1024 * 1024 + 1))
        self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_status"], "missing")

    def test_desktop_quota_account_mismatch_never_rebinds_or_reads_cached_quota(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        acc["desktop_account_uuid"] = "saved-owner"
        with open(os.path.join(directory, "config.json"), "w") as f:
            json.dump({"lastKnownAccountUuid": "different-owner"}, f)
        self._desktop_cache_entry(directory, fixture)
        result = self.cam.fetch_desktop_usage(store, acc)
        self.assertEqual(result["cache_status"], "missing")
        self.assertIsNone(result["five_hour"])
        self.assertEqual(acc["desktop_account_uuid"], "saved-owner")

    def test_desktop_quota_uses_newest_sample_without_reviving_expired_cache(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        expired = {"five_hour": {"utilization": 99, "resets_at": "2000-01-01T00:00:00Z"}}
        self._desktop_cache_entry(directory, fixture, body=expired)
        self._desktop_history(directory, [{"t": (time.time() - 300) * 1000, "org": fixture["org_uuid"], "u": {"fh": 77}}])
        self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_status"], "expired")
        self._desktop_cache_entry(directory, fixture, age=300)
        self._desktop_history(directory, [{"t": time.time() * 1000, "org": fixture["org_uuid"], "u": {"fh": 12}}])
        result = self.cam.fetch_desktop_usage(store, acc)
        self.assertEqual(result["source"], "desktop_history")
        self.assertEqual(result["five_hour"]["utilization"], 12)

    def test_desktop_quota_rejects_unknown_history_org_with_hint_and_cross_source_conflicts(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        acc["org_uuid"] = fixture["org_uuid"]
        self._desktop_history(directory, [{"t": time.time() * 1000, "fh": 20, "sd": 30}], version=1)
        self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_status"], "missing")
        self._desktop_history(directory, [{"t": time.time() * 1000, "org": "invalid-org", "u": {"fh": 20}}])
        self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_status"], "missing")
        acc.pop("org_uuid")
        self._desktop_cache_entry(directory, fixture, age=300)
        self._desktop_history(directory, [{"t": time.time() * 1000, "org": fixture["other_org_uuid"], "u": {"fh": 20}}])
        self.assertEqual(self.cam.fetch_desktop_usage(store, acc)["cache_status"], "ambiguous")

    def test_desktop_quota_newer_expired_history_blocks_older_cache(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        self._desktop_cache_entry(directory, fixture, age=10 * 86400)
        self._desktop_history(directory, [{"t": (time.time() - 8 * 86400) * 1000,
                                           "org": fixture["org_uuid"], "u": {"fh": 20, "sd": 30}}])
        result = self.cam.fetch_desktop_usage(store, acc)
        self.assertEqual(result["source"], "desktop_history")
        self.assertEqual(result["cache_status"], "expired")
        self.assertIsNone(result["five_hour"])

    def test_desktop_quota_malformed_config_is_soft_missing(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        self._desktop_cache_entry(directory, fixture)
        with open(os.path.join(directory, "config.json"), "w") as f:
            f.write("{unfinished")
        with mock.patch.object(self.cam, "snapshot_live"):
            saved = self.cam.refresh_usage(store, acc["id"])["accounts"][0]
        self.assertEqual(saved["usage"]["cache_status"], "missing")
        self.assertIsNone(saved["usage"]["five_hour"])
        self.assertIsNone(saved["usage"]["error"])

    def test_desktop_quota_public_and_cli_hide_reset_windows_and_label_snapshots(self):
        store, acc, directory, fixture = self._desktop_quota_setup()
        data = store.load()
        sample = data["accounts"][0]
        data["active"]["claude_desktop"] = acc["id"]
        sample["usage"] = {"source": "desktop_cache", "fetched_at": "2000-01-01T00:00:00Z", "cache_status": "ok",
                           "five_hour": {"utilization": 99, "resets_at": "2000-01-02T00:00:00Z"}}
        view = self.cam.public_state(store, data)["accounts"][0]
        self.assertIsNone(view["usage"]["five_hour"])
        self.assertEqual(view["usage"]["cache_status"], "expired")
        self.assertEqual(sample["usage"]["five_hour"]["utilization"], 99)  # 展示不改存档
        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.cam.print_accounts(store, data)
        text = output.getvalue()
        self.assertIn("[上次打开]", text)
        self.assertIn("桌面本地缓存", text)
        self.assertIn("记录时间", text)
        self.assertIn("旧快照", text)
        self.assertNotIn("99.0%", text)
    def test_review_round_fixes(self):
        cam = self.cam
        # 星期范围先校验再展开；代理地址端口不是数字也照样遮密码
        self.assertEqual(cam.parse_days("1-5"), [1, 2, 3, 4, 5])
        for bad in ("1-4000000000", "5-1", "0,3", [8]):
            with self.assertRaises(cam.CamError):
                cam.parse_days(bad)
        self.assertEqual(cam.mask_proxy("http://u:p@host:port"), "http://***@host:port")
        self.assertEqual(cam.mask_proxy("http://u:p@host:8080/path"), "http://***@host:8080")
        self.assertEqual(cam.mask_proxy("http://alice:S3cretPass@proxy.local:8080"), "http://***@proxy.local:8080")
        # Electron 子进程、Linux 上同名的桌面版都不算 Claude Code 会话
        with mock.patch.object(cam, "_desktop_candidates", return_value=["/opt/Claude/claude"]):
            self.assertFalse(cam._is_claude_cmd("/opt/Claude/claude", "/opt/Claude/claude --type=renderer --x"))
            self.assertFalse(cam._is_claude_cmd("/opt/Claude/claude", "/opt/Claude/claude"))
            self.assertTrue(cam._is_claude_cmd("/usr/local/bin/claude", "/usr/local/bin/claude --resume"))
        # 当前账号的 access token 过期：是提示不是异常；expires_in 为 null 也不崩
        self.assertEqual(cam._health_kind_of_error("claude_code", "当前登录的 access token 过期了，等 Claude Code 自己续"), "live_expired")
        self.assertEqual(cam.account_health({"kind": "claude_code", "usage": {"error": "当前登录的 access token 过期了，等 Claude Code 自己续"}}, True, None)["level"], "info")
        store = cam.Store()
        far = int((time.time() + 3600) * 1000)
        data = store.load()
        for i, (lab, rt) in enumerate((("A", "rtA"), ("B", "rtB"))):
            aid = f"id{i}"
            data["accounts"].append({"id": aid, "kind": "claude_code", "label": lab, "email": f"{lab.lower()}@x.com",
                                     "account_uuid": f"uuid-{lab}", "token_fp": cam.token_fp(rt), "manual": {}, "usage": None})
            store.save_secret(aid, {"claudeAiOauth": {"accessToken": f"at{lab}", "refreshToken": rt, "expiresAt": far}, "saved_at": cam.now_iso()})
        data["active"]["claude_code"] = "id0"
        store.save(data)
        with mock.patch.object(cam, "refresh_oauth", return_value={"access_token": "newA", "expires_in": None}):
            cam.renew_saved_login(store, data["accounts"][0])
        self.assertEqual(store.load_secret("id0")["claudeAiOauth"]["accessToken"], "newA")
        # 当前登录是未知的 token、~/.claude.json 还写着 B、服务端 503：不能把它存进 B 名下，要暂存并提示核对不了
        live = {"claudeAiOauth": {"accessToken": "atX", "refreshToken": "rtX", "expiresAt": far}}
        with mock.patch.object(cam, "read_live_credentials", return_value=(live, "file")), \
             mock.patch.object(cam, "read_oauth_account", return_value={"accountUuid": "uuid-B", "emailAddress": "b@x.com"}), \
             mock.patch.object(cam, "probe_token_owner", return_value=(503, None)):
            cam.snapshot_live(store, data)
        self.assertEqual(store.load_secret("id1")["claudeAiOauth"]["refreshToken"], "rtB")
        self.assertTrue(data.get("live_unverified"))
        self.assertEqual(store.load_secret(cam.PENDING_ID)["claudeAiOauth"]["refreshToken"], "rtX")
        # 暂存的 token 核对时限流：留着下次再问
        with mock.patch.object(cam, "probe_token_owner", return_value=(429, None)):
            cam.resolve_pending(store, data, "nope")
        self.assertEqual(store.load_secret(cam.PENDING_ID)["claudeAiOauth"]["expiresAt"], far)
        # 401：access token 不认了，refresh token 也许还能用。记成已过期留着（切换、手动刷新时换一个再核对），不再拿它白问
        with mock.patch.object(cam, "probe_token_owner", return_value=(401, None)) as probe:
            cam.resolve_pending(store, data, "nope")
            cam.resolve_pending(store, data, "nope")
        self.assertEqual(probe.call_count, 1)
        pend = store.load_secret(cam.PENDING_ID)
        self.assertEqual((pend["claudeAiOauth"]["refreshToken"], pend["claudeAiOauth"]["expiresAt"]), ("rtX", 0))
        self.assertEqual(pend["raw"]["claudeAiOauth"]["expiresAt"], 0)
        self.assertTrue(pend.get("released_at"))  # 核对时它已经不是当前登录了
        # 没有 refresh token 的，401 就删：留着也换不出新的
        pend["claudeAiOauth"] = {"accessToken": "atY", "expiresAt": far}
        store.save_secret(cam.PENDING_ID, pend)
        with mock.patch.object(cam, "probe_token_owner", return_value=(401, None)):
            cam.resolve_pending(store, data, "nope")
        self.assertFalse(store.load_secret(cam.PENDING_ID))
        # 移除网页号时浏览器 Profile 搬不动（窗口还开着）：全部搬回去，账号和密钥都还在
        self.run_cam("add-web", "--label", "W", "--session-key", "sk-ant-test")
        data = store.load()
        wid = next(a["id"] for a in data["accounts"] if a["kind"] == "claude_web")
        os.makedirs(os.path.join(store.profiles_dir, wid), exist_ok=True)
        real_move = shutil.move

        def flaky_move(src, dst):
            if dst.endswith("browser-profile"):
                raise PermissionError("locked")
            return real_move(src, dst)
        with mock.patch.object(cam.shutil, "move", flaky_move), self.assertRaises(cam.CamError):
            cam.remove_account(store, wid)
        data = store.load()
        self.assertTrue(any(a["id"] == wid for a in data["accounts"]))
        self.assertEqual(store.load_secret(wid).get("session_key"), "sk-ant-test")
        # 接口：参数不合法回 400 不是 500；页面带禁止嵌套的头；不带令牌的 401 用来认 cam 的面板
        token = cam.server_token(store)
        if not cam.IS_WIN:
            self.assertEqual(os.stat(os.path.join(store.root, "server-token")).st_mode & 0o777, 0o600)
        srv = cam.ThreadingServer(("127.0.0.1", 0), cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method, path, body=None, headers=None):
            h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", **(headers or {})}
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                         data=json.dumps(body).encode() if body is not None else None, headers=h)
            try:
                with opener.open(req) as r:
                    return r.status, json.loads(r.read().decode()), r.headers
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode()), e.headers
        self.assertEqual(call("GET", "/api/local-usage?days=abc")[0], 400)
        self.assertEqual(call("GET", "/api/local-usage?range=90")[0], 400)
        self.assertEqual(call("POST", "/api/accounts", {"kind": "claude_web", "label": ["x"]})[0], 400)
        self.assertEqual(call("POST", "/api/accounts", {"kind": "claude_code", "label": {"a": 1}})[0], 400)
        st, _, hdr = call("GET", "/api/state")
        self.assertEqual((st, hdr["X-Frame-Options"]), (200, "DENY"))
        with opener.open(f"http://127.0.0.1:{port}/") as r:
            self.assertEqual(r.headers["Content-Security-Policy"], "frame-ancestors 'none'")
        self.assertTrue(cam.cam_panel_at(port))
        self.assertFalse(cam.cam_panel_at(1))
        self.assertTrue(cam.panel_running(port, token))
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sk:  # 负的 Content-Length：直接拒绝，不挂住线程
            sk.sendall(f"POST /api/refresh HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\nContent-Length: -1\r\n\r\n".encode())
            self.assertIn(b" 400 ", sk.recv(200))
        # macOS 的 defaults 不跟着临时 HOME 变，显式隔离插件目录，避免读到真实 SwiftBar 安装。
        with mock.patch.dict(os.environ, {"CAM_SWIFTBAR_DIR": os.path.join(self.tmp, "no-swiftbar-plugin")}):
            self.assertEqual(call("PUT", "/api/menubar", {"mode": "stream"})[0], 400)  # 没装插件：不跑安装脚本
        # 卡片的“切换前确认”开关：记在 prefs 里，卡片再打开还在；只能是 true / false
        self.assertEqual(call("PUT", "/api/menubar", {"confirm_switch": "yes"})[0], 400)
        st, body, _ = call("PUT", "/api/menubar", {"confirm_switch": True})
        self.assertEqual((st, body["confirm_switch"]), (200, True))
        self.assertTrue(call("GET", "/api/menubar")[1]["confirm_switch"])
        self.assertFalse(call("PUT", "/api/menubar", {"confirm_switch": False})[1]["confirm_switch"])


SHARED = os.path.join(HERE, "..", "tests", "shared")


def shared(name):
    with open(os.path.join(SHARED, name), encoding="utf-8") as f:
        return json.load(f)


class SharedFixtureTest(unittest.TestCase):
    """tests/shared 里的数据 Rust 版（desktop/src-tauri/engine/tests）也跑一遍，两边规则必须一致。"""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, HERE)
        import cam
        cls.cam = cam

    def test_identify(self):
        fx = shared("identify.json")
        data = {"accounts": fx["accounts"]}
        for c in fx["identify"]:
            creds = {"claudeAiOauth": {"refreshToken": c["refresh_token"]}} if c["refresh_token"] else {}
            acc = self.cam.identify_code_account(data, c["oauth_account"], creds)
            self.assertEqual(acc["id"] if acc else None, c["expect"], c["name"])
        for c in fx["agrees"]:
            self.assertEqual(self.cam.identity_agrees(c["account"], c["uuid"], c["email"]), c["expect"], c["name"])

    def test_account_health(self):
        fx = shared("health.json")
        self.assertEqual({k: list(v) for k, v in self.cam.HEALTH_STEPS.items()}, fx["steps"])  # 一步步怎么办：两个版本同一份
        self.assertEqual((self.cam.APPEAL_URL, self.cam.APPEAL_DOC_URL), (fx["appeal_url"], fx["appeal_doc_url"]))
        seen = set()
        for c in fx["cases"]:
            h = self.cam.account_health(c["account"], c["has_creds"], c["days_left"])
            got = {"level": h["level"], "label": h["label"], "kinds": [i["kind"] for i in h["issues"]]}
            self.assertEqual(got, c["expect"], c["name"])
            for i in h["issues"]:  # 只有那两种问题带 steps，别的没有这个键
                want = {"kind", "level", "text", "advice", "detail"} | ({"steps"} if i["kind"] in fx["steps"] else set())
                self.assertEqual(set(i), want, c["name"])
                if "steps" in i:
                    self.assertEqual(i["steps"], fx["steps"][i["kind"]], c["name"])
                    seen.add(i["kind"])
        self.assertEqual(seen, set(fx["steps"]))  # 两种都有用例走到

    def test_account_regions(self):
        """账号用过的出口地区：同一地区一条、次数累加，ips 记这个地区最近用过的几个 IP（诊断里找“用过同一个 IP 的号”）；
        和上次用的地区不一样就记一笔换地区（诊断的“疑点”看来回换了几次、最快多久换一次）。"""
        fx = shared("account_regions.json")
        self.assertEqual(self.cam.REGION_MOVES_KEEP, fx["moves_keep"])
        for c in fx["cases"]:
            acc = {"id": "a", "regions": json.loads(json.dumps(c["regions"]))}
            if "moves" in c:
                acc["region_moves"] = json.loads(json.dumps(c["moves"]))
            data = {"accounts": [acc]}
            for call in c["calls"]:
                self.cam.note_account_region(data, "a", call["loc"], call["reg"])
            got = [{k: r[k] for k in fx["keys"] if k in r} for r in acc["regions"]]
            self.assertEqual(got, c["expect"], c["name"])
            moves = acc.get("region_moves") or []
            self.assertEqual([{k: m[k] for k in ("from", "to")} for m in moves], c["expect_moves"], c["name"])
            self.assertTrue(all(m.get("at") for m in moves), c["name"])
            if "expect_last_at" in c:
                self.assertEqual(moves[0].get("last_at"), c["expect_last_at"], c["name"])
        # 最近 7 天用过的地区（环境评分的“当前账号多地区”和环境页“各账号”卡用同一份）
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        ago = lambda **kw: (now - dt.timedelta(**kw)).isoformat()  # noqa: E731
        raw = json.dumps(fx["recent"]).replace("$h1", ago(hours=1)).replace("$d6", ago(days=6)).replace("$d8", ago(days=8))
        self.assertEqual(self.cam.ACCOUNT_REGION_DAYS, fx["recent_days"])
        for c in json.loads(raw):
            acc = {"id": "a", "kind": "claude_code"}
            if "regions" in c:
                acc["regions"] = c["regions"]
            got = self.cam.account_recent_regions(acc, now)
            self.assertEqual(got, {"days": fx["recent_days"], "locs": c["expect_locs"], "last_at": c["expect_last_at"]}, c["name"])

    def test_exit_log(self):
        """出口记录：这台电脑测到过的出口（网页版、API、续登录各自看到的）同一处同一个 IP 只留一条；界面上按 IP 去重，一个 IP 一行。"""
        fx = shared("exit_log.json")
        self.assertEqual([self.cam.EXIT_LOG_KEEP, self.cam.EXIT_LOG_SHOWN, self.cam.EXIT_ACCOUNTS_KEEP, self.cam.EXIT_LOG_HOURS, self.cam.EXIT_MAIN_HOST],
                         [fx["keep"], fx["shown"], fx["accounts_keep"], fx["hours"], fx["main_host"]])
        for c in fx["cases"]:
            data = {"exit_log": json.loads(json.dumps(c["log"]))}
            if "moves" in c:
                data["exit_moves"] = json.loads(json.dumps(c["moves"]))
            for call in c["calls"]:
                self.cam.note_exits(data, call["reg"], call["acc"], call["at"])
            log = data["exit_log"]
            self.assertEqual(data.get("exit_moves", []), c["expect_moves"], c["name"])
            if "expect_len" in c:
                self.assertEqual(len(log), c["expect_len"], c["name"])
                self.assertEqual(log[0]["ip"], c["expect_first"], c["name"])
                self.assertNotIn(c["expect_gone"], [e["ip"] for e in log], c["name"])
            else:
                self.assertEqual(log, c["expect"], c["name"])
        self.assertEqual([self.cam.EXIT_MOVES_KEEP, self.cam.EXIT_MOVES_SHOWN, self.cam.MCP_REMOTE_KEEP], [fx["moves_keep"], fx["moves_shown"], fx["mcp_keep"]])
        for c in fx["hosts"]:
            self.assertEqual(self.cam.url_host(c["url"]), c["host"], c["url"])
        for c in fx["relays"]:
            self.assertEqual(self.cam.relay_host(c["value"]), c["host"], c["value"])
        for c in fx["mcps"]:
            self.assertEqual(self.cam.mcp_remote_hosts(c["json"]), c["expect"], c["name"])
        self.assertEqual([list(self.cam.PROBE_KINDS), list(self.cam.PROBE_STATES)], [fx["probe_kinds"], fx["probe_states"]])
        for c in fx["local_hosts"]:
            self.assertEqual(self.cam.is_local_host(c["host"]), c["local"], c["host"])
        for c in fx["targets"]:
            self.assertEqual(self.cam.probe_targets(c["dest"]), c["expect"], c["name"])
        for c in fx["traces"]:
            self.assertEqual(self.cam.trace_result(c["status"], c["text"], c["ms"]), c["expect"], c["name"])
        now = self.cam.parse_iso(fx["now"])
        for v in fx["views"]:
            self.assertEqual(self.cam.exit_log_view(json.loads(json.dumps(v["data"])), v["limit"], now), v["expect"], v["name"])

    def test_windows_zones(self):
        """Windows 的时区名对应哪些国家（Windows 上“系统时区和出口不一致”靠它）：表和 Rust 版是同一张。"""
        fx = shared("windows_zones.json")
        self.assertEqual(self.cam.WINDOWS_ZONES, fx["zones"])
        for c in fx["cases"]:
            self.assertEqual(self.cam.windows_zone_countries(c["zone"]), c["expect"], c["zone"])
        # 查不到 tzdata 的名字（Windows 的时区名）落到这张表上
        self.assertEqual(self.cam.timezone_countries("Russian Standard Time"), ["RU", "UA"])
        self.assertEqual(self.cam.timezone_countries("No Such Zone"), [])
        # Windows 上问 tzutil 拿到的就是这种名字：国家认得出来，“时区和出口不一致”才提醒得了
        import types
        env = {k: v for k, v in os.environ.items() if k not in ("CAM_TEST_TZ", "TZ")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(self.cam, "IS_WIN", True), \
                mock.patch.object(self.cam.subprocess, "run", return_value=types.SimpleNamespace(stdout="Russian Standard Time\r\n")):
            self.assertEqual(self.cam.system_timezone(), ("Russian Standard Time", ["RU", "UA"]))

    def test_incident_exits(self):
        """出事时记下的出口是旧的：出事后半小时内测到出口就补一份（region_after）；面板 / 诊断看的新旧（incident_exit_view）。"""
        fx = shared("incidents.json")
        self.assertEqual(list(self.cam.INCIDENT_REGION_KEYS), fx["region_keys"])
        for c in fx["fill"]:
            data = {"region": c["region"], "accounts": [{"id": "a", "incidents": [json.loads(json.dumps(c["incident"]))]}]}
            changed = self.cam.fill_incident_exits(data)
            after = data["accounts"][0]["incidents"][0].get("region_after") or {}
            self.assertEqual(after.get("ip"), c["expect_after_ip"], c["name"])
            self.assertEqual(changed, "region_after" not in c["incident"] and c["expect_after_ip"] is not None, c["name"])
            if changed:
                self.assertEqual(list(after), fx["region_keys"], c["name"])
        for c in fx["view"]:
            self.assertEqual(self.cam.incident_exit_view(c["incident"]), c["expect"], c["name"])

    def test_region_check_rules(self):
        """环境检测没连上之后的规则：这一次能不能跳过、隔多久重试、界面上提示哪一条。"""
        import datetime as dt
        fx = shared("region_check.json")
        for c in fx["fresh"]:
            self.assertEqual(self.cam.region_check_fresh(c["age"], c["fage"], c["max_age"], c["moved"]), c["expect"], c["name"])
        for c in fx["retry_wait"]:
            self.assertEqual(self.cam.region_retry_wait(c["fail_count"], c["refresh_min"]), c["expect"], c)
        ago = lambda secs: (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=secs)).replace(microsecond=0).isoformat()
        for c in fx["fail_item"]:
            r = c["region"]
            reg = {"loc": r["loc"], "fail_count": r.get("fail_count")}
            for key, field in (("checked_secs_ago", "checked_at"), ("failed_secs_ago", "failed_at")):
                if r.get(key) is not None:
                    reg[field] = ago(r[key])
            got = self.cam.region_fail_item(reg)
            if c["expect"] is None:
                self.assertIsNone(got, c["name"])
                continue
            self.assertEqual((got["kind"], got["level"]), (c["expect"]["kind"], c["expect"]["level"]), c["name"])
            for part in c["expect"]["contains"]:
                self.assertIn(part, got["text"], c["name"])
            self.assertEqual(set(got), {"kind", "level", "text", "advice"}, c["name"])
        for c in fx["net_fingerprint"]:
            self.assertEqual(self.cam.net_fingerprint_of(c["addrs"]), c["expect"], c["name"])

    def test_status_page_rules(self):
        """官方状态页：哪些组件 / 事件和这里有关、summary.json 怎么留、顶部环境卡那一条怎么写。"""
        fx = shared("status_page.json")
        for c in fx["relevant"]:
            self.assertEqual(self.cam.status_relevant(c["name"]), c["expect"], c["name"])
        for c in fx["parse"]:
            self.assertEqual(self.cam.parse_status_summary(c["summary"]), c["expect"], c["name"])
        for c in fx["risk"]:
            got = self.cam.status_risk(c["status_page"])
            self.assertEqual(list(got) if got else None, c["expect"], c["name"])

    def test_service_rules(self):
        """服务检测：要看的代理地址、续登录的地址那一条、证书颁发者和那一条、新条目怎么扣分。"""
        fx = shared("service.json")
        for c in fx["proxy_endpoints"]:
            self.assertEqual([list(x) for x in self.cam.proxy_endpoints(c["entries"])], c["expect"], c["name"])
        for c in fx["auth_item"]:
            it = self.cam.auth_item([tuple(r) for r in c["results"]])
            self.assertEqual({"level": it["level"], "text": it["text"]}, c["expect"], c["name"])
        for c in fx["der_issuer"]:
            self.assertEqual(self.cam.der_issuer(bytes.fromhex(c["der_hex"])), c["expect"], c["name"])
        for c in fx["tls_issuer_item"]:
            it = self.cam.tls_issuer_item(c["host"], c["issuer"], c["verified"])
            self.assertEqual({k: it[k] for k in ("kind", "level", "text")}, c["expect"], c["name"])
        for c in fx["risk_score"]:
            self.assertEqual(self.cam.risk_score(c["items"])["score"], c["expect"], c["name"])

    def test_desktop_status_rules(self):
        """桌面版：路径里的版本号、本机记录里的登录怎么算。"""
        fx = shared("desktop_status.json")
        for c in fx["version_from_path"]:
            self.assertEqual(self.cam.desktop_version_from_path(c["path"]), c["expect"], c["name"])
        for c in fx["login_state"]:
            got = self.cam.desktop_login_state(c["dir_exists"], c["token_cache"], c["known_account"], c["cookies"],
                                               c["cookie_files"], c["now"])
            self.assertEqual(got, c["expect"], c["name"])

    def test_environment_risk(self):
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        raw = json.dumps(shared("environment_risk.json"))
        fx = json.loads(raw.replace("$past_day", (now - dt.timedelta(hours=25)).isoformat()).replace("$now", now.isoformat()))
        for c in fx["cases"]:
            with self.subTest(c["name"]):
                before = json.dumps(c["data"], sort_keys=True)
                items = self.cam.risk_items(c["data"], note_age=False)
                self.assertEqual({i["kind"]: i["level"] for i in items}, c["expect"]["levels"])
                self.assertEqual(self.cam.risk_score(items)["score"], c["expect"]["score"])
                self.assertEqual(json.dumps(c["data"], sort_keys=True), before)
                by_kind = {i["kind"]: i for i in items}
                for kind, text in c["expect"].get("contains", {}).items():
                    self.assertIn(text, by_kind[kind]["text"] + by_kind[kind]["advice"])
                for kind, lines in c["expect"].get("lines", {}).items():  # 一条一行的小清单（本机设置）
                    self.assertEqual(by_kind[kind]["lines"], lines)
        for c in fx["proxy_display"]:
            items = {i["kind"]: i for i in self.cam.proxy_vpn_items(c["env"])}
            for field in ("text", "advice"):
                for kind, text in c["expect_" + field].items():
                    self.assertIn(text, items[kind][field], c["name"])

    def test_hosts_and_special_addresses(self):
        """域名有没有被动过手脚：hosts 文件里指到 Claude / Anthropic 域名的条目、解析出来的地址是不是内网 / 保留地址。"""
        import datetime as dt
        fx = json.loads(json.dumps(shared("hosts.json")).replace("$now", dt.datetime.now(dt.timezone.utc).isoformat()))
        for c in fx["parse_hosts"]:
            self.assertEqual(self.cam.parse_hosts(c["text"]), c["expect"], c["name"])
        for c in fx["addr_special"]:
            self.assertEqual(self.cam.addr_special(c["ip"]), c["expect"], c["ip"])
        for c in fx["risk"]:
            items = self.cam.risk_items(c["data"], note_age=False)
            got = next((i for i in items if i["kind"] == c.get("kind", "hosts")), None)
            if c["expect"] is None:
                self.assertIsNone(got, c["name"])
                continue
            self.assertEqual((got["level"], self.cam.risk_points(got), got["text"]), (c["expect"]["level"], c["expect"]["points"], c["expect"]["text"]), c["name"])
            self.assertIn(c["expect"]["advice_has"], got["advice"], c["name"])
            self.assertEqual(self.cam.risk_score(items)["score"], c["expect"]["score"], c["name"])

    def test_security(self):
        """安全项：命令历史里的密钥怎么数、钩子叫什么、设置里的不问就执行、MCP 服务器、远程控制软件，以及它们在环境里怎么提醒、扣几分；
        Anthropic 几处地址看到的出口地区不一样时那一条。"""
        import datetime as dt
        cam, fx = self.cam, shared("security.json")
        for c in fx["scan_keys"]:
            self.assertEqual(cam.scan_keys(c["text"]), c["want"], c["name"])
        for line, want in fx["key_assignment"]:
            self.assertEqual(cam.key_assignment(line), want, line)
        for c in fx["clean_history"]:
            got, n = cam.clean_history(c["text"].encode("utf-8"), c["flavor"])
            self.assertEqual((got.decode("utf-8"), n), (c["want"]["text"], c["want"]["removed"]), c["name"])
        for cmd, want in fx["hook_name"]:
            self.assertEqual(cam.hook_name(cmd), want, cmd)
        for c in fx["settings"]:
            self.assertEqual(cam.settings_security(c["docs"]), (c["bypass"], c["hooks"]), c["name"])
        for c in fx["mcp"]:
            self.assertEqual(cam.mcp_servers(c["doc"]), (c["names"], c["local"]), c["name"])
        for c in fx["remote_apps"]:
            self.assertEqual(cam.remote_apps(c["names"]), c["want"], c["name"])
        for c in fx["local_ports"]:
            self.assertEqual(cam.local_port_labels(c["ports"]), c["want"], c["name"])
        for c in fx["proxy_procs"]:
            self.assertEqual(cam.is_proxy_proc(c["name"]), c["want"], c["name"])
        for c in fx["listen_parse"]:
            self.assertEqual(cam.parse_listen(c["text"], c["flavor"]), c["want"], c["name"])
        for c in fx["listen_summary"]:
            self.assertEqual(cam.listen_summary(c["socks"]), c["want"], c["name"])
        for c in fx["vpn_procs"]:
            self.assertEqual(cam.vpn_processes(c["names"]), c["want"], c["name"])
        for c in fx["ifaces"]:
            self.assertEqual(cam.iface_names(c["text"], c["flavor"]), c["names"], c["name"])
        for c in fx["keyboards"]:
            self.assertEqual(cam.parse_keyboard(c["text"], c["flavor"]), c["want"], c["name"])
        for c in fx["env_extra"]:
            got = [{k: i[k] for k in ("kind", "level", "text")} for i in cam.env_extra_items(c["env"])]
            self.assertEqual(got, c["want"], c["name"])
            self.assertTrue(all(i["advice"] and cam.risk_points(i) == 0 for i in cam.env_extra_items(c["env"])), c["name"])
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        kinds = ("history_key", "perm_bypass", "panel_lan", "proxy_lan", "config_perm", "auto_run", "remote_app", "local_ports", "wifi")
        for c in fx["risk"]:
            items = cam.risk_items({"region": {"loc": "US", "checked_at": now, "env": c["env"]}}, note_age=False)
            got = [{"kind": i["kind"], "level": i["level"], "text": i["text"], "points": cam.risk_points(i), "advice_head": i["advice"][:12]}
                   for i in items if i["kind"] in kinds]
            self.assertEqual(got, c["want"], c["name"])
            self.assertEqual(cam.risk_score(items)["score"], c["score"], c["name"])
        c = fx["config_perm"]
        got = next(i for i in cam.risk_items({"region": {"loc": "US", "checked_at": now, "env": c["env"]}}, note_age=False)
                   if i["kind"] == "config_perm")
        self.assertEqual((got["level"], cam.risk_points(got)), (c["level"], c["points"]))
        self.assertIn(c["text_has"], got["text"])
        self.assertIn(c["advice_has"], got["advice"])
        for c in fx["domains"]:
            reg = {"loc": c["loc"], "checked_at": now, "env": {"proxy": [], "tunnel": None}}
            if c["domains"] is not None:
                reg["domains"] = c["domains"]
            items = cam.risk_items({"region": reg}, note_age=False)
            got = [{"level": i["level"], "text": i["text"], "points": cam.risk_points(i), "advice_head": i["advice"][:14]}
                   for i in items if i["kind"] == "domain_region"]
            self.assertEqual(got, c["want"], c["name"])
            self.assertEqual(cam.region_view({"region": reg})["domains"], c["view"], c["name"])
            self.assertEqual(cam.risk_score(items)["score"], c["score"], c["name"])

    def test_login_expiry(self):
        """登录本身的有效期：认不认这个到期时间、还剩几天、续期后取哪个（和 Claude Code 一致）。"""
        fx = shared("login_expiry.json")
        now = fx["now_ms"] / 1000
        for c in fx["expiry"]:
            self.assertEqual(self.cam.login_expiry_ms(c["ob"], now), c["expect"], c["name"])
        for c in fx["days"]:
            self.assertEqual(self.cam.login_days(c["exp_ms"], now), c["expect"], c["name"])
        for c in fx["renew"]:
            self.assertEqual(self.cam.renewed_login_expiry(c["old"], c["tok"], now), c["expect"], c["name"])
            ob = dict(c["old"])
            with mock.patch.object(self.cam.time, "time", lambda: now):
                self.cam.set_renewed_login_expiry(ob, c["tok"])
            self.assertEqual(ob.get("refreshTokenExpiresAt"), c["expect"], c["name"])

    def test_regions(self):
        """支持地区：给界面的名单和说明、每个地区算不算支持、地区的写法。"""
        fx = shared("regions.json")
        info = self.cam.regions_info()
        self.assertEqual(info, {k: fx[k] for k in info})
        self.assertEqual(len(info["supported"]), 185)
        self.assertFalse(set(info["supported"]) & set(info["unsupported"]))
        self.assertFalse(set(info["dependencies"]) & set(info["unsupported"]))
        for code, want in fx["status"]:
            self.assertEqual(self.cam.region_status(code), want, code)
        for code, want in fx["labels"]:
            self.assertEqual(self.cam.region_label(code), want, code)
        self.assertEqual(self.cam.region_lookup("日本"), "JP")
        self.assertEqual(self.cam.region_lookup("香"), "HK")
        self.assertEqual(self.cam.region_lookup("jp"), "JP")
        self.assertIsNone(self.cam.region_lookup("火星"))

    def test_wifi_security(self):
        """连着的 Wi-Fi 加没加密：三个系统各自的输出怎么读、加密方式怎么归类、开放网络和 WEP 在环境里怎么提醒。"""
        import datetime as dt
        fx = shared("wifi.json")
        for raw, want in fx["class"]:
            self.assertEqual(self.cam.wifi_security_class(raw), want, raw)
        for key, fn in (("nmcli", self.cam.parse_nmcli_wifi), ("netsh", self.cam.parse_netsh_wlan), ("airport", self.cam.parse_airport_json)):
            for c in fx[key]:
                self.assertEqual(fn(c["text"]), c["expect"], f"{key}：{c['name']}")
        for c in fx["mac_ports"]:
            self.assertEqual(self.cam.mac_wifi_devices(c["text"]), c["expect"], c["name"])
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        for c in fx["risk"]:
            data = {"region": {"loc": "US", "checked_at": now, "env": {"proxy": [], "tunnel": None, "wifi": c["wifi"]}}}
            items = self.cam.risk_items(data, note_age=False)
            got = next((i for i in items if i["kind"] == "wifi"), None)
            view = self.cam.region_view(data)["wifi"]
            self.assertEqual(view, c["wifi"] and {"ssid": c["wifi"]["ssid"], "security": c["wifi"]["security"]}, c["name"])
            if c["expect"] is None:
                self.assertIsNone(got, c["name"])
                continue
            self.assertEqual((got["level"], got["text"], self.cam.risk_points(got)), ("warn", c["expect"]["text"], c["expect"]["points"]), c["name"])
            self.assertIn(c["expect"]["advice_has"], got["advice"], c["name"])
            self.assertEqual(self.cam.risk_score(items)["score"], c["expect"]["score"], c["name"])

    def test_stuck_stage(self):
        """连不上时卡在哪一层：走代理、解析、TCP、TLS、等回应。"""
        for c in shared("service.json")["stuck_stage"]:
            self.assertEqual(self.cam.stuck_stage(c["host"], c["proxied"], c["dns_ok"], c["tcp_why"], c["tls_ok"]), c["expect"], c["name"])

    def test_progress(self):
        """检测进度（界面的进度卡）：“重新检测”有哪几步、一份进度按顺序操作后是什么样、认哪些 run、只留最近几次。"""
        cam = self.cam
        fx = shared("progress.json")
        for c in fx["steps"]:
            self.assertEqual([list(x) for x in cam.service_steps(c["lookup_off"], c["has_proxy"])], c["want"], c)
        for c in fx["machine"]:
            prog = cam.CheckProgress()
            for op in c["ops"]:
                getattr(prog, op[0])(*op[1:])
            v = prog.view()
            self.assertEqual([{k: s[k] for k in ("key", "label", "state", "note")} for s in v["steps"]], c["want"], c["name"])
            self.assertEqual(v["done"], c["done"], c["name"])
            for s in v["steps"]:  # 做完的、没等到的步骤带用时，其它的没有
                self.assertEqual(isinstance(s["ms"], int), s["state"] in ("ok", "fail", "timeout"), (c["name"], s))
        for c in fx["runs"]:
            self.assertEqual(cam.progress_open(c["run"]) is not None, c["ok"], c["run"])
        self.assertIsNone(cam.progress_open(None))
        self.assertIsNone(cam.progress_open("abcd\n"))
        # 只留最近 PROGRESS_KEEP 次；同一个 run 再开一次是新的一份
        first = cam.progress_open("keep-0")
        first.add("a", "甲")
        self.assertEqual(len(cam.progress_view("keep-0")["steps"]), 1)
        self.assertEqual(cam.progress_open("keep-0").view()["steps"], [])
        cam.progress_open("keep-0").add("a", "甲")
        for i in range(1, cam.PROGRESS_KEEP + 1):
            cam.progress_open(f"keep-{i}").add("a", "甲")
        self.assertEqual(cam.progress_view("keep-0"), {"steps": [], "done": False, "ms": 0})
        self.assertEqual(len(cam.progress_view(f"keep-{cam.PROGRESS_KEEP}")["steps"]), 1)
        self.assertEqual(cam.progress_view(None)["steps"], [])
        # 没人看进度时的空壳：什么都不记，不出错
        for call in (lambda p: p.add("a", "甲"), lambda p: p.start("a"), lambda p: p.finish("a", False, "x"), lambda p: p.skip("a"),
                     lambda p: p.expire(["a"]), lambda p: p.close(), lambda p: p.note("a", "x")):
            call(cam.NO_PROGRESS)
        # note：正在做的那一步现在在干什么（清理时“等你点管理员确认”）。只在做的时候显示，做完就没了；没开始的不记
        prog = cam.CheckProgress([("a", "甲"), ("b", "乙")])
        prog.note("a", "还没开始")
        prog.start("a")
        self.assertEqual(prog.view()["steps"][0]["note"], "")
        prog.note("a", "等你确认")
        self.assertEqual([(x["state"], x["note"]) for x in prog.view()["steps"]], [("run", "等你确认"), ("wait", "")])
        prog.finish("a")
        self.assertEqual(prog.view()["steps"][0]["note"], "")
        prog.start("b")
        prog.note("b", "正在复制")
        prog.finish("b", False, "没搬成")
        self.assertEqual((prog.view()["steps"][1]["state"], prog.view()["steps"][1]["note"]), ("fail", "没搬成"))
        # tracked：做完按 good(结果) 记，抛错也算没成，错照样抛出来
        prog = cam.CheckProgress([("a", "甲"), ("b", "乙"), ("c", "丙")])
        self.assertEqual(cam.tracked(prog, "a", lambda: 7)(), 7)
        self.assertEqual(cam.tracked(prog, "b", lambda: None, bool, "没查到")(), None)
        with self.assertRaises(ZeroDivisionError):
            cam.tracked(prog, "c", lambda: 1 // 0, None, "出错了")()
        self.assertEqual([(s["state"], s["note"]) for s in prog.view()["steps"]], [("ok", ""), ("fail", "没查到"), ("fail", "出错了")])

    def test_risk_rules(self):
        """给人看的扣分规则和实际扣的分是同一张表；关注项（Anthropic 那边的状况）、说明项不扣分。"""
        fx = shared("risk_rules.json")
        got = self.cam.risk_rules()
        self.assertEqual(got["rules"], [{"points": r["points"], "text": r["text"]} for r in fx["rules"]])
        self.assertEqual(got["notices"], fx["notices"])
        for r in fx["rules"]:
            self.assertEqual(self.cam.risk_points({"kind": r["kind"], "level": r["level"]}), r["points"], r)
            self.assertGreater(r["points"], 0, r)
        for r in fx["no_points"]:
            self.assertEqual(self.cam.risk_points(r), 0, r)
        # 每个会扣分的 (kind, level) 都有一句给人看的说法，没有多出来的
        self.assertEqual({k for k, v in self.cam.RISK_WEIGHTS.items() if v > 0}, {(r["kind"], r["level"]) for r in fx["rules"]})
        # 每种检查怎么测的：两个版本同一份；一种提醒只归一条，名字不重复，依据和时间只有这几种写法
        self.assertEqual(got["methods"], fx["methods"])
        kinds = [k for m in got["methods"] for k in m["kinds"]]
        self.assertEqual(len(kinds), len(set(kinds)))
        self.assertEqual(len({m["name"] for m in got["methods"]}), len(got["methods"]))
        self.assertTrue(all(m["basis"] in ("official", "measured", "judgement") and m["when"] in ("exit", "env", "live", "service")
                            and m["kinds"] and m["how"] for m in got["methods"]))
        # 说明里写死的几个数和代码里实际用的对得上，改了门槛不会忘了改说明
        how = {k: m["how"] for m in got["methods"] for k in m["kinds"]}
        cam = self.cam
        self.assertIn(f"{cam.REGION_CHANGE_HOURS} 小时", how["region_change"])
        self.assertIn(f"{cam.ACCOUNT_REGION_DAYS} 天", how["account_regions"])
        self.assertIn(f"{cam.CLOCK_SKEW_WARN // 60} 分钟", how["clock"])
        self.assertIn(f"{cam.HISTORY_SCAN_BYTES >> 20} MB", how["history_key"])
        self.assertIn(f"{cam.TRACE_HEDGE_SECS} 秒", how["region"])
        self.assertIn(f"{cam.SERVICE_DNS_SECS} 秒", how["dns"])
        self.assertIn(cam.REGIONS_CHECKED, how["region"])
        self.assertIn(f"{cam.OLD_BACKUP_DAYS} 天以上", how["old_backups"])
        self.assertIn(f"最近 {cam.BACKUP_KEEP} 份", how["old_backups"])
        self.assertIn(f"最多新读 {cam.TRANSCRIPT_SCAN_SECS} 秒", how["transcript_key"])
        self.assertTrue(all(c in how["mcp_risk"] for c in cam.MCP_FETCHERS))

    def test_risk_log(self):
        """环境评分：每条扣几分、分数变了记一笔、界面上的“分数变化”。"""
        import datetime as dt
        fx = json.loads(json.dumps(shared("risk_log.json")).replace("$now", dt.datetime.now(dt.timezone.utc).isoformat()))
        for c in fx["points"]:
            self.assertEqual(self.cam.risk_points({"kind": c["kind"], "level": c["level"]}), c["points"], c)
        for c in fx["strip_ago"]:
            self.assertEqual(self.cam.strip_ago(c["text"]), c["expect"])
        for c in fx["exit_note"]:
            self.assertEqual(self.cam.exit_note(c["prev"], c["cur"]), c["expect"], c)
        pairs = lambda items: [[i["kind"], i["points"]] for i in items]  # noqa: E731
        for seq in fx["sequences"]:
            data = {}
            for n, step in enumerate(seq["steps"]):
                with self.subTest(seq["name"], step=n):
                    data.update(json.loads(json.dumps(step["set"])))
                    if step.get("note", True):
                        self.assertEqual(self.cam.note_risk_in(data, f"2026-01-01T00:00:{n:02d}+00:00"), step["expect_noted"])
                    log = data.get("risk_log") or []
                    self.assertEqual([{"score": e["score"], "kinds": [i["kind"] for i in e["items"]]} for e in log], step["expect_log"])
                    text = " ".join(i["text"] for e in log for i in e["items"])
                    for part in step.get("text_excludes", []):
                        self.assertNotIn(part, text)
                    for part in step.get("text_includes", []):
                        self.assertIn(part, text)
                    if "expect_view" in step:
                        v = self.cam.risk_log_view(data)
                        got = {"since": bool(v["since"]), "changes": [
                            {"at": bool(c["at"]), "prev": c["prev"], "score": c["score"], "grade": c["grade"],
                             "added": pairs(c["added"]), "removed": pairs(c["removed"]), "exit_note": c["exit_note"]}
                            for c in v["changes"]]}
                        self.assertEqual(got, step["expect_view"])

    def test_alert_rules(self):
        """后台提醒：额度快满（5 小时、7 天）、用满后恢复、快到期 / 过了到期日。"""
        import datetime as dt
        for c in shared("alerts.json")["cases"]:
            st = json.loads(json.dumps(c["st"]))
            out = self.cam.due_alerts(c["data"], st, now=c["now"], today=dt.date.fromisoformat(c["today"]))
            self.assertEqual([t for t, _ in out], c["expect_titles"], c["name"])
            self.assertEqual([None if e is None else b for (_, b), e in zip(out, c["expect_bodies"])], c["expect_bodies"], c["name"])
            self.assertEqual(st, c["expect_st"], c["name"])

    def test_usage_days_rules(self):
        """每天的最高用量怎么记。"""
        import datetime as dt
        for c in shared("usage_days.json")["cases"]:
            a = json.loads(json.dumps(c["account"]))
            self.cam.note_usage_day(a, today=dt.date.fromisoformat(c["today"]))
            self.assertEqual(a.get("usage_days"), c["expect"], c["name"])

    def test_pace_rules(self):
        """7 天额度的节奏：采样点怎么记、按速度推算什么时候用完、给界面的点怎么抽。"""
        fx = shared("pace.json")
        for c in fx["samples"]:
            before = json.dumps(c["samples"], sort_keys=True)
            self.assertEqual(self.cam.note_usage_samples(c["samples"], c["accounts"], c["now"]), c["expect"], c["name"])
            self.assertEqual(json.dumps(c["samples"], sort_keys=True), before, c["name"])
        for c in fx["pace"]:
            self.assertEqual(self.cam.usage_pace(c["points"], c["usage"], c["now"]), c["expect"], c["name"])
        for c in fx["series"]:
            g = c["gen"]
            pts = [[g["t0"] + i * g["dt"], 1.0, None if i == g["p7_null_at"] else float(i), None, None] for i in range(g["count"])]
            got = self.cam.pace_series(pts, c["pace"], c["now"])
            self.assertEqual({"len": len(got), "first": got[0] if got else None, "last": got[-1] if got else None}, c["expect"], c["name"])

    def test_local_usage_report_rules(self):
        """管理面板“本机 Claude Code 消耗”的汇总：柱子怎么分（小时 / 天 / 周 / 月）、明细、热力图。"""
        import datetime as dt
        fx = shared("local_usage.json")
        now = dt.datetime.fromisoformat(fx["now"])
        for c in fx["cases"]:
            evs = [(dt.datetime.fromisoformat(e["at"]), e["model"], e["usage"], e["session"], e["owner"])
                   for e in fx["events"][c["events"]]]
            self.assertEqual(self.cam.usage_report(evs, c["range"], now), c["expect"], c["name"])
        with self.assertRaises(self.cam.CamError):
            self.cam.usage_report([], "90", now)

    def test_session_rules(self):
        """会话页的规则：模型的上下文窗口、上下文健不健康、记录目录名、会话状态、红绿灯的说法、记录的摘要和组成（估的）。"""
        cam = self.cam
        fx = shared("sessions.json")
        for c in fx["windows"]:
            self.assertEqual(list(cam.context_window(c["model"])), c["expect"], c["model"])
        for c in fx["health"]:
            self.assertEqual(cam.context_health(c["used"], c["window"]), c["expect"], c)
        for c in fx["project_dir"]:
            self.assertEqual(cam.project_dir_name(c["cwd"]), c["expect"], c["cwd"])
        for c in fx["states"]:
            self.assertEqual(cam.session_state(c["rec"], c["waiting"], c["written_ago"], c["cpu"], c["now"]), c["expect"], c["name"])
        for c in fx["phrases"]:
            self.assertEqual(cam.session_phrase(c["n"], c["busy"], c["answering"], c["waiting"]), c["expect"], c)
        for c in fx["registry"]:
            got = cam.merge_registry(c["info"], cam.registry_entry(c["file"], c["pid"]), c["now"])
            self.assertEqual({k: got.get(k) for k in ("cwd", "secs", "sid", "state")}, c["expect"], c["name"])
        for c in fx["attention_merge"]:
            self.assertEqual(cam.attention_merge(c["hook"], c["waiting"]), c["expect"], c["name"])
        for c in fx["login"]:
            self.assertEqual(cam.session_login_env(c["has"], c["entry"], c["approved"], c["rejected"]), c["expect"], c["name"])
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for c in fx["transcripts"]:
            path = os.path.join(tmp, "tr-" + c["name"].replace(" ", "_") + ".jsonl")
            write(path, "".join((ln if isinstance(ln, str) else json.dumps(ln, ensure_ascii=False, separators=(",", ":"))) + "\n"
                                for ln in c["lines"]))
            m = cam.transcript_meta(path)
            got = {k: m[k] for k in ("turns", "first_ts", "cwd", "model", "context_used", "cache_hit", "turns_at_boundary")}
            got["compacted"] = m["boundary"] is not None
            self.assertEqual(got, c["meta"], c["name"])
            comp = cam.transcript_composition(path, m, top=c["top"])
            got = {k: comp[k] for k in ("total", "exact", "scaled", "categories", "item_count")}
            got["items"] = [[i["cat"], i["key"], i["name"], i["detail"], i["count"], i["tokens"]] for i in comp["items"]]
            self.assertEqual(got, c["composition"], c["name"])

    def test_windows_parsing_rules(self):
        """Windows 上合并以后的两次 PowerShell 查询怎么解析。"""
        fx = shared("windows_env.json")
        for c in fx["env"]:
            self.assertEqual(self.cam.parse_windows_env(c["output"]), c["expect"], c["name"])
        for c in fx["processes"]:
            self.assertEqual([list(r) for r in self.cam.parse_windows_processes(c["output"])], c["expect"], c["name"])

    def test_find_account(self):
        fx = shared("find_account.json")
        data = {"accounts": fx["accounts"]}
        for c in fx["cases"]:
            if c["expect"] is None:
                with self.assertRaises(self.cam.CamError, msg=c["name"]):
                    self.cam.find_account(data, c["key"])
            else:
                self.assertEqual(self.cam.find_account(data, c["key"])["id"], c["expect"], c["name"])

    def test_rules(self):
        import datetime as dt
        fx = shared("rules.json")
        data = {"accounts": fx["accounts"]}
        for c in fx["validate"]:
            if c["expect"] is None:
                with self.assertRaises(self.cam.CamError, msg=c["name"]):
                    self.cam.validate_rules(data, c["input"])
            else:
                self.assertEqual(self.cam.validate_rules(data, c["input"]), c["expect"], c["name"])
        data["rules"] = fx["match_rules"]
        for c in fx["match"]:
            r = self.cam.match_time_rule(data, dt.datetime.fromisoformat(c["at"]))
            self.assertEqual(r["id"] if r else None, c["expect"], c["name"])

    def test_renewals(self):
        import datetime as dt
        for c in shared("renewals.json")["cases"]:
            data = {"accounts": [{"id": "x", "manual": dict(c["manual"])}]}
            self.cam.roll_renewals(data, dt.date.fromisoformat(c["today"]))
            self.assertEqual(data["accounts"][0]["manual"], c["expect"], c["name"])

    def test_manual(self):
        import copy
        import datetime as dt
        fx = shared("manual.json")
        for c in fx["parse_day"]:
            d = self.cam.parse_day(c["input"])
            self.assertEqual(d.isoformat() if d else None, c["expect"], c["name"])
        for c in fx["apply"]:
            acc = copy.deepcopy(fx["account"])
            if c["expect"] is None:
                with self.assertRaises(self.cam.CamError, msg=c["name"]):
                    self.cam.apply_manual(acc, c["fields"])
                self.assertEqual(acc, fx["account"], c["name"] + "：出错时不应改动账号")
            else:
                self.cam.apply_manual(acc, c["fields"])
                self.assertEqual(acc, c["expect"], c["name"])
        for c in fx["days_left"]:
            got = self.cam.days_left(c["account"], dt.date.fromisoformat(c["today"]))
            self.assertEqual(got, c["expect"], c["name"])

    def test_usage_quick(self):
        fx = shared("usage_quick.json")
        for c in fx["due"]:
            got = self.cam.usage_quick_due(c["sessions"], c["fetched"], c["checked"], c["failed"], c["resets"], c["now"])
            self.assertIs(got, c["expect"], c["name"])
        for c in fx["registry"]:
            self.assertEqual(self.cam.quick_registry_entry(c["file"], c["mtime"]), c["expect"], c["name"])

    def test_usage(self):
        fx = shared("usage.json")
        for c in fx["parse"]:
            self.assertEqual(self.cam.parse_usage_body(c["body"], c["source"]), c["expect"], c["name"])
        for c in fx["cost"]:
            got = self.cam.message_cost(c["model"], c["usage"])
            if c["expect"] is None:
                self.assertIsNone(got, c["name"])
            else:
                self.assertAlmostEqual(got, c["expect"], places=9, msg=c["name"])



class KeychainTest(unittest.TestCase):
    """钥匙串只在 macOS 上用，这里伪造 security 命令：卡住超时、命令不存在时不能直接抛 Python 异常。"""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, HERE)
        import cam
        cls.cam = cam

    def fake_security(self, *results):
        """每次调用依次取 results 里的一项：(返回码, 输出) 或要抛出的异常。"""
        it = iter(results)

        def run(cmd, **kw):
            r = next(it)
            if isinstance(r, BaseException):
                raise r
            return subprocess.CompletedProcess(cmd, r[0], r[1], "")
        return mock.patch.object(self.cam.subprocess, "run", run)

    def test_read(self):
        timeout = subprocess.TimeoutExpired("security", 15)
        with self.fake_security((44, ""), timeout):  # 按用户名查不到，退一步查时卡住
            self.assertIsNone(self.cam.keychain_read())
        with self.fake_security(OSError("security not found")):
            self.assertIsNone(self.cam.keychain_read())
        with self.fake_security((44, ""), (0, '{"claudeAiOauth": {}}\n')):
            self.assertEqual(self.cam.keychain_read(), {"claudeAiOauth": {}})

    def test_write_and_delete(self):
        timeout = subprocess.TimeoutExpired("security", 15)
        with self.fake_security(timeout), self.assertRaises(self.cam.CamError):
            self.cam.keychain_write({"claudeAiOauth": {}})
        with self.fake_security((44, ""), timeout), self.assertRaises(self.cam.CamError):
            self.cam.keychain_delete()
        with self.fake_security(OSError("security not found")), self.assertRaises(self.cam.CamError):
            self.cam.keychain_delete()


ROOT = os.path.dirname(HERE)
OFFLINE = "http://127.0.0.1:9"  # 没有服务的端口：cam doctor 的联网检测马上失败，不访问外网


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def menu_arg(path):
    """菜单栏插件把路径写进 bash= / param1= 时会把反斜杠写成两个（Windows 路径才有）。"""
    return path.replace("\\", "\\\\")


class FakeReg:
    """测试用的假注册表（winreg）：{(根, 键路径小写): {名字: (值, 类型)}}，名字不分大小写，和真的一样。"""

    def __init__(self):
        self.keys = {}

    def put(self, root, path, name, value, kind=1):
        self.keys.setdefault((root, path.lower()), {})[name] = (value, kind)

    def values(self, root, path):
        return dict(self.keys.get((root, path.lower()), {}))

    def module(self):
        reg = self
        m = types.ModuleType("winreg")
        m.HKEY_CURRENT_USER, m.HKEY_LOCAL_MACHINE = "HKCU", "HKLM"
        m.KEY_READ, m.KEY_SET_VALUE = 1, 2
        m.REG_SZ, m.REG_EXPAND_SZ = 1, 2

        class Key:
            def __init__(self, k):
                self.k = k

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def find(d, name):
            return next((n for n in d if n.lower() == name.lower()), None)

        def OpenKey(root, path, reserved=0, access=1):
            if (root, path.lower()) not in reg.keys:
                raise FileNotFoundError(2, "找不到键")
            return Key((root, path.lower()))

        def EnumValue(key, i):
            items = list(reg.keys[key.k].items())
            if i >= len(items):
                raise OSError(259, "没有了")
            name, (v, kind) = items[i]
            return name, v, kind

        def QueryValueEx(key, name):
            d = reg.keys[key.k]
            n = find(d, name)
            if n is None:
                raise FileNotFoundError(2, "找不到值")
            return d[n]

        def SetValueEx(key, name, reserved, kind, value):
            d = reg.keys[key.k]
            d[find(d, name) or name] = (value, kind)

        def DeleteValue(key, name):
            d = reg.keys[key.k]
            n = find(d, name)
            if n is None:
                raise FileNotFoundError(2, "找不到值")
            del d[n]
        m.OpenKey, m.EnumValue, m.QueryValueEx, m.SetValueEx, m.DeleteValue = OpenKey, EnumValue, QueryValueEx, SetValueEx, DeleteValue
        return m


def _rb(path):
    with open(path, "rb") as f:
        return f.read()


def stub(bindir, name, body):
    """在 bindir 里放一个假命令（shell 脚本），放到 PATH 最前面就能顶替真的。"""
    write(os.path.join(bindir, name), "#!/bin/sh\n" + body + "\n")
    os.chmod(os.path.join(bindir, name), 0o755)


class SumsTest(unittest.TestCase):
    """SHA256SUMS：仓库里的清单必须是最新的；cam verify 能查出改过、缺少的文件。"""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, HERE)
        import cam
        cls.cam = cam

    @unittest.skipUnless(shutil.which("git") and os.path.exists(os.path.join(ROOT, ".git")), "不是 git 仓库")
    def test_page_scripts_only_use_constants_they_define(self):
        """面板和菜单栏小卡片的脚本里，全大写的常量（NUM_ICONS.includes(…) 这种）用到的都得定义过。
        小卡片“设置”里有一行把 NUM_ICONS 写成了 NUM_s.iconS：语法没错，node --check 查不出来，Mac 上一点“设置”才报
        “Can't find variable: NUM_s”，卡片整块变成“连不上后端”。"""
        def undefined(html):
            js = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))
            declared = set(re.findall(r"\b(?:const|let|var|function)\s+([A-Za-z_$][\w$]*)", js))
            declared |= {n for group in re.findall(r"\b(?:const|let|var)\s+([^=;]+?)=", js) for n in re.split(r"[,\s{}\[\]]+", group) if n}
            used = set(re.findall(r"(?<![\w$.\"'`/-])([A-Z][A-Z0-9]*(?:_[A-Za-z0-9]+)+)(?=\s*(?:\.[A-Za-z_]|\[|\())", js))
            return sorted(u for u in used if u not in declared), len(used)
        for name in ("panel.html", "mini.html"):
            missing, used = undefined(self.cam.panel_html(name))
            self.assertGreater(used, 3, name)  # 真的查到了东西
            self.assertEqual(missing, [], f"{name} 里用了没定义的常量")
        self.assertEqual(undefined("<script>const NUM_ICONS = [1]; f(!NUM_s.iconS.includes(x)); g(NUM_ICONS.includes(x));</script>")[0], ["NUM_s"])

    def test_sums_file_is_current(self):
        r = subprocess.run([sys.executable, os.path.join(HERE, "gen-sums.py"), "--check"], capture_output=True,
                           text=True, encoding="utf-8")
        self.assertEqual(r.returncode, 0, "SHA256SUMS 不是最新的：改完代码后运行 python3 scripts/gen-sums.py 重新生成\n" + r.stderr)

    def test_verify(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        write(os.path.join(tmp, "a.txt"), "甲\n")
        write(os.path.join(tmp, "安装.cmd"), "@echo off\r\n")
        write(os.path.join(tmp, "sub", "b.py"), "print(1)\n")
        lines = [f"{self.cam.file_sha256(os.path.join(tmp, *n.split('/')))}  {n}" for n in ("a.txt", "sub/b.py", "安装.cmd")]
        write(os.path.join(tmp, "SHA256SUMS"), "\n".join(lines) + "\n")
        self.assertEqual(self.cam.verify_sums(tmp), (3, []))
        if shutil.which("sha256sum"):  # 格式和 sha256sum -c 兼容
            self.assertEqual(subprocess.run(["sha256sum", "-c", "--quiet", "SHA256SUMS"], cwd=tmp).returncode, 0)
        write(os.path.join(tmp, "sub", "b.py"), "print(2)\n")
        os.remove(os.path.join(tmp, "a.txt"))
        n, bad = self.cam.verify_sums(tmp)
        self.assertEqual(n, 3)
        self.assertEqual(bad, ["a.txt（缺少这个文件）", "sub/b.py（内容不一致）"])
        # 清单里的路径只能在项目里面
        write(os.path.join(tmp, "SHA256SUMS"), "0" * 64 + "  ../outside\n" + "0" * 64 + "  /etc/passwd\n")
        self.assertEqual(len(self.cam.verify_sums(tmp)[1]), 2)
        os.remove(os.path.join(tmp, "SHA256SUMS"))
        with self.assertRaises(self.cam.CamError):
            self.cam.verify_sums(tmp)
        # cam verify：对不上时退出码 1，列出文件
        write(os.path.join(tmp, "SHA256SUMS"), "\n".join(lines) + "\n")
        out = io.StringIO()
        with mock.patch.object(self.cam, "code_root", lambda: tmp), contextlib.redirect_stdout(out):
            self.assertEqual(self.cam.main(["verify"]), 1)
        self.assertIn("sub/b.py（内容不一致）", out.getvalue())


class UpdateTest(unittest.TestCase):
    """cam update：用临时的 git 仓库（一个裸仓库当 origin，一个开发用的克隆往里推，一个用户的克隆）测检查、快进、拒绝、退回。"""

    @classmethod
    def setUpClass(cls):
        if not shutil.which("git"):
            raise unittest.SkipTest("没有 git")
        sys.path.insert(0, HERE)
        import cam
        cls.cam = cam

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.bindir = os.path.join(self.tmp, "bin")
        self.calls = os.path.join(self.tmp, "systemctl.txt")
        stub(self.bindir, "systemctl", f'echo "$*" >> "{self.calls}"')
        env = {"HOME": os.path.join(self.tmp, "home"), "USERPROFILE": os.path.join(self.tmp, "home"),
               "CAM_HOME": os.path.join(self.tmp, "cam"), "XDG_CONFIG_HOME": os.path.join(self.tmp, "config"),
               "CLAUDE_CONFIG_DIR": os.path.join(self.tmp, "claude"), "CAM_NO_KEYCHAIN": "1", "CAM_NO_NOTIFY": "1",
               "CAM_MENU_NO_NOTIFY": "", "NO_COLOR": "1", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
               "PATH": self.bindir + os.pathsep + os.environ.get("PATH", "")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.makedirs(env["HOME"])
        self.origin = os.path.join(self.tmp, "origin.git")
        self.dev = os.path.join(self.tmp, "dev")
        self.clone = os.path.join(self.tmp, "clone")
        self.git(self.tmp, "init", "-q", "--bare", self.origin)
        self.git(self.origin, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git(self.tmp, "init", "-q", self.dev)
        self.git(self.dev, "checkout", "-q", "-b", "main")
        self.git(self.dev, "remote", "add", "origin", self.origin)
        os.makedirs(os.path.join(self.dev, "scripts"))
        for name in ("cam.py", "cam", "gen-sums.py"):
            shutil.copy(os.path.join(HERE, name), os.path.join(self.dev, "scripts", name))
        self.push("初始版本", {"README.md": "v1\n"})
        self.git(self.tmp, "clone", "-q", self.origin, self.clone)

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def push(self, subject, files, sums=True):
        """在开发用的克隆里改文件、（默认）重新生成 SHA256SUMS、提交并推到 origin。"""
        for name, text in files.items():
            write(os.path.join(self.dev, *name.split("/")), text)
        if sums:
            subprocess.run([sys.executable, os.path.join(self.dev, "scripts", "gen-sums.py")], check=True, capture_output=True)
        self.git(self.dev, "add", "-A")
        self.git(self.dev, "commit", "-q", "-m", subject)
        self.git(self.dev, "push", "-q", "origin", "main")
        return self.git(self.dev, "rev-parse", "HEAD")

    def head(self):
        return self.git(self.clone, "rev-parse", "HEAD")

    def read(self, name):
        with open(os.path.join(self.clone, name), encoding="utf-8") as f:
            return f.read()

    def test_check_lists_new_commits(self):
        res = self.cam.update_check(self.clone)
        self.assertEqual((res["checkout"], res["behind"]), (True, 0))
        self.assertIn("已经是最新版本", res["message"])
        before = self.head()
        self.push("加一个功能", {"README.md": "v2\n"})
        self.push("修一个问题", {"README.md": "v3\n"})
        res = self.cam.update_check(self.clone)
        self.assertEqual(res["behind"], 2)
        self.assertEqual([c["subject"] for c in res["commits"]], ["修一个问题", "加一个功能"])
        self.assertEqual(res["upstream"], "origin/main")
        self.assertEqual(self.head(), before)  # 只看不改
        self.assertEqual(self.read("README.md"), "v1\n")
        saved = self.cam.saved_update_check(self.clone)
        self.assertEqual((saved["behind"], len(saved["commits"])), (2, 2))
        # 自己 git pull 过以后，上次的“有 2 个新改动”不再算数
        self.git(self.clone, "pull", "-q", "--ff-only")
        self.assertEqual(self.cam.saved_update_check(self.clone)["behind"], 0)
        # 另一份代码目录的检查结果不拿来用
        self.assertIsNone(self.cam.saved_update_check(self.dev))

    def test_update_fetch_retries_and_explains(self):
        """检查更新时连代码仓库偶尔失败：网络问题隔几秒重试（一共 3 次，超时的最多 2 次）；要登录的不重试；
        失败的话说清是连不上、超时还是要登录，带上仓库在哪台主机。"""
        cam = self.cam
        calls, sleeps = [], []
        outcomes = []

        def fake_git(root, *args, timeout=30):
            if args[:2] == ("remote", "get-url"):
                return subprocess.CompletedProcess(args, 0, "https://github.com/a2data-cn/claude-account-manager.git\n", "")
            calls.append(args[0])
            o = outcomes.pop(0)
            if o == "timeout":
                raise cam.CamError("git fetch 超过 60 秒没完成，检查网络后重试")
            return subprocess.CompletedProcess(args, 0 if o == "ok" else 128, "", o if o != "ok" else "")

        with mock.patch.object(cam, "git", fake_git), mock.patch.object(cam.time, "sleep", sleeps.append):
            outcomes[:] = ["fatal: unable to access 'https://github.com/x/': Failed to connect to github.com port 443", "ok"]
            self.assertEqual(cam.git_fetch("/r", "origin/main"), 2)  # 第二次就好了
            self.assertEqual(sleeps, [3])
            calls.clear()
            outcomes[:] = ["fatal: unable to access: Could not resolve host: github.com"] * 3
            with self.assertRaises(cam.CamError) as e:
                cam.git_fetch("/r", "origin/main")
            self.assertEqual(len(calls), 3)
            self.assertIn("连不上 github.com（试了 3 次）", str(e.exception))
            calls.clear()
            outcomes[:] = ["timeout", "timeout", "ok"]
            with self.assertRaises(cam.CamError) as e:
                cam.git_fetch("/r", "origin/main")
            self.assertEqual(len(calls), 2)  # 超时的最多试 2 次
            self.assertIn("一直超时", str(e.exception))
            calls.clear()
            outcomes[:] = ["remote: Repository not found.\nfatal: Authentication failed for 'https://github.com/x/'"]
            with self.assertRaises(cam.CamError) as e:
                cam.git_fetch("/r", "origin/main")
            self.assertEqual(len(calls), 1)  # 要登录：重试也没用
            self.assertIn("要登录", str(e.exception))

    def test_update_fast_forwards(self):
        old = self.head()
        new = self.push("加一个功能", {"README.md": "v2\n", "scripts/extra.py": "X = 1\n"})
        # 装了后台服务（install.sh 在 Linux 上装的 cam-serve）的话，更新后重启它
        write(self.cam.serve_unit_file(), "[Service]\n")
        res = self.cam.apply_update(self.clone)
        self.assertTrue(res["updated"])
        self.assertEqual((res["old"], res["new"], self.head()), (old, new, new))
        self.assertEqual(self.read("README.md"), "v2\n")
        self.assertEqual([c["subject"] for c in res["commits"]], ["加一个功能"])
        if sys.platform.startswith("linux"):
            with open(self.calls) as f:
                self.assertEqual(f.read().splitlines(), ["--user is-active --quiet cam-serve.service",
                                                         "--user try-restart cam-serve.service"])
            self.assertIn("已重启后台的 cam serve 服务", res["restart"])
        self.assertEqual(self.cam.saved_update_check(self.clone)["behind"], 0)
        again = self.cam.apply_update(self.clone)
        self.assertFalse(again["updated"])
        self.assertIn("已经是最新版本", again["message"])
        # 命令行：--check --json 给脚本用
        out = io.StringIO()
        with mock.patch.object(self.cam, "code_root", lambda: self.clone), contextlib.redirect_stdout(out):
            self.assertEqual(self.cam.main(["update", "--check", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["behind"], 0)

    def test_dirty_tree_refused(self):
        old = self.head()
        self.push("加一个功能", {"README.md": "v2\n"})
        write(os.path.join(self.clone, "README.md"), "我自己改的\n")
        with self.assertRaises(self.cam.CamError) as ctx:
            self.cam.apply_update(self.clone)
        self.assertIn("README.md", str(ctx.exception))
        self.assertIn("什么都没改", str(ctx.exception))
        self.assertEqual(self.head(), old)
        self.assertEqual(self.read("README.md"), "我自己改的\n")
        # 新建的文件不算改动，也不会被动到
        self.git(self.clone, "checkout", "-q", "README.md")
        write(os.path.join(self.clone, "notes.txt"), "笔记\n")
        self.assertTrue(self.cam.apply_update(self.clone)["updated"])
        self.assertEqual(self.read("notes.txt"), "笔记\n")

    def test_failed_self_check_rolls_back(self):
        old = self.head()
        cam_py = os.path.join(self.dev, "scripts", "cam.py")
        with open(cam_py, encoding="utf-8") as f:
            good = f.read()
        cases = [
            ({"scripts/cam.py": good + "\ndef broken(:\n"}, True, "编译不过"),
            ({"scripts/cam.py": good.replace('\nif __name__ == "__main__":', '\nraise RuntimeError("坏了")\n\nif __name__ == "__main__":')},
             True, "坏了"),
            ({"README.md": "忘了重新生成校验清单\n"}, False, "README.md（内容不一致）"),
        ]
        for files, sums, reason in cases:
            self.push("有问题的版本", files, sums=sums)
            with self.assertRaises(self.cam.CamError) as ctx:
                self.cam.apply_update(self.clone)
            self.assertIn("更新后自检没过，已经退回原来的版本", str(ctx.exception))
            self.assertIn(reason, str(ctx.exception))
            self.assertEqual(self.head(), old)
            self.assertEqual(self.git(self.clone, "status", "--porcelain"), "")
            saved = self.cam.saved_update_check(self.clone)
            self.assertIn(reason, saved["failed"])
            self.assertGreater(saved["behind"], 0)
            self.push("修好了", {"scripts/cam.py": good, "README.md": "v1\n"})
        self.assertTrue(self.cam.apply_update(self.clone)["updated"])

    def test_not_a_checkout(self):
        plain = os.path.join(self.tmp, "download")
        shutil.copytree(os.path.join(self.clone, "scripts"), os.path.join(plain, "scripts"))
        res = self.cam.update_check(plain)
        self.assertFalse(res["checkout"])
        self.assertIn("安装脚本", res["message"])
        with self.assertRaises(self.cam.CamError) as ctx:
            self.cam.apply_update(plain)
        self.assertIn("不是用 git 下载的", str(ctx.exception))
        with mock.patch.object(self.cam, "code_root", lambda: plain), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.cam.main(["update", "--check"]), 1)

    def test_mini_page_and_open_panel(self):
        # 菜单栏小工具点开的卡片小面板：/mini 不用令牌（和 / 一样），接口要令牌；"打开管理面板"在本机浏览器里打开
        store = self.cam.Store()
        token = self.cam.server_token(store)
        srv = self.cam.ThreadingServer(("127.0.0.1", 0), self.cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        port = srv.server_address[1]
        with opener.open(f"http://127.0.0.1:{port}/mini") as r:
            html = r.read().decode()
        self.assertEqual(r.status, 200)
        self.assertIn("Claude 账号", html)
        self.assertIn("/api/open-panel", html)
        self.assertIn("点一下打开", html)  # 桌面号也是一张卡，点一下先问一句再开；网页号不进卡片
        self.assertIn("/api/usage-samples", html)  # 7 天额度的节奏小线
        self.assertIn('role="tablist"', html)  # 额度 / 用量两个页签；用量页用管理面板同一个接口
        self.assertIn("/api/local-usage?range=", html)
        self.assertIn('"open-now"', html)
        self.assertIn("网页号、API 号在管理面板里", html)
        # /api/state 带正在跑的会话数（红绿灯用），数进程表的结果缓存 20 秒
        self.cam._SESSION_CACHE[0] = 0.0
        with mock.patch.object(self.cam, "running_claude_processes", return_value=[(1, "claude"), (2, "claude")]):
            self.assertEqual(self.cam.session_count(), 2)
        with mock.patch.object(self.cam, "running_claude_processes", return_value=[]):
            self.assertEqual(self.cam.session_count(), 2)  # 还在缓存期
            self.assertEqual(self.cam.session_count(max_age=0), 0)
        # 缓存过期了先把上次的数给出去、后台重数：/api/state 不等 ps（点开卡片小面板第一下不卡）
        def slow_ps():
            time.sleep(0.2)
            return []
        with mock.patch.object(self.cam, "running_claude_processes", side_effect=slow_ps):
            self.cam._SESSION_CACHE[:] = [time.monotonic() - 100, 5]
            self.assertEqual(self.cam.session_count(), 5)
            self.assertEqual(self.cam.session_count(), 5)  # 后台还在数：接着给旧数，不再起线程
            for _ in range(500):
                if self.cam._SESSION_CACHE[1] == 0:
                    break
                time.sleep(0.01)
            self.assertEqual(self.cam.session_count(), 0)
        with mock.patch.object(self.cam, "running_claude_processes", return_value=[]):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/state", headers={"Authorization": "Bearer " + token})
            with opener.open(req) as r:
                st = json.load(r)
            self.assertEqual(st["sessions"], {"count": 0, "busy": False, "answering": 0, "waiting": 0, "text": ""})
            self.assertEqual(st["code_stamp"], self.cam.CODE_STAMP)  # 插件据此判断后台 cam serve 是不是旧代码
            self.assertFalse(self.cam.serve_outdated(port, token))
            self.assertFalse(self.cam.serve_outdated(1, token))  # 连不上不算旧
            # 和磁盘上现在的代码比，不和问的这个进程启动时的比（常驻的菜单栏插件记的可能是旧时间）
            with mock.patch.object(self.cam, "code_stamp_now", return_value="99999999999"):
                self.assertTrue(self.cam.serve_outdated(port, token))  # 磁盘上的代码比它新
            with mock.patch.object(self.cam, "code_stamp_now", return_value=None):
                self.assertFalse(self.cam.serve_outdated(port, token))  # 正在被替换：这一轮不算
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/menubar", headers={"Authorization": "Bearer " + token})
            with opener.open(req) as r:
                # 没选过：菜单栏默认信号格；Windows 上是托盘，默认数字方块
                self.assertEqual(json.load(r)["icon"], "badge" if os.name == "nt" else "bars")
        self.assertTrue(self.cam.mini_available(port, token))
        self.assertFalse(self.cam.mini_available(1, token))  # 没人听的端口
        opened = []
        with mock.patch.object(self.cam, "open_in_browser", opened.append):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/open-panel", method="POST", data=b"{}",
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            with opener.open(req) as r:
                body = json.loads(r.read().decode())
        self.assertEqual(opened, [f"http://127.0.0.1:{port}/?t={token}"])  # 用的就是这个在跑的面板，不另起
        self.assertEqual(body["url"], opened[0])
        # 在小面板“用量”页签里点：打开到管理面板的“用量”页；不认识的页签名不带
        for sent, tail in (({"tab": "usage"}, "#usage"), ({"tab": "../x"}, ""), (["usage"], "")):
            with mock.patch.object(self.cam, "open_in_browser", opened.append):
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/open-panel", method="POST", data=json.dumps(sent).encode(),
                                             headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
                with opener.open(req) as r:
                    self.assertEqual(json.loads(r.read().decode())["url"], f"http://127.0.0.1:{port}/?t={token}{tail}")
        self.assertEqual(opened[-1], f"http://127.0.0.1:{port}/?t={token}")
        self.assertEqual((self.cam.ensure_panel(store, port)), (port, token))
        # 旧代码的 cam serve：按进程表里“cam.py serve --port 这个端口”的命令行找到它才结束它（心跳文件里的 pid 不可靠：
        # 只有拿到后台锁的 serve 才写，流式模式的菜单栏插件拿着锁时它一次都没写过）；别的端口的 cam serve、不是 cam serve、桌面版的服务都不动
        self.assertEqual(self.cam.serve_port_of("python3 /a b/scripts/cam.py serve"), 8787)
        self.assertEqual(self.cam.serve_port_of('"C:\\py\\python.exe" "C:\\cam\\scripts\\cam.py" serve --port 8790'), 8790)
        write(os.path.join(store.root, self.cam.SERVE_STATE), json.dumps({"pid": 4242}))
        killed = []
        table = [(4242, "python3 cam.py serve --port 9999"), (4243, f"python3 cam.py serve --port {port}"), (4244, "python3 other.py")]
        with mock.patch.object(self.cam, "process_table", return_value=table), \
             mock.patch.object(self.cam.os, "kill", lambda pid, sig: killed.append((pid, sig))), \
             mock.patch.object(self.cam, "port_free", return_value=True):
            self.assertEqual(self.cam.serve_pid_on(port), 4243)
            self.assertIsNone(self.cam.serve_pid_on(1))
            self.assertTrue(self.cam.restart_stale_serve(store, port, token))
        self.assertEqual(killed, [(4243, signal.SIGTERM)])  # 心跳里记的 4242 是别的端口的，不动
        with mock.patch.object(self.cam, "process_table", return_value=[(4242, "python3 other.py")]), \
             mock.patch.object(self.cam.os, "kill", lambda pid, sig: killed.append((pid, sig))):
            self.assertFalse(self.cam.restart_stale_serve(store, port, token))
        self.assertFalse(self.cam.restart_stale_serve(store, 1, token))  # 没人听的端口
        self.assertEqual(len(killed), 1)
        # 卡片要的面板（need_mini）：在跑的面板没有 /mini 页（桌面版的服务）就跳过它找下一个端口
        self.assertEqual(self.cam.ensure_panel(store, port, need_mini=True), (port, token))
        with mock.patch.object(self.cam, "mini_available", return_value=False), \
             mock.patch.object(self.cam, "port_free", return_value=False):
            with self.assertRaises(self.cam.CamError):
                self.cam.ensure_panel(store, port, need_mini=True)
        # 体检的“面板”一行：只问本机端口、不起新的；旧代码的 cam serve 说怎么重启；桌面版的服务说卡片会另开一个；不认令牌的提醒
        texts = lambda items: [(i["level"], i["text"]) for i in items]
        self.assertEqual(texts(self.cam.panel_items(store, first=port)), [("ok", f"面板：cam serve 在 {port} 端口，卡片小面板可用")])
        with mock.patch.object(self.cam, "serve_outdated", return_value=True):
            items = self.cam.panel_items(store, first=port)
        self.assertEqual(texts(items), [("warn", f"后台的 cam serve（{port} 端口）跑的还是旧代码：更新代码后它没重启")])
        self.assertIn("pkill -f 'cam.py serve'", items[0]["advice"])
        with mock.patch.object(self.cam, "mini_available", return_value=False):
            self.assertEqual(texts(self.cam.panel_items(store, first=port)),
                             [("ok", f"面板：桌面版的服务在 {port} 端口（菜单栏 / 托盘的卡片会在下一个端口另开一个 cam serve）")])
        with mock.patch.object(self.cam, "panel_running", return_value=False):
            self.assertEqual(texts(self.cam.panel_items(store, first=port)), [("warn", f"本机 {port} 端口上有个面板，但不认这台电脑的访问令牌")])
        self.assertEqual(self.cam.panel_items(store, first=1), [])  # 没人听

    def test_http_api_and_menu(self):
        store = self.cam.Store()
        token = self.cam.server_token(store)
        srv = self.cam.ThreadingServer(("127.0.0.1", 0), self.cam.make_handler(store, token))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method, path, tok=token):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}", method=method,
                                         headers={"Authorization": f"Bearer {tok}"})
            try:
                with opener.open(req) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.loads(e.read().decode())

        sys.path.insert(0, os.path.join(ROOT, "extras", "swiftbar"))
        import cam_menu
        told = []

        def menu():
            lines = []
            cam_menu.render(store, {}, out=lines.append)
            return [l for l in lines if "检查更新" in l or "更新（" in l]

        with mock.patch.object(self.cam, "code_root", lambda: self.clone), \
                mock.patch.object(cam_menu, "notify", lambda title, body: told.append((title, body))):
            self.assertEqual(call("GET", "/api/update?saved=1", tok="wrong")[0], 401)
            self.assertEqual(call("GET", "/api/update?saved=1"), (200, {"checked_at": None, "version": self.cam.VERSION}))
            self.assertEqual(len(menu()), 1)  # 只有“检查更新”
            self.push("加一个功能", {"README.md": "v2\n"})
            st, res = call("GET", "/api/update")
            self.assertEqual((st, res["behind"], res["commits"][0]["subject"]), (200, 1, "加一个功能"))
            self.assertEqual(call("GET", "/api/update?saved=1")[1]["behind"], 1)
            self.assertIn("更新（1 个新改动）", menu()[0])
            self.assertIn('param2="update"', menu()[0])
            self.push("再加一个", {"README.md": "v3\n"})
            self.assertEqual(cam_menu.check_update_from_menu(), 0)
            self.assertEqual(told[-1][0], "有 2 个新改动")
            self.assertIn("再加一个", told[-1][1])
            self.assertEqual(cam_menu.update_from_menu(), 0)
            self.assertEqual(told[-1][0], "已更新")
            self.assertEqual(self.read("README.md"), "v3\n")
            self.assertEqual(len(menu()), 1)
            self.push("第三个", {"README.md": "v4\n"})
            write(os.path.join(self.clone, "README.md"), "改过\n")
            st, res = call("POST", "/api/update")
            self.assertEqual(st, 400)
            self.assertIn("什么都没改", res["error"])
            self.git(self.clone, "checkout", "-q", "README.md")
            write(self.cam.serve_unit_file(), "[Service]\n")
            st, res = call("POST", "/api/update")
            self.assertEqual((st, res["updated"]), (200, True))
            self.assertFalse(res["restarting"])  # 换的是别处的代码，处理请求的这个服务自己的代码没变，不用重启
            self.assertEqual(self.read("README.md"), "v4\n")
        if sys.platform.startswith("linux"):
            # 面板里点的更新，处理请求的不是 systemd 里那个后台服务：先回复页面，一秒后再让 systemd 重启它
            self.assertIn("后台的 cam serve 服务马上重启，开着的页面几秒后自动刷新", res["restart"])
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and "--user --no-block try-restart cam-serve.service" not in self._calls():
                time.sleep(0.1)
            self.assertEqual(self._calls(), ["--user is-active --quiet cam-serve.service",
                                             "--user show -p MainPID --value cam-serve.service",
                                             "--user --no-block try-restart cam-serve.service"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "systemd 只在 Linux 上")
    def test_panel_update_handled_by_the_service_itself_lets_it_restart_on_its_own(self):
        # 处理请求的就是 systemd 里那个服务：它看到代码换了会自己用新代码重启（watch_code），不用 systemd 再重启一次
        stub(self.bindir, "systemctl", f'echo "$*" >> "{self.calls}"; [ "$2" = show ] && echo {os.getpid()}; exit 0')
        self.assertEqual(self.cam.restart_serve_service(later=True), "后台的 cam serve 服务几秒内自己用新版本重启，页面跟着自动刷新")
        time.sleep(1.5)
        self.assertEqual(self._calls(), ["--user is-active --quiet cam-serve.service", "--user show -p MainPID --value cam-serve.service"])
        with mock.patch.dict(os.environ, {"CAM_NO_CODE_WATCH": "1"}), mock.patch.object(self.cam.threading, "Timer") as timer:
            self.assertEqual(self.cam.restart_serve_service(later=True), "后台的 cam serve 服务马上重启，开着的页面几秒后自动刷新")
        self.assertTrue(timer.called)  # 自己不会换新代码（关掉了）：还是请 systemd 重启
        self.assertEqual(self.cam.restart_serve_service(), "已重启后台的 cam serve 服务")  # 命令行的 cam update：直接重启

    def _calls(self):
        try:
            with open(self.calls) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []


class ServeRestartTest(unittest.TestCase):
    """代码换了新版本：后台的 cam serve 用新代码重启自己（watch_code），页面据 code_stamp 整页刷新；cam panel 换掉旧代码的 serve。"""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, HERE)
        import cam
        cls.cam = cam

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        env = {"HOME": home, "USERPROFILE": home, "CAM_HOME": os.path.join(self.tmp, "cam"),
               "CLAUDE_CONFIG_DIR": os.path.join(self.tmp, "claude"), "XDG_CONFIG_HOME": os.path.join(self.tmp, "config"),
               "CAM_NO_KEYCHAIN": "1", "CAM_NO_NOTIFY": "1", "CAM_NO_BG_CHECK": "1", "NO_COLOR": "1"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CAM_NO_CODE_WATCH", None)

    def watch(self, stamps, running=(), problems=(), rounds=20):
        """按给定的修改时间序列跑 watch_code，返回 (有没有重启, 看了几次时间, 打到 stderr 的)。"""
        restarted, seen = [], []
        stamps = list(stamps)

        def stamp():
            seen.append(1)
            return stamps.pop(0) if stamps else stamp.last
        stamp.last = stamps[-1]
        err = io.StringIO()
        with mock.patch.object(self.cam, "code_stamp_now", stamp), \
                mock.patch.object(self.cam, "update_running", side_effect=list(running) or None, return_value=False), \
                mock.patch.object(self.cam, "new_code_problem", side_effect=list(problems) or None, return_value=None), \
                mock.patch("sys.stderr", err), mock.patch("sys.stdout", io.StringIO()):
            r = self.cam.watch_code(lambda: restarted.append(1), interval=0, rounds=rounds)
        self.assertEqual(r, bool(restarted))
        return r, len(seen), err.getvalue()

    def test_watch_code_restarts_only_on_a_settled_new_version_that_starts(self):
        cam = self.cam
        self.assertEqual(self.watch([cam.CODE_STAMP], rounds=5)[:2], (False, 5))  # 没换：一直不动
        # 文件暂时不在（git 正在替换）不算；看到新时间先等一轮，确认没在写了再重启
        self.assertEqual(self.watch([cam.CODE_STAMP, None, "9", "9"])[:2], (True, 4))
        # 更新正在进行（拿着 update.lock，自检没过会退回）：等它做完
        self.assertEqual(self.watch(["9", "9", "9"], running=[True, False])[:2], (True, 3))
        # 新代码起不来：不重启，接着用现在的，说一声；同一个版本不再试，文件再变才再试
        r, n, err = self.watch(["9", "9", "9", "9", "10", "10"], problems=["boom", None])
        self.assertEqual((r, n), (True, 6))
        self.assertIn("新代码起不来", err)
        self.assertIn("boom", err)

    def test_code_stamp_covers_modules_and_pages_and_new_code_check(self):
        cam = self.cam
        files = [os.path.join(self.tmp, n) for n in ("cam.py", "cam_vault.py", "panel.html", "gone.html")]
        for i, path in enumerate(files[:3]):
            write(path, "x")
            os.utime(path, (1000 + i, 1000 + i * 10))
        with mock.patch.object(cam, "code_files", return_value=files):
            self.assertEqual(cam.code_stamp_now(), "1020")  # 面板页面最新：页面换了也算代码换了
            os.utime(files[0], (1, 5000))
            self.assertEqual(cam.code_stamp_now(), "5000")
            os.remove(files[0])
            self.assertIsNone(cam.code_stamp_now())  # cam.py 暂时不在：这一轮不算
        real = cam.code_files()
        self.assertEqual(real[0], os.path.realpath(cam.__file__))
        self.assertIn(os.path.join(HERE, "cam_vault.py"), real)
        self.assertTrue(any(p.endswith("panel.html") and os.path.exists(p) for p in real))
        self.assertEqual(cam.CODE_STAMP, cam.code_stamp_now())  # 测试跑的时候代码没动
        self.assertIsNone(cam.new_code_problem())  # 现在的代码起得来
        # 更新正在进行：update.lock 被拿着
        self.assertFalse(cam.update_running())
        lock = cam.FileLock(os.path.join(cam.cam_home(), "update.lock"))
        self.assertTrue(lock.try_acquire())
        try:
            self.assertTrue(cam.update_running())
        finally:
            lock.release()
        self.assertFalse(cam.update_running())

    def test_serve_busy_waits_for_requests_in_flight(self):
        busy = self.cam.ServeBusy()
        self.assertTrue(busy.wait_idle(0))
        go = threading.Event()

        def work():
            with busy.hold():
                go.wait(5)
        t = threading.Thread(target=work)
        t.start()
        while busy.n == 0:
            time.sleep(0.01)
        self.assertFalse(busy.wait_idle(0.05))  # 手上还有一个
        go.set()
        self.assertTrue(busy.wait_idle(5))
        t.join()
        # 要换新代码了：不再开始新的活（新请求、后台下一轮都等着进程被换掉），手上的做完就换
        go.clear()
        t = threading.Thread(target=work, daemon=True)
        t.start()
        while busy.n == 0:
            time.sleep(0.01)
        self.assertFalse(busy.close(0.05))
        late = threading.Thread(target=work, daemon=True)
        late.start()
        go.set()
        self.assertTrue(busy.close(5))
        t.join(5)
        time.sleep(0.05)
        self.assertEqual(busy.n, 0)  # 后来的那个没开始
        self.assertTrue(late.is_alive())

    def test_relaunch_uses_same_command_line(self):
        cam = self.cam
        script = os.path.abspath(cam.__file__)
        with mock.patch.object(sys, "argv", ["scripts/cam.py", "serve", "--port", "8790"]), \
                mock.patch.object(sys, "orig_argv", ["python3", "-X", "utf8", "scripts/cam.py", "serve", "--port", "8790"], create=True):
            args = cam.serve_relaunch_args()
            self.assertEqual(args, [sys.executable, "-X", "utf8", script, "serve", "--port", "8790"])  # 解释器选项带上，脚本用绝对路径
            # macOS / Linux：exec 换掉自己（进程号不变）
            execd = []
            with mock.patch.object(cam, "IS_WIN", False), \
                    mock.patch.object(cam.os, "execv", lambda exe, a: (execd.append((exe, a)), sys.exit(0))):
                with self.assertRaises(SystemExit):
                    cam.relaunch_serve()
            self.assertEqual(execd, [(sys.executable, args)])
            # Windows：起一个新的再退出自己；后台起的（没有终端）不给它开窗口
            spawned = []
            with mock.patch.object(cam, "IS_WIN", True), mock.patch("sys.stdout", io.StringIO()), \
                    mock.patch.object(cam.subprocess, "Popen", lambda a, **kw: spawned.append((a, kw))), \
                    mock.patch.object(cam.os, "_exit", lambda code: sys.exit(code)):
                with self.assertRaises(SystemExit):
                    cam.relaunch_serve()
            self.assertEqual(spawned[0][0], args)
            self.assertEqual(spawned[0][1]["creationflags"], cam.BG_FLAGS)
            self.assertEqual(spawned[0][1]["stdout"], subprocess.DEVNULL)
        with mock.patch.object(sys, "argv", ["cam.py", "serve"]), mock.patch.object(sys, "orig_argv", [], create=True):
            self.assertEqual(cam.serve_relaunch_args(), [sys.executable, script, "serve"])  # Python 3.8 / 3.9 没有 orig_argv

    def test_open_panel_replaces_a_serve_running_old_code(self):
        cam = self.cam
        store = cam.Store()
        token = cam.server_token(store)
        spawned = []
        with mock.patch.object(cam, "panel_running", return_value=True), \
                mock.patch.object(cam, "serve_outdated", return_value=True), \
                mock.patch.object(cam, "restart_stale_serve", return_value=True) as rs, \
                mock.patch.object(cam, "port_free", return_value=True), \
                mock.patch.object(cam.time, "sleep", lambda s: None), \
                mock.patch.object(cam.subprocess, "Popen", lambda a, **kw: spawned.append(a)):
            self.assertEqual(cam.ensure_panel(store, 8787), (8787, token))
        self.assertTrue(rs.called)
        self.assertEqual(spawned[0][-3:], ["serve", "--port", "8787"])  # 结束了旧的，在同一个端口起新的
        with mock.patch.object(cam, "panel_running", return_value=True), \
                mock.patch.object(cam, "serve_outdated", return_value=True), \
                mock.patch.object(cam, "restart_stale_serve", return_value=False), \
                mock.patch.object(cam, "mini_available", return_value=True), \
                mock.patch.object(cam.subprocess, "Popen", lambda a, **kw: spawned.append(a)):
            self.assertEqual(cam.ensure_panel(store, 8787, need_mini=True), (8787, token))  # 结束不了（找不到进程）：先用着它
        self.assertEqual(len(spawned), 1)

    def test_slow_panel_is_not_taken_for_gone(self):
        # 电脑刚睡醒、面板正忙，2 秒内没答上：不能当成没在跑，在旁边端口再起一个 cam serve（两个一起跑）；多等一会儿再问
        cam = self.cam
        store = cam.Store()
        token = cam.server_token(store)

        class Slow(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(2.5)
                ok = self.headers.get("Authorization") == f"Bearer {token}"
                body = json.dumps({} if ok else {"error": "需要访问令牌"}).encode()
                try:
                    self.send_response(200 if ok else 401)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:  # 问的那边 2 秒就不等了
                    pass

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        spawned = []
        with mock.patch.object(cam.subprocess, "Popen", lambda a, **kw: spawned.append(a)):
            self.assertEqual(cam.ensure_panel(store, port), (port, token))
        self.assertEqual(spawned, [])
        self.assertFalse(os.path.exists(os.path.join(store.root, cam.BG_LOG)))  # 没起新的，也就不记“起了一个”

    def test_background_log(self):
        # 后台进程（菜单栏插件、托盘、cam serve）没料到的出错记一行：多行折成一行、去掉像密钥的、太大只留后一半；体检提最近 3 天的
        cam = self.cam
        store = cam.Store()
        os.makedirs(store.root, exist_ok=True)
        path = os.path.join(store.root, cam.BG_LOG)
        try:
            {}["x"]
        except KeyError:
            brief = cam.exc_brief()
        self.assertTrue(brief.startswith("KeyError: 'x'（test_cam.py:"), brief)
        cam.bg_log(store, "菜单栏插件", "出错\n  http://127.0.0.1:8787/mini?t=abcDEF_1 Bearer abc.def sk-ant-oat01-Zz9\n")
        cam.bg_log(store.root, "面板", "起了一个 cam serve", level="info")
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].endswith("error [菜单栏插件] 出错 | http://127.0.0.1:8787/mini?t=… Bearer … sk-ant-…"), lines[0])
        for secret in ("abcDEF_1", "abc.def", "Zz9"):
            self.assertNotIn(secret, lines[0])
        if os.name != "nt":
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        recent = cam.bg_log_recent(store)
        self.assertEqual([(w, m[:2]) for _, w, m in recent], [("菜单栏插件", "出错")])  # info 级别的不算出错
        with open(path, "a", encoding="utf-8") as f:
            f.write("2020-01-01T00:00:00+00:00 error [cam serve] 很久以前的\n不认识的一行\n")
        self.assertEqual(len(cam.bg_log_recent(store)), 1)
        _, _, items = cam.background_status(store, store.load())
        warn = [i for i in items if "没料到的错" in i["text"]]
        self.assertEqual(len(warn), 1)
        self.assertEqual(warn[0]["level"], "warn")
        self.assertIn("最近 3 天出过 1 次没料到的错", warn[0]["text"])
        self.assertIn(path, warn[0]["advice"])
        for _ in range(2000):
            cam.bg_log(store, "测试", "x" * 60)
        self.assertLess(os.path.getsize(path), cam.BG_LOG_MAX + 200)
        with open(path, encoding="utf-8") as f:
            self.assertTrue(all(re.match(r"\S+ (error|info) \[", l) for l in f.read().splitlines()))  # 截在整行上
        os.remove(path)
        os.makedirs(path)  # 写不进去（这里是个目录）：不报错
        cam.bg_log(store, "测试", "写不进去")
        self.assertEqual(cam.bg_log_recent(store), [])

    @unittest.skipIf(os.name == "nt", "TIME_WAIT 挡不挡 bind 是 macOS / Linux 的规矩")
    def test_port_left_by_a_stopped_serve_counts_as_free(self):
        # 结束旧的 cam serve 后，开着的页面连过它留下 TIME_WAIT：端口其实能用（cam serve 带 SO_REUSEADDR 绑），不能当成被占了
        lst = socket.socket()
        lst.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        lst.bind(("127.0.0.1", 0))
        lst.listen(1)
        port = lst.getsockname()[1]
        cli = socket.create_connection(("127.0.0.1", port))
        conn, _ = lst.accept()
        self.assertFalse(self.cam.port_free(port))  # 有人在听：占着
        conn.close()  # 服务端先关：TIME_WAIT 留在服务端这个端口上
        cli.recv(1)
        cli.close()
        lst.close()
        with socket.socket() as plain:
            try:
                plain.bind(("127.0.0.1", port))
                self.skipTest("这台机器上 TIME_WAIT 不挡 bind")
            except OSError:
                pass
        self.assertTrue(self.cam.port_free(port))

    def test_scripts_compile_without_warnings(self):
        # 新版 Python 对旧写法（比如字符串里没转义的反斜杠）给 SyntaxWarning：cam update 自检时会打到终端上，看着像出错
        paths = sorted(glob.glob(os.path.join(HERE, "*.py")) + glob.glob(os.path.join(ROOT, "extras", "swiftbar", "*.py")))
        self.assertIn(os.path.join(HERE, "cam.py"), paths)
        for path in paths:
            with open(path, "rb") as f, warnings.catch_warnings():
                warnings.simplefilter("error")
                compile(f.read(), path, "exec", dont_inherit=True)

    @unittest.skipIf(os.name == "nt", "Windows 上是起一个新进程再退出自己，测试里不好收拾那个进程；那条路上面用假的测过")
    def test_serve_restarts_itself_when_its_code_changes(self):
        # 真起一个 cam serve（用一份拷贝的代码），把面板页面的修改时间往后拨：它几秒内用新代码重启，进程号不变，code_stamp 变成新的
        code = os.path.join(self.tmp, "code")
        os.makedirs(os.path.join(code, "scripts"))
        for path in glob.glob(os.path.join(HERE, "cam*.py")):
            shutil.copy(path, os.path.join(code, "scripts"))
        shutil.copytree(os.path.join(ROOT, "web"), os.path.join(code, "web"))
        port = free_port()
        env = dict(os.environ, CAM_CODE_WATCH_SEC="0.2", HTTPS_PROXY="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9",
                   NO_PROXY="127.0.0.1,localhost", PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        log_path = os.path.join(self.tmp, "serve.log")
        log = open(log_path, "w", encoding="utf-8")
        self.addCleanup(log.close)
        # 用量不用刷（--refresh-every 0）：这里只看代码换了会不会重启
        proc = subprocess.Popen([sys.executable, os.path.join(code, "scripts", "cam.py"), "serve", "--port", str(port), "--refresh-every", "0"],
                                env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.kill)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        last = []  # 最近一次没问到的原因（没等到时报出来）

        def state():
            try:
                with open(os.path.join(os.environ["CAM_HOME"], "server-token")) as f:
                    tok = f.read().strip()
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/state", headers={"Authorization": "Bearer " + tok})
                with opener.open(req, timeout=15) as r:
                    return json.load(r)
            except (OSError, ValueError) as e:
                last[:] = [f"{type(e).__name__}: {e}"]
                return None

        def wait(cond, secs=90):
            deadline = time.monotonic() + secs
            while time.monotonic() < deadline:
                st = state()
                if st and cond(st):
                    return st
                time.sleep(0.1)
            with open(log_path, encoding="utf-8", errors="replace") as f:
                out = "\n".join(line for line in f.read().splitlines() if "?t=" not in line)[-1500:]  # 带令牌的那几行不打
            self.fail(f"等不到 cam serve（退出码 {proc.poll()}，最后一次：{last}）。它打出来的：\n{out}")
        first = wait(lambda st: True)
        self.assertTrue(first["code_watch"])
        new = int(time.time()) + 100
        os.utime(os.path.join(code, "web", "panel.html"), (new, new))
        second = wait(lambda st: st["code_stamp"] != first["code_stamp"])
        self.assertEqual(second["code_stamp"], str(new))
        self.assertIsNone(proc.poll())  # 还是同一个进程（exec 换的代码）


class LauncherTest(unittest.TestCase):
    """cam 命令怎么启动：平常的命令走快入口 cam_run.py（用得上编译好的字节码），serve 和没有快入口时直接运行 cam.py。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_py(self, *args, env=None):
        home = os.path.join(self.tmp, "home")
        os.makedirs(home, exist_ok=True)
        e = dict(os.environ, HOME=home, USERPROFILE=home, PYTHONIOENCODING="utf-8", NO_COLOR="1",
                 CAM_NO_KEYCHAIN="1", CAM_NO_NOTIFY="1", CAM_NO_BG_CHECK="1")
        for k in ("CAM_HOME", "CLAUDE_CONFIG_DIR"):
            e.pop(k, None)
        e.update(env or {})
        r = subprocess.run([sys.executable, *args], env=e, capture_output=True, text=True, encoding="utf-8", timeout=60)
        return r.returncode, r.stdout

    def test_fast_entry_behaves_like_cam_py(self):
        for args in (["--version"], ["list"], ["no-such-command"]):
            plain = self.run_py(os.path.join(HERE, "cam.py"), *args)
            fast = self.run_py(os.path.join(HERE, "cam_run.py"), *args)
            self.assertEqual(fast, plain, args)
        self.assertEqual(self.run_py(os.path.join(HERE, "cam_run.py"), "--version"), (0, self.cam_version() + "\n"))

    def cam_version(self):
        with open(os.path.join(HERE, "cam.py"), encoding="utf-8") as f:
            return re.search(r'^VERSION = "([^"]+)"', f.read(), re.M).group(1)

    def test_import_does_not_load_network_modules(self):
        """cam list、cam hook 这类不联网的命令不该为 ssl、http.client 这些模块花启动时间：用到才加载。"""
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import cam; "
                "print(','.join(m for m in ('ssl', 'http.client', 'urllib.request', 'concurrent.futures', 'http.server') "
                "if m in sys.modules))")
        rc, out = self.run_py("-c", code, HERE)
        self.assertEqual((rc, out.strip()), (0, ""))

    @unittest.skipIf(sys.platform == "win32", "sh 启动器；Windows 用 cam.cmd")
    def test_launcher_picks_the_entry(self):
        d = os.path.join(self.tmp, "scripts")
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(d)
        os.makedirs(bindir)
        shutil.copy(os.path.join(HERE, "cam"), os.path.join(d, "cam"))
        os.chmod(os.path.join(d, "cam"), 0o755)
        for name in ("cam.py", "cam_run.py"):
            write(os.path.join(d, name), f"import sys\nprint({name!r}, *sys.argv[1:])\n")
        os.symlink(sys.executable, os.path.join(bindir, "python3"))
        env = dict(os.environ, PATH=os.pathsep.join([bindir, "/usr/bin", "/bin"]))

        def run(cmd, *args):
            r = subprocess.run([cmd, *args], env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
            return r.stdout.strip()

        cam = os.path.join(d, "cam")
        self.assertEqual(run(cam, "list"), "cam_run.py list")
        self.assertEqual(run(cam), "cam_run.py")
        self.assertEqual(run(cam, "switch", "a b"), "cam_run.py switch a b")
        # serve 直接运行 cam.py：别的地方靠命令行里的 "cam.py serve" 认出后台在跑的面板服务
        self.assertEqual(run(cam, "serve", "--port", "1"), "cam.py serve --port 1")
        # 软链到 PATH 里的目录（install.sh 的装法），相对的软链也认
        link = os.path.join(bindir, "cam")
        os.symlink(cam, link)
        self.assertEqual(run(link, "list"), "cam_run.py list")
        os.remove(link)
        os.symlink(os.path.relpath(cam, bindir), link)
        self.assertEqual(run(link, "serve"), "cam.py serve")
        # 旁边没有 cam_run.py（只更新了一半的旧安装）：照旧运行 cam.py
        os.remove(os.path.join(d, "cam_run.py"))
        self.assertEqual(run(cam, "list"), "cam.py list")

    def test_windows_launcher_mirrors_the_sh_one(self):
        with open(os.path.join(HERE, "cam.cmd"), "rb") as f:
            raw = f.read()
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))  # 全是 CRLF：cmd 读只有 LF 的批处理会出怪错
        text = raw.decode("utf-8")
        self.assertIn('if /i "%~1"=="serve" goto plain', text)
        self.assertIn('if not exist "%~dp0cam_run.py" goto plain', text)
        self.assertEqual(text.count('"%~dp0cam_run.py" %*'), 2)  # python 和 py -3 各一处
        self.assertEqual(text.count('"%~dp0cam.py" %*'), 2)


class ShellScriptTest(unittest.TestCase):
    """shell 脚本要能在 macOS 自带的 bash 3.2 上跑。"""

    def test_no_variable_directly_followed_by_cjk(self):
        # bash 3.2 在 UTF-8 locale 下把紧跟在 $NAME 后面的中文字符的首字节也当成变量名（报 "PY�: unbound variable"），
        # 2026-10-29 install.sh 在 Mac 上就是这样挂的。变量后面紧跟中文或中文标点时写成 ${NAME}
        bad = []
        for dirpath, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "target")]
            for name in files:
                if not name.endswith((".sh", ".command")):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, encoding="utf-8") as f:
                    for n, line in enumerate(f, 1):
                        if line.lstrip().startswith("#"):  # 整行是注释，不会被展开
                            continue
                        if re.search(r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7f]", line):
                            bad.append(f"{os.path.relpath(path, ROOT)}:{n}: {line.strip()}")
        self.assertEqual(bad, [], "变量名后面紧跟中文要写成 ${NAME}，不然 macOS 的 bash 3.2 报 unbound variable")


class CleanupScriptsTest(unittest.TestCase):
    """extras/cleanup 里的独立清理脚本：不运行它们，只查改的时候最容易弄坏的几样。"""

    DIR = os.path.join(ROOT, "extras", "cleanup")

    def _bat(self):
        with open(os.path.join(self.DIR, "clean_claude_win.bat"), "rb") as f:
            return f.read()

    def test_windows_script_is_still_gbk_with_crlf(self):
        # 中文 Windows 的 cmd 按 GBK 读批处理：存成 UTF-8 中文全乱，换行不是 CRLF 时 goto / call 找标签会出错
        raw = self._bat()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "不要带 BOM")
        text = raw.decode("gbk")  # 解不开就是被存成别的编码了
        self.assertIn("清理", text)
        self.assertIn("备份", text)
        self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"), "换行要全是 CRLF")
        self.assertTrue(raw.endswith(b"\r\n"))

    def test_restore_engine_file_is_the_embedded_one(self):
        # .bat 里内嵌一份（编码串），旁边再放一份看得懂的原文：两份要一个字节不差
        m = re.search(rb'set "CL_PS_B64=([A-Za-z0-9+/=]+)"', self._bat())
        self.assertIsNotNone(m, "没找到内嵌的还原程序")
        with open(os.path.join(self.DIR, "clean_claude_win_restore.ps1"), "rb") as f:
            plain = f.read()
        self.assertEqual(base64.b64decode(m.group(1)), plain, "改了还原程序要两处一起改，见 extras/cleanup/README.md")
        self.assertTrue(all(b < 128 for b in plain), "还原程序只用 ASCII：Windows PowerShell 5.1 读不带 BOM 的文件按本地编码读")

    def test_windows_script_reads_block_local_paths_with_delayed_expansion(self):
        # 括号块整块读进来时 %变量% 就展开了：块里才解析出来的路径写成 "%XXX_PATH%" 取到的是空，命令等于没执行
        text = self._bat().decode("gbk")
        for name in ("NPM_PATH", "PNPM_PATH", "YARN_PATH", "BUN_PATH"):
            self.assertNotIn(f'"%{name}%"', text)
            self.assertIn(f'"!{name}!"', text)
        self.assertIn('"!WINGET_PATH!" uninstall --id Anthropic.Claude ', text)

    @unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "要有 bash")
    def test_mac_script_parses(self):
        r = subprocess.run(["bash", "-n", os.path.join(self.DIR, "clean_claude_mac.sh")], capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))


class WorkflowFilesTest(unittest.TestCase):
    """自动测试有两份：GitHub 用 .github/workflows/build.yml（三个系统）；NAS 上的 Gitea 用 .gitea/workflows/build.yml
    （仓库里有这个文件夹，Gitea 就不跑 .github 那份）。NAS 的 runner 只有 Ubuntu。"""

    def _read(self, *parts):
        with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
            return f.read()

    def test_nas_workflow_only_uses_ubuntu_and_runs_the_same_commands(self):
        nas, hub = self._read(".gitea", "workflows", "build.yml"), self._read(".github", "workflows", "build.yml")
        body = "\n".join(line for line in nas.splitlines() if not line.lstrip().startswith("#")).lower()
        # 这一份里出现 macOS / Windows 的任务，到 NAS 上没有机器接，会一直排队
        self.assertEqual(sorted(set(re.findall(r"runs-on:\s*(\S+)", body))), ["ubuntu-latest"])
        for word in ("macos", "windows", "matrix"):
            self.assertNotIn(word, body)
        # 跑测试的命令两份要一样：改了一份要记得改另一份
        for cmd in ("python -m pip install -r scripts/requirements-desktop.txt -r scripts/requirements-vault.txt",
                    'python -m unittest discover -s scripts -p "test_*.py"', "cargo fmt --all --check", "cargo test -p cam-engine",
                    "cargo clippy -p cam-engine --all-targets -- -D warnings -A clippy::too_many_lines", "npm ci", "npm run build"):
            self.assertIn(cmd, nas)
            self.assertIn(cmd, hub)


@unittest.skipIf(os.name == "nt", "install.sh 只用在 macOS / Linux")
class InstallTest(unittest.TestCase):
    """install.sh：临时 HOME，假的 systemctl / claude，不碰真实的家目录和服务。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.bindir = os.path.join(self.tmp, "bin")
        self.plugins = os.path.join(self.tmp, "swiftbar")
        self.calls = os.path.join(self.tmp, "calls.txt")
        os.makedirs(self.home)
        stub(self.bindir, "systemctl", f'echo "systemctl $*" >> "{self.calls}"')
        stub(self.bindir, "claude", 'echo "2.1.0 (Claude Code)"')
        stub(self.bindir, "open", f'echo "open $*" >> "{self.calls}"')
        stub(self.bindir, "defaults", "exit 1")
        os.symlink(sys.executable, os.path.join(self.bindir, "python3"))  # PATH 里不放 Python 所在的目录，免得那里正好有 claude
        self.env = {"HOME": self.home, "SHELL": "/bin/bash", "USER": "tester", "CAM_SWIFTBAR_DIR": self.plugins,
                    "PATH": os.pathsep.join([self.bindir, "/usr/bin", "/bin"]),
                    "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1", "CAM_NO_KEYCHAIN": "1", "CAM_NO_NOTIFY": "1",
                    "CAM_NO_BG_CHECK": "1", "CAM_IP_LOOKUP": "off", "CAM_RDAP_URL": "",
                    "CAM_TEST_LOCALE": "en_US", "CAM_TEST_DNS": "192.168.1.1", "CAM_TEST_PROXY": "",
                    "CAM_TEST_TZ": "America/New_York=US", "CAM_TEST_ROUTE_IF": "", "CAM_TEST_NET": "net-a"}
        for k in ("CAM_API_BASE", "CAM_CLAUDE_WEB_BASE", "CAM_STATUS_URL", "CAM_CF_META_URL", "CAM_IPINFO_URL",
                  "CAM_IPAPI_URL", "CAM_IPAPI_IS_URL", "CAM_CF_TRACE4_URL", "CAM_CF_TRACE6_URL", "CAM_CF_TRACE_URL",
                  "CAM_CLAUDE_RELEASES_URL"):
            self.env[k] = OFFLINE
        self.env["CAM_TOKEN_URLS"] = OFFLINE + "/v1/oauth/token"
        self.env["CAM_STATUS_SUMMARY_URLS"] = OFFLINE + "/summary.json"
        self.env["CAM_TEST_DESKTOP_APPS"] = ""  # 不看本机真装着的 Claude 桌面版
        self.env["CAM_TEST_PROC_ROOT"] = os.path.join(self.tmp, "proc")  # cam doctor 不读本机真实的进程
        os.makedirs(self.env["CAM_TEST_PROC_ROOT"])
        self.rc = os.path.join(self.home, ".bash_profile" if sys.platform == "darwin" else ".bashrc")
        self.link = os.path.join(self.home, ".local", "bin", "cam")
        self.unit = os.path.join(self.home, ".config", "systemd", "user", "cam-serve.service")

    def install(self, *args, answers="", root=ROOT):
        # start_new_session：脱开运行测试的那个终端。安装脚本里要人再确认一次的命令会去接 /dev/tty，测试里不能让它读到真的终端
        r = subprocess.run(["bash", os.path.join(root, "install.sh"), *args], env=self.env, input=answers,
                           capture_output=True, text=True, encoding="utf-8", timeout=120, start_new_session=True)
        return r.returncode, r.stdout + r.stderr

    def calls_made(self):
        try:
            with open(self.calls) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def test_install_twice_then_uninstall(self):
        write(self.rc, "alias ll='ls -l'")  # 最后一行没换行
        write(os.path.join(self.home, ".claude-accounts", "accounts.json"), "{}\n")
        settings = os.path.join(self.home, ".claude", "settings.json")
        write(settings, '{"model": "opus", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]}}\n')
        menu_py = os.path.join(ROOT, "extras", "swiftbar", "cam_menu.py")
        if sys.platform == "darwin":  # 菜单栏插件已经装好：不再跑 SwiftBar 的安装（会用 Homebrew）
            write(os.path.join(self.plugins, "Claude 账号.1m.sh"), f'exec python3 "{menu_py}"\n')
        for i in range(2):
            code, out = self.install("--yes", "--skip-verify")
            self.assertEqual(code, 0, out)
            self.assertEqual(os.readlink(self.link), os.path.join(ROOT, "scripts", "cam"))
            with open(self.rc) as f:
                rc = f.read()
            self.assertTrue(rc.startswith("alias ll='ls -l'\nexport PATH=\"$HOME/.local/bin:$PATH\"  # cam："), rc)
            self.assertEqual(rc.count("install.sh 添加"), 1, rc)
            self.assertIn("安装完成", out)
            self.assertIn("cam login", out)
            self.assertIn("已经装好了：" if i else "末尾加了一行", out)
            # 已经有 Claude 的电脑上问一句“先全部清掉吗”，默认否：--yes 不清
            self.assertIn("先全部清掉吗？（先列出要动什么再问一次；不清就直接回车） → 否", out)
            self.assertIn("没清。以后想清：cam env clean --all", out)
            # Claude Code 钩子默认装上（兜底），第二次不再装；别的设置、别人的钩子不动
            self.assertIn("已经装好了（cam hooks status" if i else "装 Claude Code 钩子吗？ → 是", out)
            with open(settings) as f:
                cfg = json.load(f)
            self.assertEqual(cfg["model"], "opus")
            self.assertEqual(sorted(cfg["hooks"]), sorted(["PermissionRequest", "PostToolUse", "PostToolUseFailure", "PermissionDenied",
                                                           "UserPromptSubmit", "Stop", "SessionEnd"]))
            self.assertEqual(cfg["hooks"]["Stop"][0], {"hooks": [{"type": "command", "command": "say done"}]})
            self.assertEqual(len(cfg["hooks"]["Stop"]), 2)
            self.assertIn(os.path.join(ROOT, "scripts", "cam_hook.py"), cfg["hooks"]["PostToolUse"][0]["hooks"][0]["command"])
        self.assertFalse(os.path.exists(self.unit))  # 后台服务默认不装
        self.assertEqual(self.calls_made(), [])
        if sys.platform.startswith("linux"):
            code, out = self.install("--skip-verify", answers="\ny\n")  # “先全部清掉吗”直接回车（不清），问到“要装成后台服务吗”时回答 y
            self.assertEqual(code, 0, out)
            with open(self.unit) as f:
                unit = f.read()
            self.assertIn(f'"{os.path.join(ROOT, "scripts", "cam.py")}" serve\n', unit)
            self.assertNotIn("--lan", unit)
            self.assertEqual(self.calls_made(), ["systemctl --user daemon-reload", "systemctl --user enable --now cam-serve.service"])
        code, out = self.install("--uninstall")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.lexists(self.link))
        with open(self.rc) as f:
            self.assertEqual(f.read(), "alias ll='ls -l'\n")
        self.assertFalse(os.path.exists(self.unit))
        if sys.platform.startswith("linux"):
            self.assertIn("systemctl --user disable --now cam-serve.service", self.calls_made())
        if sys.platform == "darwin":
            self.assertFalse(os.path.exists(os.path.join(self.plugins, "claude-accounts.1m.sh")))
        for kept in (".claude-accounts/accounts.json", ".claude/settings.json"):  # 账号数据和 Claude Code 配置不动
            self.assertTrue(os.path.exists(os.path.join(self.home, kept)), kept)
        with open(settings) as f:  # 只去掉 cam 的钩子
            self.assertEqual(json.load(f), {"model": "opus", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]}})
        self.assertIn("去掉 cam 的钩子", out)

    def test_verify_failure_stops_install(self):
        root = os.path.join(self.tmp, "code")
        os.makedirs(os.path.join(root, "scripts"))
        shutil.copy(os.path.join(ROOT, "install.sh"), root)
        for name in ("cam.py", "cam"):
            shutil.copy(os.path.join(HERE, name), os.path.join(root, "scripts", name))
        write(os.path.join(root, "SHA256SUMS"), "0" * 64 + "  scripts/cam.py\n")
        code, out = self.install("--yes", root=root)
        self.assertEqual(code, 1, out)
        self.assertIn("scripts/cam.py（内容不一致）", out)
        self.assertIn("文件校验没通过", out)
        self.assertFalse(os.path.lexists(self.link))
        # 没有 claude 时问要不要装，默认不装
        os.remove(os.path.join(self.bindir, "claude"))
        code, out = self.install("--yes", "--skip-verify", root=root)
        self.assertEqual(code, 0, out)
        self.assertIn("现在用 Anthropic 官方安装器装 Claude Code 吗？ → 否", out)
        self.assertNotIn("先全部清掉", out)  # 这台电脑上没有 Claude Code、也没有它的配置：不问清不清
        self.assertEqual(os.readlink(self.link), os.path.join(root, "scripts", "cam"))

    def test_clean_first_is_asked_but_never_done_without_a_second_confirmation(self):
        """安装时的“先全部清掉吗”：直接回车不清；回答了“是”，cam 先列出要动什么、还要再确认一次才动手。
        这里没有终端可以再确认（测试、管道里装），所以什么都不动，安装照常做完。真的清掉那一段另有用例（cam env clean --all）。"""
        settings = os.path.join(self.home, ".claude", "settings.json")
        write(settings, '{"model": "opus"}\n')
        write(os.path.join(self.home, ".claude.json"), "{}\n")
        prog = os.path.join(self.bindir, "claude")
        code, out = self.install("--skip-verify", answers="\n")  # 直接回车
        self.assertEqual(code, 0, out)
        self.assertIn("这台电脑上已经有：", out)
        self.assertIn("Claude Code 的配置", out)
        self.assertIn("没清。以后想清：cam env clean --all", out)
        self.assertNotIn("全部清掉：卸载 Claude Code", out)  # 没回答“是”，连清单都不列
        code, out = self.install("--skip-verify", answers="y\n")
        self.assertEqual(code, 0, out)
        self.assertIn("全部清掉：卸载 Claude Code", out)  # 清单列出来了
        self.assertIn("非交互环境请加 -y 确认", out)        # 没法再确认一次：不动手
        self.assertIn("还在：", out)
        self.assertNotIn("清干净了", out)
        self.assertIn("安装完成", out)
        self.assertTrue(os.path.isfile(prog) and os.path.isfile(os.path.join(self.home, ".claude.json")))
        with open(settings) as f:
            self.assertEqual(json.load(f)["model"], "opus")
        self.assertFalse(os.path.isdir(os.path.join(self.home, ".claude-accounts", "env-backups")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
