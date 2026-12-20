# Předání práce – OIS IDPK / DataCoreBot (Flask + Discord bot, Koyeb)

Dokument pro agenta, který dostane tento ZIP. Rozbal ho přes projekt (`KOMPLETNI_PROJEKT_OIS_IDPK/`), zachovej strukturu složek. Skutečná aplikace je `backend_a_web/main.py` (~16 tis. řádků, spouští se `python main.py`). `ois_idpk_cely_projekt.py` NENÍ hlavní aplikace.

## 0. Hned po rozbalení
1. Smaž `backend_a_web/stats.html` (už se nepoužívá).
2. Nastav env proměnné na Koyebu (viz `ZMENY_A_NASAZENI.md`): `CF_D1_TOKEN`, `TURSO_AUTH_TOKEN`, `FLASK_SECRET_KEY`, `SMTP_EMAIL`, `SMTP_PASSWORD`, volitelně `GITHUB_TOKEN`, `CF_ANALYTICS_TOKEN`. Původní klíče byly v kódu → musí se zneplatnit.
3. Nasaď, sleduj log: hledej `[IDENTITY]`, `[D1 FORECAST]`/varování D1, `Flask secret` varování.

## 1. Co se změnilo (podle zadání majitele)
| Bod | Změna | Soubory |
|---|---|---|
| Podstránky bez motivů/animací, nefunkční ozubené kolo a účet | Sdílená „skořápka“: motivy, přechody stránek (View Transitions), panel Nastavení. Generuje se skriptem z `new_web.html`. Kolo už nepřesměrovává na `/`. Při 401 z `/api/auth/me` se maže stará cache profilu. Výjimky bez lišty: led panel, mapa, mapa_admin, dashboard, interiér mobilní PWA. 404 záměrně bez lišty. | `static/ois-shell.js/.css`, `tools/build_shell.py`, `podpora/ucet/login/historie/jizdni-rad/chyba-404.html` |
| /stats | `/stats` renderuje SPA (`new_web.html`). Čas v minutách → „N min“ / „H h M min“. Živé obnovování 30 s. Nová statistika: online teď, dnes celkem, nejrušnější hodina, průměrná relace. Odstraněno dvojí započítání v `/api/stats/summary` a `/api/submit_stats`. Adaptivní cache souhrnu (300/900/1800 s dle D1 tier). | `main.py`, `new_web.html` |
| Dashboard – mizení rolí | Příčina: `on_member_update` (Discord) přepisoval roli v DB při každé změně rolí (i naší vlastní synchronizací) + starý `users_backup.json` přebíjel cloud. Opraveno (ochranné okno 90 s, porovnání před/po, `_dirty` pole v záloze, resync vlákno). | `main.py`, `turso_db.py` |
| Dashboard – naposledy hráno / online | Živý stav z pingů aplikací (`_LAST_SEEN`), práh offline 900 s, opraveno nespouštění úklidového vlákna. | `main.py` |
| Nicky „Neznámý“ + zaměněná ID | Nový `_best_nick(u)` (skutečný nick → jméno z Discordu → část e-mailu → `Hráč #app_id`), použit ve statistikách i dashboardu. `ensure_user_in_db` přepíše i zástupné nicky. Smyčka `_identity_repair_loop` (po 4 min, pak po 3 h) doplní špatné nicky. Endpoint `/api/admin/identity_audit` (superadmin; `?fix=1` opraví nicky) hlásí duplicitní a mimo-rozsah `app_id`. **app_id se automaticky nemění.** | `main.py` |
| D1 limity + ranní report | `cloudflare_d1.py`: telemetrie po tabulkách/hodinách, předpověď (30 %, 50 %, projekce ≥95 % do konce dne UTC), dřívější Tier prahy (45k zápisů / 2,25M čtení). Nový `daily_report_v2.py` s reálnými daty a doporučeními „co omezit“. Nahrazuje `daily_reporter.py` (soubor zůstává, ale nepoužívá se). | `cloudflare_d1.py`, `daily_report_v2.py`, `main.py` |
| Nabídka propojení Discordu | `static/ois-discord-nudge.js`: jen uživatelé s e-mailem a BEZ `discord_id`; max 1× za 10 dní; „Nezobrazovat“ = 90 dní. Neběží na `/ucet`, `/login`, mapách, dashboardu. | `static/ois-discord-nudge.js`, `new_web.html`, podstránky |
| Mapa + mobilní auto-přihlášení | `interaktivnimapa.py`: `find_user_by_session_token()` + `_map_session_token()` (Bearer / X-Session-Token / cookie). Nový `/api/auth/session_bridge`; mobilní PWA při 401 zkusí obnovit cookie. | `interaktivnimapa.py`, `main.py`, `mobilni_app.html` (obě kopie) |
| Bezpečnost | Odstraněna natvrdo vložená tajemství (CF D1, Turso, GitHub token, Gmail heslo, veřejný Flask secret). `session_manager.find_user_by_session_token`: token se validuje (injekce do PostgREST filtru `or_`). `ois_idpk_interni.py`: náhodný secret. | viz soubory |

