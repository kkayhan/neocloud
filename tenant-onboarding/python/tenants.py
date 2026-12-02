#!/usr/bin/env python3
"""neocloud — GPU tenancy by file, python + EDA REST API side (owner 2026-12-01): makes EDA match tenants.yaml.

  python3 tenants.py show                       every GPU: number, switch port (LLDP), EDA labels agree, tenant
  python3 tenants.py plan  [tenants.yaml]       what apply would change + an EDA dry run (nothing is committed)
  python3 tenants.py apply [tenants.yaml] [--yes]
                                                plan, then ONE EDA transaction (all or nothing) after a yes

Declarative (owner Q7/Q10, 2026-12-01): the file is the desired state of tenants 6-10 (owner R3-Q3 B: Terraform owns
1-5, ../terraform/tenants.auto.tfvars). A tenant in the file = its VPC exists (also with gpus: []) and exactly its listed
GPUs carry its label; a tenant 6-10 missing from the file = its VPC deleted, its GPUs released. Nothing outside 6-10 is
ever changed: a GPU listed here but booked by tenants 1-5 is refused.
Rules (lib/tenants.py): tenant N = VLAN 100+N, subnet N.N.N.0/24 (gateway .1), GPU SG = N.N.N.SG; GPU SG = GPU G of
GPU Server S. Its switch port is found by LLDP (rail-leaf port whose neighbour announces gpu-server-S / ethG) and must
agree with EDA's port labels (host, rail): any disagreement refuses the WHOLE change, both views printed (owner R2-Q6 A,
strict, as aifabric 2026-11-18).
How (measured 2026-12-01, dry runs 2902-2904): REST transaction items `replace` = create-or-update (identical = no
change), `delete` of an absent object = no-op ⇒ one transaction carries every create/update/delete + the label patches.
Label patches carry a JSON-patch `test` of the port's labels as read (compare-and-swap: a concurrent change makes EDA
refuse the transaction, eda-terraform skill). EDA user `orchestrator` (deploy.sh phase users), so its transactions
show apart from Terraform's (`terraform`) and a human's.
Server side: the tool only talks to EDA; the GPU VMs follow by `bash ../../hosts.sh --follow` (owner R2-Q5 A).
"""
import argparse
import json
import os
import random
import sys
import time
import urllib.parse

import yaml

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "lib"))
import eda_auth  # noqa: E402
import tenants as T  # noqa: E402

RANGE = range(6, 11)                     # this tool's tenants (owner R3-Q3 B)
USER = os.environ.get("ORCH_USER", "orchestrator")
PASSWORD = os.environ.get("ORCH_PASSWORD", USER)
GVK = {"VirtualNetwork": ("services.eda.nokia.com", "v2", "virtualnetworks"),
       "Policy": ("routingpolicies.eda.nokia.com", "v1", "policys"),
       "PrefixSet": ("routingpolicies.eda.nokia.com", "v1", "prefixsets"),
       "Interface": ("interfaces.eda.nokia.com", "v1", "interfaces")}
URL = eda_auth.eda_url()
TOKEN = None


# ---------------------------------------------------------------------------- EDA REST
def login():
    """password grant as the tool's user; concurrent grants of one user fail in Keycloak ⇒ random back-off retries"""
    global TOKEN
    for i in range(6):
        st, tok = eda_auth.user_token(URL, USER, PASSWORD)
        if st == 200:
            TOKEN = tok
            return
        time.sleep(random.uniform(0.5, 2.0))
    sys.exit(f"EDA login as {USER} failed: HTTP {st} {tok} (deploy.sh --phase users creates the user)")


def call(method, path, body=None):
    h = {"Authorization": "Bearer " + TOKEN}
    if body is not None:
        h["Content-Type"] = "application/json"
    st, b = eda_auth.http(method, URL + path, h, json.dumps(body).encode() if body is not None else None)
    try:
        return st, json.loads(b) if b else None
    except ValueError:
        return st, b


def items(kind, selector=None):
    g, v, plural = GVK[kind]
    q = f"?labelSelector={urllib.parse.quote(selector)}" if selector else ""
    st, b = call("GET", f"/apps/{g}/{v}/namespaces/{T.NS}/{plural}{q}")
    if st != 200:
        sys.exit(f"GET {kind} list: HTTP {st} {str(b)[:200]}")
    return {i["metadata"]["name"]: i for i in b.get("items") or []}


