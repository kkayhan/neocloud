#!/usr/bin/env python3
"""neocloud — background demo traffic for the "NeoCloud Operations" dashboard (owner 2026-11-16, Q4 A: start/stop job).

  python3 traffic/neocloud-traffic.py start [--rate 20M] [--pairs 4]   start every flow (stops old ones first)
  python3 traffic/neocloud-traffic.py status                           flows running per sim
  python3 traffic/neocloud-traffic.py stop                             stop every flow

Flows follow the LIVE GPU bookings (the `backend` label, via hosts.sh gpu_state) and the live tenant VPCs, so a tenant
booked by Terraform or the python tool gets traffic on the next `start`:
  backend   per tenant: booked GPUs paired in order (GPU G with GPU G+1 of the same server = different rails ⇒
            rail leaf -> E/W spines -> rail leaf), iperf3 IPv6 over the rail NICs, 2 streams each (ECMP spread),
            at most --pairs pairs per tenant
  storage   each LEAKING tenant's lowest booked GPU -> a storage server (frontend leg N.N.N.<GPU number>, route
            leaking; odd tenants -> storage-1, even -> storage-2; islands and tenants without a VPC: backend flows only)
  shared    shared-service -> storage-2, routed inside the shared-services VPC (since 2026-12-01: the DCI flow
            shared-service-2 -> shared-service and the internet ping from fw-1 left with DC2 and the internet)
Ports 5301-5399 mark this job's iperf3 processes; stop kills only those, never other tools (upgrade/traffic.py, verify.sh).
"""
import argparse, json, os, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
NEB = os.path.dirname(HERE)
def _kubectl(root):
    """kubectl: env KUBECTL, else the wrapper ./deploy.sh saved in .state/, else plain kubectl"""
    st = os.path.join(root, ".state", "kubectl")
    k = os.environ.get("KUBECTL", "")
    return k if k not in ("", "kubectl") else (st if os.access(st, os.X_OK) else "kubectl")


K = _kubectl(NEB)
NS = "neocloud"
STORAGE = {1: ("storage-1", "192.168.10.11"), 0: ("storage-2", "192.168.10.12")}   # tenant N % 2 -> storage server
SIMS = [f"gpu-server-{s}" for s in range(1, 5)] + ["storage-1", "storage-2", "shared-service"]


def sh(host, cmd, check=False):
    p = subprocess.run([K, "-n", "eda-system", "exec", f"deploy/cx-{NS}--{host}-sim", "-c", host, "--",
                        "sh", "-c", cmd], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if check and p.returncode:
        sys.exit(f"{host}: {p.stderr.strip()[:200]}")
    return p.stdout


def bg(host, cmd):
    """start cmd detached inside the sim (all fds closed, or kubectl exec never returns)"""
    sh(host, f"nohup sh -c '{cmd}' </dev/null >/dev/null 2>&1 &")


def leaking_tenants():
    """tenant codes ("3") whose VirtualNetwork exists AND leaks to shared-services (routeLeaking set)"""
    out = subprocess.run([K, "-n", NS, "get", "virtualnetworks.services.eda.nokia.com", "-o", "json"],
                         capture_output=True, text=True).stdout
    leak = set()
    for v in json.loads(out or '{"items": []}')["items"]:
        n = v["metadata"]["name"]
        if n.startswith("tenant") and n[6:].isdigit() and v["spec"]["routers"][0]["spec"].get("routeLeaking"):
            leak.add(n[6:])
    return leak


def gpus():
    """[(server, gpu, tenant code, backend /64 prefix)] of booked GPUs = hosts.sh gpu_state"""
    script = (f"K={K}; NS={NS}; eval \"$(sed -n '/^gpu_state(){{/,/^}}/p' {NEB}/hosts.sh)\"; gpu_state")
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout
    rows = []
    for line in out.splitlines():
        f = line.split()
        if len(f) == 4 and f[2] != "-" and f[3] != "-":
            rows.append((f[0], int(f[1]), f[2], f[3]))
    return sorted(rows, key=lambda r: (r[2], r[0], r[1]))


def stop(quiet=False):
    for h in SIMS:
        sh(h, "pkill -f 'iperf3 .*-p 53[0-9][0-9]'; true")
    if not quiet:
        print("stopped: every neocloud-traffic flow (iperf3 ports 53xx)")


def start(rate, pairs):
    stop(quiet=True)
    booked = gpus()
    if not booked:
        print("no booked GPU with an EDA /64 (baseline: book GPUs with tenant-onboarding/terraform or python first;"
              " hosts.sh run?) ⇒ shared-services flow only")
    port, flows, leaks = 5301, [], leaking_tenants()
    for t in sorted({b[2] for b in booked}):
        mine = [b for b in booked if b[2] == t]
        for a, z in list(zip(mine[0::2], mine[1::2]))[:pairs]:
            sh(z[0], f"ip netns exec gpu{z[1]} iperf3 -s -D -p {port}", check=True)
            bg(a[0], f"ip netns exec gpu{a[1]} iperf3 -6 -c {z[3]}::2 -p {port} -b {rate} -P 2 -t 86400")
            flows.append(f"backend tenant{t}: {a[0]}/gpu{a[1]} -> {z[0]}/gpu{z[1]} (rail {a[1]} -> rail {z[1]})")
            port += 1
        if t not in leaks:   # island, or no VPC yet (GPU booked in the backend only): no path to storage
            continue
        s, g = mine[0][0], mine[0][1]
        target, dst = STORAGE[int(t) % 2]
        sh(target, f"iperf3 -s -D -p {port}", check=True)
        src_ip = f"{t}.{t}.{t}.{10 * int(s.rsplit('-', 1)[1]) + g}"   # tenant N = N.N.N.<GPU number>
        bg(s, f"ip netns exec gpu{g} iperf3 -c {dst} -B {src_ip} -p {port} -b {rate} -t 86400")
        flows.append(f"storage tenant{t}: {s}/gpu{g} -> {target} ({dst})")
        port += 1
    sh("storage-2", f"iperf3 -s -D -p {port}", check=True)
    bg("shared-service", f"iperf3 -c 192.168.10.12 -p {port} -b {rate} -t 86400")
    flows.append("shared-services: shared-service -> storage-2 (routed inside the VPC)")
    print(f"started {len(flows)} flows at {rate} per stream:\n  " + "\n  ".join(flows))
    print("stop with: python3 traffic/neocloud-traffic.py stop")


def status():
    total = 0
    for h in SIMS:
        # by process NAME (pgrep -f would also match the sh -c that runs pgrep)
        out = [l for l in sh(h, "pgrep -a iperf3; true").splitlines() if " -p 53" in l and "iperf3" in l]
        cl = [l for l in out if " -c " in l]
        sv = [l for l in out if "iperf3" in l and " -s " in l]
        total += len(cl)
        if cl or sv:
            print(f"  {h:13} senders {len(cl)}  receivers {len(sv)}")
    print(f"neocloud-traffic: {total} sending flow(s)" + ("" if total else " (stopped)"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["start", "stop", "status"])
    ap.add_argument("--rate", default="20M", help="iperf3 rate per stream (default 20M)")
    ap.add_argument("--pairs", type=int, default=4, help="max backend GPU pairs per tenant (default 4)")
    a = ap.parse_args()
    {"start": lambda: start(a.rate, a.pairs), "stop": stop, "status": status}[a.action]()
