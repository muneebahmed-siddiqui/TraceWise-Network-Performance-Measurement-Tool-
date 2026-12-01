#!/usr/bin/env python3
"""NPS Part 1: enterprise Mininet topology and controlled WAN experiments.

Run: sudo python3 topology.py
Validate: sudo python3 topology.py --self-test
No application servers or measurement engine are started in this phase.
"""
import argparse
import copy
import fcntl
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys

from config import ENDPOINTS, LANS, ROUTERS, WAN, route_plan, validate_shape

try:
    from mininet.cli import CLI
    from mininet.link import TCLink
    from mininet.log import setLogLevel
    from mininet.net import Mininet
    from mininet.node import Node, OVSBridge
    from mininet.topo import Topo
except ImportError:
    sys.exit('Mininet is missing for this Python. Install python3/mininet on Kali or Ubuntu; use /usr/bin/python3.')


def run(node, args, timeout=10, check=True):
    """Execute an argument list inside the node; bound runtime and check status."""
    process = node.popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, env=dict(os.environ, LC_ALL='C'))
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise RuntimeError(f'{node.name}: command timed out: {shlex.join(args)}')
    if check and process.returncode:
        raise RuntimeError(f'{node.name}: {shlex.join(args)}: {err.strip() or out.strip()}')
    return process.returncode, out, err


class LinuxRouter(Node):
    def config(self, **params):
        super().config(**params)
        run(self, ['sysctl', '-qw', 'net.ipv4.ip_forward=1'])
        # Interface-specific values matter as well as "all".
        for scope in ['all', 'default'] + [i.name for i in self.intfList()]:
            run(self, ['sysctl', '-qw', f'net.ipv4.conf.{scope}.rp_filter=0'])
            run(self, ['sysctl', '-qw', f'net.ipv4.conf.{scope}.send_redirects=0'])
            run(self, ['sysctl', '-qw', f'net.ipv4.conf.{scope}.accept_redirects=0'])


class EnterpriseTopo(Topo):
    def build(self):
        # Explicit port numbers avoid router interface-name/port-order ambiguity.
        for router in ROUTERS:
            self.addHost(router, cls=LinuxRouter, ip=None)
        for lan in LANS.values():
            self.addSwitch(lan['switch'])
            self.addLink(lan['switch'], lan['router'],
                         port2=int(lan['interface'].split('eth')[1]),
                         intfName2=lan['interface'],
                         params2={'ip': lan['gateway'] + '/24'})
        for name, spec in ENDPOINTS.items():
            lan = LANS[spec['lan']]
            self.addHost(name, ip=spec['ip'] + '/24',
                         defaultRoute='via ' + lan['gateway'])
            self.addLink(name, lan['switch'])
        for spec in WAN.values():
            a, b = spec['ends']
            ia, ipa = spec['ends'][a]
            ib, ipb = spec['ends'][b]
            shape = dict(bw=spec['bw'], delay=f"{spec['delay_ms']:g}ms",
                         loss=spec['loss'], max_queue_size=1000)
            self.addLink(a, b, port1=int(ia.split('eth')[1]),
                         port2=int(ib.split('eth')[1]), intfName1=ia, intfName2=ib,
                         params1=dict(ip=ipa, **shape), params2=dict(ip=ipb, **shape))


