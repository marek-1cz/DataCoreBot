# cloudflare_d1.py
# Cloudflare D1 Client pro DataCoreBot
# Dynamické řízení rozpočtu (budget pacing), ochrana před překročením limitu (100k writes / 5M reads),
# asynchronní záložní SQLite fronta (d1_sync_queue) a inteligentní circuit breaker.

import urllib.request
import urllib.error
import json
import threading
import time
import os
from datetime import datetime, timezone, timedelta


def _pace_limit(max_daily: int, hour_utc: int, extra: int) -> int:
    """Povolený kumulativní objem do dané UTC hodiny.
    Dřív čistě poměrné (v 01:00 UTC jen ~11 % denního limitu) → noční/ranní špička po půlnočním resetu
    (obnova cache, odeslání bufferů) zbytečně zablokovala D1 ve 2:00 místního času, přestože denní limit byl daleko.
    Nově: pevná rezerva 30 % denního limitu už od rána + poměrné navyšování; denní strop zůstává beze změny."""
    prorata = int((hour_utc + 1) * (max_daily / 24.0) * 1.15) + extra
    floor_ = int(max_daily * 0.30)
    return min(max_daily, max(prorata, floor_))


class D1BudgetExceeded(Exception):
    """Výjimka vyvolaná když D1 budget protection blokuje operaci."""
    def __init__(self, operation: str, tier: int, message: str = None):
        self.operation = operation
        self.tier = tier
        self.message = message or f"Databázová operace '{operation}' zamítnuta — D1 v Tier {tier} režimu"
        super().__init__(self.message)

# BEZPEČNOST: přístupový token už NENÍ součástí zdrojového kódu. Nastav env proměnnou CF_D1_TOKEN (Koyeb -> Environment).
CF_D1_TOKEN = os.environ.get("CF_D1_TOKEN") or ""
if not CF_D1_TOKEN:
    print("[SECURITY] CF_D1_TOKEN není nastaven – Cloudflare D1 nebude fungovat (aplikace poběží z lokální SQLite zálohy).", flush=True)
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID") or "0752a840edd6e7f0c989d1b83b8f96a9"
CF_D1_DATABASE_ID = os.environ.get("CF_D1_DATABASE_ID") or "698741df-7cba-4024-8f34-928950a804bc"

_D1_ENDPOINT = (
    f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}"
    f"/d1/database/{CF_D1_DATABASE_ID}/query"
)

import re

# Bezpečné denní stropy (Cloudflare Free Tier má 100k zápisů a 5M čtení)
D1_FREE_DAILY_WRITES = 100_000
D1_FREE_DAILY_READS = 5_000_000
TIER1_WRITE_THRESHOLD = 45_000     # 45 % -> varování + prodloužení intervalů (dřív 60 %, což bylo pozdě)
TIER1_READ_THRESHOLD = 2_250_000   # 45 % -> varování + prodloužení intervalů
MAX_DAILY_WRITES = 75_000          # 75 % -> nouzový režim + DM/log/email (blokuje vše kromě základu)
MAX_DAILY_READS = 3_600_000        # 72 % -> nouzový režim + DM/log/email (před 78 % limitem Cloudflare)
ESSENTIAL_RESERVE_WRITES = 98_000  # 98 % -> tvrdý strop i pro základní účty/mapu
ESSENTIAL_RESERVE_READS = 4_900_000
BUDGET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "d1_budget.json")

# Základní tabulky nutné pro účty, přihlášení a základní funkčnost mapy v nouzovém režimu (Tier 2)
ESSENTIAL_D1_TABLES = frozenset({
    "users",
    "app_sessions",
    "settings",
    "software_versions",
    "supporters",
    "spz_registry",
    "community_routes",
    "community_audio",
})

_last_alerts = {
    "hourly_write_90": None,        # (date_utc, hour_utc)
    "hourly_write_exceeded": None,  # (date_utc, hour_utc)
    "daily_write_90": None,         # date_utc
    "daily_write_exceeded": None,   # date_utc
    "hourly_read_90": None,         # (date_utc, hour_utc)
    "hourly_read_exceeded": None,   # (date_utc, hour_utc)
    "daily_read_90": None,          # date_utc
    "daily_read_exceeded": None,    # date_utc
    "circuit_breaker_read": None,   # (date_utc, hour_utc)
    "circuit_breaker_write": None,  # (date_utc, hour_utc)
    "tier1_warning": None,          # date_utc
    "tier2_survival": None,         # date_utc
}


def is_essential_d1_table(table_name: str) -> bool:
    if not table_name:
        return False
    return str(table_name).strip().strip('"').strip("'").lower() in ESSENTIAL_D1_TABLES


def is_essential_d1_sql(sql: str) -> bool:
    if not sql:
        return False
    m = re.search(
        r'\b(?:FROM|INTO|UPDATE|REPLACE\s+INTO)\s+["\']?([a-zA-Z0-9_]+)["\']?',
        sql,
        re.IGNORECASE,
    )
    if not m:
        return False
    return m.group(1).lower() in ESSENTIAL_D1_TABLES


_D1_HEAVY_DEFER_TABLES = frozenset({
    "bus_trips",
    "depot_history",
    "stats_lines",
    "stats_stops",
    "user_stats_lines",
    "user_stats_stops",
    "download_logs",
    "page_visits",
    "read_messages",
    "feedback",
})


def is_heavy_defer_d1_sql(sql: str) -> bool:
    if not sql:
        return False
    m = re.search(
        r'\b(?:FROM|INTO|UPDATE|REPLACE\s+INTO)\s+["\']?([a-zA-Z0-9_]+)["\']?',
        sql,
        re.IGNORECASE,
    )
    if not m:
        return False
    return m.group(1).lower() in _D1_HEAVY_DEFER_TABLES


def _send_budget_alert(level: str, title: str, description: str, color=0xf59e0b, tier: int = 0, stats: dict = None):
    """Zaznamená alert o budgetu do systémového logu i na Discord (asynchronně, v Tier 2 také DM + email)."""
    import sys
    try:
        im = sys.modules.get("interaktivnimapa")
        if im and hasattr(im, "sys_log"):
            im.sys_log(f"[D1 BUDGET {level.upper()}] {title} - {description}")
        else:
            print(f"[D1 BUDGET {level.upper()}] {title} - {description}", flush=True)
    except Exception:
        print(f"[D1 BUDGET {level.upper()}] {title} - {description}", flush=True)

    def _dispatch():
        try:
            main_mod = sys.modules.get("main") or sys.modules.get("__main__")
            if not main_mod:
                return
            if tier >= 1 and hasattr(main_mod, "send_d1_quota_alert"):
                main_mod.send_d1_quota_alert(tier, title, description, stats=stats)
            elif hasattr(main_mod, "send_log"):
                main_mod.send_log(f"📊 Databáze D1: {title}", description, color=color, channel_name="🖥️・datacore-logs")
        except Exception as e_ds:
            print(f"[D1 BUDGET DISCORD ERR] {e_ds}", flush=True)

    threading.Thread(target=_dispatch, daemon=True, name="D1AlertDispatch").start()


