"""
Live cricket scoreboard: pick a match in the terminal, watch it update in your browser.
No third-party packages needed.

    python cricket_scoreboard.py                 # list matches, pick one, opens http://127.0.0.1:8000/overlay
    python cricket_scoreboard.py --list          # just print the fixture list
    python cricket_scoreboard.py --key 1557 --overs 50   # skip the picker (key = the fixture's "mf" field)
    python cricket_scoreboard.py --interval 5 --port 9000 --no-browser
    python cricket_scoreboard.py --feed-file feed.json   # offline test with a saved feed

Views:  /overlay (TV-style broadcast, add ?transparent or ?chroma for OBS)   /dashboard (full stats page)
Styling lives in ./static (dashboard.css, overlay.css, live.js, overlay.js) in the split version.
"""
import argparse
import html
import json
import math
import re
import sys
import threading
import time
import urllib.request
import webbrowser
import zlib
import datetime
import http.server as httpserver
from collections import OrderedDict
from pathlib import Path

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/158.0.0.0 Safari/537.36")
HEADERS = {
    "accept": "*/*",
    "accept-language": "en-US,en;q=0.9",
    "origin": "https://cricketlivenow.com",
    "referer": "https://cricketlivenow.com/",
    "user-agent": UA,
}
SV3_URL = "https://api.goscorer.com/api/v3/getSV3?key={key}"
MAP_URL = "https://oc.crickapi.com/mapping/getHomeMapData"
FEED_URL = "https://content.crickapi.com/commentary/v3/getBallFeeds"

FIXTURE_URL = "https://crickapi.com/fixture/getFixture"
TEAMS = {}  # short code (from "tsl") -> {"name","color"}; filled on every render
INNING_COLORS = ["#38bdf8", "#f472b6", "#a3e635", "#fb923c"]

ASSETS_DIR = Path(__file__).resolve().parent / "static"
EMBEDDED = {}  # filled in the single-file build; otherwise assets are read from ./static on every request


def asset(name):
    """CSS / JS live in ./static so they can be edited without touching Python (refresh the browser to see changes)."""
    if name in EMBEDDED:
        return EMBEDDED[name]
    return (ASSETS_DIR / name).read_text(encoding="utf-8")


def http(url, payload=None, extra=None, timeout=15):
    headers = dict(HEADERS)
    data = None
    if payload is not None:
        headers["content-type"] = "application/json"
        data = json.dumps(payload).encode()
    if extra:
        headers.update(extra)
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def unwrap(resp):
    """The feed is a bare list in the sample, but be tolerant of {data: [...]}."""
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict):
        for k in ("data", "feeds", "ballFeeds", "result", "items"):
            v = resp.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                inner = unwrap(v)
                if inner:
                    return inner
    return []


def fetch_feed(key, known_ids=None, max_pages=150):
    """Newest-first paging. With known_ids, stops as soon as a page reaches events we already have."""
    known = known_ids or set()
    events, seen, last = [], set(), None
    for page_no in range(max_pages):
        try:
            page = unwrap(http(FEED_URL, {"matchKey": str(key), "lastDocId": last,
                                          "filters": {}, "lang": "en"}))
        except Exception as exc:
            if page_no == 0:
                raise
            print(f"[warn] feed page {page_no + 1} failed: {exc}", file=sys.stderr)
            break
        fresh = [e for e in page if e.get("id") not in seen]
        if not fresh:
            break
        seen.update(e.get("id") for e in fresh)
        new = [e for e in fresh if e.get("id") not in known]
        events.extend(new)
        if not known and page_no and page_no % 5 == 0:
            print(f"  ...loaded {len(events)} events", flush=True)
        if len(new) < len(fresh):  # reached events we already have
            break
        last = page[-1].get("id")
    return events


def fetch_lookup(teams=(), series=(), venues=(), players=()):
    """getHomeMapData: key lists in, {group: {f_key: name}} out (groups p, t, s, v, u)."""
    resp = http(MAP_URL, {"p": sorted(players), "s": sorted(series), "u": [], "v": sorted(venues),
                          "t": sorted(teams), "lc": "en"}, extra={"type": "datewise"})
    out = {}
    for group in ("p", "t", "s", "v", "u"):
        out[group] = {}
        for item in resp.get(group) or []:
            if isinstance(item, dict) and item.get("f_key"):
                out[group][item["f_key"]] = re.sub(r"\s+", " ", str(item.get("n", ""))).strip()
    return out


def fetch_fixtures(pages=1):
    out, seen = [], set()
    for pg in range(pages):
        data = unwrap(http(FIXTURE_URL, {"type": "0", "page": pg, "wise": "1", "lang": "en",
                                         "formatType": ""}))
        fresh = [f for f in data if f.get("id") not in seen]
        if not fresh:
            break
        seen.update(f.get("id") for f in fresh)
        out.extend(fresh)
    return out


def player_keys(events):
    keys = set()
    for e in events:
        for f in ("pf", "bf", "pf1", "pf2", "player_fkey"):
            if e.get(f):
                keys.add(e[f])
        for d in e.get("owd") or []:
            if d.get("pf"):
                keys.add(d["pf"])
    return sorted(keys)


def fetch_names(keys):
    if not keys:
        return {}
    resp = http(MAP_URL, {"p": keys, "s": [], "u": [], "v": [], "t": [], "lc": "en"},
                extra={"type": "datewise"})
    return {p["f_key"]: re.sub(r"\s+", " ", p["n"]).strip() for p in resp.get("p", [])}


def parse_tsl(tsl):
    """'UGN 143-10 (42.2)' -> ('UGN', 143, 10, '42.2')"""
    m = re.match(r"^(\S+)\s+(\d+)-(\d+)\s+\(([\d.]+)\)", tsl or "")
    return (m[1], int(m[2]), int(m[3]), m[4]) if m else None


def overs_float(o):
    """'41.5' -> 41.8333 (true overs)"""
    try:
        whole, _, balls = str(o).partition(".")
        return int(whole) + (int(balls or 0) / 6)
    except ValueError:
        return 0.0


def infer_names(events):
    names = {}
    for e in events:
        if e.get("type") == "b" and " to " in (e.get("c1") or ""):
            bowler, batter = e["c1"].split(" to ", 1)
            if e.get("bf"):
                names[e["bf"]] = bowler.strip()
            if e.get("pf"):
                names[e["pf"]] = batter.strip()
        if e.get("type") == "w" and e.get("player_fkey"):
            names[e["player_fkey"]] = e.get("player_fullname") or e.get("player")
        if e.get("type") == "o" and e.get("bf") and e.get("bowler"):
            names[e["bf"]] = e["bowler"]
    return names


def build_model(events):
    ev = sorted(events, key=lambda e: e.get("id", 0))
    innings = OrderedDict()
    result = None
    for e in ev:
        t = e.get("type")
        if t == "wc":
            result = e
            continue
        inn = innings.setdefault(e.get("inning", 0),
                                 {"balls": [], "overs": [], "wkts": [], "tsl": None})
        if t == "b":
            inn["balls"].append(e)
        elif t == "o":
            inn["overs"].append(e)
        elif t == "w":
            inn["wkts"].append(e)
        if t in ("b", "o", "w", "ps") and e.get("tsl"):
            inn["tsl"] = e["tsl"]
    return ev, OrderedDict(sorted(innings.items(), key=lambda kv: str(kv[0]).zfill(4))), result


def esc(x):
    return html.escape("" if x is None else str(x))


def team_name(short):
    return TEAMS.get(short, {}).get("name", short)


def team_color(short):
    return TEAMS.get(short, {}).get("color") or hash_color(short)


def chip(tok, small=False):
    t = str(tok).strip()
    u = t.upper()
    if u == "W":
        cls = "w"
    elif t == "4":
        cls = "four"
    elif t == "6":
        cls = "six"
    elif t == "0":
        cls = "zero"
    elif t.isdigit():
        cls = "run"
    else:
        cls = "extra"
    return f'<span class="chip {cls}{" sm" if small else ""}">{esc(t)}</span>'


def expand_teams(text):
    for short, info in TEAMS.items():
        text = re.sub(rf"\b{re.escape(short)}\b", info["name"], text or "")
    return text


def team_card(short, runs, wkts, overs, note=""):
    color = team_color(short)
    crr = f"{runs / overs_float(overs):.2f}" if overs and overs_float(overs) else "–"
    ov = f'<span class="ov">{esc(overs)} ov</span>' if overs else ""
    return f"""
    <div class="team" style="--tc:{color}">
      <div class="badge">{esc(short[:3])}</div>
      <div>
        <div class="tname">{esc(team_name(short))}</div>
        <div class="score">{runs}<span class="slash">/</span>{wkts} {ov}</div>
        <div class="sub">{('CRR ' + crr) if overs else ''} {esc(note)}</div>
      </div>
    </div>"""


def header_html(innings, result):
    cards = []
    shorts_seen = []
    for inn in innings.values():
        p = parse_tsl(inn["tsl"])
        if p:
            shorts_seen.append(p[0])
            cards.append((p[0], p[1], p[2], p[3], ""))

    banner = ""
    if result:
        banner = (f'<div class="banner done"><span class="trophy">🏆</span>'
                  f'{esc(expand_teams(result.get("c", "")))}</div>')
        # Derive the side that isn't in the feed (e.g. team batting first) from "won by N runs".
        text = result.get("c", "")
        m = re.match(r"^(\S+) won by (\d+) runs", text)
        if m and cards and m[1] not in shorts_seen:
            last = cards[-1]
            cards.insert(0, (m[1], last[1] + int(m[2]), 10, "", "(from result)"))
    else:
        banner = '<div class="banner live"><span class="pulse"></span>LIVE</div>'

    left = team_card(*cards[0]) if cards else ""
    right = team_card(*cards[1]) if len(cards) > 1 else ""
    return f'<header class="hero">{left}{banner}{right}</header>'


def current_over_html(innings):
    inn = list(innings.values())[-1] if innings else None
    if not inn or not inn["balls"]:
        return ""
    last_on = inn["balls"][-1].get("on")
    completed = {o.get("o") for o in inn["overs"]}
    done_label = last_on + 1
    if done_label in completed:  # last over finished
        summary = [o for o in inn["overs"] if o.get("o") == done_label][-1]
        toks = str(summary.get("rb", "")).split(".")
        title, runs = f"Over {done_label} · completed", summary.get("runs", 0)
    else:
        balls = [b for b in inn["balls"] if b.get("on") == last_on]
        toks = [b.get("b") for b in balls]
        runs = sum(int(t) for t in toks if str(t).isdigit())
        title = f"Over {last_on + 1} · in progress"
    chips = "".join(chip(t) for t in toks)
    return f"""
    <section class="card">
      <div class="card-h"><span>{esc(title)}</span><span class="pill">{runs} runs</span></div>
      <div class="chips">{chips}</div>
    </section>"""


def batting_html(innings, names):
    out = []
    for idx, inn in innings.items():
        p = parse_tsl(inn["tsl"])
        label = f"{team_name(p[0])} innings" if p else f"Innings {idx}"
        rows, out_keys = [], set()
        for w in inn["wkts"]:
            out_keys.add(w.get("player_fkey"))
            sr = w.get("sr", "")
            rows.append(f"<tr><td class='l'><b>{esc(w.get('player_fullname') or w.get('player'))}</b>"
                        f"<div class='muted'>{esc(w.get('wicketDesc'))}</div></td>"
                        f"<td><b>{w.get('r', '')}</b></td><td>{w.get('b', '')}</td><td>{esc(sr)}</td></tr>")
        if inn["overs"]:
            last = inn["overs"][-1]
            for pk, st in ((last.get("pf1"), last.get("s1")), (last.get("pf2"), last.get("s2"))):
                if pk and pk not in out_keys and st:
                    m = re.match(r"(\d+)\((\d+)\)", st)
                    r_, b_ = (int(m[1]), int(m[2])) if m else ("", "")
                    sr = f"{r_ / b_ * 100:.2f}" if m and b_ else ""
                    rows.append(f"<tr class='notout'><td class='l'><b>{esc(names.get(pk, pk))}*</b>"
                                f"<div class='muted'>not out</div></td><td><b>{r_}</b></td>"
                                f"<td>{b_}</td><td>{sr}</td></tr>")
        if rows:
            out.append(f"""<section class="card"><div class="card-h"><span>Batting · {esc(label)}</span></div>
            <table><thead><tr><th class="l">Batter</th><th>R</th><th>B</th><th>SR</th></tr></thead>
            <tbody>{''.join(rows)}</tbody></table></section>""")
    return "".join(out)


def bowling_html(innings, names):
    out = []
    for idx, inn in innings.items():
        figs = OrderedDict()
        for o in inn["overs"]:
            if o.get("bd"):
                figs[o.get("bf")] = (o.get("bowler") or names.get(o.get("bf"), o.get("bf")), o["bd"])
        rows = []
        for _, (name, bd) in figs.items():
            m = re.match(r"(\d+)-(\d+)\(([\d.]+)\)", bd)
            if not m:
                continue
            w, r, ov = int(m[1]), int(m[2]), m[3]
            eco = f"{r / overs_float(ov):.2f}" if overs_float(ov) else "–"
            rows.append(f"<tr><td class='l'><b>{esc(name)}</b></td><td>{ov}</td><td><b>{w}</b></td>"
                        f"<td>{r}</td><td>{eco}</td></tr>")
        if rows:
            p = parse_tsl(inn["tsl"])
            out.append(f"""<section class="card"><div class="card-h"><span>Bowling · against {esc(team_name(p[0]) if p else idx)}</span></div>
            <table><thead><tr><th class="l">Bowler</th><th>O</th><th>W</th><th>R</th><th>ECO</th></tr></thead>
            <tbody>{''.join(rows)}</tbody></table></section>""")
    return "".join(out)


