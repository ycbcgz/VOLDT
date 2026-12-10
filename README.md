# Chargeur Voldt : pilotage local et charge en heures creuses

🇬🇧 [English version](README.en.md)

Pilote un chargeur portable **Voldt** (un appareil Tuya) directement sur le réseau de la maison, **sans cloud** :

- **charge uniquement en heures creuses** : le service coupe la charge en heures pleines et la relance seul au retour
  des heures creuses ; créneaux HC réglables pour coller à son contrat (plusieurs créneaux, week-ends, jours fériés) ;
- **page web** pour le téléphone : état, puissance, démarrer / arrêter, courant 8 / 10 / 13 / 16 A, mode HC, et
  **réglages** (heures creuses, adresse et clé du chargeur, mot de passe) sans toucher aux fichiers ;
- **ligne de commande** : `status`, `watch` (mesures en direct), `start`, `stop`, `amps` ;
- **en français ou en anglais**, au choix (voir [Langue](#langue)).

<p align="center">
  <img src="docs/screenshot-fr.png" width="300" alt="Page de pilotage : état, puissance, démarrer / arrêter, courant, mode heures creuses, journal">
  &nbsp;
  <img src="docs/settings-fr.png" width="300" alt="Réglages : créneaux d'heures creuses, accès au chargeur, mot de passe, langue">
</p>

Un seul fichier Python (`voldt.py`) fait tout, avec une seule dépendance (`tinytuya`). Il faut une machine Linux
allumée en permanence sur le même réseau que le chargeur : un Raspberry Pi convient très bien.

## 1. Récupérer la clé locale du chargeur (une seule fois)

Le chargeur chiffre ses échanges avec une clé propre à l'appareil (`local_key`), connue seulement du cloud Tuya.
Pour l'obtenir :

1. Retirer le chargeur de l'appli Voldt, puis l'ajouter dans l'appli **Tuya Smart** ou **Smart Life**
   (appairage classique, le chargeur branché au mur, Wi-Fi 2,4 GHz).
2. Dans l'appli : *Moi* → ⚙ *Paramètres* → *Compte et sécurité* → noter le **code utilisateur**.
3. Sur un ordinateur :
   ```sh
   python3 -m venv venv && . venv/bin/activate
   pip install -r requirements.txt
   python get_key.py <code_utilisateur>
   ```
   Scanner le QR code affiché avec l'appli (icône de scan en haut à droite de *Moi*) et valider.
   Le script affiche l'`id` et la `key` du chargeur (catégorie `qccdz`) et les garde dans `devices.json`.

La clé reste valable tant que le chargeur n'est pas ré-appairé : **un nouvel appairage change la clé**
(relancer alors `get_key.py`). Le compte de l'appli n'est plus utilisé ensuite.

## 2. Trouver le chargeur sur le réseau

```sh
python voldt.py scan
```
affiche son IP locale, son `id` et la version du protocole (3.5 pour ce modèle). Conseillé : réserver cette IP dans le
DHCP de la box (le service retrouve tout de même le chargeur par diffusion UDP s'il change d'adresse).

## 3. Configurer

Copier `voldt.example.json` en `voldt.json` et remplir `ip`, `id` et `key` :

| Clé | Rôle |
|---|---|
| `ip`, `id`, `key`, `version` | accès au chargeur |
| `heures_creuses` | créneaux d'heures creuses (ci-dessous) |
| `hc_uniquement` | état du mode « charge uniquement en HC » au premier démarrage (il se change ensuite dans la page web) |
| `ecoute` | adresse et port de la page web (`0.0.0.0:8080` : tout le réseau local) |
| `mot_de_passe` | si rempli, la page web le demande (nom d'utilisateur indifférent). Vide = pas de mot de passe |
| `langue` | `fr` ou `en` (facultatif, voir [Langue](#langue)) |

Une fois le service installé, tout cela (sauf `ecoute`) se règle aussi depuis la page web, écran **Réglages**
(voir plus bas) : le fichier ne sert alors que de point de départ.

### Heures creuses

Une liste de **créneaux** (`plages`), valables tous les jours, en heure locale (heure d'été comprise). Un créneau
`"22:00-06:00"` va de 22:00 inclus à 06:00 exclu et peut passer minuit ; un créneau qui finit à minuit s'écrit
`"22:00-00:00"`. Vérifier les horaires HC de son contrat sur sa facture ou son espace client.

HC de nuit classiques :
```json
"heures_creuses": { "plages": ["22:00-06:00"] }
```
HC en deux fois, plus les week-ends et jours fériés entiers en heures creuses :
```json
"heures_creuses": { "plages": ["02:00-07:00", "13:00-16:00"], "week_end": true, "jours_feries": true }
```
Jours fériés : France métropolitaine, lundi de Pentecôte compris. Fuseau horaire : `"fuseau": "Europe/Paris"` par
défaut (à changer seulement hors de France métropolitaine). Si les horaires HC changent selon la saison, mettre à jour
les créneaux depuis la page web au changement de saison. Pour vérifier la règle :
```sh
python voldt.py tarif
```
affiche HP/HC maintenant et les huit prochains changements.

## 4. Essayer

```sh
python voldt.py status      # état du chargeur
python voldt.py watch       # tension, courant, puissance et énergie en direct (Ctrl+C)
python voldt.py amps 10     # courant de charge
python voldt.py stop
python voldt.py start
```

## 5. Installer le service (Debian, Raspberry Pi OS, DietPi, Ubuntu…)

Copier le dossier sur la machine (avec `voldt.json`), puis :
```sh
sudo sh install.sh
```
Le script crée un utilisateur système `voldt`, installe `/opt/voldt-pilote/` (environnement Python + `voldt.py`),
la configuration dans `/etc/voldt-pilote/voldt.json` (jamais écrasée ensuite), l'état dans `/var/lib/voldt-pilote/` et
le service systemd `voldt` (démarré au boot, relancé en cas de plantage). Il se relance tel quel pour une mise à jour.

Page de pilotage : **http://IP-de-la-machine:8080/** (à ajouter à l'écran d'accueil du téléphone ;
`…/#reglages` ouvre directement les réglages).

```sh
systemctl status voldt
journalctl -u voldt -f                          # journal en direct
sudo nano /etc/voldt-pilote/voldt.json && sudo systemctl restart voldt
```

L'horloge de la machine doit être juste : vérifier que la synchronisation NTP est active (`timedatectl`).

Désinstaller : `sudo systemctl disable --now voldt`, puis supprimer `/etc/systemd/system/voldt.service`,
`/opt/voldt-pilote`, `/etc/voldt-pilote`, `/var/lib/voldt-pilote` et l'utilisateur `voldt`.

## Réglages depuis la page web

L'écran **Réglages** (icône d'engrenage en haut à droite) permet de modifier sans redémarrer :
- les **heures creuses** : créneaux (*+ créneau* pour en ajouter, ✕ pour en retirer), week-ends et jours fériés
  entiers ; la liste des prochains changements HP/HC sert à vérifier le résultat ;
- l'**accès au chargeur** : adresse IP (bouton *Chercher* pour la trouver sur le réseau), identifiant, clé locale
  (jamais réaffichée : laisser vide pour la garder), version du protocole ;
- le **mot de passe** de la page (4 caractères au moins), ou sa suppression ;
- la **langue** (français / anglais).

Ces réglages sont enregistrés dans `reglages.json`, à côté du fichier d'état (`/var/lib/voldt-pilote/` pour le
service, droits 600, mot de passe haché), et l'emportent sur `voldt.json`. *Revenir au fichier de configuration*
les efface. Les commandes en ligne (`status`, `tarif`…) ne lisent que `voldt.json`.

Après la pose d'un mot de passe, le navigateur le demande : nom d'utilisateur indifférent. Mot de passe oublié :
supprimer `/var/lib/voldt-pilote/reglages.json` (ou y retirer `mot_de_passe`) puis `sudo systemctl restart voldt`.

## Langue

Page web, messages, journal et ligne de commande existent en **français** et en **anglais**. Par ordre de priorité :
1. l'option `--lang fr|en` (ligne de commande et `serve`) ;
2. le choix fait dans la page web (*Réglages* → *Langue / Language*), puis `"langue"` dans `voldt.json` ;
3. la variable d'environnement `VOLDT_LANG`, puis la langue du système (`LANG`) ; à défaut, l'anglais.

`get_key.py` suit `--lang`, `VOLDT_LANG` ou la langue du système.

## Fonctionnement du mode « charge uniquement en heures creuses »

- **En heures pleines**, le service arrête le chargeur et note que la charge est en attente. Le chargeur relance seul
  une charge quand la voiture la demande ou quand on le rebranche au mur, même arrêté : le service coupe donc **sans
  attendre de le voir charger**, dès qu'une voiture est branchée, au retour du chargeur sur le réseau et au passage en
  HP, puis toutes les 30 s s'il n'a pas obéi. Lecture toutes les 2 s quand une voiture est branchée en HP.
- **Au retour des heures creuses**, il relance la charge en attente, et recommence toutes les 30 s tant que le
  chargeur n'est pas relu « en marche » (il acquitte parfois un ordre qu'il ignore).
- **Démarrer en heures pleines** programme la charge : elle démarre seule au passage en HC.
- **Arrêter** annule la reprise ou la programmation **jusqu'au débranchement de la voiture** (ou un *Démarrer*) :
  la charge ne repart pas seule aux heures creuses. En HP, les redémarrages spontanés restent coupés.
- **Désactiver le mode** pendant une attente relance la charge tout de suite (pour charger exceptionnellement en HP).
- Voiture débranchée alors que le chargeur est arrêté : il est réarmé (en HC) pour que la prochaine charge parte seule.
- Le chargeur a changé d'adresse (DHCP) : il est recherché par diffusion et la nouvelle adresse est mémorisée.
- Le mode et l'attente sont mémorisés : un redémarrage de la machine ne les perd pas.

**Conseil** : brancher le chargeur au mur d'abord, la voiture ensuite. Si on rebranche au mur un chargeur déjà relié à
la voiture, il commence à charger pendant qu'il rejoint le Wi-Fi, avant que le service puisse le voir ; la charge est
coupée en quelques secondes dès qu'il apparaît sur le réseau.

## API (pour une domotique, un script…)

```sh
curl http://machine:8080/api/status
curl -X POST http://machine:8080/api/command -H 'Content-Type: application/json' -d '{"op":"start"}'
```
Ordres : `{"op":"start"}`, `{"op":"stop"}`, `{"op":"amps","value":13}`, `{"op":"hc_only","value":true}`.
Réponse : `{"ok": true|false, "message": "…"}`. Avec un mot de passe : `curl -u x:motdepasse …`.

Réglages : `GET /api/settings` (sans la clé ni le mot de passe), `POST /api/settings` avec les seuls champs à changer
(`heures_creuses`, `ip`, `id`, `key`, `version`, `mot_de_passe`, `langue`), `POST /api/settings/reset`, `POST /api/scan`.
Les `POST` exigent `Content-Type: application/json` (protection contre les requêtes envoyées par d'autres sites).

## Bon à savoir

- **Une connexion locale à la fois** : le chargeur peut refuser une seconde connexion. Quand le service tourne,
  piloter par sa page web ou son API plutôt qu'avec `voldt.py start / stop / amps`.
- **Un seul système de pilotage** : si autre chose pilote aussi le chargeur (Home Assistant, un autre service, une
  seconde copie de cet outil…), leurs ordres se contredisent ; par exemple un *Démarrer* annulé quelques secondes plus
  tard par l'autre système, signalé « non appliqué ».
- **Courant** : seuls 8, 10, 13 et 16 A sont acceptés (les autres valeurs sont ignorées par le chargeur, même depuis
  l'appli). Chaque ordre est vérifié par relecture, car le chargeur acquitte aussi ce qu'il ignore.
- **Démarrer** demande d'envoyer *mode = charge immédiate* et *marche* dans le même message (un simple « marche »
  est refusé après un arrêt). La voiture reprend la charge 25 à 60 s plus tard.
- **Mesures figées** : le chargeur n'envoie tension, courant et puissance que lorsqu'il est « réveillé ». Le service le
  réveille toutes les 3 s quand la page web est ouverte ; sinon la puissance affichée peut dater.
- **Énergie** : le compteur kWh du chargeur reste à 0 ; `watch` l'estime en intégrant la puissance.
- **Sans Internet** : le pilotage est entièrement local, mais le fonctionnement du chargeur privé d'Internet
  (coupé sur la box) n'a pas été vérifié longuement.
- La page web n'est pas chiffrée (HTTP) : la réserver au réseau local, ne pas l'ouvrir sur Internet.

## Points de données Tuya du chargeur (catégorie `qccdz`)

| DP | Contenu |
|---|---|
| 1 | compteur kWh (×0,01), reste à 0 sur ce modèle |
| 3 | état : `charger_free`, `charger_insert`, `charger_wait`, `charger_charging`, `charger_pause`, `charger_end`, `charger_fault` |
| 4 | courant réglé (A) : 8, 10, 13 ou 16 |
| 6 | phase (base64) : 2 octets tension (×0,1 V), 3 octets courant (mA), 3 octets puissance (W) |
| 9 | puissance totale (W) |
| 14 | mode : `charge_now`, `charge_pct`, `charge_energy`, `charge_schedule` |
| 18 | marche / arrêt |
| 23 | version du firmware |
| 24 | température interne (°C) |
| 27 | `online` / `offline` ; écrire `online` en local réveille les mesures |

## Fichiers

| Fichier | Rôle |
|---|---|
| `voldt.py` | service, page web et ligne de commande |
| `get_key.py` | récupération de la clé locale (une fois) |
| `voldt.example.json` | modèle de configuration |
| `install.sh`, `voldt.service` | installation du service systemd |
| `requirements.txt` | dépendances Python |
| `docs/` | captures d'écran |

`voldt.json`, `devices.json`, `reglages.json` et `etat.json` contiennent des secrets ou un état local : ne pas les partager
(ils sont exclus par `.gitignore`).
