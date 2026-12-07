#!/usr/bin/env python3
"""Generate topology/neocloud-topo.yaml, the ONE NetworkTopology of the neocloud CSP datacenter lab.

Design = plan.md § STATUS 2026-12-01 (owner: "remove the DC 2. make gpu backend 2 spine 4 leaf, frontend also 2 spine
4 leaf. remove border leaf and border router and internet"). ONE datacenter, no edge, SR Linux 26.7.1 everywhere.
  frontend (Fabric frontend)      fe-spine-1/2 + fe-leaf-1..4 (H5)                              8 ISLs
                                  fe-leaf-1/2 = storage-1, shared-service · fe-leaf-3/4 = the 4 GPU-server trunks
  backend (aifabrics Backend)     be-spine-1/2 + be-rail-1..4 (H5)                              8 ISLs
Until 2026-12-01: 28 switches (+ svc-leaf-1/2 D5, leaf-5..8, 6 X1B = border leaves, border routers, DC2 border leaves,
DCI + MACsec, VRF internet, fw-1, shared-service-2, 8 rails, 4 E/W spines); last full version in git 5f023db.
H5 = `7220 IXR-H5-64O-512` (owner Q2 A 2026-11-02). Every 7220 model boots in EDA's simulator without a licence (the
licence was for the X1B only, owner 2026-12-01 Q4 "Drop it"). Switch labels = short `role` + `fabric` (Q14 A).

Port plan (plain ports, no breakouts):
  fe-spine-N   e1-L -> fe-leaf-L (L = 1..4)
  fe-leaf-L    e1-31 -> fe-spine-1, e1-32 -> fe-spine-2; host ports: fe-leaf-1/2 e1-1 storage-1, e1-3 shared-service
               (e1-2 free: storage-2 removed 2026-12-07, owner "single storage node is enough"); fe-leaf-3/4 e1-S gpu-server-S (S = 1..4)
  be-spine-N   e1-R -> be-rail-R
  be-rail-R    e1-61 -> be-spine-1, e1-62 -> be-spine-2; e1-S -> GPU R of gpu-server-S
Spine / connector side = LOCAL endpoint of every ISL (aifabrics stripe connector must own the local side).

Hosts (network-multitool, Q14 A): dual-homed = one link with two `local` endpoints => ESI-LAG lag-<link>-local.
  Interface labels (owner 2026-11-16 label tidy-up: `frontend=`/`backend=` = which tenant/VPC a host port serves):
  frontend LAGs `host=<h>, frontend=<storage|shared-service|tenant-trunk>, upgrade-isolate=true`;
  rail NICs `role=gpu, host=<server>, rail=<r>` (+ `backend=tenantN` once booked by a tool; none = free GPU: parked
  port, Backend free pool).
GPU servers: object name gpu-server-N ("GPU Server N" = display name). 4 GPUs per server since 2026-12-01 (owner Q1,
  was 8), GPU G = NIC ethG = rail G; tenant PER GPU = the `backend` label of its rail Interface (be-rail-G-ethernet-1-S).
  Inside the server sim each GPU = its own network namespace gpuG (the GPU's VM: rail NIC + a frontend leg on its
  tenant's VLAN, hosts.sh). Frontend bond (eth5/eth6 -> fe-leaf-3/4) = trunk of ALL tenant VLANs: LAG label
  `frontend=tenant-trunk` (every tenant VLAN selects it), the host decides which GPU sits on which VLAN.
NetworkTopology is one-shot (delete + re-create to change).
"""
import pathlib

NS = "neocloud"
NODE_PROFILE = "srlinux-ghcr-26.7.1"       # all 12 switches = the namespace's bootstrap-seeded copy (no licence needed)
H5 = "7220 IXR-H5-64O-512"
HOST_IMAGE = "ghcr.io/srl-labs/network-multitool"

FE_SPINES = ["fe-spine-1", "fe-spine-2"]
FE_LEAVES = [f"fe-leaf-{i}" for i in range(1, 5)]
BE_SPINES = ["be-spine-1", "be-spine-2"]
RAILS = 4                                   # rail leaves = GPUs per server
BE_RAILS = [f"be-rail-{i}" for i in range(1, RAILS + 1)]
SERVERS = 4
GPU_FE_NIC = RAILS + 1                      # GPU server frontend bond = eth5 + eth6

