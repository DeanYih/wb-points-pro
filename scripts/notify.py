#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
通知推送（桌面通知 + 多渠道 webhook），零第三方依赖，全部 best-effort：
任何一步失败都只记在返回里，绝不抛异常打断签到主流程。

配置文件：~/.workbuddy/wb_points_notify.json，形如
{
  "desktop": true,
  "dingtalk": {"webhook": "https://oapi.dingtalk.com/robot/send?access_token=xxx", "secret": ""},
  "feishu":   {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/xxx", "secret": ""},
  "wecom":    {"webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx"},
  "bark":     {"server": "https://api.day.app", "device_key": "xxx"},
  "telegram": {"bot_token": "xxx", "chat_id": "xxx"},
  "serverchan": {"key": "xxx"},
  "pushplus": {"token": "xxx"},
  "slack":    {"webhook": "https://hooks.slack.com/services/xxx"},
  "generic":  {"url": "https://your-endpoint/hook", "method": "POST",
               "headers": {"Authorization": "Bearer xxx"},
               "payload": {"title": "{{title}}", "text": "{{content}}"}}
}

只启用配置里出现的渠道；没有配置文件 = 只发桌面通知。
"""

import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".workbuddy", "wb_points_notify.json")


def load_config(path=None):
    p = path or CONFIG_PATH
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _xml_escape(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def desktop(title, body):
    """平台原生桌面通知。返回 (ok, note)。"""
    try:
        if sys.platform.startswith("win"):
            ps = (
                "$t=\"%s\";$b=\"%s\";\n"
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
                "$x = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
                "$x.LoadXml(\"<toast><visual><binding template='ToastText02'>"
                "<text id='1'>\"+$t+\"</text><text id='2'>\"+$b+\"</text>"
                "</binding></visual></toast>\")\n"
                "$n = New-Object Windows.UI.Notifications.ToastNotification $x\n"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
                "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($n)\n"
            ) % (_xml_escape(title), _xml_escape(body))
            flags = subprocess.CREATE_NO_WINDOW if (sys.platform.startswith("win")
                                                    and hasattr(subprocess, "CREATE_NO_WINDOW")) else 0
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                                "-WindowStyle", "Hidden", "-Command", ps],
                               capture_output=True, timeout=25, creationflags=flags)
            if r.returncode == 0:
                return True, "toast"
            return False, "powershell rc=%s %s" % (r.returncode,
                                                   (r.stderr or b"").decode("utf-8", "replace")[:120])
        elif sys.platform == "darwin":
            subprocess.run(["osascript", "-e",
                            'display notification "%s" with title "%s"' % (body, title)],
                           capture_output=True, timeout=15)
            return True, "osascript"
        else:
            subprocess.run(["notify-send", title, body], capture_output=True, timeout=15)
            return True, "notify-send"
    except Exception as e:
        return False, str(e)[:120]


def _post(url, payload=None, headers=None, method="POST", timeout=15):
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = dict(headers or {})
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    return r.getcode(), raw[:160]


def _sign(secret):
    ts = str(round(time.time() * 1000))
    string_to_sign = "%s\n%s" % (ts, secret)
    h = hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).digest()
    return ts, urllib.parse.quote(base64.b64encode(h).decode())


CHANNEL_ORDER = ["dingtalk", "feishu", "wecom", "bark", "telegram",
                 "serverchan", "pushplus", "slack", "generic"]


def push_channel(name, cfg, title, content):
    """推送单个渠道，返回 (ok, note)。"""
    try:
        if name == "dingtalk":
            url = cfg["webhook"]
            if cfg.get("secret"):
                ts, sign = _sign(cfg["secret"])
                url += "&timestamp=%s&sign=%s" % (ts, sign)
            st, raw = _post(url, {"msgtype": "text", "text": {"content": "%s\n%s" % (title, content)}})
            return st < 300 or '"errcode":0' in raw, raw
        if name == "feishu":
            payload = {"msg_type": "text", "content": {"text": "%s\n%s" % (title, content)}}
            if cfg.get("secret"):
                ts, sign = _sign(cfg["secret"])
                payload["timestamp"] = ts
                payload["sign"] = sign
            st, raw = _post(cfg["webhook"], payload)
            return st < 300 or '"code":0' in raw or '"StatusCode":0' in raw, raw
        if name == "wecom":
            st, raw = _post(cfg["webhook"], {"msgtype": "text",
                                             "text": {"content": "%s\n%s" % (title, content)}})
            return st < 300 or '"errcode":0' in raw, raw
        if name == "bark":
            server = (cfg.get("server") or "https://api.day.app").rstrip("/")
            body = {"title": title, "body": content, "group": "WorkBuddy"}
            st, raw = _post("%s/%s" % (server, cfg["device_key"]), body)
            return st < 300, raw
        if name == "telegram":
            url = "https://api.telegram.org/bot%s/sendMessage" % cfg["bot_token"]
            st, raw = _post(url, {"chat_id": cfg["chat_id"],
                                  "text": "%s\n%s" % (title, content)})
            return st < 300, raw
        if name == "serverchan":
            st, raw = _post("https://sctapi.ftqq.com/%s.send" % cfg["key"],
                            {"title": title, "desp": content})
            return st < 300, raw
        if name == "pushplus":
            st, raw = _post("https://www.pushplus.plus/send",
                            {"token": cfg["token"], "title": title, "content": content,
                             "template": "txt"})
            return st < 300, raw
        if name == "slack":
            st, raw = _post(cfg["webhook"], {"text": "%s\n%s" % (title, content)})
            return st < 300, raw
        if name == "generic":
            payload = cfg.get("payload") or {"title": "{{title}}", "text": "{{content}}"}
            payload = json.loads(json.dumps(payload, ensure_ascii=False)
                                 .replace("{{title}}", title).replace("{{content}}", content))
            st, raw = _post(cfg["url"], payload, cfg.get("headers"),
                            cfg.get("method", "POST"))
            return st < 300, raw
    except Exception as e:
        return False, str(e)[:140]
    return False, "unsupported channel"


def send(title, content, cfg=None, do_desktop=True):
    """统一入口：桌面通知 + 配置里的所有 webhook 渠道。"""
    cfg = cfg if cfg is not None else load_config()
    out = {"desktop": None, "channels": {}}
    if do_desktop and cfg.get("desktop", True):
        ok, note = desktop(title, content)
        out["desktop"] = {"ok": ok, "note": note}
    for name in CHANNEL_ORDER:
        if name in cfg and isinstance(cfg[name], dict):
            ok, note = push_channel(name, cfg[name], title, content)
            out["channels"][name] = {"ok": ok, "note": note}
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", default="WorkBuddy积分加油站")
    ap.add_argument("--content", default="测试通知")
    ap.add_argument("--no-desktop", action="store_true")
    ap.add_argument("--config", default=None)
    a = ap.parse_args()
    print(json.dumps(send(a.title, a.content, load_config(a.config),
                          not a.no_desktop), ensure_ascii=False, indent=2))
