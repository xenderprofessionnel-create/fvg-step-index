# bot.py
"""Orchestration : cycle de vie des zones, confirmations, englobantes pré/post clôture, alertes, run()."""

import os, sys, time, json, calendar
from bot_core import (GRAN, TFS, ALL_TFS, CONF_TF, STATE_FILE, CHAT_ID,
                       fmt_p, dt_full, ddmm, atr, body, wicks, mirror, red, green,
                       hit_zone, load_config, load_state, save_state, prune_old_dead_zones,
                       reapply_rules, compute_ignored, set_manual, conf_tfs, prox_tf,
                       Telegram, Deriv, window_candles, is_engulfing, is_multi_engulfing,
                       is_hammer_or_pinbar, split, allow_alert)
from smc_engine import (find_liquidity, discover, build_rec, htf_liquidity, zkey,
                         analyze_price_behavior, auto_direction, fvgs, is_immediate_rebalance,
                         detect_mss, detect_nested_fvg, update_h1_m30_sync,
                         to_real, premium, pool_real, check_sweep, has_mss_impulse)
from sessions import entry_quality, get_session, grid_of
from formatter import (names, dir_text, zone_line, by_market, touch_msg, engulfing_msg,
                        overshoot_msg, fvg_evaluation, confluence_score, prem_tag, qitem,
                        handle, bias_command, set_bias, find_all_markets_in_text, bias_line,
                        parse_args)

# ─── Biais ───
def direction_of(cfg, st, sym, dm):
    man = st["manual"].get(sym)
    if man: return man, "manuel"
    return auto_direction(dm["D1"][0][-cfg["bias_candles"]["D1"]:], cfg.get("neutral_bias", True))

def recent_cutoff(now):
    from bot_core import TZ_HOURS
    loc = time.gmtime(now + TZ_HOURS * 3600)
    return calendar.timegm((loc.tm_year, loc.tm_mon, loc.tm_mday, 0, 0, 0)) - int(round(TZ_HOURS * 3600)) - 86400

def is_recent(z, now): return z["t"] >= recent_cutoff(now)

def live(st, z, now):
    if z.get("ignored") or z.get("state") == "morte": return False
    if z.get("state") == "cassée" and not is_recent(z, now): return False
    return True

# ─── Cycle de vie ───
def classify(z, price):
    if z["dir"] == "bear":
        if price > z["top"]: return "out"
        if price < z["bot"]: return "sens"
    else:
        if price < z["bot"]: return "out"
        if price > z["top"]: return "sens"
    return "inside"

def more_extreme(z, price, ref):
    return price < ref if z["dir"] == "bear" else price > ref

def refresh_zone(z, closed, fm=None):
    """Recalcule l'état ; retourne motif de mort ou None."""
    if z.get("state") == "morte": return None
    touched, out_streak, first, seq, out_dead, last = False, 0, None, False, False, None
    fib = z.get("fib50")
    tgt = dict(z["target"]) if z.get("target") else None
    fibt = bool(z.get("fib_touched"))
    for c in closed:
        if c["t"] <= z["ti"]: continue
        if hit_zone(z, c): touched = True
        if fib is not None and ((z["dir"] == "bear" and c["h"] >= fib) or (z["dir"] == "bull" and c["l"] <= fib)):
            fibt = True
        if tgt and not tgt.get("hit") and ((z["dir"] == "bear" and c["l"] <= tgt["price"]) or (z["dir"] == "bull" and c["h"] >= tgt["price"])):
            tgt["hit"] = True
        if not touched: continue
        side = classify(z, c["c"]); last = side
        if side == "out":
            out_streak += 1; first = None
            if out_streak >= 2: out_dead = True
        else:
            out_streak = 0
            if side == "sens":
                if first is None: first = c["c"]
                elif more_extreme(z, c["c"], first): seq = True
            else: first = None
    if fm:
        if hit_zone(z, fm): touched = True
        if fib is not None and ((z["dir"] == "bear" and fm["h"] >= fib) or (z["dir"] == "bull" and fm["l"] <= fib)): fibt = True
    z["fib_touched"] = fibt
    if tgt is not None: z["target"] = tgt
    dead = None
    if z.get("pair"):
        if z["kind"] == "FVG" and seq: dead = "2 clôtures au-delà du FVG dans le sens du biais (FVG+OB)"
        if z["kind"] == "OB" and out_dead: dead = "2 clôtures hors de l'OB contre le biais (FVG+OB)"
    elif out_dead: dead = "2 clôtures consécutives hors de la zone contre le biais"
    elif seq: dead = "séquence complète validée"
    if dead: return dead
    z["state"] = "fraîche" if not touched else ("cassée" if last == "out" else "touchée")
    if z["state"] == "touchée" and not z.get("visits"): z["visits"] = 1
    z["behavior"] = analyze_price_behavior(z, closed) if touched else None
    return None

