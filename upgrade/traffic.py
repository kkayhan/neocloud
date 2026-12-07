#!/usr/bin/env python3
"""neocloud — traffic matrix for the fabric upgrade/downgrade (owner 2026-11-09 Q5: "minimal traffic impact").

Flows are chosen at `start` from the LIVE lab (since 2026-12-01 the baseline books no GPU; tenants come from
tenant-onboarding/terraform + python), 10 pings/s each, only along paths that SHOULD work (tenants are isolated on purpose):
  shared-gw   shared-service -> its anycast gateway 192.168.20.1 (dual-homed on fe-leaf-1/2): always
  per tenant (first 3 tenants with booked GPUs, lowest GPU numbers first):
    st-tN       lowest GPU -> its own storage N.N.N.250 (storage-1 netns tenantN, tenant VLAN; when its VPC exists,
                islands too; per-tenant storage since 2026-12-07, owner Q1-Q3 A)
    shared-tN   lowest GPU -> shared-service 192.168.20.10 (only when tenant N's VPC exists and leaks)
    fe-tN       GPU -> another GPU of the tenant, frontend N.N.N.<GPU number> (only when its VPC exists)
    be-tN       GPU -> a GPU of the tenant on another rail, backend /64 (offline by design while its rail's tranche runs)
The chosen list is kept in /tmp/neocloud-upgrade-flows.json until `stop` (report/watch read it). Each ping runs INSIDE the
source simulator (iputils ping -D -O: timestamped replies + "no answer yet" lines) and writes /tmp/nbup-<flow>.log there.

  traffic.py start            choose + start the flows (restarts any running)
  traffic.py watch [-i 1]     live table (refresh every second, owner 2026-11-17): lost so far, longest gap, last reply age (Ctrl-C leaves the pings running)
  traffic.py report [--json]  per-flow sent / lost / longest gap + every gap with its UTC time (attribute to tranches)
  traffic.py stop             report, then stop the pings

Expected during an upgrade (R5-Q2 A): frontend + shared services = short blips at most (dual-homed
servers are moved to the partner leaf before each swap); GPU backend flows whose rail is in the running tranche go
DARK for that tranche (single-homed GPU NICs; real life: the scheduler drains those GPUs' jobs first).
"""
import argparse, json, re, subprocess, sys, time, datetime as dt
from concurrent.futures import ThreadPoolExecutor

import os
def _kubectl(root):
    """kubectl: env KUBECTL, else the wrapper ./deploy.sh saved in .state/, else plain kubectl"""
    st = os.path.join(root, ".state", "kubectl")
    k = os.environ.get("KUBECTL", "")
    return k if k not in ("", "kubectl") else (st if os.access(st, os.X_OK) else "kubectl")


