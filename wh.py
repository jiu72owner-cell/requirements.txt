from flask import Flask, request, render_template_string, redirect, url_for, session
import secrets
import socket
import json
import os
import time
import threading
from concurrent.futures import ThreadPoolExecutor
import requests

try:
    import phonenumbers
    import pycountry
    HAS_PHONE = True
except ImportError:
    HAS_PHONE = False

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(16)

# ===================== CONFIG =====================
API_BASE = "https://ws.g.pro"
INVITE_CODE = "nH-h31eDiQ"
LOGIN_PATH = "/api/user/login"
USERINFO_PATH = "/api/user/get_userinfo"
APPINFO_PATH = "/api/user/get_appinfo"
GETCODE_PATH = "/api/user/get_code"
SENDMSG_PATH = "/api/user/sendmsg"

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 16; 2412DPC0AI Build/BP2A.250605.031.A3) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.8103.50 Mobile Safari/537.36"
)

POINTS_PER_USD = 10000.0
SMS_COOLDOWN = 7
NEXT_MAX = 4
HISTORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "site_history.json")

sms_busy = set()
sms_cooldowns = {}
_busy_lock = threading.Lock()


# ===================== HELPERS =====================
def pts_usd(points):
    try:
        usd = float(points or 0) / POINTS_PER_USD
        if usd == 0:
            return "0"
        s = f"{usd:.4f}".rstrip("0").rstrip(".")
        return s if s else "0"
    except Exception:
        return "0"


def detect_flag(number):
    if not HAS_PHONE:
        return "🌐"
    n = "".join(ch for ch in str(number or "") if ch.isdigit())
    if not n:
        return "🌐"
    candidates = []
    if n.startswith("00"):
        candidates.append("+" + n[2:])
    candidates.append("+" + n)
    for cand in candidates:
        try:
            pn = phonenumbers.parse(cand, None)
            region = phonenumbers.region_code_for_country_code(pn.country_code)
            if region and region != "ZZ":
                c = pycountry.countries.get(alpha_2=region.upper())
                if c:
                    return "".join(chr(0x1F1E6 + ord(ch) - 65) for ch in c.alpha_2)
        except Exception:
            continue
    return "🌐"


def country_prefix(n):
    if HAS_PHONE:
        try:
            pn = phonenumbers.parse("+" + n, None)
            cc = str(pn.country_code)
            return cc if n.startswith(cc) else n[:3]
        except Exception:
            pass
    return n[:3] if len(n) > 6 else n[:1]


def next_variant(number, count):
    n = "".join(ch for ch in str(number or "") if ch.isdigit())
    p = country_prefix(n)
    return p + "0" * count + n[len(p):]


def build_login_headers():
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": API_BASE,
        "Referer": f"{API_BASE}/login?code={INVITE_CODE}",
        "x-ws-api-path": LOGIN_PATH,
        "x-requested-with": "mark.via.gp",
        "User-Agent": USER_AGENT,
    }


def build_auth_headers(token, account, user_id, path, referer):
    return {
        "Accept": "application/json",
        "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8",
        "authorization": token,
        "x-ws-username": str(account),
        "x-ws-user-id": str(user_id),
        "x-ws-api-path": path,
        "x-requested-with": "mark.via.gp",
        "referer": referer,
        "user-agent": USER_AGENT,
        "sec-ch-ua-platform": '"Android"',
        "sec-ch-ua-mobile": "?1",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
    }


def api_post(path, body, headers):
    try:
        r = requests.post(f"{API_BASE}{path}", json=body, headers=headers, timeout=25)
        return r.status_code, r.json()
    except Exception as e:
        return None, {"error": str(e)}


def api_get(path, params, headers):
    try:
        r = requests.get(f"{API_BASE}{path}", params=params, headers=headers, timeout=25)
        return r.status_code, r.json()
    except Exception as e:
        return None, {"error": str(e)}


# ===================== HISTORY =====================
def load_history():
    try:
        if os.path.exists(HISTORY_FILE):
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def save_history(h):
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(h, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def add_history(account, record):
    h = load_history()
    rounds = h.setdefault(account, [])
    rounds.insert(0, record)
    h[account] = rounds[:20]
    save_history(h)


def get_history(account):
    return load_history().get(account, [])


# ===================== AUTH =====================
def require_login():
    if "token" not in session or "user_info" not in session:
        return redirect(url_for("login"))
    return None


def refresh_token_from(resp):
    if not isinstance(resp, dict):
        return
    new_tok = resp.get("token")
    if not new_tok and isinstance(resp.get("data"), dict):
        new_tok = (resp["data"] or {}).get("token")
    if new_tok:
        session["token"] = new_tok


# ===================== API CALLS =====================
def fetch_userinfo():
    info = session.get("user_info", {})
    h = build_auth_headers(
        session.get("token", ""),
        info.get("account", ""),
        info.get("id", ""),
        USERINFO_PATH, f"{API_BASE}/account",
    )
    status, data = api_get(USERINFO_PATH, None, h)
    refresh_token_from(data)
    if status == 200 and isinstance(data, dict) and data.get("code") == 0:
        fresh = (data.get("data") or {}).get("info") or {}
        if fresh:
            session["user_info"] = {**info, **fresh}
        return True, session["user_info"]
    return False, info


def fetch_online_numbers():
    info = session.get("user_info", {})
    h = build_auth_headers(
        session.get("token", ""),
        info.get("account", ""),
        info.get("id", ""),
        APPINFO_PATH, f"{API_BASE}/task",
    )
    status, data = api_get(APPINFO_PATH, {"page": 1, "pagesize": 500}, h)
    refresh_token_from(data)
    if status == 200 and isinstance(data, dict) and data.get("code") == 0:
        items = [x for x in (data.get("data") or {}).get("list", []) if x.get("isonline") == 1]
        return True, items
    return False, []


def send_one_sms(token, account, user_id, item):
    h = build_auth_headers(token, account, user_id, SENDMSG_PATH, f"{API_BASE}/task")
    h["Content-Type"] = "application/json"
    h["Origin"] = API_BASE
    try:
        r = requests.post(
            f"{API_BASE}{SENDMSG_PATH}",
            json={"wsid": item["id"], "phone": item["wsnumber"]},
            headers=h, timeout=25,
        )
        j = r.json()
        return (str(item["wsnumber"]), j.get("code") == 0)
    except Exception:
        return (str(item["wsnumber"]), False)


def send_all_sms(items):
    info = session.get("user_info", {})
    token = session.get("token", "")
    account = info.get("account", "")
    user_id = info.get("id", "")
    workers = min(len(items), 30) or 1
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(send_one_sms, token, account, user_id, it) for it in items]
        return [f.result() for f in futures]


