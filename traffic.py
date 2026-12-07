#!/usr/bin/env python3
"""neocloud — traffic.py, THE demo script: one background process (the follower) that keeps the servers in line with
EDA AND runs the demo traffic (owner 2026-12-07: "when i start the demo, i want to run only a single script and that
script will start following the hosts and also starts the traffic, so demo is ready for tenant provisioning"; name
traffic.py = owner's choice). It replaces the host follower `bash hosts.sh --follow` and the traffic job
`traffic/neocloud-traffic.py` (both gone since 2026-12-07).

  python3 traffic.py start [--rate 2M] [--pairs 4] [--interval 2] [--no-traffic] [--detach]
        stops any earlier follower (also the two replaced ones), starts a new one in the background and shows its
        first cycle: every host configured once, the flows of the tenants that exist now started. In a terminal it
        then stays in the live log: Ctrl-C leaves the view, the follower keeps running. --detach (or no terminal) =
        return after the first cycle. --no-traffic = hosts only, no flows.
  python3 traffic.py status    every host (configured / configuring / failed) + every flow (running / waiting, why)
  python3 traffic.py log       live log (Ctrl-C ends the view, not the follower)
  python3 traffic.py stop      stop the follower and every flow; host config stays (GPU VMs keep their addresses)

Every --interval seconds (default 2) the follower reads the GPU bookings (label `backend` of each GPU's rail Interface +
the /64 EDA rendered on that port = hosts.sh gpu_state) and the tenant VirtualNetworks, then:
  HOSTS    runs `bash hosts.sh <host>` (the one host configurator; deploy phase hosts runs it too) for every host whose
           state changed, hosts in parallel: a GPU server whose GPUs were booked, moved or released (GPU VM rail /64 +
           frontend leg), storage-1 when a tenant VPC appears or goes (that tenant's storage netns N.N.N.250), and any
           host whose sim pod was recreated or restarted (its network config lived in the old one; pods re-read every
           10 s). First cycle = every host once. A failed run is retried 30 s later.
  TRAFFIC  starts / stops / re-points only the iperf3 flows that changed: right after a host was configured, when the
           bookings or VPCs change, and as a repair check (restarts a sender that died) every 5 s for 60 s after a
           change or while a sender retries, else every 30 s. A flow whose host is not configured yet is left alone.
CPU (measured 2026-12-07 on a 60-core Kind host): lab reads go through one `kubectl proxy` (plain kubectl calls every 2 s
= 1.45 cores); the EDA /64 query only on a label change; ≈0.26 cores at a flat 15 s repair check, less at 30 s.

Flows (desired state, rebuilt from the live lab every check). DECIDED owner 2026-12-07: "when i start the traffic
script there should be no traffic on the fabric, when i provision tenants then traffic should … flow between the
provisioned GPUs in the backend and frontend … and in the frontend from the tenant gpu frontend to storage and/or
shared service" ⇒ no tenant = no flow at all; every flow belongs to a tenant:
  backend   per tenant: booked GPUs in order (server, GPU) paired 1-2, 3-4, …; an odd last GPU pairs with the tenant's
            first one; at most --pairs pairs per tenant. iperf3 --bidir IPv6 over the rail NICs (<EDA /64>::2),
            2 streams each way (ECMP over the E/W spines when the two GPUs sit on different rails)
  frontend  the same pairs, --bidir over the tenant VLAN (N.N.N.<GPU> <-> N.N.N.<GPU>); tenants with a VPC only
  storage   EVERY booked GPU of a tenant with a VPC -> its OWN storage N.N.N.250 (storage-1 netns tenantN, on the
            tenant VLAN, no route leaking; per-tenant storage since 2026-12-07, owner Q1-Q3 A; islands too)
  shared    the GPUs of a tenant whose VPC reaches the shared services -> shared-service 192.168.20.10 (leaking)
  islands: backend + frontend + storage · GPU booked without a VPC yet: backend only
Ports are fixed per flow, so the follower recognises its own processes after a restart (GPU number SG 11-44, GPU
index (S-1)*4+(G-1) 0-15): backend 5300+SG, storage 5350+index, frontend 5400+SG, shared 5450+index. Range
5300-5499 = this job only: stop never touches other tools' iperf3 (verify.sh uses 5201, upgrade/traffic.py pings).
Rate (DECIDED owner 2026-12-07: "20mbps is too much, slowing down the server"): default 2M per stream (was 20M) =
rail link 4 Mb/s each way, GPU frontend leg 6 Mb/s (yellow on the map, PortTrafficHigh warning from 1 Mb/s), storage
ports 2 Mb/s per GPU (orange from ~5 GPUs). Measured: 4 x 20M through one leaf = +2.6 host cores, 4 x 2M = +0.4.
Files: .state/traffic.{pid,log,json}. It exits by itself when namespace neocloud is gone (destroy.sh stops it first).
"""
import argparse, glob, http.client, ipaddress, json, os, shutil, signal, socket, subprocess, sys, tempfile, threading, time
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, ".state")
PIDF, LOGF, STATEF = (os.path.join(STATE, f"traffic.{x}") for x in ("pid", "log", "json"))
LEGACY_FILES = [os.path.join(STATE, f"{n}.{x}") for n in ("neocloud-traffic", "follower") for x in ("pid", "json")]  # old names
HOSTS_SH = os.path.join(HERE, "hosts.sh")


