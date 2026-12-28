mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
}

variables {
  profile               = "managed-ec2"
  name                  = "validation"
  zones                 = { 0 = "us-east-2a", 1 = "us-east-2b" }
  private_subnet_ids    = { 0 = "subnet-00000000000000001", 1 = "subnet-00000000000000002" }
  vpc_cidr              = "10.42.0.0/16"
  vpc_id                = "vpc-00000000000000001"
  ssh_public_key        = "fixture"
  nixos_ami_id          = "ami-00000000000000001"
  service_instance_type = "m7i.large"
  cache_writer_policy   = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
}

run "reject_null_layout" {
  command = plan
  variables {
    static_fleet = null
  }
  expect_failures = [var.static_fleet]
}

run "reject_fixed_roles" {
  command = plan
  variables {
    static_fleet = {
      frontend  = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      execution = { count = 1, instance_type = "m7i.xlarge", disk_gib = 100 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "reject_coerced_count" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 3, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 4, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = "2", instance_type = "c7i.2xlarge", disk_gib = 200 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "reject_extra_field" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 3, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 4, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 2, instance_type = "c7i.2xlarge", disk_gib = 200, execution = true }
    }
  }
  expect_failures = [var.static_fleet]
}

run "direct_listeners" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 2, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 2, instance_type = "m7i.large", disk_gib = 64 }
    }
  }
  assert {
    condition = (
      length(aws_vpc_security_group_ingress_rule.role) == 9 &&
      aws_vpc_security_group_ingress_rule.role["evaluation"].from_port == 20060 &&
      aws_vpc_security_group_ingress_rule.role["evaluation"].to_port == 20060 &&
      alltrue([for rule in aws_vpc_security_group_ingress_rule.role : rule.from_port != 20061]) &&
      output.nodes.evaluator1.lane == "a" && output.nodes.evaluator1.ip == "10.42.0.50" &&
      output.nodes.evaluator2.lane == "b" && output.nodes.evaluator2.ip == "10.42.1.51"
    )
    error_message = "Direct evaluator listeners must preserve both addresses and their one shared ingress port."
  }
}

run "three_zone_pairs" {
  command = plan
  variables {
    profile            = "nixos-ha"
    zones              = { 0 = "us-east-2a", 1 = "us-east-2b", 2 = "us-east-2c" }
    private_subnet_ids = { 0 = "subnet-00000000000000001", 1 = "subnet-00000000000000002", 2 = "subnet-00000000000000003" }
    static_fleet = {
      control   = { count = 3, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 6, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 2, instance_type = "m7i.large", disk_gib = 64 }
    }
  }
  assert {
    condition = (
      toset(keys(output.control_instance_ids)) == toset(["control1", "control2", "control3"]) &&
      alltrue([for i in range(3) : (
        output.nodes["db${i + 1}"].ip == "10.42.${i}.30" &&
        output.nodes["db${i + 1}"].az == var.zones[tostring(i)] &&
        aws_instance.nixos["db${i + 1}"].instance_type == var.service_instance_type &&
        aws_instance.nixos["db${i + 1}"].root_block_device[0].encrypted &&
        !aws_instance.nixos["db${i + 1}"].root_block_device[0].delete_on_termination &&
        aws_instance.nixos["db${i + 1}"].root_block_device[0].volume_size == 32
      )])
    )
    error_message = "Only controls can receive ALB traffic; Patroni hosts retain separate encrypted disks in three AZs."
  }
  assert {
    condition = alltrue([for i, zone in [0, 1, 1, 2, 2, 0] : (
      output.nodes["evaluator${i + 1}"].lane == (i % 2 == 0 ? "a" : "b") &&
      output.nodes["evaluator${i + 1}"].az == var.zones[tostring(zone)] &&
      output.nodes["evaluator${i + 1}"].ip == "10.42.${zone}.${50 + i}"
    )])
    error_message = "Each journal must have a listener in each AZ with paired listeners in different AZs."
  }
}

