#!/usr/bin/env python3
"""Vygeneruje sdílenou 'skořápku' (static/ois-shell.css + static/ois-shell.js) z new_web.html,
aby podstránky (podpora, ucet, login, ...) měly stejná témata, nastavení a přechody jako hlavní web.
Spuštění:  python tools/build_shell.py   (z adresáře backend_a_web)"""
import re, pathlib
BASE = pathlib.Path(__file__).resolve().parent.parent
src = (BASE / 'new_web.html').read_text(encoding='utf-8')
L = src.split('\n')
def lines(a, b):  # 1-based, včetně
    return '\n'.join(L[a-1:b])

def find(marker, start=0):
    for i in range(start, len(L)):
        if marker in L[i]:
            return i + 1
    raise SystemExit('marker nenalezen: ' + marker)

# ---------- JS ----------
perf_s = find('Výkonnostní profil: při prvním načtení')
perf_head = lines(perf_s + 1, find('</script>', perf_s) - 1)
th_s = find('uložená nastavení (bezpečně)')
th_e = find("window.addEventListener('online'", th_s)
theme = lines(th_s, th_e)
pm_s = find('v20: rychlé určení profilu')
pm_e = find('</script>', pm_s) - 1
perfmon = lines(pm_s, pm_e).split('/* ===== v20: panel Nastavení')[0]
pn_s = find('v20: panel Nastavení (ozubené kolo)')
pn_e = find('</script>', pn_s) - 1
panel_js = lines(pn_s + 1, pn_e)
panel_js = panel_js.replace('const OIS_SET=', 'window.OIS_SET=', 1)
# panel může být bez prvků, které na podstránkách nejsou
panel_js = panel_js.replace("cb.setAttribute('aria-pressed',s.calm)", "if(cb)cb.setAttribute('aria-pressed',s.calm)")

# HTML panelu nastavení
hs = find('<div class="setback" id="setBack"')
he = find('GDPR & Soukromí', hs)
he = find('</div>', he + 1)
panel_html = lines(hs, he)
panel_html = re.sub(r'\s*<h5 data-i18n="set\.lang">.*?</div>\n', '\n', panel_html, flags=re.S)
panel_html = panel_html.replace('\\', '\\\\').replace('`', '\\`').replace('${', '\\${')

EE = r"""
  const reduce=window.matchMedia&&matchMedia('(prefers-reduced-motion: reduce)').matches;
  const EE=()=>window.OIS_EE||{say:()=>{},bus:()=>{}};
  let tEl=null;
  const say=m=>{try{if(!tEl){tEl=document.createElement('div');tEl.id='oisShellToast';tEl.setAttribute('role','status');
    tEl.style.cssText='position:fixed;left:50%;bottom:26px;transform:translate(-50%,20px);opacity:0;z-index:2147483000;padding:11px 18px;border-radius:14px;background:rgba(10,18,48,.94);color:#eaf0ff;border:1px solid rgba(255,255,255,.16);font:600 .88rem system-ui,sans-serif;box-shadow:0 12px 40px rgba(0,0,0,.45);transition:opacity .3s,transform .3s;pointer-events:none;max-width:90vw;text-align:center';
    document.body.appendChild(tEl)}
    tEl.textContent=m;tEl.style.opacity='1';tEl.style.transform='translate(-50%,0)';clearTimeout(say.t);
    say.t=setTimeout(()=>{tEl.style.opacity='0';tEl.style.transform='translate(-50%,20px)'},3200)}catch(_){}};
"""

RUNCODE = r"""
  const _norm=c=>String(c).toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g,'').replace(/\s+/g,'');
  function runCode(c){const t=_norm(c);
    const m=(...w)=>w.some(x=>t.endsWith(x));
    if(m('halloween','helloween')){OIS_THEME.toggleTheme('halloween');return true}
    if(m('vanoce','xmas','christmas')){OIS_THEME.toggleTheme('vanoce');return true}
    if(m('zima','winter')){OIS_THEME.toggleTheme('zima');return true}
    if(m('night','noc')){OIS_THEME.night();return true}
    if(m('mapa')){location.href='/mapa';return true}
    if(m('admin','disco','bus','722')){location.href='/#'+t.replace(/[^a-z0-9]/g,'');return true}
    return false}
  window.OIS_EE={say,runCode,bus(){},burst(){},secret(){}};
"""

COLOR = r"""
(function(){
  const root=document.documentElement;
  const get=k=>{try{return localStorage.getItem(k)}catch(_){return null}},set=(k,v)=>{try{localStorage.setItem(k,v)}catch(_){}};
  function apply(mode){
    if(mode!=='default'&&mode!=='light'&&mode!=='dark')mode='default';
    set('ois-color-mode',mode);root.setAttribute('data-color-mode',mode);
    const tc=document.querySelector('meta[name="theme-color"]');
    if(tc)tc.setAttribute('content',mode==='light'?'#f5f7fb':(mode==='dark'?'#0c0d10':'#050812'));
    document.querySelectorAll('#setColorMode [data-cm]').forEach(b=>b.setAttribute('aria-pressed',b.dataset.cm===mode?'true':'false'));
  }
  document.addEventListener('click',e=>{const cm=e.target.closest('#setColorMode [data-cm]');if(cm)apply(cm.dataset.cm)});
  apply(get('ois-color-mode')||'default');
})();
"""

