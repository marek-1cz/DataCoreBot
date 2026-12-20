# OIS IDPK – opravy (rozbal přes projekt, struktura složek zachována)

## SMAZAT ručně (v balíčku jako soubor nejde)
- `backend_a_web/stats.html` – starý samostatný stránka statistik. `/stats` nově renderuje hlavní web (new_web.html).

## POVINNÉ PŘED NASAZENÍM (Koyeb → Environment variables)
Z kódu jsem odstranil natvrdo vložená tajemství (byla v zipu). Tyto klíče **zneplatni / vygeneruj nové** a nastav jako proměnné:
- `CF_D1_TOKEN` (Cloudflare D1), volitelně `CF_ANALYTICS_TOKEN` (Account Analytics: Read – přesné počty z Cloudflare)
- `TURSO_AUTH_TOKEN`
- `FLASK_SECRET_KEY` (dlouhý náhodný řetězec)
- `SMTP_EMAIL`, `SMTP_PASSWORD` (Gmail app password)
- volitelně `GITHUB_TOKEN` (záloha do Gistu)
Bez nich D1/Turso/e-mail nepoběží.
