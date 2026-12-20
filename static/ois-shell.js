/* GENEROVÁNO: tools/build_shell.py (z new_web.html) – needitovat ručně */
(function(){
if(window.__OIS_SHELL__)return;window.__OIS_SHELL__=1;
function boot(){
(function(){
 var d=document.documentElement,N=navigator,C=N.connection||N.mozConnection||N.webkitConnection,T=['high','mid','low','min'];
 function ls(k,v){try{if(v===undefined)return localStorage.getItem(k);if(v===null)localStorage.removeItem(k);else localStorage.setItem(k,v)}catch(e){return null}}
 function detect(){
  var cores=N.hardwareConcurrency||4,mem=N.deviceMemory,touch=matchMedia('(pointer:coarse)').matches,
      rm=matchMedia('(prefers-reduced-motion: reduce)').matches,sd=C&&C.saveData,et=C&&C.effectiveType,dl=C&&C.downlink;
  if(rm||sd||et==='slow-2g'||et==='2g')return 'min';
  var s=cores>=8?3:cores>=6?2:cores>=4?1:0;
  s+=(mem!==undefined)?(mem>=8?3:mem>=4?2:mem>=2?1:0):2;      /* Safari/iOS paměť neprozradí */
  if(et==='3g'||(dl&&dl<1.5))s-=1;
  if(touch)s-=1;
  return s>=5?'high':s>=3?'mid':'low';
 }
 var mode=ls('ois-perf-mode')||'auto';if(T.indexOf(mode)<0&&mode!=='auto')mode='auto';
 var det=detect(),last=null;try{last=JSON.parse(ls('ois-perf-last')||'null')}catch(e){}
 if(last&&(Date.now()-last.ts>14*864e5||T.indexOf(last.t)<0))last=null;
 var tier,boot=false;
 if(mode!=='auto')tier=mode;
 else if(det==='min')tier='min';
 else if(last)tier=last.t;
 else{tier='low';boot=true}      /* první návštěva: začne nejlehčeji, během ~1 s se změří a vybere profil */
 var P={tier:tier,mode:mode,detected:det,boot:boot,noHigh:!!(last&&last.noHigh),L:[],
  apply:function(t){T.forEach(function(x){d.classList.remove('perf-'+x)});d.classList.add('perf-'+t);this.tier=t;this.L.forEach(function(f){try{f(t)}catch(e){}})},
  remember:function(t,noHigh){if(noHigh)this.noHigh=true;ls('ois-perf-last',JSON.stringify({t:t,ts:Date.now(),noHigh:this.noHigh}))},
  setMode:function(m){ls('ois-perf-mode',m);this.mode=m;if(m==='auto'){ls('ois-perf-last',null);this.noHigh=false;this.boot=det!=='min';this.apply(det==='min'?'min':'low');this.recheck&&this.recheck()}else this.apply(m)},
  upgrade:function(){this.apply('high');this.remember('high');return 'high'},
  downgrade:function(){var i=T.indexOf(this.tier);if(i<T.length-1){var t=T[i+1];this.remember(t,this.tier==='high');this.apply(t);return t}return null},
  on:function(f){this.L.push(f)}};
 window.OIS_PERF=P;P.apply(tier);
 /* registr viditelnosti: smyčky běží jen pro prvky, které jsou na obrazovce */
 var V=new Map(),io=('IntersectionObserver' in window)?new IntersectionObserver(function(es){es.forEach(function(e){V.set(e.target,e.isIntersecting)})},{rootMargin:'250px'}):null;
 window.OIS_VIS={watch:function(el){if(!el)return;V.set(el,true);if(io)io.observe(el)},is:function(el){return V.get(el)!==false}};
 if(C&&C.addEventListener)C.addEventListener('change',function(){if(P.mode==='auto'&&det==='min'){}});
})();
if(!window.OIS_PERF)return;
var OIS_PERF=window.OIS_PERF;
var __html=`<div class="setback" id="setBack" hidden></div>
<div class="setpanel" id="setPanel" role="dialog" aria-label="Nastavení" hidden>
  <div class="sethead"><h4>Nastavení</h4><button type="button" id="setClose" aria-label="Zavřít">&times;</button></div>
  <h5 data-i18n="set.appearance">Vzhled</h5>
  <div class="setrow" id="setColorMode" style="margin-bottom:8px;">
    <button type="button" class="chip" data-cm="default" aria-pressed="true">Výchozí</button>
    <button type="button" class="chip" data-cm="dark" aria-pressed="false">Tmavý</button>
    <button type="button" class="chip" data-cm="light" aria-pressed="false">Světlý</button>
  </div>
  <div class="setrow" id="setAcc"><button type="button" class="sw" data-acc="modrá" style="--c:#2f6bff" aria-label="Modrá"></button><button type="button" class="sw" data-acc="zelená" style="--c:#1fae6b" aria-label="Zelená"></button><button type="button" class="sw" data-acc="žlutá" style="--c:#e6a700" aria-label="Žlutá"></button></div>
  <div class="setrow"><button type="button" class="chip" id="setCalm" aria-pressed="false" data-i18n="set.calm">Zakázat animace</button></div>
  <h5>Kód</h5>
  <form class="setcode" id="setCode" autocomplete="off"><input id="setCodeIn" type="text" enterkeyhint="go" placeholder="Zadejte kód" aria-label="Zadejte kód" autocomplete="off" autocapitalize="off" spellcheck="false"><button type="button" class="go" id="setCodeGo">Použít</button></form>
  <p id="setCodeErr" class="codeerr" hidden>Neplatný kód.</p>
  <h5>Výkon stránky</h5>
  <button type="button" data-m="auto" role="menuitemradio"><b>Automaticky</b><small>Změří zařízení při prvním načtení a podle plynulosti si profil upraví sama</small></button>
  <button type="button" data-m="high" role="menuitemradio"><b>Plný vzhled</b><small>Zamknout – všechny animace</small></button>
  <button type="button" data-m="mid" role="menuitemradio"><b>Vyvážený</b><small>Zamknout – doporučeno pro mobily</small></button>
  <button type="button" data-m="low" role="menuitemradio"><b>Úsporný</b><small>Zamknout – základní přechody</small></button>
  <button type="button" data-m="min" role="menuitemradio"><b>Minimální</b><small>Zamknout – bez animací</small></button>
    <p id="perfNote"></p>
  <div style="margin:14px 8px 4px;padding-top:10px;border-top:1px solid rgba(255,255,255,0.08);display:flex;justify-content:space-between;align-items:center;">
    <span style="font-size:11px;color:#64748b;">OIS IDPK</span>
    <a href="/soukromi" style="font-size:11px;color:#8da2cf;text-decoration:none;display:inline-flex;align-items:center;gap:5px;padding:4px 9px;border-radius:8px;background:rgba(255,255,255,0.04);border:1px solid rgba(255,255,255,0.08);transition:all .15s;" onmouseover="this.style.color='#38d6ff';this.style.borderColor='rgba(56,189,248,0.3)'" onmouseout="this.style.color='#8da2cf';this.style.borderColor='rgba(255,255,255,0.08)'">
      <svg viewBox="0 0 24 24" style="width:12px;height:12px;stroke:currentColor;fill:none;stroke-width:2;"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
      <span>GDPR & Soukromí</span>
    </a>
  </div>`;
if(!document.getElementById('setPanel')){var w=document.createElement('div');w.innerHTML=__html;while(w.firstChild)document.body.appendChild(w.firstChild);}
(function(){

  const reduce=window.matchMedia&&matchMedia('(prefers-reduced-motion: reduce)').matches;
  const EE=()=>window.OIS_EE||{say:()=>{},bus:()=>{}};
  let tEl=null;
  const say=m=>{try{if(!tEl){tEl=document.createElement('div');tEl.id='oisShellToast';tEl.setAttribute('role','status');
    tEl.style.cssText='position:fixed;left:50%;bottom:26px;transform:translate(-50%,20px);opacity:0;z-index:2147483000;padding:11px 18px;border-radius:14px;background:rgba(10,18,48,.94);color:#eaf0ff;border:1px solid rgba(255,255,255,.16);font:600 .88rem system-ui,sans-serif;box-shadow:0 12px 40px rgba(0,0,0,.45);transition:opacity .3s,transform .3s;pointer-events:none;max-width:90vw;text-align:center';
    document.body.appendChild(tEl)}
    tEl.textContent=m;tEl.style.opacity='1';tEl.style.transform='translate(-50%,0)';clearTimeout(say.t);
    say.t=setTimeout(()=>{tEl.style.opacity='0';tEl.style.transform='translate(-50%,20px)'},3200)}catch(_){}};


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
  
  /* EE musí existovat před motivy */
  window.OIS_EE={say:say,runCode:function(){return false},bus:function(){},burst:function(){},secret:function(){}};
  /* uložená nastavení (bezpečně) */
  const store={get(k){try{return localStorage.getItem(k)}catch(_){return null}},set(k,v){try{localStorage.setItem(k,v)}catch(_){}}};
  const ACC={modrá:['#2f6bff','#38d6ff'],zelená:['#1fae6b','#7ee8b0'],žlutá:['#e6a700','#ffd966']};
  const THEMES={
    halloween:{acc:['#ff7a1a','#ffc15e'],fx:['🎃','🦇','👻','🕸️','💀','🕷️','🍬','✨'],on:'Halloweenský motiv zapnut'},
    vanoce:{acc:['#e23b3b','#ffd36b'],fx:['❄️','🎄','⭐','🎁','✨','🔔','🦌'],on:'Vánoční motiv zapnut'},
    zima:{acc:['#6ec3ff','#e1f5ff'],fx:['❄️','❅','❆','❄️','✨','🌨️'],on:'Zimní motiv zapnut'}
  };
  let accName=store.get('ois-accent'),theme=null;if(!ACC[accName])accName='modrá';
  const root=document.documentElement;
  function vars(a){root.style.setProperty('--blue',a[0]);root.style.setProperty('--cyan',a[1])}
  function accent(n,quiet){const a=ACC[n];if(!a)return;if(theme)setTheme(null,true);accName=n;vars(a);store.set('ois-accent',n);if(!quiet)EE().say('Barva: '+n)}
  function fxLayer(){
    let l=document.getElementById('themeFx');if(l)l.remove();
    if(!theme)return;const cnt={high:52,mid:26,low:14,min:8}[OIS_PERF.tier]||14;if(!cnt)return;
    l=document.createElement('div');l.id='themeFx';l.setAttribute('aria-hidden','true');
    const f=THEMES[theme].fx;
    for(let i=0;i<cnt;i++){const s=document.createElement('span');s.textContent=f[i%f.length];
      s.style.cssText='--l:'+(Math.random()*100).toFixed(1)+'vw;--s:'+(14+Math.random()*18).toFixed(0)+'px;--d:'+(10+Math.random()*10).toFixed(1)+'s;--dl:-'+(Math.random()*18).toFixed(1)+'s;--sw:'+((Math.random()*80-40)).toFixed(0)+'px';l.appendChild(s)}
    document.body.appendChild(l);
  }
  function setTheme(n,quiet){
    theme=(n&&THEMES[n])?n:null;
    if(theme){root.setAttribute('data-theme',theme);vars(THEMES[theme].acc);store.set('ois-theme',theme);if(!quiet)EE().say(THEMES[theme].on)}
    else{root.removeAttribute('data-theme');vars(ACC[accName]);store.set('ois-theme','');if(!quiet)EE().say('Motiv byl vypnut')}
    fxLayer();
  }
  function toggleTheme(n){setTheme(theme===n?null:n)}

  /* noční obloha: hvězdy ve vrstvách + meteory a asteroidy */
  let nightEl=null,nightT=0,astT=0;
  function starShadows(n,seed){let s='',r=seed;const rnd=()=>{r=(r*16807)%2147483647;return r/2147483647};
    for(let i=0;i<n;i++){const c=['#fff','#cfe3ff','#ffe9c4','#bcd4ff'][Math.floor(rnd()*4)];s+=(i?',':'')+(rnd()*100).toFixed(1)+'vw '+(rnd()*100).toFixed(1)+'vh '+c}
    return s}
  function spawnMeteor(){
    if(!nightEl)return;
    const hi=OIS_PERF.tier==='high',vw=innerWidth,vh=innerHeight,right=Math.random()<.5;
    const a=right?(25+Math.random()*30):(125+Math.random()*30),dist=Math.max(vw,vh)*(.55+Math.random()*.45),rad=a*Math.PI/180;
    const m=document.createElement('div');m.className='meteor';
    m.style.cssText='left:'+(Math.random()*vw*(right?.8:1)+(right?0:vw*0))+'px;top:'+(-10+Math.random()*vh*.45)+'px;--len:'+(110+Math.random()*130).toFixed(0)+'px;--a:'+a.toFixed(0)+'deg;--dx:'+(Math.cos(rad)*dist).toFixed(0)+'px;--dy:'+(Math.sin(rad)*dist).toFixed(0)+'px;--t:'+(.9+Math.random()*.9).toFixed(2)+'s';
    nightEl.appendChild(m);setTimeout(()=>m.remove(),2000);
  }
  function spawnAsteroid(){
    if(!nightEl)return;
    const vw=innerWidth,vh=innerHeight,m=document.createElement('div');m.className='asteroid';m.textContent='☄️';
    m.style.cssText='left:'+(vw*(.45+Math.random()*.5))+'px;top:-60px;--fs:'+(30+Math.random()*26).toFixed(0)+'px;--dx:'+(-(vw*(.5+Math.random()*.4))).toFixed(0)+'px;--dy:'+(vh*1.15).toFixed(0)+'px;--t:'+(7+Math.random()*5).toFixed(1)+'s';
    nightEl.appendChild(m);setTimeout(()=>m.remove(),13000);
  }
  function nightLoop(){
    clearTimeout(nightT);if(!nightEl)return;
    const t=OIS_PERF.tier,ok=!document.hidden&&(t==='high'||t==='mid')&&!root.classList.contains('calm');
    if(ok)spawnMeteor();
    nightT=setTimeout(nightLoop,(t==='high'?1400:3800)+Math.random()*(t==='high'?2600:4500));
  }
  function astLoop(){
    clearTimeout(astT);if(!nightEl)return;
    const t=OIS_PERF.tier;if(!document.hidden&&(t==='high'||t==='mid')&&!root.classList.contains('calm'))spawnAsteroid();
    astT=setTimeout(astLoop,(t==='high'?9000:16000)+Math.random()*9000);
  }
  function nightFx(on){
    clearTimeout(nightT);clearTimeout(astT);
    if(nightEl){nightEl.remove();nightEl=null}
    if(!on)return;
    const t=OIS_PERF.tier,n=({high:[260,90,26],mid:[150,50,14]})[t]||[100,30,8];
    nightEl=document.createElement('div');nightEl.id='nightFx';nightEl.setAttribute('aria-hidden','true');
    [['s1',n[0],11],['s2',n[1],23],['s3',n[2],37]].forEach(([c,k,sd])=>{const d=document.createElement('div');d.className='sl '+c;d.style.boxShadow=starShadows(k,sd*977+13);nightEl.appendChild(d)});
    [['rgba(80,60,200,.25)','-10vw','10vh','55vw'],['rgba(30,120,220,.22)','60vw','50vh','60vw']].forEach(([c,x,y,s])=>{const d=document.createElement('div');d.className='neb';d.style.cssText='left:'+x+';top:'+y+';width:'+s+';height:'+s+';background:radial-gradient(closest-side,'+c+',transparent)';nightEl.appendChild(d)});
    const aur=document.querySelector('.aurora');document.body.insertBefore(nightEl,aur||document.body.firstChild);
    nightT=setTimeout(nightLoop,900);astT=setTimeout(astLoop,3500);
  }
  OIS_PERF.on(()=>{if(nightEl)nightFx(true)});
  document.addEventListener('visibilitychange',()=>{if(nightEl&&!document.hidden){nightLoop();}});
  function night(on,quiet){const b=document.body;const v=on===undefined?!b.classList.contains('night'):!!on;b.classList.toggle('night',v);nightFx(v);store.set('ois-night',v?'1':'0');if(!quiet)EE().say(v?'Noční obloha zapnuta':'Noční obloha vypnuta');return v}
  function calm(on,quiet){root.classList.toggle('calm',on);store.set('ois-calm',on?'1':'0');if(!quiet)EE().say(on?'Animace byly zakázány':'Animace byly povoleny')}
  if(accName!=='modrá')vars(ACC[accName]);
  if(store.get('ois-calm')==='1')calm(true,true);
  if(store.get('ois-night')==='1')night(true,true);
  const st=store.get('ois-theme');if(st&&THEMES[st])setTheme(st,true);
  OIS_PERF.on(()=>fxLayer());
  window.OIS_THEME={accent,night,calm,toggleTheme,state:()=>({accent:theme?null:accName,night:document.body.classList.contains('night'),calm:root.classList.contains('calm')})};
  /* offline / online */
  window.addEventListener('offline',()=>EE().say('Jste offline. Některé funkce nemusí fungovat.'));
  window.addEventListener('online',()=>EE().say('Připojení bylo obnoveno'));
  window.__oisRunCode=runCode;
})();
window.OIS_EE.runCode=window.__oisRunCode;
/* ===== v20: rychlé určení profilu a sledování plynulosti ===== */
(function(){
  const P=OIS_PERF,LAB={high:'plný',mid:'vyvážený',low:'úsporný',min:'minimální'},coarse=matchMedia('(pointer:coarse)').matches;
  const canHigh=()=>!coarse&&!P.noHigh&&['high','mid'].includes(P.detected);
  let phase=P.boot?'boot':(P.tier==='mid'&&canHigh()?'probe':'live'),dts=[],last=0,skip=0,bad=0,run=false,until=0,probeEnd=0,cool=0;
  const q=(a,f)=>{const s=a.slice().sort((x,y)=>x-y);return s[Math.min(s.length-1,Math.floor(s.length*f))]};
  const say=m=>{try{OIS_EE.say(m)}catch(_){}};
  function handle(w,t){
    const med=q(w,.5),p9=q(w,.9),slow=w.filter(x=>x>40).length/w.length;
    if(phase==='boot'){
      const t2=(p9<=26&&slow<.1)?'mid':'low';P.boot=false;P.apply(t2);P.remember(t2);
      phase=(t2==='mid'&&canHigh())?'probe':'live';skip=8;dts=[];return;
    }
    if(phase==='probe'){
      if(p9<=19&&slow<.03){P.upgrade();phase='probation';probeEnd=t+8000;skip=8;say('Zapnut plný režim')}
      else{phase='live';P.remember('mid',true)}
      return;
    }
    const isBad=med>27||slow>.2||p9>45;
    if(isBad){
      const need=phase==='probation'?1:2;
      if(++bad>=need&&t>cool){bad=0;const n=P.downgrade();phase='live';if(n){cool=t+3000;skip=8;say('Zapnut '+LAB[n]+' režim')}}
    }else{bad=0;if(phase==='probation'&&t>probeEnd)phase='live'}
  }
  function loop(t){
    if(P.mode!=='auto'||P.tier==='min'){run=false;return}
    if(last&&!document.hidden){const dt=t-last;if(dt<250){if(skip>0)skip--;else dts.push(dt)}}
    last=t;
    if(dts.length>=(phase==='boot'?36:40)){const w=dts;dts=[];handle(w,t)}
    if(phase==='boot'||phase==='probe'||phase==='probation'||t<until||bad>0)requestAnimationFrame(loop);else run=false;
  }
  function start(ms){until=Math.max(until,performance.now()+ms);if(!run){run=true;last=0;requestAnimationFrame(loop)}}
  P.recheck=()=>{dts=[];bad=0;cool=0;skip=6;phase=P.boot?'boot':'live';start(15000)};
  const go=()=>setTimeout(()=>start(15000),250);
  if(document.readyState==='complete')go();else addEventListener('load',go,{once:true});
  document.addEventListener('ois:page',()=>{if(P.mode==='auto')start(5000)});
})();


window.OIS_SET=(function(){
  const P=OIS_PERF,LAB={high:'plný',mid:'vyvážený',low:'úsporný',min:'minimální'};
  const pn=document.getElementById('setPanel'),bk=document.getElementById('setBack'),n=document.getElementById('perfNote'),
        bs=[document.getElementById('setBtn'),document.getElementById('setBtnM')].filter(Boolean);
  if(!pn)return {open(){},close(){}};
  document.body.appendChild(bk);document.body.appendChild(pn);
  const accB=[...pn.querySelectorAll('[data-acc]')],nb=document.getElementById('setNight'),cb=document.getElementById('setCalm');
  function ui(){const s=OIS_THEME.state();accB.forEach(b=>b.classList.toggle('on',b.dataset.acc===s.accent));if(nb)nb.setAttribute('aria-pressed',s.night);if(cb)cb.setAttribute('aria-pressed',s.calm);
    n.textContent=P.mode==='auto'?'Právě běží: '+LAB[P.tier]+' režim (automaticky).':'Profil je zamčený na „'+LAB[P.mode]+'“, sám se nemění.';
    pn.querySelectorAll('button[data-m]').forEach(x=>x.classList.toggle('on',x.dataset.m===P.mode))}
  function open(){ui();pn.hidden=bk.hidden=false;bs.forEach(b=>b.setAttribute('aria-expanded','true'))}
  function close(){pn.hidden=bk.hidden=true;bs.forEach(b=>b.setAttribute('aria-expanded','false'))}
  P.on(ui);
  const cf=document.getElementById('setCode'),ci=document.getElementById('setCodeIn'),ce=document.getElementById('setCodeErr');
  function submitCode(){const v=ci.value.trim();if(!v)return;
    if(OIS_EE.runCode(v)){ci.value='';ce.hidden=true;ci.blur();pn.classList.remove('kb');close()}else ce.hidden=false}
  cf.addEventListener('submit',e=>{e.preventDefault();submitCode()});
  const go=document.getElementById('setCodeGo');
  go.addEventListener('pointerdown',e=>e.preventDefault());   /* klávesnice se kvůli klepnutí nezavře a tlačítko se neposune */
  go.addEventListener('click',submitCode);
  ci.addEventListener('focus',()=>{if(matchMedia('(pointer:coarse)').matches)pn.classList.add('kb')});
  ci.addEventListener('blur',()=>setTimeout(()=>pn.classList.remove('kb'),120));
  ci.addEventListener('input',()=>{ce.hidden=true});
  bs.forEach(b=>b.addEventListener('click',e=>{e.stopPropagation();pn.hidden?open():close()}));
  bk.addEventListener('click',close);document.getElementById('setClose').addEventListener('click',close);
  pn.addEventListener('click',e=>{const a=e.target.closest('[data-acc]');if(a){OIS_THEME.accent(a.dataset.acc);ui();return}
    if(e.target.closest('#setNight')){OIS_THEME.night();ui();return}
    if(e.target.closest('#setCalm')){OIS_THEME.calm(!OIS_THEME.state().calm);ui();return}
    const x=e.target.closest('button[data-m]');if(!x)return;P.setMode(x.dataset.m);ui();
    try{OIS_EE.say(x.dataset.m==='auto'?'Režim: automaticky':'Zapnut '+LAB[x.dataset.m]+' režim (zamčeno)')}catch(_){}});
  document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!pn.hidden)close()});
  return {open,close};
})();
}
if(document.body)boot();else document.addEventListener('DOMContentLoaded',boot);
})();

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

/* ---- pomocné: aktivní odkaz + zrušení mrtvých handlerů ozubeného kola ---- */
document.addEventListener('DOMContentLoaded',function(){
  document.querySelectorAll('#setBtn,#setBtnM').forEach(function(b){b.removeAttribute('onclick')});
});