def kill(st, dead):
    pairs = set()
    for zid, reason in dead.items():
        z = st["zones"].get(zid)
        if not z: continue
        z["state"], z["ignored"], z["dead_reason"] = "morte", True, reason
        if z.get("pair"): pairs.add(z["pair"])
    for z in st["zones"].values():
        if z.get("pair") in pairs and z.get("state") != "morte":
            z["state"], z["ignored"], z["dead_reason"] = "morte", True, "zone jumelle (FVG+OB) invalidée"

def contact_update(z, m30, since):
    cl, fm = m30
    inside, entered = z.get("inside", False), None
    for c in cl + ([fm] if fm else []):
        if c["t"] + GRAN[CONF_TF] <= since: continue
        hit = hit_zone(z, c)
        if hit and not inside and entered is None: entered = c["t"]
        inside = hit
    z["inside"] = inside
    return entered

def overshoot_update(cfg, z, m30, since, now):
    cl, fm = m30
    cd = cfg.get("overshoot_cooldown_min", 90) * 60
    last_os = z.get("last_overshoot_t", 0)
    for c in cl + ([fm] if fm else []):
        if c["t"] + GRAN[CONF_TF] <= since: continue
        crossed = (z["dir"] == "bear" and c["h"] > z["top"]) or (z["dir"] == "bull" and c["l"] < z["bot"])
        if crossed and now - last_os >= cd:
            z["last_overshoot_t"] = now
            return c["t"]
    return None

def register_entry(cfg, z, entered_t, now, touches):
    z["visits"] = z.get("visits", 0) + 1
    if now - z.get("last_alert_t", 0) >= cfg["revisit_cooldown_min"] * 60:
        z["last_alert_t"], z["touch_t"], z["watch"] = now, entered_t, True
        touches.append(str(z["id"]))

# ─── Confirmations & Englobantes multi-bougies (avant & après clôture) ───
def _default_tf_conf(z, closed):
    return dict(cur=closed[-1]["t"] if closed else 0, first=None, inside=False, done=False,
                touched=z.get("state") != "fraîche", hrlr_warned=False, seen_sigs=[])

def init_conf(z, data):
    z["conf"] = {}
    for tf in conf_tfs(z["tf"]):
        dm = data.get(z["sym"], {}).get(tf)
        z["conf"][tf] = _default_tf_conf(z, dm[0] if dm else [])

def _zone_proximity_context(z, candles, idx, max_candles_after, near_dist):
    """Vérifie si la bougie `idx` est dans la zone OU proche après un contact récent."""
    c = candles[idx]
    if hit_zone(z, c):
        return "inside"

    # Le prix est sorti : vérifie s'il est proche et du bon côté de la zone
    if z["dir"] == "bull":
        dist = c["l"] - z["top"]
        if dist < -near_dist or dist > near_dist:
            return None
    else:
        dist = z["bot"] - c["h"]
        if dist < -near_dist or dist > near_dist:
            return None

    # Vérifie que la zone a été touchée récemment (dans les `max_candles_after` bougies précédentes)
    start = max(0, idx - max_candles_after)
    for k in range(idx - 1, start - 1, -1):
        if candles[k]["t"] <= z["ti"]:
            break
        if hit_zone(z, candles[k]):
            return "near_outside"
    return None

