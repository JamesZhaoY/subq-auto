#!/usr/bin/env python3
"""SubQ 半自动登录 + API key 创建。

邮箱与验证码默认来自本机 Maildesk（http://127.0.0.1:7777）里的 hotmail 账号
或 iCloud 隐藏邮箱：
  - 登录邮箱从 Maildesk 账号列表里选；
  - 验证码从该账号的收件箱 / 垃圾邮件里读。

人工只需在可见的 Chrome 窗口里完成一次 reCAPTCHA；其余步骤
（提交邮箱、读取验证码、完成认证、创建 key、落盘）自动执行。

用法：
  ./run.sh --account you@example.com
  ./run.sh --account you@example.com --signup
  ./run.sh --list-accounts
"""

import argparse
import getpass
import json
import os
import random
import re
import secrets
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

CONSOLE = "https://console.subq.ai/"
AUTH_HOST = "auth.subq.ai"
PLATFORM_API = "https://platform.api.subq.ai"
MODEL_API = "https://api.subq.ai/v1"
DEFAULT_MAILDESK = "http://127.0.0.1:7777"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# Auth0 的邮件验证码长度随租户配置，SubQ 这里是 8 位；范围放宽到 4–10 位。
CODE_RE = re.compile(r"(?<!\d)(\d{6,10})(?!\d)")
HERE = Path(__file__).resolve().parent
INTERACTIVE = True


def ask(prompt):
    if not INTERACTIVE:
        raise RuntimeError("非交互模式：需要人工输入（" + prompt.strip("：: ") + "）")
    return input(prompt)


def ask_password(prompt):
    if not INTERACTIVE:
        raise RuntimeError("非交互模式：需要密码，但本地没有该邮箱的密码记录")
    return getpass.getpass(prompt)


ACCOUNTS_FILE = HERE / "accounts.txt"


def read_account_rows(path=None):
    path = Path(path or ACCOUNTS_FILE)
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and "----" in line:
                rows.append(line)
    return rows


def load_saved_password(email):
    for line in read_account_rows():
        parts = line.split("----")
        if parts[0].strip().lower() == email.lower() and len(parts) > 1:
            return parts[1].strip()
    return None


def save_account(email, password, mode):
    path = ACCOUNTS_FILE
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    line = f"{email}----{password}----{now}----{mode}"
    rows = []
    found = False
    for old in read_account_rows(path):
        if old.split("----")[0].strip().lower() == email.lower():
            rows.append(line)
            found = True
        else:
            rows.append(old)
    if not found:
        rows.append(line)
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def safe_name(value):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value or "").strip("_") or "account"


def choose_profile(profile_arg, signup, email):
    """注册时不要复用默认的长期登录态目录，按邮箱单独用干净目录。"""
    profile = Path(profile_arg).expanduser()
    default_profile = (HERE / ".profile").expanduser()
    if signup and profile.resolve() == default_profile.resolve():
        label = safe_name(email) if email else time.strftime("%Y%m%d-%H%M%S")
        return (HERE / ".profiles" / ("signup-" + label)).expanduser(), True
    return profile, False


def generate_password():
    alphabet = string.ascii_letters + string.digits
    while True:
        password = "SubQ" + "".join(secrets.choice(alphabet) for _ in range(14))
        if (re.search(r"[a-z]", password) and re.search(r"[A-Z]", password)
                and re.search(r"\d", password)):
            return password


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def banner():
    print("\n" + "=" * 64)
    print(" SubQ 半自动登录")
    print(" 浏览器打开后，请完成人机验证（勾选 I'm not a robot）。")
    print(" 检测到验证通过后，其余步骤全自动完成。")
    print("=" * 64 + "\n", flush=True)


# ---------- HTTP 小工具 ----------

def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace"), resp.headers.get("Content-Type", "")


def http_post_json(url, payload, timeout=30):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST", headers={
        "User-Agent": UA,
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


# ---------- Maildesk 账号 ----------

def maildesk_accounts(base):
    raw, _ = http_get(base.rstrip("/") + "/api/accounts", timeout=10)
    return json.loads(raw).get("accounts", [])


