#!/usr/bin/env python3
"""Bot Telegram : zones OB / FVG (SIBI, BISI) / IFVG / BPR sur D1, H4 et H1, pour plusieurs marchés Deriv.

  python bot.py          -> un passage : analyse, réponses Telegram, alertes (lancé toutes les X minutes)
  python bot.py reset    -> repart de zéro (efface la mémoire du bot)
"""
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

WS_URL = "wss://api.derivws.com/trading/v1/options/ws/public"
GRAN = {"D1": 86400, "H4": 14400, "H1": 3600}
TFS = ["D1", "H4", "H1"]
STATE_FILE = "bot_state.json"
CONFIG_FILE = "config.json"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", ""))
TZ_HOURS = float(os.environ.get("TZ_HOURS") or 0)
KIND_LABEL = {("FVG", "bear"): "SIBI", ("FVG", "bull"): "BISI",
              ("OB", "bear"): "OB", ("OB", "bull"): "OB",
              ("IFVG", "bear"): "IFVG", ("IFVG", "bull"): "IFVG",
              ("BPR", "bear"): "BPR", ("BPR", "bull"): "BPR"}
KIND_EMOJI = {"SIBI": "🔴", "BISI": "🔵", "OB": "🟣", "IFVG": "🔁", "BPR": "⚖️"}
COLORS = {"SIBI": "#FFB000", "BISI": "#4FA3FF", "OB": "#9C7BFF", "IFVG": "#FF50C8", "BPR": "#F0F0F0"}


# ───────────────────────── Outils ─────────────────────────
def fmt_p(x):
    a = abs(x)
    return f"{x:.2f}" if a >= 100 else (f"{x:.3f}" if a >= 10 else f"{x:.5f}")


def fmt_t(epoch, tf="H1"):
    t = time.gmtime(epoch + TZ_HOURS * 3600)
    return f"{t.tm_mday:02d}/{t.tm_mon:02d}" + ("" if tf == "D1" else f" {t.tm_hour:02d}:{t.tm_min:02d}")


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
    st.setdefault("next_id", 1)
    st.setdefault("zones", {})
    st.setdefault("tg_offset", 0)
    st.setdefault("initialized", False)
    st.setdefault("bias", {})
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

    def api(self, method, fields=None, photo=None):
        fields = fields or {}
        if photo is None:
            body = urllib.parse.urlencode(fields).encode()
            req = urllib.request.Request(self.base + method, data=body)
        else:
            b = "----botzones9c1e"
            body = b""
            for k, v in fields.items():
                body += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            body += (f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="zones.png"\r\n'
                     "Content-Type: image/png\r\n\r\n").encode() + photo + f"\r\n--{b}--\r\n".encode()
            req = urllib.request.Request(self.base + method, data=body,
                                         headers={"Content-Type": f"multipart/form-data; boundary={b}"})
        return json.loads(urllib.request.urlopen(req, timeout=40).read())

    def send(self, text, buttons=None):
        for i in range(0, len(text), 3800):
            f = {"chat_id": CHAT_ID, "text": text[i:i + 3800]}
            if buttons and i + 3800 >= len(text):
                f["reply_markup"] = json.dumps({"inline_keyboard": buttons})
            self.api("sendMessage", f)

    def photo(self, png, caption, buttons=None):
        f = {"chat_id": CHAT_ID, "caption": caption[:1000]}
        if buttons:
            f["reply_markup"] = json.dumps({"inline_keyboard": buttons})
        self.api("sendPhoto", f, photo=png)

    def updates(self, offset):
        r = self.api("getUpdates", {"offset": offset, "timeout": 0,
                                    "allowed_updates": json.dumps(["message", "callback_query"])})
        return r.get("result", [])

    def answer(self, cb_id, text=""):
        try:
            self.api("answerCallbackQuery", {"callback_query_id": cb_id, "text": text})
        except Exception:
            pass


# ───────────────────────── Analyse : outils bougies ─────────────────────────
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


