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
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import signal
import socket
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
                m = self.dev.receive()  # None = plus rien pendant `timeout` s
                if not isinstance(m, dict) or "Error" in m or "Err" in m:
                    break
                if isinstance(m.get("dps"), dict):
                    self._absorb(m["dps"])  # sinon message sans mesure (acquittement…) : on continue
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
                return False, f"refusé par le chargeur : {r.get('Error') or r.get('Err')}"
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
    """'22:00-06:00' → (1320, 360) en minutes depuis minuit. Fin à 24:00 admise ; début = fin refusé."""
    try:
        a, b = (x.strip().split(":") for x in s.split("-"))
        (ha, ma), (hb, mb) = map(int, a), map(int, b)
        if not (0 <= ha <= 23 and 0 <= ma <= 59 and (0 <= hb <= 23 and 0 <= mb <= 59 or (hb, mb) == (24, 0))):
            raise ValueError
        a, b = ha * 60 + ma, hb * 60 + mb
    except Exception:
        raise ValueError(f"plage d'heures creuses illisible : {s!r} (attendu « HH:MM-HH:MM », ex. « 22:00-06:00 »)")
    if a == b or (a, b) == (0, 1440):
        raise ValueError(f"plage d'heures creuses {s!r} : journée entière ou vide, utiliser week_end / jours_feries "
                         "ou retirer la plage")
    return a, b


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
    hc_only     : mode « charge uniquement en heures creuses » actif ;
    paused      : charge suspendue (ou programmée) pour les heures pleines, à relancer au retour des HC ;
    manual_stop : arrêt demandé à la main : pas de reprise automatique avant que la voiture soit débranchée ;
    ip          : dernière adresse où le chargeur a été retrouvé (si elle a changé depuis la configuration)."""

    def __init__(self, charger, tarif, state_path, hc_only_default=True):
        self.c, self.tarif, self.path = charger, tarif, state_path
        self.lock = threading.RLock()
        self.state = {"hc_only": bool(hc_only_default), "paused": False, "manual_stop": False}
        try:
            with open(state_path) as f:
                self.state.update(json.load(f))
        except (OSError, ValueError):
            pass
        self.ip_config = charger.ip
        if self.state.get("ip") and self.state.get("ip_config") == charger.ip:
            charger.ip = self.state["ip"]  # adresse retrouvée par diffusion lors d'un précédent fonctionnement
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
        delay, search = self._step()
        if search:  # recherche par diffusion (jusqu'à ~20 s) hors du verrou : la page web reste utilisable
            self.c.rediscover()
            if self.c.ip != self.ip_config:
                with self.lock:
                    self._set(ip=self.c.ip, ip_config=self.ip_config)
        return delay

    def _step(self):
        with self.lock:
            live = time.time() - self.viewed < 15
            ok = self.c.poll(wake=live and time.time() - self.c.wake_ts >= POLL_LIVE - 0.5)
            self.fails = 0 if ok else self.fails + 1
            if not ok and self.fails < 2:
                return 3, False  # échec isolé (Wi-Fi) : nouvel essai rapide avant de conclure « hors ligne »
            if not ok:
                if self.online:
                    self.event("chargeur hors ligne (débranché, ailleurs ou injoignable)")
                self.online = False
                # un chargeur rebranché redémarre en charge immédiate : l'ancien état ne vaut plus rien
                self.c.dps.pop(DP_STATE, None)
                self.c.dps.pop(DP_SWITCH, None)
                self.last_state = None
                return OFFLINE_RETRY, self.fails % 60 == 3  # recherche au 3e échec puis toutes les ~5 min
            if not self.online:
                self.event("chargeur en ligne (%s)", self.c.ip)
            self.online = True
            self.last_online = time.time()
            self.rules()
            d = self.c.dps
            if live:
                return POLL_LIVE, False
            if self.hp_guard() and d.get(DP_STATE) not in (None, FREE):
                return POLL_GUARD, False
            return POLL, False

    def rules(self):
        """Règles appliquées à chaque lecture."""
        d, now = self.c.dps, time.time()
        st, sw = d.get(DP_STATE), d.get(DP_SWITCH)
        prev_state, self.last_state = self.last_state, st
        if st != prev_state:
            self.event("état : %s, marche : %s", STATES.get(st, st), sw)
        if st == FREE and self.state["manual_stop"]:
            self._set(manual_stop=False)  # voiture débranchée : l'arrêt manuel ne vaut que pour cette charge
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
                if ok and not self.state["manual_stop"]:  # après un arrêt manuel : coupure sans reprise prévue
                    self._set(paused=True)
            elif sw is False and st == FREE and not self.state["paused"]:
                self._set(paused=True)  # voiture débranchée en HP : réarmement reporté aux HC
            return
        if self.state["paused"]:
            # l'attente n'est levée qu'une fois la marche relue : le chargeur acquitte aussi ce qu'il ignore
            if sw is True:
                self._set(paused=False)
            elif now - self.hc_try >= RETRY:
                self.hc_try = now
                ok, msg = self.c.start(check=False)
                self.event("%s : reprise de la charge (%s)", "heures creuses" if self.state["hc_only"] else "mode désactivé", msg)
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
                    self._set(paused=True, manual_stop=False)
                    msg = "programmée : la charge démarrera aux heures creuses (" + \
                          self.tarif.label(self.tarif.next_change()) + ")"
                    self.event("démarrer : %s", msg)
                    return True, msg
                ok, msg = self.c.start()
                self._set(manual_stop=False)
                if ok:
                    self._set(paused=False)
            elif op == "stop":
                ok, msg = self.c.stop()
                # un arrêt manuel annule la reprise ou la programmation, jusqu'au débranchement de la voiture
                self._set(paused=False, manual_stop=True)
            elif op == "amps":
                ok, msg = self.c.set_amps(value)
            elif op == "hc_only":
                if not isinstance(value, bool):
                    return False, "valeur attendue : true ou false"
                on = value
                self._set(hc_only=on)
                ok, msg = True, "mode heures creuses uniquement " + ("activé" if on else "désactivé")
                if not on and self.state["paused"]:  # charge suspendue pour les HP : elle reprend tout de suite
                    ok2, m2 = self.c.start()
                    if ok2:
                        self._set(paused=False)
                    msg += " ; charge relancée" if ok2 else f" ; relance pas encore confirmée, nouvel essai automatique ({m2})"
                elif on:
                    self.was_guard = False  # application immédiate si on est en HP
            else:
                return False, "ordre inconnu"
            self.event("%s %s : %s", op, "" if value is None else value, msg)
            return ok, msg

    def status(self):
        # sans le verrou : la page reste fluide pendant un ordre ou une lecture lente (simples lectures de valeurs)
        d, now, tarif = dict(self.c.dps), time.time(), self.tarif
        fresh = bool(self.c.meas_ts and now - self.c.meas_ts < FRESH)
        v, a = decode_phase(d[DP_PHASE_A]) if d.get(DP_PHASE_A) else (None, None)
        power = d.get(DP_POWER) if (fresh or d.get(DP_STATE) == CHARGING) else 0
        nxt = tarif.next_change()
        return {
            "online": self.online, "last_online": self.last_online, "ip": self.c.ip,
            "state": d.get(DP_STATE) if self.online else None,
            "state_label": STATES.get(d.get(DP_STATE), d.get(DP_STATE)) if self.online else "hors ligne",
            "switch": d.get(DP_SWITCH), "mode": d.get(DP_MODE), "amps": d.get(DP_CUR_SET),
            "power_w": power if self.online else None, "voltage": v, "current_a": a, "fresh": fresh,
            "temp": d.get(DP_TEMP), "firmware": d.get(DP_FW),
            "tariff": "HC" if tarif.is_hc() else "HP", "next_change": nxt, "next_change_label": tarif.label(nxt),
            "hc_only": self.state["hc_only"], "paused": self.state["paused"], "manual_stop": self.state["manual_stop"],
            "events": [[t, m] for t, m in list(self.events)],
        }

    def set_charger(self, ip, dev_id, key, version):
        """Nouveaux paramètres d'accès au chargeur (réglages de la page web), appliqués tout de suite."""
        with self.lock:
            self.c.close()
            self.c.ip, self.c.id, self.c.key, self.c.version = ip, dev_id, key, float(version)
            self.ip_config = ip
            self.fails = 0
            self.state.pop("ip", None)
            self.state.pop("ip_config", None)
            self._save()


