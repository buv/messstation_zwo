#!/usr/bin/env python3
import json
import os
import signal
import sys
import time
import logging
from types import SimpleNamespace
from paho.mqtt import client as mqtt

from dfld.tsdb import connect, to_ns

# Derive module name for MQTT client ID base
MODULE_NAME = os.path.basename(__file__).replace('.py', '')


def main():
    # create config tuple from environment variables
    config = SimpleNamespace(**{
        "log_level": os.getenv("LOG_LEVEL", "INFO").upper(),
        "mqtt_server": os.getenv("MQTT_SERVER", "mqtt:1883"),
        "topic": os.getenv("MQTT_TOPIC", "dfld/sensors/#"),
        "qos": int(os.getenv("MQTT_QOS", 0)),
        "keepalive": int(os.getenv("MQTT_KEEPALIVE", 60)),
        "client_id": f"{MODULE_NAME}-{os.getpid()}",
        "tsdb_backend": os.getenv("TSDB_BACKEND", "influxdb"),
    })

    logging.basicConfig(format='%(asctime)s - %(levelname)s:%(message)s', level=config.log_level)
    logging.info(f"Configuration: {config}")

    # Persistenz-Lib: Backend (influxdb / sqlite) wird per TSDB_BACKEND
    # gewaehlt — die Connector-Logik bleibt backend-agnostisch.
    #
    # Retry-Loop statt sys.exit: bei parallelem `docker compose up` startet
    # mqtt2tsdb haeufig bevor influxdb seine HTTP-API antwortet. Frueher gab
    # es dann sys.exit(1) + Container-Restart-Spirale. Jetzt: 5s warten,
    # max 60x (= 5 Minuten). Beim SQLite-Backend ist ping() sofort true.
    tsdb = connect()
    for attempt in range(60):
        logging.info(f"Connecting to TSDB ({config.tsdb_backend})...")
        if tsdb.ping():
            logging.info("Connected to TSDB.")
            break
        logging.warning(f"TSDB not ready yet (attempt {attempt + 1}/60)")
        time.sleep(5)
    else:
        logging.error("Gave up after 5 minutes; container will exit and be restarted.")
        sys.exit(1)

    tsdb.init()

    # MQTT-Client für MQTT v3.1.1 über TCP, paho-mqtt 2.x callback-API V2.
    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"mqtt2tsdb-{os.getpid()}",
        clean_session=True,
        protocol=mqtt.MQTTv311,
        transport="tcp",  # explizit TCP (kein WebSocket)
    )
    client.user_data_set(config)

    # Automatisches Reconnect mit Backoff
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    # keys to transfer as tags
    tag_keys = ["source"]

    # Callback: Verbindung hergestellt → Topic abonnieren
    def on_connect(cli, userdata, flags, reason_code, properties):
        rc = reason_code.value if hasattr(reason_code, 'value') else reason_code
        status = "ok" if rc == 0 else f"rc={rc}"
        logging.info(f"Connected: {status}, flags={flags}")
        if rc == 0:
            res = cli.subscribe(userdata.topic, qos=userdata.qos)
            logging.info(f"Subscribe {userdata.topic} QoS={userdata.qos}: {res}")

    # Callback: Nachricht empfangen
    def on_message(cli, userdata, msg):
        topic = msg.topic
        payload = msg.payload
        logging.debug(f"Message received on topic '{topic}': {payload}")

        # Versuche JSON-Payload zu parsen
        try:
            data = json.loads(payload)
            if isinstance(data, dict):
                ts = int(time.time() * 1e9)  # Fallback: aktueller Zeitstempel in Nanosekunden
                if "ts" in data:
                    # FORMAT_A: ts ist ISO-8601-String mit μs-Praezision
                    # (z.B. "2026-05-10T12:30:00.779682Z"). to_ns() akzeptiert
                    # auch int-ns (backwards-compat fuer nahtlosen Roll-out)
                    # und rechnet drift-frei via Integer-Arithmetik um.
                    ts = to_ns(data.pop("ts"))
                # move tag keys to separate dict
                tags = {k: str(data[k]) for k in tag_keys if k in data}
                for k in tags.keys():
                    del data[k]

                measurement = topic.split('/')[-1]  # letzter Teil des Topics
                tsdb.write(measurement, data, tags, ts)
                logging.debug(f"Data written to TSDB: {measurement} {data} @ {ts}")
            else:
                logging.warning(f"Received JSON is not a dict: {data}")
        except json.JSONDecodeError:
            logging.warning(f"Failed to decode JSON from payload: {payload}")
        except Exception as e:
            logging.error(f"Error processing message: {e}")

    # Callback: Verbindung verloren/geschlossen
    def on_disconnect(cli, userdata, disconnect_flags, reason_code, properties):
        rc = reason_code.value if hasattr(reason_code, 'value') else reason_code
        # rc != 0 → ungewollte Trennung; paho versucht Reconnect (connect_async + loop_start)
        if rc != 0:
            logging.info(f"Disconnected unexpectedly (rc={rc}), will reconnect…")
        else:
            logging.info("Disconnected.")

    client.on_connect = on_connect
    client.on_message = on_message
    client.on_disconnect = on_disconnect

    # Sauberes Beenden via Signal (Strg+C, SIGTERM)
    stop = {"flag": False}
    def handle_sig(*_):
        stop["flag"] = True
        logging.info("Stopping…")
        client.disconnect()

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    # Nicht-blockierender Connect: erlaubt Auto-Reconnect
    try:
        host, port = config.mqtt_server.split(":")
        port = int(port)
        client.connect_async(host, port, keepalive=config.keepalive)
        client.loop_start()
        # Hauptschleife: Warten bis Stop. Alle TSDB-Zugriffe laufen im
        # paho-loop-Thread (on_message); der zeitbasierte Flush des
        # SQLite-Backends greift bei 1-Hz-Strom mit jeder Nachricht.
        while not stop["flag"]:
            time.sleep(0.2)
    finally:
        # Loop sauber stoppen (joint den paho-Thread), dann restliche
        # gepufferte Punkte festschreiben — close() ist hier wieder
        # ausschliesslich im Main-Thread.
        client.loop_stop()
        tsdb.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
