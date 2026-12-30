terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = {
      source  = "registry.terraform.io/hashicorp/aws"
      version = ">= 6.0"
    }
  }
}

resource "aws_lb" "hydra" {
  name                       = var.name
  internal                   = true
  load_balancer_type         = "application"
  security_groups            = [var.security_group_id]
  subnets                    = var.private_subnet_ids
  drop_invalid_header_fields = true
}

# The ALB may only reach the filtered grouped ingress, never the raw gateway.
resource "aws_lb_target_group" "hydra" {
  name        = var.name
  port        = 8082
  protocol    = "HTTP"
  target_type = "instance"
  vpc_id      = var.vpc_id

  health_check {
    path    = "/api/v1/ready"
    matcher = "200"
  }
}

resource "aws_lb_target_group_attachment" "frontend" {
  for_each         = var.targets
  target_group_arn = aws_lb_target_group.hydra.arn
  target_id        = each.value
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.hydra.arn
  port              = 443
  protocol          = "HTTPS"
  certificate_arn   = var.certificate_arn
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.hydra.arn
  }
}

resource "aws_route53_zone" "hydra" {
  name = var.hydra_hostname

  vpc {
    vpc_id = var.vpc_id
  }
}

resource "aws_route53_record" "hydra" {
  zone_id = aws_route53_zone.hydra.zone_id
  name    = aws_route53_zone.hydra.name
  type    = "A"

  alias {
    name                   = aws_lb.hydra.dns_name
    zone_id                = aws_lb.hydra.zone_id
    evaluate_target_health = true
  }
}
