#!/usr/bin/env python3
"""Bot Telegram – alerte dès qu'un FVG est TOUCHÉ (bougie en cours ou clôturée).
Marchés : EURUSD, XAUUSD (Deriv). Timeframes : M15, M30, H1.
Aucune autre règle (pas de tendance, pas de Fibonacci). Haussier ou baissier : on alerte.
Réglages ON/OFF par marché et par timeframe via /menu, /on, /off, /histo.
"""
import json
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from websocket import create_connection

DIR = os.path.dirname(os.path.abspath(__file__))
CFG_FILE = os.path.join(DIR, "config.json")
STATE_FILE = os.path.join(DIR, "fvg_state.json")
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT = str(os.environ.get("TELEGRAM_CHAT_ID", ""))
TF_SEC = {"M15": 900, "M30": 1800, "H1": 3600}
MAX_TOUCH_AGE_SEC = 48 * 3600  # Fenêtre de détection des touches récentes (48h)
MAX_HISTORY = 20


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


CFG = load(CFG_FILE, {})
MARKETS = CFG.get("markets", {
    "EURUSD": {"symbol": "frxEURUSD", "digits": 5},
    "XAUUSD": {"symbol": "frxXAUUSD", "digits": 2},
})
TFS = CFG.get("timeframes", ["M15", "M30", "H1"])
CANDLES = int(CFG.get("candles", 300))
MAX_AGE = int(CFG.get("fvg_max_age_candles", 150))
MIN_GAP = float(CFG.get("min_gap_price", 0))  # 0 = aucun filtre
TZ = ZoneInfo(CFG.get("timezone", "Africa/Lubumbashi"))
APP_ID = str(CFG.get("deriv_app_id", "1089"))

ALIASES = {
    "or": "XAUUSD",
    "gold": "XAUUSD",
    "xau": "XAUUSD",
    "xauusd": "XAUUSD",
    "eur": "EURUSD",
    "eurusd": "EURUSD",
}


# ---------------- Telegram ----------------
def tg(method, **data):
    if not TOKEN:
        print("[TG]", method, data)
        return {}
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=data, timeout=20)
        return r.json()
    except Exception as e:
        print("TG error", e)
        return {}


def send(text, markup=None):
    d = dict(chat_id=CHAT, text=text, parse_mode="HTML", disable_web_page_preview=True)
    if markup:
        d["reply_markup"] = markup
    return tg("sendMessage", **d)


def menu_markup(st):
    rows = []
    for m in MARKETS:
        on = m not in st["off_markets"]
        rows.append([{"text": f"{'✅' if on else '⛔'} {m}", "callback_data": f"m:{m}"}])
    rows.append([
        {"text": f"{'✅' if t not in st['off_tfs'] else '⛔'} {t}", "callback_data": f"t:{t}"}
        for t in TFS
    ])
    return {"inline_keyboard": rows}


def status_text(st):
    ms = " | ".join(f"{m} {'✅' if m not in st['off_markets'] else '⛔'}" for m in MARKETS)
    ts = " | ".join(f"{t} {'✅' if t not in st['off_tfs'] else '⛔'}" for t in TFS)
    return (
        f"⚙️ <b>Alertes FVG</b>\nMarchés : {ms}\nTimeframes : {ts}\n\n"
        f"Touche un bouton pour activer/désactiver."
    )


def toggle(st, kind, name, value=None):
    lst = st["off_markets"] if kind == "m" else st["off_tfs"]
    if value is None:
        value = name in lst
    if value and name in lst:
        lst.remove(name)
    elif not value and name not in lst:
        lst.append(name)


def resolve(token):
    t = token.strip().lower()
    if t in ("tout", "all", "tous"):
        return "all", None
    if t in ALIASES:
        return "m", ALIASES[t]
    if t.upper() in MARKETS:
        return "m", t.upper()
    if t.upper() in TFS:
        return "t", t.upper()
    return None, None


def format_history(st):
    hist = st.get("history", [])
    if not hist:
        return "📜 <b>Historique FVG touchés</b>\nAucun FVG touché enregistré pour le moment."
    lines = ["📜 <b>Historique récent (FVG touchés)</b>"]
    for item in reversed(hist[-10:]):
        ico = "🟢" if item.get("dir") == "bull" else "🔴"
        digits = MARKETS.get(item.get("market", ""), {}).get("digits", 5)
        f = lambda x: f"{float(x):.{digits}f}"
        dt_str = datetime.fromtimestamp(int(item.get("ts", 0)), TZ).strftime("%d/%m %H:%M")
        lines.append(
            f"{ico} <b>{item.get('market')} {item.get('tf')}</b> · "
            f"{f(item.get('lo', 0))} → {f(item.get('hi', 0))} · <i>{dt_str}</i>"
        )
    return "\n".join(lines)


