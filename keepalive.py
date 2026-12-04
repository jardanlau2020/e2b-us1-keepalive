#!/usr/bin/env python3
"""e2b us1 节点保活 / 体检。

设计取自 btpp03/eazo-keepalive（同一件事的参考实现：定时探活 → 正常静默 → 异常才推 TG）。
两处按本节点实际情况改了：

  1. eazo 靠「进来一个 HTTP 请求就唤醒沙箱」，那是他们开了 autoPause + 公网直连代理；
     本节点的沙箱是 onTimeout=kill、allowPublicTraffic=false，进来的请求根本到不了它，
     唯一能推窗口的动作是 e2b 控制平面的 pause → resume（resume 把 endAt 重置到 resume+1h）。
     所以每次 tick 的动作是 pause/resume，而不是 ping。

  2. 探活用真的 WebSocket 握手，看的是「隧道 + xray 都活着」（101），
     不是看某个网页返回 200。节点能不能用，只有 101 算数。

沙箱被回收（GET /sandboxes 里没有这台）时脚本不自作主张重建 —— 那要重下 xray/cloudflared
约 30 MB，放在 Actions 里做会让一次 tick 变成几分钟。这种情况只报警，重建由人跑 deploy.cjs。
"""
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request

HOST = (os.environ.get("NODE_HOST") or "us1.2088x.com").strip()
WPATH = (os.environ.get("NODE_PATH") or "/ws").strip()
SID = (os.environ.get("E2B_SANDBOX_ID") or "").strip()
KEY = (os.environ.get("E2B_API_KEY") or "").strip()
TG_TOK = (os.environ.get("TG_BOT_TOKEN") or "").strip()
TG_CHAT = (os.environ.get("TG_CHAT_ID") or "").strip()
EVENT = (os.environ.get("GITHUB_EVENT_NAME") or "local").strip()
REPO = (os.environ.get("GITHUB_REPOSITORY") or "jardanlau2020/e2b-us1-keepalive").strip()
FORCE = (os.environ.get("FORCE") or "").lower() in ("1", "true", "yes")
QUIET = (os.environ.get("QUIET") or "").lower() in ("1", "true", "yes")
REPO_URL = "https://github.com/" + REPO
API = "https://api.e2b.dev"


def log(*a):
    print(*a, flush=True)


def tg(text):
    if not (TG_TOK and TG_CHAT):
        log("[tg] no token/chat, skip")
        return False
    body = json.dumps({"chat_id": TG_CHAT, "text": text,
                       "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendMessage" % TG_TOK,
        data=body, method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            j = json.loads(r.read().decode())
            log("[tg] ok=%s" % j.get("ok"))
            return bool(j.get("ok"))
    except Exception as e:
        log("[tg] FAILED:", repr(e)[:200])
        return False


def probe(timeout=20):
    """真握手：TLS + WebSocket upgrade，101 才算活。"""
    t0 = time.time()
    try:
        c = socket.create_connection((HOST, 443), timeout=timeout)
        ctx = ssl.create_default_context()
        s = ctx.wrap_socket(c, server_hostname=HOST)
        req = ("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n" % (WPATH, HOST))
        s.sendall(req.encode())
        buf = s.recv(512).decode(errors="replace")
        try:
            s.close()
            c.close()
        except Exception:
            pass
        line = (buf.split("\r\n")[0] if buf else "(empty)").strip()
        return line.startswith("HTTP/1.1 101"), line, round(time.time() - t0, 2)
    except Exception as e:
        return False, repr(e)[:160], round(time.time() - t0, 2)


def api(method, path, body=None, timeout=45):
    url = API + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "X-API-Key": KEY, "Content-Type": "application/json",
        "User-Agent": "e2b-us1-keepalive/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode(errors="replace")
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")[:300]
    except Exception as e:
        return 0, repr(e)[:200]


def find_sandbox():
    code, body = api("GET", "/sandboxes?limit=50")
    if code != 200:
        return None, "GET /sandboxes -> HTTP %s %s" % (code, body)
    for s in (body if isinstance(body, list) else []):
        if s.get("sandboxID") == SID:
            return s, None
    return None, "sandbox %s not in list (%d shown)" % (SID, len(body or []))


def main():
    log("host=%s sid=%s event=%s force=%s quiet=%s" % (HOST, SID, EVENT, FORCE, QUIET))
    if not SID or not KEY:
        tg("❌ e2b us1 保活没配好：E2B_SANDBOX_ID / E2B_API_KEY 缺\n" + REPO_URL)
        return 2

    ok, line, dt = probe()
    log("[probe] ok=%s %s %.2fs" % (ok, line, dt))
    manual = (EVENT == "workflow_dispatch") and not QUIET

    if ok and not FORCE:
        # 活着也要推窗口，否则 1 小时后被 kill。pause→resume 是唯一能重置 endAt 的动作。
        if not reset_window():
            return 1
        log("RESULT=OK")
        if manual:
            tg("✅ e2b us1 保活正常\n握手 101 / %.2fs\n窗口已推到 resume+1h\n%s" % (dt, REPO_URL))
        return 0

    # 到这里 = 握手失败，先确认沙箱是「暂停」还是「没了」
    sb, err = find_sandbox()
    if err:
        log("[find]", err)
        tg("❌ e2b us1 节点不通，且查不到沙箱\n握手：%s (%.2fs)\n查询：%s\n"
           "沙箱很可能已被回收，需要重建（deploy.cjs，同 tunnel token，域名 UUID 不变）\n%s"
           % (line, dt, err, REPO_URL))
        return 3

    state = sb.get("state")
    log("[find] state=%s endAt=%s" % (state, sb.get("endAt")))
    if state == "paused":
        c, b = api("POST", "/sandboxes/%s/resume" % SID, {"timeout": 3600})
        log("[resume] HTTP %s" % c)
        time.sleep(3)
        ok2, line2, dt2 = probe()
        if ok2:
            tg("⚠️ e2b us1 之前是暂停状态，已自动 resume\n握手 101 / %.2fs\n%s" % (dt2, REPO_URL))
            return 0
        tg("❌ e2b us1 resume 后仍不通\nresume HTTP %s\n握手：%s (%.2fs)\n%s"
           % (c, line2, dt2, REPO_URL))
        return 1

    # running 但打不通：pause→resume 一次，换掉网络栈再看
    reset_window()
    ok3, line3, dt3 = probe()
    if ok3:
        tg("⚠️ e2b us1 握手失败后经 pause/resume 恢复\n现在 101 / %.2fs\n%s" % (dt3, REPO_URL))
        return 0
    tg("❌ e2b us1 不通（沙箱 state=%s，pause/resume 也没救回来）\n握手：%s (%.2fs)\n%s"
       % (state, line3, dt3, REPO_URL))
    return 1


def reset_window():
    """pause → resume，把 endAt 重置到 resume+1h。这是唯一能延长寿命的动作。"""
    c, b = api("POST", "/sandboxes/%s/pause" % SID)
    log("[pause] HTTP %s" % c)
    if c not in (200, 201, 204):
        log("[pause] body:", str(b)[:200])
        return False
    time.sleep(2)
    c2, b2 = api("POST", "/sandboxes/%s/resume" % SID, {"timeout": 3600})
    log("[resume] HTTP %s" % c2)
    if c2 not in (200, 201, 204):
        log("[resume] body:", str(b2)[:200])
        return False
    time.sleep(2)
    return True


if __name__ == "__main__":
    sys.exit(main())
