#!/usr/bin/env bash
# neocloud — end-to-end check of the lab (deploy.sh phase verify; safe to run any time, read-only).
#   bash verify.sh
# ONE datacenter since 2026-12-01 (owner: no DC2, no border leaves / border routers / internet): the old sections
# 4 edge, 5 internet and 10 DCI are gone (last in git 5f023db); section 4 is now the VRF routing proof.
# 1 health    Fabric frontend + Backend + VirtualNetworks Up; every ISL Up; every BGP peer Established; deviations 0
# Tenancy of a GPU = `backend` label (tenant1..tenant10) of its rail Interface (PER GPU since 2026-11-02, owner); the expected results
# are derived from the LIVE labels, so the check stays valid after any booking. A GPU = netns gpuG in its server sim.
# 2 frontend  every endpoint (shared-service + storage-1's leg per live tenant + every booked GPU VM's fe-<tenant> leg)
#             -> a SAMPLE of target addresses (the hosts + every tenant's storage + the lowest booked GPU per server and
#             tenant; owner Q1 B 2026-11-02: a full mesh overflowed the node ARP table). One subnet per tenant (owner
#             2026-11-12): reachable = own VPC, or tenant <-> shared-services (route leaking, manifests/leaking.yaml);
#             tenant <-> tenant isolated; an island tenant (its VN router has no routeLeaking) <-> shared-services
#             isolated too. PER-TENANT STORAGE (owner 2026-12-07 Q1-Q3 A): storage-1 netns tenantN = N.N.N.250 on the
#             tenant VLAN ⇒ reachable from its own tenant only (islands too), never from another tenant or
#             shared-service (no default route there). Tenant N = N.N.N.0/24, GPU SG = N.N.N.SG (owner 2026-12-01);
#             tenants exist only when a tool created them (baseline: none).
# 3 backend   every booked GPU <-> every other booked GPU, all rails, same server included (EDA /64 ::2, route
#             fd00:100::/32): same tenant reachable (cross-rail via the E/W spines), other tenant isolated
#             ⇒ baseline (every GPU free since 2026-12-01) 0 / 0 / 0; free GPUs have no address
# 4 routing   per live tenant: its VRF holds the shared subnets and shared-services holds its subnet iff it leaks (island:
#             neither), never another tenant's subnet, no 0/0; one anycast gateway MAC
# 7 alerts    receiver reachable + a 15 s ping flood shared-service -> its gateway arrives as a PortTrafficHigh
#             notification (Q9 A)
# 8 links     CheckInterfaces + CheckDefaultBgpPeers workflows (with selectors) Success, 0 LLDPTopologyMisaligned alarms
# 9 netbox    PARKED scene (owner 2026-11-16 Q1 C), runs only when deploy.sh --phase netbox put it back; NOT re-verified
#             since the 2026-12-01 redesign (netbox/new-subnet.sh still names fw-1, which is gone)
set -uo pipefail
# VERIFY_SKIP="7 9" skips sections (twin: NetBox, alert-sink, Grafana are plain k8s apps a Branch does not fork)
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
source "$HERE/lib/connect.sh"; nc_resolve
K="$KUBECTL"
NS=neocloud
E(){ $K -n eda-system exec deploy/eda-toolbox -- edactl -n "$NS" "$@" 2>/dev/null; }
rc=0
ok(){ printf '  %-62s %s\n' "$1" "$2"; }
# expected counts from the generated topology (WHY: hard-coded counts went stale with every layout change)
read -r N_ISL N_SW <<<"$(python3 -c 'import sys,yaml; s=yaml.safe_load(open(sys.argv[1]))["spec"]; print(sum(1 for l in s["links"] if l["template"].startswith("isl")), len(s["nodes"]))' "$HERE/topology/neocloud-topo.yaml")"

# tenants = the live VirtualNetworks tenantN (created on demand by the tools since 2026-12-01; baseline: none).
# LEAKS = the tenants whose VN router leaks to shared-services (routeLeaking set); the others are islands.
TENANTS=$($K -n $NS get virtualnetworks.services.eda.nokia.com -o name 2>/dev/null | sed -n 's#.*/tenant\([0-9]*\)$#\1#p' | sort -n | tr '\n' ' ')
LEAKS=""
for t in $TENANTS; do
  [ -n "$($K -n $NS get virtualnetworks.services.eda.nokia.com tenant$t -o jsonpath='{.spec.routers[0].spec.routeLeaking.importPolicy}' 2>/dev/null)" ] && LEAKS+="$t "
