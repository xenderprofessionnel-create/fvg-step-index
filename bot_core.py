# bot_core.py
"""Infrastructure : Deriv, Telegram, bougies, state, config, règles, filtres d'alertes."""

import calendar, datetime, json, os, re, time, unicodedata
import urllib.parse, urllib.request
from difflib import SequenceMatcher
from bisect import bisect_left

WS_URL = "wss://api.derivws.com/trading/v1/options/ws/public"
GRAN = {"D1": 86400, "H4": 14400, "H1": 3600, "M30": 1800}
TFS = ["D1", "H4", "H1", "M30"]
CONF_TF = "M30"
ALL_TFS = ["D1", "H4", "H1", "M30"]
STATE_VERSION = 4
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
    "m30_window_days": 7,
    "gap_atr": 0.2,
    "sweep_min_atr": 0.1,
    "sweep_lookback": 5,
    "eq_tol_atr": 0.1,
    "liq_swing_n": 3,
    "ob_fvg_overlap": True,
    "ob_requires_sweep": True,
    "fvg_requires_sweep": True,
    "fvg_no_sweep_max": 0,
    "immediate_rebalance_age": 3,
    "ote_lo": 0.618, "ote_hi": 0.706,
    "silver_bullet_grids": ["indices"],
    "proximity_tf": {"D1": "H4", "H4": "H4", "H1": "H1", "M30": "M30"},
    "approach_atr": 1.0,
    "prox_pause_m30": 5,
    "prealert_gap_min": 30,
    "prealert_max_lines": 8,
    "prealert_silent": False,
    "revisit_cooldown_min": 60,
    "overshoot_cooldown_min": 90,
    "killzone_mute_bad": True,
    "engulfing_max_candles_after": 6,
    "engulfing_near_atr": 1.5,
}

# ─── Utils ───
def fmt_p(x):
    a = abs(x)
    return f"{x:.2f}" if a >= 100 else (f"{x:.3f}" if a >= 10 else f"{x:.5f}")

def tz_label(): return f"UTC{TZ_HOURS:+g}"

def hhmm(epoch):
    t = time.gmtime(epoch + TZ_HOURS * 3600)
    return f"{t.tm_hour:02d}:{t.tm_min:02d}"

def ddmm(epoch):
    t = time.gmtime(epoch + TZ_HOURS * 3600)
    return f"{t.tm_mday:02d}/{t.tm_mon:02d}"

def dt_full(epoch):
    t = time.gmtime(epoch + TZ_HOURS * 3600)
    return f"{t.tm_mday:02d}/{t.tm_mon:02d}/{t.tm_year} {t.tm_hour:02d}:{t.tm_min:02d} ({tz_label()})"

def strip_acc(s):
    return "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")

def norm_word(s): return re.sub(r"[^A-Z0-9]", "", strip_acc(str(s)).upper())

def fuzzy_match_word(word, candidates, min_ratio=0.76):
    w = norm_word(word)
    if not w: return None
    if w in candidates: return w
    best_c, best_r = None, 0.0
    for c in candidates:
        cn = norm_word(c)
        if not cn: continue
        if abs(len(w) - len(cn)) > 3 and len(w) > 3: continue
        r = SequenceMatcher(None, w, cn).ratio()
        if r > best_r: best_c, best_r = c, r
    return best_c if best_r >= min_ratio else None

