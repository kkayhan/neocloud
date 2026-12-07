"""neocloud — GPU tenancy rules shared by the python REST tool, render-gui.py, verify and the traffic helpers.

Owner decisions 2026-12-01 (plan.md § STATUS GPU TENANCY BY FILE):
  tenant N (1..10)  VLAN 100+N · subnet N.N.N.0/24 · gateway N.N.N.1 · GPU address N.N.N.<GPU number>
                    · storage N.N.N.250 = storage-1, netns tenantN (per-tenant storage, owner 2026-12-07 Q1-Q3 A:
                    the tenant VLAN reaches storage-1's trunk, no route leaking, island tenants too)
  GPU number SG     server S (1..4), GPU G (1..4) = its own NIC ethG, cabled to be-rail-G port ethernet-1/S
                    ⇒ EDA Interface be-rail-G-ethernet-1-S (labels role=gpu, host=gpu-server-S, rail=G)
  booking           label backend=tenantN on that Interface (Backend groups tenant1..10 pre-configured)
  tenant objects    templates/tenant.yaml.tftpl (the same file Terraform renders): VirtualNetwork tenantN (+ PrefixSet
                    tenantN-subnet + Policies leak-tenantN-export/-import when it reaches shared-services)
"""
import pathlib
import re

import yaml

HERE = pathlib.Path(__file__).resolve().parent
TEMPLATE = HERE.parent / "tenant-onboarding" / "templates" / "tenant.yaml.tftpl"
NS = "neocloud"
TENANT_IDS = range(1, 11)
SERVERS = range(1, 5)
RAILS = range(1, 5)
GPUS = [10 * s + g for s in SERVERS for g in RAILS]          # 11..14, 21..24, 31..34, 41..44
SHARED = {"shared-service": "192.168.20.10"}           # reached by route leaking (storage left it 2026-12-07)
SHARED_SUBNETS = ["192.168.20.0/24"]
STORAGE_HOST = "storage-1"                              # per-tenant storage: N.N.N.250 in its netns tenantN
# one colour per tenant, the ONLY copy (owner 2026-12-07: "map 10 colors to grafana so eda and grafana colors align"):
# n -> (light fill of the Grafana GPU tile, the tenant colour = EDA GUI dashboard slices + Grafana tile border/pill text)
COLOURS = {1: ("#dbeafe", "#2563eb"), 2: ("#ffedd5", "#ea580c"), 3: ("#ede9fe", "#7c3aed"), 4: ("#ccfbf1", "#0f766e"),
           5: ("#fce7f3", "#db2777"), 6: ("#fef3c7", "#b45309"), 7: ("#e0e7ff", "#4338ca"), 8: ("#ecfccb", "#4d7c0f"),
           9: ("#cffafe", "#0e7490"), 10: ("#ffe4e6", "#be123c")}


def vlan(n): return 100 + n
def subnet(n): return f"{n}.{n}.{n}.0/24"
def gateway(n): return f"{n}.{n}.{n}.1/24"
def gpu_ip(n, gpu): return f"{n}.{n}.{n}.{gpu}"
def storage_ip(n): return f"{n}.{n}.{n}.250"
def gpu_server(gpu): return gpu // 10
def gpu_rail(gpu): return gpu % 10
def gpu_interface(gpu): return f"be-rail-{gpu_rail(gpu)}-ethernet-1-{gpu_server(gpu)}"
def gpu_of(server, rail): return 10 * int(server) + int(rail)


def render(text, v):
    """the subset of Terraform template syntax the template uses: whole-line %{ if x ~} / %{ else ~} / %{ endif ~},
    ${var}, escapes $${ and %%{"""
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
    s = re.sub(r"(?<!\$)\$\{(\w+)\}", lambda m: str(v[m.group(1)]).lower() if isinstance(v[m.group(1)], bool)
               else str(v[m.group(1)]), "".join(out))
    return s.replace("$${", "${").replace("%%{", "%{")


def template_vars(n, leak=True):
    return {"tenant": f"tenant{n}", "subnet": subnet(n), "prefix_len": "24", "gateway": gateway(n),
            "vlan": str(vlan(n)), "leak": bool(leak)}


def tenant_text(n, leak=True):
    """the rendered YAML (comment lines dropped) of tenant n's own objects"""
    body = render(TEMPLATE.read_text(), template_vars(n, leak))
    return "\n".join(l for l in body.splitlines() if not l.startswith("#")).strip() + "\n"


def tenant_objects(n, leak=True):
    return [d for d in yaml.safe_load_all(tenant_text(n, leak)) if d]


def tenant_object_ids(n):
    """(kind, name) of EVERY object a tenant can own, island or not (what a removal deletes)"""
    t = f"tenant{n}"
    return [("VirtualNetwork", t), ("Policy", f"leak-{t}-export"), ("Policy", f"leak-{t}-import"),
            ("PrefixSet", f"{t}-subnet")]
