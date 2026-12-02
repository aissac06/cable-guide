#!/usr/bin/env python3
"""Build guide.json for the Cable apps: what's on now and next on each channel.

Reads channels.txt ("number|name shown|playlist name|pluto id|guide id"), downloads free
XMLTV listings, matches each channel, and writes:
  guide.json        {"updated": <unix>, "ch": {"5": [[start, stop, "Title", "Episode"], ...]}}
  guide-report.txt  which listing each channel matched (or NOT FOUND)
Only the Python standard library is used.
"""
import gzip, json, re, sys, time, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from html import unescape
from zoneinfo import ZoneInfo

SOURCES = [   # (label, url, used for name matching?)
    ("us-locals", "https://epgshare01.online/epgshare01/epg_ripper_US_LOCALS1.xml.gz"),
    ("us",        "https://epgshare01.online/epgshare01/epg_ripper_US2.xml.gz"),
    ("us1",       "https://epgshare01.online/epgshare01/epg_ripper_US1.xml.gz"),
    ("us-sports", "https://epgshare01.online/epgshare01/epg_ripper_US_SPORTS1.xml.gz"),
    ("samsung",   "https://i.mjh.nz/SamsungTVPlus/us.xml.gz"),
    ("plex",      "https://i.mjh.nz/Plex/us.xml.gz"),
    ("roku",      "https://i.mjh.nz/Roku/all.xml.gz"),
    ("pluto",     "https://i.mjh.nz/PlutoTV/us.xml.gz"),
]
BACK, AHEAD, MAX_PER_CH = 2 * 3600, 48 * 3600, 120   # keep 2 days ahead: GitHub sometimes skips scheduled runs for many hours
DROP = {"hd", "east", "the"}
LOOSE = {"channel", "network", "tv", "west", "pacific", "entertainment", "television"}
ALIASES = {"lifetimemovies": ["lmn", "lifetimemovienetwork"], "e": ["eentertainment", "eentertainmenttelevision"],
           "tcm": ["turnerclassicmovies"], "own": ["oprahwinfreynetwork"], "nickjr": ["nickjunior"],
           "tbn": ["trinitybroadcastingnetwork"], "mtv2": ["mtv2hd"]}

def score(cid, names, want_west):
    """Lower is better: we're on the East Coast, and skip alternate/backup listings."""
    t = (cid + " " + " ".join(names)).lower()
    west = "pacific" in t or "west" in t
    sc = 0 if west == want_west else 10
    if "alternate" in t or "alt." in t:
        sc += 5
    return sc

def keys(s):
    """Ways to spell a channel name for matching: strict, and without words like channel/network/tv."""
    s = s.lower().replace("&", " and ").replace("+", " plus ")
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    words = [w for w in re.split(r"[^a-z0-9]+", s) if w and w not in DROP]
    out = ["".join(words)]
    loose = "".join(w for w in words if w not in LOOSE)
    if loose and loose not in out:
        out.append(loose)
    return [k for k in out if k]

def callsign(name):
    m = re.search(r"\b([KW][A-Z]{2,3})\b", name)
    return m.group(1) if m else ""

def when(s):
    try:
        return int(datetime.strptime(s.strip()[:20], "%Y%m%d%H%M%S %z").timestamp())
    except Exception:
        return 0

def load_channels(path):
    out = []
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        f = (line.split("|") + ["", "", "", "", ""])[:5]
        num, shown, plname, pluto, gid = [x.strip() for x in f]
        out.append({"num": num, "shown": shown, "plname": plname or shown, "pluto": pluto.lower(),
                    "gid": gid, "call": callsign(plname or shown), "match": None, "progs": []})
    return out

def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (cable-guide)"})
    with urllib.request.urlopen(req, timeout=180) as r:
        data = r.read()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    return data

