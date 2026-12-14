import pathlib, re

path = pathlib.Path(r"C:\Users\marek\Desktop\testa\DataCoreBot\mobilni_app.html")
text = path.read_text(encoding="utf-8")

new_fn = '''async function autoStartRandomTrip() {
  if (randomContinueT) { clearTimeout(randomContinueT); randomContinueT = 0; }
  const wasMuted = !!(ride && ride.muted);
  submitRideStats();
  const failedFiles = new Set();
  let lastErr = null, lastPickFile = '';
  for (let attempt = 0; attempt < 6; attempt++) {
    try {
      if (!randomPool || !randomPool.length) { const r = await api('/api/mobilni/desktop-lines'); randomPool = r.lines || []; }
      if (!randomPool.length) { hint('Žádné linky k dispozici.'); return; }
      let choices = randomPool.filter(f => f.file && !randomHistory.includes(f.file) && !failedFiles.has(f.file));
      if (!choices.length) choices = randomPool.filter(f => f.file && !failedFiles.has(f.file));
      if (!choices.length) { choices = randomPool.filter(f => f.file); randomHistory = []; }
      if (!choices.length) { hint('Žádné linky k dispozici.'); return; }
      const pick = choices[Math.floor(Math.random() * choices.length)];
      lastPickFile = pick.file;
      const d = await api('/api/mobilni/desktop-line?file=' + encodeURIComponent(pick.file));
      const stops = d.stops || [];
      if (!stops.length) { failedFiles.add(pick.file); continue; }
      const stopByName = new Map(stops.map(s => [s.name.toLowerCase(), s]));
      const mkStop = (s, time) => ({ name: s.display || s.name, type: s.type || 'n', zone: s.zone || '', time: time || '', audio: s.audio || '' });
      let tStops = null, dest = '';
      const validTrips = (d.trips || []).filter(t => t.stops && t.stops.length);
      if (validTrips.length) {
        const t = validTrips[Math.floor(Math.random() * validTrips.length)];
        tStops = t.stops.map(ts => { const b = stopByName.get(ts.name.toLowerCase()); return b ? mkStop(b, ts.time) : { name: ts.name, type: ts.type || 'n', zone: ts.zone || '', time: ts.time, audio: ts.audio || '' }; });
        dest = t.last_stop || tStops[tStops.length - 1].name;
      } else {
        const seq = Math.random() < 0.5 ? stops.slice().reverse() : stops;
        tStops = seq.map(s => mkStop(s));
        dest = tStops[tStops.length - 1].name;
      }
      if (!tStops || !tStops.length) { failedFiles.add(pick.file); continue; }
      // Historie až po úspěšném načtení linky
      randomHistory.push(pick.file);
      if (randomHistory.length > 5) randomHistory.shift();
      saveRandomState();
      if (!wasMuted) preloadLineSounds(tStops);
      startRide({ line: d.short, lineId: d.id, desktopFile: d.file, dest: dest, stops: tStops, muted: wasMuted });
      hint('Náhodná linka: ' + d.short + (wasMuted ? ' (bez zvuku)' : ''));
      return;
    } catch (e) {
      lastErr = e;
      if (lastPickFile) failedFiles.add(lastPickFile);
      log('chyba', 'náhodná linka pokus ' + attempt + ': ' + (e && e.message));
    }
  }
  hint('Náhodnou linku se nepodařilo načíst' + (lastErr && lastErr.message ? ' (' + lastErr.message + ')' : '') + '. Zkus to prosím znovu.');
}
'''

pattern = re.compile(r"async function autoStartRandomTrip\(\) \{.*?\n\}\n(?=function scheduleRandomContinue)", re.S)
m = pattern.search(text)
assert m, "autoStartRandomTrip not found"
text = text[:m.start()] + new_fn + text[m.end():]
path.write_text(text, encoding="utf-8")
print("random rewritten OK")
