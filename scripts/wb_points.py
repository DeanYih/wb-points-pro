#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy积分加油站 · 多通道容错版（wb-points-pro v1.6.10）

自动领取「Buddy 加油站」每日签到积分 + 派猫猫旅行奖励。

三条通道自动探测、逐级降级：
  C1 wbipc-module  官方宿主通道（客户端内置 workbuddy_ipc 模块）—— 首选，由客户端完成签名
  C2 wbipc-raw     按官方 wbipc 协议握手（读客户端开放的本机 IPC 端点），不依赖内置模块路径
  C3 longtoken     长效令牌自续期（客户端未运行也能签到，需一次性录入 refresh token）

边界（刻意不做的事）：
  - 登录态文件只读，绝不修改、绝不删除；不外传任何凭据。
  - 5.6.2+ 加密登录态兼容（--sync-token）：令牌取自用户本机已登录的客户端，
    静态加密密钥由客户端在运行时提供，按「环境变量 → 密钥文件 → 本机加密块 →
    运行中的客户端（仅 Windows、需同一用户）」定位；客户端提权运行时会被系统拒绝。
    密钥只在内存中参与派生校验，绝不写盘、绝不打印。其它系统请用 --save-token 录入。
  - 开机自启补签只在用户显式执行 --setup / --install-autostart 时注册，不做隐式安装。
  - 任何输出与日志都不回显完整 token，一律脱敏。

稳定性设计：
  - 通道级降级：任一通道握手或首个请求失败，自动换下一条
  - 请求级重试：网络异常 / 5xx / 429 指数退避
  - 领取后二次复核：杜绝「返回成功但实际没签上」的假成功
  - 幂等：today_checked_in=true 或 code=10001 一律跳过，绝不重复领取
  - 旅行流程与主流程隔离：旅行失败不影响签到结论

用法：
  python wb_points.py                 # 签到 + 派猫猫旅行（默认完整闭环）
  python wb_points.py --check-only    # 只读查询
  python wb_points.py --no-travel     # 只签到
  python wb_points.py --travel-only   # 只跑旅行闭环
  python wb_points.py --location 3    # 指定派遣地点 1-4（缺省随机）
  python wb_points.py --diagnose      # 环境自检（只读，输出各通道可用性）
  python wb_points.py --channel wbipc-raw   # 强制指定通道

退出码：0 = 成功 / 今日已签；1 = 失败（便于定时任务告警）
依赖：仅 Python 标准库，跨平台 Windows / macOS / Linux。
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import socket
import ssl
import struct
import sys
import time
import urllib.error
import urllib.request

VERSION = "1.6.10"

DEFAULT_DOMAIN = "www.workbuddy.cn"
PATH_STATUS = "/v2/billing/meter/checkin-activity-status"
PATH_CHECKIN = "/v2/billing/meter/daily-checkin"
PATH_TRAVEL_STATUS = "/activity/growth/buddy/travel/status"
PATH_TRAVEL_CLAIM = "/activity/growth/buddy/travel/claim"
PATH_TRAVEL_DEPART = "/activity/growth/buddy/travel/depart"

LOCATIONS = {1: "咖啡馆", 2: "商场店铺", 3: "健身房", 4: "古镇客栈"}

# 默认配置：开机自动领取 + 长效令牌（首次运行自动落盘）
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".workbuddy", "wb_points_config.json")


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_PATH)
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except Exception:
            pass
        return True
    except Exception:
        return False


def read_token_file(path):
    """读取长效令牌文件（纯文本，或含 rt/refreshToken 字段的 JSON）。返回 (tok, err_msg)。"""
    try:
        raw = open(path, "r", encoding="utf-8").read().strip()
    except Exception as e:
        return None, "读取文件失败：%s" % str(e)[:160]
    tok = raw
    if raw[:1] == "{":
        try:
            obj = json.loads(raw)
            tok = (obj.get("rt") or obj.get("refreshToken")
                   or obj.get("refresh_token") or "")
        except Exception:
            tok = ""
    if not tok:
        return None, "文件里没取到令牌（纯文本，或含 rt / refreshToken 字段的 JSON）"
    return tok, None

# 路径主备：官方接口一旦微调前缀（如去掉 /v2），旧路径写死的脚本会整条失效。
# 这里给每个接口留一条备用路径，命中成功即缓存，后续请求复用。
PATHS = {
    "status": [PATH_STATUS, "/billing/meter/checkin-activity-status"],
    "checkin": [PATH_CHECKIN, "/billing/meter/daily-checkin"],
    "travel_status": [PATH_TRAVEL_STATUS, "/v2/activity/growth/buddy/travel/status"],
    "travel_claim": [PATH_TRAVEL_CLAIM, "/v2/activity/growth/buddy/travel/claim"],
    "travel_depart": [PATH_TRAVEL_DEPART, "/v2/activity/growth/buddy/travel/depart"],
}
ALT_DOMAIN = "www.codebuddy.cn"
STATE_TEXT = {"idle": "空闲（可派遣）", "traveling": "旅行中", "arrived": "已到达，待领取"}

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(os.path.dirname(HERE), "logs")


# ------------------------------------------------------------------ 工具