def resolve_account(base, wanted):
    accounts = maildesk_accounts(base)
    ready = [a for a in accounts if a.get("hasToken")]
    by_email = {a.get("email", "").lower(): a for a in accounts}
    if wanted:
        account = by_email.get(wanted.lower())
        if not account:
            raise RuntimeError(f"Maildesk 里没有这个邮箱：{wanted}")
        if not account.get("hasToken"):
            raise RuntimeError(f"该邮箱在 Maildesk 里没有可用令牌：{wanted}")
        return account, accounts
    log(f"Maildesk 账号 {len(accounts)} 个（可用 {len(ready)} 个），前 20 个：")
    for i, a in enumerate(ready[:20]):
        print(f"  [{i}] {a.get('email')}")
    answer = ask("输入序号或邮箱：").strip()
    if answer.isdigit() and int(answer) < len(ready):
        return ready[int(answer)], accounts
    account = by_email.get(answer.lower())
    if not account:
        raise RuntimeError(f"Maildesk 里没有这个邮箱：{answer}")
    return account, accounts


def list_accounts(base, limit):
    accounts = maildesk_accounts(base)
    ready = [a for a in accounts if a.get("hasToken")]
    print(f"共 {len(accounts)} 个账号，可用 {len(ready)} 个。")
    for i, a in enumerate(ready[:limit]):
        print(f"  [{i}] {a.get('email')}")


# ---------- 取邮件 ----------

def graph_messages_url(folder, limit=15):
    select = "id,subject,from,toRecipients,receivedDateTime,bodyPreview,isRead,body"
    query = urllib.parse.urlencode({
        "$select": select,
        "$top": str(limit),
        "$orderby": "receivedDateTime desc",
    }, quote_via=urllib.parse.quote)
    return f"https://graph.microsoft.com/v1.0/me/mailFolders/{folder}/messages?{query}"


def maildesk_messages(base, email):
    messages = []
    for folder in ("inbox", "junkemail"):
        raw = http_post_json(base.rstrip("/") + "/api/mail",
                             {"email": email, "url": graph_messages_url(folder)}, timeout=30)
        payload = json.loads(raw)
        if isinstance(payload, dict):
            messages.extend(payload.get("value") or [])
    return messages, ""


# ---------- Maildesk iCloud ----------

ICLOUD_DOMAINS = ("@icloud.com", "@me.com", "@mac.com")
_ICLOUD_BODIES = {}


def http_get_json(url, timeout=30):
    raw, _ = http_get(url, timeout=timeout)
    return json.loads(raw)


def icloud_accounts(base):
    return http_get_json(base.rstrip("/") + "/api/icloud/accounts", timeout=15).get("accounts", [])


def icloud_aliases(base, account_id):
    query = urllib.parse.urlencode({"account_id": account_id})
    return http_get_json(base.rstrip("/") + "/api/icloud/aliases?" + query,
                         timeout=20).get("aliases", [])


def icloud_create_alias(base, account_id):
    raw = http_post_json(base.rstrip("/") + "/api/icloud/aliases",
                         {"account_id": account_id}, timeout=40)
    alias = (json.loads(raw).get("alias") or {}).get("email")
    if not alias:
        raise RuntimeError("Maildesk 没有返回新的 iCloud 隐藏邮箱。")
    return alias


def icloud_resolve_account(base, alias_email, account_id=None):
    accounts = icloud_accounts(base)
    if not accounts:
        raise RuntimeError("Maildesk 里没有可用的 iCloud 账号。")
    if account_id:
        for a in accounts:
            if a.get("id") == account_id:
                return a
        raise RuntimeError(f"Maildesk 里没有这个 iCloud 账号：{account_id}")
    for a in accounts:
        try:
            if any(x.get("email", "").lower() == alias_email.lower()
                   for x in icloud_aliases(base, a["id"])):
                return a
        except Exception:
            continue
    raise RuntimeError(f"Maildesk 的 iCloud 账号里找不到邮箱：{alias_email}")


def icloud_messages(base, account_id, alias):
    query = urllib.parse.urlencode({"account_id": account_id, "alias": alias})
    payload = http_get_json(base.rstrip("/") + "/api/icloud/inbox?" + query, timeout=60)
    messages = payload.get("messages") or []
    # 网页会话取件只有摘要；对靠前的邮件逐封取正文（有缓存，轮询时不会重复请求）。
    for m in messages[:8]:
        if not isinstance(m, dict) or m.get("body") or not m.get("uid"):
            continue
        key = f"{account_id}:{m['uid']}"
        if key in _ICLOUD_BODIES:
            m["body"] = _ICLOUD_BODIES[key]
            continue
        try:
            query2 = urllib.parse.urlencode({
                "account_id": account_id,
                "uid": m["uid"],
                "folder": m.get("folder") or "INBOX",
            })
            detail = http_get_json(base.rstrip("/") + "/api/icloud/message?" + query2, timeout=60)
            body = detail.get("body") if isinstance(detail, dict) else None
            if body:
                _ICLOUD_BODIES[key] = body
                m["body"] = body
        except Exception:
            continue
    return messages, payload.get("notice") or ""


