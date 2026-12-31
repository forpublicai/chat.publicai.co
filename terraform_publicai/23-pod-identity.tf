# EKS Pod Identity Associations for prod application workloads.
# Replaces OIDC IRSA so pods no longer require a Kubernetes API ServiceAccount JWT
# (`automountServiceAccountToken: false`).

data "aws_iam_role" "litellm_pod_identity" {
  name = "AmazonEKS_LiteLLM_Role"
}

data "aws_iam_role" "lago_pod_identity" {
  name = "Lago-IRSA-Role"
}

import {
  to = aws_eks_pod_identity_association.openwebui
  id = "prod-main-cluster,a-cowdhen6pl5orbr4z"
}

resource "aws_eks_pod_identity_association" "openwebui" {
  cluster_name    = aws_eks_cluster.eks.name
  namespace       = "chat"
  service_account = "openwebui-sa"
  role_arn        = aws_iam_role.openwebui_irsa.arn
}

import {
  to = aws_eks_pod_identity_association.litellm
  id = "prod-main-cluster,a-i7ie5jha4rfwkeiex"
}

resource "aws_eks_pod_identity_association" "litellm" {
  cluster_name    = aws_eks_cluster.eks.name
  namespace       = "platform"
  service_account = "litellm-sa"
  role_arn        = data.aws_iam_role.litellm_pod_identity.arn
}

import {
  to = aws_eks_pod_identity_association.lago
  id = "prod-main-cluster,a-9axotidfzwqnslvyc"
}

resource "aws_eks_pod_identity_association" "lago" {
  cluster_name    = aws_eks_cluster.eks.name
  namespace       = "platform"
  service_account = "platform-serviceaccount"
  role_arn        = data.aws_iam_role.lago_pod_identity.arn
}

import {
  to = aws_eks_pod_identity_association.listmonk_sync
  id = "prod-main-cluster,a-57lehoctytjed8v7e"
}

resource "aws_eks_pod_identity_association" "listmonk_sync" {
  cluster_name    = aws_eks_cluster.eks.name
  namespace       = "listmonk"
  service_account = "listmonk-sync-sa"
  role_arn        = aws_iam_role.listmonk_sync_irsa.arn
}