def fetch_code(number):
    info = session.get("user_info", {})
    h = build_auth_headers(
        session.get("token", ""),
        info.get("account", ""),
        info.get("id", ""),
        GETCODE_PATH, f"{API_BASE}/task",
    )
    status, data = api_get(
        GETCODE_PATH,
        {"account": number, "signType": 1, "signTx": number},
        h,
    )
    refresh_token_from(data)
    if status == 200 and isinstance(data, dict) and data.get("code") == 0:
        v = data.get("data")
        if isinstance(v, str) and v.strip():
            return v.strip(), None
        return None, "No code returned"
    return None, (data.get("message") if isinstance(data, dict) else "Request failed") or "Request failed"


def _do_send_round(account):
    ok, items = fetch_online_numbers()
    if not ok:
        return None
    if not items:
        return {"empty": True}

    old_info = session.get("user_info", {})
    try:
        old_bal = float(old_info.get("balance", 0))
    except Exception:
        old_bal = 0.0

    results = send_all_sms(items)

    fetch_userinfo()
    new_info = session.get("user_info", {})
    try:
        new_bal = float(new_info.get("balance", 0))
    except Exception:
        new_bal = 0.0

    added = new_bal - old_bal
    success_count = sum(1 for _, okk in results if okk)

    item_rows = []
    counts = {}
    for phone, okk in results:
        if okk:
            counts[phone] = counts.get(phone, 0) + 1
        item_rows.append({
            "phone": phone,
            "flag": detect_flag(phone),
            "ok": okk,
            "count": counts[phone],
        })

    result = {
        "total": len(results),
        "success": success_count,
        "old_balance": pts_usd(old_bal),
        "new_balance": pts_usd(new_bal),
        "added": pts_usd(added),
        "results": item_rows,   # ✅ FIXED: "items" → "results"
    }

    add_history(account, {
        "time": time.strftime("%H:%M"),
        "date": time.strftime("%Y-%m-%d"),
        "total": result["total"],
        "success": result["success"],
        "added_usd": pts_usd(added),
        "balance_usd": pts_usd(new_bal),
    })

    sms_cooldowns[account] = time.time() + SMS_COOLDOWN
    return result


# ===================== STYLE =====================
BASE_STYLE = """
* { margin:0; padding:0; box-sizing:border-box;
    font-family:-apple-system, BlinkMacSystemFont, 'SF Pro Display',
                'Segoe UI', Arial, sans-serif;
    -webkit-font-smoothing: antialiased; }
:root { --spring: cubic-bezier(0.34, 1.56, 0.64, 1);
        --smooth: cubic-bezier(0.4, 0.0, 0.2, 1); }
html { scroll-behavior: smooth; }
body {
    min-height: 100vh; background: #eef1f8;
    background-image:
        radial-gradient(at 15% 8%, rgba(102,126,234,0.22) 0%, transparent 45%),
        radial-gradient(at 85% 15%, rgba(118,75,162,0.18) 0%, transparent 45%),
        radial-gradient(at 50% 90%, rgba(0,180,219,0.15) 0%, transparent 45%),
        radial-gradient(at 10% 70%, rgba(240,147,251,0.12) 0%, transparent 40%);
    background-attachment: fixed; color: #2f3b52; overflow-x: hidden;
}
.liquid-glass {
    background: rgba(255, 255, 255, 0.42);
    backdrop-filter: blur(30px) saturate(190%);
    -webkit-backdrop-filter: blur(30px) saturate(190%);
    border: 1px solid rgba(255, 255, 255, 0.65);
    box-shadow: 0 10px 40px rgba(31, 38, 135, 0.10),
                inset 0 1px 0 rgba(255, 255, 255, 0.9),
                inset 0 -1px 0 rgba(255, 255, 255, 0.25);
}
.wrap { will-change: transform, opacity; backface-visibility: hidden; }
.wrap.enter-right { animation: slideInRight 0.55s var(--spring) both; }
.wrap.enter-left  { animation: slideInLeft  0.55s var(--spring) both; }
.wrap.enter-fade  { animation: fadeIn       0.6s  ease         both; }
.wrap.exit-left   { animation: slideOutLeft 0.25s ease-in both; }
.wrap.exit-right  { animation: slideOutRight 0.25s ease-in both; }
@keyframes slideInRight { from{opacity:0;transform:translateX(60px);} to{opacity:1;transform:translateX(0);} }
@keyframes slideInLeft  { from{opacity:0;transform:translateX(-60px);} to{opacity:1;transform:translateX(0);} }
@keyframes slideOutLeft { from{opacity:1;transform:translateX(0);} to{opacity:0;transform:translateX(-60px);} }
@keyframes slideOutRight{ from{opacity:1;transform:translateX(0);} to{opacity:0;transform:translateX(60px);} }
@keyframes fadeIn       { from{opacity:0;transform:translateY(14px);} to{opacity:1;transform:translateY(0);} }
"""


# ===================== BOTTOM NAV =====================
BOTTOM_NAV = """
<style>
.bottom-nav-wrap {
    position: fixed; left: 0; right: 0; bottom: 0; z-index: 9999;
    display: flex; justify-content: center;
    padding: 0 16px calc(16px + env(safe-area-inset-bottom));
    pointer-events: none;
    -webkit-transform: translateZ(0); transform: translateZ(0);
    -webkit-backface-visibility: hidden; backface-visibility: hidden;
}
.bottom-nav {
    width: 100%; max-width: 480px;
    display: flex; align-items: center; justify-content: space-around;
    gap: 4px; padding: 7px; border-radius: 24px;
    pointer-events: auto;
}
.nav-link {
    flex: 1; padding: 11px 8px; border-radius: 18px;
    text-decoration: none; font-size: 12.5px; font-weight: 600;
    letter-spacing: 0.2px; color: #8a94a8; text-align: center;
    transition: all 0.45s cubic-bezier(0.34, 1.56, 0.64, 1);
    -webkit-tap-highlight-color: transparent;
}
.nav-link:active { transform: scale(0.93); }
.nav-link.active {
    color: #667eea; background: rgba(102, 126, 234, 0.16);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.7),
                0 4px 12px rgba(102,126,234,0.12);
}
body { padding-bottom: 110px !important; }
</style>

<nav class="bottom-nav-wrap">
    <div class="bottom-nav liquid-glass">
        <a href="/dashboard" class="nav-link __HOME__" data-page="dashboard">Home</a>
        <a href="/task" class="nav-link __TASK__" data-page="task">Task</a>
        <a href="/account" class="nav-link __ACCOUNT__" data-page="account">Account</a>
    </div>
</nav>

<script>
(function() {
    const wrap = document.querySelector('.wrap');
    if (!wrap) return;
    const currentPage = wrap.dataset.page || 'dashboard';
    let lastPage = null;
    try { lastPage = sessionStorage.getItem('ws_last_page'); } catch(e) {}
    const order = { dashboard: 0, task: 1, account: 2 };
    if (lastPage && lastPage !== currentPage) {
        const fromRight = (order[currentPage] || 0) > (order[lastPage] || 0);
        wrap.classList.add(fromRight ? 'enter-right' : 'enter-left');
    } else {
        wrap.classList.add('enter-fade');
    }
    try { sessionStorage.setItem('ws_last_page', currentPage); } catch(e) {}

    document.querySelectorAll('.nav-link').forEach(function(link) {
        link.addEventListener('click', function(e) {
            if (this.classList.contains('active')) { e.preventDefault(); return; }
            e.preventDefault();
            const href = this.getAttribute('href');
            const targetPage = this.dataset.page;
            const toRight = (order[targetPage] || 0) > (order[currentPage] || 0);
            wrap.classList.remove('enter-right', 'enter-left', 'enter-fade');
            wrap.classList.add(toRight ? 'exit-left' : 'exit-right');
            setTimeout(function() { window.location.href = href; }, 250);
        });
    });
})();
</script>
"""