def detect_provider(email, explicit="auto"):
    if explicit and explicit != "auto":
        return explicit
    low = (email or "").lower()
    return "icloud" if any(low.endswith(d) for d in ICLOUD_DOMAINS) else "hotmail"


def with_json_params(url):
    parsed = urllib.parse.urlsplit(url)
    params = [p for p in parsed.query.split("&") if p]
    names = {p.split("=", 1)[0] for p in params}
    if "format" not in names:
        params.append("format=json")
    if "body" not in names:
        params.append("body=1")
    if "limit" not in names:
        params.append("limit=10")
    if "days" not in names:
        params.append("days=3")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "&".join(params), parsed.fragment))


def pickup_messages(url):
    raw, _ = http_get(with_json_params(url), timeout=20)
    try:
        payload = json.loads(raw)
    except Exception:
        return None, raw
    messages = []
    if isinstance(payload, list):
        messages = payload
    elif isinstance(payload, dict):
        for key in ("messages", "emails", "items", "results"):
            if isinstance(payload.get(key), list):
                messages = payload[key]
                break
        else:
            for key in ("data", "inbox", "mailbox"):
                inner = payload.get(key)
                if isinstance(inner, list):
                    messages = inner
                    break
                if isinstance(inner, dict):
                    for k2 in ("messages", "emails", "items"):
                        if isinstance(inner.get(k2), list):
                            messages = inner[k2]
                            break
    return messages, raw


# ---------- 从邮件里提验证码 ----------

def html_to_text(value):
    if not value:
        return ""
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", value, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text)


def message_text(m):
    if not isinstance(m, dict):
        return str(m)
    parts = []
    for key in ("subject", "preview", "bodyPreview", "text", "snippet"):
        v = m.get(key)
        if isinstance(v, str) and v:
            parts.append(v)
    body = m.get("body")
    if isinstance(body, dict):
        parts.append(html_to_text(body.get("content")))
    elif isinstance(body, str):
        parts.append(html_to_text(body))
    frm = m.get("from")
    if isinstance(frm, dict):
        addr = frm.get("emailAddress") or {}
        if isinstance(addr, dict) and addr.get("address"):
            parts.append(addr["address"])
    return " ".join(parts)


def message_sig(m):
    if not isinstance(m, dict):
        return str(m)[:160]
    for key in ("id", "uid", "message_id", "internet_message_id"):
        v = m.get(key)
        if v:
            return str(v)
    when = m.get("received_at") or m.get("date") or m.get("receivedDateTime") or ""
    return f"{when}|{message_text(m)[:160]}"


def message_time(m):
    if not isinstance(m, dict):
        return ""
    return str(m.get("received_at") or m.get("date") or m.get("receivedDateTime") or "")


def find_code_in_text(text):
    # 关键词后取完整的数字串（不能截断成固定 6 位），SubQ 的验证码是 8 位。
    for pattern in (
        r"(?:verification code|one-time code|login code|code is|验证码|sign[ -]?in code)[^0-9]{0,40}(\d{4,10})(?!\d)",
        r"(?:code|verification|验证码|sign[ -]?in)[^0-9]{0,40}(\d{4,10})(?!\d)",
    ):
        m = re.search(pattern, text, re.I)
        if m:
            return m.group(1)
    m = CODE_RE.search(text)
    return m.group(1) if m else None


def pick_code(messages, raw):
    if messages:
        ordered = sorted(messages, key=message_time, reverse=True)
        for pattern in (r"subq|subquadratic", r"auth0|verification|verify|code|sign[ -]?in|登录|验证码"):
            for m in ordered:
                text = message_text(m)
                if re.search(pattern, text, re.I):
                    code = find_code_in_text(text)
                    if code:
                        return code, text[:240], message_sig(m)
        for m in ordered:
            text = message_text(m)
            code = find_code_in_text(text)
            if code:
                return code, text[:240], message_sig(m)
        return None, "", None
    text = html_to_text(raw)
    if re.search(r"subq|verification|code|验证码", text, re.I):
        code = find_code_in_text(text)
        if code:
            return code, text[:240], None
    return None, "", None


