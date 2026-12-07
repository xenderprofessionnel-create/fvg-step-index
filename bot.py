# bot.py
#!/usr/bin/env python3
"""Bot Telegram : zones OB / FVG avec logique de Liquidité et Killzones (SMC)."""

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
TFS = ["D1", "H4", "H1"]
CONF_TF = "M30"
ALL_TFS = TFS + [CONF_TF]
STATE_FILE = "bot_state.json"
CONFIG_FILE = "config.json"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", ""))
TZ_HOURS = float(os.environ.get("TZ_HOURS") or 0)

KIND_LABEL = {("FVG", "bear"): "SIBI", ("FVG", "bull"): "BISI", ("OB", "bear"): "OB", ("OB", "bull"): "OB"}
KIND_EMOJI = {"SIBI": "🔴", "BISI": "🔵", "OB": "🟣"}
DIR_WORDS = {"HAUSSIER": "bull", "HAUSSIERE": "bull", "ACHAT": "bull", "BAISSIER": "bear",
             "BAISSIERE": "bear", "VENTE": "bear", "AUTO": "auto"}

# ───────────────────────── Outils & Temps ─────────────────────────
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
    return f"{ddmm(epoch)} {hhmm(epoch)}"

def strip_acc(s):
    return "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")

def get_session(epoch):
    """Retourne (nom_session, is_silver_bullet) basé sur l'heure locale."""
    t = time.gmtime(epoch + TZ_HOURS * 3600)
    h = t.tm_hour + t.tm_min / 60.0
    
    # Asie : 02:00 - 06:00
    if 2 <= h < 6:
        return "🌙 Asie", False
    # Londres : 08:00 - 11:00 (SB: 09:00 - 10:00)
    if 8 <= h < 11:
        return "🇬🇧 Londres", (9 <= h < 10)
    # NY AM : 13:00 - 16:00 (SB: 16:00 - 17:00)
    if 13 <= h < 16:
        return "🇺🇸 NY AM", False
    if 16 <= h < 17:
        return "🇬🇧 London Close", True  # Le SB de 16h-17h tombe sur la close
    if 17 <= h < 18:
        return "🇬🇧 London Close", False
    # NY PM : 19:30 - 22:00 (SB: 20:00 - 21:00)
    if 19.5 <= h < 22:
        return "🇺🇸 NY PM", (20 <= h < 21)
    return "💤 Hors Killzone", False

def window_candles(tf, cfg):
    return (86400 // GRAN[tf]) * cfg["window_days"]

RANK = {"fraîche": 0, "touchée": 1, "cassée": 2, "morte": 3}

def label(z):
    return KIND_LABEL[(z["kind"], z["dir"])]

def conf_tfs(zone_tf):
    if zone_tf == "D1": return ["D1", "H4"]
    if zone_tf == "H4": return ["H4", "H1", "M30"]
    if zone_tf == "H1": return ["H1", "M30"]
    return []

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
    
    for zid in list(st["zones"].keys()):
        z = st["zones"][zid]
        if z.get("tf") not in TFS or z.get("kind") not in ("FVG", "OB"):
            del st["zones"][zid]
    return st

def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False, default=lambda o: o.item() if hasattr(o, "item") else str(o))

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
            if msg.get("error"): raise RuntimeError(msg["error"].get("message"))
            if msg.get("msg_type") == expect: return msg
    def candles(self, symbol, tf, count):
        last = None
        for _ in range(3):
            try:
                res = self.call({"ticks_history": symbol, "adjust_start_time": 1, "count": count, "end": "latest", "granularity": GRAN[tf], "style": "candles"}, "candles")
                return [dict(t=int(c["epoch"]), o=float(c["open"]), h=float(c["high"]), l=float(c["low"]), c=float(c["close"])) for c in res["candles"]]
            except Exception as e:
                last = e; time.sleep(2)
                try: self.ws = self._create(WS_URL, timeout=25)
                except Exception: pass
        raise RuntimeError(str(last))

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
        r = self.api("getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": json.dumps(["message", "callback_query"])})
        return r.get("result", [])
    def answer(self, cb_id, text=""):
        try: self.api("answerCallbackQuery", {"callback_query_id": cb_id, "text": text})
        except Exception: pass

# ───────────────────────── Bougies & Liquidité ─────────────────────────
def mirror(cs): return [dict(t=c["t"], o=-c["o"], h=-c["l"], l=-c["h"], c=-c["c"]) for c in cs]
def body(c): return abs(c["c"] - c["o"])
def wicks(c): return (c["h"] - max(c["o"], c["c"])) + (min(c["o"], c["c"]) - c["l"])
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
        if all(cs[k]["h"] > cs[j]["h"] for j in range(k - n, k + n + 1) if j != k): H.append((k, cs[k]["h"]))
        if all(cs[k]["l"] < cs[j]["l"] for j in range(k - n, k + n + 1) if j != k): L.append((k, cs[k]["l"]))
    return H, L

def get_asian_levels(m30_cs):
    """Calcule l'Asian High et l'Asian Low (02h-06h) pour les derniers jours."""
    levels = []
    # On groupe par jour
    days = {}
    for c in m30_cs:
        t = time.gmtime(c["t"] + TZ_HOURS * 3600)
        day_key = f"{t.tm_year}-{t.tm_mon}-{t.tm_mday}"
        if 2 <= t.tm_hour < 6:
            if day_key not in days: days[day_key] = []
            days[day_key].append(c)
    
    for day, candles in days.items():
        if len(candles) >= 4: # Au moins 2h de bougies
            ah = max(c["h"] for c in candles)
            al = min(c["l"] for c in candles)
            # On utilise le timestamp de la dernière bougie asiatique
            t_end = candles[-1]["t"]
            levels.append({"type": "Asian High", "price": ah, "t": t_end, "idx": -1})
            levels.append({"type": "Asian Low", "price": al, "t": t_end, "idx": -1})
    return levels

