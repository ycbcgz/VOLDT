#!/usr/bin/env python3
"""Pilotage local d'un chargeur portable Voldt (appareil Tuya, protocole local 3.5), sans cloud.

Commandes :
  serve             service : charge uniquement en heures creuses + page web de pilotage
  scan              trouve l'identifiant et la version du chargeur sur le réseau local
  status            état du chargeur (--json pour les points de données bruts)
  watch             mesures en direct (tension, courant, puissance, énergie) ; Ctrl+C pour quitter
  start | stop      démarre / arrête la charge
  amps N            règle le courant de charge (8, 10, 13 ou 16 A)
  tarif             affiche HP/HC maintenant et les prochains changements (vérifier sa configuration)

Paramètres : fichier voldt.json (voir voldt.example.json), remplaçables par --ip/--id/--key/--version
ou par les variables d'environnement VOLDT_IP / VOLDT_ID / VOLDT_KEY / VOLDT_VERSION.

Le chargeur n'accepte en général qu'une connexion locale à la fois : quand le service tourne,
piloter par sa page web (ou son API) plutôt qu'avec start / stop / amps.
"""
import argparse
import base64
import collections
import datetime
import hmac
import json
import logging
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import tinytuya
except ImportError:
    sys.exit("Module tinytuya manquant : pip install -r requirements.txt")
try:
    from zoneinfo import ZoneInfo
except ImportError:
    sys.exit("Python 3.9 ou plus récent requis (zoneinfo)")

log = logging.getLogger("voldt")

# ---------------------------------------------------------------------------------------------
# Points de données (DP) Tuya du chargeur (catégorie qccdz)
# ---------------------------------------------------------------------------------------------
DP_STATE = "3"      # état : charger_free, charger_insert, charger_wait, charger_charging, charger_end…
DP_CUR_SET = "4"    # courant réglé (A), paliers 8/10/13/16 seulement (autres valeurs ignorées)
DP_PHASE_A = "6"    # brut base64 : 2 octets tension (0,1 V), 3 octets courant (mA), 3 octets puissance (W)
DP_POWER = "9"      # puissance totale (W)
DP_MODE = "14"      # charge_now, charge_pct, charge_energy, charge_schedule
DP_SWITCH = "18"    # marche / arrêt
DP_FW = "23"        # version du firmware
DP_TEMP = "24"      # température interne (°C)
DP_WAKE = "27"      # "online" / "offline" ; écrire "online" en local réveille les mesures

AMPS = (8, 10, 13, 16)
FREE = "charger_free"
CHARGING = "charger_charging"
STATES = {
    "charger_free": "libre (voiture débranchée)",
    "charger_insert": "voiture branchée",
    "charger_wait": "en attente",
    "charger_charging": "en charge",
    "charger_pause": "en pause",
    "charger_end": "charge terminée",
    "charger_fault": "défaut",
}

# Rythmes du service
POLL = 10           # s entre deux lectures (cas général)
POLL_GUARD = 2      # s entre deux lectures en HP, mode HC uniquement, voiture branchée
POLL_LIVE = 3       # s entre deux lectures quand la page web est ouverte (mesures en direct)
OFFLINE_RETRY = 5   # s entre deux tentatives quand le chargeur ne répond pas
RETRY = 30          # s entre deux tentatives d'un même ordre automatique que le chargeur n'a pas suivi
REDISCOVER = 300    # s minimum entre deux recherches de la nouvelle IP du chargeur
FRESH = 70          # s : au-delà, la puissance lue est une valeur figée


def decode_phase(raw):
    """DP 6 → (tension V, courant A)."""
    try:
        b = base64.b64decode(raw)
        if len(b) < 8:
            return None, None
        return int.from_bytes(b[0:2], "big") / 10, int.from_bytes(b[2:5], "big") / 1000
    except Exception:
        return None, None


