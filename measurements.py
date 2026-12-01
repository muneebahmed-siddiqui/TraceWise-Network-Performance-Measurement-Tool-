"""Importable sequential measurement engine. Does not print or build a topology."""
from contextlib import contextmanager
import copy
from datetime import datetime, timezone
import json
import math
import os
import subprocess
import tempfile
import threading
import time
import uuid

from config import ENDPOINTS
from measurement_parsers import ParseError, parse_ping, parse_trace, parse_iperf
from service_probes import SERVICES, probe_command, server_command


def stop_process(process):
    """Only stop a process that this engine owns; never use pkill."""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)


def execute(node, argv, timeout):
    """Argument-list execution in the selected node's network namespace."""
    # Node.popen already uses mnexec -d to detach. Creating a session here
    # makes mnexec fork, so Popen would track the exited parent, not our tool.
    process = node.popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, env=dict(os.environ, LC_ALL='C'))
    timed_out = False
    try:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            stdout, stderr = process.communicate(timeout=3)
        return {'argv': list(argv), 'returncode': process.returncode,
                'stdout': stdout, 'stderr': stderr, 'timed_out': timed_out}
    finally:
        stop_process(process)


def require_ok(command):
    if command['timed_out']:
        raise RuntimeError('Command exceeded its time limit.')
    if command['returncode'] != 0:
        raise RuntimeError(command['stderr'].strip() or command['stdout'].strip()
                           or f"Command exited with code {command['returncode']}")


def bounded(value, low, high, label, integer=False):
    if isinstance(value, bool):
        raise ValueError(f'{label} must be numeric.')
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError(f'{label} must be numeric.')
    if not math.isfinite(result) or not low <= result <= high:
        raise ValueError(f'{label} must be {low}–{high}.')
    if integer and result != int(result):
        raise ValueError(f'{label} must be an integer.')
    return int(result) if integer else result


