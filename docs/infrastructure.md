# CloudPipe Infrastructure

All infrastructure lives in `terraform/`. Run all Terraform commands from within that directory — never use `-chdir=terraform`.

## Root and stack module

The root is **only** what a module may not contain: the S3 backend, the provider configurations, the variable declarations `terraform.tfvars` binds to, and the `moved` blocks recording the extraction. Everything this project manages is in `terraform/modules/stack/`, called once from `terraform/main.tf`.

| Root file | Why it cannot move into the module |
|---|---|
| `versions.tf` | A module declares no `backend`. |
| `providers.tf` | A module configures no provider. What is left here is only what a `provider` block needs before any module runs — the cluster endpoint and the ECR Public token. Every other data source moved with the resources that read it. |
| `variables.tf` | The declarations `terraform.tfvars` binds to. The module declares the same 51 names; `main.tf` passes each one through, which `tests/test_stack_module_extraction.py` checks in both directions. |
| `main.tf` | The `module "stack"` call. Aliased providers (`aws.us_east_1`, `aws.billing`) are passed explicitly — Terraform hands a module its default provider configurations automatically but never an aliased one. |
| `outputs.tf` | An output of a child module is not an output of the root, so each one is re-exported under the same name. |
| `moved_to_stack.tf` | `moved` blocks may only be written in the *calling* module. **Keep them.** They are a permanent record: deleting them makes any state that has not been migrated — another deployment's, a restored backup — plan a destroy and recreate. |
| `abcd_v7_metrics_retire.tf` | A history file, kept in the root by design; it reads one variable and nothing else. |

Why one module rather than several: Terraform can move addresses into a child module only through `moved` blocks in the caller, so a partial extraction leaves cross-referencing resources split across two modules for no safety gain. See design D4 of `openspec/changes/archive/2026-10-01-public-upstream-readiness`.

### The example root

`terraform/modules/stack/example/` is a second, minimal root that calls the same module: `main.tf`, `terraform.tfvars.example`, a README and a copy of the root's `.terraform.lock.hcl`. It is what an outside deployment starts from, and it has to live *under* `terraform/modules` because that — not `terraform/` — is what the sync publishes. It is not deployed by anything; nothing in it is production configuration.

CI runs `terraform init -backend=false -lockfile=readonly && terraform validate` in it, next to the same two steps for the real root. That is the guard against the module's interface moving without the example following it: an input that loses its default, a renamed output, a new provider alias. `tests/test_stack_example_root.py` covers what validate cannot see — a required input the example never declares is a *prompt*, not an error, until `-input=false`.

Its lock file is a byte-for-byte copy of the root's, asserted by that test. After a provider upgrade, copy the root's lock over the example's in the same commit, or CI's `-lockfile=readonly` init fails there.

### Variables that must be set

**Eleven** variables must be supplied, because a default is one deployment's value handed to everyone who does not set it — and nothing errors. A fork inheriting `domain` publishes services under a domain it does not own; one inheriting `github_oidc_allowed_subs` trusts this repository's workflows to assume its roles. Without a default, Terraform prompts, or fails under `-input=false` naming the variable.

None of the eleven has a default at all. The wizard reads them from the declarations rather than keeping a list (`src/cloudpipe_setup/schema.py`), and owns every one, so a twelfth is covered without anyone editing it. Until 2026-11-12 seven more were required only when `globus_enabled` was true; they went with the Globus host (ADR 024).

