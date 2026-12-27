# The actual operator inputs; independent expected projections are frozen in tests/baseline.
{ lib }:
{
  loadPools = (lib.importJSON ../../examples/eks-fleet/load.tfvars.json).builder_pools;
  freshPools = (lib.importJSON ../../examples/eks-fleet/example.tfvars.json).builder_pools;
}