def fow_html(innings):
    out = []
    for idx, inn in innings.items():
        if not inn["wkts"]:
            continue
        items = []
        for w in inn["wkts"]:
            p = parse_tsl(w.get("tsl"))
            score = f"{p[1]}-{p[2]}" if p else ""
            items.append(f"<li><span class='wn'>{w.get('wn', '')}</span>"
                         f"<div><b>{esc(w.get('player_fullname') or w.get('player'))}</b> "
                         f"<span class='muted'>{w.get('r', '')}({w.get('b', '')})</span>"
                         f"<div class='muted'>{esc(w.get('wicketDesc'))}</div></div>"
                         f"<span class='fow'>{score}<small>{esc(w.get('o'))} ov</small></span></li>")
        out.append(f"""<section class="card"><div class="card-h"><span>Fall of wickets</span></div>
        <ul class="fow-list">{''.join(items)}</ul></section>""")
    return "".join(out)


def overs_html(innings):
    cards = []
    for idx, inn in innings.items():
        for o in reversed(inn["overs"]):
            toks = str(o.get("rb", "")).split(".")
            chips = "".join(chip(t, True) for t in toks)
            wk = o.get("ow", 0)
            cards.append(f"""<div class="over">
              <div class="over-top"><b>Over {o.get('o')}</b><span class="muted">{esc(o.get('s'))}</span></div>
              <div class="chips">{chips}</div>
              <div class="over-meta"><span>{esc(o.get('bowler'))} <span class="muted">{esc(o.get('bd'))}</span></span>
              <span class="pill">{o.get('runs', 0)} r{f' · {wk} w' if wk else ''}</span></div>
              <div class="muted sm">{esc(o.get('p1'))} {esc(o.get('s1'))} · {esc(o.get('p2'))} {esc(o.get('s2'))}</div>
            </div>""")
    if not cards:
        return ""
    return f"""<section class="card wide"><div class="card-h"><span>Over by over</span></div>
    <div class="over-grid">{''.join(cards)}</div></section>"""


def commentary_html(ev, names, limit=80):
    items = []
    for e in reversed(ev):
        t = e.get("type")
        if t == "w":
            items.append(f"""<li class="c-wkt"><div class="c-ball">{esc(e.get('o'))}</div>
              <div>{chip('W')} <b>WICKET! {esc(e.get('player_fullname'))}</b> {esc(e.get('wicketDesc'))}
              <div class="muted">{e.get('r', '')}({e.get('b', '')}) · SR {esc(e.get('sr'))} · {esc(e.get('tsl'))}</div></div></li>""")
        elif t == "b":
            text = " ".join(x for x in (e.get("c1"), e.get("c2")) if x)
            items.append(f"""<li><div class="c-ball">{esc(e.get('o'))}</div>
              <div>{chip(e.get('b'), True)} {esc(text)}
              <span class="muted">· {esc(e.get('s'))}</span></div></li>""")
        if len(items) >= limit:
            break
    return f"""<section class="card wide"><div class="card-h"><span>Commentary</span></div>
    <ul class="comm">{''.join(items)}</ul></section>"""


def chart_html(innings):
    pts_all = []
    for idx, inn in innings.items():
        pts, wk = [(0.0, 0)], []
        for b in inn["balls"]:
            m = re.match(r"(\d+)/(\d+)", str(b.get("s", "")))
            if not m:
                continue
            x, y = overs_float(b.get("o")), int(m[1])
            pts.append((x, y))
            if str(b.get("b")).upper() == "W":
                wk.append((x, y))
        pts_all.append((idx, pts, wk, parse_tsl(inn["tsl"])))
    if not any(len(p[1]) > 1 for p in pts_all):
        return ""
    xmax = max(10, math.ceil(max(pt[0] for _, pts, _, _ in pts_all for pt in pts) / 10) * 10)
    ymax = max(50, math.ceil(max(pt[1] for _, pts, _, _ in pts_all for pt in pts) / 50) * 50)
    W, H, L, B, T, R = 900, 280, 46, 30, 14, 16

    def sx(x): return L + x / xmax * (W - L - R)
    def sy(y): return H - B - y / ymax * (H - B - T)

    grid = ""
    for gy in range(0, ymax + 1, 50):
        grid += (f'<line x1="{L}" x2="{W - R}" y1="{sy(gy):.1f}" y2="{sy(gy):.1f}" class="g"/>'
                 f'<text x="{L - 8}" y="{sy(gy) + 4:.1f}" class="ax" text-anchor="end">{gy}</text>')
    for gx in range(0, xmax + 1, 10):
        grid += f'<text x="{sx(gx):.1f}" y="{H - 8}" class="ax" text-anchor="middle">{gx}</text>'

    lines, legend = "", ""
    for n, (idx, pts, wk, p) in enumerate(pts_all):
        c = INNING_COLORS[n % len(INNING_COLORS)]
        d = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in pts)
        lines += f'<polyline points="{d}" fill="none" stroke="{c}" stroke-width="2.6" stroke-linejoin="round"/>'
        for x, y in wk:
            lines += f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="4.5" fill="#ef4444" stroke="#0b1220" stroke-width="1.5"/>'
        legend += f'<span><i style="background:{c}"></i>{esc(team_name(p[0]) if p else "Innings " + str(idx))}</span>'
    return f"""<section class="card wide"><div class="card-h"><span>Run progression</span>
    <span class="legend">{legend}<span><i class="wdot"></i>Wicket</span></span></div>
    <svg viewBox="0 0 {W} {H}" class="chart">{grid}{lines}</svg></section>"""


# --------------------------------------------------------------------------- #
# Teams (short code in "tsl" -> name/colour), built from the feed + team lookup
# --------------------------------------------------------------------------- #
def hash_color(s):
    return f"hsl({zlib.crc32(s.encode()) % 360} 85% 60%)"


def fill_teams(innings, result, fkey_names):
    TEAMS.clear()
    for inn in innings.values():
        p = parse_tsl(inn["tsl"])
        if not p:
            continue
        fk = next((b.get("bat_team_fkey") for b in reversed(inn["balls"]) if b.get("bat_team_fkey")), None)
        TEAMS[p[0]] = {"name": fkey_names.get(fk, p[0]), "fkey": fk}
    if result:
        m = re.match(r"^(\S+) won", result.get("c", ""))
        if m and result.get("winner") in fkey_names:
            TEAMS.setdefault(m[1], {})["name"] = fkey_names[result["winner"]]
            TEAMS[m[1]]["fkey"] = result["winner"]
    for short, info in TEAMS.items():
        info.setdefault("name", short)
        info["color"] = hash_color(short)


def team_keys(events):
    keys = set()
    for e in events:
        for f in ("bat_team_fkey", "bowl_tfkey", "winner"):
            if e.get(f):
                keys.add(str(e[f]))
    return keys


# --------------------------------------------------------------------------- #
# Page rendering
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Full-screen dashboard (/dashboard)
# --------------------------------------------------------------------------- #
DASH_FONTS = ('<link rel="preconnect" href="https://fonts.googleapis.com">'
              '<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800'
              '&family=Oswald:wght@500;600;700&display=swap" rel="stylesheet">')
SIDE_COLORS = ["#38bdf8", "#f472b6"]  # innings 1 / innings 2 accents (charts, bars, tables)


def initials(name):
    w = re.findall(r"[A-Za-z]+", name or "")
    return ("".join(x[0] for x in w[:2])).upper() or "?"


def avatar(key, name, cls="av"):
    img = f'<img src="{PLAYER_IMG.format(esc(key))}" alt="" onerror="this.remove()">' if key else ""
    return f'<div class="{cls}"><span>{esc(initials(name))}</span>{img}</div>'


def crest(short, fkey, cls="crest"):
    return (f'<div class="{cls}" style="--tc:{team_color(short)}"><span>{esc(str(short)[:3])}</span>'
            f'{ov_flag(team_chain(short, fkey), "cimg")}</div>')


def _int(x, default=0):
    try:
        return int(x)
    except (TypeError, ValueError):
        return default


def innings_stats(inn, names):
    """Everything the dashboard needs about one innings, worked out from the ball-by-ball feed."""
    balls = inn["balls"]
    p = parse_tsl(inn["tsl"])
    wk_by = {w.get("player_fkey"): w for w in inn["wkts"] if w.get("player_fkey")}
    bat, bdots, per_over = {}, {}, {}
    legal = dots = fours = sixes = extras = 0
    ov_runs, ov_wk, worm, wk_pts, parts = {}, {}, [(0.0, 0)], [], []
    p_runs = p_balls = 0
    for b in balls:
        pb = parse_ball(b.get("b"))
        k = b.get("pf")
        if k:
            s = bat.setdefault(k, dict(r=0, b=0, f=0, s=0, first=b.get("id", 0)))
            s["r"] += pb["bat"]
            s["b"] += 1 if pb["faced"] else 0
            s["f"] += 1 if pb["four"] else 0
            s["s"] += 1 if pb["six"] else 0
        if pb["legal"]:
            legal += 1
            dots += 1 if pb["total"] == 0 else 0
        fours += 1 if pb["four"] else 0
        sixes += 1 if pb["six"] else 0
        extras += max(pb["total"] - pb["bat"], 0)
        on = b.get("on", 0)
        ov_runs[on] = ov_runs.get(on, 0) + pb["total"]
        ov_wk[on] = ov_wk.get(on, 0) + (1 if pb["wkt"] else 0)
        po = per_over.setdefault((on, b.get("bf")), [0, 0])
        po[0] += 1 if pb["legal"] else 0
        po[1] += pb["bowl"]
        if pb["legal"] and pb["bowl"] == 0:
            bdots[b.get("bf")] = bdots.get(b.get("bf"), 0) + 1
        p_runs += pb["total"]
        p_balls += 1 if pb["legal"] else 0
        m = re.match(r"(\d+)/(\d+)", str(b.get("s", "")))
        if m:
            x, y = overs_float(b.get("o")), int(m[1])
            worm.append((x, y))
            if pb["wkt"]:
                wk_pts.append((x, y))
        if pb["wkt"]:
            parts.append(dict(runs=p_runs, balls=p_balls, wkt=len(parts) + 1))
            p_runs = p_balls = 0
    if (p_runs or p_balls) and len(parts) < 10:
        parts.append(dict(runs=p_runs, balls=p_balls, wkt=len(parts) + 1, open=True))

    batters = []
    for k, s in bat.items():
        w = wk_by.get(k)
        r, bl = s["r"], s["b"]
        if w:
            r, bl = _int(w.get("r"), r), _int(w.get("b"), bl)
        batters.append(dict(key=k, name=names.get(k) or (w or {}).get("player_fullname") or k, r=r, b=bl,
                            f=s["f"], s=s["s"], sr=(r / bl * 100 if bl else 0.0), out=bool(w),
                            how=str(w.get("wicketDesc") or "out") if w else "not out", order=s["first"]))
    for k, w in wk_by.items():
        if k not in bat:
            r, bl = _int(w.get("r")), _int(w.get("b"))
            batters.append(dict(key=k, name=names.get(k) or w.get("player_fullname") or k, r=r, b=bl, f=0, s=0,
                                sr=(r / bl * 100 if bl else 0.0), out=True,
                                how=str(w.get("wicketDesc") or "out"), order=w.get("id", 0)))
    if inn["overs"]:
        last = inn["overs"][-1]
        for pk, pn in ((last.get("pf1"), last.get("p1")), (last.get("pf2"), last.get("p2"))):
            if pk and pk not in bat and pk not in wk_by:
                batters.append(dict(key=pk, name=names.get(pk) or pn or pk, r=0, b=0, f=0, s=0, sr=0.0, out=False,
                                    how="not out", order=last.get("id", 0) + 1))
    batters.sort(key=lambda x: x["order"])

    nonrun = [w for w in inn["wkts"] if w.get("bf") and "run out" not in str(w.get("wicketDesc", "")).lower()]
    wk_ev = {}
    for w in nonrun:
        wk_ev[w["bf"]] = wk_ev.get(w["bf"], 0) + 1
    bnames = {o.get("bf"): o.get("bowler") for o in inn["overs"] if o.get("bf") and o.get("bowler")}
    bowlers = []
    for bk in {b.get("bf") for b in balls if b.get("bf")}:
        w_, r_, bl_, base = 0, 0, 0, 0
        mine = [o for o in inn["overs"] if o.get("bf") == bk and o.get("bd")]
        if mine:
            mm = re.match(r"(\d+)-(\d+)\(([\d.]+)\)", mine[-1]["bd"])
            if mm:
                w_, r_, bl_, base = int(mm[1]), int(mm[2]), overs_to_balls(mm[3]), mine[-1].get("id", 0)
        for b in balls:
            if b.get("bf") == bk and b.get("id", 0) > base:
                pb = parse_ball(b.get("b"))
                r_ += pb["bowl"]
                bl_ += 1 if pb["legal"] else 0
                w_ += 1 if pb["wkt"] else 0
        if wk_ev:
            w_ = wk_ev.get(bk, 0)
        elif inn["wkts"] and not nonrun:
            w_ = 0
        maid = sum(1 for (on, k2), (lg, rn) in per_over.items() if k2 == bk and lg >= 6 and rn == 0)
        bowlers.append(dict(key=bk, name=names.get(bk) or bnames.get(bk) or bk, w=w_, r=r_,
                            ov=f"{bl_ // 6}.{bl_ % 6}", balls=bl_, eco=(r_ / (bl_ / 6)) if bl_ else 0.0,
                            dots=bdots.get(bk, 0), m=maid))
    bowlers.sort(key=lambda x: (-x["w"], x["r"]))

    fow = []
    for w in inn["wkts"]:
        tp = parse_tsl(w.get("tsl"))
        fow.append(dict(wn=w.get("wn", ""), score=f"{tp[1]}/{tp[2]}" if tp else "",
                        name=w.get("player_fullname") or w.get("player") or "", over=w.get("o", "")))
    short, runs, wk, ovs = p if p else ("", 0, 0, "")
    pp_runs = sum(v for k, v in ov_runs.items() if k < 6)
    pp_wk = sum(v for k, v in ov_wk.items() if k < 6)
    best = max(parts, key=lambda x: x["runs"], default=None)
    return dict(short=short, name=team_name(short), fkey=TEAMS.get(short, {}).get("fkey"), runs=runs, wk=wk, ovs=ovs,
                crr=(runs / overs_float(ovs)) if overs_float(ovs) else 0.0, bat=batters, bowl=bowlers, fow=fow,
                extras=extras, fours=fours, sixes=sixes, bdry=fours * 4 + sixes * 6,
                dot_pct=round(dots / legal * 100) if legal else 0, legal=legal,
                ov_runs=ov_runs, ov_wk=ov_wk, worm=worm, wk_pts=wk_pts, best_ps=best,
                pp=(pp_runs, pp_wk) if legal >= 6 else None)


