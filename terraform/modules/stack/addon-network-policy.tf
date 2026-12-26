################################################################################
# Kubernetes NetworkPolicy — the add-on namespaces
# NIST 800-171 3.13.6 (deny by default, allow by exception); POA&M P3-18
#
# argo-workflows, prefect, kube-system and argocd carry their own policies
# (modules/argo-workflows, modules/prefect, kube-system-network-policy.tf,
# argocd.tf). Every other namespace that runs pods had none, so its pods could
# reach anything, and VPC CNI strict mode (vpc_cni_strict_mode) could not be
# turned on: strict mode denies every pod that no policy selects.
#
# This file gives each of those namespaces a default-deny and the allows its
# workloads need, measured on 2026-12-25 against the live cluster and the
# charts' configuration:
#
#   every namespace   DNS to the cluster's resolvers, and 443 to the Service
#                     CIDR and the VPC CIDR (the API server, its ENIs, and the
#                     internal ALB, where Dex lives).
#   pod identity      80 to the EKS Pod Identity Agent, for the namespaces whose
#                     service accounts have an association.
#   AWS APIs          443 to 0.0.0.0/0 for the controllers that call AWS, which
#                     has no interface endpoints for them here (POA&M P4-3), so
#                     their calls leave through the NAT gateway and have no
#                     stable address.
#   webhooks          the API server reaches three fail-closed admission
#                     webhooks (cert-manager, external-secrets, the AWS load
#                     balancer controller) and the Prometheus operator's. The
#                     control plane's ENIs sit in the cluster subnets, so the
#                     peer is the VPC CIDR. Blocking one of these makes every
#                     matching create or update in the cluster fail.
#   the rest          named below, per namespace.
#
# Host-network pods are not subject to NetworkPolicy, so the GuardDuty agent
# (amazon-guardduty) and Kubecost's network-costs DaemonSet need nothing here.
# Kubelet probes are exempt as well (verified 2026-10-09, docs/operations.md).
#
# A peer of the VPC CIDR admits every pod in the cluster, because the VPC CNI
# gives pods VPC addresses. The webhook and ALB rules accept that, as
# kube-system's CoreDNS metrics rule does: TLS and each UI's own login are the
# controls behind them.
#
# Gated on crds_available, which install.sh sets once ArgoCD has synced, so on a
# fresh install the namespaces exist before Terraform writes into them.
# external-dns is deployed only when the UIs are published, so its policies are
# too.
################################################################################

