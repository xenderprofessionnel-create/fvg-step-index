#!/usr/bin/env python3
"""Bot Telegram : zones OB / FVG (SMC) avec liquidité, Killzones et cycle de vie strict.

v5.8.0 — intégration des critères de sélection FVG (HugoFX) :
  * verdict clair sur chaque FVG (✅ BON FVG / 🟡 FVG MOYEN / ❌ MAUVAIS FVG) ;
  * priorité aux FVG frais (jamais touchés) alignés au biais et en zone Discount/Premium (0.50) ;
  * pénalisation explicite des zones déjà touchées ou mal placées (contre-zone 0.50).
"""

import calendar
import datetime
from difflib import SequenceMatcher
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from bisect import bisect_left

WS_URL = "wss://api.derivws.com/trading/v1/options/ws/public"
GRAN = {"D1": 86400, "H4": 14400, "H1": 3600, "M30": 1800}
TFS = ["D1", "H4", "H1"]
CONF_TF = "M30"
ALL_TFS = TFS + [CONF_TF]
STATE_VERSION = 2
STATE_FILE = "bot_state.json"
CONFIG_FILE = "config.json"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", ""))
TZ_HOURS = float(os.environ.get("TZ_HOURS") or 0)

KIND_LABEL = {("FVG", "bear"): "SIBI", ("FVG", "bull"): "BISI", ("OB", "bear"): "OB", ("OB", "bull"): "OB"}
KIND_EMOJI = {"SIBI": "🔴", "BISI": "🔵", "OB": "🟣"}
DIR_WORDS = {
    "HAUSSIER": "bull", "HAUSSIERE": "bull", "HAUSSE": "bull", "ACHAT": "bull", "ACHETER": "bull", "LONG": "bull",
    "BAISSIER": "bear", "BAISSIERE": "bear", "BAISSE": "bear", "VENTE": "bear", "VENDRE": "bear", "SHORT": "bear",
    "AUTO": "auto", "AUTOMATIQUE": "auto",
}

CONFIG_DEFAULTS = {
    "bias_candles": {"D1": 30},
    "neutral_bias": True,
    "window_days": 30,
    "gap_atr": 0.2,
    "sweep_min_atr": 0.1,
    "sweep_lookback": 3,
    "eq_tol_atr": 0.1,
    "liq_swing_n": 3,
    "ob_fvg_overlap": True,
    "ob_requires_sweep": True,
    "fvg_requires_sweep": False,
    "fvg_no_sweep_max": 3,
    "ote_lo": 0.618,
    "ote_hi": 0.706,
    "silver_bullet_grids": ["indices"],
    "proximity_tf": {"D1": "H4", "H4": "H4", "H1": "H1"},
    "approach_atr": 1.0,
    "prox_pause_m30": 5,
    "prealert_gap_min": 30,
    "prealert_max_lines": 8,
    "prealert_silent": False,
    "revisit_cooldown_min": 60,
    "overshoot_cooldown_min": 90,
    "killzone_mute_bad": True,
}


# ───────────────────────── Outils & Temps ─────────────────────────
def fmt_p(x):
    a = abs(x)
    return f"{x:.2f}" if a >= 100 else (f"{x:.3f}" if a >= 10 else f"{x:.5f}")


def tz_label():
    return f"UTC{TZ_HOURS:+g}"


def hhmm(epoch):
    t = time.gmtime(epoch + TZ_HOURS * 3600)
    return f"{t.tm_hour:02d}:{t.tm_min:02d}"


def ddmm(epoch):
    t = time.gmtime(epoch + TZ_HOURS * 3600)
    return f"{t.tm_mday:02d}/{t.tm_mon:02d}"


def dt_full(epoch):
    """JJ/MM/AAAA HH:MM (UTC+x) dans le fuseau local de l'utilisateur."""
    t = time.gmtime(epoch + TZ_HOURS * 3600)
    return f"{t.tm_mday:02d}/{t.tm_mon:02d}/{t.tm_year} {t.tm_hour:02d}:{t.tm_min:02d} ({tz_label()})"


def strip_acc(s):
    return "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")


def norm_word(s):
    return re.sub(r"[^A-Z0-9]", "", strip_acc(str(s)).upper())


def fuzzy_match_word(word, candidates, min_ratio=0.76):
    """Retourne le meilleur candidat proche d'un mot (tolérance aux fautes de frappe)."""
    w = norm_word(word)
    if not w:
        return None
    if w in candidates:
        return w
    best_c, best_r = None, 0.0
    for c in candidates:
        c_norm = norm_word(c)
        if not c_norm:
            continue
        if abs(len(w) - len(c_norm)) > 3 and len(w) > 3:
            continue
        if len(w) >= 4 and c_norm.startswith(w[:4]):
            r = max(SequenceMatcher(None, w, c_norm).ratio(), 0.80)
        else:
            r = SequenceMatcher(None, w, c_norm).ratio()
        if r > best_r:
            best_c, best_r = c, r
    return best_c if best_r >= min_ratio else None


def _last_sunday(year, month):
    last = calendar.monthrange(year, month)[1]
    return last - ((calendar.weekday(year, month, last) + 1) % 7)


def paris_offset(epoch):
    """Décalage de Paris par rapport à UTC (1 h l'hiver, 2 h l'été, règle UE)."""
    y = time.gmtime(epoch).tm_year
    start = calendar.timegm((y, 3, _last_sunday(y, 3), 1, 0, 0))
    end = calendar.timegm((y, 10, _last_sunday(y, 10), 1, 0, 0))
    return 2 if start <= epoch < end else 1


def paris_hour(epoch):
    t = time.gmtime(epoch + paris_offset(epoch) * 3600)
    return t.tm_hour + t.tm_min / 60.0


SESSIONS = {
    "forex": [
        ("🌙 Asie", 2, 6),
        ("🇬🇧 Londres", 8, 11),
        ("🇺🇸 NY AM", 13, 16),
        ("🟡 London Close", 16, 18),
    ],
    "indices": [
        ("🌙 Asie", 2, 6),
        ("🇬🇧 Londres", 8, 11),
        ("🇺🇸 NY AM", 14.5, 17),
        ("🍽️ Lunch NY", 18, 19),
        ("🇺🇸 NY PM", 19.5, 22),
    ],
}
SILVER_BULLET = [(9, 10), (16, 17), (20, 21)]


def get_session(epoch, grid="forex", sb_grids=("indices",)):
    """(nom de session, is_silver_bullet) selon l'heure de Paris et la grille du marché."""
    if grid == "none":
        return "🕒 24/7", False
    h = paris_hour(epoch)
    sb = grid in sb_grids and any(a <= h < b for a, b in SILVER_BULLET)
    for name, a, b in SESSIONS.get(grid, SESSIONS["forex"]):
        if a <= h < b:
            return name, sb
    return "💤 Hors Killzone", sb


def zone_session(tf, epoch, grid, cfg):
    """La session n'a de sens que pour H1 et en dessous : D1/H4 couvrent plusieurs sessions."""
    if tf in ("D1", "H4"):
        return "— (TF ≥ H4)", False
    return get_session(epoch, grid, tuple(cfg.get("silver_bullet_grids", ["indices"])))


