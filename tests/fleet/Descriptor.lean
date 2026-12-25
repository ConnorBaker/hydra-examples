import HydraAdmission.RemoteEvaluationWork.Descriptor

/- Test the locked wire codec directly, not a local JSON reimplementation.
   Both modes carry a Boolean, even for an ordinary unprotected route. -/
open Lean Hydra.Controller.RemoteEvaluationWork

def main : IO Unit := do
  for required in [false, true] do
    let authority := if required then "hydra-journal-v1:" ++ String.ofList (List.replicate 64 'a') else "plain"
    let token := ByteArray.mk (Array.replicate 32 (0 : UInt8))
    let work ← IO.ofExcept (Descriptor.create ⟨7, 1⟩ authority "example" "{}".toUTF8 token required)
    let encoded := work.encode
    let wire ← IO.ofExcept (Json.parse encoded)
    let flag ← IO.ofExcept (wire.getObjValAs? Bool "requiresAuthority")
    unless flag == required && (← IO.ofExcept (Descriptor.decode encoded)).encode == encoded do
      throw (IO.userError "authority flag or descriptor bytes changed")
    let fields ← IO.ofExcept wire.getObj?
    let bad := [Json.obj (fields.erase "requiresAuthority"), wire.setObjVal! "requiresAuthority" .null,
      wire.setObjVal! "requiresAuthority" (.str "false"), wire.setObjVal! "requiresAuthority" (toJson 1),
      wire.setObjVal! "requiresAuthority" (toJson (!required))]
    for altered in bad do
      if let .ok _ := Descriptor.decode altered.compress then
        throw (IO.userError "accepted an inconsistent descriptor authority")
    IO.println s!"descriptor requiresAuthority={flag}: canonical; five altered encodings rejected"