locals {
  addon_np_namespaces = var.crds_available ? toset(concat(
    [
      "aws-ebs-csi-driver",
      "aws-load-balancer-controller",
      "cert-manager",
      "cloudflared",
      "external-secrets",
      "grafana",
      "kubecost",
      "nvidia-device-plugin",
      "prometheus",
      "reloader",
    ],
    local.publish_uis ? ["external-dns"] : [],
  )) : toset([])

  # Namespaces whose service accounts have a pod-identity association
  # (aws eks list-pod-identity-associations, 2026-12-25).
  addon_np_pod_identity = setintersection(local.addon_np_namespaces, toset([
    "aws-ebs-csi-driver",
    "aws-load-balancer-controller",
    "cert-manager",
    "external-dns",
    "external-secrets",
    "grafana",
    "kubecost",
  ]))

  # Namespaces whose pods talk to each other: grafana and its image renderer,
  # Kubecost's components, and Prometheus scraping its own operator and
  # kube-state-metrics.
  addon_np_intra_namespace = setintersection(local.addon_np_namespaces, toset([
    "grafana",
    "kubecost",
    "prometheus",
  ]))

  # Internet 443 for the whole namespace: each has one workload, or every
  # workload in it calls AWS.
  #   aws-load-balancer-controller  ELB, EC2, ACM, WAF and Shield
  #   external-dns                  Route 53
  #   kubecost                      Athena, Amazon Managed Prometheus, the Pricing
  #                                 API (S3 goes through the gateway endpoint, which
  #                                 is a public range too)
  addon_np_internet_https_namespace = setintersection(local.addon_np_namespaces, toset([
    "aws-load-balancer-controller",
    "external-dns",
    "kubecost",
  ]))

  # Internet 443 for one workload, by label.
  #   ebs-csi-controller  EC2 (CreateVolume, AttachVolume); the node plugin
  #                       does not call AWS
  #   external-secrets    Secrets Manager; its webhook and cert controller do not
  #   grafana             Athena, and the plugin registry for
  #                       grafana-athena-datasource at startup; not the renderer
  addon_np_internet_https_pod = {
    for ns, sel in {
      "aws-ebs-csi-driver" = { key = "app", value = "ebs-csi-controller" }
      "external-secrets"   = { key = "app.kubernetes.io/name", value = "external-secrets" }
      "grafana"            = { key = "app.kubernetes.io/name", value = "grafana" }
    } : ns => sel if contains(local.addon_np_namespaces, ns)
  }

  # Admission webhooks the API server calls, by the pod port the Service targets.
  addon_np_webhooks = {
    for ns, w in {
      "aws-load-balancer-controller" = { key = "app.kubernetes.io/name", value = "aws-load-balancer-controller", port = "9443" }
      "cert-manager"                 = { key = "app.kubernetes.io/name", value = "webhook", port = "10250" }
      "external-secrets"             = { key = "app.kubernetes.io/name", value = "external-secrets-webhook", port = "10250" }
      "prometheus"                   = { key = "app", value = "kube-prometheus-stack-operator", port = "10250" }
    } : ns => w if contains(local.addon_np_namespaces, ns)
  }

  # UIs behind the internal ALB (target-type ip), by the pod port the target
  # group uses. Kubecost's frontend is also what Prefect's cost scrapes call
  # (kubecost-frontend.kubecost.svc:9090); their pod IPs are in the VPC CIDR.
  addon_np_alb_targets = {
    for ns, t in {
      "grafana"  = { key = "app.kubernetes.io/name", value = "grafana", port = "3000" }
      "kubecost" = { key = "app.kubernetes.io/name", value = "frontend", port = "9090" }
    } : ns => t if contains(local.addon_np_namespaces, ns)
  }
}

# ------------------------------------------------------------------------------
# Every namespace
# ------------------------------------------------------------------------------

resource "kubernetes_network_policy_v1" "addon_default_deny" {
  for_each = local.addon_np_namespaces

  metadata {
    name      = "default-deny-all"
    namespace = each.value
  }
  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
  }

  depends_on = [module.eks]
}

# DNS through kube-dns. Egress is judged before kube-proxy's DNAT, so the
# ClusterIP (Service CIDR) is the peer that matters; the VPC CIDR covers the
# CoreDNS pod IPs and the VPC resolver.
resource "kubernetes_network_policy_v1" "addon_egress_dns" {
  for_each = local.addon_np_namespaces

  metadata {
    name      = "allow-egress-dns"
    namespace = each.value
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
          cidr = module.eks.cluster_service_cidr
        }
      }
      to {
        ip_block {
          cidr = var.vpc_cidr
        }
      }
    }
  }

  depends_on = [module.eks]
}

# 443 inside the cluster and the VPC: the API server through `kubernetes.default`
# (Service CIDR) and its ENIs (VPC CIDR), and the internal ALB. Every controller
# here watches the API; Grafana reaches Dex on the ALB; cloudflared forwards
# WARP traffic to the API server and the ALB.
resource "kubernetes_network_policy_v1" "addon_egress_cluster_https" {
  for_each = local.addon_np_namespaces

  metadata {
    name      = "allow-egress-cluster-https"
    namespace = each.value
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
          cidr = module.eks.cluster_service_cidr
        }
      }
      to {
        ip_block {
          cidr = var.vpc_cidr
        }
      }
    }
  }

  depends_on = [module.eks]
}

