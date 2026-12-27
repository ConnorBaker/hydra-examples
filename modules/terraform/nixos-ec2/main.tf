terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = {
      source  = "registry.terraform.io/hashicorp/aws"
      version = ">= 6.0"
    }
  }
}

variable "name" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "private_subnet_ids" {
  type = map(string)
}

variable "ssh_public_key" {
  type = string
}

variable "nixos_ami_id" {
  type    = string
  default = null
}

variable "nixos_ami_name" {
  type    = string
  default = "nixos/26.11*"
}

variable "service_instance_type" {
  description = "Used only by the three nixos-ha database hosts."
  type        = string
  default     = "m7i.large"
}

variable "cache_writer_policy" {
  type = string
}

data "aws_partition" "current" {}

data "aws_ami" "nixos" {
  count       = var.nixos_ami_id == null ? 1 : 0
  owners      = ["427812963091"]
  most_recent = true

  filter {
    name   = "name"
    values = [var.nixos_ami_name]
  }
  filter {
    name   = "architecture"
    values = ["x86_64"]
  }
  filter {
    name   = "root-device-type"
    values = ["ebs"]
  }
  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_security_group" "role" {
  for_each    = local.groups
  name        = "${var.name}-${each.key}"
  description = "Hydra ${each.key} traffic"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_egress_rule" "private" {
  for_each          = setsubtract(local.groups, ["alb", "delivery"])
  security_group_id = aws_security_group.role[each.key].id
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_ingress_rule" "role" {
  for_each                     = local.traffic
  security_group_id            = aws_security_group.role[each.value.to].id
  referenced_security_group_id = aws_security_group.role[each.value.from].id
  ip_protocol                  = "tcp"
  from_port                    = each.value.port
  to_port                      = each.value.port
}

resource "aws_vpc_security_group_egress_rule" "alb" {
  security_group_id            = aws_security_group.role["alb"].id
  referenced_security_group_id = aws_security_group.role["control"].id
  ip_protocol                  = "tcp"
  from_port                    = local.traffic.alb_http.port
  to_port                      = local.traffic.alb_http.port
}

resource "aws_iam_role" "nixos" {
  name               = "${var.name}-nixos"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "ssm" {
  role       = aws_iam_role.nixos.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "nixos" {
  name = "${var.name}-nixos"
  role = aws_iam_role.nixos.name
}

# The grouped workers publish with this role. Preserve its resource address
# and the name bound by the cache writer policy and instance profile.
resource "aws_iam_role" "execution" {
  name               = "${var.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "execution_ssm" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy" "cache_writer" {
  name   = "nix-cache"
  role   = aws_iam_role.execution.name
  policy = var.cache_writer_policy
}

resource "aws_iam_instance_profile" "execution" {
  name = "${var.name}-execution"
  role = aws_iam_role.execution.name
}

resource "aws_key_pair" "operator" {
  key_name   = var.name
  public_key = trimspace(var.ssh_public_key)

  lifecycle {
    precondition {
      condition     = trimspace(var.ssh_public_key) != ""
      error_message = "Set ssh_public_key for the NixOS EC2 hosts."
    }
  }
}

resource "aws_instance" "nixos" {
  for_each                    = local.hosts
  ami                         = var.nixos_ami_id == null ? data.aws_ami.nixos[0].id : var.nixos_ami_id
  instance_type               = local.policies[each.key].instance_type
  subnet_id                   = var.private_subnet_ids[each.value.az]
  private_ip                  = each.value.address
  associate_public_ip_address = false
  vpc_security_group_ids      = [aws_security_group.role[each.value.role].id]
  key_name                    = aws_key_pair.operator.key_name
  iam_instance_profile        = local.policies[each.key].publisher ? aws_iam_instance_profile.execution.name : aws_iam_instance_profile.nixos.name
  monitoring                  = true

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    encrypted             = true
    volume_type           = "gp3"
    volume_size           = local.policies[each.key].disk_gib
    delete_on_termination = local.policies[each.key].disposable
  }

  lifecycle {
    ignore_changes = [ami]
  }

  tags        = { Name = "${var.name}-${each.key}" }
  volume_tags = { Name = "${var.name}-${each.key}-root" }
  depends_on  = [aws_iam_role_policy_attachment.ssm, aws_iam_role_policy_attachment.execution_ssm, aws_iam_role_policy.cache_writer]
}

output "security_group_ids" {
  value = { for k, sg in aws_security_group.role : k => sg.id }
}

output "control_instance_ids" {
  value = { for name, host in local.hosts : name => aws_instance.nixos[name].id if host.role == "control" }
}

# Report the image used at launch, not the changing AMI discovery result.
output "ami" {
  value = one(distinct([for host in aws_instance.nixos : host.ami]))
}

output "nodes" {
  value = {
    for name, host in local.hosts : name => merge({
      role        = host.role
      ip          = host.address
      az          = var.zones[host.az]
      instance_id = aws_instance.nixos[name].id
      root_volume = aws_instance.nixos[name].root_block_device[0].volume_id
      },
      host.role == "evaluator" ? { lane = local.slots[name].index % 2 == 0 ? "a" : "b" } : {},
    host.role == "worker" ? { slot = lookup({ worker1 = "worker-a", worker2 = "worker-b" }, name, "slot-${name}") } : {})
  }
}
