################################################################################
# Kubernetes NetworkPolicy — prefect namespace
# Default-deny with explicit allow rules.
################################################################################

resource "kubernetes_network_policy_v1" "default_deny" {
  metadata {
    name      = "default-deny-all"
    namespace = var.namespace
  }
  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
  }

  depends_on = [data.kubernetes_namespace_v1.ready]
}

# Allow intra-namespace traffic so server and worker can communicate directly.
resource "kubernetes_network_policy_v1" "intra_namespace" {
  metadata {
    name      = "allow-intra-namespace"
    namespace = var.namespace
  }
  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
    ingress {
      from {
        pod_selector {}
      }
    }
    # The Service CIDR peer is what actually carries oauth2-proxy → prefect-server
    # and worker → prefect-server: both dial `prefect-server.prefect.svc:4200`,
    # and egress is evaluated before kube-proxy's DNAT, so the destination is the
    # ClusterIP and no podSelector can match it. allow-ingress-prefect-server
    # still restricts who may arrive at 4200, because ingress is evaluated after
    # DNAT at the server pod.
    egress {
      to {
        pod_selector {}
      }
      to {
        ip_block {
          cidr = var.service_cidr
        }
      }
    }
  }

  depends_on = [data.kubernetes_namespace_v1.ready]
}

# DNS on UDP and TCP 53, to the cluster's resolvers only.
#
# Same rule as argo-workflows' allow-egress-dns, for the same reason. Pods
# resolve through the kube-dns ClusterIP, and egress is judged before DNAT, so
# the Service CIDR is the peer that matters; the VPC CIDR covers the CoreDNS
# pod IPs and the VPC resolver. This used to admit 0.0.0.0/0, which let any pod
# here, the worker included, query an outside resolver directly and so carry
# data out over DNS (NIST 800-171 3.13.6, POA&M R-3.1.3d).
resource "kubernetes_network_policy_v1" "egress_dns" {
  metadata {
    name      = "allow-egress-dns"
    namespace = var.namespace
  }
  spec {
    pod_selector {}
    policy_types = ["Egress"]
    egress {
      ports {
        port     = "53"
        protocol = "UDP"
      }
      ports {
        port     = "53"
        protocol = "TCP"
      }
      to {
        ip_block {
          cidr = var.service_cidr
        }
      }
      to {
        ip_block {
          cidr = var.vpc_cidr
        }
      }
    }
  }

  depends_on = [data.kubernetes_namespace_v1.ready]
}

# HTTPS (443) to the cluster and to S3 in this region, and nowhere else. Every
# pod in the namespace gets this; the flow runs that need the internet also get
# allow-egress-internet-https below.
#
#   - Service CIDR: the kube-apiserver through `kubernetes.default` (the worker
#     creating flow-run Jobs, and gpu_drought listing pods).
#   - VPC CIDR: the API server's ENIs, and the internal ALB, which is where
#     oauth2-proxy reaches its OIDC issuer (Dex, behind the same ALB).
#   - The S3 gateway endpoint's managed prefix list, as in argo-workflows: S3
#     traffic leaves for S3's public ranges, and the prefix list is exactly the
#     ranges that route covers.
#
# Measured before this was narrowed (2026-12-25, CloudTrail for 12/24 and 90
# days of management events): the prefect-worker role's S3 calls all went
# through the gateway endpoint to `<bucket>.s3.<region>.amazonaws.com` (Pod
# Identity injects AWS_REGION, so even a region-less boto3 client stays
# regional). The only AWS calls it made through the NAT were Secrets Manager
# reads (152, 2026-10-06 to 12-01). The code adds SSM, CloudTrail and the
# Pricing API (see the exceptions below). In-cluster calls (prefect-server,
# Kubecost on 9090, argo-server on 2746) go to the Service CIDR on
# allow-intra-namespace, not here.
#
# Same KNOWN FAILURE MODE as argo-workflows: AWS occasionally adds ranges to the
# S3 prefix list, and until the next apply a pod whose S3 name resolves into a
# new range times out. Plan this module first if that happens.
data "aws_ec2_managed_prefix_list" "s3" {
  name = "com.amazonaws.${var.region}.s3"
}

locals {
  s3_prefix_cidrs = sort([for e in data.aws_ec2_managed_prefix_list.s3.entries : e.cidr])
}

resource "kubernetes_network_policy_v1" "egress_https" {
  metadata {
    name      = "allow-egress-https"
    namespace = var.namespace
  }
  spec {
    pod_selector {}
    policy_types = ["Egress"]
    egress {
      ports {
        port     = "443"
        protocol = "TCP"
      }
      to {
        ip_block {
          cidr = var.service_cidr
        }
      }
      to {
        ip_block {
          cidr = var.vpc_cidr
        }
      }
      dynamic "to" {
        for_each = local.s3_prefix_cidrs
        content {
          ip_block {
            cidr = to.value
          }
        }
      }
    }
  }

  depends_on = [data.kubernetes_namespace_v1.ready]
}

