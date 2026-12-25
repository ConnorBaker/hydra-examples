import HydraEvaluationNixCache.Profiles
import HydraEvaluationRpc.Grpc
import HydraEvaluationRpc.Grpc.Start
import HydraFoundation.Hex

open Hydra.Evaluator

-- Route individual RPCs explicitly to test both the withdrawn Pod and the Service.
def main (args : List String) : IO Unit := do
  let [host, raw, operation, key, number, program] := args
    | throw (IO.userError "expected host, authority, action, profile, invocation, producer")
  let id ← IO.ofExcept (JournalAuthority.parse raw)
  let some run := number.toNat? | throw (IO.userError "invalid invocation")
  let attempt : Journal.Attempt := ⟨run.toUInt64, 0⟩
  let some port := ((← IO.getEnv "PROBE_PORT").getD "20060").toNat?
    | throw (IO.userError "invalid probe port")
  unless 0 < port && port < 65536 do throw (IO.userError "invalid probe port")
  let addr : Grpc.Endpoint := ⟨host, port.toUInt16, 8000⟩
  let p : Profiles.Profile := {key, source := s!"/tmp/{key}.nix"}
  let binding := p.binding program
  let token := ByteArray.mk (Array.replicate 32 run.toUInt8)
  if operation == "read" || operation == "read-managed" then
    let .page page ← (Grpc.readerAtAuthority addr id).reader.readPage attempt 0 4
      | throw (IO.userError "missing Begin")
    unless operation == "read-managed" || page.source == Profiles.journalBinding binding (some token) do
      throw (IO.userError "wrong source or operation")
    let #[row] := page.reports | throw (IO.userError "expected one report")
    if let some marker := page.terminal then
      unless marker.reportCount == 1 && marker.outcome == IetsJournal.encodeTerminal .completed do
        throw (IO.userError "capture did not complete successfully")
    if operation == "read-managed" then
      -- The PostgreSQL grant, not the direct probe, assigned this operation.
      -- The driver checks source and report bytes independently against it.
      unless page.terminal.isSome do throw (IO.userError "unsealed managed evaluation")
      IO.println s!"{Hydra.Hex.encode page.source}:{Hydra.Hex.encode row.report}"
    else
      IO.println s!"{if page.terminal.isSome then "sealed" else "open"}:{Hydra.Hex.encode row.report}"
  else
    match ← Grpc.Start.startAtAuthorityOn addr id ⟨attempt, p.key⟩ binding token with
    | .ok reply => match reply.value with
      | .admitted => IO.println "admitted"
      | .existing => IO.println "existing"
    | .error (.status st) =>
      unless st.code == .unavailable do throw (IO.userError s!"Start refused: {st.message}")
      IO.println "unavailable"
    | .error _ => throw (IO.userError "Start transport failed")
