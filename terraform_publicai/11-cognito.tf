data "aws_cognito_user_pool" "this" {
  user_pool_id = "eu-central-2_Q868jeWwT"
}

data "aws_cognito_user_pool_client" "publicai_app" {
  user_pool_id = data.aws_cognito_user_pool.this.id
  client_id    = "49dtipjdllj7l96qhlvo5r7mis"
}

# --- Cognito Managed Login v2 Branding ---
# Managed Login v2 requires a branding style per app client; without it Cognito
# serves HTTP 403 ("Login pages unavailable") on /login.
import {
  to = aws_cognito_managed_login_branding.publicai_app
  id = "eu-central-2_Q868jeWwT,e171936e-2f11-49d1-ac2b-fb57654dbd08"
}

resource "aws_cognito_managed_login_branding" "publicai_app" {
  user_pool_id = data.aws_cognito_user_pool.this.id
  client_id    = data.aws_cognito_user_pool_client.publicai_app.id

  settings = jsonencode(jsondecode(file("${path.module}/assets/cognito-managed-login-settings.json")))

  asset {
    category   = "FORM_LOGO"
    color_mode = "LIGHT"
    extension  = "PNG"
    bytes      = filebase64("${path.module}/assets/cognito-form-logo.png")
  }
}

# --- Cognito Pre Sign-Up Lambda Trigger (Disposable Domain Block + Real Email Verification) ---

data "archive_file" "pre_signup_zip" {
  type        = "zip"
  output_path = "${path.module}/pre_signup.zip"

  source {
    content  = <<EOF
const BLOCKED_EXACT_DOMAINS = new Set([
    "example.com",
    "example.org",
    "example.net",
    "test.com",
    "localhost",
    "invalid",
    "guerrillamail.com",
    "guerrillamail.net",
    "guerrillamail.org",
    "guerrillamail.biz",
    "guerrillamail.de",
    "guerrillamail.info",
    "guerrillamailblock.com",
    "sharklasers.com",
    "grr.la",
    "pokemail.net",
    "spam4.me",
    "mailinator.com",
    "maildrop.cc",
    "yopmail.com",
    "yopmail.fr",
    "yopmail.net",
    "10minutemail.com",
    "10minutemail.net",
    "tempmail.com",
    "temp-mail.org",
    "trashmail.com",
    "trashmail.net",
    "dispostable.com",
    "getnada.com",
    "mohmal.com",
    "throwawaymail.com",
    "euploading.com",
    "mailnesia.com",
    "mintemail.com",
    "mytemp.email",
    "tempail.com",
    "burnermail.io",
]);

const BLOCKED_DOMAIN_SUFFIXES = [
    ".example.com",
    ".example.org",
    ".example.net",
    ".guerrillamail.com",
    ".mailinator.com",
    ".yopmail.com",
];

exports.handler = async (event) => {
    // Do not interfere with federated IdP sign-ins (e.g., Google SSO) or admin-created users.
    if (event.triggerSource !== "PreSignUp_SignUp") {
        return event;
    }

    const rawEmail = event?.request?.userAttributes?.email;
    if (!rawEmail || typeof rawEmail !== "string") {
        throw new Error("A valid email address is required to sign up.");
    }

    const email = rawEmail.trim().toLowerCase();
    const parts = email.split("@");
    if (parts.length !== 2 || !parts[0] || !parts[1] || !parts[1].includes(".")) {
        throw new Error("A valid email address is required to sign up.");
    }

    const domain = parts[1];
    if (
        BLOCKED_EXACT_DOMAINS.has(domain) ||
        BLOCKED_DOMAIN_SUFFIXES.some((suffix) => domain.endsWith(suffix))
    ) {
        throw new Error(
            "Disposable or invalid email domains are not allowed. Please sign up with a valid email address."
        );
    }

    // Require real email verification via Cognito's configured SES verification link.
    event.response.autoConfirmUser = false;
    event.response.autoVerifyEmail = false;
    return event;
};
EOF
    filename = "index.js"
  }
}

resource "aws_iam_role" "pre_signup_lambda_role" {
  name = "${local.env}-${local.org}-pre-signup-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "pre_signup_lambda_logs" {
  role       = aws_iam_role.pre_signup_lambda_role.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_lambda_function" "pre_signup" {
  filename         = data.archive_file.pre_signup_zip.output_path
  source_code_hash = data.archive_file.pre_signup_zip.output_base64sha256
  function_name    = "${local.env}-${local.org}-cognito-pre-signup"
  role             = aws_iam_role.pre_signup_lambda_role.arn
  handler          = "index.handler"
  runtime          = "nodejs20.x"
}

resource "aws_lambda_permission" "cognito_pre_signup" {
  statement_id  = "AllowExecutionFromCognito"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.pre_signup.function_name
  principal     = "cognito-idp.amazonaws.com"
  source_arn    = data.aws_cognito_user_pool.this.arn
}

output "pre_signup_lambda_arn" {
  description = "ARN of the Pre-Sign-Up Lambda to attach to the Cognito User Pool"
  value       = aws_lambda_function.pre_signup.arn
}

# --- AWS WAF v2 for Cognito User Pool (Protects auth.publicai.co & Direct Cognito API) ---
# Cloudflare protects browser traffic once auth.publicai.co is proxied (orange cloud),
# while this regional WAF protects both Hosted UI traffic and direct calls to
# cognito-idp.eu-central-2.amazonaws.com (which bypass Cloudflare completely).