# ---------------------------------------------------------------------------------------------
# Accès au chargeur
# ---------------------------------------------------------------------------------------------
class Charger:
    def __init__(self, dev_id, ip, key, version=3.5):
        self.id, self.ip, self.key, self.version = dev_id, ip, key, float(version)
        self.dev = None
        self.dps = {}
        self.meas_ts = None  # heure de la dernière mesure fraîche (DP 6 poussé par le chargeur)
        self.wake_ts = 0.0

    def close(self):
        if self.dev:
            try:
                self.dev.close()
            except Exception:
                pass
        self.dev = None

    def _connect(self):
        if self.dev is None:
            self.dev = tinytuya.Device(self.id, self.ip, self.key, version=self.version, persist=True)
            self.dev.set_socketTimeout(3)
            self.dev.set_socketRetryLimit(1)
            self.dev.set_socketRetryDelay(1)

    def _absorb(self, dps):
        self.dps.update(dps)
        if DP_PHASE_A in dps:
            self.meas_ts = time.time()

    def _drain(self, timeout):
        """Lit les messages poussés par le chargeur (jusqu'à `timeout` s de silence)."""
        self.dev.set_socketTimeout(timeout)
        try:
            for _ in range(40):
                m = self.dev.receive()
                if not isinstance(m, dict) or not isinstance(m.get("dps"), dict):
                    break
                self._absorb(m["dps"])
        finally:
            if self.dev:
                self.dev.set_socketTimeout(3)

    def poll(self, wake=False):
        """Lit l'état complet. Retourne True si le chargeur a répondu.

        Le chargeur ne pousse tension / courant / puissance que lorsqu'il est « réveillé » (normalement par
        l'appli via le cloud) ; sinon il renvoie la dernière puissance connue, figée. Écrire DP 27 = "online"
        en local le réveille : mesure fraîche ~0,5 s après chaque écriture."""
        try:
            self._connect()
            self._drain(0.2)  # messages en attente : sinon status() lirait l'un d'eux à la place de sa réponse
            r = self.dev.status()
            if not isinstance(r, dict) or "dps" not in r:
                log.debug("lecture : %s", r)
                self.close()
                return False
            self._absorb(r["dps"])
            if wake:
                self.wake_ts = time.time()
                self.dev.set_value(int(DP_WAKE), "online", nowait=True)
            self.dev.updatedps([int(DP_PHASE_A), int(DP_POWER), int(DP_TEMP)], nowait=True)
            self._drain(1.2)
            return True
        except Exception as e:
            log.debug("lecture : %s", e)
            self.close()
            return False

    def send(self, values):
        """Écrit des DP en un seul message. Retourne (ok, message)."""
        try:
            self._connect()
            r = self.dev.set_multiple_values({str(k): v for k, v in values.items()})
            if isinstance(r, dict) and ("Error" in r or "Err" in r):
                self.close()
                return False, f"refusé par le chargeur : {r.get('Error')}"
            for k, v in values.items():
                self.dps[str(k)] = v
            return True, "envoyé"
        except Exception as e:
            self.close()
            return False, f"chargeur injoignable : {e}"

    def send_checked(self, values, dp, expected):
        """Le chargeur acquitte même ce qu'il ignore : on relit la valeur avant de dire « appliqué »."""
        ok, msg = self.send(values)
        if not ok:
            return ok, msg
        for _ in range(3):
            time.sleep(2)
            if self.poll() and self.dps.get(dp) == expected:
                return True, "appliqué"
        return False, f"ignoré par le chargeur (valeur lue : {self.dps.get(dp)})"

    def start(self, check=True):
        # Comme l'appli : mode « charge immédiate » ET marche dans le même message.
        # Un simple 18 = true est refusé après un arrêt. La voiture reprend 25 à 60 s après.
        values = {DP_MODE: "charge_now", DP_SWITCH: True}
        return self.send_checked(values, DP_SWITCH, True) if check else self.send(values)

    def stop(self, check=True):
        values = {DP_SWITCH: False}
        return self.send_checked(values, DP_SWITCH, False) if check else self.send(values)

    def set_amps(self, a):
        if a not in AMPS:
            return False, f"courant refusé (paliers : {', '.join(map(str, AMPS))} A)"
        return self.send_checked({DP_CUR_SET: a}, DP_CUR_SET, a)

    def rediscover(self):
        """Le chargeur a peut-être changé d'IP (DHCP) : on écoute ses diffusions UDP."""
        try:
            found = tinytuya.find_device(self.id)
        except Exception as e:
            log.debug("recherche : %s", e)
            return
        ip = (found or {}).get("ip")
        if ip and ip != self.ip:
            log.info("chargeur retrouvé à une nouvelle adresse : %s (avant %s)", ip, self.ip)
            self.ip = ip
            self.close()


