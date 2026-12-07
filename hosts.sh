#!/usr/bin/env bash
# neocloud — host networking inside the 7 network-multitool sims (idempotent; a sim's netns config is lost on every pod
# restart ⇒ re-run after one). Called by deploy.sh phase hosts.
#   bash hosts.sh [host ...]        default: all        (gpu-server-N = that server's 4 GPUs + its bond)
#   Following EDA = `python3 traffic.py start` (since 2026-12-07, owner: one script for hosts + demo traffic; it
#   replaced `bash hosts.sh --follow`): it re-runs this script for a GPU server whose labels / /64s changed, for
#   storage-1 when a tenant VPC appears or goes (= the storage controller's job) and for a host whose sim pod restarted.
#
# Frontend (VPCs, manifests/vpcs.yaml): bond0 = 802.3ad over the two NICs to the leaf pair (= partner of the all-active
#   ESI-LAG lag-<host>-local); bond0.<vlan> = host address; routes $VPC_ROUTES (the other VPC subnets) via the anycast
#   gateway .1, so every reachability test (also the ones that must FAIL) goes through the fabric. The default route
#   stays on eth0 (sim pod network = out-of-band).
#   ONE subnet per tenant, no overlap (owner 2026-11-12):
#     tenantN (N = 1..10) N.N.N.0/24 VLAN 100+N: GPU VMs only, GPU number SG = .SG (owner 2026-12-01: tenant N =
#       N.N.N.0/24, VLAN = 100 + tenant ID; created on demand by tenant-onboarding/terraform (1-5) + python (6-10))
#     shared-services = ONE ip-vrf, ONE subnet, reached by route leaking, on fe-leaf-1/2:
#       shared-service 192.168.20.0/24 VLAN 111: shared-service .10 (stands for any common service)
#     PER-TENANT STORAGE since 2026-12-07 (owner Q1-Q3 A; storage-2 removed, storage left shared-services): storage-1
#       bond0 = trunk of every tenant VLAN (LAG label frontend=storage, selected by every tenant VLAN); per LIVE tenant
#       VPC (VirtualNetwork tenantN exists) netns tenantN = the tenant's virtual storage server (like a NetApp SVM /
#       WEKA network space): macvlan vlan<100+N> on bond0.<100+N>, N.N.N.250/24, forwarding off, NO default route
#       (serves its own subnet only). Own netns per tenant = own routing + ARP table ⇒ storage-1 can never route
#       tenant A -> tenant B. GOTCHA measured 2026-12-07: the sims run ip_forward=1 and the host kernel has no `vrf`
#       module ("Unknown device type") ⇒ Linux VRF devices impossible, netns used instead (no module, portable).
#       Tenant VPC gone ⇒ its netns + bond0.<vlan> deleted.
#       (until 2026-12-07: storage 192.168.10.0/24 VLAN 110 in shared-services, storage-1 .11 + storage-2 .12; until
#       2026-12-01 10.10.10.0/24 + 10.20.20.0/24)
#   NO internet since 2026-12-01 (owner): the FRR internet router, fw-1 (VRF internet) and shared-service-2 (DC2) are gone.
#   NIC numbers (topology/gen-topology.py): gpu-server-N eth5+eth6 (eth1..4 = rail NICs), everyone else eth1+eth2.
# GPU servers = PER-GPU TENANCY (owner 2026-11-02, like aifabric: tenant = `backend` label (tenant1..tenant10) of the
#   GPU's rail Interface be-rail-<G>-ethernet-1-<S>, read live; no label = free GPU). 4 GPUs per server since
#   2026-12-01 (owner Q1; was 8). Inside sim gpu-server-S:
#   root netns = the server/hypervisor: bond0 (eth5+eth6) + bond0.101 … bond0.110 = trunk of every tenant VLAN
#     (LAG label frontend=tenant-trunk), no address.
#   netns gpuG (G = 1..4) = GPU G's VM: railG = macvlan PASSTHRU on NIC ethG (ethG itself stays in the root netns:
#     GOTCHA measured 2026-11-02, moving ethG into a netns breaks the CX sim: cxmgr manages ethG by name in the pod
#     netns, errors "No such device" and every ethN-cx peer of that sim went DOWN, bond included) + railG.1 (gpuVLAN 1)
#     = <EDA /64>::2, route fd00:100::/32 via ::1 (every rail of its
#     tenant; same-server GPUs reach each other only over the fabric, like NVLink off) + frontend leg fe-1|fe-2 =
#     macvlan (bridge) on bond0.<tenant VLAN>, <tenant /24>.(100+10*S+G)/24, default route via the anycast gateway
#     (SR-IOV VF of the frontend NIC) + own lldpd announcing the physical identity (system name gpu-server-S, port ethG).
#   free GPU: ethG.1 without address, no frontend leg. /64s read live from EDA (booked ports only, like aifabric).
#   frontend leg of GPU SG of tenant N = fe-N, N.N.N.SG/24 on bond0.(100+N), default route via N.N.N.1. A tenant without a
#   VLAN entry below would get its rail /64 only (backend-only), kept as a fallback.
# Every host: hostname = sim name + lldpd (ifname port-id), so the switches' LLDP table names it.
set -uo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib/connect.sh"; nc_resolve
K="$KUBECTL"
NS=neocloud
ONLY=" $* "
rc=0
want(){ [ "$ONLY" = "  " ] || [[ "$ONLY" == *" $1 "* ]]; }