def _kubectl(root):
    """kubectl: env KUBECTL, else the wrapper ./deploy.sh saved in .state/, else plain kubectl"""
    st = os.path.join(root, ".state", "kubectl")
    k = os.environ.get("KUBECTL", "")
    return k if k not in ("", "kubectl") else (st if os.access(st, os.X_OK) else "kubectl")


K = _kubectl(HERE)
NS = "neocloud"
STORAGE = "storage-1"                      # tenant N's storage = N.N.N.250 in storage-1's netns tenantN (hosts.sh)
SHARED = ("shared-service", "192.168.20.10")
HOSTS = ["shared-service", "storage-1"] + [f"gpu-server-{s}" for s in range(1, 5)]    # = hosts.sh ORDER = the sims
TRAFFIC_FAST, TRAFFIC_SLOW = 5, 30        # s: traffic re-check (a dead sender restarted): every 5 s for 60 s after a
                                           # change or while a sender retries, else every 30 s (WHY: one check = 6
                                           # kubectl exec ≈ 3 cpu-s; measured 2026-12-07: 0.26 cores at a flat 15 s)
RETRY = 30                                 # s: a failed hosts.sh run is retried after this


def run_cmd(args, timeout=60, **kw):
    """-> (rc, stdout, stderr); a timeout = rc 124, never an exception"""
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, start_new_session=True, **kw)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


def sh(host, script, timeout=30):
    """run a shell script inside a host sim (stdin = the script); -> (rc, stdout)"""
    rc, out, _ = run_cmd([K, "-n", "eda-system", "exec", "-i", f"deploy/cx-{NS}--{host}-sim", "-c", host, "--",
                          "sh", "-s"], timeout=timeout, input=script)
    return rc, out


def norm(a):
    try:
        return str(ipaddress.ip_address(a))
    except ValueError:
        return a


# ---------------------------------------------------------------- the live lab
EQL = (".namespace.node.srl.interface.subinterface.ipv6.address fields [ip-prefix] "
       "where (.namespace.node.srl.interface.subinterface.index = 1)")          # = hosts.sh gpu_state


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.unix_path)


