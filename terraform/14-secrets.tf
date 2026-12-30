# 1. AWS Secrets Manager Secret for Manual Configuration (LICENSE_KEY, WEBUI_SECRET_KEY, Google client credentials)
resource "aws_secretsmanager_secret" "open_webui_manual" {
  name                    = "${local.env}/${local.org}/open-webui/manual-secrets"
  description             = "Manually managed secrets for Open WebUI"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-open-webui-manual-secrets"
    Environment = local.env
  }
}

resource "aws_secretsmanager_secret_version" "open_webui_manual" {
  secret_id = aws_secretsmanager_secret.open_webui_manual.id
  secret_string = jsonencode({
    LICENSE_KEY          = "placeholder-replace-in-console"
    WEBUI_SECRET_KEY     = "placeholder-replace-in-console"
    GOOGLE_CLIENT_ID     = "placeholder-replace-in-console"
    GOOGLE_CLIENT_SECRET = "placeholder-replace-in-console"
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

# 2. AWS Secrets Manager Secret for Auto-Generated Configuration (DB, Redis, Cognito client credentials)
resource "aws_secretsmanager_secret" "open_webui_managed" {
  name                    = "${local.env}/${local.org}/open-webui/managed-secrets"
  description             = "Terraform managed secrets for Open WebUI"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-open-webui-managed-secrets"
    Environment = local.env
  }
}

resource "aws_secretsmanager_secret_version" "open_webui_managed" {
  secret_id = aws_secretsmanager_secret.open_webui_managed.id
  secret_string = jsonencode({
    DB_HOST                     = aws_rds_cluster.this.endpoint
    DB_PORT                     = "5432"
    DB_USER                     = "postgres"
    DB_PASSWORD_ARN             = aws_secretsmanager_secret.rds_password.arn
    REDIS_URL                   = "rediss://${aws_elasticache_serverless_cache.currentai_serverless_cache.endpoint[0].address}:${aws_elasticache_serverless_cache.currentai_serverless_cache.endpoint[0].port}"
    LAGO_REDIS_URL              = "rediss://${aws_elasticache_replication_group.non_cluster_cache.primary_endpoint_address}:${aws_elasticache_replication_group.non_cluster_cache.port}/2"
    LITELLM_REDIS_URL           = "rediss://${aws_elasticache_replication_group.non_cluster_cache.primary_endpoint_address}:${aws_elasticache_replication_group.non_cluster_cache.port}/1"
    LITELLM_REDIS_HOST          = aws_elasticache_replication_group.non_cluster_cache.primary_endpoint_address
    REDIS_HOST                  = aws_elasticache_serverless_cache.currentai_serverless_cache.endpoint[0].address
    OAUTH_CLIENT_ID             = aws_cognito_user_pool_client.publicai_app.id
    OAUTH_CLIENT_SECRET         = aws_cognito_user_pool_client.publicai_app.client_secret
    OPENID_PROVIDER_URL         = "https://cognito-idp.${local.region}.amazonaws.com/${aws_cognito_user_pool.this.id}/.well-known/openid-configuration"
    OPENID_REDIRECT_URI         = "https://chat.${local.domain}/oauth/oidc/callback"
    OPENID_END_SESSION_ENDPOINT = "https://auth.${local.domain}/logout?client_id=${aws_cognito_user_pool_client.publicai_app.id}&logout_uri=https://chat.${local.domain}/auth"
  })
}

# 2.5 AWS Secrets Manager Secret for LiteLLM Manual Configuration
resource "aws_secretsmanager_secret" "litellm_manual" {
  name                    = "${local.env}/${local.org}/litellm/manual-secrets"
  description             = "Manually managed secrets for LiteLLM"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-litellm-manual-secrets"
    Environment = local.env
  }
}

# ANy changes to these should be done manually in the console, no need to change here
resource "aws_secretsmanager_secret_version" "litellm_manual" {
  secret_id = aws_secretsmanager_secret.litellm_manual.id
  secret_string = jsonencode({
    LITELLM_MASTER_KEY = "placeholder-replace-in-console"
    LITELLM_SALT_KEY   = "placeholder-replace-in-console"
    VLLM_API_KEY_INTEL = "placeholder-replace-in-console"
    LAGO_API_KEY       = "placeholder-replace-in-console"
    CSCS_API_KEY       = "placeholder-replace-in-console"
    # Add more manually in the console.
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

# 2.6 AWS Secrets Manager Secret for Grafana Manual Configuration
resource "aws_secretsmanager_secret" "grafana" {
  name                    = "${local.env}/${local.org}/grafana/secrets"
  description             = "Manually managed secrets for Grafana"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-grafana-secrets"
    Environment = local.env
  }
}

resource "aws_secretsmanager_secret_version" "grafana" {
  secret_id = aws_secretsmanager_secret.grafana.id
  secret_string = jsonencode({
    admin-user     = "admin"
    admin-password = "placeholder-replace-in-console"
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

# 2.7 AWS Secrets Manager Secret for Prometheus Manual Configuration
resource "aws_secretsmanager_secret" "prometheus" {
  name                    = "${local.env}/${local.org}/prometheus/secrets"
  description             = "Manually managed secrets for Prometheus"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-prometheus-secrets"
    Environment = local.env
  }
}

resource "aws_secretsmanager_secret_version" "prometheus" {
  secret_id = aws_secretsmanager_secret.prometheus.id
  secret_string = jsonencode({
    admin-user     = "admin"
    admin-password = "placeholder-replace-in-console"
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

# 2.8 AWS Secrets Manager Secret for RDS Database Master Password
resource "aws_secretsmanager_secret" "rds_password" {
  name                    = "${local.env}/${local.org}/database/password"
  description             = "Manually managed database master password"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "rds_password" {
  secret_id = aws_secretsmanager_secret.rds_password.id
  secret_string = jsonencode({
    password = "placeholder-replace-in-console"
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

# 2.9 AWS Secrets Manager Secret for ArgoCD Notifications (Slack)
resource "aws_secretsmanager_secret" "argocd_notifications" {
  name                    = "${local.env}/${local.org}/argocd/notifications"
  description             = "Secrets for ArgoCD notifications (Slack webhook / token)"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-argocd-notifications"
    Environment = local.env
  }
}

resource "aws_secretsmanager_secret_version" "argocd_notifications" {
  secret_id = aws_secretsmanager_secret.argocd_notifications.id
  secret_string = jsonencode({
    slack-token    = "placeholder-replace-in-console"
    email-username = "placeholder-replace-in-console"
    email-password = "placeholder-replace-in-console"
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

# 3. IAM Role & Policy for External Secrets Operator (IRSA)
resource "aws_iam_role" "external_secrets_irsa" {
  name = "${local.env}-ExternalSecrets-IRSA-Role"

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
            "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:sub" = "system:serviceaccount:external-secrets:external-secrets"
            "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:aud" = "sts.amazonaws.com"
          }
        }
      }
    ]
  })

  tags = {
    Name        = "${local.env}-${local.org}-external-secrets-irsa-role"
    Environment = local.env
  }
}

# Data source for existing Agent Service secret
data "aws_secretsmanager_secret" "agent_service" {
  name = "/agent-service"
}

# AWS Secrets Manager Secret for ClickStack / HyperDX Configuration (pre-existing in AWS)
data "aws_secretsmanager_secret" "clickstack" {
  name = "${local.env}/${local.org}/clickstack/secrets"
}

# AWS Secrets Manager Secret for Listmonk Manual Configuration
resource "aws_secretsmanager_secret" "listmonk_manual" {
  name                    = "${local.env}/${local.org}/listmonk/manual-secrets"
  description             = "Manually managed secrets for Listmonk (admin credentials, API token, Auth0 M2M, AWS SES SMTP)"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-listmonk-manual-secrets"
    Environment = local.env
  }
}

resource "aws_secretsmanager_secret_version" "listmonk_manual" {
  secret_id = aws_secretsmanager_secret.listmonk_manual.id
  secret_string = jsonencode({
    LISTMONK_ADMIN_USER     = "admin"
    LISTMONK_ADMIN_PASSWORD = "placeholder-replace-in-console"
    LISTMONK_API_USER       = "listmonk-sync"
    LISTMONK_API_TOKEN      = "placeholder-replace-in-console"
    AUTH0_CLIENT_ID         = "placeholder-replace-in-console"
    AUTH0_CLIENT_SECRET     = "placeholder-replace-in-console"
    SMTP_USERNAME           = "placeholder-replace-in-console"
    SMTP_PASSWORD           = "placeholder-replace-in-console"
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

# AWS Secrets Manager Secret for Listmonk Terraform-Managed Configuration
resource "aws_secretsmanager_secret" "listmonk_managed" {
  name                    = "${local.env}/${local.org}/listmonk/managed-secrets"
  description             = "Terraform managed secrets for Listmonk (RDS endpoint, Cognito User Pool ID)"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-listmonk-managed-secrets"
    Environment = local.env
  }
}

resource "aws_secretsmanager_secret_version" "listmonk_managed" {
  secret_id = aws_secretsmanager_secret.listmonk_managed.id
  secret_string = jsonencode({
    DB_HOST              = aws_rds_cluster.this.endpoint
    DB_PORT              = "5432"
    DB_USER              = "postgres"
    COGNITO_USER_POOL_ID = aws_cognito_user_pool.this.id
    COGNITO_REGION       = local.region
  })
}

# AWS Secrets Manager Secret for Chatwoot Manual Configuration
resource "aws_secretsmanager_secret" "chatwoot_manual" {
  name                    = "${local.env}/${local.org}/chatwoot/manual-secrets"
  description             = "Manually managed secrets for Chatwoot (Rails secret key base, ActiveRecord encryption keys, AWS SES SMTP)"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-chatwoot-manual-secrets"
    Environment = local.env
    Application = "chatwoot"
  }
}

resource "aws_secretsmanager_secret_version" "chatwoot_manual" {
  secret_id = aws_secretsmanager_secret.chatwoot_manual.id
  secret_string = jsonencode({
    SECRET_KEY_BASE                              = "placeholder-replace-in-console"
    ACTIVE_RECORD_ENCRYPTION_PRIMARY_KEY         = "placeholder-replace-in-console"
    ACTIVE_RECORD_ENCRYPTION_DETERMINISTIC_KEY   = "placeholder-replace-in-console"
    ACTIVE_RECORD_ENCRYPTION_KEY_DERIVATION_SALT = "placeholder-replace-in-console"
    SMTP_USERNAME                                = "placeholder-replace-in-console"
    SMTP_PASSWORD                                = "placeholder-replace-in-console"
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

# AWS Secrets Manager Secret for Chatwoot Terraform-Managed Configuration
resource "aws_secretsmanager_secret" "chatwoot_managed" {
  name                    = "${local.env}/${local.org}/chatwoot/managed-secrets"
  description             = "Terraform managed secrets for Chatwoot (RDS endpoint, non-cluster Redis DB 3, S3 bucket)"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-chatwoot-managed-secrets"
    Environment = local.env
    Application = "chatwoot"
  }
}

resource "aws_secretsmanager_secret_version" "chatwoot_managed" {
  secret_id = aws_secretsmanager_secret.chatwoot_managed.id
  secret_string = jsonencode({
    DB_HOST        = aws_rds_cluster.this.endpoint
    DB_PORT        = "5432"
    DB_USER        = "postgres"
    REDIS_URL      = "rediss://${aws_elasticache_replication_group.non_cluster_cache.primary_endpoint_address}:${aws_elasticache_replication_group.non_cluster_cache.port}/3"
    S3_BUCKET_NAME = aws_s3_bucket.chatwoot.bucket
    AWS_REGION     = local.region
  })
}

data "aws_secretsmanager_secret" "router_aipotluck_org" {
  name = "/router-aipotluck-org"
}

data "aws_secretsmanager_secret" "pangolin" {
  name = "/pangolin"
}

resource "aws_iam_policy" "external_secrets_secretsmanager_access" {
  name        = "${local.env}-ExternalSecrets-SecretsManager-Policy"
  description = "Allows External Secrets Operator to retrieve open-webui secrets from AWS Secrets Manager"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "secretsmanager:GetSecretValue",
          "secretsmanager:DescribeSecret"
        ]
        Resource = [
          aws_secretsmanager_secret.open_webui_manual.arn,
          aws_secretsmanager_secret.open_webui_managed.arn,
          aws_secretsmanager_secret.litellm_manual.arn,
          aws_secretsmanager_secret.grafana.arn,
          aws_secretsmanager_secret.prometheus.arn,
          aws_secretsmanager_secret.rds_password.arn,
          aws_secretsmanager_secret.argocd_notifications.arn,
          data.aws_secretsmanager_secret.clickstack.arn,
          aws_secretsmanager_secret.listmonk_manual.arn,
          aws_secretsmanager_secret.listmonk_managed.arn,
          aws_secretsmanager_secret.chatwoot_manual.arn,
          aws_secretsmanager_secret.chatwoot_managed.arn,
          aws_secretsmanager_secret.phone_verify_manual.arn,
          data.aws_secretsmanager_secret.agent_service.arn,
          data.aws_secretsmanager_secret.router_aipotluck_org.arn,
          data.aws_secretsmanager_secret.pangolin.arn
        ]
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "external_secrets_secretsmanager" {
  role       = aws_iam_role.external_secrets_irsa.name
  policy_arn = aws_iam_policy.external_secrets_secretsmanager_access.arn
}
