# Voldt charger: local control and off-peak charging

🇫🇷 [Version française](README.md)

Control a **Voldt** portable EV charger (a Tuya device) directly on your home network, **without the cloud**:

- **charge during off-peak hours only**: the service stops charging during peak hours and restarts it by itself when
  off-peak hours begin; off-peak time slots fit your electricity contract (several slots, weekends, public
  holidays);
- **web page** for your phone: status, power, start / stop, current 8 / 10 / 13 / 16 A, off-peak mode, and
  **settings** (off-peak hours, charger address and key, password) without editing files;
- **command line**: `status`, `watch` (live readings), `start`, `stop`, `amps`;
- **in English or French**, your choice (see [Language](#language)).

<p align="center">
  <img src="docs/screenshot-en.png" width="300" alt="Control page: status, power, start / stop, current, off-peak mode, log">
  &nbsp;
  <img src="docs/settings-en.png" width="300" alt="Settings: off-peak time slots, charger access, password, language">
</p>

A single Python file (`voldt.py`) does everything, with a single dependency (`tinytuya`). You need a Linux machine
that is always on, on the same network as the charger: a Raspberry Pi is perfect.

> Configuration keys keep their French names (`heures_creuses` = off-peak hours, `plages` = time slots,
> `jours_feries` = public holidays, `fuseau` = time zone,
> `hc_uniquement` = off-peak only, `ecoute` = listen address, `mot_de_passe` = password, `langue` = language).

## 1. Get the charger's local key (once)

The charger encrypts its traffic with a per-device key (`local_key`) that only the Tuya cloud knows. To get it:

1. Remove the charger from the Voldt app, then add it to the **Tuya Smart** or **Smart Life** app
   (normal pairing, charger plugged into the wall, 2.4 GHz Wi-Fi).
2. In the app: *Me* → ⚙ *Settings* → *Account and Security* → note the **User Code**.
3. On a computer:
   ```sh
   python3 -m venv venv && . venv/bin/activate
   pip install -r requirements.txt
   python get_key.py --lang en <user_code>
   ```
   Scan the QR code with the app (scan icon at the top right of *Me*) and confirm.
   The script prints the charger's `id` and `key` (category `qccdz`) and saves them in `devices.json`.

The key stays valid as long as the charger is not paired again: **pairing again changes the key**
(run `get_key.py` again). The app account is not used afterwards.

## 2. Find the charger on the network

```sh
python voldt.py scan
```
prints its local IP, its `id` and the protocol version (3.5 for this model). Recommended: reserve this IP in your
router's DHCP settings (the service still finds the charger through UDP broadcasts if its address changes).

## 3. Configure

Copy `voldt.example.json` to `voldt.json` and fill in `ip`, `id` and `key`:

| Key | Purpose |
|---|---|
| `ip`, `id`, `key`, `version` | charger access |
| `heures_creuses` | off-peak time slots (below) |
| `hc_uniquement` | state of the "off-peak only" mode at first start (then changed from the web page) |
| `ecoute` | web page address and port (`0.0.0.0:8080`: whole local network) |
| `mot_de_passe` | if set, the web page asks for it (any user name). Empty = no password |
| `langue` | `en` or `fr` (optional, see [Language](#language)) |

Once the service is installed, all of this (except `ecoute`) can also be set from the web page, **Settings**
section (see below): the file is then only a starting point.

### Off-peak hours

A list of **time slots** (`plages`), valid every day, in local time (daylight saving time included). A slot
`"22:00-06:00"` runs from 22:00 included to 06:00 excluded and may cross midnight; a slot ending at midnight is
written `"22:00-00:00"`. Use the off-peak hours of your contract (on your bill or your supplier's website).

Classic night off-peak hours:
```json
"heures_creuses": { "plages": ["22:00-06:00"] }
```
Two off-peak periods, plus whole weekends and public holidays off-peak:
```json
"heures_creuses": { "plages": ["02:00-07:00", "13:00-16:00"], "week_end": true, "jours_feries": true }
```
Public holidays are those of mainland France (Whit Monday included). Time zone: `"fuseau": "Europe/Paris"` by default
(change it outside mainland France). If your off-peak hours change with the season, update the slots from the web
page when the season changes. To check the rule:
```sh
python voldt.py tarif
```
prints peak / off-peak now and the next eight changes.

## 4. Try it

```sh
python voldt.py status      # charger status
python voldt.py watch       # live voltage, current, power and energy (Ctrl+C)
python voldt.py amps 10     # charging current
python voldt.py stop
python voldt.py start
```

## 5. Install the service (Debian, Raspberry Pi OS, DietPi, Ubuntu…)

Copy the folder to the machine (with `voldt.json`), then:
```sh
sudo sh install.sh
```
The script creates a `voldt` system user, installs `/opt/voldt-pilote/` (Python environment + `voldt.py`), the
configuration in `/etc/voldt-pilote/voldt.json` (never overwritten afterwards), the state in `/var/lib/voldt-pilote/`
and the `voldt` systemd service (started at boot, restarted if it crashes). Run it again as is to update.

Control page: **http://machine-IP:8080/** (add it to your phone's home screen; `…/#settings` opens the settings
directly).

```sh
systemctl status voldt
journalctl -u voldt -f                          # live log
sudo nano /etc/voldt-pilote/voldt.json && sudo systemctl restart voldt
```

The machine's clock must be right: check that NTP synchronisation is active (`timedatectl`).

Uninstall: `sudo systemctl disable --now voldt`, then delete `/etc/systemd/system/voldt.service`,
`/opt/voldt-pilote`, `/etc/voldt-pilote`, `/var/lib/voldt-pilote` and the `voldt` user.

## Settings from the web page

The **Settings** section (folded at the bottom of the page) changes, without restarting:
- **off-peak hours**: time slots (*+ time slot* to add one, ✕ to remove one), whole weekends and public holidays;
  the list of the next peak / off-peak changes lets you check the result;
- **charger access**: IP address (*Search* button to find it on the network), device ID, local key (never shown
  again: leave empty to keep it), protocol version;
- the page **password** (at least 4 characters), or its removal;
- the **language** (English / French).

These settings are saved in `reglages.json`, next to the state file (`/var/lib/voldt-pilote/` for the service,
mode 600, hashed password), and take precedence over `voldt.json`. *Back to the configuration file* clears them.
Command-line commands (`status`, `tarif`…) only read `voldt.json`.

Once a password is set, the browser asks for it: any user name. Forgotten password: delete
`/var/lib/voldt-pilote/reglages.json` (or remove `mot_de_passe` from it), then `sudo systemctl restart voldt`.

## Language

Web page, messages, log and command line are available in **English** and **French**. In order of priority:
1. the `--lang en|fr` option (command line and `serve`);
2. the choice made in the web page (*Settings* → *Langue / Language*), then `"langue"` in `voldt.json`;
3. the `VOLDT_LANG` environment variable, then the system language (`LANG`); otherwise English.

`get_key.py` follows `--lang`, `VOLDT_LANG` or the system language.

## How "off-peak only" mode works

- **During peak hours**, the service stops the charger and records that charging is on hold. The charger restarts
  charging by itself when the car asks for it or when it is plugged back into the wall, even when stopped: the
  service therefore stops it **without waiting to see it charge**, as soon as a car is plugged in, when the charger
  comes back on the network and when peak hours begin, then every 30 s if it did not obey. Reading every 2 s when a
  car is plugged in during peak hours.
- **When off-peak hours begin**, it restarts the charge on hold, and tries again every 30 s until the charger is read
  back as "on" (it sometimes acknowledges a command it ignores).
- **Start during peak hours** schedules the charge: it starts by itself when off-peak hours begin.
- **Stop** cancels the restart or the schedule **until the car is unplugged** (or *Start* is pressed): charging does
  not restart by itself at off-peak hours. During peak hours, spontaneous restarts are still cut.
- **Turning the mode off** while on hold restarts charging right away (to charge during peak hours as an exception).
- Car unplugged while the charger is stopped: it is re-armed (during off-peak hours) so the next charge starts by itself.
- The charger changed address (DHCP): it is searched for by broadcast and the new address is remembered.
- The mode and the hold are saved: restarting the machine does not lose them.

**Tip**: plug the charger into the wall first, then the car. If you plug into the wall a charger that is already
connected to the car, it starts charging while it joins the Wi-Fi, before the service can see it; charging is cut a
few seconds after it appears on the network.

## API (home automation, scripts…)

```sh
curl http://machine:8080/api/status
curl -X POST http://machine:8080/api/command -H 'Content-Type: application/json' -d '{"op":"start"}'
```
Commands: `{"op":"start"}`, `{"op":"stop"}`, `{"op":"amps","value":13}`, `{"op":"hc_only","value":true}`.
Reply: `{"ok": true|false, "message": "…"}`. With a password: `curl -u x:password …`.

Settings: `GET /api/settings` (without the key or the password), `POST /api/settings` with only the fields to change
(`heures_creuses`, `ip`, `id`, `key`, `version`, `mot_de_passe`, `langue`), `POST /api/settings/reset`,
`POST /api/scan`. `POST` requests require `Content-Type: application/json` (protection against requests sent by
other websites).

## Good to know

- **One local connection at a time**: the charger may refuse a second connection. While the service is running,
  control it from its web page or API rather than with `voldt.py start / stop / amps`.
- **One controller only**: if something else also controls the charger (Home Assistant, another service, a second
  copy of this tool…), their commands conflict; for example a *Start* cancelled a few seconds later by the other
  system, reported as "not applied".
- **Current**: only 8, 10, 13 and 16 A are accepted (other values are ignored by the charger, even from the app).
  Every command is checked by reading the value back, because the charger also acknowledges what it ignores.
- **Start** requires sending *mode = charge now* and *switch on* in the same message (a plain "switch on" is refused
  after a stop). The car resumes charging 25 to 60 s later.
- **Stale readings**: the charger only sends voltage, current and power when it is "awake". The service wakes it every
  3 s while the web page is open; otherwise the power shown may be old.
- **Energy**: the charger's kWh meter stays at 0; `watch` estimates it by integrating the power.
- **Without Internet**: control is entirely local, but running the charger with no Internet access (blocked at the
  router) has not been tested over a long period.
- The web page is not encrypted (HTTP): keep it on the local network, do not expose it to the Internet.

## Charger Tuya data points (category `qccdz`)

| DP | Content |
|---|---|
| 1 | kWh meter (×0.01), stays at 0 on this model |
| 3 | state: `charger_free`, `charger_insert`, `charger_wait`, `charger_charging`, `charger_pause`, `charger_end`, `charger_fault` |
| 4 | current setting (A): 8, 10, 13 or 16 |
| 6 | phase (base64): 2 bytes voltage (×0.1 V), 3 bytes current (mA), 3 bytes power (W) |
| 9 | total power (W) |
| 14 | mode: `charge_now`, `charge_pct`, `charge_energy`, `charge_schedule` |
| 18 | switch on / off |
| 23 | firmware version |
| 24 | internal temperature (°C) |
| 27 | `online` / `offline`; writing `online` locally wakes the readings |

## Files

| File | Purpose |
|---|---|
| `voldt.py` | service, web page and command line |
| `get_key.py` | gets the local key (once) |
| `voldt.example.json` | configuration template |
| `install.sh`, `voldt.service` | systemd service installation |
| `requirements.txt` | Python dependencies |
| `docs/` | screenshots |

`voldt.json`, `devices.json`, `reglages.json` and `etat.json` contain secrets or local state: do not share them
(they are excluded by `.gitignore`).