def eql(q):
    st, b = call("GET", f"/core/query/v1/eql?namespaces={T.NS}&query={urllib.parse.quote(q)}")
    if st != 200:
        sys.exit(f"EQL query failed: HTTP {st} {str(b)[:200]}")
    return b.get("data") or []


def transaction(crs, description, dry):
    st, b = call("POST", "/core/transaction/v2", {"description": description, "dryRun": dry, "resultType": "normal",
                                                  "retain": True, "crs": crs})
    if st != 200:
        sys.exit(f"EDA refused the transaction (HTTP {st}): {str(b)[:400]}")
    tid = b["id"]
    for _ in range(120):
        st, s = call("GET", f"/core/transaction/v2/result/summary/{tid}")
        if st == 200 and s.get("state") == "complete":
            break
        time.sleep(1)
    st, e = call("GET", f"/core/transaction/v2/result/execution/{tid}")
    errs = list(e.get("generalErrors") or []) if st == 200 else [f"HTTP {st}"]
    for i in (e.get("intentsRun") or []) if st == 200 else []:
        for x in i.get("errors") or []:
            errs.append(f"{i['intentName']['name']}: {x.get('error', {}).get('message', x)}")
    nodes = sorted(n.get("name", "?") for n in (e.get("nodesWithConfigChanges") or [])) if st == 200 else []
    return tid, bool(s.get("success")), nodes, errs


# ---------------------------------------------------------------------------- desired state
def load(path):
    class Strict(yaml.SafeLoader):
        pass

    def no_dupes(loader, node, deep=False):
        keys = [loader.construct_object(k, deep=deep) for k, _ in node.value]
        dup = sorted({str(k) for k in keys if keys.count(k) > 1})
        if dup:
            raise yaml.YAMLError(f"duplicate key(s) {', '.join(dup)} at line {node.start_mark.line + 1}")
        return yaml.SafeLoader.construct_mapping(loader, node, deep)
    Strict.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, no_dupes)
    try:
        doc = yaml.load(open(path), Strict) or {}
    except (OSError, yaml.YAMLError) as e:
        sys.exit(f"{path}: {e}")
    want, leak, errs = {}, {}, []
    for t, v in (doc.get("tenants") or {}).items():
        v = v or {}
        if not isinstance(t, int) or t not in RANGE:
            errs.append(f"tenant {t}: this tool manages tenants 6-10 (1-5 = Terraform, ../terraform/tenants.auto.tfvars)")
            continue
        leak[t] = bool(v.get("shared_services", True))
        for g in v.get("gpus") or []:
            if g not in T.GPUS:
                errs.append(f"tenant {t}: GPU {g} does not exist (11-14, 21-24, 31-34, 41-44)")
            elif g in want:
                errs.append(f"GPU {g} listed twice (tenant {want[g]} and tenant {t})")
            else:
                want[g] = t
        unknown = set(v) - {"gpus", "shared_services"}
        if unknown:
            errs.append(f"tenant {t}: unknown setting(s) {', '.join(sorted(unknown))}")
    if errs:
        sys.exit("tenants.yaml refused, nothing changed:\n  " + "\n  ".join(errs))
    return want, leak


# ---------------------------------------------------------------------------- live state
def discover():
    """GPU number -> {port, lldp ports, label gpu, tenant (label backend), labels}; every one of the 16 GPUs"""
    lldp = {}
    for r in eql('.namespace.node.srl.system.lldp.interface.neighbor fields [system-name, port-id] where '
                 '(.namespace.node.name ~ "^rail-leaf-" and .namespace.node.srl.system.lldp.interface.name ~ "^ethernet-1/[0-9]+$")'):
        s, p = r.get("system-name", ""), r.get("port-id", "")
        if s.startswith("gpu-server-") and s[11:].isdigit() and p.startswith("eth") and p[3:].isdigit():
            port = f'{r[".namespace.node.name"]}-{r[".namespace.node.srl.system.lldp.interface.name"].replace("/", "-")}'
            lldp.setdefault(T.gpu_of(s[11:], p[3:]), []).append(port)
    ports = items("Interface", "role=gpu")
    lab = {n: T.gpu_of(i["metadata"]["labels"]["host"][11:], i["metadata"]["labels"]["rail"]) for n, i in ports.items()
           if i["metadata"].get("labels", {}).get("host", "").startswith("gpu-server-")}
    out = {}
    for g in T.GPUS:
        seen = lldp.get(g, [])
        port = seen[0] if len(seen) == 1 and lab.get(seen[0]) == g else None
        labels = (ports[port]["metadata"].get("labels") or {}) if port else {}
        out[g] = {"port": port, "lldp": seen, "label_gpu": [lab.get(p, "?") for p in seen],
                  "tenant": labels.get("backend", ""), "labels": labels}
    return out


