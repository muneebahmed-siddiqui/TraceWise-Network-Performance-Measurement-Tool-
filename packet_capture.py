"""Owned tcpdump captures and independent source-side ICMP validation."""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from decimal import Decimal
from config import ENDPOINTS
from measurements import MeasurementEngine, bounded

class Capture:
    def __init__(self, node, interface, path, expression):
        self.node, self.interface, self.path = node, interface, Path(path)
        self.expression = expression
        self.process = self.handle = None
        self.log = self.path.with_suffix('.tcpdump.log')
        self.early_exit = False

    def start(self):
        self.handle = self.log.open('w')
        # -Z root avoids tcpdump dropping to a user unable to write a sudo-owned
        # session directory. This child exists only for the selected test.
        argv = ['tcpdump', '--immediate-mode', '-n', '-U', '-s', '0', '-B', '4096', '-Z', 'root',
                '-i', self.interface, '-w', str(self.path), self.expression]
        self.process = self.node.popen(argv, stdout=subprocess.DEVNULL,
                                       stderr=self.handle, env=dict(os.environ, LC_ALL='C'))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError('tcpdump startup failed: ' + self.log.read_text())
            if 'listening on ' in self.log.read_text():
                return
            time.sleep(.05)
        raise RuntimeError('tcpdump did not report readiness within 5 seconds.')

    def stop(self):
        forced = False
        if self.process is not None:
            self.early_exit = self.process.poll() is not None
            if not self.early_exit:
                self.process.send_signal(signal.SIGINT)
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    forced = True
                    self.process.kill()
                    self.process.wait(timeout=3)
        if self.handle:
            self.handle.close()
        log = self.log.read_text() if self.log.exists() else ''
        drops = re.search(r'(\d+) packets dropped by kernel', log)
        captured = re.search(r'(\d+) packets captured', log)
        filtered = re.search(r'(\d+) packets received by filter', log)
        return {'interface': self.interface, 'pcap': self.path.name,
                'packets_captured': int(captured[1]) if captured else None,
                'packets_received_by_filter': int(filtered[1]) if filtered else None,
                'immediate_mode': True,
                'log': self.log.name, 'kernel_drops': int(drops[1]) if drops else None,
                'early_exit': self.early_exit, 'forced_stop': forced,
                'returncode': self.process.returncode if self.process else None}


def ping_packets(rows, source_ip, destination_ip):
    requests, replies = {}, {}
    duplicates = 0
    for row in rows:
        if len(row) != 6:
            continue
        stamp, src, dst, kind, ident, sequence = row
        if not ident or not sequence:
            continue
        key = (ident, sequence)
        if kind == '8' and src == source_ip and dst == destination_ip:
            requests.setdefault(key, Decimal(stamp))
        elif kind == '0' and src == destination_ip and dst == source_ip:
            duplicates += key in replies
            replies.setdefault(key, Decimal(stamp))
    rtts = [float((replies[k]-t)*1000) for k,t in requests.items()
            if k in replies and replies[k] >= t]
    sent, received = len(requests), len(rtts)
    return {'packets_sent': sent, 'packets_received': received,
            'loss_percent': 100*(sent-received)/sent if sent else None,
            'rtt_min_ms': min(rtts) if rtts else None,
            'rtt_avg_ms': sum(rtts)/len(rtts) if rtts else None,
            'rtt_max_ms': max(rtts) if rtts else None,
            'duplicate_replies': duplicates}


