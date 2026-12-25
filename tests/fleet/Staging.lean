import HydraStore.DerivationReplica

/- Exercise the two public staging steps used by the managed worker, without
   running a scheduler or a worker. The Nix fixture supplies one selection. -/
open Hydra.Evaluator Hydra.Store.DerivationReplica

def main (args : List String) : IO Unit := do
  let [nix, nixStore, cache, target, drv, output] := args
    | throw (IO.userError "expected nix nix-store cache target drv output")
  let endpoint (name selector : String) : Endpoint :=
    ⟨⟨nixStore, selector⟩, ⟨name, "hydra-staging-check", "/nix/store"⟩⟩
  let job : Iets.Job := ⟨drv, #[("out", some output)]⟩
  let request ← IO.ofExcept (DerivationEvidence.request "/nix/store" job "out")
  let source := endpoint "staging" cache
  let worker := endpoint "worker" target
  importPreloadedSignatures nix source worker request
  let receipt ← stageAdvertised nix source worker request
  IO.println receipt.root.path