def match_leaders(sts):
    bats, bowls, perf = [], [], {}
    for i, st in enumerate(sts):
        opp = sts[1 - i]["short"] if len(sts) == 2 else ""
        for b in st["bat"]:
            bats.append(dict(b, team=st["short"], side=i))
            q = perf.setdefault(b["key"], dict(key=b["key"], name=b["name"], team=st["short"], side=i,
                                               r=0, b=0, w=0, wr=0, wov="", )) 
            q["r"] += b["r"]
            q["b"] += b["b"]
        for w in st["bowl"]:
            bowls.append(dict(w, team=opp, side=1 - i))
            q = perf.setdefault(w["key"], dict(key=w["key"], name=w["name"], team=opp, side=1 - i,
                                               r=0, b=0, w=0, wr=0, wov=""))
            q["w"] += w["w"]
            q["wr"] += w["r"]
            q["wov"] = w["ov"]
    tiles, used = [], set()

    def tile(label, rec, big, small, sub, star=False):
        used.add(rec["key"])
        tiles.append(f'''<div class="lt{" star" if star else ""}" style="--lc:{SIDE_COLORS[rec.get("side", 0) % 2]}">
          <div class="lt-l">{label}</div>{avatar(rec["key"], rec["name"], "av lg")}
          <div class="lt-n">{esc(rec["name"])}</div><div class="lt-t">{esc(team_name(rec["team"]) if rec["team"] else "")}</div>
          <div class="lt-big{" long" if len(str(big)) > 8 else ""}">{big}<small>{small}</small></div><div class="lt-s">{sub}</div></div>''')

    def best(rows, key, ok=lambda x: True):
        """Best row by key, skipping anyone already shown in an earlier tile."""
        cand = [x for x in rows if ok(x) and x["key"] not in used]
        return max(cand, key=key) if cand else None

    if bats:
        top = max(bats, key=lambda x: (x["r"], -x["b"]))
        if top["r"] or top["b"]:
            tile("Top scorer", top, top["r"], f' ({top["b"]})',
                 f'{top["f"]}×4 · {top["s"]}×6 · SR {top["sr"]:.1f}', star=True)
    if bowls:
        bb = min(bowls, key=lambda x: (-x["w"], x["r"], x["balls"]))
        if bb["balls"]:
            tile("Best bowler", bb, f'{bb["w"]}-{bb["r"]}', f' ({bb["ov"]})',
                 f'ECO {bb["eco"]:.2f} · {bb["dots"]} dots', star=True)
    hero = best(perf.values(), lambda x: (x["r"] + 25 * x["w"], -x["b"]), lambda x: x["r"] + x["w"] > 0 and (x["b"] or x["w"]))
    if hero:
        bits = ([f'{hero["r"]}({hero["b"]})'] if hero["b"] else []) + ([f'{hero["w"]}/{hero["wr"]}'] if hero["w"] or hero["wr"] else [])
        tile("Star performer", hero, " & ".join(bits), "", "runs + 25 per wicket", star=True)
    six = best(bats, lambda x: (x["s"], x["r"]), lambda x: x["s"] > 0)
    if six:
        tile("Most sixes", six, six["s"], " × 6", f'{six["r"]}({six["b"]}) · SR {six["sr"]:.1f}')
    four = best(bats, lambda x: (x["f"], x["r"]), lambda x: x["f"] > 0)
    if four:
        tile("Most fours", four, four["f"], " × 4", f'{four["r"]}({four["b"]}) · SR {four["sr"]:.1f}')
    sr = best(bats, lambda x: x["sr"], lambda x: x["b"] >= 10 and x["r"] >= 15)
    if sr:
        tile("Best strike rate", sr, f'{sr["sr"]:.0f}', "", f'{sr["r"]}({sr["b"]}) · {sr["f"]}×4 {sr["s"]}×6')
    eco = best(bowls, lambda x: -x["eco"], lambda x: x["balls"] >= 12)
    if eco:
        tile("Best economy", eco, f'{eco["eco"]:.2f}', "", f'{eco["w"]}-{eco["r"]} ({eco["ov"]})')
    return "".join(tiles[:6])


def facts_html(sts, max_overs):
    a = sts[0]
    b = sts[1] if len(sts) > 1 else None

    def row(label, va, vb, fa=str, fb=str, low_good=False):
        if b is None or vb is None:
            return (f'<div class="cmp"><div class="cl">{label}</div><div class="cv l">{fa(va)}</div>'
                    f'<div class="cbar"><i class="a" style="flex:1"></i></div><div class="cv r"></div></div>')
        tot = (va + vb) or 1
        wa = max(va / tot * 100, 3) if tot else 50
        wb = max(vb / tot * 100, 3) if tot else 50
        la = "lead" if (va < vb if low_good else va > vb) else ""
        lb = "lead" if (vb < va if low_good else vb > va) else ""
        return (f'<div class="cmp"><div class="cl">{label}</div><div class="cv l {la}">{fa(va)}</div>'
                f'<div class="cbar"><i class="a" style="flex:{wa:.1f}"></i><i class="b" style="flex:{wb:.1f}"></i></div>'
                f'<div class="cv r {lb}">{fb(vb)}</div></div>')

    g = lambda k: (a[k], b[k] if b else None)
    rows = [row("Run rate", a["crr"], b["crr"] if b else None, lambda v: f"{v:.2f}", lambda v: f"{v:.2f}"),
            row("Fours", *g("fours")), row("Sixes", *g("sixes")),
            row("Runs in boundaries", *g("bdry")),
            row("Dot balls", a["dot_pct"], b["dot_pct"] if b else None, lambda v: f"{v}%", lambda v: f"{v}%", True),
            row("Extras", *g("extras"), low_good=True)]
    if a["pp"] and max_overs and max_overs <= 20:
        rows.append(row("Powerplay (6 ov)", a["pp"][0], b["pp"][0] if b and b["pp"] else None,
                        lambda v: f"{v}/{a['pp'][1]}", lambda v: f"{v}/{b['pp'][1]}" if b and b["pp"] else ""))
    if a["best_ps"]:
        rows.append(row("Best partnership", a["best_ps"]["runs"],
                        b["best_ps"]["runs"] if b and b["best_ps"] else None))
    legend = (f'<span><i style="background:{SIDE_COLORS[0]}"></i>{esc(a["name"])}</span>' +
              (f'<span><i style="background:{SIDE_COLORS[1]}"></i>{esc(b["name"])}</span>' if b else ""))
    return (f'<section class="card facts"><div class="card-h"><span>Head to head</span><span class="legend">{legend}</span></div>'
            f'{"".join(rows)}</section>')


def bat_table(st, idx, top_key, mx):
    rows = []
    for b in st["bat"]:
        w = max(b["r"] / mx * 100, 1.5) if mx else 0
        star = " ★" if b["key"] == top_key else ""
        how = "not out" if not b["out"] else esc(b["how"])
        rows.append(f'<tr class="{"no" if not b["out"] else ""}{" top" if b["key"] == top_key else ""}" style="--w:{w:.1f}%">'
                    f'<td class="l"><div class="pnm">{avatar(b["key"], b["name"], "av sm")}<div>'
                    f'<b>{esc(b["name"])}{"*" if not b["out"] else ""}</b>{star}<small>{how}</small></div></div></td>'
                    f'<td class="rn"><b>{b["r"]}</b></td><td>{b["b"]}</td><td>{b["f"]}</td><td>{b["s"]}</td>'
                    f'<td>{b["sr"]:.1f}</td></tr>')
    if not rows:
        return ""
    foot = (f'<tr class="ex"><td class="l">Extras</td><td colspan="5">{st["extras"]}</td></tr>'
            f'<tr class="tot"><td class="l">Total</td><td colspan="5"><b>{st["runs"]}/{st["wk"]}</b> '
            f'<span class="muted">({esc(st["ovs"])} ov · RR {st["crr"]:.2f})</span></td></tr>')
    return (f'<table class="bt"><thead><tr><th class="l">Batter</th><th>R</th><th>B</th><th>4s</th><th>6s</th><th>SR</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody><tfoot>{foot}</tfoot></table>')


def bowl_table(st, top_key):
    rows = []
    for w in st["bowl"]:
        rows.append(f'<tr class="{"top" if w["key"] == top_key else ""}"><td class="l"><div class="pnm">'
                    f'{avatar(w["key"], w["name"], "av sm")}<b>{esc(w["name"])}</b></div></td>'
                    f'<td>{w["ov"]}</td><td>{w["m"]}</td><td>{w["r"]}</td><td class="rn"><b>{w["w"]}</b></td>'
                    f'<td>{w["eco"]:.2f}</td><td>{w["dots"]}</td></tr>')
    if not rows:
        return ""
    return (f'<table class="bt bw"><thead><tr><th class="l">Bowler</th><th>O</th><th>M</th><th>R</th><th>W</th>'
            f'<th>ECO</th><th>0s</th></tr></thead><tbody>{"".join(rows)}</tbody></table>')


def scorecard_html(st, idx, opp, mx):
    top = max(st["bat"], key=lambda x: (x["r"], -x["b"]), default=None)
    bb = min(st["bowl"], key=lambda x: (-x["w"], x["r"]), default=None)  # bowlers in THIS innings = the other team
    bowl_label = f'Bowling · {esc(opp["name"])}' if opp else "Bowling"
    fow = "".join(f'<span class="fw"><b>{esc(f["score"])}</b><small>{esc(f["name"])} · {esc(f["over"])} ov</small></span>'
                  for f in st["fow"])
    return (f'<section class="card sc" style="--sc:{SIDE_COLORS[idx % 2]}">'
            f'<div class="sc-h">{crest(st["short"], st["fkey"], "crest sm")}<div><div class="sc-t">{esc(st["name"])}</div>'
            f'<div class="sc-s">{st["runs"]}/{st["wk"]} · {esc(st["ovs"])} overs</div></div></div>'
            f'{bat_table(st, idx, top["key"] if top and top["r"] else None, mx)}'
            f'{"<div class=sc-sub>" + bowl_label + "</div>" + bowl_table(st, bb["key"] if bb and bb["w"] else None) if st["bowl"] else ""}'
            f'{"<div class=sc-sub>Fall of wickets</div><div class=fws>" + fow + "</div>" if fow else ""}</section>')


def worm_svg(sts, max_overs, target=None):
    W, H, L, B, T, R = 900, 340, 50, 36, 20, 22
    allx = [x for s in sts for x, _ in s["worm"]]
    xmax = max_overs or max(10, math.ceil(max(allx) / 5) * 5)
    xmax = max(xmax, math.ceil(max(allx)))
    ytop = max([y for s in sts for _, y in s["worm"]] + [target or 0, 20])
    step = 10 if ytop <= 60 else 20 if ytop <= 140 else 50
    ymax = math.ceil(ytop * 1.06 / step) * step

    def sx(x): return L + x / xmax * (W - L - R)
    def sy(y): return H - B - y / ymax * (H - B - T)

    out = ""
    for gy in range(0, ymax + 1, step):
        out += (f'<line x1="{L}" x2="{W - R}" y1="{sy(gy):.1f}" y2="{sy(gy):.1f}" class="g"/>'
                f'<text x="{L - 9}" y="{sy(gy) + 4:.1f}" class="ax" text-anchor="end">{gy}</text>')
    gx_step = 1 if xmax <= 12 else 2 if xmax <= 24 else 5 if xmax <= 60 else 10
    for gx in range(0, int(xmax) + 1, gx_step):
        out += f'<text x="{sx(gx):.1f}" y="{H - 12}" class="ax" text-anchor="middle">{gx}</text>'
    out += f'<text x="{W - R}" y="{H - 1}" class="ax" text-anchor="end">overs</text>'
    defs = ""
    for i, s in enumerate(sts):
        c = SIDE_COLORS[i % 2]
        defs += (f'<linearGradient id="wg{i}" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="{c}" stop-opacity=".35"/>'
                 f'<stop offset="1" stop-color="{c}" stop-opacity="0"/></linearGradient>')
    if target:
        out += (f'<line x1="{L}" x2="{W - R}" y1="{sy(target):.1f}" y2="{sy(target):.1f}" class="tg"/>'
                f'<text x="{L + 8}" y="{sy(target) - 7:.1f}" class="ax tgt">TARGET {target}</text>')
    for i, s in enumerate(sts):
        c = SIDE_COLORS[i % 2]
        pts = [(sx(x), sy(y)) for x, y in s["worm"]]
        d = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
        out += (f'<polygon points="{pts[0][0]:.1f},{sy(0):.1f} {d} {pts[-1][0]:.1f},{sy(0):.1f}" fill="url(#wg{i})"/>'
                f'<polyline points="{d}" fill="none" stroke="{c}" stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/>')
        for x, y in s["wk_pts"]:
            out += f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="5.5" class="wkd"/>'
        ex, ey = pts[-1]
        out += (f'<circle cx="{ex:.1f}" cy="{ey:.1f}" r="5" fill="{c}"/>'
                f'<text x="{min(ex + 8, W - 40):.1f}" y="{max(ey - 9, 14):.1f}" class="ax end" fill="{c}">{s["runs"]}/{s["wk"]}</text>')
    legend = "".join(f'<span><i style="background:{SIDE_COLORS[i % 2]}"></i>{esc(s["name"])}</span>' for i, s in enumerate(sts))
    return (f'<section class="card"><div class="card-h"><span>Run progression</span><span class="legend">{legend}'
            f'<span><i class="wdot"></i>Wicket</span></span></div>'
            f'<svg viewBox="0 0 {W} {H}" class="chart"><defs>{defs}</defs>{out}</svg></section>')