# ---------------------------------------------------------------------------------------------
# Tarif heures pleines / heures creuses
# ---------------------------------------------------------------------------------------------
def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 19 * l_) // 433
    month = (h + l_ - 7 * m + 90) // 25
    return datetime.date(y, month, (h + l_ - 7 * m + 33 * month + 19) % 32)


def holidays(y):
    """Jours fériés de France métropolitaine (lundi de Pentecôte compris)."""
    e, td = _easter(y), datetime.timedelta
    return {datetime.date(y, m, d) for m, d in ((1, 1), (5, 1), (5, 8), (7, 14), (8, 15), (11, 1), (11, 11), (12, 25))} | {
        e + td(days=1), e + td(days=39), e + td(days=50)}


def _plage(s):
    """'22:00-06:00' → (1320, 360) en minutes depuis minuit."""
    try:
        a, b = s.split("-")
        return tuple(int(x.split(":")[0]) * 60 + int(x.split(":")[1]) for x in (a.strip(), b.strip()))
    except Exception:
        raise ValueError(f"plage d'heures creuses illisible : {s!r} (attendu « HH:MM-HH:MM »)")


class Tarif:
    """Règle HP/HC lue dans la section "heures_creuses" de la configuration :
    plages (toute l'année), saisons (plages propres à certains mois), week_end, jours_feries, fuseau."""

    def __init__(self, cfg):
        hc = cfg.get("heures_creuses") or {}
        self.plages = [_plage(p) for p in hc.get("plages", [])]
        self.saisons = [(set(s["mois"]), [_plage(p) for p in s.get("plages", [])]) for s in hc.get("saisons", [])]
        self.week_end = bool(hc.get("week_end"))
        self.feries = bool(hc.get("jours_feries"))
        self.tz = ZoneInfo(hc.get("fuseau", "Europe/Paris"))
        self._hol = {}
        if not self.plages and not self.saisons and not self.week_end:
            raise ValueError("aucune heure creuse définie dans la configuration (section heures_creuses)")

    def is_hc(self, ts=None):
        dt = datetime.datetime.fromtimestamp(time.time() if ts is None else ts, self.tz)
        if self.week_end and dt.weekday() >= 5:
            return True
        if self.feries:
            if dt.year not in self._hol:
                self._hol[dt.year] = holidays(dt.year)
            if dt.date() in self._hol[dt.year]:
                return True
        plages = next((p for mois, p in self.saisons if dt.month in mois), self.plages)
        m = dt.hour * 60 + dt.minute
        return any((a <= m < b) if a < b else (m >= a or m < b) for a, b in plages)

    def next_change(self, ts=None):
        """Heure du prochain changement HP ↔ HC (recherche minute par minute, 8 jours au plus)."""
        ts = time.time() if ts is None else ts
        now = self.is_hc(ts)
        t = ts - ts % 60 + 60
        for _ in range(8 * 1440):
            if self.is_hc(t) != now:
                return t
            t += 60
        return None

    def label(self, ts):
        if not ts:
            return "—"
        dt = datetime.datetime.fromtimestamp(ts, self.tz)
        return ("lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim.")[dt.weekday()] + dt.strftime(" %d/%m %H:%M")


