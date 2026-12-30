# --- Phone Verification Gate (AWS End User Messaging SMS + DynamoDB + IRSA + Secrets) ---

resource "aws_dynamodb_table" "phone_verify" {
  name         = "${local.env}-${local.org}-phone-verify"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"

  attribute {
    name = "pk"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }

  server_side_encryption {
    enabled = true
  }

  tags = {
    Name        = "${local.env}-${local.org}-phone-verify"
    Environment = local.env
    Application = "phone-verify"
  }
}

resource "aws_pinpointsmsvoicev2_opt_out_list" "phone_verify" {
  name = "${local.env}-${local.org}-phone-verify-opt-out"

  tags = {
    Name        = "${local.env}-${local.org}-phone-verify-opt-out"
    Environment = local.env
    Application = "phone-verify"
  }
}

resource "aws_pinpointsmsvoicev2_configuration_set" "phone_verify" {
  name                 = "${local.env}-${local.org}-phone-verify-sms"
  default_message_type = "TRANSACTIONAL"

  tags = {
    Name        = "${local.env}-${local.org}-phone-verify-sms"
    Environment = local.env
    Application = "phone-verify"
  }
}

resource "aws_secretsmanager_secret" "phone_verify_manual" {
  name                    = "${local.env}/${local.org}/phone-verify/manual-secrets"
  description             = "Manually managed secrets for the Public AI phone verification gate (Turnstile keys, HMAC pepper, session secret, SMS origination identity)"
  recovery_window_in_days = 0

  tags = {
    Name        = "${local.env}-${local.org}-phone-verify-manual-secrets"
    Environment = local.env
    Application = "phone-verify"
  }
}

resource "aws_secretsmanager_secret_version" "phone_verify_manual" {
  secret_id = aws_secretsmanager_secret.phone_verify_manual.id
  secret_string = jsonencode({
    TURNSTILE_SITE_KEY       = "placeholder-replace-in-console"
    TURNSTILE_SECRET_KEY     = "placeholder-replace-in-console"
    PHONE_HASH_PEPPER        = "placeholder-replace-in-console"
    SESSION_SECRET           = "placeholder-replace-in-console"
    SMS_ORIGINATION_IDENTITY = "arn:aws:sms-voice:eu-central-2:901779868336:pool/pool-1943c74ed0454b6997d356e53093c90d"
  })

  lifecycle {
    ignore_changes = [secret_string]
  }
}

resource "aws_iam_role" "phone_verify_irsa" {
  name = "${local.env}-PhoneVerify-IRSA-Role"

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
            "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:sub" = "system:serviceaccount:chat:phone-verify-sa"
            "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:aud" = "sts.amazonaws.com"
          }
        }
      }
    ]
  })

  tags = {
    Name        = "${local.env}-${local.org}-phone-verify-irsa-role"
    Environment = local.env
    Application = "phone-verify"
  }
}

resource "aws_iam_policy" "phone_verify_access" {
  name        = "${local.env}-PhoneVerify-Access-Policy"
  description = "Least-privilege DynamoDB and AWS End User Messaging SMS permissions for phone-verify"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "DynamoDBPhoneVerifyTable"
        Effect = "Allow"
        Action = [
          "dynamodb:GetItem",
          "dynamodb:PutItem",
          "dynamodb:UpdateItem",
          "dynamodb:DeleteItem"
        ]
        Resource = [
          aws_dynamodb_table.phone_verify.arn
        ]
      },
      {
        Sid    = "EndUserMessagingSendOTP"
        Effect = "Allow"
        Action = [
          "sms-voice:SendTextMessage"
        ]
        Resource = [
          "arn:aws:sms-voice:${local.region}:${data.aws_caller_identity.current.account_id}:*"
        ]
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "phone_verify_access" {
  role       = aws_iam_role.phone_verify_irsa.name
  policy_arn = aws_iam_policy.phone_verify_access.arn
}

output "phone_verify_irsa_role_arn" {
  description = "IAM Role ARN for phone-verify ServiceAccount IRSA"
  value       = aws_iam_role.phone_verify_irsa.arn
}

output "phone_verify_dynamodb_table_name" {
  description = "DynamoDB table storing salted phone hashes, OTP challenges, and rate limits"
  value       = aws_dynamodb_table.phone_verify.name
}

output "phone_verify_sms_configuration_set_name" {
  description = "AWS End User Messaging SMS Configuration Set for transactional OTPs"
  value       = aws_pinpointsmsvoicev2_configuration_set.phone_verify.name
}

output "phone_verify_manual_secret_arn" {
  description = "AWS Secrets Manager ARN for phone-verify manual secrets"
  value       = aws_secretsmanager_secret.phone_verify_manual.arn
}
