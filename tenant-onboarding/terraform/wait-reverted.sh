#!/usr/bin/env bash
# neocloud — wait until EDA has finished removing a tenant's objects (called by Terraform, tenants.tf).
# WHY: an undo transaction only STARTS when Terraform's destroy returns; a re-create right after failed with
# CrValidationErrorTypeDuplicate (revert txn 1162 still OK-Publishing, 2026-11-12).
#   wait-reverted.sh network <tenant>          done when VirtualNetwork <tenant> and PrefixSet <tenant>-subnet are gone
#                                              (since 2026-12-01: tenants.tf removes a tenant with a delete transaction)
#   wait-reverted.sh gpu <interface> <server>  done when the GPU rail Interface has no backend label; then hosts.sh parks
#                                              that GPU's pod on <server> (not used since 2026-12-01: the follower, traffic.py since 2026-12-07)
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/../../lib/connect.sh"; nc_resolve
what="$1" t="$2" left=""
for i in $(seq 1 60); do
  if [ "$what" = network ]; then
    v=$($KUBECTL -n neocloud get virtualnetworks.services.eda.nokia.com "$t" --ignore-not-found -o name 2>/dev/null)
    p=$($KUBECTL -n neocloud get prefixsets.routingpolicies.eda.nokia.com "$t-subnet" --ignore-not-found -o name 2>/dev/null)
    left=""; [ -n "$v" ] && left="VirtualNetwork $t "; [ -n "$p" ] && left+="PrefixSet $t-subnet"
  else
    left=$($KUBECTL -n neocloud get interfaces.interfaces.eda.nokia.com "$t" -o jsonpath='{.metadata.labels.backend}' 2>/dev/null)
  fi
  if [ -z "$left" ]; then
    [ "$what" = gpu ] && echo "EDA release of $t complete after $((i * 2)) s" || echo "EDA removal ($what $t) complete after $((i * 2)) s"
    # one hosts.sh per server at a time (several GPUs of one server are released in parallel: concurrent runs raced,
    # "Nexthop has invalid gateway", 2026-11-12)
    if [ "$what" = gpu ] && [ -n "${3:-}" ]; then
      $(command -v flock >/dev/null && echo flock "/tmp/neocloud-hosts-$3.lock") bash "$HERE/../../hosts.sh" "$3" 2>&1 | grep -E '^-->|free'
    fi
    exit 0
  fi
  sleep 2
done
echo "EDA removal ($what $t) not complete after 120 s, still present: $left"; exit 1
