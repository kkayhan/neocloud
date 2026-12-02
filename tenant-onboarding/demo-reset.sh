#!/usr/bin/env bash
# neocloud — reset the GPU tenancy demo to the baseline (no tenant VPC, every GPU free), whatever made the tenants:
#   1 Terraform state present        ⇒ terraform destroy (delete + release transactions, tenants.tf)
#   2 leftover tenant objects        ⇒ the GUI act, the python tool or a merged merge request: delete every tenant1..10
#     VirtualNetwork / leak Policy / PrefixSet, put the shared objects back to the repo baseline (backend.yaml = groups
#     tenant1..10, leaking.yaml = shared side of the leaking), remove every GPU's backend label
#   3 old tenant logins (user/group/roles tenant2 of the pre-2026-12-01 Terraform) if still there
#   4 server side: hosts.sh parks the released GPU pods
# The desired-state files are NOT changed: terraform/tenants.auto.tfvars + python/tenants.yaml still list what you put
# there, so the next plan/apply re-creates it (empty them for a clean demo start).
#   bash tenant-onboarding/demo-reset.sh                 reset the demo on a running lab
#   bash tenant-onboarding/demo-reset.sh --lab-destroy   (destroy.sh) the namespace is about to go: only drop the local
#                                                        Terraform state + old tenant logins; nothing changed in the fabric
# Step 2 uses kubectl (Kubernetes-API transactions: fine for a reset, they skip EDA pipelines, none exist in neocloud).
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/../lib/connect.sh"; nc_resolve
K="$KUBECTL"; NS=neocloud; M="$HERE/../manifests"
LAB_DESTROY=no; [ "${1:-}" = --lab-destroy ] && LAB_DESTROY=yes

echo "== 1 Terraform (tenants 1-5)"
if [ $LAB_DESTROY = yes ]; then
  rm -f "$HERE/terraform/terraform.tfstate" "$HERE/terraform/terraform.tfstate.backup"; echo "   local state dropped (lab destroy)"
elif [ -n "$(terraform -chdir="$HERE/terraform" state list 2>/dev/null | grep -v '^data\.')" ]; then
  terraform -chdir="$HERE/terraform" destroy -auto-approve -input=false -no-color | grep -E 'Destroy complete|Error|removal' || true
else
  echo "   no Terraform state"
fi

echo "== 2 leftover tenant objects + GPU labels (GUI act, python tool, merge request)"
if [ $LAB_DESTROY = yes ]; then echo "   skipped (lab destroy)"
else
  n=0
  for t in $(seq 1 10); do
    for o in virtualnetworks.services.eda.nokia.com/tenant$t policys.routingpolicies.eda.nokia.com/leak-tenant$t-export \
             policys.routingpolicies.eda.nokia.com/leak-tenant$t-import prefixsets.routingpolicies.eda.nokia.com/tenant$t-subnet; do
      $K -n $NS get "$o" >/dev/null 2>&1 && $K -n $NS delete "$o" >/dev/null && n=$((n+1))
    done
  done
  echo "   tenant objects deleted: $n"
  $K apply -f "$M/backend.yaml" -f "$M/leaking.yaml" 2>&1 | grep -vE 'unchanged|^Warning: resource .* last-applied-configuration' | sed 's/^/   /'
  n=0
  for i in $($K -n $NS get interfaces.interfaces.eda.nokia.com -l role=gpu -o jsonpath='{range .items[?(@.metadata.labels.backend)]}{.metadata.name}{"\n"}{end}'); do
    $K -n $NS label interfaces.interfaces.eda.nokia.com "$i" backend- >/dev/null && n=$((n+1))
  done
  echo "   GPUs released: $n"
fi

echo "== 3 old tenant logins (tenant2 user/group/roles of the pre-2026-12-01 Terraform)"
python3 -I - "$HERE/../lib" <<'PY'
import json, os, sys
sys.path.insert(0, sys.argv[1]); import eda_auth as ea
B = ea.eda_url()
# admin rights: the EDA admin when its password is given (destroy.sh), else user terraform (group system-administrator,
# created by deploy phase users) so a later reset needs no password
user, pw = ("terraform", "terraform") if "EDA_ADMIN_PASSWORD" not in os.environ else (os.environ.get("EDA_ADMIN_USER", "admin"), os.environ["EDA_ADMIN_PASSWORD"])
st, t = ea.user_token(B, user, pw)
if st != 200:
    st, t = ea.user_token(B, "admin", "admin")
if st != 200:
    sys.exit(f"   EDA login failed (as {user}, then admin): HTTP {st} {t}; set EDA_ADMIN_PASSWORD")
H = {"Authorization": "Bearer " + t}
def call(m, path):
    st, b = ea.http(m, B + path, H)
    return st, (json.loads(b) if st == 200 and b.strip() else None)
gone = 0
for u in call("GET", "/core/admin/users")[1] or []:
    if u.get("username") == "tenant2": print("   user tenant2:", call("DELETE", f"/core/admin/users/{u['uuid']}")[0]); gone += 1
for g in call("GET", "/core/admin/groups")[1] or []:
    if g.get("name") == "tenant2": print("   group tenant2:", call("DELETE", f"/core/admin/groups/{g['uuid']}")[0]); gone += 1
for path in ("/core/admin/roles/tenant2-gui", "/core/admin/namespaces/neocloud/roles/tenant2-viewer"):
    if call("GET", path)[0] == 200: print("  ", path.rsplit("/", 1)[1] + ":", call("DELETE", path)[0]); gone += 1
print("   none" if not gone else "   done")
PY

[ $LAB_DESTROY = yes ] && exit 0
echo "== 4 server side"
bash "$HERE/../hosts.sh" gpu-server-1 gpu-server-2 gpu-server-3 gpu-server-4 | grep -cE 'free \(no backend label\)' | sed 's/^/   GPU pods parked: /'
echo "== baseline: VPCs $($K -n $NS get virtualnetworks.services.eda.nokia.com --no-headers | awk '{print $1}' | tr '\n' ' ')· booked GPUs $($K -n $NS get interfaces.interfaces.eda.nokia.com -l role=gpu,backend --no-headers 2>/dev/null | wc -l)"
echo "   desired-state files unchanged: $(grep -cE '^\s+[0-9]+ = ' "$HERE/terraform/tenants.auto.tfvars") tenant(s) in terraform/tenants.auto.tfvars, $(grep -cE '^\s+[0-9]+:' "$HERE/python/tenants.yaml") in python/tenants.yaml"
