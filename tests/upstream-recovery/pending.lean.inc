  -- Use the production fence with a barrier between acquiring the Start
  -- slot and calling the producer path. The request is an exact replay of
  -- an existing Begin, so no actual executable should be launched.
  let p : Profiles.Profile := { key := "pending", source := "pending.nix" }
  let exe := "/not-launched"
  let binding := p.binding exe
  let pendingAttempt : Journal.Attempt := ⟨6, 0⟩
  check ((← journal.begin pendingAttempt (Profiles.journalBinding binding none)) == .created)
    "missing pending fixture begin"
  let service ← Profiles.openService journal exe #[p]
  let entered ← IO.Promise.new (α := Unit)
  let proceed ← IO.Promise.new (α := Unit)
  let task ← IO.asTask (prio := .dedicated) (service.withStartSlot do
    entered.resolve ()
    discard (IO.wait proceed.result?)
    service.start ⟨pendingAttempt, p.key⟩ (some binding))
  discard (IO.wait entered.result?)
  try
    let before ← service.inspectLifecycle
    check (!before.draining && before.pendingStarts == 1 && before.activeAttempts.isEmpty)
      "did not suspend before producer registration"
    let fenced ← service.beginDrain
    check (fenced.draining && !fenced.safeToRemove && fenced.pendingStarts == 1 && fenced.activeAttempts.isEmpty)
      "pending-only listener incorrectly drained"
    let .none ← service.withStartSlot (service.start ⟨pendingAttempt, p.key⟩ (some binding))
      | throw (IO.userError "fenced listener admitted a later Start")
    check (decide ((← service.beginDrain) = fenced)) "drain replay lost the pending Start"
  finally proceed.resolve ()
  let .ok (some (.ok .existing)) ← IO.wait task
    | throw (IO.userError "original admitted replay did not return existing")
  for _ in [:100] do
    if (← service.inspectLifecycle).safeToRemove then break
    IO.sleep 10
  check (← service.inspectLifecycle).safeToRemove "replayed request blocked final drain"
  IO.println "Listener fence: pending=1 active=0 unsafe, later Start refused, existing Begin replayed, drained"
