"""InfluxDB-1.x-Backend der Persistenz-Lib (mini/full-Modus).

Duenne Huelle um ``influxdb.InfluxDBClient``; verhaelt sich nach aussen wie
das SQLite-Backend, sodass die Connectoren backend-agnostisch sind. Wird
nur importiert, wenn ``TSDB_BACKEND=influxdb`` — daher zieht ein nano-
CLI-Aufruf die influxdb-Dependency nicht nach.
"""
import logging
import os

from influxdb import InfluxDBClient

from . import Tsdb, ns_to_iso_us, to_ns

log = logging.getLogger(__name__)

# InfluxDB 1.x macht die Felder eines Punkts nicht atomar fuer Leser
# sichtbar: Eine Abfrage, die zeitgleich mit dem Schreiben laeuft, kann
# dB_A_min/max schon sehen, dB_A_avg aber noch nicht (auch trotz
# ``WHERE dB_A_avg > 0``). read_spl_since laesst deshalb das juengste
# Ende aus; der naechste Lauf holt es vollstaendig.
SPL_SETTLE = '10s'


class InfluxTsdb(Tsdb):
    def __init__(self, server=None, username=None, password=None,
                 database=None):
        server = server or os.getenv('INFLUXDB_SERVER', 'influxdb:8086')
        host, _, port = server.partition(':')
        self._database = database or os.getenv('INFLUXDB_DATABASE', 'dfld')
        self._client = InfluxDBClient(
            host=host, port=int(port or 8086),
            username=username or os.getenv('INFLUXDB_USERNAME'),
            password=password or os.getenv('INFLUXDB_PASSWORD'))

    def _db(self):
        self._client.switch_database(self._database)
        return self._client

    def init(self):
        databases = self._client.get_list_database()
        if not any(d['name'] == self._database for d in databases):
            log.info("creating InfluxDB database '%s'", self._database)
            self._client.create_database(self._database)
        self._client.switch_database(self._database)

    # --- Schreib-Pfad -------------------------------------------------------

    def write(self, measurement, fields, tags, ts_ns):
        self._db().write_points([{
            'measurement': measurement,
            'tags': dict(tags or {}),
            'fields': dict(fields or {}),
            'time': int(ts_ns),
        }], time_precision='n', protocol='json')

    def flush(self):
        # InfluxDB-Client schreibt je write() direkt — nichts zu flushen.
        pass

    # --- Lese-Pfad ----------------------------------------------------------

    def _query_rows(self, query):
        series = self._db().query(query).raw.get('series')
        if not series:
            return [], []
        return series[0]['columns'], series[0]['values']

    def read_spl_since(self, since_ns, limit):
        since_iso = ns_to_iso_us(since_ns)
        cols, values = self._query_rows(
            "SELECT dB_A_avg, dB_A_min, dB_A_max FROM spl "
            f"WHERE time > '{since_iso}' AND time < now() - {SPL_SETTLE} "
            "AND dB_A_avg > 0 "
            f"ORDER BY time ASC LIMIT {int(limit)}")
        out = []
        for v in values:
            d = dict(zip(cols, v))
            out.append({'ts_ns': to_ns(d['time']),
                        'dB_A_avg': d.get('dB_A_avg'),
                        'dB_A_min': d.get('dB_A_min'),
                        'dB_A_max': d.get('dB_A_max')})
        return out

    def read_range(self, measurement, columns, t_from_ns, t_to_ns):
        f_iso = ns_to_iso_us(t_from_ns)
        t_iso = ns_to_iso_us(t_to_ns)
        collist = ', '.join(columns)
        cols, values = self._query_rows(
            f"SELECT {collist} FROM {measurement} "
            f"WHERE time >= '{f_iso}' AND time < '{t_iso}' "
            f"ORDER BY time ASC")
        out = []
        for v in values:
            d = dict(zip(cols, v))
            row = {'ts_ns': to_ns(d['time'])}
            for c in columns:
                row[c] = d.get(c)
            out.append(row)
        return out

    def count(self, measurement, since_ns):
        since_iso = ns_to_iso_us(since_ns)
        field = 'dB_A_avg' if measurement == 'spl' else '*'
        try:
            _cols, values = self._query_rows(
                f"SELECT COUNT({field}) FROM {measurement} "
                f"WHERE time > '{since_iso}'")
        except Exception as e:
            log.warning('influx count failed: %s', e)
            return 0
        if not values:
            return 0
        # COUNT-Ergebnis: erste Spalte ist time, danach die count-Werte.
        return int(values[0][1]) if len(values[0]) > 1 else 0

    def newest_ts_ns(self, measurement):
        try:
            cols, values = self._query_rows(
                f"SELECT * FROM {measurement} ORDER BY time DESC LIMIT 1")
        except Exception as e:
            log.warning('influx newest_ts failed: %s', e)
            return None
        if not values:
            return None
        return to_ns(dict(zip(cols, values[0]))['time'])

    def ping(self):
        try:
            self._client.ping()
            return True
        except Exception as e:
            log.warning('influx ping failed: %s', e)
            return False

    def reset(self, measurements=None):
        for measurement in (measurements or ['spl', 'air']):
            self._db().query(f'DROP MEASUREMENT {measurement}')

    def close(self):
        try:
            self._client.close()
        except Exception:
            pass