def check_engulfing_events(cfg, z, data, engulf_events):
    """Détecte les englobantes multi-bougies (>1 bougie) dans la zone ou proche après sortie,
    à la fois AVANT clôture (bougie en cours) et APRÈS clôture (bougie clôturée)."""
    max_after = cfg.get("engulfing_max_candles_after", 6)
    near_mult = cfg.get("engulfing_near_atr", 1.5)
    seen_eng = set(z.get("seen_engulfing", []))

    for tf in conf_tfs(z["tf"]):
        dm = data.get(z["sym"], {}).get(tf)
        if not dm or not dm[0]:
            continue
        closed, fm = dm
        ordered = sorted(closed, key=lambda x: x["t"])
        near_dist = near_mult * atr(ordered)

        # 1) Vérification APRÈS clôture sur les 2 dernières bougies clôturées récentes
        for idx in range(max(2, len(ordered) - 2), len(ordered)):
            c = ordered[idx]
            if c["t"] <= z["ti"]:
                continue
            cnt = is_multi_engulfing(ordered, idx, z["dir"], min_candles=2, max_lookback=4)
            if cnt < 2:
                continue
            loc = _zone_proximity_context(z, ordered, idx, max_after, near_dist)
            if not loc:
                continue
            key = f"post|{tf}|{c['t']}"
            if key not in seen_eng:
                seen_eng.add(key)
                engulf_events.append(dict(
                    zid=str(z["id"]), stage="post", tf=tf, t=c["t"],
                    close=c["c"], count=cnt, location=loc
                ))

        # 2) Vérification AVANT clôture sur la bougie en formation `fm`
        if fm and fm["t"] > z["ti"]:
            combined = ordered + [fm]
            idx = len(combined) - 1
            cnt = is_multi_engulfing(combined, idx, z["dir"], min_candles=2, max_lookback=4)
            if cnt >= 2:
                loc = _zone_proximity_context(z, combined, idx, max_after, near_dist)
                if loc:
                    key = f"pre|{tf}|{fm['t']}"
                    if key not in seen_eng:
                        seen_eng.add(key)
                        engulf_events.append(dict(
                            zid=str(z["id"]), stage="pre", tf=tf, t=fm["t"],
                            close=fm["c"], count=cnt, location=loc
                        ))

    z["seen_engulfing"] = sorted(seen_eng)[-120:]