def find_liquidity(cs, m30_cs):
    """Détecte les pools de liquidité (EQH, EQL, Swing, Asian Levels)."""
    H, L = swings(cs, 2)
    liquidity = []
    for i in range(len(H)):
        for j in range(i+1, len(H)):
            k1, h1 = H[i]
            k2, h2 = H[j]
            if abs(h1 - h2) / h1 <= 0.001:
                liquidity.append({"type": "EQH", "price": max(h1, h2), "t": cs[k2]["t"], "idx": k2})
            else:
                liquidity.append({"type": "SH", "price": h1, "t": cs[k1]["t"], "idx": k1})
                liquidity.append({"type": "SH", "price": h2, "t": cs[k2]["t"], "idx": k2})
    for i in range(len(L)):
        for j in range(i+1, len(L)):
            k1, l1 = L[i]
            k2, l2 = L[j]
            if abs(l1 - l2) / l1 <= 0.001:
                liquidity.append({"type": "EQL", "price": min(l1, l2), "t": cs[k2]["t"], "idx": k2})
            else:
                liquidity.append({"type": "SL", "price": l1, "t": cs[k1]["t"], "idx": k1})
                liquidity.append({"type": "SL", "price": l2, "t": cs[k2]["t"], "idx": k2})
    
    if m30_cs:
        liquidity.extend(get_asian_levels(m30_cs))
        
    return sorted(liquidity, key=lambda x: x["price"])

def check_sweep(cs, fvg_idx, liq_pools, direction):
    start_idx = max(0, fvg_idx - 3)
    for c_idx in range(start_idx, fvg_idx + 1):
        c = cs[c_idx]
        for liq in liq_pools:
            if direction == "bear" and liq["type"] in ("EQH", "SH", "Asian High"):
                if c["h"] > liq["price"] and c["c"] < liq["price"]:
                    return liq
            elif direction == "bull" and liq["type"] in ("EQL", "SL", "Asian Low"):
                if c["l"] < liq["price"] and c["c"] > liq["price"]:
                    return liq
    return None

def find_target(cs, current_price, liq_pools, direction):
    targets = []
    if direction == "bear":
        for liq in liq_pools:
            if liq["type"] in ("EQL", "SL", "Asian Low") and liq["price"] < current_price:
                targets.append(liq)
    else:
        for liq in liq_pools:
            if liq["type"] in ("EQH", "SH", "Asian High") and liq["price"] > current_price:
                targets.append(liq)
    
    if not targets: return None
    return sorted(targets, key=lambda x: abs(x["price"] - current_price))[0]

def auto_direction(cs):
    H, L = swings(cs)
    if not H or not L: return "bull", "faible"
    close = cs[-1]["c"]
    if close < min(l[1] for l in L): return "bear", "structure"
    if close > max(h[1] for h in H): return "bull", "structure"
    if len(H) >= 2 and len(L) >= 2:
        if H[-1][1] < H[-2][1] and L[-1][1] < L[-2][1]: return "bear", "structure"
        if H[-1][1] > H[-2][1] and L[-1][1] > L[-2][1]: return "bull", "structure"
    return ("bear" if close < cs[0]["c"] else "bull"), "faible"

def fvgs(cs, kind):
    out = []
    for i in range(2, len(cs)):
        c1, c2, c3 = cs[i - 2], cs[i - 1], cs[i]
        if kind == "bear" and c3["h"] < c1["l"] and red(c2): out.append(dict(i=i, bot=c3["h"], top=c1["l"]))
        if kind == "bull" and c3["l"] > c1["h"] and green(c2): out.append(dict(i=i, bot=c1["h"], top=c3["l"]))
    return out

def state_from(cs, fm, k, bot, top):
    st = "fraîche"
    for j in range(k + 1, len(cs)):
        if cs[j]["c"] > top: return "cassée"
        if cs[j]["h"] >= bot: st = "touchée"
    if fm and fm["h"] >= bot: st = "touchée"
    return st

def to_real(bot, top, d): return (bot, top) if d == "bear" else (-top, -bot)

# ───────────────────────── Découverte des zones ─────────────────────────
def discover(cs, fm, tf, cfg, now, m30_data, since=None):
    if len(cs) < 20: return []
    price = (fm or cs[-1])["c"]
    min_gap = cfg["gap_atr"] * atr(cs)
    first = len(cs) - window_candles(tf, cfg)
    liq_pools = find_liquidity(cs, m30_data[0] if m30_data else None)
    
    def near(lo, hi): return 0.0 if lo <= price <= hi else min(abs(lo - price), abs(hi - price))
    cands = []
    bears, bulls = fvgs(cs, "bear"), fvgs(cs, "bull")
    
    for f in bears:
        if f["top"] - f["bot"] < min_gap or f["i"] < first: continue
        swept = check_sweep(cs, f["i"], liq_pools, "bear")
        if not swept: continue
        
        target = find_target(cs, f["bot"], liq_pools, "bear")
        
        i = f["i"]
        s = i - 1
        while s - 1 >= 0 and red(cs[s - 1]): s -= 1
        idx, k = [], s - 1
        while k >= 0 and green(cs[k]) and len(idx) < 3: idx.append(k); k -= 1
        idx.reverse()
        start = idx[0] if idx else max(0, s - 1)
        legtop = max(c["h"] for c in cs[start:i + 1])
        
        session, is_sb = get_session(cs[i]["t"])
        cands.append(dict(kind="FVG", bot=f["bot"], top=f["top"], t=cs[i]["t"], ti=cs[i]["t"], start=legtop, 
                          swept=swept, target=target, session=session, is_sb=is_sb))
                          
        valid = [k for k in idx if body(cs[k]) >= wicks(cs[k])]
        if valid:
            ob_bot = min(min(cs[k]["o"], cs[k]["c"]) for k in valid)
            ob_top = max(max(cs[k]["o"], cs[k]["c"]) for k in valid)
            if bool(ob_bot <= f["top"] and ob_top >= f["bot"]):
                cands.append(dict(kind="OB", bot=ob_bot, top=ob_top, t=cs[valid[0]]["t"], ti=cs[i]["t"], start=legtop, has_fvg=True,
                                  swept=swept, target=target, session=session, is_sb=is_sb))

    for f in bulls:
        if f["top"] - f["bot"] < min_gap or f["i"] < first: continue
        swept = check_sweep(cs, f["i"], liq_pools, "bull")
        if not swept: continue
        
        target = find_target(cs, f["top"], liq_pools, "bull")
        
        i = f["i"]
        s = i - 1
        while s - 1 >= 0 and green(cs[s - 1]): s -= 1
        idx, k = [], s - 1
        while k >= 0 and red(cs[k]) and len(idx) < 3: idx.append(k); k -= 1
        idx.reverse()
        start = idx[0] if idx else max(0, s - 1)
        legbot = min(c["l"] for c in cs[start:i + 1])
        
        session, is_sb = get_session(cs[i]["t"])
        cands.append(dict(kind="FVG", bot=f["bot"], top=f["top"], t=cs[i]["t"], ti=cs[i]["t"], start=legbot,
                          swept=swept, target=target, session=session, is_sb=is_sb))
                          
        valid = [k for k in idx if body(cs[k]) >= wicks(cs[k])]
        if valid:
            ob_bot = min(min(cs[k]["o"], cs[k]["c"]) for k in valid)
            ob_top = max(max(cs[k]["o"], cs[k]["c"]) for k in valid)
            if bool(ob_bot <= f["top"] and ob_top >= f["bot"]):
                cands.append(dict(kind="OB", bot=ob_bot, top=ob_top, t=cs[valid[0]]["t"], ti=cs[i]["t"], start=legbot, has_fvg=True,
                                  swept=swept, target=target, session=session, is_sb=is_sb))
    return cands

