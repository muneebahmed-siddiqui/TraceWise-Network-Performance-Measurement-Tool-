"""Application transactions run inside the selected Mininet source and server."""
import argparse
import asyncio
import ftplib
import http.client
from http.server import HTTPServer, SimpleHTTPRequestHandler
from functools import partial
import json
from pathlib import Path
import smtplib
import socket
import socketserver
import sys
import time

from config import ENDPOINTS


SERVICES = {
    'dns':  {'host': 'dns',  'port': 53,   'label': 'DNS lookup', 'operation': 'A web.lab.'},
    'smtp': {'host': 'mail', 'port': 25,   'label': 'SMTP transaction', 'operation': 'Send one local test message'},
    'http': {'host': 'web',  'port': 80,   'label': 'HTTP response', 'operation': 'GET /index.html'},
    'ftp':  {'host': 'ftp',  'port': 21,   'label': 'FTP download', 'operation': 'Anonymous RETR file.bin (5 MiB)'},
    'db':   {'host': 'db',   'port': 3306, 'label': 'Database query (simulated)', 'operation': 'SELECT 1 over a lab TCP service'},
}
FILE_BYTES = 5 * 1024 * 1024
INDEX = b'<!doctype html><title>TraceWise</title><p>Enterprise web server</p>\n'
TIMEOUT = 8


def server_command(name, ip, port, directory):
    if name == 'dns':
        return ['dnsmasq', '--keep-in-foreground', '--conf-file=/dev/null',
                '--no-resolv', '--no-hosts', '--local=/lab/', '--bind-interfaces',
                '--pid-file=', '--log-facility=-', f'--listen-address={ip}', f'--port={port}',
                *[f"--host-record={host}.lab,{ep['ip']}" for host, ep in ENDPOINTS.items()
                  if ep['lan'] == 'servers']]
    return [sys.executable, str(Path(__file__).resolve()), 'serve', name, ip, str(port), directory]


def probe_command(name, ip, port):
    return [sys.executable, str(Path(__file__).resolve()), 'probe', name, ip, str(port)]


class QueryHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(TIMEOUT)
        if self.rfile.readline(128) == b'SELECT 1\n':
            time.sleep(0.002)
            self.wfile.write(b'ROW 1\n')


class QueryServer(socketserver.TCPServer):
    allow_reuse_address = True


async def serve_mail(ip, port):
    from aiosmtpd.handlers import Sink
    from aiosmtpd.smtp import SMTP
    loop = asyncio.get_running_loop()
    server = await loop.create_server(
        lambda: SMTP(Sink(), hostname='mail.lab', data_size_limit=16384, timeout=TIMEOUT),
        ip, port)
    async with server:
        await server.serve_forever()


def serve(name, ip, port, directory):
    if name == 'smtp':
        asyncio.run(serve_mail(ip, port))
    elif name == 'db':
        with QueryServer((ip, port), QueryHandler) as server:
            server.serve_forever()
    elif name in ('http', 'ftp'):
        # Mininet hosts share a filesystem. Only expose this transaction's directory.
        root = Path(directory)
        with (root / 'file.bin').open('wb') as fp:
            fp.truncate(FILE_BYTES)
        if name == 'http':
            (root / 'index.html').write_bytes(INDEX)
            handler = partial(SimpleHTTPRequestHandler, directory=str(root))
            with HTTPServer((ip, port), handler) as server:
                server.serve_forever()
        else:
            from pyftpdlib.authorizers import DummyAuthorizer
            from pyftpdlib.handlers import FTPHandler
            from pyftpdlib.servers import FTPServer
            auth = DummyAuthorizer()
            auth.add_anonymous(str(root), perm='elr')
            FTPHandler.authorizer = auth
            server = FTPServer((ip, port), FTPHandler)
            try:
                server.serve_forever()
            finally:
                server.close_all()
    else:
        raise ValueError('DNS is served by dnsmasq.')


