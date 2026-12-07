#!/usr/bin/env python3
"""neocloud_lookup.py - the "NeoCloud Lookup" dashboard in the EDA GUI (Dashboards page) for the neocloud lab.

Owner request 2026-12-01: a second dashboard next to NeoCloud Operations where a user types an IP or a MAC and sees
where the fabric knows it, plus the BGP session lookups. Every tile is a live EQL query; the two boxes of the
dashboard's filter bar ("String" filters IP and MAC) are substituted into the queries by the GUI.

How the GUI substitutes a String filter (EDA 26.8.2 UI bundle, function Sk, read 2026-12-01):
  value typed  ⇒ every `${IP}` in the query is replaced by the text as typed
  box empty    ⇒ only an exact `"${IP}"` (the whole quoted string) becomes a bare `*` (EQL wildcard: every row)
So every query here uses the filter inside a regex with something in front of it (`~ "^${IP}(/|$)"`): a typed value
becomes an anchored regex, an empty box leaves the literal text `${IP}` in the regex, which matches nothing ⇒ the
tables stay empty until something is typed (instead of dumping every route of every switch).

What a user can type (the value is a regular expression):
  IP   192.168.20.10 (shared-service) | 3.3.3.23 (GPU 23 of tenant 3) | 3.3.3.250 (tenant 3's storage) | 3.3.3.0/24 |
       192.168.20.* | a GPU's backend
       fd00:100:…::2 (neocloud-ssh --gpus lists them) | 100.64.0.1 (BGP peer)
  MAC  06:57:D3:66:44:8C, any case, or a part of it (06:57:d3)

  neocloud_lookup.py build      write neocloud-lookup.json next to this script (deterministic)
  neocloud_lookup.py test       run every tile against the live EDA with sample filter values, as the GUI would
  neocloud_lookup.py publish    build + upload as a shared dashboard (idempotent, replaces it)
  neocloud_lookup.py status     show whether it is published
  neocloud_lookup.py remove     delete the shared dashboard

Env: as neocloud_ops.py (EDA_URL, EDA_ADMIN_USER / EDA_ADMIN_PASSWORD, KC_MASTER_*).
"""
import json, os, re, sys, urllib.parse
from email.utils import formatdate
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import neocloud_ops as ops   # noqa: E402  (tile builders, EDA login, EQL call)
from neocloud_ops import BAD, GOOD, INFO, IN_NS, NODE, SRL, child, count, row, table, up_down  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "neocloud-lookup.json")
STORE_PATH = "designs/neocloud-lookup.json"
NAME = "NeoCloud Lookup"
FILTERS = ["IP", "MAC"]            # String filters = the boxes of the filter bar (name ≤ 25 chars, GUI limit)

NI = ".namespace.node.srl.network-instance.name"
IF = ".namespace.node.srl.interface.name"
SUB = ".namespace.node.srl.interface.subinterface.index"
ARP = SRL + "interface.subinterface.ipv4.arp.neighbor"
ND = SRL + "interface.subinterface.ipv6.neighbor-discovery.neighbor"
RT4 = SRL + "network-instance.route-table.ipv4-unicast.route"
RT6 = SRL + "network-instance.route-table.ipv6-unicast.route"
MACS = SRL + "network-instance.bridge-table.mac-table.mac"
BGP = SRL + "network-instance.protocols.bgp.neighbor"

# key columns: aliased + listed last ⇒ the GUI orders aliased columns by field order (jsonSchema ui-order-priority
# 4096+), unaliased keys would come first under their raw names (.namespace.name, id, route-owner)
# the filter inside a regex (never a bare "${X}": see the docstring)
IP_EXACT = '"^${IP}$"'                  # neighbour tables: address only
IP_PREFIX = '"^${IP}(/|$)"'             # route tables: 1.2.3.4 ⇒ 1.2.3.4/32, or a prefix typed with its length
IP6_EXACT = '"(?i)^${IP}$"'
IP6_PREFIX = '"(?i)^${IP}(/|$)"'
IP_PEER = '"(?i)^${IP}(%|$)"'           # BGP peer; unnumbered peers read fe80::…%ethernet-1/31.0
MAC_ANY = '"(?i)${MAC}"'                # any case, a part of the MAC is enough
UP, DOWN = 'session-state = "established"', 'session-state != "established"'