def manhattan_svg(sts, max_overs):
    W, H, L, B, T, R = 900, 340, 40, 36, 22, 14
    n = max_overs or max(len(s["ov_runs"]) for s in sts)
    n = max(n, max((max(s["ov_runs"]) + 1 for s in sts if s["ov_runs"]), default=0), 5)
    top = max([v for s in sts for v in s["ov_runs"].values()] + [10])
    ymax = math.ceil(top * 1.15 / 5) * 5
    slot = (W - L - R) / n
    bw = slot * (0.78 / len(sts))

    def sy(y): return H - B - y / ymax * (H - B - T)

    out = ""
    for gy in range(0, ymax + 1, 5 if ymax <= 40 else 10):
        out += (f'<line x1="{L}" x2="{W - R}" y1="{sy(gy):.1f}" y2="{sy(gy):.1f}" class="g"/>'
                f'<text x="{L - 8}" y="{sy(gy) + 4:.1f}" class="ax" text-anchor="end">{gy}</text>')
    lab = 1 if n <= 20 else 5
    for i in range(n):
        if (i + 1) % lab == 0 or lab == 1:
            out += f'<text x="{L + slot * (i + .5):.1f}" y="{H - 12}" class="ax" text-anchor="middle">{i + 1}</text>'
        for j, s in enumerate(sts):
            if i not in s["ov_runs"]:
                continue
            v = s["ov_runs"][i]
            x = L + slot * i + slot * 0.11 + bw * j
            h = max(v / ymax * (H - B - T), 2)
            c = SIDE_COLORS[j % 2]
            out += (f'<rect x="{x:.1f}" y="{sy(0) - h:.1f}" width="{bw - 1.5:.1f}" height="{h:.1f}" rx="3" fill="{c}" opacity=".9"/>')
            if v >= 12:
                out += f'<text x="{x + bw / 2 - .7:.1f}" y="{sy(0) - h - 5:.1f}" class="ax val" text-anchor="middle">{v}</text>'
            for k in range(s["ov_wk"].get(i, 0)):
                out += f'<circle cx="{x + bw / 2 - .7:.1f}" cy="{sy(0) - h - 12 - k * 12 - (12 if v >= 12 else 0):.1f}" r="4.5" class="wkd"/>'
    legend = "".join(f'<span><i style="background:{SIDE_COLORS[i % 2]}"></i>{esc(s["name"])}</span>' for i, s in enumerate(sts))
    return (f'<section class="card"><div class="card-h"><span>Runs per over</span><span class="legend">{legend}'
            f'<span><i class="wdot"></i>Wicket</span></span></div><svg viewBox="0 0 {W} {H}" class="chart">{out}</svg></section>')


def live_status(m, max_overs):
    """(headline, sub-line, win-bar html) for the hero while the match is on."""
    if not m:
        return "", "", ""
    cur = esc(m["cur"])
    bar = ""
    if "win" in m:
        cp = max(1, min(99, round(m["win"] * 100)))
        bar = (f'<div class="wp"><div class="wpn"><span>{esc(m["oth"])} <b>{100 - cp}%</b></span>'
               f'<span><b>{cp}%</b> {cur}</span></div><div class="wpb"><i style="flex:{100 - cp}"></i>'
               f'<i class="r" style="flex:{cp}"></i></div></div>')
    if m["chase"]:
        if m["need"] > 0 and m.get("chase_over"):
            head = (f'{esc(m["oth"])} WON BY <b>{m["need"] - 1}</b> RUNS' if m["need"] > 1 else "MATCH TIED")
            sub = ""
        elif m["need"] > 0:
            head = f'{cur} NEED <b class="y">{m["need"]}</b> RUNS'
            if "left" in m:
                head += f' FROM <b class="c">{max(m["left"], 0)}</b> BALLS'
            sub = f'TARGET {m["target"]}' + (f' · RRR {m["rrr"]:.2f}' if m.get("rrr") else "")
        else:
            head, sub = f"{cur} WON", ""
    else:
        head = "1ST INNINGS"
        sub = ""
        bowled = overs_to_balls(m["ovs"])
        if max_overs and m["wk"] < 10 and 0 < bowled < max_overs * 6:
            proj = round(m["runs"] + m["crr"] * (max_overs * 6 - bowled) / 6)
            sub = f'PROJECTED {proj} AT CURRENT RATE'
    return head, sub, bar


def crease_html(m):
    if not m or not m.get("batters"):
        return ""
    cells = []
    for b in m["batters"]:
        sr = f'{b["r"] / b["b"] * 100:.1f}' if b["b"] else "0.0"
        strike = ' <span class="bt-ic">🏏</span>' if b["key"] == m.get("striker") else ""
        cells.append(f'<div class="cr"><div class="cr-l">BATTING</div>{avatar(b["key"], b["name"], "av md")}'
                     f'<div><div class="cr-n">{esc(b["name"])}{strike}</div>'
                     f'<div class="cr-v">{b["r"]}<small> ({b["b"]})</small></div>'
                     f'<div class="cr-s">{b["4"]}×4 · {b["6"]}×6 · SR {sr}</div></div></div>')
    bw = m.get("bowler")
    if bw:
        cells.append(f'<div class="cr"><div class="cr-l">BOWLING</div>{avatar(bw["key"], bw["name"], "av md")}'
                     f'<div><div class="cr-n">{esc(bw["name"])}</div><div class="cr-v">{bw["w"]}-{bw["r"]}'
                     f'<small> ({bw["ov"]})</small></div><div class="cr-s">ECO {bw["eco"]:.2f}</div></div></div>')
    over = ""
    if "cur_over" in m:
        total = sum(parse_ball(t)["total"] for t in m["cur_toks"])
        over = (f'<div class="cr ov"><div class="cr-l">OVER {m["cur_over"]}</div><div class="chips">'
                f'{"".join(chip(t) for t in m["cur_toks"]) or "<span class=muted>new over</span>"}</div>'
                f'<div class="cr-s">{total} runs · P\'SHIP {m["ps_runs"]} ({m["ps_balls"]})</div></div>')
    return f'<section class="card crease">{"".join(cells)}{over}</section>'


def hero_html(teams, result, winner_short, live):
    def side(t, i):
        state = ""
        if result and winner_short:
            state = "win" if t["short"] == winner_short else "lose"
        ov = f'<span>{esc(t["ovs"])} OV</span>' if t["ovs"] else ""
        rr = f'<span>RR {t["crr"]:.2f}</span>' if t.get("crr") else ""
        note = f'<span>{esc(t["note"])}</span>' if t.get("note") else ""
        ribbon = '<div class="ribbon">🏆 WINNER</div>' if state == "win" else ""
        return (f'<div class="ht s{i} {state}" style="--sc:{SIDE_COLORS[i]}">{ribbon}{crest(t["short"], t["fkey"], "crest xl")}'
                f'<div class="htx"><div class="hname">{esc(t["name"])}</div>'
                f'<div class="hscore">{t["runs"]}<i>/</i>{t["wk"]}</div><div class="hsub">{ov}{rr}{note}</div></div></div>')

    left = side(teams[0], 0) if teams else ""
    right = side(teams[1], 1) if len(teams) > 1 else '<div class="ht s1 yet"><div class="hname">YET TO BAT</div></div>'
    if result:
        text = expand_teams(result.get("c", ""))
        mm = re.search(r"won by (.+)$", text, re.I)
        if winner_short and mm:
            center = (f'<div class="mid won"><div class="trophy">🏆</div>'
                      f'<div class="vt">{esc(team_name(winner_short))}</div><div class="vx">WON BY {esc(mm[1]).upper()}</div></div>')
        else:
            center = f'<div class="mid won"><div class="trophy">🏆</div><div class="vx">{esc(text).upper()}</div></div>'
    else:
        head, sub, bar = live
        center = (f'<div class="mid">'
                  f'<div class="vx st">{head}</div><div class="vs2">{sub}</div>{bar}</div>')
    return f'<header class="hero {"done" if result else "live"}">{left}{center}{right}</header>'


# Auto-scroll for OBS: /dashboard?scroll  (smooth)   or   /dashboard?pages  (section by section)
DASH_JS = r"""(function(){var KEY='dashInn',v0=null;try{v0=sessionStorage.getItem(KEY);}catch(e){}window.__innSel=v0;
function apply(){var box=document.querySelector('.inn-tabs');if(!box)return;var tabs=box.querySelectorAll('.tab'),v=window.__innSel;
if(v===null||v===undefined||+v>=tabs.length)v=box.dataset.def;
tabs.forEach(function(t){t.classList.toggle('on',t.dataset.i===String(v));});
box.querySelectorAll('.pane').forEach(function(p){p.classList.toggle('show',p.dataset.i===String(v));});}
document.addEventListener('click',function(e){var t=e.target.closest&&e.target.closest('.inn-tabs .tab');if(!t)return;
window.__innSel=t.dataset.i;try{sessionStorage.setItem(KEY,t.dataset.i);}catch(x){}apply();});
function boot(){var app=document.getElementById('app');if(!app)return;apply();new MutationObserver(apply).observe(app,{childList:true});}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',boot);else boot();})();
(function(){var q=new URLSearchParams(location.search),cont=q.has('scroll'),pages=q.has('pages');
if(!cont&&!pages)return;
document.documentElement.classList.add('autoscroll');document.body.classList.add('autoscroll');
var speed=(+q.get('scroll')||60),pause=(+q.get('pause')||5)*1000,hold=(+q.get('pages')||8)*1000;
var pos=0,dir=1,wait=pause,last=performance.now(),idx=0,aF=0,aT=0,aN=1e9,aD=900,holding=hold;
function maxY(){return Math.max(0,document.documentElement.scrollHeight-innerHeight);}
function targets(){var out=[0],h=innerHeight,kids=document.querySelectorAll('.dash > *');
kids.forEach(function(el){if(el.classList.contains('topbar')||el.tagName==='FOOTER')return;
var r=el.getBoundingClientRect(),top=r.top+pageYOffset-10,ht=r.height;if(top<=0)return;out.push(top);
for(var y=top+h*.85;y<top+ht-h*.45;y+=h*.85)out.push(y);});return out;}
function frame(now){var dt=Math.min(now-last,100);last=now;
if(cont){if(wait>0)wait-=dt;else{pos+=dir*(dir>0?speed:speed*8)*dt/1000;var m=maxY();
if(pos>=m){pos=m;dir=-1;wait=pause;}else if(pos<=0){pos=0;dir=1;wait=pause;}}}
else{if(aN<aD){aN+=dt;var k=Math.min(aN/aD,1);k=k<.5?2*k*k:1-Math.pow(-2*k+2,2)/2;pos=aF+(aT-aF)*k;}
else{holding-=dt;if(holding<=0){var t=targets();idx=(idx+1)%t.length;aF=pos;aT=Math.min(t[idx],maxY());aN=0;holding=hold;}}}
scrollTo(0,pos);requestAnimationFrame(frame);}
requestAnimationFrame(frame);})();
"""


def overs_dash_cards(innings, sts):
    cards = []
    for i, (inn, st) in enumerate(zip([x for x in innings.values() if x["tsl"]], sts)):
        items = []
        for o in inn["overs"]:
            toks = str(o.get("rb", "")).split(".")
            wk = o.get("ow", 0)
            items.append(f'''<div class="over"><div class="over-top"><b>Over {o.get("o")}</b><span class="muted">{esc(o.get("s"))}</span></div>
              <div class="chips">{"".join(chip(t, True) for t in toks)}</div>
              <div class="over-meta"><span>{esc(o.get("bowler"))}</span><span class="pill">{o.get("runs", 0)} r{f" · {wk} w" if wk else ""}</span></div></div>''')
        cards.append(f'''<section class="card" style="--sc:{SIDE_COLORS[i % 2]}"><div class="card-h"><span>Over by over · {esc(st["name"])}</span></div>
            <div class="over-grid">{"".join(items)}</div></section>''' if items else "")
    return cards


