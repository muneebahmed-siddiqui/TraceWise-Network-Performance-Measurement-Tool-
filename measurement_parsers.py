"""Pure parsers: no Mininet dependency. Units are explicit in field names."""
import ipaddress
import json
import math
import re


class ParseError(ValueError):
    pass


def number(value, name, minimum=0):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParseError(f'Missing/invalid numeric field: {name}')
    if not math.isfinite(value) or value < minimum:
        raise ParseError(f'Out-of-range numeric field: {name}')
    return value


def parse_ping(text):
    match = re.search(r'(\d+) packets transmitted,\s*(\d+) (?:packets )?received', text)
    if not match:
        raise ParseError('Ping packet summary not found.')
    sent, received = map(int, match.groups())
    if not sent or not 0 <= received <= sent:
        raise ParseError('Invalid ping packet counts.')
    result = {'packets_sent': sent, 'packets_received': received,
              'loss_percent': 100 * (sent - received) / sent,
              'rtt_min_ms': None, 'rtt_avg_ms': None,
              'rtt_max_ms': None, 'rtt_mdev_ms': None}
    match = re.search(r'(?:rtt|round-trip) min/avg/max/(?:mdev|stddev) = '
                      r'([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms', text)
    if received:
        if not match:
            raise ParseError('Ping replies reported without an RTT summary.')
        values = [number(float(x), 'RTT') for x in match.groups()]
        result.update(zip(('rtt_min_ms', 'rtt_avg_ms', 'rtt_max_ms', 'rtt_mdev_ms'), values))
    return result


def parse_trace(text, destination_ip):
    ipaddress.IPv4Address(destination_ip)
    hops = []
    # Runner requests numeric IPv4 output, ICMP, and one probe per TTL.
    for line in text.splitlines():
        match = re.match(r'^\s*(\d+)\s+(.+)$', line)
        if not match:
            continue
        ttl, body = int(match[1]), match[2]
        addresses = re.findall(r'\b(?:\d{1,3}\.){3}\d{1,3}\b', body)
        for address in addresses:
            ipaddress.IPv4Address(address)
        times = re.findall(r'([\d.]+)\s*ms\b', body)
        annotations = re.findall(r'![A-Za-z0-9<>-]+', body)
        hops.append({'ttl': ttl, 'ip': addresses[0] if addresses else None,
                     'rtt_ms': number(float(times[0]), 'hop RTT') if times else None,
                     'timed_out': '*' in body, 'annotations': annotations})
    if not hops:
        raise ParseError('No traceroute hops found.')
    reached = any(h['ip'] == destination_ip and h['rtt_ms'] is not None
                  and not h['annotations'] for h in hops)
    return {'reached_destination': reached, 'hop_count': len(hops), 'hops': hops}


def parse_iperf(text, protocol):
    if protocol not in ('tcp', 'udp'):
        raise ParseError('Protocol must be tcp or udp.')
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ParseError('iPerf3 output was not valid JSON.') from exc
    if not isinstance(data, dict):
        raise ParseError('Expected iPerf3 JSON object.')
    if data.get('error'):
        raise ParseError(str(data['error']))
    end = data.get('end')
    if not isinstance(end, dict):
        raise ParseError('iPerf3 final summary missing.')
    receiver = end.get('sum_received')
    origin = 'client.end.sum_received'
    if not isinstance(receiver, dict):
        server = data.get('server_output_json', {})
        if isinstance(server, str):
            try:
                server = json.loads(server)
            except json.JSONDecodeError:
                server = {}
        server_end = server.get('end', {}) if isinstance(server, dict) else {}
        if not isinstance(server_end, dict):
            server_end = {}
        receiver = server_end.get('sum_received')
        origin = 'server.end.sum_received'
        if not isinstance(receiver, dict) and protocol == 'udp':
            receiver = server_end.get('sum')
            origin = 'server.end.sum'
        if not isinstance(receiver, dict) and protocol == 'udp':
            # Legacy format accepted only if explicitly identified as receiver.
            legacy = end.get('sum', {})
            if isinstance(legacy, dict) and legacy.get('sender') is False:
                receiver = legacy
                origin = 'client.end.sum(receiver)'
    if not isinstance(receiver, dict):
        raise ParseError('Receiver summary missing/ambiguous; retain raw JSON to inspect this iPerf3 version.')
    # Explicit sum_received identifies receiver statistics. Some iPerf3 TCP
    # versions set its sender flag to the reporting endpoint's role, so a
    # sending client's sum_received can legitimately contain sender=true.
    # Keep the flag guard for ambiguous legacy "sum" blocks only.
    if not origin.endswith('.sum_received') and receiver.get('sender') is True:
        raise ParseError('Selected iPerf3 summary is marked as sender, not receiver.')
    bps = number(receiver.get('bits_per_second'), 'receiver bits_per_second')
    result = {'throughput_mbps': bps / 1_000_000,
              'receiver_bytes': number(receiver.get('bytes'), 'receiver bytes'),
              'receiver_seconds': number(receiver.get('seconds'), 'receiver seconds'),
              'receiver_summary_source': origin,
              'sender_mbps': None, 'retransmits': None,
              'udp_jitter_ms': None, 'udp_lost_packets': None,
              'udp_packets': None, 'udp_loss_percent': None}
    if result['receiver_seconds'] <= 0:
        raise ParseError('Receiver duration must be positive.')
    sender = end.get('sum_sent', {})
    if isinstance(sender, dict) and 'bits_per_second' in sender:
        result['sender_mbps'] = number(sender['bits_per_second'], 'sender bitrate') / 1_000_000
    if protocol == 'tcp' and isinstance(sender, dict) and 'retransmits' in sender:
        result['retransmits'] = number(sender['retransmits'], 'retransmits')
    if protocol == 'udp':
        result['udp_jitter_ms'] = number(receiver.get('jitter_ms'), 'UDP jitter')
        lost = number(receiver.get('lost_packets'), 'lost packets')
        packets = number(receiver.get('packets'), 'UDP packets')
        loss = number(receiver.get('lost_percent'), 'UDP loss percent')
        if lost > packets or loss > 100:
            raise ParseError('Invalid UDP loss counts or percentage.')
        result.update(udp_lost_packets=lost, udp_packets=packets, udp_loss_percent=loss)
    return result
