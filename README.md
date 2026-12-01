# TraceWise

**Network Delay and Throughput Measurement Tool for a Multi-Network Enterprise Topology**

TraceWise is a Network Protocols course project that runs repeatable network experiments in Mininet. From a local Flask dashboard or the command line, you can test a path, change WAN conditions, and compare the results. A typical experiment measures a baseline, introduces delay or a link failure, then reruns the same test to see what changed.

## What you can measure

| Feature | What TraceWise reports |
| --- | --- |
| Ping | ICMP requests and replies, packet loss, and round-trip time (RTT). |
| Traceroute | The responding hops and round-trip time from the source to each responding hop. |
| TCP throughput | Sender rate, receiver throughput, and retransmissions from iPerf3. |
| UDP throughput | Configured offered rate, receiver throughput, jitter, and datagram loss from iPerf3. |
| Application services | Client-side transaction time and a verified response for DNS, SMTP, HTTP, FTP, and a simulated database. |
| Batch ping | A command-line sweep of 150 directed paths from PCs to other PCs and server hosts. |
| Packet capture | PCAP files for ping, TCP, and UDP, with automated request/reply validation for ping and manual review for TCP/UDP. |

## Network topology

| Network | Subnet | Switch | Router | Hosts |
| --- | --- | --- | --- | --- |
| Office LAN | `10.10.10.0/24` | `s0` | `r0` | `pc0`–`pc4` |
| Branch LAN | `10.10.20.0/24` | `s1` | `r2` | `pc5`–`pc9` |
| Server LAN | `10.10.30.0/24` | `s2` | `r1` | `dns`, `mail`, `web`, `ftp`, `db`, `backup` |

Open vSwitch forwards Ethernet frames within each LAN. Linux routes IP packets between LANs. The three routers form a WAN triangle. You can change a WAN link’s bandwidth, one-way delay, and loss or take a single WAN link down. TraceWise calculates the shortest active path by hop count and updates the Linux static routes. For example, turning off `r0-r1` sends office-to-server traffic through `r0 → r2 → r1`.

## Setup on Kali Linux

Run this project inside a Kali Linux VM. Install the dependencies from a Kali terminal.

```bash
sudo apt update
sudo apt install mininet openvswitch-switch iproute2 iputils-ping traceroute \
  net-tools ethtool iperf3 python3-flask tcpdump tshark wireshark \
  dnsmasq-base python3-dnspython python3-aiosmtpd python3-pyftpdlib
sudo systemctl start openvswitch-switch
```

From the project directory that contains `run_dashboard.py`, start TraceWise.

```bash
sudo /usr/bin/python3 run_dashboard.py --session demo
```

Open [http://127.0.0.1:5000](http://127.0.0.1:5000) in your browser inside Kali. The launcher starts and manages its own Mininet topology. Run only one TraceWise launcher at a time. Press **Ctrl+C** in its terminal to stop it. The `--session` option is a label for saved results and can be omitted.

## Try an experiment

1. **Record a baseline.** Run **Ping** from `pc0` to `web` with 20 probes and **Capture packets** enabled. Check packet loss, average RTT, and the capture validation status.
2. **Add delay.** Set `r0-r1` to **20 Mbps**, **25 ms** delay, and **0%** loss. Repeat the ping and compare RTTs. The configured delay on that link contributes about 50 ms to the round trip because it applies in each direction.
3. **Test failover.** Reset the WAN settings, run traceroute from `pc0` to `web`, then take `r0-r1` down and repeat. The alternate route adds `r2` to the path. Bring the link back up afterward.
4. **Compare transport tests.** Run TCP and UDP from `pc0` to `web`. For UDP, use an offered rate of **5 Mbps** and compare it with receiver throughput and datagram loss. The offered rate describes the load you asked iPerf3 to generate.
5. **Check application services.** Run all five services from `pc0`. Verify the DNS answer, SMTP acceptance, HTTP response, 5 MiB FTP download, and simulated database reply.

When capture is enabled, tcpdump saves the packets. TShark matches ping requests and replies by ICMP identifier and sequence number. TraceWise compares those packet counts and the capture-derived mean RTT with the ping output. Open the PCAP in Wireshark for manual inspection.

## Command-line checks

Stop the dashboard before running these commands. Each launcher brings up its own topology.

```bash
sudo /usr/bin/python3 topology.py --self-test
sudo /usr/bin/python3 run_measurements.py --smoke-test
```

The topology self-test checks connectivity and single-link failover. The measurement smoke test runs ping, traceroute, TCP, and UDP. To use the interactive measurement CLI, run `sudo /usr/bin/python3 run_measurements.py`, then enter `measure ping pc0 web 20`, `services pc0`, or `batch ping 5`.

## Results

By default, each launch creates a session under `results/`. Test records include their source, destination, settings, observed metrics, and WAN conditions.

| Output | Contents |
| --- | --- |
| `session.json` | Session metadata, including the session label and creation time. |
| Per-test JSON | Full measurement details, including raw tool output. |
| `measurements_summary.csv` | One row per test, with the matching JSON filename. |
| Service summary CSV | One row per service in a five-service run. |
| `.pcap` and capture log | Recorded packets and capture diagnostics for tests with capture enabled. |

## Source files

| File or directory | Purpose |
| --- | --- |
| `config.py`, `topology.py` | Define addressing and WAN settings, build the Mininet topology, and install routes. |
| `measurements.py`, `measurement_parsers.py` | Run measurements from the chosen virtual hosts and extract metrics. |
| `service_probes.py` | Implement the application clients and temporary lab services. |
| `packet_capture.py`, `result_store.py` | Record packets, validate ping, and write session outputs. |
| `run_dashboard.py`, `dashboard.py`, `templates/`, `static/` | Start the local web app and provide its routes and interface. |
| `run_measurements.py` | Start the measurement CLI and run batch or smoke tests. |

