# -*- coding: utf-8 -*-
"""Denní systémový report se SKUTEČNÝMI daty (náhrada za dřívější report s neověřitelnými čísly).

Zdroje dat:
  * D1 budget tracker (cloudflare_d1) – zápisy/čtení, rozpad podle tabulek a hodin, historie dnů
  * REQ – vlastní čítač HTTP požadavků (stavové kódy, nejvytíženější cesty, latence, 5xx)
  * live data z main.py (hráči, relace, minuty, špička online) předaná jako slovník `live`
Výstup: dict { embed, text_log, health, ai_summary } kompatibilní se stávajícím odesíláním v main.py.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone

_DIR = os.path.dirname(os.path.abspath(__file__))
_STATE_FILE = os.path.join(_DIR, "daily_report_state.json")


def _group_path(path: str) -> str:
    p = (path or "/").split("?")[0]
    parts = [x for x in p.split("/") if x]
    if not parts:
        return "/"
    if parts[0] in ("api", "dashboard", "static", "mapa", "mapa_admin") and len(parts) > 1:
        return "/" + "/".join(parts[:2])
    return "/" + parts[0]


class RequestTracker:
    def __init__(self):
        self._lock = threading.Lock()
        self.reset(_today())
        self._load()

    def reset(self, day):
        self.day = day
        self.total = 0
        self.status = {}
        self.paths = {}      # path -> [count, total_ms, errors]
        self.errors = {}     # "500 /api/x" -> count
        self.client_errors = 0
        self.peak_online = 0
        self.peak_online_at = ""
        self.notif = {"ok": 0, "fail": 0}

    def _roll(self):
        if self.day != _today():
            self.reset(_today())

    def record(self, status: int, path: str, ms: float = 0.0):
        try:
            with self._lock:
                self._roll()
                self.total += 1
                bucket = f"{int(status) // 100}xx"
                self.status[bucket] = self.status.get(bucket, 0) + 1
                g = _group_path(path)
                e = self.paths.setdefault(g, [0, 0.0, 0])
                e[0] += 1
                e[1] += ms
                if int(status) >= 500:
                    e[2] += 1
                    k = f"{status} {g}"
                    self.errors[k] = self.errors.get(k, 0) + 1
        except Exception:
            pass

    def record_client_error(self):
        with self._lock:
            self._roll()
            self.client_errors += 1

    def sample_online(self, n: int):
        with self._lock:
            self._roll()
            if n > self.peak_online:
                self.peak_online = n
                self.peak_online_at = datetime.now().strftime("%H:%M")

    def snapshot(self):
        with self._lock:
            self._roll()
            return {
                "day": self.day, "total": self.total, "status": dict(self.status),
                "paths": {k: list(v) for k, v in self.paths.items()}, "errors": dict(self.errors),
                "client_errors": self.client_errors, "peak_online": self.peak_online,
                "peak_online_at": self.peak_online_at,
            }

    def save(self):
        try:
            with open(_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(self.snapshot(), f)
        except Exception:
            pass

    def _load(self):
        try:
            if os.path.exists(_STATE_FILE):
                with open(_STATE_FILE, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if d.get("day") == _today():
                    self.total = d.get("total", 0); self.status = d.get("status", {})
                    self.paths = {k: list(v) for k, v in d.get("paths", {}).items()}
                    self.errors = d.get("errors", {}); self.client_errors = d.get("client_errors", 0)
                    self.peak_online = d.get("peak_online", 0); self.peak_online_at = d.get("peak_online_at", "")
        except Exception:
            pass


def _today():
    return datetime.now().strftime("%Y-%m-%d")


REQ = RequestTracker()


def _fmt(n):
    return f"{int(n):,}".replace(",", " ")


def _dur(m):
    m = int(m or 0)
    return f"{m} min" if m < 60 else (f"{m // 60} h {m % 60} min" if m % 60 else f"{m // 60} h")


def _d1_section():
    out = {"ok": False}
    try:
        from cloudflare_d1 import (get_d1_client, get_d1_protection_tier,
                                   D1_FREE_DAILY_WRITES, D1_FREE_DAILY_READS)
        cl = get_d1_client()
        st = cl.budget.get_stats()
        w, r = int(st.get("rows_written", 0)), int(st.get("rows_read", 0))
        hist = {}
        hf = os.path.join(_DIR, "d1_history.json")
        if os.path.exists(hf):
            with open(hf, "r", encoding="utf-8") as f:
                hist = json.load(f)
        prev = hist[sorted(hist.keys())[-1]] if hist else None
        out.update({
            "ok": True, "w": w, "r": r, "w_pct": w / D1_FREE_DAILY_WRITES * 100, "r_pct": r / D1_FREE_DAILY_READS * 100,
            "tier": get_d1_protection_tier(), "by_table": st.get("by_table") or {}, "hourly": st.get("hourly") or {},
            "prev": prev, "gql_ok": getattr(cl, "gql_ok", None),
            "wl": D1_FREE_DAILY_WRITES, "rl": D1_FREE_DAILY_READS,
        })
    except Exception as e:
        out["err"] = str(e)
    return out


def _advice(d1, req, live):
    tips = []
    if d1.get("ok"):
        bt = d1["by_table"]
        tw = max(1, d1["w"]); tr = max(1, d1["r"])
        for tbl, (rd, wr) in sorted(bt.items(), key=lambda kv: kv[1][1], reverse=True)[:3]:
            share = wr / tw * 100
            if share >= 25:
                hint = {
                    "app_sessions": "ping hráčů – prodluž interval zápisu relací (dnes se zapisuje každých 5–10 min)",
                    "users": "časté úpravy uživatelů (last_active/launch_count) – slouč zápisy nebo je odlož do paměti",
                    "stats_stops": "statistiky zastávek – posílej je dávkově až po konci jízdy",
                    "user_stats_stops": "statistiky zastávek hráčů – dávkovat/agregovat",
                    "bus_trips": "historie spojů z mapy – ukládej jen změny, ne každý tik",
                    "depot_history": "historie vozovny – zapisuj jen změny stavu",
                    "page_visits": "návštěvy webu – vzorkuj (např. 1 z 5) nebo vypni",
                    "spz_registry": "SPZ registr z mapy – zapisuj jen při změně přiřazení",
                }.get(tbl, "zvaž delší interval nebo dávkování zápisů")
                tips.append(f"Tabulka `{tbl}` tvoří {share:.0f} % zápisů – {hint}.")
        for tbl, (rd, wr) in sorted(bt.items(), key=lambda kv: kv[1][0], reverse=True)[:2]:
            share = rd / tr * 100
            if share >= 30:
                tips.append(f"Tabulka `{tbl}` způsobila {share:.0f} % čtení – přidej index / delší cache nebo nečti celou tabulku (SELECT bez WHERE).")
        if d1["w_pct"] >= 60 or d1["r_pct"] >= 60:
            tips.append("Dnes jsi přes 60 % limitu – to, co bych „cuttnul“ jako první, je nejvyšší položka výše (analytika/statistiky před účty a mapou).")
        if d1.get("gql_ok") is False:
            tips.append("Cloudflare Analytics není napojená → počítadlo je jen lokální a může podhodnocovat. Přidej env `CF_ANALYTICS_TOKEN` (Account Analytics: Read).")
        if d1.get("prev") and d1["prev"].get("rows_written"):
            diff = (d1["w"] - d1["prev"]["rows_written"]) / max(1, d1["prev"]["rows_written"]) * 100
            if abs(diff) >= 25:
                tips.append(f"Zápisy jsou o {abs(diff):.0f} % {'vyšší' if diff > 0 else 'nižší'} než poslední uložený den.")
    s5 = req["status"].get("5xx", 0)
    if req["total"] and s5 / req["total"] > 0.01:
        tips.append(f"Chybovost 5xx je {s5 / req['total'] * 100:.1f} % ({s5} požadavků) – podívej se na: " +
                    ", ".join(list(req["errors"].keys())[:3]))
    slow = sorted(((k, v[1] / v[0]) for k, v in req["paths"].items() if v[0] >= 20), key=lambda kv: kv[1], reverse=True)[:1]
    if slow and slow[0][1] > 1500:
        tips.append(f"Nejpomalejší cesta `{slow[0][0]}` má průměr {slow[0][1] / 1000:.1f} s – kandidát na cache.")
    if not tips:
        tips.append("Nic neodpovídá varovnému prahu – systém běžel v pohodě.")
    return tips[:6]


def generate_daily_report(live: dict = None):
    live = live or {}
    now = datetime.now()
    req = REQ.snapshot()
    d1 = _d1_section()
    tips = _advice(d1, req, live)

    # spolehlivost: 5xx a rezerva D1
    err_rate = (req["status"].get("5xx", 0) / req["total"]) if req["total"] else 0
    score = 100.0 - min(40, err_rate * 1000)
    if d1.get("ok"):
        score -= max(0, d1["w_pct"] - 60) * 0.5 + max(0, d1["r_pct"] - 60) * 0.5
        score -= {0: 0, 1: 5, 2: 15}.get(d1["tier"], 0)
    score = max(0, min(100, round(score)))
    color = 0x10b981 if score >= 90 else (0xf59e0b if score >= 70 else 0xef4444)

    fields = []
    if d1.get("ok"):
        top_w = sorted(d1["by_table"].items(), key=lambda kv: kv[1][1], reverse=True)[:5]
        top_r = sorted(d1["by_table"].items(), key=lambda kv: kv[1][0], reverse=True)[:3]
        peak = sorted(d1["hourly"].items(), key=lambda kv: kv[1][1], reverse=True)[:1]
        fields.append({"name": "🗄️ Databáze D1",
                       "value": (f"Zápisy **{_fmt(d1['w'])}/{_fmt(d1['wl'])}** ({d1['w_pct']:.0f} %) · čtení **{_fmt(d1['r'])}/{_fmt(d1['rl'])}** ({d1['r_pct']:.0f} %)\n"
                                 f"Režim: Tier {d1['tier']}" + (f" · špička {peak[0][0]}:00 UTC" if peak else "")),
                       "inline": False})
        if top_w:
            fields.append({"name": "✍️ Největší zápisy", "value": "\n".join(f"`{k}` {_fmt(v[1])}" for k, v in top_w), "inline": True})
        if top_r:
            fields.append({"name": "📖 Největší čtení", "value": "\n".join(f"`{k}` {_fmt(v[0])}" for k, v in top_r), "inline": True})
    else:
        fields.append({"name": "🗄️ Databáze D1", "value": f"Data nejsou dostupná ({d1.get('err', '?')})", "inline": False})

    s = req["status"]
    top_paths = sorted(req["paths"].items(), key=lambda kv: kv[1][0], reverse=True)[:4]
    fields.append({"name": "🌐 Web / API",
                   "value": (f"Požadavků: **{_fmt(req['total'])}** · 2xx {_fmt(s.get('2xx', 0))} · 4xx {_fmt(s.get('4xx', 0))} · **5xx {_fmt(s.get('5xx', 0))}**\n"
                             + "\n".join(f"`{k}` {_fmt(v[0])}× (Ø {v[1] / max(1, v[0]):.0f} ms)" for k, v in top_paths)),
                   "inline": False})
    if live:
        fields.append({"name": "🎮 Hráči dnes",
                       "value": (f"Aktivních: **{live.get('active_players', 0)}** · relací: {live.get('sessions', 0)} · odehráno: {_dur(live.get('total_minutes', 0))}\n"
                                 f"Špička online: **{req['peak_online']}**" + (f" (v {req['peak_online_at']})" if req['peak_online_at'] else "") +
                                 (f"\nTOP čas: {live['top_time_nick']} ({_dur(live.get('top_time_val', 0))})" if live.get("top_time_nick") else "")),
                       "inline": False})
    fields.append({"name": "💡 Doporučení", "value": "\n".join("• " + t for t in tips)[:1000], "inline": False})

    text = f"[DENNÍ REPORT {now:%d.%m.%Y}] spolehlivost {score} % | požadavků {req['total']} | 5xx {s.get('5xx', 0)}"
    return {
        "embed": {"title": f"📊 Denní systémový report – {now:%d.%m.%Y}", "description": f"Celková spolehlivost: **{score} %**",
                  "color": color, "fields": fields, "footer": {"text": "DataCoreBot · reálná data"}},
        "text_log": text, "health": {"overall_pct": score},
        "ai_summary": tips[0],
    }
