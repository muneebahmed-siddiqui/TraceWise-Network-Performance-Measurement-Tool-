# NPS Project — Part 1: enterprise network

This package builds the network for the Network Delay and Throughput Measurement
Tool for a Multi-Network Enterprise Topology. It contains 10 PCs, six server-role
nodes, three Linux routers and three Open vSwitch bridges. It uses Mininet TCLink
for per-direction bandwidth, delay and loss.

**Validation status:** Python compilation and 10 offline unit tests passed during
preparation. Real Mininet/OVS forwarding and shaping have NOT been executed in the
authoring environment. Run the included VM self-test before treating Part 1 as
validated. The self-test is supplied code, not a claim of a successful VM run.

## 1. Scope and changes from the original brief

- The original node names, triangle topology and default WAN settings are retained.
- Public lab addresses are replaced with private IPv4 addresses (tables below).
- Routers are explicitly added as LinuxRouter hosts and excluded from endpoint tests.
- Interface names AND port numbers are explicit.
- Route updates are tool-managed: a WAN command installs the active shortest-hop
  routes. This replaces reliance on passive metric-10/metric-20 failover. Only one
  active route per remote LAN is installed, at metric 10. There is no OSPF,
  background failure detector, or automatic response to silent packet drops.
- Cleanup uses finally; failed commands raise errors; a project lock prevents
  duplicate launches of this package.
- All six server nodes exist, but DNS/SMTP/HTTP/FTP/database/iPerf processes are
  intentionally deferred to the next phase. `web` is a node name, not a running
  website yet. There is no DNS resolution of `.lab` names yet.
- Connectivity checks use ping only as a setup test. Parsing, metric storage,
  throughput tests and the dashboard belong to later phases.

## 2. Prepare your Ubuntu VM

Use a dedicated Ubuntu VM (22.04 or 24.04 LTS is a reasonable target), with at least
2 vCPUs and 4 GB RAM. Commands below run in the Ubuntu terminal, not Windows
PowerShell. This project uses system Python so it can import the apt Mininet package.

```bash
sudo apt update
sudo apt install -y python3 mininet openvswitch-switch iproute2 iputils-ping net-tools ethtool traceroute unzip
sudo systemctl enable --now openvswitch-switch
/usr/bin/python3 -c "import mininet; print('Mininet import OK')"
mn --version
sudo ovs-vsctl show
sudo mn --switch ovsbr --controller none --test pingall
```

The last command runs a separate small Mininet test and exits. It should report
0% dropped. Do not proceed if this basic test fails. If apt cannot find Mininet,
check that Ubuntu's Universe repository is enabled. Do not install an unrelated
package from pip as a substitute.

Extract `NPS_Part1.zip` using the file manager, then open a terminal in the
`nps_part1` directory. Alternatively, from the directory containing the ZIP:

```bash
unzip NPS_Part1.zip
cd nps_part1
python3 -m unittest discover -s tests -v
sudo /usr/bin/python3 topology.py
```

Normal startup ends with `mininet>`. Lines about configured bandwidth/delay are
normal. The application exits on missing dependencies, failed routes, or detected
traffic-control setup errors. Use only one Mininet experiment at a time in this VM.

## 3. Address plan

| Segment | Subnet | Gateway | Nodes |
|---|---|---|---|
| Office | 10.10.10.0/24 | 10.10.10.10 (r0) | pc0–pc4: .1–.5 |
| Branch | 10.10.20.0/24 | 10.10.20.10 (r2) | pc5–pc9: .1–.5 |
| Server farm | 10.10.30.0/24 | 10.10.30.10 (r1) | dns .2, mail .3, web .4, ftp .5, db .6, backup .7 |

| Router interface | Address | Connection |
|---|---|---|
| r0-eth0 | 10.10.10.10/24 | s0 / Office |
| r0-eth1 | 10.255.0.1/30 | r2-eth1 |
| r0-eth2 | 10.255.0.5/30 | r1-eth0 |
| r1-eth0 | 10.255.0.6/30 | r0-eth2 |
| r1-eth1 | 10.255.0.9/30 | r2-eth2 |
| r1-eth2 | 10.10.30.10/24 | s2 / Server farm |
| r2-eth0 | 10.10.20.10/24 | s1 / Branch |
| r2-eth1 | 10.255.0.2/30 | r0-eth1 |
| r2-eth2 | 10.255.0.10/30 | r1-eth1 |

| WAN link | Bandwidth per direction | Delay per direction | Loss per direction |
|---|---|---|---|
| r0-r2 | 10 Mbps | 10 ms | 0% |
| r0-r1 | 20 Mbps | 5 ms | 0% |
| r1-r2 | 10 Mbps | 10 ms | 0% |

LAN links are unshaped. The WAN netem queue limit is 1000 packets per direction.
Keep that limit fixed when comparing experiments. These are emulated links sharing
one VM's CPU, not separate physical routers. Internal nodes have no Internet/NAT
connection in this topology.

## 4. Explore and verify (at mininet>)

Do not type the `mininet>` prompt itself.

```text
nodes
net
endpoints
routes
wan show
check
check all
pc0 ip -4 addr show
pc0 ip route show
r0 sysctl net.ipv4.ip_forward
pc0 ping -c 5 10.10.30.4
pc0 traceroute -n -I -m 8 -w 1 -q 1 10.10.30.4
```