## 1b. Dodatek: proč se D1 blokovalo každé ráno (~02:00 místního času)
Cloudflare D1 se resetuje v 00:00 UTC (= 01:00 v Praze). Našly se dvě příčiny v `cloudflare_d1.py`:
1. **Příliš široká detekce chyby**: jakákoli odpověď obsahující text „limit exceeded“ (i např. o velikosti dotazu) spustila „hard“ blokaci do 00:05 UTC následujícího dne, tj. až ~23 h. Nově `_pause_for()`: do půlnoci se blokuje jen když to potvrzují i naše čítače (≥ 70 % free limitu); jinak pauza 15 min a text chyby se zaloguje (`[D1] Chyba limitu … NEpotvrzena`). **Po nasazení si v logu přečti ten text – ukáže skutečnou příčinu.**
2. **Hodinová „pojistka“** byla čistě poměrná (v 01:00 UTC jen ~11 % denního limitu) → ranní špička po resetu (obnova cache, buffery) ji spolehlivě překročila. Nově `_pace_limit()`: rezerva 30 % denního limitu už od rána, denní strop beze změny.
Poslední snímek `d1_budget.json` (13. 12.): 50 529 zápisů / 1 820 785 čtení za den – pod limity Cloudflare (100 000 / 5 000 000). Skutečný hlavní spotřebitel se zjistí z nové telemetrie (`by_table`, `hourly` v `d1_budget.json`, denní report „Doporučení“).

## 2. Důležité technické poznámky
- `get_db()` = fasáda `turso_db.get_turso_db()`; většina tabulek je směrovaná na Cloudflare D1 (`_D1_ROUTED_TABLES`), lokální zálohy: `users_backup.json`, `local_db.py`, `d1_sync_queue`.
- Při D1 Tier ≥ 1 se analytické zápisy zahazují/slučují – statistiky z aplikací mohou být v úsporném režimu neúplné (viz `cloudflare_d1.py`, `ESSENTIAL_D1_TABLES`).
- Shell se regeneruje: `python tools/build_shell.py` (z `backend_a_web/`), pokud se změní témata v `new_web.html`.
- Chybí v balíčku (nebyl dodán): **`mobilni_app.py`** (server `/api/mobilni/*`) a `html_templates.py`, pokud existuje. Kontrola, zda mobilní „nejsem přihlášen“ nevzniká tam (viz níže).

## 3. Co nebylo možné ověřit / udělat
- Žádný přístup k produkci ani k databázi → nic nebylo testováno proti reálným datům; testy byly jen v Playwrightu s atrapou API.
- `mobilni_app.py` nebyl k dispozici → server mobilního přihlášení a statistik nejde upravit. Doporučení: ověř, že `/api/mobilni/me` přijímá cookie `web_session_token` i hlavičku `Authorization: Bearer`, vrací `{allowed, nick, role, error}`, a že statistiky z mobilu (linky/zastávky) ukládá stejnou cestou jako `/api/submit_stats`.
- Klientské skripty Electronu a mobilu pro odesílání statistik vypadaly správně (`submitStats`, `trackStopAnnouncement`, `submitRideStats`); chybějící linky/zastávky tedy nejspíš mizí na serveru (D1 tier / mobilní modul). Ověř v logu po nasazení.
- Změna `app_id` u duplicit se nedělá automaticky (mohla by rozbít propojení v aplikacích) – nejdřív `/api/admin/identity_audit`.
- Propisování e-mailů z Discordu do dashboardu: ošetřena jen část s nicky a ID.

## 4. Testovací checklist po nasazení
1. `/podpora`, `/ucet`, `/login`, `/historie`, `/jizdni-rad`: ozubené kolo otevře Nastavení, motiv/akcent se změní, účet se otevře po kliknutí na profilovku, přechod mezi stránkami je animovaný.
2. `/stats` načte hlavní web s lištou; po odehrání relace se „Dnes“ obnoví do 30 s; pod 1 h se ukazují minuty.
3. Dashboard: přiděl roli → po 5 min stále drží; „naposledy hráno“ se mění; nicky nejsou „Neznámý“.
4. Mapa: odeslání notifikace jako přihlášený uživatel funguje.
5. Mobil: `/mobilni-app/start.html` → bez ručního přihlášení vstoupí, pokud web session platí.
6. Další ráno: report v Discord logu obsahuje reálná čísla a doporučení.
7. Uživatel s e-mailem bez Discordu vidí po ~7 s kartu „Přidej si Discord účet“ nanejvýš jednou za 10 dní; uživatel s Discordem nikdy.

## 1d. Interaktivní mapa a zápisy do D1 (audit)
Mapa už měla ochrany (cooldown 5 min na vůz u depot_history, nic v Tier 2, save_state po 300/1200 s, hromadný dump spz cache vypnutý). Doplněno v `interaktivnimapa.py`:
- `bus_trips` do D1: denní strop `D1_BUS_TRIPS_DAILY_CAP` (výchozí 2500), jen v Tier 0 (lokální SQLite má vše).
- `depot_history`: vedlejší UPDATE (`pvvd_lost_at`, `spz`) jen v Tier 0.
Doporučení: po nasazení sledovat `by_table` / `hourly` v D1 telemetrii (daily report) – ukáže skutečného největšího spotřebitele. Pro přesná čísla nastavit `CF_ANALYTICS_TOKEN`.
