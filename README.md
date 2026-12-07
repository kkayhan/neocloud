# NeoCloud: a GPU cloud datacenter on Nokia EDA

A complete demo lab for [Nokia EDA](https://docs.eda.dev) that shows how EDA runs the network of a GPU cloud
provider ("neocloud") on day 2 and after: onboarding a new tenant with its GPUs and network, keeping tenants apart,
giving each tenant its own storage and shared services, monitoring, cabling checks and a hitless software upgrade
of the whole fabric.

One script builds everything in an EDA namespace called `neocloud`: 12 simulated Nokia switches, a frontend fabric, a
GPU backend, four GPU servers with four GPUs each, a storage server, a shared-service server, live dashboards and the
demo tools. It all runs inside EDA's own network simulator, so you need an EDA, not hardware, and no licence.

## The lab at a glance

![The NeoCloud Grafana map with the demo traffic running](docs/neocloud-grafana.png)

*The live Grafana map that the deploy builds, with the demo traffic running: every cable is coloured by its current
rate in each direction (grey idle, green traffic, yellow, orange and red for higher rates), and every GPU tile shows
the tenant that has booked it (T1 = tenant1 … T10 = tenant10, grey = free), in the same colour per tenant as the
EDA dashboard; the key at the lower left counts the GPUs per tenant.*

| Part | Switches | Built by one EDA object |
|---|---|---|
| Frontend | 2 spines, 4 leaves | Fabric `frontend` (eBGP underlay, EVPN overlay) |
| GPU backend | 4 rail leaves (GPU *n* of every server sits on rail *n*), 2 east-west spines | AI Fabrics Backend `gpu-backend` |

All 12 switches are 7220 IXR-H5-64O-512 running SR Linux 26.7.1. The hosts are small Linux containers:

| Host | What it is | Address |
|---|---|---|
| GPU Server 1-4 | 4 GPUs each. Every GPU is its own little VM with a dedicated NIC to its rail leaf (backend) and a leg in its tenant's network (frontend, over the server's bond to fe-leaf-3 and fe-leaf-4). | per GPU, from its tenant |
| storage-1 | the storage server, multi-tenant: it joins every tenant's own network on that tenant's VLAN and answers in a separate network namespace per tenant (a virtual storage server per tenant), so tenants reach it without any routing between networks (on fe-leaf-1 and fe-leaf-2) | *N.N.N*.250 in tenant *N* |
| shared-service | a common server every tenant may use, reached by route leaking: DNS, a package repository, or shared storage reached by routing (on fe-leaf-1 and fe-leaf-2) | 192.168.20.10 |

Every server is dual-homed to a leaf pair (EVPN multihoming, all-active), except the GPU NICs: one GPU, one rail.

**Tenants.** After a deploy there is no tenant: all 16 GPUs are free. Tenants 1 to 10 are created on demand, from a
file, by Terraform or by a Python script. GPUs are numbered by server and slot: GPU 23 is GPU 3 of GPU Server 2.
Tenant *N* gets VLAN 100+*N* and the subnet *N.N.N*.0/24, and each of its GPUs the address *N.N.N*.<GPU number>, so
GPU 23 of tenant 3 is 3.3.3.23.

Who reaches whom:

| From → to | its own GPUs | its own storage | another tenant (GPUs or storage) | shared-service |
|---|---|---|---|---|
| a tenant | yes | yes (islands too) | no | yes (no, for a tenant set up as an island) |
| shared-service | yes (unless island) | no | | |

The two columns on the right are the two ways a GPU cloud connects tenants to common resources: storage joins each
tenant's own network (one VLAN per tenant, no routing between networks), the shared service is reached by route
leaking.

## What it demonstrates

1. **A whole datacenter from a handful of intents.** One Fabric object builds the frontend underlay and overlay, one
   AI Fabrics Backend builds the complete GPU backend (addresses, BGP, EVPN, one VRF per tenant, lossless RoCE QoS),
   and one Virtual Network per tenant, plus one for the shared services, carries every service. EDA turns them into
   the configuration of 12 switches.
