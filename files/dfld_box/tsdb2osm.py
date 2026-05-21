#!/usr/bin/env python3
"""
tsdb2osm.py - Transfer aggregated InfluxDB data to openSenseMap

This script reads data from InfluxDB, aggregates it over a configurable interval,
and sends it to the openSenseMap API via HTTP POST.

Environment Variables:
    TSDB_BACKEND: persistence backend (influxdb|sqlite); the dfld.tsdb lib
                  reads the backend-specific connection details itself
                  (INFLUXDB_* for influxdb, TSDB_PATH for sqlite)
    OSM_STATION_ID: 12 byte hex ID of the openSenseMap station/account
    OSM_SENSORS: Comma-separated list of sensor configurations
                 Format: sensor_id:db_name:measurement:column_name:aggr_mode,...
                 Example: 5f8e9a1b2c3d4e5f6a7b8c9d:noise_db:noise_measurement:dB_A_avg:log
                 aggr_mode: "lin" for linear aggregation, "log" for logarithmic aggregation
    OSM_API_KEY: 32 byte hex value of the API token
    OSM_INTERVAL: Time in seconds between aggregation jobs (default: 300)
    OSM_API_URL: Base URL for openSenseMap API (default: https://api.opensensemap.org)
    TZ: Timezone (default: UTC)
    LOG_LEVEL: Logging level (default: INFO)
"""

import os
import sys
import time
import json
import logging
import datetime
import math
from typing import List, Dict, Optional, Tuple

import pytz
import requests

from dfld.tsdb import connect, to_ns

# Configure logging
level = os.environ.get('LOG_LEVEL', 'INFO').upper()
logging.basicConfig(format='%(asctime)s - %(levelname)s:%(message)s', level=level)

# Required environment variables. TSDB connection details (InfluxDB host or
# SQLite path) are read by the dfld.tsdb lib itself.
REQUIRED_ENV_VARS = [
    'OSM_STATION_ID',
    'OSM_SENSORS',
    'OSM_API_KEY'
]

# Optional environment variables with defaults
OSM_INTERVAL = int(os.environ.get('OSM_INTERVAL', '300'))
OSM_API_URL = os.environ.get('OSM_API_URL', 'https://api.opensensemap.org')
TZ = os.environ.get('TZ', 'UTC')


def validate_environment():
    """Validate that all required environment variables are set."""
    missing_env = [var for var in REQUIRED_ENV_VARS if var not in os.environ]
    if missing_env:
        logging.error('Following environment variables not set: %s', missing_env)
        sys.exit(1)


def parse_sensor_config(sensor_config_str: str) -> List[Dict[str, str]]:
    """
    Parse sensor configuration string into list of sensor dictionaries.
    
    Args:
        sensor_config_str: Comma-separated list of sensor configurations
                          Format: sensor_id:db_name:measurement:column_name:aggr_mode,...
    
    Returns:
        List of dictionaries with keys: sensor_id, database, measurement, column, aggr_mode
    """
    sensors = []
    for config in sensor_config_str.split(','):
        config = config.strip()
        if not config:
            continue
        
        parts = config.split(':')
        if len(parts) != 5:
            logging.error('Invalid sensor configuration: %s (expected format: sensor_id:db_name:measurement:column_name:aggr_mode)', config)
            continue
        
        sensor_id, database, measurement, column, aggr_mode = parts
        aggr_mode = aggr_mode.strip().lower()
        
        if aggr_mode not in ['lin', 'log']:
            logging.error('Invalid aggr_mode "%s" for sensor %s (must be "lin" or "log")', aggr_mode, sensor_id)
            continue
        
        sensors.append({
            'sensor_id': sensor_id.strip(),
            'database': database.strip(),
            'measurement': measurement.strip(),
            'column': column.strip(),
            'aggr_mode': aggr_mode
        })
    
    if not sensors:
        logging.error('No valid sensor configurations found')
        sys.exit(1)
    
    return sensors


def delogarithmize(value: float) -> float:
    """
    Convert logarithmic dB value to linear scale.
    
    Args:
        value: Value in dB
    
    Returns:
        Linear value
    """
    return math.pow(10, value / 10.0)


def logarithmize(value: float) -> float:
    """
    Convert linear value to logarithmic dB scale.
    
    Args:
        value: Linear value
    
    Returns:
        Value in dB
    """
    if value <= 0:
        return 0
    return 10.0 * math.log10(value)