NEIGH_COLS = (f'{NODE} as "Switch", {IF} as "Interface", {SUB} as "Sub", {{addr}} as "IP", link-layer-address as "MAC",'
              ' origin as "Origin", .namespace.name as "Namespace"')
BGP_COLS = (f'{NODE} as "Switch", {NI} as "VRF", peer-address as "Peer", peer-as as "Peer AS", peer-group as "Group",'
            ' session-state as "State", last-established as "Established since", .namespace.name as "Namespace"')
ROUTE_COLS = (f'{NODE} as "Switch", {NI} as "VRF", {{prefix}} as "Prefix", route-type as "Route type",'
              ' origin-network-instance as "Origin VRF", active as "Active", route-owner as "Owner", id as "Route ID",'
              ' .namespace.name as "Namespace"')


def where(*conds):
    return " where (" + " and ".join((IN_NS,) + conds) + ")"


def neigh(table_path, addr, cond, order='order by [ origin ascending ]'):
    return f'{table_path} fields [ {NEIGH_COLS.format(addr=addr)} ]{where(cond)} {order}'


def routes(table_path, prefix, cond):
    return f'{table_path} fields [ {ROUTE_COLS.format(prefix=prefix)} ]{where(cond)} order by [ {NI} ascending ]'


def dashboard():
    attached = [child("Local", GOOD, "Origin", "equal", "dynamic"),
                child("EVPN", INFO, "Origin", "equal", "evpn")]
    ip4 = row("ip4",
        count("IPv4: where is it attached", "Local = the host's own switch, EVPN = learned remotely",
              neigh(ARP, "ipv4-address", f"ipv4-address ~ {IP_EXACT}"), attached, w=300, h=200),
        table("IPv4 neighbours (ARP)", "Every switch that has the IP in its ARP table. Origin dynamic = the host's own "
              "switch (via its IRB), evpn = learned from that switch. Put the MAC in the MAC box to find the port",
              neigh(ARP, "ipv4-address", f"ipv4-address ~ {IP_EXACT}"), w=900, h=350),
    )
    rt4 = row("rt4",
        table("IPv4 route tables", "Every switch and VRF that holds the IP or prefix. Origin VRF ≠ VRF = leaked copy "
              "(route leaking), route type arp-nd = the host's own switch. Also: 192.168.20.* or 3.3.3.0/24",
              routes(RT4, "ipv4-prefix", f"ipv4-prefix ~ {IP_PREFIX}"), w=1200, h=400),
    )
    ip6 = row("ip6",
        table("IPv6 neighbours (ND)", "GPU backend addresses (fd00:100:<server><rail>:<gpu>::2) and other IPv6 hosts",
              neigh(ND, "ipv6-address", f"ipv6-address ~ {IP6_EXACT}"), w=600, h=300),
        table("IPv6 route tables", "Every switch and VRF that holds the IPv6 prefix. GPU ports have no host routes: "
              "type the port's /64, e.g. fd00:100:101:1::/64",
              routes(RT6, "ipv6-prefix", f"ipv6-prefix ~ {IP6_PREFIX}"), w=600, h=300),
    )
    mac_q = (f'{MACS} fields [ {NODE} as "Switch", {NI} as "MAC-VRF", address as "MAC", destination as "Destination",'
             f' type as "Type", .namespace.name as "Namespace" ]{where("address ~ " + MAC_ANY)} order by [ type descending ]')
    mac = row("mac",
        count("MAC: where is it learned", "Local = learned on a port, EVPN = learned remotely",
              mac_q, [child("Local", GOOD, "Type", "equal", "learnt"),
                      child("EVPN", INFO, "Type", "equal", "evpn")], w=300, h=200),
        table("MAC tables (every mac-vrf)", "Type learnt + Destination = the switch port (LAG) the MAC sits behind; "
              "evpn = remote, Destination = VXLAN tunnel + ESI of the multihomed host",
              mac_q, w=900, h=350),
    )
    mac_ips = row("mac-ips",
        table("IPv4 addresses of this MAC (ARP)", "Which IP the MAC answers for, per switch",
              neigh(ARP, "ipv4-address", f"link-layer-address ~ {MAC_ANY}"), w=600, h=300),
        table("IPv6 addresses of this MAC (ND)", "Which IPv6 addresses (incl. link-local) the MAC answers for",
              neigh(ND, "ipv6-address", f"link-layer-address ~ {MAC_ANY}"), w=600, h=300),
    )
    bgp = row("bgp",
        up_down("BGP sessions", "All switches, all VRFs (no box needed)",
                f'{BGP} fields [ session-state as "State" ]{where()}',
                "State", "established", "Up", "Down"),
        table("BGP sessions not established", "Empty = every session is up",
              f'{BGP} fields [ {BGP_COLS} ]{where(DOWN)} order by [ {NODE} ascending ]',
              w=900, h=250),
    )
    bgp_peer = row("bgp-peer",
        table("BGP sessions with the peer in the IP box", "e.g. fe80::… (the unnumbered fabric peers, link-local "
              "addresses)", f'{BGP} fields [ {BGP_COLS} ]{where("peer-address ~ " + IP_PEER)}', w=1200, h=250),
    )
    bgp_all = row("bgp-all",
        table("All established BGP sessions", "Underlay + EVPN in the default VRF of every switch. Use the column "
              "filters to narrow down",
              f'{BGP} fields [ {BGP_COLS} ]{where(UP)} order by [ {NODE} ascending ]',
              w=1200, h=450),
    )
    screen = {"name": NAME, "uuid": ops.uid("screen", NAME), "type": "screen", "screenType": "dashboard",
              "url": "Dashboard-0", "partOfNav": True, "startScreen": True, "showFilterBar": True,
              "queryFilters": [{"id": ops.uid("filter", NAME, f), "name": f, "type": "string"} for f in FILTERS],
              "components": [ip4, rt4, ip6, mac, mac_ips, bgp, bgp_peer, bgp_all]}
    return {"name": NAME, "displayName": NAME, "uuid": ops.uid("dashboard", NAME), "version": "1.0.0",
            "builderVersion": "1.2.0", "showNavigationToolbar": True, "screens": [screen]}