K = _kubectl(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = "/tmp/neocloud-upgrade-flows.json"
GROUP = {1: "a", 2: "a", 3: "b", 4: "b"}                       # rail -> upgrade tranche (upgrade/setup.sh: rails <= 2 = a)
LOG = "/tmp/nbup-{}.log"
NOLOG = "__nbup_nolog__"


def choose():
    """[(id, source sim, netns, ping args, what, tranche that takes it offline)] from the live bookings + VPCs"""
    fl = [("shared-gw", "shared-service", "", "192.168.20.1", "shared-service -> anycast gateway (fe-leaf-1/2)", "")]
    script = f"K={K}; NS=neocloud; eval \"$(sed -n '/^gpu_state(){{/,/^}}/p' {ROOT}/hosts.sh)\"; gpu_state"
    rows = [l.split() for l in subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout.splitlines()]
    gpus = sorted((int(t), 10 * int(h.rsplit("-", 1)[1]) + int(g), h, int(g), p)
                  for h, g, t, p in (r for r in rows if len(r) == 4) if t != "-" and p != "-")
    vns = json.loads(subprocess.run([K, "-n", "neocloud", "get", "virtualnetworks.services.eda.nokia.com", "-o", "json"],
                                    capture_output=True, text=True).stdout or '{"items": []}')["items"]
    vpc = {v["metadata"]["name"][6:]: bool(v["spec"]["routers"][0]["spec"].get("routeLeaking")) for v in vns
           if v["metadata"]["name"].startswith("tenant")}
    for t in sorted({g[0] for g in gpus})[:3]:
        mine = [g for g in gpus if g[0] == t]
        _, num, host, rail, _ = mine[0]
        if str(t) in vpc:
            fl.append((f"st-t{t}", host, f"gpu{rail}", f"{t}.{t}.{t}.250",
                       f"tenant{t} GPU {num} -> its storage (fe-leaf-3/4 -> 1/2, tenant VLAN, L2)", ""))
            if vpc[str(t)]:
                fl.append((f"shared-t{t}", host, f"gpu{rail}", "192.168.20.10",
                           f"tenant{t} GPU {num} -> shared-service (fe-leaf-3/4 -> 1/2, route leaking)", ""))
            if len(mine) > 1:
                o = mine[1]
                fl.append((f"fe-t{t}", host, f"gpu{rail}", f"{t}.{t}.{t}.{o[1]}", f"tenant{t} frontend: GPU {num} -> GPU {o[1]}", ""))
        other = next((g for g in mine[1:] if g[3] != rail), None)
        if other:
            tr = "".join(sorted({GROUP[rail], GROUP[other[3]]}))
            fl.append((f"be-t{t}", host, f"gpu{rail}", f"-6 {other[4]}::2",
                       f"backend tenant{t} GPU {num} (rail {rail}) -> GPU {other[1]} (rail {other[3]})", "+".join(tr)))
    return fl


def flows():
    try:
        return [tuple(f) for f in json.load(open(STATE))]
    except (OSError, ValueError):
        return choose()


def sh(host, ns, cmd, check=False):
    full = f"ip netns exec {ns} sh -c '{cmd}'" if ns else cmd
    r = subprocess.run([K, "-n", "eda-system", "exec", f"deploy/cx-neocloud--{host}-sim", "-c", host, "--", "sh", "-c", full],
                       capture_output=True, text=True, timeout=60)
    if check and r.returncode:
        sys.exit(f"{host}: {r.stderr.strip()}")
    return r.stdout


def start():
    stop_pings()
    fl = choose()
    json.dump(fl, open(STATE, "w"))
    for fid, host, ns, args, _, _ in fl:
        sh(host, ns, f"nohup ping -D -O -n -i 0.1 -W 1 {args} </dev/null >{LOG.format(fid)} 2>&1 &", check=True)
    print(f"started {len(fl)} flows at {dt.datetime.now(dt.timezone.utc):%H:%M:%S} UTC (10 pps each)"
          + ("" if len(fl) > 2 else "; no booked GPU: book GPUs first for tenant flows"))


def stop_pings():
    fl = flows()
    for host, ns in sorted({(f[1], f[2]) for f in fl}):
        sh(host, ns, "pkill -f \"ping -D -O -n -i 0.1\" ; true")
    for fid, host, ns, *_ in fl:
        sh(host, ns, f"rm -f {LOG.format(fid)}")


RX = re.compile(r"^\[(\d+\.\d+)\] (?:\d+ bytes from .*icmp_seq=(\d+)|no answer yet for icmp_seq=(\d+))")


def parse(text):
    """-> dict(sent, lost, gaps=[(t_start, seconds)], last_ok_age)"""
    ok, miss = {}, {}
    for line in text.splitlines():
        m = RX.match(line)
        if not m:
            continue
        t = float(m.group(1))
        if m.group(2):
            ok.setdefault(int(m.group(2)), t)
        else:
            miss.setdefault(int(m.group(3)), t)
    seqs = sorted(set(ok) | set(miss))
    if not seqs:
        return {"sent": 0, "lost": 0, "gaps": [], "age": None}
    lost = [s for s in range(seqs[0], seqs[-1] + 1) if s not in ok]
    gaps, run = [], []
    for s in lost:
        if run and s != run[-1] + 1:
            gaps.append(run); run = []
        run.append(s)
    if run:
        gaps.append(run)
    times = {**miss, **ok}
    gap_out = [(times.get(g[0], 0.0), round(len(g) * 0.1, 1)) for g in gaps]
    return {"sent": seqs[-1] - seqs[0] + 1, "lost": len(lost), "gaps": gap_out,
            "age": round(time.time() - max(ok.values()), 1) if ok else None}


def collect():
    # all logs read IN PARALLEL (one kubectl exec per flow ≈ 0.3-0.5 s; sequential = several s ⇒ too slow for a 1 s
    # watch, owner 2026-11-17)
    fl = flows()
    with ThreadPoolExecutor(max_workers=len(fl)) as ex:
        texts = list(ex.map(lambda f: sh(f[1], f[2], f"cat {LOG.format(f[0])} 2>/dev/null || echo {NOLOG}"), fl))
    out = {}
    for (fid, host, ns, args, what, tr), text in zip(fl, texts):
        if text.strip() != NOLOG:   # no log = flow not started = no row
            out[fid] = {**parse(text), "what": what, "offline_in": tr}
    return out


def table(res):
    hdr = f"{'flow':11} {'sent':>6} {'lost':>5} {'longest':>8}  {'now':5}  path"
    lines = [hdr]
    for fid, r in res.items():
        longest = max((g[1] for g in r["gaps"]), default=0.0)
        now = "dark" if r["age"] is None or r["age"] > 2 else "ok"
        note = f"  (offline by design in tranche {r['offline_in']})" if r["offline_in"] else ""
        lines.append(f"{fid:11} {r['sent']:>6} {r['lost']:>5} {longest:>7.1f}s  {now:5}  {r['what']}{note}")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["start", "watch", "report", "stop"])
    ap.add_argument("-i", type=float, default=1)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if a.action == "start":
        return start()
    if a.action == "watch":
        try:
            while True:
                t0 = time.time(); res = collect()
                print(f"\033[2J\033[H== neocloud upgrade traffic  {dt.datetime.now(dt.timezone.utc):%H:%M:%S} UTC "
                      f"(refresh {a.i:g} s) ==\n" + table(res), flush=True)
                time.sleep(max(0.0, a.i - (time.time() - t0)))
        except KeyboardInterrupt:
            return
    res = collect()
    if a.json:
        print(json.dumps(res))
    else:
        print(table(res))
        for fid, r in res.items():
            for t, sec in r["gaps"]:
                print(f"  gap {fid:11} {dt.datetime.fromtimestamp(t, dt.timezone.utc):%H:%M:%S} UTC  {sec:.1f} s")
    if a.action == "stop":
        stop_pings()
        try:
            os.remove(STATE)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