def bias_of(cs):
    """Biais sur une série de bougies clôturées : baissier / haussier / indéfini."""
    if len(cs) < 10:
        return "indéfini"
    H, L = swings(cs)
    close = cs[-1]["c"]
    if L and close < min(L):
        return "baissier"
    if H and close > max(H):
        return "haussier"
    if len(H) >= 2 and len(L) >= 2:
        if H[-1] < H[-2] and L[-1] < L[-2]:
            return "baissier"
        if H[-1] > H[-2] and L[-1] > L[-2]:
            return "haussier"
    return "indéfini"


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
    """État d'une zone (orientation baissière) à partir de la bougie k : fraîche / touchée / cassée."""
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


# ───────────────────────── Analyse : découverte des zones ─────────────────────────
def discover(cs, fm, d, tf, cfg):
    """cs = bougies clôturées EN ORIENTATION BAISSIÈRE. Retourne des zones candidates (prix en orientation baissière)."""
    if len(cs) < 20:
        return []
    price = (fm or cs[-1])["c"]
    min_gap = cfg["gap_atr"] * atr(cs)
    max_age = cfg["max_age"][tf]
    cands = []
    bears = fvgs(cs, "bear")
    bulls = fvgs(cs, "bull")
    # --- FVG baissiers (SIBI) + OB
    good = []
    for f in bears:
        i = f["i"]
        if f["top"] - f["bot"] < min_gap or i < len(cs) - max_age or f["bot"] <= price:
            continue
        if state_from(cs, fm, i, f["bot"], f["top"]) != "fraîche":
            continue
        good.append(f)
    good.sort(key=lambda f: f["bot"])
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
            if state_from(cs, fm, i, ob_bot, ob_top) == "fraîche" and ob_bot > price:
                inside = ob_bot <= f["top"] and ob_top >= f["bot"]
                cands.append(dict(kind="OB", bot=ob_bot, top=ob_top, t=cs[valid[0]]["t"], ti=cs[i]["t"],
                                  n=len(valid), cand=len(idx), in_fvg=inside))
    # --- IFVG : FVG haussier traversé par une clôture sous son bas
    ifv = []
    for f in bulls:
        if f["top"] - f["bot"] < min_gap or f["i"] < len(cs) - max_age:
            continue
        brk = next((j for j in range(f["i"] + 1, len(cs)) if cs[j]["c"] < f["bot"]), None)
        if brk is None or any(cs[j]["c"] > f["top"] for j in range(brk + 1, len(cs))):
            continue
        if f["bot"] > price and state_from(cs, fm, brk, f["bot"], f["top"]) == "fraîche":
            ifv.append(dict(kind="IFVG", bot=f["bot"], top=f["top"], t=cs[f["i"]]["t"], ti=cs[brk]["t"]))
    ifv.sort(key=lambda z: z["bot"])
    cands += ifv[:2]
    # --- BPR : chevauchement d'un FVG baissier et d'un FVG haussier
    bpr = []
    for a in bears:
        for b in bulls:
            lo, hi = max(a["bot"], b["bot"]), min(a["top"], b["top"])
            j = max(a["i"], b["i"])
            if hi - lo < min_gap or abs(a["i"] - b["i"]) > 12 or j < len(cs) - max_age:
                continue
            if lo > price and state_from(cs, fm, j, lo, hi) == "fraîche":
                bpr.append(dict(kind="BPR", bot=lo, top=hi, t=cs[j]["t"], ti=cs[j]["t"]))
    bpr.sort(key=lambda z: z["bot"])
    cands += bpr[:2]
    return cands


def refresh(z, closed, fm):
    """Recalcule l'état d'une zone enregistrée (état, 0.5 du Fibonacci)."""
    cs = closed if z["dir"] == "bear" else mirror(closed)
    f = fm if (fm is None or z["dir"] == "bear") else mirror([fm])[0]
    k = next((j for j in range(len(cs)) if cs[j]["t"] == z["ti"]), None)
    if k is None:
        return
    bot, top = to_real(z["bot"], z["top"], z["dir"])    # (même formule dans les deux sens)
    z["state"] = state_from(cs, f, k, bot, top)
    if z["kind"] == "FVG":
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
        z["end"] = end if z["dir"] == "bear" else -end
        z["fib_touched"] = any(c["h"] >= mid for c in cs[k + 1:]) or bool(f and f["h"] >= mid)


