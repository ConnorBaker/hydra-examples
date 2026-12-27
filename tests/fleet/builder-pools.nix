# Shared OpenTofu-shaped test inputs. The fresh example and the initial
# expansion roster keep the same pool IDs and cold policy as the load test.
{ lib }:
let
  loadPools = (lib.importJSON ../../examples/eks-fleet/load.tfvars.json).builder_pools;
in
{
  inherit loadPools;
  freshPools = lib.mapAttrs (
    _: pool:
    pool
    // {
      worker_slots = 2;
      max_nodes = 2;
    }
  ) loadPools;
}
