"""Courtside data builder.

Runs in GitHub Actions on a schedule. Collects the data the site cannot read directly from the browser (sites without
CORS, or data that needs many requests to compute league-wide ranks) and writes compact JSON files into OUT, which the
workflow publishes to the `data` branch. Each task keeps the previous file if its source fails, so one broken source
never takes the rest of the site down.

Sources (all free): ESPN public site/core APIs, Wikipedia API, Tankathon (mock draft + big board),
On3 (industry recruiting rankings + transfer portal), ncaa-api.henrygd.me (NCAA NET rankings).
"""
import concurrent.futures as cf
from bisect import bisect_right
import datetime as dt
import html as htmllib
import json
import os
import re
import sys
import time
import traceback
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comps as C  # noqa: E402

OUT = sys.argv[1] if len(sys.argv) > 1 else "out"
FORCE = "--force" in sys.argv
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
SITE = "https://site.api.espn.com/apis/site/v2/sports/basketball"
SITEV2 = "https://site.api.espn.com/apis/v2/sports/basketball"
CORE = "https://sports.core.api.espn.com/v2/sports/basketball/leagues"
WEB3 = "https://site.web.api.espn.com/apis/site/v3/sports/basketball"
LG = {"nba": "nba", "wnba": "wnba", "cbb": "mens-college-basketball", "wcbb": "womens-college-basketball"}
PRO = ("nba", "wnba")
COLLEGE = ("cbb", "wcbb")
NOW = dt.datetime.now(dt.timezone.utc)
META_PATH = os.path.join(OUT, "meta.json")
META = {}
if os.path.exists(META_PATH):
    try:
        META = json.load(open(META_PATH))
    except Exception:
        META = {}
META.setdefault("updated", {})
META.setdefault("errors", {})


# ----------------------------------------------------------------------------------------------------------- helpers
def fetch(url, kind="json", tries=3, timeout=40):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "CourtsideBot/1.0 (https://github.com/bengasparian/courtside; basketball notes site)" if "wikipedia.org" in url else UA,
                "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
            if body[:2] == b"\x1f\x8b":
                import gzip
                body = gzip.decompress(body)
            text = body.decode("utf-8", "replace")
            return json.loads(text) if kind == "json" else text
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"fetch failed {url}: {last}")


def pmap(fn, items, workers=8):
    out = {}
    with cf.ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(fn, it): it for it in items}
        for f in cf.as_completed(futs):
            it = futs[f]
            try:
                out[it] = f.result()
            except Exception as e:  # noqa: BLE001
                out[it] = None
                print("  ! ", it, e)
    return out


