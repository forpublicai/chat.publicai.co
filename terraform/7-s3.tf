
resource "aws_s3_bucket" "bucket" {
  bucket        = "${local.env}-${local.org}-bucket" #bucket names need to be unique across all of AWS
  force_destroy = local.env != "prod"                # destroy ucket on staging

  tags = {}
}

resource "aws_s3_bucket_public_access_block" "bucket" {
  bucket = aws_s3_bucket.bucket.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}


resource "aws_s3_bucket_ownership_controls" "bucket" {
  bucket = aws_s3_bucket.bucket.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "bucket" {
  bucket = aws_s3_bucket.bucket.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
    bucket_key_enabled = true
  }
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
          aws_s3_bucket.bucket.arn,
          "${aws_s3_bucket.bucket.arn}/*"
        ]
      }
    ]
  })
}

# Dedicated S3 bucket for Chatwoot ActiveStorage attachments
resource "aws_s3_bucket" "chatwoot" {
  bucket        = "${local.env}-${local.org}-chatwoot-attachments"
  force_destroy = local.env != "prod"

  tags = {
    Name        = "${local.env}-${local.org}-chatwoot-attachments"
    Environment = local.env
    Application = "chatwoot"
  }
}

resource "aws_s3_bucket_public_access_block" "chatwoot" {
  bucket = aws_s3_bucket.chatwoot.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "chatwoot" {
  bucket = aws_s3_bucket.chatwoot.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "chatwoot" {
  bucket = aws_s3_bucket.chatwoot.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
    bucket_key_enabled = true
  }
}

resource "aws_iam_policy" "chatwoot_s3_access" {
  name        = "${local.env}-chatwoot-s3-access-policy"
  description = "Permissions for Chatwoot pods to access dedicated ActiveStorage S3 bucket"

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
          aws_s3_bucket.chatwoot.arn,
          "${aws_s3_bucket.chatwoot.arn}/*"
        ]
      }
    ]
  })
}