class Lab:
    """reads the live lab cheaply (WHY measured 2026-12-07: one kubectl call = 0.5-1.2 s CPU on this CRD-heavy EDA
    cluster; reading the lab with kubectl calls every 2 s = 1.45 cores): every Kubernetes list goes through ONE
    long-lived `kubectl proxy` on a private unix socket (dir mode 0700; fallback `kubectl get --raw`), and the EDA /64
    query (edactl in eda-toolbox) runs only when a GPU label changed, a booked GPU's /64 is still pending (≤60 s), or
    every 30 s."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="neocloud-traffic-")
        self.sock = os.path.join(self.dir, "kube.sock")
        self.proxy, self.ver = None, {}
        self.pf, self.pf_t, self.labels, self.labels_t = None, 0.0, None, 0.0

    def _proxy_ok(self):
        if self.proxy is not None and self.proxy.poll() is None:
            return True
        try:
            os.remove(self.sock)
        except OSError:
            pass
        self.proxy = subprocess.Popen([K, "proxy", f"--unix-socket={self.sock}"], stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(100):
            if os.path.exists(self.sock):
                return True
            if self.proxy.poll() is not None:
                return False
            time.sleep(0.05)
        return False

    def get(self, path):
        """-> (HTTP status, parsed JSON or None); status 0 = no answer at all"""
        if self._proxy_ok():
            try:
                c = _UnixHTTP(self.sock, 20)
                c.request("GET", path, headers={"Host": "localhost", "Accept": "application/json"})
                r = c.getresponse()
                body = r.read()
                c.close()
                return r.status, (json.loads(body) if r.status == 200 else None)
            except (OSError, ValueError, http.client.HTTPException):
                pass
        rc, out, err = run_cmd([K, "get", "--raw", path])                    # fallback: one kubectl call
        if rc:
            return (404 if "NotFound" in err else 0), None
        try:
            return 200, json.loads(out)
        except ValueError:
            return 0, None

    def items(self, group, plural, ns, selector=""):
        """list a namespaced resource -> items or None; group "" = core v1; EDA groups at their preferred version"""
        if group and group not in self.ver:
            st, d = self.get(f"/apis/{group}")
            if st != 200:
                return None
            self.ver[group] = d["preferredVersion"]["version"]
        base = f"/apis/{group}/{self.ver[group]}" if group else "/api/v1"
        st, d = self.get(f"{base}/namespaces/{ns}/{plural}" + (f"?labelSelector={quote(selector)}" if selector else ""))
        if st != 200:
            self.ver.pop(group, None)                                         # re-discover after an upgrade
            return None
        return d.get("items", [])

    def ns_gone(self):
        return self.get(f"/api/v1/namespaces/{NS}")[0] == 404

    def gpu_rows(self):
        """None when EDA/k8s could not be read, else [(server, gpu, tenant code|"-", /64 prefix|"-")] for all 16 GPUs:
        tenant = live `backend` label of the GPU's rail Interface, prefix = the /64 EDA rendered (= hosts.sh gpu_state)"""
        ifs = self.items("interfaces.eda.nokia.com", "interfaces", NS, "role=gpu")
        if ifs is None:
            return None
        lab = sorted((i["metadata"].get("labels", {}).get("host", ""), i["metadata"].get("labels", {}).get("rail", ""),
                      i["metadata"].get("labels", {}).get("backend", "")) for i in ifs)
        now = time.time()
        if lab != self.labels:
            self.labels, self.labels_t = lab, now
        rows = self._join(lab, self.pf or {})
        pending = any(t != "-" and p == "-" for _, _, t, p in rows)
        if self.pf is None or self.pf_t < self.labels_t or now - self.pf_t >= 30 or (pending and now - self.labels_t < 60):
            rc, out, _ = run_cmd([K, "-n", "eda-system", "exec", "deploy/eda-toolbox", "--", "edactl", "-n", NS, "query", EQL])
            if rc:
                return None
            pf = {}
            for line in out.splitlines():
                f = line.split()
                if len(f) >= 5 and f[4].startswith("fd"):
                    pf[(f[1], f[2])] = f[4][:-6] if f[4].endswith("::1/64") else f[4]
            self.pf, self.pf_t = pf, now
            rows = self._join(lab, pf)
        return rows

    @staticmethod
    def _join(lab, pf):
        rows = []
        for host, rail, be in lab:
            if not host.startswith("gpu-server-") or not rail.isdigit():
                continue
            t = (be[6:] if be.startswith("tenant") else be) or "-"
            rows.append((host, int(rail), t, pf.get((f"be-rail-{rail}", f"ethernet-1/{host.rsplit('-', 1)[1]}"), "-")))
        return sorted(rows, key=lambda r: (r[0], r[1]))

    def tenant_vpcs(self):
        """None when the VN list fails, else {tenant code "6": True if its VPC leaks to shared-services}"""
        vns = self.items("services.eda.nokia.com", "virtualnetworks", NS)
        if vns is None:
            return None
        return {v["metadata"]["name"][6:]: bool(v["spec"]["routers"][0]["spec"].get("routeLeaking")) for v in vns
                if v["metadata"]["name"].startswith("tenant") and v["metadata"]["name"][6:].isdigit()}

    def sim_pods(self):
        """None on error, else {host: "<pod name>#<restarts>"} of the Running host sims (a host missing = not running)"""
        pods = self.items("", "pods", "eda-system", f"cx-node-namespace={NS}")
        if pods is None:
            return None
        best = {}
        for p in pods:
            md, st = p["metadata"], p.get("status", {})
            h = md.get("labels", {}).get("cx-pod-name")
            if h not in HOSTS or st.get("phase") != "Running" or md.get("deletionTimestamp"):
                continue
            ident = (md["creationTimestamp"], f'{md["name"]}#{sum(c.get("restartCount", 0) for c in st.get("containerStatuses", []))}')
            if h not in best or ident > best[h]:
                best[h] = ident
        return {h: v[1] for h, v in best.items()}

    def close(self):
        if self.proxy is not None and self.proxy.poll() is None:
            self.proxy.terminate()
            try:
                self.proxy.wait(5)
            except subprocess.TimeoutExpired:
                self.proxy.kill()
        shutil.rmtree(self.dir, ignore_errors=True)


def gpu_no(server, g):
    return 10 * int(server.rsplit("-", 1)[1]) + g


def gpu_idx(server, g):
    return (int(server.rsplit("-", 1)[1]) - 1) * 4 + (g - 1)        # 0-15


def describe(h, part):
    """one line: what a host is configured for"""
    if h == STORAGE:
        return "tenant VPCs " + (" ".join(f"tenant{t}" for t in part) or "none") + " (one storage netns each)"
    if h.startswith("gpu-server-"):
        return " ".join(f"GPU{gpu_no(s, g)}=" + ("free" if t == "-" else f"tenant{t}" + ("" if p != "-" else "(/64 pending)"))
                        for s, g, t, p in part)
    return "shared-services VLAN 111, 192.168.20.10"