def handle_command(st, text):
    parts = text.strip().split()
    cmd = parts[0].lower().split("@")[0]
    if cmd in ("/start", "/menu", "/status", "/etat"):
        send(status_text(st), menu_markup(st))
    elif cmd in ("/on", "/off"):
        val = cmd == "/on"
        if len(parts) < 2:
            send("Ex : /off eurusd · /on or · /off m15 · /on h1 · /off tout")
            return
        done = []
        for tok in parts[1:]:
            k, n = resolve(tok)
            if k == "all":
                for m in MARKETS:
                    toggle(st, "m", m, val)
                for t in TFS:
                    toggle(st, "t", t, val)
                done.append("tout")
            elif k:
                toggle(st, k, n, val)
                done.append(n)
            else:
                send(f"❓ Inconnu : {tok}")
        if done:
            send(
                f"{'✅ Activé' if val else '⛔ Désactivé'} : {', '.join(done)}\n\n" + status_text(st),
                menu_markup(st),
            )
    elif cmd in ("/histo", "/historique", "/hist"):
        send(format_history(st))
    elif cmd == "/diag":
        diag_body = "\n".join(f"{k}: {v}" for k, v in st["diag"].items()) if st["diag"] else "rien encore"
        send("🩺 Diagnostic\n" + diag_body)
    elif cmd == "/aide":
        send("/menu · /status · /histo · /diag · /on x · /off x\nx = eurusd, or, m15, m30, h1, tout")


def poll_telegram(st):
    if not TOKEN:
        return
    r = tg("getUpdates", offset=st["tg_offset"], timeout=0, allowed_updates=["message", "callback_query"])
    for u in r.get("result", []):
        st["tg_offset"] = u["update_id"] + 1
        if "callback_query" in u:
            cq = u["callback_query"]
            if str(cq.get("message", {}).get("chat", {}).get("id")) != CHAT:
                continue
            kind, name = cq["data"].split(":", 1)
            toggle(st, kind, name)
            tg("answerCallbackQuery", callback_query_id=cq["id"])
            tg(
                "editMessageText",
                chat_id=CHAT,
                message_id=cq["message"]["message_id"],
                text=status_text(st),
                parse_mode="HTML",
                reply_markup=menu_markup(st),
            )
        elif "message" in u:
            m = u["message"]
            if str(m.get("chat", {}).get("id")) != CHAT:
                continue
            txt = m.get("text", "")
            if txt.startswith("/"):
                handle_command(st, txt)


# ---------------- Deriv ----------------
class Deriv:
    def __init__(self):
        self.ws = None

    def conn(self):
        if self.ws is None:
            self.ws = create_connection(
                f"wss://ws.derivws.com/websockets/v3?app_id={APP_ID}", timeout=20
            )
        return self.ws

    def candles(self, symbol, tf):
        for _ in range(2):
            try:
                ws = self.conn()
                ws.send(json.dumps({
                    "ticks_history": symbol,
                    "adjust_start_time": 1,
                    "count": CANDLES,
                    "end": "latest",
                    "granularity": TF_SEC[tf],
                    "style": "candles",
                }))
                r = json.loads(ws.recv())
                if "error" in r:
                    print("Deriv error", symbol, tf, r["error"].get("message"))
                    return []
                return [
                    dict(
                        t=int(c["epoch"]),
                        o=float(c["open"]),
                        h=float(c["high"]),
                        l=float(c["low"]),
                        c=float(c["close"]),
                    )
                    for c in r.get("candles", [])
                ]
            except Exception as e:
                print("WS error", e)
                try:
                    self.ws.close()
                except Exception:
                    pass
                self.ws = None
        return []