# ---------------------------------------------------------------------------------------------
# Réglages modifiables depuis la page web
# ---------------------------------------------------------------------------------------------
VERSIONS = (3.1, 3.2, 3.3, 3.4, 3.5)
PBKDF2_ROUNDS = 100_000


def hash_password(pw):
    salt = os.urandom(16)
    return f"pbkdf2${salt.hex()}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt, PBKDF2_ROUNDS).hex()}"


class Settings:
    """Configuration du fichier voldt.json + réglages faits depuis la page web (fichier reglages.json, à côté
    de l'état). Les réglages de la page l'emportent ; « Revenir au fichier de configuration » les efface."""

    def __init__(self, file_cfg, path):
        self.file_cfg, self.path = file_cfg, path
        self.over = {}
        try:
            with open(path) as f:
                self.over = json.load(f)
        except (OSError, ValueError):
            pass
        self._auth_ok = None  # dernier en-tête Authorization accepté (évite de recalculer le hachage à chaque requête)

    def cfg(self):
        return {**self.file_cfg, **self.over}

    def save(self):
        self._auth_ok = None
        if not self.over:
            try:
                os.remove(self.path)
            except FileNotFoundError:
                pass
            return
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # contient la clé et le mot de passe
        with os.fdopen(fd, "w") as f:
            json.dump(self.over, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    def password_set(self):
        return bool(self.cfg().get("mot_de_passe"))

    def check_auth(self, header):
        ref = self.cfg().get("mot_de_passe") or ""
        if not ref:
            return True
        if header and header == self._auth_ok:
            return True
        if not header or not header.startswith("Basic "):
            return False
        try:
            pw = base64.b64decode(header[6:]).decode().split(":", 1)[1]
        except Exception:
            return False
        if ref.startswith("pbkdf2$"):
            _, salt, h = ref.split("$")
            ok = hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS).hex(), h)
        else:
            ok = hmac.compare_digest(pw.encode(), ref.encode())
        if ok:
            self._auth_ok = header
        return ok

    def public(self, tarif):
        """Réglages renvoyés à la page : jamais la clé ni le mot de passe."""
        c = self.cfg()
        hc = c.get("heures_creuses") or {}
        changes, t = [], time.time()
        for _ in range(6):
            t = tarif.next_change(t)
            if not t:
                break
            changes.append([t, tarif.label(t), "HC" if tarif.is_hc(t) else "HP"])
        return {
            "ip": c.get("ip"), "id": c.get("id"), "version": float(c.get("version") or 3.5),
            "key_set": bool(c.get("key")), "password_set": self.password_set(),
            "heures_creuses": {"plages": hc.get("plages", []), "saisons": hc.get("saisons", []),
                               "week_end": bool(hc.get("week_end")), "jours_feries": bool(hc.get("jours_feries")),
                               "fuseau": hc.get("fuseau", "Europe/Paris")},
            "from_web": sorted(self.over), "changes": changes,
        }


