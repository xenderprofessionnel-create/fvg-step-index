# formatter.py
"""Messages Telegram + commandes + langage naturel + filtres d'alertes."""

import re, datetime
from difflib import SequenceMatcher
from bot_core import (KIND_LABEL, KIND_EMOJI, DIR_WORDS, TFS, ALL_TFS, CONF_TF,
                       fmt_p, dt_full, ddmm, dir_text, norm_word, strip_acc,
                       fuzzy_match_word, label, compute_ignored, set_manual,
                       zone_matches, hit_zone, default_alert_prefs)
from smc_engine import premium, pool_real, to_real, fvgs, find_liquidity, check_sweep, has_mss_impulse
from sessions import entry_quality, get_session, LEVEL_ICON, LEVEL_ORDER

def names(cfg): return {m["symbol"]: m.get("short", m["name"]) for m in cfg["markets"]}

def prem_tag(z):
    p, ote = premium(z), z.get("ote")
    if ote and z["bot"] <= ote[1] and z["top"] >= ote[0]: return "💎 OTE"
    if p == "fav": return "✔ zone ≥0.50"
    if p == "cheval": return "◐ à cheval sur 0.50"
    return "⚠ côté défavorable (<0.50)" if p == "defav" else ""

def fvg_evaluation(z):
    visits = z.get("visits", 0)
    is_fresh = z.get("state") == "fraîche" and visits == 0
    p = premium(z)
    has_sweep = bool(z.get("swept"))
    has_imp = bool(z.get("has_mss_imp"))
    is_synced = bool(z.get("synced_with"))
    reasons = []
    reasons.append("1re touche" if is_fresh else f"déjà touché {max(1, visits)}×")
    if p == "fav": reasons.append("Discount (bull)" if z["dir"] == "bull" else "Premium (bear)")
    elif p == "cheval": reasons.append("à cheval sur 0.50")
    elif p == "defav": reasons.append("mauvaise zone")
    if has_sweep: reasons.append("liquidité balayée")
    elif has_imp: reasons.append("impulsion/MSS")
    if is_synced: reasons.append("synchro H1+M30")
    if not is_fresh or p == "defav":
        if not is_fresh and p == "defav": v = "❌ MAUVAIS FVG (déjà touché + zone défavorable)"
        elif p == "defav": v = "❌ MAUVAIS FVG (zone défavorable)"
        else: v = "🟡 FVG MOYEN (déjà touché)"
    elif p == "fav" and (has_sweep or has_imp or z.get("pair") or is_synced):
        v = "✅ BON FVG (frais + bonne zone + structure)"
    elif p == "fav":
        v = "✅ BON FVG (frais + bonne zone)"
    else:
        v = "🟡 FVG MOYEN (frais, à surveiller)"
    return v, reasons

def confluence_score(z):
    s = 0
    if z.get("state") == "fraîche" and z.get("visits", 0) == 0: s += 1
    if z.get("swept"): s += 1
    p = premium(z)
    if z.get("pair") or p == "fav": s += 1
    elif p == "cheval": s += 0.5
    if z.get("has_mss_imp"): s += 1
    if z.get("synced_with"): s += 1  # Bonus probabilité H1 + M30 synchronisés
    al = z.get("above_liq")
    if not (al and al.get("touches", 1) >= 2): s += 1
    return round(min(s, 5.0), 1)

def invalidation_level(z):
    span = max(z["top"] - z["bot"], 1e-6)
    pad = 0.1 * span
    return (z["top"] + pad) if z["dir"] == "bear" else (z["bot"] - pad)

def state_tag(z):
    st = z.get("state")
    if st == "morte": return "☠️ morte"
    if st == "cassée": return "✖ cassée (inversion polarité possible)"
    if st == "touchée": return f"○ touchée {z.get('visits', 1)}×"
    return "● fraîche"

def zone_line(z):
    sc = confluence_score(z)
    v, reasons = fvg_evaluation(z)
    s = f'{KIND_EMOJI[label(z)]} {label(z)} {z["tf"]} #{z["id"]} : {fmt_p(z["bot"])}–{fmt_p(z["top"])} · {v} · ⭐ {sc}/5'
    s += f"\n   ↳ {' | '.join(reasons)}"
    if "fib50" in z: s += f' · 0.50={fmt_p(z["fib50"])}' + ("✓" if z.get("fib_touched") else "○")
    if z.get("ote"): s += f' · OTE {fmt_p(z["ote"][0])}–{fmt_p(z["ote"][1])}'
    s += f' · SL {fmt_p(invalidation_level(z))}'
    t = prem_tag(z)
    if t: s += f" · {t}"
    if z.get("has_mss_imp"): s += " · ⚡ MSS/impulsion"
    if z.get("behavior") == "absorption_hrlr": s += " · 🕯️ Absorption/HRLR"
    elif z.get("behavior") == "displacement": s += " · 🚀 Impulsion (LRLR)"
    sb = " 🔫 Silver Bullet" if z.get("is_sb") else ""
    s += f' · {z.get("session", "—")}{sb} · formée {dt_full(z["t"])} · {state_tag(z)}'
    if z.get("pair"): s += " · 🔗 FVG+OB"
    if z.get("nested_fvg"): s += f' · 🔗 imbriqué {z["nested_fvg"]}'
    if z.get("synced_with"): s += f' · 🔄 Synchro H1+M30 ({", ".join(z["synced_with"])})'
    sw, tg = z.get("swept"), z.get("target")
    if sw:
        tch = sw.get("touches", 1)
        s += f'\n💧 Liquidité chassée : {sw["type"]} ({tch} touche{"s" if tch > 1 else ""}) à {fmt_p(sw["price"])}'
        if sw.get("sweep_t"): s += f' ({dt_full(sw["sweep_t"])})'
    elif z["kind"] == "FVG":
        s += "\n💧 Aucune liquidité balayée juste avant"
    al = z.get("above_liq")
    if al:
        tch = al.get("touches", 1)
        attr = "forte attraction" if tch >= 2 else "liquidité"
        s += (f'\n⚠️ {al["type"]} {al["tf"]} ({tch} touche{"s" if tch > 1 else ""} — {attr}) '
              f'non balayé à {fmt_p(al["price"])} {"au-dessus" if z["dir"] == "bear" else "en dessous"}')
    if tg: s += f'\n🎯 Cible (TP) : {tg["type"]} à {fmt_p(tg["price"])}' + (" ✔ déjà atteinte" if tg.get("hit") else "")
    return s

