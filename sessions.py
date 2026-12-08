# sessions.py
"""Killzones (Paris), Silver Bullet, contexte du jour, régime de volatilité."""

import calendar, time
from bot_core import CONF_TF

def _last_sunday(year, month):
    last = calendar.monthrange(year, month)[1]
    return last - ((calendar.weekday(year, month, last) + 1) % 7)

def paris_offset(epoch):
    y = time.gmtime(epoch).tm_year
    start = calendar.timegm((y, 3, _last_sunday(y, 3), 1, 0, 0))
    end = calendar.timegm((y, 10, _last_sunday(y, 10), 1, 0, 0))
    return 2 if start <= epoch < end else 1

def paris_hour(epoch):
    t = time.gmtime(epoch + paris_offset(epoch) * 3600)
    return t.tm_hour + t.tm_min / 60.0

SESSIONS = {
    "forex": [("🌙 Asie", 2, 6), ("🇬🇧 Londres", 8, 11), ("🇺🇸 NY AM", 13, 16), ("🟡 London Close", 16, 18)],
    "indices": [("🌙 Asie", 2, 6), ("🇬🇧 Londres", 8, 11), ("🇺🇸 NY AM", 14.5, 17),
                ("🍽️ Lunch NY", 18, 19), ("🇺🇸 NY PM", 19.5, 22)],
}
SILVER_BULLET = [(9, 10), (16, 17), (20, 21)]

def get_session(epoch, grid="forex", sb_grids=("indices",)):
    if grid == "none": return "🕒 24/7", False
    h = paris_hour(epoch)
    sb = grid in sb_grids and any(a <= h < b for a, b in SILVER_BULLET)
    for name, a, b in SESSIONS.get(grid, SESSIONS["forex"]):
        if a <= h < b: return name, sb
    return "💤 Hors Killzone", sb

def zone_session(tf, epoch, grid, cfg):
    if tf in ("D1", "H4"): return "— (TF ≥ H4)", False
    return get_session(epoch, grid, tuple(cfg.get("silver_bullet_grids", ["indices"])))

def grid_of(cfg, sym):
    for m in cfg["markets"]:
        if m["symbol"] == sym: return m.get("session_grid", "forex")
    return "forex"

def asian_range(cs, a0, a1):
    w = [c for c in cs if a0 <= c["t"] < a1]
    return (max(c["h"] for c in w), min(c["l"] for c in w)) if len(w) >= 6 else None

def day_context(cd, d, now):
    """Manipulation d'Asie du jour (en heure Paris) : bon sens, sick & destroy, Asie anormale."""
    if not cd or not cd[0] or d not in ("bear", "bull"): return None
    cs = cd[0] + ([cd[1]] if cd[1] else [])
    off = paris_offset(now)
    p = time.gmtime(now + off * 3600)
    d0 = calendar.timegm((p.tm_year, p.tm_mon, p.tm_mday, 0, 0, 0)) - off * 3600
    a0, a1 = d0 + 2 * 3600, d0 + 6 * 3600
    today = asian_range(cs, a0, a1)
    if now < a1 or not today:
        return dict(level="mid", txt="Asie du jour absente ou en cours : contexte pas encore lisible")
    hi, lo = today
    after = [c for c in cs if c["t"] >= a1]
    took_h, took_l = any(c["h"] > hi for c in after), any(c["l"] < lo for c in after)
    prev = [r[0] - r[1] for r in (asian_range(cs, a0 - 86400 * k, a1 - 86400 * k) for k in range(1, 11)) if r]
    if len(prev) >= 3 and (hi - lo) > 1.5 * sorted(prev)[len(prev) // 2]:
        return dict(level="bad", txt="Asie anormalement active : journée dangereuse")
    if took_h and took_l:
        return dict(level="bad", txt="Asian High ET Low balayés (sick and destroy) : désordonné")
    good, bad = (took_h, took_l) if d == "bear" else (took_l, took_h)
    if good: return dict(level="good", txt=f"Manipulation dans le bon sens ({'Asian High' if d == 'bear' else 'Asian Low'} balayé)")
    if bad: return dict(level="bad", txt=f"Manipulation à contre-sens ({'Asian Low' if d == 'bear' else 'Asian High'} pris)")
    return dict(level="mid", txt="Pas encore de manipulation de l'Asie")

def vol_regime(cd):
    if not cd or len(cd[0]) < 100: return None
    cs = cd[0] + ([cd[1]] if cd[1] else [])
    rg = [c["h"] - c["l"] for c in cs]
    med = sorted(rg)[len(rg) // 2]
    if med <= 0: return None
    last = cd[0][-14:]
    ratio = (sum(c["h"] - c["l"] for c in last) / len(last)) / med
    spike = max(rg[-4:]) / med
    if ratio >= 2 or spike >= 5:
        return dict(level="bad", txt=f"Volatilité en pic (×{max(ratio, spike / 2):.1f})")
    if ratio >= 1.5 or spike >= 3.5:
        return dict(level="mid", txt=f"Volatilité élevée (×{max(ratio, spike / 2):.1f})")
    if ratio <= 0.5:
        return dict(level="mid", txt=f"Marché très calme (×{ratio:.1f})")
    return dict(level="good", txt=f"Volatilité normale (×{ratio:.1f})")

LEVEL_ICON = {"good": "✅", "mid": "🟡", "bad": "⛔", "na": "➖"}
LEVEL_ORDER = {"bad": 0, "mid": 1, "good": 2}
SESSION_RATING = {"🇬🇧 Londres": "good", "🇺🇸 NY AM": "good", "🇺🇸 NY PM": "good",
                  "🟡 London Close": "mid", "🌙 Asie": "mid", "🍽️ Lunch NY": "bad", "💤 Hors Killzone": "bad"}
SESSION_NOTE = {"good": "fenêtre où l'algorithme est actif",
                "mid": "volume plus faible, confirmation obligatoire",
                "bad": "à éviter pour entrer"}

def entry_quality(cfg, data, sym, d, epoch, now):
    grid = grid_of(cfg, sym)
    lines, lvl = [], "good"
    if grid == "none":
        lines.append("🕒 Marché synthétique 24/7 : pas de Killzone applicable")
    else:
        name, sb = get_session(epoch, grid, tuple(cfg.get("silver_bullet_grids", ["indices"])))
        lvl = SESSION_RATING.get(name, "mid")
        lines.append(f"⏰ {name}{' 🔫 Silver Bullet' if sb else ''} {LEVEL_ICON[lvl]} {SESSION_NOTE[lvl]}")
        ctx = day_context(data.get(sym, {}).get(CONF_TF), d, now)
        if ctx:
            lines.append(f"📅 {ctx['txt']} {LEVEL_ICON[ctx['level']]}")
            if LEVEL_ORDER[ctx["level"]] < LEVEL_ORDER[lvl]: lvl = ctx["level"]
    vr = vol_regime(data.get(sym, {}).get(CONF_TF))
    if vr:
        lines.append(f"📈 {vr['txt']} {LEVEL_ICON[vr['level']]}")
        if LEVEL_ORDER[vr["level"]] < LEVEL_ORDER[lvl]: lvl = vr["level"]
    elif grid == "none":
        return dict(level="na", lines=lines)
    lines.append({"good": "Verdict : ✅ FENÊTRE FAVORABLE",
                  "mid": "Verdict : 🟡 FENÊTRE MOYENNE, attends une clôture de confirmation",
                  "bad": "Verdict : ⛔ FENÊTRE À ÉVITER"}[lvl])
    return dict(level=lvl, lines=lines)
