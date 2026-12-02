# neocloud — GPU tenancy by file, Terraform side (owner 2026-12-01): tenants 1-5 declared in tenants.auto.tfvars;
# `terraform plan` / `terraform apply` make EDA match the file (tenant VPCs created/removed, GPUs booked/released).
# Tenants 6-10 belong to the python REST tool (../python/tenants.yaml, owner R3-Q3 B). Design + decisions:
# plan.md § STATUS 2026-12-01 GPU TENANCY BY FILE.
#   EDA REST transactions (owner R2-Q4 B: transaction style, not typed resources): restapi = one transaction per tenant
#   network + one per GPU booking, each with an explicit undo transaction; core-v1 = wait for each result;
#   http = EDA login + read-only queries (LLDP, GPU ports).
terraform {
  required_version = ">= 1.9.0"
  required_providers {
    core-v1 = { source = "nokia-eda/core-v1", version = "1.3.0" } # transaction results
    http    = { source = "hashicorp/http", version = "3.6.3" }
    restapi = { source = "Mastercard/restapi", version = "3.0.0" }
  }
}
