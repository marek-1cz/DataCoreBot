# -*- coding: utf-8 -*-
import os
import sys

# Moduly (mapa, local_db, cloudflare_d1...) dělají `from main import ...`. Při spuštění `python main.py` je tento
# soubor modul "__main__", takže bez aliasu by se main.py načetl podruhé jako "main" (druhá kopie cache, vláken
# a stavu => různé části systému by viděly jiná data, např. jiná přihlášení). Alias zajistí jednu sdílenou instanci.
if __name__ == "__main__":
    sys.modules.setdefault("main", sys.modules["__main__"])

# === OPTIMALIZACE PAMĚTI PRO 512 MB CONTAINER (KOYEB OOM EXIT 9 PREVENCE) ===
os.environ.setdefault("MALLOC_ARENA_MAX", "2")
import threading
try:
    threading.stack_size(512 * 1024)  # 512 KB zásobník na vlákno místo výchozích 8 MB na Linuxu
except Exception:
    pass

import time
import signal
import atexit
from datetime import datetime
import discord
from discord.ext import commands, tasks
from flask import Flask, render_template_string, request, redirect, url_for, session, flash, Response, stream_with_context, jsonify, make_response
from functools import wraps
from threading import Thread
from supabase import create_client
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import asyncio
import uuid
import ipaddress
import urllib.request
import http.cookiejar
import json
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import traceback
import re
import gc
import random
import logging
import io
from werkzeug.exceptions import HTTPException

from interaktivnimapa import mapa_bp, start_map_background_task, DEPOT_DISCORD_QUEUE, DEPOT_ZONES

try:
    from html_templates import *
except ImportError as e:
    print(f"KRITICKÁ CHYBA IMPORTU ŠABLON: {e}")

_template_names = [
    'BASE_HTML', 'PUBLIC_LAYOUT', 'DASHBOARD_LAYOUT', 'HTML_HOME', 'HTML_DOWNLOADS_MAIN',
    'HTML_TEAM', 'HTML_PUBLIC_STATS', 'HTML_CLAIM', 'HTML_STATS', 'HTML_APP_MANAGEMENT',
    'HTML_NOTIFICATIONS', 'HTML_DOWNLOADS_MGMT', 'HTML_PENDING_ROLES', 'HTML_TEAM_ADD',
    'HTML_IDS', 'HTML_DASHBOARD_MAIN', 'HTML_SUPPORTERS', 'HTML_SUPPORTERS_MGMT',
    'HTML_FEEDBACK', 'HTML_WAIT_AUTH', 'HTML_LOGIN', 'HTML_PROVOZ_IDPK', 'HTML_REGISTER', 'HTML_UCET',
    'HTML_DASHBOARD_NOTIFICATIONS_MGMT'
]
for _name in _template_names:
    if _name not in globals():
        globals()[_name] = f"<div style='background:#0f172a; color:#ef4444; padding:40px; text-align:center; font-family:sans-serif;'><h2>CHYBA ŠABLONY</h2><p>Šablona <b>{_name}</b> chybí!</p></div>"

try:
    from status_dashboard import HTML_STATUS_SECTION
except ImportError:
    HTML_STATUS_SECTION = ""

os.environ['TZ'] = 'Europe/Prague'
try:
    time.tzset()
except AttributeError:
    pass

# Automatické načtení lokálního .env souboru pro localhost vývoj
_env_path = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(_env_path):
    try:
        with open(_env_path, "r", encoding="utf-8") as _ef:
            for _line in _ef:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    _k = _k.strip()
                    _v = _v.strip().strip("'").strip('"')
                    if _k and _k not in os.environ:
                        os.environ[_k] = _v
        print("[ENV] Lokální konfigurace z .env byla úspěšně načtena.", flush=True)
    except Exception as _e_env:
        print(f"[ENV] Chyba při čtení .env: {_e_env}", flush=True)

print("=== START PROJEKTU OIS IDPK ===", flush=True)

try:
    from local_db import init_local_db, try_sync_to_supabase, local_spz_upsert, check_offline_login
    init_local_db()
    _HAS_LOCAL_DB = True
except Exception as _e_ldb:
    _HAS_LOCAL_DB = False
    print(f'[LOCAL DB] Modul local_db neni dostupny: {_e_ldb}', flush=True)

import html as _html
import secrets as _secrets
import hmac as _hmac
import hashlib as _hashlib
from collections import defaultdict

def set_setting_db(db, key, value):
    try:
        if db:
            res = db.table("settings").select("*").eq("setting_key", key).execute()
            if res.data:
                db.table("settings").update({"setting_value": value}).eq("setting_key", key).execute()
            else:
                db.table("settings").insert({"setting_key": key, "setting_value": value}).execute()
        if "_SETTINGS_CACHE" in globals():
            _SETTINGS_CACHE[key] = (time.time(), value)
        return True
    except Exception as e:
        print(f"Error updating setting {key}: {e}")
        return False

app = Flask(__name__)
# ── Secret key MUSTÍ být nastaven jako env proměnná FLASK_SECRET_KEY ──
_flask_secret = os.environ.get('FLASK_SECRET_KEY')
if not _flask_secret:
    # BEZPEČNOST: dřív se použil veřejně známý pevný klíč => kdokoli mohl podvrhnout session (i admin).
    # Teď se vygeneruje náhodný klíč a uloží do souboru; pro trvalé nasazení nastav FLASK_SECRET_KEY v prostředí.
    _sk_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".flask_secret")
    try:
        if os.path.exists(_sk_file):
            _flask_secret = open(_sk_file, "r", encoding="utf-8").read().strip()
        if not _flask_secret:
            import secrets as _secrets
            _flask_secret = _secrets.token_hex(32)
            with open(_sk_file, "w", encoding="utf-8") as _f:
                _f.write(_flask_secret)
            try: os.chmod(_sk_file, 0o600)
            except Exception: pass
    except Exception:
        import secrets as _secrets
        _flask_secret = _secrets.token_hex(32)
    print('[SECURITY] FLASK_SECRET_KEY není nastaven – použit náhodný klíč (po restartu/redeployi se přihlášení přes Flask session mohou zneplatnit). Nastav FLASK_SECRET_KEY v prostředí.', flush=True)
app.secret_key = _flask_secret
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('KOYEB_APP_NAME') is not None  # Koyeb běží na HTTPS, lokálně HTTP

app.register_blueprint(mapa_bp)

# ── Whitelist povolených originů pro CORS ──
_CORS_ORIGINS = {
    'https://datacorebot.koyeb.app',
    'https://ois-idpk.cz',
    'https://www.ois-idpk.cz',
    'http://localhost:5000',
    'http://127.0.0.1:5000',
    'http://localhost:3000',
    'http://127.0.0.1:3000',
    'null'
}

@app.after_request
def add_security_headers(response):
    # CORS – pouze whitelisted origins nebo veřejné informační endpointy
    origin = request.headers.get('Origin', '')
    _sensitive_null = request.path.startswith(('/dashboard', '/api/ucet', '/api/auth', '/api/admin', '/api/d1', '/api/community-routes/pending', '/api/community-routes/decision'))
    if (origin in _CORS_ORIGINS and not (origin == 'null' and _sensitive_null)) or request.path.startswith('/api/stats') or request.path.startswith('/api/supporters'):
        response.headers['Access-Control-Allow-Origin'] = origin if origin and origin != 'null' else '*'
        response.headers['Vary'] = 'Origin'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type,Authorization,X-Session-Token,Range'
    response.headers['Access-Control-Allow-Methods'] = 'GET,POST,OPTIONS'
    # Bezpečnostní hlavičky
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy'] = 'geolocation=(), camera=(), microphone=()'
    response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    response.headers['Content-Security-Policy'] = "default-src 'self' https: data: blob: 'unsafe-inline' 'unsafe-eval';"
    if request.path.startswith(('/api', '/dashboard', '/admin', '/debug', '/old', '/mapa_admin', '/blocked', '/login_blocked', '/ucet', '/overeni', '/launcher-prihlaseni', '/Launcher-prihlaseni')):
        response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return response

@app.before_request
def _req_timer_start():
    request._t0 = time.time()

@app.after_request
def record_daily_requests(response):
    try:
        import daily_report_v2
        ms = (time.time() - getattr(request, "_t0", time.time())) * 1000.0
        daily_report_v2.REQ.record(response.status_code, request.path, ms)
    except Exception:
        pass
    try:
        from daily_reporter import TRACKER
        TRACKER.record_request(response.status_code, request.path)
    except Exception:
        pass
    return response

def get_prague_time():
    return datetime.now(ZoneInfo('Europe/Prague')).replace(tzinfo=None)

DEPLOY_TIME = get_prague_time().strftime("%d.%m.%Y %H:%M:%S")
SERVER_START_ISO = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def render_error_page(code: int, title: str, summary: str, icon: str = "fa-triangle-exclamation"):
    """Vykreslí moderní chybovou stránku v designu nového webu podle šablony chyba-404.html."""
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "chyba-404.html")
        if not os.path.exists(path):
            path = os.path.join(os.path.dirname(curr_dir), "chyba-404.html")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
            content = content.replace("window.OIS_ERROR||", f"window.OIS_ERROR||{code}||")
            content = content.replace('<html lang="cs">', f'<html lang="cs" data-error="{code}">')
            try:
                if "is_admin_bypass_active" in globals() and is_admin_bypass_active() and "ADMIN_BYPASS_BAR" in globals() and ADMIN_BYPASS_BAR and "</body>" in content:
                    content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
            except Exception:
                pass
            return content
    except Exception as err:
        print(f"[RENDER-ERROR-PAGE-ERR] {err}", flush=True)

    return f"""<!DOCTYPE html>
<html lang="cs">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Chyba {code} | DataCore</title>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
  <style>
    * {{ margin:0; padding:0; box-sizing:border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }}
    body {{
      background: #070b14;
      color: #e2e8f0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px 16px;
      overflow-x: hidden;
      position: relative;
    }}
    body::before {{
      content: "";
      position: fixed;
      top: -30%; left: -30%; width: 160%; height: 160%;
      background: radial-gradient(circle at 50% 40%, rgba(239, 68, 68, 0.14), rgba(56, 189, 248, 0.05) 45%, transparent 70%);
      pointer-events: none;
      z-index: 0;
    }}
    .err-card {{
      position: relative;
      z-index: 1;
      width: 100%;
      max-width: 520px;
      background: rgba(15, 23, 42, 0.85);
      backdrop-filter: blur(20px);
      -webkit-backdrop-filter: blur(20px);
      border: 1px solid rgba(239, 68, 68, 0.35);
      box-shadow: 0 25px 70px rgba(0, 0, 0, 0.85), 0 0 35px rgba(239, 68, 68, 0.18);
      border-radius: 24px;
      padding: 44px 32px;
      text-align: center;
    }}
    @media (prefers-reduced-motion: no-preference) {{
      .err-card {{
        animation: errFade 0.5s cubic-bezier(0.16, 1, 0.3, 1);
      }}
      .err-icon-wrap {{
        animation: iconPulse 3.5s ease-in-out infinite;
      }}
    }}
    @keyframes errFade {{
      from {{ opacity: 0; transform: translateY(20px) scale(0.97); }}
      to {{ opacity: 1; transform: translateY(0) scale(1); }}
    }}
    @keyframes iconPulse {{
      0%, 100% {{ transform: scale(1); filter: drop-shadow(0 0 16px rgba(239, 68, 68, 0.45)); }}
      50% {{ transform: scale(1.06); filter: drop-shadow(0 0 28px rgba(239, 68, 68, 0.8)); }}
    }}
    .err-badge {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: rgba(239, 68, 68, 0.15);
      border: 1px solid rgba(239, 68, 68, 0.45);
      color: #fca5a5;
      padding: 6px 14px;
      border-radius: 20px;
      font-size: 12px;
      font-weight: 800;
      letter-spacing: 1px;
      text-transform: uppercase;
      margin-bottom: 22px;
    }}
    .err-title {{
      font-size: 24px;
      font-weight: 800;
      color: #ffffff;
      margin-bottom: 12px;
      letter-spacing: -0.4px;
    }}
    .err-desc {{
      font-size: 14px;
      color: #94a3b8;
      line-height: 1.6;
      margin-bottom: 30px;
      max-width: 420px;
      margin-left: auto;
      margin-right: auto;
    }}
    .err-actions {{
      display: flex;
      gap: 12px;
      justify-content: center;
      flex-wrap: wrap;
    }}
    .btn-act {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      padding: 12px 22px;
      border-radius: 12px;
      font-size: 14px;
      font-weight: 700;
      cursor: pointer;
      text-decoration: none;
      transition: all 0.25s ease;
      min-width: 140px;
    }}
    .btn-act-back {{
      background: rgba(30, 41, 59, 0.85);
      border: 1px solid #334155;
      color: #e2e8f0;
    }}
    .btn-act-back:hover {{
      background: #334155;
      color: #ffffff;
      transform: translateY(-2px);
    }}
    .btn-act-home {{
      background: linear-gradient(135deg, #0284c7, #38bdf8);
      border: none;
      color: #070b14;
      box-shadow: 0 4px 18px rgba(56, 189, 248, 0.35);
    }}
    .btn-act-home:hover {{
      box-shadow: 0 6px 24px rgba(56, 189, 248, 0.55);
      transform: translateY(-2px);
      color: #000000;
    }}
  </style>
</head>
<body>
  <div class="err-card">
    <div class="err-badge"><i class="fas fa-triangle-exclamation"></i> Kód {code}</div>
    <div class="err-icon-wrap" style="font-size: 52px; color: #ef4444; margin-bottom: 18px;">
      <i class="fas {icon}"></i>
    </div>
    <h1 class="err-title">{title}</h1>
    <p class="err-desc">{summary}</p>
    <div class="err-actions">
      <button class="btn-act btn-act-back" onclick="if(window.history.length > 1) {{ window.history.back(); }} else {{ window.location.href='/'; }}">
        <i class="fas fa-arrow-left"></i> O krok zpět
      </button>
      <a href="/" class="btn-act btn-act-home">
        <i class="fas fa-house"></i> Domů
      </a>
    </div>
  </div>
  <script>
    if (navigator.hardwareConcurrency && navigator.hardwareConcurrency < 4) {{
      let c = document.querySelector('.err-card');
      if (c) {{ c.style.backdropFilter = 'none'; c.style.webkitBackdropFilter = 'none'; c.style.background = '#0f172a'; }}
    }}
  </script>
</body>
</html>"""

@app.errorhandler(Exception)
def handle_exception(e):
    # Handle D1 Budget Exceeded specifically
    from cloudflare_d1 import D1BudgetExceeded
    if isinstance(e, D1BudgetExceeded):
        code = 503
        err_str = str(e)
        tb = traceback.format_exc()
        print(f'[D1 BUDGET EXCEEDED] {err_str}', flush=True)
        
        # Zalogovat na discord do kanálu 📲・error-app (a záložně do logs)
        try:
            send_log("💾 D1 BUDGET EXCEEDED", f"**Operace:** `{e.operation}`\n**Tier:** `{e.tier}`\n**Zpráva:** `{err_str}`", 0xf59e0b, channel_name="📲・error-app")
        except Exception:
            pass
        
        summary = f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže zpracovat váš požadavek. Zkuste to prosím později."
        return render_error_page(503, "Databáze přetížená", summary, "fa-database"), 503
    
    if isinstance(e, HTTPException):
        code = e.code or 404
        title = "Stránka nenalezena" if code == 404 else f"Chyba {code}"
        summary = "Požadovaná stránka na serveru neexistuje nebo byla přesunuta." if code == 404 else "Přístup k tomuto prostředku byl odepřen."
        icon = "fa-compass" if code == 404 else "fa-shield-halved"
        return render_error_page(code, title, summary, icon), code
    
    code = 500
    err_str = str(e)
    tb = traceback.format_exc()
    print('[ERROR 500]', tb, flush=True)
    try:
        from daily_reporter import TRACKER
        TRACKER.record_request(500, request.path, err_str)
    except Exception:
        pass

    # Zjistit uživatele pokud je přihlášen
    user_info = "Nepřihlášený návštěvník"
    cookie_token = request.cookies.get('web_session_token')
    if cookie_token:
        try:
            u = get_cached_session_user(cookie_token)
            if u:
                u_nick = u.get('nick') or u.get('email') or 'Uživatel'
                u_did = u.get('discord_id') or 'Nezadáno'
                user_info = f"**{u_nick}** (Discord ID: `{u_did}`, User ID: `{u.get('id')}`)"
        except Exception:
            pass

    # Zalogovat na discord do kanálu 📲・error-app (a záložně do logs)
    try:
        short_tb = tb[-1600:] if len(tb) > 1600 else tb
        err_field = f"**Uživatel:** {user_info}\n**URL:** `{request.method} {request.path}`\n**Chyba:** `{err_str[:300]}`\n```py\n{short_tb}\n```"
        send_log("📲 APLIKAČNÍ CHYBA (Web 500)", err_field, 0xef4444, channel_name="📲・error-app")
    except Exception as ex_l:
        print(f"[ERR LOG FAIL] {ex_l}", flush=True)

    summary = "Při zpracování požadavku došlo k neočekávané chybě serveru. Chyba byla automaticky nahlášena vývojářům."
    if "402" in err_str or "egress" in err_str.lower() or "payment required" in err_str.lower():
        summary = "Byl překročen datový limit databáze. Provoz nyní běží v nouzovém režimu ze zálohy."
        try:
            global EGRESS_SAVE_MODE
            EGRESS_SAVE_MODE = True
            send_log("🚨 Nouzový stav: Supabase 402 Detekováno!", "Byl detekován kód 402 / vyčerpaný limit Supabase.", 0xef4444, channel_name="📲・error-app", pings=["👑| Project Owner", "-Executive Board-"])
        except Exception:
            pass

    return render_error_page(500, "Vyskytla se chyba", summary, "fa-circle-exclamation"), 500

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
SMTP_EMAIL = (os.environ.get("SMTP_EMAIL") or os.environ.get("SMTP_USER") or os.environ.get("EMAIL_USER") or "datacorebot.admin@gmail.com").strip().strip('"').strip("'")
SMTP_PASSWORD = (os.environ.get("SMTP_PASSWORD") or os.environ.get("SMTP_PASS") or os.environ.get("EMAIL_PASS") or "").strip().strip('"').strip("'")
BMAC_WEBHOOK_SECRET = os.environ.get("BMAC_WEBHOOK_SECRET", "")
_db_client = None

# ── Dynamický egress monitor a nouzový štít (Turso DB má 1 mld čtení/měsíc, bez limitu egressu) ──
EGRESS_SAVE_MODE: bool = False
EGRESS_USED_GB: float = 0.0
EGRESS_LIMIT_GB: float = 500.0   # Turso Cloud limit
EGRESS_WARN_PCT: float = 90.0
_last_egress_check: float = 0.0
_EGRESS_CHECK_INTERVAL: int = 3600

_STATS_SUMMARY_CACHE = {"ts": 0, "data": None}
_SUMMARY_BACKUP_FILE = os.path.join(os.path.dirname(__file__), "summary_backup.json")
_USERS_BACKUP_FILE = os.path.join(os.path.dirname(__file__), "users_backup.json")
_AUTH_TOKEN_STATUS: dict = {}  # {str(discord_id): "approved" | "rejected" | "timeout" | "waiting"}
_DASHBOARD_AUTH_TIMEOUTS: dict = {}  # {str(discord_id): float(lockout_until_timestamp)}
_PENDING_REGISTRATIONS: dict = {}  # {email.lower(): {"email": str, "nick": str, "token": str, "expires_at": int, "intent": str, "created_at": float}}
_EMAIL_AUTH_STATUS: dict = {}  # {email.lower(): {"status": "waiting"|"approved", "token": str, "user": dict, "expires_at": int}}
_RECENTLY_VERIFIED_TOKENS: dict = {}  # {token.upper(): {"time": float, "user": dict, "email": str, "perm_token": str}}
_PENDING_DISCORD_AUTH: dict = {}  # {str(discord_id): {"token": str, "created_at": float}}
_EMAIL_VERIFY_FAILS: dict = {}  # {email.lower(): int}
_USER_ID_LOCK = threading.RLock()
_RESERVED_LOGIN_TOKENS = {"", "APPROVED", "USED", "REJECTED", "WAITING", "TIMEOUT"}

def _is_reserved_login_token(tok: str) -> bool:
    return str(tok or "").strip().upper() in _RESERVED_LOGIN_TOKENS

def _make_email_magic_sig(email_str: str, token: str) -> str:
    msg = f"{str(email_str or '').strip().lower()}:{str(token or '').strip().upper()}".encode("utf-8")
    return _hmac.new(str(app.secret_key).encode("utf-8"), msg, _hashlib.sha256).hexdigest()[:24]

def _verify_email_magic_sig(email_str: str, token: str, sig: str) -> bool:
    s = str(sig or "").strip()
    if not s or not email_str or not token:
        return False
    return _hmac.compare_digest(_make_email_magic_sig(email_str, token), s)

def _launcher_token_salt(u: dict) -> str:
    base = f"{str(u.get('discord_id') or '').strip()}|{str(u.get('email') or '').strip().lower()}"
    return _hashlib.sha256(base.encode("utf-8")).hexdigest()[:12]

def _make_launcher_session_token(u: dict, ttl_days: int = 30) -> str:
    uid = str(u.get("id") or "").strip()
    if not uid.isdigit():
        return _secrets.token_hex(32)
    exp_ts = int(time.time()) + (ttl_days * 86400)
    salt = _launcher_token_salt(u)
    msg = f"lt1:{uid}:{exp_ts}:{salt}".encode("utf-8")
    sig = _hmac.new(str(app.secret_key).encode("utf-8"), msg, _hashlib.sha256).hexdigest()[:32]
    return f"lt1.{uid}.{exp_ts}.{sig}"

def _verify_launcher_session_token(token: str, db=None):
    raw = str(token or "").strip()
    if not raw.startswith("lt1."):
        return None
    parts = raw.split(".")
    if len(parts) != 4:
        return None
    _, uid_str, exp_str, sig = parts
    if not uid_str.isdigit() or not exp_str.isdigit() or len(sig) != 32:
        return None
    if int(time.time()) > int(exp_str):
        return None
    if db is None:
        db = get_db()
    u = None
    if db:
        try:
            res = db.table("users").select("*").eq("id", int(uid_str)).execute().data
            if res:
                u = res[0]
        except Exception:
            pass
    if not u:
        for bu in _get_fallback_users():
            if str(bu.get("id") or "") == uid_str:
                u = bu
                break
    if not u or u.get("is_banned") or u.get("is_deleted"):
        return None
    salt = _launcher_token_salt(u)
    msg = f"lt1:{uid_str}:{exp_str}:{salt}".encode("utf-8")
    expected_sig = _hmac.new(str(app.secret_key).encode("utf-8"), msg, _hashlib.sha256).hexdigest()[:32]
    if not _hmac.compare_digest(expected_sig, sig):
        return None
    return u

def _user_has_dash_access(u: dict) -> bool:
    if not u or u.get("is_banned") or u.get("is_deleted"):
        return False
    role_tokens = {r.strip().upper() for r in re.split(r'[,;\s]+', str(u.get("role") or "")) if r.strip()}
    if role_tokens & {'SA', 'SUPERADMIN', 'DEV', 'DEVELOPER', 'ADMIN', 'SM'}:
        return True
    lvl = str(u.get("dashboard_level") or "admin").strip().lower()
    return bool(u.get("dashboard_access")) and lvl not in ("none", "")

def _mint_session_for_user(db, u: dict, prefer_signed: bool = False) -> str:
    writes_blocked = False
    try:
        from turso_db import is_turso_write_blocked
        writes_blocked = is_turso_write_blocked()
    except Exception:
        pass
    if prefer_signed or (writes_blocked and u and str(u.get("id") or "").isdigit()):
        perm_token = _make_launcher_session_token(u)
    else:
        perm_token = _secrets.token_hex(32)
    db_saved = False
    if db and u and not perm_token.startswith("lt1."):
        try:
            from session_manager import add_user_session
            res_s = add_user_session(db, u, perm_token, request)
            _invalidate_session_cache(user_id=u.get("id"))
            db_saved = bool(res_s)
        except Exception:
            pass
    if not db_saved and not perm_token.startswith("lt1.") and u and str(u.get("id") or "").isdigit():
        perm_token = _make_launcher_session_token(u)
    if u:
        _SESSION_CACHE[perm_token] = (time.time(), u)
    return perm_token

def _safe_int(val, default: int = 0) -> int:
    """Bezpečně převede int/float/text (např. '1796137696.0') na int bez ValueError."""
    if val is None or val == "":
        return default
    try:
        return int(float(str(val).strip()))
    except Exception:
        return default

_REVOKED_SESSION_TOKENS: dict = {}

def _revoke_session_token(tok: str):
    t = str(tok or "").strip()
    if not t:
        return
    now = time.time()
    _REVOKED_SESSION_TOKENS[t] = now
    if len(_REVOKED_SESSION_TOKENS) > 2000:
        cutoff = now - (31 * 86400)
        for k, ts in list(_REVOKED_SESSION_TOKENS.items()):
            if ts < cutoff:
                _REVOKED_SESSION_TOKENS.pop(k, None)

def _is_session_token_revoked(tok: str) -> bool:
    t = str(tok or "").strip()
    if not t:
        return False
    return t in _REVOKED_SESSION_TOKENS

def _clear_auth_session_cookies(resp):
    """Vymaže webové i admin cookies a Flask session se shodnými atributy."""
    try:
        session.clear()
        session.modified = True
    except Exception:
        pass
    _is_secure = bool(request.is_secure or request.headers.get('X-Forwarded-Proto', '') == 'https')
    sess_cookie = app.config.get('SESSION_COOKIE_NAME', 'session')
    for cname in ('web_session_token', 'admin_session_token', sess_cookie):
        resp.set_cookie(cname, '', expires=0, max_age=0, path='/', secure=_is_secure, httponly=True, samesite='Lax')
        resp.delete_cookie(cname, path='/')
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp


_GENERIC_NICKS = {"", "none", "null", "neznámý", "neznamy", "neznámý uživatel", "neznamy uzivatel", "uživatel", "uzivatel",
                  "návštěvník", "navstevnik", "řidič", "ridic", "driver", "unknown", "-"}

def _best_nick(u: dict) -> str:
    """Spolehlivě určí zobrazované jméno: reálný nick → jméno z Discordu (cache bota) → část e-mailu → Hráč #app_id.
    Nikdy nevrací 'Neznámý' a nikdy nevrací samotné číselné Discord ID."""
    if not u:
        return "Hráč"
    did = str(u.get("discord_id") or "").strip()
    nick = str(u.get("nick") or "").strip()
    if nick and nick.lower() not in _GENERIC_NICKS and nick != did and not nick.isdigit():
        return nick
    if did.isdigit():
        try:
            if bot is not None and bot.is_ready():
                m = None
                for g in bot.guilds:
                    m = g.get_member(int(did))
                    if m:
                        break
                dn = (getattr(m, "display_name", "") or getattr(m, "global_name", "") or getattr(m, "name", "")) if m else ""
                if not dn:
                    uo = bot.get_user(int(did))
                    dn = (getattr(uo, "display_name", "") or getattr(uo, "name", "")) if uo else ""
                if dn:
                    return str(dn)
        except Exception:
            pass
    em = str(u.get("email") or "").strip()
    if em and "@" in em:
        return em.split("@")[0]
    aid = str(u.get("app_id") or "").strip()
    return f"Hráč #{aid}" if aid and aid != "None" else "Hráč"

def _get_user_app_keys(u: dict) -> list:
    """Vrátí všechny identifikátory uživatele používané v app_sessions a statistikách."""
    if not u:
        return []
    keys = []
    raw_did = str(u.get("discord_id") or "").strip()
    if raw_did and raw_did not in ("None", "čeká na odpověd"):
        keys.append(raw_did)
    uid = u.get("id")
    if uid is not None and str(uid).strip() and str(uid).strip() != "999999":
        keys.append(f"email-{uid}")
    em = str(u.get("email") or "").strip().lower()
    if em:
        keys.append(f"email-{em}")
    seen = set()
    out = []
    for k in keys:
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out

def _merge_user_accounts(db, primary_u: dict, secondary_u: dict, extra_updates: dict = None) -> dict:
    """Sloučí dva uživatelské účty (Discord + E-mail) bez ztráty času, spuštění a herních statistik."""
    if not primary_u:
        return secondary_u
    if not secondary_u or str(secondary_u.get("id")) == str(primary_u.get("id")):
        return primary_u

    merged = dict(primary_u)
    sec_did = str(secondary_u.get("discord_id") or "").strip()
    pri_did = str(primary_u.get("discord_id") or "").strip()
    if (not pri_did or pri_did in ("None", "čeká na odpověd")) and sec_did and sec_did not in ("None", "čeká na odpověd"):
        merged["discord_id"] = sec_did
    if not merged.get("email") and secondary_u.get("email"):
        merged["email"] = secondary_u.get("email")
    if not merged.get("nick") and secondary_u.get("nick"):
        merged["nick"] = secondary_u.get("nick")
    if not merged.get("avatar_url") and secondary_u.get("avatar_url"):
        merged["avatar_url"] = secondary_u.get("avatar_url")
    if (not merged.get("hwid") or merged.get("hwid") == "None") and secondary_u.get("hwid"):
        merged["hwid"] = secondary_u.get("hwid")
    if not merged.get("ip_address") and secondary_u.get("ip_address"):
        merged["ip_address"] = secondary_u.get("ip_address")

    total_time = int(primary_u.get("total_time") or 0) + int(secondary_u.get("total_time") or 0)
    launch_count = int(primary_u.get("launch_count") or 0) + int(secondary_u.get("launch_count") or 0)
    is_supp = bool(primary_u.get("is_supporter") or secondary_u.get("is_supporter"))
    tier = max(int(primary_u.get("supporter_tier") or 0), int(secondary_u.get("supporter_tier") or 0))

    updates = {
        "discord_id": merged.get("discord_id"),
        "email": merged.get("email"),
        "avatar_url": merged.get("avatar_url") or "",
        "hwid": merged.get("hwid") or "",
        "ip_address": merged.get("ip_address") or "",
        "total_time": total_time,
        "launch_count": launch_count,
        "is_supporter": is_supp,
        "supporter_tier": tier,
    }
    if extra_updates:
        updates.update(extra_updates)
    merged.update(updates)

    target_keys = _get_user_app_keys(merged)
    target_key = target_keys[0] if target_keys else ""
    sec_keys = [k for k in _get_user_app_keys(secondary_u) if k != target_key]

    if db and target_key and sec_keys:
        for tbl in ("app_sessions", "user_stats_lines", "user_stats_stops"):
            for sk in sec_keys:
                try:
                    db.table(tbl).update({"discord_id": target_key}).eq("discord_id", sk).execute()
                except Exception:
                    pass

    if db and secondary_u.get("id") is not None:
        try:
            db.table("users").delete().eq("id", secondary_u.get("id")).execute()
        except Exception:
            pass
    if db and primary_u.get("id") is not None:
        try:
            db.table("users").update(updates).eq("id", primary_u.get("id")).execute()
        except Exception:
            pass
    _save_user_to_backup(merged)
    _invalidate_session_cache(user_id=primary_u.get("id"))
    _invalidate_session_cache(user_id=secondary_u.get("id"))
    return merged

def _apply_web_and_admin_cookies(resp, u: dict, perm_token: str, max_age: int = 30 * 86400):
    _is_secure = bool(request.is_secure or request.headers.get('X-Forwarded-Proto', '') == 'https')
    resp.set_cookie('web_session_token', perm_token, max_age=max_age, path='/', secure=_is_secure, httponly=True, samesite='Lax')
    if _user_has_dash_access(u):
        resp.set_cookie('admin_session_token', perm_token, max_age=max_age, secure=_is_secure, httponly=True, samesite='Lax')
        session.permanent = True
        session['logged_in'] = True
        session['discord_id'] = str(u.get('discord_id') or f"email-{u.get('id')}")
        session['discord_nick'] = u.get('nick') or u.get('email') or str(u.get('discord_id') or '')
        session['nick'] = u.get('nick')
        session['email'] = u.get('email')
        session['role'] = u.get('role')
        session['dashboard_level'] = u.get('dashboard_level') or 'admin'
    return resp

def validate_nickname(nick: str, db=None) -> tuple[bool, str]:
    """
    Validuje zadanou přezdívku uživatele:
    - Délka 5 až 32 znaků
    - Bezpečné znaky (česká abeceda, čísla, podtržítka, pomlčky, mezery, tečky)
    - Žádné HTML / řídící znaky / vícenásobné mezery
    - Unikátnost v lokální záloze i databázi
    Vrací: (is_valid: bool, error_message: str)
    """
    if not nick or not isinstance(nick, str):
        return False, "Přezdívka je povinná."
    
    n = nick.strip()
    if len(n) < 3:
        return False, "Přezdívka musí mít alespoň 3 znaky (povoleno 3 až 24 znaků)."
    if len(n) > 24:
        return False, "Přezdívka je příliš dlouhá (maximum je 24 znaků)."
    
    import re
    if not re.match(r"^[a-zA-Z0-9_\-\. áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]+$", n):
        return False, "Přezdívka smí obsahovat pouze písmena, číslice, mezeru, tečku, podtržítko nebo pomlčku."
    
    if "  " in n:
        return False, "Přezdívka nesmí obsahovat vícenásobné mezery za sebou."
    
    for u in _get_fallback_users():
        u_nick = str(u.get("nick") or "").strip().lower()
        if u_nick == n.lower():
            return False, "Tato přezdívka je již obsazena. Zvolte prosím jinou."
            
    if db:
        try:
            res = db.table("users").select("id,nick").ilike("nick", n).execute().data
            if res and len(res) > 0:
                return False, "Tato přezdívka je již obsazena. Zvolte prosím jinou."
        except Exception:
            pass

    return True, ""


# Časté překlepy v doméně -> co tím uživatel nejspíš myslel
_EMAIL_DOMAIN_TYPOS = {
    "gmial.com": "gmail.com", "gmai.com": "gmail.com", "gmal.com": "gmail.com", "gamil.com": "gmail.com", "gnail.com": "gmail.com",
    "gmail.cz": "gmail.com", "gmail.co": "gmail.com", "gmail.con": "gmail.com", "gmail.cm": "gmail.com", "gmaill.com": "gmail.com",
    "seznma.cz": "seznam.cz", "sezna.cz": "seznam.cz", "seznm.cz": "seznam.cz", "seznam.com": "seznam.cz", "senzam.cz": "seznam.cz",
    "seznam.c": "seznam.cz", "emial.cz": "email.cz", "emai.cz": "email.cz", "email.c": "email.cz", "centrun.cz": "centrum.cz",
    "centrum.c": "centrum.cz", "hotmial.com": "hotmail.com", "hotmai.com": "hotmail.com", "outlok.com": "outlook.com",
    "outloo.com": "outlook.com", "iclod.com": "icloud.com", "icloud.con": "icloud.com",
}
_EMAIL_DOMAIN_OK = {}      # doména -> (přijímá poštu, čas ověření)
_EMAIL_REFUSED = set()     # adresy, které poštovní server při odeslání odmítl


def _email_domain_accepts_mail(domain: str) -> bool:
    """Má doména poštovní server (MX), nebo aspoň adresu? Když se DNS nedá zeptat, adresu pustíme dál."""
    hit = _EMAIL_DOMAIN_OK.get(domain)
    if hit and time.time() - hit[1] < 86400:
        return hit[0]
    import urllib.request
    ok = False
    try:
        for rtype in ("MX", "A", "AAAA"):
            req = urllib.request.Request(f"https://cloudflare-dns.com/dns-query?name={domain}&type={rtype}", headers={"Accept": "application/dns-json"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                res = json.loads(resp.read())
            if res.get("Status") == 3:  # doména neexistuje
                break
            if res.get("Status") != 0:
                return True
            code = {"MX": 15, "A": 1, "AAAA": 28}[rtype]
            found = [a["data"] for a in res.get("Answer", []) if a.get("type") == code]
            if found:
                ok = found != ["0 ."]  # "0 ." = doména výslovně žádnou poštu nepřijímá
                break
    except Exception as e:
        print(f"[EMAIL] Doménu {domain} se nepodařilo ověřit: {e}", flush=True)
        return True
    if len(_EMAIL_DOMAIN_OK) > 500:
        _EMAIL_DOMAIN_OK.clear()
    _EMAIL_DOMAIN_OK[domain] = (ok, time.time())
    return ok


def validate_email_address(email: str) -> tuple[bool, str]:
    if not email or not isinstance(email, str):
        return False, "E-mailová adresa je povinná."
    e = email.strip().lower()
    import re
    m = re.fullmatch(r"[a-z0-9_+-]+(?:\.[a-z0-9_+-]+)*@((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{1,24})", e)
    if not m or len(e) > 120:
        return False, "Zadejte platnou e-mailovou adresu (bez mezer a diakritiky)."
    domain = m.group(1)
    if domain in _EMAIL_DOMAIN_TYPOS:
        return False, f"Nemá tam být {e.split('@')[0]}@{_EMAIL_DOMAIN_TYPOS[domain]}? Doména {domain} vypadá jako překlep."
    if e in _EMAIL_REFUSED:
        return False, "Na tuto adresu se e-mail nedal doručit, schránka neexistuje. Zkontrolujte prosím překlepy."
    if not _email_domain_accepts_mail(domain):
        return False, f"Doména {domain} neexistuje nebo nepřijímá e-maily. Zkontrolujte prosím překlepy."
    return True, ""


def _report_email(kind: str, to_email: str, err=None):
    """Zapíše výsledek odeslání e-mailu do systémového logu; neúspěch navíc pošle do logu na Discordu."""
    import smtplib
    if isinstance(err, smtplib.SMTPRecipientsRefused) and all(500 <= c[0] < 600 for c in err.recipients.values()):
        _EMAIL_REFUSED.add(str(to_email).strip().lower())
    name, _, domain = str(to_email).partition("@")
    try:
        from interaktivnimapa import sys_log
        sys_log(f"[E-MAIL] {kind} na {name[:2]}***@{domain}: " + (f"NEODESLÁNO – {err}".replace(str(to_email), "adresa") if err else "odesláno"))
    except Exception as e:
        print(f"[EMAIL] Nelze zapsat do logu: {e}", flush=True)
    if err:
        send_log("⚠️ E-mail se nepodařilo odeslat", f"**Druh:** {kind}\n**Příjemce:** `{to_email}`\n**Chyba:** `{err}`", 0xef4444)


_SUPPORTERS_BACKUP_FILE = os.path.join(os.path.dirname(__file__), "supporters_backup.json")
_SUPPORTERS_CACHE = {"ts": 0, "data": []}

def _get_fallback_supporters():
    try:
        if os.path.exists(_SUPPORTERS_BACKUP_FILE):
            with open(_SUPPORTERS_BACKUP_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return []


def _get_fallback_users():
    try:
        if os.path.exists(_USERS_BACKUP_FILE):
            with open(_USERS_BACKUP_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        print(f"[FALLBACK] Chyba cteni users_backup.json: {e}", flush=True)
    return []

_USERS_FILE_LOCK = threading.Lock()

def _save_user_to_backup(user_dict: dict):
    """Bezpečně a atomicky uloží nebo aktualizuje uživatele v users_backup.json."""
    if not user_dict:
        return
    with _USERS_FILE_LOCK:
        try:
            users = _get_fallback_users()
            u_id = user_dict.get("id")
            d_id = str(user_dict.get("discord_id") or "").strip()
            app_id = user_dict.get("app_id")
            email = str(user_dict.get("email") or "").strip().lower()

            found_idx = -1
            for idx, existing in enumerate(users):
                if u_id and existing.get("id") == u_id:
                    found_idx = idx
                    break
                if d_id and d_id not in ("None", "", "čeká na odpověd") and str(existing.get("discord_id")) == d_id:
                    found_idx = idx
                    break
                if app_id and existing.get("app_id") == app_id:
                    found_idx = idx
                    break
                if email and str(existing.get("email", "")).lower() == email:
                    found_idx = idx
                    break

            if found_idx >= 0:
                users[found_idx].update(user_dict)
            else:
                users.append(user_dict)

            temp_p = _USERS_BACKUP_FILE + ".tmp"
            with open(temp_p, "w", encoding="utf-8") as f:
                json.dump(users, f, ensure_ascii=False, indent=2)
            if os.path.exists(_USERS_BACKUP_FILE):
                os.replace(temp_p, _USERS_BACKUP_FILE)
            else:
                os.rename(temp_p, _USERS_BACKUP_FILE)
        except Exception as e:
            print(f"[USER BACKUP SAVE ERROR] {e}", flush=True)

_DELETED_TOMBSTONES_FILE = os.path.join(os.path.dirname(__file__), "deleted_users.json")

def _get_deleted_tombstones() -> dict:
    try:
        if os.path.exists(_DELETED_TOMBSTONES_FILE):
            with open(_DELETED_TOMBSTONES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {"app_ids": [1025, 1028, 2006], "ids": [44, 47, 77], "discord_ids": ["1501257673239433256", "1362792557561511956", "666729775879946253"]}

def _is_tombstoned_user(u: dict) -> bool:
    if not u or not isinstance(u, dict):
        return False
    t = _get_deleted_tombstones()
    t_app_ids = [str(x) for x in t.get("app_ids", [])]
    t_ids = [str(x) for x in t.get("ids", [])]
    t_discord_ids = [str(x) for x in t.get("discord_ids", [])]

    u_aid = str(u.get("app_id") or "").strip()
    u_id = str(u.get("id") or "").strip()
    u_did = str(u.get("discord_id") or "").strip()

    if u_aid and u_aid in t_app_ids:
        return True
    if u_id and u_id in t_ids:
        return True
    if u_did and u_did in t_discord_ids:
        return True
    return False

def _clear_tombstone(discord_id=None, email=None):
    try:
        t = _get_deleted_tombstones()
        d_str = str(discord_id).strip() if discord_id else None
        if d_str and d_str in [str(x) for x in t.get("discord_ids", [])]:
            t["discord_ids"] = [x for x in t.get("discord_ids", []) if str(x) != d_str]
            with open(_DELETED_TOMBSTONES_FILE, "w", encoding="utf-8") as f:
                json.dump(t, f, indent=2, ensure_ascii=False)
    except Exception:
        pass

def find_user_record(target: str) -> dict | None:
    """
    Univerzální vyhledávač uživatele v DB (Turso) i v lokálním users_backup.json:
    - Podporuje @mention (<@123...>, <@!123...>)
    - Discord ID (např. 18-19 číslic)
    - App ID (#1040, 1040)
    - DB ID (12 nebo id=12)
    - Přezdívku (nick)
    - E-mail
    """
    if not target:
        return None
    raw = str(target).strip()
    if not raw:
        return None

    if (raw.startswith("<@") or raw.startswith("<@!")) and raw.endswith(">"):
        raw = raw.lstrip("<@!").rstrip(">").strip()

    if raw.startswith("email-"):
        email_sub = raw.split("email-", 1)[1].strip()
        if email_sub.isdigit():
            db_inst = get_db()
            if db_inst:
                try:
                    res_em = db_inst.table("users").select("*").eq("id", int(email_sub)).execute().data
                    if res_em and not _is_tombstoned_user(res_em[0]): return res_em[0]
                except Exception: pass
            for u in _get_fallback_users():
                if not _is_tombstoned_user(u) and (u.get("id") == int(email_sub) or str(u.get("id")) == email_sub):
                    return u
        else:
            raw = email_sub

    is_num = raw.isdigit()
    is_app_id_format = raw.startswith("#") and raw[1:].isdigit()
    app_id_val = int(raw[1:]) if is_app_id_format else (int(raw) if is_num and len(raw) <= 5 else None)

    db = get_db()
    if db:
        try:
            if is_num and len(raw) >= 10:
                res = db.table("users").select("*").eq("discord_id", raw).execute().data
                if res and not _is_tombstoned_user(res[0]): return res[0]
            if app_id_val is not None:
                res = db.table("users").select("*").eq("app_id", app_id_val).execute().data
                if res and not _is_tombstoned_user(res[0]): return res[0]
            if is_num:
                res = db.table("users").select("*").eq("id", int(raw)).execute().data
                if res and not _is_tombstoned_user(res[0]): return res[0]
            if not is_app_id_format and not (is_num and len(raw) >= 10):
                if "@" in raw:
                    res = db.table("users").select("*").eq("email", raw.lower()).execute().data
                    if res and not _is_tombstoned_user(res[0]):
                        return res[0]
                res = db.table("users").select("*").or_(f"nick.ilike.{raw},email.ilike.{raw}").execute().data
                if res and not _is_tombstoned_user(res[0]):
                    c_nick = str(res[0].get("nick") or "").lower()
                    c_email = str(res[0].get("email") or "").lower()
                    if raw.lower() in [c_nick, c_email]:
                        return res[0]
        except Exception as e:
            pass

    # Fallback prohledání users_backup.json
    for u in _get_fallback_users():
        if _is_tombstoned_user(u):
            continue
        u_d_id = str(u.get("discord_id") or "").strip()
        u_app_id = u.get("app_id")
        u_id = u.get("id")
        u_nick = str(u.get("nick") or "").lower()
        u_email = str(u.get("email") or "").lower()

        if is_num and len(raw) >= 10 and u_d_id == raw:
            return u
        if app_id_val is not None and (u_app_id == app_id_val or str(u_app_id) == str(app_id_val)):
            return u
        if is_num and (u_id == int(raw) or str(u_id) == raw):
            return u
        if u_nick == raw.lower() or u_email == raw.lower():
            return u

    return None

def ensure_user_in_db(discord_id=None, email=None, nick=None, token=None):
    """
    Zaručuje vytvoření a validaci uživatele v databázi (Turso + users_backup.json):
    - Přidělí správné app_id (Discord < 2000 od 1001, Email >= 2000 od 2001)
    - Uloží do Turso a současně do trvalé users_backup.json
    - Ověří existenci záznamu
    Vrací: (success: bool, user_obj: dict | None, reason: str)
    """
    db = get_db()
    d_id_str = str(discord_id).strip() if discord_id else None
    email_str = str(email).strip().lower() if email else None
    nick_str = str(nick).strip() if nick else None

    if not nick_str or nick_str == "Uživatel" or nick_str.isdigit() or (d_id_str and nick_str == d_id_str):
        if d_id_str and d_id_str.isdigit():
            if hasattr(bot, 'is_ready') and bot.is_ready():
                try:
                    for g in bot.guilds:
                        m = g.get_member(int(d_id_str))
                        if m:
                            nick_str = getattr(m, 'display_name', '') or getattr(m, 'global_name', '') or m.name
                            break
                    if not nick_str:
                        u_obj = bot.get_user(int(d_id_str))
                        if u_obj:
                            nick_str = getattr(u_obj, 'display_name', '') or getattr(u_obj, 'global_name', '') or u_obj.name
                except Exception:
                    pass
        elif email_str:
            nick_str = email_str.split('@')[0]
    if not nick_str:
        nick_str = ("Uživatel" if not d_id_str else f"Uživatel {d_id_str[-4:]}")

    existing = None
    if d_id_str:
        existing = find_user_record(d_id_str)
    elif email_str:
        existing = find_user_record(email_str)

    if existing:
        updated = False
        cur_nick = str(existing.get("nick") or "").strip()
        if nick_str and nick_str != "Uživatel" and (not cur_nick or cur_nick.lower() in _GENERIC_NICKS or cur_nick.isdigit() or cur_nick == str(existing.get("discord_id"))):
            existing["nick"] = nick_str
            updated = True

        # Zkontrolovat zda existující uživatel má platné app_id (předejít zobrazení #None)
        cur_aid = existing.get("app_id")
        if cur_aid is None or str(cur_aid).strip() in ("", "None"):
            with _USER_ID_LOCK:
                all_fallback = _get_fallback_users()
                lo, hi = (1000, 2000) if d_id_str else (2000, 3000)
                highest = lo
                used_aids = set()
                if db:
                    try:
                        q_aid = db.table("users").select("app_id").gte("app_id", lo).lt("app_id", hi).execute().data or []
                        for row_a in q_aid:
                            try:
                                v_a = int(row_a.get("app_id"))
                                used_aids.add(v_a)
                                highest = max(highest, v_a)
                            except Exception:
                                pass
                    except Exception:
                        pass
                for fb in all_fallback:
                    try:
                        aid = int(fb.get("app_id"))
                        if lo <= aid < hi:
                            used_aids.add(aid)
                            highest = max(highest, aid)
                    except Exception:
                        pass
                cand_aid = highest + 1
                if cand_aid >= hi:
                    cand_aid = next((x for x in range(lo + 1, hi) if x not in used_aids), lo + 1)
                existing["app_id"] = cand_aid
                updated = True

        if token:
            existing["download_token"] = token
            updated = True
        if updated:
            if db:
                try:
                    up_dict = {}
                    if nick_str and existing.get("nick") == nick_str:
                        up_dict["nick"] = nick_str
                    if existing.get("app_id") is not None:
                        up_dict["app_id"] = existing.get("app_id")
                    if token:
                        up_dict["download_token"] = token
                    if up_dict:
                        if d_id_str:
                            db.table("users").update(up_dict).eq("discord_id", d_id_str).execute()
                        elif existing.get("id"):
                            db.table("users").update(up_dict).eq("id", existing["id"]).execute()
                except Exception:
                    pass
            _save_user_to_backup(existing)
        return True, existing, "exists"

    with _USER_ID_LOCK:
        all_fallback = _get_fallback_users()
        lo, hi = (1000, 2000) if d_id_str else (2000, 3000)
        highest = lo
        used_aids = set()
        if db:
            try:
                q_aid = db.table("users").select("app_id").gte("app_id", lo).lt("app_id", hi).execute().data or []
                for row_a in q_aid:
                    try:
                        v_a = int(row_a.get("app_id"))
                        used_aids.add(v_a)
                        highest = max(highest, v_a)
                    except Exception:
                        pass
            except Exception:
                pass
        for fb in all_fallback:
            try:
                aid = int(fb.get("app_id"))
                if lo <= aid < hi:
                    used_aids.add(aid)
                    highest = max(highest, aid)
            except Exception:
                pass
        new_app_id = highest + 1
        if new_app_id >= hi:
            new_app_id = next((x for x in range(lo + 1, hi) if x not in used_aids), lo + 1)

        max_db_id = max([int(u.get("id") or 0) for u in all_fallback] + [100])
        if db:
            try:
                id_res = db.table("users").select("id").order("id", desc=True).limit(1).execute().data
                if id_res and id_res[0].get("id") is not None:
                    max_db_id = max(max_db_id, int(id_res[0]["id"]))
            except Exception:
                pass
        new_user = {
            "id": max_db_id + 1,
            "app_id": new_app_id,
            "discord_id": d_id_str if d_id_str else "čeká na odpověd",
            "nick": nick_str,
            "role": "User",
            "hwid": "",
            "ip_address": "",
            "is_banned": False,
            "is_deleted": False,
            "deleted_at": "",
            "dashboard_access": False,
            "login_token": "",
            "download_token": token or "",
            "registered_at": get_prague_time().strftime("%d.%m.%Y %H:%M"),
            "last_active": None,
            "is_online": 0,
            "launch_count": 0,
            "total_time": 0,
            "admin_bypass": 0,
            "email": email_str,
            "web_session_token": None,
            "avatar_url": None,
            "web_login_at": None,
            "notify": None,
            "dashboard_level": "",
            "login_token_expires_at": "0"
        }

        if db:
            try:
                ins = db.table("users").insert(new_user).execute()
                if ins and ins.data:
                    new_user = ins.data[0]
            except Exception as e_ins:
                print(f"[ENSURE USER DB INSERT] {e_ins}", flush=True)

        _save_user_to_backup(new_user)

    verify = find_user_record(d_id_str or email_str)
    if verify:
        return True, verify, "created"
    return False, None, "Nepodařilo se ověřit zápis uživatele v databázi."

_VERSIONS_BACKUP_FILE = os.path.join(os.path.dirname(__file__), "versions_backup.json")

def _get_fallback_versions():
    try:
        if os.path.exists(_VERSIONS_BACKUP_FILE):
            with open(_VERSIONS_BACKUP_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        print(f"[FALLBACK] Chyba cteni versions_backup.json: {e}", flush=True)
    return [
        {
            "id": 1,
            "version_name": "OIS IDPK V1.6.2",
            "db_version": "V1.6.2",
            "file_url": "https://github.com/marek-1cz/IDPK-Palubni-Pocitac/releases/download/V1.6.2I/OIS-IDPK-V1.6.2.zip",
            "target_role": "BT",
            "is_active": 1,
            "eol_date": "",
            "show_in_launcher": 1,
            "can_download": 1,
            "can_launch": 1
        },
        {
            "id": 2,
            "version_name": "OIS IDPK V1.6.1",
            "db_version": "v1.6.1",
            "file_url": "https://github.com/marek-1cz/IDPK-Palubni-Pocitac/releases/download/v1.6.1/OIS_IDPK_V1.6.1.zip",
            "release_url": "",
            "notes": "",
            "target_role": "User",
            "is_active": 1,
            "eol_date": "",
            "show_in_launcher": 1,
            "can_download": 1,
            "can_launch": 1
        }
    ]

def normalize_version_item(v):
    def to_int_bool(val, default=1):
        if val is None: return default
        if str(val).lower() in ('0', 'false', 'no'): return 0
        if str(val).lower() in ('1', 'true', 'yes'): return 1
        return default

    raw_notes = v.get("notes") or ""
    current_build = v.get("current_build") or ""
    patch_url = v.get("patch_url") or v.get("release_url") or ""
    changelog = ""

    if raw_notes and isinstance(raw_notes, str):
        trimmed = raw_notes.strip()
        if trimmed.startswith("{") and trimmed.endswith("}"):
            try:
                ndata = json.loads(trimmed)
                if isinstance(ndata, dict):
                    if not current_build:
                        current_build = ndata.get("build") or ndata.get("current_build") or ""
                    if not patch_url:
                        patch_url = ndata.get("patch_url") or ndata.get("release_url") or ""
                    changelog = ndata.get("changelog") or ""
            except Exception:
                changelog = raw_notes
        else:
            if not current_build and (trimmed.startswith("V") or trimmed.startswith("v") or "." in trimmed):
                current_build = trimmed
            else:
                changelog = raw_notes

    if not current_build:
        current_build = v.get("db_version", "")

    return {
        "id": v.get("id"),
        "version_name": v.get("version_name", ""),
        "db_version": v.get("db_version", ""),
        "file_url": v.get("file_url", ""),
        "target_role": v.get("target_role", "User"),
        "is_active": to_int_bool(v.get("is_active"), 1),
        "eol_date": v.get("eol_date", ""),
        "show_in_launcher": to_int_bool(v.get("show_in_launcher"), 1),
        "can_download": to_int_bool(v.get("can_download"), 1),
        "can_launch": to_int_bool(v.get("can_launch"), 1),
        "current_build": current_build,
        "patch_url": patch_url,
        "release_url": patch_url,
        "changelog": changelog,
        "notes": raw_notes
    }

def sync_version_to_backup(action, row, vid=None):
    try:
        versions = []
        if os.path.exists(_VERSIONS_BACKUP_FILE):
            with open(_VERSIONS_BACKUP_FILE, "r", encoding="utf-8") as f:
                versions = json.load(f)
                if not isinstance(versions, list):
                    versions = []
        
        row_vdb = str(row.get("db_version") or "").strip().lower()
        row_vn = str(row.get("version_name") or "").strip().lower()

        if action in ("add", "edit") and not row_vdb and not row_vn:
            return

        if action == "edit" and vid is not None:
            updated = False
            for v in versions:
                if str(v.get("id")) == str(vid) or (row_vdb and str(v.get("db_version") or "").strip().lower() == row_vdb):
                    v.update(row)
                    updated = True
                    break
            if not updated:
                row_copy = dict(row)
                row_copy["id"] = int(vid) if str(vid).isdigit() else vid
                versions.append(row_copy)
        elif action == "add":
            matched_idx = None
            for idx, v in enumerate(versions):
                v_db = str(v.get("db_version") or "").strip().lower()
                v_nm = str(v.get("version_name") or "").strip().lower()
                if (row_vdb and v_db == row_vdb) or (row_vn and v_nm == row_vn):
                    matched_idx = idx
                    break
            if matched_idx is not None:
                versions[matched_idx].update(row)
            else:
                new_id = max([int(v.get("id", 0)) for v in versions if str(v.get("id", "")).isdigit()] or [0]) + 1
                row_copy = dict(row)
                row_copy["id"] = new_id
                versions.insert(0, row_copy)
        elif action == "delete" and vid is not None:
            versions = [v for v in versions if str(v.get("id")) != str(vid)]
            
        with open(_VERSIONS_BACKUP_FILE, "w", encoding="utf-8") as f:
            json.dump(versions, f, indent=2, ensure_ascii=False)
            
        try:
            from cloudflare_d1 import get_d1_client
            d1 = get_d1_client()
            if action in ("add", "edit"):
                target_vid = row.get("id") or vid
                if target_vid is not None and (row_vdb or row_vn):
                    d1.execute("""
                        INSERT INTO software_versions (id, version_name, db_version, file_url, release_url, notes, target_role, is_active, eol_date, show_in_launcher, can_download, can_launch)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            version_name = excluded.version_name, db_version = excluded.db_version,
                            file_url = excluded.file_url, release_url = excluded.release_url, notes = excluded.notes,
                            target_role = excluded.target_role, is_active = excluded.is_active,
                            eol_date = excluded.eol_date, show_in_launcher = excluded.show_in_launcher,
                            can_download = excluded.can_download, can_launch = excluded.can_launch;
                    """, [
                        int(target_vid) if str(target_vid).isdigit() else target_vid,
                        row.get("version_name"), row.get("db_version"), row.get("file_url"),
                        row.get("release_url"), row.get("notes"), row.get("target_role", "User"),
                        row.get("is_active", 1), row.get("eol_date", ""), row.get("show_in_launcher", 1),
                        row.get("can_download", 1), row.get("can_launch", 1)
                    ])
            elif action == "delete" and vid is not None:
                d1.execute("DELETE FROM software_versions WHERE id = ?;", [int(vid) if str(vid).isdigit() else vid])
        except Exception as e_d1_sb:
            print(f"[sync_version_to_backup D1 err] {e_d1_sb}", flush=True)

        try:
            from turso_db import invalidate_query_cache
            invalidate_query_cache("software_versions")
        except Exception:
            pass
    except Exception as e:
        print(f"[sync_version_to_backup ERROR] {e}", flush=True)

def _get_fallback_summary():
    try:
        if os.path.exists(_SUMMARY_BACKUP_FILE):
            with open(_SUMMARY_BACKUP_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        print(f"[FALLBACK] Chyba cteni summary_backup.json: {e}", flush=True)
    return None

def _get_client_ip() -> str:
    xff = (request.headers.get('X-Forwarded-For') or '').strip()
    if xff:
        parts = [p.strip() for p in xff.split(',') if p.strip()]
        if parts:
            return parts[-1]
    return request.remote_addr or 'Neznámá'

# ── In-memory rate limiter (jednoduchý, bez externí závislosti) ──
_rl_store: dict = defaultdict(list)

def _rate_limit_check(key: str, max_calls: int, window_seconds: int) -> bool:
    """Vrátí True pokud je povolen průchod, False pokud je limit překročen."""
    import time as _time
    now = _time.monotonic()
    window_start = now - window_seconds
    _rl_store[key] = [t for t in _rl_store[key] if t > window_start]
    if len(_rl_store[key]) >= max_calls:
        return False
    _rl_store[key].append(now)
    return True

SUPABASE_RESTRICTED = False
_LAST_SUPABASE_RESTRICTED_CHECK = 0

def is_supabase_restricted():
    global SUPABASE_RESTRICTED
    try:
        import turso_db
        if turso_db.is_turso_blocked():
            return True
    except Exception:
        pass
    return SUPABASE_RESTRICTED

def set_supabase_restricted(val=True):
    global SUPABASE_RESTRICTED, _LAST_SUPABASE_RESTRICTED_CHECK
    SUPABASE_RESTRICTED = val
    _LAST_SUPABASE_RESTRICTED_CHECK = time.time()
    try:
        import turso_db
        if turso_db.is_turso_blocked() != val:
            turso_db.set_turso_blocked(val)
    except Exception:
        pass

def check_supabase_error(e):
    global SUPABASE_RESTRICTED
    err = str(e).lower()
    if any(k in err for k in ["402", "exceed_egress_quota", "restricted due to", "reads are blocked", "sql read operations are forbidden", "operation was blocked"]):
        if not SUPABASE_RESTRICTED:
            SUPABASE_RESTRICTED = True
            print("[DATABASE RESTRICTION] Zjištěno překročení kvóty databáze. Automaticky přepnuto do offline/Gist/SQLite autonomního režimu.", flush=True)
            try:
                import turso_db
                turso_db.set_turso_blocked(True, reason=str(e))
            except Exception:
                pass
        return True
    return False

def get_db():
    global _db_client
    try:
        if _db_client is None:
            import turso_db
            _db_client = turso_db.get_turso_db()
        return _db_client
    except Exception as e:
        print(f"[TURSO DB] Chyba připojení k DB: {e}", flush=True)
    return None

_AUTH_CACHE = {}      # {discord_id: (timestamp, role, is_banned)}
_SESSION_CACHE = {}   # {web_session_token: (timestamp, user_dict)}
_SETTINGS_CACHE = {}  # {setting_key: (timestamp, value)}
_IP_GEO_CACHE = {}     # {ip: (timestamp, dict)}
_RECENT_WEB_VISITS = {} # {ip: last_timestamp}
_STATS_DEDUP_CACHE = {}   # {key: timestamp}
_STATS_DEDUP_LOCK = threading.Lock()

# ── GTFS normalizace linek (např. '734' -> '490734') ──────────────────────────
_LINE_MAPPING = {}
try:
    _mapping_file = os.path.join(os.path.dirname(__file__), "gtfs_line_mapping.json")
    if os.path.exists(_mapping_file):
        with open(_mapping_file, "r", encoding="utf-8") as _mf:
            _LINE_MAPPING = json.load(_mf)
        print(f"[GTFS] Načtena mapa linek: {len(_LINE_MAPPING)} tras.", flush=True)
except Exception as _e_map:
    print(f"[GTFS] Nelze načíst gtfs_line_mapping.json: {_e_map}", flush=True)

def normalize_line_number(raw_line: str) -> str:
    raw = str(raw_line or "").strip()
    if not raw:
        return ""
    if len(raw) == 6 and raw.isdigit():
        return raw
    # Ošetření interních GTFS route ID z linky 735 / Stříbro
    if raw in ('R6120', 'R5080', 'R5082'):
        return '490735'
    if raw in ('R5079', 'R5081'):
        return '490734'
    if raw in _LINE_MAPPING:
        return _LINE_MAPPING[raw]
    clean_num = raw.lstrip('0')
    if clean_num in _LINE_MAPPING:
        return _LINE_MAPPING[clean_num]
    return raw



def get_real_client_ip(req):
    """Získá skutečnou veřejnou IP adresu klienta z proxy hlaviček (Koyeb, Cloudflare apod.)."""
    headers_order = ('CF-Connecting-IP', 'True-Client-IP', 'X-Real-IP')
    for h in headers_order:
        val = req.headers.get(h)
        if val:
            ip_cand = val.split(',')[0].strip()
            if ip_cand:
                try:
                    obj = ipaddress.ip_address(ip_cand)
                    if not (obj.is_private or obj.is_loopback or obj.is_link_local):
                        return str(obj)
                except ValueError:
                    pass

    xff = req.headers.get('X-Forwarded-For')
    if xff:
        for part in xff.split(','):
            ip_cand = part.strip()
            if not ip_cand:
                continue
            if ':' in ip_cand and not ip_cand.startswith('[') and ip_cand.count(':') == 1:
                ip_cand = ip_cand.split(':')[0]
            try:
                obj = ipaddress.ip_address(ip_cand)
                if not (obj.is_private or obj.is_loopback or obj.is_link_local):
                    return str(obj)
            except ValueError:
                pass

    if req.remote_addr:
        return req.remote_addr.strip()
    return '127.0.0.1'

def resolve_ip_geo(ip, cf_hint=None):
    """Určí zemi, region, město a kód vlajky pro IP adresu s paměťovou mezipamětí."""
    now = time.time()
    if ip in _IP_GEO_CACHE:
        ts, cached = _IP_GEO_CACHE[ip]
        if now - ts < 86400 * 7:
            return cached

    country_code = (cf_hint or "").lower().strip()
    if country_code in ('neznámá', 'unknown', 'none', ''):
        country_code = 'cz'
    country_name = "Česká republika" if country_code == 'cz' else country_code.upper()
    region = ""
    city = ""

    try:
        ip_obj = ipaddress.ip_address(ip)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local:
            res = {
                "country_code": "cz",
                "country_name": "Lokální síť",
                "region": "Vývoj",
                "city": "Localhost",
                "flag": "https://flagcdn.com/24x18/cz.png"
            }
            _IP_GEO_CACHE[ip] = (now, res)
            return res
    except Exception:
        pass

    found = False
    try:
        url = f"http://ip-api.com/json/{ip}?fields=status,country,countryCode,regionName,city"
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
        with urllib.request.urlopen(req, timeout=2.5) as response:
            g = json.loads(response.read().decode())
            if g.get("status") == "success":
                country_code = (g.get("countryCode") or country_code).lower()
                country_name = g.get("country") or country_name
                region = g.get("regionName") or ""
                city = g.get("city") or ""
                found = True
    except Exception:
        pass

    if not found:
        try:
            url = f"https://freeipapi.com/api/json/{ip}"
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
            with urllib.request.urlopen(req, timeout=2.5) as response:
                g = json.loads(response.read().decode())
                if g.get("countryCode"):
                    country_code = (g.get("countryCode") or country_code).lower()
                    country_name = g.get("countryName") or country_name
                    region = g.get("regionName") or ""
                    city = g.get("cityName") or ""
                    found = True
        except Exception:
            pass

    flag = f"https://flagcdn.com/24x18/{country_code}.png" if country_code and country_code != 'xx' else "https://flagcdn.com/24x18/cz.png"

    res = {
        "country_code": country_code,
        "country_name": country_name,
        "region": region,
        "city": city,
        "flag": flag
    }
    _IP_GEO_CACHE[ip] = (now, res)
    return res

_RECENT_DISCORD_VISIT_LOGS = {}  # {ip: (timestamp, source)}

def format_visitor_source(referrer, full_url):
    ref = (referrer or "").strip()
    url = (full_url or "").strip()

    if ref:
        ref_low = ref.lower()
        if any(d in ref_low for d in ("discord.com", "discordapp.com", "android-app://com.discord")):
            return "💬 Discord (zpráva / server)"
        if "k-report.net" in ref_low:
            return f"🚆 Fórum K-Report (`{ref}`)"
        if "seznam-autobusu.cz" in ref_low:
            return f"🚌 Seznam-autobusu.cz (`{ref}`)"
        if any(fb in ref_low for fb in ("facebook.com", "fb.com", "fb.me", "m.facebook.com", "l.facebook.com")):
            return "📘 Facebook"
        if "instagram.com" in ref_low:
            return "📷 Instagram"
        if "reddit.com" in ref_low:
            return f"🤖 Reddit (`{ref}`)"
        if "google." in ref_low:
            return "🔍 Vyhledávač Google"
        if "seznam.cz" in ref_low:
            return "🔍 Vyhledávač Seznam.cz"
        if "bing.com" in ref_low:
            return "🔍 Vyhledávač Bing"
        if "datacorebot.koyeb.app" in ref_low:
            return "🔄 Interní navigace v rámci webu"
        return f"🔗 Odkaz z webu: `{ref}`"

    try:
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        for param in ('ref', 'source', 'utm_source', 'src', 'from', 's'):
            if param in qs and qs[param]:
                val = qs[param][0]
                return f"🎯 Odkaz s parametrem: `{param}={val}`"
    except Exception:
        pass

    return "➡️ Přímý přístup (zadaná URL / záložka / odkaz v privátním okně)"

def detect_device(ua_str):
    ua = (ua_str or "").lower()
    if not ua:
        return "Neznámé zařízení"
    device = "💻 Počítač"
    if any(m in ua for m in ("android", "iphone", "ipad", "mobile")):
        if "iphone" in ua:
            device = "📱 Apple iPhone"
        elif "ipad" in ua:
            device = "📱 Apple iPad"
        elif "android" in ua:
            device = "📱 Mobil (Android)"
        else:
            device = "📱 Mobil"
    elif "windows" in ua:
        device = "💻 Windows PC"
    elif "macintosh" in ua or "mac os" in ua:
        device = "💻 Mac"
    elif "linux" in ua:
        device = "💻 Linux"

    browser = ""
    if "chrome" in ua and "edg" not in ua and "opr" not in ua:
        browser = "Chrome"
    elif "firefox" in ua:
        browser = "Firefox"
    elif "safari" in ua and "chrome" not in ua:
        browser = "Safari"
    elif "edg" in ua:
        browser = "Edge"
    elif "opera" in ua or "opr" in ua:
        browser = "Opera"

    return f"{device} ({browser})" if browser else device

def log_web_visit_async(ip, cf_hint, path, referrer=None, full_url=None, user_agent=None):
    """Zaznamená návštěvu webu do lokální SQLite databáze a odešle přehled do Discord logu."""
    def _worker():
        try:
            if not ip:
                return
            now_ts = time.time()
            source = format_visitor_source(referrer, full_url)
            is_internal = "Interní navigace" in source

            # 1. Zápis do lokální databáze (s 15minutovým limitem na IP pro DB statistiky)
            last_db_ts = _RECENT_WEB_VISITS.get(ip, 0)
            if now_ts - last_db_ts >= 900:
                _RECENT_WEB_VISITS[ip] = now_ts
                geo = resolve_ip_geo(ip, cf_hint)
                now_str = get_prague_time().strftime("%d.%m.%Y %H:%M")
                clean_path = (path or "/").split("?")[0][:60]
                combined = f"{geo['country_code']}|{geo['country_name']}|{geo['region']}|{geo['city']}|{clean_path}"
                try:
                    from local_db import local_log_web_visit
                    local_log_web_visit(ip, combined, now_str)
                except Exception:
                    pass

            # 2. Odeslání do Discord logu:
            # - Ignorujeme běžné prokliky uvnitř webu (např. z / na /mapa)
            # - Limitujeme na 1 hlášení na IP za 10 minut (pokud nepřijde z jiného externího zdroje)
            if is_internal:
                return

            last_disc_ts, last_disc_source = _RECENT_DISCORD_VISIT_LOGS.get(ip, (0, ""))
            if (now_ts - last_disc_ts < 600) and (last_disc_source == source):
                return

            _RECENT_DISCORD_VISIT_LOGS[ip] = (now_ts, source)

            geo = resolve_ip_geo(ip, cf_hint)
            loc_parts = [p for p in (geo.get('city'), geo.get('region'), geo.get('country_name')) if p]
            loc_str = ", ".join(loc_parts) if loc_parts else "Neznámá"
            device_str = detect_device(user_agent)
            clean_path = (path or "/").split("?")[0]

            is_external = not source.startswith("➡️")
            color = 0x10b981 if is_external else 0x38bdf8

            desc = (
                f"🔗 **Odkud přišel (Zdroj):** {source}\n"
                f"📍 **Otevřená stránka:** `{clean_path}`\n"
                f"🌍 **Lokalita:** {loc_str}\n"
                f"💻 **Zařízení:** `{device_str}`\n"
                f"🌐 **IP adresa:** `{ip}`"
            )

            # Odesílání jednotlivých návštěvníků do Discord logu bylo na žádost vypnuto (šetří spam)
            pass
        except Exception as e:
            print(f"[VISIT LOG ERR] {e}", flush=True)

    Thread(target=_worker, daemon=True).start()

@app.before_request
def track_web_visitors():
    try:
        if request.method == 'GET':
            p = request.path
            # Ignorovat assety, API, interní routy
            if not p.startswith(('/static/', '/api/', '/dashboard', '/debug', '/favicon', '/robots', '/sitemap', '/google', '/.well-known')):
                ua = request.headers.get('User-Agent', '')
                ua_low = ua.lower()
                if not any(b in ua_low for b in ['bot', 'crawl', 'spider', 'slurp', 'mediapartners', 'lighthouse', 'headless']):
                    ip = get_real_client_ip(request)
                    cf = request.headers.get('CF-IPCountry')
                    ref = request.referrer or ""
                    full_url = request.url
                    log_web_visit_async(ip, cf, p, referrer=ref, full_url=full_url, user_agent=ua)
    except Exception:
        pass



def _invalidate_session_cache(token=None, user_id=None):
    """Vymaže relaci nebo všechny relace daného uživatele z paměťové cache."""
    if token:
        entry = _SESSION_CACHE.pop(token, None)
        if entry and len(entry) > 1 and entry[1] and user_id is None:
            user_id = entry[1].get("id")
    if user_id is not None:
        u_id_str = str(user_id)
        keys_to_remove = [k for k, v in list(_SESSION_CACHE.items()) if v and len(v) > 1 and v[1] and str(v[1].get("id")) == u_id_str]
        for k in keys_to_remove:
            _SESSION_CACHE.pop(k, None)


def get_cached_session_user(token):
    """Vrátí uživatele podle session tokenu s 2min cache (avatar/web) a podporou více zařízení."""
    if not token:
        return None
    now = time.time()
    if token in _SESSION_CACHE:
        ts, u = _SESSION_CACHE[token]
        if now - ts < 120 and u:  # 2 minuty
            return u
    db = get_db()
    u = None
    if db:
        try:
            from session_manager import find_user_by_session_token, touch_session_activity
            u = find_user_by_session_token(db, token)
            if u:
                touch_session_activity(db, u, token)
        except Exception:
            u = None
    if not u:
        try:
            from session_manager import user_has_session_token
            for bu in _get_fallback_users():
                if user_has_session_token(bu, token):
                    u = bu
                    break
        except Exception:
            pass
    if u:
        _SESSION_CACHE[token] = (now, u)
    else:
        _SESSION_CACHE.pop(token, None)
    return u

def get_cached_setting(key, default=None, ttl=60):
    """Načte nastavení s cache (default 60s TTL)."""
    now = time.time()
    if key in _SETTINGS_CACHE:
        ts, val = _SETTINGS_CACHE[key]
        if now - ts < ttl:
            return val
    db = get_db()
    val = default
    if db:
        try:
            r = db.table("settings").select("setting_value").eq("setting_key", key).execute().data
            if r:
                val = r[0].get("setting_value", default)
        except Exception:
            pass
    _SETTINGS_CACHE[key] = (now, val)
    return val

def check_egress_quota():
    """
    Zkontroluje aktuální využití Egress přes Supabase Management API.
    Pokud přesáhne EGRESS_WARN_PCT % limitu, aktivuje EGRESS_SAVE_MODE.
    Volá se automaticky v background threadu každou hodinu.
    """
    global EGRESS_SAVE_MODE, EGRESS_USED_GB, _last_egress_check
    import urllib.request as _ur
    import json as _json

    _last_egress_check = time.time()
    org_id = "spsicrfgwjgazstohmts"  # MRWEB-DataCore org ID z emailu

    try:
        # Supabase Management API – usage metrics
        # Podpora SUPABASE_ACCESS_TOKEN (Personal Access Token začínající sbp_)
        mgmt_token = os.environ.get("SUPABASE_ACCESS_TOKEN") or SUPABASE_SERVICE_KEY or SUPABASE_KEY or ""
        if not mgmt_token:
            return

        req = _ur.Request(
            f"https://api.supabase.com/v1/organizations/{org_id}/billing/usage",
            headers={"Authorization": f"Bearer {mgmt_token}", "Content-Type": "application/json"}
        )
        with _ur.urlopen(req, timeout=10) as resp:
            data = _json.loads(resp.read())

        # Hledáme egress a log_ingestion
        egress_bytes = 0
        logs_bytes = 0
        for item in (data.get("usages") or data.get("metrics") or []):
            name = (item.get("metric") or item.get("name") or "").lower()
            if "egress" in name or "bandwidth" in name:
                egress_bytes = item.get("usage") or item.get("value") or 0
            if "log_ingestion" in name or "logs" in name:
                logs_bytes = item.get("usage") or item.get("value") or 0

        if egress_bytes: EGRESS_USED_GB = egress_bytes / (1024 ** 3)
        LOGS_USED_GB = logs_bytes / (1024 ** 3) if logs_bytes else 0

    except Exception as e:
        print(f"[QUOTA] Nepodařilo se načíst usage: {e}", flush=True)
        LOGS_USED_GB = 0

    # Rozhodnutí o šetřícím režimu
    pct = (EGRESS_USED_GB / EGRESS_LIMIT_GB * 100) if EGRESS_LIMIT_GB > 0 else 0
    logs_pct = (LOGS_USED_GB / 1.0 * 100)  # Free tier logs limit is usually 1 GB
    
    old_mode = EGRESS_SAVE_MODE
    EGRESS_SAVE_MODE = pct >= EGRESS_WARN_PCT

    # Upozorneni pro Log Ingestion
    if logs_pct > 80:
        pings = ["👑| Project Owner", "-Executive Board-", "web-sa"] if logs_pct > 95 else []
        msg = f"⚠️ **POZOR!** Supabase Log Ingestion dosáhl **{LOGS_USED_GB:.2f} GB** z 1.0 GB ({logs_pct:.1f}%)."
        send_log("🚨 Log Quota Varování", msg, 0xef4444, pings=pings)

    if EGRESS_SAVE_MODE != old_mode:
        mode_str = "AKTIVOVÁN" if EGRESS_SAVE_MODE else "DEAKTIVOVÁN"
        print(f"[EGRESS] Šetřící režim {mode_str} – využití: {EGRESS_USED_GB:.2f} GB / {EGRESS_LIMIT_GB} GB ({pct:.1f}%)", flush=True)
        # Ulož stav do settings tabulky
        try:
            db = get_db()
            if db:
                db.table("settings").upsert({
                    "setting_key": "egress_save_mode",
                    "setting_value": "true" if EGRESS_SAVE_MODE else "false"
                }).execute()
        except Exception:
            pass
            
        try:
            if EGRESS_SAVE_MODE:
                pings = ["👑| Project Owner", "-Executive Board-", "web-sa"] if pct > 90 else []
                msg = f"⚠️ **UPOZORNĚNÍ:** Supabase Egress dosáhl **{EGRESS_USED_GB:.2f} GB** z {EGRESS_LIMIT_GB} GB ({pct:.1f}%).\nSystém automaticky **AKTIVOVAL** šetřící režim (delší intervaly aktualizací)!"
                send_log("🚨 Egress Limit Varování", msg, 0xef4444, pings=pings)
            else:
                msg = f"✅ Supabase Egress klesl pod limit na **{EGRESS_USED_GB:.2f} GB** ({pct:.1f}%).\nSystém **DEAKTIVOVAL** šetřící režim (plný výkon)."
                send_log("🟢 Egress V Normě", msg, 0x10b981)
        except Exception:
            pass

    print(f"[QUOTA] Check: Egress {EGRESS_USED_GB:.2f} GB ({pct:.1f}%) | Logs {LOGS_USED_GB:.2f} GB ({logs_pct:.1f}%) – šetřící režim: {EGRESS_SAVE_MODE}", flush=True)

def _egress_monitor_loop():
    """Background thread – kontroluje stav Egress a Turso DB každou hodinu."""
    time.sleep(30)  # počkej na start
    while True:
        try:
            # 1. Automatický test zda Turso DB obnovila povolené čtení (např. 1. den v měsíci)
            try:
                import turso_db
                turso_db.probe_turso_unblock()
            except Exception:
                pass
            check_egress_quota()
        except Exception as e:
            print(f"[EGRESS MONITOR] Chyba: {e}", flush=True)
        time.sleep(_EGRESS_CHECK_INTERVAL)

# Spusť monitor v background threadu
import threading as _threading
_egress_thread = _threading.Thread(target=_egress_monitor_loop, daemon=True, name="egress-monitor")
_egress_thread.start()

def normalize_role_string(role_str):
    if not role_str: return 'User'
    r_upper = str(role_str).upper()
    r_lower = str(role_str).lower()
    if any(k in r_upper for k in ['SA', 'SUPERADMIN', 'SERVER MANAGER', 'SM']): return 'SA'
    if any(k in r_upper for k in ['DEV', 'DEVELOPER', 'VÝVOJÁŘ', 'VYVOJAR']): return 'DEV'
    if any(k in r_upper for k in ['BT', 'PODPOROVATEL']) or any(k in r_lower for k in ['beta', 'tester', 'web-bt']): return 'BT'
    return 'User'

def resolve_member_discord_role(discord_id):
    """Kontrola reálných rolí člena na Discord serveru v reálném čase."""
    try:
        if not discord_id or not str(discord_id).isdigit():
            return None
        if not hasattr(bot, 'is_ready') or not bot.is_ready():
            return None
        d_id = int(discord_id)
        for guild in bot.guilds:
            member = guild.get_member(d_id)
            if member and getattr(member, 'roles', None):
                role_names = [r.name.lower() for r in member.roles]
                if any(any(k in r for k in ["web-sa", "superadmin", "server manager"]) or r == "sa" or r == "sm" for r in role_names):
                    return "SA"
                if any(any(k in r for k in ["web-dev", "developer", "vývojář", "vyvojar"]) or r == "dev" for r in role_names):
                    return "DEV"
                if any(any(k in r for k in ["beta", "bt", "web-bt", "podporovatel"]) for r in role_names):
                    return "BT"
    except Exception as e:
        print(f"[DISCORD ROLE CHECK ERROR] {e}", flush=True)
    return None

def _sync_user_role_to_storage(discord_id, new_role):
    def _worker():
        try:
            db = get_db()
            if db:
                if str(discord_id).startswith('email-'):
                    db.table("users").update({"role": new_role}).eq("id", str(discord_id).split('-')[1]).execute()
                else:
                    db.table("users").update({"role": new_role}).eq("discord_id", str(discord_id)).execute()
            if os.path.exists(_USERS_BACKUP_FILE):
                with open(_USERS_BACKUP_FILE, "r", encoding="utf-8") as f:
                    u_list = json.load(f)
                updated = False
                for u in u_list:
                    if str(u.get("discord_id")) == str(discord_id) or str(u.get("id")) == str(discord_id):
                        u["role"] = new_role
                        updated = True
                        break
                if updated:
                    with open(_USERS_BACKUP_FILE, "w", encoding="utf-8") as f:
                        json.dump(u_list, f, ensure_ascii=False, indent=2)
            print(f"[ROLE AUTO-SYNC] Synchronizována role '{new_role}' pro uživatele {discord_id}", flush=True)
        except Exception as e:
            print(f"[ROLE AUTO-SYNC ERROR] {e}", flush=True)
    _threading.Thread(target=_worker, daemon=True).start()

def get_cached_user_role(discord_id):
    now = time.time()
    if discord_id in _AUTH_CACHE:
        cache_time, role, is_banned = _AUTH_CACHE[discord_id]
        if now - cache_time < 300 and role in ('SA', 'DEV', 'BT'):
            return role, is_banned

    db = get_db()
    role, is_banned = 'User', False
    if db and discord_id:
        try:
            if str(discord_id).startswith('email-'):
                uid = str(discord_id).split('-', 1)[1].strip()
                if uid.isdigit():
                    resp = db.table('users').select('role, is_banned').eq('id', uid).execute()
                else:
                    resp = db.table('users').select('role, is_banned').eq('email', uid.lower()).execute()
            else:
                resp = db.table('users').select('role, is_banned').eq('discord_id', str(discord_id)).execute()
            if resp and resp.data:
                role = resp.data[0].get('role', 'User')
                is_banned = bool(resp.data[0].get('is_banned', False))
        except Exception as e:
            print('auth cache error:', e)
            
    # Bezpečný fallback na lokální users_backup.json pokud DB roli nenašla nebo selhala
    if normalize_role_string(role) == 'User' and discord_id:
        try:
            for bu in _get_fallback_users():
                if str(bu.get('discord_id')) == str(discord_id) or str(bu.get('id')) == str(discord_id):
                    role = bu.get('role', 'User')
                    is_banned = bool(bu.get('is_banned', False))
                    break
        except Exception:
            pass

    norm_role = normalize_role_string(role)
    _AUTH_CACHE[discord_id] = (now, norm_role, is_banned)
    return norm_role, is_banned

def get_system_statuses():
    try:
        raw = get_cached_setting("system_statuses", "{}", ttl=30)
        if raw:
            return json.loads(raw)
    except:
        pass
    return {}

def send_magic_link_email(to_email, token, intent='login', source='web'):
    if not SMTP_EMAIL or not SMTP_PASSWORD:
        print("[AUTH] SMTP není nastaveno!", flush=True)
        return False
    try:
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        from email.utils import formatdate, make_msgid
        import smtplib
        from urllib.parse import quote as _uquote

        to_email = str(to_email or "").strip()
        msg = MIMEMultipart("alternative")
        msg["From"] = f"OIS IDPK <{SMTP_EMAIL}>"
        msg["To"] = to_email
        msg["Reply-To"] = SMTP_EMAIL
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=SMTP_EMAIL.split("@")[-1] if "@" in SMTP_EMAIL else "datacorebot.koyeb.app")

        base_url = "https://datacorebot.koyeb.app"
        _sig = _make_email_magic_sig(to_email, token)
        _q_email = _uquote(to_email)
        src_param = f"&source={_uquote(str(source))}" if source else ""
        if str(source or '').lower() == 'launcher' or intent in ('app_login', 'app_signup'):
            login_url = f"{base_url}/launcher-prihlaseni?token={token}&email={_q_email}&sig={_sig}"
        else:
            login_url = f"{base_url}/overeni?token={token}&email={_q_email}&sig={_sig}{src_param}"
        from ois_email import build_magic_link_email
        subject, html, text = build_magic_link_email(login_url, token)
        msg["Subject"] = subject
        msg.attach(MIMEText(text, "plain", "utf-8"))
        msg.attach(MIMEText(html, "html", "utf-8"))

        raw_msg = msg.as_string()
        last_err = None
        for mode in ("ssl465", "starttls587"):
            try:
                if mode == "ssl465":
                    server = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=12)
                else:
                    server = smtplib.SMTP("smtp.gmail.com", 587, timeout=12)
                    server.ehlo()
                    server.starttls()
                    server.ehlo()
                server.login(SMTP_EMAIL, SMTP_PASSWORD)
                server.sendmail(SMTP_EMAIL, to_email, raw_msg)
                server.quit()
                _report_email("Ověřovací e-mail", to_email)
                return True
            except Exception as smtp_err:
                last_err = smtp_err
                print(f"[AUTH SMTP {mode} ERR] {to_email}: {smtp_err}", flush=True)
                if isinstance(smtp_err, smtplib.SMTPRecipientsRefused):
                    break  # adresu server odmítl, druhý způsob připojení nepomůže

        _report_email("Ověřovací e-mail", to_email, last_err)
        return False
    except Exception as e:
        print(f"[AUTH] Chyba odesílání e-mailu: {e}", flush=True)
        return False

class AppAuthView(discord.ui.View):
    def __init__(self, token="", discord_id="", is_dm=True):
        super().__init__(timeout=300) # 5 minutes timeout
        self.token = token
        self.discord_id = str(discord_id)
        self.is_dm = is_dm
        self.message = None

    async def on_timeout(self):
        try:
            if hasattr(self, 'message') and self.message:
                await self.message.edit(content="⏳ **Vypršel čas. Nedostatečná reakce.**", embed=None, view=None)
            _AUTH_TOKEN_STATUS[str(self.discord_id)] = "timeout"
            db = get_db()
            if db:
                db.table("users").update({"login_token": "timeout"}).eq("discord_id", self.discord_id).execute()
        except Exception as e:
            pass

    @discord.ui.button(label="Schválit přihlášení", style=discord.ButtonStyle.success, emoji="✅", custom_id="app_auth_approve")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        target_id = self.discord_id if self.discord_id else str(interaction.user.id)
        if str(interaction.user.id) != target_id:
            return await interaction.response.send_message("Toto ověření není pro tebe!", ephemeral=True)
        _AUTH_TOKEN_STATUS[str(target_id)] = "approved"
        try:
            user_nick = interaction.user.display_name or getattr(interaction.user, 'global_name', None) or interaction.user.name or f"Uživatel {target_id[-4:]}"
            ensure_user_in_db(discord_id=target_id, nick=user_nick)
            db = get_db()
            if db:
                update_dict = {"login_token": "approved"}
                if user_nick:
                    update_dict["nick"] = user_nick
                db.table("users").update(update_dict).eq("discord_id", target_id).execute()
            ex = find_user_record(target_id)
            if ex:
                ex["login_token"] = "approved"
                if user_nick:
                    ex["nick"] = user_nick
                _save_user_to_backup(ex)
        except Exception as e:
            print(f"[AppAuthView approve error] {e}", flush=True)
        await interaction.response.edit_message(content="✅ **Přihlášení úspěšně schváleno!**", embed=None, view=None)
        self.stop()

    @discord.ui.button(label="Zamítnout", style=discord.ButtonStyle.danger, emoji="❌", custom_id="app_auth_reject")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        target_id = self.discord_id if self.discord_id else str(interaction.user.id)
        if str(interaction.user.id) != target_id:
            return await interaction.response.send_message("Toto ověření není pro tebe!", ephemeral=True)
        _AUTH_TOKEN_STATUS[str(target_id)] = "rejected"
        try:
            db = get_db()
            if db:
                db.table("users").update({"login_token": "rejected"}).eq("discord_id", target_id).execute()
        except Exception:
            pass
        await interaction.response.edit_message(content="❌ **Přihlášení bylo zamítnuto.**", embed=None, view=None)
        self.stop()

class DashboardAuthView(discord.ui.View):
    def __init__(self, token="", discord_id=""):
        super().__init__(timeout=300)
        self.token = token
        self.discord_id = str(discord_id)

    async def on_timeout(self):
        target_id = self.discord_id
        if target_id:
            _AUTH_TOKEN_STATUS[str(target_id)] = "timeout"

    @discord.ui.button(label="Schválit přístup", style=discord.ButtonStyle.success, emoji="✅", custom_id="dash_auth_approve")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        target_id = self.discord_id if self.discord_id else str(interaction.user.id)
        if str(interaction.user.id) != target_id:
            return await interaction.response.send_message("Toto ověření není pro tebe!", ephemeral=True)
        _AUTH_TOKEN_STATUS[str(target_id)] = "approved"
        _DASHBOARD_AUTH_TIMEOUTS.pop(str(target_id), None)
        try:
            db = get_db()
            if db:
                user_nick = interaction.user.display_name or interaction.user.name
                update_dict = {"login_token": "approved"}
                if user_nick:
                    update_dict["nick"] = user_nick
                db.table("users").update(update_dict).eq("discord_id", target_id).execute()
        except Exception:
            pass
        await interaction.response.edit_message(content="✅ **Přístup na webový Dashboard byl schválen!**", embed=None, view=None)

    @discord.ui.button(label="Zamítnout", style=discord.ButtonStyle.danger, emoji="❌", custom_id="dash_auth_reject")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        target_id = self.discord_id if self.discord_id else str(interaction.user.id)
        if str(interaction.user.id) != target_id:
            return await interaction.response.send_message("Toto ověření není pro tebe!", ephemeral=True)
        import time as _t
        _DASHBOARD_AUTH_TIMEOUTS[str(target_id)] = _t.time() + 300
        _AUTH_TOKEN_STATUS[str(target_id)] = "rejected"
        try:
            db = get_db()
            if db:
                db.table("users").update({"login_token": "rejected"}).eq("discord_id", target_id).execute()
        except Exception:
            pass
        await interaction.response.edit_message(content="❌ **Přístup na Dashboard zamítnut.** Žádosti pro toto ID jsou na 5 minut zablokovány.", embed=None, view=None)


intents = discord.Intents.default()
intents.members = True
intents.message_content = True
bot = commands.Bot(
    command_prefix=commands.when_mentioned_or('!'),
    case_insensitive=True,
    intents=intents,
    help_command=None,
    max_messages=100
)
bot.invites_cache = {}

_github_url_cache = {}

def resolve_github_release_url(url, timeout=5, prefer_setup_exe=False):
    """
    Pokud je URL odkaz na GitHub Release download (https://github.com/.../releases/download/...),
    dotáže se GitHub API na asset a vrátí přímou Azure CDN URL s tokenem, čímž eliminuje
    504 Gateway Time-out a pomalé stahování přes webový edge GitHubu.
    Výsledek je cachován na 180 sekund.
    """
    if not url or 'github.com' not in str(url) or '/releases/download/' not in str(url):
        return url
    
    url_str = str(url).strip()
    cache_key = f"{url_str}|setup={1 if prefer_setup_exe else 0}"
    now = time.time()
    cached = _github_url_cache.get(cache_key)
    if cached and (now - cached['time'] < 180):
        return cached['resolved']
        
    match = re.search(r'github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)/([^/]+)', url_str)
    if not match:
        return url_str
        
    owner, repo, tag, raw_filename = match.groups()
    import urllib.parse
    filename = urllib.parse.unquote(raw_filename)
    api_url = f'https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}'
    try:
        req = urllib.request.Request(api_url, headers={
            'User-Agent': 'IDPK-Launcher-Updater/1.0',
            'Accept': 'application/vnd.github.v3+json'
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            assets = data.get('assets', [])
            chosen_asset = None
            if prefer_setup_exe and filename.lower().endswith('.exe') and 'setup' not in filename.lower():
                for asset in assets:
                    a_name = str(asset.get('name') or '')
                    if 'setup' in a_name.lower() and a_name.lower().endswith('.exe'):
                        chosen_asset = asset
                        break
            if not chosen_asset:
                for asset in assets:
                    a_name = asset.get('name')
                    if a_name in (filename, raw_filename):
                        chosen_asset = asset
                        break
            if chosen_asset:
                asset_api_url = chosen_asset.get('url')
                if asset_api_url:
                    class NoRedirect(urllib.request.HTTPRedirectHandler):
                        def redirect_request(self, req, fp, code, msg, headers, newurl):
                            return None
                    opener = urllib.request.build_opener(NoRedirect)
                    areq = urllib.request.Request(asset_api_url, headers={
                        'User-Agent': 'IDPK-Launcher-Updater/1.0',
                        'Accept': 'application/octet-stream'
                    })
                    try:
                        opener.open(areq)
                    except urllib.error.HTTPError as he:
                        if he.code in (301, 302, 307, 308):
                            loc = he.headers.get('Location')
                            if loc:
                                _github_url_cache[cache_key] = {'resolved': loc, 'time': now}
                                return loc
    except Exception as e:
        print(f"[resolve_github_release_url] Error resolving {url_str}: {e}", flush=True)
        
    return url_str

def stream_proxy_file(file_url_raw, version_name, discord_id, nick):
    urls = [u.strip() for u in file_url_raw.split(',') if u.strip()]
    file_url = random.choice(urls) if urls else file_url_raw
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), urllib.request.HTTPRedirectHandler())
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}
    try:
        if "drive.google.com" in file_url and "/d/" in file_url:
            match = re.search(r'/d/([a-zA-Z0-9_-]+)', file_url)
            if match:
                file_id = match.group(1)
                url = f"https://drive.google.com/uc?export=download&id={file_id}"
                req = urllib.request.Request(url, headers=headers)
                resp = opener.open(req, timeout=15)
                if 'text/html' in resp.headers.get('Content-Type', '').lower():
                    text = resp.read().decode('utf-8', errors='ignore')
                    token = None
                    for cookie in cj:
                        if cookie.name.startswith("download_warning"):
                            token = cookie.value
                            break
                    if not token:
                        match1 = re.search(r'confirm=([a-zA-Z0-9_-]+)', text)
                        match2 = re.search(r'name="confirm" value="([^"]+)"', text)
                        if match1: token = match1.group(1)
                        elif match2: token = match2.group(1)
                    if token:
                        url = f"{url}&confirm={token}"
                        req = urllib.request.Request(url, headers=headers)
                        resp = opener.open(req, timeout=15)
                    else:
                        send_log("❌ Selhání stahování", f"Úložiště zablokovalo stahování pro hráče `{nick}`.", 0xef4444)
                        return "Chyba: Soubor na Google Drive je buď soukromý, nebo chráněný."
            else:
                req = urllib.request.Request(file_url, headers=headers)
                resp = opener.open(req, timeout=15)
        else:
            if "dropbox.com" in file_url:
                file_url = file_url.replace("dl=0", "dl=1")
                if "dl=1" not in file_url: file_url += "?dl=1" if "?" not in file_url else "&dl=1"
            elif "github.com" in file_url and "/releases/download/" in file_url:
                file_url = resolve_github_release_url(file_url)
            req = urllib.request.Request(file_url, headers=headers)
            resp = opener.open(req, timeout=15)
        if 'text/html' in resp.headers.get('Content-Type', '').lower():
            send_log("❌ Selhání stahování", f"Úložiště zablokovalo stahování pro hráče `{nick}`.", 0xef4444)
            return "Chyba na straně úložiště."
        def generate():
            try:
                while True:
                    chunk = resp.read(1024 * 128)
                    if not chunk: break
                    yield chunk
            except Exception as stream_err:
                send_log("⚠️ Spojení přerušeno", f"Uživateli `{nick}` se přerušilo stahování.\nDůvod: {stream_err}", 0xf59e0b)
            finally:
                resp.close()
        ext = ".zip" if not version_name.endswith(".exe") else ""
        resp_headers = {
            'Content-Disposition': f'attachment; filename="OIS_IDPK_{version_name.replace(" ", "_")}{ext}"',
            'Content-Type': resp.headers.get('Content-Type', 'application/octet-stream')
        }
        if resp.headers.get('Content-Length'):
            resp_headers['Content-Length'] = resp.headers.get('Content-Length')
        send_log("✅ Úspěšné stahování", f"Uživatel `{nick}` právě stahuje: **{version_name}**.", 0x10b981)
        return Response(stream_with_context(generate()), headers=resp_headers)
    except Exception as e:
        send_log("❌ Selhání stahování", f"Kritická chyba Proxy pro hráče `{nick}`:\n`{e}`", 0xef4444)
        return "Došlo k interní chybě při stahování."

def get_setup_messages(db):
    resp = db.table("settings").select("setting_value").eq("setting_key", "setup_messages").execute()
    if not resp.data: return []
    try: return json.loads(resp.data[0]['setting_value'])
    except: return []

def save_setup_message(db, channel_id, message_id):
    msgs = get_setup_messages(db)
    msgs.append({"channel_id": str(channel_id), "message_id": str(message_id)})
    msgs = msgs[-15:]
    check = db.table("settings").select("*").eq("setting_key", "setup_messages").execute().data
    if not check:
        db.table("settings").insert({"setting_key": "setup_messages", "setting_value": json.dumps(msgs)}).execute()
    else:
        db.table("settings").update({"setting_value": json.dumps(msgs)}).eq("setting_key", "setup_messages").execute()

def build_setup_embed(db):
    settings_resp = db.table("settings").select("setting_value").eq("setting_key", "downloads_enabled").execute().data or [{}]
    dl_enabled = str(settings_resp[0].get('setting_value', '')).lower() != 'false'
    embed = discord.Embed(title="📥 Projekt OIS IDPK - Instalace", description="Vítejte v oficiálním instalačním průvodci.\n\nKliknutím na tlačítko níže zahájíte ověření účtu a stahování.", color=0x38bdf8)
    if not dl_enabled:
        embed.color = 0xef4444
        embed.add_field(name="⛔ STAHOVÁNÍ JE NYNÍ VYPNUTO", value="Administrátor dočasně zakázal stahování.", inline=False)
        return embed
    versions = db.table("software_versions").select("*").eq("is_active", True).order("id", desc=True).execute().data or []
    now = get_prague_time().replace(tzinfo=None)
    def format_version(v):
        eol_str = v.get('eol_date', '').strip()
        if eol_str:
            try:
                eol_dt = datetime.strptime(eol_str, "%d.%m.%Y")
                days_left = (eol_dt - now).days
                if days_left <= 14:
                    return f"~~• {v['version_name']}~~ ❌"
                else:
                    return f"• {v['version_name']} ⚠️ *(Končí podpora: {eol_str})*"
            except:
                pass
        return f"• {v['version_name']}"
    user_v = [format_version(v) for v in versions if v['target_role'] == 'User']
    bt_v = [format_version(v) for v in versions if v['target_role'] == 'BT']
    if user_v: embed.add_field(name="🌍 Dostupné pro všechny (User)", value="\n".join(user_v), inline=False)
    if bt_v: embed.add_field(name="🛠️ Dostupné pro Beta Testery (BT)", value="\n".join(bt_v), inline=False)
    if not user_v and not bt_v: embed.add_field(name="Zatím nejsou dostupné žádné veřejné verze.", value="-", inline=False)
    embed.set_footer(text="Pokud máte BAN, systém vás ke stahování nepustí.")
    return embed

async def update_setup_messages_async():
    if not bot.is_ready(): return
    db = get_db()
    if not db: return
    msgs = get_setup_messages(db)
    if not msgs: return
    embed = build_setup_embed(db)
    valid_msgs = []
    for m in msgs:
        try:
            channel = bot.get_channel(int(m['channel_id'])) or await bot.fetch_channel(int(m['channel_id']))
            if channel:
                msg = await channel.fetch_message(int(m['message_id']))
                await msg.edit(embed=embed)
                valid_msgs.append(m)
        except Exception:
            pass
    db.table("settings").update({"setting_value": json.dumps(valid_msgs)}).eq("setting_key", "setup_messages").execute()

def trigger_setup_messages_update():
    if bot.loop and bot.loop.is_running() and bot.is_ready():
        asyncio.run_coroutine_threadsafe(update_setup_messages_async(), bot.loop)

_D1_SUPPORTERS_READY = False

def ensure_d1_supporters_table(d1=None):
    global _D1_SUPPORTERS_READY
    if _D1_SUPPORTERS_READY:
        return True
    try:
        if d1 is None:
            from cloudflare_d1 import get_d1_client
            d1 = get_d1_client()
        d1.execute("""
            CREATE TABLE IF NOT EXISTS supporters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                discord_nick TEXT DEFAULT '',
                amount TEXT NOT NULL,
                norm_val REAL DEFAULT 0,
                message TEXT DEFAULT '',
                tier INTEGER DEFAULT 1,
                status TEXT DEFAULT 'pending',
                sys_note TEXT DEFAULT '',
                created_at TEXT DEFAULT ''
            );
        """)
        _D1_SUPPORTERS_READY = True
        return True
    except Exception as e:
        print(f"[D1 supporters init err] {e}", flush=True)
        return False

def _invalidate_supporters_cache():
    _SUPPORTERS_CACHE["ts"] = 0
    _SUPPORTERS_CACHE["data"] = []

def _compute_supporter_norm_tier(amount_str):
    amt_str = str(amount_str or '0')
    match = re.search(r'([\d\.,]+)', amt_str)
    val = 0.0
    if match:
        try: val = float(match.group(1).replace(',', '.'))
        except: pass
    norm_val = val
    if 'usd' in amt_str.lower() or '$' in amt_str.lower(): norm_val *= 23.5
    elif 'eur' in amt_str.lower() or '€' in amt_str.lower(): norm_val *= 25
    if norm_val >= 350: tier = 3
    elif norm_val >= 210: tier = 2
    else: tier = 1
    return norm_val, tier

def process_supporters(data_list):
    for s in data_list:
        norm_val, tier = _compute_supporter_norm_tier(s.get('amount', '0'))
        s['norm_val'] = norm_val
        s['tier'] = tier
    data_list.sort(key=lambda x: (float(x.get('norm_val', 0)), str(x.get('id', ''))), reverse=True)
    return data_list

def calculate_roles_for_supporter(amount_str):
    _, tier = _compute_supporter_norm_tier(amount_str)
    if tier == 3: tier_role = "⭐| MEGA PODPOROVATEL"
    elif tier == 2: tier_role = "⭐| VELKÝ PODPOROVATEL"
    else: tier_role = "⭐| PODPOROVATEL"
    return ["🎖️| Beta tester", tier_role], f"BT,{tier_role}"

def user_exists_sync(identifier):
    try:
        if not bot.is_ready(): return False
        for guild in bot.guilds:
            if identifier.isdigit():
                member = guild.get_member(int(identifier))
                if member: return True
            member = discord.utils.find(lambda m: m.name.lower() == identifier.lower() or (m.global_name and m.global_name.lower() == identifier.lower()), guild.members)
            if member: return True
    except:
        pass
    return False

async def send_user_dm(discord_identifier, title, description, color=0x38bdf8, fields=None, view=None, is_admin_direct=False, image_url=None):
    if not discord_identifier:
        return False
    if not bot.is_ready():
        print(f"[SEND DM] Bot není připraven k odeslání DM uživateli {discord_identifier}", flush=True)
        return False
    d_str = str(discord_identifier).strip()
    try:
        user = None
        if d_str.isdigit():
            user = bot.get_user(int(d_str))
            if not user:
                try:
                    user = await bot.fetch_user(int(d_str))
                except Exception as e_fu:
                    print(f"[DM FETCH USER ERR {d_str}] {e_fu}", flush=True)
        if not user:
            for guild in bot.guilds:
                m = guild.get_member(int(d_str)) if d_str.isdigit() else None
                if not m:
                    m = discord.utils.find(
                        lambda x: x.name.lower() == d_str.lower()
                        or (x.global_name and x.global_name.lower() == d_str.lower())
                        or (getattr(x, 'nick', None) and x.nick and x.nick.lower() == d_str.lower()),
                        guild.members
                    )
                if m:
                    user = m
                    break
        if user:
            embed = discord.Embed(title=title, description=description, color=color)
            if fields:
                for f_name, f_val in fields:
                    if f_name and f_val:
                        embed.add_field(name=str(f_name), value=str(f_val)[:1024], inline=False)
            discord_file = None
            if image_url:
                try:
                    img_str = str(image_url).strip()
                    if img_str.startswith("data:image/"):
                        import base64
                        import io
                        header, b64_data = img_str.split(",", 1)
                        ext = "png"
                        if "jpeg" in header or "jpg" in header: ext = "jpg"
                        elif "webp" in header: ext = "webp"
                        elif "gif" in header: ext = "gif"
                        img_bytes = base64.b64decode(b64_data)
                        fname = f"notification_image.{ext}"
                        discord_file = discord.File(io.BytesIO(img_bytes), filename=fname)
                        embed.set_image(url=f"attachment://{fname}")
                    elif img_str.startswith("http://") or img_str.startswith("https://"):
                        try:
                            import urllib.request
                            import io
                            req = urllib.request.Request(img_str, headers={'User-Agent': 'Mozilla/5.0'})
                            with urllib.request.urlopen(req, timeout=5) as resp:
                                img_bytes = resp.read()
                            ext = "png"
                            if ".jpg" in img_str.lower() or ".jpeg" in img_str.lower(): ext = "jpg"
                            elif ".webp" in img_str.lower(): ext = "webp"
                            elif ".gif" in img_str.lower(): ext = "gif"
                            fname = f"notification_image.{ext}"
                            discord_file = discord.File(io.BytesIO(img_bytes), filename=fname)
                            embed.set_image(url=f"attachment://{fname}")
                        except Exception:
                            embed.set_image(url=img_str)
                except Exception as e_img:
                    print(f"[DM IMAGE ERR] {e_img}", flush=True)

            embed.set_footer(text="Projekt OIS IDPK • Centrální podpora")

            if view is None and is_admin_direct:
                try:
                    view = discord.ui.View()
                    view.add_item(discord.ui.Button(label="ℹ️ Proč mi přišla zpráva?", url="https://datacorebot.koyeb.app/proc-notifikace?typ=admin", style=discord.ButtonStyle.link))
                    view.add_item(discord.ui.Button(label="💬 Podpora a odpověď", url="https://datacorebot.koyeb.app/podpora", style=discord.ButtonStyle.link))
                except Exception:
                    view = None

            send_kwargs = {"embed": embed}
            if discord_file:
                send_kwargs["file"] = discord_file
            if view:
                send_kwargs["view"] = view
            try:
                await user.send(**send_kwargs)
                return True
            except Exception:
                if view:
                    send_kwargs.pop("view", None)
                    try:
                        await user.send(**send_kwargs)
                        return True
                    except Exception:
                        pass
                if discord_file:
                    send_kwargs.pop("file", None)
                    try:
                        await user.send(**send_kwargs)
                        return True
                    except Exception:
                        pass
            return False
    except Exception as e_dm:
        print(f"[SEND DM ERROR for {discord_identifier}] {e_dm}", flush=True)
    return False

async def assign_supporter_role(identifier, role_names_list):
    success = False
    if not bot.is_ready() or not identifier:
        print(f"[SUPPORTER ROLE] Bot not ready or missing identifier: {identifier}", flush=True)
        return False
    id_str = str(identifier).strip()
    norm_role = lambda s: re.sub(r'\s+', '', str(s or '')).lower()
    try:
        for guild in bot.guilds:
            member = guild.get_member(int(id_str)) if id_str.isdigit() else None
            if not member:
                member = discord.utils.find(
                    lambda m: m.name.lower() == id_str.lower()
                    or (m.global_name and m.global_name.lower() == id_str.lower())
                    or (getattr(m, 'nick', None) and m.nick and m.nick.lower() == id_str.lower()),
                    guild.members
                )
            if member:
                assigned_any = False
                for r_name in role_names_list:
                    role = discord.utils.get(guild.roles, name=r_name)
                    if not role:
                        target_norm = norm_role(r_name)
                        role = discord.utils.find(lambda r: norm_role(r.name) == target_norm, guild.roles)
                    if role:
                        if role not in member.roles:
                            await member.add_roles(role, reason="Podporovatel OIS IDPK (BMAC)")
                        assigned_any = True
                    else:
                        print(f"[SUPPORTER ROLE WARN] Role '{r_name}' nebyla na serveru {guild.name} nalezena!", flush=True)
                if assigned_any:
                    success = True
                    try:
                        roles_str = "\n".join([f"**{r}**" for r in role_names_list])
                        await member.send(embed=discord.Embed(title="🎉 Děkujeme za obrovskou podporu!", description=f"Byly ti přiděleny exkluzivní role:\n\n{roles_str}", color=0x38bdf8))
                    except:
                        pass
                break
        if not success:
            print(f"[SUPPORTER ROLE WARN] Nepodařilo se přidělit role uživateli '{id_str}'.", flush=True)
    except Exception as e_sr:
        print(f"[SUPPORTER ROLE ERR] {id_str}: {e_sr}", flush=True)
    return success

async def announce_new_supporter(discord_nick, amount_str, message, role_names_list):
    if not bot.is_ready(): return
    for guild in bot.guilds:
        channel = discord.utils.get(guild.text_channels, name="⭐・podporovatelé")
        if not channel:
            channel = discord.utils.find(lambda c: "podporovatel" in c.name.lower(), guild.text_channels)
        if channel:
            roles_str = ", ".join([f"**{r}**" for r in role_names_list])
            embed = discord.Embed(title="🎉 MÁME NOVÉHO PODPOROVATELE!", description=f"Uživatel **{discord_nick}** právě podpořil náš projekt a získal exkluzivní role {roles_str}!", color=0xf59e0b)
            embed.add_field(name="💰 Výše podpory", value=f"**{amount_str}**", inline=False)
            if message and str(message).strip(): embed.add_field(name="📝 Vzkaz", value=f"*{message}*", inline=False)
            embed.set_footer(text="Obrovsky děkujeme za Vaši podporu! ❤️ Projekt OIS IDPK")
            try: await channel.send(embed=embed)
            except Exception as e_ann: print(f"[SUPPORTER ANNOUNCE ERR] {e_ann}", flush=True)
            break

async def async_send_log(title, description, color=0x38bdf8, channel_name="🖥️・datacore-logs", pings=None, image_url=None):
    if not bot.is_ready(): return
    for guild in bot.guilds:
        channel = discord.utils.get(guild.channels, name=channel_name)
        if channel:
            content_str = ""
            if pings:
                roles_to_ping = []
                for r in guild.roles:
                    if r.name in pings:
                        roles_to_ping.append(r.mention)
                if roles_to_ping:
                    content_str = " ".join(roles_to_ping) + " ⚠️ **Kritické upozornění!**"
            
            embed = discord.Embed(title=title, description=description, color=color, timestamp=get_prague_time())
            discord_file = None
            if image_url:
                try:
                    img_str = str(image_url).strip()
                    if img_str.startswith("data:image/"):
                        import base64
                        import io
                        header, b64_data = img_str.split(",", 1)
                        ext = "png"
                        if "jpeg" in header or "jpg" in header: ext = "jpg"
                        elif "webp" in header: ext = "webp"
                        elif "gif" in header: ext = "gif"
                        img_bytes = base64.b64decode(b64_data)
                        fname = f"log_screenshot.{ext}"
                        discord_file = discord.File(io.BytesIO(img_bytes), filename=fname)
                        embed.set_image(url=f"attachment://{fname}")
                    elif img_str.startswith("http://") or img_str.startswith("https://"):
                        embed.set_image(url=img_str)
                except Exception as e_img:
                    print(f"[LOG IMAGE ERR] {e_img}", flush=True)

            send_kwargs = {"embed": embed}
            if content_str:
                send_kwargs["content"] = content_str
            if discord_file:
                send_kwargs["file"] = discord_file
            try:
                await channel.send(**send_kwargs)
            except Exception:
                if discord_file:
                    send_kwargs.pop("file", None)
                    try: await channel.send(**send_kwargs)
                    except: pass
            break

def send_log(title, description, color=0x38bdf8, channel_name="🖥️・datacore-logs", pings=None, image_url=None):
    try:
        b_loop = get_bot_loop()
        if bot.is_ready() and b_loop and b_loop.is_running():
            asyncio.run_coroutine_threadsafe(async_send_log(title, description, color, channel_name, pings, image_url=image_url), b_loop)
    except Exception:
        pass


ADMIN_D1_ALERT_DISCORD_ID = "719896287301992449"


def _send_admin_quota_email(subject: str, body_text: str):
    """Odešle nouzový e-mail administrátorovi při kritickém přiblížení limitu D1."""
    if not SMTP_EMAIL or not SMTP_PASSWORD:
        return False
    try:
        to_email = (os.environ.get("ADMIN_EMAIL") or "").strip()
        if not to_email:
            try:
                rec = find_user_record(ADMIN_D1_ALERT_DISCORD_ID)
                if rec and rec.get("email"):
                    to_email = str(rec.get("email")).strip()
            except Exception:
                pass
        if not to_email:
            to_email = SMTP_EMAIL

        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        from email.utils import formatdate, make_msgid
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"OIS IDPK <{SMTP_EMAIL}>"
        msg["To"] = to_email
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=SMTP_EMAIL.split("@")[-1] if "@" in SMTP_EMAIL else "datacorebot.koyeb.app")
        msg.attach(MIMEText(body_text, "plain", "utf-8"))
        raw_msg = msg.as_string()

        last_err = None
        for mode in ("ssl465", "starttls587"):
            try:
                if mode == "ssl465":
                    server = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=12)
                else:
                    server = smtplib.SMTP("smtp.gmail.com", 587, timeout=12)
                    server.ehlo()
                    server.starttls()
                    server.ehlo()
                server.login(SMTP_EMAIL, SMTP_PASSWORD)
                server.sendmail(SMTP_EMAIL, to_email, raw_msg)
                server.quit()
                _report_email("Upozornění na limit databáze", to_email)
                return True
            except Exception as e_smtp:
                last_err = e_smtp
        _report_email("Upozornění na limit databáze", to_email, last_err)
        return False
    except Exception as e_mail:
        print(f"[D1 ALERT EMAIL ERR] {e_mail}", flush=True)
        return False


def _send_status_limited_notice(stats: dict = None):
    """Odešle do Discord kanálu 🛜・status oznámení o dočasném omezeném režimu."""
    async def _post():
        if not bot.is_ready():
            return
        ch = discord.utils.get(bot.get_all_channels(), name="🛜・status")
        if not ch:
            ch = discord.utils.get(bot.get_all_channels(), name="status")
        if not ch:
            for g in bot.guilds:
                for tc in g.text_channels:
                    if "status" in tc.name.lower():
                        ch = tc
                        break
                if ch:
                    break
        if not ch:
            return
        desc = (
            "Databáze Cloudflare D1 se přiblížila k dennímu limitu a systém dočasně přešel do "
            "**úsporného nouzového režimu**, aby nedošlo k výpadku přihlášení ani mapy.\n\n"
            "**Co funguje normálně:**\n"
            "• Přihlašování, účty, Launcher a ověřování\n"
            "• Základní živá mapa vozidel\n\n"
            "**Dočasně pozastaveno do půlnoci UTC (00:00 UTC):**\n"
            "• Statistiky linek a zastávek, logy stahování, doplňková historie vozoven/spojů a návštěvy\n\n"
            "Jakmile se denní kvóta o půlnoci UTC obnoví, vše se automaticky vrátí do plného provozu."
        )
        embed = discord.Embed(
            title="⚠️ Systém dočasně v omezeném režimu",
            description=desc,
            color=0xdc2626,
            timestamp=get_prague_time(),
        )
        embed.set_footer(text="Ochrana kvóty databáze • Automatické hlášení")
        await ch.send(embed=embed)

    try:
        b_loop = get_bot_loop()
        if bot.is_ready() and b_loop and b_loop.is_running():
            asyncio.run_coroutine_threadsafe(_post(), b_loop)
    except Exception as e_st:
        print(f"[D1 STATUS NOTICE ERR] {e_st}", flush=True)


def send_d1_quota_alert(tier: int, title: str, description: str, stats: dict = None):
    """Vícekanálový alert při blížícím se vyčerpání Cloudflare D1 kvóty (Tier 1 = log + DM, Tier 2 = log + status + DM + email)."""
    color = 0xf59e0b if tier == 1 else 0xdc2626
    print(f"[D1 QUOTA ALERT tier={tier}] {title} | {description}", flush=True)

    def _dispatch_discord():
        waited = 0.0
        while not (bot.is_ready() and get_bot_loop()) and waited < 35.0:
            time.sleep(1.0)
            waited += 1.0
        send_log(f"📊 Databáze D1: {title}", description, color=color, channel_name="🖥️・datacore-logs")
        try:
            b_loop = get_bot_loop()
            if bot.is_ready() and b_loop and b_loop.is_running():
                if tier >= 2:
                    _send_status_limited_notice(stats=stats)
                    dm_title = "🚨 LIMIT D1 — ÚSPORNÝ NOUZOVÝ REŽIM"
                    dm_desc = (
                        f"⚠️ **OKAMŽITÁ POZORNOST:** Cloudflare D1 kvóta dosáhla ochranného limitu a zapnul se **úsporný nouzový režim**!\n\n"
                        f"{description}\n\n"
                        f"Systém automaticky zastavil nekritické zápisy (`bus_trips`, `depot_history`, statistiky, logy) a nechal běžet jen **základní účty a mapu**. "
                        f"Byl také informován kanál `#🛜・status` a odeslán záložní e-mail."
                    )
                else:
                    dm_title = "⚠️ LIMIT D1 (60 %+) — ZPOMALENÍ PROVOZU"
                    dm_desc = (
                        f"ℹ️ **Živý monitor D1 aktivoval úsporné zpomalení (Tier 1):**\n\n"
                        f"{description}\n\n"
                        f"Systém automaticky prodloužil intervaly zápisů (`parked_buses_state` na 20 min, fronta na 120 s) a odkládá analytiku / `bus_trips` mimo D1."
                    )
                fut = asyncio.run_coroutine_threadsafe(
                    send_user_dm(
                        ADMIN_D1_ALERT_DISCORD_ID,
                        dm_title,
                        dm_desc,
                        color=color,
                        is_admin_direct=True,
                    ),
                    b_loop,
                )
                ok_dm = fut.result(timeout=15)
                print(f"[D1 ALERT DM RESULT tier={tier}] ok={ok_dm}", flush=True)
            else:
                print(f"[D1 ALERT DM SKIPPED tier={tier}] bot_ready={bot.is_ready()}", flush=True)
        except Exception as e_dm:
            print(f"[D1 ALERT DM ERR] {e_dm}", flush=True)

    threading.Thread(target=_dispatch_discord, daemon=True, name="D1DiscordAlertWaiter").start()

    if tier >= 2:
        email_body = (
            f"POZOR — DataCoreBot přepnul databázi Cloudflare D1 do ÚSPORNÉHO NOUZOVÉHO REŽIMU.\n\n"
            f"{description}\n\n"
            f"Co zůstalo zapnuté: pouze základní účty/přihlašování a základní mapa.\n"
            f"Dočasně vypnuto do 00:00 UTC: statistiky, logy stahování, historie vozoven/spojů a doplňkové zápisy.\n"
            f"Status byl oznámen i na Discordu v kanálu 🛜・status."
        )
        _send_admin_quota_email("[KRITICKÉ] DataCoreBot D1 — zapnut úsporný režim", email_body)


@app.route('/api/d1/status', methods=['GET'])
def api_d1_status():
    try:
        from cloudflare_d1 import get_d1_budget_summary
        return jsonify({"ok": True, **get_d1_budget_summary()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/api/d1/tier-message', methods=['GET'])
def api_d1_tier_message():
    """Vrátí čitelnou zprávu o stavu D1 pro frontend banner."""
    try:
        from cloudflare_d1 import get_d1_tier_message
        return jsonify({"ok": True, **get_d1_tier_message()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


async def async_send_discord_update_announcement(version_name, current_build, changelog="", target_role="User", patch_url="", update_type="patch", file_url=""):
    if not bot.is_ready():
        print("[ANNOUNCEMENT ERR] Discord bot neni online!", flush=True)
        return False
    target_channel = None
    for guild in bot.guilds:
        for ch in guild.text_channels:
            ch_name_clean = ch.name.lower().replace(" ", "").replace("-", "").replace("_", "")
            if "aktulizace" in ch_name_clean or "aktualizace" in ch_name_clean:
                target_channel = ch
                break
        if target_channel:
            break

    if not target_channel:
        print("[ANNOUNCEMENT ERR] Kanal 👷‍♂️・aktulizace nebyl na Discordu nalezen!", flush=True)
        return False

    is_supporter = str(target_role).upper() in ("BT", "DEV", "SA")
    is_new_version = (update_type == "version")

    if is_new_version:
        embed_color = 0xf59e0b if is_supporter else 0x10b981
        title_text = f"🚀 Nová verze OIS IDPK – {version_name}"
        desc_text = f"Právě byla vydána **nová verze** aplikace: **`{version_name}`**"
        if current_build and current_build != version_name:
            desc_text += f" (Build: **`{current_build}`**)"
        how_to_title = "📥 Jak nainstalovat"
        how_to_text = "Spusťte **IDPK Launcher**, zvolte novou verzi ze seznamu a klikněte na **Stáhnout**."
    else:
        embed_color = 0xf59e0b if is_supporter else 0x38bdf8
        title_text = f"🔧 Opravný patch {version_name} – Build {current_build}"
        desc_text = (
            f"Pro verzi **{version_name}** byl vydán opravný patch / build: **`{current_build}`**\n"
            f"*Jedná se o opravu a aktualizaci stávající verze, nikoliv o novou hlavní verzi.*"
        )
        how_to_title = "⚡ Jak aktualizovat"
        how_to_text = "Spusťte **IDPK Launcher**, vyberte tuto verzi a klikněte na **Aktualizovat** (rychlá aktualizace bez stahování celé hry)."

    embed = discord.Embed(
        title=title_text,
        description=desc_text,
        color=embed_color,
        timestamp=get_prague_time()
    )

    if changelog and changelog.strip():
        embed.add_field(name="📋 Přehled změn a oprav:", value=changelog.strip()[:1024], inline=False)

    role_desc = "🌍 Všichni uživatelé" if not is_supporter else f"⭐ **{target_role}** (Předplatitelé / Beta Testeři)"
    embed.add_field(name="🎯 Určeno pro", value=role_desc, inline=True)
    embed.add_field(name="🏷️ Typ vydání", value="🆕 Nová verze" if is_new_version else "🔧 Build / Patch (oprava)", inline=True)
    embed.add_field(name=how_to_title, value=how_to_text, inline=False)

    embed.set_footer(text="IDPK Palubní Počítač • Automatický aktualizační systém")

    try:
        await target_channel.send(embed=embed)
        print(f"[ANNOUNCEMENT SUCCESS] Zprava ({update_type}) o {version_name} / {current_build} odeslana do #{target_channel.name}", flush=True)
        return True
    except Exception as e_send:
        print(f"[ANNOUNCEMENT SEND ERR] {e_send}", flush=True)
        return False

def send_discord_update_announcement(version_name, current_build, changelog="", target_role="User", patch_url="", update_type="patch", file_url=""):
    try:
        b_loop = get_bot_loop()
        if bot.is_ready() and b_loop and b_loop.is_running():
            asyncio.run_coroutine_threadsafe(
                async_send_discord_update_announcement(version_name, current_build, changelog, target_role, patch_url, update_type=update_type, file_url=file_url),
                b_loop
            )
            return True
    except Exception as e:
        print(f"[send_discord_update_announcement err] {e}", flush=True)
    return False


def get_current_admin_name():
    """Vrátí spolehlivě nick/jméno přihlášeného administrátora pro audit logy a notifikace."""
    try:
        from flask import session, request
        # 1. Nejprve zkus session hodnoty
        for k in ('discord_nick', 'nick', 'username', 'admin_user'):
            val = session.get(k)
            if val and str(val).strip() and str(val).strip().lower() not in ('none', 'unknown', 'neznámý', 'map_admin'):
                return str(val).strip()

        # 2. Zkus najít podle discord_id v databázi
        did = session.get('discord_id')
        if did:
            try:
                db = get_db()
                if db:
                    u_res = db.table("users").select("nick, email").eq("discord_id", str(did)).execute().data
                    if u_res:
                        found_name = u_res[0].get("nick") or u_res[0].get("username") or u_res[0].get("email")
                        if found_name:
                            session['discord_nick'] = str(found_name).strip()
                            return str(found_name).strip()
            except Exception:
                pass
            if str(did) in ("714856037042585641", "1219661445763661854"):
                return "marekk_czz"
            return str(did)

        # 3. Zkus web_session_token z cookie
        try:
            cookie_token = request.cookies.get('web_session_token') if request else None
            if cookie_token:
                db = get_db()
                if db:
                    from session_manager import find_user_by_session_token
                    u = find_user_by_session_token(db, cookie_token)
                    if u:
                        found_name = u.get("nick") or u.get("username") or u.get("email")
                        if found_name:
                            return str(found_name).strip()
        except Exception:
            pass

        # 4. Pokud je přihlášen v session (offline mód / mapa)
        if session.get('logged_in'):
            return "marekk_czz"
    except Exception:
        pass
    return "marekk_czz"


def _cors_jsonify(data):
    return jsonify(data)

def _get_avatar_html(req):
    cookie_token = req.cookies.get('web_session_token')
    if cookie_token:
        try:
            u = get_cached_session_user(cookie_token)
            if u:

                raw_av = str(u.get('avatar_url') or '').strip()
                avatar_src = raw_av if raw_av.startswith(('https://', 'http://', '/', 'data:image/')) else ''
                img_tag = f'<img src="{_html.escape(avatar_src, quote=True)}" style="width:100%; height:100%; object-fit:cover;">' if avatar_src else '<i class="fas fa-user-circle" style="color:#94a3b8; font-size:44px;"></i>'
                display_name = _html.escape(str(u.get('nick') or u.get('email') or 'Uživatel'), quote=True)
                raw_did = str(u.get('discord_id') or '').strip()
                discord_id_text = f"<br>Discord ID: {_html.escape(raw_did, quote=True)}" if raw_did and raw_did != "čeká na odpověd" else ""
                
                role_str = u.get('role') or ''
                if 'SA' in role_str:
                    role_text = "SUPER ADMIN"
                    role_bg = "#ef4444"
                elif 'DEV' in role_str:
                    role_text = "DEVELOPER"
                    role_bg = "#10b981"
                elif 'BT' in role_str:
                    role_text = "BETA TESTER"
                    role_bg = "#1e3a8a"
                else:
                    role_text = "User"
                    role_bg = "transparent"

                return f"""
                <div class="user-avatar-wrap" style="position:relative; margin-left:15px; cursor:pointer; display:flex; align-items:center; gap:10px; background:rgba(255,255,255,0.05); padding:5px 15px 5px 5px; border-radius:30px; border:1px solid #334155; transition:0.3s;" onclick="toggleUserDropdown(this, event);" onmouseover="this.style.borderColor='#38bdf8'; this.style.boxShadow='0 0 10px rgba(56,189,248,0.5)';" onmouseout="this.style.borderColor='#334155'; this.style.boxShadow='none';">
                  <div class="user-avatar-circle" style="width:40px; height:40px; border-radius:50%; background:rgba(255,255,255,0.1); border:2px solid #38bdf8; display:flex; align-items:center; justify-content:center; overflow:hidden; box-shadow: 0 0 10px rgba(56,189,248,0.5); flex-shrink:0;">
                    {img_tag}
                  </div>
                  <div class="user-role-switcher" data-name="{display_name}" data-role="{role_text}" data-bg="{role_bg}" style="display:flex; align-items:center;">
                    <span class="switcher-text" data-showing="name" style="color:white; font-weight:bold; font-size:14px; max-width:120px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; background:transparent; padding:2px 6px; border-radius:6px; transition:0.5s;">{display_name}</span>
                  </div>
                  <script>
                  if(!window.roleSwitcherStarted) {{
                      window.roleSwitcherStarted = true;
                      setInterval(() => {{
                          document.querySelectorAll('.user-role-switcher').forEach(el => {{
                              let span = el.querySelector('.switcher-text');
                              let isName = span.getAttribute('data-showing') !== 'role';
                              if(isName) {{
                                  span.innerText = el.getAttribute('data-role');
                                  span.style.background = el.getAttribute('data-bg');
                                  span.setAttribute('data-showing', 'role');
                              }} else {{
                                  span.innerText = el.getAttribute('data-name');
                                  span.style.background = 'transparent';
                                  span.setAttribute('data-showing', 'name');
                              }}
                          }});
                      }}, 10000);
                  }}
                  window.toggleUserDropdown = function(wrap, e) {{
                    if (e) e.stopPropagation();
                    let d = wrap.querySelector('.user-dropdown-menu');
                    if (!d) return;
                    let isVis = d.style.display === 'block';
                    document.querySelectorAll('.user-dropdown-menu').forEach(function(m) {{ m.style.display = 'none'; }});
                    if (!isVis) {{
                      d.style.display = 'block';
                      let rect = d.getBoundingClientRect();
                      if (rect.left < 8) {{
                        d.style.left = '0';
                        d.style.right = 'auto';
                      }} else if (rect.right > window.innerWidth - 8) {{
                        d.style.right = '0';
                        d.style.left = 'auto';
                      }}
                    }}
                  }};
                  if (!window._userDropdownInit) {{
                    window._userDropdownInit = true;
                    document.addEventListener('click', function(e) {{
                      if (!e.target.closest('.user-avatar-wrap')) {{
                        document.querySelectorAll('.user-dropdown-menu').forEach(function(m) {{ m.style.display = 'none'; }});
                      }}
                    }});
                  }}
                  </script>
                  
                  <div class="user-dropdown-menu" onclick="event.stopPropagation();" style="display:none; position:absolute; top:calc(100% + 10px); right:0; background:rgba(15,23,42,0.95); backdrop-filter:blur(10px); border:1px solid #334155; border-radius:10px; width:220px; box-shadow: 0 5px 20px rgba(0,0,0,0.8); z-index:9000; padding:15px; text-align:left; box-sizing:border-box;">
                    <div style="color:white; font-size:14px; font-weight:bold; margin-bottom:5px;">{display_name}</div>
                    <div style="color:#94a3b8; font-size:11px; margin-bottom:15px; word-break:break-all;">{u.get('email') or 'Neznámý e-mail'}{discord_id_text}</div>
                    <a href="/ucet" style="display:block; width:100%; box-sizing:border-box; background:#38bdf8; color:black; text-align:center; padding:8px; border-radius:6px; text-decoration:none; font-weight:bold; margin: 0 0 8px 0; white-space:nowrap;"><i class="fas fa-cog"></i> Můj Účet</a>
                    <button onclick="fetch('/api/auth/logout', {{method:'POST'}}).then(()=>location.reload())" style="display:block; width:100%; box-sizing:border-box; background:rgba(239,68,68,0.2); color:#ef4444; border:1px solid #ef4444; padding:8px; border-radius:6px; cursor:pointer; font-weight:bold; transition:0.2s; margin:0; white-space:nowrap;" onmouseover="this.style.background='#ef4444'; this.style.color='white';" onmouseout="this.style.background='rgba(239,68,68,0.2)'; this.style.color='#ef4444';"><i class="fas fa-sign-out-alt"></i> Odhlásit se</button>
                  </div>
                </div>
                """
        except: pass
    return """
    <a href="/login" class="user-avatar-wrap" style="margin-left:15px; text-decoration:none; display:flex; align-items:center; gap:10px; background:rgba(255,255,255,0.05); padding:5px 15px 5px 5px; border-radius:30px; border:1px solid #334155; transition:0.3s;" onmouseover="this.style.borderColor='#38bdf8'; this.style.boxShadow='0 0 10px rgba(56,189,248,0.5)';" onmouseout="this.style.borderColor='#334155'; this.style.boxShadow='none';">
      <div class="user-avatar-circle" style="width:40px; height:40px; border-radius:50%; background:rgba(255,255,255,0.1); border:1px solid #94a3b8; display:flex; align-items:center; justify-content:center; overflow:hidden; transition:0.3s; flex-shrink:0;">
        <i class="fas fa-user-circle" style="color:#94a3b8; font-size:44px;"></i>
      </div>
      <span style="color:#94a3b8; font-weight:bold; font-size:14px;">Přihlásit se</span>
    </a>
    """

def render_public(template_string, **kwargs):
    avatar = _get_avatar_html(request)
    html = PUBLIC_LAYOUT.replace('{% block content %}{% endblock %}', template_string).replace('__AVATAR__', avatar)
    if 'statuses' not in kwargs:
        kwargs['statuses'] = get_system_statuses()
    return render_template_string(BASE_HTML.replace('{% block layout %}{% endblock %}', html), **kwargs)

_PENDING_COMMUNITY_CACHE = [0.0, 0]

def invalidate_pending_community_cache():
    _PENDING_COMMUNITY_CACHE[0] = 0.0

def render_dashboard(template_string, **kwargs):
    html = DASHBOARD_LAYOUT.replace('{% block content %}{% endblock %}', template_string)
    if 'status_section' not in kwargs:
        kwargs['status_section'] = HTML_STATUS_SECTION
    if 'statuses' not in kwargs:
        kwargs['statuses'] = get_system_statuses()
    if 'pending_community_count' not in kwargs:
        now_t = time.time()
        if now_t - _PENDING_COMMUNITY_CACHE[0] < 30:
            kwargs['pending_community_count'] = _PENDING_COMMUNITY_CACHE[1]
        else:
            try:
                from cloudflare_d1 import get_d1_client
                d1 = get_d1_client()
                p_res = d1.execute("SELECT COUNT(*) as cnt FROM community_routes WHERE status = 'pending' AND COALESCE(is_deleted_by_author, 0) = 0")
                cnt = int(p_res[0].get('cnt', 0)) if p_res else 0
                _PENDING_COMMUNITY_CACHE[0] = now_t
                _PENDING_COMMUNITY_CACHE[1] = cnt
                kwargs['pending_community_count'] = cnt
            except Exception:
                kwargs['pending_community_count'] = _PENDING_COMMUNITY_CACHE[1]
    return render_template_string(BASE_HTML.replace('{% block layout %}{% endblock %}', html.replace('{{ deploy_time }}', DEPLOY_TIME)), **kwargs)

# ─── Dashboard oprávnění ────────────────────────────────────────────────────
# Úrovně: superadmin > admin > viewer
# Nastavuje se sloupcem dashboard_level v tabulce users.
# Pokud sloupec neexistuje, fallback = 'admin' pro starý dashboard_access=True.

DASH_LEVEL_ORDER = {'superadmin': 3, 'admin': 2, 'viewer': 1}
_DASH_ADMIN_CACHE = {}

def invalidate_dash_admin_cache(discord_id=None):
    if discord_id:
        _DASH_ADMIN_CACHE.pop(str(discord_id).strip(), None)
    else:
        _DASH_ADMIN_CACHE.clear()

def _get_cached_dash_user(discord_id: str, ttl: int = 30):
    did_str = str(discord_id or '').strip()
    if not did_str:
        return None
    now_t = time.time()
    cached = _DASH_ADMIN_CACHE.get(did_str)
    if cached and (now_t - cached[0]) < ttl:
        return cached[1]
    try:
        db = get_db()
        if not db:
            return None
        cols = 'dashboard_access, dashboard_level, is_banned, is_deleted, nick, email, role'
        if did_str.startswith('email-'):
            uid = did_str.split('-', 1)[1].strip()
            if uid.isdigit():
                user = db.table('users').select(cols).eq('id', uid).execute().data
            else:
                user = db.table('users').select(cols).eq('email', uid.lower()).execute().data
        else:
            user = db.table('users').select(cols).eq('discord_id', did_str).execute().data
        u = user[0] if user else None
        _DASH_ADMIN_CACHE[did_str] = (now_t, u)
        return u
    except Exception:
        return None

def _get_dash_level(discord_id: str) -> str:
    """Vrátí dashboard_level uživatele nebo '' pokud nemá přístup."""
    from flask import session
    if session.get('offline_mode'):
        return session.get('dashboard_level', 'superadmin')
    u = _get_cached_dash_user(discord_id)
    if not u:
        return ''
    if u.get('is_banned') or u.get('is_deleted'):
        return ''
    if not u.get('dashboard_access'):
        return ''
    return str(u.get('dashboard_level') or 'admin').lower()

def require_dash_level(min_level: str = 'viewer'):
    """Dekorátor – vyžaduje minimální dashboard_level. Přesměruje nebo vrátí 403."""
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if not session.get('logged_in'):
                return redirect(url_for('dashboard_main'))
            discord_id = session.get('discord_id')
            level = _get_dash_level(str(discord_id or ''))
            if not level:
                session.clear()
                flash('Váš přístup byl zrušen.', 'error')
                return redirect(url_for('dashboard_main'))
            if DASH_LEVEL_ORDER.get(level, 0) < DASH_LEVEL_ORDER.get(min_level, 1):
                flash(f'Tato akce vyžaduje oprávnění "{min_level}". Vaše úroveň: "{level}".', 'error')
                return redirect(url_for('dashboard_main'))
            return f(*args, **kwargs)
        return decorated
    return decorator
# ─────────────────────────────────────────────────────────────────────────────

@app.before_request
def check_session_validity():
    if request.headers.get('User-Agent', '').startswith('UptimeRobot'):
        return "OK", 200
    path = request.path
    def is_maintenance_exempt():
        if path == '/blocked': return True
        if path == '/login_blocked': return True
        if path.startswith('/dashboard'): return True
        if path.startswith('/api/keepalive'): return True
        if path.startswith('/static'): return True
        if path.startswith('/api/check_auth'): return True
        if path.startswith('/api/auth/status'): return True
        if path.startswith('/api/admin/check'): return True
        return False

    try:
        maintenance = str(get_cached_setting('web_maintenance', 'False', ttl=60)).lower() == 'true'
        if maintenance and not is_maintenance_exempt():
            # Allow SM/SA/DEV admin bypass if logged in
            role = ""
            discord_id = session.get('discord_id')
            if session.get('logged_in') and discord_id:
                role, _ = get_cached_user_role(discord_id)
            if not any(r in role for r in ['SM', 'SA', 'DEV']):
                return redirect('/blocked')

        web_login_enabled = str(get_cached_setting('web_login_enabled', 'True', ttl=60)).lower() != 'false'
        LOGIN_PATHS = ['/register', '/login', '/api/auth/discord/request', '/api/auth/email/request', '/api/auth/discord/start', '/api/auth/email/start', '/api/auth/email/verify', '/api/auth/email/magic', '/api/auth/finalize', '/api/launcher/email_verify']
        if not web_login_enabled and path in LOGIN_PATHS:
            if request.is_json or path.startswith('/api/'):
                return jsonify({'status': 'error', 'message': 'Přihlašování je z bezpečnostních důvodů dočasně nedostupné.'}), 503
            else:
                return redirect('/login_blocked')
    except:
        pass

    if path.startswith('/dashboard/') and path not in ['/dashboard/wait_auth', '/dashboard/login_finalize', '/dashboard/offline_login']:
        if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    if path.startswith('/dashboard') and path not in ['/dashboard/wait_auth', '/dashboard/login_finalize', '/dashboard/offline_login'] and session.get('logged_in'):
        if session.get('offline_mode'):
            pass # Skip Supabase checks for offline admins
        else:
            discord_id = session.get('discord_id')
            if discord_id:
                try:
                    did_str = str(discord_id).strip()
                    _, is_banned = get_cached_user_role(did_str)
                    user = _get_cached_dash_user(did_str)
                    if user:
                        if not user.get("dashboard_access") or is_banned or user.get("is_banned") or user.get("is_deleted"):
                            session.clear()
                            flash('Váš přístup byl zablokován.', 'error')
                            return redirect(url_for('dashboard_main'))
                        if not session.get('discord_nick'):
                            session['discord_nick'] = user.get('nick') or user.get('email') or did_str
                            session['nick'] = user.get('nick')
                            session['dashboard_level'] = user.get('dashboard_level') or 'admin'
                except:
                    pass

async def update_member_roles(member, role_string):
    if not member: return
    try:
        role_map = {"SA": "web-sa", "DEV": "web-dev", "BT": "web-bt"}
        roles_to_assign = [r.strip() for r in (role_string or "").split(',') if r.strip()]
        
        target_discord_roles = [role_map.get(r, r) for r in roles_to_assign]
        
        # Add roles they should have
        for r_name in target_discord_roles:
            role = discord.utils.find(lambda r: r.name.lower() == r_name.lower(), member.guild.roles)
            if role and role not in member.roles:
                await member.add_roles(role)
                
        # Remove managed roles they shouldn't have anymore
        for internal_name, discord_name in role_map.items():
            if discord_name not in target_discord_roles:
                role = discord.utils.find(lambda r: r.name.lower() == discord_name.lower(), member.guild.roles)
                if role and role in member.roles:
                    await member.remove_roles(role)
                    
    except Exception as e:
        print(f"Chyba při updatu rolí: {e}", flush=True)

def sync_roles_from_flask(discord_id, role_string):
    try: _mark_role_edit(discord_id)
    except Exception: pass
    async def sync():
        if not bot.is_ready(): return
        try:
            for guild in bot.guilds:
                member = guild.get_member(int(discord_id)) or await guild.fetch_member(int(discord_id))
                if member: await update_member_roles(member, role_string)
        except:
            pass
    if bot.loop and bot.loop.is_running(): asyncio.run_coroutine_threadsafe(sync(), bot.loop)

def check_version_access(db, app_version_from_pc, user):
    try:
        if not app_version_from_pc:
            return {"allowed": False, "msg": "Verze aplikace nebyla poskytnuta."}
            
        u_role = normalize_role_string(user.get('role', 'User'))
        ROLE_HIERARCHY = {'User': 1, 'BT': 2, 'DEV': 3, 'SA': 4}
        u_level = ROLE_HIERARCHY.get(u_role, 1)

        # Vývojáři a Super Admini mají vždy přístup ke všem verzím
        if u_role in ('SA', 'DEV'):
            return {"allowed": True}

        v_data = None
        if db:
            try:
                v_resp = db.table("software_versions").select("*").eq("db_version", app_version_from_pc).execute()
                if not v_resp.data:
                    v_resp = db.table("software_versions").select("*").eq("version_name", app_version_from_pc).execute()
                if v_resp.data:
                    v_data = v_resp.data[0]
            except Exception as e:
                print(f"[check_version_access DB error] {e}", flush=True)

        if not v_data:
            for fv in _get_fallback_versions():
                if fv.get('db_version') == app_version_from_pc or fv.get('version_name') == app_version_from_pc or str(fv.get('db_version', '')).replace('V', '') == str(app_version_from_pc).replace('V', ''):
                    v_data = fv
                    break

        if not v_data:
            # Pokud verze v DB není, ale uživatel je BT a jde o Beta/novou verzi, povolíme
            if u_role == 'BT':
                return {"allowed": True}
            return {"allowed": False, "msg": "Tato verze neexistuje v databázi. Spusťte hru přes oficiální Launcher."}
            
        if not v_data.get("is_active"):
            return {"allowed": False, "msg": "Tato verze je vyřazena z provozu a již ji nelze používat."}
            
        if not v_data.get("can_launch"):
            return {"allowed": False, "msg": "Spouštění této verze je administrátorem zakázáno."}
            
        v_role = normalize_role_string(v_data.get('target_role', 'User'))
        v_level = ROLE_HIERARCHY.get(v_role, 1)
            
        if u_level < v_level:
            return {"allowed": False, "msg": f"Nemáte dostatečná oprávnění k této verzi (Vyžaduje: {v_data.get('target_role', 'BT')})."}
            
        return {"allowed": True}
    except Exception as e:
        print(f"Version check error: {e}")
        return {"allowed": True}

class DynamicDownloadView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Zahájit instalaci softwaru", style=discord.ButtonStyle.primary, emoji="📥", custom_id="persistent_install_main_btn")
    async def dl_btn(self, interaction, button):
        try:
            await interaction.response.defer(ephemeral=True)
        except:
            pass
        db = get_db()
        settings_resp = db.table("settings").select("setting_value").eq("setting_key", "downloads_enabled").execute().data or [{}]
        if str(settings_resp[0].get('setting_value', '')).lower() == 'false':
            return await interaction.followup.send("**⛔ Stahování je momentálně globálně zakázáno.** Zkuste to prosím později.", ephemeral=True)
        chk = db.table("users").select("is_banned").eq("discord_id", str(interaction.user.id)).execute()
        if chk.data and chk.data[0].get('is_banned'):
            return await interaction.followup.send("**⛔ Přístup zamítnut:** Váš účet má BAN.", ephemeral=True)

        class DynamicRulesView(discord.ui.View):
            def __init__(self):
                super().__init__(timeout=300)

            @discord.ui.button(label="Souhlasím s pravidly", style=discord.ButtonStyle.success, emoji="✅")
            async def agree(self, i2, b2):
                try:
                    await i2.response.defer(ephemeral=True)
                except:
                    pass
                try:
                    db = get_db()
                    d_id = str(i2.user.id)
                    n = i2.user.display_name or getattr(i2.user, 'global_name', None) or i2.user.name or f"Uživatel {d_id[-4:]}"
                    pend_data = db.table("pending_roles").select("*").execute().data or []
                    pend = next((p for p in pend_data if p['discord_identifier'] in [d_id, n]), None)
                    ok_u, u_data, _ = ensure_user_in_db(discord_id=d_id, nick=n)
                    if not ok_u or not u_data:
                        return await i2.followup.send("**Chyba databáze:** Nepodařilo se ověřit uživatele.", ephemeral=True)
                    if u_data.get('is_banned'):
                        return await i2.followup.send("**Přístup zamítnut:** Máte BAN.", ephemeral=True)
                    if u_data.get('is_deleted'):
                        db.table("users").update({"is_deleted": False}).eq("discord_id", d_id).execute()
                        u_data["is_deleted"] = False
                        _save_user_to_backup(u_data)
                    if pend:
                        r = pend.get('roles') or "User"
                        db.table("users").update({"role": r}).eq("discord_id", d_id).execute()
                        u_data["role"] = r
                        _save_user_to_backup(u_data)
                        try: db.table("pending_roles").delete().eq("id", pend['id']).execute()
                        except: pass
                    u_role = u_data.get('role', 'User')
                    if isinstance(i2.user, discord.Member):
                        try: await update_member_roles(i2.user, u_role)
                        except: pass

                    class DynamicVersionSelect(discord.ui.Select):
                        def __init__(self, u_lvl):
                            opts = []
                            vers_data = get_db().table("software_versions").select("*").eq("is_active", True).order("id", desc=True).execute().data or []
                            now = get_prague_time().replace(tzinfo=None)
                            for v in vers_data:
                                req = 2 if v['target_role'] == 'BT' else (3 if v['target_role'] == 'DEV_SA' else 1)
                                if u_lvl >= req:
                                    eol_str = v.get('eol_date', '').strip()
                                    is_dl = True
                                    desc = ""
                                    if eol_str:
                                        try:
                                            eol_dt = datetime.strptime(eol_str, "%d.%m.%Y")
                                            if (eol_dt - now).days <= 14: is_dl = False
                                            else: desc = f"Končí podpora: {eol_str}"
                                        except:
                                            pass
                                    if is_dl:
                                        opts.append(discord.SelectOption(label=v['version_name'], description=desc or "Dostupné pro vaši roli", value=str(v['id']), emoji="📦"))
                            if not opts: opts.append(discord.SelectOption(label="Žádná verze nenalezena", description="Pro vaše oprávnění aktuálně není nic ke stažení.", value="none"))
                            super().__init__(placeholder="Vyber verzi k instalaci...", options=opts)

                        async def callback(self, i3):
                            try: await i3.response.defer(ephemeral=True)
                            except: pass
                            if self.values[0] == "none": return await i3.followup.send("Pro vaše role nejsou dostupné žádné verze.", ephemeral=True)
                            t = str(uuid.uuid4())
                            ensure_user_in_db(discord_id=str(i3.user.id), nick=i3.user.display_name or i3.user.name, token=t)
                            link = f"https://datacorebot.koyeb.app/download/{t}?v={self.values[0]}"
                            await i3.followup.send(content=f"**Odkaz připraven:**\n🔗 {link}\n*Platí jen pro Vás.*", ephemeral=True)

                    v_view = discord.ui.View()
                    v_view.add_item(DynamicVersionSelect(3 if 'SA' in u_role or 'DEV' in u_role else (2 if 'BT' in u_role else 1)))
                    await i2.followup.send(content="**Ověření úspěšné.** Vyberte soubor:", view=v_view, ephemeral=True)
                except Exception as e:
                    await i2.followup.send(content=f"Chyba DB: {e}", ephemeral=True)

            @discord.ui.button(label="Nesouhlasím", style=discord.ButtonStyle.danger, emoji="❌")
            async def disagree(self, i2, b2):
                try: await i2.response.defer(ephemeral=True)
                except: pass
                await i2.followup.send(content="**Akce zrušena.**", ephemeral=True)

        await interaction.followup.send("**PODMÍNKY UŽÍVÁNÍ:**\n1. Přísný zákaz šíření, kopírování nebo sdílení aplikace bez výslovného souhlasu autora.\n2. Systém využívá HWID ochranu a shromažďuje telemetrická data.\n3. Každý pokus o modifikaci kódu nebo obcházení zabezpečení povede k okamžitému zablokování.\n\nSouhlasíte s těmito podmínkami?", view=DynamicRulesView(), ephemeral=True)


# ═══════════════════════════════════════════════════════════════════════════════
# API ROUTES
# ═══════════════════════════════════════════════════════════════════════════════

@app.route('/api/report_error', methods=['POST', 'OPTIONS'], strict_slashes=False)
@app.route('/api/client_error', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_report_error():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    data = request.get_json(silent=True) or {}
    discord_id = str(data.get("discord_id", "")).strip()
    nick = str(data.get("nick", "")).strip()
    error_type = str(data.get("type", "KLIENTSKÁ CHYBA (Prohlížeč)"))
    msg = str(data.get("message", "Neznámá chyba"))[:800]
    page_url = str(data.get("url", request.referrer or "")).strip()[:300]
    source = str(data.get("source", "")).strip()[:200]
    line = data.get("line")

    # Ignorovat chybějící zvuky u komunitních / neoficiálních linek (patří pouze do lokálního logu)
    # Ponechat však chyby systémových zvuků (zvuky/hlaseni/, Click.wav, GONG.wav apod.) a originálních linek aplikace
    msg_low = msg.lower()
    type_low = error_type.lower()
    sound_error_keywords = ("chybí zápis zvuku", "chybí fyzický zvukový soubor", "nelze přehrát zvuk", "nemá zvuk", "chybný formát/kodek")
    is_system_sound = bool(data.get("is_system_sound")) or any(
        s in msg_low for s in ("zvuky/hlaseni/", "gong.wav", "pz.wav", "zz.wav", "kz.wav", "zastavime.wav", "click.wav")
    )
    if any(k in msg_low for k in sound_error_keywords) and not is_system_sound:
        if data.get("is_comm") or data.get("is_custom") or data.get("is_builtin_official") is False:
            return _cors_jsonify({"status": "skipped", "reason": "community_route_sound_ignored"})
        loaded_file_low = str(data.get("loaded_file") or "").lower()
        if any(tag in loaded_file_low for tag in ("_custom", "comm_", "user_", "komunit")):
            return _cors_jsonify({"status": "skipped", "reason": "community_route_sound_ignored"})
        OFFICIAL_BUILTIN_LINES = {
            '336', '424', '464', '621', '651', '711', '722', '723', '731', '734', '735',
            '736', '737', '738', '739', '749', '750', '752', '753', '754',
            '755', '757', '759', '760', '769', '911'
        }
        import re
        m = re.search(r'linka\s*([a-z0-9_-]+)', type_low + " " + msg_low)
        line_num = m.group(1).replace('_custom', '').replace('comm_', '').replace('_auto', '').strip() if m else ""
        if any(tag in type_low or tag in msg_low for tag in ("comm", "custom", "komunit", "user_", "fiktiv")) or (line_num and line_num not in OFFICIAL_BUILTIN_LINES):
            return _cors_jsonify({"status": "skipped", "reason": "community_route_sound_ignored"})
        file_part = msg.rsplit(":", 1)[-1].strip() if ":" in msg else ""
        if file_part and (".mp3" in file_part.lower() or ".." in file_part or " " in file_part or not re.match(r'^[a-zA-Z0-9_./,-]+$', file_part)):
            return _cors_jsonify({"status": "skipped", "reason": "custom_filename_sound_ignored"})
        m_stop = re.search(r'\[([^\]]+)\]', msg)
        if m_stop and line_num:
            stop_name_clean = m_stop.group(1).strip()
            idpk_db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gtfs_stops_idpk.db")
            if stop_name_clean and os.path.exists(idpk_db_path):
                try:
                    import sqlite3
                    _c = sqlite3.connect(idpk_db_path)
                    _has_line = _c.execute(
                        "SELECT 1 FROM routes WHERE route_short_name = ? OR route_short_name LIKE ? LIMIT 1",
                        [line_num, f"%{line_num}"]
                    ).fetchone()
                    if _has_line:
                        town_prefix = stop_name_clean.split(",")[0].strip()
                        _has_stop = _c.execute(
                            "SELECT 1 FROM stop_times st JOIN stops s ON st.stop_id = s.stop_id JOIN trips t ON st.trip_id = t.trip_id JOIN routes r ON t.route_id = r.route_id WHERE (r.route_short_name = ? OR r.route_short_name LIKE ?) AND (s.name = ? OR s.name LIKE ?) LIMIT 1",
                            [line_num, f"%{line_num}", stop_name_clean, f"{town_prefix}%"]
                        ).fetchone()
                        _c.close()
                        if not _has_stop:
                            return _cors_jsonify({"status": "skipped", "reason": "non_idpk_stop_sound_ignored"})
                    else:
                        _c.close()
                except Exception:
                    pass

    _generic_nicks = {"", "neznámý", "neznamy", "neznámý uživatel", "neznamy uzivatel", "návštěvník", "navstevnik", "řidič", "ridic", "driver", "unknown"}
    if nick.lower() in _generic_nicks or (discord_id and nick == discord_id) or not discord_id:
        try:
            tok = request.cookies.get("web_session_token") or request.cookies.get("admin_session_token")
            u = get_cached_session_user(tok) if tok else None
            if u:
                if u.get("nick") and (nick.lower() in _generic_nicks or nick == discord_id):
                    nick = str(u.get("nick")).strip()
                discord_id = u.get("discord_id") or discord_id or "-"
        except Exception:
            pass
    if (nick.lower() in _generic_nicks or (discord_id and nick == discord_id)) and discord_id and discord_id not in ("-", "Neznámý", "OFFLINE-DRIVER"):
        try:
            db = get_db()
            if db:
                if discord_id.startswith("email-"):
                    uid_part = discord_id.split("-", 1)[1]
                    u_res = db.table("users").select("nick, email").eq("id", uid_part).execute()
                else:
                    u_res = db.table("users").select("nick, email").eq("discord_id", discord_id).execute()
                if u_res and getattr(u_res, "data", None):
                    row0 = u_res.data[0]
                    found_nick = str(row0.get("nick") or row0.get("email") or "").strip()
                    if found_nick and found_nick.lower() not in _generic_nicks:
                        nick = found_nick
        except Exception:
            pass
    if (nick.lower() in _generic_nicks or (discord_id and nick == discord_id)) and discord_id.isdigit():
        try:
            u_obj = bot.get_user(int(discord_id)) if 'bot' in globals() and bot else None
            if u_obj:
                d_name = str(getattr(u_obj, "display_name", "") or getattr(u_obj, "name", "") or "").strip()
                if d_name:
                    nick = d_name
        except Exception:
            pass

    user_label = f"**{nick or 'Návštěvník'}** (`{discord_id or 'Bez Discord ID'}`)"
    log_content = f"**Uživatel:** {user_label}\n"
    if page_url:
        log_content += f"**URL:** `{page_url}`\n"
    if source:
        loc_str = f"{source}:{line}" if line else source
        log_content += f"**Místo:** `{loc_str}`\n"
    log_content += f"**Chyba:**\n`{msg}`"

    try:
        from daily_reporter import TRACKER
        TRACKER.record_client_error()
    except Exception:
        pass

    send_log(f"⚠️ APLIKAČNÍ CHYBA: {error_type}", log_content, 0xef4444, "📲・error-app")
    return _cors_jsonify({"status": "success"})

@app.route('/api/keepalive', methods=['GET', 'OPTIONS'], strict_slashes=False)
def api_keepalive():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    return _cors_jsonify({"status": "ok", "message": "Server is running"})

@app.route('/api/egress_status', methods=['GET'])
def api_egress_status():
    """Vrátí aktuální stav Egress kvóty (pro admin dashboard)."""
    pct = (EGRESS_USED_GB / EGRESS_LIMIT_GB * 100) if EGRESS_LIMIT_GB > 0 else 0
    return _cors_jsonify({
        "egress_used_gb": round(EGRESS_USED_GB, 3),
        "egress_limit_gb": EGRESS_LIMIT_GB,
        "egress_pct": round(pct, 1),
        "save_mode": EGRESS_SAVE_MODE,
        "warn_pct": EGRESS_WARN_PCT,
        "last_check": _last_egress_check,
    })

@app.route('/api/egress_set', methods=['POST'])
def api_egress_set():
    """Ruční nastavení egress hodnot (SA only)."""
    cookie_token = request.cookies.get('web_session_token')
    if not cookie_token:
        return jsonify({"error": "Unauthorized"}), 403
    u = get_cached_session_user(cookie_token)
    if not u or 'SA' not in (u.get('role') or ''):
        return jsonify({"error": "Unauthorized"}), 403
    global EGRESS_USED_GB, EGRESS_LIMIT_GB, EGRESS_WARN_PCT, EGRESS_SAVE_MODE
    data = request.get_json(silent=True) or {}
    if 'used_gb' in data:
        EGRESS_USED_GB = float(data['used_gb'])
        # Ulož do settings jako fallback
        try:
            db = get_db()
            if db:
                db.table("settings").upsert({"setting_key": "egress_used_gb", "setting_value": str(EGRESS_USED_GB)}).execute()
        except Exception: pass
    if 'limit_gb' in data:
        EGRESS_LIMIT_GB = float(data['limit_gb'])
    if 'warn_pct' in data:
        EGRESS_WARN_PCT = float(data['warn_pct'])
    if 'save_mode' in data:
        EGRESS_SAVE_MODE = bool(data['save_mode'])
    # Znovu vyhodnoť
    pct = (EGRESS_USED_GB / EGRESS_LIMIT_GB * 100) if EGRESS_LIMIT_GB > 0 else 0
    EGRESS_SAVE_MODE = pct >= EGRESS_WARN_PCT
    return jsonify({"status": "ok", "save_mode": EGRESS_SAVE_MODE, "pct": round(pct, 1)})

@app.route('/api/submit_stats', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_submit_stats():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    data = request.get_json(silent=True) or {}
    raw_line = str(data.get("line", "")).strip()
    stops = data.get("stops", [])
    discord_id = str(data.get("discord_id", "")).strip()
    if not raw_line:
        return _cors_jsonify({"status": "error", "message": "Chybí parametr linky."})
    if raw_line.startswith("user_") or raw_line.startswith("comm_") or ":::" in raw_line or "1794516125535" in raw_line or "user_732" in raw_line:
        return _cors_jsonify({"status": "ignored", "message": "Uživatelské a testovací linky se do globálních statistik nezapočítávají."})
    
    # ── Vždy normalizovat na oficiální 6místné licenční číslo (např. '734' -> '490734')
    line = normalize_line_number(raw_line)
    req_email = str(data.get("email", "")).strip().lower()
    if (not discord_id or discord_id in ("None", "OFFLINE-DRIVER", "Neznámý")) and req_email:
        discord_id = f"email-{req_email}"
    if discord_id in ("None", "OFFLINE-DRIVER", "Neznámý"):
        discord_id = ""
    if discord_id:
        try:
            rec_u = find_user_record(discord_id)
            if rec_u:
                keys_u = _get_user_app_keys(rec_u)
                if keys_u:
                    discord_id = keys_u[0]
        except Exception:
            pass

    # ── Deduplikace požadavků (proti násobnému odeslání z klienta - IPC + Beacon + fetch)
    trip_uid = str(data.get("trip_uid", "")).strip()
    if trip_uid:
        dedup_key = f"uid:{trip_uid}"
    else:
        # Fallback deduplikace podle hráče, linky a přesného seznamu zastávek v okně 30 sekund
        stops_sig = ",".join(str(s).strip() for s in (stops or []))
        dedup_key = f"sig:{discord_id}:{line}:{stops_sig}"
    
    now_ts = time.time()
    with _STATS_DEDUP_LOCK:
        # Promazat staré záznamy (starší než 60 sekund)
        expired = [k for k, ts in _STATS_DEDUP_CACHE.items() if now_ts - ts > 60]
        for k in expired:
            _STATS_DEDUP_CACHE.pop(k, None)
        
        if dedup_key in _STATS_DEDUP_CACHE and (now_ts - _STATS_DEDUP_CACHE[dedup_key] < 30):
            print(f"[STATS DEDUP] Ignorován duplicitní záznam pro linku {line} ({dedup_key})", flush=True)
            return _cors_jsonify({"status": "duplicate_ignored", "line": line, "message": "Statistika již byla započtena."})
        
        _STATS_DEDUP_CACHE[dedup_key] = now_ts

    from collections import Counter
    # Spočítáme počet vyhlášení každé zastávky na tomto spoji (např. 2x vyhlášená stejná zastávka = 2x vyhlášení)
    stop_counts = Counter(str(s).strip() for s in (stops or []) if str(s).strip())
    
    # 1. Lokální 100% spolehlivý zápis do SQLite (nezávislý na RLS v Supabase)
    try:
        from local_db import local_record_stats
        local_record_stats(line, stops, discord_id)
    except Exception as e_loc:
        print(f"[STATS] Chyba lokálního zápisu: {e_loc}", flush=True)

    # 2. Atomický dávkový zápis do Cloudflare D1 (při Tier >= 2 necháváme jen lokálně v SQLite)
    try:
        from cloudflare_d1 import get_d1_protection_tier, get_d1_client
        _d1_tier_stats = get_d1_protection_tier()
        _d1_stats_client = get_d1_client()
    except Exception:
        _d1_tier_stats = 0
        _d1_stats_client = None

    if _d1_stats_client and _d1_tier_stats < 2:
        try:
            _d1_stats_client.execute(
                "INSERT INTO stats_lines (line_name, play_count) VALUES (?, 1) "
                "ON CONFLICT(line_name) DO UPDATE SET play_count = play_count + 1;",
                [line],
                essential=True,
            )
        except Exception as e_d1_l:
            print(f"[STATS] D1 stats_lines err: {e_d1_l}", flush=True)

        stop_items = list(stop_counts.items())
        for i in range(0, len(stop_items), 35):
            chunk = stop_items[i:i + 35]
            ph = ", ".join(["(?, ?)"] * len(chunk))
            args = [val for pair in chunk for val in pair]
            try:
                _d1_stats_client.execute(
                    f"INSERT INTO stats_stops (stop_name, announce_count) VALUES {ph} "
                    "ON CONFLICT(stop_name) DO UPDATE SET announce_count = announce_count + excluded.announce_count;",
                    args,
                    essential=True,
                )
            except Exception as e_d1_s:
                print(f"[STATS] D1 stats_stops err: {e_d1_s}", flush=True)

        if discord_id:
            try:
                _d1_stats_client.execute(
                    "INSERT INTO user_stats_lines (discord_id, line_name, play_count) VALUES (?, ?, 1) "
                    "ON CONFLICT(discord_id, line_name) DO UPDATE SET play_count = play_count + 1;",
                    [discord_id, line],
                    essential=True,
                )
            except Exception as e_d1_ul:
                print(f"[STATS] D1 user_stats_lines err: {e_d1_ul}", flush=True)

            for i in range(0, len(stop_items), 25):
                chunk = stop_items[i:i + 25]
                ph = ", ".join(["(?, ?, ?)"] * len(chunk))
                args = [val for s_name, cnt in chunk for val in (discord_id, s_name, cnt)]
                try:
                    _d1_stats_client.execute(
                        f"INSERT INTO user_stats_stops (discord_id, stop_name, announce_count) VALUES {ph} "
                        "ON CONFLICT(discord_id, stop_name) DO UPDATE SET announce_count = announce_count + excluded.announce_count;",
                        args,
                        essential=True,
                    )
                except Exception as e_d1_us:
                    print(f"[STATS] D1 user_stats_stops err: {e_d1_us}", flush=True)

    # (Dřívější krok 3 zapisoval stejné statistiky podruhé přes db.table(...), který je ale směrovaný do
    # téže D1 => každá linka a zastávka hráče se počítala dvakrát a při Tier>=1 se navíc zahazovala.
    # Zdrojem pravdy je atomický zápis do D1 výše + lokální SQLite jako záloha při Tier 2.)

    _STATS_SUMMARY_CACHE["ts"] = 0
    return _cors_jsonify({"status": "success", "line": line, "stops_recorded": sum(stop_counts.values())})


# ═══════════════════════════════════════════════════════════════════════════════
# PUBLIC ROUTES
# ═══════════════════════════════════════════════════════════════════════════════

# Paměťová cache aktivních tokenů pro stažení Launcheru (TTL 2 hodiny)
LAUNCHER_TOKENS = {}

def get_launcher_user(token):
    """Získá uživatele pro stažení Launcheru - kontroluje paměťovou cache, DB i přihlášenou webovou relaci."""
    if not token:
        return None
    token = str(token).strip()

    # 1. Kontrola v paměťové cache s ověřením v DB
    entry = LAUNCHER_TOKENS.get(token)
    if entry:
        if time.time() <= entry.get("expires_at", 0):
            d_id = entry.get("discord_id")
            verified = find_user_record(d_id)
            if verified:
                return verified
        else:
            LAUNCHER_TOKENS.pop(token, None)

    # 2. Kontrola v databázi users
    db = get_db()
    if db:
        try:
            res = db.table("users").select("*").eq("download_token", token).execute().data
            if res:
                u = res[0]
                LAUNCHER_TOKENS[token] = {
                    "discord_id": str(u.get("discord_id", "")),
                    "nick": u.get("nick") or "Uživatel",
                    "is_banned": bool(u.get("is_banned")),
                    "created_at": time.time(),
                    "expires_at": time.time() + 7200
                }
                return u
        except Exception as e_lk:
            print(f"[LAUNCHER TOKEN DB LOOKUP ERR] {e_lk}", flush=True)

    # 2b. Kontrola v users_backup.json
    for u in _get_fallback_users():
        if u.get("download_token") == token:
            return u

    # 3. Fallback na přihlášeného uživatele v prohlížeči
    try:
        tok = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
        if tok:
            u = get_cached_session_user(tok)
            if u:
                return u
    except Exception:
        pass

    return None

@app.route('/download-launcher')
def page_download_launcher_direct():
    token = request.args.get('token')
    if token:
        return redirect(f"/launcher-page/{token}")

    cookie_token = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
    u = get_cached_session_user(cookie_token) if cookie_token else None
    if u and not u.get('is_banned'):
        import uuid
        tok = str(uuid.uuid4())
        LAUNCHER_TOKENS[tok] = {
            "discord_id": str(u.get("discord_id", "")),
            "nick": u.get("nick") or "Uživatel",
            "is_banned": False,
            "created_at": time.time(),
            "expires_at": time.time() + 7200
        }
        db = get_db()
        if db:
            try:
                db.table("users").update({"download_token": tok}).eq("id", u["id"]).execute()
            except Exception:
                pass
        return redirect(f"/launcher-page/{tok}")

    return render_public("""
    <div style="max-width: 580px; margin: 60px auto; padding: 30px; background: rgba(15,23,42,0.85); backdrop-filter: blur(12px); border: 1px solid rgba(56,189,248,0.3); border-radius: 16px; text-align: center; color: white;">
      <i class="fas fa-rocket" style="font-size: 3rem; color: #38bdf8; margin-bottom: 16px;"></i>
      <h2 style="color: #38bdf8; margin: 0 0 10px 0;">Stažení IDPK Launcheru</h2>
      <p style="color: #94a3b8; font-size: 14px; line-height: 1.6;">
        Instalátor Launcheru je chráněn unikátním ověřovacím odkazem. Stažení zahájíte jednoduše na našem Discord serveru v sekci <strong>#stáhnout-hru</strong> kliknutím na tlačítko <em>Zahájit instalaci Launcheru</em>.
      </p>
      <div style="margin-top: 24px; display: flex; justify-content: center; gap: 12px; flex-wrap: wrap;">
        <a href="https://discord.gg/idpk" target="_blank" style="padding: 10px 20px; background: #5865F2; color: white; border-radius: 8px; text-decoration: none; font-weight: bold; font-size: 13px; display: inline-flex; align-items: center; gap: 8px;">
          <i class="fab fa-discord"></i> Otevřít Discord
        </a>
        <a href="/ucet" style="padding: 10px 20px; background: #1e293b; border: 1px solid #334155; color: #38bdf8; border-radius: 8px; text-decoration: none; font-weight: bold; font-size: 13px;">
          Přihlásit se na webu
        </a>
      </div>
    </div>
    """)

@app.route('/launcher-page/<token>')
def launcher_page(token):
    user = get_launcher_user(token)
    if not user:
        return render_public("""
        <div style="max-width: 600px; margin: 60px auto; padding: 35px; background: rgba(15,23,42,0.85); backdrop-filter: blur(14px); border: 1px solid rgba(239,68,68,0.4); border-radius: 16px; text-align: center; color: white; box-shadow: 0 10px 40px rgba(0,0,0,0.6);">
          <div style="font-size: 3rem; color: #ef4444; margin-bottom: 16px;"><i class="fas fa-exclamation-triangle"></i></div>
          <h2 style="color: #f87171; margin-top: 0;">Neplatný nebo expirovaný odkaz</h2>
          <p style="color: #94a3b8; font-size: 14px; line-height: 1.6;">
            Tento odkaz ke stažení Launcheru již vypršel nebo je neplatný.<br>
            Nový odkaz si můžete kdykoliv zdarma vygenerovat na Discordu v kanálu <strong>#stáhnout-hru</strong> kliknutím na tlačítko <em>Zahájit instalaci Launcheru</em>.
          </p>
          <div style="margin-top: 25px; display: flex; justify-content: center; gap: 12px; flex-wrap: wrap;">
            <a href="https://discord.gg/idpk" target="_blank" style="padding: 10px 20px; background: #5865F2; color: white; border-radius: 8px; text-decoration: none; font-weight: bold; font-size: 13px; display: inline-flex; align-items: center; gap: 8px;">
              <i class="fab fa-discord"></i> Přejít na Discord
            </a>
            <a href="/podpora" style="padding: 10px 20px; background: #1e293b; border: 1px solid #334155; color: #38bdf8; border-radius: 8px; text-decoration: none; font-weight: bold; font-size: 13px;">
              Podpora a dotazy
            </a>
          </div>
        </div>
        """), 403
    if user.get('is_banned'):
        return render_public("""
        <div style="max-width: 600px; margin: 60px auto; padding: 35px; background: rgba(15,23,42,0.85); backdrop-filter: blur(14px); border: 1px solid rgba(239,68,68,0.4); border-radius: 16px; text-align: center; color: white;">
          <h2 style="color: #ef4444; margin-top: 0;">⛔ Přístup zamítnut</h2>
          <p style="color: #94a3b8;">Váš účet má aktivní BAN. Stažení Launcheru není povoleno.</p>
        </div>
        """), 403

    content = f"""
    <div style="text-align: center; margin-top: 60px; padding: 40px; background: rgba(15, 23, 42, 0.85); backdrop-filter: blur(16px); border-radius: 16px; max-width: 600px; margin-left: auto; margin-right: auto; border: 1px solid rgba(56, 189, 248, 0.3); box-shadow: 0 10px 30px rgba(0,0,0,0.5);">
        <div id="icon-container" style="transition: all 0.5s ease;">
            <i class="fas fa-rocket" id="main-icon" style="font-size: 4rem; color: #38bdf8; margin-bottom: 20px; animation: bounce 2s infinite;"></i>
        </div>
        <h1 id="main-title" style="color: white; font-size: 2.2rem; margin-bottom: 15px;">Příprava ke stažení...</h1>
        <p id="main-desc" style="color: #94a3b8; font-size: 1.1rem; margin-bottom: 25px;">
            Váš unikátní ověřený odkaz je připraven.
        </p>
        
        <div id="progress-bar-container" style="width: 100%; height: 10px; background: rgba(255,255,255,0.1); border-radius: 10px; overflow: hidden; margin-bottom: 25px;">
            <div id="progress-bar" style="width: 0%; height: 100%; background: #38bdf8; transition: width 0.1s linear;"></div>
        </div>

        <div id="success-msg" style="display: none; padding: 20px; background: rgba(16, 185, 129, 0.1); border-radius: 12px; border: 1px solid rgba(16, 185, 129, 0.3);">
            <p style="color: #10b981; font-weight: bold; font-size: 1.1rem; margin: 0;">
                ✅ Stahování bylo zahájeno!
            </p>
            <p style="color: #94a3b8; font-size: 0.9rem; margin-top: 10px; margin-bottom: 15px;">
                Pokud se stahování nespustilo automaticky, klikněte na tlačítko níže:
            </p>
            <a href="/api/download-launcher/{token}" id="manual-dl-btn" style="display:inline-flex; align-items:center; gap:8px; padding:12px 24px; background:#0284c7; color:white; border-radius:8px; text-decoration:none; font-weight:bold; font-size:14px;">
              <i class="fas fa-download"></i> Stáhnout IDPK Launcher přímo
            </a>
        </div>

        <div style="margin-top: 30px; padding-top: 20px; border-top: 1px solid rgba(255,255,255,0.1);">
            <p style="color: #64748b; font-size: 0.85rem; line-height: 1.5; margin:0;">
                <i class="fas fa-shield-alt" style="color: #10b981;"></i> Zabezpečeno ověřovacím tokenem.<br>
                Platnost odkazu je 2 hodiny pro vaše zařízení.
            </p>
        </div>
    </div>
    
    <style>
        @keyframes bounce {{
            0%, 100% {{ transform: translateY(0); }}
            50% {{ transform: translateY(-10px); }}
        }}
        @keyframes flyAway {{
            0% {{ transform: translateY(0) scale(1); opacity: 1; }}
            100% {{ transform: translateY(-100px) scale(0.5); opacity: 0; }}
        }}
        @keyframes popIn {{
            0% {{ transform: scale(0); opacity: 0; }}
            100% {{ transform: scale(1); opacity: 1; }}
        }}
    </style>

    <script>
        setTimeout(() => {{
            let w = 0;
            let intv = setInterval(() => {{
                w += 4;
                document.getElementById('progress-bar').style.width = w + '%';
                if(w >= 100) {{
                    clearInterval(intv);
                    
                    document.getElementById('main-icon').style.animation = 'flyAway 0.4s forwards';
                    
                    setTimeout(() => {{
                        document.getElementById('icon-container').innerHTML = '<i class="fas fa-check-circle" style="font-size: 4rem; color: #10b981; margin-bottom: 20px; animation: popIn 0.4s forwards;"></i>';
                        document.getElementById('main-title').innerText = 'Připraveno ke stažení';
                        document.getElementById('main-desc').innerText = 'Soubor byl ověřen a stahování začíná.';
                        document.getElementById('progress-bar-container').style.display = 'none';
                        document.getElementById('success-msg').style.display = 'block';
                        
                        setTimeout(() => {{
                            window.location.href = '/api/download-launcher/{token}';
                        }}, 600);
                    }}, 400);
                }}
            }}, 25);
        }}, 300);
    </script>
    """
    return render_public(content)

@app.route('/api/download-launcher/<token>')
def api_download_launcher(token):
    user = get_launcher_user(token)
    if not user:
        return "Neplatný nebo expirovaný token.", 403
    if user.get('is_banned'):
        return "Přístup zamítnut: Máte BAN.", 403

    # Výchozí spolehlivá adresa na GitHub Release instalátoru Launcheru
    launcher_url = "https://github.com/marek-1cz/IDPK-Palubni-Pocitac/releases/download/V1.6.2B/IDPK.Launcher.Setup.1.6.2.exe"
    db = get_db()
    if db:
        try:
            url_setting = db.table("settings").select("setting_value").eq("setting_key", "launcher_download_url").execute().data
            if url_setting and url_setting[0].get('setting_value'):
                val = str(url_setting[0]['setting_value']).strip()
                # Použít nastavenou URL pouze pokud je to přímý odkaz na soubor (ne obecná stránka /releases)
                if val and (val.endswith('.exe') or val.endswith('.zip') or '/download/' in val):
                    launcher_url = val
        except Exception:
            pass

    filename = launcher_url.split('/')[-1] if '/' in launcher_url else "IDPK.Launcher.Setup.1.6.2.exe"
    discord_id = str(user.get('discord_id', ''))
    nick = str(user.get('nick', 'Uživatel'))

    # Zaznamenat do download logů
    if db and discord_id:
        try:
            db.table("download_logs").insert({
                "discord_id": discord_id,
                "version_name": f"Launcher ({filename})",
                "downloaded_at": get_prague_time().strftime("%d.%m.%Y %H:%M:%S")
            }).execute()
        except Exception:
            pass

    return stream_proxy_file(launcher_url, filename, discord_id, nick)

_WEB_DL_OUTAGE_LOG_STATE = {}

def _web_dl_error_response(message, status_code, redirect_code='error'):
    accept = (request.headers.get('Accept') or '').lower()
    if 'text/html' in accept and 'application/json' not in accept and request.args.get('format') != 'json':
        if request.args.get('redirect') == '1':
            return redirect(f"/download?dl_err={redirect_code}")
        html_err = (
            f"<!doctype html><html lang='cs'><head><meta charset='utf-8'><title>Stažení blokováno</title></head>"
            f"<body style='font-family:system-ui,sans-serif;background:#0b1220;color:#e2e8f0;padding:40px;text-align:center'>"
            f"<h2>Nelze stáhnout Launcher</h2><p>{_html.escape(str(message or ''))}</p>"
            f"<p><a href='/#/download' style='color:#38bdf8'>Přejít na přihlášení a stažení</a></p></body></html>"
        )
        resp = make_response(html_err, status_code)
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        return resp
    resp = jsonify({"ok": False, "error": message})
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp, status_code

def _is_valid_launcher_url(raw_url):
    urls = [u.strip() for u in str(raw_url or '').split(',') if u.strip()]
    for u in urls:
        lu = u.lower()
        if (lu.startswith('https://') or lu.startswith('http://')) and 'discord.gg' not in lu:
            return True
    return False

def _log_web_download_outage_throttled(reason_key, description):
    now = time.time()
    last = _WEB_DL_OUTAGE_LOG_STATE.get(reason_key, 0)
    if now - last >= 900:
        _WEB_DL_OUTAGE_LOG_STATE[reason_key] = now
        try:
            send_log("⚠️ Výpadek webového stahování", description, 0xef4444)
        except Exception:
            pass

def _get_web_download_state(db=None):
    if db is None:
        db = get_db()
    state = {
        "global_downloads_enabled": True,
        "web_downloads_enabled": True,
        "web_maintenance": False,
        "launcher_url": "",
        "launcher_version": "1.0.0",
        "has_launcher_url": False,
        "system_ok": True,
        "available": False,
        "disabled_type": None,
        "disabled_reason": ""
    }
    if not db:
        state["system_ok"] = False
        state["disabled_type"] = "outage"
        state["disabled_reason"] = "Dočasný výpadek databáze — raději preventivně pozastavujeme stahování."
        _log_web_download_outage_throttled("db_missing", "Databáze není dostupná (`get_db()` vrátil None). Webové stahování bylo automaticky pozastaveno.")
        return state

    try:
        rows = db.table("settings").select("setting_key,setting_value").in_(
            "setting_key",
            ["downloads_enabled", "web_downloads_enabled", "web_maintenance", "launcher_download_url", "launcher_version"]
        ).execute().data or []
        settings_map = {str(r.get("setting_key") or ""): r.get("setting_value") for r in rows}
    except Exception as e:
        state["system_ok"] = False
        state["disabled_type"] = "outage"
        state["disabled_reason"] = "Dočasný výpadek systému — raději preventivně pozastavujeme stahování."
        _log_web_download_outage_throttled("db_query_error", f"Chyba při čtení nastavení stahování z databáze:\n`{e}`\nWebové stahování bylo preventivně pozastaveno.")
        return state

    if "downloads_enabled" in settings_map:
        state["global_downloads_enabled"] = str(settings_map["downloads_enabled"]).strip().lower() != "false"
    if "web_downloads_enabled" in settings_map:
        state["web_downloads_enabled"] = str(settings_map["web_downloads_enabled"]).strip().lower() != "false"
    if "web_maintenance" in settings_map:
        state["web_maintenance"] = str(settings_map["web_maintenance"]).strip().lower() == "true"

    l_url = str(settings_map.get("launcher_download_url") or "").strip()
    if not l_url:
        l_url = str(get_cached_setting("launcher_download_url", "") or "").strip()
    l_ver = str(settings_map.get("launcher_version") or "").strip()
    if not l_ver:
        l_ver = str(get_cached_setting("launcher_version", "1.0.0") or "1.0.0").strip() or "1.0.0"

    state["launcher_url"] = l_url
    state["launcher_version"] = l_ver
    state["has_launcher_url"] = _is_valid_launcher_url(l_url)

    if state["web_maintenance"]:
        state["disabled_type"] = "maintenance"
        state["disabled_reason"] = "Probíhá plánovaná údržba systému. Stahování je dočasně pozastaveno."
    elif not state["global_downloads_enabled"]:
        state["disabled_type"] = "global_disabled"
        state["disabled_reason"] = "Stahování softwaru je momentálně globálně vypnuto administrátorem."
    elif not state["web_downloads_enabled"]:
        state["disabled_type"] = "web_disabled"
        state["disabled_reason"] = "Stahování přes webové stránky bylo dočasně pozastaveno administrátorem."
    elif not state["has_launcher_url"]:
        state["system_ok"] = False
        state["disabled_type"] = "outage"
        state["disabled_reason"] = "Odkaz na nejnovější verzi Launcheru není dostupný nebo prochází kontrolou. Stahování je preventivně pozastaveno."
        _log_web_download_outage_throttled("missing_launcher_url", "V nastavení Dashboardu chybí platný `launcher_download_url`. Webové stahování bylo pozastaveno.")
    else:
        state["available"] = True

    return state

@app.route('/api/web/download-status', methods=['GET'])
def api_web_download_status():
    db = get_db()
    u = get_current_authenticated_user(db)
    is_banned = bool(u and (u.get("is_banned") or u.get("is_deleted")))
    state = _get_web_download_state(db)
    can_download = bool(u and not is_banned and state["available"])
    user_name = (u.get("nick") or u.get("email") or "Uživatel") if u else None
    return jsonify({
        "ok": True,
        "logged_in": bool(u),
        "user_name": user_name,
        "banned": is_banned,
        "global_downloads_enabled": state["global_downloads_enabled"],
        "web_downloads_enabled": state["web_downloads_enabled"],
        "web_maintenance": state["web_maintenance"],
        "system_ok": state["system_ok"],
        "available": state["available"],
        "disabled_type": state["disabled_type"],
        "disabled_reason": state["disabled_reason"],
        "launcher_version": state["launcher_version"],
        "has_launcher_url": state["has_launcher_url"],
        "can_download": can_download,
        "download_endpoint": "/api/web/download-launcher"
    })

@app.route('/api/web/download-launcher', methods=['GET'])
def api_web_download_launcher():
    client_ip = _get_client_ip()
    if not _rate_limit_check(f'web_dl_launcher:{client_ip}', 15, 300):
        return _web_dl_error_response("Příliš mnoho požadavků na stažení. Zkuste to za chvíli.", 429, "rate_limit")

    db = get_db()
    u = get_current_authenticated_user(db)
    if not u:
        try:
            send_log("🚫 Blokované stažení z webu (Nepřihlášen)", f"**IP:** `{client_ip}`\nNepřihlášený uživatel se pokusil stáhnout Launcher přes web.", 0xf59e0b)
        except Exception:
            pass
        return _web_dl_error_response("Pro stažení Launcheru se nejprve přihlaste.", 401, "auth")

    nick = str(u.get("nick") or u.get("email") or u.get("discord_id") or "Webový uživatel")
    actor_id = str(u.get("discord_id") or u.get("email") or u.get("app_id") or u.get("id") or "web")

    if u.get("is_banned") or u.get("is_deleted"):
        try:
            send_log("🚫 Blokované stažení z webu (Zablokovaný účet)", f"**Uživatel:** `{nick}` (`{actor_id}`)\n**IP:** `{client_ip}`\nPokus o stažení Launcheru ze zablokovaného nebo smazaného účtu.", 0xef4444)
        except Exception:
            pass
        return _web_dl_error_response("Tento účet je zablokován nebo smazán.", 403, "banned")

    state = _get_web_download_state(db)
    if not state["available"]:
        try:
            send_log(
                "⛔ Blokované stažení z webu",
                f"**Uživatel:** `{nick}` (`{actor_id}`)\n**Stav:** `{state['disabled_type']}`\n**Důvod:** {state['disabled_reason']}\n**IP:** `{client_ip}`",
                0xf59e0b
            )
        except Exception:
            pass
        return _web_dl_error_response(state["disabled_reason"] or "Stahování je momentálně nedostupné.", 503, state["disabled_type"] or "disabled")

    launcher_url = state["launcher_url"]
    launcher_ver = state["launcher_version"] or "1.0.0"
    clean_url_path = launcher_url.split(",")[0].strip().split("?")[0].lower()
    if clean_url_path.endswith(".exe"):
        version_name = f"Launcher_Setup_{launcher_ver}.exe"
    else:
        version_name = f"Launcher_{launcher_ver}"

    if db:
        try:
            db.table("download_logs").insert({
                "discord_id": actor_id,
                "version_name": f"Web Launcher ({launcher_ver})",
                "downloaded_at": get_prague_time().strftime("%d.%m.%Y %H:%M:%S")
            }).execute()
        except Exception:
            pass

    res = stream_proxy_file(launcher_url, version_name, actor_id, nick)
    if isinstance(res, str):
        return _web_dl_error_response(res, 502, "storage")
    return res

# ═══════════════════════════════════════════════════════════════════════════════
# HLAVNÍ WEB (NOVÝ WEB NA / PRO ADMIN BYPASS, JINAK PŘESMĚROVÁNÍ NA /old)
# ═══════════════════════════════════════════════════════════════════════════════

ADMIN_BYPASS_BAR = """
<!-- Admin Web Bypass Toolbar -->
<div id="admin-bypass-bar" style="position:fixed; bottom:20px; right:20px; z-index:9999999; background:rgba(15,23,42,0.95); backdrop-filter:blur(12px); border:1.5px solid #38bdf8; box-shadow:0 10px 35px rgba(0,0,0,0.8), 0 0 20px rgba(56,189,248,0.4); border-radius:50px; padding:10px 20px; display:flex; align-items:center; gap:14px; font-family:system-ui,-apple-system,sans-serif; font-size:13px; color:#fff;">
  <span style="display:inline-flex; align-items:center; gap:8px; color:#38d6ff; font-weight:700;">
    <span style="width:10px; height:10px; border-radius:50%; background:#10b981; box-shadow:0 0 10px #10b981; display:inline-block;"></span> Nový Web (Admin Bypass)
  </span>
  <span style="color:#475569;">|</span>
  <a href="/dashboard" style="color:#e2e8f0; text-decoration:none; display:inline-flex; align-items:center; gap:5px; font-weight:600;" onmouseover="this.style.color='#38bdf8'" onmouseout="this.style.color='#e2e8f0'">
    🔒 Dashboard
  </a>
  <span style="color:#475569;">|</span>
  <a href="/dashboard/exit_new_web" style="color:#f59e0b; text-decoration:none; display:inline-flex; align-items:center; gap:5px; font-weight:600;" onmouseover="this.style.color='#fcd34d'" onmouseout="this.style.color='#f59e0b'">
    🔄 Přepnout na /old
  </a>
</div>
"""

def is_admin_bypass_active():
    """Vrátí True pouze pokud má přihlášený administrátor aktivní Admin Web Bypass."""
    # 1. URL parametr ?admin_bypass=1 nebo ?bypass=1
    bypass_arg = request.args.get('admin_bypass') == '1' or request.args.get('bypass') == '1'
    if bypass_arg:
        if session.get('logged_in') or session.get('offline_mode'):
            session['admin_web_bypass'] = True
            return True
        cookie_token = request.cookies.get('web_session_token')
        if cookie_token:
            u = get_cached_session_user(cookie_token)
            if u and (any(r in (u.get('role') or '') for r in ['SA', 'DEV', 'SM']) or u.get('dashboard_access')):
                session['admin_web_bypass'] = True
                return True

    # 2. Stav v session (pouze pokud je uživatel admin)
    if session.get('admin_web_bypass'):
        if session.get('logged_in') or session.get('offline_mode'):
            return True
        cookie_token = request.cookies.get('web_session_token')
        if cookie_token:
            u = get_cached_session_user(cookie_token)
            if u and (any(r in (u.get('role') or '') for r in ['SA', 'DEV', 'SM']) or u.get('dashboard_access')):
                return True

    return False

@app.route('/')
def home():
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "new_web.html")
        if not os.path.exists(path):
            path = "new_web.html"
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()

        req_p = (request.path or '/').rstrip('/') or '/'
        host = request.headers.get('X-Forwarded-Host') or request.host or ''
        base = 'https://mapaidpk.net' if 'mapaidpk' in host.lower() else 'https://datacorebot.koyeb.app'
        canonical_url = f"{base}{req_p if req_p != '/' else '/'}"

        # Dynamická úprava kanonického odkazu a og:url podle přesné podstránky (řeší GSC "Alternativní stránka se správnou značkou kanonické stránky")
        content = content.replace('<link rel="canonical" href="https://datacorebot.koyeb.app/">', f'<link rel="canonical" href="{canonical_url}">')
        content = content.replace('<meta property="og:url" content="https://datacorebot.koyeb.app/">', f'<meta property="og:url" content="{canonical_url}">')

        PAGE_META = {
            '/download': {
                'title': 'Ke stažení – Launcher & Aplikace | Projekt OIS IDPK',
                'desc': 'Stáhněte si nejnovější verzi OIS IDPK Launcheru a palubního počítače pro Windows. Automatické aktualizace a správa verzí.'
            },
            '/mobile': {
            'title': 'Mobilní verze – OIS IDPK v telefonu | Projekt OIS IDPK',
            'desc': 'Mobilní aplikace OIS IDPK pro Android a iPhone. Instaluje se z prohlížeče a spouští z ikony na ploše.'
        },
        '/stats': {
                'title': 'Statistiky a Přehledy | Projekt OIS IDPK',
                'desc': 'Statistiky vozidel, aktivních spojů a provozu v Plzeňském kraji v reálném čase.'
            },
            '/team': {
                'title': 'Náš Tým a Vývojáři | Projekt OIS IDPK',
                'desc': 'Seznamte se s týmem vývojářů a přispěvatelů projektu OIS IDPK a DataCoreBot.'
            },
            '/supporters': {
                'title': 'Podporovatelé a Dárci | Projekt OIS IDPK',
                'desc': 'Poděkování všem komunitním dárcům a podporovatelům projektu OIS IDPK.'
            },
            '/provoz': {
                'title': 'Aktuální Provoz IDPK | Projekt OIS IDPK',
                'desc': 'Přehled aktuálního provozu veřejné dopravy IDPK a online sledování spojů.'
            }
        }

        if req_p in PAGE_META:
            meta = PAGE_META[req_p]
            content = re.sub(r'<title>.*?</title>', f'<title>{meta["title"]}</title>', content, count=1)
            content = re.sub(r'<meta name="description" content=".*?">', f'<meta name="description" content="{meta["desc"]}">', content, count=1)
            content = re.sub(r'<meta property="og:title" content=".*?">', f'<meta property="og:title" content="{meta["title"]}">', content, count=1)
            content = re.sub(r'<meta property="og:description" content=".*?">', f'<meta property="og:description" content="{meta["desc"]}">', content, count=1)

        if is_admin_bypass_active():
            content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        print(f"[NEW WEB HOME ERROR] {e}", flush=True)
        flash(f"Chyba při načítání nového webu: {e}", "error")
        return redirect('/old', code=302)

@app.route('/dashboard/view_new_web')
def dashboard_view_new_web():
    if not session.get('logged_in') and not session.get('offline_mode'):
        cookie_token = request.cookies.get('web_session_token')
        u = get_cached_session_user(cookie_token) if cookie_token else None
        if not u or not (any(r in (u.get('role') or '') for r in ['SA', 'DEV', 'SM']) or u.get('dashboard_access')):
            flash("Přístup povolen pouze pro přihlášené administrátory.", "warning")
            return redirect('/dashboard')
    session['admin_web_bypass'] = True
    return redirect('/?admin_bypass=1')

@app.route('/dashboard/exit_new_web')
def dashboard_exit_new_web():
    session['admin_web_bypass'] = False
    return redirect('/old')

@app.route('/dashboard/toggle_web_bypass')
@require_dash_level('admin')
def dashboard_toggle_web_bypass():
    cur = session.get('admin_web_bypass', False)
    session['admin_web_bypass'] = not cur
    if session['admin_web_bypass']:
        return redirect('/?admin_bypass=1')
    return redirect('/old')

@app.route('/download')
@app.route('/mobile')
@app.route('/team')
@app.route('/supporters')
@app.route('/stats', methods=['GET'])
@app.route('/provoz')
@app.route('/demo')
def real_web_subpages():
    # /stats se renderuje v hlavním webu (SPA s horní lištou, motivy a živými daty).
    return home()

@app.route('/provoz-idpk')
def redirect_provoz_idpk():
    return redirect('/provoz', code=301)

@app.route('/jizni-rad')
def redirect_jizni_rad():
    return redirect('/jizdni-rad', code=301)

@app.route('/jizdni-rad')
def stranka_jizdni_rad():
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "jizdni-rad.html")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        if is_admin_bypass_active() and ADMIN_BYPASS_BAR and "</body>" in content:
            content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        print(f"[JIZDNI RAD ERROR] {e}", flush=True)
        return redirect('/old/jizdni-rad', code=302)

from mobilni_app import init_mobilni_app, note_mobile_anomaly, revoke_mobile_access, clear_mobile_revocation


def _report_mobile_anomaly(kind, detail=""):
    try:
        send_log("🚨 Anomálie mobilní aplikace", f"**Typ:** `{kind}`\n{detail}", 0xef4444)
    except Exception:
        pass

@app.route('/pomoc')
def stranka_pomoc():
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "pomoc.html")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        if is_admin_bypass_active() and ADMIN_BYPASS_BAR and "</body>" in content:
            content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        return render_error_page(500, "Chyba", str(e)), 500

@app.route('/gdpr')
@app.route('/privacy')
def redirect_gdpr_soukromi():
    return redirect('/soukromi', code=301)

@app.route('/soukromi')
def stranka_soukromi():
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "soukromi.html")
        if not os.path.exists(path):
            path = os.path.join(os.path.dirname(curr_dir), "soukromi.html")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        if is_admin_bypass_active() and ADMIN_BYPASS_BAR and "</body>" in content:
            content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        return render_error_page(500, "Chyba soukromí", str(e)), 500

@app.route('/robots.txt')
def robots_txt():
    host = request.headers.get('X-Forwarded-Host') or request.host or ''
    base = 'https://mapaidpk.net' if 'mapaidpk' in host.lower() else 'https://datacorebot.koyeb.app'
    content = (
        "User-agent: *\n"
        "Allow: /\n"
        "Allow: /mapa\n"
        "Allow: /jizdni-rad\n"
        "Allow: /historie\n"
        "Allow: /led-panel\n"
        "Allow: /pomoc\n"
        "Allow: /podpora\n"
        "Allow: /soukromi\n"
        "Allow: /download\n"
        "Allow: /stats\n"
        "Allow: /team\n"
        "Allow: /supporters\n"
        "Allow: /provoz\n"
        "Disallow: /api/\n"
        "Disallow: /dashboard/\n"
        "Disallow: /admin\n"
        "Disallow: /mapa_admin\n"
        "Disallow: /debug\n"
        "Disallow: /old/\n\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )
    return Response(content, mimetype="text/plain; charset=utf-8")

@app.route('/.well-known/security.txt')
def security_txt():
    content = (
        "Contact: https://datacorebot.koyeb.app/podpora\n"
        "Contact: discord://user/719896287301992449\n"
        "Preferred-Languages: cs, en\n"
        "Canonical: https://datacorebot.koyeb.app/.well-known/security.txt\n"
        "Policy: https://datacorebot.koyeb.app/soukromi\n"
        "Expires: 2027-12-31T23:59:59.000Z\n"
    )
    return Response(content, mimetype="text/plain; charset=utf-8")

@app.route('/sitemap.xml')
def sitemap_xml():
    host = request.headers.get('X-Forwarded-Host') or request.host or ''
    base = 'https://mapaidpk.net' if 'mapaidpk' in host.lower() else 'https://datacorebot.koyeb.app'
    today = datetime.now(ZoneInfo('Europe/Prague')).strftime('%Y-%m-%d')
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f'  <url><loc>{base}/</loc><lastmod>{today}</lastmod><changefreq>daily</changefreq><priority>1.0</priority></url>\n'
        f'  <url><loc>{base}/download</loc><lastmod>{today}</lastmod><changefreq>weekly</changefreq><priority>0.9</priority></url>\n'
        f'  <url><loc>{base}/mapa</loc><lastmod>{today}</lastmod><changefreq>always</changefreq><priority>0.9</priority></url>\n'
        f'  <url><loc>{base}/stats</loc><lastmod>{today}</lastmod><changefreq>daily</changefreq><priority>0.8</priority></url>\n'
        f'  <url><loc>{base}/team</loc><lastmod>{today}</lastmod><changefreq>monthly</changefreq><priority>0.6</priority></url>\n'
        f'  <url><loc>{base}/supporters</loc><lastmod>{today}</lastmod><changefreq>weekly</changefreq><priority>0.7</priority></url>\n'
        f'  <url><loc>{base}/provoz</loc><lastmod>{today}</lastmod><changefreq>weekly</changefreq><priority>0.8</priority></url>\n'
        f'  <url><loc>{base}/jizdni-rad</loc><lastmod>{today}</lastmod><changefreq>weekly</changefreq><priority>0.8</priority></url>\n'
        f'  <url><loc>{base}/historie</loc><lastmod>{today}</lastmod><changefreq>hourly</changefreq><priority>0.8</priority></url>\n'
        f'  <url><loc>{base}/led-panel</loc><lastmod>{today}</lastmod><changefreq>monthly</changefreq><priority>0.7</priority></url>\n'
        f'  <url><loc>{base}/pomoc</loc><lastmod>{today}</lastmod><changefreq>weekly</changefreq><priority>0.6</priority></url>\n'
        f'  <url><loc>{base}/podpora</loc><lastmod>{today}</lastmod><changefreq>weekly</changefreq><priority>0.6</priority></url>\n'
        f'  <url><loc>{base}/soukromi</loc><lastmod>{today}</lastmod><changefreq>monthly</changefreq><priority>0.5</priority></url>\n'
        '</urlset>'
    )
    return Response(xml, mimetype="application/xml; charset=utf-8")

@app.route('/google94ce5c70ba2b1e7c.html')
def google_verification_exact():
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(curr_dir, "google94ce5c70ba2b1e7c.html")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        return Response(content, mimetype="text/html; charset=utf-8")
    return Response("google-site-verification: google94ce5c70ba2b1e7c.html", mimetype="text/html; charset=utf-8")

@app.route('/overeni')
def stranka_overeni():
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "overeni.html")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        if is_admin_bypass_active() and ADMIN_BYPASS_BAR and "</body>" in content:
            content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        return render_error_page(500, "Chyba ověření", str(e)), 500

@app.route('/launcher-prihlaseni')
@app.route('/Launcher-prihlaseni')
def stranka_launcher_prihlaseni():
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "launcher-prihlaseni.html")
        if not os.path.exists(path):
            path = os.path.join(curr_dir, "overeni.html")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        if is_admin_bypass_active() and ADMIN_BYPASS_BAR and "</body>" in content:
            content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        return render_error_page(500, "Chyba ověření", str(e)), 500

@app.route('/api/jr/featured', methods=['GET'])
def api_jr_featured():
    import jr_api
    count = int(request.args.get('count', 6))
    return jsonify(jr_api.get_featured(count))

@app.route('/api/jr/search', methods=['GET'])
def api_jr_search():
    import jr_api
    q = request.args.get('q', '').strip()
    include_stops = request.args.get('stops', '1') != '0'
    return jsonify(jr_api.search(q, include_stops=include_stops))

@app.route('/api/jr/line', methods=['GET'])
def api_jr_line():
    import jr_api
    line_id = request.args.get('id', '').strip()
    res = jr_api.get_line(line_id)
    if not res:
        return jsonify({"error": "Linka nenalezena"}), 404
    return jsonify(res)

@app.route('/api/jr/trips', methods=['GET'])
def api_jr_trips():
    import jr_api
    line_id = request.args.get('line', '').strip()
    dir_idx = int(request.args.get('dir', 0))
    day = request.args.get('day', 'weekday').strip()
    variant = request.args.get('variant', '').strip() or None
    return jsonify(jr_api.get_trips(line_id, dir_idx, day, variant))

@app.route('/api/notices')
def api_notices():
    notices = []
    # 1. GitHub Build notice (active for 10 minutes after deployment)
    if 'SERVER_START_TIME' in globals() and SERVER_START_TIME:
        elapsed = time.time() - SERVER_START_TIME
        if elapsed < 600:
            notices.append({
                "id": f"build-{int(SERVER_START_TIME)}",
                "type": "build",
                "title": "Probíhá aktualizace",
                "text": "Po nasazení nové verze se ještě načítají některá data. Za okamžik se zobrazení ustálí.",
                "startedAt": SERVER_START_ISO,
                "priority": 100,
                "dismissible": False,
                "target_pages": ["all"]
            })

    # 2. Web announcements from DB settings table
    try:
        db = get_db()
        if db:
            s_data = db.table('settings').select('setting_value').eq('setting_key', 'announcement_data').execute().data
            if s_data and s_data[0].get('setting_value'):
                raw = s_data[0]['setting_value']
                ann = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(ann, list):
                    now_dt = datetime.now()
                    for it in ann:
                        if not it.get("active", True):
                            continue
                        end_t = it.get("endsAt") or it.get("end_time")
                        if end_t:
                            try:
                                if "T" in str(end_t):
                                    dt = datetime.fromisoformat(str(end_t))
                                else:
                                    dt = datetime.strptime(str(end_t).strip(), "%d.%m.%Y %H:%M")
                                if now_dt > dt:
                                    continue
                            except Exception:
                                pass

                        t = it.get("type")
                        if not t:
                            title_lower = (it.get("title") or "").lower()
                            if "předěláv" in title_lower or "rebuild" in title_lower:
                                t = "rebuild"
                            elif "oprava" in title_lower or "výpadek" in title_lower or "chyb" in title_lower:
                                t = "warning"
                            elif "údržb" in title_lower:
                                t = "maintenance"
                            else:
                                t = "info"

                        link_obj = None
                        has_link = it.get("has_link", True)
                        if has_link:
                            l_url = it.get("link_url") or (it.get("link", {}).get("url") if isinstance(it.get("link"), dict) else "")
                            if l_url and str(l_url).strip():
                                l_lbl = it.get("link_label") or (it.get("link", {}).get("label") if isinstance(it.get("link"), dict) else "Zjistit více")
                                link_obj = {"url": str(l_url).strip(), "label": str(l_lbl).strip() if l_lbl else "Zjistit více"}

                        freq = it.get("frequency") or it.get("freq") or "always"
                        beh = it.get("dismiss_behavior")
                        if not beh:
                            beh = "close_btn" if it.get("dismissible", True) else "permanent"
                        dismissible = (beh in ("close_btn", "both"))

                        t_pages = it.get("target_pages")
                        if not t_pages:
                            urls_val = it.get("urls")
                            if urls_val and str(urls_val).strip() not in ("/", ""):
                                t_pages = [u.strip() for u in str(urls_val).split(",") if u.strip()]
                            else:
                                t_pages = ["all"]
                        elif isinstance(t_pages, str):
                            t_pages = [u.strip() for u in t_pages.split(",") if u.strip()]

                        notices.append({
                            "id": str(it.get("id")),
                            "type": t,
                            "title": it.get("title", ""),
                            "text": it.get("text", ""),
                            "tag": it.get("tag", ""),
                            "link": link_obj,
                            "priority": int(it.get("priority", 10)),
                            "frequency": freq,
                            "dismiss_behavior": beh,
                            "dismissible": dismissible,
                            "auto_hide_seconds": 10 if beh in ("auto_10s", "both") else None,
                            "version": int(it.get("version", 1)),
                            "progress": it.get("progress"),
                            "startsAt": it.get("startsAt") or it.get("start_time") or None,
                            "endsAt": it.get("endsAt") or it.get("end_time") or None,
                            "target_pages": t_pages
                        })
    except Exception as e:
        print(f"[API NOTICES ERROR] {e}", flush=True)

    return jsonify({"notices": notices})

@app.route('/led-panel')
def stranka_led_panel():
    from led_panel_html import HTML_LED_PANEL
    return Response(HTML_LED_PANEL, mimetype="text/html; charset=utf-8")

@app.route('/led-panel/app')
def stranka_led_panel_app():
    from led_panel_html import HTML_LED_PANEL
    return Response(HTML_LED_PANEL, mimetype="text/html; charset=utf-8")

@app.route('/led-panel/view')
def stranka_led_panel_view():
    from led_panel_view import HTML_LED_PANEL_VIEW
    return Response(HTML_LED_PANEL_VIEW, mimetype="text/html; charset=utf-8")


# ═══════════════════════════════════════════════════════════════════════════════
# STARÝ WEB (URL: https://datacorebot.koyeb.app/old/"názvy slidů") - POUZE PRO PŘIHLÁŠENÉ ADMINY
# ═══════════════════════════════════════════════════════════════════════════════

def _require_admin_for_old():
    check_persistent_admin_session()
    if not session.get('logged_in') and not is_admin_bypass_active():
        return redirect('/', code=302)
    return None

@app.route('/old')
@app.route('/old/')
def old_home():
    g = _require_admin_for_old()
    if g: return g
    return render_public(HTML_HOME)

@app.route('/old/download')
def old_download_home():
    g = _require_admin_for_old()
    if g: return g
    return render_public(HTML_DOWNLOADS_MAIN)

@app.route('/old/team')
def old_team():
    g = _require_admin_for_old()
    if g: return g
    try: team_members = get_db().table("team").select("*").execute().data or [] if get_db() else []
    except: team_members = []
    return render_public(HTML_TEAM, team=team_members)

@app.route('/old/supporters')
def old_supporters():
    g = _require_admin_for_old()
    if g: return g
    support_data = []
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        ensure_d1_supporters_table(d1)
        data = d1.execute("SELECT id, name, discord_nick, amount, message, created_at, norm_val, tier FROM supporters WHERE status IN ('completed', 'active') ORDER BY id DESC") or []
        support_data = process_supporters(data)
    except Exception:
        support_data = _get_fallback_supporters()
    return render_public(HTML_SUPPORTERS, supporters=support_data)

@app.route('/old/provoz-idpk')
def old_provoz_idpk():
    """Rozcestník Provoz IDPK — Interaktivní mapa & Databáze autobusů"""
    g = _require_admin_for_old()
    if g: return g
    return render_public(HTML_PROVOZ_IDPK)

@app.route('/old/jizdni-rad')
def old_jizdni_rad():
    """Veřejný jízdní řád IDPK z GTFS dat"""
    g = _require_admin_for_old()
    if g: return g
    from jizdni_rad import HTML_JIZDNI_RAD
    return HTML_JIZDNI_RAD

@app.route('/old/led-panel')
def old_led_panel_landing():
    g = _require_admin_for_old()
    if g: return g
    from led_panel_html import HTML_LED_PANEL
    return HTML_LED_PANEL

@app.route('/old/led-panel/app')
def old_led_panel_app():
    g = _require_admin_for_old()
    if g: return g
    from led_panel_html import HTML_LED_PANEL
    return HTML_LED_PANEL

@app.route('/old/led-panel/view')
def old_led_panel_view():
    g = _require_admin_for_old()
    if g: return g
    from led_panel_view import HTML_LED_PANEL_VIEW
    return HTML_LED_PANEL_VIEW


# ═══════════════════════════════════════════════════════════════════════════════
# GTFS API
# ═══════════════════════════════════════════════════════════════════════════════

@app.route('/api/gtfs-info')
def api_gtfs_info():
    """Vrátí info o aktuální verzi GTFS dat (verze, platnost)"""
    try:
        db = get_db()
        if not db:
            return jsonify({"error": "DB nedostupná"}), 503
        data = db.table("gtfs_feed_versions").select("version_tag,created_at,stop_count,route_count,trip_count").order("id", desc=True).limit(1).execute().data
        if data:
            return jsonify(data[0])
        return jsonify({"version_tag": "neznámá"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/gtfs-db-url')
def api_gtfs_db_url():
    """Proxy the GTFS DB download to avoid CORS issues"""
    import urllib.request
    from flask import Response
    try:
        url = 'https://github.com/marek-1cz/DataCoreBot/releases/latest/download/gtfs_stops_idpk.db'
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        response = urllib.request.urlopen(req)
        
        def generate():
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                yield chunk
                
        return Response(generate(), content_type=response.headers.get('content-type', 'application/octet-stream'))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/gtfs-line-updates')
def api_gtfs_line_updates():
    """Vrátí seznam posledně změněných IDPK linek"""
    try:
        db = get_db()
        if not db:
            return jsonify([]), 503
        data = db.table("gtfs_line_updates").select("route_id,hash,last_updated_at").order("last_updated_at", desc=True).limit(50).execute().data
        return jsonify(data or [])
    except Exception as e:
        return jsonify([]), 500


# /mapa je zpracovávána blueprintem z interaktivnimapa.py (mapa_bp)

@app.route('/old/stats', methods=['GET'])
def public_stats():
    db = get_db()
    if not db:
        flash("Databáze není dostupná.", "error")
        return redirect('/old')
    search_query = request.args.get('q', '').strip()
    searched_user = None
    all_users = db.table("users").select("*").execute().data or []
    if search_query:
        for u in all_users:
            if str(u.get('discord_id')) == search_query or str(u.get('nick', '')).lower() == search_query.lower():
                searched_user = u; break
        if not searched_user: flash(f"Hráč s ID '{search_query}' nebyl nalezen.", "warning")
    versions = db.table("software_versions").select("*").eq("is_active", True).order("id", desc=True).execute().data or []
    user_ver = next((v['version_name'] for v in versions if v['target_role'] == 'User'), "Žádná")
    bt_ver = next((v['version_name'] for v in versions if v['target_role'] == 'BT'), "Žádná")
    activated_users = len([u for u in all_users if u.get('hwid') and str(u.get('hwid')) not in ['None', '']])
    total_time_mins = 0; total_launches = 0
    for u in all_users:
        try:
            t = u.get('total_time')
            if t: total_time_mins += int(t)
        except: pass
        try:
            l = u.get('launch_count')
            if l: total_launches += int(l)
        except: pass
    total_hours = total_time_mins // 60
    today_str = get_prague_time().strftime("%d.%m.%Y")
    sessions_today = db.table("app_sessions").select("discord_id, start_time, end_time").like("start_time", f"{today_str}%").execute().data or []
    today_user_mins = {}
    today_user_launches = {}
    today_mins = 0
    for s in sessions_today:
        try:
            st_str = s.get('start_time'); et_str = s.get('end_time')
            did = s.get('discord_id')
            if did and did != 'None':
                today_user_launches[did] = today_user_launches.get(did, 0) + 1
            if st_str and et_str:
                fmt_st = "%d.%m.%Y %H:%M:%S" if st_str.count(':') == 2 else "%d.%m.%Y %H:%M"
                fmt_et = "%d.%m.%Y %H:%M:%S" if et_str.count(':') == 2 else "%d.%m.%Y %H:%M"
                st = datetime.strptime(st_str, fmt_st); et = datetime.strptime(et_str, fmt_et)
                diff = int((et - st).total_seconds() / 60)
                if diff > 0: 
                    today_mins += diff
                    if did and did != 'None':
                        today_user_mins[did] = today_user_mins.get(did, 0) + diff
        except: pass
    today_hours = today_mins // 60; today_rem_mins = today_mins % 60
    today_time_str = f"{today_hours}h {today_rem_mins}m" if today_hours > 0 else f"{today_rem_mins}m"
    
    top_today_time_id = max(today_user_mins, key=today_user_mins.get) if today_user_mins else None
    top_today_time_nick = "Neznámý"
    top_today_time_val = today_user_mins.get(top_today_time_id, 0) if top_today_time_id else 0
    if top_today_time_id:
        for u in all_users:
            if str(u.get('discord_id')) == str(top_today_time_id): top_today_time_nick = _best_nick(u); break
            
    top_today_launch_id = max(today_user_launches, key=today_user_launches.get) if today_user_launches else None
    top_today_launch_nick = "Neznámý"
    top_today_launch_val = today_user_launches.get(top_today_launch_id, 0) if top_today_launch_id else 0
    if top_today_launch_id:
        for u in all_users:
            if str(u.get('discord_id')) == str(top_today_launch_id): top_today_launch_nick = _best_nick(u); break

    month_str = get_prague_time().strftime(".%m.%Y")
    sessions_month = db.table("app_sessions").select("start_time, end_time").like("start_time", f"%{month_str}%").execute().data or []
    month_mins = 0
    for s in sessions_month:
        try:
            st_str = s.get('start_time'); et_str = s.get('end_time')
            if st_str and et_str:
                fmt_st = "%d.%m.%Y %H:%M:%S" if st_str.count(':') == 2 else "%d.%m.%Y %H:%M"
                fmt_et = "%d.%m.%Y %H:%M:%S" if et_str.count(':') == 2 else "%d.%m.%Y %H:%M"
                st = datetime.strptime(st_str, fmt_st); et = datetime.strptime(et_str, fmt_et)
                diff = int((et - st).total_seconds() / 60)
                if diff > 0: month_mins += diff
        except: pass
    month_hours = month_mins // 60; month_rem_mins = month_mins % 60
    month_time_str = f"{month_hours}h {month_rem_mins}m" if month_hours > 0 else f"{month_rem_mins}m"

    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        ensure_d1_supporters_table(d1)
        supporters_data = d1.execute("SELECT id FROM supporters WHERE status IN ('completed', 'active')") or []
    except Exception:
        supporters_data = []
    total_supporters = len(supporters_data)
    valid_time_users = [u for u in all_users if int(u.get('total_time') or 0) > 0]
    top_time_users = sorted(valid_time_users, key=lambda x: int(x.get('total_time') or 0), reverse=True)[:5]
    valid_launch_users = [u for u in all_users if int(u.get('launch_count') or 0) > 0]
    top_launches = sorted(valid_launch_users, key=lambda x: int(x.get('launch_count') or 0), reverse=True)[:5]
    try:
        top_lines = db.table("stats_lines").select("*").order("play_count", desc=True).limit(10).execute().data or []
        top_stops = db.table("stats_stops").select("*").order("announce_count", desc=True).limit(10).execute().data or []
        all_lines = db.table("stats_lines").select("*").order("play_count", desc=True).execute().data or []
        all_stops = db.table("stats_stops").select("*").order("announce_count", desc=True).execute().data or []
        
        total_lines_driven = sum(int(l.get('play_count') or 0) for l in all_lines)
        total_stops_announced = sum(int(s.get('announce_count') or 0) for s in all_stops)
        
        user_lines_data = db.table("user_stats_lines").select("discord_id, play_count").execute().data or []
        player_line_counts = {}
        for ul in user_lines_data:
            did = ul.get('discord_id')
            if did and did != 'None':
                player_line_counts[did] = player_line_counts.get(did, 0) + int(ul.get('play_count') or 0)
        
        user_stops_data = db.table("user_stats_stops").select("discord_id, announce_count").execute().data or []
        player_stop_counts = {}
        for us in user_stops_data:
            did = us.get('discord_id')
            if did and did != 'None':
                player_stop_counts[did] = player_stop_counts.get(did, 0) + int(us.get('announce_count') or 0)
                
        def get_nick(did):
            for u in all_users:
                if str(u.get('discord_id')) == str(did): return _best_nick(u)
            return "Neznámý"

        top_5_lines_users = [{"nick": get_nick(did), "count": count} for did, count in sorted(player_line_counts.items(), key=lambda x: x[1], reverse=True)[:5]]
        top_5_stops_users = [{"nick": get_nick(did), "count": count} for did, count in sorted(player_stop_counts.items(), key=lambda x: x[1], reverse=True)[:5]]
        
        top_player_id = max(player_line_counts, key=player_line_counts.get) if player_line_counts else None
        top_player_lines = player_line_counts.get(top_player_id, 0) if top_player_id else 0
        top_player_nick = get_nick(top_player_id) if top_player_id else "Neznámý"
    except:
        top_lines = top_stops = all_lines = all_stops = []
        total_lines_driven = 0
        total_stops_announced = 0
        top_5_lines_users = []
        top_5_stops_users = []
        top_player_nick = "Neznámý"
        top_player_lines = 0
        
    searched_user_lines = []; searched_user_stops = []; all_searched_user_lines = []; all_searched_user_stops = []
    if searched_user:
        d_id = searched_user.get('discord_id')
        try:
            all_searched_user_lines = db.table("user_stats_lines").select("*").eq("discord_id", d_id).order("play_count", desc=True).execute().data or []
            all_searched_user_stops = db.table("user_stats_stops").select("*").eq("discord_id", d_id).order("announce_count", desc=True).execute().data or []
            searched_user_lines = all_searched_user_lines[:5]; searched_user_stops = all_searched_user_stops[:5]
        except: pass
    return render_public(HTML_PUBLIC_STATS, user_ver=user_ver, bt_ver=bt_ver, activated_users=activated_users, total_supporters=total_supporters, today_time_str=today_time_str, total_hours=total_hours, total_launches=total_launches, top_time=top_time_users, top_launches=top_launches, top_lines=top_lines, top_stops=top_stops, all_lines=all_lines, all_stops=all_stops, searched_user=searched_user, searched_user_lines=searched_user_lines, searched_user_stops=searched_user_stops, all_searched_user_lines=all_searched_user_lines, all_searched_user_stops=all_searched_user_stops, month_time_str=month_time_str, total_lines_driven=total_lines_driven, total_stops_announced=total_stops_announced, top_player_nick=top_player_nick, top_player_lines=top_player_lines, top_5_lines_users=top_5_lines_users, top_5_stops_users=top_5_stops_users, top_today_time_nick=top_today_time_nick, top_today_time_val=top_today_time_val, top_today_launch_nick=top_today_launch_nick, top_today_launch_val=top_today_launch_val)

@app.route('/old/<path:subpath>')
def old_catchall(subpath):
    g = _require_admin_for_old()
    if g: return g
    return redirect('/old', code=302)

@app.route('/api/supporters', methods=['GET', 'OPTIONS'])
def api_supporters():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    now = time.time()
    if _SUPPORTERS_CACHE["data"] and (now - _SUPPORTERS_CACHE["ts"] < 300):
        return _cors_jsonify({"supporters": _SUPPORTERS_CACHE["data"]})
    try:
        data = []
        if not EGRESS_SAVE_MODE:
            try:
                from cloudflare_d1 import get_d1_client
                d1 = get_d1_client()
                ensure_d1_supporters_table(d1)
                data = d1.execute("SELECT name, amount, message, created_at FROM supporters WHERE status IN ('completed', 'active') ORDER BY id DESC") or []
            except Exception as e_d1s:
                print(f"[api_supporters D1 err] {e_d1s}", flush=True)
        if not data:
            db = get_db()
            if db and not EGRESS_SAVE_MODE:
                try:
                    data = db.table("supporters").select("name, amount, message, created_at").in_("status", ["completed", "active"]).execute().data or []
                except Exception:
                    pass
        if data:
            support_data = process_supporters(data)
            _SUPPORTERS_CACHE["ts"] = now
            _SUPPORTERS_CACHE["data"] = support_data
            try:
                with open(_SUPPORTERS_BACKUP_FILE, "w", encoding="utf-8") as f:
                    json.dump(support_data, f, ensure_ascii=False, indent=2)
            except Exception: pass
            return _cors_jsonify({"supporters": support_data})
    except Exception:
        pass

    fallback = _get_fallback_supporters()
    if fallback:
        _SUPPORTERS_CACHE["ts"] = now
        _SUPPORTERS_CACHE["data"] = fallback
        return _cors_jsonify({"supporters": fallback})
    return _cors_jsonify({"supporters": []})

@app.route('/claim', methods=['GET', 'POST'])
def claim_role():
    if request.method == 'POST':
        bmac_name = request.form.get('bmac_name', '').strip()
        discord_nick = request.form.get('discord_nick', '').strip()
        try:
            from cloudflare_d1 import get_d1_client
            d1 = get_d1_client()
            ensure_d1_supporters_table(d1)
            all_records = d1.execute("SELECT * FROM supporters WHERE LOWER(name) = LOWER(?)", [bmac_name]) or []
            if any(r.get('status') in ('completed', 'active') for r in all_records):
                flash('Chyba: Platba pod tímto jménem již byla spárována!', 'error')
                return redirect(url_for('claim_role'))
            valid_records = []
            now = get_prague_time().replace(tzinfo=None)
            for r in all_records:
                if r.get('status') == 'pending': valid_records.append(r)
                elif r.get('status') == 'manual_review':
                    try:
                        c_time = datetime.strptime(r.get('created_at', ''), "%d.%m.%Y %H:%M")
                        if (now - c_time).total_seconds() <= 86400: valid_records.append(r)
                    except: valid_records.append(r)
            if valid_records:
                record = valid_records[0]
                discord_roles, db_role_string = calculate_roles_for_supporter(record.get('amount', '0'))
                if user_exists_sync(discord_nick):
                    if bot.loop and bot.loop.is_running() and bot.is_ready():
                        asyncio.run_coroutine_threadsafe(assign_supporter_role(discord_nick, discord_roles), bot.loop)
                        asyncio.run_coroutine_threadsafe(announce_new_supporter(discord_nick, record.get('amount', '0'), record.get('message', ''), discord_roles), bot.loop)
                    d1.execute("UPDATE supporters SET status = 'completed', discord_nick = ?, sys_note = 'Spárováno včas' WHERE id = ?", [discord_nick, record['id']])
                    _invalidate_supporters_cache()
                    flash('Úspěch! Role přidělena.', 'success')
                else:
                    d1.execute("UPDATE supporters SET status = 'manual_review', discord_nick = ?, sys_note = 'Účet nenalezen.' WHERE id = ?", [discord_nick, record['id']])
                    flash('Discord účet nenalezen! Odesláno administrátorovi.', 'warning')
            else:
                d1.execute(
                    "INSERT INTO supporters (name, discord_nick, amount, norm_val, message, tier, sys_note, status, created_at) VALUES (?, ?, 'Neznámá', 0, '', 1, 'Nezaznamenáno z BMAC.', 'manual_review', ?)",
                    [bmac_name, discord_nick, get_prague_time().strftime("%d.%m.%Y %H:%M")]
                )
                flash('Platba nebyla nalezena. Žádost byla odeslána administrátorovi k ruční kontrole – po ověření platby obdržíte role a výsledek vám přijde do DM na Discordu.', 'warning')
            return redirect(url_for('claim_role'))
        except Exception as e:
            from cloudflare_d1 import D1BudgetExceeded
            if isinstance(e, D1BudgetExceeded):
                flash(f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže zpracovat žádost. Zkuste to prosím později.", "error")
            else:
                flash(f"Chyba: {e}", "error")
            return redirect(url_for('claim_role'))
    prefill_discord = ""
    try:
        cookie_tok = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
        if cookie_tok:
            u = get_cached_session_user(cookie_tok)
            if u:
                prefill_discord = str(u.get("nick") or u.get("discord_id") or "")
    except Exception:
        pass
    try:
        claim_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claim.html")
        with open(claim_path, "r", encoding="utf-8") as f_cl:
            return render_template_string(f_cl.read(), prefill_discord=prefill_discord)
    except Exception:
        return render_public(HTML_CLAIM)

@app.route('/webhook/bmac', methods=['POST', 'OPTIONS'])
def bmac_webhook():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    _bmac_verified = False
    if BMAC_WEBHOOK_SECRET:
        sig_header = (request.headers.get('X-Signature-Sha256') or '').strip()
        hex_digest = _hmac.new(BMAC_WEBHOOK_SECRET.encode(), request.data, _hashlib.sha256).hexdigest()
        if not (_hmac.compare_digest(hex_digest, sig_header) or _hmac.compare_digest('sha256=' + hex_digest, sig_header)):
            print(f"[BMAC WEBHOOK] Neplatný podpis X-Signature-Sha256 (len={len(sig_header)})", flush=True)
            return jsonify({'status': 'error', 'message': 'Invalid signature'}), 401
        _bmac_verified = True
    else:
        print("[SECURITY] VAROVÁNÍ: BMAC_WEBHOOK_SECRET není nastaven – podpora bude uložena ke schválení v dashboardu.", flush=True)
    try:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({'status': 'error', 'message': 'Invalid payload'}), 400
        data = payload.get('data', payload)
        if not isinstance(data, dict):
            data = {}
        name = str(data.get('supporter_name') or data.get('payer_name') or data.get('name') or 'Anonymní dárce').strip()
        message = str(data.get('support_note') or data.get('note') or data.get('message') or '').strip()
        amount_val = data.get('amount') if data.get('amount') is not None else (data.get('support_coffees') or 1)
        currency = str(data.get('currency') or 'CZK').strip().upper()
        amount_str = f"{amount_val} {currency}"
        norm_val, tier = _compute_supporter_norm_tier(amount_str)
        discord_roles, db_role_string = calculate_roles_for_supporter(amount_str)

        discord_identifier = None
        id_match = re.search(r'\b\d{17,19}\b', message)
        if id_match:
            discord_identifier = id_match.group(0)
        else:
            nick_match = re.search(r'(?i)(?:discord|dc|nick)[\s:]+([a-zA-Z0-9_.-]+)', message)
            if nick_match:
                discord_identifier = nick_match.group(1).strip()
            else:
                at_match = re.search(r'@([a-zA-Z0-9_.-]{2,32})', message)
                if at_match and user_exists_sync(at_match.group(1).strip()):
                    discord_identifier = at_match.group(1).strip()
        if not discord_identifier and name and name != 'Anonymní dárce' and user_exists_sync(name):
            discord_identifier = name

        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        ensure_d1_supporters_table(d1)
        status = 'manual_review'
        sys_note = "Čeká na ruční schválení v dashboardu."
        if discord_identifier and user_exists_sync(discord_identifier):
            if _bmac_verified:
                status = 'completed'
                sys_note = "Automaticky spárováno."
            else:
                status = 'manual_review'
                sys_note = "Účet nalezen na Discordu (BMAC secret nenastaven – klikněte na ✓)."
        elif discord_identifier:
            sys_note = f"Uživatel '{discord_identifier}' zatím nenalezen na Discordu."

        d1.execute(
            "INSERT INTO supporters (name, discord_nick, amount, norm_val, message, tier, status, sys_note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [name, discord_identifier or name, amount_str, norm_val, message, tier, status, sys_note, get_prague_time().strftime("%d.%m.%Y %H:%M")]
        )
        _invalidate_supporters_cache()
        send_log("🍕 Nová platba zaznamenána!", f"Uživatel **{name}** poslal **{amount_str}**.\nDiscord: `{discord_identifier or 'nezadáno'}`\nStatus: `{status}`\nZpráva: {message or '—'}", 0xF4CC17)
        if status == 'completed' and bot.loop and bot.loop.is_running() and bot.is_ready():
            asyncio.run_coroutine_threadsafe(assign_supporter_role(discord_identifier, discord_roles), bot.loop)
            asyncio.run_coroutine_threadsafe(announce_new_supporter(discord_identifier, amount_str, message, discord_roles), bot.loop)
        return jsonify({"status": "success"}), 200
    except Exception as e:
        print(f"[BMAC WEBHOOK ERR] {e}", flush=True)
        return jsonify({"status": "error", "message": str(e)}), 400

@app.route('/download/<token>')
def secure_download(token):
    db = get_db()
    if not db: return "Chyba databáze."
    try:
        resp = db.table("users").select("*").eq("download_token", token).execute()
        if not resp.data: return render_public("<div style='text-align: center; padding: 50px;'><h2 style='color: var(--danger);'>Neplatný odkaz, nebo již vypršel!</h2></div>")
        user = resp.data[0]
        if user.get("is_banned") or user.get("is_deleted"): return render_public("<div style='text-align: center; padding: 50px;'><h2 style='color: var(--danger);'>Přístup zamítnut</h2></div>")
        version_id = str(request.args.get('v') or '').strip()
        if not version_id.isdigit():
            return render_public("<div style='text-align: center; padding: 50px;'><h2 style='color: var(--warning);'>Neplatná verze</h2></div>")
        v_resp = db.table("software_versions").select("*").eq("id", int(version_id)).execute()
        if not v_resp.data: return render_public("<div style='text-align: center; padding: 50px;'><h2 style='color: var(--warning);'>Chyba verze</h2></div>")
        v_data = v_resp.data[0]
        safe_nick = _html.escape(str(user.get('nick', '')), quote=True)
        safe_vname = _html.escape(str(v_data.get('version_name', '')), quote=True)
        from urllib.parse import quote as _uquote
        safe_tok_url = _uquote(str(token), safe='')
        safe_vid_url = int(version_id)
        html = f"""<div style="background-color: var(--bg-panel); padding: 40px; border-radius: 10px; text-align: center; max-width: 600px; margin: 0 auto; border-top: 4px solid var(--success);">
            <h2 style="color: var(--success); margin-top: 0;"><i class="fas fa-check-circle"></i> Ověření úspěšné</h2>
            <p style="color: var(--text-muted); font-size: 14px; margin-bottom: 30px;">Přihlášen jako: <strong>{safe_nick}</strong></p>
            <div style="background-color: var(--bg-dark); padding: 20px; border-radius: 8px; margin-bottom: 30px; border: 1px solid #334155;">
                <h3 style="margin: 0 0 10px 0; color: var(--blue-main);">Projekt OIS IDPK</h3>
                <p style="margin: 0; color: var(--text-main);">Instalátor: <strong>{safe_vname}</strong></p>
            </div>
            <div id="download-area">
                <a href="#" onclick="startDownload()" class="btn btn-success" style="font-size: 18px; padding: 15px 30px; display: inline-block;" id="dl-btn">
                    <i class="fas fa-download"></i> Stáhnout Soubor
                </a>
            </div>
            <div id="loading-area" style="display: none;"><p style="color: var(--text-main); font-weight: bold;">Zahajuji stahování...</p></div>
            <div id="success-area" style="display: none; margin-top: 20px;"><h3 style="color: var(--success); margin-top: 0;"><i class="fas fa-check"></i> Úspěšně zahájeno</h3><p style="color: var(--text-main); font-size: 14px;">Nezapomeňte soubor rozbalit pomocí <b>7-ZIP</b> nebo <b>WinRAR</b>.</p></div>
            <div id="error-area" style="display: none; margin-top: 20px;"><h3 style="color: var(--danger);">Chyba</h3><p id="error-msg" style="color: var(--danger);"></p></div>
            <script>
            async function startDownload() {{
                document.getElementById('download-area').style.display='none';
                document.getElementById('loading-area').style.display='block';
                try {{
                    let response = await fetch("/api/pre_download/{safe_tok_url}?v={safe_vid_url}");
                    let data = await response.json();
                    if (data.status === 'ok') {{
                        window.location.href = "/api/stream_download/{safe_tok_url}?v={safe_vid_url}";
                        setTimeout(() => {{ document.getElementById('loading-area').style.display='none'; document.getElementById('success-area').style.display='block'; }}, 2000);
                    }} else {{
                        document.getElementById('loading-area').style.display='none';
                        document.getElementById('error-area').style.display='block';
                        document.getElementById('error-msg').innerText = data.message || "Neznámá chyba.";
                    }}
                }} catch(e) {{
                    document.getElementById('loading-area').style.display='none';
                    document.getElementById('error-area').style.display='block';
                    document.getElementById('error-msg').innerText = "Chyba připojení k serveru.";
                }}
            }}
            </script>
        </div>"""
        return render_public(html)
    except: return "Systémová chyba."

@app.route('/api/pre_download/<token>')
def api_pre_download(token):
    db = get_db()
    if not db: return jsonify({"status": "error", "message": "Chyba databáze."})
    resp = db.table("users").select("*").eq("download_token", token).execute()
    if not resp.data: return jsonify({"status": "error", "message": "Neplatný nebo vypršelý odkaz."})
    user = resp.data[0]
    if user.get("is_banned") or user.get("is_deleted"): return jsonify({"status": "error", "message": "Přístup zamítnut."})
    version_id = request.args.get('v')
    v_resp = db.table("software_versions").select("*").eq("id", version_id).execute()
    if not v_resp.data: return jsonify({"status": "error", "message": "Tato verze již není k dispozici."})
    now_prague = get_prague_time()
    last_log = db.table("download_logs").select("*").eq("discord_id", user['discord_id']).order("id", desc=True).limit(1).execute().data
    if last_log:
        try:
            time_str = last_log[0]['downloaded_at']
            if time_str.count(':') == 2: last_dt = datetime.strptime(time_str, "%d.%m.%Y %H:%M:%S")
            else: last_dt = datetime.strptime(time_str, "%d.%m.%Y %H:%M")
            if (now_prague - last_dt).total_seconds() < 30: return jsonify({"status": "error", "message": "Počkejte 30 vteřin před dalším stažením."})
        except: pass
    return jsonify({"status": "ok"})

@app.route('/api/stream_download/<token>')
def api_stream_download(token):
    db = get_db()
    if not db or not token: return "Chyba databáze.", 500
    resp = db.table("users").select("*").eq("download_token", token).execute()
    if not resp.data: return "Neplatný odkaz.", 404
    user = resp.data[0]
    if user.get("is_banned") or user.get("is_deleted"):
        return "Přístup zamítnut.", 403
    version_id = str(request.args.get('v') or '').strip()
    if not version_id.isdigit():
        return "Neplatná verze.", 400
    v_resp = db.table("software_versions").select("*").eq("id", int(version_id)).execute()
    if not v_resp.data: return "Verze nenalezena.", 404
    v_data = v_resp.data[0]
    if not v_data.get('is_active', True):
        return "Tato verze není aktivní.", 403
    can_dl = v_data.get('can_download', 1)
    if str(can_dl).lower() in ('0', 'false', 'none', ''):
        return "Stahování této verze je zakázáno.", 403
    ROLE_HIERARCHY = {'User': 1, 'BT': 2, 'DEV': 3, 'SA': 4}
    u_role = normalize_role_string(user.get('role') or 'User')
    t_role = normalize_role_string(v_data.get('target_role') or 'User')
    if ROLE_HIERARCHY.get(u_role, 1) < ROLE_HIERARCHY.get(t_role, 1) and u_role not in ('SA', 'DEV'):
        return "Nemáte oprávnění ke stažení této verze.", 403
    if user.get("id") is not None:
        db.table("users").update({"download_token": ""}).eq("id", user["id"]).execute()
    elif user.get("discord_id") and user.get("discord_id") != "čeká na odpověd":
        db.table("users").update({"download_token": ""}).eq("discord_id", user["discord_id"]).execute()
    dl_ident = user.get('discord_id') if (user.get('discord_id') and user.get('discord_id') != "čeká na odpověd") else f"email-{user.get('id')}"
    try: db.table("download_logs").insert({"discord_id": dl_ident, "version_name": v_data['version_name'], "downloaded_at": get_prague_time().strftime("%d.%m.%Y %H:%M:%S")}).execute()
    except: pass
    return stream_proxy_file(v_data['file_url'], v_data['version_name'], dl_ident, user.get('nick', 'Neznámý'))

@app.route('/api/status', methods=['GET', 'OPTIONS'], strict_slashes=False)
def api_status():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    try:
        db = get_db()
        set_resp = db.table("settings").select("setting_value").eq("setting_key", "software_enabled").execute()
        if set_resp.data and str(set_resp.data[0].get('setting_value', 'True')).lower() == 'false':
            return _cors_jsonify({"status": "disabled", "message": "OMLOUVÁME SE, SOFTWARE JE NYNÍ GLOBÁLNĚ VYPNUT."})
    except: pass
    return _cors_jsonify({"status": "enabled"})

@app.route('/api/app_login', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_app_login():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    data = request.get_json(silent=True) or {}
    if not data: return _cors_jsonify({"status": "error", "message": "Chybí data."})
    identifier = str(data.get("identifier", "")).strip()
    req_hwid = str(data.get("hwid", ""))
    app_version = str(data.get("app_version", ""))
    db = get_db()
    try:
        try:
            if db:
                set_resp = db.table("settings").select("setting_value").eq("setting_key", "software_enabled").execute()
                if set_resp.data and str(set_resp.data[0].get('setting_value', 'True')).lower() == 'false':
                    return _cors_jsonify({"status": "error", "message": "SOFTWARE JE NYNÍ VYPNUT."})
        except Exception:
            pass

        client_ip = _get_client_ip()
        
        user = None
        if db:
            try:
                if identifier.isdigit():
                    if len(identifier) < 10:
                        user_resp = db.table("users").select("*").or_(f"discord_id.eq.{identifier},app_id.eq.{int(identifier)}").execute()
                    else:
                        user_resp = db.table("users").select("*").eq("discord_id", identifier).execute()
                else:
                    user_resp = db.table("users").select("*").eq("nick", identifier).execute()
                if user_resp and user_resp.data:
                    user = user_resp.data[0]
            except Exception as dbe:
                print(f"[AUTH FALLBACK] Supabase fetch failed in app_login: {dbe}", flush=True)

        if not user:
            for u in _get_fallback_users():
                if identifier.isdigit():
                    if str(u.get("discord_id")) == identifier or str(u.get("app_id")) == identifier:
                        user = u
                        break
                else:
                    if str(u.get("nick", "")).lower() == identifier.lower():
                        user = u
                        break

        if not user and hasattr(bot, 'is_ready') and bot.is_ready():
            for guild in bot.guilds:
                if identifier.isdigit():
                    m = guild.get_member(int(identifier))
                else:
                    m = discord.utils.find(lambda x: x.name.lower() == identifier.lower() or (getattr(x, 'global_name', None) and x.global_name.lower() == identifier.lower()) or (getattr(x, 'display_name', None) and x.display_name.lower() == identifier.lower()), guild.members)
                if m:
                    d_id_str = str(m.id)
                    if db:
                        try:
                            ex_res = db.table("users").select("*").eq("discord_id", d_id_str).execute().data
                            if ex_res:
                                user = ex_res[0]
                        except Exception: pass
                    if not user:
                        d_nick = getattr(m, 'display_name', '') or getattr(m, 'global_name', '') or m.name or f"Uživatel {d_id_str[-4:]}"
                        ok_cr, cr_u, _ = ensure_user_in_db(discord_id=d_id_str, nick=d_nick)
                        if ok_cr and cr_u:
                            user = cr_u
                        else:
                            user = {
                                "discord_id": d_id_str,
                                "nick": d_nick,
                                "role": "User"
                            }
                    else:
                        u_nick = str(user.get("nick") or "").strip()
                        if not u_nick or u_nick == "Uživatel" or u_nick.isdigit() or u_nick == str(user.get("discord_id")):
                            d_nick = getattr(m, 'display_name', '') or getattr(m, 'global_name', '') or m.name
                            if d_nick:
                                user["nick"] = d_nick
                                try:
                                    if db: db.table("users").update({"nick": d_nick}).eq("discord_id", d_id_str).execute()
                                except Exception: pass
                                _save_user_to_backup(user)
                    break

        if not user:
            suggestions = []
            seen = set()
            id_low = identifier.lower().strip()
            if hasattr(bot, 'is_ready') and bot.is_ready():
                for guild in bot.guilds:
                    for m in guild.members:
                        if m.bot: continue
                        mid = str(m.id)
                        if mid in seen: continue
                        m_name = (m.name or "").lower()
                        m_disp = (getattr(m, 'display_name', '') or "").lower()
                        m_glob = (getattr(m, 'global_name', '') or "").lower()
                        if (id_low in m_name or id_low in m_disp or id_low in m_glob or
                            (len(id_low) >= 3 and (m_name.startswith(id_low) or m_disp.startswith(id_low)))):
                            seen.add(mid)
                            suggestions.append({
                                "discord_id": mid,
                                "nick": getattr(m, 'display_name', '') or m.name,
                                "username": m.name
                            })
                            if len(suggestions) >= 4: break
                    if len(suggestions) >= 4: break

            if len(suggestions) < 4:
                for u in _get_fallback_users():
                    uid = str(u.get("discord_id") or "")
                    if not uid or uid in seen or uid == "čeká na odpověd": continue
                    unick = str(u.get("nick") or "")
                    if id_low in unick.lower():
                        seen.add(uid)
                        suggestions.append({
                            "discord_id": uid,
                            "nick": unick,
                            "username": unick
                        })
                        if len(suggestions) >= 4: break

            if suggestions:
                return _cors_jsonify({
                    "status": "suggestions",
                    "message": "Uživatel s tímto jménem nebyl nalezen. Mysleli jste některého z těchto uživatelů?",
                    "suggestions": suggestions
                })

            return _cors_jsonify({"status": "error", "message": "Toto uživatelské jméno ani Discord ID nebylo nalezeno. Zkontrolujte prosím zadání nebo se připojte na náš Discord."})
            
        discord_id = str(user.get("discord_id"))
        effective_role, is_b = get_cached_user_role(discord_id)
        if is_b or user.get("is_banned"):
            return _cors_jsonify({"status": "banned", "message": "Tento účet má BAN."})
        if user.get("is_deleted"):
            return _cors_jsonify({"status": "error", "message": "Tento účet byl smazán."})
        user['role'] = effective_role
        is_launcher_client = bool(data.get("is_launcher")) or str(data.get("client_type", "")).lower() == "launcher" or str(app_version).lower() in ("launcher", "")
        if not is_launcher_client and app_version:
            version_check = check_version_access(db, app_version, user)
            if not version_check["allowed"]:
                return _cors_jsonify({"status": "error", "message": version_check["msg"]})
        db_hwid = user.get("hwid")
        db_ip = user.get("ip_address")
        if not db_hwid or str(db_hwid) == "None" or str(db_hwid).strip() == "":
            _clean_hwid = req_hwid.strip()
            if _clean_hwid and len(_clean_hwid) >= 8 and not _clean_hwid.upper().startswith(("UNKNOWN", "FALLBACK", "NONE", "NULL")):
                try:
                    if db: db.table("users").update({"hwid": req_hwid, "ip_address": client_ip}).eq("discord_id", discord_id).execute()
                except Exception: pass
        else:
            if str(db_hwid) != req_hwid:
                if db_ip and str(db_ip).strip() != "" and db_ip == client_ip:
                    try:
                        if db: db.table("users").update({"hwid": req_hwid}).eq("discord_id", discord_id).execute()
                    except Exception: pass
                else:
                    return _cors_jsonify({"status": "hwid_error", "message": "ZÁMEK HWID: Váš počítač ani IP adresa nesouhlasí."})
            else:
                if not db_ip or str(db_ip).strip() == "":
                    try:
                        if db: db.table("users").update({"ip_address": client_ip}).eq("discord_id", discord_id).execute()
                    except Exception: pass
        
        token = str(uuid.uuid4())
        _AUTH_TOKEN_STATUS[discord_id] = "waiting"
        try:
            if db: db.table("users").update({"login_token": token}).eq("discord_id", discord_id).execute()
        except Exception: pass

        async def send():
            try:
                u = bot.get_user(int(discord_id)) or await bot.fetch_user(int(discord_id))
                if u:
                    view = AppAuthView(token, discord_id, is_dm=True)
                    msg = await u.send(embed=discord.Embed(title="🛡️ Ověření přihlášení", description=f"Pokus o spuštění softwaru.\n**Uživatel:** {user.get('nick')}\nPotvrďte přístup tlačítkem níže.", color=0x38bdf8), view=view)
                    view.message = msg
            except: pass
        try:
            if hasattr(bot, 'is_ready') and bot.is_ready() and bot.loop:
                asyncio.run_coroutine_threadsafe(send(), bot.loop)
        except Exception: pass
        return _cors_jsonify({"status": "waiting", "discord_id": discord_id, "nick": user.get('nick', '')})
    except Exception as e: return _cors_jsonify({"status": "error", "message": str(e)})

@app.route('/api/app_check', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_app_check():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    data = request.get_json(silent=True) or {}
    discord_id = str(data.get("discord_id", ""))
    
    mem_status = _AUTH_TOKEN_STATUS.get(discord_id)
    
    user = None
    db = get_db()
    if db:
        try:
            user_resp = db.table("users").select("*").eq("discord_id", discord_id).execute()
            if user_resp.data:
                user = user_resp.data[0]
        except Exception:
            pass
            
    if not user:
        for u in _get_fallback_users():
            if str(u.get("discord_id")) == discord_id:
                user = u
                break

    if not user: return _cors_jsonify({"status": "error"})
    if user.get("is_banned"):
        return _cors_jsonify({"status": "error", "message": "Tento účet má BAN."})
    if user.get("is_deleted"):
        return _cors_jsonify({"status": "error", "message": "Tento účet byl smazán."})
    
    if mem_status == "approved":
        _AUTH_TOKEN_STATUS.pop(discord_id, None)
        try:
            if db: db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("discord_id", discord_id).execute()
        except Exception: pass
        perm_token = _mint_session_for_user(db, user)
        return _cors_jsonify({"status": "success", "display_name": user.get("nick"), "app_id": str(user.get("app_id", "")), "roles": [user.get("role", "User")], "web_session_token": perm_token})
    elif mem_status == "rejected":
        _AUTH_TOKEN_STATUS.pop(discord_id, None)
        try:
            if db: db.table("users").update({"login_token": ""}).eq("discord_id", discord_id).execute()
        except Exception: pass
        return _cors_jsonify({"status": "error", "message": "Přístup zamítnut uživatelem."})
    elif mem_status == "timeout":
        _AUTH_TOKEN_STATUS.pop(discord_id, None)
        try:
            if db: db.table("users").update({"login_token": ""}).eq("discord_id", discord_id).execute()
        except Exception: pass
        return _cors_jsonify({"status": "timeout", "message": "Čas vypršel (nedostatečná reakce). Zkuste to prosím znovu."})
        
    t = user.get("login_token")
    if t == "approved":
        try:
            if db: db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("discord_id", discord_id).execute()
        except Exception: pass
        perm_token = _mint_session_for_user(db, user)
        return _cors_jsonify({"status": "success", "display_name": user.get("nick"), "app_id": str(user.get("app_id", "")), "roles": [user.get("role", "User")], "web_session_token": perm_token})
    elif t == "rejected":
        try:
            if db: db.table("users").update({"login_token": ""}).eq("discord_id", discord_id).execute()
        except Exception: pass
        return _cors_jsonify({"status": "error", "message": "Přístup zamítnut uživatelem."})
    elif t == "timeout":
        try:
            if db: db.table("users").update({"login_token": ""}).eq("discord_id", discord_id).execute()
        except Exception: pass
        return _cors_jsonify({"status": "timeout", "message": "Čas vypršel (nedostatečná reakce). Zkuste to prosím znovu."})

    return _cors_jsonify({"status": "pending"})

@app.route('/api/silent_check', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_silent_check():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    data = request.get_json(silent=True) or {}
    discord_id = str(data.get("discord_id", ""))
    req_hwid = str(data.get("hwid", ""))
    app_version = str(data.get("app_version", ""))
    db = get_db()
    try:
        try:
            if db:
                set_resp = db.table("settings").select("setting_value").eq("setting_key", "software_enabled").execute()
                if set_resp.data and str(set_resp.data[0].get('setting_value', 'True')).lower() == 'false':
                    return _cors_jsonify({"status": "error", "message": "SOFTWARE JE NYNÍ VYPNUT."})
        except Exception:
            pass

        client_ip = _get_client_ip()
        
        user = None
        if db:
            try:
                if discord_id.startswith('email-'):
                    user_resp = db.table("users").select("*").eq("id", discord_id.split('-')[1]).execute()
                else:
                    user_resp = db.table("users").select("*").eq("discord_id", discord_id).execute()
                if user_resp.data:
                    user = user_resp.data[0]
            except Exception as dbe:
                print(f"[AUTH FALLBACK] Supabase fetch failed in silent_check: {dbe}", flush=True)

        if not user:
            for u in _get_fallback_users():
                if str(u.get("discord_id")) == discord_id or (discord_id.startswith('email-') and str(u.get('id')) == discord_id.split('-')[1]):
                    user = u
                    break

        if not user: return _cors_jsonify({"status": "error", "message": "Tento účet neexistuje."})
        effective_role, is_b = get_cached_user_role(discord_id)
        if is_b or user.get("is_banned"): return _cors_jsonify({"status": "error", "message": "Tento účet má BAN."})
        if user.get("is_deleted"): return _cors_jsonify({"status": "error", "message": "Tento účet byl smazán."})
        user['role'] = effective_role
        version_check = check_version_access(db, app_version, user)
        if not version_check["allowed"]: return _cors_jsonify({"status": "error", "message": version_check["msg"]})
        db_hwid = user.get("hwid")
        db_ip = user.get("ip_address")
        if not db_hwid or str(db_hwid) == "None" or str(db_hwid).strip() == "":
            _clean_hwid = req_hwid.strip()
            if _clean_hwid and len(_clean_hwid) >= 8 and not _clean_hwid.upper().startswith(("UNKNOWN", "FALLBACK", "NONE", "NULL")):
                try:
                    if db: db.table("users").update({"hwid": req_hwid, "ip_address": client_ip}).eq("discord_id", discord_id).execute()
                except Exception: pass
                return _cors_jsonify({"status": "success", "app_id": str(user.get("app_id", ""))})
            return _cors_jsonify({"status": "error", "message": "ZÁMEK HWID: Chyba čtení PC."})
        if str(db_hwid) != req_hwid:
            if db_ip and str(db_ip).strip() != "" and str(db_ip) == client_ip:
                try:
                    if db: db.table("users").update({"hwid": req_hwid}).eq("discord_id", discord_id).execute()
                except Exception: pass
                return _cors_jsonify({"status": "success", "app_id": str(user.get("app_id", ""))})
            else:
                return _cors_jsonify({"status": "hwid_error", "message": "ZÁMEK HWID/IP: Nesouhlasí."})
        else:
            if not db_ip or str(db_ip).strip() == "":
                try:
                    if db: db.table("users").update({"ip_address": client_ip}).eq("discord_id", discord_id).execute()
                except Exception: pass
        return _cors_jsonify({"status": "success", "app_id": str(user.get("app_id", ""))})
    except Exception as e: return _cors_jsonify({"status": "error", "message": str(e)})

_APP_PING_BUFFER = {}
_APP_PING_LOCK = threading.Lock()

# Živý přehled relací v paměti (bez zápisu do DB): používá dashboard (online / naposledy hráno)
# a /api/stats/summary (dnešní TOP), aby data byla aktuální i mezi 5minutovými zápisy do databáze.
_LIVE_SESSIONS = {}   # {session_id: {"did": str, "start": ts, "last": ts, "ended": bool}}
_LAST_SEEN = {}       # {discord_id: ts poslední aktivity}
_LIVE_LOCK = threading.Lock()

def _live_touch(discord_id, session_id, now_ts, start=False, stop=False):
    try:
        did = str(discord_id or "").strip()
        if not did:
            return
        with _LIVE_LOCK:
            _LAST_SEEN[did] = now_ts
            if session_id:
                e = _LIVE_SESSIONS.get(session_id)
                if e is None:
                    e = {"did": did, "start": now_ts, "last": now_ts, "ended": False}
                    _LIVE_SESSIONS[session_id] = e
                e["last"] = now_ts
                if stop:
                    e["ended"] = True
            if len(_LIVE_SESSIONS) > 2000:
                cutoff = now_ts - 12 * 3600
                for k in [k for k, v in _LIVE_SESSIONS.items() if v["last"] < cutoff]:
                    _LIVE_SESSIONS.pop(k, None)
    except Exception:
        pass

def _live_is_online(discord_id, max_age=150):
    try:
        ts = _LAST_SEEN.get(str(discord_id or "").strip())
        if not ts:
            return None
        return (time.time() - ts) <= max_age
    except Exception:
        return None


@app.route('/api/app_ping', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_app_ping():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    data = request.get_json(silent=True) or {}
    discord_id = str(data.get("discord_id", "")).strip()
    action = data.get("action", "ping")
    session_id = str(data.get("session_id", "")).strip()
    app_ver = str(data.get("app_version", "")).strip()
    db = get_db()
    if not db: return _cors_jsonify({"status": "error"})
    try:
        try:
            from cloudflare_d1 import get_d1_protection_tier
            d1_tier = get_d1_protection_tier()
        except Exception:
            d1_tier = 0

        now_ts = time.time()
        now_str = get_prague_time().strftime("%d.%m.%Y %H:%M:%S")
        user_id = None
        if discord_id.startswith("email-"):
            em_part = discord_id.split("-", 1)[1].strip()
            if em_part.isdigit():
                user_id = em_part
                user_resp = db.table("users").select("id, launch_count, total_time, discord_id, role, nick").eq("id", user_id).execute()
            else:
                user_resp = db.table("users").select("id, launch_count, total_time, discord_id, role, nick").eq("email", em_part.lower()).execute()
                if user_resp.data:
                    user_id = user_resp.data[0].get("id")
        else:
            user_resp = db.table("users").select("id, launch_count, total_time, discord_id, role, nick").eq("discord_id", discord_id).execute()
            if user_resp.data:
                user_id = user_resp.data[0].get("id")

        if not user_resp.data: return _cors_jsonify({"status": "error", "reason": "not_found"})
        buf_key = f"{discord_id}:{session_id}" if session_id else discord_id

        if action == "start":
            updates = {
                "last_active": now_str,
                "is_online": True,
                "launch_count": (user_resp.data[0].get("launch_count") or 0) + 1,
            }
            new_session_id = str(uuid.uuid4())
            with _APP_PING_LOCK:
                _APP_PING_BUFFER[f"{discord_id}:{new_session_id}"] = {"pending_mins": 0, "last_flush": now_ts}
            _live_touch(discord_id, new_session_id, now_ts, start=True)
            db.table("app_sessions").insert({
                "session_id": new_session_id,
                "discord_id": discord_id,
                "start_time": now_str,
                "end_time": now_str,
                "version": app_ver
            }).execute()
            if discord_id.startswith("email-"):
                db.table("users").update(updates).eq("id", user_id).execute()
            else:
                db.table("users").update(updates).eq("discord_id", discord_id).execute()
            return _cors_jsonify({"status": "ok", "session_id": new_session_id, "roles": [user_resp.data[0].get("role", "User")], "nick": user_resp.data[0].get("nick") or ""})

        elif action == "ping":
            need_new_session = not bool(session_id)
            if need_new_session:
                session_id = str(uuid.uuid4())
                buf_key = f"{discord_id}:{session_id}"
                db.table("app_sessions").insert({
                    "session_id": session_id,
                    "discord_id": discord_id,
                    "start_time": now_str,
                    "end_time": now_str,
                    "version": app_ver
                }).execute()

            _live_touch(discord_id, session_id, now_ts)

            # V Tier 2 (nouzový režim) nezapisujeme průběžné minutové pingy do D1 vůbec.
            # Minuty ale nepropadnou: sbíráme je v paměti a odešlou se po návratu do Tier 0/1 nebo při "stop".
            if d1_tier >= 2:
                with _APP_PING_LOCK:
                    _e2 = _APP_PING_BUFFER.get(buf_key)
                    if _e2 is None:
                        _e2 = {"pending_mins": 0, "last_flush": now_ts}
                        _APP_PING_BUFFER[buf_key] = _e2
                    _e2["pending_mins"] += 1
                return _cors_jsonify({"status": "ok", "session_id": session_id})

            # V Tier 0 zapisujeme do DB max 1x za 5 min (300 s), v Tier 1 max 1x za 10 min (600 s)
            flush_interval = 600.0 if d1_tier == 1 else 300.0
            mins_to_flush = 0
            with _APP_PING_LOCK:
                entry = _APP_PING_BUFFER.get(buf_key)
                if entry is None:
                    entry = {"pending_mins": 0, "last_flush": now_ts if not need_new_session else 0.0}
                    _APP_PING_BUFFER[buf_key] = entry
                entry["pending_mins"] += 1
                if (now_ts - entry["last_flush"]) >= flush_interval:
                    mins_to_flush = entry["pending_mins"]
                    entry["pending_mins"] = 0
                    entry["last_flush"] = now_ts

            if mins_to_flush == 0:
                return _cors_jsonify({"status": "ok", "session_id": session_id})

            updates = {
                "last_active": now_str,
                "is_online": True,
                "total_time": (user_resp.data[0].get("total_time") or 0) + mins_to_flush,
            }
            if session_id and not need_new_session:
                db.table("app_sessions").update({"end_time": now_str}).eq("session_id", session_id).execute()

        elif action == "stop":
            _live_touch(discord_id, session_id, now_ts, stop=True)
            with _APP_PING_LOCK:
                entry = _APP_PING_BUFFER.pop(buf_key, None)
                pending = entry["pending_mins"] if entry else 0
            updates = {
                "last_active": now_str,
                "is_online": False,
                "admin_bypass": False,
            }
            if pending > 0:
                updates["total_time"] = (user_resp.data[0].get("total_time") or 0) + pending
            if session_id:
                db.table("app_sessions").update({"end_time": now_str}).eq("session_id", session_id).execute()
        else:
            updates = {"last_active": now_str, "is_online": True}

        if discord_id.startswith("email-"):
            db.table("users").update(updates).eq("id", user_id).execute()
        else:
            db.table("users").update(updates).eq("discord_id", discord_id).execute()

        return _cors_jsonify({"status": "ok", "session_id": session_id})
    except Exception as e: return _cors_jsonify({"status": "error", "reason": "db_error", "message": str(e)})


@app.route('/api/auth/offline_login', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_offline_login():
    """Nouzové přihlášení admin účtu (offline_admins.json) - funguje pouze když Supabase je nedostupná."""
    if request.method == 'OPTIONS': return _cors_jsonify({})
    # Pokud je Supabase DOSTUPNA, offline login odmitneme - uzivatel musi pouzit normalni prihlaseni
    db = get_db()
    if db:
        try:
            # Rychly test - pokud DB odpovi normalne, odmitneme offline login
            db.table('settings').select('setting_key').limit(1).execute()
            return _cors_jsonify({"status": "error", "reason": "db_available", "message": "Databaze je dostupna. Pouzij normalni prihlaseni."}), 403
        except Exception:
            pass  # DB dostupna ale nefunguje - povolime offline login
    
    data = request.get_json(silent=True) or {}
    username = str(data.get('username', '')).strip()
    password = str(data.get('password', '')).strip()
    
    if not username or not password:
        return _cors_jsonify({"status": "error", "message": "Chybi username nebo heslo."}), 400
    
    if not _HAS_LOCAL_DB:
        return _cors_jsonify({"status": "error", "message": "Offline admin modul neni k dispozici."}), 503
    
    result = check_offline_login(username, password)
    if result:
        print(f"[OFFLINE AUTH] Uspesne prihlaseni uzivatele: {result.get('nick')} ({result.get('discord_id')})", flush=True)
        return _cors_jsonify({
            "status": "ok",
            "discord_id": result['discord_id'],
            "discord_nick": result['nick'],
            "role": result['role'],
            "offline_mode": True,
            "roles": [result['role']]
        })
    return _cors_jsonify({"status": "error", "message": "Nespravne jmeno nebo heslo."}), 401


@app.route('/api/get_profile_data/<discord_id>', methods=['GET', 'OPTIONS'], strict_slashes=False)
def api_get_profile_data(discord_id):
    if request.method == 'OPTIONS': return _cors_jsonify({})
    if not session.get('logged_in'): return _cors_jsonify({"error": "Unauthorized"}), 401
    if not discord_id or discord_id == 'None': return _cors_jsonify({"error": "Chybí Discord ID"})
    try:
        db = get_db()
        if not db: return _cors_jsonify({"error": "DB Error"}), 500
        u_data = db.table("users").select("*").eq("discord_id", discord_id).execute().data
        stats = ""; app_status = "<span style='color: var(--text-muted);'>Neznámý</span>"
        if u_data:
            u = u_data[0]
            try: t_time = int(u.get("total_time") or 0)
            except: t_time = 0
            try: l_count = int(u.get("launch_count") or 0)
            except: l_count = 0
            hours = t_time // 60; mins = t_time % 60
            stats = f"<div style='margin-bottom:5px;'><b style='color:var(--blue-main);'>{hours}h {mins}m</b> v aplikaci</div><div><b style='color:var(--blue-main);'>{l_count}x</b> spuštěno</div>"
            if u.get("is_online"):
                app_status = "<span style='color: var(--success); font-weight:bold;'><i class='fas fa-circle'></i> Nyní hraje</span>"
            else:
                app_status = f"<span style='color: var(--text-muted);'><i class='fas fa-moon'></i> {u.get('last_active', 'Nikdy')}</span>"
        joined_at = "Nenalezen na serveru"
        try:
            if bot.is_ready():
                for guild in bot.guilds:
                    member = guild.get_member(int(discord_id))
                    if member and member.joined_at:
                        joined_at = member.joined_at.strftime("%d.%m.%Y")
                        break
        except: pass
        downloads = db.table("download_logs").select("*").eq("discord_id", discord_id).order("id", desc=True).limit(10).execute().data or []
        sessions_data = db.table("app_sessions").select("*").eq("discord_id", discord_id).order("id", desc=True).limit(15).execute().data or []
        return _cors_jsonify({"joined_at": joined_at, "status": "", "app_status": app_status, "stats": stats, "downloads": downloads, "sessions": sessions_data})
    except Exception as e:
        return _cors_jsonify({"error": str(e)}), 500

@app.route('/api/get_messages', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_get_messages():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    data = request.get_json(silent=True) or {}
    discord_id = str(data.get("discord_id", ""))
    app_id = str(data.get("app_id", ""))
    db = get_db()
    if not db or not discord_id: return _cors_jsonify({"messages": []})
    try:
        user_data = db.table("users").select("role, nick").eq("discord_id", discord_id).execute().data
        user_roles = []; user_nick = ""
        if user_data:
            user_nick = str(user_data[0].get("nick", ""))
            r_str = user_data[0].get("role", "")
            user_roles = [r.strip() for r in r_str.split(",")] if r_str else ["User"]
        all_msgs = db.table("app_messages").select("*").execute().data or []
        read_msgs = db.table("read_messages").select("message_id").eq("discord_id", discord_id).execute().data or []
        read_ids = [m['message_id'] for m in read_msgs]
        valid_msgs = []
        now = get_prague_time().replace(tzinfo=None)
        for msg in all_msgs:
            if msg.get("is_archived") in (1, '1', True, 'true', 'True'): continue
            expires_at_str = msg.get("expires_at")
            if expires_at_str and str(expires_at_str).strip():
                try:
                    exp_dt = datetime.strptime(str(expires_at_str).strip(), "%d.%m.%Y %H:%M")
                    if now > exp_dt:
                        db.table("app_messages").update({"is_archived": 1}).eq("message_id", msg["message_id"]).execute()
                        continue
                except: pass
            target_type = msg.get("target_type", "GLOBAL")
            target_data = str(msg.get("target_data", ""))
            is_target = False
            if target_type == 'GLOBAL': is_target = True
            elif target_type == 'ROLE':
                target_roles = [r.strip() for r in target_data.split(',')]
                if any(tr in user_roles for tr in target_roles): is_target = True
            elif target_type == 'USERS':
                targets = [t.strip() for t in target_data.split(',')]
                if discord_id in targets or app_id in targets or user_nick in targets: is_target = True
            if is_target:
                is_repeat = msg.get('repeat') in (1, '1', True, 'true', 'True')
                if is_repeat or msg['message_id'] not in read_ids:
                    valid_msgs.append({"id": msg['message_id'], "title": msg['title'], "content": msg['content'], "link_url": msg.get('link_url', "")})
        return _cors_jsonify({"messages": valid_msgs})
    except: return _cors_jsonify({"messages": []})

@app.route('/api/mark_message_read', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_mark_message_read():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    data = request.get_json(silent=True) or {}
    discord_id = str(data.get("discord_id", ""))
    message_id = str(data.get("message_id", ""))
    db = get_db()
    if db and discord_id and message_id:
        try: db.table("read_messages").insert({"read_id": str(uuid.uuid4()), "discord_id": discord_id, "message_id": message_id}).execute()
        except: pass
    return _cors_jsonify({"status": "ok"})

@app.route('/api/submit_feedback', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_submit_feedback():
    if request.method == 'OPTIONS': return _cors_jsonify({})
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0].strip()
    if not _rate_limit_check(f'feedback:{client_ip}', 6, 3600):
        return _cors_jsonify({"status": "error", "message": "Příliš mnoho odeslaných zpráv. Zkuste to prosím za chvíli."}), 429

    if request.files or request.form:
        data = request.form.to_dict()
    else:
        data = request.get_json(silent=True) or {}
    db = get_db()
    if not db: return _cors_jsonify({"status": "error", "message": "Databáze je dočasně nedostupná."}), 500
    try:
        reply_pref = str(data.get("reply_via") or data.get("reply_pref", "discord")).lower().strip()
        if reply_pref not in ("discord", "email"):
            reply_pref = "discord"

        contact_discord = str(data.get("contact_discord") or data.get("discord_id") or "").strip()[:120]
        contact_email = str(data.get("email") or data.get("contact_email") or "").strip()[:120]
        backup_email = str(data.get("backup_email") or "").strip()[:120]
        contact = str(data.get("contact", "")).strip()[:120]
        nick = str(data.get("nick", "")).strip()[:60]
        raw_img = str(data.get("image_url") or data.get("screenshot_url") or "").strip()
        image_url = ""
        if 'screenshot' in request.files:
            sc_file = request.files['screenshot']
            if sc_file and sc_file.filename:
                sc_bytes = sc_file.read()
                if len(sc_bytes) <= 5 * 1024 * 1024:
                    import base64
                    mt = sc_file.mimetype or "image/png"
                    image_url = f"data:{mt};base64,{base64.b64encode(sc_bytes).decode('ascii')}"
        elif raw_img.startswith("data:image/") and len(raw_img) < 8000000:
            image_url = raw_img
        elif (raw_img.startswith("http://") or raw_img.startswith("https://")) and len(raw_img) < 1000:
            image_url = raw_img

        # Povolit pouze bezpečné typy podnětů
        raw_type = str(data.get("type", "GENERAL")).strip().upper()
        allowed_types = (
            "BUG", "BUG_GENERAL", "MAP_NOTIF", "MAP_BUG", "MAP_MISSING", "MAP_DATA", "GTFS",
            "FEEDBACK", "WEB_ERROR", "SITE_BUG", "GENERAL", "OTHER", "NOTIF", "QUESTION"
        )
        type_str = raw_type if raw_type in allowed_types else "GENERAL"

        msg = str(data.get("message", "")).strip()[:2000]
        d_id = str(data.get("discord_id", "")).strip()[:120]

        if not msg:
            return _cors_jsonify({"status": "error", "message": "Popis problému nebo dotazu nesmí být prázdný."}), 400

        # Kontrola povinného údaje: Nick nebo E-mail je povinný
        if not nick and not contact_email and not ("@" in contact):
            return _cors_jsonify({"status": "error", "message": "Zadejte prosím své jméno / herní nick nebo e-mailovou adresu."}), 400

        if not nick:
            nick = contact_email.split('@')[0] if contact_email else "Návštěvník webu"

        # Pokud přišel pouze obecný contact parametr
        if not contact_discord and not contact_email and contact:
            if "@" in contact:
                contact_email = contact
                reply_pref = "email"
            else:
                contact_discord = contact

        # Pokud do discord inputu zadali email
        if contact_discord and "@" in contact_discord and not contact_email:
            contact_email = contact_discord
            contact_discord = ""
            reply_pref = "email"

        # Pokud do email inputu zadali discord nick/id (bez @)
        if contact_email and "@" not in contact_email and not contact_discord:
            contact_discord = contact_email
            contact_email = ""
            reply_pref = "discord"

        # Na překlep v adrese by odpověď nikdy nedošla
        if contact_email:
            ok_email, err_email = validate_email_address(contact_email)
            if not ok_email:
                return _cors_jsonify({"status": "error", "message": err_email}), 400

        # Zkusit dohledat a propojit existujícího uživatele z tabulky users
        resolved_discord_id = ""
        resolved_email = contact_email

        if contact_discord.isdigit():
            resolved_discord_id = contact_discord
        elif d_id.isdigit():
            resolved_discord_id = d_id

        if db:
            u_match = None
            if not resolved_discord_id and contact_discord:
                try:
                    u_res = db.table("users").select("discord_id, email, nick").ilike("nick", contact_discord).execute().data
                    if u_res: u_match = u_res[0]
                except Exception: pass
            if not u_match and nick and nick != "Neznámý Uživatel":
                try:
                    u_res = db.table("users").select("discord_id, email, nick").ilike("nick", nick).execute().data
                    if u_res: u_match = u_res[0]
                except Exception: pass
            if not u_match and resolved_email:
                try:
                    u_res = db.table("users").select("discord_id, email, nick").ilike("email", resolved_email).execute().data
                    if u_res: u_match = u_res[0]
                except Exception: pass

            if u_match:
                if not resolved_discord_id and u_match.get("discord_id"):
                    resolved_discord_id = str(u_match["discord_id"])
                if not resolved_email and u_match.get("email"):
                    resolved_email = str(u_match["email"])

        final_discord_id = resolved_discord_id or contact_discord or d_id or "Webový formulář"

        saved_msg = msg
        if image_url:
            if image_url.startswith("data:image/"):
                saved_msg += "\n\n📷 [Přiložen screenshot ze souboru (.png/.jpg)]"
            else:
                saved_msg += f"\n\n📷 [Přiložený screenshot: {image_url}]"

        insert_payload = {
            "discord_id": final_discord_id,
            "nick": nick,
            "type": type_str,
            "message": saved_msg,
            "status": "pending",
            "sys_note": "",
            "fcreated_at": get_prague_time().strftime("%d.%m.%Y %H:%M"),
            "reply_pref": reply_pref,
            "contact_email": resolved_email,
            "contact_discord": contact_discord or (resolved_discord_id if resolved_discord_id != final_discord_id else "")
        }
        db.table("feedback").insert(insert_payload).execute()

        pref_label = "Discord DM" if reply_pref == "discord" else "E-mail"
        contact_display = []
        if contact_discord or resolved_discord_id: contact_display.append(f"Discord: `{resolved_discord_id or contact_discord}`")
        if resolved_email: contact_display.append(f"Email: `{resolved_email}`")
        contacts_str = " | ".join(contact_display) if contact_display else f"`{final_discord_id}`"

        if type_str in ["BUG", "BUG_GENERAL", "CHYBA", "WEB_ERROR", "MAP_BUG"]:
            log_title = "🐛 HLÁŠENÍ CHYBY Z WEBU"; log_color = 0xef4444
        elif type_str in ["NOTIF", "MAP_NOTIF"]:
            log_title = "🔔 PROBLÉM S NOTIFIKACEMI / SLEDOVÁNÍM"; log_color = 0xf59e0b
        elif type_str == "MAP_DATA":
            log_title = "🚌 CHYBĚJÍCÍ SPOJ NEBO LINKA"; log_color = 0x38bdf8
        elif type_str == "GTFS":
            log_title = "📊 DOTAZ K GTFS / JÍZDNÍM ŘÁDŮM"; log_color = 0x6366f1
        elif type_str == "FEEDBACK":
            log_title = "💡 NÁVRH NA VYLEPŠENÍ Z WEBU"; log_color = 0x10b981
        elif type_str == "QUESTION":
            log_title = "❓ DOTAZ / PODPORA Z WEBU"; log_color = 0x38bdf8
        elif type_str == "GENERAL":
            log_title = "💬 OBECNÁ ZPRÁVA Z WEBU"; log_color = 0xa855f7
        else:
            log_title = "📁 NOVÝ PODNĚT / OSTATNÍ"; log_color = 0x8b5cf6

        # Ošetření proti zneužití @everyone/@here a markdownu
        safe_nick = nick.replace("@", "@\u200b")
        safe_contacts = contacts_str.replace("@", "@\u200b")
        safe_msg = saved_msg.replace("@", "@\u200b")

        send_log(log_title, f"**Od:** {safe_nick}\n**Typ:** `{type_str}`\n**Kontakty:** {safe_contacts}\n**Požadovaná odpověď:** {pref_label}\n**Zpráva:**\n*{safe_msg}*", log_color, image_url=image_url)
        return _cors_jsonify({"status": "success"})
    except Exception as e:
        print(f"[FEEDBACK ERROR] {e}", flush=True)
        try:
            tb = traceback.format_exc()
            send_log("📲 APLIKAČNÍ CHYBA (/api/submit_feedback)", f"Chyba při ukládání feedbacku: `{e}`\n```py\n{tb[-800:]}\n```", 0xef4444, channel_name="📲・error-app")
        except Exception:
            pass
        return _cors_jsonify({"status": "error", "message": "Při odesílání hlášení došlo k chybě na serveru. Zkuste to prosím za okamžik znovu."}), 500


# ═══════════════════════════════════════════════════════════════════════════════
# AUTH / DASHBOARD ROUTES
# ═══════════════════════════════════════════════════════════════════════════════

@app.route('/login_request', methods=['POST'])
def login_request():
    import time as _t
    is_json = request.is_json or bool(request.get_json(silent=True))
    json_data = request.get_json(silent=True) or {}
    
    # Rate limit: 5 pokusů / minutu na IP
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0].strip()
    if not _rate_limit_check(f'dash_login:{client_ip}', 5, 60):
        if is_json: return jsonify({"status": "error", "message": "Příliš mnoho pokusů o přihlášení. Zkuste to za minutu."}), 429
        flash('Příliš mnoho pokusů o přihlášení. Zkuste to za minutu.', 'error')
        return redirect(url_for('dashboard_main'))
        
    discord_id = (json_data.get('discord_id') or request.form.get('discord_id', '')).strip()
    # Validace – Discord ID musí být číselné
    if not discord_id.isdigit():
        if is_json: return jsonify({"status": "error", "message": "Neplatné Discord ID (musí obsahovat pouze čísla)."}), 400
        flash('Neplatné Discord ID.', 'error')
        return redirect(url_for('dashboard_main'))

    # Kontrola timeoutu zamítnutí pro dané ID (ochrana proti spamu po zamítnutí adminem)
    timeout_until = _DASHBOARD_AUTH_TIMEOUTS.get(str(discord_id), 0)
    if _t.time() < timeout_until:
        remaining = int(timeout_until - _t.time())
        msg = f"Přihlašování pro toto ID je dočasně uzamčeno po zamítnutí administrátorem. Zkuste to za {remaining} s."
        if is_json: return jsonify({"status": "error", "message": msg}), 429
        flash(msg, 'error')
        return redirect(url_for('dashboard_main'))

    # Rate limit na posílání DM zpráv na jedno ID (max 2 pokusy za minutu)
    if not _rate_limit_check(f'dash_dm:{discord_id}', 2, 60):
        msg = "Příliš mnoho pokusů o zaslání ověřovací zprávy. Zkuste to za minutu."
        if is_json: return jsonify({"status": "error", "message": msg}), 429
        flash(msg, 'error')
        return redirect(url_for('dashboard_main'))
        
    db = get_db()
    if db and discord_id:
        try:
            user = db.table("users").select("*").eq("discord_id", discord_id).execute().data
            has_access = False
            user_data = None
            if user:
                user_data = user[0]
                if (not user_data.get("is_deleted")
                    and not user_data.get("is_banned")
                    and user_data.get("dashboard_access") == True):
                    has_access = True

            # Bezpečnost: Pokud účet neexistuje, je smazán, blokován nebo nemá přístup do dashboardu,
            # NEPOSÍLÁME žádné DM a neprozrazujeme stav účtu útočníkovi (S2 zpráva).
            if not has_access:
                msg = "Přístup do administrátorského rozhraní byl zamítnut nebo zadané ID nemá oprávnění."
                if is_json: return jsonify({"status": "error", "message": msg}), 403
                flash(msg, 'error')
                return redirect(url_for('dashboard_main'))

            token = _secrets.token_hex(32)  # Kryptograficky bezpečný token
            token_expiry = int(_t.time()) + 300  # 5 minut expiry
            db.table("users").update({"login_token": token, "login_token_expires_at": token_expiry}).eq("discord_id", discord_id).execute()
            async def send():
                try:
                    u = bot.get_user(int(discord_id)) or await bot.fetch_user(int(discord_id))
                    if u:
                        embed = discord.Embed(
                            title="🔐 Žádost o přihlášení do Administrace",
                            description=(
                                "Byl zaznamenán pokus o přihlášení do administračního panelu OIS IDPK.\n\n"
                                f"**IP adresa žadatele:** `{client_ip}`\n"
                                f"**Čas žádosti:** <t:{int(_t.time())}:R>\n\n"
                                "Pokud jste se nepřihlašovali vy, klikněte na **Zamítnout** (žádosti pro vaše ID budou na 5 minut zablokovány)."
                            ),
                            color=0x38bdf8
                        )
                        await u.send(embed=embed, view=DashboardAuthView(token, discord_id))
                except Exception as ex:
                    print(f"[AUTH] DM admin send error: {ex}")
            try:
                b_loop = get_bot_loop()
                if b_loop:
                    asyncio.run_coroutine_threadsafe(send(), b_loop)
                else:
                    print(f"[AUTH] Admin DM: bot loop neběží.")
            except Exception as e:
                print(f"[AUTH] Chyba v login_request DM: {e}")
            if is_json:
                return jsonify({"status": "ok", "discord_id": discord_id})
            return redirect(url_for('wait_auth', discord_id=discord_id))
        except Exception as e:
            err_str = str(e)
            if "402" in err_str or "egress" in err_str:
                msg = "Chyba: Systém je dočasně offline (vyčerpán limit databáze). Použijte administrátorský NOUZOVÝ REŽIM (tlačítko DEV)."
            else:
                msg = f'Chyba: {e}'
            if is_json: return jsonify({"status": "error", "message": msg}), 500
            flash(msg, 'error')
    if is_json: return jsonify({"status": "error", "message": "Nepodařilo se zpracovat požadavek."}), 500
    return redirect(url_for('dashboard_main'))

@app.route('/dashboard/offline_login', methods=['POST'])
def dashboard_offline_login():
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '').strip()
    
    if not username or not password:
        flash('Chybí jméno nebo heslo.', 'error')
        return redirect(url_for('dashboard_main'))
        
    result = check_offline_login(username, password)
    if result:
        session['logged_in'] = True
        session['discord_id'] = result['discord_id']
        session['role'] = result['role']
        session['discord_nick'] = result['nick']
        session['dashboard_level'] = 'superadmin' # offline admin has full access
        session['offline_mode'] = True
        flash(f'Úspěšně přihlášen v nouzovém režimu jako {result["nick"]}.', 'success')
        return redirect(url_for('dashboard_main'))
    
    flash('Nesprávné jméno nebo heslo.', 'error')
    return redirect(url_for('dashboard_main'))

@app.route('/dashboard/wait_auth')
def wait_auth(): return render_public(HTML_WAIT_AUTH, discord_id=request.args.get("discord_id"))

@app.route('/api/check_auth/<discord_id>')
def check_auth(discord_id):
    target_id = str(discord_id)
    mem_status = _AUTH_TOKEN_STATUS.get(target_id)
    if mem_status == "approved":
        return {"status": "approved"}
    elif mem_status == "rejected":
        return {"status": "rejected"}
    try:
        db = get_db()
        if db:
            user = db.table("users").select("login_token").eq("discord_id", target_id).execute().data
            if user:
                t = user[0].get("login_token")
                if t == "approved": return {"status": "approved"}
                elif t == "rejected":
                    try: db.table("users").update({"login_token": ""}).eq("discord_id", target_id).execute()
                    except: pass
                    return {"status": "rejected"}
    except: pass
    return {"status": "waiting"}

def check_persistent_admin_session():
    if not session.get('logged_in'):
        admin_tok = request.cookies.get('admin_session_token') or request.cookies.get('web_session_token')
        if admin_tok and not _is_session_token_revoked(admin_tok):
            try:
                db = get_db()
                u = None
                if db:
                    u = get_cached_session_user(admin_tok)
                    if not u:
                        try:
                            from session_manager import find_user_by_session_token
                            u = find_user_by_session_token(db, admin_tok)
                        except Exception:
                            pass
                if not u:
                    try:
                        from session_manager import user_has_session_token
                        for bu in _get_fallback_users():
                            if user_has_session_token(bu, admin_tok) or bu.get("web_session_token") == admin_tok:
                                u = bu
                                break
                    except Exception:
                        pass
                if u and _user_has_dash_access(u):
                    raw_did = str(u.get('discord_id') or '').strip()
                    resolved_did = raw_did if raw_did and raw_did not in ('None', 'čeká na odpověd') else f"email-{u.get('id')}"
                    session.permanent = True
                    session['logged_in'] = True
                    session['discord_id'] = resolved_did
                    session['discord_nick'] = u.get('nick') or u.get('email') or resolved_did
                    session['nick'] = u.get('nick')
                    session['email'] = u.get('email')
                    session['role'] = u.get('role')
                    session['dashboard_level'] = u.get('dashboard_level') or 'admin'
            except Exception:
                pass

@app.before_request
def auto_admin_session():
    check_persistent_admin_session()

@app.route('/api/admin/check_session', methods=['GET'])
def api_admin_check_session():
    check_persistent_admin_session()
    if session.get('logged_in'):
        return jsonify({
            "logged_in": True,
            "nick": session.get('discord_nick') or session.get('nick'),
            "discord_id": session.get('discord_id'),
            "level": session.get('dashboard_level') or 'admin'
        })
    return jsonify({"logged_in": False})

@app.route('/dashboard/login_finalize')
def login_finalize():
    discord_id = request.args.get('discord_id', '').strip()
    if not discord_id.isdigit():
        return f"CHYBA: Neplatné Discord ID: '{discord_id}'"
        
    # Pokud prohlížeč (často na mobilech) pošle request 2x kvůli probuzení z pozadí a už má cookies
    if session.get('logged_in') and str(session.get('discord_id')) == str(discord_id):
        return redirect(url_for('dashboard_main'))

    db = get_db()
    if db and discord_id:
        import time as _t
        user = db.table("users").select("*").eq("discord_id", discord_id).execute().data
        if not user:
            from turso_db import _find_file
            u_file = _find_file("users_backup.json")
            if u_file and os.path.exists(u_file):
                try:
                    with open(u_file, "r", encoding="utf-8") as f:
                        all_u = json.load(f)
                        user = [x for x in all_u if str(x.get("discord_id")) == str(discord_id)]
                except Exception:
                    pass

        if user:
            u = user[0]
            if u.get("is_banned") or u.get("is_deleted"):
                return "CHYBA: Tento účet je zablokován nebo smazán.", 403
            token_exp = _safe_int(u.get('login_token_expires_at'))
            token_val = str(u.get("login_token") or "")
            has_acc = _user_has_dash_access(u)

            # 1. Okamžitá kontrola in-memory schválení z Discordu
            mem_approved = (_AUTH_TOKEN_STATUS.get(str(discord_id)) == "approved")
            if mem_approved:
                token_val = "approved"
                token_exp = 0
                _AUTH_TOKEN_STATUS.pop(str(discord_id), None)

            if (token_val == "approved"
                    and has_acc
                    and (token_exp == 0 or _t.time() <= token_exp)):
                session.permanent = True
                session['logged_in'] = True
                session['discord_id'] = discord_id
                session['discord_nick'] = u.get('nick') or u.get('email') or str(discord_id)
                session['nick'] = u.get('nick')
                session['email'] = u.get('email')
                session['role'] = u.get('role')
                session['dashboard_level'] = u.get('dashboard_level') or 'admin'

                admin_token = _mint_session_for_user(db, u)
                try:
                    db.table("users").update({
                        "login_token": "",
                        "login_token_expires_at": 0
                    }).eq("discord_id", discord_id).execute()
                except Exception:
                    pass
                
                # Zabezpečení proti Safari/Chrome Mobile zahazování cookies při 302 redirectu
                resp = make_response("""
                <html>
                <head>
                    <meta http-equiv="refresh" content="0;url=/dashboard">
                    <title>Přihlašování...</title>
                </head>
                <body style="background-color: #0f172a; color: white; font-family: sans-serif; text-align: center; padding-top: 50px;">
                    <h2>✅ Úspěšně ověřeno</h2>
                    <p>Přesměrovávám do administrace...</p>
                    <script>
                        setTimeout(() => { window.location.href = '/dashboard'; }, 100);
                    </script>
                </body>
                </html>
                """)
                resp.set_cookie('admin_session_token', admin_token, max_age=60*60*24*90, httponly=True, samesite='Lax')
                resp.set_cookie('web_session_token', admin_token, max_age=60*60*24*90, httponly=True, samesite='Lax')
                return resp
            elif token_exp > 0 and _t.time() > token_exp:
                db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("discord_id", discord_id).execute()
                return "CHYBA: Platnost ověření vypršela. Zkuste se prosím přihlásit znovu.", 403
            else:
                return "CHYBA: Neplatné nebo nevyřízené ověření pro vstup do administrace. Zkuste se přihlásit znovu a zkontrolujte povolené cookies.", 403
        else:
            return "CHYBA: Uživatel nebyl nalezen v databázi!"
    return "CHYBA: Nelze se připojit k databázi."

class WebAuthView(discord.ui.View):
    def __init__(self, token="", discord_id=""):
        super().__init__(timeout=None)
        self.token = token
        self.discord_id = str(discord_id)

    @discord.ui.button(label="Přihlásit se na Web", style=discord.ButtonStyle.success, emoji="✅", custom_id="web_auth_approve")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        target_id = self.discord_id if self.discord_id else str(interaction.user.id)
        if str(interaction.user.id) != target_id:
            return await interaction.response.send_message("Toto ověření není pro tebe!", ephemeral=True)
        _AUTH_TOKEN_STATUS[str(target_id)] = "approved"
        _PENDING_DISCORD_AUTH.pop(str(target_id), None)
        try:
            user_nick = interaction.user.display_name or getattr(interaction.user, 'global_name', None) or interaction.user.name or f"Uživatel {target_id[-4:]}"
            ensure_user_in_db(discord_id=target_id, nick=user_nick)
            db = get_db()
            if db:
                update_dict = {"login_token": "approved"}
                if user_nick:
                    update_dict["nick"] = user_nick
                db.table("users").update(update_dict).eq("discord_id", target_id).execute()
            ex = find_user_record(target_id)
            if ex:
                ex["login_token"] = "approved"
                if user_nick:
                    ex["nick"] = user_nick
                _save_user_to_backup(ex)
        except Exception as e:
            print(f"[WebAuthDiscordView approve error] {e}", flush=True)
        await interaction.response.edit_message(content="✅ **Přihlášení na web OIS IDPK bylo úspěšné!** Můžete se vrátit do prohlížeče.", embed=None, view=None)

    @discord.ui.button(label="Zamítnout", style=discord.ButtonStyle.danger, emoji="❌", custom_id="web_auth_reject")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        target_id = self.discord_id if self.discord_id else str(interaction.user.id)
        if str(interaction.user.id) != target_id:
            return await interaction.response.send_message("Toto ověření není pro tebe!", ephemeral=True)
        _AUTH_TOKEN_STATUS[str(target_id)] = "rejected"
        _PENDING_DISCORD_AUTH.pop(str(target_id), None)
        try:
            db = get_db()
            if db:
                db.table("users").update({"login_token": "rejected"}).eq("discord_id", target_id).execute()
        except Exception:
            pass
        await interaction.response.edit_message(content="❌ **Přihlášení zrušeno.**", embed=None, view=None)

# ═══════════════════════════════════════════════════════════════════════════════
# NOVÝ WEB AUTH SYSTÉM
# ═══════════════════════════════════════════════════════════════════════════════

@app.route('/register')
def redirect_register_page():
    return redirect('/login', code=301)

@app.route('/login')
def auth_pages():
    next_url = (request.args.get('next') or '').strip()
    safe_next = next_url if (next_url.startswith('/') and not next_url.startswith('//')) else '/ucet'
    if session.get('logged_in'):
        return redirect(safe_next)
    cookie_token = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
    if cookie_token:
        user = get_cached_session_user(cookie_token)
        if user:
            return redirect(safe_next)
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "login.html")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        if is_admin_bypass_active() and ADMIN_BYPASS_BAR and "</body>" in content:
            content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        return render_error_page(500, "Chyba přihlášení", str(e)), 500

BOT_ASYNC_LOOP = None

def get_bot_loop():
    global BOT_ASYNC_LOOP
    try:
        if BOT_ASYNC_LOOP and BOT_ASYNC_LOOP.is_running():
            return BOT_ASYNC_LOOP
    except Exception:
        pass
    try:
        loop = getattr(bot, '_loop', None)
        if loop and loop.is_running():
            return loop
    except Exception:
        pass
    try:
        sentinel = getattr(discord.client, '_LoopSentinel', None)
        loop = getattr(bot, 'loop', None)
        if loop and (sentinel is None or not isinstance(loop, sentinel)) and loop.is_running():
            return loop
    except Exception:
        pass
    return None

def process_web_auth_discord(discord_id, client_ip):
    if not _rate_limit_check(f'auth_discord:{client_ip}', 10, 60):
        return {'status': 'error', 'message': 'Příliš mnoho pokusů. Zkuste to za chvíli.'}, 429
    discord_id_str = str(discord_id or '').strip()
    if not discord_id_str or not discord_id_str.isdigit():
        return {"status": "error", "message": "Neplatné Discord ID (musí být číselné)."}, 400
    db = get_db()
    if not db:
        return {"status": "error", "message": "Databáze není dostupná."}, 500
    
    try:
        user = db.table("users").select("*").eq("discord_id", discord_id_str).execute().data
        token = str(uuid.uuid4())
        if not user:
            # Uživatel v DB neexistuje -> nevytváříme ho předem! Vytvoří se až po kliknutí na tlačítko v DM.
            _PENDING_DISCORD_AUTH[discord_id_str] = {"token": token, "created_at": time.time()}
        else:
            db.table("users").update({"login_token": token}).eq("discord_id", discord_id_str).execute()
        
        async def send():
            try:
                if not bot.is_ready():
                    await bot.wait_until_ready()
                u = bot.get_user(int(discord_id_str)) or await bot.fetch_user(int(discord_id_str))
                if u: 
                    d_nick = getattr(u, 'display_name', None) or getattr(u, 'name', None)
                    if d_nick and user:
                        try:
                            cur_u = db.table("users").select("nick").eq("discord_id", discord_id_str).execute().data
                            if not cur_u or not cur_u[0].get("nick"):
                                db.table("users").update({"nick": d_nick}).eq("discord_id", discord_id_str).execute()
                        except Exception:
                            pass
                    await u.send(embed=discord.Embed(title="🔐 Webové ověření", description="Kliknutím na tlačítko níže se přihlásíte do interaktivní mapy a softwaru OIS IDPK.", color=0x38bdf8), view=WebAuthView(token, discord_id_str))
                    print(f"[AUTH] DM úspěšně naplánováno a odesláno uživateli {discord_id_str}")
                else:
                    print(f"[AUTH] Uživatel {discord_id_str} nebyl nalezen na Discordu.")
            except discord.errors.Forbidden:
                print(f"[AUTH] Uživatel {discord_id_str} má zablokované / vypnuté soukromé zprávy (DM) od bota!")
            except Exception as e:
                print(f"[AUTH] Nelze odeslat DM: {e}")
        
        b_loop = get_bot_loop()
        if b_loop: 
            asyncio.run_coroutine_threadsafe(send(), b_loop)
        else:
            print(f"[AUTH] Varování: bot.loop neběží / Discord bot není připojen.")
            
        return {"status": "success", "discord_id": discord_id_str}, 200
    except Exception as e:
        print(f"[AUTH] Chyba v process_web_auth_discord: {e}")
        return {"status": "error", "message": f"Došlo k chybě: {str(e)}"}, 500

def process_web_auth_email(email, intent, client_ip, nick=None, source='web'):
    if not source or source == 'web':
        if intent in ('app_login', 'app_signup'):
            source = 'launcher'
    if not _rate_limit_check(f'auth_email:{client_ip}', 6, 120):
        return {'status': 'error', 'message': 'Příliš mnoho pokusů o zaslání e-mailu. Zkuste to za chvíli.'}, 429
    email_str = str(email or '').strip().lower()
    nick_str = str(nick or '').strip()
    
    ok_email, err_email = validate_email_address(email_str)
    if not ok_email:
        return {"status": "error", "message": err_email}, 400
    if not _rate_limit_check(f'auth_email_to:{email_str}', 5, 600):
        try:
            note_mobile_anomaly("email_rate_limit", f"Per-email limit překročen, IP: `{client_ip}`")
        except Exception:
            pass
        return {'status': 'error', 'message': 'Příliš mnoho pokusů o zaslání kódu na tento e-mail. Zkuste to za chvíli.'}, 429
    db = get_db()
    if not db:
        return {"status": "error", "message": "Databáze není dostupná."}, 500
    
    try:
        user_rec = find_user_record(email_str)
        import time as _t
        token = f"{_secrets.randbelow(1000000):06d}"
        token_expiry = int(_t.time()) + 600
        _EMAIL_VERIFY_FAILS[email_str] = 0

        curr_auth_u = get_current_authenticated_user(db) if intent == 'link' else None
        if intent == 'link' and not curr_auth_u:
            return {"status": "error", "message": "Pro propojení e-mailu musíte být nejprve přihlášen."}, 401

        if user_rec and (user_rec.get("is_banned") or user_rec.get("is_deleted")):
            return {"status": "error", "message": "Tento účet je zablokován nebo smazán."}, 403

        if not user_rec:
            if intent == 'link' and curr_auth_u:
                _PENDING_REGISTRATIONS[email_str] = {
                    "email": email_str,
                    "nick": curr_auth_u.get("nick") or "Uživatel",
                    "token": token,
                    "expires_at": token_expiry,
                    "intent": "link",
                    "link_user_id": curr_auth_u.get("id"),
                    "created_at": _t.time()
                }
            else:
                # Pokud šlo o přihlášení (nikoli explicitní novou registraci se zadaným nickem)
                if intent in ('login', 'app_login', 'code') and not nick_str:
                    return {
                        "status": "not_found",
                        "error_type": "account_not_found",
                        "message": "Účet s tímto e-mailem nebyl nalezen. Zkontrolujte prosím správnost vašeho e-mailu, nebo si vytvořte nový účet."
                    }, 404

                # Nová registrace: validace přezdívky povinná
                if not nick_str:
                    return {"status": "error", "message": "Pro novou registraci přes e-mail je povinné zadat přezdívku (3 až 24 znaků)."}, 400
                ok_nick, err_nick = validate_nickname(nick_str, db=db)
                if not ok_nick:
                    return {"status": "error", "message": err_nick}, 400

                # Bezpečné: dočasně uložit do in-memory fronty, do DB se zapíše až po úspěšném ověření!
                _PENDING_REGISTRATIONS[email_str] = {
                    "email": email_str,
                    "nick": nick_str,
                    "token": token,
                    "expires_at": token_expiry,
                    "intent": intent,
                    "created_at": _t.time()
                }
        else:
            # Existující uživatel - přihlašovací kód
            if nick_str and not user_rec.get("nick"):
                ok_nick, err_nick = validate_nickname(nick_str, db=db)
                if ok_nick:
                    user_rec["nick"] = nick_str
                    try:
                        db.table("users").update({"nick": nick_str}).eq("email", email_str).execute()
                    except Exception:
                        pass
            user_rec["login_token"] = token
            user_rec["login_token_expires_at"] = token_expiry
            _save_user_to_backup(user_rec)
            try:
                if user_rec.get("id") is not None:
                    db.table("users").update({"login_token": token, "login_token_expires_at": token_expiry}).eq("id", user_rec.get("id")).execute()
                else:
                    db.table("users").update({"login_token": token, "login_token_expires_at": token_expiry}).eq("email", email_str).execute()
            except Exception as e_upd:
                print(f"[AUTH] DB token update warning ({email_str}): {e_upd}", flush=True)
        
        _EMAIL_AUTH_STATUS[email_str] = {
            "status": "waiting",
            "token": token.upper(),
            "nick": nick_str or (user_rec.get("nick") if user_rec else ""),
            "expires_at": token_expiry,
            "created_at": _t.time()
        }
        
        if send_magic_link_email(email_str, token, intent=intent, source=source):
            return {"status": "success"}, 200
        elif email_str in _EMAIL_REFUSED:
            return {"status": "error", "message": validate_email_address(email_str)[1]}, 400
        else:
            return {"status": "error", "message": "E-mail se nepodařilo odeslat. Zkontrolujte prosím nastavení SMTP nebo použijte přihlášení přes Discord."}, 500
    except Exception as e:
        print(f"[AUTH] Chyba v process_web_auth_email: {e}")
        return {"status": "error", "message": f"Došlo k chybě: {str(e)}"}, 500

@app.route('/api/auth/discord/request', methods=['POST'])
def web_auth_discord_request():
    client_ip = _get_client_ip()
    data = request.get_json(silent=True) or {}
    discord_id = data.get('discord_id') or data.get('discordId') or request.form.get('discord_id')
    res, code = process_web_auth_discord(discord_id, client_ip)
    return jsonify(res), code

@app.route('/api/auth/email/request', methods=['POST'])
def web_auth_email_request():
    client_ip = _get_client_ip()
    data = request.get_json(silent=True) or {}
    email = data.get('email') or request.form.get('email')
    nick = data.get('nick') or request.form.get('nick')
    intent = data.get('intent', 'login')
    source = data.get('source') or request.form.get('source') or ('launcher' if intent in ('app_login', 'app_signup') else 'web')
    res, code = process_web_auth_email(email, intent, client_ip, nick=nick, source=source)
    return jsonify(res), code

def _complete_discord_web_auth(db, discord_id: str, u: dict, cookie_token: str | None):
    if not u or u.get("is_banned") or u.get("is_deleted"):
        return jsonify({"status": "rejected", "message": "Účet je zablokován nebo smazán."}), 403
    if db and u.get("id") is not None:
        try:
            db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", u.get("id")).execute()
        except Exception:
            pass
    if db:
        curr_u = get_current_authenticated_user(db)
        if curr_u and not curr_u.get("is_banned") and not curr_u.get("is_deleted"):
            try:
                from session_manager import add_user_session
                if str(curr_u.get("id")) != str(u.get("id")):
                    app_id_c = int(curr_u.get("app_id") or 999999)
                    app_id_u = int(u.get("app_id") or 999999)
                    primary_u = curr_u if app_id_c <= app_id_u else u
                    secondary_u = u if app_id_c <= app_id_u else curr_u
                    kept_u = _merge_user_accounts(db, primary_u, secondary_u, extra_updates={"discord_id": str(discord_id), "login_token": ""})
                    if cookie_token:
                        add_user_session(db, kept_u, cookie_token, request)
                        _SESSION_CACHE[cookie_token] = (time.time(), kept_u)
                    return jsonify({"status": "approved", "linked": True})
                else:
                    cur_did = str(curr_u.get("discord_id") or "").strip()
                    if not cur_did or cur_did in ("None", "čeká na odpověd"):
                        db.table("users").update({"discord_id": str(discord_id), "login_token": ""}).eq("id", curr_u.get("id")).execute()
                        curr_u["discord_id"] = str(discord_id)
                        _save_user_to_backup(curr_u)
                        _invalidate_session_cache(user_id=curr_u.get("id"))
                    return jsonify({"status": "approved", "linked": True})
            except Exception:
                pass
    perm_token = _mint_session_for_user(db, u)
    resp = jsonify({"status": "approved", "token": perm_token})
    return _apply_web_and_admin_cookies(resp, u, perm_token)

@app.route('/api/auth/status')
def web_auth_status():
    discord_id = str(request.args.get('discord_id') or '').strip()
    cookie_token = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
    db = get_db()

    mem_status = _AUTH_TOKEN_STATUS.get(discord_id) if discord_id else None
    if mem_status == "approved":
        _AUTH_TOKEN_STATUS.pop(discord_id, None)
        user_obj = find_user_record(discord_id)
        if not user_obj:
            user_obj = {"discord_id": discord_id, "role": "User", "nick": f"Uživatel {discord_id[-4:]}"}
        return _complete_discord_web_auth(db, discord_id, user_obj, cookie_token)
    elif mem_status == "rejected":
        _AUTH_TOKEN_STATUS.pop(discord_id, None)
        return jsonify({"status": "rejected"})

    if db and discord_id:
        try:
            user = db.table("users").select("*").eq("discord_id", discord_id).execute().data
            if user:
                u = user[0]
                t = u.get("login_token")
                if t == "approved":
                    return _complete_discord_web_auth(db, discord_id, u, cookie_token)
                elif t == "rejected":
                    try: db.table("users").update({"login_token": ""}).eq("discord_id", discord_id).execute()
                    except Exception: pass
                    return jsonify({"status": "rejected"})
        except Exception: pass
    return jsonify({"status": "waiting"})

@app.route('/api/auth/finalize')
def web_auth_finalize():
    token = request.args.get('token')
    auth_type = request.args.get('type')
    intent = request.args.get('intent', 'login')
    cookie_token = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
    db = get_db()
    if db and token and auth_type == "email":
        token_upper = str(token).strip().upper()
        if _is_reserved_login_token(token_upper):
            return "Neplatný nebo expirovaný odkaz.", 400
        import time as _t
        u = None
        pending_key = None
        for k, p in list(_PENDING_REGISTRATIONS.items()):
            if str(p.get("token", "")).strip().upper() == token_upper:
                pending_key = k
                break
        if pending_key:
            pending = _PENDING_REGISTRATIONS.pop(pending_key)
            if _t.time() > pending.get("expires_at", 0):
                return "Odkaz vypršel (platnost 10 minut). Požádejte o nový odkaz.", 400
            if pending.get("intent") == "link" and pending.get("link_user_id"):
                db.table("users").update({"email": pending["email"]}).eq("id", pending["link_user_id"]).execute()
                _invalidate_session_cache(user_id=pending["link_user_id"])
                return redirect('/ucet')
            ok, user_rec, reason = ensure_user_in_db(email=pending["email"], nick=pending["nick"])
            if not ok or not user_rec:
                return f"Registrace selhala: {reason}", 500
            u = user_rec
        else:
            user = db.table("users").select("*").eq("login_token", token_upper).execute().data
            if user:
                u = user[0]
                token_exp = _safe_int(u.get('login_token_expires_at'))
                if token_exp <= 0 or _t.time() > token_exp:
                    db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", u.get("id")).execute()
                    return "Odkaz vypršel (platnost 10 minut). Požádejte o nový odkaz.", 400
                db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", u.get("id")).execute()
        if u:
            if u.get("is_banned") or u.get("is_deleted"):
                return "Tento účet je zablokován nebo smazán.", 403
            email = u.get("email")
            if intent == 'link':
                curr_u = get_current_authenticated_user(db)
                if curr_u and curr_u.get('id') != u.get('id'):
                    _merge_user_accounts(db, curr_u, u, extra_updates={"email": email})
                    return redirect('/ucet')
            perm_token = _mint_session_for_user(db, u)

            if u and u.get("email"):
                em_clean = str(u.get("email")).strip().lower()
                _EMAIL_AUTH_STATUS[em_clean] = {
                    "status": "approved",
                    "user": u,
                    "perm_token": perm_token,
                    "approved_at": _t.time()
                }
            
            status_text = "PŘIHLÁŠENO DO APLIKACE I NA WEB" if intent == 'app_login' else "PŘIHLÁŠENO NA WEB"
            
            # Nastavíme cookie přes Flask Response, ale vrátíme meta refresh stránku s animací
            from flask import make_response
            html_content = """
            <html>
            <head>
                <meta http-equiv="refresh" content="4;url=/ucet">
                <title>Úspěšné přihlášení</title>
                <style>
                    body { background-color: #0f172a; color: white; font-family: sans-serif; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; flex-direction: column; }
                    .success-checkmark { width: 80px; height: 115px; margin: 0 auto; }
                    .check-icon { width: 80px; height: 80px; position: relative; border-radius: 50%; box-sizing: content-box; border: 4px solid #4CAF50; }
                    .check-icon::before { top: 3px; left: -2px; width: 30px; transform-origin: 100% 50%; border-radius: 100px 0 0 100px; }
                    .check-icon::after { top: 0; left: 30px; width: 60px; transform-origin: 0 50%; border-radius: 0 100px 100px 0; animation: rotate-circle 4.25s ease-in; }
                    .check-icon::before, .check-icon::after { content: ''; height: 100px; position: absolute; background: #0f172a; transform: rotate(-45deg); }
                    .icon-line { height: 5px; background-color: #4CAF50; display: block; border-radius: 2px; position: absolute; z-index: 10; }
                    .icon-line.line-tip { top: 46px; left: 14px; width: 25px; transform: rotate(45deg); animation: icon-line-tip 0.75s; }
                    .icon-line.line-long { top: 38px; right: 8px; width: 47px; transform: rotate(-45deg); animation: icon-line-long 0.75s; }
                    .icon-circle { top: -4px; left: -4px; z-index: 10; width: 80px; height: 80px; border-radius: 50%; position: absolute; box-sizing: content-box; border: 4px solid rgba(76, 175, 80, .5); }
                    .icon-fix { top: 8px; width: 5px; left: 26px; z-index: 1; height: 85px; position: absolute; transform: rotate(-45deg); background-color: #0f172a; }
                    @keyframes icon-line-tip { 0% { width: 0; left: 1px; top: 19px; } 54% { width: 0; left: 1px; top: 19px; } 70% { width: 50px; left: -8px; top: 37px; } 84% { width: 17px; left: 21px; top: 48px; } 100% { width: 25px; left: 14px; top: 46px; } }
                    @keyframes icon-line-long { 0% { width: 0; right: 46px; top: 54px; } 65% { width: 0; right: 46px; top: 54px; } 84% { width: 55px; right: 0px; top: 35px; } 100% { width: 47px; right: 8px; top: 38px; } }
                    h2 { margin-top: 20px; font-weight: normal; }
                </style>
            </head>
            <body>
                <div class="success-checkmark">
                    <div class="check-icon">
                        <span class="icon-line line-tip"></span>
                        <span class="icon-line line-long"></span>
                        <div class="icon-circle"></div>
                        <div class="icon-fix"></div>
                    </div>
                </div>
                <h2>""" + status_text + """</h2>
                <script>
                    setTimeout(() => { window.location.href = '/ucet'; }, 4000);
                </script>
            </body>
            </html>
            """
            resp = make_response(html_content)
            return _apply_web_and_admin_cookies(resp, u, perm_token)
    return "Neplatný nebo expirovaný odkaz.", 400

@app.route('/api/auth/logout', methods=['POST'])
def web_auth_logout():
    tokens = [
        request.cookies.get('web_session_token'),
        request.cookies.get('admin_session_token'),
        request.headers.get('X-Session-Token'),
    ]
    auth_hdr = (request.headers.get('Authorization') or '').strip()
    if auth_hdr.lower().startswith('bearer '):
        tokens.append(auth_hdr[7:].strip())
    db = get_db()
    for tok in {str(t).strip() for t in tokens if t and str(t).strip()}:
        if db:
            try:
                from session_manager import remove_user_session_by_token
                remove_user_session_by_token(db, tok)
            except Exception:
                pass
        _invalidate_session_cache(token=tok)
        _revoke_session_token(tok)
    resp = jsonify({"status": "success"})
    return _clear_auth_session_cookies(resp)

def _extract_request_session_token(allow_body: bool = True) -> str:
    auth_hdr = (request.headers.get('Authorization') or '').strip()
    if auth_hdr.lower().startswith('bearer '):
        tok = auth_hdr[7:].strip()
        if tok and not _is_session_token_revoked(tok):
            return tok
    hdr_tok = (request.headers.get('X-Session-Token') or '').strip()
    if hdr_tok and not _is_session_token_revoked(hdr_tok):
        return hdr_tok
    cookie_tok = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token') or ''
    if cookie_tok:
        ct = str(cookie_tok).strip()
        if ct and not _is_session_token_revoked(ct):
            return ct
    if allow_body and request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        body_data = request.get_json(silent=True)
        if isinstance(body_data, dict) and body_data.get('web_session_token'):
            return str(body_data.get('web_session_token')).strip()
        form_tok = request.form.get('web_session_token')
        if form_tok:
            return str(form_tok).strip()
    return ''

def get_current_authenticated_user(db=None):
    if db is None:
        db = get_db()
    cookie_token = _extract_request_session_token(allow_body=True)
    u = None
    if cookie_token:
        if cookie_token.startswith("lt1."):
            u = _verify_launcher_session_token(cookie_token, db)
            if u:
                _SESSION_CACHE[cookie_token] = (time.time(), u)
                return u
            _SESSION_CACHE.pop(cookie_token, None)
            cookie_token = ''
    if cookie_token:
        u = get_cached_session_user(cookie_token)
        if not u and db:
            try:
                from session_manager import find_user_by_session_token
                u = find_user_by_session_token(db, cookie_token)
            except Exception:
                pass
            if not u and len(cookie_token) >= 16:
                try:
                    u_data = db.table("users").select("*").eq("web_session_token", cookie_token).execute().data
                    if u_data:
                        u = u_data[0]
                except Exception:
                    pass
        if u and cookie_token:
            _SESSION_CACHE[cookie_token] = (time.time(), u)

    if not u and session.get('logged_in') and session.get('discord_id') and db:
        did_s = str(session.get('discord_id')).strip()
        if did_s and did_s != 'čeká na odpověd':
            try:
                u_data = db.table("users").select("*").eq("discord_id", did_s).execute().data
                if u_data:
                    u = u_data[0]
            except Exception:
                pass

    if not u and session.get('offline_mode'):
        u = {
            "id": 999999,
            "nick": session.get('discord_nick', 'Admin'),
            "email": "admin@datacore.cz",
            "role": session.get('role', 'DEV'),
            "discord_id": str(session.get('discord_id', '100000000000000000')),
            "app_id": "OFFLINE_ADMIN",
            "dashboard_access": True,
            "dashboard_level": session.get('dashboard_level', 'superadmin')
        }
    if u and (u.get("is_banned") or u.get("is_deleted")):
        return None
    return u


def get_session_user_fresh(flask_session):
    """Čerstvý lookup uživatele z DB podle Flask session (discord_id), bez 2min cache."""
    if not flask_session or not flask_session.get("logged_in"):
        return None
    db = get_db()
    if not db:
        return None
    did = str(flask_session.get("discord_id") or "").strip()
    if not did or did == "čeká na odpověd":
        return None
    try:
        u_data = db.table("users").select("*").eq("discord_id", did).execute().data
        if u_data:
            u = u_data[0]
            if u.get("is_banned") or u.get("is_deleted"):
                return None
            return u
    except Exception:
        pass
    return None


init_mobilni_app(
    app,
    get_cached_session_user=get_cached_session_user,
    get_current_authenticated_user=get_current_authenticated_user,
    get_setting=get_cached_setting,
    is_admin_bypass_active=is_admin_bypass_active,
    admin_bypass_bar=ADMIN_BYPASS_BAR,
    render_error_page=render_error_page,
    on_anomaly=_report_mobile_anomaly,
    # NOVÉ dle handoffu 15-12:
    invalidate_session_cache=_invalidate_session_cache,
    get_client_ip=_get_client_ip,
    get_session_user_fresh=get_session_user_fresh,
)


def _is_user_admin(u, min_level: str = 'admin') -> bool:
    if not u or u.get('is_banned') or u.get('is_deleted'):
        return False
    if u.get('app_id') == 'OFFLINE_ADMIN':
        lvl = str(u.get('dashboard_level') or 'superadmin').lower()
        return DASH_LEVEL_ORDER.get(lvl, 0) >= DASH_LEVEL_ORDER.get(min_level, 2)
    did = str(u.get('discord_id') or '').strip()
    if did in ("714856037042585641", "1219661445763661854"):
        return True
    role_tokens = {r.strip().upper() for r in re.split(r'[,;\s]+', str(u.get('role') or '')) if r.strip()}
    if role_tokens & {'SA', 'SUPERADMIN', 'DEV', 'DEVELOPER', 'ADMIN', 'SM'}:
        if min_level == 'superadmin' and not (role_tokens & {'SA', 'SUPERADMIN', 'DEV'}):
            pass
        else:
            return True
    if u.get('dashboard_access'):
        lvl = str(u.get('dashboard_level') or 'admin').lower()
        return DASH_LEVEL_ORDER.get(lvl, 0) >= DASH_LEVEL_ORDER.get(min_level, 2)
    return False

@app.route('/api/auth/me')
def web_auth_me():
    user = get_current_authenticated_user()
    if user:
        name = user.get("nick") or user.get("email") or "Uživatel"
        avatar = user.get("avatar_url") or ""
        app_id = user.get("app_id") or user.get("id")
        role = user.get("role") or "User"
        return jsonify({
            "status": "success",
            "name": name,
            "avatar": avatar,
            "app_id": app_id,
            "role": role,
            "user": {
                "id": user.get("id"),
                "app_id": app_id,
                "role": role,
                "discord_id": user.get("discord_id"),
                "email": user.get("email"),
                "nick": user.get("nick"),
                "avatar_url": avatar
            }
        })
    return jsonify({"status": "unauthorized"}), 401

@app.route('/api/auth/session_bridge', methods=['GET', 'POST'])
def web_auth_session_bridge():
    """Znovu nastaví cookie web_session_token, pokud je uživatel přihlášen jinou cestou
    (admin_session_token, hlavička Bearer/X-Session-Token, Flask session).

    Používá mobilní aplikace a mapa: hlavní web ukazoval profilovku (ověření přes /api/auth/me),
    ale část systému četla jen cookie web_session_token a hlásila „nejste přihlášen“."""
    user = get_current_authenticated_user()
    if not user:
        return jsonify({"status": "unauthorized"}), 401
    tok = _extract_request_session_token(allow_body=False) or str(user.get("web_session_token") or "").strip()
    resp = jsonify({"status": "success", "name": user.get("nick") or user.get("email") or "Uživatel",
                    "has_token": bool(tok), "role": user.get("role") or "User"})
    if tok:
        _is_secure = bool(request.is_secure or request.headers.get('X-Forwarded-Proto', '') == 'https')
        resp.set_cookie('web_session_token', tok, max_age=30 * 86400, path='/', secure=_is_secure, httponly=True, samesite='Lax')
    resp.headers['Cache-Control'] = 'no-store'
    return resp

@app.route('/api/auth/email/magic', methods=['POST'])
def api_auth_email_magic():
    client_ip = _get_client_ip()
    if not _rate_limit_check(f'email_magic:{client_ip}', 12, 120):
        return jsonify({"ok": False, "status": "error", "message": "Příliš mnoho pokusů. Zkuste to za chvíli."}), 429
    data = request.get_json(silent=True) or {}
    token = str(data.get('token') or request.args.get('token') or '').strip().upper()
    email = str(data.get('email') or request.args.get('email') or '').strip().lower()
    sig = str(data.get('sig') or request.args.get('sig') or '').strip()
    if not token or _is_reserved_login_token(token):
        return jsonify({"ok": False, "status": "error", "message": "Neplatný ověřovací kód."}), 400
    if not email or not _verify_email_magic_sig(email, token, sig):
        return jsonify({"ok": False, "status": "error", "message": "Neplatný nebo poškozený ověřovací odkaz."}), 403
    try:
        import time as _t
        db = get_db()
        u = None
        perm_token = None
        _cache_key = f"{email}:{token}"

        # 0. Zkontrolovat v cache nedávno ověřených tokenů (do 15 minut)
        cached = _RECENTLY_VERIFIED_TOKENS.get(_cache_key)
        if cached and (_t.time() - cached.get("time", 0)) < 900:
            u = cached.get("user")
            perm_token = cached.get("perm_token")

        if not u:
            # 1. Hledat v _PENDING_REGISTRATIONS
            p = _PENDING_REGISTRATIONS.get(email)
            if p and str(p.get("token", "")).strip().upper() == token:
                pending = _PENDING_REGISTRATIONS.pop(email)
                if _t.time() > pending.get("expires_at", 0):
                    return jsonify({"ok": False, "status": "error", "message": "Platnost ověření vypršela."}), 410
                if pending.get("intent") == "link" and pending.get("link_user_id") and db:
                    db.table("users").update({"email": pending["email"]}).eq("id", pending["link_user_id"]).execute()
                    linked_rows = db.table("users").select("*").eq("id", pending["link_user_id"]).execute().data
                    u = linked_rows[0] if linked_rows else None
                else:
                    ok, user_rec, reason = ensure_user_in_db(email=pending["email"], nick=pending["nick"])
                    if not ok or not user_rec:
                        return jsonify({"ok": False, "status": "error", "message": f"Registrace selhala: {reason}"}), 500
                    u = user_rec
            else:
                if db:
                    try:
                        user = db.table("users").select("*").eq("email", email).execute().data or []
                        for cand in user:
                            if str(cand.get("login_token") or "").strip().upper() == token:
                                exp = _safe_int(cand.get('login_token_expires_at'))
                                if exp <= 0 or _t.time() > exp:
                                    try: db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", cand.get("id")).execute()
                                    except Exception: pass
                                    return jsonify({"ok": False, "status": "error", "message": "Platnost ověření vypršela."}), 410
                                try: db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", cand.get("id")).execute()
                                except Exception: pass
                                u = cand
                                break
                    except Exception as e_dbm:
                        print(f"[EMAIL MAGIC DB ERR] {e_dbm}", flush=True)
                if not u:
                    for bu in _get_fallback_users():
                        if str(bu.get("email") or "").strip().lower() == email and str(bu.get("login_token", "")).strip().upper() == token:
                            exp = _safe_int(bu.get('login_token_expires_at'))
                            if exp > 0 and _t.time() <= exp:
                                bu["login_token"] = ""
                                bu["login_token_expires_at"] = 0
                                _save_user_to_backup(bu)
                                u = bu
                            break
                if not u:
                    st_mem = _EMAIL_AUTH_STATUS.get(email)
                    if st_mem and st_mem.get("status") == "waiting" and str(st_mem.get("token", "")).strip().upper() == token:
                        if _t.time() <= int(st_mem.get("expires_at") or 0):
                            cand_mem = find_user_record(email)
                            if cand_mem:
                                u = cand_mem
                if not u:
                    return jsonify({"ok": False, "status": "error", "message": "Odkaz nebo kód vypršel nebo je neplatný."}), 404

        if u.get("is_banned") or u.get("is_deleted"):
            return jsonify({"ok": False, "status": "error", "message": "Tento účet je zablokován nebo smazán."}), 403

        if not perm_token:
            perm_token = _mint_session_for_user(db, u)

        _RECENTLY_VERIFIED_TOKENS[_cache_key] = {
            "time": _t.time(),
            "user": u,
            "perm_token": perm_token,
            "email": u.get("email")
        }

        if u and u.get("email"):
            em_clean = str(u.get("email")).strip().lower()
            _EMAIL_AUTH_STATUS[em_clean] = {
                "status": "approved",
                "user": u,
                "perm_token": perm_token,
                "approved_at": _t.time()
            }

        name = u.get("nick") or u.get("email") or "Uživatel"
        resp = jsonify({
            "ok": True,
            "status": "success",
            "name": name,
            "email": u.get("email")
        })
        return _apply_web_and_admin_cookies(resp, u, perm_token)
    except Exception as e:
        return jsonify({"ok": False, "status": "error", "message": str(e)}), 500

# ═══════════════════════════════════════════════════════════════════════════════
# NOVÝ WEB: AUTH & STATS COMPATIBILITY ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════════════

def _with_live_fields(data):
    """Přidá k (cachovaným) statistikám údaje, které se musí měnit okamžitě: kolik hráčů je právě online."""
    out = dict(data or {})
    try:
        now = time.time()
        with _LIVE_LOCK:
            out["online_now"] = len([1 for t in _LAST_SEEN.values() if now - t <= 150])
    except Exception:
        out["online_now"] = 0
    return out

@app.route('/api/stats/summary', methods=['GET', 'OPTIONS'])
def api_stats_summary():
    if request.method == 'OPTIONS':
        return jsonify({})
    
    now_ts = time.time()
    # 1. Paměťová cache na 120 sekund (drasticky snižuje Egress a Log Ingestion na Supabase!)
    try:
        from cloudflare_d1 import get_d1_protection_tier as _gpt
        _t = int(_gpt() or 0)
    except Exception:
        _t = 0
    _ttl = 300 if _t == 0 else 900 if _t == 1 else 1800   # adaptivní cache: šetří čtení z D1
    if _STATS_SUMMARY_CACHE["data"] and (now_ts - _STATS_SUMMARY_CACHE["ts"] < _ttl):
        resp = jsonify(_with_live_fields(_STATS_SUMMARY_CACHE["data"]))
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        return resp
    
    try:
        all_users = []
        db = get_db()
        _d1_sum = None
        try:
            from cloudflare_d1 import get_d1_client
            _d1_sum = get_d1_client()
        except Exception:
            _d1_sum = None

        if _d1_sum:
            try:
                all_users = _d1_sum.execute("SELECT id, discord_id, email, app_id, nick, total_time, launch_count, avatar_url FROM users", essential=True) or []
            except Exception:
                all_users = []
        if not all_users and db:
            try:
                all_users = db.table("users").select("id, discord_id, email, app_id, nick, total_time, launch_count, avatar_url").execute().data or []
            except Exception as e_u:
                print(f"[STATS USERS] Fallback na lokální zálohu: {e_u}", flush=True)
                all_users = _get_fallback_users()
        if not all_users:
            all_users = _get_fallback_users()

        nick_map = {}
        canonical_user_key = {}
        for u in all_users:
            u_nick = _best_nick(u)
            ukeys = _get_user_app_keys(u)
            canon_k = ukeys[0] if ukeys else str(u.get('discord_id') or u.get('id') or '')
            for k in ukeys:
                nick_map[str(k)] = u_nick
                canonical_user_key[str(k)] = canon_k
            if u.get('discord_id'):
                nick_map[str(u.get('discord_id'))] = u_nick
        
        # Minuty, které jsou zatím jen v paměti (zapisují se do DB po 5-10 min) – ať se hodiny zvyšují průběžně
        _pending_by_did = {}
        try:
            with _APP_PING_LOCK:
                for _bk, _be in _APP_PING_BUFFER.items():
                    _pd = _bk.rsplit(":", 1)[0] if ":" in _bk else _bk
                    _pending_by_did[_pd] = _pending_by_did.get(_pd, 0) + int(_be.get("pending_mins") or 0)
        except Exception:
            _pending_by_did = {}

        def _user_total_minutes(u):
            base = int(u.get('total_time') or 0)
            extra = 0
            for _k in _get_user_app_keys(u):
                extra += _pending_by_did.get(_k, 0)
            return base + extra

        # TOP 5 čas (hodnota v MINUTÁCH – web ji zobrazí jako „45 min“ / „3 h 20 min“)
        valid_time_users = [u for u in all_users if _user_total_minutes(u) > 0]
        top_time_users = sorted(valid_time_users, key=_user_total_minutes, reverse=True)[:5]
        time_list = [[_best_nick(u), _user_total_minutes(u)] for u in top_time_users]

        # Získání dat z lokální databáze pro sloučení
        local_s = {}
        try:
            from local_db import local_get_stats
            local_s = local_get_stats()
        except Exception: pass

        # TOP lines & stops (Local DB + Cloudflare D1)
        merged_lines = {}
        merged_stops = {}
        for ln, cnt in local_s.get('lines', {}).items():
            merged_lines[ln] = max(merged_lines.get(ln, 0), int(cnt or 0))
        for sn, cnt in local_s.get('stops', {}).items():
            merged_stops[sn] = max(merged_stops.get(sn, 0), int(cnt or 0))

        top_lines_rows = []
        top_stops_rows = []
        if _d1_sum:
            try:
                top_lines_rows = _d1_sum.execute("SELECT line_name, play_count FROM stats_lines ORDER BY play_count DESC LIMIT 200", essential=True) or []
            except Exception:
                top_lines_rows = []
            try:
                top_stops_rows = _d1_sum.execute("SELECT stop_name, announce_count FROM stats_stops ORDER BY announce_count DESC LIMIT 300", essential=True) or []
            except Exception:
                top_stops_rows = []
        elif db:
            try:
                top_lines_rows = db.table("stats_lines").select("line_name, play_count").order("play_count", desc=True).limit(200).execute().data or []
            except Exception: pass
            try:
                top_stops_rows = db.table("stats_stops").select("stop_name, announce_count").order("announce_count", desc=True).limit(300).execute().data or []
            except Exception: pass

        for l in top_lines_rows:
            ln = l.get('line_name')
            if ln: merged_lines[ln] = max(merged_lines.get(ln, 0), int(l.get('play_count') or 0))
        for s in top_stops_rows:
            sn = s.get('stop_name')
            if sn: merged_stops[sn] = max(merged_stops.get(sn, 0), int(s.get('announce_count') or 0))
            
        toplines_list = [[ln, cnt] for ln, cnt in sorted(merged_lines.items(), key=lambda x: x[1], reverse=True)]
        topstops_list = [[sn, cnt] for sn, cnt in sorted(merged_stops.items(), key=lambda x: x[1], reverse=True)]
        
        player_line_counts = {}
        for did, lines_dict in local_s.get('user_lines', {}).items():
            if did and did != 'None':
                ck = canonical_user_key.get(str(did), str(did))
                local_u_sum = sum(int(c or 0) for c in lines_dict.values())
                player_line_counts[ck] = max(player_line_counts.get(ck, 0), local_u_sum)

        player_stop_counts = {}
        for did, stops_dict in local_s.get('user_stops', {}).items():
            if did and did != 'None':
                ck = canonical_user_key.get(str(did), str(did))
                local_s_sum = sum(int(c or 0) for c in stops_dict.values())
                player_stop_counts[ck] = max(player_stop_counts.get(ck, 0), local_s_sum)

        user_lines_data = []
        user_stops_data = []
        if _d1_sum:
            try:
                user_lines_data = _d1_sum.execute("SELECT discord_id, play_count FROM user_stats_lines", essential=True) or []
            except Exception:
                user_lines_data = []
            try:
                user_stops_data = _d1_sum.execute("SELECT discord_id, announce_count FROM user_stats_stops", essential=True) or []
            except Exception:
                user_stops_data = []
        elif db:
            try:
                user_lines_data = db.table("user_stats_lines").select("discord_id, play_count").execute().data or []
            except Exception: pass
            try:
                user_stops_data = db.table("user_stats_stops").select("discord_id, announce_count").execute().data or []
            except Exception: pass

        db_u_lines = {}
        for ul in user_lines_data:
            did = str(ul.get('discord_id') or '')
            if did and did != 'None':
                ck = canonical_user_key.get(did, did)
                db_u_lines[ck] = db_u_lines.get(ck, 0) + int(ul.get('play_count') or 0)
        for ck, cnt in db_u_lines.items():
            player_line_counts[ck] = max(player_line_counts.get(ck, 0), cnt)

        db_u_stops = {}
        for us in user_stops_data:
            did = str(us.get('discord_id') or '')
            if did and did != 'None':
                ck = canonical_user_key.get(did, did)
                db_u_stops[ck] = db_u_stops.get(ck, 0) + int(us.get('announce_count') or 0)
        for ck, cnt in db_u_stops.items():
            player_stop_counts[ck] = max(player_stop_counts.get(ck, 0), cnt)

        lines_list = [[nick_map.get(did, 'Hráč'), count] for did, count in sorted(player_line_counts.items(), key=lambda x: x[1], reverse=True)[:5]]
        stops_list = [[nick_map.get(did, 'Hráč'), count] for did, count in sorted(player_stop_counts.items(), key=lambda x: x[1], reverse=True)[:5]]
        
        # TOP 5 launches (počet spuštění)
        valid_launch_users = [u for u in all_users if int(u.get('launch_count') or 0) > 0]
        top_launch_users = sorted(valid_launch_users, key=lambda x: int(x.get('launch_count') or 0), reverse=True)[:5]
        launches_list = [[_best_nick(u), int(u.get('launch_count') or 0)] for u in top_launch_users]

        # Dnešní statistiky: relace z DB + živé relace z paměti (ještě nezapsané / probíhající)
        today_str = get_prague_time().strftime("%d.%m.%Y")
        sessions_today = []
        if db:
            try:
                sessions_today = db.table("app_sessions").select("session_id, discord_id, start_time, end_time").like("start_time", f"{today_str}%").execute().data or []
            except Exception: pass

        def _parse_dt(txt):
            for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M"):
                try:
                    return datetime.strptime(str(txt), fmt)
                except Exception:
                    continue
            return None

        _prague = ZoneInfo('Europe/Prague')
        _today_date = get_prague_time().date()
        day_sessions = {}   # klíč relace -> (canonical user key, start_dt, minuty)
        for s_row in sessions_today:
            try:
                did = str(s_row.get('discord_id') or '')
                if not did or did == 'None':
                    continue
                st = _parse_dt(s_row.get('start_time')); et = _parse_dt(s_row.get('end_time')) or st
                if not st or st.date() != _today_date:
                    continue
                mins = max(0, int((et - st).total_seconds() / 60)) if et else 0
                sid = str(s_row.get('session_id') or f"db_{did}_{s_row.get('start_time')}")
                day_sessions[sid] = (canonical_user_key.get(did, did), st, mins)
            except Exception:
                pass
        try:
            with _LIVE_LOCK:
                _live_copy = {k: dict(v) for k, v in _LIVE_SESSIONS.items()}
        except Exception:
            _live_copy = {}
        for sid, e in _live_copy.items():
            try:
                st = datetime.fromtimestamp(e["start"], _prague).replace(tzinfo=None)
                if st.date() != _today_date:
                    continue
                en = datetime.fromtimestamp(e["last"], _prague).replace(tzinfo=None)
                live_mins = max(0, int((en - st).total_seconds() / 60))
                did = str(e["did"])
                prev = day_sessions.get(sid)
                day_sessions[sid] = (canonical_user_key.get(did, did), st, max(live_mins, prev[2] if prev else 0))
            except Exception:
                pass

        today_user_mins = {}
        today_user_launches = {}
        hour_hist = {}
        for ck, st, mins in day_sessions.values():
            today_user_launches[ck] = today_user_launches.get(ck, 0) + 1
            today_user_mins[ck] = today_user_mins.get(ck, 0) + mins
            hour_hist[st.hour] = hour_hist.get(st.hour, 0) + 1

        def _nick_for(ck):
            return nick_map.get(str(ck)) or "Hráč"

        top_t = max(today_user_mins, key=today_user_mins.get) if today_user_mins else None
        top_l = max(today_user_launches, key=today_user_launches.get) if today_user_launches else None
        peak_hour = max(hour_hist, key=hour_hist.get) if hour_hist else None
        today_info = {
            "top_time_nick": _nick_for(top_t) if top_t is not None and today_user_mins.get(top_t, 0) > 0 else None,
            "top_time_val": today_user_mins.get(top_t, 0) if top_t is not None else 0,
            "top_launch_nick": _nick_for(top_l) if top_l is not None else None,
            "top_launch_val": today_user_launches.get(top_l, 0) if top_l is not None else 0,
            "active_players": len(today_user_launches),
            "sessions": len(day_sessions),
            "total_minutes": sum(today_user_mins.values()),
            "peak_hour": peak_hour,
        }

        total_lines_sum = sum(merged_lines.values())
        total_stops_sum = sum(merged_stops.values())
        total_minutes = sum(_user_total_minutes(u) for u in all_users)
        total_hours = round(total_minutes / 60)
        total_launches = sum(int(u.get('launch_count') or 0) for u in all_users)
        active_users_count = len(all_users)
        avg_session_min = round(total_minutes / total_launches) if total_launches else 0

        result = {
            "toplines": toplines_list,
            "topstops": topstops_list,
            "lines": lines_list,
            "stops": stops_list,
            "time": time_list,
            "launches": launches_list,
            "today": today_info,
            "total_lines": total_lines_sum,
            "total_stops": total_stops_sum,
            "total_users": active_users_count,
            "total_hours": total_hours,
            "total_minutes": total_minutes,
            "avg_session_min": avg_session_min,
            "total_launches": total_launches
        }
        _STATS_SUMMARY_CACHE["ts"] = now_ts
        _STATS_SUMMARY_CACHE["data"] = result
        try:
            with open(_SUMMARY_BACKUP_FILE, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
        except Exception: pass

        resp = jsonify(_with_live_fields(result))
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        return resp
    except Exception as e_all:
        print(f"[SUMMARY ERROR] Fallback na zálohu: {e_all}", flush=True)
        if _STATS_SUMMARY_CACHE["data"]:
            resp = jsonify(_STATS_SUMMARY_CACHE["data"])
            resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            return resp
        fallback = _get_fallback_summary()
        if fallback:
            resp = jsonify(fallback)
            resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            return resp
        return jsonify({})

@app.route('/api/auth/discord/start', methods=['POST'])
def api_auth_discord_start():
    client_ip = _get_client_ip()
    data = request.get_json(silent=True) or {}
    discord_id = str(data.get('discordId') or data.get('discord_id') or '').strip()
    if not discord_id:
        return jsonify({"ok": False, "error": "Chybí Discord ID."}), 400
    res, code = process_web_auth_discord(discord_id, client_ip)
    if res.get('status') == 'success':
        return jsonify({"ok": True, "discordId": str(discord_id)})
    return jsonify({"ok": False, "error": res.get('message', 'Chyba')}), code

@app.route('/api/auth/discord/status', methods=['POST', 'GET'])
def api_auth_discord_status():
    data = request.get_json(silent=True) or {}
    discord_id = str(data.get('discordId') or data.get('discord_id') or request.args.get('discord_id') or '').strip()
    db = get_db()
    if not db or not discord_id:
        return jsonify({"confirmed": False})
    mem = _AUTH_TOKEN_STATUS.get(discord_id)
    user = db.table("users").select("*").eq("discord_id", discord_id).execute().data
    u = user[0] if user else None
    if mem == "rejected":
        _AUTH_TOKEN_STATUS.pop(discord_id, None)
        return jsonify({"confirmed": False, "rejected": True})
    if u and (mem == "approved" or u.get('login_token') == 'approved'):
        _AUTH_TOKEN_STATUS.pop(discord_id, None)
        if u.get("is_banned") or u.get("is_deleted"):
            return jsonify({"confirmed": False, "error": "Účet je zablokován nebo smazán."}), 403
        try:
            db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", u.get("id")).execute()
        except Exception:
            pass
        new_token = _mint_session_for_user(db, u)
        resp = jsonify({
            "confirmed": True,
            "name": u.get('nick') or f"Discord {discord_id}",
            "avatar": u.get('avatar_url')
        })
        return _apply_web_and_admin_cookies(resp, u, new_token)
    return jsonify({"confirmed": False})

def _resolve_discord_dm_user(identifier):
    """Najde uživatele pro DM kód podle Discord ID, přezdívky nebo app_id."""
    target = str(identifier or "").strip()
    if not target:
        return None
    try:
        user = find_user_record(target)
    except Exception:
        user = None
    if not user:
        return None
    did = str(user.get("discord_id") or "").strip()
    if not did.isdigit():
        return None
    return user


def process_web_auth_discord_dm(identifier, client_ip):
    """Pošle 6místný přihlašovací kód do soukromé zprávy na Discordu (mobilní aplikace)."""
    import time as _t
    if not _rate_limit_check(f'discord_dm_start:{client_ip}', 5, 120):
        try:
            note_mobile_anomaly("discord_dm_rate_limit", f"IP: `{client_ip}`")
        except Exception:
            pass
        return {"status": "error", "message": "Příliš mnoho pokusů. Zkuste to za chvíli."}, 429
    user = _resolve_discord_dm_user(identifier)
    if not user:
        return {"status": "error", "message": "Účet jsme nenašli. Zkontroluj Discord ID nebo přezdívku — musíš mít účet propojený s Discordem."}, 404
    if user.get("is_banned") or user.get("is_deleted"):
        return {"status": "error", "message": "Tento účet je zablokovaný nebo smazaný."}, 403
    discord_id = str(user.get("discord_id"))
    if not _rate_limit_check(f'discord_dm_to:{discord_id}', 3, 600):
        return {"status": "error", "message": "Na tento účet už jsme kód poslali. Počkej prosím chvíli a zkus to znovu."}, 429
    db = get_db()
    if not db:
        return {"status": "error", "message": "Databáze není dostupná."}, 500
    code = f"{_secrets.randbelow(1000000):06d}"
    expiry = int(_t.time()) + 600
    try:
        db.table("users").update({"login_token": code, "login_token_expires_at": expiry}).eq("id", user.get("id")).execute()
    except Exception as e:
        return {"status": "error", "message": f"Databáze není dostupná: {e}"}, 500
    _EMAIL_VERIFY_FAILS[f"discord:{discord_id}"] = 0

    async def _send_dm():
        u = bot.get_user(int(discord_id)) or await bot.fetch_user(int(discord_id))
        if not u:
            raise RuntimeError("Discord uživatel nenalezen")
        embed = discord.Embed(
            title="🔐 Přihlášení do mobilní aplikace OIS IDPK",
            description=(
                "Někdo požádal o přihlášení do mobilní aplikace pod tvým účtem.\n\n"
                f"**Tvůj ověřovací kód:**\n### {code}\n\n"
                "Zadej ho v mobilní aplikaci. Kód je platný 10 minut.\n"
                f"**IP adresa žadatele:** `{client_ip}`\n"
                "Pokud jsi to nebyl ty, kód nikomu neposílej a nic nedělej — bez něj se nikdo nepřihlásí."
            ),
            color=0x38bdf8,
        )
        await u.send(embed=embed)

    try:
        b_loop = get_bot_loop()
        if not b_loop:
            raise RuntimeError("Bot neběží")
        fut = asyncio.run_coroutine_threadsafe(_send_dm(), b_loop)
        fut.result(timeout=15)
    except Exception as e:
        try:
            db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", user.get("id")).eq("login_token", code).execute()
        except Exception:
            pass
        print(f"[AUTH] Discord DM kód se nepodařilo odeslat: {e}", flush=True)
        return {"status": "error", "message": "Ověřovací zprávu se nepodařilo poslat. Zkontroluj, že máš na Discordu povolené soukromé zprávy od členů serveru a jsi na našem serveru."}, 502
    return {"status": "success", "nick": user.get("nick") or ""}, 200


@app.route('/api/auth/discord-dm/start', methods=['POST'])
def api_auth_discord_dm_start():
    client_ip = _get_client_ip()
    data = request.get_json(silent=True) or {}
    identifier = str(data.get('discord_id') or data.get('identifier') or data.get('nick') or '').strip()
    if not identifier:
        return jsonify({"ok": False, "error": "Chybí Discord ID nebo přezdívka."}), 400
    res, code = process_web_auth_discord_dm(identifier, client_ip)
    if res.get('status') == 'success':
        return jsonify({"ok": True, "nick": res.get("nick") or ""})
    return jsonify({"ok": False, "error": res.get('message', 'Chyba')}), code


@app.route('/api/auth/discord-dm/verify', methods=['POST'])
def api_auth_discord_dm_verify():
    import time as _t
    data = request.get_json(silent=True) or {}
    identifier = str(data.get('discord_id') or data.get('identifier') or '').strip()
    code_in = str(data.get('code') or '').strip()
    if not identifier or not code_in or _is_reserved_login_token(code_in):
        return jsonify({"ok": False, "error": "Chybí Discord ID nebo platný ověřovací kód.", "reason": "code"}), 400
    client_ip = _get_client_ip()
    user0 = _resolve_discord_dm_user(identifier)
    if not user0:
        return jsonify({"ok": False, "error": "Účet jsme nenašli.", "reason": "code"}), 404
    discord_id = str(user0.get("discord_id"))
    if not _rate_limit_check(f'discord_dm_verify:{client_ip}:{discord_id}', 10, 300):
        try:
            note_mobile_anomaly("discord_dm_verify_rate_limit", f"IP: `{client_ip}`")
        except Exception:
            pass
        return jsonify({"ok": False, "error": "Příliš mnoho pokusů. Zkuste to prosím za chvíli.", "reason": "code"}), 429
    db = get_db()
    if not db:
        return jsonify({"ok": False, "error": "Databáze není dostupná.", "reason": "code"}), 500
    try:
        rows = db.table("users").select("*").eq("id", user0.get("id")).execute().data or []
    except Exception:
        rows = []
    if not rows:
        return jsonify({"ok": False, "error": "Účet jsme nenašli.", "reason": "code"}), 404
    user = rows[0]
    expected = str(user.get("login_token") or "").strip()
    exp = _safe_int(user.get("login_token_expires_at"))
    fails_key = f"discord:{discord_id}"
    if not expected or _is_reserved_login_token(expected):
        return jsonify({"ok": False, "error": "Kód je neplatný nebo již vypršel. Nech si poslat nový.", "reason": "expired"}), 400
    if exp and _t.time() > exp:
        try:
            db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", user.get("id")).execute()
        except Exception:
            pass
        _EMAIL_VERIFY_FAILS.pop(fails_key, None)
        return jsonify({"ok": False, "error": "Kód vypršel. Nech si poslat nový.", "reason": "expired"}), 400
    if code_in != expected:
        fails = _EMAIL_VERIFY_FAILS.get(fails_key, 0) + 1
        _EMAIL_VERIFY_FAILS[fails_key] = fails
        if fails >= 5:
            try:
                db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", user.get("id")).execute()
            except Exception:
                pass
            _EMAIL_VERIFY_FAILS.pop(fails_key, None)
            try:
                note_mobile_anomaly("discord_dm_verify_fails", f"IP: `{client_ip}`")
            except Exception:
                pass
            return jsonify({"ok": False, "error": "Příliš mnoho neplatných pokusů. Nech si poslat nový kód.", "reason": "code"}), 429
        return jsonify({"ok": False, "error": "Zadaný kód nesouhlasí.", "reason": "code"}), 400
    if user.get("is_banned") or user.get("is_deleted"):
        try:
            db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", user.get("id")).execute()
        except Exception:
            pass
        return jsonify({"ok": False, "error": "Tento účet je zablokovaný nebo smazaný.", "reason": "code"}), 403
    try:
        db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", user.get("id")).execute()
    except Exception:
        pass
    _EMAIL_VERIFY_FAILS.pop(fails_key, None)
    perm_token = _mint_session_for_user(db, user)
    resp = jsonify({"ok": True, "name": user.get("nick") or "", "role": user.get("role") or ""})
    return _apply_web_and_admin_cookies(resp, user, perm_token)


@app.route('/api/auth/email/start', methods=['POST'])
def api_auth_email_start():
    client_ip = _get_client_ip()
    data = request.get_json(silent=True) or {}
    email = str(data.get('email') or request.form.get('email') or '').strip()
    nick = str(data.get('nick') or request.form.get('nick') or '').strip()
    mode = str(data.get('mode') or 'code')
    source = str(data.get('source') or 'launcher')
    intent = 'code' if mode == 'code' else 'login'
    if not email:
        return jsonify({"ok": False, "error": "Chybí e-mail."}), 400
    res, code = process_web_auth_email(email, intent, client_ip, nick=nick, source=source)
    if res.get('status') == 'success':
        return jsonify({"ok": True})
    return jsonify({
        "ok": False,
        "error": res.get('message', 'Chyba'),
        "need_nick": res.get('status') == 'not_found',
        "error_type": res.get('error_type', 'account_not_found' if res.get('status') == 'not_found' else '')
    }), code

@app.route('/api/auth/email/verify', methods=['POST'])
def api_auth_email_verify():
    try:
        data = request.get_json(silent=True) or {}
        email = str(data.get('email') or '').strip().lower()
        code = str(data.get('code') or '').strip().upper()
        intent = str(data.get('intent') or '').strip().lower()
        if not email or not code or _is_reserved_login_token(code):
            return jsonify({"ok": False, "error": "Chybí e-mail nebo platný ověřovací kód."}), 400
        client_ip = _get_client_ip()
        if not _rate_limit_check(f'email_verify:{client_ip}:{email}', 10, 300):
            try:
                note_mobile_anomaly("email_verify_rate_limit", f"IP: `{client_ip}`")
            except Exception:
                pass
            return jsonify({"ok": False, "error": "Příliš mnoho pokusů. Zkuste to prosím za chvíli."}), 429

        import time as _t
        db = get_db()
        u = None

        pending = _PENDING_REGISTRATIONS.get(email)
        if pending:
            if _t.time() > pending.get("expires_at", 0):
                _PENDING_REGISTRATIONS.pop(email, None)
                return jsonify({"ok": False, "error": "Platnost kódu vypršela. Požádejte o nový kód."})
            if code != str(pending.get("token", "")).strip().upper():
                fails = _EMAIL_VERIFY_FAILS.get(email, 0) + 1
                _EMAIL_VERIFY_FAILS[email] = fails
                if fails >= 5:
                    _PENDING_REGISTRATIONS.pop(email, None)
                    _EMAIL_AUTH_STATUS.pop(email, None)
                    try:
                        note_mobile_anomaly("email_verify_fails", f"IP: `{client_ip}`")
                    except Exception:
                        pass
                    return jsonify({"ok": False, "error": "Příliš mnoho neplatných pokusů. Nechte si poslat nový kód."}), 429
                return jsonify({"ok": False, "error": "Zadaný kód nesouhlasí."})
            _PENDING_REGISTRATIONS.pop(email, None)
            _EMAIL_VERIFY_FAILS.pop(email, None)
            if pending.get("intent") == "link" and pending.get("link_user_id") and db:
                db.table("users").update({"email": pending["email"]}).eq("id", pending["link_user_id"]).execute()
                linked_rows = db.table("users").select("*").eq("id", pending["link_user_id"]).execute().data
                u = linked_rows[0] if linked_rows else None
            else:
                ok, user_rec, reason = ensure_user_in_db(email=pending["email"], nick=pending["nick"])
                if not ok or not user_rec:
                    return jsonify({"ok": False, "error": f"Vytvoření účtu selhalo: {reason}"})
                u = user_rec
        else:
            if db:
                try:
                    user = db.table("users").select("*").eq("email", email).execute().data or []
                    for cand in user:
                        expected_token = str(cand.get("login_token") or "").strip().upper()
                        exp = _safe_int(cand.get("login_token_expires_at"))
                        if exp and _t.time() > exp:
                            try: db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", cand.get("id")).execute()
                            except Exception: pass
                            if not _is_reserved_login_token(expected_token) and code == expected_token:
                                return jsonify({"ok": False, "error": "Platnost kódu vypršela. Nechte si poslat nový."})
                            continue
                        if not _is_reserved_login_token(expected_token) and code == expected_token and (exp == 0 or _t.time() <= exp):
                            _EMAIL_VERIFY_FAILS.pop(email, None)
                            try:
                                db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", cand.get("id")).execute()
                            except Exception:
                                pass
                            u = cand
                            break
                except Exception as e_dbv:
                    print(f"[EMAIL VERIFY DB ERR] {e_dbv}", flush=True)
            if not u:
                for bu in _get_fallback_users():
                    if str(bu.get("email") or "").strip().lower() == email and str(bu.get("login_token", "")).strip().upper() == code:
                        exp = _safe_int(bu.get("login_token_expires_at"))
                        if exp > 0 and _t.time() > exp:
                            continue
                        bu["login_token"] = ""
                        bu["login_token_expires_at"] = 0
                        _save_user_to_backup(bu)
                        _EMAIL_VERIFY_FAILS.pop(email, None)
                        u = bu
                        break
            if not u:
                st_mem = _EMAIL_AUTH_STATUS.get(email)
                if st_mem and st_mem.get("status") == "waiting" and str(st_mem.get("token", "")).strip().upper() == code:
                    if _t.time() <= _safe_int(st_mem.get("expires_at")):
                        cand_mem = find_user_record(email)
                        if cand_mem:
                            _EMAIL_VERIFY_FAILS.pop(email, None)
                            u = cand_mem

        if not u:
            fails = _EMAIL_VERIFY_FAILS.get(email, 0) + 1
            _EMAIL_VERIFY_FAILS[email] = fails
            if fails >= 5:
                if db:
                    try: db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("email", email).execute()
                    except Exception: pass
                _EMAIL_AUTH_STATUS.pop(email, None)
                try:
                    note_mobile_anomaly("email_verify_fails", f"IP: `{client_ip}`")
                except Exception:
                    pass
                return jsonify({"ok": False, "error": "Příliš mnoho neplatných pokusů. Nechte si poslat nový kód."}), 429
            return jsonify({"ok": False, "error": "Zadaný kód je neplatný nebo již vypršel."})

        if u.get("is_banned") or u.get("is_deleted"):
            return jsonify({"ok": False, "error": "Tento účet je zablokován nebo smazán."}), 403

        if intent == 'link' and db:
            curr_u = get_current_authenticated_user(db)
            if curr_u and curr_u.get("id") != u.get("id"):
                u = _merge_user_accounts(db, curr_u, u, extra_updates={"email": email})

        new_token = _mint_session_for_user(db, u)
        _RECENTLY_VERIFIED_TOKENS[f"{email}:{code}"] = {
            "time": _t.time(),
            "user": u,
            "perm_token": new_token,
            "email": email
        }
        _EMAIL_AUTH_STATUS[email] = {
            "status": "approved",
            "user": u,
            "perm_token": new_token,
            "approved_at": _t.time()
        }

        resp = jsonify({
            "ok": True,
            "name": u.get("nick") or email,
            "avatar": u.get("avatar_url")
        })
        return _apply_web_and_admin_cookies(resp, u, new_token)
    except Exception as e:
        print(f"[EMAIL VERIFY ERR] {e}", flush=True)
        return jsonify({"ok": False, "error": "Došlo k chybě při ověřování kódu. Zkuste to prosím znovu."}), 500

@app.route('/api/auth/email/status', methods=['POST', 'GET'])
def api_auth_email_status():
    data = request.get_json(silent=True) or {}
    email = str(data.get('email') or request.args.get('email') or '').strip().lower()
    db = get_db()
    if not email:
        return jsonify({"confirmed": False})

    auth_state = _EMAIL_AUTH_STATUS.get(email)
    if auth_state and auth_state.get("status") == "approved":
        _EMAIL_AUTH_STATUS.pop(email, None)
        u = auth_state.get("user") or {}
        if u.get("is_banned") or u.get("is_deleted"):
            return jsonify({"confirmed": False, "error": "Účet je zablokován nebo smazán."}), 403
        new_token = auth_state.get("perm_token") or _mint_session_for_user(db, u)
        resp = jsonify({
            "confirmed": True,
            "name": u.get("nick") or email,
            "avatar": u.get("avatar_url")
        })
        return _apply_web_and_admin_cookies(resp, u, new_token)

    if db:
        user = db.table("users").select("*").eq("email", email).execute().data
        if user:
            u = user[0]
            if u.get('login_token') == 'approved':
                if u.get("is_banned") or u.get("is_deleted"):
                    return jsonify({"confirmed": False, "error": "Účet je zablokován nebo smazán."}), 403
                try:
                    db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", u.get("id")).execute()
                except Exception:
                    pass
                new_token = _mint_session_for_user(db, u)
                resp = jsonify({
                    "confirmed": True,
                    "name": u.get("nick") or email,
                    "avatar": u.get("avatar_url")
                })
                return _apply_web_and_admin_cookies(resp, u, new_token)
    return jsonify({"confirmed": False})

@app.route('/api/stats/user', methods=['POST', 'OPTIONS'])
def api_stats_user():
    if request.method == 'OPTIONS':
        return jsonify({})
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '').strip()
    want_mine = bool(data.get('mine'))
    db = get_db()
    auth_u = get_current_authenticated_user(db)
    if not name and want_mine and auth_u:
        name = str(auth_u.get('nick') or auth_u.get('email') or auth_u.get('discord_id') or '').strip()
    if not name:
        return jsonify({"found": False})
    u_res = []
    all_users = []

    if auth_u:
        auth_nick = str(auth_u.get('nick') or '').strip().lower()
        auth_email = str(auth_u.get('email') or '').strip().lower()
        auth_did = str(auth_u.get('discord_id') or '').strip()
        auth_app_id = str(auth_u.get('app_id') or '').strip()
        nl = name.lower()
        if want_mine or (nl and nl in (auth_nick, auth_email, auth_did.lower(), auth_app_id.lower())):
            u_res = [auth_u]

    # 1. Načíst uživatele z D1 (přímo s essential=True, neblokovat starým EGRESS_SAVE_MODE)
    _d1_u = None
    try:
        from cloudflare_d1 import get_d1_client
        _d1_u = get_d1_client()
    except Exception:
        _d1_u = None

    if _d1_u:
        try:
            all_users = _d1_u.execute("SELECT id, discord_id, email, app_id, nick, total_time, launch_count, last_active, hwid FROM users", essential=True) or []
        except Exception:
            all_users = []
    elif db:
        try:
            if not u_res:
                u_res = db.table("users").select("id, discord_id, email, app_id, nick, avatar_url, total_time, launch_count, last_active, hwid").ilike("nick", f"%{name}%").limit(1).execute().data
                if not u_res and name.isdigit():
                    u_res = db.table("users").select("id, discord_id, email, app_id, nick, avatar_url, total_time, launch_count, last_active, hwid").eq("discord_id", name).limit(1).execute().data
                    if not u_res:
                        u_res = db.table("users").select("id, discord_id, email, app_id, nick, avatar_url, total_time, launch_count, last_active, hwid").eq("app_id", name).limit(1).execute().data
                if not u_res and '@' in name:
                    u_res = db.table("users").select("id, discord_id, email, app_id, nick, avatar_url, total_time, launch_count, last_active, hwid").eq("email", name.lower()).limit(1).execute().data
            all_users = db.table("users").select("id, discord_id, email, app_id, nick, total_time, launch_count").execute().data or []
        except Exception as e_sb:
            print(f"[USER STATS] DB chyba, přechod na lokální zálohu: {e_sb}", flush=True)
            all_users = []

    # 2. Lokální offline záloha (100% spolehlivá i při výpadku DB)
    if not all_users:
        all_users = _get_fallback_users()
    if not u_res and all_users:
        name_lower = name.lower()
        for ux in all_users:
            if (
                name_lower in str(ux.get('nick') or '').lower()
                or str(ux.get('discord_id')) == name
                or str(ux.get('app_id') or '') == name
                or (name_lower and str(ux.get('email') or '').strip().lower() == name_lower)
            ):
                u_res = [ux]
                break

    if not u_res:
        return jsonify({"found": False})

    u = u_res[0]
    user_keys = _get_user_app_keys(u)
    d_id = user_keys[0] if user_keys else ''
    total_time_mins = int(u.get('total_time') or 0)
    hours = round(total_time_mins / 60, 1) if total_time_mins < 60 and total_time_mins > 0 else (total_time_mins // 60)
    
    lines_count = 0
    stops_count = 0
    lines_list = []
    stops_list = []

    merged_u_lines = {}
    merged_u_stops = {}
    ls = {}
    try:
        from local_db import local_get_stats
        ls = local_get_stats()
    except Exception: pass

    if user_keys:
        if _d1_u:
            ph_k = ", ".join(["?" for _ in user_keys])
            try:
                l_res = _d1_u.execute(f"SELECT line_name, play_count FROM user_stats_lines WHERE discord_id IN ({ph_k})", user_keys, essential=True) or []
                for x in l_res:
                    ln = x.get('line_name')
                    if ln: merged_u_lines[ln] = max(merged_u_lines.get(ln, 0), int(x.get('play_count', 0)))
            except Exception: pass
            try:
                s_res = _d1_u.execute(f"SELECT stop_name, announce_count FROM user_stats_stops WHERE discord_id IN ({ph_k})", user_keys, essential=True) or []
                for x in s_res:
                    sn = x.get('stop_name')
                    if sn: merged_u_stops[sn] = max(merged_u_stops.get(sn, 0), int(x.get('announce_count', 0)))
            except Exception: pass
        elif db:
            try:
                l_res = db.table("user_stats_lines").select("line_name, play_count").in_("discord_id", user_keys).execute().data or []
                for x in l_res:
                    ln = x.get('line_name')
                    if ln: merged_u_lines[ln] = max(merged_u_lines.get(ln, 0), int(x.get('play_count', 0)))
            except Exception: pass
            try:
                s_res = db.table("user_stats_stops").select("stop_name, announce_count").in_("discord_id", user_keys).execute().data or []
                for x in s_res:
                    sn = x.get('stop_name')
                    if sn: merged_u_stops[sn] = max(merged_u_stops.get(sn, 0), int(x.get('announce_count', 0)))
            except Exception: pass
        
        # Přidej lokální záznamy uživatele napříč všemi klíči účtu (discord_id, email-id, email-mail)
        for uk in user_keys:
            for ln, cnt in ls.get('user_lines', {}).get(uk, {}).items():
                merged_u_lines[ln] = max(merged_u_lines.get(ln, 0), int(cnt or 0))
            for sn, cnt in ls.get('user_stops', {}).get(uk, {}).items():
                merged_u_stops[sn] = max(merged_u_stops.get(sn, 0), int(cnt or 0))
        
        if merged_u_lines:
            lines_list = [[k, v] for k, v in sorted(merged_u_lines.items(), key=lambda x: x[1], reverse=True)]
            lines_count = sum(v for _, v in lines_list)
        if merged_u_stops:
            stops_list = [[k, v] for k, v in sorted(merged_u_stops.items(), key=lambda x: x[1], reverse=True)]
            stops_count = sum(v for _, v in stops_list)

    # 1. Pořadí v odehraném čase (Time Rank)
    if not all_users:
        all_users = _get_fallback_users()
    valid_time_users = sorted([x for x in all_users if int(x.get('total_time') or 0) > 0], key=lambda x: int(x.get('total_time') or 0), reverse=True)
    time_rank = None
    for idx, ux in enumerate(valid_time_users):
        if (u.get('id') and ux.get('id') == u.get('id')) or (d_id and str(ux.get('discord_id')) == d_id) or (u.get('nick') and ux.get('nick') == u.get('nick')):
            time_rank = idx + 1
            break

    # 2. Pořadí v odjetých linkách (Lines Rank - 100% dynamicky z DB)
    lines_rank = None
    all_u_lines = []
    if _d1_u:
        try:
            all_u_lines = _d1_u.execute("SELECT discord_id, play_count FROM user_stats_lines", essential=True) or []
        except Exception: pass
    elif db:
        try:
            all_u_lines = db.table("user_stats_lines").select("discord_id, play_count").execute().data or []
        except Exception: pass
    all_line_sums = {}
    for x in all_u_lines:
        xdid = str(x.get('discord_id'))
        if xdid and xdid != 'None':
            all_line_sums[xdid] = all_line_sums.get(xdid, 0) + int(x.get('play_count') or 0)
    for xdid, ldict in ls.get('user_lines', {}).items():
        if xdid and xdid != 'None':
            all_line_sums[xdid] = max(all_line_sums.get(xdid, 0), sum(int(c or 0) for c in ldict.values()))
    if d_id and lines_count > 0:
        all_line_sums[d_id] = max(all_line_sums.get(d_id, 0), lines_count)
    sorted_users_lines = sorted([item for item in all_line_sums.items() if item[1] > 0], key=lambda x: x[1], reverse=True)
    for idx, (xdid, cnt) in enumerate(sorted_users_lines):
        if xdid in user_keys:
            lines_rank = idx + 1
            break

    # 3. Pořadí ve vyhlášených zastávkách (Stops Rank - 100% dynamicky z DB)
    stops_rank = None
    all_u_stops = []
    if _d1_u:
        try:
            all_u_stops = _d1_u.execute("SELECT discord_id, announce_count FROM user_stats_stops", essential=True) or []
        except Exception: pass
    elif db:
        try:
            all_u_stops = db.table("user_stats_stops").select("discord_id, announce_count").execute().data or []
        except Exception: pass
    all_stop_sums = {}
    for x in all_u_stops:
        xdid = str(x.get('discord_id'))
        if xdid and xdid != 'None':
            all_stop_sums[xdid] = all_stop_sums.get(xdid, 0) + int(x.get('announce_count') or 0)
    for xdid, sdict in ls.get('user_stops', {}).items():
        if xdid and xdid != 'None':
            all_stop_sums[xdid] = max(all_stop_sums.get(xdid, 0), sum(int(c or 0) for c in sdict.values()))
    if d_id and stops_count > 0:
        all_stop_sums[d_id] = max(all_stop_sums.get(d_id, 0), stops_count)
    sorted_users_stops = sorted([item for item in all_stop_sums.items() if item[1] > 0], key=lambda x: x[1], reverse=True)
    for idx, (xdid, cnt) in enumerate(sorted_users_stops):
        if xdid in user_keys:
            stops_rank = idx + 1
            break

    # 4. Pořadí v počtu spuštění (Launches Rank)
    launch_count = int(u.get('launch_count') or 0)
    launches_rank = None
    valid_launch_users = sorted([x for x in all_users if int(x.get('launch_count') or 0) > 0], key=lambda x: int(x.get('launch_count') or 0), reverse=True)
    for idx, ux in enumerate(valid_launch_users):
        if (u.get('id') and ux.get('id') == u.get('id')) or (d_id and str(ux.get('discord_id')) == d_id) or (u.get('nick') and ux.get('nick') == u.get('nick')):
            launches_rank = idx + 1
            break

    avatar_val = u.get('avatar_url') or None
    if not avatar_val and _d1_u and u.get('id') is not None:
        try:
            av_rows = _d1_u.execute("SELECT avatar_url FROM users WHERE id = ? LIMIT 1", [u.get('id')], essential=True) or []
            if av_rows and av_rows[0].get('avatar_url'):
                avatar_val = av_rows[0].get('avatar_url')
        except Exception:
            pass

    resp = jsonify({
        "found": True,
        "name": u.get('nick') or name,
        "avatar": avatar_val,
        "lines": lines_count,
        "stops": stops_count,
        "hours": hours,
        "minutes": total_time_mins,
        "launches": launch_count,
        "linesList": lines_list,
        "stopsList": stops_list,
        "linesRank": lines_rank,
        "stopsRank": stops_rank,
        "timeRank": time_rank,
        "launchesRank": launches_rank
    })
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp

@app.route('/api/admin/clean_reset_lines_stops', methods=['POST'])
def admin_clean_reset_lines_stops():
    """Ruční vymazání statistik linek a zastávek pro čistý začátek."""
    db = get_db()
    u = get_current_authenticated_user(db)
    if not u:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401
    if not _is_user_admin(u, 'superadmin'):
        return jsonify({"status": "error", "message": "Vyžadována role superadmin"}), 403
    deleted_tables = []
    if db:
        for tbl in ["user_stats_stops", "user_stats_lines", "stats_stops", "stats_lines"]:
            try:
                db.table(tbl).delete().gte("id", 0).execute()
                deleted_tables.append(tbl)
            except Exception as e:
                pass
    try:
        from local_db import local_clear_all_stats
        local_clear_all_stats()
        deleted_tables.append("local_sqlite_stats")
    except Exception: pass
    return jsonify({"status": "ok", "cleared": deleted_tables})

@app.route('/logout')
def logout():
    for cname in ('web_session_token', 'admin_session_token'):
        t = request.cookies.get(cname)
        if t:
            _invalidate_session_cache(token=t)
            _revoke_session_token(t)
    resp = redirect(url_for('home'))
    return _clear_auth_session_cookies(resp)

@app.route('/ucet')
def stranka_ucet():
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "ucet.html")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        if is_admin_bypass_active() and ADMIN_BYPASS_BAR and "</body>" in content:
            content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        print(f"[UCET ERROR] {e}", flush=True)
        return render_error_page(500, "Chyba účtu", str(e)), 500

def _legacy_stranka_ucet():
    try:
        db = get_db()
        cookie_token = request.cookies.get('web_session_token')
        admin_token = request.cookies.get('admin_session_token')
        u = None
        set_new_cookie = False

        if cookie_token:
            u = get_cached_session_user(cookie_token)
            if not u and db:
                try:
                    from session_manager import find_user_by_session_token
                    u = find_user_by_session_token(db, cookie_token)
                except Exception:
                    pass

        if not u and admin_token:
            u = get_cached_session_user(admin_token)
            if not u and db:
                try:
                    from session_manager import find_user_by_session_token
                    u = find_user_by_session_token(db, admin_token)
                except Exception:
                    pass
            if not u and db:
                try:
                    u_data = db.table("users").select("*").eq("web_session_token", admin_token).execute().data
                    if u_data:
                        u = u_data[0]
                except Exception:
                    pass
            if u:
                set_new_cookie = True
                cookie_token = admin_token

        if not u and session.get('discord_id') and db:
            try:
                u_data = db.table("users").select("*").eq("discord_id", str(session.get('discord_id'))).execute().data
                if u_data:
                    u = u_data[0]
                    set_new_cookie = True
            except Exception:
                pass

        if not u and session.get('logged_in') and session.get('nick') and db:
            try:
                u_data = db.table("users").select("*").eq("nick", str(session.get('nick'))).execute().data
                if u_data:
                    u = u_data[0]
                    set_new_cookie = True
            except Exception:
                pass

        if not u:
            tok_check = cookie_token or admin_token
            if tok_check:
                for bu in _get_fallback_users():
                    if bu.get("web_session_token") == tok_check or str(bu.get("id")) == tok_check:
                        u = bu
                        break

        if not u:
            resp = redirect('/login')
            if cookie_token:
                resp.delete_cookie('web_session_token')
            return resp

        # Pokud jsme našli uživatele, ale neměl v prohlížeči web_session_token cookie, vytvoříme relaci
        if not cookie_token or set_new_cookie:
            try:
                import uuid
                new_tok = str(uuid.uuid4())
                from session_manager import add_user_session
                add_user_session(db, u, new_tok, request)
                cookie_token = new_tok
                set_new_cookie = True
            except Exception:
                if not cookie_token:
                    cookie_token = str(u.get("web_session_token") or u.get("id"))

        nick = u.get('nick') or ""
        avatar_url = u.get('avatar_url') or ""
        
        raw_av = str(avatar_url or '').strip()
        safe_av = raw_av if raw_av.startswith(('https://', 'http://', '/', 'data:image/')) else ''
        if safe_av:
            avatar_img_html = f'<img src="{_html.escape(safe_av, quote=True)}">'
        else:
            avatar_img_html = '<i class="fas fa-user-circle" style="color:#94a3b8;"></i>'
            
        has_discord = bool(u.get('discord_id') and u.get('discord_id') != "čeká na odpověd")
        has_email = bool(u.get('email'))
        
        discord_status = '<div class="link-status status-yes"><i class="fas fa-check-circle"></i> Připojeno</div>' if has_discord else '<div class="link-status status-no"><i class="fas fa-times-circle"></i> Nepřipojeno</div>'
        discord_btn = '' if has_discord else '<button class="btn-link btn-link-discord" onclick="reqDiscord()"><i class="fab fa-discord"></i> Propojit</button>'
        
        email_status = '<div class="link-status status-yes"><i class="fas fa-check-circle"></i> Připojeno</div>' if has_email else '<div class="link-status status-no"><i class="fas fa-times-circle"></i> Nepřipojeno</div>'
        email_btn = '' if has_email else f'<button class="btn-link btn-link-email" onclick="reqEmail()"><i class="fas fa-envelope"></i> Propojit</button>'
        
        # Hack pro pouziti stavajicich js funkci v html_templates
        link_scripts = """
        <script>
        let checkInterval = null;
        function showStatus(text, desc, isError) {
            alert(text + " - " + desc);
        }
        function startPolling(discord_id) {
            if(checkInterval) clearInterval(checkInterval);
            checkInterval = setInterval(() => {
                fetch('/api/auth/status?discord_id=' + discord_id)
                .then(r=>r.json()).then(data => {
                    if(data.status === 'approved' && data.linked) {
                        clearInterval(checkInterval);
                        alert('Discord úspěšně propojen!');
                        location.reload();
                    } else if(data.status === 'rejected') {
                        clearInterval(checkInterval);
                        alert('Propojení zamítnuto v Discordu.');
                    }
                });
            }, 2000);
        }
        function reqDiscord() {
            const d_id = prompt('Zadejte vaše Discord ID pro propojení:');
            if(!d_id) return;
            fetch('/api/auth/discord/request', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({discord_id: d_id})
            }).then(r=>r.json()).then(data => {
                if(data.status === 'success') {
                    alert('Byla vám zaslána zpráva na Discord pro potvrzení propojení. Přijměte ji a okno se automaticky obnoví.');
                    startPolling(d_id);
                } else alert('Chyba: ' + data.message);
            });
        }
        function reqEmail() {
            const e = prompt('Zadejte váš E-mail pro propojení:');
            if(!e || !e.includes('@')) return;
            fetch('/api/auth/email/request', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({email: e, intent: 'link'})
            }).then(r=>r.json()).then(data => {
                if(data.status === 'success') {
                    const code = prompt('Odeslán e-mail s odkazem k propojení. Zadejte 6místný kód z e-mailu:');
                    if(code && /^\\d{6}$/.test(code.trim())) {
                        window.location.href = `/api/auth/finalize?token=${code.trim()}&type=email&intent=link`;
                    } else if(code) {
                        alert('Neplatný kód.');
                    }
                }
                else alert('Chyba: ' + data.message);
            });
        }
        </script>
        """
        
        app_id = u.get('app_id')
        if app_id:
            app_id_badge = f'<div style="display:inline-flex;align-items:center;gap:6px;background:rgba(56,189,248,0.1);border:1px solid rgba(56,189,248,0.4);border-radius:20px;padding:4px 12px;font-size:12px;font-weight:bold;color:#38bdf8;margin-top:5px;"><i class="fas fa-id-badge"></i> App ID #{app_id}</div>'
        else:
            app_id_badge = '<div style="display:inline-flex;align-items:center;gap:6px;background:rgba(100,116,139,0.1);border:1px solid #334155;border-radius:20px;padding:4px 12px;font-size:12px;color:#64748b;margin-top:5px;"><i class="fas fa-clock"></i> App ID přidělováno...</div>'
    
        try:
            fresh_u = db.table("users").select("*").eq("id", u["id"]).execute().data
            if fresh_u:
                u = fresh_u[0]
                if cookie_token:
                    _SESSION_CACHE[cookie_token] = (time.time(), u)
        except Exception:
            pass
    
        from session_manager import get_user_sessions
        user_sessions = get_user_sessions(u)
        sessions_count = len(user_sessions)
        
        sessions_html = ""
        for s in user_sessions:
            s_id = s.get("id", "")
            s_token = s.get("token", "")
            is_curr = (s_token == cookie_token)
            dev_name = _html.escape(str(s.get("device", "Neznámé zařízení")), quote=True)
            icon = _html.escape(str(s.get("icon", "fa-desktop")), quote=True)
            ip = _html.escape(str(s.get("ip", "Neznámá")), quote=True)
            created_at = _html.escape(str(s.get("created_at", "Neznámé")), quote=True)
            last_active = _html.escape(str(s.get("last_active", "Neznámé")), quote=True)
            s_id = _html.escape(str(s_id), quote=True)
            
            curr_badge = '<span style="background:rgba(16,185,129,0.2); border:1px solid #10b981; color:#10b981; font-size:10px; padding:2px 8px; border-radius:12px; font-weight:bold; letter-spacing:0.5px;">TOTO ZAŘÍZENÍ</span>' if is_curr else ''
            
            sessions_html += f"""
            <div id="session-card-{s_id}" class="session-card" data-is-current="{str(is_curr).lower()}" style="background: rgba(0,0,0,0.35); border: 1px solid #334155; border-radius: 10px; padding: 12px 14px; margin-bottom: 10px; display:flex; justify-content:space-between; align-items:center; transition: all 0.3s ease;">
              <div style="display:flex; align-items:center; gap:12px;">
                <div style="width:42px; height:42px; border-radius:10px; background:rgba(56,189,248,0.1); border:1px solid rgba(56,189,248,0.3); display:flex; align-items:center; justify-content:center; color:#38bdf8; font-size:18px; flex-shrink:0;">
                  <i class="fas {icon}"></i>
                </div>
                <div>
                  <div style="color:white; font-size:14px; font-weight:bold; display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                    {dev_name} {curr_badge}
                  </div>
                  <div style="color:#94a3b8; font-size:12px; margin-top:2px;">
                    Naposledy aktivní: <span style="color:#38bdf8; font-weight:600;">{last_active}</span>
                  </div>
                  <div style="color:#64748b; font-size:11px; margin-top:1px;">
                    Přihlášeno: {created_at} &bull; IP: {ip}
                  </div>
                </div>
              </div>
              <div>
                <button onclick="deleteSession('{s_id}', {str(is_curr).lower()})" style="background:rgba(239,68,68,0.15); border:1px solid rgba(239,68,68,0.35); color:#ef4444; padding:6px 12px; border-radius:6px; cursor:pointer; font-size:12px; font-weight:bold; transition:0.2s;" onmouseover="this.style.background='#ef4444'; this.style.color='white';" onmouseout="this.style.background='rgba(239,68,68,0.15)'; this.style.color='#ef4444';" title="Odhlásit toto zařízení">
                  <i class="fas fa-trash-alt"></i> Smazat
                </button>
              </div>
            </div>
            """
        if not sessions_html:
            sessions_html = '<div style="color:#64748b; font-size:13px; text-align:center; padding:15px; background:rgba(0,0,0,0.2); border-radius:8px;">Žádná aktivní přihlášená zařízení.</div>'
    
        try:
            u_id_str = str(u.get("id") or "")
            d_id_str = str(u.get("discord_id") or "")
            a_id_str = str(u.get("app_id") or "")
            notifs_1 = []
            if u_id_str:
                notifs_1 = db.table("bus_notifications").select("*").eq("user_session", u_id_str).execute().data or []
            notifs_2 = []
            if d_id_str and d_id_str != u_id_str and d_id_str != "čeká na odpověd":
                notifs_2 = db.table("bus_notifications").select("*").eq("user_session", d_id_str).execute().data or []
            notifs_3 = []
            if a_id_str and a_id_str not in (u_id_str, d_id_str):
                notifs_3 = db.table("bus_notifications").select("*").eq("user_session", a_id_str).execute().data or []
            
            seen_ids = set()
            notif_res = []
            for item in (notifs_1 + notifs_2 + notifs_3):
                if item.get("id") not in seen_ids:
                    seen_ids.add(item.get("id"))
                    notif_res.append(item)
        except Exception:
            notif_res = []
            
        notif_html = ""
        once_rules = [r for r in notif_res if r.get("is_one_time")]
        repeat_rules = [r for r in notif_res if not r.get("is_one_time")]
    
        try:
            from local_db import local_notif_get_history
            u_history_1 = local_notif_get_history(user_session=str(u.get("id")), limit=25)
            u_history_2 = []
            if u.get("discord_id") and str(u.get("discord_id")) != str(u.get("id")):
                u_history_2 = local_notif_get_history(user_session=str(u.get("discord_id")), limit=25)
            u_history_3 = []
            if u.get("app_id") and str(u.get("app_id")) not in (str(u.get("id")), str(u.get("discord_id"))):
                u_history_3 = local_notif_get_history(user_session=str(u.get("app_id")), limit=25)
            seen_h_keys = set()
            u_history = []
            for h in (u_history_1 + u_history_2 + u_history_3):
                h_k = (h.get("id"), h.get("fired_at"), h.get("message"))
                if h_k not in seen_h_keys:
                    seen_h_keys.add(h_k)
                    u_history.append(h)
            u_history.sort(key=lambda x: str(x.get("fired_at") or ""), reverse=True)
            u_history = u_history[:25]
        except Exception:
            u_history = []
    
        def _render_rule_card(r, is_once):
            n_id = r.get("id")
            label = r.get("label") or f"Bus {r.get('identifier')}"
            typ_badge = '<span style="background:rgba(124,58,237,0.25);color:#c4b5fd;border:1px solid #7c3aed;padding:2px 7px;border-radius:4px;font-weight:bold;font-size:11px;">⚡ Jednorázové</span>' if is_once else '<span style="background:rgba(2,132,199,0.25);color:#38bdf8;border:1px solid #0284c7;padding:2px 7px;border-radius:4px;font-weight:bold;font-size:11px;">🔁 Opakující se pravidlo</span>'
            triggers = r.get("triggers", {})
            if isinstance(triggers, str):
                try:
                    triggers = json.loads(triggers)
                except Exception:
                    triggers = {}
            if not isinstance(triggers, dict):
                triggers = {}
            t_texts = []
            if triggers.get("terminal"): t_texts.append("Konečná")
            if triggers.get("new_line"): t_texts.append("Změna linky")
            if triggers.get("depot_in"):
                dpt = triggers.get("depot_in")
                t_texts.append(f"Do vozovny ({'Všechny' if dpt=='all' else dpt})")
            if triggers.get("depot_out"): t_texts.append("Z vozovny")
            if triggers.get("trip_change"): t_texts.append("Přepnutí spoje")
            if triggers.get("started_moving"): t_texts.append("Rozjetí")
            if triggers.get("stop_near"): t_texts.append(f"Zastávka: {triggers.get('stop_near')}")
            if triggers.get("delay_threshold"): t_texts.append(f"Zpoždění > {triggers.get('delay_threshold')} min")
            if triggers.get("delay_change"): t_texts.append("Skok zpoždění")
            trig_str = ", ".join(t_texts) or "Událost"
            cnt = r.get("fired_count") or r.get("fire_count") or 0
            from ois_email import make_unsubscribe_sig
            _sig = make_unsubscribe_sig(n_id)
            safe_nid = _html.escape(str(n_id), quote=True)
            safe_label = _html.escape(str(label), quote=True)
            safe_trig = _html.escape(str(trig_str), quote=True)
            unsub_btn = f'<a href="/api/notifications/unsubscribe?id={safe_nid}&sig={_sig}" target="_blank" style="text-decoration:none;background:rgba(239,68,68,0.15);border:1px solid rgba(239,68,68,0.35);color:#ef4444;font-size:11px;padding:4px 8px;border-radius:6px;margin-right:8px;font-weight:bold;" title="Vypnout toto pravidlo">🔕 Vypnout</a>' if not is_once else ''
            return f"""
            <div style="background: rgba(0,0,0,0.4); border: 1px solid #334155; border-radius: 8px; padding: 12px; margin-bottom: 8px; display:flex; justify-content:space-between; align-items:center;">
              <div>
                <div style="display:flex; align-items:center; gap:8px; margin-bottom:4px; flex-wrap:wrap;">
                  <span style="color:white; font-weight:bold; font-size:14px;">{safe_label}</span>
                  {typ_badge}
                </div>
                <div style="color:#94a3b8; font-size:12px; margin-bottom:4px;">Události: <span style="color:#e2e8f0;">{safe_trig}</span></div>
                <div style="color:#64748b; font-size:11px;">Odesláno: {cnt}x</div>
              </div>
              <div style="display:flex; align-items:center;">
                {unsub_btn}
                <button data-rule-id="{safe_nid}" onclick="deleteNotificationRule(this.dataset.ruleId)" style="background:transparent; border:none; color:#ef4444; font-size:18px; cursor:pointer; padding:8px;" title="Smazat upozornění"><i class="fas fa-trash"></i></button>
              </div>
            </div>
            """
    
        # 1. Opakující se pravidla
        if repeat_rules:
            notif_html += '<div style="color:#38bdf8;font-size:13px;font-weight:bold;margin:12px 0 6px 0;display:flex;align-items:center;gap:6px;">🔁 Opakující se pravidla (' + str(len(repeat_rules)) + ')</div>'
            for r in repeat_rules:
                notif_html += _render_rule_card(r, False)
    
        # 2. Aktuální jednorázová upozornění
        if once_rules:
            notif_html += '<div style="color:#a78bfa;font-size:13px;font-weight:bold;margin:16px 0 6px 0;display:flex;align-items:center;gap:6px;">⚡ Aktuální jednorázová upozornění (' + str(len(once_rules)) + ')</div>'
            for r in once_rules:
                notif_html += _render_rule_card(r, True)
    
        if not once_rules and not repeat_rules:
            notif_html += '<div style="color:#64748b; font-size:13px; text-align:center; padding:15px; background:rgba(0,0,0,0.2); border-radius:8px; margin-bottom:12px;">Zatím nemáte žádná aktivní pravidla ani jednorázové notifikace.<br><a href="/mapa" style="color:#38bdf8;text-decoration:none;font-weight:bold;display:inline-block;margin-top:6px;">🗺️ Otevřít mapu a nastavit upozornění</a></div>'
    
        # 3. Historie proběhlých notifikací (staré notifikace)
        notif_html += '<div style="color:#e2e8f0;font-size:13px;font-weight:bold;margin:20px 0 8px 0;border-top:1px solid #334155;padding-top:14px;display:flex;align-items:center;gap:6px;">📜 Historie odeslaných notifikací (staré notifikace)</div>'
        if u_history:
            notif_html += '<div style="display:flex;flex-direction:column;gap:6px;max-height:220px;overflow-y:auto;">'
            for h in u_history:
                notif_html += f"""
                <div style="background:rgba(15,23,42,0.6);border:1px solid #334155;border-radius:6px;padding:8px 12px;font-size:11px;display:flex;justify-content:space-between;align-items:center;">
                  <div>
                    <div style="color:#e2e8f0;font-weight:600;">{_html.escape(str(h.get('message') or h.get('trigger') or ''), quote=True)}</div>
                    <div style="color:#64748b;font-size:10px;">{_html.escape(str(h.get('fired_at', '')), quote=True)} &bull; Kanál: {_html.escape(str(h.get('channel', 'DM')), quote=True)}</div>
                  </div>
                  <span style="background:rgba(16,185,129,0.15);color:#10b981;padding:2px 6px;border-radius:4px;font-size:10px;font-weight:bold;">Odesláno</span>
                </div>
                """
            notif_html += '</div>'
        else:
            notif_html += '<div style="color:#64748b; font-size:12px; text-align:center; padding:10px;">Zatím žádná proběhlá upozornění.</div>'
    
        revoke_btn_display = "inline-flex" if sessions_count > 1 else "none"
        safe_avatar_js = json.dumps(str(avatar_url or ''))[1:-1].replace('</', '<\\/')
        html = HTML_UCET.replace('__AVATAR_IMG__', avatar_img_html)
        html = html.replace('__NICK__', _html.escape(str(nick or ''), quote=True))
        html = html.replace('__AVATAR_URL__', safe_avatar_js)
        html = html.replace('__DISCORD_STATUS__', discord_status)
        html = html.replace('__DISCORD_BTN__', discord_btn)
        html = html.replace('__EMAIL_STATUS__', email_status)
        html = html.replace('__EMAIL_BTN__', email_btn)
        html = html.replace('__APP_ID_BADGE__', app_id_badge)
        html = html.replace('__SESSIONS_COUNT__', str(sessions_count))
        html = html.replace('__REVOKE_BTN_DISPLAY__', revoke_btn_display)
        html = html.replace('__SESSIONS_LIST__', sessions_html)
        html = html.replace('__NOTIFICATIONS__', notif_html)
        html += link_scripts
        
        resp = make_response(render_public(html))
        if set_new_cookie and cookie_token:
            resp.set_cookie('web_session_token', cookie_token, max_age=30*86400, httponly=True, samesite='Lax')
        return resp
    
    except Exception as e_ucet:
        print(f"[UCET ERROR] {e_ucet}", flush=True)
        try:
            tb = traceback.format_exc()
            send_log("📲 APLIKAČNÍ CHYBA (/ucet)", f"Chyba na stránce /ucet: `{e_ucet}`\n```py\n{tb[-1000:]}\n```", 0xef4444, channel_name="📲・error-app")
        except Exception:
            pass
        return render_error_page(500, "Vyskytla se chyba", "Při načítání profilu došlo k chybě. Zkuste to prosím za okamžik znovu."), 500

@app.route('/api/ucet/sessions', methods=['GET'])
def api_ucet_sessions_get():
    cookie_token = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
    db = get_db()
    u = get_current_authenticated_user(db)
    if not u:
        return jsonify({"status": "error", "message": "Nepřihlášen"}), 401
    
    result = []
    try:
        from session_manager import get_user_sessions
        user_sessions = get_user_sessions(u)
        for s in user_sessions:
            s_token = s.get("token", "")
            result.append({
                "id": s.get("id", ""),
                "device": s.get("device", "Neznámé zařízení"),
                "icon": s.get("icon", "fa-desktop"),
                "ip": s.get("ip", "Neznámá"),
                "created_at": s.get("created_at", "Neznámé"),
                "last_active": s.get("last_active", "Neznámé"),
                "is_current": bool(cookie_token and s_token == cookie_token)
            })
    except Exception as e:
        print(f"[SESSIONS GET ERROR] {e}", flush=True)

    if not result:
        result.append({
            "id": "current",
            "device": "Tento prohlížeč",
            "icon": "fa-desktop",
            "ip": request.headers.get('X-Forwarded-For', request.remote_addr or 'Neznámá'),
            "created_at": "Nyní",
            "last_active": "Právě teď",
            "is_current": True
        })
    mobil_last = None
    try:
        from mobilni_app import get_mobile_last_active
        mobil_last = get_mobile_last_active(u)
    except Exception:
        mobil_last = None
    desktop_last = u.get("last_active") or None
    if result and desktop_last is None:
        desktop_last = result[0].get("last_active")
    return jsonify({"status": "success", "sessions": result, "count": len(result), "mobil_last_active": mobil_last, "desktop_last_active": desktop_last})

@app.route('/api/ucet/sessions/delete', methods=['POST'])
def api_ucet_session_delete():
    cookie_token = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
    db = get_db()
    u = get_current_authenticated_user(db)
    if not u or not db:
        return jsonify({"status": "error", "message": "Nepřihlášen"}), 401
    from session_manager import remove_user_session_by_id
    data = request.get_json(silent=True) or {}
    session_id = str(data.get("session_id", "")).strip()
    if not session_id:
        return jsonify({"status": "error", "message": "Chybí ID relace"}), 400
    
    if session_id == "current":
        if cookie_token:
            try:
                from session_manager import remove_user_session_by_token
                remove_user_session_by_token(db, cookie_token)
            except Exception:
                pass
            _invalidate_session_cache(token=cookie_token, user_id=u.get("id"))
        resp = jsonify({"status": "success"})
        return _clear_auth_session_cookies(resp)

    ok, removed_token = remove_user_session_by_id(db, u["id"], session_id)
    if not ok:
        return jsonify({"status": "error", "message": "Relaci se nepodařilo smazat"}), 400
    
    _invalidate_session_cache(token=removed_token, user_id=u["id"])
    _invalidate_session_cache(token=cookie_token, user_id=u["id"])
    
    resp = jsonify({"status": "success"})
    if removed_token and removed_token == cookie_token:
        return _clear_auth_session_cookies(resp)
    return resp

@app.route('/api/ucet/sessions/revoke_others', methods=['POST'])
def api_ucet_sessions_revoke_others():
    cookie_token = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
    db = get_db()
    u = get_current_authenticated_user(db)
    if not u or not db:
        return jsonify({"status": "error", "message": "Nepřihlášen"}), 401
    from session_manager import revoke_all_other_sessions
    
    ok = revoke_all_other_sessions(db, u["id"], cookie_token)
    if not ok:
        return jsonify({"status": "error", "message": "Nepodařilo se odhlásit ostatní zařízení"}), 500
    
    _invalidate_session_cache(token=cookie_token, user_id=u["id"])
    return jsonify({"status": "success"})

@app.route('/api/ucet/update', methods=['POST'])
def api_ucet_update():
    db = get_db()
    u = get_current_authenticated_user(db)
    if not u or not db:
        return jsonify({"status": "error", "message": "Nepřihlášen"}), 401
    if u.get("is_banned") or u.get("is_deleted"):
        return jsonify({"status": "error", "message": "Účet je zablokován nebo smazán."}), 403

    data = request.get_json(silent=True) or {}
    nick = str(data.get('nick') or '').strip()
    avatar_url = str(data.get('avatar_url') or '').strip()

    if not nick:
        return jsonify({"status": "error", "message": "Přezdívka nesmí být prázdná"})

    cur_nick = str(u.get("nick") or "").strip()
    if nick.lower() != cur_nick.lower():
        ok_nick, err_nick = validate_nickname(nick, db=db)
        if not ok_nick:
            return jsonify({"status": "error", "message": err_nick})

    if avatar_url:
        is_data_img = avatar_url.startswith('data:image/') and len(avatar_url) <= 512000
        is_http_img = avatar_url.startswith(('https://', 'http://')) and len(avatar_url) <= 512
        if not (is_data_img or is_http_img):
            return jsonify({"status": "error", "message": "Avatar musí být obrázek (do 500 KB) nebo platná URL adresa."})

    try:
        db.table("users").update({"nick": nick, "avatar_url": avatar_url}).eq("id", u["id"]).execute()
        u["nick"] = nick
        u["avatar_url"] = avatar_url
        _save_user_to_backup(u)
        cookie_token = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
        _invalidate_session_cache(token=cookie_token, user_id=u.get("id"))
        if cookie_token:
            _SESSION_CACHE[cookie_token] = (time.time(), u)
        return jsonify({"status": "success", "nick": nick, "avatar_url": avatar_url})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)})

@app.route('/api/ucet/playlog', methods=['GET'])
def api_ucet_playlog():
    db = get_db()
    u = get_current_authenticated_user(db)
    if not u:
        return jsonify({"status": "error", "message": "Nepřihlášen"}), 401

    user_keys = _get_user_app_keys(u)
    sessions_out = []
    seen_sids = set()
    total_minutes = 0
    rows = []
    if db and user_keys:
        try:
            rows = db.table("app_sessions").select("*").in_("discord_id", user_keys).order("id", desc=True).limit(80).execute().data or []
        except Exception as e:
            print(f"[PLAYLOG ERROR] {e}", flush=True)
    if not rows and user_keys:
        try:
            bpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_sessions_backup.json")
            if os.path.exists(bpath):
                with open(bpath, "r", encoding="utf-8") as bf:
                    all_b = json.load(bf)
                    if isinstance(all_b, list):
                        rows = [r for r in all_b if str(r.get("discord_id") or "") in user_keys]
                        rows.reverse()
                        rows = rows[:80]
        except Exception:
            pass

    for r in rows:
        sid = str(r.get("session_id") or r.get("id") or "")
        if sid and sid in seen_sids:
            continue
        if sid:
            seen_sids.add(sid)
        st = r.get("start_time")
        et = r.get("end_time")
        mins = 0
        if st and et:
            try:
                d1 = datetime.strptime(st, "%d.%m.%Y %H:%M:%S")
                d2 = datetime.strptime(et, "%d.%m.%Y %H:%M:%S")
                mins = max(1, int((d2 - d1).total_seconds() // 60))
            except Exception:
                mins = 5
        elif st and not et:
            mins = None
        if mins:
            total_minutes += mins
        sessions_out.append({
            "id": sid or str(len(sessions_out)),
            "started_at": st,
            "ended_at": et,
            "minutes": mins,
            "device": "Mobilní aplikace" if str(r.get("version") or "").startswith("mobilni") else "PC (Windows)",
            "version": r.get("version") or "1.0.0"
        })

    db_total_mins = int(u.get("total_time") or 0)
    db_launches = int(u.get("launch_count") or 0)
    effective_mins = max(total_minutes, db_total_mins)
    effective_launches = max(len(sessions_out), db_launches)
    last_played = sessions_out[0]["started_at"] if sessions_out else (u.get("last_active") or None)

    merged_u_lines = {}
    merged_u_stops = {}
    if db and user_keys:
        try:
            for x in (db.table("user_stats_lines").select("line_name, play_count").in_("discord_id", user_keys).execute().data or []):
                ln = x.get("line_name")
                if ln:
                    merged_u_lines[ln] = max(merged_u_lines.get(ln, 0), int(x.get("play_count") or 0))
        except Exception:
            pass
        try:
            for x in (db.table("user_stats_stops").select("stop_name, announce_count").in_("discord_id", user_keys).execute().data or []):
                sn = x.get("stop_name")
                if sn:
                    merged_u_stops[sn] = max(merged_u_stops.get(sn, 0), int(x.get("announce_count") or 0))
        except Exception:
            pass
    try:
        from local_db import local_get_stats
        ls = local_get_stats()
        for uk in user_keys:
            for ln, cnt in ls.get("user_lines", {}).get(uk, {}).items():
                merged_u_lines[ln] = max(merged_u_lines.get(ln, 0), int(cnt or 0))
            for sn, cnt in ls.get("user_stops", {}).get(uk, {}).items():
                merged_u_stops[sn] = max(merged_u_stops.get(sn, 0), int(cnt or 0))
    except Exception:
        pass

    top_lines = sorted(merged_u_lines.items(), key=lambda x: x[1], reverse=True)
    top_stops = sorted(merged_u_stops.items(), key=lambda x: x[1], reverse=True)
    raw_hwid = str(u.get("hwid") or "").strip()
    has_hwid = bool(raw_hwid and raw_hwid not in ("None", "null", ""))

    summary = {
        "last_played": last_played,
        "total_hours": round(effective_mins / 60, 1),
        "total_minutes": effective_mins,
        "launches": effective_launches
    }
    return jsonify({
        "status": "success",
        "summary": summary,
        "total_minutes": effective_mins,
        "total_sessions": effective_launches,
        "sessions": sessions_out,
        "app_stats": {
            "paired": bool(has_hwid or effective_launches > 0 or sessions_out),
            "hwid_masked": f"•••{raw_hwid[-6:]}" if has_hwid and len(raw_hwid) >= 6 else ("Spárováno" if has_hwid else ""),
            "total_lines": sum(v for _, v in top_lines),
            "total_stops": sum(v for _, v in top_stops),
            "top_lines": [[k, v] for k, v in top_lines[:8]],
            "top_stops": [[k, v] for k, v in top_stops[:8]],
        }
    })

@app.route('/api/ucet/rules', methods=['GET'])
def api_ucet_rules():
    db = get_db()
    u = get_current_authenticated_user(db)
    if not u:
        return jsonify({"status": "error", "message": "Nepřihlášen"}), 401

    uid = str(u.get("id") or "")
    discord_id = str(u.get("discord_id") or "")
    app_id = str(u.get("app_id") or "")

    rules_out = []
    if db:
        try:
            rows = db.table("bus_notifications").select("*").execute().data or []
            user_rows = [
                r for r in rows 
                if str(r.get("user_session") or "") in (uid, discord_id, app_id)
            ]
            for r in user_rows:
                trig_raw = r.get("triggers") or "{}"
                trig = json.loads(trig_raw) if isinstance(trig_raw, str) else trig_raw
                rules_out.append({
                    "id": r["id"],
                    "label": r.get("label") or f"Autobus {r.get('identifier', '')}",
                    "identifier": str(r.get("identifier", "")),
                    "is_one_time": bool(r.get("is_one_time", False)),
                    "triggers": trig,
                    "fired_count": r.get("fired_count") or 0
                })
        except Exception as e:
            print(f"[RULES ERROR] {e}", flush=True)

    return jsonify({"status": "success", "rules": rules_out})

@app.route('/api/ucet/rules/delete', methods=['POST'])
def api_ucet_rule_delete():
    db = get_db()
    u = get_current_authenticated_user(db)
    if not u:
        return jsonify({"status": "error", "message": "Nepřihlášen"}), 401

    data = request.get_json(silent=True) or {}
    rule_id = data.get("id")
    if not rule_id:
        return jsonify({"status": "error", "message": "Chybí ID pravidla"}), 400

    if db:
        try:
            valid_sessions = [str(u.get("id") or "")]
            if u.get("app_id"):
                valid_sessions.append(str(u.get("app_id")))
            did_u = str(u.get("discord_id") or "").strip()
            if did_u and did_u != "čeká na odpověd":
                valid_sessions.append(did_u)
            valid_sessions = [v for v in valid_sessions if v]
            if _is_user_admin(u, 'admin'):
                db.table("bus_notifications").delete().eq("id", rule_id).execute()
            else:
                existing_r = db.table("bus_notifications").select("id,user_session").eq("id", rule_id).execute().data
                if not existing_r:
                    return jsonify({"status": "error", "message": "Pravidlo nenalezeno"}), 404
                if str(existing_r[0].get("user_session") or "") not in valid_sessions:
                    return jsonify({"status": "error", "message": "Nemáte oprávnění smazat toto pravidlo"}), 403
                db.table("bus_notifications").delete().eq("id", rule_id).in_("user_session", valid_sessions).execute()
            try:
                from local_db import local_bus_notification_delete
                local_bus_notification_delete(rule_id)
            except Exception:
                pass
            try:
                import interaktivnimapa as _im
                _im._CACHED_NOTIF_RULES = [r for r in _im._CACHED_NOTIF_RULES if str(r.get("id")) != str(rule_id)]
                _im._CACHED_NOTIF_RULES_TS = 0
            except Exception:
                pass
            return jsonify({"status": "success"})
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500
    return jsonify({"status": "error", "message": "Databáze je nedostupná"}), 503

@app.route('/api/ucet/history', methods=['GET'])
def api_ucet_history():
    db = get_db()
    u = get_current_authenticated_user(db)
    if not u:
        return jsonify({"status": "error", "message": "Nepřihlášen"}), 401

    uid = str(u.get("id") or "")
    discord_id = str(u.get("discord_id") or "")
    app_id = str(u.get("app_id") or "")
    history_out = []
    if db:
        try:
            rows = db.table("bus_notifications").select("*").execute().data or []
            for r in rows:
                if str(r.get("user_session") or "") in (uid, discord_id, app_id):
                    last_f = r.get("last_fired_at")
                    if last_f:
                        history_out.append({
                            "id": r["id"],
                            "fired_at": last_f,
                            "line_short": str(r.get("identifier", "")),
                            "line_name": r.get("label", ""),
                            "message": f"Upozornění: {r.get('label') or r.get('identifier')}",
                            "trigger": "změna stavu",
                            "channel": "Discord DM"
                        })
        except Exception as e:
            print(f"[HISTORY ERROR] {e}", flush=True)

    return jsonify({"status": "success", "history": history_out})

@app.route('/dashboard/stats/clear_web', methods=['POST'])
@require_dash_level('superadmin')
def dashboard_stats_clear_web():
    try:
        try:
            from local_db import local_clear_web_visits
            local_clear_web_visits()
        except Exception:
            pass
        db = get_db()
        if db and not EGRESS_SAVE_MODE:
            try:
                db.table("page_visits").delete().neq("id", 0).execute()
            except Exception:
                pass
        flash("Data historie webových návštěv byla úspěšně vymazána.", "success")
    except Exception as e:
        flash(f"Chyba při mazání historie webu: {e}", "error")
    return redirect(url_for('dashboard_stats'))

@app.route('/dashboard/stats', methods=['GET'], strict_slashes=False)
def dashboard_stats():
    if not session.get('logged_in'):
        return redirect(url_for('dashboard_main'))

    now_dt = get_prague_time().replace(tzinfo=None)
    dates_7_days = [(now_dt - timedelta(days=i)).strftime("%d.%m.") for i in range(6, -1, -1)]

    # 1. Metriky WEBU
    web_total_visits = 0
    web_last_7_days = 0
    web_today_visits = 0
    country_totals = {}
    region_totals = {}
    recent_web_visits = []
    web_chart_7d = {d: 0 for d in dates_7_days}
    web_chart_24h = {f"{i:02d}:00": 0 for i in range(24)}

    # 2. Metriky APLIKACE
    app_total_launches = 0
    app_last_7_days = 0
    app_today_launches = 0
    app_online_users = []
    app_total_hours = 0
    recent_app_sessions = []
    top_active_users = []
    app_chart_7d = {d: 0 for d in dates_7_days}
    app_chart_24h = {f"{i:02d}:00": 0 for i in range(24)}

    try:
        db = get_db()
        # ── Načtení návštěvnosti WEBU (nejdřív z lokální SQLite, 0% zátěž na Supabase) ──
        visits = []
        try:
            from local_db import local_get_web_visits
            visits = local_get_web_visits(limit=2000)
        except Exception:
            pass

        if not visits and db and not EGRESS_SAVE_MODE:
            try:
                visits = db.table("page_visits").select("*").order("id", desc=True).limit(2000).execute().data or []
            except Exception:
                pass

        web_total_visits = len(visits)
        all_web_visits = []
        web_ip_map = {}
        web_chart_all_dict = {}

        for v in visits:
            c_raw = (v.get('country') or '').strip()
            parts = c_raw.split('|')
            cc = parts[0].lower().strip() if len(parts) > 0 and parts[0] else "cz"
            c_name = parts[1].strip() if len(parts) > 1 and parts[1] else "Česká republika"
            reg = parts[2].strip() if len(parts) > 2 else ""
            city = parts[3].strip() if len(parts) > 3 else ""
            path = parts[4].strip() if len(parts) > 4 else "/"
            ip = str(v.get('ip') or 'Neznámá').strip()

            flag_url = f"https://flagcdn.com/24x18/{cc}.png"
            if cc not in country_totals:
                country_totals[cc] = {"name": c_name, "count": 0, "flag": flag_url}
            country_totals[cc]["count"] += 1

            loc_label = f"{c_name} - {reg}" if reg else c_name
            if loc_label not in region_totals:
                region_totals[loc_label] = {"count": 0, "flag": flag_url, "city": city}
            region_totals[loc_label]["count"] += 1

            loc_display = f"{city}, {reg}" if (city and reg) else (reg or city or c_name)

            # Agregace IP adres pro sledování opakovaných návštěvníků
            if ip and ip != "Neznámá":
                if ip not in web_ip_map:
                    web_ip_map[ip] = {
                        "ip": ip,
                        "count": 0,
                        "location": loc_display,
                        "flag": flag_url,
                        "last_visited": v.get('visited_at', ''),
                        "paths": set()
                    }
                web_ip_map[ip]["count"] += 1
                if path:
                    web_ip_map[ip]["paths"].add(path)

            v_time_str = v.get('visited_at', '')
            try:
                v_time = datetime.strptime(v_time_str, "%d.%m.%Y %H:%M")
                if (now_dt - v_time).days <= 7:
                    web_last_7_days += 1
                if v_time.date() == now_dt.date():
                    web_today_visits += 1
                    h_str = v_time.strftime("%H:00")
                    if h_str in web_chart_24h:
                        web_chart_24h[h_str] += 1
                d_str = v_time.strftime("%d.%m.")
                if d_str in web_chart_7d:
                    web_chart_7d[d_str] += 1

                # Celá doba graf
                d_all_key = v_time.strftime("%d.%m.")
                web_chart_all_dict[d_all_key] = web_chart_all_dict.get(d_all_key, 0) + 1
            except Exception:
                pass

            all_web_visits.append({
                "id": v.get("id"),
                "ip": ip,
                "country_name": c_name,
                "flag": flag_url,
                "location": loc_display,
                "path": path,
                "visited_at": v_time_str
            })

        # Nejčastěji opakované IP adresy seřazené podle počtu návštěv
        top_repeated_ips = sorted(
            [
                {
                    "ip": data["ip"],
                    "count": data["count"],
                    "location": data["location"],
                    "flag": data["flag"],
                    "last_visited": data["last_visited"],
                    "paths_str": ", ".join(sorted(data["paths"]))[:50]
                }
                for data in web_ip_map.values()
            ],
            key=lambda x: x["count"],
            reverse=True
        )

        try:
            sorted_all_days = sorted(
                web_chart_all_dict.keys(),
                key=lambda d: datetime.strptime(d + str(now_dt.year), "%d.%m.%Y")
            )
        except Exception:
            sorted_all_days = list(web_chart_all_dict.keys())
        web_labels_all = sorted_all_days
        web_data_all = [web_chart_all_dict[k] for k in sorted_all_days]

        all_users = []
        if db and not is_supabase_restricted():
            try:
                all_users = db.table("users").select("id, discord_id, nick, avatar_url, role, is_online, last_active, total_time, launch_count").execute().data or []
            except Exception as e_users:
                check_supabase_error(e_users)
                all_users = []

        if not all_users:
            try:
                from local_db import _load_offline_admins
                for adm in _load_offline_admins():
                    all_users.append({
                        "id": adm.get("discord_id", "1"),
                        "discord_id": adm.get("discord_id", ""),
                        "nick": adm.get("nick", "marekk_czz"),
                        "avatar_url": "",
                        "role": adm.get("role", "DEV"),
                        "is_online": True,
                        "last_active": get_prague_time().strftime("%d.%m.%Y %H:%M"),
                        "total_time": 120,
                        "launch_count": 5
                    })
            except Exception:
                pass

        user_map = {}
        total_mins = 0
        for u in all_users:
            d_id = str(u.get("discord_id") or "")
            u_id = str(u.get("id") or "")
            if d_id:
                user_map[d_id] = u
            if u_id:
                user_map[f"email-{u_id}"] = u

            if u.get("is_online"):
                la_str = u.get("last_active")
                is_active = True
                if la_str:
                    try:
                        la_dt = datetime.strptime(la_str, "%d.%m.%Y %H:%M:%S" if la_str.count(':') == 2 else "%d.%m.%Y %H:%M")
                        if (now_dt - la_dt).total_seconds() > 180:
                            is_active = False
                    except Exception:
                        pass
                if is_active:
                    app_online_users.append(u)

            try:
                total_mins += int(u.get("total_time") or 0)
                app_total_launches += int(u.get("launch_count") or 0)
            except Exception:
                pass

        app_total_hours = round(total_mins / 60, 1)

        # Relace aplikace z app_sessions
        app_sessions_raw = []
        if db:
            try:
                app_sessions_raw = db.table("app_sessions").select("*").order("id", desc=True).limit(1000).execute().data or []
            except Exception as e_sess:
                check_supabase_error(e_sess)
                app_sessions_raw = []

        for s in app_sessions_raw:
            st_str = s.get("start_time") or ""
            et_str = s.get("end_time") or ""
            d_id = str(s.get("discord_id") or "")
            u_obj = user_map.get(d_id, {})

            try:
                fmt = "%d.%m.%Y %H:%M:%S" if st_str.count(':') == 2 else "%d.%m.%Y %H:%M"
                st_dt = datetime.strptime(st_str, fmt)
                if (now_dt - st_dt).days <= 7:
                    app_last_7_days += 1
                if st_dt.date() == now_dt.date():
                    app_today_launches += 1
                    h_str = st_dt.strftime("%H:00")
                    if h_str in app_chart_24h:
                        app_chart_24h[h_str] += 1
                d_str = st_dt.strftime("%d.%m.")
                if d_str in app_chart_7d:
                    app_chart_7d[d_str] += 1
            except Exception:
                pass

            duration_str = "Neznámá"
            is_active_session = False
            if st_str:
                try:
                    fmt_s = "%d.%m.%Y %H:%M:%S" if st_str.count(':') == 2 else "%d.%m.%Y %H:%M"
                    s_dt = datetime.strptime(st_str, fmt_s)
                    
                    e_dt = None
                    if et_str:
                        fmt_e = "%d.%m.%Y %H:%M:%S" if et_str.count(':') == 2 else "%d.%m.%Y %H:%M"
                        e_dt = datetime.strptime(et_str, fmt_e)
                    
                    # Kontrola, zda relace právě probíhá
                    ref_dt = e_dt or s_dt
                    if (now_dt - ref_dt).total_seconds() < 180 and u_obj.get("is_online"):
                        is_active_session = True
                        calc_e_dt = now_dt
                    else:
                        calc_e_dt = e_dt or s_dt

                    dur_sec = max(0, int((calc_e_dt - s_dt).total_seconds()))
                    if dur_sec < 60:
                        duration_str = f"{dur_sec}s"
                    elif dur_sec < 3600:
                        duration_str = f"{dur_sec // 60}m"
                    else:
                        duration_str = f"{dur_sec // 3600}h {(dur_sec % 3600) // 60}m"
                except Exception:
                    pass

            if len(recent_app_sessions) < 100:
                recent_app_sessions.append({
                    "user_nick": _best_nick(u_obj) if u_obj else (d_id or "Hráč"),
                    "discord_id": d_id,
                    "avatar_url": u_obj.get("avatar_url") or "",
                    "role": u_obj.get("role") or "User",
                    "start_time": st_str,
                    "duration": duration_str,
                    "is_active": is_active_session
                })

        # Top aktivní hráči
        valid_users = [u for u in all_users if (u.get("total_time") or 0) > 0 or (u.get("launch_count") or 0) > 0]
        valid_users.sort(key=lambda x: int(x.get("total_time") or 0), reverse=True)
        top_active_users = valid_users[:7]

    except Exception as e:
        check_supabase_error(e)
        print(f"[STATS] Chyba při načítání statistik: {e}", flush=True)
        if not is_supabase_restricted():
            flash(f"Chyba při načítání statistik: {e}", "error")

    gc.collect()
    return render_dashboard(
        HTML_STATS,
        web_total_visits=web_total_visits,
        web_last_7_days=web_last_7_days,
        web_today_visits=web_today_visits,
        country_totals=country_totals,
        region_totals=region_totals,
        recent_web_visits=all_web_visits[:25],
        all_web_visits=all_web_visits,
        top_repeated_ips=top_repeated_ips,
        web_labels_7d=json.dumps(list(web_chart_7d.keys())),
        web_data_7d=json.dumps(list(web_chart_7d.values())),
        web_labels_all=json.dumps(web_labels_all),
        web_data_all=json.dumps(web_data_all),
        web_labels_24h=json.dumps(list(web_chart_24h.keys())),
        web_data_24h=json.dumps(list(web_chart_24h.values())),
        
        app_total_launches=app_total_launches,
        app_last_7_days=app_last_7_days,
        app_today_launches=app_today_launches,
        app_online_count=len(app_online_users),
        app_online_users=app_online_users,
        app_total_hours=app_total_hours,
        recent_app_sessions=recent_app_sessions,
        top_active_users=top_active_users,
        app_labels_7d=json.dumps(list(app_chart_7d.keys())),
        app_data_7d=json.dumps(list(app_chart_7d.values())),
        app_labels_24h=json.dumps(list(app_chart_24h.keys())),
        app_data_24h=json.dumps(list(app_chart_24h.values())),
        supabase_restricted=is_supabase_restricted(),
        deploy_time=DEPLOY_TIME
    )

@app.route('/dashboard', methods=['GET', 'POST'], strict_slashes=False)
def dashboard_main():
    if not session.get('logged_in'): return render_public(HTML_LOGIN)
    users_data = []
    try:
        db = get_db()
        if db:
            query = db.table("users").select("*")
            f = request.args.get('filter')
            if f == 'banned': query = query.eq("is_banned", True).neq("is_deleted", True)
            elif f == 'deleted': query = query.eq("is_deleted", True)
            elif f: query = query.ilike("role", f"%{f}%").neq("is_deleted", True)
            else: query = query.neq("is_deleted", True).order("app_id")
            users_data = query.execute().data or []
            users_data = [u for u in users_data if not _is_tombstoned_user(u)]
            try:
                from mobilni_app import get_mobile_activity_map
                _mobil_activity = get_mobile_activity_map()
            except Exception:
                _mobil_activity = {}
            for _u in users_data:
                _mobil_last = None
                for _fld in ("discord_id", "id", "app_id"):
                    _val = _u.get(_fld)
                    if _val is not None and str(_val) in _mobil_activity:
                        _mobil_last = _mobil_activity[str(_val)]
                        break
                _u["mobil_last_active"] = _mobil_last
            now = get_prague_time().replace(tzinfo=None)
            stale_online_ids = []
            _now_epoch = time.time()
            for u in users_data:
                # Živá data z paměti (aktualizují se každý ping, bez zátěže DB) mají přednost před
                # last_active v DB, který se kvůli šetření zapisuje jen jednou za 5-10 minut.
                _live_ts = None
                for _k in _get_user_app_keys(u):
                    _t = _LAST_SEEN.get(_k)
                    if _t and (_live_ts is None or _t > _live_ts):
                        _live_ts = _t
                if _live_ts:
                    _live_dt = datetime.fromtimestamp(_live_ts, ZoneInfo('Europe/Prague')).replace(tzinfo=None)
                    _live_str = _live_dt.strftime("%d.%m.%Y %H:%M:%S")
                    _db_dt = None
                    try:
                        _db_dt = datetime.strptime(u.get("last_active") or "", "%d.%m.%Y %H:%M:%S")
                    except Exception:
                        pass
                    if _db_dt is None or _live_dt > _db_dt:
                        u["last_active"] = _live_str
                    u["is_online"] = (_now_epoch - _live_ts) <= 150
                    continue
                if u.get("is_online"):
                    la_str = u.get("last_active")
                    if la_str:
                        try:
                            last_dt = datetime.strptime(la_str, "%d.%m.%Y %H:%M:%S")
                            # DB se zapisuje jednou za 5-10 minut, proto práh 15 minut (dřív 90 s => hráč „offline“ během hry)
                            if (now - last_dt).total_seconds() > 900:
                                u["is_online"] = False
                                if u.get("discord_id"):
                                    stale_online_ids.append(u["discord_id"])
                        except: pass
            if stale_online_ids:
                def _bg_clear_stale(ids_to_clear):
                    try:
                        bg_db = get_db()
                        if bg_db:
                            for s_did in ids_to_clear:
                                try: bg_db.table("users").update({"is_online": False}).eq("discord_id", s_did).execute()
                                except: pass
                    except Exception as e:
                        print(f"[DASH STALE CLEAR ERR] {e}", flush=True)
                Thread(target=_bg_clear_stale, args=(stale_online_ids,), daemon=True).start()
    except Exception as e:
        err_str = str(e)
        if "402" in err_str or "egress" in err_str:
            flash("Nepodařilo se načíst data z databáze (limit vyčerpán). Jste v nouzovém režimu.", "warning")
        else:
            flash(f"Chyba při načítání dat: {e}", "error")
    return render_dashboard(HTML_DASHBOARD_MAIN, users=users_data, title="Přehled uživatelů", deploy_time=DEPLOY_TIME)

@app.route('/debug_log')
@require_dash_level('superadmin')
def view_debug_log():
    try:
        with open("debug_log.txt", "r", encoding="utf-8", errors="replace") as f:
            return f"<pre>{_html.escape(f.read())}</pre>"
    except Exception as e:
        return str(e)

@app.route('/dashboard/edit_user', methods=['POST'])
@require_dash_level('admin')
def edit_user():
    db = get_db()
    discord_id = request.form.get("discord_id")
    app_id = request.form.get("app_id")
    action = request.form.get("action")
    nick = request.form.get("nick")
    email = request.form.get("email")

    if email: email = email.strip()
    if not email: email = None  # Prevents unique constraint violation for empty strings

    if discord_id: discord_id = discord_id.strip()
    valid_discord_id = discord_id if (discord_id and discord_id not in ("None", "čeká na odpověd")) else None

    if not valid_discord_id and not app_id:
        flash(f"Chyba: Nebylo předáno discord_id ani app_id! (Akce: {action})", "error")
        return redirect(url_for('dashboard_main'))
    if not action:
        flash("Chyba: Nebyla předána žádná akce z tlačítka!", "error")
        return redirect(url_for('dashboard_main'))

    try:
        with open("debug_log.txt", "a") as f: f.write(f"edit_user called: discord_id={discord_id}, app_id={app_id}, action={action}\n")
    except: pass

    if db:
        # Helper pro stavbu query
        def build_query(updates):
            if valid_discord_id: return db.table("users").update(updates).eq("discord_id", valid_discord_id)
            else: return db.table("users").update(updates).eq("app_id", app_id)

        def build_delete_query(table):
            if valid_discord_id: return db.table(table).delete().eq("discord_id", valid_discord_id)
            else: return db.table(table).delete().eq("app_id", app_id)

        target_identifier = f"discord_id '{valid_discord_id}'" if valid_discord_id else f"app_id #{app_id}" 

        try:
            if action == 'save':
                r_str = ",".join(request.form.getlist("roles")) if request.form.getlist("roles") else "User"
                new_hwid = request.form.get("hwid", "").strip()
                new_ip = request.form.get("ip_address", "").strip()
                updates = {"nick": nick, "email": email, "role": r_str, "hwid": new_hwid, "ip_address": new_ip, "dashboard_access": True if request.form.get("dashboard_access") else False}
                res = build_query(updates).execute()
                try:
                    with open("debug_log.txt", "a") as f: f.write(f"save result: {res.data}\n")
                except: pass
                backup_update = dict(updates)
                if valid_discord_id:
                    backup_update["discord_id"] = str(valid_discord_id)
                if app_id and str(app_id).isdigit():
                    backup_update["app_id"] = int(app_id)
                _save_user_to_backup(backup_update)
                _AUTH_CACHE.clear()
                try:
                    if res.data:
                        _invalidate_session_cache(user_id=res.data[0].get("id"))
                except Exception:
                    pass
                # Odebrání/restorace mobilního přístupu podle role
                try:
                    _uid = res.data[0].get("id") if res.data else None
                    if "BT" in r_str.split(","):
                        clear_mobile_revocation(_uid, valid_discord_id, email)
                    else:
                        revoke_mobile_access(_uid, valid_discord_id, email, user_id=_uid)
                except Exception:
                    pass
                if valid_discord_id:
                    sync_roles_from_flask(valid_discord_id, r_str)
                    _AUTH_CACHE[str(valid_discord_id)] = (time.time(), normalize_role_string(r_str), False)
                flash('Údaje upraveny!', 'success')
            elif action == 'ban':
                try:
                    with open("debug_log.txt", "a") as f: f.write("executing ban query...\n")
                except: pass
                res = build_query({"is_banned": True, "dashboard_access": False}).execute()
                _AUTH_CACHE.clear()
                try:
                    if res.data:
                        _invalidate_session_cache(user_id=res.data[0].get("id"))
                except Exception:
                    pass
                try:
                    _uid = res.data[0].get("id") if res.data else None
                    revoke_mobile_access(_uid, valid_discord_id, email, user_id=_uid)
                except Exception:
                    pass
                if not res.data: flash(f"Chyba: Uživatel ({target_identifier}) nebyl v databázi nalezen.", "error")
                else: flash('BAN udělen.', 'warning')
                if bot.loop and bot.loop.is_running() and bot.is_ready() and valid_discord_id:
                    try: asyncio.run_coroutine_threadsafe(send_user_dm(valid_discord_id, "🔨 Účet zablokován", "Váš přístup do aplikace byl zablokován.", 0xef4444), bot.loop)
                    except: pass
                if valid_discord_id and str(session.get('discord_id')) == str(valid_discord_id): session.clear()
            elif action == 'unban':
                res = build_query({"is_banned": False}).execute()
                _AUTH_CACHE.clear()
                _invalidate_session_cache()
                try:
                    _uid = res.data[0].get("id") if res.data else None
                    clear_mobile_revocation(_uid, valid_discord_id, email)
                except Exception:
                    pass
                if not res.data: flash(f"Chyba: Uživatel ({target_identifier}) nebyl v databázi nalezen.", "error")
                else: flash('BAN zrušen.', 'success')
                if bot.loop and bot.loop.is_running() and bot.is_ready() and valid_discord_id:
                    try: asyncio.run_coroutine_threadsafe(send_user_dm(valid_discord_id, "🕊️ Účet odblokován", "Váš přístup do aplikace byl obnoven.", 0x10b981), bot.loop)
                    except: pass
            elif action == 'delete':
                try:
                    with open("debug_log.txt", "a") as f: f.write("executing delete query...\n")
                except: pass
                now_str = get_prague_time().strftime("%d.%m.%Y %H:%M")
                res = build_query({"is_deleted": True, "deleted_at": now_str, "dashboard_access": False}).execute()
                _AUTH_CACHE.clear()
                _invalidate_session_cache()
                try:
                    _uid = res.data[0].get("id") if res.data else None
                    revoke_mobile_access(_uid, valid_discord_id, email, user_id=_uid)
                except Exception:
                    pass
                if not res.data: flash(f"Chyba: Uživatel ({target_identifier}) nebyl v databázi nalezen pro smazání.", "error")
                else: flash('Účet smazán (Soft Delete).', 'danger')
                if valid_discord_id and str(session.get('discord_id')) == str(valid_discord_id): session.clear()
            elif action == 'restore':
                res = build_query({"is_deleted": False, "deleted_at": ""}).execute()
                _AUTH_CACHE.clear()
                _invalidate_session_cache()
                try:
                    _uid = res.data[0].get("id") if res.data else None
                    clear_mobile_revocation(_uid, valid_discord_id, email)
                except Exception:
                    pass
                if not res.data: flash(f"Chyba: Uživatel ({target_identifier}) nebyl v databázi nalezen.", "error")
                else: flash('Účet obnoven!', 'success')
            elif action == 'hard_delete':
                for t in ["user_stats_lines", "user_stats_stops", "app_sessions", "download_logs", "feedback", "read_messages"]:
                    try: build_delete_query(t).execute()
                    except: pass
                res = build_delete_query("users").execute()
                try:
                    from turso_db import _add_deleted_tombstone
                    _add_deleted_tombstone({"discord_id": valid_discord_id, "app_id": app_id})
                except Exception:
                    pass
                _invalidate_session_cache()
                try:
                    _uid = res.data[0].get("id") if res.data else None
                    revoke_mobile_access(_uid, valid_discord_id, email, user_id=_uid)
                except Exception:
                    pass
                _AUTH_CACHE.clear()
                if not res.data: flash(f"Chyba: Uživatel ({target_identifier}) nebyl nalezen pro permanentní smazání.", "error")
                else: flash('Účet a všechna jeho data byla trvale smazána.', 'dark')
                if valid_discord_id and str(session.get('discord_id')) == str(valid_discord_id): session.clear()
            
            adm = get_current_admin_name()
            send_log(f"👤 Úprava Uživatele ({action.upper()})", f"**Správce:** {adm}\n**Cíl:** `{target_identifier}` ({nick or ''})\n**Akce:** `{action}`", 0x38bdf8)
        except Exception as e:
            flash(f"Chyba při úpravě uživatele (akce {action}): {e}", "error")
    return redirect(url_for('dashboard_main'))

@app.route('/dashboard/app_management', methods=['GET'], strict_slashes=False)
def dashboard_app_management():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    db = get_db(); soft_enabled = True; launcher_enabled = True; dl_enabled = True; web_dl_enabled = True; web_login_enabled = True; map_enabled = True; web_maintenance = False; mobilni_app_enabled = True
    a_url = ''; a_text = ''; a_active = 'false'
    try:
        if db:
            s_resp = db.table("settings").select("*").in_("setting_key", ["software_enabled", "launcher_enabled", "downloads_enabled", "web_downloads_enabled", "web_login_enabled", "map_enabled", "web_maintenance", "mobilni_app_enabled", "announcement_url", "announcement_text", "announcement_active"]).execute().data or []
            for s in s_resp:
                k = s['setting_key']; v = str(s['setting_value'])
                vl = v.lower()
                if k == 'software_enabled': soft_enabled = vl != 'false'
                elif k == 'launcher_enabled': launcher_enabled = vl != 'false'
                elif k == 'downloads_enabled': dl_enabled = vl != 'false'
                elif k == 'web_downloads_enabled': web_dl_enabled = vl != 'false'
                elif k == 'web_login_enabled': web_login_enabled = vl != 'false'
                elif k == 'map_enabled': map_enabled = vl != 'false'
                elif k == 'web_maintenance': web_maintenance = vl == 'true'
                elif k == 'mobilni_app_enabled': mobilni_app_enabled = vl != 'false'
                elif k == 'announcement_url': a_url = v
                elif k == 'announcement_text': a_text = v
                elif k == 'announcement_active': a_active = vl
    except: pass
    return render_dashboard(HTML_APP_MANAGEMENT, soft_enabled=soft_enabled, launcher_enabled=launcher_enabled, dl_enabled=dl_enabled, web_dl_enabled=web_dl_enabled, web_login_enabled=web_login_enabled, map_enabled=map_enabled, web_maintenance=web_maintenance, mobilni_app_enabled=mobilni_app_enabled, deploy_time=DEPLOY_TIME, a_url=a_url, a_text=a_text, a_active=a_active)

async def _trigger_status_update():
    try:
        db = get_db()
        if not db: return
        s_resp = db.table("settings").select("*").in_("setting_key", ["software_enabled", "launcher_enabled", "downloads_enabled", "web_downloads_enabled", "web_login_enabled", "map_enabled", "web_maintenance"]).execute().data or []
        settings = {}
        for s in s_resp:
            settings[s['setting_key']] = str(s['setting_value']).lower()
            
        soft_enabled = settings.get('software_enabled', 'true') != 'false'
        launcher_enabled = settings.get('launcher_enabled', 'true') != 'false'
        dl_enabled = settings.get('downloads_enabled', 'true') != 'false'
        web_dl_enabled = settings.get('web_downloads_enabled', 'true') != 'false'
        web_login_enabled = settings.get('web_login_enabled', 'true') != 'false'
        map_enabled = settings.get('map_enabled', 'true') != 'false'
        web_maintenance = settings.get('web_maintenance', 'false') == 'true'

        embed = discord.Embed(title="📡 Stav systémů OIS IDPK", description="Zde naleznete aktuální globální stavy všech služeb.\nTento panel se automaticky aktualizuje.", color=0x38bdf8, timestamp=get_prague_time())
        
        embed.add_field(name="🌍 Web (Údržba)", value="🔴 OFFLINE (Údržba)" if web_maintenance else "🟢 ONLINE", inline=False)
        embed.add_field(name="💻 Herní Software", value="🟢 ONLINE" if soft_enabled else "🔴 OFFLINE", inline=False)
        embed.add_field(name="🚀 Zámek Launcheru", value="🟦 ODEMČEN" if launcher_enabled else "🟦 ZAMëN", inline=False)
        embed.add_field(name="📥 Stahování softwaru (Globální)", value="🟢 POVOLENO" if dl_enabled else "🔴 ZAKÁZÁNO", inline=False)
        embed.add_field(name="🌐 Stahování Launcheru na Webu", value="🟢 POVOLENO" if (dl_enabled and web_dl_enabled) else "🔴 ZAKÁZÁNO", inline=False)
        embed.add_field(name="🔐 Přihlašování na web", value="🟢 POVOLENO" if web_login_enabled else "🔴 ZAKÁZÁNO", inline=False)
        embed.add_field(name="🗺️ Interaktivní Mapa", value="🟢 ONLINE" if map_enabled else "🔴 OFFLINE", inline=False)
        
        embed.set_footer(text="Systémový Status")

        status_channel = discord.utils.get(bot.get_all_channels(), name="🛜・status")
        if not status_channel:
            status_channel = discord.utils.get(bot.get_all_channels(), name="status")
        
        if status_channel:
            bot_msg = None
            async for msg in status_channel.history(limit=20):
                if msg.author == bot.user and msg.embeds and "Stav systémů" in msg.embeds[0].title:
                    bot_msg = msg
                    break
            
            if bot_msg:
                await bot_msg.edit(embed=embed)
            else:
                await status_channel.send(embed=embed)
    except Exception as e:
        print(f"Error updating status channel: {e}")

def trigger_status_channel_update():
    if bot.loop and bot.loop.is_running() and bot.is_ready():
        asyncio.run_coroutine_threadsafe(_trigger_status_update(), bot.loop)

@app.route('/dashboard/toggle_launcher', methods=['POST'])
@require_dash_level('superadmin')
def toggle_launcher():
    new_status = request.form.get('new_status', 'True')
    db = get_db()
    if db:
        set_setting_db(db, "launcher_enabled", new_status)
        flash(f'Stav Launcheru: {"ZAPNUT" if new_status.lower() == "true" else "VYPNUT"}', 'success')
        adm = get_current_admin_name()
        send_log("🚀 Zámek Launcheru", f"**Uživatel:** {adm}\n**Nový stav:** {'ZAPNUTO' if new_status.lower() == 'true' else 'VYPNUTO'}", 0xf59e0b)
        trigger_status_channel_update()
    return redirect(url_for('dashboard_app_management'))

@app.route('/dashboard/set_announcement', methods=['POST'])
@require_dash_level('superadmin')
def set_announcement():
    announcements_json = request.form.get('announcements_json', '[]').strip()
    db = get_db()
    if db:
        set_setting_db(db, "announcement_data", announcements_json)
        flash('Oznámení byla uložena.', 'success')
        adm = get_current_admin_name()
        send_log("📣 Změna Globálních Oznámení", f"**Uživatel:** {adm}\nByla upravena globální oznámení.", 0x38bdf8)
    return redirect(url_for('dashboard_notifications'))

@app.route('/dashboard/toggle_software', methods=['POST'])
@require_dash_level('superadmin')
def toggle_software():
    new_status = request.form.get('new_status', 'True')
    db = get_db()
    if db:
        set_setting_db(db, "software_enabled", new_status)
        flash(f'Stav softwaru: {"ZAPNUT" if new_status.lower() == "true" else "VYPNUT"}', 'success')
        adm = get_current_admin_name()
        send_log("💻 Software / Spouštění hry", f"**Uživatel:** {adm}\n**Nový stav:** {'ZAPNUTO' if new_status.lower() == 'true' else 'VYPNUTO'}", 0xf59e0b)
        trigger_status_channel_update()
    return redirect(url_for('dashboard_app_management'))

@app.route('/dashboard/toggle_downloads', methods=['POST'])
@require_dash_level('superadmin')
def toggle_downloads():
    new_status = request.form.get('new_status', 'True')
    db = get_db()
    if db:
        set_setting_db(db, "downloads_enabled", new_status)
        flash(f'Stahování: {"POVOLENO" if new_status.lower() == "true" else "ZAKÁZÁNO"}', 'success')
        adm = get_current_admin_name()
        send_log("⬇️ Stahování hry v Launcheru", f"**Uživatel:** {adm}\n**Nový stav:** {'POVOLENO' if new_status.lower() == 'true' else 'ZAKÁZÁNO'}", 0x3b82f6)
        trigger_setup_messages_update()
        trigger_status_channel_update()
    ret = request.form.get('return_to', 'app_management')
    return redirect(url_for('dashboard_downloads' if ret == 'downloads' else 'dashboard_app_management'))

@app.route('/dashboard/toggle_web_downloads', methods=['POST'])
@require_dash_level('superadmin')
def toggle_web_downloads():
    new_status = request.form.get('new_status', 'True')
    db = get_db()
    if db:
        if set_setting_db(db, "web_downloads_enabled", new_status):
            is_on = new_status.lower() == 'true'
            flash(f'Stahování na webu: {"POVOLENO" if is_on else "ZAKÁZÁNO"}', 'success')
            adm = get_current_admin_name()
            send_log("🌐 Stahování Launcheru na webu", f"**Uživatel:** {adm}\n**Nový stav:** {'POVOLENO' if is_on else 'ZAKÁZÁNO (pouze stránka /download)'}", 0x3b82f6 if is_on else 0xef4444)
            trigger_status_channel_update()
        else:
            flash('Chyba: Databáze je nedostupná (limit vyčerpán), nastavení nelze změnit.', 'error')
    ret = request.form.get('return_to', 'app_management')
    return redirect(url_for('dashboard_downloads' if ret == 'downloads' else 'dashboard_app_management'))

@app.route('/dashboard/toggle_web_login', methods=['POST'])
@require_dash_level('superadmin')
def toggle_web_login():
    new_status = request.form.get('new_status', 'True')
    db = get_db()
    if db:
        set_setting_db(db, "web_login_enabled", new_status)
        adm = get_current_admin_name()
        send_log("🔐 Přihlašování na Web", f"**Uživatel:** {adm}\nPřihlašování na web bylo **{'POVOLENO' if new_status.lower() == 'true' else 'ZABLOKOVANÉ'}** přes dashboard.", 0xf59e0b)
        flash(f'Přihlašování na web: {"POVOLENO" if new_status.lower() == "true" else "ZABLOKOVANÉ"}', 'success')
        trigger_status_channel_update()
    return redirect(url_for('dashboard_app_management'))

@app.route('/dashboard/toggle_map', methods=['POST'])
@require_dash_level('superadmin')
def toggle_map():
    new_status = request.form.get('new_status', 'True')
    db = get_db()
    if db:
        if set_setting_db(db, "map_enabled", new_status):
            adm = get_current_admin_name()
            send_log("🗺️ Interaktivní Mapa", f"**Uživatel:** {adm}\nMapa byla **{'ZAPNUTA' if new_status.lower() == 'true' else 'VYPNUTA'}** přes dashboard.", 0x38bdf8)
            flash(f'Mapa: {"ZAPNUTA" if new_status.lower() == "true" else "VYPNUTA"}', 'success')
            trigger_status_channel_update()
        else:
            flash('Chyba: Databáze je nedostupná (limit vyčerpán), nastavení nelze změnit.', 'error')
    return redirect(url_for('dashboard_app_management'))

@app.route('/dashboard/toggle_mobilni_app', methods=['POST'])
@require_dash_level('superadmin')
def toggle_mobilni_app():
    new_status = request.form.get('new_status', 'True')
    db = get_db()
    if db:
        if set_setting_db(db, "mobilni_app_enabled", new_status):
            adm = get_current_admin_name()
            send_log("📱 Mobilní aplikace", f"**Uživatel:** {adm}\nMobilní aplikace byla **{'ZAPNUTA' if new_status.lower() == 'true' else 'VYPNUTA'}** přes dashboard.", 0x38bdf8)
            flash(f'Mobilní aplikace: {"ZAPNUTA" if new_status.lower() == "true" else "VYPNUTA"}', 'success')
        else:
            flash('Chyba: Databáze je nedostupná (limit vyčerpán), nastavení nelze změnit.', 'error')
    return redirect(url_for('dashboard_app_management'))

@app.route('/dashboard/toggle_maintenance', methods=['POST'])
@require_dash_level('superadmin')
def toggle_maintenance():
    new_status = request.form.get('new_status', 'False')
    db = get_db()
    if db:
        if set_setting_db(db, "web_maintenance", new_status):
            adm = get_current_admin_name()
            if new_status.lower() == 'true':
                send_log("🚧 Maintenance Mode ZAPNUT", f"**Uživatel:** {adm}\nWeb byl přepnut do maintenance módu. Probíhá přesměrování všech návštěvníků na /blocked.", 0xef4444)
            else:
                send_log("✅ Maintenance Mode VYPNUT", f"**Uživatel:** {adm}\nWeb byl obnoven z maintenance módu.", 0x10b981)
            flash(f'Maintenance: {"ZAPNUT - WEB JE OFFLINE" if new_status.lower() == "true" else "VYPNUT - WEB JE ONLINE"}', 'success' if new_status.lower() == 'false' else 'warning')
            trigger_status_channel_update()
        else:
            flash('Chyba: Databáze je nedostupná (limit vyčerpán), nastavení nelze změnit.', 'error')
    return redirect(url_for('dashboard_app_management'))

@app.route('/login_blocked')
def login_blocked_page():
    try:
        from html_templates import HTML_LOGIN_BLOCKED
        return render_template_string(HTML_LOGIN_BLOCKED)
    except:
        return "Přihlašování je momentálně vypnuté."

@app.route('/blocked')
def blocked_page():
    from html_templates import HTML_BLOCKED
    return HTML_BLOCKED, 200

@app.route('/api/admin/check')
def api_admin_check():
    """Quick endpoint for frontend to check if admin dashboard session is active."""
    return jsonify({"logged_in": bool(session.get('logged_in'))})


@app.route('/dashboard/notifications', methods=['GET'], strict_slashes=False)
def dashboard_notifications():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    messages = []
    announcements_json = '[]'
    
    # Legacy fallbacks
    a_url = ''; a_text = ''; a_active = 'false'; a_title = ''
    try:
        db = get_db()
        if db:
            s_resp = db.table("settings").select("*").in_("setting_key", ["announcement_data", "announcement_url", "announcement_text", "announcement_title", "announcement_active"]).execute().data or []
            has_data = False
            for s in s_resp:
                if s['setting_key'] == 'announcement_data': 
                    announcements_json = s['setting_value']
                    has_data = True
                elif s['setting_key'] == 'announcement_url': a_url = s['setting_value']
                elif s['setting_key'] == 'announcement_text': a_text = s['setting_value']
                elif s['setting_key'] == 'announcement_title': a_title = s['setting_value']
                elif s['setting_key'] == 'announcement_active': a_active = str(s['setting_value']).lower()
            
            if not has_data and a_url and a_text:
                # Migrate legacy to JSON format if present
                import json
                fallback = [{"id": "1", "active": (a_active == 'true'), "urls": a_url, "title": a_title, "text": a_text}]
                announcements_json = json.dumps(fallback)
                
            msgs = db.table("app_messages").select("*").order("created_at", desc=True).execute().data or []
            now = get_prague_time().replace(tzinfo=None)
            for m in msgs:
                is_arch = m.get('is_archived') in (1, '1', True, 'true', 'True')
                if not is_arch:
                    exp_str = m.get('expires_at')
                    if exp_str and str(exp_str).strip():
                        try:
                            exp_dt = datetime.strptime(str(exp_str).strip(), "%d.%m.%Y %H:%M")
                            if now > exp_dt:
                                db.table("app_messages").update({"is_archived": 1}).eq("message_id", m["message_id"]).execute()
                                is_arch = True
                        except: pass
                m['is_archived'] = is_arch
                m['repeat'] = m.get('repeat') in (1, '1', True, 'true', 'True')
            messages = msgs
    except: pass
    return render_dashboard(HTML_NOTIFICATIONS, messages=messages, deploy_time=DEPLOY_TIME, announcements_json=announcements_json)

@app.route('/dashboard/sprava-notifikaci', methods=['GET'], strict_slashes=False)
@app.route('/dashboard/notifikace', methods=['GET'], strict_slashes=False)
@require_dash_level('admin')
def dashboard_notifications_management():
    admin_nick = get_current_admin_name()
    return render_dashboard(HTML_DASHBOARD_NOTIFICATIONS_MGMT, admin_nick=admin_nick, deploy_time=DEPLOY_TIME)


@app.route('/dashboard/interaktivni-mapa', methods=['GET'], strict_slashes=False)
@require_dash_level('admin')
def dashboard_interaktivni_mapa():
    admin_nick = get_current_admin_name()
    return render_dashboard(HTML_INTERAKTIVNI_MAPA_DASHBOARD, admin_nick=admin_nick, deploy_time=DEPLOY_TIME)

@app.route('/dashboard/send_app_message', methods=['POST'])
def send_app_message():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    db = get_db()
    if db:
        try:
            db.table("app_messages").insert({"message_id": str(uuid.uuid4()), "target_type": request.form.get("target_type", "GLOBAL"), "target_data": request.form.get("target_data", "").strip(), "title": request.form.get("title", "Zpráva od vývojáře"), "content": request.form.get("content", ""), "repeat": True if request.form.get("repeat") else False, "link_url": request.form.get("link_url", "") if request.form.get("has_link") else "", "expires_at": request.form.get("expires_at", ""), "is_archived": False, "created_at": get_prague_time().strftime("%d.%m.%Y %H:%M")}).execute()
            flash('Oznámení odesláno!', 'success')
        except Exception as e: flash(f"Chyba: {e}", "error")
    return redirect(url_for('dashboard_notifications'))

@app.route('/dashboard/archive_app_message', methods=['POST'])
def archive_app_message():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    db = get_db(); msg_id = request.form.get("message_id")
    if db and msg_id:
        try: db.table("app_messages").update({"is_archived": True}).eq("message_id", msg_id).execute()
        except: pass
    return redirect(url_for('dashboard_notifications'))

@app.route('/dashboard/delete_app_message', methods=['POST'])
def delete_app_message():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    db = get_db(); msg_id = request.form.get("message_id")
    if db and msg_id:
        try: db.table("app_messages").delete().eq("message_id", msg_id).execute()
        except: pass
    return redirect(url_for('dashboard_notifications'))

@app.route('/dashboard/downloads', methods=['GET'], strict_slashes=False)
def dashboard_downloads():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    versions = []; enabled = True; web_dl_enabled = True; launcher_url = ""; launcher_version = "1.0.0"
    try:
        db = get_db()
        if db:
            set_resp = db.table("settings").select("*").eq("setting_key", "downloads_enabled").execute().data or []
            if set_resp and str(set_resp[0].get('setting_value')).lower() == 'false': enabled = False

            web_dl_resp = db.table("settings").select("*").eq("setting_key", "web_downloads_enabled").execute().data or []
            if web_dl_resp and str(web_dl_resp[0].get('setting_value')).lower() == 'false': web_dl_enabled = False
            
            url_resp = db.table("settings").select("setting_value").eq("setting_key", "launcher_download_url").execute().data or []
            if url_resp: launcher_url = url_resp[0].get("setting_value", "")
            
            ver_resp = db.table("settings").select("setting_value").eq("setting_key", "launcher_version").execute().data or []
            if ver_resp: launcher_version = ver_resp[0].get("setting_value", "1.0.0")

            launcher_url = get_cached_setting("launcher_download_url", launcher_url)
            launcher_version = get_cached_setting("launcher_version", launcher_version)
            
            raw_versions = db.table("software_versions").select("*").order("id", desc=True).execute().data or []
            if not raw_versions:
                raw_versions = _get_fallback_versions()
            dedup_versions = []
            seen_v = set()
            for v in raw_versions:
                k = (str(v.get("db_version") or "").strip().lower(), str(v.get("version_name") or "").strip().lower())
                if k != ("", "") and k in seen_v:
                    continue
                seen_v.add(k)
                dedup_versions.append(v)
            versions = [normalize_version_item(v) for v in dedup_versions]
    except Exception as e:
        flash(f"Chyba DB: {e}", "error")
        versions = [normalize_version_item(v) for v in _get_fallback_versions()]
    return render_dashboard(HTML_DOWNLOADS_MGMT, versions=versions, enabled=enabled, web_dl_enabled=web_dl_enabled, deploy_time=DEPLOY_TIME, launcher_url=launcher_url, launcher_version=launcher_version)

@app.route('/dashboard/update_launcher_url', methods=['POST'])
@require_dash_level('superadmin')
def dashboard_update_launcher_url():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
        
    new_url = request.form.get('launcher_url', '').strip()
    new_ver = request.form.get('launcher_version', '').strip() or '1.0.0'
    db = get_db()
    if db:
        check = db.table("settings").select("id").eq("setting_key", "launcher_download_url").execute().data
        if check:
            db.table("settings").update({"setting_value": new_url}).eq("setting_key", "launcher_download_url").execute()
        else:
            db.table("settings").insert({"setting_key": "launcher_download_url", "setting_value": new_url}).execute()

        check_v = db.table("settings").select("id").eq("setting_key", "launcher_version").execute().data
        if check_v:
            db.table("settings").update({"setting_value": new_ver}).eq("setting_key", "launcher_version").execute()
        else:
            db.table("settings").insert({"setting_key": "launcher_version", "setting_value": new_ver}).execute()

        try:
            from turso_db import _local_upsert_setting
            if new_url: _local_upsert_setting("launcher_download_url", new_url)
            if new_ver: _local_upsert_setting("launcher_version", new_ver)
        except Exception:
            pass

        _SETTINGS_CACHE["launcher_download_url"] = (time.time(), new_url)
        _SETTINGS_CACHE["launcher_version"] = (time.time(), new_ver)

        flash('Odkaz a verze Launcheru byly úspěšně aktualizovány.', 'success')
        adm = get_current_admin_name()
        send_log("🔗 Změna odkazu a verze Launcheru", f"**Uživatel:** {adm}\n**Nová verze:** {new_ver}\n**Nový odkaz:** {new_url}", 0x3b82f6)
    return redirect(url_for('dashboard_downloads'))

@app.route('/dashboard/add_version', methods=['POST'])
@require_dash_level('superadmin')
def add_version():
    try:
        db = get_db()
        build_val = request.form.get("current_build", "").strip() or request.form.get("db_version", "").strip()
        patch_val = request.form.get("patch_url", "").strip()
        changelog_val = request.form.get("changelog", "").strip()
        notes_dict = {
            "build": build_val,
            "patch_url": patch_val,
            "changelog": changelog_val
        }
        row_vname = request.form.get("version_name", "").strip()
        row_dbver = request.form.get("db_version", "").strip()
        if not row_vname or not row_dbver:
            flash("Chyba: Název verze i Verze DB jsou povinné.", "error")
            return redirect(url_for('dashboard_downloads'))
        row = {
            "version_name": row_vname,
            "db_version": row_dbver,
            "file_url": request.form.get("file_url", "").strip(),
            "release_url": patch_val,
            "notes": json.dumps(notes_dict, ensure_ascii=False),
            "target_role": request.form.get("target_role", "User").strip(),
            "is_active": 1 if request.form.get("is_active") else 0,
            "eol_date": "",
            "show_in_launcher": 1 if request.form.get("show_in_launcher") else 0,
            "can_download": 1 if request.form.get("can_download") else 0,
            "can_launch": 1 if request.form.get("can_launch") else 0,
        }
        if db:
            try:
                # Kontrola existence verze před vložením (ochrana proti duplikaci)
                existing = db.table("software_versions").select("id").eq("db_version", row["db_version"]).execute().data or []
                if not existing and row["version_name"]:
                    existing = db.table("software_versions").select("id").eq("version_name", row["version_name"]).execute().data or []
                if existing:
                    existing_id = existing[0].get("id")
                    db.table("software_versions").update(row).eq("id", existing_id).execute()
                    sync_version_to_backup("edit", row, vid=existing_id)
                else:
                    db.table("software_versions").insert(row).execute()
                    sync_version_to_backup("add", row)
            except Exception as e:
                print(f"[add_version DB err] {e}", flush=True)
                sync_version_to_backup("add", row)
        else:
            sync_version_to_backup("add", row)
        flash('Nová verze vydána!', 'success')
        adm = get_current_admin_name()
        send_log("🚀 Vydána nová verze", f"**Uživatel:** {adm}\n**Název:** {row['version_name']}\n**Build:** `{build_val}`\n**Role:** {row['target_role']}", 0x10b981)
        if request.form.get("send_discord"):
            send_discord_update_announcement(row['version_name'], build_val, changelog_val, row['target_role'], "", update_type="version", file_url=row['file_url'])
        trigger_setup_messages_update()
    except Exception as e: flash(f'Chyba: {e}', 'error')
    return redirect(url_for('dashboard_downloads'))

@app.route('/dashboard/edit_version', methods=['POST'])
@require_dash_level('superadmin')
def edit_version():
    try:
        db = get_db()
        vid = request.form.get("version_id")
        build_val = request.form.get("current_build", "").strip()
        patch_val = request.form.get("patch_url", "").strip()
        notes_dict = {}
        if vid and db:
            try:
                ex = db.table("software_versions").select("notes, release_url").eq("id", int(vid) if str(vid).isdigit() else vid).execute().data
                if ex and ex[0].get("notes"):
                    try: notes_dict = json.loads(ex[0]["notes"])
                    except: notes_dict = {"changelog": ex[0]["notes"]}
            except: pass
        if build_val: notes_dict["build"] = build_val
        if patch_val: notes_dict["patch_url"] = patch_val
        if request.form.get("changelog"): notes_dict["changelog"] = request.form.get("changelog").strip()

        row_vname = request.form.get("version_name", "").strip()
        row_dbver = request.form.get("db_version", "").strip()
        if not row_vname or not row_dbver:
            flash("Chyba: Název verze i Verze DB jsou povinné.", "error")
            return redirect(url_for('dashboard_downloads'))
        row = {
            "version_name": row_vname,
            "db_version": row_dbver,
            "file_url": request.form.get("file_url", "").strip(),
            "release_url": patch_val or notes_dict.get("patch_url", ""),
            "notes": json.dumps(notes_dict, ensure_ascii=False),
            "target_role": request.form.get("target_role", "User").strip(),
            "is_active": 1 if request.form.get("is_active") else 0,
            "eol_date": request.form.get("eol_date", "").strip(),
            "show_in_launcher": 1 if request.form.get("show_in_launcher") else 0,
            "can_download": 1 if request.form.get("can_download") else 0,
            "can_launch": 1 if request.form.get("can_launch") else 0,
        }
        if db:
            try: db.table("software_versions").update(row).eq("id", int(vid) if str(vid).isdigit() else vid).execute()
            except Exception as e: print(f"[edit_version DB err] {e}", flush=True)
        sync_version_to_backup("edit", row, vid)
        flash('Verze upravena.', 'success')
        adm = get_current_admin_name()
        send_log("✏️ Úprava verze", f"**Uživatel:** {adm}\n**Název:** {row['version_name']}\n**Stahovat:** {'Ano' if row['can_download'] else 'Ne'}\n**Spustit:** {'Ano' if row['can_launch'] else 'Ne'}", 0xf59e0b)
        trigger_setup_messages_update()
    except Exception as e: flash(f'Chyba: {e}', 'error')
    return redirect(url_for('dashboard_downloads'))

@app.route('/dashboard/publish_patch', methods=['POST'])
@require_dash_level('superadmin')
def dashboard_publish_patch():
    try:
        db = get_db()
        vid = request.form.get("version_id")
        form_vname = request.form.get("version_name", "").strip()
        form_dbver = request.form.get("db_version", "").strip()
        form_role = request.form.get("target_role", "").strip()
        current_build = request.form.get("current_build", "").strip()
        patch_url = request.form.get("patch_url", "").strip()
        changelog = request.form.get("changelog", "").strip()
        send_discord = bool(request.form.get("send_discord"))

        existing_version = None
        if db and vid:
            try:
                v_data = db.table("software_versions").select("*").eq("id", int(vid) if str(vid).isdigit() else vid).execute().data
                if v_data:
                    candidate = v_data[0]
                    if not form_dbver or str(candidate.get("db_version", "")).strip().lower() == form_dbver.lower():
                        existing_version = candidate
            except Exception as e:
                print(f"[publish_patch read err] {e}", flush=True)

        if not existing_version and db and form_dbver:
            try:
                v_data2 = db.table("software_versions").select("*").eq("db_version", form_dbver).execute().data
                if v_data2:
                    existing_version = v_data2[0]
            except Exception as e:
                print(f"[publish_patch dbver read err] {e}", flush=True)

        if not existing_version:
            fallback_list = _get_fallback_versions()
            if form_dbver:
                for fv in fallback_list:
                    if str(fv.get("db_version", "")).strip().lower() == form_dbver.lower():
                        existing_version = fv
                        break
            if not existing_version and not form_dbver:
                for fv in fallback_list:
                    if str(fv.get("id")) == str(vid):
                        existing_version = fv
                        break

        if not existing_version:
            flash("Chyba: Verze nebyla nalezena.", "error")
            return redirect(url_for('dashboard_downloads'))

        target_vid = existing_version.get("id") or vid
        v_name = form_vname or existing_version.get("version_name") or ""
        v_dbver = form_dbver or existing_version.get("db_version") or ""
        if not target_vid or (not str(v_name).strip() and not str(v_dbver).strip()):
            flash("Chyba: Nelze vydat build pro neplatný nebo prázdný záznam verze.", "error")
            return redirect(url_for('dashboard_downloads'))
        t_role = form_role or existing_version.get("target_role", "User")

        notes_dict = {
            "build": current_build or existing_version.get("db_version", ""),
            "patch_url": patch_url,
            "changelog": changelog,
            "updated_at": get_prague_time().strftime("%d.%m.%Y %H:%M:%S")
        }
        notes_str = json.dumps(notes_dict, ensure_ascii=False)
        update_data = {
            "release_url": patch_url,
            "notes": notes_str
        }

        if db and target_vid:
            try:
                db.table("software_versions").update(update_data).eq("id", int(target_vid) if str(target_vid).isdigit() else target_vid).execute()
            except Exception as e:
                print(f"[publish_patch update err] {e}", flush=True)

        merged_backup_data = dict(existing_version)
        merged_backup_data.update(update_data)
        sync_version_to_backup("edit", merged_backup_data, target_vid)

        adm = get_current_admin_name()
        send_log("🚀 Vydán nový build / patch", f"**Uživatel:** {adm}\n**Verze:** {v_name}\n**Build:** `{current_build}`\n**Patch:** {patch_url or 'Nezadáno'}", 0x10b981)

        # Odeslání do Discord kanálu 👷‍♂️・aktulizace
        if send_discord:
            sent = send_discord_update_announcement(v_name, current_build, changelog, t_role, patch_url, update_type="patch")
            if sent:
                flash(f"Build {current_build} byl úspěšně nastaven a oznámení bylo odesláno na Discord do kanálu 👷‍♂️・aktulizace!", "success")
            else:
                flash(f"Build {current_build} byl nastaven. Oznámení na Discord se nepodařilo odeslat (bot není připojen nebo kanál nebyl nalezen).", "warning")
        else:
            flash(f"Build {current_build} byl úspěšně nastaven!", "success")

        trigger_setup_messages_update()
    except Exception as e:
        flash(f"Chyba při vydávání buildu: {e}", "error")

    return redirect(url_for('dashboard_downloads'))


@app.route('/api/launcher/email_poll', methods=['POST'])
def api_launcher_email_poll():
    data = request.get_json(silent=True) or {}
    email = str(data.get('email', '')).strip().lower()
    if not email:
        return jsonify({"status": "error", "message": "Missing email"})
    try:
        db = get_db()
        auth_state = _EMAIL_AUTH_STATUS.get(email)
        if auth_state and auth_state.get("status") == "approved":
            _EMAIL_AUTH_STATUS.pop(email, None)
            u = auth_state.get("user") or {}
            if u.get("is_banned") or u.get("is_deleted"):
                return jsonify({"status": "error", "message": "Tento účet je zablokován nebo smazán."}), 403
            perm_token = auth_state.get("perm_token") or _mint_session_for_user(db, u)
            raw_did = str(u.get("discord_id") or "").strip()
            d_id = raw_did if raw_did not in ("", "None", "čeká na odpověd") else f"email-{u.get('id')}"
            return jsonify({
                "status": "success",
                "web_session_token": perm_token,
                "discord_id": d_id,
                "email": u.get("email") or email,
                "nick": u.get("nick") or u.get("email") or email,
                "role": u.get("role") or "User"
            })
        elif auth_state and auth_state.get("status") == "waiting":
            import time as _t
            if _t.time() > auth_state.get("expires_at", 0):
                _EMAIL_AUTH_STATUS.pop(email, None)
                return jsonify({"status": "timeout", "message": "Platnost kódu vypršela."})
            return jsonify({"status": "waiting"})
    except Exception as e:
        print(f"[api_launcher_email_poll error] {e}", flush=True)
    return jsonify({"status": "waiting"})

@app.route('/api/launcher/email_verify', methods=['POST'])
def api_launcher_email_verify():
    data = request.get_json(silent=True) or {}
    email = str(data.get('email', '')).strip().lower()
    code = str(data.get('code', '')).strip().upper()
    if not email or not code or _is_reserved_login_token(code):
        return jsonify({"status": "error", "message": "Chybí e-mail nebo platný ověřovací kód."})
    client_ip = _get_client_ip()
    if not _rate_limit_check(f'launcher_email_verify:{client_ip}:{email}', 10, 300):
        return jsonify({"status": "error", "message": "Příliš mnoho pokusů. Zkuste to za chvíli."}), 429
    try:
        import time as _t
        db = get_db()
        u = None

        p = _PENDING_REGISTRATIONS.get(email)
        if p and str(p.get("token", "")).strip().upper() == code:
            pending = _PENDING_REGISTRATIONS.pop(email)
            if _t.time() > pending.get("expires_at", 0):
                return jsonify({"status": "error", "message": "Platnost kódu vypršela."})
            ok, user_rec, reason = ensure_user_in_db(email=pending["email"], nick=pending["nick"])
            if not ok or not user_rec:
                return jsonify({"status": "error", "message": f"Registrace selhala: {reason}"})
            _EMAIL_VERIFY_FAILS.pop(email, None)
            u = user_rec

        if not u and db:
            user_res = db.table("users").select("*").eq("email", email).execute().data or []
            for cand in user_res:
                cand_tok = str(cand.get("login_token", "")).strip().upper()
                if not _is_reserved_login_token(cand_tok) and cand_tok == code:
                    exp = _safe_int(cand.get('login_token_expires_at'))
                    if exp > 0 and _t.time() > exp:
                        try: db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", cand.get("id")).execute()
                        except: pass
                        return jsonify({"status": "error", "message": "Platnost kódu vypršela."})
                    try: db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", cand.get("id")).execute()
                    except: pass
                    _EMAIL_VERIFY_FAILS.pop(email, None)
                    u = cand
                    break

        if not u:
            for bu in _get_fallback_users():
                if str(bu.get("email") or "").strip().lower() == email and str(bu.get("login_token", "")).strip().upper() == code:
                    exp = _safe_int(bu.get("login_token_expires_at"))
                    if exp > 0 and _t.time() > exp:
                        continue
                    bu["login_token"] = ""
                    bu["login_token_expires_at"] = 0
                    _save_user_to_backup(bu)
                    _EMAIL_VERIFY_FAILS.pop(email, None)
                    u = bu
                    break
        if not u:
            st_mem = _EMAIL_AUTH_STATUS.get(email)
            if st_mem and st_mem.get("status") == "waiting" and str(st_mem.get("token", "")).strip().upper() == code:
                if _t.time() <= int(st_mem.get("expires_at") or 0):
                    cand_mem = find_user_record(email)
                    if cand_mem:
                        _EMAIL_VERIFY_FAILS.pop(email, None)
                        u = cand_mem

        if u:
            if u.get("is_banned") or u.get("is_deleted"):
                return jsonify({"status": "error", "message": "Tento účet je zablokován nebo smazán."}), 403
            perm_token = _mint_session_for_user(db, u)
            _RECENTLY_VERIFIED_TOKENS[f"{email}:{code}"] = {
                "time": _t.time(),
                "user": u,
                "perm_token": perm_token,
                "email": email
            }
            _EMAIL_AUTH_STATUS[email] = {
                "status": "approved",
                "user": u,
                "perm_token": perm_token,
                "approved_at": _t.time()
            }
            raw_did = str(u.get("discord_id") or "").strip()
            d_id = raw_did if raw_did not in ("", "None", "čeká na odpověd") else f"email-{u.get('id')}"
            return jsonify({
                "status": "success",
                "web_session_token": perm_token,
                "discord_id": d_id,
                "email": u.get("email") or email,
                "nick": u.get("nick") or u.get("email") or email,
                "role": u.get("role") or "User"
            })
        fails = _EMAIL_VERIFY_FAILS.get(email, 0) + 1
        _EMAIL_VERIFY_FAILS[email] = fails
        if fails >= 5:
            if db:
                try: db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("email", email).execute()
                except: pass
            _PENDING_REGISTRATIONS.pop(email, None)
            _EMAIL_AUTH_STATUS.pop(email, None)
            return jsonify({"status": "error", "message": "Příliš mnoho neplatných pokusů. Nechte si poslat nový kód."}), 429
    except Exception as e:
        print(f"[api_launcher_email_verify error] {e}", flush=True)
    return jsonify({"status": "error", "message": "Neplatný kód nebo vypršela platnost."})

@app.route('/api/launcher/user_info', methods=['POST', 'OPTIONS'], strict_slashes=False)
@app.route('/api/launcher/session_refresh', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_launcher_user_info():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    payload = request.get_json(silent=True) or {}
    discord_id = str(payload.get('discord_id') or '').strip()
    req_hwid = str(payload.get('hwid') or '').strip()
    db = get_db()

    tok_user = get_current_authenticated_user(db)
    user_record = None
    if discord_id:
        user_record = find_user_record(discord_id)
    if not user_record and tok_user:
        user_record = tok_user
    if not user_record:
        if not discord_id:
            return _cors_jsonify({"status": "error", "message": "Missing discord_id"}), 400
        return _cors_jsonify({
            "status": "error",
            "can_contact": True,
            "message": "Účet nebyl v databázi nalezen (byl smazán nebo ještě nebyl vytvořen). Pokud si myslíte, že jde o chybu, zašlete zprávu administrátorům na Discordu nebo přes formulář se svým Discord ID nebo přezdívkou."
        }), 403
    if user_record.get("is_banned"):
        return _cors_jsonify({"status": "banned", "message": "Tento účet má BAN."}), 403
    if user_record.get("is_deleted"):
        return _cors_jsonify({"status": "error", "message": "Tento účet byl smazán."}), 403

    try:
        lookup_id = discord_id or str(user_record.get("discord_id") or f"email-{user_record.get('id')}")
        role, is_banned = get_cached_user_role(lookup_id)
        if not role and user_record.get("role"):
            role = user_record.get("role")
        user_for_check = dict(user_record)
        if role:
            user_for_check["role"] = role
        is_admin = _is_user_admin(user_for_check, 'admin')

        avatar_url = user_record.get("avatar_url") or ""
        if db and not avatar_url:
            try:
                if lookup_id.startswith('email-'):
                    uid_part = lookup_id.split('-', 1)[1]
                    u_data = db.table("users").select("avatar_url").eq("id", uid_part).execute().data
                else:
                    u_data = db.table("users").select("avatar_url").eq("discord_id", lookup_id).execute().data
                if u_data:
                    avatar_url = u_data[0].get("avatar_url") or ""
            except Exception:
                pass

        if not avatar_url and lookup_id.isdigit() and hasattr(bot, 'is_ready') and bot.is_ready():
            try:
                for guild in bot.guilds:
                    m = guild.get_member(int(lookup_id))
                    if m and getattr(m, 'display_avatar', None):
                        avatar_url = str(m.display_avatar.url)
                        break
            except Exception:
                pass

        # Ověřit vazbu na PC/relaci před automatickým vydáním čerstvého session tokenu
        client_ip = _get_client_ip()
        db_hwid = str(user_record.get("hwid") or "").strip()
        db_ip = str(user_record.get("ip_address") or "").strip()
        tok_same_user = bool(tok_user and str(tok_user.get("id") or "") == str(user_record.get("id") or ""))
        hwid_clean = req_hwid if (len(req_hwid) >= 8 and not req_hwid.upper().startswith(("UNKNOWN", "FALLBACK", "NONE", "NULL"))) else ""
        hwid_matches = bool(db_hwid and db_hwid not in ("None", "") and hwid_clean and db_hwid == hwid_clean)
        ip_matches = bool(db_ip and client_ip and db_ip == client_ip)
        can_issue_token = tok_same_user or hwid_matches or (ip_matches and (not db_hwid or db_hwid in ("None", "") or not is_admin))

        issued_token = None
        if can_issue_token:
            issued_token = _make_launcher_session_token(user_for_check)
            _SESSION_CACHE[issued_token] = (time.time(), user_for_check)

        raw_did_u = str(user_record.get("discord_id") or "").strip()
        resolved_did = raw_did_u if raw_did_u and raw_did_u not in ("None", "čeká na odpověd") else f"email-{user_record.get('id')}"
        resp_payload = {
            "status": "success",
            "role": role,
            "is_admin": bool(is_admin),
            "can_manage_community": bool(is_admin),
            "app_id": user_record.get("app_id") or user_record.get("id"),
            "discord_id": resolved_did,
            "email": user_record.get("email") or "",
            "nick": user_record.get("nick") or "",
            "avatar_url": avatar_url,
            "is_banned": is_banned,
            "session_valid": bool(issued_token)
        }
        if issued_token:
            resp_payload["web_session_token"] = issued_token
        return _cors_jsonify(resp_payload)
    except Exception as e:
        print(f"[api_launcher_user_info error] {e}", flush=True)
        return _cors_jsonify({"status": "error", "message": str(e)})

@app.route('/api/launcher/versions')
def api_launcher_versions():
    """
    Vrátí seznam verzí pro Launcher podle role uživatele.
    Launcher posílá discord_id nebo email-<id> jako query param.
    """
    discord_id = request.args.get('discord_id', '')
    user_role = 'User'
    
    try:
        db = get_db()
        set_resp = db.table("settings").select("setting_value").eq("setting_key", "launcher_enabled").execute()
        if set_resp.data and str(set_resp.data[0].get('setting_value', 'True')).lower() == 'false':
            return jsonify({"status": "error", "message": "Launcher je z důvodu údržby dočasně uzamčen administrátorem."})
    except:
        pass

    try:
        db = get_db()
        if discord_id:
            user_rec = find_user_record(str(discord_id))
            if not user_rec:
                return jsonify({
                    "status": "error",
                    "can_contact": True,
                    "message": "Účet nebyl v databázi nalezen (byl smazán nebo ještě nebyl vytvořen). Spuštění ani stažení verzí není povoleno. Zašlete své Discord ID nebo přezdívku administrátorům."
                }), 403
            if user_rec.get("is_banned"):
                return jsonify({"status": "banned", "message": "Tento účet má BAN."}), 403
            role, is_banned = get_cached_user_role(discord_id)
            user_role = role
        
        user_role = normalize_role_string(user_role)
        all_versions = db.table('software_versions').select('*').eq('is_active', True).order('id', desc=True).execute().data or []
        if not all_versions:
            all_versions = [v for v in _get_fallback_versions() if v.get('is_active')]
        
        # Deduplikace verzí pro launcher a odfiltrování poškozených (null) záznamů
        dedup_launcher_versions = []
        seen_lv = set()
        for v in all_versions:
            raw_dbv = str(v.get("db_version") or "").strip()
            raw_vn = str(v.get("version_name") or "").strip()
            if (not raw_dbv or raw_dbv.lower() in ("null", "none", "undefined")) and (not raw_vn or raw_vn.lower() in ("null", "none", "undefined")):
                continue
            k = (raw_dbv.lower() or raw_vn.lower(), raw_vn.lower() or raw_dbv.lower())
            if k in seen_lv:
                continue
            seen_lv.add(k)
            dedup_launcher_versions.append(v)
        all_versions = dedup_launcher_versions
        
        ROLE_HIERARCHY = {'User': 1, 'BT': 2, 'DEV': 3, 'SA': 4}
        u_level = ROLE_HIERARCHY.get(user_role, 1)
        result = []
        for v in all_versions:
            v_role = v.get('target_role', 'User')
            v_norm = normalize_role_string(v_role)
            v_level = ROLE_HIERARCHY.get(v_norm, 1)
            has_access = (u_level >= v_level) or (user_role in ('SA', 'DEV'))
            show_l = v.get('show_in_launcher', 1)
            is_show = bool(show_l) and str(show_l).lower() not in ('0', 'false')
            can_dl = bool(v.get('can_download', 1)) and str(v.get('can_download', 1)).lower() not in ('0', 'false') and has_access
            can_ln = bool(v.get('can_launch', 1)) and str(v.get('can_launch', 1)).lower() not in ('0', 'false') and has_access
            v_norm_item = normalize_version_item(v)
            safe_vname = str(v.get('version_name') or v.get('db_version') or '').strip()
            safe_dbver = str(v.get('db_version') or v.get('version_name') or '').strip()
            result.append({
                'id': v.get('id'),
                'version_name': safe_vname,
                'db_version': safe_dbver,
                'current_build': v_norm_item.get('current_build') or safe_dbver,
                'patch_url': resolve_github_release_url(v_norm_item.get('patch_url')) if has_access and v_norm_item.get('patch_url') else None,
                'file_url': resolve_github_release_url(v.get('file_url')) if has_access and v.get('file_url') else None,
                'target_role': v_role,
                'show_in_launcher': is_show,
                'can_download': can_dl,
                'can_launch': can_ln,
                'has_access': has_access,
                'eol_date': v.get('eol_date', ''),
                'changelog': v_norm_item.get('changelog', '')
            })
        # Informace o nejnovejsi verzi Launcheru
        launcher_version = "1.0.0"
        launcher_url = "https://github.com/marek-1cz/IDPK-Palubni-Pocitac/releases/download/V1.6.2B/IDPK.Launcher.Setup.1.6.2.exe"
        try:
            ver_s = db.table("settings").select("setting_value").eq("setting_key", "launcher_version").execute().data
            if ver_s and ver_s[0].get('setting_value'):
                launcher_version = str(ver_s[0]['setting_value']).strip()
            url_s = db.table("settings").select("setting_value").eq("setting_key", "launcher_download_url").execute().data
            if url_s and url_s[0].get('setting_value'):
                launcher_url = str(url_s[0]['setting_value']).strip()
            launcher_version = get_cached_setting("launcher_version", launcher_version)
            launcher_url = get_cached_setting("launcher_download_url", launcher_url)
        except:
            pass

        return jsonify({
            'status': 'ok',
            'versions': result,
            'user_role': user_role,
            'launcher_version': launcher_version,
            'launcher_download_url': resolve_github_release_url(launcher_url)
        })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/api/launcher/contact_admin', methods=['GET', 'POST'])
@app.route('/launcher/kontakt', methods=['GET', 'POST'])
def api_launcher_contact_admin():
    """
    Pojistka pro smazane uzivatele:
    Umoznuje odeslat zpravu primo na Discord administratorum.
    """
    if request.method == 'GET' and not request.is_json and 'application/json' not in request.headers.get('Accept', ''):
        return """<!DOCTYPE html>
<html lang="cs">
<head><meta charset="utf-8"><title>Podpora Launcheru</title>
<style>
body{font-family:sans-serif;background:#0f172a;color:#f8fafc;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;}
.card{background:#1e293b;padding:32px;border-radius:12px;width:100%;max-width:440px;box-shadow:0 10px 25px rgba(0,0,0,0.5);border:1px solid #334155;}
h2{margin-top:0;color:#38bdf8;font-size:20px;}
label{display:block;margin:12px 0 4px;font-size:13px;color:#94a3b8;}
input,textarea{width:100%;box-sizing:border-box;padding:10px;background:#334155;border:1px solid #475569;border-radius:6px;color:#fff;font-size:14px;}
button{width:100%;padding:12px;background:#0284c7;color:#fff;border:none;border-radius:6px;font-weight:bold;margin-top:18px;cursor:pointer;font-size:14px;}
button:hover{background:#0369a1;}
</style></head>
<body>
<div class="card">
<h2>📩 Zpráva administrátorům</h2>
<p style="font-size:13px;color:#cbd5e1;line-height:1.5;">Váš účet nebyl v databázi nalezen nebo byl smazán. Zadejte své Discord ID nebo přezdívku a administrátoři vás budou kontaktovat.</p>
<form method="POST">
<label>Discord ID nebo přezdívka:</label>
<input type="text" name="identifier" required placeholder="např. 1528689345739882501 nebo Jmeno">
<label>Zpráva (volitelné):</label>
<textarea name="message" rows="3" placeholder="Popište problém s launcherem..."></textarea>
<button type="submit">Odeslat administrátorům</button>
</form>
</div>
</body></html>"""

    data = request.get_json(silent=True) or request.form or {}
    discord_id = str(data.get("discord_id") or data.get("identifier") or "").strip()
    nick = str(data.get("nick") or "").strip()
    user_msg = str(data.get("message") or "Uživatel hlásí problém se spuštěním launcheru (smazaný/žádný účet).").strip()

    if not discord_id and not nick:
        return jsonify({"status": "error", "message": "Zadejte své Discord ID nebo přezdívku."}), 400

    async def _send_support_alert():
        try:
            embed = discord.Embed(
                title="🚨 Žádost o přístup / Smazaný účet z launcheru",
                description=f"**Identifikátor:** {discord_id or nick}\n**Zpráva:**\n{user_msg}",
                color=0xf59e0b,
                timestamp=datetime.now(timezone.utc)
            )
            clean_id = discord_id.strip("<@!>")
            if clean_id.isdigit():
                embed.add_field(name="Uživatel", value=f"<@{clean_id}> (`{clean_id}`)", inline=True)
            for guild in bot.guilds:
                channel = discord.utils.find(lambda c: any(k in c.name.lower() for k in ["bot-dm", "admin", "log"]), guild.text_channels)
                if channel:
                    await channel.send(embed=embed)
                    break
        except Exception as e_snd:
            print(f"[LAUNCHER CONTACT] Chyba alertu: {e_snd}", flush=True)

    if bot and bot.is_ready():
        bot.loop.create_task(_send_support_alert())

    if request.is_json:
        return jsonify({"status": "success", "message": "Zpráva byla úspěšně předána administrátorům. Budeme vás kontaktovat."})
    else:
        return "<body style='background:#0f172a;color:#10b981;font-family:sans-serif;padding:50px;text-align:center;'><h2>✅ Zpráva byla úspěšně odeslána administrátorům.</h2><p style='color:#94a3b8;'>Můžete zavřít toto okno.</p></body>"

@app.route('/api/launcher/check_update', methods=['GET', 'POST'])
def api_launcher_check_update():
    """
    Endpoint pro kontrolu aktualizace Launcheru.
    Parametry: current_version (query param nebo JSON body)
    """
    current_ver = request.args.get('current_version') or (request.get_json(silent=True) or {}).get('current_version', '')
    current_ver = str(current_ver).strip()
    
    launcher_ver = "1.0.0"
    launcher_url = "https://github.com/marek-1cz/IDPK-Palubni-Pocitac/releases/download/V1.6.2B/IDPK.Launcher.Setup.1.6.2.exe"
    try:
        db = get_db()
        if db:
            ver_s = db.table("settings").select("setting_value").eq("setting_key", "launcher_version").execute().data
            if ver_s and ver_s[0].get('setting_value'):
                launcher_ver = str(ver_s[0]['setting_value']).strip()
            else:
                launcher_ver = get_cached_setting("launcher_version", launcher_ver)
            url_s = db.table("settings").select("setting_value").eq("setting_key", "launcher_download_url").execute().data
            if url_s and url_s[0].get('setting_value'):
                launcher_url = str(url_s[0]['setting_value']).strip()
            else:
                launcher_url = get_cached_setting("launcher_download_url", launcher_url)
    except Exception:
        pass
        
    has_update = False
    if current_ver and launcher_ver:
        import re
        def parse_v_tuple(v):
            return [int(x) for x in re.findall(r'\d+', str(v))]
        try:
            has_update = parse_v_tuple(launcher_ver) > parse_v_tuple(current_ver)
        except Exception:
            has_update = (launcher_ver != current_ver)

    return jsonify({
        "status": "ok",
        "has_update": has_update,
        "latest_version": launcher_ver,
        "current_version": current_ver,
        "download_url": resolve_github_release_url(launcher_url, prefer_setup_exe=True)
    })

@app.route('/dashboard/delete_version', methods=['POST'])
@require_dash_level('superadmin')
def delete_version():
    try:
        vid = request.form.get("version_id")
        db = get_db()
        if db:
            try: db.table("software_versions").delete().eq("id", int(vid) if str(vid).isdigit() else vid).execute()
            except Exception as e: print(f"[delete_version DB err] {e}", flush=True)
        sync_version_to_backup("delete", {}, vid)
        flash('Verze smazána.', 'success')
        adm = get_current_admin_name()
        send_log("🗑️ Smazána verze aplikace", f"**Uživatel:** {adm}\n**ID verze:** {vid}", 0xef4444)
        trigger_setup_messages_update()
    except: pass
    return redirect(url_for('dashboard_downloads'))


@app.route('/dashboard/pending_roles', methods=['GET'], strict_slashes=False)
def pending_roles():
    try: data = get_db().table("pending_roles").select("*").order("id").execute().data or [] if get_db() else []
    except: data = []
    return render_dashboard(HTML_PENDING_ROLES, pending=data, deploy_time=DEPLOY_TIME)

@app.route('/dashboard/ids', methods=['GET'], strict_slashes=False)
def dashboard_ids():
    try: data = get_db().table("users").select("*").order("app_id").execute().data or [] if get_db() else []
    except: data = []
    return render_dashboard(HTML_IDS, users=data, deploy_time=DEPLOY_TIME)

@app.route('/dashboard/team', methods=['GET'], strict_slashes=False)
def dashboard_team_page():
    try: data = get_db().table("team").select("*").execute().data or [] if get_db() else []
    except: data = []
    return render_dashboard(HTML_TEAM_ADD, team=data, deploy_time=DEPLOY_TIME)

@app.route('/dashboard/add_pending_role', methods=['POST'])
def add_pending_role():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    db = get_db()
    if db:
        try:
            roles_str = ",".join(request.form.getlist("roles")) if request.form.getlist("roles") else "User"
            db.table("pending_roles").insert({"discord_identifier": request.form.get("discord_identifier"), "roles": roles_str}).execute()
            flash('Rezervace vytvořena.', 'success')
        except Exception as e: flash(f"Chyba: {e}", "error")
    return redirect(url_for('pending_roles'))

@app.route('/dashboard/delete_pending_role', methods=['POST'])
def delete_pending_role():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    db = get_db(); p_id = request.form.get("pending_id")
    if db and p_id:
        try: db.table("pending_roles").delete().eq("id", p_id).execute()
        except: pass
    return redirect(url_for('pending_roles'))

@app.route('/dashboard/change_id', methods=['POST'])
def change_id():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    db = get_db()
    if db:
        try:
            discord_id = request.form.get("discord_id"); new_app_id = int(request.form.get("new_app_id"))
            db.table("users").update({"app_id": new_app_id}).eq("discord_id", discord_id).execute()
        except: pass
    return redirect(url_for('dashboard_ids'))

@app.route('/dashboard/add_team', methods=['POST'])
def add_team():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    db = get_db()
    if db:
        try:
            combined_roles = [f"{n.strip()}|{c.strip()}" for n, c in zip(request.form.getlist("role_name[]"), request.form.getlist("role_color[]")) if n.strip()]
            db.table("team").insert({"name": request.form.get("name"), "discord_nick": request.form.get("discord_nick"), "image_url": request.form.get("image_url"), "description": request.form.get("description"), "role_name": ",".join(combined_roles)}).execute()
        except: pass
    return redirect(url_for('dashboard_team_page'))

@app.route('/dashboard/delete_team', methods=['POST'])
def delete_team():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    db = get_db()
    if db:
        try: db.table("team").delete().eq("discord_nick", request.form.get("discord_nick")).execute()
        except: pass
    return redirect(url_for('dashboard_team_page'))

@app.route('/dashboard/supporters', methods=['GET'], strict_slashes=False)
def dashboard_supporters():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    pending_claims = []; supporters_history = []
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        ensure_d1_supporters_table(d1)
        pending_claims = d1.execute("SELECT * FROM supporters WHERE status IN ('pending', 'manual_review') ORDER BY id DESC") or []
        supporters_history = process_supporters(d1.execute("SELECT * FROM supporters WHERE status IN ('completed', 'active', 'rejected') ORDER BY id DESC") or [])
    except Exception as e:
        flash(f"Chyba DB: {e}", "error")
    return render_dashboard(HTML_SUPPORTERS_MGMT, pending_claims=pending_claims, supporters_history=supporters_history, deploy_time=DEPLOY_TIME)

@app.route('/dashboard/add_supporter', methods=['POST'])
@require_dash_level('admin')
def add_supporter():
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        ensure_d1_supporters_table(d1)
        name = request.form.get("name", "").strip()
        discord_nick = request.form.get("discord_nick", "").strip() or name
        amount = request.form.get("amount", "").strip()
        message = request.form.get("message", "").strip()
        norm_val, tier = _compute_supporter_norm_tier(amount)
        d1.execute(
            "INSERT INTO supporters (name, discord_nick, amount, norm_val, message, tier, status, sys_note, created_at) VALUES (?, ?, ?, ?, ?, ?, 'completed', 'Přidáno ručně', ?)",
            [name, discord_nick, amount, norm_val, message, tier, get_prague_time().strftime("%d.%m.%Y %H:%M")]
        )
        _invalidate_supporters_cache()
        discord_roles, _ = calculate_roles_for_supporter(amount)
        if discord_nick and bot.loop and bot.loop.is_running() and bot.is_ready() and user_exists_sync(discord_nick):
            asyncio.run_coroutine_threadsafe(assign_supporter_role(discord_nick, discord_roles), bot.loop)
            asyncio.run_coroutine_threadsafe(announce_new_supporter(discord_nick, amount, message, discord_roles), bot.loop)
            flash('Podporovatel přidán, role na Discordu přiděleny a oznámení odesláno.', 'success')
        else:
            flash('Podporovatel přidán na stránku (Discord uživatel nebyl nalezen automaticky).', 'success')
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            flash(f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže uložit podporovatele. Zkuste to prosím později.", "error")
        else:
            flash(f"Chyba: {e}", "error")
    return redirect(url_for('dashboard_supporters'))

@app.route('/dashboard/approve_claim', methods=['POST'])
@require_dash_level('admin')
def approve_claim():
    claim_id = request.form.get("claim_id")
    discord_nick = request.form.get("discord_nick", "").strip()
    amount = request.form.get("amount", "0").strip()
    if claim_id:
        try:
            from cloudflare_d1 import get_d1_client
            d1 = get_d1_client()
            ensure_d1_supporters_table(d1)
            rows = d1.execute("SELECT * FROM supporters WHERE id = ?", [int(claim_id)]) or []
            rec = rows[0] if rows else {}
            final_nick = discord_nick or rec.get("discord_nick") or rec.get("name") or ""
            final_amt = amount or rec.get("amount") or "0"
            msg = rec.get("message", "")
            discord_roles, _ = calculate_roles_for_supporter(final_amt)
            d1.execute("UPDATE supporters SET status = 'completed', discord_nick = ?, sys_note = 'Ručně schváleno' WHERE id = ?", [final_nick, int(claim_id)])
            _invalidate_supporters_cache()
            if final_nick and bot.loop and bot.loop.is_running() and bot.is_ready():
                asyncio.run_coroutine_threadsafe(assign_supporter_role(final_nick, discord_roles), bot.loop)
                asyncio.run_coroutine_threadsafe(announce_new_supporter(final_nick, final_amt, msg, discord_roles), bot.loop)
            flash('Schváleno, role přiděleny a oznámení odesláno na Discord!', 'success')
        except Exception as e:
            from cloudflare_d1 import D1BudgetExceeded
            if isinstance(e, D1BudgetExceeded):
                flash(f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže schválit žádost. Zkuste to prosím později.", "error")
            else:
                flash(f"Chyba: {e}", "error")
    return redirect(url_for('dashboard_supporters'))

@app.route('/dashboard/reject_claim', methods=['POST'])
@require_dash_level('admin')
def reject_claim():
    claim_id = request.form.get("claim_id")
    if claim_id:
        try:
            from cloudflare_d1 import get_d1_client
            d1 = get_d1_client()
            ensure_d1_supporters_table(d1)
            rows = d1.execute("SELECT * FROM supporters WHERE id = ?", [int(claim_id)]) or []
            rec = rows[0] if rows else {}
            reason = request.form.get("sys_note", "Zamítnuto")
            d1.execute("UPDATE supporters SET status = 'rejected', sys_note = ? WHERE id = ?", [reason, int(claim_id)])
            _invalidate_supporters_cache()
            dn = rec.get("discord_nick") or ""
            if dn and bot.loop and bot.loop.is_running() and bot.is_ready():
                asyncio.run_coroutine_threadsafe(send_user_dm(dn, "❌ Žádost o VIP role zamítnuta", f"Vaše žádost o spárování podpory z Buy Me a Coffee byla po kontrole zamítnuta.\n\n**Důvod:** {reason}", 0xef4444), bot.loop)
            flash('Zamítnuto.', 'success')
        except: pass
    return redirect(url_for('dashboard_supporters'))

@app.route('/dashboard/delete_supporter', methods=['POST'])
def delete_supporter():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    s_id = request.form.get("supporter_id")
    if s_id:
        try:
            from cloudflare_d1 import get_d1_client
            d1 = get_d1_client()
            ensure_d1_supporters_table(d1)
            d1.execute("DELETE FROM supporters WHERE id = ?", [int(s_id)])
            _invalidate_supporters_cache()
        except: pass
    return redirect(url_for('dashboard_supporters'))

@app.route('/dashboard/feedback', methods=['GET'], strict_slashes=False)
def dashboard_feedback():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    hwid_p = []; bypass_p = []; gen_p = []; res_all = []
    try:
        db = get_db()
        if db:
            data = db.table("feedback").select("*").order("id", desc=True).execute().data or []
            for item in data:
                if item.get('status') == 'pending':
                    if item.get('type') in ('HWID', 'HWID_IP'): hwid_p.append(item)
                    elif item.get('type') == 'ADMIN_BYPASS': bypass_p.append(item)
                    else: gen_p.append(item)
                else: res_all.append(item)
    except: pass
    return render_dashboard(HTML_FEEDBACK, hwid_pending=hwid_p, bypass_pending=bypass_p, general_pending=gen_p, resolved_all=res_all, deploy_time=DEPLOY_TIME)

def get_bot_loop():
    """Bezpečně získá běžící asyncio loop Discord bota bez vyvolání AttributeError v Discord.py 2.0+."""
    global BOT_ASYNC_LOOP
    try:
        if BOT_ASYNC_LOOP and BOT_ASYNC_LOOP.is_running():
            return BOT_ASYNC_LOOP
    except Exception:
        pass
    try:
        loop = getattr(bot, 'loop', None) or getattr(bot, '_loop', None)
        if loop and hasattr(loop, 'is_running') and loop.is_running():
            return loop
    except Exception:
        pass
    return None

@app.route('/dashboard/feedback_reset_hwid', methods=['POST'])
@require_dash_level('admin')
def feedback_reset_hwid():
    fb_id = request.form.get("feedback_id"); d_id = request.form.get("discord_id")
    db = get_db()
    if db and fb_id and d_id:
        now_str = get_prague_time().strftime("%d.%m.%Y %H:%M")
        db.table("users").update({"hwid": "", "ip_address": ""}).eq("discord_id", d_id).execute()
        db.table("feedback").update({"status": "resolved", "sys_note": f"HWID a IP resetovány [{now_str}]"}).eq("id", fb_id).execute()
        b_loop = get_bot_loop()
        if b_loop:
            asyncio.run_coroutine_threadsafe(send_user_dm(d_id, "🔄 Zámek PC Resetován", "Vaše žádost byla schválena. HWID a IP adresa byly resetovány.", 0x10b981), b_loop)
        flash('HWID a IP resetováno.', 'success')
    return redirect(url_for('dashboard_feedback'))

@app.route('/dashboard/feedback_reject', methods=['POST'])
def feedback_reject():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    fb_id = request.form.get("feedback_id"); d_id = request.form.get("discord_id"); reason = request.form.get("reason", "Zamítnuto.")
    db = get_db()
    if db and fb_id:
        now_str = get_prague_time().strftime("%d.%m.%Y %H:%M")
        db.table("feedback").update({"status": "resolved", "sys_note": f"Zamítnuto: {reason} [{now_str}]"}).eq("id", fb_id).execute()
        b_loop = get_bot_loop()
        if d_id and b_loop:
            asyncio.run_coroutine_threadsafe(send_user_dm(d_id, "❌ Žádost zamítnuta", f"**Důvod:** {reason}", 0xef4444), b_loop)
        flash('Žádost zamítnuta.', 'success')
    return redirect(url_for('dashboard_feedback'))

def dispatch_feedback_reply(fb_row, reply_text, delivery_channel="auto"):
    """
    Spolehlivě doručí odpověď na zpětnou vazbu / dotaz uživateli.
    Podporuje Discord DM, E-mail i automatický fallback.
    Vrací trojici: (is_success, detail_message, sys_note_string)
    """
    db = get_db()
    reply_pref = (fb_row.get("reply_pref") or "discord").lower().strip()
    target_email = str(fb_row.get("contact_email") or "").strip()
    target_discord = str(fb_row.get("contact_discord") or fb_row.get("discord_id") or "").strip()
    user_nick = str(fb_row.get("nick") or "").strip()
    orig_msg = str(fb_row.get("message") or "").strip()

    # Normalizace emailu pokud je zapsán v discord_id sloupci
    if not target_email and "@" in target_discord:
        target_email = target_discord
    if target_discord.startswith("email-") and db:
        try:
            uid = target_discord.split("-")[1]
            u = db.table("users").select("email, discord_id").eq("id", uid).execute().data
            if u:
                if u[0].get("email"): target_email = u[0]["email"]
                if u[0].get("discord_id"): target_discord = str(u[0]["discord_id"])
        except Exception:
            pass

    # Pokud target_discord není číselné snowflake ID, pokusit se dohledat v DB users
    if db and not target_discord.isdigit():
        lookup_candidates = [c for c in [target_discord, user_nick, target_email] if c]
        for c in lookup_candidates:
            try:
                col = "email" if "@" in c else "nick"
                u = db.table("users").select("discord_id, email").ilike(col, c).execute().data
                if u and u[0].get("discord_id"):
                    target_discord = str(u[0]["discord_id"])
                    if not target_email and u[0].get("email"):
                        target_email = str(u[0]["email"])
                    break
            except Exception:
                pass

    results = []
    discord_sent = False
    email_sent = False

    # 1. Odeslání do Discord DM
    want_discord = (delivery_channel in ("discord", "both")) or (delivery_channel == "auto" and reply_pref != "email")
    if want_discord:
        if target_discord:
            b_loop = get_bot_loop()
            if b_loop:
                try:
                    fields = [("Vaše původní zpráva", orig_msg[:1000])] if orig_msg else None
                    fut = asyncio.run_coroutine_threadsafe(
                        send_user_dm(target_discord, "📩 Odpověď na vaši zpětnou vazbu / dotaz", reply_text, 0x38bdf8, fields=fields),
                        b_loop
                    )
                    ok = fut.result(timeout=6.0)
                    if ok:
                        discord_sent = True
                        results.append("Discord DM doručeno")
                    else:
                        from interaktivnimapa import NOTIFICATION_DM_QUEUE
                        NOTIFICATION_DM_QUEUE.put({
                            "discord_id": target_discord,
                            "email": None,
                            "dm_text": f"📩 **Odpověď na vaši zpětnou vazbu / dotaz**\n\n{reply_text}",
                            "embed": {
                                "title": "📩 Odpověď na vaši zpětnou vazbu / dotaz",
                                "description": reply_text,
                                "color": 0x38bdf8,
                                "fields": ([{"name": "Vaše původní zpráva", "value": orig_msg[:1000]}] if orig_msg else [])
                            },
                            "rule_id": f"admin_reply_{int(time.time())}",
                            "trigger": "admin_feedback_reply",
                        })
                        results.append("Discord DM zařazeno do fronty (bot se připojuje)")
                        discord_sent = True
                except Exception as e_fut:
                    results.append(f"Discord DM chyba: {e_fut}")
            else:
                from interaktivnimapa import NOTIFICATION_DM_QUEUE
                NOTIFICATION_DM_QUEUE.put({
                    "discord_id": target_discord,
                    "email": None,
                    "dm_text": f"📩 **Odpověď na vaši zpětnou vazbu / dotaz**\n\n{reply_text}",
                    "embed": {
                        "title": "📩 Odpověď na vaši zpětnou vazbu / dotaz",
                        "description": reply_text,
                        "color": 0x38bdf8,
                        "fields": ([{"name": "Vaše původní zpráva", "value": orig_msg[:1000]}] if orig_msg else [])
                    },
                    "rule_id": f"admin_reply_{int(time.time())}",
                    "trigger": "admin_feedback_reply",
                })
                results.append("Discord DM zařazeno do fronty (bot se připojuje)")
                discord_sent = True
        else:
            results.append("Discord DM: Chybí číselné Discord ID")

    # 2. Odeslání na E-mail
    want_email = (delivery_channel in ("email", "both")) or (delivery_channel == "auto" and reply_pref == "email")
    # Pokud byla volba auto na Discord, ale Discord DM selhalo a máme e-mail, zkusit e-mail jako záchranu
    if not discord_sent and delivery_channel == "auto" and target_email and "@" in target_email:
        want_email = True

    if want_email:
        if target_email and "@" in target_email:
            if SMTP_EMAIL and SMTP_PASSWORD:
                try:
                    embed_data = {
                        "title": "📩 Odpověď na vaši zprávu / dotaz",
                        "description": reply_text,
                        "fields": [{"name": "Vaše původní zpráva", "value": orig_msg}] if orig_msg else []
                    }
                    send_notification_email_sync(target_email, embed_data, reply_text, is_one_time=True)
                    email_sent = True
                    results.append(f"E-mail odeslán na {target_email}")
                except Exception as e_em:
                    results.append(f"E-mail chyba: {e_em}")
            else:
                results.append("E-mail: SMTP server není nastaven")
        else:
            results.append("E-mail: Chybí platná e-mailová adresa")

    # Pokud byla volba na E-mail, ale ten selhal a máme Discord ID, zkusit Discord DM jako záchranu
    if not email_sent and not discord_sent and delivery_channel == "auto" and target_discord:
        b_loop = get_bot_loop()
        if b_loop:
            try:
                fields = [("Vaše původní zpráva", orig_msg[:1000])] if orig_msg else None
                fut = asyncio.run_coroutine_threadsafe(
                    send_user_dm(target_discord, "📩 Odpověď na vaši zpětnou vazbu / dotaz", reply_text, 0x38bdf8, fields=fields),
                    b_loop
                )
                ok = fut.result(timeout=6.0)
                if ok:
                    discord_sent = True
                    results.append("Discord DM doručeno (záchranný fallback)")
            except Exception:
                pass

    status_tag = []
    if discord_sent: status_tag.append("Discord DM")
    if email_sent: status_tag.append("E-mail")
    tag_str = f" [doručeno přes {', '.join(status_tag)}]" if status_tag else f" [uloženo v DB; {' | '.join(results)}]"

    now_str = get_prague_time().strftime("%d.%m.%Y %H:%M")
    sys_note_msg = f"Odpověď: {reply_text.strip()}{tag_str} [{now_str}]"
    return (discord_sent or email_sent), "; ".join(results), sys_note_msg

@app.route('/dashboard/feedback_resolve', methods=['POST'])
def feedback_resolve():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    fb_id = request.form.get("feedback_id")
    reply_text = request.form.get("reply_text")
    delivery_channel = request.form.get("delivery_channel", "auto")
    db = get_db()
    if db and fb_id:
        fb_data = db.table("feedback").select("*").eq("id", fb_id).execute()
        now_str = get_prague_time().strftime("%d.%m.%Y %H:%M")
        sys_note_msg = f"Vyřešeno [{now_str}]"
        
        if fb_data.data and reply_text and reply_text.strip():
            f_row = fb_data.data[0]
            ok, detail_msg, sys_note_msg = dispatch_feedback_reply(f_row, reply_text.strip(), delivery_channel)
            if ok:
                flash(f'Odpověď úspěšně odeslána: {detail_msg}', 'success')
            else:
                flash(f'Odpověď uložena, ale doručení selhalo: {detail_msg}', 'warning')
        else:
            flash('Ticket uzavřen.', 'success')
                
        db.table("feedback").update({"status": "resolved", "sys_note": sys_note_msg}).eq("id", fb_id).execute()
    return redirect(url_for('dashboard_feedback'))

@app.route('/dashboard/feedback_delete', methods=['POST'])
def feedback_delete():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    fb_id = request.form.get("feedback_id")
    db = get_db()
    if db and fb_id:
        db.table("feedback").delete().eq("id", fb_id).execute()
        flash('Záznam smazán.', 'success')
    return redirect(url_for('dashboard_feedback'))

@app.route('/dashboard/feedback_reply', methods=['POST'])
def feedback_reply():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    fb_id = request.form.get("feedback_id")
    msg = request.form.get("message") or request.form.get("reply_text")
    delivery_channel = request.form.get("delivery_channel", "auto")
    db = get_db()
    if db and fb_id and msg:
        fb_data = db.table("feedback").select("*").eq("id", fb_id).execute()
        if fb_data.data:
            f_row = fb_data.data[0]
            ok, detail_msg, sys_note_msg = dispatch_feedback_reply(f_row, msg.strip(), delivery_channel)
            db.table("feedback").update({"status": "resolved", "sys_note": sys_note_msg}).eq("id", fb_id).execute()
            if ok:
                flash(f'Odpověď odeslána: {detail_msg}', 'success')
            else:
                flash(f'Odpověď uložena: {detail_msg}', 'warning')
    return redirect(url_for('dashboard_feedback'))

@app.route('/dashboard/bypass_approve', methods=['POST'])
@require_dash_level('admin')
def bypass_approve():
    fb_id = request.form.get("feedback_id")
    db = get_db()
    if db and fb_id:
        fb = db.table("feedback").select("*").eq("id", fb_id).execute().data
        if fb:
            d_id = fb[0]['discord_id']
            now_str = get_prague_time().strftime("%d.%m.%Y %H:%M")
            db.table("users").update({"admin_bypass": True}).eq("discord_id", d_id).execute()
            db.table("feedback").update({"status": "resolved", "sys_note": f"Bypass schválen [{now_str}]"}).eq("id", fb_id).execute()
            if bot.loop and bot.loop.is_running() and bot.is_ready(): asyncio.run_coroutine_threadsafe(send_user_dm(d_id, "🔓 Přístup povolen", "Tvá žádost o jednorázový vstup do staré verze byla schválena.", 0x10b981), bot.loop)
            flash('Bypass schválen.', 'success')
    return redirect(url_for('dashboard_feedback'))

@app.route('/dashboard/bypass_reject', methods=['POST'])
def bypass_reject():
    if not session.get('logged_in'): return redirect(url_for('dashboard_main'))
    fb_id = request.form.get("feedback_id")
    db = get_db()
    if db and fb_id:
        fb = db.table("feedback").select("*").eq("id", fb_id).execute().data
        if fb:
            d_id = fb[0]['discord_id']
            now_str = get_prague_time().strftime("%d.%m.%Y %H:%M")
            db.table("feedback").update({"status": "resolved", "sys_note": f"Bypass zamítnut [{now_str}]"}).eq("id", fb_id).execute()
            if bot.loop and bot.loop.is_running() and bot.is_ready(): asyncio.run_coroutine_threadsafe(send_user_dm(d_id, "❌ Přístup zamítnut", "Tvá žádost o jednorázový vstup do staré verze byla administrátorem zamítnuta.", 0xef4444), bot.loop)
        flash('Bypass zamítnut.', 'success')
    return redirect(url_for('dashboard_feedback'))

@app.route('/dashboard/update_statuses', methods=['POST'])
@require_dash_level('superadmin')
def update_statuses():
    db = get_db()
    if db:
        try:
            statuses = {}
            for key, value in request.form.items():
                if key.startswith('status_'): statuses[key.replace('status_', '')] = value
            check = db.table("settings").select("*").eq("setting_key", "system_statuses").execute().data
            if check: db.table("settings").update({"setting_value": json.dumps(statuses)}).eq("setting_key", "system_statuses").execute()
            else: db.table("settings").insert({"setting_key": "system_statuses", "setting_value": json.dumps(statuses)}).execute()
            _SETTINGS_CACHE.pop("system_statuses", None)
            flash('Statusy uloženy!', 'success')
            adm = get_current_admin_name()
            send_log("📡 Změna Systémových Statusů", f"**Uživatel:** {adm}\nByly upraveny statusy systému.", 0x38bdf8)
        except Exception as e: flash(f'Chyba: {e}', 'error')
    return redirect(url_for('dashboard_app_management'))


# ─── Správa dashboard adminů ─────────────────────────────────────────────────

@app.route('/dashboard/admins', methods=['GET'], strict_slashes=False)
@require_dash_level('superadmin')
def dashboard_admins():
    admins = []
    try:
        db = get_db()
        if db:
            admins = db.table('users').select('discord_id, nick, dashboard_access, dashboard_level, role').eq('dashboard_access', True).order('nick').execute().data or []
    except Exception as e:
        flash(f'Chyba DB: {e}', 'error')
    return render_dashboard(_DASH_ADMINS_HTML, admins=admins, deploy_time=DEPLOY_TIME)

@app.route('/dashboard/admins/grant', methods=['POST'])
@require_dash_level('superadmin')
def dashboard_admins_grant():
    discord_id = request.form.get('discord_id', '').strip()
    level = request.form.get('level', 'viewer').strip().lower()
    if level not in ('viewer', 'admin', 'superadmin'):
        level = 'viewer'
    db = get_db()
    if not db or not discord_id:
        flash('Chybí Discord ID.', 'error')
        return redirect(url_for('dashboard_admins'))
    user = db.table('users').select('discord_id, nick').eq('discord_id', discord_id).execute().data
    if not user:
        flash(f'Uživatel s Discord ID {discord_id} nenalezen v databázi.', 'error')
        return redirect(url_for('dashboard_admins'))
    db.table('users').update({'dashboard_access': True, 'dashboard_level': level}).eq('discord_id', discord_id).execute()
    adm = get_current_admin_name()
    send_log('🔑 Dashboard přístup udělen', f'**Správce:** {adm}\nUživateli **{user[0].get("nick", discord_id)}** (`{discord_id}`) byl udělen přístup do dashboardu se úrovní **{level}**.', 0x38bdf8)
    flash(f'Přístup udělen: {user[0].get("nick", discord_id)} → {level}', 'success')
    return redirect(url_for('dashboard_admins'))

@app.route('/dashboard/admins/revoke', methods=['POST'])
@require_dash_level('superadmin')
def dashboard_admins_revoke():
    discord_id = request.form.get('discord_id', '').strip()
    # Superadmin nemůže odebrat sám sobě přístup
    if str(discord_id) == str(session.get('discord_id')):
        flash('Nemůžeš odebrat přístup sám sobě!', 'error')
        return redirect(url_for('dashboard_admins'))
    db = get_db()
    if not db or not discord_id:
        flash('Chybí Discord ID.', 'error')
        return redirect(url_for('dashboard_admins'))
    user = db.table('users').select('discord_id, nick').eq('discord_id', discord_id).execute().data
    db.table('users').update({'dashboard_access': False, 'dashboard_level': ''}).eq('discord_id', discord_id).execute()
    nick = user[0].get('nick', discord_id) if user else discord_id
    adm = get_current_admin_name()
    send_log('🔒 Dashboard přístup odebrán', f'**Správce:** {adm}\nUživateli **{nick}** (`{discord_id}`) byl odebrán dashboard přístup.', 0xef4444)
    flash(f'Přístup odebrán: {nick}', 'success')
    return redirect(url_for('dashboard_admins'))

@app.route('/dashboard/admins/change_level', methods=['POST'])
@require_dash_level('superadmin')
def dashboard_admins_change_level():
    discord_id = request.form.get('discord_id', '').strip()
    level = request.form.get('level', 'viewer').strip().lower()
    if level not in ('viewer', 'admin', 'superadmin'):
        level = 'viewer'
    if str(discord_id) == str(session.get('discord_id')):
        flash('Nemůžeš měnit vlastní úroveň!', 'error')
        return redirect(url_for('dashboard_admins'))
    db = get_db()
    if db and discord_id:
        db.table('users').update({'dashboard_level': level}).eq('discord_id', discord_id).execute()
        adm = get_current_admin_name()
        send_log('🛡️ Změna Admin Úrovně', f'**Správce:** {adm}\nUživateli `{discord_id}` byla nastavena úroveň **{level}**.', 0x38bdf8)
        flash(f'Úroveň změněna na {level}.', 'success')
    return redirect(url_for('dashboard_admins'))

_DASH_ADMINS_HTML = '''
<div style="max-width:900px;margin:0 auto;">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:24px;">
    <h2 style="margin:0;color:#38bdf8;"><i class="fas fa-shield-alt"></i> Správa dashboard adminů</h2>
  </div>
  <div style="background:#1e293b;border:1px solid #f59e0b;border-radius:10px;padding:16px;margin-bottom:24px;">
    <div style="color:#f59e0b;font-weight:bold;margin-bottom:10px;"><i class="fas fa-exclamation-triangle"></i> Přidat nového admina</div>
    <form method="POST" action="/dashboard/admins/grant" style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end;">
      <div><label style="font-size:12px;color:#94a3b8;">Discord ID uživatele</label><br>
        <input name="discord_id" type="text" placeholder="Např. 123456789012345678" style="background:#0f172a;color:#fff;border:1px solid #334155;border-radius:6px;padding:8px 12px;font-size:13px;width:230px;margin-top:4px;">
      </div>
      <div><label style="font-size:12px;color:#94a3b8;">Úroveň přístupu</label><br>
        <select name="level" style="background:#0f172a;color:#fff;border:1px solid #334155;border-radius:6px;padding:8px 12px;font-size:13px;margin-top:4px;">
          <option value="viewer">👁️ Viewer – pouze čtení</option>
          <option value="admin">🛡️ Admin – správa uživatelů</option>
          <option value="superadmin">⭐ Superadmin – vše</option>
        </select>
      </div>
      <button type="submit" style="background:#10b981;color:#fff;border:none;border-radius:6px;padding:9px 18px;font-weight:bold;cursor:pointer;"><i class="fas fa-plus"></i> Udělit přístup</button>
    </form>
  </div>
  <div style="background:#1e293b;border:1px solid #334155;border-radius:10px;overflow:hidden;">
    <table style="width:100%;border-collapse:collapse;font-size:13px;">
      <thead><tr style="background:#0f172a;">
        <th style="padding:10px 14px;text-align:left;color:#94a3b8;">Uživatel</th>
        <th style="padding:10px 14px;text-align:left;color:#94a3b8;">Discord ID</th>
        <th style="padding:10px 14px;text-align:left;color:#94a3b8;">Úroveň</th>
        <th style="padding:10px 14px;text-align:center;color:#94a3b8;">Akce</th>
      </tr></thead>
      <tbody>
      {% for a in admins %}
      <tr style="border-top:1px solid #334155;">
        <td style="padding:10px 14px;color:#fff;font-weight:bold;">{{ a.nick or "–" }}</td>
        <td style="padding:10px 14px;color:#94a3b8;font-family:monospace;">{{ a.discord_id }}</td>
        <td style="padding:10px 14px;">
          {% set lv = (a.dashboard_level or "admin").lower() %}
          {% if lv == "superadmin" %}<span style="background:rgba(245,158,11,.2);color:#f59e0b;border:1px solid #f59e0b;border-radius:20px;padding:2px 10px;font-size:11px;font-weight:bold;">⭐ Superadmin</span>
          {% elif lv == "admin" %}<span style="background:rgba(56,189,248,.15);color:#38bdf8;border:1px solid #38bdf8;border-radius:20px;padding:2px 10px;font-size:11px;font-weight:bold;">🛡️ Admin</span>
          {% else %}<span style="background:rgba(148,163,184,.1);color:#94a3b8;border:1px solid #334155;border-radius:20px;padding:2px 10px;font-size:11px;">👁️ Viewer</span>{% endif %}
        </td>
        <td style="padding:10px 14px;text-align:center;">
          {% if a.discord_id|string != session.get("discord_id")|string %}
          <form method="POST" action="/dashboard/admins/change_level" style="display:inline;">
            <input type="hidden" name="discord_id" value="{{ a.discord_id }}">
            <select name="level" onchange="this.form.submit()" style="background:#0f172a;color:#fff;border:1px solid #334155;border-radius:4px;padding:3px 6px;font-size:11px;">
              <option value="viewer" {% if (a.dashboard_level or "admin")=="viewer" %}selected{% endif %}>Viewer</option>
              <option value="admin" {% if (a.dashboard_level or "admin")=="admin" %}selected{% endif %}>Admin</option>
              <option value="superadmin" {% if (a.dashboard_level or "admin")=="superadmin" %}selected{% endif %}>Superadmin</option>
            </select>
          </form>
          <form method="POST" action="/dashboard/admins/revoke" style="display:inline;margin-left:6px;" onsubmit="return confirm('Odebrat přístup?');">
            <input type="hidden" name="discord_id" value="{{ a.discord_id }}">
            <button type="submit" style="background:rgba(239,68,68,.2);color:#ef4444;border:1px solid #ef4444;border-radius:4px;padding:3px 8px;font-size:11px;cursor:pointer;"><i class="fas fa-times"></i></button>
          </form>
          {% else %}
          <span style="color:#64748b;font-size:11px;">to jsi ty</span>
          {% endif %}
        </td>
      </tr>
      {% else %}
      <tr><td colspan="4" style="padding:20px;text-align:center;color:#64748b;">Žádní admini. Udělte přístup výše.</td></tr>
      {% endfor %}
      </tbody>
    </table>
  </div>
  <div style="margin-top:16px;background:#1e293b;border:1px solid #334155;border-radius:8px;padding:14px;font-size:12px;color:#94a3b8;line-height:1.7;">
    <b style="color:#38bdf8;">Vysvětlení úrovní:</b><br>
    👁️ <b>Viewer</b> – Pouze čte data (dashboard, statistiky, feedback seznam). Nemůže nic měnit.<br>
    🛡️ <b>Admin</b> – Může spravovat uživatele (ban, unban, edit, HWID reset), schvalovat role a feedback.<br>
    ⭐ <b>Superadmin</b> – Plný přístup včetně zapínání/vypínání systémů, verzí softwaru a správy dalších adminů.<br>
    <br><b style="color:#f59e0b;">⚠️ Tip:</b> Přístup udělíš také bot příkazem <code>!dashadd [discord_id] [viewer|admin|superadmin]</code>
  </div>
</div>
'''
# ─────────────────────────────────────────────────────────────────────────────
# KOMUNITNÍ LINKY & MODERACE HLÁŠENÍ (CLOUDFLARE D1 + R2 + DISCORD DM)
# ─────────────────────────────────────────────────────────────────────────────
import r2_storage
import zipfile
import io

def _notify_user_dm_safe(discord_id, title, description, color=0x38bdf8):
    """Bezpečné odeslání Discord DM autorovi linky přes běžící event loop bota."""
    try:
        if not discord_id or not bot.is_ready():
            return
        b_loop = get_bot_loop()
        if b_loop and b_loop.is_running():
            asyncio.run_coroutine_threadsafe(
                send_user_dm(str(discord_id), title, description, color),
                b_loop
            )
    except Exception as e:
        print(f"[COMMUNITY_NOTIFY] Chyba při odesílání DM uživateli {discord_id}: {e}")

def compute_auto_route_name(stops_list, current_name=None, route_number=None):
    """Automaticky vytvoří název trasy jako v jízdním řádu (Výchozí – Cílová zastávka), pokud chybí nebo je generický."""
    if stops_list and len(stops_list) >= 2:
        def _get_name(s):
            if isinstance(s, dict):
                return str(s.get('name') or s.get('n') or s.get('orig') or '').strip()
            if isinstance(s, list) and len(s) > 0:
                return str(s[0] or '').strip()
            return str(s or '').strip()
        f_stop = _get_name(stops_list[0])
        l_stop = _get_name(stops_list[-1])
        if f_stop and l_stop and f_stop != l_stop:
            auto_jr = f"{f_stop} – {l_stop}"
            cur = str(current_name or '').strip()
            if not cur or cur.startswith('Linka ') or (route_number and cur == str(route_number)):
                return auto_jr
            return cur
    return current_name or (f"Linka {route_number}" if route_number else "")

def _require_admin_web_or_api(min_level: str = 'admin'):
    """Ověří admin práva buď přes web dashboard session, nebo přes Launcher/API token."""
    if session.get('logged_in'):
        if session.get('offline_mode'):
            lvl = str(session.get('dashboard_level') or 'superadmin').lower()
            if DASH_LEVEL_ORDER.get(lvl, 0) >= DASH_LEVEL_ORDER.get(min_level, 2):
                return True, None
        else:
            lvl = _get_dash_level(str(session.get('discord_id') or ''))
            if DASH_LEVEL_ORDER.get(lvl, 0) >= DASH_LEVEL_ORDER.get(min_level, 2):
                return True, None
    auth_u = get_current_authenticated_user()
    if auth_u and _is_user_admin(auth_u, min_level):
        return True, None
    if not session.get('logged_in') and not auth_u:
        return False, _cors_jsonify({"success": False, "error": "Neautorizováno (vyžadováno přihlášení správce)."}), 401
    return False, _cors_jsonify({"success": False, "error": "Přístup pouze pro administrátory."}), 403


_COMMUNITY_ROUTE_COLS_READY = False

def _ensure_community_route_columns(d1):
    """Zajistí existenci dodatečných sloupců (downloads_enabled, trips_json, general_sounds_json) v tabulce community_routes."""
    global _COMMUNITY_ROUTE_COLS_READY
    if _COMMUNITY_ROUTE_COLS_READY or not d1:
        return
    try:
        cols = d1.execute("PRAGMA table_info(community_routes)") or []
        col_names = {str(c.get('name') or '').strip().lower() for c in cols}
        if 'downloads_enabled' not in col_names:
            d1.execute("ALTER TABLE community_routes ADD COLUMN downloads_enabled INTEGER DEFAULT 1")
        if 'trips_json' not in col_names:
            d1.execute("ALTER TABLE community_routes ADD COLUMN trips_json TEXT DEFAULT '[]'")
        if 'general_sounds_json' not in col_names:
            d1.execute("ALTER TABLE community_routes ADD COLUMN general_sounds_json TEXT DEFAULT '{}'")
        if 'is_deleted_by_author' not in col_names:
            d1.execute("ALTER TABLE community_routes ADD COLUMN is_deleted_by_author INTEGER DEFAULT 0")
        _COMMUNITY_ROUTE_COLS_READY = True
    except Exception:
        pass


def _parse_downloads_enabled(val) -> int:
    if val is None or val == '':
        return 1
    return 0 if str(val).strip().lower() in ('0', 'false', 'no', 'off') else 1


def _enrich_community_route_row(r: dict) -> dict:
    item = dict(r)
    stops_raw = item.get('stops_json') or '[]'
    try:
        stops = json.loads(stops_raw) if isinstance(stops_raw, str) else (stops_raw or [])
    except Exception:
        stops = []
    normalized_stops = []
    for s in stops:
        if isinstance(s, list) and len(s) > 0:
            s_name = str(s[0] or '').strip()
            s_zone = str(s[1] or '1').strip() if len(s) > 1 else '1'
            s_req = bool(s[2]) if len(s) > 2 else False
            s = {'name': s_name, 'n': s_name, 'zone': s_zone, 'z': s_zone, 'na_znameni': s_req, 'req': s_req}
        elif isinstance(s, dict):
            s = dict(s)
            s_name = s.get('name') or s.get('n') or s.get('orig') or ''
            s['name'] = s_name
            s['n'] = s_name
            if not s.get('zone') and s.get('z'):
                s['zone'] = s['z']
            if not s.get('na_znameni') and s.get('req'):
                s['na_znameni'] = s['req']
            if not s.get('audio_url'):
                if s.get('snd') and isinstance(s.get('snd'), dict):
                    s['audio_url'] = s['snd'].get('url') or ''
        normalized_stops.append(s)
    item['stops'] = normalized_stops
    try:
        trips_raw = item.get('trips_json') or '[]'
        parsed_trips = json.loads(trips_raw) if isinstance(trips_raw, str) else (trips_raw or [])
        item['trips'] = parsed_trips if isinstance(parsed_trips, list) else []
    except Exception:
        item['trips'] = []
    try:
        gs_raw = item.get('general_sounds_json') or '{}'
        parsed_gs = json.loads(gs_raw) if isinstance(gs_raw, str) else (gs_raw or {})
        item['general_sounds'] = parsed_gs if isinstance(parsed_gs, dict) else {}
    except Exception:
        item['general_sounds'] = {}
    item['route_name'] = compute_auto_route_name(normalized_stops, item.get('route_name'), item.get('route_number'))
    sound_count = sum(
        1 for s in normalized_stops
        if isinstance(s, dict) and bool(s.get('audio_url') or s.get('audio_file') or (s.get('snd') and isinstance(s.get('snd'), dict) and (s.get('snd').get('url') or s.get('snd').get('name'))))
    )
    item['sound_count'] = sound_count
    item['has_sound'] = sound_count > 0
    item['downloads_enabled'] = _parse_downloads_enabled(item.get('downloads_enabled', 1))
    raw_status = str(item.get('status') or 'pending').lower()
    is_author_del = bool(item.get('is_deleted_by_author')) or raw_status == 'deleted_by_user'
    item['is_deleted_by_author'] = 1 if is_author_del else 0
    if is_author_del:
        item['status'] = 'deleted_by_user'
        item['status_bucket'] = 'deleted_by_user'
        item['reject_reason'] = ''
    elif raw_status == 'rejected':
        item['status_bucket'] = 'rejected'
    elif raw_status == 'approved':
        item['status_bucket'] = 'approved'
    else:
        item['status_bucket'] = 'pending'
    return item


_VOICE_LABELS_CS = {
    'synt': 'Syntéza (AI)',
    'own': 'Vlastní hlas',
    'real': 'Nahrávka z reality',
    'none': 'Bez zvuku',
}

def _parse_ver_num(ver_str) -> int:
    m = re.search(r'(\d+)', str(ver_str or '1'))
    return int(m.group(1)) if m else 1


def _find_matching_approved_routes(d1, pending_row: dict, approved_pool: list | None = None) -> list:
    p_num = str(pending_row.get('route_number') or '').strip()
    p_id = str(pending_row.get('id') or '')
    p_aid = str(pending_row.get('author_id') or '').strip().lower()
    p_aname = str(pending_row.get('author_name') or '').strip().lower()
    if not p_num:
        return []
    if approved_pool is None:
        raw_app = d1.execute(
            "SELECT * FROM community_routes WHERE route_number = ? AND status = 'approved' AND COALESCE(is_deleted_by_author, 0) = 0 ORDER BY id DESC",
            [p_num]
        ) or []
        approved_pool = [_enrich_community_route_row(x) for x in raw_app]
    same_num = [
        a for a in approved_pool
        if str(a.get('route_number') or '').strip() == p_num
        and str(a.get('id') or '') != p_id
        and str(a.get('status') or '').lower() == 'approved'
        and not a.get('is_deleted_by_author')
    ]
    same_author = [
        a for a in same_num
        if (p_aid and str(a.get('author_id') or '').strip().lower() == p_aid)
        or (p_aname and str(a.get('author_name') or '').strip().lower() == p_aname)
    ]
    matches = same_author or same_num
    matches.sort(key=lambda x: (_parse_ver_num(x.get('version')), int(x.get('id') or 0)), reverse=True)
    return matches


def _attach_existing_approved_info(d1, enriched_rows: list, approved_pool: list | None = None) -> list:
    if approved_pool is None:
        app_in_list = [r for r in enriched_rows if str(r.get('status') or '').lower() == 'approved' and not r.get('is_deleted_by_author')]
        if app_in_list:
            approved_pool = app_in_list
    for item in enriched_rows:
        if str(item.get('status') or '').lower() != 'pending' or item.get('is_deleted_by_author'):
            continue
        matches = _find_matching_approved_routes(d1, item, approved_pool=approved_pool)
        if not matches:
            continue
        latest = matches[0]
        max_ver = max(_parse_ver_num(m.get('version')) for m in matches)
        ex_voice = str(latest.get('voice_type') or 'synt').strip().lower()
        new_voice = str(item.get('voice_type') or 'synt').strip().lower()
        ex_stops = len(latest.get('stops') or [])
        new_stops = len(item.get('stops') or [])
        ex_snd = int(latest.get('sound_count') or 0)
        new_snd = int(item.get('sound_count') or 0)
        ex_name = str(latest.get('route_name') or '').strip()
        new_name = str(item.get('route_name') or '').strip()

        diffs = []
        if ex_voice != new_voice:
            diffs.append(f"Hlas: {_VOICE_LABELS_CS.get(ex_voice, ex_voice)} → {_VOICE_LABELS_CS.get(new_voice, new_voice)}")
        if ex_name and new_name and ex_name != new_name:
            diffs.append(f"Název: {ex_name} → {new_name}")
        if ex_stops != new_stops:
            diffs.append(f"Zastávky: {ex_stops} → {new_stops}")
        if ex_snd != new_snd:
            diffs.append(f"Hlášení: {ex_snd} → {new_snd}")
        if not diffs:
            diffs.append("Upravené soubory / text / hlášení linky")

        ex_ver_str = str(latest.get('version') or 'V1').upper()
        cur_p_ver = str(item.get('version') or 'V1').upper()
        next_ver = cur_p_ver if _parse_ver_num(cur_p_ver) > max_ver else f"V{max_ver + 1}"

        item['is_version_update'] = True
        item['existing_approved'] = {
            "id": latest.get("id"),
            "version": ex_ver_str,
            "route_name": ex_name,
            "voice_type": ex_voice,
            "voice_label": _VOICE_LABELS_CS.get(ex_voice, ex_voice),
            "system_tag": latest.get("system_tag") or "IDPK",
            "stops_count": ex_stops,
            "sound_count": ex_snd,
            "download_count": int(latest.get("download_count") or 0),
            "next_version": next_ver,
            "diffs": diffs,
        }
    return enriched_rows


def _approve_community_route_with_mode(d1, pending_row: dict, version_mode: str = 'new_version', target_version: str = '', admin_note: str = '', via_label: str = ''):
    """Schválí čekající komunitní linku buď jako novou verzi (zachová V1), nebo nahradí existující verzi."""
    _ensure_community_route_columns(d1)
    real_id = int(pending_row['id'])
    route_num = pending_row.get('route_number', '')
    route_name = pending_row.get('route_name', '')
    author_id = pending_row.get('author_id')
    mode = str(version_mode or 'new_version').strip().lower()
    enriched_p = _enrich_community_route_row(pending_row)
    matches = _find_matching_approved_routes(d1, enriched_p)

    if mode == 'replace_existing' and matches:
        target = matches[0]
        target_id = int(target['id'])
        kept_ver = str(target.get('version') or 'V1').upper()
        d1.execute(
            """UPDATE community_routes SET
                route_name = ?, route_type = ?, description = ?,
                stops_json = ?, trips_json = ?, general_sounds_json = ?, audio_package_url = ?, audio_files_json = ?,
                system_tag = ?, voice_type = ?,
                status = 'approved', is_deleted_by_author = 0, downloads_enabled = 1,
                reject_reason = '', updated_at = datetime('now')
               WHERE id = ?""",
            [
                pending_row.get('route_name') or target.get('route_name'),
                pending_row.get('route_type') or target.get('route_type'),
                pending_row.get('description') if pending_row.get('description') is not None else target.get('description'),
                pending_row.get('stops_json') or target.get('stops_json'),
                pending_row.get('trips_json') or target.get('trips_json') or '[]',
                pending_row.get('general_sounds_json') or target.get('general_sounds_json') or '{}',
                pending_row.get('audio_package_url') or target.get('audio_package_url'),
                pending_row.get('audio_files_json') or target.get('audio_files_json'),
                pending_row.get('system_tag') or target.get('system_tag'),
                pending_row.get('voice_type') or target.get('voice_type'),
                target_id
            ]
        )
        d1.execute("DELETE FROM community_routes WHERE id = ?", [real_id])
        note_part = f"\n\nPoznámka od správce: {admin_note}" if admin_note else ""
        _notify_user_dm_safe(
            author_id,
            "🔄 Tvoje úprava komunitní linky byla schválena!",
            f"Úprava linky **{route_num} ({route_name})** byla schválena a aktualizovala existující verzi **{kept_ver}** v OIS aplikaci.{note_part}",
            0x10b981
        )
        send_log(
            f"🔄 Komunitní linka aktualizována ({kept_ver}){via_label}",
            f"**Linka:** {route_num} ({route_name}) · nahrazena stávající verze `{kept_ver}`\n**Autor:** <@{author_id}>",
            color=0x10b981
        )
        return kept_ver, True

    max_ver = max((_parse_ver_num(m.get('version')) for m in matches), default=0)
    req_ver = str(target_version or pending_row.get('version') or 'V1').strip().upper()
    if matches:
        if _parse_ver_num(req_ver) <= max_ver:
            req_ver = f"V{max_ver + 1}"
    d1.execute(
        "UPDATE community_routes SET status = 'approved', is_deleted_by_author = 0, downloads_enabled = 1, reject_reason = '', version = ?, updated_at = datetime('now') WHERE id = ?",
        [req_ver, real_id]
    )
    note_part = f"\n\nPoznámka od správce: {admin_note}" if admin_note else ""
    extra_ver_txt = f" jako nová verze **{req_ver}** (původní verze zůstala zachována)" if matches else ""
    _notify_user_dm_safe(
        author_id,
        "🎉 Tvoje komunitní linka byla schválena!",
        f"Tvá linka **{route_num} ({route_name})** úspěšně prošla kontrolou a byla vydána{extra_ver_txt}!{note_part}\n\nDěkujeme za obohacení herní komunity OIS IDPK.",
        0x10b981
    )
    send_log(
        f"✅ Komunitní linka schválena ({req_ver}){via_label}",
        f"**Linka:** {route_num} ({route_name}) · **Verze:** `{req_ver}`\n**Autor:** <@{author_id}>",
        color=0x10b981
    )
    return req_ver, False


def _extract_community_object_key(raw_ref: str) -> str:
    s = str(raw_ref or '').strip().replace('\\', '/')
    if not s:
        return ''
    for marker in ('/api/community-audio/', '/static/community_audio/'):
        if marker in s:
            s = s.split(marker, 1)[1]
            break
    if '?' in s:
        s = s.split('?', 1)[0]
    return s.lstrip('/')


def _fetch_community_audio_bytes(d1, key_or_url: str, pkg_zip_bytes: bytes | None = None) -> bytes | None:
    import base64
    raw = str(key_or_url or '').strip()
    obj_key = _extract_community_object_key(raw)
    if obj_key:
        local_dir = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "community_audio"))
        local_path = os.path.realpath(os.path.join(local_dir, obj_key))
        if (local_path == local_dir or local_path.startswith(local_dir + os.sep)) and os.path.isfile(local_path):
            try:
                with open(local_path, 'rb') as f:
                    return f.read()
            except Exception:
                pass
        if d1 and '://' not in obj_key:
            try:
                res = d1.execute("SELECT data_b64 FROM community_audio WHERE key = ? LIMIT 1", [obj_key])
                if res and res[0].get('data_b64'):
                    return base64.b64decode(res[0]['data_b64'])
            except Exception:
                pass
    if pkg_zip_bytes and raw:
        target_base = os.path.basename(_extract_community_object_key(raw) or raw).lower()
        if target_base:
            try:
                with zipfile.ZipFile(io.BytesIO(pkg_zip_bytes), 'r') as zf:
                    for name in zf.namelist():
                        if name.endswith('/'):
                            continue
                        if os.path.basename(name).lower() == target_base:
                            return zf.read(name)
            except Exception:
                pass
    if raw.startswith(('https://', 'http://')) and not any(h in raw.lower() for h in ('127.0.0.1', 'localhost', '0.0.0.0', '169.254.', 'datacorebot.koyeb.app/api/community-audio/')):
        try:
            req = urllib.request.Request(raw, headers={'User-Agent': 'DataCoreBot-AdminExport/1.0'})
            with urllib.request.urlopen(req, timeout=12) as resp:
                return resp.read()
        except Exception:
            pass
    return None


def _slug_audio_stem(text: str, fallback: str = 'zastavka') -> str:
    import unicodedata as _ud
    norm = _ud.normalize('NFKD', str(text or '')).encode('ascii', 'ignore').decode('ascii').lower()
    norm = re.sub(r'[^a-z0-9]+', '_', norm).strip('_')
    return (norm[:40].strip('_')) or fallback


def _build_official_route_export(d1, r: dict):
    """Vytvoří <cislo>_auto.txt v oficiálním formátu (GTSF-DATA) a dict {filename: bytes} pro zvuky/zastavky/."""
    item = _enrich_community_route_row(r)
    raw_num = str(item.get('route_number') or 'custom').strip()
    safe_num = re.sub(r'[^a-zA-Z0-9_-]', '', raw_num) or 'custom'
    author_name = str(item.get('author_name') or 'Komunita').strip()

    pkg_zip_bytes = None
    pkg_url = str(item.get('audio_package_url') or '').strip()
    if pkg_url:
        pkg_zip_bytes = _fetch_community_audio_bytes(d1, pkg_url)

    txt_lines = [
        "GTSF-DATA",
        f"MADE BY: {author_name}",
        f"Linka: {raw_num}",
        "",
        "Zastávky:",
    ]

    audio_map = {}       # ref_key -> (audio_ref_in_txt, full_filename)
    used_filenames = set()
    audio_files = {}     # filename_in_zvuky_zastavky -> bytes

    for idx, s in enumerate(item.get('stops') or []):
        if not isinstance(s, dict):
            continue
        stop_name = str(s.get('name') or s.get('n') or f"Zastávka {idx + 1}").strip()
        display_name = str(s.get('display') or s.get('disp') or '').strip()
        if display_name == stop_name:
            display_name = ''
        zone = str(s.get('zone') or s.get('z') or '').strip()
        time_val = str(s.get('time') or '').strip()
        is_req = bool(s.get('na_znameni') or s.get('req'))
        signs = "ZZ" if is_req else ""

        snd_obj = s.get('snd') if isinstance(s.get('snd'), dict) else {}
        aud_url = str(s.get('audio_url') or snd_obj.get('url') or '').strip()
        aud_file = str(s.get('audio_file') or snd_obj.get('name') or '').strip()
        lookup_ref = aud_url or aud_file

        audio_ref_txt = ''
        if lookup_ref:
            if lookup_ref in audio_map:
                audio_ref_txt = audio_map[lookup_ref][0]
            else:
                raw_bytes = _fetch_community_audio_bytes(d1, lookup_ref, pkg_zip_bytes=pkg_zip_bytes)
                ext = os.path.splitext(aud_file or _extract_community_object_key(aud_url))[1].lower()
                if ext not in ('.wav', '.mp3', '.ogg', '.m4a', '.aac', '.flac'):
                    ext = '.wav'
                stem_base = _slug_audio_stem(os.path.splitext(aud_file)[0] if aud_file else stop_name, f"stop_{idx + 1:02d}")
                # Odstranit případný prefix čísla pořadí (např. "01_") pokud byl vygenerován při uploadu
                stem_clean = re.sub(r'^\d{2}_', '', stem_base) or stem_base
                candidate_stem = stem_clean
                suffix = 2
                while f"{candidate_stem}{ext}".lower() in used_filenames:
                    candidate_stem = f"{stem_clean}_{suffix}"
                    suffix += 1
                full_filename = f"{candidate_stem}{ext}"
                used_filenames.add(full_filename.lower())
                audio_ref_txt = candidate_stem if ext in ('.wav', '.mp3', '.m4a') else full_filename
                audio_map[lookup_ref] = (audio_ref_txt, full_filename)
                if raw_bytes:
                    audio_files[full_filename] = raw_bytes

        if not audio_ref_txt:
            audio_ref_txt = _slug_audio_stem(stop_name, f"stop_{idx + 1:02d}")

        txt_lines.append(
            f"{stop_name} = {audio_ref_txt} | Display: {display_name} | Tarifní zona: {zone} | Čas: {time_val} | Další znaky: {signs}".rstrip()
        )

    auto_txt = "\r\n".join(txt_lines) + "\r\n"
    return safe_num, auto_txt, audio_files


def _purge_community_route_row(d1, route_id: int) -> bool:
    row = d1.execute("SELECT * FROM community_routes WHERE id = ?", [int(route_id)])
    if not row:
        return False
    r = row[0]
    keys_to_delete = []
    audio_files_raw = r.get('audio_files_json') or '[]'
    try:
        files_list = json.loads(audio_files_raw) if isinstance(audio_files_raw, str) else (audio_files_raw or [])
        for fkey in files_list:
            if fkey:
                keys_to_delete.append(str(fkey))
    except Exception:
        pass
    if r.get('audio_package_url'):
        pkg_extracted = _extract_community_object_key(r.get('audio_package_url'))
        if pkg_extracted:
            keys_to_delete.append(pkg_extracted)
        pkg_key = str(r.get('audio_package_url')).split('/')[-1]
        if pkg_key:
            keys_to_delete.append(f"community_routes/{pkg_key}")
    local_dir = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "community_audio"))
    for k in set(keys_to_delete):
        try:
            r2_storage.delete_file_from_storage(k)
        except Exception:
            pass
        try:
            d1.execute("DELETE FROM community_audio WHERE key = ?", [k])
        except Exception:
            pass
        try:
            lp = os.path.realpath(os.path.join(local_dir, str(k).lstrip('/')))
            if (lp == local_dir or lp.startswith(local_dir + os.sep)) and os.path.isfile(lp):
                os.remove(lp)
        except Exception:
            pass
    d1.execute("DELETE FROM community_routes WHERE id = ?", [int(route_id)])
    return True


@app.route('/dashboard/community_routes', methods=['GET'], strict_slashes=False)
@require_dash_level('admin')
def dashboard_community_routes():
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        _ensure_community_route_columns(d1)
        raw_pending = d1.execute("SELECT * FROM community_routes WHERE status = 'pending' AND COALESCE(is_deleted_by_author, 0) = 0 ORDER BY id DESC") or []
        raw_approved = d1.execute("SELECT * FROM community_routes WHERE status = 'approved' AND COALESCE(is_deleted_by_author, 0) = 0 ORDER BY id DESC") or []
        raw_deleted = d1.execute("SELECT * FROM community_routes WHERE COALESCE(is_deleted_by_author, 0) = 1 OR status IN ('rejected', 'deleted_by_user') ORDER BY id DESC") or []

        def _enrich_routes(route_list):
            enriched = [_enrich_community_route_row(r) for r in route_list]
            enriched.sort(key=lambda x: (1 if (not x.get('has_sound') or 'bez zvuku' in (x.get('system_tag') or '').lower()) else 0, -int(x.get('id', 0))))
            return enriched

        pending_routes = _attach_existing_approved_info(d1, _enrich_routes(raw_pending), approved_pool=_enrich_routes(raw_approved))
        approved_routes = _enrich_routes(raw_approved)
        deleted_routes = _enrich_routes(raw_deleted)

        return render_dashboard(
            HTML_COMMUNITY_ROUTES,
            pending_routes=pending_routes,
            approved_routes=approved_routes,
            deleted_routes=deleted_routes
        )
    except Exception as e:
        flash(f"Chyba při načítání komunitních linek: {e}", "error")
        return redirect(url_for('dashboard_main'))

@app.route('/dashboard/community_routes/approve', methods=['POST'])
@require_dash_level('admin')
def dashboard_community_routes_approve():
    route_id = request.form.get('route_id')
    version_mode = request.form.get('version_mode', 'new_version')
    target_version = request.form.get('target_version', '')
    if not route_id:
        flash("Chybí ID linky.", "error")
        return redirect(url_for('dashboard_community_routes'))
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        row = d1.execute("SELECT * FROM community_routes WHERE id = ?", [int(route_id)])
        if not row:
            flash("Linka nenalezena.", "error")
            return redirect(url_for('dashboard_community_routes'))

        r = row[0]
        route_num = r.get('route_number', '')
        final_ver, replaced = _approve_community_route_with_mode(
            d1, r,
            version_mode=version_mode,
            target_version=target_version,
            via_label=f" (Dashboard: {get_current_admin_name()})"
        )
        if replaced:
            flash(f"Linka {route_num} byla schválena — existující verze {final_ver} byla aktualizována.", "success")
        else:
            flash(f"Linka {route_num} ({final_ver}) byla úspěšně schválena a publikována.", "success")
        invalidate_pending_community_cache()
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            flash(f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže zpracovat schválení. Zkuste to prosím později.", "error")
        else:
            flash(f"Chyba při schvalování linky: {e}", "error")
    return redirect(url_for('dashboard_community_routes'))

@app.route('/dashboard/community_routes/reject', methods=['POST'])
@require_dash_level('admin')
def dashboard_community_routes_reject():
    route_id = request.form.get('route_id')
    reject_reason = request.form.get('reject_reason', '').strip() or 'Nespecifikováno administrátorem'
    if not route_id:
        flash("Chybí ID linky.", "error")
        return redirect(url_for('dashboard_community_routes'))
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        row = d1.execute("SELECT * FROM community_routes WHERE id = ?", [int(route_id)])
        if not row:
            flash("Linka nenalezena.", "error")
            return redirect(url_for('dashboard_community_routes'))
        
        r = row[0]
        d1.execute("UPDATE community_routes SET status = 'rejected', reject_reason = ?, updated_at = datetime('now') WHERE id = ?", [reject_reason, int(route_id)])
        
        # Odeslání DM autorovi
        author_id = r.get('author_id')
        route_num = r.get('route_number', '')
        route_name = r.get('route_name', '')
        _notify_user_dm_safe(
            author_id,
            "❌ Tvoje komunitní linka nebyla schválena",
            f"Tvá linka **{route_num} ({route_name})** nebyla schválena administrátorem.\n\n**Důvod zamítnutí:**\n> {reject_reason}\n\nMůžeš hlášení či trasu v editoru opravit a odeslat linku ke schválení znovu.",
            0xef4444
        )
        send_log("⚠️ Komunitní linka zamítnuta", f"**Správce:** {get_current_admin_name()}\n**Linka:** {route_num} ({route_name})\n**Autor:** <@{author_id}>\n**Důvod:** {reject_reason}", color=0xef4444)
        invalidate_pending_community_cache()
        flash(f"Linka {route_num} byla zamítnuta a autor byl informován přes Discord DM.", "info")
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            flash(f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže zpracovat zamítnutí. Zkuste to prosím později.", "error")
        else:
            flash(f"Chyba při zamítání linky: {e}", "error")
    return redirect(url_for('dashboard_community_routes'))

@app.route('/dashboard/community_routes/purge', methods=['POST'])
@require_dash_level('admin')
def dashboard_community_routes_purge():
    route_id = request.form.get('route_id')
    if not route_id:
        flash("Chybí ID linky.", "error")
        return redirect(url_for('dashboard_community_routes'))
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        if _purge_community_route_row(d1, int(route_id)):
            flash("Linka a veškeré audio nahrávky byly trvale smazány.", "success")
            send_log("🗑️ Komunitní linka trvale smazána", f"**Správce:** {get_current_admin_name()}\nLinka ID: {route_id}", color=0x64748b)
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            flash(f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže zpracovat mazání. Zkuste to prosím později.", "error")
        else:
            flash(f"Chyba při mazání linky: {e}", "error")
    return redirect(url_for('dashboard_community_routes'))


@app.route('/dashboard/community_routes/toggle-download', methods=['POST'])
@require_dash_level('admin')
def dashboard_community_routes_toggle_download():
    route_id = request.form.get('route_id')
    if not route_id or not str(route_id).strip().isdigit():
        flash("Chybí platné ID linky.", "error")
        return redirect(url_for('dashboard_community_routes'))
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        _ensure_community_route_columns(d1)
        row = d1.execute("SELECT id, route_number, route_name, COALESCE(downloads_enabled, 1) as downloads_enabled FROM community_routes WHERE id = ?", [int(route_id)]) or []
        if not row:
            flash("Linka nenalezena.", "error")
            return redirect(url_for('dashboard_community_routes'))
        r = row[0]
        target_raw = request.form.get('downloads_enabled')
        if target_raw is not None and str(target_raw).strip() != '':
            new_val = _parse_downloads_enabled(target_raw)
        else:
            new_val = 0 if _parse_downloads_enabled(r.get('downloads_enabled', 1)) == 1 else 1
        d1.execute("UPDATE community_routes SET downloads_enabled = ?, updated_at = datetime('now') WHERE id = ?", [new_val, int(route_id)])
        state_txt = "zapnuto" if new_val == 1 else "vypnuto"
        send_log(
            f"{'▶️' if new_val == 1 else '⏸️'} Stahování komunitní linky {state_txt}",
            f"**Správce:** {get_current_admin_name()}\n**Linka:** {r.get('route_number', '')} ({r.get('route_name', '')})",
            color=0x10b981 if new_val == 1 else 0xf59e0b
        )
        flash(f"Stahování linky {r.get('route_number', '')} bylo {state_txt}.", "success" if new_val == 1 else "warning")
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            flash(f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže změnit nastavení stahování. Zkuste to prosím později.", "error")
        else:
            flash(f"Chyba při změně stahování linky: {e}", "error")
    return redirect(url_for('dashboard_community_routes'))


@app.route('/api/admin/community-routes/all', methods=['GET', 'OPTIONS'], strict_slashes=False)
def api_admin_community_routes_all():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    auth_res = _require_admin_web_or_api('admin')
    if not auth_res[0]:
        return auth_res[1], auth_res[2]
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        _ensure_community_route_columns(d1)
        raw_all = d1.execute(
            "SELECT id, route_number, route_name, route_type, description, author_id, author_name, stops_json, COALESCE(trips_json, '[]') as trips_json, COALESCE(general_sounds_json, '{}') as general_sounds_json, audio_package_url, system_tag, status, reject_reason, is_deleted_by_author, created_at, updated_at, COALESCE(version, 'V1') as version, COALESCE(voice_type, 'synt') as voice_type, COALESCE(download_count, 0) as download_count, COALESCE(downloads_enabled, 1) as downloads_enabled FROM community_routes ORDER BY id DESC"
        ) or []
        routes = [_enrich_community_route_row(r) for r in raw_all]
        _attach_existing_approved_info(d1, routes)
        return _cors_jsonify({"success": True, "routes": routes})
    except Exception as e:
        return _cors_jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/admin/community-routes/toggle-download', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_admin_community_route_toggle_download():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    auth_res = _require_admin_web_or_api('admin')
    if not auth_res[0]:
        return auth_res[1], auth_res[2]
    data = request.get_json(silent=True) or request.form or {}
    raw_id = str(data.get('route_id') or data.get('id') or '').replace('comm_', '').replace('user_', '').strip()
    if not raw_id.isdigit():
        return _cors_jsonify({"success": False, "error": "Chybí platné ID linky."}), 400
    rid = int(raw_id)
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        _ensure_community_route_columns(d1)
        rows = d1.execute("SELECT id, route_number, route_name, COALESCE(downloads_enabled, 1) as downloads_enabled FROM community_routes WHERE id = ?", [rid]) or []
        if not rows:
            return _cors_jsonify({"success": False, "error": "Linka nenalezena."}), 404
        r = rows[0]
        if 'downloads_enabled' in data and data.get('downloads_enabled') is not None:
            new_val = _parse_downloads_enabled(data.get('downloads_enabled'))
        else:
            new_val = 0 if _parse_downloads_enabled(r.get('downloads_enabled', 1)) == 1 else 1
        d1.execute("UPDATE community_routes SET downloads_enabled = ?, updated_at = datetime('now') WHERE id = ?", [new_val, rid])
        state_txt = "zapnuto" if new_val == 1 else "vypnuto"
        auth_u = get_current_authenticated_user()
        adm_label = (auth_u.get('nick') if auth_u else None) or get_current_admin_name()
        send_log(
            f"{'▶️' if new_val == 1 else '⏸️'} Stahování komunitní linky {state_txt} (Launcher)",
            f"**Správce:** {adm_label}\n**Linka:** {r.get('route_number', '')} ({r.get('route_name', '')})",
            color=0x10b981 if new_val == 1 else 0xf59e0b
        )
        return _cors_jsonify({"success": True, "route_id": rid, "downloads_enabled": new_val})
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            return _cors_jsonify({
                "success": False,
                "error": f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže zpracovat požadavek. Zkuste to prosím později."
            }), 503
        return _cors_jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/admin/community-routes/<int:route_id>/export-official', methods=['GET', 'OPTIONS'], strict_slashes=False)
def api_admin_community_route_export_official(route_id):
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    auth_res = _require_admin_web_or_api('admin')
    if not auth_res[0]:
        return auth_res[1], auth_res[2]
    fmt = str(request.args.get('format') or 'zip').strip().lower()
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        rows = d1.execute("SELECT * FROM community_routes WHERE id = ?", [int(route_id)]) or []
        if not rows:
            return _cors_jsonify({"success": False, "error": "Linka nenalezena."}), 404
        safe_num, auto_txt, audio_files = _build_official_route_export(d1, rows[0])
        if fmt == 'txt':
            resp = Response(auto_txt.encode('utf-8'), mimetype='text/plain; charset=utf-8')
            resp.headers['Content-Disposition'] = f'attachment; filename="{safe_num}_auto.txt"'
            return resp
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, mode='w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"linky/{safe_num}_auto.txt", auto_txt.encode('utf-8'))
            for fname, fbytes in audio_files.items():
                zf.writestr(f"zvuky/zastavky/{fname}", fbytes)
        resp = Response(zbuf.getvalue(), mimetype='application/zip')
        resp.headers['Content-Disposition'] = f'attachment; filename="linka_{safe_num}_oficialni_export.zip"'
        return resp
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            return _cors_jsonify({
                "success": False,
                "error": f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže zpracovat požadavek. Zkuste to prosím později."
            }), 503
        return _cors_jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/admin/community-routes/purge', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_admin_community_route_purge():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    auth_res = _require_admin_web_or_api('admin')
    if not auth_res[0]:
        return auth_res[1], auth_res[2]
    data = request.get_json(silent=True) or request.form or {}
    raw_id = str(data.get('route_id') or data.get('id') or '').replace('comm_', '').replace('user_', '').strip()
    if not raw_id.isdigit():
        return _cors_jsonify({"success": False, "error": "Chybí platné ID linky."}), 400
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        if not _purge_community_route_row(d1, int(raw_id)):
            return _cors_jsonify({"success": False, "error": "Linka nenalezena."}), 404
        return _cors_jsonify({"success": True, "message": "Linka a všechny audio soubory byly trvale smazány."})
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            return _cors_jsonify({
                "success": False,
                "error": f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže smazat linku. Zkuste to prosím později."
            }), 503
        return _cors_jsonify({"success": False, "error": str(e)}), 500

# ── API ENDPOINTY PRO HRÁČE (OIS & LAUNCHER) ───────────────────────────────────

@app.route('/api/d1/reset-circuit-breaker', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_d1_reset_circuit_breaker():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    u = get_current_authenticated_user()
    if not u:
        return _cors_jsonify({"success": False, "error": "Neautorizováno"}), 401
    if not _is_user_admin(u, 'admin'):
        return _cors_jsonify({"success": False, "error": "Vyžadována role administrátora"}), 403
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        d1.budget.unblock()
        return _cors_jsonify({"success": True, "message": "Circuit breaker resetováno, D1 odblokováno pro čtení i zápis."})
    except Exception as e:
        return _cors_jsonify({"success": False, "error": str(e)}), 500

@app.route('/api/community-routes', methods=['GET', 'OPTIONS'], strict_slashes=False)
def api_community_routes_list():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        _ensure_community_route_columns(d1)
        tag = request.args.get('tag', '').strip()
        search = request.args.get('search', '').strip()

        sql = "SELECT id, route_number, route_name, route_type, description, author_id, author_name, stops_json, COALESCE(trips_json, '[]') as trips_json, COALESCE(general_sounds_json, '{}') as general_sounds_json, audio_package_url, created_at, system_tag, status, is_deleted_by_author, COALESCE(version, 'V1') as version, COALESCE(voice_type, 'synt') as voice_type, COALESCE(download_count, 0) as download_count, COALESCE(downloads_enabled, 1) as downloads_enabled FROM community_routes WHERE (status = 'approved' OR COALESCE(is_deleted_by_author, 0) = 1)"
        params = []

        if tag and tag.upper() not in ('ALL', 'VŠECHNY', 'VSECHNY', ''):
            sql += " AND UPPER(COALESCE(system_tag, 'IDPK')) = UPPER(?)"
            params.append(tag)

        if search:
            sql += " AND (route_number LIKE ? OR route_name LIKE ? OR author_name LIKE ? OR description LIKE ?)"
            s_param = f"%{search}%"
            params.extend([s_param, s_param, s_param, s_param])

        sql += " ORDER BY CASE WHEN system_tag LIKE '%bez zvuku%' OR description LIKE '%bez zvuku%' THEN 1 ELSE 0 END ASC, id DESC"

        routes = d1.execute(sql, params) if params else d1.execute(sql)
        if routes is None:
            routes = []
        if not routes:
            try:
                sql_fb = "SELECT id, route_number, route_name, route_type, description, author_id, author_name, stops_json, audio_package_url, created_at, system_tag, status, is_deleted_by_author, COALESCE(version, 'V1') as version, COALESCE(download_count, 0) as download_count, COALESCE(downloads_enabled, 1) as downloads_enabled FROM community_routes WHERE (status = 'approved' OR COALESCE(is_deleted_by_author, 0) = 1) ORDER BY id DESC"
                routes = d1.execute(sql_fb) or []
            except Exception:
                pass
        for r in routes:
            try:
                r['stops'] = json.loads(r.get('stops_json', '[]'))
            except:
                r['stops'] = []
            try:
                parsed_t = json.loads(r.get('trips_json') or '[]')
                r['trips'] = parsed_t if isinstance(parsed_t, list) else []
            except:
                r['trips'] = []
            try:
                parsed_gs = json.loads(r.get('general_sounds_json') or '{}')
                r['general_sounds'] = parsed_gs if isinstance(parsed_gs, dict) else {}
            except:
                r['general_sounds'] = {}
            r['downloads_enabled'] = _parse_downloads_enabled(r.get('downloads_enabled', 1))
            if not r.get('system_tag'):
                r['system_tag'] = 'IDPK'
            if not r.get('version'):
                r['version'] = 'V1'
            r['route_name'] = compute_auto_route_name(r['stops'], r.get('route_name'), r.get('route_number'))
            tags_list = [t.strip() for t in r['system_tag'].split(',') if t.strip()]
            stops = r.get('stops', [])
            snd_cnt = sum(1 for s in stops if isinstance(s, dict) and bool(s.get('audio_url') or s.get('snd') or s.get('audio_file')))
            if stops and ((len(stops) - snd_cnt) / len(stops)) >= 0.8:
                if not any(t.lower() == 'bez zvuku' for t in tags_list):
                    tags_list.append('bez zvuku')
                r['voice_type'] = 'none'
            r['tags'] = tags_list
        return _cors_jsonify({"success": True, "routes": routes})
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            return _cors_jsonify({
                "success": False,
                "error": f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže načíst linky. Zkuste to prosím později."
            }), 503
        return _cors_jsonify({"success": False, "error": str(e)}), 500

@app.route('/api/community-routes/my', methods=['GET', 'OPTIONS'], strict_slashes=False)
def api_community_routes_my():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    d_id = request.args.get('discord_id', '').strip()
    a_id = request.args.get('author_id', '').strip()
    a_name = request.args.get('author_name', '').strip()

    conds = []
    params = []
    if d_id:
        conds.append("author_id = ?")
        params.append(d_id)
        conds.append("author_name = ?")
        params.append(d_id)
    if a_id and a_id != d_id:
        conds.append("author_id = ?")
        params.append(a_id)
        conds.append("author_name = ?")
        params.append(a_id)
    if a_name and a_name != d_id and a_name != a_id:
        conds.append("author_id = ?")
        params.append(a_name)
        conds.append("author_name = ?")
        params.append(a_name)

    if not conds:
        return _cors_jsonify({"success": False, "error": "Chybí discord_id nebo author_name"}), 400
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        _ensure_community_route_columns(d1)
        where_clause = " OR ".join(conds)
        routes = d1.execute(
            f"SELECT id, route_number, route_name, route_type, description, author_id, author_name, stops_json, COALESCE(trips_json, '[]') as trips_json, COALESCE(general_sounds_json, '{{}}') as general_sounds_json, audio_package_url, status, reject_reason, is_deleted_by_author, created_at, updated_at, system_tag, COALESCE(version, 'V1') as version, COALESCE(voice_type, 'synt') as voice_type, COALESCE(download_count, 0) as download_count, COALESCE(downloads_enabled, 1) as downloads_enabled FROM community_routes WHERE ({where_clause}) ORDER BY id DESC",
            params
        ) or []
        for r in routes:
            if not r.get('system_tag'):
                r['system_tag'] = 'IDPK'
            if not r.get('version'):
                r['version'] = 'V1'
            try:
                parsed_t = json.loads(r.get('trips_json') or '[]')
                r['trips'] = parsed_t if isinstance(parsed_t, list) else []
            except Exception:
                r['trips'] = []
            try:
                parsed_gs = json.loads(r.get('general_sounds_json') or '{}')
                r['general_sounds'] = parsed_gs if isinstance(parsed_gs, dict) else {}
            except Exception:
                r['general_sounds'] = {}
            r['downloads_enabled'] = _parse_downloads_enabled(r.get('downloads_enabled', 1))
            if r.get('is_deleted_by_author') or str(r.get('status') or '').lower() == 'deleted_by_user':
                r['reject_reason'] = ''
        return _cors_jsonify({"success": True, "routes": routes})
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            return _cors_jsonify({
                "success": False,
                "error": f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže načíst vaše linky. Zkuste to prosím později."
            }), 503
        return _cors_jsonify({"success": False, "error": str(e)}), 500

@app.route('/api/community-routes/download', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_community_routes_download():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    data = request.get_json(silent=True) or request.form or {}
    raw_id = data.get('route_id') or data.get('id')
    user_id = str(data.get('user_id') or data.get('discord_id') or '').strip()
    user_name = str(data.get('user_name') or data.get('nick') or '').strip()

    if not raw_id:
        return _cors_jsonify({"success": False, "error": "Chybí route_id"}), 400

    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        _ensure_community_route_columns(d1)
        clean_id_str = str(raw_id).replace('comm_', '').replace('user_', '')
        if not clean_id_str.isdigit():
            return _cors_jsonify({"success": False, "error": "Neplatné route_id"}), 400
        route_id = int(clean_id_str)

        rows = d1.execute("SELECT id, author_id, author_name, route_number, status, is_deleted_by_author, COALESCE(download_count, 0) as download_count, COALESCE(downloads_enabled, 1) as downloads_enabled FROM community_routes WHERE id = ?", [route_id])
        if not rows:
            return _cors_jsonify({"success": False, "error": "Linka nenalezena"}), 404

        r = rows[0]
        if _parse_downloads_enabled(r.get('downloads_enabled', 1)) == 0 or r.get('is_deleted_by_author') or str(r.get('status') or '').lower() != 'approved':
            return _cors_jsonify({"success": False, "error": "Stahování této komunitní linky je momentálně vypnuto."}), 403
        cur_count = int(r.get('download_count') or 0)
        a_id = str(r.get('author_id') or '').strip().lower()
        a_name = str(r.get('author_name') or '').strip().lower()
        u_id = user_id.lower()
        u_name = user_name.lower()

        # Pravidlo uživatele: "na sám sebe to nepočítej jo" - pokud stahuje autor své vlastní linky, nezvyšovat počítadlo!
        is_self = False
        if u_id and (u_id == a_id or u_id == a_name or (u_id.startswith('email-') and u_id[6:] == a_id)):
            is_self = True
        if u_name and (u_name == a_id or u_name == a_name):
            is_self = True

        if is_self:
            return _cors_jsonify({"success": True, "counted": False, "reason": "author", "download_count": cur_count})

        # Zkontrolovat, zda uživatel již tuto linku nestáhl dříve (unikátní stažení na uživatele)
        has_already_dl = False
        dl_identifier = u_id or u_name
        if dl_identifier:
            try:
                dl_check = d1.execute("SELECT id FROM community_route_downloads WHERE route_id = ? AND user_id = ?", [route_id, dl_identifier])
                if dl_check:
                    has_already_dl = True
            except Exception:
                pass

        if has_already_dl:
            return _cors_jsonify({"success": True, "counted": False, "reason": "already_downloaded", "download_count": cur_count})

        # Zaznamenat unikátní stažení a inkrementovat počítadlo
        try:
            if dl_identifier:
                d1.execute("INSERT INTO community_route_downloads (route_id, user_id, created_at) VALUES (?, ?, datetime('now'))", [route_id, dl_identifier])
        except Exception:
            pass

        new_count = cur_count + 1
        d1.execute("UPDATE community_routes SET download_count = ? WHERE id = ?", [new_count, route_id])
        return _cors_jsonify({"success": True, "counted": True, "download_count": new_count})
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            return _cors_jsonify({
                "success": False,
                "error": f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže zpracovat stažení. Zkuste to prosím později."
            }), 503
        return _cors_jsonify({"success": False, "error": str(e)}), 500

@app.route('/api/community-routes/delete', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_community_routes_delete():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    db = get_db()
    auth_u = get_current_authenticated_user(db)
    if not auth_u:
        return _cors_jsonify({"success": False, "error": "Neautorizováno (chybí nebo vypršel web_session_token). Zkuste se znovu přihlásit."}), 401
    is_admin = _is_user_admin(auth_u, 'admin')

    data = request.get_json(silent=True) or request.form
    raw_id = data.get('route_id')
    route_number = data.get('route_number')
    version = data.get('version')
    if not raw_id and not route_number:
        return _cors_jsonify({"success": False, "error": "Chybí identifikace linky."}), 400

    # Derive trusted author identifiers from authenticated user record (never trust request body spoofing)
    auth_idents = set()
    for val in (
        auth_u.get('discord_id'),
        auth_u.get('id'),
        f"email-{auth_u.get('id')}" if auth_u.get('id') is not None else None,
        auth_u.get('app_id'),
        f"#{auth_u.get('app_id')}" if auth_u.get('app_id') is not None else None,
        auth_u.get('nick'),
    ):
        s_val = str(val or '').strip()
        if s_val and s_val not in ('None', 'čeká na odpověd'):
            auth_idents.add(s_val.lower())
    author_label = auth_u.get('nick') or auth_u.get('discord_id') or f"#{auth_u.get('app_id') or auth_u.get('id')}"

    is_permanent_request = bool(data.get('permanent'))
    if is_permanent_request and not is_admin:
        return _cors_jsonify({"success": False, "error": "Trvalé smazání vyžaduje práva administrátora."}), 403

    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        route_id = None
        if raw_id is not None:
            clean_id_str = str(raw_id).replace('comm_', '').replace('user_', '')
            if clean_id_str.isdigit():
                route_id = int(clean_id_str)

        deleted_count = 0
        if route_id:
            row = d1.execute("SELECT id, status, is_deleted_by_author, author_id, author_name FROM community_routes WHERE id = ?", [route_id])
            if row:
                r0 = row[0]
                row_owners = {str(r0.get('author_id') or '').strip().lower(), str(r0.get('author_name') or '').strip().lower()}
                if not is_admin and not (row_owners & auth_idents):
                    return _cors_jsonify({"success": False, "error": "Nemáte oprávnění smazat cizí komunitní linku."}), 403
                if is_permanent_request:
                    d1.execute("DELETE FROM community_routes WHERE id = ?", [route_id])
                else:
                    d1.execute("UPDATE community_routes SET is_deleted_by_author = 1, status = 'deleted_by_user', reject_reason = '', updated_at = datetime('now') WHERE id = ?", [route_id])
                deleted_count += 1

        if route_number and not route_id:
            # Scope strictly to authenticated author (or all versions of route if admin explicitly requests)
            rows = d1.execute("SELECT id, version, author_id, author_name FROM community_routes WHERE route_number = ?", [str(route_number)]) or []
            matched_rows = []
            for r in rows:
                row_owners = {str(r.get('author_id') or '').strip().lower(), str(r.get('author_name') or '').strip().lower()}
                if is_admin or (row_owners & auth_idents):
                    row_ver = str(r.get('version') or 'V1').strip().upper()
                    if version and row_ver != str(version).strip().upper():
                        continue
                    matched_rows.append(r)
            for r in matched_rows:
                if 'id' in r:
                    if is_permanent_request:
                        d1.execute("DELETE FROM community_routes WHERE id = ?", [r['id']])
                    else:
                        d1.execute("UPDATE community_routes SET is_deleted_by_author = 1, status = 'deleted_by_user', reject_reason = '', updated_at = datetime('now') WHERE id = ?", [r['id']])
                    deleted_count += 1

        invalidate_pending_community_cache()
        if is_permanent_request:
            send_log("🗑️ Linka trvale odstraněna", f"Správce `{author_label}` trvale odstranil linku {route_number or route_id} ({deleted_count} záznamů) z databáze.", color=0xef4444)
            return _cors_jsonify({"success": True, "message": "Linka byla trvale odstraněna z databáze.", "deleted_count": deleted_count})
        else:
            send_log("🗑️ Linka smazána z komunity", f"Uživatel `{author_label}` smazal linku {route_number or route_id} ({deleted_count} záznamů) z veřejné nabídky.", color=0xf59e0b)
            return _cors_jsonify({"success": True, "message": "Linka byla smazána z veřejné nabídky.", "deleted_count": deleted_count})
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            return _cors_jsonify({
                "success": False,
                "error": f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže zpracovat smazání. Zkuste to prosím později."
            }), 503
        return _cors_jsonify({"success": False, "error": str(e)}), 500

@app.route('/api/community-routes/pending', methods=['GET', 'OPTIONS'], strict_slashes=False)
def api_community_routes_pending():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    auth_u = get_current_authenticated_user()
    if not auth_u:
        return _cors_jsonify({"success": False, "error": "Neautorizováno (vyžadováno přihlášení)."}), 401
    if not _is_user_admin(auth_u, 'admin'):
        return _cors_jsonify({"success": False, "error": "Přístup pouze pro administrátory."}), 403
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        _ensure_community_route_columns(d1)
        raw_pending = d1.execute("SELECT id, route_number, route_name, route_type, description, author_id, author_name, stops_json, COALESCE(trips_json, '[]') as trips_json, COALESCE(general_sounds_json, '{}') as general_sounds_json, audio_package_url, system_tag, created_at, COALESCE(version, 'V1') as version, COALESCE(voice_type, 'synt') as voice_type FROM community_routes WHERE status = 'pending' AND COALESCE(is_deleted_by_author, 0) = 0 ORDER BY CASE WHEN system_tag LIKE '%bez zvuku%' THEN 1 ELSE 0 END ASC, id DESC") or []
        enriched = [_enrich_community_route_row(r) for r in raw_pending]
        _attach_existing_approved_info(d1, enriched)
        return _cors_jsonify({"success": True, "queue": enriched})
    except Exception as e:
        return _cors_jsonify({"success": False, "error": str(e)}), 500

@app.route('/api/community-routes/decision', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_community_routes_decision():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    auth_u = get_current_authenticated_user()
    if not auth_u:
        return _cors_jsonify({"success": False, "error": "Neautorizováno (vyžadováno přihlášení)."}), 401
    if not _is_user_admin(auth_u, 'admin'):
        return _cors_jsonify({"success": False, "error": "Přístup pouze pro administrátory."}), 403
    data = request.json or request.form or {}
    route_id = data.get('route_id') or data.get('id')
    ok = bool(data.get('ok'))
    discord_announcement = bool(data.get('discord'))
    message = (data.get('message') or data.get('reject_reason') or '').strip()
    if not route_id:
        return _cors_jsonify({"success": False, "error": "Chybí ID linky"}), 400
    try:
        import re
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        int_id = None
        clean_route_id = str(route_id).replace('comm_', '').replace('user_', '').strip()
        if clean_route_id.isdigit():
            int_id = int(clean_route_id)

        row = None
        if int_id is not None:
            row = d1.execute("SELECT * FROM community_routes WHERE id = ?", [int_id])

        if not row:
            route_num_candidate = data.get('num') or data.get('route_number')
            if route_num_candidate:
                row = d1.execute("SELECT * FROM community_routes WHERE route_number = ? AND status = 'pending' AND COALESCE(is_deleted_by_author, 0) = 0 ORDER BY id DESC LIMIT 1", [str(route_num_candidate)])

        if not row:
            return _cors_jsonify({"success": False, "error": "Linka nenalezena"}), 404

        r = row[0]
        real_id = r.get('id')
        author_id = r.get('author_id')
        route_num = r.get('route_number', '')
        route_name = r.get('route_name', '')
        if ok:
            version_mode = data.get('version_mode') or 'new_version'
            target_version = data.get('target_version') or ''
            final_ver, replaced = _approve_community_route_with_mode(
                d1, r,
                version_mode=version_mode,
                target_version=target_version,
                admin_note=message,
                via_label=" (Launcher)"
            )
            invalidate_pending_community_cache()
            discord_channel_id = os.getenv('DISCORD_NOTIFY_CHANNEL_ID')
            b_loop = get_bot_loop()
            if discord_announcement and discord_channel_id and b_loop and b_loop.is_running() and bot.is_ready():
                try:
                    ch = bot.get_channel(int(discord_channel_id))
                    if ch:
                        verb = f"aktualizována ({final_ver})" if replaced else f"vydána ({final_ver})"
                        asyncio.run_coroutine_threadsafe(
                            ch.send(f"🎉 **Komunitní linka v OIS IDPK {verb}!**\nLinka **{route_num} ({route_name})** od uživatele <@{author_id}> je nyní ke stažení v Launcheru!"),
                            b_loop
                        )
                except Exception as e:
                    print(f"[COMMUNITY_ANNOUNCE] {e}")
            return _cors_jsonify({"success": True, "version": final_ver, "replaced_existing": replaced, "message": "Rozhodnutí bylo úspěšně uloženo."})
        else:
            d1.execute("UPDATE community_routes SET status = 'rejected', reject_reason = ?, updated_at = datetime('now') WHERE id = ?", [message or 'Nespecifikováno', real_id])
            invalidate_pending_community_cache()
            _notify_user_dm_safe(
                author_id,
                "⚠️ Informace ke schválení komunitní linky",
                f"Tvá linka **{route_num} ({route_name})** nebyla schválena k publikaci.\n**Důvod:** {message or 'Hlášení nesplňují pravidla nebo kvalitu.'}",
                0xef4444
            )
            send_log("❌ Komunitní linka zamítnuta (Launcher)", f"**Linka:** {route_num} ({route_name})\n**Autor:** <@{author_id}>\n**Důvod:** {message}", color=0xef4444)
        return _cors_jsonify({"success": True, "message": "Rozhodnutí bylo úspěšně uloženo."})
    except Exception as e:
        from cloudflare_d1 import D1BudgetExceeded
        if isinstance(e, D1BudgetExceeded):
            return _cors_jsonify({
                "success": False,
                "error": f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže zpracovat rozhodnutí. Zkuste to prosím později."
            }), 503
        return _cors_jsonify({"success": False, "error": str(e)}), 500

@app.route('/api/community-routes/submit', methods=['POST', 'OPTIONS'], strict_slashes=False)
def api_community_routes_submit():
    if request.method == 'OPTIONS':
        return _cors_jsonify({})
    db = get_db()
    auth_u = get_current_authenticated_user(db)
    if not auth_u:
        return _cors_jsonify({"success": False, "error": "Neautorizováno (chybí nebo vypršel web_session_token). Zkuste se prosím odhlásit a znovu přihlásit."}), 401
    
    # Kontrola právního potvrzení (Legal requirement)
    legal_confirmed = request.form.get('legal_confirmed')
    if str(legal_confirmed).lower() not in ('true', '1', 'yes'):
        return _cors_jsonify({
            "success": False,
            "error": "Musíte potvrdit, že jste autorem nahrávek nebo k nim máte práva, a že neobsahují vulgarismy ani neporušují autorská práva."
        }), 400

    route_number = request.form.get('route_number', '').strip()
    route_name = request.form.get('route_name', '').strip()
    route_type = request.form.get('route_type', 'gtfs').strip()
    system_tag = request.form.get('system_tag', 'IDPK').strip() or 'IDPK'
    description = request.form.get('description', '').strip()
    canonical_aid = str(auth_u.get('discord_id') or '').strip()
    if not canonical_aid or canonical_aid in ('None', 'čeká na odpověd'):
        if auth_u.get('id') is not None:
            canonical_aid = f"email-{auth_u.get('id')}"
        elif auth_u.get('app_id') is not None:
            canonical_aid = f"#{auth_u.get('app_id')}"
    author_id = canonical_aid or request.form.get('author_id', '').strip()
    auth_nick = str(auth_u.get('nick') or '').strip()
    author_name = (auth_nick if auth_nick not in ('', 'None', 'čeká na odpověd') else '') or request.form.get('author_name', '').strip() or 'Hráč'
    stops_json_str = request.form.get('stops_json', '[]').strip()
    trips_json_str = request.form.get('trips_json', '[]').strip()
    gs_json_str = request.form.get('general_sounds_json', '{}').strip()

    try:
        stops_list = json.loads(stops_json_str)
    except Exception as e:
        return _cors_jsonify({"success": False, "error": f"Neplatný formát zastávek (JSON): {e}"}), 400
    try:
        trips_list = json.loads(trips_json_str) if trips_json_str else []
        if not isinstance(trips_list, list):
            trips_list = []
    except Exception:
        trips_list = []
    try:
        general_sounds_obj = json.loads(gs_json_str) if gs_json_str else {}
        if not isinstance(general_sounds_obj, dict):
            general_sounds_obj = {}
    except Exception:
        general_sounds_obj = {}

    if not stops_list or len(stops_list) < 2:
        return _cors_jsonify({"success": False, "error": "Linka musí obsahovat alespoň 2 zastávky."}), 400

    route_name = compute_auto_route_name(stops_list, route_name, route_number)
    if not route_number or not route_name or not author_id:
        return _cors_jsonify({"success": False, "error": "Chybí povinné údaje linky (číslo, název nebo autor)."}), 400

    try:
        timestamp_slug = int(time.time())
        upload_prefix = f"community_routes/{route_number}_{timestamp_slug}"
        uploaded_keys = []
        
        # In-memory ZIP buffer pro balíček linky
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, mode='w', compression=zipfile.ZIP_DEFLATED) as zf:
            # 1. Uložit zvukové soubory
            for idx, stop in enumerate(stops_list):
                stop_name_raw = stop.get('name') or stop.get('n') or f"zastavka_{idx + 1}"
                file_field = f"audio_{idx}"
                file_obj = request.files.get(file_field)
                if file_obj and file_obj.filename:
                    ext = os.path.splitext(file_obj.filename)[1].lower()
                    if ext in ('.mp3', '.wav', '.ogg', '.aac'):
                        content = file_obj.read()
                        safe_filename = f"{idx + 1:02d}_{stop_name_raw.replace(' ', '_').replace('/', '_')}{ext}"
                        object_key = f"{upload_prefix}/{safe_filename}"
                        mime_type = "audio/mpeg" if ext == '.mp3' else "audio/wav"
                        audio_url = r2_storage.upload_file_to_r2(content, object_key, content_type=mime_type)
                        stop['name'] = stop_name_raw
                        stop['n'] = stop_name_raw
                        stop['audio_url'] = audio_url
                        stop['audio_file'] = safe_filename
                        uploaded_keys.append(object_key)

                        # Trvalé uložení do Cloudflare D1 tabulky community_audio (přežije Koyeb restarty)
                        try:
                            import base64
                            from cloudflare_d1 import get_d1_client
                            d1 = get_d1_client()
                            b64_content = base64.b64encode(content).decode('ascii')
                            d1.execute(
                                "INSERT OR REPLACE INTO community_audio (key, content_type, data_b64, created_at) VALUES (?, ?, ?, datetime('now'))",
                                [object_key, mime_type, b64_content]
                            )
                        except Exception as e_d1_audio:
                            print(f"[COMMUNITY_AUDIO_SAVE] {e_d1_audio}")
                        
                        # Přidat do ZIP balíčku do složky zvuky/
                        zf.writestr(f"zvuky/{safe_filename}", content)

            # 1b. Uložit speciální obecná hlášení (next / req / terminus)
            for g_key in ('next', 'req', 'terminus'):
                g_file = request.files.get(f"gen_audio_{g_key}")
                if g_file and g_file.filename:
                    g_ext = os.path.splitext(g_file.filename)[1].lower()
                    if g_ext in ('.mp3', '.wav', '.ogg', '.aac'):
                        g_content = g_file.read()
                        g_safe = f"gen_{g_key}_{os.path.basename(g_file.filename).replace(' ', '_').replace('/', '_')}"
                        g_obj_key = f"{upload_prefix}/{g_safe}"
                        g_mime = "audio/mpeg" if g_ext == '.mp3' else "audio/wav"
                        g_url = r2_storage.upload_file_to_r2(g_content, g_obj_key, content_type=g_mime)
                        uploaded_keys.append(g_obj_key)
                        try:
                            import base64
                            from cloudflare_d1 import get_d1_client
                            d1 = get_d1_client()
                            d1.execute(
                                "INSERT OR REPLACE INTO community_audio (key, content_type, data_b64, created_at) VALUES (?, ?, ?, datetime('now'))",
                                [g_obj_key, g_mime, base64.b64encode(g_content).decode('ascii')]
                            )
                        except Exception as e_d1_ga:
                            print(f"[COMMUNITY_GEN_AUDIO_SAVE] {e_d1_ga}")
                        zf.writestr(f"sounds/{g_safe}", g_content)
                        cur_gs = general_sounds_obj.get(g_key)
                        if not isinstance(cur_gs, dict):
                            cur_gs = {}
                        cur_snd = cur_gs.get('snd')
                        if not isinstance(cur_snd, dict):
                            cur_snd = {}
                        cur_snd['name'] = os.path.basename(g_file.filename)
                        cur_snd['file'] = g_safe
                        cur_snd['url'] = g_url
                        cur_gs['snd'] = cur_snd
                        general_sounds_obj[g_key] = cur_gs

            # 2. Vytvořit .txt soubor pro OIS linky
            txt_lines = []
            txt_lines.append(f"Linka: {route_number}")
            txt_lines.append(f"Trasa: {route_name}")
            txt_lines.append(f"Autor: {author_name}")
            txt_lines.append(f"Tag: {system_tag}")
            txt_lines.append("GTFS-DATA")
            for s in stops_list:
                s_name = s.get('name', '')
                audio_ref = s.get('audio_file', '')
                line_entry = f"{s_name}={s_name}"
                if audio_ref:
                    line_entry += f"|{audio_ref}"
                txt_lines.append(line_entry)
            zf.writestr(f"linky/{route_number}.txt", "\r\n".join(txt_lines).encode('utf-8'))

            # 3. Vytvořit .json soubor pro OIS data
            route_json_payload = [{
                "spoj": 1,
                "linka": route_number,
                "nazev": route_name,
                "tag": system_tag,
                "zastavky": stops_list
            }]
            zf.writestr(f"data/{route_number}.json", json.dumps(route_json_payload, indent=4, ensure_ascii=False).encode('utf-8'))

        # Nahrát finální ZIP balíček
        zip_bytes = zip_buffer.getvalue()
        package_key = f"{upload_prefix}/balicek_linka_{route_number}.zip"
        package_url = r2_storage.upload_file_to_r2(zip_bytes, package_key, content_type="application/zip")
        uploaded_keys.append(package_key)

        try:
            import base64
            from cloudflare_d1 import get_d1_client
            d1 = get_d1_client()
            b64_zip = base64.b64encode(zip_bytes).decode('ascii')
            d1.execute(
                "INSERT OR REPLACE INTO community_audio (key, content_type, data_b64, created_at) VALUES (?, ?, ?, datetime('now'))",
                [package_key, "application/zip", b64_zip]
            )
        except Exception as e_d1_zip:
            print(f"[COMMUNITY_ZIP_SAVE] {e_d1_zip}")

        # Uložit do Cloudflare D1
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()

        # Automatické určení nebo převzetí verze (V1, V2, V3...)
        route_version = request.form.get('version', '').strip().upper()
        if not route_version:
            try:
                existing_rows = d1.execute(
                    "SELECT version FROM community_routes WHERE route_number = ? AND (author_id = ? OR author_name = ?) ORDER BY id ASC",
                    [route_number, str(author_id), str(author_name)]
                ) or []
                max_v = 0
                for er in existing_rows:
                    v_str = str(er.get('version') or 'V1').upper().replace('V', '')
                    try:
                        max_v = max(max_v, int(v_str))
                    except Exception:
                        pass
                route_version = f"V{max_v + 1}" if max_v > 0 else "V1"
            except Exception:
                route_version = "V1"

        voice_type = request.form.get('voice_type', 'synt').strip()
        tags_json = request.form.get('tags_json', '').strip()

        has_audio_count = len(uploaded_keys)
        total_stops_count = len(stops_list)
        no_sound_ratio = (total_stops_count - has_audio_count) / total_stops_count if total_stops_count > 0 else 1.0
        is_no_sound_80 = no_sound_ratio >= 0.8 or 'bez zvuku' in system_tag.lower() or 'bez zvuku' in tags_json.lower()

        tags_list = [t.strip() for t in system_tag.split(',') if t.strip()]
        if is_no_sound_80:
            if not any(t.lower() == 'bez zvuku' for t in tags_list):
                tags_list.append('bez zvuku')
            voice_type = 'none'
        system_tag = ", ".join(tags_list) if tags_list else 'IDPK'

        route_status = 'pending'

        try:
            d1.execute(
                """INSERT INTO community_routes (
                    route_number, route_name, route_type, description, author_id, author_name,
                    stops_json, trips_json, general_sounds_json, audio_package_url, audio_files_json, status, created_at, updated_at, system_tag, version, voice_type, is_deleted_by_author
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'), ?, ?, ?, 0)""",
                [
                    route_number, route_name, route_type, description, str(author_id), str(author_name),
                    json.dumps(stops_list, ensure_ascii=False), json.dumps(trips_list, ensure_ascii=False),
                    json.dumps(general_sounds_obj, ensure_ascii=False), package_url, json.dumps(uploaded_keys),
                    route_status, system_tag, route_version, voice_type
                ]
            )
        except Exception as e:
            # Handle D1 budget exceeded specifically
            from cloudflare_d1 import D1BudgetExceeded
            if isinstance(e, D1BudgetExceeded):
                return _cors_jsonify({
                    "success": False,
                    "error": f"Databáze je momentálně v úsporném režimu (Tier {e.tier}) a nemůže přijmout novou linku. Zkuste to prosím později."
                }), 503
            raise
        
        # Verify insert succeeded (D1 may silently drop writes in budget tier 1/2 for non-essential tables)
        new_row = d1.execute("SELECT id FROM community_routes WHERE route_number = ? AND author_id = ? ORDER BY id DESC LIMIT 1", [route_number, str(author_id)])
        if not new_row:
            print(f"[COMMUNITY_SUBMIT] ERROR: Insert appeared to succeed but row not found for route {route_number}")
            return _cors_jsonify({"success": False, "error": "Chyba při ukládání linky do databáze (budget limit?). Zkuste to prosím později."}), 500
        
        new_id = new_row[0]['id']
        invalidate_pending_community_cache()

        send_log(
            "📢 Nová komunitní linka ke schválení",
            f"**Linka:** `{route_number}` ({route_name}) - **Verze:** `{route_version}`\n"
            f"**Systém / Tag:** `{system_tag}`\n"
            f"**Autor:** <@{author_id}> ({author_name})\n"
            f"**Počet zastávek:** {len(stops_list)}\n"
            f"**Typ:** {'Fiktivní' if route_type == 'custom' else 'Z GTFS'}\n"
            f"**Zvuk:** {'Bez zvuku' if is_no_sound_80 else 'Se zvukem'}\n"
            f"**Dashboard:** https://datacorebot.koyeb.app/dashboard/community_routes",
            color=0xf59e0b
        )

        msg = f"Linka {route_number} ({route_version}) byla úspěšně odeslána ke schválení. Jakmile ji administrátor zkontroluje v dashboardu nebo launcheru, bude zveřejněna v komunitních linkách."

        return _cors_jsonify({
            "success": True,
            "route_id": new_id,
            "version": route_version,
            "status": route_status,
            "message": msg
        })
    except Exception as e:
        print(f"[COMMUNITY_SUBMIT] Chyba: {e}")
        return _cors_jsonify({"success": False, "error": f"Chyba při zpracování linky: {e}"}), 500

@app.route('/static/community_audio/<path:object_key>', methods=['GET'])
@app.route('/api/community-audio/<path:object_key>', methods=['GET'])
def serve_community_audio(object_key):
    import base64
    from flask import send_file
    local_dir = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "community_audio"))
    safe_key = str(object_key or "").replace("\\", "/").lstrip("/")
    local_path = os.path.realpath(os.path.join(local_dir, safe_key))
    if not (local_path == local_dir or local_path.startswith(local_dir + os.sep)):
        return jsonify({"error": "Invalid path"}), 400
    ext = os.path.splitext(object_key)[1].lower()
    mimes = {'.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.ogg': 'audio/ogg', '.zip': 'application/zip'}
    mime = mimes.get(ext, 'application/octet-stream')

    if os.path.exists(local_path):
        return send_file(local_path, mimetype=mime)

    # Obnova z Cloudflare D1 (přežije Koyeb kontejnery)
    try:
        from cloudflare_d1 import get_d1_client
        d1 = get_d1_client()
        res = d1.execute("SELECT content_type, data_b64 FROM community_audio WHERE key = ?", [object_key])
        if res and len(res) > 0:
            row = res[0]
            raw_bytes = base64.b64decode(row['data_b64'])
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            try:
                with open(local_path, 'wb') as f:
                    f.write(raw_bytes)
            except Exception:
                pass
            return Response(raw_bytes, mimetype=row.get('content_type') or mime)
    except Exception as e:
        print(f"[SERVE_COMMUNITY_AUDIO] Chyba načtení z D1: {e}")

    return "Audio nenalezeno", 404

# ═══════════════════════════════════════════════════════════════════════════════
# DISCORD BOT
# ═══════════════════════════════════════════════════════════════════════════════

def _has_admin_perms(member_or_user, guild=None):
    try:
        uid = str(member_or_user.id)
        # Bot owner / developer Marek
        if uid in ("719896287301992449",):
            return True
        if guild and hasattr(member_or_user, "roles"):
            if getattr(member_or_user, "guild_permissions", None) and member_or_user.guild_permissions.administrator:
                return True
            role_names = [r.name.lower() for r in member_or_user.roles]
            if any(r in role_names for r in ["sm", "web-sa", "sa", "dev", "admin", "správce", "spravce", "moderator", "server manager"]):
                return True
        # Zkontroluj roli uživatele v databázi users (funguje i v DM)
        db = get_db()
        if db:
            u_data = db.table("users").select("role").eq("discord_id", uid).execute().data
            if u_data:
                role_val = str(u_data[0].get("role", "")).upper()
                if any(x in role_val for x in ["SA", "DEV", "SM", "ADMIN", "SUPERADMIN"]):
                    return True
    except Exception as e:
        print(f"[AUTH ERROR] _has_admin_perms error: {e}", flush=True)
    return False

def check_web_sa():
    async def predicate(ctx):
        if _has_admin_perms(ctx.author, ctx.guild): return True
        await ctx.send(f"❌ {ctx.author.mention}, nemáš oprávnění.", delete_after=10)
        return False
    return commands.check(predicate)

def check_sm_role():
    async def predicate(ctx):
        if _has_admin_perms(ctx.author, ctx.guild): return True
        await ctx.send(f"❌ {ctx.author.mention}, nemáš oprávnění.", delete_after=10)
        return False
    return commands.check(predicate)

_last_depot_discord_run = 0.0

@tasks.loop(seconds=5)
async def check_depot_queue():
    global _last_depot_discord_run
    try:
        updated = False
        while not DEPOT_DISCORD_QUEUE.empty():
            msg = DEPOT_DISCORD_QUEUE.get_nowait()
            if msg.get("type") == "update_all":
                updated = True
        if updated:
            now_t = time.time()
            min_depot_interval = 60.0 if (EGRESS_SAVE_MODE or is_supabase_restricted()) else 25.0
            if now_t - _last_depot_discord_run >= min_depot_interval:
                _last_depot_discord_run = now_t
                await update_depot_discord_messages()
            else:
                # Pokud ještě neuběhl limit, zachovej událost ve frontě
                DEPOT_DISCORD_QUEUE.put({"type": "update_all"})
    except Exception as e:
        print(f"[DEPOT DISCORD] Chyba: {e}", flush=True)

_RECENT_QUEUE_SENT = {}

@tasks.loop(seconds=5)
async def check_notification_queue():
    """Zpracuje frontu notifikací a pošle DM přes Discord bota."""
    try:
        from interaktivnimapa import NOTIFICATION_DM_QUEUE
        while not NOTIFICATION_DM_QUEUE.empty():
            item = NOTIFICATION_DM_QUEUE.get_nowait()
            discord_id = item.get("discord_id")
            dm_text = item.get("dm_text", "")
            embed_data = item.get("embed")
            rule_id = item.get("rule_id")
            queue_id = item.get("queue_id")
            is_one_time = bool(item.get("is_one_time"))

            # Deduplikace zpráv pro stejného uživatele (ochrana proti vícenásobnému odeslání 5x najednou)
            if discord_id:
                msg_sig = f"{discord_id}:{rule_id}:{item.get('event_type') or item.get('trigger') or ''}:{dm_text[:80]}"
                now_ts = time.time()
                for k in list(_RECENT_QUEUE_SENT.keys()):
                    if now_ts - _RECENT_QUEUE_SENT[k] > 120:
                        _RECENT_QUEUE_SENT.pop(k, None)
                if msg_sig in _RECENT_QUEUE_SENT and (now_ts - _RECENT_QUEUE_SENT[msg_sig] < 60):
                    print(f"[NOTIF DM DEDUP] Ignorována duplicitní zpráva pro {discord_id} během 60s", flush=True)
                    continue
                _RECENT_QUEUE_SENT[msg_sig] = now_ts

            # Pošli Discord DM
            if discord_id:
                try:
                    d_id = int(str(discord_id).strip())
                    user = await bot.fetch_user(d_id)
                    sent_ok = False

                    # Sestavení tlačítek (View) a embedu pro Discord DM
                    from discord_embed import build_embed, build_view
                    try:
                        view = build_view(rule_id, is_one_time)
                    except Exception as e_v:
                        view = None

                    if embed_data:
                        try:
                            em = build_embed(embed_data, rule_id, is_one_time)
                            
                            img_dict = embed_data.get("image")
                            img_url = (img_dict.get("url") if isinstance(img_dict, dict) else img_dict) if img_dict else None
                            discord_file = None
                            if img_url:
                                try:
                                    img_str = str(img_url).strip()
                                    if img_str.startswith("data:image/"):
                                        import base64
                                        import io
                                        header, b64_data = img_str.split(",", 1)
                                        if len(b64_data) <= 12 * 1024 * 1024:
                                            ext = "png"
                                            if "jpeg" in header or "jpg" in header: ext = "jpg"
                                            elif "webp" in header: ext = "webp"
                                            elif "gif" in header: ext = "gif"
                                            img_bytes = base64.b64decode(b64_data)
                                            if len(img_bytes) <= 8 * 1024 * 1024:
                                                fname = f"notification_image.{ext}"
                                                discord_file = discord.File(io.BytesIO(img_bytes), filename=fname)
                                                em.set_image(url=f"attachment://{fname}")
                                    elif img_str.startswith("http://") or img_str.startswith("https://"):
                                        try:
                                            import urllib.request
                                            import io
                                            req = urllib.request.Request(img_str, headers={'User-Agent': 'Mozilla/5.0'})
                                            with urllib.request.urlopen(req, timeout=5) as resp:
                                                img_bytes = resp.read(8 * 1024 * 1024 + 1)
                                            if len(img_bytes) > 8 * 1024 * 1024:
                                                raise ValueError("Image exceeds 8MB limit")
                                            ext = "png"
                                            if ".jpg" in img_str.lower() or ".jpeg" in img_str.lower(): ext = "jpg"
                                            elif ".webp" in img_str.lower(): ext = "webp"
                                            elif ".gif" in img_str.lower(): ext = "gif"
                                            fname = f"notification_image.{ext}"
                                            discord_file = discord.File(io.BytesIO(img_bytes), filename=fname)
                                            em.set_image(url=f"attachment://{fname}")
                                        except Exception:
                                            em.set_image(url=img_str)
                                except Exception as e_img:
                                    print(f"[NOTIF DM IMAGE ERR] {e_img}", flush=True)

                            send_kwargs = {"embed": em}
                            if discord_file:
                                send_kwargs["file"] = discord_file
                            if view:
                                send_kwargs["view"] = view
                            try:
                                await user.send(**send_kwargs)
                                sent_ok = True
                            except Exception:
                                if view:
                                    send_kwargs.pop("view", None)
                                    try:
                                        await user.send(**send_kwargs)
                                        sent_ok = True
                                    except Exception:
                                        pass
                                if not sent_ok and discord_file:
                                    send_kwargs.pop("file", None)
                                    try:
                                        await user.send(**send_kwargs)
                                        sent_ok = True
                                    except Exception:
                                        pass
                        except Exception as e_embed:
                            print(f"[NOTIF DM EMBED FAIL] {e_embed}, zkouším poslat prostý text...", flush=True)
                    if not sent_ok and dm_text:
                        try:
                            if view:
                                await user.send(dm_text[:2000], view=view)
                            else:
                                await user.send(dm_text[:2000])
                            sent_ok = True
                        except Exception:
                            try:
                                await user.send(dm_text[:2000])
                                sent_ok = True
                            except Exception:
                                pass
                    if sent_ok:
                        print(f"[NOTIF DM] Odesláno DM uživateli {discord_id}", flush=True)
                        if queue_id:
                            try:
                                from interaktivnimapa import NOTIFICATION_DELIVERY_TRACKER
                                NOTIFICATION_DELIVERY_TRACKER[queue_id] = {
                                    "status": "delivered",
                                    "time": get_prague_time().strftime("%H:%M:%S"),
                                    "detail": "Zpráva byla úspěšně doručena do Discord DM"
                                }
                            except Exception: pass
                        try:
                            from daily_reporter import TRACKER
                            TRACKER.record_notification("discord", True)
                        except Exception: pass
                    else:
                        if queue_id:
                            try:
                                from interaktivnimapa import NOTIFICATION_DELIVERY_TRACKER
                                NOTIFICATION_DELIVERY_TRACKER[queue_id] = {
                                    "status": "failed",
                                    "detail": "Uživatel má vypnuté soukromé zprávy nebo odmítl doručení"
                                }
                            except Exception: pass
                except discord.Forbidden:
                    print(f"[NOTIF DM] Uživatel {discord_id} má zablokované přímé zprávy (DM)!", flush=True)
                    if queue_id:
                        try:
                            from interaktivnimapa import NOTIFICATION_DELIVERY_TRACKER
                            NOTIFICATION_DELIVERY_TRACKER[queue_id] = {
                                "status": "failed",
                                "detail": "Uživatel má v nastavení Discordu zakázané soukromé zprávy (DM) od členů serveru"
                            }
                        except Exception: pass
                    try:
                        send_log("⚠️ NOTIFIKACE: Nelze doručit DM", f"Uživateli <@{discord_id}> nelze odeslat soukromou zprávu (DM), protože má v nastavení Discordu zakázané zprávy od členů serveru.\nNotifikace:\n{dm_text[:400]}", 0xf59e0b, channel_name="📲・error-app")
                    except Exception: pass
                except Exception as e:
                    print(f"[NOTIF DM] Chyba při odesílání DM {discord_id}: {e}", flush=True)
                    if queue_id:
                        try:
                            from interaktivnimapa import NOTIFICATION_DELIVERY_TRACKER
                            NOTIFICATION_DELIVERY_TRACKER[queue_id] = {
                                "status": "failed",
                                "detail": "Uživatel s tímto ID nebyl na Discordu nalezen"
                            }
                        except Exception: pass
                    try:
                        from daily_reporter import TRACKER
                        TRACKER.record_notification("discord", False, str(e))
                    except Exception: pass
            
            # Pošli Email
            email = item.get("email")
            if email:
                try:
                    await asyncio.to_thread(send_notification_email_sync, email, embed_data, dm_text, rule_id, is_one_time)
                    print(f"[NOTIF EMAIL] Odeslán e-mail uživateli {email}", flush=True)
                    try:
                        from daily_reporter import TRACKER
                        TRACKER.record_notification("email", True)
                    except Exception: pass
                except Exception as e:
                    print(f"[NOTIF EMAIL] Chyba při odesílání emailu {email}: {e}", flush=True)
                    try:
                        from daily_reporter import TRACKER
                        TRACKER.record_notification("email", False, str(e))
                    except Exception: pass
    except Exception as e:
        print(f"[NOTIF DM] Chyba fronty: {e}", flush=True)

def send_notification_email_sync(to_email, embed_data, dm_text, rule_id=None, is_one_time=False):
    if not SMTP_EMAIL or not SMTP_PASSWORD:
        raise RuntimeError("SMTP přihlašovací údaje (SMTP_EMAIL / SMTP_PASSWORD) nejsou nastaveny")
    to_email = str(to_email or "").strip()
    ok_email, err_email = validate_email_address(to_email)
    if not ok_email:
        _report_email("Notifikace", to_email, err_email)
        raise ValueError(err_email)
    try:
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        from email.mime.image import MIMEImage
        import smtplib
        import base64
        import re
        import os
        
        msg = MIMEMultipart("related")
        # Subject set via build_notification_email below
        msg["From"] = f"DataCore Bot <{SMTP_EMAIL}>"
        msg["To"] = to_email

        msg_alt = MIMEMultipart("alternative")
        msg.attach(msg_alt)

        # 1. Logo DataCoreBot jako inline CID příloha
        logo_cid_available = False
        try:
            logo_path = os.path.join(os.path.dirname(__file__), "static", "img", "datacorebot_n.png")
            if os.path.exists(logo_path):
                with open(logo_path, "rb") as f_logo:
                    logo_mime = MIMEImage(f_logo.read(), _subtype="png")
                    logo_mime.add_header('Content-ID', '<datacore_logo>')
                    logo_mime.add_header('Content-Disposition', 'inline', filename='datacorebot_logo.png')
                    msg.attach(logo_mime)
                    logo_cid_available = True
        except Exception as e_l:
            print(f"[EMAIL LOGO ERR] {e_l}", flush=True)

        # 2. Přiložený obrázek od uživatele/admina
        img_dict = embed_data.get("image") if embed_data else None
        img_url = (img_dict.get("url") if isinstance(img_dict, dict) else img_dict) if img_dict else None
        attached_cid_available = False
        attached_ext = "png"
        if img_url:
            try:
                img_bytes = None
                img_str = str(img_url).strip()
                if img_str.startswith("data:image/"):
                    hdr, b64_d = img_str.split(",", 1)
                    if "jpeg" in hdr or "jpg" in hdr: attached_ext = "jpeg"
                    elif "webp" in hdr: attached_ext = "webp"
                    elif "gif" in hdr: attached_ext = "gif"
                    img_bytes = base64.b64decode(b64_d)
                elif img_str.startswith("http://") or img_str.startswith("https://"):
                    try:
                        import urllib.request
                        req = urllib.request.Request(img_str, headers={'User-Agent': 'Mozilla/5.0'})
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            img_bytes = resp.read()
                        if ".jpg" in img_str.lower() or ".jpeg" in img_str.lower(): attached_ext = "jpeg"
                        elif ".webp" in img_str.lower(): attached_ext = "webp"
                        elif ".gif" in img_str.lower(): attached_ext = "gif"
                    except Exception:
                        pass
                
                if img_bytes:
                    att_mime = MIMEImage(img_bytes, _subtype=attached_ext)
                    att_mime.add_header('Content-ID', '<attached_image>')
                    att_mime.add_header('Content-Disposition', 'inline', filename=f'priloha.{attached_ext}')
                    msg.attach(att_mime)
                    attached_cid_available = True
            except Exception as e_att:
                print(f"[EMAIL ATTACH IMAGE ERR] {e_att}", flush=True)

        from ois_email import build_notification_email
        subject, html, text = build_notification_email(embed_data, dm_text, rule_id=rule_id, is_one_time=is_one_time)
        if "Subject" in msg:
            del msg["Subject"]
        msg["Subject"] = subject
        msg_alt.attach(MIMEText(text, "plain", "utf-8"))
        msg_alt.attach(MIMEText(html, "html", "utf-8"))
        
        server = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15)
        server.login(SMTP_EMAIL, SMTP_PASSWORD)
        server.sendmail(SMTP_EMAIL, to_email, msg.as_string())
        server.quit()
        _report_email("Notifikace", to_email)
        return True
    except Exception as e:
        _report_email("Notifikace", to_email, e)
        raise e

@app.route('/proc-notifikace')
def stranka_proc_notifikace():
    typ = str(request.args.get('typ', '')).strip().lower()
    is_admin = (typ == 'admin')
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "proc-notifikace.html")
        if not os.path.exists(path):
            path = os.path.join(os.path.dirname(curr_dir), "new-web", "proc-notifikace.html")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        if is_admin_bypass_active() and ADMIN_BYPASS_BAR and "</body>" in content:
            content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        print(f"[PROC-NOTIFIKACE ERROR] {e}", flush=True)
        return render_error_page(500, "Chyba stránky", str(e)), 500

@app.route('/podpora')
@app.route('/hlaseni-chyb')
@app.route('/dotazy')
def stranka_podpora():
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(curr_dir, "podpora.html")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        user_nick = ""
        user_contact = ""
        cookie_tok = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
        if cookie_tok:
            u = get_cached_session_user(cookie_tok)
            if u:
                user_nick = str(u.get("nick") or "")
                user_contact = str(u.get("discord_id") or u.get("email") or "")
        import json
        prefill_script = f"<script>window.OIS_PREFILL = {json.dumps({'nick': user_nick, 'contact': user_contact})};</script>"
        if "</head>" in content:
            content = content.replace("</head>", prefill_script + "\n</head>", 1)
        if is_admin_bypass_active() and ADMIN_BYPASS_BAR and "</body>" in content:
            content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        print(f"[PODPORA ERROR] {e}", flush=True)
        return render_error_page(500, "Chyba podpory", str(e)), 500

def _legacy_stranka_podpora():
    # Zkusit předvyplnit uživatele, pokud je přihlášen
    user_nick = ""
    user_discord = ""
    user_email = ""
    default_pref = "discord"
    try:
        cookie_tok = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
        u = get_cached_session_user(cookie_tok) if cookie_tok else None
        if u:
            user_nick = str(u.get("nick") or "")
            user_discord = str(u.get("discord_id") or "")
            user_email = str(u.get("email") or "")
            if not user_discord and user_email:
                default_pref = "email"
    except Exception:
        pass

    import html
    safe_nick = html.escape(user_nick, quote=True)
    safe_contact_discord = html.escape(user_discord or user_nick, quote=True)
    safe_email = html.escape(user_email, quote=True)
    safe_pref = html.escape(default_pref, quote=True)
    secondary_initial_val = safe_email if default_pref == "discord" else safe_contact_discord

    html_content = f"""
    <div style="max-width: 680px; margin: 40px auto; padding: 28px; background: rgba(15, 23, 42, 0.85); backdrop-filter: blur(16px); border: 1px solid rgba(56, 189, 248, 0.3); border-radius: 16px; box-shadow: 0 10px 40px rgba(0,0,0,0.6);">
      <div style="display:flex; align-items:center; gap:16px; margin-bottom:20px; border-bottom:1px solid #334155; padding-bottom:16px;">
        <div style="width:54px; height:54px; border-radius:14px; background:rgba(56,189,248,0.15); border:1px solid #38bdf8; display:flex; align-items:center; justify-content:center; font-size:26px; color:#38bdf8;">
          <i class="fas fa-life-ring"></i>
        </div>
        <div>
          <h1 style="color:#38bdf8; font-size:22px; margin:0 0 4px 0; font-weight:bold;">Dotazy a hlášení chyb</h1>
          <p style="color:#94a3b8; font-size:13px; margin:0;">Zpráva bude předána administrátorům přímo do centrálního dashboardu</p>
        </div>
      </div>

      <form id="supportForm" onsubmit="submitSupportForm(event)">
        <div style="margin-bottom:16px;">
          <label style="display:block; color:#94a3b8; font-size:12px; font-weight:bold; margin-bottom:6px; text-transform:uppercase;">Typ podnětu</label>
          <select id="sp_type" style="width:100%; padding:10px; background:rgba(0,0,0,0.4); border:1px solid #334155; border-radius:8px; color:white; font-size:14px; outline:none;">
            <option value="BUG_GENERAL">🐛 Nahlásit chybu (všeobecná)</option>
            <option value="MAP_NOTIF">🔔 Interaktivní mapa – Notifikace a sledování spojů</option>
            <option value="MAP_BUG">🗺️ Interaktivní mapa – Chyba mapy / polohy vozidla</option>
            <option value="MAP_DATA">🚌 Interaktivní mapa – Chybějící spoj, linka nebo zastávka</option>
            <option value="GTFS">📊 Dotazy k GTFS datům a fungování jízdních řádů</option>
            <option value="FEEDBACK">💡 Návrh na zlepšení</option>
            <option value="WEB_ERROR">🌐 Nefunkčnost webové stránky</option>
            <option value="GENERAL">💬 Obecná / otevřená zpráva (bez tématu)</option>
            <option value="OTHER">📁 Ostatní</option>
          </select>
        </div>

        <div style="margin-bottom:16px;">
          <label style="display:block; color:#94a3b8; font-size:12px; font-weight:bold; margin-bottom:6px; text-transform:uppercase;">
            Vaše jméno / Herní Nick <span style="color:#38bdf8;">(povinný nick NEBO e-mail)</span>
          </label>
          <input type="text" id="sp_nick" value="{safe_nick}" placeholder="např. Jan Novák nebo přezdívka" style="width:100%; padding:10px; background:rgba(0,0,0,0.4); border:1px solid #334155; border-radius:8px; color:white; font-size:14px; outline:none; box-sizing:border-box;">
        </div>

        <!-- Volba kam si přeje odpověď: spíše Discord, nebo e-mail -->
        <div style="margin-bottom:16px; background:rgba(0,0,0,0.3); border:1px solid #334155; border-radius:10px; padding:14px;">
          <label style="display:block; color:#38bdf8; font-size:12px; font-weight:bold; margin-bottom:8px; text-transform:uppercase;">
            <i class="fas fa-reply"></i> Kam si přejete zaslat odpověď?
          </label>
          <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px; margin-bottom:12px;">
            <button type="button" id="btn_pref_discord" onclick="switchReplyPref('discord')" style="display:flex; align-items:center; justify-content:center; gap:8px; padding:10px; background:#5865F2; color:white; border:2px solid #818cf8; border-radius:8px; font-weight:bold; font-size:13px; cursor:pointer; transition:all 0.2s;">
              <i class="fab fa-discord" style="font-size:16px;"></i> Discord DM (Doporučeno)
            </button>
            <button type="button" id="btn_pref_email" onclick="switchReplyPref('email')" style="display:flex; align-items:center; justify-content:center; gap:8px; padding:10px; background:#1e293b; color:#94a3b8; border:2px solid #334155; border-radius:8px; font-weight:bold; font-size:13px; cursor:pointer; transition:all 0.2s;">
              <i class="fas fa-envelope" style="font-size:16px;"></i> E-mail
            </button>
          </div>
          <input type="hidden" id="sp_reply_pref" value="{safe_pref}">

          <div id="box_discord_contact">
            <label style="display:block; color:#cbd5e1; font-size:12px; font-weight:bold; margin-bottom:4px;">Discord Nick nebo Discord ID <span style="color:#ef4444;">*</span></label>
            <input type="text" id="sp_contact_discord" value="{safe_contact_discord}" placeholder="např. marekk_czz nebo 719896287301992449" style="width:100%; padding:10px; background:rgba(0,0,0,0.4); border:1px solid #334155; border-radius:8px; color:white; font-size:14px; outline:none; box-sizing:border-box;">
            <p style="margin:4px 0 0 0; color:#94a3b8; font-size:11px;">
              <i class="fab fa-discord" style="color:#5865F2;"></i> Administrátor vám pošle odpověď přímo do soukromé zprávy (DM) na Discordu.
            </p>
          </div>

          <div id="box_email_contact" style="display:none; margin-top:10px;">
            <label style="display:block; color:#cbd5e1; font-size:12px; font-weight:bold; margin-bottom:4px;">Vaše E-mailová adresa <span style="color:#ef4444;">*</span></label>
            <input type="email" id="sp_contact_email" value="{safe_email}" placeholder="např. jan.novak@email.cz" style="width:100%; padding:10px; background:rgba(0,0,0,0.4); border:1px solid #334155; border-radius:8px; color:white; font-size:14px; outline:none; box-sizing:border-box;">
            <p style="margin:4px 0 0 0; color:#94a3b8; font-size:11px;">
              <i class="fas fa-envelope" style="color:#38bdf8;"></i> Administrátor vám zašle odpověď přímo do e-mailové schránky.
            </p>
          </div>

          <div id="box_secondary_contact" style="margin-top:12px; padding-top:10px; border-top:1px dashed #334155;">
            <label id="lbl_secondary" style="display:block; color:#64748b; font-size:11px; margin-bottom:4px;">Záložní e-mail (nepovinné, pokud vás nezastihneme na Discordu):</label>
            <input type="text" id="sp_secondary_input" value="{secondary_initial_val}" placeholder="vas@email.cz (nepovinné)" style="width:100%; padding:8px 10px; background:rgba(0,0,0,0.3); border:1px solid #334155; border-radius:6px; color:#cbd5e1; font-size:12px; outline:none; box-sizing:border-box;">
          </div>
        </div>

        <div style="margin-bottom:16px;">
          <label style="display:block; color:#94a3b8; font-size:12px; font-weight:bold; margin-bottom:6px; text-transform:uppercase;">Popis problému nebo dotazu <span style="color:#ef4444;">*</span></label>
          <textarea id="sp_message" rows="5" placeholder="Podrobně popište, co se stalo, jakého autobusu/linky se to týká, nebo co potřebujete vyřešit..." required style="width:100%; padding:12px; background:rgba(0,0,0,0.4); border:1px solid #334155; border-radius:8px; color:white; font-size:14px; outline:none; resize:vertical; box-sizing:border-box;"></textarea>
        </div>

        <div style="margin-bottom:20px;">
          <label style="display:block; color:#94a3b8; font-size:12px; font-weight:bold; margin-bottom:6px; text-transform:uppercase;">
            <i class="fas fa-image" style="color:#38bdf8;"></i> Snímek obrazovky / Fotografie chyby (nepovinné)
          </label>
          <input type="file" id="sp_image_file" accept="image/png,image/jpeg,image/webp,image/gif" style="display:none;" onchange="handleSupportFileSelect(event)">
          
          <div id="sp_upload_dropzone" onclick="document.getElementById('sp_image_file').click()" ondragover="handleSupportDragOver(event)" ondragleave="handleSupportDragLeave(event)" ondrop="handleSupportDrop(event)" style="border:2px dashed #475569; border-radius:12px; padding:18px; text-align:center; cursor:pointer; background:rgba(15,23,42,0.4); transition:all 0.2s;">
            <i class="fas fa-cloud-upload-alt" style="font-size:28px; color:#38bdf8; margin-bottom:6px; display:block;"></i>
            <div style="font-size:13px; color:#f8fafc; font-weight:600;">Klikněte pro výběr fotky / screenshotu nebo ji sem přetáhněte</div>
            <div style="font-size:11px; color:#94a3b8; margin-top:4px;">Podporovány formáty: <strong>.png, .jpg, .jpeg, .webp, .gif</strong> (nebo vložte screenshot stiskem <strong>Ctrl+V</strong>)</div>
          </div>

          <div id="sp_image_preview_container" style="display:none; margin-top:10px; border-radius:10px; border:1px solid #334155; background:rgba(0,0,0,0.5); padding:10px; text-align:center;">
            <img id="sp_image_preview" src="" alt="Náhled snímku" style="max-height:200px; max-width:100%; border-radius:8px; display:block; margin:0 auto; box-shadow:0 4px 14px rgba(0,0,0,0.4);" />
            <div style="display:flex; align-items:center; justify-content:space-between; margin-top:8px; padding:0 4px;">
              <span id="sp_image_name" style="font-size:11px; color:#cbd5e1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; max-width:70%;"></span>
              <button type="button" onclick="clearSupportImage(event)" style="background:rgba(239,68,68,0.2); border:1px solid #ef4444; color:#fca5a5; padding:4px 10px; border-radius:6px; font-size:11px; cursor:pointer;">
                <i class="fas fa-times"></i> Odebrat obrázek
              </button>
            </div>
          </div>

          <div style="margin-top:8px;">
            <a href="javascript:void(0)" onclick="toggleSupportUrlInput()" style="color:#94a3b8; font-size:11px; text-decoration:underline;">
              <i class="fas fa-link"></i> Nebo zadat URL adresu obrázku ručně
            </a>
            <div id="sp_url_wrap" style="display:none; margin-top:6px;">
              <input type="url" id="sp_image_url" placeholder="https://... (odkaz na screenshot chyby, imgur, discord cdn)" oninput="handleSupportUrlInput(this.value)" style="width:100%; padding:9px 12px; background:rgba(0,0,0,0.4); border:1px solid #334155; border-radius:8px; color:white; font-size:13px; outline:none; box-sizing:border-box;">
            </div>
          </div>
          <div style="color:#64748b; font-size:11px; margin-top:4px;">📸 Pomůže administrátorům rychleji identifikovat a opravit chybu.</div>
        </div>

        <button type="submit" id="sp_btn" style="width:100%; padding:12px; background:#0284c7; color:white; border:none; border-radius:8px; font-size:15px; font-weight:bold; cursor:pointer; display:flex; align-items:center; justify-content:center; gap:8px;">
          <i class="fas fa-paper-plane"></i> Odeslat hlášení administrátorům
        </button>
      </form>

      <div id="sp_status" style="margin-top:16px; display:none; padding:12px; border-radius:8px; font-size:14px; text-align:center;"></div>

      <div style="margin-top:24px; padding-top:16px; border-top:1px solid #334155; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px;">
        <a href="/proc-notifikace" style="color:#94a3b8; font-size:12px; text-decoration:none;"><i class="fas fa-info-circle"></i> Proč mi chodí notifikace?</a>
        <a href="/ucet#notifikace" style="color:#38bdf8; font-size:12px; text-decoration:none;"><i class="fas fa-user-circle"></i> Můj účet a správa notifikací</a>
      </div>
    </div>

    <script>
    let activePref = '{default_pref}';
    let savedDiscord = '{safe_contact_discord}';
    let savedEmail = '{safe_email}';
    let _supportImageData = '';

    function handleSupportDragOver(e) {{
      e.preventDefault();
      e.stopPropagation();
      const dz = document.getElementById('sp_upload_dropzone');
      if (dz) {{
        dz.style.borderColor = '#38bdf8';
        dz.style.background = 'rgba(56,189,248,0.12)';
      }}
    }}

    function handleSupportDragLeave(e) {{
      e.preventDefault();
      e.stopPropagation();
      const dz = document.getElementById('sp_upload_dropzone');
      if (dz) {{
        dz.style.borderColor = '#475569';
        dz.style.background = 'rgba(15,23,42,0.4)';
      }}
    }}

    function handleSupportDrop(e) {{
      e.preventDefault();
      e.stopPropagation();
      handleSupportDragLeave(e);
      const dt = e.dataTransfer;
      if (dt && dt.files && dt.files[0]) {{
        processSupportFile(dt.files[0]);
      }}
    }}

    function handleSupportFileSelect(e) {{
      const file = e.target.files && e.target.files[0];
      if (file) processSupportFile(file);
    }}

    function processSupportFile(file) {{
      if (!file.type.startsWith('image/')) {{
        showSupportStatus('warning', 'Vybraný soubor není platný obrázek. Podporovány jsou formáty .png, .jpg, .jpeg, .webp, .gif.');
        return;
      }}
      const reader = new FileReader();
      reader.onload = function(evt) {{
        const rawData = evt.target.result;
        compressImageIfNeeded(rawData, 1600, 0.85, function(compressedData) {{
          _supportImageData = compressedData;
          document.getElementById('sp_image_preview').src = _supportImageData;
          const szKb = Math.round(file.size / 1024);
          document.getElementById('sp_image_name').textContent = file.name + ' (' + szKb + ' KB)';
          document.getElementById('sp_image_preview_container').style.display = 'block';
          document.getElementById('sp_upload_dropzone').style.display = 'none';
        }});
      }};
      reader.readAsDataURL(file);
    }}

    function compressImageIfNeeded(dataUrl, maxDim, quality, cb) {{
      const img = new Image();
      img.onload = function() {{
        let w = img.width, h = img.height;
        if (w <= maxDim && h <= maxDim && dataUrl.length < 500000) {{
          return cb(dataUrl);
        }}
        if (w > maxDim || h > maxDim) {{
          if (w > h) {{ h = Math.round(h * (maxDim / w)); w = maxDim; }}
          else {{ w = Math.round(w * (maxDim / h)); h = maxDim; }}
        }}
        const canvas = document.createElement('canvas');
        canvas.width = w; canvas.height = h;
        const ctx = canvas.getContext('2d');
        ctx.drawImage(img, 0, 0, w, h);
        const outUrl = canvas.toDataURL('image/jpeg', quality);
        cb(outUrl);
      }};
      img.onerror = function() {{ cb(dataUrl); }};
      img.src = dataUrl;
    }}

    function clearSupportImage(e) {{
      if (e) e.stopPropagation();
      _supportImageData = '';
      const f = document.getElementById('sp_image_file');
      if (f) f.value = '';
      const u = document.getElementById('sp_image_url');
      if (u) u.value = '';
      document.getElementById('sp_image_preview_container').style.display = 'none';
      document.getElementById('sp_upload_dropzone').style.display = 'block';
    }}

    function toggleSupportUrlInput() {{
      const w = document.getElementById('sp_url_wrap');
      if (w) w.style.display = (w.style.display === 'none' ? 'block' : 'none');
    }}

    function handleSupportUrlInput(val) {{
      const v = (val || '').trim();
      if (v) {{
        _supportImageData = v;
      }}
    }}

    // Podpora vložení screenshotu ze schránky (Ctrl+V)
    window.addEventListener('paste', function(e) {{
      if (e.clipboardData && e.clipboardData.items) {{
        for (let i = 0; i < e.clipboardData.items.length; i++) {{
          const item = e.clipboardData.items[i];
          if (item.type.indexOf('image') !== -1) {{
            const blob = item.getAsFile();
            if (blob) {{
              processSupportFile(blob);
              break;
            }}
          }}
        }}
      }}
    }});

    function showSupportStatus(type, msg) {{
      const statusEl = document.getElementById('sp_status');
      if (!statusEl) return;
      statusEl.style.display = 'block';
      if (type === 'success') {{
        statusEl.style.background = 'rgba(16,185,129,0.15)';
        statusEl.style.border = '1px solid #10b981';
        statusEl.style.color = '#34d399';
        statusEl.innerHTML = '<i class="fas fa-check-circle"></i> ' + msg;
      }} else if (type === 'warning') {{
        statusEl.style.background = 'rgba(245,158,11,0.15)';
        statusEl.style.border = '1px solid #f59e0b';
        statusEl.style.color = '#fbbf24';
        statusEl.innerHTML = '<i class="fas fa-exclamation-triangle"></i> ' + msg;
      }} else {{
        statusEl.style.background = 'rgba(239,68,68,0.15)';
        statusEl.style.border = '1px solid #ef4444';
        statusEl.style.color = '#f87171';
        statusEl.innerHTML = '<i class="fas fa-exclamation-circle"></i> ' + msg;
      }}
    }}

    function switchReplyPref(pref) {{
      const inpSecondary = document.getElementById('sp_secondary_input');
      const valSecondary = (inpSecondary ? inpSecondary.value : '').trim();

      // Před přepnutím uložit, co uživatel zadal
      if (activePref === 'discord' && valSecondary && valSecondary.includes('@')) {{
        savedEmail = valSecondary;
      }} else if (activePref === 'email' && valSecondary && !valSecondary.includes('@')) {{
        savedDiscord = valSecondary;
      }}

      activePref = pref;
      document.getElementById('sp_reply_pref').value = pref;
      const btnDiscord = document.getElementById('btn_pref_discord');
      const btnEmail = document.getElementById('btn_pref_email');
      const boxDiscord = document.getElementById('box_discord_contact');
      const boxEmail = document.getElementById('box_email_contact');
      const lblSecondary = document.getElementById('lbl_secondary');

      if(pref === 'discord') {{
        btnDiscord.style.background = '#5865F2';
        btnDiscord.style.borderColor = '#818cf8';
        btnDiscord.style.color = 'white';
        btnEmail.style.background = '#1e293b';
        btnEmail.style.borderColor = '#334155';
        btnEmail.style.color = '#94a3b8';
        boxDiscord.style.display = 'block';
        boxEmail.style.display = 'none';
        lblSecondary.innerText = 'Záložní e-mail (nepovinné, pokud vás nezastihneme na Discordu):';
        if(inpSecondary) {{
          inpSecondary.placeholder = 'vas@email.cz (nepovinné)';
          inpSecondary.value = savedEmail;
        }}
      }} else {{
        btnEmail.style.background = '#0284c7';
        btnEmail.style.borderColor = '#38bdf8';
        btnEmail.style.color = 'white';
        btnDiscord.style.background = '#1e293b';
        btnDiscord.style.borderColor = '#334155';
        btnDiscord.style.color = '#94a3b8';
        boxDiscord.style.display = 'none';
        boxEmail.style.display = 'block';
        lblSecondary.innerText = 'Záložní Discord (nepovinné, pokud budete offline na e-mailu):';
        if(inpSecondary) {{
          inpSecondary.placeholder = 'např. uzivatel nebo 123456789... (nepovinné)';
          inpSecondary.value = savedDiscord;
        }}
      }}
    }}

    // Výchozí inicializace
    if(activePref === 'email') switchReplyPref('email');

    function submitSupportForm(e) {{
      e.preventDefault();
      const btn = document.getElementById('sp_btn');
      const statusEl = document.getElementById('sp_status');
      const type = document.getElementById('sp_type').value;
      const nick = document.getElementById('sp_nick').value.trim();
      const message = document.getElementById('sp_message').value.trim();
      const rawUrl = (document.getElementById('sp_image_url')?.value || '').trim();
      const imageUrl = _supportImageData || rawUrl;
      const replyPref = activePref;

      let contactDiscord = document.getElementById('sp_contact_discord').value.trim();
      let contactEmail = document.getElementById('sp_contact_email').value.trim();
      const secondary = (document.getElementById('sp_secondary_input')?.value || '').trim();

      if(replyPref === 'discord' && secondary && secondary.includes('@') && !contactEmail) {{
        contactEmail = secondary;
      }} else if(replyPref === 'email' && secondary && !contactDiscord) {{
        contactDiscord = secondary;
      }}

      if(!nick && !contactEmail) {{
        showSupportStatus('warning', '<strong>Chybí kontakt:</strong> Vyplňte prosím své jméno / herní nick nebo e-mailovou adresu, abychom vás mohli kontaktovat.');
        document.getElementById('sp_nick').focus();
        return;
      }}

      if(!message) {{
        showSupportStatus('warning', '<strong>Chybí popis:</strong> Podrobně popište váš dotaz nebo problém.');
        document.getElementById('sp_message').focus();
        return;
      }}

      if(replyPref === 'discord' && !contactDiscord && !contactEmail) {{
        showSupportStatus('warning', '<strong>Chybí Discord kontakt:</strong> Zadejte prosím své Discord jméno nebo ID pro zaslání odpovědi.');
        document.getElementById('sp_contact_discord').focus();
        return;
      }}
      if(replyPref === 'email' && !contactEmail && !contactDiscord) {{
        showSupportStatus('warning', '<strong>Chybí e-mail:</strong> Zadejte prosím svou e-mailovou adresu pro zaslání odpovědi.');
        document.getElementById('sp_contact_email').focus();
        return;
      }}

      btn.disabled = true;
      btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Odesílám...';
      showSupportStatus('warning', '<i class="fas fa-spinner fa-spin"></i> Odesílám hlášení administrátorům a nahrávám přílohy...');

      fetch('/api/submit_feedback', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{
          nick: nick,
          reply_pref: replyPref,
          contact_discord: contactDiscord,
          contact_email: contactEmail,
          contact: replyPref === 'discord' ? (contactDiscord || contactEmail) : (contactEmail || contactDiscord),
          discord_id: contactDiscord,
          type: type,
          message: message,
          image_url: imageUrl
        }})
      }})
      .then(r => r.json())
      .then(data => {{
        btn.disabled = false;
        btn.innerHTML = '<i class="fas fa-paper-plane"></i> Odeslat hlášení administrátorům';
        if(data.status === 'success') {{
          showSupportStatus('success', '<strong>Hlášení bylo úspěšně odesláno!</strong> Administrátoři obdrželi vaši zprávu v dashboardu a odpoví vám vybraným kanálem.');
          document.getElementById('sp_message').value = '';
          clearSupportImage();
        }} else {{
          showSupportStatus('error', '<strong>Chyba:</strong> ' + (data.message || 'Nepodařilo se zprávu odeslat. Zkuste to prosím za chvíli.'));
        }}
      }})
      .catch(err => {{
        btn.disabled = false;
        btn.innerHTML = '<i class="fas fa-paper-plane"></i> Odeslat hlášení administrátorům';
        showSupportStatus('error', '<strong>Chyba spojení se serverem.</strong> Zkontrolujte připojení a zkuste to prosím znovu.');
      }});
    }}
    </script>
    """
    return render_public(html_content)


def format_prague_time(iso_str):
    if not iso_str: return ""
    try:
        iso_str_clean = iso_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_str_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo('UTC'))
        dt = dt.astimezone(ZoneInfo('Europe/Prague'))
        return dt.strftime('%H:%M')
    except Exception as e:
        p = iso_str.split('T')
        if len(p) > 1: return p[1][:5]
        return iso_str

def format_relative_time_cz(iso_str, mode="left"):
    if not iso_str: return ""
    try:
        s = str(iso_str).strip().replace("Z", "")
        m = re.match(r'(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?', s)
        if m:
            day, mon, yr, hr, mn, sc = m.groups()
            dt = datetime(int(yr), int(mon), int(day), int(hr), int(mn), int(sc or 0))
        else:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is not None:
                dt = dt.astimezone(ZoneInfo('Europe/Prague')).replace(tzinfo=None)
        if not dt: return ""
        now = datetime.now(ZoneInfo('Europe/Prague')).replace(tzinfo=None)
        diff_sec = (now - dt).total_seconds()
        if diff_sec < 0:
            return "právě teď" if mode != "standing" else "právě přijel"
        diff_min = int(diff_sec // 60)
        if diff_min < 1:
            return "před chvílí" if mode != "standing" else "právě přijel"
        if diff_min < 60:
            prefix = "stojí " if mode == "standing" else "před "
            return f"{prefix}{diff_min} min"
        diff_hr = diff_min // 60
        rem_min = diff_min % 60
        if diff_hr < 24:
            prefix = "stojí " if mode == "standing" else "před "
            if rem_min > 0:
                return f"{prefix}{diff_hr} hod {rem_min} min"
            return f"{prefix}{diff_hr} hod"
        diff_days = diff_hr // 24
        prefix = "stojí " if mode == "standing" else "před "
        return f"{prefix}{diff_days} d"
    except Exception:
        return ""

async def update_depot_discord_messages():
    channel = None
    for guild in bot.guilds:
        channel = discord.utils.find(lambda c: any(k in c.name.lower() for k in ["vozov", "depo", "garaz", "garáž", "odstav"]), guild.text_channels)
        if channel: break
        
    if not channel: 
        print("[DEPOT DISCORD] Nenalezen kanal obsahujici 'vozov', 'depo' nebo 'garaz'", flush=True)
        return
        
    db = get_db()
    if not db: 
        print("[DEPOT DISCORD] Databaze neni dostupna", flush=True)
        return

    zones_map = {}
    from interaktivnimapa import DEPOT_ZONES
    for z in (DEPOT_ZONES or []):
        if z.get("name"):
            zones_map[z["name"]] = z

    try:
        res_z = db.table("depot_zones").select("*").execute()
        for z in (res_z.data or []):
            if z.get("name"):
                zones_map[z["name"]] = z
    except Exception as e_z:
        print(f"[DEPOT DISCORD] Nelze nacist depot_zones z DB: {e_z}", flush=True)

    zones = list(zones_map.values())
    if not zones:
        print("[DEPOT DISCORD] Zadne vozovny v pameti ani v databazi", flush=True)
        return

    # Nacti historii kanalu jednou pro vsechny vozovny (setri Discord API rate limit)
    try:
        history = [m async for m in channel.history(limit=100)]
    except Exception as e_hist:
        print(f"[DEPOT DISCORD] Nelze nacist historii kanalu {channel.name}: {e_hist}", flush=True)
        history = []

    # 1. Z paměti DEPOT_ACTIVE_SESSIONS načteme aktuálně parkující vozy (0 cloudových dotazů, 0ms latence)
    batch_records_by_depot = {}
    try:
        from interaktivnimapa import DEPOT_ACTIVE_SESSIONS, resolve_depot_name
        seen_sess_objs = set()
        for sess in list(DEPOT_ACTIVE_SESSIONS.values()):
            if id(sess) in seen_sess_objs:
                continue
            seen_sess_objs.add(id(sess))
            dname = resolve_depot_name(sess.get("depot_name") or "")
            if dname:
                batch_records_by_depot.setdefault(dname, []).append({
                    "id": sess.get("id"),
                    "depot_name": dname,
                    "spz": sess.get("spz"),
                    "bus_id": sess.get("bus_id"),
                    "arrived_at": sess.get("arrived_at"),
                    "left_at": None
                })
    except Exception:
        pass

    # 2. Z lokální SQLite databáze načteme nedávné odjezdy i historii (0 cloudových dotazů)
    try:
        from local_db import local_depot_history_get
        loc_rows = local_depot_history_get(limit=300)
        for r in (loc_rows or []):
            dname = r.get("depot_name")
            if dname:
                existing_list = batch_records_by_depot.setdefault(dname, [])
                if len(existing_list) < 50:
                    existing_list.append(r)
    except Exception:
        pass

    # 3. Pouze pokud je paměť i lokální DB zcela prázdná, a D1 není blokováno čtení, zkusíme D1
    if not batch_records_by_depot:
        try:
            from cloudflare_d1 import get_d1_client as _get_d1
            _d1 = _get_d1()
            if not _d1.is_read_blocked():
                d1_rows = _d1.execute(
                    "SELECT * FROM depot_history ORDER BY arrived_at DESC LIMIT 220"
                )
                for r in (d1_rows or []):
                    bid_v = str(r.get("bus_id") or "")
                    spz_v = str(r.get("spz") or "")
                    if bid_v.startswith("SYSTEM_") or spz_v == "BACKUP":
                        continue
                    dname = r.get("depot_name")
                    if dname:
                        batch_records_by_depot.setdefault(dname, []).append(r)
        except Exception:
            pass

    for zone in zones:
        depot_name = zone.get("name")
        if not depot_name:
            continue
        
        color_val = 0xf59e0b
        c_hex = zone.get("color")
        if c_hex and isinstance(c_hex, str) and c_hex.startswith("#") and len(c_hex) == 7:
            try:
                color_val = int(c_hex[1:], 16)
            except Exception:
                pass

        # Rychly vyber ze zcacheovane pameti pro tuto vozovnu
        all_records = list(batch_records_by_depot.get(depot_name, []))
        if not all_records:
            for k, recs in batch_records_by_depot.items():
                if depot_name in k or k in depot_name:
                    all_records.extend(recs)
                    break

        # Přísná deduplikace: 1 zástupce na vozidlo (žádná duplicita na Discordu)
        active_map = {}
        recent_map = {}

        for r in all_records:
            s_raw = r.get("spz") or ""
            b_raw = str(r.get("bus_id") or "")
            clean_s = s_raw.replace(" ", "").upper()
            canon_k = clean_s or b_raw
            if not canon_k:
                continue
            is_active = not r.get("left_at")
            if is_active:
                if canon_k not in active_map:
                    active_map[canon_k] = r
            else:
                if canon_k not in recent_map and canon_k not in active_map:
                    recent_map[canon_k] = r

        try:
            from interaktivnimapa import DEPOT_ACTIVE_SESSIONS
            for sk, sv in list(DEPOT_ACTIVE_SESSIONS.items()):
                if sv.get("depot_name") == depot_name:
                    s_raw = sv.get("spz") or sk
                    b_raw = str(sv.get("bus_id") or "")
                    clean_s = str(s_raw).replace(" ", "").upper()
                    canon_k = clean_s if not clean_s.startswith("[ID:") else b_raw
                    if canon_k and canon_k not in active_map:
                        active_map[canon_k] = {
                            "spz": s_raw,
                            "arrived_at": sv.get("arrived_at"),
                            "left_at": None,
                            "bus_id": b_raw
                        }
        except Exception:
            pass

        active = list(active_map.values())
        recent = list(recent_map.values())[:5]
        
        embed = discord.Embed(title=f"🅿️ Vozovna: {depot_name}", color=color_val)
        
        if active:
            lines_act = []
            for a in active:
                spz = a.get("spz", "Neznámá")
                arr_raw = a.get("arrived_at", "")
                arr = format_prague_time(arr_raw) if arr_raw else ""
                rel = format_relative_time_cz(arr_raw, mode="standing")
                rel_str = f" *({rel})*" if rel else ""
                lines_act.append(f"**{spz}** - Přijel: `{arr}`{rel_str}\n")
            
            chunk = ""
            chunk_idx = 1
            for l in lines_act:
                if len(chunk) + len(l) > 1000:
                    fname = f"🟢 Aktuálně parkuje ({len(active)})" if chunk_idx == 1 else f"🟢 Aktuálně parkuje (pokračování {chunk_idx})"
                    embed.add_field(name=fname, value=chunk.strip(), inline=False)
                    chunk = l
                    chunk_idx += 1
                else:
                    chunk += l
            if chunk:
                fname = f"🟢 Aktuálně parkuje ({len(active)})" if chunk_idx == 1 else f"🟢 Aktuálně parkuje (pokračování {chunk_idx})"
                embed.add_field(name=fname, value=chunk.strip(), inline=False)
        else:
            embed.add_field(name="🟢 Aktuálně parkuje (0)", value="*Prázdno*", inline=False)
        
        if recent:
            lines_rec = []
            for r in recent:
                spz = r.get("spz", "Neznámá")
                left_raw = r.get("left_at", "")
                left = format_prague_time(left_raw) if left_raw else ""
                rel = format_relative_time_cz(left_raw, mode="left")
                rel_str = f" *({rel})*" if rel else ""
                lines_rec.append(f"**{spz}** - Odjel: `{left}`{rel_str}\n")
            
            chunk_r = ""
            rec_idx = 1
            for l in lines_rec:
                if len(chunk_r) + len(l) > 1000:
                    fname = "🔴 Nedávné odjezdy" if rec_idx == 1 else f"🔴 Nedávné odjezdy (pokračování {rec_idx})"
                    embed.add_field(name=fname, value=chunk_r.strip(), inline=False)
                    chunk_r = l
                    rec_idx += 1
                else:
                    chunk_r += l
            if chunk_r:
                fname = "🔴 Nedávné odjezdy" if rec_idx == 1 else f"🔴 Nedávné odjezdy (pokračování {rec_idx})"
                embed.add_field(name=fname, value=chunk_r.strip(), inline=False)
        else:
            embed.add_field(name="🔴 Nedávné odjezdy", value="*Žádné nedávné odjezdy*", inline=False)

        embed.set_footer(text=f"Automaticky aktualizováno • {get_prague_time().strftime('%d.%m.%Y %H:%M:%S')}")
        
        target_msg = None
        for m in history:
            if m.author == bot.user and m.embeds and m.embeds[0].title == f"🅿️ Vozovna: {depot_name}":
                target_msg = m
                break
                
        try:
            if target_msg:
                try:
                    await target_msg.edit(embed=embed)
                    print(f"[DEPOT DISCORD] Aktualizovana zprava pro: {depot_name}", flush=True)
                except discord.HTTPException as he:
                    if he.code == 30046 or "Maximum number of edits" in str(he):
                        await target_msg.delete()
                        sent = await channel.send(embed=embed)
                        history.append(sent)
                        print(f"[DEPOT DISCORD] Zprava pro {depot_name} smazana a odeslana nova (limit editaci)", flush=True)
                    else:
                        raise he
            else:
                sent = await channel.send(embed=embed)
                history.append(sent)
                print(f"[DEPOT DISCORD] Odeslana nova zprava pro: {depot_name}", flush=True)
            
            await asyncio.sleep(0.5)  # setri Discord rate limits
        except Exception as e:
            print(f"[DEPOT DISCORD] Chyba pri odesilani/editaci zpravy pro {depot_name}: {e}", flush=True)

    try:
        import gc
        gc.collect()
    except Exception:
        pass

@tasks.loop(minutes=5)
async def keepalive_ping():
    try:
        url = "https://datacorebot.koyeb.app/api/keepalive"
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        await asyncio.to_thread(urllib.request.urlopen, req, timeout=10)
        import gc
        gc.collect()
    except: pass

def _build_daily_report():
    """Sestaví denní report z reálných dat (D1 telemetrie, HTTP čítač, živé relace hráčů)."""
    import daily_report_v2
    live = {}
    try:
        data = _STATS_SUMMARY_CACHE.get("data")
        if not data:
            with app.test_request_context('/api/stats/summary'):
                api_stats_summary()
            data = _STATS_SUMMARY_CACHE.get("data")
        if data:
            live = dict(data.get("today") or {})
    except Exception as e_live:
        print(f"[DAILY REPORT] live data err: {e_live}", flush=True)
    try:
        daily_report_v2.REQ.save()
    except Exception:
        pass
    return daily_report_v2.generate_daily_report(live)

def _online_sampler_loop():
    """Každou minutu zaznamená počet online hráčů (pro „špičku online“ v reportu) a uloží stav čítače."""
    import daily_report_v2
    while True:
        try:
            now = time.time()
            with _LIVE_LOCK:
                n = len([1 for t in _LAST_SEEN.values() if now - t <= 150])
            daily_report_v2.REQ.sample_online(n)
            daily_report_v2.REQ.save()
        except Exception:
            pass
        time.sleep(60)

threading.Thread(target=_online_sampler_loop, daemon=True, name="online-sampler").start()


# ===================== OPRAVA IDENTIT (nicky / app_id) =====================
def _identity_load_users():
    db = get_db()
    rows = []
    try:
        rows = db.table("users").select("id, discord_id, email, app_id, nick").execute().data or []
    except Exception as e:
        print(f"[IDENTITY] načtení uživatelů selhalo: {e}", flush=True)
    return rows

def _identity_audit(fix_nicks=False):
    """Najde zástupné nicky ('Neznámý', samotné ID…) a duplicitní/špatně zařazená app_id.
    fix_nicks=True doplní skutečné jméno z Discordu / e-mailu. app_id se NEMĚNÍ automaticky (jen hlásí)."""
    users = _identity_load_users()
    db = get_db()
    fixed, bad_nick, by_aid, wrong_range = [], [], {}, []
    for u in users:
        did = str(u.get("discord_id") or "").strip()
        nick = str(u.get("nick") or "").strip()
        is_bad = (not nick) or nick.lower() in _GENERIC_NICKS or nick.isdigit() or (did and nick == did)
        if is_bad:
            new = _best_nick(u)
            bad_nick.append({"id": u.get("id"), "old": nick, "new": new})
            if fix_nicks and db and u.get("id") is not None and not new.startswith("Hráč") and new != nick:
                try:
                    db.table("users").update({"nick": new}).eq("id", u["id"]).execute()
                    fixed.append({"id": u.get("id"), "old": nick, "new": new})
                except Exception as e:
                    print(f"[IDENTITY] zápis nicku selhal: {e}", flush=True)
        aid = str(u.get("app_id") or "").strip()
        if aid and aid != "None":
            by_aid.setdefault(aid, []).append(u.get("id"))
            try:
                a = int(aid)
                if (did.isdigit() and not (1000 < a < 2000)) or (not did.isdigit() and not (2000 < a < 3000)):
                    wrong_range.append({"id": u.get("id"), "app_id": a, "has_discord": did.isdigit()})
            except Exception:
                pass
    dups = {k: v for k, v in by_aid.items() if len(v) > 1}
    return {"users": len(users), "bad_nicks": len(bad_nick), "bad_nick_samples": bad_nick[:30], "fixed_nicks": fixed,
            "duplicate_app_ids": dups, "app_id_wrong_range": wrong_range[:50]}

def _identity_repair_loop():
    time.sleep(240)
    while True:
        try:
            if bot is not None and bot.is_ready():
                r = _identity_audit(fix_nicks=True)
                if r["fixed_nicks"] or r["duplicate_app_ids"]:
                    print(f"[IDENTITY] opraveno nicků: {len(r['fixed_nicks'])}, duplicitní app_id: {len(r['duplicate_app_ids'])}", flush=True)
        except Exception as e:
            print(f"[IDENTITY] smyčka: {e}", flush=True)
        time.sleep(3 * 3600)

@app.route('/api/admin/identity_audit')
@require_dash_level('superadmin')
def api_identity_audit():
    return jsonify(_identity_audit(fix_nicks=(request.args.get("fix") == "1")))

try:
    threading.Thread(target=_identity_repair_loop, daemon=True, name="identity-repair").start()
except Exception:
    pass

_LAST_DAILY_REPORT_DATE = None

@tasks.loop(minutes=1)
async def check_daily_report_schedule():
    """Každý den ve 23:59 odesílá denní AI report celého systému do logu."""
    global _LAST_DAILY_REPORT_DATE
    try:
        now_prague = get_prague_time()
        today_str = now_prague.strftime("%Y-%m-%d")
        # Spustime spolehlive v rozmezi 23:50 az 23:59 v timezone Europe/Prague
        if now_prague.hour == 23 and now_prague.minute >= 50 and _LAST_DAILY_REPORT_DATE != today_str:
            _LAST_DAILY_REPORT_DATE = today_str
            rep = _build_daily_report()
            em_data = rep.get("embed")
            
            if em_data:
                em = discord.Embed(
                    title=em_data.get("title", "📊 Denní Systémový Report"),
                    description=em_data.get("description", ""),
                    color=em_data.get("color", 0x10b981),
                    timestamp=now_prague
                )
                for f in em_data.get("fields", []):
                    em.add_field(name=f["name"], value=f["value"], inline=f.get("inline", False))
                if em_data.get("footer"):
                    em.set_footer(text=em_data["footer"].get("text", "DataCoreBot"))
                
                for guild in bot.guilds:
                    channel = discord.utils.get(guild.channels, name="🖥️・datacore-logs")
                    if channel:
                        try:
                            await channel.send(embed=em)
                            break
                        except Exception as e:
                            print(f"[DAILY REPORT] Chyba pri odesilani do Discord kanalu: {e}", flush=True)

            try:
                from interaktivnimapa import sys_log
                sys_log(f"REPORT DENNÍ: Celková spolehlivost {rep['health']['overall_pct']}% | AI: {rep['ai_summary']}")
            except Exception:
                pass

            try:
                print(rep.get("text_log", ""), flush=True)
            except Exception:
                pass
    except Exception as e:
        print(f"[DAILY REPORT ERROR] {e}", flush=True)

@bot.event
async def on_ready():
    await _trigger_status_update()
    print(f'[OK] Discord bot připraven: {bot.user}', flush=True)
    
    commit_msg = os.environ.get("KOYEB_APP_NAME", "Neznámý build")
    try:
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.get("https://api.github.com/repos/marek-1cz/DataCoreBot/commits/main") as r:
                if r.status == 200:
                    data = await r.json()
                    commit_msg = data.get("commit", {}).get("message", "Neznámý build").split("\n")[0]
    except Exception:
        pass
        
    start_msg = f"**BUILD:** {commit_msg}\nBot byl úspěšně restartován a běží."
    send_log("🔄 Systém Online", start_msg, 0x10b981)

    try:
        from cloudflare_d1 import get_d1_client
        get_d1_client().budget.check_initial_cb_alert()
    except Exception as e_d1_cb:
        print(f"[D1 ON_READY CHECK ERR] {e_d1_cb}", flush=True)
    
    # DM Notifikace uživatelům se zapnutým !aktualizace / !aktulizace
    async def send_startup_dms():
        try:
            db = get_db()
            if db:
                try:
                    if hasattr(db, "execute_raw"):
                        db.execute_raw("CREATE TABLE IF NOT EXISTS bot_settings (id INTEGER PRIMARY KEY AUTOINCREMENT, discord_id TEXT UNIQUE, dm_updates BOOLEAN DEFAULT 0, updated_at TEXT);")
                except Exception:
                    pass
                # Načteme všechny záznamy z bot_settings a zkontrolujeme dm_updates flexibilně
                res = db.table("bot_settings").select("discord_id, dm_updates").execute()
                notified_count = 0
                for row in (res.data or []):
                    dm_flag = row.get("dm_updates")
                    # Přijímáme boolean True, integer 1 i textové reprezentace
                    if dm_flag in (True, 1, "1", "true", "True", "t"):
                        raw_id = row.get("discord_id")
                        if not raw_id:
                            continue
                        try:
                            uid = int(raw_id)
                            user = bot.get_user(uid) or await bot.fetch_user(uid)
                            if user:
                                now = get_prague_time().strftime("%H:%M")
                                embed = discord.Embed(
                                    title="🔄 Systém Online – Nový Build",
                                    description=f"**BUILD:** `{commit_msg}`\n\nBot byl úspěšně restartován a běží.\nČas startu: **{now}**",
                                    color=0x10b981
                                )
                                embed.set_footer(text="DataCoreBot • Automatická build notifikace")
                                await user.send(embed=embed)
                                notified_count += 1
                                print(f"[STARTUP DM] Zpráva o novém buildu úspěšně odeslána uživateli {user} (ID: {uid})", flush=True)
                        except discord.Forbidden:
                            print(f"[STARTUP DM] Uživatel {raw_id} má zablokované přímé zprávy (DM) od bota.", flush=True)
                        except Exception as e_user:
                            print(f"[STARTUP DM] Selhalo odeslání pro ID {raw_id}: {e_user}", flush=True)
                print(f"[STARTUP DM] Celkem rozesláno {notified_count} DM notifikací o novém buildu.", flush=True)
        except Exception as e:
            print(f"[STARTUP DM CHYBA] Chyba při posílání DM start zpráv: {e}", flush=True)
        
    bot.loop.create_task(send_startup_dms())
    try: bot.add_view(DynamicDownloadView())
    except: pass
    try: bot.add_view(AppAuthView())
    except: pass
    try: bot.add_view(DashboardAuthView())
    except: pass
    try: bot.add_view(LauncherInstallView())
    except: pass
    try:
        for guild in bot.guilds:
            try:
                inv_list = await guild.invites()
                bot.invites_cache[guild.id] = {inv.code: (inv.uses or 0) for inv in inv_list}
            except Exception: pass
    except: pass
    trigger_setup_messages_update()
    if not keepalive_ping.is_running(): keepalive_ping.start()
    if not check_depot_queue.is_running(): check_depot_queue.start()
    if not check_notification_queue.is_running(): check_notification_queue.start()
    if not check_daily_report_schedule.is_running(): check_daily_report_schedule.start()

    import asyncio
    async def initial_depot_update():
        for _ in range(15):
            if DEPOT_ZONES: break
            await asyncio.sleep(1)
        try: await update_depot_discord_messages()
        except Exception as e: print(f"Chyba pri initial depot update: {e}", flush=True)
    
    bot.loop.create_task(initial_depot_update())

@bot.event
async def on_message(message):
    if message.author.bot: return
    if not message.guild:
        for guild in bot.guilds:
            channel = discord.utils.find(lambda c: "bot-dm" in c.name.lower(), guild.text_channels)
            if channel:
                embed = discord.Embed(title="📩 Nová zpráva do DM bota", description=message.content or "*[Žádný text]*", color=0xa855f7)
                embed.set_author(name=f"{message.author.display_name} (@{message.author.name})", icon_url=message.author.display_avatar.url)
                embed.set_footer(text=f"ID: {message.author.id}")
                try: await channel.send(embed=embed)
                except: pass
                break
    await bot.process_commands(message)

@bot.command(name="debugvozovna")
@check_web_sa()
async def cmd_debugvozovna(ctx):
    try:
        await ctx.send("Spouštím diagnostiku vozoven...")
        
        channel = discord.utils.find(lambda c: any(k in c.name.lower() for k in ["vozov", "depo", "garaz", "garáž", "odstav"]), ctx.guild.text_channels)
        if not channel:
            all_chans = [c.name for c in ctx.guild.text_channels]
            await ctx.send(f"❌ Nenalezen žádný textový kanál odpovídající vozovnám/depům. Dostupné kanály: {', '.join(all_chans[:15])}")
            return
        await ctx.send(f"✅ Nalezen kanál: {channel.mention} (ID: `{channel.id}`)")
        
        db = get_db()
        if not db:
            await ctx.send("❌ Připojení k databázi selhalo.")
            return
        await ctx.send("✅ Připojení k DB v pořádku.")
        
        from interaktivnimapa import DEPOT_ZONES
        zones = list(DEPOT_ZONES)
        if not zones:
            res_z = db.table("depot_zones").select("*").execute()
            zones = res_z.data or []
        await ctx.send(f"✅ Nalezeno {len(zones)} vozoven: {', '.join(z.get('name', 'Neznámá') for z in zones)}")
        
        await ctx.send(f"Testuji práva kanálu {channel.mention}...")
        try:
            history = [m async for m in channel.history(limit=5)]
            await ctx.send(f"✅ Čtení historie funguje (nalezeno {len(history)} zpráv).")
        except Exception as e:
            await ctx.send(f"❌ Chyba čtení historie kanálu (chybí právo Číst historii zpráv?): {e}")
            return
            
        await ctx.send("Volám hlavní funkci update_depot_discord_messages()...")
        await update_depot_discord_messages()
        await ctx.send("✅ Hlavní funkce proběhla bez pádu.")
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        await ctx.send(f"❌ Neočekávaná chyba při diagnostice: {e}")

bot.remove_command("help")

@bot.event
async def on_invite_create(invite):
    try:
        g_id = invite.guild.id
        if g_id not in bot.invites_cache:
            bot.invites_cache[g_id] = {}
        bot.invites_cache[g_id][invite.code] = invite.uses or 0
    except Exception:
        pass

@bot.event
async def on_invite_delete(invite):
    try:
        g_id = invite.guild.id
        if g_id in bot.invites_cache and invite.code in bot.invites_cache[g_id]:
            del bot.invites_cache[g_id][invite.code]
    except Exception:
        pass

@bot.event
async def on_member_join(member):
    invite_source = "Neznámý (přímé připojení, integrace nebo chybějící oprávnění bota)"
    inviter_str = None
    uses_count_str = None

    try:
        cached_map = bot.invites_cache.get(member.guild.id, {})
        current_invites = await member.guild.invites()
        new_map = {}
        matched_invite = None

        for inv in current_invites:
            new_map[inv.code] = inv.uses or 0
            old_uses = cached_map.get(inv.code, 0)
            if (inv.uses or 0) > old_uses and not matched_invite:
                matched_invite = inv

        bot.invites_cache[member.guild.id] = new_map

        if matched_invite:
            code = matched_invite.code
            uses = matched_invite.uses or 0
            max_u = f" / {matched_invite.max_uses}" if matched_invite.max_uses else ""
            uses_count_str = f"{uses}{max_u}×"
            
            if matched_invite.inviter:
                inviter_str = f"{matched_invite.inviter.mention} (`{matched_invite.inviter.name}`)"
            
            if code in ["vmTagbC9mF", "idpk"]:
                invite_source = f"[`discord.gg/{code}`](https://discord.gg/{code}) *(🌐 Oficiální web / mapa)*"
            else:
                invite_source = f"[`discord.gg/{code}`](https://discord.gg/{code}) *(odkaz pro fóra / sdílení)*"
        elif member.guild.vanity_url_code:
            invite_source = f"`discord.gg/{member.guild.vanity_url_code}` *(Vanity URL)*"
    except Exception as e:
        print(f"[on_member_join invite tracking error] {e}", flush=True)

    desc_lines = [
        f"**Uživatel:** {member.mention} (`{member.name}`)",
        f"**ID uživatele:** `{member.id}`",
        f"**Odkud přišel (pozvánka):** {invite_source}"
    ]
    if inviter_str:
        desc_lines.append(f"**Pozvánku vytvořil:** {inviter_str}")
    if uses_count_str:
        desc_lines.append(f"**Počet použití pozvánky:** {uses_count_str}")
    desc_lines.append(f"**Datum a čas:** {get_prague_time().strftime('%d.%m.%Y %H:%M')}")

    await async_send_log("👋 Nový člen na Discord serveru", "\n".join(desc_lines), color=0x10b981)

def _discord_roles_to_internal(roles):
    """Převede seznam Discord rolí na interní roli (SA/DEV/BT/User). Pouze role, které systém spravuje."""
    role_names = [r.name.lower() for r in roles]
    if any(any(k in r for k in ["web-sa", "superadmin", "server manager"]) or r == "sa" or r == "sm" for r in role_names):
        return "SA"
    if any(any(k in r for k in ["web-dev", "developer", "vývojář", "vyvojar"]) or r == "dev" for r in role_names):
        return "DEV"
    if any(any(k in r for k in ["beta", "bt", "web-bt", "podporovatel"]) for r in role_names):
        return "BT"
    return "User"

# Ochrana proti „mizení rolí“: po ruční úpravě v dashboardu ignorujeme události, které
# vyvolá samotná synchronizace rolí na Discordu (jinak by přepsaly právě nastavenou roli).
_ROLE_EDIT_GUARD = {}

def _mark_role_edit(discord_id):
    try:
        _ROLE_EDIT_GUARD[str(discord_id)] = time.time()
    except Exception:
        pass

@bot.event
async def on_member_update(before, after):
    try:
        if before.roles == after.roles:
            return
        d_id = str(after.id)
        # 1) Událost vyvolaná naší vlastní synchronizací z dashboardu – ignorovat
        if time.time() - _ROLE_EDIT_GUARD.get(d_id, 0) < 90:
            return
        # 2) Změnila se nějaká nesouvisející role (barva, booster, ...) – interní roli neměnit
        old_internal = _discord_roles_to_internal(before.roles)
        new_role = _discord_roles_to_internal(after.roles)
        if old_internal == new_role:
            return
        _AUTH_CACHE[d_id] = (time.time(), new_role, False)
        _sync_user_role_to_storage(d_id, new_role)
        print(f"[ROLE EVENT SYNC] Role pro {after.name} ({d_id}) změněna {old_internal} -> '{new_role}'", flush=True)
    except Exception as e:
        print(f"[on_member_update error] {e}", flush=True)

@bot.event
async def on_command_error(ctx, error):
    import traceback
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"{ctx.author.mention} ❌ **Špatný formát nebo chybějící parametr!** Zadej `!help` pro formát příkazu `{ctx.command.name if ctx.command else ''}`.", delete_after=15)
    elif isinstance(error, (commands.MemberNotFound, commands.UserNotFound)):
        await ctx.send(f"{ctx.author.mention} ❌ **Cíl nenalezen!** Zkontroluj zadané ID nebo označení uživatele.", delete_after=15)
    elif isinstance(error, commands.CommandNotFound):
        await ctx.send(f"❌ **Tento příkaz neexistuje.** Zadej `!help` pro zobrazení seznamu příkazů.", delete_after=15)
    elif isinstance(error, (commands.CheckFailure, commands.MissingRole)):
        await ctx.send(f"{ctx.author.mention} ❌ **Nemáš oprávnění použít tento příkaz!**", delete_after=15)
    else:
        print(f"[DISCORD COMMAND ERROR] Příkaz {ctx.command} selhal: {error}", flush=True)
        traceback.print_exception(type(error), error, error.__traceback__)
        await ctx.send(f"❌ **Došlo k chybě při provádění příkazu:** `{error}`", delete_after=20)

@bot.command()
async def ping(ctx): await ctx.send(f"🏓 Pong! Odezva: **{round(bot.latency * 1000)}ms**.")

@bot.command()
async def help(ctx):
    embed = discord.Embed(title="🤖 Nápověda - Projekt OIS IDPK", color=0x38bdf8)
    embed.add_field(name="🌍 Veřejné", value="`!auth`, `!ping`, `!help`, `!register`, `!id`, `!notify list`, `!notify clear`", inline=False)
    embed.add_field(name="🛡️ Správa (SM)", value="`!info [ID]`, `!db [ID]`, `!ban`, `!unban`, `!delete`, `!perdelete`, `!dm @user`, `!dmhistory @uživatel`, `!message #channel`, `!website_block`, `!website_block_mapa`", inline=False)
    embed.add_field(name="⚙️ Administrace (web-sa)", value="`!setup_download`, `!download_setup`, `!sm @uživatel`, `!debugvozovna`, `!aktulizace`, `!dashadd [id] [role]`, `!dashremove [id]`", inline=False)
    await ctx.send(embed=embed)

@bot.command()
async def cmds(ctx):
    await help(ctx)

@bot.group(name="notify", invoke_without_command=True)
async def notify_group(ctx):
    await ctx.send("Použití: `!notify list [uživatel]` | `!notify add <SPZ/ID vozu> [popis]` | `!notify clear [uživatel]`", delete_after=15)

@notify_group.command(name="list")
async def notify_list(ctx, target_user: str = None):
    if target_user:
        is_admin = _has_admin_perms(ctx.author, ctx.guild)
        if not is_admin:
            await ctx.send("❌ K prohlížení notifikací ostatních musíš býít administrátor.")
            return
        target_discord_id = target_user.strip("<@!> ")
    else:
        target_discord_id = str(ctx.author.id)

    u = find_user_record(target_discord_id)
    search_keys = [str(target_discord_id), f"admin_direct_discord_{target_discord_id}"]
    if u:
        if u.get("id"): search_keys.append(str(u["id"]))
        if u.get("app_id"): search_keys.append(str(u["app_id"]))
        if u.get("discord_id"): search_keys.append(str(u["discord_id"]))

    all_notifs = []
    try:
        from local_db import local_bus_notifications_get_for_user
        all_notifs.extend(local_bus_notifications_get_for_user(search_keys, discord_id=target_discord_id))
    except Exception:
        pass

    db = get_db()
    if db:
        try:
            for k in search_keys:
                n_res = db.table("bus_notifications").select("*").eq("user_session", k).execute().data or []
                for nr in n_res:
                    if not any(str(x.get("id")) == str(nr.get("id")) for x in all_notifs):
                        all_notifs.append(nr)
        except Exception:
            pass

    active_notifs = [n for n in all_notifs if n.get("is_active")]
    if not active_notifs:
        await ctx.send(f"Uživatel {target_discord_id} nemá žádná aktivní upozornění.")
        return
        
    embed = discord.Embed(title=f"🔔 Aktivní upozornění ({len(active_notifs)})", description=f"Pro uživatele: <@{target_discord_id}>", color=0x38bdf8)
    for n in active_notifs:
        lbl = n.get("label") or n.get("identifier")
        active_str = "Aktivní ✅"
        t_dict = n.get("triggers") or {}
        if isinstance(t_dict, str):
            try: t_dict = json.loads(t_dict)
            except Exception: t_dict = {}
        if not isinstance(t_dict, dict): t_dict = {}
        t_list = []
        if t_dict.get("terminal"): t_list.append("Konečná")
        if t_dict.get("new_line"): t_list.append("Nová linka")
        if t_dict.get("depot_in"): t_list.append(f"Do vozovny ({t_dict['depot_in']})")
        if t_dict.get("depot_out"): t_list.append(f"Z vozovny ({t_dict['depot_out']})")
        if t_dict.get("trip_change"): t_list.append("Změna spoje")
        if t_dict.get("started_moving"): t_list.append("Rozjezd")
        if t_dict.get("stop_near"): t_list.append(f"Zastávka ({t_dict['stop_near']})")
        if t_dict.get("delay_threshold"): t_list.append(f"Zpoždění > {t_dict['delay_threshold']} min")
        t_str = ", ".join(t_list) or "Základní události"
        rule_short_id = str(n.get('id', ''))[:8]
        embed.add_field(name=f"ID: #{rule_short_id} | {lbl}", value=f"Typ: {n.get('identifier_type')} - Cíl: `{n.get('identifier')}` | {active_str}\nUdálosti: {t_str}", inline=False)
        
    await ctx.send(embed=embed)

@notify_group.command(name="clear")
async def notify_clear(ctx, target_user: str = None):
    if target_user:
        is_admin = _has_admin_perms(ctx.author, ctx.guild)
        if not is_admin:
            await ctx.send("❌ Ke smazání notifikací ostatních musíš býít administrátor.")
            return
        target_discord_id = target_user.strip("<@!> ")
    else:
        target_discord_id = str(ctx.author.id)
        
    u = find_user_record(target_discord_id)
    search_keys = [str(target_discord_id), f"admin_direct_discord_{target_discord_id}"]
    if u:
        if u.get("id"): search_keys.append(str(u["id"]))
        if u.get("app_id"): search_keys.append(str(u["app_id"]))
        if u.get("discord_id"): search_keys.append(str(u["discord_id"]))

    try:
        from local_db import local_bus_notifications_clear_for_user
        local_bus_notifications_clear_for_user(search_keys)
    except Exception:
        pass

    db = get_db()
    if db:
        try:
            for k in search_keys:
                db.table("bus_notifications").delete().eq("user_session", k).execute()
        except Exception:
            pass
    
    import interaktivnimapa
    interaktivnimapa._CACHED_NOTIF_RULES_TS = 0
    await ctx.send(f"✅ Všechna upozornění pro uživatele <@{target_discord_id}> byla smazána.")

@notify_group.command(name="add", aliases=["vytvorit"])
async def notify_add(ctx, target_val: str = None, *, label: str = ""):
    """Přidá nové upozornění na autobus přímo z Discordu (např. !notify add 170 nebo !notify add 8P29797)."""
    if not target_val:
        return await ctx.send("Použití: `!notify add <SPZ nebo ID vozu> [poznámka]` (např. `!notify add 170` nebo `!notify add 8P29797`)", delete_after=15)
    
    target_clean = target_val.strip().upper()
    user_id = str(ctx.author.id)
    u = find_user_record(user_id)
    user_session_val = str(u.get("app_id") or u.get("id") or user_id) if u else user_id
    
    from interaktivnimapa import GLOBAL_BUS_CACHE, safe_bus_cache_items
    id_type = "bus_id" if target_clean.isdigit() and len(target_clean) <= 4 else "spz"
    matched_bus = None
    if id_type == "bus_id":
        matched_bus = GLOBAL_BUS_CACHE.get(target_clean)
    else:
        for bid, bc in safe_bus_cache_items():
            if (bc.get("spz") or "").replace(" ", "").upper() == target_clean.replace(" ", ""):
                matched_bus = bc
                target_clean = bc.get("spz") or target_clean
                break

    full_label = label or (f"Sledování {target_clean}" if not matched_bus else f"{target_clean} (Linka: {matched_bus.get('linka', '?')})")
    triggers = {
        "terminal": True,
        "new_line": True,
        "depot_in": True,
        "depot_out": True,
        "started_moving": True,
        "delay_threshold": 5
    }

    from local_db import local_bus_notification_create
    local_bus_notification_create(
        user_session=user_session_val,
        identifier=target_clean,
        identifier_type=id_type,
        triggers=triggers,
        label=full_label,
        delivery_channels=["discord"],
        is_one_time=False,
        discord_id=user_id
    )

    import interaktivnimapa
    interaktivnimapa._CACHED_NOTIF_RULES_TS = 0

    embed = discord.Embed(title="🔔 Sledování vozu nastaveno", description=f"Upozornění pro uživatele {ctx.author.mention}", color=0x10b981)
    embed.add_field(name="Cíl (Vůz)", value=f"**`{target_clean}`** ({id_type.upper()})", inline=True)
    embed.add_field(name="Kanál", value="Discord DM", inline=True)
    embed.add_field(name="Události", value="Konečná, Nová linka, Příjezd/Odjezd z vozovny, Rozjezd, Zpoždění > 5 min", inline=False)
    await ctx.send(embed=embed)

@bot.command(name="sledovat")
async def cmd_sledovat(ctx, target_val: str = None, *, label: str = ""):
    """Zkratka pro !notify add."""
    await notify_add(ctx, target_val=target_val, label=label)

@bot.command()
@check_web_sa()
async def dashadd(ctx, target_id: str, role: str):
    role = role.lower()
    if role not in ["viewer", "admin", "superadmin", "sa", "dev", "bt", "user"]:
        await ctx.send("❌ Neplatná úroveň! Možnosti: viewer, admin, superadmin, sa, dev, bt, user")
        return
    r_str = "User"
    if role in ["superadmin", "sa"]: r_str = "SA"
    elif role in ["admin", "dev"]: r_str = "DEV"
    elif role in ["viewer", "bt"]: r_str = "BT"
    
    clean_id = _clean_discord_id(target_id, ctx)
    db = get_db()
    if db:
        res = db.table("users").update({"dashboard_access": True, "role": r_str}).eq("discord_id", clean_id).execute()
        if not res.data: await ctx.send(f"❌ Uživatel `{clean_id}` nebyl v databázi nalezen.")
        else: await ctx.send(f"✅ Dashboard přístup '{role}' udělen pro `{clean_id}`.")

@bot.command()
@check_web_sa()
async def dashremove(ctx, target_id: str):
    clean_id = _clean_discord_id(target_id, ctx)
    db = get_db()
    if db:
        res = db.table("users").update({"dashboard_access": False}).eq("discord_id", clean_id).execute()
        if not res.data: await ctx.send(f"❌ Uživatel `{clean_id}` nebyl v databázi nalezen.")
        else: await ctx.send(f"✅ Dashboard přístup odebrán pro `{clean_id}`.")


@bot.command(name="id")
async def cmd_id(ctx, *, user_arg: str = None):
    """Zobrazí Discord ID a App ID v databázi."""
    target_str = user_arg.strip() if user_arg else str(ctx.author.id)
    u = find_user_record(target_str)
    app_id_str = f"#{u.get('app_id')}" if (u and u.get('app_id')) else "Není v databázi"
    nick_str = f" ({u.get('nick')})" if (u and u.get('nick')) else ""
    if user_arg and (user_arg.startswith("<@") or user_arg.isdigit()):
        d_id = target_str.lstrip("<@!").rstrip(">").strip()
        await ctx.send(f"🆔 **Údaje uživatele <@{d_id}>{nick_str}:**\n• Discord ID: `{d_id}`\n• App ID v DB: **`{app_id_str}`**")
    else:
        await ctx.send(f"🆔 **Tvoje údaje{nick_str}:**\n• Discord ID: `{ctx.author.id}`\n• App ID v DB: **`{app_id_str}`**")

@bot.command()
async def auth(ctx):
    try: await ctx.message.delete()
    except: pass
    d_id = str(ctx.author.id)
    token = _AUTH_TOKEN_STATUS.get(d_id)
    db = get_db()
    if not token and db:
        try:
            u = db.table("users").select("login_token").eq("discord_id", d_id).execute().data
            if u and u[0].get('login_token'):
                token = u[0]['login_token']
        except Exception: pass
    if token and token not in ("rejected", "approved"):
        auth_tok = token if isinstance(token, str) and len(token) > 10 else str(uuid.uuid4())
        await ctx.send(f"🛡️ {ctx.author.mention}, potvrďte přihlášení do Launcheru:", view=AppAuthView(auth_tok, d_id, False), delete_after=90)
    else:
        msg = await ctx.send(f"❌ {ctx.author.mention} Nemáš žádný čekající požadavek na přihlášení.")
        await asyncio.sleep(6); await msg.delete()

@bot.command()
async def verze(ctx):
    db = get_db()
    if not db: return await ctx.send("❌ Databáze není dostupná.")
    versions = db.table("software_versions").select("*").order("id", desc=True).execute().data or []
    if not versions: return await ctx.send("Zatím nejsou dostupné žádné verze.")
    embed = discord.Embed(title="📦 Seznam verzí", color=0x38bdf8)
    for v in versions:
        status = "✅ Aktivní" if str(v.get('is_active', 'True')).lower() == 'true' else "❌ Zablokováno"
        embed.add_field(name=f"{v['version_name']} [{v.get('db_version', '')}]", value=f"Pro: `{v['target_role']}` | Stav: {status}", inline=False)
    await ctx.send(embed=embed)

def _clean_discord_id(val, ctx=None):
    if ctx and getattr(ctx.message, "mentions", None) and len(ctx.message.mentions) > 0:
        return str(ctx.message.mentions[0].id)
    if not val: return ""
    m = re.search(r'\b\d{16,21}\b', str(val))
    if m: return m.group(0)
    return str(val).strip().lstrip("<@!").lstrip("<@").rstrip(">").strip()

@bot.command(name="info")
async def info(ctx, *, target: str = None):
    """Vyhledá uživatele v databázi dle Discord ID, @zmínky, App ID (#1040, 1040) nebo DB ID a vždy zobrazí Discord jméno."""
    if not _has_admin_perms(ctx.author, ctx.guild):
        if target and str(ctx.author.id) not in target:
            return await ctx.send(f"❌ {ctx.author.mention}, prohlížet údaje ostatních uživatelů mohou pouze administrátoři.", delete_after=10)
        target = str(ctx.author.id)

    if not target:
        target = str(ctx.author.id)

    clean_target = target.strip("<@!> ")
    u = find_user_record(clean_target)

    discord_user = None
    target_did = None
    if u and str(u.get("discord_id") or "").isdigit():
        target_did = int(u.get("discord_id"))
    elif clean_target.isdigit():
        target_did = int(clean_target)

    if target_did:
        try:
            discord_user = bot.get_user(target_did) or await bot.fetch_user(target_did)
        except Exception:
            discord_user = None

    if not u and not discord_user:
        return await ctx.send(f"❌ Uživatel `{target}` nebyl nalezen v databázi ani na Discordu.")

    if not u and discord_user:
        tag = f"@{discord_user.name}" if not discord_user.discriminator or discord_user.discriminator == "0" else f"{discord_user.name}#{discord_user.discriminator}"
        embed = discord.Embed(
            title=f"👤 Discord profil: {discord_user.display_name}",
            description=f"Uživatel existuje na Discordu, ale **nemá zatím účet v databázi** (vytvoří se při stažení).",
            color=0x38bdf8
        )
        embed.set_thumbnail(url=discord_user.display_avatar.url)
        embed.add_field(name="Discord Jméno", value=f"**{discord_user.display_name}** ({tag})", inline=True)
        embed.add_field(name="Discord ID", value=f"`{discord_user.id}` (<@{discord_user.id}>)", inline=True)
        embed.add_field(name="Discord účet založen", value=discord_user.created_at.strftime("%d.%m.%Y %H:%M"), inline=True)
        embed.add_field(name="Stav v DB", value="⚠️ Neregistrován (bude vytvořen při stažení)", inline=True)
        return await ctx.send(embed=embed)

    nick = u.get("nick") or "Neznámý"
    app_id = f"#{u.get('app_id')}" if u.get("app_id") else "Nezadáno"
    discord_id = str(u.get("discord_id") or "Nezadáno")
    db_id = str(u.get("id") or "Nezadáno")
    role = str(u.get("role") or "User")
    is_banned = "Ano ⛔" if u.get("is_banned") else "Ne ✅"
    registered = u.get("registered_at") or "-"
    email = u.get("email") or "-"
    hwid = u.get("hwid") or "-"

    discord_info_str = f"`{discord_id}`"
    if discord_user:
        tag = f"@{discord_user.name}" if not discord_user.discriminator or discord_user.discriminator == "0" else f"{discord_user.name}#{discord_user.discriminator}"
        discord_info_str = f"**{discord_user.display_name}** ({tag})\n`{discord_id}` (<@{discord_id}>)"
        if nick in ["Neznámý", "None", "", discord_id]:
            nick = discord_user.display_name

    embed = discord.Embed(
        title=f"👤 Informace o uživateli: {nick}",
        color=0xef4444 if u.get("is_banned") else 0x38bdf8
    )
    if discord_user:
        embed.set_thumbnail(url=discord_user.display_avatar.url)
    embed.add_field(name="Přezdívka (Jméno)", value=f"**{nick}**", inline=True)
    embed.add_field(name="App ID", value=f"**`{app_id}`**", inline=True)
    embed.add_field(name="Discord", value=discord_info_str, inline=True)
    embed.add_field(name="Databázové ID", value=f"`{db_id}`", inline=True)
    embed.add_field(name="Role", value=f"`{role}`", inline=True)
    embed.add_field(name="BAN", value=is_banned, inline=True)
    if email != "-":
        embed.add_field(name="E-mail", value=f"`{email}`", inline=True)
    embed.add_field(name="Registrován", value=f"`{registered}`", inline=True)
    if hwid != "-":
        embed.add_field(name="HWID", value=f"`{hwid}`", inline=True)
    await ctx.send(embed=embed)

@bot.command(name="db", aliases=["userdb", "dbinfo"])
async def cmd_db(ctx, *, target: str = None):
    """
    Příkaz pro administrátory: Zjistí kompletní data o uživateli z databáze i Discordu.
    Použití: !db <ID, nick, app_id, discord_id, @zmínka>
    """
    if not _has_admin_perms(ctx.author, ctx.guild):
        return await ctx.send(f"❌ {ctx.author.mention}, příkaz `!db` mohou používat pouze administrátoři.", delete_after=10)

    if not target:
        return await ctx.send("Použití: `!db <ID, přezdívka, Discord ID, App ID, e-mail nebo @zmínka>`", delete_after=15)

    clean_target = target.strip("<@!> ")
    u = find_user_record(clean_target)

    if not u:
        low_t = clean_target.lower()
        for cand in _get_fallback_users():
            if _is_tombstoned_user(cand): continue
            c_nick = str(cand.get("nick") or "").lower()
            c_email = str(cand.get("email") or "").lower()
            c_did = str(cand.get("discord_id") or "")
            if low_t in c_nick or low_t in c_email or low_t == c_did:
                u = cand
                break

    discord_user = None
    target_did = None
    if u and str(u.get("discord_id") or "").isdigit():
        target_did = int(u.get("discord_id"))
    elif clean_target.isdigit():
        target_did = int(clean_target)

    if target_did:
        try:
            discord_user = bot.get_user(target_did) or await bot.fetch_user(target_did)
        except Exception:
            discord_user = None

    if not u and not discord_user:
        return await ctx.send(f"❌ Uživatel `{target}` nebyl v databázi ani na Discordu nalezen.")

    if not u and discord_user:
        tag = f"@{discord_user.name}" if not discord_user.discriminator or discord_user.discriminator == "0" else f"{discord_user.name}#{discord_user.discriminator}"
        embed = discord.Embed(
            title=f"🔍 DB Vyhledávání: {discord_user.display_name}",
            description=f"Uživatel existuje na Discordu, ale **nemá záznam v databázi** (není registrován / nestáhl aplikaci).",
            color=0xf59e0b
        )
        embed.set_thumbnail(url=discord_user.display_avatar.url)
        embed.add_field(name="Discord Účet", value=f"**{discord_user.display_name}** ({tag})\nID: `{discord_user.id}`", inline=False)
        embed.add_field(name="Založení Discord účtu", value=discord_user.created_at.strftime("%d.%m.%Y %H:%M:%S"), inline=True)
        embed.add_field(name="Stav", value="Neregistrován v DB", inline=True)
        return await ctx.send(embed=embed)

    nick = u.get("nick") or "Neznámý"
    app_id = f"#{u.get('app_id')}" if u.get("app_id") else "Nezadáno"
    discord_id = str(u.get("discord_id") or "Nezadáno")
    db_id = str(u.get("id") or "Nezadáno")
    role = str(u.get("role") or "User")
    is_banned = "Ano ⛔" if u.get("is_banned") else "Ne ✅"
    is_deleted = "Ano 🗑️" if u.get("is_deleted") else "Ne ✅"
    is_online = "🟢 Online" if u.get("is_online") else "⚪ Offline"
    registered = u.get("registered_at") or "-"
    last_active = u.get("last_active") or "-"
    email = u.get("email") or "-"
    hwid = u.get("hwid") or "-"
    ip_addr = u.get("ip_address") or "-"
    launches = u.get("launch_count", 0)
    total_time = u.get("total_time", 0)
    dash_access = "Ano 🔑" if u.get("dashboard_access") else "Ne"
    dash_level = u.get("dashboard_level") or "-"

    notif_count = 0
    try:
        from local_db import local_bus_notifications_get_for_user
        keys = [db_id, str(u.get("app_id")), discord_id]
        notifs = local_bus_notifications_get_for_user(keys, discord_id=discord_id)
        notif_count = len([n for n in notifs if n.get("is_active")])
    except Exception:
        pass

    discord_str = f"`{discord_id}`"
    if discord_user:
        tag = f"@{discord_user.name}" if not discord_user.discriminator or discord_user.discriminator == "0" else f"{discord_user.name}#{discord_user.discriminator}"
        discord_str = f"**{discord_user.display_name}** ({tag})\n`{discord_id}` (<@{discord_id}>)"
        if nick in ["Neznámý", "None", "", discord_id]:
            nick = discord_user.display_name

    embed = discord.Embed(
        title=f"🗄️ Kompletní DB profil: {nick}",
        color=0xef4444 if u.get("is_banned") else 0x10b981
    )
    if discord_user:
        embed.set_thumbnail(url=discord_user.display_avatar.url)

    embed.add_field(name="👤 Přezdívka (Nick)", value=f"**{nick}**", inline=True)
    embed.add_field(name="🆔 App ID", value=f"**`{app_id}`**", inline=True)
    embed.add_field(name="🗃️ Databázové ID", value=f"`{db_id}`", inline=True)

    embed.add_field(name="💬 Discord", value=discord_str, inline=True)
    embed.add_field(name="✉️ E-mail", value=f"`{email}`", inline=True)
    embed.add_field(name="🛡️ Role", value=f"`{role}`", inline=True)

    embed.add_field(name="⛔ BAN / Stav", value=f"{is_banned} | Smazán: {is_deleted}\n{is_online}", inline=True)
    embed.add_field(name="🔑 Dashboard Přístup", value=f"{dash_access} ({dash_level})", inline=True)
    embed.add_field(name="🔔 Aktivní Notifikace", value=f"**{notif_count}** pravidel", inline=True)

    embed.add_field(name="📅 Registrován", value=f"`{registered}`", inline=True)
    embed.add_field(name="⏱️ Poslední aktivita", value=f"`{last_active}`", inline=True)
    embed.add_field(name="🚀 Spuštění / Herní čas", value=f"{launches}x | {total_time} min ({round(total_time/60, 1)} hod)", inline=True)

    if hwid != "-":
        embed.add_field(name="💻 HWID", value=f"`{hwid}`", inline=True)
    if ip_addr != "-":
        embed.add_field(name="🌐 IP Adresa", value=f"`{ip_addr}`", inline=True)

    await ctx.send(embed=embed)

@bot.command()
@check_sm_role()
async def ban(ctx, discord_id: str):
    cleaned_id = _clean_discord_id(discord_id, ctx)
    if not cleaned_id: return await ctx.send("❌ Zadejte ID nebo označte uživatele.")
    db = get_db()
    if not db: return
    db.table("users").update({"is_banned": True, "dashboard_access": False}).eq("discord_id", cleaned_id).execute()
    await send_user_dm(cleaned_id, "🔨 Účet zablokován", "Váš přístup do aplikace byl zablokován.", 0xef4444)
    await ctx.send(f"🔨 Uživateli `{cleaned_id}` byl udělen BAN.")

@bot.command()
@check_sm_role()
async def unban(ctx, discord_id: str):
    cleaned_id = _clean_discord_id(discord_id, ctx)
    if not cleaned_id: return await ctx.send("❌ Zadejte ID nebo označte uživatele.")
    db = get_db()
    if not db: return
    db.table("users").update({"is_banned": False}).eq("discord_id", cleaned_id).execute()
    await send_user_dm(cleaned_id, "🕊️ Účet odblokován", "Váš přístup do aplikace byl obnoven.", 0x10b981)
    await ctx.send(f"🕊️ Uživateli `{cleaned_id}` byl zrušen BAN.")

@bot.command(name="dbtoggle", aliases=["toggleaccess"])
@check_sm_role()
async def db_cmd(ctx, discord_id: str):
    cleaned_id = _clean_discord_id(discord_id, ctx)
    if not cleaned_id: return await ctx.send("❌ Zadejte ID nebo označte uživatele.")
    db_conn = get_db()
    if not db_conn: return
    user_data = db_conn.table("users").select("dashboard_access").eq("discord_id", cleaned_id).execute().data
    if not user_data: return await ctx.send("❌ Uživatel nenalezen.")
    new_status = not user_data[0].get("dashboard_access", False)
    db_conn.table("users").update({"dashboard_access": new_status}).eq("discord_id", cleaned_id).execute()
    await ctx.send(f"⚙️ Přístup do DB pro ID `{cleaned_id}`: **{'POVOLEN ✅' if new_status else 'ODEBRÁN ❌'}**.")

@bot.command()
@check_sm_role()
async def delete(ctx, discord_id: str):
    cleaned_id = _clean_discord_id(discord_id, ctx)
    if not cleaned_id: return await ctx.send("❌ Zadejte ID nebo označte uživatele.")
    db = get_db()
    if not db: return
    now = get_prague_time().strftime("%d.%m.%Y %H:%M")
    db.table("users").update({"is_deleted": True, "deleted_at": now, "dashboard_access": False}).eq("discord_id", cleaned_id).execute()
    await ctx.send(f"☠️ Účet `{cleaned_id}` byl smazán.")

class PerDeleteConfirm(discord.ui.View):
    def __init__(self, target_id, author_id):
        super().__init__(timeout=60)
        self.target_id = target_id; self.author_id = author_id

    @discord.ui.button(label="Ano, trvale smazat", style=discord.ButtonStyle.danger, emoji="⚠️")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id: return await interaction.response.send_message("Toto není tvé tlačítko!", ephemeral=True)
        await interaction.response.defer()
        db = get_db()
        if db:
            db.table("users").delete().eq("discord_id", self.target_id).execute()
            await interaction.edit_original_response(content=f"✅ Účet `{self.target_id}` byl PERMANENTNĚ smazán.", view=None, embed=None)

    @discord.ui.button(label="Zrušit", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id: return await interaction.response.send_message("Toto není tvé tlačítko!", ephemeral=True)
        await interaction.response.edit_message(content="❌ Akce zrušena.", view=None, embed=None)

@bot.command()
@check_sm_role()
async def perdelete(ctx, discord_id: str):
    embed = discord.Embed(title="⚠️ Permanentní smazání", description=f"Opravdu smazat `{discord_id}` permanentně?", color=0xef4444)
    await ctx.send(embed=embed, view=PerDeleteConfirm(discord_id, ctx.author.id))

@bot.command()
async def register(ctx, target_id: str = None):
    db = get_db()
    if not db: return await ctx.send("❌ Databáze nedostupná.")
    if target_id:
        is_admin = discord.utils.get(ctx.author.roles, name="web-sa") or discord.utils.get(ctx.author.roles, name="SM") or ctx.author.guild_permissions.administrator
        if not is_admin: return await ctx.send(f"❌ {ctx.author.mention} Nemáš oprávnění.")
        discord_id = target_id
        target_member = ctx.guild.get_member(int(discord_id)) if discord_id.isdigit() else None
        nick = target_member.display_name if target_member else f"Uživatel {discord_id}"
    else:
        discord_id = str(ctx.author.id); nick = ctx.author.display_name; target_member = ctx.author
    now_str = get_prague_time().strftime("%d.%m.%Y %H:%M")
    check = db.table("users").select("*").eq("discord_id", discord_id).execute().data
    if check:
        if check[0].get('is_banned'): return await ctx.send("❌ Tento účet má BAN.")
        elif check[0].get('is_deleted'):
            highest = db.table("users").select("app_id").lt("app_id", 2000).order("app_id", desc=True).limit(1).execute().data
            new_app_id = int(highest[0]["app_id"]) + 1 if (highest and highest[0].get("app_id")) else 1001
            db.table("users").update({"app_id": new_app_id, "nick": nick, "is_deleted": False, "deleted_at": "", "registered_at": now_str}).eq("discord_id", discord_id).execute()
            await ctx.send(f"✅ Smazaný účet obnoven! Nové App ID: **#{new_app_id}**.")
        else: await ctx.send("ℹ️ Tento uživatel již je zaregistrován!")
    else:
        highest = db.table("users").select("app_id").lt("app_id", 2000).order("app_id", desc=True).limit(1).execute().data
        new_app_id = int(highest[0]["app_id"]) + 1 if (highest and highest[0].get("app_id")) else 1001
        db.table("users").insert({"app_id": new_app_id, "discord_id": discord_id, "nick": nick, "role": "User", "hwid": "", "ip_address": "", "is_banned": False, "is_deleted": False, "deleted_at": "", "dashboard_access": False, "login_token": "", "registered_at": now_str}).execute()
        await ctx.send(f"✅ Zaregistrován! App ID: **#{new_app_id}**.")

async def _resolve_discord_user(user_arg, ctx=None):
    if not user_arg and (not ctx or not getattr(ctx.message, "mentions", None)):
        return None
    # 1. Přímé označení (mention)
    if ctx and getattr(ctx.message, "mentions", None) and len(ctx.message.mentions) > 0:
        return ctx.message.mentions[0]
        
    user_str = str(user_arg).strip()
    
    # 2. Extrakce číselného Discord ID
    m_id = re.search(r'\b\d{16,21}\b', user_str)
    if m_id:
        try:
            uid = int(m_id.group(0))
            u = bot.get_user(uid) or await bot.fetch_user(uid)
            if u: return u
        except Exception:
            pass
            
    # 3. Vyčištění stringu
    clean_arg = user_str.lstrip("<@!").lstrip("<@").rstrip(">").strip()
    if clean_arg.isdigit():
        try:
            uid = int(clean_arg)
            u = bot.get_user(uid) or await bot.fetch_user(uid)
            if u: return u
        except Exception:
            pass
            
    # 4. Prohledání členů serveru
    if ctx and ctx.guild:
        mem = ctx.guild.get_member_named(clean_arg)
        if not mem:
            mem = discord.utils.find(
                lambda x: x.name.lower() == clean_arg.lower() 
                or (getattr(x, 'global_name', None) and x.global_name.lower() == clean_arg.lower())
                or x.display_name.lower() == clean_arg.lower(),
                ctx.guild.members
            )
        if mem:
            return mem
        try:
            query_res = await ctx.guild.query_members(clean_arg, limit=1)
            if query_res:
                return query_res[0]
        except Exception:
            pass
            
    # 5. Databáze users (podle nicku nebo emailu)
    try:
        db = get_db()
        if db:
            u_data = db.table("users").select("discord_id").ilike("nick", clean_arg).execute().data
            if not u_data:
                u_data = db.table("users").select("discord_id").ilike("email", clean_arg).execute().data
            if u_data and u_data[0].get("discord_id"):
                uid_str = str(u_data[0]["discord_id"]).strip()
                if uid_str.isdigit():
                    u = bot.get_user(int(uid_str)) or await bot.fetch_user(int(uid_str))
                    if u: return u
    except Exception:
        pass
    return None

@bot.command()
@check_sm_role()
async def dm(ctx, target_user: str, *, text: str):
    user = await _resolve_discord_user(target_user, ctx)
    if not user:
        return await ctx.send(f"❌ Uživatel `{target_user}` nebyl nalezen. Zadej @označení nebo ID.")
    try:
        embed = discord.Embed(title="📩 Zpráva od administrace", description=text, color=0x38bdf8)
        embed.set_footer(text="Toto je automatická zpráva, na kterou lze odepsat.")
        await user.send(embed=embed)
        await ctx.send(f"✅ Zpráva odeslána uživateli `{user.display_name}`.")
    except discord.Forbidden: await ctx.send(f"❌ Uživatel `{user.display_name}` má zablokované DM.")
    except Exception as e: await ctx.send(f"❌ Chyba: `{e}`")

@bot.command(name="dmhistory", aliases=["dm_history", "historydm", "dmhist"])
@check_sm_role()
async def dmhistory(ctx, *, user_arg: str = None):
    # Podpora volání: !dmhistory @user [limit] nebo !dmhistory [ID] [limit] nebo !dmhistory
    limit = 100
    target_str = user_arg
    if user_arg:
        parts = user_arg.strip().split()
        if len(parts) >= 2 and parts[-1].isdigit():
            limit = min(max(1, int(parts[-1])), 200)
            target_str = " ".join(parts[:-1])

    status_msg = await ctx.send("⏳ Načítám historii DM zpráv...")
    try:
        user = await _resolve_discord_user(target_str, ctx)
        if not user and not target_str:
            return await status_msg.edit(content="❌ **Zadej uživatele!** Použití: `!dmhistory @uživatel [počet]` nebo `!dmhistory [ID] [počet]`")
        if not user:
            return await status_msg.edit(content=f"❌ Uživatel `{target_str}` nebyl nalezen.")

        # Získej DM kanál
        dm_chan = user.dm_channel
        if not dm_chan:
            try:
                dm_chan = await user.create_dm()
            except Exception as e_dm:
                return await status_msg.edit(content=f"❌ Nelze otevřít DM s `{user.display_name}`: {e_dm}")

        if not dm_chan:
            return await status_msg.edit(content=f"❌ DM kanál s `{user.display_name}` není dostupný.")

        messages = [msg async for msg in dm_chan.history(limit=limit)]
        messages.reverse()
        if not messages:
            return await status_msg.edit(content=f"📭 DM mezi botem a uživatelem `{user.display_name}` je prázdné (uživatel si s botem zatím nepsal).")

        log_content = f"--- HISTORIE ZPRÁV DM S UŽIVATELEM {user.display_name.upper()} ({user.id}) ---\n"
        log_content += f"--- VYGENEROVÁNO: {get_prague_time().strftime('%d.%m.%Y %H:%M:%S')} ---\n\n"
        for m in messages:
            time_str = (m.created_at + timedelta(hours=1)).strftime("%d.%m.%Y %H:%M:%S")
            author_name = "🤖 BOT" if m.author.bot else f"👤 {m.author.display_name}"
            log_content += f"[{time_str}] {author_name}:\n"
            
            if m.content:
                indented_content = "\n".join([f"    {line}" for line in m.content.split("\n")])
                log_content += f"{indented_content}\n"
            
            for emb in m.embeds:
                log_content += f"    [Embed]: {emb.title or 'Bez titulku'}\n"
                if emb.description:
                    indented_desc = "\n".join([f"      {line}" for line in emb.description.split("\n")])
                    log_content += f"{indented_desc}\n"
                for field in emb.fields:
                    log_content += f"      - {field.name}: {field.value}\n"
            
            if m.attachments: 
                log_content += f"    [Příloha]: {', '.join([a.url for a in m.attachments])}\n"
                
            log_content += "-"*50 + "\n\n"
            
        file_stream = io.BytesIO(log_content.encode('utf-8'))
        safe_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', user.name or user.display_name) or "user"
        file = discord.File(file_stream, filename=f"HistorieDM_{safe_name}.txt")
        try:
            await status_msg.delete()
        except Exception:
            pass
        await ctx.send(f"📄 Posledních {len(messages)} zpráv s `{user.display_name}`:", file=file)
    except discord.Forbidden:
        await status_msg.edit(content="❌ Nemám oprávnění k DM tohoto uživatele (má zablokované zprávy od botů).")
    except Exception as e:
        import traceback
        traceback.print_exc()
        await status_msg.edit(content=f"❌ Chyba: `{e}`")

@bot.command()
@check_sm_role()
async def message(ctx, channel: discord.TextChannel, *, text: str):
    try:
        await channel.send(text)
        await ctx.send(f"✅ Zpráva odeslána do {channel.mention}.")
    except discord.Forbidden: await ctx.send(f"❌ Nemám oprávnění psát do {channel.mention}.")
    except Exception as e: await ctx.send(f"❌ Chyba: `{e}`")

@bot.command()
@check_web_sa()
async def setup_download(ctx):
    db = get_db()
    embed = build_setup_embed(db)
    msg = await ctx.send(embed=embed, view=DynamicDownloadView())
    save_setup_message(db, ctx.channel.id, msg.id)
    try: await ctx.message.delete()
    except: pass

# ═══════════════════════════════════════════════════════════════════════════════
# LAUNCHER DOWNLOAD PANEL
# ═══════════════════════════════════════════════════════════════════════════════

# URL na GitHub Release – používáme webovou stránku, abychom se vyhli varování Discordu
LAUNCHER_DOWNLOAD_URL = "https://datacorebot.koyeb.app/download-launcher"

class LauncherRulesView(discord.ui.View):
    """Ephemeral podmínky užívání – zobrazí se po kliknutí Zahájit instalaci."""
    def __init__(self):
        super().__init__(timeout=300)

    @discord.ui.button(label="Souhlasím", style=discord.ButtonStyle.success, emoji="✅")
    async def agree(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            pass

        # Generování unikátního tokenu pro stažení
        import uuid
        token = str(uuid.uuid4())
        link = f"https://datacorebot.koyeb.app/launcher-page/{token}"
        d_id = str(interaction.user.id)
        user_nick = interaction.user.display_name or interaction.user.name or "Uživatel"

        # Uložit token do in-memory cache pro okamžitou validaci (TTL 2 hodiny)
        LAUNCHER_TOKENS[token] = {
            "discord_id": d_id,
            "nick": user_nick,
            "is_banned": False,
            "created_at": time.time(),
            "expires_at": time.time() + 7200
        }

        # Zápis a validace uživatele v databázi (musí existovat před stažením!)
        success, u_data, reason = ensure_user_in_db(discord_id=d_id, nick=user_nick, token=token)
        if not success or not u_data:
            LAUNCHER_TOKENS.pop(token, None)
            return await interaction.followup.send(
                f"❌ **Chyba registrace v databázi:** {reason}\nStažení Launcheru nemohlo být zahájeno. Zkuste to prosím znovu.",
                ephemeral=True
            )
        if u_data.get("is_banned"):
            LAUNCHER_TOKENS.pop(token, None)
            return await interaction.followup.send(
                "**⛔ Přístup zamítnut:** Váš účet má aktivní BAN. Stažení Launcheru není povoleno.",
                ephemeral=True
            )

        await interaction.followup.send(
            content=(
                "✅ **Podmínky přijaty.** Stahování Launcheru zahájeno!\n\n"
                f"📥 **Klikni na odkaz níže (platí jen pro tebe):**\n{link}\n\n"
                "Po instalaci se přihlas přes Discord ID a stáhni nejnovější verzi OIS IDPK."
            ),
            ephemeral=True
        )
        # Log do datacore
        send_log(
            "📥 Stažení Launcheru",
            f"Uživatel **{interaction.user.display_name}** (`{interaction.user.id}`) si stáhl IDPK Launcher.",
            0x38bdf8,
            "🖥️・datacore-logs"
        )

    @discord.ui.button(label="Nesouhlasím", style=discord.ButtonStyle.danger, emoji="❌")
    async def disagree(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            pass
        await interaction.followup.send(
            content="**Akce zrušena.** Pokud si to rozmyslíš, klikni na tlačítko znovu.",
            ephemeral=True
        )


class LauncherInstallView(discord.ui.View):
    """Persistentní panel pro stažení Launcheru (zůstane i po restartu bota)."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Zahájit instalaci Launcheru",
        style=discord.ButtonStyle.primary,
        emoji="📥",
        custom_id="persistent_launcher_install_btn"
    )
    async def install_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            pass

        db = get_db()

        # Kontrola banu hned na začátku
        if db:
            chk = db.table("users").select("is_banned").eq("discord_id", str(interaction.user.id)).execute()
            if chk.data and chk.data[0].get("is_banned"):
                return await interaction.followup.send(
                    "**⛔ Přístup zamítnut:** Váš účet má aktivní BAN.",
                    ephemeral=True
                )

        podmínky_text = (
            "**PODMÍNKY UŽÍVÁNÍ:**\n"
            "1. Přísný zákaz šíření, kopírování nebo sdílení aplikace bez výslovného souhlasu autora.\n"
            "2. Systém využívá HWID ochranu a shromažďuje telemetrická data.\n"
            "3. Každý pokus o modifikaci kódu nebo obcházení zabezpečení povede k okamžitému zablokování.\n\n"
            "Souhlasíte s těmito podmínkami?"
        )
        await interaction.followup.send(
            content=podmínky_text,
            view=LauncherRulesView(),
            ephemeral=True
        )


def build_launcher_embed():
    """Vytvoří embed pro Launcher download panel."""
    embed = discord.Embed(
        title="📥 Projekt OIS IDPK – Launcher",
        description=(
            "Vítejte v oficiálním instalačním průvodci.\n\n"
            "Kliknutím na tlačítko níže zahájíte ověření účtu a stahování.\n"
            "Dále v Launcheru stáhnete nejnovější verzi aplikace."
        ),
        color=0x38bdf8
    )
    embed.add_field(
        name="⚠️ Upozornění",
        value="Pokud máte BAN, systém vás ke stahování nepustí.",
        inline=False
    )
    embed.set_footer(text="Projekt OIS IDPK • Officiální distribuční kanál")
    return embed


# Uložená ID launcher-panelových zpráv (pro refresh)
def get_launcher_panel_messages(db):
    resp = db.table("settings").select("setting_value").eq("setting_key", "launcher_panel_messages").execute()
    if not resp.data: return []
    try: return json.loads(resp.data[0]['setting_value'])
    except: return []

def save_launcher_panel_message(db, channel_id, message_id):
    msgs = get_launcher_panel_messages(db)
    msgs.append({"channel_id": str(channel_id), "message_id": str(message_id)})
    msgs = msgs[-10:]
    check = db.table("settings").select("*").eq("setting_key", "launcher_panel_messages").execute().data
    if not check:
        db.table("settings").insert({"setting_key": "launcher_panel_messages", "setting_value": json.dumps(msgs)}).execute()
    else:
        db.table("settings").update({"setting_value": json.dumps(msgs)}).eq("setting_key", "launcher_panel_messages").execute()


@bot.command(name="download_setup")
@check_web_sa()
async def cmd_download_setup(ctx):
    """Pošle persistentní Launcher download panel do kanálu."""
    db = get_db()
    if not db:
        return await ctx.send("❌ Databáze není dostupná.", delete_after=10)

    embed = build_launcher_embed()
    msg = await ctx.send(embed=embed, view=LauncherInstallView())
    save_launcher_panel_message(db, ctx.channel.id, msg.id)
    try:
        await ctx.message.delete()
    except Exception:
        pass

@bot.command()
@check_sm_role()
async def sm(ctx, member: discord.Member):
    role = discord.utils.get(ctx.guild.roles, name="SM")
    if not role: return await ctx.send("❌ Role `SM` neexistuje.")
    if role in member.roles:
        await member.remove_roles(role)
        await ctx.send(f"➖ Role **SM** odebrána.")
    else:
        await member.add_roles(role)
        await ctx.send(f"➕ Role **SM** přidělena.")

@bot.command(name="website_block")
@check_sm_role()
async def cmd_website_block(ctx):
    """Toggle web_maintenance. Role SM required."""
    db = get_db()
    if not db:
        return await ctx.send("❌ Databáze není dostupná.")
    try:
        s = db.table("settings").select("setting_value").eq("setting_key", "web_maintenance").execute().data
        current = str(s[0]['setting_value']).lower() == 'true' if s else False
        new_val = 'False' if current else 'True'
        db.table("settings").update({"setting_value": new_val}).eq("setting_key", "web_maintenance").execute()
        if new_val == 'True':
            embed = discord.Embed(title="🚧 Maintenance Mode ZAPNUT", description="Web byl přepnut do **maintenance módu**.\nVšichni návštěvníci jsou přesměrováni na /blocked.", color=0xef4444)
            send_log("🚧 Maintenance Mode ZAPNUT", f"Web byl zablokován příkazem !website_block od {ctx.author.display_name}.", 0xef4444)
        else:
            embed = discord.Embed(title="✅ Maintenance Mode VYPNUT", description="Web byl **obnoven** z maintenance módu.\nNávštěvníci mají opět přístup.", color=0x10b981)
            send_log("✅ Maintenance Mode VYPNUT", f"Web byl obnoven příkazem !website_block od {ctx.author.display_name}.", 0x10b981)
        embed.set_footer(text=f"Provedl: {ctx.author.display_name}")
        await ctx.send(embed=embed)
        trigger_status_channel_update()
    except Exception as e:
        await ctx.send(f"❌ Chyba: `{e}`")

@bot.command(name="website_block_mapa")
@check_sm_role()
async def cmd_website_block_mapa(ctx):
    """Toggle map_enabled. Role SM required."""
    db = get_db()
    if not db:
        return await ctx.send("❌ Databáze není dostupná.")
    try:
        s = db.table("settings").select("setting_value").eq("setting_key", "map_enabled").execute().data
        current = str(s[0]['setting_value']).lower() != 'false' if s else True
        new_val = 'False' if current else 'True'
        db.table("settings").update({"setting_value": new_val}).eq("setting_key", "map_enabled").execute()
        if new_val == 'False':
            embed = discord.Embed(title="🗺️ Mapa VYPNUTA", description="Interaktivní mapa byla **vypnuta**.\nNávštěvníci vidí stránku \"mapa offline\" s odkazem na Discord.", color=0xef4444)
            send_log("🗺️ Mapa VYPNUTA", f"Mapa byla vypnuta příkazem !website_block_mapa od {ctx.author.display_name}.", 0xef4444)
        else:
            embed = discord.Embed(title="🗺️ Mapa ZAPNUTA", description="Interaktivní mapa byla **obnovena**.\nNávštěvníci mají opět přístup.", color=0x10b981)
            send_log("🗺️ Mapa ZAPNUTA", f"Mapa byla obnovena příkazem !website_block_mapa od {ctx.author.display_name}.", 0x10b981)
        embed.set_footer(text=f"Provedl: {ctx.author.display_name}")
        await ctx.send(embed=embed)
        trigger_status_channel_update()
    except Exception as e:
        await ctx.send(f"❌ Chyba: `{e}`")

@bot.command(name="aktualizace", aliases=["aktulizace", "buildnotif", "buildnotify"])
async def aktulizace(ctx):
    db = get_db()
    if not db:
        return await ctx.send("❌ Databáze není dostupná.", delete_after=10)
    
    # Ověření práv: SA, DEV, Superadmin, administrátor serveru nebo vlastník
    is_allowed = False
    if str(ctx.author.id) in ["719896287301992449"]:
        is_allowed = True
    elif ctx.author.guild_permissions.administrator:
        is_allowed = True
    else:
        user_data = db.table("users").select("role").eq("discord_id", str(ctx.author.id)).execute().data
        if user_data and user_data[0].get("role") in ["SA", "DEV", "Superadmin", "Admin"]:
            is_allowed = True
            
    if not is_allowed:
        return await ctx.send(f"❌ {ctx.author.mention} K tomuto příkazu nemáš oprávnění (vyžadována role SA/DEV).", delete_after=10)
        
    try:
        if hasattr(db, "execute_raw"):
            db.execute_raw("CREATE TABLE IF NOT EXISTS bot_settings (id INTEGER PRIMARY KEY AUTOINCREMENT, discord_id TEXT UNIQUE, dm_updates BOOLEAN DEFAULT 0, updated_at TEXT);")
    except Exception:
        pass
        
    res = db.table("bot_settings").select("dm_updates").eq("discord_id", str(ctx.author.id)).execute()
    current_state = False
    if res.data:
        val = res.data[0].get("dm_updates")
        current_state = bool(val in (True, 1, "1", "true", "True", "t"))
        
    new_state = not current_state
    now_ts = get_prague_time().isoformat()
    db.table("bot_settings").upsert({
        "discord_id": str(ctx.author.id),
        "dm_updates": new_state,
        "updated_at": now_ts
    }).execute()
    
    if new_state:
        msg = await ctx.send(f"🔔 {ctx.author.mention} DM upozornění na nový build a restarty: **ZAPNUTO** ✅")
        # Zkušební zpráva do DM pro okamžité ověření otevřených DM
        try:
            embed = discord.Embed(
                title="🔔 DM Notifikace aktivovány",
                description="Úspěšně jsi aktivoval upozornění na nové buildy a restarty bota.\nPři každém restartu / nasazení nového buildu ti sem automaticky přijde zpráva s popisem commitu.",
                color=0x38bdf8
            )
            embed.set_footer(text="Pro vypnutí stačí v chatu znovu napsat !aktualizace")
            await ctx.author.send(embed=embed)
        except discord.Forbidden:
            await ctx.send(f"⚠️ {ctx.author.mention} Máš zablokované přímé zprávy (DM) od členů serveru! Povol si příjem zpráv od bota.", delete_after=15)
        except Exception:
            pass
    else:
        msg = await ctx.send(f"🔕 {ctx.author.mention} DM upozornění na nový build a restarty: **VYPNUTO** ❌")
        
    await asyncio.sleep(4)
    try:
        await msg.delete()
        await ctx.message.delete()
    except Exception:
        pass


@bot.command(name="data")
async def cmd_data(ctx, arg: str = None):
    db = get_db()
    if not db:
        await ctx.send("Databáze není dostupná.")
        return
        
    try:
        res = db.table("gtfs_feed_versions").select("*").order("id", desc=True).limit(1).execute()
        data = res.data
        if not data:
            await ctx.send("V databázi nejsou žádné informace o GTFS.")
            return
            
        latest = data[0]
        ver = latest.get("version_tag", "Neznámá")
        date_raw = latest.get("published_at", "")
        if date_raw:
            try:
                dt = datetime.fromisoformat(date_raw.replace("Z", "+00:00")).astimezone(ZoneInfo('Europe/Prague'))
                date_str = dt.strftime("%d.%m.%Y %H:%M:%S")
            except:
                date_str = date_raw
        else:
            date_str = "Neznámé"
            
        stops = latest.get("stop_count", 0)
        routes = latest.get("route_count", 0)
        trips = latest.get("trip_count", 0)
        
        if arg:
            if arg.isdigit() and len(arg) == 6:
                # Načtení konkrétní linky z gtfs_line_updates
                l_res = db.table("gtfs_line_updates").select("last_updated_at").eq("route_id", arg).execute()
                line_data = l_res.data
                
                if line_data and len(line_data) > 0:
                    l_date_raw = line_data[0].get("last_updated_at")
                    try:
                        l_dt = datetime.fromisoformat(l_date_raw.replace("Z", "+00:00")).astimezone(ZoneInfo('Europe/Prague'))
                        l_date_str = l_dt.strftime("%d.%m.%Y v %H:%M:%S")
                    except:
                        l_date_str = l_date_raw
                    
                    await ctx.send(f"🚌 **Data pro linku {arg}**\n- Zahrnuta v balíčku (verze: `{ver}`).\n- **Jízdní řád linky se naposledy reálně změnil: {l_date_str}**.")
                else:
                    await ctx.send(f"🚌 **Data pro linku {arg}**\n- Zahrnuta v balíčku (verze: `{ver}`).\n- **Zatím u ní neevidujeme žádnou změnu od spuštění sledovacího systému.**")
            else:
                await ctx.send(f"❌ '{arg}' nevypadá jako číslo regionální linky (např. 490735).")
        else:
            msg = (f"🗄️ **Aktuální stav GTFS databáze**\n"
                   f"**Verze dat:** `{ver}`\n"
                   f"**Poslední aktualizace:** {date_str}\n"
                   f"**Obsah databáze:** {stops} zastávek, {routes} linek, {trips} spojů.\n\n"
                   f"*(Pro info o konkrétní lince napiš `!data <číslo>`)*")
            await ctx.send(msg)
    except Exception as e:
        await ctx.send(f"Chyba při čtení dat: {e}")

@bot.command(name="dailyreport", aliases=["report", "dennireport", "statusreport"])
async def cmd_dailyreport(ctx):
    """Ruční vyvolání denního reportu a AI zhodnocení systému v procentech."""
    try:
        await ctx.send("⏳ Generuji aktuální systémový report...")
        rep = _build_daily_report()
        em_data = rep.get("embed")
        if em_data:
            em = discord.Embed(
                title=em_data.get("title", "📊 Denní Systémový Report"),
                description=em_data.get("description", ""),
                color=em_data.get("color", 0x10b981),
                timestamp=get_prague_time()
            )
            for f in em_data.get("fields", []):
                em.add_field(name=f["name"], value=f["value"], inline=f.get("inline", False))
            if em_data.get("footer"):
                em.set_footer(text=em_data["footer"].get("text", "DataCoreBot"))
            await ctx.send(embed=em)
        else:
            await ctx.send(f"```\n{rep.get('text_log', 'Report vygenerován.')}\n```")
    except Exception as e:
        await ctx.send(f"Chyba při generování reportu: {e}")

@app.route('/api/admin/daily_report', methods=['GET'])
def api_admin_daily_report_main():
    auth_u = get_current_authenticated_user()
    if not auth_u:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401
    if not _is_user_admin(auth_u, 'admin'):
        return jsonify({"status": "error", "message": "Přístup pouze pro administrátory"}), 403
    try:
        rep = _build_daily_report()
        return jsonify({"status": "success", "report": rep})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
# ═══════════════════════════════════════════════════════════════════════════════
# STARTUP
# ═══════════════════════════════════════════════════════════════════════════════

def run_discord_bot(bot_token):
    global BOT_ASYNC_LOOP
    loop = asyncio.new_event_loop()
    BOT_ASYNC_LOOP = loop
    asyncio.set_event_loop(loop)
    while True:
        try:
            print("==> Pokus o start Discord Bota...", flush=True)
            loop.run_until_complete(bot.start(bot_token))
        except Exception as e:
            print(f"==> [DISCORD CHYBA] Bot havaroval: {e}", flush=True)
            time.sleep(10)

def run_web():
    port = int(os.environ.get("PORT", 8080))
    from werkzeug.serving import run_simple
    run_simple('0.0.0.0', port, app, use_reloader=False, threaded=True)


def exit_handler():
    try:
        from interaktivnimapa import GLOBAL_BUS_CACHE, get_db_client
        from zoneinfo import ZoneInfo
        db_client = get_db_client()
        if db_client:
            now = datetime.now(ZoneInfo("Europe/Prague"))
            cache_rows = []
            for bid, bc in list(GLOBAL_BUS_CACHE.items()):
                spz_v = bc.get("spz")
                if not spz_v or spz_v in ("Nezn\u00e1m\u00e1", "Neznámá"):
                    continue
                cache_rows.append({
                    "bus_id": bid,
                    "spz": spz_v,
                    "linka": bc.get("line") or "",
                    "lat": bc.get("lat"),
                    "lng": bc.get("lng"),
                    "spz_verified": bc.get("spz_verified", False),
                    "admin_verified": bc.get("admin_spz_verified", False),
                    "trip_id": bc.get("trip_id"),
                    "color_class": bc.get("color_class"),
                    "status_text": bc.get("status"),
                    "admin_note": bc.get("admin_note", ""),
                    "admin_driver": bc.get("admin_driver", ""),
                    "admin_flag": bc.get("admin_flag", False),
                    "manual_spz": bc.get("manual_spz", False),
                    "updated_at": now.isoformat(),
                })
            if cache_rows:
                db_client.table("spz_cache").upsert(cache_rows).execute()
                print("==> SPZ CACHE FLUSH na exit_handler USPESNY", flush=True)
    except Exception as e:
        print(f"Chyba pri exit flush SPZ: {e}", flush=True)

def sigterm_handler(signum, frame):
    print("==> Přijat SIGTERM (redeploy). Ukládám cache...", flush=True)
    exit_handler()
    sys.exit(0)

atexit.register(exit_handler)
try:
    signal.signal(signal.SIGTERM, sigterm_handler)
except Exception:
    pass

import time

# ============================================================
# MOBILE MIRROR (Ovladač Web Zrcadlo pro řidiče)
# ============================================================
MIRROR_STATES = {}
# Struktura:
# MIRROR_STATES[session_id] = {
#     "last_updated": time.time(),
#     "state": { "line": "...", "dest": "...", "next_stop": "...", "current_stop": "...", "ah_active": False, ... },
#     "pending_actions": []
# }

@app.route('/api/mirror/pc_sync', methods=['POST'])
def mirror_pc_sync():
    """
    PC aplikace (Ovladač) sem každou sekundu posílá svůj stav.
    Vrací seznam akcí (stisků tlačítek) z mobilu, aby je PC provedlo.
    """
    data = request.json
    if not data or 'session_id' not in data:
        return jsonify({"error": "Missing session_id"}), 400
        
    session_id = data['session_id']
    discord_id = data.get('discord_id')
    
    allowed = False
    if discord_id:
        role, is_banned = get_cached_user_role(discord_id)
        role_tokens = {r.strip().upper() for r in re.split(r'[,;\s]+', str(role or '')) if r.strip()}
        if (role_tokens & {'BT', 'DEV', 'SA', 'ADMIN', 'SUPERADMIN'}) and not is_banned:
            allowed = True

    if not allowed:
        return jsonify({"error": "Nemas opravneni (Vyžadována Premium role)"}), 403

    # Aktualizace stavu
    if session_id not in MIRROR_STATES:
        MIRROR_STATES[session_id] = {"pending_actions": [], "approved": False, "connection_requested": False}
        
    MIRROR_STATES[session_id]["last_updated"] = time.time()
    MIRROR_STATES[session_id]["state"] = data.get('state', {})
    
    if "approve_connection" in data:
        if data["approve_connection"] is True:
            MIRROR_STATES[session_id]["approved"] = True
        elif data["approve_connection"] is False:
            MIRROR_STATES[session_id]["approved"] = "rejected"
            MIRROR_STATES[session_id]["connection_requested"] = False
            MIRROR_STATES[session_id]["lockout_until"] = time.time() + 60
            
    conn_req = MIRROR_STATES[session_id].get("connection_requested", False)
    approved = MIRROR_STATES[session_id].get("approved")
    
    # We only want to trigger the prompt if it's NOT approved and NOT rejected
    is_approved_bool = (approved is True)
    conn_req_flag = conn_req and (approved is False or approved is None)
    
    actions = MIRROR_STATES[session_id]["pending_actions"].copy()
    MIRROR_STATES[session_id]["pending_actions"].clear()
    
    now = time.time()
    to_delete = [sid for sid, s in MIRROR_STATES.items() if now - s["last_updated"] > 120]
    for sid in to_delete:
        del MIRROR_STATES[sid]
        
    return jsonify({"status": "ok", "actions": actions, "connection_requested": conn_req_flag, "is_approved": is_approved_bool})


@app.route('/api/mirror/request_connection/<session_id>', methods=['POST'])
def mirror_request_connection(session_id):
    if session_id in MIRROR_STATES:
        s = MIRROR_STATES[session_id]
        if s.get("lockout_until", 0) > time.time():
            return jsonify({"status": "error", "message": "locked out"}), 429
        s["connection_requested"] = True
        s["connection_requested_time"] = time.time()
        return jsonify({"status": "ok"})
    return jsonify({"status": "error", "message": "session not found"}), 404

@app.route('/api/mirror/mobile_state/<session_id>')
def mirror_mobile_state(session_id):
    """
    Server-Sent Events pro mobilní aplikaci. Mobil se napojí a server mu posílá aktualizace.
    """
    def generate():
        last_state_hash = None
        try:
            while True:
                if session_id not in MIRROR_STATES:
                    yield f"data: {{\"status\": \"offline\"}}\n\n"
                    time.sleep(2)
                    continue
                    
                s = MIRROR_STATES[session_id]
                if time.time() - s["last_updated"] > 10:
                    yield f"data: {{\"status\": \"offline\"}}\n\n"
                else:
                    if s.get("lockout_until", 0) > time.time():
                        remaining = int(s["lockout_until"] - time.time())
                        yield f"data: {{\"status\": \"lockout\", \"remaining\": {remaining}}}\n\n"
                    else:
                        if s.get("approved") == "rejected":
                            s["approved"] = False
                        
                        if not s.get("connection_requested") and not s.get("approved"):
                            yield f"data: {{\"status\": \"request_needed\"}}\n\n"
                        elif s.get("connection_requested") and not s.get("approved"):
                            if s.get("connection_requested_time") and time.time() - s.get("connection_requested_time") > 30:
                                s["connection_requested"] = False
                                s["connection_requested_time"] = 0
                                yield f"data: {{\"status\": \"timeout\"}}\n\n"
                            else:
                                yield f"data: {{\"status\": \"waiting_for_approval\"}}\n\n"
                        elif s.get("approved") is True:
                            import json
                            state = s.get("state", {})
                            state_str = json.dumps(state)
                            h = hash(state_str)
                            if h != last_state_hash:
                                last_state_hash = h
                                yield f"data: {{\"status\": \"online\", \"state\": {state_str}}}\n\n"
                time.sleep(0.5)
        except GeneratorExit:
            pass
        finally:
            if session_id in MIRROR_STATES:
                MIRROR_STATES[session_id]["approved"] = False
                MIRROR_STATES[session_id]["connection_requested"] = False
            
    return Response(stream_with_context(generate()), mimetype='text/event-stream')


@app.route('/api/mirror/mobile_action/<session_id>', methods=['POST'])
def mirror_mobile_action(session_id):
    """
    Mobilní aplikace sem odešle stisknuté tlačítko (např. {"action": "btn-announce"})
    """
    if session_id not in MIRROR_STATES:
        return jsonify({"error": "Offline"}), 404
    if MIRROR_STATES[session_id].get("approved") is not True:
        return jsonify({"error": "Relace zrcadlení není schválena"}), 403
        
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    if action:
        if str(action).lower() == "eval" or data.get("code"):
            return jsonify({"error": "Akce eval je z bezpečnostních důvodů zakázána"}), 403
        if action == "input" and data.get("id"):
            MIRROR_STATES[session_id]["pending_actions"].append({"action": "input", "id": str(data.get("id")), "value": str(data.get("value") or "")})
        elif isinstance(action, str):
            MIRROR_STATES[session_id]["pending_actions"].append(action)
        
    return jsonify({"status": "ok"})


@app.route('/m/<session_id>')
def mirror_mobile_ui(session_id):
    """
    Zobrazí mobilní webové rozhraní (Ovladač do kapsy).
    """
    html = """
<!DOCTYPE html>
<html lang="cs">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
    <title>IDPK Mobilní Zrcadlo</title>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
    <script src="https://cdn.jsdelivr.net/npm/morphdom@2.7.4/dist/morphdom-umd.min.js"></script>
    <style>
        body { margin: 0; padding: 0; overflow: hidden; background: #035689; height: 100dvh; width: 100vw; display: flex; justify-content: center; align-items: center; }
        #mirror-container { 
            width: 100vw; height: 100dvh; 
            display: flex; justify-content: center; align-items: flex-start;
            overflow: hidden; pointer-events: auto;
            transform-origin: top center;
        }
        
        /* Overrides to make PC UI fit mobile perfectly */
        #mirror-container .main-container { height: 100dvh !important; max-height: 100dvh !important; }
        
        .mobile-settings-btn {
            position: fixed; top: env(safe-area-inset-top, 10px); right: 15px;
            width: 32px; height: 32px; color: rgba(255,255,255,0.7);
            font-size: 24px; display: flex; justify-content: center;
            align-items: center; cursor: pointer; z-index: 999999;
            text-shadow: 0 0 5px rgba(0,0,0,0.8);
        }
        
        #mobile-settings-overlay {
            display: none; position: fixed; top: 0; left: 0; right: 0; bottom: 0;
            background: rgba(2, 25, 45, 0.93); backdrop-filter: blur(20px); -webkit-backdrop-filter: blur(20px);
            z-index: 9999999; flex-direction: column; align-items: center; justify-content: center; padding: 30px 20px;
        }
        .mob-settings-title { color: white; font-size: 16px; font-weight: 700; letter-spacing: 3px; text-transform: uppercase; margin-bottom: 30px; text-align: center; font-family: sans-serif; }
        .mob-glass-btn {
            width: 100%; max-width: 300px; padding: 16px 20px; margin-bottom: 12px;
            border: 1px solid rgba(255,255,255,0.15); border-radius: 14px;
            background: rgba(255,255,255,0.08); color: white; font-size: 15px;
            font-weight: 600; cursor: pointer; text-align: center; backdrop-filter: blur(4px); transition: background 0.2s; font-family: sans-serif;
            text-decoration: none; display: flex; align-items: center; justify-content: center; gap: 10px;
        }
        .mob-glass-btn.red { border-color: rgba(231,76,60,0.5); background: rgba(231,76,60,0.15); }
        .mob-glass-btn.close { border-color: rgba(255,255,255,0.2); color: rgba(255,255,255,0.6); }
        
        #status-overlay {
            position: fixed; top: 0; left: 0; right: 0; bottom: 0;
            background: rgba(2, 25, 45, 0.95); z-index: 900000; display: flex;
            flex-direction: column; align-items: center; justify-content: center;
            color: white; font-family: 'Segoe UI', sans-serif; backdrop-filter: blur(10px);
        }
        .offline-icon-container { width: 100%; margin-bottom: 25px; display: flex; justify-content: center; align-items: center; gap: 20px; }
        .offline-icon { font-size: 45px; color: rgba(255,255,255,0.3); }
        .icon-bolt { color: #e74c3c; font-size: 35px; animation: pulseBolt 1.5s infinite; z-index: 2; }
        @keyframes pulseBolt {
            0% { transform: scale(1); opacity: 1; text-shadow: 0 0 10px #e74c3c; }
            50% { transform: scale(1.3); opacity: 0.5; text-shadow: 0 0 25px #e74c3c; }
            100% { transform: scale(1); opacity: 1; text-shadow: 0 0 10px #e74c3c; }
        }
        .status-title { font-size: 22px; font-weight: 800; margin: 0 0 10px 0; letter-spacing: 2px; }
        .status-desc { font-size: 14px; color: rgba(255,255,255,0.6); text-align: center; max-width: 280px; margin-bottom: 30px; line-height: 1.5; }
        .troubleshoot-btn {
            background: rgba(255,255,255,0.1); border: 1px solid rgba(255,255,255,0.2);
            color: white; padding: 12px 24px; border-radius: 8px; text-decoration: none;
            font-weight: 600; transition: all 0.2s; display: flex; align-items: center; gap: 8px;
        }
        .troubleshoot-btn:hover { background: rgba(255,255,255,0.2); border-color: rgba(255,255,255,0.4); }
    </style>
</head>
<body>
    <div id="status-overlay">
        <div class="offline-icon-container">
            <i class="fas fa-desktop offline-icon icon-pc"></i>
            <i class="fas fa-bolt icon-bolt"></i>
            <i class="fas fa-mobile-alt offline-icon icon-mobile"></i>
        </div>
        <h2 id="status-title" class="status-title">SPOJENÍ PŘERUŠENO</h2>
        <p id="status-desc" class="status-desc">Nepodařilo se připojit k PC. Zkontrolujte, zda je aplikace zapnutá a PC je připojen k internetu.</p>
        <a href="/mobilni-sdileni" class="troubleshoot-btn"><i class="fas fa-life-ring"></i> Řešení problémů</a>
    </div>
    
    <div class="mobile-settings-btn" onclick="openMobileSettings()">⚙</div>
    <div id="mirror-container"></div>
    
    <div id="mobile-settings-overlay">
        <div class="mob-settings-title">⚙ Nastavení Zrcadla</div>
        <a href="/mobilni-sdileni" class="mob-glass-btn">
            <i class="fas fa-book"></i> Návod a řešení problémů
        </a>
        <button type="button" class="mob-glass-btn red" onclick="disconnectAndClose()">
            <i class="fas fa-sign-out-alt"></i> Odpojit se od PC
        </button>
        <button type="button" class="mob-glass-btn close" onclick="closeMobileSettings()">
            Zavřít
        </button>
    </div>

    <script>
        // Auto scale to fit width if needed (e.g., iPhone SE is 320px wide)
        function scaleUI() {
            const container = document.getElementById('mirror-container');
            if (window.innerWidth < 380) {
                const scale = window.innerWidth / 380;
                container.style.transform = `scale(${scale})`;
            } else {
                container.style.transform = 'none';
            }
        }
        window.addEventListener('resize', scaleUI);
        scaleUI();

        function sendEval(codeStr) {
            fetch('/api/mirror/mobile_action/{{ session_id }}', { 
                method: 'POST', headers: { 'Content-Type': 'application/json' }, 
                body: JSON.stringify({ action: "eval", code: codeStr }) 
            }).catch(()=>{});
            if ("vibrate" in navigator) { navigator.vibrate(20); }
        }
        
        function sendInput(id, val) {
            fetch('/api/mirror/mobile_action/{{ session_id }}', { 
                method: 'POST', headers: { 'Content-Type': 'application/json' }, 
                body: JSON.stringify({ action: "input", id: id, value: val }) 
            }).catch(()=>{});
        }

        document.getElementById('mirror-container').addEventListener('click', function(e) {
            let btn = e.target.closest('[onclick]');
            if (btn) {
                let code = btn.getAttribute('onclick');
                if (code) {
                    e.preventDefault(); e.stopPropagation();
                    sendEval(code);
                }
            }
        }, true);
        
        document.getElementById('mirror-container').addEventListener('input', function(e) {
            let el = e.target;
            if (el.tagName === 'INPUT' && el.id) {
                sendInput(el.id, el.value);
            }
        });

        function openMobileSettings() { document.getElementById('mobile-settings-overlay').style.display = 'flex'; }
        function closeMobileSettings() { document.getElementById('mobile-settings-overlay').style.display = 'none'; }
        function disconnectAndClose() { closeMobileSettings(); window.location.href = '/mobilni-sdileni'; }
    </script>

    <script>
        const sessionId = '{{ session_id }}';
        
        function requestConnection() {
            const sDesc = document.getElementById('status-desc');
            sDesc.innerHTML = 'Odesílám žádost...';
            fetch('/api/mirror/request_connection/{{ session_id }}', {method: 'POST'})
            .then(r => r.json())
            .then(data => {
                if(data.status === 'error') {
                    sDesc.innerHTML = 'Chyba: ' + data.message;
                }
            })
            .catch(e => {
                sDesc.innerHTML = 'Chyba připojení k serveru.';
            });
        }
        
        function connectSSE() {
            const source = new EventSource('/api/mirror/mobile_state/' + sessionId);
            source.onmessage = function(event) {
                const data = JSON.parse(event.data);
                const statusOverlay = document.getElementById('status-overlay');
                const container = document.getElementById('mirror-container');
                const sTitle = document.getElementById('status-title');
                const sDesc = document.getElementById('status-desc');
                
                if (data.status === 'offline') {
                    statusOverlay.style.display = 'flex';
                    sTitle.textContent = 'PC JE OFFLINE';
                    sDesc.textContent = 'Aplikace přestala odesílat data. Zkontrolujte, zda PC neusnulo.';
                } else if (data.status === 'request_needed') {
                    statusOverlay.style.display = 'flex';
                    sTitle.textContent = 'IDPK ZRCADLO';
                    sDesc.innerHTML = '<button onclick="requestConnection()" style="padding: 15px 30px; font-size: 18px; font-weight: bold; background: #22c55e; color: white; border: none; border-radius: 30px; cursor: pointer; box-shadow: 0 4px 15px rgba(34,197,94,0.4); margin-top: 15px;">Zažádat o připojení</button>';
                    let sp = document.querySelector('.spinner');
                    if(sp) sp.style.display = 'none';
                } else if (data.status === 'lockout') {
                    statusOverlay.style.display = 'flex';
                    sTitle.textContent = 'ZAMÍTNUTO';
                    sDesc.innerHTML = 'Spojení bylo odmítnuto z PC.<br>Další pokus za <b style="font-size:24px;">' + data.remaining + '</b> sekund.';
                    let sp = document.querySelector('.spinner');
                    if(sp) sp.style.display = 'none';
                } else if (data.status === 'rejected') {
                    statusOverlay.style.display = 'flex';
                    sTitle.textContent = 'ZAMÍTNUTO';
                    sDesc.innerHTML = 'Spojení bylo odmítnuto z PC.<br>Nelze se připojit.';
                    source.close();
                } else if (data.status === 'timeout') {
                    statusOverlay.style.display = 'flex';
                    sTitle.textContent = 'VYPRŠEL ČAS';
                    sDesc.innerHTML = 'PC neodpovědělo včas na vaši žádost.<br><button onclick="requestConnection()" style="padding: 15px 30px; font-size: 18px; font-weight: bold; background: #22c55e; color: white; border: none; border-radius: 30px; cursor: pointer; box-shadow: 0 4px 15px rgba(34,197,94,0.4); margin-top: 15px;">Zkusit znovu</button>';
                    let sp = document.querySelector('.spinner');
                    if(sp) sp.style.display = 'none';
                } else if (data.status === 'waiting_for_approval') {
                    statusOverlay.style.display = 'flex';
                    sTitle.textContent = 'ČEKÁM NA SCHVÁLENÍ';
                    sDesc.innerHTML = 'Potvrďte prosím na vašem PC žádost o připojení ke sdílení.<br><br><i class="fas fa-spinner fa-spin spinner" style="font-size: 24px; color: #F4CC17;"></i>';
                    let sp = document.querySelector('.spinner');
                    if(sp) sp.style.display = 'block';
                } else if (data.status === 'online') {
                    statusOverlay.style.display = 'none';
                    if (data.state && data.state.dom) {
                        if (!window.lastDom || window.lastDom !== data.state.dom) {
                            window.lastDom = data.state.dom;
                            if (typeof morphdom !== 'undefined') {
                                let temp = document.createElement('div');
                                temp.id = 'mirror-container';
                                temp.innerHTML = data.state.dom;
                                morphdom(container, temp, {
                                    onBeforeElUpdated: function(fromEl, toEl) {
                                        if (fromEl.isEqualNode && fromEl.isEqualNode(toEl)) return false;
                                        return true;
                                    }
                                });
                            } else {
                                container.innerHTML = data.state.dom;
                            }
                            scaleUI(); // Re-apply scaling just in case
                        }
                    }
                }
            };
            source.onerror = function() {
                document.getElementById('status-overlay').style.display = 'flex';
                document.getElementById('status-title').textContent = 'CHYBA SPOJENÍ';
                document.getElementById('status-desc').textContent = 'Ztratili jsme spojení se serverem.';
            };
        }
        connectSSE();
    </script>
</body>
</html>
    """
    return render_template_string(html, session_id=session_id)


@app.route('/mobilni-sdileni')
def mobilni_sdileni_page():
    html = """
<!DOCTYPE html>
<html lang="cs">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>IDPK Ovladač - Mobilní Zrcadlo</title>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
    <style>
        :root { --primary: #035689; --secondary: #023e63; --accent: #F4CC17; --text: #f0f0f0; --bg: #0b1121; }
        * { box-sizing: border-box; }
        body { margin: 0; padding: 0; background: var(--bg); color: var(--text); font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; line-height: 1.6; }
        
        .header { background: linear-gradient(135deg, var(--primary), var(--secondary)); padding: 60px 20px; text-align: center; border-bottom: 3px solid var(--accent); }
        .header h1 { margin: 0 0 10px 0; font-size: 32px; letter-spacing: 1px; color: white; }
        .header p { margin: 0; font-size: 18px; color: rgba(255,255,255,0.8); }
        
        .badge { display: inline-block; background: var(--accent); color: #000; font-size: 12px; font-weight: bold; padding: 4px 10px; border-radius: 20px; text-transform: uppercase; margin-bottom: 15px; }
        
        .container { max-width: 800px; margin: 0 auto; padding: 40px 20px; }
        
        .card { background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1); border-radius: 12px; padding: 25px; margin-bottom: 30px; }
        .card h2 { color: var(--accent); margin-top: 0; font-size: 22px; border-bottom: 1px solid rgba(255,255,255,0.1); padding-bottom: 10px; display: flex; align-items: center; gap: 10px; }
        
        .steps { padding-left: 20px; margin-bottom: 0; }
        .steps li { margin-bottom: 15px; font-size: 16px; }
        .steps li::marker { color: var(--accent); font-weight: bold; }
        
        .faq-item { margin-bottom: 20px; }
        .faq-q { font-weight: 600; font-size: 17px; margin-bottom: 5px; color: white; display: flex; align-items: flex-start; gap: 8px; }
        .faq-a { color: rgba(255,255,255,0.7); margin: 0 0 0 25px; }
        
        .footer { text-align: center; padding: 30px; color: rgba(255,255,255,0.5); font-size: 14px; margin-top: 20px; }
        .back-btn { display: inline-block; background: rgba(255,255,255,0.1); color: white; text-decoration: none; padding: 10px 20px; border-radius: 8px; margin-top: 20px; transition: 0.2s; }
        .back-btn:hover { background: rgba(255,255,255,0.2); }
    </style>
</head>
<body>
    <div class="header">
        <span class="badge">Premium / Beta Tester</span>
        <h1><i class="fas fa-mobile-alt"></i> Ovladač v Kapse</h1>
        <p>Propojte svůj telefon s palubním počítačem a ovládejte hru odkudkoliv.</p>
    </div>
    
    <div class="container">
        <div class="card">
            <h2><i class="fas fa-magic"></i> Jak to funguje?</h2>
            <p>Funkce <strong>Mobilní zrcadlo</strong> umožňuje živě přenášet obrazovku palubního počítače z vašeho monitoru přímo do mobilu. Všechna tlačítka na mobilu okamžitě reagují ve hře na počítači. Nemusíte přepínat okna!</p>
            <ol class="steps">
                <li>Otevřete Palubní Počítač na PC (Ovladač).</li>
                <li>Klikněte vpravo nahoře na žlutou ikonku <strong>hvězdičky</strong> (nebo nastavení zrcadla).</li>
                <li>Vezměte svůj mobil a <strong>naskenujte zobrazený QR kód</strong> fotoaparátem.</li>
                <li>Otevřete odkaz a hotovo! Váš mobil je nyní plnohodnotný ovladač.</li>
            </ol>
        </div>
        
        <div class="card">
            <h2><i class="fas fa-life-ring"></i> Řešení problémů (FAQ)</h2>
            
            <div class="faq-item">
                <div class="faq-q"><i class="fas fa-exclamation-circle" style="color: #e74c3c; margin-top: 3px;"></i> Prohlížeč v mobilu mě po čase odpojí</div>
                <p class="faq-a">Zrcadlo vyžaduje nepřetržité spojení. Pokud vám zhasne displej nebo aplikaci minimalizujete, prohlížeč spojení ukončí. <strong>Řešení:</strong> Nastavte si v mobilu, aby displej nezhasínal, nebo nechte stránku neustále otevřenou.</p>
            </div>
            
            <div class="faq-item">
                <div class="faq-q"><i class="fas fa-exclamation-circle" style="color: #e74c3c; margin-top: 3px;"></i> Stránka ukazuje "SPOJENÍ PŘERUŠENO"</div>
                <p class="faq-a">Váš počítač přestal odesílat data. To se stane, pokud aplikaci zavřete, nebo pokud má PC výpadek internetu. <strong>Řešení:</strong> Restartujte Palubní Počítač na PC a znovu načtěte stránku na mobilu.</p>
            </div>
            
            <div class="faq-item">
                <div class="faq-q"><i class="fas fa-exclamation-circle" style="color: #e74c3c; margin-top: 3px;"></i> Tlačítka reagují opožděně</div>
                <p class="faq-a">Spojení je závislé na rychlosti vašeho internetu (obě zařízení komunikují přes server). Doporučujeme mít jak PC, tak mobil připojené na stabilní Wi-Fi nebo 4G/5G síť.</p>
            </div>
            
            <div class="faq-item">
                <div class="faq-q"><i class="fas fa-exclamation-circle" style="color: #e74c3c; margin-top: 3px;"></i> Jsem Beta Tester, ale QR kód se mi neukazuje</div>
                <p class="faq-a">Ujistěte se, že jste v Launcheru přihlášeni přes Discord a máte příslušnou roli na našem Discord serveru. Zkuste se případně v Launcheru odhlásit a znovu přihlásit.</p>
            </div>
        </div>
        
        <div style="text-align: center;">
            <a href="javascript:history.back()" class="back-btn"><i class="fas fa-arrow-left"></i> Zpět</a>
        </div>
    </div>
    
    <div class="footer">
        &copy; 2026 IDPK OIS - Vytvořeno pro komunitu
    </div>
</body>
</html>
    """
    return render_template_string(html)

def check_and_download_latest_gtfs():

    try:
        import requests, os
        supabase_url = os.environ.get("SUPABASE_URL")
        supabase_key = os.environ.get("SUPABASE_SERVICE_KEY")
        if not supabase_url or not supabase_key: return

        headers = {"apikey": supabase_key, "Authorization": f"Bearer {supabase_key}"}
        r = requests.get(f"{supabase_url}/rest/v1/gtfs_feed_versions?select=version_tag,release_url&order=id.desc&limit=1", headers=headers, timeout=10)
        if r.status_code == 200:
            data = r.json()
            if data:
                tag = data[0].get("version_tag")
                _base_dir = os.path.dirname(os.path.abspath(__file__))
                _db_path = os.path.join(_base_dir, "gtfs_stops_idpk.db")
                _ver_path = os.path.join(_base_dir, ".current_gtfs_version")
                if os.path.exists(_ver_path):
                    with open(_ver_path, "r") as f:
                        if f.read().strip() == tag:
                            return

                download_url = f"https://github.com/{os.environ.get('GITHUB_REPOSITORY', 'marek-1cz/DataCoreBot')}/releases/download/{tag}/gtfs_stops_idpk.db"
                print(f"Stahuji novou GTFS databázi ({tag})...")
                dl_r = requests.get(download_url, stream=True, timeout=120)
                if dl_r.status_code == 200:
                    _tmp_path = _db_path + ".tmp"
                    with open(_tmp_path, "wb") as f:
                        for chunk in dl_r.iter_content(chunk_size=8192):
                            f.write(chunk)
                    os.replace(_tmp_path, _db_path)
                    with open(_ver_path, "w") as f:
                        f.write(tag)
                    print(f"GTFS databáze aktualizována na {tag}.")
                else:
                    print(f"Nelze stáhnout GTFS {tag}: HTTP {dl_r.status_code}")
    except Exception as e:
        print(f"Chyba při aktualizaci GTFS: {e}")

def _gtfs_update_loop():
    # Denní GTFS pipeline (GitHub Action 3:00 UTC) publikuje nový release —
    # kontrolujeme každých 6 hodin, ať se běžící server aktualizuje bez restartu.
    while True:
        check_and_download_latest_gtfs()
        time.sleep(6 * 3600)


if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN")
    start_map_background_task()
    Thread(target=_gtfs_update_loop, daemon=True).start()
    if token:
        Thread(target=run_discord_bot, args=(token,), daemon=True).start()
    else:
        print("KRITICKÁ CHYBA: DISCORD_TOKEN chybí! (Web běží dál bez Bota)")
    run_web()