def render_nav(active):
    return (BOTTOM_NAV
            .replace("__HOME__", "active" if active == "dashboard" else "")
            .replace("__TASK__", "active" if active == "task" else "")
            .replace("__ACCOUNT__", "active" if active == "account" else ""))


# ===================== LOGIN =====================
LOGIN_PAGE = """
<!DOCTYPE html><html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<title>WS Global</title>
<style>""" + BASE_STYLE + """
body { display:flex; justify-content:center; align-items:center; padding:24px; }
.login-card { width:100%; max-width:400px; padding:44px 34px; border-radius:28px;
              animation: fadeIn 0.8s var(--spring) both; }
.brand { text-align:center; font-size:28px; font-weight:700; color:#3b4a6b; margin-bottom:6px; }
.brand span { color:#667eea; }
.subtitle { text-align:center; font-size:13.5px; color:#8a94a8; margin-bottom:32px; }
.input-group { margin-bottom:20px; }
.input-group label { display:block; margin-bottom:8px; font-size:13px; font-weight:600; color:#5a6478; }
.input-group input {
    width:100%; padding:14px 16px;
    border:1px solid rgba(180,190,210,0.45); border-radius:14px;
    background:rgba(255,255,255,0.55);
    backdrop-filter:blur(10px); -webkit-backdrop-filter:blur(10px);
    font-size:14.5px; color:#2f3b52; outline:none;
    transition:all 0.4s var(--spring);
}
.input-group input:focus {
    border-color:rgba(102,126,234,0.6); background:rgba(255,255,255,0.85);
    box-shadow:0 0 0 4px rgba(102,126,234,0.12); transform:translateY(-1px);
}
.btn {
    width:100%; padding:15px; margin-top:8px;
    border:none; border-radius:16px; font-size:16px; font-weight:700;
    color:#fff; cursor:pointer;
    background:linear-gradient(135deg,#667eea,#764ba2);
    box-shadow:0 10px 24px rgba(102,126,234,0.32), inset 0 1px 0 rgba(255,255,255,0.3);
    transition:all 0.4s var(--spring);
}
.btn:hover { transform:translateY(-2px) scale(1.01); }
.btn:active { transform:scale(0.96); }
.btn:disabled { opacity:0.7; cursor:not-allowed; }
.error {
    text-align:center; font-size:13.5px; color:#e74c3c;
    background:rgba(231,76,60,0.08); border:1px solid rgba(231,76,60,0.2);
    padding:12px; border-radius:14px; margin-bottom:18px;
    animation: shake 0.5s var(--spring);
}
@keyframes shake {
    0%,100%{transform:translateX(0);}
    25%{transform:translateX(-6px);}
    75%{transform:translateX(6px);}
}
.footer { text-align:center; font-size:12px; color:#a0a8ba; margin-top:24px; }
</style></head><body>
<div class="login-card liquid-glass">
    <div class="brand">WS <span>Global</span></div>
    <div class="subtitle">Sign in to your account</div>
    {% if error %}<div class="error">{{ error }}</div>{% endif %}
    <form method="POST" onsubmit="this.querySelector('.btn').disabled=true;this.querySelector('.btn').innerText='Signing in...';">
        <div class="input-group"><label>Account / Phone</label>
            <input type="text" name="username" placeholder="Enter account" required></div>
        <div class="input-group"><label>Password</label>
            <input type="password" name="password" placeholder="Enter password" required></div>
        <button type="submit" class="btn">Sign In</button>
    </form>
    <div class="footer">© WS Global</div>
</div>
</body></html>
"""