resource "aws_wafv2_web_acl" "cognito" {
  name        = "${local.env}-${local.org}-cognito-waf"
  description = "Rate limiting and IP reputation protection for the production Cognito User Pool"
  scope       = "REGIONAL"

  default_action {
    allow {}
  }

  # 1. Block known botnets, scanners, and malicious IPs via AWS Managed IP Reputation List.
  rule {
    name     = "aws-managed-ip-reputation"
    priority = 10

    override_action {
      none {}
    }

    statement {
      managed_rule_group_statement {
        name        = "AWSManagedRulesAmazonIpReputationList"
        vendor_name = "AWS"
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${local.env}-${local.org}-cognito-ip-reputation"
      sampled_requests_enabled   = true
    }
  }

  # 2. Strict unspoofable IP rate limit on direct Cognito API SignUp / ForgotPassword calls
  #    (cognito-idp.eu-central-2.amazonaws.com bypasses Cloudflare).
  rule {
    name     = "rate-limit-direct-cognito-api-signup"
    priority = 20

    action {
      block {}
    }

    statement {
      rate_based_statement {
        limit                 = 15
        evaluation_window_sec = 300
        aggregate_key_type    = "IP"

        scope_down_statement {
          or_statement {
            statement {
              byte_match_statement {
                search_string         = "AWSCognitoIdentityProviderService.SignUp"
                positional_constraint = "EXACTLY"
                field_to_match {
                  single_header {
                    name = "x-amz-target"
                  }
                }
                text_transformation {
                  priority = 0
                  type     = "NONE"
                }
              }
            }
            statement {
              byte_match_statement {
                search_string         = "AWSCognitoIdentityProviderService.ForgotPassword"
                positional_constraint = "EXACTLY"
                field_to_match {
                  single_header {
                    name = "x-amz-target"
                  }
                }
                text_transformation {
                  priority = 0
                  type     = "NONE"
                }
              }
            }
            statement {
              byte_match_statement {
                search_string         = "AWSCognitoIdentityProviderService.ResendConfirmationCode"
                positional_constraint = "EXACTLY"
                field_to_match {
                  single_header {
                    name = "x-amz-target"
                  }
                }
                text_transformation {
                  priority = 0
                  type     = "NONE"
                }
              }
            }
          }
        }
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${local.env}-${local.org}-cognito-rl-api-signup"
      sampled_requests_enabled   = true
    }
  }

  # 3. General unspoofable IP rate limit across all direct Cognito API targets.
  rule {
    name     = "rate-limit-direct-cognito-api-overall"
    priority = 30

    action {
      block {}
    }

    statement {
      rate_based_statement {
        limit                 = 100
        evaluation_window_sec = 300
        aggregate_key_type    = "IP"

        scope_down_statement {
          byte_match_statement {
            search_string         = "AWSCognitoIdentityProviderService."
            positional_constraint = "STARTS_WITH"
            field_to_match {
              single_header {
                name = "x-amz-target"
              }
            }
            text_transformation {
              priority = 0
              type     = "NONE"
            }
          }
        }
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${local.env}-${local.org}-cognito-rl-api-overall"
      sampled_requests_enabled   = true
    }
  }

  # 4. Hosted UI / Managed Login v2 signup & password-reset rate limit per real client IP
  #    (works both before and after enabling Cloudflare orange-cloud proxy on auth.publicai.co).
  rule {
    name     = "rate-limit-hosted-ui-signup"
    priority = 40

    action {
      block {}
    }

    statement {
      rate_based_statement {
        limit                 = 20
        evaluation_window_sec = 300
        aggregate_key_type    = "FORWARDED_IP"

        forwarded_ip_config {
          header_name       = "X-Forwarded-For"
          fallback_behavior = "MATCH"
        }

        scope_down_statement {
          or_statement {
            statement {
              byte_match_statement {
                search_string         = "/signup"
                positional_constraint = "STARTS_WITH"
                field_to_match {
                  uri_path {}
                }
                text_transformation {
                  priority = 0
                  type     = "LOWERCASE"
                }
              }
            }
            statement {
              byte_match_statement {
                search_string         = "/forgotpassword"
                positional_constraint = "STARTS_WITH"
                field_to_match {
                  uri_path {}
                }
                text_transformation {
                  priority = 0
                  type     = "LOWERCASE"
                }
              }
            }
          }
        }
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${local.env}-${local.org}-cognito-rl-ui-signup"
      sampled_requests_enabled   = true
    }
  }

  # 5. Overall Hosted UI rate limit per client IP (prevents login flood / credential stuffing).
  rule {
    name     = "rate-limit-hosted-ui-overall"
    priority = 50

    action {
      block {}
    }

    statement {
      rate_based_statement {
        limit                 = 150
        evaluation_window_sec = 300
        aggregate_key_type    = "FORWARDED_IP"

        forwarded_ip_config {
          header_name       = "X-Forwarded-For"
          fallback_behavior = "MATCH"
        }
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${local.env}-${local.org}-cognito-rl-ui-overall"
      sampled_requests_enabled   = true
    }
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = "${local.env}-${local.org}-cognito-waf"
    sampled_requests_enabled   = true
  }

  tags = {
    Name        = "${local.env}-${local.org}-cognito-waf"
    Environment = local.env
  }
}

resource "aws_wafv2_web_acl_association" "cognito" {
  resource_arn = data.aws_cognito_user_pool.this.arn
  web_acl_arn  = aws_wafv2_web_acl.cognito.arn
}

output "cognito_waf_web_acl_arn" {
  description = "ARN of the regional AWS WAF v2 Web ACL protecting the Cognito User Pool"
  value       = aws_wafv2_web_acl.cognito.arn
}

