  -- Compare two sealed PostgreSQL attempts with the selection in page two.
  -- Only the second loses the acknowledgement of the page-one commit.
  let journal ← PostgresJournal.openWith (tx "outage_journal")
  let starts ← IO.mkRef (0 : Nat)
  let pg : RemoteEvaluationWork.Protected Unit authA := { protA with
    reader := JournalAuthority.Reader.mk journal.reader
    start := fun _ _ _ => do
      starts.modify (· + 1)
      return .ok ((JournalAuthority.box authA Profiles.Admission).wrap .existing) }
  for n in [4, 5] do
    let req := n.toUInt64
    let (tok, _call, desc) ← seedEval linkA eTxA scopeA authA s!"multipage-{n}" req
    let attempt : Journal.Attempt := ⟨req, 0⟩
    let rows := ((Array.range 128).map fun i => mkReportLine ["ci", s!"other-{i}"] none none).push jobLine
    check ((← journal.begin attempt desc.source) == .created) "page fixture missing begin"
    check ((← journal.appendBatch attempt 0 rows) == .appended) "page fixture missing reports"
    check ((← journal.seal attempt ⟨129, IetsJournal.encodeTerminal .completed⟩) == .sealed) "page fixture missing seal"
    let point : IO String := eTxA s!"SELECT coalesce((SELECT frontier || '/' || total
      FROM hydra_resource_reserved.report_cursor WHERE request_id={req}),'-')" true
    let state : IO String := do
      let held ← eTxA s!"SELECT r.state || ':' || s.held::text FROM hydra_resource_reserved.recoverable_requests r
        JOIN hydra_resource_reserved.slot_grants s USING (request_id,generation) WHERE r.request_id={req}" true
      let children ← mTx s!"SELECT count(*) FROM hydra_realization_registration.bindings WHERE invocation={req}" true
      return held ++ ":" ++ children
    let drive (link : ManagedWarm.GroupLink) :=
      Reconcile.visitGroup link render scopeA tok evalPlacement pg execDecode (fun _ => pure true)
    if n == 5 then
      let marker := "test interruption after prefix append"
      let writer : Sql.Postgres.Transaction := fun sql readOnly => do
        let reply ← linkA.evaluator.writer sql readOnly
        if !readOnly && (← point) == "128/129" then throw (IO.userError marker)
        return reply
      match ← (drive {linkA with evaluator := {linkA.evaluator with writer}}).toBaseIO with
      | .ok _ => throw (IO.userError "prefix append not reached")
      | .error e => check (e.toString == marker) s!"unexpected prefix interruption: {e}"
      check ((← point) == "128/129" && (← state) == "succeeded:false:0") "wrong prefix cut"
    let first ← drive linkA
    let after ← state
    let child ← childBinding req
    let beforeStarts ← starts.get
    for _ in [:11] do
      check (← drive linkA) "page visit did not acknowledge trigger"
      check ((← childBinding req) == child) "child binding changed across page revisits"
    let final ← state
    check (first && final == after && (← starts.get) == beforeStarts) "unstable page revisits"
    let cursor ← point
    IO.println s!"Multi-page {n}: cursor={cursor}, first={after}, after twelve={final}"
    if final == "succeeded:false:1" then
      check (cursor == "129/129" && child != "-") "selection did not consume the second page"
    else
      check (n == 5 && child == "-") "uninterrupted page control did not deliver"
      check (cursor == "128/129" && final == "succeeded:false:0") "unexpected stuck boundary"
      IO.println "H12 BLOCKER: sealed journal is not an exhausted journal; last selection is still unread"
