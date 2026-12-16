mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = {
      names = ["us-east-2a", "us-east-2b", "us-east-2c"]
    }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"ec2.amazonaws.com\"},\"Action\":\"sts:AssumeRole\"}]}"
    }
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

variables {
  ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII3HyM8AJ1OFj0dHKk7aE93WlAsKTPOGn5kAhyxnoR8b fixture"
  nixos_ami_id   = "ami-00000000000000001"
}

run "nixos_ha" {
  command = plan
  variables {
    deployment      = "nixos-ha"
    hydra_hostname  = "hydra.example.invalid"
    certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
  }

  assert {
    condition = (
      length(aws_instance.nixos) == 6 &&
      length(aws_nat_gateway.az) == 3 &&
      length(aws_lb_target_group_attachment.frontend) == 2 &&
      length(aws_db_instance.hydra) == 0 &&
      output.deployment.writer == "writer.hydra.internal"
    )
    error_message = "Expected the private three-AZ Patroni fleet and two ALB targets."
  }
}

run "eks" {
  command = plan
  variables {
    deployment              = "eks"
    eks_admin_principal_arn = "arn:aws:iam::123456789012:role/operator"
  }

  assert {
    condition = (
      length(aws_instance.nixos) == 1 &&
      length(aws_eks_node_group.hydra) == 2 &&
      length(aws_lb.hydra) == 0 &&
      aws_db_instance.hydra[0].multi_az &&
      aws_eks_cluster.hydra[0].vpc_config[0].endpoint_private_access &&
      !aws_eks_cluster.hydra[0].vpc_config[0].endpoint_public_access
    )
    error_message = "Expected EKS node groups in two AZs, a private Kubernetes API, and Multi-AZ RDS."
  }
}

run "managed" {
  command = plan
  variables {
    deployment      = "managed"
    hydra_hostname  = "hydra.example.invalid"
    certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"
  }

  assert {
    condition = (
      length(aws_instance.nixos) == 3 &&
      length(aws_eks_cluster.hydra) == 0 &&
      aws_db_instance.hydra[0].multi_az &&
      contains(aws_lambda_event_source_mapping.triggers[0].function_response_types, "ReportBatchItemFailures") &&
      aws_sqs_queue.triggers[0].visibility_timeout_seconds >= 6 * aws_lambda_function.delivery[0].timeout
    )
    error_message = "Expected a Multi-AZ database and retryable SQS delivery with per-message failures."
  }
}
