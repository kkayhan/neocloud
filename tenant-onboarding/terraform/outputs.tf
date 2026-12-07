# ---- what Terraform manages now: per tenant its VPC and its GPUs (port found by LLDP, frontend + backend address) ----
output "tenants" {
  description = "Terraform's tenants (1-5): VLAN, subnet, own storage, reaches shared services, GPUs."
  value = {
    for t, v in var.tenants : "tenant${t}" => {
      vlan            = 100 + tonumber(t)
      subnet          = "${t}.${t}.${t}.0/24"
      storage         = "${t}.${t}.${t}.250" # storage-1, netns tenant<N>, on the tenant VLAN (per-tenant storage 2026-12-07)
      shared_services = v.shared_services
      gpus = { for g in v.gpus : tostring(g) => {
        port     = lookup(local.port, tostring(g), "?")
        frontend = "${t}.${t}.${t}.${g}" # backend /64: EDA allocates it per rail port (neocloud-ssh --gpus shows it)
      } }
    }
  }
}
output "next_step" {
  value = "GPU VMs and the tenant's storage leg pick up their addresses via: python3 ../../traffic.py start (or once: bash ../../hosts.sh gpu-server-<S> storage-1)"
}