# ===================== HOME =====================
HOME_PAGE = """
<!DOCTYPE html><html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<title>WS Global</title>
<style>""" + BASE_STYLE + """
body { padding:40px 16px 32px; display:flex; justify-content:center; }
.wrap { width:100%; max-width:480px; }
.greeting { margin-bottom:22px; padding:0 6px; }
.greet-small { font-size:13px; color:#8a94a8; font-weight:500; margin-bottom:6px; }
.greet-name { font-size:24px; font-weight:700; color:#3b4a6b; }

.balance-card {
    border-radius:28px; padding:34px 26px; color:#fff;
    background: linear-gradient(135deg, rgba(102,126,234,0.95), rgba(118,75,162,0.95)),
                radial-gradient(circle at 80% 10%, rgba(255,255,255,0.25), transparent 50%);
    backdrop-filter:blur(30px) saturate(190%); -webkit-backdrop-filter:blur(30px) saturate(190%);
    border:1px solid rgba(255,255,255,0.35);
    box-shadow: 0 20px 50px rgba(102,126,234,0.32), inset 0 1px 0 rgba(255,255,255,0.4);
    position:relative; overflow:hidden; margin-bottom:20px;
}
.balance-card::after {
    content:""; position:absolute; width:220px; height:220px;
    background:rgba(255,255,255,0.12); border-radius:50%;
    top:-110px; right:-80px; animation: float 8s ease-in-out infinite;
}
@keyframes float {
    0%,100%{transform:translate(0,0) scale(1);}
    50%{transform:translate(-18px,22px) scale(1.1);}
}
.bal-label { font-size:12.5px; opacity:0.9; margin-bottom:8px; font-weight:500; }
.bal-value { font-size:42px; font-weight:700; margin-bottom:8px; line-height:1.1; }
.bal-account { font-size:13px; opacity:0.9; display:flex; align-items:center; gap:8px; }

.glass {
    border-radius:22px; padding:6px 20px; margin-bottom:14px;
    background:rgba(255,255,255,0.5);
    backdrop-filter:blur(30px) saturate(190%);
    -webkit-backdrop-filter:blur(30px) saturate(190%);
    border:1px solid rgba(255,255,255,0.7);
    box-shadow:0 8px 28px rgba(31,38,135,0.08), inset 0 1px 0 rgba(255,255,255,0.9);
}
.section-title {
    font-size:11.5px; font-weight:700; color:#667eea;
    padding:16px 0 6px; text-transform:uppercase; letter-spacing:0.8px;
}
.row {
    display:flex; justify-content:space-between; align-items:center;
    padding:12px 0; font-size:13.5px;
    border-bottom:1px solid rgba(180,190,210,0.22); gap:12px;
}
.row:last-child { border-bottom:none; }
.row .k { color:#8a94a8; font-weight:500; }
.row .v { color:#2f3b52; font-weight:600; text-align:right; }
.row .v.add { color:#27ae60; }
.empty { text-align:center; font-size:13px; color:#a0a8ba; padding:20px 0; }
</style></head><body>
<div class="wrap" data-page="dashboard">
    <div class="greeting">
        <div class="greet-small">Welcome back</div>
        <div class="greet-name">{{ info.account }}</div>
    </div>

    <div class="balance-card">
        <div class="bal-label">Available Balance</div>
        <div class="bal-value">${{ balance }}</div>
        <div class="bal-account">
            <span>{{ country_flag }}</span>
            <span>{{ info.country }}</span>
        </div>
    </div>

    <div class="glass">
        <div class="section-title">Recent Activity</div>
        {% if history %}
            {% for h in history %}
            <div class="row">
                <span class="k">{{ h.time }} · {{ h.success }}/{{ h.total }}</span>
                <span class="v add">+${{ h.added_usd }}</span>
            </div>
            {% endfor %}
        {% else %}
            <div class="empty">No activity yet</div>
        {% endif %}
    </div>
</div>
__BOTTOM_NAV__
</body></html>
"""