# ---------------------------------------------------------------------------------------------
# Service : charge uniquement en heures creuses
# ---------------------------------------------------------------------------------------------
class Pilote:
    """État mémorisé (fichier etat.json) :
    hc_only : mode « charge uniquement en heures creuses » actif ;
    paused  : charge suspendue (ou programmée) pour les heures pleines, à relancer au retour des HC."""

    def __init__(self, charger, tarif, state_path, hc_only_default=True):
        self.c, self.tarif, self.path = charger, tarif, state_path
        self.lock = threading.RLock()
        self.state = {"hc_only": bool(hc_only_default), "paused": False}
        try:
            with open(state_path) as f:
                self.state.update(json.load(f))
        except (OSError, ValueError):
            pass
        self.online = False
        self.last_online = None
        self.fails = 0
        self.last_state = None   # dernier état vu (pour repérer l'arrivée d'une voiture)
        self.was_guard = False
        self.hp_try = self.hc_try = self.rearm_try = 0.0
        self.viewed = 0.0        # dernière consultation de la page web
        self.events = collections.deque(maxlen=30)

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.path)

    def _set(self, **kw):
        if any(self.state.get(k) != v for k, v in kw.items()):
            self.state.update(kw)
            self._save()

    def event(self, msg, *args):
        text = msg % args if args else msg
        log.info(text)
        self.events.appendleft((time.time(), text))

    def hp_guard(self):
        return self.state["hc_only"] and not self.tarif.is_hc()

    # --- boucle principale ---
    def step(self):
        """Une lecture + règles automatiques. Retourne le délai avant la suivante."""
        with self.lock:
            live = time.time() - self.viewed < 15
            ok = self.c.poll(wake=live and time.time() - self.c.wake_ts >= POLL_LIVE - 0.5)
            self.fails = 0 if ok else self.fails + 1
            if not ok and self.fails < 2:
                return 3  # échec isolé (Wi-Fi) : nouvel essai rapide avant de conclure « hors ligne »
            if not ok:
                if self.online:
                    self.event("chargeur hors ligne (débranché, ailleurs ou injoignable)")
                self.online = False
                # un chargeur rebranché redémarre en charge immédiate : l'ancien état ne vaut plus rien
                self.c.dps.pop(DP_STATE, None)
                self.c.dps.pop(DP_SWITCH, None)
                self.last_state = None
                if self.fails % 60 == 3:  # au 3e échec puis toutes les ~5 min
                    self.c.rediscover()
                return OFFLINE_RETRY
            if not self.online:
                self.event("chargeur en ligne (%s)", self.c.ip)
            self.online = True
            self.last_online = time.time()
            self.rules()
            d = self.c.dps
            if live:
                return POLL_LIVE
            if self.hp_guard() and d.get(DP_STATE) not in (None, FREE):
                return POLL_GUARD
            return POLL

    def rules(self):
        """Règles appliquées à chaque lecture."""
        d, now = self.c.dps, time.time()
        st, sw = d.get(DP_STATE), d.get(DP_SWITCH)
        prev_state, self.last_state = self.last_state, st
        if st != prev_state:
            self.event("état : %s, marche : %s", STATES.get(st, st), sw)
        guard, was_guard = self.hp_guard(), self.was_guard
        self.was_guard = guard
        if was_guard and not guard:
            self.hc_try = 0.0  # passage en HC : reprise immédiate, sans attendre le délai entre deux tentatives
        if guard:
            # En mode charge immédiate, le chargeur relance seul une charge quand la voiture la demande ou
            # quand on le rebranche au mur, même arrêté : on coupe sans attendre de le voir charger, à chaque
            # arrivée dans un état « voiture branchée » et au passage en HP ; marche inconnue = en marche.
            plugged = st not in (None, FREE)
            arrived = plugged and (st != prev_state or not was_guard)
            if arrived or (sw is not False and plugged and now - self.hp_try >= RETRY) \
                    or (sw is True and now - self.hp_try >= RETRY):
                self.hp_try = now
                ok, msg = self.c.stop(check=False)
                self.event("heures pleines : arrêt %s (%s)", "de la charge" if sw is True else "préventif", msg)
                if ok:
                    self._set(paused=True)
            elif sw is False and st == FREE and not self.state["paused"]:
                self._set(paused=True)  # voiture débranchée en HP : réarmement reporté aux HC
            return
        if self.state["paused"]:
            if sw is True:
                self._set(paused=False)
            elif now - self.hc_try >= RETRY:
                self.hc_try = now
                ok, msg = self.c.start(check=False)
                self.event("heures creuses : reprise de la charge (%s)", msg)
                if ok:
                    self._set(paused=False)
            return
        # chargeur arrêté à la main puis voiture débranchée : on le réarme pour la prochaine charge
        if sw is False and st == FREE and now - self.rearm_try >= RETRY:
            self.rearm_try = now
            ok, msg = self.c.start(check=False)
            self.event("voiture débranchée : chargeur réarmé (%s)", msg)

    # --- ordres de la page web ---
    def command(self, op, value=None):
        with self.lock:
            if op == "start":
                if self.hp_guard():  # charge programmée : la reprise des HC la lancera
                    if self.c.dps.get(DP_SWITCH) is not False:
                        self.c.stop(check=False)
                    self._set(paused=True)
                    msg = "programmée : la charge démarrera aux heures creuses (" + \
                          self.tarif.label(self.tarif.next_change()) + ")"
                    self.event("démarrer : %s", msg)
                    return True, msg
                ok, msg = self.c.start()
                if ok:
                    self._set(paused=False)
            elif op == "stop":
                ok, msg = self.c.stop()
                if ok:
                    self._set(paused=False)  # un arrêt manuel annule la reprise ou la programmation
            elif op == "amps":
                ok, msg = self.c.set_amps(value)
            elif op == "hc_only":
                on = bool(value)
                self._set(hc_only=on)
                ok, msg = True, "mode heures creuses uniquement " + ("activé" if on else "désactivé")
                if not on and self.state["paused"]:  # charge suspendue pour les HP : elle reprend tout de suite
                    self._set(paused=False)
                    ok2, m2 = self.c.start()
                    msg += " ; charge relancée" if ok2 else f" ; relance impossible ({m2})"
                elif on:
                    self.was_guard = False  # application immédiate si on est en HP
            else:
                return False, "ordre inconnu"
            self.event("%s %s : %s", op, "" if value is None else value, msg)
            return ok, msg

    def status(self):
        with self.lock:
            d, now = self.c.dps, time.time()
            fresh = bool(self.c.meas_ts and now - self.c.meas_ts < FRESH)
            v, a = decode_phase(d[DP_PHASE_A]) if d.get(DP_PHASE_A) else (None, None)
            power = d.get(DP_POWER) if (fresh or d.get(DP_STATE) == CHARGING) else 0
            nxt = self.tarif.next_change()
            hc = self.tarif.is_hc()
            return {
                "online": self.online, "last_online": self.last_online, "ip": self.c.ip,
                "state": d.get(DP_STATE) if self.online else None,
                "state_label": STATES.get(d.get(DP_STATE), d.get(DP_STATE)) if self.online else "hors ligne",
                "switch": d.get(DP_SWITCH), "mode": d.get(DP_MODE), "amps": d.get(DP_CUR_SET),
                "power_w": power if self.online else None, "voltage": v, "current_a": a, "fresh": fresh,
                "temp": d.get(DP_TEMP), "firmware": d.get(DP_FW),
                "tariff": "HC" if hc else "HP", "next_change": nxt, "next_change_label": self.tarif.label(nxt),
                "hc_only": self.state["hc_only"], "paused": self.state["paused"],
                "events": [[t, m] for t, m in self.events],
            }


