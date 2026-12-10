#!/usr/bin/env python3
"""Récupère la clé locale (local_key) du chargeur, une seule fois, via le compte Tuya Smart / Smart Life.

Prérequis : le chargeur est appairé dans l'appli « Tuya Smart » ou « Smart Life » (pas l'appli Voldt).
Usage     : python get_key.py <code_utilisateur>
            (code utilisateur : appli > Moi/Profil > Paramètres ⚙ > Compte et sécurité > Code utilisateur)

Un QR code s'affiche dans le terminal (et en image dans tuya-qr.png) : le scanner avec l'appli
(Moi/Profil > icône de scan en haut à droite) et valider. Le script écrit devices.json (droits 600)
et affiche, pour chaque appareil, les lignes à recopier dans voldt.json.
Méthode : service de partage Tuya, la même que l'intégration Tuya officielle de Home Assistant.
"""
import json
import os
import sys
import time

try:
    import qrcode
    from tuya_sharing import LoginControl, Manager
except ImportError:
    sys.exit("Modules manquants : pip install -r requirements.txt")

CLIENT_ID = "HA_3y9q4ak7g4ephrvke"  # identifiant public de l'intégration Tuya de Home Assistant
SCHEMA = "haauthorize"
OUT = "devices.json"
QR_PNG = "tuya-qr.png"


class _NoopListener:
    def update_token(self, token_info):
        pass


def main(user_code):
    login = LoginControl()
    r = login.qr_code(CLIENT_ID, SCHEMA, user_code)
    if not r.get("success"):
        sys.exit(f"Erreur à la création du QR code (code utilisateur correct ?) : {r}")
    token = r["result"]["qrcode"]

    qr = qrcode.QRCode(border=2)
    qr.add_data(f"tuyaSmart--qrLogin?token={token}")
    qr.print_ascii(tty=sys.stdout.isatty(), invert=True)
    try:
        qr.make_image().save(QR_PNG)
        print(f"Scanne ce QR code avec l'appli Tuya Smart / Smart Life (aussi dans {QR_PNG}) puis valide…")
    except OSError:
        print("Scanne ce QR code avec l'appli Tuya Smart / Smart Life puis valide…")

    info = None
    try:
        for _ in range(60):
            time.sleep(3)
            ok, res = login.login_result(token, CLIENT_ID, user_code)
            if ok:
                info = res
                break
    except KeyboardInterrupt:
        sys.exit("Interrompu.")
    finally:
        try:
            os.remove(QR_PNG)
        except OSError:
            pass
    if not info:
        sys.exit("Pas de validation reçue en 3 min : relance le script.")

    token_response = {k: info[k] for k in ("t", "uid", "expire_time", "access_token", "refresh_token")}
    mgr = Manager(CLIENT_ID, user_code, info["terminal_id"], info["endpoint"], token_response, _NoopListener())
    mgr.update_device_cache()

    devices = [{
        "id": d.id, "name": d.name, "product_id": d.product_id, "category": d.category,
        "local_key": d.local_key, "ip": d.ip, "status": d.status,
    } for d in mgr.device_map.values()]

    fd = os.open(OUT, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(devices, f, indent=2, ensure_ascii=False, default=str)
    print(f"\n{len(devices)} appareil(s) écrit(s) dans {OUT} (contient des secrets : ne pas le partager)\n")
    for d in devices:
        tag = "  ← chargeur" if d["category"] == "qccdz" else ""
        print(f"{d['name']} (catégorie {d['category']}){tag}")
        print(f'  "id": "{d["id"]}",\n  "key": "{d["local_key"]}",\n')
    print("L'IP indiquée par le cloud est l'adresse publique : l'IP locale se trouve avec « python voldt.py scan ».")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1].strip())
