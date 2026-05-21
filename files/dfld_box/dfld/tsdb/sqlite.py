"""SQLite-Backend der Persistenz-Lib (nano-Modus).

Ein einzelnes, unbegrenzt wachsendes lokales Archiv. SQLite-Inserts sind
B-Baum-Index-Inserts (O(log n) unabhaengig vom Zeitstempel) — kein
Compaction-Thrash wie bei InfluxDBs TSM-Engine bei verstreuten Zeitstempeln.
Kein Prune, kein VACUUM: ohne Deletes entstehen keine freien Pages.
"""
import logging
import sqlite3
import time

from . import Tsdb

log = logging.getLogger(__name__)

# Vordefinierte Tabellen — von init() angelegt, damit das Schema schon vor
# dem ersten Datenpunkt existiert. Weitere Measurements legt write() bei
# Bedarf dynamisch an (schemaless wie InfluxDB).
_PREDEF = {
    'spl': ['dB_A_avg', 'dB_A_min', 'dB_A_max'],
    'air': ['temperature', 'pressure', 'humidity'],
}

# Schreib-Batching: bei einem Backfill-Schwung werden viele Punkte in eine
# Transaktion gebuendelt; im 1-Hz-Normalbetrieb committet faktisch jeder
# Punkt einzeln (1 Commit/s ist unkritisch).
_FLUSH_ROWS = 200
_FLUSH_SECS = 1.0


def _ident(name):
    """SQL-Identifier defensiv pruefen — Tabellen-/Spaltennamen stammen aus
    MQTT-Topics bzw. JSON-Keys und duerfen nie ungeprueft in SQL landen."""
    s = str(name)
    if not s or not all(c.isalnum() or c in '_.-' for c in s):
        raise ValueError(f'unsafe SQL identifier: {name!r}')
    return s


