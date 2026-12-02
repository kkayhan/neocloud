# ---- Nokia core-v1: reads transaction results (logs in to EDA's Keycloak itself, password grant as var.eda_username) --
# GOTCHA core-v1 1.3.0 names its login settings eda_username / eda_password / kc_username / kc_password (the app
# providers call them username / password / keycloak_admin_*; terraform providers schema, 2026-11-12)
provider "core-v1" {
  base_url        = var.eda_url
  tls_skip_verify = true # lab: EDA's self-signed certificate
  rest_timeout    = "300s"
  eda_username    = var.eda_username
  eda_password    = var.eda_password
  kc_username     = var.keycloak_admin_username
  kc_password     = var.keycloak_admin_password
}

# ---- EDA REST API directly (the transactions): bearer token from auth.tf -------------------------------------------
provider "restapi" {
  uri                  = var.eda_url
  insecure             = true
  write_returns_object = true
  headers = {
    Authorization = "Bearer ${local.eda_token}"
    Content-Type  = "application/json"
  }
}