def refresh(z, closed, fm):
    cs = closed if z["dir"] == "bear" else mirror(closed)
    f = fm if (fm is None or z["dir"] == "bear") else mirror([fm])[0]
    k = next((j for j in range(len(cs)) if cs[j]["t"] == z["ti"]), None)
    if k is None: return
    bot, top = to_real(z["bot"], z["top"], z["dir"])
    new = state_from(cs, f, k, bot, top)
    if RANK.get(new, 0) > RANK.get(z.get("state"), 0) and z.get("state") != "morte":
        z["state"] = new

def zkey(z): return f'{z["sym"]}|{z["tf"]}|{z["kind"]}|{z["dir"]}|{z["t"]}|{z["bot"]:.6g}|{z["top"]:.6g}'

def premium(z):
    f = z.get("fib50")
    if f is None: return None
    if z["dir"] == "bear": return "fav" if z["bot"] >= f else ("cheval" if z["top"] >= f else "defav")
    return "fav" if z["top"] <= f else ("cheval" if z["bot"] <= f else "defav")

def prem_tag(z):
    p = premium(z)
    if p == "fav": return "💎 OTE"
    return "◐ à cheval sur le 0.50" if p == "cheval" else ""

# ───────────────────────── Analyse ─────────────────────────
def direction_of(cfg, st, sym, dm):
    man = st["manual"].get(sym)
    if man: return man, "manuel"
    return auto_direction(dm["D1"][0][-cfg["bias_candles"]["D1"]:])

def live(st, z, now):
    if z.get("ignored") or z.get("state") == "morte": return False
    is_recent = (now - z["t"] <= 2 * 86400)
    if z.get("state") == "cassée" and not is_recent: return False
    return True

def contact_update(z, m30, since):
    cl, fm = m30
    inside, entered = z.get("inside", False), None
    for c in cl + ([fm] if fm else []):
        if c["t"] + GRAN[CONF_TF] <= since: continue
        hit = c["h"] >= z["bot"] and c["l"] <= z["top"]
        if hit and not inside and entered is None: entered = c["t"]
        inside = hit
    z["inside"] = inside
    return entered

def register_entry(cfg, z, entered_t, data, now, touches):
    z["visits"] = z.get("visits", 0) + 1
    if now - z.get("last_alert_t", 0) >= cfg["revisit_cooldown_min"] * 60:
        z["last_alert_t"], z["touch_t"], z["watch"] = now, entered_t, True
        touches.append(str(z["id"]))

def check_confirmations(cfg, st, z, data, since, now, alerts, deaths):
    if z.get("state") == "morte": return
    tfs = conf_tfs(z["tf"])
    for tf in tfs:
        if tf not in data.get(z["sym"], {}): continue
        closed, fm = data[z["sym"]][tf]
        for c in closed:
            if c["t"] + GRAN[tf] <= since: continue
            if z["dir"] == "bear":
                in_sens, out_sens, in_zone = c["c"] < z["bot"], c["c"] > z["top"], z["bot"] <= c["c"] <= z["top"]
            else:
                in_sens, out_sens, in_zone = c["c"] > z["top"], c["c"] < z["bot"], z["bot"] <= c["c"] <= z["top"]
            
            if in_zone:
                if not z.get("inside_alerted"):
                    alerts.append((str(z["id"]), "clôture à l'intérieur"))
                    z["inside_alerted"] = True
            if in_sens:
                z["inside_alerted"] = False
                if "first_close" not in z:
                    z["first_close"] = c["c"]
                    alerts.append((str(z["id"]), "1re clôture dans le sens"))
                else:
                    plus_extreme = (c["c"] < z["first_close"]) if z["dir"] == "bear" else (c["c"] > z["first_close"])
                    if plus_extreme:
                        deaths.append((str(z["id"]), "Séquence complète validée")); return
            if out_sens:
                z["inside_alerted"] = False
                z["invalid_count"] = z.get("invalid_count", 0) + 1
                if z["invalid_count"] >= 2:
                    deaths.append((str(z["id"]), "2 clôtures hors sens")); return

