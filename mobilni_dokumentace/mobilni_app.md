# Mobilní aplikace OIS IDPK — dokumentace

## Přehled
Mobilní verze desktopové palubní aplikace OIS IDPK. PWA servírovaná z Flasku, 1:1 dle desktopu (ovladač 380×750, panel 1200×800). Přístup pouze role BT, DEV, SA (admin bypass ADMIN/SM).

## Klíčové soubory
- `mobilni_app.py` — Flask blueprint `mobilni_app_bp`, routy, auth, cache, DB, bezpečnostní hlavičky, SW.
- `mobilni_app.html` — kanonický soubor aplikace (zdroj pravdy). Kopie: `mobilni/mobilni_app.html` (sync přes Copy-Item).
- `mobilni/` — shell: `start.html`, `prihlaseni.html`, `instalace.html`, `chyba.html`, `app.css`, `app.js`, `desktop.html`.
- `mobilni_linky/*.txt` — desktop linky s hlášením.
- `static/fonts/`, `static/img/ois_mobil_*.png`, `static/img/mobilni_shot_*.webp`, `static/zvuky/`.
- `gtfs_stops_idpk.db`, `gtfs_routes_index.json`, `mobilni_activity.db`, `mobilni_errors.db`.

## Routy
- `/mobilni-app` → redirect podle zařízení/role na start.html nebo chyba 403.
- `/mobilni-app/<page>` shell stránky (start, prihlaseni, instalace, chyba + css/js).
- `/mobilni-app/manifest.webmanifest`, `icon-*.png`, `sw.js` — veřejné (Chrome bez cookies).
- `/api/mobilni/me`, `/api/mobilni/desktop-lines`, `/api/mobilni/desktop-line`, `/api/mobilni/client-log`, `/api/mobilni/app_ping` (na webu).
- `/mobile` — web stránka „Mobilní verze“ s QR a screenshoty.

## PWA a shell
- Manifest: start_url `/mobilni-app/start.html`, id stejné, barvy `#03568a`, ikony ois_mobil.
- SW v9: network-first, API odpovědi nikdy nekešuje, manifest/ikony/sw.js nikdy neinterceptuje.
- Shell tok: prohlížeč → instalace.html → ikona → start.html → prihlaseni.html → CONFIG.home=/mobilni-app.
- `prihlaseni.html` nemá `OIS.guard('installed')` (prevence QR smyčky), má 6s bootload pojistku.

## Auth a role
- `_check_mobile_auth()`: bypass ADMIN/SM, jinak session; 401 unauth, 403 banned/disabled/forbidden.
- Povolené role: BT, DEV, DEVELOPER, SA, SUPERADMIN, ADMIN, SM, BETA_TESTER.
- `_mobile_download_guard()` chrání zvuky a linky.
- Rate-limit e-mail auth: globální + per-email; anomaly při překročení.
- Discord DM: `/api/auth/discord-dm/start|verify`, 6místný kód do DM, 10 min platnost, 5 špatných pokusů zneplatní.

## Cache a spolehlivost
- Desktop linky: fingerprint (názvy + mtime), warmup při startu serveru, TTL nahrazeno fingerprintem.
- GTFS: statický `gtfs_routes_index.json` (251+ tras), invalidace podle mtime DB, denní update každých 6h atomicky do `gtfs_stops_idpk.db`.
- Zvuky: fronta max 4 souběžně, dedup URL, elementy drženy v paměti.
- Loading indikátor „Načítání…“.

## Bezpečnost
- CSP, X-Frame-Options DENY, nosniff, Referrer-Policy no-referrer, Permissions-Policy.
- Zvuky a linky vyžadují přihlášení.
- Path traversal vrací 404.
- Client-log limit 60/hod na uživatele.
- Anomaly monitoring (30/60 za 5 min → Discord report 1×/15 min).

## Funkce mobilní aplikace
- Mobilní verze desktopové aplikace
- Instalace PWA na plochu
- Instalace přes QR kód
- Přihlášení e-mailem s kódem
- Přihlášení Discord DM kódem
- Přístup pouze BT/DEV/SA
- Originální linky s hlášením
- Celá GTFS databáze IDPK
- Hledání linek podle čísla
- Výběr zastávek OD a DO
- Staré i plánované spoje
- Spoje všech typů dnů
- Automatické hlášení zastávek
- Hlášení podle jízdního řádu
- Hlášení podle zpoždění
- Klasické hlášení po čase
- Manuální vyhlášení ťuknutím
- Zvuky přednačítané po výběru
- Bezzvučný režim celé jízdy
- Tlačítko STOP blikající
- Režimy panel, ovladač, mini
- Zvětšený panel na celé obrazovce
- Vlastní rozložení tlačítek
- Customizovatelná gesta na panelu
- Fiktivní čas a zpoždění
- Náhodná linka po jízdě
- Naposledy použité linky
- Bahnschrift písmo jako desktop
- Denní aktualizace GTFS dat
- Offline záloha stránek a zvuků
- Statistiky sdílené s desktopem
- Poslední spuštění v dashboardu
- Chybové hlášení jedním ťukem

