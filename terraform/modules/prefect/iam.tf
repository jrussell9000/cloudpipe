################################################################################
# IAM — Pod Identity role for Prefect worker
# The worker executes dispatcher flows that read S3, read SSM, and submit
# workflows directly to the Argo API. The server needs no AWS permissions.
################################################################################

data "aws_caller_identity" "current" {}

data "aws_iam_policy_document" "worker" {
  # Read subject lists and scan for S3 completion markers
  statement {
    sid       = "S3ReadWrite"
    actions   = ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"]
    resources = ["arn:aws:s3:::${var.bucket}/*"]
  }

  statement {
    sid       = "S3ListBucket"
    actions   = ["s3:ListBucket"]
    resources = ["arn:aws:s3:::${var.bucket}"]
  }

  statement {
    sid       = "S3GetBucketLocation"
    actions   = ["s3:GetBucketLocation"]
    resources = ["arn:aws:s3:::*"]
  }

  # The kubecost-cost-scraper flow writes CostAllocation records to the dedicated
  # metrics bucket. That scraper was repointed from the data bucket to this one,
  # but this role was not updated, so every nightly run with cost data to write
  # failed with AccessDenied on s3:PutObject (first observed 2026-07-24 02:00 UTC;
  # earlier nightlies passed only because they had nothing to write).
  #
  # PutObject/GetObject but NOT DeleteObject, matching the argo-workflows module:
  # the metrics bucket is the run of record, and nothing that flushes derivatives
  # should be able to delete from it. See terraform/modules/stack/metrics_bucket.tf.
  statement {
    sid       = "ListMetricsBucket"
    actions   = ["s3:ListBucket", "s3:GetBucketLocation"]
    resources = ["arn:aws:s3:::${var.metrics_bucket}"]
  }

  statement {
    sid       = "S3MetricsReadWrite"
    actions   = ["s3:PutObject", "s3:GetObject"]
    resources = ["arn:aws:s3:::${var.metrics_bucket}/*"]
  }

  # The scraper routes reprocess-audit workflows' cost records to the audit's
  # metrics buckets (src/metrics/audit_pairs.py) and reads them back for the
  # settled carry-forward. Same grant as the production metrics bucket.
  dynamic "statement" {
    for_each = length(var.audit_metrics_buckets) > 0 ? [1] : []
    content {
      sid       = "AuditListMetricsBuckets"
      actions   = ["s3:ListBucket", "s3:GetBucketLocation"]
      resources = [for b in var.audit_metrics_buckets : "arn:aws:s3:::${b}"]
    }
  }

  dynamic "statement" {
    for_each = length(var.audit_metrics_buckets) > 0 ? [1] : []
    content {
      sid       = "AuditS3MetricsReadWrite"
      actions   = ["s3:PutObject", "s3:GetObject"]
      resources = [for b in var.audit_metrics_buckets : "arn:aws:s3:::${b}/*"]
    }
  }

  # The pod-cost pass looks up on-demand LIST prices to build the no-spot
  # counterfactual (src/metrics/ec2_pricing.py). Granted here in the same change
  # that starts calling it: the lookup swallows its own failures by design, so
  # without this the scraper would keep succeeding while writing NULL rate
  # columns every night, and nothing downstream would say why.
  #
  # The Pricing API is global and has no resource-level ARNs — "*" is the only
  # valid resource for it. Read-only, and it exposes public list prices, not
  # this account's bill.
  statement {
    sid       = "PricingReadOnDemandRates"
    actions   = ["pricing:GetProducts"]
    resources = ["*"]
  }

  # The cost scraper's launch capture reads EC2 RunInstances, CreateFleet,
  # TerminateInstances and BidEvictedEvent from CloudTrail event history and writes
  # them to the metrics bucket, so the billed-cost engine can map each pod's node to
  # its instance (src/metrics/instance_launches.py; openspec
  # replace-kubecost-with-billed-cost). Event history keeps 90 days, so every night
  # this grant is missing, a day of launches is lost for good — the flow fails
  # loudly on AccessDenied for that reason.
  #
  # LookupEvents supports no resource-level permissions or condition keys; "*" is
  # the only valid resource. It is read-only, but returns management events for
  # the whole account and region, not just EC2's. That is broader than the capture
  # needs, and no narrower grant exists.
  statement {
    sid       = "CloudTrailLookupInstanceEvents"
    actions   = ["cloudtrail:LookupEvents"]
    resources = ["*"]
  }

  # The queue manager reads the HTTPS source (collection and base path) at
  # runtime, so a change takes effect without redeploying the flow.
  #
  # session-established-at is read by the batch gate: before submitting, the
  # queue manager checks how much life the Globus session has left, because a
  # batch submitted against a lapsed session fails one workflow at a time until
  # all of them have failed (2026-08-17: 300 subjects).
  #
  # The grants for the retired Globus host (`collection-id`, `config`,
  # `gateway-name`, `instance-id`, and starting the instance) went with it
  # (openspec retire-globus-host 5.2).
  statement {
    sid     = "SSMReadGlobusParams"
    actions = ["ssm:GetParameter"]
    resources = [
      "arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter/${var.cluster_name}/globus/source-collection-id",
      "arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter/${var.cluster_name}/globus/source-base-path",
      "arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter/${var.cluster_name}/globus/session-established-at",
    ]
  }

  # The gate's second half is a live listing of the source through the Transfer
  # API, which needs the operator's refresh token.
  #
  # The six `?` are Secrets Manager's own suffix: it appends a hyphen and exactly
  # six random characters to every secret name, and the authorization request
  # always carries the full ARN. `globus/refresh-token-*` would have been the
  # obvious spelling and is wrong — it also matches `globus/refresh-token-staging`,
  # handing the production worker the staging credential. `?` matches exactly one
  # character, so this matches the production secret and nothing else.
  statement {
    sid     = "SecretsManagerReadGlobusToken"
    actions = ["secretsmanager:GetSecretValue"]
    resources = [
      "arn:aws:secretsmanager:${var.region}:${data.aws_caller_identity.current.account_id}:secret:globus/refresh-token-??????",
    ]
  }
}