shell_js = f"""/* GENEROVÁNO: tools/build_shell.py (z new_web.html) – needitovat ručně */
(function(){{
if(window.__OIS_SHELL__)return;window.__OIS_SHELL__=1;
function boot(){{
{perf_head}
if(!window.OIS_PERF)return;
var OIS_PERF=window.OIS_PERF;
var __html=`{panel_html}`;
if(!document.getElementById('setPanel')){{var w=document.createElement('div');w.innerHTML=__html;while(w.firstChild)document.body.appendChild(w.firstChild);}}
(function(){{
{EE}
{RUNCODE.split('window.OIS_EE')[0]}
  /* EE musí existovat před motivy */
  window.OIS_EE={{say:say,runCode:function(){{return false}},bus:function(){{}},burst:function(){{}},secret:function(){{}}}};
{theme}
  window.__oisRunCode=runCode;
}})();
window.OIS_EE.runCode=window.__oisRunCode;
{perfmon}
{panel_js}
}}
if(document.body)boot();else document.addEventListener('DOMContentLoaded',boot);
}})();
{COLOR}
/* ---- pomocné: aktivní odkaz + zrušení mrtvých handlerů ozubeného kola ---- */
document.addEventListener('DOMContentLoaded',function(){{
  document.querySelectorAll('#setBtn,#setBtnM').forEach(function(b){{b.removeAttribute('onclick')}});
}});
"""
# theme blok používá: EE() a showPage/go -> definováno níže
shell_js = shell_js.replace("const go=id=>{showPage(id);", "const go=id=>{(window.showPage||function(){})(id);")
(BASE / 'static').mkdir(exist_ok=True)
(BASE / 'static' / 'ois-shell.js').write_text(shell_js, encoding='utf-8')

# ---------- CSS ----------
css_all = '\n'.join(re.findall(r'<style[^>]*>(.*?)</style>', src, flags=re.S))
css_all = re.sub(r'/\*.*?\*/', '', css_all, flags=re.S)

def split_rules(css):
    """vrací seznam (prelude, body) na nejvyšší úrovni; body může obsahovat vnořená pravidla."""
    out, i, n = [], 0, len(css)
    while i < n:
        j = css.find('{', i)
        if j < 0: break
        semi = css.find(';', i)
        if 0 <= semi < j and css[i:semi].strip().startswith('@'):
            out.append((css[i:semi].strip(), None)); i = semi + 1; continue
        depth, k = 1, j + 1
        while k < n and depth:
            c = css[k]
            depth += (c == '{') - (c == '}'); k += 1
        out.append((css[i:j].strip(), css[j+1:k-1])); i = k
    return out

KEEP = re.compile(r"data-theme|\.night\b|#nightFx|\.meteor|\.asteroid|\.sl\b|\.neb\b|#themeFx|\.calm|\.perf-|\.setpanel|\.setback|\.sethead|\.setrow|\.setcode|\.codeerr|\.chip\b|\.sw\b|\.gearbtn\b|#setPanel|#setBack|#perfNote|#setClose|setCodeGo|@view-transition|\.ee-burst|\bperf\b")
# rozsah: kontrola selektoru
def keep_sel(sel):
    return bool(KEEP.search(sel))

def filt(css):
    res = []
    for pre, body in split_rules(css):
        if body is None:
            if pre.startswith('@view-transition'): res.append(pre + ';')
            continue
        if pre.startswith('@media') or pre.startswith('@supports'):
            inner = filt(body)
            if inner.strip(): res.append(pre + '{' + inner + '}')
        elif pre.startswith('@keyframes') or pre.startswith('@-webkit-keyframes'):
            res.append(pre + '{' + body + '}')   # keyframes jsou malé; jmenný prostor sdílený
        elif pre.startswith('@'):
            continue
        else:
            sels = [s for s in pre.split(',') if keep_sel(s)]
            if sels: res.append(','.join(sels) + '{' + body + '}')
    return '\n'.join(res)

css = filt(css_all)
# odstraň keyframes, které nikdo z ponechaných pravidel nepoužívá (šetří velikost)
used = set(re.findall(r'animation[^;{}]*?([A-Za-z][\w-]*)', css))
def drop_kf(m):
    return m.group(0) if m.group(2) in used else ''
css = re.sub(r'(@(?:-webkit-)?keyframes\s+)([\w-]+)\s*\{(?:[^{}]|\{[^{}]*\})*\}', drop_kf, css)
extra = """
/* ---- přechody mezi stránkami (stejné jako hlavní web) ---- */
@view-transition{navigation:auto}
::view-transition-old(root){animation:oisOut .22s ease both}
::view-transition-new(root){animation:oisIn .38s cubic-bezier(.16,1,.3,1) both}
@keyframes oisOut{to{opacity:0;transform:translateY(-6px)}}
@keyframes oisIn{from{opacity:0;transform:translateY(10px)}}
html.calm::view-transition-old(root),html.calm::view-transition-new(root),html.perf-min::view-transition-old(root),html.perf-min::view-transition-new(root){animation:none}
@media (prefers-reduced-motion:reduce){::view-transition-old(root),::view-transition-new(root){animation:none}}
/* fallback pro prohlížeče bez View Transitions */
@supports not (view-transition-name:none){main,.wrap,.page,section.hero{animation:oisIn .45s cubic-bezier(.16,1,.3,1) both}}
#oisShellToast{font-family:system-ui,sans-serif}
"""
(BASE / 'static' / 'ois-shell.css').write_text('/* GENEROVÁNO: tools/build_shell.py */\n' + css + extra, encoding='utf-8')
print('OK js', len(shell_js), 'css', len(css))