def check_hc(hc):
    """Valide une section heures_creuses venue de la page web. Retourne la version nettoyée."""
    if not isinstance(hc, dict):
        raise ValueError("heures creuses : format inattendu")
    strs = lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v)
    plages = hc.get("plages", [])
    if not strs(plages):
        raise ValueError("plages : liste de « HH:MM-HH:MM » attendue")
    saisons = []
    for s in hc.get("saisons", []) or []:
        mois = s.get("mois") if isinstance(s, dict) else None
        if not (isinstance(mois, list) and mois and all(isinstance(m, int) and 1 <= m <= 12 for m in mois)):
            raise ValueError("saison : choisir au moins un mois")
        if not strs(s.get("plages", [])):
            raise ValueError("saison : plages illisibles")
        saisons.append({"mois": sorted(set(mois)), "plages": s.get("plages", [])})
    fuseau = hc.get("fuseau") or "Europe/Paris"
    try:
        ZoneInfo(str(fuseau))
    except Exception:
        raise ValueError(f"fuseau horaire inconnu : {fuseau}")
    clean = {"plages": plages, "saisons": saisons, "week_end": hc.get("week_end") is True,
             "jours_feries": hc.get("jours_feries") is True, "fuseau": str(fuseau)}
    Tarif({"heures_creuses": clean})  # lève ValueError si une plage est illisible ou s'il n'y a aucune HC
    return clean


