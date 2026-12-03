#!/usr/bin/env python3
"""
Strobe service - Pi 5 (Ieper)
Luistert naar snelheids-events van Krocky (MQTT over Tailscale) en vuurt
een ENKELE flits op de BOTEX SP-1500 via Art-Net -> Pknight CR021R.

Fixture: BOTEX SP-1500, 2 kanalen, DMX-adres 10
  DMX-slot 10 = Speed   (0 = uit/geen strobe, hoog = sneller; rate-kanaal)
  DMX-slot 11 = Dimmer  (0-255, fungeert als shutter/gate)
Flits-model (fysiek geverifieerd 2026-06-24): speed is de master-trigger.
Speed=0 = lamp uit. Voor een korte flits-burst: zet speed op flashSpeed en
open de dimmer (shutter) kort -> flashDuration; bij speed 230 / 0.5s = ~2
flitsen, daarna dimmer dicht. (De oude "speed 0 + dimmer pulse"-truc werkt
NIET op deze fixture: speed 0 = helemaal geen flits.)

Draaien (Pi 5):  via systemd (deploy/strobe.service) of  uv run strobe_service.py
"""

import os
import json
import time
import queue
import signal
import threading
import atexit
from urllib.parse import urlparse

import paho.mqtt.client as mqtt
from stupidArtnet import StupidArtnet
from dotenv import load_dotenv

import flash_settings

load_dotenv()                   # leest .env (secrets), niet in git

# ---- Config (pas aan) -------------------------------------------------
ARTNET_IP   = os.environ.get("ARTNET_IP", "")  # Pknight CR021R (lokale hop, kruist nooit 5G)
if not ARTNET_IP:
    raise SystemExit("ARTNET_IP ontbreekt: zet het IP van de Art-Net-node in .env")
UNIVERSE    = 0                  # geverifieerd: CR021R OUT01 = universe 0
ARTNET_FPS  = 40                # continue DMX-stroom om de waarde vast te houden

SPEED_CH    = 10                # DMX-slot fixture-kanaal 1 (Speed/rate); 0 = uit
DIMMER_CH   = 11                # DMX-slot fixture-kanaal 2 (Dimmer = shutter/gate)
# Flits-instellingen (snelheid, helderheid, duur, cooldown, dedup): flash_settings.py,
# beheerd vanuit de Flash-website.

MQTT_HOST   = os.environ.get("MQTT_HOST", "")  # Tailscale-IP van de mosquitto-box
MQTT_PORT   = int(os.environ.get("MQTT_PORT", 1883))
MQTT_USER   = os.environ.get("MQTT_USER", "flash")          # broker auth; secrets via .env
MQTT_PASS   = os.environ.get("MQTT_PASS", "")               # NOOIT hardcoden - zet in .env
MQTT_TOPIC  = "krocky/speed"    # Krocky publiceert hier per voertuig

# Meerdere paden naar dezelfde broker, in volgorde geprobeerd. Op 2026-07-31 viel
# de box van de tailnet en was er GEEN tweede pad: de service bleef 15 dagen stil.
# Vorm: komma-gescheiden URL's, tcp:// (LAN/Tailscale) of ws://|wss:// (via de
# Cloudflare-tunnel, dus onafhankelijk van Tailscale).
#   MQTT_ENDPOINTS=tcp://<server-tailscale-ip>:1883,wss://<public-mqtt-host>:443/mqtt
# (paho hanteert zelf een connect-timeout van 5s per poging.)
MQTT_ENDPOINTS = os.environ.get("MQTT_ENDPOINTS", "")
if not MQTT_ENDPOINTS and not MQTT_HOST:
    raise SystemExit("MQTT_ENDPOINTS en MQTT_HOST ontbreken: zet minstens een van beide in .env")
RETRY_DELAY    = float(os.environ.get("MQTT_RETRY_DELAY", 5))       # s tussen rondes

# Snelheidsdrempel - FALLBACK als de payload geen maxSpeedKmh meebrengt.
# De drempel hoort per voertuig in de payload te zitten (maxSpeedKmh); dit is enkel vangnet.
SPEED_LIMIT_DEFAULT = float(os.environ.get("SPEED_LIMIT_DEFAULT", 120))  # km/u

# Flits-offset: vertraag de flits zodat hij samenvalt met het GEBUFFERDE HLS-beeld
# op de schermen. We mikken op event-ts + FLASH_DELAY (event-ts = opnametijd op Krocky).
# Zet dit ~ gelijk aan de HLS-latency (paar sec). Klokken via NTP/Tailscale gelijk houden.
FLASH_DELAY = float(os.environ.get("FLASH_DELAY", 6.0))   # s offset

