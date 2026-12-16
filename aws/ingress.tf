resource "aws_lb" "hydra" {
  count                      = local.eks ? 0 : 1
  name                       = var.name
  internal                   = true
  load_balancer_type         = "application"
  security_groups            = [aws_security_group.role["alb"].id]
  subnets                    = values(local.private_subnet)
  drop_invalid_header_fields = true

  lifecycle {
    precondition {
      condition     = var.hydra_hostname != null && var.certificate_arn != null
      error_message = "EC2 frontend profiles require hydra_hostname and certificate_arn."
    }
  }
}

resource "aws_lb_target_group" "hydra" {
  count       = local.eks ? 0 : 1
  name        = var.name
  port        = 8080
  protocol    = "HTTP"
  target_type = "instance"
  vpc_id      = aws_vpc.hydra.id

  health_check {
    path    = "/api/v1/jobsets"
    matcher = "200"
  }
}

resource "aws_lb_target_group_attachment" "frontend" {
  for_each         = { for name, host in local.hosts : name => host if host.role == "frontend" }
  target_group_arn = aws_lb_target_group.hydra[0].arn
  target_id        = aws_instance.nixos[each.key].id
}

resource "aws_lb_listener" "https" {
  count             = local.eks ? 0 : 1
  load_balancer_arn = aws_lb.hydra[0].arn
  port              = 443
  protocol          = "HTTPS"
  certificate_arn   = var.certificate_arn
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.hydra[0].arn
  }
}

resource "aws_route53_zone" "hydra" {
  count = local.eks ? 0 : 1
  name  = var.hydra_hostname

  vpc {
    vpc_id = aws_vpc.hydra.id
  }
}

resource "aws_route53_record" "hydra" {
  count   = local.eks ? 0 : 1
  zone_id = aws_route53_zone.hydra[0].zone_id
  name    = aws_route53_zone.hydra[0].name
  type    = "A"

  alias {
    name                   = aws_lb.hydra[0].dns_name
    zone_id                = aws_lb.hydra[0].zone_id
    evaluate_target_health = true
  }
}
