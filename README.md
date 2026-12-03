# highway-strobe

Snelweg-detectie → Art-Net DMX-stroboscoop. Bij een snelheidsovertreder (gedetecteerd
door de YOLO-pipeline op Krocky) flitst een BOTEX SP-1500. Drie Raspberry Pi's tonen
elk een live videofeed in kiosk-modus. Volledige context: zie `CLAUDE.md`.

## Keten in het kort

```
Krocky (YOLO + snelheid)
   │  MQTT  topic krocky/speed   (events, geen pixels)
   ▼
mosquitto-broker  <server-tailscale-ip>:1883   (Komodo-stack flash-mqtt, auth)
   │  MQTT
   ▼
Pi 5  strobe_service.py  → Art-Net (UDP) → Pknight CR021R @ <artnet-node-ip>
   │
   ▼
DMX  → BOTEX SP-1500  (universe 0, adres 10)
```

## Vereisten
- [uv](https://docs.astral.sh/uv/) (geen pip)
- DMX-keten: Pknight CR021R Art-Net-node @ `<artnet-node-ip>` + BOTEX SP-1500 op DMX-adres 10
- Bereik tot de MQTT-broker (`<server-tailscale-ip>:1883`, via Tailscale)

## Config / secrets
Broker-credentials staan **niet** in de code. Kopieer `.env.example` naar `.env` en vul in:
```bash
cp .env.example .env            # zet MQTT_*, ARTNET_IP; .env staat in .gitignore
```
Alle scripts laden `.env` automatisch (python-dotenv). Niks gevoeligs wordt gecommit.

## Fixture-feiten (fysiek geverifieerd)
BOTEX SP-1500, 2 DMX-kanalen vanaf adres 10:
- **slot 10 = Speed/rate** — `0` = uit (geen strobe), hoog = sneller. Dit is de master-trigger.
- **slot 11 = Dimmer** — fungeert als shutter/gate.

Eén flits-burst = speed op `230` zetten en de dimmer kort (`0.5s`) vol openen, dan beide
terug op 0. Geeft ~2 flitsen. Art-Net **universe = 0** (CR021R OUT01).

## 1. DMX-keten testen (los van MQTT)
```bash
uv sync
uv run flash_test.py --scan     # herverificatie universe (0 vuurt fysiek)
uv run flash_test.py            # interactief: Enter = flits, q = stop
uv run flash_test.py --hold     # dimmer continu aan (kanaal-/bekabeling-check)
```

Realtime speed/dimmer/flits tunen (curses TUI, in je eigen terminal):
```bash
uv run live_control.py          # f of spatie = flits-puls; pijltjes = speed/dimmer
```

## 2. MQTT-keten testen (zonder detectie)
Twee terminals — een listener die de strobe vuurt, en een sender die pulsen stuurt:
```bash
# terminal 1 — listener (op Pi 5 of een machine met Art-Net-bereik)
uv run mqtt_strobe.py

# terminal 2 — stuur flits-puls(en)
uv run mqtt_pulse.py                       # 1 puls
uv run mqtt_pulse.py --n 5 --interval 2    # 5 pulsen
uv run mqtt_pulse.py --speed 200 --duration 0.3
```
Topic = `flash/pulse`. `mqtt_strobe.py` houdt cooldown (WCAG) + fail-safe naar 0 aan.

## 3. Productie-service (Pi 5)
`strobe_service.py` luistert op `krocky/speed`. Per voertuig: drempel = `maxSpeedKmh`
uit de payload (fallback `SPEED_LIMIT_DEFAULT`, 120 km/u), ontdubbelen op `(feed, trackId)`,
en de flits wordt gepland op `ts + hls_latency_s` zodat hij samenvalt met het gebufferde
HLS-beeld. Config via env (zie `.env.example`); secrets via `.env`.

```bash
uv run strobe_service.py        # handmatig draaien om te testen
```

Een fake speeder publiceren om de drempel-keten te testen (creds uit `.env`):
```bash
uv run python -c "import os, json, time, paho.mqtt.publish as p; \
  from dotenv import load_dotenv; load_dotenv(); \
  p.single('krocky/speed', json.dumps({'feed':'A','location':'test','direction':'AB', \
  'trackId':99,'speedKmh':150.0,'maxSpeedKmh':120,'ts':time.time(),'hls_latency_s':2.0}), \
  hostname=os.environ['MQTT_HOST'], \
  auth={'username':os.environ['MQTT_USER'],'password':os.environ['MQTT_PASS']})"
```
150 > `maxSpeedKmh` 120 → de service plant de flits op `ts + hls_latency_s` (hier ~2s later).
In de log zie je eerst `GEPLAND: ...` en daarna `FLITS: ...`.

## MQTT-broker (mosquitto)
Draait als Komodo-stack **`flash-mqtt`** op rtx4090-win10. Compose ligt in
`deploy/flash-mqtt.compose.yaml`. Auth verplicht (user `flash`); wachtwoord in de Komodo
`.env`. Bereikbaar op `<server-tailscale-ip>:1883`.

## De Pi's beheren vanaf hier (`fleet.py`)
Eén commando in plaats van drie SSH-vensters. Wie wat draait staat in
`deploy/fleet.local.toml` (niet in git; kopieer `deploy/fleet.toml.example` en vul de
Tailscale-IP's van de Pi's in); `fleet.py` weet alleen hóe het met de Pi's praat.

```bash
uv run fleet.py status                      # bereikbaar, temperatuur, disk, services
uv run fleet.py logs ticket-printer -n 50   # journalctl per rol (-f volgt)
uv run fleet.py restart strobe              # ook start / stop
uv run fleet.py deploy ticket-printer       # rsync + install + unit herstarten
uv run fleet.py run 'vcgencmd measure_temp' # los commando, overal
uv run fleet.py shot                        # kiosk-screenshots naar /tmp/fleet-shots
uv run fleet.py --pi 02 status              # één Pi
```

Rollen nu: `strobe` (PI-02), `ticket-printer` (PI-02), `kiosk` (alle drie).
Een commando draait standaard op elke Pi die de rol heeft.

`deploy` synct alleen de bestanden uit git naar `~/FLASH/<dir>` en wist niets op de
Pi (`.env` en `flash_settings.json` blijven). `--dry-run` toont wat er zou veranderen. De bron van `ticket-printer` is de repo
[flash-ticket-printer](https://github.com/koraysels/flash-ticket-printer), die
naast dit repo uitgecheckt moet staan.

Authenticatie is je SSH-key (zie `deploy/PI-SETUP.md`). Heb je die nog niet op
de Pi's staan, dan werkt `FLEET_SSH_PASS` in `.env` ook, via `sshpass`.

## Uitrollen op de Pi's
Volledige stap-voor-stap uitrol van nul (ssh-key → clone → service/kiosk + autostart):
zie **`deploy/PI-SETUP.md`**. Kort:

### Pi 5 (strobe)
Aanname: OS (Bookworm) en Tailscale zijn al klaar. Dit repo doet de Art-Net/MQTT-strobe
op de Pi 5.

```bash
bash deploy/install.sh          # uv sync + strobe.service installeren/starten
```

Daarna: `systemctl status strobe.service` / `journalctl -u strobe.service -f`.

## Kiosk-Pi's (schermen)
Dezelfde repo (op de kiosk-Pi's gecloned als `~/FLASH/flash-kiosk`). `deploy/kiosk.sh`
opent de feed fullscreen in Chromium. De URL wordt **afgeleid uit de hostname**, dus
exact dezelfde regel werkt op elke Pi: `FLASH-PI-02` → `.../display/flash-pi-2`.

```bash
./deploy/kiosk.sh                          # leidt URL af uit hostname
./deploy/kiosk.sh "http://host/pad"        # of een expliciete URL
```
De display-server-bases staan in `~/FLASH/kiosk.env` op de Pi, niet in de repo
(zie `deploy/kiosk.env.example`). Zonder dat bestand en zonder URL stopt het script
met een foutmelding.
Feeds: `flash-pi-1`, `flash-pi-2`, `flash-pi-3` → `http://<server-tailscale-ip>:8080/display/flash-pi-N`.

Autostart bij boot (labwc), één regel op elke Pi:
```bash
mkdir -p ~/.config/labwc
echo '~/FLASH/flash-kiosk/deploy/kiosk.sh &' >> ~/.config/labwc/autostart
```

## Detectiesoftware (aparte repo, op Krocky)
De MQTT-publisher voeg je daar toe — zie `DETECTION_PROMPT.md` voor de prompt.