# frontend hosts: name -> (leaf pair, leaf port, frontend label, first NIC)
# frontend label = which VLANs the host's ESI-LAG joins: storage = trunk of every tenant VLAN (per-tenant storage, owner
# 2026-12-07 Q1-Q3 A: the tenant template selects frontend=tenant-trunk OR frontend=storage); shared-service = VLAN 111 of
# the shared-services VPC (manifests/vpcs.yaml, reached by route leaking); tenant-trunk = every tenant VLAN.
FE_HOSTS = {
    "storage-1":      (FE_LEAVES[:2], 1, "storage", 1),
    "shared-service": (FE_LEAVES[:2], 3, "shared-service", 1),
    # GPU servers: eth1..4 = rail NICs, eth5+eth6 = frontend bond = trunk of every tenant VLAN
    **{f"gpu-server-{s}": (FE_LEAVES[2:], s, "tenant-trunk", GPU_FE_NIC) for s in range(1, SERVERS + 1)},
}
# baseline booking per GPU (GPU 1..4 = rail 1..4; digit = tenant, - = free). ALL FREE since 2026-12-01 (owner: "baseline
# for this usecase should be all GPU's being free"; tenants 1-10 are booked by the tools, tenant-onboarding/terraform +
# tenant-onboarding/python). Was tenant1 = servers 1 + 2 (2026-12-01 morning), before that 12 of 32 GPUs.
BASELINE = {1: "----", 2: "----", 3: "----", 4: "----"}
# backend rail NICs: server -> [(rail, leaf port, host NIC, tenant or None)]
RAIL_HOSTS = {f"gpu-server-{s}": [(r, s, r, None if t == "-" else t) for r, t in enumerate(BASELINE[s], 1)]
              for s in range(1, SERVERS + 1)}
# storage hosts have NO rail NICs (owner 2026-11-02): storage = frontend only (bond to its leaf pair)


def flow(d):
    parts = []
    for k, v in d.items():
        if isinstance(v, dict):
            v = flow(v)
        elif isinstance(v, str) and (v.isdigit() or " " in v or v == "" or v in ("true", "false")):
            v = f'"{v}"'
        parts.append(f"{k}: {v}")
    return "{ " + ", ".join(parts) + " }"


def ep(node, port):
    return f"{{ node: {node}, interface: ethernet-1-{port} }}"


def upgrade_group(n):
    """owner 2026-11-09 R5-Q2 A: tranche a = the first half of the rails + every odd switch of the frontend / E-W spines,
    b = rest ⇒ one of every redundant pair per tranche; GPU G (single-homed on rail G) is offline while its rail upgrades"""
    num = int(n.rsplit("-", 1)[1])
    if n.startswith("be-rail-"):
        return "a" if num <= RAILS // 2 else "b"
    return "a" if num % 2 else "b"


