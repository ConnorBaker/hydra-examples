data "aws_ami" "nixos" {
  count       = !local.fleet && var.nixos_ami_id == null ? 1 : 0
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

data "aws_partition" "current" {}

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "nixos" {
  count              = local.fleet ? 0 : 1
  name               = "${var.name}-nixos"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "ssm" {
  count      = local.fleet ? 0 : 1
  role       = aws_iam_role.nixos[0].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "nixos" {
  count = local.fleet ? 0 : 1
  name  = "${var.name}-nixos"
  role  = aws_iam_role.nixos[0].name
}

resource "aws_iam_role" "execution" {
  count              = local.fleet ? 0 : 1
  name               = "${var.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "execution_ssm" {
  count      = local.fleet ? 0 : 1
  role       = aws_iam_role.execution[0].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "execution" {
  count = local.fleet ? 0 : 1
  name  = "${var.name}-execution"
  role  = aws_iam_role.execution[0].name
}

resource "aws_key_pair" "operator" {
  count      = local.fleet ? 0 : 1
  key_name   = var.name
  public_key = trimspace(var.ssh_public_key)

  lifecycle {
    precondition {
      condition     = trimspace(var.ssh_public_key) != ""
      error_message = "Set ssh_public_key for the NixOS EC2 hosts."
    }
  }
}

locals {
  hosts = local.fleet ? {} : merge(
    { execution = { role = "execution", az = "0", address = "10.42.0.20" } },
    local.eks ? {} : {
      front1 = { role = "frontend", az = "0", address = "10.42.0.21" }
      front2 = { role = "frontend", az = "1", address = "10.42.1.21" }
    },
    local.patroni ? {
      db1 = { role = "database", az = "0", address = "10.42.0.30" }
      db2 = { role = "database", az = "1", address = "10.42.1.30" }
      db3 = { role = "database", az = "2", address = "10.42.2.30" }
    } : {}
  )
}

resource "aws_instance" "nixos" {
  for_each                    = local.hosts
  ami                         = var.nixos_ami_id == null ? data.aws_ami.nixos[0].id : var.nixos_ami_id
  instance_type               = each.value.role == "execution" ? var.execution_instance_type : var.service_instance_type
  subnet_id                   = local.private_subnet[each.value.az]
  private_ip                  = each.value.address
  associate_public_ip_address = false
  vpc_security_group_ids      = [aws_security_group.role[each.value.role].id]
  key_name                    = aws_key_pair.operator[0].key_name
  iam_instance_profile        = each.value.role == "execution" ? aws_iam_instance_profile.execution[0].name : aws_iam_instance_profile.nixos[0].name
  monitoring                  = true

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    encrypted             = true
    volume_type           = "gp3"
    volume_size           = each.value.role == "execution" ? var.execution_disk_gib : 32
    delete_on_termination = each.value.role == "frontend"
  }

  lifecycle {
    # Instances use fixed IPs and hold on-disk identities. Roll new AMIs
    # through the documented operator procedure.
    ignore_changes = [ami]
  }

  tags = { Name = "${var.name}-${each.key}" }
  volume_tags = {
    Name = "${var.name}-${each.key}-root"
  }
  depends_on = [aws_iam_role_policy_attachment.ssm, aws_iam_role_policy_attachment.execution_ssm, aws_iam_role_policy.cache_writer]
}
