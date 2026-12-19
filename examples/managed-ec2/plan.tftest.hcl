mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-2a", "us-east-2b"] }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"ec2.amazonaws.com\"},\"Action\":\"sts:AssumeRole\"}]}" }
  }
  mock_resource "aws_lb" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-2:123456789012:loadbalancer/app/mock/0000000000000000" }
  }
  mock_resource "aws_lb_target_group" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-2:123456789012:targetgroup/mock/0000000000000000" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-east-2:123456789012:function:mock" }
  }
  mock_resource "aws_sqs_queue" {
    defaults = { arn = "arn:aws:sqs:us-east-2:123456789012:mock" }
  }
  mock_resource "aws_db_instance" {
    defaults = {
      master_user_secret = [{
        secret_arn    = "arn:aws:secretsmanager:us-east-2:123456789012:secret:mock"
        secret_status = "active"
        kms_key_id    = "arn:aws:kms:us-east-2:123456789012:key/00000000-0000-0000-0000-000000000000"
      }]
    }
  }
}

run "managed_ec2" {
  command = plan
  variables {
    ssh_public_key  = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII3HyM8AJ1OFj0dHKk7aE93WlAsKTPOGn5kAhyxnoR8b fixture"
    nixos_ami_id    = "ami-00000000000000001"
    hydra_hostname  = "hydra.example.invalid"
    certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
  }

  assert {
    condition = (
      length(output.deployment.nodes) == 3 &&
      module.postgres.multi_az &&
      module.https_ingress.target_count == 2 &&
      module.binary_cache.protection.block_public_policy &&
      contains(aws_lambda_event_source_mapping.triggers.function_response_types, "ReportBatchItemFailures") &&
      aws_sqs_queue.triggers.visibility_timeout_seconds >= 6 * aws_lambda_function.delivery.timeout
    )
    error_message = "Expected Multi-AZ RDS, two ALB frontends, protected S3 cache, and retryable SQS/Lambda delivery."
  }
}
