#!/usr/bin/env python3
"""Bot Telegram : zones OB / FVG (SIBI, BISI) / IFVG / BPR sur D1, H4, H1 (marchés Deriv).

 - Le biais vient du D1 (ou de ta décision manuelle) et vaut pour toutes les timeframes.
 - Fenêtre d'analyse = 1 mois de bougies par timeframe : D1 = 30, H4 = 6 × 30 = 180, H1 = 24 × 30 = 720, M30 = 48 × 30 = 1440.
 - Une zone identifiée reste active (même touchée, réagie ou cassée) tant que tu ne l'ignores pas.
 - Alertes : nouvelle zone, retour du prix sur une zone (même bougie non clôturée), confirmation M30.

  python bot.py          -> un passage (lancé toutes les 20 minutes)
  python bot.py reset    -> efface la mémoire du bot
"""
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

WS_URL = "wss://api.derivws.com/trading/v1/options/ws/public"
GRAN = {"D1": 86400, "H4": 14400, "H1": 3600, "M30": 1800}
TFS = ["D1", "H4", "H1"]            # timeframes où l'on cherche des zones
CONF_TF = "M30"                     # timeframe des confirmations
STATE_FILE = "bot_state.json"
CONFIG_FILE = "config.json"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", ""))
TZ_HOURS = float(os.environ.get("TZ_HOURS") or 0)
KIND_LABEL = {("FVG", "bear"): "SIBI", ("FVG", "bull"): "BISI", ("OB", "bear"): "OB", ("OB", "bull"): "OB",
              ("IFVG", "bear"): "IFVG", ("IFVG", "bull"): "IFVG", ("BPR", "bear"): "BPR", ("BPR", "bull"): "BPR"}
KIND_EMOJI = {"SIBI": "🔴", "BISI": "🔵", "OB": "🟣", "IFVG": "🔁", "BPR": "⚖️"}
DIR_WORDS = {"HAUSSIER": "bull", "HAUSSIERE": "bull", "ACHAT": "bull", "BAISSIER": "bear",
             "BAISSIERE": "bear", "VENTE": "bear", "AUTO": "auto"}


# ───────────────────────── Outils ─────────────────────────
def fmt_p(x):
    a = abs(x)
    return f"{x:.2f}" if a >= 100 else (f"{x:.3f}" if a >= 10 else f"{x:.5f}")


def hhmm(epoch):
    t = time.gmtime(epoch + TZ_HOURS * 3600)
    return f"{t.tm_hour:02d}:{t.tm_min:02d}"


def ddmm(epoch):
    t = time.gmtime(epoch + TZ_HOURS * 3600)
    return f"{t.tm_mday:02d}/{t.tm_mon:02d}"


def strip_acc(s):
    return "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")


def window_candles(tf, cfg):
    """Bougies d'un mois pour une timeframe : bougies par jour × jours de la fenêtre.
    D1 = 30 · H4 = 6 × 30 = 180 · H1 = 24 × 30 = 720 · M30 = 48 × 30 = 1440."""
    return (86400 // GRAN[tf]) * cfg["window_days"]


RANK = {"fraîche": 0, "touchée": 1, "cassée": 2}


def label(z):
    return KIND_LABEL[(z["kind"], z["dir"])]


def load_config():
    with open(CONFIG_FILE, encoding="utf-8") as fh:
        return json.load(fh)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            st = json.load(fh)
    except Exception:
        st = {}
    for k, v in (("next_id", 1), ("zones", {}), ("tg_offset", 0), ("initialized", False),
                 ("bias", {}), ("manual", {}), ("last_run", None), ("outbox", [])):
        st.setdefault(k, v)
    return st


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False, default=lambda o: o.item() if hasattr(o, "item") else str(o))


# ───────────────────────── Deriv ─────────────────────────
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
                raise RuntimeError(msg["error"].get("message", str(msg["error"])))
            if msg.get("msg_type") == expect:
                return msg

    def candles(self, symbol, tf, count):
        last = None
        for _ in range(3):
            try:
                res = self.call({"ticks_history": symbol, "adjust_start_time": 1, "count": count,
                                 "end": "latest", "granularity": GRAN[tf], "style": "candles"}, "candles")
                return [dict(t=int(c["epoch"]), o=float(c["open"]), h=float(c["high"]),
                             l=float(c["low"]), c=float(c["close"])) for c in res["candles"]]
            except Exception as e:
                last = e
                time.sleep(2)
                try:
                    self.ws = self._create(WS_URL, timeout=25)
                except Exception:
                    pass
        raise RuntimeError(str(last))


