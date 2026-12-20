/* Nenápadná nabídka „Přidej si Discord účet“ – jen pro uživatele s e-mailem BEZ discord_id.
   Zobrazí se nejvýš jednou za 10 dní, po zavření/„Nezobrazovat“ ještě řidčeji. Nikdy se nezobrazí, pokud má discord_id. */
(function(){
  if(window.__OIS_DCN__)return;window.__OIS_DCN__=1;
  var K='ois-dc-nudge',DAY=864e5;
  function ls(k,v){try{if(v===undefined)return localStorage.getItem(k);localStorage.setItem(k,v)}catch(e){return null}}
  var st={};try{st=JSON.parse(ls(K)||'{}')||{}}catch(e){}
  if(st.has){ if(Date.now()-st.ts<30*DAY)return; }          /* už víme, že Discord má – jen občas znovu ověříme */
  if(st.next&&Date.now()<st.next)return;
  if(/^\/(login|ucet|mapa|mapa_admin|led-panel|dashboard)/.test(location.pathname))return;
  setTimeout(function(){
    fetch('/api/auth/me',{credentials:'include',cache:'no-store'}).then(function(r){return r.ok?r.json():null}).then(function(res){
      if(!res||res.status!=='success'||!res.user)return;
      var u=res.user;
      if(u.discord_id){ls(K,JSON.stringify({has:1,ts:Date.now()}));return}
      if(!u.email)return;
      show();
    }).catch(function(){});
  },7000);
  function snooze(days){ls(K,JSON.stringify({ts:Date.now(),next:Date.now()+days*DAY,n:(st.n||0)+1}))}
  function show(){
    if(document.getElementById('oisDcNudge'))return;
    var d=document.createElement('div');d.id='oisDcNudge';d.setAttribute('role','dialog');d.setAttribute('aria-label','Propojení s Discordem');
    d.style.cssText='position:fixed;right:16px;bottom:16px;z-index:2147482000;max-width:340px;padding:16px 18px;border-radius:18px;background:rgba(10,18,48,.96);color:#eaf0ff;border:1px solid rgba(88,101,242,.5);box-shadow:0 18px 60px rgba(0,0,0,.5);font:500 .9rem/1.45 system-ui,sans-serif;transform:translateY(20px);opacity:0;transition:opacity .35s,transform .35s';
    d.innerHTML='<b style="display:block;font-size:.98rem;margin-bottom:4px">Přidej si Discord účet</b>Přihlášení e-mailem má omezené funkce. S propojeným Discordem získáš upozornění na spoje, statistiky a ostatní funkce.'+
      '<div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap"><a href="/ucet" style="background:#5865f2;color:#fff;text-decoration:none;padding:8px 14px;border-radius:10px;font-weight:700">Propojit</a>'+
      '<button type="button" data-a="later" style="background:rgba(255,255,255,.08);color:#eaf0ff;border:1px solid rgba(255,255,255,.16);padding:8px 14px;border-radius:10px;cursor:pointer">Později</button>'+
      '<button type="button" data-a="never" style="background:none;color:#8da2cf;border:0;padding:8px 4px;cursor:pointer;font-size:.8rem">Nezobrazovat</button></div>';
    d.addEventListener('click',function(e){var a=e.target.getAttribute&&e.target.getAttribute('data-a');
      if(a==='later'){snooze(10);d.remove()}else if(a==='never'){snooze(90);d.remove()}
      else if(e.target.tagName==='A'){snooze(14)}});
    document.body.appendChild(d);
    requestAnimationFrame(function(){d.style.opacity='1';d.style.transform='none'});
  }
})();