# ---------------------------------------------------------------- traffic: desired state
def desired(rate, pairs, booked, vpcs):
    """-> {key: flow}; flow = dict(label, port, src (host, netns), dst (host, netns), client, server, need [(host,
    netns, ip)]). booked = [(server, gpu, tenant, prefix)] with tenant + prefix set. No booked GPU = no flow."""
    want = {}

    def add(kind, port, label, src, dst, client, need):
        want[f"{kind}:{port}"] = dict(label=label, port=port, src=src, dst=dst, client=client,
                                      server=f"iperf3 -s -D -p {port}", need=need)

    for t in sorted({b[2] for b in booked}, key=int):
        mine = [b for b in booked if b[2] == t]
        fe = lambda b: f"{t}.{t}.{t}.{gpu_no(b[0], b[1])}"           # tenant N frontend = N.N.N.<GPU number>
        prs = list(zip(mine[0::2], mine[1::2]))[:pairs]
        if len(mine) % 2 and len(mine) > 2 and len(prs) < pairs:
            prs.append((mine[-1], mine[0]))                       # odd last GPU pairs with the tenant's first GPU
        for a, z in prs:
            na, nz = gpu_no(a[0], a[1]), gpu_no(z[0], z[1])
            src, dst = (a[0], f"gpu{a[1]}"), (z[0], f"gpu{z[1]}")
            add("backend", 5300 + na, f"backend  tenant{t}: GPU {na} <-> GPU {nz} (rail {a[1]} <-> rail {z[1]})",
                src, dst, f"iperf3 -6 -c {norm(z[3] + '::2')} -p {5300 + na} -b {rate} -P 2 --bidir -t 86400",
                [(*src, norm(f"{a[3]}::2")), (*dst, norm(f"{z[3]}::2"))])
            if t in vpcs:                                           # frontend leg exists only with a VPC
                add("frontend", 5400 + na, f"frontend tenant{t}: GPU {na} <-> GPU {nz} ({fe(a)} <-> {fe(z)})",
                    src, dst, f"iperf3 -c {fe(z)} -B {fe(a)} -p {5400 + na} -b {rate} --bidir -t 86400",
                    [(*src, fe(a)), (*dst, fe(z))])
        if t not in vpcs:                # no VPC yet: no frontend leg, no storage, no shared services
            continue
        st_ip, st_ns = f"{t}.{t}.{t}.250", f"tenant{t}"
        for b in mine:                   # EVERY booked GPU, so every GPU server's frontend bond moves
            n, i, src = gpu_no(b[0], b[1]), gpu_idx(b[0], b[1]), (b[0], f"gpu{b[1]}")
            add("storage", 5350 + i, f"storage  tenant{t}: GPU {n} -> {STORAGE} {st_ns} ({st_ip})", src,
                (STORAGE, st_ns), f"iperf3 -c {st_ip} -B {fe(b)} -p {5350 + i} -b {rate} -t 86400",
                [(*src, fe(b)), (STORAGE, st_ns, st_ip)])
            if not vpcs[t]:              # island: no path to the shared services
                continue
            add("shared", 5450 + i, f"shared   tenant{t}: GPU {n} -> {SHARED[0]} ({SHARED[1]})", src, (SHARED[0], "-"),
                f"iperf3 -c {SHARED[1]} -B {fe(b)} -p {5450 + i} -b {rate} -t 86400", [(*src, fe(b))])
    return want


# ---------------------------------------------------------------- traffic: live state (what runs in the sims)
PROBE = r"""for p in $(pgrep -x iperf3); do
  printf 'P|%s|%s|%s\n' "$p" "$(ip netns identify $p 2>/dev/null)" "$(tr '\0' ' ' </proc/$p/cmdline 2>/dev/null)"
done
for n in $(ip netns list 2>/dev/null | awk '{print $1}'); do
  for a in $(ip netns exec $n ip -o addr show 2>/dev/null | awk '{split($4, x, "/"); print x[1]}'); do echo "A|$n|$a"; done
done
echo END"""


def probe_all():
    """-> {host: {"procs": [(pid, netns, cmdline)], "addrs": {(netns, ip)}}} for the hosts that answered"""
    res = {}

    def one(h):
        rc, out = sh(h, PROBE)
        if rc or "END" not in out:
            return
        procs, addrs = [], set()
        for line in out.splitlines():
            f = line.split("|", 3)
            if f[0] == "P" and len(f) == 4:
                procs.append((f[1], f[2] or "-", f[3].strip()))
            elif f[0] == "A" and len(f) == 3:
                addrs.add((f[1], norm(f[2])))
        res[h] = {"procs": procs, "addrs": addrs}

    th = [threading.Thread(target=one, args=(h,)) for h in HOSTS]
    [t.start() for t in th]
    [t.join() for t in th]
    return res


def is_mine(cmd):
    f = cmd.split()
    return "-p" in f and f.index("-p") + 1 < len(f) and f[f.index("-p") + 1][:2] in ("53", "54")


def nsx(netns, cmd):
    return cmd if netns == "-" else f"ip netns exec {netns} {cmd}"