def zkey(z):
    return f'{z["sym"]}|{z["tf"]}|{z["kind"]}|{z["dir"]}|{z["t"]}|{z["bot"]:.6g}|{z["top"]:.6g}'


# ───────────────────────── Passage d'analyse ─────────────────────────
def analyse(cfg, st, data, now):
    new_ids = []
    index = {zkey(z): zid for zid, z in st["zones"].items()}
    # 1) mise à jour des zones connues
    for z in st["zones"].values():
        d = data.get(z["sym"], {}).get(z["tf"])
        if d:
            refresh(z, d[0], d[1])
    # 2) découverte de nouvelles zones, dans le sens du biais
    for m in cfg["markets"]:
        sym = m["symbol"]
        dm = data.get(sym)
        if not dm or any(tf not in dm for tf in TFS):
            st["bias"][sym] = {"D1": "données indisponibles", "H4": "", "ok": False}
            continue
        b1 = bias_of(dm["D1"][0][-cfg["bias_candles"]["D1"]:])
        b4 = bias_of(dm["H4"][0][-cfg["bias_candles"]["H4"]:])
        ok = b1 == b4 and b1 in ("baissier", "haussier")
        st["bias"][sym] = {"D1": b1, "H4": b4, "ok": ok}
        if not ok:
            continue
        d = "bear" if b1 == "baissier" else "bull"
        for tf in TFS:
            closed, fm = dm[tf]
            cs = closed if d == "bear" else mirror(closed)
            f = fm if (fm is None or d == "bear") else mirror([fm])[0]
            for c in discover(cs, f, d, tf, cfg):
                bot, top = to_real(c["bot"], c["top"], d)
                rec = dict(c, sym=sym, tf=tf, dir=d, bot=bot, top=top)
                if "start" in rec:
                    rec["start"] = rec["start"] if d == "bear" else -rec["start"]
                key = zkey(rec)
                if key in index:
                    continue
                rec.update(id=st["next_id"], seen=now, ignored=False)
                refresh(rec, closed, fm)
                if rec.get("state") != "fraîche":
                    continue
                st["zones"][str(rec["id"])] = rec
                index[key] = str(rec["id"])
                new_ids.append(rec["id"])
                st["next_id"] += 1
    # 3) nettoyage des vieilles zones invalides
    for zid in [i for i, z in st["zones"].items()
                if z.get("state") != "fraîche" and now - z["t"] > 45 * 86400]:
        del st["zones"][zid]
    return new_ids


def active(st, sym=None, tf=None):
    out = [z for z in st["zones"].values()
           if z.get("state") == "fraîche" and not z.get("ignored")
           and (sym is None or z["sym"] == sym) and (tf is None or z["tf"] == tf)]
    out.sort(key=lambda z: (TFS.index(z["tf"]), z["id"]))
    return out


# ───────────────────────── Messages ─────────────────────────
def names(cfg):
    return {m["symbol"]: m.get("short", m["name"]) for m in cfg["markets"]}


def grouped(zs, cfg):
    nm = names(cfg)
    by = {}
    for z in zs:
        by.setdefault(label(z), []).append(f'{nm[z["sym"]]} {z["tf"]} (#{z["id"]})')
    lines = []
    for k in ("SIBI", "BISI", "OB", "IFVG", "BPR"):
        if k in by:
            lines.append(f'{KIND_EMOJI[k]} {k} : ' + " · ".join(by[k]))
    return "\n".join(lines)