class EnterpriseNetwork:
    """Lifecycle API reused by Part 2: start(), net[name], stop()."""
    def __init__(self):
        self.net = None
        self.down = set()
        self.shaping_policy = {'scheduler': 'htb', 'burst': '64k', 'cburst': '64k',
                               'max_queue_packets': 1000,
                               'scope': 'all_wan_links_both_directions'}
        self.shapes = {k: {p: v[p] for p in ('bw', 'delay_ms', 'loss')}
                       for k, v in WAN.items()}

    def start(self):
        if self.net is not None:
            raise RuntimeError('Network already exists.')
        # Build separately so finally can clean up a partially built network.
        self.net = Mininet(topo=EnterpriseTopo(), build=False, link=TCLink,
                           switch=OVSBridge, controller=None, autoSetMacs=True)
        self.net.build()
        self.net.start()
        self.apply_routes()
        # Disable learned ICMP redirects on endpoints too.
        for name in ENDPOINTS:
            node = self.net[name]
            for scope in ('all', 'default', name + '-eth0'):
                run(node, ['sysctl', '-qw', f'net.ipv4.conf.{scope}.accept_redirects=0'])
        # Reapply via a checked path and confirm qdiscs exist on both directions.
        for key in WAN:
            self._apply_shape(key, self.shapes[key])
        return self

    def stop(self):
        if self.net is not None:
            self.net.stop()
            self.net = None

    def apply_routes(self):
        # We own exactly these six remote-LAN routes in fresh router namespaces.
        # Replacing same prefix/metric switches primary/backup next hops explicitly.
        for route in route_plan(self.down):
            run(self.net[route['router']], ['ip', 'route', 'replace', route['subnet'],
                'via', route['via'], 'dev', route['dev'], 'proto', 'static', 'metric', '10'])

    def _set_interfaces(self, key, up):
        for router, (interface, _) in WAN[key]['ends'].items():
            run(self.net[router], ['ip', 'link', 'set', 'dev', interface,
                                   'up' if up else 'down'])

    def set_status(self, key, up):
        if key not in WAN:
            raise ValueError('Unknown link. Use wan show.')
        if not up and self.down and key not in self.down:
            raise ValueError('Part 1 supports one failed WAN link at a time; restore the first.')
        old = set(self.down)
        try:
            self._set_interfaces(key, up)
            self.down.discard(key) if up else self.down.add(key)
            self.apply_routes()
        except Exception:
            self.down = old
            self._set_interfaces(key, key not in old)
            self.apply_routes()
            raise

    def _apply_shape(self, key, shape):
        for router, (interface, _) in WAN[key]['ends'].items():
            intf = self.net[router].intf(interface)
            result = intf.config(bw=shape['bw'], delay=f"{shape['delay_ms']:g}ms",
                                 loss=shape['loss'],
                                 max_queue_size=self.shaping_policy['max_queue_packets'])
            # Mininet may label all tc output as "Error", including warnings.
            # Ignore only the known HTB quantum advisory; retain other errors.
            outputs = (result or {}).get('tcoutputs', [])
            errors = []
            for message in outputs:
                for line in str(message).splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    if re.fullmatch(
                        r'Warning: sch_htb: quantum of class [0-9a-fA-F:]+ '
                        r'is big\. Consider r2q change\.', line
                    ):
                        continue
                    errors.append(line)
            if errors:
                raise RuntimeError(f'Traffic shaping failed on {interface}: {errors}')
            # Mininet recreates the class on every config call. Reapply the
            # burst settings verified on Kali after each startup/set/reset.
            _, classes, _ = run(self.net[router],
                                ['tc', 'class', 'show', 'dev', interface])
            roots = re.findall(r'^class htb ([0-9a-fA-F]+:[0-9a-fA-F]+) root\b',
                               classes, re.MULTILINE)
            if len(roots) != 1:
                raise RuntimeError(f'Expected one root HTB class on {interface}: {classes}')
            classid = roots[0]
            rate = f"{shape['bw']:g}mbit"
            run(self.net[router], ['tc', 'class', 'change', 'dev', interface,
                'parent', classid.split(':')[0] + ':', 'classid', classid,
                'htb', 'rate', rate, 'ceil', rate,
                'burst', self.shaping_policy['burst'],
                'cburst', self.shaping_policy['cburst']])
            _, output, _ = run(self.net[router], ['tc', 'qdisc', 'show', 'dev', interface])
            if 'htb' not in output or 'netem' not in output:
                raise RuntimeError(f'Expected HTB/netem qdiscs missing on {interface}: {output}')

    def set_shape(self, key, bw, delay_ms, loss):
        if key not in WAN:
            raise ValueError('Unknown link. Use wan show.')
        if key in self.down:
            raise ValueError('Bring the link up before changing its shaping.')
        new = validate_shape(bw, delay_ms, loss)
        old = copy.deepcopy(self.shapes[key])
        try:
            self._apply_shape(key, new)
        except Exception:
            self._apply_shape(key, old)
            raise
        self.shapes[key] = new

    def reset(self):
        for key in list(self.down):
            self.set_status(key, True)
        for key, spec in WAN.items():
            self.set_shape(key, spec['bw'], spec['delay_ms'], spec['loss'])

    def show(self):
        print('\nLINK      STATE   Mbps    delay/direction(ms)   loss/direction(%)')
        for key, shape in self.shapes.items():
            print(f"{key:9} {'DOWN' if key in self.down else 'UP':5} "
                  f"{shape['bw']:6g} {shape['delay_ms']:18g} {shape['loss']:19g}")
        print('LAN links are unshaped. WAN queue limit: 1000 packets per direction.')
        print('WAN HTB burst: 64k; cburst: 64k, in both directions.')

    def routes(self):
        for name in ROUTERS:
            print(f'\n{name}:')
            print(run(self.net[name], ['ip', '-4', 'route', 'show'])[1], end='')

    def check(self, full=False):
        """Connectivity smoke checks only, not the Part 2 measurement engine."""
        names = list(ENDPOINTS)
        pairs = ([(a, b) for a in names for b in names if a != b] if full else
                 [('pc0', 'pc5'), ('pc5', 'pc0'), ('pc0', 'web'),
                  ('web', 'pc0'), ('pc5', 'web'), ('web', 'pc5')])
        failures = []
        for src, dst in pairs:
            rc, out, err = run(self.net[src], ['ping', '-n', '-c', '1', '-W', '2',
                                             ENDPOINTS[dst]['ip']], timeout=4, check=False)
            if rc:
                failures.append((src, dst))
                print(f'FAIL {src} -> {dst}: {(err or out).strip()}')
        print(f"Connectivity: {len(pairs) - len(failures)}/{len(pairs)} directed pairs passed")
        return not failures

    def self_test(self):
        """VM integration check: endpoints, real forwarding and route restoration."""
        success = self.check(full=True)
        for key in WAN:
            print(f'\nTesting failure: {key}')
            try:
                self.set_status(key, False)
                self.routes()
                success = self.check(full=True) and success
            finally:
                self.set_status(key, True)
            print(f'Testing restored network: {key}')
            success = self.check() and success
        print('\nSELF-TEST ' + ('PASS' if success else 'FAIL'))
        return success


