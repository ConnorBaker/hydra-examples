# Check the two-lane installation against *independent* observations. The
# previous safety fingerprint is retained for legacy adoption, not used as
# proof that a database belongs to this deployment.
{
  lib,
  spec,
  topology,
  serviceFile,
  scalerElection,
  setup,
  installationFingerprint,
  routing,
  validAuthorities,
  firstOnly,
}:
{
  live,
  sources,
  bindings,
  boot ? null,
  saved ? null,
  adoptLegacy ? false,
}:
let
  inherit (topology) profiles claimants realizationLimits;
  input = if saved != null then saved else boot;
  inherit (input) receipt_a receipt_b;
  inherit (live) managed;
  origin = source: { inherit (source) ledgerHistory evaluationOrigin realizationOrigin; };
  warmBinding = [
    "managed-warm"
    [
      "warm"
      realizationLimits
    ]
  ];
  # Hydra sorts the claimants numerically and limits by resource name. It
  # does NOT sort rule.placements. UInt64 IDs may not fit in a Nix integer.
  sortedClaimants = builtins.sort (
    a: b:
    if builtins.stringLength a == builtins.stringLength b then
      a < b
    else
      builtins.stringLength a < builtins.stringLength b
  ) claimants;
  # The v2 report policy binds each source, destination and ordered rule at
  # setup. A jointly edited desired spec and saved record cannot override it.
  registration = history: pool: evaluations: {
    inherit (history) evaluationOrigin realizationOrigin;
    ledger = history.ledgerHistory;
    inherit (pool) pool;
    inherit evaluations;
    stream = "registration-v2";
    activation = null;
    pinned = false;
    realizations = [
      "9223372036854775808"
      "18446744073709551615"
    ];
  };
  validManaged =
    managed.binding == warmBinding
    && managed.fleetBinding == warmBinding
    && managed.lineage == managed.ledgerHistory
    && managed.fleetHistory == managed.ledgerHistory
    && managed.scope == managed.activation
    && managed.wireHistory == managed.history
    && managed.claimants == sortedClaimants
    && managed.scalerElection == scalerElection
    && managed.workers == sortedClaimants;
  authorities = map (slot: live.lanes.${slot}.journal.authority) routing.slots;
  validJournal =
    lane:
    let
      inherit (live.lanes.${lane}) journal;
    in
    journal.target == [
      "journal_${lane}"
      serviceFile
    ]
    && journal.epoch == 0;
  checkLane =
    lane:
    let
      inherit (live.lanes.${lane}) source ledger;
      inherit (live.lanes.${routing.primary lane}) journal;
      receipt = input."receipt_${lane}";
      # Do not silently upgrade existing ledgers or allow a fresh setup
      # with an old implicit limit. A saved legacy receipt and the separately
      # observed binding must agree exactly, along with the full policy.
      oldLimits = spec.lanes.${lane}.legacyEvaluationLimits or null;
      limits =
        if
          !routing.shared
          && saved != null
          && oldLimits != null
          &&
            ledger.binding == [
              "evaluation"
              oldLimits
            ]
        then
          oldLimits
        else
          topology.evaluationLimits.${lane};
      desired = setup {
        inherit lane;
        inherit (journal) authority;
        firstReceipt = if lane == "a" then null else receipt_a;
      };
      policy = [
        "managed-first-report-group-v2"
        [
          (registration source ledger [
            (builtins.toJSON [
              desired.project
              lane
            ])
          ])
          [
            [
              (registration managed managed [ ])
              [
                managed.wireHistory
                managed.scope
              ]
            ]
            desired.rule
          ]
        ]
      ];
      expected = {
        inherit (desired)
          host
          port
          project
          jobset
          reserveWhileCold
          groupedManaged
          scalerElection
          ;
        managedWarmQueue = {
          inherit (managed) scope wireHistory;
          inherit (desired) evaluationPlacement rule;
          destination = origin managed // {
            registry = desired.managed;
            ledger = desired.managed;
            pool = "warm";
            resourceLimits = realizationLimits;
          };
          evaluator = origin source // {
            registry = desired.source;
            inherit (desired) ledger invocationRange;
            pool = "evaluation";
            resourceLimits = limits;
          };
        }
        // lib.optionalAttrs (desired ? evaluationGroupBudget) { inherit (desired) evaluationGroupBudget; };
      };
    in
    source.allocation == [
      desired.invocationRange.owner
      # Registry bindings sort by first ID; the setup receipt retains lane order.
      (builtins.sort (a: b: a.first < b.first) desired.invocationRange.ranges)
    ]
    && source.first == spec.lanes.${lane}.first
    && source.last == spec.lanes.${lane}.last
    && ledger.lineage == source.ledgerHistory
    && ledger.policy == policy
    &&
      ledger.binding == [
        "evaluation"
        limits
      ]
    # setupResult echoes the primary endpoint with a Nat port. Nix equality
    # alone would also accept a floating-point port with the same value.
    && builtins.isInt (receipt.port or null)
    &&
      # For grouped setup, Hydra emits the election and cold-reservation
      # flags only when true. Omission must NOT accept a missing true flag.
      (
        {
          reserveWhileCold = false;
          scalerElection = false;
        }
        // receipt
      ) == expected;
  record = routing.binding // {
    version = 1;
    inherit
      sources
      bindings
      receipt_a
      receipt_b
      authorities
      ;
    safety_fingerprint = installationFingerprint {
      receiptA = receipt_a;
      receiptB = receipt_b;
      inherit authorities;
    };
    inherit (routing) successors;
  };
  legacy = removeAttrs record [
    "version"
    "bindings"
    "successors"
  ];
in
assert lib.assertMsg (
  (boot == null) != (saved == null)
) "Expected bootstrap output or a saved record";
assert lib.assertMsg (
  profiles == [
    "a"
    "b"
  ]
  && topology.exact profiles sources
) "Invalid installation profiles";
assert lib.assertMsg (
  validManaged
  && lib.length (lib.unique authorities) == 2
  && authorities == input.authorities
  && (!routing.shared || validAuthorities authorities)
) "Live fleet or journal authority mismatch";
assert lib.assertMsg (lib.all validJournal routing.slots) "Unexpected journal target or epoch";
assert lib.assertMsg (lib.all checkLane (
  if firstOnly then [ "a" ] else profiles
)) "Desired configuration, histories or setup receipts disagree";
assert lib.assertMsg (!routing.shared || !adoptLegacy) "No legacy adoption into shared evaluation";
if firstOnly then
  # The attachment gate must not treat an existing B source or ledger as a
  # fresh prefix just because its receipt is missing.
  saved == null
  && !adoptLegacy
  && topology.exact [ "authorities" "receipt_a" ] boot
  && topology.exact profiles live.lanes
  && topology.exact [ "journal" ] live.lanes.b
else
  assert lib.assertMsg (if adoptLegacy then saved == legacy else saved == null || saved == record)
    "Unsupported or changed installation record; restore original bindings or explicitly adopt a verified legacy record";
  record