def bias_lines(cfg, st):
    nm, out = names(cfg), []
    for m in cfg["markets"]:
        b = st["bias"].get(m["symbol"])
        if not b:
            continue
        if b["ok"]:
            out.append(f'{nm[m["symbol"]]} : {"▼ baissier" if b["D1"] == "baissier" else "▲ haussier"} (D1 = H4)')
        elif b["D1"] == "données indisponibles":
            out.append(f'{nm[m["symbol"]]} : ⚠️ données indisponibles')
        else:
            out.append(f'{nm[m["symbol"]]} : écarté (D1 {b["D1"]}, H4 {b["H4"]})')
    return "\n".join(out)


HELP = ("🤖 Commandes\n"
        "• Nom d'un marché (ex. XAUUSD, V25, V75 1s) → captures des zones. Ajoute H1, H4 ou D1 pour une seule capture, "
        "et « large » pour un cadre plus grand.\n"
        "• /zones → toutes les zones actives\n"
        "• /liste XAUUSD → zones d'un marché, avec boutons pour les ignorer\n"
        "• /ignorer 12 14 → laisser tomber des zones\n"
        "• /ignorer vieux 14 → zones formées il y a plus de 14 jours (ajoute un marché pour le limiter)\n"
        "• /ignorer XAUUSD H1 → toutes les zones d'un marché (et d'une timeframe)\n"
        "• /garder 12 ou /garder tout → remettre des zones\n"
        "• /ignorees → voir les zones ignorées\n"
        "• /etat → biais de chaque marché\n"
        "Le bot lit tes messages à chaque passage (quelques minutes).")


def zone_line(z, cfg):
    s = f'#{z["id"]} {label(z)} {z["tf"]} {fmt_p(z["bot"])}–{fmt_p(z["top"])}'
    if z["kind"] == "FVG":
        s += " · 0.5 " + ("✓" if z.get("fib_touched") else "○")
    if z["kind"] == "OB":
        s += " · dans le FVG" if z.get("in_fvg") else " · hors FVG"
    return s


def buttons_for(zs, per=3, limit=12):
    btn = [{"text": f'🚫 #{z["id"]}', "callback_data": f'ign:{z["id"]}'} for z in zs[:limit]]
    return [btn[i:i + per] for i in range(0, len(btn), per)] or None