# ---------------------------------------------------------------------------------------------
# Page web et API
# ---------------------------------------------------------------------------------------------
PAGE = """<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Chargeur</title>
<style>
:root{color-scheme:light dark;--bg:#f4f5f7;--card:#fff;--fg:#1d2330;--mut:#6b7280;--hc:#0f8a5f;--hp:#c2410c;--acc:#2563eb}
@media(prefers-color-scheme:dark){:root{--bg:#111418;--card:#1b2027;--fg:#e8eaed;--mut:#9aa3ae}}
*{box-sizing:border-box}body{margin:0;font:16px/1.45 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
main{max-width:480px;margin:0 auto;padding:16px}h1{font-size:20px;margin:4px 0 14px}
.card{background:var(--card);border-radius:14px;padding:14px 16px;margin-bottom:12px;box-shadow:0 1px 3px #0002}
.big{font-size:34px;font-weight:650}.mut{color:var(--mut);font-size:14px}.row{display:flex;gap:8px;flex-wrap:wrap}
.pill{display:inline-block;padding:2px 10px;border-radius:99px;color:#fff;font-weight:600;font-size:14px}
button{flex:1;min-width:70px;padding:12px;border:0;border-radius:10px;font:inherit;font-weight:600;cursor:pointer;
background:var(--bg);color:var(--fg)}button.on{background:var(--acc);color:#fff}button:disabled{opacity:.5}
#go{background:var(--hc);color:#fff}#halt{background:var(--hp);color:#fff}
label{display:flex;align-items:center;gap:10px;font-weight:600}input[type=checkbox]{width:22px;height:22px}
#msg{min-height:1.4em}ul{padding-left:18px;margin:6px 0}li{font-size:13px;color:var(--mut)}
</style></head><body><main>
<h1>Chargeur <span id="tar" class="pill"></span></h1>
<div class="card"><div id="st" class="big">…</div><div id="meas" class="mut"></div></div>
<div class="card row"><button id="go">Démarrer</button><button id="halt">Arrêter</button></div>
<div class="card"><div class="mut">Courant de charge</div><div class="row" id="amps"></div></div>
<div class="card"><label><input type="checkbox" id="hc"> Charger uniquement en heures creuses</label>
<div id="plan" class="mut"></div></div>
<div id="msg" class="mut"></div>
<div class="card"><div class="mut">Journal</div><ul id="ev"></ul></div>
</main><script>
const $=id=>document.getElementById(id), hm=t=>new Date(t*1000).toLocaleTimeString('fr-FR',{hour:'2-digit',minute:'2-digit'});
let busy=false;
[8,10,13,16].forEach(a=>{const b=document.createElement('button');b.textContent=a+' A';b.dataset.a=a;b.onclick=()=>cmd('amps',a);$('amps').append(b)});
async function cmd(op,value){busy=true;$('msg').textContent='Envoi…';document.querySelectorAll('button,input').forEach(e=>e.disabled=true);
 try{const r=await fetch('api/command',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({op,value})});
  const j=await r.json();$('msg').textContent=(j.ok?'✓ ':'✗ ')+j.message}catch(e){$('msg').textContent='✗ '+e}
 busy=false;document.querySelectorAll('button,input').forEach(e=>e.disabled=false);refresh()}
$('go').onclick=()=>cmd('start');$('halt').onclick=()=>cmd('stop');$('hc').onchange=e=>cmd('hc_only',e.target.checked);
async function refresh(){if(busy)return;try{const s=await (await fetch('api/status')).json();
 const t=$('tar');t.textContent=s.tariff==='HC'?'Heures creuses':'Heures pleines';t.style.background=s.tariff==='HC'?'var(--hc)':'var(--hp)';
 $('st').textContent=s.online?(s.state_label+(s.switch===false?' · arrêté':'')):'Hors ligne';
 $('meas').textContent=s.online?[s.power_w!=null?Math.round(s.power_w)+' W':'',s.voltage?s.voltage.toFixed(0)+' V':'',
  s.current_a!=null?s.current_a.toFixed(1)+' A':'',s.temp!=null?s.temp+' °C':'',s.fresh?'':'(mesure en attente)'].filter(Boolean).join(' · ')
  :(s.last_online?'vu pour la dernière fois à '+hm(s.last_online):'jamais vu depuis le démarrage du service');
 document.querySelectorAll('#amps button').forEach(b=>b.classList.toggle('on',+b.dataset.a===s.amps));
 $('hc').checked=s.hc_only;
 $('plan').textContent=(s.hc_only&&s.paused?'Charge en attente : reprise automatique aux heures creuses. ':'')+
  (s.tariff==='HC'?'Heures pleines à partir de ':'Heures creuses à partir de ')+s.next_change_label;
 $('ev').innerHTML='';s.events.slice(0,12).forEach(([ts,m])=>{const li=document.createElement('li');li.textContent=hm(ts)+' '+m;$('ev').append(li)});
}catch(e){$('st').textContent='Service injoignable'}}
refresh();setInterval(refresh,3000);
</script></body></html>"""


