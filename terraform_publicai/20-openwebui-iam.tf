# IAM Role for OpenWebUI (EKS Pod Identity)

resource "aws_iam_role" "openwebui_irsa" {
  name = "${local.env}-OpenWebUI-IRSA-Role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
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
    Name        = "${local.env}-${local.org}-openwebui-irsa-role"
    Environment = local.env
  }
}

resource "aws_iam_role_policy_attachment" "openwebui_s3" {
  role       = aws_iam_role.openwebui_irsa.name
  policy_arn = aws_iam_policy.openwebui_s3_access.arn
}

output "openwebui_irsa_role_arn" {
  description = "IAM Role ARN for OpenWebUI IRSA"
  value       = aws_iam_role.openwebui_irsa.arn
}

