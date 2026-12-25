          if busy then grant
          let prior ← replacement busy
          let beforeGrant ← state
          check (beforeGrant == (if busy then "true:no-launch" else "absent")) s!"unexpected grant: {beforeGrant}"
          -- Check the retained database, not just the response or a count of legacy rows.
          let proofHex := Sql.encodeBlob proof.toUTF8
          let records := tx s!"SELECT string_agg(p.request_id::text || ':' || p.operation::text, ',' ORDER BY p.operation)
            FROM hydra_resource_reserved.prejoin_recoveries p
            JOIN hydra_resource_reserved.slot_grants s USING (request_id, generation, operation)
            JOIN hydra_resource_reserved.recoverable_grants g USING (request_id, generation, operation)
            JOIN hydra_resource_reserved.launches l USING (request_id, generation, assignment)
            WHERE p.claimant=22 AND g.claimant=22 AND p.generation=0 AND g.assignment=0
            AND p.mode='host-termination' AND p.evidence=decode('{proofHex}', 'hex')
            AND NOT s.held AND l.state='retired-unused'
            AND (SELECT count(*) FROM hydra_resource_reserved.prejoin_recoveries WHERE claimant=22)=2" true
          let original ← records
          check (original == s!"{firstRealization + 4}:301,{firstRealization + 5}:302") "missing original retirements"
          let absent ← tx "SELECT to_regclass('hydra_resource_reserved.prejoin_incidents') IS NULL" true
          check (absent == (if upgrade then "t" else "f")) "unexpected incident format before retry"
          -- The first delivery to process two must be the matching proof, after the replacement and any grant.
          let reply ← recover
          let post ← inspect
          let afterGrant ← state
          if historical then
            -- 04b -> 6ba negative control only. Never accept this as a successful migration.
            let retired ← IO.ofExcept (reply.getObjValAs? (Array Json) "retired")
            check ((reply.getObjValAs? Bool "replayed").toOption == some false &&
                   (reply.getObjValAs? Bool "closedIdleGate").toOption == some true &&
                   (reply.getObjValAs? (Array Json) "reconciled").toOption == some #[] &&
                   (post.getObjVal? "admitted").toOption == some Json.null &&
                   (post.getObjValAs? String "live").toOption == some actor22.text) "unexpected historical upgrade"
            IO.println "H14 BLOCKER: delayed proof closed replacement gate"
            if busy then
              check (afterGrant == "false:retired-unused" && retired303 retired) "unexpected later change"
              IO.println "H14 BLOCKER: delayed proof retired 303 across versions"
            else
              check (retired.isEmpty && afterGrant == beforeGrant) "new retirement without a new grant"
          else
            checkReplay reply busy
            check (post == prior && afterGrant == beforeGrant) "retry changed the replacement or grant"
            let incident := tx s!"SELECT retired_json::text FROM hydra_resource_reserved.prejoin_incidents
              WHERE claimant=22 AND mode='host-termination' AND evidence=decode('{proofHex}', 'hex')
              AND NOT never_admitted AND observed_worker IS NULL AND NOT closed_idle_gate
              AND (SELECT count(*) FROM hydra_resource_reserved.prejoin_incidents WHERE claimant=22)=1" true
            let saved ← incident
            let rows ← IO.ofExcept (Json.parse saved >>= fun j => j.getArr?)
            check (originalOps rows && (← records) == original) "wrong persisted incident or changed recovery rows"
            let unchanged : IO Unit := do
              check ((← inspect) == prior && (← state) == beforeGrant && (← incident) == saved && (← records) == original)
                "retry or conflict changed replacement, grant or incident"
            rejectContaining (recoverPrejoinHost psql cfgRoutine 22 "never-admitted" proof true none)
              "conflicting prejoin recovery evidence" "same proof with conflicting mode"
            unchanged
            rejectContaining (recoverPrejoinHost psql cfgRoutine 22 "host-termination" proof true none)
              "conflicting prejoin recovery evidence" "same proof with conflicting neverAdmitted"
            unchanged
            checkReplay (← recover) busy
            unchanged
            IO.println s!"Incident: migrated={upgrade}, reconciled=301,302, conflicts refused, exact retry unchanged"
          IO.println s!"Upgrade: replacement gate retained={post == prior}"
          if busy then IO.println s!"Later grant: before={beforeGrant}, after={afterGrant}"