# ---------------------------------------------------------------------------- test (mimics the GUI's filter + tiles)
def gui_substitute(q, values):
    """EDA GUI 26.8.2 (Sk): typed value ⇒ ${X} replaced; empty ⇒ "${X}" ⇒ *, leftover "${…}" ⇒ *."""
    for f in FILTERS:
        v = values.get(f)
        if not v or v == "*":
            q = q.replace(f'"${{{f}}}"', "*").replace(f"'${{{f}}}'", "*")
        else:
            q = q.replace(f"${{{f}}}", v)
    if ('"${' in q and '}"' in q) or ("'${" in q and "}'" in q):
        q = re.sub(r'"\$\{.*?\}"', "*", q)
        q = re.sub(r"'\$\{.*?\}'", "*", q)
    return q


def cases():
    """(filter values, tiles that must return rows; every other filtered tile must return none), from the LIVE lab:
    shared-service (always there; storage-1 has addresses only per live tenant since 2026-12-07) + one booked GPU when
    there is one (since 2026-12-01 the baseline books none)."""
    import subprocess
    k = os.environ.get("KUBECTL") or os.path.join(os.path.dirname(HERE), ".state", "kubectl")
    def sim(h, cmd):
        return subprocess.run([k, "-n", "eda-system", "exec", f"deploy/cx-neocloud--{h}-sim", "-c", h, "--", "sh", "-c", cmd],
                              capture_output=True, text=True).stdout.strip()
    ipv4 = {"IPv4: where is it attached", "IPv4 neighbours (ARP)", "IPv4 route tables"}
    out = [({}, set()),
           ({"IP": "192.168.20.10"}, ipv4),
           ({"IP": "192.168.20.0/24"}, {"IPv4 route tables"}),
           ({"IP": "192.168.20.*"}, ipv4)]
    mac = sim("shared-service", "cat /sys/class/net/bond0.111/address")  # shared-service's frontend MAC (lower case)
    if mac:
        out.append(({"MAC": mac}, {"MAC: where is it learned", "MAC tables (every mac-vrf)", "IPv4 addresses of this MAC (ARP)"}))
    script = (f"K={k}; NS=neocloud; eval \"$(sed -n '/^gpu_state(){{/,/^}}/p' {os.path.dirname(HERE)}/hosts.sh)\"; gpu_state")
    booked = [l.split() for l in subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout.splitlines()
              if len(l.split()) == 4 and l.split()[2] != "-" and l.split()[3] != "-"]
    if booked:
        h, g, t, pfx = booked[0]
        out += [({"IP": f"{pfx}::2"}, {"IPv6 neighbours (ND)"}),        # GPU NIC: no /128 host route
                ({"IP": f"{pfx}::/64"}, {"IPv6 route tables"})]
        rmac = sim(h, f"ip netns exec gpu{g} cat /sys/class/net/rail{g}/address")
        if rmac:                                                     # part of the GPU rail NIC's MAC, upper case
            out.append(({"MAC": rmac[:8].upper()}, {"IPv6 addresses of this MAC (ND)"}))
    else:
        print("(no booked GPU: IPv6 + GPU MAC cases skipped; book a GPU to test them)")
    return out