def tvinsider(slug, now):
    """Schedule from tvinsider.com/network/<slug>/schedule/ for channels the XMLTV files don't have.
    The page lists each day under <h2 id="MM-DD-YYYY" class="date"> with Eastern start times."""
    url = f"https://www.tvinsider.com/network/{slug}/schedule/"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"})
        with urllib.request.urlopen(req, timeout=60) as r:
            page = r.read().decode("utf-8", "replace")
    except Exception as e:
        print(f"  tvinsider {slug}: could not download ({e})")
        return []
    return parse_tvinsider(page, now)

def parse_tvinsider(page, now):
    tz = ZoneInfo("America/New_York")
    out = []
    days = re.split(r'<h2 id="(\d\d)-(\d\d)-(\d{4})" class="date">', page)
    for k in range(1, len(days) - 3, 4):
        mo, dd, yy, body = int(days[k]), int(days[k + 1]), int(days[k + 2]), days[k + 3]
        for chunk in body.split('<a class="show-upcoming')[1:]:
            t = re.search(r"<time>(\d{1,2}):(\d\d) (AM|PM)</time>", chunk)
            ti = re.search(r"<h3>(.*?)</h3>", chunk, re.S)
            if not t or not ti:
                continue
            ep = re.search(r"<h5>(.*?)</h5>", chunk, re.S)
            hh = int(t.group(1)) % 12 + (12 if t.group(3) == "PM" else 0)
            start = int(datetime(yy, mo, dd, hh, int(t.group(2)), tzinfo=tz).timestamp())
            out.append([start, 0, unescape(ti.group(1)).strip(), unescape(ep.group(1)).strip() if ep else ""])
    out.sort()
    for i in range(len(out)):
        out[i][1] = out[i + 1][0] if i + 1 < len(out) else out[i][0] + 1800
    lo, hi = now - BACK, now + AHEAD
    return [p for p in out if p[1] > lo and p[0] < hi]

def pick(chans, label, names_by_id):
    """Decide which of this source's channel ids we want, for channels still unmatched."""
    want = {}
    index = {}
    for cid, names in names_by_id.items():
        for n in names + [cid.rsplit(".", 1)[0].replace(".", " ")]:
            for k in keys(n):
                if cid not in index.setdefault(k, []):
                    index[k].append(cid)

    def best(k, want_west):
        return min(index[k], key=lambda i: score(i, names_by_id.get(i, []), want_west))
    for c in chans:
        if c["match"]:
            continue
        if c["gid"].lower() == "none":
            continue        # "none" in channels.txt: this stream doesn't follow any listing
        if c["pluto"] and label != "pluto":
            continue        # a Pluto stream has its own lineup: only Pluto's listings are right for it
        cid = None
        if c["gid"] and c["gid"] in names_by_id:
            cid = c["gid"]
        elif c["pluto"] and label == "pluto":
            cid = next((i for i in names_by_id if c["pluto"] in i.lower()), None)
        if not cid and c["call"] and label in ("us-locals", "us"):
            for i, names in names_by_id.items():
                if any(re.match(c["call"] + r"(\b|-|$)", n.upper()) for n in names + [i.upper()]):
                    cid = i
                    break
        if not cid:
            ww = "west" in (c["shown"] + " " + c["plname"]).lower()
            tries = []
            for n in (c["shown"], c["plname"]):
                for k in keys(n):
                    tries += [k] + ALIASES.get(k, [])
            hit = next((best(k, ww) for k in tries if k in index), None)
            if hit:
                cid = hit
        if cid:
            c["match"] = (label, cid)
            want.setdefault(cid, []).append(c)
    return want

def read_source(chans, label, url, now):
    try:
        data = fetch(url)
    except Exception as e:
        print(f"  {label}: could not download ({e})")
        return
    names_by_id, want = {}, None
    lo, hi = now - BACK, now + AHEAD
    count = 0
    for ev, el in ET.iterparse(__import__("io").BytesIO(data), events=("end",)):
        if el.tag == "channel":
            names_by_id[el.get("id", "")] = [d.text or "" for d in el.findall("display-name")]
            el.clear()
        elif el.tag == "programme":
            if want is None:
                want = pick(chans, label, names_by_id)
            targets = want.get(el.get("channel", ""))
            if targets:
                a, b = when(el.get("start", "")), when(el.get("stop", ""))
                if b > lo and a < hi:
                    t = (el.findtext("title") or "").strip()
                    sub = (el.findtext("sub-title") or "").strip()
                    for c in targets:
                        c["progs"].append([a, b, t, sub])
                        count += 1
            el.clear()
    if want is None:
        want = pick(chans, label, names_by_id)
    print(f"  {label}: {len(names_by_id)} channels listed, matched {len(want)}, {count} shows")