done
echo "== tenants: $([ -z "$TENANTS" ] && echo 'none (baseline)' || for t in $TENANTS; do printf 'tenant%s(%s) ' $t "$([[ " $LEAKS " == *" $t "* ]] && echo leaking || echo island)"; done)"

echo "== 1 health"
# state_up <resource> <label>: waits ≤90 s for Up (right after hosts.sh the LACP bonds can still be settling:
# fresh deploy 2026-11-02 read a VN Degraded seconds before it turned Up)
state_up(){ local s i; for i in $(seq 1 18); do s=$($K -n $NS get "$1" -o jsonpath='{.status.operationalState}' 2>/dev/null); [ "$s" = Up ] && break; sleep 5; done
  ok "$2" "$s"; [ "$s" = Up ] || rc=1; }
state_up fabrics.fabrics.eda.nokia.com/frontend "Fabric frontend"
state_up backends.aifabrics.eda.nokia.com/gpu-backend "Backend gpu-backend"
# one VirtualNetwork per tenant + shared-services: Up (same rule as deploy.sh vn_ok)
eval "$(sed -n '/^vn_ok(){/,/^}/p' "$HERE/deploy.sh")"
for v in $(for t in $TENANTS; do echo tenant$t; done) shared-services; do
  for i in $(seq 1 18); do vn_ok $v && break; sleep 5; done
  s=$($K -n $NS get virtualnetworks.services.eda.nokia.com $v -o jsonpath='{.status.operationalState} ({.status.numSubinterfacesOperDown} subif down)' 2>/dev/null)
  vn_ok $v && ok "VirtualNetwork $v" "ok: $s" || { ok "VirtualNetwork $v" "$s"; rc=1; }
done
n=$($K -n $NS get toponodes --no-headers 2>/dev/null | wc -l); u=$($K -n $NS get toponodes --no-headers 2>/dev/null | grep -c ' Synced ')
ok "switches Synced" "$u/$N_SW"; [ "$u" -eq "$N_SW" ] && [ "$n" -eq "$N_SW" ] || rc=1
isl=$(E get isls | awk 'NR>1' ); n=$(wc -l <<<"$isl"); u=$(grep -c ' Up$' <<<"$isl")
ok "ISLs Up (frontend + backend, want $N_ISL)" "$u/$n"; [ "$u" -eq "$N_ISL" ] && [ "$n" -eq "$N_ISL" ] || rc=1
p=$(E get defaultbgppeers | awk 'NR>1'); n=$(wc -l <<<"$p"); u=$(awk '$2=="Established"' <<<"$p" | grep -c .)   # column match: grep Established also counts NotEstablished (found 2026-11-10)
ok "default-NI BGP peers Established (ISLs)" "$u/$n"; [ "$u" -eq "$n" ] && [ "$n" -gt 0 ] || rc=1
d=$($K -n $NS get deviations.core.eda.nokia.com --no-headers 2>/dev/null | wc -l); ok "deviations" "$d"; [ "$d" -eq 0 ] || rc=1