`check` tests six representative directed paths across the three LANs.
`check all` tests all 240 directed pairs among the 16 endpoints; at defaults,
expect **240/240 passed**. Routers are excluded. `pingall` is overridden to use
this same endpoint-only check. Allow a few minutes for full failure validation.
A failed network may take much longer because probes wait for timeouts.

Office-to-web ping should be roughly 10 ms RTT at defaults, plus VM overhead.
Traceroute reveals responding hops; it does not independently measure each
link's delay. No application service needs to run for ping to work.

## 5. Demonstrate a failed link and restoration

Run these commands one at a time:

```text
pc0 traceroute -n -I -m 8 -w 1 -q 1 10.10.30.4
wan down r0-r1
routes
check
pc0 traceroute -n -I -m 8 -w 1 -q 1 10.10.30.4
pc0 ping -c 5 10.10.30.4
wan up r0-r1
check
pc0 traceroute -n -I -m 8 -w 1 -q 1 10.10.30.4
```

Expected router sequence changes from r0 → r1 to r0 → r2 → r1, then returns.
Expected configured-delay RTT changes from about 10 ms to about 40 ms.
Actual traceroute interface source addresses can vary; use the address table.
The tool changes both interfaces and then updates routes on all routers. Transient
loss is possible during the update; do not call this measured OSPF convergence.
A second simultaneous failure is rejected. Use `wan up` before failing another.

Do not bypass these commands with `ip link`, `ifconfig`, or raw Mininet API calls:
they would leave the Python state and routing plan out of sync. Standard CLI
`link` changes are disabled for this reason. Do not manually edit routes during
an experiment. Increasing loss to 100% does NOT trigger rerouting.

## 6. Change link conditions

Format: `wan set LINK MBPS DELAY_MS LOSS_PERCENT`.
Each command supplies all three settings and applies them to both directions.

```text
wan set r0-r1 20 25 0
pc0 ping -c 10 10.10.30.4
wan set r0-r1 20 25 5
pc0 ping -c 100 -i 0.1 10.10.30.4
r0 tc -s qdisc show dev r0-eth2
r1 tc -s qdisc show dev r1-eth0
wan reset
wan show
```

The 25 ms setting implies about 50 ms ping RTT. At 5% independent loss in each
direction, expected ping loss across this one WAN link is
`1 - (0.95 * 0.95) = 9.75%`; short samples will vary. Additional queue drops can
increase loss. A ping does not measure throughput: bandwidth validation with
iPerf3 is Part 2. Settings persist for this process only; edit WAN in config.py
for new startup defaults. `wan reset` restores startup defaults and all links.

Bounds: 0.1–100 Mbps, 0–500 ms, 0–100% loss. Shaping a disabled link is rejected;
bring it up first. Runtime shaping uses TCIntf and verifies HTB/netem qdiscs.
Check `tc -s` output when diagnosing results; displayed settings are configured
values, not independent measurements.

## 7. Automated VM acceptance check

Exit the interactive topology first:

```text
exit
```

Then in the Ubuntu terminal:

```bash
sudo /usr/bin/python3 topology.py --self-test
```

This checks 240 baseline pairs, 240 pairs for each of three individual WAN
failures, and six representative pairs after each restoration: 978 probes.
The final line should be **SELF-TEST PASS** and process exit code 0. Any failed
probe causes **SELF-TEST FAIL** and exit code 1. Default loss must be zero for this
acceptance test. This tests connectivity/failover, not statistical RTT, loss,
throughput accuracy or application service readiness.

The topology stops on normal exit, startup errors, Ctrl+C and SIGTERM. A forced
kill or VM crash can leave resources. After confirming no other Mininet lab is
running, cleanup with `sudo mn -c`, then retry. This global cleanup affects other
Mininet experiments, so it is deliberately not automatic.

## 8. Troubleshooting and next phase

- `ModuleNotFoundError`: use `/usr/bin/python3`; verify the apt package import.
- OVS connection error: `sudo systemctl restart openvswitch-switch`.
- `File exists` / stale interfaces: stop other labs, then use `sudo mn -c`.
- High RTT: reduce VM CPU load; verify qdiscs with `tc -s`; ignore a first ARP
  warm-up probe when interpreting timing. Connectivity checks are not benchmarks.
- No web/DNS response: expected in Part 1; only network nodes exist so far.
- A check fails: save its output plus `routes`, `net`, `wan show`, and
  `r0 ip -br addr`. Resolve that failure before proceeding.

Part 2 will reuse `EnterpriseNetwork`: start it inside try/finally, run commands
using `lab.net['pc0'].popen(...)`, then stop it. It will add service processes,
ping/traceroute/iPerf parsing, structured results and persistent storage. The
Flask UI follows only after those measurements work.

## Source references

- Mininet install guide: https://mininet.org/download/
- Node namespace/popen API: https://mininet.org/api/classmininet_1_1node_1_1Node.html
- Traffic-control interface API: https://mininet.org/api/classmininet_1_1link_1_1TCIntf.html
- Linux reverse-path filtering: https://docs.kernel.org/networking/ip-sysctl.html