def window_candles(tf, cfg):
    days = cfg.get("m30_window_days", 7) if tf == "M30" else cfg["window_days"]
    return (86400 // GRAN[tf]) * days

def dir_text(d):
    return "▼ baissier" if d == "bear" else ("▲ haussier" if d == "bull" else "⚪ neutre")

def conf_tfs(zone_tf):
    return {"D1": ["D1", "H4"], "H4": ["H4", "H1", "M30"], "H1": ["H1", "M30"], "M30": ["M30"]}.get(zone_tf, [])

def prox_tf(cfg, zone_tf):
    return cfg.get("proximity_tf", {"D1": "H4", "H4": "H4", "H1": "H1", "M30": "M30"}).get(zone_tf, zone_tf)

def label(z): return KIND_LABEL[(z["kind"], z["dir"])]

# ─── Bougies ───
def mirror(cs): return [dict(t=c["t"], o=-c["o"], h=-c["l"], l=-c["h"], c=-c["c"]) for c in cs]
def body(c): return abs(c["c"] - c["o"])
def wicks(c): return (c["h"] - max(c["o"], c["c"])) + (min(c["o"], c["c"]) - c["l"])
def lower_wick(c): return min(c["o"], c["c"]) - c["l"]
def upper_wick(c): return c["h"] - max(c["o"], c["c"])
def red(c): return c["c"] < c["o"]
def green(c): return c["c"] > c["o"]

def atr(cs, n=14):
    r = [c["h"] - c["l"] for c in cs[-n:]]
    return sum(r) / len(r) if r else 0.0

def split(cs, gran, now):
    if cs and cs[-1]["t"] + gran > now: return cs[:-1], cs[-1]
    return cs, None

def swings(cs, n=2):
    H, L = [], []
    for k in range(n, len(cs) - n):
        if all(cs[k]["h"] > cs[j]["h"] for j in range(k - n, k + n + 1) if j != k):
            H.append((k, cs[k]["h"]))
        if all(cs[k]["l"] < cs[j]["l"] for j in range(k - n, k + n + 1) if j != k):
            L.append((k, cs[k]["l"]))
    return H, L

def hit_zone(z, c): return c["h"] >= z["bot"] and c["l"] <= z["top"]

def is_hammer_or_pinbar(c, direction):
    rng = c["h"] - c["l"]
    if rng <= 0: return False
    br = body(c) / rng
    if direction == "bull":
        return lower_wick(c) >= 0.55 * rng and br <= 0.35 and upper_wick(c) <= 0.25 * rng
    return upper_wick(c) >= 0.55 * rng and br <= 0.35 and lower_wick(c) <= 0.25 * rng

def is_engulfing(prev, curr, direction):
    if not prev or not curr: return False
    plo, phi = min(prev["o"], prev["c"]), max(prev["o"], prev["c"])
    clo, chi = min(curr["o"], curr["c"]), max(curr["o"], curr["c"])
    if direction == "bull":
        return red(prev) and green(curr) and clo <= plo and chi >= phi and body(curr) > body(prev)
    return green(prev) and red(curr) and chi >= phi and clo <= plo and body(curr) > body(prev)

def is_multi_engulfing(candles, idx, direction, min_candles=2, max_lookback=4):
    """Vérifie si la bougie à `idx` avale au moins `min_candles` bougies consécutives précédentes."""
    if idx < min_candles or idx >= len(candles):
        return 0
    curr = candles[idx]
    if direction == "bull" and not green(curr):
        return 0
    if direction == "bear" and not red(curr):
        return 0

    clo, chi = min(curr["o"], curr["c"]), max(curr["o"], curr["c"])
    engulfed = 0
    for k in range(1, min(max_lookback, idx) + 1):
        p = candles[idx - k]
        # On exige des bougies contraires au biais pour former une vraie structure avalée
        if direction == "bull" and not red(p):
            break
        if direction == "bear" and not green(p):
            break
        plo, phi = min(p["o"], p["c"]), max(p["o"], p["c"])
        if clo <= plo and chi >= phi and body(curr) > body(p):
            engulfed += 1
        else:
            break
    return engulfed if engulfed >= min_candles else 0

# ─── Config & State ───
def load_config():
    with open(CONFIG_FILE, encoding="utf-8") as fh:
        cfg = json.load(fh)
    for k, v in CONFIG_DEFAULTS.items():
        cfg.setdefault(k, v)
    return cfg

def default_alert_prefs():
    return {
        "mode": "all",          # "all", "touches_only", "engulfing_only"
        "tfs": [],              # ex: ["M30"] ou ["H1"] ou [] (tous)
        "kinds": [],            # ex: ["FVG", "OB"] ou [] (tous)
        "engulfing_pre": True,  # alerter avant clôture de l'englobante
        "engulfing_post": True, # alerter après clôture de l'englobante
    }

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            st = json.load(fh)
    except Exception:
        st = {}
    ver = st.get("version", 1)
    for k, v in (("next_id", 1), ("zones", {}), ("tg_offset", 0), ("initialized", False),
                 ("bias", {}), ("manual", {}), ("last_run", None), ("outbox", []),
                 ("prealerts", True), ("last_prealert", 0), ("rules", []), ("tg_fail", {}),
                 ("alert_prefs", default_alert_prefs())):
        st.setdefault(k, v)
    if not isinstance(st.get("alert_prefs"), dict):
        st["alert_prefs"] = default_alert_prefs()
    else:
        for k, v in default_alert_prefs().items():
            st["alert_prefs"].setdefault(k, v)
    if ver < STATE_VERSION:
        st["zones"] = {}
        st["initialized"] = False
    st["version"] = STATE_VERSION
    for zid in list(st["zones"].keys()):
        z = st["zones"][zid]
        if z.get("tf") not in TFS or z.get("kind") not in ("FVG", "OB"):
            del st["zones"][zid]
    return st

def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False, default=lambda o: o.item() if hasattr(o, "item") else str(o))

def prune_old_dead_zones(st, now, max_age_days=60):
    active_pairs = {z.get("pair") for z in st["zones"].values() if z.get("pair") and z.get("state") != "morte"}
    cutoff = now - max_age_days * 86400
    for zid in list(st["zones"].keys()):
        z = st["zones"][zid]
        if z.get("state") == "morte" and z.get("t", 0) < cutoff:
            if not z.get("pair") or z.get("pair") not in active_pairs:
                del st["zones"][zid]

