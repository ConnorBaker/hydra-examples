name                    = "hydra-eks-fleet"
eks_admin_principal_arn = "arn:aws:iam::123456789012:role/example-operator"
eks_admin_cidrs         = ["192.0.2.10/32"]

# Fresh fleet only. Never apply this sample to existing state; keep the
# original tooling and inputs for that installation. Omitting this setting
# selects paired routing instead of sharing eval-a for initial evaluations.
shared_evaluation = true

# Four builder slots, all cold at idle. Omitting builder_pools selects
# two slots, not the layout in this example.
builder_pools = {
  steady = {
    id           = 1, capacity_type = "ON_DEMAND", instance_types = ["m7i.xlarge"]
    worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0
  }
  burst = {
    id           = 2, capacity_type = "SPOT", instance_types = ["m7i.xlarge", "m7a.xlarge", "m6i.xlarge"]
    worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0
  }
}

# Fresh elastic profile: two larger always-on service nodes and the EKS
# metrics-server add-on. Check add-on availability and cost before planning.
# Do not use this file to change an existing fixed-size fleet.
service_instance_type = "c7i.4xlarge"
control_cpu_targets   = { gateway = 65, highs = 70, coordinator = 75 }
manage_metrics_server = true

# Further opt-in: requires independent HTTPS staging. Scale up only;
# low CPU does not authorize removing an evaluator that owns a producer.
# listener_cpu_targets = { eval-a = 55, eval-b = 70 }
