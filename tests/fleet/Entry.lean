import HydraElasticityPostgres.Managed
import HydraSqlPostgres.Service

/- Disposable PostgreSQL fixture. Exercise the exact entry decision, not an
   executor: no worker, route advertisement, artifact or termination proof. -/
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
  if args == ["--check"] then return
  let psql :: file :: request :: operation :: descriptor :: mode :: extra := args
    | throw (IO.userError "expected psql worker.json request operation descriptor mode")
  unless (mode == "fence-fixture" && extra.length == 1) || (mode != "fence-fixture" && extra.isEmpty) do
    throw (IO.userError "wrong fixture arguments")
  let c : Worker ← IO.ofExcept ((Json.parse (← IO.FS.readFile file)).bind fromJson?)
  let fleet : Config := ⟨c.history, c.wireHistory, c.pool, c.resourceLimits, c.scope, c.claimants⟩
  let tx := (c.postgres.connection psql).transaction
  let pool ← Managed.reopen tx fleet c.claimant
  let actor ← IO.ofExcept (Agent.WorkerInstance.parse s!"fixture-{c.claimant}")
  let route := fleet.route c.claimant
  let key : Completion.Key := ⟨← IO.ofExcept (fromJson? (.str request)), 0⟩
  let op : UInt64 ← IO.ofExcept (fromJson? (.str operation))
  let handle : Agent.Control.DispatchHandle := ⟨key, ⟨op, c.claimant, 0, descriptor⟩⟩
  let occurrence : Agent.Recovery.ExecutionIdentity := ⟨"lab-boundary", s!"entry-{request}"⟩
  let claim := pool.claimAt route actor key handle.dispatch occurrence
  let entry := pool.readLaunchableAt route actor key handle.dispatch occurrence
  match mode with
  | "admit" =>
    let .refused ← claim | throw (IO.userError "closed gate authorized entry")
    let some scaler ← Managed.Election.acquire tx fleet 200
      | throw (IO.userError "contested fixture election")
    let state ← scaler.ledger.observe c.claimant
    unless state.charged && state.admitted.isNone do throw (IO.userError "expected charged cold slot")
    scaler.ledger.reopen c.claimant actor
    scaler.checkUsable
  | "cold" =>
    let some owner ← Managed.Election.acquire tx fleet 200
      | throw (IO.userError "contested fixture election")
    let state ← owner.ledger.observe c.claimant
    unless !state.charged && state.admitted == some actor do
      throw (IO.userError "fixture did not release")
    unless ← owner.ledger.closeIdle c.claimant state.generation do
      throw (IO.userError "idle fixture did not close")
    owner.checkUsable
  | "claim" =>
    let .acquired ← claim | throw (IO.userError "expected first admission")
  | "open" =>
    let .alreadyClaimed ← claim | throw (IO.userError "repeat claim was not spent")
    unless (← entry).isSome do throw (IO.userError "original occurrence not launchable")
    let wrong : Agent.Recovery.ExecutionIdentity := ⟨"lab-boundary", "different"⟩
    unless (← pool.readLaunchableAt route actor key handle.dispatch wrong).isNone do
      throw (IO.userError "different occurrence launchable")
  | "fenced" =>
    let .refused ← claim | throw (IO.userError "retired claim not refused")
    unless (← entry).isNone do throw (IO.userError "retired occurrence still launchable")
  | "fence-fixture" =>
    -- Fault injection only: use the actual transition, never fabricate quiet
    -- evidence or release. Not installed on workers or in service images.
    let expected ← IO.ofExcept (Agent.WorkerInstance.parse (extra.headD ""))
    let some journal := pool.journal.managed | throw (IO.userError "not a managed journal")
    let some perm ← journal.read key handle.dispatch | throw (IO.userError "missing fixture claim")
    unless perm.quiescence.isNone && (← pool.readInstance key handle.dispatch perm.identity) == some expected do
      throw (IO.userError "wrong fixture actor or already quiet")
    unless (← pool.readLaunchableAt route expected key handle.dispatch perm.identity).isSome do
      throw (IO.userError "fixture is not launchable")
    let .claimed ← pool.journal.retire key handle.dispatch | throw (IO.userError "expected a claimed launch")
  | "joined-fixture" =>
    -- Disposable claim only. Model the joined-but-fenced state observed
    -- in the real K3s counterexample, not a recipe for releasing live work.
    let some journal := pool.journal.managed | throw (IO.userError "not a managed journal")
    let some permission ← journal.read key handle.dispatch | throw (IO.userError "missing claim")
    unless permission.identity == occurrence && permission.quiescence.isNone do
      throw (IO.userError "unexpected fixture claim")
    unless ← journal.recordQuiet key handle.dispatch ⟨occurrence, "whole-action-joined"⟩ do
      throw (IO.userError "fixture quiet refused")
    unless ← pool.store.release key handle.dispatch.assignment do
      throw (IO.userError "fixture release refused")
  | _ => throw (IO.userError "unknown fixture operation")