def analyse(cfg, st, data, now):
    new_ids, touches, reacts, deaths, alerts = [], [], [], [], []
    since = st["last_run"] or (now - 3600)
    
    for m in cfg["markets"]:
        sym, dm = m["symbol"], data.get(m["symbol"], {})
        if not all(tf in dm for tf in ALL_TFS):
            st["bias"][sym] = {"dir": None, "src": "données indisponibles"}; continue
        d, src = direction_of(cfg, st, sym, dm)
        st["bias"][sym] = {"dir": d, "src": src}
        
    for zid, z in st["zones"].items():
        if z.get("ignored") or z.get("state") == "morte": continue
        dm = data.get(z["sym"], {}).get(z["tf"])
        if dm: refresh(z, dm[0], dm[1])
            
    index = {zkey(z): zid for zid, z in st["zones"].items()}
    for m in cfg["markets"]:
        sym = m["symbol"]
        b = st["bias"].get(sym, {})
        if not b.get("dir"): continue
        d = b["dir"]
        m30_data = data.get(sym, {}).get("M30")
        for tf in TFS:
            closed, fm = data[sym][tf]
            cs = closed if d == "bear" else mirror(closed)
            f = fm if (fm is None or d == "bear") else mirror([fm])[0]
            for c in discover(cs, f, tf, cfg, now, m30_data, since):
                bot, top = to_real(c["bot"], c["top"], d)
                rec = dict(c, sym=sym, tf=tf, dir=d, bot=bot, top=top)
                if "start" in rec: rec["start"] = rec["start"] if d == "bear" else -rec["start"]
                key = zkey(rec)
                if key in index: continue
                
                rec.update(id=st["next_id"], seen=now)
                refresh(rec, closed, fm)
                rec["ignored"] = apply_rules_to_zone(rec, st["rules"])
                st["zones"][str(rec["id"])] = rec
                index[key] = str(rec["id"])
                st["next_id"] += 1
                
                if not rec["ignored"]:
                    is_recent = (now - rec["t"] <= 2 * 86400)
                    if rec.get("state") == "fraîche" or is_recent:
                        prox_tf = conf_tfs(tf)[-1]
                        m30 = data.get(sym, {}).get(prox_tf)
                        if m30:
                            entered = contact_update(rec, m30, since)
                            if entered: register_entry(cfg, rec, entered, data, now, touches)
                            else: new_ids.append(str(rec["id"]))

    for zid, z in st["zones"].items():
        if z.get("ignored") or z.get("state") == "morte": continue
        prox_tf = conf_tfs(z["tf"])[-1]
        m30 = data.get(z["sym"], {}).get(prox_tf)
        if m30:
            entered = contact_update(z, m30, since)
            if entered: register_entry(cfg, z, entered, data, now, touches)
        check_confirmations(cfg, st, z, data, since, now, alerts, deaths)
        
    for zid, reason in deaths:
        z = st["zones"].get(zid)
        if z: z["state"] = "morte"; z["ignored"] = True
    return new_ids, touches, alerts, deaths

# ───────────────────────── Messages & Proximité ─────────────────────────
def names(cfg): return {m["symbol"]: m.get("short", m["name"]) for m in cfg["markets"]}
def dir_text(d): return "▼ baissier" if d == "bear" else "▲ haussier"

def state_tag(z):
    stt = z.get("state")
    if stt == "morte": return "☠️ morte"
    if stt == "cassée": return "✖ cassée"
    if stt == "touchée": return f"○ touchée {z.get('visits', 1)}×"
    return "● fraîche"

def zone_line(z):
    s = f'{KIND_EMOJI[label(z)]} {label(z)} {z["tf"]} #{z["id"]} : {fmt_p(z["bot"])}–{fmt_p(z["top"])}'
    if "fib50" in z: s += f' · 0.50={fmt_p(z["fib50"])}' + ("✓" if z.get("fib_touched") else "○")
    t = prem_tag(z)
    if t: s += f" · {t}"
    
    sess = z.get("session", "💤 Hors Killzone")
    sb = " 🔫 Silver Bullet" if z.get("is_sb") else ""
    s += f' · {sess}{sb}'
    s += f' · formée {dt_full(z["t"])} · {state_tag(z)}'
    
    if z.get("swept"):
        s += f'\n💧 Liquidité chassée : {z["swept"]["type"]} à {fmt_p(z["swept"]["price"])}'
    if z.get("target"):
        s += f'\n🎯 Cible (TP) : {z["target"]["type"]} à {fmt_p(z["target"]["price"])}'
    return s

def by_market(cfg, st, zs, head=""):
    nm, out, cur = names(cfg), [], None
    for z in zs:
        if z["sym"] != cur:
            cur = z["sym"]
            if out: out.extend(["", ""])
            out.append(f'{head}{nm[cur]} — {dir_text(st["bias"].get(cur, {}).get("dir", "bull"))}')
        out.append(zone_line(z))
        out.append("")
    return "\n".join(out).strip()

def touch_msg(cfg, z, reason):
    return f"🎯 CONFIRMATION — {names(cfg)[z['sym']]}\n{zone_line(z)}\n{reason}"

PRE_DEFAULTS = {"approach_atr": 1.0, "prealert_gap_min": 30, "prealert_silent": False}
def pre(cfg, key): return cfg.get(key, PRE_DEFAULTS[key])