## Provoz a infrastruktura
- Produkce: Koyeb `https://datacorebot.koyeb.app`, auto-deploy z `main` branch GitHubu (cca 1 minuta po pushi).
- Repo: `https://github.com/marek-1cz/DataCoreBot.git`.
- Lokální vývoj: Flask + Discord bot v jednom procesu (`main.py`), port dle env (default 5000/8080).
- Python 3.11, venv v `DataCoreBot/.venv`, Windows PowerShell 5.1.
- Ignorované soubory (necommitovat): `d1_budget.json`, `turso_budget.json`, `summary_backup.json`, `launcher-prihlaseni.html`, `.kilocode/`, runtime DB (`mobilni_activity.db`, `mobilni_errors.db`, `gtfs_stops_idpk.db`).

## Proměnné prostředí (tajné — nikdy necommitovat)
- `DISCORD_TOKEN` — token Discord bota (povinný pro DM a anomaly reporty).
- `GITHUB_REPOSITORY` — default `marek-1cz/DataCoreBot` (pro GTFS release URL).
- `DISCORD_GUILD_ID`, `ADMIN_BYPASS_*`, `DATABASE_URL`/`TURSO_*`/`SUPABASE_*` — dle main.py.
- `KOYEB_*` — deploy config.

## Databáze a schéma
- `gtfs_stops_idpk.db` (SQLite, read-only URI): tabulky `stops`, `routes`, `trips`, `stop_times`, `calendar`, `calendar_dates`. 518 tras, 2580 zastávek, 9051 spojů, 135164 stop_times.
- `mobilni_activity.db`: `mobile_activity(user_key TEXT PRIMARY KEY, nick TEXT, last_seen TEXT)`. Klíče: discord_id / id / app_id. Throttle 60s.
- `mobilni_errors.db`: `client_errors(id, nick, role, kind, detail, url, line_short, ua, created_at)`.
- `users` (Supabase/Turso): `login_token`, `login_token_expires_at`, `last_active`, `is_online`, `launch_count`, `total_time`, `role`, `is_banned`, `is_deleted`, `discord_id`, `email`.
- `.current_gtfs_version` — tag posledního staženého releasu.

## Skripty a nástroje (v `C:\Users\marek\AppData\Local\Temp\kilo\`)
- `gen_routes_index.py` / `gen_routes_index2.py` — generuje `gtfs_routes_index.json` z aktuální DB (spouštět při novém GTFS releasu).
- `check_js_all.py` — kontrola JS syntaxe všech souborů.
- `test_autologin.py`, `test_security_scan.py`, `test_fp_cache.py`, `test_stale_id.py`, `test_trips_days.py`, `test_jr_cold2.py`, `test_desktop_cache.py`, `test_fonts.py`, `test_qr_loop.py` — Flask sondy.
- `make_shots.py`, `process_shots.py` — generování WEBP screenshotů (Chrome 412×880 scale 2, seed jízdy linky 736).
- `rewrite_random.py` — přepis random trip logiky.
- `live_gtfs_check.py`, `live_gtfs_line_check.py` — živé sondy.

## Interní detaily implementace
- `_parse_desktop_line_file()` parsuje `.txt` linky; fuzzy match trip stops (bez diakritiky, expanze zkratek, min. 2 shodné tokeny, práh 0.45).
- `_interp_trip_times()` interpoluje chybějící časy zastávek.
- `_gtfs_zone_map()` čte zóny ze stop tabulky (read-only).
- `_resolve_line_route_ids()` řeší zastaralá route_id přes raw_short z indexu.
- `_resolve_discord_dm_user()` hledá uživatele podle Discord ID / přezdívky / app_id.
- `_mint_session_for_user()`, `_apply_web_and_admin_cookies()` — mint session po Discord DM verify.
- `_invalidate_session_cache(user_id=...)` — okamžitá revokace při BANu.
- `_record_mobile_activity()` — throttle 60s, zápis do SQLite.
- `_track_anomaly()` — okno 300s, práh 30/60, report 1×/900s přes Discord `send_log`.
- `_mobile_security_headers()` — CSP s `unsafe-inline` (nutné pro inline JS), font-src self data.

## Známé omezení a TODO
- Font panelu: Android bez Windows Bahnschrift; fallback Barlow Condensed (webfont subset woff2).
- Launcher SHA-256: server neposílá `sha256`/`size`/`filename` v `/api/web/download-status`; setting `launcher_sha256` nenalezen; Content-Length jen když upstream. Týká se jen PC verze.
- Discord DM frontend (`mobilni/prihlaseni.html` sekce `v-discord`) je zatím mock — backend hotový, frontend needělán.
- Propojení web+mobil+desktop: `/api/mobilni/me` má app_key/email, ale mobilní `app_ping`/`submit_stats` se stejným `trip_uid` jako desktop ještě nedodělané; playlog zařízení z verze relace (mobilni vs PC).
- Perzistentní zápis stats linek/zastávek do Turso/Supabase i při ochraně D1 (local_record_stats jen lokální DB).
- Auto-login v `start.html`/`prihlaseni.html` edity hotové, ale neověřené proti všem stavům (částečně otestováno).
- GTFS mojibake: `route_long_name` v DB je v Windows-1250 (např. `St��bro`), ale zobrazuje se OK v UI díky UTF-8? Ověřit na živo.
- Screenshoty na `/mobile` jsou zatím placeholder WEBP; uživatel si udělá vlastní (snadno vyměnitelné 1:1).
- Otázka „aktualizuje se to po pushi na GitHub samo po minutě?“ — Koyeb auto-deploy + SW network-first + bump verze (v9). Odpověď: ano, cca 1 minuta.