run "maximum" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 4, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 8, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 32, instance_type = "m7i.xlarge", disk_gib = 1024 }
    }
  }
  assert {
    condition = alltrue([for role in [aws_iam_role.nixos, aws_iam_role.execution] :
      jsondecode(role.assume_role_policy) == {
        Version   = "2012-10-17"
        Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "ec2.amazonaws.com" } }]
      }
    ])
    error_message = "Only EC2 may assume either the host or cache writer role."
  }
  assert {
    condition = (
      length(output.nodes) == 44 && length(distinct([for n in values(output.nodes) : n.ip])) == 44 &&
      alltrue([for i, zone in [0, 1, 1, 0, 0, 1, 1, 0] : (
        output.nodes["evaluator${i + 1}"].lane == (i % 2 == 0 ? "a" : "b") &&
        output.nodes["evaluator${i + 1}"].az == var.zones[tostring(zone)] &&
        output.nodes["evaluator${i + 1}"].ip == "10.42.${zone}.${50 + i}"
      )]) &&
      alltrue([for name, node in output.nodes : (
        !aws_instance.nixos[name].associate_public_ip_address &&
        aws_instance.nixos[name].metadata_options[0].http_tokens == "required" &&
        aws_instance.nixos[name].metadata_options[0].http_put_response_hop_limit == 1 &&
        aws_instance.nixos[name].root_block_device[0].encrypted &&
        aws_instance.nixos[name].root_block_device[0].delete_on_termination &&
        aws_instance.nixos[name].root_block_device[0].volume_size == var.static_fleet[node.role].disk_gib &&
        aws_instance.nixos[name].instance_type == var.static_fleet[node.role].instance_type &&
        aws_instance.nixos[name].iam_instance_profile == (node.role == "worker" ? "validation-execution" : "validation-nixos")
      )]) &&
      length(aws_vpc_security_group_ingress_rule.role) == 10 &&
      alltrue([for key, port in { evaluation = 20060, evaluation_b = 20061 } : (
        aws_vpc_security_group_ingress_rule.role[key].ip_protocol == "tcp" &&
        aws_vpc_security_group_ingress_rule.role[key].from_port == port &&
        aws_vpc_security_group_ingress_rule.role[key].to_port == port
      )]) &&
      aws_vpc_security_group_ingress_rule.role["alb_http"].from_port == 8082 &&
      aws_vpc_security_group_egress_rule.alb.from_port == 8082 &&
      aws_vpc_security_group_egress_rule.alb.to_port == 8082 &&
      alltrue([for rule in aws_vpc_security_group_ingress_rule.role : rule.from_port != 8080]) &&
      aws_vpc_security_group_ingress_rule.role["staging"].from_port == 8081 &&
      aws_iam_role_policy.cache_writer.role == "validation-execution" &&
      aws_iam_role_policy_attachment.ssm.role == "validation-nixos" &&
      aws_iam_role_policy_attachment.execution_ssm.role == "validation-execution"
    )
    error_message = "Expected bounded private machines, per-role sizing, IMDSv2, SSM, worker-only publishing and staging."
  }
}

run "one_control" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 1, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 2, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 3, instance_type = "m7i.large", disk_gib = 64 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "missing_successor" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 1, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 3, instance_type = "m7i.large", disk_gib = 64 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "unpaired_listener" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 3, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 3, instance_type = "m7i.large", disk_gib = 64 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "too_many_listeners" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 10, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 3, instance_type = "m7i.large", disk_gib = 64 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "oversize" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 2, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 33, instance_type = "m7i.large", disk_gib = 64 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "fractional" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 2, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 2.5, instance_type = "m7i.large", disk_gib = 64 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "unsupported_type" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 2, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 3, instance_type = "t4g.small", disk_gib = 64 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "short_disk" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 2, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 3, instance_type = "m7i.xlarge", disk_gib = 16 }
    }
  }
  expect_failures = [var.static_fleet]
}

run "one_worker" {
  command = plan
  variables {
    static_fleet = {
      control   = { count = 2, instance_type = "m7i.large", disk_gib = 40 }
      evaluator = { count = 2, instance_type = "r7i.large", disk_gib = 64 }
      worker    = { count = 1, instance_type = "m7i.large", disk_gib = 64 }
    }
  }
  expect_failures = [var.static_fleet]
}
