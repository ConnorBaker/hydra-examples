# The public profile selects the same physical lanes with a different project,
# CPU limits and jobs. No store builds or credential-bearing inputs here.
{ pkgs, hydra }:
let
  inherit (pkgs) lib;
  inherit (hydra.lib) groupedPostgres groupedKubernetes;
  named = import ../templates/project/project.nix { inherit pkgs; };
  # Same consumer expressed in the original physical-slot form. Lexical
  # order of logical names is deliberately the reverse of lane order.
  job = label: removeAttrs named.jobsets.${label} [ "lane" ] // { inherit label; };
  config = {
    inherit (named) project selection;
    jobs = {
      a = job "manual";
      b = job "index";
    };
  };
  compile = import ../nix/workload.nix { inherit pkgs groupedPostgres; };
  inherit (compile config) workload spec;
  failed =
    override:
    !(builtins.tryEval (builtins.deepSeq (compile (lib.recursiveUpdate config override)).workload true))
    .success;
  verify =
    sharedEvaluation:
    let
      f = import ../examples/eks-fleet/manifests.nix {
        inherit
          lib
          groupedPostgres
          groupedKubernetes
          workload
          sharedEvaluation
          ;
        portable = true;
      };
      sources = lib.genAttrs [ "a" "b" ] (lane: {
        source = "${workload.directory}/${lane}.nix";
        inherit (spec) evaluationArgs;
      });
      boot = f.bootstrapConfig { inherit sources; };
      check =
        lane: cpu:
        let
          setup = boot."setup_${lane}";
          journal = boot."eval_${lane}";
        in
        setup.project == "catalog"
        && setup.jobset == lane
        &&
          setup.rule.name == [
            "release"
            "artifact"
          ]
        && setup.rule.output == "out"
        &&
          setup.evaluationResourceLimits == [
            {
              name = "cpu";
              maximum = cpu;
            }
          ]
        && setup.host == "eval-${if sharedEvaluation then "a" else lane}.hydra-fleet.svc.cluster.local"
        && journal.postgresJournal.service == "journal_${lane}"
        &&
          journal.profiles == map (k: sources.${k} // { key = "lane-${k}"; }) [
            "a"
            "b"
          ];
    in
    check "a" 2 && check "b" 3;
in
assert verify false && verify true;
assert (compile named).workload == workload && (compile named).spec == spec;
assert lib.all
  (candidate: !(builtins.tryEval (builtins.deepSeq (compile candidate).workload true)).success)
  [
    (removeAttrs named [ "jobsets" ])
    (named // { inherit (config) jobs; })
    (named // { jobsets = removeAttrs named.jobsets [ "index" ]; })
    (lib.recursiveUpdate named { jobsets.extra = named.jobsets.manual; })
    (lib.recursiveUpdate named { jobsets.manual.lane = "b"; })
    (lib.recursiveUpdate named { jobsets.manual.lane = "c"; })
    (lib.recursiveUpdate named { jobsets.manual.label = "collision"; })
  ];
assert workload.inputs.a != workload.inputs.b;
assert
  (compile (lib.recursiveUpdate config { jobs.b.inputs.catalog = ../templates/project/manual.nix; }))
  .workload.directory != workload.directory;
assert lib.all failed [
  { project = ""; }
  { project = "foreign/project"; }
  { selection = [ ]; }
  { selection = [ "x; abort" ]; }
  { selection = [ "__functor" ]; }
  {
    selection = [
      "release"
      "__functor"
    ];
  }
  { jobs.a.cpu = 0; }
  { jobs.b.cpu = true; }
  { jobs.b.label = "manual"; }
  { jobs.c = config.jobs.b; }
  { jobs.a.inputs.outPath = ../templates/project/catalog.json; }
  { jobs.b.inputs.__toString = ../templates/project/catalog.json; }
  { jobs.a.inputs.home = "/tmp/site"; }
];
true
