#!/usr/bin/env python3
"""SubQ 半自动登录的本地网页控制台。

启动：
  python subq_console.py            # 默认 http://127.0.0.1:8790
  PORT=8791 python subq_console.py

页面从 Maildesk（127.0.0.1:7777）加载 hotmail 账号，选中后启动
subq_login.py：浏览器里只需人工点一次 reCAPTCHA，其余自动完成。
"""

import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "subq_login.py"
PAGE = HERE / "console.html"
KEYS = HERE / "keys"
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8790"))
MAILDESK = os.environ.get("MAILDESK", "http://127.0.0.1:7777")

STAGES = ["login", "captcha", "email", "code", "session", "key", "done"]
STAGE_ORDER = {name: i for i, name in enumerate(STAGES)}

accounts_lock = threading.Lock()
accounts_cache = {"at": 0.0, "items": [], "icloud_error": None}
jobs_lock = threading.Lock()
jobs_by_id = {}
job_order = []
current_id = None


# ---------- Maildesk ----------

def maildesk_get(path, timeout=20):
    req = urllib.request.Request(MAILDESK.rstrip("/") + path,
                                 headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def maildesk_post(path, payload, timeout=40):
    req = urllib.request.Request(
        MAILDESK.rstrip("/") + path,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def icloud_accounts():
    return maildesk_get("/api/icloud/accounts", timeout=15).get("accounts", [])


def icloud_aliases(account_id):
    from urllib.parse import urlencode
    return maildesk_get("/api/icloud/aliases?" + urlencode({"account_id": account_id}),
                        timeout=25).get("aliases", [])


def create_icloud_alias(account_id=None):
    accounts = icloud_accounts()
    if not accounts:
        raise RuntimeError("Maildesk 里没有可用的 iCloud 账号。")
    if not account_id:
        account_id = accounts[0]["id"]
    alias = (maildesk_post("/api/icloud/aliases", {"account_id": account_id}).get("alias") or {})
    email = alias.get("email")
    if not email:
        raise RuntimeError("Maildesk 没有返回新的 iCloud 隐藏邮箱。")
    return email


def load_accounts(force=False):
    with accounts_lock:
        if not force and accounts_cache["items"] and time.time() - accounts_cache["at"] < 60:
            return accounts_cache["items"]
    items = []
    icloud_error = None
    try:
        for acc in icloud_accounts():
            for alias in icloud_aliases(acc["id"]):
                if alias.get("active") and alias.get("email"):
                    items.append({"email": alias["email"], "provider": "icloud",
                                  "account_id": acc["id"]})
    except Exception as exc:
        icloud_error = str(exc)
    try:
        payload = maildesk_get("/api/accounts", timeout=15)
        for a in payload.get("accounts", []):
            if a.get("hasToken") and a.get("email"):
                items.append({"email": a["email"], "provider": "hotmail"})
    except Exception:
        pass
    with accounts_lock:
        accounts_cache["items"] = items
        accounts_cache["at"] = time.time()
        accounts_cache["icloud_error"] = icloud_error
    return items


# ---------- Job ----------

def infer_stage(text):
    if "当前页面" in text and "auth.subq.ai" in text:
        return "login"
    if "等待人工完成人机验证" in text:
        return "captcha"
    if "已填写邮箱" in text:
        return "email"
    if "收到验证码" in text:
        return "code"
    if "已进入控制台" in text:
        return "session"
    if "创建 API key" in text:
        return "key"
    if "已保存到" in text:
        return "done"
    return None


class Job:
    def __init__(self, email, signup, key_name, provider="hotmail", account_id=""):
        self.id = "job_%d_%04d" % (int(time.time()), random.randint(0, 9999))
        self.email = email
        self.signup = signup
        self.key_name = key_name
        self.provider = provider
        self.account_id = account_id
        self.state = "running"
        self.stage = "starting"
        self.started_at = time.time()
        self.finished_at = None
        self.key_path = None
        self.key_masked = None
        self.key_chars = None
        self.error = None
        self.lines = []
        self.lock = threading.Lock()
        self.proc = None

    def add(self, text):
        with self.lock:
            self.lines.append({"t": time.strftime("%H:%M:%S"), "text": text})
            if len(self.lines) > 800:
                self.lines = self.lines[-800:]
            stage = infer_stage(text)
            if stage and STAGE_ORDER.get(stage, -1) >= STAGE_ORDER.get(self.stage, -1):
                self.stage = stage
            m = re.search(r"API key 已创建：(\S+)（共 (\d+) 字符）", text)
            if m:
                self.key_masked = m.group(1)
                self.key_chars = int(m.group(2))
            m = re.search(r"已保存到 (.+?)（权限", text)
            if m:
                self.key_path = m.group(1)
            if "失败：" in text or "失败:" in text:
                self.error = text.split("失败", 1)[1].lstrip("：: ").strip()

    def snapshot(self):
        with self.lock:
            return {
                "id": self.id,
                "email": self.email,
                "signup": self.signup,
                "key_name": self.key_name,
                "provider": self.provider,
                "state": self.state,
                "stage": self.stage,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "key_path": self.key_path,
                "key_masked": self.key_masked,
                "key_chars": self.key_chars,
                "error": self.error,
                "lines": list(self.lines),
            }

    def finish(self, code):
        self.finished_at = time.time()
        if self.state == "cancelled":
            return
        if code == 0 and self.key_path:
            self.state = "succeeded"
            self.stage = "done"
        else:
            self.state = "failed"
            if not self.error:
                self.error = "进程退出码 %d" % code


def run_job(job):
    global current_id
    out_dir = KEYS
    out_dir.mkdir(exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", job.email)
    out = out_dir / ("%s-%s.txt" % (safe, time.strftime("%Y%m%d-%H%M%S")))
    cmd = [sys.executable, str(SCRIPT), "--account", job.email, "--no-input",
           "--out", str(out), "--maildesk", MAILDESK]
    if job.signup:
        cmd.append("--signup")
    if job.provider == "icloud":
        cmd += ["--provider", "icloud"]
        if job.account_id:
            cmd += ["--icloud-account", job.account_id]
    if job.key_name:
        cmd += ["--key-name", job.key_name]
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    try:
        proc = subprocess.Popen(cmd, cwd=str(HERE), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1, env=env)
    except Exception as exc:
        job.add("失败：无法启动登录进程：%s" % exc)
        job.finish(1)
        return
    job.proc = proc
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\n")
        if line:
            job.add(line)
    code = proc.wait()
    job.finish(code)
    if job.state == "succeeded":
        job.add("任务完成：key 已写入 %s" % job.key_path)


# ---------- HTTP ----------

def json_response(handler, value, status=200):
    body = json.dumps(value, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


class Handler(BaseHTTPRequestHandler):
    server_version = "SubQConsole/1.0"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            data = PAGE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if url.path == "/api/health":
            try:
                items = load_accounts()
                icloud = sum(1 for a in items if a.get("provider") == "icloud")
                json_response(self, {"maildesk": True, "count": len(items), "icloud": icloud,
                                     "icloud_error": accounts_cache.get("icloud_error")})
            except Exception as exc:
                json_response(self, {"maildesk": False, "error": str(exc)})
            return
        if url.path == "/api/accounts":
            query = parse_qs(url.query)
            q = (query.get("q", [""])[0] or "").strip().lower()
            provider = (query.get("provider", [""])[0] or "").strip().lower()
            try:
                offset = max(0, int(query.get("offset", ["0"])[0]))
                limit = min(200, max(1, int(query.get("limit", ["50"])[0])))
            except ValueError:
                offset, limit = 0, 50
            try:
                items = load_accounts()
            except Exception as exc:
                json_response(self, {"error": "Maildesk 不可用：%s" % exc}, 502)
                return
            if provider in ("icloud", "hotmail"):
                items = [a for a in items if a.get("provider") == provider]
            if q:
                items = [a for a in items if q in a["email"].lower()]
            page = [{"email": a["email"], "provider": a.get("provider"),
                     "account_id": a.get("account_id", "")}
                    for a in items[offset:offset + limit]]
            json_response(self, {"total": len(items), "offset": offset, "limit": limit, "items": page})
            return
        if url.path == "/api/jobs/current":
            with jobs_lock:
                job = jobs_by_id.get(current_id) if current_id else None
            history = []
            with jobs_lock:
                for jid in reversed(job_order[-8:]):
                    j = jobs_by_id.get(jid)
                    if j:
                        s = j.snapshot()
                        s["lines"] = s["lines"][-1:]
                        history.append(s)
            json_response(self, {"job": job.snapshot() if job else None, "history": history})
            return
        m = re.match(r"^/api/jobs/([A-Za-z0-9_]+)/key$", url.path)
        if m:
            with jobs_lock:
                job = jobs_by_id.get(m.group(1))
            if not job or not job.key_path:
                json_response(self, {"error": "没有可读取的 key"}, 404)
                return
            path = Path(job.key_path)
            try:
                resolved = path.resolve()
                if KEYS.resolve() not in resolved.parents and resolved.parent != KEYS.resolve():
                    raise ValueError("路径非法")
                data = resolved.read_bytes()
            except Exception as exc:
                json_response(self, {"error": str(exc)}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        m = re.match(r"^/api/jobs/([A-Za-z0-9_]+)/credentials$", url.path)
        if m:
            with jobs_lock:
                job = jobs_by_id.get(m.group(1))
            if not job:
                json_response(self, {"error": "任务不存在"}, 404)
                return
            path = HERE / "accounts.txt"
            found = None
            if path.exists():
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    parts = line.split("----")
                    if parts and parts[0].strip().lower() == job.email.lower() and len(parts) > 1:
                        found = {
                            "email": parts[0].strip(),
                            "password": parts[1].strip(),
                            "saved_at": parts[2].strip() if len(parts) > 2 else "",
                            "mode": parts[3].strip() if len(parts) > 3 else "",
                        }
                        break
            if not found:
                json_response(self, {"error": "本地还没有该邮箱的密码记录"}, 404)
            else:
                json_response(self, found)
            return
        json_response(self, {"error": "接口不存在"}, 404)

    def do_POST(self):
        global current_id
        url = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            json_response(self, {"error": "请求格式无效"}, 400)
            return

        if url.path == "/api/jobs":
            email = str(body.get("email") or "").strip()
            signup = bool(body.get("signup"))
            key_name = str(body.get("key_name") or "").strip()
            provider = str(body.get("provider") or "").strip().lower()
            account_id = str(body.get("account_id") or "").strip()
            if not email or "@" not in email:
                json_response(self, {"error": "请选择邮箱"}, 400)
                return
            try:
                by_email = {a["email"].lower(): a for a in load_accounts()}
            except Exception as exc:
                json_response(self, {"error": "Maildesk 不可用：%s" % exc}, 502)
                return
            item = by_email.get(email.lower())
            if not item:
                json_response(self, {"error": "该邮箱不在 Maildesk 的可用列表里"}, 400)
                return
            provider = provider or item.get("provider") or "hotmail"
            account_id = account_id or item.get("account_id") or ""
            with jobs_lock:
                running = jobs_by_id.get(current_id) if current_id else None
                if running and running.state == "running":
                    json_response(self, {"error": "已有任务在运行"}, 409)
                    return
                job = Job(email, signup, key_name, provider, account_id)
                jobs_by_id[job.id] = job
                job_order.append(job.id)
                current_id = job.id
            threading.Thread(target=run_job, args=(job,), daemon=True).start()
            json_response(self, {"id": job.id})
            return

        if url.path == "/api/icloud/aliases":
            try:
                email = create_icloud_alias(str(body.get("account_id") or "").strip() or None)
            except Exception as exc:
                json_response(self, {"error": "新建 iCloud 隐藏邮箱失败：%s" % exc}, 502)
                return
            with accounts_lock:
                accounts_cache["at"] = 0.0
            json_response(self, {"email": email})
            return

        if url.path == "/api/jobs/cancel":
            with jobs_lock:
                job = jobs_by_id.get(current_id) if current_id else None
            if not job or job.state != "running":
                json_response(self, {"error": "没有正在运行的任务"}, 400)
                return
            job.state = "cancelled"
            if job.proc:
                try:
                    job.proc.terminate()
                except Exception:
                    pass
            job.add("已请求取消任务")
            json_response(self, {"ok": True})
            return

        json_response(self, {"error": "接口不存在"}, 404)


def main():
    if not PAGE.exists():
        print("缺少 console.html")
        return 1
    KEYS.mkdir(exist_ok=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print("SubQ 控制台：http://%s:%d" % (HOST, PORT), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