# Verwachte MQTT-payload (JSON) - exact zoals de publisher (work/flash) hem stuurt.
# LET OP: camelCase keys, behalve hls_latency_s. maxSpeedKmh mag null zijn.
#   {
#     "feed": "A",                 # camera/stream-id
#     "location": "E17 km42",      # plaats (logging/context)
#     "direction": "AB",           # rijrichting: "AB" | "BA" | null (logging/context)
#     "trackId": 1234,             # stabiele ByteTrack-id (dedup)
#     "speedKmh": 137.4,           # gedetecteerde snelheid
#     "maxSpeedKmh": 120,          # max op deze feed (drempel); null -> fallback config
#     "ts": 1719230000.0,          # opnametijd (unix epoch) op Krocky
#     "hls_latency_s": 6.0         # actuele HLS-buffer van deze feed; ontbreekt -> FLASH_DELAY
#   }
# Flits-moment = ts + hls_latency_s, zodat de flits samenvalt met het beeld op de schermen.
# -----------------------------------------------------------------------

artnet = StupidArtnet(ARTNET_IP, UNIVERSE, 512, ARTNET_FPS,
                      even_packet_size=True, broadcast=False)
flash_q = queue.Queue(maxsize=1)
recent = {}            # (feed, track_id) -> tijd van laatste flits (dedup)
settings = flash_settings.load()   # onveranderlijk; wordt in één keer vervangen
last_flash = 0.0       # globale laatste ECHTE flits (cooldown)
state_lock = threading.Lock()
fire_lock = threading.Lock()   # beschermt last_flash (Timer-callbacks zijn threads)
running = True
mqtt_client = None     # actieve verbinding, voor het 'geflitst'-bericht
FIRED_TOPIC = "flash/fired"


def set_safe():
    """Alles veilig uit: dimmer 0 (shutter dicht) en speed 0 (geen strobe)."""
    with state_lock:
        artnet.set_single_value(DIMMER_CH, 0)
        artnet.set_single_value(SPEED_CH, 0)


def flash_worker():
    """Voert flitsen serieel uit zodat de MQTT-callback nooit blokkeert."""
    while running:
        try:
            flash_q.get(timeout=0.5)
        except queue.Empty:
            continue
        s = settings                                         # één consistente set per flits
        with state_lock:
            artnet.set_single_value(SPEED_CH, s.flashSpeed)  # rate aan
            artnet.set_single_value(DIMMER_CH, s.flashLevel) # shutter open
        time.sleep(s.flashDuration)
        with state_lock:
            artnet.set_single_value(DIMMER_CH, 0)            # shutter dicht
            artnet.set_single_value(SPEED_CH, 0)            # rate uit (geen naloop)


def maybe_flash(d):
    """Drempel + dedup bij ontvangst; plan de flits uitgelijnd op het beeld.

    max_speed_kmh en hls_latency_s komen uit de payload (per feed),
    met de Pi-config als fallback.
    """
    now = time.time()
    window = settings.dedupWindow
    feed = d.get("feed")
    track_id = d.get("trackId")
    speed = float(d["speedKmh"])
    # max-snelheid: payload wint (mag null zijn -> dan fallback per-feed config / default)
    raw_limit = d.get("maxSpeedKmh")
    limit = float(raw_limit) if raw_limit is not None else SPEED_LIMIT_DEFAULT
    if speed <= limit:                               # onder de drempel: niks
        return
    key = (feed, track_id)
    if track_id is not None and now - recent.get(key, 0) < window:
        return                                       # zelfde auto op deze feed, niet opnieuw
    recent[key] = now
    for k in [k for k, t in recent.items() if now - t > window]:
        recent.pop(k, None)                          # oude entries opruimen
    # Flits uitlijnen op het GEBUFFERDE HLS-beeld: opnametijd (ts) + actuele HLS-latency.
    # hls_latency_s komt uit de payload (per feed, mag ontbreken); FLASH_DELAY = fallback.
    ts = d.get("ts")
    raw_off = d.get("hls_latency_s")
    offset = float(raw_off) if raw_off is not None else FLASH_DELAY
    fire_at = (ts + offset) if ts else (now + offset)
    delay = max(0.0, fire_at - now)
    loc, direction = d.get("location", "?"), d.get("direction", "?")
    print(f"GEPLAND: feed {feed} ({loc} {direction}) track {track_id} "
          f"{speed:.1f} > {limit:.0f} km/u; flits over {delay:.1f}s (hls {offset:.1f}s)",
          flush=True)
    t = threading.Timer(delay, fire_flash, args=(feed, track_id, speed))
    t.daemon = True                                  # blokkeert shutdown niet
    t.start()


def fire_flash(feed, track_id, speed):
    """Vuurt de flits op het geplande moment; cooldown (fotosensitiviteit) hier afgedwongen."""
    global last_flash
    if not running:
        return
    with fire_lock:
        now = time.time()
        if now - last_flash < settings.cooldown:     # nooit < cooldown tussen flitsen
            print(f"SKIP (cooldown): feed {feed} track {track_id}", flush=True)
            return
        last_flash = now
    # Flits uit: zelfde beslissing en timing (de bon volgt), alleen de lamp blijft donker.
    lamp = settings.flashEnabled
    print(f"{'FLITS' if lamp else 'FLITS (lamp uit)'}: feed {feed} track {track_id} {speed:.1f} km/u", flush=True)
    # De ticketprinter print op dit bericht: één bon per echte flits, op hetzelfde moment.
    c = mqtt_client
    if c is not None:
        try:
            c.publish(FIRED_TOPIC, json.dumps(
                {"feed": feed, "trackId": track_id, "speedKmh": speed, "at": now, "lamp": lamp}), qos=1)
        except Exception as e:                       # nooit de flits laten falen
            print(f"geflitst-bericht niet verstuurd: {e}", flush=True)
    if not lamp:
        return
    try:
        flash_q.put_nowait(True)
    except queue.Full:
        pass                                         # loopt al; cooldown vangt de rest