def innings_tabs_html(sts, cards, overs, default):
    tabs, panes = "", ""
    for i, st in enumerate(sts[:2]):
        on = " on" if i == default else ""
        tabs += (f'<button type="button" class="tab{on}" data-i="{i}" style="--sc:{SIDE_COLORS[i % 2]}">'
                 f'{crest(st["short"], st["fkey"], "crest xs")}<span class="tn">{esc(st["name"])}</span>'
                 f'<span class="ts">{st["runs"]}/{st["wk"]}<small> ({esc(st["ovs"])})</small></span></button>')
        panes += f'<div class="pane{" show" if i == default else ""}" data-i="{i}">{cards[i]}{overs[i] if i < len(overs) else ""}</div>'
    return (f'<section class="inn-tabs" data-def="{default}"><div class="sec-h">Innings</div>'
            f'<div class="tabs">{tabs}</div>{panes}</section>')


def render_body(events, names, teamnames, match_key, heading="", max_overs=None):
    ev, innings, result = build_model(events)
    fill_teams(innings, result, teamnames)
    p = parse_tsl(next((i["tsl"] for i in reversed(list(innings.values())) if i["tsl"]), None))
    title = (f"{team_name(p[0])} {p[1]}/{p[2]} ({p[3]}) · Cricket Live" if p
             else (f"{heading} · Cricket Live" if heading else "Cricket Live"))
    stamp = time.strftime("%H:%M:%S")
    status = ('<span class="st-pill fin">FINAL</span>' if result
              else '<span class="st-pill liv"><span class="pulse"></span>LIVE</span>')
    top = (f'<div class="topbar"><div class="brand"><span>🏏</span>{esc(heading) or "Cricket Live"}</div>{status}'
           f'<div class="tools"><span>match {esc(match_key)} · updated {stamp}</span>'
           f'<a href="/overlay">broadcast view</a>'
           f'<button type="button" onclick="document.fullscreenElement?document.exitFullscreen():document.documentElement.requestFullscreen()">⛶ Fullscreen</button></div></div>')
    if not ev or not any(i["tsl"] for i in innings.values()):
        body = (f'<div class="wait"><div class="wait-t">{esc(heading) or "Match"}</div>'
                f'Waiting for the match to start — this page will update by itself.</div>')
        inner = f'<div hidden id="meta" data-title="{esc(title)}"></div><div class="dash">{top}{body}</div>'
        return inner, result, title

    sts = [innings_stats(i, names) for i in innings.values() if i["tsl"]]
    teams = [dict(short=s["short"], name=s["name"], fkey=s["fkey"], runs=s["runs"], wk=s["wk"], ovs=s["ovs"],
                  crr=s["crr"], note="") for s in sts]
    winner = None
    if result:
        text = result.get("c", "")
        mw = re.match(r"^(\S+) won\b", text)
        winner = mw[1] if mw else None
        mr = re.match(r"^(\S+) won by (\d+) runs", text)
        if mr and teams and mr[1] not in [t["short"] for t in teams]:  # side that batted first isn't in the feed
            last = teams[-1]
            teams.insert(0, dict(short=mr[1], name=team_name(mr[1]), fkey=TEAMS.get(mr[1], {}).get("fkey"),
                                 runs=last["runs"] + int(mr[2]), wk=10, ovs="", crr=0.0, note="(from result)"))
    try:
        m = overlay_model(innings, result, names, max_overs)
    except Exception:
        m = None
    live = live_status(m, max_overs) if not result else None
    mx = max([b["r"] for s in sts for b in s["bat"]] + [1])
    target = (m["target"] if m and m.get("chase") else None)
    cards = []
    for i, s in enumerate(sts[:2]):
        opp = sts[1 - i] if len(sts) == 2 else None
        cards.append(scorecard_html(s, i, opp, mx))
    parts = [hero_html(teams, result, winner, live)]
    if not result:
        parts.append(crease_html(m))
    leaders = match_leaders(sts)
    if leaders:
        parts.append(f'<section class="leaders"><div class="sec-h">Match leaders</div><div class="lgrid">{leaders}</div></section>')
    parts.append(f'<div class="row r7">{worm_svg(sts, max_overs, target)}{facts_html(sts, max_overs)}</div>')
    parts.append(f'<div class="row r7">{manhattan_svg(sts, max_overs)}{commentary_html(ev, names, 40)}</div>')
    parts.append(innings_tabs_html(sts, cards, overs_dash_cards(innings, sts), (len(sts[:2]) - 1) if not result else 0))
    inner = (f'<div hidden id="meta" data-title="{esc(title)}"></div><div class="dash">{top}{"".join(parts)}'
             f'<footer>{esc(heading)} · match {esc(match_key)}</footer></div>')
    return inner, result, title


def shell(inner, title, live_interval=None, static_refresh=None, frag="/fragment",
          css=None, wrap_cls="wrap", head="", pre_script=""):
    meta = f'<meta http-equiv="refresh" content="{static_refresh}">' if static_refresh else ""
    js = asset("live.js").replace("__INTERVAL__", str(int((live_interval or 1) * 1000))).replace("__FRAG__", frag)
    script = f"<script>{pre_script}{js}</script>" if live_interval else (f"<script>{pre_script}</script>" if pre_script else "")
    conn = '<div id="conn">…</div>' if live_interval else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">{meta}{head}'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)}</title><style>{asset("dashboard.css") if css is None else css}</style></head>'
            f'<body><div class="{wrap_cls}" id="app">{inner}</div>{conn}{script}</body></html>')


# --------------------------------------------------------------------------- #
# Broadcast overlay (TV-style lower third) — uses player vectors from cricketvectors
# --------------------------------------------------------------------------- #
PLAYER_IMG = "https://cricketvectors.akamaized.net/players/org/{}.png"
TEAM_IMG = "https://cricketvectors.akamaized.net/teams/org/{}.png"  # assumed URL pattern; falls back to initials
FONT_LINK = ('<link rel="preconnect" href="https://fonts.googleapis.com">'
             '<link href="https://fonts.googleapis.com/css2?family=Oswald:wght@500;700&display=swap" rel="stylesheet">')


TEAM_IMG2 = "https://cricketvectors.akamaized.net/teams/{}.png"  # second guess, tried if the first 404s
FLAG_URL = "https://flagcdn.com/w160/{}.png"
TEAM_LOGOS = {}  # optional manual overrides: {"MIE": "https://.../logo.png"} (key = short code or team name)
COUNTRY_ISO = {
    "afghanistan": "af", "argentina": "ar", "australia": "au", "austria": "at", "bahrain": "bh", "bangladesh": "bd",
    "belgium": "be", "bermuda": "bm", "bhutan": "bt", "botswana": "bw", "brazil": "br", "bulgaria": "bg",
    "canada": "ca", "cayman islands": "ky", "chile": "cl", "china": "cn", "costa rica": "cr", "croatia": "hr",
    "cyprus": "cy", "czech republic": "cz", "denmark": "dk", "england": "gb-eng", "estonia": "ee", "fiji": "fj",
    "finland": "fi", "france": "fr", "gambia": "gm", "germany": "de", "ghana": "gh", "gibraltar": "gi",
    "greece": "gr", "guernsey": "gg", "hong kong": "hk", "hungary": "hu", "india": "in", "indonesia": "id",
    "ireland": "ie", "isle of man": "im", "israel": "il", "italy": "it", "japan": "jp", "jersey": "je",
    "kenya": "ke", "kuwait": "kw", "luxembourg": "lu", "malawi": "mw", "malaysia": "my", "maldives": "mv",
    "malta": "mt", "mexico": "mx", "mozambique": "mz", "myanmar": "mm", "namibia": "na", "nepal": "np",
    "netherlands": "nl", "new zealand": "nz", "nigeria": "ng", "norway": "no", "oman": "om", "pakistan": "pk",
    "panama": "pa", "papua new guinea": "pg", "peru": "pe", "philippines": "ph", "portugal": "pt", "qatar": "qa",
    "romania": "ro", "rwanda": "rw", "samoa": "ws", "saudi arabia": "sa", "scotland": "gb-sct", "serbia": "rs",
    "sierra leone": "sl", "singapore": "sg", "south africa": "za", "spain": "es", "sri lanka": "lk",
    "sweden": "se", "tanzania": "tz", "thailand": "th", "turkey": "tr", "uae": "ae", "uganda": "ug",
    "united arab emirates": "ae", "united states": "us", "usa": "us", "vanuatu": "vu", "wales": "gb-wls",
    "zimbabwe": "zw",
}
_COUNTRY_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, COUNTRY_ISO), key=len, reverse=True)) + r")\b", re.I)
ONERR = ("var a=(this.dataset.alt||'').split('|').filter(Boolean);"
         "if(a.length){this.dataset.alt=a.slice(1).join('|');this.src=a[0]}else{this.remove()}")


def country_iso(name):
    m = _COUNTRY_RE.search(name or "")
    return COUNTRY_ISO[m[1].lower()] if m else None


def team_chain(short, fkey, name=None):
    """Image URLs to try in order: manual override, national flag, then guessed crickapi logo URLs."""
    name = name or TEAMS.get(short, {}).get("name", short)
    chain = [u for k in (short, name) for u in [TEAM_LOGOS.get(k)] if u]
    iso = country_iso(name)
    if iso:
        chain.append(FLAG_URL.format(iso))
    if fkey:
        chain += [TEAM_IMG.format(fkey), TEAM_IMG2.format(fkey)]
    return chain


def ov_flag(chain, cls):
    if not chain:
        return ""
    return (f'<img class="{cls}" src="{esc(chain[0])}" data-alt="{esc("|".join(chain[1:]))}" alt="" '
            f'onerror="{ONERR}">')


def infer_overs(f):
    t = str(f.get("fo", "")).lower()
    for needle, n in (("t10", 10), ("t20", 20), ("one day", 50), ("odi", 50)):
        if needle in t:
            return n
    return None


def overs_from_sv3(sv):
    """Real overs per side from getSV3, e.g. {"C": "18 Overs per side match"} or pr.ps[0].ov = "18 Overs"."""
    if not isinstance(sv, dict):
        return None
    cands = [sv.get("C")]
    ps = (sv.get("pr") or {}).get("ps")
    if isinstance(ps, list):
        cands += [x.get("ov") for x in ps if isinstance(x, dict)]
    for t in cands:
        mm = re.search(r"(\d+)\s*overs?\b", str(t or ""), re.I)
        if mm and 1 <= int(mm[1]) <= 100:
            return int(mm[1])
    return None


def overs_to_balls(o):
    whole, _, b = str(o).partition(".")
    try:
        return int(whole) * 6 + int(b or 0)
    except ValueError:
        return 0


def parse_ball(tok):
    """Best-effort reading of a ball token ('0','1','4','6','W', wides/no-balls/byes are guesses)."""
    t = str(tok).strip()
    u = t.upper()
    nums = re.findall(r"\d+", t)
    n = int(nums[0]) if nums else 0
    z = dict(total=0, bat=0, bowl=0, legal=False, faced=False, wkt=False, four=False, six=False, label="BALL")
    if "WD" in u or "WIDE" in u:
        z.update(total=max(n, 1), bowl=max(n, 1), label="WIDE")
    elif "NB" in u:
        z.update(total=1 + n, bowl=1 + n, bat=n, faced=True, label="NO BALL")
    elif "W" in u:
        z.update(total=n, bat=n, bowl=n, legal=True, faced=True, wkt=True, label="WICKET")
    elif u.endswith("B") or "BYE" in u:
        z.update(total=n, legal=True, faced=True, label="BYE")
    else:
        z.update(total=n, bat=n, bowl=n, legal=True, faced=True, four=(n == 4), six=(n == 6),
                 label=("FOUR" if n == 4 else "SIX" if n == 6 else
                        "DOT BALL" if n == 0 else
                        "1 RUN" if n == 1 else
                        f"{n} RUNS"))
    return z


def short_name(n):
    parts = str(n or "").split()
    return f"{parts[0][0]} {' '.join(parts[1:])}" if len(parts) > 1 else (parts[0] if parts else "")


def chase_win_prob(need, left, wk):
    """Rough estimate only (not from the API): logistic on required rate vs. what the wickets in hand allow."""
    if need <= 0:
        return 1.0
    if left <= 0 or wk >= 10:
        return 0.0
    rrr = need / (left / 6)
    cap = 0.6 + 6.2 * math.sqrt((10 - wk) / 10)
    return 1 / (1 + math.exp(-1.3 * (cap - rrr)))


