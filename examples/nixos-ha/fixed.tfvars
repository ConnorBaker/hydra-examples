name            = "hydra-nixos-ha"
hydra_hostname  = "nixos-ha.example.invalid"
certificate_arn = "arn:aws:acm:us-east-2:123456789012:certificate/00000000-0000-0000-0000-000000000000"

# Compatibility only. Never apply a different layout to this state.
static_fleet = null
