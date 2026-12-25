# Synthetic observations shaped like the independent SQL observations at the pin.
# Exercise installation, not just argument generation, including the old saved path.
{
  paired,
  legacy,
  sources,
  receiptA,
  receiptB,
  rejected,
}:
let
  receipt =
    r:
    r
    // {
      managedWarmQueue = r.managedWarmQueue // {
        destination = r.managedWarmQueue.destination // {
          pool = "warm";
        };
        evaluator = r.managedWarmQueue.evaluator // {
          pool = "evaluation";
        };
      };
    };
  a = receipt receiptA;
  b = receipt receiptB;
  q = a.managedWarmQueue;
  target = q.destination;
  authorities = map (r: r.managedWarmQueue.rule.authority) [
    a
    b
  ];
  registration = entry: evaluations: {
    inherit (entry) evaluationOrigin realizationOrigin pool;
    ledger = entry.ledgerHistory;
    inherit evaluations;
    stream = "registration-v2";
    activation = null;
    pinned = false;
    realizations = [
      "9223372036854775808"
      "18446744073709551615"
    ];
  };
  lane =
    r: first: last:
    let
      data = r.managedWarmQueue;
      e = data.evaluator;
      j = r.jobset;
    in
    {
      journal = {
        inherit (data.rule) authority;
        target = [
          "journal_${j}"
          "/run/hydra/postgres/pg_service.conf"
        ];
        epoch = 0;
      };
      source = {
        inherit (e) ledgerHistory evaluationOrigin realizationOrigin;
        inherit first last;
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
  live = {
    lanes = {
      a = lane a 1 1000;
      b = lane b 1001 2000;
    };
    managed = {
      binding = [
        "managed-warm"
        [
          "warm"
          target.resourceLimits
        ]
      ];
      fleetBinding = [
        "managed-warm"
        [
          "warm"
          target.resourceLimits
        ]
      ];
      lineage = target.ledgerHistory;
      fleetHistory = target.ledgerHistory;
      activation = q.scope;
      history = q.wireHistory;
      claimants = [
        "19"
        "20"
      ];
      workers = [
        "19"
        "20"
      ];
      scalerElection = true;
      inherit (q) scope wireHistory;
      inherit (target)
        ledgerHistory
        evaluationOrigin
        realizationOrigin
        pool
        ;
    };
  };
  profiles = evaluationArgs: builtins.mapAttrs (_: s: s // { inherit evaluationArgs; }) sources;
  common = {
    inherit live;
    bindings = {
      cluster = "test";
    };
  };
  saved = paired.installation (
    common
    // {
      sources = profiles legacy.legacyEvaluationArgs;
      boot = {
        receipt_a = a;
        receipt_b = b;
        inherit authorities;
      };
    }
  );
  current = profiles legacy.evaluationArgs;
  replay =
    inputs:
    paired.installation (
      common
      // {
        inherit saved;
        sources = inputs;
      }
    );
  result = replay current;
  changed = current // {
    a = current.a // {
      source = "changed.nix";
    };
  };
in
assert result == saved;
assert rejected (replay changed);
result