def overlay_model(innings, result, names, max_overs):
    if not innings:
        return None
    keys = list(innings)
    cur = innings[keys[-1]]
    cp = parse_tsl(cur["tsl"])
    if not cp:
        return None
    pp = parse_tsl(innings[keys[-2]]["tsl"]) if len(keys) > 1 else None
    runs, wk, ovs = cp[1], cp[2], cp[3]
    bowled = overs_to_balls(ovs)
    m = {"cur": cp[0], "runs": runs, "wk": wk, "ovs": ovs, "result": result,
         "crr": runs / (bowled / 6) if bowled else 0.0,
         "oth": None, "oth_runs": None, "oth_wk": None, "oth_ovs": "", "chase": False}
    if pp:
        m.update(oth=pp[0], oth_runs=pp[1], oth_wk=pp[2], oth_ovs=pp[3])
    elif result:
        mm = re.match(r"^(\S+) won by (\d+) runs", result.get("c", ""))
        if mm and mm[1] != cp[0]:
            m.update(oth=mm[1], oth_runs=runs + int(mm[2]), oth_wk=10)
    if m["oth_runs"] is not None:
        m["chase"] = True
        m["target"] = m["oth_runs"] + 1
        m["need"] = m["target"] - runs
        if max_overs:
            m["left"] = max_overs * 6 - bowled
            if not result and m["left"] > 0 and m["need"] > 0:
                m["rrr"] = m["need"] / (m["left"] / 6)
            if not result and m["left"] > 0 and wk < 10:
                m["win"] = chase_win_prob(m["need"], m["left"], wk)
        m["chase_over"] = bool(wk >= 10 or (max_overs and m["left"] <= 0))

    balls = cur["balls"]
    dismissed = {w.get("player_fkey") for w in cur["wkts"]}
    bat = {}
    for b in balls:
        pb = parse_ball(b.get("b"))
        s = bat.setdefault(b.get("pf"), {"r": 0, "b": 0, "4": 0, "6": 0})
        s["r"] += pb["bat"]
        s["b"] += 1 if pb["faced"] else 0
        s["4"] += 1 if pb["four"] else 0
        s["6"] += 1 if pb["six"] else 0
    crease, after = [], 0
    if cur["overs"]:
        last_sum = cur["overs"][-1]
        crease = [k for k in (last_sum.get("pf1"), last_sum.get("pf2")) if k and k not in dismissed]
        after = last_sum.get("id", 0)
    for b in balls:
        k = b.get("pf")
        if b.get("id", 0) > after and k and k not in dismissed and k not in crease:
            crease.append(k)
    crease = crease[-2:]
    last = balls[-1] if balls else None
    m["ball_id"] = last.get("id") if last else ""
    m["striker"] = last.get("pf") if last else None
    m["batters"] = [dict(key=k, name=names.get(k, k), **bat.get(k, {"r": 0, "b": 0, "4": 0, "6": 0})) for k in crease]

    last_w = max((i for i, b in enumerate(balls) if parse_ball(b.get("b"))["wkt"]), default=-1)
    ps = balls[last_w + 1:]
    m["ps_runs"] = sum(parse_ball(b.get("b"))["total"] for b in ps)
    m["ps_balls"] = sum(1 for b in ps if parse_ball(b.get("b"))["legal"])
    if cur["wkts"]:
        w = cur["wkts"][-1]
        m["last_wkt"] = f"{short_name(w.get('player_fullname') or w.get('player'))} {w.get('r', '')}({w.get('b', '')})"
        m["wicket_desc"] = str(w.get("wicketDesc") or w.get("dismissal") or w.get("how_out") or "")
    else:
        m["wicket_desc"] = ""

    if last:
        bk = last.get("bf")
        w_, r_, bl_, base = 0, 0, 0, 0
        mine = [o for o in cur["overs"] if o.get("bf") == bk and o.get("bd")]
        if mine:
            mm = re.match(r"(\d+)-(\d+)\(([\d.]+)\)", mine[-1]["bd"])
            if mm:
                w_, r_, bl_, base = int(mm[1]), int(mm[2]), overs_to_balls(mm[3]), mine[-1].get("id", 0)
        for b in balls:
            if b.get("bf") == bk and b.get("id", 0) > base:
                pb = parse_ball(b.get("b"))
                r_ += pb["bowl"]
                w_ += 1 if pb["wkt"] else 0
                bl_ += 1 if pb["legal"] else 0
        m["bowler"] = dict(key=bk, name=names.get(bk, bk), w=w_, r=r_, ov=f"{bl_ // 6}.{bl_ % 6}",
                           eco=(r_ / (bl_ / 6)) if bl_ else 0.0)
        m["label"] = parse_ball(last.get("b"))["label"]
        if parse_ball(last.get("b"))["wkt"] and "lbw" in m.get("wicket_desc", "").lower():
            m["label"] = "LBW"
        m["event_kind"] = (
            "four" if m["label"] == "FOUR" else
            "six" if m["label"] == "SIX" else
            "wicket" if m["label"] in ("WICKET", "LBW") else
            ""
        )
        st = last.get("pf")
        mu = [parse_ball(b.get("b")) for b in balls if b.get("pf") == st and b.get("bf") == bk]
        m["h2h"] = dict(runs=sum(x["bat"] for x in mu), balls=sum(1 for x in mu if x["faced"]),
                        dots=sum(1 for x in mu if x["legal"] and x["total"] == 0),
                        fours=sum(1 for x in mu if x["four"]), sixes=sum(1 for x in mu if x["six"]),
                        outs=sum(1 for x in mu if x["wkt"]))

        def toks(on):
            return [str(b.get("b")) for b in balls if b.get("on") == on]
        last_on = last.get("on", 0)
        if sum(parse_ball(t)["legal"] for t in toks(last_on)) >= 6:
            cur_on, cur_t, prev_on = last_on + 1, [], last_on
        else:
            cur_on, cur_t, prev_on = last_on, toks(last_on), last_on - 1
        m.update(cur_over=cur_on + 1, cur_toks=cur_t, prev_over=prev_on + 1,
                 prev_toks=toks(prev_on) if prev_on >= 0 else [])
    fow = []
    for w in cur["wkts"]:
        p = parse_tsl(w.get("tsl"))
        fow.append(f"{w.get('wn', '')}-{p[1] if p else ''} {short_name(w.get('player_fullname') or w.get('player'))}")
    tick = ("FOW: " + "  ●  ".join(fow)) if fow else ""
    if last and last.get("c1"):
        tick = (tick + "  ●  " if tick else "") + f"LAST BALL {last.get('o')}: {last['c1']}"
    m["ticker"] = tick
    return m


def ov_chips(tokens, pad=6):
    out, legal = [], 0
    for t in tokens:
        pb = parse_ball(t)
        legal += 1 if pb["legal"] else 0
        cls = "wk" if pb["wkt"] else "four" if pb["four"] else "six" if pb["six"] else "ex" if not pb["legal"] else ""
        out.append(f'<i class="oc {cls}">{esc(t)}</i>')
    out += ['<i class="oc empty"></i>'] * max(0, pad - legal)
    return "".join(out)


def ov_img(key, cls="pimg"):
    return (f'<img class="{cls}" src="{PLAYER_IMG.format(esc(key))}" alt="" '
            f'onerror="this.style.visibility=\'hidden\'">') if key else ""


def ov_badge(short, fkey):
    chain = team_chain(short, fkey)
    return (f'<div class="badge" style="--tc:{team_color(short)}"><span>{esc(short)}</span>'
            f'{ov_flag(chain, "bimg")}</div>')


def opposition_team(innings, teamnames, heading, cur_short):
    """Name + feed key of the side that is bowling in the innings being shown."""
    cur = innings[list(innings)[-1]]
    fk = next((b.get("bowl_tfkey") for b in reversed(cur["balls"]) if b.get("bowl_tfkey")), None)
    name = teamnames.get(fk, "") if fk else ""
    if not name and " vs " in (heading or ""):  # fall back to the match title: pick the side that isn't batting
        cur_name = TEAMS.get(cur_short, {}).get("name", cur_short).lower()
        for part in (x.strip() for x in heading.split(" vs ", 1)):
            if part.lower() != cur_name and abbr(part) != abbr(cur_name) and abbr(part) != cur_short:
                name = part
    return name, fk


def render_overlay(events, names, teamnames, match_key, heading="", max_overs=None, info=None):
    ev, innings, result = build_model(events)
    fill_teams(innings, result, teamnames)
    heading = heading or f"Match {match_key}"
    brk = innings_break_model(innings, result, names, max_overs, teamnames)
    if brk:
        return render_break(brk, heading, max_overs)
    m = overlay_model(innings, result, names, max_overs)
    if not m:
        return render_waiting(heading, match_key, info, max_overs)
    title = f"{m['cur']} {m['runs']}-{m['wk']} ({m['ovs']}) · Cricket Live"
    cur_fk = TEAMS.get(m["cur"], {}).get("fkey")
    oth_fk = TEAMS.get(m["oth"], {}).get("fkey") if m["oth"] else None
    cur_flag = ov_flag(team_chain(m["cur"], cur_fk), "nflag")
    oth_flag = ov_flag(team_chain(m["oth"], oth_fk), "nflag") if m["oth"] else ""

    rates = f"CRR: {m['crr']:.2f}"
    if m.get("rrr"):
        rates += f'<span class="gap"></span>RRR: {m["rrr"]:.2f}'
    # projected score if the current run rate continues to the end of the innings
    bowled_now = overs_to_balls(m["ovs"])
    if (max_overs and not result and m["wk"] < 10 and 0 < bowled_now < max_overs * 6
            and not m["chase"]):
        proj = round(m["runs"] + m["crr"] * (max_overs * 6 - bowled_now) / 6)
        rates += f'<span class="gap"></span>PROJ: <b class="y">{proj}</b>'
    if result:
        need = f'<b class="res">{esc(expand_teams(result.get("c", "")))}</b>'
    elif m["chase"] and m["need"] > 0 and m.get("chase_over"):
        # all overs bowled / all out but the result hasn't reached the feed yet
        need = (f'<b class="res">{esc(m["oth"])} WON BY {m["need"] - 1} RUNS</b>' if m["need"] > 1
                else '<b class="res">MATCH TIED</b>')
    elif m["chase"] and m["need"] > 0:
        need = f'{esc(m["cur"])} NEED <b class="y">{m["need"]}</b> RUNS'
        if "left" in m:
            need += f' IN <b class="c">{max(m["left"], 0)}</b> BALLS'
    elif m["chase"]:
        need = f'{esc(m["cur"])} WON'
    else:
        need = "1ST INNINGS"

    win = ""
    if "win" in m:
        cp = max(1, min(99, round(m["win"] * 100)))
        op = 100 - cp
        win = (f'<div class="win" title="Estimate from required rate and wickets in hand — not an official figure">'
               f'<div class="wnames"><span>{esc(m["oth"])} <b>{op}%</b></span><span><b>{cp}%</b> {esc(m["cur"])}</span></div>'
               f'<div class="wbar"><i class="wl" style="flex:{max(op, 1)} 1 0%"></i>'
               f'<i class="wr" style="flex:{max(cp, 1)} 1 0%"></i></div></div>')

    def bat_card(b):
        if not b:
            return ('<div class="pc"><div class="ph">BATSMAN</div>'
                    '<div class="pb empty"><span class="muted-dash">—</span></div>'
                    '<div class="ps2"><span></span><span></span><span></span></div></div>')
        sr = f"{b['r'] / b['b'] * 100:.2f}" if b["b"] else "0.00"
        bat_icon = '<span class="bat">🏏</span>' if b["key"] == m["striker"] else ""
        return (f'<div class="pc"><div class="ph">BATSMAN</div><div class="pb">{ov_img(b["key"])}'
                f'<div class="pt"><div class="pn">{esc(short_name(b["name"]))}</div>'
                f'<div class="pr">{b["r"]} <small>({b["b"]})</small></div></div>{bat_icon}</div>'
                f'<div class="ps2"><span>4s:{b["4"]}</span><span>6s:{b["6"]}</span><span>SR:{sr}</span></div></div>')

    bs = m["batters"] + [None] * (2 - len(m["batters"]))
    bw = m.get("bowler")
    bowl_card = ('<div class="pc"><div class="ph">BOWLER</div><div class="pb empty"><span class="muted-dash">—</span></div>'
                     '<div class="ps2"><span></span></div></div>' if not bw else
                 f'<div class="pc"><div class="ph">BOWLER</div><div class="pb">{ov_img(bw["key"])}'
                 f'<div class="pt"><div class="pn">{esc(short_name(bw["name"]))}</div>'
                 f'<div class="pr">{bw["w"]}-{bw["r"]} <small>({bw["ov"]})</small></div></div></div>'
                 f'<div class="ps2 center"><span class="ball">●</span><span>ECON:{bw["eco"]:.2f}</span></div></div>')

    striker = next((b for b in m["batters"] if b["key"] == m["striker"]), None)
    h = m.get("h2h")
    if h and h["balls"]:
        extra = "".join(f" · {v} {k}" for k, v in (("4s", h["fours"]), ("6s", h["sixes"]), ("out", h["outs"])) if v)
        h2h = f'<b>{h["runs"]}</b> ({h["balls"]}) · {h["dots"]} dots{extra}'
    else:
        h2h = "first meeting"
    vs = (f'<div class="vs">{ov_img(bw["key"] if bw else None, "vimg")}'
          f'<div class="vsc"><div class="vsb">VS</div><div class="h2h">{h2h}</div></div>'
          f'{ov_img(striker["key"] if striker else None, "vimg")}</div>')
    prev_total = sum(parse_ball(t)["total"] for t in m.get("prev_toks", []))
    cur_total = sum(parse_ball(t)["total"] for t in m.get("cur_toks", []))
    over_strip = ""
    if "cur_over" in m:
        prev_part = (f'OVER {m["prev_over"]}: {ov_chips(m["prev_toks"])}<em>= {prev_total}</em>'
                     if m["prev_toks"] else "")
        over_strip = (f'<div class="ov">{prev_part}OVER {m["cur_over"]}: {ov_chips(m["cur_toks"])}'
                      f'<em>= {cur_total}</em></div>')
    side_info = (f'TARGET <b>{m["target"]}</b>' + (f' &nbsp;·&nbsp; {max_overs} OV' if max_overs else "")
                 if m["chase"] else "1ST INNINGS")
    lw = f'LAST WICKET: {esc(m["last_wkt"])}' if m.get("last_wkt") else "LAST WICKET: N/A"
    tick = esc(m["ticker"])
    oth_score = (f'{m["oth_runs"]}-{m["oth_wk"]}' + (f' <small>({esc(m["oth_ovs"])})</small>' if m["oth_ovs"] else "")
                 if m["oth_runs"] is not None else "")
    oth_label = m["oth"] or ""
    oth_badge = ov_badge(m["oth"], oth_fk) if m["oth"] else ""
    if not m["oth"]:
        # 1st innings: the other side hasn't batted, so there's no score — still show who it is (flag + "yet to bat")
        yn, yfk = opposition_team(innings, teamnames, heading, m["cur"])
        if yn:
            ab = abbr(yn)
            oth_label = ab
            oth_flag = ov_flag(team_chain(ab, yfk, yn), "nflag")
            oth_badge = big_badge(yn, yfk, ab)
            oth_score = '<span class="yet">YET TO BAT</span>'
    inner = f"""<div hidden id="meta" data-title="{esc(title)}"></div>
<div class="stage">
  <div class="top">
    <div class="tm">{ov_badge(m["cur"], cur_fk)}<div><div class="tn">{cur_flag}{esc(m["cur"])}</div>
      <div class="ts">{m["runs"]}-{m["wk"]} <small>({esc(m["ovs"])})</small></div></div></div>
    <div class="ballbox" data-event-kind="{esc(m.get("event_kind", ""))}">
      <span class="lbl{" lbl-s" if len(m.get("label", "BALL")) > 7 else ""} l-{esc(m.get("label", "BALL")).replace(" ", "")}"
            data-ball-id="{esc(m.get("ball_id", ""))}" data-event-kind="{esc(m.get("event_kind", ""))}">{esc(m.get("label", "BALL"))}</span>
      <div class="event-fx fx-four" aria-hidden="true"><i class="fx-ball"></i><i class="boundary-ring"></i><b>BOUNDARY!</b></div>
      <div class="event-fx fx-six" aria-hidden="true"><i class="fx-ball"></i><i class="six-rays"></i><b>MAXIMUM!</b></div>
      <div class="event-fx fx-wicket" aria-hidden="true"><i class="fx-ball"></i><i class="stumps"><u></u><u></u><u></u><em></em><em></em></i><b>OUT!</b></div>
    </div>
    <div class="tm r"><div><div class="tn">{esc(oth_label)}{oth_flag}</div><div class="ts">{oth_score}</div></div>
      {oth_badge}</div>
  </div>
  <div class="rates"><div class="rr">{rates}</div><div class="need">{need}</div></div>
  <div class="overs">{over_strip}<div class="brand">{esc(heading)}</div></div>
  <div class="mid">
    <div class="cl"><div class="cell info"><span>{esc(heading)}</span></div>{win or '<div class="cell win-empty"></div>'}</div>
    <div class="cc"><div class="cell vsbox">{vs}</div><div class="cell lw"><span>{lw}</span></div></div>
    <div class="cr"><div class="cell info r"><span>{side_info}</span></div><div class="cell psh"><span>P'SHIP: {m["ps_runs"]} <small>({m["ps_balls"]})</small></span></div></div>
  </div>
  <div class="players">{bat_card(bs[0])}{bat_card(bs[1])}{bowl_card}<div class="cam"><span>FACECAM</span></div></div>
  <div class="ticker"><div class="tk"><span>{tick}</span></div></div>
</div>"""
    return inner, title