def make_handler(pilote, password):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _auth(self):
            if not password:
                return True
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    pw = base64.b64decode(h[6:]).decode().split(":", 1)[1]
                    if hmac.compare_digest(pw.encode(), password.encode()):
                        return True
                except Exception:
                    pass
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="chargeur"')
            self.end_headers()
            return False

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self._auth():
                return
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif path == "/api/status":
                pilote.viewed = time.time()
                self._send(200, pilote.status())
            else:
                self._send(404, {"error": "introuvable"})

        def do_POST(self):
            if not self._auth():
                return
            if self.path.split("?")[0] != "/api/command":
                return self._send(404, {"error": "introuvable"})
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 10000)) or b"{}")
                op, value = body.get("op"), body.get("value")
                if op == "amps" and not isinstance(value, int):
                    raise ValueError
            except Exception:
                return self._send(400, {"ok": False, "message": "requête illisible"})
            ok, msg = pilote.command(op, value)
            self._send(200, {"ok": ok, "message": msg})

    return Handler


def serve(cfg, args):
    logging.basicConfig(level=os.environ.get("VOLDT_LOG", "INFO"), format="%(levelname)s %(message)s", stream=sys.stdout)
    tarif = Tarif(cfg)
    charger = Charger(cfg["id"], cfg["ip"], cfg["key"], cfg["version"])
    state_path = args.etat or os.path.join(os.path.dirname(os.path.abspath(args.config or __file__)), "etat.json")
    pilote = Pilote(charger, tarif, state_path, cfg.get("hc_uniquement", True))
    host, _, port = str(cfg.get("ecoute", "0.0.0.0:8080")).rpartition(":")
    httpd = ThreadingHTTPServer((host or "0.0.0.0", int(port)), make_handler(pilote, cfg.get("mot_de_passe")))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log.info("chargeur %s à %s ; page web sur http://%s:%s/ ; maintenant %s, prochain changement %s ; "
             "mode heures creuses uniquement %s", cfg["id"], cfg["ip"], host or "0.0.0.0", port,
             "HC" if tarif.is_hc() else "HP", tarif.label(tarif.next_change()),
             "actif" if pilote.state["hc_only"] else "inactif")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.is_set():
        stop.wait(pilote.step())
    httpd.shutdown()
    charger.close()
    log.info("arrêt")


