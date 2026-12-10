# smc_engine.py
"""Moteur SMC : liquidité, sweep, MSS, FVG (H1/M30), Immediate Rebalance, OB, synchro H1+M30."""

from bisect import bisect_left
from bot_core import (GRAN, TFS, atr, swings, body, wicks, red, green, mirror,
                       hit_zone, fmt_p, dt_full, window_candles)
from sessions import zone_session

HIGH_T = {"EQH", "SH", "Asian High", "PDH"}
SWAP = {"EQH": "EQL", "EQL": "EQH", "SH": "SL", "SL": "SH",
        "Asian High": "Asian Low", "Asian Low": "Asian High", "PDH": "PDL", "PDL": "PDH"}

def conv(p, d): return p if d == "bear" else -p
def to_real(bot, top, d): return (bot, top) if d == "bear" else (-top, -bot)

def mk_pool(typ, price, tc, t, touches=1):
    return dict(type=typ, price=price, tc=tc, t=t,
                side="h" if typ in HIGH_T else "l",
                touches=max(1, int(touches)), sweep_t=None, pen=0.0)

def swing_pools(cs, gran, n, tol):
    H, L = swings(cs, n)
    pools = []
    for side, pts in (("h", H), ("l", L)):
        clusters = []
        for k, p in pts:
            attached = False
            for cl in reversed(clusters):
                if abs(p - cl["price"]) > tol: continue
                if side == "h":
                    lvl = max(cl["price"], p)
                    mid = max((cs[j]["h"] for j in range(cl["last"] + 1, k)), default=lvl)
                    ok = mid <= lvl + tol
                else:
                    lvl = min(cl["price"], p)
                    mid = min((cs[j]["l"] for j in range(cl["last"] + 1, k)), default=lvl)
                    ok = mid >= lvl - tol
                if ok:
                    cl["ks"].append(k); cl["price"] = lvl; cl["last"] = k; attached = True
                break
            if not attached: clusters.append(dict(ks=[k], price=p, last=k))
        for cl in clusters:
            tc = len(cl["ks"])
            typ = ("EQH" if side == "h" else "EQL") if tc >= 2 else ("SH" if side == "h" else "SL")
            kc = min(cl["last"] + n, len(cs) - 1)
            pools.append(mk_pool(typ, cl["price"], cs[kc]["t"] + gran, cs[cl["last"]]["t"], touches=tc))
    return pools

def asian_pools(m30):
    """Asian High/Low (02h-06h Paris). Définitifs après 06h."""
    from sessions import paris_offset
    days = {}
    for c in m30:
        off = paris_offset(c["t"])
        t = __import__("time").gmtime(c["t"] + off * 3600)
        if 2 <= t.tm_hour < 6:
            days.setdefault((t.tm_year, t.tm_mon, t.tm_mday), []).append(c)
    pools = []
    for _, cl in days.items():
        last = __import__("time").gmtime(cl[-1]["t"] + paris_offset(cl[-1]["t"]) * 3600)
        if len(cl) < 7 or not (last.tm_hour == 5 and last.tm_min == 30): continue
        tc = cl[-1]["t"] + GRAN["M30"]
        pools.append(mk_pool("Asian High", max(c["h"] for c in cl), tc, cl[-1]["t"], 1))
        pools.append(mk_pool("Asian Low", min(c["l"] for c in cl), tc, cl[-1]["t"], 1))
    return pools

def daily_pools(d1, keep=10):
    pools = []
    for c in d1[-keep:]:
        tc = c["t"] + GRAN["D1"]
        pools.append(mk_pool("PDH", c["h"], tc, c["t"], 1))
        pools.append(mk_pool("PDL", c["l"], tc, c["t"], 1))
    return pools

def mark_swept(cs, pools):
    ts = [c["t"] for c in cs]
    for p in pools:
        p["sweep_t"], p["pen"] = None, 0.0
        for j in range(bisect_left(ts, p["tc"]), len(cs)):
            c = cs[j]
            if p["side"] == "h" and c["h"] > p["price"]:
                p["sweep_t"], p["pen"] = c["t"], c["h"] - p["price"]; break
            if p["side"] == "l" and c["l"] < p["price"]:
                p["sweep_t"], p["pen"] = c["t"], p["price"] - c["l"]; break