def objects_live():
    live = {}
    for kind in ("VirtualNetwork", "Policy", "PrefixSet"):
        for n, i in items(kind).items():
            live[(kind, n)] = i
    return live


# ---------------------------------------------------------------------------- the diff
def contains(want, have):
    """True when everything the file wants is in the live object. WHY not ==: EDA stores defaults the template does not
    write (eviPool, encapOptions, macLearning, ipMTU, arpTimeoutSeconds …, measured 2026-12-01) ⇒ an exact compare
    planned an 'update' of every tenant VN on every run (EDA dry run: 0 switches)."""
    if isinstance(want, dict):
        return isinstance(have, dict) and all(contains(v, have.get(k)) for k, v in want.items())
    if isinstance(want, list):
        return isinstance(have, list) and len(want) == len(have) and all(contains(w, h) for w, h in zip(want, have))
    return want == have or str(want) == str(have)


def same(kind, want, have):
    """the live object needs no update: everything wanted is there AND the optional fields the template controls are
    absent when the template leaves them out (routeLeaking: an island VN must lose it; found 2026-12-01: the subset
    check alone kept a leaking VN while its policies were deleted ⇒ EDA dry run 2930 failed 'missing dependency')"""
    if not contains(want, have):
        return False
    if kind == "VirtualNetwork":
        return [bool(r.get("spec", {}).get("routeLeaking")) for r in want.get("routers", [])] == \
               [bool(r.get("spec", {}).get("routeLeaking")) for r in (have or {}).get("routers", [])]
    return True


def diff(want, leak, gpus, live):
    """-> (crs, lines, refusals)"""
    crs, lines, refuse = [], [], []
    for g, t in sorted(want.items()):
        gi = gpus[g]
        if not gi["port"]:
            refuse.append(f"GPU {g}: LLDP sees it on {' + '.join(gi['lldp']) or 'no port (no LLDP neighbour announces it)'};"
                          f" EDA labels there say GPU {' / '.join(map(str, gi['label_gpu'])) or '-'}")
        elif gi["tenant"] and not (gi["tenant"][6:].isdigit() and int(gi["tenant"][6:]) in RANGE):
            refuse.append(f"GPU {g} is booked by {gi['tenant']} (Terraform's range 1-5)")
    if refuse:
        return [], [], refuse
    for t in RANGE:                                         # tenant networks
        name = f"tenant{t}"
        if t in leak:
            mine = {(o["kind"], o["metadata"]["name"]): o for o in T.tenant_objects(t, leak[t])}
            for k, o in mine.items():
                cur = live.get(k)
                if cur is None or not same(k[0], o["spec"], cur.get("spec")):
                    crs.append({"type": {"replace": {"value": o}}})
                    lines.append(f"{name}: {'create' if cur is None else 'update'} {k[0]} {k[1]}")
            for kind, n in T.tenant_object_ids(t):
                if (kind, n) in live and (kind, n) not in mine:
                    crs.append({"type": {"delete": {"gvk": dict(zip(("group", "version"), GVK[kind][:2]), kind=kind),
                                                    "name": n, "namespace": T.NS}}})
                    lines.append(f"{name}: delete {kind} {n} ({'island' if not leak[t] else 'not needed'})")
        else:
            for kind, n in T.tenant_object_ids(t):
                if (kind, n) in live:
                    crs.append({"type": {"delete": {"gvk": dict(zip(("group", "version"), GVK[kind][:2]), kind=kind),
                                                    "name": n, "namespace": T.NS}}})
                    lines.append(f"{name}: delete {kind} {n} (tenant not in the file)")
    for g in T.GPUS:                                        # GPU labels
        gi, t = gpus[g], want.get(g)
        target = f"tenant{t}" if t else None
        mine_now = gi["tenant"][6:].isdigit() and int(gi["tenant"][6:]) in RANGE if gi["tenant"] else False
        if target and gi["tenant"] != target:
            op = {"op": "add", "path": "/metadata/labels/backend", "value": target}
            lines.append(f"GPU {g} ({gi['port']}): book for {target}" + (f" (was {gi['tenant']})" if gi["tenant"] else ""))
        elif not target and mine_now and gi["port"]:
            op = {"op": "remove", "path": "/metadata/labels/backend"}
            lines.append(f"GPU {g} ({gi['port']}): release (was {gi['tenant']})")
        else:
            continue
        crs.append({"type": {"patch": {
            "target": {"gvk": {"group": GVK["Interface"][0], "version": GVK["Interface"][1], "kind": "Interface"},
                       "name": gi["port"], "namespace": T.NS},
            "patchOps": [{"op": "test", "path": "/metadata/labels", "value": gi["labels"]}, op]}}})
    return crs, lines, []