## Návrhy vylepšení pro agenta
1. Implementovat Discord DM frontend v `mobilni/prihlaseni.html` (formulář Discord ID/přezdívka, endpointy, resend dle flow `discord_dm`).
2. Dodělat mobilní `app_ping` (start/ping/stop) + `submit_stats` se stejným `trip_uid` jako desktop → sdílené statistiky.
3. Playlog zařízení z verze relace (mobilni vs PC) místo natvrdo `PC (Windows)`.
4. Zrušit EGRESS gate pro cloud user stats, perzistentní zápis do Turso/Supabase i při ochraně D1.
5. Opravit mojibake v `route_long_name` (encoding při importu GTFS).
6. Přidat endpoint `/api/web/download-status` s `sha256`/`size`/`filename` pro launcher.
7. Bahnschrift webfont: sjednotit data URI (Barlow 700) vs Barlow Condensed (woff2).
8. Přidat offline fallback pro GTFS data (cache posledního známého seznamu linek).
9. Přidat testy pro gesta (unit testy v JS).
10. Přidat Sentry/error tracking místo vlastního client-log.

## Příkazy pro agenta
- Kompilace: `python -m py_compile mobilni_app.py jr_api.py main.py`
- JS check: `node --check mobilni/app.js`
- Flask sondy: spusť skripty v `C:\Users\marek\AppData\Local\Temp\kilo\test_*.py`
- Sync appky: `Copy-Item -LiteralPath "C:\Users\marek\Desktop\testa\DataCoreBot\mobilni_app.html" -Destination "C:\Users\marek\Desktop\testa\DataCoreBot\mobilni\mobilni_app.html" -Force`
- Commit: `git add -- <soubory>; git commit -m "..."; git push`
- Nikdy necommitovat: `d1_budget.json`, `turso_budget.json`, `summary_backup.json`, `launcher-prihlaseni.html`, `.kilocode/`, runtime DB.

## Kontakt a podpora
- Web podpora: `https://datacorebot.koyeb.app/podpora`
- Repo: `https://github.com/marek-1cz/DataCoreBot.git`


## Zdrojové soubory v této složce (pro agenta)
- `mobilni_app.py` — Flask blueprint, routy, auth, cache, DB, bezpečnost, SW.
- `mobilni_app.html` — kanonická aplikace (zdroj pravdy). Kopie v `mobilni/mobilni_app.html` musí být synchronní.
- `jr_api.py` — GTFS cache, search, get_line, get_trips.
- `main_mobile_sections.py` — extrahované mobilní sekce z `main.py` (app_ping, submit_stats, discord_dm, /mobile, _get_user_app_keys).
- `mobilni/` — shell stránky + app.css + app.js.
- `static_fonts/`, `static_img/` — fonty a ikony/screenshoty.
- `gtfs_routes_index.json` — statický index tras (251+).
- Skripty `test_*.py`, `check_*.py`, `gen_*.py`, `live_*.py`, `make_shots.py`, `process_shots.py`, `rewrite_random.py`.

## Instrukce pro agenta
1. Před úpravou čti vždy kanonický `mobilni_app.html`, pak edituj, pak synchronizuj kopii `mobilni/mobilni_app.html` přes Copy-Item.
2. Po každé úpravě: `python -m py_compile mobilni_app.py jr_api.py` a `node --check mobilni/app.js` (pokud existuje).
3. Flask sondy v této složce spouštěj s venv pythonem, upravuj cesty k DataCoreBot rootu (sys.path.insert).
4. Commituj jen zamýšlené soubory; nikdy `d1_budget.json`, `turso_budget.json`, `summary_backup.json`, `launcher-prihlaseni.html`, `.kilocode/`, runtime DB.
5. Po pushi ověř živě na `https://datacorebot.koyeb.app` (redeploy cca 1 min).
6. Při novém GTFS releasu spusť `gen_routes_index2.py` a commitni nový `gtfs_routes_index.json`.
7. Neupravuj cizí části skriptů bez potvrzení; komunikuj česky a stručně.
8. Bezpečnost: zvuky a linky vyžadují přihlášení; API odpovědi SW nekešuje; path traversal vrací 404.

## Ověření
- `python -m py_compile mobilni_app.py jr_api.py main.py`
- `node --check mobilni/app.js`
- Flask sondy: `_mobile_download_guard`, auto-login stavy, fingerprint cache, security scan.
- Živé sondy: `/mobilni-app/sw.js` (v9), `/mobilni-app/zvuky/*` (401 anonymně), `/api/jr/line?id=...` (200).