def find_liquidity(cs, gran, cfg, m30=None, d1=None):
    tol = cfg.get("eq_tol_atr", 0.1) * atr(cs)
    pools = swing_pools(cs, gran, cfg.get("liq_swing_n", 3), tol)
    if m30: pools += asian_pools(m30)
    if d1: pools += daily_pools(d1)
    mark_swept(cs, pools)
    return sorted(pools, key=lambda p: p["price"])

def pool_score(p, min_pen):
    return p["pen"] + (p.get("touches", 1) - 1) * max(min_pen, 1e-9) * 1.5

def check_sweep(cs, fvg_idx, pools, min_pen, lookback=5):
    t0, t1 = cs[max(0, fvg_idx - lookback)]["t"], cs[fvg_idx]["t"]
    best = None
    for p in pools:
        if p["side"] != "h" or p["sweep_t"] is None: continue
        if p["type"] in ("Asian High", "Asian Low"): continue
        if not (t0 <= p["sweep_t"] <= t1) or p["pen"] < min_pen: continue
        if best is None or pool_score(p, min_pen) > pool_score(best, min_pen): best = p
    return best

def find_target(pools, ref_price, t_form):
    c = [p for p in pools if p["side"] == "l" and p["price"] < ref_price
         and p["tc"] <= t_form and (p["sweep_t"] is None or p["sweep_t"] > t_form)]
    if not c: return None
    return max(c, key=lambda p: (p.get("touches", 1) >= 2, p["price"]))

def pool_real(p, d):
    if p is None: return None
    r = dict(type=p["type"], price=p["price"], t=p["t"], touches=p.get("touches", 1))
    if p.get("sweep_t") is not None: r["sweep_t"] = p["sweep_t"]
    if d == "bull": r["type"], r["price"] = SWAP[p["type"]], -p["price"]
    return r

# ─── Immediate Rebalance ───
def is_immediate_rebalance(cs, fvg_idx, max_age=3):
    """Un FVG comblé dans les `max_age` bougies suivantes = pas exploitable."""
    if fvg_idx + 1 >= len(cs): return False
    bot, top = cs[fvg_idx]["h"], cs[fvg_idx - 2]["l"]
    if bot >= top: return False
    for c in cs[fvg_idx + 1 : fvg_idx + 1 + max_age]:
        if bot <= c["c"] <= top:
            return True
    return False

# ─── MSS réel ───
def detect_mss(cs, fvg_idx, lookback=30, swing_n=3):
    """Vrai MSS : la bougie impulsive clôture au-delà d'un swing majeur récent (en miroir)."""
    if fvg_idx < lookback or fvg_idx < 1: return False
    window = cs[max(0, fvg_idx - lookback):fvg_idx]
    H, _ = swings(window, swing_n)
    if not H: return False
    _, last_high_val = max(H, key=lambda x: x[0])
    return cs[fvg_idx - 1]["c"] > last_high_val

def has_mss_impulse(cs, idx, pools=None):
    c2, c3 = cs[idx - 1], cs[idx]
    imp = body(c2) >= wicks(c2) or body(c3) >= wicks(c3)
    if not imp: return False
    return detect_mss(cs, idx)

# ─── FVG imbriqué MTF ───
def detect_nested_fvg(z, data, d):
    """Vérifie si le FVG est imbriqué dans un FVG d'une TF supérieure."""
    for htf in TFS:
        if GRAN[htf] <= GRAN[z["tf"]]: continue
        dm = data.get(z["sym"], {}).get(htf)
        if not dm: continue
        cs = dm[0] if d == "bear" else mirror(dm[0])
        for f in fvgs(cs, "bear"):
            hbot, htop = to_real(f["bot"], f["top"], d)
            if z["bot"] >= hbot and z["top"] <= htop:
                return htf
    return None