# ---------------------------------------------------------------------------- commands
def backend_prefixes():
    """switch port -> the /64 EDA rendered on it (booked ports only; EDAManagedIPv6, allocated by EDA, not by rail)"""
    out = {}
    for r in eql(".namespace.node.srl.interface.subinterface.ipv6.address fields [ip-prefix] where "
                 "(.namespace.node.name ~ \"^rail-leaf-\" and .namespace.node.srl.interface.subinterface.index = 1)"):
        p = r.get("ip-prefix", "")
        if p.startswith("fd"):
            port = f'{r[".namespace.node.name"]}-{r[".namespace.node.srl.interface.name"].replace("/", "-")}'
            out[port] = p.split("::1/")[0] + "::2"
    return out


def show():
    gpus, be = discover(), backend_prefixes()
    print(f"{'GPU':4} {'switch port (LLDP)':28} {'EDA labels':11} {'tenant':14} frontend / backend")
    for g in T.GPUS:
        gi = gpus[g]
        t = gi["tenant"]
        n = int(t[6:]) if t[6:].isdigit() else 0
        addr = f"{T.gpu_ip(n, g)} / {be.get(gi['port'], 'not rendered yet')}" if n else "-"
        port = gi["port"] or (" + ".join(gi["lldp"]) or "no LLDP neighbour")
        agree = "agree" if gi["port"] else f"DISAGREE ({'/'.join(map(str, gi['label_gpu'])) or '-'})"
        owner = t or "free"
        if n:
            owner += " (tf)" if n < 6 else " (py)"
        print(f"{g:<4} {port:28} {agree:11} {owner:14} {addr}")


def plan_or_apply(path, apply, yes):
    want, leak = load(path)
    gpus, live = discover(), objects_live()
    crs, lines, refuse = diff(want, leak, gpus, live)
    if refuse:
        sys.exit("refused, nothing changed (fix the cabling / topology or the file first):\n  " + "\n  ".join(refuse))
    if not crs:
        print("nothing to change: EDA matches " + os.path.basename(path))
        return 0
    print(f"changes ({len(crs)} items, one transaction):\n  " + "\n  ".join(lines))
    desc = f"tenants.yaml: {len(lines)} change(s) to tenants 6-10 (python)"
    tid, ok, nodes, errs = transaction(crs, "DRY RUN " + desc, True)
    print(f"EDA dry run: transaction {tid} {'OK' if ok else 'FAILED'}, switches that would change: "
          f"{len(nodes)} ({', '.join(nodes)})")
    if not ok:
        sys.exit("dry run failed, nothing committed:\n  " + "\n  ".join(errs[:10]))
    if not apply:
        return 0
    if not yes and input("apply? [y/N] ").strip().lower() not in ("y", "yes"):
        print("not applied")
        return 1
    tid, ok, nodes, errs = transaction(crs, desc, False)
    if not ok:
        sys.exit(f"transaction {tid} FAILED, EDA changed nothing:\n  " + "\n  ".join(errs[:10]))
    print(f"applied: transaction {tid}, {len(nodes)} switch(es) changed. GPU VMs follow via hosts.sh --follow.")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("action", choices=["show", "plan", "apply"])
    ap.add_argument("file", nargs="?", default=os.path.join(HERE, "tenants.yaml"))
    ap.add_argument("--yes", action="store_true", help="apply without asking")
    a = ap.parse_args()
    login()
    if a.action == "show":
        return show()
    return plan_or_apply(a.file, a.action == "apply", a.yes)


if __name__ == "__main__":
    sys.exit(main())