def apply_settings(client, payload):
    """Pas instellingen van de website toe; bij twijfel blijven de huidige actief."""
    global settings
    rev = None
    try:
        data = json.loads(payload)
        rev = data.get("rev") if isinstance(data, dict) else None
        new = flash_settings.parse(data)
    except ValueError as e:
        print(f"flits-instellingen geweigerd: {e}", flush=True)
        ok = False
    else:
        ok = True
        if new != settings:
            settings = new
            print(f"flits-instellingen toegepast: {new}", flush=True)
            try:
                flash_settings.save(new)
            except OSError as e:
                print(f"flits-cache niet bewaard: {e}", flush=True)
    client.publish(flash_settings.APPLIED_TOPIC,
                   json.dumps({"rev": rev, "ok": ok, "appliedAt": time.time()}), retain=True)


def on_message(client, userdata, msg):
    if msg.topic == flash_settings.TOPIC:
        apply_settings(client, msg.payload)
        return
    try:
        maybe_flash(json.loads(msg.payload))
    except (ValueError, KeyError, TypeError) as e:
        print(f"payload genegeerd ({type(e).__name__}: {e}): {msg.payload[:120]!r}",
              flush=True)


def on_connect(client, userdata, flags, rc, properties=None):
    print(f"MQTT verbonden (rc={rc}), subscribe '{MQTT_TOPIC}'", flush=True)
    client.subscribe([(MQTT_TOPIC, 0), (flash_settings.TOPIC, 1)])


def on_disconnect(client, userdata, *args):
    print("MQTT disconnect -> fail-safe naar 0", flush=True)
    set_safe()                                       # link weg -> geen blijvende flits


def shutdown(*_):
    global running
    running = False
    set_safe()
    time.sleep(3.0 / ARTNET_FPS)                     # laat een paar 0-frames vertrekken
    artnet.blackout()
    artnet.stop()


def parse_endpoints():
    """MQTT_ENDPOINTS -> [(scheme, host, port, path)]; valt terug op MQTT_HOST/PORT."""
    raw = [e.strip() for e in MQTT_ENDPOINTS.split(",") if e.strip()]
    if not raw:
        raw = [f"tcp://{MQTT_HOST}:{MQTT_PORT}"]
    out = []
    for url in raw:
        u = urlparse(url if "://" in url else f"tcp://{url}")
        scheme = u.scheme or "tcp"
        port = u.port or (443 if scheme == "wss" else 80 if scheme == "ws" else 1883)
        out.append((scheme, u.hostname, port, u.path or "/mqtt"))
    return out


def make_client(scheme, path):
    transport = "websockets" if scheme in ("ws", "wss") else "tcp"
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, transport=transport)
    if transport == "websockets":
        client.ws_set_options(path=path)
    if scheme == "wss":
        client.tls_set()
    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.on_connect = on_connect
    client.on_message = on_message
    client.on_disconnect = on_disconnect
    return client


def main():
    global mqtt_client
    atexit.register(shutdown)
    signal.signal(signal.SIGTERM, lambda *a: (shutdown(), exit(0)))
    signal.signal(signal.SIGINT, lambda *a: (shutdown(), exit(0)))

    artnet.start()
    set_safe()
    threading.Thread(target=flash_worker, daemon=True).start()

    endpoints = parse_endpoints()
    print(f"strobe_service: brokers {[f'{s}://{h}:{p}' for s, h, p, _ in endpoints]}, "
          f"drempel-fallback {SPEED_LIMIT_DEFAULT} km/u, flits-delay fallback "
          f"{FLASH_DELAY}s, Art-Net {ARTNET_IP} u{UNIVERSE}", flush=True)

    # Roteer over de endpoints tot er één verbindt; een connect-fout mag het proces
    # NOOIT laten stoppen (anders draait systemd een restart-loop en flitst er niets).
    i = 0
    while running:
        scheme, host, port, path = endpoints[i % len(endpoints)]
        i += 1
        client = make_client(scheme, path)
        mqtt_client = client
        try:
            client.connect(host, port, keepalive=30)
            client.loop_forever()                    # blokkeert tot disconnect
        except Exception as e:                       # DNS, timeout, TLS, refused...
            print(f"MQTT connect faalde op {scheme}://{host}:{port} "
                  f"({type(e).__name__}: {e})", flush=True)
        finally:
            set_safe()                               # link weg -> nooit blijvend aan
            try:
                client.disconnect()
            except Exception:
                pass
        if running and i % len(endpoints) == 0:
            time.sleep(RETRY_DELAY)                  # alle paden geprobeerd: even wachten


if __name__ == "__main__":
    main()
