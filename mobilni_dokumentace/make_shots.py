import http.server, threading, subprocess, pathlib, shutil, os, sys

SRC = pathlib.Path(r"C:\Users\marek\Desktop\testa\DataCoreBot")
TMP = pathlib.Path(r"C:\Users\marek\AppData\Local\Temp\kilo\shots")
TMP.mkdir(parents=True, exist_ok=True)

SEED_STOPS = [
    {"name": "Stříbro, autobusová stanice", "time": "14:11", "type": "n", "zone": "", "audio": "str_aut_st.wav"},
    {"name": "Stříbro, restaurace Plzeňka", "time": "14:14", "type": "n", "zone": "", "audio": "str_res_plz.wav"},
    {"name": "Kladruby, Vrbice, rozcestí", "time": "14:16", "type": "z", "zone": "", "audio": "kla_vrb_rozc.wav"},
    {"name": "Kladruby, mlýn", "time": "14:17", "type": "z", "zone": "", "audio": "kla_mlyn.wav"},
    {"name": "Kladruby, Zadní", "time": "14:21", "type": "n", "zone": "", "audio": "kla_zad.wav"},
    {"name": "Benešovice", "time": "14:27", "type": "n", "zone": "", "audio": "Benesovice.wav"},
    {"name": "Bor, Holostřevy", "time": "14:30", "type": "z", "zone": "", "audio": "Bor_Holo_rest_Kadr.wav"},
    {"name": "Bor, Holostřevy, restaurace Kadrnožka", "time": "14:32", "type": "z", "zone": "", "audio": "Bor_Holo_rest_Kadr.wav"},
    {"name": "Bor, Skviřín", "time": "14:33", "type": "n", "zone": "141", "audio": "Bor_Skvi.wav"},
    {"name": "Bor, statek", "time": "14:36", "type": "n", "zone": "141", "audio": "Bor_statek.wav"},
    {"name": "Bor, autobusová stanice", "time": "14:39", "type": "n", "zone": "141", "audio": "Bor_aut_st.wav"},
]

html = (SRC / "mobilni_app.html").read_text(encoding="utf-8")

seed_script = """
<script>
(function(){
  var stops = %r;
  var ride = {line:'736', lineId:'490736', desktopFile:'736_auto.txt', dest:'Bor, autobusová stanice', stops:stops, idx:4, phase:'arrived', stopPressed:false, muted:true};
  try{localStorage.setItem('idpk_mobil_ride', JSON.stringify({ride:ride, ts:Date.now()}));}catch(e){}
  var origFetch = window.fetch.bind(window);
  window.fetch = function(url, opt){
    var u = String(url);
    if(u.indexOf('/api/mobilni/me') >= 0){
      return Promise.resolve(new Response(JSON.stringify({nick:'Tester', role:'BT', allowed:true, discord_id:'1'}), {status:200, headers:{'Content-Type':'application/json'}}));
    }
    if(u.indexOf('desktop-lines') >= 0){
      return Promise.resolve(new Response(JSON.stringify({lines:[
        {short:'736', id:'490736', name:'Stříbro → Bor', file:'736_auto.txt'},
        {short:'752', id:'490752', name:'Tachov → Stříbro', file:'752_auto.txt'},
        {short:'440336', id:'440336', name:'Plzeň → Tymákov', file:'336_auto.txt'}
      ]}), {status:200, headers:{'Content-Type':'application/json'}}));
    }
    return origFetch(url, opt).catch(function(){ return new Response(JSON.stringify({lines:[]}), {status:200, headers:{'Content-Type':'application/json'}}); });
  };
})();
</script>
""" % (SEED_STOPS,)

html = html.replace("<script>\n'use strict';", seed_script + "\n<script>\n'use strict';", 1)

after_script = """
<script>
setTimeout(function(){
  try{
    var g = document.getElementById('gate'); if(g) g.style.display = 'none';
    var view = new URLSearchParams(location.search).get('view');
    if(view === 'search'){ if(typeof showLineSearch === 'function') showLineSearch(); }
    else {
      if(typeof closeSheet === 'function') closeSheet();
      if(typeof setMode === 'function') setMode('drive');
      if(typeof render === 'function') render();
    }
  }catch(e){}
}, 2800);
</script>
</body>"""
html = html.replace("</body>", after_script, 1)

(TMP / "shot_app.html").write_text(html, encoding="utf-8")

# Prihlaseni kopie se sdilenymi soubory
for name in ("prihlaseni.html", "app.css", "app.js"):
    shutil.copy2(SRC / "mobilni" / name, TMP / name)
for sub in ("mobilni-app/fonts", "fonts"):
    dest = TMP / sub
    dest.mkdir(parents=True, exist_ok=True)
    for font in (SRC / "static" / "fonts").glob("*.woff2"):
        shutil.copy2(font, dest / font.name)

import functools
Handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(TMP))

server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = server.server_address[1]
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
shots = [
    ("drive", f"http://127.0.0.1:{port}/shot_app.html?web=1"),
    ("search", f"http://127.0.0.1:{port}/shot_app.html?web=1&view=search"),
    ("login", f"http://127.0.0.1:{port}/prihlaseni.html"),
]
for name, url in shots:
    out = TMP / f"shot_{name}.png"
    cmd = [CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars",
           "--force-device-scale-factor=2", "--window-size=412,880",
           "--virtual-time-budget=10000", f"--screenshot={out}", url]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    print(name, "rc", r.returncode, "size", out.stat().st_size if out.exists() else 0)
    if r.returncode != 0:
        print(r.stderr[-1000:])

server.shutdown()
print("TMP", TMP)