# ===================== TASK PAGE =====================
TASK_PAGE = """
<!DOCTYPE html><html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<title>WS Global - Task</title>
<style>""" + BASE_STYLE + """
body { padding:40px 16px 32px; display:flex; justify-content:center; }
.wrap { width:100%; max-width:480px; }

.page-title { font-size:22px; font-weight:700; color:#3b4a6b; margin-bottom:6px; padding:0 4px; }
.page-sub { font-size:13px; color:#8a94a8; margin-bottom:22px; padding:0 4px; }

/* Send Card */
.send-card {
    border-radius:26px; padding:28px 22px; color:#fff; margin-bottom:16px;
    background: linear-gradient(135deg, rgba(231,76,60,0.95), rgba(192,57,43,0.95)),
                radial-gradient(circle at 80% 10%, rgba(255,255,255,0.2), transparent 50%);
    backdrop-filter:blur(30px) saturate(190%); -webkit-backdrop-filter:blur(30px) saturate(190%);
    border:1px solid rgba(255,255,255,0.35);
    box-shadow: 0 18px 44px rgba(231,76,60,0.3), inset 0 1px 0 rgba(255,255,255,0.35);
    position:relative; overflow:hidden;
}
.send-card::after {
    content:""; position:absolute; width:200px; height:200px;
    background:rgba(255,255,255,0.1); border-radius:50%;
    top:-100px; right:-70px; animation: float 8s ease-in-out infinite;
}
@keyframes float { 0%,100%{transform:translate(0,0) scale(1);} 50%{transform:translate(-15px,20px) scale(1.1);} }
.send-card h2 { font-size:19px; font-weight:700; margin-bottom:4px; position:relative; z-index:1; }
.send-card p { font-size:12.5px; opacity:0.9; margin-bottom:16px; position:relative; z-index:1; }

.send-btn {
    width:100%; padding:14px; border:none; border-radius:14px;
    font-size:15px; font-weight:700; letter-spacing:0.3px;
    color:#fff; cursor:pointer; position:relative; z-index:1;
    background:rgba(255,255,255,0.22);
    backdrop-filter:blur(10px); -webkit-backdrop-filter:blur(10px);
    border:1px solid rgba(255,255,255,0.4);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.3);
    transition: all 0.4s var(--spring);
}
.send-btn:hover { transform:translateY(-2px) scale(1.02); background:rgba(255,255,255,0.3); }
.send-btn:active { transform:scale(0.97); }
.send-btn:disabled { opacity:0.7; cursor:not-allowed; transform:none; }

/* Glass sections */
.glass {
    border-radius:22px; padding:18px 20px; margin-bottom:14px;
    background:rgba(255,255,255,0.55);
    backdrop-filter:blur(30px) saturate(190%);
    -webkit-backdrop-filter:blur(30px) saturate(190%);
    border:1px solid rgba(255,255,255,0.7);
    box-shadow:0 8px 28px rgba(31,38,135,0.08), inset 0 1px 0 rgba(255,255,255,0.9);
}
.glass.no-pad { padding:6px 20px; }

.section-title {
    font-size:12px; font-weight:700; color:#667eea;
    margin-bottom:12px; text-transform:uppercase; letter-spacing:0.6px;
    display:flex; justify-content:space-between; align-items:center;
}
.section-title .badge {
    background:rgba(102,126,234,0.14); color:#667eea;
    padding:3px 10px; border-radius:20px; font-size:11px;
}
.badge-blue { background:rgba(0,180,219,0.14) !important; color:#0083b0 !important; }

/* Result cards */
.result-card {
    border-radius:20px; padding:8px 20px; margin-bottom:14px;
    background:rgba(255,255,255,0.55);
    backdrop-filter:blur(30px) saturate(190%); -webkit-backdrop-filter:blur(30px) saturate(190%);
    border:1px solid rgba(255,255,255,0.7);
    box-shadow:0 8px 28px rgba(31,38,135,0.08), inset 0 1px 0 rgba(255,255,255,0.9);
}
.rc-row {
    display:flex; justify-content:space-between; align-items:center;
    padding:12px 0; border-bottom:1px solid rgba(180,190,210,0.22);
    font-size:13.5px; gap:12px;
}
.rc-row:last-child { border-bottom:none; }
.rc-row .k { color:#8a94a8; font-weight:500; }
.rc-row .v { color:#2f3b52; font-weight:700;
             font-family: ui-monospace, 'SF Mono', Menlo, monospace; }
.rc-row .v.add { color:#27ae60; }
.rc-row .v.new { color:#667eea; }

/* Number list */
.num-list { max-height:300px; overflow-y:auto; }
.num-row {
    display:flex; justify-content:space-between; align-items:center;
    padding:10px 0; font-size:13px; gap:8px;
    border-bottom:1px solid rgba(180,190,210,0.18);
    font-family: ui-monospace, 'SF Mono', Menlo, monospace;
}
.num-row:last-child { border-bottom:none; }
.num-row .num-text { display:flex; align-items:center; gap:6px; }
.num-row .flag { font-family: initial; font-size:15px; }
.num-row .status-ok { color:#27ae60; font-weight:700; }
.num-row .status-fail { color:#e74c3c; font-weight:700; }

/* Send Single Button */
.send-single-btn {
    padding: 7px 16px;
    border: none;
    border-radius: 10px;
    background: linear-gradient(135deg, #e74c3c, #c0392b);
    color: white;
    font-size: 12px;
    font-weight: 700;
    cursor: pointer;
    box-shadow: 0 4px 12px rgba(231,76,60,0.3);
    transition: all 0.35s var(--spring);
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif;
    letter-spacing: 0.3px;
}
.send-single-btn:hover { transform: translateY(-1px) scale(1.05); box-shadow: 0 6px 16px rgba(231,76,60,0.4); }
.send-single-btn:active { transform: scale(0.95); }
.send-single-btn:disabled { opacity: 0.5; cursor: not-allowed; transform: none; }

/* Buttons */
.again-btn {
    display:block; width:100%; padding:14px; margin-bottom:16px;
    border:1px solid rgba(231,76,60,0.3); border-radius:16px;
    background:rgba(255,255,255,0.55);
    backdrop-filter:blur(30px); -webkit-backdrop-filter:blur(30px);
    color:#e74c3c; font-size:15px; font-weight:700;
    text-align:center; text-decoration:none; cursor:pointer;
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.9);
    transition: all 0.45s var(--spring);
}
.again-btn:hover { background:rgba(231,76,60,0.08); transform:translateY(-2px); }
.again-btn:active { transform:scale(0.96); }
.again-btn.locked {
    color:#8a94a8; border-color:rgba(180,190,210,0.5); cursor:not-allowed;
    pointer-events:none; opacity:0.7;
}

/* Inputs */
input[type=text] {
    width:100%; padding:13px 16px;
    border:1px solid rgba(180,190,210,0.45); border-radius:14px;
    background:rgba(255,255,255,0.7); font-size:14px; color:#2f3b52;
    outline:none; transition: all 0.4s var(--spring);
    font-family: ui-monospace, 'SF Mono', Menlo, monospace;
    margin-bottom:10px;
}
input[type=text]:focus {
    border-color:rgba(102,126,234,0.6); background:#fff;
    box-shadow:0 0 0 4px rgba(102,126,234,0.12);
}

.primary-btn {
    width:100%; padding:13px;
    border:none; border-radius:14px; font-size:14.5px; font-weight:700;
    color:#fff; cursor:pointer;
    background:linear-gradient(135deg,#667eea,#764ba2);
    box-shadow:0 8px 20px rgba(102,126,234,0.32);
    transition: all 0.4s var(--spring);
}
.primary-btn:hover { transform:translateY(-2px) scale(1.01); }
.primary-btn:active { transform:scale(0.96); }
.primary-btn:disabled { opacity:0.7; cursor:not-allowed; }

/* Code display - CLICKABLE */
.result-header {
    display:flex; justify-content:space-between; align-items:center;
    padding:4px 0 12px; font-size:13px;
    font-family: ui-monospace, 'SF Mono', Menlo, monospace;
    border-bottom:1px solid rgba(180,190,210,0.22); margin-bottom:12px;
}
.result-header .num { font-weight:700; color:#2f3b52; word-break:break-all; }
.result-header .count { color:#667eea; font-weight:700; flex-shrink:0; margin-left:8px; }

.code-box {
    padding:18px; margin-bottom:6px;
    background:rgba(102,126,234,0.08);
    border:1px solid rgba(102,126,234,0.2);
    border-radius:14px; text-align:center;
    font-size:22px; font-weight:700; letter-spacing:2px;
    font-family: ui-monospace, 'SF Mono', Menlo, monospace;
    color:#3b4a6b;
    cursor: pointer;
    user-select: none;
    -webkit-tap-highlight-color: transparent;
    transition: all 0.35s var(--spring);
}
.code-box:hover {
    background: rgba(102,126,234,0.14);
    border-color: rgba(102,126,234,0.35);
}
.code-box:active { transform: scale(0.98); }
.code-box.copied {
    background: rgba(39,174,96,0.12);
    border-color: rgba(39,174,96,0.35);
    color: #27ae60;
}
.code-hint {
    text-align: center;
    font-size: 11px;
    color: #a0a8ba;
    margin-bottom: 12px;
    font-weight: 500;
}
.code-actions { display:flex; gap:8px; }
.next-btn, .clear-btn {
    flex:1; padding:12px;
    border:1px solid rgba(102,126,234,0.3); border-radius:12px;
    background:rgba(255,255,255,0.55); color:#667eea;
    font-size:13.5px; font-weight:700; cursor:pointer;
    transition: all 0.45s var(--spring);
}
.next-btn:hover { background:rgba(102,126,234,0.1); }
.next-btn:active, .clear-btn:active { transform:scale(0.97); }
.next-btn.locked { color:#8a94a8; border-color:rgba(180,190,210,0.5); cursor:not-allowed; opacity:0.7; }
.clear-btn { color:#8a94a8; border-color:rgba(180,190,210,0.5); }
.clear-btn:hover { background:rgba(180,190,210,0.1); }

/* Refresh link - NO emoji */
.refresh-btn {
    display:block; width:100%; padding:12px; margin-top:10px; margin-bottom:4px;
    border:1px solid rgba(0,180,219,0.3); border-radius:14px;
    background:rgba(255,255,255,0.55); color:#0083b0;
    font-size:13px; font-weight:700;
    text-align:center; text-decoration:none;
    transition: all 0.45s var(--spring);
}
.refresh-btn:hover { background:rgba(0,180,219,0.1); }
.refresh-btn:active { transform:scale(0.96); }

/* Misc */
.info-box {
    border-radius:14px; padding:12px 16px; margin-bottom:14px;
    background:rgba(231,76,60,0.08); border:1px solid rgba(231,76,60,0.25);
    color:#e74c3c; font-size:13px; text-align:center; font-weight:600;
}
.empty-state {
    text-align:center; padding:24px 0; font-size:13px; color:#a0a8ba;
}
</style></head><body>
<div class="wrap" data-page="task">
    <div class="page-title">Task</div>
    <div class="page-sub">Send SMS · Get Code · Online numbers</div>

    {% if error %}
    <div class="info-box">{{ error }}</div>
    {% endif %}

    <!-- ===== SEND SMS (TOP) ===== -->
    {% if send_result %}
        <div class="result-card">
            <div class="section-title">
                <span>Send Result</span>
                <span class="badge">{{ send_result.success }}/{{ send_result.total }}</span>
            </div>
            <div class="rc-row"><span class="k">New Balance</span><span class="v new">${{ send_result.new_balance }}</span></div>
            <div class="rc-row"><span class="k">Added</span><span class="v add">+${{ send_result.added }}</span></div>
        </div>

        <div class="result-card">
            <div class="section-title"><span>Results</span></div>
            <div class="num-list">
                {% for r in send_result.results %}   {# ✅ FIXED: results not items #}
                <div class="num-row">
                    <span class="num-text"><span class="flag">{{ r.flag }}</span>{{ r.phone }}</span>
                    <span class="{{ 'status-ok' if r.ok else 'status-fail' }}">{{ '🟢' if r.ok else '🔴' }} {{ r.count }}</span>
                </div>
                {% endfor %}
            </div>
        </div>

        {% if cooldown > 0 %}
        <div class="again-btn locked" id="againBtn" data-cooldown="{{ cooldown }}">🔒 Send Again ({{ cooldown }}s)</div>
        {% else %}
        <form method="POST" style="margin:0 0 16px 0;" action="/task_send_again">
            <button type="submit" class="again-btn" data-loading="Sending... ⚡" style="margin:0;">Send Again</button>
        </form>
        {% endif %}
    {% else %}
        <div class="send-card">
            <h2>⚡ Send SMS</h2>
            <p>Send to all {{ online_count }} online numbers at once</p>
            <form method="POST" action="/task_send">
                <button type="submit" class="send-btn" data-loading="Sending... ⚡">⚡ Send SMS Now</button>
            </form>
        </div>
    {% endif %}

    <!-- ===== GET CODE (MIDDLE) ===== -->
    <div class="glass">
        <div class="section-title"><span>Get Code</span></div>

        {% if code_result %}
        <div class="result-header">
            <span class="num">{{ code_result.number }}</span>
            <span class="count">{{ code_result.count }}/{{ max_count }}</span>
        </div>
        <div class="code-box" id="codeBox" data-code="{{ code_result.code }}">{{ code_result.code }}</div>
        <div class="code-hint" id="codeHint">Tap the code to copy</div>
        <div class="code-actions">
            {% if code_result.count < max_count %}
            <form method="POST" action="/task_next" style="flex:1; margin:0;">
                <input type="hidden" name="orig" value="{{ code_result.orig }}">
                <input type="hidden" name="count" value="{{ code_result.count }}">
                <button type="submit" class="next-btn" data-loading="Loading...">Next</button>
            </form>
            {% else %}
            <button class="next-btn locked" disabled>Max Reached</button>
            {% endif %}
            <form method="POST" action="/task_clear_code" style="flex:1; margin:0;">
                <button type="submit" class="clear-btn">Clear</button>
            </form>
        </div>
        {% else %}
        <form method="POST" action="/task_check">
            <input type="text" name="number" placeholder="Enter phone number"
                   inputmode="numeric" pattern="[0-9]+" required>
            <button type="submit" class="primary-btn" data-loading="Fetching...">Get Code</button>
        </form>
        {% endif %}
    </div>

    <!-- ===== ONLINE NUMBERS (BOTTOM) ===== -->
    <div class="glass no-pad">
        <div class="section-title" style="padding:16px 0 6px;">
            <span>Online Numbers</span>
            <span class="badge badge-blue">{{ online_count }}</span>
        </div>
        {% if online_items %}
        <div class="num-list">
            {% for it in online_items %}
            <div class="num-row">
                <span class="num-text"><span class="flag">{{ it.flag }}</span>{{ it.number }}</span>
                <form method="POST" action="/task_send_single" style="margin: 0;">
                    <input type="hidden" name="wsid" value="{{ it.id }}">
                    <input type="hidden" name="phone" value="{{ it.number }}">
                    <button type="submit" class="send-single-btn" data-loading="...">Send</button>
                </form>
            </div>
            {% endfor %}
        </div>
        {% else %}
        <div class="empty-state">No numbers online</div>
        {% endif %}
        <a href="/task" class="refresh-btn" style="margin-bottom:14px;">Refresh</a>
    </div>
</div>
__BOTTOM_NAV__

<script>
(function() {
    const codeBox = document.getElementById('codeBox');
    const codeHint = document.getElementById('codeHint');
    if (codeBox) {
        codeBox.addEventListener('click', function() {
            const code = this.dataset.code;
            const showCopied = () => {
                this.classList.add('copied');
                if (codeHint) codeHint.innerText = 'Copied!';
                setTimeout(() => {
                    this.classList.remove('copied');
                    if (codeHint) codeHint.innerText = 'Tap the code to copy';
                }, 1800);
            };
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(code).then(showCopied).catch(() => {
                    const ta = document.createElement('textarea');
                    ta.value = code;
                    document.body.appendChild(ta);
                    ta.select();
                    try { document.execCommand('copy'); showCopied(); } catch(e) {}
                    document.body.removeChild(ta);
                });
            } else {
                const ta = document.createElement('textarea');
                ta.value = code;
                document.body.appendChild(ta);
                ta.select();
                try { document.execCommand('copy'); showCopied(); } catch(e) {}
                document.body.removeChild(ta);
            }
        });
    }

    document.querySelectorAll('form').forEach(form => {
        form.addEventListener('submit', function() {
            const btn = this.querySelector('[data-loading]');
            if (btn) {
                btn.disabled = true;
                btn.innerText = btn.dataset.loading || 'Loading...';
            }
        });
    });

    const againBtn = document.getElementById('againBtn');
    if (againBtn) {
        let left = parseInt(againBtn.dataset.cooldown);
        const tick = setInterval(() => {
            left--;
            if (left <= 0) {
                clearInterval(tick);
                window.location.href = '/task';
            } else {
                againBtn.innerText = '🔒 Send Again (' + left + 's)';
            }
        }, 1000);
    }
})();
</script>
</body></html>
"""