| Group | Variables | Required |
|---|---|---|
| Identity | `domain` (may be `null`, for port-forward mode — see [deployer-first-hour.md](deployer-first-hour.md#reaching-the-web-uis-without-a-domain)), `operator_emails` | Always |
| AWS | `region`, `cloudflare_account_id` | Always |
| Source control | `github_user_url`, `github_repo`, `gitops_repo_url`, `github_oidc_allowed_subs` | Always |
| Data | `globus_s3_destination_bucket` — the imaging data bucket, under a historical name | Always |
| Cloudflare Zero Trust | `cloudflare_team_domain`, `cloudflare_team_name` | Always |

`operator_emails` is who runs the deployment: the administrators of every web UI, and — with the Amazon Cognito user pool the stack creates by default — who may enroll a WARP device and reach the cluster.

All of them carry a `validation` block except `cloudflare_team_name`, which Cloudflare generates, so there is no shape to check. `tests/test_terraform_required_variables.py` keeps the facts aligned: no inherited value, a validation block, and a line in the example file for each one the root does not compute itself.

The HTTPS ingress's source, `globus_source_collection_id` and `globus_source_base_path`, is optional: an empty collection id runs `ingress-mode=presynced`, and every reader refuses the placeholder it writes. The example root's `terraform.tfvars.example` ships it as `""` rather than a UUID-shaped placeholder, because that file is published and the publish gate fails on any 8-4-4-4-12 hex string — a valid-looking placeholder is indistinguishable from a real collection identifier both to the gate and to a reader.

Everything else keeps its default on purpose. `prefect_namespace` and `vpc_cidr` are sane starting values, not claims about who is deploying.

---

## Terraform file map

Paths below are relative to `terraform/modules/stack/` unless stated otherwise.

| File / directory | Manages |
|---|---|
| `eks.tf` | EKS cluster, managed node groups, KMS keys, CloudWatch log group |
| `vpc.tf` | VPC, subnets, NAT gateway, S3 gateway endpoint, ECR and GuardDuty interface endpoints, VPC flow logs |
| `security_findings.tf` | Security finding routing (EventBridge → SNS), the assertion that the inherited GuardDuty detector exists — see [Security monitoring](#security-monitoring-guardduty-is-inherited-not-owned) |
| `addons.tf` | Pod Identity associations for EBS CSI, External DNS, CloudWatch agent |
| `karpenter.tf` | Karpenter Helm release (via module) |
| `storage.tf` | StorageClass (`ebs-sc`) |
| `argowf.tf` | Argo Workflows SSO secrets, RBAC, Prefect→Argo cross-namespace bindings |
| `argocd.tf` | ArgoCD Helm release, Dex OIDC config, bootstrap ApplicationSet |
| `prefect.tf` | Prefect module call, oauth2-proxy secret |
| `ingress_network.tf` | The ingress node pool's dedicated public subnets, their network ACL, and its node security group (ADR 021) |
| `ingress_session.tf` | The HTTPS ingress's SSM parameters: the login time and the source collection and paths |
| `finops.tf` | Kubecost + Athena CUR module |
| `metrics.tf` | Pipeline observability module (Glue database + hand-declared catalog tables, Athena workgroup, Grafana Pod Identity) |
| `metrics_bucket.tf` | The `cloudpipe-metrics` bucket (versioned) that holds all QC/cost records |
| `grafana.tf` | Grafana's Terraform-owned Secrets (Dex SSO client, local admin, image-renderer token) + OIDC ConfigMap. The release itself, its Ingress and the image renderer are GitOps (`gitops/apps/grafana/`) |
| `logging.tf` | S3 log bucket, CloudTrail |
| `dns.tf` | Route53 zone lookup, ACM certificates (us-east-1 + the deployment region) |
| `ecr.tf` | ECR private repositories (primary registry for pipeline images); the ECR Public repositories and the CI role's push grant to them, only with `publish_public_artifacts = true` |
| `image_cache.tf` | Where the workflows' images come from (`image_registry`): by default an ECR pull-through cache of the published images on ECR Public, with its repository creation template and the node roles' first-pull grant; `private` for a deployment that builds its own |
| `public_amis.tf` | AMI block-public-access, declared `block-new-sharing` in each of `public_ami_regions`, only with `publish_public_artifacts = true` |
| `s3_lifecycle.tf` | S3 lifecycle rules for data bucket |
| `kube-system-network-policy.tf` | Default-deny/allow network policies in `kube-system` |
| `locals.tf` | Derived locals — service URLs, VPC DNS resolver |
| `variables.tf` | All input variables with defaults (the root declares the same names and passes them in) |
| `data.tf` | The account/partition/AZ lookups the stack's resources read; it was the root's "common data" block |
| `example/` | A minimal root that calls this module, for an outside deployment to copy. Validated by CI, deployed by nothing — see [The example root](#the-example-root) |
| `../<name>/` | Reusable sub-modules, siblings of `stack/` (see module reference below) |
| `terraform/versions.tf` + `terraform/providers.tf` | Provider pins, AWS provider aliases, S3 backend config — in the root, see above |
| `terraform/abcd_v7_metrics_retire.tf` | Bucket policy denying writes to the data bucket's retired `metrics/*` prefix — in the root |
| `modules/bootstrap/` | Separate, published Terraform root that creates the three buckets which must exist before the stack and survive its teardown: the Terraform state bucket, the imaging data bucket, and the metrics bucket. Its own local backend — it cannot use the backend it creates — so a teardown of the stack cannot reach it. Applied once, before Phase 1; see ADR 015. |

---

## State management

Terraform state lives in the `cloudpipe-terraform-state` S3 bucket (versioned, SSE-encrypted, public access blocked), configured via the `backend "s3"` block in the root's `versions.tf` with native state locking (`use_lockfile = true`, requires Terraform >= 1.10). This bucket is itself managed by a separate, published Terraform root in `terraform/modules/bootstrap/` — deliberately kept off the main stack's backend to avoid a chicken-and-egg dependency. That root also creates the other two buckets that must outlive any one cluster: the imaging data bucket and the metrics bucket.

This replaced a local-only backend (no remote state at all) after a 2026-07 incident where the machine holding the only state file was lost, requiring a full `terraform import` recovery of the entire stack. See ADR 015 for the incident writeup, what was recovered, two pieces of pre-existing infrastructure drift it surfaced (Globus AMI pinning, Karpenter `expireAfter`), and a list of diffs that are now permanent/expected rather than bugs.

---

## VPC and networking

| Resource | Value |
|---|---|
| Primary CIDR | `10.0.0.0/16` — the only CIDR in use. `var.secondary_cidr_blocks` is declared, but `vpc.tf` never associates it, so it is empty in practice. |
| Private subnets | Three AZs (`a`/`b`/`c` in the deployment region), `/20` each — EKS nodes. Upper 3/4 of each is a `prefix` CIDR reservation for pod prefix delegation, see [pod IP address space](#pod-ip-address-space) |
| Public subnets | Three AZs, `/24` each — ALBs. The ingress node pool has public subnets of its own (`ingress_network.tf`) |
| NAT gateway | Single (cost optimisation) — private subnets route through it |
| S3 VPC Gateway endpoint | All route tables — S3 traffic stays on AWS backbone |
| Interface endpoints | `ecr.api`, `ecr.dkr` (image-pull auth path) and `guardduty-data` (GuardDuty runtime agent telemetry; required, see [Security monitoring](#security-monitoring-guardduty-is-inherited-not-owned)), in the private subnets with private DNS |
| VPC flow logs | → `cloudpipe-logging` S3 bucket under `vpc-flow-logs/`, 60s aggregation |

### Pod IP address space

Every pod gets a real VPC IP from the private subnet its node sits in, so the `/20`
per AZ (4,091 usable) is a hard ceiling on concurrency — and the binding constraint
is **fragmentation, not depletion**.

With `ENABLE_PREFIX_DELEGATION=true` the CNI allocates a **`/28` — 16 contiguous,
16-aligned addresses — at a time**. A node can therefore fail to place one more pod
while hundreds of addresses are free, because none of them form an aligned block of
16. Two things consume blocks:

1. **Per-node warm capacity.** `WARM_PREFIX_TARGET=1` alone makes each node hold one
   whole *spare* `/28` beyond current need. Measured during the 2026-08-10
   200-subject batch (GitHub #218): the `c` zone had 113 nodes running just 268 pods
   but held 204 prefixes = **3,264 addresses reserved**, a 12× overprovision, with 99
   nodes holding 2 prefixes apiece and only **one** fully-free aligned `/28` left in
   the whole `/20`. Pods stalled in `Init:0/1` for up to 93 min on `failed to assign
   an IP address` (42,843 `FailedCreatePodSandBox` events). Adding
   `MINIMUM_IP_TARGET=10` / `WARM_IP_TARGET=2` — which **override**
   `WARM_PREFIX_TARGET` — cut this to 98 prefixes / 1,568 reserved and raised free
   IPs in 2c from 698 to 2,413, verified live on the running batch.
2. **Node primary ENI addresses**, which AWS assigns singly and scatters through the
   same `/20`. These sterilised 52 further `/28` slots (~700 addresses) that no
   amount of CNI tuning can recover, and the count grows with every node added.
   Fixed outside the CNI by **`prefix`-type subnet CIDR reservations** (GitHub
   #220, `aws_ec2_subnet_cidr_reservation.pod_prefixes` in `vpc.tf`), which stop
   AWS assigning single addresses out of the reserved range. Each private `/20` is
   split into a **lower `/22` left unreserved** for single addresses (node primary
   ENIs, secondary-ENI primaries, VPC endpoint / RDS ENIs, the CNI's
   single-IP fallback) and the **remaining 3/4 reserved** for delegation — 3,072
   addresses = **192 `/28` slots per AZ**, against the 113 nodes the 300-concurrent
   batch peaked at in one AZ.

   Verified live on 2026-08-11: a fresh Karpenter node in the `c` zone took primary
   IP `10.0.32.34` (unreserved `10.0.32.0/22`) and exactly one delegated prefix,
   `10.0.45.0/28` (reserved `10.0.40.0/21`) — the two patterns no longer interleave.

   Two things to know about reservations before touching this:

   - They **decrement `AvailableIpAddressCount` immediately** (documented for
     `prefix`, unlike `explicit`), so that field now reports *free single
     addresses* — ~1,014, not ~4,070. Read `aws ec2
     get-subnet-cidr-reservations --subnet-id <id>` alongside it or pod headroom
     looks like it collapsed by 75%.
   - They are **not retroactive** and may legally span addresses already in use
     (`10.0.4.0/22` was created over an in-use endpoint ENI at `10.0.4.222`). So
     apply on a drained cluster, and note the long-lived non-node ENIs scattered
     across each `/20` keep ~3 slots per AZ blocked until they are recreated —
     ~1.6%, versus the 20% above.

   This is why a secondary VPC CIDR + CNI custom networking (the original proposal
   in #220) was **not** needed: reservations retrofit onto the existing private
   subnets, so pod IPs stay inside `10.0.0.0/16` and every `cidr_ipv4 =
   var.vpc_cidr` security-group rule and NetworkPolicy `ipBlock` in the repo keeps
   matching pod traffic. Custom networking remains the option if *total* pod
   address space — not fragmentation — ever becomes the binding constraint; the
   primary CIDR still has three unused `/18`s (`10.0.64.0/18`, `10.0.128.0/18`,
   `10.0.192.0/18`) for pod subnets, so even then no secondary CIDR is required.

AZ skew compounds it: Karpenter's `price-capacity-optimized` spot strategy has no
awareness of subnet IP headroom, and both `EC2NodeClass`es select all three private
subnets via `tags: {karpenter.sh/discovery: cloudpipe}`, so node placement follows
spot price and routinely piles ~70% of nodes into one AZ. Sizing headroom against an
even three-way split will under-provision.

### Remote access (Cloudflare WARP)

The EKS API (no public endpoint in steady state) and all five web UIs are **private**: nothing is reachable from the internet. Operators connect the Cloudflare WARP client, enrolled with an SSO login (MFA required), before using `kubectl`, `argo`, the web UIs, `pixi run prefect-deploy`, or the Kubecost scripts. See ADR 014 and plans 010/012.

- **Path:** WARP → Cloudflare Gateway → tunnel `cloudpipe-eks` → `cloudflared` (two replicas, `gitops/apps/cloudflared/`) → the three private `/20`s, which the tunnel routes.
- **Who:** one Access application, `private_services` (`terraform/modules/stack/cloudflare.tf`), covers TCP 443 and 80 on those subnets, gated by the `cluster_admins` policy. Adding a person there grants both `kubectl` reachability and the UIs; each UI still logs in separately through Dex.
- **Which traffic:** the device profile's split tunnel is in **Include** mode for `var.vpc_cidr` only; everything else stays on the local network.
- **Session:** the WARP identity lasts 24h. When it lapses, `kubectl` shows a *TLS handshake timeout* → `warp-cli debug access-reauth`.
- **Web UIs:** served by one internal ALB — see [DNS and TLS](#dns-and-tls).

### No Client VPN; break-glass is the public endpoint

WARP is the only operator path. The AWS Client VPN that ran alongside it was removed on 2026-11-06 (#359, plan 012 §6): it had logged no connections since September and cost ~$216/mo for its three subnet associations. Its VPC-wide 443 rule on the cluster security group went with it; nodes and pods reach the API server through the node and ingress security groups, which the cluster SG admits by reference.

If the tunnel or Cloudflare Access is down and `kubectl` cannot connect, reopen the public endpoint to your own address. This uses the AWS API, so it needs neither the cluster nor WARP. See [operations.md → Break-glass](operations.md#break-glass-api-access-without-warp).

---

## EKS cluster

| Attribute | Value |
|---|---|
| Name | `cloudpipe` |
| Region | `var.region` |
| Kubernetes version | `1.35` |
| Public endpoint | Disabled in steady state (enabled only during `install.sh` bootstrap) |
| Private endpoint | Always enabled |
| etcd encryption | KMS key `eks_secrets` |
| IRSA | Enabled (used by legacy resources; new resources use Pod Identity) |
| Access entry | Terraform caller IAM role → `AmazonEKSClusterAdminPolicy` |

### EKS add-ons (managed by Terraform)

| Add-on | Notes |
|---|---|
| `vpc-cni` | Prefix delegation enabled (`ENABLE_PREFIX_DELEGATION=true`), with `MINIMUM_IP_TARGET=10` / `WARM_IP_TARGET=2` — these **override** `WARM_PREFIX_TARGET`, which is retained only as a fallback. See [pod IP address space](#pod-ip-address-space) for why. Network policy enforcement is **off** on this deployment: `enableNetworkPolicy` follows `vpc_cni_network_policy_enabled` and strict mode (`NETWORK_POLICY_ENFORCING_MODE=strict`) follows `vpc_cni_strict_mode`, two separate flags (#635). The agent has never been enabled here, so every NetworkPolicy is inert; strict mode would additionally deny all traffic in the nineteen namespaces that have no policy at all. |
| `coredns` | Runs on `backend` node group; forwards to VPC DNS resolver |
| `kube-proxy` | Standard |
| `metrics-server` | Runs on `backend` node group |
| `eks-pod-identity-agent` | Installed `before_compute` so Pod Identity works from first node join |

`amazon-cloudwatch-observability` was **removed on 2026-09-08**. Container logs and Application Signals were already disabled, so ContainerInsights metrics were the addon's only remaining output — and nothing consumed them (0 CloudWatch alarms account-wide, no Grafana CloudWatch datasource, no reference to the namespace in this repo). Basic mode bills per unique metric, which is unbounded in pod count, so ephemeral Argo pods drove it to **$732 over the 2026-09-01..09-07 batch**. Cluster metrics come from Prometheus → Grafana. See the `addons` block in `terraform/modules/stack/eks.tf`.

### Managed node groups (always-on, fixed size)

These run system services and are not used for pipeline workloads.

| Node group | Instance | AMI | Size | Taint | Purpose |
|---|---|---|---|---|---|
| `backend` | `m7g.2xlarge` | Bottlerocket ARM64 | 2 nodes, pinned to the region's `a` zone | `CriticalAddonsOnly=true:NoSchedule` | Karpenter controller, CoreDNS, metrics-server, Kubecost, Prometheus, Grafana, Prefect, cloudflared, reloader |
| `argo` | `m7g.xlarge` | Bottlerocket ARM64 | 1 node | `argoproj.io/backend=true:NoSchedule` | ArgoCD, Argo server and controller, cloudflared |

The `backend` group is pinned to the `a` zone so it is always co-located with the EBS PVCs (Kubecost, Prefect) provisioned in that AZ.

There is no untainted managed node. Anything that must stay off Karpenter's spot capacity needs a toleration for one of the two taints above, or it lands on a Karpenter node and keeps that node up indefinitely. A third group, `karpenter`, ran the Karpenter controller alone on an untainted m7g.xlarge until 2026-11-06; the controller moved to `backend`, which also lets both of its replicas run (the chart's anti-affinity needs two nodes).

### Karpenter node pools (on-demand provisioning for pipeline workloads)

There are **eight** node pools (`terraform/modules/karpenter/helm-values/*-nodepool.yaml`). Six are **spot-only**. The other two, `gpu-ondemand-nodepool` and `fmriprep-bench-nodepool`, are on-demand and tainted, so only a pod that tolerates the taint lands there; no pipeline step does, so there is no on-demand fallback for the pipeline itself.

| Node pool | Instance selection | Capacity type | Pool limits | Used by |
|---|---|---|---|---|
| `cpu-light-nodepool` | category `t`; nitro | spot | 256 CPU / 1024 Gi | inventory, the staged-input check, outcome recorders, surface resample, fsqc metrics, metrics |
| `cpu-heavy-nodepool` | category `c`,`m`; sizes 2xlarge, 4xlarge; nitro | spot | 4096 CPU / 10240 Gi | BOLD→T1w registration, functional preprocessing, subregion segmentation |
| `ingress-nodepool` | category `c`,`m`; size 2xlarge; nitro; `ingress-nodeclass` (dedicated public subnets, public IPv4 for egress only); tainted `cloudpipe.io/ingress` | spot | 64 CPU | The `https-transfer` step only — the one network ingress. See [HTTPS ingress](#https-ingress) |
| `first-level-nodepool` | families `m6gd`/`m7gd`/`r6gd`/`r7gd`/`c6gd`/`c7gd` (**Graviton/ARM64**, local NVMe); sizes xlarge–4xlarge | spot | 1536 CPU / 12288 Gi | First-level (task-based) analysis; about 1,200 session pods at 1 CPU / 10 Gi |
| `gpu-nodepool` | families `g4dn`/`g5`/`g6`/`g6e`; sizes xlarge, 2xlarge, **except** `g5`/`g6`/`g6e.2xlarge`; nitro; zones `a`/`b`/`c`; weight 10 (preferred) | spot | 512 CPU / 2048 Gi | T1w→MNI registration (FireANTs), FastSurfer template-build + long-segmentation |
| `gpu-dense-nodepool` | types `g5.2xlarge`/`g6.2xlarge`/`g6e.2xlarge`; nitro; zones `a`/`b`/`c`; no weight (fallback) | spot | 512 CPU / 2048 Gi | The same three GPU steps, when every `gpu-nodepool` offering is out of capacity |
| `gpu-ondemand-nodepool` | `gpu-nodepool`'s five reachable types; nitro; zones `a`/`b`/`c`; tainted `cloudpipe.io/gpu-on-demand` (opt-in) | on-demand | 64 CPU / 256 Gi | Only templates that tolerate the taint, for runs that cannot wait out a GPU spot drought. The pipeline's own GPU steps never land here |
| `fmriprep-bench-nodepool` | category `c`,`m`; size 4xlarge; nitro; tainted `cloudpipe.io/fmriprep-bench` | on-demand | 256 CPU / 1024 Gi | The fMRIPrep reference arm of the equivalence benchmark (`argo/workflows/fmriprep_bench`), on-demand so its runtime and cost carry no spot reclaims |

The `Pool limits` column is the Karpenter `spec.limits` ceiling on aggregate provisioned capacity — a safety stop, not a reservation and not a statement of what a pool typically runs.

`first-level-nodepool` is the only ARM64 pipeline pool; the `*gd` families are chosen for their local NVMe scratch. Images that run there must be built for ARM64 (see [images.md](images.md)).

**GPU time-slicing.** Slice counts are set per GPU pool. `gpu-nodepool` nodes carry **3** schedulable GPU slices per physical GPU: its smallest card, the g4dn's T4, has 15 GiB, and an xlarge has only ~3920m of CPU for `cpu: 1` pods. `gpu-dense-nodepool` nodes carry **4**. Those are 2xlarge nodes with a 22–45 GiB card, and 4 is the most that fits the largest per-pod VRAM: t1w-to-mni, measured at 4903 MiB per process. The pool shipped at 5, sized from an estimate of ~4.4 GiB, and was cut to 4 once the measurement showed four t1w-to-mni pods on one card would overflow. The count reaches Karpenter through a `NodeOverlay` per pool's types (`gpu-timeslice-3x`, and `gpu-dense-timeslice-4x` at weight 10). It reaches each node through the device-plugin profile selected by the `nvidia.com/device-plugin.config` label, which only the dense pool sets. Because overlays match instance types in every pool, two pools may share a type only if both load the same slice count. `gpu-ondemand-nodepool` shares `gpu-nodepool`'s types at the default 3 slices, and `gpu-nodepool` and `gpu-dense-nodepool` share none. `tests/argo/test_gpu_step_resources.py` enforces that and the other invariants, including that the device plugin tolerates the on-demand pool's taint. The GPU templates accept both spot pools through a `karpenter.sh/nodepool In` node affinity. A separate `g6f-fractional-gpu` overlay covers the fractional-GPU g6f family, which no pool currently admits.

Every pool consolidates to zero when empty: after `10m`, except `ingress-nodepool` (`5m`). `cpu-light-nodepool` alone also consolidates underutilized nodes (`WhenEmptyOrUnderutilized`); the rest are `WhenEmpty`, because almost every workflow pod carries `karpenter.sh/do-not-disrupt` and cannot be repacked anyway. Disruption budgets allow removing 20% of nodes at a time on `cpu-light`, `cpu-heavy`, `gpu` and `gpu-dense`, and 10 nodes on `first-level`. The ingress and both on-demand pools set no budget, so Karpenter's default (10%) applies.

---

## Storage

There is no shared cluster filesystem. All inter-step data passes through S3 artifacts (see ADR 004); the EFS filesystem, its `efs-sc` StorageClass, and the EFS CSI driver were removed once `subregion-seg` (the last consumer) moved to per-pod `emptyDir`s + S3 checkpointing (GitHub #77).

### EBS

Default StorageClass `ebs-sc` — gp3, encrypted, `WaitForFirstConsumer` binding. Used by Kubecost and Prefect for persistent volumes pinned to the `a` zone.

---

## Databases (RDS PostgreSQL)

Two separate RDS instances share the same subnet group but have independent security groups.

| Instance | Identifier | Class | Database | User | Used by |
|---|---|---|---|---|---|
| Argo | `cloudpipe-argo` | `db.m7g.large` | `argoworkflows` | `argouser` | Argo Workflows persistence (workflow history, artifacts metadata) |
| Prefect | `cloudpipe-prefect` | `db.t4g.micro` | `prefect` | `prefectuser` | Prefect server metadata (flow runs, deployments, work pools) |

The classes differ deliberately. Prefect stores a little flow-run metadata and stays on the burstable `db.t4g.micro`. The Argo instance was upsized to `db.m7g.large` because it takes write traffic from every workflow pod in a batch.

Both instances:
- `storage_type = gp3`, encrypted
- Master password managed natively by RDS (`manage_master_user_password = true`) — password lives in RDS-owned Secrets Manager secret
- CloudWatch log exports: `postgresql`, `upgrade`
- Auto minor version upgrade enabled
- Not publicly accessible; reachable from within the VPC (pods) and, for operators, over WARP
- `deletion_protection = false` (set to `true` before production promotion)

### PgBouncer (Argo RDS only)

PgBouncer was introduced while the Argo instance was still a `db.t4g.micro`, whose `max_connections ≈ 112`: bulk workflow operations (large deletes, parallel status updates from many workflow pods) burst past that ceiling and return `SQLSTATE 53300: too many clients`. PgBouncer caps real server connections at 20 and queues excess client requests.

The instance has since been upsized to `db.m7g.large`, which raises the ceiling considerably — but PgBouncer stays. Connection *count* scales with batch concurrency rather than instance size, so pooling is the durable fix; the upsize addressed throughput, not the connection ceiling.

Argo components never connect to RDS directly — all traffic goes through the `pgbouncer` Service (`pgbouncer:5432` in the `argo-workflows` namespace). See [argo-workflows.md — PgBouncer](argo-workflows.md#pgbouncer-connection-pooler) for configuration details.

### Secrets flow: RDS → pods

External Secrets Operator syncs the RDS-managed password into a Kubernetes Secret at runtime:

```
RDS native secret (Secrets Manager)
  → ClusterSecretStore (external-secrets-clusterstore, ESO Pod Identity)
    → ExternalSecret (argo-db / prefect-db in respective namespaces)
      → Kubernetes Secret consumed by Argo/Prefect pods
```

The `ClusterSecretStore` and `ExternalSecret` resources are gated behind `crds_available = true` — they cannot be applied until ArgoCD has installed the external-secrets CRDs (Phase 5 of `install.sh`). The flag is persisted in `terraform/install-state.auto.tfvars`; an apply that does not read it plans to **destroy** all of them (#635).

---

## S3 buckets

| Bucket | Versioned | Purpose |
|---|---|---|
| Data bucket (`var.globus_s3_destination_bucket`) | **No** | Primary data — input BOLD, derivatives, first-level subject CSVs, config files (see architecture.md for key layout), plus archived pod logs under `logs/` |
| `cloudpipe-metrics` | **Yes** | All QC/cost metric records (`metrics/*`) and their compacted Parquet copies |
| `cloudpipe-finops` | — | CUR cost-and-usage reports, Athena query results (`grafana-query-results/` and `query-results/`, both expiring on `athena_result_retention_days`) |
| `cloudpipe-logging` | — | Aggregated log archive: VPC flow logs, CloudTrail, ALB access logs, S3 access logs |
| `cloudpipe-terraform-state` | **Yes** | Terraform remote state (managed by `terraform/modules/bootstrap/`) |

Metrics live on their own **versioned** bucket, deliberately separated from the derivative data: the data bucket's derivative prefixes are flushed before each test batch, which previously destroyed QC history along with them. Writes to its retired `metrics/*` prefix are now actively **denied** by bucket policy (`terraform/abcd_v7_metrics_retire.tf`) so a misconfigured writer fails loudly instead of silently orphaning records from Athena.

Note that the data bucket is **not** versioned — deletes there are unrecoverable without reprocessing. Several earlier data buckets still exist in the account; they are historical and not written by the current pipeline.

`cloudpipe-logging` lifecycle: → Glacier after 90 days → expire after 3 years (satisfies NIST 800-171 3.3.1 log retention).

A gateway VPC endpoint routes all S3 traffic from the VPC through the AWS backbone, avoiding NAT gateway data charges on large transfers.

Three buckets carry controls that the others do not, because three hold data the DUA's accountability obligation covers: the data bucket, the metrics bucket (every metrics table is subject-keyed) and the state bucket (state holds provider secrets in plain text). Each has CloudTrail **object-level data events** and a bucket policy denying any request that did not arrive over TLS. The data and metrics buckets also have S3 server access logging, which adds the request detail CloudTrail omits — referrer, user agent, HTTP status, turnaround time.

Two traps live here, both silent:

- The trail uses **advanced** event selectors. Those log management events only if a selector explicitly matches `eventCategory = Management` — unlike the basic selectors they replaced, which carried an `include_management_events` flag. Deleting that selector turns off the entire control-plane record without an error.
- S3 allows **one policy per bucket**. The data bucket's TLS statement is folded into the same document as its retired-prefix deny (`terraform/abcd_v7_metrics_retire.tf`); adding a second policy resource for the same bucket means whichever applies last silently drops the other's statements.

---

## IAM and Pod Identity

All pod-level AWS permissions use EKS Pod Identity (not IRSA). Each service account has a dedicated IAM role and policy attached via Pod Identity Association.

| Service account | Namespace | Key permissions |
|---|---|---|
| `argo-workflows-controller` | `argo-workflows` | S3 read/write on the data bucket (artifact storage) |
| `argo-workflows-runner` | `argo-workflows` | S3 read/write on the data bucket, SSM read on `/cloudpipe/globus/*`, `workflowtaskresults` create/patch |
| `argo-workflows-server` | `argo-workflows` | S3 read on the data bucket (serve archived logs) |
| `prefect-worker` | `prefect` | S3 read/write on the data bucket, SSM read on Globus params; K8s RBAC to create/manage Jobs in `prefect` ns and list/create Workflows in `argo-workflows` ns |
| `ebs-csi-controller-sa` | `aws-ebs-csi-driver` | EBS CSI managed policy |
| `external-dns` | `external-dns` | Route53 record management on the `var.domain` zone |
| `external-secrets` | `external-secrets` | Secrets Manager `GetSecretValue` (for ClusterSecretStore) |
| `grafana` | `grafana` | Athena query on `cloudpipe_metrics_workgroup` + Glue read on the `cloudpipe_metrics` catalog/database/tables; S3 read on `cloudpipe-metrics/metrics/*`; S3 read+write on `cloudpipe-finops/grafana-query-results/*` |

A `cloudpipe-metrics-crawler` IAM role also exists in `modules/metrics/iam.tf`, but **no crawler uses it** — the scheduled crawlers were removed on 2026-07-30. It is kept unattached so a one-off crawler against a scratch database is possible during a schema investigation without re-deriving the trust policy. Its presence is not evidence that anything crawls on a schedule. (The one crawler that *does* still run is `cur_report_crawler` in `modules/finops/`, for AWS cost-and-usage reports — unrelated to pipeline metrics.)

Cross-namespace RBAC (defined in `argowf.tf`):
- `prefect-worker` → `argo-workflows` namespace: `argo-workflows-view` ClusterRole (for the concurrency gate's workflow list), custom `prefect-worker-argo-submit` Role (for `submit()`)

---

## Authentication and SSO

By default every sign-in goes through the Amazon Cognito user pool the stack creates (`cognito.tf`), with an authenticator app required as a second factor. A deployment that integrates an identity provider directly supplies it through the module's `external_identity` input instead, and the UIs then sign in through ArgoCD's Dex.

| UI | Cognito mode (default) | `external_identity` set |
|---|---|---|
| ArgoCD | Dex, with the pool as its upstream | Dex, with the external provider as its upstream |
| Argo Workflows | the pool's `argo-workflows` client | Dex static client `argo-workflows` |
| Prefect (oauth2-proxy) | the pool's `prefect` client | Dex static client `prefect` |
| Grafana | the pool's `grafana` client | Dex static client `grafana` |

In both modes the addresses in `var.operator_emails` hold the administrator role: ArgoCD's `role:admin`; the `argo-admin` service account in the `argo-workflows` namespace, which binds to the `argo-workflows-admin` ClusterRole; and Grafana's Admin role. The sign-in proxies admit only those addresses' email domains.

---

## DNS and TLS

Route53 hosted zone: `var.domain`, written `<domain>` below.

Service hostnames are derived from `var.domain` in `locals.tf` — changing the domain variable propagates to all service URLs.

| Hostname | Service |
|---|---|
| `argo.<domain>` | Argo Workflows UI |
| `argocd.<domain>` | ArgoCD UI |
| `prefect.<domain>` | Prefect UI |
| `kubecost.<domain>` | Kubecost |
| `grafana.<domain>` | Grafana (pipeline QC and cost dashboards) |

Two ACM certificates:
- `us-east-1` — required by services that use CloudFront
- the deployment region — the `*.<domain>` wildcard, used by the web-UI ALB's HTTPS listener for all five hostnames above

External DNS (running in `external-dns` namespace, managed by ArgoCD) automatically creates Route53 records for Kubernetes Ingress objects.

### Web-UI load balancer

All five hostnames are aliases for **one `internal` ALB**, shared through the AWS Load Balancer Controller IngressGroup `cloudpipe-ui` (#360, plan 012). Each UI keeps its own Ingress (host rule, backend, health check); the ALB-level settings are shared.

- **Group-level annotations must be byte-identical on every member**, or the controller stops reconciling the *whole* ALB. Four members are Terraform (`argocd.tf` and the `argo-workflows`, `prefect`, `finops` modules), which all merge `local.ui_alb_group_annotations` from `terraform/modules/stack/ui_alb.tf`. Grafana's Ingress is GitOps-managed (`gitops/apps/grafana/values.yaml`) and repeats the same values; a precondition on the ArgoCD Ingress **fails `terraform plan`** if they differ, so change both together. That precondition reads `values.yaml` merged under Grafana's entry in `local.argocd_app_overrides`, because the hostname annotation comes from Terraform now and either source can carry an annotation — reading the file alone would let the `wafv2-acl-arn` check pass on an Ingress that does set the key.
- **Security group** `cloudpipe-ui-alb-sg` (`ui_alb.tf`) admits 443/80 from `var.vpc_cidr` only. Members reference it by its Name tag, because Grafana's values cannot take a Terraform ID.
- **DNS:** the records live in the public zone and resolve to the ALB's private IPs, both from the internet and from a WARP client — no split-horizon zone. In-cluster callers (Argo Workflows, Prefect and Grafana reaching Dex at `argocd.<domain>`) resolve the same way and reach the ALB directly inside the VPC.
- **Access logs:** one prefix, `alb-ui/`, in `cloudpipe-logging-access`. Filter per UI on each log line's `domain_name` field.
- **Deletion protection** is on, via `deletion_protection.enabled=true` in the shared `load-balancer-attributes` (Security Hub control **ELB.6**). The controller can no longer delete the ALB, which changes teardown — see below.
- **WAF:** the regional WAFv2 web ACL `cloudpipe-ui-alb` (`terraform/modules/stack/waf.tf`, Security Hub control **ELB.16**) is associated by the `wafv2-acl-arn` annotation on the **ArgoCD Ingress alone** — it is the one group-level setting the other four members do not repeat, because the ARN is Terraform-generated and Grafana's values cannot hardcode it. **Both managed rule groups block.** Known Bad Inputs was verified live 2026-09-23, a Log4j JNDI canary returns 403; the Core rule set was promoted out of Count on 2026-09-24 and verified the same way, an XSS canary on `/waf-canary-core` returning 403 where the same path without the payload still returns 404. Four Core rules stay at Count **permanently** — `SizeRestrictions_BODY`, `SizeRestrictions_QUERYSTRING`, `CrossSiteScripting_BODY` and `GenericRFI_BODY` — because normal admin-UI use trips them: Grafana panel queries POST whole dashboard JSON, which runs past WAF's 8 KB body-inspection cap. Check for them in the API response as `RuleActionOverrides`, not just for the group-level override, since an ACL that reads as promoted while those four have been flattened would 403 every dashboard load. Only BLOCK and COUNT records are logged, to `aws-waf-logs-cloudpipe-ui`, with the `authorization` and `cookie` headers redacted. Because plain allows are not logged, **an empty log group does not mean a clean review** — it is equally consistent with broken delivery, so the promotion procedure in `terraform/modules/stack/waf.tf` starts by sending canaries to establish a positive control, and carries the reviewed Logs Insights query.
- **Teardown:** the ALB is deleted only once every member Ingress is gone. `scripts/stack/cleanup.sh` stops the ArgoCD controllers first so the Grafana Ingress is not recreated, deletes the Ingresses, then clears deletion protection on each pass of its wait loop before checking the `ingress.k8s.aws/stack=cloudpipe-ui` tag. Clearing protection has to happen *after* the Ingresses are deleted: while the group is non-empty the controller re-applies the attribute on every reconcile. Deleting the ALB by hand needs the same `modify-load-balancer-attributes` call first.

---

## Observability and logging

| Log stream | Destination | Retention |
|---|---|---|
| EKS control plane (api, audit, authenticator) | CloudWatch log group `/aws/eks/cloudpipe/cluster` | 365 days, KMS encrypted |
| Container Insights **metrics** | *removed 2026-09-08* — cluster metrics come from Prometheus → Grafana | — |
| Container **logs** (pod stdout/stderr) | S3 `<bucket>/logs/{workflow}/{pod}/main.log` — *not* CloudWatch | Bucket lifecycle |
| VPC flow logs | `cloudpipe-logging/vpc-flow-logs/` | 90d → Glacier → 3y expiry |
| CloudTrail (all regions, all mgmt events + S3 data events on the data, metrics and Terraform state buckets) | `cloudpipe-logging/cloudtrail/` | 90d → Glacier → 3y expiry |
| ALB access logs | `cloudpipe-logging/*/AWSLogs/` | 90d → Glacier → 3y expiry |
| Web-UI WAF (BLOCK/COUNT records only; `authorization` and `cookie` redacted) | CloudWatch log group `aws-waf-logs-cloudpipe-ui` | 365 days, KMS encrypted |

Pipeline pod logs are **not** forwarded to CloudWatch. Use the Argo UI or `argo logs` to access them while the workflow is running, or the Argo server's S3-backed log archive for completed workflows.

Until 2026-08-11 the addon's fluent-bit DaemonSet *did* also ship every pod's stdout to `/aws/containerinsights/cloudpipe/{application,argo-workflows}`, a second copy of the same bytes that nothing in this repo read. Measured over a 200-subject batch window it ingested ~234 GB/month, ≈$139/month all-in, so `containerLogs.enabled = false` turned it off. If searchable workflow logs are wanted, build them over the S3 archive (Athena or an OpenSearch ingest) — do not re-enable the addon's log path. Note this is unrelated to the control-plane `audit`/`authenticator` streams above, which are a NIST 800-171 control and stay.

Container Insights was removed entirely on 2026-09-08, for the same reason fluent-bit went: nothing read it. The addon had already been trimmed to metrics only, and basic mode's per-metric billing turned out to be the worst possible fit for this workload — it bills per *unique* metric, so every ephemeral Argo pod name minted new billable metrics at $0.30 each. Metric-months/day tracked pod churn 32x across the 2026-09-01..09-07 batch (20.9 idle → 679 peak → 9.9 once drained), costing **$675.78 in metrics plus $56.55 ingesting the performance log group that backed them**. Enhanced (per-observation) mode would have been *cheaper*, being bounded by scrape rate rather than pod count — the earlier note claiming basic was "far cheaper" had this backwards. If ContainerInsights is ever wanted back, use enhanced mode and give it a consumer first.

### Security monitoring: GuardDuty is inherited, not owned

The GuardDuty detector is **not created or managed by this stack**. In this deployment it belongs
to the AWS organization: a delegated administrator account enables it and chooses its features
(CloudTrail, DNS, flow-log, S3 data-event, EKS audit-log, EBS malware, RDS login and runtime
monitoring) and its finding-publishing frequency. This account cannot change any of those, and a
`terraform import` would not make them ours. The Security Hub hub and its standards subscriptions
are inherited the same way.

What the stack does own:

| Piece | Where | What it guarantees |
|---|---|---|
| `data "aws_guardduty_detector" "inherited"` | `security_findings.tf` | If the detector is **deleted**, the read fails and every `terraform plan` stops. Deliberately loud: restore the detector rather than removing the data source |
| `check "guardduty_detector_is_enabled"` | `security_findings.tf` | If the detector is **suspended**, a *warning* only. Terraform `check` blocks never fail a plan or an apply |
| `aws_vpc_endpoint.guardduty_data` | `vpc.tf` | The interface endpoint the runtime agent sends telemetry to (below) |
| Finding routing: EventBridge rules → KMS-encrypted SNS topic → `security_findings_emails` | `security_findings.tf` | GuardDuty HIGH/CRITICAL and Inspector CRITICAL findings reach a mailbox. Only if the list is non-empty and each subscription is confirmed |

**An outside deployment needs a GuardDuty detector in its account before the first apply**,
because of that data source. A standalone account can enable one with `aws guardduty
create-detector --enable`; an organization member gets it from its administrator.

#### Runtime monitoring depends on the `guardduty-data` endpoint

Runtime monitoring on the cluster is delivered by the `aws-guardduty-agent` EKS add-on, which
GuardDuty installs and upgrades itself (automated agent configuration) in the
`amazon-guardduty` namespace. The agent sends telemetry to `guardduty-data.<region>.amazonaws.com`.
**That name resolves only through the private DNS of a `guardduty-data` interface endpoint in the
cluster VPC.** Without the endpoint, every agent pod crash-loops, the add-on reads `DEGRADED`,
and the cluster has no runtime detection. Meanwhile the detector, the feature flags and the
`check` above all still read `ENABLED`.

GuardDuty is supposed to create that endpoint itself, and it did once. In this deployment its
endpoint went missing and was never recreated, which left the cluster without runtime coverage
for at least four weeks before anyone noticed. The stack therefore declares the endpoint itself
(`vpc.tf`). AWS supports this arrangement: when a `guardduty-data` endpoint already exists in a
VPC, automated agent configuration reuses it rather than creating a second one. Do not tag it
`GuardDutyManaged=true`, which marks an endpoint as GuardDuty's to delete when Runtime Monitoring
is turned off.

#### Check coverage, not existence

The detector existing, the feature reading `ENABLED` and the add-on being installed are all
**existence** checks, and all three stayed green through the outage above. The only check that
answers "is the cluster monitored?" is coverage:

```bash
DETECTOR=$(aws guardduty list-detectors --query 'DetectorIds[0]' --output text)
aws guardduty list-coverage --detector-id "$DETECTOR" \
  --filter-criteria '{"FilterCriterion":[{"CriterionKey":"EKS_CLUSTER_NAME","FilterCondition":{"Equals":["cloudpipe"]}}]}' \
  --query 'Resources[].{status:CoverageStatus,issue:Issue,covered:ResourceDetails.EksClusterDetails.CoveredNodes,compatible:ResourceDetails.EksClusterDetails.CompatibleNodes,addon:ResourceDetails.EksClusterDetails.AddonDetails.AddonStatus}'
```

Healthy means `status` is `HEALTHY` **and** `covered` equals `compatible`. The filter key is
`EKS_CLUSTER_NAME`; `CLUSTER_NAME` is rejected. If coverage is unhealthy, `issue` gives the symptom,
often only `CrashLoopBackOff`. The cause is in the agent pods' logs (`kubectl -n amazon-guardduty
logs`). If they show `guardduty-data` failing to resolve, the endpoint is gone, and
`terraform plan` will show it as a resource to create. Nothing runs this check automatically yet,
so run it after any change to the VPC, the node classes or the add-on, and before relying on the
absence of runtime findings during an investigation.

---

## HTTPS ingress

Network ingress has no host of its own. The `https-transfer` step runs as a pod on `ingress-nodepool`, a Karpenter pool of spot nodes with public addresses, in dedicated public subnets, so the download from the source pays no NAT charge. Inbound traffic from the internet is denied twice, by the nodes' security group and by their subnets' network ACL, and nothing but that step tolerates the pool's taint (ADR 021, `terraform/modules/stack/ingress_network.tf`). The pod writes to the data bucket as the Argo runner's Pod Identity.

The SSM parameters it depends on are created unconditionally in `terraform/modules/stack/ingress_session.tf`:

| Parameter | Content |
|---|---|
| `/cloudpipe/globus/session-established-at` | When the stored Globus login was made. Written by `pixi run globus login`, never by Terraform (`ignore_changes`) |
| `/cloudpipe/globus/source-collection-id` | Source collection UUID (NBDC Data Hub collection), from `globus_source_collection_id` |
| `/cloudpipe/globus/source-base-path` | Root path on the source collection, from `globus_source_base_path` |
| `/cloudpipe/globus/fasttrack-source-base-path` | The FastTrack DICOMs' root on the same collection, from `fasttrack_source_base_path`; nothing reads it yet |

Who reads each one, and how the session is renewed, is in [globus.md → The SSM parameters](globus.md#the-ssm-parameters).

Until 2026-11-12 this section described a Globus Connect Server endpoint on EC2 (`module.globus`, about 50 resources behind `globus_enabled`). It was destroyed by `terraform apply`, and its module, variables, Packer template and AMIs are deleted (ADR 024). A `tfvars` file that still sets `globus_enabled` or another of the host's variables draws an undeclared-variable warning, not an error; delete the line.

---

## Terraform modules

| Module | Path | Manages |
|---|---|---|
| `addons` | `modules/addons` | Pod Identity associations for cert-manager, External Secrets, AWS LBC |
| `argo-workflows` | `modules/argo-workflows` | RDS instance, IAM/Pod Identity, RBAC, network policies, metrics; PgBouncer Deployment + Service in `gitops/apps/argo-workflows/templates/` |
| `finops` | `modules/finops` | Kubecost Helm release, Athena CUR table, IAM for cost data |
| `karpenter` | `modules/karpenter` | Karpenter Helm release, NodePool/NodeClass manifests |
| `metrics` | `modules/metrics` | Glue catalog database + 9 raw and 9 compacted hand-declared catalog tables (**no crawlers**), Athena `cloudpipe_metrics_workgroup`, Grafana Pod Identity |
| `prefect` | `modules/prefect` | RDS instance, IAM/Pod Identity, RBAC, network policies |

---

## Bootstrap and install sequence

**Before Phase 1, apply `terraform/modules/bootstrap/`.** It creates the three buckets that must exist before the stack and survive its teardown — the Terraform state bucket the stack's backend names, the imaging data bucket, and the metrics bucket — each with the posture its contents need, in a state the stack's teardown cannot reach. The stack configures the data and metrics buckets by name and creates neither, so Phase 4 fails with `NoSuchBucket` if this root has not run. See [deployer-first-hour.md → step 4](deployer-first-hour.md#step-4--create-the-three-buckets-that-come-before-the-stack).

A fresh cluster install then follows the phased sequence in `scripts/stack/install.sh`, which every deployment runs — this one included. Do not run `terraform apply` directly on a new cluster; the phases are load-bearing.

```bash
bash scripts/stack/install.sh --list-phases          # the table below, from the script itself
bash scripts/stack/install.sh --root /path/to/root   # all phases, in order
bash scripts/stack/install.sh --phase 4              # one phase
bash scripts/stack/install.sh --from-phase 4         # that phase and everything after it
```

`--root` defaults to the current directory and is verified as a stack root before anything is applied. The region and the cluster name come from the stack's own `region` and `cluster_name` outputs (`--region` and `--name` override them); the module call's name and the stack's directory are resolved from the root's module manifest, so a root that names the call something other than `stack` gets correct `-target` addresses. Exit codes follow the setup CLI's taxonomy: `2` means a human has to do something, `3` a check failed, `4` the input was wrong.

Terraform's output is condensed by default: each apply is one progress line, which also names the oldest resource still being created, changed or destroyed and how long it has taken, and the full output of every step goes to `<root>/.install-logs/<run>/`, one numbered log per apply. A failed step prints Terraform's `Error:` blocks, each once, and the path of its log. A step whose every error is a transient API error — `TLS handshake timeout`, `i/o timeout`, `connection reset by peer`, `Too Many Requests`, `the server is currently unable to handle the request`, `http2: client connection lost`, `unexpected EOF` — is run again after 60 seconds, at most twice (`CLOUDPIPE_INSTALL_RETRIES`, `CLOUDPIPE_INSTALL_RETRY_DELAY`), with a log per attempt. A fresh cluster's control plane can be briefly overloaded by ArgoCD's first sync, and that is the re-run an operator would do by hand. Any other error stops the step. This is so that the script's own `==>` lines stay readable as an outline, rather than scrolling past under thousands of lines of plan. `--verbose` (or `CLOUDPIPE_INSTALL_VERBOSE=1`) streams the output instead and still writes the logs. `cleanup.sh` behaves the same way. The logs hold plan output, which carries values from state, so they are gitignored and the directory is readable by its owner only.

Each phase re-reads what it needs and re-checks its own preconditions, so a single phase can be run on its own after a failure — a failed phase prints the `--from-phase N` that continues the install. Phase 8 is the one that cannot be undone from outside, so it re-proves the tunnel and re-checks the user pool itself, every time it runs, and leaves the public endpoint open if either is unproven.

Every `-target` address below is written as it reads **inside** the stack module. From a root that calls the stack as `module "stack"`, `module.vpc` is `-target=module.stack.module.vpc`; if you named your module call something else, use that name.

**Before Phase 1**, confirm `CLOUDFLARE_API_TOKEN` is exported (`cloudpipe preflight` checks it; see step 6 of [the deployer's first hour](deployer-first-hour.md)). It is first needed by the Phase 4 full apply, and failing there leaves a half-built cluster. With the default Cognito identity, no identity-provider secret is created by hand: Terraform creates the pool's clients and passes their secrets on.

**Before Phase 8**, create at least one Cognito user — the commands, and what the operator then does at their first sign-in, are in [deployer-first-hour.md → create the operators' sign-in accounts](deployer-first-hour.md#step-8--create-the-operators-sign-in-accounts). Phase 8 closes the public EKS endpoint, after which the cluster is reached only over WARP, and nobody can sign in to WARP until the pool has a user. `install.sh` checks this and stops before Phase 8 if the pool is empty.

The table is the same one `--list-phases` prints; a test holds the two equal, so a phase added, renamed or renumbered in the script cannot stay absent here.

| Phase | What happens | Public endpoint |
|---|---|---|
| 1 | **Create the network and the Kubernetes cluster.** `-target` the VPC, then EKS, with `endpoint_public_access=true` (bootstrapping needs a reachable API). Then `aws eks update-kubeconfig`, log Helm in to ECR Public, and pre-create the `argo-workflows` namespace — Phase 2's resources need it before ArgoCD has synced anything | open |
| 2 | **Install the cluster add-ons.** One apply with six `-target`s: the EBS CSI and external-dns Pod Identity modules, Karpenter, add-ons, Argo Workflows, FinOps. Terraform orders them by the graph: FinOps after add-ons | open |
| 3 | **Add the network rules for the cluster's system services.** The twelve kube-system NetworkPolicies, in one apply. Strict mode blocks every pod with no policy, CoreDNS included, and the cluster deadlocks | open |
| 4 | **Create the remaining resources, including the Cloudflare tunnel, and store its token.** First a targeted apply of ArgoCD and its root app, then a wait of up to ten minutes for each namespace ArgoCD's first sync creates that the next apply writes into (`argo-workflows`, `prefect`, `grafana`), then the full apply: the Cloudflare tunnel, its Access applications and everything else. The token sync is part of this phase; the commands are below for an operator doing it by hand against a half-built cluster | open |
| 5 | **Wait for ArgoCD to install the resource types later phases need.** `clustersecretstores.external-secrets.io` and `prometheusrules.monitoring.coreos.com`, each polled for existence and then for `Established` | open |
| 6 | **Save the install settings, then connect the cluster to its stored secrets.** Write `install-state.auto.tfvars` (see below), then apply with `crds_available=true` and `vpc_cni_network_policy_enabled=true`, **endpoint still open**. This creates the External Secrets `ClusterSecretStore`, without which cloudflared cannot receive its token. `vpc_cni_strict_mode` is left at its default of `false` — see the variable table below | open |
| 7 | **Check that the Cloudflare tunnel works, while the cluster can still be reached.** The four checks are below. If it is not healthy, stop here: the cluster stays reachable through the IAM-gated public endpoint | open |
| 8 | **Close the cluster's public endpoint, leaving WARP as the only way in.** Re-proves the tunnel, offers to create any missing operator accounts and re-checks that the user pool has a user, checks that the machine running it reaches the private API endpoint (proof that WARP enrollment and sign-in worked), then applies with the same two flags and no `endpoint_public_access`. Then refreshes the kubeconfig | **closed** |

After Phase 8 the EKS API is private-only. Reach it through the Cloudflare tunnel (WARP) for every later `kubectl` and `terraform` operation; if WARP itself is broken, use the [break-glass](operations.md#break-glass-api-access-without-warp) procedure.

> **Phase 6 persists two flags to `install-state.auto.tfvars` in your Terraform root** — `crds_available` and `vpc_cni_network_policy_enabled` — and they must stay `true` for the life of the cluster. Terraform loads any `*.auto.tfvars` in the working directory, so a later plain `terraform apply` keeps them without `-var` flags. They cannot simply default to `true`, because Phases 1–4 run against a cluster that has neither the CRDs nor the kube-system policies. The file is gitignored (it is per-deployment state), so recreate it after a fresh clone — losing it destroys the ExternalSecrets and makes every NetworkPolicy inert, neither of which announces itself (#635).
>
> The third flag, `vpc_cni_strict_mode`, is **not** written and defaults to `false`. Strict mode denies any pod that no NetworkPolicy selects, and a new pod until its policies are programmed. The repo now ships policies for every namespace it deploys, but turning strict mode on is still a deployment's own step, taken in a watched window after install (#746; [operations.md → Strict mode](operations.md#strict-mode)).

> **Phases 6, 7 and 8 used to be one apply,** which closed the public endpoint in the same step that created the store cloudflared needs — locking the cluster before the tunnel could possibly be up. They are separate on purpose. Do not merge them back.

#### Phase 4: syncing the tunnel token

Terraform deliberately never reads the tunnel's connector token, because it would land in state. So after Phase 4 it has to be copied into Secrets Manager, where External Secrets delivers it to cloudflared. Run this from the Terraform root:

```bash
CF_ACCOUNT_ID=$(terraform output -raw cloudflare_account_id)
CF_TUNNEL_ID=$(terraform output -raw cloudflare_tunnel_id)
curl -fsS "https://api.cloudflare.com/client/v4/accounts/${CF_ACCOUNT_ID}/cfd_tunnel/${CF_TUNNEL_ID}/token" \
    --header @<(printf 'Authorization: Bearer %s' "$CLOUDFLARE_API_TOKEN") \
  | jq -je '.result | strings' \
  | aws secretsmanager create-secret --name cloudpipe/cloudflare-tunnel-token \
      --secret-string file:///dev/stdin >/dev/null
```

Use `put-secret-value --secret-id` instead of `create-secret --name` if the secret already exists. Three details are load-bearing:

- **`jq -j`, not `jq -r`.** `-r` appends a newline that is stored verbatim, and cloudflared then fails to register with what looks like an authentication error.
- **The header comes from a process substitution**, so the API token never appears in a process argument list.
- **The connector token goes pipe to pipe**, never to the terminal, a file, or an argument.

#### Phase 7: proving the tunnel

All four, in order — each is a way the tunnel can look ready while not being so:

1. The `cloudflared/cloudflared-token` ExternalSecret exists (ArgoCD has synced it). Annotate it with a fresh `force-sync` value: External Secrets refreshes hourly, so a stale value can sit there looking synced.
2. The in-cluster Secret holds the **current** token — compare a hash of it with a hash of the Secrets Manager value, not merely that it exists.
3. If the token changed, `kubectl -n cloudflared rollout restart deployment/cloudflared`: the token reaches cloudflared as an environment variable, which a Secret update does not refresh in a running pod. Then wait for `rollout status`.
4. Cloudflare reports the tunnel `healthy`: `GET /client/v4/accounts/<account>/cfd_tunnel/<tunnel-id>` returns `"status": "healthy"`.

Only then run Phase 8.

#### Target validation

Both scripts share their `-target` lists via `scripts/stack/targets.sh`, which also validates every
address against the `.tf` sources before Terraform is invoked. `terraform apply -target=` on an
address declared nowhere is a hard error, not a no-op, so one stale entry used to abort the
bootstrap partway through — which is what a deleted-but-still-referenced
`module.aws_efs_csi_pod_identity` did for three months (#211),
unnoticed because the running cluster predates the removal and never re-runs the bootstrap. The
same thing then happened to every address at once when the resources moved into the stack module,
so the lists are now written relative to the stack and `tests/test_terraform_targets.py` runs the
validation in CI rather than only at install. The
preflight reports *every* bad address at once instead of failing at the first; cleanup.sh derives
its teardown order by reversing the same list rather than keeping a second copy.

> **The check is a grep of the `.tf` files, not `terraform plan -target=`.** Plan would be
> authoritative, but it instantiates the kubernetes/helm providers, which at bootstrap time must
> reach a cluster that does not exist yet — the reason these applies are phased at all. So the
> preflight catches an undeclared address, not every way a target can be wrong.

### Key Terraform variables

| Variable | Default | Change when |
|---|---|---|
| `endpoint_public_access` | `false` | Set `true` for Phases 1–7 of the bootstrap; dropped in Phase 8, once the tunnel is proven |
| `crds_available` | `false` | Set `true` from Phase 6, after ArgoCD has installed the CRDs (Phase 5). Persisted in `install-state.auto.tfvars`; `false` destroys every `ExternalSecret` |
| `vpc_cni_network_policy_enabled` | `false` | Set `true` from Phase 6. Turns the VPC CNI network-policy **agent** on; `false` makes every NetworkPolicy in the cluster inert. Persisted in `install-state.auto.tfvars` |
| `vpc_cni_strict_mode` | `false` | **Opt-in; the installer never sets it.** Chooses strict over standard enforcement, and only has effect while the agent above is on. Strict mode denies any pod that no NetworkPolicy selects, and a new pod until its policies are programmed. Every namespace the repo deploys has policies (`addon-network-policy.tf`) — see [Strict mode](operations.md#strict-mode) and #746 |
| `operator_emails` | — | The operators: administrators of every web UI and, with Cognito, who may reach the cluster |
| `globus_source_collection_id` | `""` | The HTTPS ingress's source collection. Empty runs `ingress-mode=presynced` only |
| `globus_s3_destination_bucket` | — | The data bucket (no default — must be provided) |
| `kubernetes_version` | `1.35` | Bump for EKS version upgrades |
| `domain` | — | Base domain for every service hostname, or `null` for port-forward mode (no default — must be provided) |
| `athena_result_retention_days` | `7` | Expiry for Athena query results in the finops bucket. Does not touch the CUR data or the Kubecost store, which share that bucket. 7 is also the minimum — Athena's result-reuse window. Nothing reads these objects after the query that wrote them, so there is no reason to keep them longer |
| `terraform_state_bucket` | `null` | The bucket holding this deployment's state, so CloudTrail can log object-level access to it. `null` derives `<name>-<bucket_suffix>-terraform-state` (`<name>-terraform-state` with no suffix); set it only if your state bucket is named differently or lives in another account |
