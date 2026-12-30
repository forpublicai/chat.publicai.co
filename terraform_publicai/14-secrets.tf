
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
    DB_HOST                     = data.aws_rds_cluster.this.endpoint
    DB_PORT                     = "5432"
    DB_USER                     = "postgres"
    DB_PASSWORD_ARN             = aws_secretsmanager_secret.rds_password.arn
    REDIS_URL                   = "rediss://${data.aws_elasticache_serverless_cache.publicai_serverless_cache.endpoint.address}:${data.aws_elasticache_serverless_cache.publicai_serverless_cache.endpoint.port}"
    LAGO_REDIS_URL              = "rediss://${data.aws_elasticache_replication_group.non_cluster_cache.primary_endpoint_address}:${data.aws_elasticache_replication_group.non_cluster_cache.port}/2"
    LITELLM_REDIS_URL           = "rediss://${data.aws_elasticache_replication_group.non_cluster_cache.primary_endpoint_address}:${data.aws_elasticache_replication_group.non_cluster_cache.port}/1"
    LITELLM_REDIS_HOST          = data.aws_elasticache_replication_group.non_cluster_cache.primary_endpoint_address
    REDIS_HOST                  = data.aws_elasticache_serverless_cache.publicai_serverless_cache.endpoint.address
    OAUTH_CLIENT_ID             = data.aws_cognito_user_pool_client.publicai_app.id
    OAUTH_CLIENT_SECRET         = data.aws_cognito_user_pool_client.publicai_app.client_secret
    OPENID_PROVIDER_URL         = "https://cognito-idp.${local.region}.amazonaws.com/${data.aws_cognito_user_pool.this.id}/.well-known/openid-configuration"
    OPENID_REDIRECT_URI         = "https://chat.${local.domain}/oauth/oidc/callback"
    OPENID_END_SESSION_ENDPOINT = "https://auth.${local.domain}/logout?client_id=${data.aws_cognito_user_pool_client.publicai_app.id}&logout_uri=https://chat.${local.domain}/auth"
  })
}

resource "aws_secretsmanager_secret" "litellm_manual" {
  name                    = "${local.env}/${local.org}/litellm/manual-secrets"
  description             = "Manually managed secrets for LiteLLM"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-litellm-manual-secrets"
    Environment = local.env
  }
}

resource "aws_secretsmanager_secret_version" "litellm_manual" {
  secret_id = aws_secretsmanager_secret.litellm_manual.id
  secret_string = jsonencode({
    LITELLM_MASTER_KEY = "placeholder-replace-in-console"
    LITELLM_SALT_KEY   = "placeholder-replace-in-console"
    VLLM_API_KEY_INTEL = "placeholder-replace-in-console"
    LAGO_API_KEY       = "placeholder-replace-in-console"
    CSCS_API_KEY       = "placeholder-replace-in-console"
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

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

resource "aws_secretsmanager_secret" "lago_manual" {
  name                    = "${local.env}/${local.org}/lago/manual-secrets"
  description             = "Manually managed encryption keys and secrets for Lago"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-lago-manual-secrets"
    Environment = local.env
  }
}

resource "aws_secretsmanager_secret_version" "lago_manual" {
  secret_id = aws_secretsmanager_secret.lago_manual.id
  secret_string = jsonencode({
    LAGO_ENCRYPTION_PRIMARY_KEY         = "placeholder-replace-in-console"
    LAGO_ENCRYPTION_DETERMINISTIC_KEY   = "placeholder-replace-in-console"
    LAGO_ENCRYPTION_KEY_DERIVATION_SALT = "placeholder-replace-in-console"
    LAGO_SECRET_KEY_BASE                = "placeholder-replace-in-console"
    LAGO_RSA_PRIVATE_KEY                = "placeholder-replace-in-console"
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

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
    DB_HOST              = data.aws_rds_cluster.this.endpoint
    DB_PORT              = "5432"
    DB_USER              = "postgres"
    COGNITO_USER_POOL_ID = data.aws_cognito_user_pool.this.id
    COGNITO_REGION       = local.region
  })
}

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

resource "aws_iam_policy" "external_secrets_secretsmanager_access" {
  name        = "${local.env}-ExternalSecrets-SecretsManager-Policy"
  description = "Allows External Secrets Operator to retrieve secrets from AWS Secrets Manager"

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
          aws_secretsmanager_secret.phone_verify_manual.arn,
          "arn:aws:secretsmanager:${local.region}:${data.aws_caller_identity.current.account_id}:secret:${local.env}/${local.org}/*"
        ]
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "external_secrets_secretsmanager" {
  role       = aws_iam_role.external_secrets_irsa.name
  policy_arn = aws_iam_policy.external_secrets_secretsmanager_access.arn
}