2. **Provisioning GPUs to tenants from a file (the main story).** You write which GPU numbers belong to which tenant;
   a tool makes EDA match the file: it creates the tenant's network, books its GPUs, and moves, releases or deletes
   what you change or remove. Two tools show it: Terraform (`tenants.auto.tfvars`, tenants 1-5) and a Python script
   that talks only to EDA's REST API (`tenants.yaml`, tenants 6-10, one all-or-nothing transaction after an EDA dry
   run). Both find each GPU's switch port by LLDP and refuse the change if the cabling and EDA's labels disagree. A
   tenant can also be built by hand in the EDA GUI. See [`tenant-onboarding/README.md`](tenant-onboarding/README.md).
3. **GPUs booked one by one.** A tenant books single GPUs, not whole servers. The tenant of a GPU is one label on its
   switch port (`backend=tenant1` up to `backend=tenant10`); without the label the GPU is free and its port is parked.
   The GPU backend has the tenants `tenant1` to `tenant10` built in, so a booking is that one label: EDA builds the
   tenant's backend network on that rail leaf in the same transaction, and the GPU has its addresses within seconds.
4. **Tenant isolation, with storage and shared services.** Each tenant is its own VRF; tenants never see each
   other's routes, not even two GPUs of different tenants in the same server. Storage joins every tenant's network on
   the tenant's own VLAN, in a separate namespace per tenant, so a tenant reaches its own storage but never another
   tenant's, although it is the same box. The shared service is reachable from every tenant through route leaking,
   which is not transitive, so tenants still cannot reach each other through it.
5. **Monitoring and alerting.** A traffic threshold on every switch port raises EDA alarms; EDA's notifiers app sends
   every alarm to a small webhook receiver in the lab, standing in for Slack, Teams or a ticketing tool. Shut a port
   and the receiver gets the root cause and every consequence, then a clear for each.
6. **Cabling checks.** EDA compares every LLDP neighbour with the topology. `./miswire.sh on` makes a server
   announce the wrong name, as if it were plugged into the wrong ports, and EDA raises an alarm that says exactly which
   cable is wrong. On-demand check workflows list every interface and BGP session.
7. **Upgrading the whole fabric in two halves.** One Deploy Image Pipeline moves all 12 switches between SR Linux
   26.7.1 and 26.7.2, one switch of every redundant pair at a time, with checks before and after each half. The
   frontend and storage traffic loses about a second at most; a GPU's rail goes dark only while its own rail leaf is
   upgraded.
8. **Live views.** A Grafana map of the whole lab (the picture above) with live traffic on every cable and every GPU
   coloured by its tenant, and an EDA GUI dashboard, **NeoCloud Operations** (GPU capacity per tenant, tenant networks,
   backend health, isolation proof, alarms), plus **NeoCloud Lookup** (type an IP or MAC and see every switch, VRF, ARP
   and MAC table that knows it; BGP sessions), with their own short navigation menu **NeoCloud**.

## What you need

**The EDA**

- Nokia EDA **26.8** in simulation mode (built and tested on 26.8.2). A Try EDA installation on Kind works.
- Room for the lab: its 19 simulator pods plus Prometheus, Grafana and the alert receiver request about 8 CPU and
  20 GiB of memory, on top of EDA itself.
- Internet access from the cluster: it pulls `ghcr.io/nokia/srlinux` (26.7.1, and 26.7.2 for the upgrade),
  `ghcr.io/srl-labs/network-multitool`, Prometheus, Grafana and a Grafana plugin from grafana.com.
- No SR Linux licence: every switch is a 7220 IXR model, which EDA's simulator runs without one.

**Logins**

- The EDA URL or IP address, and an EDA admin user and password. If your EDA still asks for a new admin password at the
  first login, log in to the EDA GUI once before running the script.