def aggregate_data(tsdb, sensor_config: Dict[str, str], interval_seconds: int) -> Optional[float]:
    """
    Query the tsdb for data in the last interval and aggregate per aggr_mode.

    The aggregation runs client-side here (delogarithmize → mean → logarithmize
    for "log"), so it is backend-agnostic. The `database` field of the sensor
    config is informational only — the dfld.tsdb lib uses the one configured
    TSDB (DFLD OSM sensors read SPL from the `dfld` database).

    Args:
        tsdb: an open dfld.tsdb backend instance
        sensor_config: dict with sensor_id, database, measurement, column, aggr_mode
        interval_seconds: time interval in seconds to query

    Returns:
        Aggregated value or None on error
    """
    try:
        now = datetime.datetime.now(pytz.utc)
        start_time = now - datetime.timedelta(seconds=interval_seconds)

        measurement = sensor_config['measurement']
        column = sensor_config['column']
        aggr_mode = sensor_config['aggr_mode']

        rows = tsdb.read_range(measurement, [column],
                               to_ns(start_time), to_ns(now))
        values = [float(r[column]) for r in rows if r.get(column) is not None]

        if not values:
            logging.warning('No data found for sensor %s in last %d seconds (measurement: %s, column: %s)',
                          sensor_config['sensor_id'], interval_seconds,
                          measurement, column)
            return None

        logging.debug('Found %d values for sensor %s (aggr_mode: %s)', len(values), sensor_config['sensor_id'], aggr_mode)

        # Aggregate based on mode
        if aggr_mode == 'log':
            # Logarithmic aggregation: delogarithmize → mean → logarithmize
            linear_values = [delogarithmize(v) for v in values]
            mean_linear = sum(linear_values) / len(linear_values)
            result_value = logarithmize(mean_linear)
        else:  # aggr_mode == 'lin'
            # Linear aggregation: simple arithmetic mean
            result_value = sum(values) / len(values)
        logging.debug(f"Aggregated value for sensor {sensor_config['sensor_id']}: {result_value:.2f} dB ({aggr_mode} mode, from {len(values)} samples)")

        return result_value

    except Exception as e:
        logging.error('Error aggregating data for sensor %s: %s', sensor_config['sensor_id'], e)
        return None


def send_to_opensensemap(station_id: str, sensor_id: str, value: float, api_key: str) -> bool:
    """
    Send measurement value to openSenseMap via HTTP POST.
    
    Args:
        station_id: openSenseMap station ID (12 byte hex)
        sensor_id: openSenseMap sensor ID (12 byte hex)
        value: Measurement value to send
        api_key: API key for authentication
    
    Returns:
        True if successful, False otherwise
    """
    url = f"{OSM_API_URL}/boxes/{station_id}/{sensor_id}"
    
    headers = {
        'Content-Type': 'application/json',
        'Host': 'ingress.opensensemap.org',
        'Authorization': api_key,
        'Connection': 'close'
    }
    
    payload = {
        'value': f"{value:.1f}"
    }
    
    try:
        logging.debug(f'Sending to openSenseMap: {url}, payload: {payload}')
        
        response = requests.post(url, headers=headers, json=payload, timeout=30)
        
        if response.status_code == 200 or response.status_code == 201:
            logging.info('Successfully sent value %.2f to sensor %s', value, sensor_id)
            return True
        else:
            logging.error('Failed to send data: HTTP %d - %s', response.status_code, response.text)
            return False
            
    except requests.exceptions.RequestException as e:
        logging.error('HTTP request failed: %s', e)
        return False


def process_sensors():
    """Process all configured sensors: aggregate data and send to openSenseMap."""
    station_id = os.environ['OSM_STATION_ID']
    api_key = os.environ['OSM_API_KEY']
    
    sensor_configs = parse_sensor_config(os.environ['OSM_SENSORS'])

    logging.debug('Processing %d sensor(s) with interval %d seconds', len(sensor_configs), OSM_INTERVAL)

    tsdb = connect()
    try:
        for sensor_config in sensor_configs:
            try:
                # Aggregate data from the tsdb
                aggregated_value = aggregate_data(tsdb, sensor_config, OSM_INTERVAL)

                if aggregated_value is not None:
                    # Send to openSenseMap
                    send_to_opensensemap(
                        station_id,
                        sensor_config['sensor_id'],
                        aggregated_value,
                        api_key
                    )
                else:
                    logging.warning('Skipping sensor %s - no data available', sensor_config['sensor_id'])

            except Exception as e:
                logging.error('Error processing sensor %s: %s', sensor_config['sensor_id'], e)
    finally:
        tsdb.close()


def main():
    """Main entry point."""
    validate_environment()
    
    logging.info('Starting tsdb2osm.py')
    logging.info('Station ID: %s', os.environ['OSM_STATION_ID'])
    logging.info('Interval: %d seconds', OSM_INTERVAL)
    logging.info('API URL: %s', OSM_API_URL)
    logging.info('Timezone: %s', TZ)
    
    # Initial delay to wait for system startup
    logging.info('Waiting 60 seconds for system startup...')
    time.sleep(60)
    
    # Main loop
    while True:
        t0 = datetime.datetime.now(pytz.timezone(TZ))
        try:
            process_sensors()
        except Exception as e:
            logging.error('Error in main loop: %s', e)
        
        logging.debug('Sleeping for %d seconds...', OSM_INTERVAL)
        sleeping_time = OSM_INTERVAL - (datetime.datetime.now(pytz.timezone(TZ)) - t0).total_seconds()
        time.sleep(sleeping_time if sleeping_time > 0 else 0)


if __name__ == '__main__':
    main()