def by_market(cfg, st, zs, head=""):
    nm, out, cur = names(cfg), [], None
    for z in zs:
        if z["sym"] != cur:
            cur = z["sym"]
            if out: out.extend(["", ""])
            out.append(f'{head}{nm[cur]} — {dir_text(st["bias"].get(cur, {}).get("dir"))}')
        out.append(zone_line(z)); out.append("")
    return "\n".join(out).strip()

def touch_msg(cfg, z, reason):
    return f"🎯 CONFIRMATION — {names(cfg)[z['sym']]}\n{zone_line(z)}\n{reason}"

def engulfing_msg(cfg, z, ev):
    """Message dédié aux englobantes multi-bougies (avant ou après clôture, dedans ou proche)."""
    is_pre = ev["stage"] == "pre"
    head = "⏳ ENGLOBANTE EN FORMATION (avant clôture)" if is_pre else "🕯️ ENGLOBANTE CLÔTURÉE"
    loc = "à l'intérieur de la zone" if ev["location"] == "inside" else "à l'extérieur (proche après contact de la zone)"
    sens = "HAUSSIÈRE ▲" if z["dir"] == "bull" else "BAISSIÈRE ▼"
    return (f"{head} — {names(cfg)[z['sym']]}\n"
            f"{zone_line(z)}\n"
            f"• Signal : Englobante {sens} avalant {ev['count']} bougies ({ev['tf']}) {loc}\n"
            f"• Bougie : {dt_full(ev['t'])} (clôture/actuel {fmt_p(ev['close'])})")

def overshoot_msg(cfg, z, os_t):
    al = z.get("above_liq")
    side = "au-dessus de la zone" if z["dir"] == "bear" else "en dessous de la zone"
    extra = ""
    if al:
        tch = al.get("touches", 1)
        extra = f"\n🧲 Aimant potentiel : {al['type']} {al['tf']} ({tch} touche{'s' if tch > 1 else ''}) à {fmt_p(al['price'])}"
    return (f"↗️ DÉPASSEMENT DE ZONE — {names(cfg)[z['sym']]}\n{zone_line(z)}\n"
            f"Le prix a dépassé le bord {side} ({dt_full(os_t)}) sans 2 clôtures invalidentes.{extra}")

def market_context(cfg, st, data, m, now):
    sym = m["symbol"]
    q = entry_quality(cfg, data, sym, st["bias"].get(sym, {}).get("dir"), now, now)
    return f"{m.get('short', m['name'])} · biais {dir_text(st['bias'].get(sym, {}).get('dir'))}\n   " + "\n   ".join(q["lines"])

def qitem(cfg, text, levels):
    mute = cfg.get("killzone_mute_bad", True) and levels and all(l == "bad" for l in levels)
    return dict(text=text, silent=bool(mute))

def describe_alert_prefs(st):
    prefs = st.get("alert_prefs") or default_alert_prefs()
    mode = prefs.get("mode", "all")
    tfs = ", ".join(prefs.get("tfs") or []) or "toutes (D1, H4, H1, M30)"
    kinds = ", ".join(prefs.get("kinds") or []) or "tous (FVG + OB)"
    if mode == "all":
        return f"🔔 Mode d'alerte : TOUT (nouvelles zones, contacts, englobantes avant/après clôture, confirmations) · TF : {tfs} · Types : {kinds}"
    if mode == "touches_only":
        return f"🎯 Mode d'alerte : SEULEMENT les contacts de zones · TF : {tfs} · Types : {kinds}"
    if mode == "engulfing_only":
        st_txt = []
        if prefs.get("engulfing_pre", True): st_txt.append("avant clôture")
        if prefs.get("engulfing_post", True): st_txt.append("après clôture")
        return f"🕯️ Mode d'alerte : SEULEMENT les englobantes ({' & '.join(st_txt) or 'toutes'}) dans/proche des zones · TF : {tfs} · Types : {kinds}"
    return f"🔔 Mode d'alerte : {mode}"

