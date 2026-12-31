# IAM Role for Listmonk User Sync CronJob (IRSA - read-only Cognito ListUsers)

resource "aws_iam_role" "listmonk_sync_irsa" {
  name = "${local.env}-ListmonkSync-IRSA-Role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Principal = {
          Federated = aws_iam_openid_connect_provider.eks.arn
        }
        Action = "sts:AssumeRoleWithWebIdentity"
        Condition = {
          StringEquals = {
            "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:sub" = "system:serviceaccount:listmonk:listmonk-sync-sa"
            "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:aud" = "sts.amazonaws.com"
          }
        }
      },
      {
        Sid    = "AllowEKSPodIdentity"
        Effect = "Allow"
        Principal = {
          Service = "pods.eks.amazonaws.com"
        }
        Action = [
          "sts:AssumeRole",
          "sts:TagSession"
        ]
      }
    ]
  })

  tags = {
    Name        = "${local.env}-${local.org}-listmonk-sync-irsa-role"
    Environment = local.env
  }
}

resource "aws_iam_policy" "listmonk_cognito_readonly" {
  name        = "${local.env}-ListmonkSync-CognitoReadOnly-Policy"
  description = "Allows Listmonk user sync CronJob to list verified users in Cognito"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CognitoListUsers"
        Effect = "Allow"
        Action = [
          "cognito-idp:ListUsers"
        ]
        Resource = [
          data.aws_cognito_user_pool.this.arn
        ]
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "listmonk_cognito_readonly" {
  role       = aws_iam_role.listmonk_sync_irsa.name
  policy_arn = aws_iam_policy.listmonk_cognito_readonly.arn
}

output "listmonk_sync_irsa_role_arn" {
  description = "IAM Role ARN for Listmonk user sync CronJob IRSA"
  value       = aws_iam_role.listmonk_sync_irsa.arn
}