# Internet HTTPS for the only three deployments here that need it, selected by
# the deployment-name label the Prefect worker puts on every flow-run pod. The
# worker, the server, oauth2-proxy, first-level-queue-manager and
# metrics-compactor are held to allow-egress-https above.
#
#   cloudpipe-queue-manager  Globus Auth and Transfer (the live session gate),
#                            plus Secrets Manager and SSM, which have no
#                            interface endpoint here (POA&M P4-3) and so are
#                            reached through the NAT gateway.
#   kubecost-cost-scraper    The Pricing API (ec2_pricing, served from
#   kubecost-day1-refresh    us-east-1) for every scrape, and for the 02:00 run
#                            CloudTrail LookupEvents to capture instance
#                            launches. A blocked Pricing call is not an error:
#                            ondemand_hourly_usd() catches it and the node's
#                            counterfactual rate is silently NULL. So losing
#                            this exception shows up only in the data.
#
# None of these destinations has a stable address, so the rule is 0.0.0.0/0 on
# 443, bounded by the label. Anyone who can create a Prefect deployment can
# name it to claim the label; deployers are operators today. If that changes,
# select on something only the operator sets.
resource "kubernetes_network_policy_v1" "egress_internet_https" {
  for_each = {
    "queue-manager" = { "prefect.io/deployment-name" = "cloudpipe-queue-manager" }
    "cost-scraper"  = { "prefect.io/deployment-name" = "kubecost-cost-scraper" }
    "day1-refresh"  = { "prefect.io/deployment-name" = "kubecost-day1-refresh" }
  }

  metadata {
    name      = "allow-egress-internet-https-${each.key}"
    namespace = var.namespace
  }
  spec {
    pod_selector {
      match_labels = each.value
    }
    policy_types = ["Egress"]
    egress {
      ports {
        port     = "443"
        protocol = "TCP"
      }
      to {
        ip_block {
          cidr = "0.0.0.0/0"
        }
      }
    }
  }

  depends_on = [data.kubernetes_namespace_v1.ready]
}

# PostgreSQL egress to Prefect DB
resource "kubernetes_network_policy_v1" "egress_rds" {
  metadata {
    name      = "allow-egress-rds"
    namespace = var.namespace
  }
  spec {
    pod_selector {}
    policy_types = ["Egress"]
    egress {
      ports {
        port     = "5432"
        protocol = "TCP"
      }
      to {
        ip_block {
          cidr = var.vpc_cidr
        }
      }
    }
  }

  depends_on = [data.kubernetes_namespace_v1.ready]
}

# Allow egress to the EKS Pod Identity Agent (169.254.170.23:80).
#
# The worker and every flow-run pod it creates run as the prefect-worker service
# account (prefect/prefect.yaml sets service_account_name on all four
# deployments), which has a pod-identity association, so the webhook injects
# AWS_CONTAINER_CREDENTIALS_FULL_URI=http://169.254.170.23/v1/credentials. The
# agent is hostNetwork and exempt from policy, but this outbound hop is not.
# Without it the worker gets no AWS credentials and the cost scraper and queue
# manager both fail. IMDS (169.254.169.254) stays blocked.
resource "kubernetes_network_policy_v1" "egress_pod_identity" {
  metadata {
    name      = "allow-egress-pod-identity"
    namespace = var.namespace
  }
  spec {
    pod_selector {}
    policy_types = ["Egress"]
    egress {
      ports {
        port     = "80"
        protocol = "TCP"
      }
      to {
        ip_block {
          cidr = "169.254.170.23/32"
        }
      }
    }
  }

  depends_on = [data.kubernetes_namespace_v1.ready]
}

# Allow ingress to Prefect server (port 4200) from oauth2-proxy only.
# Direct VPC access is removed — all external traffic must flow through oauth2-proxy
# to enforce SSO authentication.
resource "kubernetes_network_policy_v1" "ingress_server" {
  metadata {
    name      = "allow-ingress-prefect-server"
    namespace = var.namespace
  }
  spec {
    pod_selector {
      match_labels = {
        "app.kubernetes.io/name" = "prefect-server"
      }
    }
    policy_types = ["Ingress"]
    ingress {
      ports {
        port     = "4200"
        protocol = "TCP"
      }
      from {
        pod_selector {
          match_labels = {
            "app.kubernetes.io/name" = "oauth2-proxy"
          }
        }
      }
    }
  }

  depends_on = [data.kubernetes_namespace_v1.ready]
}

# There is deliberately no prefect-server probe rule. One was added on the
# assumption that the kubelet's httpGet on 4200 needed an explicit allow from the
# node IP, and it was the one rule here that had to widen a restriction to do so:
# 4200 is both the probe port and the API port, so admitting the node IP meant
# admitting the VPC CIDR, which under the VPC CNI is every pod in the cluster.
#
# The 2026-10-08 enforcement window disproved the assumption — the kubelet's probe
# traffic is exempt from NetworkPolicy (see docs/operations.md → Enabling
# NetworkPolicy enforcement) — so the rule's whole remaining effect was to admit
# the VPC CIDR, and removing it closed the API to everything outside this
# namespace. Verified under enforcement on 2026-10-09: a pod in `default` times
# out against prefect-server:4200, a pod in `prefect` connects.
#
# Inside the namespace, note that allow-ingress-prefect-server is not the only
# rule in play: allow-intra-namespace admits every pod here on every port, which
# is what the worker and the flow-run pods it creates actually use to reach
# PREFECT_API_URL (http://prefect-server.prefect.svc.cluster.local:4200/api).
# So the oauth2-proxy pod_selector above is not the last word on who may reach
# 4200 — it governs only what crosses into this namespace, where the answer is
# now nothing. The API's basic auth (#636) is the control for in-namespace
# clients, and the ALB target group points at 4180, so SSO still fronts every
# path from outside the VPC.

# Allow ingress to oauth2-proxy (port 4180) from ALB ENIs.
resource "kubernetes_network_policy_v1" "ingress_oauth2_proxy" {
  metadata {
    name      = "allow-ingress-oauth2-proxy"
    namespace = var.namespace
  }
  spec {
    pod_selector {
      match_labels = {
        "app.kubernetes.io/name" = "oauth2-proxy"
      }
    }
    policy_types = ["Ingress"]
    ingress {
      ports {
        port     = "4180"
        protocol = "TCP"
      }
      from {
        ip_block {
          cidr = var.vpc_cidr
        }
      }
    }
  }

  depends_on = [data.kubernetes_namespace_v1.ready]
}
