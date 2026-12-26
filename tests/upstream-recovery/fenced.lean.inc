      -- Seed the previous boot on the same listening endpoint, then close it.
      discard <| registerGroupMember psql cfg 19 old true
      let closed ← drainGroupMember psql cfg 19
      check ((closed.getObjValAs? Bool "closed").toOption == some true &&
             (closed.getObjValAs? Nat "directoryRevision").toOption == some 1) "previous worker not closed"
      serving.set actor19
      let checkpoint (label : String) : IO Unit := do
        let out ← IO.getStdout
        out.putStrLn label
        out.flush
        unless (← (← IO.getStdin).getLine) == label ++ "\n" do
          throw (IO.userError "lost supervisor")
      IO.FS.writeFile _dir (String.intercalate "\n"
        [fleet.history, fleet.wireHistory, fleet.scope, toString port19.toNat, toString port20])
      let _ := pool20
      pool19.store.reserve ⟨firstRealization, 0⟩
      checkpoint "reserved"
