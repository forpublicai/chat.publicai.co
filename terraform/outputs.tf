output "wildcard_certificate_arn" {
  value       = aws_acm_certificate_validation.wildcard.certificate_arn
  description = "ARN of the wildcard ACM certificate for EKS ALB Ingresses"
}

output "listmonk_sync_irsa_role_arn" {
  value       = aws_iam_role.listmonk_sync_irsa.arn
  description = "IAM Role ARN for Listmonk user sync CronJob IRSA"
}

output "chatwoot_irsa_role_arn" {
  value       = aws_iam_role.chatwoot_irsa.arn
  description = "IAM Role ARN for Chatwoot S3 ActiveStorage IRSA"
}

output "chatwoot_s3_bucket_name" {
  value       = aws_s3_bucket.chatwoot.bucket
  description = "Dedicated S3 bucket name for Chatwoot attachments"
}
