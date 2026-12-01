"""One JSON per measurement plus a CSV index; JSON is the full record."""
from contextlib import contextmanager
import csv
from datetime import datetime, timezone
from itertools import count
import json
import math
import os
from pathlib import Path
import re
import threading

try:
    import fcntl  # Cross-process file allocation on Kali/Linux.
except ImportError:
    fcntl = None

FIELDS = ['id', 'started_at_utc', 'test', 'source', 'destination', 'status', 'error',
          'elapsed_seconds', 'packets_sent', 'packets_received', 'loss_percent',
          'rtt_min_ms', 'rtt_avg_ms', 'rtt_max_ms', 'rtt_mdev_ms',
          'throughput_mbps', 'sender_mbps', 'receiver_bytes', 'receiver_seconds',
          'retransmits', 'udp_jitter_ms', 'udp_lost_packets', 'udp_packets',
          'udp_loss_percent', 'reached_destination', 'hop_count',
          'parameters_json', 'network_json', 'json_file', 'service_time_ms',
          'http_headers_ms', 'ftp_transfer_ms', 'response_bytes', 'service_suite_id']


def session_label(value):
    """Reject paths and keep labels portable across Kali and Windows."""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}', value):
        raise ValueError('Session label must be 1-48 letters, digits, underscores or hyphens; start with a letter or digit.')
    return value


def safe_component(value):
    return re.sub(r'[^A-Za-z0-9_-]+', '_', str(value))[:64] or 'unknown'


def route_name(test, source, destination):
    return f'{safe_component(test)}_{safe_component(source)}_to_{safe_component(destination)}'


def settings_suffix(test, parameters):
    if test == 'ping':
        settings = [('count', 'probes')]
    elif test == 'tcp':
        settings = [('seconds', 's')]
    elif test == 'udp':
        settings = [('seconds', 's'), ('offered_mbps', 'Mbps')]
    else:
        return ''
    parts = []
    for key, unit in settings:
        try:
            value = float(parameters[key])
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
        if math.isfinite(value) and value > 0:
            if unit == 'probes' and value == 1:
                unit = 'probe'
            parts.append(f'_{value:g}{unit}')
    return ''.join(parts)


def numbered(stem):
    yield stem
    for number in count(2):
        yield f'{stem}_{number}'


def new_directory(parent, stem):
    for name in numbered(stem):
        folder = parent / name
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            continue


def unused_file(directory, stem, extension):
    for name in numbered(stem):
        path = directory / (name + extension)
        if not os.path.lexists(path):
            return path


class ResultStore:
    @classmethod
    def new_session(cls, parent, label='session'):
        label = session_label(label)
        parent = Path(parent).resolve()
        parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d_%H-%M-%SZ')
        tag = '' if label in ('session', 'dashboard') else f'__label-{label}'
        store = cls(new_directory(parent, f'{stamp}_awaiting_first_test{tag}'))
        store._pending = (stamp, tag)
        return store

    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        # Only new_session owns a directory it may rename. Reopened folders are stable.
        self._pending = None

    @property
    def csv_path(self):
        return self.directory / 'measurements_summary.csv'

    @contextmanager
    def _writing(self):
        with self.lock:
            if fcntl is None:
                yield
                return
            fd = os.open(self.directory, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def _name_session(self, test, source, destination, service_suite=False):
        if self._pending is None:
            return
        stamp, tag = self._pending
        first = (f'services_from_{safe_component(source)}' if service_suite
                 else route_name(test, source, destination))
        # Reserve a fresh destination, then atomically move the metadata and directory
        # as a unit, before creating any measurement, PCAP, log or download link.
        target = new_directory(self.directory.parent, f'{stamp}_first_{first[:171]}{tag}')
        try:
            self.directory.replace(target)
        except OSError:
            target.rmdir()
            raise
        self.directory = target
        self._pending = None

    def capture_paths(self, test, source, destination, hosts):
        with self._writing():
            self._name_session(test, source, destination)
            stamp = datetime.now(timezone.utc).strftime('%H-%M-%SZ')
            stem = f'{stamp}_capture_{route_name(test, source, destination)}'
            for name in numbered(stem):
                paths = [self.directory / f'{name}_on_{safe_component(host)}.pcap' for host in hosts]
                if any(os.path.lexists(p) or os.path.lexists(p.with_suffix('.tcpdump.log')) for p in paths):
                    continue
                # The first log reserves this name for all endpoints in the capture.
                paths[0].with_suffix('.tcpdump.log').touch(exist_ok=False)
                return paths

    def save_service_summary(self, suite):
        stamp = datetime.fromisoformat(suite['started_at_utc']).astimezone(timezone.utc)
        stem = f"{stamp:%H-%M-%SZ}_services_from_{safe_component(suite['source'])}_to_server_farm"
        fields = ('test', 'source', 'destination', 'port', 'operation', 'status',
                  'service_time_ms', 'dns_answer', 'smtp_data_accepted', 'http_status',
                  'http_headers_ms', 'response_bytes', 'ftp_completion', 'ftp_transfer_ms', 'database_row',
                  'simulated_processing_ms', 'error', 'started_at_utc', 'service_suite_id', 'json_file')
        with self._writing():
            target = unused_file(self.directory, stem, '.csv')
            temporary = target.with_suffix('.csv.tmp')
            try:
                with temporary.open('w', newline='', encoding='utf-8') as fp:
                    writer = csv.DictWriter(fp, fieldnames=fields, extrasaction='ignore')
                    writer.writeheader()
                    for record in suite['results']:
                        writer.writerow({**record, **record['parameters'], **record['metrics'],
                                         'json_file': Path(record['saved_json']).name})
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
        return target.name

    def save(self, result):
        started = datetime.fromisoformat(result['started_at_utc'].replace('Z', '+00:00'))
        if started.tzinfo is None:
            raise ValueError('Measurement timestamp must include its timezone.')
        stamp = started.astimezone(timezone.utc).strftime('%H-%M-%SZ')
        test, src, dst = result['test'], result['source'], result['destination']
        params = result['parameters']
        stem = f'{stamp}_{route_name(test, src, dst)}{settings_suffix(test, params)}'
        content = json.dumps(result, indent=2, allow_nan=False) + '\n'
        row = {key: result.get(key) for key in FIELDS}
        row.update({k: v for k, v in result['metrics'].items() if k in FIELDS})
        row['parameters_json'] = json.dumps(params, allow_nan=False)
        row['service_suite_id'] = params.get('service_suite_id')
        row['network_json'] = json.dumps(result['network'], allow_nan=False)
        with self._writing():
            self._name_session(test, src, dst, service_suite=bool(row['service_suite_id']))
            target = unused_file(self.directory, stem, '.json')
            row['json_file'] = target.name
            temporary = target.with_suffix('.json.tmp')
            try:
                temporary.write_text(content, encoding='utf-8')
                with self.csv_path.open('a+', newline='', encoding='utf-8') as fp:
                    fp.seek(0)
                    header = next(csv.reader(fp), None)
                    fp.seek(0, os.SEEK_END)
                    before = fp.tell()
                    writer = csv.DictWriter(fp, fieldnames=header or FIELDS, extrasaction='ignore')
                    temporary.replace(target)
                    try:
                        if not header:
                            writer.writeheader()
                        writer.writerow(row)
                        fp.flush()
                    except (OSError, ValueError, csv.Error):
                        fp.seek(before)
                        fp.truncate()
                        target.unlink()
                        raise
            finally:
                temporary.unlink(missing_ok=True)
        return str(target)
