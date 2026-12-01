#!/usr/bin/env python3
"""Run Part 2 using your existing corrected topology.py and config.py."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import platform
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys

from config import ENDPOINTS
from measurements import MeasurementEngine
from service_probes import SERVICES
from result_store import ResultStore, session_label
from topology import EnterpriseNetwork, EnterpriseCLI, preflight, setLogLevel


def display(result):
    print(f"\n{result['test'].upper()} {result['source']} -> {result['destination']} "
          f"[{result['status']}]")
    if result['error']:
        print('Error:', result['error'])
    for key, value in result['metrics'].items():
        if key == 'hops':
            for hop in value:
                print(f"  hop {hop['ttl']}: {hop['ip'] or '*'} "
                      f"RTT={hop['rtt_ms']} ms {' '.join(hop['annotations'])}")
        else:
            print(f'  {key}: {value}')
    print('Saved:', result.get('saved_json', 'not saved'))


class MeasurementCLI(EnterpriseCLI):
    def __init__(self, lab, engine):
        self.engine = engine
        self.last_result = None
        super().__init__(lab)

    def perform(self, test, source, destination, **kwargs):
        print(f'Running {test}: {source} -> {destination} ...', flush=True)
        result = self.engine.measure(test, source, destination, **kwargs)
        self.last_result = result
        display(result)
        return result

    def do_measure(self, line):
        """measure ping SRC DST [COUNT]
measure trace SRC DST
measure tcp SRC DST [SECONDS]
measure udp SRC DST [SECONDS] [OFFERED_MBPS]
measure dns|smtp|http|ftp|db SRC SERVICE_HOST
Example: measure udp pc0 web 10 5"""
        try:
            args = shlex.split(line)
            if len(args) < 3:
                raise ValueError(self.do_measure.__doc__)
            test, source, destination, *options = args
            params = {}
            if test == 'ping' and len(options) <= 1:
                if options:
                    params['count'] = options[0]
            elif (test == 'trace' or test in SERVICES) and not options:
                pass
            elif test == 'tcp' and len(options) <= 1:
                if options:
                    params['seconds'] = options[0]
            elif test == 'udp' and len(options) <= 2:
                if options:
                    params['seconds'] = options[0]
                if len(options) == 2:
                    params['rate_mbps'] = options[1]
            else:
                raise ValueError(self.do_measure.__doc__)
            self.perform(test, source, destination, **params)
        except KeyboardInterrupt:
            print('\nTest cancelled; owned processes stopped. Cancellation saved if storage was available.')
        except (ValueError, RuntimeError, OSError) as exc:
            print(f'ERROR: {exc}')

    def do_suite(self, line):
        """suite SRC DST: ping, trace, TCP and UDP sequentially (default UDP offered rate 5 Mbps)."""
        try:
            args = shlex.split(line)
            if len(args) != 2:
                raise ValueError(self.do_suite.__doc__)
            for test in ('ping', 'trace', 'tcp', 'udp'):
                self.perform(test, *args)
        except KeyboardInterrupt:
            print('\nSuite stopped; completed measurements remain saved.')
        except (ValueError, RuntimeError, OSError) as exc:
            print(f'ERROR: {exc}')

    def do_services(self, line):
        """services SRC runs all five application transactions from one PC."""
        try:
            source = line.strip()
            suite = self.engine.measure_services(source)
            for result in suite['results']:
                display(result)
            self.last_result = suite['results'][-1]
            print('Service summary:', self.engine.store.directory / suite['csv_file'])
        except KeyboardInterrupt:
            print('Service run stopped. Completed records are in the session folder.')
        except (ValueError, RuntimeError, OSError) as exc:
            print(f'ERROR: {exc}')

    def do_batch(self, line):
        """batch ping [COUNT]: 150 directed PC-to-PC/PC-to-server pairs; default count=5.
Ctrl+C stops the batch. Completed results remain saved."""
        try:
            args = shlex.split(line)
            if not args or args[0] != 'ping' or len(args) > 2:
                raise ValueError(self.do_batch.__doc__)
            count = args[1] if len(args) == 2 else 5
            pairs = [(a, b) for a in ENDPOINTS if a.startswith('pc')
                     for b in ENDPOINTS if a != b]
            print(f'Running {len(pairs)} directed pairs sequentially. Allow several minutes.')
            for index, (src, dst) in enumerate(pairs, 1):
                print(f'Pair {index}/{len(pairs)}')
                self.perform('ping', src, dst, count=count)
        except KeyboardInterrupt:
            print('\nBatch stopped; completed measurements remain saved.')
        except (ValueError, RuntimeError, OSError) as exc:
            print(f'ERROR: {exc}')

    def do_wan(self, line):
        """wan show | down LINK | up LINK | set LINK MBPS DELAY_MS LOSS_PCT | reset"""
        with self.engine.lock:
            super().do_wan(line)

    def do_results(self, _line):
        """Print the current session's results directory and CSV filename."""
        print(self.engine.store.directory)
        print(self.engine.store.csv_path)

    def do_last(self, _line):
        """Display the latest measurement again."""
        if self.last_result:
            display(self.last_result)
        else:
            print('No measurements yet.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--smoke-test', action='store_true',
                        help='Run four short baseline tests, save results, exit.')
    parser.add_argument('--session', type=session_label, default='session',
                        help='Folder label, e.g. baseline or link_failure (default: session).')
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parent / 'results',
                        help='Parent directory for a new session folder.')
    args = parser.parse_args()
    lab = EnterpriseNetwork()
    lock = None
    try:
        preflight()
        missing = [tool for tool in ('iperf3', 'traceroute', 'ss') if not shutil.which(tool)]
        if missing:
            raise RuntimeError('Missing: ' + ', '.join(missing) +
                               '. Install iperf3 traceroute iproute2 with apt.')
        lock = open('/run/nps-part1.lock', 'w')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Exit the existing topology.py session before starting Part 2.')
        store = ResultStore.new_session(args.output, args.session)
        version = subprocess.run(['iperf3', '--version'], capture_output=True, text=True,
                                 check=True, timeout=5)
        (store.directory / 'session.json').write_text(json.dumps({
            'created_at_utc': datetime.now(timezone.utc).isoformat(),
            'session_label': args.session,
            'filename_timezone': 'UTC',
            'summary_csv': store.csv_path.name,
            'python': sys.version, 'platform': platform.platform(),
            'iperf3_version': version.stdout.strip(),
            'note': 'New network per launch; no application servers except temporary iPerf3 receivers.'
        }, indent=2) + '\n', encoding='utf-8')
        setLogLevel('info')
        lab.start()
        engine = MeasurementEngine(lab, store)
        print('\nPart 2 ready. Results:', store.directory)
        if args.smoke_test:
            passed = True
            for test in ('ping', 'trace', 'tcp', 'udp'):
                print(f'Running {test} smoke test ...', flush=True)
                result = engine.measure(test, 'pc0', 'web', count=5, seconds=3, rate_mbps=5)
                display(result)
                passed = result['status'] == 'success' and passed
            print('\nMEASUREMENT SMOKE TEST ' + ('PASS' if passed else 'FAIL'))
            return 0 if passed else 1
        print('Try: measure ping pc0 web 20 | suite pc0 web | help measure | results | exit')
        MeasurementCLI(lab, engine)
        return 0
    except KeyboardInterrupt:
        print('\nInterrupted; cleaning up.')
        return 130
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1
    finally:
        try:
            lab.stop()
        finally:
            if lock is not None:
                lock.close()


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    sys.exit(main())