# ---------------- Détection FVG ----------------
def find_fvgs(c, tf):
    """FVG formés par 3 bougies CLÔTURÉES. Renvoie (liste, forming)."""
    sec = TF_SEC[tf]
    n = len(c)
    forming = n > 0 and c[-1]["t"] + sec > time.time()
    last_closed = n - 2 if forming else n - 1
    out = []
    for i in range(max(2, last_closed - MAX_AGE), last_closed + 1):
        a, b = c[i - 2], c[i]
        if b["l"] > a["h"]:
            d, lo, hi = "bull", a["h"], b["l"]
        elif b["h"] < a["l"]:
            d, lo, hi = "bear", b["h"], a["l"]
        else:
            continue
        if hi - lo < MIN_GAP:
            continue
        out.append((d, lo, hi, i))
    return out, forming


def touches(c, i, lo, hi):
    """Indices j > i où la bougie j ENTRE dans la zone (la précédente ne la touchait pas)."""
    out, prev_in = [], False
    for j in range(i + 1, len(c)):
        inn = c[j]["h"] >= lo and c[j]["l"] <= hi
        if inn and not prev_in:
            out.append(j)
        prev_in = inn
    return out


def record_history(st, entry):
    hist = st.setdefault("history", [])
    hist.append(entry)
    if len(hist) > MAX_HISTORY:
        del hist[:-MAX_HISTORY]


def check(st, name, tf, c, now):
    key = f"{name}|{tf}"
    fvgs, forming = find_fvgs(c, tf)
    n = len(c)
    digits = MARKETS[name].get("digits", 5)
    alerts = []
    for d, lo, hi, i in fvgs:
        for j in touches(c, i, lo, hi):
            touch_ts = c[j]["t"]
            if now - touch_ts > MAX_TOUCH_AGE_SEC:
                continue
            zid = f"{key}|{c[i]['t']}|{d}|{touch_ts}"
            if zid in st["alerted"]:
                continue
            st["alerted"][zid] = now
            live = forming and j == n - 1
            alerts.append((d, lo, hi, c[i]["t"], live, c[-1]["c"]))
            record_history(st, {
                "market": name,
                "tf": tf,
                "dir": d,
                "lo": lo,
                "hi": hi,
                "ts": touch_ts,
            })
    st["last_check"][key] = now
    st["diag"][key] = f"{len(fvgs)} FVG, {len(alerts)} alerte(s), prix {c[-1]['c']}"
    return alerts, digits


def fmt_alert(name, tf, d, lo, hi, t_form, live, price, digits):
    ico = "🟢 Haussier" if d == "bull" else "🔴 Baissier"
    f = lambda x: f"{x:.{digits}f}"
    tform = datetime.fromtimestamp(t_form, TZ).strftime("%d/%m %H:%M")
    state = "⚡ bougie en cours (avant clôture)" if live else "bougie déjà clôturée"
    return (
        f"🔔 <b>FVG touché — {name} {tf}</b>\n{ico}\nZone : {f(lo)} → {f(hi)}\n"
        f"Prix : {f(price)}\n{state}\nFVG formé : {tform}"
    )


# ---------------- Boucle ----------------
def cycle(st, api):
    poll_telegram(st)
    now = int(time.time())
    for name, m in MARKETS.items():
        for tf in TFS:
            key = f"{name}|{tf}"
            if name in st["off_markets"] or tf in st["off_tfs"]:
                continue
            c = api.candles(m["symbol"], tf)
            if len(c) < 5:
                continue
            alerts, digits = check(st, name, tf, c, now)
            for a in alerts:
                send(fmt_alert(name, tf, *a, digits))
    for k in [k for k, v in st["alerted"].items() if now - v > 7 * 86400]:
        del st["alerted"][k]
    save_state(st)


def main():
    loop = int(os.environ.get("LOOP_SECONDS", CFG.get("loop_seconds", 0)))
    every = int(CFG.get("check_every_seconds", 15))
    st = load(STATE_FILE, {})
    if not isinstance(st, dict):
        st = {}
    for k, default in (
        ("off_markets", []),
        ("off_tfs", []),
        ("alerted", {}),
        ("last_check", {}),
        ("diag", {}),
        ("history", []),
        ("tg_offset", 0),
    ):
        if not isinstance(st.get(k), type(default)):
            st[k] = type(default)()
    if not st.get("started"):
        st["started"] = True
        send("🤖 Bot FVG démarré.\n" + status_text(st), menu_markup(st))
    api = Deriv()
    end = time.time() + loop
    while True:
        t0 = time.time()
        try:
            cycle(st, api)
        except Exception as e:
            print("cycle error", repr(e))
        if time.time() + every >= end:
            break
        time.sleep(max(1, every - (time.time() - t0)))
    save_state(st)


if __name__ == "__main__":
    main()