UNFILTERED = {"BGP sessions", "BGP sessions not established", "All established BGP sessions"}


def test():
    ok = True
    tiles = list(ops.dashlets(dashboard()))
    for d in tiles:                                   # every query parses with the filters typed in
        q = gui_substitute(d["componentConfiguration"]["apiConfiguration"]["api"], {"IP": "1.2.3.4", "MAC": "AA"})
        st, b = ops.call("POST", "/core/query/v1/parse/eql", json.dumps({"eqlString": q}))
        if st != 200:
            print(f"FAIL parse {d['title']}: HTTP {st} {b[:200]}"); ok = False
    for values, expect in cases():
        print(f"--- filter {values or 'empty'}")
        for d in tiles:
            t, title = d["type"].replace("dashlet", ""), d["title"]
            if title in UNFILTERED and values:
                continue
            rows, err = ops.eql(gui_substitute(d["componentConfiguration"]["apiConfiguration"]["api"], values))
            if err:
                print(f"FAIL {t:8} {title}: {err}"); ok = False; continue
            if t == "Count":
                shown = "; ".join(ops.counters(d["componentConfiguration"]["additionalConfiguration"]["children"], rows))
            else:
                cols = [k for k in (rows[0] if rows else {}) if not k.startswith(".namespace.name")]
                shown = f"{len(rows)} rows" + ("" if not rows else "  first: " + " | ".join(str(rows[0].get(k)) for k in cols))
            want = title in expect or title in UNFILTERED
            good = bool(rows) == want or (title == "BGP sessions not established" and not rows)
            if not good:
                ok = False
            print(f"{'ok  ' if good else 'FAIL'} {t:8} {title}: {shown}")
    return ok


# ---------------------------------------------------------------------------- publish (same format as neocloud_ops.py)
def build():
    d = dashboard()
    with open(OUT, "w") as f:
        json.dump(d, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return d


def publish():
    d = build()
    d["lastChanged"] = formatdate(usegmt=True)
    path = "/core/user-storage/v2/shared/file?path=" + STORE_PATH
    body = json.dumps({"file-content": json.dumps(d)})
    st, b = ops.call("PUT", path, body)                    # 409 = file does not exist yet
    if st == 409:
        st, b = ops.call("POST", path, body)
    if st >= 300:
        sys.exit(f"publish failed: HTTP {st}: {b[:300]}")
    st, b = ops.call("GET", path)
    back = json.loads(json.loads(b)["file-content"]) if st == 200 else {}
    same = back.get("screens") == d["screens"]
    print(f"published shared dashboard '{NAME}' -> {STORE_PATH}: "
          f"{sum(1 for _ in ops.dashlets(back))} tiles, read back HTTP {st}, identical={same}")
    if not same:
        sys.exit(1)


def status():
    st, b = ops.call("GET", "/core/user-storage/v2/shared/directory?path=designs")
    entries = json.loads(b).get("entries", []) if st == 200 else []
    hit = [e for e in entries if e.get("name") == os.path.basename(STORE_PATH)]
    print(f"shared {STORE_PATH}: " + (f"present, modified {hit[0].get('modification-time')}" if hit else
                                      f"absent (HTTP {st})"))
    return bool(hit)


def remove():
    st, b = ops.call("DELETE", "/core/user-storage/v2/shared/file?path=" + urllib.parse.quote(STORE_PATH))
    print(f"remove {STORE_PATH}: HTTP {st} {b[:120]}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    if cmd == "build":
        d = build(); print(f"wrote {OUT} ({sum(1 for _ in ops.dashlets(d))} tiles)")
    elif cmd == "test":
        sys.exit(0 if test() else 1)
    elif cmd == "publish":
        publish()
    elif cmd == "status":
        status()
    elif cmd == "remove":
        remove()
    else:
        sys.exit(__doc__)
