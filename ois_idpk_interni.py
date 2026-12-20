# -*- coding: utf-8 -*-
import os
import json
import time
import uuid
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask import Flask, render_template_string, request, redirect, url_for, session, flash, Response, jsonify, make_response

app = Flask(__name__)
app.secret_key = (os.environ.get('FLASK_SECRET_KEY') or __import__('secrets').token_hex(32))
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('KOYEB_APP_NAME') is not None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')
USERS_FILE = os.path.join(DATA_DIR, 'users.json')
SESSIONS_FILE = os.path.join(DATA_DIR, 'sessions.json')
STATS_FILE = os.path.join(DATA_DIR, 'stats.json')
SETTINGS_FILE = os.path.join(DATA_DIR, 'settings.json')
_lock = threading.RLock()

os.makedirs(DATA_DIR, exist_ok=True)

def _load(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default

def _save(path, data):
    with _lock:
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

def get_users():
    return _load(USERS_FILE, [])

def save_users(users):
    _save(USERS_FILE, users)

def get_sessions():
    return _load(SESSIONS_FILE, [])

def save_sessions(sessions):
    _save(SESSIONS_FILE, sessions)

def get_stats():
    return _load(STATS_FILE, {'lines': {}, 'stops': {}, 'user_lines': {}, 'user_stops': {}, 'total_launches': 0, 'total_time': 0})

def save_stats(stats):
    _save(STATS_FILE, stats)

def get_settings():
    return _load(SETTINGS_FILE, {'launcher_download_url': '', 'launcher_version': '1.0.0'})

def get_prague_time():
    return datetime.now(ZoneInfo('Europe/Prague')).replace(tzinfo=None)

def find_user(discord_id=None, email=None):
    users = get_users()
    for u in users:
        if discord_id and str(u.get('discord_id')) == str(discord_id):
            return u
        if email and str(u.get('email', '')).lower() == str(email).lower():
            return u
    return None

def ensure_user(discord_id=None, email=None, nick=None, role='User'):
    users = get_users()
    u = find_user(discord_id=discord_id, email=email)
    if u:
        if nick and nick != u.get('nick'):
            u['nick'] = nick
            save_users(users)
        return u
    uid = 1
    if users:
        uid = max([int(x.get('id', 0) or 0) for x in users]) + 1
    app_id = 1000 + uid if discord_id else 2000 + uid
    u = {
        'id': uid,
        'app_id': app_id,
        'discord_id': discord_id or '',
        'email': email or '',
        'nick': nick or 'Uživatel',
        'role': role,
        'avatar_url': '',
        'launch_count': 0,
        'total_time': 0,
        'is_banned': False,
        'is_deleted': False,
        'registered_at': get_prague_time().strftime('%d.%m.%Y %H:%M'),
        'last_active': None,
        'web_session_token': None,
    }
    users.append(u)
    save_users(users)
    return u

def current_user():
    token = request.cookies.get('web_session_token') or session.get('token')
    if not token:
        return None
    users = get_users()
    for u in users:
        if u.get('web_session_token') == token:
            return u
    return None

def require_auth():
    u = current_user()
    if not u:
        return None, redirect(url_for('login', next=request.path))
    return u, None

def login_user(u):
    token = str(uuid.uuid4())
    u['web_session_token'] = token
    users = get_users()
    for i, existing in enumerate(users):
        if str(existing.get('id')) == str(u.get('id')):
            users[i] = u
            break
    save_users(users)
    session['token'] = token
    session['user_id'] = u.get('id')
    session.permanent = True
    return token

def logout_user():
    token = session.get('token')
    if token:
        users = get_users()
        for u in users:
            if u.get('web_session_token') == token:
                u['web_session_token'] = None
                break
        save_users(users)
    session.clear()

CSS = '''
:root{--bg:#05070f;--navy:#0a1230;--blue:#2f6bff;--cyan:#38d6ff;--yellow:#ffc933;--green:#35d07f;--red:#ff6b6b;--text:#eaf0ff;--muted:#9fb0d6;--glass:rgba(255,255,255,.06);--glass-border:rgba(255,255,255,.14);--ease:cubic-bezier(.2,.7,.2,1)}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth}
body{background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;line-height:1.55;overflow-x:hidden;min-height:100vh}
a{color:inherit;text-decoration:none}
button,input,select{font:inherit;color:inherit}
button{cursor:pointer;background:none;border:0}
h1,h2,h3{line-height:1.1;letter-spacing:-.02em}
.wrap{max-width:1180px;margin:0 auto;padding:0 5vw}
.grad{background:linear-gradient(90deg,var(--blue),var(--cyan));-webkit-background-clip:text;background-clip:text;color:transparent}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
.aurora{position:fixed;inset:0;z-index:-1;pointer-events:none;overflow:hidden}
.aurora span{position:absolute;border-radius:50%;filter:blur(120px)}
.aurora .a{width:60vw;height:60vw;left:-15vw;top:-15vw;background:rgba(47,107,255,.30);animation:drift 40s ease-in-out infinite alternate}
.aurora .b{width:55vw;height:55vw;right:-20vw;top:25vh;background:rgba(14,36,140,.45);animation:drift 50s ease-in-out infinite alternate-reverse}
.aurora .c{width:45vw;height:45vw;left:20vw;bottom:-25vw;background:rgba(47,107,255,.18)}
.aurora .d{width:30vw;height:30vw;right:5vw;bottom:-10vw;background:rgba(53,208,127,.07)}
.aurora .e{width:28vw;height:28vw;left:2vw;top:55vh;background:rgba(255,201,51,.05)}
@keyframes drift{to{transform:translate(6vw,4vh)}}
html.lite .aurora span{animation:none!important;filter:blur(70px)}
.eyebrow{display:inline-flex;align-items:center;gap:8px;padding:6px 14px;border-radius:999px;background:var(--glass);border:1px solid var(--glass-border);font-size:.82rem;color:var(--muted);margin-bottom:16px}
.eyebrow i{width:8px;height:8px;border-radius:50%;background:var(--green);box-shadow:0 0 10px var(--green)}
.kicker{display:flex;justify-content:center;align-items:center;gap:12px;margin-bottom:16px;font-size:.76rem;font-weight:700;letter-spacing:.16em;text-transform:uppercase;color:var(--cyan)}
.kicker::before,.kicker::after{content:"";width:28px;height:2px;border-radius:2px;background:linear-gradient(90deg,var(--blue),var(--cyan))}
.kicker::after{background:linear-gradient(270deg,var(--blue),var(--cyan))}
.hero{padding-top:110px;padding-bottom:26px;text-align:center}
.hero h1{font-size:clamp(2.1rem,5.6vw,3.6rem);margin-bottom:14px}
.hero .lead{color:var(--muted);max-width:640px;margin:0 auto;font-size:1.05rem}
.hero>*{animation:pgUp .7s var(--ease) both}
@keyframes pgUp{from{opacity:0;transform:translateY(24px)}}
.pg-card{padding:26px;border-radius:30px;background:var(--glass);border:1px solid var(--glass-border);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px)}
.btn-main{position:relative;overflow:hidden;display:inline-flex;align-items:center;justify-content:center;gap:10px;padding:14px 30px;border-radius:999px;font-weight:800;background:linear-gradient(135deg,var(--blue),var(--cyan));color:#031028;box-shadow:0 10px 36px rgba(47,107,255,.4);transition:transform .3s var(--ease),box-shadow .3s,opacity .3s}
.btn-main:hover{transform:translateY(-2px);box-shadow:0 16px 44px rgba(47,107,255,.55)}
.btn-ghost{display:inline-flex;align-items:center;justify-content:center;gap:9px;padding:12px 22px;border-radius:999px;background:var(--glass);border:1px solid var(--glass-border);font-weight:700;font-size:.92rem;transition:background .25s,border-color .25s,transform .3s var(--ease)}
.btn-ghost:hover{background:rgba(255,255,255,.14);border-color:rgba(56,214,255,.5);transform:translateY(-2px)}
.pillb{padding:8px 16px;border-radius:999px;background:var(--glass);border:1px solid var(--glass-border);font-weight:700;font-size:.88rem;color:var(--muted);transition:all .25s}
.pillb:hover{background:rgba(255,255,255,.12);color:var(--text)}
.stats-kpi{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:16px;margin:24px 0}
.kpi-card{background:var(--glass);border:1px solid var(--glass-border);border-radius:20px;padding:22px;display:flex;align-items:center;justify-content:space-between}
.kpi-card .v{font-size:2rem;font-weight:800;color:var(--cyan)}
.kpi-card .l{color:var(--muted);font-size:.85rem;font-weight:600}
.kpi-card .ic{width:44px;height:44px;border-radius:12px;background:rgba(56,189,248,.12);display:flex;align-items:center;justify-content:center;color:var(--cyan);font-size:1.2rem}
.stats-table{width:100%;border-collapse:collapse;font-size:.9rem}
.stats-table th{text-align:left;padding:10px 12px;color:var(--muted);font-weight:700;text-transform:uppercase;letter-spacing:.06em;border-bottom:1px solid var(--glass-border)}
.stats-table td{padding:10px 12px;border-bottom:1px solid rgba(51,65,85,.5)}
.stats-table tr:hover td{background:rgba(255,255,255,.02)}
.badge{display:inline-block;padding:2px 8px;border-radius:6px;font-size:.75rem;font-weight:700}
.badge-blue{background:rgba(56,189,248,.15);color:var(--cyan);border:1px solid rgba(56,189,248,.3)}
.badge-green{background:rgba(53,208,127,.15);color:var(--green);border:1px solid rgba(53,208,127,.3)}
.badge-yellow{background:rgba(255,201,51,.15);color:var(--yellow);border:1px solid rgba(255,201,51,.3)}
.refresh-btn{background:rgba(56,189,248,.15);border:1px solid rgba(56,189,248,.35);color:var(--cyan);padding:8px 16px;border-radius:8px;font-weight:700;cursor:pointer}
.refresh-btn:hover{background:rgba(56,189,248,.25)}
.empty{color:var(--muted);text-align:center;padding:30px}
.loading{color:var(--muted);text-align:center;padding:30px;font-style:italic}
.pg-foot{margin:34px auto 0;max-width:640px;text-align:center;color:rgba(159,176,214,.7);font-size:.78rem;line-height:1.6;padding:0 5vw 60px}
html.lite *{animation:none!important}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
.ois-nav{position:fixed;top:16px;left:0;right:0;margin-left:auto;margin-right:auto;width:fit-content;width:-moz-fit-content;transform:none;z-index:100;box-sizing:border-box;display:flex;gap:4px;align-items:center;padding:7px;border-radius:999px;background:rgba(255,255,255,.07);border:1px solid var(--glass-border);-webkit-backdrop-filter:blur(20px)saturate(170%);backdrop-filter:blur(20px)saturate(170%);box-shadow:0 10px 40px rgba(0,0,0,.35),inset 0 1px 0 rgba(255,255,255,.12);max-width:calc(100vw-20px);overflow-x:auto;scrollbar-width:none;transition:background .5s,box-shadow .5s}
.ois-nav::-webkit-scrollbar{display:none}
.ois-nav a{position:relative;z-index:1;padding:10px 17px;border-radius:999px;white-space:nowrap;font-size:.9rem;font-weight:600;transition:background .3s,color .3s;color:var(--text);text-decoration:none}
.ois-nav a:not(.active):not(.cta):hover{background:rgba(255,255,255,.1)}
.ois-nav a.active{background:transparent}
.ois-nav a.logo{display:inline-flex;align-items:center;gap:10px;padding:6px 16px 6px 8px;font-weight:800;letter-spacing:-.01em}
.ois-nav a.logo img{width:32px;height:32px;object-fit:contain;border-radius:0;filter:drop-shadow(0 0 10px rgba(56,214,255,.45));transition:transform .3s cubic-bezier(.2,.7,.2,1)}
.ois-nav a.logo:hover img{transform:scale(1.08)}
.ois-nav a.cta{background:rgba(255,255,255,.08);color:#94a3b8;border:1px solid rgba(255,255,255,.14);box-shadow:none;transition:background .3s,color .3s,border-color .3s}
.ois-nav a.cta:hover{background:rgba(255,255,255,.14);color:#fff;border-color:rgba(255,255,255,.24)}
.nav-arr{position:sticky;flex:none;width:0;z-index:5;pointer-events:none;align-self:stretch}
.nav-arr i{position:absolute;top:-7px;bottom:-7px;width:34px;display:flex;align-items:center;font-style:normal;font-size:1.5rem;font-weight:700;color:var(--cyan);opacity:0;transition:opacity .35s cubic-bezier(.2,.7,.2,1)}
.nav-arr.l{left:0}.nav-arr.l i{left:-7px;padding-left:10px;border-radius:999px 0 0 999px;background:linear-gradient(90deg,#0a1230 30%,transparent)}
.nav-arr.r{right:0}.nav-arr.r i{right:-7px;justify-content:flex-end;padding-right:10px;border-radius:0 999px 999px 0;background:linear-gradient(270deg,#0a1230 30%,transparent);animation:nudge 1.8s ease-in-out infinite}
@keyframes nudge{0%,100%{transform:none}50%{transform:translateX(4px)}}
.gearbtn{width:36px;height:36px;border-radius:50%;display:flex;align-items:center;justify-content:center;background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.14);color:var(--text);cursor:pointer;transition:transform .3s cubic-bezier(.2,.7,.2,1),background .3s;margin-left:4px}
.gearbtn:hover{background:rgba(255,255,255,.15);transform:rotate(45deg)}
.gearbtn svg{width:18px;height:18px}
.acct{order:98;display:flex;align-items:center;gap:9px;margin-left:4px;padding:3px;border-radius:999px;border:0;background:transparent;color:var(--text);font:inherit;font-weight:700;font-size:.88rem;cursor:pointer;z-index:2;transition:transform .3s cubic-bezier(.2,.7,.2,1)}
.acct:active{transform:scale(.92)}
.acct .av{display:flex;align-items:center;justify-content:center;flex:none;width:34px;height:34px;border-radius:50%;overflow:hidden;background:#3a4252;color:#8e97a8;font-weight:800;transition:box-shadow .4s cubic-bezier(.2,.7,.2,1)}
.acct .av svg{width:100%;height:100%;margin-top:4px}
.acct .av img{width:100%;height:100%;object-fit:cover;display:block}
.acct .av.big{width:44px;height:44px}
.acct.in{background:rgba(8,12,28,.92);border:1px solid rgba(255,255,255,.1);padding:4px 18px 4px 4px;box-shadow:0 6px 24px rgba(0,0,0,.35)}
.acct.in .av{background:linear-gradient(135deg,#1c2a55,#0b1229);color:#fff;animation:ringc 6s linear infinite}
.acct .an{max-width:130px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:700;font-size:.95rem;color:#fff}
@keyframes ringc{0%,100%{box-shadow:0 0 0 3px #7fdcff,0 0 18px rgba(127,220,255,.65)}25%{box-shadow:0 0 0 3px #2f6bff,0 0 18px rgba(47,107,255,.7)}50%{box-shadow:0 0 0 3px #17358f,0 0 16px rgba(23,53,143,.85)}75%{box-shadow:0 0 0 3px #2f6bff,0 0 18px rgba(47,107,255,.7)}}
.acct-menu{position:fixed;z-index:120;top:calc(env(safe-area-inset-top,0px) + 78px);right:max(12px,calc(50% - 600px));width:270px;padding:14px;border-radius:22px;background:rgba(10,18,48,.82);-webkit-backdrop-filter:blur(22px)saturate(160%);backdrop-filter:blur(22px)saturate(160%);border:1px solid var(--glass-border);box-shadow:0 20px 60px rgba(0,0,0,.5);opacity:0;transform:translateY(-8px)scale(.98);transition:opacity .3s cubic-bezier(.2,.7,.2,1),transform .3s cubic-bezier(.2,.7,.2,1);pointer-events:none}
.acct-menu.on{opacity:1;transform:none;pointer-events:auto}
.am-head{display:flex;align-items:center;gap:12px;padding:6px 6px 14px;border-bottom:1px solid var(--glass-border);margin-bottom:8px}
.am-head b{display:block;color:#fff}.am-head small{color:var(--muted);font-size:.78rem}
.acct-menu a,.acct-menu button{display:block;width:100%;padding:11px 12px;border-radius:12px;border:0;background:none;color:var(--text);font:inherit;text-align:left;text-decoration:none;cursor:pointer}
.acct-menu a:hover,.acct-menu button:hover{background:rgba(255,255,255,.08)}
.acct-menu #acctOut{color:#ff8d9b}
.nav-burger{display:none}
.msheet{display:none}
@media(max-width:1240px){
.ois-nav{left:12px;right:12px;margin-left:0;margin-right:0;transform:none;max-width:none;width:auto;justify-content:space-between;overflow:visible;padding:6px}
.ois-nav a:not(.logo),.nav-arr{display:none!important}
.nav-burger{display:flex;align-items:center;gap:12px;order:5;margin-left:auto;padding:9px 12px 9px 18px;border-radius:999px;border:1px solid var(--glass-border);background:rgba(255,255,255,.09);color:var(--text);font:inherit;font-weight:700;font-size:.95rem;cursor:pointer}
.acct{order:7;margin-left:8px}
.acct-menu{right:12px}
.nb-ico{display:flex;flex-direction:column;gap:4px;width:18px}
.nb-ico i{display:block;height:2px;border-radius:2px;background:var(--cyan);transition:transform .35s cubic-bezier(.2,.7,.2,1),opacity .25s}
.ois-nav.open .nb-ico i:nth-child(1){transform:translateY(3px) rotate(45deg)}
.ois-nav.open .nb-ico i:nth-child(2){transform:translateY(-3px) rotate(-45deg)}
.msheet{display:flex;flex-direction:column;position:fixed;inset:0;z-index:99;padding:92px 16px 24px;overflow-y:auto;background:rgba(5,7,15,.88);-webkit-backdrop-filter:blur(26px)saturate(160%);backdrop-filter:blur(26px)saturate(160%);opacity:0;visibility:hidden;transition:opacity .35s cubic-bezier(.2,.7,.2,1),visibility 0s .35s}
.msheet.open{opacity:1;visibility:visible;transition:opacity .35s cubic-bezier(.2,.7,.2,1)}
.msheet a{padding:14px 20px;border-radius:16px;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.1);font-weight:700;display:block;margin-bottom:8px;color:var(--text);text-decoration:none}
}
@media(max-width:520px){
.acct .an{display:none}
.acct.in{padding:3px;background:none}
.ois-nav a.logo{font-size:0;gap:0;padding:4px}
}

'''

NAV_HTML = '''
<nav class="ois-nav" id="oisNav">
  <a class="logo" href="/"><svg viewBox="0 0 48 48"><g stroke="#fff" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" fill="none"><path d="M7 23 24 8l17 15"/><path d="M12 20v19h24V20"/></g><rect x="20" y="27" width="8" height="12" rx="2" fill="#3b82ff"/></svg><b>OIS IDPK</b></a>
  <a href="/" data-r="home">Domů</a>
  <a href="/mapa" data-r="mapa">Mapa</a>
  <a href="/stats" data-r="stats">Statistiky</a>
  <a href="/podpora" data-r="podpora">Podpora</a>
  <a href="/ucet" data-r="ucet" class="cta">Účet</a>
  <span class="nav-arr l"><i>‹</i></span><span class="nav-arr r"><i>›</i></span>
  <button class="gearbtn" id="setBtn" type="button" aria-label="Nastavení" onclick="location.href='/ucet'"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" aria-hidden="true"><path d="M10.39 4.78 L10.68 1.89 L13.32 1.89 L13.61 4.78 L15.96 5.75 L18.22 3.91 L20.09 5.78 L18.25 8.04 L19.22 10.39 L22.11 10.68 L22.11 13.32 L19.22 13.61 L18.25 15.96 L20.09 18.22 L18.22 20.09 L15.96 18.25 L13.61 19.22 L13.32 22.11 L10.68 22.11 L10.39 19.22 L8.04 18.25 L5.78 20.09 L3.91 18.22 L5.75 15.96 L4.78 13.61 L1.89 13.32 L1.89 10.68 L4.78 10.39 L5.75 8.04 L3.91 5.78 L5.78 3.91 L8.04 5.75Z"/><circle cx="12" cy="12" r="3.1"/></svg></button>
  <button class="acct" id="acctBtn" type="button" aria-label="Účet" aria-haspopup="true" aria-expanded="false"><span class="av" id="acctAv"><svg viewBox="0 0 48 48"><use href="#ic-user" width="48" height="48"/></svg></span><span class="an" id="acctName" hidden></span></button>
  <button class="nav-burger" id="navBurger" type="button" aria-expanded="false" aria-controls="menuSheet"><span id="navLabel">Menu</span><span class="nb-ico" aria-hidden="true"><i></i><i></i></span></button>
</nav>
<div class="msheet" id="menuSheet">
  <a href="/">Domů</a>
  <a href="/mapa">Mapa</a>
  <a href="/stats">Statistiky</a>
  <a href="/podpora">Podpora</a>
  <a href="/ucet">Účet</a>
</div>
<div class="acct-menu" id="acctMenu" hidden role="menu">
  <div class="am-head"><span class="av big" id="acctAv2"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:24px;height:24px;"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg></span><div><b id="acctName2">Nepřihlášen</b><small id="acctSub">Přihlášen přes DataCoreBot</small></div></div>
  <a href="/ucet" id="acctLink" role="menuitem">můj účet</a>
  <a href="#/stats" id="acctStatsLink" role="menuitem">Moje statistiky</a>
  <button type="button" role="menuitem" onclick="document.getElementById('acctMenu').hidden=true;document.dispatchEvent(new KeyboardEvent('keydown',{key:'k',ctrlKey:true}))">🔍 Rychlé hledání (Ctrl+K)</button>
  <button type="button" id="acctOut" role="menuitem">Odhlásit se</button>
</div>
<svg width="0" height="0" style="position:absolute" aria-hidden="true"><symbol id="ic-user" viewBox="0 0 24 24"><circle cx="12" cy="8" r="4"/><path d="M4 21c0-4.4 3.6-7 8-7s8 2.6 8 7"/></symbol></svg>
'''

JS_COMMON = '''
<script>
(function(){
  const nav=document.getElementById('oisNav');
  const pill=document.querySelector('.nav-pill');
  const burger=document.getElementById('navBurger');
  const sheet=document.getElementById('menuSheet');
  const btn=document.getElementById('acctBtn');
  const av=document.getElementById('acctAv');
  const nm=document.getElementById('acctName');
  const menu=document.getElementById('acctMenu');
  const av2=document.getElementById('acctAv2');
  const nm2=document.getElementById('acctName2');
  const ghost='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:20px;height:20px;"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>';
  let user=null;
  function paint(el,u){
    if(!el)return;
    el.innerHTML='';
    if(u&&u.avatar){
      const im=new Image();im.alt='';im.referrerPolicy='no-referrer';im.src=u.avatar;
      im.onerror=function(){el.textContent=(u.name||'?').trim().charAt(0).toUpperCase();};
      el.appendChild(im);
    }else if(u){el.textContent=(u.name||'?').trim().charAt(0).toUpperCase();}else{el.innerHTML=ghost;}
  }
  function render(u){
    user=u&&u.name?u:null;
    if(btn)btn.classList.toggle('in',!!user);
    paint(av,user);paint(av2,user);
    if(nm){nm.hidden=!user;nm.textContent=user?user.name:'';}
    if(nm2){nm2.textContent=user?user.name:'Nepřihlášen';}
    if(btn)btn.setAttribute('aria-label',user?'Účet: '+user.name:'Přihlásit se');
    if(!user&&menu)closeMenu();
  }
  function openMenu(){if(!menu)return;menu.hidden=false;requestAnimationFrame(function(){menu.classList.add('on');});btn&&btn.setAttribute('aria-expanded','true');}
  function closeMenu(){if(!menu)return;menu.classList.remove('on');btn&&btn.setAttribute('aria-expanded','false');setTimeout(function(){if(!menu.classList.contains('on'))menu.hidden=true;},300);}
  if(btn){btn.addEventListener('click',function(e){e.stopPropagation();if(!user){window.location.href='/login';return;}menu&&(menu.classList.contains('on')?closeMenu():openMenu());});}
  document.addEventListener('click',function(e){if(menu&&menu.classList.contains('on')&&!menu.contains(e.target))closeMenu();});
  const setBtn=document.getElementById('setBtn');
  if(setBtn){setBtn.addEventListener('click',function(){window.location.href='/ucet';});}
  const outBtn=document.getElementById('acctOut');
  if(outBtn){outBtn.addEventListener('click',function(){fetch('/api/auth/logout',{method:'POST',credentials:'include'}).then(function(){try{localStorage.removeItem('ois-session');}catch(_){}window.location.reload();});});}
  if(burger&&sheet){burger.addEventListener('click',function(){const open=!sheet.classList.contains('open');sheet.classList.toggle('open',open);nav.classList.toggle('open',open);burger.setAttribute('aria-expanded',open?'true':'false');});}
  try{const cached=localStorage.getItem('ois-session');if(cached){const p=JSON.parse(cached);if(p&&p.name&&(Date.now()-(p.ts||0)<30*86400000))render(p);}}catch(_){}
  fetch('/api/auth/me',{credentials:'include'}).then(function(r){if(r.ok)return r.json();return null;}).then(function(res){if(res&&res.status==='success'&&res.name){const u={name:res.name,avatar:res.avatar||null};try{localStorage.setItem('ois-session',JSON.stringify({name:u.name,avatar:u.avatar,ts:Date.now()}));}catch(_){}render(u);}}).catch(function(){});
})();
</script>
'''

def render_page(title, body, user=None):
    return '''<!DOCTYPE html>
<html lang="cs">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#05070f">
<meta name="color-scheme" content="dark">
<title>''' + title + ''' | OIS IDPK</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Ctext y='.9em' font-size='88'%3E%F0%9F%91%A4%3C/text%3E%3C/svg%3E">
<style>''' + CSS + '''</style>
</head>
<body>
<div class="aurora"><span class="a"></span><span class="b"></span><span class="c"></span><span class="d"></span><span class="e"></span></div>
''' + NAV_HTML + '''
<main class="wrap">
''' + body + '''
</main>
<div class="pg-foot">OIS IDPK &mdash; Interní aplikace &middot; DataCoreBot</div>
''' + JS_COMMON + '''
</body>
</html>'''

@app.route('/')
def home():
    u = current_user()
    body = '''
<div class="hero">
  <div class="eyebrow"><i></i><span>OIS IDPK &mdash; interní systém</span></div>
  <div class="kicker">Palubní počítač &bull; Web &bull; Mobil</div>
  <h1>Vítejte <span class="grad">OIS IDPK</span></h1>
  <p class="lead">Centrální rozcestník pro palubní počítač, webovou aplikaci a mobilní verzi.</p>
</div>
<div class="stats-kpi" id="kpi">
  <div class="loading">Načítání statistik…</div>
</div>
'''
    return render_page('Domů', body, user=u)

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = (request.form.get('email') or request.json.get('email') if request.is_json else request.form.get('email', '') or '').strip().lower()
        nick = (request.form.get('nick') or '').strip() or email.split('@')[0] if email else 'Uživatel'
        u = ensure_user(email=email, nick=nick)
        login_user(u)
        nxt = request.form.get('next') or request.args.get('next') or '/'
        return redirect(nxt)
    body = '''
<div class="hero" style="padding-top:60px;">
  <div class="kicker">Přihlášení</div>
  <h1>Přihlásit se</h1>
  <p class="lead">Zadejte e-mail a přezdívku pro přístup k účtu.</p>
</div>
<div class="pg-card" style="max-width:420px;margin:0 auto;">
  <form method="POST" action="/login">
    <div style="margin-bottom:16px;"><label style="display:block;margin-bottom:7px;font-size:.74rem;font-weight:800;letter-spacing:.12em;text-transform:uppercase;color:var(--muted);">E-mail</label><input class="inp" name="email" type="email" placeholder="jan@novak.cz" required></div>
    <div style="margin-bottom:16px;"><label style="display:block;margin-bottom:7px;font-size:.74rem;font-weight:800;letter-spacing:.12em;text-transform:uppercase;color:var(--muted);">Přezdívka</label><input class="inp" name="nick" type="text" placeholder="Vaše přezdívka"></div>
    <button class="btn-main" type="submit">Přihlásit se</button>
  </form>
</div>
'''
    return render_page('Přihlášení', body)

@app.route('/logout')
def logout():
    logout_user()
    return redirect('/')

@app.route('/ucet')
def ucet():
    u, redir = require_auth()
    if redir:
        return redir
    body = '''
<div class="hero">
  <div class="eyebrow"><i></i><span>Nastavení účtu</span></div>
  <div class="kicker">Můj účet &bull; Moje statistiky</div>
  <h1>''' + (u.get('nick') or 'Uživatel') + '''</h1>
  <p class="lead">Spravujte svůj profil, přihlášená zařízení a upozornění.</p>
</div>
<div class="acc" style="margin-top:30px;">
  <div class="col side">
    <div class="acard">
      <div class="ahead"><h2><svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="8" r="4"/><path d="M4 21c0-4.4 3.6-7 8-7s8 2.6 8 7"/></svg>Profil</h2></div>
      <div style="text-align:center;margin-bottom:18px;"><div class="avatar" style="width:112px;height:112px;margin:0 auto 12px;"><svg class="ic" viewBox="0 0 24 24" width="56" height="56"><circle cx="12" cy="8" r="4"/><path d="M4 21c0-4.4 3.6-7 8-7s8 2.6 8 7"/></svg></div><div class="nickbig">''' + (u.get('nick') or 'Uživatel') + '''</div><div class="idchip"><b>#''' + str(u.get('app_id')) + '''</b> <button style="background:none;border:none;color:var(--cyan);cursor:pointer;">Kopírovat</button></div></div>
      <div class="fld"><label>Přezdívka</label><input class="inp" value="''' + (u.get('nick') or '') + '''"></div>
      <div class="fld"><label>E-mail</label><input class="inp" value="''' + (u.get('email') or '') + '''"></div>
      <button class="btn-main" style="width:100%;margin-top:10px;">Uložit profil</button>
    </div>
  </div>
  <div class="col">
    <div class="acard">
      <div class="ahead"><h2><svg class="ic" viewBox="0 0 24 24"><rect x="4" y="3" width="16" height="15" rx="3"/><path d="M4 11h16M8 21v-3M16 21v-3"/><circle cx="8" cy="15" r="1"/><circle cx="16" cy="15" r="1"/></svg>Moje statistiky</h2></div>
      <div class="sum" style="margin-bottom:18px;">
        <div><b>''' + str(u.get('launch_count', 0)) + '''</b><small>Spuštění</small></div>
        <div><b>''' + str((u.get('total_time') or 0)//60) + '''h</b><small>Celkový čas</small></div>
        <div><b>''' + str(u.get('role', 'User')) + '''</b><small>Role</small></div>
      </div>
      <div class="empty">Podrobné statistiky linek a zastávek jsou k dispozici na stránce Statistiky.</div>
    </div>
  </div>
</div>
'''
    return render_page('Můj účet', body, user=u)

@app.route('/stats')
def stats():
    u = current_user()
    stats = get_stats()
    lines = sorted(stats.get('lines', {}).items(), key=lambda x: x[1], reverse=True)[:10]
    stops = sorted(stats.get('stops', {}).items(), key=lambda x: x[1], reverse=True)[:10]
    body = '''
<div class="hero">
  <div class="eyebrow"><i></i><span>Statistiky v reálném čase</span></div>
  <div class="kicker">Přehled provozu</div>
  <h1>Statistiky <span class="grad">OIS IDPK</span></h1>
  <p class="lead">Celkové údaje o vozidlech, aktivních spojů a provozu.</p>
</div>
<div class="stats-kpi" id="kpi">
  <div class="kpi-card"><div class="ic">&#128197;</div><div><div class="l">Celkových spuštění</div><div class="v">''' + str(stats.get('total_launches', 0)) + '''</div></div></div>
  <div class="kpi-card"><div class="ic">&#128198;</div><div><div class="l">Celkových hodin</div><div class="v">''' + str((stats.get('total_time', 0)//60)) + '''</div></div></div>
  <div class="kpi-card"><div class="ic">&#128194;</div><div><div class="l">Odjetých linek</div><div class="v">''' + str(len(lines)) + '''</div></div></div>
  <div class="kpi-card"><div class="ic">&#128197;</div><div><div class="l">Vyhlášení zastávek</div><div class="v">''' + str(sum(stats.get('stops', {}).values())) + '''</div></div></div>
</div>
<div class="stats-section" style="margin-bottom:30px;">
  <h2><svg class="pg-ic" viewBox="0 0 24 24"><path d="M3 3v18h18V3H3z"/><path d="M19 9H5V5h14z"/></svg>Nejvíce odjetých linek</h2>
  <table class="stats-table"><thead><tr><th>Linka</th><th>Počet odjetí</th></tr></thead><tbody id="tbl-lines">
''' + ''.join('<tr><td>' + l + '</td><td class="badge badge-blue">' + str(c) + '×</td></tr>' for l, c in lines) + ('<tr><td colspan="2" class="empty">Žádná data</td></tr>' if not lines else '') + '''
</tbody></table>
</div>
<div class="stats-section">
  <h2><svg class="pg-ic" viewBox="0 0 24 24"><circle cx="12" cy="8" r="7"/><polyline points="8.21 13.89 7 23 13 23 13 23 17.16 15.89 16 23 19 23"/></svg>Vyhlášené zastávky</h2>
  <table class="stats-table"><thead><tr><th>Zastávka</th><th>Počet vyhlášení</th></tr></thead><tbody id="tbl-stops">
''' + ''.join('<tr><td>' + s + '</td><td class="badge badge-green">' + str(c) + '×</td></tr>' for s, c in stops) + ('<tr><td colspan="2" class="empty">Žádná data</td></tr>' if not stops else '') + '''
</tbody></table>
</div>
<div style="text-align:center;margin-top:24px"><button class="refresh-btn" onclick="location.reload()">Obnovit data</button></div>
'''
    return render_page('Statistiky', body, user=u)

@app.route('/podpora')
def podpora():
    u = current_user()
    body = '''
<div class="hero">
  <div class="eyebrow"><i></i><span>Hlášení chyb &amp; dotazy</span></div>
  <div class="kicker">Podpora</div>
  <h1>Podpora <span class="grad">OIS IDPK</span></h1>
  <p class="lead">Napište nám a zpráva se předá administrátorům.</p>
</div>
<div class="pg-card" style="max-width:760px;margin:0 auto;">
  <form id="supportForm" style="display:grid;gap:16px;">
    <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:10px;">
      <button class="sp-t" type="button" data-type="BUG"><div class="ti"><svg viewBox="0 0 24 24" width="20" height="20"><circle cx="12" cy="12" r="9"/><path d="M15 9l-6 6M9 9l6 6"/></svg></div><b>Chyba</b><small>Nahlásit problém</small></button>
      <button class="sp-t" type="button" data-type="DOTAZ"><div class="ti"><svg viewBox="0 0 24 24" width="20" height="20"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></svg></div><b>Dotaz</b><small>Zeptejte se</small></button>
      <button class="sp-t" type="button" data-type="NÁPAD"><div class="ti"><svg viewBox="0 0 24 24" width="20" height="20"><path d="M9 18h6M10 21h4M12 3a6 6 0 00-3.5 10.9c.6.5 1 1.2 1 2.1h5c0-.9.4-1.6 1-2.1A6 6 0 0012 3z"/></svg></div><b>Nápad</b><small>Návrh vylepšení</small></button>
    </div>
    <div class="fld"><label>Předmět</label><input class="inp" id="subj" placeholder="Stručný předmět zprávy" required></div>
    <div class="fld"><label>Zpráva</label><textarea class="inp" id="msg" placeholder="Popište co se stalo…" required></textarea></div>
    <div style="display:flex;gap:10px;">
      <button class="btn-main" type="submit">Odeslat zprávu</button>
    </div>
    <div id="supportResult" style="margin-top:12px;color:var(--green);font-weight:600;"></div>
  </form>
</div>
'''
    return render_page('Podpora', body, user=u)

@app.route('/download')
def download():
    settings = get_settings()
    u = current_user()
    body = '''
<div class="hero">
  <div class="eyebrow"><i></i><span>Stažení</span></div>
  <div class="kicker">Ke stažení</div>
  <h1>Stáhnout <span class="grad">launcher</span></h1>
  <p class="lead">Oficiální instalační balíček OIS IDPK Launcher pro Windows.</p>
</div>
<div class="pg-card" style="max-width:560px;margin:0 auto;">
  <div style="margin-bottom:18px;"><div class="fld"><label>Verze launcheru</label><div style="font-weight:700;color:var(--cyan);">''' + (settings.get('launcher_version') or '1.0.0') + '''</div></div></div>
  ''' + (('<a href="' + settings.get('launcher_download_url') + '" class="btn-main" style="width:100%;">Stáhnout OIS IDPK Launcher</a>' if settings.get('launcher_download_url') else ('<div class="empty">Stáhnutí není aktuálně k dispozici.</div>' if not u else '<div class="empty">Nastavte URL launcheru v nastavení.</div>'))) + '''
</div>
'''
    return render_page('Stažení', body, user=u)

@app.route('/mobilni-app')
def mobilni_app():
    u = current_user()
    body = '''
<div class="hero">
  <div class="eyebrow"><i></i><span>Mobilní verze</span></div>
  <div class="kicker">Mobilní aplikace</div>
  <h1>Mobilní <span class="grad">aplikace</span></h1>
  <p class="lead">OIS IDPK v telefonu &mdash; linky, zastávky a spouštění jízd.</p>
</div>
<div class="pg-card" style="max-width:760px;margin:0 auto;">
  <p>Přihlaste se pro přístup k mobilní verzi.</p>
  <a href="/login?next=/mobilni-app" class="btn-main" style="width:100%;">Přihlásit se</a>
</div>
'''
    return render_page('Mobilní aplikace', body, user=u)

@app.route('/api/auth/me', methods=['GET'])
def api_auth_me():
    u = current_user()
    if u:
        return jsonify({'status': 'success', 'name': u.get('nick'), 'avatar': u.get('avatar_url') or None, 'id': u.get('id'), 'role': u.get('role')})
    return jsonify({'status': 'error', 'reason': 'not_authenticated'}), 401

@app.route('/api/auth/logout', methods=['POST', 'OPTIONS'])
def api_auth_logout():
    if request.method == 'OPTIONS':
        return jsonify({})
    logout_user()
    return jsonify({'status': 'ok'})

@app.route('/api/auth/login', methods=['POST', 'OPTIONS'])
def api_auth_login():
    if request.method == 'OPTIONS':
        return jsonify({})
    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    nick = (data.get('nick') or '').strip() or email.split('@')[0] if email else 'Uživatel'
    if not email:
        return jsonify({'status': 'error', 'message': 'Chybí e-mail.'}), 400
    u = ensure_user(email=email, nick=nick)
    login_user(u)
    resp = jsonify({'status': 'ok', 'user': {'id': u.get('id'), 'nick': u.get('nick'), 'email': u.get('email'), 'role': u.get('role'), 'app_id': u.get('app_id')}})
    resp.set_cookie('web_session_token', u.get('web_session_token'), max_age=30*86400, path='/', httponly=True, samesite='Lax', secure=app.config['SESSION_COOKIE_SECURE'])
    return resp

@app.route('/api/stats/summary', methods=['GET', 'OPTIONS'])
def api_stats_summary():
    if request.method == 'OPTIONS':
        return jsonify({})
    stats = get_stats()
    lines = sorted(stats.get('lines', {}).items(), key=lambda x: x[1], reverse=True)[:10]
    stops = sorted(stats.get('stops', {}).items(), key=lambda x: x[1], reverse=True)[:10]
    users = get_users()
    valid_time = [u for u in users if int(u.get('total_time', 0) or 0) > 0]
    top_time = sorted(valid_time, key=lambda x: int(x.get('total_time', 0) or 0), reverse=True)[:5]
    valid_launch = [u for u in users if int(u.get('launch_count', 0) or 0) > 0]
    top_launch = sorted(valid_launch, key=lambda x: int(x.get('launch_count', 0) or 0), reverse=True)[:5]
    result = {
        'toplines': [[l, c] for l, c in lines],
        'topstops': [[s, c] for s, c in stops],
        'time': [[u.get('nick') or 'Neznámý', round(int(u.get('total_time', 0) or 0) / 60)] for u in top_time],
        'launches': [[u.get('nick') or 'Neznámý', int(u.get('launch_count', 0) or 0)] for u in top_launch],
        'total_lines': sum(stats.get('lines', {}).values()),
        'total_stops': sum(stats.get('stops', {}).values()),
        'total_hours': round(sum(int(u.get('total_time', 0) or 0) for u in users) / 60),
        'total_launches': stats.get('total_launches', 0),
        'total_users': len(users),
        'today': {'top_time_nick': '—', 'top_time_val': 0, 'top_launch_nick': '—', 'top_launch_val': 0}
    }
    return jsonify(result)

@app.route('/api/submit_stats', methods=['POST', 'OPTIONS'])
def api_submit_stats():
    if request.method == 'OPTIONS':
        return jsonify({})
    data = request.get_json(silent=True) or {}
    line = str(data.get('line', '')).strip()
    stops = data.get('stops', [])
    discord_id = str(data.get('discord_id', '')).strip()
    if not line:
        return jsonify({'status': 'error', 'message': 'Chybí parametr linky.'}), 400
    stats = get_stats()
    stats['lines'][line] = int(stats.get('lines', {}).get(line, 0)) + 1
    for s in stops:
        s = str(s).strip()
        if s:
            stats['stops'][s] = int(stats.get('stops', {}).get(s, 0)) + 1
    if discord_id and discord_id not in ('None', ''):
        u = ensure_user(discord_id=discord_id)
        ul = stats.setdefault('user_lines', {}).setdefault(discord_id, {})
        ul[line] = int(ul.get(line, 0)) + 1
        us = stats.setdefault('user_stops', {}).setdefault(discord_id, {})
        for s in stops:
            s = str(s).strip()
            if s:
                us[s] = int(us.get(s, 0)) + 1
        u['launch_count'] = int(u.get('launch_count', 0)) + 1
        save_users(get_users())
    save_stats(stats)
    return jsonify({'status': 'ok', 'line': line})

@app.route('/api/app_ping', methods=['POST', 'OPTIONS'])
def api_app_ping():
    if request.method == 'OPTIONS':
        return jsonify({})
    data = request.get_json(silent=True) or {}
    action = data.get('action', 'ping')
    discord_id = str(data.get('discord_id', '')).strip()
    if discord_id and discord_id not in ('None', ''):
        u = ensure_user(discord_id=discord_id)
        if action == 'start':
            u['launch_count'] = int(u.get('launch_count', 0)) + 1
            u['last_active'] = get_prague_time().strftime('%d.%m.%Y %H:%M:%S')
            stats = get_stats()
            stats['total_launches'] = int(stats.get('total_launches', 0)) + 1
            save_stats(stats)
        elif action == 'stop':
            u['is_online'] = False
        save_users(get_users())
    return jsonify({'status': 'ok', 'action': action})

@app.after_request
def add_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    return response

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)), debug=True)
