# Installationsvariante `nano`

`nano` ist eine dritte Ausbaustufe der Messstation Zwo neben `mini` und
`full`. Sie verzichtet vollständig auf Docker: mosquitto läuft als natives
Paket, die Python-Connectoren als native systemd-Services in einem venv, und
als Persistenz dient eine lokale SQLite-Datei statt InfluxDB.

## Motivation

Auf einem Raspberry Pi Zero 2W (512 MB) ist die container-basierte Variante
grenzwertig. Der diagnostizierte Engpass ist **nicht** die Schreibrate (1 Hz),
sondern die **Streuung der Zeitstempel** beim Schreiben: Backfill nach
Netzausfall, Migrationsimporte, Sensor-Uhrdrift. InfluxDB 1.x (TSM-Engine) ist
auf Append nahe „jetzt" optimiert — verstreute Zeitstempel verteilen die
Schreibvorgänge über viele Shards/TSM-Dateien, die Compaction muss viele
Dateien anfassen, das erzeugt CPU-/IO-/RAM-Spitzen bis zum Swap-Thrash.

SQLite hat keine Compaction: ein Insert ist ein B-Baum-Index-Insert,
O(log n) unabhängig davon, wo in der Zeit der Zeitstempel liegt. Dazu entfällt
der dauerhafte Overhead des Docker-Daemons und das Bauen/Ziehen von
Container-Images bei der Installation.

## Abgrenzung zu `mini` / `full`

| | `mini` | `full` | `nano` |
|---|---|---|---|
| Docker | ja | ja | **nein** |
| Broker | mosquitto-Container | mosquitto-Container | natives `mosquitto`-Paket |
| Persistenz | InfluxDB 1.x | InfluxDB 1.x | **SQLite** (`/opt/dfld/data/dfld.sqlite`) |
| Connectoren | Container | Container | native systemd-Services |
| Grafana | nein | ja | nein |
| ADS-B / Flyover | nein | ja | nein |
| Zielhardware | Pi Zero 2W | Pi 4+ | Pi Zero 2W |

`mini` und `full` bleiben unverändert bestehen. `nano` ist rein additiv.

## Installation

```bash
./install_messstation.sh --mode nano <IP>
```

Übersprungen werden die Rollen `geerlingguy.docker`, `build-images` und
`configure-grafana`; statt `deploy_container` läuft die Rolle `deploy_native`.

## Architektur im nano-Modus

- **mosquitto** — natives Paket, lauscht nur auf `127.0.0.1:1883`
  (`/etc/mosquitto/conf.d/dfld.conf`).
- **venv** unter `/opt/dfld/venv`, Anwendungscode unter `/opt/dfld/app`,
  Abhängigkeiten aus `requirements-nano.txt` (ohne `influxdb`-Client).
- **Connectoren** als `dfld-<name>.service`, gebündelt im Sammel-Target
  `dfld-nano.target` (beim Boot aktiv). Welche Connectoren laufen, leitet
  `deploy_native` aus `dfld.yml` ab (analog zur Container-Variante).
- **Pre-Check** `dfld-nano-precheck.service` — prüft den Freeze-Marker
  (`/boot/firmware/dfld-freeze`) und validiert `dfld.yml`, bevor die
  Connectoren starten.
- **Config-Reload** — `dfld-nano-reload.path` überwacht `dfld.yml`;
  bei Änderung werden `dfld_user.env` neu erzeugt und `dfld-nano.target`
  neu gestartet.
- **Persistenz** — die Lib `dfld.tsdb` kapselt alle DB-Zugriffe. Sie hat
  zwei Backends (InfluxDB für `mini`/`full`, SQLite für `nano`), gewählt
  über `TSDB_BACKEND`. Schema und CLI (`python -m dfld.tsdb`) leben in
  der Lib.

## Werkzeuge

`dfld-config` und `dfld-status` funktionieren in allen drei Modi. Sie
erkennen den Modus über den Marker `/opt/dfld/deployment-mode`:

- `dfld-status` zeigt im nano-Modus den Status der systemd-Services
  (statt Docker-Container), liest Logs über `journalctl` und den
  SPL-Zählerstand über `python -m dfld.tsdb status`.
- `dfld-config` steuert im nano-Modus `dfld-nano.target` (Freeze
  setzen/lösen) und setzt die TSDB über `python -m dfld.tsdb reset` zurück.

## Datenhaltung — bewusste Entscheidungen

- **Unbegrenztes lokales Archiv.** Die SQLite-Datei wächst ohne
  Rolling-Fenster (Parität zum heutigen InfluxDB `dfld`, das ebenfalls keine
  Retention hat). 10 Jahre `spl` bei 1 Hz ≈ 315 Mio. Zeilen ≈ ~15 GB —
  passt auf die 64/128-GB-Karten der Stationen. Kein Prune, kein `VACUUM`.
- **Endurance-SD-Karte empfohlen.** Eine über Jahre wachsende Einzel-Datei
  auf einer Consumer-SD-Karte ist ein Haltbarkeitsrisiko. Die kanonische
  Datenkopie liegt im DFLD-Backend; lokal ist es Archiv/Backfill-Puffer.
- **Kein lokales Grafana.** Auswertung läuft über das DFLD-Backend.

## Rust — notierte Zukunftsoption

Ein Wechsel der Connectoren auf Rust wurde erwogen und **nicht** umgesetzt:
der diagnostizierte Engpass ist die Storage-Engine, nicht die Sprache —
SQLite behebt ihn sprachunabhängig. Rust würde primär RAM je Prozess und
Installationskosten senken; das rechtfertigt aktuell keinen mehrwöchigen
Rewrite samt zweitem Sprach-Stack. Falls nach Messung auf echter Hardware
der Idle-RAM weiterhin das Problem ist, wäre der saubere Rust-Kandidat ein
einzelner zusammengelegter nano-Agent.