# ===================== ACCOUNT =====================
ACCOUNT_PAGE = """
<!DOCTYPE html><html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<title>WS Global - Account</title>
<style>""" + BASE_STYLE + """
body { padding:40px 16px 32px; display:flex; justify-content:center; }
.wrap { width:100%; max-width:480px; }

.profile-card {
    border-radius:28px; padding:32px 26px; margin-bottom:18px; color:#fff;
    background: linear-gradient(135deg, rgba(0,180,219,0.95), rgba(0,131,176,0.95)),
                radial-gradient(circle at 80% 10%, rgba(255,255,255,0.25), transparent 50%);
    backdrop-filter:blur(30px) saturate(190%); -webkit-backdrop-filter:blur(30px) saturate(190%);
    border:1px solid rgba(255,255,255,0.35);
    box-shadow: 0 16px 44px rgba(0,180,219,0.32), inset 0 1px 0 rgba(255,255,255,0.4);
    text-align:center; position:relative; overflow:hidden;
}
.profile-card::after {
    content:""; position:absolute; width:200px; height:200px;
    background:rgba(255,255,255,0.12); border-radius:50%;
    top:-100px; right:-70px; animation: float 8s ease-in-out infinite;
}
@keyframes float { 0%,100%{transform:translate(0,0) scale(1);} 50%{transform:translate(-15px,20px) scale(1.1);} }
.avatar {
    width:76px; height:76px; margin:0 auto 14px;
    border-radius:50%; background:rgba(255,255,255,0.22);
    display:flex; justify-content:center; align-items:center;
    font-size:30px; font-weight:700;
    backdrop-filter:blur(14px); -webkit-backdrop-filter:blur(14px);
    border:2px solid rgba(255,255,255,0.4);
    box-shadow: 0 8px 24px rgba(0,0,0,0.15);
}
.account-name { font-size:20px; font-weight:700; letter-spacing:0.3px; }
.account-id { font-size:12.5px; opacity:0.9; margin-top:5px; font-weight:500; }

.glass {
    border-radius:22px; padding:6px 20px; margin-bottom:14px;
    background:rgba(255,255,255,0.5);
    backdrop-filter:blur(30px) saturate(190%);
    -webkit-backdrop-filter:blur(30px) saturate(190%);
    border:1px solid rgba(255,255,255,0.7);
    box-shadow:0 8px 28px rgba(31,38,135,0.08), inset 0 1px 0 rgba(255,255,255,0.9);
}
.section-title {
    font-size:11.5px; font-weight:700; color:#00b4db;
    padding:16px 0 6px; text-transform:uppercase; letter-spacing:0.8px;
}
.row {
    display:flex; justify-content:space-between; align-items:center;
    padding:13px 0; font-size:14px;
    border-bottom:1px solid rgba(180,190,210,0.22); gap:12px;
}
.row:last-child { border-bottom:none; }
.row .k { color:#8a94a8; font-weight:500; flex-shrink:0; font-size:13.5px; }
.row .v { color:#2f3b52; font-weight:600; text-align:right;
          word-break:break-all; font-size:13.5px; }
.row .v .usd { color:#27ae60; font-weight:700; margin-left:6px; }

.logout-btn {
    width:100%; padding:15px; margin-top:10px;
    border:1px solid rgba(231,76,60,0.25); border-radius:18px;
    background:rgba(255,255,255,0.42);
    backdrop-filter:blur(30px) saturate(190%);
    -webkit-backdrop-filter:blur(30px) saturate(190%);
    color:#e74c3c; font-size:15px; font-weight:700;
    text-align:center; text-decoration:none; display:block; cursor:pointer;
    box-shadow: 0 8px 24px rgba(231,76,60,0.12), inset 0 1px 0 rgba(255,255,255,0.9);
    transition: all 0.45s var(--spring);
}
.logout-btn:hover {
    background:rgba(231,76,60,0.1); transform:translateY(-2px) scale(1.01);
}
.logout-btn:active { transform:scale(0.96); }
</style></head><body>
<div class="wrap" data-page="account">
    <div class="profile-card">
        <div class="avatar">{{ initial }}</div>
        <div class="account-name">{{ info.account }}</div>
        <div class="account-id">ID: {{ info.id }}</div>
    </div>

    <div class="glass">
        <div class="section-title">Account Details</div>
        <div class="row"><span class="k">Account</span><span class="v">{{ info.account }}</span></div>
        <div class="row"><span class="k">User ID</span><span class="v">{{ info.id }}</span></div>
        <div class="row"><span class="k">Country</span><span class="v">{{ info.country }}</span></div>
        <div class="row"><span class="k">Balance</span><span class="v">${{ balance }}</span></div>
    </div>

    <div class="glass">
        <div class="section-title">Wallet</div>
        <div class="row"><span class="k">Card</span><span class="v">{{ info.cardname or "—" }}</span></div>
        <div class="row"><span class="k">Bank</span><span class="v">{{ info.bankname or "—" }}</span></div>
        <div class="row"><span class="k">Address</span><span class="v">{{ info.bankcard or "—" }}</span></div>
    </div>

    <div class="glass">
        <div class="section-title">Bonus Points</div>
        <div class="row">
            <span class="k">Promo</span>
            <span class="v">{{ info.promobonus }} pts<span class="usd">${{ promo_usd }}</span></span>
        </div>
        <div class="row">
            <span class="k">Task</span>
            <span class="v">{{ info.taskbonus }} pts<span class="usd">${{ task_usd }}</span></span>
        </div>
    </div>

    <a href="/logout" class="logout-btn">Logout</a>
</div>
__BOTTOM_NAV__
</body></html>
"""


