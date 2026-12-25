        let recover := recoverPrejoinHost psql cfgRoutine 22 "host-termination" proof false none
        let originalOps (rows : Array Json) : Bool :=
          rows.size == 2 && [((firstRealization + 4), "301"), ((firstRealization + 5), "302")].all fun pair =>
            rows.any fun row =>
              (row.getObjValAs? String "operation").toOption == some pair.2 &&
              (row.getObjValAs? String "request").toOption == some (toString pair.1) &&
              (row.getObjValAs? String "generation").toOption == some "0"
        let checkReplay (reply : Json) (held : Bool) : IO Unit := do
          let saved ← IO.ofExcept (reply.getObjValAs? (Array Json) "reconciled")
          check (originalOps saved && saved.all fun row =>
                 (row.getObjValAs? String "claimant").toOption == some "22" &&
                 (row.getObjValAs? String "mode").toOption == some "host-termination")
            s!"retry reconciled different incident rows: {reply.compress}"
          check ((reply.getObjValAs? String "outcomeClass").toOption == some "recovered_prejoin" &&
                 (reply.getObjValAs? String "evidence").toOption == some proof &&
                 (reply.getObjValAs? Bool "replayed").toOption == some true &&
                 (reply.getObjValAs? Bool "closedIdleGate").toOption == some false &&
                 (reply.getObjValAs? Bool "heldAfter").toOption == some held &&
                 (reply.getObjValAs? (Array Json) "retired").toOption == some #[])
            s!"expected pure replay: {reply.compress}"
        let first ← recover
        let retired ← IO.ofExcept (first.getObjValAs? (Array Json) "retired")
        check (originalOps retired && (first.getObjValAs? Bool "replayed").toOption == some false &&
               (first.getObjValAs? Bool "heldAfter").toOption == some false)
          "expected original operations 301 and 302 retired in incident one"
        checkReplay (← recover) false
        rejectContaining (recoverPrejoinHost psql cfgRoutine 22 "host-termination" (proof ++ "-different") false none)
          "conflicting prejoin recovery evidence" "conflicting evidence control"
        IO.println "Control: incident 1 retired=2, identical retry reconciled=2, conflicting proof refused"
        let actor22 ← IO.ofExcept (WorkerInstance.parse "worker-22-boot-2")
        serve (mkRouteServer fleet 22 actor22) fun port22 => do
          let cfg22 : GroupHostConfig := { cfgRoutine with
            members := cfgRoutine.members.push { claimant := 22, host := "127.0.0.1", port := port22.toNat, drainRequested := false } }
          let register := registerGroupMember psql cfg22 22 actor22 true
          discard <| register
          let inspect : IO Json := do
            let group ← inspectGroup psql cfg22
            let ms ← IO.ofExcept (group.getObjValAs? (Array Json) "members")
            let some m := ms.find? (fun j => (j.getObjValAs? UInt64 "claimant").toOption == some 22)
              | throw (IO.userError "missing 22")
            return m
          let replacement (held : Bool) : IO Json := do
            let m ← inspect
            check ((m.getObjValAs? String "admitted").toOption == some actor22.text &&
                   (m.getObjValAs? String "live").toOption == some actor22.text &&
                   (m.getObjValAs? Bool "directoryMatches").toOption == some true &&
                   (m.getObjValAs? Bool "held").toOption == some held) s!"unexpected replacement: {m.compress}"
            return m
          let newKey := firstRealization + 6
          let grant : IO Unit := do
            let desc3 ← IO.ofExcept (ResourceReservation.Binding.encode ⟨"d22c", #[⟨"cpu", 1⟩]⟩)
            pool22.store.reserve ⟨newKey, 0⟩
            let .grant (.recorded (.granted 0)) ← pool22.store.grant ⟨newKey, 0⟩ 303 ⟨22, none, desc3⟩
              | throw (IO.userError "failed to grant 22c")
            pure ()
          let state := tx s!"SELECT coalesce(string_agg(s.held::text || ':' || coalesce(l.state,'no-launch'), ','), 'absent')
            FROM hydra_resource_reserved.slot_grants s
            JOIN hydra_resource_reserved.recoverable_grants g USING (request_id, generation, operation)
            LEFT JOIN hydra_resource_reserved.launches l USING (request_id, generation, assignment)
            WHERE g.claimant=22 AND s.request_id={newKey} AND s.generation=0 AND g.assignment=0 AND s.operation=303" true
          let retired303 (rows : Array Json) : Bool :=
            rows.size == 1 && (rows[0]!.getObjValAs? String "operation").toOption == some "303" &&
            (rows[0]!.getObjValAs? String "request").toOption == some (toString newKey) &&
            (rows[0]!.getObjValAs? String "generation").toOption == some "0" &&
            (rows[0]!.getObjValAs? String "assignment").toOption == some "0" &&
            (rows[0]!.getObjValAs? String "state").toOption == some "retired-unused"
          let prior ← replacement false
          -- Only the original 04b reader has no incident table after a successful recovery.
          let legacy := (← tx "SELECT to_regclass('hydra_resource_reserved.prejoin_incidents') IS NULL" true) == "t"
          let lost ← recover
          let post ← inspect
          if legacy then
            let idleOps ← IO.ofExcept (lost.getObjValAs? (Array Json) "reconciled")
            check (originalOps idleOps && (lost.getObjValAs? Bool "replayed").toOption == some true &&
                   (lost.getObjValAs? Bool "closedIdleGate").toOption == some true &&
                   (post.getObjValAs? String "live").toOption == some actor22.text &&
                   (post.getObjVal? "admitted").toOption == some Json.null) "unexpected legacy idle result"
            IO.println "H14 BLOCKER: identical replay closed a later idle gate"
            discard <| register
          else
            checkReplay lost false
            check (post == prior) "idle replay changed the replacement"
          IO.println s!"Idle replay: before={prior.getObjVal? "admitted" |>.toOption}, after={post.getObjVal? "admitted" |>.toOption}"
          grant
          let busy ← replacement true
          let beforeGrant ← state
          check (beforeGrant == "true:no-launch") s!"unexpected state after new grant: {beforeGrant}"
          let replay ← recover
          let afterGrant ← state
          let changes ← IO.ofExcept (replay.getObjValAs? (Array Json) "retired")
          if legacy then
            let busyOps ← IO.ofExcept (replay.getObjValAs? (Array Json) "reconciled")
            check (originalOps busyOps && afterGrant == "false:retired-unused" && retired303 changes)
              "unexpected legacy later change"
            IO.println "H14 BLOCKER: identical proof retired a later operation"
          else
            checkReplay replay true
            check ((← inspect) == busy && afterGrant == beforeGrant) "busy replay changed the replacement or 303"
          IO.println s!"Later grant: before={beforeGrant}, after={afterGrant}, retired={Json.arr changes}"
          -- Positive control on this fresh fleet only. Refusing all further recoveries is not a fix.
          unless legacy do
            let other ← recoverPrejoinHost psql cfgRoutine 22 "host-termination" (proof ++ "-incident-2") false none
            let effects ← IO.ofExcept (other.getObjValAs? (Array Json) "retired")
            check ((other.getObjValAs? Bool "replayed").toOption == some false &&
                   (other.getObjValAs? Bool "heldAfter").toOption == some false &&
                   (other.getObjValAs? (Array Json) "reconciled").toOption == some #[] && retired303 effects &&
                   (← state) == "false:retired-unused") "independent evidence did not retire only 303"
            IO.println "Control: a distinct incident retired 303 on the fresh fleet"
        let _ := dPin
  finally
    Hydra.Sql.Postgres.closePool
