# ---- apply: EDA transactions, one per tenant network + one per GPU booking --------------------------------------
# Each change is a REST transaction with an EXPLICIT undo transaction (destroy_data), never an EDA revert. WHY: EDA
# bundles transactions posted at the same moment (for_each posts in parallel) and a bundled transaction cannot be
# reverted on its own ("CannotRevertBundledTransaction", measured 2026-11-12, eda-terraform skill).
#   tenant network  create = replace items of the tenant's own objects (../templates/tenant.yaml.tftpl, the template the
#                   python tool + the GUI files use) · destroy = delete items of every object a tenant can own (delete of
#                   an absent object = no-op, measured 2026-12-01 txn 2904) · shared_services flipped = replaced
#   GPU booking     create = JSON patch add label backend=tenantN on the GPU's port (found by LLDP, discovery.tf)
#                   destroy = add + remove the label (succeeds even if someone removed it already) · moved to another
#                   tenant or re-cabled = replaced (release, then book)
# Shared objects are never touched: Backend groups tenant1..10 + the shared-services leak side are in the baseline.
locals {
  objs = {
    for t, v in var.tenants : t => [
      for d in split("\n---\n", templatefile("${path.module}/../templates/tenant.yaml.tftpl", {
        tenant = "tenant${t}", subnet = "${t}.${t}.${t}.0/24", prefix_len = "24", gateway = "${t}.${t}.${t}.1/24",
        vlan   = 100 + tonumber(t), leak = v.shared_services
      })) : yamldecode(d) if trimspace(replace(d, "/(?m)^#.*$/", "")) != ""
    ]
  }
  owned = [ # every object a tenant can own (island = the VN only)
    { group = "services.eda.nokia.com", version = "v2", kind = "VirtualNetwork", name = "tenant%s" },
    { group = "routingpolicies.eda.nokia.com", version = "v1", kind = "Policy", name = "leak-tenant%s-export" },
    { group = "routingpolicies.eda.nokia.com", version = "v1", kind = "Policy", name = "leak-tenant%s-import" },
    { group = "routingpolicies.eda.nokia.com", version = "v1", kind = "PrefixSet", name = "tenant%s-subnet" },
  ]
  iface = { group = "interfaces.eda.nokia.com", version = "v1", kind = "Interface" }
}

# a tenant's network is replaced (delete, then create) when its objects change, e.g. shared_services flipped
resource "terraform_data" "tenant_shape" {
  for_each = var.tenants
  input    = sha256(jsonencode(local.objs[each.key]))
}

# the delete transaction only STARTS the removal ⇒ this companion (replaced and destroyed with the tenant) waits in its
# destroy step until EDA has removed the objects, so a re-create right after cannot collide with them
resource "terraform_data" "tenant_removed" {
  for_each = var.tenants
  input    = { script = abspath("${path.module}/wait-reverted.sh"), tenant = "tenant${each.key}" }
  lifecycle { replace_triggered_by = [terraform_data.tenant_shape[each.key]] }
  provisioner "local-exec" {
    when    = destroy
    command = "bash ${self.input.script} network ${self.input.tenant}"
  }
}

resource "restapi_object" "tenant" {
  for_each                  = var.tenants
  path                      = "/core/transaction/v2"
  id_attribute              = "id"
  read_path                 = "/core/transaction/v2/result/summary/{id}"
  ignore_all_server_changes = true
  data = jsonencode({
    description = "tenant${each.key}: VPC ${each.key}.${each.key}.${each.key}.0/24 VLAN ${100 + tonumber(each.key)}${each.value.shared_services ? " + shared services" : " (island)"} (Terraform)"
    dryRun      = false # the v2 API requires the field (400 DryRunMissing without it)
    resultType  = "normal"
    crs         = [for o in local.objs[each.key] : { type = { replace = { value = o } } }]
  })
  destroy_method = "POST"
  destroy_path   = "/core/transaction/v2"
  destroy_data = jsonencode({
    description = "tenant${each.key}: remove VPC (Terraform)"
    dryRun      = false
    resultType  = "normal"
    crs = [for o in local.owned : { type = { delete = {
      gvk = { group = o.group, version = o.version, kind = o.kind }, name = format(o.name, each.key), namespace = "neocloud"
    } } }]
  })
  depends_on = [terraform_data.checks, terraform_data.tenant_removed]
  lifecycle { replace_triggered_by = [terraform_data.tenant_shape[each.key]] }
}

data "core-v1_transaction_summary_result" "tenant" {
  for_each          = restapi_object.tenant
  transaction_id    = tonumber(each.value.id)
  wait_for_complete = true
  lifecycle {
    postcondition {
      condition     = self.success == true
      error_message = "EDA transaction ${self.id} (tenant network) did not succeed (state ${self.state})."
    }
  }
}

# GPU => "tenant@port": a change (tenant move, re-cabled port) replaces the booking
resource "terraform_data" "gpu_owner" {
  for_each = local.port
  input    = "tenant${local.want[each.key]}@${each.value}"
}

resource "restapi_object" "gpu" {
  for_each                  = local.port
  path                      = "/core/transaction/v2"
  id_attribute              = "id"
  read_path                 = "/core/transaction/v2/result/summary/{id}"
  ignore_all_server_changes = true
  data = jsonencode({
    description = "Book GPU ${each.key} for tenant${local.want[each.key]} (Terraform)"
    dryRun      = false
    resultType  = "normal"
    crs = [{ type = { patch = {
      target   = { gvk = local.iface, name = each.value, namespace = "neocloud" }
      patchOps = [{ op = "add", path = "/metadata/labels/backend", value = "tenant${local.want[each.key]}" }]
    } } }]
  })
  destroy_method = "POST"
  destroy_path   = "/core/transaction/v2"
  destroy_data = jsonencode({
    description = "Release GPU ${each.key} from tenant${local.want[each.key]} (Terraform)"
    dryRun      = false
    resultType  = "normal"
    crs = [{ type = { patch = {
      target = { gvk = local.iface, name = each.value, namespace = "neocloud" }
      patchOps = [{ op = "add", path = "/metadata/labels/backend", value = "released" },
      { op = "remove", path = "/metadata/labels/backend" }]
    } } }]
  })
  depends_on = [terraform_data.checks]
  lifecycle { replace_triggered_by = [terraform_data.gpu_owner[each.key]] }
}

data "core-v1_transaction_summary_result" "gpu" {
  for_each          = restapi_object.gpu
  transaction_id    = tonumber(each.value.id)
  wait_for_complete = true
  lifecycle {
    postcondition {
      condition     = self.success == true
      error_message = "EDA transaction ${self.id} (GPU booking) did not succeed (state ${self.state})."
    }
  }
}
