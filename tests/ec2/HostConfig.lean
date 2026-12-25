import HydraElasticitySchedulerPostgres.WarmPool.PostgresHostGroup

/- Decode the literal upstream example; do not open a database or probe a route. -/
open Lean Hydra.Controller.SchedulerPostgresHost.Group

private def decode (json : Json) : Except String GroupHostConfig := do
  let cfg : GroupHostConfig ← fromJson? json
  cfg.validate
  return cfg

private def refuse (json : Json) (fields : List String) : IO Unit := do
  match decode json with
  | .ok _ => throw (IO.userError s!"accepted invalid {fields}")
  | .error msg =>
    unless fields.all (fun field => msg.contains field) do
      throw (IO.userError s!"missing diagnostic {fields}: {msg}")
    IO.println s!"Rejected: {msg}"

def main (args : List String) : IO Unit := do
  let [manual] := args | throw (IO.userError "expected manual source")
  let [_, manualTail] := (← IO.FS.readFile manual).splitOn "Minimal configuration (omitted `drainRequested`"
    | throw (IO.userError "missing or ambiguous host group sample")
  let _ :: sample :: _ := manualTail.splitOn "\n```\n" | throw (IO.userError "missing sample fence")
  let json ← IO.ofExcept (Json.parse sample)
  let cfg ← IO.ofExcept (decode json)
  let [member] := cfg.members.toList | throw (IO.userError "expected one host")
  unless cfg.quietMs == 1000 && cfg.allowDrain && cfg.allowReopen && !member.drainRequested &&
      member.timeoutMs.isNone && member.expectedWorker.isSome && cfg.claimants == #[19] do
    throw (IO.userError "wrong host defaults")
  let [m] := (← IO.ofExcept (json.getObjValAs? (Array Json) "members")).toList
    | throw (IO.userError "missing host")
  let members := fun (items : Array Json) => json.setObjVal! "members" (toJson items)
  let explicit := (members #[m.setObjVal! "drainRequested" (toJson true)]).setObjVal! "allowDrain" (toJson false)
  let policy ← IO.ofExcept (decode (explicit.setObjVal! "allowReopen" (toJson false)))
  unless !policy.allowDrain && !policy.allowReopen && policy.members.all (·.drainRequested) do
    throw (IO.userError "ignored explicit host policy")
  refuse (members #[m, m.setObjVal! "drainRequested" (toJson "false")]) ["members[1]", "drainRequested"]
  refuse (members #[m.setObjVal! "unrecognized" Json.null]) ["members[0]", "unrecognized"]
  refuse (json.setObjVal! "allowDrain" (toJson 0)) ["allowDrain"]
  refuse (json.setObjVal! "quietMs" (toJson 0)) ["positive quiet interval"]
  IO.println "Host group manual example: exact sample, defaults and explicit policies verified"
