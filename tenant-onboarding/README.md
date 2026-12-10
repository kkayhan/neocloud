# GPU tenancy: book GPUs for tenants from a file

A GPU cloud sells single GPUs to tenants. In this lab that is one step for the network: put the tenant's name on the
switch port of each GPU. EDA does the rest. This folder shows how an orchestrator does it: from a file that says which
GPU belongs to which tenant, with Terraform or with a short Python script that talks to EDA's REST API.

After a deploy there is no tenant: all 16 GPUs are free and only the shared services (shared-service) exist.

## How it works

**GPU numbers.** Each of the 4 GPU servers has 4 GPUs. GPU `SG` is GPU `G` of GPU Server `S`: 11-14 on server 1,
21-24 on server 2, 31-34 on server 3, 41-44 on server 4. GPU `G` has its own network card, cabled to rail leaf `G`,
port `ethernet-1/S`.

**Which port is which GPU.** The tools read it from the network itself: every GPU announces itself over LLDP
(system name `gpu-server-S`, port `ethG`), and the switch port that hears it is that GPU's port. EDA's own labels on
the port must say the same; if they don't (a crossed cable, a wrong topology), the tools refuse the whole change and
print both views.

**A tenant.** Tenant `N` (1 to 10) gets:

| | tenant N | example: tenant 3 |
|---|---|---|
| GPU backend | its own VRF on the rail leaves, created by EDA as soon as a GPU carries label `backend=tenantN` (the AI Backend has tenants 1-10 built in) | VRF `tenant3` |
| frontend VLAN | 100 + N | 103 |
| frontend subnet | `N.N.N.0/24`, gateway `N.N.N.1` | `3.3.3.0/24` |
| GPU address | `N.N.N.<GPU number>` | GPU 23 = `3.3.3.23` |
| storage | its own storage `N.N.N.250` on its own VLAN (storage-1, one network namespace per tenant), no route leaking, islands included | `3.3.3.250` |
| shared services | shared-service `192.168.20.0/24` by route leaking, unless the tenant is an island (`shared_services: false`) | |

Tenants never reach each other. The shared-services side is configured once, for all ten tenants, so adding or
removing a tenant never edits a shared object.

**Who manages which tenant.** Terraform owns tenants 1-5, the Python script tenants 6-10. Each refuses the other's
tenants and GPUs, so both can run on the same lab.

## Files

| Path | What |
|---|---|
| `terraform/tenants.auto.tfvars` | Terraform's desired state: tenants 1-5 and their GPUs. |
| `terraform/` | The Terraform project. Run `bash setup.sh` in it once after every lab deploy. |
| `python/tenants.yaml` | The Python script's desired state: tenants 6-10 and their GPUs. |
| `python/tenants.py` | The Python script (EDA REST API only). |
| `templates/tenant.yaml.tftpl` | A tenant's own objects (Virtual Network, and its Prefix Set and 2 leak Policies when it reaches the shared services): the one template Terraform, the Python script and the GUI files all use. |
| `gui/tenant2.yaml` | The by-hand scene: every object for tenant2 with GPUs 31-34, ready to paste into the GUI's YAML editor. |
| `demo-reset.sh` | Back to the baseline (no tenant, every GPU free), whichever way the tenants were made. |

## Terraform (tenants 1-5)

Needs Terraform 1.9 or newer; it downloads Nokia's EDA core provider, the HTTP provider and a REST provider from the
Terraform registry.

```bash
cd tenant-onboarding/terraform
bash setup.sh
```

Edit `tenants.auto.tfvars`, for example:

```hcl
tenants = {
  1 = { gpus = [11, 12, 21, 22] }
  3 = { gpus = [31, 32, 33], shared_services = false }
}
```

Then `terraform plan` shows what will change and `terraform apply` does it. Change the file and apply again: GPUs
added or removed, a GPU moved to another tenant, a tenant turned into an island, a tenant deleted (remove its line):
Terraform changes only what differs. `terraform output tenants` lists every tenant with its VLAN, subnet and GPUs.

What EDA sees, as user **terraform**: one transaction per tenant network ("tenant3: VPC 3.3.3.0/24 VLAN 103 …") and
one per GPU ("Book GPU 31 for tenant3"). Removing is an explicit delete or release transaction.

## Python script (tenants 6-10)

```bash
cd tenant-onboarding/python
python3 tenants.py show        # every GPU: switch port (LLDP), labels agree, tenant, addresses
```

Edit `tenants.yaml`, for example:

```yaml
tenants:
  6: { gpus: [41, 42] }
  7: { gpus: [43], shared_services: false }
```

Then `python3 tenants.py apply` prints every CR it is about to push to EDA's REST API, exactly as it goes into the
request (deletes of objects that do not exist are sent but only counted), and after a yes commits them as **one** EDA transaction, all or nothing, as user **orchestrator**. Answer no
to just look at the CRs. The script works out no difference with what exists: it pushes every tenant in the file as a
create-or-update (`replace`), a delete for every tenant 6-10 that is not in the file, and the `backend=tenantN` label
of every listed GPU; EDA works out what really changes (identical objects change no switch, deleting a missing object
does nothing). The script reads only which switch port is which GPU (LLDP), who holds a GPU now (Terraform's GPUs are
refused), and which GPUs to release. Run it again and the transaction changes 0 switches.

## By hand in the GUI (tenant2)

Create (paste each object from `gui/tenant2.yaml` into the form's YAML view):

1. Routing Policies → Prefix Sets → `tenant2-subnet`.
2. Routing Policies → Policies → `leak-tenant2-export` and `leak-tenant2-import`.
3. Virtual Networks → Virtual Networks → `tenant2`: router, bridge domain, anycast gateway 2.2.2.1, VLAN 102 on the
   GPU servers' trunks and on storage-1's trunk (tenant2's storage 2.2.2.250 comes with it).
4. Topology → Interfaces → `be-rail-1-ethernet-1-3` … `be-rail-4-ethernet-1-3`: add label `backend=tenant2`.
   This books GPUs 31-34. Nothing else needs editing: the AI Backend and the shared services already know tenant2.

Commit everything in one go from the Basket, or object by object. To undo: Transactions → Revert. tenant2 is in
Terraform's range, so don't list it in `tenants.auto.tfvars` while the hand-made one exists.

## The GPU servers

The tools only talk to EDA, like a real orchestrator talks to the network. The GPU VMs in the lab pick up their
addresses when the demo follower runs (`python3 traffic.py start` from the repository root, once before the demo):
it watches the GPU labels and tenant networks, configures each GPU VM and each tenant's storage within seconds, and
runs the demo traffic for the provisioned tenants. Without it, run `bash hosts.sh gpu-server-<S> storage-1` after a
change.

## Safety checks

| Check | Terraform | Python |
|---|---|---|
| GPU number, tenant range, a GPU listed twice | refused at plan (variable validation) | refused before anything is sent |
| LLDP and EDA's port labels disagree, or no LLDP neighbour | whole plan refused, both views printed | whole change refused, both views printed |
| GPU booked by the other tool's tenants | plan refused | change refused |
| the change itself | EDA validates each transaction | EDA dry run first, then one transaction |

## Reset

```bash
bash tenant-onboarding/demo-reset.sh
```

Removes every tenant (Terraform's, the script's, a hand-made one), releases every GPU and parks the GPU VMs. The two
desired-state files are left as they are: empty them too for a clean start, or the next apply builds the tenants again.