def reconcile(rate, pairs, booked, vpcs, log, memo, busy=frozenset()):
    """compare desired with live, kill what is wrong, start what is missing -> [(flow label, state)].
    busy = hosts not configured for their current state (hosts.sh run in progress or failed, sim pod not running or
    restarted and not re-applied yet): their wanted flows are left as they are until the host is configured (WHY
    measured 2026-12-07: receivers started in a restarted shared-service pod before its bond config ⇒ senders died)"""
    want = desired(rate, pairs, booked, vpcs)
    live = probe_all()
    waiting, tried = memo.setdefault("waiting", set()), memo.setdefault("tried", {})   # tried: key -> start count
    srv_want = {}                                  # host -> {(netns, server cmd)}
    cli_want = {}                                  # host -> {(netns, client cmd)}
    for f in want.values():
        srv_want.setdefault(f["dst"][0], set()).add((f["dst"][1], f["server"]))
        cli_want.setdefault(f["src"][0], set()).add((f["src"][1], f["client"]))
    kills, starts_srv, starts_cli, states = {}, {}, {}, []
    for h, st in live.items():                     # 1. kill own processes that are not wanted (exactly) any more
        for pid, netns, cmd in st["procs"]:
            if not is_mine(cmd):
                continue
            ok = (netns, cmd) in srv_want.get(h, set()) or (netns, cmd) in cli_want.get(h, set())
            if not ok:
                kills.setdefault(h, []).append(pid)
    ever = memo.setdefault("ever", set())          # flows that ran once (a new start = "restarted")
    for k in [k for k in tried if k not in want]:  # flow no longer wanted: forget its tries
        del tried[k]
    for k in [k for k in waiting | ever if k not in want]:
        waiting.discard(k)
        ever.discard(k)
    for key, f in sorted(want.items(), key=lambda kv: kv[1]["port"]):
        (sh_, sns), (dh, dns) = f["src"], f["dst"]
        if sh_ not in live or dh not in live:
            states.append((f["label"], "unknown (host did not answer)"))
            continue
        running = lambda h, ns, c: any(n == ns and cmd == c and pid not in kills.get(h, [])
                                       for pid, n, cmd in live[h]["procs"])
        mid = sorted(({sh_, dh} | {h for h, _, _ in f["need"]}) & busy)
        if mid:                                    # a host of this flow is not configured (yet): touch nothing now
            states.append((f["label"], "running" if running(sh_, sns, f["client"]) else
                           f"waiting: {', '.join(mid)} not configured yet (see hosts)"))
            continue
        missing = [f"{ip} in {h}/{ns}" for h, ns, ip in f["need"] if (ns, ip) not in live[h]["addrs"]]
        if missing:
            states.append((f["label"], "waiting: no address " + ", ".join(missing) +
                           " (its hosts.sh run failed or EDA has not rendered it yet: see hosts above)"))
            if key not in waiting:
                log(f"waiting  {f['label']}: no address yet ({', '.join(missing)})")
                waiting.add(key)
            continue
        waiting.discard(key)
        cli_up = running(sh_, sns, f["client"])
        if cli_up and tried.get(key):
            if tried[key] > 1:
                log(f"running  {f['label']} (after {tried[key]} tries)")
            tried[key] = 0
        if not running(dh, dns, f["server"]):
            starts_srv.setdefault(dh, []).append(nsx(dns, f["server"]))
            cli_up = False                         # a client without its server is dead or about to die
            if running(sh_, sns, f["client"]):
                kills.setdefault(sh_, []).extend(p for p, n, c in live[sh_]["procs"] if n == sns and c == f["client"])
        if not cli_up:
            starts_cli.setdefault(sh_, []).append((f["label"], nsx(sns, f["client"]), key))
        states.append((f["label"], "running" if cli_up else "starting"))
    for h, pids in kills.items():
        sh(h, "kill " + " ".join(sorted(set(pids))) + " 2>/dev/null; true")
    if kills:
        n = sum(len(set(p)) for p in kills.values())
        log(f"stopped  {n} process(es) of flows that changed or ended: " + ", ".join(sorted(kills)))
    for h, cmds in starts_srv.items():             # 2. receivers first (they daemonise at once)
        sh(h, "\n".join(cmds) + "\ntrue")
    if starts_srv:
        time.sleep(0.5)
    for h, items in starts_cli.items():            # 3. senders, detached (all fds closed, or kubectl exec hangs)
        sh(h, "\n".join(f"nohup {c} </dev/null >/dev/null 2>&1 &" for _, c, _ in items) + "\ntrue")
        for label, _, key in items:
            tried[key] = tried.get(key, 0) + 1
            if tried[key] == 1:
                log(f"{'restarted' if key in ever else 'started  '} {label}")
                ever.add(key)
            elif tried[key] == 2:
                log(f"retrying {label} (sender exited: path or receiver not ready yet; retried every check, quietly)")
    return states


