-- The two callers use separate service targets against the same databases.
-- Keep the candidate transactions intact; order them at completed SQL reads.
private def exercise (psql : System.FilePath) (services mode : String) : IO Unit := do
  let tx (name : String) : Transaction :=
    ((⟨name, services⟩ : ServiceTarget).connection psql).transaction
  let managed := tx "managed"
  let a := tx "ledger_a"
  let b := tx "ledger_b"
  let winner := tx "other_b"
  let other := tx "other_managed"
  let hasTokens := true
  let readB : Transaction := fun sql _ => b sql true
  let table := ResourceReservedPostgres.table
  let limits : Array ResourceReservation.Limit := #[⟨"cpu", 4⟩]
  let policy : Policy := { pool := "eval-group", resourceLimits := limits, maxPerLane := none }
  if mode == "restart" then
    let hist ← managed s!"SELECT ledger_history FROM {table}.group_evaluation_lanes WHERE jobset = 'b'" true
    discard <| reconcileLane managed readB hist
    return
  let ranges : Array JobsetRunRegistry.InvocationRange := #[⟨"lane-a", 1, 1000⟩, ⟨"lane-b", 1001, 2000⟩]
  let (histA, origA, allocA, _) ← initLane (tx "source_a") a ranges "lane-a" "demo" "a" limits
  let (histB, origB, allocB, _) ← initLane (tx "source_b") b ranges "lane-b" "demo" "b" limits
  let wire := Hydra.Sql.encodeBlob (← IO.getRandomBytes 32)
  let scope := Hydra.Sql.encodeBlob (← IO.getRandomBytes 32)
  discard <| ResourceReservedPostgres.openWith managed "warm" limits
  setupProvision managed wire scope policy "demo" "a" histA origA (some allocA)
  attachEnroll managed wire scope (some policy) "demo" "b" histB origB (some allocB)
  let pid := "SELECT pg_backend_pid()"
  check ((← managed pid true) != (← other pid true) && (← b pid true) != (← winner pid true))
    "caller sessions not distinct"
  insertTrigger (tx "source_a") "demo" "a" "a-1" 1
  for n in [1001, 1002, 1003, 1004] do
    let id := n.toUInt64
    insertTrigger (tx "source_b") "demo" "b" s!"b-{id}" id
    check (← acquireHold managed policy ⟨histB, id, 0, 0⟩ 0 3 (cpu 1)) "expected B admission"
    grantLocal b limits id 0 0 3 1
  let admit := acquireHold managed policy ⟨histA, 1, 0, 0⟩ 0 3 (cpu 1)
  check (!(← admit)) "expected A to wait at saturation"
  let predId : GrantId := ⟨histB, 1001, 0, 0⟩
  let succId : GrantId := ⟨histB, 1001, 0, 1⟩
  check (← beginTakeoverSwap managed policy predId succId 1 3 (cpu 1) "caller-1") "first stage failed"
  check (← beginTakeoverSwap other policy predId succId 1 3 (cpu 1) "caller-2") "second stage failed"
  if mode != "staged" then
    -- Abort caller one's local transaction before it can commit the successor.
    let abort : Transaction := fun sql ro => do
      check (!ro && sql.contains "END $sw$;") "unexpected local transaction"
      b (sql.replace "END $sw$;" "RAISE EXCEPTION 'controlled local rollback'; END $sw$;") false
    match ← (atomicLocalSwap abort limits 1001 0 0 1 3 1).toBaseIO with
    | .ok _ => throw (IO.userError "unexpected local commit")
    | .error err => check (err.toString.contains "controlled local rollback") err.toString
    cancelTakeoverSwap managed readB predId succId "caller-1"
  let staged ← managed s!"SELECT count(*) FROM {table}.group_evaluation_grants
    WHERE request_id=1001 AND generation=0 AND operation=1 AND held AND swapping_from=0" true
  check (staged == (if mode == "staged" || hasTokens then "1" else "0")) "wrong staged hold after abort"
  check (!(← admit)) "A entered before the local transfer"
  let transfer := atomicLocalSwap winner limits 1001 0 0 1 3 1
  if mode == "before" then transfer
  let cut ← IO.mkRef false
  let reader : Transaction := fun sql ro => do
    check ro "unexpected ledger mutation"
    let result ← readB sql true
    if sql.contains "convert_from(rg.descriptor" then
      check (!(← cut.get)) "repeated local scan"
      cut.set true
      -- Caller two pauses after the local commit, without completing on managed.
      if mode != "before" then transfer
    return result
  let released ← reconcileLane managed reader histB
  check (← cut.get) "missing local scan"
  let snapshot : Snapshot ← IO.ofExcept (fromJson? (← inspect managed #[]))
  let used := chargeFor snapshot.usedUnits "cpu"
  let available := chargeFor snapshot.availableUnits "cpu"
  let held ← readB s!"SELECT sum(charges[1]) FROM {table}.slot_grants WHERE held" true
  check (held == "4") "local total changed during transfer"
  let accepted ← admit
  if accepted then grantLocal a limits 1 0 0 3 1
  IO.println s!"H15 {mode} released={released} local={held} used={used} free={available} admitted={accepted}"

def main (args : List String) : IO Unit := do
  let [psql, services, mode] := args | throw (IO.userError "need psql, services and schedule")
  try exercise psql services mode
  finally Hydra.Sql.Postgres.closePool