def window_candles(tf, cfg):
    return (86400 // GRAN[tf]) * cfg["window_days"]


def label(z):
    return KIND_LABEL[(z["kind"], z["dir"])]


def conf_tfs(zone_tf):
    """Timeframes qui confirment une zone (alertes de clôture)."""
    if zone_tf == "D1":
        return ["D1", "H4"]
    if zone_tf == "H4":
        return ["H4", "H1", "M30"]
    if zone_tf == "H1":
        return ["H1", "M30"]
    return []


def prox_tf(cfg, zone_tf):
    """Timeframe utilisé pour mesurer la proximité (différent des confirmations)."""
    return cfg.get("proximity_tf", {"D1": "H4", "H4": "H4", "H1": "H1"}).get(zone_tf, zone_tf)


def load_config():
    with open(CONFIG_FILE, encoding="utf-8") as fh:
        cfg = json.load(fh)
    for k, v in CONFIG_DEFAULTS.items():
        cfg.setdefault(k, v)
    return cfg


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            st = json.load(fh)
    except Exception:
        st = {}
    ver = st.get("version", 1)
    for k, v in (
        ("next_id", 1),
        ("zones", {}),
        ("tg_offset", 0),
        ("initialized", False),
        ("bias", {}),
        ("manual", {}),
        ("last_run", None),
        ("outbox", []),
        ("prealerts", True),
        ("last_prealert", 0),
        ("rules", []),
        ("tg_fail", {}),
    ):
        st.setdefault(k, v)
    if ver < STATE_VERSION:
        st["zones"] = {}
        st["initialized"] = False
    st["version"] = STATE_VERSION
    for zid in list(st["zones"].keys()):
        z = st["zones"][zid]
        if z.get("tf") not in TFS or z.get("kind") not in ("FVG", "OB"):
            del st["zones"][zid]
    return st


def prune_old_dead_zones(st, now, max_age_days=60):
    """Purge uniquement les zones mortes anciennes non référencées par une paire active."""
    active_pairs = {
        z.get("pair")
        for z in st["zones"].values()
        if z.get("pair") and z.get("state") != "morte"
    }
    cutoff = now - max_age_days * 86400
    for zid in list(st["zones"].keys()):
        z = st["zones"][zid]
        if z.get("state") == "morte" and z.get("t", 0) < cutoff:
            if not z.get("pair") or z.get("pair") not in active_pairs:
                del st["zones"][zid]


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(
            st,
            fh,
            ensure_ascii=False,
            default=lambda o: o.item() if hasattr(o, "item") else str(o),
        )


# ───────────────────────── Deriv & Telegram ─────────────────────────
class Deriv:
    def __init__(self):
        from websocket import create_connection

        self._create = create_connection
        self.ws = create_connection(WS_URL, timeout=25)

    def call(self, payload, expect):
        self.ws.send(json.dumps(payload))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("error"):
                raise RuntimeError(msg["error"].get("message"))
            if msg.get("msg_type") == expect:
                return msg

    def candles(self, symbol, tf, count):
        last = None
        for _ in range(3):
            try:
                res = self.call(
                    {
                        "ticks_history": symbol,
                        "adjust_start_time": 1,
                        "count": count,
                        "end": "latest",
                        "granularity": GRAN[tf],
                        "style": "candles",
                    },
                    "candles",
                )
                return [
                    dict(
                        t=int(c["epoch"]),
                        o=float(c["open"]),
                        h=float(c["high"]),
                        l=float(c["low"]),
                        c=float(c["close"]),
                    )
                    for c in res["candles"]
                ]
            except Exception as e:
                last = e
                time.sleep(2)
                try:
                    self.ws = self._create(WS_URL, timeout=25)
                except Exception:
                    pass
        raise RuntimeError(str(last))


class Telegram:
    def __init__(self):
        self.base = f"https://api.telegram.org/bot{TOKEN}/"

    def api(self, method, fields=None):
        last = None
        for _ in range(3):
            try:
                req = urllib.request.Request(
                    self.base + method,
                    data=urllib.parse.urlencode(fields or {}).encode(),
                )
                return json.loads(urllib.request.urlopen(req, timeout=40).read())
            except Exception as e:
                last = e
                time.sleep(2)
        raise last

    def send(self, text, buttons=None, silent=False):
        parts, cur = [], ""
        for line in text.split("\n"):
            if len(cur) + len(line) + 1 > 3800:
                parts.append(cur)
                cur = ""
            cur += line + "\n"
        parts.append(cur)
        for i, p in enumerate(parts):
            f = {"chat_id": CHAT_ID, "text": p.rstrip()}
            if silent:
                f["disable_notification"] = "true"
            if buttons and i == len(parts) - 1:
                f["reply_markup"] = json.dumps({"inline_keyboard": buttons})
            self.api("sendMessage", f)

    def updates(self, offset):
        r = self.api(
            "getUpdates",
            {
                "offset": offset,
                "timeout": 0,
                "allowed_updates": json.dumps(["message", "callback_query"]),
            },
        )
        return r.get("result", [])

    def answer(self, cb_id, text=""):
        try:
            self.api("answerCallbackQuery", {"callback_query_id": cb_id, "text": text})
        except Exception:
            pass


# ───────────────────────── Bougies & Confirmations ─────────────────────────
def mirror(cs):
    return [dict(t=c["t"], o=-c["o"], h=-c["l"], l=-c["h"], c=-c["c"]) for c in cs]


def body(c):
    return abs(c["c"] - c["o"])


def wicks(c):
    return (c["h"] - max(c["o"], c["c"])) + (min(c["o"], c["c"]) - c["l"])


def lower_wick(c):
    return min(c["o"], c["c"]) - c["l"]


def upper_wick(c):
    return c["h"] - max(c["o"], c["c"])


def red(c):
    return c["c"] < c["o"]


def green(c):
    return c["c"] > c["o"]


def atr(cs, n=14):
    r = [c["h"] - c["l"] for c in cs[-n:]]
    return sum(r) / len(r) if r else 0.0


def split(cs, gran, now):
    if cs and cs[-1]["t"] + gran > now:
        return cs[:-1], cs[-1]
    return cs, None


def swings(cs, n=2):
    H, L = [], []
    for k in range(n, len(cs) - n):
        if all(cs[k]["h"] > cs[j]["h"] for j in range(k - n, k + n + 1) if j != k):
            H.append((k, cs[k]["h"]))
        if all(cs[k]["l"] < cs[j]["l"] for j in range(k - n, k + n + 1) if j != k):
            L.append((k, cs[k]["l"]))
    return H, L


def conv(p, d):
    """Prix de l'espace « miroir » (biais bear) -> prix réel."""
    return p if d == "bear" else -p


def to_real(bot, top, d):
    return (bot, top) if d == "bear" else (-top, -bot)


def is_hammer_or_pinbar(c, direction):
    """Détecte un marteau (bull) ou une étoile filante / rejet (bear) sur une bougie réelle."""
    rng = c["h"] - c["l"]
    if rng <= 0:
        return False
    b = body(c)
    body_ratio = b / rng
    if direction == "bull":
        lw = lower_wick(c)
        uw = upper_wick(c)
        return (
            lw >= 0.55 * rng
            and body_ratio <= 0.35
            and uw <= 0.25 * rng
            and c["c"] >= c["l"] + 0.55 * rng
        )
    uw = upper_wick(c)
    lw = lower_wick(c)
    return (
        uw >= 0.55 * rng
        and body_ratio <= 0.35
        and lw <= 0.25 * rng
        and c["c"] <= c["h"] - 0.55 * rng
    )


def is_engulfing(prev_c, curr_c, direction):
    """Détecte une bougie qui avale la précédente (engulfing) dans le sens du biais."""
    if not prev_c or not curr_c:
        return False
    prev_lo, prev_hi = min(prev_c["o"], prev_c["c"]), max(prev_c["o"], prev_c["c"])
    curr_lo, curr_hi = min(curr_c["o"], curr_c["c"]), max(curr_c["o"], curr_c["c"])
    if direction == "bull":
        return (
            red(prev_c)
            and green(curr_c)
            and curr_lo <= prev_lo
            and curr_hi >= prev_hi
            and body(curr_c) > body(prev_c)
        )
    return (
        green(prev_c)
        and red(curr_c)
        and curr_hi >= prev_hi
        and curr_lo <= prev_lo
        and body(curr_c) > body(prev_c)
    )


def candle_signals(z, prev_c, curr_c, tf):
    """Indices de confirmation de bougie lorsque le prix touche ou clôture sur la zone."""
    if not hit_zone(z, curr_c):
        return []
    d = z["dir"]
    sigs = []
    if is_engulfing(prev_c, curr_c, d):
        sigs.append(f"bougie qui avale ({tf})")
    if is_hammer_or_pinbar(curr_c, d):
        sigs.append(("marteau" if d == "bull" else "étoile filante / rejet") + f" ({tf})")
    b = body(curr_c)
    w = wicks(curr_c)
    if b > w and ((d == "bull" and green(curr_c)) or (d == "bear" and red(curr_c))):
        sigs.append(f"impulsion franche ({tf})")
    ote = z.get("ote")
    if ote and ote[0] <= curr_c["h"] and curr_c["l"] <= ote[1]:
        sigs.append(f"réaction en OTE ({tf})")
    elif z.get("fib50") is not None:
        span = max(z["top"] - z["bot"], 1e-9)
        if abs(curr_c["c"] - z["fib50"]) <= 0.15 * span:
            sigs.append(f"réaction sur 0.50 ({tf})")
    return sigs


# ───────────────────────── Liquidité ─────────────────────────
HIGH_T = {"EQH", "SH", "Asian High", "PDH"}
SWAP = {
    "EQH": "EQL", "EQL": "EQH",
    "SH": "SL", "SL": "SH",
    "Asian High": "Asian Low", "Asian Low": "Asian High",
    "PDH": "PDL", "PDL": "PDH",
}


def mk_pool(typ, price, tc, t, touches=1):
    return dict(
        type=typ,
        price=price,
        tc=tc,
        t=t,
        side="h" if typ in HIGH_T else "l",
        touches=max(1, int(touches)),
        sweep_t=None,
        pen=0.0,
    )


def swing_pools(cs, gran, n, tol):
    """Swings regroupés : >=2 touches proches et niveau jamais transpercé entre elles = EQH/EQL, sinon SH/SL."""
    H, L = swings(cs, n)
    pools = []
    for side, pts in (("h", H), ("l", L)):
        clusters = []
        for k, p in pts:
            attached = False
            for cl in reversed(clusters):
                if abs(p - cl["price"]) > tol:
                    continue
                if side == "h":
                    lvl = max(cl["price"], p)
                    mid = max((cs[j]["h"] for j in range(cl["last"] + 1, k)), default=lvl)
                    ok = mid <= lvl + tol
                else:
                    lvl = min(cl["price"], p)
                    mid = min((cs[j]["l"] for j in range(cl["last"] + 1, k)), default=lvl)
                    ok = mid >= lvl - tol
                if ok:
                    cl["ks"].append(k)
                    cl["price"] = lvl
                    cl["last"] = k
                    attached = True
                break
            if not attached:
                clusters.append(dict(ks=[k], price=p, last=k))
        for cl in clusters:
            t_cnt = len(cl["ks"])
            typ = ("EQH" if side == "h" else "EQL") if t_cnt >= 2 else ("SH" if side == "h" else "SL")
            kc = min(cl["last"] + n, len(cs) - 1)
            pools.append(mk_pool(typ, cl["price"], cs[kc]["t"] + gran, cs[cl["last"]]["t"], touches=t_cnt))
    return pools


def asian_pools(m30):
    """Asian High/Low (02h-06h Paris). Définitifs seulement une fois la session terminée."""
    days = {}
    for c in m30:
        off = paris_offset(c["t"])
        t = time.gmtime(c["t"] + off * 3600)
        if 2 <= t.tm_hour < 6:
            days.setdefault((t.tm_year, t.tm_mon, t.tm_mday), []).append(c)
    pools = []
    for _, cl in days.items():
        last = time.gmtime(cl[-1]["t"] + paris_offset(cl[-1]["t"]) * 3600)
        if len(cl) < 7 or not (last.tm_hour == 5 and last.tm_min == 30):
            continue
        tc = cl[-1]["t"] + GRAN["M30"]
        pools.append(mk_pool("Asian High", max(c["h"] for c in cl), tc, cl[-1]["t"], touches=1))
        pools.append(mk_pool("Asian Low", min(c["l"] for c in cl), tc, cl[-1]["t"], touches=1))
    return pools


def daily_pools(d1, keep=10):
    """Previous Day High/Low (vidéo Kill Zones) pour les TF inférieurs à D1."""
    pools = []
    for c in d1[-keep:]:
        tc = c["t"] + GRAN["D1"]
        pools.append(mk_pool("PDH", c["h"], tc, c["t"], touches=1))
        pools.append(mk_pool("PDL", c["l"], tc, c["t"], touches=1))
    return pools


def mark_swept(cs, pools):
    """Pour chaque pool : 1re bougie APRÈS sa confirmation qui le perce (mèche ou corps)."""
    ts = [c["t"] for c in cs]
    for p in pools:
        p["sweep_t"], p["pen"] = None, 0.0
        for j in range(bisect_left(ts, p["tc"]), len(cs)):
            c = cs[j]
            if p["side"] == "h" and c["h"] > p["price"]:
                p["sweep_t"], p["pen"] = c["t"], c["h"] - p["price"]
                break
            if p["side"] == "l" and c["l"] < p["price"]:
                p["sweep_t"], p["pen"] = c["t"], p["price"] - c["l"]
                break


def find_liquidity(cs, gran, cfg, m30=None, d1=None):
    """Pools de liquidité sans information future (espace miroir si biais bull)."""
    tol = cfg.get("eq_tol_atr", 0.1) * atr(cs)
    pools = swing_pools(cs, gran, cfg.get("liq_swing_n", 3), tol)
    if m30:
        pools += asian_pools(m30)
    if d1:
        pools += daily_pools(d1)
    mark_swept(cs, pools)
    return sorted(pools, key=lambda p: p["price"])


def pool_score(p, min_pen):
    """Plus de touches = probabilité / attraction plus élevée, à pénétration valide."""
    touches = p.get("touches", 1)
    multi_bonus = (touches - 1) * max(min_pen, 1e-9) * 1.5
    return p["pen"] + multi_bonus


def check_sweep(cs, fvg_idx, pools, min_pen, lookback=3):
    """Un sweep = un HAUT structurel (espace miroir) déjà connu, percé (mèche ou corps), juste avant le FVG."""
    t0, t1 = cs[max(0, fvg_idx - lookback)]["t"], cs[fvg_idx]["t"]
    best = None
    for p in pools:
        if p["side"] != "h" or p["sweep_t"] is None:
            continue
        if p["type"] in ("Asian High", "Asian Low"):
            continue
        if not (t0 <= p["sweep_t"] <= t1) or p["pen"] < min_pen:
            continue
        if best is None or pool_score(p, min_pen) > pool_score(best, min_pen):
            best = p
    return best


def find_target(pools, ref_price, t_form):
    """Objectif = BAS (espace miroir) existant à la formation de la zone et pas encore récupéré."""
    c = [
        p
        for p in pools
        if p["side"] == "l"
        and p["price"] < ref_price
        and p["tc"] <= t_form
        and (p["sweep_t"] is None or p["sweep_t"] > t_form)
    ]
    if not c:
        return None
    return max(c, key=lambda p: (p.get("touches", 1) >= 2, p["price"]))


def pool_real(p, d):
    if p is None:
        return None
    r = dict(type=p["type"], price=p["price"], t=p["t"], touches=p.get("touches", 1))
    if p.get("sweep_t") is not None:
        r["sweep_t"] = p["sweep_t"]
    if d == "bull":
        r["type"], r["price"] = SWAP[p["type"]], -p["price"]
    return r


# ───────────────────────── Biais & FVG ─────────────────────────
def auto_direction(cs, neutral=True):
    weak = (None, "neutre") if neutral else None
    H, L = swings(cs)
    if not H or not L:
        return weak or ("bull", "faible")
    close = cs[-1]["c"]
    if close < min(l[1] for l in L):
        return "bear", "structure"
    if close > max(h[1] for h in H):
        return "bull", "structure"
    if len(H) >= 2 and len(L) >= 2:
        if H[-1][1] < H[-2][1] and L[-1][1] < L[-2][1]:
            return "bear", "structure"
        if H[-1][1] > H[-2][1] and L[-1][1] > L[-2][1]:
            return "bull", "structure"
    return weak or (("bear" if close < cs[0]["c"] else "bull"), "faible")


def fvgs(cs, kind):
    out = []
    for i in range(2, len(cs)):
        c1, c2, c3 = cs[i - 2], cs[i - 1], cs[i]
        if kind == "bear" and c3["h"] < c1["l"] and red(c2):
            out.append(dict(i=i, bot=c3["h"], top=c1["l"]))
        if kind == "bull" and c3["l"] > c1["h"] and green(c2):
            out.append(dict(i=i, bot=c1["h"], top=c3["l"]))
    return out


def zkey(z):
    return f'{z["sym"]}|{z["tf"]}|{z["kind"]}|{z["dir"]}|{z["t"]}|{z["bot"]:.6g}|{z["top"]:.6g}'


# ───────────────────────── Découverte des zones ─────────────────────────
def has_mss_impulse(cs, idx, pools):
    """Vérifie si la formation du FVG s'accompagne d'une impulsion franche et d'un swing récent cassé (miroir)."""
    c2, c3 = cs[idx - 1], cs[idx]
    imp = body(c2) >= wicks(c2) or body(c3) >= wicks(c3)
    ref_t = cs[idx]["t"]
    broke_l = any(
        p["side"] == "l" and p["tc"] <= ref_t and p["sweep_t"] is not None and p["sweep_t"] <= ref_t
        for p in pools
    )
    return bool(imp and broke_l)


def discover(cs, tf, cfg, pools):
    """Cherche UNIQUEMENT dans le sens du biais (espace miroir => toujours des FVG « bear »)."""
    if len(cs) < 20:
        return []
    gran = GRAN[tf]
    a = atr(cs)
    min_gap, min_pen = cfg["gap_atr"] * a, cfg.get("sweep_min_atr", 0.1) * a
    first = len(cs) - window_candles(tf, cfg)
    out, cands, price = [], [], cs[-1]["c"]
    for f in fvgs(cs, "bear"):
        i = f["i"]
        if f["top"] - f["bot"] < min_gap or i < first:
            continue
        sw = check_sweep(cs, i, pools, min_pen, cfg.get("sweep_lookback", 3))
        if not sw:
            if cfg.get("fvg_requires_sweep", False):
                continue
            untouched = all(c["h"] < f["bot"] for c in cs[i + 1 :])
            if not (untouched or cs[i]["t"] >= cs[-1]["t"] - 2 * 86400):
                continue
        cands.append((f, sw))
    nosw = sorted((x for x in cands if not x[1]), key=lambda x: abs(x[0]["bot"] - price))[
        : cfg.get("fvg_no_sweep_max", 3)
    ]
    keep = sorted([x for x in cands if x[1]] + nosw, key=lambda x: x[0]["i"])
    for f, sw in keep:
        i = f["i"]
        tgt = find_target(pools, f["bot"], cs[i]["t"] + gran)
        mss_imp = has_mss_impulse(cs, i, pools)
        s = i - 1
        while s - 1 >= 0 and red(cs[s - 1]):
            s -= 1
        idx, k = [], s - 1
        while k >= 0 and green(cs[k]) and len(idx) < 3:
            idx.append(k)
            k -= 1
        idx.reverse()
        start = idx[0] if idx else max(0, s - 1)
        leg_hi = max(c["h"] for c in cs[start : i + 1])
        leg_lo = min(c["l"] for c in cs[s : i + 1])
        fvg = dict(
            kind="FVG",
            bot=f["bot"],
            top=f["top"],
            t=cs[i]["t"],
            ti=cs[i]["t"],
            leg_hi=leg_hi,
            leg_lo=leg_lo,
            swept=sw,
            target=tgt,
            has_mss_imp=mss_imp,
            paired=False,
        )
        out.append(fvg)
        ob = next((kk for kk in reversed(idx) if body(cs[kk]) >= wicks(cs[kk])), None)
        if ob is None or (not sw and cfg.get("ob_requires_sweep", True)):
            continue
        ob_bot, ob_top = min(cs[ob]["o"], cs[ob]["c"]), max(cs[ob]["o"], cs[ob]["c"])
        if cfg.get("ob_fvg_overlap", True) and not (ob_bot <= f["top"] and ob_top >= f["bot"]):
            continue
        fvg["paired"] = True
        out.append(
            dict(
                kind="OB",
                bot=ob_bot,
                top=ob_top,
                t=cs[ob]["t"],
                ti=cs[i]["t"],
                leg_hi=leg_hi,
                leg_lo=leg_lo,
                swept=sw,
                target=tgt,
                has_mss_imp=mss_imp,
                paired=True,
            )
        )
    return out


def htf_liquidity(z, cache, d, now):
    """Liquidité non balayée au-delà de la zone : priorité aux touches multiples (forte attraction)."""
    if z.get("state") == "morte" or z["dir"] != d:
        return None
    ref = z["top"] if d == "bear" else -z["bot"]
    cands = []
    for tf in TFS:
        if GRAN[tf] < GRAN[z["tf"]]:
            continue
        for p in cache.get((z["sym"], tf), []):
            if p["side"] != "h" or p["sweep_t"] is not None or p["tc"] > now or p["price"] <= ref:
                continue
            if p["type"] not in (("EQH", "EQL") if tf == z["tf"] else ("EQH", "EQL", "SH", "SL")):
                continue
            cands.append((p, tf))
    if not cands:
        return None
    multi = [x for x in cands if x[0].get("touches", 1) >= 2]
    chosen_p, chosen_tf = min(multi or cands, key=lambda x: x[0]["price"])
    r = pool_real(chosen_p, d)
    return dict(
        type=r["type"],
        price=r["price"],
        tf=chosen_tf,
        touches=chosen_p.get("touches", 1),
    )


def build_rec(c, sym, tf, d, grid, cfg):
    """Convertit un candidat (espace miroir) en zone en prix RÉELS, avec fib, session, paire."""
    bot, top = to_real(c["bot"], c["top"], d)
    rec = dict(
        kind=c["kind"],
        sym=sym,
        tf=tf,
        dir=d,
        t=c["t"],
        ti=c["ti"],
        bot=bot,
        top=top,
        has_mss_imp=bool(c.get("has_mss_imp")),
    )
    lo, hi = c["leg_lo"], c["leg_hi"]
    lvl = lambda r: conv(lo + r * (hi - lo), d)
    o1, o2 = lvl(cfg.get("ote_lo", 0.618)), lvl(cfg.get("ote_hi", 0.706))
    rec.update(
        start=conv(hi, d),
        fib50=lvl(0.5),
        ote=[min(o1, o2), max(o1, o2)],
        fib_touched=False,
        swept=pool_real(c["swept"], d),
        target=pool_real(c["target"], d),
        state="fraîche",
    )
    if c.get("paired"):
        rec["pair"] = f"{sym}|{tf}|{d}|{c['ti']}"
    rec["session"], rec["is_sb"] = zone_session(tf, c["t"], grid, cfg)
    return rec


# ───────────────────────── Comportement Price Action (Absorption / HRLR) ─────────────────────────
def analyze_price_behavior(z, closed):
    """Analyse le comportement des bougies récentes après le retour sur la zone (prix réels)."""
    post = [c for c in closed if c["t"] > z["ti"]]
    if len(post) < 2:
        return None
    recent = post[-6:]
    in_zone = [c for c in recent if hit_zone(z, c)]
    if len(in_zone) < 2:
        return None
    rejection_wick = lower_wick if z["dir"] == "bull" else upper_wick
    good_candle = green if z["dir"] == "bull" else red
    wick_rej_count = 0
    small_body_count = 0
    disp_count = 0
    for c in in_zone:
        b = body(c)
        w = wicks(c)
        rw = rejection_wick(c)
        rng = max(c["h"] - c["l"], 1e-9)
        if b / rng <= 0.42:
            small_body_count += 1
        if rw > b and rw >= 0.45 * rng:
            wick_rej_count += 1
        if b > w and good_candle(c):
            disp_count += 1
    if wick_rej_count >= 2 and small_body_count >= 2:
        return "absorption_hrlr"
    if disp_count >= 2:
        return "displacement"
    return None


# ───────────────────────── Cycle de vie ─────────────────────────
def classify(z, price):
    """Position d'une clôture : 'out' (hors zone CONTRE le biais), 'sens' (au-delà dans le sens du biais), 'inside'."""
    if z["dir"] == "bear":
        if price > z["top"]:
            return "out"
        if price < z["bot"]:
            return "sens"
    else:
        if price < z["bot"]:
            return "out"
        if price > z["top"]:
            return "sens"
    return "inside"


def more_extreme(z, price, ref):
    return price < ref if z["dir"] == "bear" else price > ref


def hit_zone(z, c):
    return c["h"] >= z["bot"] and c["l"] <= z["top"]


def refresh_zone(z, closed, fm=None):
    """Recalcule l'état d'une zone depuis son historique (timeframe propre). Retourne le motif de mort ou None."""
    if z.get("state") == "morte":
        return None
    touched, out_streak, first, seq, out_dead, last = False, 0, None, False, False, None
    fib = z.get("fib50")
    tgt = dict(z["target"]) if z.get("target") else None
    fibt = bool(z.get("fib_touched"))
    for c in closed:
        if c["t"] <= z["ti"]:
            continue
        if hit_zone(z, c):
            touched = True
        if fib is not None and (
            (z["dir"] == "bear" and c["h"] >= fib) or (z["dir"] == "bull" and c["l"] <= fib)
        ):
            fibt = True
        if tgt and not tgt.get("hit") and (
            (z["dir"] == "bear" and c["l"] <= tgt["price"]) or (z["dir"] == "bull" and c["h"] >= tgt["price"])
        ):
            tgt["hit"] = True
        if not touched:
            continue
        side = classify(z, c["c"])
        last = side
        if side == "out":
            out_streak += 1
            first = None
            if out_streak >= 2:
                out_dead = True
        else:
            out_streak = 0
            if side == "sens":
                if first is None:
                    first = c["c"]
                elif more_extreme(z, c["c"], first):
                    seq = True
            else:
                first = None
    if fm:
        if hit_zone(z, fm):
            touched = True
        if fib is not None and (
            (z["dir"] == "bear" and fm["h"] >= fib) or (z["dir"] == "bull" and fm["l"] <= fib)
        ):
            fibt = True
    z["fib_touched"] = fibt
    if tgt is not None:
        z["target"] = tgt
    dead = None
    if z.get("pair"):
        if z["kind"] == "FVG" and seq:
            dead = "2 clôtures au-delà du FVG dans le sens du biais (FVG+OB)"
        if z["kind"] == "OB" and out_dead:
            dead = "2 clôtures hors de l'OB contre le biais (FVG+OB)"
    elif out_dead:
        dead = "2 clôtures consécutives hors de la zone contre le biais"
    elif seq:
        dead = "séquence complète validée"
    if dead:
        return dead
    z["state"] = "fraîche" if not touched else ("cassée" if last == "out" else "touchée")
    if z["state"] == "touchée" and not z.get("visits"):
        z["visits"] = 1
    z["behavior"] = analyze_price_behavior(z, closed) if touched else None
    return None


def kill(st, dead):
    """Marque les zones mortes (oubliées à jamais) ; une paire FVG+OB meurt toujours ensemble."""
    pairs = set()
    for zid, reason in dead.items():
        z = st["zones"].get(zid)
        if not z:
            continue
        z["state"], z["ignored"], z["dead_reason"] = "morte", True, reason
        if z.get("pair"):
            pairs.add(z["pair"])
    for z in st["zones"].values():
        if z.get("pair") in pairs and z.get("state") != "morte":
            z["state"], z["ignored"], z["dead_reason"] = "morte", True, "zone jumelle (FVG+OB) invalidée"


def contact_update(z, m30, since):
    cl, fm = m30
    inside, entered = z.get("inside", False), None
    for c in cl + ([fm] if fm else []):
        if c["t"] + GRAN[CONF_TF] <= since:
            continue
        hit = hit_zone(z, c)
        if hit and not inside and entered is None:
            entered = c["t"]
        inside = hit
    z["inside"] = inside
    return entered


def overshoot_update(cfg, z, m30, since, now):
    """Détecte quand le prix dépasse le côté opposé au sens du biais (vers une liquidité supérieure)."""
    cl, fm = m30
    cd_sec = cfg.get("overshoot_cooldown_min", 90) * 60
    last_os = z.get("last_overshoot_t", 0)
    for c in cl + ([fm] if fm else []):
        if c["t"] + GRAN[CONF_TF] <= since:
            continue
        crossed = (z["dir"] == "bear" and c["h"] > z["top"]) or (z["dir"] == "bull" and c["l"] < z["bot"])
        if crossed and now - last_os >= cd_sec:
            z["last_overshoot_t"] = now
            return c["t"]
    return None


def register_entry(cfg, z, entered_t, now, touches):
    z["visits"] = z.get("visits", 0) + 1
    if now - z.get("last_alert_t", 0) >= cfg["revisit_cooldown_min"] * 60:
        z["last_alert_t"], z["touch_t"], z["watch"] = now, entered_t, True
        touches.append(str(z["id"]))


def _default_tf_conf(z, closed):
    return dict(
        cur=closed[-1]["t"] if closed else 0,
        first=None,
        inside=False,
        done=False,
        touched=z.get("state") != "fraîche",
        hrlr_warned=False,
        seen_sigs=[],
    )


def init_conf(z, data):
    """Chaque timeframe de confirmation a son propre état et son propre curseur (on part du présent)."""
    z["conf"] = {}
    for tf in conf_tfs(z["tf"]):
        dm = data.get(z["sym"], {}).get(tf)
        closed = dm[0] if dm else []
        z["conf"][tf] = _default_tf_conf(z, closed)


def check_confirmations(z, data, alerts):
    """Alertes de clôture et signaux de bougies, par timeframe, dans l'ordre chronologique."""
    zone_closed = data.get(z["sym"], {}).get(z["tf"], ([], None))[0]
    for tf in conf_tfs(z["tf"]):
        dm = data.get(z["sym"], {}).get(tf)
        if not dm or not dm[0]:
            continue
        ordered = sorted(dm[0], key=lambda x: x["t"])
        conf_map = z.setdefault("conf", {})
        cs_ = conf_map.get(tf)
        if cs_ is None:
            cs_ = _default_tf_conf(z, ordered)
            conf_map[tf] = cs_
            continue
        seen_sigs = set(cs_.get("seen_sigs", []))
        beh_src = zone_closed or ordered
        for idx, c in enumerate(ordered):
            if c["t"] <= cs_["cur"]:
                continue
            cs_["cur"] = c["t"]
            prev_c = ordered[idx - 1] if idx > 0 else None
            if hit_zone(z, c):
                cs_["touched"] = True
            if not cs_["touched"]:
                continue
            for sig in candle_signals(z, prev_c, c, tf):
                key_sig = f"{c['t']}|{sig}"
                if key_sig not in seen_sigs:
                    seen_sigs.add(key_sig)
                    alerts.append((str(z["id"]), sig))
            side = classify(z, c["c"])
            if side == "inside":
                cs_["first"], cs_["done"] = None, False
                if not cs_["inside"]:
                    alerts.append((str(z["id"]), f"clôture à l'intérieur ({tf})"))
                    cs_["inside"] = True
                if not cs_.get("hrlr_warned") and analyze_price_behavior(z, beh_src) == "absorption_hrlr":
                    cs_["hrlr_warned"] = True
                    alerts.append(
                        (
                            str(z["id"]),
                            f"absorption / longues mèches + petits corps ({tf} — montée/descente lente HRLR, SL large recommandé)",
                        )
                    )
            elif side == "sens":
                cs_["inside"] = False
                if not cs_.get("hrlr_warned") and analyze_price_behavior(z, beh_src) == "absorption_hrlr":
                    cs_["hrlr_warned"] = True
                    alerts.append(
                        (
                            str(z["id"]),
                            f"absorption / longues mèches + petits corps ({tf} — montée/descente lente HRLR, SL large recommandé)",
                        )
                    )
                if cs_["first"] is None:
                    cs_["first"] = c["c"]
                    alerts.append((str(z["id"]), f"1re clôture dans le sens ({tf})"))
                elif not cs_["done"] and more_extreme(z, c["c"], cs_["first"]):
                    cs_["done"] = True
                    alerts.append((str(z["id"]), f"séquence complète validée ({tf})"))
            else:
                cs_["inside"], cs_["first"], cs_["done"] = False, None, False
        cs_["seen_sigs"] = sorted(seen_sigs)[-100:]


# ───────────────────────── Règles persistantes ─────────────────────────
def compute_ignored(z, rules):
    """Source de vérité unique : le dernier événement chronologique (règle de masse OU décision manuelle) gagne."""
    ign, best = False, -1
    for r in rules:
        if zone_matches(z, r["filter"]) and r["time"] >= best:
            ign, best = (r["action"] == "ignore"), r["time"]
    m = z.get("manual")
    if m and m["t"] >= best:
        ign = m["a"] == "ignore"
    return ign


def apply_rules_to_zone(z, rules):
    return compute_ignored(z, rules)


def reapply_rules(st):
    for z in st["zones"].values():
        if z.get("state") == "morte":
            continue
        z["ignored"] = compute_ignored(z, st["rules"])


def set_manual(st, z, action, now):
    z["manual"] = {"a": action, "t": now}
    z["ignored"] = compute_ignored(z, st["rules"])


# ───────────────────────── Analyse ─────────────────────────
def direction_of(cfg, st, sym, dm):
    man = st["manual"].get(sym)
    if man:
        return man, "manuel"
    return auto_direction(dm["D1"][0][-cfg["bias_candles"]["D1"] :], cfg.get("neutral_bias", True))


def local_day_start(y, m, d):
    return calendar.timegm((y, m, d, 0, 0, 0)) - int(round(TZ_HOURS * 3600))


def recent_cutoff(now):
    """Minuit local d'hier : on garde les zones d'aujourd'hui et d'hier (jours calendaires)."""
    loc = time.gmtime(now + TZ_HOURS * 3600)
    return local_day_start(loc.tm_year, loc.tm_mon, loc.tm_mday) - 86400


def is_recent(z, now):
    return z["t"] >= recent_cutoff(now)


def live(st, z, now):
    if z.get("ignored") or z.get("state") == "morte":
        return False
    if z.get("state") == "cassée" and not is_recent(z, now):
        return False
    return True


def analyse(cfg, st, data, now):
    new_ids, touches, alerts, overshoots = [], [], [], []
    since = st["last_run"] or (now - 3600)

    for m in cfg["markets"]:
        sym, dm = m["symbol"], data.get(m["symbol"], {})
        if not all(tf in dm for tf in ALL_TFS):
            st["bias"][sym] = {"dir": None, "src": "données indisponibles"}
            continue
        d, src = direction_of(cfg, st, sym, dm)
        st["bias"][sym] = {"dir": d, "src": src}

    dead = {}
    for zid, z in st["zones"].items():
        if z.get("ignored") or z.get("state") == "morte":
            continue
        if z.get("state") == "cassée" and not is_recent(z, now):
            dead[zid] = "ancienne zone cassée expirée"
            continue
        dm = data.get(z["sym"], {}).get(z["tf"])
        if dm:
            r = refresh_zone(z, dm[0], dm[1])
            if r:
                dead[zid] = r

    index = {zkey(z): zid for zid, z in st["zones"].items()}
    created, new_dead, pcache = [], {}, {}
    for m in cfg["markets"]:
        sym = m["symbol"]
        d = st["bias"].get(sym, {}).get("dir")
        if not d:
            continue
        dm = data[sym]
        m30f = dm[CONF_TF][0] if d == "bear" else mirror(dm[CONF_TF][0])
        d1f = dm["D1"][0] if d == "bear" else mirror(dm["D1"][0])
        grid = m.get("session_grid", "forex")
        for tf in TFS:
            closed, fm = dm[tf]
            cs = closed if d == "bear" else mirror(closed)
            if len(cs) < 20:
                continue
            pools = find_liquidity(cs, GRAN[tf], cfg, m30f, d1f if tf != "D1" else None)
            pcache[(sym, tf)] = pools
            for c in discover(cs, tf, cfg, pools):
                rec = build_rec(c, sym, tf, d, grid, cfg)
                key = zkey(rec)
                if key in index:
                    continue
                rec.update(id=st["next_id"], seen=now, ignored=False)
                zid = str(rec["id"])
                r = refresh_zone(rec, closed, fm)
                if r:
                    new_dead[zid] = r
                init_conf(rec, data)
                st["zones"][zid] = rec
                index[key] = zid
                created.append(zid)
                st["next_id"] += 1

    done = set(created)
    for zid, z in st["zones"].items():
        if zid in done or z.get("ignored") or z.get("state") == "morte":
            continue
        m30 = data.get(z["sym"], {}).get(CONF_TF)
        if m30 and zid not in dead:
            entered = contact_update(z, m30, since)
            if entered:
                register_entry(cfg, z, entered, now, touches)
            os_t = overshoot_update(cfg, z, m30, since, now)
            if os_t:
                overshoots.append((zid, os_t))
        check_confirmations(z, data, alerts)

    kill(st, dead)
    kill(st, new_dead)
    reapply_rules(st)
    for z in st["zones"].values():
        d = st["bias"].get(z["sym"], {}).get("dir")
        if d and (z["sym"], z["tf"]) in pcache:
            z["above_liq"] = htf_liquidity(z, pcache, d, now)

    stale_dead = {}
    for zid in created:
        z = st["zones"][zid]
        if z.get("ignored") or z.get("state") == "morte":
            continue
        m30 = data.get(z["sym"], {}).get(CONF_TF)
        entered = contact_update(z, m30, since) if m30 else None
        if z.get("state") == "fraîche" or is_recent(z, now) or entered:
            if entered:
                register_entry(cfg, z, entered, now, touches)
            else:
                new_ids.append(zid)
        else:
            stale_dead[zid] = "déjà touchée avant d'être vue"
    if stale_dead:
        kill(st, stale_dead)

    return new_ids, touches, alerts, overshoots


# ───────────────────────── Messages & Proximité ─────────────────────────
def names(cfg):
    return {m["symbol"]: m.get("short", m["name"]) for m in cfg["markets"]}


def dir_text(d):
    return "▼ baissier" if d == "bear" else ("▲ haussier" if d == "bull" else "⚪ neutre")


def premium(z):
    f = z.get("fib50")
    if f is None:
        return None
    if z["dir"] == "bear":
        return "fav" if z["bot"] >= f else ("cheval" if z["top"] >= f else "defav")
    return "fav" if z["top"] <= f else ("cheval" if z["bot"] <= f else "defav")


def prem_tag(z):
    p, ote = premium(z), z.get("ote")
    if ote and z["bot"] <= ote[1] and z["top"] >= ote[0]:
        return "💎 OTE"
    if p == "fav":
        return "✔ zone ≥0.50"
    if p == "cheval":
        return "◐ à cheval sur le 0.50"
    return "⚠ côté défavorable (<0.50)" if p == "defav" else ""


def fvg_evaluation(z):
    """Évalue clairement si un FVG/OB est BON, MOYEN ou MAUVAIS selon les critères HugoFX + SMC."""
    visits = z.get("visits", 0)
    is_fresh = z.get("state") == "fraîche" and visits == 0
    p = premium(z)
    has_sweep = bool(z.get("swept"))
    has_imp = bool(z.get("has_mss_imp"))
    reasons = []

    if is_fresh:
        reasons.append("1re touche (jamais touché)")
    else:
        reasons.append(f"déjà touché {max(1, visits)}× (moins fiable)")

    if p == "fav":
        reasons.append("Discount (bull)" if z["dir"] == "bull" else "Premium (bear)")
    elif p == "cheval":
        reasons.append("à cheval sur 0.50")
    elif p == "defav":
        reasons.append("mauvaise zone (Premium pour bull / Discount pour bear)")

    if has_sweep:
        reasons.append("liquidité balayée")
    elif has_imp:
        reasons.append("impulsion/MSS")

    if not is_fresh or p == "defav":
        if not is_fresh and p == "defav":
            verdict = "❌ MAUVAIS FVG (déjà touché + zone défavorable)"
        elif p == "defav":
            verdict = "❌ MAUVAIS FVG (mauvaise zone vs 0.50 — faible R:R)"
        else:
            verdict = "🟡 FVG MOYEN (déjà touché — privilégier la 1re touche)"
    elif p == "fav" and (has_sweep or has_imp or z.get("pair")):
        verdict = "✅ BON FVG (frais + bonne zone + structure)"
    elif p == "fav":
        verdict = "✅ BON FVG (frais + bonne zone)"
    else:
        verdict = "🟡 FVG MOYEN (frais, à surveiller)"

    return verdict, reasons


def confluence_score(z):
    """Score de confluence sur 5 points (purement informatif, sans filtrer les alertes push)."""
    score = 0
    if z.get("state") == "fraîche" and z.get("visits", 0) == 0:
        score += 1
    if z.get("swept"):
        score += 1
    p = premium(z)
    if z.get("pair") or p == "fav":
        score += 1
    elif p == "cheval":
        score += 0.5
    if z.get("has_mss_imp"):
        score += 1
    al = z.get("above_liq")
    if not (al and al.get("touches", 1) >= 2):
        score += 1
    return round(score, 1)


def invalidation_level(z):
    """Niveau d'invalidation logique juste au-delà de la zone."""
    span = max(z["top"] - z["bot"], 1e-6)
    pad = 0.1 * span
    return (z["top"] + pad) if z["dir"] == "bear" else (z["bot"] - pad)


def state_tag(z):
    stt = z.get("state")
    if stt == "morte":
        return "☠️ morte"
    if stt == "cassée":
        return "✖ cassée (inversion polarité possible)"
    if stt == "touchée":
        return f"○ touchée {z.get('visits', 1)}×"
    return "● fraîche"


def zone_line(z):
    sc = confluence_score(z)
    verdict, reasons = fvg_evaluation(z)
    s = f'{KIND_EMOJI[label(z)]} {label(z)} {z["tf"]} #{z["id"]} : {fmt_p(z["bot"])}–{fmt_p(z["top"])} · {verdict} · ⭐ {sc}/5'
    s += f"\n   ↳ Critères : {' | '.join(reasons)}"
    if "fib50" in z:
        s += f' · 0.50={fmt_p(z["fib50"])}' + ("✓" if z.get("fib_touched") else "○")
    if z.get("ote"):
        s += f' · OTE {fmt_p(z["ote"][0])}–{fmt_p(z["ote"][1])}'
    s += f' · SL {fmt_p(invalidation_level(z))}'
    t = prem_tag(z)
    if t:
        s += f" · {t}"
    if z.get("has_mss_imp"):
        s += " · ⚡ MSS/impulsion"
    beh = z.get("behavior")
    if beh == "absorption_hrlr":
        s += " · 🕯️ Absorption/HRLR (mèches + petits corps)"
    elif beh == "displacement":
        s += " · 🚀 Impulsion franche (LRLR)"
    sb = " 🔫 Silver Bullet" if z.get("is_sb") else ""
    s += f' · {z.get("session", "—")}{sb}'
    s += f' · formée {dt_full(z["t"])} · {state_tag(z)}'
    if z.get("pair"):
        s += " · 🔗 FVG+OB"
    sw, tg = z.get("swept"), z.get("target")
    if sw:
        tch = sw.get("touches", 1)
        s += f'\n💧 Liquidité chassée : {sw["type"]} ({tch} touche{"s" if tch > 1 else ""}) à {fmt_p(sw["price"])}'
        if sw.get("sweep_t"):
            s += f' ({dt_full(sw["sweep_t"])})'
    elif z["kind"] == "FVG":
        s += "\n💧 Aucune liquidité balayée juste avant (FVG moins fiable)"
    al = z.get("above_liq")
    if al:
        tch = al.get("touches", 1)
        attr = "forte attraction" if tch >= 2 else "liquidité"
        s += (
            f'\n⚠️ {al["type"]} {al["tf"]} ({tch} touche{"s" if tch > 1 else ""} — {attr}) '
            f'non balayé à {fmt_p(al["price"])} {"au-dessus" if z["dir"] == "bear" else "en dessous"} : '
            f'le prix peut aller le chercher avant de réagir'
        )
    if tg:
        s += f'\n🎯 Cible (TP) : {tg["type"]} à {fmt_p(tg["price"])}' + (" ✔ déjà atteinte" if tg.get("hit") else "")
    return s


def by_market(cfg, st, zs, head=""):
    nm, out, cur = names(cfg), [], None
    for z in zs:
        if z["sym"] != cur:
            cur = z["sym"]
            if out:
                out.extend(["", ""])
            out.append(f'{head}{nm[cur]} — {dir_text(st["bias"].get(cur, {}).get("dir"))}')
        out.append(zone_line(z))
        out.append("")
    return "\n".join(out).strip()


def touch_msg(cfg, z, reason):
    return f"🎯 CONFIRMATION — {names(cfg)[z['sym']]}\n{zone_line(z)}\n{reason}"


def overshoot_msg(cfg, z, os_t):
    al = z.get("above_liq")
    side_txt = "au-dessus de la zone" if z["dir"] == "bear" else "en dessous de la zone"
    extra = ""
    if al:
        tch = al.get("touches", 1)
        extra = f"\n🧲 Aimant potentiel : {al['type']} {al['tf']} ({tch} touche{'s' if tch > 1 else ''}) à {fmt_p(al['price'])}"
    return (
        f"↗️ DÉPASSEMENT DE ZONE — {names(cfg)[z['sym']]}\n"
        f"{zone_line(z)}\n"
        f"Le prix a dépassé le bord {side_txt} ({dt_full(os_t)}) sans 2 clôtures invalidentes : "
        f"il peut aller chercher une liquidité supérieure avant de revenir.{extra}"
    )


# ───────────────────────── Qualité du moment : Killzone + contexte du jour ─────────────────────────
LEVEL_ICON = {"good": "✅", "mid": "🟡", "bad": "⛔", "na": "➖"}
LEVEL_ORDER = {"bad": 0, "mid": 1, "good": 2}
SESSION_RATING = {
    "🇬🇧 Londres": "good",
    "🇺🇸 NY AM": "good",
    "🇺🇸 NY PM": "good",
    "🟡 London Close": "mid",
    "🌙 Asie": "mid",
    "🍽️ Lunch NY": "bad",
    "💤 Hors Killzone": "bad",
}
SESSION_NOTE = {
    "good": "fenêtre où l'algorithme est actif",
    "mid": "volume plus faible, confirmation obligatoire",
    "bad": "à éviter pour entrer",
}


def grid_of(cfg, sym):
    for m in cfg["markets"]:
        if m["symbol"] == sym:
            return m.get("session_grid", "forex")
    return "forex"


def asian_range(cs, a0, a1):
    w = [c for c in cs if a0 <= c["t"] < a1]
    return (max(c["h"] for c in w), min(c["l"] for c in w)) if len(w) >= 6 else None


def day_context(cd, d, now):
    """Contexte du jour en heure de Paris : la manipulation d'Asie a-t-elle eu lieu dans le bon sens ?"""
    if not cd or not cd[0] or d not in ("bear", "bull"):
        return None
    cs = cd[0] + ([cd[1]] if cd[1] else [])
    off_now = paris_offset(now)
    p = time.gmtime(now + off_now * 3600)
    d0 = calendar.timegm((p.tm_year, p.tm_mon, p.tm_mday, 0, 0, 0)) - off_now * 3600
    a0, a1 = d0 + 2 * 3600, d0 + 6 * 3600
    today = asian_range(cs, a0, a1)
    if now < a1 or not today:
        return dict(level="mid", txt="Asie du jour absente ou en cours : contexte pas encore lisible")
    hi, lo = today
    after = [c for c in cs if c["t"] >= a1]
    took_h, took_l = any(c["h"] > hi for c in after), any(c["l"] < lo for c in after)
    prev = [r[0] - r[1] for r in (asian_range(cs, a0 - 86400 * k, a1 - 86400 * k) for k in range(1, 11)) if r]
    if len(prev) >= 3 and (hi - lo) > 1.5 * sorted(prev)[len(prev) // 2]:
        return dict(level="bad", txt="Asie anormalement active : journée dangereuse (stops chassés, TP esquivés)")
    if took_h and took_l:
        return dict(level="bad", txt="Asian High ET Low balayés (« sick and destroy ») : journée désordonnée, évite")
    good_sweep, bad_sweep = (took_h, took_l) if d == "bear" else (took_l, took_h)
    if good_sweep:
        return dict(
            level="good",
            txt=f"Manipulation dans le bon sens ({'Asian High' if d == 'bear' else 'Asian Low'} balayé)",
        )
    if bad_sweep:
        return dict(
            level="bad",
            txt=f"Manipulation à contre-sens du biais ({'Asian Low' if d == 'bear' else 'Asian High'} pris) : évite",
        )
    return dict(level="mid", txt="Pas encore de manipulation de l'Asie : attends qu'elle ait lieu")


def vol_regime(cd):
    """Volatilité actuelle comparée à la normale du marché (M30, ~1 mois)."""
    if not cd or len(cd[0]) < 100:
        return None
    cs = cd[0] + ([cd[1]] if cd[1] else [])
    rg = [c["h"] - c["l"] for c in cs]
    med = sorted(rg)[len(rg) // 2]
    if med <= 0:
        return None
    last = cd[0][-14:]
    ratio = (sum(c["h"] - c["l"] for c in last) / len(last)) / med
    spike = max(rg[-4:]) / med
    if ratio >= 2 or spike >= 5:
        return dict(
            level="bad",
            txt=f"Volatilité en pic (×{max(ratio, spike / 2):.1f} la normale) : peu de liquidité, risque de slippage",
        )
    if ratio >= 1.5 or spike >= 3.5:
        return dict(
            level="mid",
            txt=f"Volatilité élevée (×{max(ratio, spike / 2):.1f} la normale) : prudence sur les stops",
        )
    if ratio <= 0.5:
        return dict(level="mid", txt=f"Marché très calme (×{ratio:.1f} la normale) : peu de mouvement attendu")
    return dict(level="good", txt=f"Volatilité normale (×{ratio:.1f}) : liquidité correcte")


def entry_quality(cfg, data, sym, d, epoch, now):
    """Probabilité de bonne réaction quand le prix revient sur une zone."""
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
            if LEVEL_ORDER[ctx["level"]] < LEVEL_ORDER[lvl]:
                lvl = ctx["level"]
    vr = vol_regime(data.get(sym, {}).get(CONF_TF))
    if vr:
        lines.append(f"📈 {vr['txt']} {LEVEL_ICON[vr['level']]}")
        if LEVEL_ORDER[vr["level"]] < LEVEL_ORDER[lvl]:
            lvl = vr["level"]
    elif grid == "none":
        return dict(level="na", lines=lines)
    lines.append(
        {
            "good": "Verdict : ✅ FENÊTRE FAVORABLE pour une réaction",
            "mid": "Verdict : 🟡 FENÊTRE MOYENNE, attends une clôture de confirmation",
            "bad": "Verdict : ⛔ FENÊTRE À ÉVITER (le prix peut réagir, la probabilité est faible)",
        }[lvl]
    )
    return dict(level=lvl, lines=lines)


def market_context(cfg, st, data, m, now):
    sym = m["symbol"]
    q = entry_quality(cfg, data, sym, st["bias"].get(sym, {}).get("dir"), now, now)
    return f"{m.get('short', m['name'])} · biais {dir_text(st['bias'].get(sym, {}).get('dir'))}\n   " + "\n   ".join(
        q["lines"]
    )


def qitem(cfg, text, levels):
    """Message dont la notification est coupée si TOUTES les fenêtres concernées sont à éviter."""
    mute = cfg.get("killzone_mute_bad", True) and levels and all(l == "bad" for l in levels)
    return dict(text=text, silent=bool(mute))


PRE_DEFAULTS = {
    "approach_atr": 1.0,
    "prealert_gap_min": 30,
    "prealert_silent": False,
    "prealert_max_lines": 8,
    "prox_pause_m30": 5,
}


def pre(cfg, key):
    return cfg.get(key, PRE_DEFAULTS[key])


def proximity(cfg, st, data, now):
    """Détecte les approches sans muter les compteurs : seul prealert_digest() les met à jour après envoi."""
    approaches = []
    for z in st["zones"].values():
        if not live(st, z, now):
            continue
        ptf = prox_tf(cfg, z["tf"])
        cd = data.get(z["sym"], {}).get(ptf)
        m30 = data.get(z["sym"], {}).get(CONF_TF)
        if not cd or not cd[0] or not m30 or not m30[0]:
            continue
        prox_count = z.get("prox_count", 0)
        pause_t = z.get("prox_pause_t")
        if pause_t is not None:
            n_new = sum(1 for c in m30[0] if c["t"] > pause_t)
            if n_new < pre(cfg, "prox_pause_m30"):
                continue
        closed, fm = cd
        cur = fm or closed[-1]
        cid = fm["t"] if fm else closed[-1]["t"] + GRAN[ptf]
        price, thr = cur["c"], pre(cfg, "approach_atr") * atr(closed)
        if thr <= 0 or price <= 0 or z.get("inside") or z.get("prox_cid") == cid:
            continue
        if hit_zone(z, cur):
            continue
        pos = "above" if price > z["top"] else "below"
        dist = price - z["top"] if pos == "above" else z["bot"] - price
        if dist <= thr:
            approaches.append(
                dict(
                    z=z,
                    pos=pos,
                    price=price,
                    pct=100 * dist / price,
                    cid=cid,
                    reset_pause=(pause_t is not None),
                    cur_count=0 if pause_t is not None else prox_count,
                )
            )
    return approaches


def prealert_digest(cfg, st, approaches, now, data=None):
    if not st.get("prealerts", True) or not approaches:
        return None
    if now - st.get("last_prealert", 0) < pre(cfg, "prealert_gap_min") * 60:
        return None
    ap = sorted(approaches, key=lambda a: a["pct"])[: pre(cfg, "prealert_max_lines")]
    nm, out, cur = names(cfg), ["⚠️ ATTENTION ! ATTENTION ! Le prix est sur le point de toucher une zone"], None
    for a in ap:
        if a["z"]["sym"] != cur:
            cur = a["z"]["sym"]
            out.append(f"\n{nm[cur]} · prix {fmt_p(a['price'])}")
        out.append("• " + zone_line(a["z"]).replace("\n", " | "))
    st["last_prealert"] = now
    for a in ap:
        z = a["z"]
        z["prox_cid"] = a["cid"]
        new_cnt = a["cur_count"] + 1
        z["prox_count"] = new_cnt
        if new_cnt >= 2:
            m30 = (data or {}).get(z["sym"], {}).get(CONF_TF)
            z["prox_pause_t"] = m30[0][-1]["t"] if m30 and m30[0] else now
        elif a.get("reset_pause"):
            z["prox_pause_t"] = None
    return dict(text="\n".join(out), silent=bool(pre(cfg, "prealert_silent")))


# ───────────────────────── Commandes & Langage Naturel ─────────────────────────
KIND_WORDS = {"FVG": "FVG", "SIBI": "FVG", "BISI": "FVG", "OB": "OB"}
UNSUPPORTED_KIND = {"IFVG", "BPR", "BREAKER", "MITIGATION"}
UNSUPPORTED_TF = {"M1", "M5", "M15", "H2", "H3", "H6", "H8", "H12", "W1", "MN"}
TOUCHED = ("touchée", "cassée")
STATE_WORDS = {
    "TOUCHE": TOUCHED, "TOUCHEE": TOUCHED, "TOUCHES": TOUCHED, "TOUCHEES": TOUCHED,
    "CASSE": ("cassée",), "CASSEE": ("cassée",), "CASSES": ("cassée",), "CASSEES": ("cassée",),
    "FRAICHE": ("fraîche",), "FRAICHES": ("fraîche",), "SAINE": ("fraîche",), "SAINES": ("fraîche",),
}
FILLER = {
    "DEJA", "TOUT", "TOUS", "TOUTES", "LES", "LE", "LA", "ZONE", "ZONES", "DE", "DES", "D", "L",
    "SUR", "POUR", "ET", "OU", "ENCORE", "EXISTANT", "EXISTANTS", "ACTUELLEMENT", "MARCHE",
    "MARCHES", "TIMEFRAME", "TIMEFRAMES", "TYPE", "TYPES", "EN", "DANS", "SEULEMENT",
    "UNIQUEMENT", "NE", "PRETE", "PRETES", "PLUS", "ATTENTION", "A", "AU", "AUX",
    "DESACTIVE", "DESACTIVER", "ACTIVE", "ACTIVER", "REACTIVE", "REACTIVER", "IGNORE", "IGNORER",
    "MAIS", "PAS", "STP", "SILVOUSPLAIT", "MERCI", "SALUT", "BONJOUR", "COUCOU", "HE", "EH",
    "MON", "MA", "MES", "TON", "TA", "TES", "CE", "CET", "CETTE", "CES", "MOI", "JE", "TU",
    "VOIS", "VOIR", "AFFICHE", "AFFICHER", "MONTRE", "MONTRER", "DONNE", "DONNER", "DIS", "DIRE",
    "MET", "METS", "METTRE", "PASSE", "PASSER", "FAIS", "FAIRE", "EXPLIQUE", "EXPLIQUER",
    "ABANDONNE", "ABANDONNER", "OUBLIE", "OUBLIER", "BLOC", "BLOQUE", "BLOQUER", "FILTRE", "FILTRER",
    "AUTORISE", "AUTORISER", "DEBLOQUE", "DEBLOQUER",
}
DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?$")


def all_market_aliases(cfg):
    mapping = {}
    for m in cfg["markets"]:
        for a in m.get("aliases", []) + [m["name"], m["symbol"], m.get("short", "")]:
            nk = norm_word(a)
            if nk:
                mapping[nk] = m
    return mapping


def find_market(cfg, tokens):
    if not tokens:
        return None
    alias_map = all_market_aliases(cfg)
    joined = norm_word("".join(tokens))
    if joined in alias_map:
        return alias_map[joined]
    for tk in tokens:
        nk = norm_word(tk)
        if nk in alias_map:
            return alias_map[nk]
    best_m, best_r = None, 0.0
    targets = [joined] + [norm_word(t) for t in tokens if len(norm_word(t)) >= 2]
    for q in targets:
        for nk, m in alias_map.items():
            if len(q) < 2:
                continue
            if len(q) >= 3 and nk.startswith(q[:3]):
                r = max(SequenceMatcher(None, q, nk).ratio(), 0.78)
            else:
                r = SequenceMatcher(None, q, nk).ratio()
            if r > best_r:
                best_m, best_r = m, r
    return best_m if best_r >= 0.78 else None


def find_all_markets_in_text(cfg, text):
    """Détecte un ou plusieurs marchés mentionnés dans une phrase longue."""
    found = []
    seen = set()
    alias_map = all_market_aliases(cfg)
    toks = [t for t in re.split(r"[\s,;!?]+", text.replace("’", "'")) if t]
    i = 0
    while i < len(toks):
        mk = None
        if i + 1 < len(toks):
            combined = norm_word(toks[i] + toks[i + 1])
            if combined in alias_map:
                mk = alias_map[combined]
                i += 1
        if not mk:
            mk = find_market(cfg, [toks[i]])
        if mk and mk["symbol"] not in seen:
            seen.add(mk["symbol"])
            found.append(mk)
        i += 1
    return found


def parse_filter(cfg, text, now):
    toks = [t for t in re.split(r"[\s,;]+", text.replace("’", "'")) if t]
    f = dict(markets=[], tfs=[], kinds=[], states=None, rng=None, bad=[], unsupported_tf=[], unsupported_kind=[])
    items, marker, i = [], None, 0
    loc = time.gmtime(now + TZ_HOURS * 3600)
    tf_cands = set(ALL_TFS) | set(UNSUPPORTED_TF)
    kind_cands = set(KIND_WORDS.keys()) | set(UNSUPPORTED_KIND)
    alias_map = all_market_aliases(cfg)
    while i < len(toks):
        raw = toks[i]
        u = strip_acc(raw).upper().replace("'", "")
        dm = DATE_RE.match(u)
        tf_m = fuzzy_match_word(u, tf_cands, 0.85) if len(u) <= 4 else None
        kd_m = fuzzy_match_word(u, kind_cands, 0.80)
        if tf_m in UNSUPPORTED_TF:
            f["unsupported_tf"].append(tf_m)
        elif kd_m in UNSUPPORTED_KIND:
            f["unsupported_kind"].append(kd_m)
        elif tf_m in ALL_TFS:
            f["tfs"].append(tf_m)
        elif kd_m in KIND_WORDS:
            f["kinds"].append(KIND_WORDS[kd_m])
        elif u in STATE_WORDS:
            f["states"] = STATE_WORDS[u]
        elif u in ("DU", "DEPUIS"):
            marker = "from"
        elif u in ("AU", "JUSQUAU", "JUSQUA", "AVANT"):
            marker = "to"
        elif u == "DEBUT":
            items.append((marker, "debut", 0))
            marker = None
        elif u in ("AUJOURDHUI", "MAINTENANT"):
            items.append((marker, "today", 0))
            marker = None
        elif dm:
            d, mo, y = int(dm.group(1)), int(dm.group(2)), dm.group(3)
            yy = (int(y) + (2000 if len(y) == 2 else 0)) if y else loc.tm_year
            try:
                datetime.date(yy, mo, d)
                ts = local_day_start(yy, mo, d)
                if not y and ts > now + 2 * 86400:
                    ts = local_day_start(yy - 1, mo, d)
                items.append((marker, "date", ts))
            except ValueError:
                f["bad"].append(raw)
            marker = None
        else:
            mk = None
            if i + 1 < len(toks):
                combined = norm_word(raw + toks[i + 1])
                if combined in alias_map:
                    mk = alias_map[combined]
                    i += 1
            mk = mk or find_market(cfg, [raw])
            if mk:
                if mk["symbol"] not in f["markets"]:
                    f["markets"].append(mk["symbol"])
            elif u == "A":
                marker = "to"
            elif u in FILLER or fuzzy_match_word(u, FILLER, 0.82):
                pass
            else:
                f["bad"].append(raw)
        i += 1
    today0 = local_day_start(loc.tm_year, loc.tm_mon, loc.tm_mday)

    def lo(it):
        return today0 if it[1] == "today" else it[2]

    def hi(it):
        return it[2] + 86399 if it[1] == "date" else now

    if len(items) >= 2:
        f["rng"] = (lo(items[0]), hi(items[1]))
    elif items:
        if items[0][0] == "to":
            f["rng"] = (0, hi(items[0]))
        elif items[0][0] == "from" or items[0][1] != "date":
            f["rng"] = (lo(items[0]), now)
        else:
            f["rng"] = (lo(items[0]), hi(items[0]))
    return f


def zone_matches(z, f):
    return (
        (not f["markets"] or z["sym"] in f["markets"])
        and (not f["tfs"] or z["tf"] in f["tfs"])
        and (not f["kinds"] or z["kind"] in f["kinds"])
        and (not f["states"] or z.get("state") in f["states"])
        and (not f["rng"] or f["rng"][0] <= z["t"] <= f["rng"][1])
    )


def criteria_text(cfg, f):
    nm = names(cfg)
    s = [
        "marchés : " + (", ".join(nm[x] for x in f["markets"]) if f["markets"] else "tous"),
        "timeframes : " + (", ".join(f["tfs"]) if f["tfs"] else "toutes"),
        "types : " + (", ".join(dict.fromkeys(f["kinds"])) if f["kinds"] else "tous"),
    ]
    if f["states"]:
        s.append("état : " + ("touchées+cassées" if tuple(f["states"]) == TOUCHED else "/".join(f["states"])))
    if f["rng"]:
        s.append(
            "formées "
            + ("depuis le début" if f["rng"][0] <= 0 else "du " + ddmm(f["rng"][0]))
            + " au "
            + ddmm(f["rng"][1])
        )
    return " · ".join(s)


def bulk_command(cfg, st, text, now, disable):
    f = parse_filter(cfg, text, now)
    verb = "/desactiver" if disable else "/activer"
    if f["unsupported_tf"]:
        return (
            f"Timeframe non pris en charge : {', '.join(f['unsupported_tf'])}. "
            f"Je ne le remplace pas par un autre. Pris en charge : D1, H4, H1, M30.\nAucune règle enregistrée."
        )
    if f["unsupported_kind"] and not f["kinds"]:
        return (
            f"Type de zone non géré : {', '.join(f['unsupported_kind'])}. "
            f"Seuls FVG (SIBI/BISI) et OB sont analysés.\nAucune règle enregistrée."
        )
    if f["bad"]:
        return "Je n'ai pas compris : " + ", ".join(f["bad"]) + f".\nExemple : {verb} XAUUSD H1 FVG OB"
    if not (f["markets"] or f["tfs"] or f["kinds"] or f["states"] or f["rng"]):
        return f"Précise au moins un critère. Exemples : {verb} XAUUSD H1 FVG OB"
    action = "ignore" if disable else "keep"
    st["rules"].append({"time": now, "action": action, "filter": f, "text": text})
    hit = []
    for z in st["zones"].values():
        if z.get("state") == "morte":
            continue
        old_ign = z.get("ignored", False)
        z["ignored"] = compute_ignored(z, st["rules"])
        if z["ignored"] != old_ign and z["ignored"] == disable:
            hit.append(z)
    head = f"🚫 {len(hit)} zone(s) désactivée(s)" if disable else f"✅ {len(hit)} zone(s) réactivée(s)"
    ids = ", ".join(f'#{z["id"]}' for z in hit[:30]) + (" …" if len(hit) > 30 else "")
    note = f"\n⚠️ Ignoré (non géré) : {', '.join(f['unsupported_kind'])}" if f["unsupported_kind"] else ""
    return f"{head}\nRègle enregistrée — {criteria_text(cfg, f)}\n" + (ids if hit else "Aucune zone correspondante.") + note


HELP = (
    "💬 Parle-moi naturellement (pas besoin de '/' ni d'une orthographe parfaite) !\n"
    "• « Montre moi les zones sur XAUUSD » ou « XAUUSD » → zones actives (avec verdict BON / MOYEN / MAUVAIS FVG)\n"
    "• « Mets le V75 en baissier » / « XAUUSD haussier » / « repasse l'or en auto » → biais\n"
    "• « Quel est le contexte / la killzone sur l'or ? » → fenêtre & manipulation du jour\n"
    "• « Diagnostique le V50 en H1 » → sweep, touches, MSS/impulsion, absorption/HRLR, FVG/OB\n"
    "• « Ignore les zones 12 et 14 » / « Garde la 12 » / « Zones ignorées »\n"
    "• « Désactive les FVG H1 sur l'or » / « Réactive... » / « Historique des règles »\n"
    "• « Coupe les alertes d'approche » / « Réactive les alertes » / « État des biais »\n"
    "• « Vide toutes les règles confirmer » → repartir à zéro\n"
    "Raccourcis slash toujours disponibles : /zones, /liste, /etat, /contexte, /diag, /ignorer, /garder, /ignorees, /desactiver, /activer, /regles, /vider_regles, /attention, /aide."
)


def parse_args(cfg, text):
    ids, tfs, rest, words = [], [], [], []
    for tk in text.replace(",", " ").split():
        u = strip_acc(tk).upper()
        tf_m = fuzzy_match_word(u, set(ALL_TFS), 0.85) if len(u) <= 4 else None
        dir_m = fuzzy_match_word(u, set(DIR_WORDS.keys()), 0.78)
        if re.fullmatch(r"#?\d+", u) and not rest:
            ids.append(int(u.lstrip("#")))
        elif tf_m in ALL_TFS:
            tfs.append(tf_m)
        elif u in ("TOUT", "VIEUX", "VIEUSES", "ANCIENNES") or dir_m in DIR_WORDS:
            words.append(dir_m or u)
        else:
            rest.append(tk)
    return ids, tfs, (find_market(cfg, rest) if rest else None), words


def bias_command(cfg, text):
    t = text.strip()
    if t.lower().startswith("/biais"):
        t = t[6:]
    elif t.startswith("/"):
        return None
    _, _, market, words = parse_args(cfg, t)
    w = [DIR_WORDS[x] for x in words if x in DIR_WORDS]
    return (market, w[0]) if market and w else None


def extract_bias_intent(cfg, text):
    """Détecte si l'utilisateur veut changer le biais d'un ou plusieurs marchés (en ignorant les questions)."""
    if "?" in text:
        return None
    clean = strip_acc(text).lower()
    if re.search(r"\b(est[- ]ce|quel|quelle|pourquoi|comment|si)\b", clean):
        return None
    has_action = bool(
        re.search(
            r"\b(mets?|met|mettre|passe|passer|change|changer|fixe|fixer|bascule|basculer|repasse|repasser|force|forcer)\b",
            clean,
        )
    )
    has_direct_bias = bool(re.search(r"\b(biais|biaix|tendance|sens|direction)\b", clean))
    toks = [t for t in re.split(r"[\s,;!?]+", text) if t]
    found_dirs = []
    for tk in toks:
        dm = fuzzy_match_word(tk, set(DIR_WORDS.keys()), 0.78)
        if dm and dm in DIR_WORDS:
            d_val = DIR_WORDS[dm]
            if d_val not in found_dirs:
                found_dirs.append(d_val)
    if len(found_dirs) != 1:
        return None
    if not (has_action or has_direct_bias or len(toks) <= 4):
        return None
    markets = find_all_markets_in_text(cfg, text)
    if not markets:
        return None
    return markets, found_dirs[0]


def set_bias(cfg, st, market, value):
    sym = market["symbol"]
    nm = market.get("short", market["name"])
    if value == "auto":
        st["manual"].pop(sym, None)
        return f"✅ {nm} : retour au biais automatique (D1)."
    st["manual"][sym] = value
    old = "baissier" if value == "bull" else "haussier"
    return f"✅ {nm} : biais {dir_text(value)} (manuel). Tu peux me dire « ignore les {old} sur {nm} » pour abandonner celles de l'ancien sens."


def extract_zone_ids(cfg, text):
    """Extrait uniquement les identifiants de zones (#12, zone 12, la 12, ignore 12), sans confondre avec V75, US30 ou 1s."""
    alias_tokens = set()
    for m in cfg["markets"]:
        for a in m.get("aliases", []) + [m["name"], m["symbol"], m.get("short", "")]:
            for part in re.split(r"[\s_\-]+", strip_acc(str(a)).upper()):
                if part:
                    alias_tokens.add(part)
    ids = []
    for m in re.finditer(r"(?<![A-Za-z0-9_])#?(\d+)(?![A-Za-z0-9_])", text):
        full_tok = m.group(0).upper()
        num = int(m.group(1))
        if full_tok.startswith("#"):
            ids.append(num)
            continue
        if full_tok in alias_tokens:
            continue
        before = strip_acc(text[: m.start()]).lower().rstrip()
        if re.search(
            r"\b(zone|zones|id|numero|num|la|le|les|et|ignore|ignorer|garde|garder|remet|remets|remettre|abandonne|oublie)\s*$|,\s*$",
            before,
        ):
            ids.append(num)
    return ids


def apply_ignore(cfg, st, text, now):
    ids = extract_zone_ids(cfg, text)
    _, tfs, _, words = parse_args(cfg, text)
    markets = find_all_markets_in_text(cfg, text)
    market = markets[0] if markets else None
    dirs = [DIR_WORDS[w] for w in words if DIR_WORDS.get(w) in ("bear", "bull")]
    zs = [z for z in st["zones"].values() if z.get("state") != "morte"]
    todo = []
    if any(w in words for w in ("VIEUX", "VIEUSES", "ANCIENNES")):
        days = ids[0] if ids else 14
        todo = [
            z
            for z in zs
            if now - z["t"] > days * 86400
            and (not tfs or z["tf"] in tfs)
            and (not market or z["sym"] == market["symbol"])
        ]
    elif ids:
        todo = [z for z in zs if z["id"] in ids]
    elif market:
        todo = [
            z
            for z in zs
            if z["sym"] == market["symbol"] and (not tfs or z["tf"] in tfs) and (not dirs or z["dir"] in dirs)
        ]
    for z in todo:
        set_manual(st, z, "ignore", now)
    return todo


def bias_line(cfg, st, sym):
    b = st["bias"].get(sym, {})
    nm = names(cfg).get(sym, sym)
    if not b.get("dir"):
        if b.get("src") == "neutre":
            return f"{nm} : ⚪ neutre (structure D1 indéterminée, pas de nouvelle zone)"
        return f"{nm} : ⚠️ données indisponibles"
    src = {"manuel": "manuel", "structure": "auto D1", "faible": "auto D1, tendance faible"}[b["src"]]
    return f"{nm} : {dir_text(b['dir'])} ({src})"


def _format_market_zones(cfg, st, market, now, tfs=None):
    zs = [
        z
        for z in st["zones"].values()
        if live(st, z, now) and z["sym"] == market["symbol"] and (not tfs or z["tf"] in tfs)
    ]
    tf_note = f" ({', '.join(tfs)})" if tfs else ""
    return (
        "📋 "
        + bias_line(cfg, st, market["symbol"])
        + tf_note
        + "\n"
        + ("\n".join(zone_line(z) for z in zs) if zs else "Aucune zone active pour ce filtre.")
    )


def _split_clauses(text):
    """Découpe une phrase multi-commandes (ex: 'Désactive X et active Y') en sous-clauses indépendantes."""
    norm_txt = strip_acc(text)
    breaks = [0]
    for m in re.finditer(
        r"(?i)(?:;|\bet\s+(?=(?:desactiv|activ|reactiv|ignor|gard|mets?|passe|coupe|arrete|montre|affiche|diag)\w*))",
        norm_txt,
    ):
        breaks.append(m.start())
        sub = norm_txt[m.start() :]
        adv = 1 if sub.startswith(";") else re.match(r"(?i)et\s+", sub).end()
        breaks.append(m.start() + adv)
    breaks.append(len(text))
    parts = []
    for k in range(0, len(breaks) - 1, 2):
        seg = text[breaks[k] : breaks[k + 1]].strip()
        if seg:
            parts.append(seg)
    return parts


def handle(tg, cfg, st, text, now, data=None):
    t = text.strip()
    if t.startswith("/"):
        cmd, _, arg = t.partition(" ")
        cmd = strip_acc(cmd.lower()).split("@")[0]
        if cmd in ("/start", "/aide", "/help"):
            tg.send(HELP)
        elif cmd == "/vider_regles":
            if strip_acc(arg.strip().lower()) not in ("confirmer", "confirme", "oui"):
                tg.send(
                    f"⚠️ Cela efface {len(st['rules'])} règle(s) et toutes les décisions manuelles. "
                    f"Dis « vide les règles confirmer » ou /vider_regles confirmer pour valider."
                )
            else:
                st["rules"] = []
                for z in st["zones"].values():
                    z.pop("manual", None)
                    if z.get("state") != "morte":
                        z["ignored"] = False
                tg.send(
                    "🧹 Toutes les règles et décisions manuelles ont été effacées. "
                    "Les zones ignorées sont réactivées (sauf les zones mortes, oubliées à jamais)."
                )
        elif cmd == "/regles":
            if not st["rules"]:
                tg.send("Aucune règle enregistrée.")
            else:
                msg = "📜 Historique des règles\n"
                for r in st["rules"]:
                    msg += (
                        f"• {dt_full(r['time'])} : "
                        f"{'🚫 Désactiver' if r['action'] == 'ignore' else '✅ Activer'} — {r['text']}\n"
                    )
                tg.send(msg)
        elif cmd == "/etat":
            nz = sum(1 for z in st["zones"].values() if z.get("ignored"))
            tg.send(
                "📍 Biais par marché\n"
                + "\n".join(bias_line(cfg, st, m["symbol"]) for m in cfg["markets"])
                + f"\n\nZones actives : {sum(1 for z in st['zones'].values() if live(st, z, now))} · ignorées/mortes : {nz}"
            )
        elif cmd == "/attention":
            a = strip_acc(arg.strip().lower())
            if a in ("on", "oui", "activer", "activees"):
                st["prealerts"] = True
                tg.send("🔔 Alertes activées.")
            elif a in ("off", "non", "stop", "couper", "coupees"):
                st["prealerts"] = False
                tg.send("🔕 Alertes coupées.")
            else:
                tg.send("Alertes : " + ("activées" if st.get("prealerts", True) else "coupées") + ". Dis /attention on|off.")
        elif cmd in ("/desactiver", "/desactive"):
            tg.send(bulk_command(cfg, st, arg, now, True))
        elif cmd in ("/activer", "/reactiver", "/active"):
            tg.send(bulk_command(cfg, st, arg, now, False))
        elif cmd == "/zones":
            zs = [z for z in st["zones"].values() if live(st, z, now)]
            tg.send("📋 Zones actives\n\n" + by_market(cfg, st, zs) if zs else "Aucune zone active.")
        elif cmd == "/liste":
            market = parse_args(cfg, arg)[2]
            if not market:
                tg.send("Précise le marché, par exemple : /liste XAUUSD ou « montre moi les zones sur l'or ».")
            else:
                tg.send(_format_market_zones(cfg, st, market, now))
        elif cmd == "/ignorer":
            done = apply_ignore(cfg, st, arg, now)
            tg.send(("🚫 Ignorées : " + ", ".join(f'#{z["id"]}' for z in done[:40])) if done else "Aucune zone trouvée.")
        elif cmd == "/garder":
            ids = extract_zone_ids(cfg, arg)
            back = [
                z for z in st["zones"].values() if z.get("ignored") and z.get("state") != "morte" and (not ids or z["id"] in ids)
            ]
            for z in back:
                set_manual(st, z, "keep", now)
            tg.send("✅ Remises : " + ", ".join(f'#{z["id"]}' for z in back) if back else "Aucune zone à remettre.")
        elif cmd == "/ignorees":
            zs = [z for z in st["zones"].values() if z.get("ignored") and z.get("state") != "morte"]
            tg.send("🚫 Zones ignorées\n" + "\n".join(zone_line(z) for z in zs) if zs else "Aucune zone ignorée.")
        elif cmd in ("/contexte", "/killzone", "/kz"):
            ms = find_all_markets_in_text(cfg, arg) or cfg["markets"]
            tg.send(
                "⏰ Contexte horaire maintenant (heure de Paris)\n\n"
                + "\n\n".join(market_context(cfg, st, data or {}, m, now) for m in ms)
            )
        elif cmd == "/diag":
            tfs = parse_args(cfg, arg)[1]
            markets = find_all_markets_in_text(cfg, arg)
            if not markets:
                tg.send("Exemple : /diag V50 H1 ou « fais un diagnostic du V50 en H1 ».")
            else:
                for mk in markets:
                    for tf in tfs or ["H1"]:
                        tg.send(diag(cfg, st, data or {}, mk, tf, now))
        else:
            tg.send("Je n'ai pas reconnu cette commande. Tape « aide » ou /aide pour voir ce que je peux faire.")
        return

    norm = strip_acc(t).lower()
    replies = []

    # 1. Réinitialisation des règles
    if any(w in norm for w in ("vider les regles", "vide les regles", "effacer les regles", "efface les regles", "repartir a zero")):
        if any(w in norm for w in ("confirmer", "confirme", "oui")):
            st["rules"] = []
            for z in st["zones"].values():
                z.pop("manual", None)
                if z.get("state") != "morte":
                    z["ignored"] = False
            replies.append(
                "🧹 Toutes les règles et décisions manuelles ont été effacées. "
                "Les zones ignorées sont réactivées (sauf les zones mortes)."
            )
        else:
            replies.append(
                f"⚠️ Tu as {len(st['rules'])} règle(s) enregistrée(s). "
                f"Dis « vide les règles confirmer » si tu veux vraiment tout effacer."
            )
        tg.send("\n\n".join(replies))
        return

    # 2. Aide / capacités
    if re.search(r"\b(aide|aidez|help|commandes|quoi faire|tu fais quoi|capabilites)\b", norm):
        tg.send(HELP)
        return

    # 3. Historique des règles
    if re.search(r"\b(regles|historique)\b", norm) and not re.search(r"\b(desactiv|activ|reactiv|ignor|gard)\w*\b", norm):
        if not st["rules"]:
            replies.append("Aucune règle enregistrée pour l'instant.")
        else:
            msg = "📜 Historique des règles\n"
            for r in st["rules"]:
                msg += (
                    f"• {dt_full(r['time'])} : "
                    f"{'🚫 Désactiver' if r['action'] == 'ignore' else '✅ Activer'} — {r['text']}\n"
                )
            replies.append(msg.strip())

    # 4. Alertes d'approche (on / off)
    if re.search(r"\b(alertes?|prealertes?|notifications?|approche|approches|attention)\b", norm):
        if re.search(r"\b(off|coupe|couper|coupees|arrete|arreter|stop|desactiv\w*|muet|silence)\b", norm):
            st["prealerts"] = False
            replies.append("🔕 Alertes d'approche coupées.")
        elif re.search(r"\b(on|active|activer|activees|reactiv\w*|remets|remet|allume|allumer)\b", norm):
            st["prealerts"] = True
            replies.append("🔔 Alertes d'approche réactivées.")

    # 5. Changement de biais explicite
    bias_hit = extract_bias_intent(cfg, t)
    if bias_hit:
        b_markets, b_dir = bias_hit
        for mk in b_markets:
            replies.append(set_bias(cfg, st, mk, b_dir))

    # 6. Règles de masse & Ignorer / Garder (support multi-clauses)
    disable_pattern = re.compile(
        r"(?i)\b(ne prete plus attention aux?|desactiv\w*|bloc\w*|filtre|filtrer)\b"
    )
    enable_pattern = re.compile(
        r"(?i)\b(activ\w*|reactiv\w*|autoris\w*|debloc\w*|prete attention aux?)\b"
    )
    if not replies:
        clauses = _split_clauses(t)
        for cl in clauses:
            cl_norm = strip_acc(cl).lower()
            has_zone_id = bool(extract_zone_ids(cfg, cl))
            has_criteria = bool(re.search(r"\b(fvg|sibi|bisi|ob|h1|h4|d1|m30|touche\w*|casse\w*|fraiche\w*|du|depuis|aujourd)\b", cl_norm))
            if re.search(r"\b(ignorees?|ignore|ignorer|abandonne|abandonner|oublie|oublier)\b", cl_norm):
                if re.search(r"\bignorees?\b", cl_norm) and not has_zone_id and not find_all_markets_in_text(cfg, cl) and not has_criteria:
                    zs = [z for z in st["zones"].values() if z.get("ignored") and z.get("state") != "morte"]
                    replies.append("🚫 Zones ignorées\n" + "\n".join(zone_line(z) for z in zs) if zs else "Aucune zone ignorée.")
                elif has_criteria and not has_zone_id:
                    cleaned = re.sub(r"(?i)\b(ignore|ignorer|abandonne|abandonner|oublie|oublier)\b", "", cl).strip()
                    replies.append(bulk_command(cfg, st, cleaned, now, True))
                else:
                    done = apply_ignore(cfg, st, cl, now)
                    replies.append(
                        ("🚫 Zones ignorées : " + ", ".join(f'#{z["id"]}' for z in done[:40]))
                        if done
                        else "Je n'ai trouvé aucune zone correspondante à ignorer."
                    )
            elif re.search(r"\b(garde|garder|remet|remets|remettre|recupere|recuperer)\b", cl_norm):
                if has_criteria and not has_zone_id:
                    cleaned = re.sub(r"(?i)\b(garde|garder|remet|remets|remettre|recupere|recuperer)\b", "", cl).strip()
                    replies.append(bulk_command(cfg, st, cleaned, now, False))
                else:
                    ids = extract_zone_ids(cfg, cl)
                    mk_list = find_all_markets_in_text(cfg, cl)
                    mk_syms = {m["symbol"] for m in mk_list}
                    back = [
                        z
                        for z in st["zones"].values()
                        if z.get("ignored")
                        and z.get("state") != "morte"
                        and (not ids or z["id"] in ids)
                        and (not mk_syms or z["sym"] in mk_syms)
                    ]
                    for z in back:
                        set_manual(st, z, "keep", now)
                    replies.append("✅ Zones remises : " + ", ".join(f'#{z["id"]}' for z in back) if back else "Aucune zone à remettre.")
            elif disable_pattern.search(cl_norm):
                replies.append(bulk_command(cfg, st, disable_pattern.sub("", cl_norm).strip(), now, True))
            elif enable_pattern.search(cl_norm):
                replies.append(bulk_command(cfg, st, enable_pattern.sub("", cl_norm).strip(), now, False))

    # 7. Diagnostic (/diag)
    if not replies and re.search(r"\b(diag|diagnostic|diagnostique|explique|expliquer|analyse|analyser|pourquoi|comment)\b", norm):
        d_markets = find_all_markets_in_text(cfg, t)
        d_tfs = parse_args(cfg, t)[1]
        if d_markets:
            for mk in d_markets:
                for tf in d_tfs or ["H1"]:
                    replies.append(diag(cfg, st, data or {}, mk, tf, now))

    # 8. Contexte / Killzone / Asie / Volatilité
    if not replies and re.search(r"\b(contexte|killzone|kz|session|sessions|asie|manipulation|volatilite|moment|fenetre|entrer)\b", norm):
        c_markets = find_all_markets_in_text(cfg, t) or cfg["markets"]
        replies.append(
            "⏰ Contexte horaire maintenant (heure de Paris)\n\n"
            + "\n\n".join(market_context(cfg, st, data or {}, m, now) for m in c_markets)
        )

    # 9. État global des biais (y compris les questions sur le biais)
    if not replies and re.search(r"\b(etat|biais|biaix|tendances?|resume|resumer|bilan)\b", norm):
        q_markets = find_all_markets_in_text(cfg, t)
        if q_markets:
            replies.append("📍 Biais demandé\n" + "\n".join(bias_line(cfg, st, m["symbol"]) for m in q_markets))
        else:
            nz = sum(1 for z in st["zones"].values() if z.get("ignored"))
            replies.append(
                "📍 Biais par marché\n"
                + "\n".join(bias_line(cfg, st, m["symbol"]) for m in cfg["markets"])
                + f"\n\nZones actives : {sum(1 for z in st['zones'].values() if live(st, z, now))} · ignorées/mortes : {nz}"
            )

    # 10. Affichage de zones (toutes ou sur un/plusieurs marchés)
    if not replies:
        m_list = find_all_markets_in_text(cfg, t)
        tfs = parse_args(cfg, t)[1]
        if m_list:
            for mk in m_list:
                replies.append(_format_market_zones(cfg, st, mk, now, tfs=tfs))
        elif re.search(r"\b(zones?|liste|lister|actives?|setups?|fvg|sibi|bisi|ob)\b", norm):
            zs = [
                z
                for z in st["zones"].values()
                if live(st, z, now) and (not tfs or z["tf"] in tfs)
            ]
            replies.append("📋 Zones actives\n\n" + by_market(cfg, st, zs) if zs else "Aucune zone active pour l'instant.")

    if replies:
        tg.send("\n\n".join(replies))
    else:
        tg.send(
            "Je n'ai pas tout saisi dans ta phrase, mais tu peux me parler simplement, par exemple :\n"
            "• « Montre moi les zones sur l'or en H1 »\n"
            "• « Mets le V75 en baissier »\n"
            "• « Quel est le contexte / la killzone sur le V50 ? »\n"
            "• « Diagnostique le V75 1s en H1 »\n"
            "Ou tape « aide » pour voir toutes les possibilités."
        )


def diag(cfg, st, data, market, tf, now):
    sym, nm = market["symbol"], market.get("short", market["name"])
    d = st["bias"].get(sym, {}).get("dir")
    dm, dsym = data.get(sym, {}).get(tf), data.get(sym, {})
    if not d or not dm or CONF_TF not in dsym or "D1" not in dsym:
        return f"{nm} {tf} : biais neutre ou données indisponibles."
    closed, _ = dm
    cs = closed if d == "bear" else mirror(closed)
    m30f = dsym[CONF_TF][0] if d == "bear" else mirror(dsym[CONF_TF][0])
    d1f = dsym["D1"][0] if d == "bear" else mirror(dsym["D1"][0])
    pools = find_liquidity(cs, GRAN[tf], cfg, m30f, d1f if tf != "D1" else None)
    min_pen = cfg.get("sweep_min_atr", 0.1) * atr(cs)
    found = fvgs(cs, "bear")
    lines = [f"🔍 {nm} {tf} — biais {dir_text(d)} · {len(closed)} bougies · {len(pools)} pools de liquidité"]
    if not found:
        return "\n".join(lines) + "\nAucun FVG dans le sens du biais."
    for fv in reversed(found[-10:]):
        i = fv["i"]
        c2, c3 = cs[i - 1], cs[i]
        disp_ok = body(c2) >= wicks(c2) or body(c3) >= wicks(c3)
        mss_ok = has_mss_impulse(cs, i, pools)
        sw = check_sweep(cs, i, pools, min_pen, cfg.get("sweep_lookback", 3))
        bot, top = to_real(fv["bot"], fv["top"], d)
        imp_tag = "MSS + impulsion nette" if mss_ok else ("corps/impulsion nette" if disp_ok else "impulsion modérée")
        head = f"• {dt_full(cs[i]['t'])} · {fmt_p(bot)}–{fmt_p(top)} ({imp_tag})"
        if sw:
            r = pool_real(sw, d)
            tch = r.get("touches", 1)
            lines.append(f"{head} · ✅ Sweep {r['type']} ({tch} touche{'s' if tch > 1 else ''}) à {fmt_p(r['price'])}")
        else:
            lines.append(f"{head} · ⚠️ Pas de sweep (FVG gardé, OB refusé)")
    return "\n".join(lines)


def handle_update(tg, cfg, st, u, now, data):
    if "callback_query" in u:
        cq = u["callback_query"]
        if str(cq.get("message", {}).get("chat", {}).get("id")) != CHAT_ID:
            return
        kind, _, zid = cq.get("data", "").partition(":")
        z = st["zones"].get(zid)
        if kind == "ign" and z:
            set_manual(st, z, "ignore", now)
            tg.answer(cq["id"], f"#{zid} ignorée")
            tg.send(f"🚫 #{zid} ignorée. Dis « garde la {zid} » ou /garder {zid} pour la remettre.")
        else:
            tg.answer(cq["id"], "Zone introuvable")
    elif "message" in u and "text" in u["message"]:
        if str(u["message"]["chat"]["id"]) != CHAT_ID:
            return
        txt = u["message"]["text"]
        bc = bias_command(cfg, txt)
        if bc:
            tg.send(set_bias(cfg, st, bc[0], bc[1]))
        else:
            handle(tg, cfg, st, txt, now, data)


def process_updates(tg, cfg, st, ups, now, data=None):
    """L'offset n'avance qu'APRÈS un traitement réussi ; 3 échecs d'affilée -> commande abandonnée avec message."""
    fails = st.setdefault("tg_fail", {})
    changed = False
    for u in sorted(ups, key=lambda x: x["update_id"]):
        uid = u["update_id"]
        try:
            handle_update(tg, cfg, st, u, now, data)
        except Exception as e:
            n = fails.get(str(uid), 0) + 1
            fails[str(uid)] = n
            changed = True
            print(f"Erreur commande #{uid} (essai {n}/3) :", e)
            if n < 3:
                break
            try:
                tg.send(f"⚠️ Commande abandonnée après 3 échecs : {e}")
            except Exception:
                pass
            fails.pop(str(uid), None)
        else:
            fails.pop(str(uid), None)
            changed = True
        st["tg_offset"] = max(st["tg_offset"], uid + 1)
    if changed:
        save_state(st)


def flush(tg, st):
    while st["outbox"]:
        item = st["outbox"][0]
        if isinstance(item, dict):
            tg.send(item["text"], silent=item.get("silent", False))
        else:
            tg.send(item)
        st["outbox"].pop(0)
        save_state(st)


def run(mode="", deriv=None, tg=None, now=None):
    cfg = load_config()
    if mode == "reset":
        try:
            os.remove(STATE_FILE)
        except OSError:
            pass
    st = load_state()
    now = int(time.time()) if now is None else now
    prune_old_dead_zones(st, now)
    tg = tg or Telegram()
    try:
        flush(tg, st)
    except Exception as e:
        print("Envoi en attente impossible :", e)

    deriv = deriv or Deriv()
    data = {}
    for m in cfg["markets"]:
        for tf in ALL_TFS:
            try:
                cs = deriv.candles(m["symbol"], tf, window_candles(tf, cfg) + 20)
                data.setdefault(m["symbol"], {})[tf] = split(cs, GRAN[tf], now)
            except Exception as e:
                print(f'Données indisponibles {m["symbol"]} {tf} : {e}')

    try:
        ups = tg.updates(st["tg_offset"])
    except Exception as e:
        print("Lecture Telegram impossible :", e)
        ups = []
    process_updates(tg, cfg, st, ups, now, data)

    new_ids, touches, alerts, overshoots = analyse(cfg, st, data, now)
    approaches = proximity(cfg, st, data, now)
    out = st["outbox"]

    if not st["initialized"]:
        for z in st["zones"].values():
            if z.get("state") != "fraîche" and not is_recent(z, now):
                z["ignored"], z["state"] = True, "morte"
                z.setdefault("dead_reason", "ancienne zone déjà touchée (démarrage)")
        zs = [z for z in st["zones"].values() if live(st, z, now)]
        if not zs:
            out.append("Aucune zone valide à surveiller pour le moment.")
        else:
            msg = "📊 Zones actives (SMC - Liquidité & Killzones)\n\n"
            msg += "\n\n".join(bias_line(cfg, st, m["symbol"]) for m in cfg["markets"])
            msg += "\n\n" + by_market(cfg, st, zs)
            out.append(msg)
        for a in approaches:
            a["z"]["prox_cid"] = a["cid"]
        st["initialized"] = True
    else:
        zs_new = [st["zones"][i] for i in new_ids if live(st, st["zones"][i], now)]
        if zs_new:
            out.append("🆕 Nouvelles zones (SMC)\n\n" + by_market(cfg, st, zs_new))

        def quality(z, epoch):
            return entry_quality(cfg, data, z["sym"], z["dir"], epoch, now)

        for zid in touches:
            z = st["zones"].get(zid)
            if z and live(st, z, now):
                q = quality(z, z.get("touch_t") or now)
                out.append(
                    qitem(
                        cfg,
                        touch_msg(cfg, z, "Le prix est revenu sur la zone.") + "\n" + "\n".join(q["lines"]),
                        [q["level"]],
                    )
                )
        for zid, os_t in overshoots:
            z = st["zones"].get(zid)
            if z and live(st, z, now):
                q = quality(z, os_t)
                out.append(qitem(cfg, overshoot_msg(cfg, z, os_t) + "\n" + "\n".join(q["lines"]), [q["level"]]))
        if alerts:
            by = {}
            for zid, reason in alerts:
                z = st["zones"].get(zid)
                if z and (live(st, z, now) or (z.get("state") == "morte" and "séquence complète validée" in reason)):
                    by.setdefault(zid, []).append(reason)
            if by:
                blocks, lv = [], []
                for zid, rs in by.items():
                    z = st["zones"][zid]
                    q = quality(z, now)
                    lv.append(q["level"])
                    blocks.append(
                        f"{names(cfg)[z['sym']]}\n{zone_line(z)}\n"
                        + "\n".join("• " + r for r in rs)
                        + "\n"
                        + "\n".join(q["lines"])
                    )
                out.append(qitem(cfg, "🎯 CONFIRMATIONS (clôtures)\n\n" + "\n\n".join(blocks), lv))
        msg = prealert_digest(cfg, st, approaches, now, data)
        if msg:
            out.append(msg)

    st["last_run"] = now
    save_state(st)
    try:
        flush(tg, st)
    except Exception as e:
        print("Envoi impossible, réessai au prochain passage :", e)
    return st


if __name__ == "__main__":
    try:
        run(sys.argv[1] if len(sys.argv) > 1 else "")
    except Exception as e:
        print("ERREUR :", e)
        sys.exit(1)
