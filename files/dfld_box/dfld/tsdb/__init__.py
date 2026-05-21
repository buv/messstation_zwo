"""dfld.tsdb — gekapselte Persistenzschicht der Messstation Zwo.

Eine Lib, zwei Backends: InfluxDB 1.x (mini/full) und SQLite (nano),
ausgewaehlt ueber die Env-Var ``TSDB_BACKEND``. Die langlebigen
Python-Connectoren importieren das Paket in-process; die Nicht-Python-
Werkzeuge (dfld-config, dfld-status) rufen ``python -m dfld.tsdb``.

Das Paket ist bewusst import-leicht: kein paho/numpy. Das InfluxDB-Backend
wird nur bei Bedarf importiert (Lazy-Import in :func:`connect`), damit ein
CLI-Aufruf im nano-Modus nichts Ueberfluessiges laedt.
"""
import os
from datetime import datetime, timedelta, timezone

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

DEFAULT_SQLITE_PATH = '/opt/dfld/data/dfld.sqlite'


def _dt_to_ns(dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = dt - _EPOCH
    return ((delta.days * 86400 + delta.seconds) * 1_000_000
            + delta.microseconds) * 1000


def to_ns(value):
    """Zeitstempel -> int-Nanosekunden seit Epoch.

    Akzeptiert int (bereits ns), float (ns), datetime, oder ISO-8601-String
    (FORMAT_A, ``...Z``). Die ISO/datetime->ns-Umrechnung laeuft drift-frei
    ueber timedelta-Integer-Arithmetik: ``int(dt.timestamp() * 1e9)`` verloere
    durch Float-Mantissen-Quantisierung bei ~1.7e18 rund die Haelfte der
    us-Werte. Influx liefert bis zu 9 Nachkommastellen — die werden vor dem
    Parsen string-seitig auf us (6 Stellen) gekuerzt.
    """
    if isinstance(value, bool):
        raise TypeError('timestamp must not be bool')
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, datetime):
        return _dt_to_ns(value)
    s = str(value).strip()
    if s.endswith('Z'):
        base = s[:-1]
        if '.' in base:
            sec, frac = base.split('.', 1)
            base = f"{sec}.{(frac + '000000')[:6]}"
        dt = datetime.fromisoformat(base + '+00:00')
    else:
        dt = datetime.fromisoformat(s)
    return _dt_to_ns(dt)


def ns_to_iso_us(ts_ns):
    """int-ns -> ISO-8601-String mit us-Praezision und Z-Suffix (FORMAT_A)."""
    dt = _EPOCH + timedelta(microseconds=int(ts_ns) // 1000)
    return dt.strftime('%Y-%m-%dT%H:%M:%S.%f') + 'Z'


class Tsdb:
    """Backend-agnostische Schnittstelle zur Persistenz.

    Schreib-Pfad ``write``/``flush`` nutzen die Connectoren; die Lese-Methoden
    sind purpose-built fuer genau die Zugriffsformen der vier tsdb-Connectoren
    — bewusst keine generische Query-Schicht.
    """

    def init(self):
        """Datenbank/Schema idempotent anlegen."""
        raise NotImplementedError

    def write(self, measurement, fields, tags, ts_ns):
        """Einen Punkt schreiben (ggf. gepuffert — siehe ``flush``)."""
        raise NotImplementedError

    def flush(self):
        """Gepufferte Schreibvorgaenge festschreiben."""
        raise NotImplementedError

    def read_spl_since(self, since_ns, limit):
        """spl-Zeilen mit ts > since_ns, dB_A_avg > 0, aufsteigend, max limit.

        Rueckgabe: Liste von dicts ``{'ts_ns', 'dB_A_avg', 'dB_A_min',
        'dB_A_max'}`` — fuer tsdb2http.
        """
        raise NotImplementedError

    def read_range(self, measurement, columns, t_from_ns, t_to_ns):
        """Rohzeilen eines Measurements im Halb-offenen Zeitfenster.

        ``[t_from_ns, t_to_ns)``, aufsteigend. Rueckgabe: Liste von dicts
        ``{'ts_ns', <col>...}`` — fuer tsdb2ftp und tsdb2osm.
        """
        raise NotImplementedError

    def count(self, measurement, since_ns):
        """Anzahl Punkte eines Measurements mit ts > since_ns."""
        raise NotImplementedError

    def newest_ts_ns(self, measurement):
        """Juengster Zeitstempel (ns) eines Measurements, oder None."""
        raise NotImplementedError

    def ping(self):
        """True, wenn die Persistenz erreichbar ist."""
        raise NotImplementedError

    def reset(self, measurements=None):
        """Alle Daten der genannten (bzw. der Default-) Measurements loeschen."""
        raise NotImplementedError

    def close(self):
        """Verbindung schliessen (flusht zuvor)."""
        raise NotImplementedError

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def connect(backend=None, path=None, **kw):
    """Backend-Instanz erzeugen.

    backend: ``influxdb`` | ``sqlite``; Default aus Env ``TSDB_BACKEND``,
    sonst ``influxdb`` (damit mini/full unveraendert bleiben).
    path: SQLite-Datei; Default aus Env ``TSDB_PATH``.
    """
    backend = (backend or os.getenv('TSDB_BACKEND', 'influxdb')).lower()
    if backend == 'sqlite':
        from .sqlite import SqliteTsdb
        return SqliteTsdb(path or os.getenv('TSDB_PATH', DEFAULT_SQLITE_PATH))
    if backend == 'influxdb':
        from .influx import InfluxTsdb
        return InfluxTsdb(**kw)
    raise ValueError(f'unknown TSDB_BACKEND: {backend!r}')
