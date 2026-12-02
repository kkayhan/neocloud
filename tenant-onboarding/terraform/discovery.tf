# ---- discovery: which switch port is GPU <number>? Read from the network itself (LLDP), checked against EDA ---------
# Owner 2026-12-01 Q6 A + R2-Q6 A (strict, same rule as aifabric 2026-11-18): a GPU's port = the rail-leaf port whose
# LLDP neighbour announces it (system name gpu-server-S, port ethG ⇒ GPU SG). EDA's labels on that port (host, rail)
# must name the same GPU, and exactly one port may claim it; otherwise the WHOLE plan is refused (both views printed),
# so nothing is ever booked on top of a miscabling.
# Read with EDA's REST API (EQL query + Interface list) through the http provider: Nokia's core-v1 EQL data source
# returns empty rows (eda-terraform skill) and no Nokia provider exposes LLDP neighbours as a list.
locals {
  range    = ["1", "2", "3", "4", "5"] # Terraform's tenants (owner R3-Q3 B); 6-10 = the python tool
  auth_hdr = { Authorization = "Bearer ${local.eda_token}" }
  lldp_q = join(" ", [".namespace.node.srl.system.lldp.interface.neighbor fields [system-name, port-id]",
  "where (.namespace.node.name ~ \"^rail-leaf-\" and .namespace.node.srl.system.lldp.interface.name ~ \"^ethernet-1/[0-9]+$\")"])
}

data "http" "lldp" {
  url             = "${var.eda_url}/core/query/v1/eql?namespaces=neocloud&query=${urlencode(local.lldp_q)}"
  insecure        = true
  request_headers = local.auth_hdr
  lifecycle {
    postcondition {
      condition     = self.status_code == 200
      error_message = "EDA LLDP query failed (HTTP ${self.status_code}): ${self.response_body}"
    }
  }
}

data "http" "gpu_ports" {
  url             = "${var.eda_url}/apps/interfaces.eda.nokia.com/v1/namespaces/neocloud/interfaces?labelSelector=${urlencode("role=gpu")}"
  insecure        = true
  request_headers = local.auth_hdr
  lifecycle {
    postcondition {
      condition     = self.status_code == 200
      error_message = "EDA Interface list failed (HTTP ${self.status_code}): ${self.response_body}"
    }
  }
}

locals {
  # LLDP view: GPU number => [ports that see it] (a list: a miscabling can make two ports claim one GPU)
  lldp = {
    for r in jsondecode(data.http.lldp.response_body).data :
    tostring(10 * tonumber(trimprefix(r["system-name"], "gpu-server-")) + tonumber(trimprefix(r["port-id"], "eth"))) =>
    "${r[".namespace.node.name"]}-${replace(r[".namespace.node.srl.system.lldp.interface.name"], "/", "-")}"...
    if can(regex("^gpu-server-[0-9]+$", r["system-name"])) && can(regex("^eth[0-9]+$", r["port-id"]))
  }
  # EDA view: port => its labels; GPU number the topology says sits on that port
  ports    = { for i in jsondecode(data.http.gpu_ports.response_body).items : i.metadata.name => coalesce(i.metadata.labels, {}) }
  labelled = { for n, l in local.ports : n => tostring(10 * tonumber(trimprefix(lookup(l, "host", "gpu-server-0"), "gpu-server-")) + tonumber(lookup(l, "rail", "0"))) }

  # the file: GPU number => tenant id
  want = merge([for t, v in var.tenants : { for g in v.gpus : tostring(g) => t }]...)
  # its port, only when LLDP and EDA agree (else the check below refuses the plan)
  port = { for g, t in local.want : g => local.lldp[g][0] if length(lookup(local.lldp, g, [])) == 1 && try(local.labelled[local.lldp[g][0]], "") == g }

  bad_lldp = [for g, t in local.want : format("GPU %s: LLDP sees it on %s; EDA labels there say GPU %s", g,
    length(lookup(local.lldp, g, [])) == 0 ? "no port (no LLDP neighbour announces it)" : join(" + ", local.lldp[g]),
  length(lookup(local.lldp, g, [])) == 0 ? "-" : join(" / ", [for p in local.lldp[g] : lookup(local.labelled, p, "?")])) if !contains(keys(local.port), g)]
  # ownership (owner R3-Q3 B): a wanted GPU already booked by a tenant outside Terraform's range = the python tool's
  owner   = { for g, p in local.port : g => lookup(local.ports[p], "backend", "") }
  foreign = [for g, o in local.owner : "GPU ${g} is booked by ${o} (python tool's range 6-10)" if o != "" && !contains([for n in local.range : "tenant${n}"], o)]
}

# whole-plan refusal before anything is sent: every resource depends on this
resource "terraform_data" "checks" {
  input = local.want
  lifecycle {
    precondition {
      condition     = length(local.bad_lldp) == 0
      error_message = "LLDP and EDA disagree, nothing changed (fix the cabling or the topology first):\n  ${join("\n  ", local.bad_lldp)}"
    }
    precondition {
      condition     = length(local.foreign) == 0
      error_message = "GPUs owned by another tool, nothing changed:\n  ${join("\n  ", local.foreign)}"
    }
  }
}
