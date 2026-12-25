import Grpc.Health
import HydraCompletionApi.ResourceReservation.Json
import HydraTransport.Grpc
import HydraWorkerFilesystem.ExecutionBoundary
import HydraWorkerRpc.Grpc.RouteCheck
import HydraWorkerRpc.NamedAuthority.ManagedAdmission
import HydraWorkerRpc.WorkerDispatch.Grpc
import HydraWorkerServer.Grpc
import HydraElasticityPostgres.Managed
import HydraSqlPostgres.Service

/- Only in a disposable PostgreSQL timing fixture. Reserve via the packaged
   scheduler first. Hold the supervised action behind the file boundary, as
   in Hydra's ManagedWarmStart fixture. Serve real identity and dispatch RPCs
   but do not execute Nix, produce a result or report a worker loss. -/
open Lean (Json FromJson fromJson?)
open Hydra Hydra.Agent Hydra.Controller.WarmPool.Postgres
open Hydra.Controller.WorkerDispatch

private structure Worker where
  postgres : Hydra.Sql.Postgres.ServiceTarget
  history : String
  wireHistory : String
  scope : String
  pool : String
  resourceLimits : Array Completion.ResourceReservation.Limit
  claimants : Array UInt64
  claimant : UInt64
  port : Nat
  directory : String
  deriving FromJson

def main (args : List String) : IO Unit := do
  if args == ["--check"] then return
  let [mode, psql, file, request, operation, descriptor] := args
    | throw (IO.userError "expected mode psql worker.json request operation descriptor")
  let c : Worker ← IO.ofExcept ((Json.parse (← IO.FS.readFile file)).bind fromJson?)
  let fleet : Config := ⟨c.history, c.wireHistory, c.pool, c.resourceLimits, c.scope, c.claimants⟩
  -- Only the fixture worker uses the one-shot client: retaining an idle
  -- session between gRPC calls would pin the managed template and prevent
  -- cloning. Timed and packaged *schedulers* always use their default pool.
  let target := c.postgres.connection psql
  let tx : Hydra.Sql.Postgres.Transaction := fun command ro => do
    Hydra.Sql.Postgres.transactionOn (← target.client) command ro
  let key : Completion.Key := ⟨← IO.ofExcept (fromJson? (.str request)), 0⟩
  let op : UInt64 ← IO.ofExcept (fromJson? (.str operation))
  let handle : Agent.Control.DispatchHandle := ⟨key, ⟨op, c.claimant, 0, descriptor⟩⟩
  let instanceId ← IO.ofExcept (Agent.WorkerInstance.parse s!"fixture-{c.claimant}")
  let route := fleet.route c.claimant
  let endpoint : Hydra.Transport.Grpc.Endpoint := ⟨"127.0.0.1", c.port.toUInt16, 5000⟩
  if mode == "serve" then
    let boundary ← ExecutionBoundary.Boundary.openNew c.directory
    let launches ← IO.mkRef (0 : Nat)
    let finish ← IO.Promise.new (α := Unit)
    let action : ExecutionAuthority.ManagedExecution UInt64 UInt64 String Store.Realization.Bundle :=
      boundary.managed fun actual => do
        launches.modify (· + 1)
        IO.FS.writeFile (c.directory ++ ".started") (toString (← launches.get))
        unless actual == handle do throw (IO.userError "worker started wrong assignment")
        IO.wait finish.result!
        throw (IO.userError "fixture shutdown")
    let opened ← Managed.reopenScoped tx fleet c.claimant
    let supervisor ← opened.openWorker instanceId action
    let worker := supervisor.worker.withLaunchCheck (fun submitted => pure (submitted == handle))
    let authority : Grpc.RouteAuthority :=
      ⟨supervisor.verify *> pure (route.history, some route.scope), c.claimant⟩
    let base := _root_.Grpc.Health.register _root_.Grpc.Server.empty
    let dispatch := Grpc.registerEvidenced base worker supervisor.read "/unused" (· == descriptor)
      (some authority) (mode := .named)
    let server := Grpc.RouteCheck.registerInstance dispatch worker.ledgerIdentity authority instanceId
    let server := NamedAuthority.ManagedAdmission.Grpc.register server
      {opened.admission with claim := fun _ _ _ => pure .refused}
    try
      Hydra.Transport.Grpc.listenH2c {host := "127.0.0.1", port := c.port.toUInt16} server.handlerFor
    finally
      finish.resolve ()
    return
  unless mode == "start" do throw (IO.userError "expected serve or start")
  let pool ← Managed.reopen tx fleet c.claimant
  let .refused ← pool.claimAt route instanceId key handle.dispatch ⟨"sample", s!"hold-{request}"⟩
    | throw (IO.userError "closed gate did not refuse")
  let check := Grpc.RouteCheck.clientInstance endpoint route
  unless ← check instanceId do throw (IO.userError "unconfirmed instance")
  let some scaler ← Managed.Election.acquire tx fleet 200
    | throw (IO.userError "contested fixture election")
  let state ← scaler.ledger.observe c.claimant
  unless state.charged && state.admitted.isNone do
    throw (IO.userError "expected charged cold slot")
  scaler.ledger.reopen c.claimant instanceId
  scaler.checkUsable
  let some actor ← Managed.advertise tx fleet c.claimant ⟨"127.0.0.1", c.port⟩ check
    | throw (IO.userError "expected first advertisement")
  unless actor == instanceId do throw (IO.userError "worker changed")
  let remote := Client.viaGrpc (ScopedTransport.endpointCall endpoint) route.scope
  let .ok (.binding .bound) ← remote.send handle .bind | throw (IO.userError "bind failed")
  let .ok (.start .started) ← remote.send handle .start | throw (IO.userError "start failed")
  let .ok (.start .existing) ← remote.send handle .start | throw (IO.userError "start replay failed")
  let .claimed ← pool.journal.read key handle.dispatch | throw (IO.userError "expected held claim")