def main():
    out = []
    w = out.append
    n_sw = len(FE_SPINES) + len(FE_LEAVES) + len(BE_SPINES) + len(BE_RAILS)
    w("# GENERATED by topology/gen-topology.py — edit the generator, not this file.")
    w(f"# neocloud CSP DC lab: {n_sw} SR Linux 26.7.1 switches (frontend Fabric + GPU Backend, one datacenter),")
    w(f"# {len(FE_HOSTS)} hosts (network-multitool). One-shot NetworkTopology.")
    w("apiVersion: topologies.eda.nokia.com/v1")
    w("kind: NetworkTopology")
    w("metadata:")
    w("  name: neocloud")
    w(f"  namespace: {NS}")
    w("spec:")
    w("  operation: Create")
    w("  nodeTemplates:")
    for name, platform, labels in [
        ("fe-spine", H5, {"role": "spine", "fabric": "frontend"}),
        ("fe-leaf", H5, {"role": "leaf", "fabric": "frontend"}),
        ("be-spine", H5, {"role": "spine", "fabric": "backend"}),
        ("be-rail", H5, {"role": "leaf", "fabric": "backend"}),
    ]:
        # eda.nokia.com/role = long-form copy of role: the NetBox app (device role) and the GUI topology tiers read it
        # neocloud-upgrade = scope of PipelineDefinition neocloud-upgrade-pipeline (upgrade/, owner 2026-11-09 Q5)
        labels = {**labels, "eda.nokia.com/role": labels["role"], "eda.nokia.com/security-profile": "managed",
                  "neocloud-upgrade": "true"}
        w(f"    - name: {name}")
        w(f"      nodeProfile: {NODE_PROFILE}")
        w(f"      platform: {platform}")
        w(f"      labels: {flow(labels)}")
    w("  nodes:")
    for tmpl, nodes in [("fe-spine", FE_SPINES), ("fe-leaf", FE_LEAVES), ("be-spine", BE_SPINES),
                        ("be-rail", BE_RAILS)]:
        for n in nodes:
            w(f"    - {{ name: {n}, template: {tmpl}, labels: {{ upgrade-group: {upgrade_group(n)} }} }}")

    w("  linkTemplates:")
    w("    - { name: isl-frontend, type: InterSwitch, labels: { role: interSwitch, fabric: frontend } }")
    w("    - { name: isl-backend, type: InterSwitch, labels: { role: interSwitch, fabric: backend } }")
    w("    - { name: host, type: Edge, encapType: Dot1q }")

    w("  links:")
    topo_map, sims = [], []

    def isl(tmpl, a, ap, b, bp):
        w(f"    - {{ name: {a}-e{ap}-{b}-e{bp}, template: {tmpl}, endpoints: "
          f"[ {{ local: {ep(a, ap)}, remote: {ep(b, bp)} }} ] }}")

    w("    # frontend ISLs (spine = local)")
    for si, sp in enumerate(FE_SPINES):
        for k, leaf in enumerate(FE_LEAVES, 1):
            isl("isl-frontend", sp, k, leaf, 31 + si)
    w("    # backend ISLs (E/W spine = local, the stripe connector)")
    for si, sp in enumerate(BE_SPINES):
        for r, leaf in enumerate(BE_RAILS, 1):
            isl("isl-backend", sp, r, leaf, 61 + si)

    w("    # frontend hosts: all-active ESI-LAG (two local endpoints)")
    for h, (pair, port, subnet, nic) in FE_HOSTS.items():
        labels = {"host": h, **({"frontend": subnet} if subnet else {}),
                  # opt-in: the upgrade pipeline moves this dual-homed server to the partner leaf before a swap
                  "upgrade-isolate": "true"}
        w(f"    - {{ name: {h}, template: host, labels: {flow(labels)}, endpoints: "
          f"[ {{ local: {ep(pair[0], port)} }}, {{ local: {ep(pair[1], port)} }} ] }}")
        topo_map.append((pair[0], f"ethernet-1-{port}", h, f"eth{nic}"))
        topo_map.append((pair[1], f"ethernet-1-{port}", h, f"eth{nic + 1}"))
        sims.append(h)
    w("    # backend rail NICs (single-homed): one per GPU, GPU G = rail G; tenant label = baseline booking")
    for h, nics in RAIL_HOSTS.items():
        for rail, port, nic, tenant in nics:
            labels = {"role": "gpu", "host": h, "rail": str(rail), **({"backend": f"tenant{tenant}"} if tenant else {})}
            w(f"    - {{ name: {h}-gpu{rail}, template: host, labels: {flow(labels)}, endpoints: "
              f"[ {{ local: {ep(f'be-rail-{rail}', port)} }} ] }}")
            topo_map.append((f"be-rail-{rail}", f"ethernet-1-{port}", h, f"eth{nic}"))

    w("  simulation:")
    w("    simNodeTemplates:")
    w(f"      - {{ name: host, type: Linux, image: {HOST_IMAGE} }}")
    w("    simNodes:")
    for s in sims:
        w(f"      - {{ name: {s}, template: host }}")
    w("    # explicit sim wiring (never mix with wildcards)")
    w("    topologies:")
    for node, ifname, sim, eth in topo_map:
        w(f"      - {{ node: {node}, interface: {ifname}, simNode: {sim}, simNodeInterface: {eth} }}")

    dst = pathlib.Path(__file__).with_name("neocloud-topo.yaml")
    dst.write_text("\n".join(out) + "\n")
    print(f"wrote {dst} ({len(out)} lines, {n_sw} switches, {len(sims)} hosts, {len(topo_map)} host NICs)")


if __name__ == "__main__":
    main()
