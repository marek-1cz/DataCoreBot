"""
Turso Database Client & Resilient LibSQL Adapter for DataCoreBot
Poskytuje identické rozhraní jako supabase-py (.table(...).select().eq().execute()),
vybavené nekompromisním bezpečnostním štítem proti překročení limitů:
- Striktní počítadlo a měsíční rozpočet čtení (Read Budget Tracker)
- In-memory Query Caching (TTL + automatická invalidace při zápisu)
- Automatická detekce "Reads Blocked" a okamžitý fallback na lokální SQLite / paměť
- Circuit Breaker: automatické odstavení před vyčerpáním limitu (ochrana účtu)
- Periodický recovery probe (testuje SELECT 1; pro automatický návrat do normálu)
- Garantované vytváření indexů (pro zamezení Full Table Scanům)
"""

import os
import json
import urllib.request
import urllib.error
import time
import threading
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

_DEFAULT_TURSO_URL = os.environ.get("TURSO_DATABASE_URL") or os.environ.get("TURSO_URL") or "libsql://datacorebot-marek-1cz.aws-eu-north-1.turso.io"
# BEZPEČNOST: token už není ve zdrojovém kódu – nastav env TURSO_AUTH_TOKEN.
_DEFAULT_TURSO_TOKEN = os.environ.get("TURSO_AUTH_TOKEN") or ""
if not _DEFAULT_TURSO_TOKEN:
    print("[SECURITY] TURSO_AUTH_TOKEN není nastaven – Turso nebude dostupné.", flush=True)

# ═══════════════════════════════════════════════════════════════════════════════
# READ BUDGET, CIRCIUT BREAKER & STATUS MONITORING
# ═══════════════════════════════════════════════════════════════════════════════
TURSO_MONTHLY_LIMIT = 500_000_000      # 500M row reads v bezplatném Starter plánu
TURSO_SAFE_THROTTLE = 350_000_000      # 70 % -> aktivace šetřícího režimu
TURSO_CIRCUIT_BREAKER = 450_000_000    # 90 % -> preventivní zastavení cloud SELECTů

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_BUDGET_FILE = os.path.join(_BASE_DIR, "turso_budget.json")
_STATE_LOCK = threading.RLock()

def _get_current_month_key():
    try:
        return datetime.now(ZoneInfo("Europe/Prague")).strftime("%Y-%m")
    except Exception:
        return datetime.now().strftime("%Y-%m")

_TURSO_STATE = {
    "month": _get_current_month_key(),
    "row_reads": 0,
    "queries_count": 0,
    "blocked": False,
    "blocked_reason": "",
    "last_blocked_ts": 0.0,
    "saving_mode": False,
    "circuit_breaker": False,
    "last_probe_ts": 0.0,
    "last_save_ts": 0.0
}