def update_settings(settings, pilote, body):
    """Applique les réglages envoyés par la page. Retourne (ok, message)."""
    if not isinstance(body, dict):
        return False, "requête illisible"
    new = dict(settings.over)
    cur = settings.cfg()
    try:
        if "heures_creuses" in body:
            new["heures_creuses"] = check_hc(body["heures_creuses"])
        if "ip" in body:
            try:
                new["ip"] = str(ipaddress.ip_address(str(body["ip"]).strip()))
            except ValueError:
                raise ValueError("adresse IP du chargeur invalide")
        if "id" in body:
            dev_id = str(body["id"]).strip()
            if not (dev_id.isalnum() and 6 <= len(dev_id) <= 64):
                raise ValueError("identifiant du chargeur invalide (lettres et chiffres)")
            new["id"] = dev_id
        if body.get("key"):  # vide = clé inchangée
            key = str(body["key"])
            if not (1 <= len(key) <= 64) or any(ch.isspace() for ch in key):
                raise ValueError("clé locale invalide")
            new["key"] = key
        if "version" in body:
            if body["version"] not in VERSIONS:
                raise ValueError("version du protocole : 3.1 à 3.5")
            new["version"] = float(body["version"])
        if "mot_de_passe" in body:
            pw = body["mot_de_passe"]
            if pw in (None, ""):
                new["mot_de_passe"] = ""  # supprime aussi un mot de passe du fichier de configuration
            elif isinstance(pw, str) and 4 <= len(pw) <= 128:
                new["mot_de_passe"] = hash_password(pw)
            else:
                raise ValueError("mot de passe : 4 caractères au moins")
    except ValueError as e:
        return False, str(e)
    merged = {**settings.file_cfg, **new}
    if not merged.get("ip") or not merged.get("id") or not merged.get("key"):
        return False, "IP, identifiant et clé du chargeur sont nécessaires"
    settings.over = new
    settings.save()
    apply_settings(settings, pilote, cur)
    return True, "réglages enregistrés"


def apply_settings(settings, pilote, before):
    c = settings.cfg()
    pilote.tarif = Tarif(c)
    pilote.was_guard = False  # passage HP/HC éventuel : règles réappliquées tout de suite
    if any(c.get(k) != before.get(k) for k in ("ip", "id", "key", "version")):
        pilote.set_charger(c["ip"], c["id"], c["key"], c.get("version") or 3.5)
        pilote.event("accès au chargeur modifié (%s)", c["ip"])
    if (c.get("heures_creuses") or {}) != (before.get("heures_creuses") or {}):
        pilote.event("heures creuses modifiées")