def check_confirmations(z, data, alerts):
    zone_closed = data.get(z["sym"], {}).get(z["tf"], ([], None))[0]

    def sig_list(prev_c, curr_c, tf):
        if not hit_zone(z, curr_c): return []
        d = z["dir"]; sigs = []
        if is_engulfing(prev_c, curr_c, d): sigs.append(f"bougie qui avale ({tf})")
        if is_hammer_or_pinbar(curr_c, d): sigs.append(("marteau" if d == "bull" else "étoile filante / rejet") + f" ({tf})")
        b, w = body(curr_c), wicks(curr_c)
        if b > w and ((d == "bull" and green(curr_c)) or (d == "bear" and red(curr_c))):
            sigs.append(f"impulsion franche ({tf})")
        ote = z.get("ote")
        if ote and ote[0] <= curr_c["h"] and curr_c["l"] <= ote[1]:
            sigs.append(f"réaction en OTE ({tf})")
        elif z.get("fib50") is not None:
            span = max(z["top"] - z["bot"], 1e-9)
            if abs(curr_c["c"] - z["fib50"]) <= 0.15 * span: sigs.append(f"réaction sur 0.50 ({tf})")
        return sigs

    for tf in conf_tfs(z["tf"]):
        dm = data.get(z["sym"], {}).get(tf)
        if not dm or not dm[0]: continue
        ordered = sorted(dm[0], key=lambda x: x["t"])
        conf_map = z.setdefault("conf", {})
        cs_ = conf_map.get(tf)
        if cs_ is None:
            conf_map[tf] = _default_tf_conf(z, ordered); continue
        seen_sigs = set(cs_.get("seen_sigs", []))
        beh_src = zone_closed or ordered
        for idx, c in enumerate(ordered):
            if c["t"] <= cs_["cur"]: continue
            cs_["cur"] = c["t"]
            prev_c = ordered[idx - 1] if idx > 0 else None
            if hit_zone(z, c): cs_["touched"] = True
            if not cs_["touched"]: continue
            for sig in sig_list(prev_c, c, tf):
                k = f"{c['t']}|{sig}"
                if k not in seen_sigs:
                    seen_sigs.add(k); alerts.append((str(z["id"]), sig))
            side = classify(z, c["c"])
            if side == "inside":
                cs_["first"], cs_["done"] = None, False
                if not cs_["inside"]:
                    alerts.append((str(z["id"]), f"clôture à l'intérieur ({tf})")); cs_["inside"] = True
                if not cs_.get("hrlr_warned") and analyze_price_behavior(z, beh_src) == "absorption_hrlr":
                    cs_["hrlr_warned"] = True
                    alerts.append((str(z["id"]), f"absorption / HRLR ({tf})"))
            elif side == "sens":
                cs_["inside"] = False
                if not cs_.get("hrlr_warned") and analyze_price_behavior(z, beh_src) == "absorption_hrlr":
                    cs_["hrlr_warned"] = True
                    alerts.append((str(z["id"]), f"absorption / HRLR ({tf})"))
                if cs_["first"] is None:
                    cs_["first"] = c["c"]; alerts.append((str(z["id"]), f"1re clôture dans le sens ({tf})"))
                elif not cs_["done"] and more_extreme(z, c["c"], cs_["first"]):
                    cs_["done"] = True; alerts.append((str(z["id"]), f"séquence complète validée ({tf})"))
            else:
                cs_["inside"], cs_["first"], cs_["done"] = False, None, False
        cs_["seen_sigs"] = sorted(seen_sigs)[-100:]