class MeasurementEngine:
    def __init__(self, lab, store=None, executor=execute):
        self.lab = lab
        self.store = store
        self.executor = executor
        self.lock = threading.RLock()

    def _command(self, node, argv, timeout, result):
        output = self.executor(node, argv, timeout)
        result['raw']['commands'].append(output)
        return output

    @contextmanager
    def _listener(self, destination, result, argv, port, name, udp=False):
        node = self.lab.net[destination]
        # Readiness checks stay in the destination namespace and generate no traffic.
        protocol = 'UDP' if udp else 'TCP'
        probe = ['ss', '-H', '-lun' if udp else '-ltn', f'sport = :{port}']
        check = self._command(node, probe, 3, result)
        require_ok(check)
        if check['stdout'].strip():
            raise RuntimeError(f'{destination}: {protocol} port {port} already in use.')
        result['raw']['server_argv'] = argv
        with tempfile.TemporaryFile(mode='w+t', encoding='utf-8') as log:
            # Let Mininet manage the session so this PID remains the server PID.
            process = node.popen(argv, stdout=log, stderr=subprocess.STDOUT,
                                 env=dict(os.environ, LC_ALL='C'))
            try:
                deadline = time.monotonic() + 5
                while True:
                    if process.poll() is not None:
                        log.seek(0)
                        reason = log.read().strip()
                        raise RuntimeError(f'{name} server exited during startup. {reason[-500:]}')
                    check = self._command(node, probe, 3, result)
                    require_ok(check)
                    if check['stdout'].strip() and process.poll() is None:
                        break
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f'{name} server did not start listening within 5 seconds.')
                    time.sleep(0.1)
                yield
            finally:
                stop_process(process)
                log.seek(0)
                result['raw']['server_log'] = log.read()

    def _service(self, result):
        name, ip, dest = result['test'], result['destination_ip'], result['destination']
        port = SERVICES[name]['port']
        with tempfile.TemporaryDirectory(prefix='tracewise-service-') as directory:
            argv = server_command(name, ip, port, directory)
            with self._listener(dest, result, argv, port, name.upper(), udp=name == 'dns'):
                output = self._command(self.lab.net[result['source']], probe_command(name, ip, port),
                                       120 if name == 'ftp' else 30, result)
                require_ok(output)
                return json.loads(output['stdout'])

    def measure_services(self, source):
        """Measure the five fixed transactions from one PC under the same WAN state."""
        if not isinstance(source, str) or source not in ENDPOINTS or ENDPOINTS[source]['lan'] == 'servers':
            raise ValueError('Choose an office or branch PC for the five-service run.')
        with self.lock:
            if self.lab.net is None:
                raise RuntimeError('Start the topology before measuring.')
            suite = {'id': uuid.uuid4().hex, 'source': source,
                     'started_at_utc': datetime.now(timezone.utc).isoformat(),
                     'results': [], 'session': None, 'csv_file': None}
            for name, spec in SERVICES.items():
                result = self.measure(name, source, spec['host'], service_suite_id=suite['id'])
                suite['results'].append(result)
            if self.store:
                suite['session'] = self.store.directory.name
                suite['csv_file'] = self.store.save_service_summary(suite)
            return suite

    def measure(self, test, source, destination, *, count=20, seconds=10, rate_mbps=5,
                service_suite_id=None):
        """Return a structured result; persist successes, partial results and errors.

        Validation errors raise ValueError before launching a command. Missing
        replies are a valid ping observation with status no_reply, not fake RTT=0.
        UDP rate is offered load, while throughput_mbps is receiver throughput.
        """
        if test not in ('ping', 'trace', 'tcp', 'udp') and test not in SERVICES:
            raise ValueError('Choose a supported measurement.')
        if source not in ENDPOINTS or destination not in ENDPOINTS:
            raise ValueError('Choose endpoint names such as pc0, pc5, web, backup.')
        if source == destination:
            raise ValueError('Source and destination must differ.')
        parameters = {}
        if test in SERVICES:
            spec = SERVICES[test]
            if destination != spec['host']:
                raise ValueError(f"{spec['label']} runs on {spec['host']}.")
            parameters = {'port': spec['port'], 'operation': spec['operation'],
                          'timing': 'Inside the source process, from request or connect to verified response'}
        elif test == 'ping':
            parameters = {'count': bounded(count, 1, 1000, 'Count', True),
                          'interval_seconds': 0.2, 'payload_bytes': 56,
                          'reply_timeout_seconds': 2}
        elif test == 'trace':
            parameters = {'max_hops': 8, 'probes_per_hop': 1, 'wait_seconds': 1,
                          'method': 'icmp', 'numeric': True}
        else:
            parameters = {'seconds': bounded(seconds, 1, 120, 'Duration', True),
                          'omit_seconds': 1, 'streams': 1, 'port': 5201,
                          'direction': 'source_to_destination'}
            if test == 'udp':
                parameters.update(offered_mbps=bounded(rate_mbps, 0.1, 100, 'UDP offered rate'),
                                  datagram_bytes=1200)
        if service_suite_id is not None:
            parameters['service_suite_id'] = service_suite_id
        with self.lock:
            if self.lab.net is None:
                raise RuntimeError('Start the topology before measuring.')
            result = {'schema_version': 1, 'id': uuid.uuid4().hex,
                      'started_at_utc': datetime.now(timezone.utc).isoformat(),
                      'test': test, 'source': source, 'destination': destination,
                      'source_ip': ENDPOINTS[source]['ip'],
                      'destination_ip': ENDPOINTS[destination]['ip'],
                      'parameters': parameters,
                      'network': {'wan': copy.deepcopy(self.lab.shapes),
                                  'shaping_policy': copy.deepcopy(
                                      getattr(self.lab, 'shaping_policy', None)),
                                  'down_links': sorted(self.lab.down)},
                      'status': 'error', 'error': None, 'metrics': {},
                      'raw': {'commands': []}}
            started = time.monotonic()
            interrupted = False
            try:
                node = self.lab.net[source]
                ip = result['destination_ip']
                if test in SERVICES:
                    result['metrics'] = self._service(result)
                    result['status'] = 'success'
                elif test == 'ping':
                    # Use the Python watchdog only: ping -w combined with -c
                    # can keep sending until COUNT replies arrive under loss.
                    deadline = math.ceil(parameters['count'] * 0.2 + 5)
                    output = self._command(node, ['ping', '-4', '-n', '-c', str(parameters['count']),
                        '-i', '0.2', '-s', '56', '-W', '2', ip],
                        deadline + 3, result)
                    if output['timed_out'] or output['returncode'] not in (0, 1):
                        require_ok(output)
                    result['metrics'] = parse_ping(output['stdout'])
                    result['status'] = 'success' if result['metrics']['packets_received'] else 'no_reply'
                elif test == 'trace':
                    output = self._command(node, ['traceroute', '-4', '-n', '-I', '-m', '8',
                                                 '-w', '1', '-q', '1', ip], 15, result)
                    require_ok(output)
                    result['metrics'] = parse_trace(output['stdout'], ip)
                    result['status'] = 'success' if result['metrics']['reached_destination'] else 'incomplete'
                else:
                    server_argv = ['iperf3', '-s', '-J', '-B', ip, '-p', '5201']
                    with self._listener(destination, result, server_argv, 5201, 'iPerf3'):
                        argv = ['iperf3', '-4', '-c', ip, '-B', result['source_ip'], '-p', '5201',
                                '-t', str(parameters['seconds']), '-O', '1', '-P', '1',
                                '-J', '--get-server-output', '--connect-timeout', '5000']
                        if test == 'udp':
                            argv += ['-u', '-b', f"{parameters['offered_mbps']:g}M", '-l', '1200']
                        output = self._command(node, argv, parameters['seconds'] + 20, result)
                        if output['timed_out']:
                            require_ok(output)
                        # Parse JSON error fields before considering the return code.
                        metrics = parse_iperf(output['stdout'], test)
                        require_ok(output)
                        result['metrics'] = metrics
                        result['status'] = 'success'
            except KeyboardInterrupt:
                result['status'] = 'cancelled'
                result['error'] = 'Cancelled by user.'
                interrupted = True
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                result['status'] = 'error'
                result['error'] = str(exc)
            result['elapsed_seconds'] = round(time.monotonic() - started, 6)
            if self.store:
                # Storage failures propagate instead of falsely claiming a save.
                result_path = self.store.save(result)
                result['saved_json'] = result_path
            if interrupted:
                raise KeyboardInterrupt
            return result
