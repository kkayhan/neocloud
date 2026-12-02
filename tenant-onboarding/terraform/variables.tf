# ---- the desired state: tenants.auto.tfvars (Terraform loads it by itself) ----------------------------------------
# tenants = { <tenant id 1-5> = { gpus = [<GPU numbers>], shared_services = true|false } }
#   GPU number SG = GPU G of GPU Server S (11..14, 21..24, 31..34, 41..44); the switch port is found by LLDP.
#   tenant N = VLAN 100+N, subnet N.N.N.0/24 (gateway N.N.N.1, GPU SG = N.N.N.SG); shared_services false = island.
#   A tenant in the file = its VPC exists (also with gpus = []); a tenant removed from the file = its VPC deleted and its
#   GPUs released.
variable "tenants" {
  description = "Terraform's tenants (1-5): GPU numbers + whether the tenant reaches the shared services."
  type = map(object({
    gpus            = list(number)
    shared_services = optional(bool, true)
  }))
  default = {}
  validation {
    condition     = alltrue([for k in keys(var.tenants) : contains(["1", "2", "3", "4", "5"], k)])
    error_message = "Terraform manages tenants 1-5 only; tenants 6-10 belong to the python tool (../python/tenants.yaml)."
  }
  validation {
    condition = alltrue([for g in flatten([for t in values(var.tenants) : t.gpus]) :
    floor(g / 10) >= 1 && floor(g / 10) <= 4 && g % 10 >= 1 && g % 10 <= 4 && floor(g) == g])
    error_message = "GPU numbers are 11-14, 21-24, 31-34, 41-44 (server digit + GPU digit)."
  }
  validation {
    condition     = length(flatten([for t in values(var.tenants) : t.gpus])) == length(distinct(flatten([for t in values(var.tenants) : t.gpus])))
    error_message = "A GPU is listed twice (in one tenant or in two)."
  }
}

# ---- where EDA is and who Terraform is -----------------------------------------------------------------------------
variable "eda_url" {
  description = "EDA URL; setup.sh writes it into terraform.tfvars from the connection deploy.sh saved."
  type        = string
  default     = ""
  validation {
    condition     = can(regex("^https?://", var.eda_url))
    error_message = "eda_url is empty: run bash setup.sh first (after ./deploy.sh), or pass -var eda_url=https://<EDA address>."
  }
}
variable "eda_username" {
  description = "EDA user Terraform works as (its changes show under this name in Transactions). User terraform = group system-administrator, created by deploy.sh phase users (owner Q2 A, 2026-11-12)."
  type        = string
  default     = "terraform"
}
variable "eda_password" {
  type      = string
  default   = "terraform"
  sensitive = true
}
variable "keycloak_admin_username" {
  description = "Keycloak master admin: used once per run to read the eda client secret (same as Nokia's providers do)."
  type        = string
  default     = "admin"
}
variable "keycloak_admin_password" {
  type      = string
  default   = "admin"
  sensitive = true
}