# ---------------------------------------------------------------------------------------------
# Ligne de commande
# ---------------------------------------------------------------------------------------------
def load_config(args):
    cfg = {}
    default = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voldt.json")
    path = args.config or default
    if os.path.isfile(path):
        with open(path) as f:
            cfg = json.load(f)
    elif args.config:
        sys.exit(f"Fichier de configuration introuvable : {args.config}")
    for k in ("ip", "id", "key", "version"):
        cfg[k] = getattr(args, k) or os.environ.get(f"VOLDT_{k.upper()}") or cfg.get(k)
    cfg["version"] = float(cfg["version"] or 3.5)
    return cfg


def describe(c):
    d = c.dps
    v, a = decode_phase(d[DP_PHASE_A]) if d.get(DP_PHASE_A) else (None, None)
    st = d.get(DP_STATE)
    lines = [
        f"État        : {STATES.get(st, st)}",
        f"Marche      : {'oui' if d.get(DP_SWITCH) else 'non' if d.get(DP_SWITCH) is False else '?'}",
        f"Mode        : {d.get(DP_MODE)}",
        f"Courant max : {d.get(DP_CUR_SET)} A",
        f"Puissance   : {d.get(DP_POWER)} W" + ("" if c.meas_ts else " (mesure figée, chargeur endormi)"),
    ]
    if v is not None:
        lines.append(f"Phase       : {v:.1f} V, {a:.2f} A")
    lines += [f"Température : {d.get(DP_TEMP)} °C", f"Firmware    : {d.get(DP_FW)}"]
    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description="Pilotage local d'un chargeur Voldt (Tuya).",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("--config", help="fichier de configuration (défaut : voldt.json à côté du script)")
    p.add_argument("--ip", help="adresse IP du chargeur")
    p.add_argument("--id", help="identifiant Tuya du chargeur (device id)")
    p.add_argument("--key", help="clé locale (local_key)")
    p.add_argument("--version", type=float, help="version du protocole local (3.5 par défaut)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="service heures creuses + page web")
    s.add_argument("--etat", help="fichier d'état (défaut : etat.json à côté de la configuration)")
    sub.add_parser("scan", help="trouve le chargeur sur le réseau local")
    s = sub.add_parser("status", help="état du chargeur")
    s.add_argument("--json", action="store_true", help="points de données bruts")
    s = sub.add_parser("watch", help="mesures en direct")
    s.add_argument("--every", type=float, default=3, help="secondes entre deux mesures (défaut 3)")
    sub.add_parser("start", help="démarre la charge")
    sub.add_parser("stop", help="arrête la charge")
    s = sub.add_parser("amps", help="règle le courant")
    s.add_argument("value", type=int, choices=AMPS)
    sub.add_parser("tarif", help="vérifie la configuration des heures creuses")
    args = p.parse_args()
    cfg = load_config(args)

    if args.cmd == "tarif":
        t = Tarif(cfg)
        now = time.time()
        print(f"Maintenant : {'heures creuses' if t.is_hc(now) else 'heures pleines'} ({t.label(now)})")
        for _ in range(8):
            now = t.next_change(now)
            if not now:
                break
            print(f"  {t.label(now)} → {'HC' if t.is_hc(now) else 'HP'}")
        return 0

    if args.cmd == "scan":
        print("Écoute des diffusions des appareils Tuya (jusqu'à ~20 s)…")
        found = tinytuya.find_device(dev_id=cfg.get("id"), address=cfg.get("ip"))
        if not found or not found.get("id"):
            sys.exit("Aucun appareil trouvé (même réseau local ? diffusions UDP 6666/6667/7000 bloquées ?)")
        print(f"ip      : {found.get('ip')}\nid      : {found.get('id')}\nversion : {found.get('version')}")
        if found.get("productKey"):
            print(f"produit : {found['productKey']}")
        return 0

    if not cfg["ip"]:
        sys.exit("Adresse IP du chargeur manquante (voldt.json, --ip ou VOLDT_IP)")
    if not cfg["key"]:
        sys.exit("Clé locale manquante (voldt.json, --key ou VOLDT_KEY) : voir get_key.py")
    if not cfg["id"]:
        found = tinytuya.find_device(address=cfg["ip"])
        if not found or not found.get("id"):
            sys.exit("Identifiant du chargeur introuvable : le donner dans voldt.json (voir « scan »)")
        cfg["id"] = found["id"]

    if args.cmd == "serve":
        return serve(cfg, args)

    c = Charger(cfg["id"], cfg["ip"], cfg["key"], cfg["version"])
    try:
        if args.cmd == "status":
            if not c.poll(wake=True):
                sys.exit("Chargeur injoignable (IP, clé ou version incorrecte, ou autre connexion locale ouverte)")
            print(json.dumps(c.dps, indent=2, ensure_ascii=False) if args.json else describe(c))
            return 0
        if args.cmd == "watch":
            energy, prev = 0.0, None
            print("heure     état                         V       A       W      Wh   (Ctrl+C pour quitter)")
            while True:
                t0 = time.time()
                if not c.poll(wake=True):
                    print(f"{time.strftime('%H:%M:%S')}  injoignable", flush=True)
                    prev = None
                else:
                    d = c.dps
                    fresh = c.meas_ts is not None and t0 - c.meas_ts < 30
                    w = float(d.get(DP_POWER) or 0) if fresh or d.get(DP_STATE) == CHARGING else 0.0
                    if prev and t0 - prev[0] < 120:  # méthode des trapèzes (le compteur kWh du chargeur reste à 0)
                        energy += (prev[1] + w) / 2 * (t0 - prev[0]) / 3600
                    prev = (t0, w)
                    v, a = decode_phase(d[DP_PHASE_A]) if d.get(DP_PHASE_A) else (None, None)
                    st = STATES.get(d.get(DP_STATE), d.get(DP_STATE))
                    print(f"{time.strftime('%H:%M:%S')}  {str(st):26} {v or 0:6.1f}  {a or 0:6.2f} {w:7.0f}  {energy:6.1f}"
                          + ("" if fresh else "  (figée)"), flush=True)
                time.sleep(max(0.0, args.every - (time.time() - t0)))
        if args.cmd == "start":
            ok, msg = c.start()
        elif args.cmd == "stop":
            ok, msg = c.stop()
        else:
            ok, msg = c.set_amps(args.value)
        print(msg)
        return 0 if ok else 1
    except KeyboardInterrupt:
        return 0
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(main())