# ─── Synchronisation H1 + M30 (FVG et OB) ───
def update_h1_m30_sync(zones, data):
    """Synchronise les zones H1 et M30 (FVG ou OB) situées au même niveau ou presque."""
    for z in zones:
        z["synced_with"] = []

    by_sym = {}
    for z in zones:
        if z.get("state") == "morte": continue
        if z.get("tf") in ("H1", "M30"):
            by_sym.setdefault(z["sym"], []).append(z)

    for sym, szs in by_sym.items():
        h1_list = [z for z in szs if z["tf"] == "H1"]
        m30_list = [z for z in szs if z["tf"] == "M30"]
        if not h1_list or not m30_list:
            continue
        m30_dm = data.get(sym, {}).get("M30")
        tol = 0.35 * atr(m30_dm[0]) if (m30_dm and m30_dm[0]) else 0.0

        for zh in h1_list:
            for zm in m30_list:
                if zh["dir"] != zm["dir"]:
                    continue
                # Chevauchement exact ou proximité très serrée (<= tol)
                overlaps = (zh["bot"] - tol) <= zm["top"] and (zh["top"] + tol) >= zm["bot"]
                if overlaps:
                    tag_m = f"M30 {zm['kind']} #{zm['id']}"
                    tag_h = f"H1 {zh['kind']} #{zh['id']}"
                    if tag_m not in zh["synced_with"]:
                        zh["synced_with"].append(tag_m)
                    if tag_h not in zm["synced_with"]:
                        zm["synced_with"].append(tag_h)

def fvgs(cs, kind):
    out = []
    for i in range(2, len(cs)):
        c1, c2, c3 = cs[i - 2], cs[i - 1], cs[i]
        if kind == "bear" and c3["h"] < c1["l"] and red(c2):
            out.append(dict(i=i, bot=c3["h"], top=c1["l"]))
        if kind == "bull" and c3["l"] > c1["h"] and green(c2):
            out.append(dict(i=i, bot=c1["h"], top=c3["l"]))
    return out

def auto_direction(cs, neutral=True):
    weak = (None, "neutre") if neutral else None
    H, L = swings(cs)
    if not H or not L: return weak or ("bull", "faible")
    close = cs[-1]["c"]
    if close < min(l[1] for l in L): return "bear", "structure"
    if close > max(h[1] for h in H): return "bull", "structure"
    if len(H) >= 2 and len(L) >= 2:
        if H[-1][1] < H[-2][1] and L[-1][1] < L[-2][1]: return "bear", "structure"
        if H[-1][1] > H[-2][1] and L[-1][1] > L[-2][1]: return "bull", "structure"
    return weak or (("bear" if close < cs[0]["c"] else "bull"), "faible")

def zkey(z):
    return f'{z["sym"]}|{z["tf"]}|{z["kind"]}|{z["dir"]}|{z["t"]}|{z["bot"]:.6g}|{z["top"]:.6g}'

def premium(z):
    f = z.get("fib50")
    if f is None: return None
    if z["dir"] == "bear":
        return "fav" if z["bot"] >= f else ("cheval" if z["top"] >= f else "defav")
    return "fav" if z["top"] <= f else ("cheval" if z["bot"] <= f else "defav")

def analyze_price_behavior(z, closed):
    post = [c for c in closed if c["t"] > z["ti"]]
    if len(post) < 2: return None
    recent = post[-6:]
    in_zone = [c for c in recent if hit_zone(z, c)]
    if len(in_zone) < 2: return None
    rw_fn = (lambda c: min(c["o"], c["c"]) - c["l"]) if z["dir"] == "bull" else (lambda c: c["h"] - max(c["o"], c["c"]))
    good_fn = green if z["dir"] == "bull" else red
    wr = sb = dc = 0
    for c in in_zone:
        b, rng = body(c), max(c["h"] - c["l"], 1e-9)
        rw = rw_fn(c)
        if b / rng <= 0.42: sb += 1
        if rw > b and rw >= 0.45 * rng: wr += 1
        if b > wicks(c) and good_fn(c): dc += 1
    if wr >= 2 and sb >= 2: return "absorption_hrlr"
    if dc >= 2: return "displacement"
    return None

