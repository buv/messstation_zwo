"""dfld — Box-internes Paket der Messstation Zwo.

Die Re-Exports der schwergewichtigen Module (DataSource/DataSink ziehen
paho/numpy/smbus3/luma nach) laufen via PEP-562-``__getattr__`` lazy:
``import dfld`` bzw. ``python -m dfld.tsdb`` bleibt dadurch billig und laedt
nur, was tatsaechlich verwendet wird. ``from dfld import X`` funktioniert
unveraendert — die Aufloesung passiert beim ersten Attributzugriff.
"""
import importlib

_LAZY = {
    'DataSink': '.DataSink',
    'MqttDataSink': '.DataSink',
    'SSD1306DataSink': '.DataSink',
    'DataSource': '.DataSource',
    'AkModulDataSource': '.DataSource',
    'Bme280DataSource': '.DataSource',
    'DNMSDataSource': '.DataSource',
    'DNMSi2cDataSource': '.DataSource',
    'UdpDataSource': '.DataSource',
    'MqttDataSource': '.DataSource',
    'EventLoop': '.EventLoop',
    'LiveView': '.LiveView',
    'calc_crc': '.util',
    'obfuscate_string': '.util',
    'deobfuscate_string': '.util',
}


def __getattr__(name):
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(target, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY))
