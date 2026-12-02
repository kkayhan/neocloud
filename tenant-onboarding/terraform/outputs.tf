# ---- what Terraform manages now: per tenant its VPC and its GPUs (port found by LLDP, frontend + backend address) ----
output "tenants" {
  description = "Terraform's tenants (1-5): VLAN, subnet, reaches shared services, GPUs."
  value = {
    for t, v in var.tenants : "tenant${t}" => {
      vlan            = 100 + tonumber(t)
      subnet          = "${t}.${t}.${t}.0/24"
      shared_services = v.shared_services
      gpus = { for g in v.gpus : tostring(g) => {
        port     = lookup(local.port, tostring(g), "?")
        frontend = "${t}.${t}.${t}.${g}" # backend /64: EDA allocates it per rail port (neocloud-ssh --gpus shows it)
      } }
    }
  }
}
output "next_step" {
  value = "GPU VMs pick up their addresses via: bash ../../hosts.sh --follow (or bash ../../hosts.sh gpu-server-<S>)"
}
