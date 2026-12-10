#!/bin/sh
# Installation (ou mise à jour) du service sur Debian, Raspberry Pi OS, DietPi, Ubuntu…
# À lancer en root depuis ce dossier :  sudo sh install.sh
# Idempotent : relancer après une mise à jour de voldt.py suffit ; la configuration, l'état et les réglages
# faits depuis la page web ne sont jamais écrasés.
set -eu
cd "$(dirname "$0")"

if ! python3 -c 'import ensurepip, venv' 2>/dev/null; then
  apt-get update -q >/dev/null
  apt-get install -y -q python3-venv >/dev/null
fi

id voldt >/dev/null 2>&1 || useradd --system --home-dir /var/lib/voldt-pilote --shell /usr/sbin/nologin voldt
install -d -m 755 /opt/voldt-pilote
install -d -m 750 -o root -g voldt /etc/voldt-pilote
install -d -m 700 -o voldt -g voldt /var/lib/voldt-pilote

[ -x /opt/voldt-pilote/venv/bin/python ] || python3 -m venv /opt/voldt-pilote/venv
/opt/voldt-pilote/venv/bin/pip install -q --upgrade "tinytuya>=1.13,<2" tzdata

install -m 644 voldt.py /opt/voldt-pilote/voldt.py
install -m 644 voldt.service /etc/systemd/system/voldt.service

CONF=/etc/voldt-pilote/voldt.json
if [ ! -f $CONF ]; then
  if [ -f voldt.json ]; then src=voldt.json; else src=voldt.example.json; fi
  install -m 640 -o root -g voldt "$src" $CONF
  echo ">> Configuration installée depuis $src dans $CONF"
fi

systemctl daemon-reload
systemctl enable voldt.service >/dev/null 2>&1
if grep -qE 'CLE_LOCALE|IDENTIFIANT_DU_CHARGEUR' $CONF; then
  echo ">> Remplir ip / id / key dans $CONF puis : systemctl restart voldt"
  exit 0
fi
systemctl restart voldt.service
sleep 3
systemctl --no-pager --lines=5 status voldt.service || true
PORT=$(python3 -c "import json,sys;print(str(json.load(open(sys.argv[1])).get('ecoute') or ':8080').rsplit(':',1)[1])" $CONF 2>/dev/null || echo 8080)
IP=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')
echo ">> Page de pilotage : http://${IP:-adresse-de-cette-machine}:$PORT/"