def snapshot(fetch):
    try:
        messages, _ = fetch()
        if messages is None:
            return set()
        return {message_sig(m) for m in messages}
    except Exception as exc:
        log(f"预读邮件失败（不影响后续重试）：{exc}")
        return set()


def wait_for_code(fetch, baseline, timeout=180, interval=5):
    deadline = time.time() + timeout
    last_error = None
    tries = 0
    while time.time() < deadline:
        tries += 1
        try:
            messages, raw = fetch()
            if messages is None:
                code, text, sig = pick_code(None, raw)
                if code and (sig is None or sig not in baseline or not baseline):
                    log(f"收到验证码：{code}  邮件：{text[:240]}")
                    return code
            else:
                fresh = [m for m in messages if message_sig(m) not in baseline]
                code, text, sig = pick_code(fresh, "")
                if code:
                    log(f"收到验证码：{code}  邮件：{text[:240]}")
                    return code
            if tries % 6 == 1:
                log("还没有验证码邮件，5 秒后重试…")
            last_error = None
        except Exception as exc:
            last_error = exc
            log(f"读取邮件失败：{exc}")
        time.sleep(interval)
    if last_error:
        log(f"读邮件最终失败：{last_error}")
    return None


# ---------- 浏览器步骤 ----------

def captcha_token(page):
    try:
        value = page.evaluate("""() => {
            try {
                if (window.grecaptcha && window.grecaptcha.getResponse) {
                    const r = window.grecaptcha.getResponse();
                    if (r) return r;
                }
            } catch (e) {}
            const el = document.querySelector('input[name=captcha]');
            return el ? el.value : '';
        }""")
        return value or ""
    except Exception:
        return ""


def visible_errors(page):
    out = []
    for sel in ("[data-ulp-error-text='true']", "[id^='error-element-']", "[role=alert]"):
        loc = page.locator(sel)
        for i in range(min(loc.count(), 5)):
            try:
                item = loc.nth(i)
                if not item.is_visible():
                    continue
                t = item.inner_text().strip()
            except Exception:
                continue
            if t and t not in out:
                out.append(t)
    return out


def captcha_required(page):
    try:
        if page.locator("[data-captcha-provider]").count() > 0:
            return True
        return "not a robot" in page.inner_text("body").lower()
    except Exception:
        return False


def wait_captcha(page, timeout):
    log("等待人工完成人机验证…（在 Chrome 窗口里勾选）")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if captcha_token(page):
            log("人机验证已通过，自动继续。")
            return True
        if "/u/login/identifier" not in page.url and "/u/signup/identifier" not in page.url:
            return True
        time.sleep(1)
    log("等待人机验证超时。")
    return False


def fill_identifier(page, email, signup):
    selector = "input#email" if signup else "input#username"
    page.wait_for_selector(selector, timeout=30000)
    page.fill(selector, email)


def submit(page):
    try:
        page.click("button[type=submit]", timeout=5000)
    except Exception:
        pass
    page.wait_for_timeout(1500)


def detect_step(page):
    url = page.url
    # 验证码类页面的 URL 必须先判，否则会被 "/u/login/password" 前缀或
    # 页面上的密码型输入框（OTP 输入框也可能是 type=password）误判为密码页。
    if any(k in url for k in (
        "passwordless-email-challenge", "passwordless-email-otp",
        "/u/login/passwordless", "/u/login/email-otp", "/u/login/code",
        "/u/signup/code", "/u/signup/email-otp", "/u/signup/email-verification",
    )):
        return "code"
    if "/u/signup/password" in url:
        return "signup_password"
    if "/u/login/password" in url:
        return "password"
    if page.locator("input[type=password]:visible").count() > 0:
        return "signup_password" if "/signup" in url else "password"
    if page.locator("input[name=code]").count() > 0 or page.locator("input[autocomplete='one-time-code']").count() > 0:
        return "code"
    return "unknown"


