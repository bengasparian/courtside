"""Pro comparisons for college players ("a smaller Shaq", "Amen Thompson with a jumpshot").

How it works
- Pool: recognizable NBA players since 1996-97 (WNBA since 2000), each represented by his/her peak season.
- Every stat is turned into a percentile within its own league and season (a college player vs all of D-I that
  season, a pro vs that pro season), so a D-I shot-blocker in the 97th percentile lines up with an NBA
  shot-blocker in the 97th percentile, even though the raw numbers live on different scales.
- Similarity = playing-style distance (scoring, shot profile, three-point volume and accuracy, free-throw rate,
  rebounding, passing, steals, blocks, turnovers) + a size term (height and weight).
- The headline names the biggest real difference ("a smaller X", "X with a jumpshot", "a more pass-first X"),
  and the explanation lists the specific traits they share, with numbers.
Everything comes from ESPN's public stats (byathlete lists + athlete bios); bios are cached so each player is
looked up once.
"""
import bisect
import math
import re

FEATURES = [  # key, weight
    ("pts", 1.0), ("fga", 0.6), ("tpa", 1.0), ("tpar", 0.8), ("tpp", 0.6), ("twop", 0.4), ("ftr", 0.7), ("ftp", 0.35),
    ("reb", 1.0), ("ast", 1.0), ("stl", 0.6), ("blk", 1.0), ("tov", 0.35), ("ato", 0.5),
]
WSUM = sum(w for _, w in FEATURES)


def parse_byathlete(js):
    """ESPN statistics/byathlete page -> list of {id, name, pos, team, teamId, stats{name: value}}."""
    cats = {c["name"]: c.get("names") or [] for c in js.get("categories", [])}
    out = []
    for a in js.get("athletes", []):
        ath = a.get("athlete") or {}
        st = {}
        for c in a.get("categories", []):
            for n, v in zip(cats.get(c.get("name"), []), c.get("values") or []):
                if n not in st:
                    st[n] = v
        out.append({"id": str(ath.get("id")), "name": ath.get("displayName"), "pos": (ath.get("position") or {}).get("abbreviation"),
                    "team": ath.get("teamShortName") or ath.get("teamName"), "teamId": str(ath.get("teamId") or ""), "s": st})
    return out


def features(s):
    """Per-minute rates and percentages from per-game averages. Returns None if the player barely played."""
    g = lambda k: float(s.get(k) or 0)
    m = g("avgMinutes")
    if m <= 0:
        return None
    fga, fgm, tpa, tpm = g("avgFieldGoalsAttempted"), g("avgFieldGoalsMade"), g("avgThreePointFieldGoalsAttempted"), g("avgThreePointFieldGoalsMade")
    fta, ftm, ast, tov = g("avgFreeThrowsAttempted"), g("avgFreeThrowsMade"), g("avgAssists"), g("avgTurnovers")
    f = {
        "pts": g("avgPoints") / m, "fga": fga / m, "tpa": tpa / m, "tpar": tpa / fga if fga > 0.5 else 0.0,
        "tpp": tpm / tpa if tpa >= 1.0 else None, "twop": (fgm - tpm) / (fga - tpa) if fga - tpa >= 1.0 else None,
        "ftr": fta / fga if fga > 0.5 else 0.0, "ftp": ftm / fta if fta >= 1.0 else None,
        "reb": g("avgRebounds") / m, "ast": ast / m, "stl": g("avgSteals") / m, "blk": g("avgBlocks") / m, "tov": tov / m,
        "ato": ast / tov if tov > 0.2 else ast / 0.2,
    }
    return f


def gamescore(s):
    g = lambda k: float(s.get(k) or 0)
    return (g("avgPoints") + 0.4 * g("avgFieldGoalsMade") - 0.7 * g("avgFieldGoalsAttempted") - 0.4 * (g("avgFreeThrowsAttempted") - g("avgFreeThrowsMade"))
            + 0.5 * g("avgRebounds") + g("avgSteals") + 0.7 * g("avgAssists") + 0.7 * g("avgBlocks") - 0.4 * g("avgFouls") - g("avgTurnovers"))


class Pop:
    """Percentile lookups for one league-season population."""

    def __init__(self, feats):
        self.vals = {}
        for k, _ in FEATURES:
            v = sorted(x[k] for x in feats if x.get(k) is not None)
            self.vals[k] = v

    def pct(self, k, x):
        if x is None:
            return 0.2 if k in ("tpp",) else 0.5  # non-shooters sit low on three-point accuracy
        v = self.vals[k]
        if not v:
            return 0.5
        lo, hi = bisect.bisect_left(v, x), bisect.bisect_right(v, x)
        return ((lo + hi) / 2) / len(v)


def pct_profile(f, pop):
    return {k: pop.pct(k, f.get(k)) for k, _ in FEATURES}


def pos_group(pos, ht):
    p = (pos or "").upper()
    if "C" in p:
        return "C"
    if p in ("PG", "SG", "G"):
        return "G"
    if p in ("SF", "PF", "F", "GF", "FC"):
        return "F"
    return "C" if (ht or 0) >= 82 else "G" if (ht or 0) and ht <= 76 else "F"