class EnterpriseCLI(CLI):
    def __init__(self, lab):
        self.lab = lab
        super().__init__(lab.net)

    def do_wan(self, line):
        """wan show | down LINK | up LINK | set LINK MBPS DELAY_MS LOSS_PCT | reset"""
        args = shlex.split(line)
        try:
            if args == ['show'] or not args:
                self.lab.show()
            elif args == ['reset']:
                self.lab.reset()
                self.lab.show()
            elif len(args) == 2 and args[0] in ('up', 'down'):
                self.lab.set_status(args[1], args[0] == 'up')
                self.lab.show()
            elif len(args) == 5 and args[0] == 'set':
                self.lab.set_shape(args[1], *args[2:])
                self.lab.show()
            else:
                print(self.do_wan.__doc__)
        except (ValueError, RuntimeError) as exc:
            print(f'ERROR: {exc}')

    def do_routes(self, _line):
        """Display actual kernel routing tables on all routers."""
        self.lab.routes()

    def do_endpoints(self, _line):
        """Show the 16 end nodes and their gateways."""
        for name, spec in ENDPOINTS.items():
            print(f"{name:8} {spec['ip']:16} gateway {LANS[spec['lan']]['gateway']}")

    def do_check(self, line):
        """check [all]: six representative directed paths or all 240 endpoint pairs."""
        if line.strip() not in ('', 'all'):
            print(self.do_check.__doc__)
            return
        self.lab.check(full=line.strip() == 'all')

    def do_pingall(self, line):
        """Endpoint-only pingall: exclude routers, which have multiple addresses."""
        self.lab.check(full=True)

    def do_link(self, _line):
        """Use wan up/down to keep routing synchronized with link state."""
        print('Use wan down r0-r1 or wan up r0-r1; raw link changes bypass route updates.')


def preflight():
    if os.geteuid() != 0:
        raise RuntimeError('Run with sudo /usr/bin/python3 topology.py')
    missing = [c for c in ('ip', 'tc', 'ping', 'ovs-vsctl', 'ovs-ofctl', 'mnexec',
                           'ifconfig', 'ethtool', 'sysctl') if not shutil.which(c)]
    if missing:
        raise RuntimeError('Missing tools: ' + ', '.join(missing) + '. See README.md.')
    subprocess.run(['ovs-vsctl', '--timeout=5', 'show'], check=True,
                   stdout=subprocess.DEVNULL, timeout=7)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true',
                        help='Full connectivity, each single failure, restoration; exit nonzero on failure')
    args = parser.parse_args()
    lab = EnterpriseNetwork()
    lock = None
    try:
        preflight()
        # Prevent a second copy of this project from reusing switch/interface names.
        lock = open('/run/nps-part1.lock', 'w')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another copy of this project is running.')
        setLogLevel('info')
        lab.start()
        print('\nReady: 10 PCs, 6 server nodes, 3 routers, 3 switches.')
        print('Server names are roles only; services start in a later phase.')
        lab.show()
        if args.self_test:
            return 0 if lab.self_test() else 1
        print('Commands: endpoints | routes | check all | wan show | help wan | exit')
        EnterpriseCLI(lab)
        return 0
    except KeyboardInterrupt:
        print('\nInterrupted; stopping topology.')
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
