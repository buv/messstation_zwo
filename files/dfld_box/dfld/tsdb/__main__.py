"""CLI der Persistenz-Lib:  python -m dfld.tsdb <command>

Damit auch die Nicht-Python-Werkzeuge (dfld-config in Bash, dfld-status in
Go) ihre Persistenz-Zugriffe durch dieselbe Lib leiten — ein Code-Pfad zur
Datenbank.

Befehle:
  init             Datenbank/Schema idempotent anlegen
  status [--json]  Ping + spl-Count (5 min / 1 h) + juengster Zeitstempel
  reset --confirm  alle spl/air-Daten loeschen (destruktiv)
"""
import argparse
import json
import sys
import time

from . import connect, ns_to_iso_us


def _ago_ns(seconds):
    return int((time.time() - seconds) * 1e9)


def _cmd_init(args, db):
    db.init()
    print('ok')
    return 0


def _cmd_status(args, db):
    newest = db.newest_ts_ns('spl')
    snap = {
        'backend': args.backend,
        'ping': db.ping(),
        'spl_1m': db.count('spl', _ago_ns(60)),
        'spl_5m': db.count('spl', _ago_ns(5 * 60)),
        'spl_1h': db.count('spl', _ago_ns(3600)),
        'newest_ts': ns_to_iso_us(newest) if newest else None,
    }
    if args.json:
        print(json.dumps(snap))
    else:
        for key, value in snap.items():
            print(f'{key}: {value}')
    return 0


def _cmd_reset(args, db):
    # Destruktiv — der Aufrufer (dfld-config) holt die Bestaetigung des
    # Operators per whiptail ein und gibt sie hier als --confirm weiter.
    if not args.confirm:
        print('refusing to reset without --confirm', file=sys.stderr)
        return 2
    db.reset()
    print('ok')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m dfld.tsdb')
    parser.add_argument('--backend', default=None,
                        help='influxdb|sqlite (Default: $TSDB_BACKEND)')
    parser.add_argument('--path', default=None,
                        help='SQLite-Datei (Default: $TSDB_PATH)')
    sub = parser.add_subparsers(dest='command', required=True)

    sub.add_parser('init', help='Datenbank/Schema anlegen')

    p_status = sub.add_parser('status', help='Status-Snapshot ausgeben')
    p_status.add_argument('--json', action='store_true',
                          help='Ausgabe als JSON (fuer dfld-status)')

    p_reset = sub.add_parser('reset', help='spl/air-Daten loeschen')
    p_reset.add_argument('--confirm', action='store_true',
                         help='Bestaetigung — ohne dieses Flag passiert nichts')

    args = parser.parse_args(argv)

    handlers = {'init': _cmd_init, 'status': _cmd_status, 'reset': _cmd_reset}
    try:
        db = connect(backend=args.backend, path=args.path)
    except Exception as e:
        print(f'tsdb connect failed: {e}', file=sys.stderr)
        return 1
    # backend-Name fuer die status-Ausgabe nachreichen
    args.backend = type(db).__name__.replace('Tsdb', '').lower()
    try:
        return handlers[args.command](args, db)
    except Exception as e:
        print(f'tsdb {args.command} failed: {e}', file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == '__main__':
    sys.exit(main())