def parse_alert_pref_command(st, text):
    """Détecte et applique les commandes de filtrage d'alertes en langage naturel."""
    norm = strip_acc(text).lower().strip()

    # 1) "alerte tout" / "alertes tout" / "tout alerter"
    if re.fullmatch(r"(?:alerte|alertes|active|activer|remet|remets)\s+(?:tout|tous|toutes|tout le monde|normal)", norm) or norm in ("alerte tout", "alertes tout", "tout alerter"):
        st["alert_prefs"] = default_alert_prefs()
        st["prealerts"] = True
        return "✅ Filtres réinitialisés : tu recevras désormais **TOUTES** les alertes (nouvelles zones, contacts, englobantes avant/après clôture, confirmations et approches)."

    # Vérifie si l'utilisateur configure un filtre d'alerte
    if not re.search(r"\b(alerte|alertes|previens|prevenir|notifie|notifier|uniquement|seulement)\b", norm):
        return None

    has_only = bool(re.search(r"\b(seulement|uniquement|que|juste)\b", norm))
    has_contact = bool(re.search(r"\b(contact|contacts|touche|touches|toucher|retour|retours)\b", norm))
    has_engulf = bool(re.search(r"\b(englobant\w*|avalement\w*)\b", norm))

    if not (has_only or has_contact or has_engulf):
        return None

    # Extraction des timeframes mentionnés
    tfs = []
    for tf in ("D1", "H4", "H1", "M30"):
        if re.search(rf"\b{tf.lower()}\b", norm):
            tfs.append(tf)

    # Extraction des types mentionnés (FVG / SIBI / BISI / OB)
    kinds = []
    if re.search(r"\b(fvg|sibi|bisi)\b", norm):
        kinds.append("FVG")
    if re.search(r"\b(ob|order\s*block\w*)\b", norm):
        kinds.append("OB")

    prefs = default_alert_prefs()
    prefs["tfs"] = tfs
    prefs["kinds"] = kinds

    if has_engulf:
        prefs["mode"] = "engulfing_only"
        has_pre = bool(re.search(r"\bavant\b", norm))
        has_post = bool(re.search(r"\bapres\b", norm))
        if has_pre and not has_post:
            prefs["engulfing_pre"] = True
            prefs["engulfing_post"] = False
        elif has_post and not has_pre:
            prefs["engulfing_pre"] = False
            prefs["engulfing_post"] = True
        else:
            prefs["engulfing_pre"] = True
            prefs["engulfing_post"] = True
        st["alert_prefs"] = prefs
        return "✅ Préférence enregistrée !\n" + describe_alert_prefs(st)

    if has_contact or has_only:
        prefs["mode"] = "touches_only"
        st["alert_prefs"] = prefs
        return "✅ Préférence enregistrée !\n" + describe_alert_prefs(st)

    return None

# ─── Parsing commandes ───
KIND_WORDS = {"FVG": "FVG", "SIBI": "FVG", "BISI": "FVG", "OB": "OB"}
UNSUPPORTED_KIND = {"IFVG", "BPR", "BREAKER", "MITIGATION"}
UNSUPPORTED_TF = {"M1", "M5", "M15", "H2", "H3", "H6", "H8", "H12", "W1", "MN"}
TOUCHED = ("touchée", "cassée")
STATE_WORDS = {"TOUCHE": TOUCHED, "TOUCHEE": TOUCHED, "TOUCHES": TOUCHED, "TOUCHEES": TOUCHED,
               "CASSE": ("cassée",), "CASSEE": ("cassée",), "CASSES": ("cassée",), "CASSEES": ("cassée",),
               "FRAICHE": ("fraîche",), "FRAICHES": ("fraîche",), "SAINE": ("fraîche",), "SAINES": ("fraîche",)}
FILLER = {"DEJA", "TOUT", "TOUS", "TOUTES", "LES", "LE", "LA", "ZONE", "ZONES", "DE", "DES", "D", "L",
          "SUR", "POUR", "ET", "OU", "ENCORE", "EXISTANT", "EXISTANTS", "ACTUELLEMENT", "MARCHE",
          "MARCHES", "TIMEFRAME", "TIMEFRAMES", "TYPE", "TYPES", "EN", "DANS", "SEULEMENT",
          "UNIQUEMENT", "NE", "PRETE", "PRETES", "PLUS", "ATTENTION", "A", "AU", "AUX",
          "DESACTIVE", "DESACTIVER", "ACTIVE", "ACTIVER", "REACTIVE", "REACTIVER", "IGNORE", "IGNORER",
          "MAIS", "PAS", "STP", "SILVOUSPLAIT", "MERCI", "SALUT", "BONJOUR", "COUCOU", "HE", "EH",
          "MON", "MA", "MES", "TON", "TA", "TES", "CE", "CET", "CETTE", "CES", "MOI", "JE", "TU",
          "VOIS", "VOIR", "AFFICHE", "AFFICHER", "MONTRE", "MONTRER", "DONNE", "DONNER", "DIS", "DIRE",
          "MET", "METS", "METTRE", "PASSE", "PASSER", "FAIS", "FAIRE", "EXPLIQUE", "EXPLIQUER",
          "ABANDONNE", "ABANDONNER", "OUBLIE", "OUBLIER", "BLOC", "BLOQUE", "BLOQUER", "FILTRE", "FILTRER",
          "AUTORISE", "AUTORISER", "DEBLOQUE", "DEBLOQUER"}
DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?$")

def local_day_start(y, m, d):
    from bot_core import TZ_HOURS
    return __import__("calendar").timegm((y, m, d, 0, 0, 0)) - int(round(TZ_HOURS * 3600))

def all_market_aliases(cfg):
    mp = {}
    for m in cfg["markets"]:
        for a in m.get("aliases", []) + [m["name"], m["symbol"], m.get("short", "")]:
            nk = norm_word(a)
            if nk: mp[nk] = m
    return mp

def find_market(cfg, tokens):
    if not tokens: return None
    am = all_market_aliases(cfg)
    j = norm_word("".join(tokens))
    if j in am: return am[j]
    for tk in tokens:
        nk = norm_word(tk)
        if nk in am: return am[nk]
    best_m, best_r = None, 0.0
    for q in [j] + [norm_word(t) for t in tokens if len(norm_word(t)) >= 2]:
        for nk, m in am.items():
            if len(q) < 2: continue
            r = SequenceMatcher(None, q, nk).ratio()
            if r > best_r: best_m, best_r = m, r
    return best_m if best_r >= 0.78 else None

