      -- The manager still owns this capture. Fence only the gRPC listener,
      -- then let the fixture remove it and verify the original owner's join
      -- through the replacement. Do not turn this receipt into a host drain.
      let .ok before ← Grpc.Start.inspectListenerOn ep (some id.val) (some 0)
        | throw (IO.userError "cannot inspect first listener")
      expect (!before.draining && before.quiescent && !before.safeToRemove)
        "unexpected local ownership of a detached capture"
      let instanceId := before.listenerInstance
      let drain := Grpc.Start.drainListenerOn ep (some id.val) (some 0) (some instanceId)
      let .ok receipt ← drain | throw (IO.userError "cannot drain first listener")
      let .ok retry ← drain | throw (IO.userError "cannot repeat drain")
      expect (decide (receipt = retry) && receipt.safeToRemove &&
        receipt.drainReceipt == some s!"listener-drained-v1:{id.val}:0:{instanceId}")
        "missing listener-only receipt"
      let .error (.status rejected) ← start ep ⟨71, 5⟩
        | throw (IO.userError "Start was not fenced")
      expect (rejected.code == .unavailable && (← openPrefix ep attempt) &&
        !(← (root / "done").pathExists) && (← IO.FS.readFile (root / "commands")) == "command\n")
        "drain interfered with the detached producer"
      IO.println "Detached drain: listener removable while original producer remains open; new Start refused"