# ─── Filtres d'alertes (préférences utilisateur) ───
def allow_alert(st, category, z=None, stage=None):
    """Vérifie si une alerte doit être envoyée selon st['alert_prefs'].
    category: 'new_zone', 'touch', 'overshoot', 'confirm', 'engulfing', 'prealert'
    stage: 'pre' (avant clôture) ou 'post' (après clôture) pour category == 'engulfing'
    """
    prefs = st.get("alert_prefs") or default_alert_prefs()
    mode = prefs.get("mode", "all")
    tfs = prefs.get("tfs") or []
    kinds = prefs.get("kinds") or []

    if z is not None:
        if tfs and z.get("tf") not in tfs:
            return False
        if kinds and z.get("kind") not in kinds:
            return False

    if mode == "all":
        if category == "engulfing":
            if stage == "pre" and not prefs.get("engulfing_pre", True):
                return False
            if stage == "post" and not prefs.get("engulfing_post", True):
                return False
        return True

    if mode == "touches_only":
        return category == "touch"

    if mode == "engulfing_only":
        if category != "engulfing":
            return False
        if stage == "pre" and not prefs.get("engulfing_pre", True):
            return False
        if stage == "post" and not prefs.get("engulfing_post", True):
            return False
        return True

    return True

# ─── Règles persistantes ───
def zone_matches(z, f):
    return ((not f["markets"] or z["sym"] in f["markets"]) and (not f["tfs"] or z["tf"] in f["tfs"])
            and (not f["kinds"] or z["kind"] in f["kinds"]) and (not f["states"] or z.get("state") in f["states"])
            and (not f["rng"] or f["rng"][0] <= z["t"] <= f["rng"][1]))

def compute_ignored(z, rules):
    ign, best = False, -1
    for r in rules:
        if zone_matches(z, r["filter"]) and r["time"] >= best:
            ign, best = (r["action"] == "ignore"), r["time"]
    m = z.get("manual")
    if m and m["t"] >= best:
        ign = m["a"] == "ignore"
    return ign

def reapply_rules(st):
    for z in st["zones"].values():
        if z.get("state") == "morte": continue
        z["ignored"] = compute_ignored(z, st["rules"])

def set_manual(st, z, action, now):
    z["manual"] = {"a": action, "t": now}
    z["ignored"] = compute_ignored(z, st["rules"])

# ─── Deriv & Telegram ───
class Deriv:
    def __init__(self):
        from websocket import create_connection
        self._create = create_connection
        self.ws = create_connection(WS_URL, timeout=25)
    def call(self, payload, expect):
        self.ws.send(json.dumps(payload))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("error"): raise RuntimeError(msg["error"].get("message"))
            if msg.get("msg_type") == expect: return msg
    def candles(self, symbol, tf, count):
        last = None
        for _ in range(3):
            try:
                res = self.call({"ticks_history": symbol, "adjust_start_time": 1, "count": count,
                                 "end": "latest", "granularity": GRAN[tf], "style": "candles"}, "candles")
                return [dict(t=int(c["epoch"]), o=float(c["open"]), h=float(c["high"]),
                             l=float(c["low"]), c=float(c["close"])) for c in res["candles"]]
            except Exception as e:
                last = e; time.sleep(2)
                try: self.ws = self._create(WS_URL, timeout=25)
                except Exception: pass
        raise RuntimeError(str(last))

class Telegram:
    def __init__(self): self.base = f"https://api.telegram.org/bot{TOKEN}/"
    def api(self, method, fields=None):
        last = None
        for _ in range(3):
            try:
                req = urllib.request.Request(self.base + method, data=urllib.parse.urlencode(fields or {}).encode())
                return json.loads(urllib.request.urlopen(req, timeout=40).read())
            except Exception as e:
                last = e; time.sleep(2)
        raise last
    def send(self, text, buttons=None, silent=False):
        parts, cur = [], ""
        for line in text.split("\n"):
            if len(cur) + len(line) + 1 > 3800: parts.append(cur); cur = ""
            cur += line + "\n"
        parts.append(cur)
        for i, p in enumerate(parts):
            f = {"chat_id": CHAT_ID, "text": p.rstrip()}
            if silent: f["disable_notification"] = "true"
            if buttons and i == len(parts) - 1: f["reply_markup"] = json.dumps({"inline_keyboard": buttons})
            self.api("sendMessage", f)
    def updates(self, offset):
        r = self.api("getUpdates", {"offset": offset, "timeout": 0,
                                    "allowed_updates": json.dumps(["message", "callback_query"])})
        return r.get("result", [])
    def answer(self, cb_id, text=""):
        try: self.api("answerCallbackQuery", {"callback_query_id": cb_id, "text": text})
        except Exception: pass