# ───────────────────────── Telegram ─────────────────────────
class Telegram:
    def __init__(self):
        self.base = f"https://api.telegram.org/bot{TOKEN}/"

    def api(self, method, fields=None):
        last = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(self.base + method, data=urllib.parse.urlencode(fields or {}).encode())
                return json.loads(urllib.request.urlopen(req, timeout=40).read())
            except Exception as e:
                last = e
                time.sleep(2)
        raise last

    def send(self, text, buttons=None):
        parts, cur = [], ""
        for line in text.split("\n"):
            if len(cur) + len(line) + 1 > 3800:
                parts.append(cur)
                cur = ""
            cur += line + "\n"
        parts.append(cur)
        for i, p in enumerate(parts):
            f = {"chat_id": CHAT_ID, "text": p.rstrip()}
            if buttons and i == len(parts) - 1:
                f["reply_markup"] = json.dumps({"inline_keyboard": buttons})
            self.api("sendMessage", f)

    def updates(self, offset):
        r = self.api("getUpdates", {"offset": offset, "timeout": 0,
                                    "allowed_updates": json.dumps(["message", "callback_query"])})
        return r.get("result", [])

    def answer(self, cb_id, text=""):
        try:
            self.api("answerCallbackQuery", {"callback_query_id": cb_id, "text": text})
        except Exception:
            pass


# ───────────────────────── Bougies ─────────────────────────
def mirror(cs):
    return [dict(t=c["t"], o=-c["o"], h=-c["l"], l=-c["h"], c=-c["c"]) for c in cs]


def body(c):
    return abs(c["c"] - c["o"])


def wicks(c):
    return (c["h"] - max(c["o"], c["c"])) + (min(c["o"], c["c"]) - c["l"])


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
            H.append(cs[k]["h"])
        if all(cs[k]["l"] < cs[j]["l"] for j in range(k - n, k + n + 1) if j != k):
            L.append(cs[k]["l"])
    return H, L


def auto_direction(cs):
    """Direction D1 : (bear|bull, 'structure'|'faible')."""
    H, L = swings(cs)
    close = cs[-1]["c"]
    if L and close < min(L):
        return "bear", "structure"
    if H and close > max(H):
        return "bull", "structure"
    if len(H) >= 2 and len(L) >= 2:
        if H[-1] < H[-2] and L[-1] < L[-2]:
            return "bear", "structure"
        if H[-1] > H[-2] and L[-1] > L[-2]:
            return "bull", "structure"
    return ("bear" if close < cs[0]["c"] else "bull"), "faible"


def fvgs(cs, kind):
    out = []
    for i in range(2, len(cs)):
        c1, c2, c3 = cs[i - 2], cs[i - 1], cs[i]
        if kind == "bear" and c3["h"] < c1["l"] and red(c2):
            out.append(dict(i=i, bot=c3["h"], top=c1["l"]))
        if kind == "bull" and c3["l"] > c1["h"] and green(c2):
            out.append(dict(i=i, bot=c1["h"], top=c3["l"]))
    return out


def state_from(cs, fm, k, bot, top):
    """État d'une zone (orientation baissière) depuis la bougie k : fraîche / touchée / cassée."""
    st = "fraîche"
    for j in range(k + 1, len(cs)):
        if cs[j]["c"] > top:
            return "cassée"
        if cs[j]["h"] >= bot:
            st = "touchée"
    if fm and fm["h"] >= bot:
        st = "touchée"
    return st


def to_real(bot, top, d):
    return (bot, top) if d == "bear" else (-top, -bot)