- Keycloak (EDA's login server) must still have its install default `admin` / `admin`; the script needs it to read the
  secret of EDA's login client.
- A **kubeconfig** for the Kubernetes cluster EDA runs on, with cluster-admin rights. The script uses `kubectl` for
  what EDA's API cannot do: the network inside the simulated hosts, and the Grafana dashboard.

**Your machine** (Linux; run it where `kubectl` reaches the cluster, e.g. the Kind host)

- bash 4 or newer, `kubectl`, python3 3.9 or newer with PyYAML (`apt install python3-yaml` or `pip install pyyaml`).
- `jq` and `sshpass` for the node access tool `neocloud-ssh`.
- For the Terraform part only: Terraform 1.9 or newer and `curl`.

## Deploy

```bash
git clone https://github.com/kkayhan/neocloud.git
cd neocloud
./deploy.sh
```

The script asks for the following. Enter takes the default shown in brackets.

1. The EDA URL or IP address, the one you open in a browser, e.g. `10.1.2.3` or `https://eda.example.com:9443`.
2. The EDA admin user and password. The password is hidden; Enter takes `admin`.
3. The kubeconfig file of EDA's Kubernetes cluster, and the context to use if the file holds several.

Then it runs a preflight and shows what it found:

- the EDA version on the Kubernetes side, and an API login as the admin;
- whether the kubeconfig and the URL point at the same EDA;
- the apps, the NodeProfile and the cluster capacity.

It changes nothing until you answer `yes`. A build from scratch takes about 10 minutes on a Kind cluster and
ends with a full check of the lab (`verify.sh`) that reports `ALL PASS`. Then open:

- the EDA GUI, namespace `neocloud`; in the menu drop-down at the top of the left menu, pick the panel **NeoCloud**;
- the live map: `<EDA URL>/core/httpproxy/v1/neocloud-grafana/d/neocloud-topology/` (no login).

The answers, but never the password, are saved in `.state/`. Later runs offer them as defaults, and every demo tool
below uses them to reach the same EDA. Each run writes a log to `.state/deploy-<time>.log`.

Running `./deploy.sh` again on a deployed lab updates it in place. Single phases, for example after a change or a
simulator pod restart:

```bash
./deploy.sh --phase hosts      # network config inside the simulated hosts (lost when their pods restart)
./deploy.sh --phase grafana    # the Grafana map
./deploy.sh --phase verify     # the full check
```

Phases: `ns users topology fabrics backend vpcs hosts grafana dashboard monitoring upgrade verify`.
`all` (the default) runs them in that order; `topology` deletes and rebuilds the switches.

## Remove

```bash
./destroy.sh
```

This deletes the lab and everything the deploy created for it, except the Prometheus Exporter and Notifiers apps and
the SR Linux 26.7.2 image, which others may use. It takes a minute or two. It may show a few FAILED transactions in the
EDA GUI while the switches go away; that is harmless.

## Running the demo

Every tool uses the connection saved by `./deploy.sh`; run them from the repository folder.

| Command | What it does |
|---|---|
| `./verify.sh` | The full check, any time: fabric, backend and virtual networks up, every link and BGP session, a ping matrix of the frontend and of the GPU backend against the expected isolation, the leaked routes in the route tables, an alert test and EDA's own check workflows. Its expectations follow the live tenants and GPU bookings, so it passes in every state of the demo. |
| `./neocloud-ssh -l` | Every node with its role. `./neocloud-ssh fe-leaf-3` opens the SR Linux CLI (admin / NokiaSrl1!), `./neocloud-ssh storage-1` a host shell, `./neocloud-ssh gpu-server-3/gpu1` the shell of GPU 1 of GPU Server 3, `./neocloud-ssh storage-1/tenant1` tenant 1's storage. `-c 'CMD' NODE` runs one command; `--all-switch`, `--fabric frontend`, `--role spine` run it on a group; `--gpus` lists all 16 GPUs with tenant and addresses. |
| `python3 traffic.py start` | The one script to run before a demo: it makes the lab ready for tenant provisioning. In the background it configures every server once, then keeps the servers in line with EDA (whenever a GPU is booked, moved or released, by Terraform, the Python script, the GUI or kubectl, that GPU's VM gets or loses its addresses; every new tenant gets its own storage instance on storage-1; a server whose pod restarted is set up again) and runs the dashboard traffic, only for provisioned tenants (none = silent fabric): GPU to GPU both ways on the backend and the frontend, every GPU of a tenant to its own storage, and every GPU of a tenant that reaches the shared services to the shared-service server. It shows READY, then its live log (Ctrl-C leaves the view; it keeps running). `status`, `log`, `stop`; `--no-traffic` follows the servers without traffic. The traffic exceeds the port alarm limits on purpose, so traffic alarms appear while it runs. |
| `.state/kubectl -n neocloud logs -f deploy/alert-sink` | The alert receiver: one line per notification EDA sends, with a link into the EDA GUI. |
| `./miswire.sh on` / `off` | The cabling mistake: storage-1 announces itself as shared-service. An LLDP alarm follows within about half a minute, and clears about half a minute after `off`. |
| `bash upgrade/run.sh 26.7.2` / `26.7.1` | Upgrades or downgrades all 12 switches (about 15 minutes each way) and prints the traffic report. `python3 upgrade/traffic.py watch` shows the flows live. |
| `cd tenant-onboarding/terraform && bash setup.sh` | Once after every deploy; then edit `tenants.auto.tfvars` (tenants 1-5) and run `terraform plan` / `terraform apply`. |
| `python3 tenant-onboarding/python/tenants.py show` | Every GPU with its switch port (from LLDP), tenant and addresses. Edit `tenant-onboarding/python/tenants.yaml` (tenants 6-10), then `tenants.py plan` / `tenants.py apply`. |
| `bash tenant-onboarding/demo-reset.sh` | Back to the starting point: no tenant, every GPU free, however the tenants were made. |

### Suggested walk-through

1. **The intents.** In the EDA GUI, NeoCloud panel → Fabrics: `frontend`; AI Backends: `gpu-backend` (it derives its
   own two fabrics, one for the rail leaves and one for the east-west spines). Open one and show the YAML: that is the
   whole input for its switches. Topologies → Physical, grouping **NeoCloud tiers**, shows the lab in tiers.
2. **Book GPUs with Terraform.** Start `python3 traffic.py start` in a second terminal. In
   `tenant-onboarding/terraform/tenants.auto.tfvars` give tenant 1 four GPUs and tenant 3 three
   (`1 = { gpus = [11, 12, 21, 22] }`, `3 = { gpus = [31, 32, 33] }`), then `terraform plan` and `terraform apply`.
   Show the transactions EDA got (user terraform), then `./neocloud-ssh -c 'ping -c2 1.1.1.250' gpu-server-1/gpu1`
   (GPU 11 reaches its storage), `./neocloud-ssh -c 'ping -c2 3.3.3.250' gpu-server-1/gpu1` (not tenant 3's storage,
   on the same box) and `./neocloud-ssh -c 'ping -c2 3.3.3.31' gpu-server-1/gpu1` (it cannot reach tenant 3).
   Change the file (move GPU 22 to tenant 3, add GPU 13 to tenant 1) and apply again: only those GPUs change.
3. **Book GPUs with Python.** `python3 tenant-onboarding/python/tenants.py show`, then in
   `tenant-onboarding/python/tenants.yaml` give tenant 6 GPUs 41 and 42, and make tenant 7 an island with GPU 43
   (`7: { gpus: [43], shared_services: false }`). `tenants.py plan` runs EDA's dry run of the whole file; `tenants.py apply`
   commits it as one transaction (user orchestrator). The tool sends the full desired state and EDA works out what really
   changes, so running it again changes 0 switches.
4. **The operations dashboard.** NeoCloud → NeoCloud Operations: GPUs per tenant and free, every switch in sync, the
   isolation table proving that each tenant VRF holds only its own subnet plus the shared services (an island: only
   its own). The traffic of `traffic.py` (started in step 2) lights up the traffic tiles and the Grafana map. Then
   NeoCloud → NeoCloud Lookup: filter icon → IP `1.1.1.11` (GPU 11 of tenant 1) shows the leaf the GPU sits behind and
   every VRF that holds its route; copy its MAC from the result into the MAC box to see the port it was learned on.
5. **A tenant by hand.** Follow the click list in [`tenant-onboarding/README.md`](tenant-onboarding/README.md) for
   tenant2 (first empty `tenants.auto.tfvars` or run `bash tenant-onboarding/demo-reset.sh`, since tenant2 is in
   Terraform's range): four new objects and four GPU labels. Then Transactions → Revert takes it away again.
6. **Safety.** Ask Terraform for GPU 41 (tenant 6 owns it) or the script for tenant 2: both refuse before anything
   reaches EDA. `bash tenant-onboarding/demo-reset.sh` ends the act: no tenant, every GPU free.
7. **Alarms.** Watch the alert receiver, then shut a port: `./neocloud-ssh -c 'ip link set eth1 down' storage-1`, and
   `up` again 30 seconds later. Then `./miswire.sh on` for the cabling alarm.
8. **The fabric upgrade.** In the GUI: Workflows → Deploy Image Pipeline → Create, Node Profile `srlinux-ghcr-26.7.2`,
   tranche `tranche-a` with selector `upgrade-group=a`, then `tranche-b` with `upgrade-group=b`, no canary, and a new
   name for every run. Or run `bash upgrade/run.sh 26.7.2`, which also measures the traffic. Go back with `26.7.1`.