# ---------------------------------------------------------------- the follower process
class Follower:
    def __init__(self, a):
        self.a = a
        self.lock = threading.Lock()               # guards the host bookkeeping below + the log
        self.wake = threading.Event()              # a host run finished / SIGTERM: check again now
        self.stop_now = threading.Event()
        self.applied, self.hstate, self.busy, self.retry_at = {}, {}, set(), {}
        self.lab, self.pods = Lab(), None
        self.host_done = False                     # a host run finished since the last traffic check
        self.memo, self.flows, self.flow_sig = {}, [], None
        self.last_lab, self.last_traffic, self.last_change = None, 0.0, time.time()
        self.read_failed, self.ready = False, False

    def log(self, tag, *lines):
        t = time.strftime("%H:%M:%S")
        with self.lock:
            print("\n".join(f"{t} {tag:8} {l}" if i == 0 else f"{'':18}{l}" for i, l in enumerate(lines)), flush=True)

    def configure(self, h, sig, why):
        """worker thread: one hosts.sh run for host h"""
        t0 = time.time()
        rc, out, err = run_cmd(["bash", HOSTS_SH, h], timeout=600, env=dict(os.environ, KUBECTL=K))
        body = [l for l in out.splitlines() if l.strip()]
        if rc:
            body += [l for l in err.splitlines() if l.strip()][-5:] + [f"FAILED (rc {rc}): retried in {RETRY} s"]
        self.log("hosts", f"{h} {'configured' if rc == 0 else 'NOT configured'} in {time.time() - t0:.0f} s:", *body)
        with self.lock:
            self.busy.discard(h)
            if rc == 0:
                self.applied[h] = sig
                self.hstate[h] = dict(state="configured", since=time.time(), what=why)
            else:
                self.retry_at[h] = time.time() + RETRY
                self.hstate[h] = dict(state=f"FAILED rc {rc}, retry {time.strftime('%H:%M:%S', time.localtime(self.retry_at[h]))}",
                                      since=time.time(), what=why)
            self.host_done = True
        self.wake.set()

    def tick(self):
        now = time.time()
        rows, vpcs, self.pods = self.lab.gpu_rows(), self.lab.tenant_vpcs(), self.lab.sim_pods()
        if rows is None or vpcs is None or self.pods is None:
            if not self.read_failed:
                self.log("follower", "EDA / kubectl read failed: nothing changed (tried again every check)")
            self.read_failed = True
            return
        if self.read_failed:
            self.log("follower", "EDA / kubectl read OK again")
            self.read_failed = False
        # 1. HOSTS: every host whose bookings / VPCs / sim pod changed gets one hosts.sh run (in parallel)
        for h in HOSTS:
            pod = self.pods.get(h)
            part = (tuple(r for r in rows if r[0] == h) if h.startswith("gpu-server-")
                    else tuple(sorted(vpcs, key=int)) if h == STORAGE else ())
            sig, why = (pod, part), describe(h, part)
            with self.lock:
                if pod is None:
                    if self.hstate.get(h, {}).get("state") != "sim pod not running":
                        self.hstate[h] = dict(state="sim pod not running", since=now, what="")
                        news = True
                    else:
                        news = False
                elif sig == self.applied.get(h) or h in self.busy or now < self.retry_at.get(h, 0):
                    continue
                else:
                    news = None
                    prev = self.applied.get(h)
                    self.busy.add(h)
                    self.hstate[h] = dict(state="configuring", since=now, what=why)
            if pod is None:
                if news:
                    self.log("hosts", f"{h}: sim pod not running: configured once it runs again")
                continue
            note = "" if prev is None or prev[0] == pod else "  (sim pod restarted: its config is re-applied)"
            self.log("hosts", f"{h}: {why}{note} -> configuring")
            threading.Thread(target=self.configure, args=(h, sig, why), daemon=True).start()
        # 2. TRAFFIC: after a host run, on a booking / VPC change, else every TRAFFIC_FAST / TRAFFIC_SLOW s
        if self.a.traffic:
            lab = (tuple(rows), tuple(sorted(vpcs.items())))
            with self.lock:
                hd, self.host_done = self.host_done, False
                busy = frozenset(h for h in HOSTS if h in self.busy or self.hstate.get(h, {}).get("state") != "configured")
            if hd or lab != self.last_lab:
                self.last_change = now
            fast = now - self.last_change < 60 or any(self.memo.get("tried", {}).values())
            if hd or lab != self.last_lab or now - self.last_traffic >= (TRAFFIC_FAST if fast else TRAFFIC_SLOW):
                booked = sorted((r for r in rows if r[2].isdigit() and r[3] != "-"), key=lambda r: (int(r[2]), r[0], r[1]))
                self.flows = reconcile(self.a.rate, self.a.pairs, booked, vpcs, lambda m: self.log("traffic", m),
                                       self.memo, busy)
                self.last_lab, self.last_traffic = lab, time.time()
                sig = tuple((l, s in ("running", "starting")) for l, s in self.flows)
                if sig != self.flow_sig:
                    up = sum(1 for _, s in self.flows if s in ("running", "starting"))
                    self.log("traffic", f"flows: {up} sending, {len(self.flows) - up} waiting / unknown" if self.flows
                             else "flows: none (no tenant GPU booked: the fabric stays silent)")
                    self.flow_sig = sig
        with self.lock:
            done = (not self.busy and all(h in self.hstate for h in HOSTS)
                    and (not self.a.traffic or (not self.host_done and self.last_traffic > 0)))
        if done and not self.ready:
            self.ready = True
            n = sum(1 for h in HOSTS if self.hstate[h]["state"] == "configured")
            up = sum(1 for _, s in self.flows if s in ("running", "starting"))
            self.log("follower", f"READY for tenant provisioning: {n}/{len(HOSTS)} hosts configured, "
                     + (f"{up} flow(s) sending" if self.a.traffic else "traffic off (--no-traffic)")
                     + "; following every change from now on")

    def save(self):
        tmp = STATEF + ".tmp"
        with self.lock:
            d = {"time": time.time(), "pid": os.getpid(), "ready": self.ready, "interval": self.a.interval,
                 "rate": self.a.rate, "traffic": self.a.traffic, "read_failed": self.read_failed,
                 "hosts": {h: self.hstate.get(h, {"state": "not checked yet", "since": 0, "what": ""}) for h in HOSTS},
                 "flows": [{"flow": l, "state": s} for l, s in self.flows]}
        with open(tmp, "w") as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, STATEF)