declare -A FE=(   # host -> "nic1 nic2 vlan cidr gw net" (vlan "-" = bond only; net = own subnet, never routed via gw)
  [shared-service]="eth1 eth2 111 192.168.20.10/24 192.168.20.1"
  [storage-1]="eth1 eth2 storage - -"
  [gpu-server-1]="eth5 eth6 trunk - -"
  [gpu-server-2]="eth5 eth6 trunk - -"
  [gpu-server-3]="eth5 eth6 trunk - -"
  [gpu-server-4]="eth5 eth6 trunk - -"
)
ORDER="shared-service storage-1 gpu-server-1 gpu-server-2 gpu-server-3 gpu-server-4"
declare -A VLAN NET                       # tenant N -> frontend VLAN 100+N on the GPU server trunk, subnet N.N.N.0/24 (gw .1)
VPC_ROUTES="192.168.20.0/24"                   # every VPC subnet; own subnet skipped (connected)
for n in $(seq 1 10); do VLAN[$n]=$((100 + n)); NET[$n]=$n.$n.$n; VPC_ROUTES+=" $n.$n.$n.0/24"; done
                                                               # (10.96/12 = the cluster's service range, never route it)

sim_run(){  # sim_run <host> <script>
  $K -n eda-system exec -i "deploy/cx-${NS}--$1-sim" -c "$1" -- sh -s <<<"$2"
}
wait_ports(){  # wait_ports <host> <n>: cxdp plugs ethN ~60 s after the pod is Running
  local h="$1" n="$2" i
  $K -n eda-system rollout status "deploy/cx-${NS}--${h}-sim" --timeout=300s >/dev/null 2>&1 || return 1
  for i in $(seq 1 30); do
    $K -n eda-system exec "deploy/cx-${NS}--$h-sim" -c "$h" -- sh -c \
      "for i in \$(seq 1 $n); do test -e /sys/class/net/eth\$i || exit 1; done" 2>/dev/null && return 0
    sleep 5
  done
  return 1
}

# root lldpd: GPU servers only on the bond NICs (the rail NICs speak LLDP from their GPU VM)
LLDP='hostname "$H" 2>/dev/null; lldpcli show configuration >/dev/null 2>&1 || lldpd -I "$LIF" >/dev/null 2>&1; sleep 1; lldpcli configure lldp portidsubtype ifname >/dev/null 2>&1; true'