def roku(cid, now):
    """Schedule for a Roku Channel live channel (e.g. PBS Retro), from the schedule The Roku Channel's own
    web page shows. It only covers the next few hours, so the guide is rebuilt every hour."""
    from urllib.parse import quote
    inner = f"https://content.sr.roku.com/content/v1/roku-trc/{cid}?featureInclude=linearSchedule"
    url = "https://therokuchannel.roku.com/api/v2/homescreen/content/" + quote(inner, safe="")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        print(f"  roku {cid}: could not download ({e})")
        return []
    out = []
    for e in (data.get("features") or {}).get("linearSchedule") or []:
        start = int(e.get("start") or 0)
        end = int(e.get("end") or (start + int(e.get("duration") or 0)))
        if not start or end <= start:
            continue
        ct = e.get("content") or {}
        series = ((ct.get("series") or {}).get("title") or "").strip()
        title = (ct.get("title") or "").strip()
        out.append([start, end, series or title or "PBS Retro", title if series and title != series else ""])
    lo, hi = now - BACK, now + AHEAD
    return [p for p in sorted(out) if p[1] > lo and p[0] < hi]

def main():
    chans = load_channels(sys.argv[1] if len(sys.argv) > 1 else "channels.txt")
    now = int(time.time())
    print(f"{len(chans)} channels to find")
    # Channels marked "tvinsider:<slug>" in channels.txt take their listings from tvinsider.com.
    for c in chans:
        if c["gid"].lower().startswith("tvinsider:"):
            slug = c["gid"].split(":", 1)[1].strip()
            c["progs"] = tvinsider(slug, now)
            if c["progs"]:
                c["match"] = ("tvinsider", slug)
            print(f"  tvinsider {slug}: {len(c['progs'])} shows")
        # Channels marked "roku:<content id>" take their listings from The Roku Channel's own schedule.
        if c["gid"].lower().startswith("roku:"):
            rid = c["gid"].split(":", 1)[1].strip()
            c["progs"] = roku(rid, now)
            if c["progs"]:
                c["match"] = ("roku", rid)
            print(f"  roku {rid}: {len(c['progs'])} shows")
    for label, url in SOURCES:
        read_source(chans, label, url, now)
    # A second feed of a channel shares the first one's listings.
    for c in chans:
        if not c["progs"]:
            twin = next((o for o in chans if o is not c and o["progs"] and not c["pluto"] and not o["pluto"] and c["gid"].lower() != "none" and keys(c["plname"]) and keys(o["plname"])[:1] == keys(c["plname"])[:1]), None)
            if twin:
                c["progs"] = list(twin["progs"])
                c["match"] = ("same as", twin["num"])
    out = {"updated": now, "ch": {}}
    rep = []
    for c in chans:
        ps = sorted({(p[0], p[1], p[2], p[3]) for p in c["progs"]})
        ps = [list(p) for p in ps if p[1] > now - 600][:MAX_PER_CH]
        if ps:
            out["ch"][c["num"]] = ps
        m = c["match"]
        now_show = next((p[2] for p in ps if p[0] <= now < p[1]), "")
        rep.append(f'{c["num"]:>4}  {c["shown"]:<28} ' + (f'{m[0]}: {m[1]}   now: {now_show}' if m and ps else ("found but no shows listed: " + f"{m[0]}: {m[1]}" if m else "NOT FOUND")))
    json.dump(out, open("guide.json", "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    open("guide-report.txt", "w", encoding="utf-8").write("\n".join(rep) + "\n")
    print(f'guide.json: {len(out["ch"])} of {len(chans)} channels have listings')

if __name__ == "__main__":
    main()