def proximity(cfg, st, data, now):
    approaches = []
    for z in st["zones"].values():
        if z.get("ignored") or z.get("state") == "morte": continue
        is_recent = (now - z["t"] <= 2 * 86400)
        if z.get("state") == "cassée" and not is_recent: continue
        prox_tf = conf_tfs(z["tf"])[-1]
        cd = data.get(z["sym"], {}).get(prox_tf)
        if not cd or not cd[0]: continue
        if "prox_count" not in z: z["prox_count"] = 0
        if "prox_pause_until" in z:
            if now >= z["prox_pause_until"]: z["prox_count"] = 0; del z["prox_pause_until"]
            else: continue
        if z["prox_count"] >= 2: continue
        closed, fm = cd
        price = (fm or closed[-1])["c"]
        thr = pre(cfg, "approach_atr") * atr(closed)
        if thr <= 0 or price <= 0: continue
        pos = "above" if price > z["top"] else ("below" if price < z["bot"] else "in")
        d = {"above": price - z["top"], "below": z["bot"] - price}.get(pos, 0.0)
        if "pre_armed" not in z: z["pre_armed"] = d > thr
        elif pos == "in" or z.get("inside"): z["pre_armed"] = False
        elif d > 2 * thr: z["pre_armed"] = True
        elif z["pre_armed"] and d <= thr:
            approaches.append(dict(z=z, pos=pos, price=price, pct=100 * d / price))
            z["prox_count"] += 1
            if z["prox_count"] >= 2: z["prox_pause_until"] = now + 5 * GRAN["M30"]
    return approaches

def prealert_digest(cfg, st, approaches, now):
    if not st.get("prealerts", True) or not approaches: return None
    if now - st.get("last_prealert", 0) < pre(cfg, "prealert_gap_min") * 60: return None
    ap = sorted(approaches, key=lambda a: a["pct"])
    nm, out, cur = names(cfg), ["⚠️ Approche de zones"], None
    for a in ap:
        if a["z"]["sym"] != cur:
            cur = a["z"]["sym"]
            out.append(f"\n{nm[cur]} · prix {fmt_p(a['price'])}")
        out.append("• " + zone_line(a["z"]).replace("\n", " | "))
    st["last_prealert"] = now
    for a in ap: a["z"]["pre_armed"] = False
    return dict(text="\n".join(out), silent=bool(pre(cfg, "prealert_silent")))

# ───────────────────────── Commandes ─────────────────────────
KIND_WORDS = {"FVG": "FVG", "SIBI": "FVG", "BISI": "FVG", "OB": "OB"}
TOUCHED = ("touchée", "cassée")
STATE_WORDS = {"TOUCHE": TOUCHED, "TOUCHEE": TOUCHED, "TOUCHES": TOUCHED, "TOUCHES": TOUCHED,
               "CASSE": ("cassée",), "CASSEE": ("cassée",), "CASSES": ("cassée",), "CASSEES": ("cassée",),
               "FRAICHE": ("fraîche",), "FRAICHES": ("fraîche",), "SAINE": ("fraîche",), "SAINES": ("fraîche",)}
FILLER = {"DEJA", "TOUT", "TOUS", "TOUTES", "LES", "LE", "LA", "ZONE", "ZONES", "DE", "DES", "D", "L", "SUR", "POUR", "ET",
          "OU", "ENCORE", "EXISTANT", "EXISTANTS", "ACTUELLEMENT", "MARCHE", "MARCHES", "TIMEFRAME", "TIMEFRAMES",
          "TYPE", "TYPES", "EN", "DANS", "SEULEMENT", "UNIQUEMENT", "NE", "PRETE", "PRETES", "PLUS", "ATTENTION", "A", "AU", "AUX", 
          "DESACTIVE", "DESACTIVER", "DESACTIVÉ", "ACTIVE", "ACTIVER", "REACTIVE", "REACTIVER", "IGNORE", "IGNORER", "MAIS", "PAS"}
DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?$")

def local_day_start(y, m, d): return calendar.timegm((y, m, d, 0, 0, 0)) - int(TZ_HOURS * 3600)
def find_market(cfg, tokens):
    key = re.sub(r"[^A-Z0-9]", "", "".join(tokens).upper())
    for m in cfg["markets"]:
        for a in m.get("aliases", []) + [m["name"], m["symbol"], m.get("short", "")]:
            if key and key == re.sub(r"[^A-Z0-9]", "", a.upper()): return m
    return None

def parse_filter(cfg, text, now):
    toks = [t for t in re.split(r"[\s,;]+", text.replace("’", "'")) if t]
    f = dict(markets=[], tfs=[], kinds=[], states=None, rng=None, bad=[])
    items, marker, i = [], None, 0
    loc = time.gmtime(now + TZ_HOURS * 3600)
    while i < len(toks):
        raw = toks[i]
        u = strip_acc(raw).upper().replace("'", "")
        if u == "H2": u = "H4"
        dm = DATE_RE.match(u)
        if u in ALL_TFS: f["tfs"].append(u)
        elif u in KIND_WORDS: f["kinds"].append(KIND_WORDS[u])
        elif u in STATE_WORDS: f["states"] = STATE_WORDS[u]
        elif u in ("DU", "DEPUIS"): marker = "from"
        elif u in ("AU", "JUSQUAU", "JUSQUA", "AVANT", "A"): marker = "to"
        elif u == "DEBUT": items.append((marker, "debut", 0)); marker = None
        elif u in ("AUJOURDHUI", "MAINTENANT"): items.append((marker, "today", 0)); marker = None
        elif dm:
            d, mo, y = int(dm.group(1)), int(dm.group(2)), dm.group(3)
            yy = (int(y) + (2000 if len(y) == 2 else 0)) if y else loc.tm_year
            try:
                datetime.date(yy, mo, d)
                ts = local_day_start(yy, mo, d)
                if not y and ts > now + 2 * 86400: ts = local_day_start(yy - 1, mo, d)
                items.append((marker, "date", ts))
            except ValueError: f["bad"].append(raw)
            marker = None
        elif u in FILLER: pass
        else:
            mk = None
            if i + 1 < len(toks):
                mk = find_market(cfg, [raw, toks[i + 1]])
                if mk: i += 1
            mk = mk or find_market(cfg, [raw])
            if not mk: f["bad"].append(raw)
            elif mk["symbol"] not in f["markets"]: f["markets"].append(mk["symbol"])
        i += 1
    today0 = local_day_start(loc.tm_year, loc.tm_mon, loc.tm_mday)
    def lo(it): return today0 if it[1] == "today" else it[2]
    def hi(it): return it[2] + 86399 if it[1] == "date" else now
    if len(items) >= 2: f["rng"] = (lo(items[0]), hi(items[1]))
    elif items:
        if items[0][0] == "to": f["rng"] = (0, hi(items[0]))
        elif items[0][0] == "from" or items[0][1] != "date": f["rng"] = (lo(items[0]), now)
        else: f["rng"] = (lo(items[0]), hi(items[0]))
    return f