def run(a):
    """the follower loop (started detached by `start`)"""
    signal.signal(signal.SIGURG, signal.SIG_IGN)                 # Go's kubectl preemption signals (see eda-demo skill)
    fo = Follower(a)
    signal.signal(signal.SIGTERM, lambda *_: (fo.stop_now.set(), fo.wake.set()))
    with open(PIDF, "w") as f:
        f.write(f"{os.getpid()}\n")
    fo.log("follower", f"up (pid {os.getpid()}): hosts" + (f" + traffic ({a.rate} per stream, max {a.pairs} GPU pairs "
           "per tenant)" if a.traffic else " only (--no-traffic)") + f", lab re-read every {a.interval} s")
    last_ns = 0.0
    try:
        while not fo.stop_now.is_set():
            if time.time() - last_ns >= 15:
                last_ns = time.time()
                if fo.lab.ns_gone():
                    fo.log("follower", f"namespace {NS} gone (lab destroyed): follower exits")
                    break
            fo.wake.clear()
            fo.tick()
            fo.save()
            fo.wake.wait(a.interval)
    finally:
        fo.lab.close()
        fo.log("follower", "stopped")


# ---------------------------------------------------------------- commands
def follower_pids():
    """every follower on this machine, from any copy of this folder (one machine may hold several clones), plus the
    two forms it replaced on 2026-12-07 (`traffic/neocloud-traffic.py run`, `bash hosts.sh --follow`); the directory must
    hold hosts.sh, so upgrade/traffic.py never matches"""
    pids = []
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) in (os.getpid(), os.getppid()):
            continue
        try:
            argv = [x.decode(errors="replace") for x in open(f"/proc/{d}/cmdline", "rb").read().split(b"\0") if x]
        except OSError:
            continue
        for x in argv:
            here = os.path.join(f"/proc/{d}/cwd", x) if not x.startswith("/") else x
            if (x.endswith(("traffic.py", "follower.py")) and "run" in argv            # this script (follower.py = its first name)
                    and os.path.exists(os.path.join(os.path.dirname(here), "hosts.sh"))) \
                    or (x.endswith("neocloud-traffic.py") and "run" in argv) or (x.endswith("hosts.sh") and "--follow" in argv):
                pids.append(int(d))
                break
    return sorted(pids)


def proxy_pids():
    """`kubectl proxy` processes of followers (socket in a neocloud-traffic-* temp dir), left by a killed follower"""
    pids = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            argv = [x.decode(errors="replace") for x in open(f"/proc/{d}/cmdline", "rb").read().split(b"\0") if x]
        except OSError:
            continue
        if "proxy" in argv and any(x.startswith("--unix-socket=") and ("/neocloud-traffic-" in x or "/neocloud-follower-" in x) for x in argv):
            pids.append(int(d))
    return pids


def stop_flows():
    th = [threading.Thread(target=sh, args=(h, "pkill -f 'iperf3 .*-p 5[34][0-9][0-9]'; true")) for h in HOSTS]
    [t.start() for t in th]
    [t.join() for t in th]


def stop(quiet=False):
    pids = follower_pids()
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    for _ in range(150):                                         # let them finish their check, so they start nothing new
        if not any(os.path.exists(f"/proc/{p}") for p in pids):
            break
        time.sleep(0.2)
    else:
        for p in pids:
            if os.path.exists(f"/proc/{p}"):
                os.kill(p, signal.SIGKILL)
    for pid in proxy_pids():                                     # orphans of a follower that was SIGKILLed
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    for d in glob.glob(os.path.join(tempfile.gettempdir(), "neocloud-traffic-*")) + glob.glob(os.path.join(tempfile.gettempdir(), "neocloud-follower-*")):
        shutil.rmtree(d, ignore_errors=True)
    for f in [PIDF, STATEF] + LEGACY_FILES:
        if os.path.exists(f):
            os.remove(f)
    stop_flows()
    if not quiet:
        print(f"stopped: {len(pids)} follower process(es) and every demo flow (iperf3 ports 5300-5499); "
              "host config stays as it is")


