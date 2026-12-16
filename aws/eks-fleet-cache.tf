resource "aws_s3_bucket" "fleet_cache" {
  count         = local.fleet ? 1 : 0
  bucket_prefix = "${var.name}-cache-"
}

resource "aws_vpc_endpoint" "fleet_s3" {
  count             = local.fleet ? 1 : 0
  vpc_id            = aws_vpc.hydra.id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [for table in aws_route_table.private : table.id]
}

resource "aws_s3_bucket_public_access_block" "fleet_cache" {
  count                   = local.fleet ? 1 : 0
  bucket                  = aws_s3_bucket.fleet_cache[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "fleet_cache" {
  count  = local.fleet ? 1 : 0
  bucket = aws_s3_bucket.fleet_cache[0].id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "fleet_cache" {
  count  = local.fleet ? 1 : 0
  bucket = aws_s3_bucket.fleet_cache[0].id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_policy" "fleet_cache" {
  count  = local.fleet ? 1 : 0
  bucket = aws_s3_bucket.fleet_cache[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.fleet_cache[0].arn, "${aws_s3_bucket.fleet_cache[0].arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

resource "aws_iam_role_policy" "fleet_cache" {
  count = local.fleet ? 1 : 0
  name  = "nix-cache"
  role  = aws_iam_role.fleet["cache"].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:GetBucketLocation", "s3:ListBucket", "s3:ListBucketMultipartUploads"]
        Resource = aws_s3_bucket.fleet_cache[0].arn
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
        Resource = "${aws_s3_bucket.fleet_cache[0].arn}/*"
      }
    ]
  })
}

resource "aws_eks_pod_identity_association" "fleet_cache" {
  count           = local.fleet ? 1 : 0
  cluster_name    = aws_eks_cluster.hydra[0].name
  namespace       = local.fleet_roles["cache"].namespace
  service_account = local.fleet_roles["cache"].account
  role_arn        = aws_iam_role.fleet["cache"].arn

  depends_on = [aws_eks_addon.pod_identity, aws_iam_role_policy.fleet_cache]
}
