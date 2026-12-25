  -- Call the same public operations as the service, stopping at each
  -- durable boundary. No writes to internal tables, no second producer.
  let eCfg := linkA.evaluator.config
  let routes := #[RemoteEvaluationWork.Endpoint.bound protA]
  HeldRound.Postgres.Cursor.provision eTxA eCfg.pin eCfg.pool eCfg.limits #[NamedEvaluationConsumer.Postgres.role routes]
  let _ := (linkB, scopeB, pagesB, protB, protC, evTerm, evConflict, dReg, prefixLine)
  -- A stable count alone cannot rule out replacement of the selected child.
  let childBinding (req : UInt64) : IO String := mTx s!"SELECT coalesce(
    (SELECT row_to_json(b)::text FROM hydra_realization_registration.bindings b WHERE invocation={req}),'-')" true
  for n in [1, 2, 3] do
    let req := n.toUInt64
    let (tok, _call, desc) ← seedEval linkA eTxA scopeA authA s!"interrupt-{n}" req
    setPage pagesA ⟨⟨req, 0⟩, desc.source, 0, #[⟨0, jobLine⟩], some ⟨1, IetsJournal.encodeTerminal .completed⟩⟩
    let state : IO String := do
      let held ← eTxA s!"SELECT r.state || ':' || s.held::text FROM hydra_resource_reserved.recoverable_requests r
        JOIN hydra_resource_reserved.slot_grants s USING (request_id,generation) WHERE r.request_id={req}" true
      let children ← mTx s!"SELECT count(*) FROM hydra_realization_registration.bindings WHERE invocation={req}" true
      return held ++ ":" ++ children
    let drive (link : ManagedWarm.GroupLink) :=
      Reconcile.visitGroup link render scopeA tok evalPlacement protA execDecode (fun _ => pure true)
    let visit := drive linkA
    check ((← state) == "pending:true:0") "unexpected initial state"
    if n != 1 then
      let cut := if n == 2 then "succeeded:false:0" else "succeeded:true:0"
      let marker := "test interruption after commit: " ++ cut
      -- Intercept only the return to the caller. Each SQL statement and
      -- commit runs through Hydra's original PostgreSQL implementation.
      let writer : Sql.Postgres.Transaction := fun sql readOnly => do
        let reply ← linkA.evaluator.writer sql readOnly
        if !readOnly && (← state) == cut then throw (IO.userError marker)
        return reply
      let interrupted := drive { linkA with evaluator := { linkA.evaluator with writer } }
      match ← interrupted.toBaseIO with
      | .ok _ => throw (IO.userError s!"did not reach {cut}")
      | .error e => check (e.toString == marker) s!"unexpected interruption {e}"
      check ((← state) == cut) "wrong durable interruption point"
    let before ← state
    IO.println s!"Case {n} before: {before}"
    let first ← visit
    let resumed ← state
    let child ← childBinding req
    if n == 1 then check (resumed == "succeeded:false:1") s!"uninterrupted control did not settle and deliver: {resumed}"
    let mut ok := 0
    for _ in [:11] do
      if ← visit then ok := ok + 1
      check ((← childBinding req) == child) "child binding changed across ordinary visits"
    let final ← state
    check (first && ok == 11 && final == resumed) "unexpected revisit result or unstable state"
    if n != 1 && final != "succeeded:false:1" then
      IO.println s!"H12 BLOCKER: interruption at {before} has not recovered after twelve visits"
    IO.println s!"Case {n} state:held:children first={first} {resumed} nextTrue={ok}/11 final={final}"
  Hydra.Sql.Postgres.closePool