def save(rel, obj):
    p = os.path.join(OUT, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(obj, f, separators=(",", ":"))


def load(rel, default=None):
    p = os.path.join(OUT, rel)
    if os.path.exists(p):
        try:
            return json.load(open(p))
        except Exception:
            pass
    return default


def due(task, hours):
    if FORCE:
        return True
    t = META["updated"].get(task)
    if not t:
        return True
    try:
        return (NOW - dt.datetime.fromisoformat(t)).total_seconds() > hours * 3600 - 600
    except Exception:
        return True


def run(task, hours, fn):
    if not due(task, hours):
        print(f"- {task}: fresh, skipped")
        return
    t0 = time.time()
    try:
        fn()
        META["updated"][task] = NOW.isoformat()
        META["errors"].pop(task, None)
        print(f"+ {task}: ok ({time.time() - t0:.0f}s)")
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        META["errors"][task] = f"{NOW.isoformat()} {e}"[:400]
        print(f"! {task}: FAILED, keeping previous file")


def num(v):
    try:
        if isinstance(v, str):
            v = v.replace(",", "").replace("%", "")
        return float(v)
    except Exception:
        return None


def norm_name(s):
    s = (s or "").lower()
    s = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b\.?", "", s)
    s = re.sub(r"[^a-z]", "", s)
    return s


def logo_of(team):
    for l in team.get("logos", []) or []:
        if "default" in l.get("rel", []) or "full" in l.get("rel", []):
            return l.get("href")
    return (team.get("logos") or [{}])[0].get("href")


def dark_logo_of(team):
    for l in team.get("logos", []) or []:
        if "dark" in l.get("rel", []):
            return l.get("href")
    return None


# ---------------------------------------------------------------------------------------------------------- seasons
def season_info():
    info = {}
    for key, lg in LG.items():
        sb = fetch(f"{SITE}/{lg}/scoreboard")
        season = sb.get("season", {})
        lgi = (sb.get("leagues") or [{}])[0]
        types = []
        try:
            for it in (lgi.get("season", {}).get("types") or []):
                types.append({"id": it.get("id"), "name": it.get("name"), "start": it.get("startDate"), "end": it.get("endDate")})
        except Exception:
            pass
        ls = lgi.get("season", {}) or {}
        yr = season.get("year") or ls.get("year")
        if not types and yr:
            for tid in (1, 2, 3, 5):
                try:
                    tj = fetch(f"{CORE}/{lg}/seasons/{yr}/types/{tid}", tries=1)
                    types.append({"id": str(tid), "name": tj.get("name"), "start": tj.get("startDate"), "end": tj.get("endDate")})
                except Exception:
                    pass
        info[key] = {"year": season.get("year") or ls.get("year"), "type": season.get("type") or (ls.get("type") or {}).get("type"),
                     "startDate": lgi.get("season", {}).get("startDate"), "endDate": lgi.get("season", {}).get("endDate"),
                     "types": types}
    return info


SEASONS = {}


# --------------------------------------------------------------------------------------------------------- NBA tasks
def pro_teams(key):
    js = fetch(f"{SITE}/{LG[key]}/teams")
    teams = []
    for t in js["sports"][0]["leagues"][0]["teams"]:
        t = t["team"]
        teams.append({"id": t["id"], "abbr": t.get("abbreviation"), "name": t.get("displayName"), "short": t.get("shortDisplayName"),
                      "location": t.get("location"), "nick": t.get("name"), "color": t.get("color"), "alt": t.get("alternateColor"),
                      "logo": logo_of(t), "logoDark": dark_logo_of(t), "slug": t.get("slug")})
    conf, div = {}, {}

    def walk(node, path):
        for e in (node.get("standings") or {}).get("entries", []) or []:
            tid = e["team"]["id"]
            if len(path) >= 1:
                conf.setdefault(tid, path[0])
            if len(path) >= 2:
                div[tid] = path[1]
        for c in node.get("children", []) or []:
            walk(c, path + [c.get("abbreviation") if not path else c.get("name")])
    walk(fetch(f"{SITEV2}/{LG[key]}/standings"), [])
    try:
        if key == "nba":
            walk(fetch(f"{SITEV2}/nba/standings?level=3"), [])
    except Exception as e:  # noqa: BLE001
        print("  division standings failed", e)
    details = pmap(lambda tid: fetch(f"{SITE}/{LG[key]}/teams/{tid}"), [t["id"] for t in teams])
    names = {"E": "East", "W": "West", "East": "East", "West": "West"}
    for t in teams:
        t["conf"] = names.get(conf.get(t["id"]), conf.get(t["id"]))
        t["division"] = div.get(t["id"])
        d = (details.get(t["id"]) or {}).get("team", {})
        t["standingSummary"] = d.get("standingSummary")
    save(f"{key}/teams.json", teams)


def standings_map(lg):
    st = fetch(f"{SITEV2}/{lg}/standings")
    out = {}

    def walk(node, conf_name=None):
        if node.get("standings", {}).get("entries"):
            for e in node["standings"]["entries"]:
                s = {x["name"]: x.get("value", num(x.get("displayValue"))) for x in e.get("stats", []) if "name" in x}
                d = {(x.get("name") or x.get("type")): x.get("displayValue") for x in e.get("stats", [])}
                d.update({x.get("type"): x.get("summary") for x in e.get("stats", []) if x.get("type")})
                out[e["team"]["id"]] = {"conf": conf_name or node.get("name"), "confAbbr": node.get("abbreviation"), "v": s, "d": d}
        for c in node.get("children", []) or []:
            walk(c, c.get("name"))
    walk(st)
    return out, st


def team_adv(stats_js, std, games_minutes):
    """Advanced team numbers from ESPN season totals (possession estimate: FGA - ORB + TOV + 0.44*FTA)."""
    cats = {}
    for c in stats_js.get("results", {}).get("stats", {}).get("categories", []):
        for s in c.get("stats", []):
            cats[s["name"]] = s.get("value") if s.get("value") is not None else num(s.get("displayValue"))
    gp = cats.get("gamesPlayed") or 0
    if not gp:
        return None
    fga = cats.get("avgFieldGoalsAttempted") or 0
    fta = cats.get("avgFreeThrowsAttempted") or 0
    orb = cats.get("avgOffensiveRebounds") or 0
    tov = cats.get("avgTurnovers") or 0
    pts = cats.get("avgPoints") or 0
    fgm = cats.get("avgFieldGoalsMade") or 0
    tpm = cats.get("avgThreePointFieldGoalsMade") or 0
    tpa = cats.get("avgThreePointFieldGoalsAttempted") or 0
    poss = fga - orb + tov + 0.44 * fta
    opp = (std or {}).get("v", {}).get("avgPointsAgainst")
    if opp is None and std:
        pa = std["v"].get("pointsAgainst")
        g = (std["v"].get("wins") or 0) + (std["v"].get("losses") or 0)
        opp = pa / g if pa and g else None
    o = {
        "gp": gp, "ppg": pts, "oppg": opp, "rpg": cats.get("avgRebounds"), "apg": cats.get("avgAssists"),
        "spg": cats.get("avgSteals"), "bpg": cats.get("avgBlocks"), "tpg": tov, "orpg": orb, "drpg": cats.get("avgDefensiveRebounds"),
        "fgp": cats.get("fieldGoalPct"), "tpp": cats.get("threePointFieldGoalPct") or cats.get("threePointPct"), "ftp": cats.get("freeThrowPct"),
        "fgm": fgm, "fga": fga, "tpm": tpm, "tpa": tpa, "ftm": cats.get("avgFreeThrowsMade"), "fta": fta,
        "pace": poss, "ortg": 100 * pts / poss if poss else None, "drtg": 100 * opp / poss if poss and opp else None,
        "efg": 100 * (fgm + 0.5 * tpm) / fga if fga else None, "ts": 100 * pts / (2 * (fga + 0.44 * fta)) if fga else None,
        "tovPct": 100 * tov / poss if poss else None, "tpaRate": 100 * tpa / fga if fga else None, "ftRate": 100 * fta / fga if fga else None,
        "astRatio": 100 * (cats.get("avgAssists") or 0) / fgm if fgm else None, "ast2to": cats.get("assistTurnoverRatio"),
        # raw season totals the site needs to compute player usage / assist rate
        "tot": {"fga": fga * gp, "fta": fta * gp, "tov": tov * gp, "fgm": fgm * gp, "min": gp * games_minutes},
    }
    if o["ortg"] is not None and o["drtg"] is not None:
        o["net"] = o["ortg"] - o["drtg"]
    return o


def rank_table(table, keys_desc, keys_asc):
    ids = [k for k, v in table.items() if v]
    for key in keys_desc + keys_asc:
        vals = [(table[i].get(key), i) for i in ids if table[i].get(key) is not None]
        vals.sort(key=lambda x: x[0], reverse=key in keys_desc)
        for r, (_, i) in enumerate(vals, 1):
            table[i].setdefault("rk", {})[key] = r
    return len(ids)


DESC = ["ppg", "rpg", "apg", "spg", "bpg", "orpg", "drpg", "fgp", "tpp", "ftp", "ortg", "efg", "ts", "net", "tpm", "tpa", "pace", "tpaRate", "ftRate", "astRatio", "ast2to"]
ASC = ["oppg", "drtg", "tpg", "tovPct"]


def team_stats(key):
    lg = LG[key]
    stmap, _ = standings_map(lg)
    ids = [t["id"] for t in load(f"{key}/teams.json", [])]
    raw = pmap(lambda tid: fetch(f"{SITE}/{lg}/teams/{tid}/statistics"), ids, workers=10)
    opp = {}
    if key in COLLEGE:
        scheds = pmap(lambda tid: fetch(f"{SITE}/{lg}/teams/{tid}/schedule"), ids, workers=10)
        for tid, js in scheds.items():
            pts, n = 0, 0
            for e in (js or {}).get("events", []):
                c = (e.get("competitions") or [{}])[0]
                if not (c.get("status", {}).get("type", {}).get("completed")):
                    continue
                o = next((x for x in c.get("competitors", []) if x.get("id") != tid and (x.get("team") or {}).get("id") != tid), None)
                sc = (o or {}).get("score")
                v = num(sc.get("value") if isinstance(sc, dict) else sc)
                if v is not None:
                    pts += v; n += 1
            if n:
                opp[tid] = pts / n
    table = {}
    mins = 240 if key == "nba" else 200
    for tid in ids:
        try:
            std = stmap.get(tid)
            if tid in opp:
                std = {"v": {**((std or {}).get("v") or {}), "avgPointsAgainst": opp[tid]}, "d": (std or {}).get("d", {})}
            elif std and not std["v"].get("avgPointsAgainst"):
                std = {"v": {k: v for k, v in std["v"].items() if k not in ("avgPointsAgainst", "pointsAgainst")}, "d": std["d"]}
            table[tid] = team_adv(raw.get(tid) or {}, std, mins)
        except Exception as e:  # noqa: BLE001
            print("  adv fail", tid, e)
            table[tid] = None
    n = rank_table(table, DESC, ASC)
    # league averages (for context in the site)
    avg = {}
    for k in DESC + ASC:
        vals = [v[k] for v in table.values() if v and v.get(k) is not None]
        if vals:
            avg[k] = sum(vals) / len(vals)
    save(f"{key}/teamstats.json", {"n": n, "avg": avg, "teams": {k: v for k, v in table.items() if v}})


def bpi(key):
    """ESPN BPI. The core API has every field but (for college) only the top 25; the fitt endpoint has every team.
    Merge: fitt as the base, core values on top, then fill in any missing ranks."""
    lg = LG[key]
    merged, updated = {}, None
    try:
        js = fetch(f"https://site.web.api.espn.com/apis/fitt/v3/sports/basketball/{lg}/powerindex?limit=500")
        names = {c["name"]: c.get("names") or [] for c in js.get("categories", [])}
        for t in js.get("teams", []):
            tid = str((t.get("team") or {}).get("id"))
            d = merged.setdefault(tid, {})
            for c in t.get("categories", []):
                for n, v in zip(names.get(c.get("name"), []), c.get("values") or []):
                    if n and d.get(n) is None:
                        d[n] = v
        updated = js.get("lastUpdated")
    except Exception as e:  # noqa: BLE001
        print("  fitt BPI failed", e)
    try:
        core = bpi_core(key)
        for tid, d in core["teams"].items():
            merged.setdefault(tid, {}).update({k: v for k, v in d.items() if v is not None})
        updated = updated or core.get("updated")
    except Exception as e:  # noqa: BLE001
        print("  core BPI failed", e)
    if not merged:
        raise RuntimeError("no BPI data")
    for k, desc in (("bpioffense", True), ("bpidefense", True), ("bpi", True)):
        rk = k + "rank" if k != "bpi" else "bpirank"
        vals = sorted([(d.get(k), t) for t, d in merged.items() if d.get(k) is not None], reverse=desc)
        for i, (_, t) in enumerate(vals, 1):
            if merged[t].get(rk) is None:
                merged[t][rk] = i
    save(f"{key}/bpi.json", {"updated": updated, "teams": merged})


def bpi_core(key):
    lg = LG[key]
    year = SEASONS[key]["year"]
    url = f"{CORE}/{lg}/seasons/{year}/powerindex?limit=25&page="
    first = fetch(url + "1")
    size = first.get("pageSize") or len(first.get("items", [])) or 25
    pages = max(first.get("pageCount", 1), -(-(first.get("count") or 0) // size))
    items = list(first.get("items", []))
    rest = pmap(lambda p: fetch(url + str(p)), list(range(2, pages + 1)))
    for p in range(2, pages + 1):
        items += (rest.get(p) or {}).get("items", [])
    out = {}
    for it in items:
        ref = it.get("team", {}).get("$ref", "")
        m = re.search(r"/teams/(\d+)", ref)
        if not m:
            continue
        out[m.group(1)] = {s["name"]: s.get("value") for s in it.get("stats", [])}
    return {"updated": (first.get("items") or [{}])[0].get("lastUpdated"), "teams": out}


def power(key):
    """Courtside power rankings: blend of ESPN BPI, net rating, win% and last-10 form. Keeps daily snapshots."""
    teams = load(f"{key}/teams.json", [])
    b = (load(f"{key}/bpi.json", {}) or {}).get("teams", {})
    ts = (load(f"{key}/teamstats.json", {}) or {}).get("teams", {})
    stmap, _ = standings_map(LG[key])
    rows = []
    for t in teams:
        tid = t["id"]
        sv = stmap.get(tid, {}).get("v", {})
        sd = stmap.get(tid, {}).get("d", {})
        w, l = sv.get("wins") or 0, sv.get("losses") or 0
        last10 = sd.get("Last Ten Games") or sd.get("lasttengames") or ""
        m = re.match(r"(\d+)-(\d+)", last10 or "")
        l10 = int(m.group(1)) / max(1, int(m.group(1)) + int(m.group(2))) if m else (w / max(1, w + l))
        bp = (b.get(tid) or {}).get("bpi")
        net = (ts.get(tid) or {}).get("net")
        wp = w / max(1, w + l)
        rows.append({"id": tid, "w": w, "l": l, "bpi": bp, "net": net, "wp": wp, "l10": l10, "last10": last10, "streak": sd.get("streak")})

    def z(key):
        vals = [r[key] for r in rows if r[key] is not None]
        if not vals:
            return
        mu = sum(vals) / len(vals)
        sd = (sum((v - mu) ** 2 for v in vals) / len(vals)) ** 0.5 or 1
        for r in rows:
            r["z_" + key] = ((r[key] if r[key] is not None else mu) - mu) / sd
    for k in ("bpi", "net", "wp", "l10"):
        z(k)
    for r in rows:
        r["score"] = 0.40 * r.get("z_bpi", 0) + 0.25 * r.get("z_net", 0) + 0.20 * r.get("z_wp", 0) + 0.15 * r.get("z_l10", 0)
    rows.sort(key=lambda r: -r["score"])
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    prev = load(f"{key}/power.json", {}) or {}
    snaps = prev.get("snapshots", {})
    today = NOW.strftime("%Y-%m-%d")
    snaps[today] = {r["id"]: r["rank"] for r in rows}
    keep = sorted(snaps)[-21:]
    snaps = {k: snaps[k] for k in keep}
    week_ago = [k for k in keep if k <= (NOW - dt.timedelta(days=7)).strftime("%Y-%m-%d")]
    base = snaps[week_ago[-1]] if week_ago else snaps[keep[0]]
    for r in rows:
        r["prev"] = base.get(r["id"])
    save(f"{key}/power.json", {"date": today, "baseDate": week_ago[-1] if week_ago else keep[0], "rows": rows, "snapshots": snaps})


def leaders(key):
    year = SEASONS[key]["year"]
    js = fetch(f"{WEB3}/{LG[key]}/leaders?season={year}&seasontype=2")
    cats = {}
    per = {}
    for c in js.get("leaders", {}).get("categories", []):
        lst = []
        for i, l in enumerate(c.get("leaders", []), 1):
            a = l.get("athlete", {})
            tm = (l.get("team") or a.get("team") or {})
            entry = {"id": a.get("id"), "name": a.get("displayName"), "team": tm.get("abbreviation"), "teamId": tm.get("id"),
                     "v": l.get("displayValue"), "rank": i}
            if len(lst) < 15:
                lst.append(entry)
            if c.get("name") == "PER":
                per[a.get("id")] = {"per": l.get("value"), "rank": i}
        cats[c.get("name")] = {"label": c.get("displayName") or c.get("name"), "leaders": lst}
    if not cats:
        raise RuntimeError("no leader categories")
    save(f"{key}/leaders.json", {"categories": cats, "per": per})


def nba_cup():
    """NBA Cup: group membership from Wikipedia, every Cup game from ESPN team schedules, group tables computed here."""
    teams = load("nba/teams.json", [])
    by_name = {t["name"]: t for t in teams}
    year = SEASONS["nba"]["year"]
    start_year = int(year) - 1
    groups = {}
    try:
        wt = fetch(f"https://en.wikipedia.org/w/api.php?action=parse&page={start_year}_NBA_Cup&prop=wikitext&format=json&redirects=1")
        text = wt["parse"]["wikitext"]["*"]
        # Each group block: heading "East Group A" followed by name_XXX=[[... season|Team Name]] lines.
        parts = re.split(r"\n=+\s*((?:East|West)(?:ern Conference)?\s+group\s+[A-C])\s*=+", text, flags=re.I)
        for i in range(1, len(parts), 2):
            m2 = re.match(r"(East|West)\w*(?: Conference)?\s+group\s+([A-C])", parts[i], re.I)
            gname = f"{m2.group(1).title()} Group {m2.group(2).upper()}"
            block = parts[i + 1]
            names = re.findall(r"\|name_[A-Z]+\s*=\s*\[\[[^\]|]*\|([^\]]+)\]\]", block)
            ids = []
            for n in names:
                t = by_name.get(n) or next((x for x in teams if x.get("nick") and n.strip().endswith(x["nick"])), None)
                if t:
                    ids.append(t["id"])
            if len(ids) >= 4:
                groups[gname] = ids[:5]
    except Exception as e:  # noqa: BLE001
        print("  cup wiki failed", e)
    # Every Cup game from the 30 team schedules (regular season + postseason types)
    scheds = pmap(lambda tid: fetch(f"{SITE}/nba/teams/{tid}/schedule?season={year}"), [t["id"] for t in teams])
    games = {}
    for tid, js in scheds.items():
        for e in (js or {}).get("events", []):
            c = e["competitions"][0]
            note = " ".join(n.get("headline", "") for n in c.get("notes", []) or [])
            if "Cup" not in note:
                continue
            comp = {x["homeAway"]: x for x in c["competitors"]}
            st = c.get("status", {}).get("type", {})

            def sc(x):
                s = x.get("score")
                if isinstance(s, dict):
                    return s.get("value")
                return num(s)
            games[e["id"]] = {"id": e["id"], "date": e["date"], "note": note, "state": st.get("state"), "detail": st.get("shortDetail"),
                              "home": comp["home"]["team"]["id"], "away": comp["away"]["team"]["id"],
                              "hs": sc(comp["home"]), "as": sc(comp["away"])}
    games = sorted(games.values(), key=lambda g: g["date"])
    group_games = [g for g in games if "Group" in g["note"]]
    if not groups:  # Wikipedia unavailable: reuse the groups from the last successful build (membership never changes)
        prev = load("nba/cup.json", {}) or {}
        if prev.get("season") == year and prev.get("groups"):
            groups = {g: [r["id"] for r in rows] for g, rows in prev["groups"].items()}
    if not groups:  # fallback: groups are the connected components of the group-play schedule
        adj = {}
        for g in group_games:
            adj.setdefault(g["home"], set()).add(g["away"])
            adj.setdefault(g["away"], set()).add(g["home"])
        seen = set()
        conf = {t["id"]: t.get("conf") for t in teams}
        n = {"East": 0, "West": 0}
        for tid in sorted(adj):
            if tid in seen:
                continue
            comp, stack = set(), [tid]
            while stack:
                x = stack.pop()
                if x in comp:
                    continue
                comp.add(x)
                stack += list(adj.get(x, []))
            seen |= comp
            cf_ = conf.get(tid) or "East"
            n[cf_] = n.get(cf_, 0) + 1
            groups[f"{cf_} Group {chr(64 + n[cf_])}"] = sorted(comp)
    tables = {}
    for gname, ids in groups.items():
        rows = {i: {"id": i, "w": 0, "l": 0, "pf": 0, "pa": 0, "left": 0} for i in ids}
        for g in group_games:
            if g["home"] in rows and g["away"] in rows:
                if g["state"] == "post" and g["hs"] is not None and g["as"] is not None:
                    h, a = rows[g["home"]], rows[g["away"]]
                    h["pf"] += g["hs"]; h["pa"] += g["as"]; a["pf"] += g["as"]; a["pa"] += g["hs"]
                    if g["hs"] > g["as"]:
                        h["w"] += 1; a["l"] += 1
                    else:
                        a["w"] += 1; h["l"] += 1
                else:
                    rows[g["home"]]["left"] += 1; rows[g["away"]]["left"] += 1
        lst = list(rows.values())
        for r in lst:
            r["diff"] = r["pf"] - r["pa"]
        lst.sort(key=lambda r: (-(r["w"] / max(1, r["w"] + r["l"])), -r["w"], -r["diff"], -r["pf"]))
        tables[gname] = lst
    ko = [g for g in games if "Group" not in g["note"]]
    save("nba/cup.json", {"season": year, "groups": tables, "games": games, "knockout": ko,
                          "source": "Groups: Wikipedia; results: ESPN"})


def parse_tankathon(h, mock):
    rows = []
    for seg in re.split(r'<div class="mock-row"', h)[1:]:
        def t(rx):
            m = re.search(rx, seg, re.S)
            return htmllib.unescape(re.sub(r"<[^>]+>", " ", m.group(1))).strip() if m else None
        pick = t(r'mock-row-pick-number">(.*?)</div>')
        name = t(r'mock-row-name">(.*?)</div>')
        if not name or not pick:
            continue
        sp = t(r'mock-row-school-position">(.*?)</div>') or ""
        pos, _, school = [x.strip() for x in sp.partition("|")]
        hw = re.findall(r'height-weight"><div>(.*?)</div><div>(.*?)</div>', seg)
        ya = re.findall(r'year-age[^"]*"><div>(.*?)</div><div>(.*?)</div>', seg)
        logos = re.findall(r'<img class="[^"]*" alt="([^"]*)"', seg)
        stats = {}
        for grp, body in re.findall(r'universal-stat (stats-[a-z0-9-]+)"[^>]*>(.*?)</div></div></div>', seg + "</div></div></div>", re.S):
            stats[grp.replace("stats-", "")] = {lab: val for lab, val in re.findall(r'label">([^<]+)</div><div class="value[^"]*">([^<]+)</div>', body)}
        r = {"pick": int(re.sub(r"\D", "", pick) or 0), "name": name, "pos": pos, "school": school,
             "ht": htmllib.unescape(re.sub(r"<[^>]+>", "", hw[0][0])) if hw else None,
             "wt": re.sub(r"<[^>]+>|\s*lbs", "", hw[0][1]).strip() if hw else None,
             "year": ya[0][0] if ya else None, "age": ya[0][1] if ya else None, "stats": stats}
        if mock:
            r["team"] = logos[0] if logos else None
            r["via"] = logos[1].replace("From ", "") if len(logos) > 1 else None
        rows.append(r)
    return rows


def draft(league="nba"):
    base = "https://www.tankathon.com" + ("" if league == "nba" else "/wnba")
    mock = parse_tankathon(fetch(f"{base}/mock_draft", "text"), True)
    try:
        board = parse_tankathon(fetch(f"{base}/big_board", "text"), False)
    except Exception as e:  # noqa: BLE001
        print("  big board failed", e)
        board = []
    need = 30 if league == "nba" else 12
    if len(mock) < need:
        raise RuntimeError(f"tankathon parse too small {len(mock)} {len(board)}")
    save("draft.json" if league == "nba" else "wnba/draft.json", {"source": "Tankathon (tankathon.com)", "mock": mock, "board": board})


# --------------------------------------------------------------------------------------------------------- CBB tasks
def college_teams(key):
    """All Division I teams (ESPN team list) with conference membership from the full standings."""
    tl = fetch(f"{SITE}/{LG[key]}/teams?limit=1000")
    stmap, _ = standings_map(LG[key])
    teams = []
    confs = {}
    for t in tl["sports"][0]["leagues"][0]["teams"]:
        t = t["team"]
        st = stmap.get(t["id"], {})
        conf = st.get("conf")
        if conf:
            c = confs.setdefault(conf, {"name": conf, "abbr": st.get("confAbbr"), "n": 0})
            c["n"] += 1
        teams.append({"id": t["id"], "abbr": t.get("abbreviation"), "name": t.get("displayName"), "short": t.get("shortDisplayName"),
                      "nick": t.get("name"), "location": t.get("location"), "color": t.get("color"), "alt": t.get("alternateColor"),
                      "logo": logo_of(t), "logoDark": dark_logo_of(t), "conf": conf, "confAbbr": st.get("confAbbr"), "slug": t.get("slug")})
    if len(teams) < 300:
        raise RuntimeError(f"too few cbb teams {len(teams)}")
    save(f"{key}/teams.json", teams)
    save(f"{key}/conferences.json", sorted(confs.values(), key=lambda c: c["name"]))


def wl(rec):
    m = re.match(r"\s*(\d+)-(\d+)", rec or "")
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def college_standings(key):
    stmap, raw = standings_map(LG[key])
    confs = {}
    for tid, s in stmap.items():
        v, d = s["v"], s["d"]
        overall = d.get("total") or d.get("overall") or d.get("Overall") or ""
        conf = d.get("vsconf") or d.get("vs. Conf.") or d.get("vsConf") or d.get("conference") or ""
        w, l = wl(overall)
        cw, cl = wl(conf)
        confs.setdefault(s["conf"], []).append({
            "id": tid, "overall": overall or f"{w}-{l}", "conf": conf or "0-0", "w": w, "l": l, "cw": cw, "cl": cl,
            "cwp": cw / (cw + cl) if cw + cl else None, "wp": w / (w + l) if w + l else None,
            "streak": d.get("streak") if d.get("streak") not in (None, "-", "") else None, "home": d.get("home") or d.get("Home"), "road": d.get("road") or d.get("Road") or d.get("away"),
            "gb": d.get("gamesBehind")})
    for k, lst in confs.items():
        lst.sort(key=lambda r: (-(r["cwp"] if r["cwp"] is not None else -1), -r["cw"], r["cl"], -(r["wp"] or 0), -r["w"]))
        for i, r in enumerate(lst, 1):
            r["confRank"] = i
    save(f"{key}/standings.json", confs)


def net(key):
    path = "basketball-men/d1/ncaa-mens-basketball-net-rankings" if key == "cbb" else "basketball-women/d1/ncaa-womens-basketball-net-rankings"
    js = fetch(f"https://ncaa-api.henrygd.me/rankings/{path}")
    if not js.get("data"):
        raise RuntimeError("no NET data")
    save(f"{key}/net.json", {"updated": js.get("updated"), "rows": js["data"]})


def on3_next(url):
    h = fetch(url, "text")
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S)
    if not m:
        raise RuntimeError("no __NEXT_DATA__")
    return json.loads(m.group(1))["props"]["pageProps"]


def recruits(key="cbb"):
    year = int(SEASONS[key]["year"])
    slugs = ["basketball"] if key == "cbb" else ["womens-basketball", "wbasketball", "basketball-women"]
    out = {}
    for cls in range(year - 6, year + 1):
        first = None
        for slug in slugs:
            base = f"https://www.on3.com/rivals/rankings/industry-player/{slug}/{cls}/"
            try:
                first = on3_next(base)
                if (first.get("playerData") or {}).get("list"):
                    break
                first = None
            except Exception as e:  # noqa: BLE001
                print("  recruits", key, slug, cls, e)
                first = None
        if not first:
            continue
        pages = ((first.get("playerData") or {}).get("pagination") or {}).get("pageCount", 1)
        lists = [first]
        more = pmap(lambda p: on3_next(f"{base}?page={p}"), list(range(2, pages + 1)), workers=4)
        lists += [more[p] for p in sorted(more) if more[p]]
        for pp in lists:
            for e in (pp.get("playerData") or {}).get("list", []):
                p = e.get("person") or {}
                r = p.get("rating") or {}
                st = p.get("status") or {}
                rec = {"name": p.get("name"), "cls": p.get("classYear") or cls, "stars": r.get("consensusStars") or r.get("stars"),
                       "rank": r.get("consensusNationalRank") or e.get("consensusOverallRank"), "posRank": r.get("consensusPositionRank"),
                       "stateRank": r.get("consensusStateRank"), "rating": r.get("consensusRating"), "pos": p.get("positionAbbreviation"),
                       "state": r.get("stateAbbr"), "hs": p.get("highSchoolName"), "hometown": p.get("homeTownName"),
                       "ht": p.get("formattedHeight"), "wt": p.get("weight"), "committed": (st.get("committedOrganizationSlug") or "").replace("-", " ").title(),
                       "slug": p.get("slug")}
                k = norm_name(rec["name"])
                if k and (k not in out or (out[k].get("cls") or 0) < rec["cls"]):
                    out[k] = rec
    if len(out) < (300 if key == "cbb" else 50):
        raise RuntimeError(f"too few recruits {len(out)}")
    save(f"{key}/recruits.json", {"source": "On3 Industry Ranking (on3.com)", "players": out})


def portal(key="cbb"):
    year = int(SEASONS[key]["year"])
    out = {}
    cur, root = None, None
    for slug in (["basketball"] if key == "cbb" else ["womens-basketball", "wbasketball", "basketball-women"]):
        root = f"https://www.on3.com/transfer-portal/wire/{slug}/"
        try:
            cur = on3_next(root)
            if cur.get("list"):
                break
        except Exception as e:  # noqa: BLE001
            print("  portal", key, slug, e)
        cur = None
    if not cur:
        raise RuntimeError("no portal page")
    cur_year = int(cur.get("selectedYear") or year - 1)
    for py in sorted({cur_year - 1, cur_year}):
        base = root if py == cur_year else f"{root}{py}/"
        try:
            first = cur if py == cur_year else on3_next(base)
            if int(first.get("selectedYear") or py) != py:
                print("  portal year mismatch", py, first.get("selectedYear"))
                continue
        except Exception as e:  # noqa: BLE001
            print("  portal", py, e)
            continue
        pages = (first.get("pagination") or {}).get("pageCount", 1)
        k0 = norm_name(((first.get("list") or [{}])[0].get("player") or {}).get("fullName"))
        param = None
        for cand in ("page", "pageNumber", "p", "currentPage"):
            try:
                test = on3_next(f"{base}?{cand}=2")
            except Exception:
                continue
            k2 = norm_name(((test.get("list") or [{}])[0].get("player") or {}).get("fullName"))
            print("  portal paging", cand, k0, k2, (test.get("pagination") or {}).get("currentPage"))
            if k2 and k2 != k0:
                param = cand
                break
        META.setdefault("notes", {})["portal_param"] = param
        more = pmap(lambda p: on3_next(f"{base}?{param}={p}"), list(range(2, min(pages, 80) + 1)), workers=4) if param else {}
        for pp in [first] + [more[p] for p in sorted(more) if more[p]]:
            for e in pp.get("list", []) or []:
                pl = e.get("player") or {}
                hist = e.get("organizationHistory") or []
                st = e.get("status") or {}
                ca = st.get("committedAsset") or {}
                tr = e.get("transferRating") or e.get("rating") or {}
                frm = (e.get("organization") or {}).get("fullName")
                rec = {"name": pl.get("fullName"), "year": py, "pos": (pl.get("position") or {}).get("abbr"), "cls": pl.get("classRank"),
                       "from": frm, "to": ca.get("fullName"), "status": st.get("type"), "date": st.get("date"),
                       "stars": tr.get("consensusStars") or tr.get("stars"), "rank": tr.get("consensusNationalRank") or tr.get("nationalRank"),
                       "hs": pl.get("highSchoolName"), "hometown": (pl.get("hometown") or {}).get("abbr"),
                       "history": [{"team": (h.get("team") or {}).get("fullName"), "from": h.get("startYear"), "to": h.get("latestYear")} for h in hist]}
                k = norm_name(rec["name"])
                if k:
                    out.setdefault(k, [])
                    if not any(x["year"] == py and x["from"] == rec["from"] for x in out[k]):
                        out[k].append(rec)
    if len(out) < 40:
        raise RuntimeError(f"too few portal entries {len(out)}")  # keeps previous file
    save(f"{key}/portal.json", {"source": "On3 Transfer Portal (on3.com)", "players": out})


def news_digest():
    """Small digest of league headlines (the site also reads ESPN news live)."""
    for key, lg in LG.items():
        js = fetch(f"{SITE}/{lg}/news?limit=50")
        arts = [{"h": a.get("headline"), "d": a.get("description"), "t": a.get("published"), "u": ((a.get("links") or {}).get("web") or {}).get("href"),
                 "img": ((a.get("images") or [{}])[0]).get("url")} for a in js.get("articles", [])]
        save(f"{key}/news.json", arts)


# ---------------------------------------------------------------------------------------------- pro comparisons
BYATH = "https://site.web.api.espn.com/apis/common/v3/sports/basketball"
PRO_FIRST = {"nba": 1997, "wnba": 2000}


def byathlete_all(lg, season, size=500):
    first = fetch(f"{BYATH}/{lg}/statistics/byathlete?limit={size}&season={season}&seasontype=2")
    pages = (first.get("pagination") or {}).get("pages", 1)
    rows = C.parse_byathlete(first)
    more = pmap(lambda pg: fetch(f"{BYATH}/{lg}/statistics/byathlete?limit={size}&season={season}&seasontype=2&page={pg}"), list(range(2, pages + 1)), workers=4)
    for pg in sorted(more):
        rows += C.parse_byathlete(more[pg] or {})
    return rows


KEEP = ["gamesPlayed", "avgMinutes", "avgPoints", "avgFieldGoalsMade", "avgFieldGoalsAttempted", "avgThreePointFieldGoalsMade", "avgThreePointFieldGoalsAttempted",
        "avgFreeThrowsMade", "avgFreeThrowsAttempted", "avgRebounds", "avgAssists", "avgSteals", "avgBlocks", "avgTurnovers", "avgFouls",
        "fieldGoalPct", "threePointFieldGoalPct", "freeThrowPct"]


def trim(rows):
    return [{"id": r["id"], "name": r["name"], "pos": r["pos"], "team": r["team"], "teamId": r["teamId"], "s": {k: r["s"].get(k) for k in KEEP}} for r in rows]


def pro_seasons(key):
    """Every pro season since 1996-97 (NBA) / 2000 (WNBA): historical seasons are fetched once, recent ones refreshed."""
    cur = int(SEASONS[key]["year"])
    data = load(f"{key}/pro_seasons.json", {}) or {}
    todo = [y for y in range(PRO_FIRST[key], cur + 1) if str(y) not in data or y >= cur - 1]
    got = pmap(lambda y: byathlete_all(LG[key], y, 1000), todo, workers=4)
    for y, rows in got.items():
        if rows:
            data[str(y)] = trim(rows)
    if len(data) < 5:
        raise RuntimeError("too few pro seasons")
    save(f"{key}/pro_seasons.json", data)


def season_label(key, y):
    y = int(y)
    return str(y) if key == "wnba" else f"{y - 1}-{str(y)[2:]}"


def pro_pool(key):
    """Recognizable pros at their peak season, with percentiles against that season's league."""
    data = load(f"{key}/pro_seasons.json", {}) or {}
    nba = key == "nba"
    career, peak = {}, {}
    pops = {}
    for y, rows in data.items():
        qual = [r for r in rows if (r["s"].get("gamesPlayed") or 0) >= (20 if nba else 10) and (r["s"].get("avgMinutes") or 0) >= 12]
        feats = [C.features(r["s"]) for r in qual]
        pops[y] = C.Pop([f for f in feats if f])
        for r in rows:
            gp = r["s"].get("gamesPlayed") or 0
            career[r["id"]] = career.get(r["id"], 0) + gp
            if gp >= (40 if nba else 20) and (r["s"].get("avgMinutes") or 0) >= 20:
                gs = C.gamescore(r["s"])
                if r["id"] not in peak or gs > peak[r["id"]][0]:
                    peak[r["id"]] = (gs, y, r)
    pool = []
    for pid, (gs, y, r) in peak.items():
        mpg = r["s"].get("avgMinutes") or 0
        notable = (career.get(pid, 0) >= (500 if nba else 280) and mpg >= (26 if nba else 25)) or gs >= (14 if nba else 12)
        if not notable:
            continue
        f = C.features(r["s"])
        if not f:
            continue
        pool.append({"id": pid, "name": " ".join((r["name"] or "").split()), "season": season_label(key, y), "team": r["team"], "pos": r["pos"], "f": f, "pct": C.pct_profile(f, pops[y]),
                     "gs": gs, "career": career.get(pid, 0)})
    gss = sorted(p["gs"] for p in pool)
    for p in pool:  # how recognizable: peak level within the pool + career length
        p["prom"] = 0.6 * (bisect_right(gss, p["gs"]) / max(1, len(gss))) + 0.4 * min(1.0, p["career"] / (800 if nba else 300))
    # heights/weights (cached; each player looked up once)
    bios = load(f"{key}/bios.json", {}) or {}
    missing = [p["id"] for p in pool if p["id"] not in bios]

    def bio(pid):
        a = fetch(f"{CORE}/{LG[key]}/athletes/{pid}", tries=2)
        return [a.get("height"), a.get("weight"), (a.get("position") or {}).get("abbreviation")]
    got = pmap(bio, missing, workers=10)
    for pid, b in got.items():
        if b:
            bios[pid] = b
    save(f"{key}/bios.json", bios)
    for p in pool:
        b = bios.get(p["id"]) or [None, None, None]
        p["ht"], p["wt"] = C.parse_height(b[0]), b[1]
        p["grp"] = C.pos_group(b[2] or p["pos"], p["ht"])
    return pool


def college_comps(key):
    """Comparisons + national leaders for every college player (written per team so pages load only what they need)."""
    pro = "wnba" if key == "wcbb" else "nba"
    if due(f"{pro}_seasons", 20):
        run(f"{pro}_seasons", 20, lambda: pro_seasons(pro))
    pool = pro_pool(pro)
    if len(pool) < 50:
        raise RuntimeError(f"pool too small {len(pool)}")
    year = int(SEASONS[key]["year"])
    cur, prev = byathlete_all(LG[key], year), byathlete_all(LG[key], year - 1)
    if len(cur) < 500:
        raise RuntimeError(f"too few college rows {len(cur)}")
    # rosters: heights, weights, positions and each player's current team
    teams = [t["id"] for t in load(f"{key}/teams.json", [])]
    ros = pmap(lambda tid: fetch(f"{SITE}/{LG[key]}/teams/{tid}/roster"), teams, workers=10)
    heights, team_of = {}, {}
    for tid, js in ros.items():
        for a in (js or {}).get("athletes", []) or []:
            for x in (a.get("items") or [a]):
                heights[str(x.get("id"))] = (C.parse_height(x.get("height")), x.get("weight"), (x.get("position") or {}).get("abbreviation"))
                team_of[str(x.get("id"))] = tid
    gp = lambda r: int(r["s"].get("gamesPlayed") or 0)
    mp = lambda r: r["s"].get("avgMinutes") or 0
    pops = {"cur": C.Pop([f for f in (C.features(r["s"]) for r in cur if gp(r) >= 3 and mp(r) >= 10) if f]),
            "prev": C.Pop([f for f in (C.features(r["s"]) for r in prev if gp(r) >= 10 and mp(r) >= 10) if f])}
    cmap, pmap_ = {r["id"]: r for r in cur}, {r["id"]: r for r in prev}
    rows = []
    for aid, tid in team_of.items():
        c, p = cmap.get(aid), pmap_.get(aid)
        pick = None
        if c and gp(c) >= 8 and mp(c) >= 10:
            pick = (c, "cur", f"{season_label('nba', year)} season, {gp(c)} games", False)
        elif p and gp(p) >= 10 and mp(p) >= 10:
            pick = (p, "prev", f"{season_label('nba', year - 1)} season ({gp(p)} games{' at ' + p['team'] if p.get('teamId') and p['teamId'] != tid and p.get('team') else ''}); this season's sample is still small", False)
        elif c and gp(c) >= 3 and mp(c) >= 8:
            pick = (c, "cur", f"{season_label('nba', year)} season, only {gp(c)} games so far", True)
        if not pick:
            continue
        r, bk, basis, low = pick
        f = C.features(r["s"])
        if not f:
            continue
        rows.append({"id": aid, "name": r["name"], "pos": r["pos"], "teamId": tid, "f": f, "basis_key": bk, "basis": basis, "low": low})
    women = key == "wcbb"
    cfg = {"per_c": 40, "per_p": 36, "c_scope": "women's D-I" if women else "D-I", "p_scope": "the WNBA" if women else "the NBA",
           "pool_desc": "WNBA players since 2000" if women else "NBA players since 1996-97"}
    res = C.build(rows, pops, pool, cfg, heights)
    for tid, players in res.items():
        save(f"{key}/comps/{tid}.json", {"pool": cfg["pool_desc"], "players": players})
    # national leaders from the same data (qualified: enough games and minutes)
    gps = sorted(gp(r) for r in cur if gp(r))
    need = max(3, int(gps[int(len(gps) * 0.9)] * 0.6)) if gps else 3
    q = [r for r in cur if gp(r) >= need and mp(r) >= 15]
    tmap = {t["id"]: t for t in load(f"{key}/teams.json", [])}
    cats = {}
    defs = [("pointsPerGame", "Points per game", "avgPoints", None), ("reboundsPerGame", "Rebounds per game", "avgRebounds", None),
            ("assistsPerGame", "Assists per game", "avgAssists", None), ("stealsPerGame", "Steals per game", "avgSteals", None),
            ("blocksPerGame", "Blocks per game", "avgBlocks", None), ("3PointsMadePerGame", "3-pointers made per game", "avgThreePointFieldGoalsMade", None),
            ("fieldGoalPercentage", "Field goal % (5+ FGA/g)", "fieldGoalPct", ("avgFieldGoalsAttempted", 5)), ("3PointPct", "3-point % (2.5+ 3PA/g)", "threePointFieldGoalPct", ("avgThreePointFieldGoalsAttempted", 2.5)),
            ("FreeThrowPct", "Free throw % (2.5+ FTA/g)", "freeThrowPct", ("avgFreeThrowsAttempted", 2.5))]
    for k, label, stat, minimum in defs:
        lst = [r for r in q if r["s"].get(stat) is not None and (not minimum or (r["s"].get(minimum[0]) or 0) >= minimum[1])]
        lst.sort(key=lambda r: -(r["s"].get(stat) or 0))
        cats[k] = {"label": label, "leaders": [{"id": r["id"], "name": r["name"], "teamId": team_of.get(r["id"], r["teamId"]), "team": (tmap.get(team_of.get(r["id"], r["teamId"])) or {}).get("abbr"),
                                                "v": f"{(r['s'].get(stat) or 0):.1f}", "rank": i} for i, r in enumerate(lst[:15], 1)]}
    save(f"{key}/leaders.json", {"categories": cats, "qualified": f"{need}+ games, 15+ minutes per game"})


# ------------------------------------------------------------------------------------------------- scout comparisons
# Human comparisons written by scouts/analysts. Only the player -> comparison name, the label and a link back to the
# source article are kept (never the article text). Known articles are listed here; new ones are found automatically
# from ESPN's news feeds (headlines mentioning comps/comparisons) and from CBS Sports' mock draft.
SCOUT_ARTICLES = {
    "cbb": [
        "https://www.espn.com/mens-college-basketball/story/_/id/45646549/boys-high-school-basketball-recruiting-class-2026-players-comparisons-nba-barnes-hart-harden",
        "https://www.espn.com/mens-college-basketball/story/_/id/49277838/mens-college-basketball-recruiting-class-2027-comparisons-nba-players-trae-young-kawhi-leonard",
    ],
    "wcbb": [
        "https://www.espn.com/womens-college-basketball/story/_/id/45696539/girls-basketball-recruiting-college-comparisons-top-2026-players",
    ],
}
SUFFIX = {"jr.", "jr", "sr.", "sr", "ii", "iii", "iv", "v"}
COMP_LABEL = re.compile(
    r"<(?:strong|b)>\s*((?:NBA|WNBA|College|Pro|Player|High[- ]end|Low[- ]end|Best[- ]case|Worst[- ]case)"
    r"(?:\s+(?:player\s+)?comp(?:arison)?s?)?)\s*:?\s*</(?:strong|b)>\s*:?\s*(.*?)</(?:p|div|li)>", re.I | re.S)


def strip_tags(h):
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", "", h or ""))).strip()


def split_comps(val_html):
    """'<a player>Scottie Barnes</a>, <a team>Toronto Raptors</a>' -> ['Scottie Barnes']; plain 'A, B' -> ['A', 'B']."""
    v = re.sub(r",?\s*<a[^>]*data-clubhouse-guid[^>]*>.*?</a>", "", val_html, flags=re.S)  # drop team links
    v = re.sub(r",?\s*<a[^>]*/(?:team|clubhouse)/[^>]*>.*?</a>", "", v, flags=re.S)
    text = strip_tags(v)
    text = re.split(r"(?<=[a-z\)])\.\s", text)[0]  # first sentence only
    out = []
    for p in (x.strip() for x in text.split(",")):
        if not p:
            continue
        if out and p.lower() in SUFFIX:
            out[-1] += " " + p
        else:
            out.append(p)
    return [o for o in out if 2 <= len(o) <= 70][:3]


def head_name(head):
    t = strip_tags(head)
    t = re.sub(r"^(?:No\.\s*)?\d+[.:)]?\s*", "", t)
    name = t.split(",")[0].strip()
    if not re.match(r"^[A-Z][\w'.\- ]+$", name) or not 2 <= len(name.split()) <= 5:
        return None
    return name


def parse_espn_article(url):
    h = fetch(url, "text")
    title = strip_tags((re.search(r"<title>(.*?)</title>", h, re.S) or [None, ""])[1]).replace(" - ESPN", "")
    date = (re.search(r'"datePublished":"([^"]+)', h) or [None, None])[1]
    author = (re.search(r'"author":\{[^}]*?"name":"([^"]+)', h) or re.search(r'"byline":"([^"]+)', h) or [None, None])[1]
    rows = []
    for chunk in re.split(r"<h2[^>]*>", h)[1:]:
        head, _, body = chunk.partition("</h2>")
        name = head_name(head)
        if not name:
            continue
        for m in COMP_LABEL.finditer(body):
            label = re.sub(r"\s+", " ", m.group(1)).strip()
            comps = split_comps(m.group(2))
            if comps:
                rows.append({"player": name, "label": label, "comps": comps})
    return {"title": title, "date": date, "author": author, "url": url, "rows": rows}


def parse_cbs_mock(url="https://www.cbssports.com/nba/draft/mock-draft/"):
    h = fetch(url, "text")
    upd = (re.search(r"Updated:\s*([\d/]+)", h) or [None, None])[1]
    if upd and re.match(r"\d+/\d+/\d+$", upd):
        mo, d, y = upd.split("/")
        upd = f"{2000 + int(y) if len(y) == 2 else y}-{int(mo):02d}-{int(d):02d}"
    rows = []
    for chunk in re.split(r'om-event="Mock Draft Index\|Player Names\|', h)[1:]:
        name = htmllib.unescape(chunk.split('"', 1)[0]).strip()
        m = re.search(r"Pro Comparison:\s*</b>\s*(.*?)</div>", chunk.split('om-event="Mock Draft Index|Player Names|')[0], re.S)
        if name and m:
            comps = split_comps(m.group(1))
            if comps:
                rows.append({"player": name, "label": "Pro comparison", "comps": comps})
    return {"title": "NBA mock draft", "date": upd, "author": "CBS Sports", "url": url, "rows": rows}


def discover_comp_articles(key):
    urls = []
    for lg in [LG[key]] + (["nba"] if key == "cbb" else ["wnba"]):
        try:
            js = fetch(f"{SITE}/{lg}/news?limit=100")
        except Exception as e:  # noqa: BLE001
            print("  scout news", lg, e)
            continue
        for a in js.get("articles", []):
            hl = (a.get("headline") or "") + " " + (a.get("description") or "")
            href = ((a.get("links") or {}).get("web") or {}).get("href")
            if href and "/story/" in href and re.search(r"\bcomps?\b|comparison", hl, re.I):
                urls.append(href)
    return urls


def scout_comps(key):
    prev = load(f"{key}/scout.json", {}) or {}
    sources = {s["url"]: s for s in prev.get("sources", [])}
    urls = list(dict.fromkeys(SCOUT_ARTICLES.get(key, []) + discover_comp_articles(key)))
    for u, art in pmap(parse_espn_article, urls, workers=4).items():
        if art and art["rows"]:
            sources[u] = art
    if key == "cbb":
        try:
            art = parse_cbs_mock()
            if art["rows"]:
                sources[art["url"]] = art
        except Exception as e:  # noqa: BLE001
            print("  scout cbs", e)
    players = {}
    for s in sorted(sources.values(), key=lambda s: s.get("date") or "", reverse=True):
        for r in s["rows"]:
            lst = players.setdefault(norm_name(r["player"]), [])
            if any(x["url"] == s["url"] and x["label"] == r["label"] for x in lst):
                continue
            lst.append({"name": r["player"], "label": r["label"], "comps": r["comps"], "author": s.get("author"),
                        "title": s.get("title"), "date": (s.get("date") or "")[:10], "url": s["url"]})
    if not players:
        raise RuntimeError("no scout comps found")
    save(f"{key}/scout.json", {"sources": list(sources.values()), "players": players})
    print(f"  scout {key}: {len(players)} players from {len(sources)} sources")


# ------------------------------------------------------------------------------------------------------------- main
def main():
    os.makedirs(OUT, exist_ok=True)
    global SEASONS
    SEASONS = season_info()
    META["seasons"] = SEASONS
    for k in PRO:
        run(f"{k}_teams", 20, lambda k=k: pro_teams(k))
    for k in COLLEGE:
        run(f"{k}_teams", 20, lambda k=k: college_teams(k))
    for k in PRO:
        run(f"{k}_teamstats", 1 if k == "nba" else 3, lambda k=k: team_stats(k))
        run(f"{k}_bpi", 1 if k == "nba" else 3, lambda k=k: bpi(k))
        run(f"{k}_power", 1 if k == "nba" else 3, lambda k=k: power(k))
        run(f"{k}_leaders", 1 if k == "nba" else 3, lambda k=k: leaders(k))
    run("nba_cup", 1, nba_cup)
    for k in COLLEGE:
        run(f"{k}_standings", 1, lambda k=k: college_standings(k))
        run(f"{k}_bpi", 1, lambda k=k: bpi(k))
        run(f"{k}_teamstats", 5, lambda k=k: team_stats(k))
        run(f"{k}_net", 5, lambda k=k: net(k))
    run("draft", 11, lambda: draft("nba"))
    run("wnba_draft", 11, lambda: draft("wnba"))
    run("portal", 11, lambda: portal("cbb"))
    run("recruits", 70, lambda: recruits("cbb"))
    run("wcbb_portal", 23, lambda: portal("wcbb"))
    run("wcbb_recruits", 70, lambda: recruits("wcbb"))
    run("cbb_comps", 6, lambda: college_comps("cbb"))
    run("wcbb_comps", 6, lambda: college_comps("wcbb"))
    run("cbb_scout", 12, lambda: scout_comps("cbb"))
    run("wcbb_scout", 12, lambda: scout_comps("wcbb"))
    run("news", 1, news_digest)
    META["built"] = NOW.isoformat()
    save("meta.json", META)
    bad = META.get("errors") or {}
    print("errors:", json.dumps(bad, indent=1))


if __name__ == "__main__":
    main()