def zone_matches(z, f):
    return ((not f["markets"] or z["sym"] in f["markets"]) and (not f["tfs"] or z["tf"] in f["tfs"])
            and (not f["kinds"] or z["kind"] in f["kinds"]) and (not f["states"] or z.get("state") in f["states"])
            and (not f["rng"] or f["rng"][0] <= z["t"] <= f["rng"][1]))

def apply_rules_to_zone(z, rules):
    ignored = False
    for r in rules:
        if zone_matches(z, r["filter"]): ignored = (r["action"] == "ignore")
    return ignored

def criteria_text(cfg, f):
    nm = names(cfg)
    s = ["marchés : " + (", ".join(nm[x] for x in f["markets"]) if f["markets"] else "tous"),
         "timeframes : " + (", ".join(f["tfs"]) if f["tfs"] else "toutes"),
         "types : " + (", ".join(dict.fromkeys(f["kinds"])) if f["kinds"] else "tous")]
    if f["states"]: s.append("état : " + ("touchées+cassées" if f["states"] == TOUCHED else "/".join(f["states"])))
    if f["rng"]: s.append("formées " + ("depuis le début" if f["rng"][0] <= 0 else "du " + ddmm(f["rng"][0])) + " au " + ddmm(f["rng"][1]))
    return " · ".join(s)

def bulk_command(cfg, st, text, now, disable):
    f = parse_filter(cfg, text, now)
    verb = "/desactiver" if disable else "/activer"
    if f["bad"]: return "Je n'ai pas compris : " + ", ".join(f["bad"]) + f".\nExemple : {verb} XAUUSD H1 FVG OB"
    if not (f["markets"] or f["tfs"] or f["kinds"] or f["states"] or f["rng"]):
        return f"Précise au moins un critère. Exemples : {verb} XAUUSD H1 FVG OB"
    action = "ignore" if disable else "keep"
    st["rules"].append({"time": now, "action": action, "filter": f, "text": text})
    hit = []
    for z in st["zones"].values():
        old_ign = z.get("ignored", False)
        new_ign = apply_rules_to_zone(z, st["rules"])
        z["ignored"] = new_ign
        if new_ign != old_ign and new_ign == disable: hit.append(z)
    head = f"🚫 {len(hit)} zone(s) désactivée(s)" if disable else f"✅ {len(hit)} zone(s) réactivée(s)"
    ids = ", ".join(f'#{z["id"]}' for z in hit[:30]) + (" …" if len(hit) > 30 else "")
    return f"{head}\nRègle enregistrée — {criteria_text(cfg, f)}\n" + (ids if hit else "Aucune zone correspondante.")

HELP = ("🤖 Commandes\n"
        "• Nom d'un marché (XAUUSD, V25, V75 1s…) → ses zones actives\n"
        "• XAUUSD haussier / baissier / auto → changer le biais\n"
        "• /zones → toutes les zones actives · /liste XAUUSD → un marché\n"
        "• /vider_regles → 🟢 EFFACE TOUTES TES RÈGLES (repartir à zéro)\n"
        "• /ignorer 12 14 → abandonner des zones spécifiques\n"
        "• /garder 12 ou /garder tout · /ignorees → zones ignorées\n"
        "• /etat → biais de chaque marché\n"
        "• /attention on|off → alertes approche/sortie\n"
        "• /desactiver XAUUSD H1 FVG OB → désactive et enregistre une règle\n"
        "• /activer = l'inverse · /regles → affiche l'historique\n"
        "• /diag V50 H1 → explique le suivi d'une zone\n"
        "Analyse : D1/H4/H1 · Liquidité : EQH/EQL/Asian · Killzones actives")

def parse_args(cfg, text):
    ids, tfs, rest, words = [], [], [], []
    for tk in text.replace(",", " ").split():
        u = strip_acc(tk).upper()
        if re.fullmatch(r"#?\d+", u) and not rest: ids.append(int(u.lstrip("#")))
        elif u in ALL_TFS: tfs.append(u)
        elif u in ("TOUT", "VIEUX", "VIEUSES", "ANCIENNES") or u in DIR_WORDS: words.append(u)
        else: rest.append(tk)
    return ids, tfs, (find_market(cfg, rest) if rest else None), words

def bias_command(cfg, text):
    t = text.strip()
    if t.lower().startswith("/biais"): t = t[6:]
    elif t.startswith("/"): return None
    ids, tfs, market, words = parse_args(cfg, t)
    w = [DIR_WORDS[x] for x in words if x in DIR_WORDS]
    return (market, w[0]) if market and w else None

def set_bias(cfg, st, market, value):
    sym = market["symbol"]; nm = market.get("short", market["name"])
    if value == "auto":
        st["manual"].pop(sym, None)
        return f"✅ {nm} : retour au biais automatique (D1)."
    st["manual"][sym] = value
    old = "baissier" if value == "bull" else "haussier"
    return f"✅ {nm} : biais {dir_text(value)} (manuel). /ignorer {nm} {old} pour abandonner celles de l'ancien sens."

def apply_ignore(cfg, st, text, now):
    ids, tfs, market, words = parse_args(cfg, text)
    dirs = [DIR_WORDS[w] for w in words if DIR_WORDS.get(w) in ("bear", "bull")]
    todo = []
    if any(w in words for w in ("VIEUX", "VIEUSES", "ANCIENNES")):
        days = ids[0] if ids else 14
        todo = [z for z in st["zones"].values() if now - z["t"] > days * 86400 and (not tfs or z["tf"] in tfs) and (not market or z["sym"] == market["symbol"])]
    elif ids: todo = [z for z in st["zones"].values() if z["id"] in ids]
    elif market: todo = [z for z in st["zones"].values() if z["sym"] == market["symbol"] and (not tfs or z["tf"] in tfs) and (not dirs or z["dir"] in dirs)]
    for z in todo: z["ignored"] = True
    return todo

