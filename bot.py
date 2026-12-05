# bot.py
#!/usr/bin/env python3
"""Bot Telegram : zones OB / FVG (SIBI, BISI) / IFVG / BPR sur D1, H4, H1 (marchés Deriv).

 - Le biais vient du D1 (ou de ta décision manuelle) et vaut pour toutes les timeframes.
 - Zones : D1, H4, H1 uniquement. M30 sert exclusivement aux confirmations/clôtures.
 - Fenêtre d'analyse = 1 mois de bougies par timeframe.
 - Une zone identifiée reste active tant que tu ne l'ignores pas.
 - /desactiver et /activer créent des règles persistantes qui s'appliquent aux futures zones.
 - Comprend le langage naturel : "ne prête plus attention aux IFVG", "XAUUSD désactivé IFVG en H1 H2"...
 - Alertes : nouvelle zone, retour du prix sur une zone, clôture M30.
 - /attention on|off pour les alertes d'approche/sortie.

  python bot.py          -> un passage
  python bot.py reset    -> efface la mémoire
"""
import calendar
import datetime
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
TFS = ["D1", "H4", "H1"]                     # où l'on cherche des zones
CONF_TF = "M30"                              # timeframe des confirmations
ALL_TFS = TFS + [CONF_TF]                    # pour clôtures et filtres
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


def dt_full(epoch):
    """Date et heure locales : '04/12 14:00'."""
    return f"{ddmm(epoch)} {hhmm(epoch)}"


def strip_acc(s):
    return "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")


def window_candles(tf, cfg):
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
                 ("bias", {}), ("manual", {}), ("last_run", None), ("outbox", []),
                 ("prealerts", True), ("last_prealert", 0), ("rules", [])):
        st.setdefault(k, v)
    
    # 🟢 PURGE : Supprime toutes les zones dont la timeframe n'est pas dans TFS (ex: M30, M15)
    for zid in list(st["zones"].keys()):
        if st["zones"][zid].get("tf") not in TFS:
            del st["zones"][zid]
            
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
    if len(cs) < 20:
        return []
    price = (fm or cs[-1])["c"]
    min_gap = cfg["gap_atr"] * atr(cs)
    first = len(cs) - window_candles(tf, cfg)

    def near(lo, hi):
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
    L'état est MONOTONE : il ne régresse jamais (fraîche -> touchée -> cassée)."""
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
    new = state_from(cs, f, k, bot, top)
    if RANK[new] > RANK.get(z.get("state"), 0):
        z["state"] = new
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


# ───────────────────────── Passage d'analyse ─────────────────────────
def direction_of(cfg, st, sym, dm):
    man = st["manual"].get(sym)
    if man:
        return man, "manuel"
    d, src = auto_direction(dm["D1"][0][-cfg["bias_candles"]["D1"]:])
    return d, src