# ─── Analyse ───
def analyse(cfg, st, data, now):
    new_ids, touches, alerts, overshoots, engulf_events = [], [], [], [], []
    since = st["last_run"] or (now - 3600)

    for m in cfg["markets"]:
        sym, dm = m["symbol"], data.get(m["symbol"], {})
        if not all(tf in dm for tf in ALL_TFS):
            st["bias"][sym] = {"dir": None, "src": "données indisponibles"}; continue
        d, src = direction_of(cfg, st, sym, dm)
        st["bias"][sym] = {"dir": d, "src": src}

    dead = {}
    for zid, z in st["zones"].items():
        if z.get("ignored") or z.get("state") == "morte": continue
        if z.get("state") == "cassée" and not is_recent(z, now):
            dead[zid] = "ancienne zone cassée expirée"; continue
        dm = data.get(z["sym"], {}).get(z["tf"])
        if dm:
            r = refresh_zone(z, dm[0], dm[1])
            if r: dead[zid] = r

    index = {zkey(z): zid for zid, z in st["zones"].items()}
    created, new_dead, pcache = [], {}, {}
    for m in cfg["markets"]:
        sym = m["symbol"]
        d = st["bias"].get(sym, {}).get("dir")
        if not d: continue
        dm = data[sym]
        m30f = dm[CONF_TF][0] if d == "bear" else mirror(dm[CONF_TF][0])
        d1f = dm["D1"][0] if d == "bear" else mirror(dm["D1"][0])
        grid = m.get("session_grid", "forex")
        for tf in TFS:
            closed, fm = dm[tf]
            cs = closed if d == "bear" else mirror(closed)
            if len(cs) < 20: continue
            pools = find_liquidity(cs, GRAN[tf], cfg, m30f, d1f if tf != "D1" else None)
            pcache[(sym, tf)] = pools
            for c in discover(cs, tf, cfg, pools):
                rec = build_rec(c, sym, tf, d, grid, cfg)
                key = zkey(rec)
                if key in index: continue
                rec.update(id=st["next_id"], seen=now, ignored=False)
                zid = str(rec["id"])
                rec["nested_fvg"] = detect_nested_fvg(rec, data, d)
                r = refresh_zone(rec, closed, fm)
                if r: new_dead[zid] = r
                init_conf(rec, data)
                st["zones"][zid] = rec
                index[key] = zid
                created.append(zid)
                st["next_id"] += 1

    done = set(created)
    for zid, z in st["zones"].items():
        if zid in done or z.get("ignored") or z.get("state") == "morte": continue
        m30 = data.get(z["sym"], {}).get(CONF_TF)
        if m30 and zid not in dead:
            entered = contact_update(z, m30, since)
            if entered: register_entry(cfg, z, entered, now, touches)
            os_t = overshoot_update(cfg, z, m30, since, now)
            if os_t: overshoots.append((zid, os_t))
        check_confirmations(z, data, alerts)
        check_engulfing_events(cfg, z, data, engulf_events)

    kill(st, dead); kill(st, new_dead)
    reapply_rules(st)

    # Synchronisation H1 + M30 (FVG et OB) sur toutes les zones vivantes
    update_h1_m30_sync([z for z in st["zones"].values() if live(st, z, now)], data)

    for z in st["zones"].values():
        d = st["bias"].get(z["sym"], {}).get("dir")
        if d and (z["sym"], z["tf"]) in pcache:
            z["above_liq"] = htf_liquidity(z, pcache, d, now)

    stale_dead = {}
    for zid in created:
        z = st["zones"][zid]
        if z.get("ignored") or z.get("state") == "morte": continue
        m30 = data.get(z["sym"], {}).get(CONF_TF)
        entered = contact_update(z, m30, since) if m30 else None
        if z.get("state") == "fraîche" or is_recent(z, now) or entered:
            if entered: register_entry(cfg, z, entered, now, touches)
            else: new_ids.append(zid)
            check_engulfing_events(cfg, z, data, engulf_events)
        else:
            stale_dead[zid] = "déjà touchée avant d'être vue"
    if stale_dead: kill(st, stale_dead)
    return new_ids, touches, alerts, overshoots, engulf_events

# ─── Proximité ───
PRE_DEFAULTS = {"approach_atr": 1.0, "prealert_gap_min": 30, "prealert_silent": False,
                "prealert_max_lines": 8, "prox_pause_m30": 5}

def pre(cfg, key): return cfg.get(key, PRE_DEFAULTS[key])

def proximity(cfg, st, data, now):
    approaches = []
    for z in st["zones"].values():
        if not live(st, z, now): continue
        if not allow_alert(st, "prealert", z): continue
        ptf = prox_tf(cfg, z["tf"])
        cd = data.get(z["sym"], {}).get(ptf)
        m30 = data.get(z["sym"], {}).get(CONF_TF)
        if not cd or not cd[0] or not m30 or not m30[0]: continue
        pc = z.get("prox_count", 0)
        pt = z.get("prox_pause_t")
        if pt is not None:
            n_new = sum(1 for c in m30[0] if c["t"] > pt)
            if n_new < pre(cfg, "prox_pause_m30"): continue
        closed, fm = cd
        cur = fm or closed[-1]
        cid = fm["t"] if fm else closed[-1]["t"] + GRAN[ptf]
        price, thr = cur["c"], pre(cfg, "approach_atr") * atr(closed)
        if thr <= 0 or price <= 0 or z.get("inside") or z.get("prox_cid") == cid: continue
        if hit_zone(z, cur): continue
        pos = "above" if price > z["top"] else "below"
        dist = price - z["top"] if pos == "above" else z["bot"] - price
        if dist <= thr:
            approaches.append(dict(z=z, pos=pos, price=price, pct=100 * dist / price, cid=cid,
                                    reset_pause=(pt is not None), cur_count=0 if pt is not None else pc))
    return approaches

