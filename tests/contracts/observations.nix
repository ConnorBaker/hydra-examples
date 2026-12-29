# Synthetic input only. No topology, routing or installation code under test
# supplies any value in these observations. IDs follow the original receipts.
{
  lib,
  shared,
  ec2,
}:
let
  inherit (lib.importJSON ../baseline/receipts.json) receiptA receiptB;
  authorities = map (r: r.managedWarmQueue.rule.authority) [
    receiptA
    receiptB
  ];
  serviceFile =
    if ec2 then "/run/hydra-fleet/pg.conf" else receiptA.managedWarmQueue.evaluator.ledger.serviceFile;
  pool = name: {
    pool = name;
    registry = { inherit serviceFile; };
    ledger = { inherit serviceFile; };
  };
  receipt =
    r:
    let
      # Shared routing changes the listener, never the physical journals.
      listener = if shared then receiptA else r;
      hosts = {
        a = "evaluator1";
        b = "evaluator2";
      };
    in
    lib.recursiveUpdate (removeAttrs r (lib.optional ec2 "reserveWhileCold")) {
      host = if ec2 then hosts.${listener.jobset} else listener.host;
      managedWarmQueue = {
        rule.authority = listener.managedWarmQueue.rule.authority;
        destination = pool "warm";
        evaluator =
          pool "evaluation"
          // lib.optionalAttrs (r.jobset == "b") {
            evaluationOrigin = lib.concatStrings (lib.replicate 64 "5");
            realizationOrigin = lib.concatStrings (lib.replicate 64 "6");
          };
      };
    };
  boot = {
    inherit authorities;
    receipt_a = receipt receiptA;
    receipt_b = receipt receiptB;
  };
  q = boot.receipt_a.managedWarmQueue;
  target = q.destination;
  claimants = [
    "19"
    "20"
  ];
  binding = [
    "managed-warm"
    [
      "warm"
      target.resourceLimits
    ]
  ];
  registration = e: evaluations: {
    inherit (e) pool evaluationOrigin realizationOrigin;
    inherit evaluations;
    ledger = e.ledgerHistory;
    stream = "registration-v2";
    activation = null;
    pinned = false;
    realizations = [
      "9223372036854775808"
      "18446744073709551615"
    ];
  };
  lane =
    j: first: last: authority:
    let
      data = boot."receipt_${j}".managedWarmQueue;
      e = data.evaluator;
    in
    {
      journal = {
        inherit authority;
        target = [
          "journal_${j}"
          serviceFile
        ];
        epoch = 0;
      };
      source = {
        inherit first last;
        inherit (e) ledgerHistory evaluationOrigin realizationOrigin;
        allocation = [
          e.invocationRange.owner
          e.invocationRange.ranges
        ];
      };
      ledger = {
        inherit (e) pool;
        lineage = e.ledgerHistory;
        binding = [
          "evaluation"
          e.resourceLimits
        ];
        policy = [
          "managed-first-report-group-v2"
          [
            (registration e [
              (builtins.toJSON [
                "demo"
                j
              ])
            ])
            [
              [
                (registration target [ ])
                [
                  q.wireHistory
                  q.scope
                ]
              ]
              data.rule
            ]
          ]
        ];
      };
    };
in
{
  inherit boot;
  live = {
    lanes = {
      a = lane "a" 1 1000 (builtins.head authorities);
      b = lane "b" 1001 2000 (builtins.elemAt authorities 1);
    };
    managed = {
      inherit binding;
      fleetBinding = binding;
      inherit (q) scope wireHistory;
      inherit (target)
        pool
        evaluationOrigin
        realizationOrigin
        ledgerHistory
        ;
      lineage = target.ledgerHistory;
      fleetHistory = target.ledgerHistory;
      activation = q.scope;
      history = q.wireHistory;
      workers = claimants;
      inherit claimants;
      scalerElection = true;
    };
  };
}