def live(st, z):
    return not z.get("ignored")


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
    new_ids, touches, reacts = [], [], []
    since = st["last_run"] or (now - 3600)
    for m in cfg["markets"]:
        sym, dm = m["symbol"], data.get(m["symbol"], {})
        if not all(tf in dm for tf in ALL_TFS):
            st["bias"][sym] = {"dir": None, "src": "données indisponibles"}
            continue
        d, src = direction_of(cfg, st, sym, dm)
        st["bias"][sym] = {"dir": d, "src": src}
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
                
                # 🟢 CORRECTION ICI : Calcul de l'état AVANT d'appliquer les règles
                rec.update(id=st["next_id"], seen=now)
                refresh(rec, closed, fm) 
                rec["ignored"] = apply_rules_to_zone(rec, st["rules"])
                
                retro = rec.pop("retro", False)
                st["zones"][str(rec["id"])] = rec
                index[key] = str(rec["id"])
                st["next_id"] += 1
                
                if not rec["ignored"]:
                    m30 = data.get(sym, {}).get(CONF_TF)
                    entered = contact_update(rec, m30, since) if m30 else None
                    if retro or entered is not None:
                        register_entry(cfg, rec, entered if entered is not None else (now // GRAN[CONF_TF]) * GRAN[CONF_TF],
                                       data, now, touches)
                    else:
                        new_ids.append(str(rec["id"]))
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
    out.sort(key=lambda z: (z["sym"], ALL_TFS.index(z["tf"]), z["id"]))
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
        s += f' · 0.50={fmt_p(z["fib50"])}' + ("✓" if z.get("fib_touched") else "○")
    if z["kind"] == "OB":
        s += " · dans FVG" if z.get("in_fvg") else " · hors FVG"
    t = prem_tag(z)
    if t:
        s += f" · {t}"
    s += conf_tag(z)
    s += f' · formée {dt_full(z["t"])} · {state_tag(z)}'
    return s


def by_market(cfg, st, zs, head=""):
    nm, out, cur = names(cfg), [], None
    for z in zs:
        if z["sym"] != cur:
            cur = z["sym"]
            if out:
                out.append("")
                out.append("")  # Espace supplémentaire entre les marchés
            out.append(f'{head}{nm[cur]} — {dir_text(st["bias"][cur]["dir"])}')
        out.append(zone_line(z))
    return "\n".join(out).strip()


def buttons_for(zs, per=3, limit=15):
    btn = [{"text": f'🚫 #{z["id"]}', "callback_data": f'ign:{z["id"]}'} for z in zs[:limit]]
    return [btn[i:i + per] for i in range(0, len(btn), per)] or None


def touch_msg(cfg, z, tc_text=""):
    nm = names(cfg)[z["sym"]]
    v = z.get("visits", 1)
    when = "en cours" if z.get("touch_forming") else "clôturée"
    hist = "1re visite" if v <= 1 else f"visite n°{v}"
    if z.get("state") == "cassée":
        hist += " · ⚠️ déjà cassée"
    return (f"🎯 RETOUR SUR ZONE — {nm}\n{zone_line(z)}\n"
            f"Contact {z['tf']} {when}, vers {hhmm(z['touch_t'])} · {hist}")


# ───────────────────────── Alertes « attention » ─────────────────────────
PRE_DEFAULTS = {"approach_atr": 1.0,
                "prealert_cooldown_min": 180,
                "prealert_gap_min": 30,
                "prealert_max_lines": 8,
                "prealert_silent": False}


def pre(cfg, key):
    return cfg.get(key, PRE_DEFAULTS[key])


def proximity(cfg, st, data, now):
    approaches, exits = [], []
    for z in st["zones"].values():
        if z.get("ignored"):
            continue
        m30 = data.get(z["sym"], {}).get(CONF_TF)
        if not m30 or not m30[0]:
            continue
        closed, fm = m30
        price, thr = (fm or closed[-1])["c"], pre(cfg, "approach_atr") * atr(closed)
        if thr <= 0 or price <= 0:
            continue
        pos = "above" if price > z["top"] else ("below" if price < z["bot"] else "in")
        d = {"above": price - z["top"], "below": z["bot"] - price}.get(pos, 0.0)
        prev, z["pos"] = z.get("pos"), pos
        if "pre_armed" not in z:
            z["pre_armed"] = d > thr
        elif pos == "in" or z.get("inside"):
            z["pre_armed"] = False
        elif d > 2 * thr:
            z["pre_armed"] = True
        elif z["pre_armed"] and d <= thr:
            approaches.append(dict(z=z, pos=pos, price=price, pct=100 * d / price))
        if fm and z.get("watch") and prev == "in" and pos != "in" and z.get("exit_for") != z.get("touch_t"):
            close_t = fm["t"] + GRAN[CONF_TF]
            exits.append(dict(z=z, pos=pos, price=price, close_t=close_t, mins=max(1, (close_t - now) // 60)))
    return approaches, exits


def pre_line(z):
    s = f'{KIND_EMOJI[label(z)]} {label(z)} {z["tf"]} #{z["id"]} : {fmt_p(z["bot"])}–{fmt_p(z["top"])}'
    t = prem_tag(z)
    return s + (f" · {t}" if t else "") + conf_tag(z)


def prealert_digest(cfg, st, approaches, exits, now):
    if not st.get("prealerts", True):
        return None
    gap_ok = now - st.get("last_prealert", 0) >= pre(cfg, "prealert_gap_min") * 60
    cool = pre(cfg, "prealert_cooldown_min") * 60
    ap = sorted((a for a in approaches if gap_ok and now - a["z"].get("pre_t", 0) >= cool), key=lambda a: a["pct"])
    ex = sorted(exits, key=lambda a: a["close_t"])
    if not ap and not ex:
        return None
    room = pre(cfg, "prealert_max_lines")
    ex_show = ex[:room]
    ap_show = ap[:max(0, room - len(ex_show))]
    nm, parts = names(cfg), []

    def section(title, items, line):
        out, cur = [title], None
        for a in sorted(items, key=lambda a: (a["z"]["sym"], a.get("pct", 0))):
            if a["z"]["sym"] != cur:
                cur = a["z"]["sym"]
                out.append(f"\n{nm[cur]} · prix {fmt_p(a['price'])}")
            out.append("• " + line(a))
        parts.append("\n".join(out))

    def ap_line(a):
        return f'{pre_line(a["z"])} · prix à {a["pct"]:.2f} % ' + ("sous la zone" if a["pos"] == "below" else "au-dessus de la zone")

    def ex_line(a):
        z = a["z"]
        with_bias = (a["pos"] == "below") == (z["dir"] == "bear")
        return (f'{pre_line(z)} · sorti {"bas" if a["pos"] == "below" else "haut"} '
                + ("biais ✔" if with_bias else "contre biais ⚠️")
                + f' · clôture M30 à {hhmm(a["close_t"])} (~{a["mins"]} min)')

    if ap_show:
        section("⚠️ Le prix s'approche de zones", ap_show, ap_line)
    if ex_show:
        section("↗️ Sortie en cours (bougie M30 non clôturée)", ex_show, ex_line)
    left = (len(ap) - len(ap_show)) + (len(ex) - len(ex_show))
    if left:
        parts.append(f"… +{left} zone(s) (voir /zones)")
    for a in ap_show:
        a["z"]["pre_armed"], a["z"]["pre_t"] = False, now
    if ap_show:
        st["last_prealert"] = now
    for a in ex_show:
        a["z"]["exit_for"] = a["z"].get("touch_t")
    return dict(text="\n\n".join(parts), silent=bool(pre(cfg, "prealert_silent")))


# ───────────────────────── Confluence, clôtures, règles ─────────────────────────
def conf_tag(z):
    return f" · 🔗 aussi en {'+'.join(z['conf'])}" if z.get("conf") else ""


def tag_confluence(st):
    groups = {}
    for z in st["zones"].values():
        z["conf"] = []
        if not z.get("ignored"):
            groups.setdefault((z["sym"], z["dir"]), []).append(z)
    for zs in groups.values():
        for z in zs:
            tfs = {o["tf"] for o in zs if o["tf"] != z["tf"] and o["bot"] <= z["top"] and o["top"] >= z["bot"]}
            z["conf"] = [tf for tf in TFS if tf in tfs]


def candle_closes(cfg, st, data, since, now):
    ev = {}
    for zid, z in st["zones"].items():
        if z.get("ignored"):
            continue
        last = z.setdefault("cl", {})
        for tf in ALL_TFS:
            g, cd = GRAN[tf], data.get(z["sym"], {}).get(tf)
            if g > GRAN[z["tf"]] or not cd:
                continue
            new = []
            for c in reversed(cd[0]):
                if c["t"] + g <= since:
                    break
                new.append(c)
            for c in reversed(new):
                cls = "above" if c["c"] > z["top"] else ("below" if c["c"] < z["bot"] else "in")
                wick = ("up" if (c["h"] > z["top"] and c["c"] <= z["top"])
                        else ("down" if (c["l"] < z["bot"] and c["c"] >= z["bot"]) else None))
                key, prev = [cls, wick], last.get(tf)
                touch = c["h"] >= z["bot"] and c["l"] <= z["top"]
                last[tf] = key
                if key != prev and (touch or (prev and prev[0] == "in")):
                    ev.setdefault(zid, []).append((tf, cls, wick))
    return ev


CLS_TXT = {"above": "au-dessus", "below": "en dessous", "in": "à l'intérieur"}
WICK_TXT = {"up": "mèche au-dessus", "down": "mèche sous la zone"}


def close_digest(cfg, st, ev, now):
    items = [(st["zones"][zid], e) for zid, e in ev.items() if zid in st["zones"]]
    if not items:
        return None
    room, nm, cur = cfg.get("close_max_lines", 12), names(cfg), None
    out = ["🕯️ CLÔTURES SUR ZONES"]
    items.sort(key=lambda it: (it[0]["sym"], ALL_TFS.index(it[0]["tf"]), it[0]["id"]))
    for z, e in items[:room]:
        if z["sym"] != cur:
            cur = z["sym"]
            if len(out) > 1:
                out.append("")
                out.append("")  # Espace supplémentaire entre les marchés
            out.append(nm[cur])
        parts = []
        last_ev = {tf: (tf, cls, wick) for tf, cls, wick in e}
        for tf, cls, wick in sorted(last_ev.values(), key=lambda x: ALL_TFS.index(x[0])):
            s = f"{tf} : " + (f"{WICK_TXT[wick]}, clôture " if wick else "clôture ") + CLS_TXT[cls]
            if cls != "in":
                s += " ✔" if (cls == "below") == (z["dir"] == "bear") else " ⚠️"
            parts.append(s)
        n = max(len({tf for tf, c2, _ in e if c2 == cls}) for _, cls, _ in e)
        out.append("• " + pre_line(z) + "\n   " + " · ".join(parts) + (f"\n   ✅ {n} TF concordantes" if n >= 2 else ""))
    if len(items) > room:
        out.append(f"\n… +{len(items) - room} zone(s) (voir /zones)")
    out.append("\n✔ = sens du biais · ⚠️ = contre le biais")
    return dict(text="\n".join(out), silent=False)


KIND_WORDS = {"FVG": "FVG", "SIBI": "FVG", "BISI": "FVG", "IFVG": "IFVG", "BPR": "BPR", "OB": "OB"}
TOUCHED = ("touchée", "cassée")
STATE_WORDS = {"TOUCHE": TOUCHED, "TOUCHEE": TOUCHED, "TOUCHES": TOUCHED, "TOUCHEES": TOUCHED,
               "CASSE": ("cassée",), "CASSEE": ("cassée",), "CASSES": ("cassée",), "CASSEES": ("cassée",),
               "FRAICHE": ("fraîche",), "FRAICHES": ("fraîche",), "SAINE": ("fraîche",), "SAINES": ("fraîche",)}
FILLER = {"DEJA", "TOUT", "TOUS", "TOUTES", "LES", "LE", "LA", "ZONE", "ZONES", "DE", "DES", "D", "L", "SUR", "POUR", "ET",
          "OU", "ENCORE", "EXISTANT", "EXISTANTS", "ACTUELLEMENT", "MARCHE", "MARCHES", "TIMEFRAME", "TIMEFRAMES",
          "TYPE", "TYPES", "EN", "DANS", "SEULEMENT", "UNIQUEMENT",
          "NE", "PRETE", "PRETES", "PLUS", "ATTENTION", "A", "AU", "AUX", 
          "DESACTIVE", "DESACTIVER", "DESACTIVÉ", "ACTIVE", "ACTIVER", "REACTIVE", "REACTIVER", 
          "IGNORE", "IGNORER", "MAIS", "PAS"}
DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?$")


def local_day_start(y, m, d):
    return calendar.timegm((y, m, d, 0, 0, 0)) - int(TZ_HOURS * 3600)


def parse_filter(cfg, text, now):
    toks = [t for t in re.split(r"[\s,;]+", text.replace("’", "'")) if t]
    f = dict(markets=[], tfs=[], kinds=[], states=None, rng=None, bad=[])
    items, marker, i = [], None, 0
    loc = time.gmtime(now + TZ_HOURS * 3600)
    while i < len(toks):
        raw = toks[i]
        u = strip_acc(raw).upper().replace("'", "")
        
        # 🟢 Correction automatique de H2 en H4
        if u == "H2":
            u = "H4"
            
        dm = DATE_RE.match(u)
        if u in ALL_TFS:
            f["tfs"].append(u)
        elif u in KIND_WORDS:
            f["kinds"].append(KIND_WORDS[u])
        elif u in STATE_WORDS:
            f["states"] = STATE_WORDS[u]
        elif u in ("DU", "DEPUIS"):
            marker = "from"
        elif u in ("AU", "JUSQUAU", "JUSQUA", "AVANT", "A"):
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
        elif u in FILLER:
            pass
        else:
            mk = None
            if i + 1 < len(toks):
                mk = find_market(cfg, [raw, toks[i + 1]])
                if mk:
                    i += 1
            mk = mk or find_market(cfg, [raw])
            if not mk:
                f["bad"].append(raw)
            elif mk["symbol"] not in f["markets"]:
                f["markets"].append(mk["symbol"])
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
    return ((not f["markets"] or z["sym"] in f["markets"]) and (not f["tfs"] or z["tf"] in f["tfs"])
            and (not f["kinds"] or z["kind"] in f["kinds"]) and (not f["states"] or z.get("state") in f["states"])
            and (not f["rng"] or f["rng"][0] <= z["t"] <= f["rng"][1]))


def apply_rules_to_zone(z, rules):
    """Parcourt le registre des règles. La dernière règle qui correspond à la zone gagne."""
    ignored = False
    for r in rules:
        if zone_matches(z, r["filter"]):
            ignored = (r["action"] == "ignore")
    return ignored


def criteria_text(cfg, f):
    nm = names(cfg)
    s = ["marchés : " + (", ".join(nm[x] for x in f["markets"]) if f["markets"] else "tous"),
         "timeframes : " + (", ".join(f["tfs"]) if f["tfs"] else "toutes"),
         "types : " + (", ".join(dict.fromkeys(f["kinds"])) if f["kinds"] else "tous")]
    if f["states"]:
        s.append("état : " + ("touchées+cassées" if f["states"] == TOUCHED else "/".join(f["states"])))
    if f["rng"]:
        s.append("formées " + ("depuis le début" if f["rng"][0] <= 0 else "du " + ddmm(f["rng"][0])) + " au " + ddmm(f["rng"][1]))
    return " · ".join(s)


def bulk_command(cfg, st, text, now, disable):
    f = parse_filter(cfg, text, now)
    verb = "/desactiver" if disable else "/activer"
    if f["bad"]:
        return "Je n'ai pas compris : " + ", ".join(f["bad"]) + f".\nExemple : {verb} XAUUSD H1 IFVG BPR"
    if not (f["markets"] or f["tfs"] or f["kinds"] or f["states"] or f["rng"]):
        return (f"Précise au moins un critère. Exemples :\n{verb} XAUUSD H1 IFVG BPR\n{verb} XAUUSD V50 touchées\n"
                f"{verb} XAUUSD du début au 30/11 IFVG OB\n{verb} V50 du 27/11 à aujourd'hui")
    
    # 1. Enregistrer la règle
    action = "ignore" if disable else "keep"
    st["rules"].append({"time": now, "action": action, "filter": f, "text": text})
    
    # 2. Appliquer le registre complet à toutes les zones existantes
    hit = []
    for z in st["zones"].values():
        old_ign = z.get("ignored", False)
        new_ign = apply_rules_to_zone(z, st["rules"])
        z["ignored"] = new_ign
        if new_ign != old_ign and new_ign == disable:
            hit.append(z)
            
    head = f"🚫 {len(hit)} zone(s) désactivée(s)" if disable else f"✅ {len(hit)} zone(s) réactivée(s)"
    ids = ", ".join(f'#{z["id"]}' for z in hit[:30]) + (" …" if len(hit) > 30 else "")
    return (f"{head}\nRègle enregistrée — {criteria_text(cfg, f)}\n" + (ids if hit else "Aucune zone actuellement en mémoire ne correspond.")
            + "\nCette règle s'appliquera aussi aux futures zones. /regles pour voir l'historique.")


HELP = ("🤖 Commandes\n"
        "• Nom d'un marché (XAUUSD, V25, V75 1s…) → ses zones actives\n"
        "• XAUUSD haussier / baissier / auto → changer le biais\n"
        "• /zones → toutes les zones actives · /liste XAUUSD → un marché\n"
        "• /ignorer 12 14 → abandonner des zones spécifiques\n"
        "• /garder 12 ou /garder tout · /ignorees → zones ignorées\n"
        "• /etat → biais de chaque marché\n"
        "• /attention on|off → alertes approche/sortie\n"
        "• /desactiver XAUUSD H1 IFVG BPR → désactive et enregistre une règle permanente\n"
        "• /activer = l'inverse · /regles → affiche l'historique de tes ordres\n"
        "• /diag V50 H1 → explique le suivi d'une zone\n"
        "Analyse zones : D1/H4/H1 · Clôtures : D1/H4/H1/M30")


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
        elif u in ALL_TFS:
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
    return (f"✅ {nm} : biais {dir_text(value)} (manuel). Zones "
            f"{'de vente' if value == 'bear' else 'd’achat'} sur D1, H4, H1. "
            f"/ignorer {nm} {old} pour abandonner celles de l'ancien sens.")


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
        elif cmd == "/regles":
            if not st["rules"]:
                tg.send("Aucune règle enregistrée.")
            else:
                msg = "📜 Historique des règles (de la plus ancienne à la plus récente)\n"
                for r in st["rules"]:
                    dt = dt_full(r["time"])
                    act = "🚫 Désactiver" if r["action"] == "ignore" else "✅ Activer"
                    msg += f"• {dt} : {act} — {r['text']}\n"
                msg += "\nLa règle la plus récente gagne en cas de conflit."
                tg.send(msg)
        elif cmd == "/etat":
            nz = sum(1 for z in st["zones"].values() if z.get("ignored"))
            tg.send("📍 Biais par marché\n" + "\n".join(bias_line(cfg, st, m["symbol"]) for m in cfg["markets"]) +
                    f"\n\nZones actives : {len(active(st))} · ignorées : {nz}")
        elif cmd == "/attention":
            a = strip_acc(arg.strip().lower())
            if a in ("on", "oui", "activer", "activees"):
                st["prealerts"] = True
                tg.send("🔔 Alertes approche/sortie : activées.")
            elif a in ("off", "non", "stop", "couper", "coupees"):
                st["prealerts"] = False
                tg.send("🔕 Alertes approche/sortie : coupées. /attention on pour les remettre.")
            else:
                tg.send("Alertes : " + ("activées" if st.get("prealerts", True) else "coupées")
                        + ". Envoie /attention on ou /attention off.")
        elif cmd in ("/desactiver", "/desactive"):
            tg.send(bulk_command(cfg, st, arg, now, True))
        elif cmd in ("/activer", "/reactiver", "/active"):
            tg.send(bulk_command(cfg, st, arg, now, False))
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
                    if done else "Aucune zone trouvée. Exemple : /ignorer 12 14 ou /ignorer vieux 14")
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

    # 🟢 DÉTECTION DU LANGAGE NATUREL POUR DÉSACTIVER/ACTIVER
    disable_pattern = re.compile(r"(?i)\b(ne prête plus attention aux?|ne prete plus attention aux?|désactive|desactive|désactivé|desactive|ignore|ignorer)\b")
    enable_pattern = re.compile(r"(?i)\b(active|activer|réactive|reactive|prête attention aux?|prete attention aux?)\b")
    
    m_dis = disable_pattern.search(t)
    m_en = enable_pattern.search(t)
    
    if m_dis and not m_en:
        cleaned = disable_pattern.sub("", t).strip()
        tg.send(bulk_command(cfg, st, cleaned, now, True))
        return
    if m_en and not m_dis:
        cleaned = enable_pattern.sub("", t).strip()
        tg.send(bulk_command(cfg, st, cleaned, now, False))
        return

    words = t.split(None, 1)
    first = strip_acc(words[0].lower()) if words else ""
    if first in ("desactive", "desactiver", "activer", "active", "reactiver", "reactive"):
        tg.send(bulk_command(cfg, st, words[1] if len(words) > 1 else "", now, first.startswith("des")))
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
    lines = [f"🔍 {nm} {tf} — biais {dir_text(d)} · {len(closed)} bougies · fenêtre {wc} bougies "
             f"({cfg['window_days']}j) · {name} < {fmt_p(min_gap)} ignorés"]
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
            why = f"❌ hors fenêtre (>{wc} bougies)"
        elif z:
            why = f"✅ suivi #{z['id']}" + (" (ignoré)" if z.get("ignored") else "")
        else:
            why = f"⏳ pas parmi les {cfg['nearest']} plus proches (suivi si prix le touche)"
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
    now = now or int(time.time())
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
    approaches, exits = proximity(cfg, st, data, now)
    tag_confluence(st)
    closes = candle_closes(cfg, st, data, st["last_run"] or (now - 3600), now)
    out = st["outbox"]
    if not st["initialized"]:
        zs = active(st)
        msg = "📊 État actuel des marchés (zones D1, H4, H1)\n\n"
        msg += "\n".join(bias_line(cfg, st, m["symbol"]) for m in cfg["markets"])
        msg += "\n\n" + (by_market(cfg, st, zs) if zs else "Aucune zone active.")
        msg += "\n\nNom d'un marché (ex. XAUUSD) pour ses zones, ou « XAUUSD haussier » pour changer le biais. /aide"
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
        msg = close_digest(cfg, st, closes, now)
        if msg:
            out.append(msg)
        msg = prealert_digest(cfg, st, approaches, exits, now)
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
