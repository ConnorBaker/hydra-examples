name            = "hydra-managed"
hydra_hostname  = "managed.example.invalid"
certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"

# Fresh deployment only. Use separate state, network, storage and name.
# Omit shared_evaluation on existing installations; also set static_fleet = null
# on a fixed deployment. Never switch routing on a live history.
# Both jobsets start on journal A. Journal B is for authorized successors only.
shared_evaluation = true

# Three controllers: two with always-on services, one with overflow processes.
# Four evaluators: two listeners in different AZs for each protected journal.
static_fleet = {
  control   = { count = 3, instance_type = "m7i.large", disk_gib = 40 }
  evaluator = { count = 4, instance_type = "r7i.large", disk_gib = 64 }
  worker    = { count = 2, instance_type = "c7i.2xlarge", disk_gib = 200 }
}
# No ALB targets until admission and a local canary are verified.
# fleet_history = "..." # 64 lowercase hex digits from the operator, never a Git SHA
warm_workers = 1 # Minimum running builders once the operator loop is enabled.