def ht_str(h):
    return f"{int(h) // 12}'{int(round(h % 12))}\"" if h else ""


def distance(a, b, ha, hb, wa, wb):
    s = sum(w * (a[k] - b[k]) ** 2 for k, w in FEATURES) / WSUM
    style = math.sqrt(s)
    phys = 0.0
    if ha and hb:
        phys += ((ha - hb) / 3.0) ** 2 * 0.06
    if wa and wb:
        phys += ((wa - wb) / 30.0) ** 2 * 0.02
    return style + math.sqrt(phys)


# ---------------------------------------------------------------- explanation text
TRAITS = {  # key: (both-high sentence start, both-low sentence start)
    "pts": ("Both are go-to scorers", "Both play low-usage roles"),
    "tpa": ("Both are high-volume three-point shooters", "Neither shoots many threes"),
    "tpp": ("Both are knockdown shooters", None),
    "ftr": ("Both attack the rim and live at the free-throw line", "Neither gets to the line much"),
    "reb": ("Both are big-time rebounders", None),
    "ast": ("Both are playmakers who run the offense", None),
    "stl": ("Both are disruptive defenders with active hands", None),
    "blk": ("Both are rim protectors", None),
    "twop": ("Both are efficient finishers inside the arc", None),
    "ato": ("Both take care of the ball", None),
    "ftp": ("Both are automatic at the free-throw line", None),
}


def val_text(k, f, s, per):
    """Readable number for feature k: per-36/40 rates or percentages."""
    if k in ("pts", "reb", "ast", "stl", "blk", "tpa", "fga", "tov"):
        return f"{f[k] * per:.1f} {dict(pts='pts', reb='reb', ast='ast', stl='stl', blk='blk', tpa='3PA', fga='FGA', tov='TOV')[k]} per {per}"
    if k in ("tpp", "twop", "ftp"):
        return f"{(f[k] or 0) * 100:.1f}% {dict(tpp='from three', twop='on twos', ftp='FT')[k]}"
    if k == "ftr":
        return f"{f[k]:.2f} FT rate"
    if k == "tpar":
        return f"{f[k] * 100:.0f}% of shots from three"
    if k == "ato":
        return f"{f[k]:.1f} AST/TO"
    return ""


def ordinal_pct(p):
    n = max(1, min(99, int(round(p * 100))))
    suf = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf} percentile"


def tidy(t):
    """Fix double periods after names like 'Jr.' and stray spaces."""
    return re.sub(r"\.\.(\s|$)", r".\1", re.sub(r"\s{2,}", " ", t))


def explain(c, comp, cfg):
    """Headline modifier + shared-trait reasons + the key difference."""
    cp, pp = c["pct"], comp["pct"]
    cf, pf = c["f"], comp["f"]
    cname = comp["name"]
    clast = c["name"].split(" ")[-1] if c["name"] else "He"
    hd = (c["ht"] or 0) - (comp["ht"] or 0) if c["ht"] and comp["ht"] else 0
    # --- headline: the single most important difference
    mods = []
    if hd <= -3:
        mods.append((abs(hd) / 3.0 + 0.2, f"a smaller {cname}", f"Smaller frame: {ht_str(c['ht'])} vs {cname}'s {ht_str(comp['ht'])}, with the same style of game."))
    if hd >= 3:
        mods.append((abs(hd) / 3.0 + 0.2, f"a bigger {cname}", f"Bigger frame: {ht_str(c['ht'])} vs {cname}'s {ht_str(comp['ht'])}, with the same style of game."))
    d = lambda k: cp[k] - pp[k]
    if d("tpa") >= 0.3 and cp["tpp"] >= 0.45:
        mods.append((d("tpa") * 2, f"{cname} with a jumpshot", f"The difference is the jumper: {clast} takes {val_text('tpa', cf, 0, cfg['per_c'])} at {(cf['tpp'] or 0) * 100:.0f}%, vs {val_text('tpa', pf, 0, cfg['per_p'])} for {cname}."))
    if d("tpa") <= -0.3:
        mods.append((-d("tpa") * 1.6, f"{cname} without the three-point shot", f"The difference: {clast} rarely shoots threes ({cf['tpar'] * 100:.0f}% of shots) while {cname} took {pf['tpar'] * 100:.0f}% from deep."))
    if d("ast") >= 0.3:
        mods.append((d("ast") * 1.8, f"a more pass-first {cname}", f"More of a passer: {val_text('ast', cf, 0, cfg['per_c'])} vs {val_text('ast', pf, 0, cfg['per_p'])} for {cname}."))
    if d("ast") <= -0.35:
        mods.append((-d("ast") * 1.5, f"a score-first {cname}", f"Less of a passer: {val_text('ast', cf, 0, cfg['per_c'])} vs {val_text('ast', pf, 0, cfg['per_p'])} for {cname}."))
    if d("blk") >= 0.3:
        mods.append((d("blk") * 1.6, f"{cname} with more rim protection", f"Blocks more shots: {val_text('blk', cf, 0, cfg['per_c'])} vs {val_text('blk', pf, 0, cfg['per_p'])}."))
    if d("reb") >= 0.3:
        mods.append((d("reb") * 1.5, f"a glass-eating {cname}", f"Rebounds more: {val_text('reb', cf, 0, cfg['per_c'])} vs {val_text('reb', pf, 0, cfg['per_p'])}."))
    if d("ftr") >= 0.35:
        mods.append((d("ftr") * 1.4, f"{cname} who lives at the line", f"Gets to the line more: {cf['ftr']:.2f} FT rate vs {pf['ftr']:.2f}."))
    if d("pts") <= -0.4:
        mods.append((-d("pts") * 1.2, f"a lower-usage {cname}", f"Scores less of the offense: {val_text('pts', cf, 0, cfg['per_c'])} vs {val_text('pts', pf, 0, cfg['per_p'])}."))
    mods.sort(key=lambda x: -x[0])
    headline = mods[0][1] if mods else cname
    diff = tidy(mods[0][2]) if mods else ""
    # --- shared traits (both high, or both low), most extreme first
    shared = []
    for k, (hi, lo) in TRAITS.items():
        a, b = cp[k], pp[k]
        if k == "tpp" and (cf.get("tpp") is None or pf.get("tpp") is None):
            continue
        if a >= 0.72 and b >= 0.72:
            shared.append((min(a, b), f"{hi}: {val_text(k, cf, 0, cfg['per_c'])} ({ordinal_pct(a)} in {cfg['c_scope']}) vs {val_text(k, pf, 0, cfg['per_p'])} for {cname} ({ordinal_pct(b)} in {cfg['p_scope']} that season)."))
        elif lo and a <= 0.2 and b <= 0.2:
            shared.append((1 - max(a, b), f"{lo}: {val_text(k, cf, 0, cfg['per_c'])} vs {val_text(k, pf, 0, cfg['per_p'])}."))
    shared.sort(key=lambda x: -x[0])
    why = [tidy(s) for _, s in shared[:3]]
    if c["ht"] and comp["ht"] and abs(hd) <= 2:
        cw, pw = c.get("wt"), comp.get("wt")
        size = lambda h, w: ht_str(h) + (f", {int(w)} lbs" if w and cw and pw else "")
        why.append(f"Similar size: {size(c['ht'], cw)} vs {size(comp['ht'], pw)}.")
    if not why:
        why.append(f"Closest overall statistical profile among {cfg['pool_desc']}.")
    return headline, why, diff


