import HydraElasticityPostgres.Managed
import HydraSqlPostgres.Service

/- Disposable PostgreSQL fixture only. Reservation-only rollback probe against the
   worker configuration derived from the ORIGINAL installation. Do not
   use this to expand the pool: only --expand-group updates both lanes. -/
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
  unless rest == ["reserve"] do throw (IO.userError "expected reserve")
  let pool ← Managed.reopen tx fleet c.claimant
  pool.store.reserve ⟨42, 0⟩