# pings <sim> <lines "netns target"...>: pings inside the sim (netns "-" = the sim's own), ≤12 at a time, prints
# "<netns> <target> OK|FAIL"; OK = at least one of 2 replies (first packet may wait for ND/ARP on the far leaf).
# WHY ≤12: the first per-GPU run fired up to ~250 pings at once per sim (1500 in all) and kubelet killed cxdp in
# 20 neocloud sims at that moment ⇒ stuck links (eda-lab § CX SIM CXDP LIVENESS RESTART). ROOT CAUSE (MEASURED 2026-11-02):
# the node's ARP table is ONE table for every netns on the node (gc_thresh3 1024 default); a full mesh of GPU VMs'
# frontend legs overflowed it ("neighbor table overflow" in dmesg) ⇒ kubelet "no route to host" to pod IPs
# ⇒ cxdp liveness kills. ⇒ each sim flushes the neighbours its pings created right after.
pings(){ local h=$1; shift
  printf '%s\n' "$@" | $K -n eda-system exec -i "deploy/cx-${NS}--$h-sim" -c "$h" -- sh -c '
    i=0; while read -r n t; do [ -n "$t" ] || continue; ( x=""; [ "$n" = - ] || x="ip netns exec $n"
      if $x ping -c 2 -i 0.5 -W 1 -q "$t" >/dev/null 2>&1; then echo "$n $t OK"; else echo "$n $t FAIL"; fi ) &
      i=$((i + 1)); [ $((i % 12)) -eq 0 ] && wait; done; wait
    for d in $(ls /sys/class/net | grep "^bond0\\."); do ip neigh flush dev $d; done
    for n in $(ip netns list | cut -d" " -f1); do ip netns exec $n ip neigh flush all; done' 2>/dev/null; }

# GPU state from EDA: "<server> <gpu> <tenant|-> <prefix|->" (hosts.sh gpu_state = the same join)
eval "$(sed -n '/^gpu_state(){/,/^}/p' "$HERE/hosts.sh")"
STATE=$(gpu_state) || { ok "GPU bookings (edactl query + Interface labels)" "READ FAILED"; rc=1; }

echo "== 2 frontend VPCs (one subnet per tenant, tenants <-> shared-services by route leaking)"
# endpoint table: sim netns address vpc (N = tenantN N.N.N.0/24, s = shared-services ip-vrf: shared-service
# 192.168.20.0/24). A booked GPU is an endpoint only when its tenant's VN exists; storage-1 has one per live tenant.
EP="shared-service - 192.168.20.10 s"
for t in $TENANTS; do EP+=$'\n'"storage-1 tenant$t $t.$t.$t.250 $t"; done
G=$(awk -v ts=" $TENANTS " 'index(ts, " " $3 " ") {s = $1; sub(/gpu-server-/, "", s); printf "%s gpu%s %s.%s.%s.%d %s\n", $1, $2, $3, $3, $3, 10 * s + $2, $3}' <<<"$STATE")
[ -n "$G" ] && EP+=$'\n'"$G"
# expected result of <source vpc> -> <target vpc> (manifests/leaking.yaml): own VPC OK; tenant <-> shared OK when that
# tenant leaks; tenant <-> tenant never; storage-1 (source or target) = own tenant only
expect(){ awk -v sv="$1" -v tip="$3" -v sh="$4" -v lk=" $LEAKS " '
  $3 == tip { tv = $4; th = $1 }
  END { r = "FAIL"
        if (tv == sv) r = "OK"
        else if (sh == "storage-1" || th == "storage-1") r = "FAIL"
        else if (sv != "s" && tv == "s" && index(lk, " " sv " ")) r = "OK"
        else if (sv == "s" && tv != "s" && index(lk, " " tv " ")) r = "OK"
        print r }' <<<"$EP"; }
# targets = SAMPLE: the plain hosts + ONE GPU per (server, tenant) = its lowest booked GPU.
TG=$(awk '($2 == "-" || !seen[$1 " " $4]++) && !ip[$3]++' <<<"$EP")
good=0 iso=0 bad=0 want=0 sgood=0 siso=0
for h in $(awk '{print $1}' <<<"$EP" | sort -u); do
  lines=()
  while read -r sh sn sip sv; do
    [ "$sh" = "$h" ] || continue
    while read -r th tn tip tv; do [ "$tip" = "$sip" ] || lines+=("$sn $tip"); done <<<"$TG"
  done <<<"$EP"
  while read -r n ip res; do
    [ -n "$ip" ] || continue
    read -r sip sv <<<"$(awk -v h=$h -v n=$n '$1==h && $2==n {print $3, $4}' <<<"$EP")"
    exp=$(expect "$sv" "$sip" "$ip" "$h")
    [ "$exp" = OK ] && want=$((want+1))
    if [ "$sv" != s ] && [ "$ip" != "${ip%.250}" ] && [ "$h" != storage-1 ]; then   # a GPU -> a tenant's storage
      [ "$exp" = OK ] && [ "$res" = OK ] && sgood=$((sgood+1)); [ "$exp" = FAIL ] && [ "$res" = FAIL ] && siso=$((siso+1))
    fi
    if [ "$exp" = OK ] && [ "$res" = OK ]; then good=$((good+1))
    elif [ "$exp" = FAIL ] && [ "$res" = FAIL ]; then iso=$((iso+1))
    else bad=$((bad+1)); echo "  WRONG: $h/$n ($sv $sip) -> $ip $res (expected $exp)"; fi
  done <<<"$(pings "$h" "${lines[@]}")"
done
ok "frontend sample OK / isolated / wrong (baseline see plan)" "$good / $iso / $bad"; [ $bad -eq 0 ] && [ $good -eq $want ] || rc=1
[ -n "$TENANTS" ] && ok "  of which GPU -> own storage OK / other tenant's storage isolated" "$sgood / $siso"

echo "== 3 backend GPU NICs (same tenant reachable, other tenant isolated)"
# booked GPU table: server netns address tenant
BK=$(awk '$3 != "-" && $4 != "-" {printf "%s gpu%s %s::2 %s\n", $1, $2, $4, $3}' <<<"$STATE")
nb=$(awk '$3 != "-" && $4 == "-"' <<<"$STATE" | wc -l)
[ "$nb" -eq 0 ] || { echo "  $nb booked GPU(s) without an EDA /64"; rc=1; }
good=0 iso=0 bad=0 want=0
for h in $(awk '{print $1}' <<<"$BK" | sort -u); do
  lines=()
  while read -r sh sn sa st; do
    [ "$sh" = "$h" ] || continue
    while read -r th tn ta tt; do [ "$ta" = "$sa" ] || lines+=("$sn $ta"); done <<<"$BK"
  done <<<"$BK"
  while read -r n ip res; do
    [ -n "$ip" ] || continue
    st=$(awk -v h=$h -v n=$n '$1==h && $2==n {print $4}' <<<"$BK"); tt=$(awk -v a=$ip '$3==a {print $4}' <<<"$BK")
    [ "$st" = "$tt" ] && want=$((want+1))
    if [ "$st" = "$tt" ] && [ "$res" = OK ]; then good=$((good+1))
    elif [ "$st" != "$tt" ] && [ "$res" = FAIL ]; then iso=$((iso+1))
    else bad=$((bad+1)); echo "  WRONG: $h/$n -> $ip $res (tenant $st -> $tt)"; fi
  done <<<"$(pings "$h" "${lines[@]}")"
done
ok "backend matrix OK / isolated / wrong" "$good / $iso / $bad"; [ $bad -eq 0 ] && [ $good -eq $want ] || rc=1
ok "GPUs per tenant (baseline: free=16)" \
  "$(awk '{c[$3 == "-" ? "free" : "tenant" $3]++} END {for (k in c) printf "%s=%d ", k, c[k]}' <<<"$STATE" | tr ' ' '\n' | sort -V | tr '\n' ' ')"
# a GPU labelled for a tenant whose VN does not exist = booked in the backend only (no frontend network yet)
for t in $(awk '$3 != "-" {print $3}' <<<"$STATE" | sort -un); do
  [[ " $TENANTS " == *" $t "* ]] || ok "tenant$t GPUs without VirtualNetwork tenant$t" "backend only (no frontend VPC)"
done

echo "== 4 VRF routing (route leaking in the route tables, isolation, no default route)"
RT='.namespace.node.srl.network-instance.route-table.ipv4-unicast.route fields [route-type, active, preference]'
# rt <node> <vrf> <prefix>: the ACTIVE route as "<columns 6, NF-2, NF>" of the EQL row, empty when there is none
rt(){ E query "$RT where (.namespace.node.name = \"$1\" and .namespace.node.srl.network-instance.name = \"$2\" and ipv4-prefix = \"$3\")" | awk 'NR > 1 && NF > 5 && $(NF-1) == "true" {print $6, $(NF-2), $NF; exit}'; }
# per live tenant, on a GPU leaf (fe-leaf-3: GPU-server trunks) and a shared-host leaf (fe-leaf-1: storage-1 + shared-service);
# isolation against ONE other live tenant (the next in the list) keeps the query count small with 10 tenants
CHK=()
set -- $TENANTS
for t in $TENANTS; do
  shift; o=${1:-}; [ -n "$o" ] || o=$(awk '{print $1}' <<<"$TENANTS"); [ "$o" = "$t" ] && o=""
  if [[ " $LEAKS " == *" $t "* ]]; then w=present d=leaked; else w=absent d="island: not leaked"; fi
  CHK+=("fe-leaf-3 tenant$t-vrf 192.168.20.0/24 $w shared-service ($d)")
  CHK+=("fe-leaf-1 shared-services-vrf $t.$t.$t.0/24 $w tenant$t ($d)")
  CHK+=("fe-leaf-3 tenant$t-vrf 0.0.0.0/0 absent default route (no internet)")
  [ -n "$o" ] && CHK+=("fe-leaf-3 tenant$t-vrf $o.$o.$o.0/24 absent tenant$o subnet (tenant isolation)")
done
[ ${#CHK[@]} -eq 0 ] && ok "no tenant VRF (baseline)" "-"
for l in "${CHK[@]}"; do
  read -r node vrf pf want desc <<<"$l"; r=$(rt "$node" "$vrf" "$pf")
  ok "$node $vrf: $pf = $desc" "${r:-none}"
  if [ "$want" = present ]; then [ -n "$r" ] || rc=1; else [ -z "$r" ] || rc=1; fi
done
# every gateway .1 = the ONE anycast MAC 00:00:5e:00:01:01 (EDA default, same on all 4 leaves)
gm=$($K -n eda-system exec deploy/cx-${NS}--shared-service-sim -c shared-service -- sh -c "ping -c 1 -W 1 -q 192.168.20.1 >/dev/null 2>&1; ip neigh show 192.168.20.1 | awk '{print \$5}'" 2>/dev/null)
ok "shared-service gateway 192.168.20.1 MAC (want the anycast MAC)" "${gm:-no-arp}"; [ "$gm" = 00:00:5e:00:01:01 ] || rc=1

if [[ " ${VERIFY_SKIP:-} " == *" 7 "* ]]; then echo "== 7 skipped (VERIFY_SKIP)"; else
echo "== 7 monitoring + alerting (Threshold port-traffic-high -> notifier lab-alarms -> alert-sink)"
# active test: 15 s ping flood (1400 B) shared-service -> its anycast gateway 192.168.20.1: the leaf answers out of its
# e1-3 at ≈2.5 Mb/s (MEASURED 2026-12-07, fe-leaf-2 out-bps 2.55 M) ⇒ PortTrafficHigh warning (≥1 Mb/s) must reach the
# receiver. WHY a flood to the gateway: since 2026-12-07 (per-tenant storage, storage-2 removed) the baseline has ONE
# addressed fabric host (until then: iperf3 30 Mb/s storage-1 -> storage-2 ⇒ 4 major alarms)
SINK(){ $K -n eda-system exec deploy/eda-toolbox -- curl -s -m 5 http://alert-sink.neocloud.svc:8080/alerts 2>/dev/null; }
n0=$(SINK | python3 -c 'import sys,json; print(sum("PortTrafficHigh" in str(r["message"]) for r in json.load(sys.stdin)))' 2>/dev/null)
if [ -z "$n0" ]; then ok "alert receiver reachable from EDA" "NO"; rc=1
else
  ok "alert receiver reachable from EDA" "yes ($n0 PortTrafficHigh alerts so far)"
  # NEW raise after the burst started (received >= t0, not a CLEAR). WHY not "count went up": the sink keeps only its
  # last 200 alerts; after heavy traffic (traffic.py) it is full and the count stays flat (2026-11-16)
  t0=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  $K -n eda-system exec deploy/cx-${NS}--shared-service-sim -c shared-service -- ping -f -s 1400 -w 15 -q 192.168.20.1 >/dev/null 2>&1 &
  got=no; for _ in $(seq 1 12); do sleep 5
    n=$(SINK | python3 -c 'import sys,json; print(sum(r["received"] >= sys.argv[1] and "PortTrafficHigh" in str(r["message"]) and "CLEAR" not in str(r["message"].get("title", "")) for r in json.load(sys.stdin)))' "$t0" 2>/dev/null)
    [ "${n:-0}" -gt 0 ] && { got=yes; break; }; done; wait
  ok "15 s ping flood -> PortTrafficHigh alert delivered" "$got"; [ $got = yes ] || rc=1
fi
fi

echo "== 8 link validation (EDA check workflows + LLDP vs topology)"
# CheckInterfaces + CheckDefaultBgpPeers WITH selectors (empty spec = checks nothing and still says Success; IslPing
# says Success even with an ISL cut on this IPv6-unnumbered underlay: both measured 2026-11-09 ⇒ not used here).
# Counter sub-check DiscardedPackets left out: it fails a node whenever ANY port's discard counter moves during its
# 30 s window: on a healthy lab 3 of 5 runs failed on sporadic discards (be-rail GPU ports, border-router-2 e1-4)
# although a quiet 5-min window showed 0 discards on all 956 ports; source NOT pinned (measured 2026-11-09, plan.md § PHASE 5).
SEL='[ "fabric=frontend", "fabric=backend" ]'
ts=$(date +%s)
cat <<EOW | $K create -f - >/dev/null 2>&1
apiVersion: interfaces.eda.nokia.com/v1
kind: CheckInterfaces
metadata: { name: verify-interfaces-$ts, namespace: $NS }
spec:
  nodeSelectors: $SEL
  checkStateCounters: { checks: [ EthernetCRC, EthernetFrameSize, EthernetPauseFrames, CarrierTransitions, TransceiverHealth, LACPErrors, IfPacketErrors ] }
---
apiVersion: protocols.eda.nokia.com/v2
kind: CheckDefaultBgpPeers
metadata: { name: verify-bgp-peers-$ts, namespace: $NS }
spec: { nodeSelectors: $SEL }
EOW
wf(){ local i st; for i in $(seq 1 60); do st=$($K -n $NS get "$1" -o jsonpath='{.metadata.annotations.workflows\.core\.eda\.nokia\.com/state}' 2>/dev/null)
  [ "$st" = Completed ] || [ "$st" = Failed ] && break; sleep 3; done; echo "$st"; }
wf checkinterfacess.interfaces.eda.nokia.com/verify-interfaces-$ts >/dev/null
r=$($K -n $NS get checkinterfacess.interfaces.eda.nokia.com/verify-interfaces-$ts -o json 2>/dev/null | python3 -c '
import json,sys; st=json.load(sys.stdin).get("status",{}); u=d=0
for n in st.get("details",[]): a=n.get("aggregateCount",{}); u+=a.get("up",0); d+=a.get("down",0)
print(st.get("result","?"), f"{u}/{u+d} up")' 2>/dev/null)
ok "CheckInterfaces (all switches)" "$r"; [[ "$r" == Success* ]] && [[ "$r" != *" 0/0 "* ]] || rc=1
wf checkdefaultbgppeerss.protocols.eda.nokia.com/verify-bgp-peers-$ts >/dev/null
r=$($K -n $NS get checkdefaultbgppeerss.protocols.eda.nokia.com/verify-bgp-peers-$ts -o jsonpath='{.status.result}' 2>/dev/null)
ok "CheckDefaultBgpPeers (all switches)" "$r"; [[ "$r" == *successful* ]] && [[ "$r" != *" 0/0 "* ]] || rc=1
$K -n $NS delete checkinterfacess.interfaces.eda.nokia.com/verify-interfaces-$ts checkdefaultbgppeerss.protocols.eda.nokia.com/verify-bgp-peers-$ts >/dev/null 2>&1
n=$(E query '.namespace.alarms.v1.current-alarm fields [name] where (.namespace.alarms.v1.current-alarm.type = "LLDPTopologyMisaligned")' | grep -c LLDP)
ok "LLDP neighbours that contradict the topology" "$n"; [ "$n" -eq 0 ] || rc=1

if [[ " ${VERIFY_SKIP:-} " == *" 9 "* ]]; then echo "== 9 skipped (VERIFY_SKIP)"
# NetBox PARKED since 2026-11-16 (owner Q1 C): section 9 runs only when deploy.sh --phase netbox put it back
elif ! $K -n $NS get instances.netbox.eda.nokia.com netbox >/dev/null 2>&1; then echo "== 9 NetBox: not deployed (parked; deploy.sh --phase netbox) — skipped"; else
echo "== 9 NetBox (IPAM for day-2 allocations, EDA inventory in NetBox) — NOT re-verified since 2026-12-01"
NETBOX_URL="${NETBOX_URL:-http://$(nc_host "$EDA_URL"):9506}"
NBQ(){ curl -s -m 10 -H "Authorization: Token $($K -n $NS get secret netbox-api-token -o jsonpath='{.data.apiToken}' | base64 -d)" \
  "$NETBOX_URL/api/$1" | python3 -c 'import json,sys;print(json.load(sys.stdin)["count"])' 2>/dev/null; }
r=$($K -n $NS get instances.netbox.eda.nokia.com netbox -o jsonpath='{.status.reachable}' 2>/dev/null)
ok "EDA NetBox app reaches NetBox" "${r:-missing}"; [ "$r" = true ] || rc=1
r=$($K -n $NS get indexallocationpool nb-attach-vlans -o jsonpath='{.spec.segments}' 2>/dev/null)
ok "pool nb-attach-vlans (from NetBox VLAN group)" "${r:-missing}"; [ "$r" = '[{"size":100,"start":300}]' ] || rc=1
r=$(NBQ 'dcim/devices/?limit=1')
ok "EDA switches in NetBox (want $N_SW)" "${r:-?} devices, $(NBQ 'dcim/cables/?limit=1') cables"; [ "$r" = "$N_SW" ] || rc=1
fi

[ $rc -eq 0 ] && echo "== neocloud verify: ALL PASS" || echo "== neocloud verify: PROBLEMS (rc=$rc)"
exit $rc