class D1BudgetTracker:
    """Sleduje a řídí denní spotřebu D1 operací s rozvržením do hodin (hourly pacing) a dvoustupňovou pojistkou."""

    def __init__(self):
        self._lock = threading.RLock()
        self.data = {
            "date_utc": "",
            "rows_written": 0,
            "rows_read": 0,
            "write_blocked_until": 0.0,
            "read_blocked_until": 0.0,
            "by_table": {},
            "hourly": {},
        }
        self._last_tier = 0  # Track previous tier for change notifications
        self._load()

    def _today_utc(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _load(self):
        try:
            if os.path.exists(BUDGET_FILE):
                with open(BUDGET_FILE, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                if saved.get("date_utc") == self._today_utc():
                    self.data.update(saved)
                    now_ts = time.time()
                    if self.data.get("read_blocked_until", 0.0) > now_ts:
                        if self.data.get("write_blocked_until", 0.0) < self.data["read_blocked_until"]:
                            self.data["write_blocked_until"] = self.data["read_blocked_until"]
                            self._save_unlocked()
                else:
                    self._reset()
            else:
                self._reset()
        except Exception:
            self._reset()

    def _archive_previous_day(self):
        """Před resetem uloží souhrn předchozího dne (pro srovnání v denním reportu)."""
        prev = getattr(self, "_prev_snapshot", None)
        if prev and prev.get("date_utc") and prev.get("date_utc") != self._today_utc():
            hist_file = os.path.join(os.path.dirname(BUDGET_FILE), "d1_history.json")
            hist = {}
            if os.path.exists(hist_file):
                with open(hist_file, "r", encoding="utf-8") as f:
                    hist = json.load(f)
            hist[prev["date_utc"]] = {k: prev.get(k) for k in ("rows_written", "rows_read", "by_table", "hourly")}
            for k in sorted(hist.keys())[:-30]:
                hist.pop(k, None)
            with open(hist_file, "w", encoding="utf-8") as f:
                json.dump(hist, f)

    def record_detail(self, table: str, reads: int = 0, writes: int = 0):
        """Eviduje, která tabulka a v které hodině spotřebovala kvótu (podklad pro denní report a doporučení)."""
        try:
            tbl = (table or "?").lower()
            hr = str(datetime.now(timezone.utc).hour)
            with self._lock:
                bt = self.data.setdefault("by_table", {})
                e = bt.setdefault(tbl, [0, 0])
                e[0] += int(reads or 0); e[1] += int(writes or 0)
                hh = self.data.setdefault("hourly", {})
                h = hh.setdefault(hr, [0, 0])
                h[0] += int(reads or 0); h[1] += int(writes or 0)
                self._prev_snapshot = dict(self.data)
        except Exception:
            pass

    def unblock(self):
        with self._lock:
            self.data["read_blocked_until"] = 0.0
            self.data["write_blocked_until"] = 0.0
            self._save_unlocked()

    def _reset(self):
        self.data = {
            "date_utc": self._today_utc(),
            "rows_written": 0,
            "rows_read": 0,
            "write_blocked_until": 0.0,
            "read_blocked_until": 0.0,
            "by_table": {},
            "hourly": {},
        }
        try:
            self._archive_previous_day()
        except Exception:
            pass
        self._save_unlocked()

    def _save_unlocked(self):
        try:
            with open(BUDGET_FILE, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2)
        except Exception:
            pass

    def check_reset(self):
        with self._lock:
            if self.data.get("date_utc") != self._today_utc():
                self._reset()

    def get_protection_tier(self) -> int:
        """0 = normální provoz, 1 = varování/zpomalení (>=65 %), 2 = nouzový režim (>=85 % nebo blokace)."""
        self.check_reset()
        now = time.time()
        with self._lock:
            written = self.data.get("rows_written", 0)
            reads = self.data.get("rows_read", 0)
            if (
                written >= MAX_DAILY_WRITES
                or reads >= MAX_DAILY_READS
                or now < self.data.get("write_blocked_until", 0.0)
                or now < self.data.get("read_blocked_until", 0.0)
            ):
                return 2
            if written >= TIER1_WRITE_THRESHOLD or reads >= TIER1_READ_THRESHOLD:
                return 1
            return 0

    def _check_tier_alerts(self):
        date_today = self._today_utc()
        written = self.data.get("rows_written", 0)
        reads = self.data.get("rows_read", 0)
        now = time.time()
        stats = {
            "date_utc": date_today,
            "rows_written": written,
            "rows_read": reads,
            "write_pct": round((written / D1_FREE_DAILY_WRITES) * 100, 1),
            "read_pct": round((reads / D1_FREE_DAILY_READS) * 100, 1),
        }
        is_tier2 = (
            written >= MAX_DAILY_WRITES
            or reads >= MAX_DAILY_READS
            or now < self.data.get("write_blocked_until", 0.0)
            or now < self.data.get("read_blocked_until", 0.0)
        )
        current_tier = 2 if is_tier2 else (1 if (written >= TIER1_WRITE_THRESHOLD or reads >= TIER1_READ_THRESHOLD) else 0)
        
        # Detect tier change and notify
        if current_tier != self._last_tier:
            if current_tier == 2:
                _send_budget_alert(
                    "critical",
                    "🔴 NOUZOVÝ REŽIM D1 (Tier 2) — Omezený provoz",
                    (
                        f"Databáze překročila ochranný limit a vstoupila do **Tier 2 (nouzový režim)**.\n"
                        f"• Zápisy: **{written:,} / {D1_FREE_DAILY_WRITES:,}** ({stats['write_pct']} %)\n"
                        f"• Čtení: **{reads:,} / {D1_FREE_DAILY_READS:,}** ({stats['read_pct']} %)\n\n"
                        f"⚠️ Nekritické operace (statistiky, logy, historie) jsou pozastaveny.\n"
                        f"✅ Základní účty, mapa a komunitní linky běží normálně.\n"
                        f"🔄 Obnovení očekáváno o 00:00 UTC."
                    ),
                    color=0xdc2626,
                    tier=2,
                    stats=stats,
                )
            elif current_tier == 1:
                _send_budget_alert(
                    "warning",
                    "🟡 ŠETRNÝ REŽIM D1 (Tier 1) — Zpomaleno",
                    (
                        f"Databáze se blíží limitům a vstoupila do **Tier 1 (šetrný režim)**.\n"
                        f"• Zápisy: **{written:,} / {D1_FREE_DAILY_WRITES:,}** ({stats['write_pct']} %)\n"
                        f"• Čtení: **{reads:,} / {D1_FREE_DAILY_READS:,}** ({stats['read_pct']} %)\n\n"
                        f"📉 Prodlužovány intervaly zápisů, omezují se statistiky.\n"
                        f"✅ Všechny uživatelské operace (linky, mapy, notifikace) fungují."
                    ),
                    color=0xf59e0b,
                    tier=1,
                    stats=stats,
                )
            elif current_tier == 0 and self._last_tier > 0:
                _send_budget_alert(
                    "info",
                    "🟢 DATABÁZE D1 ZPĚT V NORMÁLNÍM REŽIMU (Tier 0)",
                    (
                        f"Využití databáze kleslo pod varovné hranice. Systém je zpět v plném režimu.\n"
                        f"• Zápisy: **{written:,} / {D1_FREE_DAILY_WRITES:,}** ({stats['write_pct']} %)\n"
                        f"• Čtení: **{reads:,} / {D1_FREE_DAILY_READS:,}** ({stats['read_pct']} %)\n\n"
                        f"✅ Všechny operace běží bez omezení.\n"
                        f"📊 Statistiky a logování obnoveno."
                    ),
                    color=0x10b981,
                    tier=0,
                    stats=stats,
                )
            self._last_tier = current_tier

    def can_read(self, essential: bool = False) -> bool:
        self.check_reset()
        now = time.time()
        with self._lock:
            reads = self.data.get("rows_read", 0)
            self._check_read_budget_alerts(reads)
            self._check_tier_alerts()
            if now < self.data.get("read_blocked_until", 0.0):
                # Tvrdá blokace od Cloudflare API -> blokovat vše; při lokálním dosažení 85% nechat základ do 98%
                if self.data.get("cf_read_hard_blocked", False):
                    return False
                return bool(essential and reads < ESSENTIAL_RESERVE_READS)
            if essential:
                return reads < ESSENTIAL_RESERVE_READS
            if reads >= MAX_DAILY_READS:
                return False

            # Hourly pacing: rozvržení povoleného budgetu čtení napříč 24 hodinami
            hour_utc = datetime.now(timezone.utc).hour
            hourly_budget = MAX_DAILY_READS / 24.0
            allowed_now = _pace_limit(MAX_DAILY_READS, hour_utc, 40_000)
            if reads >= allowed_now:
                return False
            return True

    def _check_read_budget_alerts(self, reads: int):
        hour_utc = datetime.now(timezone.utc).hour
        date_today = self._today_utc()
        hourly_budget = MAX_DAILY_READS / 24.0
        allowed_now = _pace_limit(MAX_DAILY_READS, hour_utc, 40_000)

        # 1. Varování na 90 % hodinové pojistky čtení
        if reads >= int(allowed_now * 0.9) and reads < allowed_now:
            if _last_alerts.get("hourly_read_90") != (date_today, hour_utc):
                _last_alerts["hourly_read_90"] = (date_today, hour_utc)
                pct = int((reads / allowed_now) * 100) if allowed_now > 0 else 90
                _send_budget_alert(
                    "warning",
                    f"Blíží se hodinový limit čtení D1 ({pct} %)",
                    f"Přečteno **{reads:,}** z povolených **{allowed_now:,}** řádků pro hodinu {hour_utc}:00 UTC. Zbývá méně než 10 % do dočasného přepnutí na lokální SQLite DB.",
                    color=0xf59e0b
                )

        # 2. Překročení 100 % hodinové pojistky čtení
        if reads >= allowed_now:
            if _last_alerts.get("hourly_read_exceeded") != (date_today, hour_utc):
                _last_alerts["hourly_read_exceeded"] = (date_today, hour_utc)
                _send_budget_alert(
                    "exceeded",
                    "Překročena hodinová pojistka čtení D1",
                    f"Dosaženo **{reads:,}** / **{allowed_now:,}** řádků pro hodinu {hour_utc}:00 UTC. Další čtení je do konce hodiny pozastaveno a obsluhováno z lokální SQLite DB a mezipaměti, aby se ušetřila denní kvóta 5M.",
                    color=0xef4444
                )

        # 3. Varování na 90 % celkového denního bezpečného limitu čtení (4M)
        if reads >= int(MAX_DAILY_READS * 0.9) and reads < MAX_DAILY_READS:
            if _last_alerts.get("daily_read_90") != date_today:
                _last_alerts["daily_read_90"] = date_today
                _send_budget_alert(
                    "warning",
                    "Dosaženo 90 % celodenní kvóty čtení D1",
                    f"Dnes přečteno **{reads:,}** / **{MAX_DAILY_READS:,}** řádků. Do nočního resetu (00:00 UTC) zbývá málo operací.",
                    color=0xf59e0b
                )

        # 4. Celodenní limit čtení vyčerpán (100 %)
        if reads >= MAX_DAILY_READS:
            if _last_alerts.get("daily_read_exceeded") != date_today:
                _last_alerts["daily_read_exceeded"] = date_today
                _send_budget_alert(
                    "critical",
                    "Vyčerpán bezpečný denní limit čtení D1 (100 %)",
                    f"Dnes přečteno **{reads:,}** řádků. Čtení z D1 je zcela pozastaveno a přepnuto na lokální SQLite.",
                    color=0xdc2626
                )

    def _check_budget_alerts(self, written: int):
        hour_utc = datetime.now(timezone.utc).hour
        date_today = self._today_utc()
        hourly_budget = MAX_DAILY_WRITES / 24.0
        allowed_now = _pace_limit(MAX_DAILY_WRITES, hour_utc, 1500)

        # 1. Varování na 90 % hodinové pojistky zápisů
        if written >= int(allowed_now * 0.9) and written < allowed_now:
            if _last_alerts.get("hourly_write_90") != (date_today, hour_utc):
                _last_alerts["hourly_write_90"] = (date_today, hour_utc)
                pct = int((written / allowed_now) * 100) if allowed_now > 0 else 90
                _send_budget_alert(
                    "warning",
                    f"Blíží se hodinový limit zápisů D1 ({pct} %)",
                    f"Využito **{written:,}** z povolených **{allowed_now:,}** řádků pro hodinu {hour_utc}:00 UTC. Zbývá méně než 10 % do aktivace úsporné SQLite fronty.",
                    color=0xf59e0b
                )

        # 2. Překročení 100 % hodinové pojistky zápisů (odkládání do SQLite fronty)
        if written >= allowed_now:
            if _last_alerts.get("hourly_write_exceeded") != (date_today, hour_utc):
                _last_alerts["hourly_write_exceeded"] = (date_today, hour_utc)
                _send_budget_alert(
                    "exceeded",
                    "Překročena hodinová pojistka zápisů D1",
                    f"Dosaženo **{written:,}** / **{allowed_now:,}** řádků pro hodinu {hour_utc}:00 UTC. Další zápisy se ukládají do lokální SQLite fronty (`d1_sync_queue`), aby Cloudflare D1 nevyčerpal denní limit 100k.",
                    color=0xef4444
                )

        # 3. Varování na 90 % celkového denního bezpečného limitu zápisů (85k)
        if written >= int(MAX_DAILY_WRITES * 0.9) and written < MAX_DAILY_WRITES:
            if _last_alerts.get("daily_write_90") != date_today:
                _last_alerts["daily_write_90"] = date_today
                _send_budget_alert(
                    "warning",
                    "Dosaženo 90 % celodenní kvóty zápisů D1",
                    f"Celkem dnes zapsáno **{written:,}** / **{MAX_DAILY_WRITES:,}** řádků. Do nočního resetu (00:00 UTC) zbývá málo operací.",
                    color=0xf59e0b
                )

        # 4. Celodenní limit zápisů vyčerpán (100 %)
        if written >= MAX_DAILY_WRITES:
            if _last_alerts.get("daily_write_exceeded") != date_today:
                _last_alerts["daily_write_exceeded"] = date_today
                _send_budget_alert(
                    "critical",
                    "Vyčerpán bezpečný denní limit zápisů D1 (100 %)",
                    f"Dnes zapsáno **{written:,}** řádků. Zápisy do D1 jsou zcela pozastaveny a přepnuty do lokální SQLite.",
                    color=0xdc2626
                )

    def can_write(self, essential: bool = False) -> bool:
        self.check_reset()
        now = time.time()
        with self._lock:
            written = self.data.get("rows_written", 0)
            self._check_budget_alerts(written)
            self._check_tier_alerts()
            if now < self.data.get("write_blocked_until", 0.0):
                if self.data.get("cf_write_hard_blocked", False):
                    return False
                return bool(essential and written < ESSENTIAL_RESERVE_WRITES)
            if essential:
                return written < ESSENTIAL_RESERVE_WRITES
            if written >= MAX_DAILY_WRITES:
                return False

            # Hourly pacing: rozvržení povoleného budgetu napříč 24 hodinami dne
            hour_utc = datetime.now(timezone.utc).hour
            hourly_budget = MAX_DAILY_WRITES / 24.0
            allowed_now = _pace_limit(MAX_DAILY_WRITES, hour_utc, 1500)
            if written >= allowed_now:
                return False
            return True

    def merge_detail(self, by_table=None, hourly=None):
        with self._lock:
            bt = self.data.setdefault("by_table", {})
            for k, v in (by_table or {}).items():
                cur = bt.setdefault(k, [0, 0])
                cur[0] = max(cur[0], int(v[0])); cur[1] = max(cur[1], int(v[1]))
            hh = self.data.setdefault("hourly", {})
            for k, v in (hourly or {}).items():
                cur = hh.setdefault(str(k), [0, 0])
                cur[0] = max(cur[0], int(v[0])); cur[1] = max(cur[1], int(v[1]))

    def merge_external_totals(self, reads: int = 0, writes: int = 0, date_utc: str = None, tier1_alerted: bool = False, tier2_alerted: bool = False, emit_alerts: bool = True):
        """Sloučí reálná data z perzistentního úložiště / Cloudflare API (bere maximum za UTC den)."""
        self.check_reset()
        today = self._today_utc()
        if date_utc and date_utc != today:
            return
        with self._lock:
            changed = False
            if reads and int(reads) > self.data.get("rows_read", 0):
                self.data["rows_read"] = int(reads)
                changed = True
            if writes and int(writes) > self.data.get("rows_written", 0):
                self.data["rows_written"] = int(writes)
                changed = True
            if tier1_alerted and _last_alerts.get("tier1_warning") != today:
                _last_alerts["tier1_warning"] = today
            if tier2_alerted and _last_alerts.get("tier2_survival") != today:
                _last_alerts["tier2_survival"] = today
            if changed:
                self._save_unlocked()
            if emit_alerts:
                self._check_read_budget_alerts(self.data.get("rows_read", 0))
                self._check_budget_alerts(self.data.get("rows_written", 0))
                self._check_tier_alerts()

    def record_write(self, count: int = 1):
        self.check_reset()
        with self._lock:
            self.data["rows_written"] = self.data.get("rows_written", 0) + max(1, count)
            self._save_unlocked()
            self._check_budget_alerts(self.data["rows_written"])
            self._check_tier_alerts()

    def record_read(self, count: int = 1):
        self.check_reset()
        with self._lock:
            self.data["rows_read"] = self.data.get("rows_read", 0) + max(1, count)
            self._save_unlocked()
            self._check_read_budget_alerts(self.data["rows_read"])
            self._check_tier_alerts()

    def block_read_until(self, ts: float, reason: str = "vyčerpán limit čtení", hard: bool = False):
        with self._lock:
            self.data["read_blocked_until"] = ts
            if hard:
                self.data["cf_read_hard_blocked"] = True
            self._save_unlocked()
            self._check_tier_alerts()
        hour_utc = datetime.now(timezone.utc).hour
        date_today = self._today_utc()
        if _last_alerts.get("circuit_breaker_read") != (date_today, hour_utc):
            _last_alerts["circuit_breaker_read"] = (date_today, hour_utc)
            until_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%H:%M:%S UTC')
            _send_budget_alert(
                "circuit_breaker",
                "Aktivován circuit breaker čtení D1",
                f"Čtení z D1 blokováno do **{until_str}** (Důvod: {reason}). Veškeré dotazy obsluhuje lokální SQLite DB.",
                color=0xef4444
            )

    def block_write_until(self, ts: float, reason: str = "vyčerpán limit zápisů", hard: bool = False):
        with self._lock:
            self.data["write_blocked_until"] = ts
            if hard:
                self.data["cf_write_hard_blocked"] = True
            self._save_unlocked()
            self._check_tier_alerts()
        hour_utc = datetime.now(timezone.utc).hour
        date_today = self._today_utc()
        if _last_alerts.get("circuit_breaker_write") != (date_today, hour_utc):
            _last_alerts["circuit_breaker_write"] = (date_today, hour_utc)
            until_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%H:%M:%S UTC')
            _send_budget_alert(
                "circuit_breaker",
                "Aktivován circuit breaker zápisů D1",
                f"Zápisy blokovány do **{until_str}** (Důvod: {reason}). Zápisy se ukládají do lokální fronty d1_sync_queue.",
                color=0xef4444
            )

    def check_initial_cb_alert(self):
        """Zkontroluje při inicializaci, zda nebyl aktivní circuit breaker bez odeslaného alertu."""
        now = time.time()
        with self._lock:
            rb = self.data.get("read_blocked_until", 0.0)
            hour_utc = datetime.now(timezone.utc).hour
            date_today = self._today_utc()
            if rb > now and _last_alerts.get("circuit_breaker_read") != (date_today, hour_utc):
                _last_alerts["circuit_breaker_read"] = (date_today, hour_utc)
                until_str = datetime.fromtimestamp(rb, tz=timezone.utc).strftime('%H:%M:%S UTC')
                _send_budget_alert(
                    "circuit_breaker",
                    "Aktivní circuit breaker D1 (kód 7500)",
                    f"Čtení z Cloudflare D1 je pozastaveno do **{until_str}** z důvodu vyčerpání limitu 5M čtení. Veškeré čtení i zápisy jsou přesměrovány na lokální SQLite databázi.",
                    color=0xef4444
                )

    def get_stats(self) -> dict:
        self.check_reset()
        with self._lock:
            return dict(self.data)


class D1Client:
    """Cloudflare D1 REST API klient s budget pacingem, odděleným čtením/zápisem a SQLite frontou."""

    def __init__(self):
        self._lock = threading.Lock()
        self.budget = D1BudgetTracker()
        self._trip_index = None  # (lo, hi) viz _index_bus_trips
        self._cache = {}
        self._cache_lock = threading.Lock()
        self._last_read_block_log = 0.0
        self._last_write_block_log = 0.0
        self._last_cb_log = 0.0
        self._last_cloud_persist_ts = 0.0
        self._last_persisted_reads = 0
        self._last_persisted_writes = 0
        self._queue_worker_started = False
        self._tls = threading.local()  # výsledek posledního požadavku v rámci vlákna
        self._monitor_started = False
        self._sync_budget_from_cloud(initial=True)
        self._start_queue_worker()
        self._start_live_monitor()
        self.budget.check_initial_cb_alert()

    def _start_queue_worker(self):
        if self._queue_worker_started:
            return
        self._queue_worker_started = True
        t = threading.Thread(target=self._queue_worker_loop, daemon=True, name="D1SyncQueueWorker")
        t.start()

    def _start_live_monitor(self):
        if self._monitor_started:
            return
        self._monitor_started = True
        t = threading.Thread(target=self._live_monitor_loop, daemon=True, name="D1LiveMonitor")
        t.start()

    def _fetch_cloudflare_graphql_usage(self) -> tuple[int, int] | None:
        """Pokud má token oprávnění Analytics Read, načte skutečné denní čtení/zápisy z Cloudflare GraphQL."""
        token = os.environ.get("CF_ANALYTICS_TOKEN") or os.environ.get("CF_API_TOKEN") or CF_D1_TOKEN
        if not token or not CF_ACCOUNT_ID:
            return None
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        query = (
            "query($acc: String!, $db: String!, $d: Date!) {"
            " viewer { accounts(filter: {accountTag: $acc}) {"
            "   d1AnalyticsAdaptiveGroups(limit: 100, filter: {databaseId: $db, date: $d}) {"
            "     sum { readQueries writeQueries rowsRead rowsWritten }"
            "   }"
            " } }"
            "}"
        )
        body = json.dumps({
            "query": query,
            "variables": {"acc": CF_ACCOUNT_ID, "db": CF_D1_DATABASE_ID, "d": today},
        }).encode("utf-8")
        try:
            req = urllib.request.Request(
                "https://api.cloudflare.com/client/v4/graphql",
                data=body,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
            if parsed.get("errors"):
                if not getattr(self, "_gql_err_logged", False):
                    self._gql_err_logged = True
                    print(f"[D1] Cloudflare Analytics (GraphQL) nedostupné: {str(parsed.get('errors'))[:200]}. "
                          f"Využití se počítá jen lokálně a může být NIŽŠÍ než skutečné. Nastav CF_ANALYTICS_TOKEN (oprávnění Account Analytics:Read).", flush=True)
                self.gql_ok = False
                return None
            self.gql_ok = True
            accs = (((parsed.get("data") or {}).get("viewer") or {}).get("accounts") or [])
            if not accs:
                return None
            groups = accs[0].get("d1AnalyticsAdaptiveGroups") or []
            tot_r = sum(int((g.get("sum") or {}).get("rowsRead") or 0) for g in groups)
            tot_w = sum(int((g.get("sum") or {}).get("rowsWritten") or 0) for g in groups)
            return (tot_r, tot_w)
        except Exception:
            return None

    def _sync_budget_from_cloud(self, initial: bool = False):
        """Načte a uloží stav denního rozpočtu D1 do persistentní tabulky settings (přežije restarty Koyeb)."""
        today = self.budget._today_utc()
        # 1. Volitelně zkusit Cloudflare GraphQL (pokud má token rozsah Analytics:Read)
        cf_usage = self._fetch_cloudflare_graphql_usage()
        if cf_usage:
            cf_r, cf_w = cf_usage
            self.budget.merge_external_totals(reads=cf_r, writes=cf_w, date_utc=today, emit_alerts=not initial)

        # 2. Načíst persistentní stav z D1 settings.d1_budget_daily (přes přímý request bez rekurze)
        if not self.budget.data.get("read_blocked_until", 0.0) or time.time() >= self.budget.data.get("read_blocked_until", 0.0):
            try:
                req = urllib.request.Request(
                    _D1_ENDPOINT,
                    data=json.dumps({
                        "sql": "SELECT setting_value FROM settings WHERE setting_key = 'd1_budget_daily' LIMIT 1",
                        "params": [],
                    }).encode("utf-8"),
                    headers={"Authorization": f"Bearer {CF_D1_TOKEN}", "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5 if initial else 8) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                rows = ((parsed.get("result") or [{}])[0].get("results") or [])
                if rows and rows[0].get("setting_value"):
                    remote = json.loads(rows[0]["setting_value"])
                    if isinstance(remote, dict) and remote.get("date_utc") == today:
                        self.budget.merge_detail(remote.get("by_table"), remote.get("hourly"))
                        self.budget.merge_external_totals(
                            reads=remote.get("rows_read", 0),
                            writes=remote.get("rows_written", 0),
                            date_utc=today,
                            tier1_alerted=bool(remote.get("tier1_alerted")),
                            tier2_alerted=bool(remote.get("tier2_alerted")),
                            emit_alerts=not initial,
                        )
            except Exception:
                pass

        # 3. Pravidelná perzistence aktuálního stavu zpět do D1 settings (max 1x za 60s při změně)
        stats = self.budget.get_stats()
        cur_r = int(stats.get("rows_read", 0))
        cur_w = int(stats.get("rows_written", 0))
        now = time.time()
        delta_w = cur_w - self._last_persisted_writes
        delta_r = cur_r - self._last_persisted_reads
        if (
            not initial
            and self.budget.can_write(essential=True)
            and (delta_w >= 1000 or delta_r >= 100_000 or (now - self._last_cloud_persist_ts >= 300 and (delta_w > 0 or delta_r > 0)))
        ):
            payload_obj = {
                "date_utc": today,
                "rows_read": cur_r,
                "rows_written": cur_w,
                "by_table": stats.get("by_table", {}),
                "hourly": stats.get("hourly", {}),
                "tier1_alerted": _last_alerts.get("tier1_warning") == today,
                "tier2_alerted": _last_alerts.get("tier2_survival") == today,
                "updated_at": int(now),
            }
            try:
                req = urllib.request.Request(
                    _D1_ENDPOINT,
                    data=json.dumps({
                        "sql": "INSERT OR REPLACE INTO settings (setting_key, setting_value) VALUES ('d1_budget_daily', ?)",
                        "params": [json.dumps(payload_obj)],
                    }).encode("utf-8"),
                    headers={"Authorization": f"Bearer {CF_D1_TOKEN}", "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=8):
                    pass
                self._last_cloud_persist_ts = now
                self._last_persisted_reads = cur_r
                self._last_persisted_writes = cur_w
            except Exception:
                pass

    def _check_forecast(self):
        """Předčasné varování: procenta reálného limitu Cloudflare + prognóza na konec dne podle tempa poslední hodiny."""
        today = self.budget._today_utc()
        st = self.budget.get_stats()
        w, r = int(st.get("rows_written", 0)), int(st.get("rows_read", 0))
        now = datetime.now(timezone.utc)
        hours_elapsed = now.hour + now.minute / 60.0
        hourly = st.get("hourly", {}) or {}
        cur_h = str(now.hour); prev_h = str((now.hour - 1) % 24)
        def rate(idx):
            cur = (hourly.get(cur_h) or [0, 0])[idx]; prev = (hourly.get(prev_h) or [0, 0])[idx]
            frac = max(0.1, now.minute / 60.0)
            return max((cur + prev) / (1 + frac), 0)
        remaining = max(0.0, 24 - hours_elapsed)
        proj_w = w + rate(1) * remaining
        proj_r = r + rate(0) * remaining
        top = sorted((st.get("by_table") or {}).items(), key=lambda kv: kv[1][1] * 20 + kv[1][0], reverse=True)[:3]
        top_txt = ", ".join(f"`{k}` ({v[1]:,} zápisů / {v[0]:,} čtení)" for k, v in top) or "zatím bez dat"
        def alert(key, level, title, desc, color):
            if _last_alerts.get(key) != today:
                _last_alerts[key] = today
                _send_budget_alert(level, title, desc, color=color, tier=0)
        for pct in (30, 50):
            if w >= D1_FREE_DAILY_WRITES * pct / 100 or r >= D1_FREE_DAILY_READS * pct / 100:
                alert(f"early_{pct}", "warning" if pct >= 50 else "info",
                      f"📈 D1: dnes už {pct} % denního limitu",
                      f"Zápisy **{w:,}/{D1_FREE_DAILY_WRITES:,}**, čtení **{r:,}/{D1_FREE_DAILY_READS:,}** (UTC {now.strftime('%H:%M')}).\n"
                      f"Největší spotřebitelé: {top_txt}.", 0xf59e0b if pct >= 50 else 0x38bdf8)
        if hours_elapsed >= 2 and (proj_w >= D1_FREE_DAILY_WRITES * 0.95 or proj_r >= D1_FREE_DAILY_READS * 0.95):
            what = "zápisů" if proj_w >= D1_FREE_DAILY_WRITES * 0.95 else "čtení"
            alert("forecast", "warning", f"🔮 D1 prognóza: limit {what} hrozí ještě před půlnocí UTC",
                  f"Při tempu poslední hodiny dojde za den na ~**{int(proj_w):,}** zápisů a ~**{int(proj_r):,}** čtení "
                  f"(limit {D1_FREE_DAILY_WRITES:,} / {D1_FREE_DAILY_READS:,}).\nTop: {top_txt}.\n"
                  f"Systém brzy sám přitvrdí úspory; zvaž vypnout nejtěžší zdroj.", 0xf97316)

    def _live_monitor_loop(self):
        """Živý hlídač kvóty D1 (každých 60 s vyhodnocuje stav, ukládá do D1 settings a spouští alerty)."""
        time.sleep(8)
        while True:
            try:
                self._sync_budget_from_cloud(initial=False)
                self._check_forecast()
                with self.budget._lock:
                    self.budget._check_tier_alerts()
            except Exception as e_mon:
                print(f"[D1 MONITOR ERR] {e_mon}", flush=True)
            time.sleep(60)

    def _pause_for(self, kind: str, err_text: str) -> int:
        """Jak dlouho blokovat po chybě 'limit' z Cloudflare.
        Dřív se při jakékoli chybě obsahující 'limit exceeded' zablokovalo D1 až do 00:05 UTC (tj. i na ~23 h, když
        k tomu došlo hned ráno po resetu). Nově: do půlnoci jen pokud to potvrzují i naše čítače (>=70 % free limitu);
        jinak jen krátká pauza 15 min a text chyby se zaloguje (aby šlo najít skutečnou příčinu)."""
        try:
            with self.budget._lock:
                used = self.budget.data.get("rows_read" if kind == "read" else "rows_written", 0)
            free = D1_FREE_DAILY_READS if kind == "read" else D1_FREE_DAILY_WRITES
            confirmed = used >= 0.70 * free
        except Exception:
            confirmed = True
        if confirmed:
            return self._calc_utc_midnight_pause()
        try:
            print(f"[D1] Chyba limitu ({kind}) NEpotvrzena našimi čítači ({used:,} / {free:,}) → pauza jen 15 min. Text: {str(err_text)[:300]}", flush=True)
        except Exception:
            pass
        return 900

    def _calc_utc_midnight_pause(self) -> int:
        try:
            now_utc = datetime.now(timezone.utc)
            tomorrow_utc = (now_utc + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
            return max(300, int((tomorrow_utc - now_utc).total_seconds()))
        except Exception:
            return 3600

    def is_blocked(self) -> bool:
        """True pokud je blokováno čtení i zápis."""
        return (not self.budget.can_read()) and (not self.budget.can_write())

    def is_read_blocked(self) -> bool:
        return not self.budget.can_read()

    def is_write_blocked(self) -> bool:
        return not self.budget.can_write()

    def _request(self, payload: dict, is_write: bool = False) -> list:
        """Odešle POST požadavek na Cloudflare D1 endpoint.
        Výsledek uloží do self._tls.status: "ok" | "rejected" (chyba SQL, opakovat nemá smysl) | "failed" (síť/limit)."""
        self._tls.status = "failed"
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            _D1_ENDPOINT,
            data=data,
            headers={
                "Authorization": f"Bearer {CF_D1_TOKEN}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                body = resp.read().decode("utf-8")
                parsed = json.loads(body)
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read().decode("utf-8")
            except Exception:
                err_body = str(e)

            _lo = err_body.lower()
            if "sqlite_error" in _lo or "sqlite_constraint" in _lo or "syntax error" in _lo or "no such " in _lo:
                self._tls.status = "rejected"
            _read_q = ("row read limit" in _lo or "daily read quota" in _lo or "read limit exceeded" in _lo or "rows read" in _lo and "limit" in _lo)
            _write_q = ("row write limit" in _lo or "daily write quota" in _lo or "write limit exceeded" in _lo or "rows written" in _lo and "limit" in _lo)
            if _read_q:
                sec_left = self._pause_for("read", err_body)
                now_ts = time.time()
                until_ts = now_ts + sec_left
                self.budget.block_read_until(until_ts, reason="vyčerpáno 5M čtení na Cloudflare", hard=True)
                self.budget.block_write_until(until_ts, reason="Cloudflare D1 čtení blokováno do 00:05 UTC", hard=True)
                if now_ts - self._last_cb_log > 600:
                    self._last_cb_log = now_ts
                    print(f"[D1] Aktivován circuit breaker (vyčerpán denní limit čtení). Blokuji D1 do 00:05 UTC ({sec_left//60} min). Čtení i zápisy běží z lokální SQLite DB.", flush=True)
            elif _write_q:
                sec_left = self._pause_for("write", err_body)
                now_ts = time.time()
                until_ts = now_ts + sec_left
                self.budget.block_write_until(until_ts, reason="Cloudflare API limit zápisů vyčerpán", hard=True)
                if now_ts - self._last_cb_log > 600:
                    self._last_cb_log = now_ts
                    print(f"[D1] Aktivován write circuit breaker (vyčerpán limit zápisů). Ukládám zápisy do lokální d1_sync_queue.", flush=True)
            elif e.code == 429:
                now_ts = time.time()
                until_ts = now_ts + 120
                self.budget.block_read_until(until_ts, reason="HTTP 429 Rate limit")
                self.budget.block_write_until(until_ts, reason="HTTP 429 Rate limit")
                if now_ts - self._last_cb_log > 120:
                    self._last_cb_log = now_ts
                    print(f"[D1] Rate limit 429. Pauza 2 min.", flush=True)
            else:
                if time.time() - self._last_cb_log > 60:
                    self._last_cb_log = time.time()
                    print(f"[D1] HTTP error {e.code}: {err_body}", flush=True)
            return []
        except Exception as e:
            if time.time() - self._last_cb_log > 60:
                self._last_cb_log = time.time()
                print(f"[D1] Request error: {e}", flush=True)
            return []

        if not parsed.get("success"):
            errors = parsed.get("errors") or parsed.get("messages") or []
            err_str = str(errors)
            _le = err_str.lower()
            if ("row read limit" in _le or "daily read quota" in _le or "read limit exceeded" in _le):
                sec_left = self._pause_for("read", err_str)
                now_ts = time.time()
                until_ts = now_ts + sec_left
                self.budget.block_read_until(until_ts, reason="vyčerpáno 5M čtení na Cloudflare", hard=True)
                self.budget.block_write_until(until_ts, reason="Cloudflare D1 blokováno do 00:05 UTC", hard=True)
                if now_ts - self._last_cb_log > 600:
                    self._last_cb_log = now_ts
                    print(f"[D1] API limit čtení - blokace D1 do 00:05 UTC.", flush=True)
            else:
                if time.time() - self._last_cb_log > 60:
                    self._last_cb_log = time.time()
                    print(f"[D1] API error: {errors}", flush=True)
            return []

        self._tls.status = "ok"
        results = parsed.get("result") or []
        rows = []
        _tbl_m = re.search(r'\b(?:FROM|INTO|UPDATE|REPLACE\s+INTO)\s+["\']?([a-zA-Z0-9_]+)["\']?', str(payload.get("sql", "")), re.IGNORECASE)
        _tbl_name = _tbl_m.group(1) if _tbl_m else "?"
        for item in results:
            if not item.get("success"):
                continue
            meta = item.get("meta") or {}
            rows_read = meta.get("rows_read", 0)
            rows_written = meta.get("rows_written", 0)
            self.budget.record_detail(_tbl_name, rows_read, rows_written)
            if rows_read:
                self.budget.record_read(rows_read)
            if rows_written:
                self.budget.record_write(rows_written)
            rows.extend(item.get("results") or [])

        if is_write and not any((item.get("meta") or {}).get("rows_written") for item in results):
            self.budget.record_write(1)

        return rows

    def execute(self, sql: str, params=None, essential: bool | None = None) -> list:
        """Spustí jeden SQL dotaz s cache pro SELECT, budget limiterem a frontou pro zápis."""
        sql_clean = sql.strip()
        is_select = sql_clean.upper().startswith("SELECT")
        is_ess = is_essential_d1_sql(sql_clean) if essential is None else bool(essential)
        p_list = list(params) if params else []

        if is_select:
            # 1. Kontrola in-memory cache
            cache_key = (sql_clean, tuple(p_list))
            now = time.time()
            with self._cache_lock:
                entry = self._cache.get(cache_key)
                if entry and now < entry[0]:
                    return list(entry[1])

            # 2. Kontrola circuit breaku pro čtení
            if not self.budget.can_read(essential=is_ess):
                if now - self._last_read_block_log > 600:
                    self._last_read_block_log = now
                    print(f"[D1] Čtení z D1 je pozastaveno (šetří se limit kvóty). Dotaz přeskakuji.", flush=True)
                if is_ess:
                    tier_now = self.budget.get_protection_tier()
                    raise D1BudgetExceeded("read", tier_now, f"Čtení zamítnut — D1 budget vyčerpan (Tier {tier_now}), operace nelze provést")
                return []

            payload = {"sql": sql_clean, "params": p_list}
            with self._lock:
                res = self._request(payload, is_write=False)

            if res:
                sql_up = sql_clean.upper()
                if "SPZ_REGISTRY" in sql_up:
                    ttl = 600
                elif "DEPOT_ZONES" in sql_up:
                    ttl = 600
                elif "BUS_TRIPS" in sql_up:
                    ttl = 600
                elif "DEPOT_HISTORY" in sql_up:
                    ttl = 300
                else:
                    ttl = 60
                with self._cache_lock:
                    now_c = time.time()
                    if len(self._cache) >= 256:
                        expired_k = [k for k, v in self._cache.items() if now_c >= v[0]]
                        for k in expired_k:
                            self._cache.pop(k, None)
                        while len(self._cache) >= 256:
                            oldest_k = min(self._cache.items(), key=lambda kv: kv[1][0])[0]
                            self._cache.pop(oldest_k, None)
                    self._cache[cache_key] = (now_c + ttl, list(res))
            return res

        else:
            # Zápisový příkaz (INSERT, UPDATE, DELETE)
            tier_now = self.budget.get_protection_tier()
            if (tier_now >= 2 and not is_ess) or (tier_now >= 1 and not is_ess and is_heavy_defer_d1_sql(sql_clean)):
                raise D1BudgetExceeded("write", tier_now, f"Zápis zamítnut — D1 v Tier {tier_now} režimu, nekritické operace pozastaveny")
            self._invalidate_cache(sql_clean)
            if not self.budget.can_write(essential=is_ess):
                # V nouzovém režimu (Tier 2) nefrontujeme nekritické tabulky (statistiky/logy/historii), ať nezahlcují zítřejší kvótu
                if tier_now < 2 or is_ess:
                    self._enqueue_write("", "execute", {"sql": sql_clean, "params": p_list})
                raise D1BudgetExceeded("write", tier_now, f"Zápis zamítnut — D1 budget vyčerpan (Tier {tier_now}), operace zařazena do fronty")

            payload = {"sql": sql_clean, "params": p_list}
            with self._lock:
                res = self._request(payload, is_write=True)
            return res

    def execute_durable(self, sql: str, params=None):
        """Zápis historie (vozovny, jízdy), který se NESMÍ ztratit: vždy jde přes trvalou SQLite frontu.
        Když je D1 na limitu, počká ve frontě a odešle se později."""
        from local_db import local_d1_queue_push
        local_d1_queue_push("", "execute", {"sql": sql, "params": list(params or [])})

    def ensure_history_indexes(self):
        """Doplní chybějící indexy historie, aby čtení neprocházelo celou tabulku. Vytvoření indexu
        stojí 1 zápis na řádek, proto jen v Tier 0 a jen když se vejde do denní rezervy.
        Tabulka bus_trips je na to moc velká, tu řeší _index_bus_trips."""
        wanted = {
            "depot_history": ("arrived_at", "spz", "bus_id"),
        }
        self._tls.status = "failed"
        rows = self.execute(
            "SELECT tbl_name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'depot_history'",
            essential=True)
        if self._tls.status != "ok":
            return
        for tbl, cols in wanted.items():
            have = {m.group(1).lower() for r in rows if r.get("tbl_name") == tbl
                    for m in [re.search(r'\(\s*["`]?(\w+)', str(r.get("sql") or ""))] if m}
            print(f"[D1] Indexy {tbl}: {sorted(have) or 'žádné'}", flush=True)
            missing = [c for c in cols if c not in have]
            if not missing:
                continue
            cnt = self.execute(f"SELECT COUNT(*) AS n FROM {tbl}")
            if not cnt:
                continue
            for col in missing:
                used = self.budget.get_stats().get("rows_written", 0)
                if self.budget.get_protection_tier() > 0 or used + int(cnt[0]["n"]) > TIER1_WRITE_THRESHOLD:
                    print(f"[D1] Index {tbl}({col}) odložen – {cnt[0]['n']} řádků se dnes nevejde do rezervy.", flush=True)
                    break
                with self._lock:
                    self._request({"sql": f"CREATE INDEX IF NOT EXISTS idx_{tbl}_{col} ON {tbl}({col})", "params": []}, is_write=True)
                print(f"[D1] Index {tbl}({col}): {self._tls.status}", flush=True)

    def _index_bus_trips(self):
        """Rejstřík jízd podle SPZ. Skutečný index by stál najednou víc zápisů, než je denní limit, proto se malá
        tabulka bus_trips_spz plní po dávkách: nové jízdy hned, starší postupně z nevyužitých zápisů.
        Hotový je úsek (lo, hi] čísel řádků, uložený v settings."""
        def run(sql, params=(), is_write=False):
            self._tls.status = "failed"
            with self._lock:
                rows = self._request({"sql": sql, "params": list(params)}, is_write=is_write)
            if self._tls.status != "ok":
                raise RuntimeError(f"rejstřík jízd: {sql[:50]}")
            return rows

        def add(after, upto):
            run("INSERT OR IGNORE INTO bus_trips_spz (spz, trip_row) SELECT REPLACE(UPPER(spz), ' ', ''), rowid "
                "FROM bus_trips WHERE rowid > ? AND rowid <= ? AND spz IS NOT NULL", (after, upto), True)

        if self._trip_index is None:
            run("CREATE TABLE IF NOT EXISTS bus_trips_spz (spz TEXT NOT NULL, trip_row INTEGER NOT NULL, "
                "PRIMARY KEY (spz, trip_row)) WITHOUT ROWID", is_write=True)
            saved = run("SELECT setting_value FROM settings WHERE setting_key = 'bus_trips_index'")
            state = tuple(int(x) for x in saved[0]["setting_value"].split(",")) if saved else None
        else:
            state = self._trip_index
        top = int(run("SELECT MAX(rowid) AS m FROM bus_trips")[0]["m"] or 0)
        lo, hi = state or (top, top)
        if top > hi:
            add(hi, top)
            hi = top
        hour = datetime.now(timezone.utc).hour
        for _ in range(5):
            used = self.budget.get_stats().get("rows_written", 0)
            if lo <= 0 or self.budget.get_protection_tier() > 0 or used + 2000 > 40_000 * (hour + 1) / 24:
                break
            add(max(lo - 2000, 0), lo)
            lo = max(lo - 2000, 0)
        if (lo, hi) != state:
            run("INSERT OR REPLACE INTO settings (setting_key, setting_value) VALUES ('bus_trips_index', ?)", (f"{lo},{hi}",), True)
            print(f"[D1] Rejstřík jízd: hotovo od řádku {lo} do {hi}.", flush=True)
        self._trip_index = (lo, hi)

    def vehicle_trips(self, spz: str) -> list:
        """Jízdy jednoho vozu od nejnovějších, bez procházení celé tabulky."""
        key = str(spz or "").replace(" ", "").upper()
        same = "REPLACE(UPPER(spz), ' ', '') = ?"
        if self._trip_index is None:  # chvíli po startu serveru
            return self.execute(f"SELECT * FROM bus_trips WHERE rowid > (SELECT MAX(rowid) FROM bus_trips) - 3000 AND {same} "
                                "ORDER BY rowid DESC", [key])
        fresh = self.execute(f"SELECT * FROM bus_trips WHERE rowid > ? AND {same} ORDER BY rowid DESC", [self._trip_index[1], key])
        return fresh + self.execute(
            "SELECT * FROM bus_trips WHERE rowid IN (SELECT trip_row FROM bus_trips_spz WHERE spz = ? "
            "ORDER BY trip_row DESC LIMIT 1000) ORDER BY rowid DESC", [key])

    def _should_drop_nonessential_write(self, table: str, is_ess: bool) -> bool:
        if is_ess:
            return False
        tier_now = self.budget.get_protection_tier()
        if tier_now >= 2:
            return True
        if tier_now >= 1 and str(table or "").strip().lower() in _D1_HEAVY_DEFER_TABLES:
            return True
        return False

    def _invalidate_cache(self, target_hint: str = None):
        tbl = ""
        if target_hint:
            m = re.search(r'\b(?:FROM|INTO|UPDATE|REPLACE\s+INTO)\s+["\']?([a-zA-Z0-9_]+)["\']?', str(target_hint), re.IGNORECASE)
            tbl = (m.group(1) if m else str(target_hint)).strip().lower()
        with self._cache_lock:
            if not tbl:
                self._cache.clear()
            else:
                drop_keys = [k for k in self._cache.keys() if tbl in str(k[0]).lower()]
                for k in drop_keys:
                    self._cache.pop(k, None)

    def _invalidate_queued(self, table: str, payload: dict):
        """Historii (vozovny, jízdy) neinvalidujeme – čerstvé záznamy dodává lokální SQLite a cache šetří čtení."""
        hint = table or str(payload.get("sql") or "")
        if not ("bus_trips" in hint or "depot_history" in hint):
            self._invalidate_cache(hint)

    def _enqueue_write(self, table: str, action: str, payload: dict):
        self._invalidate_cache(table or (payload.get("sql") if isinstance(payload, dict) else None))
        try:
            from local_db import local_d1_queue_push
            local_d1_queue_push(table, action, payload)
        except Exception as e_q:
            print(f"[D1 QUEUE] Nelze zařadit do fronty: {e_q}", flush=True)

    def insert(self, table: str, row_dict: dict, return_id: bool = False):
        """Vloží jeden řádek do D1 nebo zařadí do SQLite fronty."""
        is_ess = is_essential_d1_table(table)
        if self._should_drop_nonessential_write(table, is_ess):
            return None
        self._invalidate_cache(table)
        if not self.budget.can_write(essential=is_ess):
            if self.budget.get_protection_tier() < 2 or is_ess:
                self._enqueue_write(table, "insert", {"data": row_dict})
            return None

        cols = list(row_dict.keys())
        placeholders = ", ".join(["?" for _ in cols])
        col_names = ", ".join(cols)
        sql = f"INSERT INTO {table} ({col_names}) VALUES ({placeholders})"
        params = [row_dict[c] for c in cols]

        try:
            rows = self.execute(sql, params, essential=is_ess)
            if rows and isinstance(rows, list) and len(rows) > 0 and isinstance(rows[0], dict):
                return rows[0].get("id")
            # Pokud se nevrátilo id přímo a volající ho výslovně požaduje, zkusíme last_insert_rowid
            if return_id and self.budget.can_read(essential=is_ess):
                last = self.execute("SELECT last_insert_rowid() AS id", essential=is_ess)
                if last and isinstance(last, list) and len(last) > 0 and isinstance(last[0], dict):
                    return last[0].get("id")
            return None
        except Exception:
            if self.budget.get_protection_tier() < 2 or is_ess:
                self._enqueue_write(table, "insert", {"data": row_dict})
            return None

    def upsert(self, table: str, row_dict: dict, conflict_col: str = None):
        """INSERT OR REPLACE INTO table nebo zařadí do SQLite fronty."""
        is_ess = is_essential_d1_table(table)
        if self._should_drop_nonessential_write(table, is_ess):
            return None
        if not self.budget.can_write(essential=is_ess):
            if self.budget.get_protection_tier() < 2 or is_ess:
                self._enqueue_write(table, "upsert", {"data": row_dict, "conflict_col": conflict_col})
            return None

        cols = list(row_dict.keys())
        placeholders = ", ".join(["?" for _ in cols])
        col_names = ", ".join(cols)
        sql = f"INSERT OR REPLACE INTO {table} ({col_names}) VALUES ({placeholders})"
        params = [row_dict[c] for c in cols]

        try:
            rows = self.execute(sql, params, essential=is_ess)
            if rows and isinstance(rows, list) and len(rows) > 0 and isinstance(rows[0], dict):
                return rows[0].get("id")
            return None
        except Exception:
            if self.budget.get_protection_tier() < 2 or is_ess:
                self._enqueue_write(table, "upsert", {"data": row_dict, "conflict_col": conflict_col})
            return None

    def update(self, table: str, set_dict: dict, where_col: str, where_val):
        """UPDATE table SET ... WHERE where_col = where_val nebo zařadí do SQLite fronty."""
        is_ess = is_essential_d1_table(table)
        if self._should_drop_nonessential_write(table, is_ess):
            return []
        if not self.budget.can_write(essential=is_ess):
            if self.budget.get_protection_tier() < 2 or is_ess:
                self._enqueue_write(table, "update", {
                    "data": set_dict,
                    "where_col": where_col,
                    "where_val": where_val
                })
            return []

        set_parts = ", ".join([f"{k} = ?" for k in set_dict.keys()])
        sql = f"UPDATE {table} SET {set_parts} WHERE {where_col} = ?"
        params = list(set_dict.values()) + [where_val]

        try:
            return self.execute(sql, params, essential=is_ess)
        except Exception:
            if self.budget.get_protection_tier() < 2 or is_ess:
                self._enqueue_write(table, "update", {
                    "data": set_dict,
                    "where_col": where_col,
                    "where_val": where_val
                })
            return []

    def select(
        self,
        table: str,
        where_col=None,
        where_val=None,
        order_by=None,
        desc: bool = True,
        limit=None,
    ) -> list:
        """SELECT * FROM table."""
        sql = f"SELECT * FROM {table}"
        params = []
        if where_col is not None and where_val is not None:
            sql += f" WHERE {where_col} = ?"
            params.append(where_val)
        if order_by:
            direction = "DESC" if desc else "ASC"
            sql += f" ORDER BY {order_by} {direction}"
        if limit:
            sql += f" LIMIT ?"
            params.append(int(limit))
        return self.execute(sql, params)

    def _queue_worker_loop(self):
        """Asynchronní proces na pozadí, který postupně a bezpečně odesílá dávky z d1_sync_queue do D1."""
        time.sleep(10)
        last_index_check = last_trip_index = 0.0
        while True:
            try:
                tier_q = self.budget.get_protection_tier()
                time.sleep(60 if tier_q >= 1 else 15)
                if tier_q == 0 and time.time() - last_index_check > 86400:
                    last_index_check = time.time()
                    self.ensure_history_indexes()
                if tier_q < 2 and time.time() - last_trip_index > 600:
                    last_trip_index = time.time()
                    try:
                        self._index_bus_trips()
                    except Exception as e_ti:
                        print(f"[D1] {e_ti}", flush=True)
                # Ve frontě jsou hlavně „essential“ zápisy (statistiky linek/zastávek, relace). I v Tier 2 je odesíláme,
                # dokud není tvrdá blokace Cloudflare a nepřekročena nouzová rezerva – dřív zůstaly ve frontě navždy.
                if not self.budget.can_write(essential=(tier_q >= 2)):
                    continue

                from local_db import local_d1_queue_pop, local_d1_queue_delete, local_d1_queue_inc_retry
                items = local_d1_queue_pop(limit=50)
                if not items:
                    continue

                success_ids = []
                failed_ids = []

                for item in items:
                    if not self.budget.can_write(essential=(tier_q >= 2)):
                        break

                    qid = item["id"]
                    table = item.get("table_name") or ""
                    action = item.get("action")
                    payload = item.get("payload") or {}
                    self._tls.status = "ok"

                    try:
                        if action == "insert":
                            data = payload.get("data") or {}
                            if data and table:
                                cols = list(data.keys())
                                placeholders = ", ".join(["?" for _ in cols])
                                col_names = ", ".join(cols)
                                sql = f"INSERT INTO {table} ({col_names}) VALUES ({placeholders})"
                                params = [data[c] for c in cols]
                                with self._lock:
                                    self._request({"sql": sql, "params": params}, is_write=True)

                        elif action == "upsert":
                            data = payload.get("data") or {}
                            if data and table:
                                cols = list(data.keys())
                                placeholders = ", ".join(["?" for _ in cols])
                                col_names = ", ".join(cols)
                                sql = f"INSERT OR REPLACE INTO {table} ({col_names}) VALUES ({placeholders})"
                                params = [data[c] for c in cols]
                                with self._lock:
                                    self._request({"sql": sql, "params": params}, is_write=True)

                        elif action == "update":
                            data = payload.get("data") or {}
                            w_col = payload.get("where_col")
                            w_val = payload.get("where_val")
                            if data and table and w_col:
                                set_parts = ", ".join([f"{k} = ?" for k in data.keys()])
                                sql = f"UPDATE {table} SET {set_parts} WHERE {w_col} = ?"
                                params = list(data.values()) + [w_val]
                                with self._lock:
                                    self._request({"sql": sql, "params": params}, is_write=True)

                        elif action == "execute":
                            sql = payload.get("sql")
                            params = payload.get("params") or []
                            if sql:
                                with self._lock:
                                    self._request({"sql": sql, "params": params}, is_write=True)

                        if self._tls.status == "failed":
                            # Síť / limit Cloudflare: položka zůstává ve frontě a zkusí se příště (pořadí se zachová)
                            failed_ids.append(qid)
                            break
                        if self._tls.status == "rejected":
                            print(f"[D1 QUEUE] Položku {qid} D1 odmítlo (chyba SQL), zahazuji.", flush=True)
                        success_ids.append(qid)
                        self._invalidate_queued(table, payload)

                    except Exception as e_item:
                        print(f"[D1 QUEUE] Chyba sync položky {qid}: {e_item}", flush=True)
                        failed_ids.append(qid)

                if success_ids:
                    local_d1_queue_delete(success_ids)
                if failed_ids:
                    local_d1_queue_inc_retry(failed_ids)

            except Exception as e_loop:
                print(f"[D1 QUEUE LOOP ERROR] {e_loop}", flush=True)
                time.sleep(30)


# ── Singleton ──────────────────────────────────────────────────────────────────

_d1_client_instance: D1Client | None = None
_d1_client_lock = threading.Lock()


def get_d1_client() -> D1Client:
    """Vrátí sdílenou instanci D1Client (singleton)."""
    global _d1_client_instance
    if _d1_client_instance is None:
        with _d1_client_lock:
            if _d1_client_instance is None:
                _d1_client_instance = D1Client()
    return _d1_client_instance


def is_d1_available() -> bool:
    """Otestuje připojení k D1."""
    try:
        client = get_d1_client()
        return not client.is_blocked()
    except Exception as e:
        return False


def get_d1_protection_tier() -> int:
    """Vrátí 0 (normál), 1 (varování >=65 % kvóty), 2 (nouzový režim >=85 %)."""
    try:
        return get_d1_client().budget.get_protection_tier()
    except Exception:
        return 0


def get_d1_tier_message() -> dict:
    """Vrátí čitelnou zprávu o aktuálním stavu D1 pro frontend."""
    try:
        client = get_d1_client()
        tier = client.budget.get_protection_tier()
        stats = client.budget.get_stats()
        written = stats.get("rows_written", 0)
        reads = stats.get("rows_read", 0)
        write_pct = round((written / D1_FREE_DAILY_WRITES) * 100, 1)
        read_pct = round((reads / D1_FREE_DAILY_READS) * 100, 1)
        
        if tier == 2:
            return {
                "tier": 2,
                "status": "critical",
                "title": "🔴 Nouzový režim (Tier 2)",
                "message": f"Databáze překročila ochranný limit ({write_pct}% zápisů, {read_pct}% čtení). Nekritické operace jsou pozastaveny. Obnovení o 00:00 UTC.",
                "can_write": False,
                "can_read_essential": True,
            }
        elif tier == 1:
            return {
                "tier": 1,
                "status": "warning",
                "title": "🟡 Šetrný režim (Tier 1)",
                "message": f"Databáze se blíží limitům ({write_pct}% zápisů, {read_pct}% čtení). Intervaly jsou zpomaleny, ale všechny uživatelské operace fungují.",
                "can_write": True,
                "can_read_essential": True,
            }
        else:
            return {
                "tier": 0,
                "status": "ok",
                "title": "🟢 Normální režim (Tier 0)",
                "message": f"Databáze běží plně ({write_pct}% zápisů, {read_pct}% čtení). Všechny operace fungují bez omezení.",
                "can_write": True,
                "can_read_essential": True,
            }
    except Exception:
        return {
            "tier": 0,
            "status": "unknown",
            "title": "❓ Neznámý stav",
            "message": "Nelze zjistit stav databáze.",
            "can_write": True,
            "can_read_essential": True,
        }


def get_d1_budget_summary() -> dict:
    """Vrátí přehled čerpání denní kvóty D1."""
    try:
        stats = get_d1_client().budget.get_stats()
        written = stats.get("rows_written", 0)
        reads = stats.get("rows_read", 0)
        return {
            **stats,
            "tier": get_d1_protection_tier(),
            "write_pct": round((written / D1_FREE_DAILY_WRITES) * 100, 1),
            "read_pct": round((reads / D1_FREE_DAILY_READS) * 100, 1),
        }
    except Exception:
        return {"tier": 0, "rows_written": 0, "rows_read": 0, "write_pct": 0.0, "read_pct": 0.0}
