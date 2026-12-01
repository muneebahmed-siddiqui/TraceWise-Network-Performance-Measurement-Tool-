"""Part 1 addressing and WAN defaults. No Mininet dependency."""
from collections import deque
import math

LANS = {
    'office': {'subnet': '10.10.10.0/24', 'gateway': '10.10.10.10',
               'router': 'r0', 'interface': 'r0-eth0', 'switch': 's0'},
    'branch': {'subnet': '10.10.20.0/24', 'gateway': '10.10.20.10',
               'router': 'r2', 'interface': 'r2-eth0', 'switch': 's1'},
    'servers': {'subnet': '10.10.30.0/24', 'gateway': '10.10.30.10',
                'router': 'r1', 'interface': 'r1-eth2', 'switch': 's2'},
}
ENDPOINTS = {}
for i in range(10):
    lan = 'office' if i < 5 else 'branch'
    prefix = '10.10.10' if i < 5 else '10.10.20'
    ENDPOINTS[f'pc{i}'] = {'ip': f'{prefix}.{i + 1 if i < 5 else i - 4}', 'lan': lan}
for i, name in enumerate(('dns', 'mail', 'web', 'ftp', 'db', 'backup'), 2):
    ENDPOINTS[name] = {'ip': f'10.10.30.{i}', 'lan': 'servers'}
ROUTERS = ('r0', 'r1', 'r2')
WAN = {
    'r0-r2': {'ends': {'r0': ('r0-eth1', '10.255.0.1/30'),
                       'r2': ('r2-eth1', '10.255.0.2/30')},
              'bw': 10.0, 'delay_ms': 10.0, 'loss': 0.0},
    'r0-r1': {'ends': {'r0': ('r0-eth2', '10.255.0.5/30'),
                       'r1': ('r1-eth0', '10.255.0.6/30')},
              'bw': 20.0, 'delay_ms': 5.0, 'loss': 0.0},
    'r1-r2': {'ends': {'r1': ('r1-eth1', '10.255.0.9/30'),
                       'r2': ('r2-eth2', '10.255.0.10/30')},
              'bw': 10.0, 'delay_ms': 10.0, 'loss': 0.0},
}


def validate_shape(bw, delay_ms, loss):
    values = tuple(float(x) for x in (bw, delay_ms, loss))
    if not all(math.isfinite(x) for x in values):
        raise ValueError('Values must be finite numbers.')
    bw, delay_ms, loss = values
    if not 0.1 <= bw <= 100:
        raise ValueError('Bandwidth must be 0.1–100 Mbps.')
    if not 0 <= delay_ms <= 500:
        raise ValueError('Delay must be 0–500 ms per direction.')
    if not 0 <= loss <= 100:
        raise ValueError('Loss must be 0–100 percent per direction.')
    return {'bw': bw, 'delay_ms': delay_ms, 'loss': loss}


def router_path(source, destination, down=()):
    """Shortest active path by hop count; not dynamic routing or a delay optimizer."""
    if source not in ROUTERS or destination not in ROUTERS:
        raise ValueError('Unknown router.')
    if set(down) - set(WAN):
        raise ValueError('Unknown WAN link.')
    queue = deque([[source]])
    visited = {source}
    while queue:
        path = queue.popleft()
        if path[-1] == destination:
            return path
        for key, spec in WAN.items():
            if key in down or path[-1] not in spec['ends']:
                continue
            neighbor = next(r for r in spec['ends'] if r != path[-1])
            if neighbor not in visited:
                visited.add(neighbor)
                queue.append(path + [neighbor])
    return None


def route_plan(down=()):
    """One active route per remote LAN; connected LAN routes belong to Linux."""
    result = []
    for router in ROUTERS:
        for lan in LANS.values():
            if router == lan['router']:
                continue
            path = router_path(router, lan['router'], down)
            if path is None:
                raise ValueError('Topology disconnected; restore a WAN link.')
            neighbor = path[1]
            link = next(s for s in WAN.values()
                        if router in s['ends'] and neighbor in s['ends'])
            result.append({'router': router, 'subnet': lan['subnet'],
                           'via': link['ends'][neighbor][1].split('/')[0],
                           'dev': link['ends'][router][0], 'path': path})
    return result
