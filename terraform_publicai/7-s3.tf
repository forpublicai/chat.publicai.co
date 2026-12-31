data "aws_s3_bucket" "bucket" {
  bucket = "publicai-bucket"
}

resource "aws_iam_policy" "s3_access" {
  name        = "${local.env}-s3-access-policy"
  description = "Permissions for pods to access S3 bucket"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:PutObject",
          "s3:GetObject",
          "s3:DeleteObject",
          "s3:AbortMultipartUpload",
          "s3:ListBucket"
        ]
        Resource = [
          data.aws_s3_bucket.bucket.arn,
          "${data.aws_s3_bucket.bucket.arn}/*"
        ]
      }
    ]
  })
}

# Least-privilege S3 policy for OpenWebUI: strictly scoped to the uploads/ prefix so
# OpenWebUI cannot list or read Lago invoice PDFs (bucket root), models/, or weights/.
resource "aws_iam_policy" "openwebui_s3_access" {
  name        = "${local.env}-openwebui-s3-uploads-policy"
  description = "Least-privilege S3 permissions for OpenWebUI pods (uploads/ prefix only)"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "OpenWebUIListUploadsPrefix"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = [data.aws_s3_bucket.bucket.arn]
        Condition = {
          StringLike = {
            "s3:prefix" = [
              "uploads",
              "uploads/*"
            ]
          }
        }
      },
      {
        Sid    = "OpenWebUIUploadsObjectAccess"
        Effect = "Allow"
        Action = [
          "s3:PutObject",
          "s3:GetObject",
          "s3:DeleteObject",
          "s3:AbortMultipartUpload"
        ]
        Resource = ["${data.aws_s3_bucket.bucket.arn}/uploads/*"]
      }
    ]
  })
}

# Dedicated S3 server access logs bucket for publicai-bucket forensic auditability
resource "aws_s3_bucket" "s3_access_logs" {
  bucket = "${local.env}-${local.org}-s3-access-logs"

  tags = {
    Name        = "${local.env}-${local.org}-s3-access-logs"
    Environment = local.env
    Purpose     = "s3-access-logs"
  }
}

resource "aws_s3_bucket_public_access_block" "s3_access_logs" {
  bucket = aws_s3_bucket.s3_access_logs.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "s3_access_logs" {
  bucket = aws_s3_bucket.s3_access_logs.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "s3_access_logs" {
  bucket = aws_s3_bucket.s3_access_logs.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "s3_access_logs" {
  bucket = aws_s3_bucket.s3_access_logs.id

  rule {
    id     = "expire-s3-access-logs-90d"
    status = "Enabled"

    filter {}

    expiration {
      days = 90
    }
  }
}

resource "aws_s3_bucket_policy" "s3_access_logs" {
  bucket = aws_s3_bucket.s3_access_logs.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "S3ServerAccessLogsDelivery"
        Effect = "Allow"
        Principal = {
          Service = "logging.s3.amazonaws.com"
        }
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.s3_access_logs.arn}/publicai-bucket/*"
        Condition = {
          ArnLike = {
            "aws:SourceArn" = data.aws_s3_bucket.bucket.arn
          }
          StringEquals = {
            "aws:SourceAccount" = data.aws_caller_identity.current.account_id
          }
        }
      }
    ]
  })
}

resource "aws_s3_bucket_logging" "publicai_bucket" {
  bucket = data.aws_s3_bucket.bucket.id

  target_bucket = aws_s3_bucket.s3_access_logs.id
  target_prefix = "publicai-bucket/"

  depends_on = [aws_s3_bucket_policy.s3_access_logs]
}