# The EKS Pod Identity Agent (169.254.170.23:80). The agent is hostNetwork, but
# this outbound hop is subject to policy; without it these service accounts get
# no AWS credentials. IMDS (169.254.169.254) stays blocked except below.
resource "kubernetes_network_policy_v1" "addon_egress_pod_identity" {
  for_each = local.addon_np_pod_identity

  metadata {
    name      = "allow-egress-pod-identity"
    namespace = each.value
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

  depends_on = [module.eks]
}

# Intra-namespace traffic, both ways. The egress side also admits the Service
# CIDR on every port, because a pod dialling a Service is judged against its
# ClusterIP: Grafana reaches Prometheus (prometheus.svc:9090) and its renderer
# that way. The destination's ingress rules stay the gate.
resource "kubernetes_network_policy_v1" "addon_intra_namespace" {
  for_each = local.addon_np_intra_namespace

  metadata {
    name      = "allow-intra-namespace"
    namespace = each.value
  }
  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
    ingress {
      from {
        pod_selector {}
      }
    }
    egress {
      to {
        pod_selector {}
      }
      to {
        ip_block {
          cidr = module.eks.cluster_service_cidr
        }
      }
    }
  }

  depends_on = [module.eks]
}

# ------------------------------------------------------------------------------
# AWS APIs and other internet destinations (allow by exception)
# ------------------------------------------------------------------------------

resource "kubernetes_network_policy_v1" "addon_egress_internet_https_namespace" {
  for_each = local.addon_np_internet_https_namespace

  metadata {
    name      = "allow-egress-internet-https"
    namespace = each.value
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
          cidr = "0.0.0.0/0"
        }
      }
    }
  }

  depends_on = [module.eks]
}

