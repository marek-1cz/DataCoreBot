import os
import re
import json
import sqlite3
import threading
import time
import bcrypt
from datetime import datetime

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_LOCAL_DB_PATH = os.path.join(_BASE_DIR, "datacore_local.db")
_OFFLINE_ADMINS_PATH = os.path.join(_BASE_DIR, "offline_admins.json")
_STATS_BACKUP_PATH = os.path.join(_BASE_DIR, "stats_store.json")

# Pokud soubor neexistuje ale je nastaven env var OFFLINE_ADMINS_B64, automaticky ho rozbalíme
# (Koyeb – obsah souboru zakódován do base64 a uložen v environment variables)
def _maybe_restore_offline_admins():
    import base64
    if os.path.exists(_OFFLINE_ADMINS_PATH):
        return
    b64 = os.environ.get("OFFLINE_ADMINS_B64", "")
    if not b64:
        return
    try:
        decoded = base64.b64decode(b64.encode()).decode("utf-8")
        with open(_OFFLINE_ADMINS_PATH, "w", encoding="utf-8") as f:
            f.write(decoded)
        print("[LOCAL DB] offline_admins.json obnoven z env promenne OFFLINE_ADMINS_B64", flush=True)
    except Exception as e:
        print(f"[LOCAL DB] Chyba obnovy offline_admins.json z env: {e}", flush=True)

_maybe_restore_offline_admins()

