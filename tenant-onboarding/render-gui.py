#!/usr/bin/env python3
"""neocloud — render the GUI act's CR files for tenant2.

  python3 tenant-onboarding/render-gui.py            writes tenant-onboarding/gui/tenant2.yaml + gui/tenant2-noleak.yaml

  tenant2.yaml         tenant2 WITH route leaking to shared-services (= what Terraform builds)
  tenant2-noleak.yaml  tenant2 WITHOUT route leaking (owner 2026-12-01: "we don't do route leaking for tenant2"): an island,
                       no PrefixSet / Policies / routeLeaking, no leak-shared-import edit (was hand-made until the 12-01 redesign)
The internet variant (gui/tenant2-internet.yaml, owner 2026-11-12) left with the internet on 2026-12-01.

Each file = EVERY object the onboarding touches, as the full object you create or edit in the EDA GUI:
  1. the tenant's own objects        = templates/tenant.yaml.tftpl (the SAME template Terraform renders)
  2. the shared objects it edits      = the repo baseline (manifests/*.yaml) + the tenant2 additions (owner Q4 B)
  3. the GPU bookings                 = the GPU rail Interfaces with label backend=tenant2 (4 GPUs: the first 4 free ones of the
                                        baseline = GPU 1-4 of GPU Server 3, the same 4 Terraform picks with gpus = 4)
Terraform makes exactly these changes, but sends the shared edits + bookings as JSON patches (terraform/crs.tf).
"""
import pathlib
import re
import sys

import yaml

HERE = pathlib.Path(__file__).resolve().parent
M = HERE.parent / "manifests"
VARS = {"tenant": "tenant2", "subnet": "200.200.200.0/24", "prefix_len": "24",
        "gateway": "200.200.200.1/24", "vlan": "102"}
GPUS = [(3, 1), (3, 2), (3, 3), (3, 4)]   # (server, gpu): first 4 free GPUs of the baseline, Terraform's order
SERVERS = sorted({s for s, _ in GPUS})


def render(text, v):
    """the subset of Terraform template syntax the template uses: whole-line %{ if x ~} / %{ else ~} / %{ endif ~},
    inline %{ if x }…%{ endif }, ${var}, escapes $${ and %%{"""
    out, stack = [], []
    for line in text.splitlines(keepends=True):
        d = re.fullmatch(r"\s*%\{ (if (\w+)|else|endif) ~\}\s*", line)
        if d:
            if d.group(1).startswith("if"):
                stack.append(bool(v[d.group(2)]))
            elif d.group(1) == "else":
                stack[-1] = not stack[-1]
            else:
                stack.pop()
            continue
        if all(stack):
            out.append(line)
    s = "".join(out)
    s = re.sub(r"%\{ if (\w+) \}(.*?)%\{ endif \}", lambda m: m.group(2) if v[m.group(1)] else "", s)
    s = re.sub(r"(?<!\$)\$\{(\w+)\}", lambda m: str(v[m.group(1)]), s)
    return s.replace("$${", "${").replace("%%{", "%{")


