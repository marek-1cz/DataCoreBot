## ===== SECTION: app_ping (main.py lines 5600-5720) =====
                return _cors_jsonify({"status": "hwid_error", "message": "ZĂMEK HWID/IP: NesouhlasĂ­."})
        else:
            if not db_ip or str(db_ip).strip() == "":
                try:
                    if db: db.table("users").update({"ip_address": client_ip}).eq("discord_id", discord_id).execute()
                except Exception: pass
        return _cors_jsonify({"status": "success", "app_id": str(user.get("app_id", ""))})
    except Exception as e: return _cors_jsonify({"status": "error", "message": str(e)})

_APP_PING_BUFFER = {}
_APP_PING_LOCK = threading.Lock()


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

            # V Tier 2 (nouzovĂ˝ reĹľim) nezapisujeme prĹŻbÄ›ĹľnĂ© minutovĂ© pingy do D1 vĹŻbec
            if d1_tier >= 2:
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
            with _APP_PING_LOCK:
                entry = _APP_PING_BUFFER.pop(buf_key, None)
                pending = entry["pending_mins"] if entry else 0
            updates = {
                "last_active": now_str,
                "is_online": False,

## ===== SECTION: submit_stats (main.py lines 3600-3720) =====
            if db:
                db.table("settings").upsert({"setting_key": "egress_used_gb", "setting_value": str(EGRESS_USED_GB)}).execute()
        except Exception: pass
    if 'limit_gb' in data:
        EGRESS_LIMIT_GB = float(data['limit_gb'])
    if 'warn_pct' in data:
        EGRESS_WARN_PCT = float(data['warn_pct'])
    if 'save_mode' in data:
        EGRESS_SAVE_MODE = bool(data['save_mode'])
    # Znovu vyhodnoĹĄ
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
        return _cors_jsonify({"status": "error", "message": "ChybĂ­ parametr linky."})
    if raw_line.startswith("user_") or raw_line.startswith("comm_") or ":::" in raw_line or "1794516125535" in raw_line or "user_732" in raw_line:
        return _cors_jsonify({"status": "ignored", "message": "UĹľivatelskĂ© a testovacĂ­ linky se do globĂˇlnĂ­ch statistik nezapoÄŤĂ­tĂˇvajĂ­."})
    
    # â”€â”€ VĹľdy normalizovat na oficiĂˇlnĂ­ 6mĂ­stnĂ© licenÄŤnĂ­ ÄŤĂ­slo (napĹ™. '734' -> '490734')
    line = normalize_line_number(raw_line)
    req_email = str(data.get("email", "")).strip().lower()
    if (not discord_id or discord_id in ("None", "OFFLINE-DRIVER", "NeznĂˇmĂ˝")) and req_email:
        discord_id = f"email-{req_email}"
    if discord_id in ("None", "OFFLINE-DRIVER", "NeznĂˇmĂ˝"):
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

    # â”€â”€ Deduplikace poĹľadavkĹŻ (proti nĂˇsobnĂ©mu odeslĂˇnĂ­ z klienta - IPC + Beacon + fetch)
    trip_uid = str(data.get("trip_uid", "")).strip()
    if trip_uid:
        dedup_key = f"uid:{trip_uid}"
    else:
        # Fallback deduplikace podle hrĂˇÄŤe, linky a pĹ™esnĂ©ho seznamu zastĂˇvek v oknÄ› 30 sekund
        stops_sig = ",".join(str(s).strip() for s in (stops or []))
        dedup_key = f"sig:{discord_id}:{line}:{stops_sig}"
    
    now_ts = time.time()
    with _STATS_DEDUP_LOCK:
        # Promazat starĂ© zĂˇznamy (starĹˇĂ­ neĹľ 60 sekund)
        expired = [k for k, ts in _STATS_DEDUP_CACHE.items() if now_ts - ts > 60]
        for k in expired:
            _STATS_DEDUP_CACHE.pop(k, None)
        
        if dedup_key in _STATS_DEDUP_CACHE and (now_ts - _STATS_DEDUP_CACHE[dedup_key] < 30):
            print(f"[STATS DEDUP] IgnorovĂˇn duplicitnĂ­ zĂˇznam pro linku {line} ({dedup_key})", flush=True)
            return _cors_jsonify({"status": "duplicate_ignored", "line": line, "message": "Statistika jiĹľ byla zapoÄŤtena."})
        
        _STATS_DEDUP_CACHE[dedup_key] = now_ts

    from collections import Counter
    # SpoÄŤĂ­tĂˇme poÄŤet vyhlĂˇĹˇenĂ­ kaĹľdĂ© zastĂˇvky na tomto spoji (napĹ™. 2x vyhlĂˇĹˇenĂˇ stejnĂˇ zastĂˇvka = 2x vyhlĂˇĹˇenĂ­)
    stop_counts = Counter(str(s).strip() for s in (stops or []) if str(s).strip())
    
    # 1. LokĂˇlnĂ­ 100% spolehlivĂ˝ zĂˇpis do SQLite (nezĂˇvislĂ˝ na RLS v Supabase)
    try:
        from local_db import local_record_stats
        local_record_stats(line, stops, discord_id)
    except Exception as e_loc:
        print(f"[STATS] Chyba lokĂˇlnĂ­ho zĂˇpisu: {e_loc}", flush=True)

    # 2. AtomickĂ˝ dĂˇvkovĂ˝ zĂˇpis do Cloudflare D1 (pĹ™i Tier >= 2 nechĂˇvĂˇme jen lokĂˇlnÄ› v SQLite)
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

## ===== SECTION: process_web_auth_discord (main.py lines 6440-6460) =====
        pass
    return None

def process_web_auth_discord(discord_id, client_ip):
    if not _rate_limit_check(f'auth_discord:{client_ip}', 10, 60):
        return {'status': 'error', 'message': 'PĹ™Ă­liĹˇ mnoho pokusĹŻ. Zkuste to za chvĂ­li.'}, 429
    discord_id_str = str(discord_id or '').strip()
    if not discord_id_str or not discord_id_str.isdigit():
        return {"status": "error", "message": "NeplatnĂ© Discord ID (musĂ­ bĂ˝t ÄŤĂ­selnĂ©)."}, 400
    db = get_db()
    if not db:
        return {"status": "error", "message": "DatabĂˇze nenĂ­ dostupnĂˇ."}, 500
    
    try:
        user = db.table("users").select("*").eq("discord_id", discord_id_str).execute().data
        token = str(uuid.uuid4())
        if not user:
            # UĹľivatel v DB neexistuje -> nevytvĂˇĹ™Ă­me ho pĹ™edem! VytvoĹ™Ă­ se aĹľ po kliknutĂ­ na tlaÄŤĂ­tko v DM.
            _PENDING_DISCORD_AUTH[discord_id_str] = {"token": token, "created_at": time.time()}
        else:
            db.table("users").update({"login_token": token}).eq("discord_id", discord_id_str).execute()

## ===== SECTION: discord_dm (main.py lines 7340-7510) =====
        return _apply_web_and_admin_cookies(resp, u, new_token)
    return jsonify({"confirmed": False})

def _resolve_discord_dm_user(identifier):
    """Najde uĹľivatele pro DM kĂłd podle Discord ID, pĹ™ezdĂ­vky nebo app_id."""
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
    """PoĹˇle 6mĂ­stnĂ˝ pĹ™ihlaĹˇovacĂ­ kĂłd do soukromĂ© zprĂˇvy na Discordu (mobilnĂ­ aplikace)."""
    import time as _t
    if not _rate_limit_check(f'discord_dm_start:{client_ip}', 5, 120):
        try:
            note_mobile_anomaly("discord_dm_rate_limit", f"IP: `{client_ip}`")
        except Exception:
            pass
        return {"status": "error", "message": "PĹ™Ă­liĹˇ mnoho pokusĹŻ. Zkuste to za chvĂ­li."}, 429
    user = _resolve_discord_dm_user(identifier)
    if not user:
        return {"status": "error", "message": "ĂšÄŤet jsme nenaĹˇli. Zkontroluj Discord ID nebo pĹ™ezdĂ­vku â€” musĂ­Ĺˇ mĂ­t ĂşÄŤet propojenĂ˝ s Discordem."}, 404
    if user.get("is_banned") or user.get("is_deleted"):
        return {"status": "error", "message": "Tento ĂşÄŤet je zablokovanĂ˝ nebo smazanĂ˝."}, 403
    discord_id = str(user.get("discord_id"))
    if not _rate_limit_check(f'discord_dm_to:{discord_id}', 3, 600):
        return {"status": "error", "message": "Na tento ĂşÄŤet uĹľ jsme kĂłd poslali. PoÄŤkej prosĂ­m chvĂ­li a zkus to znovu."}, 429
    db = get_db()
    if not db:
        return {"status": "error", "message": "DatabĂˇze nenĂ­ dostupnĂˇ."}, 500
    code = f"{_secrets.randbelow(1000000):06d}"
    expiry = int(_t.time()) + 600
    try:
        db.table("users").update({"login_token": code, "login_token_expires_at": expiry}).eq("id", user.get("id")).execute()
    except Exception as e:
        return {"status": "error", "message": f"DatabĂˇze nenĂ­ dostupnĂˇ: {e}"}, 500
    _EMAIL_VERIFY_FAILS[f"discord:{discord_id}"] = 0

    async def _send_dm():
        u = bot.get_user(int(discord_id)) or await bot.fetch_user(int(discord_id))
        if not u:
            raise RuntimeError("Discord uĹľivatel nenalezen")
        embed = discord.Embed(
            title="đź” PĹ™ihlĂˇĹˇenĂ­ do mobilnĂ­ aplikace OIS IDPK",
            description=(
                "NÄ›kdo poĹľĂˇdal o pĹ™ihlĂˇĹˇenĂ­ do mobilnĂ­ aplikace pod tvĂ˝m ĂşÄŤtem.\n\n"
                f"**TvĹŻj ovÄ›Ĺ™ovacĂ­ kĂłd:**\n### {code}\n\n"
                "Zadej ho v mobilnĂ­ aplikaci. KĂłd je platnĂ˝ 10 minut.\n"
                f"**IP adresa Ĺľadatele:** `{client_ip}`\n"
                "Pokud jsi to nebyl ty, kĂłd nikomu neposĂ­lej a nic nedÄ›lej â€” bez nÄ›j se nikdo nepĹ™ihlĂˇsĂ­."
            ),
            color=0x38bdf8,
        )
        await u.send(embed=embed)

    try:
        b_loop = get_bot_loop()
        if not b_loop:
            raise RuntimeError("Bot nebÄ›ĹľĂ­")
        fut = asyncio.run_coroutine_threadsafe(_send_dm(), b_loop)
        fut.result(timeout=15)
    except Exception as e:
        try:
            db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", user.get("id")).eq("login_token", code).execute()
        except Exception:
            pass
        print(f"[AUTH] Discord DM kĂłd se nepodaĹ™ilo odeslat: {e}", flush=True)
        return {"status": "error", "message": "OvÄ›Ĺ™ovacĂ­ zprĂˇvu se nepodaĹ™ilo poslat. Zkontroluj, Ĺľe mĂˇĹˇ na Discordu povolenĂ© soukromĂ© zprĂˇvy od ÄŤlenĹŻ serveru a jsi na naĹˇem serveru."}, 502
    return {"status": "success", "nick": user.get("nick") or ""}, 200


@app.route('/api/auth/discord-dm/start', methods=['POST'])
def api_auth_discord_dm_start():
    client_ip = _get_client_ip()
    data = request.get_json(silent=True) or {}
    identifier = str(data.get('discord_id') or data.get('identifier') or data.get('nick') or '').strip()
    if not identifier:
        return jsonify({"ok": False, "error": "ChybĂ­ Discord ID nebo pĹ™ezdĂ­vka."}), 400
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
        return jsonify({"ok": False, "error": "ChybĂ­ Discord ID nebo platnĂ˝ ovÄ›Ĺ™ovacĂ­ kĂłd.", "reason": "code"}), 400
    client_ip = _get_client_ip()
    user0 = _resolve_discord_dm_user(identifier)
    if not user0:
        return jsonify({"ok": False, "error": "ĂšÄŤet jsme nenaĹˇli.", "reason": "code"}), 404
    discord_id = str(user0.get("discord_id"))
    if not _rate_limit_check(f'discord_dm_verify:{client_ip}:{discord_id}', 10, 300):
        try:
            note_mobile_anomaly("discord_dm_verify_rate_limit", f"IP: `{client_ip}`")
        except Exception:
            pass
        return jsonify({"ok": False, "error": "PĹ™Ă­liĹˇ mnoho pokusĹŻ. Zkuste to prosĂ­m za chvĂ­li.", "reason": "code"}), 429
    db = get_db()
    if not db:
        return jsonify({"ok": False, "error": "DatabĂˇze nenĂ­ dostupnĂˇ.", "reason": "code"}), 500
    try:
        rows = db.table("users").select("*").eq("id", user0.get("id")).execute().data or []
    except Exception:
        rows = []
    if not rows:
        return jsonify({"ok": False, "error": "ĂšÄŤet jsme nenaĹˇli.", "reason": "code"}), 404
    user = rows[0]
    expected = str(user.get("login_token") or "").strip()
    exp = _safe_int(user.get("login_token_expires_at"))
    fails_key = f"discord:{discord_id}"
    if not expected or _is_reserved_login_token(expected):
        return jsonify({"ok": False, "error": "KĂłd je neplatnĂ˝ nebo jiĹľ vyprĹˇel. Nech si poslat novĂ˝.", "reason": "expired"}), 400
    if exp and _t.time() > exp:
        try:
            db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", user.get("id")).execute()
        except Exception:
            pass
        _EMAIL_VERIFY_FAILS.pop(fails_key, None)
        return jsonify({"ok": False, "error": "KĂłd vyprĹˇel. Nech si poslat novĂ˝.", "reason": "expired"}), 400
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
            return jsonify({"ok": False, "error": "PĹ™Ă­liĹˇ mnoho neplatnĂ˝ch pokusĹŻ. Nech si poslat novĂ˝ kĂłd.", "reason": "code"}), 429
        return jsonify({"ok": False, "error": "ZadanĂ˝ kĂłd nesouhlasĂ­.", "reason": "code"}), 400
    if user.get("is_banned") or user.get("is_deleted"):
        try:
            db.table("users").update({"login_token": "", "login_token_expires_at": 0}).eq("id", user.get("id")).execute()
        except Exception:
            pass
        return jsonify({"ok": False, "error": "Tento ĂşÄŤet je zablokovanĂ˝ nebo smazanĂ˝.", "reason": "code"}), 403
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

## ===== SECTION: mobile_page (main.py lines 5980-6030) =====
                if not resolved_discord_id and u_match.get("discord_id"):
                    resolved_discord_id = str(u_match["discord_id"])
                if not resolved_email and u_match.get("email"):
                    resolved_email = str(u_match["email"])

        final_discord_id = resolved_discord_id or contact_discord or d_id or "WebovĂ˝ formulĂˇĹ™"

        saved_msg = msg
        if image_url:
            if image_url.startswith("data:image/"):
                saved_msg += "\n\nđź“· [PĹ™iloĹľen screenshot ze souboru (.png/.jpg)]"
            else:
                saved_msg += f"\n\nđź“· [PĹ™iloĹľenĂ˝ screenshot: {image_url}]"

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
            log_title = "đź› HLĂĹ ENĂŤ CHYBY Z WEBU"; log_color = 0xef4444
        elif type_str in ["NOTIF", "MAP_NOTIF"]:
            log_title = "đź”” PROBLĂ‰M S NOTIFIKACEMI / SLEDOVĂNĂŤM"; log_color = 0xf59e0b
        elif type_str == "MAP_DATA":
            log_title = "đźšŚ CHYBÄšJĂŤCĂŤ SPOJ NEBO LINKA"; log_color = 0x38bdf8
        elif type_str == "GTFS":
            log_title = "đź“Š DOTAZ K GTFS / JĂŤZDNĂŤM ĹĂDĹ®M"; log_color = 0x6366f1
        elif type_str == "FEEDBACK":
            log_title = "đź’ˇ NĂVRH NA VYLEPĹ ENĂŤ Z WEBU"; log_color = 0x10b981
        elif type_str == "QUESTION":
            log_title = "âť“ DOTAZ / PODPORA Z WEBU"; log_color = 0x38bdf8
        elif type_str == "GENERAL":
            log_title = "đź’¬ OBECNĂ ZPRĂVA Z WEBU"; log_color = 0xa855f7
        else:
            log_title = "đź“ NOVĂť PODNÄšT / OSTATNĂŤ"; log_color = 0x8b5cf6


## ===== SECTION: get_user_app_keys (main.py lines 1560-1620) =====
            return "đź”Ť VyhledĂˇvaÄŤ Bing"
        if "datacorebot.koyeb.app" in ref_low:
            return "đź”„ InternĂ­ navigace v rĂˇmci webu"
        return f"đź”— Odkaz z webu: `{ref}`"

    try:
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        for param in ('ref', 'source', 'utm_source', 'src', 'from', 's'):
            if param in qs and qs[param]:
                val = qs[param][0]
                return f"đźŽŻ Odkaz s parametrem: `{param}={val}`"
    except Exception:
        pass

    return "âžˇď¸Ź PĹ™Ă­mĂ˝ pĹ™Ă­stup (zadanĂˇ URL / zĂˇloĹľka / odkaz v privĂˇtnĂ­m oknÄ›)"

def detect_device(ua_str):
    ua = (ua_str or "").lower()
    if not ua:
        return "NeznĂˇmĂ© zaĹ™Ă­zenĂ­"
    device = "đź’» PoÄŤĂ­taÄŤ"
    if any(m in ua for m in ("android", "iphone", "ipad", "mobile")):
        if "iphone" in ua:
            device = "đź“± Apple iPhone"
        elif "ipad" in ua:
            device = "đź“± Apple iPad"
        elif "android" in ua:
            device = "đź“± Mobil (Android)"
        else:
            device = "đź“± Mobil"
    elif "windows" in ua:
        device = "đź’» Windows PC"
    elif "macintosh" in ua or "mac os" in ua:
        device = "đź’» Mac"
    elif "linux" in ua:
        device = "đź’» Linux"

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
    """ZaznamenĂˇ nĂˇvĹˇtÄ›vu webu do lokĂˇlnĂ­ SQLite databĂˇze a odeĹˇle pĹ™ehled do Discord logu."""
    def _worker():
        try:
            if not ip:
                return
            now_ts = time.time()
            source = format_visitor_source(referrer, full_url)

