import pathlib, collections
base = pathlib.Path(r"C:\Users\marek\Desktop\testa\DataCoreBot\mobilni_linky")
audio_dir = pathlib.Path(r"C:\Users\marek\Desktop\testa\DataCoreBot\static\zvuky\zastavky")
files = sorted(base.glob("*.txt"))
tot = collections.Counter()
bad_zone_files, bad_time_files, notinbase_files = [], [], []
audio_missing_all = collections.Counter()
for f in files:
    lines = [ln.strip() for ln in f.read_text(encoding="utf-8", errors="replace").splitlines()]
    stops, trips, sec = [], [], "head"
    for ln in lines:
        if ln.lower().startswith("zastávky:") or ln.lower().startswith("zastavky:"): sec = "stops"; continue
        if ln.lower().startswith("spoje:"): sec = "spoje"; continue
        if sec == "stops" and "=" in ln:
            name = ln.split("=", 1)[0].strip()
            audio = ln.split("=", 1)[1].split("|")[0].strip()
            zone = ""
            for p in ln.split("|")[1:]:
                pl = p.strip().lower()
                if pl.startswith("tarifní zona:") or pl.startswith("tarifni zona:") or pl.startswith("zóna:") or pl.startswith("zona:"):
                    zone = p.split(":", 1)[1].strip()
            stops.append((name, zone, audio))
        elif sec == "spoje" and "|" in ln:
            parts = [p.strip() for p in ln.split("|")]
            if len(parts) >= 3:
                ts = []
                for item in parts[2].split(";"):
                    item = item.strip()
                    if not item: continue
                    if "@" in item:
                        n, t = item.rsplit("@", 1); ts.append((n.strip(), t.strip()))
                    else: ts.append((item, ""))
                if ts: trips.append(ts)
    tot["files"] += 1; tot["stops"] += len(stops); tot["trips"] += len(trips)
    nozone = [s for s in stops if not s[1]]
    if nozone: bad_zone_files.append((f.name, len(nozone), len(stops)))
    notime = sum(1 for ts in trips if any(not t for _, t in ts))
    if notime: bad_time_files.append((f.name, notime, len(trips)))
    names = {s[0].lower() for s in stops}
    nb = sum(1 for ts in trips for n, _ in ts if n.lower() not in names)
    tot["trip_stops_not_in_base"] += nb
    if nb: notinbase_files.append((f.name, nb))
    for _, _, a in stops:
        if a:
            tot["audio_refs"] += 1
            if not (audio_dir / a).exists() and not (audio_dir / (a if a.lower().endswith(".wav") else a + ".wav")).exists(): audio_missing_all[a] += 1
    if trips:
        starts = {ts[0][0] for ts in trips}; dests = {ts[-1][0] for ts in trips}
        tot["starts_total"] += len(starts); tot["dests_total"] += len(dests)
print(dict(tot))
print("files_with_empty_zone:", bad_zone_files[:15], "count", len(bad_zone_files))
print("files_with_empty_times:", bad_time_files[:15], "count", len(bad_time_files))
print("files_tripstop_not_in_base:", notinbase_files[:15], "count", len(notinbase_files))
print("audio_missing_unique:", len(audio_missing_all), "audio_missing_refs:", sum(audio_missing_all.values()))
print("audio_missing_sample:", list(audio_missing_all.items())[:10])
print("audio_dir_exists:", audio_dir.exists())
