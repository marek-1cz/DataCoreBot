import os
import ssl
import time
import json
import urllib.request
import urllib.error
import urllib.parse as _uparse
import threading
import queue
import html

DEPOT_DISCORD_QUEUE = queue.Queue()
NOTIFICATION_DM_QUEUE = queue.Queue()  # {discord_id, email, message, embed_data}
NOTIFICATION_DELIVERY_TRACKER = {}  # {queue_id: {"status": "queued"|"delivered"|"failed", "target": ..., "time": ..., "detail": ...}}

from datetime import datetime, timedelta
from flask import Blueprint, jsonify, Response, request, session, redirect, render_template_string
from zoneinfo import ZoneInfo
import uuid
import math
import re
import http.cookiejar
import sqlite3
import unicodedata
import concurrent.futures

def get_prague_time():
    try:
        return datetime.now(ZoneInfo('Europe/Prague')).replace(tzinfo=None)
    except Exception:
        return datetime.now()

def get_prague_iso():
    try:
        return datetime.now(ZoneInfo('Europe/Prague')).isoformat()
    except Exception:
        return datetime.now().isoformat()

def to_naive_prague(dt):
    """Zaručí převod libovolného datetime (naive, aware nebo ISO string) na naive Prague čas."""
    if not dt:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except Exception:
            return None
    if isinstance(dt, datetime):
        if dt.tzinfo is not None:
            try:
                return dt.astimezone(ZoneInfo('Europe/Prague')).replace(tzinfo=None)
            except Exception:
                return dt.replace(tzinfo=None)
        return dt
    return None

def safe_diff_seconds(t1, t2, default=9999.0):
    """Bezpečně spočítá (t1 - t2).total_seconds() bez výjimky can't subtract offset-naive and offset-aware."""
    d1 = to_naive_prague(t1)
    d2 = to_naive_prague(t2)
    if not d1 or not d2:
        return default
    return (d1 - d2).total_seconds()

try:
    # pyrefly: ignore [missing-import]
    from supabase import create_client
    HAS_SUPABASE = True
except ImportError:
    HAS_SUPABASE = False
    print("[MAPA-WARN] Modul 'supabase' neni dostupny!")

from session_manager import find_user_by_session_token as _sm_find_user_by_session_token


def find_user_by_session_token(db, token):
    """Jednotné ověření přihlášení v mapě.

    Dřív mapa ověřovala jen přes session_manager, zatímco hlavní web (/api/auth/me) používá širší
    logiku (paměťová cache, přímý dotaz na users.web_session_token, launcherové tokeny lt1.*).
    Výsledek: web ukazoval profilovku, ale mapa hlásila „nejste přihlášen“. Teď mapa zkusí všechny cesty.
    """
    if not token:
        return None
    u = None
    try:
        u = _sm_find_user_by_session_token(db, token)
    except Exception:
        u = None
    if u:
        return u
    try:
        from main import get_cached_session_user, _verify_launcher_session_token
        if str(token).startswith("lt1."):
            u = _verify_launcher_session_token(token, db)
        else:
            u = get_cached_session_user(token)
        if u:
            return u
    except Exception:
        pass
    try:
        if db and len(str(token)) >= 16:
            rows = db.table("users").select("*").eq("web_session_token", str(token)).execute().data
            if rows:
                return rows[0]
    except Exception:
        pass
    return None


def _map_session_token():
    """Token přihlášení z cookie (web / admin) nebo z hlavičky Authorization: Bearer / X-Session-Token."""
    try:
        auth_hdr = (request.headers.get('Authorization') or '').strip()
        hdr_tok = auth_hdr[7:].strip() if auth_hdr.lower().startswith('bearer ') else (request.headers.get('X-Session-Token') or '').strip()
        return hdr_tok or request.cookies.get('web_session_token') or request.cookies.get('admin_session_token') or None
    except Exception:
        return None

mapa_bp = Blueprint('mapa_bp', __name__)

SPZ_HOLD_MINUTES      = 8
SPZ_STABLE_TICKS      = 2
SPZ_HIGH_CONFIDENCE_DIST_M = 300  # 3-faktor match = okamzita fajfka (zadne cekani na 2. tik.)
SPZ_REAUDIT_INTERVAL_SEC = 30      # jak casto preverovat UZ overenou (fajfka) SPZ (snizeno pro rychlejsi korekci)
SPZ_AUTO_REFRESH_MIN     = 8       # kazdych N minut proved plny refresh SPZ u vsech aktivnich busu
                                   # (ekvivalent knofliku "Najit SPZ" ale pro vsechny najednou)
SPZ_BEARING_MAX_DIFF     = 75      # max rozdil smer (deg) pro bearing bonus faktor SPZ
SPZ_MIN_MOVE_MINUTES     = 2       # bus musi jet alespon N minut nez se provede prvni SPZ parovani
SPZ_CACHE_FLUSH_SEC      = 300     # jak casto zapisovat spz_cache do Supabase (sekundy) - 5 min
# Stavy (color_class), pri kterych se ZAKAZUJE hledani nove SPZ z Arrivy
SPZ_BLOCKED_COLORS = frozenset({'bg-bug', 'bg-blue', 'bg-purple', 'bg-gray', 'bg-lastpos'})
GHOST_MAX_OFFLINE_MIN = 20
GHOST_DIST_STRICT     = 0.010
DUPLICATE_GRACE_SEC   = 120
DEPOT_CHECK_INTERVAL_SEC = 20  # jak casto kontrolovat vjezd busu do vozovny
DEPOT_ACTIVE_SESSIONS = {}  # {spz: {"id": uuid, "depot_name": str, "arrived_at": str, "is_imprecise": bool}}
# Debounce slovník: bus_id -> {"depot_name": ..., "first_seen": float (time.time()), "spz": ...}
# Vůz se zapíše do depot_history AŽ tehdy, když je v polygonu nepřetržitě 2+ minuty
DEPOT_DEBOUNCE: dict = {}
DEPOT_DEBOUNCE_SEC: int = 120  # 2 minuty
DEPOT_SWITCH_DEBOUNCE: dict = {}
DEPOT_SWITCH_DEBOUNCE_SEC: int = 120  # 2 minuty stabilně v novém polygonu než se přepne vozovna (proti flappingu na hranici)
DEPOT_LEAVE_DEBOUNCE: dict = {}  # bus_id -> {"first_seen": float, "iso": čas prvního okamžiku mimo zónu}
DEPOT_LEAVE_DEBOUNCE_SEC: int = 90  # 90 sekund nepřetržitě mimo polygon než se zapíše odjezd (ochrana proti flappingu a duplicitám)
try:
    SCRIPT_START_TIME = datetime.now(ZoneInfo("Europe/Prague")).replace(tzinfo=None)
except Exception:
    SCRIPT_START_TIME = datetime.now()

# Cesta k GTFS db relativne k tomuto souboru (spolehlivejsi nez working dir)
GTFS_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gtfs_stops.db")

# Tolerance pro parovani SPZ v metrech (presnejsi nez stupne)
ARRIVA_MATCH_DIST_M = 750   # max vzdalenost PVVD pozice od Arriva pozice same SPZ
ARRIVA_STOP_MATCH_M = 400   # max vzdalenost k nejblizsi GTFS zastavce pro krizovou kontrolu

# REPORT SITUACE: kruhovy buffer poslednich anomalii (duplicitni SPZ, spatne prirazeni, atd.)
# Kazdy zaznam: {ts, typ, zprava, data}
_REPORT_SITUACE = []
_REPORT_SITUACE_MAX = 200

def _report_situace(typ, zprava, **data):
    """Zapise anomalii do REPORT SITUACE bufferu (viditelny v logu mapy)."""
    import traceback as _tb
    entry = {
        "ts": datetime.now().isoformat(timespec='seconds'),
        "typ": typ,
        "zprava": zprava,
        "data": data,
    }
    _REPORT_SITUACE.append(entry)
    if len(_REPORT_SITUACE) > _REPORT_SITUACE_MAX:
        _REPORT_SITUACE.pop(0)
    sys_log(f"REPORT {typ}: {zprava} | {data}")

import collections
SYSTEM_LOGS = collections.deque(maxlen=300)

def sys_log(msg):
    try:
        ts = datetime.now(ZoneInfo("Europe/Prague")).strftime("%H:%M:%S")
    except Exception:
        ts = datetime.now().strftime("%H:%M:%S")
    entry = f"[{ts}] {msg}"
    SYSTEM_LOGS.append(entry)
    print(entry, flush=True)


def _spz_debug_log(bus_id, event, spz=None, detail=None, **extra):
    """Zapise podrobny SPZ event do debug bufferu. Neloguje se na stdout pri bezne operaci."""
    entry = {
        "ts": datetime.now().isoformat(timespec='seconds'),
        "bus_id": bus_id,
        "spz": spz,
        "event": event,
        "detail": detail,
    }
    entry.update(extra)
    _SPZ_DEBUG_LOG.append(entry)
    if len(_SPZ_DEBUG_LOG) > _SPZ_DEBUG_LOG_MAX:
        _SPZ_DEBUG_LOG.pop(0)

# === HTML SABLONY ===

HTML_HISTORIE_INDEX = """
<style>
:root {
  --bg: #05070f;
  --navy: #0a1230;
  --blue: #2f6bff;
  --cyan: #38d6ff;
  --yellow: #ffc933;
  --green: #35d07f;
  --red: #ef4444;
  --text: #eaf0ff;
  --muted: #9fb0d6;
  --glass: rgba(15, 23, 42, 0.75);
  --glass-border: rgba(56, 189, 248, 0.2);
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  background: var(--bg);
  color: var(--text);
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  min-height: 100vh;
  padding-bottom: 60px;
}
.aurora-bg {
  position: fixed;
  inset: 0;
  z-index: -1;
  pointer-events: none;
  overflow: hidden;
}
.aurora-bg span {
  position: absolute;
  border-radius: 50%;
  filter: blur(120px);
}
.aurora-bg .a {
  width: 50vw; height: 50vw; left: -10vw; top: -10vw;
  background: rgba(47, 107, 255, 0.18);
  animation: driftA 35s ease-in-out infinite alternate;
}
.aurora-bg .b {
  width: 45vw; height: 45vw; right: -10vw; top: 20vh;
  background: rgba(56, 214, 255, 0.14);
  animation: driftB 30s ease-in-out infinite alternate;
}
@keyframes driftA { 0% { transform: translate(0, 0); } 100% { transform: translate(6vw, 8vh); } }
@keyframes driftB { 0% { transform: translate(0, 0); } 100% { transform: translate(-6vw, -8vh); } }

.hist-container {
  max-width: 1400px;
  margin: 0 auto;
  padding: 30px 20px;
}

/* Header */
.hist-header {
  margin-bottom: 24px;
}
.hist-kicker {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 1.5px;
  text-transform: uppercase;
  color: var(--cyan);
  background: rgba(56, 189, 248, 0.1);
  border: 1px solid rgba(56, 189, 248, 0.3);
  padding: 4px 12px;
  border-radius: 20px;
  margin-bottom: 12px;
}
.hist-title {
  font-size: clamp(24px, 4vw, 36px);
  font-weight: 900;
  letter-spacing: -0.5px;
  background: linear-gradient(90deg, #ffffff, #38d6ff, #a78bfa);
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
  margin-bottom: 8px;
}
.hist-subtitle {
  color: var(--muted);
  font-size: 14px;
  max-width: 650px;
  line-height: 1.5;
}

/* Stats */
.stats-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 12px;
  margin-bottom: 24px;
}
.stat-card {
  background: var(--glass);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: 1px solid var(--glass-border);
  border-radius: 14px;
  padding: 16px 18px;
  transition: transform 0.2s ease, border-color 0.2s ease;
}
.stat-card:hover {
  transform: translateY(-2px);
  border-color: rgba(56, 189, 248, 0.5);
}
.stat-val {
  font-size: 26px;
  font-weight: 900;
  line-height: 1.1;
  margin-bottom: 4px;
}
.stat-lbl {
  color: var(--muted);
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.5px;
}

/* Spotlight Hero Card */
#busSpotlightCard {
  display: none;
  background: linear-gradient(135deg, rgba(15, 23, 42, 0.95), rgba(10, 18, 48, 0.9));
  border: 1.5px solid var(--cyan);
  border-radius: 18px;
  padding: 22px 24px;
  margin-bottom: 24px;
  box-shadow: 0 10px 35px rgba(0, 0, 0, 0.5), 0 0 25px rgba(56, 189, 248, 0.25);
  animation: slideDown 0.35s cubic-bezier(0.16, 1, 0.3, 1);
  position: relative;
}
@keyframes slideDown {
  from { opacity: 0; transform: translateY(-12px); }
  to { opacity: 1; transform: translateY(0); }
}
.spotlight-top {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  flex-wrap: wrap;
  margin-bottom: 16px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
  padding-bottom: 14px;
}
.spotlight-spz-badge {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  background: #facc15;
  color: #05070f;
  font-size: 18px;
  font-weight: 900;
  padding: 6px 14px;
  border-radius: 8px;
  letter-spacing: 0.5px;
  box-shadow: 0 2px 10px rgba(250, 204, 21, 0.3);
}
.spotlight-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 16px;
  margin-bottom: 18px;
}
.spotlight-item {
  background: rgba(0, 0, 0, 0.3);
  border: 1px solid rgba(255, 255, 255, 0.07);
  border-radius: 10px;
  padding: 12px 14px;
}
.spotlight-item-lbl {
  color: var(--muted);
  font-size: 11px;
  text-transform: uppercase;
  margin-bottom: 4px;
}
.spotlight-item-val {
  color: #ffffff;
  font-size: 14px;
  font-weight: 700;
}
.spotlight-actions {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}
.btn-spot-map {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  background: linear-gradient(135deg, #0284c7, #38bdf8);
  color: #05070f;
  font-weight: 800;
  font-size: 13px;
  padding: 10px 18px;
  border-radius: 10px;
  text-decoration: none;
  box-shadow: 0 4px 15px rgba(56, 189, 248, 0.35);
  transition: all 0.2s ease;
}
.btn-spot-map:hover {
  transform: translateY(-2px);
  box-shadow: 0 6px 22px rgba(56, 189, 248, 0.55);
}
.btn-spot-detail {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  background: rgba(30, 41, 59, 0.8);
  border: 1px solid #334155;
  color: #e2e8f0;
  font-weight: 700;
  font-size: 13px;
  padding: 10px 18px;
  border-radius: 10px;
  text-decoration: none;
  transition: all 0.2s ease;
}
.btn-spot-detail:hover {
  background: #334155;
  color: #ffffff;
}

/* Nav Tabs */
.tabs-bar {
  display: flex;
  gap: 8px;
  margin-bottom: 20px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
  padding-bottom: 8px;
}
.tab-btn {
  background: transparent;
  border: none;
  color: var(--muted);
  font-size: 14px;
  font-weight: 700;
  padding: 10px 18px;
  border-radius: 10px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  transition: all 0.2s ease;
}
.tab-btn:hover {
  color: #ffffff;
  background: rgba(255, 255, 255, 0.04);
}
.tab-btn.active {
  background: rgba(56, 189, 248, 0.15);
  border: 1px solid rgba(56, 189, 248, 0.4);
  color: var(--cyan);
}

/* Controls / Search Bar */
.controls-bar {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
  align-items: center;
  margin-bottom: 20px;
  background: var(--glass);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: 1px solid var(--glass-border);
  border-radius: 14px;
  padding: 12px 16px;
}
.search-wrap {
  flex: 1;
  min-width: 240px;
  position: relative;
}
.search-wrap i {
  position: absolute;
  left: 14px;
  top: 50%;
  transform: translateY(-50%);
  color: var(--muted);
}
.search-inp {
  width: 100%;
  background: rgba(0, 0, 0, 0.4);
  border: 1px solid #334155;
  color: #ffffff;
  border-radius: 10px;
  padding: 10px 14px 10px 38px;
  font-size: 13px;
  outline: none;
  transition: border-color 0.2s ease;
}
.search-inp:focus {
  border-color: var(--cyan);
}
.filter-sel {
  background: rgba(0, 0, 0, 0.4);
  border: 1px solid #334155;
  color: #ffffff;
  border-radius: 10px;
  padding: 10px 14px;
  font-size: 13px;
  outline: none;
  cursor: pointer;
}

/* Table styles */
.table-wrap {
  background: var(--glass);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: 1px solid var(--glass-border);
  border-radius: 16px;
  overflow-x: auto;
  box-shadow: 0 10px 30px rgba(0, 0, 0, 0.4);
}
.hist-table {
  width: 100%;
  border-collapse: collapse;
  min-width: 880px;
}
.hist-table th {
  background: rgba(0, 0, 0, 0.4);
  color: var(--cyan);
  font-size: 12px;
  font-weight: 800;
  text-transform: uppercase;
  letter-spacing: 0.5px;
  padding: 14px 16px;
  text-align: left;
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
}
.hist-table td {
  padding: 14px 16px;
  font-size: 13px;
  color: #cbd5e1;
  border-bottom: 1px solid rgba(255, 255, 255, 0.04);
  vertical-align: middle;
}
.hist-table tr:hover td {
  background: rgba(56, 189, 248, 0.03);
}

/* Accordion Depots View */
.depot-cards-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(360px, 1fr));
  gap: 16px;
}
.depot-group-card {
  background: var(--glass);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: 1px solid var(--glass-border);
  border-radius: 16px;
  overflow: hidden;
  transition: all 0.25s ease;
}
.depot-group-card.open {
  border-color: var(--cyan);
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.5);
}
.depot-card-head {
  padding: 16px 18px;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  user-select: none;
  background: rgba(0, 0, 0, 0.2);
}
.depot-card-head:hover {
  background: rgba(56, 189, 248, 0.05);
}
.depot-name-box {
  display: flex;
  align-items: center;
  gap: 10px;
}
.depot-color-pill {
  width: 12px;
  height: 12px;
  border-radius: 50%;
  flex-shrink: 0;
}
.depot-name-txt {
  color: #ffffff;
  font-weight: 800;
  font-size: 15px;
}
.depot-badges-box {
  display: flex;
  align-items: center;
  gap: 8px;
}
.badge-count {
  font-size: 11px;
  font-weight: 800;
  padding: 3px 9px;
  border-radius: 12px;
  white-space: nowrap;
}
.badge-active {
  background: rgba(16, 185, 129, 0.2);
  color: #35d07f;
  border: 1px solid rgba(16, 185, 129, 0.4);
}
.badge-total {
  background: rgba(255, 255, 255, 0.06);
  color: #94a3b8;
  border: 1px solid rgba(255, 255, 255, 0.1);
}
.depot-card-body {
  display: none;
  border-top: 1px solid rgba(255, 255, 255, 0.06);
  padding: 12px 14px;
  background: rgba(0, 0, 0, 0.35);
  max-height: 340px;
  overflow-y: auto;
}
.depot-card-body.open {
  display: block;
}
.depot-entry-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 9px 10px;
  border-radius: 8px;
  margin-bottom: 6px;
  background: rgba(255, 255, 255, 0.02);
  border: 1px solid rgba(255, 255, 255, 0.03);
}
.depot-entry-row:hover {
  background: rgba(255, 255, 255, 0.05);
}
</style>

<div class="aurora-bg">
  <span class="a"></span>
  <span class="b"></span>
</div>

<div class="hist-container">
  <!-- Header -->
  <div class="hist-header">
    <div class="hist-kicker"><i class="fas fa-database"></i> Databáze provozu & historie</div>
    <h1 class="hist-title">Historie autobusů a evidence vozoven</h1>
    <p class="hist-subtitle">Kompletní evidence odjetých spojů, zaznamenaných časů příjezdu a detailních pobytů v jednotlivých vozovnách.</p>
  </div>

  <!-- Stats Grid -->
  <div class="stats-grid" id="statsGrid">
    <div class="stat-card">
      <div class="stat-val" style="color:var(--cyan);" id="statTotal">...</div>
      <div class="stat-lbl"><i class="fas fa-route"></i> Zaznamenaných jízd</div>
    </div>
    <div class="stat-card">
      <div class="stat-val" style="color:var(--yellow);" id="statSpz">...</div>
      <div class="stat-lbl"><i class="fas fa-bus"></i> Unikátních SPZ</div>
    </div>
    <div class="stat-card">
      <div class="stat-val" style="color:var(--green);" id="statActive">...</div>
      <div class="stat-lbl"><i class="fas fa-satellite-dish"></i> Právě v jízdě</div>
    </div>
    <div class="stat-card">
      <div class="stat-val" style="color:#c084fc;" id="statDepots">...</div>
      <div class="stat-lbl"><i class="fas fa-warehouse"></i> Ve vozovnách</div>
    </div>
  </div>

  <!-- Bus Spotlight Card (Vyhledaný autobus - poslední známá data) -->
  <div id="busSpotlightCard">
    <div class="spotlight-top">
      <div>
        <div style="display:flex;align-items:center;gap:12px;margin-bottom:6px;flex-wrap:wrap;">
          <span class="spotlight-spz-badge" id="spotSpz">---</span>
          <span style="color:#94a3b8;font-size:13px;" id="spotModel">Model vozu</span>
          <span id="spotStatusBadge" style="font-size:12px;font-weight:bold;padding:4px 10px;border-radius:20px;"></span>
        </div>
        <div style="color:#e2e8f0;font-size:14px;font-weight:600;" id="spotRouteInfo">Linka --- -> Cíl ---</div>
      </div>
      <button onclick="closeSpotlight()" style="background:transparent;border:none;color:#94a3b8;font-size:20px;cursor:pointer;padding:4px 8px;" title="Zavřít panel">&times;</button>
    </div>

    <div class="spotlight-grid">
      <div class="spotlight-item">
        <div class="spotlight-item-lbl"><i class="fas fa-map-marker-alt" style="color:var(--cyan);"></i> Poslední známá poloha / zastávka</div>
        <div class="spotlight-item-val" id="spotStop">---</div>
      </div>
      <div class="spotlight-item">
        <div class="spotlight-item-lbl"><i class="fas fa-crosshairs" style="color:var(--yellow);"></i> GPS souřadnice</div>
        <div class="spotlight-item-val" id="spotGps">---</div>
      </div>
      <div class="spotlight-item">
        <div class="spotlight-item-lbl"><i class="fas fa-clock" style="color:var(--green);"></i> Čas posledního signálu</div>
        <div class="spotlight-item-val" id="spotTime">---</div>
      </div>
      <div class="spotlight-item">
        <div class="spotlight-item-lbl"><i class="fas fa-traffic-light" style="color:#f472b6;"></i> Aktuální stav & zpoždění</div>
        <div class="spotlight-item-val" id="spotDelay">---</div>
      </div>
    </div>

    <div class="spotlight-actions">
      <a href="#" id="spotMapBtn" class="btn-spot-map" target="_blank">
        <i class="fas fa-location-crosshairs"></i> Zobrazit na živé mapě
      </a>
      <a href="#" id="spotDetailBtn" class="btn-spot-detail">
        <i class="fas fa-list-check"></i> Podrobná historie vozu
      </a>
    </div>
  </div>

  <!-- Navigation Tabs -->
  <div class="tabs-bar">
    <button class="tab-btn active" id="tabTrips" onclick="switchView('trips')">
      <i class="fas fa-route"></i> Odjeté a aktivní spoje
    </button>
    <button class="tab-btn" id="tabDepots" onclick="switchView('depots')">
      <i class="fas fa-warehouse"></i> Evidence vozoven (pobyty & garáže)
    </button>
  </div>

  <!-- Controls Bar -->
  <div class="controls-bar">
    <div class="search-wrap">
      <i class="fas fa-search"></i>
      <input type="text" id="histSearchInp" class="search-inp" placeholder="Vyhledat SPZ, linku, zastávku, vozovnu..." oninput="handleSearch(this.value)">
    </div>
    <select id="filterLine" class="filter-sel" onchange="renderFiltered()">
      <option value="">Všechny linky</option>
      <option value="490">Linky 490xxx</option>
      <option value="496">Linky 496xxx</option>
    </select>
    <select id="filterStatus" class="filter-sel" onchange="renderFiltered()">
      <option value="">Všechny stavy</option>
      <option value="active">Právě v jízdě</option>
      <option value="depot">Ve vozovně</option>
      <option value="done">Ukončeno</option>
    </select>
  </div>

  <!-- View 1: Trips Table -->
  <div id="viewTrips" class="table-wrap">
    <table class="hist-table">
      <thead>
        <tr>
          <th>Datum & Spoj</th>
          <th>Vůz / SPZ</th>
          <th>Linka & Směr</th>
          <th>Čas (Plán -> Realita)</th>
          <th>Stav / Ukončení</th>
          <th style="text-align:center;">Akce</th>
        </tr>
      </thead>
      <tbody id="tripsTableBody">
        <tr><td colspan="6" style="text-align:center;padding:35px;color:var(--cyan);"><i class="fas fa-spinner fa-spin"></i> Načítám databázi spojů…</td></tr>
      </tbody>
    </table>
  </div>

  <!-- View 2: Depots Accordion Cards (No endless scrolling!) -->
  <div id="viewDepots" style="display:none;">
    <div class="depot-cards-grid" id="depotsCardsContainer">
      <div style="grid-column:1/-1;text-align:center;padding:40px;color:var(--cyan);"><i class="fas fa-spinner fa-spin"></i> Načítám evidenci vozoven…</div>
    </div>
  </div>
</div>

<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css"/>

<script>
const KNOWN_DEPOTS = {
  "#00ff2a": "Garáže Stříbro",
  "#facc15": "Garáže Tachov",
  "#ae00ff": "Odstavná plocha Planá Sadová",
  "#ff0000": "DOREZA",
  "#fb8313": "Zakázaná pozemní komunikace pro autobusy v obci Ctiboř",
  "#00fbff": "Čerpací stanice Orlen STŘÍBRO",
  "#1100ff": "Bývalý areál garáže Plzeň",
  "#1d6b00": "Odstavná plocha PLZEŇ TERMINÁL HL. N.",
  "#ff80e8": "PLZEŇ CAN",
  "#bdfb13": "Servis MAN",
  "#1d0462": "JZD Černošín",
  "#520000": "Garáže Bor"
};

function resolveDepotName(val) {
  if (!val) return "Vozovna";
  let s = String(val).trim();
  if (s.startsWith("#")) {
    let low = s.toLowerCase();
    if (KNOWN_DEPOTS[low]) return KNOWN_DEPOTS[low];
    return "Vozovna";
  }
  return s;
}

let allTrips = [];
let allDepotVisits = [];
let currentTab = 'trips';
let searchDebounce = null;

function switchView(tab) {
  currentTab = tab;
  document.getElementById('tabTrips').classList.toggle('active', tab === 'trips');
  document.getElementById('tabDepots').classList.toggle('active', tab === 'depots');
  document.getElementById('viewTrips').style.display = (tab === 'trips') ? 'block' : 'none';
  document.getElementById('viewDepots').style.display = (tab === 'depots') ? 'block' : 'none';
}

async function loadHistoryData() {
  try {
    const res = await fetch('/api/history_full');
    const d = await res.json();
    allTrips = d.data || [];
    
    // Načti i depot history pro záložku vozoven
    try {
      const dRes = await fetch('/api/depot_zones');
      const dData = await dRes.json();
      renderDepotAccordion(dData.zones || []);
    } catch(e) {}

    renderStats();
    renderFiltered();

    // Pokud je v URL parametr ?spz= nebo ?bus=, otevři spotlight
    const urlParams = new URLSearchParams(window.location.search);
    const qSpz = urlParams.get('spz') || urlParams.get('bus');
    if (qSpz) {
      document.getElementById('histSearchInp').value = qSpz;
      lookupBusSpotlight(qSpz);
    }
  } catch(e) {
    console.error('History load error:', e);
  }
}

function renderStats() {
  const spzSet = new Set(allTrips.filter(t => t.spz && t.spz !== 'Neznámá').map(t => t.spz));
  const activeCount = allTrips.filter(t => !t.end_actual && !t.status?.includes('Timeout') && !t.status?.includes('Vozovn')).length;
  const depotCount = allTrips.filter(t => t.status?.includes('Vozovn') || t.status?.includes('depu')).length;

  document.getElementById('statTotal').textContent = allTrips.length;
  document.getElementById('statSpz').textContent = spzSet.size;
  document.getElementById('statActive').textContent = activeCount;
  document.getElementById('statDepots').textContent = depotCount;
}

function handleSearch(val) {
  clearTimeout(searchDebounce);
  searchDebounce = setTimeout(() => {
    renderFiltered();
    if (val.trim().length >= 2) {
      lookupBusSpotlight(val.trim());
    } else if (val.trim().length === 0) {
      closeSpotlight();
    }
  }, 250);
}

async function lookupBusSpotlight(query) {
  try {
    const r = await fetch('/api/bus_summary/' + encodeURIComponent(query));
    const d = await r.json();
    if (d.found) {
      document.getElementById('spotSpz').textContent = d.spz || 'Neznámá';
      document.getElementById('spotModel').textContent = d.vehicle_type || 'Autobus IDPK';
      
      const stEl = document.getElementById('spotStatusBadge');
      if (d.is_live) {
        stEl.textContent = '● ŽIVĚ NA MAPĚ';
        stEl.style.background = 'rgba(16, 185, 129, 0.2)';
        stEl.style.color = '#35d07f';
        stEl.style.border = '1px solid #10b981';
      } else {
        stEl.textContent = 'HISTORIE';
        stEl.style.background = 'rgba(148, 163, 184, 0.2)';
        stEl.style.color = '#cbd5e1';
        stEl.style.border = '1px solid #64748b';
      }

      document.getElementById('spotRouteInfo').textContent = `Linka ${d.line || '---'} ➔ ${d.destination || '---'}`;
      document.getElementById('spotStop').textContent = d.nearest_stop || (d.lat ? `GPS: ${Number(d.lat).toFixed(4)}, ${Number(d.lng).toFixed(4)}` : 'Neznámá');
      
      if (d.lat && d.lng) {
        document.getElementById('spotGps').innerHTML = `<span style="color:var(--cyan);font-family:monospace;">${Number(d.lat).toFixed(5)}, ${Number(d.lng).toFixed(5)}</span>`;
      } else {
        document.getElementById('spotGps').textContent = 'Souřadnice nedostupné';
      }

      document.getElementById('spotTime').textContent = d.last_seen || 'Právě teď';
      document.getElementById('spotDelay').innerHTML = `${d.status || 'Jízda'} <span style="color:${d.raw_delay > 0 ? '#ef4444' : '#10b981'};font-weight:bold;">(${d.raw_delay > 0 ? '+' + d.raw_delay + ' min' : 'Načas'})</span>`;

      const mapBtn = document.getElementById('spotMapBtn');
      mapBtn.href = d.track_url || (d.lat ? `/mapa#${d.lat},${d.lng}` : '/mapa');
      
      const detBtn = document.getElementById('spotDetailBtn');
      detBtn.href = d.spz && d.spz !== 'Neznámá' ? `/historie/${encodeURIComponent(d.spz)}` : '#';
      detBtn.style.display = d.spz && d.spz !== 'Neznámá' ? 'inline-flex' : 'none';

      document.getElementById('busSpotlightCard').style.display = 'block';
    }
  } catch(e) {}
}

function closeSpotlight() {
  document.getElementById('busSpotlightCard').style.display = 'none';
}

function renderFiltered() {
  const q = document.getElementById('histSearchInp').value.toLowerCase().trim();
  const fLine = document.getElementById('filterLine').value;
  const fStat = document.getElementById('filterStatus').value;

  const tbody = document.getElementById('tripsTableBody');
  const filtered = allTrips.filter(t => {
    const spz = String(t.spz || '').toLowerCase();
    const linka = String(t.linka || '').toLowerCase();
    const status = String(t.status || '').toLowerCase();
    const stop = String(t.last_stop_name || t.nearest_stop || '').toLowerCase();
    
    if (q && !spz.includes(q) && !linka.includes(q) && !status.includes(q) && !stop.includes(q)) return false;
    if (fLine && !linka.includes(fLine)) return false;
    if (fStat === 'active' && (t.end_actual || status.includes('ukoncen') || status.includes('timeout'))) return false;
    if (fStat === 'depot' && !status.includes('vozovn') && !status.includes('depu')) return false;
    if (fStat === 'done' && !t.end_actual && !status.includes('ukoncen')) return false;
    return true;
  });

  if (filtered.length === 0) {
    tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;padding:30px;color:#94a3b8;">Žádné záznamy neodpovídají zadanému filtru.</td></tr>';
    return;
  }

  let html = '';
  filtered.slice(0, 100).forEach(row => {
    const d = new Date(row.created_at);
    const dayStr = !isNaN(d) ? d.toLocaleDateString('cs-CZ') : '';
    const spz = row.spz || 'Neznámá';
    const linka = row.linka || '---';
    const isOngoing = !row.end_actual && !row.status?.includes('Timeout') && !row.status?.includes('Ukoncen');
    
    let statusClean = resolveDepotName(row.status || '');
    let statusBadge = isOngoing 
      ? `<span style="color:#10b981;font-weight:bold;"><i class="fas fa-spinner fa-pulse" style="margin-right:4px;"></i>${statusClean || 'Jízda'}</span>`
      : `<span style="color:#94a3b8;">${row.end_actual ? 'Konec: ' + row.end_actual : statusClean}</span>`;

    let timesHtml = `<span style="color:#94a3b8;">${row.start_scheduled || '?'}</span> ➔ <strong style="color:#38bdf8;">${row.start_actual || '---'}</strong>`;

    let spzBadge = `<span style="background:rgba(250,204,21,0.15);color:#facc15;border:1px solid rgba(250,204,21,0.4);padding:3px 8px;border-radius:6px;font-weight:bold;cursor:pointer;" onclick="document.getElementById('histSearchInp').value='${spz}';lookupBusSpotlight('${spz}');">${spz}</span>`;

    html += `<tr>
      <td><b>${dayStr}</b><br><span style="color:#64748b;font-size:11px;">${String(row.trip_id||'').substring(0,14)}</span></td>
      <td>${spzBadge}</td>
      <td><strong style="color:white;">${linka}</strong>${row.jr_link ? ` <a href="${row.jr_link}" target="_blank" style="color:var(--cyan);font-size:11px;margin-left:4px;" title="Jízdní řád"><i class="fas fa-arrow-up-right-from-square"></i></a>` : ''}</td>
      <td>${timesHtml}</td>
      <td>${statusBadge}</td>
      <td style="text-align:center;">
        <div style="display:flex;gap:6px;justify-content:center;">
          ${row.last_lat ? `<a href="/mapa#${row.last_lat},${row.last_lng}" style="background:rgba(56,189,248,0.15);border:1px solid rgba(56,189,248,0.4);color:var(--cyan);padding:4px 8px;border-radius:6px;text-decoration:none;font-size:12px;" title="Poloha na mapě"><i class="fas fa-crosshairs"></i></a>` : ''}
          ${spz !== 'Neznámá' ? `<a href="/historie/${encodeURIComponent(spz)}" style="background:rgba(255,255,255,0.06);border:1px solid rgba(255,255,255,0.15);color:#ffffff;padding:4px 10px;border-radius:6px;text-decoration:none;font-size:12px;font-weight:bold;" title="Historie vozu">Detail</a>` : ''}
        </div>
      </td>
    </tr>`;
  });

  tbody.innerHTML = html;
}

function renderDepotAccordion(zones) {
  const container = document.getElementById('depotsCardsContainer');
  if (!zones || zones.length === 0) {
    container.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:30px;color:#94a3b8;">Nebyly nalezeny žádné evidované vozovny.</div>';
    return;
  }

  let html = '';
  zones.forEach(z => {
    let cleanName = resolveDepotName(z.name || z.color);
    let color = z.color || '#facc15';
    let uniqueBuses = [];
    let seenAccSpz = new Set();
    (z.buses || []).forEach(b => {
      let k = (b.spz || b.id || '?').replace(/\\s+/g, '').toUpperCase();
      if (!seenAccSpz.has(k)) {
        seenAccSpz.add(k);
        uniqueBuses.push(b);
      }
    });
    let parkedCount = uniqueBuses.length;
    let cardId = 'depot_card_' + (z.id || Math.random().toString(36).substring(7));

    let busesListHtml = '';
    if (parkedCount === 0) {
      busesListHtml = '<div style="color:#64748b;font-size:12px;text-align:center;padding:15px;">Aktuálně zde neparkuje žádný evidovaný autobus.</div>';
    } else {
      uniqueBuses.forEach(b => {
        let spz = b.spz || 'Neznámá';
        busesListHtml += `
          <div class="depot-entry-row">
            <div>
              <span style="background:rgba(250,204,21,0.15);color:#facc15;border:1px solid rgba(250,204,21,0.3);padding:2px 7px;border-radius:5px;font-size:12px;font-weight:bold;margin-right:8px;">${spz}</span>
              <span style="color:#cbd5e1;font-size:12px;">Linka: ${b.line || '---'}</span>
            </div>
            <div style="display:flex;align-items:center;gap:8px;">
              <span style="color:#35d07f;font-size:11px;font-weight:bold;">Zaparkován</span>
              ${spz !== 'Neznámá' ? `<a href="/historie/${encodeURIComponent(spz)}" style="color:var(--cyan);font-size:11px;text-decoration:none;" title="Historie vozu"><i class="fas fa-arrow-right"></i></a>` : ''}
            </div>
          </div>
        `;
      });
    }

    html += `
      <div class="depot-group-card" id="${cardId}">
        <div class="depot-card-head" onclick="toggleDepotCard('${cardId}')">
          <div class="depot-name-box">
            <span class="depot-color-pill" style="background:${color};box-shadow:0 0 8px ${color};"></span>
            <span class="depot-name-txt">${cleanName}</span>
          </div>
          <div class="depot-badges-box">
            <span class="badge-count ${parkedCount > 0 ? 'badge-active' : 'badge-total'}">
              ${parkedCount > 0 ? '🟢 ' + parkedCount + ' parkuje' : '⚪ Prázdno'}
            </span>
            <i class="fas fa-chevron-down" style="color:var(--muted);font-size:12px;transition:transform 0.2s ease;"></i>
          </div>
        </div>
        <div class="depot-card-body">
          <div style="font-size:11px;color:var(--muted);margin-bottom:8px;font-weight:700;text-transform:uppercase;">Vozidla v areálu:</div>
          ${busesListHtml}
        </div>
      </div>
    `;
  });

  container.innerHTML = html;
}

function toggleDepotCard(cardId) {
  const card = document.getElementById(cardId);
  if (!card) return;
  const body = card.querySelector('.depot-card-body');
  const icon = card.querySelector('.fa-chevron-down');
  const isOpen = body.classList.contains('open');

  body.classList.toggle('open', !isOpen);
  card.classList.toggle('open', !isOpen);
  if (icon) {
    icon.style.transform = !isOpen ? 'rotate(180deg)' : 'rotate(0deg)';
  }
}

loadHistoryData();
</script>
"""

HTML_HISTORIE_DETAIL = """
<style>
:root {
  --bg: #05070f;
  --navy: #0a1230;
  --blue: #2f6bff;
  --cyan: #38d6ff;
  --yellow: #ffc933;
  --green: #35d07f;
  --red: #ef4444;
  --text: #eaf0ff;
  --muted: #9fb0d6;
  --glass: rgba(15, 23, 42, 0.85);
  --glass-border: rgba(56, 189, 248, 0.25);
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  background: var(--bg);
  color: var(--text);
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  min-height: 100vh;
  padding: 30px 20px 60px 20px;
}
.aurora-bg {
  position: fixed;
  inset: 0;
  z-index: -1;
  pointer-events: none;
  overflow: hidden;
}
.aurora-bg span {
  position: absolute;
  border-radius: 50%;
  filter: blur(120px);
}
.aurora-bg .a {
  width: 50vw; height: 50vw; left: -10vw; top: -10vw;
  background: rgba(47, 107, 255, 0.18);
}
.aurora-bg .b {
  width: 45vw; height: 45vw; right: -10vw; top: 20vh;
  background: rgba(56, 214, 255, 0.14);
}
.detail-container {
  max-width: 1100px;
  margin: 0 auto;
}
.btn-back {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  background: rgba(30, 41, 59, 0.8);
  border: 1px solid #334155;
  color: #e2e8f0;
  font-size: 13px;
  font-weight: 700;
  padding: 8px 16px;
  border-radius: 10px;
  text-decoration: none;
  margin-bottom: 20px;
  transition: all 0.2s ease;
}
.btn-back:hover {
  background: #334155;
  color: #ffffff;
  transform: translateX(-3px);
}
.hero-card {
  background: linear-gradient(135deg, rgba(15, 23, 42, 0.95), rgba(10, 18, 48, 0.9));
  border: 1.5px solid var(--cyan);
  border-radius: 18px;
  padding: 24px;
  margin-bottom: 25px;
  box-shadow: 0 10px 40px rgba(0, 0, 0, 0.5), 0 0 25px rgba(56, 189, 248, 0.2);
}
.table-card {
  background: var(--glass);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: 1px solid var(--glass-border);
  border-radius: 16px;
  overflow: hidden;
  margin-bottom: 25px;
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.4);
}
.table-head-bar {
  padding: 14px 18px;
  background: rgba(0, 0, 0, 0.3);
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
  font-size: 15px;
  font-weight: 800;
  color: var(--cyan);
  display: flex;
  align-items: center;
  gap: 8px;
}
.scroll-wrap {
  max-height: 380px;
  overflow-y: auto;
}
.hist-table {
  width: 100%;
  border-collapse: collapse;
}
.hist-table th {
  background: rgba(0, 0, 0, 0.4);
  color: var(--cyan);
  font-size: 11px;
  font-weight: 800;
  text-transform: uppercase;
  padding: 11px 14px;
  text-align: left;
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
  position: sticky;
  top: 0;
  z-index: 2;
}
.hist-table td {
  padding: 12px 14px;
  font-size: 13px;
  color: #cbd5e1;
  border-bottom: 1px solid rgba(255, 255, 255, 0.04);
}
</style>

<div class="aurora-bg"><span class="a"></span><span class="b"></span></div>

<div class="detail-container">
  <a href="/historie" class="btn-back"><i class="fas fa-arrow-left"></i> Zpět na přehled historie</a>

  <!-- Hero Spotlight -->
  <div class="hero-card">
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;margin-bottom:16px;">
      <div style="display:flex;align-items:center;gap:12px;">
        <span style="background:#facc15;color:#05070f;font-size:22px;font-weight:900;padding:6px 14px;border-radius:8px;box-shadow:0 0 15px rgba(250,204,21,0.35);">
          __SPZ__
        </span>
        <span id="heroStatusText" style="color:#ffffff;font-size:15px;font-weight:700;">Načítám stav…</span>
      </div>
      <a id="heroMapBtn" href="#" class="btn-back" style="background:linear-gradient(135deg, #0284c7, #38bdf8);color:#05070f;border:none;margin-bottom:0;" target="_blank">
        <i class="fas fa-crosshairs"></i> Zobrazit na mapě
      </a>
    </div>
    <div id="heroDetailsGrid" style="display:grid;grid-template-columns:repeat(auto-fit, minmax(200px, 1fr));gap:12px;">
      <div style="background:rgba(0,0,0,0.3);padding:10px 14px;border-radius:10px;border:1px solid rgba(255,255,255,0.06);">
        <div style="color:var(--muted);font-size:11px;text-transform:uppercase;">Poslední zastávka</div>
        <div id="heroStop" style="color:#ffffff;font-weight:700;margin-top:2px;">---</div>
      </div>
      <div style="background:rgba(0,0,0,0.3);padding:10px 14px;border-radius:10px;border:1px solid rgba(255,255,255,0.06);">
        <div style="color:var(--muted);font-size:11px;text-transform:uppercase;">GPS Poloha</div>
        <div id="heroGps" style="color:var(--cyan);font-weight:700;font-family:monospace;margin-top:2px;">---</div>
      </div>
      <div style="background:rgba(0,0,0,0.3);padding:10px 14px;border-radius:10px;border:1px solid rgba(255,255,255,0.06);">
        <div style="color:var(--muted);font-size:11px;text-transform:uppercase;">Poslední čas</div>
        <div id="heroTime" style="color:#ffffff;font-weight:700;margin-top:2px;">---</div>
      </div>
    </div>
  </div>

  <!-- Pobyty ve vozovnách -->
  <div class="table-card">
    <div class="table-head-bar"><i class="fas fa-warehouse"></i> 🅿️ Pobyty ve vozovnách</div>
    <div class="scroll-wrap">
      <table class="hist-table">
        <thead>
          <tr>
            <th>Vozovna</th>
            <th>Příjezd</th>
            <th>Odjezd</th>
            <th>Doba stání</th>
          </tr>
        </thead>
        <tbody id="detailDepotsBody">
          <tr><td colspan="4" style="text-align:center;padding:25px;color:var(--cyan);"><i class="fas fa-spinner fa-spin"></i> Načítám pobyty…</td></tr>
        </tbody>
      </table>
    </div>
  </div>

  <!-- Odjeté spoje -->
  <div class="table-card">
    <div class="table-head-bar"><i class="fas fa-route"></i> 🚌 Odjeté a zaznamenané spoje</div>
    <div class="scroll-wrap">
      <table class="hist-table">
        <thead>
          <tr>
            <th>Datum / Spoj</th>
            <th>Linka</th>
            <th>Začátek</th>
            <th>Konec / Stav</th>
            <th style="text-align:center;">Mapa</th>
          </tr>
        </thead>
        <tbody id="detailTripsBody">
          <tr><td colspan="5" style="text-align:center;padding:25px;color:var(--cyan);"><i class="fas fa-spinner fa-spin"></i> Načítám spoje…</td></tr>
        </tbody>
      </table>
    </div>
  </div>
</div>

<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css"/>

<script>
const PAGE_SPZ = '__SPZ__';

const KNOWN_DEPOTS = {
  "#00ff2a": "Garáže Stříbro",
  "#facc15": "Garáže Tachov",
  "#ae00ff": "Odstavná plocha Planá Sadová",
  "#ff0000": "DOREZA",
  "#fb8313": "Zakázaná pozemní komunikace pro autobusy v obci Ctiboř",
  "#00fbff": "Čerpací stanice Orlen STŘÍBRO",
  "#1100ff": "Bývalý areál garáže Plzeň",
  "#1d6b00": "Odstavná plocha PLZEŇ TERMINÁL HL. N.",
  "#ff80e8": "PLZEŇ CAN",
  "#bdfb13": "Servis MAN",
  "#1d0462": "JZD Černošín",
  "#520000": "Garáže Bor"
};

function resolveDepotName(val) {
  if (!val) return "Vozovna";
  let s = String(val).trim();
  if (s.startsWith("#")) {
    let low = s.toLowerCase();
    if (KNOWN_DEPOTS[low]) return KNOWN_DEPOTS[low];
    return "Vozovna";
  }
  return s;
}

async function loadDetail() {
  try {
    const res = await fetch('/api/history_spz/' + encodeURIComponent(PAGE_SPZ));
    const result = await res.json();
    const trips = result.data || [];
    const depots = result.depot_visits || [];

    // Live data lookup
    const summaryRes = await fetch('/api/bus_summary/' + encodeURIComponent(PAGE_SPZ));
    const sum = await summaryRes.json();

    if (sum.found) {
      document.getElementById('heroStatusText').innerHTML = `${sum.status || 'Aktivní'} <span style="color:${sum.raw_delay > 0 ? '#ef4444' : '#10b981'};font-size:13px;">(${sum.raw_delay > 0 ? '+' + sum.raw_delay + ' min' : 'Načas'})</span>`;
      document.getElementById('heroStop').textContent = sum.nearest_stop || sum.destination || '---';
      document.getElementById('heroGps').textContent = sum.lat ? `${Number(sum.lat).toFixed(5)}, ${Number(sum.lng).toFixed(5)}` : 'Nedostupné';
      document.getElementById('heroTime').textContent = sum.last_seen || 'Právě teď';
      document.getElementById('heroMapBtn').href = sum.track_url || '/mapa';
    } else if (trips.length > 0) {
      const last = trips[0];
      const lat = last.end_lat || last.last_lat;
      const lng = last.end_lng || last.last_lng;
      document.getElementById('heroStatusText').textContent = resolveDepotName(last.status || 'Ukončeno');
      document.getElementById('heroStop').textContent = last.status?.split('Konečná:')?.[1]?.trim() || '---';
      document.getElementById('heroGps').textContent = lat ? `${Number(lat).toFixed(5)}, ${Number(lng).toFixed(5)}` : 'Nedostupné';
      document.getElementById('heroTime').textContent = last.end_actual || last.start_actual || '---';
      document.getElementById('heroMapBtn').href = lat ? `/mapa#${lat},${lng}` : '/mapa';
    }

    // Render depots
    const dBody = document.getElementById('detailDepotsBody');
    if (depots.length === 0) {
      dBody.innerHTML = '<tr><td colspan="4" style="text-align:center;padding:20px;color:#94a3b8;">Zatím žádné zaznamenané pobyty ve vozovnách.</td></tr>';
    } else {
      let dHtml = '';
      depots.forEach(d => {
        let name = resolveDepotName(d.depot_name || d.depot_color);
        let arr = d.arrived_at ? new Date(d.arrived_at).toLocaleString('cs-CZ') : '---';
        let lft = d.left_at ? new Date(d.left_at).toLocaleString('cs-CZ') : '<span style="color:#10b981;font-weight:bold;">🟢 Nyní zaparkován</span>';
        
        let dur = '---';
        if (d.arrived_at && d.left_at) {
          let mins = Math.round((new Date(d.left_at) - new Date(d.arrived_at)) / 60000);
          dur = mins >= 60 ? `${Math.floor(mins/60)}h ${mins%60}m` : `${mins} min`;
        } else if (d.arrived_at && !d.left_at) {
          let mins = Math.round((Date.now() - new Date(d.arrived_at)) / 60000);
          dur = mins >= 60 ? `${Math.floor(mins/60)}h ${mins%60}m (probíhá)` : `${mins} min (probíhá)`;
        }

        dHtml += `<tr>
          <td><b style="color:#ffffff;">${name}</b></td>
          <td>${arr}</td>
          <td>${lft}</td>
          <td style="color:var(--cyan);font-weight:600;">${dur}</td>
        </tr>`;
      });
      dBody.innerHTML = dHtml;
    }

    // Render trips
    const tBody = document.getElementById('detailTripsBody');
    if (trips.length === 0) {
      tBody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:20px;color:#94a3b8;">Zatím žádné zaznamenané jízdy.</td></tr>';
    } else {
      let tHtml = '';
      trips.forEach(t => {
        const cd = new Date(t.created_at);
        const dayStr = !isNaN(cd) ? cd.toLocaleDateString('cs-CZ') : '';
        const lat = t.end_lat || t.last_lat;
        const lng = t.end_lng || t.last_lng;
        const statusClean = resolveDepotName(t.status || '');

        tHtml += `<tr>
          <td><b>${dayStr}</b><br><span style="color:#64748b;font-size:11px;">${String(t.trip_id||'').substring(0,14)}</span></td>
          <td><b style="color:white;">${t.linka || '---'}</b></td>
          <td><span style="color:#10b981;">${t.start_actual || t.start_scheduled || '---'}</span></td>
          <td>${t.end_actual ? 'Konec: ' + t.end_actual : statusClean}</td>
          <td style="text-align:center;">
            ${lat ? `<a href="/mapa#${lat},${lng}" style="color:var(--cyan);font-size:13px;" title="Poloha"><i class="fas fa-crosshairs"></i></a>` : '---'}
          </td>
        </tr>`;
      });
      tBody.innerHTML = tHtml;
    }

  } catch(e) {
    console.error('Detail load error:', e);
  }
}

loadDetail();
</script>
"""

HTML_MAPA = """
<style>
*{margin:0;padding:0;box-sizing:border-box;}
html,body{width:100%;height:100%;overflow:hidden;background:#0f172a;}
.dark-map .leaflet-marker-pane, .dark-map .leaflet-overlay-pane { filter: brightness(0.85); }
#map-wrap{position:fixed;top:0;left:0;width:100vw;height:100vh;}
#map{position:absolute;top:0;left:0;width:100%;height:100%;z-index:1;}
#panel-zone{position:fixed;top:0;left:0;right:0;height:40px;z-index:3000;pointer-events:none;}
#top-nav{position:fixed;top:-72px;left:0;right:0;min-height:58px;background:rgba(8,16,30,0.97);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);z-index:2999;transition:top 0.3s cubic-bezier(.4,0,.2,1);display:flex;align-items:center;justify-content:center;padding:6px 14px;gap:6px;box-shadow:0 4px 24px rgba(0,0,0,0.7);flex-wrap:wrap;}
#top-nav.vis{top:0;}
#nav-handle{position:fixed;top:0;left:50%;transform:translateX(-50%);width:90px;height:7px;background:rgba(56,189,248,.55);border-radius:0 0 8px 8px;z-index:3001;cursor:pointer;transition:opacity .3s,background .2s,width .2s;}
#nav-handle:hover{background:rgba(56,189,248,.95);width:130px;}
#nav-handle.hid{opacity:0;pointer-events:none;}
body.nav-static #nav-handle, body.nav-glass:not(.nav-glass-hide) #nav-handle { display: none !important; }
.n-logo{position:relative;display:block;flex-shrink:0;background:transparent;border:none;padding:0;box-shadow:none;height:34px;width:44px;margin-right:12px;}
.n-logo img{position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);height:50px;width:auto;filter:drop-shadow(0 0 10px rgba(56,189,248,0.9)) drop-shadow(0 0 2px rgba(255,255,255,0.4));transition:transform .2s;}
.n-logo:hover img{transform:translate(-50%,-50%) scale(1.05);}
.n-title{flex-shrink:0;line-height:1.2;}.n-title .a{color:#38bdf8;font-size:14px;font-weight:800;}.n-title .b{color:#64748b;font-size:10px;}
.n-warn{background:#f59e0b;color:#0f172a;padding:3px 8px;border-radius:5px;font-size:10px;font-weight:bold;white-space:nowrap;flex-shrink:0;}
.n-sp{width:80px;flex:0 0 auto;}
.n-clock, #admin-mode-badge, #spz-search-inp {
  background: #020617 !important;
  border: 1px solid #1e293b !important;
  color: #94a3b8 !important;
  font-weight: 700 !important;
  border-radius: 10px !important;
  box-shadow: inset 0 2px 8px rgba(0,0,0,0.8) !important;
  backdrop-filter: none !important;
  -webkit-backdrop-filter: none !important;
}
.n-clock{padding:4px 10px;white-space:nowrap;flex-shrink:0;color:#ffffff !important;}
#spz-search-inp::placeholder { color: #475569 !important; }
#spz-results:empty { display: none !important; }

/* The Gradient Border Buttons */
.n-btn, #nav-pin-btn, #nt-toggle-btn, #nt-add-btn, #le-toggle-btn, #log-toggle-btn, #depot-toggle-btn {
  background: linear-gradient(#08101e, #08101e) padding-box,
              linear-gradient(135deg, rgba(56,189,248,0.6), rgba(2,132,199,0.8)) border-box !important;
  color: #e2e8f0 !important;
  border: 1px solid transparent !important;
  border-radius: 10px !important;
  font-weight: 700 !important;
  box-shadow: 0 4px 12px rgba(0,0,0,0.4) !important;
  padding: 6px 14px !important;
  font-size: 12px !important;
  cursor: pointer;
  transition: all 0.3s ease;
  white-space: nowrap;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  text-decoration: none !important;
  backdrop-filter: none !important;
  -webkit-backdrop-filter: none !important;
}

.n-btn:hover, #nav-pin-btn:hover, #nt-toggle-btn:hover, #nt-add-btn:hover, #le-toggle-btn:hover, #log-toggle-btn:hover, #depot-toggle-btn:hover {
  background: linear-gradient(rgba(56,189,248,0.1), rgba(2,132,199,0.15)) padding-box,
              linear-gradient(135deg, #38bdf8, #0284c7) border-box !important;
  color: #ffffff !important;
  box-shadow: 0 0 16px rgba(2,132,199,0.4), 0 4px 12px rgba(0,0,0,0.6) !important;
  transform: translateY(-2px);
}

/* Pinned state */
#nav-pin-btn.pinned {
  background: linear-gradient(#08101e, #08101e) padding-box,
              linear-gradient(135deg, #f59e0b, #ef4444) border-box !important;
  color: #f59e0b !important;
  box-shadow: 0 0 12px rgba(245,158,11,0.2) !important;
}

/* Notifikace Admin Button - Solid Purple Theme with high visibility in Glass & Dark modes */
#notif-admin-btn {
  background: linear-gradient(#0e0a1f, #0e0a1f) padding-box,
              linear-gradient(135deg, rgba(168,85,247,0.85), rgba(124,58,237,0.95)) border-box !important;
  color: #f3e8ff !important;
  border: 1px solid transparent !important;
  border-radius: 10px !important;
  font-weight: 700 !important;
  box-shadow: 0 4px 14px rgba(124,58,237,0.35) !important;
  padding: 6px 14px !important;
  font-size: 12px !important;
  cursor: pointer;
  transition: all 0.3s ease;
  white-space: nowrap;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  text-decoration: none !important;
  backdrop-filter: none !important;
  -webkit-backdrop-filter: none !important;
}

#notif-admin-btn:hover {
  background: linear-gradient(rgba(124,58,237,0.3), rgba(168,85,247,0.3)) padding-box,
              linear-gradient(135deg, #c084fc, #9333ea) border-box !important;
  color: #ffffff !important;
  box-shadow: 0 0 20px rgba(168,85,247,0.6), 0 4px 14px rgba(0,0,0,0.6) !important;
  transform: translateY(-2px);
}

/* Lines overlay buttons in legend */
#lines-legend>div:hover{background:rgba(56,189,248,.08);}

@keyframes pulseAttention {
  0%, 100% { box-shadow: 0 4px 15px rgba(2, 132, 199, 0.4) !important; }
  50% { box-shadow: 0 0 25px 10px rgba(56, 189, 248, 0.9) !important; }
}

/* Výrazné tlačítko "Zobrazit zastávky" - prominentní pro veřejnost */
#pub-stops-btn {
  background: linear-gradient(135deg, #38bdf8, #0369a1) !important;
  color: #ffffff !important;
  border: none !important;
  border-radius: 10px !important;
  font-weight: 800 !important;
  font-size: 13px !important;
  cursor: pointer;
  flex-shrink: 0;
  white-space: nowrap;
  box-shadow: 0 4px 15px rgba(2,132,199,0.3) !important;
  transition: all 0.3s ease;
  padding: 7px 15px !important;
  text-decoration: none !important;
  backdrop-filter: none !important;
  -webkit-backdrop-filter: none !important;
  animation: pulseAttention 1s ease-in-out 5s 5;
}

#pub-stops-btn:hover {
  background: linear-gradient(135deg, #0ea5e9, #075985) !important;
  box-shadow: 0 6px 20px rgba(2,132,199,0.5) !important;
  transform: translateY(-2px);
}
#pub-stops-btn.active{background:linear-gradient(135deg, #f59e0b, #ef4444) !important;}
/* Kurzor kříže v NT add mode */
body.nt-add-active{cursor:crosshair !important;}
body.nt-add-active #map{cursor:crosshair !important;}
.dark-popup .leaflet-popup-content-wrapper{background:#1e293b;color:#fff;border:1px solid #334155;padding:0;box-shadow:0 12px 36px rgba(0,0,0,.75);border-radius:8px;}
.dark-popup .leaflet-popup-tip{background:#1e293b;}
/* Na PC bez zbytečného scrollbaru – popup se zobrazí v plné přirozené výšce */
.dark-popup .leaflet-popup-content{margin:0;width:300px!important;max-height:none!important;overflow:visible!important;}

/* Stylový moderní scroller s jemným neonově modrým gradientem */
.dark-popup .leaflet-popup-content::-webkit-scrollbar{width:5px;}
.dark-popup .leaflet-popup-content::-webkit-scrollbar-track{background:rgba(15,23,42,0.7);border-radius:4px;}
.dark-popup .leaflet-popup-content::-webkit-scrollbar-thumb{background:linear-gradient(180deg,#38bdf8,#0284c7);border-radius:4px;box-shadow:0 0 6px rgba(56,189,248,0.4);}
.dark-popup .leaflet-popup-content::-webkit-scrollbar-thumb:hover{background:#38bdf8;}
.dark-popup .leaflet-popup-content{scrollbar-width:thin;scrollbar-color:#38bdf8 rgba(15,23,42,0.7);}
.ph{background:#0f172a;padding:10px 13px;border-bottom:1px solid #334155;}
.ph-t{font-weight:bold;color:#38bdf8;font-size:15px;margin:0;}
.pb{padding:11px 13px;font-size:13px;line-height:1.6;}
.pr{display:flex;justify-content:space-between;margin-bottom:5px;border-bottom:1px dashed #334155;padding-bottom:3px;}
.pr:last-child{border-bottom:none;}
.pl{color:#94a3b8;font-weight:600;}.pv{font-weight:bold;text-align:right;max-width:60%;word-wrap:break-word;}
.spz-b{background:#f59e0b;color:#0f172a;padding:2px 6px;border-radius:4px;font-size:12px;border:1px solid #d97706;}
.bg-lastpos{background:linear-gradient(135deg,#181820 0%,#2a1f2d 100%) !important;border:1.5px solid #f472b6 !important;color:#fbcfe8 !important;box-shadow:0 0 10px rgba(244,114,182,0.35) !important;}
.pa{background:#38bdf8;color:#0f172a;border:none;padding:8px;width:100%;border-radius:5px;font-weight:bold;cursor:pointer;transition:.2s;margin-top:7px;display:block;text-align:center;font-size:12px;}
.pa:hover{background:#0284c7;color:#fff;}
.pa-d{background:#334155;color:#fff;}.pa-d:hover{background:#475569;}
.notif-check-row{display:flex;align-items:center;gap:10px;cursor:pointer;background:rgba(255,255,255,0.04);border:1px solid #334155;border-radius:8px;padding:8px 12px;color:#e2e8f0;font-size:13px;transition:background 0.2s;}
.notif-check-row:hover{background:rgba(167,139,250,0.1);border-color:#7c3aed;}
.notif-check-row input[type=checkbox]{width:16px;height:16px;accent-color:#a78bfa;flex-shrink:0;}
#hud{display:none;position:fixed;bottom:18px;right:18px;z-index:4000;font-family:'Segoe UI',sans-serif;}
#hf{background:#1e293b;border:2px solid #38bdf8;border-radius:12px;padding:13px;width:248px;box-shadow:0 8px 28px rgba(0,0,0,.75);}
#hm{display:none;background:#1e293b;border:2px solid #38bdf8;border-radius:50px;padding:6px 12px;align-items:center;gap:8px;}
#hm button{background:none;border:none;cursor:pointer;font-size:18px;padding:2px 5px;}
.hh{display:flex;justify-content:space-between;align-items:center;margin-bottom:7px;}
.hl{color:#38bdf8;font-size:10px;font-weight:bold;letter-spacing:.5px;}
.ht{color:#94a3b8;font-size:11px;margin-bottom:1px;}
.hd{color:#fff;font-size:16px;font-weight:bold;margin-bottom:6px;line-height:1.2;}
.hr{display:flex;justify-content:space-between;align-items:center;font-size:12px;margin-bottom:4px;}
.hac{display:flex;gap:5px;margin-top:9px;}
.hb{flex:1;padding:7px;border:none;border-radius:6px;cursor:pointer;font-size:12px;font-weight:bold;}
.hb-jr{background:#38bdf8;color:#0f172a;}.hb-st{background:#ef4444;color:#fff;}
.hb-mn{background:none;border:1px solid #334155;color:#94a3b8;padding:2px 7px;border-radius:4px;cursor:pointer;font-size:14px;}
#sw{display:none;position:fixed;top:90px;left:50%;transform:translateX(-50%);background:linear-gradient(135deg,#991b1b,#ef4444);color:#fff;padding:11px 18px;border-radius:10px;font-weight:bold;z-index:5000;text-align:center;max-width:92vw;width:410px;animation:swPulse 2.4s ease-in-out infinite alternate;}
@keyframes swPulse{0%{box-shadow:0 4px 20px rgba(239,68,68,.4);}100%{box-shadow:0 4px 45px rgba(239,68,68,.9);}}
#ttm{display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.72);z-index:6000;align-items:center;justify-content:center;}
#ttm.open{display:flex;}
#ttb{background:#0f172a;border-radius:10px;padding:20px;max-width:700px;width:95%;border:1px solid #38bdf8;max-height:86vh;overflow-y:auto;position:relative;}
#ttc-btn{position:absolute;top:10px;right:10px;background:#ef4444;color:#fff;border:none;border-radius:50%;width:26px;height:26px;cursor:pointer;font-size:13px;font-weight:bold;}
#spz-results .sr-item{padding:8px 12px;cursor:pointer;font-size:12px;border-bottom:1px solid #334155;display:flex;align-items:center;gap:8px;}
#spz-results .sr-item:hover{background:#334155;}
.route-line-future{stroke-dasharray:14 10;animation:routeFlow 0.96s linear infinite;stroke-linecap:round;filter:drop-shadow(0 0 4px currentColor);}
.route-line-past{stroke-linecap:round;filter:drop-shadow(0 0 1px rgba(0,0,0,.5));}
.route-line-draw{animation:routeDraw 1.44s ease-out forwards;}
@keyframes routeFlow{to{stroke-dashoffset:-24;}}
@keyframes routePulse{0%,100%{box-shadow:0 0 0 0 rgba(56,189,248,.8),0 2px 6px rgba(0,0,0,.5);}50%{box-shadow:0 0 0 10px rgba(56,189,248,0),0 2px 6px rgba(0,0,0,.5);}}
@keyframes routeDrawLoop {
  0% { stroke-dashoffset: var(--r-len); }
  65% { stroke-dashoffset: 0; }
  100% { stroke-dashoffset: 0; }
}
@keyframes routeDraw{from{stroke-dashoffset:1}to{stroke-dashoffset:0;}}
/* Floating close-route button */
#close-route-btn, #edit-route-btn, #save-route-btn { display:none; position:fixed; z-index:4200; border-radius:24px; padding:8px 22px; font-size:13px; font-weight:700; cursor:pointer; backdrop-filter:blur(8px); transition:all .2s; letter-spacing:.3px; }
#close-route-btn { top: 90px; bottom: auto; left: 50%; padding: 12px 28px; font-size: 15px; transform:translateX(-50%); background:rgba(15,23,42,.92); color:#ef4444; border:1.5px solid #ef4444; box-shadow:0 4px 20px rgba(239,68,68,.35); }
#close-route-btn:hover { background:#ef4444; color:#fff; box-shadow:0 4px 28px rgba(239,68,68,.6); }
#edit-route-btn { bottom: 40px; left: calc(50% + 65px); transform:translateX(-50%); background:rgba(15,23,42,.92); color:#38bdf8; border:1.5px solid #38bdf8; box-shadow:0 4px 20px rgba(56,189,248,.35); }
#edit-route-btn:hover { background:#38bdf8; color:#fff; box-shadow:0 4px 28px rgba(56,189,248,.6); }
#save-route-btn { bottom: 40px; left: calc(50% + 65px); transform:translateX(-50%); background:rgba(239,68,68,.92); color:white; border:1.5px solid #f87171; box-shadow:0 4px 20px rgba(239,68,68,.35); }
#save-route-btn:hover { background:#ef4444; color:#fff; box-shadow:0 4px 28px rgba(239,68,68,.6); }
/* Leaflet popup fade-in */
.leaflet-popup{animation:popupIn .22s cubic-bezier(.34,1.56,.64,1);}
@keyframes popupIn{from{opacity:0;}to{opacity:1;}}
.route-line-past{stroke-linecap:round;}
.nt-dot{width:14px;height:14px;border-radius:50%;box-shadow:0 1px 4px rgba(0,0,0,.6);cursor:grab;box-sizing:border-box;}
.nt-dot-normal{background:#38bdf8;border:2px solid white;}
.nt-dot-manual{background:#10b981;border:2px solid white;}
.nt-dot-flagged{background:#f59e0b;border:2px solid #fff;animation:ntPulse 1.44s ease-in-out infinite;}
.nt-dot-saving{background:#a855f7;border:2px solid white;opacity:.7;}
@keyframes ntPulse{0%,100%{box-shadow:0 0 0 0 rgba(245,158,11,.7);}50%{box-shadow:0 0 0 7px rgba(245,158,11,0);}}
.pub-dot{width:9px;height:9px;border-radius:50%;background:#38bdf8;border:2px solid white;box-shadow:0 1px 3px rgba(0,0,0,.5);}
.pub-dot-train{border-radius:0 !important;background:#f59e0b;}
.pub-dot-approx{background:#f59e0b;border:2px dashed white;}
.pub-dot-substitute{background:#a855f7;border:2px dashed white;}
.nt-dot-train{border-radius:0 !important;}
#stop-info-pop{position:fixed;bottom:18px;left:18px;z-index:4400;background:#1e293b;border:2px solid #38bdf8;border-radius:10px;padding:12px 14px;width:220px;box-shadow:0 8px 24px rgba(0,0,0,.7);display:none;}
#stop-info-pop .sip-name{color:#38bdf8;font-weight:bold;font-size:13px;margin-bottom:8px;}
#stop-info-pop .sip-lines{display:flex;flex-wrap:wrap;gap:4px;margin-bottom:8px;}
#stop-info-pop .sip-line{background:#334155;color:#cbd5e1;padding:2px 8px;border-radius:12px;font-size:11px;font-weight:bold;}
#log-errors-body{max-height:160px;overflow-y:auto;padding:6px 12px;font-family:monospace;font-size:10px;color:#f87171;}
#nt-edit-pop{position:fixed;bottom:18px;left:18px;z-index:4500;background:#1e293b;border:2px solid #f59e0b;border-radius:10px;padding:12px 14px;width:240px;box-shadow:0 8px 24px rgba(0,0,0,.7);display:none;}
#nt-edit-pop .ntp-t{color:#f59e0b;font-weight:bold;font-size:13px;margin-bottom:8px;}
#nt-edit-pop label{display:flex;align-items:center;gap:7px;color:#cbd5e1;font-size:12px;margin-bottom:7px;cursor:pointer;}
#nt-edit-pop input[type=checkbox]{width:15px;height:15px;cursor:pointer;}
#nt-edit-pop button{width:100%;padding:6px;border:none;border-radius:5px;font-size:12px;font-weight:bold;cursor:pointer;margin-top:3px;}
#log-panel{position:fixed;bottom:18px;right:18px;z-index:4500;background:#0f172a;border:2px solid #475569;border-radius:10px;width:380px;max-width:90vw;display:none;box-shadow:0 8px 24px rgba(0,0,0,.7);}
#log-panel .lp-h{display:flex;justify-content:space-between;align-items:center;padding:8px 12px;border-bottom:1px solid #334155;}
#log-panel .lp-h span{color:#94a3b8;font-size:12px;font-weight:bold;}
#log-panel .lp-h button{background:none;border:1px solid #475569;color:#94a3b8;border-radius:4px;font-size:10px;padding:3px 7px;cursor:pointer;margin-left:5px;}
#log-body{max-height:240px;overflow-y:auto;padding:8px 12px;font-family:monospace;font-size:10.5px;color:#94a3b8;line-height:1.5;user-select:text !important;-webkit-user-select:text !important;}
#log-body .lg-err{color:#f87171;}
#log-body .lg-warn{color:#fbbf24;}
#log-body .lg-ok{color:#34d399;}
@media(max-width:768px){
  #top-nav{gap:4px;padding:6px 4px;height:auto;min-height:50px;flex-wrap:wrap;justify-content:center;align-items:center;z-index:4800 !important;width: 100% !important; border-radius: 0;}
  .n-title,.n-warn,.n-clock,.n-sp{display:none !important;}
  .n-btn, #pub-stops-btn, #nt-toggle-btn, #nt-add-btn, #le-toggle-btn, #depot-toggle-btn, #log-toggle-btn, #nav-pin-btn, #notif-admin-btn { font-size: clamp(8px, 2.8vw, 11px) !important; padding: 4px clamp(4px, 1.5vw, 8px) !important; flex: 1 1 auto; text-align: center; white-space: nowrap; }
  #spz-search-inp{width:clamp(65px, 20vw, 90px) !important;font-size:10px !important;padding:4px 6px !important; flex: 1 1 auto;}
  #spz-search-wrap{flex: 1 1 auto; display: flex; justify-content: center;}
  #admin-mode-badge{font-size: 9px !important; padding: 2px 4px !important;}
  .user-avatar-wrap { padding: 4px 10px 4px 4px !important; margin-left: 5px !important; }
  .user-avatar-wrap span { font-size: 11px !important; max-width: 70px !important; }
  .user-avatar-wrap .fa-user-circle { font-size: 30px !important; }
  .user-avatar-wrap > .user-avatar-circle,
  .user-avatar-wrap > div:not(.user-dropdown-menu) { width: 30px !important; height: 30px !important; }
  .user-dropdown-menu {
    width: 230px !important;
    max-width: 85vw !important;
    height: auto !important;
    right: 0 !important;
    left: auto !important;
    top: calc(100% + 8px) !important;
    padding: 14px !important;
    box-sizing: border-box !important;
    white-space: normal !important;
    word-break: normal !important;
    z-index: 9999 !important;
  }
  
  body.nav-glass #top-nav { width: 98vw !important; max-width: 98vw !important; border-radius: 14px !important; left: 50% !important; transform: translateX(-50%) !important; top: 10px !important; flex-wrap: wrap !important; height: auto !important; box-sizing: border-box; }
  body.nav-glass-hide #top-nav { top: -160px !important; }
  body.nav-glass-hide #top-nav.vis { top: 10px !important; }

  .leaflet-top.leaflet-left { top: 85px !important; }

  #hf{width:220px; padding: 10px;}
  .dark-popup .leaflet-popup-content-wrapper{overflow:hidden !important;}
  .dark-popup .leaflet-popup-content{width:265px!important;max-height:70vh!important;overflow-y:auto!important;-webkit-overflow-scrolling:touch!important;}
  
  /* Log and main popups - bottom sheet style */
  #log-panel, #nt-edit-pop, #bus-detail-pop, #stop-info-pop {
    top: auto !important;
    bottom: 10px !important;
    left: 10px !important;
    right: 10px !important;
    width: auto !important;
    max-width: none !important;
    max-height: 50vh !important;
    overflow-y: auto !important;
    transform: none !important;
    z-index: 4600 !important;
    box-shadow: 0 -4px 20px rgba(0,0,0,0.8) !important;
  }
  #log-body,#log-errors-body,#log-spz-body,#log-missing-body,#log-report-body,#log-approx-body{max-height:35vh;user-select:text !important;-webkit-user-select:text !important;}
  
  /* Top panels (lines, editors) */
  #lines-overlay-panel, #line-editor-panel, #depot-admin-panel {
    top: 90px !important;
    left: 10px !important;
    right: 10px !important;
    width: auto !important;
    max-height: calc(100vh - 100px) !important;
    overflow-y: auto !important;
    z-index: 4600 !important;
  }

  .sip-lines{flex-wrap:wrap;gap:3px;}
  .lp-h div{gap:2px;flex-wrap:wrap;}
  .lp-h div button{font-size:10px;padding:2px 5px;}
  
  #nt-add-bar{left:10px;right:10px;transform:none;flex-wrap:wrap;gap:5px;top:90px;}
  #idos-modal-box{width:100% !important;height:100% !important;max-width:none !important;border:none !important;border-radius:0 !important;}
  
  /* HUD floating higher up to not collide with bottom popups */
  #hud { top: auto !important; bottom: 80px !important; left: 10px !important; right: auto !important; z-index: 4500 !important; }
  
  #close-route-btn { top: auto !important; bottom: 70px !important; left: 50% !important; transform: translateX(-50%) !important; padding: 8px 22px !important; font-size: 13px !important; z-index: 5000 !important; }
  #edit-route-btn, #save-route-btn { top: auto !important; bottom: 110px !important; left: 50% !important; transform: translateX(-50%) !important; z-index: 5000 !important; }

  /* Settings button in right corner */
  #settings-btn-wrap { top: 66px !important; bottom: auto !important; right: 12px !important; left: auto !important; transform: none !important; z-index: 5000 !important; align-items: flex-end !important; }
  
  /* Center all tutorial boxes on mobile and hide arrows */
  .tut-box {
    top: 50% !important;
    left: 50% !important;
    right: auto !important;
    bottom: auto !important;
    transform: translate(-50%, -50%) !important;
    max-height: 90vh !important;
    overflow-y: auto !important;
    width: 95% !important;
  }
  .tut-arrow-up, .tut-arrow-right, .tut-arrow-down, .tut-arrow-left {
    display: none !important;
  }
}
@media(max-width:420px){
  .n-provoz{display:none;}
  #spz-search-inp{width:65px;font-size:10px;}
  #nt-toggle-btn,#nt-add-btn,#log-toggle-btn,#depot-toggle-btn{font-size:11px;padding:4px 6px;}
  #pub-stops-btn{font-size:10px;padding:4px 9px;}
}

@keyframes routeDrawLoop {
  0% { stroke-dashoffset: var(--r-len); }
  65% { stroke-dashoffset: 0; }
  100% { stroke-dashoffset: 0; }
}
/* Graphics Mode overrides */
body.low-graphics .n-btn, body.low-graphics #top-nav, body.low-graphics .leaflet-popup-content-wrapper, body.low-graphics .leaflet-marker-icon div, body.low-graphics #settings-panel { box-shadow: none !important; backdrop-filter: none !important; -webkit-backdrop-filter: none !important; transition: none !important; animation: none !important; filter: none !important; }
body.low-graphics .route-line-future, body.low-graphics .route-line-past { animation: none !important; }

body.medium-graphics .leaflet-marker-icon div, body.medium-graphics .leaflet-popup-content-wrapper { box-shadow: none !important; filter: none !important; }

body.ultra-graphics .route-line-future { animation: routeFlow 0.5s linear infinite !important; }
body.ultra-graphics .leaflet-marker-icon div { filter: drop-shadow(0 2px 5px rgba(0,0,0,0.4)) !important; }

.gfx-slider { -webkit-appearance:none; width:100%; height:6px; border-radius:3px; outline:none; background:linear-gradient(to right, #38bdf8 66.6%, #334155 66.6%); transition:background 0.2s; cursor:pointer; margin-top:4px; user-select:none; -webkit-user-select:none; }
.gfx-slider::-webkit-slider-thumb { -webkit-appearance:none; width:18px; height:18px; border-radius:50%; background:#fff; box-shadow:0 2px 6px rgba(0,0,0,0.5); transition:transform 0.2s; cursor:grab; }
.gfx-slider::-webkit-slider-thumb:active { cursor:grabbing; }
.gfx-slider::-webkit-slider-thumb:hover { transform:scale(1.2); }

#settings-btn-wrap {
  position: fixed;
  top: 72px;
  right: 16px;
  left: auto;
  transform: none;
  z-index: 5000;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
}
#settings-toggle-btn {
  background: #000000 !important;
  border: 1px solid rgba(255, 255, 255, 0.25) !important;
  color: #ffffff !important;
  border-radius: 50%;
  width: 40px;
  height: 40px;
  padding: 0;
  font-size: 16px;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 4px 16px rgba(0,0,0,0.7);
  transition: background 0.25s ease, border-color 0.25s ease, color 0.25s ease, box-shadow 0.25s ease, transform 0.25s ease;
  position: relative;
  z-index: 5002;
}
#settings-toggle-btn i {
  transition: transform 0.35s ease;
}
#settings-toggle-btn:hover {
  background: #0a0f1d !important;
  border-color: #38bdf8 !important;
  color: #38bdf8 !important;
  box-shadow: 0 0 16px rgba(56,189,248,0.35), 0 4px 14px rgba(0,0,0,0.8);
  transform: scale(1.04);
}
#settings-toggle-btn:hover i {
  transform: rotate(30deg);
}
#settings-toggle-btn.is-open {
  background: #0284c7 !important;
  border-color: #38bdf8 !important;
  color: #ffffff !important;
  box-shadow: 0 0 18px rgba(56,189,248,0.5), 0 4px 14px rgba(0,0,0,0.8);
}
#settings-toggle-btn.is-open i {
  transform: rotate(90deg);
}
#settings-toggle-btn .st-text {
  display: none !important;
}
/* Tmavé mapy: zachovat čistě černé pozadí a bílou/modrou ikonu - NIKDY průhledné modré */
body.dark-map #settings-toggle-btn, body.bw-dark-map #settings-toggle-btn, body.traffic-dark-map #settings-toggle-btn {
  background: #000000 !important;
  border: 1px solid rgba(255, 255, 255, 0.3) !important;
  color: #ffffff !important;
  box-shadow: 0 4px 18px rgba(0,0,0,0.85) !important;
}
body.dark-map #settings-toggle-btn:hover, body.bw-dark-map #settings-toggle-btn:hover, body.traffic-dark-map #settings-toggle-btn:hover {
  background: #0a0f1d !important;
  border-color: #38bdf8 !important;
  color: #38bdf8 !important;
  box-shadow: 0 0 16px rgba(56, 189, 248, 0.4), 0 4px 14px rgba(0,0,0,0.85) !important;
}
body.dark-map #settings-toggle-btn.is-open, body.bw-dark-map #settings-toggle-btn.is-open, body.traffic-dark-map #settings-toggle-btn.is-open {
  background: #0284c7 !important;
  border-color: #38bdf8 !important;
  color: #ffffff !important;
  box-shadow: 0 0 20px rgba(56, 189, 248, 0.6), 0 4px 16px rgba(0,0,0,0.9) !important;
}
@media (max-width: 768px) {
  #settings-btn-wrap {
    top: 66px !important;
    right: 12px !important;
    left: auto !important;
    transform: none !important;
    align-items: flex-end !important;
  }
}

body.nav-static #top-nav { top: 0 !important; }
body.nav-glass #top-nav { top: 15px !important; left: 50% !important; right: auto !important; transform: translateX(-50%) !important; width: max-content !important; max-width: 98vw !important; border-radius: 16px !important; padding: 6px 12px !important; gap: 6px !important; flex-wrap: nowrap !important; background: rgba(15, 23, 42, 0.25) !important; border: 1px solid rgba(255, 255, 255, 0.15) !important; backdrop-filter: blur(16px) saturate(180%) !important; -webkit-backdrop-filter: blur(16px) saturate(180%) !important; box-shadow: 0 8px 32px rgba(0, 0, 0, 0.35) !important; }
body.nav-glass-hide #top-nav { top: -150px !important; }
body.nav-glass-hide #top-nav.vis { top: 15px !important; }
body.nav-static #nav-pin-btn, body.nav-glass:not(.nav-glass-hide) #nav-pin-btn { display: none !important; }

@media(max-width:768px){
  body.nav-glass #top-nav { flex-wrap: wrap !important; }
}
.map-bw-filter { filter: grayscale(100%) contrast(1.1) opacity(0.9); }
</style>

<div id="map-wrap">
  <div id="panel-zone"></div>
  <div id="nav-handle" title="Klikni pro zobrazeni navigace"></div>
  <nav id="top-nav">
    <a href="https://datacorebot.koyeb.app/" class="n-logo">
      <img src="/static/img/datacorebot_n.png" alt="OIS IDPK">
    </a>
    __AD_BTN__
    <button id="pub-stops-btn" onclick="togglePubStops()"><i class="fas fa-bus"></i> Zastávky</button>
    <button id="lines-overlay-btn-pub" onclick="toggleLinesPanel()" class="n-btn"><i class="fas fa-route"></i> Linky</button>
    <button id="moving-only-btn" onclick="toggleOnlyMovingBuses()" class="n-btn" title="Zobrazit pouze vozy v jízdě (skrýt odstavené, vozovny a neaktivní)"><i class="fas fa-play"></i> Pouze v jízdě</button>
    <a href="https://discord.gg/vmTagbC9mF" target="_blank" rel="noopener" class="n-btn" title="Připojit se na náš Discord server" style="text-decoration:none;display:inline-flex;align-items:center;gap:5px;background:rgba(88,101,242,0.18);border:1px solid rgba(88,101,242,0.4);color:#818cf8;"><i class="fab fa-discord" style="color:#5865F2;"></i> Discord</a>
    <div class="n-sp"></div>
    <div class="n-clock"><span id="systemTimeClock">--:--:--</span></div>
    <div style="position:relative;flex-shrink:0;" id="spz-search-wrap">
      <input id="spz-search-inp" type="text" placeholder="🔍 SPZ..."
        style="background:#0f172a;color:white;border:1px solid #334155;border-radius:6px;padding:5px 9px;font-size:12px;width:110px;outline:none;"
        oninput="spzSearch(this.value)" onblur="setTimeout(()=>document.getElementById('spz-results').innerHTML='',200)">
      <div id="spz-results" style="position:absolute;top:34px;right:0;background:#1e293b;border:1px solid #334155;border-radius:8px;min-width:220px;z-index:4000;box-shadow:0 8px 20px rgba(0,0,0,.7);max-height:220px;overflow-y:auto;"></div>
    </div>
    <div id="admin-mode-badge" style="display:none;background:rgba(56,189,248,0.15);color:#38bdf8;padding:2px 8px;border-radius:10px;font-size:10px;font-weight:bold;border:1px solid rgba(56,189,248,0.3);flex-shrink:0;">Admin</div>
    <button id="nav-pin-btn" onclick="toggleNavPin()" title="Uzamknout lištu"><i class="fas fa-thumbtack"></i></button>

    <!-- Admin nástroje – skryté pro veřejnost -->
    <a id="dash-spz-btn" href="/dashboard/interaktivni-mapa" target="_blank" style="display:none;padding:5px 10px;border-radius:6px;font-weight:bold;font-size:11px;flex-shrink:0;border:1px solid #0284c7;background:rgba(56,189,248,0.15);color:#38bdf8;text-decoration:none;cursor:pointer;align-items:center;gap:5px;" title="Správa mapy & Přehled chyb SPZ v Dashboardu"><i class="fas fa-sliders-h"></i> Dashboard správa</a>
    <button id="nt-toggle-btn" onclick="toggleNT()" style="display:none;padding:5px 9px;border-radius:6px;font-weight:bold;font-size:11px;flex-shrink:0;border:1px solid #f59e0b;background:transparent;color:#f59e0b;cursor:pointer;">🛠️ NT</button>
    <button id="nt-add-btn" onclick="startNtAdd()" style="display:none;padding:5px 9px;border-radius:6px;font-weight:bold;font-size:14px;flex-shrink:0;border:1px solid #10b981;background:transparent;color:#10b981;cursor:pointer;" title="Přidat zastávku">＋</button>
    <button id="le-toggle-btn" onclick="toggleLineEditor()" style="display:none;padding:5px 9px;border-radius:6px;font-weight:bold;font-size:11px;flex-shrink:0;border:1px solid #a855f7;background:transparent;color:#a855f7;cursor:pointer;" title="Editor linek"><i class="fas fa-edit"></i> Edit</button>
    <button id="depot-toggle-btn" onclick="document.getElementById('depot-admin-panel').style.display=document.getElementById('depot-admin-panel').style.display==='none'?'block':'none'" style="display:none;padding:5px 9px;border-radius:6px;font-weight:bold;font-size:11px;flex-shrink:0;border:1px solid #b45309;background:transparent;color:#fcd34d;cursor:pointer;" title="Správa vozoven">🅿️ Vozovny</button>
    <a id="notif-admin-btn" href="/sprava-notifikaci" target="_blank" class="n-btn" style="display:none;" title="Admin správa notifikací">🔔 Notifikace</a>
    <!-- lines-overlay-btn-pub is already in nav for everyone -->
    <button id="log-toggle-btn" onclick="toggleLogPanel()" style="display:none;padding:5px 9px;border-radius:6px;font-weight:bold;font-size:11px;flex-shrink:0;border:1px solid #475569;background:transparent;color:#94a3b8;cursor:pointer;">📋</button>
    __AVATAR__
  </nav>
  __ADMIN_BANNER__
<div id="tutorial-overlay" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.6);z-index:9999;backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px);">
  <div id="tut-step-1" class="tut-box" style="display:none;position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:90%;max-width:400px;background:#0f172a;border:1px solid #38bdf8;border-radius:12px;padding:20px;box-shadow:0 10px 30px rgba(0,0,0,0.8);color:white;text-align:center;">
    <h3 style="margin-bottom:15px;color:#38bdf8;">Vysvětlivky a Tipy</h3>
    <div style="font-size:13px;color:#cbd5e1;text-align:left;line-height:1.6;margin-bottom:20px;">
      <b>Vysvětlivky k barvám vozidel na mapě:</b><br>
      <span style="color:#10b981;">● Zelená:</span> Jede včas (zpoždění maximálně do 4 minut)<br>
      <span style="color:#1e40af;">● Tmavě modrá:</span> Vozidlo má náskok oproti jízdnímu řádu<br>
      <span style="color:#3b82f6;">● Modrá:</span> Čeká na spoj / odjezd z výchozí zastávky<br>
      <span style="color:#ef4444;">● Červená:</span> Zpoždění 5 minut a více<br>
      <span style="color:#a855f7;">● Fialová:</span> Vozidlo dojelo na konečnou zastávku<br>
      <span style="color:#94a3b8;">● Šedá:</span> Vozidlo je odstaveno (stojí na místě 10+ min bez jízdy)<br>
      <span style="color:#facc15;">● Žlutá:</span> Vozidlo se nachází ve vozovně<br>
      <span style="color:#f472b6;">● Černo-šedo-růžová:</span> Zmizel z mapy PVVD (poslední známá poloha)<br><br>
      <b>Tipy a triky pro uživatele:</b><br>
      V detailu každého vozidla (po kliknutí na jeho ikonu) naleznete přímý odkaz na jeho kartu na webu <b>seznam-autobusu.cz</b>.<br><br>
      Zajímá vás aktuální dění ve vozovnách? Připojte se na náš <b>Discord</b>, kde je vyhrazen speciální kanál 🅿️・vozovna.
    </div>
    <button onclick="tutNext(2)" style="background:#38bdf8;color:#0f172a;border:none;padding:10px 20px;border-radius:8px;font-weight:bold;cursor:pointer;width:100%;font-size:14px;box-shadow:0 4px 15px rgba(56,189,248,0.4);">Další ➔</button>
  </div>
  <div id="tut-step-2" class="tut-box" style="display:none;position:absolute;top:90px;left:50%;transform:translateX(-50%);width:90%;max-width:400px;background:#0f172a;border:1px solid #38bdf8;border-radius:12px;padding:20px;box-shadow:0 10px 30px rgba(0,0,0,0.8);color:white;text-align:center;">
    <div class="tut-arrow-up" style="position:absolute;top:-15px;left:50%;transform:translateX(-50%);width:0;height:0;border-left:15px solid transparent;border-right:15px solid transparent;border-bottom:15px solid #38bdf8;"></div>
    <h3 style="margin-bottom:15px;color:#38bdf8;">Horní navigační panel</h3>
    <div style="font-size:13px;color:#cbd5e1;text-align:left;line-height:1.6;margin-bottom:20px;">
      Tento panel slouží k rychlému <b>vyhledávání spojů</b> a zobrazení konkrétních <b>zastávek či linek</b> přímo na mapě.<br><br>
      <b>Důležité upozornění:</b> Kliknutím na modré <b>logo</b> v levé části panelu se můžete kdykoliv rychle vrátit na hlavní domovskou stránku.
    </div>
    <button onclick="tutNext(3)" style="background:#38bdf8;color:#0f172a;border:none;padding:10px 20px;border-radius:8px;font-weight:bold;cursor:pointer;width:100%;font-size:14px;box-shadow:0 4px 15px rgba(56,189,248,0.4);">Další ➔</button>
  </div>
  <div id="tut-step-3" class="tut-box" style="display:none;position:absolute;top:220px;right:320px;width:90%;max-width:350px;background:#0f172a;border:1px solid #38bdf8;border-radius:12px;padding:20px;box-shadow:0 10px 30px rgba(0,0,0,0.8);color:white;text-align:center;">
    <div class="tut-arrow-right" style="position:absolute;top:50%;transform:translateY(-50%);right:-15px;width:0;height:0;border-top:15px solid transparent;border-bottom:15px solid transparent;border-left:15px solid #38bdf8;"></div>
    <h3 style="margin-bottom:15px;color:#38bdf8;">Nastavení aplikace</h3>
    <div style="font-size:13px;color:#cbd5e1;text-align:left;line-height:1.6;margin-bottom:20px;">
      Přizpůsobte si mapu přesně podle svých potřeb:<br><br>
      <b>Základní mapa:</b> Přepínejte mezi světlým, tmavým nebo satelitním motivem a objevujte další mapové podklady.<br><br>
      <b>Design navigace:</b> Změňte si vzhled a chování horního panelu (na výběr je například moderní průhledný, nebo klasický plný vzhled).<br><br>
      <b>Výkon a grafika:</b> Upravte si množství detailů a animací s ohledem na výkon vašeho zařízení, abyste zajistili co nejplynulejší chod aplikace.
    </div>
    <button onclick="tutNext(4)" style="background:#38bdf8;color:#0f172a;border:none;padding:10px 20px;border-radius:8px;font-weight:bold;cursor:pointer;width:100%;font-size:14px;box-shadow:0 4px 15px rgba(56,189,248,0.4);">Další ➔</button>
  </div>
  <div id="tut-step-4" class="tut-box" style="display:none;position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:90%;max-width:400px;background:#0f172a;border:1px solid #10b981;border-radius:12px;padding:20px;box-shadow:0 10px 30px rgba(0,0,0,0.8);color:white;text-align:center;">
    <h3 style="margin-bottom:15px;color:#10b981;">Podpora a Komunita</h3>
    <div style="font-size:13px;color:#cbd5e1;text-align:center;line-height:1.6;margin-bottom:20px;">
      To je z úvodu vše!<br><br>
      Pokud máte jakékoliv dotazy, nápady na zlepšení nebo narazíte na chybu, neváhejte se připojit na náš <b>Discord</b>.
    </div>
    <button onclick="tutFinish()" style="background:#10b981;color:white;border:none;padding:12px 20px;border-radius:8px;font-weight:bold;cursor:pointer;width:100%;font-size:15px;box-shadow:0 4px 15px rgba(16,185,129,0.4);">Ukončit tutoriál ✅</button>
  </div>
</div>
  <div id="map"></div>
  <div id="sw">
    <div style="font-size:17px;margin-bottom:3px;display:flex;justify-content:space-between;align-items:center;">
      <span><i class="fas fa-spinner fa-spin"></i> Mapa se startuje</span>
      <button onclick="document.getElementById('sw').style.display='none'" style="background:rgba(255,255,255,0.1);color:#fff;border:none;border-radius:4px;padding:3px 8px;font-size:12px;cursor:pointer;">Vypnout</button>
    </div>
    <div style="font-size:12px;font-weight:normal;opacity:.9;">Probíhá načítání dat — vyčkejte prosím…</div>
    <div id="sw-cd" style="margin-top:5px;font-size:11px;opacity:.8;"></div>
  </div>
  <div id="ttm"><div id="ttb">
    <button id="ttc-btn" onclick="closeTimetable()">X</button>
    <div id="ttc" style="color:white;">Načítám…</div>
  </div></div>

  <!-- NOTIFIKAČNÍ MODAL (REDESIGN) -->
  <div id="notif-modal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,0.8);z-index:9500;overflow-y:auto;padding:20px;box-sizing:border-box;">
    <div style="max-width:540px;margin:30px auto;background:rgba(15,23,42,0.98);backdrop-filter:blur(24px);border:1px solid #334155;border-radius:18px;padding:24px;box-shadow:0 25px 70px rgba(0,0,0,0.85);">
      
      <!-- Modal Header -->
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
        <div style="display:flex;align-items:center;gap:10px;">
          <div style="background:rgba(124,58,237,0.2);color:#a78bfa;width:36px;height:36px;border-radius:10px;display:flex;align-items:center;justify-content:center;font-size:18px;">🔔</div>
          <div>
            <h2 style="color:white;font-size:17px;margin:0;font-weight:700;">Upozornění na spoj</h2>
            <div style="color:#94a3b8;font-size:11px;margin-top:1px;">Nastavte si sledování autobusu v reálném čase</div>
          </div>
        </div>
        <button onclick="closeNotifModal()" style="background:#1e293b;border:1px solid #334155;color:#94a3b8;border-radius:8px;width:32px;height:32px;cursor:pointer;display:flex;align-items:center;justify-content:center;font-size:15px;transition:.2s;">✕</button>
      </div>

      <!-- Bus Info Badge -->
      <div id="notif-bus-info" style="background:rgba(124,58,237,0.12);border:1px solid rgba(124,58,237,0.35);border-radius:10px;padding:10px 14px;margin-bottom:16px;font-size:13px;color:#c4b5fd;"></div>
<div id="notif-login-btn-wrap" style="display:none;margin-bottom:16px;text-align:center;"><a href="/login?next=/interaktivnimapa" style="display:inline-block;padding:10px 20px;background:#38bdf8;color:#0f172a;font-weight:bold;border-radius:8px;text-decoration:none;">Přihlásit se a založit notifikaci</a></div>

      <!-- Navigation Tabs -->
      <div style="display:flex;gap:8px;margin-bottom:18px;background:#0f172a;padding:4px;border-radius:10px;border:1px solid #334155;">
        <button id="nt-tab-create" onclick="switchNotifTab('create')" style="flex:1;padding:8px 12px;background:#7c3aed;color:white;border:none;border-radius:8px;font-weight:bold;cursor:pointer;font-size:12px;transition:.2s;display:flex;align-items:center;justify-content:center;gap:6px;">
          <span>⚡ Nastavit pravidlo</span>
        </button>
        <button id="nt-tab-list" onclick="switchNotifTab('list')" style="flex:1;padding:8px 12px;background:transparent;color:#94a3b8;border:none;border-radius:8px;font-weight:bold;cursor:pointer;font-size:12px;transition:.2s;display:flex;align-items:center;justify-content:center;gap:6px;">
          <span>📋 Pravidla & Historie</span>
        </button>
      </div>

      <!-- TAB 1: VYTVOŘENÍ PRAVIDLA -->
      <div id="notif-pane-create">
        <!-- Druh pravidla (Jednorázové vs Opakující se) -->
        <div style="margin-bottom:16px;">
          <label style="color:#94a3b8;font-size:11px;font-weight:bold;text-transform:uppercase;display:block;margin-bottom:6px;">Režim upozornění</label>
          <div style="display:flex;gap:10px;">
            <div id="nt-type-btn-once" onclick="selectNotifType(true)" style="flex:1;padding:12px;background:rgba(124,58,237,0.2);border:2px solid #8b5cf6;border-radius:10px;cursor:pointer;transition:.2s;text-align:center;">
              <div style="font-weight:bold;color:#c4b5fd;font-size:13px;">⚡ Jednorázové</div>
              <div style="color:#94a3b8;font-size:10px;margin-top:2px;">Po splnění události se automaticky smaže</div>
            </div>
            <div id="nt-type-btn-repeat" onclick="selectNotifType(false)" style="flex:1;padding:12px;background:#1e293b;border:1px solid #334155;border-radius:10px;cursor:pointer;transition:.2s;text-align:center;">
              <div style="font-weight:bold;color:#94a3b8;font-size:13px;">🔁 Opakující se</div>
              <div style="color:#64748b;font-size:10px;margin-top:2px;">Hlásí událost při každé jízdě / den</div>
            </div>
          </div>
        </div>

        <!-- Identifikátor & Typ sledování -->
        <div style="margin-bottom:14px;background:#1e293b;border:1px solid #334155;border-radius:10px;padding:12px;">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
            <label style="color:#94a3b8;font-size:11px;font-weight:bold;text-transform:uppercase;">Sledovat podle</label>
            <div style="display:flex;gap:8px;">
              <label style="font-size:11px;color:#cbd5e1;cursor:pointer;display:flex;align-items:center;gap:4px;"><input type="radio" name="notif-id-type" value="spz" id="notif-type-spz" checked> SPZ vozu</label>
              <label style="font-size:11px;color:#cbd5e1;cursor:pointer;display:flex;align-items:center;gap:4px;"><input type="radio" name="notif-id-type" value="bus_id" id="notif-type-busid"> ID autobusu</label>
            </div>
          </div>
          <input id="notif-identifier" type="text" placeholder="SPZ nebo Bus ID" style="width:100%;padding:9px 12px;background:#0f172a;color:white;border:1px solid #334155;border-radius:6px;font-size:13px;box-sizing:border-box;">
          <input id="notif-label" type="text" placeholder="Vlastní popisek (např. Cesta do práce)" style="width:100%;margin-top:8px;padding:8px 12px;background:#0f172a;color:#cbd5e1;border:1px solid #334155;border-radius:6px;font-size:12px;box-sizing:border-box;">
        </div>

        <!-- Triggery (Události) -->
        <div style="margin-bottom:16px;">
          <label style="color:#94a3b8;font-size:11px;font-weight:bold;text-transform:uppercase;display:block;margin-bottom:8px;">Kdy odeslat upozornění?</label>
          <div style="display:flex;flex-direction:column;gap:8px;">
            <label class="notif-check-row" style="background:#1e293b;padding:8px 12px;border-radius:8px;border:1px solid #334155;display:flex;align-items:center;gap:10px;cursor:pointer;">
              <input type="checkbox" id="nt-terminal"> <span>🏁 <b>Konečná</b> – autobus dorazil do cíle</span>
            </label>
            <label class="notif-check-row" style="background:#1e293b;padding:8px 12px;border-radius:8px;border:1px solid #334155;display:flex;align-items:center;gap:10px;cursor:pointer;">
              <input type="checkbox" id="nt-new-line"> <span>🔄 <b>Nová linka</b> – autobus přešel na jinou linku</span>
            </label>
            
            <div style="background:#1e293b;padding:8px 12px;border-radius:8px;border:1px solid #334155;">
              <label style="display:flex;align-items:center;gap:10px;cursor:pointer;"><input type="checkbox" id="nt-depot-in" onchange="document.getElementById('nt-depot-name-in').style.display = this.checked ? 'block' : 'none'"> <span>🅿️ <b>Vozovna</b> – autobus zajel do vozovny</span></label>
              <select id="nt-depot-name-in" class="depot-dynamic-select" style="width:100%;margin-top:6px;padding:6px 10px;background:#0f172a;color:white;border:1px solid #334155;border-radius:6px;font-size:12px;box-sizing:border-box;display:none;">
                <option value="all">Jakákoliv vozovna</option>
              </select>
            </div>

            <div style="background:#1e293b;padding:8px 12px;border-radius:8px;border:1px solid #334155;">
              <label style="display:flex;align-items:center;gap:10px;cursor:pointer;"><input type="checkbox" id="nt-depot-out" onchange="document.getElementById('nt-depot-name-out').style.display = this.checked ? 'block' : 'none'"> <span>🚌 <b>Výjezd</b> – autobus vyjel z vozovny</span></label>
              <select id="nt-depot-name-out" class="depot-dynamic-select" style="width:100%;margin-top:6px;padding:6px 10px;background:#0f172a;color:white;border:1px solid #334155;border-radius:6px;font-size:12px;box-sizing:border-box;display:none;">
                <option value="all">Jakákoliv vozovna</option>
              </select>
            </div>

            <label class="notif-check-row" style="background:#1e293b;padding:8px 12px;border-radius:8px;border:1px solid #334155;display:flex;align-items:center;gap:10px;cursor:pointer;">
              <input type="checkbox" id="nt-started-moving"> <span>▶️ <b>Rozjetí</b> – autobus se dal do pohybu</span>
            </label>

            <div style="background:#1e293b;padding:8px 12px;border-radius:8px;border:1px solid #334155;">
              <label style="display:flex;align-items:center;gap:10px;cursor:pointer;"><input type="checkbox" id="nt-stop-near" onchange="document.getElementById('nt-stop-container').style.display = this.checked ? 'block' : 'none'"> <span>🚏 <b>Zastávka</b> – autobus přijel k zastávce:</span></label>
              <div id="nt-stop-container" style="display:none; width:100%; margin-top:8px;">
                <div style="display:flex; gap:15px; margin-bottom:6px;">
                  <label style="font-size:11px; cursor:pointer;"><input type="radio" name="nt_stop_type" value="route" checked onchange="document.getElementById('nt-stop-route-select').style.display='block'; document.getElementById('nt-stop-all-container').style.display='none';"> Zastávka na trase</label>
                  <label style="font-size:11px; cursor:pointer;"><input type="radio" name="nt_stop_type" value="all" onchange="document.getElementById('nt-stop-route-select').style.display='none'; document.getElementById('nt-stop-all-container').style.display='block';"> Jiná zastávka</label>
                </div>
                <select id="nt-stop-route-select" style="width:100%;padding:6px 10px;background:#0f172a;color:white;border:1px solid #334155;border-radius:6px;font-size:12px;box-sizing:border-box;">
                  <option value="">Načítám zastávky...</option>
                </select>
                <div id="nt-stop-all-container" style="display:none; position:relative;">
                  <input id="nt-stop-name" type="text" autocomplete="off" placeholder="Začněte psát název zastávky..." style="width:100%;padding:6px 10px;background:#0f172a;color:white;border:1px solid #334155;border-radius:6px;font-size:12px;box-sizing:border-box;">
                  <div id="nt-stop-autocomplete" style="position:absolute;top:100%;left:0;width:100%;background:#1e293b;border:1px solid #334155;border-radius:6px;max-height:140px;overflow-y:auto;z-index:100;display:none;margin-top:2px;"></div>
                </div>
              </div>
            </div>

            <div style="background:#1e293b;padding:8px 12px;border-radius:8px;border:1px solid #334155;">
              <label style="display:flex;align-items:center;gap:10px;cursor:pointer;"><input type="checkbox" id="nt-delay-thresh" onchange="document.getElementById('nt-delay-val').style.display = this.checked ? 'block' : 'none'"> <span>⏳ <b>Zpoždění</b> – překročí hranici (min)</span></label>
              <input id="nt-delay-val" type="number" min="1" max="180" placeholder="Počet minut (např. 5)" style="width:100%;margin-top:6px;padding:6px 10px;background:#0f172a;color:white;border:1px solid #334155;border-radius:6px;font-size:12px;box-sizing:border-box;display:none;">
            </div>

            <label class="notif-check-row" style="background:#1e293b;padding:8px 12px;border-radius:8px;border:1px solid #334155;display:flex;align-items:center;gap:10px;cursor:pointer;">
              <input type="checkbox" id="nt-delay-change"> <span>📈 <b>Skokové zpoždění</b> – skok o 3+ minuty</span>
            </label>
          </div>
        </div>

        <!-- Kam poslat (Kanály) -->
        <div style="margin-bottom:18px;background:rgba(56,189,248,0.08);border:1px solid rgba(56,189,248,0.3);border-radius:10px;padding:12px 14px;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;">
            <span style="color:#38bdf8;font-size:11px;font-weight:bold;text-transform:uppercase;">📬 Kam odeslat zprávu?</span>
            <button type="button" id="nt-verify-account-btn" onclick="if(window.loadNotifDeliveryInfo)window.loadNotifDeliveryInfo(true);" style="padding:2px 8px;border-radius:6px;border:1px solid rgba(56,189,248,0.4);background:rgba(56,189,248,0.12);color:#bae6fd;font-size:11px;font-weight:600;cursor:pointer;">🔄 Ověřit účet</button>
          </div>
          <div id="notif-delivery-info" style="display:flex;flex-direction:column;gap:6px;">
            <div id="notif-delivery-discord-row" style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
              <label id="notif-delivery-discord" style="display:none; cursor:pointer; align-items:center; gap:8px;">
                <input type="checkbox" id="nt-deliv-discord" checked>
                <span style="font-size:13px;color:white;"><b>Discord DM</b> – <span id="nt-deliv-discord-lbl" style="color:#94a3b8;font-size:11px;">přímá zpráva od bota</span></span>
              </label>
              <a id="nt-add-discord" href="/ucet#notifikace" target="_blank" style="display:none;padding:3px 9px;border-radius:6px;border:1px solid rgba(88,101,242,0.5);background:rgba(88,101,242,0.18);color:#c7d2fe;font-size:11px;font-weight:bold;text-decoration:none;">+ Přidat Discord</a>
            </div>
            <div id="notif-delivery-email-row" style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
              <label id="notif-delivery-email" style="display:none; cursor:pointer; align-items:center; gap:8px;">
                <input type="checkbox" id="nt-deliv-email">
                <span style="font-size:13px;color:white;"><b>E-mail</b> – <span id="nt-deliv-email-lbl" style="color:#94a3b8;font-size:11px;">notifikace do schránky</span></span>
              </label>
              <a id="nt-add-email" href="/ucet#notifikace" target="_blank" style="display:none;padding:3px 9px;border-radius:6px;border:1px solid rgba(56,189,248,0.5);background:rgba(56,189,248,0.15);color:#bae6fd;font-size:11px;font-weight:bold;text-decoration:none;">+ Přidat e-mail</a>
            </div>
            <div id="notif-delivery-none" style="color:#f59e0b;font-size:12px;display:none;">
              ⚠️ Váš profil nemá připojený Discord ani e-mail. Nastavte je v účtu.
            </div>
          </div>
        </div>


        <div id="notif-modal-msg" style="font-size:13px;min-height:18px;margin-bottom:12px;text-align:center;"></div>
        
        <!-- Akční tlačítka -->
        <div style="display:flex;gap:10px;">
          <button id="nt-submit-btn" onclick="submitNotifRule()" style="flex:1;padding:12px;background:#7c3aed;color:white;border:none;border-radius:10px;font-size:14px;font-weight:bold;cursor:pointer;box-shadow:0 4px 12px rgba(124,58,237,0.35);transition:.2s;">
            💾 Uložit jednorázové upozornění
          </button>
          <button onclick="closeNotifModal()" style="padding:12px 18px;background:#1e293b;color:#94a3b8;border:1px solid #334155;border-radius:10px;font-size:13px;cursor:pointer;">Zavřít</button>
        </div>
      </div>

      <!-- TAB 2: SEZNAM PRAVIDEL & AKTUÁLNÍ JEDNORÁZOVÁ UPOZORNĚNÍ -->
      <div id="notif-pane-list" style="display:none;">
        <div style="margin-bottom:14px;">
          <div style="color:#38bdf8;font-size:12px;font-weight:bold;text-transform:uppercase;margin-bottom:8px;display:flex;justify-content:space-between;align-items:center;">
            <span>🔔 Pravidla a aktivní notifikace</span>
            <button onclick="loadNotifRules()" style="background:transparent;border:none;color:#38bdf8;cursor:pointer;font-size:11px;">🔄 Obnovit</button>
          </div>
          <div id="notif-rules-list" style="display:flex;flex-direction:column;gap:6px;max-height:300px;overflow-y:auto;">
            <div style="color:#64748b;font-size:12px;text-align:center;padding:10px;">Zatím nemáte žádná aktivní pravidla ani jednorázové notifikace.</div>
          </div>
        </div>

        <div style="border-top:1px solid #334155;padding-top:10px;margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;">
          <span style="color:#94a3b8;font-size:11px;">📜 Historii doručených notifikací najdete ve svém účtu.</span>
          <a href="/ucet#notifikace" target="_blank" style="color:#38bdf8;font-size:11px;text-decoration:none;font-weight:bold;padding:4px 8px;background:#1e293b;border:1px solid #334155;border-radius:6px;">Otevřít /ucet ↗</a>
        </div>

        <button onclick="switchNotifTab('create')" style="margin-top:6px;width:100%;padding:10px;background:#1e293b;color:#38bdf8;border:1px solid #334155;border-radius:8px;font-size:12px;font-weight:bold;cursor:pointer;">+ Nastavit nové upozornění</button>
      </div>

    </div>
  </div>
  <!-- KONEC NOTIFIKAČNÍHO MODALU -->

  <div id="close-route-btn" onclick="closeActiveRoute()"><i class="fas fa-times"></i> Zavřít trasu</div>

  <div id="edit-route-btn" onclick="startEditRouteRoads()"><i class="fas fa-edit"></i> Silnice</div>
  <div id="save-route-btn" onclick="saveRouteRoads()"><i class="fas fa-save"></i> ULOŽIT TRASU</div>
  <div id="hud">
    <div id="hf">
      <div class="hh" id="hud-drag-handle" style="cursor: move;" title="Táhněte pro přesun"><span class="hl">📡 SLEDOVANI SPOJE (táhni)</span><button class="hb-mn" onclick="minHud()">-</button></div>
      <div id="h-trip" class="ht">Spoj: -</div>
      <div id="h-dest" class="hd">Načítám…</div>
      <div class="hr"><span style="color:#94a3b8;">SPZ:</span><span id="h-spz">-</span></div>
      <div class="hr"><span style="color:#94a3b8;">Zpoždění:</span><span id="h-delay">-</span></div>
      <div class="hr"><span style="color:#94a3b8;">Status:</span><span id="h-status" style="color:#94a3b8;font-size:11px;">-</span></div>
      <div class="hac"><button class="hb hb-jr" id="h-jr"><i class="fas fa-list"></i> JR</button><button class="hb hb-route" id="h-route" onclick="_hudShowRoute()" style="background:#1e3a8a;color:#93c5fd;" title="Zobrazit trasu"><i class="fas fa-route"></i></button><button class="hb" id="h-pin" onclick="togglePin()" style="background:#f59e0b;color:#0f172a;" title="Připnout kameru"><i class="fas fa-thumbtack"></i></button><button class="hb hb-st" onclick="stopFollow()"><i class="fas fa-times"></i></button></div>
    </div>
    <div id="hm">
      <span style="color:#38bdf8;font-size:12px;font-weight:bold;">●</span>
      <span id="hm-line" style="color:#fff;font-size:12px;font-weight:bold;"></span>
      <button onclick="maxHud()" style="color:#10b981;">+</button>
      <button onclick="stopFollow()" style="color:#ef4444;">X</button>
    </div>
  </div>
  <div id="nt-edit-pop">
    <div class="ntp-t"><span id="ntp-mode-icon">🚏</span> <span id="ntp-name">-</span></div>
    <div style="font-size:10px;color:#64748b;margin-bottom:8px;">Systémový název (pro vyhledávání v JŘ)</div>
    <label style="display:block;margin-bottom:4px;font-size:11px;color:#94a3b8;">Zobrazovaný název (prázdné = použij systémový):</label>
    <input id="ntp-dispname" type="text" placeholder="Zobrazovaný název..." style="width:100%;box-sizing:border-box;background:#0f172a;color:white;border:1px solid #334155;border-radius:4px;padding:5px 8px;font-size:12px;margin-bottom:8px;">
    <label style="display:block;margin-bottom:4px;font-size:11px;color:#94a3b8;">Mód zastávky (Doprava):</label>
    <select id="ntp-mode-select" style="width:100%;box-sizing:border-box;background:#0f172a;color:white;border:1px solid #334155;border-radius:4px;padding:5px 8px;font-size:12px;margin-bottom:8px;">
      <option value="bus">🚌 Autobus</option>
      <option value="train">🚂 Vlak</option>
      <option value="mixed">🚌🚂 Smíšená (Bus + Vlak)</option>
    </select>
    <label style="margin-bottom:6px;"><input type="checkbox" id="ntp-approx"> ⚠️ Přibližná poloha</label>
    <label style="margin-bottom:8px;"><input type="checkbox" id="ntp-substitute"> 🔀 Náhradní zastávka</label>
    <label style="margin-bottom:8px;"><input type="checkbox" id="ntp-notfound"> ❌ Nenalezeno (error)</label>
    <div style="margin-bottom:4px;font-size:11px;color:#94a3b8;">Linky přes zastávku:</div>
    <div id="ntp-lines-chips" style="display:flex;flex-wrap:wrap;gap:4px;margin-bottom:6px;min-height:22px;"></div>
    <div style="display:flex;gap:4px;margin-bottom:8px;">
      <input id="ntp-line-add" type="text" placeholder="Přidat linku (760 nebo 490760)" style="flex:1;background:#0f172a;color:white;border:1px solid #334155;border-radius:4px;padding:5px 8px;font-size:12px;" onkeydown="if(event.key==='Enter')addLineToNtStop()">
      <button onclick="addLineToNtStop()" style="background:#334155;color:#38bdf8;border:none;border-radius:4px;padding:5px 10px;cursor:pointer;font-size:12px;font-weight:bold;">＋</button>
    </div>
    <button onclick="saveNtFlags()" style="width:100%;background:#10b981;color:white;border:none;border-radius:5px;padding:7px;font-weight:bold;cursor:pointer;font-size:12px;margin-bottom:4px;">💾 Uložit vše</button>
    <button onclick="deleteNtStop()" style="width:100%;background:#7f1d1d;color:#fca5a5;border:none;border-radius:5px;padding:5px;font-size:11px;cursor:pointer;margin-bottom:4px;">🗑️ Odebrat zastávku</button>
    <button onclick="document.getElementById('nt-edit-pop').style.display='none'" style="width:100%;background:transparent;border:1px solid #334155;color:#64748b;border-radius:5px;padding:4px;font-size:11px;cursor:pointer;">Zavřít</button>
  </div>
  <div id="stop-info-pop">
    <div class="sip-name"><span id="sip-mode-icon">🚏</span> <span id="sip-name-txt">-</span></div>
    <div id="sip-dispname" style="font-size:11px;color:#64748b;margin-bottom:4px;"></div>
    <div id="sip-mode" style="font-size:10px;color:#64748b;margin-bottom:6px;"></div>
    <div class="sip-lines" id="sip-lines-wrap"></div>
    <div id="sip-note" style="font-size:10px;color:#f59e0b;margin-top:4px;"></div>
    <button id="sip-idos-btn" style="display:block;background:#38bdf8;color:#0f172a;text-align:center;border:none;border-radius:5px;font-size:12px;font-weight:bold;padding:6px;margin-top:10px;width:100%;box-sizing:border-box;transition:0.2s;cursor:pointer;" onmouseover="this.style.background='#7dd3fc'" onmouseout="this.style.background='#38bdf8'">📅 Odjezdy ze zastávky</button>
    <button onclick="document.getElementById('stop-info-pop').style.display='none'" style="background:transparent;border:1px solid #334155;color:#64748b;border-radius:5px;font-size:11px;padding:3px 8px;cursor:pointer;margin-top:6px;width:100%;">Zavřít</button>
  </div>
  <div id="idos-modal" onclick="if(event.target===this){this.style.display='none';document.getElementById('idos-iframe').src='';}" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(15,23,42,0.85);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);z-index:9000;align-items:center;justify-content:center;">
    <div id="idos-modal-box" style="background:#1e293b;width:95vw;max-width:1400px;height:95vh;border-radius:12px;border:2px solid #38bdf8;box-shadow:0 10px 40px rgba(0,0,0,0.8);display:flex;flex-direction:column;overflow:hidden;">
      <div style="display:flex;justify-content:space-between;align-items:center;padding:12px 16px;background:#0f172a;border-bottom:1px solid #334155;">
        <span style="color:#38bdf8;font-weight:bold;font-size:15px;">📅 Odjezdy ze zastávky</span>
        <button onclick="document.getElementById('idos-modal').style.display='none';document.getElementById('idos-iframe').src='';" style="background:none;border:none;color:#ef4444;font-size:20px;cursor:pointer;">✕</button>
      </div>
      <iframe id="idos-iframe" src="" style="width:100%;height:100%;border:none;background:white;"></iframe>
    </div>
  </div>
  <div id="lines-overlay-panel" style="display:none;position:fixed;top:64px;right:10px;z-index:4600;background:#0f172a;border:2px solid #38bdf8;border-radius:10px;width:290px;max-width:95vw;box-shadow:0 8px 28px rgba(0,0,0,.8);">
    <div style="display:flex;align-items:center;justify-content:space-between;padding:10px 14px;border-bottom:1px solid #1e293b;">
      <span style="color:#38bdf8;font-weight:bold;font-size:13px;">🗺️ Zobrazit linky</span>
      <button onclick="toggleLinesPanel()" style="background:none;border:none;color:#64748b;font-size:16px;cursor:pointer;">✕</button>
    </div>
    <div style="padding:10px 14px;">
      <div style="font-size:11px;color:#64748b;margin-bottom:8px;">Zadej prefix nebo číslo linky. Prázdné = vše (pomalé!)</div>
      <div style="display:flex;gap:6px;margin-bottom:8px;">
        <input id="lines-filter-inp" type="text" placeholder="490, 760, 490735..." style="flex:1;background:#1e293b;color:white;border:1px solid #334155;border-radius:5px;padding:6px 9px;font-size:12px;" onkeydown="if(event.key==='Enter')loadLinesOverlay()">
        <button onclick="loadLinesOverlay()" style="background:#38bdf8;color:#0f172a;border:none;border-radius:5px;padding:6px 12px;font-weight:bold;font-size:12px;cursor:pointer;">Zobrazit</button>
      </div>
      <button onclick="clearLinesOverlay()" style="width:100%;background:#334155;color:#94a3b8;border:none;border-radius:5px;padding:5px;font-size:11px;cursor:pointer;margin-bottom:8px;">Skrýt linky</button>
      <div id="lines-status" style="font-size:11px;color:#64748b;margin-bottom:6px;"></div>
      <div id="lines-legend" style="max-height:200px;overflow-y:auto;"></div>
    </div>
  </div>
  <div id="line-editor-panel" style="display:none;position:fixed;top:64px;right:10px;z-index:4700;background:#0f172a;border:2px solid #a855f7;border-radius:10px;width:300px;max-width:95vw;box-shadow:0 8px 28px rgba(168,85,247,.25);">
    <div style="display:flex;align-items:center;justify-content:space-between;padding:10px 14px;border-bottom:1px solid #1e293b;">
      <span style="color:#a855f7;font-weight:bold;font-size:13px;"><i class="fas fa-edit"></i> Editor linky</span>
      <button onclick="document.getElementById('line-editor-panel').style.display='none';lineEditorOff()" style="background:none;border:none;color:#64748b;font-size:16px;cursor:pointer;">✕</button>
    </div>
    <div style="padding:10px 14px;">
      <div style="font-size:11px;color:#64748b;margin-bottom:8px;">Zadej číslo linky:</div>
      <div style="display:flex;gap:6px;margin-bottom:8px;">
        <input id="le-line-inp" type="text" placeholder="735, 490735..." style="flex:1;background:#1e293b;color:white;border:1px solid #334155;border-radius:5px;padding:6px 9px;font-size:12px;" onkeydown="if(event.key==='Enter')leLoadLine()">
        <button onclick="leLoadLine()" style="background:#a855f7;color:white;border:none;border-radius:5px;padding:6px 12px;font-weight:bold;font-size:12px;cursor:pointer;">Načíst</button>
      </div>
      <div style="font-size:11px;color:#64748b;margin-bottom:6px;"><i class="fas fa-mouse-pointer"></i> Táhni bod · Klikni pro přidání</div>
      <div id="le-status" style="font-size:11px;color:#64748b;margin-bottom:6px;"></div>
      <div id="le-stops" style="max-height:260px;overflow-y:auto;"></div>
      <div style="display:flex;gap:4px;margin-top:8px;">
        <button onclick="leAddMode()" id="le-add-btn" style="flex:1;background:#334155;color:#a855f7;border:1px solid #a855f7;border-radius:5px;padding:5px;font-size:11px;cursor:pointer;"><i class="fas fa-plus"></i> Přidat</button>
        <button onclick="leSave()" style="flex:1;background:#a855f7;color:white;border:none;border-radius:5px;padding:5px;font-size:11px;font-weight:bold;cursor:pointer;"><i class="fas fa-save"></i> Uložit</button>
      </div>
    </div>
  </div>
  <div id="log-panel">
    <div class="lp-h">
      <span>📋 LOG</span>
      <div style="display:flex;gap:3px;flex-wrap:wrap;">
        <button onclick="setLogTab('all')" id="log-tab-all" style="background:#334155;color:white;">Vše</button>
        <button onclick="setLogTab('err')" id="log-tab-err">⚠️ Chyby</button>
        <button onclick="setLogTab('spz')" id="log-tab-spz">🚌 SPZ</button>
        <button onclick="setLogTab('missing')" id="log-tab-missing">📍 Chybí</button>
        <button onclick="setLogTab('conflict')" id="log-tab-conflict">⚔️ Konflikt</button>
        <button onclick="setLogTab('report')" id="log-tab-report">🔴 REPORT</button>
        <button onclick="setLogTab('approx')" id="log-tab-approx">⚠️ Přibliž.</button>
        <button onclick="setLogTab('system')" id="log-tab-system">🛠️ Systém</button>
        <button onclick="copyLog()">Kopír.</button>
        <button onclick="clearLog()">Smaž</button>
        <button onclick="document.getElementById('log-panel').style.display='none'">X</button>
      </div>
    </div>
    <div id="log-body"></div>
    <div id="log-errors-body" style="display:none;"></div>
    <div id="log-spz-body" style="display:none;max-height:200px;overflow-y:auto;padding:6px 12px;font-family:monospace;font-size:10.5px;color:#94a3b8;"></div>
    <div id="log-missing-body" style="display:none;max-height:200px;overflow-y:auto;padding:6px 12px;font-size:11px;"></div>
    <div id="log-conflict-body" style="display:none;max-height:200px;overflow-y:auto;padding:6px 12px;font-size:11px;"></div>
    <div id="log-report-body" style="display:none;max-height:240px;overflow-y:auto;padding:6px 12px;"></div>
    <div id="log-approx-body" style="display:none;max-height:200px;overflow-y:auto;padding:6px 12px;font-size:11px;"></div>
    <div id="log-system-body" style="display:none;max-height:240px;overflow-y:auto;padding:6px 12px;font-family:monospace;font-size:11px;color:#94a3b8;white-space:pre-wrap;"></div>
  </div>
  <div id="nt-add-bar" style="display:none;position:fixed;top:90px;left:50%;transform:translateX(-50%);z-index:5000;background:#1e293b;border:2px solid #f59e0b;border-radius:8px;padding:8px 14px;display:none;align-items:center;gap:8px;box-shadow:0 4px 20px rgba(0,0,0,.7);">
    <span style="color:#f59e0b;font-size:12px;font-weight:bold;">🚏 Klikni na mapu kde je zastávka</span>
    <input id="nt-add-name" type="text" placeholder="Název zastávky" style="background:#0f172a;color:white;border:1px solid #475569;border-radius:4px;padding:4px 8px;font-size:12px;width:160px;">
    <button onclick="confirmNtAdd()" style="background:#10b981;color:white;border:none;border-radius:4px;padding:5px 10px;font-size:12px;cursor:pointer;">Přidat</button>
    <button onclick="cancelNtAdd()" style="background:#334155;color:#94a3b8;border:none;border-radius:4px;padding:5px 10px;font-size:12px;cursor:pointer;">Zrušit</button>
  </div>
</div>

<div id="settings-btn-wrap">
  <button id="settings-toggle-btn" onclick="toggleSettingsPanel(event)" title="Nastavení" aria-label="Nastavení">
    <i class="fas fa-cog"></i>
  </button>
  <!-- Overlay pro zavření kliknutím mimo panel -->
  <div id="settings-overlay" onclick="closeSettingsPanel(event)" style="display:none;position:fixed;top:0;left:0;width:100vw;height:100vh;z-index:4999;"></div>
  
  <div id="settings-panel" style="display:none;margin-top:8px;background:rgba(15,23,42,0.97);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);border:1px solid rgba(56,189,248,0.4);border-radius:16px;width:min(290px,92vw);max-height:calc(100vh - 120px);overflow-y:auto;box-shadow:0 10px 40px rgba(0,0,0,0.8);padding:20px;transform-origin:top right;transition:all 0.3s cubic-bezier(0.4, 0, 0.2, 1);position:relative;z-index:5001;">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:16px;">
      <div style="color:#38bdf8;font-weight:800;font-size:15px;letter-spacing:1px;text-transform:uppercase;">Nastavení</div>
      <button onclick="closeSettingsPanel(event)" style="background:none;border:none;color:#94a3b8;font-size:18px;cursor:pointer;padding:0 4px;" title="Zavřít">✕</button>
    </div>
    
    <div style="color:white;font-size:12px;font-weight:bold;margin-bottom:8px;padding-left:4px;">Základní mapa</div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:20px;">
      <button id="bm-btn-dark" class="bm-btn" onclick="setBaseMap('dark')" style="background:#1e293b;border:1px solid #38bdf8;color:#38bdf8;padding:8px;border-radius:8px;font-size:11px;font-weight:bold;cursor:pointer;transition:0.2s;">🌙 Tmavá</button>
      <button id="bm-btn-osm" class="bm-btn" onclick="setBaseMap('osm')" style="background:#1e293b;border:1px solid #334155;color:#cbd5e1;padding:8px;border-radius:8px;font-size:11px;font-weight:bold;cursor:pointer;transition:0.2s;">🗺️ Výchozí</button>
      <button id="bm-btn-transport_dark" class="bm-btn" onclick="setBaseMap('transport_dark')" style="background:#1e293b;border:1px solid #334155;color:#cbd5e1;padding:8px;border-radius:8px;font-size:11px;font-weight:bold;cursor:pointer;transition:0.2s;">🌃 Dopravní (tmavá)</button>
      <button id="bm-btn-transport" class="bm-btn" onclick="setBaseMap('transport')" style="background:#1e293b;border:1px solid #334155;color:#cbd5e1;padding:8px;border-radius:8px;font-size:11px;font-weight:bold;cursor:pointer;transition:0.2s;">🚇 Dopravní</button>
      <button id="bm-btn-satellite" class="bm-btn" onclick="setBaseMap('satellite')" style="background:#1e293b;border:1px solid #334155;color:#cbd5e1;padding:8px;border-radius:8px;font-size:11px;font-weight:bold;cursor:pointer;transition:0.2s;">🛰️ Satelit</button>
      <button id="bm-btn-bw" class="bm-btn" onclick="setBaseMap('bw')" style="background:#1e293b;border:1px solid #334155;color:#cbd5e1;padding:8px;border-radius:8px;font-size:11px;font-weight:bold;cursor:pointer;transition:0.2s;">⚪ Černobílá</button>
    </div>

    <div style="color:white;font-size:12px;font-weight:bold;margin-bottom:8px;padding-left:4px;">Design navigace</div>
    <select id="settings-nav-design" onchange="setNavDesign(this.value)" style="width:100%;background:rgba(255,255,255,0.05);color:white;border:1px solid #334155;border-radius:8px;padding:8px;font-size:12px;outline:none;cursor:pointer;margin-bottom:16px;">
      <option value="classic" style="background:#0f172a;">Klasická (srolovací)</option>
      <option value="static" style="background:#0f172a;">Klasická (stálá)</option>
      <option value="glass" style="background:#0f172a;">Nový design (Glass - stálá)</option>
      <option value="glass-hide" style="background:#0f172a;">Nový design (Glass - srolovací)</option>
    </select>

    <div style="color:white;font-size:12px;font-weight:bold;margin-bottom:8px;padding-left:4px;">Výkon a Grafika</div>
    <div style="background:rgba(255,255,255,0.03);padding:12px;border-radius:12px;border:1px solid rgba(255,255,255,0.05);">
      <div style="display:flex;justify-content:space-between;color:#38bdf8;font-size:11px;font-weight:bold;margin-bottom:8px;">
        <span title="Nejnižší zátěž, shlukování bodů">Nízké</span>
        <span title="Střední zátěž, bez animací">Střední</span>
        <span title="Standardní animace a stíny">Vysoké</span>
        <span title="Pro silná PC, extra efekty">Ultra</span>
      </div>
      <input type="range" class="gfx-slider" id="settings-gfx-slider" min="1" max="4" step="0.01" value="3" onchange="gfxSliderChange(this)" oninput="gfxSliderInput(this, 'settings-gfx-desc')" style="margin-bottom:8px;">
      <div id="settings-gfx-desc" style="color:#94a3b8;font-size:11px;text-align:center;">Vysoké: Výchozí, plné animace (Pro běžné PC)</div>
    </div>

    <div style="color:white;font-size:12px;font-weight:bold;margin-top:16px;margin-bottom:8px;padding-left:4px;">Plynulost a filtry</div>
    <div style="background:rgba(255,255,255,0.03);padding:10px 12px;border-radius:12px;border:1px solid rgba(255,255,255,0.05);display:flex;flex-direction:column;gap:10px;">
      <label style="display:flex;align-items:center;gap:10px;cursor:pointer;color:#e2e8f0;font-size:12px;">
        <input type="checkbox" id="settings-smooth-anim" onchange="toggleSmoothAnim(this.checked)" style="width:16px;height:16px;cursor:pointer;accent-color:#38bdf8;">
        <div>
          <div style="font-weight:bold;">Plynulý pohyb všech vozidel</div>
          <div style="font-size:10px;color:#94a3b8;">Plynulá animace pro všechny vozy na mapě (nejen sledovaný)</div>
        </div>
      </label>
      <label style="display:flex;align-items:center;gap:10px;cursor:pointer;color:#e2e8f0;font-size:12px;">
        <input type="checkbox" id="settings-only-moving" onchange="toggleOnlyMovingBuses(this.checked)" style="width:16px;height:16px;cursor:pointer;accent-color:#10b981;">
        <div>
          <div style="font-weight:bold;">Pouze vozy v jízdě</div>
          <div style="font-size:10px;color:#94a3b8;">Skrýt odstavené vozy, vozovny a čekající</div>
        </div>
      </label>
      <label style="display:flex;align-items:center;gap:10px;cursor:pointer;color:#e2e8f0;font-size:12px;">
        <input type="checkbox" id="settings-advanced-telemetry" onchange="toggleAdvancedTelemetry(this.checked)" style="width:16px;height:16px;cursor:pointer;accent-color:#a855f7;">
        <div>
          <div style="font-weight:bold;">Pokročilý režim telemetrie</div>
          <div style="font-size:10px;color:#94a3b8;">Zobrazit čas u tečky vozu a detail signálu v okně</div>
        </div>
      </label>
      <label style="display:flex;align-items:center;gap:10px;cursor:pointer;color:#e2e8f0;font-size:12px;">
        <input type="checkbox" id="settings-only-pvvd" onchange="toggleOnlyPvvdBuses(this.checked)" style="width:16px;height:16px;cursor:pointer;accent-color:#38bdf8;">
        <div>
          <div style="font-weight:bold;">Vypnout polohu vozů mimo PVVD mapu</div>
          <div style="font-size:10px;color:#94a3b8;">Skryje pouze a jen vozy mimo PVVD mapu (odstavené, zmizelé, Arriva) pro lepší orientaci</div>
        </div>
      </label>
      <label style="display:flex;align-items:center;gap:10px;cursor:pointer;color:#e2e8f0;font-size:12px;">
        <input type="checkbox" id="settings-vehicle-icons" onchange="toggleVehicleIcons(this.checked)" style="width:16px;height:16px;cursor:pointer;accent-color:#38bdf8;">
        <div>
          <div style="font-weight:bold;">Ikony vozidel podle typu</div>
          <div style="font-size:10px;color:#94a3b8;">Místo barevných koleček obrázek autobusu, barva zpoždění zůstává u čísla linky</div>
        </div>
      </label>
    </div>

    <div style="margin-top:14px;">
      <button type="button" onclick="openDisappearancesModal()" style="width:100%;padding:9px 12px;background:rgba(244,114,182,0.12);border:1px solid #f472b6;color:#fbcfe8;border-radius:8px;font-size:11px;font-weight:bold;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:6px;transition:all 0.2s;" onmouseover="this.style.background='rgba(244,114,182,0.22)'" onmouseout="this.style.background='rgba(244,114,182,0.12)'">
        <i class="fas fa-history" style="color:#f472b6;"></i> Záznamy zmizení vozů z PVVD mapy
      </button>
    </div>

    <div style="margin-top:16px;padding-top:12px;border-top:1px solid rgba(255,255,255,0.08);display:flex;justify-content:space-between;align-items:center;">
      <span style="font-size:10px;color:#64748b;">OIS IDPK &copy; 2026</span>
      <div style="display:flex;align-items:center;gap:8px;">
        <a href="https://discord.gg/vmTagbC9mF" target="_blank" rel="noopener" style="font-size:11px;color:#818cf8;text-decoration:none;display:inline-flex;align-items:center;gap:5px;padding:4px 9px;border-radius:8px;background:rgba(88,101,242,0.12);border:1px solid rgba(88,101,242,0.3);transition:all 0.15s;" onmouseover="this.style.color='#a5b4fc';this.style.borderColor='rgba(88,101,242,0.6)'" onmouseout="this.style.color='#818cf8';this.style.borderColor='rgba(88,101,242,0.3)'">
          <i class="fab fa-discord" style="font-size:12px;color:#5865f2;"></i>
          <span>Discord server</span>
        </a>
        <a href="/soukromi" target="_blank" style="font-size:11px;color:#8da2cf;text-decoration:none;display:inline-flex;align-items:center;gap:5px;padding:4px 9px;border-radius:8px;background:rgba(255,255,255,0.04);border:1px solid rgba(255,255,255,0.08);transition:all 0.15s;" onmouseover="this.style.color='#38d6ff';this.style.borderColor='rgba(56,189,248,0.4)'" onmouseout="this.style.color='#8da2cf';this.style.borderColor='rgba(255,255,255,0.08)'">
        <i class="fas fa-shield-alt" style="font-size:11px;"></i>
        <span>GDPR & Soukromí</span>
      </a>
    </div>
  </div>
</div>

<!-- Modal: Záznamy zmizení vozů z PVVD mapy -->
<div id="disappearances-modal" style="display:none;position:fixed;top:0;left:0;width:100vw;height:100%;background:rgba(15,23,42,0.85);z-index:9998;align-items:center;justify-content:center;backdrop-filter:blur(8px);">
  <div style="background:#1e293b;border:1.5px solid #f472b6;border-radius:16px;width:94%;max-width:820px;max-height:86vh;overflow:hidden;box-shadow:0 20px 50px rgba(0,0,0,0.85);display:flex;flex-direction:column;">
    <div style="padding:14px 18px;border-bottom:1px solid rgba(244,114,182,0.25);display:flex;align-items:center;justify-content:space-between;background:rgba(244,114,182,0.08);">
      <div style="display:flex;align-items:center;gap:10px;">
        <span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:#f472b6;box-shadow:0 0 10px #f472b6;"></span>
        <div>
          <b style="color:#f472b6;font-size:15px;letter-spacing:0.3px;">Záznamy vozů, které zmizely z PVVD mapy</b>
          <div style="font-size:11px;color:#94a3b8;">Přesný čas a datum, SPZ, typ autobusu, GPS souřadnice a zastávka při odpojení z PVVD</div>
        </div>
      </div>
      <div style="display:flex;align-items:center;gap:10px;">
        <button onclick="loadDisappearancesList()" style="background:rgba(255,255,255,0.06);border:1px solid #475569;color:#cbd5e1;padding:4px 10px;border-radius:6px;font-size:11px;cursor:pointer;"><i class="fas fa-sync-alt"></i> Obnovit</button>
        <button onclick="closeDisappearancesModal()" style="background:transparent;border:none;color:#94a3b8;font-size:22px;cursor:pointer;padding:2px 6px;line-height:1;">&times;</button>
      </div>
    </div>
    <div id="disappearances-modal-body" style="padding:16px;overflow-y:auto;max-height:calc(86vh - 70px);display:flex;flex-direction:column;gap:10px;">
      <div style="text-align:center;color:#94a3b8;padding:30px 0;font-size:13px;">Načítám záznamy...</div>
    </div>
  </div>
</div>

<div id="setup-wizard-modal" style="display:none;position:fixed;top:0;left:0;width:100vw;height:100%;background:rgba(15,23,42,0.95);z-index:9999;align-items:center;justify-content:center;flex-direction:column;backdrop-filter:blur(10px);">
  <div style="background:#1e293b;border:2px solid #38bdf8;border-radius:16px;width:90%;max-width:500px;max-height:85vh;overflow-y:auto;padding:20px;box-shadow:0 15px 50px rgba(0,0,0,0.8);text-align:center;box-sizing:border-box;">
    <h2 id="sw-title" style="color:#38bdf8;margin-bottom:20px;font-size:28px;line-height:1.2;">Vítejte v interaktivní mapě<br><span style="color:#94a3b8;font-size:13px;font-weight:normal;display:block;margin-top:8px;">Neoficiální mapa příměstských autobusů Plzeňského kraje</span></h2>
    
    <div id="sw-step-1" class="sw-step">
      <h3 style="color:white;margin-bottom:10px;">Krok 1: Nastavení zobrazení a výkonu</h3>
      <p style="color:#94a3b8;font-size:13px;margin-bottom:20px;">Zvolte úroveň grafických detailů s ohledem na hardwarové možnosti vašeho zařízení.</p>
      
      <div style="display:flex;justify-content:space-between;color:#38bdf8;font-size:11px;font-weight:bold;margin-bottom:8px;">
        <span title="Nejnižší zátěž, shlukování bodů">Nízké</span>
        <span title="Střední zátěž, bez animací">Střední</span>
        <span title="Standardní animace a stíny">Vysoké</span>
        <span title="Pro silná PC, extra efekty">Ultra</span>
      </div>
      <input type="range" class="gfx-slider" id="sw-gfx-slider" min="1" max="4" step="0.01" value="3" onchange="gfxSliderChange(this)" oninput="gfxSliderInput(this, 'sw-gfx-desc')" style="margin-bottom:15px;">
      
      <div id="sw-gfx-desc" style="color:#fbbf24;font-size:12px;margin-bottom:15px;min-height:36px;">Vysoké: Výchozí, plné animace (Pro běžné PC)</div>
      
      <div style="font-size:11px;color:#64748b;margin-bottom:20px;">ℹ️ Tato a další nastavení můžete kdykoliv změnit přímo v mapě.</div>
      
      <button onclick="swNext(2)" style="background:#38bdf8;color:#0f172a;border:none;padding:10px 20px;border-radius:8px;font-weight:bold;cursor:pointer;width:100%;font-size:14px;box-shadow:0 4px 15px rgba(56,189,248,0.4);">Další krok ➔</button>
    </div>
    
    <div id="sw-step-2" class="sw-step" style="display:none;">
      <h3 style="color:white;margin-bottom:10px;">Krok 2: Vzhled mapy</h3>
      <p style="color:#94a3b8;font-size:13px;margin-bottom:20px;">Jaký podklad mapy se vám nejvíce líbí?</p>
      
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:15px;">
         <button id="sw-bm-dark" onclick="selectSwTheme('dark')" style="background:#1e293b;border:2px solid #38bdf8;color:white;padding:15px;border-radius:12px;cursor:pointer;font-weight:bold;font-size:16px;box-shadow:0 4px 15px rgba(56,189,248,0.3);">🌙 Tmavá</button>
         <button id="sw-bm-osm" onclick="selectSwTheme('osm')" style="background:#1e293b;border:2px solid #334155;color:#cbd5e1;padding:15px;border-radius:12px;cursor:pointer;font-weight:bold;font-size:16px;box-shadow:0 4px 10px rgba(0,0,0,0.5);">🗺️ Výchozí</button>
      </div>
      
      <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin-bottom:20px;">
         <button id="sw-bm-transport_dark" onclick="selectSwTheme('transport_dark')" style="background:#1e293b;border:1px solid #334155;color:#cbd5e1;padding:10px;border-radius:8px;cursor:pointer;font-weight:bold;font-size:12px;">🌃 Dopravní</button>
         <button id="sw-bm-bw" onclick="selectSwTheme('bw')" style="background:#1e293b;border:1px solid #334155;color:#cbd5e1;padding:10px;border-radius:8px;cursor:pointer;font-weight:bold;font-size:12px;">⚪ Černobílá</button>
         <button id="sw-bm-satellite" onclick="selectSwTheme('satellite')" style="background:#1e293b;border:1px solid #334155;color:#cbd5e1;padding:10px;border-radius:8px;cursor:pointer;font-weight:bold;font-size:12px;">🛰️ Satelit</button>
      </div>

      <div id="sw-theme-preview" style="width:100%;height:140px;border-radius:12px;margin-bottom:15px;border:2px solid #334155;overflow:hidden;position:relative;z-index:1;"></div>
      
      <div style="font-size:11px;color:#64748b;margin-bottom:15px;">ℹ️ Tato a další nastavení můžete kdykoliv změnit přímo v mapě.</div>
      
      <button onclick="swNext(3)" style="background:#10b981;color:white;border:none;padding:12px 20px;border-radius:8px;font-weight:bold;cursor:pointer;width:100%;font-size:15px;box-shadow:0 4px 15px rgba(16,185,129,0.4);">Použít tento motiv ➔</button>
    </div>
    
    <div id="sw-step-3" class="sw-step" style="display:none;">
      <h3 style="color:white;margin-bottom:10px;">Krok 3: Tutoriál a tipy</h3>
      <div style="color:#94a3b8;font-size:13px;margin-bottom:20px;text-align:left;background:#0f172a;padding:15px;border-radius:8px;border:1px solid #334155;line-height:1.6;">
        Tento nástroj poskytuje reálný přehled autobusů. Abyste mapu využili na maximum, připravili jsme krátký interaktivní tutoriál.
      </div>
      <div style="display:flex;gap:10px;">
        <button onclick="swFinish()" style="background:#334155;color:white;border:none;padding:12px;border-radius:8px;font-weight:bold;cursor:pointer;flex:1;font-size:13px;">Přeskočit tutoriál</button>
        <button onclick="startTutorial()" style="background:#38bdf8;color:#0f172a;border:none;padding:12px;border-radius:8px;font-weight:bold;cursor:pointer;flex:1;font-size:13px;box-shadow:0 4px 15px rgba(56,189,248,0.4);">Spustit tutoriál ➔</button>
      </div>
    </div>
  </div>
</div>



<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script src="https://unpkg.com/leaflet.markercluster@1.5.3/dist/leaflet.markercluster.js"></script>
<script src="https://unpkg.com/leaflet-routing-machine@3.2.12/dist/leaflet-routing-machine.js"></script>

<script>
window.swPreviewMap = null;
window.swPreviewLayer = null;
window.busMarkersMap = new Map();

const IS_ADMIN=__IS_ADMIN__;

// === GRAFIKA A PRŮVODCE ===
function updateGfxDesc(val, descEl) {
  let txt = "";
  if(val==1) txt="Nízké – Doporučeno pro slabší zařízení (např. běžné mobilní telefony)";
  else if(val==2) txt="Střední – Doporučeno pro méně výkonné počítače a výkonnější mobily";
  else if(val==3) txt="Vysoké – Doporučeno pro standardně výkonné počítače";
  else if(val==4) txt="Ultra – Doporučeno pro výkonné počítače";
  if(descEl) descEl.textContent = txt;
}

function selectSwTheme(type) {
  setBaseMap(type);
  document.querySelectorAll('[id^="sw-bm-"]').forEach(b => {
    b.style.borderColor = '#334155';
    b.style.color = '#cbd5e1';
    b.style.boxShadow = '0 4px 10px rgba(0,0,0,0.5)';
  });
  let activeBtn = document.getElementById('sw-bm-' + type);
  if(activeBtn) {
    activeBtn.style.borderColor = '#38bdf8';
    activeBtn.style.color = 'white';
    activeBtn.style.boxShadow = '0 4px 15px rgba(56,189,248,0.3)';
  }
  
  if (!window.swPreviewMap) return;
  if (window.swPreviewLayer) { window.swPreviewMap.removeLayer(window.swPreviewLayer); }
  
  let urls = {
    dark: 'https://tiles.stadiamaps.com/tiles/alidade_smooth_dark/{z}/{x}/{y}{r}.png?api_key=68be98ba-5497-41e4-b14e-0aaa9649aafd',
    osm: 'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',
    transport_dark: 'https://{s}.tile.thunderforest.com/transport-dark/{z}/{x}/{y}.png?apikey=086ca59fb24640be82e5259e96c7a0cb',
    bw: 'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',
    satellite: 'https://mt1.google.com/vt/lyrs=s&x={x}&y={y}&z={z}'
  };
  if(urls[type]) {
    let opts = (type === 'bw') ? {className: 'map-bw-filter'} : {};
    window.swPreviewLayer = L.tileLayer(urls[type], opts).addTo(window.swPreviewMap);
  }
}

let sliderAnimId = null;

function animateSliderTo(el, targetValue, descId) {
  if (sliderAnimId) { cancelAnimationFrame(sliderAnimId); sliderAnimId = null; }
  let startVal = parseFloat(el.value);
  let endVal = targetValue;
  let duration = 600; // 0.6 seconds
  let startTime = null;
  
  function step(timestamp) {
    if (!startTime) startTime = timestamp;
    let progress = (timestamp - startTime) / duration;
    if (progress > 1) progress = 1;
    let ease = 1 - Math.pow(1 - progress, 3); // easeOutCubic
    let currentVal = startVal + (endVal - startVal) * ease;
    
    el.value = currentVal.toFixed(2);
    gfxSliderInput(el, descId, true);
    
    if (progress < 1) {
      sliderAnimId = requestAnimationFrame(step);
    } else {
      sliderAnimId = null;
      el.value = endVal;
      gfxSliderInput(el, descId, true);
      setGraphicsLevel(endVal);
    }
  }
  sliderAnimId = requestAnimationFrame(step);
}

function gfxSliderInput(el, descId, isAnim=false) {
  if (!isAnim && sliderAnimId) { cancelAnimationFrame(sliderAnimId); sliderAnimId = null; }
  let val = parseFloat(el.value);
  let rVal = Math.round(val);
  let pct = (val - 1) / 3 * 100;
  let c = "#38bdf8";
  if(rVal === 1) c = "#10b981";
  else if(rVal === 2) c = "#fbbf24";
  else if(rVal === 3) c = "#ef4444";
  else if(rVal === 4) c = "#a855f7";
  el.style.background = `linear-gradient(to right, ${c} ${pct}%, #334155 ${pct}%)`;
  updateGfxDesc(rVal, document.getElementById(descId));
}

function gfxSliderChange(el) {
  let rVal = Math.round(parseFloat(el.value));
  let descId = (el.id === 'sw-gfx-slider') ? 'sw-gfx-desc' : 'settings-gfx-desc';
  animateSliderTo(el, rVal, descId);
}

function setGraphicsLevel(level, isInit=false) {
  level = parseInt(level);
  localStorage.setItem('graphics_level', level);
  document.body.classList.remove('low-graphics', 'medium-graphics', 'high-graphics', 'ultra-graphics');
  
  if(level===1) document.body.classList.add('low-graphics');
  else if(level===2) document.body.classList.add('medium-graphics');
  else if(level===3) document.body.classList.add('high-graphics');
  else if(level===4) document.body.classList.add('ultra-graphics');
  
  let sld1 = document.getElementById('settings-gfx-slider');
  let sld2 = document.getElementById('sw-gfx-slider');
  if(sld1 && Math.round(parseFloat(sld1.value)) !== level) { sld1.value = level; gfxSliderInput(sld1, 'settings-gfx-desc'); }
  if(sld2 && Math.round(parseFloat(sld2.value)) !== level) { sld2.value = level; gfxSliderInput(sld2, 'sw-gfx-desc'); }
  
  localStorage.setItem('low_graphics_mode', level === 1 ? '1' : '0');
  let lgCb = document.getElementById('settings-low-graphics');
  if (lgCb) lgCb.checked = (level === 1);
  updateGfxDesc(level, document.getElementById('settings-gfx-desc'));
  updateGfxDesc(level, document.getElementById('sw-gfx-desc'));

  if(window.map && window.busMarkersMap) {
    let needsCluster = (level === 1);
    let hasCluster = !!(window.ml && window.ml.refreshClusters);
    
    if (needsCluster !== hasCluster || isInit) {
      if(window.ml && map.hasLayer(window.ml)) map.removeLayer(window.ml);
      if (needsCluster) {
        window.ml = L.markerClusterGroup({ disableClusteringAtZoom: 16, maxClusterRadius: (window.innerWidth < 768) ? 45 : 35, spiderfyOnMaxZoom: true, showCoverageOnHover: false, zoomToBoundsOnClick: true });
      } else {
        window.ml = L.layerGroup();
      }
      window.ml.addTo(map);
      
      for (const marker of window.busMarkersMap.values()) {
        window.ml.addLayer(marker);
      }
      
      if(!isInit && typeof fetchBuses === 'function') fetchBuses();
    }
  }
}

// === HLADKÝ POHYB VOZIDEL (ANIMACE) & FILTR POUZE V JÍZDĚ (Body 1, 4, 5) ===
window.isSmoothAnimActive = function() {
  let custom = localStorage.getItem('smooth_anim_enabled');
  if (custom !== null) return custom === 'true';
  return false; // Výchozí: vypnuto pro okamžitou odezvu a přesnou shodu s PVVD
};

window.toggleSmoothAnim = function(enabled) {
  localStorage.setItem('smooth_anim_enabled', enabled ? 'true' : 'false');
  let cb = document.getElementById('settings-smooth-anim');
  if (cb) cb.checked = enabled;
};

// === POKROČILÝ REŽIM (TELEMETRIE A STÁŘÍ POLOHY) ===
window.isAdvancedTelemetryActive = function() {
  return localStorage.getItem('advanced_telemetry_enabled') === 'true'; // Výchozí: vypnuto
};

window.toggleAdvancedTelemetry = function(enabled) {
  localStorage.setItem('advanced_telemetry_enabled', enabled ? 'true' : 'false');
  let cb = document.getElementById('settings-advanced-telemetry');
  if (cb) cb.checked = enabled;
  if (typeof fetchBuses === 'function') fetchBuses();
};

// === IKONY VOZIDEL PODLE TYPU (volitelné, výchozí: vypnuto) ===
window.vehicleIconsOn = (localStorage.getItem('vehicle_type_icons') === 'true');

window.toggleVehicleIcons = function(enabled) {
  window.vehicleIconsOn = enabled;
  localStorage.setItem('vehicle_type_icons', enabled ? 'true' : 'false');
  if (typeof fetchBuses === 'function') fetchBuses();
};

const VEHICLE_ICONS = [
  [/irisbus/, 'irisbus'],
  [/crossway.*(13|12[.,]9)/, 'iveco13'],
  [/crossway.*(line|10[.,]8)/, 'iveco-crossway-le-line-10-8m'],
  [/man.*(293|lion)/, 'man-el-293-lion-s-city-le-u'],
  [/setra.*416/, 'setra-s-416-le-business'],
  [/setra.*418/, 'setra-s-418-le-business'],
  [/setra.*518/, 'setra518le'],
  [/dekstra/, 'dekstra'],
  [/rosero/, 'rosero'],
  [/sor.*10[.,]5/, 'sor10-5'],
  [/sor.*12/, 'sor12']
];
function vehicleIconName(vType) {
  let t = String(vType || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  let hit = VEHICLE_ICONS.find(v => v[0].test(t));
  return hit ? hit[1] : 'unknow';
}

window.onlyMovingBuses = (localStorage.getItem('only_moving_buses') === 'true');

window.toggleOnlyMovingBuses = function(forceVal) {
  if (typeof forceVal === 'boolean') {
    window.onlyMovingBuses = forceVal;
  } else {
    window.onlyMovingBuses = !window.onlyMovingBuses;
  }
  localStorage.setItem('only_moving_buses', window.onlyMovingBuses ? 'true' : 'false');
  let cb = document.getElementById('settings-only-moving');
  if (cb) cb.checked = window.onlyMovingBuses;
  let btn = document.getElementById('moving-only-btn');
  if (btn) {
    if (window.onlyMovingBuses) {
      btn.style.background = 'rgba(16, 185, 129, 0.25)';
      btn.style.borderColor = '#10b981';
      btn.style.color = '#34d399';
      btn.innerHTML = '<i class="fas fa-play"></i> Pouze v jízdě (AKTIVNÍ)';
    } else {
      btn.style.background = '';
      btn.style.borderColor = '';
      btn.style.color = '';
      btn.innerHTML = '<i class="fas fa-play"></i> Pouze v jízdě';
    }
  }
  if (typeof fetchBuses === 'function') fetchBuses();
};

window.onlyPvvdBuses = (localStorage.getItem('only_pvvd_buses') === 'true');

window.toggleOnlyPvvdBuses = function(forceVal) {
  if (typeof forceVal === 'boolean') {
    window.onlyPvvdBuses = forceVal;
  } else {
    window.onlyPvvdBuses = !window.onlyPvvdBuses;
  }
  localStorage.setItem('only_pvvd_buses', window.onlyPvvdBuses ? 'true' : 'false');
  let cb = document.getElementById('settings-only-pvvd');
  if (cb) cb.checked = window.onlyPvvdBuses;
  if (typeof fetchBuses === 'function') fetchBuses();
};

window.openDisappearancesModal = function() {
  let m = document.getElementById('disappearances-modal');
  if (m) m.style.display = 'flex';
  window.loadDisappearancesList();
};

window.closeDisappearancesModal = function() {
  let m = document.getElementById('disappearances-modal');
  if (m) m.style.display = 'none';
};

window.loadDisappearancesList = function() {
  let b = document.getElementById('disappearances-modal-body');
  if (!b) return;
  b.innerHTML = '<div style="text-align:center;color:#94a3b8;padding:30px 0;font-size:13px;"><i class="fas fa-spinner fa-spin"></i> Načítám záznamy zmizení...</div>';
  fetch('/api/pvvd_disappearances?limit=100')
    .then(r => {
      if (!r.ok) throw new Error('Server vrátil HTTP ' + r.status);
      return r.json();
    })
    .then(data => {
      if (!data || !data.disappearances || data.disappearances.length === 0) {
        b.innerHTML = '<div style="text-align:center;color:#64748b;padding:30px 0;font-size:13px;">Zatím nejsou zaznamenána žádná zmizení autobusů z PVVD mapy.</div>';
        return;
      }
      let html = '<div style="display:grid;grid-template-columns:1fr;gap:8px;">';
      data.disappearances.forEach(item => {
        let spzBadge = item.spz ? `<span style="background:#0f172a;border:1px solid #f472b6;color:#ffffff;padding:2px 8px;border-radius:4px;font-family:monospace;font-weight:bold;font-size:12px;">${item.spz}</span>` : '<span style="color:#64748b;">Neznámá SPZ</span>';
        let lineInfo = item.line ? `<span style="background:#3b82f6;color:white;padding:2px 6px;border-radius:4px;font-weight:bold;font-size:11px;">${item.line}</span>` : '';
        let destInfo = item.destination ? `<span style="color:#cbd5e1;font-size:11px;">➔ ${item.destination}</span>` : '';
        let stop = item.nearest_stop || 'Neznámá zastávka';
        let vType = item.vehicle_type || 'Neznámý typ';
        let driver = item.driver ? `<span style="color:#94a3b8;font-size:10px;"><i class="fas fa-user" style="color:#38bdf8;"></i> ${item.driver}</span>` : '';
        let coords = (item.lat && item.lng) ? `${Number(item.lat).toFixed(5)}, ${Number(item.lng).toFixed(5)}` : '';
        let focusBtn = (item.lat && item.lng) ? `<button onclick="focusDisappearedBusOnMap(${item.lat}, ${item.lng}, '${item.bus_id}')" style="background:#f472b6;color:#0f172a;border:none;padding:5px 10px;border-radius:6px;font-size:11px;font-weight:bold;cursor:pointer;display:inline-flex;align-items:center;gap:4px;box-shadow:0 2px 8px rgba(244,114,182,0.4);"><i class="fas fa-crosshairs"></i> Na mapu</button>` : '';

        html += `
          <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(244,114,182,0.2);border-radius:10px;padding:10px 14px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;">
            <div style="display:flex;flex-direction:column;gap:4px;min-width:220px;">
              <div style="display:flex;align-items:center;gap:8px;">
                ${spzBadge}
                ${lineInfo}
                ${destInfo}
              </div>
              <div style="display:flex;align-items:center;gap:12px;font-size:11px;color:#94a3b8;flex-wrap:wrap;">
                <span><i class="fas fa-bus-alt" style="color:#10b981;"></i> <b style="color:#e2e8f0;">${vType}</b></span>
                <span><i class="fas fa-map-pin" style="color:#f59e0b;"></i> ${stop}</span>
                ${driver}
              </div>
            </div>
            <div style="display:flex;align-items:center;gap:14px;">
              <div style="text-align:right;">
                <div style="color:#fbcfe8;font-size:12px;font-weight:bold;font-family:monospace;"><i class="far fa-clock" style="margin-right:4px;"></i>${item.disappeared_at || ''}</div>
                <div style="color:#64748b;font-size:10px;font-family:monospace;">${coords}</div>
              </div>
              ${focusBtn}
            </div>
          </div>
        `;
      });
      html += '</div>';
      b.innerHTML = html;
    })
    .catch(err => {
      b.innerHTML = '<div style="text-align:center;color:#ef4444;padding:20px 0;font-size:12px;">Chyba načítání záznamů: ' + err.message + '</div>';
    });
};

window.focusDisappearedBusOnMap = function(lat, lng, busId) {
  window.closeDisappearancesModal();
  if (window.map) {
    window.map.flyTo([lat, lng], 16, { animate: true, duration: 1 });
    setTimeout(() => {
      if (window.busMarkersMap && window.busMarkersMap.has(busId)) {
        let m = window.busMarkersMap.get(busId);
        if (m && typeof m.openPopup === 'function') m.openPopup();
      }
    }, 1100);
  }
};

// === SPOLÉHLIVÁ BATCH ANIMACE MARKERŮ (optimalizováno pro mobil) ===
let _animationQueue = [];
let _animationFrameId = null;
let _animationStartTime = 0;

function _processAnimationQueue(nowTime) {
  if (!_animationQueue.length) {
    _animationFrameId = null;
    return;
  }
  const elapsed = nowTime - _animationStartTime;
  let remaining = [];
  for (const item of _animationQueue) {
    if (!item) continue; // Skip cancelled animations
    const { marker, startLat, startLng, targetLat, targetLng, duration, isTrain } = item;
    const progress = Math.min(elapsed / duration, 1.0);
    const ease = progress < 0.5 ? 2 * progress * progress : -1 + (4 - 2 * progress) * progress;
    const curLat = startLat + (targetLat - startLat) * ease;
    const curLng = startLng + (targetLng - startLng) * ease;
    marker.setLatLng([curLat, curLng]);
    if (progress < 1.0) {
      remaining.push(item);
    }
  }
  _animationQueue = remaining;
  if (_animationQueue.length) {
    _animationFrameId = requestAnimationFrame(_processAnimationQueue);
  } else {
    _animationFrameId = null;
  }
}

function _scheduleAnimation() {
  if (!_animationFrameId) {
    _animationStartTime = performance.now();
    _animationFrameId = requestAnimationFrame(_processAnimationQueue);
  }
}

function animateMarkerTo(marker, targetLat, targetLng, durationMs = 800) {
  if (!marker) return;
  let curPos = marker.getLatLng();
  let startLat = curPos.lat;
  let startLng = curPos.lng;
  
  // Skip animation for tiny movements (< ~11 meters) - just jump
  if (Math.abs(startLat - targetLat) < 0.0001 && Math.abs(startLng - targetLng) < 0.0001) {
    marker.setLatLng([targetLat, targetLng]);
    return;
  }
  
  let dLat = Math.abs(startLat - targetLat);
  let dLng = Math.abs(startLng - targetLng);
  
  // Vypočítat přibližnou vzdálenost v km (1 deg ≈ 111 km)
  let distanceKm = Math.sqrt(dLat * dLat + dLng * dLng) * 111;
  
  // Detekce vlaku: marker._busId -> najít bus data
  let isTrain = false;
  let busId = marker._busId;
  if (busId && window.busDataById) {
    let busData = window.busDataById.get(busId);
    if (busData && busData.is_train) isTrain = true;
  }
  // Fallback: detekce podle ikony (vlaky mají square marker)
  if (!isTrain && marker._lastIconHtml && marker._lastIconHtml.includes('rx="3"')) {
    isTrain = true;
  }
  
  // Grafický režim: 1=low, 2=medium, 3=high, 4=ultra
  let gfxLevel = 3;
  try {
    let saved = localStorage.getItem('graphics_level');
    if (saved) gfxLevel = parseInt(saved, 10);
  } catch(e) {}
  
  // Low graphics = žádná animace (okamžitý skok)
  if (gfxLevel === 1) {
    marker.setLatLng([targetLat, targetLng]);
    return;
  }
  
  // VLAKY: Pokud je to nevraživý skok (> 50km) -> okamžitý skok bez animace
  // Vlaky nemohou skákat přes půlku kraje za 10 sekund - to je chyba dat
  if (isTrain && distanceKm > 50) {
    marker.setLatLng([targetLat, targetLng]);
    return;
  }
  
  // Detekce mobilního zařízení
  const isMobile = window.innerWidth < 768 || /Mobi|Android/i.test(navigator.userAgent);
  
  // Pro velkou vzdálenost (teleportace > 5km): animace pomalejší podle vzdálenosti
  // Medium: max 1.5s, High/Ultra: max 3s
  let maxTeleportDuration = (gfxLevel >= 3) ? 3000 : 1500;
  // Na mobilu s medium grafikou: zkrátit teleportaci na max 1s
  if (isMobile && gfxLevel === 2) maxTeleportDuration = 1000;
  let teleportDuration = Math.min(500 + distanceKm * 80, maxTeleportDuration);
  
  // Pokud je to velký skok (> 8km) - teleportace s animací podle vzdálenosti
  if (dLat > 0.08 || dLng > 0.08) {
    durationMs = teleportDuration;
  }
  
  // Normální pohyb: používat předanou durationMs (default 800ms)
  // Medium graphics: zkrátit na 500ms (na mobilu na 300ms)
  if (dLat <= 0.08 && dLng <= 0.08) {
    if (gfxLevel === 2) {
      durationMs = Math.min(durationMs, isMobile ? 300 : 500);
    }
  }
  
  // Zrušit předchozí animaci tohoto markeru (pokud běží)
  if (marker._animQueueIdx !== undefined) {
    _animationQueue[marker._animQueueIdx] = null;
  }
  
  // Přidat do fronty batch animace
  const queueItem = {
    marker,
    startLat,
    startLng,
    targetLat,
    targetLng,
    duration: durationMs,
    isTrain
  };
  marker._animQueueIdx = _animationQueue.push(queueItem) - 1;
  
  // Spustit batch animaci pokud neběží
  _scheduleAnimation();
}

function swNext(step) {
  document.querySelectorAll('.sw-step').forEach(e=>e.style.display='none');
  let s = document.getElementById('sw-step-'+step);
  if(s) s.style.display='block';
  
  if(step === 2) {
    if(!window.swPreviewMap) {
      window.swPreviewMap = L.map('sw-theme-preview', {
        zoomControl: false, dragging: false, scrollWheelZoom: false,
        doubleClickZoom: false, keyboard: false, touchZoom: false, attributionControl: false
      }).setView([49.7535, 13.3050], 14);
    }
    setTimeout(() => {
      window.swPreviewMap.invalidateSize();
      let current = window.currentBaseMap || 'osm';
      selectSwTheme(current);
    }, 150);
  }
}

function swFinish() {
  localStorage.setItem('setup_wizard_done', 'true');
  document.getElementById('setup-wizard-modal').style.display='none';
  let gfx = document.getElementById('sw-gfx-slider').value;
  setGraphicsLevel(gfx);
}

function startTutorial() {
  document.getElementById('setup-wizard-modal').style.display='none';
  let gfx = document.getElementById('sw-gfx-slider').value;
  setGraphicsLevel(gfx);
  document.getElementById('tutorial-overlay').style.display='block';
  tutNext(1);
}

function tutNext(step) {
  document.querySelectorAll('.tut-box').forEach(e => e.style.display='none');
  
  let nav = document.getElementById('top-nav');
  if (nav) { nav.style.zIndex = ''; nav.style.position = ''; nav.style.pointerEvents = ''; }
  let setBtn = document.getElementById('settings-btn-wrap');
  if (setBtn) { setBtn.style.zIndex = ''; setBtn.style.pointerEvents = ''; }
  let setPan = document.getElementById('settings-panel');
  if (setPan) { setPan.style.zIndex = ''; setPan.classList.remove('open'); setPan.style.display='none'; }

  let s = document.getElementById('tut-step-'+step);
  if(s) s.style.display='block';
  
  if (step === 2) {
    if (nav) {
      nav.style.zIndex = '10001';
      if (window.getComputedStyle(nav).position === 'static') nav.style.position = 'relative';
      nav.style.pointerEvents = 'none';
    }
  } else if (step === 3) {
    if (setBtn) { setBtn.style.zIndex = '10001'; setBtn.style.pointerEvents = 'none'; }
    if (setPan) {
      setPan.style.zIndex = '10001';
      setPan.style.display = 'block';
      setTimeout(() => setPan.classList.add('open'), 10);
    }
  }
}

function tutFinish() {
  localStorage.setItem('setup_wizard_done', 'true');
  document.getElementById('tutorial-overlay').style.display='none';
  tutNext(-1); // Cleanup highlights
}

// === ADMIN ===
let adminInputCache={};
function saveAdminInputs(){
  if(!IS_ADMIN)return;
  document.querySelectorAll('[id^="adm_spz_"]').forEach(el=>{if(el.value!==el.getAttribute('data-orig'))adminInputCache['spz_'+el.id.replace('adm_spz_','')]=el.value;});
  document.querySelectorAll('[id^="adm_type_"]').forEach(el=>{if(el.value!==el.getAttribute('data-orig'))adminInputCache['type_'+el.id.replace('adm_type_','')]=el.value;});
  document.querySelectorAll('[id^="adm_st_"]').forEach(el=>{if(el.value!==el.getAttribute('data-orig'))adminInputCache['st_'+el.id.replace('adm_st_','')]=el.value;});
  document.querySelectorAll('[id^="adm_note_"]').forEach(el=>{if(el.value!==el.getAttribute('data-orig'))adminInputCache['note_'+el.id.replace('adm_note_','')]=el.value;});
  document.querySelectorAll('[id^="adm_driver_"]').forEach(el=>{if(el.value!==el.getAttribute('data-orig'))adminInputCache['driver_'+el.id.replace('adm_driver_','')]=el.value;});
}
function restoreAdminInput(busId,ft){let v=adminInputCache[ft+'_'+busId];return(v!==undefined&&v!==null)?v:null;}

// === ZACHOVÁNÍ POZICE SCROLLU POPUPU PŘI TICKU ===
window._popupScrollPositions = {};
document.addEventListener('scroll', (e) => {
  if (e.target && e.target.classList && e.target.classList.contains('leaflet-popup-content') && openPopupBusId) {
    window._popupScrollPositions[openPopupBusId] = e.target.scrollTop;
  }
}, true);

// === ZMRAZENÍ SCREENU A POHYBU (POUZE ADMIN) ===
window.adminFreezeMode = false;

window.updateFreezeUi = function() {
  const btn = document.getElementById('admin-screen-freeze-btn');
  const banner = document.getElementById('admin-freeze-banner');
  const isFr = Boolean(window.adminFreezeMode);

  if (btn) {
    if (isFr) {
      btn.style.background = 'linear-gradient(135deg, #0284c7, #0ea5e9)';
      btn.style.borderColor = '#38bdf8';
      btn.style.color = '#ffffff';
      btn.style.boxShadow = '0 0 20px rgba(56,189,248,0.95), 0 4px 14px rgba(0,0,0,0.6)';
      btn.style.transform = 'scale(1.12)';
      btn.title = '🧊 Odmrazit mapu a obnovit živé sledování (pouze Admin)';
    } else {
      btn.style.background = '#0f172a';
      btn.style.borderColor = '#334155';
      btn.style.color = '#94a3b8';
      btn.style.boxShadow = '0 6px 18px rgba(0,0,0,0.6)';
      btn.style.transform = 'scale(1)';
      btn.title = '🧊 Zmrazit mapu a statusy pro úpravy (pouze Admin)';
    }
  }

  if (banner) {
    banner.style.display = isFr ? 'flex' : 'none';
  }
};

window.toggleAdminFreeze = function() {
  if (!IS_ADMIN) return;
  window.adminFreezeMode = !window.adminFreezeMode;
  window.updateFreezeUi();
  if (window.adminFreezeMode) {
    showAdminToast('🧊 Mapa zmrazena – vozy i statusy zůstávají stát pro úpravy');
  } else {
    showAdminToast('☀️ Mapa odmrazena – živá data obnovena');
    fetchBuses();
  }
};

function initAdminFreezeControls() {
  if (!IS_ADMIN) return;
  if (!document.getElementById('admin-screen-freeze-btn')) {
    let btn = document.createElement('button');
    btn.id = 'admin-screen-freeze-btn';
    btn.setAttribute('onclick', 'toggleAdminFreeze()');
    btn.title = '🧊 Zmrazit mapu a statusy pro úpravy (pouze Admin)';
    btn.style.cssText = 'position:fixed;bottom:24px;left:16px;z-index:9999;width:44px;height:44px;border-radius:50%;background:#0f172a;border:2px solid #334155;color:#94a3b8;font-size:22px;cursor:pointer;display:flex;align-items:center;justify-content:center;box-shadow:0 6px 18px rgba(0,0,0,0.6);transition:all .25s;touch-action:manipulation;';
    btn.innerHTML = '🧊';
    document.body.appendChild(btn);
  }

  if (!document.getElementById('admin-freeze-banner')) {
    let banner = document.createElement('div');
    banner.id = 'admin-freeze-banner';
    banner.style.cssText = 'display:none;position:fixed;top:14px;left:50%;transform:translateX(-50%);background:rgba(2,132,199,0.92);backdrop-filter:blur(6px);color:white;border:1px solid #38bdf8;padding:6px 16px;border-radius:20px;font-size:12px;font-weight:bold;z-index:9999;box-shadow:0 4px 15px rgba(0,0,0,0.4);align-items:center;gap:8px;';
    banner.innerHTML = '<span>🧊 Režim zmrazení aktivní – vozy a statusy zůstávají stát</span><button onclick="toggleAdminFreeze()" style="background:#0f172a;color:#38bdf8;border:1px solid #38bdf8;border-radius:12px;padding:2px 8px;font-size:11px;font-weight:bold;cursor:pointer;margin-left:4px;">Odmrazit</button>';
    document.body.appendChild(banner);
  }
}

if (document.body) {
  initAdminFreezeControls();
} else {
  document.addEventListener('DOMContentLoaded', initAdminFreezeControls);
}

let _toastT=null;
function showAdminToast(msg,ok=true){
  let t=document.getElementById('admin-toast');
  if(!t){t=document.createElement('div');t.id='admin-toast';t.style.cssText='position:fixed;bottom:80px;left:50%;transform:translateX(-50%);background:#1e293b;padding:9px 20px;font-size:12px;font-weight:bold;z-index:9999;border-radius:20px;white-space:nowrap;transition:opacity .4s;pointer-events:none;';document.body.appendChild(t);}
  t.textContent=msg;t.style.color=ok?'#10b981':'#ef4444';t.style.border='1px solid '+(ok?'#10b981':'#ef4444');t.style.opacity='1';
  clearTimeout(_toastT);_toastT=setTimeout(()=>{t.style.opacity='0';},3500);
}
async function adminAction(action,busId,extraData={}){
  saveAdminInputs();showAdminToast('Odesílám...');
  try{
    let res=await fetch('/api/admin/map_action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action,bus_id:busId,...extraData})});
    let data=await res.json();
    if(data.status==='success'){
      showAdminToast(data.message || 'Uloženo - systém zpracovává');
      if(action==='hard_refresh'){
        let m=window.busMarkersMap.get(busId);
        if(m&&map){try{map.removeLayer(m);}catch(e){}}
        window.busMarkersMap.delete(busId);
        openPopupBusId=null;
      }
      // VŽDY po úspěšné akci vyčisti adminInputCache pro tento vůz, aby nezůstávaly viset staré/smazané hodnoty
      Object.keys(adminInputCache).forEach(k=>{if(k.endsWith('_'+busId))delete adminInputCache[k];});
      setTimeout(()=>{
        fetchBuses();
      }, 300);
    }
    else showAdminToast('Chyba: '+(data.message||'neznámá'),false);
  }catch(e){showAdminToast('Chyba spojení: '+e.message,false);}
}
window.adminDelete=(id)=>{if(confirm('Smazat tečku vozu #'+id+'? Vrátí se až při novém spoji.')){adminAction('delete',id);openPopupBusId=null;}};
window.adminHardRefresh=(id)=>{if(confirm('Provést HARD REFRESH vozu #'+id+'?\\n\\nTato akce kompletně smaže SPZ, řidiče, poznámku i status vozu, vymaže cache a ihned vytvoří zbrusu nový čistý záznam z živých dat.')){adminAction('hard_refresh',id);}};
window.adminStatusRefresh=(id)=>adminAction('status_refresh',id);
window.adminActiveSearchSpz=(id)=>adminAction('active_search_spz',id);
window.adminRecheck=(id)=>adminAction('active_search_spz',id);
window.adminSetSPZ=(id)=>{
  let spz=document.getElementById('adm_spz_'+id)?.value?.trim();
  if(spz){
    adminAction('edit_spz',id,{spz});
  } else {
    window.adminClearSPZ(id);
  }
};
const KNOWN_VEHICLE_TYPES=['Bus Design Sprinter 316 CDI','Dekstra LE 37','Iveco Crossway LE LINE 10.8M','MAN EL 293 Lion´s City LE Ü','NÁHRADNÍ VOZIDLO Irisbus Crossway LE 12M','NÁHRADNÍ VOZIDLO SOR CN 10.5','NÁHRADNÍ VOZIDLO SOR CN 12','ROŠERO - P First FCLLI','Setra S 416 LE business','Setra S 418 LE business','Setra S 518 LE'];
function knownVehicleTypes(){
  let live=(lastArr||[]).map(b=>b.vehicle_type).filter(t=>t&&!t.endsWith(' *')&&!/["<>]/.test(t));
  return [...new Set([...KNOWN_VEHICLE_TYPES,...live])].sort();
}
window.adminSetType=(id)=>{
  let el=document.getElementById('adm_type_'+id),t=el.value.trim();
  el.setAttribute('data-orig',el.value);
  adminAction('set_type',id,{vehicle_type:t});
};
window.adminClearSPZ=(id)=>{
  if(confirm('Opravdu vymazat SPZ u vozu #'+id+'?\\n\\nZámek bude odstraněn a systém sám automaticky vyhledá správnou SPZ.')){
    let el=document.getElementById('adm_spz_'+id);if(el)el.value='';
    adminAction('clear_spz',id);
  }
};
window.adminClearNote=(id)=>{
  let el=document.getElementById('adm_note_'+id);if(el)el.value='';
  adminAction('clear_note',id);
};
window.adminClearDriver=(id)=>{
  let el=document.getElementById('adm_driver_'+id);if(el)el.value='';
  adminAction('clear_driver',id);
};
window.adminSaveAll=(id,permanent)=>{
  let spz=document.getElementById('adm_spz_'+id)?.value?.trim()||'';
  let st=document.getElementById('adm_st_'+id)?.value?.trim()||'',col=document.getElementById('adm_col_'+id)?.value?.trim()||'',note=document.getElementById('adm_note_'+id)?.value?.trim()||'',driver=document.getElementById('adm_driver_'+id)?.value?.trim()||'';
  adminAction('edit_all',id,{spz,status:st,color_class:col,note,driver,permanent});
};

window.openSeznamAutobusu = function(rawSpz) {
    let s = rawSpz.replace(/[^a-zA-Z0-9]/g, '');
    let formattedSpz = rawSpz;
    if (s.length > 4) {
        formattedSpz = s.substring(0, s.length - 4) + ' ' + s.substring(s.length - 4);
    }
    
    // Synchronously open a new tab to avoid popup blockers
    let newTab = window.open('about:blank', '_blank');
    
    // Inject a nice loading screen into the new tab
    newTab.document.write(`
        <!DOCTYPE html>
        <html>
        <head>
            <title>Načítám seznam autobusů...</title>
            <meta charset="utf-8">
            <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0-beta3/css/all.min.css">
        </head>
        <body style="background:#0f172a; color:white; font-family:sans-serif; display:flex; flex-direction:column; justify-content:center; align-items:center; height:100vh; margin:0;">
            <i class="fas fa-circle-notch fa-spin" style="font-size:3rem; color:#38bdf8; margin-bottom:20px;"></i>
            <h2 style="margin:0;">Otevírám databázi vozidel...</h2>
            <p style="color:#94a3b8; margin-top:15px; text-align:center; max-width: 400px; line-height:1.5;">
                Vyhledávám vůz <b>${formattedSpz}</b> na stránce https://seznam-autobusu.cz/<br>
                Prosím o strpení, navazuji spojení s cílovým serverem (cca 5 sekund)...
            </p>
        </body>
        </html>
    `);
    newTab.document.close();
    
    // Redirect the new tab to the target URL
    newTab.location.href = 'https://seznam-autobusu.cz/seznam?evcspz=' + encodeURIComponent(formattedSpz);
};

// === NAV ===
const nav=document.getElementById('top-nav');
let hideT=null;
let handle=document.getElementById('nav-handle');
function showNav(dur){clearTimeout(hideT);nav.classList.add('vis');if(handle)handle.classList.add('hid');if(dur)hideT=setTimeout(hideNav,dur);}
function hideNav(){nav.classList.remove('vis');if(handle)handle.classList.remove('hid');}
if(handle)handle.addEventListener('click',()=>showNav(5000));
let navPinned=false;
function toggleNavPin(){
  navPinned=!navPinned;
  let btn=document.getElementById('nav-pin-btn');
  if(navPinned){btn.classList.add('pinned');showNav(0);}
  else{btn.classList.remove('pinned');hideT=setTimeout(hideNav,1500);}
}
document.addEventListener('mousemove',e=>{if(e.clientY<6)showNav();},{passive:true});
nav.addEventListener('mouseenter',()=>clearTimeout(hideT));
nav.addEventListener('mouseleave',()=>{if(!navPinned)hideT=setTimeout(hideNav,600);});
document.addEventListener('touchstart',e=>{if(e.touches[0].clientY<35){showNav(4500);}else if(!nav.contains(e.target)&&!navPinned){clearTimeout(hideT);hideT=setTimeout(hideNav,400);}},{passive:true});
showNav(4000);
// Smart pan handlers registered after map init below
if(IS_ADMIN){let ab=document.getElementById('admin-mode-badge');if(ab)ab.style.display='block';let dsb=document.getElementById('dash-spz-btn');if(dsb)dsb.style.display='inline-flex';let ntb=document.getElementById('nt-toggle-btn');if(ntb)ntb.style.display='inline-block';let nab=document.getElementById('nt-add-btn');if(nab)nab.style.display='inline-block';let leb=document.getElementById('le-toggle-btn');if(leb)leb.style.display='inline-block';let dtb=document.getElementById('depot-toggle-btn');if(dtb)dtb.style.display='inline-block';let lgb=document.getElementById('log-toggle-btn');if(lgb)lgb.style.display='inline-block';let anob=document.getElementById('notif-admin-btn');if(anob)anob.style.display='inline-block';}

// === MAP ===
var dLat=49.7384,dLng=13.3736,dZoom=12;
var _uParams = new URLSearchParams(window.location.search);
var qLat = _uParams.get('lat'), qLng = _uParams.get('lng'), qZoom = _uParams.get('zoom');
var qLabel = _uParams.get('label') || _uParams.get('stop') || _uParams.get('name') || '';
var qLine = _uParams.get('line') || '';
var qSpz = _uParams.get('spz') || _uParams.get('bus') || '';
var hp=window.location.hash.replace('#','').split(',');

if(qLat && qLng && !isNaN(parseFloat(qLat)) && !isNaN(parseFloat(qLng))){
  dLat = parseFloat(qLat);
  dLng = parseFloat(qLng);
  dZoom = (qZoom && !isNaN(parseInt(qZoom, 10))) ? parseInt(qZoom, 10) : 16;
} else if(hp.length===2&&!isNaN(hp[0])&&!isNaN(hp[1])&&hp[0]!==""){
  dLat=parseFloat(hp[0]);dLng=parseFloat(hp[1]);dZoom=17;
}

var map=L.map('map',{zoomControl:false}).setView([dLat,dLng],dZoom);
L.control.zoom({position:'bottomleft'}).addTo(map);

// Pokud byly v URL předány souřadnice ukončení trasy, vykreslit výrazný koncový pin s popupem
if((qLat && qLng && !isNaN(parseFloat(qLat)) && !isNaN(parseFloat(qLng))) || (hp.length===2 && !isNaN(hp[0]) && !isNaN(hp[1]) && hp[0]!=="")){
  setTimeout(function(){
    try {
      var pinLat = (qLat && qLng) ? parseFloat(qLat) : parseFloat(hp[0]);
      var pinLng = (qLat && qLng) ? parseFloat(qLng) : parseFloat(hp[1]);
      var endIcon = L.divIcon({
        className: 'end-location-pin',
        html: '<div style="display:flex;align-items:center;justify-content:center;width:42px;height:42px;background:rgba(239,68,68,0.92);border:3px solid #ffffff;border-radius:50%;box-shadow:0 0 25px rgba(239,68,68,0.85),0 4px 12px rgba(0,0,0,0.6);color:#ffffff;font-size:20px;cursor:pointer;">\\ud83c\\udfc1</div>',
        iconSize: [42, 42],
        iconAnchor: [21, 21],
        popupAnchor: [0, -24]
      });
      var endMarker = L.marker([pinLat, pinLng], { icon: endIcon, zIndexOffset: 2000 }).addTo(map);
      var pHtml = '<div style="font-family:Inter,system-ui,sans-serif;padding:8px;min-width:220px;color:#0f172a;">' +
        '<div style="font-size:11px;font-weight:800;color:#ef4444;text-transform:uppercase;letter-spacing:0.6px;margin-bottom:4px;">\\ud83c\\udfc1 Konec trasy / Zaznamenan\\u00e1 poloha</div>' +
        (qLine ? '<div style="font-size:15px;font-weight:800;color:#0f172a;margin-bottom:2px;">Linka ' + String(qLine).replace(/[<>&]/g,'') + '</div>' : '') +
        (qSpz ? '<div style="font-size:12px;font-weight:700;color:#475569;margin-bottom:4px;">V\\u016fz: ' + String(qSpz).replace(/[<>&]/g,'') + '</div>' : '') +
        (qLabel ? '<div style="font-size:13px;font-weight:600;color:#1e293b;margin-bottom:4px;">' + String(qLabel).replace(/[<>&]/g,'') + '</div>' : '') +
        '<div style="font-size:11px;color:#64748b;font-family:monospace;">GPS: ' + pinLat.toFixed(5) + ', ' + pinLng.toFixed(5) + '</div>' +
        '</div>';
      endMarker.bindPopup(pHtml).openPopup();
      map.setView([pinLat, pinLng], dZoom);
    } catch(err) { console.error('End pin error:', err); }
  }, 400);
}
window.mapLayers = {
  osm: L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap'}),
  dark: L.tileLayer('https://tiles.stadiamaps.com/tiles/alidade_smooth_dark/{z}/{x}/{y}{r}.png?api_key=68be98ba-5497-41e4-b14e-0aaa9649aafd',{maxZoom:20,attribution:'&copy; Stadia Maps'}),
  bw: L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap', className: 'map-bw-filter'}),
  satellite: L.tileLayer('https://mt1.google.com/vt/lyrs=s&x={x}&y={y}&z={z}',{maxZoom:21,attribution:'&copy; Google Maps'}),
  transport_dark: L.tileLayer('https://{s}.tile.thunderforest.com/transport-dark/{z}/{x}/{y}.png?apikey=086ca59fb24640be82e5259e96c7a0cb',{maxZoom:22,attribution:'&copy; Thunderforest'}),
  transport: L.tileLayer('https://{s}.tile.thunderforest.com/transport/{z}/{x}/{y}.png?apikey=086ca59fb24640be82e5259e96c7a0cb',{maxZoom:22,attribution:'&copy; Thunderforest'})
};
window.currentBaseMap = localStorage.getItem('ois_basemap') || 'osm';
if (!window.mapLayers[window.currentBaseMap]) window.currentBaseMap = 'osm';
window.mapLayers[window.currentBaseMap].addTo(map);

window.setBaseMap = function(type) {
  Object.values(window.mapLayers).forEach(layer => map.removeLayer(layer));
  window.mapLayers[type].addTo(map);
  window.currentBaseMap = type;
  localStorage.setItem('ois_basemap', type);
  document.querySelectorAll('.bm-btn').forEach(b => {
    b.style.borderColor = '#334155';
    b.style.color = '#cbd5e1';
  });
  let activeBtn = document.getElementById('bm-btn-' + type);
  if(activeBtn) {
    activeBtn.style.borderColor = '#38bdf8';
    activeBtn.style.color = '#38bdf8';
  }
  document.body.classList.remove('dark-map', 'bw-dark-map', 'traffic-dark-map');
  if (type === 'dark') {
    document.body.classList.add('dark-map');
  } else if (type === 'bw') {
    document.body.classList.add('bw-dark-map');
  } else if (type === 'transport_dark') {
    document.body.classList.add('traffic-dark-map');
  }
};

// Inicializace aktivního tlačítka při načtení
setTimeout(() => setBaseMap(window.currentBaseMap), 100);

window.setNavDesign = function(type) {
  document.body.classList.remove('nav-static', 'nav-glass', 'nav-glass-hide');
  if(type === 'static') document.body.classList.add('nav-static');
  if(type === 'glass') document.body.classList.add('nav-glass');
  if(type === 'glass-hide') document.body.classList.add('nav-glass', 'nav-glass-hide');
  localStorage.setItem('ois_nav_design', type);
};
setTimeout(() => {
  let savedNav = localStorage.getItem('ois_nav_design') || 'glass';
  let el = document.getElementById('settings-nav-design');
  if(el) el.value = savedNav;
  window.setNavDesign(savedNav);
}, 100);
setTimeout(()=>map.invalidateSize(),300);
var ml;
var routeLayer=L.layerGroup().addTo(map);
var ntLayer=L.layerGroup().addTo(map);
var pubStopsLayer=L.layerGroup().addTo(map);

// Inicializace grafiky a průvodce
let setupWizardDone = localStorage.getItem('setup_wizard_done');
let savedGfx = localStorage.getItem('graphics_level');

if (setupWizardDone !== 'true') {
  let sw = document.getElementById('setup-wizard-modal');
  if(sw) sw.style.display = 'flex';
  savedGfx = (window.innerWidth < 768 || /Mobi|Android/i.test(navigator.userAgent)) ? "1" : "3";
} else if (!savedGfx) {
  savedGfx = "3";
}

setGraphicsLevel(savedGfx, true);

// Smart pan during tracking: allow user to pan, return to bus 1.5s after release
let _panReturnTimer=null;
map.on('mousedown touchstart',()=>{if(followId&&pinMode)clearTimeout(_panReturnTimer);});
map.on('mouseup touchend',()=>{
  if(followId&&pinMode){
    clearTimeout(_panReturnTimer);
    _panReturnTimer=setTimeout(()=>{
      let b=lastArr.find(x=>x.id===followId);
      if(b&&b.lat&&pinMode)map.panTo([b.lat,b.lng],{animate:true,duration:0.6});
    },1500);
  }
});
if(hp.length===2&&!isNaN(hp[0])&&hp[0]!=="")L.circleMarker([dLat,dLng],{radius:28,color:'#ef4444',weight:2,opacity:.8,fillOpacity:.12}).addTo(map);

// === STATE (MODULE LEVEL) ===
let lastArr=[],followId=null,hudMin=false,followInflowId=null;
let openPopupBusId=null;
let activeRouteId=null;
// KLICOVA OPRAVA: isRefreshing MUSI byt MODULE-LEVEL, ne uvnitr fetchBuses()!
// Pokud by byla lokalni, kazdy 10s refresh by vytvoril novou promennou s
// hodnotou false a closure v popupclose by vzdy videla false -> mazala trasu.
let isRefreshing=false;

// === LOG ===
let logEntries=[],logErrEntries=[],logSpzEntries=[],logMissingStops={};
let logCurrentTab='all';
function _isRealSpz(s){return !!(s&&!['Neznama','Neznámá','Aktivní hledání','Aktivni hledani','?','None',''].includes(String(s).trim()));}
function renderConflictLog(){
  let body=document.getElementById('log-conflict-body');
  if(!body)return;
  body.innerHTML='';
  let conflicts=(lastArr||[]).filter(b=>b&&(b.spz_conflict_warn||b.admin_spz_conflict));
  if(!conflicts.length){body.innerHTML='<div style="color:#64748b;padding:8px;">Žádné aktivní konflikty SPZ</div>';return;}
  conflicts.forEach(b=>{
    let div=document.createElement('div');
    div.style.cssText='padding:6px 0;border-bottom:1px solid #1e293b;display:flex;align-items:center;justify-content:space-between;gap:6px;';
    let spzTxt=_isRealSpz(b.spz)?b.spz:'Bez SPZ';
    div.innerHTML=`<div><b style="color:#f87171;">⚔️ ${spzTxt}</b> <span style="color:#94a3b8;">#${b.id} · L${b.line||'?'}</span><br><span style="color:#64748b;font-size:10px;">${b.destination||''}</span></div>`;
    let btn=document.createElement('button');
    btn.style.cssText='background:#334155;color:#38bdf8;border:none;border-radius:4px;padding:4px 8px;font-size:10px;cursor:pointer;';
    btn.textContent='Najít';
    btn.onclick=()=>{if(b.lat&&b.lng)zoomToSpz(b.lat,b.lng,String(b.id));};
    div.appendChild(btn);
    body.appendChild(div);
  });
}
function appLog(msg,level){
  level=level||'info';
  let t=new Date().toLocaleTimeString('cs-CZ');
  let entry={t,msg,level};
  logEntries.push(entry);if(logEntries.length>500)logEntries.shift();
  if(level==='error'||level==='warn'){
    logErrEntries.push(entry);if(logErrEntries.length>200)logErrEntries.shift();
    let btn=document.getElementById('log-tab-report');
    if(btn&&logCurrentTab!=='report')btn.style.color='#f87171';
  }
  if(logCurrentTab==='all'){
    let body=document.getElementById('log-body');
    if(body){let cls=level==='error'?'lg-err':level==='warn'?'lg-warn':level==='ok'?'lg-ok':'';let line=document.createElement('div');line.className=cls;line.textContent=`[${t}] ${msg}`;body.appendChild(line);body.scrollTop=body.scrollHeight;}
  }
}
function appLogSpz(busId,spz,status,detail){
  let t=new Date().toLocaleTimeString('cs-CZ');
  let entry={t,busId,spz,status,detail};
  logSpzEntries.push(entry);if(logSpzEntries.length>200)logSpzEntries.shift();
  if(logCurrentTab==='spz')renderSpzLog();
}
function logMissingStop(name){
  if(!logMissingStops[name])logMissingStops[name]={count:0,last:''};
  logMissingStops[name].count++;
  logMissingStops[name].last=new Date().toLocaleTimeString('cs-CZ');
  let btn=document.getElementById('log-tab-missing');
  if(btn&&logCurrentTab!=='missing')btn.style.color='#fbbf24';
  if(logCurrentTab==='missing')renderMissingLog();
}
function renderSpzLog(){
  let body=document.getElementById('log-spz-body');
  if(!body)return;
  body.innerHTML='';
  [...logSpzEntries].reverse().forEach(e=>{
    let line=document.createElement('div');
    let cls=e.status==='ok'?'lg-ok':e.status==='err'?'lg-err':'';
    line.className=cls;
    line.textContent=`[${e.t}] Bus ${e.busId}: ${e.spz} — ${e.detail}`;
    body.appendChild(line);
  });
}
function renderMissingLog(){
  let body=document.getElementById('log-missing-body');
  if(!body)return;
  body.innerHTML='';
  let sorted=Object.entries(logMissingStops).sort((a,b)=>b[1].count-a[1].count);
  if(!sorted.length){body.innerHTML='<div style="color:#64748b;padding:8px;">Žádné chybějící zastávky</div>';return;}
  sorted.forEach(([name,info])=>{
    let div=document.createElement('div');
    div.style.cssText='padding:6px 0;border-bottom:1px solid #1e293b;';
    div.innerHTML=`
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:4px;">
        <span style="color:#f59e0b;font-size:12px;">📍 ${name}</span>
        <span style="color:#64748b;font-size:10px;">${info.count}× posl. ${info.last}</span>
      </div>
      <div style="display:flex;gap:4px;">
        <button style="flex:1;background:#10b981;color:white;border:none;border-radius:4px;padding:3px 6px;font-size:10px;cursor:pointer;">🆕 Vytvořit novou</button>
        <button style="flex:1;background:#334155;color:#94a3b8;border:none;border-radius:4px;padding:3px 6px;font-size:10px;cursor:pointer;">🔗 Použít existující</button>
      </div>`;
    let [createBtn,useBtn]=div.querySelectorAll('button');
    createBtn.onclick=()=>{
      // Vytvořit novou: přijmi název z JŘ přímo (bez promptu), jen klikni kde to leží
      document.getElementById('log-panel').style.display='none';
      _startMissingFix(name,'new');
    };
    useBtn.onclick=()=>{
      document.getElementById('log-panel').style.display='none';
      _startMissingFix(name,'existing');
    };
    body.appendChild(div);
  });
}

// Vizuální režim opravy chybějící zastávky - žádné prompty, vše klikáním
let _missingFixName='', _missingFixMode='', _missingPickLayer=null;
function _startMissingFix(name, mode){
  _missingFixName=name; _missingFixMode=mode;
  if(_missingPickLayer){_missingPickLayer.clearLayers();}
  _missingPickLayer=_missingPickLayer||L.layerGroup().addTo(map);
  if(mode==='existing'){
    // Zobraz GTFS zastávky v okolí jako žluté kroužky pro výběr
    let b=map.getBounds();
    let pad=0.25;
    fetch(`/api/stops_near?lat=${b.getCenter().lat}&lng=${b.getCenter().lng}&radius_m=5000`)
      .then(r=>r.json()).then(data=>{
        if(data.status!=='success'){showAdminToast(data.message||'Přibliž mapu k oblasti linky',false);return;}
        _missingPickLayer.clearLayers();
        data.stops.forEach(s=>{
          let m=L.circleMarker([s.lat,s.lng],{radius:9,color:'#f59e0b',fillColor:'#fbbf24',fillOpacity:0.7,weight:2});
          m.bindTooltip(`<b>${s.name}</b><br><span style="color:#38bdf8;font-size:10px;">Klikni pro napojení</span>`,{direction:'top',className:'dark-popup'});
          m.on('click',async()=>{
            _missingPickLayer.clearLayers();
            await _saveMissingFix(_missingFixName, s.lat, s.lng, s.name);
          });
          _missingPickLayer.addLayer(m);
        });
        showAdminToast(`🟡 Klikni na správnou zastávku pro "${name}"`,true);
      }).catch(()=>showAdminToast('Chyba načítání zastávek',false));
  } else {
    // Nová zastávka: kříž kurzor, klikni kam patří
    ntAddMode=true; ntPendingPrefill=name;
    document.body.classList.add('nt-add-active');
    showAdminToast(`🚏 Klikni kam patří "${name}"`,true);
  }
}
async function _saveMissingFix(missingName, lat, lng, sourceName){
  try{
    let res=await fetch('/api/admin/save_stop_override',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({name:missingName, lat, lng, approx:false, mode:'mixed'})});
    let rd=await res.json();
    if(rd.status==='success'){
      showAdminToast(`✅ "${missingName}" -> "${sourceName||'nová poloha'}"`,true);
      appLog(`Opravena zastávka: "${missingName}" @ ${lat.toFixed(5)},${lng.toFixed(5)} (${sourceName||'nový bod'})`,'ok');
      delete logMissingStops[missingName];
      delete logApproxStops[missingName];
      if(logCurrentTab==='missing')renderMissingLog();
      if(logCurrentTab==='approx')renderApproxLog();
      if(_missingPickLayer){_missingPickLayer.clearLayers();}
      // Obnov trasu - tohle je klíčové!
      setTimeout(refreshActiveRoute, 300);
    }else showAdminToast('Chyba: '+(rd.message||'?'),false);
  }catch(e){showAdminToast('Chyba spojení',false);}
}

function setLogTab(tab){
  logCurrentTab=tab;
  let tabIds=['all','err','spz','missing','conflict','report','approx','system'];
  const tabBodyMap={'all':'log-body','err':'log-errors-body','spz':'log-spz-body','missing':'log-missing-body','conflict':'log-conflict-body','report':'log-report-body','approx':'log-approx-body','system':'log-system-body'};
  tabIds.forEach(id=>{
    let body=document.getElementById(tabBodyMap[id]);
    if(body)body.style.display=(tab===id?'':'none');
    let btn=document.getElementById(`log-tab-${id}`);
    if(btn){btn.style.background=(tab===id?'#334155':'transparent');btn.style.color='';}
  });
  if(tab==='err'){let b=document.getElementById('log-errors-body');b.innerHTML='';logErrEntries.forEach(e=>{let l=document.createElement('div');l.className='lg-err';l.textContent=`[${e.t}] ${e.msg}`;b.appendChild(l);});b.scrollTop=b.scrollHeight;}
  if(tab==='spz')renderSpzLog();
  if(tab==='missing')renderMissingLog();
  if(tab==='conflict')renderConflictLog();
  if(tab==='report')loadReportSituace();
  if(tab==='approx')renderApproxLog();
  if(tab==='system')loadSystemLogs();
}
async function loadSystemLogs(){
  let b=document.getElementById('log-system-body');if(!b)return;
  b.innerHTML='<div style="text-align:center;padding:10px;"><i class="fas fa-spinner fa-spin"></i> Načítám...</div>';
  try{
    let r=await fetch('/api/admin/system_logs');let d=await r.json();
    if(d.logs&&d.logs.length>0){
      b.innerHTML=d.logs.map(l=>`<div style="margin-bottom:4px;padding-bottom:4px;border-bottom:1px solid #1e293b;">${l}</div>`).join('');
    }else{b.innerHTML='<div style="text-align:center;padding:10px;">Zatím žádné systémové chyby.</div>';}
    b.scrollTop=b.scrollHeight;
  }catch(e){b.innerHTML='Chyba načítání systémových logů.';}
}
function toggleLogPanel(){let p=document.getElementById('log-panel');if(p)p.style.display=p.style.display==='block'?'none':'block';}
function copyLog(){
  let txt=logEntries.map(e=>`[${e.t}][${e.level}] ${e.msg}`).join('\\n');
  navigator.clipboard.writeText(txt).then(()=>showAdminToast('📋 Zkopírováno',true)).catch(()=>showAdminToast('Chyba kopírování',false));
}
// === Přibližné polohy log ===
let logApproxStops = {};  // name -> {confidence, lat, lng}
function logApproxStop(name, lat, lng, confidence, mode){
  logApproxStops[name] = {name, lat, lng, confidence, mode, ts: new Date().toLocaleTimeString('cs-CZ')};
  let btn = document.getElementById('log-tab-approx');
  if(btn && logCurrentTab !== 'approx') btn.style.color = '#f59e0b';
  if(logCurrentTab === 'approx') renderApproxLog();
}
function renderApproxLog(){
  let body = document.getElementById('log-approx-body');
  if(!body) return;
  body.innerHTML = '';
  let entries = Object.values(logApproxStops).sort((a,b) => a.name.localeCompare(b.name));
  if(!entries.length){body.innerHTML='<div style="color:#64748b;padding:8px;">Žádné přibližné polohy</div>';return;}
  entries.forEach(s=>{
    let div = document.createElement('div');
    div.style.cssText = 'padding:5px 0;border-bottom:1px solid #1e293b;';
    let confLabel = s.confidence==='geocoded'?'Nominatim':'Fuzzy GTFS';
    div.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:4px;">
        <span style="color:#f59e0b;font-size:12px;">⚠️ ${s.name}</span>
        <span style="color:#64748b;font-size:10px;">${confLabel} · ${s.ts}</span>
      </div>
      <div style="display:flex;gap:4px;">
        <button style="flex:1;background:#10b981;color:white;border:none;border-radius:4px;padding:3px 6px;font-size:10px;cursor:pointer;">✅ Poloha sedí</button>
        <button style="flex:1;background:#334155;color:#94a3b8;border:none;border-radius:4px;padding:3px 6px;font-size:10px;cursor:pointer;">📍 Přesunout</button>
      </div>`;
    let [okBtn, moveBtn] = div.querySelectorAll('button');
    okBtn.onclick = async () => {
      // Oznac jako overeno - ulozi approx=false a se spravnym mode
      let res = await fetch('/api/admin/save_stop_override', {method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({name: s.name, lat: s.lat, lng: s.lng, approx: false, mode: s.mode || 'bus'})});
      let rd = await res.json();
      if(rd.status==='success'){
        delete logApproxStops[s.name];
        showAdminToast(`✅ Poloha potvrzena: ${s.name}`, true);
        renderApproxLog();
        setTimeout(refreshActiveRoute, 300);
      }
    };
    moveBtn.onclick = () => {
      document.getElementById('log-panel').style.display = 'none';
      _startMissingFix(s.name, 'new');  // reuse the NT add flow
    };
    body.appendChild(div);
  });
}

async function loadReportSituace(){
  let body=document.getElementById('log-report-body');
  if(!body)return;
  body.innerHTML='<div style="color:#64748b;padding:6px;">Načítám...</div>';
  try{
    let r=await fetch('/api/admin/report_situace?limit=100');
    let data=await r.json();
    body.innerHTML='';
    if(!data.entries||!data.entries.length){body.innerHTML='<div style="color:#64748b;padding:6px;">Žádné záznamy ze serveru</div>';}
    
    // Přidání klientských chyb (logErrEntries) do záložky REPORT, jak uživatel požadoval
    if(logErrEntries.length > 0){
      let head=document.createElement('div');
      head.style.cssText='padding:5px 0;border-bottom:1px solid #1e293b;font-weight:bold;color:#f87171;';
      head.textContent='=== KLIENTSKÉ CHYBY ===';
      body.insertBefore(head, body.firstChild);
      
      logErrEntries.slice().reverse().forEach(e=>{
        let div=document.createElement('div');
        div.style.cssText='padding:3px 0;font-family:monospace;font-size:10px;color:#f87171;';
        div.textContent=`[${e.t}] ${e.msg}`;
        body.insertBefore(div, head.nextSibling);
      });
      
      let sep=document.createElement('div');
      sep.style.cssText='padding:5px 0;border-bottom:1px solid #1e293b;font-weight:bold;color:#60a5fa;margin-top:10px;';
      sep.textContent='=== HLÁŠENÍ SERVERU ===';
      body.appendChild(sep);
    }
    if(data.entries && data.entries.length){
      data.entries.forEach(e=>{
        let div=document.createElement('div');
        div.style.cssText='padding:5px 0;border-bottom:1px solid #1e293b;font-family:monospace;font-size:10px;';
        let clr=e.typ==='DUP_SPZ'?'#f87171':e.typ==='SPZ_RESET'?'#fbbf24':'#94a3b8';
        div.innerHTML=`<span style="color:${clr};font-weight:bold;">[${e.ts}] ${e.typ}</span><br><span style="color:#cbd5e1;">${e.zprava}</span>`;
        body.appendChild(div);
      });
    }
  }catch(err){body.innerHTML='<div style="color:#f87171;padding:6px;">Chyba načítání: '+err+'</div>';}
}
function clearLog(){
  logEntries=[];logErrEntries=[];logSpzEntries=[];logMissingStops={};
  ['log-body','log-errors-body','log-spz-body','log-missing-body','log-conflict-body','log-report-body','log-approx-body'].forEach(id=>{let el=document.getElementById(id);if(el)el.innerHTML='';});
}
window.addEventListener('error',e=>{appLog('JS chyba: '+(e.message||e)+(e.filename?` (${e.filename}:${e.lineno})`:''),'error');});
window.addEventListener('unhandledrejection',e=>{appLog('Promise chyba: '+(e.reason&&(e.reason.message||e.reason)),'error');});

// === HUD + KAMERA + ŠPENDLÍK ===
let pinMode=false;
function _hudShowRoute(){ if(followId) toggleRoute(followId); }
function stopFollow(){
  followId=null;followInflowId=null;hudMin=false;pinMode=false;
  document.getElementById('hud').style.display='none';
  document.getElementById('hf').style.display='block';
  document.getElementById('hm').style.display='none';
  let pb=document.getElementById('h-pin');if(pb){pb.style.background='#334155';pb.style.color='#94a3b8';}
}
function togglePin(){
  pinMode=!pinMode;
  let btn=document.getElementById('h-pin');
  if(btn){btn.style.background=pinMode?'#f59e0b':'#334155';btn.style.color=pinMode?'#0f172a':'#94a3b8';}
  if(pinMode&&followId){let b=lastArr.find(x=>x.id===followId);if(b&&b.lat)map.setView([b.lat,b.lng]);}
}
function minHud(){hudMin=true;document.getElementById('hf').style.display='none';document.getElementById('hm').style.display='flex';document.getElementById('hud').style.transform='none';}
function maxHud(){hudMin=false;document.getElementById('hf').style.display='block';document.getElementById('hm').style.display='none';document.getElementById('hud').style.transform='translate3d(' + hudX + 'px, ' + hudY + 'px, 0)';}

let hudX=0, hudY=0, isHudDragging=false, hudStartX, hudStartY;
document.addEventListener('DOMContentLoaded', () => {
    let hudHandle = document.getElementById('hud-drag-handle');
    let hudEl = document.getElementById('hud');
    if (hudEl) {
        hudEl.addEventListener('mousedown', hudDragStart);
        hudEl.addEventListener('touchstart', hudDragStart, {passive: false});
        document.addEventListener('mousemove', hudDragMove);
        document.addEventListener('touchmove', hudDragMove, {passive: false});
        document.addEventListener('mouseup', hudDragEnd);
        document.addEventListener('touchend', hudDragEnd);
        
        // Also update the handle cursor to reflect it's the whole element
        hudEl.style.cursor = 'move';
        if (hudHandle) hudHandle.style.cursor = 'move';
    }
    function hudDragStart(e) {
        // Prevent drag when clicking interactive elements
        let tag = e.target.tagName;
        if (['BUTTON', 'A', 'INPUT', 'TEXTAREA', 'SELECT'].includes(tag) || e.target.closest('button, a, input, textarea, select')) return;
        if (hudMin) return;
        isHudDragging = true;
        let clientX = e.touches ? e.touches[0].clientX : e.clientX;
        let clientY = e.touches ? e.touches[0].clientY : e.clientY;
        hudStartX = clientX - hudX;
        hudStartY = clientY - hudY;
    }
    function hudDragMove(e) {
        if(!isHudDragging) return;
        if (e.cancelable) e.preventDefault();
        let clientX = e.touches ? e.touches[0].clientX : e.clientX;
        let clientY = e.touches ? e.touches[0].clientY : e.clientY;
        hudX = clientX - hudStartX;
        hudY = clientY - hudStartY;
        hudEl.style.transform = 'translate3d(' + hudX + 'px, ' + hudY + 'px, 0)';
    }
    function hudDragEnd(e) {
        isHudDragging = false;
    }
});

// === NOTIFIKACE JS ===
let _notifCurrentBusId = null, _notifCurrentSpz = null;

window.openNotifModal = function(busId) {
  let bus = (typeof lastArr !== 'undefined') ? lastArr.find(b => b.id === busId) : null;
  if (!bus) { showMapToast('Autobus nenalezen.'); return; }
  
  let spz = bus.spz;
  let line = bus.line;
  let destination = bus.destination;

  _notifCurrentBusId = busId;
  _notifCurrentSpz = (spz && spz !== 'Neznámá' && spz !== 'Neznama') ? spz : '';
  let info = document.getElementById('notif-bus-info');
  if(info) info.innerHTML = `<b>Linka ${line}</b> → ${destination}${_notifCurrentSpz ? ' &nbsp;|&nbsp; SPZ: <b>'+_notifCurrentSpz+'</b>' : ''} &nbsp;|&nbsp; ID: <code>${busId}</code>`;
  // Předvyplň identifikátor - nejspecifičtější a nejspolehlivější způsob je unikátní Bus ID, ale SPZ je zachována v popisku i datech
  let inp = document.getElementById('notif-identifier');
  if(inp) {
    inp.value = busId;
    let r = document.getElementById('notif-type-busid'); if(r) r.checked = true;
  }
  let lbl = document.getElementById('notif-label');
  if(lbl) {
    if (_notifCurrentSpz) {
      lbl.value = `SPZ: ${_notifCurrentSpz} (Linka ${line})`;
    } else {
      lbl.value = `Linka ${line} (Bus ${busId})`;
    }
  }
  document.getElementById('notif-modal').style.display = 'block';
  document.getElementById('notif-modal-msg').textContent = '';
  
  // Načti zastávky spoje
  fetch('/api/bus_route/' + busId).then(r=>r.json()).then(d=>{
    let sel = document.getElementById('nt-stop-route-select');
    if(sel && d.stops) {
      let opts = '<option value="">-- Vyber zastávku na trase --</option>';
      d.stops.filter(s => !s.passed).forEach(s => {
        opts += `<option value="${s.name}">${s.name}</option>`;
      });
      if (opts === '<option value="">-- Vyber zastávku na trase --</option>') {
         opts = '<option value="">Žádné budoucí zastávky (konečná?)</option>';
      }
      sel.innerHTML = opts;
    }
  }).catch(()=>{});
  
  // Zobraz zastávkové pole pokud zaškrtnuto
  let stopCb = document.getElementById('nt-stop-near');
  if(stopCb) stopCb.onchange = () => {
    let sn = document.getElementById('nt-stop-container');
    if(sn) sn.style.display = stopCb.checked ? 'block' : 'none';
  };
  
  // Autocomplete logika
  let stopInp = document.getElementById('nt-stop-name');
  let stopAc = document.getElementById('nt-stop-autocomplete');
  if (stopInp && stopAc) {
    let to = null;
    stopInp.oninput = () => {
      clearTimeout(to);
      let v = stopInp.value.trim();
      if (v.length < 2) { stopAc.style.display = 'none'; return; }
      to = setTimeout(async () => {
        try {
          let r = await fetch('/api/stops_search?q=' + encodeURIComponent(v));
          let d = await r.json();
          if (d.status === 'success' && d.results.length > 0) {
            stopAc.innerHTML = d.results.map(n => `<div style="padding:6px 10px;cursor:pointer;border-bottom:1px solid #334155;font-size:13px;color:#e2e8f0;" onmouseover="this.style.background='#334155'" onmouseout="this.style.background='transparent'" onmousedown="document.getElementById('nt-stop-name').value='${n.replace(/'/g, "\\'")}'; document.getElementById('nt-stop-autocomplete').style.display='none';">${n}</div>`).join('');
            stopAc.style.display = 'block';
          } else {
            stopAc.style.display = 'none';
          }
        } catch(e) {}
      }, 300);
    };
    stopInp.onblur = () => { setTimeout(() => { stopAc.style.display = 'none'; }, 200); };
  }
  // Načti info o doručení (discord/email) z API
  window.loadNotifDeliveryInfo = function(manual) {
    let btn = document.getElementById('nt-verify-account-btn');
    if (btn && manual) { btn.disabled = true; btn.textContent = '⏳ Ověřuji...'; }
    return fetch('/api/notifications/delivery_info', { credentials: 'include', cache: 'no-store' }).then(r=>{
      if(r.status===401){let w=document.getElementById('notif-login-btn-wrap');if(w)w.style.display='block';return null;}
      return r.json();
    }).then(d=>{
      if(!d) return;
      window._deliveryInfo = d;
      let dd = document.getElementById('notif-delivery-discord');
      let de = document.getElementById('notif-delivery-email');
      let dn = document.getElementById('notif-delivery-none');
      let addDc = document.getElementById('nt-add-discord');
      let addEm = document.getElementById('nt-add-email');
      let dLbl = document.getElementById('nt-deliv-discord-lbl');
      let eLbl = document.getElementById('nt-deliv-email-lbl');
      let cbDiscord = document.getElementById('nt-deliv-discord');
      let cbEmail = document.getElementById('nt-deliv-email');
      if(dd) {
        dd.style.display = d.has_discord ? 'flex' : 'none';
        if (dLbl) dLbl.textContent = d.discord_label ? ('DM: ' + d.discord_label) : 'přímá zpráva od bota';
        if (!d.has_discord && cbDiscord) cbDiscord.checked = false;
        else if (d.has_discord && cbDiscord && !cbEmail?.checked) cbDiscord.checked = true;
      }
      if(addDc) addDc.style.display = d.has_discord ? 'none' : 'inline-block';
      if(de) {
        de.style.display = d.has_email ? 'flex' : 'none';
        if (eLbl) eLbl.textContent = d.email_label ? d.email_label : 'notifikace do schránky';
        if (!d.has_email && cbEmail) cbEmail.checked = false;
        else if (d.has_email && cbEmail && !d.has_discord) cbEmail.checked = true;
      }
      if(addEm) addEm.style.display = d.has_email ? 'none' : 'inline-block';
      if(dn) dn.style.display = (!d.has_discord && !d.has_email) ? 'inline-block' : 'none';
      let adm = document.getElementById('notif-admin-target-container');
      if(adm) adm.style.display = d.is_admin ? 'block' : 'none';
      if(window.updateAdminTargetChannel) window.updateAdminTargetChannel();
    }).catch(()=>{}).finally(()=>{
      if (btn && manual) { btn.disabled = false; btn.textContent = '🔄 Ověřit účet'; }
    });
  };
  window.loadNotifDeliveryInfo(false);

  window.updateAdminTargetChannel = function() {
    let isOverride = !!document.getElementById('nt-admin-override')?.checked;
    let targetBox = document.getElementById('notif-admin-target-input-box');
    if (targetBox) targetBox.style.display = isOverride ? 'block' : 'none';

    let targetInput = document.getElementById('notif-admin-target');
    let targetVal = (targetInput?.value || '').trim();
    
    let dd = document.getElementById('notif-delivery-discord');
    let de = document.getElementById('notif-delivery-email');
    let dn = document.getElementById('notif-delivery-none');
    let autoInfo = document.getElementById('notif-admin-auto-channel-info');
    let cbDiscord = document.getElementById('nt-deliv-discord');
    let cbEmail = document.getElementById('nt-deliv-email');
    let dLbl = document.getElementById('nt-deliv-discord-lbl');
    let eLbl = document.getElementById('nt-deliv-email-lbl');

    if (isOverride) {
      if (dn) dn.style.display = 'none';

      let isDiscordId = /^\\d{15,22}$/.test(targetVal);
      let isEmail = targetVal.includes('@');

      if (isDiscordId) {
        if (dd) dd.style.display = 'flex';
        if (de) de.style.display = 'none';
        if (cbDiscord) cbDiscord.checked = true;
        if (cbEmail) cbEmail.checked = false;
        if (dLbl) dLbl.textContent = `zpráva přímo do DM uživatele (${targetVal})`;
        if (autoInfo) {
          autoInfo.style.display = 'block';
          autoInfo.style.background = 'rgba(88,101,242,0.15)';
          autoInfo.style.border = '1px solid rgba(88,101,242,0.4)';
          autoInfo.style.color = '#a5b4fc';
          autoInfo.innerHTML = `🤖 <b>Automaticky vybráno:</b> Discord DM pro ID <code>${targetVal}</code>`;
        }
      } else if (isEmail) {
        if (dd) dd.style.display = 'none';
        if (de) de.style.display = 'flex';
        if (cbDiscord) cbDiscord.checked = false;
        if (cbEmail) cbEmail.checked = true;
        if (eLbl) eLbl.textContent = `odeslání na e-mail (${targetVal})`;
        if (autoInfo) {
          autoInfo.style.display = 'block';
          autoInfo.style.background = 'rgba(234,179,8,0.15)';
          autoInfo.style.border = '1px solid rgba(234,179,8,0.4)';
          autoInfo.style.color = '#fde047';
          autoInfo.innerHTML = `📧 <b>Automaticky vybráno:</b> E-mail na <code>${targetVal}</code>`;
        }
      } else {
        if (dd) dd.style.display = 'flex';
        if (de) de.style.display = 'flex';
        if (dLbl) dLbl.textContent = 'zpráva od bota přímo do DM';
        if (eLbl) eLbl.textContent = 'odeslání na e-mail uživatele';
        if (autoInfo) {
          autoInfo.style.display = 'block';
          autoInfo.style.background = 'rgba(56,189,248,0.1)';
          autoInfo.style.border = '1px solid rgba(56,189,248,0.3)';
          autoInfo.style.color = '#38bdf8';
          autoInfo.innerHTML = `💡 Zadej Discord ID (číslo) nebo e-mail uživatele – kanál se spáruje sám.`;
        }
      }
    } else {
      if (targetInput) targetInput.value = '';
      if (autoInfo) autoInfo.style.display = 'none';
      if (dLbl) dLbl.textContent = 'zpráva od bota přímo do DM';
      if (eLbl) eLbl.textContent = 'odeslání na tvůj registrovaný e-mail';
      let d = window._deliveryInfo || {};
      if (dd) {
        dd.style.display = d.has_discord ? 'flex' : 'none';
        if (cbDiscord) cbDiscord.checked = !!d.has_discord;
      }
      if (de) {
        de.style.display = d.has_email ? 'flex' : 'none';
        if (cbEmail) cbEmail.checked = (!d.has_discord && !!d.has_email);
      }
      if (dn) dn.style.display = (!d.has_discord && !d.has_email) ? 'inline-block' : 'none';
    }
  };

  // Načti vozovny do selectboxů
  fetch('/api/depot_zones').then(r=>r.json()).then(d=>{
    if(d.zones) {
      let opts = '<option value="all">Jakákoliv vozovna</option>';
      d.zones.forEach(z => { opts += `<option value="${z.name}">${z.name}</option>`; });
      document.querySelectorAll('.depot-dynamic-select').forEach(el => el.innerHTML = opts);
    }
  }).catch(e=>{});

  // Načti existující pravidla
  loadNotifRules();
};



let _currentNotifIsOneTime = true;

window.switchNotifTab = function(tab) {
  let pCreate = document.getElementById('notif-pane-create');
  let pList = document.getElementById('notif-pane-list');
  let bCreate = document.getElementById('nt-tab-create');
  let bList = document.getElementById('nt-tab-list');
  if (tab === 'create') {
    if (pCreate) pCreate.style.display = 'block';
    if (pList) pList.style.display = 'none';
    if (bCreate) { bCreate.style.background = '#7c3aed'; bCreate.style.color = 'white'; }
    if (bList) { bList.style.background = 'transparent'; bList.style.color = '#94a3b8'; }
  } else {
    if (pCreate) pCreate.style.display = 'none';
    if (pList) pList.style.display = 'block';
    if (bList) { bList.style.background = '#7c3aed'; bList.style.color = 'white'; }
    if (bCreate) { bCreate.style.background = 'transparent'; bCreate.style.color = '#94a3b8'; }
    loadNotifRules();
    loadNotifHistory();
  }
};

window.selectNotifType = function(isOnce) {
  _currentNotifIsOneTime = isOnce;
  let bOnce = document.getElementById('nt-type-btn-once');
  let bRepeat = document.getElementById('nt-type-btn-repeat');
  let submitBtn = document.getElementById('nt-submit-btn');
  if (isOnce) {
    if (bOnce) { bOnce.style.background = 'rgba(124,58,237,0.2)'; bOnce.style.border = '2px solid #8b5cf6'; }
    if (bRepeat) { bRepeat.style.background = '#1e293b'; bRepeat.style.border = '1px solid #334155'; }
    if (submitBtn) { submitBtn.textContent = '💾 Uložit jednorázové upozornění'; submitBtn.style.background = '#7c3aed'; }
  } else {
    if (bRepeat) { bRepeat.style.background = 'rgba(2,132,199,0.2)'; bRepeat.style.border = '2px solid #0284c7'; }
    if (bOnce) { bOnce.style.background = '#1e293b'; bOnce.style.border = '1px solid #334155'; }
    if (submitBtn) { submitBtn.textContent = '🔁 Uložit trvalé pravidlo (opakovat)'; submitBtn.style.background = '#0284c7'; }
  }
};

window.submitNotifRule = function() {
  saveNotifRule(_currentNotifIsOneTime);
};

async function loadNotifHistory() {
  let histEl = document.getElementById('notif-history-list');
  if (!histEl) return;
  try {
    let r = await fetch('/api/notifications/history');
    let data = await r.json();
    if (!data.history || !data.history.length) {
      histEl.innerHTML = '<div style="color:#64748b;font-size:12px;text-align:center;padding:8px;">Zatím žádná proběhlá upozornění.</div>';
      return;
    }
    histEl.innerHTML = '';
    data.history.slice(0, 15).forEach(h => {
      let item = document.createElement('div');
      item.style.cssText = 'background:#0f172a;border:1px solid #334155;border-radius:6px;padding:6px 10px;font-size:11px;display:flex;justify-content:space-between;align-items:center;';
      item.innerHTML = `<div>
        <div style="color:#e2e8f0;font-weight:600;">${h.message || h.trigger}</div>
        <div style="color:#64748b;font-size:10px;">${h.fired_at || ''} &bull; Kanál: ${h.channel || 'DM'}</div>
      </div>
      <span style="background:rgba(16,185,129,0.15);color:#10b981;padding:2px 6px;border-radius:4px;font-size:10px;font-weight:bold;">Odesláno</span>`;
      histEl.appendChild(item);
    });
  } catch(e) {}
}


window.closeNotifModal = function() {
  document.getElementById('notif-modal').style.display = 'none';
};

async function loadNotifRules() {
  try {
    let r = await fetch('/api/notifications/list');
    let d = await r.json();
    let list = document.getElementById('notif-rules-list');
    if (!list) return;
    if (!d.rules || !d.rules.length) {
      list.innerHTML = '<div style="color:#64748b;font-size:12px;text-align:center;padding:10px;">Nemáte žádná aktivní pravidla.</div>';
      return;
    }
    list.innerHTML = '';
    d.rules.forEach(rule => {
      let row = document.createElement('div');
      row.style.cssText = 'background:#1e293b;border:1px solid #334155;border-radius:8px;padding:8px 12px;display:flex;justify-content:space-between;align-items:center;font-size:12px;margin-bottom:4px;';
      let fired = rule.fired_count || 0;
      let t_list = [];
      let t = rule.triggers || {};
      if(t.terminal) t_list.push("Konečná");
      if(t.new_line) t_list.push("Nová linka");
      if(t.depot_in) t_list.push("Do vozovny");
      if(t.depot_out) t_list.push("Z vozovny");
      if(t.started_moving) t_list.push("Rozjezd");
      if(t.stop_near) t_list.push("Zastávka");
      if(t.delay_threshold) t_list.push("Zpoždění > " + t.delay_threshold + " min");
      if(t.delay_change) t_list.push("Změna zpoždění");
      let t_str = t_list.join(", ") || "Událost";

      let typeBadge = rule.is_one_time 
        ? '<span style="background:rgba(124,58,237,0.25);color:#c4b5fd;border:1px solid #7c3aed;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:bold;">⚡ Jednorázové</span>'
        : '<span style="background:rgba(2,132,199,0.25);color:#38bdf8;border:1px solid #0284c7;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:bold;">🔁 Opakující se</span>';

      row.innerHTML = `<div style="display:flex;flex-direction:column;gap:3px;">
        <div style="display:flex;align-items:center;gap:6px;">
          <span style="color:#e2e8f0;font-weight:bold;">${rule.label || rule.identifier}</span>
          ${typeBadge}
        </div>
        <span style="color:#94a3b8;font-size:11px;">Akce: ${t_str} &bull; Odesláno: ${fired}x</span>
      </div>
      <button onclick="deleteNotifRule('${rule.id}')" style="background:rgba(239,68,68,0.2);color:#ef4444;border:1px solid #ef4444;border-radius:6px;padding:4px 8px;font-size:11px;cursor:pointer;" title="Smazat pravidlo">✕</button>`;
      list.appendChild(row);
    });
  } catch(e) {}
}

async function deleteNotifRule(ruleId) {
  try {
    let r = await fetch('/api/notifications/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({id: ruleId})});
    let d = await r.json();
    if(d.status==='success') loadNotifRules();
    else showNotifMsg('Chyba: ' + (d.message||'?'), false);
  } catch(e) { showNotifMsg('Chyba spojení', false); }
}

function showNotifMsg(msg, ok) {
  let el = document.getElementById('notif-modal-msg');
  if(!el) return;
  el.textContent = msg;
  el.style.color = ok ? '#10b981' : '#ef4444';
}

async function saveNotifRule(isOneTime = true) {
  let identifier = document.getElementById('notif-identifier').value.trim();
  let idType = document.querySelector('input[name="notif-id-type"]:checked')?.value || 'spz';
  let label = document.getElementById('notif-label').value.trim();
  let stopName = '';
  if (document.getElementById('nt-stop-near')?.checked) {
    let stopType = document.querySelector('input[name="nt_stop_type"]:checked')?.value;
    if (stopType === 'route') {
      stopName = document.getElementById('nt-stop-route-select')?.value.trim() || '';
    } else {
      stopName = document.getElementById('nt-stop-name')?.value.trim() || '';
    }
  }
  let triggers = {
    terminal: document.getElementById('nt-terminal')?.checked || false,
    new_line: document.getElementById('nt-new-line')?.checked || false,
    depot_in: document.getElementById('nt-depot-in')?.checked ? (document.getElementById('nt-depot-name-in')?.value || 'all') : false,
    depot_out: document.getElementById('nt-depot-out')?.checked ? (document.getElementById('nt-depot-name-out')?.value || 'all') : false,
    trip_change: document.getElementById('nt-trip-change')?.checked || false,
    started_moving: document.getElementById('nt-started-moving')?.checked || false,
    stop_near: stopName || '',
    delay_threshold: document.getElementById('nt-delay-thresh')?.checked ? parseInt(document.getElementById('nt-delay-val')?.value || '0') : false,
    delay_change: document.getElementById('nt-delay-change')?.checked || false,
  };
  let isOverride = !!document.getElementById('nt-admin-override')?.checked;
  let targetUser = isOverride && document.getElementById('notif-admin-target') ? document.getElementById('notif-admin-target').value.trim() : "";

  let deliveryChannels = [];
  if (document.getElementById('nt-deliv-discord')?.checked) deliveryChannels.push('discord');
  if (document.getElementById('nt-deliv-email')?.checked) deliveryChannels.push('email');
  
  if (targetUser) {
    if (/^\\d{15,22}$/.test(targetUser) && !deliveryChannels.includes('discord')) {
      deliveryChannels.push('discord');
    } else if (targetUser.includes('@') && !deliveryChannels.includes('email')) {
      deliveryChannels.push('email');
    }
    if (deliveryChannels.length === 0) {
      if (/^\\d+$/.test(targetUser)) deliveryChannels.push('discord');
      else if (targetUser.includes('@')) deliveryChannels.push('email');
    }
  }

  if(!identifier) { showNotifMsg('Zadej SPZ nebo Bus ID', false); return; }
  if(!Object.values(triggers).some(v => v && v !== '')) { showNotifMsg('Vyber alespoň jeden trigger', false); return; }
  if(deliveryChannels.length === 0) {
    if (isOverride && !targetUser) {
      showNotifMsg('Zadej Discord ID nebo e-mail cílového uživatele', false);
    } else {
      showNotifMsg('Vyber alespoň jeden kanál pro doručení', false);
    }
    return;
  }
  
  showNotifMsg('⏳ Ukládám...', true);
  try {
    let r = await fetch('/api/notifications/create', {method:'POST', credentials:'include', headers:{'Content-Type':'application/json'}, body: JSON.stringify({identifier, identifier_type: idType, bus_id: _notifCurrentBusId, spz: _notifCurrentSpz, triggers, label, delivery_channels: deliveryChannels, is_one_time: isOneTime, target_user: targetUser})});
    let d = await r.json();
    if(d.status==='success') {
      showNotifMsg(d.message || '✅ Pravidlo uloženo!', true);
      loadNotifRules();
      // Reset checkboxů
      ['nt-terminal','nt-new-line','nt-depot-in','nt-depot-out','nt-trip-change','nt-started-moving','nt-stop-near','nt-delay-thresh','nt-delay-change'].forEach(id => { let el=document.getElementById(id); if(el) el.checked=false; }); if(document.getElementById('nt-deliv-email')) document.getElementById('nt-deliv-email').disabled=false;
      let sn=document.getElementById('nt-stop-name'); if(sn) sn.value='';
      let sc=document.getElementById('nt-stop-container'); if(sc) sc.style.display='none';
    } else {
      showNotifMsg('❌ ' + (d.message||'Chyba'), false);
    }
  } catch(e) { showNotifMsg('❌ Chyba spojení', false); }
}

// === VYŽÁDÁNÍ SPOJE (Prioritní fronta) ===
window.requestedSpojeMap = window.requestedSpojeMap || {};  // {bus_id: timestamp}
window.requestSpoj = async function(busId, btn) {
  const now = Date.now();
  const last = window.requestedSpojeMap[busId] || 0;
  if (now - last < 30000) {
    if (btn) { btn.textContent = '⏳ Čekej...'; btn.disabled = true; }
    return;
  }
  window.requestedSpojeMap[busId] = now;
  
  // Změna textu v UI na "Čeká se na zjištění spoje..."
  let stEl = document.getElementById('spoj-status-' + busId);
  if (stEl) {
    stEl.innerHTML = '<span style="color:#38bdf8;font-weight:bold;font-size:11px;"><i class="fas fa-spinner fa-spin"></i> Čeká se na zjištění spoje...</span>';
  }
  if (btn) {
    btn.style.display = 'none';
  }
  showMapToast('⚡ Požadavek na zjištění spoje odeslán do prioritní fronty!');
  
  try {
    let r = await fetch('/api/priority_spoj/' + busId, {method: 'POST'});
    let data = await r.json();
    if (data.status === 'rate_limited') {
      showMapToast('⏳ ' + (data.message || 'Příliš mnoho požadavků'));
    } else if (data.status === 'error' || data.status === 'not_found' || data.status === 'skip') {
      showMapToast('❌ ' + (data.message || 'Nelze vyžádat spoj'));
      delete window.requestedSpojeMap[busId];
      if (stEl) stEl.innerHTML = '<span style="color:#ef4444;font-size:11px;">' + (data.message || 'Nelze vyžádat') + '</span>';
      if (btn) { btn.style.display = 'inline-block'; btn.disabled = false; btn.textContent = '⚡ Vyžádat spoj'; }
    } else {
      setTimeout(() => { if (typeof fetchBuses === 'function') fetchBuses(); }, 1200);
      setTimeout(() => { if (typeof fetchBuses === 'function') fetchBuses(); }, 3500);
    }
  } catch(e) {
    console.warn('[requestSpoj] fetch chyba:', e);
    if (btn) { btn.style.display = 'inline-block'; btn.disabled = false; }
  }
};

// === SDÍLENÍ AUTOBUSU ===
window.shareBus = function(busId) {
  let trackUrl = location.origin + '/mapa?track=' + encodeURIComponent(busId);
  let bus = (typeof lastArr !== 'undefined') ? lastArr.find(b => b.id === busId) : null;
  if (!bus) { showMapToast('Autobus nenalezen.'); return; }
  
  let now = new Date();
  let timeStr = now.getHours().toString().padStart(2, '0') + ':' + now.getMinutes().toString().padStart(2, '0');
  let delay = (typeof bus.delay !== 'undefined') ? bus.delay : '?';
  let spzText = _isRealSpz(bus.spz) ? bus.spz : bus.id;
  let stopName = bus.real_zastavka || bus.nearest_stop || bus.last_stop_name || 'Neznámá';
  if (stopName === 'Jízda' || stopName.includes('Ceka na data')) stopName = 'Neznámá';
  let real_spoj = bus.real_linka_spoj || bus.line || 'Neznámá linka';
  
  let shareText = `🚌 Autobus SPZ: ${spzText}\n` +
                  `📍 Jede poblíž zastávky: ${stopName}\n` +
                  `🚍 Linka: ${real_spoj}\n` +
                  `🏁 Směr: ${bus.destination || 'Neznámý'}\n` +
                  `⏱️ Zpoždění: ${delay} min\n\n` +
                  `Sleduj ho na interaktivní mapě:\n` +
                  `${trackUrl}`;
  
  let modal = document.createElement('div');
  modal.id = 'share-bus-modal';
  modal.style.position = 'fixed';
  modal.style.top = '0'; modal.style.left = '0'; modal.style.width = '100%'; modal.style.height = '100%';
  modal.style.background = 'rgba(0,0,0,0.75)';
  modal.style.display = 'flex'; modal.style.justifyContent = 'center'; modal.style.alignItems = 'center';
  modal.style.zIndex = '10001';
  modal.style.backdropFilter = 'blur(6px)';
  modal.onclick = function(e) { if(e.target === modal) modal.remove(); };
  
  let box = document.createElement('div');
  box.style.background = '#1e293b'; box.style.padding = '20px'; box.style.borderRadius = '14px';
  box.style.width = '90%'; box.style.maxWidth = '380px'; box.style.color = '#fff';
  box.style.border = '1px solid #38bdf8';
  box.style.boxShadow = '0 10px 30px rgba(0,0,0,0.7)';
  
  box.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
      <h3 style="margin:0;color:#38bdf8;font-size:17px;"><i class="fas fa-share-alt"></i> Sdílet spoj</h3>
      <button id="share-close-x" style="background:transparent;border:none;color:#94a3b8;font-size:18px;cursor:pointer;padding:4px;"><i class="fas fa-times"></i></button>
    </div>
    <div style="background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:8px;padding:12px;font-size:13px;line-height:1.5;margin-bottom:14px;white-space:pre-wrap;max-height:180px;overflow-y:auto;">${shareText.replace(/</g, "&lt;")}</div>
    <div style="display:flex;flex-direction:column;gap:10px;">
      <button id="share-copy-btn" style="background:#10b981;color:white;border:none;padding:12px;border-radius:8px;font-weight:bold;cursor:pointer;width:100%;font-size:14px;display:flex;align-items:center;justify-content:center;gap:8px;box-shadow:0 4px 10px rgba(16,185,129,0.3);"><i class="fas fa-copy"></i> KOPÍROVAT ODKAZ A TEXT</button>
      <button id="share-native-btn" style="display:none;background:#8b5cf6;color:white;border:none;padding:12px;border-radius:8px;font-weight:bold;cursor:pointer;width:100%;font-size:14px;align-items:center;justify-content:center;gap:8px;"><i class="fas fa-share-nodes"></i> Sdílet přes aplikaci...</button>
    </div>
  `;
  
  modal.appendChild(box);
  document.body.appendChild(modal);
  
  const copyBtn = box.querySelector('#share-copy-btn');
  const closeX = box.querySelector('#share-close-x');
  const nativeBtn = box.querySelector('#share-native-btn');
  
  closeX.onclick = () => modal.remove();
  
  copyBtn.onclick = function() {
    function fallbackCopy(text) {
      let ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      try { document.execCommand('copy'); showMapToast('📋 Zkopírováno do schránky!'); }
      catch(err) { showMapToast('Nepodařilo se zkopírovat.'); }
      document.body.removeChild(ta);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(shareText).then(() => {
        showMapToast('📋 Zkopírováno do schránky!');
        modal.remove();
      }).catch(() => {
        fallbackCopy(shareText);
        modal.remove();
      });
    } else {
      fallbackCopy(shareText);
      modal.remove();
    }
  };
  
  if (navigator.share) {
    nativeBtn.style.display = 'flex';
    nativeBtn.onclick = function() {
      navigator.share({ title: 'Sdílet spoj', text: shareText, url: trackUrl }).catch(() => {});
    };
  }
};

function showMapToast(msg) {
  let t = document.getElementById('map-toast');
  if(!t) {
    t = document.createElement('div');
    t.id = 'map-toast';
    t.style.cssText = 'position:fixed;bottom:80px;left:50%;transform:translateX(-50%);background:rgba(16,185,129,0.95);color:white;padding:10px 20px;border-radius:20px;font-size:13px;font-weight:bold;z-index:9999;pointer-events:none;transition:opacity 0.3s;';
    document.body.appendChild(t);
  }
  t.textContent = msg; t.style.opacity = '1';
  clearTimeout(t._to);
  t._to = setTimeout(() => { t.style.opacity = '0'; }, 3000);
}

// === URL TRACKING (?track=BUS_ID or ?bus=SPZ or ?spz=SPZ or ?id=ID) ===
(function() {
  var p = new URLSearchParams(location.search);
  var trackId = p.get('track') || p.get('bus') || p.get('spz') || p.get('id');
  if(!trackId) return;
  window._pendingTrackId = String(trackId).trim();
  // Pokus se otevřít popup při každém refreshi dat po načtení
  window._trackAttempts = 0;
})();

window.toggleFollow=function(busId,inflowId){

  if(followId===busId){stopFollow();return;}
  followId=busId;followInflowId=inflowId||busId;
  // Auto-pin: kamera se okamžitě připne na bus
  pinMode=true;
  let b=lastArr.find(x=>x.id===busId);
  if(b&&b.lat)map.setView([b.lat,b.lng],16);
  document.getElementById('hud').style.display='block';updateHud(b);
  let pb=document.getElementById('h-pin');if(pb){pb.style.background='#f59e0b';pb.style.color='#0f172a';}
  if(hudMin){document.getElementById('hf').style.display='none';document.getElementById('hm').style.display='flex';}
  appLog('Sledování zahájeno (auto-pin): bus '+busId,'info');
};
function updateHud(b){
  if(!b)return;
  if (b.real_linka_spoj) {
    document.getElementById('h-trip').textContent='Spoj: '+b.real_linka_spoj;
  } else {
    document.getElementById('h-trip').textContent='Spoj: '+(b.line||'?')+(b.trip_id?' / Zjišťuji...':'');
  }
  document.getElementById('h-dest').innerHTML='-> '+(b.destination||'Neznamy cil');
  let se=document.getElementById('h-spz');
  if(_isRealSpz(b.spz)){
    if(b.spz_verified){se.innerHTML=`<span style="background:#f59e0b;color:#0f172a;padding:1px 7px;border-radius:4px;font-weight:bold;">${b.spz} <i class="fas fa-check"></i></span>`;}
    else{se.innerHTML=`<span style="background:#f97316;color:#fff;padding:1px 7px;border-radius:4px;font-weight:bold;">${b.spz} <i class="fas fa-clock"></i></span>`;}
  }
  else{se.innerHTML='<span style="color:#64748b;">Ceka...</span>';}
  let de=document.getElementById('h-delay'),dv=parseInt(b.delay);
  if(b.color_class==='bg-lastpos')de.innerHTML=`<span style="color:#f472b6;font-weight:bold;">Poslední poloha</span>`;
  else if(b.color_class==='bg-blue'){let dm=Math.abs(dv),dh=Math.floor(dm/60),dmin=dm%60;de.innerHTML=`<span style="color:#3b82f6;">Odjezd za ${dh>0?dh+'h ':''} ${dmin}min</span>`;}
  else if(b.color_class==='bg-darkblue')de.innerHTML=`<span style="color:#60a5fa;">Naskok ${Math.abs(dv)} min</span>`;
  else if(b.color_class==='bg-orange')de.innerHTML=`<span style="color:#f59e0b;">Vyzkum</span>`;
  else if(dv>=5)de.innerHTML=`<span style="color:#ef4444;">+${dv} min</span>`;
  else if(dv<-1)de.innerHTML=`<span style="color:#60a5fa;">-${Math.abs(dv)} min</span>`;
  else de.innerHTML='<span style="color:#10b981;">V case</span>';
  let srcTag = (IS_ADMIN && (b.is_arriva_fallback||b.position_source==='arriva')) ? ' <span style="color:#38bdf8;font-size:10px;font-weight:bold;">(Arriva GPS)</span>' : '';
  document.getElementById('h-status').innerHTML=(b.status||'-')+srcTag;
  document.getElementById('hm-line').textContent='L'+(b.line||'?');
  document.getElementById('h-jr').onclick=()=>showTT(followInflowId||b.id);
}

// === JR MODAL ===
async function showTT(busId){
  document.getElementById('ttm').classList.add('open');
  // Skrýt ozubené kolečko (nastavení) když je JŘ otevřené
  let setWrap = document.getElementById('settings-btn-wrap');
  if (setWrap) setWrap.style.display = 'none';
  document.getElementById('ttc').innerHTML="<div style='text-align:center;padding:40px;color:#38bdf8;'><i class='fas fa-circle-notch fa-spin fa-2x'></i><p style='margin-top:14px;font-weight:bold;'>📋 Načítám JízdníŘád…...</p></div>";
  try{let r=await fetch('/api/bus_detail/'+busId);document.getElementById('ttc').innerHTML=await r.text();}
  catch(e){document.getElementById('ttc').innerHTML="<p style='color:#ef4444;padding:20px;text-align:center;'>Chyba pri nacitani JR.</p>";}
}

function closeTimetable() {
  document.getElementById('ttm').classList.remove('open');
  // Zobrazit ozubené kolečko (nastavení) zpět
  let setWrap = document.getElementById('settings-btn-wrap');
  if (setWrap) setWrap.style.display = '';
}

// === STARTUP WARNING ===
let swShown=false,pageLoad=Date.now();
function checkSW(uptimeSec){
  let sw=document.getElementById('sw');
  if(!sw) return;
  if(uptimeSec<25&&(Date.now()-pageLoad)<30000){
    if(!swShown){swShown=true;sw.style.display='block';}
    let rem=Math.max(0,Math.round(25-uptimeSec));
    let cdEl=document.getElementById('sw-cd');
    if(cdEl) cdEl.textContent=rem>0?'Pribl. '+rem+'s do plneho nacteni':'Dokoncuji...';
  }else{sw.style.display='none';swShown=false;}
}

// === POMOCNÁ DETEKCE VLAKU PRO FRONTEND ===
function isTrainVehicle(bus) {
  if (!bus) return false;
  // 1. Z PVVD nebo serveru: pokud je is_train true nebo traction TRAIN -> je to 100% VLAK!
  if (bus.is_train === true || String(bus.traction || '').toUpperCase() === 'TRAIN') return true;

  // 2. Pokud má vůz reálnou SPZ, model vozidla, nebo parkuje ve vozovně -> je to 100% AUTOBUS!
  let spz = String(bus.spz || '').trim().toUpperCase();
  if (spz && spz !== 'NEZNÁMÁ' && spz !== 'NEZNAMA' && spz !== 'AKTIVNÍ HLEDÁNÍ' && spz !== 'AKTIVNI HLEDANI' && spz !== '?') {
    return false;
  }
  if (bus.vehicle_type || bus.in_depot) return false;

  let l = String(bus.line || bus.real_linka_spoj || '').trim();
  if (/^(Os|Sp|R|Ex|IC|EC|SC|rj|RJ|EN|LE|TL|TLX|GWTR|Vlak)\b/i.test(l)) return true;
  if (/^(P[1-9]|P[1-3][0-9])\b/i.test(l)) return true;
  return false;
}

// === SVG MARKER ===
// Cizí vůz (dočasné záporné ID z PVVD) – jen projíždí krajem, na mapě je proto menší a tlumený
function isForeignBus(bus){return String(bus.id).startsWith('-')&&!isTrainVehicle(bus);}

function buildMarkerHtml(mc,bus,isTrain,isWithdrawn,ageText,badgeCol){
  let h;
  if(window.vehicleIconsOn){
    const cM={'bg-green':'#10b981','bg-red':'#ef4444','bg-blue':'#3b82f6','bg-darkblue':'#1e3a8a','bg-gray':'#64748b','bg-purple':'#a855f7','bg-orange':'#f59e0b','bg-yellow':'#facc15','bg-bug':'#374151','bg-lastpos':'#1a1820','bg-delay-moderate':'#fb923c','bg-delay-heavy':'#dc2626','bg-delay-extreme':'#991b1b'};
    let bg=isWithdrawn?'#1a1820':(cM[mc]||'#64748b');
    let fg=(bg==='#f59e0b'||bg==='#facc15')?'#0f172a':'#fff';
    let line=String(bus.line||'').split('/')[0].trim();
    if(!isTrain){let d=line.replace(/[^0-9]/g,'');line=d.length>=4?d.slice(-3):d;}
    let hasDir=bus.bearing!==null&&bus.bearing!==undefined&&!['bg-gray','bg-purple','bg-bug','bg-lastpos','bg-yellow'].includes(mc);
    let dir=hasDir?`<span style="display:inline-block;transform:rotate(${Number(bus.bearing)}deg);margin-left:2px;">▲</span>`:'';
    let pic=isTrain?'<span style="font-size:24px;line-height:24px;">🚅</span>'
      :`<img src="/static/img/mapa/${vehicleIconName(bus.vehicle_type)}.webp" alt="" draggable="false" style="display:block;width:48px;">`;
    let pill=(line||dir)?`<span style="margin-top:-3px;background:${bg};color:${fg};border:1px solid ${isWithdrawn?'#f472b6':'#fff'};border-radius:5px;padding:0 4px;font:700 9px/12px 'Segoe UI',system-ui,sans-serif;white-space:nowrap;">${line}${dir}</span>`:'';
    let age=ageText?`<span class="bus-age-text" style="color:${badgeCol};background:rgba(15,23,42,0.92);border-radius:4px;padding:0 3px;font:700 8px/11px 'Segoe UI',system-ui,sans-serif;white-space:nowrap;">${ageText}</span>`:'';
    h=`<div style="position:absolute;left:18px;top:18px;transform:translate(-50%,-50%);display:flex;flex-direction:column;align-items:center;${isWithdrawn?'filter:grayscale(1);opacity:.75;':''}">${pic}${pill}${age}</div>`;
  }else{
    h=buildMarkerSvg(mc,bus.bearing,bus.line,isTrain,bus.id,isWithdrawn,ageText,badgeCol);
  }
  return isForeignBus(bus)?`<div style="width:36px;height:36px;transform:scale(.72);opacity:.7;">${h}</div>`:h;
}

function buildMarkerSvg(mc,bearing,lineText,isTrain,busId,isWithdrawn=false,ageText='',badgeCol='#34d399'){
  const cM={'bg-green':'#10b981','bg-red':'#ef4444','bg-blue':'#3b82f6','bg-darkblue':'#1e3a8a','bg-gray':'#64748b','bg-purple':'#a855f7','bg-orange':'#f59e0b','bg-yellow':'#facc15','bg-bug':'#374151','bg-lastpos':'#1a1820','bg-delay-moderate':'#fb923c','bg-delay-heavy':'#dc2626','bg-delay-extreme':'#991b1b'};
  let bgC=cM[mc]||'#64748b';
  const cx=18,cy=18;
  const h=ageText ? 44 : 36;

  let ageBadge = '';
  if (ageText) {
    ageBadge = `<g class="bus-age-badge" style="filter:drop-shadow(0 2px 3px rgba(0,0,0,0.85));">
      <rect class="bus-age-rect" x="1" y="28" width="34" height="12" rx="3.5" fill="rgba(15,23,42,0.92)" stroke="${badgeCol}" stroke-width="0.8"/>
      <text class="bus-age-text" x="18" y="35.5" dominant-baseline="middle" text-anchor="middle" fill="${badgeCol}" font-size="7" font-weight="700" font-family="'Segoe UI',system-ui,sans-serif">${ageText}</text>
    </g>`;
  }
  
  let reallyTrain = Boolean(isTrain);
  if (!reallyTrain) {
    let l = String(lineText || '').trim();
    if (/^(Os|Sp|R|Ex|IC|EC|SC|rj|RJ|EN|LE|TL|TLX|GWTR|Vlak)\b/i.test(l) || /^(P[1-9]|P[1-3][0-9])\b/i.test(l)) {
      reallyTrain = true;
    }
  }

  if (reallyTrain) {
    let tr = 11;
    let sCol = mc === 'bg-lastpos' ? '#f472b6' : 'white';
    let lClean = String(lineText || '').trim();
    let si = `<rect x="${cx-tr+1}" y="${cy-tr+1}" width="${tr*2}" height="${tr*2}" rx="3" fill="rgba(0,0,0,0.3)"/>`;
    si += `<rect x="${cx-tr}" y="${cy-tr}" width="${tr*2}" height="${tr*2}" rx="3" fill="${bgC}" stroke="${sCol}" stroke-width="2" style="filter: drop-shadow(0px 2px 4px rgba(0,0,0,0.6));"/>`;
    if (lClean) {
      let fSize = lClean.length >= 5 ? 6 : (lClean.length === 4 ? 7.5 : 8);
      si += `<text x="${cx}" y="${cy+1}" dominant-baseline="middle" text-anchor="middle" fill="#fff" font-weight="bold" font-size="${fSize}" font-family="'Segoe UI',system-ui,sans-serif">${lClean}</text>`;
    }
    return `<svg width="36" height="${h}" viewBox="0 0 36 ${h}" xmlns="http://www.w3.org/2000/svg" style="overflow:visible;display:block;">${si}${ageBadge}</svg>`;
  }

  // === ODSTAVENÝ VŮZ / POSLEDNÍ ZNÁMÁ POLOHA (Design: Tělo černé/tmavě šedé, UVNITŘ RŮŽOVÁ PŘERUŠOVANÁ ČÁRA) ===
  if (isWithdrawn || mc === 'bg-withdrawn' || mc === 'bg-lastpos') {
    let lC=String(lineText||'').split('/')[0].trim().replace(/[^0-9]/g,'');
    let lD=lC.length>=4?lC.slice(-3):lC;
    const r=12;
    let si=`<circle cx="${cx+1}" cy="${cy+1}" r="${r}" fill="rgba(0,0,0,0.55)"/>`;
    // Černé/tmavě šedé tělo s decentním šedým okrajem (ŽÁDNÝ růžový vnější kruh)
    si+=`<circle cx="${cx}" cy="${cy}" r="${r}" fill="#18181b" stroke="#4b5563" stroke-width="2.2" style="filter: drop-shadow(0 2px 4px rgba(0,0,0,0.7));"/>`;
    // Vnitřní kroužek: JASNÁ RŮŽOVÁ PŘERUŠOVANÁ ČÁRA (#f472b6)
    si+=`<circle cx="${cx}" cy="${cy}" r="${r-3.2}" fill="none" stroke="#f472b6" stroke-width="1.6" stroke-dasharray="2.8,1.8" opacity="1.0"/>`;
    if(lD){
      if(lD.length>3){
        si+=`<text x="${cx}" y="${cy-2.5}" dominant-baseline="middle" text-anchor="middle" fill="#fbcfe8" font-weight="900" font-size="7" font-family="'Segoe UI',system-ui,sans-serif">${lD.substring(0,3)}</text>`;
        si+=`<text x="${cx}" y="${cy+5.5}" dominant-baseline="middle" text-anchor="middle" fill="#fbcfe8" font-weight="900" font-size="6" font-family="'Segoe UI',system-ui,sans-serif">${lD.substring(3)}</text>`;
      }else{
        si+=`<text x="${cx}" y="${cy+1}" dominant-baseline="middle" text-anchor="middle" fill="#fbcfe8" font-weight="900" font-size="8" font-family="'Segoe UI',system-ui,sans-serif">${lD}</text>`;
      }
    }else{
      si+=`<circle cx="${cx}" cy="${cy}" r="2.5" fill="#f472b6"/>`;
    }
    return `<svg width="36" height="${h}" viewBox="0 0 36 ${h}" xmlns="http://www.w3.org/2000/svg" style="overflow:visible;display:block;">${si}${ageBadge}</svg>`;
  }

  const tF=(mc==='bg-orange'||mc==='bg-yellow')?'#0f172a':'#fff';
  let lC=String(lineText||'').split('/')[0].trim().replace(/[^0-9]/g,'');
  let lD=lC.length>=4?lC.slice(-3):lC;
  const r=12;
  let si='';
  const hB=bearing!==null&&bearing!==undefined&&!['bg-gray','bg-purple','bg-bug','bg-lastpos'].includes(mc);
  if(hB){
    const rad=(bearing*Math.PI)/180;
    const tX=+(cx+Math.sin(rad)*(r+10)).toFixed(2),tY=+(cy-Math.cos(rad)*(r+10)).toFixed(2);
    const bMX=cx+Math.sin(rad)*(r-1),bMY=cy-Math.cos(rad)*(r-1),pR=rad+Math.PI/2;
    const b1X=+(bMX+Math.sin(pR)*5).toFixed(2),b1Y=+(bMY-Math.cos(pR)*5).toFixed(2);
    const b2X=+(bMX-Math.sin(pR)*5).toFixed(2),b2Y=+(bMY+Math.cos(pR)*5).toFixed(2);
    si+=`<polygon points="${tX},${tY} ${b1X},${b1Y} ${b2X},${b2Y}" fill="${bgC}" stroke="white" stroke-width="1.5" stroke-linejoin="round" opacity="0.95"/>`;
  }
  si+=`<circle cx="${cx+1}" cy="${cy+1}" r="${r}" fill="rgba(0,0,0,0.3)"/>`;
  const ds=mc==='bg-bug'?'stroke-dasharray="3,2"':'';
  si+=`<circle cx="${cx}" cy="${cy}" r="${r}" fill="${bgC}" stroke="white" stroke-width="2" ${ds} opacity="${mc==='bg-bug'?0.7:1}"/>`;
  
  if(lD&&mc!=='bg-bug'){
    if(lD.length>3){
      si+=`<text x="${cx}" y="${cy-2.5}" dominant-baseline="middle" text-anchor="middle" fill="${tF}" font-weight="bold" font-size="7" font-family="'Segoe UI',system-ui,sans-serif">${lD.substring(0,3)}</text>`;
      si+=`<text x="${cx}" y="${cy+5.5}" dominant-baseline="middle" text-anchor="middle" fill="${tF}" font-weight="bold" font-size="6" font-family="'Segoe UI',system-ui,sans-serif">${lD.substring(3)}</text>`;
    }
    else si+=`<text x="${cx}" y="${cy+1}" dominant-baseline="middle" text-anchor="middle" fill="${tF}" font-weight="bold" font-size="8" font-family="'Segoe UI',system-ui,sans-serif">${lD}</text>`;
  }
  return `<svg width="36" height="${h}" viewBox="0 0 36 ${h}" xmlns="http://www.w3.org/2000/svg" style="overflow:visible;display:block;">${si}${ageBadge}</svg>`;
}


window.onLineClick = function(lat, lng, wpIndex, segId) {
  let isStraight = window.segmentModes && window.segmentModes[segId] === 'straight';
  let content = `
    <div style="font-size:13px; font-weight:bold; color:#0f172a; text-align:center; margin-bottom:8px;">Možnosti úseku</div>
    <button onclick="window.addWaypointAt(${lat}, ${lng}, ${wpIndex + 1})" style="width:100%; margin-bottom:6px; background:#38bdf8; color:#0f172a; border:none; padding:6px; border-radius:4px; font-size:12px; cursor:pointer;"><b>+</b> Vytvořit průjezdní bod</button>
    <button onclick="toggleSegmentMode('${segId}'); map.closePopup();" style="width:100%; background:#10b981; color:white; border:none; padding:6px; border-radius:4px; font-size:12px; cursor:pointer;">${isStraight ? 'Změnit na: Silnice' : 'Změnit na: Vzdušná čára'}</button>
  `;
  L.popup().setLatLng([lat, lng]).setContent(content).openOn(map);
};

window.addWaypointAt = function(lat, lng, spliceIndex) {
  if (window.routeRoutingControl) {
    let wps = window.routeRoutingControl.getWaypoints();
    let newName = 'wp_' + Math.random().toString(36).substr(2, 9);
    let newWp = L.Routing.waypoint(L.latLng(lat, lng), newName);
    if (spliceIndex > 0) {
      let prevName = wps[spliceIndex - 1].name;
      if (window.segmentModes && window.segmentModes[prevName] === 'straight') {
        window.segmentModes[newName] = 'straight';
      }
    }
    wps.splice(spliceIndex, 0, newWp);
    window.routeRoutingControl.setWaypoints(wps);
    map.closePopup();
  }
};

function toggleSegmentMode(stopName) {
  window.segmentModes = window.segmentModes || {};
  window.segmentModes[stopName] = window.segmentModes[stopName] === 'straight' ? 'driving' : 'straight';
  if (window.routeRoutingControl || window.autoRoutingControl) {
    let sBtn = document.getElementById('save-route-btn');
    if (sBtn && sBtn.style.display !== 'none') {
      if (window.routeRoutingControl) window.routeRoutingControl.route();
    } else {
      if (activeRouteId) refreshActiveRoute();
    }
  }
}

function startEditRouteRoads() {
  if(!window.currentRouteData || !window.currentRouteData.stops) return;
  
  if(window.autoRoutingControl) {
    map.removeControl(window.autoRoutingControl);
    window.autoRoutingControl = null;
  }
  if(window.routeRoutingControl) {
    map.removeControl(window.routeRoutingControl);
    window.routeRoutingControl = null;
  }

  let pts = window.currentRouteData.stops.filter(s=>s.lat&&s.lng);
  
  let savedWps = window.currentRouteData.custom_shape_full && window.currentRouteData.custom_shape_full.waypoints;
  let waypoints = [];
  
  if (savedWps && savedWps.length > 0) {
    waypoints = savedWps.map(w => L.Routing.waypoint(L.latLng(w.lat, w.lng), w.name, {isStop: w.isStop}));
    window.segmentModes = window.currentRouteData.custom_shape_full.segmentModes || {};
  } else {
    waypoints = pts.map(s => L.Routing.waypoint(L.latLng(s.lat, s.lng), s.name, {isStop: true}));
    window.segmentModes = {};
  }
  
  if(waypoints.length < 2) return;
  routeLayer.clearLayers();
  document.getElementById('edit-route-btn').style.display = 'none';
  document.getElementById('save-route-btn').style.display = 'block';
  showAdminToast('Přesuňte zastávky pro úpravu jejich pozice na trase. Pro autobusy lze měnit i tvar čáry.', true);
  
  let bus = lastArr.find(b=>b.id===window.currentRouteBusId);
  let isTrain = Boolean(bus && isTrainVehicle(bus));

  if (isTrain) {
    let routeCoords = waypoints.map(wp => [wp.lat, wp.lng]);
    let shapePoly = L.polyline(routeCoords, {color: '#f59e0b', weight: 6, opacity: 0.8});
    routeLayer.addLayer(shapePoly);
  } else {
    let osrmRouter = L.Routing.osrmv1({
      serviceUrl: 'https://router.project-osrm.org/route/v1',
      profile: 'driving',
      useHints: false
    });

    let routerObj = {
      route: function(wps, cb, context) {
        window.segmentModes = window.segmentModes || {};
        let hasStraight = false;
        
        for (let i = 0; i < wps.length; i++) {
          if (!wps[i].name) {
            wps[i].name = 'wp_' + Math.random().toString(36).substr(2, 9);
            if (i > 0 && wps[i-1].name && window.segmentModes[wps[i-1].name] === 'straight') {
              window.segmentModes[wps[i].name] = 'straight';
            }
          }
        }
        
        for (let i = 0; i < wps.length - 1; i++) {
          if (window.segmentModes[wps[i].name] === 'straight') hasStraight = true;
        }

        if (!hasStraight) {
          osrmRouter.route(wps, cb, context);
          return;
        }

        osrmRouter.route(wps, function(err, routes) {
          if (err || !routes || !routes.length) {
            cb.call(context, err, routes);
            return;
          }
          let route = routes[0];
          if (route.waypointIndices) {
            let newCoords = [];
            let newIndices = [];
            for (let i = 0; i < wps.length - 1; i++) {
              newIndices.push(newCoords.length);
              let startIdx = route.waypointIndices[i];
              let endIdx = route.waypointIndices[i+1];
              let isStraight = wps[i].name && window.segmentModes[wps[i].name] === 'straight';
              
              if (isStraight) {
                 newCoords.push(wps[i].latLng);
              } else {
                 for (let j = startIdx; j < endIdx; j++) {
                   newCoords.push(route.coordinates[j]);
                 }
              }
            }
            newIndices.push(newCoords.length);
            let lastIdx = route.waypointIndices[wps.length - 1];
            newCoords.push(route.coordinates[lastIdx]);
            
            route.coordinates = newCoords;
            route.waypointIndices = newIndices;
          }
          cb.call(context, err, routes);
        }, context);
      }
    };

    window.routeRoutingControl = L.Routing.control({
      waypoints: waypoints,
      router: routerObj,
      routeWhileDragging: true,
      addWaypoints: false,
      show: false,
      createMarker: function(i, wp, nWps) {
        if (wp.options && wp.options.isStop) return null;
        let m = L.marker(wp.latLng, {
          draggable: true,
          icon: L.divIcon({className: '', html: '<div style="width:14px;height:14px;background:white;border:3px solid #38bdf8;border-radius:50%;cursor:pointer;box-shadow:0 0 3px rgba(0,0,0,0.5);"></div>', iconSize: [14, 14], iconAnchor: [7, 7]})
        });
        m.bindTooltip('Kliknutím odstraníš bod', {direction: 'top'});
        m.on('click', function() {
          let wps = window.routeRoutingControl.getWaypoints();
          let idx = wps.findIndex(w => w.name === wp.name);
          if (idx !== -1) {
            wps.splice(idx, 1);
            window.routeRoutingControl.setWaypoints(wps);
          }
        });
        return m;
      },
      routeLine: function(route, options) {
        let line = L.Routing.line(route, options);
        line.eachLayer(function(l) {
          l.on('click', function(e) {
            let minDist = Infinity;
            let wpIndex = 0;
            for (let i = 0; i < route.waypointIndices.length - 1; i++) {
              let startIdx = route.waypointIndices[i];
              let endIdx = route.waypointIndices[i+1];
              for (let j = startIdx; j < endIdx; j++) {
                let p1 = map.latLngToLayerPoint(route.coordinates[j]);
                let p2 = map.latLngToLayerPoint(route.coordinates[j+1]);
                let p = map.latLngToLayerPoint(e.latlng);
                let d = L.LineUtil.pointToSegmentDistance(p, p1, p2);
                if (d < minDist) {
                  minDist = d;
                  wpIndex = i;
                }
              }
            }
            let wps = window.routeRoutingControl.getWaypoints();
            if (!wps[wpIndex].name) wps[wpIndex].name = 'wp_' + Math.random().toString(36).substr(2, 9);
            window.onLineClick(e.latlng.lat, e.latlng.lng, wpIndex, wps[wpIndex].name);
            L.DomEvent.stop(e);
          });
        });
        return line;
      }
    }).on('routesfound', function(e) {
      window.latestLRMRoute = e.routes[0];
    }).addTo(map);
  }

  // Přidání draggable zastávek pro per-route posun
  pts.forEach((stop, idx) => {
    let baseCls = isTrain ? 'pub-dot pub-dot-train' : 'pub-dot';
    let icon = L.divIcon({className:'',html:`<div class="${baseCls}" style="width:12px;height:12px;border:3px solid red;background:#fff;"></div>`,iconSize:[12,12],iconAnchor:[6,6]});
    let m = L.marker([stop.lat, stop.lng], {icon: icon, draggable: true, zIndexOffset: 2000}).addTo(routeLayer);
    
    let isStraight = window.segmentModes && window.segmentModes[stop.name] === 'straight';
    let pBtn = idx < pts.length - 1 && !isTrain ? `<br><span style="font-size:10px; color:#64748b; font-weight:normal;">Úsek začíná zde</span>` : '';
    m.bindPopup(`<div style="font-size:12px; font-weight:bold; color:#0f172a; text-align:center;">${stop.name}${pBtn}</div>`);
    m.bindTooltip(`Posunout <b>${stop.name}</b> (pro celý směr trasy)`, {direction: 'top'});
    m.on('dragend', async function(e) {
      let pos = e.target.getLatLng();
      let prev_name = idx > 0 ? pts[idx-1].name : "";
      let next_name = idx < pts.length - 1 ? pts[idx+1].name : "";
      try {
        let r = await fetch('/api/admin/save_route_stop_override', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({prev_stop: prev_name, this_stop: stop.name, next_stop: next_name, lat: pos.lat, lng: pos.lng})
        });
        let rd = await r.json();
        if(rd.status === 'success') {
          showAdminToast(`Zastávka ${stop.name} upravena pro tento směr`, true);
          if (window.routeRoutingControl) {
            let wps = window.routeRoutingControl.getWaypoints();
            if (wps[idx]) {
              wps[idx].latLng = pos;
              window.routeRoutingControl.setWaypoints(wps);
            }
          }
        } else {
          showAdminToast('Chyba: ' + rd.message, false);
        }
      } catch(ex) {}
    });
  });
}

async function saveRouteRoads() {
  if(!window.routeRoutingControl || !window.currentRouteData || !window.latestLRMRoute) { 
    showAdminToast('Trasa nenalezena - zkuste pohnout bodem', false); 
    return; 
  }
  let route = window.latestLRMRoute;
  
  let coords = route.coordinates.map(c => [c.lat, c.lng]);
  let wps = window.routeRoutingControl.getWaypoints().map(w => ({
    lat: w.latLng.lat,
    lng: w.latLng.lng,
    name: w.name || '',
    isStop: w.options && w.options.isStop ? true : false
  }));
  let smodes = window.segmentModes || {};
  
  let rk = window.currentRouteData.route_key;
  if(!rk) { showAdminToast('Chybí route_key', false); return; }
  
  document.getElementById('save-route-btn').innerHTML = '<i class="fas fa-spinner fa-spin"></i> Ukládám...';
  try {
    let r = await fetch('/api/admin/save_custom_route', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({route_key: rk, points: coords, waypoints: wps, segmentModes: smodes})
    });
    let rd = await r.json();
    if(rd.status === 'success') {
      showAdminToast('Úprava trasy uložena', true);
      closeActiveRoute();
      toggleRoute(window.currentRouteBusId); // reload
    } else {
      showAdminToast('Chyba: ' + rd.message, false);
      document.getElementById('save-route-btn').innerHTML = '<i class="fas fa-save"></i> ULOŽIT (Táhni modrou čáru = trasu, červený bod = zastávku)';
    }
  } catch(e) {
    showAdminToast('Chyba uložení', false);
    document.getElementById('save-route-btn').innerHTML = '<i class="fas fa-save"></i> ULOŽIT (Táhni modrou čáru = trasu, červený bod = zastávku)';
  }
}

function closeActiveRoute(){
  routeLayer.clearLayers();
  if(window.routeRoutingControl) {
    map.removeControl(window.routeRoutingControl);
    window.routeRoutingControl = null;
  }
  if(window.autoRoutingControl) {
    map.removeControl(window.autoRoutingControl);
    window.autoRoutingControl = null;
  }
  if(activeRouteId){let btn=document.getElementById('route-btn-'+activeRouteId);if(btn){btn.textContent='🗺️ Zobrazit trasu';btn.style.background='#334155';}}
  activeRouteId=null;
  let eBtn=document.getElementById('edit-route-btn');if(eBtn)eBtn.style.display='none';
  let sBtn=document.getElementById('save-route-btn');if(sBtn)sBtn.style.display='none';
  let crb=document.getElementById('close-route-btn');if(crb)crb.style.display='none';
}
async function toggleRoute(busId){
  if(activeRouteId===busId){
    routeLayer.clearLayers();activeRouteId=null;
    let btn=document.getElementById('route-btn-'+busId);
    if(btn){btn.textContent='🗺️ Zobrazit trasu';btn.style.background='#334155';}
    let crb=document.getElementById('close-route-btn');if(crb)crb.style.display='none';
    return;
  }
  routeLayer.clearLayers();activeRouteId=busId;
  let btn=document.getElementById('route-btn-'+busId);
  if(btn){btn.innerHTML='<i class="fas fa-spinner fa-spin"></i> Hledám...';btn.style.background='#1e3a8a';}
  showAdminToast('🗺️ Hledám trasu — mapu mezitím můžeš používat',true);
  try{
    let r=await fetch('/api/bus_route/'+busId);
    let data=await r.json();
    if(activeRouteId!==busId)return;
    _renderRoute(busId,data,btn);
  }catch(e){
    if(btn){btn.textContent='Chyba načítání';btn.style.background='#7f1d1d';}
    appLog('Trasa – chyba: '+e,'error');
  }
}

async function refreshActiveRoute(){
  if(!activeRouteId)return;
  let busId=activeRouteId;
  let btn=document.getElementById('route-btn-'+busId);
  routeLayer.clearLayers();
  try{
    let r=await fetch('/api/bus_route/'+busId);
    let data=await r.json();
    if(activeRouteId!==busId)return;
    _renderRoute(busId,data,btn);
    showAdminToast('🗺️ Trasa obnovena',true);
  }catch(e){appLog('Refresh trasy – chyba: '+e,'error');}
}

function _renderRoute(busId,data,btn){
  window.currentRouteData = data;
  window.currentRouteBusId = busId;
  routeLayer.clearLayers();
  if(!data.stops||data.stops.length<2){
    if(btn){btn.textContent=data.error?'Trasa nedostupná ('+data.error+')':'Trasa nedostupná';btn.style.background='#7f1d1d';}
    return;
  }
  let bus=lastArr.find(b=>b.id===busId);
  let delay=bus?parseInt(bus.delay||0):0;
  let status=bus?bus.color_class:'bg-gray';
  let isBug=status==='bg-bug'||status==='bg-gray'||status==='bg-lastpos';
  let isFinished=status==='bg-purple';
  let futColor = isFinished ? '#a855f7' : isBug ? '#64748b' : delay >= 5 ? '#ef4444' : '#3b82f6';
  let pastColor=isBug||isFinished?'#6b7280':'#64748b';
  let pts=data.stops.filter(s=>s.lat&&s.lng);
  let splitIdx=pts.findIndex(s=>!s.passed);
  if(splitIdx===-1)splitIdx=pts.length;
  let isAtStop = false;
  let isWaiting = bus && (bus.status && (bus.status.includes('ceka') || bus.status.includes('zacatek')));
  if (bus && bus.lat && bus.lng && pts.length > 0) {
    let bestDist = Infinity;
    let bestSegmentIdx = 0;

    for (let i = 0; i < pts.length - 1; i++) {
      let v = pts[i];
      let w = pts[i+1];
      let p = bus;
      
      let l2 = (w.lat - v.lat)**2 + (w.lng - v.lng)**2;
      let t = 0;
      if (l2 !== 0) {
        t = ((p.lat - v.lat) * (w.lat - v.lat) + (p.lng - v.lng) * (w.lng - v.lng)) / l2;
        t = Math.max(0, Math.min(1, t));
      }
      
      let projLat = v.lat + t * (w.lat - v.lat);
      let projLng = v.lng + t * (w.lng - v.lng);
      let d2 = (p.lat - projLat)**2 + (p.lng - projLng)**2;
      
      if (d2 < bestDist) {
        bestDist = d2;
        bestSegmentIdx = i;
      }
    }
    
    splitIdx = bestSegmentIdx;

    if (typeof map !== 'undefined' && pts[splitIdx]) {
      let distMeters = map.distance([bus.lat, bus.lng], [pts[splitIdx].lat, pts[splitIdx].lng]);
      if (distMeters < 150) isAtStop = true;
      else if (splitIdx + 1 < pts.length) {
        // Pokud je už blízko k další zastávce (např. na křižovatce těsně před ní)
        let distNext = map.distance([bus.lat, bus.lng], [pts[splitIdx+1].lat, pts[splitIdx+1].lng]);
        if (distNext < 150) {
           isAtStop = true;
           splitIdx = splitIdx + 1;
        }
      }
    }
  }

  // U čekajících autobusů budeme animovat celou trasu od první zastávky
  if (isWaiting) splitIdx = 0;

  let finalIdx=pts.length-1;
  let pastPts=pts.slice(0,Math.min(splitIdx+1,pts.length)).map(s=>[s.lat,s.lng]);
  let futurePts=pts.slice(splitIdx).map(s=>[s.lat,s.lng]);

  let animFn = function(el, speed, ptsArr) {
    if(!el) return;
    let updateLength = () => {
      let len = 0;
      if (typeof map !== 'undefined' && ptsArr && ptsArr.length > 1) {
        for(let i=1; i<ptsArr.length; i++){
          let p1 = map.latLngToLayerPoint(ptsArr[i-1]);
          let p2 = map.latLngToLayerPoint(ptsArr[i]);
          let dx = p1.x - p2.x, dy = p1.y - p2.y;
          len += Math.sqrt(dx*dx + dy*dy);
        }
      } else {
        len = el.getTotalLength ? el.getTotalLength() : 5000;
      }
      if (len === 0) len = 5000;
      
      el.style.setProperty('--r-len', len);
      el.style.strokeDasharray = len + ' ' + (len * 10);
      let drawMs = Math.max(1500, Math.min((len / speed) * 1000, 8000));
      let totalDur = drawMs / 0.65;
      el.style.animation = 'routeDrawLoop ' + totalDur + 'ms ease-in-out infinite';
    };
    
    updateLength();
    
    if (typeof map !== 'undefined') {
      let onZoom = () => {
        if (!el || !el.parentNode) {
          map.off('zoomend', onZoom);
          return;
        }
        updateLength();
      };
      map.on('zoomend', onZoom);
    }
  };

  let bgOp = isBug ? 0.05 : 0.18;
  let fgOp = isBug ? 0.3 : 0.85;
  let futFgOp = isBug ? 0.3 : 0.95;

  if(data.custom_shape && data.custom_shape.length > 0) {
    let shapePoly = L.polyline(data.custom_shape, {color: futColor, weight: 7, opacity: futFgOp, lineCap: 'round', lineJoin: 'round', className: 'route-line-past'});
    if(!isBug && !isFinished) {
      shapePoly.on('add', function() { animFn(this.getElement(), 320, data.custom_shape); });
    }
    routeLayer.addLayer(shapePoly);
  } else {
    let waypoints = pts.filter(s=>s.lat&&s.lng).map(s=>L.latLng(s.lat, s.lng));
    if(waypoints.length >= 2) {
      if (bus && isTrainVehicle(bus)) {
        let routeCoords = waypoints.map(wp => [wp.lat, wp.lng]);
        routeLayer.addLayer(L.polyline(routeCoords,{color:futColor,weight:14,opacity:bgOp,lineCap:'round',lineJoin:'round'}));
        let shapePoly = L.polyline(routeCoords, {color: futColor, weight: 7, opacity: futFgOp, lineCap: 'round', lineJoin: 'round', className: 'route-line-past'});
        if(!isBug && !isFinished) {
          shapePoly.on('add', function() { animFn(this.getElement(), 320, routeCoords); });
        }
        routeLayer.addLayer(shapePoly);
      } else {
        let tempControl = L.Routing.control({
          waypoints: waypoints,
          router: L.Routing.osrmv1({
            serviceUrl: 'https://router.project-osrm.org/route/v1',
            profile: 'driving',
            useHints: false
          }),
          routeWhileDragging: false,
          addWaypoints: false,
          show: false,
          lineOptions: { styles: [{opacity: 0}] },
          createMarker: function() { return null; }
        }).on('routesfound', function(e) {
          let routeCoords = e.routes[0].coordinates.map(c => [c.lat, c.lng]);
          routeLayer.addLayer(L.polyline(routeCoords,{color:futColor,weight:14,opacity:bgOp,lineCap:'round',lineJoin:'round'}));
          let shapePoly = L.polyline(routeCoords, {color: futColor, weight: 7, opacity: futFgOp, lineCap: 'round', lineJoin: 'round', className: 'route-line-past'});
          if(!isBug && !isFinished) {
            shapePoly.on('add', function() { animFn(this.getElement(), 320, routeCoords); });
          }
          routeLayer.addLayer(shapePoly);
        }).addTo(map);
        
        if(window.autoRoutingControl) map.removeControl(window.autoRoutingControl);
        window.autoRoutingControl = tempControl;
      }
    }
  }
  pts.forEach((stop,i)=>{
    let isPast = (i < splitIdx);
    let isFinal = (i === finalIdx);
    let isBusPos = (i === splitIdx && !isFinished && !isWaiting && !isBug);
    let isNext = (i === splitIdx + 1 && i <= finalIdx && !isFinished && !isWaiting && !isBug) || (isWaiting && i === 0 && !isBug);
    let lowConf = stop.confidence==='fuzzy'||stop.confidence==='geocoded';
    let warnHtml = '';
    if(stop.substitute)warnHtml='<br><span style="color:#a855f7;font-size:10px;">🔀 náhradní</span>';
    else if(stop.approx||lowConf)warnHtml='<br><span style="color:#f59e0b;font-size:10px;">⚠️ přibl.</span>';
    
    let icon;
    let isTrStop = Boolean(bus && isTrainVehicle(bus));
    let br = isTrStop ? '4px' : '50%';
    if(isFinal){
      let fc=isFinished?'#a855f7':futColor;
      icon=L.divIcon({className:'',iconSize:[24,24],iconAnchor:[12,12],html:'<div style="width:22px;height:22px;background:'+fc+';border:3px solid #fff;border-radius:4px;display:flex;align-items:center;justify-content:center;font-size:13px;box-shadow:0 0 12px '+fc+',0 2px 8px rgba(0,0,0,.8);">🏁</div>'});
    } else if(isNext){
      icon=L.divIcon({className:'',iconSize:[22,22],iconAnchor:[11,11],html:'<div style="width:18px;height:18px;border-radius:'+br+';background:'+futColor+';border:3px solid #fff;box-shadow:0 0 14px '+futColor+',0 2px 6px rgba(0,0,0,.6);animation:routePulse 1.32s ease-in-out infinite;"></div>'});
    } else if(isBusPos){
      icon=L.divIcon({className:'',iconSize:[16,16],iconAnchor:[8,8],html:'<div style="width:12px;height:12px;border-radius:'+br+';background:#fff;border:3px solid '+futColor+';box-shadow:0 0 10px '+futColor+',0 2px 6px rgba(0,0,0,.5);"></div>'});
    } else if(isPast || isFinished){
      let w = isFinished ? 11 : 9;
      let bg = isFinished ? '#d8b4fe' : '#cbd5e1';
      let brd = isFinished ? '#9333ea' : '#64748b';
      icon=L.divIcon({className:'',iconSize:[w+3,w+3],iconAnchor:[(w+3)/2,(w+3)/2],html:'<div style="width:'+w+'px;height:'+w+'px;border-radius:'+br+';background:'+bg+';border:1.5px solid '+brd+';opacity:1;"></div>'});
    } else {
      let bd=lowConf?'2px dashed #f59e0b':'2px solid rgba(255,255,255,0.9)';
      icon=L.divIcon({className:'',iconSize:[14,14],iconAnchor:[7,7],html:'<div style="width:10px;height:10px;border-radius:'+br+';background:'+futColor+';border:'+bd+';box-shadow:0 0 6px '+futColor+',0 1px 4px rgba(0,0,0,.5);"></div>'});
    }
    
    let zIdx = isFinal?300:isNext?250:isBusPos?200:isPast?-200:-50;
    let m=L.marker([stop.lat,stop.lng],{icon,zIndexOffset:zIdx});
    let timeStr=stop.time?' / <b>'+stop.time+'</b>':'';
    let typeLabel='';
    if (isWaiting && i === 0) typeLabel = ' — ⏳ <b>Počáteční zastávka</b>';
    else typeLabel = isFinal?' — 🏁 <b>Konečná</b>':isNext?' ← <b>Následující zastávka</b>':isBusPos?(isAtStop?' ← <b>Aktuální zastávka</b>':' ← <b>Poslední potvrzená zastávka</b>'):'';
    let emj = isTrStop ? '🚂' : '🚏';
    m.bindTooltip('<span style="font-size:12px;">'+emj+' '+stopDisplayName(stop)+'</span>'+timeStr+typeLabel+warnHtml,{direction:'top',className:'dark-popup'});

    routeLayer.addLayer(m);
  });
  let found=data.stops.filter(s=>s.lat).length;
  let uncertain=data.stops.filter(s=>s.lat&&(s.confidence==='fuzzy'||s.confidence==='geocoded')).length;
  let missing=data.stops.filter(s=>!s.lat);
  missing.forEach(s=>{appLog('Zastávka nenalezena: "'+s.name+'" přidej v NT','warn');logMissingStop(s.name);fetch('/api/admin/report_missing_stop',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({stop_name:s.name,bus_id:busId})}).catch(()=>{});});
  if(IS_ADMIN){data.stops.filter(s=>s.lat&&(s.confidence==='fuzzy'||s.confidence==='geocoded')&&!s.substitute).forEach(s=>logApproxStop(s.name,s.lat,s.lng,s.confidence, s.mode || 'bus'));}
  appLog('Trasa '+busId+': '+found+'/'+data.stops.length+' (nejisté:'+uncertain+' chybí:'+missing.length+')','info');
  let label='🗺️ Zavřít trasu ('+found+'/'+data.stops.length+' zast.)'+(uncertain?' ⚠️'+uncertain:'')+(missing.length?' ❓'+missing.length:'');
  if(btn){btn.textContent=label;btn.style.background='#1e40af';}
  let crb=document.getElementById('close-route-btn');if(crb)crb.style.display='block';
  if(IS_ADMIN) {
    if(!data.route_key && pts.length > 0 && bus && bus.line) {
      data.route_key = bus.line + '_' + pts[0].name + '_' + pts[pts.length-1].name;
    }
    let erb = document.getElementById('edit-route-btn');
    if(erb) erb.style.display = 'block';
  }
}




// === LINKA EDITOR ===
let leLayer=null,leStops=[],leLineName='',leAddActive=false;
function leInit(){if(!leLayer)leLayer=L.layerGroup().addTo(map);}
function lineEditorOff(){if(leLayer)leLayer.clearLayers();leAddActive=false;document.body.classList.remove('nt-add-active');let b=document.getElementById('le-add-btn');if(b){b.style.background='#334155';b.style.color='#a855f7';}}
function toggleLineEditor(){leInit();let p=document.getElementById('line-editor-panel');if(!p)return;p.style.display=p.style.display==='block'?'none':'block';if(p.style.display==='none')lineEditorOff();}
async function leLoadLine(){
  leInit();leLayer.clearLayers();leStops=[];
  let inp=document.getElementById('le-line-inp');
  let line=(inp&&inp.value||'').trim();if(!line)return;
  leLineName=line;
  let st=document.getElementById('le-status');if(st)st.textContent='Načítám…';
  try{
    let r=await fetch('/api/admin/line_stops?line='+encodeURIComponent(line));
    let data=await r.json();
    if(data.status!=='success'){if(st)st.textContent=data.message||'Chyba';return;}
    leStops=data.stops.map((s,i)=>({...s,_idx:i,_moved:false}));
    if(st)st.textContent=leStops.length+' zastávek pro '+line;
    leRender();
  }catch(e){if(st)st.textContent='Chyba: '+e;}
}
function leRender(){
  leLayer.clearLayers();
  let listEl=document.getElementById('le-stops');if(listEl)listEl.innerHTML='';
  if(leStops.length>=2){
    let coords=leStops.map(s=>[s.lat,s.lng]);
    leLayer.addLayer(L.polyline(coords,{color:'#a855f7',weight:6,opacity:0.85,dashArray:'8,4',lineCap:'round',lineJoin:'round'}));
  }
  leStops.forEach((s,i)=>{
    let col=s._moved?'#f59e0b':'#a855f7';
    let ic=L.divIcon({className:'',iconSize:[18,18],iconAnchor:[9,9],html:'<div style="width:16px;height:16px;border-radius:50%;background:'+col+';border:2px solid white;box-shadow:0 0 8px '+col+';display:flex;align-items:center;justify-content:center;font-size:9px;color:white;font-weight:bold;cursor:grab;">'+(i+1)+'</div>'});
    let m=L.marker([s.lat,s.lng],{icon:ic,draggable:true,zIndexOffset:600});
    m.bindTooltip('<b>'+(s.display_name||s.name)+'</b>',{direction:'top',className:'dark-popup'});
    m.on('dragend',()=>{let pos=m.getLatLng();leStops[i].lat=pos.lat;leStops[i].lng=pos.lng;leStops[i]._moved=true;leRender();});
    leLayer.addLayer(m);
    if(listEl){
      let div=document.createElement('div');
      div.style.cssText='display:flex;align-items:center;gap:6px;padding:4px 2px;border-bottom:1px solid #1e293b;font-size:11px;cursor:pointer;border-radius:4px;';
      div.innerHTML='<span style="color:#64748b;width:18px;text-align:right;">'+(i+1)+'</span><span style="flex:1;color:'+(s._moved?'#f59e0b':'#cbd5e1')+';">'+(s.display_name||s.name)+'</span><button style="background:#3f0000;color:#fca5a5;border:none;border-radius:3px;padding:1px 5px;font-size:10px;cursor:pointer;">✕</button>';
      div.querySelector('button').onclick=e=>{e.stopPropagation();leStops.splice(i,1);leRender();};
      div.onclick=()=>map.setView([s.lat,s.lng],17);
      listEl.appendChild(div);
    }
  });
}
function leAddMode(){
  leAddActive=!leAddActive;
  let btn=document.getElementById('le-add-btn');
  if(leAddActive){document.body.classList.add('nt-add-active');if(btn){btn.style.background='#a855f7';btn.style.color='#fff';}showAdminToast('Klikni na mapu pro přidání zastávky',true);}
  else{document.body.classList.remove('nt-add-active');if(btn){btn.style.background='#334155';btn.style.color='#a855f7';}}
}
async function leSave(){
  if(!leStops.length||!leLineName){showAdminToast('Načti nejprve linku',false);return;}
  let moved=leStops.filter(s=>s._moved);
  if(!moved.length){showAdminToast('Žádné změny k uložení',false);return;}
  let ok=0;
  for(let s of moved){
    try{let res=await fetch('/api/admin/save_stop_override',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:s.name,lat:s.lat,lng:s.lng})});let rd=await res.json();if(rd.status==='success')ok++;}catch(e){}
  }
  showAdminToast('Uloženo '+ok+'/'+moved.length+' bodů',true);
  leStops.forEach(s=>s._moved=false);leRender();
}

// === NT (Nastaveni tras) - rucni kalibrace poloh zastavek ===
let ntMode=false,ntMoveTimer=null,currentNtEdit=null,ntAddMode=false,ntAddName='';
function stopDisplayName(s){
  // Zobrazovany nazev ma prednost pred systemovym (pouzitym jen pro vyhledavani v JŘ)
  return (s.display_name&&s.display_name.trim())?s.display_name.trim():s.name;
}
function ntDotIcon(cls){return L.divIcon({className:'',html:`<div class="nt-dot ${cls}"></div>`,iconSize:[14,14],iconAnchor:[7,7]});}
function ntDotClass(s){
  let base=s.manual?'nt-dot-manual':(s.flagged?'nt-dot-flagged':'nt-dot-normal');
  let train=s.mode==='train'?' nt-dot-train':'';
  let extra=s.substitute?' nt-dot-substitute':(s.approx?' nt-dot-approx':'');
  return base+train+extra;
}
function ntLabel(s){
  let dn=s.display_name?`<br><span style="color:#38bdf8;">📛 ${s.display_name}</span>`:'';
  let parts=[];
  if(s.manual)parts.push('✅ ručně opraveno');else if(s.flagged)parts.push('⚠️ nejisté');
  if(s.substitute)parts.push('🔀 náhradní');else if(s.approx)parts.push('⚠️ přibl.');
  if(s.lines&&s.lines.length)parts.push('Linky: '+s.lines.join(', '));
  return dn+(parts.length?'<br>'+parts.join(' · '):'');
}
function toggleNT(){
  ntMode=!ntMode;
  let btn=document.getElementById('nt-toggle-btn');
  if(ntMode){btn.style.background='#f59e0b';btn.style.color='#0f172a';showAdminToast('🛠️ NT zapnut – táhni body, klikni pro editaci',true);loadNTStops();}
  else{btn.style.background='transparent';btn.style.color='#f59e0b';ntLayer.clearLayers();document.getElementById('nt-edit-pop').style.display='none';cancelNtAdd();}
}
async function loadNTStops(){
  if(!ntMode)return;
  let b=map.getBounds();
  try{
    let r=await fetch(`/api/admin/route_stops?south=${b.getSouth()}&west=${b.getWest()}&north=${b.getNorth()}&east=${b.getEast()}`);
    let data=await r.json();
    if(!ntMode)return;
    ntLayer.clearLayers();
    if(data.status!=='success'){showAdminToast(data.message||'Chyba načítání',false);return;}
    data.stops.forEach(s=>{
      let m=L.marker([s.lat,s.lng],{icon:ntDotIcon(ntDotClass(s)),draggable:true,zIndexOffset:500});
      m.bindTooltip(`<b>${s.mode==='train'?'🚂':'🚏'} ${s.name}</b>${ntLabel(s)}`,{direction:'top',className:'dark-popup'});
      m.on('click',()=>openNtEdit(s,m));
      m.on('dragend',async()=>{
        let pos=m.getLatLng();m.setIcon(ntDotIcon('nt-dot-saving'));
        let res=await fetch('/api/admin/save_stop_override',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:s.name,lat:pos.lat,lng:pos.lng})});
        let rd=await res.json();
        if(rd.status==='success'){s.manual=true;m.setIcon(ntDotIcon(ntDotClass(s)));m.setTooltipContent(`<b>${s.mode==='train'?'🚂':'🚏'} ${s.name}</b>${ntLabel(s)}`);showAdminToast(`💾 ${s.name}`,true);}
        else{showAdminToast('Chyba: '+(rd.message||'?'),false);}
      });
      ntLayer.addLayer(m);
    });
  }catch(e){appLog('NT načítání selhalo: '+e,'error');}
}
function renderNtLineChips(lines){
  let wrap=document.getElementById('ntp-lines-chips');
  if(!wrap)return;
  wrap.innerHTML='';
  (lines||[]).forEach(l=>{
    let chip=document.createElement('span');
    chip.style.cssText='background:#334155;color:#cbd5e1;padding:2px 6px 2px 8px;border-radius:10px;font-size:11px;font-weight:bold;display:inline-flex;align-items:center;gap:4px;';
    chip.innerHTML=`${l}<button onclick="removeNtLine('${l}')" style="background:none;border:none;color:#ef4444;cursor:pointer;font-size:13px;padding:0;line-height:1;">×</button>`;
    wrap.appendChild(chip);
  });
  if(!lines||!lines.length)wrap.innerHTML='<span style="color:#475469;font-size:10px;">Žádné linky (použije se GTFS)</span>';
}
async function addLineToNtStop(){
  if(!currentNtEdit)return;
  let inp=document.getElementById('ntp-line-add');
  let line=(inp.value||'').trim();
  if(!line){showAdminToast('Zadej číslo linky',false);return;}
  inp.value='';
  let {stop:s}=currentNtEdit;
  try{
    let res=await fetch('/api/admin/assign_line_to_stop',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({stop_name:s.name,line,remove:false,mode:s.mode})});
    let rd=await res.json();
    if(rd.status==='success'){
      s.lines=rd.lines;
      renderNtLineChips(s.lines);
      showAdminToast(`✅ Linka ${line} přidána`,true);
    }else showAdminToast('Chyba: '+(rd.message||'?'),false);
  }catch(e){showAdminToast('Chyba spojení',false);}
}
async function removeNtLine(line){
  if(!currentNtEdit)return;
  let {stop:s}=currentNtEdit;
  try{
    let res=await fetch('/api/admin/assign_line_to_stop',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({stop_name:s.name,line,remove:true,mode:s.mode})});
    let rd=await res.json();
    if(rd.status==='success'){s.lines=rd.lines;renderNtLineChips(s.lines);showAdminToast(`Linka ${line} odebrána`,true);}
    else showAdminToast('Chyba: '+(rd.message||'?'),false);
  }catch(e){showAdminToast('Chyba spojení',false);}
}
function openNtEdit(s,m){
  currentNtEdit={stop:s,marker:m};
  let icon=s.mode==='train'?'🚂':'🚏';
  let modeEl=document.getElementById('ntp-mode-icon');if(modeEl)modeEl.textContent=icon;
  document.getElementById('ntp-name').textContent=s.name;
  document.getElementById('ntp-dispname').value=s.display_name||'';
  let ms=document.getElementById('ntp-mode-select');
  if(ms)ms.value=s.mode||'bus';
  document.getElementById('ntp-approx').checked=!!s.approx;
  document.getElementById('ntp-substitute').checked=!!s.substitute;
  let nf=document.getElementById('ntp-notfound');if(nf)nf.checked=!!s.notfound;
  renderNtLineChips(s.lines);
  document.getElementById('nt-edit-pop').style.display='block';
}
async function saveNtFlags(){
  if(!currentNtEdit)return;
  let {stop:s,marker:m}=currentNtEdit;
  let pos=m.getLatLng();
  let approx=document.getElementById('ntp-approx').checked;
  let substitute=document.getElementById('ntp-substitute').checked;
  let notfound=!!(document.getElementById('ntp-notfound')||{}).checked;
  let display_name=document.getElementById('ntp-dispname').value.trim();
  let ms=document.getElementById('ntp-mode-select');
  let mode=ms?ms.value:'bus';
  // Linky jsou uloženy průběžně přes addLineToNtStop/removeNtLine
  // saveNtFlags uloží jen zbývající metadata (approx/substitute/display_name)
  try{
    let res=await fetch('/api/admin/save_stop_override',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({name:s.name,lat:pos.lat,lng:pos.lng,approx,substitute,notfound,display_name,mode,custom_lines:s.lines||null})});
    let rd=await res.json();
    if(rd.status==='success'){
      Object.assign(s,{approx,substitute,display_name,mode,manual:true});
      m.setIcon(ntDotIcon(ntDotClass(s)));
      let icon=s.mode==='train'?'🚂':'🚏';
      m.setTooltipContent(`<b>${icon} ${s.name}</b>${ntLabel(s)}`);
      showAdminToast(`💾 Uloženo: ${s.name}`,true);
      document.getElementById('nt-edit-pop').style.display='none';
    }else showAdminToast('Chyba: '+(rd.message||'?'),false);
  }catch(e){showAdminToast('Chyba spojení',false);}
}
async function deleteNtStop(){
  if(!currentNtEdit)return;
  let {stop:s}=currentNtEdit;
  if(!confirm(`Odebrat zastávku "${s.name}"? Vrátí se na automatickou GTFS polohu.`))return;
  try{
    let res=await fetch('/api/admin/delete_stop_override',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:s.name, mode:s.mode})});
    let rd=await res.json();
    if(rd.status==='success'){showAdminToast(`🗑️ Odebráno: ${s.name}`,true);document.getElementById('nt-edit-pop').style.display='none';loadNTStops();}
    else showAdminToast('Chyba: '+(rd.message||'?'),false);
  }catch(e){showAdminToast('Chyba spojení',false);}
}
// NT add mode: + button -> enter name in topbar -> click on map -> saves
// NT add mode: klik + -> kříž -> klik mapu -> prompt pro název -> uloží
let ntPendingPrefill='';
function startNtAdd(prefillName){
  ntAddMode=true;
  ntPendingPrefill=prefillName||'';
  document.body.classList.add('nt-add-active');
  let btn=document.getElementById('nt-add-btn');
  if(btn){btn.style.background='#10b981';btn.style.color='#0f172a';}
  showAdminToast('🚏 Klikni na mapu kde zastávka leží',true);
}
function cancelNtAdd(){
  ntAddMode=false;
  ntPendingPrefill='';
  document.body.classList.remove('nt-add-active');
  let btn=document.getElementById('nt-add-btn');
  if(btn){btn.style.background='transparent';btn.style.color='#10b981';}
}
async function _doAddStop(lat,lng,name){
  if(!name||!name.trim())return;
  name=name.trim();
  let mode=prompt('Zadej mód zastávky (bus / train / mixed):','bus');
  if(!mode)mode='bus';
  try{
    let res=await fetch('/api/admin/save_stop_override',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({name,lat,lng,mode})});
    let rd=await res.json();
    if(rd.status==='success'){
      showAdminToast(`✅ Přidána: ${name}`,true);
      appLog(`Přidána zastávka: "${name}" @ ${lat.toFixed(5)},${lng.toFixed(5)}`,'ok');
      delete logMissingStops[name];
      if(logCurrentTab==='missing')renderMissingLog();
      if(!ntMode)toggleNT();else loadNTStops();
      // Po přidání zastávky automaticky obnov aktivní trasu
      setTimeout(refreshActiveRoute, 400);
    }else showAdminToast('Chyba: '+(rd.message||'?'),false);
  }catch(e){showAdminToast('Chyba spojení',false);}
}
map.on('click',async(e)=>{
  if(leAddActive){let name=prompt('Název zastávky:','');if(name&&name.trim()){leStops.push({name:name.trim(),display_name:'',lat:e.latlng.lat,lng:e.latlng.lng,lines:[leLineName],_moved:true,_idx:leStops.length});leRender();let st=document.getElementById('le-status');if(st)st.textContent=leStops.length+' zastávek';}return;}
  if(!ntAddMode)return;
  let prefill=ntPendingPrefill;
  cancelNtAdd();
  if(prefill){
    // Volano z logu "Chybí" - název z JŘ, žádný prompt, rovnou ulož
    await _saveMissingFix(prefill, e.latlng.lat, e.latlng.lng, null);
  } else {
    // Volano z tlačítka + - zeptej se na název
    let name=prompt('Název nové zastávky:','');
    if(!name||!name.trim())return;
    await _doAddStop(e.latlng.lat,e.latlng.lng,name.trim());
  }
});
map.on('moveend',()=>{
  if(!ntMode)return;
  clearTimeout(ntMoveTimer);ntMoveTimer=setTimeout(loadNTStops,400);
});

// === Zobrazit linky na mapě ===
let linesOverlayLayer=L.layerGroup().addTo(map);
let lineEditorLayer=linesOverlayLayer; // backward compat alias
let _lineColors={};
let _lineColorOrder=[];
// Paleta: první vždy červená, zbytek rotuje přes bezpečné barvy (žádná zelená/žlutozelená)
const _LINE_PALETTE=['#ef4444','#a855f7','#f97316','#38bdf8','#e879f9','#fb923c','#818cf8','#c084fc','#f43f5e','#0ea5e9','#c026d3','#7c3aed'];

let _lastSettingsCloseTime = 0;

function closeSettingsPanel(e) {
  if (e && e.stopPropagation) e.stopPropagation();
  _lastSettingsCloseTime = Date.now();
  let p = document.getElementById('settings-panel');
  let ov = document.getElementById('settings-overlay');
  let b = document.getElementById('settings-toggle-btn');
  if(p) p.style.display = 'none';
  if(ov) ov.style.display = 'none';
  if(b) {
    b.classList.remove('is-open');
    b.classList.remove('st-expanded');
  }
}
function toggleSettingsPanel(e) {
  if (e && e.stopPropagation) e.stopPropagation();
  if (e && e.preventDefault) e.preventDefault();
  if (Date.now() - _lastSettingsCloseTime < 250) return;

  let p = document.getElementById('settings-panel');
  let ov = document.getElementById('settings-overlay');
  let b = document.getElementById('settings-toggle-btn');
  if(!p) return;
  let isOpen = p.style.display !== 'none' && p.style.display !== '';
  if(isOpen) {
    closeSettingsPanel(e);
  } else {
    p.style.display = 'block';
    if(ov) ov.style.display = 'block';
    if(b) {
      b.classList.add('is-open');
    }
    setTimeout(()=>{ try{ p.scrollTop=0; }catch(err){} },50);
  }
}
function toggleLowGraphics(enabled) {
  if (typeof setGraphicsLevel === 'function') {
    setGraphicsLevel(enabled ? 1 : 2);
  } else {
    localStorage.setItem('low_graphics_mode', enabled ? '1' : '0');
    document.body.classList.toggle('low-graphics', !!enabled);
  }
}
document.addEventListener('DOMContentLoaded', () => {
  let gLvl = localStorage.getItem('graphics_level');
  let lgm = gLvl !== null ? (parseInt(gLvl, 10) === 1) : (localStorage.getItem('low_graphics_mode') === '1');
  let cb = document.getElementById('settings-low-graphics');
  if(cb) cb.checked = lgm;
  if(lgm && gLvl === null && typeof setGraphicsLevel === 'function') setGraphicsLevel(1, true);
});
function _lineColor(line){
  if(!_lineColors[line]){
    if(_lineColorOrder.length===0){
      _lineColors[line]=_LINE_PALETTE[0]; // první linka vždy červená
    } else {
      // Přiřaď deterministicky ale vyhni se zeleným/žlutým odstínům
      let idx=(_lineColorOrder.length % (_LINE_PALETTE.length-1))+1;
      _lineColors[line]=_LINE_PALETTE[idx];
    }
    _lineColorOrder.push(line);
  }
  return _lineColors[line];
}
function _resetLineColors(){_lineColors={};_lineColorOrder=[];}
function toggleLinesPanel(){
  let pan=document.getElementById('lines-overlay-panel');
  if(!pan)return;
  pan.style.display=(pan.style.display==='block'?'none':'block');
}
async function loadLinesOverlay(){
  let q=(document.getElementById('lines-filter-inp')||{}).value||'';
  let status=document.getElementById('lines-status');
  let legend=document.getElementById('lines-legend');
  if(status)status.textContent='Načítám...';
  if(legend)legend.innerHTML='';
  linesOverlayLayer.clearLayers();
  _linePolylines={}; _legendRows={}; _activeLine=null;
  _resetLineColors();
  try{
    let url='/api/lines_map'+(q.trim()?'?q='+encodeURIComponent(q.trim()):'');
    let r=await fetch(url);
    let data=await r.json();
    if(data.status!=='success'){if(status)status.textContent=data.message||'Chyba';return;}
    let lines=data.lines;
    let lineNamesMap=data.line_names || {};
    let lineNames=Object.keys(lines).sort();
    if(status)status.textContent=lineNames.length+' linek (Plzeňský kraj)';
    if(legend)legend.innerHTML='';
    lineNames.forEach(l=>{
      let col=_lineColor(l);
      let stops=lines[l];
      if(stops.length<2)return;
      let displayName = lineNamesMap[l] || l;
      // Linie
      let coords=stops.map(s=>[s.lat,s.lng]);
      let glowL=L.polyline(coords,{color:col,weight:18,opacity:0.12,lineCap:'round',lineJoin:'round'});
      linesOverlayLayer.addLayer(glowL);
      let poly=L.polyline(coords,{color:col,weight:7,opacity:0.85,lineCap:'round',lineJoin:'round'});
      poly.bindTooltip(`<b>${displayName}</b><br>${stops.length} zastávek`,{sticky:true,className:'dark-popup'});
      linesOverlayLayer.addLayer(poly);
      _linePolylines[l]=poly;
      // Bod první a poslední zastávky
      [[stops[0],'▶'],[stops[stops.length-1],'■']].forEach(([s,sym])=>{
        let ic=L.divIcon({className:'',iconSize:[14,14],iconAnchor:[7,7],
          html:`<div style="width:12px;height:12px;background:${col};border:2px solid white;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:7px;color:white;">${sym}</div>`});
        linesOverlayLayer.addLayer(L.marker([s.lat,s.lng],{icon:ic,zIndexOffset:-10}));
      });
      // Legenda
      if(legend){
        let row=document.createElement('div');
        row.style.cssText='display:flex;align-items:center;gap:6px;padding:2px 0;font-size:11px;cursor:pointer;';
        row.innerHTML=`<div style="width:22px;height:4px;background:${col};border-radius:2px;flex-shrink:0;"></div><span style="color:#cbd5e1;">${displayName}</span><span style="color:#64748b;font-size:10px;">(${stops.length} zast.)</span>`;
        row.onclick=()=>_highlightLine(l);
        legend.appendChild(row);
        _legendRows[l]=row;
      }
    });
  }catch(e){if(status)status.textContent='Chyba: '+e;appLog('Linky: '+e,'error');}
}
let _activeLine=null;
let _linePolylines={};
let _legendRows={};
function _highlightLine(l){
  if(_activeLine&&_linePolylines[_activeLine]){
    _linePolylines[_activeLine].setStyle({weight:7,opacity:0.85});
    if(_legendRows[_activeLine]){_legendRows[_activeLine].style.background='';_legendRows[_activeLine].style.borderLeft='';}
  }
  if(_activeLine===l){_activeLine=null;return;}
  _activeLine=l;
  let poly=_linePolylines[l];
  if(!poly)return;
  poly.setStyle({weight:10,opacity:1.0});
  poly.bringToFront();
  let col=_lineColor(l);
  map.fitBounds(poly.getBounds(),{padding:[30,30]});
  if(_legendRows[l]){_legendRows[l].style.background='rgba(56,189,248,0.12)';_legendRows[l].style.borderLeft='3px solid '+col;}
}
function clearLinesOverlay(){
  linesOverlayLayer.clearLayers();
  let status=document.getElementById('lines-status');
  let legend=document.getElementById('lines-legend');
  if(status)status.textContent='';
  if(legend)legend.innerHTML='';
}
// Backward compat - loadLineStops still works if called elsewhere
function loadLineStops(){loadLinesOverlay();}

// === Veřejné "Zobrazit zastávky" + stop info popup ===
let pubStopsMode=false;
let pubMoveTimer=null;

function showStopInfo(s){
  let icon=s.mode==='train'?'🚂':'🚏';
  document.getElementById('sip-mode-icon').textContent=icon;
  document.getElementById('sip-name-txt').textContent=stopDisplayName(s);
  let dn=document.getElementById('sip-dispname');
  dn.textContent=(s.display_name&&s.display_name.trim())?`Systémový název: ${s.name}`:'';
  let modeEl=document.getElementById('sip-mode');
  modeEl.textContent=s.mode==='train'?'🚂 Vlaková zastávka':s.mode==='bus'?'🚌 Autobusová zastávka':s.mode==='mixed'?'🚌🚂 Bus + vlak':'';
  let linesEl=document.getElementById('sip-lines-wrap');
  linesEl.innerHTML='';
  if(s.lines&&s.lines.length){
    s.lines.forEach(l=>{
      let sp=document.createElement('span');sp.className='sip-line';sp.textContent=l;linesEl.appendChild(sp);
    });
  }else{
    linesEl.innerHTML='<span style="color:#64748b;font-size:11px;">Linky nejsou k dispozici</span>';
  }
  let noteEl=document.getElementById('sip-note');
  noteEl.textContent=s.substitute?'🔀 Náhradní zastávka':s.approx?'⚠️ Přibližná poloha':'';
  
  let depsHtml = '';
  if (window.lastArr && window.lastArr.length) {
    let deps = window.lastArr.filter(b => b.next_stop && stopDisplayName({name: b.next_stop, display_name: ''}) === stopDisplayName({name: s.name, display_name: ''}));
    deps = deps.slice(0, 5);
    if (deps.length > 0) {
      depsHtml = '<div style="margin:10px 0;"><div style="font-size:11px;color:#94a3b8;margin-bottom:4px;">Spoje na cestě sem (odhad dle polohy):</div>';
      deps.forEach(b => {
        let dv = parseInt(b.delay) || 0;
        let dTxt = dv >= 5 ? `<span style="color:#ef4444;">+${dv} min</span>` : (dv > 0 ? `<span style="color:#10b981;">+${dv} min</span>` : (dv < 0 ? `<span style="color:#60a5fa;">${Math.abs(dv)} min napřed</span>` : `<span style="color:#10b981;">Včas</span>`));
        let prev = b.last_stop ? `z ${b.last_stop}` : '';
        depsHtml += `<div style="display:flex;justify-content:space-between;background:rgba(15,23,42,0.5);padding:4px 8px;border-radius:4px;margin-bottom:2px;font-size:12px;">
           <span style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:140px;"><b>L${b.line||'?'}</b> ${prev}</span>
           <span>${dTxt}</span>
        </div>`;
      });
      depsHtml += '</div>';
    } else {
      depsHtml = '<div style="color:#64748b;font-size:12px;margin:8px 0;text-align:center;">Žádné aktivní spoje na mapě na cestě sem</div>';
    }
  }
  
  let depsContainer = document.getElementById('sip-live-deps');
  if(!depsContainer) {
    depsContainer = document.createElement('div');
    depsContainer.id = 'sip-live-deps';
    noteEl.parentNode.insertBefore(depsContainer, noteEl.nextSibling);
  }
  depsContainer.innerHTML = depsHtml;

  let idosBtn=document.getElementById('sip-idos-btn');
  if(idosBtn){
    // Rozlišení IDOS URL podle typu zastávky: bus, vlak, nebo smíšená
    let btnIcon, btnText, idosSection;
    if(s.mode === 'train') {
      btnIcon = '🚂'; btnText = ' Odjezdy vlaků'; idosSection = 'vlaky';
    } else if(s.mode === 'mixed') {
      btnIcon = '🚌🚂'; btnText = ' Odjezdy (Bus + Vlak)'; idosSection = 'vlakyautobusymhdvse';
    } else {
      btnIcon = '🚌'; btnText = ' Odjezdy autobusů'; idosSection = 'autobusy';
    }
    idosBtn.textContent = btnIcon + btnText;
    idosBtn.onclick = function() {
      // Použít systémový název (s.name) pro správné vyhledávání v IDOS
      // — display_name je jen pro zobrazení na mapě, v JŘ je evidován systémový
      let searchName = s.name;
      let url = `https://idos.idnes.cz/${idosSection}/odjezdy/vysledky/?f=${encodeURIComponent(searchName)}`;
      document.getElementById('idos-iframe').src = url;
      let modalHeader = document.querySelector('#idos-modal-box span');
      if (modalHeader) modalHeader.textContent = btnIcon + btnText;
      document.getElementById('idos-modal').style.display = 'flex';
      document.getElementById('stop-info-pop').style.display = 'none';
    };
  }
  
  document.getElementById('stop-info-pop').style.display='block';
}

function pubStopIcon(s){
  // Čtverec = vlak, kruh = autobus (i zastávky kopírují tvar markerů vozidel)
  let isTrain=s.mode==='train';
  let isMixed=s.mode==='mixed';
  let base=s.substitute?'pub-dot-substitute':s.approx?'pub-dot-approx':'';
  let trainCls=(isTrain||isMixed)?' pub-dot-train':'';
  let size=isTrain?12:10;
  // Přidej rozlišovací tooltip prefix
  return L.divIcon({className:'',html:`<div class="pub-dot ${base}${trainCls}" style="width:${size}px;height:${size}px;" title="${isTrain?'Vlak':isMixed?'Bus+Vlak':'Bus'}"></div>`,iconSize:[size,size],iconAnchor:[size>>1,size>>1]});
}

async function loadPubStops(){
  if(!pubStopsMode)return;
  let b=map.getBounds();
  let url=`/api/stops_in_view?south=${b.getSouth()}&west=${b.getWest()}&north=${b.getNorth()}&east=${b.getEast()}`;
  try{
    let r=await fetch(url);let data=await r.json();
    if(!pubStopsMode)return;
    pubStopsLayer.clearLayers();
    if(data.status!=='success'){showAdminToast(data.message||'Přibliž mapu pro zobrazení zastávek',false);return;}
    data.stops.forEach(s=>{
      let m=L.marker([s.lat,s.lng],{icon:pubStopIcon(s),zIndexOffset:-50});
      let note=s.substitute?'<br><span style="color:#a855f7;">🔀 náhradní</span>':s.approx?'<br><span style="color:#f59e0b;">⚠️ přibl.</span>':'';
      m.bindTooltip(`<b>${s.mode==='train'?'🚂':'🚏'} ${stopDisplayName(s)}</b>${note}`,{direction:'top',className:'dark-popup'});
      m.on('click',()=>showStopInfo(s));
      pubStopsLayer.addLayer(m);
    });
    appLog(`Zastávky načteny: ${data.stops.length} ve výřezu`,'info');
  }catch(e){console.error('Stops load:',e);appLog('Chyba načítání zastávek: '+e,'error');}
}
function togglePubStops(){
  pubStopsMode=!pubStopsMode;
  let btn=document.getElementById('pub-stops-btn');
  if(pubStopsMode){
    btn.classList.add('active');
    loadPubStops();
  }else{
    btn.classList.remove('active');
    pubStopsLayer.clearLayers();
    document.getElementById('stop-info-pop').style.display='none';
  }
}
map.on('moveend',()=>{
  if(!pubStopsMode)return;
  clearTimeout(pubMoveTimer);
  pubMoveTimer=setTimeout(loadPubStops,400);
});

// === SPZ SEARCH ===
function spzSearch(val){
  let box=document.getElementById('spz-results');val=val.trim().toUpperCase();
  if(val.length<2){box.innerHTML='';return;}
  let matches=lastArr.filter(b=>_isRealSpz(b.spz)&&b.spz.toUpperCase().includes(val));
  if(matches.length===0){box.innerHTML='<div style="padding:10px;color:#64748b;font-size:12px;text-align:center;">Zadne vysledky</div>';return;}
  const cM={'bg-green':'#10b981','bg-red':'#ef4444','bg-blue':'#3b82f6','bg-darkblue':'#1e3a8a','bg-gray':'#64748b','bg-purple':'#a855f7','bg-orange':'#f59e0b','bg-yellow':'#facc15','bg-bug':'#374151','bg-lastpos':'#f472b6'};
  box.innerHTML=matches.slice(0,8).map(b=>`<div class="sr-item" onclick="zoomToSpz(${b.lat},${b.lng},'${b.id}')"><div style="width:10px;height:10px;border-radius:50%;background:${cM[b.color_class]||'#64748b'};flex-shrink:0;"></div><div><strong style="color:#f59e0b;">${b.spz}</strong><span style="color:#94a3b8;margin-left:5px;">L${b.line||'?'}</span><br><span style="color:#64748b;font-size:10px;">${b.status||''}</span></div></div>`).join('');
}
function zoomToSpz(lat,lng,busId){
  document.getElementById('spz-results').innerHTML='';document.getElementById('spz-search-inp').value='';
  map.setView([lat,lng],16);setTimeout(()=>{ml.eachLayer(l=>{if(l._busId===busId)l.openPopup();});},200);
}

// === MAIN FETCH ===
async function fetchBuses(){
  if (fetchBuses._inflight) return;
  if (window.adminFreezeMode) return;
  fetchBuses._inflight = true;
  try{
    let r=await fetch('/api/live_buses?t=' + Date.now(), { cache: 'no-store' }),data=await r.json();
    if(data.server_time)document.getElementById('systemTimeClock').innerText=data.server_time;
    if(typeof data.worker_uptime_seconds==='number')checkSW(data.worker_uptime_seconds);
    if(data.status!=='success')return;
    lastArr=data.buses;
    // Vytvořit Map pro rychlé vyhledávání vlaku/vozu podle ID
    if (!window.busDataById) window.busDataById = new Map();
    window.busDataById.clear();
    for (let b of data.buses) {
      if (b && b.id) window.busDataById.set(b.id, b);
    }
    if(followId){
      let fb=data.buses.find(b=>b.id===followId);
      if(fb&&fb.lat){
        // Pohyb kamery jen kdyz je aktivní ŠPENDLÍK - jinak jen updatuj HUD
        if(pinMode)map.setView([fb.lat,fb.lng]);
        if(!hudMin)updateHud(fb);else document.getElementById('hm-line').textContent='L'+(fb.line||'?');
      } else document.getElementById('h-status').textContent='Ztráta signálu';
    }
    saveAdminInputs();

    // Ochrana pred ztratou fokusu pri psani v popupu
    let isTyping = false;
    let ae = document.activeElement;
    if (ae && (ae.tagName === 'INPUT' || ae.tagName === 'SELECT') && ae.closest('.leaflet-popup')) {
        isTyping = true;
    }

    if (!window.busMarkersMap) window.busMarkersMap = new Map();
    let currentBusIds = new Set();
    isRefreshing=true;

    function cleanStatusText(status) {
      if (!status) return 'Neznámý';
      let s = String(status).trim();
      if (s.includes('Čeká na odjezd') || s.includes('Ceka na odjezd') || s.includes('Čeká na spoj') || s.includes('Ceka na spoj') || s.includes('Čeká') || s.includes('Ceka') || s.includes('Odjezd') || s.includes('Zmizel z mapy') || s.includes('Odstaveno') || s.includes('Odstaven')) {
        return s;
      }
      let match = s.match(/^(.*?)\\s*\\((.*?)\\)$/);
      if (match) {
        let main = match[1].trim();
        let detail = match[2].trim().toLowerCase();
        if (detail.includes('zpoždění') || detail.includes('zpozdeni') || detail.startsWith('+') || 
            detail.includes('načas') || detail.includes('nacas') || detail.includes('včas') || 
            detail.includes('náskok') || detail.includes('naskok')) {
          return main;
        }
      }
      return s;
    }

    function buildArrivalDelayRow(arrDelay) {
      let ad = parseInt(arrDelay);
      if (isNaN(ad)) ad = 0;
      let bgGrad = '';
      let txt = '';
      let textCol = '#ffffff';
      let borderCol = '#059669';
      let textShadow = '';

      if (ad <= -1) {
        bgGrad = 'linear-gradient(135deg, #1e40af 0%, #172554 100%)';
        txt = `Náskok ${Math.abs(ad)} min`;
        textCol = '#bfdbfe';
        borderCol = '#2563eb';
      } else if (ad === 0) {
        bgGrad = 'linear-gradient(135deg, #10b981 0%, #047857 100%)';
        txt = 'Načas';
        borderCol = '#059669';
      } else if (ad >= 1 && ad <= 9) {
        if (ad <= 3) {
          bgGrad = 'linear-gradient(135deg, #10b981 0%, #84cc16 100%)';
          borderCol = '#16a34a';
          textCol = '#ffffff';
          textShadow = 'text-shadow: 0 1px 2px rgba(0,0,0,0.5);';
        } else if (ad <= 6) {
          bgGrad = 'linear-gradient(135deg, #84cc16 0%, #eab308 100%)';
          borderCol = '#ca8a04';
          textCol = '#0f172a';
        } else {
          bgGrad = 'linear-gradient(135deg, #eab308 0%, #f97316 100%)';
          borderCol = '#ea580c';
          textCol = '#ffffff';
          textShadow = 'text-shadow: 0 1px 2px rgba(0,0,0,0.5);';
        }
        txt = `+${ad} min`;
      } else if (ad >= 10 && ad <= 19) {
        bgGrad = 'linear-gradient(135deg, #ef4444 0%, #991b1b 100%)';
        txt = `<i class="fas fa-exclamation-triangle" style="font-size:10px;margin-right:2px;"></i>+${ad} min`;
        borderCol = '#b91c1c';
        textShadow = 'text-shadow: 0 1px 2px rgba(0,0,0,0.6);';
      } else {
        bgGrad = 'linear-gradient(135deg, #7f1d1d 0%, #050101 100%)';
        txt = `<i class="fas fa-exclamation-triangle" style="font-size:10px;margin-right:2px;"></i>+${ad} min`;
        borderCol = '#991b1b';
        textCol = '#fca5a5';
        textShadow = 'text-shadow: 0 1px 2px rgba(0,0,0,0.6);';
      }

      return `<div class="pr" style="border:none;"><span class="pl">Zpoždění při příjezdu:</span><span class="pv"><span style="background:${bgGrad};color:${textCol};border:1px solid ${borderCol};padding:3px 10px;border-radius:6px;font-weight:900;font-size:13px;letter-spacing:0.3px;display:inline-flex;align-items:center;gap:4px;box-shadow:0 2px 6px rgba(0,0,0,0.35);${textShadow}"><i class="fas fa-flag-checkered" style="font-size:10px;margin-right:2px;"></i>${txt}</span></span></div>`;
    }

    function renderDelayRowHtml(bus) {
      let inDepot = Boolean(bus.in_depot || (bus.status && bus.status.includes('Vozovna')) || bus.color_class === 'bg-yellow');
      if (inDepot) {
        if (bus.time_to_dep > 0) {
          let tMin = bus.time_to_dep;
          let tStr = tMin >= 60 ? `${Math.floor(tMin/60)}h ${tMin%60}m` : `${tMin} min`;
          let bgGrad = 'linear-gradient(135deg, #0284c7 0%, #0369a1 100%)';
          return `<div class="pr" style="border:none;"><span class="pl">Odjezd za:</span><span class="pv"><span style="background:${bgGrad};color:#ffffff;border:1px solid #0284c7;padding:3px 10px;border-radius:6px;font-weight:900;font-size:13px;letter-spacing:0.3px;display:inline-flex;align-items:center;gap:4px;box-shadow:0 2px 6px rgba(0,0,0,0.35);text-shadow:0 1px 2px rgba(0,0,0,0.5);"><i class="far fa-clock" style="font-size:10px;"></i>${tStr}</span></span></div>`;
        }
        if (bus.arrival_delay !== undefined && bus.arrival_delay !== null) {
          return buildArrivalDelayRow(bus.arrival_delay);
        }
        return '';
      }

      if (bus.is_offline || bus.status === 'Odstáven' || bus.status === 'Odstaven' || bus.status === 'Poslední známá poloha' || bus.status === 'Zmizel z mapy PVVD' || (bus.status && bus.status.includes('Zmizel z mapy'))) {
        if (bus.arrival_delay !== undefined && bus.arrival_delay !== null && bus.locked_arrival_delay) {
          return buildArrivalDelayRow(bus.arrival_delay);
        }
        return '';
      }

      // Priorita: Pokud bus čeká na spoj / odjezd, VŽDY zobrazit "Odjezd za XY", NIKDY staré příjezdové zpoždění!
      if (bus.is_before_departure || (bus.status && (bus.status.includes('Čeká na odjezd') || bus.status.includes('Ceka na odjezd') || bus.status.includes('Čeká na spoj') || bus.status.includes('Ceka na spoj') || bus.status.includes('Čeká') || bus.status.includes('Ceka')))) {
        let tMin = bus.time_to_dep || 0;
        if (!tMin && bus.status) {
          let m = bus.status.match(/\\((\\d+)\\s*min\\)/);
          if (m) tMin = parseInt(m[1]);
        }
        let tStr = tMin > 0 ? (tMin >= 60 ? `${Math.floor(tMin/60)}h ${tMin%60}m` : `${tMin} min`) : 'Brzy';
        let bgGrad = 'linear-gradient(135deg, #0284c7 0%, #0369a1 100%)';
        return `<div class="pr" style="border:none;"><span class="pl">Odjezd za:</span><span class="pv"><span style="background:${bgGrad};color:#ffffff;border:1px solid #0284c7;padding:3px 10px;border-radius:6px;font-weight:900;font-size:13px;letter-spacing:0.3px;display:inline-flex;align-items:center;gap:4px;box-shadow:0 2px 6px rgba(0,0,0,0.35);text-shadow:0 1px 2px rgba(0,0,0,0.5);"><i class="far fa-clock" style="font-size:10px;"></i>${tStr}</span></span></div>`;
      }

      let isTerminal = Boolean(bus.locked_arrival_delay || (bus.status && (bus.status.includes('Konečná') || bus.status.includes('Konecna'))));
      if (isTerminal && bus.arrival_delay !== undefined && bus.arrival_delay !== null) {
        return buildArrivalDelayRow(bus.arrival_delay);
      }


      let d = parseInt(bus.delay);
      if (isNaN(d) || Math.abs(d) >= 10000) d = 0;

      if (d <= -1) {
        let absD = Math.abs(d);
        let bgGrad = 'linear-gradient(135deg, #1e40af 0%, #172554 100%)';
        return `<div class="pr" style="border:none;"><span class="pl">Náskok:</span><span class="pv"><span style="background:${bgGrad};color:#bfdbfe;border:1px solid #2563eb;padding:3px 10px;border-radius:6px;font-weight:900;font-size:13px;letter-spacing:0.3px;display:inline-flex;align-items:center;gap:4px;box-shadow:0 2px 6px rgba(0,0,0,0.35);"><i class="fas fa-forward" style="font-size:10px;color:#60a5fa;"></i>${absD} min</span></span></div>`;
      }

      if (d === 0) {
        let bgGrad = 'linear-gradient(135deg, #10b981 0%, #047857 100%)';
        return `<div class="pr" style="border:none;"><span class="pl">Bez zpoždění:</span><span class="pv"><span style="background:${bgGrad};color:#ffffff;border:1px solid #059669;padding:3px 10px;border-radius:6px;font-weight:900;font-size:13px;letter-spacing:0.3px;display:inline-flex;align-items:center;gap:4px;box-shadow:0 2px 6px rgba(0,0,0,0.35);text-shadow:0 1px 2px rgba(0,0,0,0.5);"><i class="fas fa-check" style="font-size:10px;"></i>jízda na čas</span></span></div>`;
      }

      if (d >= 1 && d <= 9) {
        let bgGrad = '';
        let borderCol = '';
        let textCol = '#ffffff';
        let textShadow = 'text-shadow: 0 1px 2px rgba(0,0,0,0.6);';

        if (d <= 3) {
          bgGrad = 'linear-gradient(135deg, #10b981 0%, #84cc16 100%)';
          borderCol = '#16a34a';
          textCol = '#ffffff';
          textShadow = 'text-shadow: 0 1px 2px rgba(0,0,0,0.5);';
        } else if (d <= 6) {
          bgGrad = 'linear-gradient(135deg, #84cc16 0%, #eab308 100%)';
          borderCol = '#ca8a04';
          textCol = '#0f172a';
          textShadow = '';
        } else {
          bgGrad = 'linear-gradient(135deg, #eab308 0%, #f97316 100%)';
          borderCol = '#ea580c';
          textCol = '#ffffff';
          textShadow = 'text-shadow: 0 1px 2px rgba(0,0,0,0.5);';
        }
        return `<div class="pr" style="border:none;"><span class="pl">Mírné zpoždění:</span><span class="pv"><span style="background:${bgGrad};color:${textCol};border:1px solid ${borderCol};padding:3px 10px;border-radius:6px;font-weight:900;font-size:13px;letter-spacing:0.3px;display:inline-flex;align-items:center;gap:4px;box-shadow:0 2px 6px rgba(0,0,0,0.35);${textShadow}">+${d} min</span></span></div>`;
      }

      let bgGrad = '';
      let borderCol = '';
      let textCol = '#ffffff';
      let iconHtml = '<i class="fas fa-exclamation-triangle" style="font-size:10px;margin-right:2px;"></i>';

      if (d >= 10 && d <= 19) {
        bgGrad = 'linear-gradient(135deg, #ef4444 0%, #991b1b 100%)';
        borderCol = '#b91c1c';
      } else {
        bgGrad = 'linear-gradient(135deg, #7f1d1d 0%, #050101 100%)';
        borderCol = '#991b1b';
        textCol = '#fca5a5';
      }

      return `<div class="pr" style="border:none;"><span class="pl">Zpoždění:</span><span class="pv"><span style="background:${bgGrad};color:${textCol};border:1px solid ${borderCol};padding:3px 10px;border-radius:6px;font-weight:900;font-size:13px;letter-spacing:0.3px;display:inline-flex;align-items:center;gap:4px;box-shadow:0 2px 6px rgba(0,0,0,0.35);text-shadow:0 1px 2px rgba(0,0,0,0.6);">${iconHtml}+${d} min</span></span></div>`;
    }

    data.buses.forEach(bus=>{
      if(!bus.lat||!bus.lng)return;

      // FILTR POUZE PRO JEDOUCÍ VOZY (Bod 5)
      if (window.onlyMovingBuses) {
        let isNonDriving = Boolean(
          bus.is_offline ||
          bus.in_depot ||
          bus.color_class === 'bg-lastpos' ||
          bus.color_class === 'bg-yellow' ||
          bus.color_class === 'bg-purple' ||
          bus.color_class === 'bg-gray' ||
          bus.is_before_departure ||
          bus.status === 'Poslední známá poloha' ||
          bus.status === 'Zmizel z mapy PVVD' ||
          (bus.status && (bus.status.startsWith('Vozovna') || bus.status.includes('Odstaven') || bus.status.includes('Odstáven') || bus.status.includes('Konečná') || bus.status.includes('Čeká') || bus.status.includes('Zmizel z mapy'))) ||
          !bus.line || bus.line === '0' || bus.line === 'Neznámá' || bus.line === 'Neznama'
        );
        if (isNonDriving) {
          let existingMarker = window.busMarkersMap.get(bus.id);
          if (existingMarker) {
            ml.removeLayer(existingMarker);
            window.busMarkersMap.delete(bus.id);
          }
          return;
        }
      }

      // FILTR: VYPNUTÍ POLOHY VOZŮ MIMO PVVD MAPU (pro lepší orientaci)
      if (window.onlyPvvdBuses) {
        let isOutsidePvvd = Boolean(
          bus.is_offline ||
          bus.is_arriva_fallback ||
          bus.position_source === 'arriva' ||
          bus.color_class === 'bg-lastpos' ||
          bus.color_class === 'bg-gray' ||
          bus.status === 'Poslední známá poloha' ||
          bus.status === 'Zmizel z mapy PVVD' ||
          (bus.status && (bus.status.includes('Zmizel z mapy') || bus.status.includes('Odstaven') || bus.status.includes('Odstáven')))
        );
        if (isOutsidePvvd) {
          let existingMarker = window.busMarkersMap.get(bus.id);
          if (existingMarker) {
            ml.removeLayer(existingMarker);
            window.busMarkersMap.delete(bus.id);
          }
          return;
        }
      }

      currentBusIds.add(bus.id);
      let mc=bus.color_class;

      // Barveni markeru a statusu pro vuz ve vozovne:
      // Jakmile je bus ve vozovne, ma vzdy zluty marker ('bg-yellow'), status 'Vozovna' a neni odstaven ani posledni poloha.
      let inDepot = Boolean(bus.in_depot || (bus.status && bus.status.includes('Vozovna')) || mc === 'bg-yellow');
      let markerColor = inDepot ? 'bg-yellow' : mc;
      let isTrain = isTrainVehicle(bus);
      let isWithdrawn = Boolean(!inDepot && bus.is_offline && (bus.is_withdrawn || bus.status === "Odstáven" || bus.status === "Odstaven" || bus.color_class === 'bg-gray' || bus.color_class === 'bg-lastpos' || bus.status === 'Poslední známá poloha' || bus.status === 'Zmizel z mapy PVVD' || (bus.status && bus.status.includes('Zmizel z mapy'))));

      // Pokročilý režim telemetrie (vypnuto ve výchozím stavu - volitelné v nastavení ozubeným kolečkem)
      let showTelemetry = window.isAdvancedTelemetryActive && window.isAdvancedTelemetryActive();
      let ageText = '';
      let badgeCol = '#34d399';
      let telemetryBadge = '';
      let sc='#10b981', fTxt='', rA=false, displayStatus='', dName='Vozovna';

      if (showTelemetry) {
        // Stáří živého signálu z PVVD/Arrivy a polohy
        let nowEpoch = (data && data.server_epoch && !isNaN(data.server_epoch)) ? data.server_epoch : (Date.now() / 1000);
        let pingEpoch = (bus.last_seen_epoch && !isNaN(bus.last_seen_epoch)) ? bus.last_seen_epoch : nowEpoch;
        let pingSec = Math.max(0, Math.round(nowEpoch - pingEpoch));
        let posEpoch = (bus.last_moved_epoch && !isNaN(bus.last_moved_epoch)) ? bus.last_moved_epoch : pingEpoch;
        let posAgeSec = Math.max(0, Math.round(nowEpoch - posEpoch));

        // ŠTÍTEK NA MARKERU: ŽIVÝ ČAS JAKO Z PVVD
        // Pokud vůz posílá data, je 100% LIVE a píšeme např. "před 2s", "před 4s"!
        if (bus.is_offline || pingSec >= 60) {
          let m = Math.floor(Math.max(pingSec, posAgeSec) / 60);
          if (m < 60) {
            ageText = `před ${Math.max(1, m)}m`;
            badgeCol = m < 5 ? '#facc15' : '#f59e0b';
          } else {
            let h = Math.floor(m / 60);
            ageText = `před ${h}h`;
            badgeCol = '#f472b6';
          }
        } else {
          // Vůz je aktivní a živý v PVVD -> píšeme přesný počet sekund!
          ageText = `před ${pingSec}s`;
          if (pingSec <= 10) badgeCol = '#34d399';
          else if (pingSec <= 30) badgeCol = '#38bdf8';
          else badgeCol = '#facc15';
        }

        let posTextFull = posAgeSec < 60 ? `před ${posAgeSec} s` : (posAgeSec < 3600 ? `před ${Math.floor(posAgeSec/60)} min ${posAgeSec%60} s` : `před ${Math.floor(posAgeSec/3600)} h ${Math.floor((posAgeSec%3600)/60)} min`);
        let pingTextFull = pingSec < 5 ? `před ${pingSec} s (100% LIVE)` : `před ${pingSec} s`;
        let timePos = bus.last_moved || bus.last_updated || '';
        let timePing = bus.last_seen || bus.server_time || '';

        telemetryBadge = `
          <div style="background:linear-gradient(135deg,rgba(15,23,42,0.88),rgba(30,41,59,0.88));border:1px solid #334155;border-radius:6px;padding:6px 9px;margin:5px 0;font-size:11px;box-shadow:0 2px 6px rgba(0,0,0,0.3);">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:3px;">
              <span style="color:#94a3b8;"><i class="fas fa-map-marker-alt" style="color:#38bdf8;width:14px;"></i> Poloha na místě:</span>
              <span style="color:#f8fafc;font-weight:700;">${posTextFull} ${timePos ? '<span style="color:#94a3b8;font-weight:normal;font-size:10px;">(v '+timePos+')</span>' : ''}</span>
            </div>
            <div style="display:flex;justify-content:space-between;align-items:center;">
              <span style="color:#94a3b8;"><i class="fas fa-satellite-dish" style="color:#10b981;width:14px;"></i> Ověření signálu:</span>
              <span style="color:#34d399;font-weight:700;">${pingTextFull} ${timePing ? '<span style="color:#94a3b8;font-weight:normal;font-size:10px;">(v '+timePing+')</span>' : ''}</span>
            </div>
          </div>
        `;
      }

      let iconSize = ageText ? [36, 44] : [36, 36];
      let popupAnchor = ageText ? [0, -20] : [0, -18];
      let makeIcon = () => L.divIcon({className: '', html: buildMarkerHtml(markerColor, bus, isTrain, isWithdrawn, ageText, badgeCol), iconSize: iconSize, iconAnchor: [18, 18], popupAnchor: popupAnchor});
      // Obsah okna se skládá až při jeho otevření (dřív pro každý vůz každých 1,5 s – hlavní příčina sekání)
      let buildPopup = () => {
      let spzH='',invTxt='',histBtn='';
      if(!isTrain){
        const foreignNoSpz = isForeignBus(bus) && !_isRealSpz(bus.spz);
        const isSearchingSpz = bus.investigating || !bus.spz || bus.spz==='Neznama' || bus.spz==='Neznámá' || bus.spz==='Aktivní hledání' || bus.spz==='Aktivni hledani';
        if(foreignNoSpz){
          spzH=`<div class="pr"><span class="pl">SPZ:</span><span class="pv" style="color:#94a3b8;font-size:11px;">Cizí dopravce ji neposílá</span></div>`;
        }
        else if(isSearchingSpz){
          spzH=`<div class="pr"><span class="pl">SPZ:</span><span class="pv spz-b" style="background:linear-gradient(135deg,#0284c7,#0369a1);color:#fff;border-color:#38bdf8;font-weight:bold;"><i class="fas fa-satellite-dish fa-spin" style="font-size:10px;margin-right:4px;"></i>${bus.investigating ? 'Zjišťování SPZ...' : 'Aktivní hledání'}</span></div>`;
          if(bus.is_watched){
            invTxt=`<div style="color:#38bdf8;font-size:10px;font-weight:bold;margin:4px 0;"><i class="fas fa-eye"></i> Systém aktivně hlídá vůz (přiřadí po vyjetí)</div>`;
          } else if(bus.investigating && bus.investigation_spz){
            invTxt=`<div style="color:#38bdf8;font-size:10px;font-weight:bold;margin:4px 0;"><i class="fas fa-spinner fa-spin"></i> Ověřuji Arriva kandidáta: ${bus.investigation_spz}</div>`;
          }
        }
        else if(bus.spz){
          let seznamBtn = '';
          if (bus.spz_verified || bus.admin_flag) {
              seznamBtn = `<a href="javascript:void(0)" onclick="openSeznamAutobusu('${bus.spz}')" class="pa pa-d" style="margin-top:5px; background: #2563eb; color: #fff; border-color: #1d4ed8;">🚌 Fotografie a informace o vozu</a>`;
          }

          if(bus.admin_flag){
            spzH=`<div class="pr"><span class="pl">SPZ:</span><span class="pv spz-b" style="background:#60a5fa;color:#0f172a;border-color:#3b82f6;font-weight:bold;" title="Ověřená SPZ správci systému">${bus.spz} <i class="fas fa-check-double" style="color:#0f172a;"></i></span></div>`;
            histBtn=`<a href="/historie/${bus.spz}" target="_blank" class="pa pa-d" style="margin-top:5px;">📜 Historie vozu</a>${seznamBtn}`;
          } else if(bus.spz_verified){spzH=`<div class="pr"><span class="pl">SPZ:</span><span class="pv spz-b" title="SPZ ověřena systémem">${bus.spz} <i class="fas fa-check"></i></span></div>`;histBtn=`<a href="/historie/${bus.spz}" target="_blank" class="pa pa-d" style="margin-top:5px;">📜 Historie vozu</a>${seznamBtn}`;}
          else{spzH=`<div class="pr"><span class="pl">SPZ:</span><span class="pv spz-b" style="background:#f97316;color:#fff;border-color:#c2410c;">${bus.spz} <i class="fas fa-clock"></i></span></div>`;}
        }
      }
      let withdrawnW='';
      let isParkedWithdrawn = !inDepot && (bus.is_offline || (bus.status && (bus.status.includes('Odstaven') || bus.status.includes('Odstáven')))) && (bus.is_withdrawn || mc === 'bg-gray' || (bus.status && (bus.status.includes('Odstaven') || bus.status.includes('Odstáven'))));
      if(isParkedWithdrawn){
        let tOff = bus.offline_since_time || (bus.last_updated && bus.last_updated !== 'N/A' ? bus.last_updated.substring(0,5) : '') || '--:--';
        withdrawnW = `<div style="background:linear-gradient(135deg,rgba(20,20,25,0.97),rgba(30,25,30,0.97));border:1.5px solid #6b7280;border-radius:6px;padding:8px;margin:5px 0;font-size:11px;text-align:center;box-shadow:0 0 8px rgba(107,114,128,0.3);"><b style="color:#9ca3af;font-size:12px;letter-spacing:0.5px;">⏸️ ODSTÁVEN (od ${tOff})</b><br><span style="color:#cbd5e1;font-size:10px;line-height:1.45;display:inline-block;margin-top:3px;">Vůz neodesílá data / stojí na místě.<br>Odstaven od ${tOff}.<br>pravděpodobně autobus parkuje a nebo je odstaven</span></div>`;
      }
      let lastposW='';
      if(!inDepot && bus.is_offline && (mc==='bg-lastpos'||bus.status==='Poslední známá poloha'||bus.status==='Zmizel z mapy PVVD'||(bus.status&&bus.status.includes('Zmizel z mapy')))){
        let exactDateTime = bus.offline_since_datetime || (bus.offline_since_time ? `${bus.offline_since_time}` : (bus.last_seen || 'Neznámý'));
        let stopInfo = bus.nearest_stop || bus.real_zastavka || bus.last_stop_name || 'V úseku trati';
        let vType = bus.vehicle_type || 'Neznámý typ';
        let spzVal = bus.spz || 'Neznámá';
        let coordsStr = (bus.lat && bus.lng) ? `${Number(bus.lat).toFixed(5)}, ${Number(bus.lng).toFixed(5)}` : 'Neznámé';

        lastposW=`<div style="background:linear-gradient(135deg,rgba(26,20,32,0.98),rgba(15,23,42,0.98));border:1.5px solid #f472b6;border-radius:8px;padding:10px;margin:6px 0;font-size:11px;box-shadow:0 4px 15px rgba(244,114,182,0.22);text-align:left;">
          <div style="display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid rgba(244,114,182,0.3);padding-bottom:6px;margin-bottom:8px;">
            <div style="display:flex;align-items:center;gap:6px;">
              <span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#f472b6;box-shadow:0 0 8px #f472b6;"></span>
              <b style="color:#f472b6;font-size:12px;letter-spacing:0.5px;">ZÁZNAM: ZMIZEL Z PVVD MAPY</b>
            </div>
            <span style="font-size:9px;color:#cbd5e1;background:rgba(244,114,182,0.15);padding:1px 6px;border-radius:4px;border:1px solid rgba(244,114,182,0.3);">Poslední poloha</span>
          </div>
          <div style="display:grid;grid-template-columns:1fr;gap:5px;line-height:1.4;color:#e2e8f0;">
            <div style="display:flex;justify-content:space-between;align-items:center;background:rgba(255,255,255,0.03);padding:3px 6px;border-radius:4px;">
              <span style="color:#94a3b8;font-size:10px;"><i class="far fa-clock" style="color:#f472b6;margin-right:4px;"></i>Přesný čas a datum:</span>
              <b style="color:#fbcfe8;font-size:11px;font-family:monospace;">${exactDateTime}</b>
            </div>
            <div style="display:flex;justify-content:space-between;align-items:center;background:rgba(255,255,255,0.03);padding:3px 6px;border-radius:4px;">
              <span style="color:#94a3b8;font-size:10px;"><i class="fas fa-id-card" style="color:#38bdf8;margin-right:4px;"></i>SPZ vozu:</span>
              <b style="background:#0f172a;border:1px solid rgba(244,114,182,0.4);color:#ffffff;padding:1px 7px;border-radius:4px;font-family:monospace;letter-spacing:0.5px;">${spzVal}</b>
            </div>
            <div style="display:flex;justify-content:space-between;align-items:center;background:rgba(255,255,255,0.03);padding:3px 6px;border-radius:4px;">
              <span style="color:#94a3b8;font-size:10px;"><i class="fas fa-bus-alt" style="color:#10b981;margin-right:4px;"></i>Typ autobusu:</span>
              <b style="color:#6ee7b7;font-size:11px;">${vType}</b>
            </div>
            <div style="display:flex;justify-content:space-between;align-items:center;background:rgba(255,255,255,0.03);padding:3px 6px;border-radius:4px;">
              <span style="color:#94a3b8;font-size:10px;"><i class="fas fa-map-marker-alt" style="color:#f59e0b;margin-right:4px;"></i>Poloha / GPS:</span>
              <span style="color:#fef08a;font-size:10px;font-family:monospace;">${coordsStr}</span>
            </div>
            <div style="display:flex;justify-content:space-between;align-items:center;background:rgba(255,255,255,0.03);padding:3px 6px;border-radius:4px;">
              <span style="color:#94a3b8;font-size:10px;"><i class="fas fa-map-pin" style="color:#a855f7;margin-right:4px;"></i>Místo / Zastávka:</span>
              <b style="color:#e9d5ff;font-size:10px;text-align:right;max-width:140px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${stopInfo}">${stopInfo}</b>
            </div>
          </div>
          <div style="margin-top:6px;font-size:9.5px;color:#94a3b8;line-height:1.3;text-align:center;border-top:1px dashed rgba(255,255,255,0.1);padding-top:5px;">
            Vůz přestal vysílat na PVVD IDPK. Ponechán na zaznamenaném místě.
          </div>
        </div>`;
      }
      let arrivaW='';
      if(IS_ADMIN){
        if(bus.is_arriva_fallback){
          arrivaW=`<div style="background:linear-gradient(135deg,rgba(2,132,199,0.22),rgba(3,105,161,0.22));border:1.5px solid #38bdf8;border-radius:6px;padding:7px 10px;margin:5px 0;font-size:11px;box-shadow:0 0 10px rgba(56,189,248,0.2);display:flex;align-items:center;gap:8px;"><i class="fas fa-satellite-dish" style="color:#38bdf8;font-size:14px;"></i><div><b style="color:#38bdf8;font-size:11px;letter-spacing:0.3px;">🔧 [Admin] Záložní GPS z mapy Arriva</b><br><span style="color:#cbd5e1;font-size:10px;line-height:1.35;display:inline-block;">Vůz dočasně chybí na PVVD IDPK – poloha je jištěna ze záložního feedu Arriva.</span></div></div>`;
        } else if(bus.position_source === 'arriva'){
          arrivaW=`<div style="background:linear-gradient(135deg,rgba(2,132,199,0.18),rgba(3,105,161,0.18));border:1.5px solid #38bdf8;border-radius:6px;padding:7px 10px;margin:5px 0;font-size:11px;box-shadow:0 0 10px rgba(56,189,248,0.2);display:flex;align-items:center;gap:8px;"><i class="fas fa-satellite-dish" style="color:#38bdf8;font-size:14px;"></i><div><b style="color:#38bdf8;font-size:11px;letter-spacing:0.3px;">🔧 [Admin] Globální režim poloh: Arriva Live</b><br><span style="color:#cbd5e1;font-size:10px;line-height:1.35;display:inline-block;">Poloha vozu je přebírána z mapy Arriva (režim Arriva Live).</span></div></div>`;
        }
      }
      let bugW='';
      if(mc==='bg-bug'){let bS=_isRealSpz(bus.spz)?bus.spz:'Neznámá SPZ';bugW=`<div style="background:#3f0000;border:2px solid #ef4444;border-radius:5px;padding:8px;margin:5px 0;font-size:11px;text-align:center;"><b style="color:#ef4444;font-size:13px;letter-spacing:.5px;">⛔ NENÍ REÁLNÁ POLOHA</b><br><span style="color:#fca5a5;font-weight:bold;">PRAVDĚPODOBNĚ BUG NEBO POSLEDNÍ ZNÁMÁ POZICE</span><br><span style="color:#94a3b8;font-size:10px;">Pravděpodobně SPZ <b style="color:#fbbf24;">${bS}</b> – pozice nemusí odpovídat realitě</span></div>`;}
      let orangeW='';
      if(mc==='bg-orange')orangeW=`<div style="background:rgba(245,158,11,.15);border:1px solid #f59e0b;border-radius:5px;padding:7px;margin:5px 0;font-size:11px;text-align:center;color:#f59e0b;"><b>🔍 Vyzkum - bus byl zasekly, nyni jede</b></div>`;
      let depotW='';
      function hexToRgb(hex){let r=0,g=0,b=0;if(!hex)return '250,204,21';if(hex.length==4){r="0x"+hex[1]+hex[1];g="0x"+hex[2]+hex[2];b="0x"+hex[3]+hex[3];}else if(hex.length==7){r="0x"+hex[1]+hex[2];g="0x"+hex[3]+hex[4];b="0x"+hex[5]+hex[6];}return +r+","+ +g+","+ +b;}
      if(inDepot){
        dName = bus.depot_name || (bus.status && bus.status.includes(':') ? bus.status.split(':')[1].trim() : '') || 'Vozovna';
        if(dName.startsWith('#')){
          let found = (window.depotZones || []).find(z => (z.color || '').toLowerCase() === dName.toLowerCase());
          dName = found ? found.name : 'Vozovna';
        }
        let dCol = bus.depot_color || '#facc15';
        depotW=`<div style="background:rgba(${hexToRgb(dCol)},0.15);border:1.5px solid ${dCol};border-radius:6px;padding:8px;margin:5px 0;font-size:11px;text-align:center;box-shadow:0 0 10px rgba(250,204,21,0.25);"><b style="color:${dCol};font-size:12px;letter-spacing:0.5px;">🅿️ VOZOVNA: ${dName}</b><br><span style="color:#cbd5e1;font-size:10px;">Autobus parkuje v areálu vozovny.</span></div>`;
      }
      if(inDepot || mc==='bg-yellow' || bus.status?.includes('Vozovna'))sc='#facc15';
      else if(mc==='bg-lastpos'||bus.status==='Poslední známá poloha'||bus.status==='Zmizel z mapy PVVD'||(bus.status&&bus.status.includes('Zmizel z mapy')))sc='#f472b6';
      else if(mc==='bg-bug')sc='#6b7280';
      else if(mc==='bg-orange')sc='#f59e0b';
      else if(mc==='bg-red'||(bus.status&&bus.status.includes('Zpoždění'))||(bus.status&&bus.status.includes('Zpozdeni')))sc='#ef4444';
      else if(mc==='bg-darkblue'||(bus.status&&bus.status.includes('Náskok'))||(bus.status&&bus.status.includes('Naskok')))sc='#60a5fa';
      else if(mc==='bg-blue'||(bus.status&&bus.status.includes('Čeká'))||(bus.status&&bus.status.includes('Ceka'))||(bus.status&&bus.status.includes('Zacatek')))sc='#3b82f6';
      else if(bus.status?.includes('Konečná')||bus.status?.includes('Ztrata'))sc='#a855f7';
      else if(bus.status?.includes('prilis')||bus.status?.includes('Odstaven')||bus.status?.includes('Odstáven')||bus.status?.includes('signal'))sc='#94a3b8';
      else if(bus.status?.includes('Stojí')||bus.status?.includes('Stoji'))sc='#94a3b8';
      fTxt=(followId===bus.id)?'✖️ Zrusit sledovani':'📡 Sledovat';
      let fSt=(followId===bus.id)?'background:#ef4444;color:#fff;':'background:#3b82f6;color:#fff;';
      let afH=bus.admin_flag
        ? `<div style="margin-top:6px;display:flex;align-items:center;">
             <span style="background:rgba(30,64,175,0.7);color:#93c5fd;border:1px solid #3b82f6;padding:2px 8px;border-radius:6px;font-size:10px;font-weight:700;display:inline-flex;align-items:center;gap:4px;letter-spacing:0.3px;">
               <i class="fas fa-user-shield" style="font-size:9px;"></i> Admin úprava
             </span>
           </div>`
        : '';
      rA=(activeRouteId===bus.id);

      // === LINKA/SPOJ FORMATTING ===
      let _rawLine = String(bus.line || '').trim();
      let _linkaNum = _rawLine;
      let _spojNum = null;

      if (bus.spoj_num !== undefined && bus.spoj_num !== null) {
        let _s = String(bus.spoj_num).trim();
        if (_s !== '' && _s !== '?' && _s !== '-' && _s.toLowerCase() !== 'null' && _s.toLowerCase() !== 'undefined' && _s.toLowerCase() !== 'neznámý' && _s.toLowerCase() !== 'neznamy') {
          _spojNum = _s;
        }
      }

      if (_linkaNum.includes('/')) {
        let _p = _linkaNum.split('/');
        _linkaNum = _p[0].trim();
        let _sFromLine = _p.slice(1).join('/').trim();
        if (!_spojNum && _sFromLine && _sFromLine !== '?' && _sFromLine !== '-' && _sFromLine.toLowerCase() !== 'null') {
          _spojNum = _sFromLine;
        }
      }

      if (bus.real_linka_spoj) {
        let _ls = String(bus.real_linka_spoj).trim();
        if (_ls.includes('/')) {
          let _p = _ls.split('/');
          if (!_linkaNum) _linkaNum = _p[0].trim();
          let _sFromLs = _p.slice(1).join('/').trim();
          if (!_spojNum && _sFromLs && _sFromLs !== '?') {
            _spojNum = _sFromLs;
          }
        } else if (!_linkaNum) {
          _linkaNum = _ls;
        }
      }

      // Normalizace 6-místného CIS kódu linky (např. 460523 -> 523)
      if (/^[34][0-9]{5}$/.test(_linkaNum)) {
        _linkaNum = String(parseInt(_linkaNum.slice(-3), 10));
      }

      if (_spojNum && (_spojNum === '?' || _spojNum === '-' || _spojNum.toLowerCase() === 'neznámý' || _spojNum.toLowerCase() === 'neznamy')) {
        _spojNum = null;
      }

      if (_spojNum && window.requestedSpojeMap) {
        delete window.requestedSpojeMap[bus.id];
      }

      let _hlavickaSpoj = isTrain
        ? `<i class="fas fa-train" style="margin-right:6px;color:#38bdf8;"></i> VLAK: ${_linkaNum || 'Neznámý'}`
        : (_spojNum
          ? `LINKOSPOJ: ${_linkaNum || '?'}/${_spojNum}`
          : `LINKA: ${_linkaNum || 'Neznámá'} <span style="color:#94a3b8;font-size:11px;font-weight:600;margin-left:3px;">(SPOJ NEZNÁMÝ)</span>`);
      
      let _vType = (bus.vehicle_type && typeof bus.vehicle_type === 'string') ? bus.vehicle_type.trim() : '';
      if (/^(plzeňsko|klatovsko|domažlicko|tachovsko|rokycansko|sušicko|stříbrsko|kralovicko|nepomucko|přešticko|praha a střední čechy|střední čechy|středočesko|kladno|nezjištěno|neznámé|unknown|none|null|-|\?)$/i.test(_vType.trim())) {
        _vType = '';
      }

      let headerBg = '';
      let headerColor = '';
      if (inDepot) {
        headerBg = 'background:linear-gradient(90deg,#202015,#2c2a18);border-bottom:1px solid #facc15;';
        headerColor = 'color:#fef08a;';
      } else if (mc === 'bg-bug') {
        headerBg = 'background:#1f2937;';
        headerColor = 'color:#9ca3af;';
      } else if (mc === 'bg-orange') {
        headerBg = 'background:#1c1400;';
        headerColor = 'color:#f59e0b;';
      } else if (mc === 'bg-lastpos' || bus.status === 'Poslední známá poloha' || bus.status === 'Zmizel z mapy PVVD' || (bus.status && bus.status.includes('Zmizel z mapy'))) {
        headerBg = 'background:linear-gradient(90deg,#181820,#2e1e2c);border-bottom:1px solid #f472b6;';
        headerColor = 'color:#fbcfe8;';
      }

      displayStatus = inDepot ? (bus.status && bus.status.includes('Vozovna') && !bus.status.includes('#') ? bus.status : `Vozovna: ${dName}`) : bus.status;

      let popH=`
        <div class="ph" style="${headerBg}">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
            <h3 class="ph-t" style="${headerColor} font-size:14px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; margin:0;">
              ${_hlavickaSpoj}
            </h3>
            <span style="font-size:10px; color:#64748b; font-weight:normal; letter-spacing:0.5px; white-space:nowrap; flex-shrink:0;">#${bus.id}</span>
          </div>
          ${afH}
        </div>
        <div class="pb">
          ${withdrawnW}${lastposW}${arrivaW}${bugW}${orangeW}${depotW}
          ${(bus.admin_note && typeof bus.admin_note === 'string' && bus.admin_note.trim() !== '' && !isTrain)?`<div style="background:rgba(147,197,253,0.1);border:1px solid #334155;border-radius:5px;padding:5px 8px;margin-bottom:5px;font-size:11px;color:#93c5fd;">${bus.admin_note}</div>`:''}
          ${(bus.admin_driver && typeof bus.admin_driver === 'string' && bus.admin_driver.trim() !== '' && !isTrain)?`<div style="background:rgba(251,146,60,0.1);border:1px solid #ea580c;border-radius:5px;padding:5px 8px;margin-bottom:5px;font-size:11px;color:#fb923c;"><b>ŘIDIČ:</b> ${bus.admin_driver}</div>`:''}
          <div class="pr"><span class="pl">Cil:</span><span class="pv" id="pop-dest-${bus.id}">${bus.destination||'Neznamy'}</span></div>
          ${spzH}${invTxt}
          ${
            (!isTrain) ? (
              _spojNum ? `<div class="pr"><span class="pl">Spoj:</span><span class="pv" style="color:#38bdf8;font-weight:bold;">${_spojNum}</span></div>` :
              (bus.is_offline) ? (
                bus.last_known_spoj ? `<div class="pr"><span class="pl">Spoj:</span><span class="pv" style="color:#94a3b8;">Poslední známý: <b style="color:#e2e8f0;">${bus.last_known_spoj}</b></span></div>` :
                `<div class="pr"><span class="pl">Spoj:</span><span class="pv" style="color:#64748b;font-size:11px;">Nezjištěno (vůz je offline)</span></div>`
              ) :
              (window.requestedSpojeMap && window.requestedSpojeMap[bus.id] && (Date.now() - window.requestedSpojeMap[bus.id] < 60000)) ?
                `<div class="pr"><span class="pl">Spoj:</span><span class="pv" style="color:#38bdf8;font-weight:bold;font-size:11px;"><i class="fas fa-spinner fa-spin"></i> Čeká se na zjištění spoje...</span></div>` :
                `<div class="pr"><span class="pl">Spoj:</span><span class="pv" style="color:#64748b;"><span id="spoj-status-${bus.id}">Spoj není známý</span> <button id="req-spoj-${bus.id}" onclick="requestSpoj('${bus.id}',this)" style="background:linear-gradient(135deg,#0284c7,#0369a1);border:1px solid #38bdf8;color:#ffffff;padding:2px 9px;border-radius:5px;font-size:10px;cursor:pointer;margin-left:5px;transition:.2s;font-weight:700;box-shadow:0 2px 6px rgba(2,132,199,0.4);">⚡ Vyžádat spoj</button></span></div>`
            ) : ''
          }
          ${(!isTrain) ? `<div class="pr"><span class="pl">Vozidlo:</span><span class="pv" style="color:${_vType ? '#e2e8f0' : '#64748b'};font-size:11px;font-weight:${_vType ? '600' : 'normal'};">${_vType || (bus.fleet_number ? 'Ev. č. ' + bus.fleet_number : 'Nezjištěno')}</span></div>` : ''}
          ${isForeignBus(bus) ? `<div style="color:#94a3b8;font-size:10px;margin:4px 0;"><i class="fas fa-route"></i> Vůz mimo IDPK. Za hranicí kraje ho PVVD přestane posílat a z mapy zmizí.</div>` : ''}
          <div class="pr"><span class="pl">Status:</span><span class="pv" id="pop-status-${bus.id}" style="color:${sc};font-weight:bold;">${cleanStatusText(displayStatus)}</span></div>
          <div id="pop-delay-${bus.id}">${renderDelayRowHtml(bus)}</div>
          <div id="pop-telem-${bus.id}">${telemetryBadge}</div>
          <button class="pa" onclick="showTT('${bus.id}')">📋 Zobrazit jízdní řád</button>
          <button id="pop-follow-${bus.id}" class="pa" style="${fSt}margin-top:5px;" onclick="toggleFollow('${bus.id}','${bus.id}')">${fTxt}</button>
          ${histBtn}
          <button id="route-btn-${bus.id}" class="pa pa-d" style="margin-top:5px;${rA?'background:#1e40af;':''}" onclick="toggleRoute('${bus.id}')">${rA?'🗺️ Skryt trasu':'🗺️ Zobrazit trasu'}</button>
          <div style="display:flex;gap:5px;margin-top:5px;">
            ${isTrain ? '' : `<button class="pa" style="flex:1;background:#7c3aed;color:#fff;border-color:#6d28d9;" onclick="openNotifModal('${bus.id}')">🔔 Notifikace</button>`}
            <button class="pa" style="flex:1;background:#0369a1;color:#fff;border-color:#075985;" onclick="shareBus('${bus.id}')">📤 Sdílet</button>
          </div>
        </div>`;


      if(IS_ADMIN){
        let oSpz=_isRealSpz(bus.spz)?bus.spz:'';
        let cSpz=restoreAdminInput(bus.id,'spz')??oSpz;
        let oType=String(bus.vehicle_type||'').replace(/ \\*$/,'').replace(/"/g,'&quot;');
        let cType=String(restoreAdminInput(bus.id,'type')??oType).replace(/"/g,'&quot;');
        let cSt=restoreAdminInput(bus.id,'st')??bus.status;
        let cNote=restoreAdminInput(bus.id,'note')??(bus.admin_note||'');
        let cDriver=restoreAdminInput(bus.id,'driver')??(bus.admin_driver||'');
        let cCol=bus.color_class||'';
        // Predpocitane promenne pro admin lock tlacitko (reseni 'bus is not defined' pri onclick)
        let adminIsVerified=bus.admin_spz_verified===true;
        let adminVerifyAction=adminIsVerified?'admin_unverify_spz':'admin_verify_spz';
        let adminVerifyBg=adminIsVerified?'#1d4ed8':'#1e293b';
        let adminVerifyColor=adminIsVerified?'#bfdbfe':'#94a3b8';
        let adminVerifyBorder=adminIsVerified?'#3b82f6':'#334155';
        let adminVerifyText=adminIsVerified?'🔒 SPZ UZAMČENA ADMINEM (klikni pro odemčení)':'🔓 Ověřit SPZ adminem (Admin Lock)';
        let hasSPZ=_isRealSpz(bus.spz);
        // Predstav tlacitko jako hotovy HTML string (bez vnorenych backticks - JS to neumi parsovat)
        let adminLockBtn='';
        if(hasSPZ){
          adminLockBtn='<button id="adm_lock_'+bus.id+'" '
            +'onclick="let b=document.getElementById(\\\'adm_lock_'+bus.id+'\\\');'
            +'adminAction(\\\''+adminVerifyAction+'\\\',\\\''+bus.id+'\\\');'
            +'if(\\\''+adminVerifyAction+'\\\'===\\\'admin_verify_spz\\\'){'
            +'b.style.background=\\\'#1d4ed8\\\';b.style.color=\\\'#bfdbfe\\\';b.style.borderColor=\\\'#3b82f6\\\';'
            +'b.textContent=\\\'🔒 SPZ UZAMČENA ADMINEM\\\';'
            +'}else{'
            +'b.style.background=\\\'#1e293b\\\';b.style.color=\\\'#94a3b8\\\';b.style.borderColor=\\\'#334155\\\';'
            +'b.textContent=\\\'🔓 Ověřit SPZ adminem (Admin Lock)\\\';'
            +'}" '
            +'style="width:100%;margin-top:6px;padding:9px;border:1px solid '+adminVerifyBorder+';border-radius:5px;'
            +'font-size:12px;cursor:pointer;font-weight:bold;touch-action:manipulation;'
            +'background:'+adminVerifyBg+';color:'+adminVerifyColor+';transition:all .2s;">'
            +adminVerifyText+'</button>';
        }
        let isGrafikaOpen = Boolean(document.getElementById('adm_grafika_' + bus.id) && document.getElementById('adm_grafika_' + bus.id).style.display === 'block');
        popH+=`<style>.adm-inp{width:100%;box-sizing:border-box;background:#0f172a;color:white;border:1px solid #334155;border-radius:5px;padding:9px;font-size:13px;margin-top:4px;}.adm-inp:focus{outline:none;border-color:#38bdf8;}.adm-btn{width:100%;padding:11px;border:none;border-radius:6px;font-size:13px;font-weight:bold;cursor:pointer;margin-top:4px;touch-action:manipulation;}.adm-toggle-btn{width:100%;padding:9px;background:#1e293b;color:#94a3b8;border:1px solid #334155;border-radius:5px;font-size:12px;cursor:pointer;margin-top:8px;touch-action:manipulation;}
@keyframes routeDrawLoop {
  0% { stroke-dashoffset: var(--r-len); }
  65% { stroke-dashoffset: 0; }
  100% { stroke-dashoffset: 0; }
}
</style>
          <div style="border-top:1px solid #334155;margin-top:6px;padding:10px 13px;background:#0a0f1e;border-radius: 0 0 5px 5px;">
            <div style="display:flex;justify-content:space-between;align-items:center;">
              <strong style="color:#38bdf8;font-size:12px;letter-spacing:.5px;">🔧 ADMIN PANEL</strong>
              <a href="/dashboard/interaktivni-mapa" target="_blank" style="color:#a855f7;font-size:11px;font-weight:bold;text-decoration:none;display:inline-flex;align-items:center;gap:4px;" title="Otevřít přehled chyb a správu v Dashboardu"><i class="fas fa-sliders-h"></i> Dashboard správa</a>
            </div>
            <div style="color:#94a3b8;font-size:10px;margin-top:2px;font-family:monospace;word-break:break-all;">ID vozu: ${bus.id}</div>
            
            ${isTrain ? '' : `<div style="display:flex;gap:6px;margin-top:8px;">
              <input type="text" id="adm_spz_${bus.id}" value="${cSpz}" data-orig="${oSpz}" placeholder="SPZ" class="adm-inp" style="flex:2;margin-top:0;">
              <button onclick="adminSetSPZ('${bus.id}')" style="flex:1;background:#10b981;color:white;border:none;border-radius:5px;font-size:12px;cursor:pointer;font-weight:bold;padding:9px 4px;touch-action:manipulation;" title="Uložit a uzamknout zadanou SPZ natrvalo">💾 Zamknout</button>
            </div>
            <div style="display:flex;gap:6px;margin-top:6px;">
              <button onclick="adminClearSPZ('${bus.id}')" style="flex:1;background:#7f1d1d;color:#fecaca;border:1px solid #b91c1c;border-radius:5px;font-size:11px;cursor:pointer;font-weight:bold;padding:8px 4px;touch-action:manipulation;display:flex;align-items:center;justify-content:center;gap:4px;" title="Vymaže SPZ a zruší admin zámek – systém sám automaticky vyhledá správnou SPZ">
                <i class="fas fa-trash-alt"></i> Vymazat SPZ
              </button>
              <button onclick="adminAction('active_search_spz','${bus.id}')" style="flex:1;background:rgba(56,189,248,0.15);color:#38bdf8;border:1px solid #0284c7;border-radius:5px;font-size:11px;cursor:pointer;font-weight:bold;padding:8px 4px;touch-action:manipulation;display:flex;align-items:center;justify-content:center;gap:4px;" title="Zahodí stávající SPZ a nastaví Aktivní hledání přes Arriva vysílače">
                <i class="fas fa-satellite-dish"></i> Hledat SPZ
              </button>
            </div>
            ${adminLockBtn}
            <div style="display:flex;gap:6px;margin-top:8px;">
              <input type="text" id="adm_type_${bus.id}" list="adm_types_${bus.id}" value="${cType}" data-orig="${oType}" maxlength="60" placeholder="Typ autobusu (vyber nebo napiš)" class="adm-inp" style="flex:2;margin-top:0;">
              <datalist id="adm_types_${bus.id}">${knownVehicleTypes().map(t=>`<option value="${t}">`).join('')}</datalist>
              <button onclick="adminSetType('${bus.id}')" style="flex:1;background:#0369a1;color:white;border:none;border-radius:5px;font-size:12px;cursor:pointer;font-weight:bold;padding:9px 4px;touch-action:manipulation;" title="Uloží typ vozu (na mapě s hvězdičkou = ručně upraveno). Prázdné pole vrátí typ z PVVD.">🚌 Uložit typ</button>
            </div>`}
            
            <button class="adm-toggle-btn" onclick="let el=document.getElementById('adm_grafika_${bus.id}'); if(el.style.display==='none'){el.style.display='block';this.innerText='🔼 Skrýt vzhled a úpravy';}else{el.style.display='none';this.innerText='🎨 Vzhled a další úpravy';}">${isGrafikaOpen ? '🔼 Skrýt vzhled a úpravy' : '🎨 Vzhled a další úpravy'}</button>
            
            <div id="adm_grafika_${bus.id}" style="${isGrafikaOpen ? 'display:block;' : 'display:none;'}margin-top:8px;padding-top:8px;border-top:1px solid #1e293b;">
              <input type="text" id="adm_st_${bus.id}" value="${cSt}" data-orig="${bus.status}" placeholder="Status text..." class="adm-inp">
              <select id="adm_col_${bus.id}" class="adm-inp" style="margin-top:6px;">
                <option value="">-- Výchozí barva --</option>
                <option value="bg-lastpos" ${bus.color_class==='bg-lastpos'?'selected':''}>Černo-šedo-růžová (Poslední známá poloha)</option>
                <option value="bg-gray" ${bus.color_class==='bg-gray'?'selected':''}>Šedá</option>
                <option value="bg-blue" ${bus.color_class==='bg-blue'?'selected':''}>Světle modrá</option>
                <option value="bg-darkblue" ${bus.color_class==='bg-darkblue'?'selected':''}>Tmavě modrá</option>
                <option value="bg-green" ${bus.color_class==='bg-green'?'selected':''}>Zelená</option>
                <option value="bg-red" ${bus.color_class==='bg-red'?'selected':''}>Červená</option>
                <option value="bg-purple" ${bus.color_class==='bg-purple'?'selected':''}>Fialová</option>
                <option value="bg-orange" ${bus.color_class==='bg-orange'?'selected':''}>Oranžová</option>
                <option value="bg-bug" ${bus.color_class==='bg-bug'?'selected':''}>Označeno jako BUG</option>
              </select>
              ${isTrain ? '' : `<div style="display:flex;gap:4px;margin-top:6px;">
                <input type="text" id="adm_note_${bus.id}" value="${cNote}" data-orig="${bus.admin_note||''}" placeholder="Poznámka..." class="adm-inp" style="flex:1;margin-top:0;">
                <button onclick="adminClearNote('${bus.id}')" style="background:#1e293b;color:#f87171;border:1px solid #334155;border-radius:5px;padding:0 8px;cursor:pointer;font-size:11px;" title="Vymazat poznámku">✕</button>
              </div>
              <div style="display:flex;gap:4px;margin-top:6px;">
                <input type="text" id="adm_driver_${bus.id}" value="${cDriver}" data-orig="${bus.admin_driver||''}" placeholder="Jméno řidiče..." class="adm-inp" style="flex:1;margin-top:0;">
                <button onclick="adminClearDriver('${bus.id}')" style="background:#1e293b;color:#f87171;border:1px solid #334155;border-radius:5px;padding:0 8px;cursor:pointer;font-size:11px;" title="Vymazat řidiče">✕</button>
              </div>`}
              <div style="display:flex;gap:6px;margin-top:8px;">
                <button onclick="adminSaveAll('${bus.id}',true)" class="adm-btn" style="flex:1;background:#1e40af;color:white;">📌 Uložit natrvalo</button>
                <button onclick="adminSaveAll('${bus.id}',false)" class="adm-btn" style="flex:1;background:#334155;color:#94a3b8;">⏱️ Dočasně</button>
              </div>
              <div style="display:flex;gap:6px;align-items:center;margin-top:10px;padding-top:8px;border-top:1px solid #1e293b;">
                <label style="display:flex;align-items:center;gap:5px;cursor:pointer;font-size:12px;color:#93c5fd;flex:1;touch-action:manipulation;">
                  <input type="checkbox" id="adm_flag_${bus.id}" ${bus.admin_flag?'checked':''} onchange="adminAction('set_admin_flag','${bus.id}',{flag:this.checked})" style="width:16px;height:16px;cursor:pointer;">
                  Admin úprava
                </label>
              </div>
            </div>

            <!-- Akční tlačítka administrátora (Status Refresh, Označit jako BUG, Hard Refresh a Smazat) -->
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:8px;padding-top:8px;border-top:1px solid #1e293b;">
              <button onclick="adminStatusRefresh('${bus.id}')" style="background:rgba(245,158,11,0.15);color:#fbbf24;border:1px solid #d97706;border-radius:5px;font-size:11px;cursor:pointer;font-weight:bold;padding:9px 4px;touch-action:manipulation;display:flex;align-items:center;justify-content:center;gap:4px;" title="Obnoví zaseknutou barvu a status z reálných dat jízdního řádu a zpoždění">
                <i class="fas fa-palette"></i> Status Refresh
              </button>
              <button onclick="adminAction('mark_bug','${bus.id}')" style="background:${bus.color_class==='bg-bug'?'#7f1d1d':'#3f0000'};color:${bus.color_class==='bg-bug'?'#fecaca':'#fca5a5'};border:1px solid ${bus.color_class==='bg-bug'?'#ef4444':'#b91c1c'};border-radius:5px;font-size:11px;cursor:pointer;font-weight:bold;padding:9px 4px;touch-action:manipulation;display:flex;align-items:center;justify-content:center;gap:4px;" title="${bus.color_class==='bg-bug'?'Vůz je označen jako BUG (kliknutím zrušíte BUG, nebo se zruší sám jakmile se rozjede)':'Označit polohu jako nereálnou (BUG / nestojí tu) – zruší se automaticky jakmile se vůz rozjede'}">
                <i class="fas fa-bug"></i> ${bus.color_class==='bg-bug'?'Označeno BUG (Zrušit)':'⛔ Označit BUG'}
              </button>
              <button onclick="adminHardRefresh('${bus.id}')" style="background:rgba(239,68,68,0.15);color:#fca5a5;border:1px solid #dc2626;border-radius:5px;font-size:11px;cursor:pointer;font-weight:bold;padding:9px 4px;touch-action:manipulation;display:flex;align-items:center;justify-content:center;gap:4px;" title="Smaže kolečko, SPZ, řidiče i poznámku jako by vůz přestal existovat a ihned vytvoří zbrusu nový čistý záznam">
                <i class="fas fa-redo-alt"></i> Hard Refresh
              </button>
              <button onclick="adminDelete('${bus.id}')" style="background:#ef4444;color:white;border:none;border-radius:5px;font-size:11px;cursor:pointer;font-weight:bold;padding:9px 4px;touch-action:manipulation;display:flex;align-items:center;justify-content:center;gap:4px;" title="Skryje tečku vozu z mapy do nového spoje">
                <i class="fas fa-trash-alt"></i> Smazat
              </button>
            </div>
          </div>`;
      }
      return popH;
      };
      
      let coreKey = `${markerColor}_${bus.bearing}_${bus.line}_${isTrain}_${isWithdrawn}_${Boolean(ageText)}_${window.vehicleIconsOn ? (bus.vehicle_type || '-') : ''}`;
      let existingMarker = window.busMarkersMap.get(bus.id);
      if (existingMarker) {
          existingMarker._buildPopup = buildPopup;
          // Animace pro VŠECHNY vozy když je smooth anim zapnutý (nejen sledovaný)
          let smoothAnimOn = window.isSmoothAnimActive && window.isSmoothAnimActive();
          if (smoothAnimOn) {
              animateMarkerTo(existingMarker, bus.lat, bus.lng, 600);
          } else {
              let curLl = existingMarker.getLatLng();
              if (!curLl || Math.abs(curLl.lat - bus.lat) > 0.000001 || Math.abs(curLl.lng - bus.lng) > 0.000001) {
                  existingMarker.setLatLng([bus.lat, bus.lng]);
              }
          }

          // OPTIMALIZACE VÝKONU & OCHRANA PŘED PROBLIKÁVÁNÍM:
          // 1) Pokud se změní azimut nebo styl ikony, aktualizujeme přímo mEl.innerHTML bez ničení objektu ikony v Leafletu.
          //    Volání existingMarker.setIcon(icon) totiž uvnitř Leafletu znovu váže popup (bindPopup), což při otevřeném popupu vyvolává probliknutí!
          let mEl = existingMarker.getElement ? existingMarker.getElement() : null;
          if (mEl && existingMarker._coreKey === coreKey) {
              if (ageText) {
                  let textEl = mEl.querySelector('.bus-age-text');
                  let rectEl = mEl.querySelector('.bus-age-rect');
                  if (textEl && textEl.textContent !== ageText) {
                      textEl.textContent = ageText;
                      if (window.vehicleIconsOn) textEl.style.color = badgeCol;
                      if (textEl.getAttribute('fill') !== badgeCol) {
                          textEl.setAttribute('fill', badgeCol);
                      }
                  }
                  if (rectEl && rectEl.getAttribute('stroke') !== badgeCol) {
                      rectEl.setAttribute('stroke', badgeCol);
                  }
              }
          } else if (mEl) {
              let icon = makeIcon();
              mEl.innerHTML = icon.options.html;
              existingMarker._coreKey = coreKey;
              existingMarker._lastIconHtml = icon.options.html;
          } else if (existingMarker._coreKey !== coreKey) {
              let icon = makeIcon();
              existingMarker.setIcon(icon);
              existingMarker._coreKey = coreKey;
              existingMarker._lastIconHtml = icon.options.html;
          }

          // 2) ŘEŠENÍ PROBLIKÁVÁNÍ OTEVŘENÉHO POPUPU:
          // Když má uživatel otevřený popup tohoto vozu, NIKDY nevoláme setPopupContent(popH)!
          // setPopupContent() v Leafletu zničí celý vnitřní DOM, vyresetuje scroll a znovu počítá rozměry okna,
          // což způsobovalo viditelné přebliknutí a skákání scrollu každé 2 vteřiny.
          // Místo toho při otevřeném okně hladce updatujeme pouze měnící se živé hodnoty v existujícím DOMu bez jakéhokoliv probliknutí.
          if (openPopupBusId === bus.id) {
              buildPopup();

              let stEl = document.getElementById('pop-status-' + bus.id);
              let newSt = cleanStatusText(displayStatus);
              if (stEl && (stEl.textContent !== newSt || stEl.style.color !== sc)) {
                  stEl.textContent = newSt;
                  stEl.style.color = sc;
              }

              let delEl = document.getElementById('pop-delay-' + bus.id);
              let newDel = renderDelayRowHtml(bus);
              if (delEl && delEl.innerHTML !== newDel) {
                  delEl.innerHTML = newDel;
              }

              let telEl = document.getElementById('pop-telem-' + bus.id);
              if (telEl && telEl.innerHTML !== telemetryBadge) {
                  telEl.innerHTML = telemetryBadge;
              }

              let destEl = document.getElementById('pop-dest-' + bus.id);
              let newDest = bus.destination || 'Neznamy';
              if (destEl && destEl.textContent !== newDest) {
                  destEl.textContent = newDest;
              }

              let folEl = document.getElementById('pop-follow-' + bus.id);
              if (folEl && folEl.textContent !== fTxt) {
                  folEl.textContent = fTxt;
                  folEl.style.background = (followId === bus.id) ? '#ef4444' : '#3b82f6';
              }

              let routeBtn = document.getElementById('route-btn-' + bus.id);
              let newRouteTxt = rA ? '🗺️ Skryt trasu' : '🗺️ Zobrazit trasu';
              if (routeBtn && routeBtn.textContent !== newRouteTxt) {
                  routeBtn.textContent = newRouteTxt;
                  routeBtn.style.background = rA ? '#1e40af' : '';
              }
          }
      } else {
          let icon = makeIcon();
          let m = L.marker([bus.lat, bus.lng], {icon, zIndexOffset: isForeignBus(bus) ? 0 : 1000});
          m._coreKey = coreKey;
          m._lastIconHtml = icon.options.html;
          m._buildPopup = buildPopup;
          m.bindPopup(() => m._buildPopup(), {className:'dark-popup', maxWidth:300});
          m._busId = bus.id;
          m.on('popupopen', ()=>{
              openPopupBusId=bus.id;
              let saved = window._popupScrollPositions ? window._popupScrollPositions[bus.id] : 0;
              if (saved) {
                  let restore = () => {
                      let p = m.getPopup();
                      let cNode = p ? p.getElement() : null;
                      let el = cNode ? cNode.querySelector('.leaflet-popup-content') : null;
                      if (el && el.scrollTop !== saved) el.scrollTop = saved;
                  };
                  restore();
                  setTimeout(restore, 25);
              }
          });
          m.on('popupclose', ()=>{if(openPopupBusId===bus.id)openPopupBusId=null;});
          m.addTo(ml);
          window.busMarkersMap.set(bus.id, m);
      }
    });

    for (let [id, m] of window.busMarkersMap.entries()) {
        if (!currentBusIds.has(id)) {
            ml.removeLayer(m);
            window.busMarkersMap.delete(id);
        }
    }

    setTimeout(()=>{isRefreshing=false;},50);

    // URL ?track=BUS_ID / ?bus=SPZ: automaticky otevřít popup a sledovat vůz
    if(window._pendingTrackId && window._trackAttempts < 25) {
      window._trackAttempts++;
      var tId = window._pendingTrackId;
      var clean = function(s){ return String(s || '').replace(/[^a-zA-Z0-9]/g, '').toUpperCase(); };
      var cTid = clean(tId);

      var tBus = null;
      var tMarker = null;

      // 1. Zkusit najít přímo v busMarkersMap
      if(window.busMarkersMap) {
        tMarker = window.busMarkersMap.get(tId) || window.busMarkersMap.get(parseInt(tId, 10));
      }

      // 2. Najít vůz v lastArr
      if(typeof lastArr !== 'undefined' && Array.isArray(lastArr)) {
        tBus = lastArr.find(function(b) {
          if(!b) return false;
          if(String(b.id) === tId || String(b.bus_id) === tId || String(b.inflow_id) === tId) return true;
          if(b.spz && clean(b.spz) === cTid) return true;
          if(b.spz && b.spz.toUpperCase() === tId.toUpperCase()) return true;
          return false;
        });
      }

      if(!tMarker && tBus && window.busMarkersMap) {
        tMarker = window.busMarkersMap.get(tBus.id) || window.busMarkersMap.get(String(tBus.id));
      }

      if(tBus && (tMarker || (tBus.lat && tBus.lng))) {
        window._pendingTrackId = null; // tracking úspěšně aktivován
        var targetLat = tBus.lat, targetLng = tBus.lng;
        map.setView([targetLat, targetLng], 16);
        if(tMarker) {
          setTimeout(function() { try { tMarker.openPopup(); } catch(e){} }, 300);
        }
        if(typeof window.toggleFollow === 'function') {
          try { window.toggleFollow(tBus.id, tBus.inflow_id); } catch(e){}
        }
      }
    }


    // Komplexní logování stavu mapy
    if(IS_ADMIN){
      let onlyBuses=data.buses.filter(b=>!isTrainVehicle(b));
      let total=onlyBuses.length;
      let noSpz=onlyBuses.filter(b=>!_isRealSpz(b.spz)).length;
      let verified=onlyBuses.filter(b=>b.spz_verified).length;
      let bug=onlyBuses.filter(b=>b.color_class==='bg-bug').length;
      let trainCnt=data.buses.length - total;
      appLog(`Mapa: ${total} busů (${trainCnt} vlaků) | SPZ: ${verified}✅ ${total-noSpz-verified}⏳ ${noSpz}❓${bug?' '+bug+'🐛':''}`, 'info');
      // SPZ log — loguj jen změny stavu, ne každý tik
      data.buses.forEach(b=>{
        if(isTrainVehicle(b))return;
        let prev=window._spzPrev&&window._spzPrev[b.id];
        let cur=`${b.spz||'?'}|${b.spz_verified?'ok':'pending'}`;
        if(!prev){window._spzPrev=window._spzPrev||{};window._spzPrev[b.id]=cur;return;}
        if(prev!==cur){
          window._spzPrev[b.id]=cur;
          if(_isRealSpz(b.spz)){
            appLogSpz(b.id,b.spz,b.spz_verified?'ok':'pending',b.spz_verified?`✅ Ověřeno (L${b.line})`:`⏳ Čeká na ověření (L${b.line})`);
          }else{
            appLogSpz(b.id,'Neznámá','err',`❓ Bez SPZ (L${b.line}, stav: ${b.status})`);
          }
        }
      });
    }

  }catch(e){
    console.error(e);
    isRefreshing=false;
    appLog('fetchBuses chyba: '+e.message,'error');
  } finally {
    fetchBuses._inflight = false;
  }
}
fetchBuses();
// Spolehlivý časovač: Web Worker netrpí uspáváním tabu v pozadí v prohlížečích (Chrome throttling)
try {
  let blob = new Blob([`
    setInterval(function(){ postMessage('tick'); }, 1500);
  `], { type: 'application/javascript' });
  let bgTimer = new Worker(URL.createObjectURL(blob));
  let bgTick = 0;
  bgTimer.onmessage = function() {
    // Na mobilu stačí každé 3 s, na skryté záložce každých 15 s
    let every = document.hidden ? 10 : (window.innerWidth < 768 ? 2 : 1);
    if (++bgTick % every === 0 && typeof fetchBuses === 'function') fetchBuses();
  };
} catch(e) {
  setInterval(fetchBuses, 1500);
}

// Okamžité obnovení poloh při přepnutí zpět na záložku nebo do okna
document.addEventListener('visibilitychange', function() {
  if (!document.hidden && typeof fetchBuses === 'function') {
    fetchBuses();
  }
});
window.addEventListener('focus', function() {
  if (typeof fetchBuses === 'function') {
    fetchBuses();
  }
});

// ═══════════════════════════════════════════════════════════
// VOZOVNY (DEPOT ZONES) — admin draw + public garage icons
// ═══════════════════════════════════════════════════════════
let depotZones=[], depotLayer=L.layerGroup().addTo(map), depotDrawMode=false, depotPoints=[], depotDrawPolyline=null, depotEditId=null;
const DEPOT_ICON=L.divIcon({className:'',html:`<div style="font-size:22px;line-height:1;filter:drop-shadow(0 1px 3px #000);" title="Vozovna">🅿️</div>`,iconSize:[28,28],iconAnchor:[14,14]});

// Načti a zobraz vozovny (volá se při startu + po každé změně)
async function loadDepotZones(){
  try{
    let r=await fetch('/api/depot_zones'),d=await r.json();
    if(d.status!=='success')return;
    depotZones=d.zones;
    renderDepotZones();
    if(IS_ADMIN)renderDepotList();
  }catch(e){console.error('[DEPOT]',e);}
}

function renderDepotZones(){
    if(!window._depotMarkersMap) { window._depotMarkersMap = new Map(); window._depotPolysMap = new Map(); }
    let currentNames = new Set(depotZones.map(z => z.name));
    
    // Odstranění starých vozoven
    for(let [name, mk] of window._depotMarkersMap.entries()) {
        if(!currentNames.has(name)) {
            depotLayer.removeLayer(mk);
            let poly = window._depotPolysMap.get(name);
            if(poly) depotLayer.removeLayer(poly);
            window._depotMarkersMap.delete(name);
            window._depotPolysMap.delete(name);
        }
    }
    
    depotZones.forEach(z=>{
        if(!z.polygon||z.polygon.length<3)return;
        let zColor=z.color||'#facc15';
        
        let poly = window._depotPolysMap.get(z.name);
        if(!poly) {
            poly=L.polygon(z.polygon,{
                color:zColor,fillColor:zColor,
                fillOpacity:0.13,weight:2,dashArray:'6,4',opacity:0.7,
            });
            window._depotPolysMap.set(z.name, poly);
            depotLayer.addLayer(poly);
        } else {
            poly.setLatLngs(z.polygon);
        }
        
        let center = poly.getBounds().getCenter();
        let mk = window._depotMarkersMap.get(z.name);
        if(!mk) {
            let depotIconHtml=`<div style="font-size:22px;line-height:1;filter:drop-shadow(0 0 4px ${zColor}) drop-shadow(0 1px 3px #000);cursor:pointer;" title="Vozovna: ${z.name}">🅿️</div>`;
            let depotIcon=L.divIcon({className:'',html:depotIconHtml,iconSize:[28,28],iconAnchor:[14,14]});
            mk=L.marker(center,{icon:depotIcon,zIndexOffset:500});
            window._depotMarkersMap.set(z.name, mk);
            
            let popId = 'depot_pop_' + Math.random().toString(36).substr(2,9);
            mk._popId = popId;
            mk._zName = z.name;
            
            let popHtml = `<div id="${popId}" style="background:#0f172a;color:white;padding:15px;width:100%;box-sizing:border-box;font-family:sans-serif;max-height:85vh;overflow-y:auto;overflow-x:hidden;">
                <div style="font-weight:bold;font-size:16px;margin-bottom:12px;color:${zColor};display:flex;align-items:center;gap:6px;">
                    <span>🅿️ Vozovna: ${z.name}</span>
                </div>
                <div style="font-weight:bold;font-size:13px;color:#cbd5e1;margin-bottom:6px;">VOZIDLA VE VOZOVNĚ:</div>
                <div id="${popId}_active" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:20px;">Načítám...</div>
                <div style="margin-top:16px;border-top:1px dashed #334155;padding-top:12px;">
                    <div style="font-size:13px;color:#cbd5e1;font-weight:bold;margin-bottom:10px;">Historie odjezdů a příjezdů</div>
                    <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;align-items:center;">
                        <input type="text" id="${popId}_search" placeholder="🔍 SPZ..." autocomplete="off" style="background:#1e293b;border:1px solid #334155;color:white;padding:4px 8px;border-radius:4px;font-size:12px;width:100px;">
                        <select id="${popId}_sort" style="background:#1e293b;border:1px solid #334155;color:white;padding:4px 8px;border-radius:4px;font-size:12px;">
                            <option value="desc">Nejnovější</option>
                            <option value="asc">Nejstarší</option>
                        </select>
                    </div>
                    <div id="${popId}_hist" style="font-size:12px;color:#94a3b8;width:100%;overflow-x:auto;">Načítám historii...</div>
                </div>
            </div>`;
            mk.bindPopup(popHtml,{className:'dark-popup', maxWidth:500, minWidth:460});
            
            mk.on('popupopen', function() {
                window._activeDepotPopId = mk._popId;
                window._activeDepotName = mk._zName;
                if(window.updateActiveDepotPopup) window.updateActiveDepotPopup();
            });
            mk.on('popupclose', function() {
                window._activeDepotPopId = null;
                window._activeDepotName = null;
            });
            
            depotLayer.addLayer(mk);
        }
    });
    
    // Aktualizuj otevřené popup okno bez refreshování celé mapy
    if(window.updateActiveDepotPopup) window.updateActiveDepotPopup();
}

window.updateActiveDepotPopup = function() {
    let zName = window._activeDepotName;
    let popId = window._activeDepotPopId;
    if(!zName || !popId) return;
    
    let z = depotZones.find(dz => dz.name === zName);
    if(!z) return;

    let getRelTime = (iso) => {
        if(!iso) return '';
        let dt = new Date(iso);
        if(isNaN(dt.getTime())) return '';
        let diffMs = Date.now() - dt.getTime();
        if(diffMs < 0) return 'právě teď';
        let diffMin = Math.floor(diffMs / 60000);
        if(diffMin < 1) return 'před chvílí';
        if(diffMin < 60) return `před ${diffMin} min`;
        let diffHr = Math.floor(diffMin / 60);
        let remMin = diffMin % 60;
        if(diffHr < 24) return `před ${diffHr} h ${remMin} m`;
        let diffDays = Math.floor(diffHr / 24);
        return `před ${diffDays} d`;
    };
    let getStandingTime = (iso) => {
        if(!iso) return '';
        let dt = new Date(iso);
        if(isNaN(dt.getTime())) return '';
        let diffMs = Date.now() - dt.getTime();
        if(diffMs < 0) return 'právě přijel';
        let diffMin = Math.floor(diffMs / 60000);
        if(diffMin < 1) return 'stojí < 1m';
        if(diffMin < 60) return `stojí ${diffMin} min`;
        let diffHr = Math.floor(diffMin / 60);
        let remMin = diffMin % 60;
        if(diffHr < 24) return `stojí ${diffHr} h ${remMin} m`;
        let diffDays = Math.floor(diffHr / 24);
        return `stojí ${diffDays} d`;
    };
    
    let activeDiv = document.getElementById(popId+'_active');
    if(activeDiv) {
        if(z.buses && z.buses.length) {
            let seenSpz = new Set();
            let uniqueBuses = [];
            for(let b of z.buses) {
                let spzKey = (b.spz || b.id || '?').replace(/\\s+/g, '').toUpperCase();
                if(!seenSpz.has(spzKey)) { seenSpz.add(spzKey); uniqueBuses.push(b); }
            }
            let zColor = z.color || '#facc15';
            activeDiv.innerHTML = uniqueBuses.map(b=>{
                let adminDel = IS_ADMIN && b.session_id ? `<button onclick="deleteDepotRecord('${b.session_id}','${z.name}')" style="background:transparent;border:none;color:#ef4444;cursor:pointer;font-size:10px;padding:0 2px;margin-left:4px;" title="Smazat">❌</button>` : '';
                let standingTxt = b.arrived_at ? getStandingTime(b.arrived_at) : 'stojí v areálu';
                return `<span style="background:rgba(255,255,255,0.05);border:1px solid #334155;color:${zColor};padding:4px 8px;border-radius:6px;font-weight:bold;font-size:12px;display:inline-flex;align-items:center;gap:4px;">
                    ${b.spz||'?'}
                    <span style="color:#64748b;font-size:10px;font-weight:normal;">L${b.line||'?'}</span>
                    <span style="color:#38bdf8;font-size:10px;font-weight:normal;background:rgba(56,189,248,0.1);padding:1px 4px;border-radius:3px;">${standingTxt}</span>
                    ${b.spz_verified?'<i class="fas fa-check" style="color:#10b981;font-size:10px;"></i>':''}
                    ${adminDel}
                </span>`;
            }).join('');
        } else {
            activeDiv.innerHTML = '<span style="color:#64748b;font-size:12px;padding:4px;">Žádný autobus ve vozovně</span>';
        }
    }
    
    let histDiv = document.getElementById(popId+'_hist');
    if(histDiv && !histDiv._eventsAttached) {
        histDiv._eventsAttached = true;
        let searchInp = document.getElementById(popId+'_search');
        let sortSel = document.getElementById(popId+'_sort');
        
        async function fetchHist() {
            if(!histDiv) return;
            histDiv.innerHTML = '<div style="text-align:center;padding:10px;"><i class="fas fa-spinner fa-spin"></i> Načítám...</div>';
            try {
                let q = searchInp ? searchInp.value : '';
                let sDir = sortSel ? sortSel.value : 'desc';
                let url = '/api/depot_history?depot_name='+encodeURIComponent(z.name)+'&q='+encodeURIComponent(q)+'&sort='+encodeURIComponent(sDir);
                let r = await fetch(url);
                let d = await r.json();
                if(d.status==='success' && d.data && d.data.length>0) {
                    let hMap = new Map();
                    for(let h of d.data) {
                        let k = h.spz; // Sjednotíme podle SPZ - zobrazí se pouze poslední (nejnovější/nejstarší podle řazení) návštěva dané SPZ
                        if(!hMap.has(k)) hMap.set(k, h);
                    }
                    let uniqueHist = Array.from(hMap.values());
                    
                    let tableRows = uniqueHist.map(h=>{
                        let fmtT = (iso) => {
                            if(!iso) return '';
                            let dt = new Date(iso);
                            if(isNaN(dt)) return iso;
                            // Krátký formát, např. "19. 8. 08:06"
                            return dt.toLocaleString('cs-CZ', {day:'numeric', month:'numeric', hour:'2-digit', minute:'2-digit'});
                        };
                        let relLeft = h.left_at ? getRelTime(h.left_at) : '';
                        let relArr = h.arrived_at ? getStandingTime(h.arrived_at) : '';
                        let lTime = h.left_at 
                            ? `${fmtT(h.left_at)} <span style="color:#94a3b8;font-size:10px;">(${relLeft})</span>` 
                            : `<span style="color:#10b981;font-weight:bold;">Nyní parkuje</span> <span style="color:#38bdf8;font-size:10px;">(${relArr})</span>`;
                        let aTime = h.arrived_at ? fmtT(h.arrived_at) : 'Neznámý';
                        let impr = h.is_imprecise ? ' <span title="Nepřesný čas (Reset mapy)" style="color:#facc15;font-size:10px;">⚠️</span>' : '';
                        let adminDel = IS_ADMIN ? `<button onclick="deleteDepotRecord('${h.id}','${z.name}')" style="background:transparent;border:none;color:#ef4444;cursor:pointer;font-size:10px;padding:2px 4px;" title="Smazat ze záznamu">❌</button>` : '';
                        return `<tr style="border-bottom:1px solid #1e293b;">
                            <td style="padding:4px;color:#f59e0b;font-weight:bold;white-space:nowrap;">${h.spz}</td>
                            <td style="padding:4px;font-size:11px;white-space:nowrap;">${aTime}${impr}</td>
                            <td style="padding:4px;font-size:11px;white-space:nowrap;">${lTime}</td>
                            <td style="padding:4px;text-align:right;">${adminDel}</td>
                        </tr>`;
                    }).join('');
                    histDiv.innerHTML = `<table style="width:100%;border-collapse:collapse;color:#cbd5e1;table-layout:auto;">
                        <thead><tr style="background:#1e293b;text-align:left;">
                            <th style="padding:4px;color:#38bdf8;font-weight:bold;">SPZ</th>
                            <th style="padding:4px;color:#38bdf8;font-weight:bold;">Příjezd</th>
                            <th style="padding:4px;color:#38bdf8;font-weight:bold;">Odjezd</th>
                            <th style="padding:4px;"></th>
                        </tr></thead>
                        <tbody>${tableRows}</tbody>
                    </table>`;
                } else {
                    histDiv.innerHTML = '<div style="text-align:center;padding:10px;">Žádná historie nalezena</div>';
                }
            } catch(e) {
                histDiv.innerHTML = '<div style="color:#ef4444;padding:10px;">Chyba načítání</div>';
            }
        }
        
        fetchHist();
        
        let debounce = null;
        let attachEv = (el, type='input') => {
            if(!el) return;
            el.addEventListener(type, ()=>{
                clearTimeout(debounce);
                debounce = setTimeout(fetchHist, 400);
            });
            if(type==='input') {
                el.addEventListener('keydown', e => e.stopPropagation());
                el.addEventListener('keyup', e => e.stopPropagation());
                el.addEventListener('keypress', e => e.stopPropagation());
            }
        };
        attachEv(searchInp, 'input');
        attachEv(sortSel, 'change');
    }
}

window.deleteDepotRecord = async function(id, depotName) {
    if(!confirm("Opravdu smazat záznam z historie vozovny " + depotName + "? (pokud je vůz aktivní uvnitř, zmizí ihned)")) return;
    try {
        let r = await fetch('/api/admin/delete_depot_history', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({id})});
        let d = await r.json();
        if(d.status==='success') {
            appLog('Záznam z vozovny smazán', 'ok');
            loadDepotZones();
        } else {
            appLog('Chyba mazání: '+d.message, 'error');
        }
    } catch(e) { appLog('Chyba komunikace při mazání z vozovny', 'error'); }
};

function renderDepotList(){
  let el=document.getElementById('depot-zone-list');
  if(!el)return;
  if(depotZones.length===0){el.innerHTML='<div style="color:#64748b;font-size:12px;text-align:center;padding:8px;">Žádné vozovny</div>';return;}
  el.innerHTML=depotZones.map(z=>`
    <div style="display:flex;align-items:center;gap:6px;padding:5px 0;border-bottom:1px solid #1e293b;">
      <div style="width:10px;height:10px;border-radius:2px;background:${z.color||'#facc15'};flex-shrink:0;"></div>
      <span style="flex:1;font-size:12px;color:#e2e8f0;">${z.name}</span>
      <button onclick="depotEditZone('${z.id}')" style="background:#1e40af;color:#93c5fd;border:none;border-radius:4px;padding:3px 7px;font-size:10px;cursor:pointer;">✏️ Edit</button>
      <button onclick="depotDeleteZone('${z.id}','${z.name.replace(/'/g,"\\'")}')" style="background:#7f1d1d;color:#fca5a5;border:none;border-radius:4px;padding:3px 7px;font-size:10px;cursor:pointer;">🗑️</button>
    </div>`).join('');
}

async function depotDeleteZone(id,name){
  if(!confirm('Smazat vozovnu "'+name+'"?'))return;
  let r=await fetch('/api/admin/delete_depot_zone',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});
  let d=await r.json();
  if(d.status==='success'){appLog('Vozovna smazána','ok');await loadDepotZones();}
  else appLog('Chyba: '+d.message,'error');
}

function depotEditZone(id){
  let z=depotZones.find(x=>String(x.id)===String(id));
  if(!z)return;
  document.getElementById('depot-name-inp').value=z.name;
  document.getElementById('depot-color-inp').value=z.color||'#facc15';
  depotEditId=id;
  depotPoints=z.polygon.map(p=>L.latLng(p[0],p[1]));
  depotDrawMode=true;
  updateDepotDrawPreview();
  document.getElementById('depot-draw-panel').style.display='block';
  appLog('Editujete vozovnu "'+z.name+'" — přidejte body nebo uložte','info');
}

function startDepotDraw(){
  depotDrawMode=true;depotPoints=[];depotEditId=null;
  document.getElementById('depot-name-inp').value='';
  document.getElementById('depot-color-inp').value='#facc15';
  if(depotDrawPolyline){depotLayer.removeLayer(depotDrawPolyline);depotDrawPolyline=null;}
  document.getElementById('depot-draw-panel').style.display='block';
  appLog('Klikej na mapu pro přidání bodů vozovny. Double-click = uložit.','info');
}

function updateDepotDrawPreview(){
  if(depotDrawPolyline)depotLayer.removeLayer(depotDrawPolyline);
  if(depotPoints.length<2)return;
  depotDrawPolyline=L.polygon(depotPoints,{color:'#facc15',fillOpacity:0.15,dashArray:'4,3',weight:2}).addTo(depotLayer);
}

map.on('click',function(e){
  if(!depotDrawMode||!IS_ADMIN)return;
  depotPoints.push(e.latlng);
  updateDepotDrawPreview();
  appLog('Bod '+depotPoints.length+' přidán ('+e.latlng.lat.toFixed(5)+','+e.latlng.lng.toFixed(5)+')','info');
});
map.on('dblclick',function(e){
  if(!depotDrawMode||!IS_ADMIN)return;
  L.DomEvent.stop(e);
  depotSaveZone();
});

function depotUndoPoint(){
  if(depotPoints.length===0)return;
  depotPoints.pop();
  updateDepotDrawPreview();
}

async function depotSaveZone(){
  try {
    let name=document.getElementById('depot-name-inp').value.trim();
    let color=document.getElementById('depot-color-inp').value||'#facc15';
    if(!name){alert('Chyba: Zadej název vozovny!');return;}
    if(depotPoints.length<3){
      alert(`Chyba: Polygon musí mít aspoň 3 body!\n\nMusíš nejprve klikat myší do mapy a ohraničit tak areál vozovny. Až naklikáš aspoň 3 body, klikni znovu na Uložit.`);
      return;
    }
    let polygon=depotPoints.map(p=>[p.lat,p.lng]);
    let body={name,polygon,color};
    if(depotEditId)body.id=depotEditId;
    
    let btn=document.querySelector('button[onclick="depotSaveZone()"]');
    if(btn) btn.innerText='Ukládám...';
    
    let r=await fetch('/api/admin/save_depot_zone',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    let text = await r.text();
    let d;
    try {
        d = JSON.parse(text);
    } catch(e) {
        alert(`Kritická chyba serveru: Backend nevrátil JSON data.\nOdpověď: ` + text.substring(0, 150));
        if(btn) btn.innerHTML='💾 Uložit';
        return;
    }
    
    if(d.status==='success'){
      appLog('Vozovna "'+name+'" uložena ✅','ok');
      depotDrawMode=false;depotPoints=[];depotEditId=null;
      if(depotDrawPolyline){depotLayer.removeLayer(depotDrawPolyline);depotDrawPolyline=null;}
      document.getElementById('depot-draw-panel').style.display='none';
      await loadDepotZones();
    }else {
      appLog('Chyba ukládání: '+d.message,'error');
      alert(`Nepodařilo se uložit vozovnu:\n` + d.message);
    }
    if(btn) btn.innerHTML='💾 Uložit';
  } catch(err) {
      alert(`Neočekávaná chyba v prohlížeči:\n` + err.message);
      let btn=document.querySelector('button[onclick="depotSaveZone()"]');
      if(btn) btn.innerHTML='💾 Uložit';
  }
}

function depotCancelDraw(){
  depotDrawMode=false;depotPoints=[];depotEditId=null;
  if(depotDrawPolyline){depotLayer.removeLayer(depotDrawPolyline);depotDrawPolyline=null;}
  document.getElementById('depot-draw-panel').style.display='none';
}

// Admin button pro vozovny - vloží se do admin toolbaru pokud existuje
if(IS_ADMIN){
  // Přidej tlačítko Vozovny do admin nav
  let adminNav=document.getElementById('admin-side-btns');
  if(adminNav){
    let depotBtn=document.createElement('button');
    depotBtn.className='n-btn';depotBtn.style.cssText='background:#78350f;color:#fcd34d;border:1px solid #b45309;';
    depotBtn.innerHTML='🅿️ Vozovny';
    depotBtn.onclick=()=>{
      let p=document.getElementById('depot-admin-panel');
      if(p)p.style.display=p.style.display==='none'?'block':'none';
    };
    adminNav.appendChild(depotBtn);
  }
  // Injektuj admin panel pro vozovny do DOM
  let depotPanel=document.createElement('div');
  depotPanel.id='depot-admin-panel';
  depotPanel.style.cssText='display:none;position:fixed;top:120px;right:10px;width:260px;background:#0f172a;border:1px solid #b45309;border-radius:10px;z-index:2000;box-shadow:0 8px 32px rgba(0,0,0,.7);padding:14px;';
  depotPanel.innerHTML=`
    <div style="color:#facc15;font-weight:bold;font-size:13px;margin-bottom:10px;display:flex;align-items:center;gap:6px;">🏭 Správa Vozoven <button onclick="document.getElementById('depot-admin-panel').style.display='none'" style="margin-left:auto;background:none;border:none;color:#64748b;cursor:pointer;font-size:16px;">✕</button></div>
    <div id="depot-zone-list" style="max-height:180px;overflow-y:auto;margin-bottom:10px;"></div>
    <button onclick="startDepotDraw()" style="width:100%;background:#b45309;color:#fcd34d;border:none;border-radius:6px;padding:9px;font-weight:bold;cursor:pointer;font-size:13px;">➕ Nová vozovna</button>
    <div id="depot-draw-panel" style="display:none;margin-top:10px;border-top:1px solid #1e293b;padding-top:10px;">
      <div style="color:#94a3b8;font-size:11px;margin-bottom:6px;">🖱️ Klikej na mapu pro body, dbl-click = uložit</div>
      <input id="depot-name-inp" type="text" placeholder="Název vozovny..." style="width:100%;box-sizing:border-box;background:#1e293b;color:white;border:1px solid #334155;border-radius:5px;padding:7px;font-size:12px;margin-bottom:6px;">
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px;">
        <label style="color:#94a3b8;font-size:11px;">Barva:</label>
        <input id="depot-color-inp" type="color" value="#facc15" style="width:40px;height:28px;border:none;cursor:pointer;background:none;">
      </div>
      <div style="display:flex;gap:5px;">
        <button onclick="depotUndoPoint()" style="flex:1;background:#1e293b;color:#94a3b8;border:1px solid #334155;border-radius:5px;padding:6px;font-size:11px;cursor:pointer;">↩️ Vrátit</button>
        <button onclick="depotSaveZone()" style="flex:2;background:#10b981;color:white;border:none;border-radius:5px;padding:6px;font-weight:bold;font-size:12px;cursor:pointer;">💾 Uložit</button>
        <button onclick="depotCancelDraw()" style="flex:1;background:#7f1d1d;color:#fca5a5;border:none;border-radius:5px;padding:6px;font-size:11px;cursor:pointer;">✕ Zrušit</button>
      </div>
    </div>`;
  document.body.appendChild(depotPanel);
}

// Automaticky načti vozovny při startu
loadDepotZones();
setInterval(()=>{if(!document.hidden)loadDepotZones();},20000); // refresh kazdych 20 sekund

// Inicializace přepínačů animací a filtrů při startu (Body 4 a 5)
(function initAnimationAndFilterControls() {
  try {
    let cbSmooth = document.getElementById('settings-smooth-anim');
    if (cbSmooth) cbSmooth.checked = window.isSmoothAnimActive();

    let cbMoving = document.getElementById('settings-only-moving');
    if (cbMoving) cbMoving.checked = window.onlyMovingBuses;

    let cbPvvd = document.getElementById('settings-only-pvvd');
    if (cbPvvd) cbPvvd.checked = window.onlyPvvdBuses;

    let cbIcons = document.getElementById('settings-vehicle-icons');
    if (cbIcons) cbIcons.checked = window.vehicleIconsOn;

    let cbTelemetry = document.getElementById('settings-advanced-telemetry');
    if (cbTelemetry) cbTelemetry.checked = window.isAdvancedTelemetryActive();

    let btnMoving = document.getElementById('moving-only-btn');
    if (btnMoving && window.onlyMovingBuses) {
      btnMoving.style.background = 'rgba(16, 185, 129, 0.25)';
      btnMoving.style.borderColor = '#10b981';
      btnMoving.style.color = '#34d399';
      btnMoving.innerHTML = '<i class="fas fa-play"></i> Pouze v jízdě (AKTIVNÍ)';
    }
  } catch(e) {}
})();
</script>
"""

# === GLOBALNI STAV ===
GLOBAL_BUS_CACHE    = {}
ADMIN_SPZ_LOCKS     = {}
SPZ_MISMATCH_TRACKER = {}
LIVE_BUSES_DATA     = []
TRACKED_SPZS        = set()
WORKER_START_TIME   = None
ADMIN_DELETED_BUSES = {}
CUSTOM_ROUTES = {}
ROUTE_STOP_OVERRIDES = {}
DEPOT_ZONES = []  # list dict: {id, name, polygon [[lat,lng],...], color}
DEPOT_ZONES_INITIAL_LOADED = False
DEPOT_ZONES_FROM_DB = False  # False = jede se podle záložního souboru, tvary mohou být zastaralé

_BUS_CACHE_LOCK = threading.RLock()
_FILE_SAVE_LOCK = threading.RLock()

def _atomic_json_dump(path: str, payload, **json_kwargs):
    tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with _FILE_SAVE_LOCK:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, **json_kwargs)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        os.replace(tmp_path, path)

# === BEZPEČNÝ PŘÍSTUP KE GLOBAL_BUS_CACHE (OCHRANA PŘED RuntimeError: dictionary changed size) ===
def safe_bus_cache_items():
    """Vrací bezpečný snapshot (list položek) z GLOBAL_BUS_CACHE odolný proti RuntimeError."""
    with _BUS_CACHE_LOCK:
        return list(GLOBAL_BUS_CACHE.items())

def safe_bus_cache_values():
    """Vrací bezpečný snapshot hodnot z GLOBAL_BUS_CACHE."""
    with _BUS_CACHE_LOCK:
        return list(GLOBAL_BUS_CACHE.values())

def safe_bus_cache_keys():
    """Vrací bezpečný snapshot klíčů z GLOBAL_BUS_CACHE."""
    with _BUS_CACHE_LOCK:
        return list(GLOBAL_BUS_CACHE.keys())

def safe_bus_cache_dict():
    """Vrací bezpečný snapshot celého slovníku GLOBAL_BUS_CACHE."""
    with _BUS_CACHE_LOCK:
        return dict(GLOBAL_BUS_CACHE)

def safe_admin_locks_items():
    """Vrací bezpečný snapshot (list položek) z ADMIN_SPZ_LOCKS odolný proti RuntimeError."""
    with _BUS_CACHE_LOCK:
        return list(ADMIN_SPZ_LOCKS.items())

# === SPZ DEBUG LOG: podrobný rotující buffer pro diagnostiku SPZ matching ===
# Každý záznam: {ts, bus_id, spz, event, detail, gate_3f_cnt, gate_pass_cnt}
_SPZ_DEBUG_LOG = []
_SPZ_DEBUG_LOG_MAX = 500
_pvvd_fetch_stats = {
    "ok": 0,
    "fail": 0,
    "empty": 0,
    "last_fail_reason": None,
    "last_ok_cnt": 0,
    "last_ok_time": None,
    "consecutive_fails": 0,
    "history": []
}
_arriva_fetch_stats = {
    "ok": 0,
    "fail": 0,
    "empty": 0,
    "last_fail_reason": None,
    "last_ok_cnt": 0,
    "last_ok_time": None,
    "consecutive_fails": 0,
    "history": []
}

def get_system_health_status():
    """
    Vypočítá aktuální procentuální zdraví systému (0-100%) a stav konektivity PVVD a Arriva.
    PVVD (master telemetrie): 60 % váha
    Arriva (SPZ párování):    40 % váha
    """
    now = get_prague_time()
    now_str = now.strftime("%H:%M:%S")

    # PVVD úspěšnost
    pvvd_fails = _pvvd_fetch_stats.get("consecutive_fails", 0)
    pvvd_hist = _pvvd_fetch_stats.get("history", [])
    if pvvd_fails >= 2:
        pvvd_rate = 0.0
    elif pvvd_hist:
        pvvd_rate = sum(1 for x in pvvd_hist[-20:] if x) / min(len(pvvd_hist), 20) * 100.0
    else:
        pvvd_rate = 100.0 if _pvvd_fetch_stats.get("ok", 0) > 0 else (0.0 if pvvd_fails > 0 else 100.0)

    # Arriva úspěšnost
    arriva_fails = _arriva_fetch_stats.get("consecutive_fails", 0)
    arriva_hist = _arriva_fetch_stats.get("history", [])
    if arriva_fails >= 2:
        arriva_rate = 0.0
    elif arriva_hist:
        arriva_rate = sum(1 for x in arriva_hist[-20:] if x) / min(len(arriva_hist), 20) * 100.0
    else:
        arriva_rate = 100.0 if _arriva_fetch_stats.get("ok", 0) > 0 else (0.0 if arriva_fails > 0 else 100.0)

    # Celkové procento
    if pvvd_rate == 0.0:
        system_percent = 0
    else:
        system_percent = int(round((pvvd_rate * 0.6) + (arriva_rate * 0.4)))
    system_percent = max(0, min(100, system_percent))

    if system_percent >= 90:
        system_label = "Všechny služby v provozu"
        system_color = "#10b981"
    elif system_percent >= 50:
        system_label = "Částečný výpadek služeb"
        system_color = "#f59e0b"
    else:
        system_label = "Kritický výpadek systému"
        system_color = "#ef4444"

    # PVVD detail
    if pvvd_fails >= 2:
        pvvd_status = "error"
        pvvd_text = f"Výpadek spojení: {_pvvd_fetch_stats.get('last_fail_reason') or 'Spojení selhalo'}"
    else:
        pvvd_status = "ok"
        cnt_p = _pvvd_fetch_stats.get("last_ok_cnt", 0)
        pvvd_text = f"Poskytuje data v reálném čase ({cnt_p} vozů)"

    # Arriva detail
    if arriva_fails >= 2:
        arriva_status = "error"
        reason = _arriva_fetch_stats.get('last_fail_reason') or 'Odmítnutí spojení'
        if "429" in reason:
            reason = "Rate limit (HTTP 429 - příliš mnoho požadavků)"
        elif "timed out" in reason.lower():
            reason = "Vypršel časový limit spojení"
        arriva_text = f"Odmítá data / Výpadek: {reason}"
    elif _arriva_fetch_stats.get("empty", 0) > 0 and _arriva_fetch_stats.get("last_ok_cnt", 0) == 0:
        arriva_status = "warning"
        arriva_text = "API dostupné, ale vrací prázdný seznam vozů"
    else:
        arriva_status = "ok"
        cnt_a = _arriva_fetch_stats.get("last_ok_cnt", 0)
        arriva_text = f"Poskytuje data v reálném čase ({cnt_a} vozů s SPZ)"

    return {
        "system_percent": system_percent,
        "system_label": system_label,
        "system_color": system_color,
        "timestamp": now_str,
        "pvvd": {
            "status": pvvd_status,
            "text": pvvd_text,
            "bus_count": _pvvd_fetch_stats.get("last_ok_cnt", 0),
            "last_ok": _pvvd_fetch_stats.get("last_ok_time") or "Neznámý",
            "consecutive_fails": pvvd_fails,
            "error": _pvvd_fetch_stats.get("last_fail_reason")
        },
        "arriva": {
            "status": arriva_status,
            "text": arriva_text,
            "bus_count": _arriva_fetch_stats.get("last_ok_cnt", 0),
            "last_ok": _arriva_fetch_stats.get("last_ok_time") or "Neznámý",
            "consecutive_fails": arriva_fails,
            "error": _arriva_fetch_stats.get("last_fail_reason")
        }
    }


# === LOG AUTOMATIKY INTERAKTIVNÍ MAPY (BOD 5) ===
_AUTOMATION_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "automation_activity_log.json")
_AUTOMATION_ACTIVITY_LOG_MAX = 150

def _load_automation_log():
    try:
        if os.path.exists(_AUTOMATION_LOG_PATH):
            with open(_AUTOMATION_LOG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data[:_AUTOMATION_ACTIVITY_LOG_MAX]
    except Exception as e:
        print(f"[AUTOMATION-LOG] Chyba načtení historie: {e}", flush=True)
    return []

_last_automation_save = 0.0

def _save_automation_log():
    global _last_automation_save
    now_t = time.time()
    if now_t - _last_automation_save < 3.0:
        return
    _last_automation_save = now_t
    try:
        _atomic_json_dump(_AUTOMATION_LOG_PATH, AUTOMATION_ACTIVITY_LOG[:_AUTOMATION_ACTIVITY_LOG_MAX], ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[AUTOMATION-LOG] Chyba zápisu historie: {e}", flush=True)

AUTOMATION_ACTIVITY_LOG = _load_automation_log()
if not AUTOMATION_ACTIVITY_LOG:
    now_p = get_prague_time()
    AUTOMATION_ACTIVITY_LOG.append({
        "id": "sysinit",
        "time": now_p.strftime("%H:%M:%S"),
        "date": now_p.strftime("%d.%m."),
        "action_type": "system_init",
        "bus_id": "",
        "spz": "",
        "line": "",
        "title": "Automatika interaktivní mapy aktivní",
        "detail": "Systém průběžně monitoruje SPZ, vjezdy/výjezdy z vozoven, konečné stanice a hlídá vozy zařazené do sledování.",
        "map_url": "https://datacorebot.koyeb.app/mapa"
    })
    _save_automation_log()

LATEST_ARRIVA_DATA = []
LATEST_ARRIVA_FOREIGN = []       # Arriva vozy mimo Plzeňsko – jen pro párování cizích linek z PVVD podle celého čísla linky

def log_automation_action(action_type, bus_id, title, detail="", spz=None, line=None):
    """Zaznamená automatickou akci systému (přiřazení SPZ, rozluštění duplicity, vozovna, konečná, notifikace)."""
    global AUTOMATION_ACTIVITY_LOG
    try:
        now_p = get_prague_time()
        entry = {
            "id": str(uuid.uuid4())[:8],
            "time": now_p.strftime("%H:%M:%S"),
            "date": now_p.strftime("%d.%m."),
            "action_type": action_type,
            "bus_id": str(bus_id) if bus_id else "",
            "spz": str(spz) if spz else "",
            "line": str(line) if line else "",
            "title": title,
            "detail": detail,
            "map_url": f"https://datacorebot.koyeb.app/mapa?track={bus_id}" if bus_id else "https://datacorebot.koyeb.app/mapa"
        }
        AUTOMATION_ACTIVITY_LOG.insert(0, entry)
        if len(AUTOMATION_ACTIVITY_LOG) > _AUTOMATION_ACTIVITY_LOG_MAX:
            AUTOMATION_ACTIVITY_LOG.pop()
        _save_automation_log()
        sys_log(f"[AUTOMATION-LOG] [{action_type}] {title} (Bus #{bus_id}, SPZ={spz})")
    except Exception as e_log:
        print(f"[AUTOMATION-LOG ERR] {e_log}", flush=True)


_stop_geo_cache     = {}
_last_spz_auto_refresh = None   # kdy byl naposledy proveden automaticky reset SPZ u vsech busu

# === SPZ MEMORY: Persistentni sledovani SPZ i kdyz bus zmizi z Arrivy ===
# Klic: SPZ (str) -> hodnota: dict s:
#   - last_arriva_lat, last_arriva_lng: posledni zname Arriva pozice
#   - last_arriva_time: kdyz byla pozice z Arriva aktualizovana
#   - last_pvvd_bus_id: ktery PVVD bus_id SPZ nosil naposledy
#   - last_pvvd_time: kdyz byl PVVD bus naposledy viden
#   - line: linka na ktere SPZ byla
#   - destination: cil
#   - trip_id: trip_id vozu (pro spojitost pri zmene linky)
#   - verified: mel 3-faktor match
#   - frozen: SPZ je "zamrazena" (bus v depu/na konecne)
SPZ_MEMORY = {}  # spz -> dict
SPZ_MEMORY_MAX_AGE_HOURS = 24  # jak dlouho pamatovat SPZ bez aktualizace

# === DIAGNOSTIKA & SPRÁVA SPZ (BOD 2, 3, 4, 5) ===
SPZ_CONFLICT_PROPOSALS = {}      # prop_id -> dict návrhu řešení konfliktu
INVALID_VERIFICATIONS_LOG = []   # list chyb při admin-ověření Neznámé SPZ (Bod 3)
AUTO_RESOLVE_SPZ = True          # True = automatické rozluštění (Automode), False = manuální schvalování adminem
POSITION_SOURCE_MODE = "pvvd"    # "pvvd" (výchozí) | "arriva" - Jednotný zdroj GPS souřadnic pro mapu
WATCHED_SPZ_BUSES = set()        # set ID vozů, které systém aktivně hlídá a přiřadí jim SPZ ihned po vyjetí na Arriva mapu
IGNORED_SPZ_ERRORS = set()       # set ID vozů, kde uživatel zvolil 'Nechat být' (skryto z aktivních chyb)
SPZ_METADATA = {}                # norm_spz -> {"spz":, "driver":, "note":, "updated_at":, "updated_by":}

_SPZ_SETTINGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spz_settings.json")

def normalize_spz_key(spz: str) -> str:
    """Vrátí kanonický klíč pro SPZ (velká písmena, bez mezer a pomlček, ignoruje neplatné)."""
    if not spz:
        return ""
    s = str(spz).strip().upper()
    if s in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI", ""):
        return ""
    return re.sub(r'[\s\-]+', '', s)

def format_spz_display(raw_spz: str) -> str:
    """Zformátuje SPZ do standardního českého formátu s mezerou (např. '8P2 9742')."""
    if not raw_spz:
        return ""
    s = re.sub(r'[^A-Za-z0-9]', '', str(raw_spz).strip().upper())
    if s in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "NONE", "AKTIVNÍHLEDÁNÍ", "AKTIVNIHLEDANI", ""):
        return str(raw_spz).strip()
    if len(s) > 4:
        return s[:-4] + " " + s[-4:]
    return s

def _load_spz_settings(db_client=None):
    global AUTO_RESOLVE_SPZ, WATCHED_SPZ_BUSES, IGNORED_SPZ_ERRORS, SPZ_METADATA, POSITION_SOURCE_MODE
    # 0. Primární autoritativní načtení z Cloudflare D1 spz_registry
    try:
        from cloudflare_d1 import get_d1_client as get_d1
        _d1 = get_d1()
        d1_rows = _d1.execute("SELECT * FROM spz_registry")
        for r in (d1_rows or []):
            b_id = str(r.get("bus_id") or "")
            s_val = str(r.get("spz") or "").strip()
            if not b_id or not s_val:
                continue
            is_l = bool(r.get("is_locked"))
            if is_l or r.get("source") == "admin_set":
                lock_data = {
                    "spz": s_val,
                    "admin_note": r.get("admin_note", ""),
                    "admin_driver": r.get("admin_driver", ""),
                    "is_locked_by_admin": True,
                    "vehicle_type": r.get("vehicle_type", "")
                }
                ADMIN_SPZ_LOCKS[b_id] = lock_data
            k = normalize_spz_key(s_val)
            if k:
                SPZ_METADATA[k] = {
                    "spz": format_spz_display(s_val),
                    "driver": r.get("admin_driver", ""),
                    "note": r.get("admin_note", ""),
                    "vehicle_type": r.get("vehicle_type", "")
                }
        if d1_rows:
            print(f"[SPZ-SETTINGS] Načteno {len(d1_rows)} záznamů SPZ z Cloudflare D1.", flush=True)
    except Exception as e_d1_spz:
        print(f"[SPZ-SETTINGS] Chyba načtení D1 spz_registry: {e_d1_spz}", flush=True)

    db_c = db_client
    if not db_c and "get_db_client" in globals():
        db_c = get_db_client()

    loaded_from_supabase = False
    if db_c:
        try:
            sb_res = db_c.table("settings").select("setting_value").eq("setting_key", "spz_metadata").execute()
            if sb_res and sb_res.data and len(sb_res.data) > 0:
                raw_val = sb_res.data[0].get("setting_value")
                if raw_val is not None:
                    sb_dict = json.loads(raw_val)
                    if isinstance(sb_dict, dict):
                        SPZ_METADATA.clear()
                        for k, v in sb_dict.items():
                            nk = normalize_spz_key(k)
                            if nk and isinstance(v, dict):
                                v["spz"] = format_spz_display(v.get("spz") or nk)
                                SPZ_METADATA[nk] = v
                        loaded_from_supabase = True
                        print(f"[SPZ-SETTINGS] Načteno {len(SPZ_METADATA)} záznamů SPZ metadat přímo z persistentní Supabase (autoritativní).", flush=True)

            # Načtení trvalých zámků administrátora (ADMIN_SPZ_LOCKS) ze Supabase
            try:
                sb_locks = db_c.table("settings").select("setting_value").eq("setting_key", "admin_spz_locks").execute()
                if sb_locks and sb_locks.data and len(sb_locks.data) > 0:
                    raw_locks = sb_locks.data[0].get("setting_value")
                    if raw_locks:
                        locks_dict = json.loads(raw_locks)
                        if isinstance(locks_dict, dict):
                            for lk_k, lk_v in locks_dict.items():
                                if isinstance(lk_v, dict) and lk_v.get("spz"):
                                    ADMIN_SPZ_LOCKS[str(lk_k)] = lk_v
                                    ADMIN_SPZ_LOCKS[lk_k] = lk_v
                            print(f"[SPZ-SETTINGS] Načteno {len(locks_dict)} admin zámků SPZ ze Supabase.", flush=True)
            except Exception as e_lks:
                print(f"[SPZ-SETTINGS] Supabase admin locks load err: {e_lks}", flush=True)
            
            # Uživatelský požadavek: Výchozí režim zdroje polohy vozidel je VŽDY "pvvd".
            # Při restartu systému se poloha vozidel NIKDY nesmí sama přepnout na arrivu.
            POSITION_SOURCE_MODE = "pvvd"
            try:
                db_c.table("settings").upsert({
                    "setting_key": "map_position_source_mode",
                    "setting_value": "pvvd"
                }).execute()
            except Exception:
                pass
            print(f"[POSITION-MODE] Výchozí režim zdroje polohy nastaven na: PVVD (autoritativní)", flush=True)
        except Exception as e_sb:
            print(f"[SPZ-SETTINGS] Supabase load err: {e_sb}", flush=True)

    # Pokud Supabase není dostupná nebo selhala, použijeme lokální zálohy
    if not loaded_from_supabase:
        # 1. Lokální SQLite tabulka spz_metadata_local
        try:
            from local_db import init_local_db, local_spz_metadata_load_all
            init_local_db()
            loc_meta = local_spz_metadata_load_all()
            for k, v in loc_meta.items():
                nk = normalize_spz_key(k)
                if nk and nk not in SPZ_METADATA:
                    v["spz"] = format_spz_display(v.get("spz") or nk)
                    SPZ_METADATA[nk] = v
        except Exception:
            pass

        # 2. Lokální soubor spz_settings.json
        try:
            if os.path.exists(_SPZ_SETTINGS_PATH):
                with open(_SPZ_SETTINGS_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if "auto_resolve" in data:
                        AUTO_RESOLVE_SPZ = bool(data["auto_resolve"])
                    if "position_source_mode" in data and str(data["position_source_mode"]).lower() in ("pvvd", "arriva"):
                        POSITION_SOURCE_MODE = str(data["position_source_mode"]).lower()
                    if "watched_buses" in data:
                        WATCHED_SPZ_BUSES = set(str(x) for x in data["watched_buses"])
                    if "ignored_errors" in data:
                        IGNORED_SPZ_ERRORS = set(str(x) for x in data["ignored_errors"])
                    if "spz_metadata" in data and isinstance(data["spz_metadata"], dict):
                        for k, v in data["spz_metadata"].items():
                            nk = normalize_spz_key(k)
                            if nk and isinstance(v, dict) and nk not in SPZ_METADATA:
                                v["spz"] = format_spz_display(v.get("spz") or nk)
                                SPZ_METADATA[nk] = v
                    if "admin_locks" in data and isinstance(data["admin_locks"], dict):
                        for k, v in data["admin_locks"].items():
                            if isinstance(v, dict) and v.get("spz"):
                                ADMIN_SPZ_LOCKS[str(k)] = v
                                ADMIN_SPZ_LOCKS[k] = v
        except Exception as e:
            print(f"[SPZ-SETTINGS] Load json err: {e}", flush=True)
    else:
        # Pokud máme data ze Supabase, dotáhneme ostatní nastavení ze souboru
        try:
            if os.path.exists(_SPZ_SETTINGS_PATH):
                with open(_SPZ_SETTINGS_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if "auto_resolve" in data:
                        AUTO_RESOLVE_SPZ = bool(data["auto_resolve"])
                    if "position_source_mode" in data and str(data["position_source_mode"]).lower() in ("pvvd", "arriva"):
                        POSITION_SOURCE_MODE = str(data["position_source_mode"]).lower()
                    if "watched_buses" in data:
                        WATCHED_SPZ_BUSES = set(str(x) for x in data["watched_buses"])
                    if "ignored_errors" in data:
                        IGNORED_SPZ_ERRORS = set(str(x) for x in data["ignored_errors"])
                    if "admin_locks" in data and isinstance(data["admin_locks"], dict):
                        for k, v in data["admin_locks"].items():
                            if isinstance(v, dict) and v.get("spz") and str(k) not in ADMIN_SPZ_LOCKS:
                                ADMIN_SPZ_LOCKS[str(k)] = v
                                ADMIN_SPZ_LOCKS[k] = v
        except Exception:
            pass


def _persist_bus_admin_state(bus_id, c: dict):
    """Synchronizuje okamžitě úpravy vozu z admin akce do SQLite spz_cache_local a invaliduje historii cache."""
    if not c:
        return
    try:
        _HISTORIE_RECORDS_CACHE["ts"] = 0
        _HISTORIE_VEHICLES_CACHE["ts"] = 0
    except Exception:
        pass
    try:
        from local_db import local_spz_upsert
        local_spz_upsert([{
            "bus_id": str(bus_id),
            "spz": str(c.get("spz") or "Aktivní hledání"),
            "linka": str(c.get("line") or ""),
            "lat": c.get("lat"),
            "lng": c.get("lng"),
            "spz_verified": 1 if c.get("spz_verified") else 0,
            "admin_verified": 1 if c.get("admin_spz_verified") else 0,
            "admin_flag": 1 if c.get("admin_flag") else 0,
            "manual_spz": 1 if c.get("manual_spz") else 0,
            "is_locked_by_admin": 1 if c.get("is_locked_by_admin") else 0,
            "trip_id": c.get("trip_id") or "",
            "color_class": c.get("color_class") or "",
            "status_text": c.get("status") or "",
            "admin_note": c.get("admin_note") or "",
            "admin_driver": c.get("admin_driver") or "",
            "updated_at": datetime.now(ZoneInfo("Europe/Prague")).isoformat(),
            "vehicle_type": c.get("vehicle_type") or "",
            "real_linka_spoj": c.get("real_linka_spoj") or "",
            "spoj_num": c.get("spoj_num") or "",
            "offline_since_time": c.get("offline_since_time") or "",
            "parked_since": c.get("parked_since") or 0
        }])
    except Exception:
        pass
    _save_spz_settings()

_LAST_SPZ_SETTINGS_DB = {}  # setting_key -> naposledy uložená hodnota (zapisuje se jen to, co se opravdu změnilo)

def _save_spz_settings(db_client=None):
    with _BUS_CACHE_LOCK:
        safe_locks = {str(k): v for k, v in ADMIN_SPZ_LOCKS.items() if isinstance(v, dict) and v.get("spz")}
        payload = {
            "position_source_mode": POSITION_SOURCE_MODE,
            "auto_resolve": AUTO_RESOLVE_SPZ,
            "watched_buses": list(WATCHED_SPZ_BUSES),
            "ignored_errors": list(IGNORED_SPZ_ERRORS),
            "spz_metadata": dict(SPZ_METADATA),
            "admin_locks": safe_locks
        }
    try:
        _atomic_json_dump(_SPZ_SETTINGS_PATH, payload, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[SPZ-SETTINGS] Save err: {e}", flush=True)

    # Uložení do D1 tabulky settings (jen při reálné změně a mimo nouzový režim Tier 2)
    try:
        from cloudflare_d1 import get_d1_protection_tier
        if get_d1_protection_tier() >= 2 and db_client is None:
            return
    except Exception:
        pass
    try:
        meta_json = json.dumps(SPZ_METADATA, ensure_ascii=False, sort_keys=True)
        locks_json = json.dumps(safe_locks, ensure_ascii=False, sort_keys=True)
        db_c = db_client
        if not db_c and "get_db_client" in globals():
            db_c = get_db_client()
        if db_c:
            for s_key, s_val in (("spz_metadata", meta_json), ("admin_spz_locks", locks_json), ("map_position_source_mode", POSITION_SOURCE_MODE)):
                if db_client is None and _LAST_SPZ_SETTINGS_DB.get(s_key) == s_val:
                    continue
                db_c.table("settings").upsert({"setting_key": s_key, "setting_value": s_val}).execute()
                _LAST_SPZ_SETTINGS_DB[s_key] = s_val
    except Exception:
        pass

def get_spz_metadata(spz: str) -> dict:
    k = normalize_spz_key(spz)
    if not k:
        return {}
    return SPZ_METADATA.get(k, {})

def bind_bus_to_spz_metadata(c: dict, spz: str):
    """Automaticky přiřadí jméno řidiče a poznámku z SPZ_METADATA k vozu. Cestují výhradně s danou SPZ."""
    if not c:
        return
    norm = normalize_spz_key(spz)
    if not norm:
        # Pokud SPZ momentálně chybí (např. dočasný výpadek), nemaž řidiče/poznámku (mohl nastat dočasný lag telemetrie)
        return
    meta = SPZ_METADATA.get(norm)
    bid = str(c.get("id") or "")
    if meta:
        c["admin_driver"] = meta.get("driver", "") or ""
        c["admin_note"] = meta.get("note", "") or ""
        for k_bid in (bid, int(bid) if bid.isdigit() else None):
            if k_bid in ADMIN_SPZ_LOCKS:
                ADMIN_SPZ_LOCKS[k_bid]["admin_driver"] = c["admin_driver"]
                ADMIN_SPZ_LOCKS[k_bid]["admin_note"] = c["admin_note"]
    else:
        # SPZ nemá v metadatech žádného řidiče ani poznámku (byla smazána v administraci nebo ještě nebyla zadána)
        c["admin_driver"] = ""
        c["admin_note"] = ""
        for k_bid in (bid, int(bid) if bid.isdigit() else None):
            if k_bid in ADMIN_SPZ_LOCKS:
                ADMIN_SPZ_LOCKS[k_bid]["admin_driver"] = ""
                ADMIN_SPZ_LOCKS[k_bid]["admin_note"] = ""

def set_spz_metadata(spz: str, driver: str = None, note: str = None, admin_nick: str = "Admin"):
    """Uloží jméno řidiče a poznámku pevně k SPZ (cestují s touto SPZ). Jméno řidiče může být na více vozech současně."""
    k = normalize_spz_key(spz)
    if not k:
        return
    entry = SPZ_METADATA.get(k, {})
    disp = format_spz_display(spz) or str(spz).strip()
    entry["spz"] = disp

    drv_str = str(driver).strip() if driver is not None else entry.get("driver", "")
    note_str = str(note).strip() if note is not None else entry.get("note", "")

    # Pokud jsou oba prázdné (nebo byly smazány), provést kompletní smazání metadat
    if not drv_str and not note_str:
        delete_spz_metadata(spz, field="all", admin_nick=admin_nick)
        return

    # Pokud byl driver zadán jako prázdný, zajistit smazání řidiče v cache/zámcích
    if driver is not None and not drv_str:
        delete_spz_metadata(spz, field="driver", admin_nick=admin_nick)

    # Pokud byla note zadána jako prázdná, zajistit smazání poznámky v cache/zámcích
    if note is not None and not note_str:
        delete_spz_metadata(spz, field="note", admin_nick=admin_nick)

    entry["driver"] = drv_str
    entry["note"] = note_str
    entry["updated_at"] = get_prague_time().strftime("%d.%m.%Y %H:%M")
    entry["updated_by"] = admin_nick
    SPZ_METADATA[k] = entry
    _save_spz_settings()

    # Synchronizace do lokální SQLite DB
    try:
        from local_db import local_spz_metadata_save
        local_spz_metadata_save(k, disp, entry.get("driver", ""), entry.get("note", ""), entry["updated_at"], admin_nick)
    except Exception:
        pass

    # Synchronizace do aktivních vozů na mapě s touto SPZ
    for bid, c in safe_bus_cache_items():
        if normalize_spz_key(c.get("spz")) == k or str(c.get("id")) == k:
            if driver is not None:
                c["admin_driver"] = entry.get("driver", "")
            if note is not None:
                c["admin_note"] = entry.get("note", "")

    # Sync do zámků
    for bid, lk in safe_admin_locks_items():
        if normalize_spz_key(lk.get("spz")) == k or str(bid) == k:
            if driver is not None:
                lk["admin_driver"] = entry.get("driver", "")
            if note is not None:
                lk["admin_note"] = entry.get("note", "")

    # Synchronizace do Supabase spz_cache
    try:
        db_c = get_db_client() if "get_db_client" in globals() else None
        if db_c:
            update_payload = {}
            if driver is not None:
                update_payload["admin_driver"] = entry.get("driver", "")
            if note is not None:
                update_payload["admin_note"] = entry.get("note", "")
            if update_payload:
                try:
                    db_c.table("spz_cache").update(update_payload).eq("spz", disp).execute()
                except Exception:
                    pass
                try:
                    db_c.table("spz_cache").update(update_payload).eq("spz", k).execute()
                except Exception:
                    pass
                for obid, oc in safe_bus_cache_items():
                    if normalize_spz_key(oc.get("spz")) == k or str(obid) == k:
                        try:
                            db_c.table("spz_cache").update(update_payload).eq("bus_id", str(obid)).execute()
                        except Exception:
                            pass
    except Exception:
        pass

def delete_spz_metadata(spz: str, field: str = "all", admin_nick: str = "Admin"):
    """Smaže řidiče, poznámku nebo obojí pro danou SPZ a vymaže je i na živé mapě a v zámcích."""
    k = normalize_spz_key(spz)
    if not k:
        return
    now_str = get_prague_time().strftime("%d.%m.%Y %H:%M")
    if field == "driver":
        if k in SPZ_METADATA:
            SPZ_METADATA[k]["driver"] = ""
            SPZ_METADATA[k]["updated_at"] = now_str
            SPZ_METADATA[k]["updated_by"] = admin_nick
            if not SPZ_METADATA[k].get("note"):
                SPZ_METADATA.pop(k, None)
    elif field == "note":
        if k in SPZ_METADATA:
            SPZ_METADATA[k]["note"] = ""
            SPZ_METADATA[k]["updated_at"] = now_str
            SPZ_METADATA[k]["updated_by"] = admin_nick
            if not SPZ_METADATA[k].get("driver"):
                SPZ_METADATA.pop(k, None)
    else:  # "all"
        SPZ_METADATA.pop(k, None)

    _save_spz_settings()

    # Synchronizace do lokální SQLite DB
    try:
        from local_db import local_spz_metadata_delete
        local_spz_metadata_delete(k, field=field, updated_at=now_str, updated_by=admin_nick)
    except Exception:
        pass

    # Synchronizace do zámků ADMIN_SPZ_LOCKS (aby se řidič/poznámka nevracely ze zámků)
    for lk_bid, lk in list(ADMIN_SPZ_LOCKS.items()):
        if normalize_spz_key(lk.get("spz")) == k or str(lk_bid) == k:
            if field in ("driver", "all"):
                lk["admin_driver"] = ""
            if field in ("note", "all"):
                lk["admin_note"] = ""

    # Synchronizace do Supabase spz_cache (aby se po restartu/ghost reconnectu nevrátil starý řidič)
    try:
        db_c = get_db_client() if "get_db_client" in globals() else None
        if db_c:
            disp = format_spz_display(spz) or spz
            update_payload = {}
            if field in ("driver", "all"):
                update_payload["admin_driver"] = ""
            if field in ("note", "all"):
                update_payload["admin_note"] = ""
            if update_payload:
                try:
                    db_c.table("spz_cache").update(update_payload).eq("spz", disp).execute()
                except Exception:
                    pass
                try:
                    db_c.table("spz_cache").update(update_payload).eq("spz", k).execute()
                except Exception:
                    pass
                for obid, oc in safe_bus_cache_items():
                    if normalize_spz_key(oc.get("spz")) == k or str(obid) == k:
                        try:
                            db_c.table("spz_cache").update(update_payload).eq("bus_id", str(obid)).execute()
                        except Exception:
                            pass
    except Exception as e_sb_del:
        print(f"[SPZ-META] Supabase cache delete err: {e_sb_del}", flush=True)

    # Okamžitě vymazat na aktivních vozech na mapě
    for bid, c in safe_bus_cache_items():
        if normalize_spz_key(c.get("spz")) == k or str(c.get("id")) == k:
            if field in ("driver", "all"):
                c["admin_driver"] = ""
            if field in ("note", "all"):
                c["admin_note"] = ""

    # Vymazat v zámcích
    for bid, lk in safe_admin_locks_items():
        if normalize_spz_key(lk.get("spz")) == k or str(bid) == k:
            if field in ("driver", "all"):
                lk["admin_driver"] = ""
            if field in ("note", "all"):
                lk["admin_note"] = ""

_load_spz_settings()

# ── GTFS zastavky v pameti ───────────────────────────────────────────────────
GTFS_LOADED    = False
GTFS_STOPS     = []          # list of (name, lat, lon)
GTFS_NAME_IDX  = {}          # norm_name -> [indexy]
GTFS_GRID      = {}          # (lat_bucket, lon_bucket) -> [indexy]
GTFS_GRID_SZ   = 0.01        # ~1.1km dlazdice
GTFS_STOP_CNT  = 0
GTFS_TOKENS    = []           # parallel list k GTFS_STOPS: frozenset slov v nazvu
GTFS_TOKEN_IDX = {}           # slovo -> [indexy do GTFS_STOPS] (invertovany index pro rychly fuzzy hledani)
GTFS_MODES     = []           # parallel list k GTFS_STOPS: 'bus'/'train'/'mixed'/None
GTFS_LINES     = []           # parallel list k GTFS_STOPS: list of route short names (napr. ['490','496']) or []

# ── Rezim "Nastaveni tras" (NT) - rucni opravy poloh zastavek ────────────────
# STOP_OVERRIDES ma VZDY prednost pred GTFS - kdyz admin v NT rezimu rucne
# presune bod a ulozi, system uz tu zastavku nikdy znovu nehleda v GTFS/
# Nominatim, jen pouzije ulozenou polohu. Persistuje se do Supabase tabulky
# 'stop_overrides', aby to preziv restart workeru.
STOP_OVERRIDES = {}           # norm_name -> {"lat":, "lng":, "name": puvodni zobrazovany nazev}
# CONFIDENCE_LOG si pamatuje, s jakou jistotou se naposled kazda zastavka
# nasla (exact/fuzzy/geocoded/none/manual) - pri pruchodu trasy v
# api_bus_route. NT rezim podle toho zvyrazni "podezrele" body, at je admin
# vidi rovnou, bez nutnosti proklikavat kazdou trasu zvlast.
CONFIDENCE_LOG = {}           # norm_name -> {"confidence":, "name":}

cj     = http.cookiejar.CookieJar()
_pvvd_ssl_ctx = ssl.create_default_context()
_pvvd_ssl_ctx.check_hostname = False
_pvvd_ssl_ctx.verify_mode = ssl.CERT_NONE
opener = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(cj),
    urllib.request.HTTPSHandler(context=_pvvd_ssl_ctx),
)


def get_prague_time():
    try:
        return datetime.now(ZoneInfo('Europe/Prague')).replace(tzinfo=None)
    except Exception:
        return datetime.now()

def get_internet_prague_time():
    """Ziska presny cas z internetu, fallback na lokalni po 2s timeoutu."""
    try:
        import urllib.request
        import json
        req = urllib.request.Request("http://worldtimeapi.org/api/timezone/Europe/Prague", headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=2.0) as response:
            data = json.loads(response.read().decode('utf-8'))
            if "datetime" in data:
                return data["datetime"]
    except Exception as e:
        print(f"[TIME API ERROR] Nelze ziskat cas z internetu: {e}")
    return datetime.now(ZoneInfo('Europe/Prague')).isoformat()


STATE_FILE = "idpk_vehicles_state.json"

def remove_accents(text: str) -> str:
    if not text:
        return ""
    return "".join(
        c for c in unicodedata.normalize("NFD", str(text).lower())
        if unicodedata.category(c) != "Mn"
    )

def normalize_line(line_raw: str) -> str:
    """Sjednotí formát linky (např. '490722' a '722' -> '722')."""
    if not line_raw:
        return ""
    digits = "".join(ch for ch in str(line_raw) if ch.isdigit())
    if len(digits) == 6 and digits[0] in "123456789":
        return str(int(digits[-3:]))  # '490722' -> '722'
    if digits:
        v = int(digits)
        if v == 0:
            return ""
        return str(v)
    return str(line_raw).strip()

def full_line_number(line_raw) -> str:
    """Celé 6místné licenční číslo linky, jinak prázdný řetězec (poslední trojčíslí není v ČR unikátní)."""
    digits = "".join(ch for ch in str(line_raw or "").split("/")[0] if ch.isdigit())
    return digits if len(digits) == 6 else ""

def is_valid_vehicle_type(vt: str) -> bool:
    """Ověří, zda text představuje skutečný model vozidla (např. Setra, Crossway, SOR, Bus Design Sprinter),
    a nikoliv pouze provozní oblast z Arrivy (např. Plzeňsko, Klatovsko, Praha a Střední Čechy)
    ani pouhé evidenční číslo / číslo vozu z PVVD či cizích krajů (např. 9599 nebo 'Vozidlo 9599')."""
    if not vt or not isinstance(vt, str):
        return False
    v = vt.strip()
    if len(v) < 3:
        return False
    v_norm = "".join(
        c for c in unicodedata.normalize("NFD", v.lower())
        if unicodedata.category(c) != "Mn"
    ).strip()
    # Odfiltrujeme pouze čisté neznámé hodnoty
    if v_norm in ("neznamy", "neznama", "nezjisteno", "nezname", "unknown", "none", "null", "-", "?", "undefined"):
        return False

    # Odfiltrujeme čistá evidenční čísla a tvary jako "9599", "vozidlo 9599", "vuz 1234", "ev. č. 9599" z PVVD
    if v_norm.isdigit():
        return False
    import re
    if re.match(r'^(vozidlo|vuz|bus|ev\.?\s*c\.?)\s*\d+$', v_norm):
        return False

    # Provozní oblasti z Arriva GraphQL feedu (kde pole type obsahuje oblast, např. 'Plzeňsko', 'Praha a Střední Čechy')
    arriva_regions = {
        "plzensko", "klatovsko", "domazlicko", "tachovsko", "rokycansko",
        "susicko", "stribrsko", "kralovicko", "nepomucko", "presticko",
        "praha a stredni cechy", "stredni cechy", "stredocesko", "kralovehradecko a pardubicko",
        "kladno", "ceska republika", "oblast"
    }
    if v_norm in arriva_regions:
        return False

    return True

def sanitize_vehicle_type(vt: str) -> str:
    """Vrátí validní model vozidla nebo prázdný řetězec."""
    if not vt:
        return ""
    vt_str = str(vt).strip()
    return vt_str if is_valid_vehicle_type(vt_str) else ""

def get_db_client():
    try:
        import turso_db
        return turso_db.get_turso_db()
    except Exception as e:
        print(f"[MAPA TURSO ERROR] {e}", flush=True)
        return None

class BusFusionEngine:
    def __init__(self, state_file=STATE_FILE):
        self.state_file = state_file
        self.alt_state_file = "vehicle_state.json"
        self.registry_by_pvvd = {}  # pvvd_id -> vehicle_dict
        self.parked_by_spz = {}     # spz -> vehicle_dict (pro zaparkované vozy s SPZ)
        self.parked_by_pvvd = {}    # pvvd_id -> vehicle_dict (pro zaparkované vozy)
        self.last_db_save = 0
        self.evidence = {}          # viz spz_evidence
        self.load_state()

    def load_state(self, db_client=None):
        loaded_from_db = False
        db_c = db_client or get_db_client()
        if db_c:
            try:
                res = db_c.table("settings").select("setting_value").eq("setting_key", "parked_buses_state").execute()
                if res.data and res.data[0].get("setting_value"):
                    raw = res.data[0]["setting_value"]
                    data = json.loads(raw) if isinstance(raw, str) else raw
                    if isinstance(data, dict):
                        self.registry_by_pvvd = data.get("registry_by_pvvd", {}) or {}
                        self.parked_by_spz = data.get("parked_by_spz", {}) or {}
                        self.parked_by_pvvd = data.get("parked_by_pvvd", {}) or {}
                        loaded_from_db = True
                        print(f"[FUSION-DB] Úspěšně obnoven stav z DB (Supabase): {len(self.parked_by_pvvd)} zaparkovaných, {len(self.registry_by_pvvd)} v registru.", flush=True)
            except Exception as e_db:
                print(f"[FUSION-DB-WARN] Nepodařilo se načíst stav ze Supabase: {e_db}", flush=True)

        if not loaded_from_db:
            target = self.state_file if os.path.exists(self.state_file) else (self.alt_state_file if os.path.exists(self.alt_state_file) else None)
            if target:
                try:
                    with open(target, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        self.registry_by_pvvd = data.get("registry_by_pvvd", {}) or {}
                        self.parked_by_spz = data.get("parked_by_spz", {}) or {}
                        self.parked_by_pvvd = data.get("parked_by_pvvd", {}) or {}
                        print(f"[FUSION] Načten stav ze souboru {target}: {len(self.registry_by_pvvd)} vozů v registru, {len(self.parked_by_spz)} zaparkovaných.", flush=True)
                except Exception as e:
                    print(f"[WARN] Nepodařilo se načíst stav: {e}", flush=True)

        # Dočasná (záporná) ID cizích spojů po restartu nic neznamenají
        self.registry_by_pvvd = {k: v for k, v in self.registry_by_pvvd.items() if not str(k).startswith("-")}
        self.parked_by_pvvd = {k: v for k, v in self.parked_by_pvvd.items() if not str(k).startswith("-")}
        self.parked_by_spz = {k: v for k, v in self.parked_by_spz.items() if not str((v or {}).get("pvvd_id") or "").startswith("-")}

        # Sanitizuj načtené typy vozidel a ujisti se, že mají offline_since_time a parked_since
        now_ts = int(time.time())
        for reg in [self.registry_by_pvvd, self.parked_by_spz, self.parked_by_pvvd]:
            for r in reg.values():
                if isinstance(r, dict):
                    if "vehicle_type" in r:
                        r["vehicle_type"] = sanitize_vehicle_type(r.get("vehicle_type"))
                    p_since = r.get("parked_since") or r.get("last_seen")
                    if p_since:
                        r["parked_since"] = p_since
                        if not r.get("offline_since_time"):
                            try:
                                r["offline_since_time"] = datetime.fromtimestamp(p_since).strftime('%H:%M')
                            except Exception:
                                pass

    def save_state(self, db_client=None, force_db=False):
        now_ts = time.time()
        # Throttlovat diskový zápis na každých 60s (pokud není force_db), aby nebrzdil hlavní smyčku telemetrie
        if not force_db and (now_ts - getattr(self, "last_disk_save", 0)) < 60.0:
            return
        self.last_disk_save = now_ts
        payload = {
            "registry_by_pvvd": self.registry_by_pvvd,
            "parked_by_spz": self.parked_by_spz,
            "parked_by_pvvd": self.parked_by_pvvd,
            "saved_at": int(now_ts)
        }
        for path in [self.state_file, self.alt_state_file]:
            try:
                _atomic_json_dump(path, payload, ensure_ascii=False)
            except Exception as e:
                print(f"[WARN] Nepodařilo se uložit stav do {path}: {e}", flush=True)

        # Supabase zápis s throttlingem (pokud není aktivní EGRESS_SAVE_MODE)
        try:
            import main as _main_mod
            if getattr(_main_mod, 'EGRESS_SAVE_MODE', False) and not force_db:
                return
        except Exception:
            pass

        try:
            from cloudflare_d1 import get_d1_protection_tier
            _map_d1_tier = get_d1_protection_tier()
        except Exception:
            _map_d1_tier = 0

        if _map_d1_tier >= 2:
            return

        _save_interval = 3600.0 if _map_d1_tier >= 1 else 900.0
        if force_db or (now_ts - getattr(self, "last_db_save", 0)) >= _save_interval:
            db_c = db_client or get_db_client()
            if db_c:
                def _do_db_save(p_load, cur_ts):
                    try:
                        self.last_db_save = cur_ts
                        db_c.table("settings").upsert({
                            "setting_key": "parked_buses_state",
                            "setting_value": json.dumps(p_load, ensure_ascii=False)
                        }).execute()
                    except Exception:
                        pass
                threading.Thread(target=_do_db_save, args=(payload, now_ts), daemon=True).start()

    def filter_pvvd_buses(self, raw_pvvd: list) -> list:
        filtered = []
        for p in raw_pvvd:
            p_id = str(p.get("id", "0"))
            raw_line = str(p.get("text") or p.get("line") or "").strip()
            traction = str(p.get("traction") or "BUS").upper()

            # Vyloučit vlaky
            if is_train_vehicle(p_id, line=raw_line, traction=traction):
                continue

            # Filtrovat PMDP (MHD Plzeň - linky 1-99), ale ponechat manipulační jízdy
            digits = "".join(ch for ch in raw_line if ch.isdigit())
            if digits:
                val = int(digits)
                if 1 <= val <= 99 and len(digits) <= 2:
                    continue

            filtered.append(p)
        return filtered

    def filter_arriva_buses(self, raw_arriva: list) -> list:
        filtered = []
        for a in raw_arriva:
            if str(a.get("mainType", "")).upper() == "TRAIN":
                continue
            # Arriva mimo Plzeňsko slouží jen k párování cizích linek (viz _foreign v merge_sources)
            a_type = str(a.get("type", "")).strip().lower()
            spz = (a.get("spz") or "").strip()
            if not spz or spz.upper() in ("NEZNÁMÁ", "NEZNAMA", "NONE", "?", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI"):
                continue
            try:
                lat = float(a.get("lat") or a.get("latitude") or 0)
                lng = float(a.get("lng") or a.get("longitude") or 0)
                if lat == 0 or lng == 0:
                    continue
                delay = int(a.get("delay") or 0)
            except (ValueError, TypeError):
                continue
            filtered.append({
                "spz": spz,
                "lat": lat,
                "lng": lng,
                "bearing": a.get("angle"),
                "line": a.get("linkNumber") or a.get("linkNumberAlias") or "",
                "finalStopName": a.get("destinationName") or a.get("finalStopName") or "",
                "delay": delay,
                "type": a.get("type") or "",
                "_foreign": bool(a_type and a_type not in ("plzeňsko", "plzensko"))
            })
        return filtered

    def spz_evidence(self, key, spz_norm, lat, lng, need_sec, need_pts):
        """Dlouhodobý důkaz pro SPZ: True až když shoda trvá need_sec sekund a Arriva mezitím poslala
        alespoň need_pts různých poloh (stejná stará poloha opakovaná každou vteřinu se nepočítá)."""
        now_ts = time.time()
        ev = self.evidence.get(key)
        if not ev or ev["spz"] != spz_norm or now_ts - ev["last"] > 180:
            ev = self.evidence[key] = {"spz": spz_norm, "since": now_ts, "last": now_ts, "pts": set()}
        ev["last"] = now_ts
        ev["pts"].add((round(float(lat), 4), round(float(lng), 4)))
        return now_ts - ev["since"] >= need_sec and len(ev["pts"]) >= need_pts

    def forget_vehicle(self, p_id):
        """Zapomene dočasné ID cizího spoje – další vůz, který ho dostane, nesmí zdědit SPZ ani typ."""
        self.registry_by_pvvd.pop(p_id, None)
        rec = self.parked_by_pvvd.pop(p_id, None)
        if rec and rec.get("spz") and self.parked_by_spz.get(rec["spz"]) is rec:
            self.parked_by_spz.pop(rec["spz"], None)
        self.evidence.pop(p_id, None)
        self.evidence.pop(f"away:{p_id}", None)

    def merge_sources(self, raw_pvvd: list, raw_arriva: list, admin_locks: dict = None, source_mode: str = None) -> list:
        now = int(time.time())
        admin_locks = admin_locks or {}
        if not source_mode:
            source_mode = POSITION_SOURCE_MODE

        # O(1) rychlý lookup admin zámků podle normované SPZ (zabraňuje milionům opakovaných regex skenů v cyklu)
        admin_locked_spz_map = {}
        for lk_id, lk in admin_locks.items():
            s = lk.get("spz")
            if s:
                k = normalize_spz_key(s)
                if k:
                    admin_locked_spz_map[k] = str(lk_id)

        pvvd_buses = self.filter_pvvd_buses(raw_pvvd)
        arriva_buses = self.filter_arriva_buses(raw_arriva)
        arriva_spz_set = set()
        for a in arriva_buses:
            a["_norm_spz"] = normalize_spz_key(a.get("spz"))
            a["_norm_line"] = normalize_line(a.get("line", ""))
            a["_full_line"] = full_line_number(a.get("line", ""))
            if a["_norm_spz"]:
                arriva_spz_set.add(a["_norm_spz"])
        arriva_by_norm = {a["_norm_spz"]: a for a in arriva_buses if a["_norm_spz"]}

        candidates = []

        # 1. Vytvoření skórovací matice pro všechny dvojice (PVVD x Arriva)
        for p in pvvd_buses:
            p_id = str(p["id"])
            p_line = normalize_line(p.get("text") or p.get("line") or "")
            p_full = full_line_number(p.get("text") or p.get("line") or "")
            p_dest = remove_accents(p.get("finalStopName") or "")

            # Stejné dočasné ID, ale jiná linka = už jiný cizí vůz
            if p_id.startswith("-") and p_id in self.registry_by_pvvd and \
                    normalize_line(self.registry_by_pvvd[p_id].get("last_valid_line") or "") != p_line:
                self.forget_vehicle(p_id)
                GLOBAL_BUS_CACHE.pop(p_id, None)
            p_lat = float(p.get("lat") or 0)
            p_lng = float(p.get("lng") or 0)
            p_delay = p.get("delay")
            in_depot_now = bool(_check_depot_zones(p_lat, p_lng)[0]) if (p_lat and p_lng) else False

            # Pokud má admin zámek, NIKDY nepřepisujeme SPZ naslepo a zkontrolujeme případný nesoulad / výměnu SPZ na Arrivě
            if p_id in admin_locks:
                lk = admin_locks[p_id]
                lk_spz = lk.get("spz") if isinstance(lk, dict) else str(lk)
                lk_spz_norm = normalize_spz_key(lk_spz) if lk_spz else ""
                if lk_spz and p_lat and p_lng and not in_depot_now:
                    # Kandidát musí jet stejnou linku, stejným směrem a blízko. Pouhá blízkost (nádraží, protijedoucí vůz) nestačí!
                    # A pokud Arriva vidí uzamčenou SPZ na téže lince poblíž, zámek je správně a nic se nehledá.
                    found_arr = None
                    own = arriva_by_norm.get(lk_spz_norm)
                    own_ok = bool(own and p_line and own["_norm_line"] == p_line and haversine_m(p_lat, p_lng, own["lat"], own["lng"]) <= 4500.0)
                    if p_line and not own_ok:
                        best_d = 800.0
                        for a in arriva_buses:
                            if a["_norm_line"] != p_line or (p_full and a["_full_line"] and a["_full_line"] != p_full) or (a["_foreign"] and not p_full):
                                continue
                            d_a = haversine_m(p_lat, p_lng, a["lat"], a["lng"])
                            if d_a <= best_d and are_destinations_compatible(p.get("finalStopName"), a["finalStopName"])[0] \
                                    and is_bearing_compatible(p.get("azm"), a.get("bearing")):
                                best_d, found_arr = d_a, a
                    if found_arr:
                        a_spz = found_arr.get("spz")
                        a_spz_norm = found_arr.get("_norm_spz") or normalize_spz_key(a_spz)
                        if a_spz and a_spz_norm and a_spz_norm != lk_spz_norm:
                            tr = SPZ_MISMATCH_TRACKER.setdefault(p_id, {"diff_spz": a_spz, "count": 0, "alerted": False})
                            if tr["diff_spz"] == a_spz:
                                tr["count"] += 1
                                old_spz_absent = bool(lk_spz_norm and lk_spz_norm not in arriva_spz_set)
                                not_locked_elsewhere = (a_spz_norm not in admin_locked_spz_map or admin_locked_spz_map[a_spz_norm] == p_id)

                                # Výměna SPZ až po 10 minutách souvislé společné jízdy (dřív stačily 3 vteřiny a kdokoli do 350 m)
                                _do_auto = (
                                    self.spz_evidence(p_id, a_spz_norm, found_arr["lat"], found_arr["lng"], 600, 6)
                                    and not_locked_elsewhere
                                    and (bool(AUTO_RESOLVE_SPZ) or old_spz_absent)
                                )
                                if _do_auto:
                                    old_lk_spz = lk_spz
                                    if isinstance(lk, dict):
                                        lk["spz"] = a_spz
                                    else:
                                        admin_locks[p_id] = {"spz": a_spz, "is_locked_by_admin": True}
                                    if p_id in ADMIN_SPZ_LOCKS and isinstance(ADMIN_SPZ_LOCKS[p_id], dict):
                                        ADMIN_SPZ_LOCKS[p_id]["spz"] = a_spz
                                    if lk_spz_norm in admin_locked_spz_map and admin_locked_spz_map[lk_spz_norm] == p_id:
                                        del admin_locked_spz_map[lk_spz_norm]
                                    admin_locked_spz_map[a_spz_norm] = p_id
                                    self.registry_by_pvvd.setdefault(p_id, {})["locked_spz"] = a_spz
                                    self.registry_by_pvvd[p_id]["spz"] = a_spz
                                    SPZ_MISMATCH_TRACKER[p_id] = {"diff_spz": a_spz, "count": 0, "alerted": False}
                                    try:
                                        from cloudflare_d1 import get_d1_client as get_d1
                                        get_d1().execute(
                                            "UPDATE spz_registry SET spz = ?, spz_display = ?, conflict_detected = 0, conflict_spz = '', updated_at = ? WHERE bus_id = ?",
                                            [a_spz, format_spz_display(a_spz), datetime.now(ZoneInfo("Europe/Prague")).isoformat(), str(p_id)]
                                        )
                                    except Exception:
                                        pass
                                    try:
                                        _save_spz_settings()
                                    except Exception:
                                        pass
                                    try:
                                        log_spz_change(p_id, old_lk_spz, a_spz, reason="arriva_spz_replaced", admin_note="Full Auto Mode: automatická aktualizace po výměně SPZ na Arriva mapě")
                                    except Exception:
                                        pass
                                    try:
                                        log_automation_action(
                                            "spz_change",
                                            p_id,
                                            f"Full Auto: SPZ #{p_id} změněna {old_lk_spz} -> {a_spz}",
                                            f"Linka {p_line or '?'} · ověřeno na Arrivě ({tr['count']}×)",
                                            spz=a_spz,
                                        )
                                    except Exception:
                                        pass
                                elif tr["count"] >= 120 and not tr.get("alerted"):
                                    tr["alerted"] = True
                                    try:
                                        from cloudflare_d1 import get_d1_client as get_d1
                                        get_d1().execute("UPDATE spz_registry SET conflict_detected = 1, conflict_spz = ? WHERE bus_id = ?", [a_spz, str(p_id)])
                                    except Exception:
                                        pass
                                    try:
                                        log_automation_action(
                                            "admin_spz_conflict",
                                            p_id,
                                            f"Nesoulad Admin SPZ #{p_id}: {lk_spz} vs Arriva {a_spz}",
                                            f"Linka {p_line or '?'} · čeká na schválení adminem",
                                            spz=a_spz,
                                        )
                                    except Exception:
                                        pass
                                    if not AUTO_RESOLVE_SPZ:
                                        try:
                                            from main import send_log
                                            send_log("⚠️ Nesoulad SPZ (opakovaně na Arriva mapě)",
                                                     f"**Vůz ID:** `{p_id}`\n**Linka:** {p_line or '?'}\n**Adminem uzamčená SPZ:** `{lk_spz}`\n**Arriva detekuje:** `{a_spz}`\nℹ️ *Admin zámek zůstává aktivní, SPZ nebyla automaticky přepsána.*",
                                                     0xf59e0b)
                                        except Exception:
                                            pass
                            else:
                                tr["diff_spz"] = a_spz
                                tr["count"] = 1
                                tr["alerted"] = False
                        else:
                            if p_id in SPZ_MISMATCH_TRACKER:
                                SPZ_MISMATCH_TRACKER[p_id]["count"] = 0
                                SPZ_MISMATCH_TRACKER[p_id]["alerted"] = False
                continue

            # Vůz stojící ve vozovně bez aktivní linky NIKDY nepárujeme podle GPS blízkosti (zabraňuje prohození SPZ vedle stojících busů)
            if in_depot_now and not p_line:
                continue

            prev_record = self.registry_by_pvvd.get(p_id, {})
            prev_spz = prev_record.get("locked_spz") or prev_record.get("spz")

            # Protidůkaz: Arriva vidí naši SPZ dlouhodobě jezdit na jiné lince daleko odsud -> SPZ je špatně, uvolnit
            own = arriva_by_norm.get(normalize_spz_key(prev_spz)) if prev_spz else None
            if own and p_line and own["_norm_line"] and own["_norm_line"] != p_line \
                    and haversine_m(p_lat, p_lng, own["lat"], own["lng"]) > 5000.0 \
                    and self.spz_evidence(f"away:{p_id}", own["_norm_spz"], own["lat"], own["lng"], 600, 6):
                log_automation_action("spz_change", p_id, f"SPZ {prev_spz} uvolněna z vozu #{p_id}",
                                      f"Arriva ji 10 minut vidí na lince {own['_norm_line']}, vůz jede linku {p_line}", spz=prev_spz)
                for k_spz in ("spz", "locked_spz", "spz_verified"):
                    prev_record.pop(k_spz, None)
                if p_id in GLOBAL_BUS_CACHE:
                    GLOBAL_BUS_CACHE[p_id].update({"spz": None, "spz_verified": False, "spz_locked": False, "spz_frozen": False})
                prev_spz = None

            for a in arriva_buses:
                a_spz = a["spz"]
                a_spz_norm = a.get("_norm_spz")
                # Pokud je tato SPZ zamčena administrátorem u jiného vozu, přeskočit (bleskový O(1) hash lookup)
                locked_owner = admin_locked_spz_map.get(a_spz_norm)
                if locked_owner and locked_owner != p_id:
                    continue

                a_line = a.get("_norm_line", "")

                # Hard filtr 1: Linka se musí shodovat (u 6místných celé číslo). Bez linky lze jen udržet dosavadní SPZ.
                is_sticky = bool(prev_spz and prev_spz == a_spz)
                same_line = bool(p_line and a_line and p_line == a_line)
                if (p_line and a_line and not same_line) or (p_full and a["_full_line"] and p_full != a["_full_line"]):
                    continue
                if a["_foreign"] and not (p_full and p_full == a["_full_line"]):
                    continue
                if not same_line and not is_sticky:
                    continue

                # Hard filtr 2: GPS vzdálenost
                # Arriva má pomalejší / skokovou aktualizaci GPS oproti PVVD (zpoždění 30-90s).
                dist = haversine_m(p_lat, p_lng, a["lat"], a["lng"])
                if dist > (4500.0 if is_sticky else 2500.0):
                    continue

                # Hard filtr 3: Nová SPZ nesmí jet do jiného cíle ani v protisměru
                if not is_sticky and not (are_destinations_compatible(p.get("finalStopName"), a["finalStopName"])[0]
                                          and is_bearing_compatible(p.get("azm"), a.get("bearing"))):
                    continue

                # Výpočet score (rozšířená škála pro pomalejší Arriva GPS)
                score = max(0.0, 100.0 - (dist / 35.0))
                if p_line and a_line and p_line == a_line:
                    score += 60.0

                # Shoda cílové zastávky / směru
                a_dest = remove_accents(a.get("finalStopName", ""))
                if p_dest and a_dest:
                    p_city = p_dest.split(",")[0].strip()
                    a_city = a_dest.split(",")[0].strip()
                    if p_city and a_city and (p_city in a_city or a_city in p_city):
                        score += 40.0

                # Podobné zpoždění (abs <= 3 min vzhledem k Arriva zpoždění telemetrie)
                if p_delay is not None and a.get("delay") is not None:
                    try:
                        if abs(int(p_delay) - int(a["delay"])) <= 3:
                            score += 15.0
                    except:
                        pass

                # Sticky bonus (držení SPZ z minulého cyklu pro stejné pvvd_id)
                if is_sticky:
                    score += 70.0

                if score >= 65.0:
                    candidates.append((score, dist, p_id, a_spz, a, is_sticky))

        # 2. Seřazení podle nejvyššího skóre a unikátní zámek 1:1
        candidates.sort(key=lambda x: x[0], reverse=True)
        assigned_pvvd = {}
        used_spz = set()
        used_spz_norm = set()

        # Admin zámky mají absolutní přednost
        for lk_bid, lk in admin_locks.items():
            lk_spz = (lk.get("spz") or "").strip()
            if lk_spz:
                assigned_pvvd[str(lk_bid)] = {
                    "spz": lk_spz,
                    "score": 999.0,
                    "dist_m": 0.0,
                    "admin": True,
                    "a_bus": None
                }
                used_spz.add(lk_spz)
                nk = normalize_spz_key(lk_spz)
                if nk:
                    used_spz_norm.add(nk)

        for score, dist, p_id, a_spz, a_bus, is_sticky in candidates:
            a_norm = normalize_spz_key(a_spz)
            if p_id not in assigned_pvvd and a_spz not in used_spz and (not a_norm or a_norm not in used_spz_norm):
                prev = self.registry_by_pvvd.get(p_id, {})
                if not is_sticky:
                    # Dva vozy téže linky u sebe: dokud to není jednoznačné, raději nic než hádat
                    if any((c[2] == p_id) != (c[3] == a_spz) and c[0] > score - 25.0
                           and c[2] not in assigned_pvvd and c[3] not in used_spz for c in candidates):
                        continue
                    # Vůz už SPZ má: vyměnit ji až po dlouhodobém důkazu
                    if prev.get("locked_spz") or prev.get("spz"):
                        need = (600, 6) if prev.get("spz_verified") else (120, 3)
                        if not self.spz_evidence(p_id, a_norm, a_bus["lat"], a_bus["lng"], *need):
                            continue
                        prev.pop("locked_spz", None)
                        prev["spz_verified"] = False
                assigned_pvvd[p_id] = {
                    "spz": a_spz,
                    "score": round(score, 1),
                    "dist_m": round(dist, 1),
                    "admin": False,
                    "a_bus": a_bus
                }
                used_spz.add(a_spz)
                if a_norm:
                    used_spz_norm.add(a_norm)

        # 3. Aktualizace aktivních vozidel z PVVD
        current_pvvd_ids = set()
        for p in pvvd_buses:
            p_id = str(p["id"])
            current_pvvd_ids.add(p_id)
            prev = self.registry_by_pvvd.get(p_id, {})

            p_lat = float(p.get("lat") or 0)
            p_lng = float(p.get("lng") or 0)
            in_depot_now = bool(_check_depot_zones(p_lat, p_lng)[0]) if (p_lat and p_lng) else False

            matched = assigned_pvvd.get(p_id)
            spz = None
            spz_verified = False
            spz_inherited = False

            if matched:
                spz = matched["spz"]
                same_as_prev = bool(prev.get("spz_verified") and (prev.get("locked_spz") or prev.get("spz")) == spz)
                if matched.get("admin") or same_as_prev or (
                        matched.get("score", 0) >= 110.0 and not in_depot_now
                        and self.spz_evidence(p_id, normalize_spz_key(spz), matched["a_bus"]["lat"], matched["a_bus"]["lng"], 60, 3)):
                    spz_verified = True
                    prev["locked_spz"] = spz
                else:
                    prev["spz"] = spz
            else:
                # Trvalá paměť vazeb (Sticky SPZ) - nikdy nepřiděluj duplicitní nebo cizí zamčenou SPZ!
                cand_prev = prev.get("locked_spz") or prev.get("spz")
                if not cand_prev:
                    if p_id in admin_locks and normalize_spz_key(admin_locks[p_id].get("spz")):
                        cand_prev = admin_locks[p_id].get("spz")
                    elif p_id in GLOBAL_BUS_CACHE and normalize_spz_key(GLOBAL_BUS_CACHE[p_id].get("spz")):
                        cand_prev = GLOBAL_BUS_CACHE[p_id].get("spz")
                if cand_prev:
                    cand_norm = normalize_spz_key(cand_prev)
                    is_taken = bool(cand_norm and (cand_norm in used_spz_norm or (cand_norm in admin_locked_spz_map and admin_locked_spz_map[cand_norm] != p_id)))
                    if is_taken:
                        prev.pop("locked_spz", None)
                        prev.pop("spz", None)
                        spz = None
                        spz_verified = False
                    else:
                        spz = cand_prev
                        used_spz.add(spz)
                        if cand_norm:
                            used_spz_norm.add(cand_norm)
                        spz_verified = prev.get("spz_verified", False)

            raw_line = str(p.get("text") or p.get("line") or "").strip()
            has_active_line = bool(raw_line and raw_line not in ("0", "-1", "None"))
            last_valid_line = raw_line if has_active_line else prev.get("last_valid_line", "Neznámá")

            status = "ACTIVE_LINE" if has_active_line else "MANIPULATION"

            locked_spz = spz if spz_verified else (prev.get("locked_spz") or (spz if (p_id in admin_locks or (p_id in GLOBAL_BUS_CACHE and GLOBAL_BUS_CACHE[p_id].get("spz_locked"))) else None))

            record = {
                "pvvd_id": p_id,
                "spz": spz,
                "lat": p_lat,
                "lng": p_lng,
                "current_line": raw_line if has_active_line else None,
                "last_valid_line": last_valid_line,
                "final_stop": p.get("finalStopName", ""),
                "delay": p.get("delay", 0),
                "color": p.get("color"),
                "vehicle_type": sanitize_vehicle_type((GLOBAL_BUS_CACHE.get(p_id) or {}).get("vehicle_type") or prev.get("vehicle_type", "")),
                "status": status,
                "last_seen": now,
                "parked_since": None,
                "locked_spz": locked_spz,
                "spz_verified": spz_verified,
                "spz_inherited": spz_inherited,
                "bearing": p.get("azm")
            }
            self.registry_by_pvvd[p_id] = record

            # Pokud tento vůz vyjel, vymažeme ho ze seznamu zaparkovaných (pouze pokud nemá admin lock)
            if spz:
                if spz in self.parked_by_spz:
                    del self.parked_by_spz[spz]
                # Smazat jakýkoliv starý zaparkovaný záznam pro tuto SPZ (nikdy nemaž admin lock!)
                to_del_p = [pid for pid, pr in self.parked_by_pvvd.items() if pr.get("spz") == spz and str(pid) not in admin_locks]
                for pid in to_del_p:
                    del self.parked_by_pvvd[pid]
            if p_id in self.parked_by_pvvd:
                del self.parked_by_pvvd[p_id]

        if source_mode == "pvvd":
            # === REŽIM PVVD (VÝCHOZÍ JEDNOTNÝ REŽIM) ===
            # Všechny živé polohy vozidel se berou VÝHRADNĚ z PVVD IDPK.
            # ŽÁDNÝ fallback na Arriva GPS, ŽÁDNÁ unmapped_arriva (zabraňuje duplicitním vozům jedoucím za sebou)!
            # PVVD a Arriva spolu nepřetržitě komunikují a vyměňují si SPZ, typ vozidla, JŘ, zpoždění a destinace.
            active_spzs = {r.get("spz") for r in self.registry_by_pvvd.values() if r.get("pvvd_id") in current_pvvd_ids and r.get("spz")}

            for p_id, rec in list(self.registry_by_pvvd.items()):
                if p_id not in current_pvvd_ids:
                    if p_id.startswith("-"):
                        continue  # cizí vůz odjel z dosahu PVVD, neparkuje (uklidí ho drop_finished_temporary_ids)
                    # Vůz odstavený mimo vozovnu držíme na mapě 24 hodin, ve vozovně 14 dní
                    gone_sec = now - (rec.get("parked_since") or rec.get("last_seen") or now)
                    if gone_sec > 86400 and (gone_sec > 14 * 86400 or DEPOT_ZONES_FROM_DB and not _check_depot_zones(rec.get("lat"), rec.get("lng"))[0]):
                        old_p = self.parked_by_pvvd.pop(p_id, None)
                        if old_p and self.parked_by_spz.get(old_p.get("spz")) is old_p:
                            self.parked_by_spz.pop(old_p.get("spz"), None)
                        continue
                    spz_val = rec.get("locked_spz") or rec.get("spz")
                    if not spz_val:
                        if p_id in admin_locks:
                            spz_val = admin_locks[p_id].get("spz")
                        elif p_id in GLOBAL_BUS_CACHE:
                            spz_val = GLOBAL_BUS_CACHE[p_id].get("spz")

                    if str(p_id) in admin_locks:
                        pass
                    elif spz_val and spz_val in active_spzs:
                        del self.registry_by_pvvd[p_id]
                        self.parked_by_pvvd.pop(p_id, None)
                        continue

                    rec["status"] = "PARKED"
                    curr_l = rec.get("line") or rec.get("current_line") or rec.get("last_valid_line")
                    if curr_l:
                        rec["last_valid_line"] = curr_l
                        rec["line"] = curr_l
                    rec["current_line"] = None
                    rec["is_arriva_fallback"] = False
                    rec["position_source"] = "pvvd"
                    if not rec.get("parked_since"):
                        rec["parked_since"] = rec.get("last_seen") or now
                    if not rec.get("offline_since_time") and rec.get("parked_since"):
                        try:
                            rec["offline_since_time"] = datetime.fromtimestamp(rec["parked_since"]).strftime('%H:%M:%S')
                        except Exception:
                            rec["offline_since_time"] = None
                    if not rec.get("offline_since_datetime") and rec.get("parked_since"):
                        try:
                            rec["offline_since_datetime"] = datetime.fromtimestamp(rec["parked_since"]).strftime('%d.%m.%Y %H:%M:%S')
                        except Exception:
                            pass

                    # Zabezpečení vehicle_type pro zaparkovaný vůz (uchovat přes restarty)
                    if not rec.get("vehicle_type"):
                        if p_id in GLOBAL_BUS_CACHE and GLOBAL_BUS_CACHE[p_id].get("vehicle_type"):
                            rec["vehicle_type"] = sanitize_vehicle_type(GLOBAL_BUS_CACHE[p_id].get("vehicle_type"))

                    # Zabezpečení statusu, barvy a poznámek z GLOBAL_BUS_CACHE
                    if p_id in GLOBAL_BUS_CACHE:
                        c_gc = GLOBAL_BUS_CACHE[p_id]
                        if c_gc.get("offline_since_time"):
                            rec["offline_since_time"] = c_gc["offline_since_time"]
                        if c_gc.get("status"):
                            rec["status_text"] = c_gc["status"]
                        if c_gc.get("color_class"):
                            rec["color_class"] = c_gc["color_class"]
                        if c_gc.get("admin_driver"):
                            rec["admin_driver"] = c_gc["admin_driver"]
                        if c_gc.get("admin_note"):
                            rec["admin_note"] = c_gc["admin_note"]
                        if c_gc.get("admin_spz_verified"):
                            rec["admin_spz_verified"] = c_gc["admin_spz_verified"]
                        if c_gc.get("is_locked_by_admin"):
                            rec["is_locked_by_admin"] = c_gc["is_locked_by_admin"]

                    if spz_val:
                        self.parked_by_spz[spz_val] = rec
                    self.parked_by_pvvd[p_id] = rec

            self.save_state()

            # Aktivní vozy: pouze živé z PVVD
            active_list = [r for p_id, r in self.registry_by_pvvd.items() if p_id in current_pvvd_ids]
            act_spzs_final = {r.get("spz") for r in active_list if r.get("spz")}

            # Zaparkované / offline vozy; jedna SPZ smí být na mapě jen jednou (vyhrává naposledy viděný vůz)
            used_final = {normalize_spz_key(s) for s in act_spzs_final}
            parked_list = []
            for p_id, r in sorted(self.parked_by_pvvd.items(), key=lambda kv: kv[1].get("last_seen") or kv[1].get("parked_since") or 0, reverse=True):
                k_spz = normalize_spz_key(r.get("spz"))
                if p_id in current_pvvd_ids or (k_spz and k_spz in used_final):
                    continue
                used_final.add(k_spz)
                parked_list.append(r)
            return active_list + parked_list

        else:
            # === REŽIM ARRIVA LIVE ===
            # Všechny živé polohy vozidel se berou VÝHRADNĚ z Arriva mapy.
            # PVVD a JŘ nepřetržitě komunikují a obohacují vozy o linky, zastávky a JŘ.
            arriva_active_list = []
            tracked_norm_set = {normalize_spz_key(s) for s in TRACKED_SPZS if s}
            assigned_arriva = {normalize_spz_key(item["spz"]): (p_id, item) for p_id, item in assigned_pvvd.items() if item.get("spz")}
            pvvd_by_id = {str(p["id"]): p for p in pvvd_buses}

            for a in arriva_buses:
                a_spz = (a.get("spz") or "").strip()
                norm_a_spz = a.get("_norm_spz") or normalize_spz_key(a_spz)
                if not norm_a_spz or a["_foreign"]:
                    continue

                a_lat = float(a.get("lat") or 0.0)
                a_lng = float(a.get("lng") or 0.0)
                a_line = normalize_line(a.get("line") or "") or a.get("line") or ""

                # Striktní geografické ohraničení Plzeňského kraje
                in_plzen_region = (48.95 <= a_lat <= 50.18 and 12.50 <= a_lng <= 13.82)
                is_plzen_spz = (len(a_spz) >= 2 and a_spz[1].upper() == 'P')
                is_idpk_line = False
                if a_line:
                    clean_l = "".join(ch for ch in a_line if ch.isdigit())
                    if clean_l.startswith("4") and len(clean_l) == 6:
                        is_idpk_line = True
                    elif clean_l and 200 <= int(clean_l) <= 999 and not clean_l.startswith(("100", "157", "220", "225")):
                        is_idpk_line = True
                is_known = bool(a_spz in TRACKED_SPZS or norm_a_spz in tracked_norm_set or norm_a_spz in SPZ_MEMORY)

                if not (in_plzen_region and (is_idpk_line or (is_plzen_spz and is_known))):
                    continue

                # Spárování s PVVD záznamem
                matched_p_id, _ = assigned_arriva.get(norm_a_spz, (None, None))
                if not matched_p_id and norm_a_spz in admin_locked_spz_map:
                    matched_p_id = admin_locked_spz_map[norm_a_spz]

                final_bus_id = str(matched_p_id) if matched_p_id else f"ARR-{norm_a_spz}"
                pvvd_match = pvvd_by_id.get(str(matched_p_id)) if matched_p_id else None

                final_line = (normalize_line(pvvd_match.get("text") or pvvd_match.get("line")) if pvvd_match else None) or a_line
                has_act_l = bool(final_line and final_line not in ("0", "-1", "None", "Neznámá", "Neznama"))
                final_dest = (pvvd_match.get("finalStopName") if pvvd_match else None) or a.get("finalStopName") or ""

                v_type = sanitize_vehicle_type(SPZ_MEMORY.get(a_spz, {}).get("vehicle_type") or SPZ_METADATA.get(norm_a_spz, {}).get("vehicle_type") or "")

                record = {
                    "pvvd_id": final_bus_id,
                    "spz": a_spz,
                    "lat": a_lat,
                    "lng": a_lng,
                    "current_line": final_line if has_act_l else None,
                    "last_valid_line": final_line or "Neznámá",
                    "final_stop": final_dest,
                    "delay": a.get("delay", 0),
                    "vehicle_type": v_type,
                    "status": "ACTIVE_LINE" if has_act_l else "MANIPULATION",
                    "last_seen": now,
                    "parked_since": None,
                    "locked_spz": a_spz,
                    "spz_verified": True,
                    "spz_inherited": False,
                    "bearing": a.get("bearing"),
                    "is_arriva_fallback": False,
                    "position_source": "arriva"
                }
                arriva_active_list.append(record)
                self.registry_by_pvvd[final_bus_id] = record

            self.save_state()
            act_spzs_final = {r.get("spz") for r in arriva_active_list if r.get("spz")}
            active_ids = {r.get("pvvd_id") for r in arriva_active_list}
            cutoff_parked = now - (7 * 86400)
            parked_list = [
                r for p_id, r in self.parked_by_pvvd.items()
                if p_id not in active_ids
                and (not r.get("spz") or r.get("spz") not in act_spzs_final)
                and (r.get("last_seen") or r.get("parked_since") or now) >= cutoff_parked
            ]
            return arriva_active_list + parked_list

MANUAL_VEHICLE_TYPES = {}   # pvvd_id -> typ zadaný adminem (na mapě se zobrazuje s hvězdičkou)

FUSION_ENGINE = BusFusionEngine()


def is_same_line(l1, l2):
    if not l1 or not l2 or l1 in ("Neznámá", "Neznama") or l2 in ("Neznámá", "Neznama"):
        return False
    n1 = normalize_line(l1)
    n2 = normalize_line(l2)
    if n1 and n2 and n1 == n2:
        return True
    b1 = str(l1).split('/')[0].strip()
    b2 = str(l2).split('/')[0].strip()
    cl1 = re.sub(r'\D', '', b1)
    cl2 = re.sub(r'\D', '', b2)
    if not cl1 or not cl2:
        return b1.upper() == b2.upper()
    s1 = cl1.lstrip('0') or '0'
    s2 = cl2.lstrip('0') or '0'
    if s1 == s2:
        return True
    # Podpora pro 6-místné licenční číslo linky CIS JŘ (např. 440212 vs 212 nebo 431521 vs 521)
    # Poslední 3 číslice v 6-místném kódu CIS odpovídají veřejnému číslu linky:
    if len(cl1) == 6 and len(cl2) <= 3:
        cis_num = cl1[-3:].lstrip('0') or '0'
        return cis_num == s2
    if len(cl2) == 6 and len(cl1) <= 3:
        cis_num = cl2[-3:].lstrip('0') or '0'
        return cis_num == s1
    return False


def _arriva_line_matches(local_line, b):
    """Porovna linku z PVVD s linkNumberAlias i linkNumber z Arrivy."""
    if is_same_line(local_line, b.get("linkNumber")):
        return True
    alias = b.get("linkNumberAlias")
    if alias and is_same_line(local_line, str(alias)):
        return True
    return False


def haversine_m(lat1, lon1, lat2, lon2):
    """Vzdalenost mezi dvema GPS body v metrech."""
    try:
        lat1, lon1, lat2, lon2 = float(lat1), float(lon1), float(lat2), float(lon2)
    except (TypeError, ValueError):
        return float("inf")
    R = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2 * R * math.asin(min(1.0, math.sqrt(a)))


# Bezne ceske zkratky pouzivane v nazvech zastavek (PVVD casto zkracuje, GTFS
# obvykle ne) - rozepsano PRED odstranenim teckovani/mezer, aby \b funguje
# spravne a aby se napr. "aut. st." a "zel. st." nepletly (obe obsahuji "st.",
# ale kazda znamena neco jineho - autobusove stanoviste vs zeleznicni stanice).
_ABBREV_PATTERNS = [
    (re.compile(r'\bzel\.?\s*st\.?\b'), 'zeleznicni stanice'),
    (re.compile(r'\bzel\.?\s*zast\.?\b'), 'zeleznicni zastavka'),
    (re.compile(r'\baut\.?\s*st\.?\b'), 'autobusove stanoviste'),
    (re.compile(r'\bnadr\.?\b'), 'nadrazi'),
    (re.compile(r'\bnam\.?\b'), 'namesti'),
    (re.compile(r'\bzast\.?\b'), 'zastavka'),
    (re.compile(r'\brozc\.?\b'), 'rozcesti'),
    (re.compile(r'\bkriz\.?\b'), 'krizovatka'),
    (re.compile(r'\bul\.?\b'), 'ulice'),
    (re.compile(r'\bhaj\.?\b'), 'hajovna'),
    (re.compile(r'\bhajenka\b'), 'hajovna'),
]


def _pre_normalize(s):
    """Lowercase + odstraneni diakritiky + rozepsani znamych zkratek.
    Mezery/teckovani se NEodstranuji - to az nasledne v _norm_txt/_tokenize."""
    if not s:
        return ""
    s = str(s).lower()
    s = unicodedata.normalize('NFKD', s)
    s = ''.join(ch for ch in s if not unicodedata.combining(ch))
    for pattern, repl in _ABBREV_PATTERNS:
        s = pattern.sub(repl, s)
    return s


def _norm_txt(s):
    """Normalizace textu pro porovnani (diakritika, zkratky, mezery, velikost pismen)."""
    if not s:
        return ""
    return re.sub(r'[^a-z0-9]+', '', _pre_normalize(s))


def _tokenize(s):
    """Rozdeli nazev na normalizovana 'slova' (bez diakritiky, zkratky rozepsany,
    min. 3 znaky). Pouziva se pro presnejsi fuzzy parovani nazvu zastavek - misto
    naivniho 'je jeden retezec podretezcem druheho' se pocita prekryv SLOV. Diky
    tomu se napr. 'Bor, Nova Hospoda' uz neplete s 'Novy Bor, Janov, restaurace'
    jen kvuli nahodne spolecnemu slovu, a 'aut. st.' se spravne rozepise na
    'autobusove stanoviste' misto kolize se 'zel. st.' (zelezni stanice)."""
    if not s:
        return frozenset()
    raw = re.split(r'[^a-z0-9]+', _pre_normalize(s))
    return frozenset(t for t in raw if len(t) >= 3)


def _gtfs_grid_key(lat, lon):
    return (round(lat / GTFS_GRID_SZ), round(lon / GTFS_GRID_SZ))


_TRAIN_HINT_WORDS = ('zeleznicni', 'zeleznice', 'nadrazi', 'vlak', 'vlakova')


def _name_suggests_train(name):
    """Naznacuje nazev zastavky, ze jde o VLAKOVOU stanici/zastavku (ne
    autobusovou)? Vyuziva uz rozepsane zkratky (zel.st. -> zeleznicni
    stanice) z _pre_normalize, takze chytne zkratkovou i plnou variantu."""
    if not name:
        return False
    
    norm = _pre_normalize(name)
    # Pokud nazev vyslovne obsahuje autobus nebo aut., neni to vlak (zabrani detekci aut.nadr. jako vlak)
    if re.search(r'\b(autobus|aut\.)', norm):
        return False
        
    return any(w in norm for w in _TRAIN_HINT_WORDS)


def is_train_vehicle(bus_id, line="", traction=""):
    """Spolehlivě určí, zda jde o vlak (vlaky nesmí dostávat SPZ, poznámky ani být považovány za busy)."""
    trac = str(traction or "").upper().strip()
    if trac in ("BUS", "TROLLEYBUS", "TRAM"):
        return False

    l_str = str(line or "").strip()
    l_part = l_str.split("/")[0].strip()
    digits = "".join(ch for ch in l_part if ch.isdigit())

    # 1. 6místné licenční číslo autobusové linky (např. 490750, 440752, 100404, 210546) je VŽDY autobus!
    if len(digits) == 6 and digits[0] in "123456789":
        return False
    # 2. 1-3místné běžné autobusové linky (např. 750, 752, 722, 212) bez vlakové předpony
    if len(digits) in (1, 2, 3) and not re.match(r'^(Os|Sp|R|Ex|IC|EC|SC|RJ|LE|TL|TLX|GWTR|Rx|P[1-9]|P[1-3][0-9])\b', l_str, re.IGNORECASE):
        if trac != "TRAIN":
            return False

    # 3. Explicitní trakce TRAIN
    if trac == "TRAIN":
        return True

    # 4. Oficiální vlakové linky IDPK a železniční kategorie (P1-P31, Os, Sp, R, Ex, IC, EC, SC, RJ, LE, TL, GWTR...)
    if re.match(r'^P([1-9]|[1-3][0-9])\b', l_str, re.IGNORECASE):
        return True
    if re.match(r'^(Os|Sp|R|Ex|IC|EC|SC|RJ|LE|TL|TLX|GWTR|Rx)\b', l_str, re.IGNORECASE):
        return True
    if re.search(r'\b(vlak|train|rychlik|osobak|spech)\b', l_str, re.IGNORECASE):
        return True
    if re.search(r'\b(Os|Sp|R|Ex|IC|EC|SC|RJ|LE|TL|GWTR)\s*\d+', l_str, re.IGNORECASE):
        return True

    return False


def _purge_trains_everywhere(db_client=None):
    """Kompletně smaže všechny vlaky z cache a databáze, které by se tvářily jako busy."""
    to_delete = []
    for bid, c in safe_bus_cache_items():
        line = str(c.get("line") or c.get("real_linka_spoj") or "")
        if is_train_vehicle(str(bid), line):
            if c.get("is_offline") or c.get("color_class") == "bg-lastpos" or c.get("status") == "Poslední známá poloha":
                to_delete.append(bid)
            else:
                c["is_train"] = True
                c["spz"] = "Neznámá"
                c["admin_note"] = ""
                c["admin_driver"] = ""
                c["admin_flag"] = False
                c["admin_spz_verified"] = False
                c["is_locked_by_admin"] = False
                c["spz_verified"] = False
                c["manual_spz"] = False
                c["skip_spz"] = True
                c["spz_frozen"] = True
                c["spz_locked"] = True
    for bid in to_delete:
        GLOBAL_BUS_CACHE.pop(bid, None)
    
    for bid in list(ADMIN_SPZ_LOCKS.keys()):
        if is_train_vehicle(bid):
            ADMIN_SPZ_LOCKS.pop(bid, None)

    try:
        from local_db import local_spz_purge_trains
        local_spz_purge_trains()
    except Exception:
        pass

    if db_client:
        try:
            cache_res = db_client.table("spz_cache").select("bus_id, linka").execute()
            for r in (cache_res.data or []):
                bid = str(r.get("bus_id", ""))
                line = str(r.get("linka") or "")
                if is_train_vehicle(bid, line):
                    db_client.table("spz_cache").delete().eq("bus_id", bid).execute()
        except Exception:
            pass
        try:
            hist_res = db_client.table("bus_history").select("id, bus_id, linka").order("created_at", desc=True).limit(3000).execute()
            for r in (hist_res.data or []):
                bid = str(r.get("bus_id") or "")
                line = str(r.get("linka") or "")
                if is_train_vehicle(bid, line):
                    db_client.table("bus_history").delete().eq("id", r["id"]).execute()
        except Exception:
            pass


def _load_gtfs():
    """Nacte gtfs_stops_idpk.db do pameti. Vola se jednou pri startu workeru."""
    global GTFS_LOADED, GTFS_STOPS, GTFS_NAME_IDX, GTFS_GRID, GTFS_STOP_CNT
    global GTFS_TOKENS, GTFS_TOKEN_IDX, GTFS_MODES, GTFS_LINES
    db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gtfs_stops_idpk.db")
    if not os.path.exists(db_path):
        print(f"[GTFS] Soubor nenalezen: {db_path}, pokousim se stahnout z Github Releases...", flush=True)
        try:
            import urllib.request
            url = 'https://github.com/marek-1cz/DataCoreBot/releases/latest/download/gtfs_stops_idpk.db'
            urllib.request.urlretrieve(url, db_path)
            print("[GTFS] Databaze uspesne stazena.", flush=True)
        except Exception as e:
            print(f"[GTFS] Chyba pri stahovani databaze: {e}", flush=True)
            return False
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        
        conn.execute("PRAGMA cache_size = -2000;")
        # Novy dotaz s agregaci:
        cur.execute("""
            SELECT s.name AS n, AVG(s.lat) AS la, AVG(s.lon) AS lo, 
                   (SELECT GROUP_CONCAT(DISTINCT r.route_short_name)
                    FROM stop_times st
                    JOIN trips t ON st.trip_id = t.trip_id
                    JOIN routes r ON t.route_id = r.route_id
                    JOIN stops s2 ON st.stop_id = s2.stop_id
                    WHERE s2.name = s.name) as ln
            FROM stops s
            GROUP BY s.name
        """)
        
        stops, name_idx, grid, modes, lines_list = [], {}, {}, [], []
        tokens_list, token_idx = [], {}
        for row in cur.fetchall():
            name = (row["n"] or "").strip()
            try:
                la, lo = float(row["la"]), float(row["lo"])
            except (TypeError, ValueError):
                continue
            if not name or (la == 0 and lo == 0):
                continue
            idx = len(stops)
            stops.append((name, la, lo))
            
            modes.append('bus') # Implicitně bus
            
            raw_lines = row["ln"]
            lines_list.append(raw_lines.split(",") if raw_lines else [])
            
            nk = _norm_txt(name)
            name_idx.setdefault(nk, []).append(idx)
            grid.setdefault(_gtfs_grid_key(la, lo), []).append(idx)
            tk = _tokenize(name)
            tokens_list.append(tk)
            for t in tk:
                token_idx.setdefault(t, []).append(idx)
        conn.close()
        import gc
        gc.collect()
        GTFS_STOPS, GTFS_NAME_IDX, GTFS_GRID = stops, name_idx, grid
        GTFS_TOKENS, GTFS_TOKEN_IDX = tokens_list, token_idx
        GTFS_MODES = modes
        GTFS_LINES = lines_list
        GTFS_STOP_CNT = len(stops)
        GTFS_LOADED = True
        print(f"[GTFS] Nacteno {len(stops)} zastavek z {db_path}", flush=True)
        return True
    except Exception as e:
        print(f"[GTFS] Chyba nacitani: {e}", flush=True)
        return False


def _load_stop_overrides(db):
    """Nacte rucni opravy poloh zastavek (NT rezim) ze Supabase do pameti."""
    global STOP_OVERRIDES
    if not db:
        return
    try:
        res = db.table("stop_overrides").select("*").execute()
        loaded = {}
        for row in (res.data or []):
            nm = row.get("stop_name")
            if not nm:
                continue
            try:
                cl = json.loads(row["custom_lines"]) if row.get("custom_lines") else None
            except Exception:
                cl = None
            
            mode = row.get("mode") or "bus"
            loaded[f"{_norm_txt(nm)}|{mode}"] = {
                "lat": row["lat"], "lng": row["lng"], "name": nm,
                "approx": bool(row.get("approx", False)),
                "substitute": bool(row.get("substitute", False)),
                "display_name": row.get("display_name") or "",
                "custom_lines": cl,   # None = pouzij GTFS, list = pouzij toto
                "mode": row.get("mode") or "bus",
            }
        STOP_OVERRIDES = loaded
        print(f"[NT] Nacteno {len(loaded)} rucnich oprav poloh zastavek.", flush=True)
    except Exception as e:
        print(f"[NT] Tabulka stop_overrides nedostupna (OK pokud NT jeste nebyl pouzit): {e}", flush=True)

def _load_depot_zones(db):
    """Nacte vozovny (depot zones) do pameti s odolnym zaloznim fallbackem."""
    global DEPOT_ZONES, DEPOT_ZONES_INITIAL_LOADED, DEPOT_ZONES_FROM_DB
    loaded = []
    _backup_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "depot_zones_backup.json")
    if db:
        try:
            # Přímo z D1: db.table() při nedostupné D1 potichu vrátí starý záložní soubor
            from cloudflare_d1 import get_d1_client as get_d1
            for row in (get_d1().execute("SELECT * FROM depot_zones", essential=True) or []):
                poly = row.get("polygon")
                if isinstance(poly, str):
                    try:
                        poly = json.loads(poly)
                    except Exception:
                        pass
                if not poly or len(poly) < 3:
                    continue
                loaded.append({
                    "id": row.get("id"),
                    "name": row.get("name", "Vozovna"),
                    "polygon": poly,
                    "color": row.get("color") or "#facc15",
                })
            if loaded:
                DEPOT_ZONES_FROM_DB = True
                try:
                    with open(_backup_file, "w", encoding="utf-8") as f:
                        json.dump(loaded, f, ensure_ascii=False, indent=2)
                except Exception:
                    pass
        except Exception as e:
            print(f"[DEPOT] Tabulka depot_zones nedostupna: {e}", flush=True)

    if not loaded and os.path.exists(_backup_file):
        try:
            with open(_backup_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
        except Exception:
            pass

    if not loaded:
        try:
            from local_db import local_get_depot_zones
            loaded = local_get_depot_zones()
        except Exception:
            pass

    if loaded:
        DEPOT_ZONES.clear()
        DEPOT_ZONES.extend(loaded)
        DEPOT_ZONES_INITIAL_LOADED = True
        print(f"[DEPOT] Nacteno {len(loaded)} vozoven.", flush=True)

def _load_depot_active_sessions(db):
    """Obnoví vozy stojící ve vozovnách: pro každý vůz rozhoduje jen jeho NEJNOVĚJŠÍ záznam (D1 + lokální SQLite)."""
    since = (get_prague_time() - timedelta(days=14)).isoformat()
    rows = []
    try:
        from cloudflare_d1 import get_d1_client as get_d1
        rows.extend(get_d1().execute(
            "SELECT id, spz, bus_id, depot_name, arrived_at, left_at FROM depot_history WHERE arrived_at > ?", [since]) or [])
    except Exception as e_d1:
        print(f"[DEPOT] D1 load failed: {e_d1}", flush=True)
    try:
        from local_db import local_depot_history_get
        # Lokální řádky až za D1: při stejném čase příjezdu vyhraje lokální (odjezd může ještě čekat ve frontě)
        for r in local_depot_history_get(limit=2000):
            r["local_id"] = r.pop("id")
            rows.append(r)
    except Exception as e_loc:
        print(f"[DEPOT] Lokální historie nedostupná: {e_loc}", flush=True)

    newest = {}
    for r in rows:
        bid, spz_val = str(r.get("bus_id") or ""), str(r.get("spz") or "").strip()
        # Dočasná ID (záporná) patří jednomu spoji cizího vozu, ne vozidlu
        if not r.get("arrived_at") or spz_val == "BACKUP" or bid.startswith(("SYSTEM_", "-")):
            continue
        key = ("" if spz_val.startswith("[ID:") else normalize_spz_key(spz_val)) or bid
        if key and (key not in newest or str(r["arrived_at"]) >= str(newest[key]["arrived_at"])):
            newest[key] = r
    DEPOT_ACTIVE_SESSIONS.clear()
    for r in newest.values():
        if not r.get("left_at"):
            _depot_set_session({
                "id": r.get("id"), "local_id": r.get("local_id"),
                "depot_name": r["depot_name"], "arrived_at": r["arrived_at"], "is_imprecise": False,
                "spz": str(r.get("spz") or ""), "bus_id": str(r.get("bus_id") or ""),
                "was_offline": True,
            })
    print(f"[DEPOT] Obnoveno {len({id(s) for s in DEPOT_ACTIVE_SESSIONS.values()})} vozů ve vozovnách.", flush=True)


def _depot_set_session(sess):
    """Zařadí pobyt pod ID vozu i pod SPZ (obě cesty vedou na tentýž objekt)."""
    norm = "" if str(sess.get("spz") or "").startswith("[ID:") else normalize_spz_key(sess.get("spz"))
    for k in (sess.get("bus_id"), norm):
        if k:
            DEPOT_ACTIVE_SESSIONS[k] = sess

def _depot_drop_session(sess):
    for k in [k for k, v in list(DEPOT_ACTIVE_SESSIONS.items()) if v is sess]:
        DEPOT_ACTIVE_SESSIONS.pop(k, None)

def _depot_open(depot_name, bid_str, spz, arrived_at, c, is_offline=False):
    """Zapíše příjezd do vozovny (právě jednou: paměť + SQLite + trvalá fronta do D1)."""
    sess = {
        "id": None, "local_id": None, "depot_name": depot_name, "arrived_at": arrived_at,
        "is_imprecise": False, "spz": spz, "bus_id": bid_str, "was_offline": is_offline,
    }
    _depot_set_session(sess)
    try:
        from local_db import local_depot_history_upsert
        sess["local_id"] = local_depot_history_upsert(depot_name, bid_str, spz, arrived_at)
    except Exception as e_loc:
        print(f"[DEPOT] Lokální zápis příjezdu {spz}: {e_loc}", flush=True)
    try:
        from cloudflare_d1 import get_d1_client as get_d1
        get_d1().execute_durable(
            "INSERT INTO depot_history (spz, bus_id, depot_name, arrived_at, pvvd_lost_at, status) "
            "SELECT ?, ?, ?, ?, ?, 'IN_DEPOT' WHERE NOT EXISTS (SELECT 1 FROM depot_history WHERE bus_id = ? AND arrived_at = ?)",
            [spz, bid_str, depot_name, arrived_at, arrived_at if is_offline else None, bid_str, arrived_at])
    except Exception as e_d1:
        print(f"[D1] Chyba zařazení příjezdu {spz}: {e_d1}", flush=True)
    DEPOT_DISCORD_QUEUE.put({"type": "update_all"})
    log_automation_action("depot_in", bid_str, f"Vůz {spz} (bus_id={bid_str}) vjel do vozovny '{depot_name}'",
                          f"Linka {c.get('line') or '?'}, SPZ: {spz}. Detekováno v areálu vozovny.", spz=spz, line=c.get("line"))
    print(f"[DEPOT] Vůz {spz} (bus_id={bid_str}) evidován ve vozovně '{depot_name}'", flush=True)

def _depot_close(sess, left_at, c):
    """Zapíše odjezd z vozovny (právě jednou) a pobyt ukončí."""
    _depot_drop_session(sess)
    spz, bid_str = sess.get("spz"), sess.get("bus_id")
    try:
        from local_db import local_depot_history_upsert
        local_depot_history_upsert(sess["depot_name"], bid_str, spz, sess["arrived_at"], left_at=left_at, local_id=sess.get("local_id"))
    except Exception as e_loc:
        print(f"[DEPOT] Lokální zápis odjezdu {spz}: {e_loc}", flush=True)
    try:
        from cloudflare_d1 import get_d1_client as get_d1
        get_d1().execute_durable(
            "UPDATE depot_history SET left_at = ?, spz = ?, status = 'LEFT' WHERE bus_id = ? AND arrived_at = ? AND left_at IS NULL",
            [left_at, spz, bid_str, sess["arrived_at"]])
    except Exception as e_d1:
        print(f"[D1] Chyba zařazení odjezdu {spz}: {e_d1}", flush=True)
    DEPOT_DISCORD_QUEUE.put({"type": "update_all"})
    log_automation_action("depot_out", bid_str, f"Vůz {spz} (bus_id={bid_str}) opustil vozovnu '{sess['depot_name']}'",
                          f"Linka {c.get('line') or '?'}, SPZ: {spz}. Vozidlo vyjelo do provozu.", spz=spz, line=c.get("line"))
    print(f"[DEPOT] Vůz {spz} opustil vozovnu '{sess['depot_name']}' v {left_at}", flush=True)

def _depot_update_spz(sess, new_spz):
    """Oprava SPZ u rozjetého pobytu – pobyt se přepíše, nevzniká nový příjezd."""
    if not normalize_spz_key(new_spz) or normalize_spz_key(new_spz) == normalize_spz_key(sess.get("spz")):
        return
    _depot_drop_session(sess)
    sess["spz"] = new_spz
    _depot_set_session(sess)
    try:
        from local_db import local_depot_history_upsert
        if sess.get("local_id"):
            local_depot_history_upsert(sess["depot_name"], sess["bus_id"], new_spz, sess["arrived_at"], local_id=sess["local_id"])
        from cloudflare_d1 import get_d1_client as get_d1
        get_d1().execute_durable("UPDATE depot_history SET spz = ? WHERE bus_id = ? AND arrived_at = ?",
                                 [new_spz, sess["bus_id"], sess["arrived_at"]])
    except Exception as e_spz:
        print(f"[DEPOT] Oprava SPZ pobytu {new_spz}: {e_spz}", flush=True)

def _point_in_polygon(lat, lng, polygon):
    """Ray-casting algoritmus: je bod (lat, lng) uvnitr polygonu?
    polygon = [[lat, lng], [lat, lng], ...]"""
    n = len(polygon)
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i][1], polygon[i][0]  # lng, lat
        xj, yj = polygon[j][1], polygon[j][0]
        if ((yi > lat) != (yj > lat)) and (lng < (xj - xi) * (lat - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


KNOWN_DEPOT_COLOR_MAP = {
    "#00ff2a": "Garáže Stříbro",
    "#facc15": "Garáže Tachov",
    "#ae00ff": "Odstavná plocha Planá Sadová",
    "#ff0000": "DOREZA",
    "#fb8313": "Zakázaná pozemní komunikace pro autobusy v obci Ctiboř",
    "#00fbff": "Čerpací stanice Orlen STŘÍBRO",
    "#1100ff": "Bývalý areál garáže Plzeň",
    "#1d6b00": "Odstavná plocha PLZEŇ TERMINÁL HL. N.",
    "#ff80e8": "PLZEŇ CAN",
    "#bdfb13": "Servis MAN",
    "#1d0462": "JZD Černošín",
    "#520000": "Garáže Bor",
}

def resolve_depot_name(val):
    """Vrací čitelný název vozovny. Pokud je předán hex kód barvy nebo 'Vozovna: #hex', namapuje ho na skutečný název z KNOWN_DEPOT_COLOR_MAP nebo DEPOT_ZONES."""
    if not val:
        return ""
    val_str = str(val).strip()
    import re
    hex_matches = re.findall(r'#[0-9a-fA-F]{3,8}', val_str)
    for h in hex_matches:
        low = h.lower()
        rep_name = KNOWN_DEPOT_COLOR_MAP.get(low)
        if not rep_name:
            for z in DEPOT_ZONES:
                if str(z.get("color", "")).strip().lower() == low:
                    rep_name = z.get("name")
                    break
        if not rep_name:
            rep_name = "Vozovna"
        val_str = re.sub(re.escape(h), rep_name, val_str, flags=re.IGNORECASE)
    val_str = val_str.replace("Vozovna: Vozovna", "Vozovna")
    return val_str


def _check_depot_zones(lat, lng):
    """Zkontroluj zda je bod (lat, lng) uvnitr nektere vozovny.
    Vraci tuple (nazev, barva) nebo (None, None)."""
    if not lat or not lng:
        return None, None
    try:
        f_lat = float(lat)
        f_lng = float(lng)
    except (ValueError, TypeError):
        return None, None

    for zone in DEPOT_ZONES:
        if _point_in_polygon(f_lat, f_lng, zone["polygon"]):
            raw_name = zone.get("name") or zone.get("color", "Vozovna")
            resolved = resolve_depot_name(raw_name)
            return resolved, zone.get("color", "#facc15")
    return None, None


TRAIN_LAST_MOVE = {}        # id vlaku -> (zaokrouhlená poloha, čas posledního pohybu)
TRAIN_STUCK_SEC = 20 * 60

def drop_temporary_vehicle(bid):
    """Vůz s dočasným (záporným) ID zmizel z PVVD: uzavře jízdu a zapomene všechno, co k ID patřilo."""
    c = GLOBAL_BUS_CACHE.pop(bid, None)
    if c and c.get("actual_start_time") and not c.get("_trip_closed"):
        try:
            close_active_trip(c, end_lat=c.get("lat"), end_lng=c.get("lng"), reason="Odjezd mimo dosah PVVD")
        except Exception as e_cl:
            print(f"[HISTORY] Uzavření jízdy {bid}: {e_cl}", flush=True)
    FUSION_ENGINE.forget_vehicle(str(bid))
    ADMIN_SPZ_LOCKS.pop(bid, None)
    MANUAL_VEHICLE_TYPES.pop(str(bid), None)


def _process_depot_tracking(bus_id, c, now):
    """
    Evidence vjezdů a výjezdů vozoven. Do databáze se píše jen při skutečné změně stavu:
    - PŘÍJEZD: živý vůz stojí v zóně 2 minuty, nebo v ní zmizí z PVVD (vypnutý motor). Čas = první chvíle v zóně.
    - Zmizelý vůz zůstává ve vozovně, dokud se jeho ID (nebo ověřená SPZ) znovu neobjeví na mapě.
    - ODJEZD: objeví-li se po odmlce mimo zónu (i daleko), zapíše se hned. Jinak po 90 s souvisle mimo zónu,
      s časem prvního okamžiku mimo ni. Objeví-li se znovu v zóně, čeká se, až ji opustí.
    - Offline bod nikdy sám nezakládá příjezd, odjezd ani přejezd mezi vozovnami.
    """
    if not c or c.get("is_train") or c.get("color_class") == "bg-bug":
        return
    bid_str = str(bus_id)
    if bid_str.startswith("-"):
        return  # dočasné ID cizího spoje

    spz_val = c.get("spz")
    norm_spz = normalize_spz_key(spz_val)
    # Ochrana: Ostravské busy (SPZ s 'T' na 2. pozici) do databáze Plzeňska nepatří
    if len(norm_spz) >= 3 and norm_spz[1] == 'T':
        return

    lat, lng = c.get("lat"), c.get("lng")
    depot_name, depot_color = _check_depot_zones(lat, lng) if (lat and lng) else (None, None)
    is_offline = bool(c.get("is_offline"))
    now_ts = time.time()
    now_iso = get_prague_iso()

    # Pobyt patří ID vozu; přes SPZ ho smí převzít jen živý vůz s ověřenou SPZ
    sess = DEPOT_ACTIVE_SESSIONS.get(bid_str)
    if not sess and norm_spz and not is_offline and c.get("spz_verified"):
        sess = DEPOT_ACTIVE_SESSIONS.get(norm_spz)

    if depot_name:
        c["_in_depot"] = c["in_depot"] = True
        c["_depot_name"] = c["depot_name"] = depot_name
        c["_depot_color"] = depot_color or "#facc15"
        if not c.get("admin_lock_display"):
            c["color_class"] = "bg-yellow"
            c["status"] = f"Vozovna: {depot_name}"
            if is_offline:
                c["pvvd_lost_time"] = c.get("pvvd_lost_time") or now.strftime('%d.%m. %H:%M')
                c["status"] += f" (Zmizel z PVVD {c['pvvd_lost_time']})"
    if not is_offline:
        c.pop("pvvd_lost_time", None)

    if is_offline:
        deb = DEPOT_DEBOUNCE.pop(bid_str, None)
        if sess:
            sess["was_offline"] = True
        elif depot_name and deb and deb["depot_name"] == depot_name:
            _depot_arrive(depot_name, bid_str, c, deb, lat, lng, is_offline=True)
        DEPOT_LEAVE_DEBOUNCE.pop(bid_str, None)
        DEPOT_SWITCH_DEBOUNCE.pop(bid_str, None)
        return

    # ── Živý vůz ──
    if sess:
        _depot_update_spz(sess, spz_val)
        returned = sess.pop("was_offline", False)
        if depot_name == sess["depot_name"]:
            DEPOT_LEAVE_DEBOUNCE.pop(bid_str, None)
            DEPOT_SWITCH_DEBOUNCE.pop(bid_str, None)
            return
        if depot_name:
            # Jiná vozovna: hranice sousedních zón nesmí přepínat, proto až po souvislých 2 minutách
            sw = DEPOT_SWITCH_DEBOUNCE.get(bid_str)
            if not sw or sw["depot_name"] != depot_name:
                sw = DEPOT_SWITCH_DEBOUNCE[bid_str] = {"depot_name": depot_name, "first_seen": now_ts, "iso": now_iso}
            if returned or now_ts - sw["first_seen"] >= DEPOT_SWITCH_DEBOUNCE_SEC:
                DEPOT_SWITCH_DEBOUNCE.pop(bid_str, None)
                DEPOT_LEAVE_DEBOUNCE.pop(bid_str, None)
                _depot_close(sess, sw["iso"], c)
                _depot_arrive(depot_name, bid_str, c, sw, lat, lng)
            return
        DEPOT_SWITCH_DEBOUNCE.pop(bid_str, None)
        if not DEPOT_ZONES_FROM_DB and any(
                haversine_m(lat, lng, p[0], p[1]) < 300 for z in DEPOT_ZONES
                if resolve_depot_name(z["name"]) == sess["depot_name"] for p in z["polygon"]):
            sess["was_offline"] = returned
            return  # tvary zón nejsou ověřené z D1, těsně za hranicí odjezd nezapisovat
        out = DEPOT_LEAVE_DEBOUNCE.setdefault(bid_str, {"first_seen": now_ts, "iso": now_iso})
        if returned or now_ts - out["first_seen"] >= DEPOT_LEAVE_DEBOUNCE_SEC:
            DEPOT_LEAVE_DEBOUNCE.pop(bid_str, None)
            _depot_close(sess, out["iso"], c)
    elif depot_name:
        deb = DEPOT_DEBOUNCE.get(bid_str)
        if not deb or deb["depot_name"] != depot_name:
            DEPOT_DEBOUNCE[bid_str] = {"depot_name": depot_name, "first_seen": now_ts, "iso": now_iso}
        elif now_ts - deb["first_seen"] >= DEPOT_DEBOUNCE_SEC:
            DEPOT_DEBOUNCE.pop(bid_str, None)
            _depot_arrive(depot_name, bid_str, c, deb, lat, lng)
    else:
        DEPOT_DEBOUNCE.pop(bid_str, None)

    if not depot_name:
        c["_in_depot"] = c["in_depot"] = False
        c.pop("depot_name", None)
        c.pop("_depot_name", None)


def _depot_arrive(depot_name, bid_str, c, first, lat, lng, is_offline=False):
    """Potvrzený příjezd: uzavře rozjetou jízdu a založí pobyt s časem první chvíle v zóně."""
    if c.get("actual_start_time") and not c.get("_trip_closed"):
        try:
            close_active_trip(c, end_time_str=first["iso"][11:16], end_lat=lat, end_lng=lng,
                              end_stop=f"Vozovna: {depot_name}", reason=f"Příjezd do vozovny ({depot_name})")
        except Exception as e_cl:
            print(f"[HISTORY] Uzavření jízdy ve vozovně {bid_str}: {e_cl}", flush=True)
    spz = c.get("spz") if normalize_spz_key(c.get("spz")) else f"[ID: {bid_str}]"
    _depot_open(depot_name, bid_str, spz, first["iso"], c, is_offline=is_offline)


def are_destinations_compatible(dest_local, dest_arriva):
    """
    Zkontroluje zda cíl z PVVD/naší mapy a cíl z Arrivy (destinationName) jsou slučitelné:
    - Pokud jeden z nich chybí nebo je neznámý -> (True, False)
    - Pokud se shodují nebo obsahují jeden v druhém -> (True, True)
    - Pokud mají společný významný token (město/obec) -> (True, True)
    - Pokud mají OBA známé, ale zcela ODLIŠNÉ cílové lokality -> (False, False) [KONFLIKT!]
    """
    if not dest_local or not dest_arriva:
        return True, False
    d1 = str(dest_local).strip()
    d2 = str(dest_arriva).strip()
    if d1.upper() in ("?", "NEZNÁMÝ CÍL", "NEZNAMY CIL", "NONE", "", "AKTIVNÍ HLEDÁNÍ") or \
       d2.upper() in ("?", "NEZNÁMÝ CÍL", "NEZNAMY CIL", "NONE", "", "AKTIVNÍ HLEDÁNÍ"):
        return True, False

    n1 = _norm_txt(d1)
    n2 = _norm_txt(d2)
    if n1 and n2 and (n1 in n2 or n2 in n1):
        return True, True

    t1 = set(_tokenize(d1))
    t2 = set(_tokenize(d2))
    stop_words = {'autobusove', 'stanoviste', 'nadrazi', 'namesti', 'rozcesti', 'zastavka', 'ulice', 'zeleznicni', 'stanice', 'krizovatka', 'obec', 'obecni', 'urad'}
    sig1 = t1 - stop_words
    sig2 = t2 - stop_words

    if sig1 and sig2:
        overlap = sig1.intersection(sig2)
        if overlap:
            return True, True
        # Zcela odlišné destinace na stejné lince -> jedou v protisměru nebo na jiné trase!
        return False, False

    if t1 and t2 and t1.intersection(t2):
        return True, True

    return True, False


def _bearing_diff(b1, b2):
    """Vrátí absolutní úhlový rozdíl mezi dvěma azimuty (0-180 stupňů)."""
    try:
        if b1 is None or b2 is None:
            return 0.0
        diff = abs(float(b1) - float(b2)) % 360
        return min(diff, 360.0 - diff)
    except (TypeError, ValueError):
        return 0.0


def is_bearing_compatible(b1, b2, max_diff=85):
    """Vrací zda úhly jízdy nejsou v protisměru (např. jeden na sever a druhý na jih)."""
    if b1 is None or b2 is None:
        return True
    try:
        diff = _bearing_diff(b1, b2)
        return diff <= max_diff
    except Exception:
        return True


def check_arriva_candidate_match(local_bus, a_bus, max_dist=850):
    """
    Kompletní 360° ověření shody kandidáta z Arriva mapy vůči PVVD / naší mapě:
    1. Shoda linky (přesné číslo linky)
    2. Shoda nebo kompatibilita cíle/destinace (nesmí jet do opačného města!)
    3. Shoda směru jízdy (bearing úhel nesmí být v protisměru)
    4. Vzdálenost v metrech
    Vrací: (is_match: bool, score: float, details: str, dist_m: float)
    """
    loc_line = str(local_bus.get("line") or "").strip()
    if not _arriva_line_matches(loc_line, a_bus):
        return False, 999999, "Odlišná linka", 999999

    a_lat = a_bus.get("latitude") or 0
    a_lon = a_bus.get("longitude") or 0
    l_lat = local_bus.get("lat") or 0
    l_lon = local_bus.get("lng") or 0
    if not a_lat or not a_lon or not l_lat or not l_lon:
        return False, 999999, "Chybí GPS souřadnice", 999999

    dist_m = haversine_m(l_lat, l_lon, a_lat, a_lon)
    if dist_m > max_dist:
        return False, 999999, f"Příliš velká vzdálenost ({round(dist_m)}m > {max_dist}m)", dist_m

    # Kontrola destinace / směru
    loc_dest = local_bus.get("destination") or ""
    arr_dest = a_bus.get("destinationName") or ""
    is_dest_compat, is_dest_exact = are_destinations_compatible(loc_dest, arr_dest)
    if not is_dest_compat:
        return False, 999999, f"Konflikt destinace: Naše mapa má '{loc_dest}', ale Arriva hlásí '{arr_dest}'", dist_m

    # Kontrola směru (bearing)
    loc_bearing = local_bus.get("bearing")
    arr_angle = a_bus.get("angle")
    if not is_bearing_compatible(loc_bearing, arr_angle, max_diff=85):
        return False, 999999, f"Vozidla jedou v protisměru (úhel {loc_bearing}° vs Arriva {arr_angle}°)", dist_m

    score = dist_m
    if is_dest_exact:
        score -= 250  # Výrazný bonus za potvrzenou shodnou destinaci
    if loc_bearing is not None and arr_angle is not None:
        bd = _bearing_diff(loc_bearing, arr_angle)
        if bd <= 35:
            score -= 100  # Bonus za shodný směr jízdy

    return True, max(0.0, score), "Plná shoda linky, destinace i směru", dist_m


def _load_route_stop_overrides(db):
    global ROUTE_STOP_OVERRIDES
    if not db:
        return
    try:
        res = db.table("route_stop_overrides").select("*").execute()
        loaded = {}
        for row in (res.data or []):
            loaded[row["segment_key"]] = {"lat": row["lat"], "lng": row["lng"]}
        ROUTE_STOP_OVERRIDES = loaded
        print(f"[NT] Nacteno {len(loaded)} smerovych oprav poloh zastavek.", flush=True)
    except Exception as e:
        print(f"[NT] Tabulka route_stop_overrides nedostupna: {e}", flush=True)

def _load_custom_routes(db):
    global CUSTOM_ROUTES
    if not db:
        return
    try:
        res = db.table("custom_routes").select("*").execute()
        loaded = {}
        for row in (res.data or []):
            try:
                loaded[row["route_key"]] = json.loads(row["points"]) if isinstance(row["points"], str) else row["points"]
            except Exception:
                pass
        CUSTOM_ROUTES = loaded
        print(f"[NT] Nacteno {len(loaded)} vlastnich tvaru silnic.", flush=True)
    except Exception as e:
        print(f"[NT] Tabulka custom_routes nedostupna: {e}", flush=True)


def _nearest_stop_name(lat, lon, max_m=400):
    """Nejblizsi GTFS zastavka k dane pozici (pro krizovou kontrolu lastStopName z Arrivy)."""
    if not GTFS_STOPS:
        return None
    bk = _gtfs_grid_key(lat, lon)
    candidates = []
    for dlat in (-1, 0, 1):
        for dlon in (-1, 0, 1):
            candidates.extend(GTFS_GRID.get((bk[0]+dlat, bk[1]+dlon), []))
    best_name, best_d = None, None
    for idx in candidates:
        name, la, lo = GTFS_STOPS[idx]
        d = haversine_m(lat, lon, la, lo)
        if best_d is None or d < best_d:
            best_d, best_name = d, name
    return best_name if (best_d is not None and best_d <= max_m) else None


def _norm_stop_text(text):
    if not text:
        return ""
    text = unicodedata.normalize('NFKD', str(text))
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = re.sub(r'[^a-z0-9]', ' ', text)
    return ' '.join(text.split())


def is_stop_match(dest, stop_name):
    if not dest or not stop_name:
        return False
    nd = _norm_stop_text(dest)
    ns = _norm_stop_text(stop_name)
    if not nd or not ns:
        return False
    if nd == ns or nd in ns or ns in nd:
        return True
    tokens_d = set(nd.split())
    tokens_s = set(ns.split())
    common = {'aut', 'st', 'nadr', 'zel', 'terminal', 'nam', 'stanice', 'rozc'}
    td = tokens_d - common
    ts = tokens_s - common
    if td and ts:
        if td <= ts or ts <= td or len(td & ts) >= 2:
            return True
        if len(td) == 1 and len(ts) == 1 and td == ts:
            return True
    return False


def is_exact_stop_match(s1, s2):
    """Přísné porovnání názvu zastávek (pro detekci konečné).
    Vyžaduje shodu jak obce, tak konkrétního názvu/nádraží, aby se konečná nespustila v půlce trasy."""
    if not s1 or not s2:
        return False
    n1 = _norm_stop_text(s1)
    n2 = _norm_stop_text(s2)
    if not n1 or not n2:
        return False
    if n1 == n2:
        return True
    t1 = set(n1.replace(',', ' ').split())
    t2 = set(n2.replace(',', ' ').split())
    if not t1 or not t2:
        return False
    inter = len(t1 & t2)
    union = len(t1 | t2)
    return (inter / union) >= 0.65


def _lookup_stop_coords(name, anchor=None, max_anchor_dist_m=60000, bus_mode=None):
    """GPS souradnice zastavky podle nazvu z GTFS. Vraci (coords, confidence)
    kde confidence je "exact" / "fuzzy" / None (kdyz se nic nenajde).

    DULEZITE: stejny nazev zastavky ('Nova Ves', 'Chrastany', ...) existuje
    v GTFS databazi desitky-kratkrat napric celou CR (databaze pokryva
    cely bounding box, ne jen Plzensky kraj). Bez geograficke kotvy by se
    vzdy vybrala jen prvni shoda v databazi - prakticky nahodne mesto.

    `anchor` = (lat, lon) referencni bod (napr. aktualni poloha busu nebo
    posledni uz vyresena zastavka na trase) - z VSECH kandidatu se stejnym
    nazvem se vybere ten geograficky nejblizsi anchoru. Pokud i ten
    nejblizsi kandidat je dal nez `max_anchor_dist_m`, povazuje se shoda za
    nedukazpodobnou a vrati se None (radsi chybejici tecka nez spatne
    umistena).

    Fuzzy fallback (kdyz presny nazev nesedi) NEPOUZIVA naivni "jeden retezec
    je podretezcem druheho" - to umelo plest napr. 'Bor, Nova Hospoda' s
    uplne jinou zastavkou 'Novy Bor, Janov, restaurace' jen kvuli nahodne
    spolecnemu slovu. Misto toho se pocita PREKRYV SLOV (min. 70 % kratsiho
    nazvu) pres rychly invertovany index (jen kandidati sdileji aspon jedno
    slovo - ne sken vsech 67k zastavek).

    MODE-AWARENESS (vlak vs bus): nektera mista maji vlakovou stanici A
    autobusovou zastavku se STEJNYM nazvem (napr. "Trpisty" - vlakova
    stanice 1.3 km od "Trpisty" - autobusove zastavky uprostred vesnice).
    Tahle appka sleduje BUS linky, takze pokud hledany nazev sam neznaci
    vlak (zel./nadrazi/vlak), preferuji se kandidati oznaceni jako 'bus'
    pred 'train'. Pokud presna/fuzzy shoda vyjde JEN na vlakovou variantu,
    zkusi se jeste "zachranny" krok - hledani blizke (do 3 km) autobusove
    zastavky s aspon castecne podobnym nazvem, presne pro pripad jako
    Trpisty.
    """
    if not GTFS_STOPS and not STOP_OVERRIDES:
        return None, None
    key = _norm_txt(name)
    if not key:
        return None, None

    target_mode = bus_mode
    if not target_mode:
        wants_train = _name_suggests_train(name)
        target_mode = 'train' if wants_train else 'bus'
    # Pokud nazev obsahuje hint na vlak, vzdy preferuj train rezim
    elif bus_mode == 'bus' and _name_suggests_train(name):
        target_mode = 'train'

    # 0) Rucni oprava z NT rezimu ma VZDY prednost - admin uz to jednou
    # rucne overil a ulozil, takze se uz znovu nehleda v GTFS/Nominatim.
    ov = STOP_OVERRIDES.get(f"{key}|{target_mode}")
    if not ov:
        ov = STOP_OVERRIDES.get(f"{key}|mixed")

    if ov:
        return (ov["lat"], ov["lng"]), "manual"

    if not GTFS_STOPS:
        return None, None

    def mode_ok(idx):
        m = GTFS_MODES[idx] if idx < len(GTFS_MODES) else None
        return (not m) or (m == 'mixed') or (m == target_mode)

    def pick_best(idxs, strict_mode=True):
        """Vybere nejlepsiho kandidata z idxs.
        strict_mode=True: pokud existuje spravny rezim, NIKDY nepouzij spatny
        (toto zabraňuje prirazeni vlakove stanice k bus zastavce se stejnym nazvem).
        strict_mode=False: povoluje fallback na spatny rezim kdyz spravny neni.
        """
        if not idxs:
            return None
            
        # 1. Zastávky, které mají explicitně správný typ (bus/train/mixed)
        exact_mode = [i for i in idxs if i < len(GTFS_MODES) and GTFS_MODES[i] in (target_mode, 'mixed')]
        # 2. Zastávky bez typu (fallback, když nemáme přesnou shodu módu)
        none_mode = [i for i in idxs if i >= len(GTFS_MODES) or not GTFS_MODES[i]]
        
        if exact_mode:
            pool = exact_mode
        elif none_mode:
            pool = none_mode
        elif strict_mode:
            # Spravny rezim vubec neni k dispozici - radsi None nez spatny typ
            return None
        else:
            pool = idxs
            
        if not anchor:
            # Bez anchoru: vrat prvni preferovany (nelze geograficky vybrat)
            _, la, lo = GTFS_STOPS[pool[0]]
            return (la, lo)
        if len(pool) == 1:
            _, la, lo = GTFS_STOPS[pool[0]]
            d = haversine_m(anchor[0], anchor[1], la, lo)
            if d > max_anchor_dist_m:
                return None
            return (la, lo)
        best_coords, best_d = None, None
        for idx in pool:
            _, la, lo = GTFS_STOPS[idx]
            d = haversine_m(anchor[0], anchor[1], la, lo)
            if best_d is None or d < best_d:
                best_d, best_coords = d, (la, lo)
        if best_d is not None and best_d > max_anchor_dist_m:
            return None
        return best_coords

    def idxs_have_mode_ok(idxs):
        return any(mode_ok(i) for i in idxs)

    # 1) Presna shoda normalizovaneho nazvu
    exact_idxs = GTFS_NAME_IDX.get(key, [])
    if exact_idxs:
        if idxs_have_mode_ok(exact_idxs):
            result = pick_best(exact_idxs, strict_mode=True)
            if result:
                return result, "exact"
        # Mame presnou shodu, ale pouze spatneho rezimu - zkus pridat fuzzy
        # kandidaty spravneho rezimu z okoli pred definitivnim vzdanim se
        # (zpracuje se nize v kroku 3)

    # 2) Fuzzy: Jaccard prekryv slov (prunik/sjednoceni, ne jen prunik/min)
    # >= 70 %, hledano jen mezi kandidaty z invertovaneho indexu (sdileji
    # aspon jedno slovo - ne sken vsech 67k zastavek).
    #
    # DULEZITE proc zrovna Jaccard a ne "prunik / kratsi z obou": kdyby se
    # delilo jen kratsi mnozinou, kratsi nazev jako "Kladruby, Vrbice" by
    # VZDY vysel jako 100% shoda s delsim "Kladruby, Vrbice, rozcesti" -
    # i kdyz jde o dve ruzna, nekolik km vzdalena mista. Jaccard navic
    # penalizuje chybejici/navic slovo (delitel je SJEDNOCENI, ne min),
    # takze "...rozcesti" uz nevyjde stejne jako bez nej.
    search_tokens = _tokenize(name)
    candidate_idxs = set()
    fuzzy_matches = []
    if search_tokens and GTFS_TOKEN_IDX:
        for tok in search_tokens:
            candidate_idxs.update(GTFS_TOKEN_IDX.get(tok, ()))
        best_score = 0.0
        for idx in candidate_idxs:
            cand_tokens = GTFS_TOKENS[idx]
            if not cand_tokens:
                continue
            score = len(search_tokens & cand_tokens) / len(search_tokens | cand_tokens)
            if score < 0.7:
                continue
            if score > best_score:
                best_score, fuzzy_matches = score, [idx]
            elif score == best_score:
                fuzzy_matches.append(idx)
        if fuzzy_matches and idxs_have_mode_ok(fuzzy_matches):
            result = pick_best(fuzzy_matches, strict_mode=True)
            if result:
                return result, "fuzzy"

    # 3) "Zachranny" krok: presna/fuzzy shoda existuje, ale JEN spatneho
    # rezimu (typicky: hledas bus zastavku, ale jedine co se naslo pod
    # timhle jmenem je vlakova stanice). Zkus jeste volnejsi shodu (Jaccard
    # >= 0.4) MEZI KANDIDATY CO MAJI ASPON JEDNO SPOLECNE SLOVO, ale jen
    # pokud jsou opravdu blizko (do 3 km) te spatne-rezimove shody - tim se
    # najde napr. "Trpisty, Hospoda"/"Trpisty, rozcesti" (bus) co lezi
    # kousek od vlakove stanice "Trpisty", i kdyz se presne nazvy neshoduji.
    fallback_idxs = exact_idxs or fuzzy_matches
    if fallback_idxs and not idxs_have_mode_ok(fallback_idxs):
        # Pouzij prvni kandidat spatneho rezimu jako geografickou kotvu pro
        # hledani blizke bus zastavky (spatny-rezimova kotva)
        _, la0, lo0 = GTFS_STOPS[fallback_idxs[0]]
        rescue_anchor = (la0, lo0)
        if search_tokens and candidate_idxs:
            rescue = []
            best_rescue_score = 0.0
            for idx in candidate_idxs:
                if not mode_ok(idx):
                    continue
                cand_tokens = GTFS_TOKENS[idx]
                if not cand_tokens:
                    continue
                score = len(search_tokens & cand_tokens) / len(search_tokens | cand_tokens)
                if score < 0.4:
                    continue
                _, la, lo = GTFS_STOPS[idx]
                if haversine_m(rescue_anchor[0], rescue_anchor[1], la, lo) > 3000:
                    continue
                if score > best_rescue_score:
                    best_rescue_score, rescue = score, [idx]
                elif score == best_rescue_score:
                    rescue.append(idx)
            if rescue:
                result = pick_best(rescue, strict_mode=True)
                if result:
                    return result, "fuzzy"
        # Zachranny krok nic nenasel.
        # DULEZITE: pokud hledame bus a nasli jsme POUZE vlak - vrat None!
        # Je lepsi mit chybejici tecku v trase (cervene ?, NT log) nez
        # spatne umistit autobus na vlakove nadrazi.
        # VYJIMKA: pokud neni zadny anchor (zacatek trasy), radsi akceptuj
        # spatny rezim nez nic - admin to muze opravit v NT.
        if anchor is None:
            if exact_idxs:
                result = pick_best(exact_idxs, strict_mode=False)
                if result:
                    return result, "exact"
            if fuzzy_matches:
                result = pick_best(fuzzy_matches, strict_mode=False)
                if result:
                    return result, "fuzzy"
        # S anchorem: radsi None nez spatny rezim
        return None, None

    return None, None


def new_cache_entry(bus_id, trip_id, lat, lng, line, dest, is_train, delay, now,
                     ghost_spz=None, ghost_verified=False, admin_verified=False,
                     ghost_vehicle_type=None, ghost_real_linka_spoj=None, ghost_spoj_num=None):
    if is_train or is_train_vehicle(bus_id, line):
        is_train = True
        ghost_spz = "Neznámá"
        ghost_verified = False
        admin_verified = False
        ghost_vehicle_type = None
        ghost_real_linka_spoj = None
        ghost_spoj_num = None
    return {
        "trip_id": trip_id, "inflow_id": bus_id, "lat": lat, "lng": lng, "bearing": None,
        "line": line, "real_linka_spoj": None if is_train else ghost_real_linka_spoj,
        "spoj_num": None if is_train else ghost_spoj_num,
        "real_zastavka": None, "nearest_stop": None, "destination": dest, "is_train": is_train,
        "raw_delay": delay, "spz": "Neznámá" if is_train else ghost_spz, "spz_verified": False if is_train else ghost_verified,
        "spz_locked": True if is_train else False, "manual_spz": False, "spz_stable_ticks": 0,
        "spz_last_verified": None if is_train else (now if ghost_verified else None), "investigating": False, "investigation_spz": None,
        "investigation_start": None, "first_seen": now, "last_inflow_seen": now,
        "last_seen": now, "last_seen_epoch": now.timestamp(),
        "last_moved": now, "last_moved_lat": lat, "last_moved_lng": lng, "last_moved_epoch": now.timestamp(), "created_at": now, "actual_start_time": None,
        "actual_end_time": None, "first_dep_time": None, "last_dep_time": None,
        "arrival_delay": None, "locked_arrival_delay": False, "_terminal_reached": False,
        "tt_last_fetch": None, "tt_is_fetching": False,
        "status": "Načítání...", "color_class": "bg-green", "is_offline": False, "is_withdrawn": False, "delay_unknown": False,
        "db_first_upsert": False, "_last_db_status": None, "_last_db_linka": None,
        "_end_written": False, "_was_long_stationary": False, "final_delay_display": 0,
        "admin_color_override": None, "admin_status_override": None, "admin_flag": False,
        "bug_locked": False, "bug_lat": None, "bug_lng": None, "admin_lock_display": False, "admin_lock_permanent": False,
        "admin_note": "",
        "admin_driver": "",
        "admin_spz_verified": False if is_train else admin_verified,
        "is_locked_by_admin": False if is_train else bool(admin_verified),
        "_first_move_time": None,
        "spz_frozen": True if is_train else False,
        "spz_last_audit_check": None,
        "skip_spz": True if is_train else False,
        "vehicle_type": None if is_train else ghost_vehicle_type,  # Typ vozidla z PVVD / cache
    }


TT_FETCH_QUEUE = queue.PriorityQueue()
_tt_seq_counter = 0

def queue_tt_fetch(priority, bus_id, cached_dict):
    global _tt_seq_counter
    _tt_seq_counter += 1
    TT_FETCH_QUEUE.put((priority, _tt_seq_counter, bus_id, cached_dict))


def _tt_fetch_worker():
    while True:
        try:
            item = TT_FETCH_QUEUE.get()
            if len(item) == 4:
                priority, _, bus_id, cached_dict = item
            else:
                priority, bus_id, cached_dict = item

            if not cached_dict.get("is_offline"):
                success = fetch_tt_bg(bus_id, cached_dict)
                if not success:
                    # Pokud se seklo (pravděpodobně rate limit), dej si delší pauzu
                    time.sleep(1.5)
            else:
                cached_dict["tt_is_fetching"] = False
            TT_FETCH_QUEUE.task_done()
            time.sleep(0.3) # Rychlejší pro prioritní spoje, pokud se to neseká
        except Exception as e:
            print(f"[PVVD QUEUE ERROR] {e}", flush=True)
            time.sleep(2)

threading.Thread(target=_tt_fetch_worker, daemon=True).start()

def fetch_tt_bg(bus_id, cached_dict):
    success = False
    try:
        cb = int(time.time() * 1000)
        hdr = {'User-Agent': 'Mozilla/5.0', 'X-Requested-With': 'XMLHttpRequest',
               'Referer': 'https://pvvd.idpk.cz/', 'Cache-Control': 'no-cache'}
                
        # 1. Informacni okno vozidla z PVVD (OpenInfoWindow) - obsahuje PRESNY TYP VOZIDLA i LINKU A SPOJ!
        try:
            with opener.open(urllib.request.Request(
                    f"https://pvvd.idpk.cz/Ajax/OpenInfoWindow?id={bus_id}&_={cb}",
                    headers=hdr), timeout=4) as r_info:
                info_raw = r_info.read().decode('utf-8')
            info_unescaped = html.unescape(info_raw)

            # Typ vozidla: <dt>Vozidlo</dt><dd>Setra S 416 LE Business</dd> (PVVD ho nově popisuje jako "Číslo vozidla")
            mv = re.search(r'<dt>\s*(?:Vozidlo|Číslo\s+vozidla)\s*</dt>\s*<dd>\s*(.*?)\s*</dd>', info_unescaped, re.IGNORECASE | re.DOTALL)
            if mv:
                vt_clean = re.sub(r'<[^>]+>', '', mv.group(1)).strip()
                if vt_clean.isdigit():
                    cached_dict["fleet_number"] = vt_clean  # cizí dopravci posílají jen evidenční číslo
                vt_clean = sanitize_vehicle_type(vt_clean)
                if vt_clean and len(vt_clean) > 2 and str(bus_id) not in MANUAL_VEHICLE_TYPES:
                    cached_dict["vehicle_type"] = vt_clean
                    try:
                        b_str = str(bus_id)
                        if b_str in FUSION_ENGINE.registry_by_pvvd:
                            FUSION_ENGINE.registry_by_pvvd[b_str]["vehicle_type"] = vt_clean
                        if b_str in FUSION_ENGINE.parked_by_pvvd:
                            FUSION_ENGINE.parked_by_pvvd[b_str]["vehicle_type"] = vt_clean
                    except Exception:
                        pass
                    success = True

            # Linka a spoj: <dt>Linka / spoj</dt><dd>490745 / 23</dd>
            mls = re.search(r'<dt>\s*Linka\s*/\s*spoj\s*</dt>\s*<dd>\s*([0-9]+)\s*/\s*([0-9]+)\s*</dd>', info_unescaped, re.IGNORECASE)
            if mls:
                r_linka = mls.group(1).strip()
                r_spoj = mls.group(2).strip()
                cached_dict["real_linka_spoj"] = f"{r_linka} / {r_spoj}"
                cached_dict["spoj_num"] = r_spoj
                cached_dict["last_known_spoj"] = r_spoj
                success = True

            # Zastavka: <dt>Zastavka</dt><dd>Primda,Velke Dvorce</dd>
            mz = re.search(r'<dt>\s*(?:Posledn[ií]\s+)?zast[aá]vka\s*</dt>\s*<dd>\s*(.*?)\s*</dd>', info_unescaped, re.IGNORECASE | re.DOTALL)
            if mz:
                z_clean = re.sub(r'<[^>]+>', '', mz.group(1)).strip()
                if z_clean:
                    cached_dict["real_zastavka"] = z_clean
        except Exception as e_info:
            print(f"[PVVD OpenInfoWindow WARN] Bus {bus_id}: {e_info}", flush=True)

        # 2. Jizdni rad a Destinace z GetTimetable
        try:
            with opener.open(urllib.request.Request(
                    f"https://pvvd.idpk.cz/Ajax/GetTimetable?vehicleNumber={bus_id}&currentStopId=0&_={cb}",
                    headers=hdr), timeout=4) as r:
                tt = r.read().decode('utf-8')
            tt_unescaped = html.unescape(tt)
            
            # Extrahuj Linka/Spoj z GetTimetable jako fallback pokud OpenInfoWindow selhal
            if not cached_dict.get("spoj_num"):
                m_cap = re.search(r'class=[\"\']ride-caption[\"\'][^>]*>\s*Linka\s*([0-9]+)[,\s]+spoj\s*([0-9]+)', tt_unescaped, re.IGNORECASE)
                if m_cap:
                    r_linka = m_cap.group(1).strip()
                    r_spoj = m_cap.group(2).strip()
                    cached_dict["real_linka_spoj"] = f"{r_linka} / {r_spoj}"
                    cached_dict["spoj_num"] = r_spoj
                    cached_dict["last_known_spoj"] = r_spoj
                    success = True
                else:
                    m_cap2 = re.search(r'Linka\s*([0-9]{3,7})[,\s/]+spoj\s*([0-9]{1,4})', tt_unescaped, re.IGNORECASE)
                    if m_cap2:
                        r_linka = m_cap2.group(1).strip()
                        r_spoj = m_cap2.group(2).strip()
                        cached_dict["real_linka_spoj"] = f"{r_linka} / {r_spoj}"
                        cached_dict["spoj_num"] = r_spoj
                        cached_dict["last_known_spoj"] = r_spoj
                        success = True
                    else:
                        m_cap3 = re.search(r'(?:Linka\s*/\s*spoj|Linka\s*a\s*spoj)[^0-9]*([0-9]{3,7})\s*/\s*([0-9]{1,4})', tt_unescaped, re.IGNORECASE)
                        if not m_cap3:
                            m_cap3 = re.search(r'\b([0-9]{6})\s*/\s*([0-9]{1,4})\b', tt_unescaped)
                        if m_cap3:
                            r_linka = m_cap3.group(1).strip()
                            r_spoj = m_cap3.group(2).strip()
                            cached_dict["real_linka_spoj"] = f"{r_linka} / {r_spoj}"
                            cached_dict["spoj_num"] = r_spoj
                            cached_dict["last_known_spoj"] = r_spoj
                            success = True
                        else:
                            ml = re.search(r'<span id="currentLineRouteLabel">\s*(.*?)\s*</span>', tt_unescaped, re.IGNORECASE | re.DOTALL)
                            if ml:
                                ls_val = ml.group(1).strip()
                                if ls_val and ls_val != "-- / --" and ls_val != "":
                                    cached_dict["real_linka_spoj"] = ls_val
                                    if "/" in ls_val:
                                        parts = ls_val.split("/")
                                        if len(parts) == 2 and parts[1].strip():
                                            cached_dict["spoj_num"] = parts[1].strip()
                                            cached_dict["last_known_spoj"] = parts[1].strip()
                                            success = True
                
            # Extrahuj casy
            times = re.findall(r'\b\d{2}:\d{2}\b', tt)
            if times:
                cached_dict["first_dep_time"] = times[0]
                cached_dict["last_dep_time"] = times[-1]
                
            # Extrahuj destinaci a vychozi zastavku z tabulky
            stops = re.findall(r'<tr>\s*<td>(.*?)</td>', tt_unescaped, re.IGNORECASE | re.DOTALL)
            if stops:
                cached_dict["first_stop_name"] = stops[0].strip()
                real_dest = stops[-1].strip()
                curr_dest = cached_dict.get("destination", "")
                if "Neznámý" in curr_dest or "-1" in curr_dest or not curr_dest:
                    cached_dict["destination"] = real_dest

            # Ulozime HTML jizdniho radu
            if "nepodařilo načíst" not in tt:
                cached_dict["tt_html"] = tt
                success = True
        except Exception as e_tt:
            print(f"[PVVD GetTimetable WARN] Bus {bus_id}: {e_tt}", flush=True)

        _c_spz = cached_dict.get("spz")
        if _c_spz and _c_spz not in ("Neznámá", "Neznama", "?", "", "None"):
            if _c_spz not in SPZ_MEMORY:
                SPZ_MEMORY[_c_spz] = {}
            if cached_dict.get("vehicle_type") and is_valid_vehicle_type(cached_dict["vehicle_type"]):
                SPZ_MEMORY[_c_spz]["vehicle_type"] = cached_dict["vehicle_type"]
            if cached_dict.get("real_linka_spoj"):
                SPZ_MEMORY[_c_spz]["real_linka_spoj"] = cached_dict["real_linka_spoj"]
            if cached_dict.get("spoj_num"):
                SPZ_MEMORY[_c_spz]["spoj_num"] = cached_dict["spoj_num"]

        return success or bool(cached_dict.get("spoj_num") or cached_dict.get("vehicle_type"))
    except Exception as e:
        print(f"[PVVD FETCH ERROR] Nepodarilo se ziskat spoj pro {bus_id}: {e}", flush=True)
        return False
    finally:
        cached_dict["tt_is_fetching"] = False


def point_in_polygon(lat, lng, poly):
    """Jednoduchý ray-casting test zda bod (lat, lng) leží uvnitř polygonu [[lat, lng], ...]."""
    if not poly or len(poly) < 3:
        return False
    inside = False
    n = len(poly)
    p1x, p1y = poly[0]
    for i in range(n + 1):
        p2x, p2y = poly[i % n]
        if min(p1x, p2x) < lat <= max(p1x, p2x):
            if lng <= max(p1y, p2y):
                if p1x != p2x:
                    xinters = (lat - p1x) * (p2y - p1y) / (p2x - p1x) + p1y
                if p1y == p2y or lng <= xinters:
                    inside = not inside
        p1x, p1y = p2x, p2y
    return inside


def is_bus_inactive_or_in_depot(c):
    """Vrací True, pokud je vůz ve vozovně, odstaven, nebo zmizel z PVVD (nemá důkaz o chybné SPZ)."""
    if not c or c.get("is_withdrawn") or c.get("is_train") or c.get("is_offline"):
        return True
    
    # Zmizel z PVVD (žádný update více než 2 minuty)
    now_p = get_prague_time()
    inflow_sec = safe_diff_seconds(now_p, c.get("last_inflow_seen"), default=999.0)
    if inflow_sec > 120.0:
        return True
        
    stat = str(c.get("status") or "").lower()
    color = str(c.get("color_class") or "").lower()
    
    # Ve vozovně
    if c.get("in_depot") or c.get("_in_depot") or "vozovna" in stat or "depo" in stat or "bg-depot" in color or "bg-yellow" in color:
        return True
        
    # Odstaven
    if "odstaven" in stat or "bg-gray" in color or "bg-grey" in color or "neznám" in stat:
        return True
        
    return False

def is_bus_truly_driving(c):
    """Vrací True pouze pokud autobus skutečně jede na trase (má rychlost / linku a není v depu/odstaven)."""
    if is_bus_inactive_or_in_depot(c):
        return False
        
    line = str(c.get("line") or "").strip()
    if not line or line in ("0", "None", "?", "Manipulace", "Manipulační jízda"):
        return False
        
    stat = str(c.get("status") or "").lower()
    speed = 0.0
    try:
        speed = float(c.get("speed") or 0.0)
    except Exception:
        pass
        
    # Skutečně jede: buď rychlost >= 3 km/h nebo status 'jízda' / 'jede', a nestojí
    if speed >= 3.0 or "jízda" in stat or "jede" in stat:
        return True
        
    # Pokud stojí na zastávce na trase (není konečná/odstaven)
    if "stojí" in stat or "stoji" in stat or "čeká" in stat:
        if "konečná" not in stat and "konecna" not in stat:
            return True
            
    return False


def analyze_spz_anomalies_and_conflicts(auto_resolve=False):
    """
    Diagnostikuje anomálie, neznámé SPZ, duplicity a podezření na chybné SPZ (Body 2, 3, 5).
    Generuje návrhy do SPZ_CONFLICT_PROPOSALS a čistí neplatné stavy.
    """
    global SPZ_CONFLICT_PROPOSALS, INVALID_VERIFICATIONS_LOG, AUTO_RESOLVE_SPZ
    now = get_prague_time()
    now_str = now.strftime("%H:%M:%S")

    # ── 1. Bod 3: Automatické zrušení neplatného admin-ověření pro "NEZNÁMÁ" a "AKTIVNÍ HLEDÁNÍ" ──
    for lk_bid, lk_data in safe_admin_locks_items():
        lk_spz = str(lk_data.get("spz") or "").strip()
        if lk_spz.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI"):
            ADMIN_SPZ_LOCKS.pop(lk_bid, None)

    for bid, c in safe_bus_cache_items():
        spz_val = str(c.get("spz") or "").strip()
        # Pokud má platný záznam v ADMIN_SPZ_LOCKS, synchronizuj ho zpět do c["spz"] (ochrana proti dočasnému vymazání)
        lk = ADMIN_SPZ_LOCKS.get(bid) or ADMIN_SPZ_LOCKS.get(str(bid))
        if lk and lk.get("spz") and normalize_spz_key(lk.get("spz")):
            if not spz_val or not normalize_spz_key(spz_val):
                c["spz"] = lk["spz"]
                spz_val = lk["spz"]

        is_admin_v = bool(c.get("admin_spz_verified") or c.get("admin_flag") or c.get("is_locked_by_admin") or (bid in ADMIN_SPZ_LOCKS) or (str(bid) in ADMIN_SPZ_LOCKS))
        if is_admin_v and (spz_val.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI")):
            c["admin_spz_verified"] = False
            c["admin_flag"] = False
            c["manual_spz"] = False
            c["is_locked_by_admin"] = False
            c["spz_verified"] = False
            c["spz_locked"] = False
            c["spz_frozen"] = False
            c["investigating"] = True
            c["spz"] = "Aktivní hledání"
            ADMIN_SPZ_LOCKS.pop(bid, None)
            ADMIN_SPZ_LOCKS.pop(str(bid), None)

            # Smazání z SQLite DB (spz_cache_local)
            try:
                from local_db import local_spz_purge_invalid_admin
                local_spz_purge_invalid_admin(bid)
            except Exception:
                pass

            # Záznam do logu neplatných ověření pro dashboard
            if not any(x.get("bus_id") == bid for x in INVALID_VERIFICATIONS_LOG[:10]):
                INVALID_VERIFICATIONS_LOG.insert(0, {
                    "time": now_str,
                    "bus_id": bid,
                    "line": c.get("line") or "?",
                    "destination": c.get("destination") or "Neznámý cíl",
                    "reason": "Admin ověřil SPZ jako NEZNÁMÁ / Aktivní hledání. Stav byl smazán a vůz uvolněn na Aktivní hledání."
                })
                if len(INVALID_VERIFICATIONS_LOG) > 60:
                    INVALID_VERIFICATIONS_LOG.pop()

            log_automation_action(
                "spz_purged",
                bid,
                f"Smazáno chybné admin-ověření SPZ pro #{bid}",
                "Systém kompletně vymazal neplatné admin ověření z paměti, zámků i SQLite DB. Vůz přepnut na Aktivní hledání.",
                spz="Aktivní hledání",
                line=c.get("line")
            )

    # ── 2. Bod 2: Detekce a řešení duplicit v SPZ (stolen SPZ) ──
    spz_groups = {}
    for bid, c in safe_bus_cache_items():
        if c.get("is_withdrawn") or c.get("is_train"):
            continue
        spz_val = str(c.get("spz") or "").strip()
        if not spz_val or spz_val.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI"):
            continue
        spz_groups.setdefault(spz_val, []).append((bid, c))

    for spz_val, buses in spz_groups.items():
        if len(buses) > 1:
            admin_verified_buses = [b for b in buses if (b[1].get("admin_spz_verified") or b[1].get("is_locked_by_admin") or (str(b[0]) in ADMIN_SPZ_LOCKS))]
            if len(admin_verified_buses) >= 2:
                # KRITICKÝ KONFLIKT: 2x stejná SPZ ověřená adminem!
                # Podle striktního pravidla uživatele (Bod 3): NIKDY NEMAŽEME SPZ ani u jednoho IDčka!
                # Zapíšeme konflikt do dashboardu i do SPZ_CONFLICT_PROPOSALS a ponecháme oběma.
                bus_a_id, bus_a_c = admin_verified_buses[0]
                bus_b_id, bus_b_c = admin_verified_buses[1]
                bus_a_c["admin_spz_conflict"] = True
                bus_b_c["admin_spz_conflict"] = True
                bus_a_c["spz_conflict_warn"] = True
                bus_b_c["spz_conflict_warn"] = True
                prop_id = f"admin_dup_{spz_val}_{bus_a_id}_{bus_b_id}"

                a_lat = bus_a_c.get("lat") or 0
                a_lng = bus_a_c.get("lng") or 0
                b_lat = bus_b_c.get("lat") or 0
                b_lng = bus_b_c.get("lng") or 0
                dist_between = round(haversine_m(a_lat, a_lng, b_lat, b_lng)) if (a_lat and b_lat) else 0

                existing_prop = SPZ_CONFLICT_PROPOSALS.get(prop_id)
                reason = (
                    f"🚨 KRITICKÝ KONFLIKT: Dva vozy (#{bus_a_id} L{bus_a_c.get('line') or '?'} a #{bus_b_id} L{bus_b_c.get('line') or '?'}) "
                    f"mají obě adminem ověřenou stejnou SPZ '{spz_val}'! "
                    f"Vzdálenost mezi nimi je {dist_between}m. "
                    f"Systém SPZ nemaže – vyžaduje se MANUÁLNÍ ROZHODNUTÍ v dashboardu."
                )
                if not existing_prop or existing_prop.get("status") == "pending":
                    SPZ_CONFLICT_PROPOSALS[prop_id] = {
                        "id": prop_id,
                        "type": "admin_duplicate_conflict",
                        "requires_manual": True,
                        "spz": spz_val,
                        "bus_id": bus_a_id,
                        "line": bus_a_c.get("line") or "?",
                        "destination": bus_a_c.get("destination") or "Neznámý cíl",
                        "current_spz": spz_val,
                        "proposed_spz": "Manuální rozhodnutí",
                        "conflict_with_id": bus_b_id,
                        "conflict_with_line": bus_b_c.get("line") or "?",
                        "conflict_with_dest": bus_b_c.get("destination") or "Neznámý cíl",
                        "dist_between": dist_between,
                        "map_url_bus": f"https://datacorebot.koyeb.app/mapa?track={bus_a_id}",
                        "map_url_conflict": f"https://datacorebot.koyeb.app/mapa?track={bus_b_id}",
                        "options": [
                            {"action": "keep_first", "label": f"Ponechat vozu #{bus_a_id}"},
                            {"action": "keep_second", "label": f"Ponechat vozu #{bus_b_id}"},
                            {"action": "keep_both", "label": "Ponechat oběma (výjimka)"}
                        ],
                        "reason": reason,
                        "status": "pending",
                        "created_at": now_str
                    }
                    if not existing_prop:
                        log_automation_action(
                            "admin_spz_conflict",
                            bus_a_id,
                            f"Kritický konflikt: 2x Admin SPZ {spz_val}",
                            reason,
                            spz=spz_val,
                            line=bus_a_c.get("line")
                        )
                # PŘESKOČIT automatické rozluštění pro tuto SPZ – ani jeden vůz nesmí mít smazanou SPZ!
                continue

            def _score_bus(item):
                b_id, b_c = item
                score = 0
                if b_c.get("admin_spz_verified") or b_c.get("is_locked_by_admin") or (str(b_id) in ADMIN_SPZ_LOCKS):
                    score += 10000
                if b_c.get("spz_verified"):
                    score += 200
                if b_c.get("spz_3factor"):
                    score += 150
                if b_c.get("spz_stable_ticks", 0) >= 3:
                    score += min(b_c.get("spz_stable_ticks", 0) * 10, 100)
                mem = SPZ_MEMORY.get(spz_val) or {}
                if b_c.get("line") and mem.get("line") and b_c.get("line") == mem.get("line"):
                    score += 100
                if b_c.get("raw_delay") is not None:
                    score += 10
                # Živá poloha přímo u vysílače Arriva s touto SPZ a na stejné lince
                b_lat = b_c.get("lat") or 0
                b_lng = b_c.get("lng") or 0
                if b_lat and b_lng and LATEST_ARRIVA_DATA:
                    for ba in LATEST_ARRIVA_DATA:
                        if (ba.get("spz") or "").strip() == spz_val:
                            ba_lat = ba.get("latitude") or 0
                            ba_lon = ba.get("longitude") or 0
                            if ba_lat and ba_lon:
                                dist_to_arr = haversine_m(b_lat, b_lng, ba_lat, ba_lon)
                                if dist_to_arr <= 500:
                                    score += 350
                                elif dist_to_arr <= 1000:
                                    score += 150
                                if _arriva_line_matches(b_c.get("line") or "", ba):
                                    score += 250
                return score

            sorted_buses = sorted(buses, key=_score_bus, reverse=True)
            legit_bid, legit_c = sorted_buses[0]
            for thief_bid, thief_c in sorted_buses[1:]:
                # Vůz s admin zámkem NIKDY nesmí přijít o SPZ (Bod 3)
                if thief_c.get("admin_spz_verified") or thief_c.get("is_locked_by_admin") or (str(thief_bid) in ADMIN_SPZ_LOCKS):
                    continue

                # Bod 1 uživatele: Pokud je vůz ve vozovně, odstaven nebo zmizel z PVVD, systém nemá důkaz o chybné SPZ -> NEŘEŠIT automoderace!
                if is_bus_inactive_or_in_depot(thief_c) or is_bus_inactive_or_in_depot(legit_c):
                    continue

                prop_id = f"dup_{spz_val}_{thief_bid}"
                existing_prop = SPZ_CONFLICT_PROPOSALS.get(prop_id)
                # Pokud již bylo vyřešeno a SPZ už duplicitní není, přeskočit
                if existing_prop and existing_prop.get("status") in ("rejected", "resolved") and thief_c.get("spz") != spz_val:
                    continue

                t_lat = thief_c.get("lat") or 0
                t_lng = thief_c.get("lng") or 0
                t_line = str(thief_c.get("line") or "").strip()
                l_lat = legit_c.get("lat") or 0
                l_lng = legit_c.get("lng") or 0
                dist_between = round(haversine_m(t_lat, t_lng, l_lat, l_lng)) if (t_lat and l_lat) else 0

                # ── Hledání alternativního vysílače na Arriva mapě pro vůz thief_bid ──
                # PRAVIDLO: POUZE při shodě linky a spolehlivé jistotě (do 850m)! Žádné tipování naslepo.
                best_cand_spz = None
                best_cand_dist = 999999
                best_cand_line = ""
                is_reliable = False

                t_dest = str(thief_c.get("destination") or "").strip()
                t_dest_norm = _norm_txt(t_dest)
                t_bearing = thief_c.get("bearing")
                t_inact = safe_diff_seconds(now, thief_c.get("last_inflow_seen"), default=99.0 * 60.0) / 60.0

                # SPZ obsazené jinými vozy nebo admin zámky (normovaný klíč)
                taken_spzs = {
                    normalize_spz_key(c_other.get("spz"))
                    for bid_other, c_other in safe_bus_cache_items()
                    if str(bid_other) != str(thief_bid) and c_other.get("spz") and normalize_spz_key(c_other.get("spz"))
                }
                for lk_bid_o, lk_o in safe_admin_locks_items():
                    if str(lk_bid_o) != str(thief_bid) and isinstance(lk_o, dict) and lk_o.get("spz"):
                        nk_o = normalize_spz_key(lk_o.get("spz"))
                        if nk_o:
                            taken_spzs.add(nk_o)

                if t_lat and t_lng and t_line and t_inact <= 2.5 and LATEST_ARRIVA_DATA:
                    candidates = []
                    for b_a in LATEST_ARRIVA_DATA:
                        a_spz = (b_a.get("spz") or "").strip()
                        if not a_spz or a_spz == spz_val or a_spz.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI"):
                            continue
                        a_norm = normalize_spz_key(a_spz)
                        if not a_norm or a_norm in taken_spzs:
                            continue

                        ok_m, score, detail, d_cand = check_arriva_candidate_match(thief_c, b_a, max_dist=850)
                        if not ok_m:
                            continue

                        candidates.append({
                            "spz": a_spz,
                            "dist": d_cand,
                            "score": score,
                            "lat": b_a.get("latitude") or 0,
                            "lng": b_a.get("longitude") or 0,
                            "line": str(b_a.get("linkNumber") or b_a.get("linkNumberAlias") or t_line).strip(),
                            "detail": detail
                        })

                    if candidates:
                        candidates.sort(key=lambda x: x["score"])
                        top = candidates[0]
                        best_cand_spz = top["spz"]
                        best_cand_dist = top["dist"]
                        best_cand_line = top["line"]
                        is_reliable = True

                if is_reliable and best_cand_spz:
                    proposed_spz = best_cand_spz
                    reason = (f"Vůz #{thief_bid} (L{t_line}) měl duplicitní SPZ '{spz_val}' patřící vozu #{legit_bid} ({dist_between}m). "
                              f"Na Arriva mapě byl pro vůz #{thief_bid} spolehlivě nalezen vysílač s SPZ '{best_cand_spz}' "
                              f"({best_cand_dist:.0f}m na stejné lince {best_cand_line}).")
                    resolution_found = True
                else:
                    proposed_spz = "Aktivní hledání"
                    reason = (f"Konflikt SPZ: Vozy #{legit_bid} a #{thief_bid} (L{t_line}) mají shodnou SPZ '{spz_val}' ({dist_between}m). "
                              f"Automatika nenalezla jednoznačné přiřazení pro vůz #{thief_bid} na lince {t_line}. Návrh předán dispečerovi.")
                    resolution_found = False

                proposal = {
                    "id": prop_id,
                    "type": "duplicate",
                    "spz": spz_val,
                    "bus_id": thief_bid,
                    "line": t_line or "?",
                    "destination": thief_c.get("destination") or "Neznámý cíl",
                    "current_spz": spz_val,
                    "proposed_spz": proposed_spz,
                    "has_candidate": bool(is_reliable and best_cand_spz),
                    "candidate_spz": best_cand_spz or "",
                    "candidate_dist": round(best_cand_dist) if best_cand_spz else None,
                    "conflict_with_id": legit_bid,
                    "conflict_with_line": legit_c.get("line") or "?",
                    "dist_between": dist_between,
                    "map_url_bus": f"https://datacorebot.koyeb.app/mapa?track={thief_bid}",
                    "map_url_conflict": f"https://datacorebot.koyeb.app/mapa?track={legit_bid}",
                    "options": [
                        {"action": "keep_legit", "label": f"Ponechat vozu #{legit_bid} (uvolnit #{thief_bid})"},
                        {"action": "assign_thief", "label": f"Přiřadit vozu #{thief_bid} (uvolnit #{legit_bid})"},
                        {"action": "release_both", "label": "Uvolnit oba na Aktivní hledání"}
                    ],
                    "reason": reason,
                    "status": "pending",
                    "created_at": now_str
                }

                if resolution_found and (auto_resolve or AUTO_RESOLVE_SPZ) and FUSION_ENGINE.spz_evidence(
                        str(thief_bid), normalize_spz_key(best_cand_spz), top["lat"], top["lng"], 600, 6):
                    # Automatické rozluštění v reálném čase pouze pokud byla nalezena jistá alternativa
                    thief_c["spz"] = proposed_spz
                    thief_c["spz_verified"] = bool(is_reliable and best_cand_spz)
                    thief_c["spz_locked"] = bool(is_reliable and best_cand_spz)
                    thief_c["manual_spz"] = False
                    thief_c["admin_spz_verified"] = False
                    thief_c["admin_flag"] = False
                    try:
                        FUSION_ENGINE.registry_by_pvvd.setdefault(str(thief_bid), {})["spz"] = proposed_spz
                        FUSION_ENGINE.registry_by_pvvd[str(thief_bid)]["spz_verified"] = bool(is_reliable and best_cand_spz)
                        if is_reliable and best_cand_spz:
                            FUSION_ENGINE.registry_by_pvvd[str(thief_bid)]["locked_spz"] = proposed_spz
                    except Exception:
                        pass
                    proposal["status"] = "auto_resolved"
                    proposal["resolution_note"] = (f"Automode vyřešil duplicitu: SPZ '{spz_val}' ponechána vozu #{legit_bid}. "
                                                   f"Vůz #{thief_bid} spolehlivě přepnut na SPZ '{best_cand_spz}' nalezenou na Arriva mapě ({best_cand_dist:.0f}m na lince {best_cand_line}).")
                    log_spz_change(thief_bid, spz_val, best_cand_spz, reason="automode_duplicate_resolved", admin_note=f"Nalezena spolehlivá SPZ z Arrivy ({best_cand_dist:.0f}m na L{best_cand_line})")
                    log_automation_action("duplicate_resolved", thief_bid, f"Automode vyřešil duplicitu SPZ {spz_val}", proposal["resolution_note"], spz=best_cand_spz, line=t_line)
                    print(f"[AUTO-RESOLVE SPZ] {proposal['resolution_note']}", flush=True)
                else:
                    # Nejednoznačný konflikt bez admin locku -> označit a poslat s možnostmi do dashboardu (Bod 3)
                    thief_c["spz_conflict_warn"] = True
                    legit_c["spz_conflict_warn"] = True
                    if not existing_prop:
                        log_automation_action("spz_conflict_unresolved", thief_bid, f"Nerozhodnutý konflikt SPZ {spz_val}", reason, spz=spz_val, line=t_line)

                SPZ_CONFLICT_PROPOSALS[prop_id] = proposal

    # ── 3. Bod 5: Systém má podezření, že ověřená SPZ je špatná / kontrola admin zámků ──
    for bid, c in safe_bus_cache_items():
        if c.get("is_withdrawn") or c.get("is_train"):
            continue
        current_spz = str(c.get("spz") or "").strip()
        if not current_spz or current_spz.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI"):
            continue

        # Bod 1 uživatele: Pokud je vůz ve vozovně, odstaven nebo zmizel z PVVD -> neřešit automoderace! Pouze když bus fakt jede.
        if not is_bus_truly_driving(c):
            continue

        is_admin_locked = bool(c.get("admin_spz_verified") or c.get("is_locked_by_admin") or (str(bid) in ADMIN_SPZ_LOCKS))
        c_lat = c.get("lat") or 0
        c_lng = c.get("lng") or 0
        c_line = str(c.get("line") or "").strip()

        # 3A. Bod 1: Kontrola špatně uzamčených SPZ adminem když bus fakt jede
        if is_admin_locked:
            cand_spz = None
            cand_dist = 999999
            cand_line = ""
            if LATEST_ARRIVA_DATA and c_lat and c_lng and c_line:
                for b_a in LATEST_ARRIVA_DATA:
                    a_spz = (b_a.get("spz") or "").strip()
                    if not a_spz or a_spz == current_spz or a_spz.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI"):
                        continue
                    ok_m, score, detail, d_cand = check_arriva_candidate_match(c, b_a, max_dist=850)
                    if ok_m and d_cand < cand_dist:
                        cand_dist = d_cand
                        cand_spz = a_spz
                        cand_line = str(b_a.get("linkNumber") or b_a.get("linkNumberAlias") or c_line).strip()
            
            mem = SPZ_MEMORY.get(current_spz)
            far_mem = False
            mem_dist = 0
            mem_line = ""
            if mem:
                mem_lat = mem.get("last_arriva_lat") or 0
                mem_lng = mem.get("last_arriva_lng") or 0
                mem_line = str(mem.get("line") or "").strip()
                if mem_lat and c_lat and mem_line and c_line and mem_line != c_line:
                    mem_dist = haversine_m(c_lat, c_lng, mem_lat, mem_lng)
                    if mem_dist > 10000:
                        far_mem = True

            if cand_spz or far_mem:
                prop_id = f"admin_doubt_{bid}_{current_spz}"
                existing_prop = SPZ_CONFLICT_PROPOSALS.get(prop_id)
                if not existing_prop or existing_prop.get("status") == "pending":
                    discovery_parts = []
                    if cand_spz:
                        discovery_parts.append(f"Přímo u jedoucího vozu #{bid} (L{c_line}) detekován vysílač Arriva s SPZ '{cand_spz}' (odchylka {round(cand_dist)}m na lince {cand_line})")
                    if far_mem:
                        discovery_parts.append(f"Zamknutá SPZ '{current_spz}' byla v telemetrii detekována na lince {mem_line} ve vzdálenosti {mem_dist/1000:.1f} km")
                    
                    reason = f"🚨 SYSTÉM OBJEVIL CHYBNÝ ADMIN ZÁMEK: Vůz #{bid} má adminem uzamčenu SPZ '{current_spz}'. Zjištěná fakta: " + "; ".join(discovery_parts) + ". Systém admin zámek sám nemaže, vyžaduje vaše schválení."
                    
                    SPZ_CONFLICT_PROPOSALS[prop_id] = {
                        "id": prop_id,
                        "type": "admin_lock_conflict",
                        "requires_manual": True,
                        "spz": current_spz,
                        "bus_id": bid,
                        "line": c_line,
                        "destination": c.get("destination") or "Neznámý cíl",
                        "current_spz": current_spz,
                        "proposed_spz": cand_spz or "Aktivní hledání",
                        "has_candidate": bool(cand_spz),
                        "candidate_spz": cand_spz or "",
                        "candidate_dist": round(cand_dist) if cand_spz else None,
                        "map_url_bus": f"https://datacorebot.koyeb.app/mapa?track={bid}",
                        "options": [
                            {"action": "apply_discovered", "label": f"Přepnout na nalezenou SPZ '{cand_spz}'"} if cand_spz else {"action": "release_search", "label": "Uvolnit na Aktivní hledání"},
                            {"action": "keep_admin", "label": f"Ponechat admin zámek '{current_spz}'"}
                        ],
                        "reason": reason,
                        "status": "pending",
                        "created_at": now_str
                    }
                    if not existing_prop:
                        log_automation_action("admin_lock_conflict", bid, f"Zjištěn chybný admin zámek u #{bid} (SPZ {current_spz})", reason, spz=current_spz, line=c_line)

        # 3B. Bod 5: Podezření na chybnou systémově ověřenou SPZ (pouze když bus fakt jede a není admin-locked)
        elif c.get("spz_verified"):
            mem = SPZ_MEMORY.get(current_spz)
            if mem:
                mem_lat = mem.get("last_arriva_lat") or 0
                mem_lng = mem.get("last_arriva_lng") or 0
                mem_line = str(mem.get("line") or "").strip()

                if mem_lat and c_lat and mem_line and c_line and mem_line != c_line:
                    dist = haversine_m(c_lat, c_lng, mem_lat, mem_lng)
                    if dist > 12000:  # Vzdálenost více než 12 km na jiné lince
                        prop_id = f"mismatch_{bid}_{current_spz}"
                        existing_prop = SPZ_CONFLICT_PROPOSALS.get(prop_id)
                        if not existing_prop or existing_prop.get("status") not in ("rejected", "resolved"):
                            # Hledej kandidáta na lince c_line
                            cand_spz = None
                            cand_dist = 999999
                            if LATEST_ARRIVA_DATA:
                                for b_a in LATEST_ARRIVA_DATA:
                                    a_spz = (b_a.get("spz") or "").strip()
                                    if not a_spz or a_spz == current_spz: continue
                                    a_lat = b_a.get("latitude") or 0
                                    a_lon = b_a.get("longitude") or 0
                                    if not a_lat or not a_lon: continue
                                    if _arriva_line_matches(c_line, b_a):
                                        d_c = haversine_m(c_lat, c_lng, a_lat, a_lon)
                                        if d_c < cand_dist and d_c <= 1500:
                                            cand_dist = d_c
                                            cand_spz = a_spz

                            if cand_spz:
                                proposed_spz = cand_spz
                                reason = (f"Vůz #{bid} má chybnou SPZ '{current_spz}' (na Arriva mapě vzdálena {dist/1000:.1f} km na lince {mem_line}). "
                                          f"V bezprostřední blízkosti vozu #{bid} vysílá na lince {c_line} SPZ '{cand_spz}' ({cand_dist:.0f} m)!")
                            else:
                                proposed_spz = "Aktivní hledání"
                                reason = (f"Vůz #{bid} jezdí na lince {c_line}, ale SPZ '{current_spz}' byla zaznamenána "
                                          f"na lince {mem_line} ve vzdálenosti {dist/1000:.1f} km. "
                                          f"Systém doporučuje uvolnit SPZ na Aktivní hledání.")

                            SPZ_CONFLICT_PROPOSALS[prop_id] = {
                                "id": prop_id,
                                "type": "verified_doubt",
                                "spz": current_spz,
                                "bus_id": bid,
                                "line": c_line,
                                "destination": c.get("destination") or "Neznámý cíl",
                                "current_spz": current_spz,
                                "proposed_spz": proposed_spz,
                                "has_candidate": bool(cand_spz),
                                "candidate_spz": cand_spz or "",
                                "candidate_dist": round(cand_dist) if cand_spz else None,
                                "map_url_bus": f"https://datacorebot.koyeb.app/mapa?track={bid}",
                                "reason": reason,
                                "status": "pending",
                                "created_at": now_str
                            }

    # ── 4. Aktivní hlídání vozů (Uživatel zapnul sledování, dokud nevyjedou na Arriva mapu) ──
    resolved_watched = []
    for w_bid in list(WATCHED_SPZ_BUSES):
        w_c = GLOBAL_BUS_CACHE.get(str(w_bid))
        if not w_c or w_c.get("is_withdrawn") or w_c.get("is_train"):
            continue
        w_lat = w_c.get("lat") or 0
        w_lng = w_c.get("lng") or 0
        w_line = str(w_c.get("line") or "").strip()

        # Hledáme, zda se na Arriva mapě již objevil vysílač pro tento hlídaný vůz
        if w_lat and w_lng and w_line and LATEST_ARRIVA_DATA:
            best_arr_spz = None
            best_arr_dist = 999999
            best_arr_score = 999999
            for b_a in LATEST_ARRIVA_DATA:
                a_spz = (b_a.get("spz") or "").strip()
                if not a_spz or a_spz.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI"):
                    continue
                ok_m, score, detail, dist_m = check_arriva_candidate_match(w_c, b_a, max_dist=850)
                if ok_m and score < best_arr_score:
                    best_arr_score = score
                    best_arr_dist = dist_m
                    best_arr_spz = a_spz

            if best_arr_spz:
                # Vůz vyjel a systém nalezl jeho vysílač na Arriva mapě!
                w_c["spz"] = best_arr_spz
                w_c["spz_verified"] = True
                w_c["spz_locked"] = True
                w_c["manual_spz"] = False
                bind_bus_to_spz_metadata(w_c, best_arr_spz)
                log_spz_change(w_bid, "Aktivní hledání", best_arr_spz, reason="watched_bus_auto_paired", admin_note=f"Hlídaný vůz vyjel na linku {w_line} -> Arriva match {round(best_arr_dist)}m")
                log_automation_action("watched_bus_resolved", w_bid, f"Hlídaný vůz #{w_bid} vyjel na linku {w_line}", f"Systém úspěšně zachytil vysílač z Arriva mapy a přiřadil SPZ '{best_arr_spz}' ({round(best_arr_dist)}m na lince {w_line}).", spz=best_arr_spz, line=w_line)
                resolved_watched.append(str(w_bid))
                print(f"[WATCHED BUS] Vůz #{w_bid} vyjel na linku {w_line}! Přiřazena SPZ {best_arr_spz} ({round(best_arr_dist)}m)", flush=True)

    if resolved_watched:
        for r_bid in resolved_watched:
            WATCHED_SPZ_BUSES.discard(r_bid)
        _save_spz_settings()

# Rate-limiting pro /api/priority_spoj endpoint
_PRIORITY_SPOJ_RATE = {}  # {bus_id: timestamp}
PRIORITY_SPOJ_COOLDOWN_SEC = 30  # Min 30s mezi requesty na stejny bus
PRIORITY_SPOJ_GLOBAL_LIMIT = {}  # {ip: [timestamps]} - anti-DDoS


def log_spz_change(bus_id, old_spz, new_spz, reason="auto", admin_note=""):
    """Zaznamena a propise kazdou zmenu SPZ do historie, do notifikaci a do modulu vozoven."""
    if not new_spz or new_spz == old_spz:
        return
    bid_str = str(bus_id)
    sys_log(f"[SPZ-ZMENA] Bus {bid_str}: '{old_spz}' -> '{new_spz}' (duvod: {reason})")
    
    # 1. Rotujici debug buffer
    _SPZ_DEBUG_LOG.append({
        "time": get_prague_time().strftime("%H:%M:%S"),
        "bus_id": bid_str,
        "event": "SPZ_CHANGED",
        "old_spz": old_spz or "Neznámá",
        "new_spz": new_spz,
        "reason": reason,
        "note": admin_note
    })
    if len(_SPZ_DEBUG_LOG) > _SPZ_DEBUG_LOG_MAX:
        _SPZ_DEBUG_LOG.pop(0)

    # 2. Propis do modulu vozoven (DEPOT_ACTIVE_SESSIONS a DB)
    if bid_str in DEPOT_ACTIVE_SESSIONS:
        _depot_update_spz(DEPOT_ACTIVE_SESSIONS[bid_str], new_spz)

    # 3. Propis do historie v DB a vázání řidiče / poznámky k SPZ
    c = GLOBAL_BUS_CACHE.get(bid_str) or GLOBAL_BUS_CACHE.get(int(bid_str) if bid_str.isdigit() else None)
    if c:
        c["spz"] = new_spz
        try:
            db_c = get_db_client()
            if db_c and new_spz not in ("Neznámá", "Neznama", "Aktivní hledání"):
                upsert_to_history(db_c, c)
        except Exception:
            pass

        # Vázání řidiče a poznámky k SPZ (cestují výhradně s danou SPZ)
        norm_new = normalize_spz_key(new_spz)
        if not norm_new:
            # SPZ byla smazána nebo nastavena na Aktivní hledání -> řidič i poznámka z vozu ZMIZÍ
            c["admin_driver"] = ""
            c["admin_note"] = ""
            if bid_str in ADMIN_SPZ_LOCKS:
                ADMIN_SPZ_LOCKS[bid_str]["admin_driver"] = ""
                ADMIN_SPZ_LOCKS[bid_str]["admin_note"] = ""
        else:
            bind_bus_to_spz_metadata(c, new_spz)
            sys_log(f"[SPZ-BIND] K vozu #{bid_str} s SPZ '{new_spz}' naskočil řidič '{c.get('admin_driver')}' a poznámka '{c.get('admin_note')}'")

    # 4. Propis do notifikaci (aktualizace navazanych pravidel)
    try:
        db_c = get_db_client()
        if db_c:
            db_c.table("bus_notifications").update({
                "label": f"SPZ {new_spz}"
            }).eq("identifier", bid_str).eq("identifier_type", "bus_id").execute()
    except Exception:
        pass

    # 5. Automatický záznam do AUTOMATION_ACTIVITY_LOG pro dashboard (Bod 2 & 5)
    try:
        c_item = GLOBAL_BUS_CACHE.get(bid_str) or GLOBAL_BUS_CACHE.get(int(bid_str) if bid_str.isdigit() else None) or {}
        line_item = c_item.get("line") or ""
        log_automation_action(
            "spz_change",
            bid_str,
            f"Změna SPZ vozu #{bid_str}: {old_spz or 'Neznámá'} -> {new_spz}",
            f"Důvod: {reason}. {admin_note}".strip(),
            spz=new_spz,
            line=line_item
        )
    except Exception:
        pass


def close_previous_trips(db, spz, current_trip_id, end_time_str, end_lat=None, end_lng=None, end_stop=None):
    """Uzavře všechny předchozí otevřené jízdy pro danou SPZ při zahájení nového spoje."""
    if not spz or spz in ("Neznámá", "Neznama", "?", "", "None"):
        return
    # Uzavřeme v lokální SQLite databázi
    try:
        from local_db import local_bus_history_close
        local_bus_history_close(
            trip_id=current_trip_id,
            end_actual=end_time_str,
            end_lat=end_lat,
            end_lng=end_lng,
            end_stop=end_stop or "Ukončeno (Nový spoj zahájen)",
            status="Ukončeno (Nový spoj zahájen)"
        )
    except Exception:
        pass
    if not db:
        return
    def _do_close():
        try:
            resp = db.table("bus_history").select("trip_id").eq("spz", spz) \
                     .is_("end_actual", None).neq("trip_id", current_trip_id).execute()
            for row in (resp.data or []):
                try:
                    upd = {
                        "end_actual": end_time_str,
                        "status": f"Ukončeno (posl. zast.: {end_stop or '?'})",
                        "updated_at": get_prague_time().isoformat(),
                    }
                    if end_lat is not None:
                        upd["end_lat"] = end_lat
                        upd["last_lat"] = end_lat
                    if end_lng is not None:
                        upd["end_lng"] = end_lng
                        upd["last_lng"] = end_lng
                    db.table("bus_history").update(upd).eq("trip_id", row["trip_id"]).execute()
                except Exception:
                    pass
        except Exception:
            pass
    threading.Thread(target=_do_close, daemon=True).start()


def close_active_trip(c, end_time_str=None, end_lat=None, end_lng=None, end_stop=None, reason="Ukončeno"):
    """
    Kompletně a bezpečně uzavře aktuální jízdu / spoj vozidla:
    - Zapíše čas ukončení (end_actual)
    - Zapíše přesnou koncovou GPS polohu (end_lat, end_lng, last_lat, last_lng)
    - Zapíše koncovou zastávku / místo (end_stop)
    - Zapíše do Supabase DB i do lokální persistentní SQLite databáze.
    """
    if not c:
        return
    trip_id = c.get("trip_id")
    spz = c.get("spz")
    if not trip_id or not spz or spz in ("Neznámá", "Neznama", "?", "", "None"):
        return
    if not c.get("actual_start_time") and not c.get("_history_written"):
        return
    if c.get("_trip_closed"):
        return

    now_prague = get_prague_time()
    t_end = end_time_str or now_prague.strftime('%H:%M')
    t_lat = end_lat if end_lat is not None else c.get("lat")
    t_lng = end_lng if end_lng is not None else c.get("lng")
    t_stop = end_stop or c.get("nearest_stop") or c.get("real_zastavka") or c.get("destination") or "Konečná"

    status_msg = f"{reason}"
    if t_stop and t_stop not in status_msg:
        status_msg = f"{status_msg} (konec: {t_stop})"

    # 1. Okamžitý zápis do lokální SQLite databáze (100% spolehlivost)
    try:
        from local_db import local_bus_history_close
        local_bus_history_close(
            trip_id=trip_id,
            end_actual=t_end,
            end_lat=t_lat,
            end_lng=t_lng,
            end_stop=t_stop,
            status=status_msg
        )
    except Exception as e_loc:
        print(f"[HISTORY-CLOSE-LOCAL] Chyba: {e_loc}", flush=True)

    c["actual_end_time"] = t_end
    c["_trip_closed"] = True

    # 2. Zápis do Cloudflare D1 (bus_trips) přes trvalou frontu – přežije vyčerpaný limit i výpadek
    def _do_cloud_close(tid, t_end_val, lat_val, lng_val, stat_val):
        try:
            from cloudflare_d1 import get_d1_client as get_d1
            # Denní strop pro historii jízd v D1 (lokální SQLite má vše; D1 je jen kopie)
            _tk = datetime.now(ZoneInfo("Europe/Prague")).strftime("%Y-%m-%d")
            _cnt = globals().setdefault("_BUS_TRIPS_D1_COUNT", {"d": _tk, "n": 0})
            if _cnt["d"] != _tk:
                _cnt["d"], _cnt["n"] = _tk, 0
            if _cnt["n"] >= int(os.environ.get("D1_BUS_TRIPS_DAILY_CAP", "5000")):
                return
            _cnt["n"] += 1
            _d1 = get_d1()
            first_s = c.get("first_stop_name") or ""
            first_t = c.get("actual_start_time") or c.get("first_dep_time") or ""
            f_linka = c.get("real_linka_spoj") or c.get("line") or ""
            spoj_v = str(c.get("spoj_num") or "")
            b_id = str(c.get("inflow_id") or c.get("bus_id") or "")
            del_m = int(c.get("delay") or 0)
            
            row = {
                "trip_id": str(tid),
                "bus_id": b_id,
                "spz": str(spz),
                "linka": str(f_linka),
                "spoj": spoj_v,
                "first_stop": str(first_s),
                "first_stop_time": str(first_t),
                "last_stop": str(t_stop or ""),
                "last_stop_time": str(t_end_val or ""),
                "end_lat": float(lat_val) if lat_val is not None else None,
                "end_lng": float(lng_val) if lng_val is not None else None,
                "delay_min": del_m,
                "status": str(stat_val or "COMPLETED")
            }
            _d1.execute_durable(
                f"INSERT INTO bus_trips ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
        except Exception as e_d1_tr:
            print(f"[D1-TRIP-CLOSE] Chyba zápisu bus_trips: {e_d1_tr}", flush=True)

    threading.Thread(target=_do_cloud_close, args=(trip_id, t_end, t_lat, t_lng, status_msg), daemon=True).start()


def close_trip_on_disappear(db, c, end_time_str, end_lat=None, end_lng=None, reason="Zmizel z PVVD"):
    """Uzavře jízdu při zmizení vozu ze signálu / PVVD."""
    close_active_trip(c, end_time_str=end_time_str, end_lat=end_lat, end_lng=end_lng,
                      end_stop=c.get("nearest_stop") or c.get("real_zastavka"), reason=reason)


def _is_tracked_line(linka_str):
    if not linka_str:
        return False
    clean = str(linka_str).strip()
    if clean in ("0", "-1", "None", "Neznámá", "Neznama", "?", "", "False"):
        return False
    return True


def upsert_to_history(db, c):
    global TRACKED_SPZS
    if not c or c.get("is_train") or is_train_vehicle(c.get("inflow_id") or c.get("bus_id") or "", c.get("line") or ""):
        return
    spz = c.get("spz")
    if not spz or spz in ("Neznámá", "Neznama", "?", "", "None", "Aktivní hledání", "Aktivni hledani"):
        return
    final_linka = c.get("real_linka_spoj") or c.get("line", "")
    if not _is_tracked_line(final_linka):
        return
    if not c.get("actual_start_time") and not c.get("actual_end_time"):
        return
    TRACKED_SPZS.add(spz)

    # Číslo spoje (pokud je dostupné z real_linka_spoj nebo spoj_num)
    spoj_num = c.get("spoj_num")
    if not spoj_num and "/" in str(final_linka):
        try:
            spoj_num = str(final_linka).split("/")[1].strip()
        except Exception:
            pass

    jr_l = f"https://pvvd.idpk.cz/Ajax/GetTimetable?vehicleNumber={c.get('inflow_id') or c.get('bus_id') or 0}&currentStopId=0"
    status_to_save = c.get("status") or ""
    if c.get("actual_end_time"):
        if c.get("arrival_delay") is not None and c.get("locked_arrival_delay"):
            try:
                arr_i = int(c["arrival_delay"])
                if -20 <= arr_i <= 45:
                    if arr_i == 0: arr_txt = "Příjezd: Načas"
                    elif arr_i > 0: arr_txt = f"Příjezd: +{arr_i} min"
                    else: arr_txt = f"Příjezd: Náskok {abs(arr_i)} min"
                else:
                    arr_txt = "Příjezd: Nezjištěno"
                if arr_txt not in status_to_save and "Příjezd:" not in status_to_save:
                    status_to_save = f"{status_to_save} ({arr_txt})"
            except Exception:
                pass

    # Debounce: zapisovat do lokální DB při startu, při změně zastávky/statusu, nebo max jednou za 20 sekund
    now_ts = time.time()
    last_up = c.get("_last_history_upsert_ts", 0)
    is_start = not c.get("_history_written")
    curr_stop = c.get("nearest_stop") or c.get("real_zastavka") or c.get("destination") or ""
    stop_changed = (curr_stop != c.get("_last_logged_stop", ""))
    status_changed = (status_to_save != c.get("_last_logged_status", ""))

    if not is_start and not stop_changed and not status_changed and (now_ts - last_up < 20):
        return

    c["_last_history_upsert_ts"] = now_ts
    c["_last_logged_stop"] = curr_stop
    c["_last_logged_status"] = status_to_save

    # Unikátní trip_id: Každá jízda má své vlastní jednoznačné trip_id
    curr_trip_id = c.get("trip_id")
    if not curr_trip_id or not str(curr_trip_id).startswith(f"TRIP-{spz}"):
        clean_l = normalize_line(final_linka) or final_linka
        clean_num = re.sub(r'\D', '', str(clean_l).split('/')[0]) or "L"
        curr_trip_id = f"TRIP-{spz}-{clean_num}-{spoj_num or '1'}-{int(time.time())}"
        c["trip_id"] = curr_trip_id

    now_prague = get_prague_time()
    payload_full = {
        "trip_id": curr_trip_id,
        "spz": spz,
        "spz_verified": c.get("spz_verified", False),
        "spz_3factor": c.get("spz_3factor", False),
        "spz_conflict_warn": c.get("spz_conflict_warn", False),
        "linka": final_linka,
        "jr_link": jr_l,
        "start_scheduled": c.get("first_dep_time"),
        "start_actual": c.get("actual_start_time"),
        "end_actual": c.get("actual_end_time"),
        "last_lat": c.get("lat"),
        "last_lng": c.get("lng"),
        "status": status_to_save,
        "created_at": c.get("created_at", now_prague).isoformat() if hasattr(c.get("created_at"), 'isoformat') else str(c.get("created_at") or now_prague.isoformat()),
        "updated_at": now_prague.isoformat(),
    }

    # 1. Okamžitý lokální zápis do SQLite (bez ztráty dat)
    try:
        from local_db import local_bus_history_upsert
        local_payload = dict(payload_full)
        local_payload["bus_id"] = str(c.get("inflow_id") or c.get("bus_id") or "")
        local_payload["spoj_num"] = str(spoj_num or "")
        local_payload["origin"] = c.get("first_stop_name") or ""
        local_payload["destination"] = c.get("destination") or ""
        local_payload["end_stop"] = c.get("nearest_stop") or c.get("real_zastavka") or c.get("destination") or ""
        local_bus_history_upsert(local_payload)
        c["_history_written"] = True
    except Exception as e_loc:
        print(f"[HISTORY-LOCAL-UPSERT] Chyba: {e_loc}", flush=True)

    # Živý stav jízdy je bezpečně zaznamenán v lokální SQLite.
    # Do cloudové D1 se kompletní jízda zapíše až po jejím dokončení v close_active_trip (šetří 99 % kvóty).
    c["_history_written"] = True
    c["_trip_closed"] = False


_bg_flush_in_progress = False
_notif_check_in_progress = False
_arriva_worker_started = False

def start_arriva_bg_worker():
    global _arriva_worker_started
    if _arriva_worker_started:
        return
    _arriva_worker_started = True

    def _arriva_fetch_loop():
        global LATEST_ARRIVA_DATA, LATEST_ARRIVA_FOREIGN
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        url_arriva = "https://www.arriva.cz/api/graphql"
        ap = {
            "operationName": "busesCurrentLocation", "variables": {},
            "query": "query busesCurrentLocation {\n  busesCurrentLocations {\n    angle delay destinationName lastStopName\n    latitude longitude linkNumber state type\n    mainType spz updated linkNumberAlias __typename\n  }\n}"
        }
        while True:
            try:
                req2 = urllib.request.Request(
                    url_arriva, data=json.dumps(ap).encode('utf-8'),
                    headers={'User-Agent': 'Mozilla/5.0', 'Content-Type': 'application/json',
                             'Origin': 'https://www.arriva.cz', 'Referer': 'https://www.arriva.cz/'},
                    method='POST')
                with urllib.request.urlopen(req2, context=ssl_ctx, timeout=4) as r2:
                    resp2 = json.loads(r2.read().decode('utf-8'))
                arr = []
                if isinstance(resp2, list) and resp2:
                    arr = resp2[0].get("data", {}).get("busesCurrentLocations", [])
                elif isinstance(resp2, dict):
                    arr = resp2.get("data", {}).get("busesCurrentLocations", [])
                if arr:
                    arr_buses = [
                        b for b in arr
                        if str(b.get("mainType", "")).upper() != "TRAIN"
                        and str(b.get("type", "")).strip().lower() in ("plzeňsko", "plzensko")
                    ]
                    LATEST_ARRIVA_DATA = list(arr_buses)
                    LATEST_ARRIVA_FOREIGN = [
                        b for b in arr
                        if str(b.get("mainType", "")).upper() != "TRAIN"
                        and str(b.get("type", "")).strip().lower() not in ("plzeňsko", "plzensko")
                    ]
                    _arriva_fetch_stats["ok"] += 1
                    _arriva_fetch_stats["last_ok_cnt"] = len(arr_buses)
                    _arriva_fetch_stats["last_ok_time"] = get_prague_time().strftime('%H:%M:%S')
                    _arriva_fetch_stats["consecutive_fails"] = 0
            except Exception as e_arr:
                _arriva_fetch_stats["fail"] += 1
                _arriva_fetch_stats["consecutive_fails"] += 1
                _arriva_fetch_stats["last_fail_reason"] = str(e_arr)
            time.sleep(2.5)

    threading.Thread(target=_arriva_fetch_loop, daemon=True).start()


def background_map_worker():
    global TRACKED_SPZS, WORKER_START_TIME, LATEST_ARRIVA_DATA, LIVE_BUSES_DATA, _bg_flush_in_progress, _notif_check_in_progress
    print("[MAPA] Worker startuje...", flush=True)
    WORKER_START_TIME = get_prague_time()

    # Nacti GTFS zastavky do pameti (soubor je soucasti repa, neni potreba stahovat)
    _load_gtfs()

    db_client = get_db_client()
    if db_client:
        try:
            res = db_client.table("bus_history").select("spz").execute()
            for r in res.data:
                if r.get("spz") and r["spz"] != "Nezn\u00e1m\u00e1":
                    TRACKED_SPZS.add(r["spz"])
            print(f"[MAPA] Na\u010dteno {len(TRACKED_SPZS)} sledovan\u00fdch SPZ.")
        except Exception:
            pass
        _load_stop_overrides(db_client)
        _load_route_stop_overrides(db_client)
        _load_custom_routes(db_client)
        _load_depot_zones(db_client)
        _load_depot_active_sessions(db_client)
        _load_spz_settings(db_client)
        try:
            from cloudflare_d1 import get_d1_client as get_d1
            for r in get_d1().execute("SELECT setting_key, setting_value FROM settings WHERE setting_key LIKE 'manual_type_%'") or []:
                MANUAL_VEHICLE_TYPES[str(r["setting_key"])[len("manual_type_"):]] = r["setting_value"]
        except Exception as e_mt:
            print(f"[MAPA] Ruční typy vozidel se nepodařilo načíst: {e_mt}", flush=True)

        # === SPZ CACHE RESTORE: Obnov SPZ z predchoziho behu (zachrani data po restartu/deployi) ===
        try:
            _now_restore = get_prague_time()
            rows_to_restore = []

            # 1. Priorita: Lokální SQLite (datacore_local.db - spz_cache_local)
            try:
                from local_db import local_spz_get_all
                loc_data = local_spz_get_all()
                if loc_data:
                    rows_to_restore = loc_data
                    print(f"[SPZ RESTORE] Obnoveno {len(rows_to_restore)} SPZ z lokální SQLite databáze (datacore_local.db)!", flush=True)
            except Exception as e_loc:
                print(f"[SPZ RESTORE] Lokální SQLite čtení: {e_loc}", flush=True)

            # 2. Lokální JSON záloha (spz_cache_backup.json), pokud SQLite byla prázdná
            if not rows_to_restore:
                _spz_backup_file = os.path.join(os.path.dirname(__file__), "spz_cache_backup.json")
                if os.path.exists(_spz_backup_file):
                    try:
                        with open(_spz_backup_file, "r", encoding="utf-8") as f:
                            rows_to_restore = json.load(f)
                            print(f"[SPZ RESTORE] Obnoveno {len(rows_to_restore)} SPZ z lokálního JSON souboru!", flush=True)
                    except Exception as e_jf:
                        print(f"[SPZ RESTORE] JSON záloha čtení: {e_jf}", flush=True)

            # 3. Supabase fallback (pokud lokálně nic nebylo)
            if not rows_to_restore and db_client:
                try:
                    cache_res = db_client.table("spz_cache").select("*").execute()
                    rows_to_restore = cache_res.data or []
                    print(f"[SPZ RESTORE] Obnoveno {len(rows_to_restore)} SPZ ze Supabase!", flush=True)
                except Exception as e_sb:
                    print(f"[SPZ RESTORE] Supabase RESTORE selhalo: {e_sb}", flush=True)

            restored = 0
            for row in rows_to_restore:
                bid = row.get("bus_id")
                spz = row.get("spz")
                
                if str(bid or "").startswith("-"):
                    continue  # dočasné ID cizího spoje, po restartu patří jinému vozu

                # Uloz admin verified do pameti natrvalo (POUZE platné SPZ!)
                if row.get("admin_verified") and bid and spz:
                    spz_str = str(spz).strip()
                    if spz_str.upper() not in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI") and not is_train_vehicle(bid, row.get("linka") or ""):
                        meta_restore = get_spz_metadata(spz_str)
                        ADMIN_SPZ_LOCKS[bid] = {
                            "spz": spz_str,
                            "admin_note": meta_restore.get("note", "") if meta_restore else "",
                            "admin_driver": meta_restore.get("driver", "") if meta_restore else "",
                        }
                    
                if not bid or not spz or spz in ("Nezn\u00e1m\u00e1", "Neznama", "Aktivní hledání"):
                    continue
                # NIKDY neobnovuj vlaky jako busy!
                if is_train_vehicle(bid, row.get("linka") or ""):
                    if db_client:
                        try:
                            db_client.table("spz_cache").delete().eq("bus_id", bid).execute()
                        except Exception:
                            pass
                    continue
                if bid in GLOBAL_BUS_CACHE:
                    continue  # bus uz je zivý, cache ho neprepis
                # Vytvor ghost zaznam s SPZ z predchoziho behu
                ghost_entry = new_cache_entry(
                    bid, row.get("trip_id") or f"RESTORED-{bid}",
                    row.get("lat") or 0, row.get("lng") or 0,
                    row.get("linka") or "", "", False, 0, _now_restore,
                    ghost_spz=spz, ghost_verified=row.get("spz_verified", False),
                    admin_verified=row.get("admin_verified", False)
                )
                ghost_entry["is_offline"] = True
                ghost_entry["color_class"] = row.get("color_class") or "bg-lastpos"
                ghost_entry["status"] = row.get("status_text") or "Poslední známá poloha"
                if ghost_entry["color_class"] == "bg-bug":
                    ghost_entry["bug_locked"] = True
                    ghost_entry["bug_lat"] = ghost_entry.get("lat")
                    ghost_entry["bug_lng"] = ghost_entry.get("lng")
                meta_ghost = get_spz_metadata(spz)
                ghost_entry["admin_note"] = meta_ghost.get("note", "") if meta_ghost else ""
                ghost_entry["admin_driver"] = meta_ghost.get("driver", "") if meta_ghost else ""
                ghost_entry["admin_flag"] = row.get("admin_flag", False)
                if row.get("manual_spz"):
                    ghost_entry["manual_spz"] = True
                ghost_entry["spz_frozen"] = True  # zamkni - je z cache, nechceme okamzite prepsat
                ghost_entry["_is_restored"] = True
                ghost_entry["spz_locked"] = True
                if row.get("vehicle_type"):
                    ghost_entry["vehicle_type"] = sanitize_vehicle_type(row.get("vehicle_type"))
                if row.get("offline_since_time"):
                    ghost_entry["offline_since_time"] = row.get("offline_since_time")
                if row.get("parked_since"):
                    ghost_entry["parked_since"] = row.get("parked_since")
                if row.get("real_linka_spoj"):
                    ghost_entry["real_linka_spoj"] = row.get("real_linka_spoj")
                if row.get("spoj_num"):
                    ghost_entry["spoj_num"] = row.get("spoj_num")
                if ghost_entry["admin_spz_verified"]:
                    ghost_entry["manual_spz"] = True
                bind_bus_to_spz_metadata(ghost_entry, spz)
                GLOBAL_BUS_CACHE[bid] = ghost_entry
                SPZ_MEMORY[spz] = {
                    "last_arriva_lat": row.get("lat") or 0,
                    "last_arriva_lng": row.get("lng") or 0,
                    "last_arriva_time": _now_restore,
                    "line": row.get("linka") or "",
                    "destination": "",
                    "verified": row.get("spz_verified", False),
                    "vehicle_type": sanitize_vehicle_type(row.get("vehicle_type")) or None,
                    "real_linka_spoj": row.get("real_linka_spoj") or None,
                    "spoj_num": row.get("spoj_num") or None,
                }
                restored += 1
            print(f"[SPZ CACHE] Obnoveno {restored} zaznamu z predchoziho behu.", flush=True)
            _purge_trains_everywhere(db_client)
            try:
                FUSION_ENGINE.load_state(db_client=db_client)
                restored_parked = 0
                for p_id, rec in list(FUSION_ENGINE.parked_by_pvvd.items()):
                    p_id_str = str(p_id)
                    if p_id_str in GLOBAL_BUS_CACHE:
                        ex = GLOBAL_BUS_CACHE[p_id_str]
                        if not ex.get("vehicle_type") and rec.get("vehicle_type"):
                            ex["vehicle_type"] = sanitize_vehicle_type(rec.get("vehicle_type"))
                        if not ex.get("offline_since_time") and rec.get("offline_since_time"):
                            ex["offline_since_time"] = rec.get("offline_since_time")
                        if not ex.get("parked_since") and rec.get("parked_since"):
                            ex["parked_since"] = rec.get("parked_since")
                        continue
                    lat_p = float(rec.get("lat") or 0)
                    lng_p = float(rec.get("lng") or 0)
                    if not (lat_p and lng_p):
                        continue
                    spz_p = rec.get("spz") or "Aktivní hledání"
                    line_p = rec.get("last_valid_line") or rec.get("line") or rec.get("current_line") or ""
                    v_type_p = sanitize_vehicle_type(rec.get("vehicle_type"))
                    dest_p = rec.get("destination") or rec.get("final_stop") or ""
                    p_since_p = rec.get("parked_since") or rec.get("last_seen_epoch") or rec.get("last_seen") or int(time.time())
                    if isinstance(p_since_p, str):
                        try:
                            p_since_p = int(datetime.strptime(p_since_p, "%d.%m.%Y %H:%M:%S").timestamp())
                        except Exception:
                            p_since_p = int(time.time())

                    off_time_p = rec.get("offline_since_time")
                    if not off_time_p and p_since_p:
                        try:
                            off_time_p = datetime.fromtimestamp(p_since_p).strftime('%H:%M:%S')
                        except Exception:
                            off_time_p = _now_restore.strftime('%H:%M:%S')

                    off_dt_p = rec.get("offline_since_datetime")
                    if not off_dt_p and p_since_p:
                        try:
                            off_dt_p = datetime.fromtimestamp(p_since_p).strftime('%d.%m.%Y %H:%M:%S')
                        except Exception:
                            off_dt_p = _now_restore.strftime('%d.%m.%Y %H:%M:%S')

                    ghost_p = new_cache_entry(
                        p_id_str, f"PARKED-{p_id_str}", lat_p, lng_p, line_p, dest_p, False, 0, _now_restore,
                        ghost_spz=spz_p, ghost_verified=bool(rec.get("spz_verified")),
                        admin_verified=bool(rec.get("admin_spz_verified")),
                        ghost_vehicle_type=v_type_p
                    )
                    ghost_p["line"] = line_p
                    ghost_p["last_valid_line"] = line_p
                    ghost_p["destination"] = dest_p
                    ghost_p["is_offline"] = True
                    ghost_p["is_withdrawn"] = True
                    ghost_p["parked_since"] = p_since_p
                    ghost_p["last_seen_epoch"] = p_since_p
                    ghost_p["last_moved_epoch"] = p_since_p
                    ghost_p["last_updated"] = off_time_p
                    ghost_p["last_seen"] = off_time_p
                    ghost_p["last_moved"] = off_time_p
                    ghost_p["offline_since_time"] = off_time_p
                    ghost_p["offline_since_datetime"] = off_dt_p
                    ghost_p["vehicle_type"] = v_type_p

                    elapsed_min = max(0.0, (_now_restore.timestamp() - p_since_p) / 60.0)
                    ghost_p["inactive_minutes"] = round(elapsed_min, 1)
                    d_name, d_col = _check_depot_zones(lat_p, lng_p)
                    if d_name:
                        ghost_p["_in_depot"] = True
                        ghost_p["_depot_name"] = d_name
                        ghost_p["_depot_color"] = d_col or "#facc15"
                        ghost_p["in_depot"] = True
                        ghost_p["depot_name"] = d_name
                        ghost_p["color_class"] = "bg-yellow"
                        ghost_p["status"] = f"Vozovna: {d_name}"
                        ghost_p["is_withdrawn"] = False
                        try:
                            _process_depot_tracking(p_id_str, ghost_p, _now_restore)
                        except Exception:
                            pass
                    elif elapsed_min >= 10.0 and rec.get("status_text") != "Zmizel z mapy PVVD":
                        ghost_p["color_class"] = "bg-gray"
                        ghost_p["status"] = f"Odstaveno ({int(elapsed_min)} min)"
                    else:
                        ghost_p["color_class"] = rec.get("color_class") or "bg-lastpos"
                        ghost_p["status"] = rec.get("status_text") or "Zmizel z mapy PVVD"

                    ghost_p["admin_note"] = rec.get("admin_note", "")
                    ghost_p["admin_driver"] = rec.get("admin_driver", "")
                    ghost_p["admin_spz_verified"] = bool(rec.get("admin_spz_verified"))
                    ghost_p["is_locked_by_admin"] = bool(rec.get("is_locked_by_admin"))
                    bind_bus_to_spz_metadata(ghost_p, spz_p)
                    GLOBAL_BUS_CACHE[p_id_str] = ghost_p
                    restored_parked += 1

                if restored_parked:
                    print(f"[PARKED RESTORE] Obnoveno {restored_parked} zaparkovaných vozů s typem a časem odstavení.", flush=True)
            except Exception as e_fe:
                print(f"[FUSION] Chyba obnovy: {e_fe}", flush=True)
        except Exception as e_cache:
            print(f"[SPZ CACHE] Chyba pri obnove: {e_cache}", flush=True)

    url_inflow_base = "https://pvvd.idpk.cz/Ajax/GetPoints"
    url_arriva = "https://www.arriva.cz/api/graphql"
    inflow_headers = {
        'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json, text/javascript, */*; q=0.01',
        'X-Requested-With': 'XMLHttpRequest', 'Referer': 'https://pvvd.idpk.cz/',
        'Cache-Control': 'no-cache', 'Pragma': 'no-cache',
    }
    try:
        opener.open(urllib.request.Request("https://pvvd.idpk.cz/", headers={'User-Agent': 'Mozilla/5.0'}))
    except Exception:
        pass

    last_db_cleanup = get_prague_time()
    last_spz_memory_cleanup = get_prague_time()
    last_spz_cache_flush = get_prague_time()
    last_overrides_poll = get_prague_time()
    last_zones_try = time.time()
    last_gc_run = get_prague_time()
    last_arriva_fetch_ts = 0.0
    TRIP_COUNTER = int(time.time())
    last_successful_pvvd = []
    last_successful_pvvd_ts = 0.0
    _bg_flush_in_progress = False
    _notif_check_in_progress = False

    while True:
        try:
            now = get_prague_time()
            if (now - last_gc_run).total_seconds() >= 60.0 or (now - last_gc_run).total_seconds() < 0:
                last_gc_run = now
                try:
                    import gc
                    gc.collect()
                except Exception:
                    pass

            if db_client and ((now - last_db_cleanup).total_seconds() > 86400 or (now - last_db_cleanup).total_seconds() < 0):
                last_db_cleanup = now

            if not DEPOT_ZONES_FROM_DB and time.time() - last_zones_try > 60:
                last_zones_try = time.time()
                _load_depot_zones(db_client)

            if db_client and ((now - last_overrides_poll).total_seconds() > 300 or (now - last_overrides_poll).total_seconds() < 0):
                last_overrides_poll = now
                def _async_load_overrides():
                    try:
                        dbc = get_db_client()
                        if dbc:
                            _load_stop_overrides(dbc)
                            _load_route_stop_overrides(dbc)
                            _load_custom_routes(dbc)
                    except Exception:
                        pass
                threading.Thread(target=_async_load_overrides, daemon=True).start()

            # === SPZ MEMORY CLEANUP: smaz stare zaznamy (max 24h, imunní vůči posunu času) ===
            if (now - last_spz_memory_cleanup).total_seconds() > 3600 or (now - last_spz_memory_cleanup).total_seconds() < 0:
                last_spz_memory_cleanup = now
                max_age = SPZ_MEMORY_MAX_AGE_HOURS * 3600
                to_delete = []
                for spz, mem in SPZ_MEMORY.items():
                    last_time = mem.get("last_arriva_time") or mem.get("last_pvvd_time") or now
                    diff_sec = (now - last_time).total_seconds()
                    if diff_sec < 0:
                        mem["last_arriva_time"] = now
                    elif diff_sec > max_age:
                        to_delete.append(spz)
                for spz in to_delete:
                    del SPZ_MEMORY[spz]
                if to_delete:
                    print(f"[SPZ MEMORY] Vymazano {len(to_delete)} starych zaznamu", flush=True)

            # === 1. ZDROJE DAT (MASTER-SLAVE) & RATE LIMIT OCHRANA ===
            data_inflow, data_arriva = [], []
            url_inflow = f"{url_inflow_base}?_={int(time.time() * 1000)}"
            ssl_ctx = ssl.create_default_context()
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE

            # PVVD: Master primární zdroj pravdy (timeout 8s + session opener cookies)
            pvvd_err = None
            pvvd_feed_degraded = False
            pvvd_outage = False
            try:
                req_inflow = urllib.request.Request(url_inflow, headers=inflow_headers)
                with opener.open(req_inflow, timeout=8) as r:
                    data_inflow = json.loads(r.read().decode('utf-8'))
            except Exception as e_pvvd1:
                pvvd_err = e_pvvd1
                try:
                    req1p = urllib.request.Request(url_inflow, data=b"{}", headers=inflow_headers, method='POST')
                    with opener.open(req1p, timeout=8) as r:
                        data_inflow = json.loads(r.read().decode('utf-8'))
                    pvvd_err = None
                except Exception as e_pvvd2:
                    pvvd_err = e_pvvd2
                    print(f"[PVVD-ERR] Chyba při stahování dat z PVVD: {e_pvvd2}", flush=True)

            is_glitch_drop = bool(
                isinstance(data_inflow, list)
                and len(last_successful_pvvd) >= 50
                and len(data_inflow) < 10
            )
            if data_inflow and isinstance(data_inflow, list) and not is_glitch_drop:
                last_successful_pvvd = list(data_inflow)
                last_successful_pvvd_ts = time.time()
                _pvvd_fetch_stats["ok"] += 1
                _pvvd_fetch_stats["last_ok_cnt"] = len(data_inflow)
                _pvvd_fetch_stats["last_ok_time"] = now.strftime('%H:%M:%S')
                _pvvd_fetch_stats["consecutive_fails"] = 0
                _pvvd_fetch_stats["history"].append(True)
                if len(_pvvd_fetch_stats["history"]) > 30:
                    _pvvd_fetch_stats["history"].pop(0)
            else:
                _pvvd_fetch_stats["fail"] += 1
                _pvvd_fetch_stats["consecutive_fails"] += 1
                if pvvd_err:
                    _pvvd_fetch_stats["last_fail_reason"] = str(pvvd_err)
                elif is_glitch_drop:
                    _pvvd_fetch_stats["last_fail_reason"] = f"Glitch drop ({len(data_inflow)} vs {len(last_successful_pvvd)})"
                _pvvd_fetch_stats["history"].append(False)
                if len(_pvvd_fetch_stats["history"]) > 30:
                    _pvvd_fetch_stats["history"].pop(0)
                if _pvvd_fetch_stats["consecutive_fails"] % 3 == 0:
                    try:
                        opener.open(urllib.request.Request("https://pvvd.idpk.cz/", headers={'User-Agent': 'Mozilla/5.0'}), timeout=6)
                    except Exception:
                        pass
                age_prev_pvvd = (time.time() - last_successful_pvvd_ts) if last_successful_pvvd_ts else 9999.0
                if last_successful_pvvd and age_prev_pvvd <= 45.0:
                    pvvd_feed_degraded = True
                    print(f"[PVVD-WARN] Data PVVD dočasně nedostupná ({int(age_prev_pvvd)}s), krátce držím poslední tik", flush=True)
                    data_inflow = list(last_successful_pvvd)
                else:
                    pvvd_outage = True
                    data_inflow = []
                    if _pvvd_fetch_stats["consecutive_fails"] in (1, 5) or _pvvd_fetch_stats["consecutive_fails"] % 20 == 0:
                        print("[PVVD-OUTAGE] PVVD feed nedostupný >45s, aktivuji ochranu před falešným zmizením + záložní Arriva polohy", flush=True)

            # Arriva: Načteno asynchronně v daemon vlákně - NIKDY neblokuje PVVD GPS smyčku
            start_arriva_bg_worker()
            data_arriva = list(LATEST_ARRIVA_DATA) if LATEST_ARRIVA_DATA else []

            # Rychlý lookup Arriva vozů pro záchrannou kontrolu v GLOBAL_BUS_CACHE
            arriva_by_spz = {}
            for b_a in data_arriva:
                b_spz_raw = (b_a.get("spz") or "").strip()
                b_k = normalize_spz_key(b_spz_raw)
                if b_k:
                    try:
                        arriva_by_spz[b_k] = {
                            "spz": b_spz_raw,
                            "lat": float(b_a.get("latitude") or b_a.get("lat") or 0),
                            "lng": float(b_a.get("longitude") or b_a.get("lng") or 0),
                            "bearing": b_a.get("angle"),
                            "line": str(b_a.get("linkNumber") or b_a.get("linkNumberAlias") or "").strip(),
                            "finalStopName": str(b_a.get("destinationName") or "").strip(),
                            "delay": int(b_a.get("delay") or 0)
                        }
                    except Exception:
                        pass

            # Aktualizace SPZ_MEMORY pro obohacení metadat
            for b_a in data_arriva:
                b_spz = (b_a.get("spz") or "").strip()
                if not b_spz or b_spz in ("Neznámá", "Neznama"):
                    continue
                _old_mem = SPZ_MEMORY.get(b_spz) or {}
                SPZ_MEMORY[b_spz] = {
                    "last_arriva_lat": b_a.get("latitude") or 0,
                    "last_arriva_lng": b_a.get("longitude") or 0,
                    "last_arriva_time": now,
                    "line": str(b_a.get("linkNumber") or b_a.get("linkNumberAlias") or "").strip(),
                    "destination": str(b_a.get("destinationName") or "").strip(),
                    "last_stop_name": str(b_a.get("lastStopName") or "").strip(),
                    "verified": _old_mem.get("verified", False),
                    "vehicle_type": sanitize_vehicle_type(_old_mem.get("vehicle_type")),
                    "real_linka_spoj": _old_mem.get("real_linka_spoj"),
                    "spoj_num": _old_mem.get("spoj_num"),
                    "last_pvvd_bus_id": _old_mem.get("last_pvvd_bus_id"),
                    "last_pvvd_time": _old_mem.get("last_pvvd_time"),
                    "trip_id": _old_mem.get("trip_id"),
                }

            # === 2. PÁROVÁNÍ SPZ A ŽIVOTNÍ CYKLUS (BusFusionEngine) ===
            merged_vehicles = FUSION_ENGINE.merge_sources(
                data_inflow if isinstance(data_inflow, list) else [],
                data_arriva + list(LATEST_ARRIVA_FOREIGN),
                admin_locks=ADMIN_SPZ_LOCKS,
                source_mode=POSITION_SOURCE_MODE
            )

            # Oddělené záznamy pro vlaky z PVVD (vlaky se zobrazují živě bez SPZ, neukládají se jako busy)
            train_inflow = []
            current_inflow_ids = set()
            if isinstance(data_inflow, list):
                for p in data_inflow:
                    if isinstance(p, dict) and "id" in p:
                        current_inflow_ids.add(str(p["id"]))
                    p_id = str(p.get("id", "0"))
                    p_line = str(p.get("text") or p.get("line") or "").strip()
                    p_trac = str(p.get("traction") or "BUS").upper()
                    if is_train_vehicle(p_id, line=p_line, traction=p_trac):
                        train_inflow.append(p)

            # === 3. SESTAVENÍ AKTIVNÍCH A ZAPARKOVANÝCH VOZŮ PRO MAPU ===
            new_live_data = []

            for v in merged_vehicles:
                bid = str(v["pvvd_id"])
                status = v["status"]  # ACTIVE_LINE, MANIPULATION, PARKED
                spz = v.get("spz")
                lat = float(v.get("lat") or 0)
                lng = float(v.get("lng") or 0)
                raw_line = str(v.get("current_line") or "").strip()
                last_valid_line = str(v.get("last_valid_line") or "Neznámá").strip()
                dest = str(v.get("final_stop") or "Neznámý").strip()
                raw_delay = v.get("delay")
                try:
                    d_int = int(raw_delay or 0)
                    delay = 0 if (abs(d_int) >= 10000 or d_int <= -100000) else d_int
                except Exception:
                    delay = 0
                bearing = v.get("bearing")
                vehicle_type = v.get("vehicle_type")
                spz_verified = bool(v.get("spz_verified"))
                spz_inherited = bool(v.get("spz_inherited"))

                if bid in ADMIN_DELETED_BUSES:
                    if not is_same_line(raw_line or last_valid_line, ADMIN_DELETED_BUSES[bid]):
                        del ADMIN_DELETED_BUSES[bid]
                    else:
                        continue

                # Získej nebo vytvoř záznam v GLOBAL_BUS_CACHE
                if bid not in GLOBAL_BUS_CACHE:
                    TRIP_COUNTER += 1
                    nti = f"TRIP-{TRIP_COUNTER}"
                    c = new_cache_entry(
                        bid, nti, lat, lng, raw_line or last_valid_line, dest, False, delay, now,
                        ghost_spz=spz, ghost_verified=spz_verified,
                        ghost_vehicle_type=vehicle_type
                    )
                    GLOBAL_BUS_CACHE[bid] = c
                else:
                    c = GLOBAL_BUS_CACHE[bid]

                # Potvrzený živý signál z telemetrie pro tento vůz
                if status != "PARKED":
                    c["last_seen"] = now
                    c["last_seen_epoch"] = now.timestamp()
                    c["last_inflow_seen"] = now

                # Telemetrie pohybu a azimutu
                if "last_moved_lat" not in c or "last_moved_lng" not in c or "last_moved_epoch" not in c:
                    c["last_moved_lat"] = lat
                    c["last_moved_lng"] = lng
                    c["last_moved"] = now
                    c["last_moved_epoch"] = now.timestamp()

                last_lat = c["last_moved_lat"]
                last_lng = c["last_moved_lng"]
                dm = haversine_m(lat, lng, last_lat, last_lng)
                if dm >= 15.0:
                    c["last_moved"] = now
                    c["last_moved_epoch"] = now.timestamp()
                    c["last_moved_lat"] = lat
                    c["last_moved_lng"] = lng
                    if bearing is not None:
                        c["bearing"] = int(bearing)
                    else:
                        l1r, l2r = math.radians(last_lat), math.radians(lat)
                        ld = math.radians(lng - last_lng)
                        y = math.sin(ld) * math.cos(l2r)
                        x = math.cos(l1r) * math.sin(l2r) - math.sin(l1r) * math.cos(l2r) * math.cos(ld)
                        c["bearing"] = int((math.degrees(math.atan2(y, x)) + 360) % 360)
                elif bearing is not None:
                    c["bearing"] = int(bearing)

                inact = safe_diff_seconds(now, c.get("last_moved", now)) / 60.0
                is_moving = inact < 2.0 or dm >= 15.0

                # Detekce zón vozoven
                depot_zone_name, depot_color = _check_depot_zones(lat, lng)
                in_depot_zone = bool(depot_zone_name)
                c["_in_depot"] = in_depot_zone
                c["_depot_name"] = depot_zone_name if in_depot_zone else ""
                c["_depot_color"] = depot_color or "#facc15"
                c["in_depot"] = in_depot_zone
                c["depot_name"] = depot_zone_name if in_depot_zone else ""

                c["lat"] = lat
                c["lng"] = lng
                c["raw_delay"] = delay
                c["final_delay_display"] = delay
                if bid in MANUAL_VEHICLE_TYPES:
                    c["vehicle_type"] = f"{MANUAL_VEHICLE_TYPES[bid]} *"
                elif not c.get("vehicle_type") and is_valid_vehicle_type(vehicle_type):
                    c["vehicle_type"] = vehicle_type

                # ── DETEKCE ZMĚNY LINKY, DESTINACE A SPOJE ──
                curr_norm_line = normalize_line(raw_line) if raw_line else ""
                prev_line = str(c.get("line") or "")
                prev_norm_line = normalize_line(prev_line) if prev_line else ""

                # A) Změna linky (např. vůz přejel z 521 na 523)
                line_switched = bool(curr_norm_line and prev_norm_line and curr_norm_line != prev_norm_line)

                # B) Nesoulad s linkou ve starém linkospoji (v c zůstal spoj z předchozí linky)
                if c.get("real_linka_spoj"):
                    rls_part = str(c["real_linka_spoj"]).split('/')[0].strip()
                    rls_norm = normalize_line(rls_part)
                    if curr_norm_line and rls_norm and curr_norm_line != rls_norm:
                        line_switched = True

                # C) Změna cílové stanice (nový spoj v opačném směru)
                dest_switched = False
                prev_feed_dest = c.get("feed_destination")
                if dest and dest not in ("Neznámý", "Neznama", "-1", "", "None"):
                    if prev_feed_dest and prev_feed_dest not in ("Neznámý", "Neznama", "-1", "", "None"):
                        norm_d1 = re.sub(r'[\s,.-]+', '', dest.lower())
                        norm_d2 = re.sub(r'[\s,.-]+', '', prev_feed_dest.lower())
                        if norm_d1 != norm_d2 and not (norm_d1 in norm_d2 or norm_d2 in norm_d1):
                            dest_switched = True
                    c["feed_destination"] = dest

                # D) Odjezd ze stavu konečné po ukončení spoje
                now_epoch = time.time()
                terminal_departed = bool(c.get("_terminal_reached") and (now_epoch - c.get("_terminal_reached_epoch", 0) >= 60) and dm >= 200.0)

                # Anti-churn: jízda musí trvat alespoň 90s před změnou destinace na stejné lince
                last_trip_started = c.get("_trip_started_epoch", 0)
                if dest_switched and not line_switched:
                    if (now_epoch - last_trip_started) < 90:
                        dest_switched = False

                # Pokud nastala jakákoliv změna trasy/spoje, nejprve bezpečně uzavři a ulož předchozí jízdu do historie:
                if (line_switched or dest_switched or terminal_departed) and c.get("actual_start_time") and not c.get("_trip_closed"):
                    try:
                        close_active_trip(
                            c,
                            end_lat=lat,
                            end_lng=lng,
                            end_stop=c.get("nearest_stop") or c.get("real_zastavka") or c.get("destination"),
                            reason=f"Přejezd na nový spoj / linku (posl. zast.: {c.get('nearest_stop') or c.get('destination') or '?'})"
                        )
                    except Exception as e_cl:
                        print(f"[HISTORY] Chyba uzavření při přepnutí: {e_cl}", flush=True)

                # Pokud nastala jakákoliv změna trasy/spoje, vymaž staré neplatné spojové údaje a připrav nový trip:
                if line_switched or dest_switched or terminal_departed:
                    clean_l = normalize_line(curr_norm_line or raw_line) or raw_line or ""
                    clean_n = re.sub(r'\D', '', str(clean_l).split('/')[0]) or "L"
                    c["trip_id"] = f"TRIP-{spz or bid}-{clean_n}-1-{int(time.time())}"
                    c["_trip_started_epoch"] = now_epoch
                    c["real_linka_spoj"] = None
                    c["spoj_num"] = None
                    c["last_known_spoj"] = None
                    c["timetable"] = None
                    c["all_stops"] = None
                    c["first_dep_time"] = None
                    c["first_stop_name"] = None
                    c["last_dep_time"] = None
                    c["actual_start_time"] = None
                    c["actual_end_time"] = None
                    c["_terminal_reached"] = False
                    c["_terminal_reached_epoch"] = None
                    c["_trip_closed"] = False
                    c["_history_written"] = False
                    c["locked_arrival_delay"] = False
                    c["arrival_delay"] = None
                    c["tt_is_fetching"] = False
                    c["tt_last_fetch"] = None  # Okamžitě vynutí nové stažení JŘ pro aktuální spoj!

                c["destination"] = dest

                # Admin zámky a metadata
                if bid in ADMIN_SPZ_LOCKS or str(bid) in ADMIN_SPZ_LOCKS:
                    lock = ADMIN_SPZ_LOCKS.get(bid) or ADMIN_SPZ_LOCKS.get(str(bid))
                    spz = lock.get("spz") or spz
                    c["spz"] = spz
                    c["admin_spz_verified"] = True
                    c["admin_flag"] = True
                    c["spz_verified"] = True
                    c["manual_spz"] = True
                    c["spz_locked"] = True
                    c["spz_frozen"] = True
                    if "admin_note" in lock:
                        c["admin_note"] = lock["admin_note"]
                    if "admin_driver" in lock:
                        c["admin_driver"] = lock["admin_driver"]
                else:
                    # POJISTKA: Pokud v c již existuje platná SPZ a nová hodnota z telemetrie je None / neznámá,
                    # ponecháme ji POUZE pokud nepatří jinému aktivnímu vozu nebo admin zámku.
                    existing_spz = c.get("spz")
                    ex_norm = normalize_spz_key(existing_spz) if existing_spz else ""
                    if not spz and ex_norm:
                        claimed_elsewhere = any(
                            str(obid) != str(bid) and normalize_spz_key(oc.get("spz")) == ex_norm
                            for obid, oc in safe_admin_locks_items()
                            if isinstance(oc, dict) and oc.get("spz")
                        ) or any(
                            str(opid) != str(bid) and normalize_spz_key(orec.get("spz")) == ex_norm
                            for opid, orec in FUSION_ENGINE.registry_by_pvvd.items()
                            if isinstance(orec, dict) and orec.get("spz")
                        )
                        if not claimed_elsewhere:
                            spz = existing_spz
                        else:
                            c["spz_verified"] = False
                            c["spz_locked"] = False
                    c["spz"] = spz
                    if spz:
                        c["spz_verified"] = spz_verified or bool(c.get("spz_verified"))
                    else:
                        c["spz_verified"] = False
                    c["spz_inherited"] = spz_inherited

                bind_bus_to_spz_metadata(c, spz)

                # ── ŽIVOTNÍ CYKLUS A STATUSY (PVVD TELEMETRIE, ARRIVA LIVE, ODSTAVENÍ A ČEKÁNÍ NA SPOJ) ──
                has_route = bool(raw_line and raw_line not in ("0", "-1", "None", "Neznámá", "Neznama"))
                is_alive_in_pvvd = bool(bid in current_inflow_ids)
                is_arriva_fallback = bool(v.get("is_arriva_fallback"))
                is_alive_in_arriva = bool(POSITION_SOURCE_MODE == "arriva" and v.get("status") in ("ACTIVE_LINE", "MANIPULATION"))
                has_live_pos = is_alive_in_pvvd or is_arriva_fallback or is_alive_in_arriva

                if has_live_pos:
                    c["pvvd_missing_ticks"] = 0
                    c["is_offline"] = False
                    c["is_withdrawn"] = False
                    c["is_arriva_fallback"] = is_arriva_fallback
                    c["position_source"] = "arriva" if (is_arriva_fallback or POSITION_SOURCE_MODE == "arriva") else "pvvd"
                    c.pop("offline_since_time", None)
                    c.pop("offline_since_datetime", None)
                    c.pop("offline_lat", None)
                    c.pop("offline_lng", None)
                    c.pop("offline_stop", None)

                    # Pojistka: Pokud byl vůz offline nebo zaseknutý na zmizení či ve vozovně a teď se živě hýbe:
                    prev_status_str = str(c.get("status", ""))
                    was_stuck = bool(prev_status_str == "Zmizel z mapy PVVD" or "Zmizel z mapy" in prev_status_str or (not in_depot_zone and prev_status_str.startswith("Vozovna:")))
                    if was_stuck:
                        c["last_moved"] = now
                        c["last_moved_epoch"] = now.timestamp()
                        c["last_moved_lat"] = lat
                        c["last_moved_lng"] = lng
                        inact = 0.0
                        is_moving = True
                        if not in_depot_zone:
                            c["in_depot"] = False
                            c["_in_depot"] = False
                            c.pop("depot_name", None)
                            c.pop("_depot_name", None)
                        if has_route:
                            del_cur = int(delay or 0)
                            c["status"] = f"Jízda (+{del_cur} min)" if del_cur > 0 else ("Jízda (Načas)" if del_cur == 0 else f"Jízda (Náskok {abs(del_cur)} min)")
                            c["color_class"] = "bg-green" if del_cur < 10 else "bg-red"
                        else:
                            c["status"] = "Manipulační jízda"
                            c["color_class"] = "bg-blue"

                    clean_line = curr_norm_line or raw_line or normalize_line(last_valid_line) or last_valid_line
                    display_line = clean_line
                    if has_route:
                        c["line"] = clean_line

                    if is_arriva_fallback or (POSITION_SOURCE_MODE == "arriva" and not is_alive_in_pvvd):
                        # Vůz jede podle telemetrie Arriva (chybí na PVVD nebo je zvolen celkový režim Arriva)
                        c["actual_end_time"] = None
                        c["_terminal_reached"] = False
                        c["locked_arrival_delay"] = False
                        c["is_before_departure"] = False
                        c["time_to_dep"] = 0
                        if in_depot_zone:
                            c["color_class"] = "bg-yellow"
                            c["status"] = f"Vozovna: {depot_zone_name}"
                        elif has_route:
                            if not c.get("actual_start_time"):
                                c["actual_start_time"] = now.strftime('%H:%M')
                            if delay >= 30:
                                c["color_class"] = "bg-delay-extreme"
                                c["status"] = f"Jízda (+{delay} min)" if is_moving else f"Stojí (+{delay} min)"
                            elif delay >= 20:
                                c["color_class"] = "bg-delay-heavy"
                                c["status"] = f"Jízda (+{delay} min)" if is_moving else f"Stojí (+{delay} min)"
                            elif delay >= 10:
                                c["color_class"] = "bg-delay-moderate"
                                c["status"] = f"Jízda (+{delay} min)" if is_moving else f"Stojí (+{delay} min)"
                            elif delay >= 5:
                                c["color_class"] = "bg-delay-moderate"
                                c["status"] = f"Jízda (+{delay} min)" if is_moving else f"Stojí (+{delay} min)"
                            elif delay > 0:
                                c["color_class"] = "bg-green"
                                c["status"] = f"Jízda (+{delay} min)" if is_moving else f"Stojí (+{delay} min)"
                            elif delay <= -1:
                                c["color_class"] = "bg-darkblue"
                                c["status"] = f"Jízda (Náskok {abs(delay)} min)" if is_moving else f"Stojí (Náskok {abs(delay)} min)"
                            else:
                                c["color_class"] = "bg-green"
                                c["status"] = "Jízda (Načas)" if is_moving else "Stojí (Načas)"
                        else:
                            c["color_class"] = "bg-blue"
                            c["status"] = "Manipulační jízda (Arriva)"
                    else:
                        # 1. Kontrola zda čeká na spoj (nový spoj / odjezd v budoucnu)
                        # Primární signál: porovnání aktuálního času s first_dep_time z JŘ (čas odjezdu z první zastávky)
                        # Pokud aktuální čas < first_dep_time -> autobus čeká na odjezd
                        is_before_departure = False
                        time_to_dep = 0
                        first_dep = c.get("first_dep_time")
                        pvvd_delay = c.get("delay", 0)
                        pvvd_color = c.get("color", "")

                        # Primární: first_dep_time z jízdního řádu (nejspolehlivější)
                        if first_dep and not c.get("actual_start_time"):
                            try:
                                fh, fm = map(int, first_dep.split(':'))
                                first_total = fh * 60 + fm
                                cur_total = now.hour * 60 + now.minute
                                diff = first_total - cur_total
                                if diff < -720: diff += 1440
                                elif diff > 720: diff -= 1440
                                # Čeká na odjezd: aktuální čas je PŘED časem odjezdu z první zastávky (0-360 min)
                                if 0 <= diff <= 360:
                                    is_before_departure = True
                                    time_to_dep = int(diff)
                            except Exception:
                                pass

                        # Fallback: PVVD delay/color (pokud nemáme first_dep_time)
                        if not is_before_departure:
                            if pvvd_delay <= -5 or (pvvd_color and pvvd_color.lower() == "#87cefa"):
                                is_before_departure = True
                                time_to_dep = abs(int(pvvd_delay)) if pvvd_delay < 0 else 0

                        # actual_start_time nastavíme POUZE když autobus skutečně odjel
                        # Tedy: NENÍ před odjezdem (is_before_departure=False) A jede se (is_moving nebo dm >= 25)
                        if not is_before_departure and (is_moving or dm >= 25.0):
                            if not c.get("actual_start_time"):
                                c["actual_start_time"] = now.strftime('%H:%M')

                        c["is_before_departure"] = is_before_departure
                        c["time_to_dep"] = time_to_dep

                        # 2. Kontrola času poslední zastávky spoje dle JŘ (last_dep_time)
                        diff_last = None
                        if c.get("last_dep_time"):
                            try:
                                lh, lm = map(int, c["last_dep_time"].split(':'))
                                last_total = lh * 60 + lm
                                cur_total = now.hour * 60 + now.minute
                                diff_l = cur_total - last_total
                                if diff_l < -720: diff_l += 1440
                                elif diff_l > 720: diff_l -= 1440
                                diff_last = diff_l
                            except Exception:
                                pass

                        # 3. Kontrola zda je bus na cílové zastávce
                        is_at_dest = False
                        bus_dest = c.get("destination") or dest
                        dist_to_dest = 999999.0
                        if bus_dest and bus_dest not in ("Neznámá", "Neznama", "-1", "", "None"):
                            coords, _ = _lookup_stop_coords(bus_dest, anchor=(lat, lng), max_anchor_dist_m=5000)
                            if coords:
                                dist_to_dest = haversine_m(lat, lng, coords[0], coords[1])
                                if dist_to_dest <= 350.0:
                                    is_at_dest = True
                            if not is_at_dest:
                                if is_exact_stop_match(bus_dest, c.get("nearest_stop")) or is_exact_stop_match(bus_dest, c.get("real_zastavka")):
                                    is_at_dest = True

                        # 4. Detekce dojezdu na konečnou / ukončení spoje:
                        is_terminal_now = False
                        if not is_moving and not is_before_departure:
                            time_ok = (diff_last is None or diff_last >= -8)
                            if is_at_dest and time_ok:
                                is_terminal_now = True
                            elif c.get("_terminal_reached") and (is_at_dest or dist_to_dest <= 450.0):
                                is_terminal_now = True

                        if not is_at_dest or (is_moving or dm >= 25.0) or dist_to_dest > 400.0:
                            if not is_at_dest:
                                c["_terminal_reached"] = False
                                c["locked_arrival_delay"] = False
                                c["actual_end_time"] = None
                                is_terminal_now = False

                        if is_terminal_now:
                            if not c.get("locked_arrival_delay"):
                                prev_d = c.get("arrival_delay")
                                if prev_d is not None and -15 <= prev_d <= 25 and delay > prev_d + 8:
                                    locked_d = prev_d
                                elif diff_last is not None and diff_last > 0 and delay > 15:
                                    est_d = delay - diff_last
                                    locked_d = est_d if -15 <= est_d <= 35 else 0
                                elif delay >= 25:
                                    locked_d = 0
                                else:
                                    locked_d = delay
                                c["arrival_delay"] = locked_d
                                c["locked_arrival_delay"] = True
                                c["_terminal_reached"] = True
                                if not c.get("_terminal_reached_epoch"):
                                    c["_terminal_reached_epoch"] = time.time()
                                c["spz_frozen"] = True
                                if not c.get("actual_end_time"):
                                    c["actual_end_time"] = now.strftime('%H:%M')
                                c["_end_written"] = False
                                # Bezpečně uzavřít dojezd do konečné
                                if not c.get("_trip_closed"):
                                    try:
                                        close_active_trip(
                                            c,
                                            end_time_str=c.get("actual_end_time") or now.strftime('%H:%M'),
                                            end_lat=lat,
                                            end_lng=lng,
                                            end_stop=c.get("destination") or c.get("nearest_stop") or "Konečná",
                                            reason=f"Dojezd do konečné ({c.get('destination') or '?'})"
                                        )
                                    except Exception:
                                        pass
                            delay = c.get("arrival_delay", 0)

                        # 5. PŘIŘAZENÍ STATUSU A BARVY:
                        # A) Vozovna (depo)
                        if in_depot_zone:
                            c["color_class"] = "bg-yellow"
                            c["status"] = f"Vozovna: {depot_zone_name}"
                        # B) Čeká na nový spoj
                        elif is_before_departure:
                            c["actual_end_time"] = None
                            c["_terminal_reached"] = False
                            c["locked_arrival_delay"] = False
                            c["arrival_delay"] = None
                            if time_to_dep <= 240:
                                c["color_class"] = "bg-blue"
                                c["status"] = f"Čeká na spoj ({time_to_dep} min)" if time_to_dep > 0 else "Čeká na spoj (<1 min)"
                            else:
                                c["color_class"] = "bg-gray"
                                c["status"] = "Odstaveno (>4h)"
                            delay = 0
                        # C) Odstaveno (stojí na místě >= 10 minut bez jízdy)
                        elif not is_moving and inact >= 10.0:
                            c["color_class"] = "bg-gray"
                            c["status"] = f"Odstaveno ({int(inact)} min)"
                            delay = 0
                        # D) Konečná zastávka
                        elif is_terminal_now:
                            dest_clean = bus_dest or c.get("nearest_stop") or "Konečná zastávka"
                            dest_clean = re.sub(r',+', ', ', dest_clean).strip()
                            c["status"] = f"Konečná: {dest_clean}"
                            c["color_class"] = "bg-purple"
                        # E) Jízda / stání s aktivní linkou
                        elif has_route:
                            if not c.get("actual_start_time"):
                                c["actual_start_time"] = now.strftime('%H:%M')
                            if delay >= 30:
                                c["color_class"] = "bg-delay-extreme"
                                c["status"] = f"Jízda (+{delay} min)" if is_moving else f"Stojí (+{delay} min)"
                            elif delay >= 20:
                                c["color_class"] = "bg-delay-heavy"
                                c["status"] = f"Jízda (+{delay} min)" if is_moving else f"Stojí (+{delay} min)"
                            elif delay >= 10:
                                c["color_class"] = "bg-delay-moderate"
                                c["status"] = f"Jízda (+{delay} min)" if is_moving else f"Stojí (+{delay} min)"
                            elif delay >= 5:
                                c["color_class"] = "bg-delay-moderate"
                                c["status"] = f"Jízda (+{delay} min)" if is_moving else f"Stojí (+{delay} min)"
                            elif delay > 0:
                                c["color_class"] = "bg-green"
                                c["status"] = f"Jízda (+{delay} min)" if is_moving else f"Stojí (+{delay} min)"
                            elif delay <= -1:
                                c["color_class"] = "bg-darkblue"
                                c["status"] = f"Jízda (Náskok {abs(delay)} min)" if is_moving else f"Stojí (Náskok {abs(delay)} min)"
                            else:
                                c["color_class"] = "bg-green"
                                c["status"] = "Jízda (Načas)" if is_moving else "Stojí (Načas)"
                        # F) Manipulační jízda (bez linky)
                        else:
                            c["color_class"] = "bg-blue"
                            clean_last = normalize_line(last_valid_line) or last_valid_line
                            c["status"] = f"Manipulační jízda (poslední linka: {clean_last})" if clean_last and clean_last not in ("Neznámá", "Neznama", "0", "-1") else "Manipulační jízda"
                            display_line = f"Manipulace ({clean_last})" if clean_last and clean_last not in ("Neznámá", "Neznama", "0", "-1") else "Manipulace"

                        # Timetable fetch: načti spoj při chybějícím spoji nebo po dojezdu předchozího
                        need_tt = False
                        if not c.get("tt_is_fetching"):
                            tt_age = (now - c["tt_last_fetch"]).total_seconds() if c.get("tt_last_fetch") else 9999
                            if not c.get("real_linka_spoj"):
                                if tt_age > 30: need_tt = True
                            elif diff_last is not None and diff_last > 10 and tt_age > 90:
                                need_tt = True
                            elif tt_age > 600:
                                need_tt = True

                        if need_tt and has_route:
                            c["tt_is_fetching"] = True
                            c["tt_last_fetch"] = now
                            queue_tt_fetch(1, bid, c)

                        # DB historie upsert
                        final_chk_line = c.get("real_linka_spoj") or c.get("line") or raw_line or ""
                        if spz and _is_tracked_line(final_chk_line):
                            upsert_to_history(db_client, c)

                else:
                    # NENÍ V TELEMETRII PVVD ANI NA ARRIVA MAPĚ (bid not in current_inflow_ids and not fallback)
                    if pvvd_feed_degraded or pvvd_outage:
                        # Během výpadku PVVD NIKDY neoznačovat vozy jako zmizelé ani neuzavírat jízdy!
                        norm_k_out = normalize_spz_key(spz or c.get("spz"))
                        a_bus_out = arriva_by_spz.get(norm_k_out) if (pvvd_outage and norm_k_out) else None
                        if a_bus_out and a_bus_out.get("lat") and a_bus_out.get("lng"):
                            lat = float(a_bus_out["lat"])
                            lng = float(a_bus_out["lng"])
                            c["lat"] = lat
                            c["lng"] = lng
                            c["is_offline"] = False
                            c["is_withdrawn"] = False
                            is_arriva_fallback = True
                            c["is_arriva_fallback"] = True
                            c["position_source"] = "arriva"
                            c["last_seen"] = now
                            c["last_seen_epoch"] = now.timestamp()
                            a_d_raw = int(a_bus_out.get("delay") or 0)
                            delay = 0 if abs(a_d_raw) >= 10000 else a_d_raw
                            c["delay"] = delay
                            if a_bus_out.get("bearing") is not None:
                                c["bearing"] = a_bus_out["bearing"]
                            a_ln = normalize_line(a_bus_out.get("line") or "") or a_bus_out.get("line") or ""
                            display_line = a_ln or normalize_line(c.get("line")) or c.get("line") or ""
                            c["line"] = display_line
                            if a_bus_out.get("finalStopName"):
                                dest = a_bus_out["finalStopName"]
                                c["destination"] = dest
                            c["color_class"] = "bg-delay-extreme" if delay >= 30 else ("bg-delay-heavy" if delay >= 20 else ("bg-delay-moderate" if delay >= 10 else ("bg-delay-moderate" if delay >= 5 else ("bg-darkblue" if delay <= -1 else "bg-green"))))
                            c["status"] = f"Jízda (+{delay} min)" if delay > 0 else (f"Jízda (Náskok {abs(delay)} min)" if delay <= -1 else "Jízda (Načas)")
                        else:
                            display_line = normalize_line(c.get("line")) or c.get("line") or ""
                    else:
                        c["is_arriva_fallback"] = False
                        c["position_source"] = "pvvd"
                        missing = c.get("pvvd_missing_ticks", 0) + 1
                        c["pvvd_missing_ticks"] = missing
                        if missing < 3 and c.get("status"):
                            # Grace period: 1-2 tiky chrání před chvilkovým vynecháním PVVD
                            display_line = normalize_line(c.get("line")) or c.get("line") or ""
                        else:
                            # Vůz prokazatelně zmizel z PVVD
                            was_offline = bool(c.get("is_offline"))
                            c["is_offline"] = True
                            c["is_withdrawn"] = True
                            p_since = v.get("parked_since") or int(time.time())
                            exact_now = datetime.now()
                            disappeared_str = datetime.fromtimestamp(p_since).strftime('%d.%m.%Y %H:%M:%S') if p_since else exact_now.strftime('%d.%m.%Y %H:%M:%S')

                            if not c.get("offline_since_datetime"):
                                c["offline_since_datetime"] = disappeared_str
                            try:
                                c["offline_since_time"] = datetime.fromtimestamp(p_since).strftime('%H:%M:%S')
                            except Exception:
                                if not c.get("offline_since_time"):
                                    c["offline_since_time"] = exact_now.strftime('%H:%M:%S')

                            c["offline_lat"] = lat
                            c["offline_lng"] = lng
                            c["offline_stop"] = c.get("nearest_stop") or c.get("real_zastavka") or ""

                            if in_depot_zone:
                                c["color_class"] = "bg-yellow"
                                c["status"] = f"Vozovna: {depot_zone_name}"
                                c["is_withdrawn"] = False
                            else:
                                c["color_class"] = "bg-lastpos"
                                c["status"] = "Zmizel z mapy PVVD"
                                c["is_withdrawn"] = True

                            clean_last = normalize_line(last_valid_line) or last_valid_line
                            display_line = clean_last or ""

                            # Zaznamenat zmizení vozu z PVVD mapy do lokální persistentní DB
                            if not was_offline and not in_depot_zone and not (str(bid).startswith('-') and not (spz or c.get('spz'))):
                                try:
                                    from local_db import local_log_pvvd_disappearance
                                    local_log_pvvd_disappearance(
                                        bus_id=str(bid),
                                        spz=spz or c.get("spz") or "",
                                        vehicle_type=sanitize_vehicle_type(c.get("vehicle_type")),
                                        line=display_line,
                                        destination=dest or c.get("destination") or "",
                                        driver=c.get("admin_driver") or "",
                                        lat=lat,
                                        lng=lng,
                                        nearest_stop=c.get("nearest_stop") or c.get("real_zastavka") or "",
                                        disappeared_at=c["offline_since_datetime"],
                                        status_reason="Zmizel z mapy PVVD"
                                    )
                                    print(f"[PVVD-DISAPPEAR] Vůz {bid} (SPZ: {spz or c.get('spz')}) zmizel z PVVD v {c['offline_since_datetime']}", flush=True)
                                except Exception as e_dis:
                                    print(f"[PVVD-DISAPPEAR] Log err: {e_dis}", flush=True)
                                # ── Uzavření bus_history záznamu při zmizení vozu z PVVD ──
                                # Nastaví end_actual + finální GPS polohu, aby jízda nebyla otevřená navždy
                                try:
                                    disappear_end_time = exact_now.strftime('%H:%M')
                                    close_trip_on_disappear(
                                        db_client, c,
                                        end_time_str=disappear_end_time,
                                        end_lat=lat,
                                        end_lng=lng,
                                        reason=f"Ukončeno (Zmizel z PVVD, posl. zast.: {c.get('nearest_stop') or c.get('real_zastavka') or '?'})"
                                    )
                                except Exception as e_close:
                                    print(f"[HISTORY-CLOSE] Chyba uzavírání při zmizení {bid}: {e_close}", flush=True)


                # Kontrola pohybu pro BUG
                if c.get("bug_locked") or c.get("color_class") == "bg-bug":
                    b_lat = c.get("bug_lat") or lat
                    b_lng = c.get("bug_lng") or lng
                    if haversine_m(lat, lng, b_lat, b_lng) >= 100.0:
                        c["bug_locked"] = False
                        c["color_class"] = "bg-green"
                        c["status"] = "Jízda"
                    else:
                        c["bug_locked"] = True
                        c["color_class"] = "bg-bug"
                        c["status"] = "BUG / Nereálná poloha (označeno adminem)"

                # Evidence a správa vozoven
                _process_depot_tracking(bid, c, now)

                # Admin overrides
                if is_moving and dm >= 25.0:
                    if str(c.get("admin_status_override", "")).startswith("Vozovna:") or "Zmizel" in str(c.get("admin_status_override", "")):
                        c["admin_status_override"] = None
                        c["admin_color_override"] = None

                if c.get("admin_color_override"):
                    c["color_class"] = c["admin_color_override"]
                if c.get("admin_status_override"):
                    c["status"] = c["admin_status_override"]

                ns_pos = (round(lat, 3), round(lng, 3))
                if GTFS_LOADED and c.get("_ns_pos") != ns_pos:
                    c["_ns_pos"] = ns_pos
                    c["nearest_stop"] = _nearest_stop_name(lat, lng, 250)

                new_live_data.append({
                    "id": bid,
                    "trip_id": c.get("trip_id", f"TRIP-{bid}"),
                    "lat": lat,
                    "lng": lng,
                    "bearing": c.get("bearing"),
                    "line": display_line,
                    "real_linka_spoj": c.get("real_linka_spoj"),
                    "delay": delay if (status == "ACTIVE_LINE" or is_arriva_fallback or POSITION_SOURCE_MODE == "arriva") else 0,
                    "arrival_delay": c.get("arrival_delay"),
                    "locked_arrival_delay": bool(c.get("locked_arrival_delay")),
                    "time_to_dep": c.get("time_to_dep", 0),
                    "is_before_departure": bool(c.get("is_before_departure")),
                    "in_depot": bool(c.get("in_depot")),
                    "depot_name": c.get("depot_name", ""),
                    "destination": dest,
                    "spz": spz or c.get("spz") or "Aktivní hledání",
                    "spz_verified": bool(c.get("spz_verified") or is_arriva_fallback),
                    "is_train": False,
                    "status": c["status"],
                    "color_class": c["color_class"],
                    "inactive_minutes": inact,
                    "last_updated": c.get("last_seen", now).strftime("%H:%M:%S") if isinstance(c.get("last_seen"), datetime) else now.strftime("%H:%M:%S"),
                    "last_seen": c.get("last_seen", now).strftime("%H:%M:%S") if isinstance(c.get("last_seen"), datetime) else now.strftime("%H:%M:%S"),
                    "last_seen_epoch": c.get("last_seen_epoch", now.timestamp()),
                    "last_moved": c.get("last_moved", now).strftime("%H:%M:%S") if isinstance(c.get("last_moved"), datetime) else now.strftime("%H:%M:%S"),
                    "last_moved_epoch": c.get("last_moved_epoch", now.timestamp()),
                    "pos_age_sec": round(max(0.0, (now.timestamp() - c.get("last_moved_epoch", now.timestamp())))),
                    "ping_age_sec": round(max(0.0, (now.timestamp() - c.get("last_seen_epoch", now.timestamp())))),
                    "investigating": bool(c.get("investigating")),
                    "investigation_spz": c.get("investigation_spz", ""),
                    "admin_flag": bool(c.get("admin_flag")),
                    "admin_note": c.get("admin_note", ""),
                    "admin_driver": c.get("admin_driver", ""),
                    "admin_spz_verified": bool(c.get("admin_spz_verified")),
                    "is_locked_by_admin": bool(c.get("is_locked_by_admin") or c.get("admin_spz_verified")),
                    "admin_spz_bug": bool(c.get("admin_spz_bug")),
                    "admin_spz_conflict": bool(c.get("admin_spz_conflict")),
                    "real_zastavka": c.get("real_zastavka"),
                    "nearest_stop": c.get("nearest_stop"),
                    "last_stop_name": c.get("last_stop_name", ""),
                    "vehicle_type": sanitize_vehicle_type(c.get("vehicle_type")),
                    "fleet_number": c.get("fleet_number"),
                    "is_withdrawn": bool(c.get("is_withdrawn")),
                    "is_offline": bool(c.get("is_offline")),
                    "offline_since_time": c.get("offline_since_time"),
                    "offline_since_datetime": c.get("offline_since_datetime"),
                    "offline_lat": c.get("offline_lat") or c.get("lat"),
                    "offline_lng": c.get("offline_lng") or c.get("lng"),
                    "offline_stop": c.get("offline_stop") or c.get("nearest_stop") or c.get("real_zastavka"),
                    "spoj_num": c.get("spoj_num"),
                    "last_known_spoj": c.get("last_known_spoj") or c.get("spoj_num"),
                    "parked_since": v.get("parked_since"),
                    "spz_inherited": bool(v.get("spz_inherited")),
                    "is_arriva_fallback": is_arriva_fallback,
                    "position_source": "arriva" if (is_arriva_fallback or POSITION_SOURCE_MODE == "arriva") else "pvvd"
                })

            # Pojistka: Žádný autobus z GLOBAL_BUS_CACHE nesmí z mapy zmizet!
            # Pokud chybí v merged_vehicles, zachováme ho na poslední známé pozici jako offline bg-lastpos
            merged_ids = {str(v.get("pvvd_id")) for v in merged_vehicles}
            merged_spz = {normalize_spz_key(v.get("spz")) for v in merged_vehicles}
            prev_live = {b["id"]: b for b in LIVE_BUSES_DATA if str(b["id"]).startswith("-")}
            for bid_cached, c_cached in list(GLOBAL_BUS_CACHE.items()):
                if bid_cached in merged_ids:
                    continue
                if str(bid_cached).startswith("-"):
                    # Cizí vůz odjel z dosahu PVVD: minutu podržet (chvilkový výpadek), pak z mapy zmizí beze stopy
                    if bid_cached in prev_live and (pvvd_feed_degraded or pvvd_outage or now.timestamp() - c_cached.get("last_seen_epoch", 0) < 60):
                        new_live_data.append(prev_live[bid_cached])
                    elif not (pvvd_feed_degraded or pvvd_outage):
                        drop_temporary_vehicle(bid_cached)
                    continue
                if POSITION_SOURCE_MODE == "pvvd" and not pvvd_outage and (
                        normalize_spz_key(c_cached.get("spz")) in merged_spz - {""}
                        or (DEPOT_ZONES_FROM_DB and now.timestamp() - (c_cached.get("parked_since") or now.timestamp()) > 86400
                            and not _check_depot_zones(c_cached.get("lat"), c_cached.get("lng"))[0])):
                    # Stejná SPZ už je na mapě pod jiným ID, nebo vůz >24 h nikdo neviděl mimo vozovnu
                    GLOBAL_BUS_CACHE.pop(bid_cached, None)
                    continue
                if is_train_vehicle(bid_cached, c_cached.get("line")) or c_cached.get("is_train"):
                    continue
                if bid_cached in ADMIN_DELETED_BUSES:
                    continue
                lat_c = float(c_cached.get("lat") or 0)
                lng_c = float(c_cached.get("lng") or 0)

                # ZÁCHRANA Z ARRIVA MAPY: Při režimu Arriva Live nebo při výpadku PVVD >45s!
                cached_spz = c_cached.get("spz")
                norm_c_spz = normalize_spz_key(cached_spz)
                if (POSITION_SOURCE_MODE != "pvvd" or pvvd_outage) and norm_c_spz and norm_c_spz in arriva_by_spz:
                    a_bus = arriva_by_spz[norm_c_spz]
                    lat_c = float(a_bus.get("lat") or 0)
                    lng_c = float(a_bus.get("lng") or 0)
                    c_cached["lat"] = lat_c
                    c_cached["lng"] = lng_c
                    c_cached["is_offline"] = False
                    c_cached["is_withdrawn"] = False
                    c_cached["is_arriva_fallback"] = True
                    c_cached["position_source"] = "arriva"
                    c_cached.pop("offline_since_time", None)
                    c_cached["parked_since"] = None
                    c_cached["last_seen"] = now
                    c_cached["last_seen_epoch"] = now.timestamp()
                    if "last_moved" not in c_cached or "last_moved_epoch" not in c_cached:
                        c_cached["last_moved"] = now
                        c_cached["last_moved_epoch"] = now.timestamp()
                    a_delay_raw = int(a_bus.get("delay") or 0)
                    a_delay = 0 if abs(a_delay_raw) >= 10000 else a_delay_raw
                    c_cached["delay"] = a_delay
                    if a_bus.get("bearing") is not None:
                        c_cached["bearing"] = a_bus["bearing"]
                    a_line = normalize_line(a_bus.get("line") or "") or a_bus.get("line") or ""
                    if a_line and a_line not in ("0", "-1", "None", "Neznámá", "Neznama"):
                        c_cached["line"] = a_line
                    if a_bus.get("finalStopName"):
                        c_cached["destination"] = a_bus["finalStopName"]

                    depot_zone_name, depot_color = _check_depot_zones(lat_c, lng_c)
                    in_depot_zone = bool(depot_zone_name)
                    if in_depot_zone:
                        c_cached["_in_depot"] = True
                        c_cached["_depot_name"] = depot_zone_name
                        c_cached["_depot_color"] = depot_color or "#facc15"
                        c_cached["in_depot"] = True
                        c_cached["depot_name"] = depot_zone_name
                        c_cached["color_class"] = "bg-yellow"
                        c_cached["status"] = f"Vozovna: {depot_zone_name}"
                        _process_depot_tracking(bid_cached, c_cached, now)
                    elif a_delay >= 30:
                        c_cached["color_class"] = "bg-delay-extreme"
                        c_cached["status"] = f"Jízda (+{a_delay} min)"
                    elif a_delay >= 20:
                        c_cached["color_class"] = "bg-delay-heavy"
                        c_cached["status"] = f"Jízda (+{a_delay} min)"
                    elif a_delay >= 10:
                        c_cached["color_class"] = "bg-delay-moderate"
                        c_cached["status"] = f"Jízda (+{a_delay} min)"
                    elif a_delay >= 5:
                        c_cached["color_class"] = "bg-delay-moderate"
                        c_cached["status"] = f"Jízda (+{a_delay} min)"
                    elif a_delay <= -1:
                        c_cached["color_class"] = "bg-darkblue"
                        c_cached["status"] = f"Jízda (Náskok {abs(a_delay)} min)"
                    else:
                        c_cached["color_class"] = "bg-green"
                        c_cached["status"] = "Jízda (Načas)"

                    new_live_data.append({
                        "id": bid_cached,
                        "trip_id": c_cached.get("trip_id", f"TRIP-{bid_cached}"),
                        "lat": lat_c,
                        "lng": lng_c,
                        "bearing": c_cached.get("bearing"),
                        "line": c_cached.get("line", ""),
                        "real_linka_spoj": c_cached.get("real_linka_spoj"),
                        "delay": a_delay,
                        "arrival_delay": c_cached.get("arrival_delay"),
                        "locked_arrival_delay": bool(c_cached.get("locked_arrival_delay")),
                        "time_to_dep": 0,
                        "is_before_departure": False,
                        "in_depot": bool(in_depot_zone),
                        "depot_name": depot_zone_name if in_depot_zone else "",
                        "destination": c_cached.get("destination") or "Neznámý",
                        "spz": c_cached.get("spz") or a_bus.get("spz"),
                        "spz_verified": True,
                        "is_train": False,
                        "status": c_cached["status"],
                        "color_class": c_cached["color_class"],
                        "inactive_minutes": 0,
                        "last_updated": now.strftime("%H:%M:%S"),
                        "last_seen": now.strftime("%H:%M:%S"),
                        "last_seen_epoch": now.timestamp(),
                        "last_moved": c_cached.get("last_moved", now).strftime("%H:%M:%S") if isinstance(c_cached.get("last_moved"), datetime) else now.strftime("%H:%M:%S"),
                        "last_moved_epoch": c_cached.get("last_moved_epoch", now.timestamp()),
                        "pos_age_sec": round(max(0.0, now.timestamp() - c_cached.get("last_moved_epoch", now.timestamp()))),
                        "ping_age_sec": round(max(0.0, now.timestamp() - c_cached.get("last_seen_epoch", now.timestamp()))),
                        "investigating": False,
                        "investigation_spz": "",
                        "admin_flag": bool(c_cached.get("admin_flag")),
                        "admin_note": c_cached.get("admin_note", ""),
                        "admin_driver": c_cached.get("admin_driver", ""),
                        "admin_spz_verified": bool(c_cached.get("admin_spz_verified")),
                        "is_locked_by_admin": bool(c_cached.get("is_locked_by_admin") or c_cached.get("admin_spz_verified")),
                        "admin_spz_bug": bool(c_cached.get("admin_spz_bug")),
                        "admin_spz_conflict": bool(c_cached.get("admin_spz_conflict")),
                        "real_zastavka": c_cached.get("real_zastavka"),
                        "nearest_stop": c_cached.get("nearest_stop"),
                        "last_stop_name": c_cached.get("last_stop_name", ""),
                        "vehicle_type": sanitize_vehicle_type(c_cached.get("vehicle_type")),
                        "is_withdrawn": False,
                        "is_offline": False,
                        "offline_since_time": None,
                        "spoj_num": c_cached.get("spoj_num"),
                        "last_known_spoj": c_cached.get("last_known_spoj") or c_cached.get("spoj_num"),
                        "parked_since": None,
                        "spz_inherited": bool(c_cached.get("spz_inherited")),
                        "is_arriva_fallback": True,
                        "position_source": "arriva"
                    })
                    continue

                if not (lat_c and lng_c):
                    continue

                depot_zone_name, depot_color = _check_depot_zones(lat_c, lng_c)
                in_depot_zone = bool(depot_zone_name)
                was_cached_offline = bool(c_cached.get("is_offline"))
                c_cached["is_offline"] = True
                c_cached["is_withdrawn"] = True
                p_since = c_cached.get("parked_since") or int(time.time())
                c_cached["parked_since"] = p_since

                exact_now = datetime.now()
                disappeared_str = datetime.fromtimestamp(p_since).strftime('%d.%m.%Y %H:%M:%S') if p_since else exact_now.strftime('%d.%m.%Y %H:%M:%S')
                if not c_cached.get("offline_since_datetime"):
                    c_cached["offline_since_datetime"] = disappeared_str

                if not c_cached.get("offline_since_time"):
                    try:
                        c_cached["offline_since_time"] = datetime.fromtimestamp(p_since).strftime('%H:%M:%S')
                    except Exception:
                        c_cached["offline_since_time"] = exact_now.strftime('%H:%M:%S')

                c_cached["offline_lat"] = lat_c
                c_cached["offline_lng"] = lng_c
                c_cached["offline_stop"] = c_cached.get("nearest_stop") or c_cached.get("real_zastavka") or ""

                elapsed_min = max(0.0, (now.timestamp() - p_since) / 60.0)
                c_cached["inactive_minutes"] = round(elapsed_min, 1)

                if in_depot_zone:
                    c_cached["_in_depot"] = True
                    c_cached["_depot_name"] = depot_zone_name
                    c_cached["_depot_color"] = depot_color or "#facc15"
                    c_cached["in_depot"] = True
                    c_cached["depot_name"] = depot_zone_name
                    c_cached["color_class"] = "bg-yellow"
                    c_cached["status"] = f"Vozovna: {depot_zone_name}"
                    _process_depot_tracking(bid_cached, c_cached, now)
                elif "Odstaveno" in str(c_cached.get("status", "")) or (elapsed_min >= 10.0 and c_cached.get("status") != "Zmizel z mapy PVVD"):
                    c_cached["color_class"] = "bg-gray"
                    c_cached["status"] = f"Odstaveno ({int(elapsed_min)} min)"
                else:
                    c_cached["color_class"] = "bg-lastpos"
                    c_cached["status"] = c_cached.get("status") or "Zmizel z mapy PVVD"

                clean_last = normalize_line(c_cached.get("line")) or c_cached.get("line") or ""

                if not was_cached_offline and not in_depot_zone and not pvvd_feed_degraded and not pvvd_outage:
                    try:
                        from local_db import local_log_pvvd_disappearance
                        local_log_pvvd_disappearance(
                            bus_id=str(bid_cached),
                            spz=c_cached.get("spz") or "",
                            vehicle_type=sanitize_vehicle_type(c_cached.get("vehicle_type")),
                            line=clean_last,
                            destination=c_cached.get("destination") or "",
                            driver=c_cached.get("admin_driver") or "",
                            lat=lat_c,
                            lng=lng_c,
                            nearest_stop=c_cached.get("nearest_stop") or c_cached.get("real_zastavka") or "",
                            disappeared_at=c_cached["offline_since_datetime"],
                            status_reason="Zmizel z mapy PVVD"
                        )
                    except Exception:
                        pass

                new_live_data.append({
                    "id": bid_cached,
                    "trip_id": c_cached.get("trip_id", f"TRIP-{bid_cached}"),
                    "lat": lat_c,
                    "lng": lng_c,
                    "bearing": c_cached.get("bearing"),
                    "line": clean_last,
                    "real_linka_spoj": c_cached.get("real_linka_spoj"),
                    "delay": 0,
                    "arrival_delay": c_cached.get("arrival_delay"),
                    "locked_arrival_delay": bool(c_cached.get("locked_arrival_delay")),
                    "time_to_dep": 0,
                    "is_before_departure": False,
                    "in_depot": bool(in_depot_zone),
                    "depot_name": depot_zone_name if in_depot_zone else "",
                    "destination": c_cached.get("destination") or "Neznámý",
                    "spz": c_cached.get("spz") or "Aktivní hledání",
                    "spz_verified": bool(c_cached.get("spz_verified")),
                    "is_train": False,
                    "status": c_cached["status"],
                    "color_class": c_cached["color_class"],
                    "inactive_minutes": c_cached["inactive_minutes"],
                    "last_updated": c_cached.get("offline_since_time") or now.strftime("%H:%M:%S"),
                    "last_seen": c_cached.get("offline_since_time") or now.strftime("%H:%M:%S"),
                    "last_seen_epoch": c_cached.get("last_seen_epoch", p_since),
                    "last_moved": c_cached.get("offline_since_time") or now.strftime("%H:%M:%S"),
                    "last_moved_epoch": c_cached.get("last_moved_epoch", p_since),
                    "pos_age_sec": round(max(0.0, now.timestamp() - p_since)),
                    "ping_age_sec": round(max(0.0, now.timestamp() - p_since)),
                    "investigating": False,
                    "investigation_spz": "",
                    "admin_flag": bool(c_cached.get("admin_flag")),
                    "admin_note": c_cached.get("admin_note", ""),
                    "admin_driver": c_cached.get("admin_driver", ""),
                    "admin_spz_verified": bool(c_cached.get("admin_spz_verified")),
                    "is_locked_by_admin": bool(c_cached.get("is_locked_by_admin") or c_cached.get("admin_spz_verified")),
                    "admin_spz_bug": bool(c_cached.get("admin_spz_bug")),
                    "admin_spz_conflict": bool(c_cached.get("admin_spz_conflict")),
                    "real_zastavka": c_cached.get("real_zastavka"),
                    "nearest_stop": c_cached.get("nearest_stop"),
                    "last_stop_name": c_cached.get("last_stop_name", ""),
                    "vehicle_type": sanitize_vehicle_type(c_cached.get("vehicle_type")),
                    "is_withdrawn": True,
                    "is_offline": True,
                    "offline_since_time": c_cached.get("offline_since_time"),
                    "offline_since_datetime": c_cached.get("offline_since_datetime"),
                    "offline_lat": c_cached.get("offline_lat") or lat_c,
                    "offline_lng": c_cached.get("offline_lng") or lng_c,
                    "offline_stop": c_cached.get("offline_stop") or c_cached.get("nearest_stop") or c_cached.get("real_zastavka"),
                    "spoj_num": c_cached.get("spoj_num"),
                    "last_known_spoj": c_cached.get("last_known_spoj") or c_cached.get("spoj_num"),
                    "parked_since": c_cached.get("parked_since"),
                    "spz_inherited": bool(c_cached.get("spz_inherited")),
                    "is_arriva_fallback": False,
                    "position_source": "pvvd"
                })

            # Živé vlaky z PVVD (vlaky NIKDY nemají SPZ ani offline stav)
            current_train_ids = {str(t.get("id", "0")) for t in train_inflow}
            for t_old in [k for k in TRAIN_LAST_MOVE if k not in current_train_ids]:
                TRAIN_LAST_MOVE.pop(t_old, None)
            for t in train_inflow:
                t_id = str(t.get("id", "0"))
                # Vlak, který v PVVD zůstal viset na stejném místě (dojel do cíle / opustil kraj), na mapu nepatří
                t_pos = (round(float(t.get("lat") or 0), 3), round(float(t.get("lng") or 0), 3))
                if TRAIN_LAST_MOVE.get(t_id, (None,))[0] != t_pos:
                    TRAIN_LAST_MOVE[t_id] = (t_pos, now.timestamp())
                elif now.timestamp() - TRAIN_LAST_MOVE[t_id][1] > TRAIN_STUCK_SEC:
                    continue
                t_line = str(t.get("text") or t.get("line") or "").strip() or "Vlak"
                t_dest = str(t.get("finalStopName") or "").strip() or "Vlak"
                t_lat = float(t.get("lat") or 0)
                t_lng = float(t.get("lng") or 0)
                t_delay_raw = int(t.get("delay") or 0) if t.get("delay") is not None else 0
                t_delay = 0 if abs(t_delay_raw) >= 10000 else t_delay_raw
                new_live_data.append({
                    "id": t_id,
                    "trip_id": f"TRAIN-{t_id}",
                    "lat": t_lat,
                    "lng": t_lng,
                    "bearing": t.get("azm"),
                    "line": t_line,
                    "real_linka_spoj": None,
                    "delay": t_delay,
                    "arrival_delay": None,
                    "locked_arrival_delay": False,
                    "time_to_dep": 0,
                    "is_before_departure": False,
                    "in_depot": False,
                    "depot_name": "",
                    "destination": t_dest,
                    "spz": "Neznámá",
                    "spz_verified": False,
                    "is_train": True,
                    "status": f"Jízda (+{t_delay} min)" if t_delay > 0 else "Jízda (Načas)",
                    "color_class": "bg-green" if t_delay <= 0 else ("bg-delay-extreme" if t_delay >= 30 else ("bg-delay-heavy" if t_delay >= 20 else ("bg-delay-moderate" if t_delay >= 10 else ("bg-delay-moderate" if t_delay >= 5 else "bg-green")))),
                    "inactive_minutes": 0,
                    "last_updated": now.strftime("%H:%M:%S"),
                    "last_seen": now.strftime("%H:%M:%S"),
                    "last_seen_epoch": now.timestamp(),
                    "last_moved": now.strftime("%H:%M:%S"),
                    "last_moved_epoch": now.timestamp(),
                    "pos_age_sec": 0,
                    "ping_age_sec": 0,
                    "investigating": False,
                    "investigation_spz": "",
                    "admin_flag": False,
                    "admin_note": "",
                    "admin_driver": "",
                    "admin_spz_verified": False,
                    "is_locked_by_admin": False,
                    "admin_spz_bug": False,
                    "admin_spz_conflict": False,
                    "real_zastavka": None,
                    "nearest_stop": None,
                    "last_stop_name": "",
                    "vehicle_type": None,
                    "is_withdrawn": False,
                    "is_offline": False,
                    "offline_since_time": None,
                    "spoj_num": None,
                    "last_known_spoj": None,
                    "parked_since": None,
                    "spz_inherited": False
                })

            # Jedna SPZ jen jednou: zmizelý vůz se skryje, když je stejná SPZ živá nebo viděná později
            used_spz = {normalize_spz_key(b.get("spz")) for b in new_live_data if not b.get("is_offline")} - {""}
            hidden = set()
            for b in sorted((b for b in new_live_data if b.get("is_offline")), key=lambda b: b.get("parked_since") or 0, reverse=True):
                k_spz = normalize_spz_key(b.get("spz"))
                if k_spz in used_spz:
                    hidden.add(b["id"])
                elif k_spz:
                    used_spz.add(k_spz)
            new_live_data = [b for b in new_live_data if b["id"] not in hidden]

            global _last_spz_auto_refresh
            LIVE_BUSES_DATA = new_live_data

            # ── Auto-refresh SPZ (kazdych SPZ_AUTO_REFRESH_MIN minut) ─────────
            # Ekvivalent knofliku "Najit SPZ" pro vsechny aktivni busy najednou.
            # Klicove: ZACHOVA aktualni SPZ hodnotu pro zobrazeni, jen uvolni zamek.
            # Dalsi tik (10s) provede cerstve parovani - pokud najde STEJNOU SPZ
            # = automaticky ji znovu overi (fajfka zustane). Pokud jinou = nahradi.
            if (not _last_spz_auto_refresh or
                    (now - _last_spz_auto_refresh).total_seconds() >= SPZ_AUTO_REFRESH_MIN * 60):
                _last_spz_auto_refresh = now
                refreshed = 0
                for bid, bc in safe_bus_cache_items():
                    if (bc.get("is_offline") or bc.get("manual_spz") or
                            bc.get("spz_frozen") or bc.get("bug_locked") or bc.get("is_train")
                            or bc.get("admin_spz_verified")):
                        continue
                    if bc.get("spz_locked"):
                        bc["spz_locked"] = False
                        bc["spz_verified"] = False
                        bc["spz_3factor"] = False
                        bc["spz_stable_ticks"] = 0
                        bc["spz_last_audit_check"] = None
                        refreshed += 1
                if refreshed:
                    print(f"[SPZ AUTO-REFRESH] Reset SPZ zamku u {refreshed} busu -> dalsi tik opatri cerstve parovani", flush=True)

            # ── SPZ CACHE FLUSH do Supabase (kazdych SPZ_CACHE_FLUSH_SEC sekund) ─────────
            # V šetřícím režimu (EGRESS_SAVE_MODE) flush každých 1800s (30 min) místo 300s
            try:
                import main as _main_mod
                _egress_save = getattr(_main_mod, 'EGRESS_SAVE_MODE', False)
            except Exception:
                _egress_save = False
            _flush_interval = 1800 if _egress_save else SPZ_CACHE_FLUSH_SEC

            spz_flush_diff = (now - last_spz_cache_flush).total_seconds()
            if spz_flush_diff >= _flush_interval or spz_flush_diff < 0:
                last_spz_cache_flush = now
                cache_rows = []
                for bid, bc in safe_bus_cache_items():
                    if bc.get("is_train") or is_train_vehicle(bid, bc.get("line")):
                        continue
                    spz_v = bc.get("spz")
                    if not spz_v or spz_v in ("Neznámá", "Neznama"):
                        continue
                    cache_rows.append({
                        "bus_id": bid,
                        "spz": spz_v,
                        "linka": bc.get("line") or "",
                        "lat": bc.get("lat"),
                        "lng": bc.get("lng"),
                        "spz_verified": bc.get("spz_verified", False),
                        "admin_verified": bc.get("admin_spz_verified", False),
                        "is_locked_by_admin": bool(bc.get("is_locked_by_admin") or bc.get("admin_spz_verified", False)),
                        "trip_id": bc.get("trip_id"),
                        "color_class": bc.get("color_class"),
                        "status_text": bc.get("status"),
                        "admin_note": bc.get("admin_note", ""),
                        "admin_driver": bc.get("admin_driver", ""),
                        "admin_flag": bc.get("admin_flag", False),
                        "manual_spz": bc.get("manual_spz", False),
                        "vehicle_type": bc.get("vehicle_type") or "",
                        "real_linka_spoj": bc.get("real_linka_spoj") or "",
                        "spoj_num": str(bc.get("spoj_num") or ""),
                        "offline_since_time": bc.get("offline_since_time") or "",
                        "parked_since": int(bc.get("parked_since") or 0),
                        "updated_at": datetime.now(ZoneInfo("Europe/Prague")).isoformat(),
                    })
                if cache_rows:
                    # ★ Plán A: Lokální SQLite zálohování a JSON záloha (vždy, bez ohledu na Supabase)
                    try:
                        from local_db import local_spz_upsert as _local_upsert
                        _local_upsert(cache_rows)
                        _spz_b_file = os.path.join(os.path.dirname(__file__), "spz_cache_backup.json")
                        with open(_spz_b_file, "w", encoding="utf-8") as _f_sb:
                            json.dump(cache_rows, _f_sb, ensure_ascii=False)
                    except Exception:
                        pass

                # ★ Plán B: Asynchronní Supabase operace v daemon vlákně - NIKDY neblokuje hlavní GPS smyčku!
                active_ids_snapshot = list(safe_bus_cache_keys())
                def _bg_supabase_sync(rows_to_save, active_ids, eg_save):
                    global _bg_flush_in_progress
                    if _bg_flush_in_progress:
                        return
                    if eg_save:
                        # V šetřícím režimu NIKDY neposílat SPZ cache do Supabase (šetří 100% egressu a logů)
                        return
                    _bg_flush_in_progress = True
                    try:
                        dbc = get_db_client()
                        if dbc and rows_to_save:
                            try:
                                sb_cache_rows = []
                                for r_c in rows_to_save:
                                    r_copy = dict(r_c)
                                    r_copy.pop("offline_since_time", None)
                                    r_copy.pop("parked_since", None)
                                    sb_cache_rows.append(r_copy)
                                # Šetříme Turso kvótu - hromadný dump 360 řádků každých 5 min vyřazen
                                pass
                                try:
                                    from local_db import try_sync_to_supabase as _try_sync
                                    _try_sync(dbc)
                                except Exception:
                                    pass
                            except Exception as e_flush:
                                print(f"[SPZ CACHE] Chyba pri zapisu do Supabase (lokální kopie OK): {e_flush}", flush=True)

                        try:
                            FUSION_ENGINE.save_state(db_client=dbc)
                        except Exception:
                            pass

                        if not eg_save and dbc and active_ids:
                            try:
                                dbc.table("spz_cache").delete().not_.in_("bus_id", active_ids).eq("admin_verified", False).execute()
                            except Exception:
                                pass
                    finally:
                        _bg_flush_in_progress = False

                threading.Thread(target=_bg_supabase_sync, args=(cache_rows, active_ids_snapshot, _egress_save), daemon=True).start()

            # ── Metriky pro denní report ────────────────────────────────
            try:
                from daily_reporter import TRACKER
                bug_c = sum(1 for b in safe_bus_cache_values() if "BUG" in str(b.get("status", "")).upper())
                TRACKER.record_map_tick(len(safe_bus_cache_items()), bug_count=bug_c)
            except Exception:
                pass

            # ── Notifikace: zkontroluj triggery (každých 10s v daemon vlákně) ─────────────
            global _last_notification_check
            if db_client and (not _last_notification_check or
                    (now - _last_notification_check).total_seconds() >= 10):
                _last_notification_check = now
                if not _notif_check_in_progress:
                    def _async_notif_worker(cache_dict):
                        global _notif_check_in_progress
                        _notif_check_in_progress = True
                        try:
                            dbc = get_db_client()
                            if dbc:
                                _check_and_fire_notifications(dbc, cache_dict)
                        except Exception as _notif_err:
                            print(f"[NOTIF] Chyba pri kontrole notifikaci: {_notif_err}", flush=True)
                        finally:
                            _notif_check_in_progress = False
                    threading.Thread(target=_async_notif_worker, args=(safe_bus_cache_dict(),), daemon=True).start()

            # ── SPZ Anomálie a Konflikty (Body 2, 3, 5) ───────────────────
            try:
                analyze_spz_anomalies_and_conflicts(auto_resolve=AUTO_RESOLVE_SPZ)
            except Exception as _anom_err:
                print(f"[SPZ ANOMALY] Chyba pri analyze anomalii: {_anom_err}", flush=True)

            time.sleep(1.0)


        except Exception as crash_error:
            import traceback
            err_str = f"Hlavni smycka selhala: {crash_error}\n{traceback.format_exc()}"
            try:
                from daily_reporter import TRACKER
                TRACKER.record_map_crash(str(crash_error))
            except Exception:
                pass
            try:
                sys_log(err_str)
            except Exception:
                print(f"[MAPA CRITICAL] {err_str}", flush=True)
            time.sleep(5)


# ─────────────────────────────────────────────────────────────────────────────
# NOTIFIKAČNÍ SYSTÉM
# ─────────────────────────────────────────────────────────────────────────────

_last_notification_check = None
_NOTIF_STATE_CACHE = {}  # {notif_id: {trigger_key: last_state_value}}


def _build_notification_message(rule, trigger_name, bus_data, context_text=""):
    """Sestaví text notifikace a Discord embed."""
    spz = bus_data.get("spz")
    if not spz or spz in ("Nezn\u00e1m\u00e1", "Neznama", "?", "", "None"):
        if rule.get("identifier_type") == "spz" and rule.get("identifier"):
            spz = rule.get("identifier")
        else:
            lbl = rule.get("label", "") or ""
            m = re.search(r'SPZ\s*[:\-]?\s*([A-Za-z0-9 ]+)', lbl, re.IGNORECASE)
            if m:
                spz = m.group(1).split("(")[0].split("|")[0].split("-")[0].strip()
            else:
                b_id = str(bus_data.get("id") or rule.get("identifier"))
                if b_id in GLOBAL_BUS_CACHE and GLOBAL_BUS_CACHE[b_id].get("spz"):
                    spz = GLOBAL_BUS_CACHE[b_id].get("spz")
    if not spz or spz in ("None", ""):
        spz = "Nezn\u00e1m\u00e1"
    line = bus_data.get("line", "?")
    dest = bus_data.get("destination", "?")
    bus_id = bus_data.get("id", rule.get("identifier", "?"))
    status = bus_data.get("status", "?")
    base_url = "https://datacorebot.koyeb.app"
    track_url = f"{base_url}/mapa?track={bus_id}"

    color_map = {
        "terminal": 0xa855f7,
        "new_line": 0x38bdf8,
        "stop_near": 0x10b981,
        "depot_in": 0xfacc15,
        "depot_out": 0xf59e0b,
        "trip_change": 0x60a5fa,
        "started_moving": 0x10b981,
        "delay_threshold": 0xef4444,
        "delay_change": 0xf59e0b,
        "bug_error": 0xef4444,
    }
    trigger_key_base = trigger_name.split(":")[0]
    color = color_map.get(trigger_key_base, 0x38bdf8)

    trigger_labels = {
        "terminal": "\U0001f3c1 Autobus p\u0159ijel na kone\u010dnou zast\u00e1vku",
        "new_line": "\U0001f504 Autobus za\u010dal obsluhovat novou linku",
        "stop_near": "\U0001f68f Autobus p\u0159ijel do zast\u00e1vky",
        "depot_in": "\U0001f17f\ufe0f Autobus vjel do vozovny",
        "depot_out": "\U0001f68c Autobus vyjel z vozovny",
        "trip_change": "\U0001f500 Autobus p\u0159epnul linkospoj",
        "started_moving": "\u25b6\ufe0f Autobus se dal do pohybu",
        "delay_threshold": "\u23f3 Zpo\u017ed\u011bn\u00ed p\u0159es\u00e1hlo nastaven\u00fd limit",
        "delay_change": "\U0001f4c8 Do\u0161lo ke skokov\u00e9 zm\u011bn\u011b zpo\u017ed\u011bn\u00ed",
        "bug_error": "\u26a0\ufe0f Sledovan\u00fd autobus ztratil spolehlivou polohu (stav BUG).\nPravidlo bylo **automaticky smaz\u00e1no**. Vytvo\u0159te si pros\u00edm nov\u00e9 upozorn\u011bn\u00ed.",
    }
    trigger_title = trigger_labels.get(trigger_key_base, f"🔔 Upozornění: {trigger_name}")
    trigger_title = trigger_title.replace("\r", " ").replace("\n", " ").strip()[:240]
    
    label = rule.get("label") or f"Bus {spz}"
    now_str = datetime.now(ZoneInfo("Europe/Prague")).strftime("%H:%M:%S")

    real_ls = bus_data.get("real_linka_spoj")
    if real_ls and "/" in real_ls:
        spoj = real_ls.split("/")[-1]
    else:
        spoj = "Neznámý"

    desc_lines = [f"**Upozornění:** {label}"]
    if context_text:
        desc_lines.append(f"*{context_text}*")
    embed_desc = "\n".join(desc_lines)

    embed = {
        "title": trigger_title,
        "description": embed_desc,
        "color": color,
        "fields": [
            {"name": "Linka", "value": str(line), "inline": True},
            {"name": "Spoj", "value": str(spoj), "inline": True},
            {"name": "SPZ", "value": str(spz), "inline": True},
            
            {"name": "Zpoždění", "value": f"{bus_data.get('delay', 0)} min", "inline": True},
            {"name": "Čas", "value": now_str, "inline": True},
            {"name": "MAP ID", "value": str(bus_id), "inline": True},
            
            {"name": "Cíl", "value": str(dest), "inline": False},
            {"name": "Stav", "value": str(status), "inline": False},
            {"name": "Sledovat", "value": f"[Otevřít na mapě]({track_url})", "inline": False},
        ],
        "footer": {"text": "OIS IDPK Notifikace"},
    }

    is_one_time = bool(rule.get("is_one_time", True))
    rule_id = str(rule.get("id") or "")
    actions_field = []
    _unsub_qs = ""
    if not is_one_time and rule_id:
        try:
            from ois_email import make_unsubscribe_sig
            _unsub_qs = f"&sig={make_unsubscribe_sig(rule_id)}"
        except Exception:
            _unsub_qs = ""
        actions_field.append(f"[🔕 Vypnout pravidelné notifikace]({base_url}/api/notifications/unsubscribe?id={rule_id}{_unsub_qs})")
    actions_field.append(f"[ℹ️ Proč mi chodí upozornění?]({base_url}/proc-notifikace)")
    embed["fields"].append({"name": "Možnosti", "value": " • ".join(actions_field), "inline": False})

    # Textova verze pro DM
    dm_header = f"{trigger_title}\n*{context_text}*" if context_text else trigger_title
    dm_text = (
        f"🚨 **{dm_header}** 🚨\n\n"
        f"**Upozornění:** {label}\n"
        f"Linka: **{line}** | Spoj: **{spoj}** | MAP ID: **{bus_id}** | SPZ: **{spz}**\n"
        f"Cíl: **{dest}**\n"
        f"Stav: {status}\n"
        f"Zpoždění: {bus_data.get('delay', 0)} min\n"
        f"🔗 Sledovat na mapě: {track_url}\n"
    )
    if not is_one_time and rule_id:
        dm_text += f"\n🔕 Vypnout pravidelné notifikace: {base_url}/api/notifications/unsubscribe?id={rule_id}{_unsub_qs}"
    dm_text += f"\nℹ️ Proč mi chodí upozornění?: {base_url}/proc-notifikace"
    return embed, dm_text


_NOTIF_STOP_COORDS = {}  # název zastávky z pravidla -> odpovídající GTFS zastávky

def _stop_names_match(norm_target, target_tokens, cand_norm, cand_tokens):
    """Stejná zastávka? Společné samotné město nestačí ('Plzeň, CAN' není 'Plzeň, Bory')."""
    if not norm_target or not cand_norm:
        return False
    if norm_target in cand_norm or cand_norm in norm_target:
        return True
    return bool(target_tokens and cand_tokens and (
        target_tokens <= cand_tokens or len(target_tokens & cand_tokens) >= max(2, len(target_tokens) - 1)))

_CACHED_NOTIF_RULES = []
_CACHED_NOTIF_RULES_TS = 0
_CACHED_NOTIF_USERS = {}  # {user_session: (ts, u_data)}

def _check_and_fire_notifications(db_client, bus_cache):
    """Zkontroluje pravidla notifikací a odesílá DM/email přihlášenému uživateli."""
    global _NOTIF_STATE_CACHE, _CACHED_NOTIF_RULES, _CACHED_NOTIF_RULES_TS, _CACHED_NOTIF_USERS
    now_ts = time.time()
    rules = []

    try:
        from main import is_supabase_restricted, check_supabase_error
        is_restricted = is_supabase_restricted()
    except Exception:
        is_restricted = False
        def check_supabase_error(x): return False

    try:
        from turso_db import is_turso_blocked, is_turso_saving_mode
        if is_turso_blocked():
            is_restricted = True
        ttl_rules = 600.0 if is_turso_saving_mode() else 180.0
    except Exception:
        ttl_rules = 180.0

    if is_restricted:
        rules = _CACHED_NOTIF_RULES
    else:
        if (now_ts - _CACHED_NOTIF_RULES_TS > ttl_rules) or not _CACHED_NOTIF_RULES:
            merged_rules = []
            try:
                from local_db import local_bus_notifications_get_active
                merged_rules.extend(local_bus_notifications_get_active() or [])
            except Exception:
                pass
            try:
                res = db_client.table("bus_notifications").select("*").eq("is_active", True).execute()
                for r in (res.data or []):
                    r_id = str(r.get("id"))
                    r_us = str(r.get("user_session") or "").strip()
                    r_ident = str(r.get("identifier") or "").strip()
                    match_idx = None
                    for idx, mr in enumerate(merged_rules):
                        if str(mr.get("id")) == r_id or (r_us and r_ident and str(mr.get("user_session") or "").strip() == r_us and str(mr.get("identifier") or "").strip() == r_ident):
                            match_idx = idx
                            break
                    if match_idx is not None:
                        merged_rules[match_idx] = r
                    else:
                        merged_rules.append(r)
            except Exception as e:
                check_supabase_error(e)
                print(f"[NOTIF] Chyba pri nacitani pravidel z DB: {e}", flush=True)
            _CACHED_NOTIF_RULES = merged_rules
            _CACHED_NOTIF_RULES_TS = now_ts
        rules = _CACHED_NOTIF_RULES

    now = datetime.now(ZoneInfo("Europe/Prague")).replace(tzinfo=None)

    for rule in rules:
        rule_id = str(rule.get("id"))
        identifier = rule.get("identifier", "")
        id_type = rule.get("identifier_type", "spz")
        
        triggers = rule.get("triggers") or {}
        if isinstance(triggers, str):
            try:
                triggers = json.loads(triggers)
            except Exception:
                triggers = {}
        if not isinstance(triggers, dict):
            triggers = {}
            
        user_session = str(rule.get("user_session") or "").strip()

        if not identifier or not user_session:
            continue

        # Načti info o uživateli (discord_id, email) z cache (TTL 1h) nebo z DB
        cached_u = _CACHED_NOTIF_USERS.get(user_session)
        if cached_u and (now_ts - cached_u[0] < 3600):
            u_info = cached_u[1]
        else:
            u_data = None
            if str(user_session).startswith("admin_direct_email_"):
                u_data = {"discord_id": None, "email": user_session.replace("admin_direct_email_", "")}
            elif str(user_session).startswith("admin_direct_discord_"):
                u_data = {"discord_id": user_session.replace("admin_direct_discord_", ""), "email": None}
            else:
                if not is_restricted and db_client:
                    try:
                        uid = int(user_session) if str(user_session).isdigit() else user_session
                        u_res = db_client.table("users").select("id, app_id, nick, discord_id, email").eq("id", uid).execute()
                        if u_res.data:
                            u_data = u_res.data[0]
                    except Exception as e_u1:
                        check_supabase_error(e_u1)
                    if not u_data and str(user_session).isdigit():
                        try:
                            u_res = db_client.table("users").select("id, app_id, nick, discord_id, email").eq("app_id", int(user_session)).execute()
                            if u_res.data:
                                u_data = u_res.data[0]
                        except Exception as e_u_app:
                            check_supabase_error(e_u_app)
                    if not u_data:
                        try:
                            from session_manager import find_user_by_session_token
                            u_data = find_user_by_session_token(db_client, user_session)
                        except Exception as e_u2:
                            check_supabase_error(e_u2)
                    if not u_data:
                        try:
                            u_res = db_client.table("users").select("id, app_id, nick, discord_id, email").eq("discord_id", user_session).execute()
                            if u_res.data:
                                u_data = u_res.data[0]
                        except Exception as e_u3:
                            check_supabase_error(e_u3)
            u_info = u_data or {}
            _CACHED_NOTIF_USERS[user_session] = (now_ts, u_info)
        discord_id = u_info.get("discord_id")
        email = u_info.get("email")

        deliv_channels = rule.get("delivery_channels") or []
        if isinstance(deliv_channels, str):
            try:
                deliv_channels = json.loads(deliv_channels)
            except Exception:
                deliv_channels = [deliv_channels]
        if not isinstance(deliv_channels, list):
            deliv_channels = [str(deliv_channels)]

        if "discord" not in deliv_channels:
            discord_id = None
        if "email" not in deliv_channels:
            email = None

        if not discord_id and not email:
            continue  # Nemáme kam odesílat

        # Najdi autobus v cache (s normalizací SPZ a ID)
        def _norm_id(s):
            return "".join(str(s or "").upper().split())

        norm_identifier = _norm_id(identifier)

        # 1. Zjisti cílovou SPZ pravidla (přímo z identifier nebo z popisku label)
        rule_spz = None
        if id_type == "spz" and len(norm_identifier) >= 5:
            rule_spz = norm_identifier
        else:
            # Zkus vytáhnout SPZ z labelu (např. 'SPZ: 8P29652 (Linka 761)')
            lbl = str(rule.get("label") or "")
            m_spz = re.search(r'SPZ[:\s\-]+([0-9A-Z]{6,9})', lbl, re.IGNORECASE)
            if m_spz:
                rule_spz = _norm_id(m_spz.group(1))
            elif len(norm_identifier) >= 6:
                rule_spz = norm_identifier

        bus_data = None
        bus_cache_items = safe_bus_cache_items() if (bus_cache is GLOBAL_BUS_CACHE or not isinstance(bus_cache, dict)) else list(bus_cache.items())

        matched = []
        for bus_id, bc in bus_cache_items:
            bc_spz = _norm_id(bc.get("spz"))
            # Priorita 1: Shoda reálné SPZ
            if rule_spz and bc_spz and bc_spz == rule_spz:
                b_item = dict(bc)
                b_item["id"] = bus_id
                matched.append(b_item)
            # Priorita 2: Shoda Bus ID
            elif str(bus_id).strip() == str(identifier).strip():
                b_item = dict(bc)
                b_item["id"] = bus_id
                matched.append(b_item)
            # Priorita 3: Pokud identifier odpovídá SPZ
            elif norm_identifier and bc_spz and bc_spz == norm_identifier:
                b_item = dict(bc)
                b_item["id"] = bus_id
                matched.append(b_item)

        if matched:
            matched.sort(key=lambda b: bool(b.get("is_offline")))  # živý vůz má přednost před poslední známou polohou
            active = [b for b in matched if "BUG" not in str(b.get("status", "")).upper() and "ODSTAVEN" not in str(b.get("status", "")).upper()]
            bus_data = active[0] if active else matched[0]

        if not bus_data:
            continue

        state = _NOTIF_STATE_CACHE.setdefault(rule_id, {})
        is_one_time = bool(rule.get("is_one_time", True))
        if is_one_time and state.get("_fired_once"):
            continue

        def _fire(trigger_key, new_state, context_text=""):
            embed, dm_text = _build_notification_message(rule, trigger_key, bus_data, context_text)
            # Odpal do fronty pro Discord bot (DM) a e-mail
            NOTIFICATION_DM_QUEUE.put({
                "discord_id": discord_id,
                "email": email,
                "dm_text": dm_text,
                "embed": embed,
                "rule_id": rule_id,
                "trigger": trigger_key,
                "is_one_time": is_one_time,
            })
            state[trigger_key] = new_state
            state[f"_lf_{trigger_key}"] = now
            state["_lf_rule"] = now
            if is_one_time:
                state["_fired_once"] = True

            try:
                log_automation_action(
                    "notification_fired",
                    bus_data.get("id"),
                    f"Odeslána notifikace: {context_text or trigger_key}",
                    f"Pravidlo #{str(rule_id)[:8]} ({trigger_key}) | Příjemce: {u_info.get('nick') or u_info.get('email') or discord_id or 'Uživatel'}",
                    spz=bus_data.get("spz"),
                    line=bus_data.get("line")
                )
            except Exception:
                pass
            
            try:
                global _CACHED_NOTIF_RULES, _CACHED_NOTIF_RULES_TS
                if is_one_time:
                    try:
                        from local_db import local_bus_notification_delete
                        local_bus_notification_delete(rule_id)
                    except Exception:
                        pass
                    try:
                        db_client.table("bus_notifications").delete().eq("id", rule_id).execute()
                    except Exception as _del_e:
                        pass
                    _CACHED_NOTIF_RULES = [r for r in _CACHED_NOTIF_RULES if str(r.get("id")) != str(rule_id)]
                    print(f"[NOTIF] Jednorázová notifikace {str(rule_id)[:8]} splněna a smazána.", flush=True)
                else:
                    try:
                        from local_db import local_bus_notification_update
                        local_bus_notification_update(rule_id, last_fired_at=now.isoformat(), fired_count=(rule.get("fired_count") or 0) + 1)
                    except Exception:
                        pass
                    try:
                        db_client.table("bus_notifications").update({
                            "last_fired_at": now.isoformat(),
                            "fired_count": (rule.get("fired_count") or 0) + 1
                        }).eq("id", rule_id).execute()
                    except Exception:
                        pass
            except Exception as e_up:
                print(f"[NOTIF] Chyba aktualizace DB po odpálení pravidla: {e_up}", flush=True)

            # Zápis do historie notifikací s čitelným jménem cíle (nick / discord / email)
            try:
                from local_db import local_notif_log_history
                target_desc = u_info.get("nick") or (f"Discord #{discord_id}" if discord_id else (email or user_session))
                local_notif_log_history(str(target_desc), str(rule_id), str(identifier), trigger_key, "/".join(deliv_channels), dm_text or context_text)
            except Exception:
                pass

            print(f"[NOTIF] Odpaleno pravidlo {str(rule_id)[:8]} trigger={trigger_key} discord={discord_id}", flush=True)
            return True

        # --- Extrakce telemetrie vozu ---
        status_text = str(bus_data.get("status", ""))
        color_class = str(bus_data.get("color_class", ""))
        line = str(bus_data.get("line", ""))
        now_time_str = datetime.now(ZoneInfo("Europe/Prague")).strftime("%H:%M")
        raw_delay = bus_data.get("raw_delay")
        try:
            delay_val = int(float(raw_delay)) if raw_delay is not None else 0
        except:
            delay_val = 0

        # Pokud je bus v přechodné telemetrické chybě (BUG), nemažeme pravidlo, pouze přeskočíme tento tik
        if "BUG" in status_text.upper():
            continue

        def _clean_l(l_str):
            s = str(l_str or "").strip()
            for pfx in ("490", "440", "430"):
                if s.startswith(pfx) and len(s) > len(pfx):
                    s = s[len(pfx):]
            return s
        cl_now = _clean_l(line)

        # Sledujeme zda byl bus v průběhu sledování na trase
        now_in_depot = "bg-depot" in color_class or "bg-yellow" in color_class or "Vozovna" in status_text or bool(bus_data.get("in_depot"))
        was_on_route = state.get("_was_on_route", False)
        if not now_in_depot and line and line not in ("", "0", "None", "Manipulace", "Manipulační jízda") and ("jízda" in status_text.lower() or "stojí" in status_text.lower() or "čeká" in status_text.lower()):
            state["_was_on_route"] = True
            was_on_route = True

        # Vyhodnocení konečné
        now_terminal = False
        term_name = ""
        if "konečná" in status_text.lower() or "konecna" in status_text.lower() or "cíl" in status_text.lower():
            now_terminal = True
            term_name = status_text.split("Konečná", 1)[-1].strip() if "Konečná" in status_text else ""
        elif color_class in ("bg-purple", "bg-terminal") or bus_data.get("_terminal_reached") or bus_data.get("actual_end_time"):
            now_terminal = True
            term_name = bus_data.get("destination") or bus_data.get("nearest_stop") or ""
        else:
            b_dest = str(bus_data.get("destination") or "").strip()
            b_stop = str(bus_data.get("last_stop_name") or bus_data.get("nearest_stop") or bus_data.get("real_zastavka") or "").strip()
            if b_dest and b_stop and len(b_dest) >= 3 and (_norm_txt(b_dest) in _norm_txt(b_stop) or _norm_txt(b_stop) in _norm_txt(b_dest)):
                now_terminal = True
                term_name = b_dest
            elif was_on_route and now_in_depot:
                now_terminal = True
                term_name = status_text

        b_speed = 0.0
        try:
            b_speed = float(bus_data.get("speed", 0) or 0)
        except:
            b_speed = 0.0

        now_stopped = (
            now_in_depot or
            "stojí" in status_text.lower() or
            "stoji" in status_text.lower() or
            "čeká" in status_text.lower() or
            "konečná" in status_text.lower() or
            "konecna" in status_text.lower() or
            "odstaven" in status_text.lower() or
            "bg-gray" in color_class
        )

        # Tichá inicializace výchozího stavu při prvním načtení pravidla (neodpalovat hned při vytvoření stav, který trvá!)
        if not state.get("_initialized"):
            state["_initialized"] = True
            state["_line"] = cl_now
            state["_dest"] = str(bus_data.get("destination", "")).strip()
            state["_in_depot"] = now_in_depot
            if now_in_depot: state["_depot_name_text"] = status_text
            state["_stopped"] = now_stopped
            state["_terminal"] = now_terminal
            state["_delay_thresh_val"] = delay_val
            state["_delay_change_val"] = delay_val
            state["_was_on_route"] = was_on_route
            stop_init = triggers.get("stop_near", "")
            if stop_init:
                state[f"_stop_near:{stop_init}"] = False
            continue

        pending_events = []
        is_inactive_for_delay = "odstaven" in status_text.lower() or "bug" in status_text.lower() or "bg-gray" in color_class or "neznám" in status_text.lower()

        # 1. Trigger: Konečná
        was_terminal = state.get("_terminal", False)
        if triggers.get("terminal"):
            if now_terminal and not was_terminal:
                ctx_text = f"SPZ: {bus_data.get('spz')} | Příjezd na konečnou v {now_time_str}" + (f" ({term_name})" if term_name else "")
                pending_events.append((10, "terminal", status_text or "konečná", ctx_text))
            elif not now_terminal:
                state["_terminal"] = False

        # 2. Trigger: Nová linka
        if triggers.get("new_line"):
            prev_line = state.get("_line")
            cl_prev = _clean_l(prev_line) if prev_line is not None else None
            is_real_line = cl_now and cl_now not in ("", "0", "None", "Manipulace", "Manipulační jízda")
            if cl_prev and is_real_line and cl_prev != cl_now:
                pending_events.append((8, "new_line", cl_now, f"SPZ: {bus_data.get('spz')} změnil linku: {cl_prev} ➡️ {cl_now}"))
            elif (cl_prev in (None, "", "0", "Manipulace", "Manipulační jízda")) and is_real_line and was_on_route:
                pending_events.append((8, "new_line", cl_now, f"SPZ: {bus_data.get('spz')} vyjel na linku {cl_now} v {now_time_str}"))

        # 3. Trigger: Příjezd / blížení k zastávce (telemetrie + GPS)
        stop_name = triggers.get("stop_near", "")
        if stop_name:
            now_near_stop = False
            ctx_text = ""
            status_val = ""
            norm_target = _norm_txt(stop_name)
            target_tokens = _tokenize(stop_name)
            matched_stop_name = ""
            for s_candidate in [bus_data.get("last_stop_name"), bus_data.get("nearest_stop"), bus_data.get("real_zastavka"), bus_data.get("offline_stop")]:
                if s_candidate:
                    cand_str = str(s_candidate).strip()
                    cand_norm = _norm_txt(cand_str)
                    cand_tokens = _tokenize(cand_str)
                    if _stop_names_match(norm_target, target_tokens, cand_norm, cand_tokens):
                        matched_stop_name = cand_str
                        break
            if matched_stop_name:
                now_near_stop = True
                status_val = f"{status_text} ({matched_stop_name})"
                ctx_text = f"SPZ: {bus_data.get('spz')} | Zastávka: {matched_stop_name} (v {now_time_str})"
            else:
                b_lat = bus_data.get("lat", 0)
                b_lon = bus_data.get("lng", 0)
                if b_lat and b_lon and GTFS_LOADED and GTFS_STOPS:
                    min_dist = 999999.0
                    found_stop_label = ""
                    # Zastávky odpovídající názvu se hledají jen jednou, ne při každé kontrole v celém GTFS
                    if stop_name not in _NOTIF_STOP_COORDS:
                        _NOTIF_STOP_COORDS[stop_name] = [
                            s for s in GTFS_STOPS if _stop_names_match(norm_target, target_tokens, _norm_txt(s[0]), _tokenize(s[0]))]
                    for st_name, st_lat, st_lon in _NOTIF_STOP_COORDS[stop_name]:
                        d_m = haversine_m(b_lat, b_lon, float(st_lat), float(st_lon))
                        if d_m < min_dist:
                            min_dist = d_m
                            found_stop_label = st_name
                    if min_dist <= 950.0:
                        now_near_stop = True
                        status_val = f"{status_text} ({found_stop_label or stop_name})"
                        ctx_text = f"SPZ: {bus_data.get('spz')} | Blíží se k zastávce: {found_stop_label or stop_name} ({int(min_dist)} m v {now_time_str})"

            was_near_stop = state.get(f"_stop_near:{stop_name}", False)
            if now_near_stop and not was_near_stop:
                pending_events.append((12, f"stop_near:{stop_name}", status_val, ctx_text))
            elif not now_near_stop:
                state[f"_stop_near:{stop_name}"] = False

        # 4. Trigger: Vjezd do vozovny
        was_in_depot = state.get("_in_depot")
        depot_name = triggers.get("depot_in", "")
        if depot_name and depot_name != "none":
            if was_in_depot is False and now_in_depot:
                if depot_name in ("all", True, "true") or str(depot_name).lower() in status_text.lower():
                    pending_events.append((7, "depot_in", "in", f"SPZ: {bus_data.get('spz')} přijel do vozovny v {now_time_str}"))
            elif not now_in_depot:
                state["_in_depot"] = False

        # 5. Trigger: Výjezd z vozovny
        depot_out_name = triggers.get("depot_out", "")
        if depot_out_name and depot_out_name != "none":
            if was_in_depot is True and not now_in_depot:
                last_depot = state.get("_depot_name_text", "")
                if depot_out_name in ("all", True, "true") or str(depot_out_name).lower() in str(last_depot).lower():
                    pending_events.append((7, "depot_out", "out", f"SPZ: {bus_data.get('spz')} vyjel z vozovny ({last_depot or 'Vozovna'}) v {now_time_str}"))

        # 6. Trigger: Změna cíle
        if triggers.get("trip_change"):
            prev_dest = state.get("_dest")
            dest = str(bus_data.get("destination", "")).strip()
            if prev_dest and dest and prev_dest != dest:
                pending_events.append((6, "trip_change", dest, f"SPZ: {bus_data.get('spz')} změnil cíl: {prev_dest} ➡️ {dest}"))

        # 7. Trigger: Rozjetí autobusu
        if triggers.get("started_moving"):
            was_stopped = state.get("_stopped", None)
            if was_stopped and not now_stopped and (b_speed >= 5.0 or "jízda" in status_text.lower()):
                pending_events.append((5, "started_moving", status_text, f"SPZ: {bus_data.get('spz')} se rozjel (rychlost {int(b_speed)} km/h v {now_time_str})"))

        # 8. Trigger: Zpoždění přesahuje limit
        delay_thresh = triggers.get("delay_threshold")
        if delay_thresh:
            try:
                dt = int(delay_thresh)
                prev_delay = state.get("_delay_thresh_val", -1)
                if not is_inactive_for_delay and delay_val >= dt and prev_delay < dt:
                    pending_events.append((4, f"delay_threshold:{dt}", str(delay_val), f"SPZ: {bus_data.get('spz')} dosáhl zpoždění {delay_val} min (limit {dt} min)"))
            except Exception:
                pass

        # 9. Trigger: Skokové zpoždění
        if triggers.get("delay_change"):
            prev_d = state.get("_delay_change_val", None)
            if not is_inactive_for_delay and prev_d is not None and abs(delay_val - prev_d) >= 3:
                pending_events.append((3, "delay_change", str(delay_val), f"SPZ: {bus_data.get('spz')} | Zpoždění se změnilo: {prev_d} min ➡️ {delay_val} min"))

        # Aktualizovat stavové proměnné
        if cl_now: state["_line"] = cl_now
        if str(bus_data.get("destination", "")).strip(): state["_dest"] = str(bus_data.get("destination", "")).strip()
        state["_in_depot"] = now_in_depot
        if now_in_depot: state["_depot_name_text"] = status_text
        state["_stopped"] = now_stopped
        if now_terminal: state["_terminal"] = True
        state["_delay_thresh_val"] = delay_val
        state["_delay_change_val"] = delay_val
        if stop_name: state[f"_stop_near:{stop_name}"] = now_near_stop

        held = state.get("_held")
        if held and not pending_events and (now - state["_lf_rule"]).total_seconds() >= 90:
            state.pop("_held", None)
            if (now - held[0]).total_seconds() < 300:
                pending_events.append(held[1])

        # Odpálení s per-rule cooldownem (ochrana proti spamu a 5x notifikaci najednou)
        if pending_events:
            pending_events.sort(key=lambda x: x[0], reverse=True)
            last_rule_fired = state.get("_lf_rule")
            if last_rule_fired and (now - last_rule_fired).total_seconds() < 90:
                # V ochranné pauze událost nezahodit, odešle se po jejím skončení
                held = state.get("_held")
                if not held or pending_events[0][0] >= held[1][0]:
                    state["_held"] = (now, pending_events[0])
            else:
                state.pop("_held", None)
                top_prio, top_trigger, top_state, top_ctx = pending_events[0]
                if len(pending_events) > 1:
                    extra_details = [e[3].split('|')[-1].strip() for e in pending_events[1:] if e[3]]
                    if extra_details:
                        top_ctx += " (" + ", ".join(extra_details) + ")"
                if _fire(top_trigger, top_state, top_ctx):
                    state["_lf_rule"] = now


# ─────────────────────────────────────────────────────────────────────────────
# NOTIFIKACE - Flask API endpointy
# ─────────────────────────────────────────────────────────────────────────────

@mapa_bp.route('/api/notifications/delivery_info', methods=['GET'])
def api_notif_delivery_info():
    """Vrátí informace o tom, kam se doručují notifikace."""
    cookie_token = _map_session_token()
    admin_discord_id = session.get('discord_id') if session.get('logged_in') else None
    
    if not cookie_token and not admin_discord_id:
        return jsonify({"status": "error", "message": "Nejste přihlášeni"}), 401
        
    db = get_db_client()
    if not db:
        return jsonify({"status": "error", "message": "DB nedostupná"}), 500
        
    is_admin = False
    has_discord = False
    has_email = False
    discord_label = ""
    email_label = ""
    
    try:
        if admin_discord_id:
            adm_res = db.table("users").select("nick, role, discord_id, email").eq("discord_id", admin_discord_id).execute()
            if adm_res.data:
                adm_u = adm_res.data[0]
                role = adm_u.get("role") or ""
                if 'SA' in role or 'DEV' in role:
                    is_admin = True
                did_val = str(adm_u.get("discord_id") or admin_discord_id or "").strip()
                has_discord = bool(did_val)
                if did_val:
                    discord_label = f"{adm_u.get('nick') or ''} ({did_val})".strip() if adm_u.get('nick') else did_val
                em_val = str(adm_u.get("email") or "").strip()
                has_email = bool(em_val)
                email_label = em_val
            else:
                has_discord = bool(admin_discord_id)
                discord_label = str(admin_discord_id or "")
                    
        if cookie_token:
            u = find_user_by_session_token(db, cookie_token)
            if u:
                role = u.get("role", "") or ""
                if 'SA' in role or 'DEV' in role:
                    is_admin = True
                if u.get("discord_id"):
                    has_discord = True
                    did_val = str(u.get("discord_id")).strip()
                    discord_label = f"{u.get('nick') or ''} ({did_val})".strip() if u.get('nick') else did_val
                if u.get("email"):
                    has_email = True
                    email_label = str(u.get("email")).strip()
                
        return jsonify({
            "status": "success",
            "has_discord": has_discord,
            "has_email": has_email,
            "discord_label": discord_label,
            "email_label": email_label,
            "is_admin": is_admin
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@mapa_bp.route('/api/notifications/create', methods=['POST'])
def api_notif_create():
    """Vytvoří nové pravidlo notifikace. Vyžaduje přihlášení."""
    cookie_token = _map_session_token()
    admin_discord_id = session.get('discord_id') if session.get('logged_in') else None
    is_admin_check, admin_uname = _check_admin_request()
    
    if not cookie_token and not admin_discord_id and not is_admin_check:
        return jsonify({"status": "error", "message": "Musíš být přihlášen/a"}), 401
        
    db = get_db_client()
    if not db:
        return jsonify({"status": "error", "message": "DB nedostupná"}), 500

    user_session_val = None
    discord_id = None
    email = None
    is_admin = bool(is_admin_check)

    try:
        if admin_discord_id:
            adm_res = db.table("users").select("id, app_id, role, discord_id, email, is_banned, is_deleted").eq("discord_id", admin_discord_id).execute()
            if adm_res.data:
                a_u = adm_res.data[0]
                if not a_u.get("is_banned") and not a_u.get("is_deleted"):
                    role_tokens = {r.strip().upper() for r in re.split(r'[,;\s]+', str(a_u.get("role") or "")) if r.strip()}
                    if role_tokens & {'SA', 'DEV', 'ADMIN', 'SUPERADMIN'}:
                        is_admin = True
                    user_session_val = str(a_u.get("app_id") or a_u["id"])
                    discord_id = a_u.get("discord_id") or admin_discord_id
                    email = a_u.get("email")
            else:
                user_session_val = str(admin_discord_id)
                discord_id = str(admin_discord_id)
                    
        if cookie_token:
            u = find_user_by_session_token(db, cookie_token)
            if u and not u.get("is_banned") and not u.get("is_deleted"):
                user_session_val = str(u.get("app_id") or u["id"])
                discord_id = u.get("discord_id") or discord_id
                email = u.get("email") or email
                role_tokens = {r.strip().upper() for r in re.split(r'[,;\s]+', str(u.get("role") or "")) if r.strip()}
                if role_tokens & {'SA', 'DEV', 'ADMIN', 'SUPERADMIN'}:
                    is_admin = True
    except Exception as e:
        pass

    data = request.get_json(silent=True) or {}
    target_user = str(data.get("target_user", "")).strip()
    
    if is_admin and target_user:
        target_res = db.table("users").select("id, app_id, nick, discord_id, email").or_(f"discord_id.eq.{target_user},email.eq.{target_user},nick.eq.{target_user},app_id.eq.{target_user}").execute()
        if target_res.data:
            t_u = target_res.data[0]
            user_session_val = str(t_u.get("app_id") or t_u["id"])
            discord_id = t_u.get("discord_id")
            email = t_u.get("email")
        else:
            if target_user.isdigit():
                user_session_val = f"admin_direct_discord_{target_user}"
                discord_id = target_user
                email = None
            elif "@" in target_user:
                user_session_val = f"admin_direct_email_{target_user}"
                discord_id = None
                email = target_user
            else:
                user_session_val = f"admin_target_{target_user}"

    # Podpora přímého předání kanálů a ID z dashboardu
    if is_admin:
        if data.get("discord_id"):
            discord_id = str(data.get("discord_id")).strip()
        if data.get("email"):
            email = str(data.get("email")).strip()
        if not user_session_val:
            user_session_val = str(data.get("user_session") or target_user or (admin_discord_id or "admin_session"))

    if not user_session_val:
        return jsonify({"status": "error", "message": "Neplatná session pro vytváření notifikací."}), 401

    if not discord_id and not email:
        return jsonify({"status": "error", "message": "Nemáme kam notifikaci poslat – zadejte Discord ID nebo e-mail uživatele."}), 400

    identifier = str(data.get("identifier") or data.get("spz") or data.get("bus_id") or "").strip()
    identifier_type = data.get("identifier_type", "spz")
    triggers = data.get("triggers", {})
    label = str(data.get("label", "")).strip()[:80]
    delivery_channels = data.get("delivery_channels", [])
    if isinstance(delivery_channels, str):
        delivery_channels = [delivery_channels]
    if not isinstance(delivery_channels, list):
        delivery_channels = []
    is_one_time = bool(data.get("is_one_time", True))

    if not identifier:
        return jsonify({"status": "error", "message": "⚠️ Zadejte SPZ nebo ID autobusu."}), 400
        
    passed_bus_id = data.get("bus_id")
    passed_spz = str(data.get("spz", "")).strip()

    if identifier_type == "spz":
        matched_buses = [
            {"id": bus_id, "status": bc.get("status", ""), "spz": bc.get("spz", "")}
            for bus_id, bc in safe_bus_cache_items()
            if bc.get("spz") == identifier
        ]
        
        if len(matched_buses) > 1:
            chosen_bus = None
            if passed_bus_id:
                for b in matched_buses:
                    if str(b["id"]) == str(passed_bus_id):
                        chosen_bus = b
                        break
            if not chosen_bus:
                moving = [b for b in matched_buses if "BUG" not in b["status"].upper() and "ODSTAVEN" not in b["status"].upper()]
                if moving:
                    chosen_bus = moving[0]
                else:
                    chosen_bus = matched_buses[0]
            
            identifier_type = "bus_id"
            identifier = chosen_bus["id"]
            if not label:
                label = f"SPZ {data.get('identifier', '')} (Bus ID: {identifier})"
            elif "SPZ" not in label.upper():
                label = f"SPZ {data.get('identifier', '')} | {label}"
        elif len(matched_buses) == 1:
            if not label:
                label = f"SPZ {identifier}"
    elif identifier_type == "bus_id":
        found_spz = passed_spz or GLOBAL_BUS_CACHE.get(identifier, {}).get("spz")
        if found_spz and found_spz not in ("Neznámá", "Neznama", "?", ""):
            if not label:
                label = f"SPZ: {found_spz} (Bus ID: {identifier})"
            elif "SPZ" not in label.upper():
                label = f"SPZ: {found_spz} - {label}"

    # Auto-doplnění kanálu pokud admin zadal cíl
    if is_admin and target_user:
        if target_user.isdigit() and "discord" not in delivery_channels:
            delivery_channels.append("discord")
        elif "@" in target_user and "email" not in delivery_channels:
            delivery_channels.append("email")
        if not delivery_channels:
            if discord_id:
                delivery_channels.append("discord")
            elif email:
                delivery_channels.append("email")

    if not any(triggers.values()):
        return jsonify({"status": "error", "message": "⚠️ Vyberte alespoň jednu událost."}), 400
    if not delivery_channels:
        return jsonify({"status": "error", "message": "⚠️ Vyberte alespoň jeden způsob doručení zprávy."}), 400

    warning_msg = ""
    try:
        cnt_res = db.table("bus_notifications").select("id").eq("user_session", user_session_val).eq("is_active", True).execute()
        if len(cnt_res.data or []) >= 10:
            if not is_admin:
                return jsonify({"status": "error", "message": "🛑 Dosáhli jste maxima 10 aktivních upozornění."}), 429
            else:
                warning_msg = " (Admin: překročen limit 10)"
    except Exception:
        pass

    try:
        # Automaticka priorita spoje pri notifikaci
        if str(identifier) in GLOBAL_BUS_CACHE:
            _bc = GLOBAL_BUS_CACHE[str(identifier)]
            if not _bc.get("is_train") and not _bc.get("real_linka_spoj"):
                if not _bc.get("tt_is_fetching"):
                    _bc["tt_is_fetching"] = True
                    _bc["tt_last_fetch"] = None
                    queue_tt_fetch(0, str(identifier), _bc)
                    sys_log(f"[PRIORITY] Auto-zarazeni busu {identifier} do prioritni fronty pri vytvoreni notifikace")

        remote_rule_id = None
        try:
            from turso_db import is_turso_write_blocked
            if not is_turso_write_blocked():
                # Smazat předchozí pravidlo pro stejného uživatele a stejný vůz v cloudu
                try:
                    db.table("bus_notifications").delete().eq("user_session", user_session_val).eq("identifier", identifier).execute()
                except Exception:
                    pass
                ins_res = db.table("bus_notifications").insert({
                    "user_session": user_session_val,
                    "identifier": identifier,
                    "identifier_type": identifier_type,
                    "triggers": triggers,
                    "label": label,
                    "delivery_channels": delivery_channels,
                    "is_one_time": is_one_time,
                    "is_active": True,
                    "created_at": datetime.now(ZoneInfo("Europe/Prague")).isoformat(),
                }).execute()
                if ins_res and getattr(ins_res, "data", None) and len(ins_res.data) > 0:
                    remote_rule_id = ins_res.data[0].get("id")
        except Exception as _turso_e:
            print(f"[NOTIF] Vzdálený zápis selhal, použije se lokální DB: {_turso_e}", flush=True)

        try:
            from local_db import local_bus_notification_create, local_bus_notification_delete_existing
            local_bus_notification_delete_existing(user_session_val, identifier)
            local_bus_notification_create(
                user_session=user_session_val,
                identifier=identifier,
                identifier_type=identifier_type,
                triggers=triggers,
                label=label,
                delivery_channels=delivery_channels,
                is_one_time=is_one_time,
                discord_id=discord_id,
                email=email,
                rule_id=remote_rule_id
            )
        except Exception as _loc_e:
            print(f"[NOTIF] Chyba SQLite zapisu: {_loc_e}", flush=True)
        
        # Okamžitá invalidace cache pravidel, aby byla notifikace ihned aktivní
        global _CACHED_NOTIF_RULES_TS, _CACHED_NOTIF_USERS
        _CACHED_NOTIF_RULES_TS = 0
        if discord_id or email:
            _CACHED_NOTIF_USERS[user_session_val] = (time.time(), {"discord_id": discord_id, "email": email, "id": user_session_val})
            
        channels_text = []
        if "discord" in delivery_channels and discord_id: channels_text.append(f"Discord ({discord_id})")
        if "email" in delivery_channels and email: channels_text.append(f"e-mail ({email})")
        target_info = f" pro uživatele {target_user}" if (is_admin and target_user) else ""
        return jsonify({"status": "success", "message": f"✅ Upozornění je nastaveno! Až událost nastane, pošleme zprávu na: {', '.join(channels_text)}{target_info}{warning_msg}"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@mapa_bp.route('/api/notifications/list')
def api_notif_list():
    """Vrátí pravidla notifikací přihlášeného uživatele."""
    cookie_token = _map_session_token()
    admin_tok = request.cookies.get('admin_session_token')
    admin_discord_id = session.get('discord_id') if session.get('logged_in') else None
    
    db = get_db_client()
    if not db:
        return jsonify({"status": "error", "rules": []})
    try:
        user_session_val = None
        user_discord_id = None
        is_admin = False
        u = None
        if cookie_token:
            u = find_user_by_session_token(db, cookie_token)
        if not u and admin_tok:
            u = find_user_by_session_token(db, admin_tok)
            if not u:
                u_res = db.table("users").select("*").eq("web_session_token", admin_tok).execute()
                if u_res.data: u = u_res.data[0]
        if not u and admin_discord_id:
            adm_res = db.table("users").select("*").eq("discord_id", str(admin_discord_id).strip()).execute()
            if adm_res.data: u = adm_res.data[0]

        if u and not u.get("is_banned") and not u.get("is_deleted"):
            user_session_val = str(u.get("app_id") or u["id"])
            user_db_id = str(u["id"])
            user_app_id = str(u.get("app_id") or "").strip()
            raw_did = str(u.get("discord_id") or "").strip()
            user_discord_id = raw_did if raw_did not in ("", "None", "čeká na odpověd") else ""
            role_tokens = {r.strip().upper() for r in re.split(r'[,;\s]+', str(u.get("role") or "")) if r.strip()}
            if role_tokens & {'SA', 'DEV', 'ADMIN', 'SUPERADMIN'}:
                is_admin = True
                
        if not user_session_val and not is_admin:
            return jsonify({"status": "error", "rules": []})

        keys = [user_db_id]
        if user_app_id: keys.append(user_app_id)
        if user_discord_id: keys.append(user_discord_id)
        if is_admin: keys.append("admin_direct_")

        merged_rules = []
        try:
            from local_db import local_bus_notifications_get_for_user
            merged_rules.extend(local_bus_notifications_get_for_user(keys, discord_id=user_discord_id or None))
        except Exception:
            pass

        try:
            select_cols = "id, identifier, identifier_type, triggers, label, is_active, is_one_time, fired_count, last_fired_at, created_at, user_session"
            user_conds = [f"user_session.eq.{user_db_id}"]
            if user_app_id and user_app_id != user_db_id:
                user_conds.append(f"user_session.eq.{user_app_id}")
            if user_discord_id:
                user_conds.append(f"user_session.eq.{user_discord_id}")
            if is_admin:
                user_conds.append("user_session.like.admin_direct_%")
            res = db.table("bus_notifications").select(select_cols).or_(",".join(user_conds)).order("created_at", desc=True).limit(50).execute()
            for r in (res.data or []):
                if not any(str(mr.get("id")) == str(r.get("id")) for mr in merged_rules):
                    merged_rules.append(r)
        except Exception:
            pass

        return jsonify({"status": "success", "rules": merged_rules})
    except Exception as e:
        return jsonify({"status": "error", "rules": [], "message": str(e)})


@mapa_bp.route('/api/notifications/delete', methods=['POST'])
def api_notif_delete():
    """Smaže pravidlo notifikace (pouze vlastní nebo admin)."""
    cookie_token = _map_session_token()
    admin_tok = request.cookies.get('admin_session_token')
    admin_discord_id = session.get('discord_id') if session.get('logged_in') else None
    
    db = get_db_client()
    if not db:
        return jsonify({"status": "error", "message": "DB nedostupná"}), 500
    try:
        user_session_val = None
        user_discord_id = None
        is_admin = False
        u = None
        if cookie_token:
            u = find_user_by_session_token(db, cookie_token)
        if not u and admin_tok:
            u = find_user_by_session_token(db, admin_tok)
        if not u and admin_discord_id:
            adm_res = db.table("users").select("*").eq("discord_id", str(admin_discord_id).strip()).execute()
            if adm_res.data: u = adm_res.data[0]

        user_app_id = ""
        if u and not u.get("is_banned") and not u.get("is_deleted"):
            user_session_val = str(u["id"])
            user_app_id = str(u.get("app_id") or "").strip()
            raw_did = str(u.get("discord_id") or "").strip()
            user_discord_id = raw_did if raw_did not in ("", "None", "čeká na odpověd") else ""
            role_tokens = {r.strip().upper() for r in re.split(r'[,;\s]+', str(u.get("role") or "")) if r.strip()}
            if role_tokens & {'SA', 'DEV', 'ADMIN', 'SUPERADMIN'}:
                is_admin = True

        if not user_session_val and not is_admin:
            return jsonify({"status": "error", "message": "Neplatná session"}), 401
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
        
    data = request.get_json(silent=True) or {}
    rule_id = str(data.get("id", "")).strip()
    if not rule_id:
        return jsonify({"status": "error", "message": "Chybí ID pravidla"}), 400
    valid_sessions = [v for v in (user_session_val, user_app_id, user_discord_id) if v]
    try:
        if not is_admin:
            owned = False
            try:
                existing_r = db.table("bus_notifications").select("id,user_session").eq("id", rule_id).execute().data
                if existing_r and str(existing_r[0].get("user_session") or "") in valid_sessions:
                    owned = True
            except Exception:
                pass
            if not owned:
                try:
                    from local_db import local_bus_notifications_get_for_user
                    loc_rules = local_bus_notifications_get_for_user(valid_sessions, discord_id=user_discord_id or None)
                    if any(str(r.get("id")) == rule_id for r in loc_rules):
                        owned = True
                except Exception:
                    pass
            if not owned:
                return jsonify({"status": "error", "message": "Nemáte oprávnění smazat toto pravidlo"}), 403

        try:
            q = db.table("bus_notifications").delete().eq("id", rule_id)
            if not is_admin:
                q = q.in_("user_session", valid_sessions)
            q.execute()
        except Exception:
            pass
        try:
            from local_db import local_bus_notification_delete
            local_bus_notification_delete(rule_id)
        except Exception:
            pass
        
        global _CACHED_NOTIF_RULES, _CACHED_NOTIF_RULES_TS
        _CACHED_NOTIF_RULES = [r for r in _CACHED_NOTIF_RULES if str(r.get("id")) != rule_id]
        _CACHED_NOTIF_RULES_TS = 0
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@mapa_bp.route('/api/notifications/unsubscribe', methods=['GET', 'POST'])
def api_notif_unsubscribe():
    """Umožňuje uživateli jedním kliknutím vypnout pravidelnou notifikaci z e-mailu nebo Discordu."""
    rule_id = str(request.args.get("id") or (request.get_json(silent=True) or {}).get("id") or "").strip()
    sig = str(request.args.get("sig") or (request.get_json(silent=True) or {}).get("sig") or "").strip()
    if not rule_id:
        try:
            from main import render_error_page
            return render_error_page(400, "Chybějící parametr", "Nebylo zadáno ID pravidla k odhlášení."), 400
        except Exception:
            return "Chybí ID pravidla", 400

    db = get_db_client()
    authorized = False
    try:
        from ois_email import verify_unsubscribe_sig
        if verify_unsubscribe_sig(rule_id, sig):
            authorized = True
    except Exception:
        pass

    if not authorized:
        # Fallback: povolit přihlášenému vlastníkovi nebo adminovi
        try:
            from main import get_current_authenticated_user, _is_user_admin
            u_curr = get_current_authenticated_user(db)
            if u_curr:
                if _is_user_admin(u_curr, 'admin'):
                    authorized = True
                elif db:
                    v_keys = [str(u_curr.get("id") or ""), str(u_curr.get("app_id") or "")]
                    did_c = str(u_curr.get("discord_id") or "").strip()
                    if did_c and did_c != "čeká na odpověd":
                        v_keys.append(did_c)
                    v_keys = [k for k in v_keys if k]
                    ex_r = db.table("bus_notifications").select("id,user_session").eq("id", rule_id).execute().data
                    if ex_r and str(ex_r[0].get("user_session") or "") in v_keys:
                        authorized = True
        except Exception:
            pass

    if not authorized:
        return "Neplatný nebo chybějící bezpečnostní podpis pro odhlášení notifikace.", 403

    try:
        from local_db import local_bus_notification_delete
        local_bus_notification_delete(rule_id)
    except Exception:
        pass
    if db:
        try:
            db.table("bus_notifications").delete().eq("id", rule_id).execute()
            global _CACHED_NOTIF_RULES, _CACHED_NOTIF_RULES_TS
            _CACHED_NOTIF_RULES = [r for r in _CACHED_NOTIF_RULES if str(r.get("id")) != rule_id]
            _CACHED_NOTIF_RULES_TS = 0
        except Exception as e:
            print(f"[UNSUBSCRIBE] Chyba při mazání pravidla {rule_id}: {e}", flush=True)

    unsub_html = """
    <div style="max-width:540px; margin:60px auto; padding:35px; background:rgba(15,23,42,0.85); backdrop-filter:blur(16px); border:1px solid #334155; border-radius:18px; text-align:center; box-shadow:0 15px 35px rgba(0,0,0,0.6); color:white;">
      <div style="font-size:48px; margin-bottom:15px; color:#10b981;">🔕</div>
      <h2 style="color:#38bdf8; font-size:24px; margin-bottom:12px;">Pravidelné notifikace byly vypnuty</h2>
      <p style="color:#cbd5e1; font-size:14px; line-height:1.6; margin-bottom:25px;">
        Pravidlo pro tento spoj bylo úspěšně odebráno. Již vám pro tento autobus nebudou přicházet žádná další upozornění.
      </p>
      <div style="display:flex; justify-content:center; gap:12px; flex-wrap:wrap;">
        <a href="/mapa" style="display:inline-block; padding:10px 20px; background:#38bdf8; color:#0f172a; font-weight:bold; border-radius:8px; text-decoration:none;">🗺️ Zpět na mapu</a>
        <a href="/ucet" style="display:inline-block; padding:10px 20px; background:#1e293b; color:#cbd5e1; border:1px solid #334155; font-weight:600; border-radius:8px; text-decoration:none;">⚙️ Nastavení účtu</a>
      </div>
    </div>
    """
    try:
        from main import render_public
        return render_public(unsub_html)
    except Exception:
        return unsub_html


@mapa_bp.route('/api/notifications/check_webhook', methods=['POST'])
def api_notif_check_webhook():
    """Otestuje Discord Webhook URL odesláním testovací zprávy."""
    cookie_token = request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
    authed = False
    db = get_db_client()
    if cookie_token and db:
        u = find_user_by_session_token(db, cookie_token)
        if u and not u.get("is_banned") and not u.get("is_deleted"):
            authed = True
    if not authed and session.get('logged_in'):
        authed = True
    if not authed:
        return jsonify({"status": "error", "message": "Musíš být přihlášen/a"}), 401
    data = request.get_json(silent=True) or {}
    webhook_url = str(data.get("webhook_url", "")).strip()
    if not webhook_url.startswith("https://discord.com/api/webhooks/"):
        return jsonify({"status": "error", "message": "Neplatná Discord Webhook URL"}), 400
    test_embed = {
        "title": "✅ Test notifikace – OIS IDPK",
        "description": "Webhook funguje správně! Notifikace o autobusech budou doručeny na tento kanál.",
        "color": 0x10b981,
        "footer": {"text": "OIS IDPK Notifikace"},
    }
    ok = _send_discord_webhook(webhook_url, test_embed)
    if ok:
        return jsonify({"status": "success", "message": "Testovací zpráva odeslána!"})
    else:
        return jsonify({"status": "error", "message": "Webhook nefunguje nebo je URL neplatná"}), 400


def start_map_background_task():
    threading.Thread(target=background_map_worker, daemon=True).start()

# === FLASK ROUTES ===

MAPA_NOTICES_CODE = '''
<style>
#ois-notices{position:fixed;left:0;right:0;top:var(--notify-top,76px);z-index:9999;display:flex;flex-direction:column;align-items:center;gap:10px;padding:0 12px;pointer-events:none}
.nt{--nc:#38d6ff;position:relative;display:flex;align-items:center;gap:14px;width:100%;max-width:940px;padding:14px 16px 14px 14px;border-radius:22px;overflow:hidden;pointer-events:auto;background:linear-gradient(135deg,color-mix(in srgb,var(--nc) 20%,rgba(8,13,34,.96)),rgba(8,13,34,.96) 62%);border:1px solid color-mix(in srgb,var(--nc) 55%,transparent);box-shadow:0 18px 50px rgba(0,0,0,.5),0 0 0 1px rgba(255,255,255,.04) inset,0 0 34px color-mix(in srgb,var(--nc) 22%,transparent);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);animation:ntIn .7s cubic-bezier(.2,.7,.2,1) both}
.nt.out{animation:ntOut .45s cubic-bezier(.2,.7,.2,1) forwards}
@keyframes ntIn{0%{opacity:0;transform:translateY(-36px) scale(.94)}60%{transform:translateY(5px) scale(1.01)}100%{opacity:1;transform:none}}
@keyframes ntOut{to{opacity:0;transform:translateY(-22px) scale(.96);max-height:0;padding-top:0;padding-bottom:0;margin-top:-10px}}
.nt.info{--nc:#38d6ff}.nt.success{--nc:#35d07f}.nt.warning{--nc:#ffc933}.nt.danger{--nc:#ff6b6b}.nt.maintenance{--nc:#ffc933}.nt.rebuild{--nc:#2f6bff}.nt.build{--nc:#a98bff}
.nt-ic{flex:none;position:relative;width:46px;height:46px;border-radius:15px;display:flex;align-items:center;justify-content:center;background:color-mix(in srgb,var(--nc) 22%,transparent);color:var(--nc)}
.nt-ic::after{content:"";position:absolute;inset:-4px;border-radius:19px;border:2px solid var(--nc);opacity:0;animation:ntRing 2.6s ease-out infinite}
@keyframes ntRing{0%{opacity:.6;transform:scale(.9)}100%{opacity:0;transform:scale(1.25)}}
.nt-ic svg{width:25px;height:25px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.nt.build .nt-ic svg{animation:ntDown 1.6s ease-in-out infinite}
@keyframes ntDown{50%{transform:translateY(3px)}}
.nt.rebuild .nt-ic svg{animation:ntSpin 3.4s linear infinite}
.nt.maintenance .nt-ic svg{animation:ntWrench 2.2s ease-in-out infinite;transform-origin:50% 50%}
.nt.warning .nt-ic svg,.nt.danger .nt-ic svg{animation:ntShake 3.2s ease-in-out infinite}
.nt.success .nt-ic svg path{stroke-dasharray:30;stroke-dashoffset:30;animation:ntDraw .7s .3s ease forwards}
@keyframes ntSpin{to{transform:rotate(360deg)}}
@keyframes ntWrench{50%{transform:rotate(-18deg)}}
@keyframes ntShake{0%,86%,100%{transform:none}90%{transform:rotate(-9deg)}94%{transform:rotate(9deg)}97%{transform:rotate(-5deg)}}
@keyframes ntDraw{to{stroke-dashoffset:0}}
.nt-b{flex:1;min-width:0}
.nt-t{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:2px}
.nt-t b{font-size:1rem;letter-spacing:-.01em}
.nt-tag{padding:2px 9px;border-radius:999px;background:color-mix(in srgb,var(--nc) 24%,transparent);color:var(--nc);font-size:.66rem;font-weight:800;letter-spacing:.12em;text-transform:uppercase}
.nt-p{color:#c9d5f2;font-size:.9rem;line-height:1.45;overflow-wrap:anywhere}
.nt-cd{display:inline-flex;align-items:center;gap:6px;margin-top:7px;padding:4px 11px;border-radius:999px;background:rgba(255,255,255,.08);font-size:.8rem;font-weight:700;font-variant-numeric:tabular-nums}
.nt-cd i{width:7px;height:7px;border-radius:50%;background:var(--nc);box-shadow:0 0 8px var(--nc);animation:ntBlink 1.4s infinite}
@keyframes ntBlink{50%{opacity:.3}}
.nt-go{flex:none;padding:9px 18px;border-radius:999px;background:var(--nc);color:#05070f;font-weight:800;font-size:.84rem;white-space:nowrap;transition:transform .25s ease,box-shadow .25s}
.nt-go:hover{transform:translateY(-2px);box-shadow:0 8px 22px color-mix(in srgb,var(--nc) 45%,transparent)}
.nt.rebuild .nt-go{color:#fff}
.nt-x{flex:none;width:34px;height:34px;border-radius:50%;background:rgba(255,255,255,.08);color:#c9d5f2;font-size:1.2rem;line-height:1;border:0;cursor:pointer;transition:transform .3s ease,background .25s}
.nt-x:hover{background:rgba(255,255,255,.18);transform:rotate(90deg)}
.nt-bar{position:absolute;left:0;right:0;bottom:0;height:5px;background:rgba(255,255,255,.06)}
.nt.build .nt-bar{background:linear-gradient(90deg,transparent,var(--nc),transparent);background-size:50% 100%;background-repeat:no-repeat;animation:ntSweep 1.6s linear infinite}
@keyframes ntSweep{from{background-position:-60% 0}to{background-position:160% 0}}
.nt.maintenance .nt-bar{background:repeating-linear-gradient(135deg,#ffc933 0 12px,#1a1300 12px 24px);background-size:34px 34px;animation:ntStripes 1.1s linear infinite;opacity:.9}
@keyframes ntStripes{to{background-position:34px 0}}
.nt.rebuild .nt-bar i{display:block;height:100%;width:var(--p,38%);border-radius:0 5px 5px 0;background:linear-gradient(90deg,#2f6bff,#38d6ff);position:relative;overflow:hidden;transition:width .8s ease}
.nt.rebuild .nt-bar i::after{content:"";position:absolute;top:0;bottom:0;left:-40%;width:40%;background:linear-gradient(100deg,transparent,rgba(255,255,255,.55),transparent);animation:ntShine 1.8s infinite}
.nt.rebuild .nt-bar.ind i{width:35%;animation:ntInd 2.2s ease-in-out infinite alternate}
@keyframes ntShine{to{left:140%}}@keyframes ntInd{to{margin-left:65%}}
.nt.tochip{animation:ntToChip .55s ease forwards;transform-origin:100% 0}
@keyframes ntToChip{to{opacity:0;transform:translateX(35vw) scale(.12)}}
.nt-chip{pointer-events:auto;align-self:flex-end;display:inline-flex;align-items:center;gap:8px;margin-right:2px;padding:8px 14px 8px 10px;border-radius:999px;background:rgba(8,13,34,.95);border:1px solid color-mix(in srgb,#a98bff 60%,transparent);color:#d8caff;font-weight:800;font-size:.8rem;font-variant-numeric:tabular-nums;box-shadow:0 10px 30px rgba(0,0,0,.5),0 0 22px rgba(169,139,255,.3);animation:ntChip .6s ease both;transition:transform .25s ease}
.nt-chip:hover{transform:scale(1.06)}
.nt-chip svg{width:22px;height:22px;fill:none;stroke:#a98bff;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;animation:ntDown 1.6s ease-in-out infinite}
@keyframes ntChip{from{opacity:0;transform:translateX(60px) scale(.4)}}
@media(max-width:620px){
  #ois-notices{padding:0 8px}
  .nt{flex-wrap:wrap;gap:10px 12px;padding:12px;border-radius:20px}
  .nt-b{flex-basis:calc(100% - 118px)}
  .nt-go{order:5;flex:1 1 100%;text-align:center}
}
</style>
<div id="ois-notices" aria-live="polite" role="region" aria-label="Oznámení"></div>
<script>
(function(){
  const KEY='ois-notice-dismissed',ORDER={build:6,danger:5,maintenance:4,rebuild:3,warning:2,info:1,success:0};
  const TAGS={warning:'Upozornění',danger:'Výpadek',rebuild:'Průběh',maintenance:'Údržba',info:'Novinka',success:'Funkční',build:'Automatická zpráva'};
  const BUILD_TEXT={
    map:{title:'Probíhá aktualizace mapy',text:'Po nasazení nové verze se mapa načítá. Několik minut mohou být zobrazená data neúplná nebo nepřesná.'},
    other:{title:'Probíhá aktualizace',text:'Po nasazení nové verze se ještě načítají některá data. Za okamžik se zobrazení ustálí.'}};
  const BUILD_MAP_MS=10*60*1000,BUILD_OTHER_MS=30*1000,BUILD_COLLAPSE_MS=10*1000;
  const isMapPage=()=>/^\\/mapa(_admin)?(\\/|$)/.test(location.pathname);
  const buildEnd=n=>Date.parse(n.startedAt)+(isMapPage()?BUILD_MAP_MS:BUILD_OTHER_MS);
  const ICON={
    info:'<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
    success:'<circle cx="12" cy="12" r="9"/><path d="M8 12.5l3 3 5-6"/>',
    warning:'<path d="M12 3.5l9.5 16.5h-19z"/><path d="M12 10v5M12 17.6h.01"/>',
    danger:'<circle cx="12" cy="12" r="9"/><path d="M15 9l-6 6M9 9l6 6"/>',
    maintenance:'<path d="M14.7 6.3a4 4 0 00-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 005.4-5.4l-2.6 2.6-2.4-.6-.6-2.4z"/>',
    build:'<path d="M7 18a4 4 0 01-.5-7.97A6 6 0 0118 9.5a4.25 4.25 0 01-.5 8.5"/><path d="M12 11v7M9 15l3 3 3-3"/>',
    rebuild:'<path d="M20 11a8 8 0 00-14.9-3M4 4v4h4M4 13a8 8 0 0014.9 3M20 20v-4h-4"/>'
  };
  const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const host=()=>document.getElementById('ois-notices');
  let LIST=[];
  function dismissed(){try{return JSON.parse(localStorage.getItem(KEY)||'{}')}catch(e){return{}}}
  function saveDismiss(id,v){try{const d=dismissed();d[id]=v||1;localStorage.setItem(KEY,JSON.stringify(d))}catch(e){}}
  function plural(n,a,b,c){return n+' '+(n===1?a:n<5?b:c)}
  function span(ms){const m=Math.max(1,Math.round(ms/60000));
    if(m<60)return plural(m,'minuta','minuty','minut');
    const h=Math.floor(m/60);if(h<24)return plural(h,'hodina','hodiny','hodin')+(m%60?' '+(m%60)+' min':'');
    return plural(Math.floor(h/24),'den','dny','dní')}
  function mmss(ms){const s=Math.max(0,Math.ceil(ms/1000));return s>=60?Math.floor(s/60)+':'+('0'+(s%60)).slice(-2):s+' s'}
  function countdown(n){
    if(n.type==='build')return 'Ještě '+mmss(buildEnd(n)-Date.now());
    if(n.type!=='maintenance'||!n.startsAt)return'';
    const now=Date.now(),s=Date.parse(n.startsAt),e=n.endsAt?Date.parse(n.endsAt):0;
    if(now<s)return 'Začne za '+span(s-now);
    if(e&&now<e)return 'Probíhá, zbývá '+span(e-now);
    return 'Probíhá';
  }
  function matchesPage(targets){

    if(!targets||!Array.isArray(targets)||targets.length===0||targets.includes('all')||targets.includes('*'))return true;

    if(typeof CONFIG!=='undefined'&&CONFIG&&CONFIG.DEMO)return true;

    const curPath=(window.location.pathname||'/').toLowerCase().replace(/\\/+$/,'')||'/';

    let hashSec=(window.location.hash||'').toLowerCase().replace(/^#\\/?/,'').replace(/\\/+$/,'');

    if(hashSec==='home')hashSec='';

    const curHash=hashSec?('/'+hashSec):'';

    const eff=[];

    if(curPath==='/'&&curHash){eff.push(curHash)}else{eff.push(curPath);if(curHash&&curHash!==curPath)eff.push(curHash)}

    for(let t of targets){

      if(!t)continue;

      let tn=String(t).trim().toLowerCase();

      if(tn==='all'||tn==='*')return true;

      if(!tn.startsWith('/'))tn='/'+tn;

      tn=tn.replace(/\\/+$/,'')||'/';

      for(let ep of eff){

        if(ep===tn)return true;

        if(tn!=='/'&&ep.startsWith(tn+'/'))return true;

      }

    }

    return false;

  }

  function visible(){
    const now=Date.now(),d=dismissed();
    const H=host();
    return LIST.filter(n=>{

    if(!matchesPage(n.target_pages))return false;
      if(n.type==='build'){if(!n.startedAt||buildEnd(n)<now)return false;return true}
      if(n.endsAt&&Date.parse(n.endsAt)<now)return false;
      if(n.type!=='maintenance'&&n.startsAt&&Date.parse(n.startsAt)>now)return false;

      // Pokud uz je karta na strance zobrazena, nechat ji zobrazenou (nemazat po 1s)!
      if(H && H.querySelector('.nt[data-id="'+CSS.escape(n.id)+'"]')) return true;

      const freq=n.frequency||'always';
      if(freq==='once'){
        try{if(localStorage.getItem('ois-notice-seen-'+n.id)>=(n.version||1))return false}catch(_){}
      }else if(freq==='session'){
        try{if(sessionStorage.getItem('ois-notice-session-'+n.id))return false}catch(_){}
      }else if(freq==='daily'){
        try{
          const last=parseInt(localStorage.getItem('ois-notice-daily-'+n.id)||'0',10);
          if(now-last<86400000)return false;
        }catch(_){}
      }

      if(n.dismissible!==false&&d[n.id]!=null&&d[n.id]>=(n.version||1))return false;
      return true}).sort((a,b)=>(b.priority||0)-(a.priority||0)||(ORDER[b.type]||0)-(ORDER[a.type]||0));
  }
  function scheduleCollapse(el){clearTimeout(el._ct);el._ct=setTimeout(()=>collapse(el),BUILD_COLLAPSE_MS)}
  function collapse(el){
    if(!el.isConnected||el._chip)return;
    el.classList.add('tochip');
    setTimeout(()=>{
      if(!el.isConnected)return;el.style.display='none';
      const c=document.createElement('button');c.type='button';c.className='nt-chip';c.setAttribute('aria-label','Zobrazit automatickou zpr\u00e1vu');
      c.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true">'+ICON.build+'</svg><span class="chip-t">'+esc(mmss(buildEnd(el._n)-Date.now()))+'</span>';
      c.addEventListener('click',()=>{c.remove();el._chip=null;el.classList.remove('tochip');el.style.display='';el.style.animation='none';void el.offsetWidth;el.style.animation='';scheduleCollapse(el)});
      el.after(c);el._chip=c},560);
  }
  function buildEl(n){
    const el=document.createElement('div'),t=ORDER[n.type]!=null?n.type:'info';
    el.className='nt '+t;el.dataset.id=n.id;el.setAttribute('role',t==='danger'?'alert':'status');
    if(t==='build'){const b=BUILD_TEXT[isMapPage()?'map':'other'];n=Object.assign({},n,{title:n.title||b.title,text:n.text||b.text,dismissible:false})}

    function markDismissed(){
      saveDismiss(n.id, n.version||1);
      const freq=n.frequency||'always';
      if(freq==='once'){try{localStorage.setItem('ois-notice-seen-'+n.id,n.version||1)}catch(_){}}
      else if(freq==='session'){try{sessionStorage.setItem('ois-notice-session-'+n.id,'1')}catch(_){}}
      else if(freq==='daily'){try{localStorage.setItem('ois-notice-daily-'+n.id,Date.now())}catch(_){}}
    }

    // Po 5 sekundách aktivního prohlížení zaznamenat zobrazení pro freq once/session/daily (nemaze kartu na teto strance)
    setTimeout(()=>{
      const freq=n.frequency||'always';
      if(freq==='once'){try{localStorage.setItem('ois-notice-seen-'+n.id,n.version||1)}catch(_){}}
      else if(freq==='session'){try{sessionStorage.setItem('ois-notice-session-'+n.id,'1')}catch(_){}}
      else if(freq==='daily'){try{localStorage.setItem('ois-notice-daily-'+n.id,Date.now())}catch(_){}}
    }, 5000);

    const beh=n.dismiss_behavior||(n.dismissible===false?'permanent':'close_btn');
    const showClose=(beh==='close_btn'||beh==='both'||(n.dismissible!==false&&beh!=='auto_10s'&&beh!=='permanent'));
    const autoHide=(beh==='auto_10s'||beh==='both');
    const autoHideSec=n.auto_hide_seconds||10;

    const cd=countdown(n),bar=t==='maintenance'?'<div class="nt-bar"></div>':t==='rebuild'?'<div class="nt-bar'+(n.progress==null?' ind':'')+'"><i'+(n.progress!=null?' style="--p:'+Math.max(4,Math.min(100,n.progress))+'%"':'')+'></i></div>':(t==='build'?'<div class="nt-bar"></div>':'');
    el.innerHTML='<div class="nt-ic"><svg viewBox="0 0 24 24" aria-hidden="true">'+ICON[t]+'</svg></div>'+
     '<div class="nt-b"><div class="nt-t"><b>'+esc(n.title)+'</b>'+'<span class="nt-tag">'+esc(n.tag||TAGS[t])+'</span>'+'</div>'+
     (n.text?'<div class="nt-p">'+esc(n.text)+'</div>':'')+(cd?'<div class="nt-cd"><i></i><span class="cdt">'+esc(cd)+'</span></div>':'')+'</div>'+
     (n.link&&n.link.url&&n.link.url.trim()?'<a class="nt-go" href="'+esc(n.link.url)+'">'+esc(n.link.label||'Zjistit více')+'</a>':'')+
     (showClose?'<button class="nt-x" type="button" aria-label="Zavřít">×</button>':'')+bar;
    el._n=n;
    const xb=el.querySelector('.nt-x');
    if(xb)xb.addEventListener('click',()=>{markDismissed();el.classList.add('out');setTimeout(()=>sync(),450)});

    if(autoHide){
      setTimeout(()=>{
        if(el.isConnected){
          markDismissed();
          el.classList.add('out');
          setTimeout(()=>{el.remove();sync();},450);
        }
      }, autoHideSec*1000);
    }

    if(t==='build'&&isMapPage())scheduleCollapse(el);
    return el;
  }
  function sync(){
    const H=host();if(!H)return;
    const vis=visible(),show=vis.slice(0,2),ids=show.map(n=>n.id);
    Array.from(H.children).forEach(ch=>{if(ch.classList.contains('nt-chip'))return;if(!ids.includes(ch.dataset.id))ch.remove()});
    show.forEach(n=>{
      let ex=H.querySelector('.nt[data-id="'+CSS.escape(n.id)+'"]');
      if(!ex){ex=buildEl(n);H.appendChild(ex)}
      else{
        ex._n=n;
        const cdt=ex.querySelector('.cdt');if(cdt)cdt.textContent=countdown(n);
        if(ex._chip){const ct=ex._chip.querySelector('.chip-t');if(ct)ct.textContent=mmss(buildEnd(n)-Date.now())}
      }
    });
  }
  async function poll(){
    try{
      const r=await fetch('/api/notices',{credentials:'include'});
      if(r.ok){const d=await r.json();if(Array.isArray(d.notices)){LIST=d.notices;sync()}}
    }catch(_){}
  }
  setInterval(()=>sync(),1000);
  setInterval(()=>poll(),30000);
  poll();
})();
</script>
'''

def _full_page(title, body_html, is_map=False):
    if is_map:
        body_html = MAPA_NOTICES_CODE + body_html
    extra = 'overflow:hidden;' if is_map else ''
    map_head = ""
    if is_map:
        map_head = """
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
  <link rel="stylesheet" href="https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.css"/>
  <link rel="stylesheet" href="https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.Default.css"/>
  <link rel="stylesheet" href="https://unpkg.com/leaflet-routing-machine@3.2.12/dist/leaflet-routing-machine.css"/>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css"/>
  <style>
    *{margin:0;padding:0;box-sizing:border-box;}
    html,body{width:100%;height:100%;overflow:hidden;background:#0f172a;color:white;}
    #map-wrap{position:fixed;top:0;left:0;width:100vw;height:100vh;}
    #map{position:absolute;top:0;left:0;width:100%;height:100%!important;min-height:100vh;z-index:1;}
  
@keyframes routeDrawLoop {
  0% { stroke-dashoffset: var(--r-len); }
  65% { stroke-dashoffset: 0; }
  100% { stroke-dashoffset: 0; }
}
.user-dropdown-menu {
    box-sizing: border-box !important;
    white-space: normal !important;
    height: auto !important;
}
@media (max-width: 768px) {
    .user-avatar-wrap { padding: 4px 10px 4px 4px !important; margin-left: 5px !important; }
    .user-avatar-wrap span { font-size: 11px !important; max-width: 70px !important; }
    .user-avatar-wrap .fa-user-circle { font-size: 30px !important; }
    .user-avatar-wrap > .user-avatar-circle,
    .user-avatar-wrap > div:not(.user-dropdown-menu) { width: 30px !important; height: 30px !important; }
    .user-dropdown-menu {
        width: 230px !important;
        max-width: 85vw !important;
        height: auto !important;
        right: 0 !important;
        left: auto !important;
        top: calc(100% + 8px) !important;
        padding: 14px !important;
        box-sizing: border-box !important;
        white-space: normal !important;
        word-break: normal !important;
        z-index: 9999 !important;
    }
}
</style>"""
    page_title = "Živá Interaktivní Mapa Autobusů IDPK | DataCoreBot" if is_map else f"{title} | OIS IDPK"
    host = request.headers.get('X-Forwarded-Host') or request.host or ''
    base = 'https://mapaidpk.net' if 'mapaidpk' in host.lower() else 'https://datacorebot.koyeb.app'
    canonical_url = f"{base}/mapa" if is_map else f"{base}{request.path}"
    canonical_tag = f'<link rel="canonical" href="{canonical_url}">'
    meta_desc = '<meta name="description" content="Živá interaktivní mapa autobusů IDPK v reálném čase od DataCoreBot. GPS poloha vozidel, zpoždění, linky a vozovny v Plzeňském kraji.">' if is_map else ''
    og_tags = (
        f'<meta property="og:title" content="{page_title}">\n'
        '<meta property="og:description" content="Sledujte autobusy IDPK v reálném čase na interaktivní mapě s GPS polohou, zpožděním a trasami spojů.">\n'
        '<meta property="og:type" content="website">\n'
        f'<meta property="og:url" content="{canonical_url}">\n'
        f'<meta property="og:image" content="{base}/static/img/datacorebot_pf-lepsi.png">\n'
        '<meta name="twitter:card" content="summary_large_image">'
    ) if is_map else ''
    json_ld = f'''<script type="application/ld+json">
{{
  "@context": "https://schema.org",
  "@type": "WebApplication",
  "name": "Živá Interaktivní Mapa Autobusů IDPK",
  "url": "{canonical_url}",
  "applicationCategory": "MapApplication",
  "author": {{
    "@type": "Person",
    "name": "marekk_czz",
    "alternateName": "DataCoreBot"
  }},
  "description": "Živá interaktivní mapa spojů IDPK v reálném čase od tvůrce DataCoreBot."
}}
</script>''' if is_map else ''
    resp = Response(
        f"""<!DOCTYPE html>
<html lang="cs" style="background:#0f172a;">
<head>
<title>{page_title}</title>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{canonical_tag}
{meta_desc}
{og_tags}
{json_ld}
{map_head}
</head>
<body style="background:#0f172a;color:white;{extra}margin:0;padding:0;">{body_html}</body>
</html>""", mimetype='text/html')
    if is_map:
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
    return resp


def is_admin_bypass_active():
    """Ověří, zda má přihlášený administrátor aktivní Admin Web Bypass."""
    try:
        from main import is_admin_bypass_active as _m_bypass
        return bool(_m_bypass())
    except Exception:
        return bool(session.get('logged_in') or session.get('admin_web_bypass'))


_AD_BTN_NORMAL = '<a href="/mapa_admin" class="n-btn n-ad">🔧 AD</a>'
_AD_BTN_ADMIN  = '<a href="/mapa" class="n-btn n-back">⬅️ Zp\u011bt</a>'


def _get_avatar_html(req):
    u = None
    # 1. Zkusit standardně přihlášeného uživatele z main
    try:
        from main import get_current_authenticated_user
        u = get_current_authenticated_user()
    except Exception:
        pass

    # 2. Zkusit session (pokud je přihlášen např. přes Discord, Dashboard nebo e-mail)
    if not u and session.get('logged_in'):
        did = str(session.get('discord_id') or "")
        nick = session.get('discord_nick') or session.get('nick') or "Uživatel"
        email = session.get('email') or ""
        avatar = session.get('avatar_url') or session.get('discord_avatar') or ""
        if not avatar and did and HAS_SUPABASE:
            try:
                db = get_db_client()
                if db:
                    res = db.table("users").select("avatar_url, nick, email").eq("discord_id", did).execute().data
                    if res:
                        avatar = res[0].get("avatar_url") or avatar
                        nick = res[0].get("nick") or nick
                        email = res[0].get("email") or email
            except Exception:
                pass
        u = {
            "nick": nick,
            "email": email,
            "discord_id": did,
            "avatar_url": avatar
        }

    # 3. Zkusit web nebo admin session token v cookies
    if not u:
        cookie_token = req.cookies.get('web_session_token') or req.cookies.get('admin_session_token')
        if cookie_token and HAS_SUPABASE:
            try:
                db = get_db_client()
                if db:
                    u = find_user_by_session_token(db, cookie_token)
            except Exception:
                pass

    if u:
        try:
            raw_av = str(u.get('avatar_url') or '').strip()
            avatar_src = raw_av if raw_av.startswith(('https://', 'http://', '/', 'data:image/')) else ''
            img_tag = f'<img src="{html.escape(avatar_src, quote=True)}" style="width:100%; height:100%; object-fit:cover;">' if avatar_src else '<i class="fas fa-user-circle" style="color:#94a3b8; font-size:44px;"></i>'
            display_name = html.escape(str(u.get('nick') or u.get('email') or 'Uživatel'), quote=True)
            safe_email = html.escape(str(u.get('email') or 'Neznámý e-mail'), quote=True)
            raw_did = str(u.get('discord_id') or '').strip()
            discord_id_text = f"<br>Discord ID: {html.escape(raw_did, quote=True)}" if raw_did and raw_did != 'čeká na odpověd' else ""
            
            return f"""
            <div class="user-avatar-wrap" style="position:relative; margin-left:15px; cursor:pointer; display:flex; align-items:center; gap:10px; background:rgba(255,255,255,0.05); padding:5px 15px 5px 5px; border-radius:30px; border:1px solid #334155; transition:0.3s;" onclick="toggleUserDropdown(this, event);" onmouseover="this.style.borderColor='#38bdf8'; this.style.boxShadow='0 0 10px rgba(56,189,248,0.5)';" onmouseout="this.style.borderColor='#334155'; this.style.boxShadow='none';">
              <div class="user-avatar-circle" style="width:40px; height:40px; border-radius:50%; background:rgba(255,255,255,0.1); border:2px solid #38bdf8; display:flex; align-items:center; justify-content:center; overflow:hidden; box-shadow: 0 0 10px rgba(56,189,248,0.5); flex-shrink:0;">
                {img_tag}
              </div>
              <span style="color:white; font-weight:bold; font-size:14px; max-width:120px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">{display_name}</span>
              
              <div class="user-dropdown-menu" onclick="event.stopPropagation();" style="display:none; position:absolute; top:calc(100% + 10px); right:0; background:rgba(15,23,42,0.95); backdrop-filter:blur(10px); border:1px solid #334155; border-radius:10px; width:220px; box-shadow: 0 5px 20px rgba(0,0,0,0.8); z-index:9000; padding:15px; text-align:left; box-sizing:border-box;">
                <div style="color:white; font-size:14px; font-weight:bold; margin-bottom:5px;">{display_name}</div>
                <div style="color:#94a3b8; font-size:11px; margin-bottom:15px; word-break:break-all;">{safe_email}{discord_id_text}</div>
                <a href="/ucet" style="display:block; width:100%; box-sizing:border-box; background:#38bdf8; color:black; text-align:center; padding:8px; border-radius:6px; text-decoration:none; font-weight:bold; margin: 0 0 8px 0; white-space:nowrap;"><i class="fas fa-cog"></i> Můj Účet</a>
                <button onclick="fetch('/api/auth/logout', {{method:'POST'}}).then(()=>location.reload())" style="display:block; width:100%; box-sizing:border-box; background:rgba(239,68,68,0.2); color:#ef4444; border:1px solid #ef4444; padding:8px; border-radius:6px; cursor:pointer; font-weight:bold; transition:0.2s; margin:0; white-space:nowrap;" onmouseover="this.style.background='#ef4444'; this.style.color='white';" onmouseout="this.style.background='rgba(239,68,68,0.2)'; this.style.color='#ef4444';"><i class="fas fa-sign-out-alt"></i> Odhlásit se</button>
              </div>
            </div>
            <script>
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
            """
        except:
            pass
            
    return """
    <a href="/login" class="user-avatar-wrap" style="margin-left:15px; text-decoration:none; display:flex; align-items:center; gap:10px; background:rgba(255,255,255,0.05); padding:5px 15px 5px 5px; border-radius:30px; border:1px solid #334155; transition:0.3s;" onmouseover="this.style.borderColor='#38bdf8'; this.style.boxShadow='0 0 10px rgba(56,189,248,0.5)';" onmouseout="this.style.borderColor='#334155'; this.style.boxShadow='none';">
      <div class="user-avatar-circle" style="width:40px; height:40px; border-radius:50%; background:rgba(255,255,255,0.1); border:1px solid #94a3b8; display:flex; align-items:center; justify-content:center; overflow:hidden; transition:0.3s; flex-shrink:0;">
        <i class="fas fa-user-circle" style="color:#94a3b8; font-size:44px;"></i>
      </div>
      <span style="color:#94a3b8; font-weight:bold; font-size:14px;">Přihlásit se</span>
    </a>
    """

@mapa_bp.route('/old/mapa')
def stranka_old_mapa():
    if not session.get('logged_in') and not is_admin_bypass_active():
        return redirect('/', code=302)
    return stranka_mapa()

@mapa_bp.route('/mapa')
def stranka_mapa():
    try:
        from main import get_db
        db = get_db()
        if db:
            s_data = db.table('settings').select('setting_value').eq('setting_key', 'map_enabled').execute().data
            if s_data and str(s_data[0]['setting_value']).lower() == 'false':
                from html_templates import HTML_MAP_OFFLINE
                return render_template_string(HTML_MAP_OFFLINE)
    except:
        pass

    avatar_html = _get_avatar_html(request)
    _is_adm, _ = _check_admin_request('admin')
    is_admin_logged = bool(_is_adm or is_admin_bypass_active())
    ad_btn = _AD_BTN_NORMAL if is_admin_logged else ''
    html = HTML_MAPA.replace('__ADMIN_BANNER__', '').replace('__IS_ADMIN__', 'false').replace('__AD_BTN__', ad_btn).replace('__AVATAR__', avatar_html)
    return _full_page("Mapa", html, is_map=True)


@mapa_bp.route('/mapa_admin')
@mapa_bp.route('/admin_mapa')
def stranka_mapa_admin():
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return redirect('/dashboard')
    mode_label = "PVVD IDPK" if POSITION_SOURCE_MODE == "pvvd" else "Arriva Live"
    mode_color = "#38bdf8" if POSITION_SOURCE_MODE == "pvvd" else "#34d399"
    mode_border = "rgba(56,189,248,0.3)" if POSITION_SOURCE_MODE == "pvvd" else "rgba(16,185,129,0.3)"
    mode_bg = "rgba(56,189,248,0.1)" if POSITION_SOURCE_MODE == "pvvd" else "rgba(16,185,129,0.15)"
    admin_banner = (
        '<div style="position:relative;margin-top:58px;padding:4px;text-align:center;">'
        '<span style="display:inline-block;background:rgba(56,189,248,0.1);color:#38bdf8;'
        'padding:3px 14px;border-radius:20px;font-size:11px;font-weight:bold;'
        'border:1px solid rgba(56,189,248,0.3);">Admin mapa \u2014 moderace zapnut\u00e1</span>'
        f'<span style="display:inline-block;margin-left:8px;background:{mode_bg};color:{mode_color};'
        f'padding:3px 12px;border-radius:20px;font-size:11px;font-weight:bold;'
        f'border:1px solid {mode_border};">Zdroj GPS: {mode_label}</span>'
        '</div>'
    )
    avatar_html = _get_avatar_html(request)
    html = HTML_MAPA.replace('__ADMIN_BANNER__', admin_banner).replace('__IS_ADMIN__', 'true').replace('__AD_BTN__', _AD_BTN_ADMIN).replace('__AVATAR__', avatar_html)
    return _full_page("Admin Mapa", html, is_map=True)


@mapa_bp.route('/api/admin/map_action', methods=['POST'])
def api_admin_map_action():
    is_admin, admin_name = _check_admin_request()
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401
    admin_name = admin_name or "marekk_czz"
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    bus_id = str(data.get("bus_id", ""))

    if bus_id not in GLOBAL_BUS_CACHE:
        if action == "delete":
            return jsonify({"status": "success"})
        return jsonify({"status": "error", "message": "Bus nenalezen v cache"})

    c = GLOBAL_BUS_CACHE[bus_id]

    if action == "delete":
        ADMIN_DELETED_BUSES[bus_id] = c.get("line", "")
        if bus_id in DEPOT_ACTIVE_SESSIONS:
            _depot_close(DEPOT_ACTIVE_SESSIONS[bus_id], get_prague_iso(), c)
        del GLOBAL_BUS_CACHE[bus_id]
        try:
            from main import send_log
            send_log("🗑️ Skrytí Autobusu z Mapy", f"**Administrátor:** {admin_name}\n**MAP ID:** {bus_id}\n**Linka:** {c.get('line') or '-'}", 0xef4444)
        except Exception: pass

    elif action == "set_type":
        new_type = re.sub(r'[<>"\'`&\\]', '', str(data.get("vehicle_type") or "")).strip().rstrip("*").strip()[:60]
        reg = FUSION_ENGINE.registry_by_pvvd.get(bus_id) or {}
        if new_type:
            MANUAL_VEHICLE_TYPES[bus_id] = new_type
            c["vehicle_type"] = reg["vehicle_type"] = f"{new_type} *"
        else:
            # Prázdný typ = zrušit ruční úpravu a znovu načíst typ z PVVD
            MANUAL_VEHICLE_TYPES.pop(bus_id, None)
            c["vehicle_type"] = reg["vehicle_type"] = ""
            c["tt_last_fetch"] = None
            queue_tt_fetch(0, bus_id, c)
        if not bus_id.startswith("-"):  # dočasné ID cizího spoje nemá smysl ukládat
            from cloudflare_d1 import get_d1_client as get_d1
            key = f"manual_type_{bus_id}"
            if new_type:
                get_d1().execute_durable("INSERT OR REPLACE INTO settings (setting_key, setting_value) VALUES (?, ?)", [key, new_type])
            else:
                get_d1().execute_durable("DELETE FROM settings WHERE setting_key = ?", [key])
        _persist_bus_admin_state(bus_id, c)
        try:
            from main import send_log
            send_log("🚌 Úprava typu autobusu", f"**Administrátor:** {admin_name}\n**MAP ID:** {bus_id}\n**Typ:** {new_type or 'zpět podle PVVD'}", 0x38bdf8)
        except Exception: pass
        return jsonify({"status": "success", "message": f"Typ uložen: {new_type} *" if new_type else "Ruční typ zrušen, načítám z PVVD."})

    elif action == "edit_spz":
        new_spz = str(data.get("spz", "")).strip()
        if new_spz.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", ""):
            return jsonify({"status": "error", "message": "Nelze nastavit admin-ověření pro Neznámou SPZ! Pro odstranění SPZ použijte tlačítko Vymazat SPZ."}), 400
        if new_spz:
            old_spz = c.get("spz")
            c["spz"] = new_spz
            bind_bus_to_spz_metadata(c, new_spz)
            c["spz_locked"] = True
            c["spz_verified"] = True
            c["manual_spz"] = True
            c["admin_spz_verified"] = True
            c["is_locked_by_admin"] = True
            c["admin_flag"] = True
            c["investigating"] = False
            c["spz_frozen"] = True
            
            try:
                new_norm = normalize_spz_key(new_spz)
                if new_norm:
                    # Uvolnit případné neuzamčené duplicity této SPZ u jiných vozů, aby se nevrátila po restartu
                    for obid, oc in safe_bus_cache_items():
                        if str(obid) != str(bus_id) and normalize_spz_key(oc.get("spz")) == new_norm:
                            if not (oc.get("admin_spz_verified") or oc.get("is_locked_by_admin") or str(obid) in ADMIN_SPZ_LOCKS):
                                oc["spz"] = "Aktivní hledání"
                                oc["spz_verified"] = False
                                oc["spz_locked"] = False
                    for rpid, rrec in list(FUSION_ENGINE.registry_by_pvvd.items()):
                        if str(rpid) != str(bus_id) and isinstance(rrec, dict) and normalize_spz_key(rrec.get("spz")) == new_norm:
                            if str(rpid) not in ADMIN_SPZ_LOCKS:
                                rrec.pop("locked_spz", None)
                                rrec["spz"] = None
                                rrec["spz_verified"] = False
                    for ppid, prec in list(FUSION_ENGINE.parked_by_pvvd.items()):
                        if str(ppid) != str(bus_id) and isinstance(prec, dict) and normalize_spz_key(prec.get("spz")) == new_norm:
                            if str(ppid) not in ADMIN_SPZ_LOCKS:
                                prec.pop("locked_spz", None)
                                prec["spz"] = None
                    for p_key in list(FUSION_ENGINE.parked_by_spz.keys()):
                        if normalize_spz_key(p_key) == new_norm:
                            pk_rec = FUSION_ENGINE.parked_by_spz[p_key]
                            if str(pk_rec.get("pvvd_id", "")) != str(bus_id) and str(pk_rec.get("pvvd_id", "")) not in ADMIN_SPZ_LOCKS:
                                del FUSION_ENGINE.parked_by_spz[p_key]
                FUSION_ENGINE.registry_by_pvvd.setdefault(str(bus_id), {})["locked_spz"] = new_spz
                FUSION_ENGINE.registry_by_pvvd[str(bus_id)]["spz"] = new_spz
                FUSION_ENGINE.registry_by_pvvd[str(bus_id)]["spz_verified"] = True
                FUSION_ENGINE.save_state(force_db=True)
            except Exception:
                pass
            lock_obj = {
                "spz": new_spz,
                "admin_note": c.get("admin_note", ""),
                "admin_driver": c.get("admin_driver", ""),
                "is_locked_by_admin": True,
            }
            ADMIN_SPZ_LOCKS[str(bus_id)] = lock_obj
            ADMIN_SPZ_LOCKS[bus_id] = lock_obj
            _persist_bus_admin_state(bus_id, c)
            try:
                from cloudflare_d1 import get_d1_client as get_d1
                _d1 = get_d1()
                _d1.upsert("spz_registry", {
                    "bus_id": str(bus_id),
                    "spz": new_spz,
                    "spz_display": format_spz_display(new_spz),
                    "source": "admin_set",
                    "is_locked": 1,
                    "admin_note": c.get("admin_note", ""),
                    "admin_driver": c.get("admin_driver", ""),
                    "vehicle_type": c.get("vehicle_type", ""),
                    "confidence": 100,
                    "conflict_detected": 0,
                    "conflict_spz": "",
                    "updated_at": datetime.now(ZoneInfo("Europe/Prague")).isoformat(),
                    "updated_by": admin_name or "admin"
                }, "bus_id")
            except Exception as e_av:
                print(f"[D1-EDIT-SPZ] Chyba zápisu spz_registry: {e_av}", flush=True)

            log_spz_change(bus_id, old_spz, new_spz, reason="admin_edit", admin_note=c.get("admin_note", ""))
            try:
                from main import send_log
                send_log("🚌 Úprava SPZ Autobusu", f"**Administrátor:** {admin_name}\n**MAP ID:** {bus_id}\n**Nová SPZ:** {new_spz}\n**Původní SPZ:** {old_spz or 'Neznámá'}\n**Linka:** {c.get('line') or '-'}\n**Poznámka:** {c.get('admin_note') or '-'}", 0x38bdf8)
            except Exception: pass
            return jsonify({"status": "success", "message": f"SPZ {new_spz} byla úspěšně nastavena a uzamčena.", "spz": new_spz})

    elif action in ("clear_spz", "active_search_spz", "recheck_spz", "force_refresh", "reset_spz"):
        try:
            from cloudflare_d1 import get_d1_client as get_d1
            get_d1().execute("DELETE FROM spz_registry WHERE bus_id = ?", [str(bus_id)])
        except Exception: pass
        old_spz = c.get("spz") or "Aktivní hledání"
        c["spz"] = "Aktivní hledání"
        c["spz_locked"] = False
        c["spz_verified"] = False
        c["manual_spz"] = False
        c["admin_spz_verified"] = False
        c["is_locked_by_admin"] = False
        c["bug_locked"] = False
        c.pop("bug_lat", None)
        c.pop("bug_lng", None)
        c["spz_frozen"] = False
        c["spz_3factor"] = False
        c["admin_flag"] = False
        c["investigating"] = False
        c["spz_stable_ticks"] = 0
        c["spz_conflict_warn"] = False
        c["spz_last_audit_check"] = None
        
        ADMIN_SPZ_LOCKS.pop(bus_id, None)
        ADMIN_SPZ_LOCKS.pop(str(bus_id), None)
        try:
            ADMIN_SPZ_LOCKS.pop(int(bus_id), None)
        except Exception:
            pass
        try:
            FUSION_ENGINE.registry_by_pvvd.setdefault(str(bus_id), {}).pop("locked_spz", None)
            FUSION_ENGINE.registry_by_pvvd[str(bus_id)]["spz"] = None
            FUSION_ENGINE.save_state()
        except Exception:
            pass
        try:
            from local_db import local_spz_purge_invalid_admin
            local_spz_purge_invalid_admin(bus_id)
        except Exception:
            pass
        try:
            _db_av = get_db_client()
            if _db_av:
                _db_av.table("spz_cache").delete().eq("bus_id", str(bus_id)).execute()
        except Exception:
            pass

        WATCHED_SPZ_BUSES.add(str(bus_id))
        IGNORED_SPZ_ERRORS.discard(str(bus_id))
        _save_spz_settings()

        msg = f"Vůz #{bus_id}: SPZ byla vymazána a zámek odstraněn. Systém nyní sám najde správnou SPZ."
        log_spz_change(bus_id, old_spz, "Aktivní hledání", reason="admin_clear_spz", admin_note=f"Vymazání SPZ adminem {admin_name}")
        log_automation_action("spz_clear", bus_id, f"Admin {admin_name} vymazal SPZ u #{bus_id}", msg, spz="Aktivní hledání", line=c.get("line"))

        analyze_spz_anomalies_and_conflicts(auto_resolve=True)
        return jsonify({"status": "success", "message": msg, "spz": "Aktivní hledání"})

    elif action == "clear_driver":
        c["admin_driver"] = ""
        b_spz = c.get("spz")
        if b_spz and normalize_spz_key(b_spz):
            set_spz_metadata(b_spz, driver="", note=c.get("admin_note", ""), admin_nick=admin_name)
        for k_bid in (bus_id, str(bus_id)):
            if k_bid in ADMIN_SPZ_LOCKS:
                ADMIN_SPZ_LOCKS[k_bid]["admin_driver"] = ""
        _save_spz_settings()
        msg = f"Vůz #{bus_id}: Jméno řidiče bylo smazáno."
        return jsonify({"status": "success", "message": msg, "admin_driver": ""})

    elif action == "clear_note":
        c["admin_note"] = ""
        b_spz = c.get("spz")
        if b_spz and normalize_spz_key(b_spz):
            set_spz_metadata(b_spz, driver=c.get("admin_driver", ""), note="", admin_nick=admin_name)
        for k_bid in (bus_id, str(bus_id)):
            if k_bid in ADMIN_SPZ_LOCKS:
                ADMIN_SPZ_LOCKS[k_bid]["admin_note"] = ""
        _save_spz_settings()
        msg = f"Vůz #{bus_id}: Poznámka byla smazána."
        return jsonify({"status": "success", "message": msg, "admin_note": ""})

    elif action == "status_refresh":
        c["admin_status_override"] = None
        c["admin_color_override"] = None
        c["admin_lock_display"] = False
        c["bug_locked"] = False
        c.pop("bug_lat", None)
        c.pop("bug_lng", None)
        c["is_before_departure"] = False
        c["time_to_dep"] = 0
        c["_terminal_reached"] = False
        c["actual_start_time"] = None
        c["color_class"] = ""
        c["status"] = "Aktivní"

        if bus_id in ADMIN_SPZ_LOCKS:
            ADMIN_SPZ_LOCKS[bus_id].pop("color_class", None)

        try:
            lat = c.get("lat") or 0.0
            lng = c.get("lng") or 0.0
            depot_name, depot_color = _check_depot_zones(lat, lng) if (lat and lng) else (None, None)
            if depot_name:
                c["_in_depot"] = True
                c["_depot_name"] = depot_name
                c["color_class"] = "bg-yellow"
                c["status"] = f"Vozovna: {depot_name}"
            else:
                c["_in_depot"] = False
                c["_depot_name"] = None
                delay_sec = c.get("delay_sec")
                if delay_sec is None:
                    try:
                        delay_sec = int(c.get("delay") or 0)
                    except Exception:
                        delay_sec = 0
                if delay_sec <= -120:
                    c["color_class"] = "bg-darkblue"
                    c["status"] = "Jede s náskokem"
                elif delay_sec <= 240:
                    c["color_class"] = "bg-green"
                    c["status"] = "Jede včas"
                else:
                    c["color_class"] = "bg-red"
                    c["status"] = f"Zpoždění {delay_sec // 60} min"
        except Exception as e_sr:
            print(f"[STATUS-REFRESH] Chyba přepočtu: {e_sr}", flush=True)

        msg = f"Vůz #{bus_id}: Barva a status byly úspěšně obnoveny ({c.get('status')})."
        log_automation_action("status_refresh", bus_id, f"Admin {admin_name} provedl Status Refresh vozu #{bus_id}", msg, line=c.get("line"))
        return jsonify({"status": "success", "message": msg, "status_text": c.get("status"), "color_class": c.get("color_class")})

    elif action == "edit_status":
        new_st = str(data.get("status", "")).strip()
        new_col = str(data.get("color_class", "")).strip()
        if new_st:
            c["status"] = new_st
            c["admin_status_override"] = new_st
            c["admin_lock_display"] = True
            try:
                from main import send_log
                send_log("⚙️ Změna Stavu Autobusu", f"**Administrátor:** {admin_name}\n**MAP ID:** {bus_id}\n**Nový stav:** {new_st}", 0x38bdf8)
            except Exception: pass
        if new_col and new_col not in ("", "\u2500\u2500"):
            c["color_class"] = new_col
            c["admin_color_override"] = new_col
            c["admin_lock_display"] = True

    elif action == "set_admin_flag":
        c["admin_flag"] = bool(data.get("flag", False))

    elif action == "edit_all":
        new_st = str(data.get("status", "")).strip()
        new_col = str(data.get("color_class", "")).strip()
        new_note = str(data.get("note", "")).strip()
        new_driver = str(data.get("driver", "")).strip()
        permanent = bool(data.get("permanent", False))
        new_spz = str(data.get("spz", "")).strip()

        if new_spz and normalize_spz_key(new_spz):
            bus_spz = format_spz_display(new_spz) or new_spz
            c["spz"] = bus_spz
        else:
            bus_spz = c.get("spz")

        if new_st:
            c["status"] = new_st
            c["admin_status_override"] = new_st
            c["admin_lock_display"] = True
        if new_col and new_col not in ("", "\u2500\u2500"):
            c["color_class"] = new_col
            c["admin_color_override"] = new_col
            c["admin_lock_display"] = True
        if new_note is not None:
            c["admin_note"] = new_note
        if new_driver is not None:
            c["admin_driver"] = new_driver
        c["admin_lock_permanent"] = permanent
        
        # Vázání řidiče a poznámky k SPZ (cestují s touto SPZ, SPZ vozu se NIKDY nemění!)
        if bus_spz and normalize_spz_key(bus_spz):
            c["spz"] = bus_spz
            c["spz_frozen"] = True
            c["spz_locked"] = True
            set_spz_metadata(bus_spz, driver=new_driver, note=new_note, admin_nick=admin_name)
            bind_bus_to_spz_metadata(c, bus_spz)
            try:
                FUSION_ENGINE.registry_by_pvvd.setdefault(str(bus_id), {})["locked_spz"] = bus_spz
                FUSION_ENGINE.registry_by_pvvd[str(bus_id)]["spz"] = bus_spz
                FUSION_ENGINE.save_state()
            except Exception:
                pass

            if permanent:
                c["admin_spz_verified"] = True
                c["is_locked_by_admin"] = True
                c["manual_spz"] = True
                c["admin_flag"] = True
                ADMIN_SPZ_LOCKS[str(bus_id)] = {
                    "spz": bus_spz,
                    "admin_note": new_note,
                    "admin_driver": new_driver,
                    "is_locked_by_admin": True,
                }
                ADMIN_SPZ_LOCKS[bus_id] = ADMIN_SPZ_LOCKS[str(bus_id)]
                if new_col and new_col not in ("", "\u2500\u2500"):
                    ADMIN_SPZ_LOCKS[str(bus_id)]["color_class"] = new_col
                _save_spz_settings()

        for k_bid in (bus_id, str(bus_id)):
            if k_bid in ADMIN_SPZ_LOCKS:
                ADMIN_SPZ_LOCKS[k_bid]["admin_note"] = new_note
                ADMIN_SPZ_LOCKS[k_bid]["admin_driver"] = new_driver
                if new_col and new_col not in ("", "\u2500\u2500"):
                    ADMIN_SPZ_LOCKS[k_bid]["color_class"] = new_col
        _persist_bus_admin_state(bus_id, c)

        # Záznam do logu dashboardu (Bod 7)
        if new_driver:
            log_automation_action(
                "driver_assigned",
                bus_id,
                f"Admin {admin_name} přiřadil řidiče '{new_driver}' k vozu #{bus_id}",
                f"Řidič '{new_driver}' spojen s SPZ '{bus_spz or 'neznámá'}' vozu #{bus_id}.",
                spz=bus_spz,
                line=c.get("line")
            )
        else:
            log_automation_action(
                "driver_cleared",
                bus_id,
                f"Admin {admin_name} odebral řidiče u vozu #{bus_id}",
                f"Řidič byl odebrán u SPZ '{bus_spz or 'neznámá'}' vozu #{bus_id}.",
                spz=bus_spz,
                line=c.get("line")
            )
        if new_note:
            log_automation_action(
                "note_saved",
                bus_id,
                f"Admin {admin_name} uložil poznámku k vozu #{bus_id}",
                f"Poznámka: {new_note} (SPZ: {bus_spz or 'neznámá'})",
                spz=bus_spz,
                line=c.get("line")
            )

    elif action == "mark_bug":
        # Pokud již je vůz označen jako BUG, kliknutí funguje jako toggle pro zrušení BUG stavu
        if c.get("bug_locked") or c.get("color_class") == "bg-bug":
            c["bug_locked"] = False
            c.pop("bug_lat", None)
            c.pop("bug_lng", None)
            c["spz_frozen"] = False
            c["color_class"] = "bg-green"
            c["status"] = "Jízda"
            _persist_bus_admin_state(bus_id, c)
            msg = f"Vůz #{bus_id}: Označení BUG bylo zrušeno adminem {admin_name}."
            log_automation_action("unmark_bug", bus_id, f"Admin {admin_name} zrušil BUG u #{bus_id}", msg, line=c.get("line"))
            return jsonify({"status": "success", "message": msg, "status_text": c.get("status"), "color_class": c.get("color_class")})
        else:
            # Admin ručně označí bus jako BUG (nereálná poloha / ghost na mapě)
            c["bug_locked"] = True
            c["bug_lat"] = c.get("lat")
            c["bug_lng"] = c.get("lng")
            c["color_class"] = "bg-bug"
            c["status"] = "BUG / Nereálná poloha (označeno adminem)"
            c["spz_frozen"] = True  # zamraz SPZ aby se nesmazala
            c["spz_conflict_warn"] = False  # admin to vědomě označil, už není potřeba duplikát alert
            if c.get("admin_spz_verified") or str(bus_id) in ADMIN_SPZ_LOCKS or bus_id in ADMIN_SPZ_LOCKS:
                c["admin_spz_verified"] = False
                c["is_locked_by_admin"] = False
                c["admin_spz_bug"] = True
                ADMIN_SPZ_LOCKS.pop(bus_id, None)
                ADMIN_SPZ_LOCKS.pop(str(bus_id), None)

            _persist_bus_admin_state(bus_id, c)
            msg = f"Vůz #{bus_id} byl označen jako BUG (nereálná poloha). Zůstane jako BUG, dokud se reálně nerozjede."
            log_automation_action("mark_bug", bus_id, f"Admin {admin_name} označil vůz #{bus_id} jako BUG", msg, line=c.get("line"))
            return jsonify({"status": "success", "message": msg, "status_text": c.get("status"), "color_class": c.get("color_class")})

    elif action == "admin_verify_spz":
        # Absolutni admin lock - SPZ je overena adminem, automatikata prestane hledat
        if c.get("spz") and normalize_spz_key(c["spz"]):
            c["admin_spz_verified"] = True
            c["is_locked_by_admin"] = True
            old_spz = c.get("spz")
            c["admin_flag"] = True
            c["spz_locked"] = True
            c["spz_frozen"] = True
            c["manual_spz"] = True
            c["spz_verified"] = True
            c["investigating"] = False
            c["bug_locked"] = False
            ADMIN_SPZ_LOCKS[str(bus_id)] = {
                "spz": c["spz"],
                "admin_note": c.get("admin_note", ""),
                "admin_driver": c.get("admin_driver", ""),
                "is_locked_by_admin": True,
            }
            ADMIN_SPZ_LOCKS[bus_id] = ADMIN_SPZ_LOCKS[str(bus_id)]
            try:
                FUSION_ENGINE.registry_by_pvvd.setdefault(str(bus_id), {})["locked_spz"] = c["spz"]
                FUSION_ENGINE.registry_by_pvvd[str(bus_id)]["spz"] = c["spz"]
                FUSION_ENGINE.save_state()
            except Exception:
                pass
            _save_spz_settings()
            log_spz_change(bus_id, old_spz, c["spz"], reason="admin_verify", admin_note=c.get("admin_note", ""))
            # Okamzite zapsat do spz_cache s admin_verified=True
            try:
                _db_av = get_db_client()
                if _db_av:
                    _db_av.table("spz_cache").upsert({
                        "bus_id": bus_id,
                        "spz": c["spz"],
                        "linka": c.get("line") or "",
                        "lat": c.get("lat"),
                        "lng": c.get("lng"),
                        "spz_verified": True,
                        "admin_verified": True,
                        "trip_id": c.get("trip_id"),
                        "color_class": c.get("color_class"),
                        "status_text": c.get("status"),
                        "updated_at": datetime.now(ZoneInfo("Europe/Prague")).isoformat(),
                    }).execute()
            except Exception as e_av:
                print(f"[ADMIN-VERIFY] Chyba zapisu spz_cache: {e_av}", flush=True)
            print(f"[ADMIN-VERIFY] Bus {bus_id}: SPZ {c['spz']} overena adminem (absolutni lock)", flush=True)
        else:
            return jsonify({"status": "error", "message": "Nejdrive prirad SPZ, pak ji lze overit"})

    elif action == "admin_unverify_spz":
        # Odebrani admin locku - automatikata muze opet hledat
        c["admin_spz_verified"] = False
        c["is_locked_by_admin"] = False
        c["manual_spz"] = False
        c["spz_frozen"] = False
        c["spz_locked"] = False
        c["spz_verified"] = False
        c["spz_3factor"] = False
        c["admin_flag"] = False
        c["spz_stable_ticks"] = 0
        
        ADMIN_SPZ_LOCKS.pop(bus_id, None)
        try:
            ADMIN_SPZ_LOCKS.pop(int(bus_id), None)
        except ValueError:
            pass
        try:
            _db_av = get_db_client()
            if _db_av:
                _db_av.table("spz_cache").update({"admin_verified": False}).eq("bus_id", bus_id).execute()
        except Exception as e_av:
            pass
        print(f"[ADMIN-VERIFY] Bus {bus_id}: Admin lock SPZ odebran", flush=True)

    elif action in ("hard_refresh", "reset_admin"):
        GLOBAL_BUS_CACHE.pop(bus_id, None)
        ADMIN_SPZ_LOCKS.pop(bus_id, None)
        ADMIN_SPZ_LOCKS.pop(str(bus_id), None)
        try:
            ADMIN_SPZ_LOCKS.pop(int(bus_id), None)
        except (ValueError, TypeError):
            pass
        ADMIN_DELETED_BUSES.pop(bus_id, None)
        ADMIN_DELETED_BUSES.pop(str(bus_id), None)
        WATCHED_SPZ_BUSES.discard(str(bus_id))
        IGNORED_SPZ_ERRORS.discard(str(bus_id))
        _save_spz_settings()

        try:
            from local_db import local_spz_purge_invalid_admin
            local_spz_purge_invalid_admin(bus_id)
        except Exception:
            pass
        try:
            _db_av = get_db_client()
            if _db_av:
                _db_av.table("spz_cache").delete().eq("bus_id", bus_id).execute()
        except Exception:
            pass

        if bus_id in DEPOT_ACTIVE_SESSIONS:
            _depot_drop_session(DEPOT_ACTIVE_SESSIONS[bus_id])

        msg = f"Vůz #{bus_id}: Hard Refresh proběhl úspěšně. Všechna data byla smazána a vytváří se nový čistý záznam."
        log_automation_action("hard_refresh", bus_id, f"Admin {admin_name} provedl Hard Refresh vozu #{bus_id}", msg)
        try:
            from main import send_log
            send_log("♻️ Hard Refresh Autobusu", f"**Administrátor:** {admin_name}\n**MAP ID:** {bus_id}", 0xef4444)
        except Exception:
            pass
        return jsonify({"status": "success", "message": msg})

    return jsonify({"status": "success"})


@mapa_bp.route('/api/admin/approve_conflict_spz', methods=['POST'])
def api_admin_approve_conflict_spz():
    is_admin, admin_name = _check_admin_request()
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    admin_name = admin_name or "marekk_czz"
        
    data = request.json or {}
    bus_id = data.get("bus_id")
    if not bus_id or bus_id not in GLOBAL_BUS_CACHE:
        return jsonify({"status": "error", "message": "Bus nenalezen"})
        
    c = GLOBAL_BUS_CACHE[bus_id]
    
    c["admin_spz_conflict"] = False
    c["admin_spz_verified"] = True
    c["manual_spz"] = True
    c["spz_locked"] = True
    c["spz_frozen"] = True
    c["admin_flag"] = True
    c["spz_verified"] = True
    
    # Save lock persistently
    spz = c.get("spz")
    ADMIN_SPZ_LOCKS[bus_id] = {
        "spz": spz,
        "timestamp": get_prague_time(),
        "admin_note": c.get("admin_note", ""),
        "admin_driver": c.get("admin_driver", "")
    }
    
    # Okamzite zapsat do spz_cache s admin_verified=True
    try:
        _db_av = get_db_client()
        if _db_av:
            _db_av.table("spz_cache").upsert({
                "bus_id": bus_id,
                "spz": c.get("spz"),
                "linka": c.get("line") or "",
                "lat": c.get("lat"),
                "lng": c.get("lng"),
                "spz_verified": True,
                "admin_verified": True,
                "trip_id": c.get("trip_id"),
                "color_class": c.get("color_class"),
                "status_text": c.get("status"),
                "updated_at": datetime.now(ZoneInfo("Europe/Prague")).isoformat(),
            }).execute()
    except Exception as e_av:
        print(f"[ADMIN-VERIFY] Chyba zapisu spz_cache: {e_av}", flush=True)

    print(f"[ADMIN-VERIFY] Konflikt vyresen, Bus {bus_id} dostal SPZ lock", flush=True)
    try:
        from main import send_log
        send_log("✅ Schválení SPZ Konfliktu", f"**Administrátor:** {admin_name}\n**MAP ID:** {bus_id}\n**SPZ:** {spz}", 0x10b981)
    except Exception: pass
    return jsonify({"status": "success"})



def get_spz_control_dashboard_data():
    """
    Sestaví kompletní diagnostická data pro dashboard 'Interaktivní mapa' (Body 2, 3, 4, 5).
    """
    now = get_prague_time()
    now_str = now.strftime("%H:%M:%S")

    # Spustíme rychlou analýzu a očistu
    analyze_spz_anomalies_and_conflicts(auto_resolve=AUTO_RESOLVE_SPZ)

    unknown_buses = []
    unverified_buses = []
    duplicate_buses = []
    verified_buses = []

    cache_items = safe_bus_cache_items()

    # Mapování četností SPZ pro detekci duplicit
    spz_counts = {}
    for bid, c in cache_items:
        if c.get("is_withdrawn") or c.get("is_train"):
            continue
        spz = str(c.get("spz") or "").strip()
        if spz and spz.upper() not in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI"):
            spz_counts[spz] = spz_counts.get(spz, 0) + 1

    for bid, c in cache_items:
        if c.get("is_withdrawn") or c.get("is_train"):
            continue

        spz = str(c.get("spz") or "").strip()
        line = str(c.get("line") or "").strip()
        dest = str(c.get("destination") or "").strip()
        v_type = c.get("vehicle_type") or "Neznámý model"
        r_spoj = c.get("real_linka_spoj") or (f"Spoj {c.get('spoj_num')}" if c.get("spoj_num") else "Bez spoje")
        delay = c.get("raw_delay")
        delay_txt = f"{delay:+d} min" if delay is not None else "Neznámé"
        lat = c.get("lat")
        lng = c.get("lng")
        is_admin_v = bool(c.get("admin_spz_verified") or c.get("admin_flag"))
        is_sys_v = bool(c.get("spz_verified"))

        in_depot = False
        try:
            if DEPOT_ZONES and lat and lng:
                for dz in DEPOT_ZONES:
                    poly = dz.get("polygon", [])
                    if len(poly) >= 3 and point_in_polygon(lat, lng, poly):
                        in_depot = True
                        break
        except Exception:
            pass

        speed = c.get("speed")
        status_s = str(c.get("status") or "").lower()
        is_stationary = in_depot or any(w in status_s for w in ("stojí", "stoji", "čeká", "ceka", "odstaven", "konečná", "konecna", "depo", "vozovna")) or (speed is not None and speed <= 2) or (c.get("bearing") is None and not speed)
        is_watched = str(bid) in WATCHED_SPZ_BUSES
        is_ignored = str(bid) in IGNORED_SPZ_ERRORS

        bus_entry = {
            "bus_id": bid,
            "line": line or "?",
            "destination": dest or "Neznámý cíl",
            "spz": spz or "Aktivní hledání",
            "vehicle_type": v_type,
            "real_linka_spoj": r_spoj,
            "delay_text": delay_txt,
            "lat": lat,
            "lng": lng,
            "admin_verified": is_admin_v,
            "spz_verified": is_sys_v,
            "admin_note": c.get("admin_note", ""),
            "admin_driver": c.get("admin_driver", ""),
            "status": c.get("status") or "Aktivní",
            "is_stationary": bool(is_stationary),
            "is_watched": bool(is_watched),
            "is_ignored": bool(is_ignored),
            "reason": "",
            "map_url": f"https://datacorebot.koyeb.app/mapa?track={bid}"
        }

        # Zkontroluj, zda v LATEST_ARRIVA_DATA existuje spolehlivý kandidát (shoda linky, destinace i směru)
        cand_spz = None
        cand_dist = 999999
        cand_score = 999999
        cand_line = ""
        cand_detail = ""
        if lat and lng and line and LATEST_ARRIVA_DATA:
            for b_a in LATEST_ARRIVA_DATA:
                a_spz = (b_a.get("spz") or "").strip()
                if not a_spz or a_spz.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI"):
                    continue
                ok_m, score, detail, d_c = check_arriva_candidate_match(c, b_a, max_dist=850)
                if ok_m and score < cand_score:
                    cand_score = score
                    cand_dist = d_c
                    cand_spz = a_spz
                    cand_line = str(b_a.get("linkNumber") or b_a.get("linkNumberAlias") or line).strip()
                    cand_detail = detail
        if cand_spz:
            bus_entry["candidate_spz"] = cand_spz
            bus_entry["candidate_dist"] = round(cand_dist)
            bus_entry["candidate_line"] = cand_line
            bus_entry["candidate_detail"] = cand_detail

        # Neznámá SPZ / Aktivní hledání
        if not spz or spz.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI"):
            bus_entry["spz"] = "Aktivní hledání"
            if cand_spz:
                bus_entry["reason"] = f"Aktivní hledání: Na Arriva mapě byl na lince {line} detekován spolehlivý kandidát '{cand_spz}' ({round(cand_dist)}m)"
            elif is_stationary or not cand_spz:
                bus_entry["reason"] = "Nelze určit SPZ z důvodu, že vůz právě nejede a není na mapě Arriva."
                bus_entry["cannot_determine_reason"] = "Nelze určit SPZ z důvodu, že vůz právě nejede a není na mapě Arriva."
            elif line and line not in [mem.get("line") for mem in SPZ_MEMORY.values()]:
                bus_entry["reason"] = f"V Arriva telemetrii nebyla nalezena žádná volná SPZ pro linku {line}"
            else:
                bus_entry["reason"] = "Nelze určit SPZ z důvodu, že vůz právě nejede a není na mapě Arriva."
                bus_entry["cannot_determine_reason"] = "Nelze určit SPZ z důvodu, že vůz právě nejede a není na mapě Arriva."
            unknown_buses.append(bus_entry)

        # Duplicitní SPZ
        elif spz_counts.get(spz, 0) > 1:
            other_bids = [str(o_bid) for o_bid, o_c in cache_items if o_bid != bid and str(o_c.get("spz") or "").strip() == spz]
            other_str = f"vozem #{', #'.join(other_bids)}" if other_bids else "jiným vozem"
            dup_reason = f"Duplicitní SPZ: Vůz #{bid} sdílí SPZ '{spz}' s {other_str} (celkem {spz_counts[spz]} vozy)."
            if cand_spz and cand_spz != spz:
                dup_reason += f" Na lince {line} byl na Arriva mapě spolehlivě nalezen alternativní vysílač: '{cand_spz}' ({round(cand_dist)}m)."
            elif is_stationary or not cand_spz:
                dup_reason += " Nelze určit SPZ z důvodu, že vůz právě nejede a není na mapě Arriva."
                bus_entry["cannot_determine_reason"] = "Nelze určit SPZ z důvodu, že vůz právě nejede a není na mapě Arriva."
            bus_entry["reason"] = dup_reason
            bus_entry["conflict_with_ids"] = other_bids
            duplicate_buses.append(bus_entry)

        # Neověřená SPZ
        elif not is_admin_v and not is_sys_v:
            ticks = c.get("spz_stable_ticks", 0)
            if ticks < 3:
                bus_entry["reason"] = f"Probíhá stabilizace pozice ({ticks}/3 kontrol)"
            elif in_depot:
                bus_entry["reason"] = "Vozidlo parkuje ve vozovně, čeká na vyjetí na linku"
            else:
                bus_entry["reason"] = "Čeká na 3-faktorové ověření (poloha, směr, cíl linky)"
            unverified_buses.append(bus_entry)

        # Ověřená SPZ
        else:
            bus_entry["reason"] = "Ověřeno administrátorem" if is_admin_v else "3-faktorově ověřeno systémem"
            verified_buses.append(bus_entry)

    # 5. Seznam všech přiřazení SPZ (řidiči a poznámky vázané přímo k SPZ)
    admin_drivers_notes = []
    seen_spz = set()

    for norm_k, meta in SPZ_METADATA.items():
        spz_str = format_spz_display(meta.get("spz") or norm_k)
        drv = meta.get("driver", "").strip()
        nte = meta.get("note", "").strip()
        if not drv and not nte:
            continue
        seen_spz.add(norm_k)

        # Zjistíme, zda je tato SPZ aktuálně na mapě
        on_map_bus = None
        for b_id, b_c in cache_items:
            if b_c.get("is_withdrawn"):
                continue
            if normalize_spz_key(b_c.get("spz")) == norm_k:
                on_map_bus = (b_id, b_c)
                break

        if on_map_bus:
            b_id, b_c = on_map_bus
            admin_drivers_notes.append({
                "spz": spz_str,
                "driver_name": drv or "—",
                "note": nte or "—",
                "bus_id": str(b_id),
                "line": b_c.get("line") or "?",
                "vehicle_type": b_c.get("vehicle_type") or "Neznámý model",
                "is_online": True,
                "status_text": "Na mapě",
                "updated_at": meta.get("updated_at") or "Uloženo k SPZ",
                "updated_by": meta.get("updated_by") or "Admin",
                "map_url": f"https://datacorebot.koyeb.app/mapa?track={b_id}"
            })
        else:
            admin_drivers_notes.append({
                "spz": spz_str,
                "driver_name": drv or "—",
                "note": nte or "—",
                "bus_id": None,
                "line": "—",
                "vehicle_type": "—",
                "is_online": False,
                "status_text": "Není na mapě",
                "updated_at": meta.get("updated_at") or "Uloženo k SPZ",
                "updated_by": meta.get("updated_by") or "Admin",
                "map_url": None
            })

    # Vyčištění případných starých/přetrvávajících řidičů na vozech na mapě, kteří již nejsou v SPZ_METADATA
    for b_id, b_c in cache_items:
        if b_c.get("is_withdrawn"):
            continue
        drv = str(b_c.get("admin_driver") or "").strip()
        nte = str(b_c.get("admin_note") or "").strip()
        spz_val = str(b_c.get("spz") or "").strip()
        norm_k = normalize_spz_key(spz_val)
        if norm_k:
            meta = SPZ_METADATA.get(norm_k, {})
            if drv and not meta.get("driver"):
                b_c["admin_driver"] = ""
            if nte and not meta.get("note"):
                b_c["admin_note"] = ""

    admin_drivers_notes.sort(key=lambda x: (0 if x["is_online"] else 1, x["spz"]))

    # 6. Návrhy systému k vyřešení (Bod 5)
    proposals_list = list(SPZ_CONFLICT_PROPOSALS.values())
    proposals_list.sort(key=lambda x: (1 if x.get("status") == "pending" else 0, x.get("created_at", "")), reverse=True)

    return {
        "status": "success",
        "timestamp": now_str,
        "auto_resolve": AUTO_RESOLVE_SPZ,
        "position_source_mode": POSITION_SOURCE_MODE,
        "system_health": get_system_health_status(),
        "stats": {
            "unknown_count": len(unknown_buses),
            "duplicate_count": len(duplicate_buses),
            "unverified_count": len(unverified_buses),
            "verified_count": len(verified_buses),
            "total_active": len(cache_items),
            "drivers_notes_count": len(admin_drivers_notes),
            "pending_proposals_count": sum(1 for p in proposals_list if p.get("status") == "pending"),
            "invalid_verifications_count": len(INVALID_VERIFICATIONS_LOG),
            "automation_log_count": len(AUTOMATION_ACTIVITY_LOG),
            "watched_buses_count": len(WATCHED_SPZ_BUSES),
            "ignored_buses_count": len(IGNORED_SPZ_ERRORS)
        },
        "watched_buses": list(WATCHED_SPZ_BUSES),
        "ignored_buses": list(IGNORED_SPZ_ERRORS),
        "unknown_buses": unknown_buses,
        "duplicate_buses": duplicate_buses,
        "unverified_buses": unverified_buses,
        "verified_buses": verified_buses[:60],
        "proposals": proposals_list,
        "admin_drivers_and_notes": admin_drivers_notes,
        "invalid_verifications": INVALID_VERIFICATIONS_LOG,
        "automation_log": AUTOMATION_ACTIVITY_LOG
    }


@mapa_bp.route('/api/system_status', methods=['GET'])
def api_system_status():
    return jsonify(get_system_health_status())


@mapa_bp.route('/api/admin/system_status', methods=['GET'])
def api_admin_system_status():
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    return jsonify(get_system_health_status())


@mapa_bp.route('/api/admin/spz_control_data', methods=['GET'])
def api_admin_spz_control_data():
    is_admin, admin_name = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    return jsonify(get_spz_control_dashboard_data())


@mapa_bp.route('/api/admin/set_position_source_mode', methods=['POST'])
def api_admin_set_position_source_mode():
    global POSITION_SOURCE_MODE
    is_admin, admin_name = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    admin_name = admin_name or session.get("nick") or "Admin"
    data = request.json or {}
    mode = str(data.get("mode") or "").strip().lower()
    if mode not in ("pvvd", "arriva"):
        return jsonify({"status": "error", "message": "Neplatný režim (povolené: 'pvvd', 'arriva')"}), 400

    POSITION_SOURCE_MODE = mode
    _save_spz_settings()
    log_automation_action(
        "position_source_changed",
        "-",
        f"Změna režimu polohy na {mode.upper()}",
        f"Admin {admin_name} změnil jednotný režim GPS poloh vozidel na '{mode.upper()}'.",
        spz="-"
    )
    print(f"[POSITION-MODE] Admin {admin_name} změnil režim GPS poloh na: {mode.upper()}", flush=True)
    return jsonify({
        "status": "success",
        "position_source_mode": POSITION_SOURCE_MODE,
        "message": f"Režim polohy úspěšně změněn na {mode.upper()}."
    })


@mapa_bp.route('/api/admin/position_source_mode', methods=['GET'])
def api_admin_get_position_source_mode():
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    return jsonify({
        "status": "success",
        "position_source_mode": POSITION_SOURCE_MODE
    })


@mapa_bp.route('/api/pvvd_disappearances', methods=['GET'])
@mapa_bp.route('/api/disappearances_history', methods=['GET'])
def api_get_disappearances_history():
    try:
        from local_db import local_get_pvvd_disappearances
        limit = int(request.args.get('limit', 100))
        records = local_get_pvvd_disappearances(limit=limit)
        return jsonify({
            "status": "success",
            "total": len(records),
            "disappearances": records
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@mapa_bp.route('/api/admin/spz_resolve_proposal', methods=['POST'])
def api_admin_spz_resolve_proposal():
    is_admin, admin_name = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    admin_name = admin_name or session.get("nick") or "Admin"

    data = request.json or {}
    proposal_id = data.get("proposal_id")
    action = data.get("action")  # "accept" (Ano máš pravdu systéme) | "reject" (Zachovat tak jak je)

    if not proposal_id or proposal_id not in SPZ_CONFLICT_PROPOSALS:
        return jsonify({"status": "error", "message": "Návrh nebyl nalezen"}), 404

    prop = SPZ_CONFLICT_PROPOSALS[proposal_id]
    bus_id = prop.get("bus_id")

    if prop.get("type") in ("admin_duplicate_conflict", "duplicate") and not (prop.get("type") == "duplicate" and action == "accept" and prop.get("has_candidate")):
        conflict_with_id = prop.get("conflict_with_id")
        spz_val = prop.get("spz")

        def _purge_bus_lock(b_id):
            if b_id in GLOBAL_BUS_CACHE:
                bc = GLOBAL_BUS_CACHE[b_id]
                bc["spz"] = "Aktivní hledání"
                bc["spz_verified"] = False
                bc["admin_spz_verified"] = False
                bc["is_locked_by_admin"] = False
                bc["manual_spz"] = False
                bc["spz_locked"] = False
                bc["spz_frozen"] = False
                bc["spz_conflict_warn"] = False
                bc["admin_spz_conflict"] = False
                bc["investigating"] = True
            ADMIN_SPZ_LOCKS.pop(b_id, None)
            ADMIN_SPZ_LOCKS.pop(str(b_id), None)
            try:
                from local_db import local_spz_purge_invalid_admin
                local_spz_purge_invalid_admin(b_id)
            except Exception:
                pass
            if b_id in GLOBAL_BUS_CACHE:
                _persist_bus_admin_state(b_id, GLOBAL_BUS_CACHE[b_id])

        def _confirm_bus_lock(b_id):
            if b_id in GLOBAL_BUS_CACHE:
                bc = GLOBAL_BUS_CACHE[b_id]
                bc["spz"] = spz_val
                bind_bus_to_spz_metadata(bc, spz_val)
                bc["spz_verified"] = True
                bc["admin_spz_verified"] = True
                bc["is_locked_by_admin"] = True
                bc["manual_spz"] = True
                bc["spz_locked"] = True
                bc["spz_frozen"] = True
                bc["spz_conflict_warn"] = False
                bc["admin_spz_conflict"] = False
                ADMIN_SPZ_LOCKS[str(b_id)] = {
                    "spz": spz_val,
                    "admin_note": bc.get("admin_note", ""),
                    "admin_driver": bc.get("admin_driver", ""),
                    "is_locked_by_admin": True,
                    "timestamp": datetime.now(ZoneInfo("Europe/Prague")).strftime("%d.%m.%Y %H:%M")
                }
                _persist_bus_admin_state(b_id, bc)

        if action in ("keep_first", "keep_bus", "assign_thief") or (action == "accept" and prop.get("type") == "admin_duplicate_conflict"):
            _confirm_bus_lock(bus_id)
            _purge_bus_lock(conflict_with_id)
            prop["status"] = "resolved"
            prop["resolved_by"] = admin_name
            prop["resolved_at"] = datetime.now(ZoneInfo("Europe/Prague")).strftime("%H:%M:%S")
            msg = f"Konflikt vyřešen: SPZ '{spz_val}' ponechána vozu #{bus_id}. Vůz #{conflict_with_id} byl uvolněn na Aktivní hledání."
            log_automation_action("admin_dup_resolved", bus_id, f"Admin {admin_name} schválil SPZ {spz_val} pro #{bus_id}", msg, spz=spz_val, line=prop.get("line"))
            return jsonify({"status": "success", "message": msg})

        elif action in ("keep_legit", "keep_second", "keep_conflict") or (action == "reject" and prop.get("type") == "admin_duplicate_conflict"):
            _confirm_bus_lock(conflict_with_id)
            _purge_bus_lock(bus_id)
            prop["status"] = "resolved"
            prop["resolved_by"] = admin_name
            prop["resolved_at"] = datetime.now(ZoneInfo("Europe/Prague")).strftime("%H:%M:%S")
            msg = f"Konflikt vyřešen: SPZ '{spz_val}' ponechána vozu #{conflict_with_id}. Vůz #{bus_id} byl uvolněn na Aktivní hledání."
            log_automation_action("admin_dup_resolved", conflict_with_id, f"Admin {admin_name} schválil SPZ {spz_val} pro #{conflict_with_id}", msg, spz=spz_val, line=prop.get("conflict_with_line"))
            return jsonify({"status": "success", "message": msg})

        elif action == "keep_both":
            for b_k in (bus_id, conflict_with_id):
                if b_k in GLOBAL_BUS_CACHE:
                    GLOBAL_BUS_CACHE[b_k]["spz_conflict_warn"] = False
                    GLOBAL_BUS_CACHE[b_k]["admin_spz_conflict"] = False
            prop["status"] = "resolved"
            prop["resolved_by"] = admin_name
            prop["resolved_at"] = datetime.now(ZoneInfo("Europe/Prague")).strftime("%H:%M:%S")
            _save_spz_settings()
            msg = f"Konflikt vyřešen (výjimka): SPZ '{spz_val}' ponechána oběma vozům (#{bus_id} i #{conflict_with_id})."
            log_automation_action("admin_dup_resolved", bus_id, f"Admin {admin_name} ponechal SPZ {spz_val} oběma vozům", msg, spz=spz_val)
            return jsonify({"status": "success", "message": msg})

        elif action == "release_both":
            _purge_bus_lock(bus_id)
            _purge_bus_lock(conflict_with_id)
            prop["status"] = "resolved"
            prop["resolved_by"] = admin_name
            prop["resolved_at"] = datetime.now(ZoneInfo("Europe/Prague")).strftime("%H:%M:%S")
            msg = f"Konflikt vyřešen: Oběma vozům (#{bus_id} i #{conflict_with_id}) byla odebrána SPZ '{spz_val}' a nastaveno Aktivní hledání."
            log_automation_action("admin_dup_resolved", bus_id, f"Admin {admin_name} uvolnil obě vozidla z SPZ {spz_val}", msg, spz="Aktivní hledání")
            return jsonify({"status": "success", "message": msg})

    if action in ("accept", "apply_discovered"):
        proposed_spz = prop.get("proposed_spz", "Aktivní hledání")
        if bus_id in GLOBAL_BUS_CACHE:
            c = GLOBAL_BUS_CACHE[bus_id]
            c["spz"] = proposed_spz
            if proposed_spz.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "", "AKTIVNÍ HLEDÁNÍ"):
                c["spz_verified"] = False
                c["admin_spz_verified"] = False
                c["is_locked_by_admin"] = False
                c["manual_spz"] = False
                c["spz_locked"] = False
                ADMIN_SPZ_LOCKS.pop(bus_id, None)
                ADMIN_SPZ_LOCKS.pop(str(bus_id), None)
            else:
                c["spz_verified"] = True
                c["admin_spz_verified"] = True
                c["is_locked_by_admin"] = True
                c["manual_spz"] = True
                bind_bus_to_spz_metadata(c, proposed_spz)
                ADMIN_SPZ_LOCKS[bus_id] = {
                    "spz": proposed_spz,
                    "admin_note": c.get("admin_note", ""),
                    "admin_driver": c.get("admin_driver", ""),
                    "is_locked_by_admin": True,
                    "timestamp": datetime.now(ZoneInfo("Europe/Prague")).strftime("%d.%m.%Y %H:%M")
                }

        prop["status"] = "accepted"
        prop["resolved_by"] = admin_name
        prop["resolved_at"] = datetime.now(ZoneInfo("Europe/Prague")).strftime("%H:%M:%S")
        msg = f"Návrh schválen: SPZ u vozu #{bus_id} opravena na '{proposed_spz}'."
        log_automation_action("proposal_resolved", bus_id, f"Admin {admin_name} schválil návrh pro vůz #{bus_id}", f"Přiřazena SPZ '{proposed_spz}'", spz=proposed_spz, line=prop.get("line"))
        print(f"[SPZ-PROPOSAL] {msg} (schválil {admin_name})", flush=True)
        return jsonify({"status": "success", "message": msg})

    elif action in ("reject", "keep_admin"):
        if bus_id in GLOBAL_BUS_CACHE:
            c = GLOBAL_BUS_CACHE[bus_id]
            c["admin_spz_verified"] = True
            c["is_locked_by_admin"] = True
            c["spz_locked"] = True
            c["spz_frozen"] = True

        prop["status"] = "rejected"
        prop["resolved_by"] = admin_name
        prop["resolved_at"] = datetime.now(ZoneInfo("Europe/Prague")).strftime("%H:%M:%S")
        msg = f"Návrh zamítnut: Původní SPZ '{prop.get('current_spz')}' u vozu #{bus_id} zachována beze změn."
        log_automation_action("proposal_rejected", bus_id, f"Admin {admin_name} zamítl návrh pro vůz #{bus_id}", f"Ponechána původní SPZ '{prop.get('current_spz')}'", spz=prop.get("current_spz"), line=prop.get("line"))
        print(f"[SPZ-PROPOSAL] {msg} (rozhodl {admin_name})", flush=True)
        return jsonify({"status": "success", "message": msg})

    elif action == "release_search":
        if bus_id in GLOBAL_BUS_CACHE:
            c = GLOBAL_BUS_CACHE[bus_id]
            c["spz"] = "Aktivní hledání"
            c["spz_verified"] = False
            c["admin_spz_verified"] = False
            c["is_locked_by_admin"] = False
            c["manual_spz"] = False
            c["spz_locked"] = False
            ADMIN_SPZ_LOCKS.pop(bus_id, None)
            ADMIN_SPZ_LOCKS.pop(str(bus_id), None)

        prop["status"] = "resolved"
        prop["resolved_by"] = admin_name
        prop["resolved_at"] = datetime.now(ZoneInfo("Europe/Prague")).strftime("%H:%M:%S")
        msg = f"Vůz #{bus_id} uvolněn na Aktivní hledání."
        log_automation_action("proposal_resolved", bus_id, f"Admin {admin_name} uvolnil vůz #{bus_id} na Aktivní hledání", msg, spz="Aktivní hledání", line=prop.get("line"))
        return jsonify({"status": "success", "message": msg})

    return jsonify({"status": "error", "message": "Neznámá akce"}), 400


@mapa_bp.route('/api/admin/spz_quick_edit', methods=['POST'])
def api_admin_spz_quick_edit():
    is_admin, admin_name = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    admin_name = admin_name or session.get("nick") or "Admin"

    data = request.json or {}
    bus_id = str(data.get("bus_id", "")).strip()
    new_spz = str(data.get("new_spz", "")).strip()
    is_verified = bool(data.get("is_verified", False))

    if not bus_id or bus_id not in GLOBAL_BUS_CACHE:
        return jsonify({"status": "error", "message": "Vůz nebyl nalezen v aktivní mapě"}), 404

    c = GLOBAL_BUS_CACHE[bus_id]

    # Bod 3: Zákaz admin ověření pro Neznámou SPZ / Aktivní hledání
    if new_spz.upper() in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "", "AKTIVNÍ HLEDÁNÍ"):
        if is_verified:
            return jsonify({
                "status": "error",
                "message": "CHYBA: Nelze nastavit admin-ověření pro Neznámou SPZ či Aktivní hledání! (Bod 3)"
            }), 400
        c["spz"] = "Aktivní hledání"
        c["spz_verified"] = False
        c["admin_spz_verified"] = False
        c["is_locked_by_admin"] = False
        c["manual_spz"] = False
        c["spz_locked"] = False
        ADMIN_SPZ_LOCKS.pop(bus_id, None)
        ADMIN_SPZ_LOCKS.pop(str(bus_id), None)
        _persist_bus_admin_state(bus_id, c)
        msg = f"Vůz #{bus_id} nastaven na 'Aktivní hledání'."
        log_automation_action("admin_edit", bus_id, f"Admin {admin_name} uvolnil vůz #{bus_id}", "Nastaveno na Aktivní hledání", spz="Aktivní hledání", line=c.get("line"))
    else:
        c["spz"] = new_spz
        bind_bus_to_spz_metadata(c, new_spz)
        if is_verified:
            c["admin_spz_verified"] = True
            c["is_locked_by_admin"] = True
            c["spz_verified"] = True
            c["manual_spz"] = True
            c["spz_locked"] = True
            c["spz_frozen"] = True
            ADMIN_SPZ_LOCKS[str(bus_id)] = {
                "spz": new_spz,
                "admin_note": c.get("admin_note", ""),
                "admin_driver": c.get("admin_driver", ""),
                "is_locked_by_admin": True,
                "timestamp": datetime.now(ZoneInfo("Europe/Prague")).strftime("%d.%m.%Y %H:%M")
            }
            _persist_bus_admin_state(bus_id, c)
            msg = f"Vůz #{bus_id} úspěšně změněn na SPZ '{new_spz}' s admin-ověřením."
            log_automation_action("admin_edit", bus_id, f"Admin {admin_name} ověřil SPZ {new_spz}", f"Vůz #{bus_id} na lince {c.get('line')}", spz=new_spz, line=c.get("line"))
        else:
            c["admin_spz_verified"] = False
            msg = f"Vůz #{bus_id} nastaven na SPZ '{new_spz}' (neověřeno)."
            log_automation_action("admin_edit", bus_id, f"Admin {admin_name} nastavil SPZ {new_spz}", f"Vůz #{bus_id} na lince {c.get('line')} (neověřeno)", spz=new_spz, line=c.get("line"))
            c["is_locked_by_admin"] = False
            c["spz_verified"] = False
            ADMIN_SPZ_LOCKS.pop(bus_id, None)
            ADMIN_SPZ_LOCKS.pop(str(bus_id), None)
            _persist_bus_admin_state(bus_id, c)
            msg = f"Vůz #{bus_id} změněn na SPZ '{new_spz}' (neověřeno)."

    if new_spz and new_spz.upper() not in ("NEZNÁMÁ", "NEZNAMA", "?", ""):
        if new_spz not in SPZ_MEMORY:
            SPZ_MEMORY[new_spz] = {}
        SPZ_MEMORY[new_spz]["verified"] = is_verified
        if c.get("vehicle_type"):
            SPZ_MEMORY[new_spz]["vehicle_type"] = c.get("vehicle_type")
        if c.get("real_linka_spoj"):
            SPZ_MEMORY[new_spz]["real_linka_spoj"] = c.get("real_linka_spoj")

    try:
        from local_db import local_spz_upsert
        local_spz_upsert([{
            "bus_id": bus_id,
            "spz": c.get("spz"),
            "linka": c.get("line") or "",
            "lat": c.get("lat"),
            "lng": c.get("lng"),
            "spz_verified": c.get("spz_verified", False),
            "admin_verified": c.get("admin_spz_verified", False),
            "is_locked_by_admin": bool(c.get("is_locked_by_admin")),
            "trip_id": c.get("trip_id"),
            "color_class": c.get("color_class"),
            "status_text": c.get("status"),
            "admin_note": c.get("admin_note", ""),
            "admin_driver": c.get("admin_driver", ""),
            "vehicle_type": c.get("vehicle_type") or "",
            "real_linka_spoj": c.get("real_linka_spoj") or "",
            "spoj_num": str(c.get("spoj_num") or ""),
            "updated_at": datetime.now(ZoneInfo("Europe/Prague")).isoformat(),
        }])
    except Exception:
        pass

    return jsonify({"status": "success", "message": msg})


@mapa_bp.route('/api/admin/toggle_auto_resolve', methods=['POST'])
def api_admin_toggle_auto_resolve():
    global AUTO_RESOLVE_SPZ
    is_admin, admin_name = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401

    AUTO_RESOLVE_SPZ = not AUTO_RESOLVE_SPZ
    _save_spz_settings()
    if AUTO_RESOLVE_SPZ:
        analyze_spz_anomalies_and_conflicts(auto_resolve=True)

    mode_text = "Automatické rozluštění (Automode) ZAPNUTO" if AUTO_RESOLVE_SPZ else "Manuální schvalování ZAPNUTO"
    log_automation_action("automode_toggle", None, f"Režim rozluštění změněn: {mode_text}", f"Nastavil {admin_name or 'Admin'}")
    return jsonify({
        "status": "success",
        "auto_resolve": AUTO_RESOLVE_SPZ,
        "message": f"Režim změněn: {mode_text}"
    })


@mapa_bp.route('/api/admin/trigger_spz_analysis', methods=['POST'])
def api_admin_trigger_spz_analysis():
    is_admin, admin_name = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401

    analyze_spz_anomalies_and_conflicts(auto_resolve=AUTO_RESOLVE_SPZ)
    return jsonify({
        "status": "success",
        "message": "Diagnostika SPZ a kontrola anomálií proběhla úspěšně.",
        "data": get_spz_control_dashboard_data()
    })


@mapa_bp.route('/api/admin/spz_watch_bus', methods=['POST'])
def api_admin_spz_watch_bus():
    global WATCHED_SPZ_BUSES
    is_admin, admin_name = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    admin_name = admin_name or session.get("nick") or "Admin"

    data = request.json or {}
    bus_id = str(data.get("bus_id", "")).strip()
    action = str(data.get("action", "watch")).lower()  # "watch" or "unwatch"

    if not bus_id:
        return jsonify({"status": "error", "message": "Chybí bus_id"}), 400

    if action == "unwatch":
        WATCHED_SPZ_BUSES.discard(bus_id)
        _save_spz_settings()
        msg = f"Vůz #{bus_id} byl odebrán ze sledování."
        log_automation_action("spz_unwatch", bus_id, f"Admin {admin_name} odebral sledování vozu #{bus_id}", msg)
        return jsonify({"status": "success", "is_watched": False, "message": msg})
    else:
        WATCHED_SPZ_BUSES.add(bus_id)
        _save_spz_settings()
        # Okamžitě zkusíme provést kontrolu, zda už není na mapě Arriva
        analyze_spz_anomalies_and_conflicts(auto_resolve=True)
        msg = f"Vůz #{bus_id} byl přidán do sledování. Jakmile vyjede a objeví se na mapě Arriva na lince, systém mu automaticky spolehlivě přiřadí SPZ."
        log_automation_action("spz_watch", bus_id, f"Admin {admin_name} nastavil hlídání vozu #{bus_id}", msg)
        return jsonify({"status": "success", "is_watched": True, "message": msg})


@mapa_bp.route('/api/admin/spz_reset_and_watch', methods=['POST'])
def api_admin_spz_reset_and_watch():
    global WATCHED_SPZ_BUSES, IGNORED_SPZ_ERRORS
    is_admin, admin_name = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    admin_name = admin_name or session.get("nick") or "Admin"

    data = request.json or {}
    bus_id = str(data.get("bus_id", "")).strip()
    if not bus_id or bus_id not in GLOBAL_BUS_CACHE:
        return jsonify({"status": "error", "message": "Vůz nebyl nalezen v aktivní mapě"}), 404

    c = GLOBAL_BUS_CACHE[bus_id]
    old_spz = c.get("spz") or "Aktivní hledání"

    c["spz"] = "Aktivní hledání"
    c["spz_verified"] = False
    c["admin_spz_verified"] = False
    c["is_locked_by_admin"] = False
    c["manual_spz"] = False
    c["spz_locked"] = False
    c["spz_frozen"] = False
    c["investigating"] = True

    ADMIN_SPZ_LOCKS.pop(bus_id, None)
    ADMIN_SPZ_LOCKS.pop(str(bus_id), None)
    try:
        from local_db import local_spz_purge_invalid_admin
        local_spz_purge_invalid_admin(bus_id)
    except Exception:
        pass

    WATCHED_SPZ_BUSES.add(bus_id)
    IGNORED_SPZ_ERRORS.discard(bus_id)
    _save_spz_settings()

    log_spz_change(bus_id, old_spz, "Aktivní hledání", reason="admin_reset_and_watch", admin_note=f"Resetováno adminem {admin_name}")
    msg = f"Vůz #{bus_id} byl resetován na 'Aktivní hledání' a zařazen do hlídání. Jakmile bude na Arriva mapě dostupný, systém mu automaticky přiřadí správnou SPZ."
    log_automation_action("spz_reset_watch", bus_id, f"Admin {admin_name} resetoval SPZ u #{bus_id} a zapnul hlídání", msg, spz="Aktivní hledání", line=c.get("line"))

    analyze_spz_anomalies_and_conflicts(auto_resolve=True)
    return jsonify({"status": "success", "message": msg})


@mapa_bp.route('/api/admin/spz_ignore_bus', methods=['POST'])
def api_admin_spz_ignore_bus():
    global IGNORED_SPZ_ERRORS
    is_admin, admin_name = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    admin_name = admin_name or session.get("nick") or "Admin"

    data = request.json or {}
    bus_id = str(data.get("bus_id", "")).strip()
    action = str(data.get("action", "ignore")).lower()  # "ignore" | "unignore"

    if not bus_id:
        return jsonify({"status": "error", "message": "Chybí bus_id"}), 400

    if action == "unignore":
        IGNORED_SPZ_ERRORS.discard(bus_id)
        _save_spz_settings()
        msg = f"Vůz #{bus_id} byl vrácen do aktivního přehledu chyb."
        log_automation_action("spz_unignore", bus_id, f"Admin {admin_name} vrátil vůz #{bus_id} do řešení chyb", msg)
        return jsonify({"status": "success", "is_ignored": False, "message": msg})
    else:
        IGNORED_SPZ_ERRORS.add(bus_id)
        _save_spz_settings()
        msg = f"Vůz #{bus_id} byl označen jako 'Nechat být' a skryt z aktivního přehledu chyb."
        log_automation_action("spz_ignored", bus_id, f"Admin {admin_name} zvolil 'Nechat být' pro vůz #{bus_id}", msg)
        return jsonify({"status": "success", "is_ignored": True, "message": msg})


@mapa_bp.route('/api/admin/spz_meta/delete', methods=['POST'])
def api_admin_spz_meta_delete():
    is_admin, admin_name = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    admin_name = admin_name or session.get("nick") or "Admin"

    data = request.get_json(silent=True) or {}
    spz = str(data.get("spz", "")).strip()
    field = str(data.get("field", "all")).lower().strip()

    if not spz:
        return jsonify({"status": "error", "message": "Chybí SPZ"}), 400

    delete_spz_metadata(spz, field=field, admin_nick=admin_name)
    lbl = "řidiče" if field == "driver" else ("poznámku" if field == "note" else "řidiče i poznámku")
    msg = f"Údaje ({lbl}) pro SPZ '{spz}' byly úspěšně smazány."
    log_automation_action("spz_meta_deleted", spz, f"Admin {admin_name} smazal {lbl} pro SPZ {spz}", msg, spz=spz)
    return jsonify({"status": "success", "message": msg})


@mapa_bp.route('/api/admin/spz_meta/save', methods=['POST'])
def api_admin_spz_meta_save():
    is_admin, admin_name = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    admin_name = admin_name or session.get("nick") or "Admin"

    data = request.get_json(silent=True) or {}
    spz = str(data.get("spz", "")).strip()
    driver = data.get("driver")
    note = data.get("note")

    if not spz or not normalize_spz_key(spz):
        return jsonify({"status": "error", "message": "Zadejte prosím platnou SPZ"}), 400

    set_spz_metadata(spz, driver=driver, note=note, admin_nick=admin_name)
    msg = f"Přiřazení pro SPZ '{spz}' bylo uloženo a svázáno s vozem."
    log_automation_action("spz_meta_saved", spz, f"Admin {admin_name} upravil přiřazení pro SPZ {spz}", f"Řidič: {driver or '-'}, Poznámka: {note or '-'}", spz=spz)
    return jsonify({"status": "success", "message": msg})


@mapa_bp.route('/historie')
@mapa_bp.route('/historie/<spz>')
def stranka_historie_index(spz=None):
    if not spz:
        q_spz = request.args.get('spz', '').strip()
        if q_spz:
            return redirect(f"/historie/{q_spz}", code=302)
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        if spz:
            template_path = os.path.join(curr_dir, "vehicle_detail.html")
            if not os.path.exists(template_path):
                template_path = os.path.join(os.path.dirname(curr_dir), "vehicle_detail.html")
        else:
            template_path = os.path.join(curr_dir, "historie.html")
            if not os.path.exists(template_path):
                template_path = os.path.join(curr_dir, "new_web_historie.html")
            if not os.path.exists(template_path):
                template_path = os.path.join(os.path.dirname(curr_dir), "historie.html")
        with open(template_path, "r", encoding="utf-8") as f:
            content = f.read()
        if spz:
            content = content.replace("__PAGE_SPZ__", html.escape(spz.strip(), quote=True))
        try:
            from main import is_admin_bypass_active, ADMIN_BYPASS_BAR
            if is_admin_bypass_active() and ADMIN_BYPASS_BAR and "</body>" in content:
                content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        except Exception:
            pass
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        print(f"[HISTORIE NEW WEB ERROR] {e}", flush=True)
        return _full_page("Historie", HTML_HISTORIE_INDEX)

@mapa_bp.route('/old/historie')
def stranka_historie_old():
    if not session.get('logged_in') and not is_admin_bypass_active():
        return redirect('/', code=302)
    return _full_page("Historie", HTML_HISTORIE_INDEX)

@mapa_bp.route('/gdpr')
@mapa_bp.route('/privacy')
def redirect_gdpr_privacy_bp():
    return redirect('/soukromi', code=301)

@mapa_bp.route('/soukromi')
def stranka_soukromi_bp():
    try:
        curr_dir = os.path.dirname(os.path.abspath(__file__))
        template_path = os.path.join(curr_dir, "soukromi.html")
        if not os.path.exists(template_path):
            template_path = os.path.join(os.path.dirname(curr_dir), "soukromi.html")
        with open(template_path, "r", encoding="utf-8") as f:
            content = f.read()
        try:
            from main import is_admin_bypass_active, ADMIN_BYPASS_BAR
            if is_admin_bypass_active() and ADMIN_BYPASS_BAR and "</body>" in content:
                content = content.replace("</body>", f"{ADMIN_BYPASS_BAR}\n</body>")
        except Exception:
            pass
        return Response(content, mimetype="text/html; charset=utf-8")
    except Exception as e:
        print(f"[SOUKROMI ERROR] {e}", flush=True)
        return Response("Chyba načítání stránky soukromí", status=500, mimetype="text/plain; charset=utf-8")


# @mapa_bp.route("/historie/<spz>") handled by stranka_historie_index

@mapa_bp.route('/old/historie/<spz>')
def stranka_historie_detail_old(spz):
    if not session.get('logged_in') and not is_admin_bypass_active():
        return redirect('/', code=302)
    safe_spz = html.escape(str(spz or '').strip(), quote=True)
    return _full_page(f"V\u016fz {safe_spz}", HTML_HISTORIE_DETAIL.replace('__SPZ__', safe_spz))


# ═══════════════════════════════════════════════════════════════════════════════
# API ENDPOINTY PRO NOVÝ WEB HISTORIE (VOZOVNY, ZÁZNAMY, VOZIDLA)
# ═══════════════════════════════════════════════════════════════════════════════

@mapa_bp.route('/api/historie/depots')
def api_historie_depots():
    """Vrací seznam všech evidovaných vozoven pro nový web historie."""
    global DEPOT_ZONES, DEPOT_ZONES_INITIAL_LOADED
    db = get_db_client()
    if not DEPOT_ZONES_INITIAL_LOADED and db:
        try:
            _load_depot_zones(db)
        except Exception:
            pass

    depots_out = []
    seen_names = set()
    for z in DEPOT_ZONES:
        name = resolve_depot_name(z.get("name") or z.get("color") or "Vozovna")
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        depots_out.append({
            "name": name,
            "color": z.get("color") or "#2f6bff",
            "capacity": 40
        })
    return jsonify(depots_out)


_HISTORIE_RECORDS_CACHE = {"ts": 0, "data": []}
_HISTORIE_VEHICLES_CACHE = {"ts": 0, "data": []}

@mapa_bp.route('/api/historie/records')
def api_historie_records():
    """Vrací historii vjezdů a výjezdů vozoven (depot_history) spojenou ze všech zdrojů (Local DB, D1, Turso)."""
    now_t = time.time()
    if now_t - _HISTORIE_RECORDS_CACHE["ts"] < 30 and _HISTORIE_RECORDS_CACHE["data"]:
        return jsonify(_HISTORIE_RECORDS_CACHE["data"])

    raw_records = []

    # 1. Lokální SQLite tabulka (nejaktuálnější zápisy)
    try:
        from local_db import local_depot_history_get
        raw_records.extend(local_depot_history_get(limit=1000))
    except Exception as e_loc:
        pass

    # 2. Cloudflare D1 (hlavní cloudová DB - indexované čtení bez NOT LIKE full-scanu)
    d1_loaded = False
    try:
        from cloudflare_d1 import get_d1_client as _get_d1
        _d1 = _get_d1()
        if not _d1.is_read_blocked():
            d1_rows = _d1.execute("SELECT depot_name, bus_id, spz, arrived_at, left_at FROM depot_history ORDER BY arrived_at DESC LIMIT 1000")
            if d1_rows:
                d1_loaded = True
                for r in d1_rows:
                    if str(r.get("bus_id") or "").startswith("SYSTEM_") or str(r.get("spz") or "") == "BACKUP":
                        continue
                    raw_records.append(r)
    except Exception:
        pass

    # 3. Turso DB (pouze pokud D1 nevrátilo záznamy)
    if not d1_loaded:
        db = get_db_client()
        if db:
            try:
                res = db.table("depot_history").select("depot_name, spz, arrived_at, left_at").order("arrived_at", desc=True).limit(1000).execute()
                if res.data:
                    raw_records.extend(res.data)
            except Exception:
                pass

    # Sloučení a inteligentní deduplikace s tolerancí 5 minut a normalizací ISO
    def _parse_epoch_safe(ts):
        if not ts: return 0.0
        try:
            s = str(ts).strip().replace("T", " ").replace("Z", "")
            if "+" in s: s = s.split("+")[0]
            if "." in s: s = s.split(".")[0]
            from datetime import datetime
            return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except Exception:
            return 0.0

    raw_records.sort(key=lambda x: _parse_epoch_safe(x.get("arrived_at")), reverse=True)
    records_out = []
    for r in raw_records:
        spz = str(r.get("spz") or "").strip()
        if not spz or spz.upper() == "BACKUP" or spz.startswith("SYSTEM_"):
            continue
        clean_s = spz.replace(" ", "").upper()
        if len(clean_s) >= 3 and clean_s[1] == 'T':
            continue
        d_name = resolve_depot_name(r.get("depot_name") or "")
        arr_ts = _parse_epoch_safe(r.get("arrived_at"))
        if not d_name or arr_ts == 0.0:
            continue

        is_dup = False
        for ex in records_out:
            if ex["_clean_spz"] == clean_s and ex["depot_name"] == d_name:
                ex_arr_ts = _parse_epoch_safe(ex["arrived_at"])
                if abs(arr_ts - ex_arr_ts) < 300:
                    is_dup = True
                    if not ex.get("left_at") and r.get("left_at"):
                        ex["left_at"] = r.get("left_at")
                    break
        if not is_dup:
            records_out.append({
                "depot_name": d_name,
                "spz": spz,
                "_clean_spz": clean_s,
                "arrived_at": r.get("arrived_at"),
                "left_at": r.get("left_at")
            })

    # Doplnění aktivně parkujících z živé paměti DEPOT_ACTIVE_SESSIONS (unikátní objekty)
    seen_sess_objs = set()
    for sess in list(DEPOT_ACTIVE_SESSIONS.values()):
        if id(sess) in seen_sess_objs:
            continue
        seen_sess_objs.add(id(sess))

        s_spz = sess.get("spz")
        if not s_spz or str(s_spz).startswith("[ID:"):
            continue
        clean_s = str(s_spz).replace(" ", "").upper()
        d_name = resolve_depot_name(sess.get("depot_name") or "")
        arr_ts = _parse_epoch_safe(sess.get("arrived_at"))
        already_in = False
        for ex in records_out:
            if ex["_clean_spz"] == clean_s and ex["depot_name"] == d_name:
                if abs(_parse_epoch_safe(ex["arrived_at"]) - arr_ts) < 600 or not ex.get("left_at"):
                    already_in = True
                    ex["left_at"] = None
                    break
        if not already_in:
            records_out.insert(0, {
                "depot_name": d_name,
                "spz": s_spz,
                "_clean_spz": clean_s,
                "arrived_at": sess.get("arrived_at"),
                "left_at": None
            })

    # Přísná deduplikace aktivních stání: jedno vozidlo může mít v jednu chvíli nanejvýš 1 aktivní stání
    seen_active_spz = set()
    cleaned_records = []
    for r in records_out:
        spz_k = r.get("_clean_spz") or str(r.get("spz") or "").replace(" ", "").upper()
        if not r.get("left_at"):
            if spz_k in seen_active_spz:
                continue
            seen_active_spz.add(spz_k)
        cleaned_records.append(r)
    records_out = cleaned_records

    for r in records_out:
        r.pop("_clean_spz", None)

    _HISTORIE_RECORDS_CACHE["ts"] = now_t
    _HISTORIE_RECORDS_CACHE["data"] = records_out
    return jsonify(records_out)


@mapa_bp.route('/api/historie/vehicles')
def api_historie_vehicles():
    """Vrací seznam unikátních vozidel, jejich aktuální stav, linku a poslední jízdy."""
    now_t = time.time()
    if now_t - _HISTORIE_VEHICLES_CACHE["ts"] < 30 and _HISTORIE_VEHICLES_CACHE["data"]:
        return jsonify(_HISTORIE_VEHICLES_CACHE["data"])
    vehicles_dict = {}

    _skip_spz = ("Neznámá", "Neznama", "Neznamy", "Aktivní hledání", "Aktivni hledani", "?", "", "None")
    # 1. Nejprve z živé cache mapy
    for bid, bc in safe_bus_cache_items():
        if bc.get("is_train") or bc.get("color_class") == "bg-bug":
            continue
        spz = str(bc.get("spz") or "").strip()
        if not spz or spz in _skip_spz or spz.startswith("[ID:"):
            continue

        in_depot = bool(bc.get("_in_depot") or bc.get("in_depot"))
        status = "depot" if in_depot else "run"
        depot = resolve_depot_name(bc.get("_depot_name") or bc.get("depot_name") or "") if in_depot else ""

        last_seen = None
        if bc.get("last_seen_epoch"):
            from datetime import datetime
            from zoneinfo import ZoneInfo
            try:
                last_seen = datetime.fromtimestamp(bc["last_seen_epoch"], tz=ZoneInfo("Europe/Prague")).isoformat()
            except Exception:
                pass

        v_type = bc.get("vehicle_type") or SPZ_MEMORY.get(spz, {}).get("vehicle_type") or "Autobus IDPK"
        op = bc.get("operator") or bc.get("dopravce") or ("Arriva" if any(x in str(v_type) for x in ["Arriva", "SOR", "Iveco", "MAN", "Setra"]) else "IDPK")

        vehicles_dict[spz] = {
            "spz": spz,
            "type": v_type,
            "operator": op,
            "line": str(bc.get("line") or ""),
            "dest": bc.get("destination") or "",
            "last_seen": last_seen,
            "status": status,
            "depot": depot,
            "trips": []
        }

    # 2. Doplníme z paměti SPZ_MEMORY
    for spz, mem in SPZ_MEMORY.items():
        if not spz or spz in _skip_spz or spz.startswith("[ID:") or spz in vehicles_dict:
            continue
        v_type = mem.get("vehicle_type") or "Autobus IDPK"
        vehicles_dict[spz] = {
            "spz": spz,
            "type": v_type,
            "operator": "IDPK",
            "line": str(mem.get("line") or ""),
            "dest": mem.get("destination") or "",
            "last_seen": None,
            "status": "off",
            "depot": "",
            "trips": []
        }

    # 3. Z bus_history (Local DB + Cloudflare D1 + Turso) vytáhneme poslední jízdy a další SPZ
    all_recent_trips = []
    try:
        from local_db import local_bus_history_get
        all_recent_trips.extend(local_bus_history_get(limit=500))
    except Exception:
        pass

    try:
        from cloudflare_d1 import get_d1_client as _get_d1
        _d1 = _get_d1()
        if not _d1.is_read_blocked():
            d1_trips_raw = _d1.execute("SELECT * FROM bus_trips ORDER BY created_at DESC LIMIT 500")
            for t in (d1_trips_raw or []):
                all_recent_trips.append({
                    "trip_id": t.get("trip_id"),
                    "spz": t.get("spz"),
                    "linka": t.get("linka"),
                    "destination": t.get("last_stop") or "",
                    "start_actual": t.get("first_stop_time"),
                    "end_actual": t.get("last_stop_time"),
                    "status": t.get("status"),
                    "created_at": t.get("created_at")
                })
    except Exception:
        pass

    db = get_db_client()
    if db:
        try:
            h_res = db.table("bus_history").select("trip_id, spz, linka, status, start_actual, end_actual, last_lat, last_lng, end_lat, end_lng, created_at").order("created_at", desc=True).limit(500).execute()
            all_recent_trips.extend(h_res.data or [])
        except Exception as e_h:
            print(f"[API HISTORIE VEHICLES ERROR] {e_h}", flush=True)

    seen_v_trips = set()
    for row in all_recent_trips:
        s = str(row.get("spz") or "").strip()
        if not s or s in _skip_spz or s.startswith("[ID:"):
            continue
        clean_s = s.replace(" ", "").upper()
        if len(clean_s) >= 3 and clean_s[1] == 'T':
            continue
        if s not in vehicles_dict:
            vehicles_dict[s] = {
                "spz": s,
                "type": SPZ_MEMORY.get(s, {}).get("vehicle_type") or "Autobus IDPK",
                "operator": "Arriva",
                "line": str(row.get("linka") or ""),
                "dest": "",
                "last_seen": row.get("end_actual") or row.get("start_actual") or row.get("created_at"),
                "status": "off",
                "depot": "",
                "trips": []
            }
        t_key = f"{s}_{row.get('trip_id') or row.get('created_at')}"
        if t_key in seen_v_trips:
            continue
        seen_v_trips.add(t_key)

        if len(vehicles_dict[s]["trips"]) < 10:
            dest = row.get("destination") or ""
            stat = str(row.get("status") or "")
            if not dest:
                if "posl. zast.:" in stat:
                    dest = stat.split("posl. zast.:")[-1].replace(")", "").strip()
                elif "Konečná:" in stat:
                    dest = stat.split("Konečná:")[-1].split("(")[0].strip()
                elif "konec:" in stat:
                    dest = stat.split("konec:")[-1].replace(")", "").strip()
            vehicles_dict[s]["trips"].append({
                "trip_id": row.get("trip_id"),
                "line": str(row.get("linka") or ""),
                "spoj": str(row.get("spoj_num") or (row.get("linka").split("/")[1].strip() if "/" in str(row.get("linka") or "") else "")),
                "origin": row.get("origin") or "",
                "dest": dest or stat,
                "from": row.get("start_actual") or row.get("created_at"),
                "to": row.get("end_actual") or None,
                "end_lat": row.get("end_lat") or row.get("last_lat"),
                "end_lng": row.get("end_lng") or row.get("last_lng"),
                "end_stop": row.get("end_stop") or dest,
                "status": stat
            })

    res_list = list(vehicles_dict.values())
    _HISTORIE_VEHICLES_CACHE["ts"] = now_t
    _HISTORIE_VEHICLES_CACHE["data"] = res_list
    return jsonify(res_list)


@mapa_bp.route('/api/priority_spoj/<bus_id>', methods=['POST'])
def api_priority_spoj(bus_id):
    """Prioritni fronta: uzivatel vyzada okamzite dotazeni spoje pro dany bus_id.
    Rate-limiting: max 1x za 30s na bus_id, max 5x za minutu na IP."""
    from flask import request as _req
    import time as _t

    now_ts = _t.time()
    client_ip = _req.headers.get('X-Forwarded-For', _req.remote_addr or '').split(',')[0].strip()

    # --- Per-bus rate limit ---
    last_bus_req = _PRIORITY_SPOJ_RATE.get(bus_id, 0)
    if now_ts - last_bus_req < PRIORITY_SPOJ_COOLDOWN_SEC:
        return jsonify({"status": "rate_limited",
                        "message": f"Pockat {int(PRIORITY_SPOJ_COOLDOWN_SEC - (now_ts - last_bus_req))} s"}), 429

    # --- Per-IP rate limit (anti-DDoS): max 5 requestu za 60s ---
    ip_hist = _PRIORITY_SPOJ_RATE_IP = PRIORITY_SPOJ_GLOBAL_LIMIT.setdefault(client_ip, [])
    ip_hist[:] = [t for t in ip_hist if now_ts - t < 60]
    if len(ip_hist) >= 5:
        return jsonify({"status": "rate_limited", "message": "Prilis mnoho pozadavku z teto IP adresy"}), 429
    ip_hist.append(now_ts)

    _PRIORITY_SPOJ_RATE[bus_id] = now_ts

    # Zkontroluj ze bus existuje v cache
    if bus_id not in GLOBAL_BUS_CACHE:
        return jsonify({"status": "not_found", "message": "Bus není aktivní na mapě"}), 404

    c = GLOBAL_BUS_CACHE[bus_id]
    if c.get("is_train"):
        return jsonify({"status": "skip", "message": "Vlaky nemají spoj"}), 400

    if c.get("is_offline"):
        return jsonify({"status": "error", "message": "Vůz je momentálně offline, spoj nelze vyžádat."}), 400

    # Zaradi bus do prioritni fronty (priorita 0 = nejvyssi)
    c["real_linka_spoj"] = None
    c["spoj_num"] = None
    c["tt_is_fetching"] = True
    c["tt_last_fetch"] = None  # Vynuti refetch
    queue_tt_fetch(0, bus_id, c)
    sys_log(f"[PRIORITY] Bus {bus_id} pridan do prioritni fronty spoje (IP={client_ip})")
    return jsonify({"status": "queued", "message": "Požadavek na zjištění spoje byl zařazen do prioritní fronty"})


_LIVE_RESP_CACHE = {}  # is_admin -> (čas, hotové JSON)

@mapa_bp.route('/api/live_buses')
def api_live_buses():
    now = get_prague_time()
    uptime = (now - WORKER_START_TIME).total_seconds() if WORKER_START_TIME else 9999
    
    is_admin, _ = _check_admin_request('admin')
    # Stejná data nepočítat pro každého návštěvníka znovu (sekundu stará odpověď stačí)
    cached = _LIVE_RESP_CACHE.get(is_admin)
    if cached and time.time() - cached[0] < 1.0:
        return Response(cached[1], mimetype="application/json", headers={"Cache-Control": "no-store"})
    buses_to_send = []
    now_ts = now.timestamp()
    for b in LIVE_BUSES_DATA:
        b_copy = dict(b)
        # Dynamický a přesný výpočet stáří polohy a pingu v čase požadavku klienta
        if b_copy.get("last_moved_epoch"):
            b_copy["pos_age_sec"] = round(max(0.0, now_ts - float(b_copy["last_moved_epoch"])))
        if b_copy.get("last_seen_epoch"):
            b_copy["ping_age_sec"] = round(max(0.0, now_ts - float(b_copy["last_seen_epoch"])))

        bid_str = str(b_copy.get("id") or "")
        b_copy["is_watched"] = bool(bid_str in WATCHED_SPZ_BUSES)
        b_copy["is_ignored"] = bool(bid_str in IGNORED_SPZ_ERRORS)
        # Vlaky z PVVD mají VŽDY is_train == True nebo traction == "TRAIN"
        is_tr = bool(b_copy.get("is_train") or b_copy.get("traction") == "TRAIN" or is_train_vehicle(b_copy.get("id"), b_copy.get("line"), b_copy.get("traction")))

        # Autobusy mají reálnou SPZ, model vozu nebo jsou ve vozovně
        spz_val = str(b_copy.get("spz") or "").strip().upper()
        has_real_spz = bool(spz_val and spz_val not in ("NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI"))
        if has_real_spz or b_copy.get("vehicle_type") or b_copy.get("in_depot"):
            is_tr = False

        if is_tr:
            # Vlaky NIKDY nesmí být na mapě jako offline/poslední známá poloha!
            if b_copy.get("color_class") == "bg-lastpos" or b_copy.get("status") == "Poslední známá poloha":
                continue
            b_copy["is_train"] = True
            b_copy["traction"] = "TRAIN"
            b_copy["spz"] = "Neznámá"
            b_copy["spz_verified"] = False
            b_copy["admin_spz_verified"] = False
            b_copy["admin_note"] = ""
            b_copy["admin_driver"] = ""
            b_copy["admin_flag"] = False
        else:
            b_copy["is_train"] = False
            if not is_admin:
                b_copy.pop("admin_driver", None)
        # Prázdné hodnoty se neposílají (JS je bere stejně jako chybějící) – menší přenos na mobilu
        buses_to_send.append({k: v for k, v in b_copy.items() if v is not None and v is not False and v != ""})
            
    resp = jsonify({
        "status": "success",
        "server_time": now.strftime('%H:%M:%S'),
        "server_epoch": now.timestamp(),
        "worker_uptime_seconds": round(uptime),
        "position_source_mode": POSITION_SOURCE_MODE,
        "buses": buses_to_send,
    })
    _LIVE_RESP_CACHE[is_admin] = (time.time(), resp.get_data())
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@mapa_bp.route('/api/debug/gtfs')
def api_debug_gtfs():
    """Diagnosticky endpoint – zkontroluj po deployi ze GTFS funguje."""
    db_exists = os.path.exists(GTFS_DB_PATH)
    db_size = os.path.getsize(GTFS_DB_PATH) if db_exists else 0
    return jsonify({
        "gtfs_loaded": GTFS_LOADED,
        "stop_count": GTFS_STOP_CNT,
        "db_path": GTFS_DB_PATH,
        "db_exists": db_exists,
        "db_size_mb": round(db_size / 1024 / 1024, 2),
        "manual_overrides": len(STOP_OVERRIDES),
        "flagged_stops": len(CONFIDENCE_LOG),
    })


def _bbox_stops(south, west, north, east, max_cells=20000, max_stops=1500):
    """Spolecny pomocnik pro NT i verejny 'Zobrazit zastavky': vrati (list, None)
    s polozkami {key, name, lat, lon, mode, lines} pro zastavky uvnitr bboxu,
    nebo (None, chybova_zprava) pri prilis velkem vyrezu/poctu bodu.
    Zastavky se stejnym nazvem ALE RUZNYM MODEM (napr. Trpisty bus vs Trpisty vlak)
    se vracejí jako dva separatni zaznamy, protoze jsou fyzicky ruzna mista.

    DULEZITE: zahrnuje i RYZE RUCNE pridane zastavky z STOP_OVERRIDES, ktere
    v GTFS vubec nemaji zaznam (admin je vytvoril v NT rezimu pres tlacitko +).
    Bez tohohle by se takova zastavka nikdy nezobrazila na mape, protoze
    GTFS_GRID o ni neví - hledalo by se jen v GTFS datech."""
    if not GTFS_STOPS and not STOP_OVERRIDES:
        return None, "GTFS data nejsou na\u010dtena"
    lat_b0, lat_b1 = round(south / GTFS_GRID_SZ), round(north / GTFS_GRID_SZ)
    lon_b0, lon_b1 = round(west / GTFS_GRID_SZ), round(east / GTFS_GRID_SZ)
    if (lat_b1 - lat_b0 + 1) * (lon_b1 - lon_b0 + 1) > max_cells:
        return None, "V\u00fdb\u011br na map\u011b je moc velk\u00fd - p\u0159ibli\u017e si konkr\u00e9tn\u011bj\u0161\u00ed oblast"
    idxs = set()
    for la_b in range(lat_b0, lat_b1 + 1):
        for lo_b in range(lon_b0, lon_b1 + 1):
            idxs.update(GTFS_GRID.get((la_b, lo_b), ()))
    # Dedup: same name+mode at same coords -> one entry; same name+different mode -> two entries
    seen = {}  # (norm_name, mode_or_none) -> first seen entry
    results = []
    for idx in sorted(idxs):
        name, la, lo = GTFS_STOPS[idx]
        if not (south <= la <= north and west <= lo <= east):
            continue
        key = _norm_txt(name)
        md = GTFS_MODES[idx] if idx < len(GTFS_MODES) else None
        ln = GTFS_LINES[idx] if idx < len(GTFS_LINES) else []
        dedup_key = (key, md)
        if dedup_key not in seen:
            seen[dedup_key] = len(results)
            results.append({"key": key, "name": name, "lat": la, "lng": lo,
                            "mode": md, "lines": ln or []})
        else:
            # Merge lines for duplicate coords with same mode
            existing = results[seen[dedup_key]]
            merged = sorted(set(existing["lines"]) | set(ln or []))
            existing["lines"] = merged

    # Pridej rucne vytvorene zastavky bez GTFS protejsku (nove pres NT +)
    gtfs_dedup_keys = {(r["key"], r["mode"] or "bus") for r in results}
    for comp_key, ov in STOP_OVERRIDES.items():
        parts = comp_key.split('|', 1)
        base_key = parts[0]
        mode = parts[1] if len(parts) > 1 else ov.get("mode", "bus")
        if (base_key, mode) in gtfs_dedup_keys:
            continue  # uz pokryto pres GTFS zaznam vyse (override se aplikuje pozdeji v endpointu)
        la, lo = ov.get("lat"), ov.get("lng")
        if la is None or lo is None:
            continue
        if not (south <= la <= north and west <= lo <= east):
            continue
        results.append({
            "key": base_key, "name": ov.get("name") or base_key, "lat": la, "lng": lo,
            "mode": mode, "lines": ov.get("custom_lines") or [],
        })

    if len(results) > max_stops:
        return None, f"P\u0159\u00edli\u0161 mnoho zast\u00e1vek ve v\u00fdezu ({len(results)}) - p\u0159ibli\u017e si v\u00edc"
    return results, None


def _parse_bbox_args():
    try:
        return (float(request.args.get('south')), float(request.args.get('west')),
                float(request.args.get('north')), float(request.args.get('east')))
    except (TypeError, ValueError):
        return None


@mapa_bp.route('/api/admin/route_stops')
def api_admin_route_stops():
    """NT rezim: vrati zastavky v aktualnim vyrezu, kazda s efektivni
    polohou, mode (bus/train/mixed), lines, manual/flagged/approx/substitute."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizov\u00e1no"}), 401
    bbox = _parse_bbox_args()
    if not bbox:
        return jsonify({"status": "error", "message": "Chyb\u00ed/\u0161patn\u00e9 sou\u0159adnice v\u00fdezu"}), 400
    items, err = _bbox_stops(*bbox)
    if err:
        return jsonify({"status": "error", "message": err})

    stops_out = []
    for s in items:
        key = s["key"]
        gtfs_mode = s.get("mode")
        m_str = gtfs_mode or "bus"
        # OPRAVA: pouzij composite key s modem pro spravne rozliseni
        # bus vs train zastavky se stejnym nazvem
        ov = STOP_OVERRIDES.get(f"{key}|{m_str}")
        if not ov and m_str != "mixed":
            ov = STOP_OVERRIDES.get(f"{key}|mixed")
        eff_lat = ov["lat"] if ov else s["lat"]
        eff_lng = ov["lng"] if ov else s["lng"]
        # Linky: custom_lines (rucne nastavene) maji prednost pred GTFS
        eff_lines = ov["custom_lines"] if (ov and ov.get("custom_lines") is not None) else s.get("lines", [])
        eff_mode = (ov.get("mode") if ov else None) or gtfs_mode
        flag = CONFIDENCE_LOG.get(key)
        flagged = bool(flag and flag.get("confidence") in ("fuzzy", "geocoded", "none"))
        stops_out.append({
            "name": s["name"],
            "display_name": (ov.get("display_name") or "") if ov else "",
            "lat": eff_lat, "lng": eff_lng,
            "mode": eff_mode, "lines": eff_lines,
            "manual": bool(ov), "flagged": flagged,
            "approx": bool(ov and ov.get("approx")),
            "substitute": bool(ov and ov.get("substitute")),
        })

    return jsonify({"status": "success", "stops": stops_out, "count": len(stops_out)})


@mapa_bp.route('/api/stops_search')
def api_stops_search():
    """Autocomplete pro vyhledávání zastávek."""
    query = request.args.get('q', '').strip().lower()
    if not query or len(query) < 2:
        return jsonify({"status": "success", "results": []})
        
    if not GTFS_STOPS:
        return jsonify({"status": "error", "message": "GTFS data nejsou načtena"}), 503

    results = []
    seen = set()
    
    for idx, stop in enumerate(GTFS_STOPS):
        name = stop[0]
        n_lower = name.lower()
        if query in n_lower:
            key = _norm_txt(name)
            if key not in seen:
                seen.add(key)
                priority = 1 if n_lower.startswith(query) else 2
                results.append((priority, name))
                if len(results) > 50:
                    break
                    
    results.sort(key=lambda x: (x[0], x[1]))
    final_names = [r[1] for r in results[:15]]
    return jsonify({"status": "success", "results": final_names})


@mapa_bp.route('/api/stops_near')
def api_stops_near():
    """Vraci zastavky do dane vzdalenosti od bodu (v metrech).
    Zadny limit na pocet - nikdy nehazi 'oblast je prilis velka'."""
    try:
        lat = float(request.args.get('lat'))
        lng = float(request.args.get('lng'))
        radius_m = min(float(request.args.get('radius_m', 3000)), 10000)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Chybí lat/lng"}), 400

    if not GTFS_STOPS:
        return jsonify({"status": "error", "message": "GTFS data nejsou načtena"}), 503

    # Hledej pres GTFS_GRID - rychle, bez skenování vsech 67k zastavek
    pad_deg = radius_m / 100000  # hruba konverze: ~1.1 km/0.01 deg
    lat_b0 = round((lat - pad_deg) / GTFS_GRID_SZ)
    lat_b1 = round((lat + pad_deg) / GTFS_GRID_SZ)
    lon_b0 = round((lng - pad_deg) / GTFS_GRID_SZ)
    lon_b1 = round((lng + pad_deg) / GTFS_GRID_SZ)

    seen = {}
    for la_b in range(lat_b0, lat_b1 + 1):
        for lo_b in range(lon_b0, lon_b1 + 1):
            for idx in GTFS_GRID.get((la_b, lo_b), ()):
                name, la, lo = GTFS_STOPS[idx]
                d = haversine_m(lat, lng, la, lo)
                if d > radius_m:
                    continue
                key = _norm_txt(name)
                m = GTFS_MODES[idx] if idx < len(GTFS_MODES) else None
                m_str = m or "bus"
                ov = STOP_OVERRIDES.get(f"{key}|{m_str}") or STOP_OVERRIDES.get(f"{key}|mixed")
                eff_lat = ov["lat"] if ov else la
                eff_lng = ov["lng"] if ov else lo
                if key not in seen or d < seen[key]["_d"]:
                    seen[key] = {
                        "name": name,
                        "display_name": (ov.get("display_name") or "") if ov else "",
                        "lat": eff_lat, "lng": eff_lng,
                        "approx": bool(ov and ov.get("approx")),
                        "substitute": bool(ov and ov.get("substitute")),
                        "mode": GTFS_MODES[idx] if idx < len(GTFS_MODES) else None,
                        "lines": (ov.get("custom_lines") if ov and ov.get("custom_lines") is not None
                                  else (GTFS_LINES[idx] if idx < len(GTFS_LINES) else [])) or [],
                        "_d": d,
                    }

    stops = [{k: v for k, v in s.items() if k != "_d"} for s in
             sorted(seen.values(), key=lambda x: x["_d"])]
    return jsonify({"status": "success", "stops": stops, "count": len(stops)})


@mapa_bp.route('/api/stops_in_view')
def api_stops_in_view():
    """Verejny endpoint pro 'Zobrazit zastavky' + klik na zastávku = linky.
    DULEZITE: bus a vlak zastavky se stejnym nazvem jsou vráceny jako DVA
    separatni zaznamy (ruzna mista, ruzny mode) - nesmejí se mergeovat."""
    bbox = _parse_bbox_args()
    if not bbox:
        return jsonify({"status": "error", "message": "Chyb\u00ed/\u0161patn\u00e9 sou\u0159adnice v\u00fdezu"}), 400
    items, err = _bbox_stops(*bbox)
    if err:
        return jsonify({"status": "error", "message": err})

    stops_out = []
    for s in items:
        key = s["key"]
        # OPRAVA: pouzit mode z konkretniho zaznamu (bus NEBO train), ne fallback
        # na "bus" - jinak se bus a train zastavka se stejnym nazvem slouci do jedne
        gtfs_mode = s.get("mode")  # muze byt None, 'bus', 'train', 'mixed'
        m_str = gtfs_mode or "bus"
        # Hledej NT override pro TENTO konkretni rezim dopravy:
        ov = STOP_OVERRIDES.get(f"{key}|{m_str}")
        if not ov and m_str != "mixed":
            ov = STOP_OVERRIDES.get(f"{key}|mixed")
        eff_lat = ov["lat"] if ov else s["lat"]
        eff_lng = ov["lng"] if ov else s["lng"]
        eff_lines = ov["custom_lines"] if (ov and ov.get("custom_lines") is not None) else s.get("lines", [])
        # Efektivni mode: override muze menit mode (napr. bylo 'bus', admin
        # opravil na 'train') - pouzij override mode pokud existuje
        eff_mode = (ov.get("mode") if ov else None) or gtfs_mode
        stops_out.append({
            "name": s["name"],
            "display_name": (ov.get("display_name") or "") if ov else "",
            "lat": eff_lat, "lng": eff_lng,
            "mode": eff_mode, "lines": eff_lines,
            "approx": bool(ov and ov.get("approx")),
            "substitute": bool(ov and ov.get("substitute")),
        })

    return jsonify({"status": "success", "stops": stops_out, "count": len(stops_out)})

@mapa_bp.route('/api/admin/save_custom_route', methods=['POST'])
def api_admin_save_custom_route():
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401
    data = request.get_json(silent=True) or {}
    route_key = str(data.get("route_key", "")).strip()
    points = data.get("points")
    if not route_key or not isinstance(points, list):
        return jsonify({"status": "error", "message": "Chybná data"}), 400
    CUSTOM_ROUTES[route_key] = {"coords": points, "waypoints": data.get("waypoints"), "segmentModes": data.get("segmentModes")} if data.get("waypoints") else points
    
    db = get_db_client()
    if db:
        try:
            db.table("custom_routes").upsert({
                "route_key": route_key,
                "points": json.dumps(CUSTOM_ROUTES[route_key], ensure_ascii=False),
                "updated_at": get_prague_time().isoformat(),
            }, on_conflict="route_key").execute()
            return jsonify({"status": "success", "message": "Trasa uložena do Supabase"})
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500
    else:
        return jsonify({"status": "error", "message": "DB nedostupná"}), 500

@mapa_bp.route('/api/admin/save_route_stop_override', methods=['POST'])
def api_admin_save_route_stop_override():
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401
    data = request.get_json(silent=True) or {}
    prev_stop = str(data.get("prev_stop", "")).strip()
    this_stop = str(data.get("this_stop", "")).strip()
    next_stop = str(data.get("next_stop", "")).strip()
    lat = data.get("lat")
    lng = data.get("lng")
    if not this_stop or lat is None or lng is None:
        return jsonify({"status": "error", "message": "Chybná data"}), 400
    
    route_key = f"{_norm_txt(prev_stop)}|{_norm_txt(this_stop)}|{_norm_txt(next_stop)}"
    ROUTE_STOP_OVERRIDES[route_key] = {"lat": float(lat), "lng": float(lng)}
    
    db = get_db_client()
    if db:
        try:
            db.table("route_stop_overrides").upsert({
                "segment_key": route_key,
                "lat": float(lat), "lng": float(lng),
                "updated_at": get_prague_time().isoformat(),
            }, on_conflict="segment_key").execute()
            return jsonify({"status": "success", "message": "Zastávka upravena pro tento směr"})
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500
    else:
        return jsonify({"status": "error", "message": "DB nedostupná"}), 500

@mapa_bp.route('/api/admin/save_stop_override', methods=['POST'])
def api_admin_save_stop_override():
    """NT rezim: ulozi rucne opravenou zastavku natrvalo i do pameti.
    lat/lng jsou povinne jen pro novou zastavku (existujici lze updatovat
    jen flags/display_name/lines bez zmeny polohy)."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizov\u00e1no"}), 401
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    if not name:
        return jsonify({"status": "error", "message": "Chyb\u00ed n\u00e1zev zast\u00e1vky"}), 400

    mode = str(data.get("mode", "bus")).strip()
    key = f"{_norm_txt(name)}|{mode}"
    existing = STOP_OVERRIDES.get(key, {})

    # Souradnice - povinne jen pokud zaznam jeste neexistuje
    try:
        lat = float(data["lat"])
        lng = float(data["lng"])
    except (TypeError, ValueError, KeyError):
        if not existing:
            return jsonify({"status": "error", "message": "\u0160patn\u00e9 nebo chyb\u011bj\u00edc\u00ed sou\u0159adnice"}), 400
        lat = existing["lat"]
        lng = existing["lng"]

    approx = bool(data["approx"]) if "approx" in data else existing.get("approx", False)
    substitute = bool(data["substitute"]) if "substitute" in data else existing.get("substitute", False)
    display_name = str(data["display_name"]).strip() if "display_name" in data else existing.get("display_name", "")
    # custom_lines: None = zachovej GTFS, [] = zadne linky, [...] = konkretni linky
    if "custom_lines" in data:
        cl = data["custom_lines"]
        if cl is None or (isinstance(cl, list) and all(isinstance(x, str) for x in cl)):
            custom_lines = cl
        else:
            custom_lines = existing.get("custom_lines")
    else:
        custom_lines = existing.get("custom_lines")
        
    # mode uz mame vyse

    STOP_OVERRIDES[key] = {
        "lat": lat, "lng": lng, "name": name,
        "approx": approx, "substitute": substitute,
        "display_name": display_name,
        "custom_lines": custom_lines,
        "mode": mode
    }
    base_key = _norm_txt(name)
    CONFIDENCE_LOG.pop(base_key, None)

    db = get_db_client()
    if db:
        try:
            db.table("stop_overrides").upsert({
                "stop_name": name, "lat": lat, "lng": lng,
                "approx": approx, "substitute": substitute,
                "display_name": display_name,
                "custom_lines": json.dumps(custom_lines, ensure_ascii=False) if custom_lines is not None else None,
                "mode": mode,
                "updated_at": get_prague_time().isoformat(),
            }).execute()
        except Exception as e:
            print(f"[NT] Chyba ukl\u00e1d\u00e1n\u00ed do DB: {e}", flush=True)

    return jsonify({"status": "success"})


@mapa_bp.route('/api/admin/delete_stop_override', methods=['POST'])
def api_admin_delete_stop_override():
    """NT rezim: vrati zastavku zpet na automaticky urcenou polohu (GTFS/Nominatim)."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizov\u00e1no"}), 401
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    mode = str(data.get("mode", "bus")).strip()
    if not name:
        return jsonify({"status": "error", "message": "Chyb\u00ed n\u00e1zev zast\u00e1vky"}), 400
    key = f"{_norm_txt(name)}|{mode}"
    STOP_OVERRIDES.pop(key, None)
    db = get_db_client()
    if db:
        try:
            db.table("stop_overrides").delete().eq("stop_name", name).eq("mode", mode).execute()
        except Exception as e:
            print(f"[NT] Chyba maz\u00e1n\u00ed z DB: {e}", flush=True)
    return jsonify({"status": "success"})


@mapa_bp.route('/api/admin/assign_line_to_stop', methods=['POST'])
def api_admin_assign_line_to_stop():
    """NT: priradi linku k zastavce. Linka muze byt zadana jako kratky kod
    ('760') nebo plny ('490760') - ulozi se jako custom_lines.
    Pokud zastavka jeste nema override zaznam, vytvori se s aktualnimi
    GTFS souradnicemi (nebo chyba pokud zastavka v GTFS neni)."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizov\u00e1no"}), 401
    data = request.get_json(silent=True) or {}
    stop_name = str(data.get("stop_name", "")).strip()
    line_str = str(data.get("line", "")).strip()
    remove = bool(data.get("remove", False))
    mode = str(data.get("mode", "bus")).strip()
    if not stop_name or not line_str:
        return jsonify({"status": "error", "message": "Chyb\u00ed n\u00e1zev zast\u00e1vky nebo linky"}), 400

    key = f"{_norm_txt(stop_name)}|{mode}"
    ov = STOP_OVERRIDES.get(key)

    # Ziskej souradnice - z override nebo z GTFS
    if ov:
        lat, lng = ov["lat"], ov["lng"]
    else:
        coords, _ = _lookup_stop_coords(stop_name)
        if not coords:
            return jsonify({"status": "error", "message": f"Zast\u00e1vka '{stop_name}' nebyla nalezena v GTFS ani v NT. Nejprve ji p\u0159idej p\u0159es + tla\u010d\u00edtko."}), 404
        lat, lng = coords

    # Existujici linky
    custom_lines_exist = "custom_lines" in ov if ov else False
    if custom_lines_exist and ov["custom_lines"] is not None:
        cur_lines = list(ov["custom_lines"])
    else:
        # Zacni s GTFS linkami jako zakladem, pokud override vlastnich linek neni vubec definovan
        cur_lines = []
        idxs = GTFS_NAME_IDX.get(key, [])
        for idx in idxs:
            if idx < len(GTFS_LINES):
                cur_lines.extend(GTFS_LINES[idx] or [])
        cur_lines = list(dict.fromkeys(cur_lines))  # dedup

    if remove:
        cur_lines = [l for l in cur_lines if l != line_str and not l.endswith(line_str)]
    else:
        # Pridej linku pokud jeste neni (porovnej suffix i plny retezec)
        already = any(l == line_str or l.endswith(line_str) or line_str.endswith(l) for l in cur_lines)
        if not already:
            cur_lines.append(line_str)
        cur_lines = sorted(set(cur_lines))

    existing = ov or {}
    mode = existing.get("mode", "bus")
    
    STOP_OVERRIDES[key] = {
        "lat": lat, "lng": lng, "name": stop_name,
        "approx": existing.get("approx", False),
        "substitute": existing.get("substitute", False),
        "display_name": existing.get("display_name", ""),
        "custom_lines": cur_lines,
        "mode": mode
    }

    db = get_db_client()
    if db:
        try:
            db.table("stop_overrides").upsert({
                "stop_name": stop_name, "lat": lat, "lng": lng,
                "approx": STOP_OVERRIDES[key]["approx"],
                "substitute": STOP_OVERRIDES[key]["substitute"],
                "display_name": STOP_OVERRIDES[key]["display_name"],
                "custom_lines": json.dumps(cur_lines, ensure_ascii=False),
                "mode": mode,
                "updated_at": get_prague_time().isoformat(),
            }).execute()
        except Exception as e:
            print(f"[NT] Chyba ukl\u00e1d\u00e1n\u00ed linky: {e}", flush=True)

    action = "odebr\u00e1na" if remove else "p\u0159id\u00e1na"
    print(f"[NT] Linka {line_str} {action} k zast\u00e1vce '{stop_name}'. Linky: {cur_lines}", flush=True)
    return jsonify({"status": "success", "lines": cur_lines})


@mapa_bp.route('/api/admin/report_missing_stop', methods=['POST'])
def api_admin_report_missing_stop():
    """Backend-side logging of stops that route-builder couldn't locate.
    Frontend also logs these; this endpoint allows the worker to report them
    server-side so they persist across page reloads."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizov\u00e1no"}), 401
    data = request.get_json(silent=True) or {}
    stop_name = str(data.get("stop_name", "")).strip()
    bus_id = str(data.get("bus_id", "")).strip()
    if stop_name:
        print(f"[ROUTE-MISS] Zast\u00e1vka nenalezena: '{stop_name}' (bus {bus_id})", flush=True)
    return jsonify({"status": "ok"})


@mapa_bp.route('/api/lines_map')
def api_lines_map():
    """Verejny endpoint: vrati zastávky (s pořadím) pro filtrovane linky.
    Parametr q: prefix nebo cele cislo linky (napr. '490', '760', '490735').
    Vraci: {lines: {linka: [stops]}} kde kazdy stop ma name/lat/lng.
    Poradi zastávek je urceno sekvenci z JR (jizda po trase ze zapad na vychod
    nebo sever-jih, na zaklade heuristiky).
    POZNAMKA: pro kazde unikatni cislo linky se zastávky RADI metodou
    nejblizsiho souseda (nearest-neighbor) od prvniho bodu, cimz se ziskava
    priblizna ale vizualne smysluplna trasa bez nutnosti mit ulozene stop_times."""
    q = (request.args.get('q') or '').strip()
    if not GTFS_LOADED:
        return jsonify({'status': 'error', 'message': 'GTFS data nejsou načtena'}), 503

    # Normalizuj dotaz: "490735" -> hledej taky "735", "490735", "735" a "490" (zkraceni)
    # Cesty jake uzivatel zadava v PVVD (490735) vs jak jsou v GTFS (735)
    q_raw = q
    q_digits = re.sub(r'\D', '', q) if q else ''
    # Pokud uzivatel zadal dlouhe cislo (>=6 cifer), zkus taky posledni 3
    q_variants = set([q_digits])
    if len(q_digits) >= 6:
        q_variants.add(q_digits[-3:])  # 490735 -> 735
        q_variants.add(q_digits[-4:])  # 490735 -> 0735
    # Pokud zadal kratke cislo, zkus taky s prefixem (735 -> 490735) - matchuje oba
    q_variants = {v for v in q_variants if v}

    LAT_MIN, LAT_MAX = 49.2, 50.2
    LON_MIN, LON_MAX = 12.4, 13.8
    line_stops = {}
    for idx, ln_list in enumerate(GTFS_LINES):
        if not ln_list:
            continue
        name, la, lo = GTFS_STOPS[idx]
        key = _norm_txt(name)
        m = GTFS_MODES[idx] if idx < len(GTFS_MODES) else None
        m_str = m or "bus"
        ov = STOP_OVERRIDES.get(f"{key}|{m_str}") or STOP_OVERRIDES.get(f"{key}|mixed")
        eff_lat = ov['lat'] if ov else la
        eff_lng = ov['lng'] if ov else lo
        disp = (ov.get('display_name') or '') if ov else ''
        for l in ln_list:
            l_digits = re.sub(r'\D', '', l)
            # Filtruj: pokud q zadano, shoda prefixu ci sufixu
            if not (LAT_MIN <= la <= LAT_MAX and LON_MIN <= lo <= LON_MAX):
                continue
            if q_variants:
                # Match: linka odpovida kterekoliv varianté dotazu
                matched = any(
                    l_digits == v or l_digits.startswith(v) or v == l_digits or
                    (len(v) >= 3 and l_digits == v)
                    for v in q_variants
                )
                if not matched:
                    continue
            if l not in line_stops:
                line_stops[l] = []
            line_stops[l].append({'name': disp or name, 'lat': eff_lat, 'lng': eff_lng})

    line_stops = {l: s for l, s in line_stops.items() if len(s) >= 3}
    if len(line_stops) > 200:
        return jsonify({'status': 'error',
                        'message': f'Nalezeno {len(line_stops)} linek — zadej přesnější číslo (např. 424, 722)'}), 400

    result = {}
    line_names = {}
    for l, stops in line_stops.items():
        # Deduplikuj (stejný bod z více stop_id)
        seen = set()
        unique = []
        for s in stops:
            k = (round(s['lat'],4), round(s['lng'],4))
            if k not in seen:
                seen.add(k)
                unique.append(s)
        # Byla odstraněna problematická sort_stops_nn, která 
        # způsobovala cik-cak spojování bodů linek.
        result[l] = unique
        # Generuj název linky: první zastávka - poslední zastávka
        if len(unique) >= 2:
            first_stop = unique[0].get('name', '')
            last_stop = unique[-1].get('name', '')
            line_names[l] = f"{first_stop} - {last_stop}"
        else:
            line_names[l] = l

    return jsonify({'status': 'success', 'lines': result, 'line_names': line_names, 'count': len(result)})


@mapa_bp.route('/api/admin/report_situace')
def api_admin_report_situace():
    """Vrati posledni zaznamy z REPORT SITUACE bufferu (anomalie, duplikaty SPZ atd.)
    Volano frontendem pro zobrazeni v logu — založka REPORT SITUACE."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizov\u00e1no"}), 401
    limit = min(int(request.args.get("limit", 100)), 200)
    return jsonify({
        "status": "success",
        "entries": list(reversed(_REPORT_SITUACE[-limit:])),
        "total": len(_REPORT_SITUACE),
    })


@mapa_bp.route('/api/admin/system_logs')
def api_admin_system_logs():
    """Vrati zaznamy o kritickych chybach a padech ze systemu."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401
    return jsonify({"status": "success", "logs": list(SYSTEM_LOGS)})

@mapa_bp.route('/api/admin/daily_report')
def api_admin_daily_report_mapa():
    """Vrati denni AI report a procentualni zhodnoceni systemu."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401
    try:
        from daily_reporter import generate_ai_daily_report
        rep = generate_ai_daily_report()
        return jsonify({"status": "success", "report": rep})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@mapa_bp.route('/api/admin/spz_debug')
def api_admin_spz_debug():
    """Vrati podrobny SPZ matching log (posledni zaznamy z _SPZ_DEBUG_LOG).
    Parametry:
      ?limit=N   - max pocet zaznamu (default 200, max 500)
      ?bus_id=X  - filtr na konkretni bus_id
      ?event=X   - filtr na typ eventu (napr. DUP_SPZ_DETECTED, SPZ_NO_MATCH, ...)
      ?spz=X     - filtr na konkretni SPZ
    """
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401
    limit = min(int(request.args.get("limit", 200)), 500)
    bus_id_filter = request.args.get("bus_id", "").strip()
    event_filter = request.args.get("event", "").strip().upper()
    spz_filter = request.args.get("spz", "").strip().upper()
    entries = list(reversed(_SPZ_DEBUG_LOG))
    if bus_id_filter:
        entries = [e for e in entries if str(e.get("bus_id", "")) == bus_id_filter]
    if event_filter:
        entries = [e for e in entries if event_filter in (e.get("event") or "").upper()]
    if spz_filter:
        entries = [e for e in entries if spz_filter in (e.get("spz") or "").upper()]
    return jsonify({
        "status": "success",
        "entries": entries[:limit],
        "total_in_buffer": len(_SPZ_DEBUG_LOG),
        "filters_applied": {
            "bus_id": bus_id_filter or None,
            "event": event_filter or None,
            "spz": spz_filter or None,
        },
    })


@mapa_bp.route('/api/admin/arriva_stats')
def api_admin_arriva_stats():
    """Vrati statistiky Arriva API fetche (OK/fail/empty pocty, posledni chyba).
    Pomaha zjistit zda Arriva API blokuje nebo vraci prazdne odpovedi."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401
    total = _arriva_fetch_stats["ok"] + _arriva_fetch_stats["fail"] + _arriva_fetch_stats["empty"]
    ok_pct = round(_arriva_fetch_stats["ok"] / total * 100, 1) if total > 0 else 0
    return jsonify({
        "status": "success",
        "stats": {
            "ok": _arriva_fetch_stats["ok"],
            "fail": _arriva_fetch_stats["fail"],
            "empty": _arriva_fetch_stats["empty"],
            "total": total,
            "ok_percent": ok_pct,
            "last_fail_reason": _arriva_fetch_stats.get("last_fail_reason"),
            "last_ok_bus_count": _arriva_fetch_stats.get("last_ok_cnt", 0),
        },
        "spz_debug_buffer_size": len(_SPZ_DEBUG_LOG),
        "active_buses": len(GLOBAL_BUS_CACHE),
    })


@mapa_bp.route('/api/admin/clean_trains', methods=['POST'])
def admin_clean_trains():
    is_admin, _ = _check_admin_request('superadmin')
    if not is_admin:
        return jsonify({"error": "unauthorized"}), 401
    db = get_db_client()
    if not db or not HAS_SUPABASE:
        return jsonify({"error": "DB nedostupna"}), 503

    try:
        _purge_trains_everywhere(db)
        return jsonify({"status": "ok", "message": "Trains cleaned everywhere"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@mapa_bp.route('/api/admin/line_stops')
def api_admin_line_stops():
    """NT linka-editor: vrati vsechny zastavky pro dané číslo linky Z CELE GTFS DB,
    BEZ JAKEHOKOLI BBOXU. Pouziva GTFS_LINES pole (nacitane z DB), takze staci
    zadne sitove pozadavky, vsechno je v pameti.

    Hledani je flexibilni: '722' najde zastavky kde je linka '722', '490722'
    i '722' se berou jako ekvivalentni — porovna se suffix i cele cislo."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizov\u00e1no"}), 401
    line_q = (request.args.get("line") or "").strip()
    if not line_q:
        return jsonify({"status": "error", "message": "Chybi cislo linky"}), 400
    if not GTFS_LOADED:
        return jsonify({"status": "error", "message": "GTFS data nejsou nactena"}), 503

    # Normalizuj dotaz pro flexibilni porovnani
    q_norm = re.sub(r'\D', '', line_q)  # jen cislice

    matches = []
    seen_key = {}  # norm_name -> index do matches (pro deduplikaci)
    for idx, ln_list in enumerate(GTFS_LINES):
        if not ln_list:
            continue
        found = False
        for l in ln_list:
            l_norm = re.sub(r'\D', '', l)
            if l_norm == q_norm or l_norm.endswith(q_norm) or q_norm.endswith(l_norm):
                found = True
                break
        if not found:
            continue
        name, la, lo = GTFS_STOPS[idx]
        key = _norm_txt(name)
        m = GTFS_MODES[idx] if idx < len(GTFS_MODES) else None
        m_str = m or "bus"
        ov = STOP_OVERRIDES.get(f"{key}|{m_str}") or STOP_OVERRIDES.get(f"{key}|mixed")
        eff_lat = ov["lat"] if ov else la
        eff_lng = ov["lng"] if ov else lo
        eff_lines = (ov.get("custom_lines") if ov and ov.get("custom_lines") is not None else ln_list) or []
        md = GTFS_MODES[idx] if idx < len(GTFS_MODES) else None

        if key in seen_key:
            # Stejna zastavka na jine nastupisté — jen sluc linky
            matches[seen_key[key]]["lines"] = sorted(set(matches[seen_key[key]]["lines"]) | set(eff_lines))
            continue
        seen_key[key] = len(matches)
        matches.append({
            "name": name,
            "display_name": (ov.get("display_name") or "") if ov else "",
            "lat": eff_lat, "lng": eff_lng,
            "mode": md, "lines": eff_lines,
            "manual": bool(ov),
            "approx": bool(ov and ov.get("approx")),
        })

    return jsonify({
        "status": "success",
        "stops": matches,
        "count": len(matches),
        "line_query": line_q,
    })


@mapa_bp.route('/api/bus_detail/<bus_id>')
def api_bus_detail(bus_id):
    try:
        cb = int(time.time() * 1000)
        hdr = {'User-Agent': 'Mozilla/5.0', 'X-Requested-With': 'XMLHttpRequest', 'Referer': 'https://pvvd.idpk.cz/'}
        
        info_html = ""
        tt_html = ""
        
        # Nejprve zkusíme načíst JŘ z PVVD
        try:
            with opener.open(urllib.request.Request(
                    f"https://pvvd.idpk.cz/Ajax/GetTimetable?vehicleNumber={bus_id}&currentStopId=0&_={cb}",
                    headers=hdr), timeout=4) as r:
                tt_html = r.read().decode('utf-8')
        except Exception:
            tt_html = ""
            
        # Pokud se jízdní řád nepodařilo načíst z PVVD, zkusíme použít naši CACHE
        if not tt_html or "nepodařilo načíst" in tt_html:
            if bus_id in GLOBAL_BUS_CACHE and GLOBAL_BUS_CACHE[bus_id].get("tt_html"):
                tt_html = GLOBAL_BUS_CACHE[bus_id]["tt_html"]
                
        # Pokud cache stále nemáme, nebo selhalo i to
        if not tt_html or "nepodařilo načíst" in tt_html:
             tt_html = "<p style='color:#94a3b8;'>Jízdní řád není momentálně pro tento spoj dostupný (ani v paměti bota).</p>"

        # Strip active script/event handlers from upstream timetable HTML
        tt_html = re.sub(r'(?is)<script[^>]*>.*?</script>', '', tt_html)
        tt_html = re.sub(r'(?is)<(iframe|object|embed)[^>]*>.*?</\1>', '', tt_html)
        tt_html = re.sub(r"""(?i)\son\w+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", '', tt_html)
        tt_html = re.sub(r"""(?i)(href|src)\s*=\s*(['"]?)\s*javascript:""", r'\1=\2#blocked:', tt_html)
        return f"""<div style="background:#0f172a;color:white;font-family:sans-serif;">
        <div style="background:#1e293b;padding:12px;border-radius:6px;margin-bottom:12px;">{info_html}</div>
        <div style="overflow-x:auto;"><style>table{{border-collapse:collapse;width:100%}}th,td{{border:1px solid #334155;padding:6px 10px;text-align:left}}th{{background:#0f172a;color:#38bdf8}}tr:hover td{{background:#1e293b}}.current{{background:#166534!important;font-weight:bold}}
        </style>{tt_html}</div></div>"""
    except Exception as e:
        return f"<p style='color:#ef4444;padding:20px;'>Chyba: {html.escape(str(e))}</p>"




@mapa_bp.route('/api/bus_summary/<path:query>')
def api_bus_summary(query):
    """Vrací poslední známá data o autobusu (podle SPZ nebo bus_id).
    Hledá nejprve v živé cache (GLOBAL_BUS_CACHE), poté v bus_history a depot_history."""
    q = str(query or "").strip()
    if not q:
        return jsonify({"found": False, "message": "Zadejte SPZ nebo Bus ID"})
    
    norm_q = _norm_txt(q)
    
    # 1. Hledání v živé cache
    for bid, bc in safe_bus_cache_items():
        bc_spz = bc.get("spz", "")
        if str(bid).strip() == q or _norm_txt(bc_spz) == norm_q or q.upper() in str(bc_spz).upper():
            dest = bc.get("destination") or "Neznámý cíl"
            stop = bc.get("last_stop_name") or bc.get("nearest_stop") or bc.get("real_zastavka") or ""
            lat = bc.get("lat")
            lng = bc.get("lng")
            stat = resolve_depot_name(bc.get("status") or "V provozu")
            raw_d = bc.get("raw_delay") or bc.get("delay") or 0
            try:
                raw_d = int(float(raw_d))
            except Exception:
                raw_d = 0
            return jsonify({
                "found": True,
                "is_live": True,
                "bus_id": str(bid),
                "spz": bc_spz or "Neznámá",
                "vehicle_type": bc.get("vehicle_type") or "Autobus IDPK",
                "line": bc.get("line") or "Bez linky",
                "destination": dest,
                "status": stat,
                "raw_delay": raw_d,
                "nearest_stop": stop,
                "lat": lat,
                "lng": lng,
                "last_seen": "Právě teď (Živě)",
                "track_url": f"/mapa?track={bid}" if bid else f"/mapa#{lat},{lng}",
            })
            
    # 2. Hledání v bus_history (databáze)
    db = get_db_client()
    if db:
        try:
            res = db.table("bus_history").select("*").eq("spz", q).order("created_at", desc=True).limit(1).execute()
            if not res.data:
                res = db.table("bus_history").select("*").ilike("spz", f"%{q}%").order("created_at", desc=True).limit(1).execute()
            if not res.data and q.isdigit():
                res = db.table("bus_history").select("*").ilike("trip_id", f"%{q}%").order("created_at", desc=True).limit(1).execute()
                
            if res.data:
                row = res.data[0]
                lat = row.get("end_lat") or row.get("last_lat")
                lng = row.get("end_lng") or row.get("last_lng")
                stat = resolve_depot_name(row.get("status") or "Ukončeno")
                stop = ""
                if "posl. zast.:" in stat:
                    stop = stat.split("posl. zast.:")[-1].replace(")", "").strip()
                elif "Konečná:" in stat:
                    stop = stat.split("Konečná:")[-1].split("(")[0].strip()
                return jsonify({
                    "found": True,
                    "is_live": False,
                    "bus_id": str(row.get("trip_id") or "").replace("TRIP-", "").replace("PARKED-", ""),
                    "spz": row.get("spz") or "Neznámá",
                    "vehicle_type": "Autobus IDPK",
                    "line": row.get("linka") or "---",
                    "destination": stop or "Poslední jízda",
                    "status": stat,
                    "raw_delay": 0,
                    "nearest_stop": stop,
                    "lat": lat,
                    "lng": lng,
                    "last_seen": row.get("end_actual") or row.get("start_actual") or str(row.get("created_at") or "")[:16],
                    "track_url": f"/mapa#{lat},{lng}" if lat and lng else "/mapa",
                })
        except Exception as e_db:
            print(f"[API BUS SUMMARY DB ERROR] {e_db}", flush=True)
            
    return jsonify({"found": False, "message": f"Vůz '{q}' nebyl v databázi nalezen."})

@mapa_bp.route('/api/history_full')
def api_history_full():
    db = get_db_client()
    if not db:
        return jsonify({"data": [], "error": "DB nedostupn\u00e1"})
    try:
        res = db.table("bus_history").select("*").order("created_at", desc=True).limit(200).execute()
        return jsonify({"data": res.data})
    except Exception as e:
        return jsonify({"data": [], "error": str(e)})


@mapa_bp.route('/api/history_spz/<spz>')
@mapa_bp.route('/api/historie/vehicle/<spz>')
def api_history_spz(spz):
    clean_spz = spz.strip()
    norm_key = normalize_spz_key(clean_spz)
    clean_no_space = clean_spz.replace(" ", "").upper()
    spaced_spz = f"{clean_no_space[:3]} {clean_no_space[3:]}" if len(clean_no_space) == 7 else clean_spz
    spz_variants = list(dict.fromkeys([clean_spz, clean_no_space, spaced_spz]))
    
    # 1. Živá data vozidla z GLOBAL_BUS_CACHE / SPZ_MEMORY
    live_bus = None
    for bid, bc in safe_bus_cache_items():
        if bc.get("spz") and normalize_spz_key(bc.get("spz")) == norm_key:
            live_bus = bc
            break

    # 2. Načtení dat z lokální SQLite DB
    from local_db import local_bus_history_get, local_depot_history_get
    local_trips = local_bus_history_get(spz=clean_spz, limit=1000)
    local_depots = local_depot_history_get(spz=clean_spz, limit=500)

    # 2b. Načtení dat z Cloudflare D1 (hlavní telemetrická DB)
    d1_trips = []
    d1_depots = []
    try:
        from cloudflare_d1 import get_d1_client as _get_d1
        _d1 = _get_d1()
        if not _d1.is_read_blocked():
            bid_cand = live_bus.get("bus_id") if live_bus else None
            if not bid_cand:
                reg = _d1.execute("SELECT bus_id FROM spz_registry WHERE spz = ? OR spz = ?", [clean_no_space, spaced_spz])
                if reg: bid_cand = reg[0].get("bus_id")

            q_params = [clean_no_space, spaced_spz, clean_spz]
            q_where = "spz = ? OR spz = ? OR spz = ?"
            if bid_cand:
                q_where += " OR bus_id = ?"
                q_params.append(str(bid_cand))

            d1_trips_raw = _d1.execute(f"SELECT * FROM bus_trips WHERE {q_where} ORDER BY created_at DESC LIMIT 1000", q_params)
            for t in (d1_trips_raw or []):
                d1_trips.append({
                    "trip_id": t.get("trip_id"),
                    "spz": t.get("spz"),
                    "linka": t.get("linka"),
                    "spoj_num": t.get("spoj") or "",
                    "origin": t.get("first_stop") or "",
                    "destination": t.get("last_stop") or "",
                    "start_scheduled": t.get("first_stop_time"),
                    "start_actual": t.get("first_stop_time"),
                    "end_actual": t.get("last_stop_time"),
                    "last_lat": t.get("end_lat"),
                    "last_lng": t.get("end_lng"),
                    "end_lat": t.get("end_lat"),
                    "end_lng": t.get("end_lng"),
                    "end_stop": t.get("last_stop") or "",
                    "status": t.get("status") or "COMPLETED",
                    "created_at": t.get("created_at"),
                    "updated_at": t.get("created_at")
                })

            d1_depots_raw = _d1.execute(f"SELECT * FROM depot_history WHERE ({q_where}) AND (bus_id NOT LIKE 'SYSTEM_%' AND spz != 'BACKUP') ORDER BY arrived_at DESC LIMIT 500", q_params)
            for d in (d1_depots_raw or []):
                d1_depots.append({
                    "depot_name": d.get("depot_name"),
                    "spz": d.get("spz"),
                    "arrived_at": d.get("arrived_at"),
                    "left_at": d.get("left_at")
                })
    except Exception as e_d1_vh:
        print(f"[HISTORIE-D1] Chyba načtení historie vozu: {e_d1_vh}", flush=True)

    # 2c. Doplnění živého pobytu ve vozovně z paměti DEPOT_ACTIVE_SESSIONS
    for s_k, s_act in DEPOT_ACTIVE_SESSIONS.items():
        if (s_act.get("spz") and normalize_spz_key(s_act.get("spz")) == norm_key) or (live_bus and s_act.get("bus_id") == str(live_bus.get("bus_id"))):
            d_name = resolve_depot_name(s_act.get("depot_name") or "")
            if d_name:
                local_depots.insert(0, {
                    "depot_name": d_name,
                    "spz": s_act.get("spz") or clean_spz,
                    "arrived_at": s_act.get("arrived_at"),
                    "left_at": None
                })
            break

    # 3. Načtení dat z Cloud DB (Supabase)
    cloud_trips = []
    cloud_depots = []
    db = get_db_client()
    if db:
        try:
            or_filter = ",".join([f"spz.eq.{v}" for v in spz_variants] + [f"spz.ilike.%{clean_no_space}%"])
            res = db.table("bus_history").select("*").or_(or_filter).order("created_at", desc=True).limit(1000).execute()
            cloud_trips = res.data or []
        except Exception:
            try:
                res = db.table("bus_history").select("*").in_("spz", spz_variants).order("created_at", desc=True).limit(1000).execute()
                cloud_trips = res.data or []
            except Exception:
                pass
        if not d1_depots:
            try:
                or_filter = ",".join([f"spz.eq.{v}" for v in spz_variants] + [f"spz.ilike.%{clean_no_space}%"])
                depot_res = db.table("depot_history").select("*").or_(or_filter).order("arrived_at", desc=True).limit(500).execute()
                cloud_depots = depot_res.data or []
            except Exception:
                try:
                    depot_res = db.table("depot_history").select("*").in_("spz", spz_variants).order("arrived_at", desc=True).limit(500).execute()
                    cloud_depots = depot_res.data or []
                except Exception:
                    pass

    # 4. Sloučení a deduplikace jízd (podle trip_id + smart collapsing)
    raw_candidates = []
    seen_raw_tids = set()
    for t in (d1_trips + local_trips):
        tid = t.get("trip_id")
        if tid and tid in seen_raw_tids:
            continue
        if tid: seen_raw_tids.add(tid)
        raw_candidates.append(t)

    for t in cloud_trips:
        tid = t.get("trip_id")
        if tid and tid in seen_raw_tids:
            continue
        if tid: seen_raw_tids.add(tid)
        raw_candidates.append({
            "trip_id": t.get("trip_id"),
            "spz": t.get("spz"),
            "linka": t.get("linka"),
            "spoj_num": t.get("spoj_num") or (t.get("linka").split("/")[1].strip() if "/" in str(t.get("linka") or "") else ""),
            "origin": t.get("origin") or "",
            "destination": t.get("destination") or "",
            "start_scheduled": t.get("start_scheduled"),
            "start_actual": t.get("start_actual"),
            "end_actual": t.get("end_actual"),
            "last_lat": t.get("end_lat") or t.get("last_lat"),
            "last_lng": t.get("end_lng") or t.get("last_lng"),
            "end_lat": t.get("end_lat") or t.get("last_lat"),
            "end_lng": t.get("end_lng") or t.get("last_lng"),
            "end_stop": t.get("end_stop") or (t.get("status").split("posl. zast.:")[1].replace(")", "").strip() if "posl. zast.:" in str(t.get("status") or "") else (t.get("status").split("konec:")[1].replace(")", "").strip() if "konec:" in str(t.get("status") or "") else "")),
            "status": t.get("status"),
            "created_at": t.get("created_at"),
            "updated_at": t.get("updated_at"),
        })

    def _parse_epoch_safe(ts):
        if not ts: return 0.0
        try:
            s = str(ts).strip().replace("T", " ").replace("Z", "")
            if "+" in s: s = s.split("+")[0]
            if "." in s: s = s.split(".")[0]
            from datetime import datetime
            return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except Exception:
            return 0.0

    def _get_trip_epoch(x):
        tid = str(x.get("trip_id") or "")
        if "-" in tid:
            last = tid.split("-")[-1]
            if last.isdigit() and len(last) in (9, 10, 11):
                try:
                    val = float(last)
                    if 1000000000 < val < 2500000000:
                        return val
                except Exception:
                    pass
        ep = _parse_epoch_safe(x.get("created_at"))
        if ep > 0.0:
            return ep
        for k in ("start_actual", "start_scheduled", "end_actual", "updated_at"):
            val = _parse_epoch_safe(x.get(k))
            if val > 0.0:
                return val
        return 0.0

    # Smart collapsing: odstraní duplicity a spojí identické/přečíslované jízdy
    merged_trips = []
    for t in raw_candidates:
        linka = str(t.get("linka") or "").strip()
        start = str(t.get("start_actual") or t.get("start_scheduled") or "").strip()
        end = str(t.get("end_actual") or "").strip()
        date_str = str(t.get("created_at") or "")[:10]
        ep = _get_trip_epoch(t)
        
        matched = False
        for ex in merged_trips:
            ex_linka = str(ex.get("linka") or "").strip()
            ex_date = str(ex.get("created_at") or "")[:10]
            ex_start = str(ex.get("start_actual") or ex.get("start_scheduled") or "").strip()
            ex_end = str(ex.get("end_actual") or "").strip()
            ex_ep = _get_trip_epoch(ex)
            
            # Shodná linka a stejné datum
            if linka and ex_linka and (linka == ex_linka or linka.split('/')[0].strip() == ex_linka.split('/')[0].strip()) and date_str and ex_date == date_str:
                # 1. Shoda času startu v rozmezí 15 minut
                if ":" in start and ":" in ex_start:
                    try:
                        sh1, sm1 = map(int, start.split(":")[:2])
                        sh2, sm2 = map(int, ex_start.split(":")[:2])
                        if abs((sh1 * 60 + sm1) - (sh2 * 60 + sm2)) <= 15:
                            matched = True
                    except Exception:
                        pass
                # 2. Shoda času dojezdu v rozmezí 15 minut
                if not matched and ":" in end and ":" in ex_end:
                    try:
                        eh1, em1 = map(int, end.split(":")[:2])
                        eh2, em2 = map(int, ex_end.split(":")[:2])
                        if abs((eh1 * 60 + em1) - (eh2 * 60 + em2)) <= 15:
                            matched = True
                    except Exception:
                        pass
                # 3. Epochy v rozmezí 900 sekund (15 minut)
                if not matched and ep > 0 and ex_ep > 0 and abs(ep - ex_ep) <= 900:
                    matched = True

                if matched:
                    if not ex.get("end_actual") and t.get("end_actual"):
                        ex["end_actual"] = t.get("end_actual")
                    if not ex.get("start_actual") and t.get("start_actual"):
                        ex["start_actual"] = t.get("start_actual")
                    if not ex.get("destination") and t.get("destination"):
                        ex["destination"] = t.get("destination")
                    if not ex.get("end_stop") and t.get("end_stop"):
                        ex["end_stop"] = t.get("end_stop")
                    if not ex.get("origin") and t.get("origin"):
                        ex["origin"] = t.get("origin")
                    if not ex.get("end_lat") and t.get("end_lat"):
                        ex["end_lat"] = t.get("end_lat")
                        ex["end_lng"] = t.get("end_lng")
                    break
        if not matched:
            merged_trips.append(dict(t))

    merged_trips.sort(key=_get_trip_epoch, reverse=True)

    # 5. Sloučení a inteligentní deduplikace vozoven (5 minut tolerance, normalizace jmen)

    raw_depots = d1_depots + local_depots + cloud_depots
    raw_depots.sort(key=lambda d: _parse_epoch_safe(d.get("arrived_at")), reverse=True)
    merged_depots = []

    for d in raw_depots:
        d_name = resolve_depot_name(d.get("depot_name") or "")
        arr_ts = _parse_epoch_safe(d.get("arrived_at"))
        if not d_name or arr_ts == 0.0:
            continue

        is_dup = False
        for ex in merged_depots:
            if ex["depot_name"] == d_name:
                ex_arr_ts = _parse_epoch_safe(ex["arrived_at"])
                if abs(arr_ts - ex_arr_ts) < 300:
                    is_dup = True
                    if not ex.get("left_at") and d.get("left_at"):
                        ex["left_at"] = d.get("left_at")
                    break
        if not is_dup:
            merged_depots.append({
                "depot_name": d_name,
                "spz": d.get("spz") or clean_spz,
                "arrived_at": d.get("arrived_at"),
                "left_at": d.get("left_at")
            })

    # Doplnění aktivní relace vozovny (pouze pokud již není evidována)
    for s_key, sess in list(DEPOT_ACTIVE_SESSIONS.items()):
        s_spz = sess.get("spz") or ""
        if normalize_spz_key(s_spz) == norm_key:
            act_depot = resolve_depot_name(sess.get("depot_name") or "")
            act_arr_ts = _parse_epoch_safe(sess.get("arrived_at"))
            already_there = False
            for ex in merged_depots:
                if ex["depot_name"] == act_depot and (abs(_parse_epoch_safe(ex["arrived_at"]) - act_arr_ts) < 600 or not ex.get("left_at")):
                    already_there = True
                    ex["left_at"] = None
                    break
            if not already_there:
                merged_depots.insert(0, {
                    "depot_name": act_depot,
                    "spz": s_spz,
                    "arrived_at": sess.get("arrived_at"),
                    "left_at": None
                })
            break

    merged_depots.sort(key=lambda x: str(x.get("arrived_at") or ""), reverse=True)

    # Metadata vozidla
    mem_obj = {}
    for v_var in spz_variants:
        if v_var in SPZ_MEMORY:
            mem_obj = SPZ_MEMORY[v_var]
            break

    v_type = (live_bus.get("vehicle_type") if live_bus else None) or mem_obj.get("vehicle_type") or "Autobus IDPK"
    op = (live_bus.get("operator") if live_bus else None) or "Arriva"
    driver = (live_bus.get("admin_driver") if live_bus else None) or mem_obj.get("admin_driver") or ""
    note = (live_bus.get("admin_note") if live_bus else None) or mem_obj.get("admin_note") or ""

    curr_line = (live_bus.get("line") if live_bus else None) or ""
    curr_dest = (live_bus.get("destination") if live_bus else None) or ""
    curr_status = (live_bus.get("status") if live_bus else None) or "Offline"
    curr_lat = live_bus.get("lat") if live_bus else None
    curr_lng = live_bus.get("lng") if live_bus else None
    curr_stop = (live_bus.get("nearest_stop") or live_bus.get("real_zastavka")) if live_bus else ""

    return jsonify({
        "spz": clean_spz,
        "type": v_type,
        "operator": op,
        "driver": driver,
        "note": note,
        "live": {
            "line": curr_line,
            "destination": curr_dest,
            "status": curr_status,
            "lat": curr_lat,
            "lng": curr_lng,
            "stop": curr_stop,
            "in_depot": bool(live_bus and (live_bus.get("_in_depot") or live_bus.get("in_depot"))),
            "depot_name": resolve_depot_name(live_bus.get("depot_name") or "") if live_bus else ""
        },
        "trips": merged_trips,
        "data": merged_trips,
        "depot_visits": merged_depots
    })

# === ROUTE BACKEND (GTFS in-memory + Nominatim fallback per zastavku) ===

def _geocode_stop(stop_name, anchor=None, max_anchor_dist_m=20000):
    """Nominatim geocoding - fallback pro zastavky ktere GTFS nema.
    `anchor` (lat, lon) - pokud zadan, preferuje vysledek nejblizsi anchoru
    misto pevneho stredu Plzne (presnejsi pro trasy mimo Plzensky kraj).
    Pokud i nejblizsi vysledek je dal nez `max_anchor_dist_m`, povazuje se
    za nedukazpodobnou shodu a vrati se None - radsi chybejici tecka nez
    spatne umistena (napr. uplne jine mesto se shodnym nazvem ulice/objektu)."""
    key = (stop_name.strip().lower(), anchor)
    if key in _stop_geo_cache:
        return _stop_geo_cache[key]
    ref_lat, ref_lon = anchor if anchor else (49.74, 13.37)
    try:
        bbox = "viewbox=11.8%2C50.5%2C14.1%2C49.1&bounded=1"
        q = _uparse.quote(stop_name)
        url = f"https://nominatim.openstreetmap.org/search?q={q}&format=json&limit=3&countrycodes=cz&{bbox}"
        req = urllib.request.Request(url, headers={"User-Agent": "OIS-IDPK/1.0"})
        with urllib.request.urlopen(req, timeout=2.5) as r:
            res = json.loads(r.read().decode())
        if res:
            best = min(res, key=lambda x: haversine_m(ref_lat, ref_lon, float(x["lat"]), float(x["lon"])))
            d = haversine_m(ref_lat, ref_lon, float(best["lat"]), float(best["lon"]))
            if d > max_anchor_dist_m:
                _stop_geo_cache[key] = None
                return None
            coords = (float(best["lat"]), float(best["lon"]))
            _stop_geo_cache[key] = coords
            return coords
    except Exception:
        pass
    _stop_geo_cache[key] = None
    return None


def _fetch_tt_stops(bus_id):
    stop_names, stop_times, current_idx = [], [], 0
    try:
        cb = int(time.time() * 1000)
        hdr = {'User-Agent': 'Mozilla/5.0', 'X-Requested-With': 'XMLHttpRequest', 'Referer': 'https://pvvd.idpk.cz/'}
        url = f"https://pvvd.idpk.cz/Ajax/GetTimetable?vehicleNumber={bus_id}&currentStopId=0&_={cb}"
        with opener.open(urllib.request.Request(url, headers=hdr), timeout=5) as r:
            tt = r.read().decode("utf-8")
        import html as _html
        for row_m in re.finditer(r'<tr[^>]*>(.*?)</tr>', tt, re.DOTALL | re.IGNORECASE):
            cells = [re.sub(r'<[^>]+>', '', x).strip()
                     for x in re.findall(r'<td[^>]*>(.*?)</td>', row_m.group(1), re.DOTALL | re.IGNORECASE)]
            if cells and cells[0] and len(cells[0]) > 1:
                stop_names.append(_html.unescape(cells[0]))
                stop_times.append(cells[1] if len(cells) > 1 else "")
        cur_matches = re.findall(r"""class=["'"]current["'"][^>]*>.*?<td[^>]*>(.*?)</td>""", tt, re.DOTALL | re.IGNORECASE)
        if cur_matches:
            cur = re.sub(r'<[^>]+>', '', cur_matches[0]).strip()
            for i, s in enumerate(stop_names):
                if s.lower() == cur.lower():
                    current_idx = i
                    break
    except Exception as e:
        print(f"[ROUTE] JR fetch chyba: {e}")
    return stop_names, stop_times, current_idx


@mapa_bp.route('/api/bus_route/<bus_id>')
def api_bus_route(bus_id):
    """Vrati seznam zastavek s GPS pro vykresleni trasy na mape.

    Opravena verze: pouziva GTFS in-memory index (nacten pri startu) pro kazdou
    zastavku, s fallbackem na Nominatim jen pro zastavky ktere GTFS nema.

    DULEZITA OPRAVA presnosti: stejny nazev zastavky existuje v GTFS databazi
    casto vicekrat napric celou CR (napr. "Nova Ves" 24x v ruznych mestech).
    Aby se vzdy vybrala ta spravna (na trase tohoto busu, ne nahodne nekde
    jinde v republice), se pouziva geograficka "kotva" (anchor), ktera se
    postupne posouva podel trasy: zacina na aktualni poloze busu a po kazde
    uspesne najdene zastavce se presune na jeji souradnice. Diky tomu zustava
    vyber zastavek geograficky souvisly misto skakani po cele CR.

    DVOUFAZOVE RESENI KVULI RYCHLOSTI:
    1) Sekvencni GTFS pruchod (rychly, bez site) - drzi spravne navazujici
       anchor retezeni pro presnost.
    2) Zastavky, ktere GTFS nenasel, se hledaji pres Nominatim VSECHNY
       NAJEDNOU paralelne (thread pool) - misto jedna po druhe. Tohle byl
       hlavni duvod proc hledani trasy trvalo dlouho (kazdy Nominatim dotaz
       az 2.5s, sekvencne se to scitalo).

    Kazda zastavka v odpovedi nese "confidence": "manual" (rucne opraveno v NT
    rezimu - nejjistejsi), "exact" (presna shoda nazvu), "fuzzy" (shoda podle
    prekryvu slov - o neco mene jista), "geocoded" (dohledano pres Nominatim -
    nejmene presne) nebo "none" (nenalezeno). Frontend muze "fuzzy"/"geocoded"
    zvyraznit jinak, at je videt, ktere body trasy jsou jistejsi a ktere je
    radno brat s rezervou.
    """
    c = GLOBAL_BUS_CACHE.get(bus_id)
    if not c:
        return jsonify({"stops": [], "error": "Bus nenalezen"})

    stop_names, stop_times, current_idx = _fetch_tt_stops(bus_id)
    if not stop_names:
        return jsonify({"stops": [], "error": "Zastavky nenalezeny v JR PVVD"})

    result = [None] * len(stop_names)
    seen = {}
    pending = []  # (index, name_c, anchor_v_danou_chvili) - pro Nominatim fallback
    anchor = (c.get("lat"), c.get("lng")) if c.get("lat") and c.get("lng") else None
    bus_mode = "train" if c.get("is_train") else "bus"

    # ── PASS 1: sekvencni GTFS pruchod s anchor retezenim ───────────────────
    for i, (name, t) in enumerate(zip(stop_names, stop_times)):
        name_c = name.strip()

        if name_c in seen:
            prev_lat, prev_lng = seen[name_c]
            result[i] = {
                "name": name_c, "time": t,
                "lat": (prev_lat + 0.00002 * (i % 4 + 1)) if prev_lat else None,
                "lng": prev_lng,
                "passed": i < current_idx,
                "confidence": "dup",
            }
            continue

        coords, conf = (None, None)
        if GTFS_LOADED or STOP_OVERRIDES:
            coords, conf = _lookup_stop_coords(name_c, anchor=anchor, bus_mode=bus_mode)

        if coords:
            seen[name_c] = coords
            anchor = coords
            eff_mode = 'train' if _name_suggests_train(name_c) else (bus_mode or 'bus')
            ov = STOP_OVERRIDES.get(f"{_norm_txt(name_c)}|{eff_mode}") or STOP_OVERRIDES.get(f"{_norm_txt(name_c)}|mixed")
            result[i] = {"name": name_c, "time": t, "lat": coords[0], "lng": coords[1],
                         "passed": i < current_idx, "confidence": conf,
                         "mode": eff_mode,
                         "display_name": (ov.get("display_name") if ov else "") or ""}
        else:
            pending.append((i, name_c, anchor, t))

    # ── PASS 2: zbyle zastavky pres Nominatim - VSECHNY NAJEDNOU paralelne ──
    if pending:
        def resolve(item):
            idx, name_c, anch, t = item
            coords = _geocode_stop(name_c, anchor=anch)
            return idx, name_c, t, coords

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            for idx, name_c, t, coords in pool.map(resolve, pending):
                if coords:
                    seen[name_c] = coords
                eff_mode = 'train' if _name_suggests_train(name_c) else (bus_mode or 'bus')
                result[idx] = {
                    "name": name_c, "time": t,
                    "lat": coords[0] if coords else None,
                    "lng": coords[1] if coords else None,
                    "passed": idx < current_idx,
                    "confidence": "geocoded" if coords else "none",
                    "mode": eff_mode,
                }

    # Zaznamenej jistotu kazde zastavky - NT rezim podle tohoto zvyrazni
    # "podezrele" body (fuzzy/geocoded/none), at je admin nemusi hledat
    # proklikavanim kazde trasy zvlast. Zaroven pripoj approx/substitute
    # priznaky (pokud byly v NT rezimu rucne nastaveny), at je videt i
    # primo v zobrazene trase, ne jen v samostatnem "Zobrazit zastavky".
    for s in result:
        if not (s and s.get("name")):
            continue
        key = _norm_txt(s["name"])
        ov = STOP_OVERRIDES.get(f"{key}|{bus_mode}") or STOP_OVERRIDES.get(f"{key}|mixed")
        s["approx"] = bool(ov and ov.get("approx"))
        s["substitute"] = bool(ov and ov.get("substitute"))
        if s.get("confidence") not in (None, "dup"):
            CONFIDENCE_LOG[key] = {"confidence": s["confidence"], "name": s["name"]}

    gtfs_hits = sum(1 for s in result if s["confidence"] == "exact")
    fuzzy_hits = sum(1 for s in result if s["confidence"] == "fuzzy")
    nominatim_hits = sum(1 for s in result if s["confidence"] == "geocoded")
    found = sum(1 for s in result if s["lat"])
    print(f"[ROUTE] Bus {bus_id}: {found}/{len(result)} zastavek "
          f"(presne:{gtfs_hits} fuzzy:{fuzzy_hits} nominatim:{nominatim_hits})", flush=True)

    custom_shape = None
    custom_shape_full = None
    route_key = None
    if result and c.get('line'):
        route_key = f"{c.get('line')}_{result[0]['name']}_{result[-1]['name']}"
        if route_key in CUSTOM_ROUTES:
            raw_shape = CUSTOM_ROUTES[route_key]
            if isinstance(raw_shape, dict):
                custom_shape_full = raw_shape
                custom_shape = raw_shape.get("coords", [])
            else:
                custom_shape = raw_shape
                custom_shape_full = {"coords": raw_shape, "waypoints": [], "segmentModes": {}}
        for i, s in enumerate(result):
            if not (s and s.get("name")):
                continue
            prev_s = result[i-1]["name"] if i > 0 and result[i-1] else ""
            next_s = result[i+1]["name"] if i < len(result)-1 and result[i+1] else ""
            segment_key = f"{_norm_txt(prev_s)}|{_norm_txt(s['name'])}|{_norm_txt(next_s)}"
            if segment_key in ROUTE_STOP_OVERRIDES:
                ovr = ROUTE_STOP_OVERRIDES[segment_key]
                s["lat"] = ovr["lat"]
                s["lng"] = ovr["lng"]

    return jsonify({
        "stops": result,
        "bus_id": bus_id,
        "found": found,
        "total": len(result),
        "gtfs_hits": gtfs_hits,
        "fuzzy_hits": fuzzy_hits,
        "nominatim_hits": nominatim_hits,
        "custom_shape": custom_shape,
        "custom_shape_full": custom_shape_full,
        "route_key": route_key if result and c.get('line') else None
    })



# === VOZOVNY (DEPOT ZONES) ===

@mapa_bp.route('/api/depot_zones')
def api_depot_zones():
    """Verejny endpoint: vrati vsechny vozovny (polygon, nazev, barva)
    + aktualni pocet busu v kazde vozovne."""
    global DEPOT_ZONES, DEPOT_ZONES_INITIAL_LOADED
    if not DEPOT_ZONES_INITIAL_LOADED:
        try:
            db = get_db_client()
            if db:
                _load_depot_zones(db)
        except Exception:
            pass
    zones_out = []
    for zone in DEPOT_ZONES:
        # Spocitej busy v teto vozovne (striktně bez duplicit, 1 zástupce per vůz)
        buses_in_dict = {}
        seen_bids = set()
        seen_spzs = set()
        poly = zone.get("polygon", [])
        for bid, bc in safe_bus_cache_items():
            if bc.get("color_class") == "bg-bug" or bc.get("is_train") or bc.get("is_withdrawn"):
                continue
            is_here = False
            if bc.get("_in_depot") and bc.get("_depot_name") == zone["name"]:
                is_here = True
            elif bc.get("lat") and bc.get("lng") and len(poly) >= 3:
                if point_in_polygon(bc["lat"], bc["lng"], poly):
                    is_here = True
                    bc["_in_depot"] = True
                    bc["_depot_name"] = zone["name"]
                    bc["in_depot"] = True
                    bc["depot_name"] = zone["name"]
            if is_here:
                spz = bc.get("spz") or "Neznámá"
                norm_s = normalize_spz_key(spz)
                b_str = str(bid)
                if (norm_s and norm_s in seen_spzs) or b_str in seen_bids:
                    continue
                if norm_s: seen_spzs.add(norm_s)
                seen_bids.add(b_str)
                arrived_at = None
                is_imprecise = False
                session_id = None
                if bid in DEPOT_ACTIVE_SESSIONS:
                    arrived_at = DEPOT_ACTIVE_SESSIONS[bid].get("arrived_at")
                    is_imprecise = DEPOT_ACTIVE_SESSIONS[bid].get("is_imprecise", False)
                    session_id = DEPOT_ACTIVE_SESSIONS[bid].get("id")
                elif norm_s and norm_s in DEPOT_ACTIVE_SESSIONS:
                    arrived_at = DEPOT_ACTIVE_SESSIONS[norm_s].get("arrived_at")
                    is_imprecise = DEPOT_ACTIVE_SESSIONS[norm_s].get("is_imprecise", False)
                    session_id = DEPOT_ACTIVE_SESSIONS[norm_s].get("id")
                elif bc.get("parked_since"):
                    try:
                        arrived_at = datetime.fromtimestamp(bc["parked_since"]).isoformat()
                    except Exception:
                        pass
                    
                buses_in_dict[norm_s or b_str] = {
                    "id": bid,
                    "session_id": session_id,
                    "spz": spz,
                    "line": bc.get("line") or "",
                    "spz_verified": bc.get("spz_verified", False),
                    "arrived_at": arrived_at,
                    "is_imprecise": is_imprecise
                }
        
        # Zkontrolujeme také aktivní relace v DEPOT_ACTIVE_SESSIONS
        for s_key, s_data in list(DEPOT_ACTIVE_SESSIONS.items()):
            if s_data.get("depot_name") == zone["name"]:
                s_spz = s_data.get("spz") or ""
                s_bid = str(s_data.get("bus_id") or "")
                norm_s = normalize_spz_key(s_spz)
                if (norm_s and norm_s in seen_spzs) or (s_bid and s_bid in seen_bids):
                    k_match = norm_s if (norm_s and norm_s in buses_in_dict) else (s_bid if s_bid in buses_in_dict else None)
                    if k_match:
                        if not buses_in_dict[k_match].get("session_id"):
                            buses_in_dict[k_match]["session_id"] = s_data.get("id")
                        if not buses_in_dict[k_match].get("arrived_at"):
                            buses_in_dict[k_match]["arrived_at"] = s_data.get("arrived_at")
                    continue
                if norm_s: seen_spzs.add(norm_s)
                if s_bid: seen_bids.add(s_bid)
                buses_in_dict[norm_s or s_bid] = {
                    "id": s_bid or s_key,
                    "session_id": s_data.get("id"),
                    "spz": s_spz or s_key,
                    "line": "",
                    "spz_verified": True,
                    "arrived_at": s_data.get("arrived_at"),
                    "is_imprecise": s_data.get("is_imprecise", False)
                }

        buses_in = list(buses_in_dict.values())
        zones_out.append({
            "id": zone["id"],
            "name": zone["name"],
            "polygon": zone["polygon"],
            "color": zone.get("color", "#facc15"),
            "bus_count": len(buses_in),
            "buses": buses_in,
        })
    return jsonify({"status": "success", "zones": zones_out, "count": len(zones_out)})

@mapa_bp.route('/api/depot_history')
def api_depot_history():
    """Vrati historii odjetych busu z vozovny."""
    depot_name = request.args.get('depot_name')
    search_q = request.args.get('q', '').strip().lower()
    sort_dir = request.args.get('sort', 'desc').strip()
    is_desc = sort_dir == 'desc'
    
    data = []
    db = get_db_client()
    is_all_depots = not depot_name or depot_name.lower() in ('all', 'vse', 'vše', '')
    resolved_name = resolve_depot_name(depot_name) if not is_all_depots else None

    # Primární načtení z Cloudflare D1 (bez NOT LIKE/!= na celé tabulce, aby se použil index arrived_at)
    try:
        from cloudflare_d1 import get_d1_client as get_d1
        _d1 = get_d1()
        order_dir = "DESC" if is_desc else "ASC"
        if is_all_depots and not search_q:
            raw_d1 = _d1.execute(f"SELECT * FROM depot_history ORDER BY arrived_at {order_dir} LIMIT 600")
            data = [
                r for r in (raw_d1 or [])
                if not str(r.get("bus_id") or "").startswith("SYSTEM_")
                and str(r.get("spz") or "") != "BACKUP"
            ][:500]
        else:
            sql = "SELECT * FROM depot_history WHERE (bus_id NOT LIKE 'SYSTEM_%' AND spz != 'BACKUP')"
            params = []
            if not is_all_depots:
                sql += " AND (depot_name = ? OR depot_name LIKE ?)"
                params.extend([depot_name, f"%{resolved_name or depot_name}%"])
            if search_q:
                sql += " AND spz LIKE ?"
                params.append(f"%{search_q}%")
            sql += f" ORDER BY arrived_at {order_dir} LIMIT 500"
            data = _d1.execute(sql, params)
    except Exception as e_d1_api:
        data = []

    # Spojení s lokální SQLite tabulkou (zajišťuje data i při výpadku D1 a čerstvé záznamy)
    try:
        from local_db import local_depot_history_get
        loc_rows = local_depot_history_get(depot_name=None if is_all_depots else (resolved_name or depot_name), spz=search_q if search_q else None, limit=500, sort_desc=is_desc)
        if loc_rows:
            seen_keys = {(str(r.get('spz')), str(r.get('arrived_at'))[:16]): r for r in data}
            for lr in loc_rows:
                k = (str(lr.get('spz')), str(lr.get('arrived_at'))[:16])
                if k not in seen_keys:
                    seen_keys[k] = lr
                    data.append(lr)
                elif lr.get('left_at') and not seen_keys[k].get('left_at'):
                    seen_keys[k]['left_at'] = lr['left_at']  # odjezd ještě čeká ve frontě do D1
            data.sort(key=lambda x: str(x.get('arrived_at') or ''), reverse=is_desc)
    except Exception:
        pass

    # Doplnění aktivně parkujících z paměti DEPOT_ACTIVE_SESSIONS
    active_in_depot = []
    for s_key, sess in list(DEPOT_ACTIVE_SESSIONS.items()):
        s_dep = sess.get("depot_name") or ""
        if not is_all_depots:
            r_req = (resolved_name or depot_name or "").lower()
            r_sess = resolve_depot_name(s_dep).lower()
            if r_req != r_sess and r_req not in r_sess and r_sess not in r_req:
                continue
        s_spz = sess.get("spz") or ""
        if search_q and search_q not in s_spz.lower():
            continue
        active_in_depot.append({
            "id": sess.get("id") or f"act_{s_key}",
            "depot_name": s_dep,
            "spz": s_spz,
            "bus_id": sess.get("bus_id"),
            "arrived_at": sess.get("arrived_at"),
            "left_at": None,
            "is_imprecise": sess.get("is_imprecise", False)
        })

    # Sloučení: aktivní parkující dopředu bez duplicit (1 zástupce per vůz)
    seen_active_keys = set()
    merged = []
    for act_row in active_in_depot:
        canon_k = normalize_spz_key(act_row.get("spz")) or str(act_row.get("bus_id") or "")
        if not canon_k or canon_k in seen_active_keys:
            continue
        seen_active_keys.add(canon_k)
        merged.append(act_row)

    seen_ids = {r.get("id") for r in merged}
    for row in data:
        # Pokud již je vůz v aktivních z paměti a tento řádek je také aktivní (left_at IS NULL), přeskočíme duplicitu
        r_canon = normalize_spz_key(row.get("spz")) or str(row.get("bus_id") or "")
        if not row.get("left_at") and r_canon in seen_active_keys:
            continue
        if row.get("id") not in seen_ids:
            if not row.get("left_at") and r_canon:
                seen_active_keys.add(r_canon)
            merged.append(row)

    return jsonify({"status": "success", "data": merged})

@mapa_bp.route('/api/admin/delete_depot_history', methods=['POST'])
def api_admin_delete_depot_history():
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizovano"}), 401
    
    data = request.get_json(silent=True) or {}
    record_id = data.get("id")
    if not record_id:
        return jsonify({"status": "error", "message": "Chybi ID"}), 400

    rid_str = str(record_id).strip()
    db = get_db_client()
    try:
        if rid_str.startswith("act_"):
            act_key = rid_str[4:]
            removed_sess = []
            for s_k, s_data in list(DEPOT_ACTIVE_SESSIONS.items()):
                if str(s_k) == act_key or f"act_{s_k}" == rid_str or str(s_data.get("bus_id") or "") == act_key:
                    removed_sess.append(s_data)
                    DEPOT_ACTIVE_SESSIONS.pop(s_k, None)
            for rs in removed_sess:
                if rs.get("local_id"):
                    try:
                        from local_db import local_depot_history_delete
                        local_depot_history_delete(rs["local_id"])
                    except Exception:
                        pass
                try:
                    from cloudflare_d1 import get_d1_client as _get_d1
                    _get_d1().execute_durable("DELETE FROM depot_history WHERE bus_id = ? AND arrived_at = ?", [rs.get("bus_id"), rs.get("arrived_at")])
                except Exception:
                    pass
            return jsonify({"status": "success"})

        if rid_str.isdigit():
            try:
                from cloudflare_d1 import get_d1_client as _get_d1
                _get_d1().execute("DELETE FROM depot_history WHERE id = ?", [int(rid_str)])
            except Exception as e_d1_del:
                print(f"[D1-DEL-DEPOT] Chyba smazání z D1: {e_d1_del}", flush=True)
        if db:
            try:
                db.table("depot_history").delete().eq("id", record_id).execute()
            except Exception:
                pass
        try:
            from local_db import local_depot_history_delete
            local_depot_history_delete(rid_str)
        except Exception:
            pass
        # Smaz z pameti pokud je to aktivni
        for s_spz, s_data in list(DEPOT_ACTIVE_SESSIONS.items()):
            if str(s_data.get("id") or "") == rid_str or str(s_data.get("local_id") or "") == rid_str:
                DEPOT_ACTIVE_SESSIONS.pop(s_spz, None)
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@mapa_bp.route('/api/admin/save_depot_zone', methods=['POST'])
def api_admin_save_depot_zone():
    """Admin: ulozi nebo aktualizuje vozovnu (depot zone)."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    polygon = data.get("polygon")
    color = str(data.get("color", "#facc15")).strip()
    zone_id = data.get("id")

    if not name:
        return jsonify({"status": "error", "message": "Chybí název vozovny"}), 400
    if not polygon or not isinstance(polygon, list) or len(polygon) < 3:
        return jsonify({"status": "error", "message": "Polygon musí mít aspoň 3 body"}), 400

    db = get_db_client()
    if not db:
        return jsonify({"status": "error", "message": "DB nedostupná"}), 500
    try:
        row = {
            "name": name,
            "polygon": polygon,
            "color": color,
            "updated_at": get_prague_time().isoformat(),
        }
        try:
            if zone_id:
                row["id"] = zone_id
                db.table("depot_zones").upsert(row, on_conflict="id").execute()
            else:
                res = db.table("depot_zones").insert(row).execute()
                zone_id = res.data[0]["id"] if res.data else None
        except Exception as e:
            err_str = str(e)
            if "color" in err_str or "PGRST204" in err_str:
                print(f"[DEPOT WARN] Sloupec 'color' asi chybí v DB. Přidej: ALTER TABLE depot_zones ADD COLUMN color TEXT DEFAULT '#facc15'; Ukladam bez barvy.", flush=True)
                row_fallback = {k: v for k, v in row.items() if k != "color"}
                if zone_id:
                    db.table("depot_zones").upsert(row_fallback, on_conflict="id").execute()
                else:
                    res = db.table("depot_zones").insert(row_fallback).execute()
                    zone_id = res.data[0]["id"] if res.data else None
            else:
                raise e

        # Aktualizuj v pameti
        for z in DEPOT_ZONES:
            if str(z["id"]) == str(zone_id):
                z["name"] = name
                z["polygon"] = polygon
                z["color"] = color
                break
        else:
            DEPOT_ZONES.append({"id": zone_id, "name": name, "polygon": polygon, "color": color})

        try:
            from local_db import local_save_depot_zone
            local_save_depot_zone(zone_id, name, polygon, color)
        except Exception as e_ls:
            print(f"[DEPOT LOCAL SAVE ERR] {e_ls}", flush=True)

        print(f"[DEPOT] Ulozena vozovna '{name}' ({len(polygon)} bodu)", flush=True)
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@mapa_bp.route('/api/admin/delete_depot_zone', methods=['POST'])
def api_admin_delete_depot_zone():
    """Admin: smaze vozovnu podle id."""
    is_admin, _ = _check_admin_request('admin')
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401
    data = request.get_json(silent=True) or {}
    zone_id = data.get("id")
    if not zone_id:
        return jsonify({"status": "error", "message": "Chybí id vozovny"}), 400
    db = get_db_client()
    if db:
        try:
            db.table("depot_zones").delete().eq("id", zone_id).execute()
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500
    global DEPOT_ZONES
    DEPOT_ZONES[:] = [z for z in DEPOT_ZONES if str(z["id"]) != str(zone_id)]
    try:
        from local_db import local_delete_depot_zone
        local_delete_depot_zone(zone_id)
    except Exception as e_ld:
        print(f"[DEPOT LOCAL DEL ERR] {e_ld}", flush=True)
    print(f"[DEPOT] Smazana vozovna id={zone_id}", flush=True)
    return jsonify({"status": "success"})


# === NOTIFIKACE: HISTORIE PRO BĚŽNÉHO UŽIVATELE ===
@mapa_bp.route('/api/notifications/history')
def api_notif_user_history():
    """Vrátí historii proběhlých notifikací pro přihlášeného uživatele."""
    cookie_token = _map_session_token()
    admin_discord_id = session.get('discord_id') if session.get('logged_in') else None
    user_session_val = None
    
    db = get_db_client()
    if cookie_token and db:
        try:
            u = find_user_by_session_token(db, cookie_token)
            if u: user_session_val = str(u["id"])
        except Exception: pass
    if not user_session_val and admin_discord_id and str(admin_discord_id).strip() not in ("", "None", "čeká na odpověd"):
        user_session_val = str(admin_discord_id)

    if not user_session_val:
        return jsonify({"status": "error", "history": [], "message": "Neautorizováno"}), 401

    try:
        from local_db import local_notif_get_history
        hist = local_notif_get_history(user_session=user_session_val, limit=30)
        return jsonify({"status": "success", "history": hist})
    except Exception as e:
        return jsonify({"status": "error", "history": [], "message": str(e)})


# === ADMIN PANEL NOTIFIKACÍ (OD NULY) ===

def _check_admin_request(min_level: str = 'admin'):
    """Ověří administrátorská práva napříč všemi přihlašovacími metodami a vrátí (is_admin, admin_name)."""
    LEVEL_ORDER = {'superadmin': 3, 'admin': 2, 'viewer': 1}
    admin_name = None
    for k in ('discord_nick', 'nick', 'username', 'admin_user'):
        val = session.get(k)
        if val and str(val).strip() and str(val).lower() not in ('none', 'unknown', 'neznámý', 'map_admin'):
            admin_name = str(val).strip()
            break

    def _check_user_dict(u):
        if not u or u.get("is_banned") or u.get("is_deleted"):
            return False, None
        u_did = str(u.get("discord_id") or "").strip()
        if u_did in ("714856037042585641", "1219661445763661854", "719896287301992449"):
            return True, (u.get("nick") or u.get("email") or admin_name or "marekk_czz")
        role_tokens = {r.strip().upper() for r in re.split(r'[,;\s]+', str(u.get("role") or "")) if r.strip()}
        has_role = bool(role_tokens & ({'SA', 'SUPERADMIN', 'DEV'} if min_level == 'superadmin' else {'SA', 'SUPERADMIN', 'DEV', 'DEVELOPER', 'ADMIN', 'SM'}))
        raw_dash = u.get("dashboard_access")
        dash_enabled = raw_dash in (True, 1, '1', 'true', 'True', 'yes')
        lvl = str(u.get("dashboard_level") or ("admin" if dash_enabled else "")).strip().lower()
        has_dash = dash_enabled and (LEVEL_ORDER.get(lvl, 0) >= LEVEL_ORDER.get(min_level, 2))
        if has_role or has_dash:
            resolved_name = u.get("nick") or u.get("email") or admin_name or "Admin"
            return True, resolved_name
        return False, None

    # 1. Offline superadmin / admin session
    if session.get('logged_in') and session.get('offline_mode'):
        lvl = str(session.get('dashboard_level') or 'superadmin').lower()
        if LEVEL_ORDER.get(lvl, 0) >= LEVEL_ORDER.get(min_level, 2):
            return True, admin_name or "Admin"
        return False, None

    # 2. Bearer / cookie session token (web_session_token / admin_session_token)
    auth_hdr = (request.headers.get('Authorization') or '').strip()
    hdr_tok = auth_hdr[7:].strip() if auth_hdr.lower().startswith('bearer ') else (request.headers.get('X-Session-Token') or '').strip()
    cookie_token = hdr_tok or request.cookies.get('web_session_token') or request.cookies.get('admin_session_token')
    if cookie_token:
        try:
            u = None
            try:
                from main import get_cached_session_user
                u = get_cached_session_user(cookie_token)
            except Exception:
                pass
            if not u:
                db = get_db_client()
                if db:
                    u = find_user_by_session_token(db, cookie_token)
            ok, resolved_name = _check_user_dict(u)
            if ok:
                return True, resolved_name
        except Exception as e_tok:
            print(f"[_check_admin_request token error] {e_tok}", flush=True)

    # 3. Flask dashboard session (verify DB or backup user record & level)
    did = str(session.get('discord_id') or "").strip()
    if did in ("714856037042585641", "1219661445763661854", "719896287301992449") and session.get('logged_in'):
        return True, admin_name or "marekk_czz"

    if session.get('logged_in') and did and did not in ("", "None", "čeká na odpověd"):
        u = None
        try:
            db = get_db_client()
            if db:
                if did.startswith("email-"):
                    uid = did.split("-", 1)[1].strip()
                    if uid.isdigit():
                        u_res = db.table("users").select("nick, email, discord_id, role, dashboard_access, dashboard_level, is_banned, is_deleted").eq("id", uid).execute().data
                    else:
                        u_res = db.table("users").select("nick, email, discord_id, role, dashboard_access, dashboard_level, is_banned, is_deleted").eq("email", uid.lower()).execute().data
                else:
                    u_res = db.table("users").select("nick, email, discord_id, role, dashboard_access, dashboard_level, is_banned, is_deleted").eq("discord_id", did).execute().data
                if u_res:
                    u = u_res[0]
        except Exception as e_adm:
            print(f"[_check_admin_request error] {e_adm}", flush=True)
        if not u:
            try:
                from main import _get_fallback_users
                for bu in _get_fallback_users():
                    if did.startswith("email-"):
                        uid = did.split("-", 1)[1].strip()
                        if (uid.isdigit() and str(bu.get("id")) == uid) or str(bu.get("email") or "").strip().lower() == uid.lower():
                            u = bu
                            break
                    elif str(bu.get("discord_id") or "").strip() == did:
                        u = bu
                        break
            except Exception:
                pass
        ok, resolved_name = _check_user_dict(u)
        if ok:
            return True, resolved_name

    return False, None


@mapa_bp.route('/admin/notifications')
@mapa_bp.route('/sprava-notifikaci')
def admin_notifications_page():
    """Kompletní Admin Panel pro správu notifikací od nuly."""
    is_admin, admin_id = _check_admin_request()
    if not is_admin:
        return """<div style="background:#0f172a;color:white;font-family:system-ui,sans-serif;height:100vh;display:flex;align-items:center;justify-content:center;text-align:center;">
            <div style="background:#1e293b;border:1px solid #ef4444;padding:30px;border-radius:12px;max-width:400px;">
                <h2 style="color:#ef4444;margin-top:0;">⛔ Přístup odepřen</h2>
                <p style="color:#94a3b8;font-size:14px;">K tomuto panelu mají přístup pouze administrátoři systému.</p>
                <a href="/login" style="display:inline-block;padding:8px 16px;background:#38bdf8;color:#0f172a;font-weight:bold;text-decoration:none;border-radius:6px;font-size:13px;margin-top:10px;">Přihlásit se</a>
            </div>
        </div>""", 403

    html_content = """
    <div style="max-width:1150px;margin:30px auto;padding:0 20px;font-family:system-ui,-apple-system,sans-serif;">
      <!-- Horní navigační lišta -->
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:25px;border-bottom:1px solid #334155;padding-bottom:15px;flex-wrap:wrap;gap:12px;">
        <div style="display:flex;align-items:center;gap:14px;">
          <div style="background:rgba(124,58,237,0.25);color:#a78bfa;width:48px;height:48px;border-radius:12px;display:flex;align-items:center;justify-content:center;font-size:24px;border:1px solid #7c3aed;">🔔</div>
          <div>
            <h1 style="color:white;font-size:22px;margin:0;font-weight:800;">Admin Panel Notifikací</h1>
            <div style="color:#94a3b8;font-size:12px;">Centrální správa pravidel, jednorázových upozornění a doručování zpráv</div>
          </div>
        </div>
        <div style="display:flex;gap:10px;">
          <a href="/mapa" style="padding:8px 14px;background:#1e293b;color:#38bdf8;border:1px solid #334155;border-radius:8px;text-decoration:none;font-size:13px;font-weight:600;">🗺️ Zpět na mapu</a>
          <a href="/dashboard" style="padding:8px 14px;background:#1e293b;color:#e2e8f0;border:1px solid #334155;border-radius:8px;text-decoration:none;font-size:13px;font-weight:600;">📊 Dashboard</a>
        </div>
      </div>

      <!-- Statistické karty -->
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:15px;margin-bottom:25px;">
        <div onclick="switchRulesTab('repeat')" style="background:#1e293b;border:1px solid #334155;border-radius:12px;padding:16px;cursor:pointer;transition:.2s;">
          <div style="color:#38bdf8;font-size:11px;font-weight:bold;text-transform:uppercase;">🔁 Opakující se pravidla</div>
          <div id="stat-repeat-rules" style="color:white;font-size:28px;font-weight:bold;margin-top:6px;">--</div>
          <div style="color:#64748b;font-size:10px;margin-top:4px;">Kliknutím zobrazit v tabulce</div>
        </div>
        <div onclick="switchRulesTab('once')" style="background:#1e293b;border:1px solid #334155;border-radius:12px;padding:16px;cursor:pointer;transition:.2s;">
          <div style="color:#c4b5fd;font-size:11px;font-weight:bold;text-transform:uppercase;">⚡ Jednorázová upozornění</div>
          <div id="stat-once-rules" style="color:#a78bfa;font-size:28px;font-weight:bold;margin-top:6px;">--</div>
          <div style="color:#64748b;font-size:10px;margin-top:4px;">Upozornění zadaná uživateli</div>
        </div>
        <div onclick="switchRulesTab('all')" style="background:#1e293b;border:1px solid #334155;border-radius:12px;padding:16px;cursor:pointer;transition:.2s;">
          <div style="color:#94a3b8;font-size:11px;font-weight:bold;text-transform:uppercase;">Celkem aktivních pravidel</div>
          <div id="stat-total-rules" style="color:white;font-size:28px;font-weight:bold;margin-top:6px;">--</div>
          <div style="color:#64748b;font-size:10px;margin-top:4px;">Všechna pravidla dohromady</div>
        </div>
        <div onclick="switchRulesTab('history')" style="background:#1e293b;border:1px solid #334155;border-radius:12px;padding:16px;cursor:pointer;transition:.2s;">
          <div style="color:#34d399;font-size:11px;font-weight:bold;text-transform:uppercase;">📜 Historie odeslání</div>
          <div id="stat-sent-cnt" style="color:#10b981;font-size:28px;font-weight:bold;margin-top:6px;">--</div>
          <div style="color:#64748b;font-size:10px;margin-top:4px;">Doručené notifikace</div>
        </div>
      </div>

      <!-- Blok: Vytvoření notifikace / Odeslání zprávy -->
      <div style="background:#1e293b;border:1px solid #7c3aed;border-radius:14px;padding:22px;margin-bottom:30px;box-shadow:0 10px 30px rgba(0,0,0,0.4);">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:15px;flex-wrap:wrap;gap:10px;">
          <div style="display:flex;align-items:center;gap:10px;">
            <span style="font-size:20px;">🚀</span>
            <div>
              <h3 style="color:white;margin:0;font-size:16px;">Vytvořit notifikaci nebo odeslat zprávu</h3>
              <div style="color:#94a3b8;font-size:11px;">Zadejte cíl (Discord ID nebo E-mail) a nastavte pravidlo nebo odešlete přímou zprávu</div>
            </div>
          </div>
          <div style="display:flex;gap:6px;">
            <button id="admin-mode-rule-btn" onclick="setAdminFormMode('rule')" style="padding:6px 14px;background:#7c3aed;color:white;border:1px solid #7c3aed;border-radius:6px;font-size:12px;cursor:pointer;font-weight:bold;">🔔 Pravidlo sledování vozu</button>
            <button id="admin-mode-direct-btn" onclick="setAdminFormMode('direct')" style="padding:6px 14px;background:#0f172a;color:#94a3b8;border:1px solid #334155;border-radius:6px;font-size:12px;cursor:pointer;font-weight:bold;">💬 Přímá zpráva</button>
          </div>
        </div>

        <!-- Společné pole: Komu a kam -->
        <div style="margin-bottom:15px;">
          <label style="color:#cbd5e1;font-size:12px;font-weight:bold;display:block;margin-bottom:4px;">Komu a kam (podle ID Discord a nebo E-mail) *</label>
          <input id="admin-target" type="text" placeholder="Např. 714856037042585641 nebo uzivatel@email.cz" style="width:100%;padding:10px 12px;background:#0f172a;color:white;border:1px solid #334155;border-radius:8px;font-size:13px;box-sizing:border-box;">
        </div>

        <!-- Sekce 1: Pravidlo sledování vozu -->
        <div id="admin-form-rule-section">
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:15px;margin-bottom:14px;">
            <div>
              <label style="color:#cbd5e1;font-size:12px;font-weight:bold;display:block;margin-bottom:4px;">Sledovaný cíl (SPZ nebo číslo vozu) *</label>
              <input id="admin-rule-ident" type="text" placeholder="Např. 3P98542 nebo 2" style="width:100%;padding:10px 12px;background:#0f172a;color:white;border:1px solid #334155;border-radius:8px;font-size:13px;box-sizing:border-box;">
            </div>
            <div>
              <label style="color:#cbd5e1;font-size:12px;font-weight:bold;display:block;margin-bottom:4px;">Režim upozornění</label>
              <select id="admin-rule-mode" style="width:100%;padding:10px 12px;background:#0f172a;color:white;border:1px solid #334155;border-radius:8px;font-size:13px;box-sizing:border-box;">
                <option value="once">⚡ Jednorázové (smaže se po doručení)</option>
                <option value="repeat">🔁 Opakující se pravidlo</option>
              </select>
            </div>
          </div>

          <div style="margin-bottom:15px;">
            <label style="color:#cbd5e1;font-size:12px;font-weight:bold;display:block;margin-bottom:8px;">Kdy odeslat notifikaci (vyberte události):</label>
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:8px;font-size:12px;color:#e2e8f0;">
              <label style="display:flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" id="trig-terminal" checked> 🏁 Konečná zastávka</label>
              <label style="display:flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" id="trig-newline" checked> 🔄 Změna / nová linka</label>
              <label style="display:flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" id="trig-depotin" checked> 🅿️ Vjezd do vozovny</label>
              <label style="display:flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" id="trig-depotout" checked> 🚀 Výjezd z vozovny</label>
              <label style="display:flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" id="trig-moving"> 🟢 Rozjezd z klidu</label>
              <label style="display:flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" id="trig-delay"> ⏱️ Zpoždění > 5 min</label>
            </div>
          </div>

          <div style="display:flex;justify-content:space-between;align-items:center;">
            <div id="admin-rule-status" style="font-size:13px;font-weight:600;"></div>
            <button onclick="createAdminRule()" style="padding:10px 24px;background:#7c3aed;color:white;border:none;border-radius:8px;font-weight:bold;cursor:pointer;font-size:13px;box-shadow:0 4px 12px rgba(124,58,237,0.4);transition:.2s;">
              💾 Vytvořit notifikaci pro uživatele
            </button>
          </div>
        </div>

        <!-- Sekce 2: Přímá zpráva -->
        <div id="admin-form-direct-section" style="display:none;">
          <div style="margin-bottom:12px;">
            <label style="color:#cbd5e1;font-size:12px;font-weight:bold;display:block;margin-bottom:4px;">Předmět / Titulek zprávy</label>
            <input id="direct-title" type="text" placeholder="🔔 Upozornění z DataCore" value="🔔 Zpráva administrátora" style="width:100%;padding:10px 12px;background:#0f172a;color:white;border:1px solid #334155;border-radius:8px;font-size:13px;box-sizing:border-box;">
          </div>
          <div style="margin-bottom:14px;">
            <label style="color:#cbd5e1;font-size:12px;font-weight:bold;display:block;margin-bottom:4px;">Obsah zprávy *</label>
            <textarea id="direct-msg" rows="3" placeholder="Sem zadejte text zprávy, který bude odeslán příjemci na Discord nebo E-mail..." style="width:100%;padding:10px 12px;background:#0f172a;color:white;border:1px solid #334155;border-radius:8px;font-size:13px;box-sizing:border-box;font-family:system-ui,sans-serif;"></textarea>
          </div>
          <div style="margin-bottom:14px;">
            <label style="color:#cbd5e1;font-size:12px;font-weight:bold;display:block;margin-bottom:4px;">Přiložit obrázek / Screenshot (nepovinné)</label>
            <input type="file" id="standalone-direct-image-file" accept="image/png,image/jpeg,image/webp,image/gif" style="display:none;" onchange="handleStandaloneFileSelect(event)">
            
            <div id="standalone-upload-dropzone" onclick="document.getElementById('standalone-direct-image-file').click()" style="border: 2px dashed #475569; border-radius: 8px; padding: 12px; text-align: center; cursor: pointer; background: rgba(15, 23, 42, 0.4);">
              <i class="fas fa-cloud-upload-alt" style="font-size: 22px; color: #38bdf8; margin-bottom: 4px;"></i>
              <div style="font-size: 12px; color: #f8fafc; font-weight: 600;">Klikněte pro nahrání obrázku (.png, .jpg, .webp, .gif)</div>
              <div style="font-size: 11px; color: #94a3b8;">Zobrazí se přímo v Discord zprávě i v těle e-mailu</div>
            </div>

            <div id="standalone-image-preview-container" style="display: none; margin-top: 8px; border-radius: 8px; border: 1px solid #334155; background: rgba(0,0,0,0.5); padding: 8px; text-align: center;">
              <img id="standalone-image-preview" src="" alt="Náhled" style="max-height: 140px; max-width: 100%; border-radius: 6px; display: block; margin: 0 auto;" />
              <div style="display: flex; align-items: center; justify-content: space-between; margin-top: 6px;">
                <span id="standalone-image-name" style="font-size: 11px; color: #cbd5e1;"></span>
                <button type="button" onclick="clearStandaloneDirectImage(event)" style="background: rgba(239, 68, 68, 0.2); border: 1px solid #ef4444; color: #fca5a5; padding: 2px 8px; border-radius: 4px; font-size: 11px; cursor: pointer;">
                  Odebrat
                </button>
              </div>
            </div>
          </div>
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <div id="direct-status" style="font-size:13px;font-weight:600;"></div>
            <button onclick="sendDirectMessage()" style="padding:10px 24px;background:#7c3aed;color:white;border:none;border-radius:8px;font-weight:bold;cursor:pointer;font-size:13px;box-shadow:0 4px 12px rgba(124,58,237,0.4);transition:.2s;">
              🚀 Odeslat přímou zprávu
            </button>
          </div>
        </div>
      </div>

      <!-- Přehled s přepínáním záložek (TABS) -->
      <div style="background:#1e293b;border:1px solid #334155;border-radius:14px;padding:22px;margin-bottom:30px;">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:18px;flex-wrap:wrap;gap:12px;">
          <!-- Tlačítka záložek -->
          <div style="display:flex;gap:8px;flex-wrap:wrap;" id="tabs-container">
            <button id="tab-btn-repeat" onclick="switchRulesTab('repeat')" style="padding:8px 16px;background:#0f172a;color:#38bdf8;border:1px solid #38bdf8;border-radius:8px;font-size:13px;font-weight:bold;cursor:pointer;">
              🔁 Opakující se pravidla <span id="badge-repeat" style="background:rgba(56,189,248,0.2);padding:2px 7px;border-radius:10px;font-size:11px;margin-left:4px;">0</span>
            </button>
            <button id="tab-btn-once" onclick="switchRulesTab('once')" style="padding:8px 16px;background:#0f172a;color:#94a3b8;border:1px solid #334155;border-radius:8px;font-size:13px;font-weight:bold;cursor:pointer;">
              ⚡ Jednorázová upozornění <span id="badge-once" style="background:rgba(196,181,253,0.2);color:#c4b5fd;padding:2px 7px;border-radius:10px;font-size:11px;margin-left:4px;">0</span>
            </button>
            <button id="tab-btn-all" onclick="switchRulesTab('all')" style="padding:8px 16px;background:#0f172a;color:#94a3b8;border:1px solid #334155;border-radius:8px;font-size:13px;font-weight:bold;cursor:pointer;">
              📜 Všechna pravidla <span id="badge-all" style="background:rgba(148,163,184,0.2);color:#94a3b8;padding:2px 7px;border-radius:10px;font-size:11px;margin-left:4px;">0</span>
            </button>
            <button id="tab-btn-history" onclick="switchRulesTab('history')" style="padding:8px 16px;background:#0f172a;color:#94a3b8;border:1px solid #334155;border-radius:8px;font-size:13px;font-weight:bold;cursor:pointer;">
              📨 Historie odeslaných <span id="badge-history" style="background:rgba(16,185,129,0.2);color:#34d399;padding:2px 7px;border-radius:10px;font-size:11px;margin-left:4px;">0</span>
            </button>
          </div>

          <div style="display:flex;gap:10px;align-items:center;">
            <input id="admin-search-filter" oninput="filterCurrentTable()" type="text" placeholder="🔍 Rychlé hledání..." style="padding:6px 10px;background:#0f172a;color:white;border:1px solid #334155;border-radius:6px;font-size:12px;width:150px;">
            <button onclick="refreshCurrentTab()" style="padding:6px 12px;background:#0f172a;color:#38bdf8;border:1px solid #334155;border-radius:6px;font-size:12px;cursor:pointer;font-weight:600;">🔄 Obnovit</button>
          </div>
        </div>

        <!-- Tabulka pravidel -->
        <div id="table-rules-wrap" style="overflow-x:auto;">
          <table style="width:100%;border-collapse:collapse;font-size:12px;color:#e2e8f0;">
            <thead>
              <tr style="border-bottom:2px solid #334155;text-align:left;color:#94a3b8;">
                <th style="padding:10px;">ID</th>
                <th style="padding:10px;">Komu / Uživatel</th>
                <th style="padding:10px;">Režim</th>
                <th style="padding:10px;">Sledovaný cíl</th>
                <th style="padding:10px;">Nastavené události</th>
                <th style="padding:10px;">Zahájeno</th>
                <th style="padding:10px;">Poslední zpráva</th>
                <th style="padding:10px;">Spuštěno</th>
                <th style="padding:10px;text-align:right;">Akce</th>
              </tr>
            </thead>
            <tbody id="admin-rules-tbody">
              <tr><td colspan="9" style="text-align:center;padding:20px;color:#64748b;">Načítám pravidla...</td></tr>
            </tbody>
          </table>
        </div>

        <!-- Tabulka historie -->
        <div id="table-history-wrap" style="overflow-x:auto;display:none;">
          <table style="width:100%;border-collapse:collapse;font-size:12px;color:#e2e8f0;">
            <thead>
              <tr style="border-bottom:2px solid #334155;text-align:left;color:#94a3b8;">
                <th style="padding:8px;">Čas</th>
                <th style="padding:8px;">Příjemce</th>
                <th style="padding:8px;">Cíl / Bus</th>
                <th style="padding:8px;">Událost</th>
                <th style="padding:8px;">Kanál</th>
                <th style="padding:8px;">Zpráva</th>
              </tr>
            </thead>
            <tbody id="admin-history-tbody">
              <tr><td colspan="6" style="text-align:center;padding:20px;color:#64748b;">Načítám historii...</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <script>
    let currentTab = 'repeat';
    let cachedRules = [];
    let cachedHistory = [];

    function formatCzechDateTime(isoStr) {
      if (!isoStr) return null;
      try {
        let d = new Date(isoStr);
        if (isNaN(d.getTime())) {
          return String(isoStr).replace('T', ' ').split('.')[0];
        }
        let dd = String(d.getDate()).padStart(2, '0');
        let mm = String(d.getMonth() + 1).padStart(2, '0');
        let yyyy = d.getFullYear();
        let hh = String(d.getHours()).padStart(2, '0');
        let min = String(d.getMinutes()).padStart(2, '0');
        return `${dd}.${mm}.${yyyy} ${hh}:${min}`;
      } catch(e) {
        return String(isoStr);
      }
    }

    function setAdminFormMode(mode) {
      if (mode === 'rule') {
        document.getElementById('admin-form-rule-section').style.display = 'block';
        document.getElementById('admin-form-direct-section').style.display = 'none';
        document.getElementById('admin-mode-rule-btn').style.background = '#7c3aed';
        document.getElementById('admin-mode-rule-btn').style.color = 'white';
        document.getElementById('admin-mode-rule-btn').style.borderColor = '#7c3aed';
        document.getElementById('admin-mode-direct-btn').style.background = '#0f172a';
        document.getElementById('admin-mode-direct-btn').style.color = '#94a3b8';
        document.getElementById('admin-mode-direct-btn').style.borderColor = '#334155';
      } else {
        document.getElementById('admin-form-rule-section').style.display = 'none';
        document.getElementById('admin-form-direct-section').style.display = 'block';
        document.getElementById('admin-mode-direct-btn').style.background = '#7c3aed';
        document.getElementById('admin-mode-direct-btn').style.color = 'white';
        document.getElementById('admin-mode-direct-btn').style.borderColor = '#7c3aed';
        document.getElementById('admin-mode-rule-btn').style.background = '#0f172a';
        document.getElementById('admin-mode-rule-btn').style.color = '#94a3b8';
        document.getElementById('admin-mode-rule-btn').style.borderColor = '#334155';
      }
    }

    function switchRulesTab(tab) {
      currentTab = tab;
      ['repeat', 'once', 'all', 'history'].forEach(t => {
        let btn = document.getElementById('tab-btn-' + t);
        if (btn) {
          if (t === tab) {
            btn.style.borderColor = (t === 'history') ? '#10b981' : ((t === 'once') ? '#c4b5fd' : '#38bdf8');
            btn.style.color = (t === 'history') ? '#34d399' : ((t === 'once') ? '#c4b5fd' : '#38bdf8');
          } else {
            btn.style.borderColor = '#334155';
            btn.style.color = '#94a3b8';
          }
        }
      });

      if (tab === 'history') {
        document.getElementById('table-rules-wrap').style.display = 'none';
        document.getElementById('table-history-wrap').style.display = 'block';
        renderHistoryTable();
      } else {
        document.getElementById('table-rules-wrap').style.display = 'block';
        document.getElementById('table-history-wrap').style.display = 'none';
        renderRulesTable();
      }
    }

    async function loadAdminRules() {
      try {
        let r = await fetch('/api/admin/notifications/all_rules');
        let data = await r.json();
        cachedRules = data.rules || [];

        let onceCnt = 0, repeatCnt = 0;
        cachedRules.forEach(rule => {
          if (rule.is_one_time) onceCnt++; else repeatCnt++;
        });

        document.getElementById('stat-total-rules').textContent = cachedRules.length;
        document.getElementById('stat-once-rules').textContent = onceCnt;
        document.getElementById('stat-repeat-rules').textContent = repeatCnt;

        document.getElementById('badge-repeat').textContent = repeatCnt;
        document.getElementById('badge-once').textContent = onceCnt;
        document.getElementById('badge-all').textContent = cachedRules.length;

        if (currentTab !== 'history') renderRulesTable();
      } catch(e) {
        console.error(e);
      }
    }

    function renderRulesTable() {
      let tbody = document.getElementById('admin-rules-tbody');
      let search = (document.getElementById('admin-search-filter').value || '').toLowerCase();
      
      let filtered = cachedRules.filter(rule => {
        if (currentTab === 'repeat' && rule.is_one_time) return false;
        if (currentTab === 'once' && !rule.is_one_time) return false;
        if (search) {
          let sText = (
            String(rule.user_session || '') + ' ' +
            String(rule.user_nick || '') + ' ' +
            String(rule.user_app_id || '') + ' ' +
            String(rule.user_discord_id || '') + ' ' +
            String(rule.user_email || '') + ' ' +
            String(rule.identifier || '') + ' ' +
            String(rule.label || '')
          ).toLowerCase();
          if (!sText.includes(search)) return false;
        }
        return true;
      });

      if (!filtered.length) {
        tbody.innerHTML = '<tr><td colspan="9" style="text-align:center;padding:24px;color:#64748b;">Žádná odpovídající pravidla nenalezena.</td></tr>';
        return;
      }

      tbody.innerHTML = '';
      filtered.forEach(rule => {
        let tr = document.createElement('tr');
        tr.style.borderBottom = '1px solid #334155';
        
        let t_list = [];
        let t = rule.triggers || {};
        if (typeof t === 'string') {
          try { t = JSON.parse(t); } catch(e) { t = {}; }
        }
        if(t.terminal) t_list.push("🏁 Konečná");
        if(t.new_line) t_list.push("🔄 Linka");
        if(t.depot_in) t_list.push("🅿️ Vozovna IN");
        if(t.depot_out) t_list.push("🚀 Vozovna OUT");
        if(t.started_moving) t_list.push("🟢 Rozjezd");
        if(t.stop_near) t_list.push("🚏 Zastávka");
        if(t.delay_threshold) t_list.push("⏱️ Zpoždění > " + t.delay_threshold);
        let t_str = t_list.join(", ") || "-";

        let modeBadge = rule.is_one_time
          ? '<span style="background:rgba(124,58,237,0.25);color:#c4b5fd;border:1px solid #7c3aed;padding:2px 6px;border-radius:4px;font-size:10px;font-weight:bold;">⚡ Jednorázové</span>'
          : '<span style="background:rgba(2,132,199,0.25);color:#38bdf8;border:1px solid #0284c7;padding:2px 6px;border-radius:4px;font-size:10px;font-weight:bold;">🔁 Opakující se</span>';

        let uNick = rule.user_nick || '';
        let uAppId = rule.user_app_id ? String(rule.user_app_id) : '';
        let uDid = rule.user_discord_id || '';
        let uEmail = rule.user_email || '';
        let uRole = rule.user_role || '';
        let uSess = String(rule.user_session || '');

        let mainName = uNick;
        if (!mainName) {
          if (uAppId) mainName = 'Uživatel #' + uAppId;
          else if (uSess.startsWith('admin_direct_discord_')) mainName = 'Discord DM #' + uSess.replace('admin_direct_discord_', '');
          else if (uSess.startsWith('admin_direct_email_')) mainName = 'E-mail ' + uSess.replace('admin_direct_email_', '');
          else if (uSess && !isNaN(uSess) && Number(uSess) >= 1000) mainName = 'Uživatel #' + uSess;
          else mainName = 'Uživatel';
        }

        let subDetails = [];
        if (uAppId) {
          subDetails.push(`<span title="Herní App ID" style="display:inline-flex;align-items:center;gap:3px;color:#38bdf8;font-weight:600;"><i class="fas fa-id-badge"></i> #${uAppId}</span>`);
        } else if (uSess && !isNaN(uSess) && Number(uSess) >= 1000) {
          subDetails.push(`<span title="Herní App ID" style="display:inline-flex;align-items:center;gap:3px;color:#38bdf8;font-weight:600;"><i class="fas fa-id-badge"></i> #${uSess}</span>`);
        }
        if (uDid && uDid !== mainName) subDetails.push(`<span title="Discord ID" style="display:inline-flex;align-items:center;gap:3px;"><i class="fab fa-discord" style="color:#5865F2;"></i> ${uDid}</span>`);
        if (uEmail && uEmail !== mainName) subDetails.push(`<span title="E-mail" style="display:inline-flex;align-items:center;gap:3px;"><i class="fas fa-envelope" style="color:#38bdf8;"></i> ${uEmail}</span>`);

        let userHtml = `
          <div style="display:flex;flex-direction:column;gap:3px;">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <strong style="color:#f8fafc;font-size:13px;">${mainName}</strong>
              ${uRole ? `<span style="background:rgba(59,130,246,0.2);color:#93c5fd;border:1px solid rgba(59,130,246,0.35);padding:1px 5px;border-radius:4px;font-size:9px;font-weight:700;">${uRole}</span>` : ''}
            </div>
            ${subDetails.length ? `<div style="font-size:11px;color:#94a3b8;display:flex;align-items:center;gap:8px;flex-wrap:wrap;">${subDetails.join('')}</div>` : ''}
          </div>
        `;

        let createdStr = formatCzechDateTime(rule.created_at);
        let lastFiredStr = formatCzechDateTime(rule.last_fired_at);

        tr.innerHTML = `
          <td style="padding:10px;color:#64748b;font-family:monospace;">${String(rule.id).slice(0,8)}</td>
          <td style="padding:10px;">${userHtml}</td>
          <td style="padding:10px;">${modeBadge}</td>
          <td style="padding:10px;">
            <b style="color:#38bdf8;">${rule.identifier || '-'}</b> <span style="color:#94a3b8;font-size:11px;">(${rule.identifier_type || 'spz'})</span>
            ${rule.label ? `<div style="font-size:10px;color:#94a3b8;margin-top:2px;">${rule.label}</div>` : ''}
          </td>
          <td style="padding:10px;color:#cbd5e1;font-size:11px;">${t_str}</td>
          <td style="padding:10px;white-space:nowrap;">
            ${createdStr ? `
              <div style="display:flex;align-items:center;gap:5px;color:#e2e8f0;font-size:11px;font-weight:600;">
                <i class="far fa-calendar-alt" style="color:#94a3b8;"></i>
                <span>${createdStr}</span>
              </div>
            ` : '<span style="color:#64748b;font-size:11px;">-</span>'}
          </td>
          <td style="padding:10px;white-space:nowrap;">
            ${lastFiredStr ? `
              <div style="display:flex;align-items:center;gap:5px;color:#38bdf8;font-size:11px;font-weight:600;">
                <i class="fas fa-paper-plane" style="color:#0284c7;"></i>
                <span>${lastFiredStr}</span>
              </div>
            ` : `
              <span style="color:#64748b;font-size:11px;font-style:italic;">Zatím neodesláno</span>
            `}
          </td>
          <td style="padding:10px;"><b style="color:#10b981;font-size:12px;">${rule.fired_count || 0}x</b></td>
          <td style="padding:10px;text-align:right;">
            <button onclick="deleteAdminRule('${rule.id}')" style="background:rgba(239,68,68,0.2);color:#ef4444;border:1px solid #ef4444;border-radius:5px;padding:4px 8px;font-size:11px;cursor:pointer;">🗑️ Smazat</button>
          </td>
        `;
        tbody.appendChild(tr);
      });
    }

    async function deleteAdminRule(ruleId) {
      if (!confirm('Opravdu chcete toto notifikační pravidlo smazat?')) return;
      try {
        let r = await fetch('/api/admin/notifications/delete_rule', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({id: ruleId})
        });
        let d = await r.json();
        if (d.status === 'success') loadAdminRules();
        else alert('Chyba: ' + (d.message || '?'));
      } catch(e) { alert('Chyba spojení'); }
    }

    async function createAdminRule() {
      let targetUser = document.getElementById('admin-target').value.trim();
      let ident = document.getElementById('admin-rule-ident').value.trim();
      let mode = document.getElementById('admin-rule-mode').value;
      let stEl = document.getElementById('admin-rule-status');

      if (!targetUser) { stEl.innerHTML = '<span style="color:#ef4444;">❌ Vyplňte pole Komu a kam (Discord ID nebo E-mail)</span>'; return; }
      if (!ident) { stEl.innerHTML = '<span style="color:#ef4444;">❌ Zadejte sledovaný cíl (SPZ nebo číslo vozu)</span>'; return; }

      let triggers = {
        terminal: document.getElementById('trig-terminal').checked,
        new_line: document.getElementById('trig-newline').checked,
        depot_in: document.getElementById('trig-depotin').checked,
        depot_out: document.getElementById('trig-depotout').checked,
        started_moving: document.getElementById('trig-moving').checked,
        delay_threshold: document.getElementById('trig-delay').checked ? 5 : null
      };

      if (!triggers.terminal && !triggers.new_line && !triggers.depot_in && !triggers.depot_out && !triggers.started_moving && !triggers.delay_threshold) {
        stEl.innerHTML = '<span style="color:#ef4444;">❌ Vyberte alespoň jednu událost</span>';
        return;
      }

      stEl.innerHTML = '<span style="color:#38bdf8;">⏳ Vytvářím pravidlo...</span>';

      let idType = (ident.length <= 4 && !isNaN(ident)) ? 'bus_id' : 'spz';

      try {
        let r = await fetch('/api/notifications/create', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            target_user: targetUser,
            identifier: ident,
            identifier_type: idType,
            is_one_time: (mode === 'once'),
            triggers: triggers
          })
        });
        let d = await r.json();
        if (d.status === 'success') {
          stEl.innerHTML = `<span style="color:#10b981;">✅ Pravidlo pro ${targetUser} úspěšně vytvořeno!</span>`;
          document.getElementById('admin-rule-ident').value = '';
          loadAdminRules();
        } else {
          stEl.innerHTML = `<span style="color:#ef4444;">❌ ${d.message || 'Chyba vytvoření'}</span>`;
        }
      } catch(e) {
        stEl.innerHTML = '<span style="color:#ef4444;">❌ Chyba spojení</span>';
      }
    }

    let _standaloneImageData = '';

    function handleStandaloneFileSelect(e) {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = function(evt) {
        _standaloneImageData = evt.target.result;
        document.getElementById('standalone-image-preview').src = _standaloneImageData;
        document.getElementById('standalone-image-name').textContent = file.name;
        document.getElementById('standalone-image-preview-container').style.display = 'block';
        document.getElementById('standalone-upload-dropzone').style.display = 'none';
      };
      reader.readAsDataURL(file);
    }

    function clearStandaloneDirectImage(e) {
      if (e) e.stopPropagation();
      _standaloneImageData = '';
      const f = document.getElementById('standalone-direct-image-file');
      if (f) f.value = '';
      document.getElementById('standalone-image-preview-container').style.display = 'none';
      document.getElementById('standalone-upload-dropzone').style.display = 'block';
    }

    async function sendDirectMessage() {
      let target = document.getElementById('admin-target').value.trim();
      let title = document.getElementById('direct-title').value.trim();
      let msg = document.getElementById('direct-msg').value.trim();
      let stEl = document.getElementById('direct-status');

      if (!target) { stEl.innerHTML = '<span style="color:#ef4444;">❌ Vyplňte pole Komu a kam (Discord ID, nick, #AppID nebo E-mail)</span>'; return; }
      if (!msg) { stEl.innerHTML = '<span style="color:#ef4444;">❌ Vyplňte text zprávy k odeslání</span>'; return; }

      stEl.innerHTML = '<span style="color:#38bdf8;"><i class="fas fa-spinner fa-spin"></i> Odesílám zprávu a ověřuji dostupnost příjemce...</span>';

      try {
        let r = await fetch('/api/admin/notifications/send_direct', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({target, title, message: msg, image_url: _standaloneImageData})
        });
        let d = await r.json();
        if (d.status === 'success') {
          if (d.queued && d.queue_id) {
            stEl.innerHTML = `<span style="color:#38bdf8;"><i class="fas fa-spinner fa-spin"></i> <strong>Zařazeno do fronty:</strong> Bot se synchronizuje s Discordem. Sleduji potvrzení doručení v reálném čase...</span>`;
            let attempts = 0;
            const timer = setInterval(async () => {
              attempts++;
              try {
                let qRes = await fetch('/api/admin/notifications/check_queue_status?queue_id=' + encodeURIComponent(d.queue_id));
                if (qRes.ok) {
                  let qData = await qRes.json();
                  if (qData.status === 'delivered') {
                    clearInterval(timer);
                    stEl.innerHTML = `<span style="color:#10b981;">✅ <strong>Úspěšně doručeno!</strong> Zpráva byla doručena uživateli přímo do Discord DM (${qData.time || 'právě teď'}).</span>`;
                    document.getElementById('direct-msg').value = '';
                    clearStandaloneDirectImage();
                    loadAdminHistory();
                    return;
                  } else if (qData.status === 'failed') {
                    clearInterval(timer);
                    stEl.innerHTML = `<span style="color:#ef4444;">❌ <strong>Doručení selhalo:</strong> ${qData.detail || 'Zprávu se nepodařilo doručit.'}</span>`;
                    return;
                  }
                }
              } catch(e) {}
              if (attempts >= 12) {
                clearInterval(timer);
                stEl.innerHTML = `<span style="color:#f59e0b;">⏳ <strong>Zpráva je ve frontě:</strong> Bot se stále probouzí. Zpráva bude automaticky doručena za okamžik.</span>`;
                document.getElementById('direct-msg').value = '';
                clearStandaloneDirectImage();
                loadAdminHistory();
              }
            }, 1500);
          } else {
            stEl.innerHTML = `<span style="color:#10b981;">✅ ${d.message}</span>`;
            document.getElementById('direct-msg').value = '';
            clearStandaloneDirectImage();
            loadAdminHistory();
          }
        } else {
          stEl.innerHTML = `<span style="color:#ef4444;">❌ <strong>Chyba:</strong> ${d.message || 'Nepodařilo se odeslat zprávu.'}</span>`;
        }
      } catch(e) {
        stEl.innerHTML = '<span style="color:#ef4444;">❌ <strong>Chyba spojení:</strong> Nepodařilo se navázat spojení se serverem.</span>';
      }
    }

    async function loadAdminHistory() {
      try {
        let r = await fetch('/api/admin/notifications/history');
        let data = await r.json();
        cachedHistory = data.history || [];
        document.getElementById('stat-sent-cnt').textContent = cachedHistory.length;
        document.getElementById('badge-history').textContent = cachedHistory.length;
        if (currentTab === 'history') renderHistoryTable();
      } catch(e) {}
    }

    function renderHistoryTable() {
      let tbody = document.getElementById('admin-history-tbody');
      let search = (document.getElementById('admin-search-filter').value || '').toLowerCase();

      let filtered = cachedHistory.filter(h => {
        if (search) {
          let sText = (h.user_session + ' ' + h.identifier + ' ' + (h.message || '')).toLowerCase();
          if (!sText.includes(search)) return false;
        }
        return true;
      });

      if (!filtered.length) {
        tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;padding:24px;color:#64748b;">Žádná historie záznamů nenalezena.</td></tr>';
        return;
      }

      tbody.innerHTML = '';
      filtered.slice(0, 50).forEach(h => {
        let tr = document.createElement('tr');
        tr.style.borderBottom = '1px solid #334155';
        tr.innerHTML = `
          <td style="padding:8px;color:#64748b;font-size:11px;">${h.fired_at || '-'}</td>
          <td style="padding:8px;font-weight:600;color:#e2e8f0;">${h.user_session || '-'}</td>
          <td style="padding:8px;color:#38bdf8;">${h.identifier || '-'}</td>
          <td style="padding:8px;color:#c4b5fd;">${h.trigger || '-'}</td>
          <td style="padding:8px;"><span style="background:rgba(56,189,248,0.15);color:#38bdf8;padding:2px 6px;border-radius:4px;font-size:10px;">${h.channel || 'DM'}</span></td>
          <td style="padding:8px;color:#94a3b8;max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${h.message || '-'}</td>
        `;
        tbody.appendChild(tr);
      });
    }

    function filterCurrentTable() {
      if (currentTab === 'history') renderHistoryTable();
      else renderRulesTable();
    }

    function refreshCurrentTab() {
      loadAdminRules();
      loadAdminHistory();
    }

    // Spuštění inicializace
    loadAdminRules();
    loadAdminHistory();
    </script>
    """
    return _full_page("Admin Správa Notifikací", html_content, is_map=False)


# === ADMIN NOTIFIKACE API: PŘÍMÉ ODESLÁNÍ NA JAKÉKOLIV ID / EMAIL ===

@mapa_bp.route('/api/admin/notifications/send_direct', methods=['POST'])
def api_admin_notif_send_direct():
    """Umožní administrátorovi odeslat zprávu na Discord ID, herní nick, App ID nebo E-mail přímo z rozhraní."""
    is_admin, admin_name = _check_admin_request()
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizováno - vyžadována administrátorská práva"}), 401

    data = request.get_json(silent=True) or {}
    target_raw = str(data.get("target", "")).strip()
    title = str(data.get("title", "")).strip() or "🔔 Zpráva administrátora DataCore"
    message = str(data.get("message", "")).strip()
    channel = str(data.get("channel", "both")).strip().lower()
    if channel not in ["both", "discord", "email"]:
        channel = "both"
    image_url = str(data.get("image_url", "")).strip()

    if not target_raw:
        return jsonify({"status": "error", "message": "Zadejte cílové Discord ID, herní nick, App ID nebo E-mail"}), 400
    if not message:
        return jsonify({"status": "error", "message": "Zadejte text zprávy"}), 400

    resolved_email = None
    resolved_discord = None
    resolved_nick = target_raw

    target_clean = target_raw.strip()
    digits_only = re.sub(r'[^0-9]', '', target_clean)

    # 1. Je to E-mail?
    if "@" in target_clean and "." in target_clean:
        resolved_email = target_clean
        db = get_db_client()
        if db:
            try:
                res = db.table("users").select("id, app_id, nick, discord_id, email").ilike("email", target_clean).execute().data
                if res:
                    resolved_nick = res[0].get("nick") or target_clean
                    if res[0].get("discord_id") and str(res[0]["discord_id"]).isdigit():
                        resolved_discord = str(res[0]["discord_id"])
            except Exception: pass

    # 2. Je to Discord ID? (15–22 číslic, i když před ním je # nebo <@...>)
    elif len(digits_only) >= 15:
        resolved_discord = digits_only
        db = get_db_client()
        if db:
            try:
                res = db.table("users").select("id, app_id, nick, discord_id, email").eq("discord_id", digits_only).execute().data
                if res:
                    resolved_nick = res[0].get("nick") or target_raw
                    if res[0].get("email") and "@" in str(res[0]["email"]):
                        resolved_email = str(res[0]["email"]).strip()
            except Exception: pass

    # 3. Je to App ID? (#1024 nebo 1024 o délce < 15)
    elif digits_only and (target_clean.startswith('#') or (digits_only == target_clean and len(digits_only) < 15)):
        db = get_db_client()
        found_u = None
        if db:
            try:
                res = db.table("users").select("id, app_id, nick, discord_id, email").eq("app_id", int(digits_only)).execute().data
                if res: found_u = res[0]
            except Exception as e_app:
                sys_log(f"[ADMIN NOTIF] Chyba hledání App ID: {e_app}")
        if found_u:
            resolved_nick = found_u.get("nick") or f"App #{digits_only}"
            if found_u.get("discord_id") and str(found_u["discord_id"]).isdigit():
                resolved_discord = str(found_u["discord_id"])
            if found_u.get("email") and "@" in str(found_u["email"]):
                resolved_email = str(found_u["email"]).strip()
        else:
            return jsonify({
                "status": "error",
                "message": f"Uživatel s App ID #{digits_only} nebyl v databázi nalezen."
            }), 400

    # 4. Hledání podle herního Nicku
    else:
        db = get_db_client()
        found_u = None
        if db:
            try:
                res = db.table("users").select("id, app_id, nick, discord_id, email").ilike("nick", target_clean).execute().data
                if res: found_u = res[0]
                if not found_u:
                    res = db.table("users").select("id, app_id, nick, discord_id, email").ilike("nick", f"%{target_clean}%").limit(1).execute().data
                    if res: found_u = res[0]
            except Exception as e_nick:
                sys_log(f"[ADMIN NOTIF] Chyba hledání nicku: {e_nick}")
        if not found_u:
            try:
                from main import _get_fallback_users
                all_u = _get_fallback_users()
                for u in all_u:
                    if target_clean.lower() == str(u.get('nick','')).lower():
                        found_u = u; break
                if not found_u:
                    for u in all_u:
                        if target_clean.lower() in str(u.get('nick','')).lower():
                            found_u = u; break
            except Exception: pass

        if found_u:
            resolved_nick = found_u.get("nick") or target_clean
            if found_u.get("discord_id") and str(found_u["discord_id"]).isdigit():
                resolved_discord = str(found_u["discord_id"])
            if found_u.get("email") and "@" in str(found_u["email"]):
                resolved_email = str(found_u["email"]).strip()
        else:
            return jsonify({
                "status": "error",
                "message": f"Uživatel '{target_raw}' nebyl v databázi nalezen. Zadejte platný nick, App ID (např. #1024), Discord ID nebo e-mail."
            }), 400

    # Kontrola dostupnosti zvoleného kanálu
    if channel == "email" and not resolved_email:
        return jsonify({
            "status": "error",
            "message": f"Uživatel '{resolved_nick}' nemá v databázi evidovaný e-mail. Zvolte prosím 'Pouze Discord' nebo zadejte e-mail přímo."
        }), 400

    if channel == "discord" and not resolved_discord:
        return jsonify({
            "status": "error",
            "message": f"Uživatel '{resolved_nick}' nemá v databázi evidované číselné Discord ID. Zvolte prosím 'Pouze E-mail' nebo vložte Discord ID přímo."
        }), 400

    now_str = get_prague_time().strftime("%d.%m.%Y %H:%M")
    admin_display_name = admin_name or "marekk_czz"
    results = []
    email_sent = False
    discord_sent = False
    discord_queued = False
    queue_id = None

    embed_data = {
        "title": title,
        "description": message,
        "color": 0x8b5cf6,
        "fields": [
            {"name": "Odesílatel", "value": f"Administrátor ({admin_display_name})", "inline": True},
            {"name": "Čas", "value": now_str, "inline": True}
        ],
        "footer": {"text": f"Odeslal administrátor {admin_display_name} • DataCore OIS IDPK"}
    }
    if image_url:
        embed_data["image"] = {"url": image_url}

    dm_text = f"🔔 **{title}**\n\n{message}"
    if image_url:
        if image_url.startswith("http://") or image_url.startswith("https://"):
            dm_text += f"\n\n📷 [Přiložený obrázek: {image_url}]"
        else:
            dm_text += "\n\n📷 [Přiložen obrázek]"
    dm_text += f"\n\n*Odesílatel: Administrátor ({admin_display_name}) • {now_str}*"

    # 1. Pokud máme E-mail a je zvolen kanál 'both' nebo 'email'
    if resolved_email and channel in ["both", "email"]:
        try:
            from main import send_notification_email_sync
            send_notification_email_sync(resolved_email, embed_data, dm_text, rule_id=f"admin_direct_{int(time.time())}", is_one_time=True)
            email_sent = True
            results.append(f"E-mail doručen na {resolved_email}")
        except Exception as e_em:
            results.append(f"E-mail ({resolved_email}) selhal: {e_em}")

    # 2. Pokud máme Discord ID a je zvolen kanál 'both' nebo 'discord'
    if resolved_discord and channel in ["both", "discord"]:
        try:
            from main import get_bot_loop, send_user_dm, bot
            b_loop = get_bot_loop()
            is_ready = bool(bot and hasattr(bot, 'is_ready') and bot.is_ready())
            if b_loop and is_ready:
                try:
                    fut = asyncio.run_coroutine_threadsafe(
                        send_user_dm(
                            resolved_discord,
                            title,
                            message,
                            0x8b5cf6,
                            fields=[("Odesílatel", f"Administrátor ({admin_display_name})"), ("Čas", now_str)],
                            is_admin_direct=True,
                            image_url=image_url or None
                        ),
                        b_loop
                    )
                    ok = fut.result(timeout=6.0)
                    if ok:
                        discord_sent = True
                        results.append(f"Discord DM doručeno na `{resolved_discord}`")
                    else:
                        # Dočasné selhání přímého volání -> zařadit do fronty jako spolehlivou záchranu
                        queue_id = f"dm_{int(time.time())}_{uuid.uuid4().hex[:6]}"
                        NOTIFICATION_DELIVERY_TRACKER[queue_id] = {
                            "status": "queued",
                            "target": resolved_discord,
                            "created_at": time.time(),
                            "detail": "Zařazeno do fronty (probíhá doručení)"
                        }
                        NOTIFICATION_DM_QUEUE.put({
                            "discord_id": resolved_discord,
                            "email": None,
                            "dm_text": dm_text,
                            "embed": embed_data,
                            "rule_id": f"admin_direct_{int(time.time())}",
                            "queue_id": queue_id,
                            "trigger": "admin_direct_message",
                        })
                        discord_queued = True
                        results.append("Discord DM zařazeno do fronty k doručení")
                except Exception as e_fut:
                    queue_id = f"dm_{int(time.time())}_{uuid.uuid4().hex[:6]}"
                    NOTIFICATION_DELIVERY_TRACKER[queue_id] = {
                        "status": "queued",
                        "target": resolved_discord,
                        "created_at": time.time(),
                        "detail": "Zařazeno do fronty (bot se synchronizuje)"
                    }
                    NOTIFICATION_DM_QUEUE.put({
                        "discord_id": resolved_discord,
                        "email": None,
                        "dm_text": dm_text,
                        "embed": embed_data,
                        "rule_id": f"admin_direct_{int(time.time())}",
                        "queue_id": queue_id,
                        "trigger": "admin_direct_message",
                    })
                    discord_queued = True
                    results.append("Discord DM zařazeno do fronty")
            else:
                # Zařazení do odesílací fronty jako fallback (bot se právě připojuje)
                queue_id = f"dm_{int(time.time())}_{uuid.uuid4().hex[:6]}"
                NOTIFICATION_DELIVERY_TRACKER[queue_id] = {
                    "status": "queued",
                    "target": resolved_discord,
                    "created_at": time.time(),
                    "detail": "Zařazeno do fronty (bot se připojuje k Discordu)"
                }
                NOTIFICATION_DM_QUEUE.put({
                    "discord_id": resolved_discord,
                    "email": None,
                    "dm_text": dm_text,
                    "embed": embed_data,
                    "rule_id": f"admin_direct_{int(time.time())}",
                    "queue_id": queue_id,
                    "trigger": "admin_direct_message",
                })
                discord_queued = True
                results.append("Discord DM zařazeno do fronty (bot se připojuje)")
        except Exception as e_dc:
            results.append(f"Discord DM chyba: {e_dc}")

    # Zápis do lokální historie
    log_target = resolved_nick if resolved_nick != target_raw else (resolved_email or resolved_discord or target_raw)
    try:
        from local_db import local_notif_log_history
        channel_name = ("email + discord" if email_sent and (discord_sent or discord_queued) else ("email" if email_sent else "discord"))
        local_notif_log_history(log_target, f"admin_{admin_display_name}", "DIRECT_MSG", "admin_message", channel_name, message)
    except Exception:
        pass

    sys_log(f"[ADMIN NOTIF] Přímá zpráva pro: {log_target} (admin: {admin_display_name}, výsledek: {'; '.join(results)})")

    # Discord audit log
    try:
        from main import send_log
        send_log("✉️ Přímá Zpráva Administrátora", f"**Odesílatel:** {admin_display_name}\n**Příjemce:** `{log_target}` ({', '.join(results)})\n**Předmět:** {title}\n**Zpráva:**\n{message[:400]}", 0x8b5cf6)
    except Exception:
        pass

    if email_sent or discord_sent:
        return jsonify({
            "status": "success",
            "queued": False,
            "message": f"Zpráva byla úspěšně odeslána pro {log_target} ({', '.join(results)})"
        })
    elif discord_queued:
        return jsonify({
            "status": "success",
            "queued": True,
            "queue_id": queue_id,
            "message": f"Zpráva byla zařazena do fronty k doručení pro {log_target} (bot se synchronizuje s Discordem a doručí ji během chvíle)."
        })
    else:
        err_msg = f"Doručení selhalo: {'; '.join(results) if results else 'Žádný komunikační kanál nebyl dostupný nebo uživatel nemá povolené zprávy'}"
        try:
            from main import send_log
            send_log("⚠️ Selhání odeslání přímé zprávy", f"**Správce:** {admin_display_name}\n**Cíl:** `{log_target}`\n**Kanál:** `{channel}`\n**Důvod:** {err_msg}", 0xef4444, channel_name="📲・error-app")
        except Exception:
            pass
        return jsonify({
            "status": "error",
            "message": err_msg
        }), 400


@mapa_bp.route('/api/admin/notifications/check_queue_status')
def api_admin_notifications_check_queue_status():
    """Vrátí stav doručení zprávy ve frontě v reálném čase pro live feedback v administraci."""
    is_admin, _ = _check_admin_request()
    if not is_admin:
        return jsonify({"status": "error", "message": "Neoprávněný přístup"}), 401
    qid = request.args.get("queue_id", "").strip()
    if not qid:
        return jsonify({"status": "error", "message": "Chybí parametr queue_id"}), 400
    info = NOTIFICATION_DELIVERY_TRACKER.get(qid)
    if not info:
        return jsonify({"status": "unknown", "detail": "Zpráva nebyla nalezena ve frontě (pravděpodobně již zpracována)"}), 404
    return jsonify(info)


@mapa_bp.route('/api/admin/users/search')
def api_admin_users_search():
    """Vrátí seznam uživatelů pro našeptávač a chytré vyhledávání v administraci."""
    is_admin, _ = _check_admin_request()
    if not is_admin:
        return jsonify({"status": "error", "users": []}), 401

    q = str(request.args.get("q", "")).strip()
    db = get_db_client()
    users = []
    if db:
        try:
            digits = re.sub(r'[^0-9]', '', q)
            if digits and len(digits) >= 15:
                res = db.table("users").select("id, app_id, nick, discord_id, email, role").eq("discord_id", digits).limit(10).execute()
                users = res.data or []
            elif digits and q.startswith('#'):
                res = db.table("users").select("id, app_id, nick, discord_id, email, role").eq("app_id", int(digits)).limit(10).execute()
                users = res.data or []
            elif q:
                res = db.table("users").select("id, app_id, nick, discord_id, email, role").ilike("nick", f"%{q}%").limit(10).execute()
                users = res.data or []
                if not users and '@' in q:
                    res = db.table("users").select("id, app_id, nick, discord_id, email, role").ilike("email", f"%{q}%").limit(10).execute()
                    users = res.data or []
            else:
                res = db.table("users").select("id, app_id, nick, discord_id, email, role").order("id", desc=True).limit(20).execute()
                users = res.data or []
        except Exception as e:
            sys_log(f"[ADMIN USERS SEARCH] Chyba: {e}")
            users = []

    if not users:
        try:
            from main import _get_fallback_users
            all_u = _get_fallback_users()
            if q:
                q_l = q.lower().lstrip('#')
                users = [u for u in all_u if q_l in str(u.get('nick','')).lower() or q_l in str(u.get('discord_id','')) or q_l in str(u.get('app_id','')) or q_l in str(u.get('email','')).lower()][:10]
            else:
                users = all_u[:20]
        except Exception:
            pass

    return jsonify({"status": "success", "users": users})


@mapa_bp.route('/api/admin/buses/search')
def api_admin_buses_search():
    """Hledá autobusy podle SPZ, ID vozu nebo linky pro admin našeptávač."""
    is_admin, _ = _check_admin_request()
    if not is_admin:
        return jsonify({"status": "error", "buses": []}), 401

    q = str(request.args.get("q", "")).strip().upper()
    q_clean = q.replace(" ", "")
    results = []
    seen = set()

    _skip_spz_q = ("Neznámá", "Neznama", "Neznamy", "Aktivní hledání", "Aktivni hledani", "?", "", "None")
    # 1. Hledání v živých vozech (GLOBAL_BUS_CACHE)
    for bid, bc in safe_bus_cache_items():
        if bc.get("is_train") or bc.get("color_class") == "bg-bug":
            continue
        spz = str(bc.get("spz") or "").strip()
        bid_str = str(bid).strip()
        line = str(bc.get("line") or "").strip()
        if not spz or spz in _skip_spz_q or spz.startswith("[ID:"):
            continue
        key = spz.replace(" ", "").upper()
        if key in seen:
            continue

        spz_clean = spz.replace(" ", "").upper()
        if not q_clean or q_clean in spz_clean or q in bid_str or q_clean in bid_str or (line and q_clean == line.replace(" ", "").upper()):
            seen.add(key)
            dest = bc.get("destination") or "Neznámý cíl"
            stat = resolve_depot_name(bc.get("status") or "V provozu")
            results.append({
                "spz": spz,
                "bus_id": bid_str,
                "line": line,
                "destination": dest,
                "status": stat,
                "is_live": True,
                "type": bc.get("vehicle_type") or "Autobus IDPK"
            })
            if len(results) >= 25:
                break

    # 2. Hledání v paměti SPZ_MEMORY pokud je málo výsledků
    if len(results) < 25:
        for spz, mem in SPZ_MEMORY.items():
            if not spz or spz in _skip_spz_q or spz.startswith("[ID:"):
                continue
            key = spz.replace(" ", "").upper()
            if key in seen:
                continue
            if not q_clean or q_clean in key or (mem.get("line") and q_clean == str(mem.get("line")).replace(" ", "").upper()):
                seen.add(key)
                results.append({
                    "spz": spz,
                    "bus_id": str(mem.get("bus_id") or ""),
                    "line": str(mem.get("line") or ""),
                    "destination": mem.get("destination") or "",
                    "status": "V paměti",
                    "is_live": False,
                    "type": mem.get("vehicle_type") or "Autobus IDPK"
                })
                if len(results) >= 25:
                    break

    # 3. Hledání v lokální databázi spz_cache_local
    if len(results) < 25:
        try:
            from local_db import local_spz_get_all
            for r in local_spz_get_all():
                spz = str(r.get("spz") or "").strip()
                if not spz or spz in _skip_spz_q or spz.startswith("[ID:"):
                    continue
                key = spz.replace(" ", "").upper()
                if key in seen:
                    continue
                if not q_clean or q_clean in key or (r.get("linka") and q_clean == str(r.get("linka")).replace(" ", "").upper()):
                    seen.add(key)
                    results.append({
                        "spz": spz,
                        "bus_id": str(r.get("bus_id") or ""),
                        "line": str(r.get("linka") or ""),
                        "destination": "",
                        "status": "V databázi",
                        "is_live": False,
                        "type": "Autobus IDPK"
                    })
                    if len(results) >= 25:
                        break
        except Exception:
            pass

    return jsonify({"status": "success", "buses": results})


@mapa_bp.route('/api/admin/notifications/all_rules')
def api_admin_notif_all_rules():
    """Vrátí všechna aktivní pravidla v systému pro administraci obohacená o detailní údaje o uživatelích."""
    is_admin, _ = _check_admin_request()
    if not is_admin:
        return jsonify({"status": "error", "rules": []}), 401

    merged_rules = []
    try:
        from local_db import local_bus_notifications_get_for_user
        merged_rules.extend(local_bus_notifications_get_for_user() or [])
    except Exception as _e_loc:
        print(f"[ADMIN NOTIF] SQLite fetch selhal: {_e_loc}", flush=True)

    db = get_db_client()
    if db:
        try:
            try:
                res = db.table("bus_notifications").select("*").order("created_at", desc=True).execute()
            except Exception:
                res = db.table("bus_notifications").select("*").execute()
            for r in (res.data or []):
                r_id = str(r.get("id"))
                r_us = str(r.get("user_session") or "").strip()
                r_ident = str(r.get("identifier") or "").strip()
                match_idx = None
                for idx, mr in enumerate(merged_rules):
                    if str(mr.get("id")) == r_id or (r_us and r_ident and str(mr.get("user_session") or "").strip() == r_us and str(mr.get("identifier") or "").strip() == r_ident):
                        match_idx = idx
                        break
                if match_idx is not None:
                    merged_rules[match_idx] = r
                else:
                    merged_rules.append(r)
        except Exception as _e_rem:
            print(f"[ADMIN NOTIF] Vzdálený fetch pravidel selhal: {_e_rem}", flush=True)

    try:
        rules = merged_rules

        user_ids = []
        for r in rules:
            us = str(r.get("user_session") or "").strip()
            if us.isdigit():
                try:
                    user_ids.append(int(us))
                except Exception:
                    pass

        users_map = {}
        if user_ids:
            try:
                unique_ids = list(set(user_ids))
                # 1. Hledání podle id
                u_res = db.table("users").select("id, app_id, nick, discord_id, email, role").in_("id", unique_ids).execute()
                for u in (u_res.data or []):
                    users_map[str(u.get("id"))] = u
                    if u.get("app_id"):
                        users_map[str(u.get("app_id"))] = u
                    if u.get("discord_id"):
                        users_map[str(u.get("discord_id"))] = u

                # 2. Hledání podle app_id pro ID, která se nenašla
                missing_ids = [uid for uid in unique_ids if str(uid) not in users_map]
                if missing_ids:
                    u_res_app = db.table("users").select("id, app_id, nick, discord_id, email, role").in_("app_id", missing_ids).execute()
                    for u in (u_res_app.data or []):
                        users_map[str(u.get("id"))] = u
                        if u.get("app_id"):
                            users_map[str(u.get("app_id"))] = u
                        if u.get("discord_id"):
                            users_map[str(u.get("discord_id"))] = u
            except Exception as e_u:
                print(f"[ADMIN NOTIF] Chyba načtení uživatelů: {e_u}", flush=True)

        for r in rules:
            us = str(r.get("user_session") or "").strip()
            if us and not us.isdigit() and not us.startswith("admin_direct_") and us not in users_map:
                try:
                    from session_manager import find_user_by_session_token
                    u = find_user_by_session_token(db, us)
                    if u:
                        users_map[us] = u
                        if u.get("id"):
                            users_map[str(u.get("id"))] = u
                        if u.get("app_id"):
                            users_map[str(u.get("app_id"))] = u
                except Exception:
                    pass

        for r in rules:
            if isinstance(r.get("triggers"), str):
                try:
                    r["triggers"] = json.loads(r["triggers"])
                except Exception:
                    pass
            if isinstance(r.get("delivery_channels"), str):
                try:
                    r["delivery_channels"] = json.loads(r["delivery_channels"])
                except Exception:
                    pass

            us = str(r.get("user_session") or "").strip()
            user_info = users_map.get(us)
            if user_info:
                app_id_val = str(user_info.get("app_id") or "").strip()
                nick = user_info.get("nick") or ""
                if not nick:
                    nick = f"Hráč #{app_id_val}" if app_id_val else f"Uživatel"
                r["user_nick"] = nick
                r["user_app_id"] = app_id_val
                r["user_discord_id"] = str(user_info.get("discord_id") or "")
                r["user_email"] = str(user_info.get("email") or "")
                r["user_role"] = str(user_info.get("role") or "")
            elif us.startswith("admin_direct_discord_"):
                did = us.replace("admin_direct_discord_", "")
                r["user_nick"] = f"Discord #{did}"
                r["user_app_id"] = ""
                r["user_discord_id"] = did
                r["user_email"] = ""
                r["user_role"] = "Direct DM"
            elif us.startswith("admin_direct_email_"):
                em = us.replace("admin_direct_email_", "")
                r["user_nick"] = em
                r["user_app_id"] = ""
                r["user_discord_id"] = ""
                r["user_email"] = em
                r["user_role"] = "Direct Email"
            else:
                if us.isdigit() and int(us) >= 1000:
                    r["user_nick"] = f"Uživatel #{us}"
                    r["user_app_id"] = us
                else:
                    r["user_nick"] = "Uživatel" if us.isdigit() else (us if us else "Neznámý")
                    r["user_app_id"] = ""
                r["user_discord_id"] = ""
                r["user_email"] = ""
                r["user_role"] = ""

        return jsonify({"status": "success", "rules": rules})
    except Exception as e:
        return jsonify({"status": "error", "rules": [], "message": str(e)})


@mapa_bp.route('/api/admin/notifications/delete_rule', methods=['POST'])
def api_admin_notif_delete_rule():
    """Umožní administrátorovi smazat jakékoliv pravidlo."""
    is_admin, _ = _check_admin_request()
    if not is_admin:
        return jsonify({"status": "error", "message": "Neautorizováno"}), 401

    data = request.get_json(silent=True) or {}
    rule_id = data.get("id")
    if not rule_id:
        return jsonify({"status": "error", "message": "Chybí ID pravidla"}), 400

    try:
        from local_db import local_bus_notification_delete
        local_bus_notification_delete(rule_id)
    except Exception as _e_loc:
        print(f"[ADMIN NOTIF] Chyba mazání v SQLite: {_e_loc}", flush=True)

    db = get_db_client()
    if db:
        try:
            db.table("bus_notifications").delete().eq("id", rule_id).execute()
        except Exception as _e_rem:
            print(f"[ADMIN NOTIF] Chyba mazání v cloudu: {_e_rem}", flush=True)

    global _CACHED_NOTIF_RULES_TS
    _CACHED_NOTIF_RULES_TS = 0
    sys_log(f"[ADMIN NOTIF] Pravidlo {rule_id} smazáno administrátorem")
    return jsonify({"status": "success", "message": "Pravidlo bylo smazáno"})


@mapa_bp.route('/api/admin/notifications/history')
def api_admin_notif_full_history():
    """Vrátí celosystémovou historii notifikací."""
    is_admin, _ = _check_admin_request()
    if not is_admin:
        return jsonify({"status": "error", "history": []}), 401

    try:
        from local_db import local_notif_get_history
        hist = local_notif_get_history(user_session=None, limit=100)

        # Česky přeložené spouštěče pro přehlednost v dashboardu
        TRIGGER_LABELS = {
            "depot_out": "Výjezd z depa",
            "depot_in": "Zájezd do depa",
            "started_moving": "Rozjezd vozu",
            "new_line": "Nová linka",
            "stopped": "Vůz zastavil",
            "delay": "Zpoždění",
            "delay_normal": "Snížení zpoždění",
            "custom_status": "Změna stavu",
            "trip_change": "Změna spoje"
        }

        # Pokus o namapování uživatelských jmen pro cíle
        db = get_db_client()
        users_map = {}
        if db:
            try:
                u_res = db.table("users").select("id, app_id, nick, discord_id, email").execute()
                for u in (u_res.data or []):
                    if u.get("id"): users_map[str(u.get("id"))] = u
                    if u.get("app_id"): users_map[str(u.get("app_id"))] = u
                    if u.get("discord_id"): users_map[str(u.get("discord_id"))] = u
            except Exception:
                pass

        for h in hist:
            t_key = str(h.get("trigger") or "").strip()
            if t_key in TRIGGER_LABELS:
                h["trigger"] = TRIGGER_LABELS[t_key]
            
            target_val = str(h.get("target") or h.get("user_session") or "").strip()
            if target_val in users_map:
                u_item = users_map[target_val]
                h["target"] = u_item.get("nick") or f"Hráč #{u_item.get('app_id')}" or target_val
            elif target_val.startswith("admin_direct_discord_"):
                h["target"] = f"Discord #{target_val.replace('admin_direct_discord_', '')}"
            elif target_val.startswith("admin_direct_email_"):
                h["target"] = target_val.replace('admin_direct_email_', '')

        return jsonify({"status": "success", "history": hist})
    except Exception as e:
        return jsonify({"status": "error", "history": [], "message": str(e)})
