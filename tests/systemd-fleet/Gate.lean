import HydraElasticityPostgres.Managed
import HydraSqlPostgres.Service

/- Completion-store probe only. Admission uses the packaged scheduler. -/
open Lean Hydra Hydra.Controller.WarmPool.Postgres

private structure Worker where
  postgres : Hydra.Sql.Postgres.ServiceTarget
  history : String
  wireHistory : String
  scope : String
  pool : String
  resourceLimits : Array Completion.ResourceReservation.Limit
  claimants : Array UInt64
  claimant : UInt64
  deriving FromJson

def main (args : List String) : IO Unit := do
  let psql :: file :: rest := args
    | throw (IO.userError "expected psql worker.json arguments")
  let c : Worker ← IO.ofExcept ((Json.parse (← IO.FS.readFile file)).bind fromJson?)
  let fleet : Config := ⟨c.history, c.wireHistory, c.pool, c.resourceLimits, c.scope, c.claimants⟩
  let tx := (c.postgres.connection psql).transaction
  if let ["late", req, gen, assignment] := rest then
    let key : Completion.Key := ⟨← IO.ofExcept (fromJson? (.str req)), ← IO.ofExcept (fromJson? (.str gen))⟩
    let some old := assignment.toNat? | throw (IO.userError "expected an assignment")
    let pool ← Managed.reopen tx fleet c.claimant
    for decision in [Completion.Evidenced.Decision.failed, .succeeded "late".toUTF8] do
      let result ← pool.store.resolve key c.claimant old decision
      unless result == .stale do
        throw (IO.userError s!"unexpected late completion result: {repr result}")
    return
  throw (IO.userError "expected late completion probe")
