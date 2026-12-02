# neocloud — Terraform's GPU tenancy (tenants 1-5). Edit, then: terraform plan · terraform apply
# One line per tenant: its GPU numbers (SG = GPU G of GPU Server S: 11-14, 21-24, 31-34, 41-44) and, optionally,
# shared_services = false for an island tenant (no route to storage / shared-service). Tenant N gets VLAN 100+N and
# subnet N.N.N.0/24; GPU SG gets N.N.N.SG. Remove a tenant's line to delete its network and release its GPUs.
# Tenants 6-10 are the python tool's (../python/tenants.yaml). Empty = the baseline (every GPU free).
tenants = {
  # 1 = { gpus = [11, 12, 13, 14] }
  # 2 = { gpus = [21, 22], shared_services = false }
}
