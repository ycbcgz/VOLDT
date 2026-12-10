#!/bin/sh
# Installation (ou mise à jour) du service sur Debian, Raspberry Pi OS, DietPi, Ubuntu…
# À lancer en root depuis ce dossier :  sudo sh install.sh
# Idempotent : relancer après une mise à jour de voldt.py suffit ; la configuration et l'état ne sont jamais écrasés.
set -eu
cd "$(dirname "$0")"

apt-get install -y -q python3-venv >/dev/null

id voldt >/dev/null 2>&1 || useradd --system --home-dir /var/lib/voldt-pilote --shell /usr/sbin/nologin voldt
install -d -m 755 /opt/voldt-pilote
install -d -m 750 -o root -g voldt /etc/voldt-pilote
install -d -m 700 -o voldt -g voldt /var/lib/voldt-pilote

[ -x /opt/voldt-pilote/venv/bin/python ] || python3 -m venv /opt/voldt-pilote/venv
/opt/voldt-pilote/venv/bin/pip install -q --upgrade "tinytuya>=1.13" tzdata

install -m 644 voldt.py /opt/voldt-pilote/voldt.py
install -m 644 voldt.service /etc/systemd/system/voldt.service

if [ ! -f /etc/voldt-pilote/voldt.json ]; then
  if [ -f voldt.json ]; then src=voldt.json; else src=voldt.example.json; fi
  install -m 640 -o root -g voldt "$src" /etc/voldt-pilote/voldt.json
  echo ">> Configuration installée depuis $src dans /etc/voldt-pilote/voldt.json"
fi

systemctl daemon-reload
systemctl enable voldt.service >/dev/null 2>&1
if grep -q CLE_LOCALE /etc/voldt-pilote/voldt.json; then
  echo ">> Remplir ip / id / key dans /etc/voldt-pilote/voldt.json puis : systemctl restart voldt"
else
  systemctl restart voldt.service
  sleep 3
  systemctl --no-pager --lines=5 status voldt.service || true
  echo ">> Page de pilotage : http://$(hostname -I | awk '{print $1}'):8080/ (port réglable par « ecoute »)"
fi