# gpu_state: "<server> <gpu> <tenant|-> <prefix|->" per GPU: tenant = 1|2 = live `backend` label of its rail Interface
# (tenant1..tenant10, "tenant" stripped: the internal short code of VLAN/NET/fe-<x>), prefix = the /64
# EDA rendered on that leaf port (subinterface index 1; booked ports only)
# Returns 1 + prints nothing when EDA or kubectl cannot be read (WHY 2026-12-07: a failed query used to look like "no
# /64 rendered" ⇒ a GPU server run flushed every booked GPU VM; the follower now runs this script unattended).
gpu_state(){
  local raw pfx lab
  raw=$($K -n eda-system exec deploy/eda-toolbox -- edactl -n "$NS" query \
    '.namespace.node.srl.interface.subinterface.ipv6.address fields [ip-prefix] where (.namespace.node.srl.interface.subinterface.index = 1)' 2>/dev/null) || return 1
  pfx=$(awk '$5 ~ /^fd/ {sub(/::1\/64$/, "", $5); print $2, $3, $5}' <<<"$raw")
  lab=$($K -n "$NS" get interfaces.interfaces.eda.nokia.com -l role=gpu \
    -o jsonpath='{range .items[*]}{.metadata.labels.host} {.metadata.labels.rail} {.metadata.labels.backend}{"\n"}{end}') || return 1
  awk 'FILENAME == ARGV[1] {pf[$1 " " $2] = $3; next}
       NF >= 2 {s = $1; sub(/^gpu-server-/, "", s); k = "be-rail-" $2 " ethernet-1/" s
                t = (NF == 3 ? $3 : "-"); sub(/^tenant/, "", t)
                print $1, $2, t, (k in pf ? pf[k] : "-")}' <(echo "$pfx") <(echo "$lab") | sort -k1,1 -k2n
}

# tenants_live: the tenant numbers N whose VirtualNetwork tenantN exists (= onboarded, its VLAN is on storage-1's trunk)
tenants_live(){
  $K -n "$NS" get virtualnetworks.services.eda.nokia.com -o name 2>/dev/null \
    | sed -n 's|.*/tenant\([0-9][0-9]*\)$|\1|p' | sort -n | tr '\n' ' '
}

if [ "${1:-}" = --follow ]; then   # replaced 2026-12-07 (owner: one script for hosts + demo traffic)
  echo "hosts.sh --follow is gone: run  python3 traffic.py start  (follows the hosts AND runs the demo traffic;" >&2
  echo "  --no-traffic = hosts only; status / log / stop)" >&2
  exit 2
fi

STATE=$(gpu_state) || { STATE=""; GPU_READ=failed; }

gpu_script(){  # gpu_script <server> -> shell lines for its GPU VMs (netns gpuG)
  local h="$1" s="${1#gpu-server-}" g t p out="" N vl ip
  while read -r _ g t p; do
    N="ip netns exec gpu$g"
    out+="ip netns list | grep -qw gpu$g || ip netns add gpu$g
ip link del eth$g.1 2>/dev/null; sysctl -qw net.ipv6.conf.eth$g.disable_ipv6=1; ip link set eth$g up
if ! $N ip link show rail$g >/dev/null 2>&1; then
  ip link del g$g-rail 2>/dev/null; ip link add g$g-rail link eth$g type macvlan mode passthru
  ip link set g$g-rail netns gpu$g; $N ip link set g$g-rail name rail$g
fi
$N sh -c 'ip link set lo up; sysctl -qw net.ipv4.ip_forward=0 net.ipv6.conf.all.forwarding=0 net.ipv6.conf.all.accept_ra=0 net.ipv6.conf.default.accept_ra=0
  ip link set rail$g up; ip link show rail$g.1 >/dev/null 2>&1 || ip link add link rail$g name rail$g.1 type vlan id 1
  echo 0 > /proc/sys/net/ipv6/conf/rail$g.1/accept_ra; ip link set rail$g.1 up'
lldpcli -u /run/lldpd-gpu$g.sock show configuration >/dev/null 2>&1 || $N lldpd -u /run/lldpd-gpu$g.sock -I rail$g >/dev/null 2>&1
"
    if [ "$t" != - ] && [ "$p" != - ]; then
      vl=${VLAN[$t]:-}; net=${NET[$t]:-}; ip="$net.$((10 * s + g))"
      out+="$N sh -c 'for a in \$(ip -6 -o addr show dev rail$g.1 scope global | awk \"{print \\\$4}\"); do [ \"\$a\" = \"$p::2/64\" ] || ip -6 addr del \"\$a\" dev rail$g.1; done
  ip -6 addr replace $p::2/64 dev rail$g.1 nodad; ip -6 route replace fd00:100::/32 via $p::1 dev rail$g.1'
for o in \$($N ls /sys/class/net | grep '^fe-'); do [ \$o = fe-$t ] || $N ip link del \$o 2>/dev/null; done
"
      if [ -z "$vl" ]; then   # tenant without a VLAN entry (fallback, none since tenants 1-10 all have one): backend only
        out+="echo \"    GPU $g  tenant$t  rail$g.1 $p::2/64  (backend only: tenant$t has no frontend VPC)\"
"
      else
        out+="if ! $N ip link show fe-$t >/dev/null 2>&1; then
  ip link del g$g-fe 2>/dev/null; ip link add g$g-fe link bond0.$vl type macvlan mode bridge
  ip link set g$g-fe netns gpu$g; $N ip link set g$g-fe name fe-$t
fi
$N sh -c 'ip link set fe-$t up; [ \"\$(ip -4 -o addr show dev fe-$t | awk \"{print \\\$4}\")\" = $ip/24 ] || { ip -4 addr flush dev fe-$t; ip addr add $ip/24 dev fe-$t; }
  ip route replace default via $net.1 dev fe-$t; arping -q -U -c 1 -I fe-$t $ip >/dev/null 2>&1 || true'
echo \"    GPU $g  tenant$t  rail$g.1 $p::2/64  fe-$t $ip/24\"
"
      fi
    else
      out+="$N ip -6 addr flush dev rail$g.1 scope global; for o in \$($N ls /sys/class/net | grep '^fe-'); do $N ip link del \$o 2>/dev/null; done
echo \"    GPU $g  $([ "$t" = - ] && echo 'free (no backend label): parked' || echo "tenant$t, /64 not yet rendered by EDA (re-run)")\"
"
    fi
    # LLDP identity = the PHYSICAL cabling: server name + NIC ethG (EDA compares it with the TopoLink: announcing
    # gpu-server-S-gpuG / railG raised LLDPTopologyMisaligned on all 32 rail links, measured 2026-11-09)
    out+="sleep 0.3; lldpcli -u /run/lldpd-gpu$g.sock configure system hostname $h >/dev/null 2>&1; lldpcli -u /run/lldpd-gpu$g.sock configure ports rail$g lldp portidsubtype local eth$g description eth$g >/dev/null 2>&1
"
  done < <(grep "^$h " <<<"$STATE")
  echo "$out"
}