def _save_stats_backup(stats_dict):
    try:
        if not stats_dict: return
        with open(_STATS_BACKUP_PATH, "w", encoding="utf-8") as f:
            json.dump(stats_dict, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[LOCAL DB] Chyba zápisu stats_backup.json: {e}", flush=True)

def _restore_stats_backup_if_empty(conn):
    try:
        cur = conn.execute("SELECT COUNT(*) AS c FROM stats_lines_local")
        row = cur.fetchone()
        cnt = row["c"] if row else 0
        if cnt < 14:
            restored_from_cloud = False
            try:
                db = _get_supabase_client()
                if db:
                    lines_data = db.table("stats_lines").select("line_name, play_count").execute().data or []
                    stops_data = db.table("stats_stops").select("stop_name, announce_count").execute().data or []
                    u_lines_data = db.table("user_stats_lines").select("discord_id, line_name, play_count").execute().data or []
                    u_stops_data = db.table("user_stats_stops").select("discord_id, stop_name, announce_count").execute().data or []

                    if lines_data:
                        for r in lines_data:
                            conn.execute("INSERT OR REPLACE INTO stats_lines_local (line_name, play_count) VALUES (?, ?)", (str(r['line_name']), int(r.get('play_count', 1))))
                        for r in stops_data:
                            conn.execute("INSERT OR REPLACE INTO stats_stops_local (stop_name, announce_count) VALUES (?, ?)", (str(r['stop_name']), int(r.get('announce_count', 1))))
                        for r in u_lines_data:
                            conn.execute("INSERT OR REPLACE INTO user_stats_lines_local (discord_id, line_name, play_count) VALUES (?, ?, ?)", (str(r['discord_id']), str(r['line_name']), int(r.get('play_count', 1))))
                        for r in u_stops_data:
                            conn.execute("INSERT OR REPLACE INTO user_stats_stops_local (discord_id, stop_name, announce_count) VALUES (?, ?, ?)", (str(r['discord_id']), str(r['stop_name']), int(r.get('announce_count', 1))))
                        conn.commit()
                        restored_from_cloud = True
                        print(f"[LOCAL DB] Statistiky ({len(lines_data)} linek, {len(stops_data)} zastávek) úspěšně obnoveny z Turso DB!", flush=True)
            except Exception as e_cloud:
                print(f"[LOCAL DB] Chyba obnovy statistik z Turso DB: {e_cloud}", flush=True)

            backup_file = _STATS_BACKUP_PATH if os.path.exists(_STATS_BACKUP_PATH) else None
            alt_backup = os.path.join(_BASE_DIR, "stats_backup.json")
            if os.path.exists(alt_backup):
                backup_file = alt_backup

            if not restored_from_cloud and backup_file and os.path.exists(backup_file):
                with open(backup_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for ln, play_cnt in data.get("lines", {}).items():
                    conn.execute("INSERT OR REPLACE INTO stats_lines_local (line_name, play_count) VALUES (?, ?)", (str(ln), int(play_cnt)))
                for sn, ann_cnt in data.get("stops", {}).items():
                    conn.execute("INSERT OR REPLACE INTO stats_stops_local (stop_name, announce_count) VALUES (?, ?)", (str(sn), int(ann_cnt)))
                for did, ulines in data.get("user_lines", {}).items():
                    for ln, play_cnt in ulines.items():
                        conn.execute("INSERT OR REPLACE INTO user_stats_lines_local (discord_id, line_name, play_count) VALUES (?, ?, ?)", (str(did), str(ln), int(play_cnt)))
                for did, ustops in data.get("user_stops", {}).items():
                    for sn, ann_cnt in ustops.items():
                        conn.execute("INSERT OR REPLACE INTO user_stats_stops_local (discord_id, stop_name, announce_count) VALUES (?, ?, ?)", (str(did), str(sn), int(ann_cnt)))
                conn.commit()
                print(f"[LOCAL DB] Statistiky úspěšně obnoveny z {backup_file}!", flush=True)
    except Exception as e:
        print(f"[LOCAL DB] Chyba obnovy ze stats_backup.json: {e}", flush=True)

_local_db_lock = threading.Lock()

def _get_local_conn():
    conn = sqlite3.connect(_LOCAL_DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA cache_size = -2000;")
        conn.execute("PRAGMA synchronous = NORMAL;")
    except Exception:
        pass
    return conn

get_local_db = _get_local_conn

def init_local_db():
    try:
        with _get_local_conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS spz_cache_local (
                    bus_id TEXT PRIMARY KEY,
                    spz TEXT,
                    linka TEXT,
                    lat REAL,
                    lng REAL,
                    spz_verified INTEGER DEFAULT 0,
                    admin_verified INTEGER DEFAULT 0,
                    admin_flag INTEGER DEFAULT 0,
                    manual_spz INTEGER DEFAULT 0,
                    is_locked_by_admin INTEGER DEFAULT 0,
                    trip_id TEXT,
                    color_class TEXT,
                    status_text TEXT,
                    admin_note TEXT DEFAULT '',
                    admin_driver TEXT DEFAULT '',
                    updated_at TEXT,
                    synced_to_supabase INTEGER DEFAULT 0,
                    vehicle_type TEXT DEFAULT '',
                    real_linka_spoj TEXT DEFAULT '',
                    spoj_num TEXT DEFAULT '',
                    offline_since_time TEXT DEFAULT '',
                    parked_since INTEGER DEFAULT 0
                )
            """)
            # Migration check pro existujici tabulky
            try:
                conn.execute("ALTER TABLE spz_cache_local ADD COLUMN is_locked_by_admin INTEGER DEFAULT 0")
            except Exception:
                pass
            for _c_def in [
                "vehicle_type TEXT DEFAULT ''",
                "real_linka_spoj TEXT DEFAULT ''",
                "spoj_num TEXT DEFAULT ''",
                "offline_since_time TEXT DEFAULT ''",
                "parked_since INTEGER DEFAULT 0"
            ]:
                try:
                    conn.execute(f"ALTER TABLE spz_cache_local ADD COLUMN {_c_def}")
                except Exception:
                    pass
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bus_notifications_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_session TEXT,
                    rule_id TEXT,
                    identifier TEXT,
                    trigger TEXT,
                    channel TEXT,
                    message TEXT,
                    fired_at TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bus_notifications_local (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_session TEXT,
                    discord_id TEXT,
                    email TEXT,
                    identifier TEXT,
                    identifier_type TEXT,
                    triggers TEXT,
                    label TEXT,
                    delivery_channels TEXT,
                    is_one_time INTEGER DEFAULT 1,
                    is_active INTEGER DEFAULT 1,
                    fired_count INTEGER DEFAULT 0,
                    last_fired_at TEXT,
                    created_at TEXT
                )
            """)
            try:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bus_notif_loc_active ON bus_notifications_local(is_active)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bus_notif_loc_user ON bus_notifications_local(user_session)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bus_notif_loc_discord ON bus_notifications_local(discord_id)")
            except Exception:
                pass
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sync_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event TEXT,
                    detail TEXT,
                    ts TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS spz_metadata_local (
                    spz_key TEXT PRIMARY KEY,
                    spz_display TEXT DEFAULT '',
                    driver TEXT DEFAULT '',
                    note TEXT DEFAULT '',
                    updated_at TEXT DEFAULT '',
                    updated_by TEXT DEFAULT ''
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS stats_lines_local (
                    line_name TEXT PRIMARY KEY,
                    play_count INTEGER DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS stats_stops_local (
                    stop_name TEXT PRIMARY KEY,
                    announce_count INTEGER DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_stats_lines_local (
                    discord_id TEXT,
                    line_name TEXT,
                    play_count INTEGER DEFAULT 0,
                    PRIMARY KEY (discord_id, line_name)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_stats_stops_local (
                    discord_id TEXT,
                    stop_name TEXT,
                    announce_count INTEGER DEFAULT 0,
                    PRIMARY KEY (discord_id, stop_name)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS web_visits_local (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ip TEXT,
                    country TEXT,
                    visited_at TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS pvvd_disappearances_local (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bus_id TEXT,
                    spz TEXT,
                    vehicle_type TEXT,
                    line TEXT,
                    destination TEXT,
                    driver TEXT,
                    lat REAL,
                    lng REAL,
                    nearest_stop TEXT,
                    disappeared_at TEXT,
                    status_reason TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS depot_history_local (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    depot_name TEXT,
                    bus_id TEXT,
                    spz TEXT,
                    arrived_at TEXT,
                    left_at TEXT
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_depot_loc_name ON depot_history_local(depot_name, arrived_at);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_depot_loc_spz ON depot_history_local(spz);")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bus_history_local (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trip_id TEXT UNIQUE,
                    bus_id TEXT,
                    spz TEXT,
                    spz_verified INTEGER DEFAULT 0,
                    linka TEXT,
                    spoj_num TEXT,
                    origin TEXT,
                    destination TEXT,
                    jr_link TEXT,
                    start_scheduled TEXT,
                    start_actual TEXT,
                    end_actual TEXT,
                    last_lat REAL,
                    last_lng REAL,
                    end_lat REAL,
                    end_lng REAL,
                    end_stop TEXT,
                    status TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bus_hist_spz ON bus_history_local(spz, created_at);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bus_hist_trip ON bus_history_local(trip_id);")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS settings_local (
                    setting_key TEXT PRIMARY KEY,
                    setting_value TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS depot_zones_local (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    polygon TEXT NOT NULL,
                    color TEXT NOT NULL,
                    updated_at TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS d1_sync_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    table_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    retry_count INTEGER DEFAULT 0
                )
            """)
            try:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_depot_loc_arr_desc ON depot_history_local(arrived_at DESC)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_depot_loc_left_at ON depot_history_local(left_at)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bus_hist_cr_desc ON bus_history_local(created_at DESC)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_d1_sync_q_id ON d1_sync_queue(id ASC)")
            except Exception:
                pass
            conn.commit()
            _restore_stats_backup_if_empty(conn)
            _restore_web_visits_if_empty(conn)
            _restore_pvvd_disappearances_if_empty(conn)
            _restore_spz_metadata_if_empty(conn)
            _restore_depot_zones_if_empty(conn)
            _restore_depot_history_if_empty(conn)
            _restore_bus_history_if_empty(conn)
            # Automatické pročištění neplatných admin zámků (Neznámá / Aktivní hledání nesmí mít admin zámek)
            try:
                conn.execute("""
                    UPDATE spz_cache_local
                    SET admin_verified = 0, is_locked_by_admin = 0, manual_spz = 0, spz_verified = 0, admin_flag = 0, spz = 'Aktivní hledání'
                    WHERE (spz IS NULL OR UPPER(spz) IN ('', 'NEZNÁMÁ', 'NEZNAMA', 'NEZNAMY', '?', 'NONE', 'AKTIVNÍ HLEDÁNÍ', 'AKTIVNI HLEDANI'))
                      AND (admin_verified = 1 OR is_locked_by_admin = 1);
                """)
                conn.commit()
            except Exception:
                pass
        print("[LOCAL DB] Inicializovana: datacore_local.db (vcetne is_locked_by_admin a history)", flush=True)
    except Exception as e:
        print(f"[LOCAL DB] Chyba inicializace: {e}", flush=True)

def local_spz_upsert(rows: list):
    if not rows:
        return
    filtered_rows = []
    for r in rows:
        bid = str(r.get("bus_id", "")).strip()
        linka = str(r.get("linka", "")).strip()
        if bid.startswith("-"):
            continue
        if linka.startswith(("Os", "Sp", "R ", "Ex", "IC", "EC", "SC", "rj", "RJ", "EN", "LE", "TL", "Vlak")) or re.match(r'^P\d{1,2}\b', linka, re.IGNORECASE):
            continue
        filtered_rows.append(r)
    if not filtered_rows:
        return
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                for row in filtered_rows:
                    spz_val = str(row.get("spz") or "").strip()
                    is_invalid_spz = spz_val.upper() in ("", "NEZNÁMÁ", "NEZNAMA", "NEZNAMY", "?", "NONE", "AKTIVNÍ HLEDÁNÍ", "AKTIVNI HLEDANI")
                    is_lock = 1 if ((row.get("is_locked_by_admin") or row.get("admin_verified")) and not is_invalid_spz) else 0
                    admin_v = 1 if (row.get("admin_verified") and not is_invalid_spz) else 0
                    conn.execute("""
                        INSERT INTO spz_cache_local
                            (bus_id, spz, linka, lat, lng, spz_verified, admin_verified,
                             admin_flag, manual_spz, is_locked_by_admin, trip_id, color_class, status_text,
                             admin_note, admin_driver, updated_at, synced_to_supabase,
                             vehicle_type, real_linka_spoj, spoj_num, offline_since_time, parked_since)
                        VALUES
                            (:bus_id, :spz, :linka, :lat, :lng, :spz_verified, :admin_verified,
                             :admin_flag, :manual_spz, :is_locked_by_admin, :trip_id, :color_class, :status_text,
                             :admin_note, :admin_driver, :updated_at, 0,
                             :vehicle_type, :real_linka_spoj, :spoj_num, :offline_since_time, :parked_since)
                        ON CONFLICT(bus_id) DO UPDATE SET
                            spz = CASE
                                WHEN (spz_cache_local.is_locked_by_admin = 1 OR spz_cache_local.admin_verified = 1)
                                     AND UPPER(COALESCE(spz_cache_local.spz, '')) NOT IN ('', 'NEZNÁMÁ', 'NEZNAMA', 'NEZNAMY', '?', 'NONE', 'AKTIVNÍ HLEDÁNÍ', 'AKTIVNI HLEDANI')
                                THEN spz_cache_local.spz
                                WHEN excluded.spz IS NOT NULL AND excluded.spz != 'Neznámá' AND excluded.spz != 'Neznama' AND excluded.spz != ''
                                THEN excluded.spz
                                ELSE spz_cache_local.spz
                            END,
                            linka = excluded.linka,
                            lat = excluded.lat,
                            lng = excluded.lng,
                            spz_verified = CASE
                                WHEN (spz_cache_local.is_locked_by_admin = 1 OR spz_cache_local.admin_verified = 1)
                                     AND UPPER(COALESCE(spz_cache_local.spz, '')) NOT IN ('', 'NEZNÁMÁ', 'NEZNAMA', 'NEZNAMY', '?', 'NONE', 'AKTIVNÍ HLEDÁNÍ', 'AKTIVNI HLEDANI')
                                THEN 1
                                ELSE excluded.spz_verified
                            END,
                            admin_verified = CASE
                                WHEN (spz_cache_local.is_locked_by_admin = 1 OR spz_cache_local.admin_verified = 1)
                                     AND UPPER(COALESCE(spz_cache_local.spz, '')) NOT IN ('', 'NEZNÁMÁ', 'NEZNAMA', 'NEZNAMY', '?', 'NONE', 'AKTIVNÍ HLEDÁNÍ', 'AKTIVNI HLEDANI')
                                THEN 1
                                ELSE excluded.admin_verified
                            END,
                            is_locked_by_admin = CASE
                                WHEN excluded.is_locked_by_admin = 1 OR excluded.admin_verified = 1
                                THEN 1
                                WHEN spz_cache_local.is_locked_by_admin = 1
                                     AND UPPER(COALESCE(spz_cache_local.spz, '')) NOT IN ('', 'NEZNÁMÁ', 'NEZNAMA', 'NEZNAMY', '?', 'NONE', 'AKTIVNÍ HLEDÁNÍ', 'AKTIVNI HLEDANI')
                                THEN 1
                                ELSE 0
                            END,
                            admin_flag = excluded.admin_flag,
                            manual_spz = CASE
                                WHEN spz_cache_local.is_locked_by_admin = 1
                                THEN 1
                                ELSE excluded.manual_spz
                            END,
                            trip_id = excluded.trip_id,
                            color_class = excluded.color_class,
                            status_text = excluded.status_text,
                            admin_note = excluded.admin_note,
                            admin_driver = excluded.admin_driver,
                            updated_at = excluded.updated_at,
                            synced_to_supabase = 0,
                            vehicle_type = CASE WHEN excluded.vehicle_type != '' THEN excluded.vehicle_type ELSE spz_cache_local.vehicle_type END,
                            real_linka_spoj = CASE WHEN excluded.real_linka_spoj != '' THEN excluded.real_linka_spoj ELSE spz_cache_local.real_linka_spoj END,
                            spoj_num = CASE WHEN excluded.spoj_num != '' THEN excluded.spoj_num ELSE spz_cache_local.spoj_num END,
                            offline_since_time = CASE WHEN excluded.offline_since_time != '' THEN excluded.offline_since_time ELSE spz_cache_local.offline_since_time END,
                            parked_since = CASE WHEN excluded.parked_since != 0 THEN excluded.parked_since ELSE spz_cache_local.parked_since END
                    """, {
                        "bus_id": row.get("bus_id", ""),
                        "spz": row.get("spz", ""),
                        "linka": row.get("linka", ""),
                        "lat": row.get("lat"),
                        "lng": row.get("lng"),
                        "spz_verified": 1 if row.get("spz_verified") else 0,
                        "admin_verified": 1 if row.get("admin_verified") else 0,
                        "admin_flag": 1 if row.get("admin_flag") else 0,
                        "manual_spz": 1 if row.get("manual_spz") else 0,
                        "is_locked_by_admin": is_lock,
                        "trip_id": row.get("trip_id", ""),
                        "color_class": row.get("color_class", ""),
                        "status_text": row.get("status_text", ""),
                        "admin_note": row.get("admin_note", ""),
                        "admin_driver": row.get("admin_driver", ""),
                        "updated_at": row.get("updated_at") or datetime.now().isoformat(),
                        "vehicle_type": (row.get("vehicle_type", "") or "") if not any(x in str(row.get("vehicle_type", "")).lower() for x in ["plzen", "klatov", "domazl", "tachov", "rokycan", "susic", "stribr", "cechy", "praha", "oblast", "kraj"]) else "",
                        "real_linka_spoj": row.get("real_linka_spoj", "") or "",
                        "spoj_num": str(row.get("spoj_num", "") or ""),
                        "offline_since_time": str(row.get("offline_since_time") or ""),
                        "parked_since": int(row.get("parked_since") or 0),
                    })
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba zapisu SPZ: {e}", flush=True)

def local_notif_log_history(user_session: str, rule_id: str, identifier: str, trigger: str, channel: str, message: str, fired_at: str = None):
    """Zaznamena odpalenou notifikaci do lokalni historie."""
    try:
        if not fired_at:
            fired_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with _local_db_lock:
            with _get_local_conn() as conn:
                conn.execute("""
                    INSERT INTO bus_notifications_history (user_session, rule_id, identifier, trigger, channel, message, fired_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (str(user_session), str(rule_id), str(identifier), str(trigger), str(channel), str(message), str(fired_at)))
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba zapisu historie notifikace: {e}", flush=True)

def local_notif_get_history(user_session: str = None, limit: int = 50) -> list:
    """Vrati historii notifikaci pro daneho uzivatele nebo pro cely system (pokud user_session je None)."""
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                if user_session:
                    rows = conn.execute("""
                        SELECT id, user_session, rule_id, identifier, trigger, channel, message, fired_at
                        FROM bus_notifications_history
                        WHERE user_session = ?
                        ORDER BY id DESC LIMIT ?
                    """, (str(user_session), limit)).fetchall()
                else:
                    rows = conn.execute("""
                        SELECT id, user_session, rule_id, identifier, trigger, channel, message, fired_at
                        FROM bus_notifications_history
                        ORDER BY id DESC LIMIT ?
                    """, (limit,)).fetchall()
                res = []
                for r in rows:
                    item = dict(r)
                    f_at = item.get("fired_at") or ""
                    # Zajištění klíčů time a target pro frontend dashboardu
                    item["time"] = f_at
                    item["target"] = item.get("user_session") or ""
                    res.append(item)
                return res
    except Exception as e:
        print(f"[LOCAL DB] Chyba cteni historie notifikaci: {e}", flush=True)
        return []

def local_bus_notification_delete_existing(user_session: str, identifier: str):
    """Deaktivuje nebo smaže předchozí aktivní pravidla pro stejného uživatele a vůz (ochrana proti duplicitám)."""
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                conn.execute(
                    "DELETE FROM bus_notifications_local WHERE user_session = ? AND identifier = ?",
                    (str(user_session or ""), str(identifier or ""))
                )
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba mazání duplicitního pravidla: {e}", flush=True)

def local_bus_notification_create(user_session: str, identifier: str, identifier_type: str, triggers: dict, label: str = "", delivery_channels: list = None, is_one_time: bool = True, discord_id: str = None, email: str = None, rule_id = None) -> dict:
    """Uloží pravidlo notifikace do lokální SQLite databáze. Zajišťuje fungování i při výpadku/blokaci cloudu."""
    try:
        import json
        if isinstance(triggers, (dict, list)):
            triggers_str = json.dumps(triggers, ensure_ascii=False)
        else:
            triggers_str = str(triggers or "{}")
            
        if isinstance(delivery_channels, (list, tuple)):
            channels_str = json.dumps(list(delivery_channels), ensure_ascii=False)
        else:
            channels_str = str(delivery_channels or "[]")

        now_str = datetime.now().isoformat()
        with _local_db_lock:
            with _get_local_conn() as conn:
                cur = conn.cursor()
                if rule_id is not None:
                    cur.execute("""
                        INSERT OR REPLACE INTO bus_notifications_local (
                            id, user_session, discord_id, email, identifier, identifier_type,
                            triggers, label, delivery_channels, is_one_time, is_active,
                            fired_count, last_fired_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, NULL, ?)
                    """, (
                        int(rule_id) if str(rule_id).isdigit() else None,
                        str(user_session or ""),
                        str(discord_id or ""),
                        str(email or ""),
                        str(identifier or ""),
                        str(identifier_type or "spz"),
                        triggers_str,
                        str(label or ""),
                        channels_str,
                        1 if is_one_time else 0,
                        now_str
                    ))
                    new_id = cur.lastrowid or rule_id
                else:
                    cur.execute("""
                        INSERT INTO bus_notifications_local (
                            user_session, discord_id, email, identifier, identifier_type,
                            triggers, label, delivery_channels, is_one_time, is_active,
                            fired_count, last_fired_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, NULL, ?)
                    """, (
                        str(user_session or ""),
                        str(discord_id or ""),
                        str(email or ""),
                        str(identifier or ""),
                        str(identifier_type or "spz"),
                        triggers_str,
                        str(label or ""),
                        channels_str,
                        1 if is_one_time else 0,
                        now_str
                    ))
                    new_id = cur.lastrowid
                conn.commit()
                return {
                    "id": new_id,
                    "user_session": str(user_session or ""),
                    "discord_id": str(discord_id or ""),
                    "email": str(email or ""),
                    "identifier": str(identifier or ""),
                    "identifier_type": str(identifier_type or "spz"),
                    "triggers": triggers,
                    "label": str(label or ""),
                    "delivery_channels": delivery_channels or [],
                    "is_one_time": is_one_time,
                    "is_active": True,
                    "fired_count": 0,
                    "created_at": now_str
                }
    except Exception as e:
        print(f"[LOCAL DB] Chyba vytvoření notifikace v SQLite: {e}", flush=True)
        return {}

def local_bus_notifications_get_for_user(keys: list = None, discord_id: str = None) -> list:
    """Načte aktivní i neaktivní notifikace pro daného uživatele podle klíčů (user_session, app_id, id, discord_id)."""
    try:
        import json
        with _local_db_lock:
            with _get_local_conn() as conn:
                all_rows = conn.execute("SELECT * FROM bus_notifications_local ORDER BY id DESC").fetchall()
                search_keys = set(str(k).strip() for k in (keys or []) if k and str(k).strip())
                if discord_id and str(discord_id).strip():
                    search_keys.add(str(discord_id).strip())
                if not search_keys:
                    return []
                res = []
                for r in all_rows:
                    row_dict = dict(r)
                    u_sess = str(row_dict.get("user_session") or "").strip()
                    d_id = str(row_dict.get("discord_id") or "").strip()
                    allow_admin_direct = ("admin_direct_" in search_keys and u_sess.startswith("admin_direct_"))
                    if (u_sess and u_sess in search_keys) or (d_id and d_id != "čeká na odpověd" and d_id in search_keys) or allow_admin_direct:
                        for fld in ["triggers", "delivery_channels"]:
                            raw_val = row_dict.get(fld)
                            if raw_val and isinstance(raw_val, str):
                                try:
                                    row_dict[fld] = json.loads(raw_val)
                                except Exception:
                                    pass
                        row_dict["is_active"] = bool(row_dict.get("is_active"))
                        row_dict["is_one_time"] = bool(row_dict.get("is_one_time"))
                        res.append(row_dict)
                return res
    except Exception as e:
        print(f"[LOCAL DB] Chyba čtení notifikací pro uživatele: {e}", flush=True)
        return []

def local_bus_notifications_get_active() -> list:
    """Načte všechna aktivní pravidla pro background map workera."""
    try:
        import json
        with _local_db_lock:
            with _get_local_conn() as conn:
                rows = conn.execute("SELECT * FROM bus_notifications_local WHERE is_active = 1").fetchall()
                res = []
                for r in rows:
                    row_dict = dict(r)
                    for fld in ["triggers", "delivery_channels"]:
                        raw_val = row_dict.get(fld)
                        if raw_val and isinstance(raw_val, str):
                            try:
                                row_dict[fld] = json.loads(raw_val)
                            except Exception:
                                pass
                    row_dict["is_active"] = True
                    row_dict["is_one_time"] = bool(row_dict.get("is_one_time"))
                    res.append(row_dict)
                return res
    except Exception as e:
        print(f"[LOCAL DB] Chyba čtení aktivních notifikací: {e}", flush=True)
        return []

def local_bus_notification_update(rule_id, **kwargs):
    """Aktualizuje pravidlo v lokální SQLite (např. triggers, is_active, fired_count, last_fired_at)."""
    try:
        import json
        if not kwargs: return
        set_clauses = []
        args = []
        for k, v in kwargs.items():
            if k in ["triggers", "delivery_channels"] and isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            elif k in ["is_active", "is_one_time"]:
                v = 1 if v else 0
            set_clauses.append(f"{k} = ?")
            args.append(v)
        args.append(str(rule_id))
        with _local_db_lock:
            with _get_local_conn() as conn:
                conn.execute(f"UPDATE bus_notifications_local SET {', '.join(set_clauses)} WHERE id = ?", args)
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba aktualizace pravidla {rule_id}: {e}", flush=True)

def local_bus_notification_delete(rule_id):
    """Smaže pravidlo dle ID v lokální SQLite."""
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                conn.execute("DELETE FROM bus_notifications_local WHERE id = ?", (str(rule_id),))
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba mazání pravidla {rule_id}: {e}", flush=True)

def local_bus_notifications_clear_for_user(keys: list):
    """Smaže všechna pravidla daného uživatele."""
    try:
        search_keys = [str(k).strip() for k in (keys or []) if k]
        if not search_keys: return
        with _local_db_lock:
            with _get_local_conn() as conn:
                for k in search_keys:
                    conn.execute("DELETE FROM bus_notifications_local WHERE user_session = ? OR discord_id = ?", (k, k))
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba mazání všech pravidel uživatele: {e}", flush=True)

def local_spz_purge_trains():
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                conn.execute("DELETE FROM spz_cache_local WHERE bus_id LIKE '-%'")
                train_prefixes = ["Os%", "Sp%", "R %", "Ex%", "IC%", "EC%", "SC%", "rj%", "RJ%", "EN%", "LE%", "TL%", "Vlak%", "P1%", "P2%", "P3%", "P4%", "P5%", "P11%", "P12%", "P21%", "P22%"]
                for pref in train_prefixes:
                    conn.execute("DELETE FROM spz_cache_local WHERE linka LIKE ?", (pref,))
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba cisteni vlaku: {e}", flush=True)


def local_spz_purge_invalid_admin(bus_id: str = None):
    """Kompletně smaže neplatná admin ověření (pro Neznámá / Aktivní hledání / prázdné SPZ) z SQLite."""
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                if bus_id:
                    conn.execute("""
                        UPDATE spz_cache_local
                        SET admin_verified = 0, is_locked_by_admin = 0, manual_spz = 0, spz_verified = 0, admin_flag = 0, spz = 'Aktivní hledání'
                        WHERE bus_id = ?
                    """, (str(bus_id),))
                else:
                    conn.execute("""
                        UPDATE spz_cache_local
                        SET admin_verified = 0, is_locked_by_admin = 0, manual_spz = 0, spz_verified = 0, admin_flag = 0, spz = 'Aktivní hledání'
                        WHERE (spz IS NULL OR UPPER(spz) IN ('', 'NEZNÁMÁ', 'NEZNAMA', 'NEZNAMY', '?', 'NONE', 'AKTIVNÍ HLEDÁNÍ', 'AKTIVNI HLEDANI'))
                          AND (admin_verified = 1 OR is_locked_by_admin = 1);
                    """)
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba purge invalid admin: {e}", flush=True)


def local_spz_get_all() -> list:
    try:
        with _get_local_conn() as conn:
            rows = conn.execute("SELECT * FROM spz_cache_local").fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[LOCAL DB] Chyba cteni SPZ: {e}", flush=True)
        return []

def local_spz_get_unsynced() -> list:
    try:
        with _get_local_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM spz_cache_local WHERE synced_to_supabase = 0"
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[LOCAL DB] Chyba cteni unsynced: {e}", flush=True)
        return []

def local_spz_mark_synced(bus_ids: list):
    if not bus_ids:
        return
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                placeholders = ",".join("?" * len(bus_ids))
                conn.execute(
                    f"UPDATE spz_cache_local SET synced_to_supabase=1 WHERE bus_id IN ({placeholders})",
                    bus_ids
                )
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba mark_synced: {e}", flush=True)

def local_spz_delete_inactive(active_bus_ids: list):
    if not active_bus_ids:
        return
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                placeholders = ",".join("?" * len(active_bus_ids))
                conn.execute(
                    f"DELETE FROM spz_cache_local WHERE bus_id NOT IN ({placeholders}) AND admin_verified=0",
                    active_bus_ids
                )
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba delete_inactive: {e}", flush=True)

_last_sync_attempt: float = 0.0
_SYNC_COOLDOWN: int = 300

def try_sync_to_supabase(db_client, force: bool = False):
    global _last_sync_attempt
    now = time.time()
    if not force and (now - _last_sync_attempt) < _SYNC_COOLDOWN:
        return
    if not db_client:
        return

    unsynced = local_spz_get_unsynced()
    if not unsynced:
        return

    _last_sync_attempt = now
    synced_ids = []
    errors = 0

    for row in unsynced:
        try:
            payload = {
                "bus_id": row["bus_id"],
                "spz": row["spz"],
                "linka": row["linka"],
                "lat": row["lat"],
                "lng": row["lng"],
                "spz_verified": bool(row["spz_verified"]),
                "admin_verified": bool(row["admin_verified"]),
                "admin_flag": bool(row["admin_flag"]),
                "manual_spz": bool(row["manual_spz"]),
                "is_locked_by_admin": bool(row.get("is_locked_by_admin") or row.get("admin_verified")),
                "trip_id": row["trip_id"],
                "color_class": row["color_class"],
                "status_text": row["status_text"],
                "admin_note": row["admin_note"],
                "admin_driver": row["admin_driver"],
                "updated_at": row["updated_at"],
            }
            try:
                db_client.table("spz_cache").upsert(payload).execute()
            except Exception as e_sup:
                if "is_locked_by_admin" in str(e_sup) or "PGRST204" in str(e_sup):
                    payload.pop("is_locked_by_admin", None)
                    db_client.table("spz_cache").upsert(payload).execute()
                else:
                    raise e_sup
            synced_ids.append(row["bus_id"])
        except Exception:
            errors += 1
            if errors >= 3:
                break

    if synced_ids:
        local_spz_mark_synced(synced_ids)
        print(f"[LOCAL DB SYNC] Synchronizovano {len(synced_ids)} SPZ zaznamu do Supabase.", flush=True)
        try:
            with _local_db_lock:
                with _get_local_conn() as conn:
                    conn.execute(
                        "INSERT INTO sync_log (event, detail, ts) VALUES (?, ?, ?)",
                        ("sync_ok", f"Synced {len(synced_ids)} rows", datetime.now().isoformat())
                    )
                    conn.commit()
        except Exception:
            pass

def _load_offline_admins() -> list:
    if not os.path.exists(_OFFLINE_ADMINS_PATH):
        return []
    try:
        with open(_OFFLINE_ADMINS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("admins", [])
    except Exception as e:
        print(f"[OFFLINE AUTH] Chyba nacitani offline_admins.json: {e}", flush=True)
        return []

def check_offline_login(username: str, password: str):
    admins = _load_offline_admins()
    if not admins:
        return None
    for admin in admins:
        stored_hash = admin.get("password_hash", "")
        admin_username = admin.get("offline_username", "")
        if admin_username != username:
            continue
        try:
            if bcrypt.checkpw(password.encode("utf-8"), stored_hash.encode("utf-8")):
                return {
                    "discord_id": admin.get("discord_id", ""),
                    "nick": admin.get("nick", ""),
                    "email": admin.get("email", ""),
                    "role": admin.get("role", "DEV"),
                    "offline_mode": True,
                }
        except Exception as e:
            print(f"[OFFLINE AUTH] Chyba overeni hesla: {e}", flush=True)
            return None
    return None

def local_spz_metadata_save(spz_key: str, spz_display: str, driver: str, note: str, updated_at: str, updated_by: str = "Admin"):
    """Uloží metadata SPZ (řidič a poznámka) do lokální SQLite databáze a synchronizuje je se spz_cache_local."""
    if not spz_key:
        return
    k_clean = str(spz_key).strip().upper().replace(" ", "").replace("-", "")
    d_clean = str(driver or "").strip()
    n_clean = str(note or "").strip()

    # Pokud jsou obě pole prázdná, kompletně odstranit
    if not d_clean and not n_clean:
        local_spz_metadata_delete(spz_key, field="all", updated_at=updated_at, updated_by=updated_by)
        return

    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                conn.execute("""
                    INSERT INTO spz_metadata_local (spz_key, spz_display, driver, note, updated_at, updated_by)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(spz_key) DO UPDATE SET
                        spz_display = excluded.spz_display,
                        driver = excluded.driver,
                        note = excluded.note,
                        updated_at = excluded.updated_at,
                        updated_by = excluded.updated_by
                """, (spz_key, spz_display, d_clean, n_clean, updated_at, updated_by))

                # Synchronizace aktuálního řidiče a poznámky do spz_cache_local
                conn.execute("""
                    UPDATE spz_cache_local
                    SET admin_driver = ?, admin_note = ?
                    WHERE REPLACE(REPLACE(UPPER(spz), ' ', ''), '-', '') = ? OR UPPER(spz) = ?
                """, (d_clean, n_clean, k_clean, str(spz_display).upper()))
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] local_spz_metadata_save err: {e}", flush=True)

def local_spz_metadata_delete(spz_key: str, field: str = "all", updated_at: str = "", updated_by: str = "Admin"):
    """Smaže nebo vyčistí metadata pro danou SPZ z lokální SQLite databáze a vymaže je i ze spz_cache_local."""
    if not spz_key:
        return
    k_clean = str(spz_key).strip().upper().replace(" ", "").replace("-", "")
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                if field == "all":
                    conn.execute("DELETE FROM spz_metadata_local WHERE spz_key = ?", (spz_key,))
                elif field == "driver":
                    conn.execute("""
                        UPDATE spz_metadata_local
                        SET driver = '', updated_at = ?, updated_by = ?
                        WHERE spz_key = ?
                    """, (updated_at, updated_by, spz_key))
                    conn.execute("DELETE FROM spz_metadata_local WHERE spz_key = ? AND (driver = '' OR driver IS NULL) AND (note = '' OR note IS NULL)", (spz_key,))
                elif field == "note":
                    conn.execute("""
                        UPDATE spz_metadata_local
                        SET note = '', updated_at = ?, updated_by = ?
                        WHERE spz_key = ?
                    """, (updated_at, updated_by, spz_key))
                    conn.execute("DELETE FROM spz_metadata_local WHERE spz_key = ? AND (driver = '' OR driver IS NULL) AND (note = '' OR note IS NULL)", (spz_key,))

                # Vymazat také v spz_cache_local, aby se řidič/poznámka nevracely při obnově z mezipaměti
                if field in ("driver", "all"):
                    conn.execute("UPDATE spz_cache_local SET admin_driver = '' WHERE REPLACE(REPLACE(UPPER(spz), ' ', ''), '-', '') = ? OR UPPER(spz) = ?", (k_clean, str(spz_key).upper()))
                if field in ("note", "all"):
                    conn.execute("UPDATE spz_cache_local SET admin_note = '' WHERE REPLACE(REPLACE(UPPER(spz), ' ', ''), '-', '') = ? OR UPPER(spz) = ?", (k_clean, str(spz_key).upper()))
                conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] local_spz_metadata_delete err: {e}", flush=True)

def local_spz_metadata_load_all() -> dict:
    """Načte všechna uložená metadata SPZ z lokální SQLite databáze."""
    res = {}
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                cur = conn.execute("SELECT spz_key, spz_display, driver, note, updated_at, updated_by FROM spz_metadata_local")
                for row in cur.fetchall():
                    k = str(row[0] or "").strip()
                    if k:
                        res[k] = {
                            "spz": str(row[1] or k),
                            "driver": str(row[2] or ""),
                            "note": str(row[3] or ""),
                            "updated_at": str(row[4] or ""),
                            "updated_by": str(row[5] or "Admin")
                        }
    except Exception as e:
        print(f"[LOCAL DB] local_spz_metadata_load_all err: {e}", flush=True)
    return res



def local_clear_all_stats():
    """Promaže všechny lokální záznamy odjetých linek a vyhlášených zastávek."""
    try:
        with _get_local_conn() as conn:
            conn.execute("DELETE FROM stats_lines_local")
            conn.execute("DELETE FROM stats_stops_local")
            conn.execute("DELETE FROM user_stats_lines_local")
            conn.execute("DELETE FROM user_stats_stops_local")
            conn.commit()
            print("[LOCAL DB] Všechny lokální statistiky linek a zastávek byly úspěšně promazány.", flush=True)
    except Exception as e:
        print(f"[LOCAL DB] Chyba promazání statistik: {e}", flush=True)

def local_record_stats(line: str, stops: list, discord_id: str = ""):
    """Spolehlivý lokální zápis statistik linek a zastávek z aplikace do SQLite."""
    if not line:
        return
    line_str = str(line).strip()
    did = str(discord_id or "").strip()
    from collections import Counter
    # Spočítáme počet vyhlášení každé zastávky na tomto spoji (např. 2x stejná zastávka = 2x vyhlášení)
    stop_counts = Counter(str(st).strip() for st in (stops or []) if str(st).strip())
    try:
        with _get_local_conn() as conn:
            # 1. Celkový počet odjetí linky
            conn.execute("""
                INSERT INTO stats_lines_local (line_name, play_count) VALUES (?, 1)
                ON CONFLICT(line_name) DO UPDATE SET play_count = play_count + 1
            """, (line_str,))
            
            # 2. Celkový počet vyhlášení každé zastávky
            for st_name, cnt in stop_counts.items():
                conn.execute("""
                    INSERT INTO stats_stops_local (stop_name, announce_count) VALUES (?, ?)
                    ON CONFLICT(stop_name) DO UPDATE SET announce_count = announce_count + ?
                """, (st_name, cnt, cnt))
                    
            # 3. Záznam pro konkrétního uživatele
            if did and did not in ("None", ""):
                conn.execute("""
                    INSERT INTO user_stats_lines_local (discord_id, line_name, play_count) VALUES (?, ?, 1)
                    ON CONFLICT(discord_id, line_name) DO UPDATE SET play_count = play_count + 1
                """, (did, line_str))
                
                for st_name, cnt in stop_counts.items():
                    conn.execute("""
                        INSERT INTO user_stats_stops_local (discord_id, stop_name, announce_count) VALUES (?, ?, ?)
                        ON CONFLICT(discord_id, stop_name) DO UPDATE SET announce_count = announce_count + ?
                    """, (did, st_name, cnt, cnt))
            conn.commit()
            print(f"[LOCAL DB] Statistiky úspěšně zapsány: linka={line_str}, zastávek={sum(stop_counts.values())}, hráč={did}", flush=True)
            try:
                _save_stats_backup(local_get_stats())
            except Exception:
                pass
    except Exception as e:
        print(f"[LOCAL DB] Chyba zápisu statistik: {e}", flush=True)

def local_get_stats():
    """Vrátí agregované statistiky z lokální databáze."""
    res = {
        "lines": {},       # {line_name: play_count}
        "stops": {},       # {stop_name: announce_count}
        "user_lines": {},  # {discord_id: {line_name: play_count}}
        "user_stops": {}   # {discord_id: {stop_name: announce_count}}
    }
    try:
        with _get_local_conn() as conn:
            for r in conn.execute("SELECT line_name, play_count FROM stats_lines_local"):
                res["lines"][r["line_name"]] = int(r["play_count"] or 0)
            for r in conn.execute("SELECT stop_name, announce_count FROM stats_stops_local"):
                res["stops"][r["stop_name"]] = int(r["announce_count"] or 0)
            for r in conn.execute("SELECT discord_id, line_name, play_count FROM user_stats_lines_local"):
                did = str(r["discord_id"])
                if did not in res["user_lines"]: res["user_lines"][did] = {}
                res["user_lines"][did][r["line_name"]] = int(r["play_count"] or 0)
            for r in conn.execute("SELECT discord_id, stop_name, announce_count FROM user_stats_stops_local"):
                did = str(r["discord_id"])
                if did not in res["user_stops"]: res["user_stops"][did] = {}
                res["user_stops"][did][r["stop_name"]] = int(r["announce_count"] or 0)
    except Exception as e:
        print(f"[LOCAL DB] Chyba čtení statistik: {e}", flush=True)
    return res

_WEB_VISITS_BACKUP_FILE = os.path.join(os.path.dirname(__file__), "web_visits_backup.json")
_PVVD_DISAPPEARANCES_BACKUP_FILE = os.path.join(os.path.dirname(__file__), "pvvd_disappearances_backup.json")

def _get_supabase_client():
    try:
        from interaktivnimapa import get_db_client
        c = get_db_client()
        if c:
            return c
    except Exception:
        pass
    try:
        from main import get_db
        c = get_db()
        if c:
            return c
    except Exception:
        pass
    return None

def _get_github_sync_token():
    if os.environ.get("GITHUB_TOKEN"):
        return os.environ.get("GITHUB_TOKEN")
    git_cfg = os.path.join(_BASE_DIR, ".git", "config")
    if os.path.exists(git_cfg):
        try:
            with open(git_cfg, "r", encoding="utf-8") as f:
                m = re.search(r':(gh[a-zA-Z0-9_]+)@github\.com', f.read())
                if m:
                    return m.group(1)
        except Exception:
            pass
    # BEZPEČNOST: pevný token odstraněn – nastav env GITHUB_TOKEN (záloha na Gist se bez něj přeskočí).
    return ""

_GIST_ID = "98cf1389126c166956639037d56f470d"
_GITHUB_TOKEN = _get_github_sync_token()
_GIST_SYNC_LOCK = threading.Lock()

def _load_from_gist():
    """Načte data z trvalého GitHub Gist úložiště (imunní vůči restartům a buildům na Koyeb)."""
    import urllib.request
    try:
        url = f"https://api.github.com/gists/{_GIST_ID}"
        req = urllib.request.Request(url, headers={
            "Authorization": f"token {_GITHUB_TOKEN}",
            "User-Agent": "DataCoreBot-Sync",
            "Accept": "application/vnd.github.v3+json"
        })
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            content_str = data.get("files", {}).get("datacore_backup.json", {}).get("content", "{}")
            return json.loads(content_str)
    except Exception as e:
        print(f"[LOCAL DB] Nelze načíst z GitHub Gist: {e}", flush=True)
        return {}

def _save_to_gist(web_visits=None, pvvd_disappearances=None):
    """Uloží trvalou zálohu do GitHub Gist (bez zátěže na Supabase egress)."""
    import urllib.request
    with _GIST_SYNC_LOCK:
        try:
            current = _load_from_gist()
            if web_visits is not None:
                current["web_visits"] = web_visits[:1500]
            if pvvd_disappearances is not None:
                current["pvvd_disappearances"] = pvvd_disappearances[:500]
            current["updated_at"] = datetime.now().strftime("%d.%m.%Y %H:%M:%S")

            payload = {
                "description": "DataCoreBot Persistent Storage Bridge (Web visits, PVVD disappearances, stats)",
                "files": {
                    "datacore_backup.json": {
                        "content": json.dumps(current, ensure_ascii=False, indent=2)
                    }
                }
            }
            url = f"https://api.github.com/gists/{_GIST_ID}"
            req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={
                "Authorization": f"token {_GITHUB_TOKEN}",
                "User-Agent": "DataCoreBot-Sync",
                "Accept": "application/vnd.github.v3+json",
                "Content-Type": "application/json"
            }, method="PATCH")
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status in (200, 201):
                    print("[LOCAL DB] Trvalá záloha úspěšně uložena do GitHub Gist!", flush=True)
                    return True
        except Exception as e:
            print(f"[LOCAL DB] Chyba zápisu do GitHub Gist: {e}", flush=True)
        return False

def _delete_backup_copies(key, keep_id):
    """Jednorázový úklid: smaže staré kopie zálohy v D1. Řádek keep_id (právě uložená záloha) zůstává."""
    from cloudflare_d1 import get_d1_client
    d1 = get_d1_client()
    cond, args = "bus_id = ? AND spz = 'BACKUP' AND id != ?", [key, keep_id]
    info = d1.execute(f"SELECT COUNT(*) AS n, COUNT(DISTINCT depot_name) AS d FROM depot_history WHERE {cond}", args)
    print(f"[LOCAL DB] Kopie zálohy {key}: {info}", flush=True)
    if info and info[0]["n"] and info[0]["d"] == 1:
        d1.execute(f"DELETE FROM depot_history WHERE {cond}", args)

_last_web_visits_sync = 0.0

def _sync_web_visits_to_cloud(visits):
    # Záloha obsahuje vždy celý seznam, stačí ji odeslat jednou za 10 minut (smazání se odešle hned)
    global _last_web_visits_sync
    if visits and time.time() - _last_web_visits_sync < 600:
        return
    _last_web_visits_sync = time.time()
    def _do_sync():
        # 1. Trvalý GitHub Gist (prioritní, neomezený, 100% imunní vůči resetům Koyeb)
        _save_to_gist(web_visits=visits)

        # 2. Supabase / Turso (pouze pokud není zablokována kvótou)
        try:
            from main import is_supabase_restricted
            if is_supabase_restricted():
                return
        except Exception:
            pass
        try:
            from turso_db import is_turso_blocked
            if is_turso_blocked():
                return
        except Exception:
            pass

        try:
            db = _get_supabase_client()
            if not db:
                return
            val_json = json.dumps(visits[:1000], ensure_ascii=False)
            from cloudflare_d1 import get_d1_client
            if get_d1_client().is_read_blocked():
                return  # bez čtení by to vypadalo, že záloha neexistuje, a přidal by se další řádek
            res = db.table("depot_history").select("id").eq("bus_id", "SYSTEM_WEB_VISITS_BACKUP").limit(1).execute()
            if res.data:
                db.table("depot_history").update({"depot_name": val_json}).eq("id", res.data[0]["id"]).execute()
                _delete_backup_copies("SYSTEM_WEB_VISITS_BACKUP", res.data[0]["id"])
            else:
                db.table("depot_history").insert({
                    "bus_id": "SYSTEM_WEB_VISITS_BACKUP",
                    "spz": "BACKUP",
                    "depot_name": val_json,
                    "arrived_at": datetime.now().isoformat()
                }).execute()
        except Exception:
            pass
    threading.Thread(target=_do_sync, daemon=True).start()

_last_disappearances_sync = 0.0

def _sync_pvvd_disappearances_to_cloud(records):
    # Záloha obsahuje vždy celý seznam, stačí ji proto odeslat jednou za 30 minut (dřív při každém zmizení vozu)
    global _last_disappearances_sync
    if time.time() - _last_disappearances_sync < 1800:
        return
    _last_disappearances_sync = time.time()
    def _do_sync():
        # 1. Trvalý GitHub Gist
        _save_to_gist(pvvd_disappearances=records)

        # 2. Supabase
        try:
            from main import is_supabase_restricted
            if is_supabase_restricted():
                return
        except Exception:
            pass

        try:
            db = _get_supabase_client()
            if not db:
                return
            val_json = json.dumps(records[:500], ensure_ascii=False)
            from cloudflare_d1 import get_d1_client
            if get_d1_client().is_read_blocked():
                return  # bez čtení by to vypadalo, že záloha neexistuje, a přidal by se další řádek
            res = db.table("depot_history").select("id").eq("bus_id", "SYSTEM_PVVD_DISAPPEARANCES_BACKUP").limit(1).execute()
            if res.data:
                db.table("depot_history").update({"depot_name": val_json}).eq("id", res.data[0]["id"]).execute()
                _delete_backup_copies("SYSTEM_PVVD_DISAPPEARANCES_BACKUP", res.data[0]["id"])
            else:
                db.table("depot_history").insert({
                    "bus_id": "SYSTEM_PVVD_DISAPPEARANCES_BACKUP",
                    "spz": "BACKUP",
                    "depot_name": val_json,
                    "arrived_at": datetime.now().isoformat()
                }).execute()
        except Exception:
            pass
    threading.Thread(target=_do_sync, daemon=True).start()

def _restore_web_visits_if_empty(conn):
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM web_visits_local")
        cnt = cur.fetchone()[0]
        if cnt == 0:
            visits = []
            # 1. Zkus načíst trvalou zálohu z GitHub Gist (garantovaně přežije nový deploy na Koyeb!)
            try:
                gist_data = _load_from_gist()
                if gist_data and gist_data.get("web_visits"):
                    visits = gist_data["web_visits"]
                    print(f"[LOCAL DB] Načteno {len(visits)} webových návštěv z trvalého GitHub Gist úložiště", flush=True)
            except Exception as e_gist:
                print(f"[LOCAL DB] Chyba čtení návštěv z Gist: {e_gist}", flush=True)

            # 2. Zkus načíst ze Supabase (pokud není zablokována)
            if not visits:
                try:
                    from main import is_supabase_restricted
                    if not is_supabase_restricted():
                        db = _get_supabase_client()
                        if db:
                            res = db.table("depot_history").select("depot_name").eq("bus_id", "SYSTEM_WEB_VISITS_BACKUP").execute()
                            if res.data and res.data[0].get("depot_name"):
                                visits = json.loads(res.data[0]["depot_name"])
                except Exception:
                    visits = []

            # 3. Záložní čtení z lokálního souboru
            if not visits and os.path.exists(_WEB_VISITS_BACKUP_FILE):
                try:
                    with open(_WEB_VISITS_BACKUP_FILE, "r", encoding="utf-8") as f:
                        visits = json.load(f)
                except Exception:
                    visits = []

            if visits:
                for v in reversed(visits):
                    conn.execute("""
                        INSERT INTO web_visits_local (ip, country, visited_at)
                        VALUES (?, ?, ?)
                    """, (v.get("ip"), v.get("country"), v.get("visited_at")))
                conn.commit()
                # Ulož do lokálního souboru pro rychlý offline fallback
                try:
                    with open(_WEB_VISITS_BACKUP_FILE, "w", encoding="utf-8") as f:
                        json.dump(visits, f, ensure_ascii=False, indent=2)
                except Exception:
                    pass
                print(f"[LOCAL DB] Obnoveno {len(visits)} webových návštěv (z Gist/Supabase/zálohy)", flush=True)
    except Exception as e:
        print(f"[LOCAL DB] Chyba obnovy návštěv ze zálohy: {e}", flush=True)

def _restore_pvvd_disappearances_if_empty(conn):
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM pvvd_disappearances_local")
        cnt = cur.fetchone()[0]
        if cnt == 0:
            records = []
            # 1. Zkus načíst trvalou zálohu z GitHub Gist
            try:
                gist_data = _load_from_gist()
                if gist_data and gist_data.get("pvvd_disappearances"):
                    records = gist_data["pvvd_disappearances"]
                    print(f"[LOCAL DB] Načteno {len(records)} záznamů zmizení vozů z trvalého GitHub Gist úložiště", flush=True)
            except Exception as e_gist:
                print(f"[LOCAL DB] Chyba čtení zmizení z Gist: {e_gist}", flush=True)

            # 2. Zkus načíst ze Supabase
            if not records:
                try:
                    from main import is_supabase_restricted
                    if not is_supabase_restricted():
                        db = _get_supabase_client()
                        if db:
                            res = db.table("depot_history").select("depot_name").eq("bus_id", "SYSTEM_PVVD_DISAPPEARANCES_BACKUP").execute()
                            if res.data and res.data[0].get("depot_name"):
                                records = json.loads(res.data[0]["depot_name"])
                except Exception:
                    records = []

            # 3. Záložní čtení z lokálního souboru
            if not records and os.path.exists(_PVVD_DISAPPEARANCES_BACKUP_FILE):
                try:
                    with open(_PVVD_DISAPPEARANCES_BACKUP_FILE, "r", encoding="utf-8") as f:
                        records = json.load(f)
                except Exception:
                    records = []

            if records:
                for r in reversed(records):
                    conn.execute("""
                        INSERT INTO pvvd_disappearances_local (bus_id, spz, vehicle_type, line, destination, driver, lat, lng, nearest_stop, disappeared_at, status_reason)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        str(r.get("bus_id") or ''),
                        str(r.get("spz") or ''),
                        str(r.get("vehicle_type") or ''),
                        str(r.get("line") or ''),
                        str(r.get("destination") or ''),
                        str(r.get("driver") or ''),
                        float(r.get("lat") or 0),
                        float(r.get("lng") or 0),
                        str(r.get("nearest_stop") or ''),
                        str(r.get("disappeared_at") or ''),
                        str(r.get("status_reason") or 'Zmizel z mapy PVVD')
                    ))
                conn.commit()
                print(f"[LOCAL DB] Obnoveno {len(records)} záznamů zmizení vozů (z Gist/Supabase/zálohy)", flush=True)
    except Exception as e:
        print(f"[LOCAL DB] Chyba obnovy zmizení ze zálohy: {e}", flush=True)

def _restore_spz_metadata_if_empty(conn):
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM spz_metadata_local")
        cnt = cur.fetchone()[0]
        if cnt == 0:
            meta = {}
            # 1. Zkus načíst z Turso / Supabase settings
            try:
                from main import get_db
                db = get_db()
                if db:
                    res = db.table("settings").select("setting_value").eq("setting_key", "spz_metadata").execute()
                    if res.data and res.data[0].get("setting_value"):
                        meta = json.loads(res.data[0]["setting_value"])
            except Exception:
                pass
            # 2. Zkus načíst ze souboru spz_settings.json
            if not meta and os.path.exists("spz_settings.json"):
                try:
                    with open("spz_settings.json", "r", encoding="utf-8") as f:
                        d = json.load(f)
                        if "spz_metadata" in d and isinstance(d["spz_metadata"], dict):
                            meta = d["spz_metadata"]
                except Exception:
                    pass
            # 3. Zkus načíst z master backupu
            if not meta and os.path.exists("supabase_full_backup.json"):
                try:
                    with open("supabase_full_backup.json", "r", encoding="utf-8") as f:
                        fb = json.load(f)
                        raw_list = fb.get("tables", {}).get("local_spz_metadata_local", [])
                        for r in raw_list:
                            meta[r["spz_key"]] = r
                except Exception:
                    pass
            if meta:
                for k, v in meta.items():
                    conn.execute("""
                        INSERT OR REPLACE INTO spz_metadata_local (spz_key, spz_display, driver, note, updated_at, updated_by)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (
                        k,
                        v.get("spz", k),
                        v.get("driver", ""),
                        v.get("note", ""),
                        v.get("updated_at", ""),
                        v.get("updated_by", "Admin")
                    ))
                conn.commit()
                print(f"[LOCAL DB] Obnoveno {len(meta)} záznamů SPZ metadat (řidiči a poznámky) do lokální SQLite databáze", flush=True)
    except Exception as e:
        print(f"[LOCAL DB] Chyba obnovení spz_metadata: {e}", flush=True)

def local_log_web_visit(ip: str, country: str, visited_at: str):
    """Zaznamená návštěvu webu do lokální SQLite tabulky, JSON zálohy a synchronizuje do cloudu (Gist + Supabase)."""
    try:
        new_id = 0
        with _local_db_lock:
            with _get_local_conn() as conn:
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO web_visits_local (ip, country, visited_at)
                    VALUES (?, ?, ?)
                """, (ip, country, visited_at))
                new_id = cur.lastrowid
                conn.commit()

            visits = []
            if os.path.exists(_WEB_VISITS_BACKUP_FILE):
                try:
                    with open(_WEB_VISITS_BACKUP_FILE, "r", encoding="utf-8") as f:
                        visits = json.load(f)
                except Exception:
                    visits = []
            visits.insert(0, {"id": new_id, "ip": ip, "country": country, "visited_at": visited_at})
            visits = visits[:2000]
            try:
                with open(_WEB_VISITS_BACKUP_FILE, "w", encoding="utf-8") as f:
                    json.dump(visits, f, ensure_ascii=False, indent=2)
            except Exception:
                pass

        # Synchronizace do cloudu (Gist + Supabase asynchronně v pozadí)
        _sync_web_visits_to_cloud(visits)
    except Exception as e:
        pass

def local_get_web_visits(limit: int = 2000):
    """Vrátí historii návštěv webu z lokální SQLite tabulky nebo ze záložního JSONu."""
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                cur = conn.cursor()
                cur.execute("""
                    SELECT id, ip, country, visited_at
                    FROM web_visits_local
                    ORDER BY id DESC
                    LIMIT ?
                """, (limit,))
                rows = cur.fetchall()
                if rows:
                    return [{"id": r[0], "ip": r[1], "country": r[2], "visited_at": r[3]} for r in rows]
    except Exception as e:
        pass

    try:
        if os.path.exists(_WEB_VISITS_BACKUP_FILE):
            with open(_WEB_VISITS_BACKUP_FILE, "r", encoding="utf-8") as f:
                return json.load(f)[:limit]
    except Exception:
        pass
    return []

def local_clear_web_visits():
    """Vymaže lokální historii návštěv webu a vyčistí i v cloudu."""
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                conn.execute("DELETE FROM web_visits_local")
                conn.commit()
        if os.path.exists(_WEB_VISITS_BACKUP_FILE):
            with open(_WEB_VISITS_BACKUP_FILE, "w", encoding="utf-8") as f:
                json.dump([], f)
        _sync_web_visits_to_cloud([])
    except Exception as e:
        pass

def local_log_pvvd_disappearance(bus_id: str, spz: str, vehicle_type: str, line: str, destination: str, driver: str, lat: float, lng: float, nearest_stop: str, disappeared_at: str, status_reason: str):
    """Zaznamená přesný záznam o zmizení autobusu z PVVD mapy (do SQLite, JSONu, Gist a Supabase)."""
    try:
        entry = {
            "bus_id": str(bus_id or ''),
            "spz": str(spz or ''),
            "vehicle_type": str(vehicle_type or ''),
            "line": str(line or ''),
            "destination": str(destination or ''),
            "driver": str(driver or ''),
            "lat": float(lat or 0),
            "lng": float(lng or 0),
            "nearest_stop": str(nearest_stop or ''),
            "disappeared_at": str(disappeared_at or ''),
            "status_reason": str(status_reason or 'Zmizel z mapy PVVD')
        }
        with _local_db_lock:
            with _get_local_conn() as conn:
                conn.execute("""
                    INSERT INTO pvvd_disappearances_local (bus_id, spz, vehicle_type, line, destination, driver, lat, lng, nearest_stop, disappeared_at, status_reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (entry["bus_id"], entry["spz"], entry["vehicle_type"], entry["line"], entry["destination"], entry["driver"], entry["lat"], entry["lng"], entry["nearest_stop"], entry["disappeared_at"], entry["status_reason"]))
                conn.commit()

            records = []
            if os.path.exists(_PVVD_DISAPPEARANCES_BACKUP_FILE):
                try:
                    with open(_PVVD_DISAPPEARANCES_BACKUP_FILE, "r", encoding="utf-8") as f:
                        records = json.load(f)
                except Exception:
                    records = []
            records.insert(0, entry)
            records = records[:500]
            try:
                with open(_PVVD_DISAPPEARANCES_BACKUP_FILE, "w", encoding="utf-8") as f:
                    json.dump(records, f, ensure_ascii=False, indent=2)
            except Exception:
                pass

        _sync_pvvd_disappearances_to_cloud(records)
    except Exception:
        pass
    except Exception:
        pass

def local_get_pvvd_disappearances(limit: int = 100) -> list:
    """Vrátí historii zmizení autobusů z PVVD mapy."""
    try:
        with _local_db_lock:
            with _get_local_conn() as conn:
                cur = conn.cursor()
                cur.execute("""
                    SELECT id, bus_id, spz, vehicle_type, line, destination, driver, lat, lng, nearest_stop, disappeared_at, status_reason, created_at
                    FROM pvvd_disappearances_local
                    ORDER BY id DESC
                    LIMIT ?
                """, (limit,))
                rows = cur.fetchall()
                if rows:
                    return [
                        {
                            "id": r[0],
                            "bus_id": r[1],
                            "spz": r[2],
                            "vehicle_type": r[3],
                            "line": r[4],
                            "destination": r[5],
                            "driver": r[6],
                            "lat": r[7],
                            "lng": r[8],
                            "nearest_stop": r[9],
                            "disappeared_at": r[10],
                            "status_reason": r[11],
                            "created_at": r[12]
                        }
                        for r in rows
                    ]
    except Exception:
        pass

    try:
        if os.path.exists(_PVVD_DISAPPEARANCES_BACKUP_FILE):
            with open(_PVVD_DISAPPEARANCES_BACKUP_FILE, "r", encoding="utf-8") as f:
                return json.load(f)[:limit]
    except Exception:
        pass
    return []




# ═══════════════════════════════════════════════════════════════════════════════
# DEPOT HISTORY & SETTINGS LOKÁLNÍ OCHRANNÉ FUNKCE
# ═══════════════════════════════════════════════════════════════════════════════
def local_depot_history_upsert(depot_name: str, bus_id: str, spz: str, arrived_at: str, left_at: str = None, record_id: int = None, local_id: int = None) -> int:
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            res_id = local_id or record_id

            if left_at:
                # Odjezd vozu z vozovny
                updated = False
                if res_id:
                    cur.execute(
                        "UPDATE depot_history_local SET left_at=coalesce(?, left_at), depot_name=coalesce(?, depot_name) WHERE id=?",
                        (left_at, depot_name, res_id)
                    )
                    if cur.rowcount > 0:
                        updated = True
                if not updated and spz and spz not in ("Neznámá", "Neznama", "?", "", "None"):
                    cur.execute(
                        "UPDATE depot_history_local SET left_at=? WHERE spz=? AND left_at IS NULL",
                        (left_at, spz)
                    )
                    if cur.rowcount > 0:
                        updated = True
                    else:
                        cur.execute(
                            "UPDATE depot_history_local SET left_at=? WHERE id = (SELECT id FROM depot_history_local WHERE spz=? ORDER BY arrived_at DESC LIMIT 1)",
                            (left_at, spz)
                        )
                        if cur.rowcount > 0:
                            updated = True
                if not updated and bus_id:
                    cur.execute(
                        "UPDATE depot_history_local SET left_at=? WHERE bus_id=? AND left_at IS NULL",
                        (left_at, str(bus_id))
                    )
                    if cur.rowcount > 0:
                        updated = True
                if not updated:
                    cur.execute(
                        "INSERT INTO depot_history_local (depot_name, bus_id, spz, arrived_at, left_at) VALUES (?, ?, ?, ?, ?)",
                        (depot_name, str(bus_id), spz, arrived_at, left_at)
                    )
                    res_id = cur.lastrowid
                conn.commit()
                return res_id
            else:
                # Příjezd vozu do vozovny
                if res_id:
                    cur.execute(
                        "UPDATE depot_history_local SET depot_name=?, bus_id=?, spz=?, arrived_at=?, left_at=? WHERE id=?",
                        (depot_name, str(bus_id), spz, arrived_at, left_at, res_id)
                    )
                    if cur.rowcount > 0:
                        conn.commit()
                        return res_id

                if spz and spz not in ("Neznámá", "Neznama", "?", "", "None"):
                    cur.execute(
                        "UPDATE depot_history_local SET left_at=? WHERE spz=? AND left_at IS NULL",
                        (arrived_at, spz)
                    )
                elif bus_id:
                    cur.execute(
                        "UPDATE depot_history_local SET left_at=? WHERE bus_id=? AND left_at IS NULL",
                        (arrived_at, str(bus_id))
                    )

                cur.execute(
                    "INSERT INTO depot_history_local (depot_name, bus_id, spz, arrived_at, left_at) VALUES (?, ?, ?, ?, ?)",
                    (depot_name, str(bus_id), spz, arrived_at, left_at)
                )
                conn.commit()
                return cur.lastrowid
    except Exception as e:
        print(f"[LOCAL DB] Chyba zapisu depot_history_local: {e}", flush=True)
        return None

def local_depot_history_get(depot_name: str = None, spz: str = None, limit: int = 1000, sort_desc: bool = True) -> list:
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            query = "SELECT id, depot_name, bus_id, spz, arrived_at, left_at FROM depot_history_local WHERE spz != 'BACKUP'"
            args = []
            if depot_name:
                query += " AND depot_name = ?"
                args.append(depot_name)
            if spz:
                clean_s = spz.replace(" ", "").upper()
                query += " AND (spz LIKE ? OR REPLACE(UPPER(spz), ' ', '') LIKE ?)"
                args.extend([f"%{spz}%", f"%{clean_s}%"])
            order_dir = "DESC" if sort_desc else "ASC"
            query += f" ORDER BY arrived_at {order_dir} LIMIT {int(limit)}"
            cur.execute(query, args)
            rows = []
            for r in cur.fetchall():
                rows.append({
                    "id": r[0],
                    "depot_name": r[1],
                    "bus_id": r[2],
                    "spz": r[3],
                    "arrived_at": r[4],
                    "left_at": r[5]
                })
            return rows
    except Exception as e:
        print(f"[LOCAL DB] Chyba cteni depot_history_local: {e}", flush=True)
        return []

def local_depot_history_delete(record_id) -> bool:
    try:
        rid_str = str(record_id or "").strip()
        if not rid_str:
            return False
        with _local_db_lock:
            with _get_local_conn() as conn:
                if rid_str.isdigit():
                    rid_int = int(rid_str)
                    cur = conn.execute(
                        "DELETE FROM depot_history_local WHERE id = ?",
                        (rid_int,)
                    )
                else:
                    cur = conn.execute("DELETE FROM depot_history_local WHERE bus_id = ?", (rid_str,))
                conn.commit()
                return (cur.rowcount or 0) > 0
    except Exception as e:
        print(f"[LOCAL DB] Chyba mazani depot_history_local: {e}", flush=True)
        return False

def local_setting_set(key: str, value: str):
    try:
        with _get_local_conn() as conn:
            conn.execute("INSERT OR REPLACE INTO settings_local (setting_key, setting_value) VALUES (?, ?)", (key, str(value)))
            conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba zapisu setting_local: {e}", flush=True)

def local_setting_get(key: str, default=None):
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT setting_value FROM settings_local WHERE setting_key = ?", (key,))
            row = cur.fetchone()
            if row:
                return row[0]
    except Exception:
        pass
    return default


def _restore_depot_history_if_empty(conn):
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM depot_history_local")
        cnt = cur.fetchone()[0]
        if cnt == 0:
            dh_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "depot_history_backup.json")
            records = []
            if os.path.exists(dh_file):
                try:
                    with open(dh_file, "r", encoding="utf-8") as f:
                        records = json.load(f)
                except Exception:
                    records = []
            if records:
                for r in records:
                    conn.execute("""
                        INSERT INTO depot_history_local (depot_name, bus_id, spz, arrived_at, left_at)
                        VALUES (?, ?, ?, ?, ?)
                    """, (
                        r.get("depot_name"),
                        str(r.get("bus_id") or ""),
                        r.get("spz"),
                        r.get("arrived_at"),
                        r.get("left_at")
                    ))
                conn.commit()
                print(f"[LOCAL DB] Obnoveno {len(records)} zaznamu depot_history do lokalni SQLite tabulky depot_history_local", flush=True)
    except Exception as e:
        print(f"[LOCAL DB] Chyba obnoveni depot_history: {e}", flush=True)


def _restore_bus_history_if_empty(conn):
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM bus_history_local")
        cnt = cur.fetchone()[0]
        if cnt < 50:
            try:
                import turso_db
                tdb = turso_db.get_turso_db()
                if tdb:
                    res = tdb.execute_raw("SELECT * FROM bus_history ORDER BY id DESC LIMIT 500")
                    rows = res.data or []
                    if rows:
                        for r in rows:
                            conn.execute("""
                                INSERT OR IGNORE INTO bus_history_local (
                                    trip_id, bus_id, spz, spz_verified, linka, spoj_num, origin, destination,
                                    jr_link, start_scheduled, start_actual, end_actual, last_lat, last_lng,
                                    end_lat, end_lng, end_stop, status, created_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, (
                                r.get("trip_id"),
                                str(r.get("bus_id") or ""),
                                r.get("spz"),
                                1 if r.get("spz_verified") else 0,
                                r.get("linka"),
                                str(r.get("spoj_num") or (r.get("linka").split("/")[1].strip() if "/" in str(r.get("linka") or "") else "")),
                                r.get("origin") or "",
                                r.get("destination") or "",
                                r.get("jr_link"),
                                r.get("start_scheduled"),
                                r.get("start_actual"),
                                r.get("end_actual"),
                                r.get("last_lat"),
                                r.get("last_lng"),
                                r.get("end_lat"),
                                r.get("end_lng"),
                                r.get("end_stop") or "",
                                r.get("status"),
                                r.get("created_at"),
                                r.get("updated_at")
                            ))
                        conn.commit()
                        print(f"[LOCAL DB] Obnoveno {len(rows)} jizd z Turso DB do lokalni SQLite tabulky bus_history_local", flush=True)
            except Exception as e_t:
                print(f"[LOCAL DB] Turso sync bus_history error: {e_t}", flush=True)
    except Exception as e:
        print(f"[LOCAL DB] Chyba obnoveni bus_history: {e}", flush=True)


def _restore_depot_zones_if_empty(conn):
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM depot_zones_local")
        cnt = cur.fetchone()[0]
        if cnt == 0:
            dz_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "depot_zones_backup.json")
            if os.path.exists(dz_file):
                with open(dz_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                now_str = datetime.now().isoformat()
                for z in data:
                    poly_str = json.dumps(z.get("polygon", []), ensure_ascii=False) if isinstance(z.get("polygon"), list) else str(z.get("polygon", ""))
                    conn.execute("""
                        INSERT OR REPLACE INTO depot_zones_local (id, name, polygon, color, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                    """, (z.get("id"), z.get("name", "Vozovna"), poly_str, z.get("color", "#facc15"), now_str))
                conn.commit()
                print(f"[LOCAL DB] Obnoveno {len(data)} vozoven do lokalni SQLite tabulky depot_zones_local", flush=True)
    except Exception as e:
        print(f"[LOCAL DB] Chyba obnoveni depot_zones: {e}", flush=True)

def local_get_depot_zones() -> list:
    """Nacte vsechny definovane vozovny z lokalni SQLite databaze nebo zalozniho JSONu."""
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, name, polygon, color FROM depot_zones_local ORDER BY id")
            rows = []
            for r in cur.fetchall():
                poly = r[2]
                if isinstance(poly, str):
                    try:
                        poly = json.loads(poly)
                    except Exception:
                        pass
                rows.append({
                    "id": r[0],
                    "name": r[1],
                    "polygon": poly,
                    "color": r[3]
                })
            if rows:
                return rows
    except Exception as e:
        print(f"[LOCAL DB] Chyba cteni depot_zones_local: {e}", flush=True)

    # Fallback na depot_zones_backup.json
    dz_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "depot_zones_backup.json")
    if os.path.exists(dz_file):
        try:
            with open(dz_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []

def local_save_depot_zone(zone_id, name: str, polygon, color: str = "#facc15"):
    """Ulozi nebo aktualizuje vozovnu v lokalni SQLite databazi a zaloznim JSONu."""
    try:
        poly_str = json.dumps(polygon, ensure_ascii=False) if isinstance(polygon, list) else str(polygon)
        now_iso = datetime.now().isoformat()
        with _get_local_conn() as conn:
            if zone_id:
                conn.execute(
                    "INSERT OR REPLACE INTO depot_zones_local (id, name, polygon, color, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (int(zone_id), name, poly_str, color, now_iso)
                )
            else:
                conn.execute(
                    "INSERT INTO depot_zones_local (name, polygon, color, updated_at) VALUES (?, ?, ?, ?)",
                    (name, poly_str, color, now_iso)
                )
            conn.commit()

        # Zaroven aktualizujeme depot_zones_backup.json
        dz_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "depot_zones_backup.json")
        zones = local_get_depot_zones()
        if zones:
            with open(dz_file, "w", encoding="utf-8") as f:
                json.dump(zones, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[LOCAL DB] Chyba zapisu depot_zones_local: {e}", flush=True)

def local_delete_depot_zone(zone_id):
    """Smaze vozovnu z lokalni SQLite databaze a zalozniho JSONu."""
    try:
        with _get_local_conn() as conn:
            conn.execute("DELETE FROM depot_zones_local WHERE id = ?", (int(zone_id),))
            conn.commit()

        dz_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "depot_zones_backup.json")
        zones = local_get_depot_zones()
        with open(dz_file, "w", encoding="utf-8") as f:
            json.dump(zones, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[LOCAL DB] Chyba mazani depot_zones_local: {e}", flush=True)


def local_bus_history_upsert(record: dict):
    """Vloží nebo aktualizuje záznam jízdy/spoje v lokální SQLite databázi."""
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO bus_history_local (
                    trip_id, bus_id, spz, spz_verified, linka, spoj_num, origin, destination,
                    jr_link, start_scheduled, start_actual, end_actual, last_lat, last_lng,
                    end_lat, end_lng, end_stop, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trip_id) DO UPDATE SET
                    spz=coalesce(excluded.spz, bus_history_local.spz),
                    spz_verified=coalesce(excluded.spz_verified, bus_history_local.spz_verified),
                    linka=coalesce(excluded.linka, bus_history_local.linka),
                    spoj_num=coalesce(excluded.spoj_num, bus_history_local.spoj_num),
                    origin=coalesce(excluded.origin, bus_history_local.origin),
                    destination=coalesce(excluded.destination, bus_history_local.destination),
                    jr_link=coalesce(excluded.jr_link, bus_history_local.jr_link),
                    start_scheduled=coalesce(excluded.start_scheduled, bus_history_local.start_scheduled),
                    start_actual=coalesce(excluded.start_actual, bus_history_local.start_actual),
                    end_actual=coalesce(excluded.end_actual, bus_history_local.end_actual),
                    last_lat=coalesce(excluded.last_lat, bus_history_local.last_lat),
                    last_lng=coalesce(excluded.last_lng, bus_history_local.last_lng),
                    end_lat=coalesce(excluded.end_lat, bus_history_local.end_lat),
                    end_lng=coalesce(excluded.end_lng, bus_history_local.end_lng),
                    end_stop=coalesce(excluded.end_stop, bus_history_local.end_stop),
                    status=coalesce(excluded.status, bus_history_local.status),
                    updated_at=excluded.updated_at
            """, (
                record.get("trip_id"),
                str(record.get("bus_id") or ""),
                record.get("spz"),
                1 if record.get("spz_verified") else 0,
                record.get("linka"),
                str(record.get("spoj_num") or ""),
                record.get("origin"),
                record.get("destination"),
                record.get("jr_link"),
                record.get("start_scheduled"),
                record.get("start_actual"),
                record.get("end_actual"),
                record.get("last_lat"),
                record.get("last_lng"),
                record.get("end_lat"),
                record.get("end_lng"),
                record.get("end_stop"),
                record.get("status"),
                record.get("created_at"),
                record.get("updated_at")
            ))
            conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba local_bus_history_upsert: {e}", flush=True)


def local_bus_history_close(trip_id: str, end_actual: str, end_lat: float = None, end_lng: float = None, end_stop: str = None, status: str = None):
    """Uzavře aktivní jízdu v lokální SQLite databázi (konec linky, přepnutí na novou linku nebo ztráta signálu)."""
    if not trip_id:
        return
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE bus_history_local
                SET end_actual=?,
                    end_lat=coalesce(?, end_lat, last_lat),
                    end_lng=coalesce(?, end_lng, last_lng),
                    end_stop=coalesce(?, end_stop),
                    status=coalesce(?, status),
                    updated_at=CURRENT_TIMESTAMP
                WHERE trip_id=? AND (end_actual IS NULL OR end_actual = '')
            """, (end_actual, end_lat, end_lng, end_stop, status, trip_id))
            if cur.rowcount == 0:
                cur.execute("""
                    UPDATE bus_history_local
                    SET end_actual=coalesce(?, end_actual),
                        end_lat=coalesce(?, end_lat, last_lat),
                        end_lng=coalesce(?, end_lng, last_lng),
                        end_stop=coalesce(?, end_stop),
                        status=coalesce(?, status),
                        updated_at=CURRENT_TIMESTAMP
                    WHERE trip_id=?
                """, (end_actual, end_lat, end_lng, end_stop, status, trip_id))
            conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba local_bus_history_close: {e}", flush=True)


def local_bus_history_get(spz: str = None, limit: int = 100) -> list:
    """Vrací jízdy z lokální SQLite databáze seřazené od nejnovějších."""
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            if spz:
                clean_s = spz.replace(" ", "").upper()
                cur.execute("""
                    SELECT trip_id, bus_id, spz, spz_verified, linka, spoj_num, origin, destination,
                           jr_link, start_scheduled, start_actual, end_actual, last_lat, last_lng,
                           end_lat, end_lng, end_stop, status, created_at, updated_at
                    FROM bus_history_local
                    WHERE REPLACE(UPPER(spz), ' ', '') LIKE ?
                    ORDER BY created_at DESC
                    LIMIT ?
                """, (f"%{clean_s}%", limit))
            else:
                cur.execute("""
                    SELECT trip_id, bus_id, spz, spz_verified, linka, spoj_num, origin, destination,
                           jr_link, start_scheduled, start_actual, end_actual, last_lat, last_lng,
                           end_lat, end_lng, end_stop, status, created_at, updated_at
                    FROM bus_history_local
                    ORDER BY created_at DESC
                    LIMIT ?
                """, (limit,))
            rows = []
            cols = ["trip_id", "bus_id", "spz", "spz_verified", "linka", "spoj_num", "origin", "destination",
                    "jr_link", "start_scheduled", "start_actual", "end_actual", "last_lat", "last_lng",
                    "end_lat", "end_lng", "end_stop", "status", "created_at", "updated_at"]
            for r in cur.fetchall():
                rows.append(dict(zip(cols, r)))
            return rows
    except Exception as e:
        print(f"[LOCAL DB] Chyba local_bus_history_get: {e}", flush=True)
        return []


# ═══════════════════════════════════════════════════════════════════════════════
# D1 ASYNCHRONOUS SYNC QUEUE (Vyrovnávací paměť pro zápisy do Cloudflare D1)
# ═══════════════════════════════════════════════════════════════════════════════

def local_d1_queue_push(table_name: str, action: str, payload: dict) -> int:
    """Uloží zápisovou operaci do vyrovnávací fronty SQLite pro pozdější odeslání do Cloudflare D1."""
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO d1_sync_queue (table_name, action, payload, created_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                (table_name, action, json.dumps(payload, ensure_ascii=False))
            )
            conn.commit()
            return cur.lastrowid
    except Exception as e:
        print(f"[LOCAL DB] Chyba local_d1_queue_push: {e}", flush=True)
        return 0

def local_d1_queue_pop(limit: int = 20) -> list:
    """Vrátí dávku čekajících zápisů z fronty d1_sync_queue seřazenou podle id vzestupně."""
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, table_name, action, payload, retry_count, created_at FROM d1_sync_queue ORDER BY id ASC LIMIT ?",
                (int(limit),)
            )
            rows = []
            for r in cur.fetchall():
                try:
                    p = json.loads(r[3])
                except Exception:
                    p = {}
                rows.append({
                    "id": r[0],
                    "table_name": r[1],
                    "action": r[2],
                    "payload": p,
                    "retry_count": r[4],
                    "created_at": r[5]
                })
            return rows
    except Exception as e:
        print(f"[LOCAL DB] Chyba local_d1_queue_pop: {e}", flush=True)
        return []

def local_d1_queue_delete(ids: list):
    """Odstraní úspěšně zpracované položky z d1_sync_queue."""
    if not ids:
        return
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            placeholders = ",".join(["?" for _ in ids])
            cur.execute(f"DELETE FROM d1_sync_queue WHERE id IN ({placeholders})", [int(x) for x in ids])
            conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba local_d1_queue_delete: {e}", flush=True)

def local_d1_queue_inc_retry(ids: list):
    """Zvýší retry_count položek, pokud se odeslání nezdařilo."""
    if not ids:
        return
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            placeholders = ",".join(["?" for _ in ids])
            cur.execute(f"UPDATE d1_sync_queue SET retry_count = retry_count + 1 WHERE id IN ({placeholders})", [int(x) for x in ids])
            conn.commit()
    except Exception as e:
        print(f"[LOCAL DB] Chyba local_d1_queue_inc_retry: {e}", flush=True)

def local_d1_queue_count() -> int:
    """Vrátí počet čekajících operací ve frontě d1_sync_queue."""
    try:
        with _get_local_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM d1_sync_queue")
            row = cur.fetchone()
            return row[0] if row else 0
    except Exception:
        return 0

