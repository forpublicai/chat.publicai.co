output "wildcard_certificate_arn" {
  value       = aws_acm_certificate_validation.wildcard.certificate_arn
  description = "ARN of the wildcard ACM certificate for EKS ALB Ingresses"
}

output "listmonk_sync_irsa_role_arn" {
  value       = aws_iam_role.listmonk_sync_irsa.arn
  description = "IAM Role ARN for Listmonk user sync CronJob IRSA"
}