def fill_code(page, code):
    boxes = page.locator("input[maxlength='1']")
    if boxes.count() >= 4:
        boxes.first.click()
        page.keyboard.type(code, delay=80)
        return True
    field = None
    for sel in ("input[name=code]", "input[autocomplete='one-time-code']",
                "input[inputmode='numeric']", "input[type=password]:visible"):
        loc = page.locator(sel)
        if loc.count() > 0:
            field = loc.first
            break
    if field is None:
        loc = page.locator("input:visible")
        if loc.count() == 0:
            log("验证码页没有找到输入框。")
            return False
        field = loc.first
    attrs = {}
    for attr in ("name", "type", "maxlength", "autocomplete", "inputmode"):
        try:
            value = field.get_attribute(attr)
        except Exception:
            value = None
        if value:
            attrs[attr] = value
    log(f"验证码输入框：{attrs}，填入 {len(code)} 位")
    try:
        field.fill(code)
    except Exception as exc:
        log(f"直接填充失败（{exc}），改用键盘输入")
        field.click()
        page.keyboard.type(code, delay=60)
    return True


def wait_console(page, timeout=90000):
    deadline = time.time() + timeout / 1000
    while time.time() < deadline:
        if page.url.startswith(CONSOLE):
            return True
        time.sleep(0.5)
    return False


def maybe_click_continue(page):
    for name in ("Accept", "Continue", "Allow", "Got it"):
        btn = page.get_by_role("button", name=name, exact=True)
        if btn.count() > 0 and btn.first.is_visible():
            btn.first.click()
            page.wait_for_timeout(1500)
            return True
    return False


def read_access_token(page):
    script = """() => {
        const out = [];
        for (const store of [localStorage, sessionStorage]) {
            for (let i = 0; i < store.length; i++) {
                const k = store.key(i);
                if (k && k.includes('@@auth0spajs@@')) out.push([k, store.getItem(k)]);
            }
        }
        return out;
    }"""
    try:
        entries = page.evaluate(script) or []
    except Exception as exc:
        log(f"读取会话缓存失败：{exc}")
        return None

    def walk(obj):
        if isinstance(obj, dict):
            if isinstance(obj.get("access_token"), str) and obj["access_token"]:
                return obj
            for v in obj.values():
                r = walk(v)
                if r:
                    return r
        elif isinstance(obj, list):
            for v in obj:
                r = walk(v)
                if r:
                    return r
        return None

    best = None
    for key, raw in entries:
        try:
            body = json.loads(raw)
        except Exception:
            continue
        found = walk(body)
        if not found:
            continue
        if "auth.subq.ai" in key:
            return found["access_token"]
        best = best or found["access_token"]
    return best


# ---------- API key ----------

