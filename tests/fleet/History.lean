import HydraElasticityPostgres.Managed
import HydraSqlPostgres.Service
import HydraNixExecution.NativeResult

/- Only in the disposable history and evaluator-outage checks. Use the real managed
   claim/resolve/join/release transitions with a synthetic native worker
   result. No registry, cursor or settlement rows are written by hand. -/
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
  let [psql, file, request, operation, descriptor, drv, path] := args
    | throw (IO.userError "expected psql worker.json request operation descriptor drv path")
  let c : Worker ← IO.ofExcept ((Json.parse (← IO.FS.readFile file)).bind fromJson?)
  let fleet : Config := ⟨c.history, c.wireHistory, c.pool, c.resourceLimits, c.scope, c.claimants⟩
  let tx := (c.postgres.connection psql).transaction
  let pool ← Managed.reopen tx fleet c.claimant
  let actor ← IO.ofExcept (Agent.WorkerInstance.parse s!"fixture-{c.claimant}")
  let key : Completion.Key := ⟨← IO.ofExcept (fromJson? (.str request)), 0⟩
  let op : UInt64 ← IO.ofExcept (fromJson? (.str operation))
  let h : Agent.Control.DispatchHandle := ⟨key, ⟨op, c.claimant, 0, descriptor⟩⟩
  let result : Agent.NativeResult.Result := ⟨drv, "out", "local", "/nix/store", path, "fixture", 7⟩
  let binding := Json.mkObj [("request", toJson key.request), ("generation", toJson key.generation),
    ("claimant", toJson c.claimant), ("operation", toJson op), ("assignment", toJson h.dispatch.assignment),
    ("descriptor", toJson descriptor)]
  let bytes := (Json.mkObj [("binding", binding), ("version", toJson 2), ("result", toJson result),
    ("closureSha256", toJson (String.ofList (List.replicate 64 'a')))]).compress.toUTF8
  let some checked := Agent.NativeResult.read h bytes .named | throw (IO.userError "invalid fixture result")
  let some owner ← Managed.Election.acquire tx fleet 200 | throw (IO.userError "contested election")
  owner.ledger.reopen c.claimant actor
  owner.checkUsable
  let id : Agent.Recovery.ExecutionIdentity := ⟨"history-check", s!"claim-{request}"⟩
  let .acquired ← pool.claimAt (fleet.route c.claimant) actor key h.dispatch id
    | throw (IO.userError "claim refused")
  let .committed ← pool.store.resolve key c.claimant 0 (.succeeded checked.encode)
    | throw (IO.userError "resolution refused")
  let .claimed ← pool.journal.retire key h.dispatch | throw (IO.userError "retirement refused")
  let some journal := pool.journal.managed | throw (IO.userError "missing journal")
  unless ← journal.recordQuiet key h.dispatch ⟨id, "whole-action-joined"⟩ do
    throw (IO.userError "join refused")
  unless ← pool.store.release key 0 do throw (IO.userError "release refused")
  -- No listener survives this invocation. Close the idle gate under the
  -- same election so the next batch can use this as a cold placement.
  let state ← owner.ledger.observe c.claimant
  unless !state.charged && state.admitted == some actor do
    throw (IO.userError "expected the same released fixture worker")
  unless ← owner.ledger.closeIdle c.claimant state.generation do
    throw (IO.userError "fixture gate still open")
  owner.checkUsable