def find_all_markets_in_text(cfg, text):
    found, seen = [], set()
    am = all_market_aliases(cfg)
    toks = [t for t in re.split(r"[\s,;!?]+", text.replace("’", "'")) if t]
    i = 0
    while i < len(toks):
        mk = None
        if i + 1 < len(toks):
            comb = norm_word(toks[i] + toks[i+1])
            if comb in am: mk = am[comb]; i += 1
        if not mk: mk = find_market(cfg, [toks[i]])
        if mk and mk["symbol"] not in seen:
            seen.add(mk["symbol"]); found.append(mk)
        i += 1
    return found

def parse_filter(cfg, text, now):
    toks = [t for t in re.split(r"[\s,;]+", text.replace("’", "'")) if t]
    f = dict(markets=[], tfs=[], kinds=[], states=None, rng=None, bad=[], unsupported_tf=[], unsupported_kind=[])
    items, marker, i = [], None, 0
    loc = __import__("time").gmtime(now + __import__("bot_core").TZ_HOURS * 3600)
    tf_c = set(ALL_TFS) | set(UNSUPPORTED_TF)
    kind_c = set(KIND_WORDS.keys()) | set(UNSUPPORTED_KIND)
    am = all_market_aliases(cfg)
    while i < len(toks):
        raw = toks[i]
        u = strip_acc(raw).upper().replace("'", "")
        dm = DATE_RE.match(u)
        tf_m = fuzzy_match_word(u, tf_c, 0.85) if len(u) <= 4 else None
        kd_m = fuzzy_match_word(u, kind_c, 0.80)
        if tf_m in UNSUPPORTED_TF: f["unsupported_tf"].append(tf_m)
        elif kd_m in UNSUPPORTED_KIND: f["unsupported_kind"].append(kd_m)
        elif tf_m in ALL_TFS: f["tfs"].append(tf_m)
        elif kd_m in KIND_WORDS: f["kinds"].append(KIND_WORDS[kd_m])
        elif u in STATE_WORDS: f["states"] = STATE_WORDS[u]
        elif u in ("DU", "DEPUIS"): marker = "from"
        elif u in ("AU", "JUSQUAU", "JUSQUA", "AVANT"): marker = "to"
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
        else:
            mk = None
            if i + 1 < len(toks):
                comb = norm_word(raw + toks[i+1])
                if comb in am: mk = am[comb]; i += 1
            mk = mk or find_market(cfg, [raw])
            if mk:
                if mk["symbol"] not in f["markets"]: f["markets"].append(mk["symbol"])
            elif u in FILLER or fuzzy_match_word(u, FILLER, 0.82): pass
            else: f["bad"].append(raw)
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

def criteria_text(cfg, f):
    nm = names(cfg)
    s = ["marchés : " + (", ".join(nm[x] for x in f["markets"]) if f["markets"] else "tous"),
         "timeframes : " + (", ".join(f["tfs"]) if f["tfs"] else "toutes"),
         "types : " + (", ".join(dict.fromkeys(f["kinds"])) if f["kinds"] else "tous")]
    if f["states"]: s.append("état : " + ("touchées+cassées" if tuple(f["states"]) == TOUCHED else "/".join(f["states"])))
    if f["rng"]:
        s.append("formées " + ("depuis le début" if f["rng"][0] <= 0 else "du " + ddmm(f["rng"][0]))
                 + " au " + ddmm(f["rng"][1]))
    return " · ".join(s)

def bulk_command(cfg, st, text, now, disable):
    f = parse_filter(cfg, text, now)
    if f["unsupported_tf"]:
        return f"TF non pris en charge : {', '.join(f['unsupported_tf'])}. Pris en charge : D1, H4, H1, M30."
    if f["unsupported_kind"] and not f["kinds"]:
        return f"Type non géré : {', '.join(f['unsupported_kind'])}. Seuls FVG et OB sont analysés."
    if f["bad"]:
        return "Je n'ai pas compris : " + ", ".join(f["bad"]) + f".\nExemple : {'/desactiver' if disable else '/activer'} XAUUSD H1 FVG OB"
    if not (f["markets"] or f["tfs"] or f["kinds"] or f["states"] or f["rng"]):
        return f"Précise au moins un critère. Exemple : {'/desactiver' if disable else '/activer'} XAUUSD H1 FVG OB"
    action = "ignore" if disable else "keep"
    st["rules"].append({"time": now, "action": action, "filter": f, "text": text})
    hit = []
    for z in st["zones"].values():
        if z.get("state") == "morte": continue
        old = z.get("ignored", False)
        z["ignored"] = compute_ignored(z, st["rules"])
        if z["ignored"] != old and z["ignored"] == disable: hit.append(z)
    head = f"🚫 {len(hit)} zone(s) désactivée(s)" if disable else f"✅ {len(hit)} zone(s) réactivée(s)"
    ids = ", ".join(f'#{z["id"]}' for z in hit[:30]) + (" …" if len(hit) > 30 else "")
    return f"{head}\nRègle enregistrée — {criteria_text(cfg, f)}\n" + (ids if hit else "Aucune zone correspondante.")