def api_request(method, path, token, body=None, timeout=30, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": UA,
    }
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(PLATFORM_API + path, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def pick_org(token):
    """控制台把所选组织放在 X-Organization-Id 头里，组织列表来自 /v1/organizations。"""
    status, raw = api_request("GET", "/v1/organizations", token)
    if status >= 300:
        log(f"读取组织列表返回 HTTP {status}：{raw[:200]}")
        return None
    try:
        payload = json.loads(raw)
    except Exception:
        log(f"组织列表不是 JSON：{raw[:200]}")
        return None
    if isinstance(payload, dict):
        items = payload.get("organizations") or payload.get("data") or payload.get("items") or []
    else:
        items = payload or []
    for org in items:
        if not isinstance(org, dict):
            continue
        org_id = org.get("id") or org.get("org_id")
        if org_id:
            label = org.get("name") or org.get("org_name") or ""
            log(f"使用组织：{label}（{org_id}）")
            return str(org_id)
    log("组织列表为空。")
    return None


def find_raw_key(obj):
    if isinstance(obj, dict):
        v = obj.get("raw_key")
        if isinstance(v, str) and v.strip():
            return v
        for v in obj.values():
            r = find_raw_key(v)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_raw_key(v)
            if r:
                return r
    return None


def create_key(token, name):
    org_id = pick_org(token)
    headers = {"X-Organization-Id": org_id} if org_id else {}
    payloads = [{"name": name}]
    if org_id:
        payloads.append({"name": name, "orgId": org_id})
    status, raw = None, ""
    for body in payloads:
        status, raw = api_request("POST", "/v1/organization/api-keys", token, body,
                                  headers=headers)
        log(f"创建 API key 返回 HTTP {status}")
        if status < 300:
            break
        if not org_id or ("orgId" not in raw and "org_id" not in raw):
            break
    if status >= 300:
        raise RuntimeError(f"创建失败：HTTP {status} {raw[:400]}")
    try:
        payload = json.loads(raw)
    except Exception:
        raise RuntimeError(f"创建返回非 JSON：{raw[:400]}")
    key = find_raw_key(payload)
    if not key:
        keys = list(payload.keys()) if isinstance(payload, dict) else type(payload).__name__
        raise RuntimeError(f"响应里没有找到 raw_key，字段：{keys}")
    return key


def save_key(path, key, name, email):
    path = Path(path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        f"SUBQ_API_KEY={key}\n"
        f"SUBQ_API_KEY_NAME={name}\n"
        f"SUBQ_ACCOUNT_EMAIL={email}\n"
        f"CREATED_AT={time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n"
        f"BASE_URL={MODEL_API}\n"
    )
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def verify_key(key):
    req = urllib.request.Request(MODEL_API + "/models", headers={
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": UA,
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    log(f"验证 key：GET {MODEL_API}/models -> HTTP {status}")
    return status


# ---------- 主流程 ----------

def run(args):
    banner()
    shots = HERE / "shots"
    shots.mkdir(exist_ok=True)

    email = (args.account or args.email or "").strip()
    fetch = None
    baseline = set()
    provider = detect_provider(email, args.provider)
    icloud_account_id = args.icloud_account or ""

    if args.pickup:
        fetch = lambda: pickup_messages(args.pickup)
    elif provider == "icloud":
        if args.new_alias and args.signup:
            if not icloud_account_id:
                accounts = icloud_accounts(args.maildesk)
                if not accounts:
                    raise RuntimeError("Maildesk 里没有可用的 iCloud 账号。")
                icloud_account_id = accounts[0]["id"]
            email = icloud_create_alias(args.maildesk, icloud_account_id)
            log(f"已新建 iCloud 隐藏邮箱：{email}")
        if email:
            if not icloud_account_id:
                icloud_account_id = icloud_resolve_account(
                    args.maildesk, email, icloud_account_id)["id"]
            fetch = lambda: icloud_messages(args.maildesk, icloud_account_id, email)
    elif email:
        fetch = lambda: maildesk_messages(args.maildesk, email)
    if fetch is not None and not args.dry_run:
        log(f"读取 {email or '取件地址'} 的邮件，记录登录前的基线…")
        baseline = snapshot(fetch)
        log(f"已有邮件 {len(baseline)} 封作为基线。")

    # 注册不能复用长期登录态目录，否则脚本会跳过登录、把 key 建到旧账号上。
    profile, isolated = choose_profile(args.profile, args.signup, email)
    if isolated:
        log(f"注册使用独立浏览器目录：{profile}")
        if (profile / "Default" / "Local Storage" / "leveldb").exists():
            log("注意：该目录里已有浏览器数据；若要完全重新注册，请先删除它。")
    profile.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            channel="chrome",
            headless=False,
            # 不固定 viewport：固定尺寸会让 Playwright 在启动后强制调整窗口，
            # 表现为窗口刚打开就“跳”一下。交给 --start-maximized 决定大小。
            no_viewport=True,
            locale="en-US",
            args=["--start-maximized", "--no-first-run", "--no-default-browser-check"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.bring_to_front()
        except Exception:
            pass

        page.goto(CONSOLE, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(6000)
        page.bring_to_front()
        log(f"当前页面：{page.url}")

        if args.dry_run:
            path = shots / "dry-run.png"
            page.screenshot(path=str(path))
            log(f"dry-run：当前页面 {page.url}，截图 {path}")
            ctx.close()
            return 0

        need_login = AUTH_HOST in page.url
        if not need_login:
            if read_access_token(page):
                log("检测到已有登录会话，跳过登录。")
            else:
                log("控制台未登录，触发登录…")
                for name in ("Sign in", "Sign in again", "Log in"):
                    btn = page.get_by_role("button", name=name)
                    if btn.count() > 0:
                        btn.first.click()
                        page.wait_for_timeout(4000)
                        break
                need_login = AUTH_HOST in page.url

        if need_login:
            if not email:
                if provider == "icloud":
                    accounts = icloud_accounts(args.maildesk)
                    if not accounts:
                        raise RuntimeError("Maildesk 里没有可用的 iCloud 账号。")
                    icloud_account_id = icloud_account_id or accounts[0]["id"]
                    aliases = [a for a in icloud_aliases(args.maildesk, icloud_account_id)
                               if a.get("active")]
                    if not aliases:
                        raise RuntimeError("该 iCloud 账号没有可用的隐藏邮箱；可加 --new-alias 新建。")
                    email = aliases[0]["email"]
                    fetch = lambda: icloud_messages(args.maildesk, icloud_account_id, email)
                else:
                    account, _ = resolve_account(args.maildesk, None)
                    email = account.get("email", "")
                    fetch = lambda: maildesk_messages(args.maildesk, email)
                baseline = snapshot(fetch)
            if args.signup and "/u/login/" in page.url:
                link = page.locator("a[href*='/u/signup/identifier']")
                if link.count() > 0:
                    link.first.click()
                    page.wait_for_timeout(2500)
                else:
                    log("没找到 Sign up 链接，请在浏览器里手动切到注册页。")
            on_signup = "/u/signup/" in page.url
            fill_identifier(page, email, on_signup)
            log(f"已填写邮箱：{email}")
            if captcha_required(page) and not wait_captcha(page, args.captcha_timeout):
                page.screenshot(path=str(shots / "captcha-timeout.png"))
                raise RuntimeError("人机验证未完成。")
            submit(page)
            page.wait_for_timeout(2500)

            handled_password = False
            handled_code = False
            for stage in range(5):
                if page.url.startswith(CONSOLE):
                    break
                step = detect_step(page)
                log(f"下一步：{step}  ({page.url})")

                if step == "unknown":
                    errs = visible_errors(page)
                    if errs:
                        log("页面错误：" + " / ".join(errs))
                    if stage == 0:
                        page.screenshot(path=str(shots / "step-unknown.png"))
                        joined = " ".join(errs).lower()
                        if "no account" in joined or "does not exist" in joined:
                            raise RuntimeError("该邮箱在 SubQ 没有账号；可加 --signup 先注册。")
                        raise RuntimeError("无法识别的登录步骤，已截图：" + str(shots / "step-unknown.png"))
                    break

                if step in ("password", "signup_password") and not handled_password:
                    password = args.password or load_saved_password(email)
                    generated = False
                    if not password and step == "signup_password":
                        password = generate_password()
                        generated = True
                    if not password:
                        if not INTERACTIVE:
                            raise RuntimeError(
                                "该邮箱要求密码登录，但本地没有密码记录。"
                                "如该邮箱尚未在 SubQ 注册，请改用【注册】模式；"
                                "否则请用命令行 --password 提供密码。")
                        password = ask_password("SubQ 密码：")
                    if step == "signup_password":
                        path = save_account(email, password, "signup")
                        label = "随机密码" if generated else "密码"
                        log(f"{label}（{len(password)} 位）已记录到 {path}")
                    page.locator("input[type=password]:visible").first.fill(password)
                    submit(page)
                    page.wait_for_timeout(2500)
                    handled_password = True
                    continue

                if step == "code" and not handled_code:
                    field_present = (
                        page.locator("input[name=code]").count() > 0
                        or page.locator("input[autocomplete='one-time-code']").count() > 0
                        or page.locator("input[inputmode='numeric']").count() > 0
                        or page.locator("input[type=password]:visible").count() > 0
                        or page.locator("input[maxlength='1']").count() >= 4
                    )
                    if not field_present:
                        break
                    log("已进入验证码页面，开始读验证码…")
                    if fetch is None:
                        code = ask("请输入邮件验证码：").strip()
                    else:
                        code = wait_for_code(fetch, baseline, timeout=args.mail_timeout)
                        if not code:
                            code = ask("自动读码失败，请手动输入验证码：").strip()
                    attempts = 3
                    for attempt in range(attempts):
                        if not fill_code(page, code):
                            raise RuntimeError("验证码页没有可填写的输入框。")
                        submit(page)
                        ok = False
                        errs = []
                        for _ in range(8):
                            page.wait_for_timeout(1000)
                            if detect_step(page) != "code":
                                ok = True
                                break
                            errs = visible_errors(page)
                            if errs:
                                break
                        if ok:
                            break
                        if errs:
                            log("验证码未通过：" + " / ".join(errs))
                        else:
                            log("提交后仍停留在验证码页，重新读取最新验证码…")
                        if attempt == attempts - 1:
                            raise RuntimeError("验证码多次未通过。")
                        if fetch is None:
                            code = ask("请输入新的验证码：").strip()
                        else:
                            code = wait_for_code(fetch, baseline, timeout=90)
                            if not code:
                                raise RuntimeError("没等到新的验证码邮件。")
                    handled_code = True
                    continue

                if step == "code" and handled_code:
                    break

                if maybe_click_continue(page):
                    continue
                break

            for _ in range(6):
                if page.url.startswith(CONSOLE):
                    break
                if not maybe_click_continue(page):
                    break

            if not wait_console(page, timeout=90000):
                errs = visible_errors(page)
                if errs:
                    log("页面错误：" + " / ".join(errs))
                page.screenshot(path=str(shots / "login-failed.png"))
                raise RuntimeError(f"登录未完成，当前页面：{page.url}")

        page.wait_for_timeout(6000)
        log("已进入控制台，读取会话…")
        token = None
        for _ in range(15):
            token = read_access_token(page)
            if token:
                break
            page.wait_for_timeout(1000)
        if not token:
            page.screenshot(path=str(shots / "no-token.png"))
            raise RuntimeError("没有在本地存储里找到 access_token。")

        name = args.key_name or f"cli-{time.strftime('%Y%m%d-%H%M%S')}"
        log(f"创建 API key：{name}")
        key = create_key(token, name)
        log(f"API key 已创建：{key[:10]}…{key[-4:]}（共 {len(key)} 字符）")
        path = save_key(args.out, key, name, email or "")
        log(f"已保存到 {path}（权限 600）")
        if args.verify:
            status = verify_key(key)
            if status in (401, 403):
                log("警告：用新 key 调 /v1/models 返回鉴权失败，请检查。")
        ctx.close()
        return 0


def main():
    ap = argparse.ArgumentParser(description="SubQ 半自动登录并创建 API key（邮箱与验证码来自 Maildesk）")
    ap.add_argument("--account", help="Maildesk 里的邮箱：hotmail 或 iCloud 隐藏邮箱")
    ap.add_argument("--email", help="同 --account（兼容旧用法）")
    ap.add_argument("--maildesk", default=DEFAULT_MAILDESK, help="Maildesk 地址，默认 http://127.0.0.1:7777")
    ap.add_argument("--provider", choices=["auto", "hotmail", "icloud"], default="auto",
                    help="邮箱服务商；默认按域名判断（@icloud.com 走 iCloud）")
    ap.add_argument("--icloud-account", help="Maildesk iCloud 账号 ID（如 acc_0b221eeb）；不传会自动查找")
    ap.add_argument("--new-alias", action="store_true",
                    help="注册时先通过 Maildesk 新建一个 iCloud 隐藏邮箱并改用该地址")
    ap.add_argument("--list-accounts", nargs="?", type=int, const=20, metavar="N", help="列出前 N 个可用邮箱后退出")
    ap.add_argument("--pickup", help="可选：iCloud 取件地址；不给则从 Maildesk 读收件箱")
    ap.add_argument("--password", default=os.environ.get("SUBQ_PASSWORD"),
                    help="密码（若登录走密码；注册时作为新密码；也可用环境变量 SUBQ_PASSWORD）")
    ap.add_argument("--signup", action="store_true", help="走注册流程")
    ap.add_argument("--key-name", help="API key 标签，默认 cli-<时间>")
    ap.add_argument("--out", default=str(HERE / "subq-api-key.txt"), help="保存路径")
    ap.add_argument("--profile", default=str(HERE / ".profile"), help="Chrome 用户目录")
    ap.add_argument("--captcha-timeout", type=int, default=600, help="等待人工验证的秒数")
    ap.add_argument("--mail-timeout", type=int, default=180, help="等待验证码邮件的秒数")
    ap.add_argument("--no-verify", dest="verify", action="store_false", help="不验证新 key")
    ap.add_argument("--dry-run", action="store_true", help="只打开登录页并截图，不提交")
    ap.add_argument("--no-input", action="store_true", help="非交互模式；缺输入时直接失败")
    args = ap.parse_args()

    global INTERACTIVE
    INTERACTIVE = not args.no_input

    if args.list_accounts is not None:
        try:
            list_accounts(args.maildesk, args.list_accounts)
            return 0
        except Exception as exc:
            print(f"读取 Maildesk 失败：{exc}")
            return 1

    try:
        return run(args)
    except KeyboardInterrupt:
        log("已取消。")
        return 130
    except Exception as exc:
        log(f"失败：{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