for h in $ORDER; do
  want "$h" || continue
  read -r n1 n2 vlan cidr gw own <<<"${FE[$h]}"; own=${own:-${cidr%.*}.0/24}
  nmax=${n2#eth}
  case "$vlan" in storage) vtxt="trunk of every tenant VLAN" ;; trunk) vtxt="trunk of the tenant VLANs" ;; *) vtxt="VLAN $vlan ${cidr/-/}" ;; esac
  echo "--> $h (bond0 = $n1 + $n2, $vtxt)"
  wait_ports "$h" "$nmax" || { echo "    $h: pod or NICs not ready"; rc=1; continue; }
  fe="ip link show bond0 >/dev/null 2>&1 || ip link add bond0 type bond mode 802.3ad miimon 100 lacp_rate fast xmit_hash_policy layer3+4
for m in $n1 $n2; do
  [ \"\$(basename \"\$(readlink /sys/class/net/\$m/master 2>/dev/null)\" 2>/dev/null)\" = bond0 ] || { ip link set \$m down; ip link set \$m master bond0; }
  ip link set \$m up
done
ip link set bond0 up
echo \"    bond0 slaves: \$(cat /sys/class/net/bond0/bonding/slaves)\""
  if [ "$vlan" = storage ]; then
    fe+="
sysctl -qw net.ipv4.ip_forward=0 net.ipv6.conf.all.forwarding=0
ip link del bond0.110 2>/dev/null   # retired: shared storage VLAN 110 (until 2026-12-07)"
    # VN list unreadable ⇒ touch no tenant (WHY: an empty list would delete every tenant's storage netns)
    if tl=$(tenants_live); then live=" $tl "; else live=SKIP; rc=1; fe+="
echo \"    tenant VPCs unreadable (EDA / kubectl): storage instances left as they are\""; fi
    for n in "${!VLAN[@]}"; do
      [ "$live" = SKIP ] && break
      vl=${VLAN[$n]}; ip=${NET[$n]}.250
      if [[ "$live" == *" $n "* ]]; then
        fe+="
ip link show bond0.$vl >/dev/null 2>&1 || ip link add link bond0 name bond0.$vl type vlan id $vl
ip link set bond0.$vl up
ip netns list | grep -qw tenant$n || ip netns add tenant$n
if ! ip netns exec tenant$n ip link show vlan$vl >/dev/null 2>&1; then
  ip link del st$n 2>/dev/null; ip link add st$n link bond0.$vl type macvlan mode bridge
  ip link set st$n netns tenant$n; ip netns exec tenant$n ip link set st$n name vlan$vl
fi
ip netns exec tenant$n sh -c 'ip link set lo up; ip link set vlan$vl up
  sysctl -qw net.ipv4.ip_forward=0 net.ipv6.conf.all.forwarding=0 net.ipv6.conf.all.accept_ra=0 net.ipv6.conf.default.accept_ra=0
  ip addr replace $ip/24 dev vlan$vl
  arping -q -U -c 1 -I vlan$vl $ip >/dev/null 2>&1 || true'
echo \"    tenant$n  netns tenant$n  vlan$vl (bond0.$vl) $ip/24\""
      else
        fe+="
ip netns list | grep -qw tenant$n && { ip netns pids tenant$n | xargs -r kill 2>/dev/null; ip netns del tenant$n; }
ip link del bond0.$vl 2>/dev/null"
      fi
    done
    lt=$(echo $live); [ "$live" = SKIP ] || fe+="
echo \"    storage trunk bond0 (tenant VPCs live: ${lt:-none})\""
  elif [ "$vlan" = trunk ]; then
    fe+="
for v in ${VLAN[*]}; do ip link show bond0.\$v >/dev/null 2>&1 || ip link add link bond0 name bond0.\$v type vlan id \$v; ip link set bond0.\$v up; done
echo \"    frontend trunk bond0.101 … bond0.110 (no address; GPU VMs attach per tenant)\""
  elif [ "$vlan" != - ]; then
    fe+="
sysctl -qw net.ipv4.conf.all.arp_ignore=1 net.ipv4.conf.all.arp_announce=2
for d in \$(ls /sys/class/net | grep '^bond0\\.'); do [ \$d = bond0.$vlan ] || ip link del \$d; done
ip link show bond0.$vlan >/dev/null 2>&1 || ip link add link bond0 name bond0.$vlan type vlan id $vlan
ip link set bond0.$vlan up
[ \"\$(ip -4 -o addr show dev bond0.$vlan | awk '{print \$4}')\" = $cidr ] || { ip -4 addr flush dev bond0.$vlan; ip addr add $cidr dev bond0.$vlan; }
for a in \$(ip -4 -o addr show dev bond0.$vlan | awk '{print \$4}'); do [ \$a = $cidr ] || ip addr del \$a dev bond0.$vlan; done
for r in $VPC_ROUTES; do [ \$r = $own ] || ip route replace \$r via $gw dev bond0.$vlan; done
for r in 198.51.100.0/24 192.0.2.0/24 203.0.113.128/26 100.100.100.0/24 200.200.200.0/24 10.20.20.0/24 192.168.10.0/24; do ip route del \$r 2>/dev/null; done   # retired routes (internet test prefixes + fw-1 subnet, gone 2026-12-01; old tenant1/tenant2 + shared-service subnets, renumbered 2026-12-01; shared storage subnet, gone 2026-12-07)
arping -q -U -c 1 -I bond0.$vlan ${cidr%/*} >/dev/null 2>&1 || true
echo \"    frontend bond0.$vlan $cidr gw $gw\""
  fi
  LIF="eth[1-9]*"; [ "$vlan" = trunk ] || [ "$vlan" = storage ] && LIF="$n1,$n2"
  [ "$vlan" = trunk ] && [ -n "${GPU_READ:-}" ] && { echo "    GPU bookings unreadable (EDA / kubectl): GPU VMs left as they are"; rc=1; }
  sim_run "$h" "H=$h; LIF='$LIF'; $LLDP
echo 0 > /proc/sys/net/ipv6/conf/all/accept_ra; echo 0 > /proc/sys/net/ipv6/conf/default/accept_ra
$fe
$([ "$vlan" = trunk ] && gpu_script "$h")" || rc=1
done
exit $rc