HELP = ("💬 Parle-moi naturellement (pas besoin de '/' ni d'orthographe parfaite) !\n"
        "• « Montre moi les zones sur XAUUSD » → zones actives (verdict BON / MOYEN / MAUVAIS)\n"
        "• « Mets le V75 en baissier » / « XAUUSD haussier » / « repasse l'or en auto » → biais\n"
        "• « Alerte moi seulement sur les contact de zones en M30 » → filtre d'alertes\n"
        "• « Alerte moi seulement sur les contact des FVG ou OB en m30 » → filtre par type/TF\n"
        "• « Alerte moi sur les creation des englobante avant et apres leurs cloture... »\n"
        "• « Alerte tout » → réactive toutes les alertes\n"
        "• « Quel est le contexte / la killzone sur l'or ? » → fenêtre & manipulation du jour\n"
        "• « Diagnostique le V50 en H1 » → sweep, MSS, absorption/HRLR, FVG/OB, IR\n"
        "• « Ignore les zones 12 et 14 » / « Garde la 12 » / « Zones ignorées »\n"
        "• « Désactive les FVG H1 sur l'or » / « Réactive... » / « Historique des règles »\n"
        "• « Coupe les alertes d'approche » / « Réactive les alertes » / « État des biais »\n"
        "• « Vide toutes les règles confirmer » → repartir à zéro\n"
        "Raccourcis slash : /zones, /liste, /etat, /contexte, /diag, /ignorer, /garder, /ignorees, /desactiver, /activer, /regles, /vider_regles, /attention, /aide.")

def parse_args(cfg, text):
    ids, tfs, rest, words = [], [], [], []
    for tk in text.replace(",", " ").split():
        u = strip_acc(tk).upper()
        tf_m = fuzzy_match_word(u, set(ALL_TFS), 0.85) if len(u) <= 4 else None
        dir_m = fuzzy_match_word(u, set(DIR_WORDS.keys()), 0.78)
        if re.fullmatch(r"#?\d+", u) and not rest: ids.append(int(u.lstrip("#")))
        elif tf_m in ALL_TFS: tfs.append(tf_m)
        elif u in ("TOUT", "VIEUX", "VIEUSES", "ANCIENNES") or dir_m in DIR_WORDS: words.append(dir_m or u)
        else: rest.append(tk)
    return ids, tfs, (find_market(cfg, rest) if rest else None), words

def bias_command(cfg, text):
    t = text.strip()
    if t.lower().startswith("/biais"): t = t[6:]
    elif t.startswith("/"): return None
    _, _, market, words = parse_args(cfg, t)
    w = [DIR_WORDS[x] for x in words if x in DIR_WORDS]
    return (market, w[0]) if market and w else None

def extract_bias_intent(cfg, text):
    if "?" in text: return None
    clean = strip_acc(text).lower()
    if re.search(r"\b(est[- ]ce|quel|quelle|pourquoi|comment|si)\b", clean): return None
    has_action = bool(re.search(r"\b(mets?|met|mettre|passe|passer|change|changer|fixe|fixer|bascule|basculer|repasse|repasser|force|forcer)\b", clean))
    has_bias = bool(re.search(r"\b(biais|biaix|tendance|sens|direction)\b", clean))
    toks = [t for t in re.split(r"[\s,;!?]+", text) if t]
    found = []
    for tk in toks:
        dm = fuzzy_match_word(tk, set(DIR_WORDS.keys()), 0.78)
        if dm and dm in DIR_WORDS:
            dv = DIR_WORDS[dm]
            if dv not in found: found.append(dv)
    if len(found) != 1: return None
    if not (has_action or has_bias or len(toks) <= 4): return None
    ms = find_all_markets_in_text(cfg, text)
    return (ms, found[0]) if ms else None

def set_bias(cfg, st, market, value):
    sym = market["symbol"]; nm = market.get("short", market["name"])
    if value == "auto":
        st["manual"].pop(sym, None)
        return f"✅ {nm} : retour au biais automatique (D1)."
    st["manual"][sym] = value
    old = "baissier" if value == "bull" else "haussier"
    return f"✅ {nm} : biais {dir_text(value)} (manuel). Dis « ignore les {old} sur {nm} » pour les abandonner."

def extract_zone_ids(cfg, text):
    alias_tokens = set()
    for m in cfg["markets"]:
        for a in m.get("aliases", []) + [m["name"], m["symbol"], m.get("short", "")]:
            for part in re.split(r"[\s_\-]+", strip_acc(str(a)).upper()):
                if part: alias_tokens.add(part)
    ids = []
    for m in re.finditer(r"(?<![A-Za-z0-9_])#?(\d+)(?![A-Za-z0-9_])", text):
        full = m.group(0).upper(); num = int(m.group(1))
        if full.startswith("#"): ids.append(num); continue
        if full in alias_tokens: continue
        before = strip_acc(text[:m.start()]).lower().rstrip()
        if re.search(r"\b(zone|zones|id|numero|num|la|le|les|et|ignore|ignorer|garde|garder|remet|remets|remettre|abandonne|oublie)\s*$|,\s*$", before):
            ids.append(num)
    return ids

def apply_ignore(cfg, st, text, now):
    ids = extract_zone_ids(cfg, text)
    _, tfs, _, words = parse_args(cfg, text)
    ms = find_all_markets_in_text(cfg, text)
    market = ms[0] if ms else None
    dirs = [DIR_WORDS[w] for w in words if DIR_WORDS.get(w) in ("bear", "bull")]
    zs = [z for z in st["zones"].values() if z.get("state") != "morte"]
    todo = []
    if any(w in words for w in ("VIEUX", "VIEUSES", "ANCIENNES")):
        days = ids[0] if ids else 14
        todo = [z for z in zs if now - z["t"] > days * 86400 and (not tfs or z["tf"] in tfs) and (not market or z["sym"] == market["symbol"])]
    elif ids: todo = [z for z in zs if z["id"] in ids]
    elif market: todo = [z for z in zs if z["sym"] == market["symbol"] and (not tfs or z["tf"] in tfs) and (not dirs or z["dir"] in dirs)]
    for z in todo: set_manual(st, z, "ignore", now)
    return todo

