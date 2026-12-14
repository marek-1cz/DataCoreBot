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

## Ověření
- `python -m py_compile mobilni_app.py jr_api.py main.py`
- `node --check mobilni/app.js`
- Flask sondy: `_mobile_download_guard`, auto-login stavy, fingerprint cache, security scan.
- Živé sondy: `/mobilni-app/sw.js` (v9), `/mobilni-app/zvuky/*` (401 anonymně), `/api/jr/line?id=...` (200).