def prealert_digest(cfg, st, approaches, now, data=None):
    if not st.get("prealerts", True) or not approaches: return None
    if not allow_alert(st, "prealert"): return None
    if now - st.get("last_prealert", 0) < pre(cfg, "prealert_gap_min") * 60: return None
    ap = sorted(approaches, key=lambda a: a["pct"])[: pre(cfg, "prealert_max_lines")]
    nm, out, cur = names(cfg), ["⚠️ ATTENTION ! Le prix s'approche d'une zone"], None
    for a in ap:
        if a["z"]["sym"] != cur:
            cur = a["z"]["sym"]; out.append(f"\n{nm[cur]} · prix {fmt_p(a['price'])}")
        out.append("• " + zone_line(a["z"]).replace("\n", " | "))
    st["last_prealert"] = now
    for a in ap:
        z = a["z"]; z["prox_cid"] = a["cid"]
        new_cnt = a["cur_count"] + 1
        z["prox_count"] = new_cnt
        if new_cnt >= 2:
            m30 = (data or {}).get(z["sym"], {}).get(CONF_TF)
            z["prox_pause_t"] = m30[0][-1]["t"] if m30 and m30[0] else now
        elif a.get("reset_pause"): z["prox_pause_t"] = None
    return dict(text="\n".join(out), silent=bool(pre(cfg, "prealert_silent")))

# ─── Updates ───
def handle_update(tg, cfg, st, u, now, data):
    if "callback_query" in u:
        cq = u["callback_query"]
        if str(cq.get("message", {}).get("chat", {}).get("id")) != CHAT_ID: return
        kind, _, zid = cq.get("data", "").partition(":")
        z = st["zones"].get(zid)
        if kind == "ign" and z:
            set_manual(st, z, "ignore", now)
            tg.answer(cq["id"], f"#{zid} ignorée")
            tg.send(f"🚫 #{zid} ignorée.")
        else: tg.answer(cq["id"], "Zone introuvable")
    elif "message" in u and "text" in u["message"]:
        if str(u["message"]["chat"]["id"]) != CHAT_ID: return
        txt = u["message"]["text"]
        bc = bias_command(cfg, txt)
        if bc: tg.send(set_bias(cfg, st, bc[0], bc[1]))
        else: handle(tg, cfg, st, txt, now, data)

def process_updates(tg, cfg, st, ups, now, data=None):
    fails = st.setdefault("tg_fail", {})
    changed = False
    for u in sorted(ups, key=lambda x: x["update_id"]):
        uid = u["update_id"]
        try: handle_update(tg, cfg, st, u, now, data)
        except Exception as e:
            n = fails.get(str(uid), 0) + 1
            fails[str(uid)] = n; changed = True
            print(f"Erreur commande #{uid} (essai {n}/3) :", e)
            if n < 3: break
            try: tg.send(f"⚠️ Commande abandonnée : {e}")
            except Exception: pass
            fails.pop(str(uid), None)
        else:
            fails.pop(str(uid), None); changed = True
        st["tg_offset"] = max(st["tg_offset"], uid + 1)
    if changed: save_state(st)

# ─── Envoi ───
def flush(tg, st):
    while st["outbox"]:
        item = st["outbox"][0]
        if isinstance(item, dict): tg.send(item["text"], silent=item.get("silent", False))
        else: tg.send(item)
        st["outbox"].pop(0); save_state(st)

