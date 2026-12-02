#!/usr/bin/env bash
# neocloud Terraform (GPU tenancy, tenants 1-5): one-time setup after every lab deploy — writes terraform.tfvars
# (git-ignored: the EDA address deploy.sh saved) and runs terraform init. The desired state is tenants.auto.tfvars.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
source ../../lib/connect.sh; nc_resolve
[ -n "${EDA_URL:-}" ] || { echo "EDA address unknown: run ./deploy.sh first (it saves the connection) or set EDA_URL" >&2; exit 1; }
command -v terraform >/dev/null || { echo "terraform is not installed (1.9 or newer: https://developer.hashicorp.com/terraform/install)" >&2; exit 1; }
umask 077
printf '# written by setup.sh %s — local only (git-ignored)\neda_url = "%s"\n' "$(date -u +%FT%TZ)" "$EDA_URL" > terraform.tfvars
terraform init -input=false
echo "ready: edit tenants.auto.tfvars, then terraform plan · terraform apply"