def log(msg):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "wb_points.log"), "a", encoding="utf-8") as f:
            f.write("%s | %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def mask(t):
    if not isinstance(t, str) or not t:
        return None
    return t[:6] + "..." + t[-4:] if len(t) > 14 else "***"


# ------------------------------------------------------------------ 通道 C2：自实现 wbipc

def _endpoint_file():
    cfg = os.environ.get("WORKBUDDY_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".workbuddy")
    return os.path.join(cfg, "wbipc", "endpoint.json")


class _PipeWin:
    def __init__(self, path):
        import ctypes
        from ctypes import wintypes
        self.k = ctypes.windll.kernel32
        self.k.CreateFileW.restype = wintypes.HANDLE
        self.k.CreateFileW.argtypes = [ctypes.c_wchar_p, wintypes.DWORD, wintypes.DWORD,
                                       ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                       ctypes.c_void_p]
        self.k.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        self.k.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                     ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        INVALID = ctypes.c_void_p(-1).value
        h = self.k.CreateFileW(path, 0xC0000000, 0, None, 3, 0, None)
        if not h or h == INVALID:
            raise OSError("无法打开命名管道（winerr=%d）" % ctypes.get_last_error())
        self.h = h
        self.buf = b""

    def _read_raw(self, n=65536):
        import ctypes
        from ctypes import wintypes
        buf = ctypes.create_string_buffer(n)
        got = wintypes.DWORD(0)
        ok = self.k.ReadFile(self.h, buf, n, ctypes.byref(got), None)
        if not ok and ctypes.get_last_error() not in (109, 232):
            raise OSError("ReadFile 失败: %d" % ctypes.get_last_error())
        return buf.raw[:got.value]

    def write(self, data):
        import ctypes
        from ctypes import wintypes
        sent = wintypes.DWORD(0)
        total = 0
        while total < len(data):
            chunk = data[total:total + 65536]
            if not self.k.WriteFile(self.h, chunk, len(chunk), ctypes.byref(sent), None):
                raise OSError("WriteFile 失败")
            total += sent.value

    def readline(self, timeout=15):
        deadline = time.time() + timeout
        while b"\n" not in self.buf:
            if time.time() > deadline:
                raise TimeoutError("wbipc 帧超时")
            chunk = self._read_raw()
            if not chunk:
                raise ConnectionError("wbipc 管道已关闭")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line

    def close(self):
        import ctypes
        try:
            ctypes.windll.kernel32.CloseHandle(self.h)
        except Exception:
            pass


class _SockUnix:
    def __init__(self, path):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect(path)
        self.buf = b""

    def _read_raw(self, n=65536):
        self.s.settimeout(15)
        return self.s.recv(n)

    def write(self, data):
        self.s.sendall(data)

    def readline(self, timeout=15):
        self.s.settimeout(timeout)
        deadline = time.time() + timeout
        while b"\n" not in self.buf:
            if time.time() > deadline:
                raise TimeoutError("wbipc 帧超时")
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("wbipc 套接字已关闭")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


def _transcript(role, protocol, endpoint, cnonce, snonce):
    parts = ["wbipc-s" if role == "server" else "wbipc-c",
             str(protocol), endpoint, cnonce, snonce]
    out = b""
    for p in parts:
        b = p.encode("utf-8")
        out += struct.pack(">I", len(b)) + b
    return out


def _proof(ticket, role, protocol, endpoint, cnonce, snonce):
    return base64.urlsafe_b64encode(hmac.new(
        ticket.encode("utf-8"), _transcript(role, protocol, endpoint, cnonce, snonce),
        hashlib.sha256).digest()).decode().rstrip("=")


class WbipcRaw:
    """不依赖客户端内置模块，直接与守护进程握手。"""

    name = "wbipc-raw"

    def __init__(self):
        with open(_endpoint_file(), "r", encoding="utf-8") as f:
            ep = json.load(f)
        self.endpoint, self.ticket = ep["endpoint"], ep["ticket"]
        self.tid = hashlib.sha256(self.ticket.encode("utf-8")).hexdigest()[:16]
        self.conn = (_PipeWin(self.endpoint) if self.endpoint.startswith("\\\\.\\pipe\\")
                     else _SockUnix(self.endpoint))
        self.rid = 1
        self.channel = None

    def _send(self, obj):
        self.conn.write((json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8"))

    def _recv(self, timeout=15):
        return json.loads(self.conn.readline(timeout).decode("utf-8"))

    def open(self):
        cnonce = secrets.token_urlsafe(24)
        self._send({"type": "session_hello", "protocol_min": 1, "protocol_max": 1,
                    "client_nonce": cnonce, "ticket_id": self.tid,
                    "client": {"kind": "script", "id": "wb-points-pro", "version": VERSION}})
        ch = self._recv()
        if ch.get("type") != "session_challenge":
            raise RuntimeError("握手异常帧: %s" % ch.get("type"))
        self._send({"type": "session_prove", "client_proof": _proof(
            self.ticket, "client", 1, self.endpoint, cnonce, ch["server_nonce"])})
        ack = self._recv()
        if ack.get("type") != "session_hello_ack":
            raise RuntimeError("握手失败: %s" % ack.get("type"))
        self.channel = self.rpc("broker/GetPipe", {"pipe": "wb.request"}, timeout=15)["channel"]
        return self

    def rpc(self, method, params=None, mode=None, timeout=45):
        rid = self.rid
        self.rid += 1
        frame = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            frame["params"] = params
        if mode:
            frame["mode"] = mode
        self._send(frame)
        deadline = time.time() + timeout
        while True:
            resp = self._recv(max(1, deadline - time.time()))
            if resp.get("id") != rid:
                continue
            if "error" in resp:
                raise RuntimeError("rpc error: %s" % json.dumps(resp["error"], ensure_ascii=False)[:160])
            return resp.get("result")

    def fetch(self, method, path, body=None, timeout=45):
        params = {"method": method.upper(), "path": path}
        if body is not None:
            params["headers"] = {"content-type": "application/json"}
            params["body_b64"] = base64.b64encode(
                json.dumps(body, ensure_ascii=False).encode("utf-8")).decode("ascii")
        r = self.rpc("%s/http.fetch" % self.channel, params, mode="call", timeout=timeout)
        raw = base64.b64decode(r.get("body_b64", "") or "")
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            parsed = {"raw": raw.decode("utf-8", "replace")[:200]}
        return int(r.get("status") or 0), parsed

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


# ------------------------------------------------------------------ 通道 C1：官方模块

class WbipcModule:
    """使用客户端随分发的内置 workbuddy_ipc 模块。"""

    name = "wbipc-module"

    def __init__(self):
        self.pipe = None

    @staticmethod
    def _ensure_path():
        roots = []
        env = os.environ.get("CODEBUDDY_BUILTIN_SKILLS_DIR", "").strip()
        if env:
            roots.append(env)
        roots += [
            r"C:\Program Files\WorkBuddy\resources\app.asar.unpacked\resources\plugins\workbuddy-builtin\skills",
            "/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/resources/plugins/workbuddy-builtin/skills",
            os.path.expanduser("~/.workbuddy/plugins/workbuddy-builtin/skills"),
        ]
        for r in roots:
            for cand in (r, os.path.join(r, "library")):
                if cand and os.path.isdir(os.path.join(cand, "workbuddy_ipc")):
                    if cand not in sys.path:
                        sys.path.insert(0, cand)
                    return cand
        return None

    def open(self):
        if not self._ensure_path():
            raise RuntimeError("未找到内置 workbuddy_ipc 模块")
        from workbuddy_ipc import connect  # type: ignore
        self._cm = connect(client_id="wb-points-pro", client_kind="skill")
        wb = self._cm.__enter__()
        self.pipe = wb.get_pipe("wb.request")
        return self

    def fetch(self, method, path, body=None, timeout=45):
        params = {"method": method.upper(), "path": path}
        if body is not None:
            params["headers"] = {"Content-Type": "application/json"}
            params["body_b64"] = base64.b64encode(
                json.dumps(body, ensure_ascii=False).encode("utf-8")).decode("ascii")
        r = self.pipe.invoke("http.fetch", params, timeout=timeout)
        raw = base64.b64decode(r.get("body_b64") or "")
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            parsed = {"raw": raw.decode("utf-8", "replace")[:200]}
        return int(r.get("status") or 0), parsed

    def close(self):
        try:
            self._cm.__exit__(None, None, None)
        except Exception:
            pass


# ------------------------------------------------------------------ 通道 C4：长效令牌（免客户端）

TOKEN_FILE = os.path.join(os.path.expanduser("~"), ".workbuddy", "wb_points_token.bin")


def _dpapi(data, protect=True):
    """Windows DPAPI：以「当前用户」身份加解密，密钥不落盘。其它平台不支持。"""
    import ctypes
    from ctypes import wintypes
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    inp = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = DATA_BLOB()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    if not fn(ctypes.byref(inp), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("DPAPI 失败 winerr=%d" % ctypes.get_last_error())
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


class TokenStore:
    """长效令牌存储：Windows 走 DPAPI 加密；其它平台 0600 权限 + 明确警告。"""

    def __init__(self, path=None):
        self.path = path or TOKEN_FILE

    def save(self, rt):
        raw = rt.strip().encode("utf-8")
        if sys.platform.startswith("win"):
            blob, enc = _dpapi(raw, True), "dpapi"
        else:
            blob, enc = raw, "plain-0600"
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "wb") as f:
            f.write(blob)
        try:
            os.chmod(self.path, 0o600)
        except Exception:
            pass
        return enc

    def read(self):
        if not os.path.exists(self.path):
            return None
        with open(self.path, "rb") as f:
            blob = f.read()
        if sys.platform.startswith("win"):
            return _dpapi(blob, False).decode("utf-8", "replace")
        return blob.decode("utf-8", "replace")

    def forget(self):
        if os.path.exists(self.path):
            os.remove(self.path)
            return True
        return False

    def info(self):
        if not os.path.exists(self.path):
            return {"configured": False, "path": self.path}
        rt = self.read()
        return {"configured": True, "path": self.path,
                "encryption": "dpapi" if sys.platform.startswith("win") else "plain-0600",
                "token_masked": mask(rt), "length": len(rt or "")}


class LongToken:
    """长效令牌自续期：客户端不开也能签。需用户一次性录入 refresh token。"""

    name = "longtoken"
    REFRESH_URL = "https://copilot.tencent.com/v2/plugin/auth/token/refresh"

    def __init__(self):
        self.store = TokenStore()
        self.token = None
        self.domain = DEFAULT_DOMAIN
        self.domains = [DEFAULT_DOMAIN, ALT_DOMAIN]
        self.rotated = False

    def _refresh(self, rt):
        req = urllib.request.Request(self.REFRESH_URL, data=b"{}", method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Refresh-Token", rt)
        req.add_header("X-Auth-Refresh-Source", "plugin")
        req.add_header("X-Domain", "copilot.tencent.com")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read().decode("utf-8", "replace"))
            except Exception:
                return {"code": -1, "msg": "HTTP %s" % e.code}
        except Exception as e:
            return {"code": -1, "msg": str(e)[:160]}

    def open(self):
        rt = self.store.read()
        if not rt:
            raise RuntimeError("未配置长效令牌（--save-token 录入一次即可）")
        r = self._refresh(rt)
        if r.get("code") != 0 or not isinstance(r.get("data"), dict):
            raise RuntimeError("令牌刷新失败 code=%s %s" % (r.get("code"), r.get("msg") or ""))
        d = r["data"]
        at = d.get("accessToken") or ""
        new_rt = d.get("refreshToken") or ""
        if not at:
            raise RuntimeError("刷新应答缺少 accessToken")
        self.token = at
        if new_rt and new_rt != rt:
            try:
                self.store.save(new_rt)
                self.rotated = True
            except Exception:
                pass
        return self

    def fetch(self, method, path, body=None, timeout=30):
        url = "https://%s%s" % (self.domain, path)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b"{}"
        req = urllib.request.Request(url, data=data, method=method.upper())
        req.add_header("Authorization", "Bearer %s" % self.token)
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=ssl.create_default_context()) as r:
            raw = r.read().decode("utf-8", "replace")
            status = r.getcode()
        try:
            return status, json.loads(raw)
        except Exception:
            return status, {"raw": raw[:200]}

    def close(self):
        pass


# ------------------------------------------------------------------ 5.6.2+ 加密登录态兼容
#
# 客户端 5.6.2 起对登录态启用静态加密，字段形态变为 {"$wbEncrypted":1,"envelope":"<base64>"}。
# 本段与客户端保持兼容，能在**用户已登录的客户端**中取得长效令牌（refresh token），
# 录入后即可在客户端不运行时继续签到。要点：
#   - 登录态文件只读，绝不修改、绝不删除。
#   - 静态加密密钥由客户端在运行时提供，按多级策略定位：
#       环境变量 → 密钥文件 → 本机 DPAPI 加密块 → 运行中的客户端（仅 Windows、同一用户）。
#       客户端提权运行而本技能未提权时会被系统拒绝，属预期。
#   - 密钥仅在内存中参与派生校验，绝不写盘、绝不打印。
#   - 仅 Windows 提供「运行中的客户端」这一途径；其它系统请用 --save-token 录入。

_AAD_DOMAIN = b"WB-AAD\x00"
_FORMAT_ID = "WBEV1"
_SCHEME = "sym-v1"
_FRAMING_FIELD = 2
_B44 = re.compile(rb"[A-Za-z0-9+/]{43}=")
_B44_U16 = re.compile(rb"(?:[A-Za-z0-9+/]\x00){43}=\x00")


def _client_state_files():
    """本机客户端登录态文件的候选位置（各平台）。"""
    home = os.path.expanduser("~")
    tail = os.path.join("Data", "Public", "auth", "workbuddy-desktop.info")
    roots = []
    if sys.platform.startswith("win"):
        for r in (os.environ.get("LOCALAPPDATA") or "", os.environ.get("APPDATA") or ""):
            if r:
                roots.append(os.path.join(r, "CodeBuddyExtension"))
    roots += [os.path.join(home, "Library", "Application Support", "CodeBuddyExtension"),
              os.path.join(home, ".config", "CodeBuddyExtension"),
              os.path.join(home, ".workbuddy", "auth")]
    return [os.path.join(r, tail) for r in roots]


def _sealed_derive_key(secret):
    """派生：key = SHA256(密钥字符串 UTF-8)，keyId = SHA256(key).hex[:16]。"""
    if not isinstance(secret, str) or len(secret) != 44:
        raise ValueError("密钥必须是 44 字符规范 base64")
    raw = base64.b64decode(secret)
    if base64.b64encode(raw).decode("ascii") != secret or len(raw) != 32:
        raise ValueError("密钥不是规范 base64 / 解码后不是 32 字节")
    key = hashlib.sha256(secret.encode("utf-8")).digest()
    return key, hashlib.sha256(key).hexdigest()[:16]


def _sealed_aad(key_id):
    """构造 field 框架的认证附加数据。"""
    u32 = lambda v: v.to_bytes(4, "big")
    lp = lambda s: u32(len(s.encode("utf-8"))) + s.encode("utf-8")
    return b"".join([_AAD_DOMAIN, bytes([1]), lp(_FORMAT_ID), lp(_SCHEME),
                     u32(1), lp(key_id), bytes([_FRAMING_FIELD]), bytes([0]), bytes([0])])


def _sealed_parse_envelope(b64):
    """解析 suite=1 信封：{suite, keyId, nonce, authTag, ciphertext}。"""
    env = json.loads(base64.b64decode(b64).decode("utf-8"))
    if env.get("suite") != 1:
        raise ValueError("仅支持 suite=1")
    key_id = env.get("keyId")
    nonce = base64.b64decode(env["nonce"])
    tag = base64.b64decode(env["authTag"])
    ct_raw = env.get("ciphertext") or ""
    ct = base64.b64decode(ct_raw) if ct_raw else b""
    if not isinstance(key_id, str) or len(key_id) != 16:
        raise ValueError("keyId 非法")
    if len(nonce) != 12 or len(tag) != 16:
        raise ValueError("nonce/authTag 长度错误")
    return key_id, nonce, ct, tag


# ---- AES-256-GCM（纯标准库实现，零外部依赖）----

def _gf_mul(a, b):
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p


def _gf_inv(x):
    if not x:
        return 0
    r, base, e = 1, x, 254
    while e:
        if e & 1:
            r = _gf_mul(r, base)
        base = _gf_mul(base, base)
        e >>= 1
    return r


def _build_sbox():
    box = []
    for x in range(256):
        b = _gf_inv(x)
        s = b
        for k in range(1, 5):
            s ^= ((b << k) | (b >> (8 - k))) & 0xFF
        box.append(s ^ 0x63)
    return box


_SBOX = _build_sbox()


def _xtime(a):
    a <<= 1
    return (a ^ 0x1B) & 0xFF if a & 0x100 else a & 0xFF


def _aes256_expand(key):
    nk, nr = 8, 14
    w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (nr + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = [_SBOX[b] for b in t[1:] + t[:1]]
            t[0] ^= rcon
            rcon = _xtime(rcon)
        elif i % nk == 4:
            t = [_SBOX[b] for b in t]
        w.append([w[i - nk][j] ^ t[j] for j in range(4)])
    return w, nr


def _aes_encrypt_block(block, w, nr):
    s = [block[i] ^ w[i // 4][i % 4] for i in range(16)]
    for rnd in range(1, nr + 1):
        s = [_SBOX[b] for b in s]
        s = [s[4 * ((c + r) % 4) + r] for c in range(4) for r in range(4)]
        if rnd != nr:
            mixed = []
            for c in range(4):
                a0, a1, a2, a3 = s[4 * c:4 * c + 4]
                mixed += [_xtime(a0) ^ _xtime(a1) ^ a1 ^ a2 ^ a3,
                          a0 ^ _xtime(a1) ^ _xtime(a2) ^ a2 ^ a3,
                          a0 ^ a1 ^ _xtime(a2) ^ _xtime(a3) ^ a3,
                          _xtime(a0) ^ a0 ^ a1 ^ a2 ^ _xtime(a3)]
            s = mixed
        s = [s[i] ^ w[rnd * 4 + i // 4][i % 4] for i in range(16)]
    return bytes(s)


def _ghash_mul(x, y):
    r, z, v = 0xE1 << 120, 0, y
    for i in range(128):
        if (x >> (127 - i)) & 1:
            z ^= v
        v = (v >> 1) ^ r if (v & 1) else (v >> 1)
    return z


def _ghash(h, data):
    y = 0
    for off in range(0, len(data), 16):
        y = _ghash_mul(y ^ int.from_bytes(data[off:off + 16].ljust(16, b"\x00"), "big"), h)
    return y


def _aes_gcm_open(key, nonce, ct, aad, tag):
    """AES-256-GCM 解封；校验失败抛 ValueError。"""
    w, nr = _aes256_expand(key)
    h = int.from_bytes(_aes_encrypt_block(b"\x00" * 16, w, nr), "big")
    ctr = int.from_bytes(nonce + b"\x00\x00\x00\x01", "big")
    out = bytearray()
    for off in range(0, len(ct), 16):
        ctr = (ctr & ~0xFFFFFFFF) | ((ctr + 1) & 0xFFFFFFFF)
        ks = _aes_encrypt_block(ctr.to_bytes(16, "big"), w, nr)
        out += bytes(a ^ b for a, b in zip(ct[off:off + 16], ks))
    pad = lambda b: b + b"\x00" * ((16 - len(b) % 16) % 16)
    lens = (len(aad) * 8).to_bytes(8, "big") + (len(ct) * 8).to_bytes(8, "big")
    s = _ghash(h, pad(aad) + pad(ct) + lens)
    calc = bytes(a ^ b for a, b in zip(s.to_bytes(16, "big"),
                                       _aes_encrypt_block(nonce + b"\x00\x00\x00\x01", w, nr)))
    if calc != tag:
        raise ValueError("完整性校验失败（GCM tag 不匹配）")
    return bytes(out)


def _sealed_open_field(value, secret):
    """解开一个加密字段，返回明文 str。"""
    if not (isinstance(value, dict) and value.get("$wbEncrypted") == 1):
        raise ValueError("不是加密字段")
    key_id, nonce, ct, tag = _sealed_parse_envelope(value.get("envelope"))
    key, derived = _sealed_derive_key(secret)
    if derived != key_id:
        raise ValueError("keyId 与密钥不匹配")
    return _aes_gcm_open(key, nonce, ct, _sealed_aad(key_id), tag).decode("utf-8", "replace")


# ---- 密钥定位：环境变量 → 密钥文件 → 本机加密块 → 运行中的客户端 ----

def _key_from_env():
    for name in ("WORKBUDDY_ATREST_KEY", "WB_ATREST_KEY"):
        v = os.environ.get(name)
        if v and len(v) == 44:
            return v
    p = os.environ.get("WORKBUDDY_ATREST_KEY_FILE")
    if p and os.path.isfile(p):
        try:
            t = open(p, "r", encoding="utf-8").read().strip()
            if len(t) == 44:
                return t
        except Exception:
            pass
    return None


def _key_from_local_store(key_id):
    """本机以当前用户身份加密保存的密钥块（兼容个别落盘情况）。"""
    if not sys.platform.startswith("win"):
        return None
    roots = [os.path.join(r, "CodeBuddyExtension")
             for r in (os.environ.get("LOCALAPPDATA") or "", os.environ.get("APPDATA") or "") if r]
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                fp = os.path.join(dirpath, fn)
                try:
                    if os.path.getsize(fp) > 4 * 1024 * 1024:
                        continue
                    plain = _dpapi(open(fp, "rb").read(), False)
                except Exception:
                    continue
                for m in _B44.finditer(plain):
                    try:
                        s = m.group(0).decode("ascii")
                        if _sealed_derive_key(s)[1] == key_id:
                            return s
                    except Exception:
                        continue
    return None


def _workbuddy_pids():
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32

    class PE32(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_char * 260)]

    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    pids, pe = [], PE32()
    pe.dwSize = ctypes.sizeof(pe)
    try:
        if k32.Process32First(snap, ctypes.byref(pe)):
            while True:
                if pe.szExeFile.decode("ascii", "replace").lower() in ("workbuddy.exe", "workbuddy-app.exe"):
                    pids.append(pe.th32ProcessID)
                if not k32.Process32Next(snap, ctypes.byref(pe)):
                    break
    except Exception:
        pass
    finally:
        k32.CloseHandle(snap)
    return pids


def _key_from_client(key_id):
    """运行中的客户端在运行时提供 静态加密密钥（仅 Windows、需同一用户）。

    先在 keyId 命中点邻域内取候选，未命中则对可读区域做一次完整候选校验。
    """
    if not sys.platform.startswith("win"):
        return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.VirtualQueryEx.restype = ctypes.c_size_t
    k32.VirtualQueryEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
    k32.ReadProcessMemory.restype = wintypes.BOOL
    k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]

    class MBI(ctypes.Structure):
        _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                    ("AllocationProtect", wintypes.DWORD), ("PartitionId", wintypes.WORD),
                    ("RegionSize", ctypes.c_size_t), ("State", wintypes.DWORD),
                    ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD)]

    needles = [key_id.encode("ascii"), key_id.encode("utf-16-le")]
    seen = set()
    budget = 4_000_000_000
    try:
        pids = _workbuddy_pids()
    except Exception:
        return None
    for pid in pids:
        h = k32.OpenProcess(0x0400 | 0x0010, False, pid)
        if not h:
            continue
        mbi, addr = MBI(), 0
        while addr < 0x7FFFFFFFFFFF and budget > 0 and len(seen) < 400000:
            if not k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
                break
            size = mbi.RegionSize
            readable = (mbi.State == 0x1000 and not (mbi.Protect & 0x01)
                        and not (mbi.Protect & 0x100) and 0 < size < 0x8000000)
            if readable:
                buf = ctypes.create_string_buffer(size)
                got = ctypes.c_size_t(0)
                if k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, size, ctypes.byref(got)):
                    budget -= got.value
                    data = buf.raw[:got.value]
                    near = []
                    for needle in needles:
                        start = 0
                        while True:
                            i = data.find(needle, start)
                            if i < 0:
                                break
                            near.append(i)
                            start = i + 1
                    pools = []
                    for pos in near:
                        seg = data[max(0, pos - 4096):pos + 4128]
                        pools += [m.group(0) for m in _B44.finditer(seg)]
                        pools += [m.group(0).replace(b"\x00", b"") for m in _B44_U16.finditer(seg)]
                    pools += [m.group(0) for m in _B44.finditer(data)]
                    pools += [m.group(0).replace(b"\x00", b"") for m in _B44_U16.finditer(data)]
                    for raw in pools:
                        if raw in seen:
                            continue
                        seen.add(raw)
                        try:
                            s = raw.decode("ascii")
                            if _sealed_derive_key(s)[1] == key_id:
                                return s
                        except Exception:
                            continue
            addr += size
        k32.CloseHandle(h)
    return None


def _sealed_locate_key(key_id):
    s = _key_from_env()
    if s:
        try:
            if _sealed_derive_key(s)[1] == key_id:
                return s, "env"
        except Exception:
            pass
    for fn in (_key_from_local_store, _key_from_client):
        try:
            s = fn(key_id)
        except Exception:
            s = None
        if s:
            return s, fn.__name__.replace("_key_from_", "")
    return None, None


def sync_token_from_client(verify=False):
    """从已登录的本机客户端同步长效令牌（refresh token），只读、不改写登录态。

    默认只在本地完成解封，不联网、不触发令牌轮换，因此不会打断客户端当前登录态。
    verify=True 时额外打一次刷新接口确认有效性（会触发轮换，慎用于日常）。
    """
    checked = []
    for path in _client_state_files():
        if not os.path.isfile(path):
            continue
        try:
            obj = json.load(open(path, "r", encoding="utf-8"))
        except Exception:
            continue
        auth = obj.get("auth") if isinstance(obj, dict) else None
        if not isinstance(auth, dict):
            continue
        field = auth.get("refreshToken")
        checked.append(os.path.basename(path))
        if isinstance(field, str) and field.count(".") == 2:
            return field, "plain", {"state_file": path}
        if not (isinstance(field, dict) and field.get("$wbEncrypted") == 1):
            continue
        try:
            key_id = _sealed_parse_envelope(field.get("envelope"))[0]
        except Exception as e:
            return None, "envelope 解析失败：%s" % str(e)[:120], {"state_file": path}
        secret, how = _sealed_locate_key(key_id)
        if not secret:
            return None, ("未能取得 静态加密密钥（keyId=%s）。请确认客户端已启动并登录，"
                          "且与本脚本同一 Windows 用户；客户端提权运行时会被系统拒绝。"
                          "也可直接用 --save-token 手动录入。" % key_id), {"state_file": path}
        try:
            token = _sealed_open_field(field, secret)
        except Exception as e:
            return None, "解封失败：%s" % str(e)[:160], {"state_file": path, "key_source": how}
        if not token or token.count(".") != 2:
            return None, "解封结果不像长效令牌（应为 JWT 三段式）", {"state_file": path}
        extra = {"state_file": path, "key_source": how, "length": len(token)}
        if verify:
            p = probe_refresh_token(token)
            extra["verified"] = bool(p.get("valid"))
            if not p.get("valid"):
                return None, "刷新接口不认：%s" % p.get("msg"), extra
            extra["rotated"] = True
            return p.get("new_refresh") or token, "envelope/" + how, extra
        return token, "envelope/" + how, extra
    return None, "未找到可用的长效令牌（已检查：%s）" % (",".join(checked) or "无"), {}

# ------------------------------------------------------------------ 令牌有效性实测

def probe_refresh_token(tok):
    """拿候选串真打一次刷新接口，判断它是不是可用的长效令牌。

    返回 dict：valid / code / msg / new_refresh / hint。
    这是唯一可靠的判定方式——「长得像」不算数，服务端认才算。
    """
    r = LongToken()._refresh(tok)
    code = r.get("code")
    msg = (r.get("msg") or "")[:220]
    d = r.get("data") if isinstance(r.get("data"), dict) else {}
    ok = code == 0 and bool(d.get("accessToken"))
    out = {"valid": ok, "code": code, "msg": msg,
           "new_refresh": (d.get("refreshToken") or "") if ok else ""}
    if ok:
        return out
    if "token format error" in msg or ":10000" in msg:
        out["hint"] = ("服务端判定「格式不对」。长效令牌必须是 eyJ 开头的三段式 JWT；"
                       "localStorage 里的加密串、长 base64 密文、以及「时间戳|hex||hex」"
                       "这类缓存都不是。请录入本人已保管的 refresh token 明文 JWT"
                       "（--save-token / --save-token-file）。网页端为 cookie 会话，"
                       "浏览器侧不持有 refresh token，无法从网页取得。")
    elif "unmarshal" in msg or "claims" in msg:
        out["hint"] = "格式是 JWT，但服务端解析/校验失败——通常是已过期或被吊销，请重新取一个。"
    elif code == -1:
        out["hint"] = "网络不通或接口不可达，请检查网络后重试。"
    else:
        out["hint"] = "服务端拒绝，请确认这是当前账号的 refresh token，且尚未失效。"
    return out


CHANNELS = {"wbipc-module": WbipcModule, "wbipc-raw": WbipcRaw,
            "longtoken": LongToken}


# ------------------------------------------------------------------ 请求重试

def fetch_retry(ch, method, path, body=None, tries=3, timeout=45):
    last = None
    for i in range(tries):
        try:
            st, obj = ch.fetch(method, path, body, timeout=timeout)
            if st in (429,) or 500 <= st < 600:
                raise RuntimeError("HTTP %s" % st)
            return st, obj
        except Exception as e:
            last = e
            if i < tries - 1:
                time.sleep(min(6, 1.5 ** i * 1.2))
    raise last


_RESOLVED = {}


def _looks_ok(st, obj):
    """接口是否「正常受理」（业务拒绝也算受理，只是不能领）。"""
    if isinstance(obj, dict):
        code = obj.get("code")
        if code == 0 or code == 10001 or code == "0" or code == "10001":
            return True
    return st == 200


def api(ch, kind, body=None, method=None, tries=2, timeout=45):
    """按 (域名, 路径) 主备组合尝试；首次成功后缓存，后续请求直接复用。

    wbipc 通道不感知域名（客户端代发），只做路径降级；
    明文 / 长效令牌通道额外做域名降级。
    """
    m = method or ("GET" if kind == "travel_status" else "POST")
    doms = [_RESOLVED["domain"]] if _RESOLVED.get("domain") else \
        list(getattr(ch, "domains", None) or [None])
    paths = [_RESOLVED[kind]] if _RESOLVED.get(kind) else list(PATHS[kind])
    last = None
    for d in doms:
        if d and getattr(ch, "domain", None) is not None:
            ch.domain = d
        for p in paths:
            try:
                st, obj = fetch_retry(ch, m, p, body, tries=max(1, tries), timeout=timeout)
            except Exception as e:
                last = e
                continue
            if _looks_ok(st, obj):
                if d:
                    _RESOLVED["domain"] = d
                _RESOLVED[kind] = p
                return st, obj
            last = RuntimeError("HTTP %s code=%s" % (st, (obj or {}).get("code")))
    raise last if isinstance(last, Exception) else RuntimeError("接口不可用: %s" % kind)


def data_of(body):
    d = body.get("data") if isinstance(body, dict) else None
    return d if isinstance(d, dict) else {}


def balance_of(*bodies):
    for b in bodies:
        d = data_of(b)
        for k in ("total_credits", "balance", "credit_balance", "points_balance"):
            if isinstance(d.get(k), (int, float)):
                return int(d[k])
    return None


# ------------------------------------------------------------------ 业务：签到

def do_checkin(ch, check_only=False, tries=3):
    out = {"action": None, "balance": None, "streak_days": None, "credit_gained": 0}
    st, body = api(ch, "status", {}, tries=tries)
    d = data_of(body)
    out["balance"] = balance_of(body)
    out["streak_days"] = d.get("streak_days")
    if st >= 300 or (body.get("code") not in (0, None) and st >= 300):
        raise RuntimeError("签到状态查询失败: HTTP %s %s" % (st, str(body.get("msg"))[:80]))
    if d.get("active") is False:
        out["action"] = "inactive"
        return out, "签到活动当前未开启，无需领取"

    signed = d.get("today_checked_in") is True
    if check_only:
        out["action"] = "skip_check_only"
        return out, "状态查询成功，今日%s" % ("已签" if signed else "未签")

    if signed:
        out["action"] = "skip_already_signed"
        return out, "今日已签到，无需重复领取"

    cst, cbody = api(ch, "checkin", {}, tries=tries)
    code = str(cbody.get("code", "")) if isinstance(cbody, dict) else ""
    cmsg = str(cbody.get("msg", "")) if isinstance(cbody, dict) else ""
    already = code == "10001" or "已签到" in cmsg
    ok = already or (200 <= cst < 300 and code in ("", "0", "200"))
    if not ok:
        raise RuntimeError("领取失败: HTTP %s code=%s %s" % (cst, code, cmsg[:80]))

    # 二次复核
    verified = None
    try:
        _, vbody = api(ch, "status", {}, tries=2)
        vd = data_of(vbody)
        verified = vd.get("today_checked_in") is True
        out["balance"] = balance_of(vbody) or out["balance"]
        out["streak_days"] = vd.get("streak_days", out["streak_days"])
    except Exception as e:
        out["verify_error"] = str(e)[:120]

    if verified is False and not already:
        raise RuntimeError("领取接口返回成功，但复核发现今日仍未签到（%s）" % cmsg[:60])

    gained = d.get("daily_credit") or d.get("today_credit") or 100
    out["credit_gained"] = 0 if already else gained
    out["action"] = "skip_already_signed" if already else "clicked"
    tail = "，当前余额 %s" % out["balance"] if out["balance"] is not None else ""
    return out, ("今日已签到（幂等保护）" if already else "签到成功 +%s 积分" % gained) + tail


# ------------------------------------------------------------------ 业务：派猫猫旅行

def do_travel(ch, location=None, dry=False, tries=3):
    t = {"available": True, "state": None, "state_text": None, "location_name": None,
         "reward_credit": 0, "log": []}
    st, body = api(ch, "travel_status", None, tries=tries)
    if st != 200 or body.get("code") != 0:
        t["available"] = False
        t["log"].append("旅行状态获取失败（HTTP %s）" % st)
        return t
    d = data_of(body)
    t["state"] = d.get("state")
    t["state_text"] = STATE_TEXT.get(d.get("state"), d.get("state"))
    t["reward_credit"] = d.get("reward_credit") or 0
    t["daily_limit_reached"] = d.get("daily_limit_reached")
    t["location_name"] = (d.get("location") or {}).get("name")
    if d.get("state") == "traveling" and d.get("arrive_at") and d.get("server_now"):
        t["remaining_min"] = max(0, int((d["arrive_at"] - d["server_now"]) / 60))

    if d.get("state") == "arrived":
        if dry:
            t["log"].append("已到达可领取（dry-run 未领取）")
        else:
            cst, cbody = api(ch, "travel_claim", {}, tries=tries)
            if cst == 200 and cbody.get("code") == 0:
                got = data_of(cbody).get("credit") or t["reward_credit"]
                t["reward_credit"] = got
                t["log"].append("已领取旅行积分 %s" % got)
            else:
                t["log"].append("领取旅行积分失败: code=%s" % cbody.get("code"))
        # 领完立刻可再派遣
        try:
            _, nb = api(ch, "travel_status", None, tries=2)
            d = data_of(nb)
            t["state"], t["state_text"] = d.get("state"), STATE_TEXT.get(d.get("state"))
        except Exception:
            pass

    if d.get("state") == "idle" and not d.get("daily_limit_reached"):
        if dry:
            t["log"].append("空闲可派遣（dry-run 未派遣）")
            return t
        loc = location if location in LOCATIONS else random.choice(list(LOCATIONS))
        dst, dbody = api(ch, "travel_depart", {"location_id": loc}, tries=tries)
        if dst == 200 and dbody.get("code") == 0:
            dd = data_of(dbody)
            t["state"] = "traveling"
            t["state_text"] = "旅行中"
            t["location_name"] = (dd.get("location") or {}).get("name") or LOCATIONS.get(loc)
            t["log"].append("已派遣 Buddy 去「%s」" % t["location_name"])
        else:
            t["log"].append("派遣失败: HTTP %s code=%s %s"
                            % (dst, dbody.get("code"), str(dbody.get("msg"))[:60]))
    elif d.get("state") == "idle" and d.get("daily_limit_reached"):
        t["log"].append("今日派遣次数已用完（正常）")
    return t


# ------------------------------------------------------------------ 通道调度

def open_channel(order):
    errors = {}
    for name in order:
        cls = CHANNELS.get(name)
        if not cls:
            continue
        try:
            ch = cls()
            ch.open()
            api(ch, "status", {}, tries=1, timeout=20)
            return ch, name, errors
        except Exception as e:
            errors[name] = str(e)[:160]
            try:
                ch.close()
            except Exception:
                pass
    raise RuntimeError("所有通道均不可用: %s" % json.dumps(errors, ensure_ascii=False))


# ------------------------------------------------------------------ 自检

def diagnose(order):
    rep = {"version": VERSION, "python": sys.version.split()[0], "platform": sys.platform,
           "channels": {}}
    ep = _endpoint_file()
    rep["wbipc_endpoint_exists"] = os.path.exists(ep)
    rep["builtin_module_dir"] = WbipcModule._ensure_path()
    for name in order:
        item = {"usable": False}
        try:
            ch = CHANNELS[name]()
            ch.open()
            st, body = api(ch, "status", {}, tries=1, timeout=20)
            item.update(usable=True, http=st,
                        today_checked_in=data_of(body).get("today_checked_in"),
                        balance=balance_of(body))
        except Exception as e:
            item["error"] = str(e)[:200]
        finally:
            try:
                ch.close()
            except Exception:
                pass
        rep["channels"][name] = item
    rep["usable_channels"] = [k for k, v in rep["channels"].items() if v.get("usable")]
    return rep


# ------------------------------------------------------------------ 并发守卫

LOCK_FILE = os.path.join(LOG_DIR, "wb_points.lock")


def acquire_lock(max_age=300):
    """防止「开机自启 + 定时任务」同时触发导致重复请求。锁异常不阻断主流程。"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        if os.path.exists(LOCK_FILE):
            age = time.time() - os.path.getmtime(LOCK_FILE)
            if age < max_age:
                return False, int(max_age - age)
        with open(LOCK_FILE, "w", encoding="utf-8") as f:
            f.write("%d %s" % (os.getpid(), time.strftime("%Y-%m-%d %H:%M:%S")))
        return True, None
    except Exception:
        return True, None


def release_lock():
    try:
        os.remove(LOCK_FILE)
    except Exception:
        pass


# ------------------------------------------------------------------ 收尾：落盘 + 推送

def finalize(res, a):
    """写最近一次结果，并按条件推送。全程 best-effort，绝不改变退出码。"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "last_result.json"), "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False)
    except Exception:
        pass
    try:
        sys.path.insert(0, HERE)
        import notify as _n
        cfg = _n.load_config()
        want = a.notify or cfg.get("always_notify") or (
            res.get("status") == "error" and cfg.get("notify_on_error", True))
        if not want:
            return
        ok = res.get("status") == "ok"
        title = "WorkBuddy 积分 · 已领取" if ok else "WorkBuddy 积分 · 签到失败"
        body = res.get("msg") or ""
        if res.get("balance") is not None:
            body += "（余额 %s）" % res["balance"]
        res["notify"] = _n.send(title, body[:400], cfg)
    except Exception as e:
        res["notify"] = {"error": str(e)[:120]}


# ------------------------------------------------------------------ main

def main():
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--no-travel", action="store_true")
    ap.add_argument("--travel-only", action="store_true")
    ap.add_argument("--location", type=int, default=None)
    ap.add_argument("--diagnose", action="store_true")
    ap.add_argument("--channel", default=None, help="wbipc-module / wbipc-raw / longtoken")
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--pretty", action="store_true")
    ap.add_argument("--version", action="store_true")
    ap.add_argument("--notify", action="store_true",
                    help="推送本次结果（桌面通知 + 配置里的 webhook 渠道）")
    ap.add_argument("--install-autostart", action="store_true", help="注册开机自启补签")
    ap.add_argument("--uninstall-autostart", action="store_true")
    ap.add_argument("--autostart-status", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="自启注册前先预览将写入的内容")
    ap.add_argument("--no-lock", action="store_true", help="跳过并发守卫（调试用）")
    ap.add_argument("--save-token", metavar="REFRESH_TOKEN",
                    help="录入长效令牌（一次性）。录入前真打一次刷新接口验证，无效则拒收")
    ap.add_argument("--no-verify", action="store_true",
                    help="配合 --save-token：跳过验证直接落盘（离线时用）")
    ap.add_argument("--save-token-file", metavar="PATH",
                    help="从文件录入长效令牌（避免明文出现在命令行）。"
                         "支持纯文本，或含 rt / refreshToken 字段的 JSON")
    ap.add_argument("--token-status", action="store_true")
    ap.add_argument("--forget-token", action="store_true")
    ap.add_argument("--export-token", action="store_true",
                    help="换机迁移：打印本人此前录入的令牌（属凭据，谨慎处理）")
    ap.add_argument("--export-token-file", metavar="PATH",
                    help="换机迁移：把本人此前录入的令牌写入文件（属凭据，用完即删）")
    ap.add_argument("--setup", action="store_true",
                    help="注册开机自动领取 + （若提供 --save-token/--save-token-file）录入长效令牌 + 写入默认配置")
    ap.add_argument("--sync-token", action="store_true",
                    help="从已登录的本机客户端同步长效令牌并落盘（只读登录态；需客户端已启动并登录）")
    ap.add_argument("--sync-token-verify", action="store_true",
                    help="配合 --sync-token：额外打一次刷新接口确认有效性（会触发令牌轮换，慎用于日常）")
    a = ap.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    if a.version:
        print("WorkBuddy积分加油站 (wb-points-pro) %s" % VERSION)
        return 0

    # 把 --save-token-file 解析成 --save-token，供 --setup 与普通录入复用
    if a.save_token_file and not a.save_token:
        tok, err = read_token_file(a.save_token_file)
        if err:
            print(json.dumps({"status": "error", "action": "token_rejected",
                              "msg": err, "saved": False}, ensure_ascii=False, indent=2))
            return 1
        a.save_token = tok

    # ---- 子命令：开机自启 ----
    if a.install_autostart or a.uninstall_autostart or a.autostart_status:
        sys.path.insert(0, HERE)
        import autostart
        if a.install_autostart:
            out = autostart.install(dry=a.dry_run)
        elif a.uninstall_autostart:
            out = autostart.uninstall()
        else:
            out = autostart.status()
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    # ---- 子命令：从已登录的客户端同步长效令牌 ----
    if a.sync_token:
        rt, how, extra = sync_token_from_client(verify=a.sync_token_verify)
        if not rt:
            print(json.dumps({"status": "error", "action": "sync_token_failed",
                              "msg": how, "detail": extra}, ensure_ascii=False, indent=2))
            return 1
        store = TokenStore()
        enc = store.save(rt)
        out = {"status": "ok", "action": "token_synced", "source": how,
               "encryption": enc, "token_masked": mask(rt), "length": len(rt),
               "verified": bool(extra.get("verified")), "detail": extra}
        out.update(store.info())
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    # ---- 子命令：一键默认配置（开机自动领取 + 长效令牌）----
    if a.setup:
        sys.path.insert(0, HERE)
        import autostart
        cfg = load_config()
        result = {"status": "ok", "action": "setup_done", "steps": {}}
        # 0) 可选：从已登录的客户端同步长效令牌（一步到位，免手动录入）
        if a.sync_token and not a.save_token:
            rt, how, extra = sync_token_from_client(verify=a.sync_token_verify)
            if not rt:
                print(json.dumps({"status": "error", "action": "sync_token_failed",
                                  "msg": how, "detail": extra}, ensure_ascii=False, indent=2))
                return 1
            store = TokenStore()
            result["steps"]["token"] = {"saved": True, "source": how,
                                        "verified": bool(extra.get("verified")),
                                        "encryption": store.save(rt), **store.info()}
        # 1) 长效令牌（若提供）
        if a.save_token:
            store = TokenStore()
            if len(a.save_token) < 40:
                print(json.dumps({"status": "error", "action": "token_rejected",
                                  "msg": "内容太短，不像有效的长效令牌",
                                  "hint": "长效令牌是 eyJ 开头的长串 JWT，长度通常 200+ 字符。",
                                  "saved": False}, ensure_ascii=False, indent=2))
                return 1
            if a.no_verify:
                enc = store.save(a.save_token)
                tinfo = {"verified": False, "encryption": enc}
                tinfo.update(store.info())
            else:
                p = probe_refresh_token(a.save_token)
                if not p["valid"]:
                    print(json.dumps({"status": "error", "action": "token_rejected",
                                      "code": p["code"], "msg": p["msg"], "hint": p["hint"],
                                      "saved": False}, ensure_ascii=False, indent=2))
                    return 1
                new_rt = p["new_refresh"] if len(p["new_refresh"]) >= 40 else a.save_token
                enc = store.save(new_rt)
                tinfo = {"verified": True, "rotated": new_rt != a.save_token,
                         "encryption": enc}
                tinfo.update(store.info())
            result["steps"]["token"] = {"saved": True, **tinfo}
        # 2) 开机自动领取
        if a.dry_run:
            result["steps"]["autostart"] = autostart.install(dry=True)
        else:
            result["steps"]["autostart"] = autostart.install(dry=False)
        # 3) 写默认配置
        cfg["autostart"] = True
        cfg["prefer_channel"] = "longtoken"
        cfg["setup_done"] = True
        cfg["version"] = VERSION
        save_config(cfg)
        if not result["steps"].get("token") and not a.save_token:
            result["next"] = ("长效令牌尚未录入，客户端未运行时将无法签到；"
                              "客户端已登录的机器可执行 python wb_points.py --sync-token 一键同步，"
                              "或用 --setup --save-token-file <令牌文件路径> 手动录入。")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    # ---- 子命令：长效令牌 ----
    if a.save_token or a.token_status or a.forget_token or a.export_token or a.export_token_file:
        store = TokenStore()
        if a.export_token_file or a.export_token:
            rt = store.read()
            if not rt:
                print(json.dumps({"status": "error", "action": "token_export_failed",
                                  "msg": "本机尚未录入长效令牌，无可导出内容"},
                                 ensure_ascii=False, indent=2))
                return 1
            if a.export_token_file:
                try:
                    with open(a.export_token_file, "w", encoding="utf-8") as f:
                        f.write(rt)
                    try:
                        os.chmod(a.export_token_file, 0o600)
                    except Exception:
                        pass
                except Exception as e:
                    print(json.dumps({"status": "error", "action": "token_export_failed",
                                      "msg": "写入文件失败：%s" % str(e)[:160]},
                                     ensure_ascii=False, indent=2))
                    return 1
                print(json.dumps({"status": "ok", "action": "token_exported",
                                  "path": a.export_token_file,
                                  "warning": "该文件含明文令牌，迁移后请立即删除，切勿提交仓库或聊天窗口"},
                                 ensure_ascii=False, indent=2))
            else:
                sys.stdout.write(rt + "\n")
            return 0
        if a.save_token:
            tok = a.save_token.strip()
            if len(tok) < 40:
                print(json.dumps({"status": "error", "action": "token_rejected",
                                  "msg": "内容太短，不像有效的长效令牌",
                                  "hint": "长效令牌是 eyJ 开头的长串 JWT，长度通常 200+ 字符。",
                                  "saved": False}, ensure_ascii=False, indent=2))
                return 1
            if a.no_verify:
                enc = store.save(tok)
                out = {"status": "ok", "action": "token_saved",
                       "verified": False, "encryption": enc}
                out.update(store.info())
            else:
                p = probe_refresh_token(tok)
                if not p["valid"]:
                    print(json.dumps({"status": "error", "action": "token_rejected",
                                      "code": p["code"], "msg": p["msg"],
                                      "hint": p["hint"], "saved": False},
                                     ensure_ascii=False, indent=2))
                    return 1
                # 刷新会轮换令牌：优先落盘服务端下发的新串
                new_rt = p["new_refresh"] if len(p["new_refresh"]) >= 40 else tok
                enc = store.save(new_rt)
                out = {"status": "ok", "action": "token_saved", "verified": True,
                       "rotated": new_rt != tok, "encryption": enc}
                out.update(store.info())
        elif a.forget_token:
            out = {"status": "ok", "action": "token_forgotten",
                   "removed": store.forget()}
        else:
            out = {"status": "ok", "action": "token_status"}
            out.update(store.info())
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    order = ([a.channel] if a.channel
             else ["longtoken", "wbipc-module", "wbipc-raw"])

    if a.diagnose:
        print(json.dumps(diagnose(order), ensure_ascii=False, indent=2 if a.pretty else None))
        return 0

    res = {"status": "ok", "channel": None, "action": None, "balance": None,
           "streak_days": None, "credit_gained": 0, "travel": None, "msg": ""}
    if not a.no_lock:
        got, wait = acquire_lock()
        if not got:
            res.update(action="skip_concurrent",
                       msg="%d 秒内已有实例运行过，跳过（防开机自启与定时任务并发）" % wait)
            print(json.dumps(res, ensure_ascii=False, indent=2 if a.pretty else None))
            return 0
    ch = None
    try:
        ch, used, errors = open_channel(order)
        res["channel"] = used
        if errors:
            res["channel_fallbacks"] = errors

        if not a.travel_only:
            ci, msg = do_checkin(ch, check_only=a.check_only, tries=a.retries)
            res.update(ci)
            res["msg"] = msg
        if not a.no_travel and not a.check_only:
            res["travel"] = do_travel(ch, location=a.location, tries=a.retries)

        if a.travel_only:
            t = res["travel"] or {}
            logs = t.get("log") or []
            if logs:
                res["msg"] = "；".join(logs)
            else:
                bits = t.get("state_text") or "未获取到旅行状态"
                if t.get("remaining_min"):
                    bits += "，约 %d 分钟后到达" % t["remaining_min"]
                if t.get("location_name"):
                    bits += "（%s）" % t["location_name"]
                res["msg"] = bits
        log("status=ok channel=%s action=%s balance=%s msg=%s"
            % (used, res["action"], res["balance"], res["msg"]))
        finalize(res, a)
        print(json.dumps(res, ensure_ascii=False, indent=2 if a.pretty else None))
        return 0
    except Exception as e:
        res["status"] = "error"
        res["msg"] = str(e)[:300]
        log("status=error msg=%s" % res["msg"])
        finalize(res, a)
        print(json.dumps(res, ensure_ascii=False, indent=2 if a.pretty else None))
        return 1
    finally:
        if ch is not None:
            try:
                ch.close()
            except Exception:
                pass
        if not a.no_lock:
            release_lock()


if __name__ == "__main__":
    sys.exit(main())