# ===================== ROUTES =====================
@app.route("/", methods=["GET", "POST"])
def login():
    if "user_info" in session and "token" in session:
        return redirect(url_for("dashboard"))

    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if not username or not password:
            error = "Account and password are required."
        else:
            status, data = api_post(
                LOGIN_PATH,
                {"account": username, "password": password},
                build_login_headers(),
            )
            if (status == 200 and isinstance(data, dict)
                    and data.get("code") == 0
                    and isinstance(data.get("data"), dict)):
                info = data["data"].get("info", {})
                token = data["data"].get("token", "") or data.get("token", "")
                session["user_info"] = info
                session["token"] = token
                return redirect(url_for("dashboard"))
            else:
                error = (data.get("message") if isinstance(data, dict) else None) or "Login failed."

    return render_template_string(LOGIN_PAGE, error=error)


@app.route("/dashboard")
def dashboard():
    r = require_login()
    if r: return r

    fetch_userinfo()
    info = session["user_info"]

    flags = {"BD": "🇧🇩", "IN": "🇮🇳", "PK": "🇵🇰",
             "US": "🇺🇸", "GB": "🇬🇧", "MY": "🇲🇾"}
    country_flag = flags.get(info.get("country", ""), "")

    balance = pts_usd(info.get("balance", 0))
    history = get_history(info.get("account", ""))

    html = HOME_PAGE.replace("__BOTTOM_NAV__", render_nav("dashboard"))
    return render_template_string(
        html,
        info=info, balance=balance,
        country_flag=country_flag, history=history,
    )