# ---------------------------------------------------------------------------------------------
# Page web et API
# ---------------------------------------------------------------------------------------------
PAGE = r"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Chargeur</title>
<style>
:root{color-scheme:light dark;--bg:#f4f5f7;--card:#fff;--fg:#1d2330;--mut:#6b7280;--line:#e3e6ea;--hc:#0f8a5f;--hp:#c2410c;--acc:#2563eb}
@media(prefers-color-scheme:dark){:root{--bg:#111418;--card:#1b2027;--fg:#e8eaed;--mut:#9aa3ae;--line:#2c333c}}
*{box-sizing:border-box}body{margin:0;font:16px/1.45 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
main{max-width:480px;margin:0 auto;padding:16px}h1{font-size:20px;margin:4px 0 14px}
h3{font-size:15px;margin:18px 0 8px;padding-top:12px;border-top:1px solid var(--line)}h3:first-of-type{border:0;padding-top:0}
.card{background:var(--card);border-radius:14px;padding:14px 16px;margin-bottom:12px;box-shadow:0 1px 3px #0002}
.big{font-size:34px;font-weight:650}.mut{color:var(--mut);font-size:14px}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.pill{display:inline-block;padding:2px 10px;border-radius:99px;color:#fff;font-weight:600;font-size:14px}
button{flex:1;min-width:70px;padding:12px;border:0;border-radius:10px;font:inherit;font-weight:600;cursor:pointer;
background:var(--bg);color:var(--fg)}button.on{background:var(--acc);color:#fff}button:disabled{opacity:.5}
button.sm{flex:0 0 auto;min-width:0;padding:6px 12px;font-size:14px}button.x{flex:0 0 auto;min-width:0;padding:6px 10px;color:var(--hp)}
#go,#save{background:var(--hc);color:#fff}#halt{background:var(--hp);color:#fff}
label{display:flex;align-items:center;gap:10px;font-weight:600;margin:6px 0}input[type=checkbox]{width:22px;height:22px;flex:0 0 auto}
input:not([type=checkbox]),select{font:inherit;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--fg);min-width:0}
.fld{display:flex;flex-direction:column;gap:4px;margin:8px 0}.fld input,.fld select{width:100%}
input[type=time]{width:7.2em}.plage{margin:6px 0}
.season{border:1px solid var(--line);border-radius:10px;padding:8px 10px;margin:8px 0}
.months{display:grid;grid-template-columns:repeat(6,1fr);gap:4px;margin:4px 0 6px}
.months button{min-width:0;padding:6px 0;font-size:13px}
summary{font-weight:650;cursor:pointer}details[open] summary{margin-bottom:6px}
#msg,#cfgmsg{min-height:1.4em}ul{padding-left:18px;margin:6px 0}li{font-size:13px;color:var(--mut)}
</style></head><body><main>
<h1>Chargeur <span id="tar" class="pill"></span></h1>
<div class="card"><div id="st" class="big">…</div><div id="meas" class="mut"></div></div>
<div class="card row"><button id="go" class="ctl">Démarrer</button><button id="halt" class="ctl">Arrêter</button></div>
<div class="card"><div class="mut">Courant de charge</div><div class="row" id="amps"></div></div>
<div class="card"><label><input type="checkbox" id="hc" class="ctl"> Charger uniquement en heures creuses</label>
<div id="plan" class="mut"></div></div>
<div id="msg" class="mut"></div>

<details class="card" id="cfg"><summary>Réglages</summary>
<h3>Heures creuses</h3>
<div class="mut">Plages (toute l'année, ou mois sans saison particulière)</div>
<div id="pl-main"></div><button class="sm" id="add-main">+ plage</button>
<label><input type="checkbox" id="we"> Week-ends en heures creuses</label>
<label><input type="checkbox" id="jf"> Jours fériés en heures creuses</label>
<div class="mut" style="margin-top:10px">Saisons : plages propres à certains mois</div>
<div id="seasons"></div><button class="sm" id="add-season">+ saison</button>
<div class="fld"><span class="mut">Fuseau horaire</span><input id="tz" autocapitalize="off"></div>
<div class="mut">Prochains changements (selon les réglages enregistrés) :</div><ul id="changes"></ul>
<h3>Chargeur</h3>
<div class="fld"><span class="mut">Adresse IP</span><div class="row"><input id="ip" inputmode="decimal" style="flex:1">
<button class="sm" id="scan">Chercher</button></div></div>
<div class="fld"><span class="mut">Identifiant (device id)</span><input id="devid" autocapitalize="off" autocomplete="off"></div>
<div class="fld"><span class="mut">Clé locale</span><input id="key" type="password" autocomplete="new-password" placeholder="inchangée"></div>
<div class="fld"><span class="mut">Version du protocole</span><select id="ver"><option>3.5</option><option>3.4</option><option>3.3</option><option>3.2</option><option>3.1</option></select></div>
<h3>Mot de passe de cette page</h3>
<div id="pwstate" class="mut"></div>
<div class="fld"><input id="pw" type="password" autocomplete="new-password" placeholder="nouveau mot de passe (inchangé si vide)"></div>
<label><input type="checkbox" id="pwdel"> Supprimer le mot de passe</label>
<div class="row" style="margin-top:14px"><button id="save">Enregistrer</button></div>
<div id="cfgmsg" class="mut"></div>
<div class="row"><button class="sm" id="reset">Revenir au fichier de configuration</button></div>
</details>

<div class="card"><div class="mut">Journal</div><ul id="ev"></ul></div>
</main><script>
const $=id=>document.getElementById(id), hm=t=>new Date(t*1000).toLocaleTimeString('fr-FR',{hour:'2-digit',minute:'2-digit'});
const el=(tag,props={},...kids)=>{const e=Object.assign(document.createElement(tag),props);e.append(...kids);return e};
let busy=false;
async function post(url,body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});
 try{return await r.json()}catch(e){return {ok:false,message:'erreur '+r.status}}}
[8,10,13,16].forEach(a=>$('amps').append(el('button',{textContent:a+' A',className:'ctl',onclick:()=>cmd('amps',a)},)));
document.querySelectorAll('#amps button').forEach((b,i)=>b.dataset.a=[8,10,13,16][i]);
async function cmd(op,value){busy=true;$('msg').textContent='Envoi…';const c=document.querySelectorAll('.ctl');c.forEach(e=>e.disabled=true);
 try{const j=await post('api/command',{op,value});$('msg').textContent=(j.ok?'✓ ':'✗ ')+j.message}catch(e){$('msg').textContent='✗ '+e}
 busy=false;c.forEach(e=>e.disabled=false);refresh()}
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
  (s.manual_stop?'Arrêtée à la main : pas de reprise automatique avant de débrancher la voiture. ':'')+
  (s.tariff==='HC'?'Heures pleines à partir de ':'Heures creuses à partir de ')+s.next_change_label;
 $('ev').replaceChildren(...s.events.slice(0,12).map(([ts,m])=>el('li',{textContent:hm(ts)+' '+m})));
}catch(e){$('st').textContent='Service injoignable'}}

// ---- réglages ----
const MOIS=['jan','fév','mar','avr','mai','juin','juil','aoû','sep','oct','nov','déc'];
function plageRow(p){const [a,b]=(p||'22:00-06:00').split('-');
 const r=el('div',{className:'row plage'},el('input',{type:'time',value:a,step:60}),el('span',{textContent:'→'}),
  el('input',{type:'time',value:b,step:60}),el('button',{className:'x',textContent:'✕',title:'retirer',onclick:()=>r.remove()}));return r}
function readPlages(box){return [...box.querySelectorAll('.plage')].map(r=>{const i=r.querySelectorAll('input');return i[0].value+'-'+i[1].value})}
function seasonBox(s){s=s||{mois:[],plages:[]};const box=el('div',{className:'plages'});
 (s.plages.length?s.plages:['']).forEach(p=>box.append(plageRow(p||undefined)));
 const months=el('div',{className:'months'},...MOIS.map((m,i)=>{const b=el('button',{textContent:m,className:s.mois.includes(i+1)?'on':''});
  b.dataset.m=i+1;b.onclick=()=>b.classList.toggle('on');return b}));
 const d=el('div',{className:'season'},el('div',{className:'row'},el('span',{className:'mut',textContent:'Mois de la saison',style:'flex:1'}),
  el('button',{className:'x',textContent:'✕ saison',onclick:()=>d.remove()})),months,box,
  el('button',{className:'sm',textContent:'+ plage',onclick:()=>box.append(plageRow())}));return d}
function fill(c){const h=c.heures_creuses;$('pl-main').replaceChildren(...h.plages.map(plageRow));
 $('we').checked=h.week_end;$('jf').checked=h.jours_feries;$('tz').value=h.fuseau;
 $('seasons').replaceChildren(...h.saisons.map(seasonBox));
 $('changes').replaceChildren(...c.changes.map(([t,l,k])=>el('li',{textContent:l+' → '+(k==='HC'?'heures creuses':'heures pleines')})));
 $('ip').value=c.ip||'';$('devid').value=c.id||'';$('key').value='';$('key').placeholder=c.key_set?'inchangée':'à renseigner';
 $('ver').value=String(c.version.toFixed(1));$('pw').value='';$('pwdel').checked=false;
 $('pwstate').textContent=c.password_set?'Un mot de passe protège cette page.':'Aucun mot de passe : toute personne sur le réseau local peut piloter le chargeur.';
 $('reset').parentNode.style.display=c.from_web.length?'':'none'}
async function loadCfg(){try{fill(await (await fetch('api/settings')).json())}catch(e){$('cfgmsg').textContent='✗ '+e}}
$('cfg').addEventListener('toggle',()=>{if($('cfg').open){$('cfgmsg').textContent='';loadCfg()}});
$('add-main').onclick=()=>$('pl-main').append(plageRow());
$('add-season').onclick=()=>$('seasons').append(seasonBox());
$('save').onclick=async()=>{const body={heures_creuses:{plages:readPlages($('pl-main')),week_end:$('we').checked,jours_feries:$('jf').checked,
  fuseau:$('tz').value.trim(),saisons:[...$('seasons').querySelectorAll('.season')].map(d=>({
   mois:[...d.querySelectorAll('.months .on')].map(b=>+b.dataset.m),plages:readPlages(d)}))},
  ip:$('ip').value.trim(),id:$('devid').value.trim(),version:+$('ver').value};
 if($('key').value)body.key=$('key').value;
 if($('pwdel').checked)body.mot_de_passe='';else if($('pw').value)body.mot_de_passe=$('pw').value;
 $('cfgmsg').textContent='Enregistrement…';const j=await post('api/settings',body);
 $('cfgmsg').textContent=(j.ok?'✓ ':'✗ ')+j.message;if(j.ok){fill(j.settings);refresh()}};
$('reset').onclick=async()=>{if(!confirm('Effacer les réglages faits ici et revenir au fichier de configuration ?'))return;
 const j=await post('api/settings/reset');$('cfgmsg').textContent=(j.ok?'✓ ':'✗ ')+j.message;if(j.ok){fill(j.settings);refresh()}};
$('scan').onclick=async()=>{$('scan').disabled=true;$('cfgmsg').textContent='Recherche du chargeur sur le réseau (jusqu’à 20 s)…';
 const j=await post('api/scan',{id:$('devid').value.trim()});$('scan').disabled=false;
 if(j.ok){$('ip').value=j.ip;if(j.id&&!$('devid').value)$('devid').value=j.id;if(j.version)$('ver').value=String(Number(j.version).toFixed(1))}
 $('cfgmsg').textContent=(j.ok?'✓ trouvé à '+j.ip+' (cliquer sur Enregistrer pour garder cette adresse)':'✗ '+j.message)};
if(location.hash==='#reglages')$('cfg').open=true;
refresh();setInterval(refresh,3000);
</script></body></html>"""


def make_handler(pilote, settings):
    class Handler(BaseHTTPRequestHandler):
        timeout = 15  # un client muet ne bloque pas un fil d'exécution indéfiniment

        def log_message(self, *a):
            pass

        def _auth(self):
            if settings.check_auth(self.headers.get("Authorization")):
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="chargeur"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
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
            elif path == "/api/settings":
                self._send(200, settings.public(pilote.tarif))
            else:
                self._send(404, {"error": "introuvable"})

        def _read_json(self):
            """Corps JSON d'un POST, ou None après avoir répondu par une erreur.
            Contre les requêtes envoyées par une autre page du navigateur (CSRF) : JSON exigé (un formulaire ne peut
            pas l'envoyer sans autorisation CORS, jamais accordée ici) et, si l'en-tête est présent, origine = ce serveur."""
            if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                self._send(415, {"ok": False, "message": "Content-Type: application/json attendu"})
                return None
            origin = self.headers.get("Origin")
            if origin and origin.split("://", 1)[-1] != self.headers.get("Host"):
                self._send(403, {"ok": False, "message": "origine refusée"})
                return None
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 <= n <= 20000:
                    raise ValueError
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
                return body
            except Exception:
                self._send(400, {"ok": False, "message": "requête illisible"})
                return None

        def do_POST(self):
            if not self._auth():
                return
            path = self.path.split("?")[0]
            if path not in ("/api/command", "/api/settings", "/api/settings/reset", "/api/scan"):
                return self._send(404, {"ok": False, "message": "introuvable"})
            body = self._read_json()
            if body is None:
                return
            if path == "/api/command":
                op, value = body.get("op"), body.get("value")
                if op == "amps" and (not isinstance(value, int) or isinstance(value, bool)):
                    return self._send(400, {"ok": False, "message": "courant : nombre entier attendu"})
                ok, msg = pilote.command(op, value)
                return self._send(200, {"ok": ok, "message": msg})
            if path == "/api/scan":
                dev_id = str(body.get("id") or "").strip() or None
                try:
                    found = tinytuya.find_device(dev_id=dev_id)
                except Exception as e:
                    found = {}
                    log.debug("recherche : %s", e)
                if not found or not found.get("ip"):
                    return self._send(200, {"ok": False, "message": "aucun chargeur trouvé (branché au mur ? même réseau ?)"})
                return self._send(200, {"ok": True, "ip": found["ip"], "id": found.get("id"), "version": found.get("version")})
            with pilote.lock:
                before = settings.cfg()
                if path == "/api/settings/reset":
                    settings.over = {}
                    settings.save()
                    try:
                        apply_settings(settings, pilote, before)
                        ok, msg = True, "réglages du fichier de configuration rétablis"
                    except ValueError as e:
                        ok, msg = False, f"fichier de configuration invalide : {e}"
                else:
                    ok, msg = update_settings(settings, pilote, body)
            self._send(200, {"ok": ok, "message": msg, "settings": settings.public(pilote.tarif)})

    return Handler


def serve(cfg, args):
    logging.basicConfig(level=os.environ.get("VOLDT_LOG", "INFO"), format="%(levelname)s %(message)s", stream=sys.stdout)
    state_dir = os.path.dirname(os.path.abspath(args.etat)) if args.etat else \
        os.path.dirname(os.path.abspath(args.config or __file__))
    state_path = args.etat or os.path.join(state_dir, "etat.json")
    settings = Settings(cfg, os.path.join(state_dir, "reglages.json"))
    try:
        cfg = settings.cfg()
        tarif = Tarif(cfg)
    except ValueError as e:
        sys.exit(f"Configuration invalide : {e}")
    if settings.over:
        log.info("réglages faits depuis la page web : %s (fichier %s)", ", ".join(sorted(settings.over)), settings.path)
    charger = Charger(cfg["id"], cfg["ip"], cfg["key"], cfg["version"])
    pilote = Pilote(charger, tarif, state_path, cfg.get("hc_uniquement", True))
    ecoute = str(cfg.get("ecoute") or "0.0.0.0:8080")
    host, _, port = ecoute.rpartition(":")
    host = host.strip("[]") or "0.0.0.0"
    try:
        port = int(port)
    except ValueError:
        sys.exit(f"« ecoute » illisible : {ecoute!r} (exemples : « 0.0.0.0:8080 », « [::]:8080 »)")

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        daemon_threads = True  # l'arrêt du service n'attend pas les requêtes en cours

    httpd = Server((host, port), make_handler(pilote, settings))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log.info("chargeur %s à %s ; page web sur http://%s:%s/ ; maintenant %s, prochain changement %s ; "
             "mode heures creuses uniquement %s", cfg["id"], charger.ip, f"[{host}]" if ":" in host else host, port,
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