# --------------------------------------------------------------------------- #
# Innings-break + pre-match screens  (added by apply_break_ui.py)
# --------------------------------------------------------------------------- #
def abbr(name):
    words = re.findall(r"[A-Za-z0-9]+", name or "")
    if len(words) >= 2:
        return "".join(w[0] for w in words)[:3].upper()
    return words[0][:3].upper() if words else "TEAM"


def fixture_info(f, lk, heading="", overs=None):
    """Everything the pre-match screen needs, from a fixture row + the name lookup."""
    info = dict(t1="", t2="", f1=None, f2=None, series="", venue="", start=None, fmt="", overs=overs)
    if f:
        a, b = fx_names(f, lk)
        info.update(t1=a, t2=b, f1=f.get("t1f"), f2=f.get("t2f"),
                    series=lk.get("s", {}).get(f.get("sf"), ""), venue=lk.get("v", {}).get(f.get("vf"), ""),
                    start=f.get("t"), fmt=str(f.get("fo", "")))
    elif " vs " in (heading or ""):
        a, b = heading.split(" vs ", 1)
        info.update(t1=a.strip(), t2=b.strip())
    return info


def big_badge(name, fkey, short=None):
    short = short or abbr(name)
    chain = team_chain(short, fkey, name)
    return (f'<div class="badge" style="--tc:{hash_color(name or short)}"><span>{esc(short)}</span>'
            f'{ov_flag(chain, "bimg")}</div>')


def break_stats(inn, names):
    balls = inn["balls"]
    dismissed = {w.get("player_fkey") for w in inn["wkts"]}
    bat, legal, dots, fours, sixes = {}, 0, 0, 0, 0
    for b in balls:
        pb = parse_ball(b.get("b"))
        s = bat.setdefault(b.get("pf"), {"r": 0, "b": 0})
        s["r"] += pb["bat"]
        s["b"] += 1 if pb["faced"] else 0
        legal += 1 if pb["legal"] else 0
        dots += 1 if pb["legal"] and pb["total"] == 0 else 0
        fours += 1 if pb["four"] else 0
        sixes += 1 if pb["six"] else 0
    top_bat = [dict(key=k, name=names.get(k, k), notout=k not in dismissed, **v)
               for k, v in sorted(((k, v) for k, v in bat.items() if k),
                                  key=lambda kv: (-kv[1]["r"], kv[1]["b"]))[:3]]
    wk_ev = {}
    for w in inn["wkts"]:
        if w.get("bf") and "run out" not in str(w.get("wicketDesc", "")).lower():
            wk_ev[w["bf"]] = wk_ev.get(w["bf"], 0) + 1
    bowl = {}
    for bk in {b.get("bf") for b in balls if b.get("bf")}:
        w_, r_, bl_, base = 0, 0, 0, 0
        mine = [o for o in inn["overs"] if o.get("bf") == bk and o.get("bd")]
        if mine:
            mm = re.match(r"(\d+)-(\d+)\(([\d.]+)\)", mine[-1]["bd"])
            if mm:
                w_, r_, bl_, base = int(mm[1]), int(mm[2]), overs_to_balls(mm[3]), mine[-1].get("id", 0)
        for b in balls:
            if b.get("bf") == bk and b.get("id", 0) > base:
                pb = parse_ball(b.get("b"))
                r_ += pb["bowl"]
                bl_ += 1 if pb["legal"] else 0
                w_ += 1 if pb["wkt"] else 0
        bowl[bk] = dict(key=bk, name=names.get(bk, bk), w=wk_ev.get(bk, 0) if inn["wkts"] else w_,
                        r=r_, ov=f"{bl_ // 6}.{bl_ % 6}", eco=(r_ / (bl_ / 6)) if bl_ else 0.0)
    top_bowl = sorted(bowl.values(), key=lambda x: (-x["w"], x["r"]))[:3]
    return dict(top_bat=top_bat, top_bowl=top_bowl, fours=fours, sixes=sixes,
                dot_pct=round(dots / legal * 100) if legal else 0)


def innings_break_model(innings, result, names, max_overs, teamnames):
    """Returns a dict when the first innings is over and the second hasn't bowled a ball yet."""
    if result or not innings or len(innings) > 2:
        return None
    keys = list(innings)
    if len(keys) == 1 and keys[0] not in (0, "0"):
        return None  # feed only holds a later innings -> don't guess
    fin = innings[keys[0]]
    if len(keys) == 2 and innings[keys[1]]["balls"]:
        return None
    p = parse_tsl(fin["tsl"])
    if not p or not fin["balls"]:
        return None
    short, runs, wk, ovs = p
    over = wk >= 10 or (max_overs and overs_to_balls(ovs) >= max_overs * 6)
    if not over:
        return None
    last_id = max(e.get("id", 0) for e in fin["balls"] + fin["wkts"] + fin["overs"])
    if time.time() * 1000 - last_id < 20000:  # let the final-ball animation play first
        return None
    cfk = fin["balls"][-1].get("bowl_tfkey")
    bowled = overs_to_balls(ovs)
    return dict(short=short, name=TEAMS.get(short, {}).get("name", short), fkey=TEAMS.get(short, {}).get("fkey"),
                runs=runs, wk=wk, ovs=ovs, crr=runs / (bowled / 6) if bowled else 0.0, target=runs + 1,
                chase_name=teamnames.get(cfk, ""), chase_fkey=cfk, **break_stats(fin, names))


def render_break(b, heading, max_overs=None):
    ch = abbr(b["chase_name"]) if b["chase_name"] else "TEAM"
    title = f"Innings break · {b['short']} {b['runs']}-{b['wk']} ({b['ovs']})"
    need = f'{esc(ch)} NEED <b class="y">{b["target"]}</b> RUNS'
    strip = f'TARGET <b>{b["target"]}</b>'
    if max_overs:
        need += f' IN <b class="c">{max_overs * 6}</b> BALLS'
        strip += f' · {max_overs} OVERS · REQUIRED RATE <b>{b["target"] / max_overs:.2f}</b>'
    fin_flag = ov_flag(team_chain(b["short"], b["fkey"], b["name"]), "nflag")
    ch_flag = ov_flag(team_chain(ch, b["chase_fkey"], b["chase_name"]), "nflag") if b["chase_name"] else ""

    bat_rows = "".join(
        f'<div class="bk-row">{ov_img(x["key"], "bkimg")}<div class="bk-n">{esc(short_name(x["name"]))}{"*" if x["notout"] else ""}'
        f'<small>SR {x["r"] / x["b"] * 100 if x["b"] else 0:.1f}</small></div>'
        f'<div class="bk-v">{x["r"]}<small> ({x["b"]})</small></div></div>' for x in b["top_bat"])
    bowl_rows = "".join(
        f'<div class="bk-row">{ov_img(x["key"], "bkimg")}<div class="bk-n">{esc(short_name(x["name"]))}'
        f'<small>ECON {x["eco"]:.2f}</small></div><div class="bk-v">{x["w"]}-{x["r"]}<small> ({x["ov"]})</small></div></div>'
        for x in b["top_bowl"])
    kv = "".join(f"<div><span>{k}</span><b>{v}</b></div>" for k, v in (
        ("RUN RATE", f'{b["crr"]:.2f}'), ("WICKETS", b["wk"]), ("OVERS", b["ovs"]),
        ("FOURS", b["fours"]), ("SIXES", b["sixes"]), ("DOT BALLS", f'{b["dot_pct"]}%')))
    tick = esc(f'INNINGS BREAK  ●  {b["name"]} {b["runs"]}-{b["wk"]} ({b["ovs"]})  ●  {ch} NEED {b["target"]} TO WIN  ●  '
               f'SECOND INNINGS BEGINS SHORTLY  ●  LIVE UPDATES RESUME WITH THE FIRST BALL')
    inner = f"""<div hidden id="meta" data-title="{esc(title)}"></div>
<div class="stage bk">
  <div class="top">
    <div class="tm">{big_badge(b["name"], b["fkey"], b["short"])}<div><div class="tn">{fin_flag}{esc(b["short"])}</div>
      <div class="ts">{b["runs"]}-{b["wk"]} <small>({esc(b["ovs"])})</small></div></div></div>
    <div class="ballbox bk-box"><span class="bk-t1">INNINGS</span><span class="bk-t2">BREAK</span></div>
    <div class="tm r"><div><div class="tn">{esc(ch)}{ch_flag}</div><div class="ts bk-tg">TARGET {b["target"]}</div></div>
      {big_badge(b["chase_name"], b["chase_fkey"], ch) if b["chase_name"] else ""}</div>
  </div>
  <div class="rates"><div class="rr">RUN RATE: {b["crr"]:.2f}</div><div class="need">{need}</div></div>
  <div class="overs"><div class="bk-strip">{strip}</div><div class="brand">{esc(heading)}</div></div>
  <div class="bk-grid">
    <div class="bk-card"><div class="ph">TOP SCORERS</div><div class="bk-rows">{bat_rows}</div></div>
    <div class="bk-card"><div class="ph">BEST BOWLERS</div><div class="bk-rows">{bowl_rows}</div></div>
    <div class="bk-card"><div class="ph">INNINGS SUMMARY</div><div class="bk-kv">{kv}</div></div>
  </div>
  <div class="ticker"><div class="tk"><span>{tick}</span></div></div>
</div>"""
    return inner, title