@app.route("/task")
def task():
    r = require_login()
    if r: return r

    account = session["user_info"].get("account", "")

    fetch_userinfo()
    info = session["user_info"]

    send_result = None
    cooldown = 0
    sr = session.get("task_send_result")
    if sr and time.time() - sr.get("ts", 0) < 120:
        send_result = sr
        cooldown = max(0, int(sms_cooldowns.get(account, 0) - time.time()))
    else:
        session.pop("task_send_result", None)

    code_result = None
    cr = session.get("task_code_result")
    if cr and time.time() - cr.get("ts", 0) < 300:
        code_result = cr
    else:
        session.pop("task_code_result", None)

    ok, items = fetch_online_numbers()
    online_items = [
        {"id": it.get("id"), "number": str(it.get("wsnumber", "")), "flag": detect_flag(it.get("wsnumber", ""))}
        for it in items
    ]

    html = TASK_PAGE.replace("__BOTTOM_NAV__", render_nav("task"))
    return render_template_string(
        html,
        info=info,
        error=None,
        send_result=send_result,
        cooldown=cooldown,
        code_result=code_result,
        online_items=online_items,
        online_count=len(online_items),
        max_count=NEXT_MAX,
    )


@app.route("/task_send", methods=["POST"])
def task_send():
    r = require_login()
    if r: return r

    account = session["user_info"].get("account", "")

    with _busy_lock:
        if account in sms_busy:
            return redirect(url_for("task"))
        cooldown_left = max(0, int(sms_cooldowns.get(account, 0) - time.time()))
        if cooldown_left > 0:
            return redirect(url_for("task"))
        sms_busy.add(account)

    try:
        result = _do_send_round(account)
        if result and not result.get("empty"):
            session["task_send_result"] = {**result, "ts": time.time()}
    finally:
        with _busy_lock:
            sms_busy.discard(account)

    return redirect(url_for("task"))


@app.route("/task_send_again", methods=["POST"])
def task_send_again():
    return task_send()


@app.route("/task_send_single", methods=["POST"])
def task_send_single():
    r = require_login()
    if r: return r

    wsid = request.form.get("wsid")
    phone = request.form.get("phone")
    account = session["user_info"].get("account", "")

    if not wsid or not phone:
        return redirect(url_for("task"))

    with _busy_lock:
        if account in sms_busy:
            return redirect(url_for("task"))
        sms_busy.add(account)

    try:
        old_info = session.get("user_info", {})
        try:
            old_bal = float(old_info.get("balance", 0))
        except Exception:
            old_bal = 0.0

        info = session.get("user_info", {})
        token = session.get("token", "")
        user_id = info.get("id", "")
        
        item = {"id": int(wsid), "wsnumber": phone}
        phone_res, ok = send_one_sms(token, account, user_id, item)

        fetch_userinfo()
        new_info = session.get("user_info", {})
        try:
            new_bal = float(new_info.get("balance", 0))
        except Exception:
            new_bal = 0.0

        added = new_bal - old_bal

        item_rows = [{
            "phone": phone,
            "flag": detect_flag(phone),
            "ok": ok,
            "count": 1 if ok else 0
        }]

        result = {
            "total": 1,
            "success": 1 if ok else 0,
            "old_balance": pts_usd(old_bal),
            "new_balance": pts_usd(new_bal),
            "added": pts_usd(added),
            "results": item_rows,   # ✅ FIXED: "items" → "results"
        }
        session["task_send_result"] = {**result, "ts": time.time()}
        
        add_history(account, {
            "time": time.strftime("%H:%M"),
            "date": time.strftime("%Y-%m-%d"),
            "total": 1,
            "success": result["success"],
            "added_usd": pts_usd(added),
            "balance_usd": pts_usd(new_bal),
        })
        
        sms_cooldowns[account] = time.time() + SMS_COOLDOWN

    except Exception as e:
        print(f"Single send error: {e}")
    finally:
        with _busy_lock:
            sms_busy.discard(account)

    return redirect(url_for("task"))


@app.route("/task_check", methods=["POST"])
def task_check():
    r = require_login()
    if r: return r

    number = request.form.get("number", "").strip()
    if not number.isdigit() or len(number) < 6:
        return redirect(url_for("task"))

    code, err = fetch_code(number)
    if code:
        session["task_code_result"] = {
            "code": code,
            "number": number,
            "orig": number,
            "count": 0,
            "ts": time.time(),
        }
    return redirect(url_for("task"))


@app.route("/task_next", methods=["POST"])
def task_next():
    r = require_login()
    if r: return r

    orig = request.form.get("orig", "").strip()
    count = int(request.form.get("count", 0) or 0)

    if not orig.isdigit() or count >= NEXT_MAX:
        return redirect(url_for("task"))

    new_count = count + 1
    new_number = next_variant(orig, new_count)
    code, err = fetch_code(new_number)

    if code:
        session["task_code_result"] = {
            "code": code,
            "number": new_number,
            "orig": orig,
            "count": new_count,
            "ts": time.time(),
        }
    return redirect(url_for("task"))


@app.route("/task_clear_code", methods=["POST"])
def task_clear_code():
    session.pop("task_code_result", None)
    return redirect(url_for("task"))


@app.route("/account")
def account():
    r = require_login()
    if r: return r

    fetch_userinfo()
    info = session["user_info"]
    account_name = info.get("account", "?") or "?"

    balance = pts_usd(info.get("balance", 0))
    promo_usd = pts_usd(info.get("promobonus", 0))
    task_usd = pts_usd(info.get("taskbonus", 0))

    html = ACCOUNT_PAGE.replace("__BOTTOM_NAV__", render_nav("account"))
    return render_template_string(
        html,
        info=info,
        initial=account_name[0].upper() if account_name else "?",
        balance=balance, promo_usd=promo_usd, task_usd=task_usd,
    )


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ===================== MAIN =====================
def get_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    ip = get_ip()
    port = int(os.environ.get("PORT", "5000"))
    print("\n" + "="*55)
    print("🚀 WS Global Site Started")
    print(f"🌐 Local   : http://127.0.0.1:{port}")
    print(f"📱 Network : http://{ip}:{port}")
    print("="*55)
    print("Nav: Home | Task | Account")
    print("Task: Send single + Send all + Get Code + Online")
    print("="*55 + "\n")
    app.run(host="0.0.0.0", port=port, debug=False)