# ───────────────────────── Graphiques ─────────────────────────
def render(name, tf, data, zones, bias_txt, price_now, wide=False):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    BG, FG, UP, DN = "#0f1419", "#c9d1d9", "#26a69a", "#ef5350"
    closed, fm = data
    cs = (closed + ([fm] if fm else []))[-{"D1": 70, "H4": 100, "H1": 120}[tf]:]
    n = len(cs)
    lo, hi = min(c["l"] for c in cs), max(c["h"] for c in cs)
    rng = (hi - lo) or 1.0
    ylo, yhi, far = lo, hi, []
    for z in zones:
        gap = 0 if (z["top"] >= lo and z["bot"] <= hi) else (z["bot"] - hi if z["bot"] > hi else lo - z["top"])
        if wide or gap <= rng * 0.5:
            ylo, yhi = min(ylo, z["bot"]), max(yhi, z["top"])
        else:
            far.append(z)
    pad = (yhi - ylo) * 0.06
    ylo, yhi = ylo - pad, yhi + pad
    xmax = n + max(8, int(n * 0.55))
    fig, ax = plt.subplots(figsize=(8, 5.4), dpi=130)
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)
    xs = lambda epoch: max(-1, next((i for i, c in enumerate(cs) if c["t"] >= epoch), -1))
    weight = {"D1": (0.34, 2.6), "H4": (0.26, 2.0), "H1": (0.2, 1.5)}
    labels = []
    order = sorted(zones, key=lambda z: -TFS.index(z["tf"]))
    for z in order:
        col = COLORS[label(z)]
        alpha, lw = weight[z["tf"]]
        own = z["tf"] == tf
        x0 = xs(z["t"]) if own else -1
        ax.add_patch(Rectangle((x0 - 0.4, z["bot"]), xmax - x0 + 0.4, z["top"] - z["bot"], facecolor=col, alpha=alpha,
                               edgecolor=col, linewidth=lw, linestyle="-" if own else "--", zorder=1))
        labels.append(((z["bot"] + z["top"]) / 2, f'{label(z)} {z["tf"]} #{z["id"]}', col, True))
        if z["kind"] == "FVG" and "fib50" in z and ylo < z["fib50"] < yhi:
            ax.axhline(z["fib50"], color=col, linewidth=0.9, linestyle=":", alpha=0.9, zorder=2)
            labels.append((z["fib50"], f'0.5 {label(z)} {z["tf"]} #{z["id"]} {fmt_p(z["fib50"])} '
                           + ("✓" if z.get("fib_touched") else "○"), col, False))
    for i, c in enumerate(cs):
        col = UP if c["c"] >= c["o"] else DN
        ax.plot([i, i], [c["l"], c["h"]], color=col, linewidth=1.2, zorder=3)
        h = max(abs(c["c"] - c["o"]), (yhi - ylo) * 0.001)
        ax.add_patch(Rectangle((i - 0.32, min(c["o"], c["c"])), 0.64, h, color=col, zorder=4))
    ax.axhline(price_now, color="#5eead4", linewidth=0.8, linestyle="--", zorder=2)
    labels.append((price_now, f"prix {fmt_p(price_now)}", "#5eead4", False))
    # jambe Fibonacci de la FVG de cette timeframe la plus récente
    own_fvg = [z for z in zones if z["tf"] == tf and z["kind"] == "FVG" and "end" in z]
    if own_fvg:
        z = max(own_fvg, key=lambda z: z["t"])
        x = max(0.5, xs(z["t"]) - 1)
        mid = z["fib50"]
        ax.plot([x, x], [z["end"], z["start"]], color=FG, linewidth=1.4, zorder=5)
        for p, t in ((z["start"], "100"), (mid, "0.5"), (z["end"], "0")):
            ax.plot([x - 0.5, x + 0.5], [p, p], color=FG, linewidth=1.4, zorder=5)
            ax.text(x + 0.8, p, t, color=FG, fontsize=7, va="center", zorder=5)
    # étiquettes à droite, espacées
    labels = [l for l in labels if ylo <= l[0] <= yhi]
    labels.sort(key=lambda l: l[0])
    dy = (yhi - ylo) * 0.034
    pos = []
    for y, *_ in labels:
        pos.append(max(y, pos[-1] + dy) if pos else y)
    for (y, text, col, bold), yy in zip(labels, pos):
        ax.text(xmax - 0.3, yy, text, color=col, fontsize=7.5 if bold else 6.8, ha="right", va="center",
                fontweight="bold" if bold else "normal", zorder=6,
                bbox=dict(boxstyle="round,pad=0.2", facecolor=BG, edgecolor=col, linewidth=0.8, alpha=0.92))
    for k, z in enumerate(sorted(far, key=lambda z: z["bot"], reverse=True)[:6]):
        arrow = "▲" if z["bot"] > hi else "▼"
        dist = (z["bot"] - price_now) if z["bot"] > hi else (z["top"] - price_now)
        ax.text(0.01, 0.985 - k * 0.04, f'{arrow} {label(z)} {z["tf"]} #{z["id"]} {fmt_p(z["bot"])}–{fmt_p(z["top"])} ({dist:+.4g})',
                transform=ax.transAxes, color=COLORS[label(z)], fontsize=7, va="top", zorder=7)
    ax.set_xlim(-1.5, xmax)
    ax.set_ylim(ylo, yhi)
    step = max(1, n // 6)
    ticks = list(range(0, n, step))
    ax.set_xticks(ticks)
    ax.set_xticklabels([fmt_t(cs[i]["t"], tf) for i in ticks], rotation=0, fontsize=7)
    ax.tick_params(colors=FG, labelsize=7)
    ax.yaxis.tick_right()
    ax.grid(axis="y", color="#2a323c", linewidth=0.5)
    for s in ax.spines.values():
        s.set_color("#2a323c")
    ax.set_title(f"{name} · {tf} · {bias_txt}", color=FG, fontsize=10)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    return buf.getvalue()


# ───────────────────────── Commandes Telegram ─────────────────────────
def find_market(cfg, tokens):
    key = re.sub(r"[^A-Z0-9]", "", "".join(tokens).upper())
    for m in cfg["markets"]:
        for a in m.get("aliases", []) + [m["name"], m["symbol"], m.get("short", "")]:
            if key and key == re.sub(r"[^A-Z0-9]", "", a.upper()):
                return m
    return None


def parse_args(cfg, text):
    """Découpe un texte en ids, timeframes, marché, mots-clés."""
    ids, tfs, rest, words = [], [], [], []
    for tk in text.replace(",", " ").split():
        u = tk.upper()
        if re.fullmatch(r"#?\d+", u) and not rest:
            ids.append(int(u.lstrip("#")))
        elif u in TFS:
            tfs.append(u)
        elif u in ("LARGE", "TOUT", "VIEUX", "VIEUSES", "ANCIENNES"):
            words.append(u)
        else:
            rest.append(tk)
    market = find_market(cfg, rest) if rest else None
    return ids, tfs, market, words, rest


def show_market(tg, cfg, st, data, m, tfs, wide, now):
    sym, nm = m["symbol"], m.get("short", m["name"])
    zs_all = active(st, sym)
    if not zs_all:
        tg.send(f"{nm} : aucune zone active pour le moment.")
        return
    want = tfs or [tf for tf in TFS if any(z["tf"] == tf for z in zs_all)]
    b = st["bias"].get(sym, {})
    bias_txt = ("▼ baissier" if b.get("D1") == "baissier" else "▲ haussier" if b.get("D1") == "haussier"
                else f'D1 {b.get("D1", "?")} / H4 {b.get("H4", "?")}')
    sent = 0
    for tf in want:
        d = data.get(sym, {}).get(tf)
        if not d:
            tg.send(f"{nm} {tf} : données indisponibles.")
            continue
        price = (d[1] or d[0][-1])["c"]
        own = [z for z in zs_all if z["tf"] == tf]
        try:
            png = render(nm, tf, d, zs_all, bias_txt, price, wide)
        except Exception as e:
            tg.send(f"{nm} {tf} : graphique impossible ({e}).")
            continue
        cap = f"{nm} · {tf} — zones affichées (toutes timeframes) :\n" + "\n".join(zone_line(z, cfg) for z in zs_all)
        tg.photo(png, cap, buttons_for(own or zs_all))
        sent += 1
    if not sent:
        tg.send(f"{nm} : rien à afficher en {', '.join(want)}.")


def apply_ignore(cfg, st, text, now):
    ids, tfs, market, words, rest = parse_args(cfg, text)
    todo = []
    if any(w in words for w in ("VIEUX", "VIEUSES", "ANCIENNES")):
        days = ids[0] if ids else 14
        todo = [z for z in active(st, market["symbol"] if market else None)
                if now - z["t"] > days * 86400 and (not tfs or z["tf"] in tfs)]
    elif ids:
        todo = [z for z in st["zones"].values() if z["id"] in ids]
    elif market:
        todo = active(st, market["symbol"])
        if tfs:
            todo = [z for z in todo if z["tf"] in tfs]
    for z in todo:
        z["ignored"] = True
    return todo


def handle(tg, cfg, st, data, text, now):
    t = text.strip()
    if t.startswith("/"):
        cmd, _, arg = t.partition(" ")
        cmd = cmd.lower().split("@")[0]
        if cmd in ("/start", "/aide", "/help"):
            tg.send(HELP)
        elif cmd == "/etat":
            tg.send("📍 Biais par marché\n" + bias_lines(cfg, st) +
                    f"\n\nZones actives : {len(active(st))} · ignorées : {sum(1 for z in st['zones'].values() if z.get('ignored'))}")
        elif cmd == "/zones":
            zs = active(st)
            tg.send("📋 Zones actives\n" + grouped(zs, cfg) if zs else "Aucune zone active.")
        elif cmd == "/liste":
            ids, tfs, market, words, rest = parse_args(cfg, arg)
            if not market:
                tg.send("Précise le marché, par exemple : /liste XAUUSD")
                return
            zs = active(st, market["symbol"])
            tg.send(("📋 " + market.get("short", market["name"]) + "\n" + "\n".join(zone_line(z, cfg) for z in zs))
                    if zs else "Aucune zone active sur ce marché.", buttons_for(zs, limit=18))
        elif cmd in ("/ignorer", "/ignore"):
            done = apply_ignore(cfg, st, arg, now)
            tg.send(("🚫 Ignorées : " + ", ".join(f'#{z["id"]}' for z in done[:40]) + (f" … ({len(done)})" if len(done) > 40 else ""))
                    if done else "Je n'ai trouvé aucune zone à ignorer. Exemple : /ignorer 12 14 ou /ignorer vieux 14")
        elif cmd == "/garder":
            ids, *_ = parse_args(cfg, arg)
            back = [z for z in st["zones"].values() if z.get("ignored") and (not ids or z["id"] in ids)]
            if "tout" not in arg.lower() and not ids:
                tg.send("Exemple : /garder 12 ou /garder tout")
                return
            for z in back:
                z["ignored"] = False
            tg.send("✅ Remises : " + ", ".join(f'#{z["id"]}' for z in back) if back else "Aucune zone ignorée à remettre.")
        elif cmd in ("/ignorees", "/ignorées"):
            zs = [z for z in st["zones"].values() if z.get("ignored")]
            tg.send("🚫 Zones ignorées\n" + "\n".join(zone_line(z, cfg) for z in zs) if zs else "Aucune zone ignorée.")
        else:
            tg.send("Commande inconnue. /aide")
        return
    ids, tfs, market, words, rest = parse_args(cfg, t)
    if market:
        show_market(tg, cfg, st, data, market, tfs, "LARGE" in words, now)
    else:
        tg.send("Je n'ai pas reconnu ce marché. /aide")


def process_updates(tg, cfg, st, data, now):
    ups = tg.updates(st["tg_offset"])
    for u in ups:
        st["tg_offset"] = u["update_id"] + 1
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
                handle(tg, cfg, st, data, u["message"]["text"], now)
        except Exception as e:
            print("Erreur commande :", e)
            try:
                tg.send(f"⚠️ Erreur en traitant ta commande : {e}")
            except Exception:
                pass


# ───────────────────────── Programme principal ─────────────────────────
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
    deriv = deriv or Deriv()
    data = {}
    for m in cfg["markets"]:
        for tf in TFS:
            try:
                cs = deriv.candles(m["symbol"], tf, cfg["counts"][tf])
                data.setdefault(m["symbol"], {})[tf] = split(cs, GRAN[tf], now)
            except Exception as e:
                print(f'Données indisponibles {m["symbol"]} {tf} : {e}')
    new_ids = analyse(cfg, st, data, now)
    process_updates(tg, cfg, st, data, now)
    if not st["initialized"]:
        zs = active(st)
        msg = "📊 État actuel des marchés (D1, H4, H1)\n\n" + bias_lines(cfg, st)
        msg += "\n\n" + (grouped(zs, cfg) if zs else "Aucune zone active pour le moment.")
        msg += "\n\nEnvoie le nom d'un marché (ex. XAUUSD) pour recevoir les captures. /aide pour toutes les commandes."
        tg.send(msg)
        st["initialized"] = True
    else:
        zs = [st["zones"][str(i)] for i in new_ids if str(i) in st["zones"] and not st["zones"][str(i)].get("ignored")]
        if zs:
            tg.send("🆕 Nouvelles zones\n" + grouped(zs, cfg) + "\n\nEnvoie le nom d'un marché pour voir les captures.")
    save_state(st)
    return st


if __name__ == "__main__":
    try:
        run(sys.argv[1] if len(sys.argv) > 1 else "")
    except Exception as e:
        print("ERREUR :", e)
        sys.exit(1)