def handle(tg, cfg, st, text, now, data=None):
    t = text.strip()
    if t.startswith("/"):
        cmd, _, arg = t.partition(" ")
        cmd = strip_acc(cmd.lower()).split("@")[0]
        if cmd in ("/start", "/aide", "/help"): tg.send(HELP)
        elif cmd == "/vider_regles":
            st["rules"] = []
            for z in st["zones"].values(): z["ignored"] = False
            tg.send("🧹 Toutes les règles ont été effacées. Les zones ignorées par le passé sont réactivées.")
        elif cmd == "/regles":
            if not st["rules"]: tg.send("Aucune règle enregistrée.")
            else:
                msg = "📜 Historique des règles\n"
                for r in st["rules"]: msg += f"• {dt_full(r['time'])} : {'🚫 Désactiver' if r['action']=='ignore' else '✅ Activer'} — {r['text']}\n"
                tg.send(msg)
        elif cmd == "/etat":
            nz = sum(1 for z in st["zones"].values() if z.get("ignored"))
            tg.send("📍 Biais par marché\n" + "\n".join(f"{names(cfg).get(m['symbol'], m['symbol'])} : {dir_text(st['bias'].get(m['symbol'], {}).get('dir', 'bull'))}" for m in cfg["markets"]) + f"\n\nZones actives : {sum(1 for z in st['zones'].values() if live(st, z, now))} · ignorées/mortes : {nz}")
        elif cmd == "/attention":
            a = strip_acc(arg.strip().lower())
            if a in ("on", "oui", "activer", "activees"): st["prealerts"] = True; tg.send("🔔 Alertes activées.")
            elif a in ("off", "non", "stop", "couper", "coupees"): st["prealerts"] = False; tg.send("🔕 Alertes coupées.")
            else: tg.send("Alertes : " + ("activées" if st.get("prealerts", True) else "coupées") + ". Envoie /attention on|off.")
        elif cmd in ("/desactiver", "/desactive"): tg.send(bulk_command(cfg, st, arg, now, True))
        elif cmd in ("/activer", "/reactiver", "/active"): tg.send(bulk_command(cfg, st, arg, now, False))
        elif cmd == "/zones":
            zs = [z for z in st["zones"].values() if live(st, z, now)]
            tg.send("📋 Zones actives\n\n" + by_market(cfg, st, zs) if zs else "Aucune zone active.")
        elif cmd == "/liste":
            market = parse_args(cfg, arg)[2]
            if not market: tg.send("Précise le marché, par exemple : /liste XAUUSD")
            else:
                zs = [z for z in st["zones"].values() if live(st, z, now) and z["sym"] == market["symbol"]]
                tg.send("📋 " + bias_line(cfg, st, market["symbol"]) + "\n" + ("\n".join(zone_line(z) for z in zs) if zs else "Aucune zone active."))
        elif cmd == "/ignorer":
            done = apply_ignore(cfg, st, arg, now)
            tg.send(("🚫 Ignorées : " + ", ".join(f'#{z["id"]}' for z in done[:40])) if done else "Aucune zone trouvée.")
        elif cmd == "/garder":
            ids = parse_args(cfg, arg)[0]
            back = [z for z in st["zones"].values() if z.get("ignored") and (not ids or z["id"] in ids)]
            for z in back: z["ignored"] = False
            tg.send("✅ Remises : " + ", ".join(f'#{z["id"]}' for z in back) if back else "Aucune zone à remettre.")
        elif cmd == "/ignorees":
            zs = [z for z in st["zones"].values() if z.get("ignored")]
            tg.send("🚫 Zones ignorées\n" + "\n".join(zone_line(z) for z in zs) if zs else "Aucune zone ignorée.")
        elif cmd == "/diag":
            ids, tfs, market, words = parse_args(cfg, arg)
            if not market: tg.send("Exemple : /diag V50 H1")
            else:
                for tf in (tfs or ["H1"]): tg.send(diag(cfg, st, data or {}, market, tf, now))
        else: tg.send("Commande inconnue. /aide")
        return

    disable_pattern = re.compile(r"(?i)\b(ne prête plus attention aux?|ne prete plus attention aux?|désactive|desactive|désactivé|desactive|ignore|ignorer)\b")
    enable_pattern = re.compile(r"(?i)\b(active|activer|réactive|reactive|prête attention aux?|prete attention aux?)\b")
    m_dis, m_en = disable_pattern.search(t), enable_pattern.search(t)
    if m_dis and not m_en: tg.send(bulk_command(cfg, st, disable_pattern.sub("", t).strip(), now, True)); return
    if m_en and not m_dis: tg.send(bulk_command(cfg, st, enable_pattern.sub("", t).strip(), now, False)); return
    market = parse_args(cfg, t)[2]
    if market:
        zs = [z for z in st["zones"].values() if live(st, z, now) and z["sym"] == market["symbol"]]
        tg.send("📋 " + bias_line(cfg, st, market["symbol"]) + "\n" + ("\n".join(zone_line(z) for z in zs) if zs else "Aucune zone active."))
    else: tg.send("Je n'ai pas reconnu ce marché. /aide")

def bias_line(cfg, st, sym):
    b = st["bias"].get(sym, {})
    nm = names(cfg).get(sym, sym)
    if not b.get("dir"): return f"{nm} : ⚠️ données indisponibles"
    src = {"manuel": "manuel", "structure": "auto D1", "faible": "auto D1, tendance faible"}[b["src"]]
    return f"{nm} : {dir_text(b['dir'])} ({src})"