resource "aws_iam_policy" "worker" {
  name   = "${var.cluster_name}-prefect-worker"
  policy = data.aws_iam_policy_document.worker.json
  tags   = var.tags
}

module "worker_pod_identity" {
  source = "terraform-aws-modules/eks-pod-identity/aws"

  name = "${var.cluster_name}-prefect-worker"
  additional_policy_arns = {
    worker = aws_iam_policy.worker.arn
  }

  associations = {
    cloudpipe = {
      cluster_name    = var.cluster_name
      namespace       = var.namespace
      service_account = var.worker_sa_name
    }
  }

  tags = var.tags
}

################################################################################
# RBAC — Kubernetes work pool job management
# The Prefect worker (Kubernetes work pool) creates and monitors Jobs
# in the prefect namespace to execute flow runs.
################################################################################

resource "kubernetes_role_v1" "worker_jobs" {
  metadata {
    name      = "prefect-worker-jobs"
    namespace = var.namespace
  }

  rule {
    api_groups = ["batch"]
    resources  = ["jobs"]
    verbs      = ["get", "list", "watch", "create", "update", "patch", "delete"]
  }

  rule {
    api_groups = [""]
    resources  = ["pods", "pods/log"]
    verbs      = ["get", "list", "watch"]
  }

  depends_on = [data.kubernetes_namespace_v1.ready]
}

resource "kubernetes_role_binding_v1" "worker_jobs" {
  metadata {
    name      = "prefect-worker-jobs"
    namespace = var.namespace
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.worker_jobs.metadata[0].name
  }

  subject {
    kind      = "ServiceAccount"
    name      = var.worker_sa_name
    namespace = var.namespace
  }
}

################################################################################
# RBAC — read Pending pods in the Argo namespace (#373)
# The cloudpipe queue manager runs as the worker service account (prefect.yaml
# job_variables.service_account_name) and, before each submission, lists Pending
# pods in argo-workflows to decide whether gpu-nodepool is in a spot drought —
# in which case the subject is submitted with fastsurfer-device=cpu. Read-only,
# pods only, scoped to that one namespace. See prefect/flows/lib/gpu_drought.py.
################################################################################

resource "kubernetes_role_v1" "worker_argo_pods" {
  metadata {
    name      = "prefect-worker-argo-pods"
    namespace = var.argo_namespace
  }

  rule {
    api_groups = [""]
    resources  = ["pods"]
    verbs      = ["get", "list"]
  }
}

resource "kubernetes_role_binding_v1" "worker_argo_pods" {
  metadata {
    name      = "prefect-worker-argo-pods"
    namespace = var.argo_namespace
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.worker_argo_pods.metadata[0].name
  }

  subject {
    kind      = "ServiceAccount"
    name      = var.worker_sa_name
    namespace = var.namespace
  }
}
