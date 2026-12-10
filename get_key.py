#!/usr/bin/env python3
"""Récupère la clé locale (local_key) du chargeur, une seule fois, via le compte Tuya Smart / Smart Life.
Gets the charger's local key (local_key), once, through the Tuya Smart / Smart Life account.

Usage : python get_key.py [--lang fr|en] <code_utilisateur / user_code>
Méthode / method : service de partage Tuya, comme l'intégration Tuya officielle de Home Assistant
(Tuya sharing service, same as the official Home Assistant Tuya integration).
"""
import json
import os
import sys
import time

USAGE = {
    "fr": """Récupère la clé locale (local_key) du chargeur via le compte Tuya Smart / Smart Life.

Prérequis : le chargeur est appairé dans l'appli « Tuya Smart » ou « Smart Life » (pas l'appli Voldt).
Usage     : python get_key.py [--lang fr|en] <code_utilisateur>
            (code utilisateur : appli > Moi > Paramètres ⚙ > Compte et sécurité > Code utilisateur)

Un QR code s'affiche dans le terminal (et en image dans tuya-qr.png) : le scanner avec l'appli
(Moi > icône de scan en haut à droite) et valider. Le script écrit devices.json (droits 600)
et affiche, pour chaque appareil, les lignes à recopier dans voldt.json.""",
    "en": """Gets the charger's local key (local_key) through the Tuya Smart / Smart Life account.

Requirement: the charger is paired in the "Tuya Smart" or "Smart Life" app (not the Voldt app).
Usage      : python get_key.py [--lang fr|en] <user_code>
             (user code: app > Me > Settings ⚙ > Account and Security > User Code)

A QR code is shown in the terminal (and as an image in tuya-qr.png): scan it with the app
(Me > scan icon at the top right) and confirm. The script writes devices.json (mode 600)
and prints, for each device, the lines to copy into voldt.json.""",
}


def pick_lang(argv):
    if "--lang" in argv:
        i = argv.index("--lang")
        if i + 1 < len(argv):
            return ("en" if argv[i + 1].lower().startswith("en") else "fr"), argv[:i] + argv[i + 2:]
    for var in ("VOLDT_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        v = (os.environ.get(var) or "").lower()
        if v.startswith("fr"):
            return "fr", argv
        if v.startswith("en"):
            return "en", argv
    return "en", argv


LANG, ARGS = pick_lang(sys.argv[1:])


def T(fr, en):
    return en if LANG == "en" else fr


try:
    import qrcode
    from tuya_sharing import LoginControl, Manager
except ImportError:
    sys.exit(T("Modules manquants : pip install -r requirements.txt", "Missing modules: pip install -r requirements.txt"))

CLIENT_ID = "HA_3y9q4ak7g4ephrvke"  # identifiant public de l'intégration Tuya de Home Assistant / public HA client id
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
        sys.exit(T("Erreur à la création du QR code (code utilisateur correct ?) : ", "Could not create the QR code (right user code?): ") + str(r))
    token = r["result"]["qrcode"]

    qr = qrcode.QRCode(border=2)
    qr.add_data(f"tuyaSmart--qrLogin?token={token}")
    qr.print_ascii(tty=sys.stdout.isatty(), invert=True)
    try:
        qr.make_image().save(QR_PNG)
        print(T("Scanne ce QR code avec l'appli Tuya Smart / Smart Life (aussi dans {}) puis valide…",
                "Scan this QR code with the Tuya Smart / Smart Life app (also in {}) and confirm…").format(QR_PNG))
    except OSError:
        print(T("Scanne ce QR code avec l'appli Tuya Smart / Smart Life puis valide…",
                "Scan this QR code with the Tuya Smart / Smart Life app and confirm…"))

    info = None
    try:
        for _ in range(60):
            time.sleep(3)
            ok, res = login.login_result(token, CLIENT_ID, user_code)
            if ok:
                info = res
                break
    except KeyboardInterrupt:
        sys.exit(T("Interrompu.", "Interrupted."))
    finally:
        try:
            os.remove(QR_PNG)
        except OSError:
            pass
    if not info:
        sys.exit(T("Pas de validation reçue en 3 min : relance le script.", "No confirmation within 3 min: run the script again."))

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
    print(T("\n{} appareil(s) écrit(s) dans {} (contient des secrets : ne pas le partager)\n",
            "\n{} device(s) written to {} (contains secrets: do not share it)\n").format(len(devices), OUT))
    for d in devices:
        tag = T("  ← chargeur", "  ← charger") if d["category"] == "qccdz" else ""
        print(T("{} (catégorie {}){}", "{} (category {}){}").format(d["name"], d["category"], tag))
        print(f'  "id": "{d["id"]}",\n  "key": "{d["local_key"]}",\n')
    print(T("L'IP indiquée par le cloud est l'adresse publique : l'IP locale se trouve avec « python voldt.py scan ».",
            "The IP given by the cloud is the public address: find the local IP with \"python voldt.py scan\"."))


if __name__ == "__main__":
    if len(ARGS) != 1 or ARGS[0] in ("-h", "--help"):
        sys.exit(USAGE[LANG])
    main(ARGS[0].strip())