def bias_line(cfg, st, sym):
    b = st["bias"].get(sym, {})
    nm = names(cfg).get(sym, sym)
    if not b.get("dir"):
        if b.get("src") == "neutre": return f"{nm} : ⚪ neutre (structure D1 indéterminée)"
        return f"{nm} : ⚠️ données indisponibles"
    src = {"manuel": "manuel", "structure": "auto D1", "faible": "auto D1, tendance faible"}[b["src"]]
    return f"{nm} : {dir_text(b['dir'])} ({src})"

def _format_market_zones(cfg, st, market, now, tfs=None):
    zs = [z for z in st["zones"].values() if not z.get("ignored") and z.get("state") != "morte"
          and z["sym"] == market["symbol"] and (not tfs or z["tf"] in tfs)]
    tf_note = f" ({', '.join(tfs)})" if tfs else ""
    return "📋 " + bias_line(cfg, st, market["symbol"]) + tf_note + "\n" + (
        "\n".join(zone_line(z) for z in zs) if zs else "Aucune zone active pour ce filtre.")

def _split_clauses(text):
    norm = strip_acc(text)
    breaks = [0]
    for m in re.finditer(r"(?i)(?:;|\bet\s+(?=(?:desactiv|activ|reactiv|ignor|gard|mets?|passe|coupe|arrete|montre|affiche|diag)\w*))", norm):
        breaks.append(m.start())
        sub = norm[m.start():]
        adv = 1 if sub.startswith(";") else re.match(r"(?i)et\s+", sub).end()
        breaks.append(m.start() + adv)
    breaks.append(len(text))
    parts = []
    for k in range(0, len(breaks) - 1, 2):
        seg = text[breaks[k]:breaks[k+1]].strip()
        if seg: parts.append(seg)
    return parts

def diag(cfg, st, data, market, tf, now):
    sym, nm = market["symbol"], market.get("short", market["name"])
    d = st["bias"].get(sym, {}).get("dir")
    dm, dsym = data.get(sym, {}).get(tf), data.get(sym, {})
    if not d or not dm or CONF_TF not in dsym or "D1" not in dsym:
        return f"{nm} {tf} : biais neutre ou données indisponibles."
    closed, _ = dm
    from bot_core import mirror as _mirror, atr
    cs = closed if d == "bear" else _mirror(closed)
    m30f = dsym[CONF_TF][0] if d == "bear" else _mirror(dsym[CONF_TF][0])
    d1f = dsym["D1"][0] if d == "bear" else _mirror(dsym["D1"][0])
    pools = find_liquidity(cs, __import__("bot_core").GRAN[tf], cfg, m30f, d1f if tf != "D1" else None)
    min_pen = cfg.get("sweep_min_atr", 0.1) * atr(cs)
    found = fvgs(cs, "bear")
    lines = [f"🔍 {nm} {tf} — biais {dir_text(d)} · {len(closed)} bougies · {len(pools)} pools"]
    if not found: return "\n".join(lines) + "\nAucun FVG dans le sens du biais."
    from smc_engine import is_immediate_rebalance, detect_mss
    for fv in reversed(found[-10:]):
        i = fv["i"]
        c2, c3 = cs[i-1], cs[i]
        disp_ok = body(c2) >= wicks(c2) or body(c3) >= wicks(c3)
        ir = is_immediate_rebalance(cs, i, cfg.get("immediate_rebalance_age", 3))
        mss = detect_mss(cs, i)
        sw = check_sweep(cs, i, pools, min_pen, cfg.get("sweep_lookback", 5))
        bot, top = to_real(fv["bot"], fv["top"], d)
        head = f"• {dt_full(cs[i]['t'])} · {fmt_p(bot)}–{fmt_p(top)}"
        if ir: lines.append(f"{head} · ⚠️ Immediate Rebalance (comblé immédiatement)")
        elif not disp_ok: lines.append(f"{head} · ⚠️ Impulsion modérée")
        elif mss and sw:
            r = pool_real(sw, d)
            lines.append(f"{head} · ✅ MSS + Sweep {r['type']} ({r.get('touches',1)}×) à {fmt_p(r['price'])}")
        elif mss: lines.append(f"{head} · ✅ MSS (mais pas de sweep)")
        elif sw:
            r = pool_real(sw, d)
            lines.append(f"{head} · ✅ Sweep {r['type']} ({r.get('touches',1)}×) à {fmt_p(r['price'])}")
        else: lines.append(f"{head} · ⚠️ Pas de sweep (FVG gardé si récent)")
    return "\n".join(lines)