def build(college_rows, pop_c, pool, cfg, heights):
    """college_rows: [{id, name, teamId, f, basis_key, basis}] ; pool: [{id,name,season,team,ht,wt,grp,f,pct,prom}]
    -> {teamId: {athleteId: result}}. Two passes: the second spreads comps out so no single pro becomes the default
    answer for hundreds of average players, and favors players commentators can name on air."""
    prepared = []
    for r in college_rows:
        ht, wt, pos = heights.get(r["id"], (None, None, None))
        grp = pos_group(pos or r.get("pos"), ht)
        c = {"name": r["name"], "ht": ht, "wt": wt, "f": r["f"], "pct": pct_profile(r["f"], pop_c[r["basis_key"]])}
        scored = []
        for p in pool:
            if ht and p["ht"] and abs(ht - p["ht"]) > 6:
                continue
            if grp == "G" and p["grp"] == "C" or grp == "C" and p["grp"] == "G":
                continue
            scored.append((distance(c["pct"], p["pct"], ht, p["ht"], wt, p["wt"]), p))
        scored.sort(key=lambda x: x[0])
        prepared.append((r, c, scored[:25]))
    rank = lambda dist, p, hub: dist + 0.14 * (1 - p.get("prom", 0.5)) + hub.get(p["id"], 0.0)
    hub = {}
    for _ in range(2):
        counts = {}
        for r, c, near in prepared:
            if near:
                best = min(near, key=lambda x: rank(x[0], x[1], hub))[1]
                counts[best["id"]] = counts.get(best["id"], 0) + 1
        fair = max(8, len(prepared) / max(1, len(pool)) * 2.5)
        for pid, n in counts.items():
            if n > fair:
                hub[pid] = hub.get(pid, 0.0) + 0.035 * math.log2(n / fair)
    out = {}
    for r, c, near in prepared:
        near = sorted(near, key=lambda x: rank(x[0], x[1], hub))
        comps = []
        for dist, p in near[:3]:
            headline, why, diff = explain(c, p, cfg)
            comps.append({"id": p["id"], "name": p["name"], "season": p["season"], "team": p["team"], "ht": ht_str(p["ht"]), "wt": int(p["wt"]) if p.get("wt") else None,
                          "sim": max(1, min(99, int(round(100 - dist * 160)))), "headline": headline, "why": why, "diff": diff})
        out.setdefault(r["teamId"], {})[r["id"]] = {"basis": r["basis"], "low": r.get("low", False), "comps": comps}
    return out


def parse_height(v):
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        m = re.match(r"(\d+)'\s*(\d+)", str(v))
        return int(m.group(1)) * 12 + int(m.group(2)) if m else None