def diag(cfg, st, data, market, tf, now):
    sym, nm = market["symbol"], market.get("short", market["name"])
    d = st["bias"].get(sym, {}).get("dir")
    dm = data.get(sym, {}).get(tf)
    if not d or not dm: return f"{nm} {tf} : données indisponibles."
    closed, fm = dm
    cs = closed if d == "bear" else mirror(closed)
    m30_data = data.get(sym, {}).get("M30")
    liq_pools = find_liquidity(cs, m30_data[0] if m30_data else None)
    found = fvgs(cs, "bear" if d == "bear" else "bull")
    lines = [f"🔍 {nm} {tf} — biais {dir_text(d)} · {len(closed)} bougies"]
    if not found: return "\n".join(lines) + "\nAucun FVG trouvé."
    
    for fv in reversed(found[-10:]):
        i = fv["i"]
        swept = check_sweep(cs, i, liq_pools, d)
        bot, top = to_real(fv["bot"], fv["top"], d)
        if swept:
            lines.append(f"• {ddmm(cs[i]['t'])} {hhmm(cs[i]['t'])} · {fmt_p(bot)}–{fmt_p(top)} · ✅ Sweep {swept['type']} à {fmt_p(swept['price'])}")
        else:
            lines.append(f"• {ddmm(cs[i]['t'])} {hhmm(cs[i]['t'])} · {fmt_p(bot)}–{fmt_p(top)} · ❌ Pas de sweep de liquidité")
    return "\n".join(lines)

def process_updates(tg, cfg, st, ups, now, data=None):
    for u in ups:
        st["tg_offset"] = max(st["tg_offset"], u["update_id"] + 1)
        try:
            if "callback_query" in u:
                cq = u["callback_query"]
                if str(cq.get("message", {}).get("chat", {}).get("id")) != CHAT_ID: continue
                kind, _, zid = cq.get("data", "").partition(":")
                z = st["zones"].get(zid)
                if kind == "ign" and z:
                    z["ignored"] = True
                    tg.answer(cq["id"], f"#{zid} ignorée")
                    tg.send(f'🚫 #{zid} ignorée. /garder {zid} pour la remettre.')
                else: tg.answer(cq["id"], "Zone introuvable")
            elif "message" in u and "text" in u["message"]:
                if str(u["message"]["chat"]["id"]) != CHAT_ID: continue
                handle(tg, cfg, st, u["message"]["text"], now, data)
        except Exception as e: print("Erreur commande :", e)

def flush(tg, st):
    while st["outbox"]:
        item = st["outbox"][0]
        if isinstance(item, dict): tg.send(item["text"], silent=item.get("silent", False))
        else: tg.send(item)
        st["outbox"].pop(0)
        save_state(st)

def run(mode="", deriv=None, tg=None, now=None):
    cfg = load_config()
    if mode == "reset":
        try: os.remove(STATE_FILE)
        except OSError: pass
    st = load_state()
    now = now or int(time.time())
    tg = tg or Telegram()
    try: flush(tg, st)
    except Exception as e: print("Envoi en attente impossible :", e)
    
    deriv = deriv or Deriv()
    data = {}
    for m in cfg["markets"]:
        for tf in ALL_TFS:
            try:
                cs = deriv.candles(m["symbol"], tf, window_candles(tf, cfg) + 20)
                data.setdefault(m["symbol"], {})[tf] = split(cs, GRAN[tf], now)
            except Exception as e: print(f'Données indisponibles {m["symbol"]} {tf} : {e}')
                
    ups = tg.updates(st["tg_offset"])
    rest = []
    for u in ups:
        txt = u.get("message", {}).get("text") if "message" in u else None
        if txt and str(u["message"]["chat"]["id"]) == CHAT_ID and bias_command(cfg, txt):
            market, value = bias_command(cfg, txt)
            st["tg_offset"] = max(st["tg_offset"], u["update_id"] + 1)
            tg.send(set_bias(cfg, st, market, value))
        else: rest.append(u)
            
    new_ids, touches, alerts, deaths = analyse(cfg, st, data, now)
    process_updates(tg, cfg, st, rest, now, data)
    approaches = proximity(cfg, st, data, now)
    out = st["outbox"]
    
    if not st["initialized"]:
        for z in st["zones"].values():
            is_recent = (now - z["t"] <= 2 * 86400)
            if z.get("state") != "fraîche" and not is_recent:
                z["ignored"] = True
                z["state"] = "morte"
                
        zs = [z for z in st["zones"].values() if live(st, z, now)]
        if not zs: out.append("Aucune zone valide (ayant chassé une liquidité) à surveiller pour le moment.")
        else:
            msg = "📊 Zones actives (SMC - Liquidité & Killzones)\n\n"
            msg += "\n\n".join(bias_line(cfg, st, m["symbol"]) for m in cfg["markets"])
            msg += "\n\n" + by_market(cfg, st, zs)
            out.append(msg)
        st["initialized"] = True
    else:
        zs_new = [st["zones"][i] for i in new_ids if live(st, st["zones"][i], now)]
        if zs_new: out.append("🆕 Nouvelles zones (SMC)\n\n" + by_market(cfg, st, zs_new))
        for zid in touches:
            z = st["zones"].get(zid)
            if z and live(st, z, now): out.append(touch_msg(cfg, z, "Le prix est revenu sur la zone."))
        for zid, reason in alerts:
            z = st["zones"].get(zid)
            if z and live(st, z, now): out.append(touch_msg(cfg, z, f"Confirmation : {reason}"))
        msg = prealert_digest(cfg, st, approaches, now)
        if msg: out.append(msg)
            
    st["last_run"] = now
    save_state(st)
    try: flush(tg, st)
    except Exception as e: print("Envoi impossible, réessai au prochain passage :", e)
    return st

if __name__ == "__main__":
    try: run(sys.argv[1] if len(sys.argv) > 1 else "")
    except Exception as e: print("ERREUR :", e); sys.exit(1)