# ─── Run ───
def run(mode="", deriv=None, tg=None, now=None):
    cfg = load_config()
    if mode == "reset":
        try: os.remove(STATE_FILE)
        except OSError: pass
    st = load_state()
    now = int(time.time()) if now is None else now
    prune_old_dead_zones(st, now)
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
            except Exception as e:
                print(f'Données indisponibles {m["symbol"]} {tf} : {e}')

    try: ups = tg.updates(st["tg_offset"])
    except Exception as e: print("Lecture Telegram impossible :", e); ups = []
    process_updates(tg, cfg, st, ups, now, data)

    new_ids, touches, alerts, overshoots, engulf_events = analyse(cfg, st, data, now)
    approaches = proximity(cfg, st, data, now)
    out = st["outbox"]

    if not st["initialized"]:
        for z in st["zones"].values():
            if z.get("state") != "fraîche" and not is_recent(z, now):
                z["ignored"], z["state"] = True, "morte"
                z.setdefault("dead_reason", "ancienne zone déjà touchée (démarrage)")
        zs = [z for z in st["zones"].values() if live(st, z, now)]
        if not zs: out.append("Aucune zone valide à surveiller pour le moment.")
        else:
            msg = "📊 Zones actives (SMC v4 — H1+M30 Sync + Englobantes)\n\n"
            msg += "\n\n".join(bias_line(cfg, st, m["symbol"]) for m in cfg["markets"])
            msg += "\n\n" + by_market(cfg, st, zs)
            out.append(msg)
        for a in approaches: a["z"]["prox_cid"] = a["cid"]
        st["initialized"] = True
    else:
        zs_new = [st["zones"][i] for i in new_ids
                  if live(st, st["zones"][i], now) and allow_alert(st, "new_zone", st["zones"][i])]
        if zs_new: out.append("🆕 Nouvelles zones (SMC)\n\n" + by_market(cfg, st, zs_new))

        def quality(z, epoch):
            return entry_quality(cfg, data, z["sym"], z["dir"], epoch, now)

        for zid in touches:
            z = st["zones"].get(zid)
            if z and live(st, z, now) and allow_alert(st, "touch", z):
                q = quality(z, z.get("touch_t") or now)
                out.append(qitem(cfg, touch_msg(cfg, z, "Le prix est revenu sur la zone.") + "\n" + "\n".join(q["lines"]), [q["level"]]))

        for ev in engulf_events:
            z = st["zones"].get(ev["zid"])
            if z and live(st, z, now) and allow_alert(st, "engulfing", z, stage=ev["stage"]):
                q = quality(z, ev["t"])
                out.append(qitem(cfg, engulfing_msg(cfg, z, ev) + "\n" + "\n".join(q["lines"]), [q["level"]]))

        for zid, os_t in overshoots:
            z = st["zones"].get(zid)
            if z and live(st, z, now) and allow_alert(st, "overshoot", z):
                q = quality(z, os_t)
                out.append(qitem(cfg, overshoot_msg(cfg, z, os_t) + "\n" + "\n".join(q["lines"]), [q["level"]]))

        if alerts:
            by = {}
            for zid, reason in alerts:
                z = st["zones"].get(zid)
                if not z or not allow_alert(st, "confirm", z): continue
                if live(st, z, now) or (z.get("state") == "morte" and "séquence complète validée" in reason):
                    by.setdefault(zid, []).append(reason)
            if by:
                blocks, lv = [], []
                for zid, rs in by.items():
                    z = st["zones"][zid]
                    q = quality(z, now); lv.append(q["level"])
                    blocks.append(f"{names(cfg)[z['sym']]}\n{zone_line(z)}\n" + "\n".join("• " + r for r in rs) + "\n" + "\n".join(q["lines"]))
                out.append(qitem(cfg, "🎯 CONFIRMATIONS (clôtures)\n\n" + "\n\n".join(blocks), lv))

        msg = prealert_digest(cfg, st, approaches, now, data)
        if msg: out.append(msg)

    st["last_run"] = now
    save_state(st)
    try: flush(tg, st)
    except Exception as e: print("Envoi impossible, réessai au prochain passage :", e)
    return st

if __name__ == "__main__":
    try: run(sys.argv[1] if len(sys.argv) > 1 else "")
    except Exception as e: print("ERREUR :", e); sys.exit(1)