def handle(tg, cfg, st, text, now, data=None):
    t = text.strip()
    if t.startswith("/"):
        cmd, _, arg = t.partition(" ")
        cmd = strip_acc(cmd.lower()).split("@")[0]
        if cmd in ("/start", "/aide", "/help"): tg.send(HELP)
        elif cmd == "/vider_regles":
            if strip_acc(arg.strip().lower()) not in ("confirmer", "confirme", "oui"):
                tg.send(f"⚠️ Cela efface {len(st['rules'])} règle(s) et toutes les décisions manuelles. Dis « /vider_regles confirmer ».")
            else:
                st["rules"] = []
                for z in st["zones"].values():
                    z.pop("manual", None)
                    if z.get("state") != "morte": z["ignored"] = False
                tg.send("🧹 Toutes les règles et décisions manuelles ont été effacées.")
        elif cmd == "/regles":
            if not st["rules"]: tg.send("Aucune règle enregistrée.")
            else:
                msg = "📜 Historique des règles\n"
                for r in st["rules"]:
                    msg += f"• {dt_full(r['time'])} : {'🚫 Désactiver' if r['action']=='ignore' else '✅ Activer'} — {r['text']}\n"
                tg.send(msg)
        elif cmd == "/etat":
            nz = sum(1 for z in st["zones"].values() if z.get("ignored"))
            act = sum(1 for z in st["zones"].values() if not z.get("ignored") and z.get("state") != "morte")
            tg.send("📍 Biais par marché\n" + "\n".join(bias_line(cfg, st, m["symbol"]) for m in cfg["markets"])
                    + f"\n\nZones actives : {act} · ignorées/mortes : {nz}\n" + describe_alert_prefs(st))
        elif cmd == "/attention":
            a = strip_acc(arg.strip().lower())
            if a in ("on", "oui", "activer", "activees"): st["prealerts"] = True; tg.send("🔔 Alertes d'approche activées.")
            elif a in ("off", "non", "stop", "couper", "coupees"): st["prealerts"] = False; tg.send("🔕 Alertes d'approche coupées.")
            else: tg.send("Alertes d'approche : " + ("activées" if st.get("prealerts", True) else "coupées"))
        elif cmd in ("/desactiver", "/desactive"): tg.send(bulk_command(cfg, st, arg, now, True))
        elif cmd in ("/activer", "/reactiver", "/active"): tg.send(bulk_command(cfg, st, arg, now, False))
        elif cmd == "/zones":
            zs = [z for z in st["zones"].values() if not z.get("ignored") and z.get("state") != "morte"]
            tg.send("📋 Zones actives\n\n" + by_market(cfg, st, zs) if zs else "Aucune zone active.")
        elif cmd == "/liste":
            ms = find_all_markets_in_text(cfg, arg) or [parse_args(cfg, arg)[2]] if arg else []
            if not ms or not ms[0]: tg.send("Précise le marché. Exemple : /liste XAUUSD")
            else: tg.send(_format_market_zones(cfg, st, ms[0], now))
        elif cmd == "/ignorer":
            done = apply_ignore(cfg, st, arg, now)
            tg.send(("🚫 Ignorées : " + ", ".join(f'#{z["id"]}' for z in done[:40])) if done else "Aucune zone trouvée.")
        elif cmd == "/garder":
            ids = extract_zone_ids(cfg, arg)
            back = [z for z in st["zones"].values() if z.get("ignored") and z.get("state") != "morte" and (not ids or z["id"] in ids)]
            for z in back: set_manual(st, z, "keep", now)
            tg.send("✅ Remises : " + ", ".join(f'#{z["id"]}' for z in back) if back else "Aucune zone à remettre.")
        elif cmd == "/ignorees":
            zs = [z for z in st["zones"].values() if z.get("ignored") and z.get("state") != "morte"]
            tg.send("🚫 Zones ignorées\n" + "\n".join(zone_line(z) for z in zs) if zs else "Aucune zone ignorée.")
        elif cmd in ("/contexte", "/killzone", "/kz"):
            ms = find_all_markets_in_text(cfg, arg) or cfg["markets"]
            tg.send("⏰ Contexte horaire maintenant (heure de Paris)\n\n" + "\n\n".join(market_context(cfg, st, data or {}, m, now) for m in ms))
        elif cmd == "/diag":
            tfs = parse_args(cfg, arg)[1]
            ms = find_all_markets_in_text(cfg, arg)
            if not ms: tg.send("Exemple : /diag V50 H1")
            else:
                for mk in ms:
                    for tf in tfs or ["H1"]: tg.send(diag(cfg, st, data or {}, mk, tf, now))
        else: tg.send("Commande inconnue. Tape /aide.")
        return

    # ─── Commandes naturelles de filtrage d'alertes ───
    pref_reply = parse_alert_pref_command(st, t)
    if pref_reply:
        tg.send(pref_reply)
        return

    norm = strip_acc(t).lower()
    replies = []

    if any(w in norm for w in ("vider les regles", "vide les regles", "effacer les regles", "efface les regles", "repartir a zero")):
        if any(w in norm for w in ("confirmer", "confirme", "oui")):
            st["rules"] = []
            for z in st["zones"].values():
                z.pop("manual", None)
                if z.get("state") != "morte": z["ignored"] = False
            replies.append("🧹 Règles effacées.")
        else:
            replies.append(f"⚠️ {len(st['rules'])} règle(s) — dis « vide les règles confirmer » pour valider.")
        tg.send("\n\n".join(replies)); return

    if re.search(r"\b(aide|aidez|help|commandes|quoi faire|tu fais quoi|capabilites)\b", norm):
        tg.send(HELP); return

    if re.search(r"\b(regles|historique)\b", norm) and not re.search(r"\b(desactiv|activ|reactiv|ignor|gard)\w*\b", norm):
        if not st["rules"]: replies.append("Aucune règle enregistrée.")
        else:
            msg = "📜 Historique des règles\n"
            for r in st["rules"]: msg += f"• {dt_full(r['time'])} : {'🚫' if r['action']=='ignore' else '✅'} {r['text']}\n"
            replies.append(msg.strip())

    if re.search(r"\b(alertes?|prealertes?|notifications?|approche|approches|attention)\b", norm):
        if re.search(r"\b(off|coupe|couper|coupees|arrete|arreter|stop|desactiv\w*|muet|silence)\b", norm):
            st["prealerts"] = False; replies.append("🔕 Alertes d'approche coupées.")
        elif re.search(r"\b(on|active|activer|activees|reactiv\w*|remets|remet|allume|allumer)\b", norm):
            st["prealerts"] = True; replies.append("🔔 Alertes d'approche réactivées.")

    bias_hit = extract_bias_intent(cfg, t)
    if bias_hit:
        for mk in bias_hit[0]: replies.append(set_bias(cfg, st, mk, bias_hit[1]))

    disable_pat = re.compile(r"(?i)\b(ne prete plus attention aux?|desactiv\w*|bloc\w*|filtre|filtrer)\b")
    enable_pat = re.compile(r"(?i)\b(activ\w*|reactiv\w*|autoris\w*|debloc\w*|prete attention aux?)\b")
    if not replies:
        for cl in _split_clauses(t):
            cn = strip_acc(cl).lower()
            has_id = bool(extract_zone_ids(cfg, cl))
            has_crit = bool(re.search(r"\b(fvg|sibi|bisi|ob|h1|h4|d1|m30|touche\w*|casse\w*|fraiche\w*|du|depuis|aujourd)\b", cn))
            if re.search(r"\b(ignorees?|ignore|ignorer|abandonne|abandonner|oublie|oublier)\b", cn):
                if re.search(r"\bignorees?\b", cn) and not has_id and not find_all_markets_in_text(cfg, cl) and not has_crit:
                    zs = [z for z in st["zones"].values() if z.get("ignored") and z.get("state") != "morte"]
                    replies.append("🚫 Zones ignorées\n" + "\n".join(zone_line(z) for z in zs) if zs else "Aucune zone ignorée.")
                elif has_crit and not has_id:
                    cleaned = re.sub(r"(?i)\b(ignore|ignorer|abandonne|abandonner|oublie|oublier)\b", "", cl).strip()
                    replies.append(bulk_command(cfg, st, cleaned, now, True))
                else:
                    done = apply_ignore(cfg, st, cl, now)
                    replies.append(("🚫 Zones ignorées : " + ", ".join(f'#{z["id"]}' for z in done[:40])) if done else "Aucune zone correspondante.")
            elif re.search(r"\b(garde|garder|remet|remets|remettre|recupere|recuperer)\b", cn):
                if has_crit and not has_id:
                    cleaned = re.sub(r"(?i)\b(garde|garder|remet|remets|remettre|recupere|recuperer)\b", "", cl).strip()
                    replies.append(bulk_command(cfg, st, cleaned, now, False))
                else:
                    ids = extract_zone_ids(cfg, cl)
                    ms = find_all_markets_in_text(cfg, cl)
                    syms = {m["symbol"] for m in ms}
                    back = [z for z in st["zones"].values() if z.get("ignored") and z.get("state") != "morte"
                            and (not ids or z["id"] in ids) and (not syms or z["sym"] in syms)]
                    for z in back: set_manual(st, z, "keep", now)
                    replies.append("✅ Zones remises : " + ", ".join(f'#{z["id"]}' for z in back) if back else "Aucune zone à remettre.")
            elif disable_pat.search(cn): replies.append(bulk_command(cfg, st, disable_pat.sub("", cn).strip(), now, True))
            elif enable_pat.search(cn): replies.append(bulk_command(cfg, st, enable_pat.sub("", cn).strip(), now, False))

    if not replies and re.search(r"\b(diag|diagnostic|diagnostique|explique|expliquer|analyse|analyser|pourquoi|comment)\b", norm):
        ms = find_all_markets_in_text(cfg, t)
        tfs = parse_args(cfg, t)[1]
        if ms:
            for mk in ms:
                for tf in tfs or ["H1"]: replies.append(diag(cfg, st, data or {}, mk, tf, now))

    if not replies and re.search(r"\b(contexte|killzone|kz|session|sessions|asie|manipulation|volatilite|moment|fenetre|entrer)\b", norm):
        ms = find_all_markets_in_text(cfg, t) or cfg["markets"]
        replies.append("⏰ Contexte horaire maintenant (heure de Paris)\n\n" + "\n\n".join(market_context(cfg, st, data or {}, m, now) for m in ms))

    if not replies and re.search(r"\b(etat|biais|biaix|tendances?|resume|resumer|bilan)\b", norm):
        ms = find_all_markets_in_text(cfg, t)
        if ms: replies.append("📍 Biais demandé\n" + "\n".join(bias_line(cfg, st, m["symbol"]) for m in ms))
        else:
            nz = sum(1 for z in st["zones"].values() if z.get("ignored"))
            act = sum(1 for z in st["zones"].values() if not z.get("ignored") and z.get("state") != "morte")
            replies.append("📍 Biais par marché\n" + "\n".join(bias_line(cfg, st, m["symbol"]) for m in cfg["markets"])
                          + f"\n\nZones actives : {act} · ignorées/mortes : {nz}\n" + describe_alert_prefs(st))

    if not replies:
        ms = find_all_markets_in_text(cfg, t)
        tfs = parse_args(cfg, t)[1]
        if ms:
            for mk in ms: replies.append(_format_market_zones(cfg, st, mk, now, tfs=tfs))
        elif re.search(r"\b(zones?|liste|lister|actives?|setups?|fvg|sibi|bisi|ob)\b", norm):
            zs = [z for z in st["zones"].values() if not z.get("ignored") and z.get("state") != "morte" and (not tfs or z["tf"] in tfs)]
            replies.append("📋 Zones actives\n\n" + by_market(cfg, st, zs) if zs else "Aucune zone active.")

    if replies: tg.send("\n\n".join(replies))
    else: tg.send("Je n'ai pas tout saisi. Essaie : « Montre moi les zones sur l'or », « Alerte moi seulement sur les contact de zones en M30 », « Alerte tout », « /aide ».")