def _load_budget_state():
    global _TURSO_STATE
    curr_m = _get_current_month_key()
    if os.path.exists(_BUDGET_FILE):
        try:
            with open(_BUDGET_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                if saved.get("month") == curr_m:
                    _TURSO_STATE.update(saved)
                else:
                    # Nový měsíc! Reset počítadel
                    _TURSO_STATE["month"] = curr_m
                    _TURSO_STATE["row_reads"] = 0
                    _TURSO_STATE["queries_count"] = 0
                    _TURSO_STATE["blocked"] = False
                    _TURSO_STATE["blocked_reason"] = ""
                    _TURSO_STATE["saving_mode"] = False
                    _TURSO_STATE["circuit_breaker"] = False
                    _save_budget_state()
        except Exception:
            pass
    else:
        _save_budget_state()

def _save_budget_state():
    with _STATE_LOCK:
        try:
            with open(_BUDGET_FILE, "w", encoding="utf-8") as f:
                json.dump(_TURSO_STATE, f, indent=2, ensure_ascii=False)
            _TURSO_STATE["last_save_ts"] = time.time()
        except Exception:
            pass

_load_budget_state()

_TURSO_WRITES_BLOCKED_UNTIL = 0.0
_LAST_WRITE_BLOCK_LOG = 0.0

def is_turso_write_blocked() -> bool:
    return time.time() < _TURSO_WRITES_BLOCKED_UNTIL

def set_turso_writes_blocked(val: bool, reason: str = ""):
    global _TURSO_WRITES_BLOCKED_UNTIL, _LAST_WRITE_BLOCK_LOG
    if val:
        _TURSO_WRITES_BLOCKED_UNTIL = time.time() + 1800  # 30 minut circuit breaker pro zápisy
        now = time.time()
        if now - _LAST_WRITE_BLOCK_LOG > 300:
            _LAST_WRITE_BLOCK_LOG = now
            print(f"[TursoClient] Zápisy do Turso jsou blokovány kvótou (writes forbidden). Přepínám na lokální zálohy.", flush=True)
    else:
        _TURSO_WRITES_BLOCKED_UNTIL = 0.0

def is_turso_blocked_error(err_str: str) -> bool:
    if not err_str:
        return False
    low = str(err_str).lower()
    if "write operations are forbidden" in low or "writes are blocked" in low:
        return False
    return any(p in low for p in [
        "reads are blocked",
        "sql read operations are forbidden",
        "read limit",
        "limit has now been reached",
        "read quota exceeded",
        "plan limit"
    ])

def is_turso_blocked() -> bool:
    # Pokud začal nový měsíc, prověř unblock
    curr_m = _get_current_month_key()
    if _TURSO_STATE.get("month") != curr_m:
        with _STATE_LOCK:
            _TURSO_STATE["month"] = curr_m
            _TURSO_STATE["row_reads"] = 0
            _TURSO_STATE["queries_count"] = 0
            _TURSO_STATE["blocked"] = False
            _TURSO_STATE["circuit_breaker"] = False
            _save_budget_state()
        return False
    return bool(_TURSO_STATE.get("blocked") or _TURSO_STATE.get("circuit_breaker"))

def is_turso_saving_mode() -> bool:
    return bool(_TURSO_STATE.get("saving_mode") or is_turso_blocked())

_LAST_ALERT_TS = 0.0

def set_turso_blocked(val: bool, reason: str = ""):
    global _LAST_ALERT_TS
    with _STATE_LOCK:
        old_val = _TURSO_STATE.get("blocked")
        _TURSO_STATE["blocked"] = val
        if val:
            _TURSO_STATE["circuit_breaker"] = True
            _TURSO_STATE["saving_mode"] = True
            _TURSO_STATE["blocked_reason"] = reason or "Reads blocked by Turso"
            _TURSO_STATE["last_blocked_ts"] = time.time()
        else:
            _TURSO_STATE["circuit_breaker"] = False
            _TURSO_STATE["saving_mode"] = False
            _TURSO_STATE["blocked_reason"] = ""
        _save_budget_state()

    if val and (not old_val or time.time() - _LAST_ALERT_TS > 3600):
        _LAST_ALERT_TS = time.time()
        print("\n" + "="*80, flush=True)
        print("[TURSO SHIELD] [!] POZOR: Cloudova databaze Turso - BLOCKED stav!", flush=True)
        print(f"[TURSO SHIELD] Důvod: {reason or _TURSO_STATE.get('blocked_reason')}", flush=True)
        print("[TURSO SHIELD] Okamžitě aktivován NOUZOVÝ AUTONOMNÍ REŽIM: Všechny čtecí SELECT dotazy jsou", flush=True)
        print("[TURSO SHIELD] obsluhovány z in-memory cache, lokální SQLite (datacore_local.db) a JSON záloh.", flush=True)
        print("[TURSO SHIELD] Nedochází k žádnému přetěžování sítě ani chybám pro uživatele webu/bota.", flush=True)
        print("="*80 + "\n", flush=True)

        try:
            import main
            if hasattr(main, "set_supabase_restricted"):
                main.set_supabase_restricted(True)
            if hasattr(main, "EGRESS_SAVE_MODE"):
                main.EGRESS_SAVE_MODE = True
        except Exception:
            pass

def record_turso_reads(count: int):
    with _STATE_LOCK:
        _TURSO_STATE["row_reads"] = _TURSO_STATE.get("row_reads", 0) + max(1, count)
        _TURSO_STATE["queries_count"] = _TURSO_STATE.get("queries_count", 0) + 1
        reads = _TURSO_STATE["row_reads"]

        if reads >= TURSO_SAFE_THROTTLE and not _TURSO_STATE.get("saving_mode"):
            _TURSO_STATE["saving_mode"] = True
            print(f"[TURSO SHIELD] ⚠️ Dosaženo 70 % rozpočtu čtení ({reads:,} / {TURSO_MONTHLY_LIMIT:,}). Aktivován šetřící režim.", flush=True)
            try:
                import main
                main.EGRESS_SAVE_MODE = True
            except Exception:
                pass

        if reads >= TURSO_CIRCUIT_BREAKER and not _TURSO_STATE.get("circuit_breaker"):
            _TURSO_STATE["circuit_breaker"] = True
            print(f"[TURSO SHIELD] 🛑 CIRCUIT BREAKER AKTIVOVÁN! Dosaženo 90 % limitu ({reads:,}). Cloud SELECTy preventivně odpojeny.", flush=True)

        if time.time() - _TURSO_STATE.get("last_save_ts", 0) > 300:
            _save_budget_state()

def get_turso_read_stats() -> dict:
    return {
        "month": _TURSO_STATE.get("month"),
        "row_reads": _TURSO_STATE.get("row_reads", 0),
        "limit": TURSO_MONTHLY_LIMIT,
        "percentage": round((_TURSO_STATE.get("row_reads", 0) / TURSO_MONTHLY_LIMIT) * 100, 2),
        "blocked": is_turso_blocked(),
        "saving_mode": is_turso_saving_mode(),
        "reason": _TURSO_STATE.get("blocked_reason", "")
    }

def probe_turso_unblock(force: bool = False) -> bool:
    """Otestuje, zda Turso obnovilo povolené čtení (např. 1. den v měsíci nebo navýšení kvóty)."""
    now = time.time()
    if not force and now - _TURSO_STATE.get("last_probe_ts", 0) < 600:
        return not is_turso_blocked()
    _TURSO_STATE["last_probe_ts"] = now

    client = get_turso_db()
    if not client:
        return False
    try:
        r = client._execute_single_raw("SELECT 1 as probe;")
        if r and not r.error:
            if is_turso_blocked():
                print("[TURSO SHIELD] ✅ Turso DB byla úspěšně odblokována! Návrat do běžného cloudového provozu.", flush=True)
                set_turso_blocked(False)
            return True
        else:
            if r and is_turso_blocked_error(r.error):
                set_turso_blocked(True, reason=r.error)
            return False
    except Exception as e:
        if is_turso_blocked_error(str(e)):
            set_turso_blocked(True, reason=str(e))
        return False


# ═══════════════════════════════════════════════════════════════════════════════
# IN-MEMORY QUERY CACHE S AUTOMATICKOU INVALIDACÍ PŘI ZÁPISU
# ═══════════════════════════════════════════════════════════════════════════════
_QUERY_CACHE = {}          # {cache_key: (ts, data, ttl, table_name)}
_CACHE_LOCK = threading.RLock()

_TABLE_TTLS = {
    "settings": 180,           # 3 minuty
    "software_versions": 300,  # 5 minut
    "users": 60,               # 1 minuta
    "bus_notifications": 60,   # 1 minuta
    "depot_zones": 600,        # 10 minut
    "depot_history": 30,       # 30 sekund
    "supporters": 300,         # 5 minut
    "spz_cache": 30            # 30 sekund
}

_D1_ROUTED_TABLES = frozenset({
    "users", "app_sessions", "settings", "software_versions", "supporters",
    "feedback", "bus_notifications", "app_messages", "read_messages",
    "team", "pending_roles", "bot_settings",
    "gtfs_feed_versions", "gtfs_line_updates",
    "depot_zones", "stop_overrides", "route_stop_overrides", "custom_routes",
    "depot_history",
    "stats_lines", "stats_stops", "user_stats_lines", "user_stats_stops",
    "download_logs", "page_visits",
})
_D1_ANALYTICS_TABLES = frozenset({
    "stats_lines", "stats_stops", "user_stats_lines", "user_stats_stops",
    "download_logs", "page_visits", "read_messages",
})


def _get_d1_protection_info():
    """Vrátí (tier, d1_client) bez vyhození výjimky."""
    try:
        from cloudflare_d1 import get_d1_client, get_d1_protection_tier
        return get_d1_protection_tier(), get_d1_client()
    except Exception:
        return 0, None


def _py_to_d1_param(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def get_query_cache(cache_key):
    now = time.time()
    d1_tier, _ = _get_d1_protection_info()
    with _CACHE_LOCK:
        entry = _QUERY_CACHE.get(cache_key)
        if entry:
            ts, data, ttl, tbl = entry
            mult = 3.0 if (is_turso_saving_mode() or d1_tier >= 1) else 1.0
            if now - ts <= (ttl * mult):
                return data
            else:
                _QUERY_CACHE.pop(cache_key, None)
    return None

def set_query_cache(cache_key, data, table_name):
    ttl = _TABLE_TTLS.get(table_name, 25)
    with _CACHE_LOCK:
        _QUERY_CACHE[cache_key] = (time.time(), data, ttl, table_name)

def invalidate_query_cache(table_name):
    with _CACHE_LOCK:
        to_del = [k for k, v in _QUERY_CACHE.items() if v[3] == table_name]
        for k in to_del:
            _QUERY_CACHE.pop(k, None)


# ═══════════════════════════════════════════════════════════════════════════════
# LOKÁLNÍ AUTONOMNÍ FALLBACK & PERSISTENCE ENGINE PRO USERS A OSTATNÍ TABULKY
# ═══════════════════════════════════════════════════════════════════════════════
def _find_file(fn):
    for d in [_BASE_DIR, os.path.dirname(_BASE_DIR)]:
        p = os.path.join(d, fn)
        if os.path.exists(p):
            return p
    return os.path.join(_BASE_DIR, fn)

def _load_deleted_tombstones():
    t_file = _find_file("deleted_users.json")
    if t_file and os.path.exists(t_file):
        try:
            with open(t_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"app_ids": [1025, 1028, 2006], "ids": [44, 47, 77], "discord_ids": ["1501257673239433256", "1362792557561511956", "666729775879946253"]}

def _is_tombstoned_user(u, tombstones=None):
    if not u or not isinstance(u, dict):
        return False
    if tombstones is None:
        tombstones = _load_deleted_tombstones()
    t_app_ids = [str(x) for x in tombstones.get("app_ids", [])]
    t_ids = [str(x) for x in tombstones.get("ids", [])]
    t_discord_ids = [str(x) for x in tombstones.get("discord_ids", [])]
    
    aid = str(u.get("app_id") or "").strip()
    uid = str(u.get("id") or "").strip()
    did = str(u.get("discord_id") or "").strip()
    
    if aid and aid in t_app_ids:
        return True
    if uid and uid in t_ids:
        return True
    if did and did in t_discord_ids:
        return True
    return False

def _add_deleted_tombstone(u):
    if not u or not isinstance(u, dict):
        return
    t_file = _find_file("deleted_users.json")
    try:
        t = _load_deleted_tombstones()
        aid = u.get("app_id")
        uid = u.get("id")
        did = u.get("discord_id")
        
        if aid is not None:
            try: aid_int = int(aid)
            except: aid_int = aid
            if aid_int not in t.setdefault("app_ids", []):
                t["app_ids"].append(aid_int)
        if uid is not None:
            try: uid_int = int(uid)
            except: uid_int = uid
            if uid_int not in t.setdefault("ids", []):
                t["ids"].append(uid_int)
        if did is not None:
            did_str = str(did).strip()
            if did_str and did_str not in t.setdefault("discord_ids", []):
                t["discord_ids"].append(did_str)
                
        with open(t_file, "w", encoding="utf-8") as f:
            json.dump(t, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[TURSO LOCAL DB] Error saving tombstone: {e}", flush=True)

def _extract_arg_val(arg):
    if isinstance(arg, dict) and "value" in arg:
        return arg["value"]
    return arg

def _match_user_dict(u, where_clauses, args):
    if not where_clauses:
        return True
    arg_vals = [_extract_arg_val(a) for a in (args or [])]
    for idx, w in enumerate(where_clauses):
        val = arg_vals[idx] if idx < len(arg_vals) else None
        val_str = str(val).strip() if val is not None else ""
        
        if " = ?" in w:
            col = w.split(" = ?")[0].strip().strip('"')
            if col in ("is_banned", "is_deleted", "dashboard_access", "is_online"):
                b_val = (val is True) or (val_str.lower() in ("true", "1"))
                if bool(u.get(col)) != b_val:
                    return False
            else:
                u_val_str = str(u.get(col) or "").strip()
                if col in ("login_token", "web_session_token", "download_token", "session_id", "discord_id", "app_id"):
                    if u_val_str != val_str:
                        return False
                elif u_val_str.lower() != val_str.lower():
                    return False

        elif " != ?" in w:
            col = w.split(" != ?")[0].strip().strip('"')
            if col in ("is_banned", "is_deleted", "dashboard_access", "is_online"):
                b_val = (val is True) or (val_str.lower() in ("true", "1"))
                if bool(u.get(col)) == b_val:
                    return False
            else:
                u_val_str = str(u.get(col) or "").strip()
                if col in ("login_token", "web_session_token", "download_token", "session_id", "discord_id", "app_id"):
                    if u_val_str == val_str:
                        return False
                elif u_val_str.lower() == val_str.lower():
                    return False

        elif "LIKE" in w.upper():
            clean_pat = val_str.strip("%").lower()
            matched = False
            for col in ("role", "nick", "email", "web_session_token"):
                if f'"{col}"' in w or col in w:
                    u_val = str(u.get(col) or "").lower()
                    if clean_pat in u_val:
                        matched = True
                    break
            if not matched:
                return False

        elif "IS NULL" in w.upper():
            col = w.split()[0].strip().strip('"')
            if u.get(col) is not None and str(u.get(col)).strip() != "":
                return False

    return True

def _merge_users_with_backup(res_rows, where_clauses=None, args=None, order_by=None, limit_val=None, columns="*"):
    tombstones = _load_deleted_tombstones()
    u_file = _find_file("users_backup.json")
    backup_users = []
    if u_file and os.path.exists(u_file):
        try:
            with open(u_file, "r", encoding="utf-8") as f:
                backup_users = json.load(f)
        except Exception:
            backup_users = []

    backup_by_did = {}
    backup_by_id = {}
    backup_by_aid = {}
    for bu in backup_users:
        if _is_tombstoned_user(bu, tombstones):
            continue
        did = str(bu.get("discord_id") or "").strip()
        uid = str(bu.get("id") or "").strip()
        aid = str(bu.get("app_id") or "").strip()
        if did: backup_by_did[did] = bu
        if uid: backup_by_id[uid] = bu
        if aid: backup_by_aid[aid] = bu

    merged_dict = {}
    cloud_keys = set()
    for idx, r in enumerate(res_rows or []):
        if _is_tombstoned_user(r, tombstones):
            continue
        did = str(r.get("discord_id") or "").strip()
        uid = str(r.get("id") or "").strip()
        aid = str(r.get("app_id") or "").strip()
        
        local_u = None
        if did and did in backup_by_did: local_u = backup_by_did[did]
        elif uid and uid in backup_by_id: local_u = backup_by_id[uid]
        elif aid and aid in backup_by_aid: local_u = backup_by_aid[aid]

        u_copy = dict(r)
        if local_u:
            # Cloud (D1) je zdroj pravdy. Lokální záloha přepíše jen pole, která čekají na odeslání
            # do cloudu (_dirty) – jinak by zastaralá záloha (po redeployi / restartu) vracela staré role,
            # dashboard_access apod. a role by „sami mizely“. Chybějící (prázdné) hodnoty se dál doplňují ze zálohy.
            dirty = local_u.get("_dirty") or {}
            for fld in ("role", "hwid", "ip_address", "is_banned", "is_deleted", "deleted_at", "dashboard_access", "nick", "email", "web_login_at", "login_token", "download_token", "app_id", "registered_at", "avatar_url", "notify", "dashboard_level"):
                if fld not in local_u or local_u[fld] is None:
                    continue
                cloud_empty = (u_copy.get(fld) is None or str(u_copy.get(fld)).strip() in ("", "None"))
                if fld in dirty or cloud_empty:
                    u_copy[fld] = local_u[fld]

        # Pojistka: pokud uživatel v cloudu neměl app_id (None), ale v záloze existuje nebo je potřeba přidělit
        raw_aid = u_copy.get("app_id")
        if raw_aid is None or str(raw_aid).strip() in ("", "None"):
            if local_u and local_u.get("app_id") is not None:
                u_copy["app_id"] = local_u["app_id"]
            else:
                is_discord = bool(did and did.isdigit() and did != "čeká na odpověd")
                used_ids = set()
                for x in backup_users:
                    try:
                        used_ids.add(int(x.get("app_id")))
                    except Exception:
                        pass
                for x in (res_rows or []):
                    try:
                        used_ids.add(int(x.get("app_id")))
                    except Exception:
                        pass
                if is_discord:
                    disc_ids = [a for a in used_ids if 1000 <= a < 2000]
                    u_copy["app_id"] = (max(disc_ids) + 1) if disc_ids else 1001
                else:
                    web_ids = [a for a in used_ids if a >= 2000]
                    u_copy["app_id"] = (max(web_ids) + 1) if web_ids else 2001

        u_copy.pop("_dirty", None)
        k = did or (f"id_{uid}" if uid else (f"aid_{aid}" if aid else f"_cloud_{idx}"))
        merged_dict[k] = u_copy
        cloud_keys.add(k)

    has_partial_cloud = any(ck.startswith("_cloud_") for ck in cloud_keys)
    if not has_partial_cloud:
        for bu in backup_users:
            if _is_tombstoned_user(bu, tombstones):
                continue
            did = str(bu.get("discord_id") or "").strip()
            uid = str(bu.get("id") or "").strip()
            aid = str(bu.get("app_id") or "").strip()
            k = did or (f"id_{uid}" if uid else f"aid_{aid}")
            if k not in merged_dict:
                _bu_copy = dict(bu)
                _bu_copy.pop("_dirty", None)
                merged_dict[k] = _bu_copy

    result = []
    for k, u in merged_dict.items():
        if k in cloud_keys or _match_user_dict(u, where_clauses or [], args or []):
            result.append(u)

    if order_by:
        for ob in reversed(order_by):
            parts = ob.strip().split()
            col = parts[0].strip('"')
            desc = len(parts) > 1 and parts[1].upper() == "DESC"
            def _sort_key(item, c=col):
                v = item.get(c)
                if v is None: return -999999999 if desc else 999999999
                try: return float(v)
                except (ValueError, TypeError): return str(v).lower()
            result.sort(key=_sort_key, reverse=desc)

    if limit_val is not None:
        result = result[:int(limit_val)]

    if columns and columns != "*":
        req_cols = [c.strip().strip('"') for c in columns.split(",") if c.strip()]
        result = [{c: item.get(c) for c in req_cols} for item in result]

    return result


# ── Pole uživatele, u kterých sledujeme „čeká na odeslání do cloudu“ (ochrana proti vracení starých hodnot) ──
_DIRTY_TRACKED_FIELDS = frozenset({
    "role", "hwid", "ip_address", "is_banned", "is_deleted", "deleted_at", "dashboard_access",
    "nick", "email", "avatar_url", "notify", "dashboard_level",
})
_USERS_BACKUP_LOCK = threading.RLock()

def _clear_user_dirty(where_clauses, args, fields):
    """Po úspěšném zápisu do cloudu smaže příznak _dirty u daných polí (cloud je opět aktuální)."""
    try:
        with _USERS_BACKUP_LOCK:
            u_file = _find_file("users_backup.json")
            if not os.path.exists(u_file):
                return
            with open(u_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            changed = False
            for u in data:
                d = u.get("_dirty")
                if isinstance(d, dict) and d and _match_user_dict(u, where_clauses, args):
                    for fld in fields:
                        if fld in d:
                            d.pop(fld, None)
                            changed = True
                    if not d:
                        u.pop("_dirty", None)
            if changed:
                tmp = u_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                os.replace(tmp, u_file)
    except Exception as e:
        print(f"[USERS DIRTY CLEAR ERR] {e}", flush=True)

def _resync_dirty_users_once():
    """Zkusí poslat do cloudu změny, které se při zápisu nepodařily (D1 limit, výpadek). Vrací počet odeslaných uživatelů."""
    sent = 0
    try:
        _, d1_c = _get_d1_protection_info()
        if not d1_c:
            return 0
        with _USERS_BACKUP_LOCK:
            u_file = _find_file("users_backup.json")
            if not os.path.exists(u_file):
                return 0
            with open(u_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            changed = False
            for u in data:
                d = u.get("_dirty")
                if not isinstance(d, dict) or not d:
                    continue
                if u.get("id"):
                    wcol, wval = "id", u.get("id")
                elif u.get("discord_id") and str(u.get("discord_id")) not in ("None", "", "čeká na odpověd"):
                    wcol, wval = "discord_id", str(u.get("discord_id"))
                elif u.get("app_id"):
                    wcol, wval = "app_id", u.get("app_id")
                else:
                    continue
                flds = [k for k in d.keys() if k in u]
                if not flds:
                    u.pop("_dirty", None); changed = True
                    continue
                sql = 'UPDATE "users" SET ' + ", ".join(f'"{k}" = ?' for k in flds) + f' WHERE "{wcol}" = ?;'
                try:
                    d1_c.execute(sql, [_py_to_d1_param(u[k]) for k in flds] + [wval], essential=True)
                    u.pop("_dirty", None); changed = True; sent += 1
                except Exception:
                    # D1 pořád nepřijímá zápisy – zkusíme znovu při dalším běhu
                    continue
            if changed:
                tmp = u_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                os.replace(tmp, u_file)
        if sent:
            invalidate_query_cache("users")
    except Exception as e:
        print(f"[USERS RESYNC ERR] {e}", flush=True)
    return sent

def _users_resync_loop():
    time.sleep(45)
    while True:
        try:
            _resync_dirty_users_once()
        except Exception:
            pass
        time.sleep(180)

_users_resync_started = False
def start_users_resync_thread():
    global _users_resync_started
    if _users_resync_started:
        return
    _users_resync_started = True
    threading.Thread(target=_users_resync_loop, daemon=True, name="users-dirty-resync").start()

def _local_update_users(where_clauses, args, payload_data):
    u_file = _find_file("users_backup.json")
    data = []
    if os.path.exists(u_file):
        try:
            with open(u_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = []

    updated = []
    _now_ts = time.time()
    _dirty_marks = {k: _now_ts for k in (payload_data or {}).keys() if k in _DIRTY_TRACKED_FIELDS}
    for u in data:
        if _match_user_dict(u, where_clauses, args):
            u.update(payload_data)
            if _dirty_marks:
                _d = u.get("_dirty") if isinstance(u.get("_dirty"), dict) else {}
                _d.update(_dirty_marks)
                u["_dirty"] = _d
            updated.append(u.copy())

    if not updated:
        try:
            where_sql = f" WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
            raw_args = [_turso_val_to_py(a) for a in (args or [])]
            _, d1_c = _get_d1_protection_info()
            rows = d1_c.execute(f"SELECT * FROM \"users\"{where_sql};", raw_args, essential=True) if d1_c else []
            if rows:
                for row in rows:
                    row.update(payload_data)
                    if _dirty_marks:
                        row["_dirty"] = dict(_dirty_marks)
                    data.append(row)
                    updated.append(row.copy())
        except Exception:
            pass

    if not updated:
        arg_vals = [_extract_arg_val(a) for a in (args or [])]
        fallback_u = dict(payload_data)
        for idx, w in enumerate(where_clauses or []):
            val = arg_vals[idx] if idx < len(arg_vals) else None
            if '"discord_id" = ?' in w and val:
                fallback_u["discord_id"] = str(val)
            elif '"app_id" = ?' in w and val:
                fallback_u["app_id"] = val
            elif '"id" = ?' in w and val:
                fallback_u["id"] = val
        if fallback_u.get("discord_id") or fallback_u.get("app_id") or fallback_u.get("id"):
            data.append(fallback_u)
            updated.append(fallback_u.copy())

    if updated:
        try:
            with open(u_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"[TURSO LOCAL DB] Error saving users_backup.json: {e}", flush=True)

    return updated

def _local_delete_users(where_clauses, args):
    u_file = _find_file("users_backup.json")
    data = []
    if os.path.exists(u_file):
        try:
            with open(u_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = []

    remaining = []
    deleted = []
    for u in data:
        if _match_user_dict(u, where_clauses, args):
            deleted.append(u)
            _add_deleted_tombstone(u)
        else:
            remaining.append(u)

    if not deleted:
        try:
            where_sql = f" WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
            raw_args = [_turso_val_to_py(a) for a in (args or [])]
            _, d1_c = _get_d1_protection_info()
            rows = d1_c.execute(f"SELECT * FROM \"users\"{where_sql};", raw_args, essential=True) if d1_c else []
            if rows:
                for row in rows:
                    deleted.append(row)
                    _add_deleted_tombstone(row)
        except Exception:
            pass

    if not deleted:
        arg_vals = [_extract_arg_val(a) for a in (args or [])]
        fallback_u = {}
        for idx, w in enumerate(where_clauses or []):
            val = arg_vals[idx] if idx < len(arg_vals) else None
            if '"discord_id" = ?' in w and val:
                fallback_u["discord_id"] = str(val)
            elif '"app_id" = ?' in w and val:
                fallback_u["app_id"] = val
            elif '"id" = ?' in w and val:
                fallback_u["id"] = val
        if fallback_u:
            deleted.append(fallback_u)
            _add_deleted_tombstone(fallback_u)

    if deleted and len(remaining) != len(data):
        try:
            with open(u_file, "w", encoding="utf-8") as f:
                json.dump(remaining, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"[TURSO LOCAL DB] Error updating users_backup.json: {e}", flush=True)

    return deleted

def _local_insert_user(payload_data):
    if not payload_data: return
    u_file = _find_file("users_backup.json")
    data = []
    if os.path.exists(u_file):
        try:
            with open(u_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = []
    items = payload_data if isinstance(payload_data, list) else [payload_data]
    for item in items:
        exists = False
        for u in data:
            if item.get("discord_id") and str(u.get("discord_id")) == str(item.get("discord_id")):
                exists = True; break
            if item.get("app_id") and str(u.get("app_id")) == str(item.get("app_id")):
                exists = True; break
        if not exists:
            data.append(dict(item))
    try:
        with open(u_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception:
        pass

# ── LOKÁLNÍ PERZISTENCE A SLUČOVÁNÍ NASTAVENÍ (SETTINGS) ──
_D1_SETTINGS_CACHE = {}
_D1_SETTINGS_CACHE_TS = 0.0

def _local_upsert_setting(setting_key: str, setting_value: str):
    """
    Uloží nastavení do Cloudflare D1, SQLite tabulky settings_local i souboru settings_backup.json.
    Zajišťuje okamžité a trvalé uchování i při překročení limitů / výpadku Turso (přežije Koyeb redeploy).
    """
    if not setting_key:
        return
    setting_key = str(setting_key).strip()
    setting_value = str(setting_value) if setting_value is not None else ""

    global _D1_SETTINGS_CACHE, _D1_SETTINGS_CACHE_TS
    _D1_SETTINGS_CACHE[setting_key] = setting_value
    _D1_SETTINGS_CACHE_TS = time.time()

    # 1. Cloudflare D1 (hlavní cloudová perzistence)
    try:
        from cloudflare_d1 import get_d1_client
        get_d1_client().execute(
            "INSERT INTO settings (setting_key, setting_value) VALUES (?, ?) ON CONFLICT(setting_key) DO UPDATE SET setting_value = excluded.setting_value;",
            [setting_key, setting_value]
        )
    except Exception as e_d1:
        print(f"[TURSO D1 DB] Error updating settings in D1: {e_d1}", flush=True)

    # 2. Lokální SQLite
    db_path = _find_file("datacore_local.db")
    if db_path:
        try:
            con = sqlite3.connect(db_path, timeout=5)
            cur = con.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS settings_local (
                    setting_key TEXT PRIMARY KEY,
                    setting_value TEXT
                )
            """)
            cur.execute("""
                INSERT OR REPLACE INTO settings_local (setting_key, setting_value)
                VALUES (?, ?)
            """, (setting_key, setting_value))
            con.commit()
            con.close()
        except Exception as e:
            print(f"[TURSO LOCAL DB] Error updating settings_local SQLite: {e}", flush=True)

    # 3. JSON záloha settings_backup.json
    s_file = _find_file("settings_backup.json")
    if not s_file:
        s_file = os.path.join(os.path.dirname(__file__), "settings_backup.json")
    settings_dict = {}
    if os.path.exists(s_file):
        try:
            with open(s_file, "r", encoding="utf-8") as f:
                settings_dict = json.load(f)
                if not isinstance(settings_dict, dict):
                    settings_dict = {}
        except Exception:
            settings_dict = {}

    settings_dict[setting_key] = setting_value
    try:
        with open(s_file, "w", encoding="utf-8") as f:
            json.dump(settings_dict, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[TURSO LOCAL DB] Error saving settings_backup.json: {e}", flush=True)

    invalidate_query_cache("settings")

def _get_local_settings_dict() -> dict:
    """Vrátí sloučený slovník všech lokálně známých nastavení (Cloudflare D1 + SQLite + JSON)."""
    global _D1_SETTINGS_CACHE, _D1_SETTINGS_CACHE_TS
    settings_map = {}

    # 1. Cloudflare D1
    now = time.time()
    if now - _D1_SETTINGS_CACHE_TS > 10:
        try:
            from cloudflare_d1 import get_d1_client
            d1_rows = get_d1_client().execute("SELECT setting_key, setting_value FROM settings;")
            if d1_rows:
                _D1_SETTINGS_CACHE = {str(r.get("setting_key")).strip(): str(r.get("setting_value", "")) for r in d1_rows if r.get("setting_key")}
                _D1_SETTINGS_CACHE_TS = now
        except Exception:
            pass
    if _D1_SETTINGS_CACHE:
        settings_map.update(_D1_SETTINGS_CACHE)

    s_file = _find_file("settings_backup.json")
    if s_file and os.path.exists(s_file):
        try:
            with open(s_file, "r", encoding="utf-8") as f:
                d = json.load(f)
                if isinstance(d, dict):
                    settings_map.update(d)
        except Exception:
            pass

    db_path = _find_file("datacore_local.db")
    if db_path and os.path.exists(db_path):
        try:
            con = sqlite3.connect(db_path, timeout=5)
            cur = con.cursor()
            cur.execute("SELECT setting_key, setting_value FROM settings_local")
            for k, v in cur.fetchall():
                if k:
                    settings_map[str(k).strip()] = str(v)
            con.close()
        except Exception:
            pass

    return settings_map

def _local_insert_settings(payload_data):
    if not payload_data: return
    items = payload_data if isinstance(payload_data, list) else [payload_data]
    for it in items:
        if isinstance(it, dict) and "setting_key" in it:
            _local_upsert_setting(it["setting_key"], it.get("setting_value", ""))

def _local_update_settings(where_clauses, args, payload_data):
    target_key = None
    if where_clauses and args:
        arg_vals = [_extract_arg_val(a) for a in args]
        for idx, w in enumerate(where_clauses):
            val = arg_vals[idx] if idx < len(arg_vals) else None
            if '"setting_key" = ?' in w or 'setting_key = ?' in w:
                target_key = str(val).strip() if val is not None else None
                break

    val = payload_data.get("setting_value") if isinstance(payload_data, dict) else None
    if target_key and val is not None:
        _local_upsert_setting(target_key, val)
        return [{"setting_key": target_key, "setting_value": str(val)}]
    elif isinstance(payload_data, dict) and "setting_key" in payload_data and val is not None:
        _local_upsert_setting(payload_data["setting_key"], val)
        return [payload_data]
    return [payload_data] if isinstance(payload_data, dict) else payload_data

def _merge_settings_with_local(res_rows, where_clauses=None, args=None):
    """
    Sloučí řádky vrácené z Turso s lokálními nastaveními.
    Lokální nastavení mají vždy přednost při výpadku zápisů na cloudu.
    """
    local_map = _get_local_settings_dict()
    if not local_map:
        return res_rows or []

    target_key = None
    if where_clauses and args:
        arg_vals = [_extract_arg_val(a) for a in args]
        for idx, w in enumerate(where_clauses):
            val = arg_vals[idx] if idx < len(arg_vals) else None
            if '"setting_key" = ?' in w or 'setting_key = ?' in w:
                target_key = str(val).strip() if val is not None else None
                break

    if target_key:
        if target_key in local_map:
            loc_val = local_map[target_key]
            if res_rows:
                out = []
                for r in res_rows:
                    item = dict(r)
                    item["setting_value"] = loc_val
                    out.append(item)
                return out
            else:
                return [{"setting_key": target_key, "setting_value": loc_val}]
        return res_rows or []

    seen_keys = set()
    merged = []
    for r in (res_rows or []):
        item = dict(r)
        k = str(item.get("setting_key", "")).strip()
        if k in local_map:
            item["setting_value"] = local_map[k]
        if k:
            seen_keys.add(k)
        merged.append(item)

    for k, v in local_map.items():
        if k not in seen_keys:
            merged.append({"setting_key": k, "setting_value": v})

    return merged

# ── LOKÁLNÍ PERZISTENCE A SLUČOVÁNÍ SOFTWARE_VERSIONS ──
def _local_upsert_software_version(action, payload_data, where_clauses=None, args=None):
    v_file = _find_file("versions_backup.json")
    if not v_file:
        v_file = os.path.join(os.path.dirname(__file__), "versions_backup.json")
    
    versions = []
    if os.path.exists(v_file):
        try:
            with open(v_file, "r", encoding="utf-8") as f:
                versions = json.load(f)
                if not isinstance(versions, list):
                    versions = []
        except Exception:
            versions = []

    items = payload_data if isinstance(payload_data, list) else [payload_data]

    if action in ("add", "insert", "upsert"):
        for item in items:
            if not isinstance(item, dict): continue
            item_copy = dict(item)
            item_vdb = str(item_copy.get("db_version") or "").strip().lower()
            item_vnm = str(item_copy.get("version_name") or "").strip().lower()
            if not item_vdb and not item_vnm:
                continue
            existing_idx = None
            for idx, v in enumerate(versions):
                if item_copy.get("id") and str(v.get("id")) == str(item_copy.get("id")):
                    existing_idx = idx
                    break
                v_db = str(v.get("db_version") or "").strip().lower()
                v_nm = str(v.get("version_name") or "").strip().lower()
                if (item_vdb and v_db == item_vdb) or (item_vnm and v_nm == item_vnm):
                    existing_idx = idx
                    break
            if existing_idx is not None:
                versions[existing_idx].update(item_copy)
            else:
                if not item_copy.get("id"):
                    existing_ids = [int(v.get("id", 0)) for v in versions if str(v.get("id", "")).isdigit()]
                    item_copy["id"] = max(existing_ids, default=0) + 1
                versions.append(item_copy)

    elif action == "edit":
        target_id = None
        target_vname = None
        if where_clauses and args:
            arg_vals = [_extract_arg_val(a) for a in args]
            for idx, w in enumerate(where_clauses):
                val = arg_vals[idx] if idx < len(arg_vals) else None
                if '"id" = ?' in w or 'id = ?' in w:
                    target_id = str(val).strip() if val is not None else None
                elif '"db_version" = ?' in w or 'db_version = ?' in w:
                    target_vname = str(val).strip() if val is not None else None

        updated_any = False
        patch_dict = items[0] if (items and isinstance(items[0], dict)) else {}
        for v in versions:
            match = False
            if target_id and str(v.get("id")) == str(target_id):
                match = True
            elif target_vname and str(v.get("db_version") or "").strip().lower() == str(target_vname).strip().lower():
                match = True
            if match:
                v.update(patch_dict)
                updated_any = True
                break

        if not updated_any and (target_id or target_vname):
            if patch_dict.get("version_name") or patch_dict.get("db_version") or target_vname:
                new_item = dict(patch_dict)
                if target_id:
                    new_item["id"] = int(target_id) if target_id.isdigit() else target_id
                if target_vname and not new_item.get("db_version"):
                    new_item["db_version"] = target_vname
                versions.append(new_item)

    try:
        with open(v_file, "w", encoding="utf-8") as f:
            json.dump(versions, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[TURSO LOCAL DB] Error saving versions_backup.json: {e}", flush=True)

    invalidate_query_cache("software_versions")
    return items

def _merge_versions_with_backup(res_rows, where_clauses=None, args=None, order_by=None, limit_val=None):
    v_file = _find_file("versions_backup.json")
    backup_versions = []
    if v_file and os.path.exists(v_file):
        try:
            with open(v_file, "r", encoding="utf-8") as f:
                backup_versions = json.load(f)
                if not isinstance(backup_versions, list):
                    backup_versions = []
        except Exception:
            backup_versions = []

    def _norm_k(val):
        return str(val or "").strip().lower()

    # Načtení verzí z Cloudflare D1
    try:
        from cloudflare_d1 import get_d1_client
        d1_v = get_d1_client().execute("SELECT * FROM software_versions ORDER BY id DESC;")
        if d1_v:
            existing_d1_ids = {str(b.get("id")) for b in backup_versions if b.get("id")}
            for dv in d1_v:
                if str(dv.get("id")) not in existing_d1_ids:
                    backup_versions.append(dv)
                    existing_d1_ids.add(str(dv.get("id")))
    except Exception:
        pass

    if not backup_versions:
        # Deduplikace řádků přímo z DB (ochrana proti duplicitám z Turso)
        merged_raw = []
        seen_keys = set()
        for r in (res_rows or []):
            k = (_norm_k(r.get("db_version")), _norm_k(r.get("version_name")))
            if k != ("", "") and k in seen_keys:
                continue
            seen_keys.add(k)
            merged_raw.append(r)
        return merged_raw

    backup_by_dbver = {_norm_k(v.get("db_version")): v for v in backup_versions if v.get("db_version")}
    backup_by_vname = {_norm_k(v.get("version_name")): v for v in backup_versions if v.get("version_name")}

    merged = []
    seen_dbvers = set()
    seen_ids = set()

    for r in (res_rows or []):
        item = dict(r)
        r_id = item.get("id")
        vdb = _norm_k(item.get("db_version"))
        vname = _norm_k(item.get("version_name"))

        if r_id is not None and str(r_id) in seen_ids:
            continue
        # Pokud už jsme verzi se stejným db_version viděli, přeskočíme duplikát
        if (vdb and vdb in seen_dbvers):
            continue

        backup_item = backup_by_dbver.get(vdb) or backup_by_vname.get(vname)
        if backup_item and not (res_rows):
            db_id = item.get("id")
            item.update(backup_item)
            if db_id is not None:
                item["id"] = db_id

        if r_id is not None:
            seen_ids.add(str(r_id))
        if vdb:
            seen_dbvers.add(vdb)
        merged.append(item)

    for bv in backup_versions:
        b_id = bv.get("id")
        b_db = _norm_k(bv.get("db_version"))
        b_vn = _norm_k(bv.get("version_name"))

        if not b_db and not b_vn:
            continue
        if b_id is not None and str(b_id) in seen_ids:
            continue
        if b_db and b_db in seen_dbvers:
            continue

        merged.append(dict(bv))
        if b_id is not None:
            seen_ids.add(str(b_id))
        if b_db:
            seen_dbvers.add(b_db)

    return merged

# ── LOKÁLNÍ PERZISTENCE A SLUČOVÁNÍ PRO TABULKU: app_sessions ──
_SESSIONS_BACKUP_FILE = os.path.join(_BASE_DIR, "app_sessions_backup.json")
_SESSIONS_LOCK = threading.RLock()

def _local_upsert_app_session(payload_data):
    if not payload_data:
        return
    items = payload_data if isinstance(payload_data, list) else [payload_data]
    with _SESSIONS_LOCK:
        sessions = []
        if os.path.exists(_SESSIONS_BACKUP_FILE):
            try:
                with open(_SESSIONS_BACKUP_FILE, "r", encoding="utf-8") as f:
                    sessions = json.load(f)
                    if not isinstance(sessions, list):
                        sessions = []
            except Exception:
                sessions = []

        existing_by_sid = {str(s.get("session_id")): idx for idx, s in enumerate(sessions) if s.get("session_id")}
        existing_ids = [int(s.get("id", 0)) for s in sessions if str(s.get("id", "")).isdigit()]
        max_id = max(existing_ids, default=0)

        for it in items:
            if not isinstance(it, dict):
                continue
            item_copy = dict(it)
            sid = str(item_copy.get("session_id") or "")
            if sid and sid in existing_by_sid:
                idx = existing_by_sid[sid]
                sessions[idx].update(item_copy)
            else:
                if not item_copy.get("id"):
                    max_id += 1
                    item_copy["id"] = max_id
                sessions.insert(0, item_copy)
                if sid:
                    existing_by_sid[sid] = 0

        if len(sessions) > 1000:
            sessions = sessions[:1000]

        try:
            with open(_SESSIONS_BACKUP_FILE, "w", encoding="utf-8") as f:
                json.dump(sessions, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"[TURSO LOCAL DB] Error saving app_sessions_backup.json: {e}", flush=True)

        # Cloudflare D1 perzistence relací
        try:
            from cloudflare_d1 import get_d1_client
            d1 = get_d1_client()
            for it in items:
                if isinstance(it, dict) and it.get("session_id"):
                    d1.execute("""
                        INSERT INTO app_sessions (session_id, discord_id, start_time, end_time, version, nick, role, ip, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(session_id) DO UPDATE SET end_time = excluded.end_time;
                    """, [
                        str(it.get("session_id")), str(it.get("discord_id") or ""), str(it.get("start_time") or ""),
                        str(it.get("end_time") or ""), str(it.get("version") or ""), str(it.get("nick") or ""),
                        str(it.get("role") or ""), str(it.get("ip") or ""), str(it.get("created_at") or "")
                    ])
        except Exception as e_d1_sess:
            print(f"[TURSO D1 DB] Error upserting session in D1: {e_d1_sess}", flush=True)

        invalidate_query_cache("app_sessions")
        return items

def _local_update_app_session(where_clauses, args, payload_data):
    if not payload_data:
        return []
    target_sid = None
    target_id = None
    if where_clauses and args:
        arg_vals = [_extract_arg_val(a) for a in args]
        for idx, w in enumerate(where_clauses):
            val = arg_vals[idx] if idx < len(arg_vals) else None
            if '"session_id" = ?' in w or 'session_id = ?' in w:
                target_sid = str(val).strip() if val is not None else None
            elif '"id" = ?' in w or 'id = ?' in w:
                target_id = str(val).strip() if val is not None else None

    with _SESSIONS_LOCK:
        sessions = []
        if os.path.exists(_SESSIONS_BACKUP_FILE):
            try:
                with open(_SESSIONS_BACKUP_FILE, "r", encoding="utf-8") as f:
                    sessions = json.load(f)
                    if not isinstance(sessions, list):
                        sessions = []
            except Exception:
                sessions = []

        updated_items = []
        for s in sessions:
            match = False
            if target_sid and str(s.get("session_id")) == str(target_sid):
                match = True
            elif target_id and str(s.get("id")) == str(target_id):
                match = True
            if match:
                s.update(payload_data)
                updated_items.append(s)

        if not updated_items and target_sid:
            new_item = dict(payload_data)
            new_item["session_id"] = target_sid
            existing_ids = [int(s.get("id", 0)) for s in sessions if str(s.get("id", "")).isdigit()]
            new_item["id"] = max(existing_ids, default=0) + 1
            sessions.insert(0, new_item)
            updated_items.append(new_item)

        try:
            with open(_SESSIONS_BACKUP_FILE, "w", encoding="utf-8") as f:
                json.dump(sessions, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"[TURSO LOCAL DB] Error updating app_sessions_backup.json: {e}", flush=True)

        # Cloudflare D1 aktualizace relace
        try:
            from cloudflare_d1 import get_d1_client
            d1 = get_d1_client()
            if target_sid and "end_time" in payload_data:
                d1.execute("UPDATE app_sessions SET end_time = ? WHERE session_id = ?;", [str(payload_data["end_time"]), str(target_sid)])
        except Exception as e_d1_usess:
            print(f"[TURSO D1 DB] Error updating session in D1: {e_d1_usess}", flush=True)

        invalidate_query_cache("app_sessions")
        return updated_items

def _merge_app_sessions_with_backup(res_rows, where_clauses=None, args=None, order_by=None, limit_val=None):
    backup_sessions = []
    if os.path.exists(_SESSIONS_BACKUP_FILE):
        try:
            with open(_SESSIONS_BACKUP_FILE, "r", encoding="utf-8") as f:
                backup_sessions = json.load(f)
                if not isinstance(backup_sessions, list):
                    backup_sessions = []
        except Exception:
            backup_sessions = []

    # Načtení relací z Cloudflare D1
    try:
        from cloudflare_d1 import get_d1_client
        d1_s = get_d1_client().execute("SELECT * FROM app_sessions ORDER BY id DESC LIMIT 500;")
        if d1_s:
            existing_sids = {str(b.get("session_id")) for b in backup_sessions if b.get("session_id")}
            for ds in d1_s:
                sid = str(ds.get("session_id") or "")
                if sid and sid not in existing_sids:
                    backup_sessions.append(ds)
                    existing_sids.add(sid)
    except Exception:
        pass

    if not backup_sessions:
        return res_rows or []

    backup_by_sid = {str(s.get("session_id")): s for s in backup_sessions if s.get("session_id")}
    backup_by_id = {str(s.get("id")): s for s in backup_sessions if s.get("id")}

    merged = []
    seen_sids = set()
    seen_ids = set()

    for r in (res_rows or []):
        item = dict(r)
        sid = str(item.get("session_id") or "")
        rid = str(item.get("id") or "")

        backup_item = backup_by_sid.get(sid) or backup_by_id.get(rid)
        if backup_item:
            if backup_item.get("end_time"):
                item["end_time"] = backup_item["end_time"]
            item.update(backup_item)

        if sid:
            seen_sids.add(sid)
        if rid:
            seen_ids.add(rid)
        merged.append(item)

    for bs in backup_sessions:
        b_sid = str(bs.get("session_id") or "")
        b_id = str(bs.get("id") or "")
        if b_sid and b_sid in seen_sids:
            continue
        if b_id and b_id in seen_ids:
            continue
        merged.append(dict(bs))
        if b_sid:
            seen_sids.add(b_sid)
        if b_id:
            seen_ids.add(b_id)

    def _parse_time_sort(item):
        st = item.get("start_time") or ""
        try:
            fmt = "%d.%m.%Y %H:%M:%S" if st.count(':') == 2 else "%d.%m.%Y %H:%M"
            return datetime.strptime(st, fmt)
        except Exception:
            try:
                return datetime.fromisoformat(st)
            except Exception:
                return datetime.min

    merged.sort(key=_parse_time_sort, reverse=True)
    if limit_val and isinstance(limit_val, int) and limit_val > 0:
        merged = merged[:limit_val]
    return merged

def _resolve_local_fallback(table_name, columns="*", where_clauses=None, args=None, order_by=None, limit_val=None):
    """
    Bezpečný a robustní lokální fallback pro případ výpadku / vyčerpání Turso.
    Poskytuje přesná data z JSON záloh a lokální SQLite, takže aplikace funguje dál.
    """
    where_clauses = where_clauses or []
    args = args or []

    # ── TABULKA: users ──
    if table_name == "users":
        return _merge_users_with_backup([], where_clauses, args, order_by, limit_val, columns)

    # ── TABULKA: app_sessions ──
    if table_name == "app_sessions":
        return _merge_app_sessions_with_backup([], where_clauses, args, order_by, limit_val)

    # ── TABULKA: settings ──
    if table_name == "settings":
        local_map = _get_local_settings_dict()
        target_key = None
        for w, a in zip(where_clauses, args):
            val = a.get("value") if isinstance(a, dict) else a
            if '"setting_key" = ?' in w or 'setting_key = ?' in w:
                target_key = str(val or "")
                break

        val = local_map.get(target_key) if target_key else None

        # Fallback na spz_settings.json pokud jde o spz_metadata
        if val is None and target_key == "spz_metadata":
            spz_f = _find_file("spz_settings.json")
            if spz_f:
                try:
                    with open(spz_f, "r", encoding="utf-8") as f:
                        d = json.load(f)
                        if "spz_metadata" in d:
                            val = json.dumps(d["spz_metadata"], ensure_ascii=False)
                except Exception:
                    pass


        if target_key:
            if val is not None:
                return [{"setting_key": target_key, "setting_value": val}]
            return []

        # Pokud dotaz neomezoval konkrétní klíč (např. SELECT * FROM settings)
        res = []
        for k, v in local_map.items():
            res.append({"setting_key": k, "setting_value": v})
        return res

    # ── TABULKA: supporters ──
    if table_name == "supporters":
        s_file = _find_file("supporters_backup.json")
        if s_file:
            try:
                with open(s_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return []

    # ── TABULKA: depot_zones ──
    if table_name == "depot_zones":
        dz_file = _find_file("depot_zones_backup.json")
        data = []
        if dz_file and os.path.exists(dz_file):
            try:
                with open(dz_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = []
        if not data:
            try:
                from local_db import local_get_depot_zones
                data = local_get_depot_zones()
            except Exception:
                data = []
        return data

    # ── TABULKA: depot_history ──
    if table_name == "depot_history":
        db_path = _find_file("datacore_local.db")
        if db_path:
            try:
                con = sqlite3.connect(db_path, timeout=5)
                cur = con.cursor()
                limit_clause = f"LIMIT {int(limit_val)}" if limit_val else "LIMIT 500"
                where_sql = ["spz != 'BACKUP'"]
                query_args = []
                for w, a in zip(where_clauses, args):
                    val = a.get("value") if isinstance(a, dict) else a
                    if '"depot_name" = ?' in w:
                        where_sql.append("depot_name = ?")
                        query_args.append(str(val))
                    elif '"spz" = ?' in w:
                        where_sql.append("spz = ?")
                        query_args.append(str(val))
                    elif '"bus_id" = ?' in w:
                        where_sql.append("bus_id = ?")
                        query_args.append(str(val))
                    elif '"left_at" IS NULL' in w or 'is null' in w.lower():
                        where_sql.append("left_at IS NULL")
                    elif '"spz" LIKE ?' in w:
                        where_sql.append("spz LIKE ?")
                        query_args.append(str(val))
                where_str = " WHERE " + " AND ".join(where_sql)
                order_clause = f"ORDER BY {order_by}" if order_by else "ORDER BY arrived_at DESC"
                cur.execute(f"SELECT id, depot_name, bus_id, spz, arrived_at, left_at FROM depot_history_local {where_str} {order_clause} {limit_clause}", query_args)
                rows = []
                for r in cur.fetchall():
                    rows.append({
                        "id": r[0], "depot_name": r[1], "bus_id": r[2], "spz": r[3],
                        "arrived_at": r[4], "left_at": r[5]
                    })
                con.close()
                if rows:
                    return rows
            except Exception:
                pass
        return []

    # ── TABULKA: spz_cache ──
    if table_name == "spz_cache":
        db_path = _find_file("datacore_local.db")
        if db_path:
            try:
                con = sqlite3.connect(db_path, timeout=5)
                cur = con.cursor()
                cur.execute("SELECT bus_id, spz, linka, lat, lng, spz_verified, admin_verified, is_locked_by_admin, trip_id, status_text FROM spz_cache_local")
                cols = [c[0] for c in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
                con.close()
                if rows:
                    return rows
            except Exception:
                pass
        b_file = _find_file("spz_cache_backup.json")
        if b_file:
            try:
                with open(b_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return []

    # ── TABULKA: software_versions ──
    if table_name == "software_versions":
        v_file = _find_file("versions_backup.json")
        v_list = []
        if v_file:
            try:
                with open(v_file, "r", encoding="utf-8") as f:
                    v_data = json.load(f)
                    if isinstance(v_data, list) and v_data:
                        v_list = v_data
            except Exception:
                pass
        if not v_list:
            v_list = [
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
                    "target_role": "User",
                    "is_active": 1,
                    "eol_date": "",
                    "show_in_launcher": 1,
                    "can_download": 1,
                    "can_launch": 1
                }
            ]

        if not where_clauses:
            return v_list

        filtered = []
        for v in v_list:
            match = True
            for w, a in zip(where_clauses, args):
                val = a.get("value")
                val_str = str(val) if val is not None else ""
                if '"db_version" = ?' in w and str(v.get("db_version", "")).lower() != val_str.lower():
                    match = False; break
                elif '"version_name" = ?' in w and str(v.get("version_name", "")).lower() != val_str.lower():
                    match = False; break
                elif '"target_role" = ?' in w and str(v.get("target_role", "")).lower() != val_str.lower():
                    match = False; break
                elif '"is_active" = ?' in w:
                    is_act = 1 if v.get("is_active") else 0
                    if str(is_act) != val_str:
                        match = False; break
                elif '"id" = ?' in w and str(v.get("id")) != val_str:
                    match = False; break
            if match:
                filtered.append(v)
        return filtered

    return []


# ═══════════════════════════════════════════════════════════════════════════════
# TURSO CLIENT & QUERY BUILDER
# ═══════════════════════════════════════════════════════════════════════════════
class TursoResponse:
    def __init__(self, data=None, count=0, error=None):
        self.data = data if data is not None else []
        self.count = count
        self.error = error

    def __repr__(self):
        return f"<TursoResponse count={self.count} rows={len(self.data)} error={self.error}>"

def _py_to_turso_arg(v):
    if v is None:
        return {"type": "null"}
    elif isinstance(v, bool):
        return {"type": "integer", "value": "1" if v else "0"}
    elif isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    elif isinstance(v, float):
        return {"type": "float", "value": v}
    elif isinstance(v, (list, dict)):
        return {"type": "text", "value": json.dumps(v, ensure_ascii=False)}
    else:
        return {"type": "text", "value": str(v)}

def _turso_val_to_py(val_dict):
    if not isinstance(val_dict, dict):
        return val_dict
    t = val_dict.get("type")
    v = val_dict.get("value")
    if t == "null":
        return None
    elif t == "integer":
        return int(v)
    elif t == "float":
        return float(v)
    elif t == "text":
        return str(v)
    return v

class TursoQueryBuilder:
    def __init__(self, client, table_name):
        self.client = client
        self.table_name = table_name
        self.action = "SELECT"
        self.columns = "*"
        self.where_clauses = []
        self.args = []
        self.order_by = []
        self.limit_val = None
        self.offset_val = None
        self.payload_data = None
        self.on_conflict = None

    def select(self, columns="*"):
        self.action = "SELECT"
        self.columns = columns
        return self

    def insert(self, data):
        self.action = "INSERT"
        self.payload_data = data
        return self

    def upsert(self, data, on_conflict=None):
        self.action = "UPSERT"
        self.payload_data = data
        self.on_conflict = on_conflict
        return self

    def update(self, data):
        self.action = "UPDATE"
        self.payload_data = data
        return self

    def delete(self):
        self.action = "DELETE"
        return self

    def eq(self, col, val):
        self.where_clauses.append(f'"{col}" = ?')
        self.args.append(_py_to_turso_arg(val))
        return self

    def neq(self, col, val):
        self.where_clauses.append(f'"{col}" != ?')
        self.args.append(_py_to_turso_arg(val))
        return self

    def gt(self, col, val):
        self.where_clauses.append(f'"{col}" > ?')
        self.args.append(_py_to_turso_arg(val))
        return self

    def gte(self, col, val):
        self.where_clauses.append(f'"{col}" >= ?')
        self.args.append(_py_to_turso_arg(val))
        return self

    def lt(self, col, val):
        self.where_clauses.append(f'"{col}" < ?')
        self.args.append(_py_to_turso_arg(val))
        return self

    def lte(self, col, val):
        self.where_clauses.append(f'"{col}" <= ?')
        self.args.append(_py_to_turso_arg(val))
        return self

    def like(self, col, pattern):
        self.where_clauses.append(f'"{col}" LIKE ?')
        self.args.append(_py_to_turso_arg(pattern))
        return self

    def ilike(self, col, pattern):
        self.where_clauses.append(f'LOWER("{col}") LIKE LOWER(?)')
        self.args.append(_py_to_turso_arg(pattern))
        return self

    def is_(self, col, val):
        if val is None or val == "null":
            self.where_clauses.append(f'"{col}" IS NULL')
        else:
            self.where_clauses.append(f'"{col}" = ?')
            self.args.append(_py_to_turso_arg(val))
        return self

    def in_(self, col, values):
        if not values:
            self.where_clauses.append("1=0")
            return self
        placeholders = ", ".join(["?" for _ in values])
        self.where_clauses.append(f'"{col}" IN ({placeholders})')
        for v in values:
            self.args.append(_py_to_turso_arg(v))
        return self

    def or_(self, cond_str):
        sub_clauses = []
        parts = cond_str.split(",")
        for p in parts:
            p = p.strip()
            if ".eq." in p:
                c, val = p.split(".eq.", 1)
                sub_clauses.append(f'"{c}" = ?')
                self.args.append(_py_to_turso_arg(val))
            elif ".neq." in p:
                c, val = p.split(".neq.", 1)
                sub_clauses.append(f'"{c}" != ?')
                self.args.append(_py_to_turso_arg(val))
            elif ".like." in p:
                c, val = p.split(".like.", 1)
                sub_clauses.append(f'"{c}" LIKE ?')
                self.args.append(_py_to_turso_arg(val))
            elif ".is." in p:
                c, val = p.split(".is.", 1)
                if val == "null":
                    sub_clauses.append(f'"{c}" IS NULL')
                else:
                    sub_clauses.append(f'"{c}" = ?')
                    self.args.append(_py_to_turso_arg(val))
        if sub_clauses:
            self.where_clauses.append(f"({' OR '.join(sub_clauses)})")
        return self

    def order(self, col, desc=False):
        direction = "DESC" if desc else "ASC"
        self.order_by.append(f'"{col}" {direction}')
        return self

    def limit(self, count):
        self.limit_val = count
        return self

    def offset(self, start):
        self.offset_val = start
        return self

    def _execute_d1(self, where_sql, order_sql, limit_sql, offset_sql):
        from cloudflare_d1 import get_d1_client, is_essential_d1_table
        d1 = get_d1_client()
        tier = d1.budget.get_protection_tier()
        is_ess = is_essential_d1_table(self.table_name)
        raw_args = [_turso_val_to_py(a) for a in (self.args or [])]

        if self.action == "SELECT":
            cols = self.columns
            if cols != "*":
                clean_cols = ", ".join([f'"{c.strip()}"' for c in cols.split(",") if c.strip()])
                sql = f'SELECT {clean_cols} FROM "{self.table_name}"{where_sql}{order_sql}{limit_sql}{offset_sql};'
            else:
                sql = f'SELECT * FROM "{self.table_name}"{where_sql}{order_sql}{limit_sql}{offset_sql};'

            arg_tup = tuple((a.get("type"), str(a.get("value"))) for a in self.args)
            cache_key = (self.table_name, sql, arg_tup)
            cached_res = get_query_cache(cache_key)
            if cached_res is not None:
                return TursoResponse(data=cached_res, count=len(cached_res))

            # Tier 2 nouzový režim: nekritické čtení nepouštíme na D1
            if (tier >= 2 and not is_ess) or not d1.budget.can_read(essential=is_ess):
                fallback_data = _resolve_local_fallback(
                    self.table_name, cols, self.where_clauses, self.args, self.order_by, self.limit_val
                )
                set_query_cache(cache_key, fallback_data, self.table_name)
                return TursoResponse(data=fallback_data, count=len(fallback_data))

            rows = d1.execute(sql, raw_args, essential=is_ess)
            if self.table_name == "users":
                rows = _merge_users_with_backup(
                    rows, self.where_clauses, self.args, self.order_by, self.limit_val, cols
                )
            elif self.table_name == "settings":
                rows = _merge_settings_with_local(
                    rows, self.where_clauses, self.args
                )
            elif self.table_name == "software_versions":
                rows = _merge_versions_with_backup(
                    rows, self.where_clauses, self.args, self.order_by, self.limit_val
                )
            elif self.table_name == "app_sessions":
                rows = _merge_app_sessions_with_backup(
                    rows, self.where_clauses, self.args, self.order_by, self.limit_val
                )
            set_query_cache(cache_key, rows, self.table_name)
            return TursoResponse(data=rows, count=len(rows))

        invalidate_query_cache(self.table_name)

        if self.action in ("INSERT", "UPSERT"):
            if self.table_name == "users":
                _local_insert_user(self.payload_data)
            elif self.table_name == "settings":
                _local_insert_settings(self.payload_data)
            elif self.table_name == "software_versions":
                _local_upsert_software_version("add" if self.action == "INSERT" else "upsert", self.payload_data)
            elif self.table_name == "app_sessions":
                _local_upsert_app_session(self.payload_data)

            ret_data = self.payload_data if isinstance(self.payload_data, list) else [self.payload_data]
            if not ret_data or (self.payload_data == [] and isinstance(self.payload_data, list)):
                return TursoResponse(data=[])

            if (tier >= 1 and self.table_name in _D1_ANALYTICS_TABLES) or (tier >= 2 and not is_ess):
                return TursoResponse(data=ret_data, count=len(ret_data))

            verb = "INSERT INTO" if self.action == "INSERT" else "INSERT OR REPLACE INTO"
            if isinstance(self.payload_data, list):
                cols = list(self.payload_data[0].keys())
                col_str = ", ".join([f'"{c}"' for c in cols])
                row_ph = "(" + ", ".join(["?" for _ in cols]) + ")"
                batch_size = max(1, 80 // max(1, len(cols)))
                for i in range(0, len(self.payload_data), batch_size):
                    batch = self.payload_data[i:i + batch_size]
                    vals_sql = ", ".join([row_ph for _ in batch])
                    sql = f'{verb} "{self.table_name}" ({col_str}) VALUES {vals_sql};'
                    b_args = [_py_to_d1_param(item.get(c)) for item in batch for c in cols]
                    d1.execute(sql, b_args, essential=is_ess)
                return TursoResponse(data=self.payload_data, count=len(self.payload_data))
            else:
                cols = list(self.payload_data.keys())
                col_str = ", ".join([f'"{c}"' for c in cols])
                placeholders = ", ".join(["?" for _ in cols])
                sql = f'{verb} "{self.table_name}" ({col_str}) VALUES ({placeholders}) RETURNING *;'
                args_d1 = [_py_to_d1_param(self.payload_data.get(c)) for c in cols]
                rows = d1.execute(sql, args_d1, essential=is_ess)
                out = rows if rows else [self.payload_data]
                return TursoResponse(data=out, count=len(out))

        elif self.action == "UPDATE":
            local_updated = []
            if self.table_name == "users":
                local_updated = _local_update_users(self.where_clauses, self.args, self.payload_data)
            elif self.table_name == "settings":
                local_updated = _local_update_settings(self.where_clauses, self.args, self.payload_data)
            elif self.table_name == "software_versions":
                local_updated = _local_upsert_software_version("edit", self.payload_data, self.where_clauses, self.args)
            elif self.table_name == "app_sessions":
                local_updated = _local_update_app_session(self.where_clauses, self.args, self.payload_data)

            ret_data = local_updated if local_updated else [self.payload_data]
            if (tier >= 1 and self.table_name in _D1_ANALYTICS_TABLES) or (tier >= 2 and not is_ess):
                return TursoResponse(data=ret_data, count=len(ret_data))

            set_clauses = [f'"{k}" = ?' for k in self.payload_data.keys()]
            set_args = [_py_to_d1_param(v) for v in self.payload_data.values()]
            sql = f'UPDATE "{self.table_name}" SET {", ".join(set_clauses)}{where_sql};'
            d1.execute(sql, set_args + raw_args, essential=is_ess)
            if self.table_name == "users":
                _clear_user_dirty(self.where_clauses, self.args, list(self.payload_data.keys()))
            return TursoResponse(data=ret_data, count=len(ret_data))

        elif self.action == "DELETE":
            local_deleted = []
            if self.table_name == "users":
                local_deleted = _local_delete_users(self.where_clauses, self.args)

            if (tier >= 1 and self.table_name in _D1_ANALYTICS_TABLES) or (tier >= 2 and not is_ess):
                return TursoResponse(data=local_deleted, count=len(local_deleted))

            sql = f'DELETE FROM "{self.table_name}"{where_sql};'
            d1.execute(sql, raw_args, essential=is_ess)
            return TursoResponse(data=local_deleted, count=len(local_deleted))

        return TursoResponse()

    def execute(self):
        where_sql = f" WHERE {' AND '.join(self.where_clauses)}" if self.where_clauses else ""
        order_sql = f" ORDER BY {', '.join(self.order_by)}" if self.order_by else ""
        limit_sql = f" LIMIT {int(self.limit_val)}" if self.limit_val is not None else ""
        offset_sql = f" OFFSET {int(self.offset_val)}" if self.offset_val is not None else ""

        if self.table_name in _D1_ROUTED_TABLES:
            try:
                return self._execute_d1(where_sql, order_sql, limit_sql, offset_sql)
            except Exception as e_d1_route:
                print(f"[D1 ROUTE ERR] table={self.table_name} action={self.action}: {e_d1_route}", flush=True)
                # Při chybě D1 spadneme u SELECT na lokální fallback
                if self.action == "SELECT":
                    fb = _resolve_local_fallback(
                        self.table_name, self.columns, self.where_clauses, self.args, self.order_by, self.limit_val
                    )
                    return TursoResponse(data=fb, count=len(fb))
                return TursoResponse(error=str(e_d1_route))

        if self.action == "SELECT":
            cols = self.columns
            if cols != "*":
                clean_cols = ", ".join([f'"{c.strip()}"' for c in cols.split(",") if c.strip()])
                sql = f"SELECT {clean_cols} FROM \"{self.table_name}\"{where_sql}{order_sql}{limit_sql}{offset_sql};"
            else:
                sql = f"SELECT * FROM \"{self.table_name}\"{where_sql}{order_sql}{limit_sql}{offset_sql};"

            # 1. Kontrola in-memory cache
            arg_tup = tuple((a.get("type"), str(a.get("value"))) for a in self.args)
            cache_key = (self.table_name, sql, arg_tup)
            cached_res = get_query_cache(cache_key)
            if cached_res is not None:
                return TursoResponse(data=cached_res, count=len(cached_res))

            # 2. Pokud je Turso zablokováno nebo aktivní circuit breaker, použijeme bezpečný lokální fallback
            if is_turso_blocked():
                fallback_data = _resolve_local_fallback(
                    self.table_name, cols, self.where_clauses, self.args, self.order_by, self.limit_val
                )
                set_query_cache(cache_key, fallback_data, self.table_name)
                return TursoResponse(data=fallback_data, count=len(fallback_data))

            # 3. Standardní spuštění přes Turso Pipeline
            res = self.client._execute_single(sql, self.args)

            # 4. Pokud selhalo kvůli překročení kvóty, automaticky aktivujeme štít a přepneme na fallback
            if res.error and is_turso_blocked_error(res.error):
                set_turso_blocked(True, reason=res.error)
                fallback_data = _resolve_local_fallback(
                    self.table_name, cols, self.where_clauses, self.args, self.order_by, self.limit_val
                )
                set_query_cache(cache_key, fallback_data, self.table_name)
                return TursoResponse(data=fallback_data, count=len(fallback_data))

            if not res.error:
                if self.table_name == "users":
                    res.data = _merge_users_with_backup(
                        res.data, self.where_clauses, self.args, self.order_by, self.limit_val, cols
                    )
                    res.count = len(res.data)
                elif self.table_name == "settings":
                    res.data = _merge_settings_with_local(
                        res.data, self.where_clauses, self.args
                    )
                    res.count = len(res.data)
                elif self.table_name == "software_versions":
                    res.data = _merge_versions_with_backup(
                        res.data, self.where_clauses, self.args, self.order_by, self.limit_val
                    )
                    res.count = len(res.data)
                elif self.table_name == "app_sessions":
                    res.data = _merge_app_sessions_with_backup(
                        res.data, self.where_clauses, self.args, self.order_by, self.limit_val
                    )
                    res.count = len(res.data)
                set_query_cache(cache_key, res.data, self.table_name)
            return res

        # ── ZÁPISOVÉ OPERACE (Invalidují cache dané tabulky) ──
        invalidate_query_cache(self.table_name)

        if self.action == "INSERT":
            if self.table_name == "users":
                _local_insert_user(self.payload_data)
            elif self.table_name == "settings":
                _local_insert_settings(self.payload_data)
            elif self.table_name == "software_versions":
                _local_upsert_software_version("add", self.payload_data)
            elif self.table_name == "app_sessions":
                _local_upsert_app_session(self.payload_data)
            if is_turso_write_blocked():
                ret_data = self.payload_data if isinstance(self.payload_data, list) else [self.payload_data]
                return TursoResponse(data=ret_data, count=len(ret_data))

            if isinstance(self.payload_data, list):
                if not self.payload_data:
                    return TursoResponse(data=[])
                cols = list(self.payload_data[0].keys())
                col_str = ", ".join([f'"{c}"' for c in cols])
                placeholders = ", ".join(["?" for _ in cols])
                sql = f"INSERT INTO \"{self.table_name}\" ({col_str}) VALUES ({placeholders});"
                stmts = []
                for item in self.payload_data:
                    args = [_py_to_turso_arg(item.get(c)) for c in cols]
                    stmts.append({"sql": sql, "args": args})
                return self.client._execute_batch(stmts, returning_data=self.payload_data)
            else:
                cols = list(self.payload_data.keys())
                col_str = ", ".join([f'"{c}"' for c in cols])
                placeholders = ", ".join(["?" for _ in cols])
                sql = f"INSERT INTO \"{self.table_name}\" ({col_str}) VALUES ({placeholders}) RETURNING *;"
                args = [_py_to_turso_arg(self.payload_data.get(c)) for c in cols]
                return self.client._execute_single(sql, args, returning_data=[self.payload_data])

        elif self.action == "UPSERT":
            if self.table_name == "users":
                _local_insert_user(self.payload_data)
            elif self.table_name == "settings":
                _local_insert_settings(self.payload_data)
            elif self.table_name == "software_versions":
                _local_upsert_software_version("upsert", self.payload_data)
            elif self.table_name == "app_sessions":
                _local_upsert_app_session(self.payload_data)
            if is_turso_write_blocked():
                ret_data = self.payload_data if isinstance(self.payload_data, list) else [self.payload_data]
                return TursoResponse(data=ret_data, count=len(ret_data))

            if isinstance(self.payload_data, list):
                if not self.payload_data:
                    return TursoResponse(data=[])
                cols = list(self.payload_data[0].keys())
                col_str = ", ".join([f'"{c}"' for c in cols])
                placeholders = ", ".join(["?" for _ in cols])
                sql = f"INSERT OR REPLACE INTO \"{self.table_name}\" ({col_str}) VALUES ({placeholders});"
                stmts = []
                for item in self.payload_data:
                    args = [_py_to_turso_arg(item.get(c)) for c in cols]
                    stmts.append({"sql": sql, "args": args})
                return self.client._execute_batch(stmts, returning_data=self.payload_data)
            else:
                cols = list(self.payload_data.keys())
                col_str = ", ".join([f'"{c}"' for c in cols])
                placeholders = ", ".join(["?" for _ in cols])
                sql = f"INSERT OR REPLACE INTO \"{self.table_name}\" ({col_str}) VALUES ({placeholders}) RETURNING *;"
                args = [_py_to_turso_arg(self.payload_data.get(c)) for c in cols]
                return self.client._execute_single(sql, args, returning_data=[self.payload_data])

        elif self.action == "UPDATE":
            set_clauses = []
            args = []
            for k, v in self.payload_data.items():
                set_clauses.append(f'"{k}" = ?')
                args.append(_py_to_turso_arg(v))
            sql = f"UPDATE \"{self.table_name}\" SET {', '.join(set_clauses)}{where_sql};"
            all_args = args + self.args
            
            local_updated = []
            if self.table_name == "users":
                local_updated = _local_update_users(self.where_clauses, self.args, self.payload_data)
            elif self.table_name == "settings":
                local_updated = _local_update_settings(self.where_clauses, self.args, self.payload_data)
            elif self.table_name == "software_versions":
                local_updated = _local_upsert_software_version("edit", self.payload_data, self.where_clauses, self.args)
            elif self.table_name == "app_sessions":
                local_updated = _local_update_app_session(self.where_clauses, self.args, self.payload_data)

            if is_turso_write_blocked():
                ret_data = local_updated if local_updated else [self.payload_data]
                return TursoResponse(data=ret_data, count=len(ret_data))

            res = self.client._execute_single(sql, all_args, returning_data=local_updated or [self.payload_data])
            if res.error:
                ret_data = local_updated if local_updated else [self.payload_data]
                return TursoResponse(data=ret_data, count=len(ret_data))
            return res

        elif self.action == "DELETE":
            sql = f"DELETE FROM \"{self.table_name}\"{where_sql};"
            
            local_deleted = []
            if self.table_name == "users":
                local_deleted = _local_delete_users(self.where_clauses, self.args)

            if is_turso_write_blocked():
                return TursoResponse(data=local_deleted, count=len(local_deleted))

            res = self.client._execute_single(sql, self.args, returning_data=local_deleted)
            if res.error:
                return TursoResponse(data=local_deleted, count=len(local_deleted))
            if not res.data and local_deleted:
                res.data = local_deleted
                res.count = len(local_deleted)
            return res

        return TursoResponse()

class TursoClient:
    def __init__(self, db_url=None, auth_token=None):
        raw_url = db_url or os.environ.get("TURSO_DATABASE_URL") or os.environ.get("TURSO_URL") or _DEFAULT_TURSO_URL
        if raw_url.startswith("libsql://"):
            raw_url = "https://" + raw_url[9:]
        if not raw_url.endswith("/v2/pipeline"):
            raw_url = raw_url.rstrip("/") + "/v2/pipeline"
        self.endpoint = raw_url
        self.auth_token = auth_token or os.environ.get("TURSO_AUTH_TOKEN") or _DEFAULT_TURSO_TOKEN
        self._lock = threading.Lock()
        
        # Jednorázové spuštění kontroly indexů v pozadí
        threading.Thread(target=self._bg_ensure_indexes, daemon=True).start()

    def _bg_ensure_indexes(self):
        try:
            time.sleep(2)
            self.ensure_turso_indexes()
        except Exception:
            pass

    def ensure_turso_indexes(self):
        """Vytvoří v Turso DB potřebné indexy pro odstranění Full Table Scanů a dramatické snížení čtení."""
        indexes = [
            'CREATE INDEX IF NOT EXISTS idx_depot_history_arrived ON depot_history(arrived_at DESC);',
            'CREATE INDEX IF NOT EXISTS idx_depot_history_name_arr ON depot_history(depot_name, arrived_at DESC);',
            'CREATE INDEX IF NOT EXISTS idx_depot_history_bus_id ON depot_history(bus_id);',
            'CREATE INDEX IF NOT EXISTS idx_depot_history_spz ON depot_history(spz);',
            'CREATE INDEX IF NOT EXISTS idx_users_discord_id ON users(discord_id);',
            'CREATE INDEX IF NOT EXISTS idx_users_app_id ON users(app_id);',
            'CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);',
            'CREATE INDEX IF NOT EXISTS idx_bus_notif_active ON bus_notifications(is_active);',
            'CREATE INDEX IF NOT EXISTS idx_bus_history_created_at ON bus_history(created_at DESC);',
            'CREATE INDEX IF NOT EXISTS idx_bus_history_spz ON bus_history(spz);',
            'CREATE INDEX IF NOT EXISTS idx_settings_key ON settings(setting_key);',
            'CREATE INDEX IF NOT EXISTS idx_spz_cache_bus_id ON spz_cache(bus_id);'
        ]
        for sql in indexes:
            try:
                self.execute_raw(sql)
            except Exception:
                pass

    def table(self, table_name):
        return TursoQueryBuilder(self, table_name)

    def execute_raw(self, sql, args=None):
        """Umožňuje přímé spuštění libovolného SQL dotazu"""
        sql_str = str(sql or "").strip()
        if "bot_settings" in sql_str.lower():
            try:
                from cloudflare_d1 import get_d1_client
                rows = get_d1_client().execute(sql_str, list(args or []), essential=False)
                return TursoResponse(data=rows, count=len(rows))
            except Exception:
                return TursoResponse()
        return self._execute_single(sql, [_py_to_turso_arg(a) for a in (args or [])])

    def _execute_single_raw(self, sql, args=None):
        return self._execute_single(sql, [_py_to_turso_arg(a) for a in (args or [])], bypass_block_check=True)

    def _execute_single(self, sql, args=None, returning_data=None, bypass_block_check=False):
        # Pokud je dotaz SELECT a Turso je zablokované (a nejde o interní probe), nepokoušíme se o síť
        is_select = str(sql).strip().upper().startswith("SELECT")
        if is_select and not bypass_block_check and is_turso_blocked():
            return TursoResponse(error="Reads blocked by Turso quota")
        if not is_select and is_turso_write_blocked():
            return TursoResponse(error="Writes blocked by Turso plan quota", data=returning_data or [])

        payload = {
            "requests": [
                {"type": "execute", "stmt": {"sql": sql, "args": args or []}}
            ]
        }
        res = self._post_with_retry(payload)
        results = res.get("results", [])
        if not results:
            return TursoResponse()
        r = results[0]
        if r.get("type") == "error":
            err_msg = r.get("error", {}).get("message", "Turso error")
            low = str(err_msg).lower()
            if "write operations are forbidden" in low or "writes are blocked" in low:
                set_turso_writes_blocked(True, reason=err_msg)
            elif is_turso_blocked_error(err_msg):
                set_turso_blocked(True, reason=err_msg)
            else:
                print(f"[TursoClient ERROR] SQL: {sql} | Error: {err_msg}", flush=True)
            return TursoResponse(error=err_msg, data=returning_data or [])

        resp = r.get("response", {})
        result = resp.get("result", {})
        cols = [c.get("name") for c in result.get("cols", [])]
        rows = result.get("rows", [])
        affected = result.get("affected_row_count", 0)

        if is_select and rows:
            record_turso_reads(len(rows))

        if cols:
            data = []
            for row in rows:
                row_dict = {}
                for col_name, cell in zip(cols, row):
                    row_dict[col_name] = _turso_val_to_py(cell)
                data.append(row_dict)
            return TursoResponse(data=data, count=len(data))
        else:
            return TursoResponse(data=returning_data or [], count=affected)

    def _execute_batch(self, stmts, returning_data=None):
        requests = [{"type": "execute", "stmt": s} for s in stmts]
        self._post_with_retry({"requests": requests})
        return TursoResponse(data=returning_data or [], count=len(stmts))

    def _post_with_retry(self, payload, max_retries=2):
        last_exc = None
        for attempt in range(max_retries + 1):
            try:
                req = urllib.request.Request(
                    self.endpoint,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {self.auth_token}",
                        "Content-Type": "application/json"
                    }
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as e:
                last_exc = e
                # Pokud HTTP status 402/403/429 -> zablokováno
                if hasattr(e, "code") and e.code in (402, 403, 429):
                    set_turso_blocked(True, reason=f"HTTP {e.code} error: {e}")
                    break
                if attempt < max_retries:
                    time.sleep(0.3 * (attempt + 1))
                    continue
        if last_exc:
            err_str = str(last_exc)
            if is_turso_blocked_error(err_str):
                set_turso_blocked(True, reason=err_str)
            else:
                print(f"[TursoClient NET-ERROR] {last_exc}", flush=True)
            raise last_exc
        return {}

_GLOBAL_TURSO_CLIENT = None
_CLIENT_LOCK = threading.RLock()

def get_turso_db():
    try:
        start_users_resync_thread()
    except Exception:
        pass
    global _GLOBAL_TURSO_CLIENT
    if _GLOBAL_TURSO_CLIENT is None:
        with _CLIENT_LOCK:
            if _GLOBAL_TURSO_CLIENT is None:
                _GLOBAL_TURSO_CLIENT = TursoClient()
    return _GLOBAL_TURSO_CLIENT

def create_client(url=None, key=None):
    """Drop-in náhrada za supabase.create_client(url, key)"""
    return TursoClient(db_url=url, auth_token=key)