class SqliteTsdb(Tsdb):
    def __init__(self, path):
        self.path = path
        self._conn = None
        self._pending = []          # [(measurement, cols, values), ...]
        self._pending_since = 0.0
        self._known = {}            # measurement -> set(spaltennamen)

    # --- Verbindung / Schema ------------------------------------------------

    def _connect(self):
        if self._conn is None:
            # check_same_thread=False: mqtt2tsdb legt die Verbindung im
            # Main-Thread an (init), nutzt sie dann im paho-loop-Thread
            # (write) und schliesst sie wieder im Main-Thread (close).
            # Diese Phasen sind durch loop_start()/loop_stop() strikt
            # serialisiert — es gibt keinen echt nebenlaeufigen Zugriff.
            self._conn = sqlite3.connect(
                self.path, timeout=30.0, check_same_thread=False)
            self._conn.execute('PRAGMA journal_mode=WAL')
            self._conn.execute('PRAGMA synchronous=NORMAL')
            self._conn.execute('PRAGMA busy_timeout=30000')
        return self._conn

    def _columns(self, measurement):
        """Bekannte Spalten eines Measurements (aus Cache bzw. PRAGMA)."""
        m = _ident(measurement)
        if m not in self._known:
            rows = self._connect().execute(
                f'PRAGMA table_info("{m}")').fetchall()
            self._known[m] = {r[1] for r in rows} if rows else None
        return self._known[m]

    def _ensure_table(self, measurement, field_cols, tag_cols):
        """Tabelle + Spalten idempotent anlegen (CREATE / ALTER ADD COLUMN)."""
        m = _ident(measurement)
        conn = self._connect()
        have = self._columns(m)
        if have is None:
            conn.execute(
                f'CREATE TABLE IF NOT EXISTS "{m}" ('
                f' ts_ns INTEGER NOT NULL,'
                f' source TEXT NOT NULL DEFAULT \'\','
                f' PRIMARY KEY (ts_ns, source)'
                f') WITHOUT ROWID')
            have = {'ts_ns', 'source'}
            self._known[m] = have
        for col in list(field_cols) + list(tag_cols):
            c = _ident(col)
            if c not in have:
                typ = 'TEXT' if col in tag_cols else 'REAL'
                conn.execute(f'ALTER TABLE "{m}" ADD COLUMN "{c}" {typ}')
                have.add(c)
        return m

    def init(self):
        conn = self._connect()
        for measurement, cols in _PREDEF.items():
            self._ensure_table(measurement, cols, [])
        conn.commit()

    # --- Schreib-Pfad -------------------------------------------------------

    def write(self, measurement, fields, tags, ts_ns):
        fields = dict(fields or {})
        tags = dict(tags or {})
        source = str(tags.pop('source', ''))
        other_tags = {k: str(v) for k, v in tags.items()}
        self._ensure_table(measurement, list(fields), list(other_tags))
        cols = ['ts_ns', 'source'] + list(fields) + list(other_tags)
        vals = ([int(ts_ns), source]
                + list(fields.values()) + list(other_tags.values()))
        self._pending.append((measurement, cols, vals))
        if not self._pending_since:
            self._pending_since = time.monotonic()
        if (len(self._pending) >= _FLUSH_ROWS
                or time.monotonic() - self._pending_since >= _FLUSH_SECS):
            self.flush()

    def flush(self):
        if not self._pending:
            return
        conn = self._connect()
        for measurement, cols, vals in self._pending:
            m = _ident(measurement)
            qcols = ','.join(f'"{_ident(c)}"' for c in cols)
            placeholders = ','.join('?' * len(cols))
            # Feld-Merge bei Kollision (ts_ns, source) — wie InfluxDBs
            # Punkt-Merge: nur die Nicht-PK-Spalten aktualisieren.
            upd = ','.join(f'"{_ident(c)}"=excluded."{_ident(c)}"'
                           for c in cols if c not in ('ts_ns', 'source'))
            if upd:
                sql = (f'INSERT INTO "{m}" ({qcols}) VALUES ({placeholders}) '
                       f'ON CONFLICT(ts_ns,source) DO UPDATE SET {upd}')
            else:
                sql = (f'INSERT INTO "{m}" ({qcols}) VALUES ({placeholders}) '
                       f'ON CONFLICT(ts_ns,source) DO NOTHING')
            conn.execute(sql, vals)
        conn.commit()
        self._pending.clear()
        self._pending_since = 0.0

    # --- Lese-Pfad ----------------------------------------------------------

    def read_spl_since(self, since_ns, limit):
        try:
            rows = self._connect().execute(
                'SELECT ts_ns, dB_A_avg, dB_A_min, dB_A_max FROM spl '
                'WHERE ts_ns > ? AND dB_A_avg > 0 '
                'ORDER BY ts_ns ASC LIMIT ?',
                (int(since_ns), int(limit))).fetchall()
        except sqlite3.OperationalError:
            return []
        return [{'ts_ns': r[0], 'dB_A_avg': r[1],
                 'dB_A_min': r[2], 'dB_A_max': r[3]} for r in rows]

    def read_range(self, measurement, columns, t_from_ns, t_to_ns):
        m = _ident(measurement)
        qcols = ','.join(f'"{_ident(c)}"' for c in columns)
        try:
            rows = self._connect().execute(
                f'SELECT ts_ns,{qcols} FROM "{m}" '
                f'WHERE ts_ns >= ? AND ts_ns < ? ORDER BY ts_ns ASC',
                (int(t_from_ns), int(t_to_ns))).fetchall()
        except sqlite3.OperationalError:
            return []
        out = []
        for r in rows:
            row = {'ts_ns': r[0]}
            for i, c in enumerate(columns):
                row[c] = r[i + 1]
            out.append(row)
        return out

    def count(self, measurement, since_ns):
        m = _ident(measurement)
        try:
            return self._connect().execute(
                f'SELECT COUNT(*) FROM "{m}" WHERE ts_ns > ?',
                (int(since_ns),)).fetchone()[0]
        except sqlite3.OperationalError:
            return 0

    def newest_ts_ns(self, measurement):
        m = _ident(measurement)
        try:
            return self._connect().execute(
                f'SELECT MAX(ts_ns) FROM "{m}"').fetchone()[0]
        except sqlite3.OperationalError:
            return None

    def ping(self):
        try:
            self._connect().execute('SELECT 1')
            return True
        except Exception as e:
            log.warning('sqlite ping failed: %s', e)
            return False

    def reset(self, measurements=None):
        conn = self._connect()
        self._pending.clear()
        self._pending_since = 0.0
        for measurement in (measurements or list(_PREDEF)):
            m = _ident(measurement)
            try:
                conn.execute(f'DELETE FROM "{m}"')
            except sqlite3.OperationalError:
                pass
        conn.commit()

    def close(self):
        try:
            self.flush()
        finally:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