# ───────────────────────── Découverte des zones ─────────────────────────
def discover(cs, fm, tf, cfg, now, since=None):
    """cs = bougies clôturées en orientation baissière. Retourne des zones candidates.
    Fenêtre = 1 mois de bougies de la timeframe. L'état d'une zone (fraîche / touchée / cassée) n'est qu'une
    information : il ne décide pas si elle est suivie. On garde les plus proches du prix (config « nearest »)."""
    if len(cs) < 20:
        return []
    price = (fm or cs[-1])["c"]
    min_gap = cfg["gap_atr"] * atr(cs)
    first = len(cs) - window_candles(tf, cfg)     # 1re bougie de la fenêtre : 1 mois de bougies de cette timeframe

    def near(lo, hi):                             # distance du prix à la zone (0 si le prix est dedans)
        return 0.0 if lo <= price <= hi else min(abs(lo - price), abs(hi - price))

    cands = []
    bears, bulls = fvgs(cs, "bear"), fvgs(cs, "bull")
    good = [f for f in bears if f["top"] - f["bot"] >= min_gap and f["i"] >= first]
    good.sort(key=lambda f: near(f["bot"], f["top"]))
    for f in good[:cfg["nearest"]]:
        i = f["i"]
        s = i - 1
        while s - 1 >= 0 and red(cs[s - 1]):
            s -= 1
        idx, k = [], s - 1
        while k >= 0 and green(cs[k]) and len(idx) < 3:
            idx.append(k)
            k -= 1
        idx.reverse()
        start = idx[0] if idx else max(0, s - 1)
        legtop = max(c["h"] for c in cs[start:i + 1])
        cands.append(dict(kind="FVG", bot=f["bot"], top=f["top"], t=cs[i]["t"], ti=cs[i]["t"], start=legtop))
        valid = [k for k in idx if body(cs[k]) >= wicks(cs[k])]
        if valid:
            ob_bot = min(min(cs[k]["o"], cs[k]["c"]) for k in valid)
            ob_top = max(max(cs[k]["o"], cs[k]["c"]) for k in valid)
            cands.append(dict(kind="OB", bot=ob_bot, top=ob_top, t=cs[valid[0]]["t"], ti=cs[i]["t"], start=legtop,
                              n=len(valid), in_fvg=bool(ob_bot <= f["top"] and ob_top >= f["bot"])))
    ifv = []
    for f in bulls:
        if f["top"] - f["bot"] < min_gap or f["i"] < first:
            continue
        brk = next((j for j in range(f["i"] + 1, len(cs)) if cs[j]["c"] < f["bot"]), None)
        if brk is not None:
            ifv.append(dict(kind="IFVG", bot=f["bot"], top=f["top"], t=cs[f["i"]]["t"], ti=cs[brk]["t"]))
    cands += sorted(ifv, key=lambda z: near(z["bot"], z["top"]))[:2]
    bpr = []
    for a in bears:
        for b in bulls:
            lo, hi = max(a["bot"], b["bot"]), min(a["top"], b["top"])
            j = max(a["i"], b["i"])
            if hi - lo < min_gap or abs(a["i"] - b["i"]) > 12 or j < first:
                continue
            bpr.append(dict(kind="BPR", bot=lo, top=hi, t=cs[j]["t"], ti=cs[j]["t"]))
    cands += sorted(bpr, key=lambda z: near(z["bot"], z["top"]))[:2]
    # zones touchées pour la 1re fois depuis le dernier passage, même si elles n'étaient pas suivies
    if since is not None:
        for f in bears:
            i = f["i"]
            if f["top"] - f["bot"] < min_gap or i < first:
                continue
            j = next((j for j in range(i + 1, len(cs)) if cs[j]["h"] >= f["bot"]), None)
            if j is not None:
                if any(cs[x]["c"] > f["top"] for x in range(i + 1, j)):
                    continue
                t_touch = cs[j]["t"]
            elif fm and fm["h"] >= f["bot"]:
                t_touch = fm["t"]
            else:
                continue
            if t_touch >= since - GRAN[tf]:
                cands.append(dict(kind="FVG", bot=f["bot"], top=f["top"], t=cs[i]["t"], ti=cs[i]["t"],
                                  start=max(c["h"] for c in cs[max(0, i - 4):i + 1]), retro=True))
    return cands


def refresh(z, closed, fm):
    """Recalcule l'état d'une zone enregistrée : état, 0.50 du Fibonacci, bougie en cours.
    Une zone ne disparaît jamais d'elle-même. Si sa bougie de formation est sortie des bougies lues,
    on met quand même à jour son état avec ce qu'on voit, sans jamais le faire régresser."""
    cs = closed if z["dir"] == "bear" else mirror(closed)
    f = fm if (fm is None or z["dir"] == "bear") else mirror([fm])[0]
    k = next((j for j in range(len(cs)) if cs[j]["t"] == z["ti"]), None)
    if k is None:
        if cs and z["ti"] < cs[0]["t"]:
            bot, top = to_real(z["bot"], z["top"], z["dir"])
            new = state_from(cs, f, -1, bot, top)
            if RANK[new] > RANK.get(z.get("state"), 0):
                z["state"] = new
            if "fib50" in z and not z.get("fib_touched"):
                mid = z["fib50"] if z["dir"] == "bear" else -z["fib50"]
                z["fib_touched"] = any(c["h"] >= mid for c in cs) or bool(f and f["h"] >= mid)
        return
    bot, top = to_real(z["bot"], z["top"], z["dir"])
    z["state"] = state_from(cs, f, k, bot, top)
    if "start" in z:
        start = z["start"] if z["dir"] == "bear" else -z["start"]
        end = min(c["l"] for c in cs[k:])
        for j in range(k, len(cs)):
            if cs[j]["c"] > start:
                end = min(c["l"] for c in cs[k:j + 1])
                break
        if f and f["c"] <= start:
            end = min(end, f["l"])
        mid = (start + end) / 2
        z["fib50"] = mid if z["dir"] == "bear" else -mid
        z["fib_touched"] = any(c["h"] >= mid for c in cs[k + 1:]) or bool(f and f["h"] >= mid)


def zkey(z):
    return f'{z["sym"]}|{z["tf"]}|{z["kind"]}|{z["dir"]}|{z["t"]}|{z["bot"]:.6g}|{z["top"]:.6g}'