resource "kubernetes_network_policy_v1" "addon_egress_internet_https_pod" {
  for_each = local.addon_np_internet_https_pod

  metadata {
    name      = "allow-egress-internet-https"
    namespace = each.key
  }
  spec {
    pod_selector {
      match_labels = { (each.value.key) = each.value.value }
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

  depends_on = [module.eks]
}

# cloudflared holds the tunnel open to Cloudflare's edge on 7844 (QUIC over UDP,
# or HTTP/2 over TCP as the fallback), and keeps 443 for Cloudflare's API. It
# runs with --no-autoupdate. This is the operators' only way in, so the rule
# admits the edge broadly rather than by Cloudflare's published ranges, which
# would fail closed when they change. Break-glass if it ever does: the public
# endpoint (docs/operations.md).
resource "kubernetes_network_policy_v1" "addon_cloudflared_egress_edge" {
  count = contains(local.addon_np_namespaces, "cloudflared") ? 1 : 0

  metadata {
    name      = "allow-egress-cloudflare-edge"
    namespace = "cloudflared"
  }
  spec {
    pod_selector {}
    policy_types = ["Egress"]
    egress {
      ports {
        port     = "7844"
        protocol = "UDP"
      }
      ports {
        port     = "7844"
        protocol = "TCP"
      }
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

  depends_on = [module.eks]
}

# The tunnel's origins are the private subnets on 443 and 80 (cloudflare.tf,
# private_services): the API server, and the internal ALB with its HTTP-to-HTTPS
# redirect listener. 443 is in allow-egress-cluster-https; this adds 80.
resource "kubernetes_network_policy_v1" "addon_cloudflared_egress_origins_http" {
  count = contains(local.addon_np_namespaces, "cloudflared") ? 1 : 0

  metadata {
    name      = "allow-egress-origins-http"
    namespace = "cloudflared"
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
          cidr = var.vpc_cidr
        }
      }
    }
  }

  depends_on = [module.eks]
}

# The EBS CSI node plugin reads its instance metadata from IMDS at startup
# ("Retrieved metadata from IMDS", 2026-12-24). The controller does not.
resource "kubernetes_network_policy_v1" "addon_ebs_csi_node_egress_imds" {
  count = contains(local.addon_np_namespaces, "aws-ebs-csi-driver") ? 1 : 0

  metadata {
    name      = "allow-egress-imds"
    namespace = "aws-ebs-csi-driver"
  }
  spec {
    pod_selector {
      match_labels = { app = "ebs-csi-node" }
    }
    policy_types = ["Egress"]
    egress {
      ports {
        port     = "80"
        protocol = "TCP"
      }
      to {
        ip_block {
          cidr = "169.254.169.254/32"
        }
      }
    }
  }

  depends_on = [module.eks]
}

# ------------------------------------------------------------------------------
# Inside the VPC
# ------------------------------------------------------------------------------

# Prometheus scrapes targets on node IPs (kubelet 10250), pod IPs (CoreDNS,
# Karpenter, the Argo controller) and the API server, on whatever port each
# ServiceMonitor names. All of them are inside the VPC or the Service CIDR.
resource "kubernetes_network_policy_v1" "addon_prometheus_egress_scrape" {
  count = contains(local.addon_np_namespaces, "prometheus") ? 1 : 0

  metadata {
    name      = "allow-egress-scrape"
    namespace = "prometheus"
  }
  spec {
    pod_selector {
      match_labels = { "app.kubernetes.io/name" = "prometheus" }
    }
    policy_types = ["Egress"]
    egress {
      to {
        ip_block {
          cidr = var.vpc_cidr
        }
      }
      to {
        ip_block {
          cidr = module.eks.cluster_service_cidr
        }
      }
    }
  }

  depends_on = [module.eks]
}

# Grafana's Prometheus data source (prometheus-kube-prometheus-prometheus.
# prometheus.svc:9090).
resource "kubernetes_network_policy_v1" "addon_prometheus_ingress_grafana" {
  count = contains(local.addon_np_namespaces, "prometheus") ? 1 : 0

  metadata {
    name      = "allow-ingress-grafana"
    namespace = "prometheus"
  }
  spec {
    pod_selector {
      match_labels = { "app.kubernetes.io/name" = "prometheus" }
    }
    policy_types = ["Ingress"]
    ingress {
      ports {
        port     = "9090"
        protocol = "TCP"
      }
      from {
        namespace_selector {
          match_labels = { "kubernetes.io/metadata.name" = "grafana" }
        }
      }
    }
  }

  depends_on = [module.eks]
}

# Kubecost's agents read the network-costs DaemonSet (hostNetwork, so on node
# IPs, port 3001) and node metrics. Those are node addresses, which no pod
# selector matches, so the peer is the VPC CIDR.
resource "kubernetes_network_policy_v1" "addon_kubecost_egress_vpc" {
  count = contains(local.addon_np_namespaces, "kubecost") ? 1 : 0

  metadata {
    name      = "allow-egress-vpc"
    namespace = "kubecost"
  }
  spec {
    pod_selector {}
    policy_types = ["Egress"]
    egress {
      to {
        ip_block {
          cidr = var.vpc_cidr
        }
      }
    }
  }

  depends_on = [module.eks]
}

# ------------------------------------------------------------------------------
# Ingress from the control plane and the ALB
# ------------------------------------------------------------------------------

resource "kubernetes_network_policy_v1" "addon_ingress_webhook" {
  for_each = local.addon_np_webhooks

  metadata {
    name      = "allow-ingress-webhook"
    namespace = each.key
  }
  spec {
    pod_selector {
      match_labels = { (each.value.key) = each.value.value }
    }
    policy_types = ["Ingress"]
    ingress {
      ports {
        port     = each.value.port
        protocol = "TCP"
      }
      from {
        ip_block {
          cidr = var.vpc_cidr
        }
      }
    }
  }

  depends_on = [module.eks]
}

resource "kubernetes_network_policy_v1" "addon_ingress_alb" {
  for_each = local.addon_np_alb_targets

  metadata {
    name      = "allow-ingress-alb"
    namespace = each.key
  }
  spec {
    pod_selector {
      match_labels = { (each.value.key) = each.value.value }
    }
    policy_types = ["Ingress"]
    ingress {
      ports {
        port     = each.value.port
        protocol = "TCP"
      }
      from {
        ip_block {
          cidr = var.vpc_cidr
        }
      }
    }
  }

  depends_on = [module.eks]
}