def docs(path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def find(path, kind, name):
    return next(d for d in docs(path) if d["kind"] == kind and d["metadata"]["name"] == name)


def dump(obj):
    return yaml.safe_dump(obj, sort_keys=False, default_flow_style=False, width=140)


def build(leak):
    v = dict(VARS)
    t = v["tenant"]
    own = render((HERE / "templates/tenant.yaml.tftpl").read_text(), v)
    if not leak:   # keep only the VirtualNetwork, without its routeLeaking line
        vn = next(d for d in own.split("\n---\n") if "kind: VirtualNetwork" in d)
        own = "\n".join(l for l in vn.splitlines() if "routeLeaking:" not in l) + "\n"
    shared = []
    be = find(M / "backend.yaml", "Backend", "gpu-backend")
    be["spec"]["gpuIsolationGroups"].append({"name": t, "interfaceSelectors": [f"role=gpu,backend={t}"]})
    shared.append(("EDIT Backend gpu-backend: gpuIsolationGroups += " + t, be))
    if leak:
        pol = find(M / "leaking.yaml", "Policy", "leak-shared-import")
        pol["spec"]["statements"].append({"name": t, "match": {"prefixSet": f"{t}-subnet"}, "action": {"policyResult": "Accept"}})
        shared.append((f"EDIT Policy leak-shared-import: statements += {t} (shared-services reaches {t})", pol))
    gpus = []
    for s, g in GPUS:
        gpus.append((f"EDIT Interface rail-leaf-{g}-ethernet-1-{s} (GPU {g} of GPU Server {s}): label backend={t}", {
            "apiVersion": "interfaces.eda.nokia.com/v1", "kind": "Interface",
            "metadata": {"name": f"rail-leaf-{g}-ethernet-1-{s}", "namespace": "neocloud",
                         "labels": {"host": f"gpu-server-{s}", "rail": str(g), "role": "gpu", "backend": t}},
            "spec": {"enabled": True, "encapType": "Dot1q", "lldp": True, "type": "Interface",
                     "members": [{"enabled": True, "interface": f"ethernet-1-{s}", "lacpPortPriority": 32768,
                                  "node": f"rail-leaf-{g}"}]}}))
    hosts = " ".join(f"gpu-server-{s}" for s in SERVERS)
    booked = ", ".join(f"GPU {g} of GPU Server {s}" for s, g in GPUS)
    new = (f"PrefixSet {t}-subnet · Policy leak-{t}-export · Policy leak-{t}-import · VirtualNetwork {t}" if leak
           else f"VirtualNetwork {t} (no route leaking)")
    effect = (f"# Effect: {t} reaches storage 10.10.10.0/24 + shared-service 10.20.20.0/24 (route leaking), never tenant1.\n" if leak else
              f"# Effect: {t} is an island. Its GPUs reach each other (frontend {v['subnet']} + backend {t} VRF), NOT\n"
              f"# storage 10.10.10.0/24, NOT shared-service 10.20.20.0/24, NOT tenant1 (verify.sh expects exactly that).\n")
    head = f"""# GENERATED by tenant-onboarding/render-gui.py — edit templates/tenant.yaml.tftpl or the generator, not this file.
# neocloud {t} onboarding, GUI act {'WITH' if leak else 'WITHOUT'} route leaking. Every object the onboarding touches:
#   NEW   {new}
#         (router {t}-vrf on the 4 frontend leaves, bridge domain, anycast gateway {v['gateway']}, VLAN {v['vlan']})
#   EDIT  {' · '.join(x[0].split(':')[0][5:] for x in shared)}
#   EDIT  {len(GPUS)} GPU rail Interfaces: add label backend={t} (= book {booked})
{effect}# GUI: create the NEW objects (YAML editor of each resource form, or Basket), edit the EDIT objects in their forms
# (the full edited object is below, the change is named above each one). Same result by CLI:
#   kubectl apply -f <this file>   (or edactl apply in the toolbox)
# Then the server side: bash hosts.sh {hosts} (the booked GPUs' pods get their {t} frontend leg + rail /64).
# Remove again: revert the transaction(s) in the GUI (Transactions → Revert), then bash hosts.sh {hosts}
# (or tenant-onboarding/demo-reset.sh).
"""
    body = own.rstrip() + "\n"
    for title, obj in shared + gpus:
        body += f"---\n# {title}\n" + dump(obj)
    return head + body


def main():
    for leak, name in ((True, "tenant2.yaml"), (False, "tenant2-noleak.yaml")):
        out = HERE / "gui" / name
        txt = build(leak)
        n = sum(1 for d in yaml.safe_load_all(txt) if d)
        out.write_text(txt)
        print(f"wrote {out} ({n} objects)")


if __name__ == "__main__":
    sys.exit(main())
