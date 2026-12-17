deployment                = "eks-fleet"
name                      = "hydra-eks-fleet"
eks_admin_principal_arn   = "arn:aws:iam::123456789012:role/example-operator"
eks_admin_cidrs           = ["192.0.2.10/32"]
fleet_keep_on_demand_warm = false