# ─── Découverte (identique D1 / H4 / H1 / M30) ───
def discover(cs, tf, cfg, pools):
    if len(cs) < 20: return []
    gran = GRAN[tf]
    a = atr(cs)
    min_gap, min_pen = cfg["gap_atr"] * a, cfg.get("sweep_min_atr", 0.1) * a
    first = len(cs) - window_candles(tf, cfg)
    ir_age = cfg.get("immediate_rebalance_age", 3)
    price = cs[-1]["c"]
    out, cands = [], []

    for f in fvgs(cs, "bear"):
        i = f["i"]
        if f["top"] - f["bot"] < min_gap or i < first: continue
        if is_immediate_rebalance(cs, i, ir_age): continue

        sw = check_sweep(cs, i, pools, min_pen, cfg.get("sweep_lookback", 5))
        if not sw:
            if cfg.get("fvg_requires_sweep", True): continue
            untouched = all(c["h"] < f["bot"] for c in cs[i + 1:])
            if not (untouched or cs[i]["t"] >= cs[-1]["t"] - 2 * 86400): continue

        cands.append((f, sw))

    nosw = sorted((x for x in cands if not x[1]), key=lambda x: abs(x[0]["bot"] - price))[: cfg.get("fvg_no_sweep_max", 0)]
    keep = sorted([x for x in cands if x[1]] + nosw, key=lambda x: x[0]["i"])

    for f, sw in keep:
        i = f["i"]
        tgt = find_target(pools, f["bot"], cs[i]["t"] + gran)
        mss_imp = has_mss_impulse(cs, i, pools)

        s = i - 1
        while s - 1 >= 0 and red(cs[s - 1]): s -= 1
        idx, k = [], s - 1
        while k >= 0 and green(cs[k]) and len(idx) < 3: idx.append(k); k -= 1
        idx.reverse()
        start = idx[0] if idx else max(0, s - 1)
        leg_hi = max(c["h"] for c in cs[start:i + 1])
        leg_lo = min(c["l"] for c in cs[s:i + 1])

        fvg = dict(kind="FVG", bot=f["bot"], top=f["top"], t=cs[i]["t"], ti=cs[i]["t"],
                   leg_hi=leg_hi, leg_lo=leg_lo, swept=sw, target=tgt,
                   has_mss_imp=mss_imp, paired=False)
        out.append(fvg)

        ob = next((kk for kk in reversed(idx) if body(cs[kk]) >= wicks(cs[kk])), None)
        if ob is None or (not sw and cfg.get("ob_requires_sweep", True)): continue
        ob_bot, ob_top = min(cs[ob]["o"], cs[ob]["c"]), max(cs[ob]["o"], cs[ob]["c"])
        if cfg.get("ob_fvg_overlap", True) and not (ob_bot <= f["top"] and ob_top >= f["bot"]): continue
        fvg["paired"] = True
        out.append(dict(kind="OB", bot=ob_bot, top=ob_top, t=cs[ob]["t"], ti=cs[i]["t"],
                        leg_hi=leg_hi, leg_lo=leg_lo, swept=sw, target=tgt,
                        has_mss_imp=mss_imp, paired=True))
    return out

def build_rec(c, sym, tf, d, grid, cfg):
    bot, top = to_real(c["bot"], c["top"], d)
    rec = dict(kind=c["kind"], sym=sym, tf=tf, dir=d, t=c["t"], ti=c["ti"], bot=bot, top=top,
               has_mss_imp=bool(c.get("has_mss_imp")), synced_with=[])
    lo, hi = c["leg_lo"], c["leg_hi"]
    lvl = lambda r: conv(lo + r * (hi - lo), d)
    o1, o2 = lvl(cfg.get("ote_lo", 0.618)), lvl(cfg.get("ote_hi", 0.706))
    rec.update(start=conv(hi, d), fib50=lvl(0.5), ote=[min(o1, o2), max(o1, o2)],
               fib_touched=False, swept=pool_real(c["swept"], d),
               target=pool_real(c["target"], d), state="fraîche")
    if c.get("paired"): rec["pair"] = f"{sym}|{tf}|{d}|{c['ti']}"
    rec["session"], rec["is_sb"] = zone_session(tf, c["t"], grid, cfg)
    return rec

def htf_liquidity(z, cache, d, now):
    if z.get("state") == "morte" or z["dir"] != d: return None
    ref = z["top"] if d == "bear" else -z["bot"]
    cands = []
    for tf in TFS:
        if GRAN[tf] < GRAN[z["tf"]]: continue
        for p in cache.get((z["sym"], tf), []):
            if p["side"] != "h" or p["sweep_t"] is not None or p["tc"] > now or p["price"] <= ref: continue
            if p["type"] not in (("EQH", "EQL") if tf == z["tf"] else ("EQH", "EQL", "SH", "SL")): continue
            cands.append((p, tf))
    if not cands: return None
    multi = [x for x in cands if x[0].get("touches", 1) >= 2]
    chosen_p, chosen_tf = min(multi or cands, key=lambda x: x[0]["price"])
    r = pool_real(chosen_p, d)
    return dict(type=r["type"], price=r["price"], tf=chosen_tf, touches=chosen_p.get("touches", 1))