def premium(z):
    """fav = zone du bon côté du 0.50 (premium pour une vente, discount pour un achat) ; cheval ; defav ; None."""
    f = z.get("fib50")
    if f is None:
        return None
    if z["dir"] == "bear":
        return "fav" if z["bot"] >= f else ("cheval" if z["top"] >= f else "defav")
    return "fav" if z["top"] <= f else ("cheval" if z["bot"] <= f else "defav")


def prem_tag(z):
    p = premium(z)
    if p == "fav":
        return "💎 PREMIUM" if z["dir"] == "bear" else "💎 DISCOUNT"
    return "◐ à cheval sur le 0.50" if p == "cheval" else ""


def prem_text(z):
    p, f = premium(z), z.get("fib50")
    if p is None:
        return "0.50 : non applicable à ce type de zone."
    word, sign = ("PREMIUM", "≥") if z["dir"] == "bear" else ("DISCOUNT", "≤")
    if p == "fav":
        return f"💎 ZONE EN {word} (zone {sign} 0.50 = {fmt_p(f)})"
    if p == "cheval":
        return f"◐ Zone à cheval sur le 0.50 ({fmt_p(f)})"
    return f"Zone pas en {word.lower()} (0.50 = {fmt_p(f)})"


# ───────────────────────── Passage d'analyse ─────────────────────────
def direction_of(cfg, st, sym, dm):
    man = st["manual"].get(sym)
    if man:
        return man, "manuel"
    d, src = auto_direction(dm["D1"][0][-cfg["bias_candles"]["D1"]:])
    return d, src


def live(st, z):
    return not z.get("ignored")          # une zone reste active jusqu'à ce que tu l'ignores


def reaction_of(cl, bot, top, touch_t):
    for c in cl:
        if c["t"] < touch_t:
            continue
        if c["c"] > top:
            return c, "haut"
        if c["c"] < bot:
            return c, "bas"
    return None


def contact_update(z, m30, since):
    """Suit le contact du prix avec la zone en M30. Retourne le début de la bougie M30 d'une NOUVELLE entrée, ou None."""
    cl, fm = m30
    inside, entered = z.get("inside", False), None
    for c in cl + ([fm] if fm else []):
        if c["t"] + GRAN[CONF_TF] <= since:
            continue
        hit = c["h"] >= z["bot"] and c["l"] <= z["top"]
        if hit and not inside and entered is None:
            entered = c["t"]
        inside = hit
    z["inside"] = inside
    return entered


def register_entry(cfg, z, entered_t, data, now, touches):
    z["visits"] = z.get("visits", 0) + 1
    if z.get("state") == "fraîche":
        z["state"] = "touchée"
    if now - z.get("last_alert_t", 0) >= cfg["revisit_cooldown_min"] * 60:
        fm = data.get(z["sym"], {}).get(z["tf"], (None, None))[1]
        z["touch_forming"] = bool(fm and entered_t >= fm["t"])
        z["last_alert_t"], z["touch_t"], z["watch"] = now, entered_t, True
        touches.append(str(z["id"]))