def validate_ping(path, result, capture):
    command = ['tshark', '-n', '-r', str(path), '-Y', 'icmp.type == 8 || icmp.type == 0',
               '-T', 'fields', '-E', 'occurrence=f']
    for field in ('frame.time_epoch','ip.src','ip.dst','icmp.type','icmp.ident','icmp.seq'):
        command.extend(['-e',field])
    output = subprocess.run(command, capture_output=True, text=True, timeout=30,
                            env=dict(os.environ, LC_ALL='C'))
    if output.returncode:
        raise RuntimeError(output.stderr.strip())
    metrics = ping_packets([line.split('\t') for line in output.stdout.splitlines()],
                           result['source_ip'], result['destination_ip'])
    measured = result['metrics']
    reasons = []
    if capture['kernel_drops'] != 0 or capture['early_exit'] or capture['forced_stop'] or capture['returncode'] != 0:
        reasons.append('Capture completion/drop counters are not clean.')
    counts_match = all(metrics[k] == measured.get(k) for k in ('packets_sent','packets_received'))
    if metrics['packets_sent'] != measured.get('packets_sent'):
        reasons.append('Captured request count differs from ping sent count; capture coverage is incomplete or includes unrelated traffic.')
    delta = (abs(metrics['rtt_avg_ms']-measured['rtt_avg_ms'])
             if metrics['rtt_avg_ms'] is not None and measured.get('rtt_avg_ms') is not None else None)
    if not metrics['packets_sent']:
        reasons.append('No echo requests captured.')
    if metrics['duplicate_replies']:
        reasons.append('Duplicate replies require manual review.')
    if result['status'] not in ('success','no_reply'):
        reasons.append('Measurement did not complete normally.')
    status = ('inconclusive' if reasons else
              'pass' if counts_match and (delta is None or delta <= 2.0) else 'review')
    return {'status': status, 'method': 'Source-interface request/reply timestamps matched by ICMP identifier and sequence',
            'capture_metrics': metrics, 'counts_match': counts_match,
            'average_rtt_difference_ms': delta, 'rtt_tolerance_ms': 2.0,
            'notes': reasons + ['Capture RTT and ping RTT use different timestamp points; 2 ms is a comparison tolerance, not an accuracy guarantee.']}


class CapturingEngine(MeasurementEngine):
    def measure(self, test, source, destination, *, capture=False, **kwargs):
        if not isinstance(capture, bool):
            raise ValueError('Capture must be true or false.')
        if not capture:
            return super().measure(test, source, destination, **kwargs)
        if test not in ('ping','tcp','udp'):
            raise ValueError('Packet capture supports ping, TCP and UDP. Run traceroute without capture.')
        if source not in ENDPOINTS or destination not in ENDPOINTS or source == destination:
            raise ValueError('Choose two different endpoint hosts.')
        import shutil
        for tool in ('tcpdump','tshark'):
            if not shutil.which(tool):
                raise ValueError('Install tcpdump and tshark before enabling capture.')
        if test == 'ping':
            bounded(kwargs.get('count',20),1,100,'Capture ping count',True)
        else:
            bounded(kwargs.get('seconds',10),1,30,'Capture duration',True)
        if self.store is None:
            raise RuntimeError('Capture requires a result store.')
        with self.lock:
            a,b = ENDPOINTS[source]['ip'],ENDPOINTS[destination]['ip']
            expression = f'host {a} and host {b} and ' + ('icmp' if test=='ping' else 'port 5201')
            hosts = [source] if test=='ping' else [source,destination]
            paths = self.store.capture_paths(test, source, destination, hosts)
            captures = [Capture(self.lab.net[host], host + '-eth0', path, expression)
                        for host, path in zip(hosts, paths)]
            started, info = [], []
            try:
                for item in captures:
                    started.append(item)
                    item.start()
                result = super().measure(test, source, destination, **kwargs)
            finally:
                # Allow already-arriving endpoint packets to be consumed before
                # SIGINT. Immediate mode avoids libpcap batching; -U flushes output.
                if started:
                    time.sleep(0.5)
                for item in reversed(started):
                    info.insert(0,item.stop())
            result['packet_capture'] = {'files':info, 'filter':expression,
                'note':'Endpoint captures; PCAP byte rate is not automatically equivalent to iPerf application goodput.'}
            if test == 'ping':
                try:
                    result['capture_validation'] = validate_ping(captures[0].path,result,info[0])
                except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as exc:
                    result['capture_validation'] = {'status':'inconclusive','error':str(exc)}
            else:
                result['capture_validation'] = {'status':'manual_review_required',
                    'note':'Compare endpoint PCAPs in Wireshark; automatic TCP/UDP loss and goodput validation is not implemented.'}
            target = Path(result['saved_json'])
            document = {k:v for k,v in result.items() if k != 'saved_json'}
            temporary = target.with_suffix('.json.tmp')
            temporary.write_text(json.dumps(document,indent=2,allow_nan=False)+'\n')
            temporary.replace(target)
            return result
