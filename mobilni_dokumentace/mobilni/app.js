/* =====================================================================
   OIS IDPK – mobilní aplikace · sdílené nastavení a pomocné funkce
   ---------------------------------------------------------------------
   CONFIG.DEMO = true  → všechno běží na ukázkových datech (VZOR), je vidět
                         zkušební panel. V ostrém provozu dej false.
   Zde je i smlouva s backendem (API) – napojení uděláš sám, vzhled na ní
   nezávisí.

   API (všechny odpovědi JSON):
     POST CONFIG.api.emailStart   {email}            → {ok:true}
     POST CONFIG.api.emailVerify  {email, code}      → {ok:true, token}   | {ok:false, reason:'code'|'expired'}
     GET  CONFIG.api.discordStart                    → {url}  (přesměruj na url; po návratu ?auth=discord&code=…)
     POST CONFIG.api.discordFinish {code}            → {ok:true, token}   | {ok:false}
     GET  CONFIG.api.webSession   (credentials)      → {ok:true, token}   | {ok:false}   (uživatel je přihlášen na webu)
     GET  CONFIG.api.me  (Authorization: Bearer …)   → {ok:true, name, role:'BETA_TESTER'|'DEVELOPER'|'SUPERADMIN'|'USER'|…}
   DŮLEŽITÉ: kontrola role v prohlížeči je jen pro zobrazení. Oprávnění
   MUSÍ vynutit i server (každé volání dat ověří roli z tokenu).
   ===================================================================== */
const CONFIG = {
  DEMO: false,
  start: '/mobilni-app/start.html',          // uvodni obrazovka nainstalovane aplikace
  install: '/mobilni-app/instalace.html',    // stranka "pridej na plochu"
  login: '/mobilni-app/prihlaseni.html',
  error: '/mobilni-app/chyba.html',
  home: '/mobilni-app',                      // hlavni aplikace (panel + ovladac) po prihlaseni
  webLogin: 'https://datacorebot.koyeb.app/',
  support: 'https://discord.gg/vmTagbC9mF',
  allowedRoles: ['BT', 'DEV', 'DEVELOPER', 'SA', 'SUPERADMIN', 'ADMIN', 'SM', 'BETA_TESTER'],
  api: {
    emailStart: '/api/auth/email/start',
    emailVerify: '/api/auth/email/verify',
    discordStart: '/api/auth/discord/start',
    discordDmStart: '/api/auth/discord-dm/start',
    discordDmVerify: '/api/auth/discord-dm/verify',
    discordFinish: '/api/auth/discord/status',
    webSession: '/api/mobilni/me',
    me: '/api/mobilni/me',
  },
};
const ROLE_LABEL = { BT: 'Beta tester', BETA_TESTER: 'Beta tester', DEV: 'Developer', DEVELOPER: 'Developer', SA: 'Superadmin', SUPERADMIN: 'Superadmin', ADMIN: 'Admin', SM: 'Spravce', SUPPORTER: 'Predplatitel', USER: 'Uzivatel' };

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const OIS = {
  standalone: () => matchMedia('(display-mode: standalone)').matches || matchMedia('(display-mode: fullscreen)').matches || navigator.standalone === true,
  platform: () => {
    const u = navigator.userAgent || '';
    if (/iPhone|iPad|iPod/.test(u) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)) return 'ios';
    if (/Android/i.test(u)) return 'android';
    return 'other';
  },
  param: (k) => new URLSearchParams(location.search).get(k),
  wait: (ms) => new Promise((r) => setTimeout(r, ms)),
  // Aplikace běží jen jako nainstalovaná: mimo ni pošli na instalaci (v DEMO vypnuto)
  guard(kind) {
    if (CONFIG.DEMO) return;
    if (kind === 'installed' && !OIS.standalone()) location.replace(CONFIG.install);
    if (kind === 'browser' && OIS.standalone()) location.replace(CONFIG.start);
  },
  // postupný vjezd prvků
  rise(root = document) {
    $$('[data-rise]', root).forEach((p) => Array.from(p.children).forEach((c, i) => c.style.setProperty('--i', i)));
  },
  // zkušební panel
  dev(groups) {
    if (!CONFIG.DEMO) return;
    const d = document.createElement('div');
    d.className = 'dev';
    d.innerHTML = '<button type="button">VZOR</button><div>' + groups.map((g) => '<b>' + g.title + '</b>' + g.items.map((x, i) => '<button type="button" data-g="' + groups.indexOf(g) + '" data-i="' + i + '">' + x[0] + '</button>').join('')).join('') + '</div>';
    d.firstChild.onclick = () => d.classList.toggle('open');
    d.lastChild.onclick = (e) => { const b = e.target.closest('[data-g]'); if (!b) return; groups[b.dataset.g].items[b.dataset.i][1](); d.classList.remove('open'); };
    document.body.appendChild(d);
  },
};
document.addEventListener('DOMContentLoaded', () => OIS.rise());

/* ---------- ikony (jednotný styl: čára 2,2 px, bez výplně) ---------- */
const ICONS = {
  mail: '<path d="M3.5 6.5h17v11h-17z"/><path d="M4 7.5l8 6 8-6"/>',
  chat: '<path d="M4 5.5h16v10.5H11l-4.5 3.5V16H4z"/><path d="M8.5 10.7h.01M15.5 10.7h.01"/>',
  web: '<circle cx="12" cy="12" r="8.5"/><path d="M3.5 12h17M12 3.5c2.6 2.4 2.6 14.6 0 17M12 3.5c-2.6 2.4-2.6 14.6 0 17"/>',
  go: '<path d="M9 5l7 7-7 7"/>',
  back: '<path d="M15 5l-7 7 7 7"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  check: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
  lock: '<rect x="5" y="10.5" width="14" height="9.5" rx="2"/><path d="M8.5 10.5V8a3.5 3.5 0 0 1 7 0v2.5"/>',
  retry: '<path d="M19.5 12a7.5 7.5 0 1 1-2.4-5.5"/><path d="M19.5 4.5v4h-4"/>',
  home: '<path d="M4 11l8-6.5 8 6.5M6 9.5V20h12V9.5"/>',
};
OIS.icons = () => $$('[data-i]').forEach((e) => {
  e.outerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + (ICONS[e.dataset.i] || '') + '</svg>';
});
document.addEventListener('DOMContentLoaded', () => OIS.icons());