def analyse(cfg, st, data, now):
    """Met à jour les zones. Retourne (nouvelles zones, retours du prix, réactions M30)."""
    new_ids, touches, reacts = [], [], []
    since = st["last_run"] or (now - 3600)
    # 1) direction de chaque marché (D1 ou décision manuelle)
    for m in cfg["markets"]:
        sym, dm = m["symbol"], data.get(m["symbol"], {})
        if not all(tf in dm for tf in TFS):
            st["bias"][sym] = {"dir": None, "src": "données indisponibles"}
            continue
        d, src = direction_of(cfg, st, sym, dm)
        st["bias"][sym] = {"dir": d, "src": src}
    # 2) zones suivies : état informatif + chaque nouvelle entrée du prix dans la zone
    for zid, z in st["zones"].items():
        dm = data.get(z["sym"], {}).get(z["tf"])
        if dm:
            refresh(z, dm[0], dm[1])
        m30 = data.get(z["sym"], {}).get(CONF_TF)
        if z.get("ignored") or not m30:
            continue
        entered = contact_update(z, m30, since)
        if entered is not None:
            register_entry(cfg, z, entered, data, now, touches)
    # 3) découverte de nouvelles zones dans le sens du biais
    index = {zkey(z): zid for zid, z in st["zones"].items()}
    for m in cfg["markets"]:
        sym = m["symbol"]
        b = st["bias"].get(sym, {})
        if not b.get("dir"):
            continue
        d = b["dir"]
        for tf in TFS:
            closed, fm = data[sym][tf]
            cs = closed if d == "bear" else mirror(closed)
            f = fm if (fm is None or d == "bear") else mirror([fm])[0]
            for c in discover(cs, f, tf, cfg, now, since):
                bot, top = to_real(c["bot"], c["top"], d)
                rec = dict(c, sym=sym, tf=tf, dir=d, bot=bot, top=top)
                if "start" in rec:
                    rec["start"] = rec["start"] if d == "bear" else -rec["start"]
                key = zkey(rec)
                if key in index:
                    continue
                rec.update(id=st["next_id"], seen=now, ignored=False)
                refresh(rec, closed, fm)
                retro = rec.pop("retro", False)
                st["zones"][str(rec["id"])] = rec        # toute zone identifiée est suivie, quel que soit son état
                index[key] = str(rec["id"])
                st["next_id"] += 1
                m30 = data.get(sym, {}).get(CONF_TF)
                entered = contact_update(rec, m30, since) if m30 else None
                if retro or entered is not None:         # le prix vient de toucher la zone : alerte « retour sur zone »
                    register_entry(cfg, rec, entered if entered is not None else (now // GRAN[CONF_TF]) * GRAN[CONF_TF],
                                   data, now, touches)
                else:
                    new_ids.append(str(rec["id"]))
    # 4) réactions M30 : première clôture M30 en dehors d'une zone qui vient d'être visitée
    for zid, z in st["zones"].items():
        if not z.get("watch"):
            continue
        if z.get("ignored") or now - z.get("touch_t", now) > 3 * 86400:
            z["watch"] = False
            continue
        m30 = data.get(z["sym"], {}).get(CONF_TF)
        r = reaction_of(m30[0], z["bot"], z["top"], z["touch_t"]) if m30 else None
        if r:
            z["watch"] = False
            reacts.append((zid, r[0], r[1]))
    return new_ids, touches, reacts


def active(st, sym=None, tf=None):
    out = [z for z in st["zones"].values() if live(st, z)
           and (sym is None or z["sym"] == sym) and (tf is None or z["tf"] == tf)]
    out.sort(key=lambda z: (z["sym"], TFS.index(z["tf"]), z["id"]))
    return out


# ───────────────────────── Messages ─────────────────────────
def names(cfg):
    return {m["symbol"]: m.get("short", m["name"]) for m in cfg["markets"]}


def dir_text(d):
    return "▼ baissier" if d == "bear" else "▲ haussier"


def bias_line(cfg, st, sym):
    b = st["bias"].get(sym, {})
    nm = names(cfg).get(sym, sym)
    if not b.get("dir"):
        return f"{nm} : ⚠️ données indisponibles"
    src = {"manuel": "manuel", "structure": "auto D1", "faible": "auto D1, tendance faible"}[b["src"]]
    return f"{nm} : {dir_text(b['dir'])} ({src})"


def state_tag(z):
    stt = z.get("state")
    if stt == "cassée":
        return "✖ cassée"
    if stt == "touchée":
        return f"○ touchée {z.get('visits', 1)}×"
    return "● fraîche"


def zone_line(z):
    s = f'{KIND_EMOJI[label(z)]} {label(z)} {z["tf"]} #{z["id"]} : {fmt_p(z["bot"])}–{fmt_p(z["top"])}'
    if "fib50" in z:
        s += f' · 0.50 = {fmt_p(z["fib50"])} ' + ("✓" if z.get("fib_touched") else "○")
    if z["kind"] == "OB":
        s += " · dans le FVG" if z.get("in_fvg") else " · hors FVG"
    t = prem_tag(z)
    return s + (f" · {t}" if t else "") + f" · du {ddmm(z['t'])} · {state_tag(z)}"


def by_market(cfg, st, zs, head=""):
    nm, out, cur = names(cfg), [], None
    for z in zs:
        if z["sym"] != cur:
            cur = z["sym"]
            out.append(f'\n{head}{nm[cur]} — {dir_text(st["bias"][cur]["dir"])}')
        out.append(zone_line(z))
    return "\n".join(out).strip()


def buttons_for(zs, per=3, limit=15):
    btn = [{"text": f'🚫 #{z["id"]}', "callback_data": f'ign:{z["id"]}'} for z in zs[:limit]]
    return [btn[i:i + per] for i in range(0, len(btn), per)] or None


def touch_msg(cfg, z, tc_text=""):
    nm = names(cfg)[z["sym"]]
    v = z.get("visits", 1)
    en_cours = (f"Contact pendant la bougie {z['tf']} EN COURS (pas encore clôturée)" if z.get("touch_forming")
                else f"Contact pendant une bougie {z['tf']} déjà clôturée")
    hist = ("1re visite de la zone" if v <= 1 else f"visite n°{v} de la zone")
    if z.get("state") == "cassée":
        hist += " · ⚠️ déjà traversée par une clôture"
    return (f"🎯 RETOUR SUR ZONE — {nm}\n{zone_line(z)}\n{prem_text(z)}\n"
            f"{en_cours}, vers {hhmm(z['touch_t'])} · {hist}. Biais du marché : {dir_text(st_dir(z))}.")


def st_dir(z):
    return z["dir"]


def reaction_msg(cfg, z, candle, side):
    nm = names(cfg)[z["sym"]]
    where = "AU-DESSUS" if side == "haut" else "EN DESSOUS"
    with_bias = (side == "bas") == (z["dir"] == "bear")
    p = premium(z)
    word = "premium" if z["dir"] == "bear" else "discount"
    msg = (f"✅ CLÔTURE M30 HORS DE LA ZONE — {nm}\n{zone_line(z)}\n"
           f"La bougie M30 de {hhmm(candle['t'])} a clôturé {where} de la zone (close {fmt_p(candle['c'])}) "
           f"{'— dans le sens du biais ✔' if with_bias else '— contre le biais ⚠️ (zone peut-être cassée)'}.\n"
           f"Zone touchée avant la clôture : oui (vers {hhmm(z['touch_t'])}).")
    if p:
        msg += (f"\nZone en {word} : " + ("oui 💎" if p == "fav" else "à cheval sur le 0.50" if p == "cheval" else "non")
                + f" · 0.50 ({fmt_p(z['fib50'])}) déjà touché : {'oui' if z.get('fib_touched') else 'non'}")
    return msg


HELP = ("🤖 Commandes\n"
        "• Nom d'un marché (XAUUSD, V25, V75 1s…) → ses zones actives\n"
        "• XAUUSD haussier / XAUUSD baissier / XAUUSD auto → changer le biais d'un marché "
        "(ou /biais XAUUSD haussier)\n"
        "• /zones → toutes les zones actives · /liste XAUUSD → un marché\n"
        "• /ignorer 12 14 → abandonner des zones (elles restent actives, même touchées ou cassées, tant que tu ne les ignores pas)\n"
        "• /ignorer vieux 14 · /ignorer XAUUSD H1 · /ignorer XAUUSD baissier (zones d'un sens)\n"
        "• /garder 12 ou /garder tout · /ignorees → zones ignorées\n"
        "• /etat → biais de chaque marché\n"
        "• /diag V50 H1 → explique pourquoi une zone est suivie ou non\n"
        "Le bot lit tes messages à chaque passage (toutes les quelques minutes).")


# ───────────────────────── Commandes ─────────────────────────
def find_market(cfg, tokens):
    key = re.sub(r"[^A-Z0-9]", "", "".join(tokens).upper())
    for m in cfg["markets"]:
        for a in m.get("aliases", []) + [m["name"], m["symbol"], m.get("short", "")]:
            if key and key == re.sub(r"[^A-Z0-9]", "", a.upper()):
                return m
    return None


def parse_args(cfg, text):
    ids, tfs, rest, words = [], [], [], []
    for tk in text.replace(",", " ").split():
        u = strip_acc(tk).upper()
        if re.fullmatch(r"#?\d+", u) and not rest:
            ids.append(int(u.lstrip("#")))
        elif u in TFS:
            tfs.append(u)
        elif u in ("TOUT", "VIEUX", "VIEUSES", "ANCIENNES") or u in DIR_WORDS:
            words.append(u)
        else:
            rest.append(tk)
    return ids, tfs, (find_market(cfg, rest) if rest else None), words


def bias_command(cfg, text):
    t = text.strip()
    if t.lower().startswith("/biais"):
        t = t[6:]
    elif t.startswith("/"):
        return None
    ids, tfs, market, words = parse_args(cfg, t)
    w = [DIR_WORDS[x] for x in words if x in DIR_WORDS]
    return (market, w[0]) if market and w else None


def set_bias(cfg, st, market, value):
    sym = market["symbol"]
    nm = market.get("short", market["name"])
    if value == "auto":
        st["manual"].pop(sym, None)
        return f"✅ {nm} : retour au biais automatique (D1)."
    st["manual"][sym] = value
    old = "baissier" if value == "bull" else "haussier"
    return (f"✅ {nm} : biais {dir_text(value)} (manuel). Je cherche maintenant des zones "
            f"{'de vente' if value == 'bear' else 'd’achat'} sur D1, H4 et H1. "
            f"Les zones déjà repérées restent actives : /ignorer {nm} {old} pour abandonner celles de l'ancien sens.")


def apply_ignore(cfg, st, text, now):
    ids, tfs, market, words = parse_args(cfg, text)
    dirs = [DIR_WORDS[w] for w in words if DIR_WORDS.get(w) in ("bear", "bull")]
    todo = []
    if any(w in words for w in ("VIEUX", "VIEUSES", "ANCIENNES")):
        days = ids[0] if ids else 14
        todo = [z for z in active(st, market["symbol"] if market else None)
                if now - z["t"] > days * 86400 and (not tfs or z["tf"] in tfs)]
    elif ids:
        todo = [z for z in st["zones"].values() if z["id"] in ids]
    elif market:
        todo = [z for z in active(st, market["symbol"]) if (not tfs or z["tf"] in tfs) and (not dirs or z["dir"] in dirs)]
    for z in todo:
        z["ignored"] = True
    return todo


def handle(tg, cfg, st, text, now, data=None):
    t = text.strip()
    if t.startswith("/"):
        cmd, _, arg = t.partition(" ")
        cmd = strip_acc(cmd.lower()).split("@")[0]
        if cmd in ("/start", "/aide", "/help"):
            tg.send(HELP)
        elif cmd == "/etat":
            nz = sum(1 for z in st["zones"].values() if z.get("ignored"))
            tg.send("📍 Biais par marché\n" + "\n".join(bias_line(cfg, st, m["symbol"]) for m in cfg["markets"]) +
                    f"\n\nZones actives : {len(active(st))} · ignorées : {nz}")
        elif cmd == "/zones":
            zs = active(st)
            tg.send("📋 Zones actives\n\n" + by_market(cfg, st, zs) if zs else "Aucune zone active.")
        elif cmd == "/liste":
            market = parse_args(cfg, arg)[2]
            if not market:
                tg.send("Précise le marché, par exemple : /liste XAUUSD")
                return
            market_text(tg, cfg, st, market)
        elif cmd == "/ignorer":
            done = apply_ignore(cfg, st, arg, now)
            tg.send(("🚫 Ignorées : " + ", ".join(f'#{z["id"]}' for z in done[:40]) + (f" … ({len(done)})" if len(done) > 40 else ""))
                    if done else "Aucune zone trouvée à ignorer. Exemple : /ignorer 12 14 ou /ignorer vieux 14")
        elif cmd == "/garder":
            ids = parse_args(cfg, arg)[0]
            if not ids and "tout" not in arg.lower():
                tg.send("Exemple : /garder 12 ou /garder tout")
                return
            back = [z for z in st["zones"].values() if z.get("ignored") and (not ids or z["id"] in ids)]
            for z in back:
                z["ignored"] = False
            tg.send("✅ Remises : " + ", ".join(f'#{z["id"]}' for z in back) if back else "Aucune zone ignorée à remettre.")
        elif cmd == "/ignorees":
            zs = [z for z in st["zones"].values() if z.get("ignored")]
            tg.send("🚫 Zones ignorées\n" + "\n".join(zone_line(z) for z in zs) if zs else "Aucune zone ignorée.")
        elif cmd == "/diag":
            ids, tfs, market, words = parse_args(cfg, arg)
            if not market:
                tg.send("Exemple : /diag V50 H1")
            else:
                for tf in (tfs or ["H1"]):
                    tg.send(diag(cfg, st, data or {}, market, tf, now))
        elif cmd == "/biais":
            tg.send("Exemple : /biais XAUUSD haussier (ou baissier, ou auto)")
        else:
            tg.send("Commande inconnue. /aide")
        return
    market = parse_args(cfg, t)[2]
    if market:
        market_text(tg, cfg, st, market)
    else:
        tg.send("Je n'ai pas reconnu ce marché. /aide")


def diag(cfg, st, data, market, tf, now):
    sym, nm = market["symbol"], market.get("short", market["name"])
    d = st["bias"].get(sym, {}).get("dir")
    dm = data.get(sym, {}).get(tf)
    if not d or not dm:
        return f"{nm} {tf} : données indisponibles."
    closed, fm = dm
    cs = closed if d == "bear" else mirror(closed)
    f = fm if (fm is None or d == "bear") else mirror([fm])[0]
    price = (f or cs[-1])["c"]
    min_gap, wc = cfg["gap_atr"] * atr(cs), window_candles(tf, cfg)
    first = len(cs) - wc
    found = fvgs(cs, "bear")
    name = "SIBI" if d == "bear" else "BISI"
    lines = [f"🔍 {nm} {tf} — biais {dir_text(d)} · {len(closed)} bougies lues · fenêtre : {wc} bougies "
             f"({cfg['window_days']} jours) · {name} plus petits que {fmt_p(min_gap)} ignorés"]
    for fv in reversed(found[-14:]):
        i = fv["i"]
        bot, top = to_real(fv["bot"], fv["top"], d)
        stt = state_from(cs, f, i, fv["bot"], fv["top"])
        z = next((z for z in st["zones"].values() if z["sym"] == sym and z["tf"] == tf and z["kind"] == "FVG"
                  and z["dir"] == d and z["t"] == cs[i]["t"]), None)
        age = len(cs) - 1 - i
        if fv["top"] - fv["bot"] < min_gap:
            why = "❌ trop petit"
        elif i < first:
            why = f"❌ hors fenêtre (plus de {wc} bougies {tf})"
        elif z:
            why = f"✅ suivi #{z['id']}" + (" (ignoré)" if z.get("ignored") else "")
        else:
            why = f"⏳ pas parmi les {cfg['nearest']} plus proches du prix (suivi dès qu'il en fait partie ou si le prix le touche)"
        lines.append(f"• {ddmm(cs[i]['t'])} {hhmm(cs[i]['t'])} · {fmt_p(bot)}–{fmt_p(top)} · il y a {age} bougies · {stt} · {why}")
    return "\n".join(lines) if found else lines[0] + "\nAucun FVG trouvé."


def market_text(tg, cfg, st, market):
    sym = market["symbol"]
    zs = active(st, sym)
    head = "📋 " + bias_line(cfg, st, sym)
    if not zs:
        tg.send(head + "\nAucune zone active pour le moment.")
        return
    tg.send(head + "\n" + "\n".join(zone_line(z) for z in zs), buttons_for(zs))


def process_updates(tg, cfg, st, ups, now, data=None):
    for u in ups:
        st["tg_offset"] = max(st["tg_offset"], u["update_id"] + 1)
        try:
            if "callback_query" in u:
                cq = u["callback_query"]
                if str(cq.get("message", {}).get("chat", {}).get("id")) != CHAT_ID:
                    continue
                kind, _, zid = cq.get("data", "").partition(":")
                z = st["zones"].get(zid)
                if kind == "ign" and z:
                    z["ignored"] = True
                    tg.answer(cq["id"], f"#{zid} ignorée")
                    tg.send(f'🚫 #{zid} ignorée ({label(z)} {z["tf"]}). /garder {zid} pour la remettre.')
                else:
                    tg.answer(cq["id"], "Zone introuvable")
            elif "message" in u and "text" in u["message"]:
                if str(u["message"]["chat"]["id"]) != CHAT_ID:
                    continue
                handle(tg, cfg, st, u["message"]["text"], now, data)
        except Exception as e:
            print("Erreur commande :", e)
            try:
                tg.send(f"⚠️ Erreur en traitant ta commande : {e}")
            except Exception:
                pass


# ───────────────────────── Programme principal ─────────────────────────
def flush(tg, st):
    """Envoie les alertes en attente ; un message n'est retiré de la file qu'une fois bien envoyé."""
    while st["outbox"]:
        tg.send(st["outbox"][0])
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
    now = now or int(time.time())
    tg = tg or Telegram()
    try:
        flush(tg, st)                      # alertes restées en attente lors d'un passage précédent
    except Exception as e:
        print("Envoi en attente impossible :", e)
    deriv = deriv or Deriv()
    data = {}
    for m in cfg["markets"]:
        for tf in TFS + [CONF_TF]:
            try:
                cs = deriv.candles(m["symbol"], tf, window_candles(tf, cfg) + 20)
                data.setdefault(m["symbol"], {})[tf] = split(cs, GRAN[tf], now)
            except Exception as e:
                print(f'Données indisponibles {m["symbol"]} {tf} : {e}')
    # changements de biais demandés : appliqués AVANT l'analyse
    ups = tg.updates(st["tg_offset"])
    rest = []
    for u in ups:
        txt = u.get("message", {}).get("text") if "message" in u else None
        if txt and str(u["message"]["chat"]["id"]) == CHAT_ID and bias_command(cfg, txt):
            market, value = bias_command(cfg, txt)
            st["tg_offset"] = max(st["tg_offset"], u["update_id"] + 1)
            tg.send(set_bias(cfg, st, market, value))
        else:
            rest.append(u)
    new_ids, touches, reacts = analyse(cfg, st, data, now)
    process_updates(tg, cfg, st, rest, now, data)
    out = st["outbox"]
    if not st["initialized"]:
        zs = active(st)
        msg = "📊 État actuel des marchés (zones sur D1, H4, H1 — confirmations en M30)\n\n"
        msg += "\n".join(bias_line(cfg, st, m["symbol"]) for m in cfg["markets"])
        msg += "\n\n" + (by_market(cfg, st, zs) if zs else "Aucune zone active pour le moment.")
        msg += "\n\nEnvoie le nom d'un marché (ex. XAUUSD) pour revoir ses zones, ou « XAUUSD haussier » pour changer son biais. /aide"
        out.append(msg)
        st["initialized"] = True
    else:
        zs = [st["zones"][i] for i in new_ids if live(st, st["zones"][i])]
        if zs:
            out.append("🆕 Nouvelles zones\n\n" + by_market(cfg, st, zs))
        for zid in touches:
            z = st["zones"].get(zid)
            if z and live(st, z):
                out.append(touch_msg(cfg, z))
        for zid, c, side in reacts:
            z = st["zones"][zid]
            if live(st, z):
                out.append(reaction_msg(cfg, z, c, side))
    st["last_run"] = now
    save_state(st)                         # d'abord la mémoire (zones + alertes à envoyer)...
    try:
        flush(tg, st)                      # ...ensuite l'envoi : rien n'est perdu ni envoyé deux fois
    except Exception as e:
        print("Envoi impossible, réessai au prochain passage :", e)
    return st


if __name__ == "__main__":
    try:
        run(sys.argv[1] if len(sys.argv) > 1 else "")
    except Exception as e:
        print("ERREUR :", e)
        sys.exit(1)