def read_state():
    try:
        with open(STATEF) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def tail(off, until):
    """print the log from byte offset off until until() returns something; -> (offset, that)"""
    while True:
        try:
            with open(LOGF, "rb") as f:
                f.seek(off)
                chunk = f.read()
            off += len(chunk)
            if chunk:
                sys.stdout.write(chunk.decode(errors="replace"))
                sys.stdout.flush()
        except OSError:
            pass
        r = until()
        if r:
            return off, r
        time.sleep(0.5)


def start(a):
    stop(quiet=True)
    os.makedirs(STATE, exist_ok=True)
    off = os.path.getsize(LOGF) if os.path.exists(LOGF) else 0
    cmd = [sys.executable, os.path.abspath(__file__), "run", "--rate", a.rate, "--pairs", str(a.pairs),
           "--interval", str(a.interval)] + ([] if a.traffic else ["--no-traffic"])
    with open(LOGF, "a") as lf:
        p = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True, cwd=HERE, env=dict(os.environ, KUBECTL=K))
    with open(PIDF, "w") as f:
        f.write(f"{p.pid}\n")
    print(f"follower started in the background (pid {p.pid}); first cycle: every host once"
          + (" + the flows of the tenants that exist now" if a.traffic else "") + " …")
    t0 = time.time()
    off, why = tail(off, lambda: "dead" if p.poll() is not None else "ready" if read_state().get("ready")
                    else "slow" if time.time() - t0 > 600 else None)
    if why == "dead":
        sys.exit(f"the follower exited (rc {p.returncode}): see the lines above (log {LOGF})")
    if why == "slow":
        print("first cycle still not complete after 10 min; the follower keeps trying: python3 traffic.py status")
    print("stop: python3 traffic.py stop      state: python3 traffic.py status      log: python3 traffic.py log")
    if a.detach or not sys.stdout.isatty():
        return
    print("— live log (Ctrl-C leaves the view; the follower keeps running) —")
    try:
        tail(off, lambda: "dead" if p.poll() is not None else None)
        print("the follower stopped")
    except KeyboardInterrupt:
        print("\nleft the live view; the follower keeps running (python3 traffic.py stop ends it)")


def status():
    pids = follower_pids()
    if len(pids) > 1:
        print(f"WARNING: {len(pids)} followers run (pids {pids}; another copy of this folder or an old form?): "
              "python3 traffic.py start fixes it")
    d = read_state()
    if pids:
        age = f", last check {int(time.time() - d['time'])} s ago" if d.get("time") else ""
        mode = (f"traffic {d['rate']} per stream" if d.get("traffic") else "hosts only") if d else ""
        print(f"follower: running (pid {pids[0]}{age}, every {d.get('interval', '?')} s, {mode}"
              f"{', READY' if d.get('ready') else ', first cycle not complete'})"
              + ("  !! last EDA/kubectl read FAILED" if d.get("read_failed") else ""))
        print("hosts:")
        for h, s in d.get("hosts", {}).items():
            t = time.strftime("%H:%M:%S", time.localtime(s["since"])) if s.get("since") else ""
            print(f"  {h:15} {s['state']:13.40} {t:9} {s.get('what', '')}")
        if d.get("traffic"):
            fl = d.get("flows", [])
            print("flows:" + ("" if fl else " none (no tenant GPU booked: the fabric stays silent)"))
            for f in fl:
                print(f"  {f['state']:9.9} {f['flow']}" if f["state"] in ("running", "starting")
                      else f"  {'waiting':9} {f['flow']}\n            {f['state']}")
    else:
        print("follower: not running (hosts and traffic do not follow tenant changes): python3 traffic.py start")
    total = 0
    for h in HOSTS:
        _, out = sh(h, "pgrep -a iperf3; true")
        mine = [l for l in out.splitlines() if is_mine(l)]
        cl = [l for l in mine if " -c " in l]
        total += len(cl)
        if mine:
            print(f"  {h:15} senders {len(cl)}  receivers {len(mine) - len(cl)}")
    print(f"demo traffic: {total} sending process(es) in the sims" + ("" if total else " (none)"))


def show_log():
    if not os.path.exists(LOGF):
        sys.exit("no log yet (python3 traffic.py start first)")
    try:
        subprocess.run(["tail", "-n", "40", "-F", LOGF])
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["start", "stop", "status", "log", "run"])
    ap.add_argument("--rate", default="2M", help="iperf3 rate per stream (default 2M: owner 2026-12-07, 20M slowed the host)")
    ap.add_argument("--pairs", type=int, default=4, help="max backend GPU pairs per tenant (default 4)")
    ap.add_argument("--interval", type=int, default=2, help="lab re-read period in seconds (default 2)")
    ap.add_argument("--no-traffic", dest="traffic", action="store_false", help="follow the hosts only, no flows")
    ap.add_argument("--detach", action="store_true", help="return after the first cycle (no live log)")
    a = ap.parse_args()
    {"start": lambda: start(a), "stop": stop, "status": status, "log": show_log, "run": lambda: run(a)}[a.action]()
