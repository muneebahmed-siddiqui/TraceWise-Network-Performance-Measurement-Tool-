#!/usr/bin/env python3
"""Start the local NPS Flask dashboard and its owned Mininet topology."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from werkzeug.serving import make_server
from dashboard import create_app
from packet_capture import CapturingEngine as MeasurementEngine
from result_store import ResultStore, session_label


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session', type=session_label, default='dashboard')
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parent / 'results')
    parser.add_argument('--port', type=int, default=5000)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error('Port must be 1024–65535.')
    from topology import EnterpriseNetwork, preflight, setLogLevel
    lab, server, lock = EnterpriseNetwork(), None, None
    try:
        preflight()
        missing = [name for name in ('iperf3', 'traceroute', 'ss') if not shutil.which(name)]
        if missing:
            raise RuntimeError('Missing tools: ' + ', '.join(missing))
        lock = open('/run/nps-part1.lock', 'w')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Exit the existing topology or measurement session first.')
        store = ResultStore.new_session(args.output, args.session)
        version = subprocess.run(['iperf3', '--version'], capture_output=True, text=True, check=True, timeout=5)
        (store.directory / 'session.json').write_text(json.dumps({
            'created_at_utc': datetime.now(timezone.utc).isoformat(),
            'session_label': args.session, 'filename_timezone': 'UTC',
            'summary_csv': store.csv_path.name, 'interface': 'flask',
            'iperf3_version': version.stdout.strip()}, indent=2) + '\n')
        engine = MeasurementEngine(lab, store)
        app = create_app(lab, engine, args.output, args.port)
        # One main-thread server: Mininet operations never overlap or move into
        # request threads. No reloader, debugger, or second topology process.
        server = make_server('127.0.0.1', args.port, app, threaded=False)
        setLogLevel('info')
        lab.start()
        print(f'\nOpen http://127.0.0.1:{args.port} in your Kali browser.', flush=True)
        print(f'Results: {store.directory}\nStop with Ctrl+C in this terminal.', flush=True)
        server.serve_forever()
        return 0
    except KeyboardInterrupt:
        print('\nStopping dashboard and its network...')
        return 0
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1
    finally:
        if server is not None:
            server.server_close()
        try:
            lab.stop()
        finally:
            if lock is not None:
                lock.close()

if __name__ == '__main__':
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    sys.exit(main())