def run_probe(name, ip, port):
    # Import and prepare clients before starting the source-side transaction clock.
    if name == 'dns':
        import dns.exception
        import dns.message
        import dns.query
        import dns.rcode
        import dns.rdatatype
        question = dns.message.make_query('web.lab.', 'A')
        started = time.perf_counter()
        try:
            reply = dns.query.udp(question, ip, port=port, timeout=TIMEOUT)
        except dns.exception.DNSException as error:
            raise ValueError(f'DNS lookup failed: {error}') from error
        finished = time.perf_counter()
        answers = {item.address for rr in reply.answer
                   if rr.name == question.question[0].name and rr.rdtype == dns.rdatatype.A
                   for item in rr}
        if reply.rcode() != dns.rcode.NOERROR or answers != {ENDPOINTS['web']['ip']}:
            raise ValueError(f'Unexpected DNS reply: {dns.rcode.to_text(reply.rcode())}, {sorted(answers)}')
        metrics = {'dns_name': 'web.lab.', 'dns_answer': answers.pop()}
    elif name == 'http':
        conn = http.client.HTTPConnection(ip, port, timeout=TIMEOUT)
        try:
            started = time.perf_counter()
            conn.request('GET', '/index.html')
            response = conn.getresponse()
            headers_at = time.perf_counter()
            body = response.read(len(INDEX) + 1)
            finished = time.perf_counter()
            if response.status != 200 or body != INDEX:
                raise ValueError(f'Unexpected HTTP response (status {response.status}, {len(body)} bytes).')
            metrics = {'http_status': response.status, 'response_bytes': len(body),
                       'http_headers_ms': round((headers_at - started) * 1000, 3)}
        finally:
            conn.close()
    elif name == 'smtp':
        message = 'From: probe@office.lab\r\nTo: inbox@mail.lab\r\nSubject: TraceWise\r\n\r\nLab probe.\r\n'
        started = time.perf_counter()
        with smtplib.SMTP(ip, port, local_hostname='probe.lab', timeout=TIMEOUT) as mail:
            refused = mail.sendmail('probe@office.lab', ['inbox@mail.lab'], message)
            finished = time.perf_counter()
            if refused:
                raise ValueError('The lab mail server refused the recipient.')
        metrics = {'smtp_recipient': 'inbox@mail.lab', 'smtp_data_accepted': True}
    elif name == 'ftp':
        received = 0
        def count_block(block):
            nonlocal received
            received += len(block)
            if received > FILE_BYTES:
                raise ValueError('Unexpected FTP payload size.')
        ftp = ftplib.FTP(timeout=TIMEOUT)
        try:
            started = time.perf_counter()
            ftp.connect(ip, port)
            ftp.login()
            transfer_started = time.perf_counter()
            reply = ftp.retrbinary('RETR file.bin', count_block, blocksize=65536)
            finished = time.perf_counter()
            if not reply.startswith('226') or received != FILE_BYTES:
                raise ValueError(f'Incomplete FTP transfer ({reply}, {received} bytes).')
            ftp.quit()
        finally:
            ftp.close()
        metrics = {'response_bytes': received, 'ftp_completion': reply[:3],
                   'ftp_transfer_ms': round((finished - transfer_started) * 1000, 3)}
    elif name == 'db':
        started = time.perf_counter()
        with socket.create_connection((ip, port), timeout=TIMEOUT) as client:
            client.sendall(b'SELECT 1\n')
            with client.makefile('rb') as stream:
                row = stream.readline(128)
            finished = time.perf_counter()
        if row != b'ROW 1\n':
            raise ValueError('Unexpected row from the simulated database.')
        metrics = {'database_row': 'ROW 1', 'simulated_processing_ms': 2}
    else:
        raise ValueError('Unknown application test.')
    metrics['service_time_ms'] = round((finished - started) * 1000, 3)
    return metrics


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('serve', 'probe'))
    parser.add_argument('service', choices=SERVICES)
    parser.add_argument('ip')
    parser.add_argument('port', type=int)
    parser.add_argument('directory', nargs='?')
    args = parser.parse_args()
    try:
        if args.action == 'serve':
            serve(args.service, args.ip, args.port, args.directory)
        else:
            print(json.dumps(run_probe(args.service, args.ip, args.port), allow_nan=False))
    except (ImportError, OSError, ValueError, EOFError, ftplib.Error,
            http.client.HTTPException) as error:
        sys.exit(str(error) or type(error).__name__)