def render_waiting(heading, match_key, info, max_overs=None):
    info = info or {}
    t1, t2 = info.get("t1") or "", info.get("t2") or ""
    if not (t1 and t2) and " vs " in (heading or ""):
        a, b = heading.split(" vs ", 1)
        t1, t2 = t1 or a.strip(), t2 or b.strip()
    t1, t2 = t1 or "TEAM 1", t2 or "TEAM 2"
    series, venue, fmt = info.get("series") or "", info.get("venue") or "", info.get("fmt") or ""
    ov = info.get("overs") or max_overs
    start = info.get("start")
    cd = (f'<div class="wt-cd" data-start="{esc(start)}">--:--:--</div><div class="wt-sub" data-ts="{esc(start)}"></div>'
          if start else '<div class="wt-cd">STARTING SOON</div>')
    title = f"{t1} vs {t2} · starting soon"
    fmt_txt = (fmt.upper() or "LIMITED OVERS") + (f" · {ov} OVERS" if ov else "")
    tick = esc(f'WELCOME  ●  {t1} VS {t2}  ●  {series}  ●  SCORES, OVER-BY-OVER AND PLAYER STATS GO LIVE WITH THE FIRST BALL  ●  '
               f'STAY TUNED' if series else
               f'WELCOME  ●  {t1} VS {t2}  ●  SCORES, OVER-BY-OVER AND PLAYER STATS GO LIVE WITH THE FIRST BALL  ●  STAY TUNED')
    inner = f"""<div hidden id="meta" data-title="{esc(title)}"></div>
<div class="stage wt">
  <div class="wt-top"><span class="wt-pill"><i></i>MATCH STARTING SOON</span>
    <span class="wt-series">{esc(series or heading)}</span><span class="wt-fmt">{esc(fmt or "CRICKET")}</span></div>
  <div class="wt-main">
    <div class="wt-team">{big_badge(t1, info.get("f1"))}<div class="wt-name">{esc(t1)}</div></div>
    <div class="wt-mid"><div class="wt-vs">VS</div>{cd}</div>
    <div class="wt-team">{big_badge(t2, info.get("f2"))}<div class="wt-name">{esc(t2)}</div></div>
  </div>
  <div class="wt-cards">
    <div class="wt-card"><div class="ph">VENUE</div><div class="wt-v">{esc(venue or "TO BE ANNOUNCED")}</div></div>
    <div class="wt-card"><div class="ph">FORMAT</div><div class="wt-v">{esc(fmt_txt)}</div></div>
    <div class="wt-card"><div class="ph">TOSS</div><div class="wt-v wt-toss">UPDATE WILL APPEAR HERE AUTOMATICALLY</div></div>
  </div>
  <div class="ticker"><div class="tk"><span>{tick}</span></div></div>
</div>"""
    return inner, title


# --------------------------------------------------------------------------- #
# Live state + local web server
# --------------------------------------------------------------------------- #
class State:
    def __init__(self, args, key, heading, overs=None):
        self.args, self.key, self.heading, self.overs = args, key, heading, overs
        self.events, self.names, self.teams = {}, {}, {}
        self.asked_players, self.asked_teams = set(), set()
        self.inner = '<div class="wait">Loading…</div>'
        self.title = "Cricket Live"
        self.ov_inner, self.ov_title = '<div class="stage"><div class="waiting">Loading…</div></div>', "Cricket Live"
        self.finished = False
        self.lock = threading.Lock()
        self._ov_t, self._ov_warned = 0, False

    def refresh_overs(self):
        """Overs per side straight from the match feed, so 18-over / reduced matches are right.
        An explicit --overs always wins. Re-checked every 60s in case the match gets shortened."""
        if self.args.overs or self.args.feed_file or time.time() - self._ov_t < 60:
            return
        self._ov_t = time.time()
        try:
            n = overs_from_sv3(http(SV3_URL.format(key=self.key)))
        except Exception as exc:
            if not self._ov_warned:
                print(f"[warn] could not read overs from getSV3: {exc}", file=sys.stderr)
                self._ov_warned = True
            return
        if n and n != self.overs:
            print(f"  match is {n} overs per side", flush=True)
            self.overs = n

    def update(self):
        a = self.args
        if a.feed_file:
            new = unwrap(json.loads(Path(a.feed_file).read_text(encoding="utf-8")))
            self.events = {e.get("id"): e for e in new}
        else:
            new = fetch_feed(self.key, set(self.events), a.max_pages)
            for e in new:
                self.events[e.get("id")] = e
        for k, v in infer_names(new).items():
            self.names.setdefault(k, v)
        if not a.feed_file:
            missing_p = [k for k in player_keys(new) if k not in self.asked_players]
            missing_t = [k for k in team_keys(new) if k not in self.asked_teams]
            if missing_p or missing_t:
                try:
                    lk = fetch_lookup(teams=missing_t, players=missing_p)
                    self.names.update(lk["p"])
                    self.teams.update(lk["t"])
                    self.asked_players.update(missing_p)
                    self.asked_teams.update(missing_t)
                except Exception as exc:
                    print(f"[warn] name lookup failed: {exc}", file=sys.stderr)
        self.refresh_overs()
        evs = list(self.events.values())
        inner, result, title = render_body(evs, self.names, self.teams, self.key, self.heading, self.overs)
        ov_inner, ov_title = render_overlay(evs, self.names, self.teams, self.key, self.heading, self.overs,
                                           self.match_info() if not any(e.get("tsl") for e in evs) else None)
        with self.lock:
            self.inner, self.title, self.finished = inner, title, bool(result)
            self.ov_inner, self.ov_title = ov_inner, ov_title
        if a.out:
            Path(a.out).write_text(shell(inner, title, static_refresh=a.interval, head=DASH_FONTS), encoding="utf-8")
        print(f"[{time.strftime('%H:%M:%S')}] {len(self.events)} events · {title}", flush=True)

    def match_info(self):
        """Fixture details for the pre-match screen (from the picker, or looked up once for --key)."""
        picked = getattr(self.args, "picked", None)
        if picked is None and not self.args.feed_file and not getattr(self, "_fx_tried", False):
            self._fx_tried = True
            try:
                fx, lk = load_fixtures(self.args)
                f = next((x for x in fx if fx_key(x) == str(self.key)), None)
                if f:
                    self.args.picked = picked = (f, lk)
            except Exception as exc:
                print(f"[warn] fixture lookup failed: {exc}", file=sys.stderr)
        f, lk = picked if picked else (None, {})
        return fixture_info(f, lk, self.heading, self.overs)

    def loop(self):
        while True:
            time.sleep(self.args.interval)
            if self.finished:
                continue
            try:
                self.update()
            except Exception as exc:
                print(f"[warn] update failed (keeping last good page): {exc}", file=sys.stderr)


def make_handler(state):
    class Handler(httpserver.BaseHTTPRequestHandler):
        def _send(self, body, ctype="text/html; charset=utf-8", code=200):
            data = body.encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            path = self.path.split("?")[0]
            with state.lock:
                inner, title, ov, ovt = state.inner, state.title, state.ov_inner, state.ov_title
            iv = state.args.interval
            overlay = path == "/overlay" or (path == "/" and state.args.view == "overlay")
            if path in ("/", "/overlay", "/dashboard"):
                if overlay:
                    self._send(shell(ov, ovt, live_interval=iv, frag="/overlay-fragment", css=asset("overlay.css"),
                                     wrap_cls="ov-root", head=FONT_LINK, pre_script=asset("overlay.js")))
                else:
                    self._send(shell(inner, title, live_interval=iv, head=DASH_FONTS, pre_script=DASH_JS))
            elif path == "/fragment":
                self._send(inner)
            elif path == "/overlay-fragment":
                self._send(ov)
            else:
                self._send("not found", "text/plain", 404)

        def log_message(self, *a):
            pass
    return Handler


def serve(args, key, heading, overs=None):
    state = State(args, key, heading, overs)
    print(f"Loading match {key} …")
    state.update()
    threading.Thread(target=state.loop, daemon=True).start()
    srv = None
    for port in range(args.port, args.port + 10):
        try:
            srv = httpserver.ThreadingHTTPServer((args.host, port), make_handler(state))
            break
        except OSError:
            continue
    if not srv:
        sys.exit(f"Could not bind a port in {args.port}-{args.port + 9}")
    base = f"http://{args.host}:{srv.server_address[1]}"
    print(f"\n  Broadcast overlay : {base}/overlay   (add ?transparent or ?chroma for OBS)")
    print(f"  Dashboard         : {base}/dashboard")
    print("  Ctrl+C to stop\n")
    if not args.no_browser:
        webbrowser.open(base + "/")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


# --------------------------------------------------------------------------- #
# Match picker
# --------------------------------------------------------------------------- #
def to_base36(n):
    digits = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = digits[r] + out
    return out or "0"


def fx_key(f):
    """Match key for the feed. Live/finished fixtures carry it as 'mf'; upcoming ones may not,
    but 'mf' is just the fixture 'id' written in base 36 (e.g. id 53323 -> '1557')."""
    if f.get("mf"):
        return str(f["mf"])
    if f.get("id") is not None:
        return to_base36(int(f["id"]))
    return ""


def fx_status(f):
    if f.get("w") not in (-1, None, ""):
        return "DONE"
    started = f.get("t") or 0
    if f.get("s1") or f.get("s2"):
        return "LIVE" if time.time() * 1000 - started < 20 * 3600 * 1000 else "OLD"
    return "SOON"


def fx_names(f, lk):
    t = lk.get("t", {})
    return t.get(f.get("t1f"), f.get("t1f", "?")), t.get(f.get("t2f"), f.get("t2f", "?"))


def fx_score(f, lk):
    a, b = fx_names(f, lk)
    parts = []
    for name, s, o in ((a, f.get("s1"), f.get("o1")), (b, f.get("s2"), f.get("o2"))):
        if s:
            parts.append(f"{name[:12]} {s}" + (f" ({o})" if o else ""))
    return " | ".join(parts)


def fx_when(f):
    try:
        return datetime.datetime.fromtimestamp(f["t"] / 1000).strftime("%d %b %H:%M")
    except Exception:
        return ""


def fx_text(f, lk):
    a, b = fx_names(f, lk)
    return f"{a} {b} {f.get('fo', '')} {lk.get('s', {}).get(f.get('sf'), '')}".lower()


def sort_fixtures(fx):
    order = {"LIVE": 0, "SOON": 1, "OLD": 2, "DONE": 3}
    return sorted(fx, key=lambda f: (order[fx_status(f)], (f.get("t") or 0) * (-1 if fx_status(f) in ("DONE", "OLD") else 1)))


def print_table(items, lk):
    print(f"\n{'#':>3}  {'STATUS':<6} {'MATCH':<38} {'FORMAT':<12} {'START':<13} SCORE")
    print("-" * 110)
    for i, f in enumerate(items, 1):
        a, b = fx_names(f, lk)
        print(f"{i:>3}  {fx_status(f):<6} {(a + ' vs ' + b)[:37]:<38} {str(f.get('fo', ''))[:11]:<12} "
              f"{fx_when(f):<13} {fx_score(f, lk)}")
        ser = lk.get("s", {}).get(f.get("sf"))
        if ser:
            print(f"{'':>3}  {'':<6} {ser[:60]}")


def load_fixtures(args):
    fx = fetch_fixtures(args.fixture_pages)
    lk = {}
    try:
        lk = fetch_lookup(teams={k for f in fx for k in (f.get("t1f"), f.get("t2f")) if k},
                          series={f["sf"] for f in fx if f.get("sf")},
                          venues={f["vf"] for f in fx if f.get("vf")})
    except Exception as exc:
        print(f"[warn] team-name lookup failed, showing codes: {exc}", file=sys.stderr)
    return sort_fixtures(fx), lk


def choose_match(args):
    fx, lk = load_fixtures(args)
    if not fx:
        sys.exit("No fixtures returned.")
    if args.list:
        print_table(fx, lk)
        sys.exit(0)
    if not sys.stdin.isatty():
        sys.exit("No terminal to choose from — pass --key <mf> or use --list.")
    flt = ""
    while True:
        shown = [f for f in fx if flt in fx_text(f, lk)] if flt else fx
        print_table(shown, lk)
        if flt:
            print(f"\n(filter: '{flt}' — {len(shown)} matches; press Enter on an empty line to clear)")
        ans = input("\nPick # · type text to filter · r = refresh · q = quit > ").strip()
        if ans.lower() in ("q", "quit", "exit"):
            sys.exit(0)
        if ans.lower() == "r":
            fx, lk = load_fixtures(args)
        elif ans == "":
            flt = ""
        elif ans.isdigit() and 1 <= int(ans) <= len(shown):
            f = shown[int(ans) - 1]
            a, b = fx_names(f, lk)
            args.picked = (f, lk)
            return fx_key(f), f"{a} vs {b}", infer_overs(f)
        else:
            flt = ans.lower()


def main():
    ap = argparse.ArgumentParser(description="Live cricket scoreboard: pick a match, view it in your browser")
    ap.add_argument("--key", help="match key (the 'mf' field) — skips the picker")
    ap.add_argument("--list", action="store_true", help="print the fixture list and exit")
    ap.add_argument("--view", choices=["overlay", "dashboard"], default="overlay", help="page opened at / (default overlay)")
    ap.add_argument("--overs", type=int, help="max overs (50 ODI, 20 T20); needed for RRR / balls left with --key")
    ap.add_argument("--fixture-pages", type=int, default=1, help="fixture pages to load (default 1)")
    ap.add_argument("--interval", type=int, default=10, help="refresh seconds (default 10)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    ap.add_argument("--max-pages", type=int, default=150, help="max feed pages on first load")
    ap.add_argument("--out", help="also write a static dashboard snapshot to this file on every update")
    ap.add_argument("--feed-file", help="offline: use a saved getBallFeeds JSON")
    ap.add_argument("--dump-sv3", action="store_true", help="save raw getSV3 response to sv3_raw.json")
    args = ap.parse_args()

    heading, overs = "", args.overs
    if args.feed_file:
        key = args.key or "offline"
    elif args.key:
        key = args.key
    else:
        key, heading, picked_overs = choose_match(args)
        overs = overs or picked_overs
    if args.dump_sv3 and not args.feed_file:
        try:
            Path("sv3_raw.json").write_text(json.dumps(http(SV3_URL.format(key=key)), indent=2), encoding="utf-8")
            print("saved sv3_raw.json")
        except Exception as exc:
            print(f"[warn] getSV3 failed: {exc}", file=sys.stderr)
    serve(args, key, heading, overs)


if __name__ == "__main__":
    main()