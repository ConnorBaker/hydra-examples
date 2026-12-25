import HydraQueuePostgres.Reconciler.Runtime
import HydraQueuePostgres.NamedEvaluationMaterialization.Successor.Settlement

/- The old-ledger upgrade fixture only. Never copy DDL or issue a synthetic
   retirement to populate the schema on a lane without any transfers. -/
open Lean Hydra.Controller.NamedEvaluationMaterialization.Postgres
open Hydra.Controller.NamedEvaluationMaterialization.Postgres.Reconciler

def main (args : List String) : IO Unit := do
  let [psql, file] := args | throw (IO.userError "expected psql and standalone roster configuration")
  let cfg : ReconcilerConfig ← IO.ofExcept ((Json.parse (← IO.FS.readFile file)).bind fromJson?)
  let c := cfg.managedWarmQueue
  let scope := (toJson (cfg.project, cfg.jobset)).compress
  let e ← openLedger psql c.evaluator #[scope] .ordinary
  let d ← openLedger psql c.destination #[] .managedWarm
  let link : ManagedWarm.GroupLink := ⟨e, d, ⟨c.wireHistory, c.scope⟩, c.rule⟩
  Successor.Settlement.installRetirement link
