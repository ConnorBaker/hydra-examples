# Compile one trusted project using the *target* package set. Only immutable
# public inputs cross this boundary. No checkout or platform credentials.
{ pkgs, groupedPostgres }:
{
  project,
  selection,
  jobs ? null,
  jobsets ? null,
}:
let
  inherit (pkgs) lib;
  lane =
    key:
    {
      label,
      source,
      inputs ? { },
      cpu ? 4,
    }:
    let
      name = "${project}-${label}";
      # An input is a realized package output or a tracked data path. Retain
      # its Nix string context in the source, then use it as an inputSrc at
      # evaluation time. The worker never has to build the toolchain.
      file =
        p:
        assert lib.assertMsg (
          builtins.isPath p || lib.isDerivation p
        ) "Expected a package or public source path";
        if builtins.isPath p then
          builtins.path {
            path = p;
            name = builtins.baseNameOf p;
          }
        else
          "${p}";
      args = builtins.toJSON {
        inherit name;
        inherit (pkgs.stdenv.hostPlatform) system;
        source = file source;
        inputs = lib.mapAttrs (_: file) inputs;
      };
    in
    # Nix coerces sets with either special key instead of serializing a map.
    assert builtins.isPath source && builtins.isAttrs inputs;
    assert lib.assertMsg (
      !(inputs ? outPath || inputs ? __toString)
    ) "Reserved job input name: outPath or __toString";
    {
      job = { inherit label name cpu; };
      file = pkgs.writeText "site-${key}.nix" ''
        let
          site = builtins.fromJSON ${lib.strings.escapeNixString args};
          target = import (builtins.storePath site.source) {
            inherit (site) name system;
            inputs = builtins.mapAttrs (_: builtins.storePath) site.inputs;
          };
        in assert target.type == "derivation" && target.system == site.system && target.name == site.name;
           assert (target.outputs or [ "out" ]) == [ "out" ] && target.outputName == "out";
           { ci.job = target; }
      '';
    };
  # Names are for users. Never infer durable lane identities from name order,
  # or let listToAttrs silently discard an entry with a duplicate binding.
  slots =
    if jobsets == null then
      jobs
    else
      assert lib.assertMsg (
        builtins.isAttrs jobsets
        && lib.length (builtins.attrNames jobsets) == 2
        && lib.all (
          job:
          builtins.isAttrs job
          && !(job ? label)
          && builtins.elem (job.lane or null) [
            "a"
            "b"
          ]
        ) (builtins.attrValues jobsets)
      ) "Expected two named jobsets with explicit lane bindings and no label override";
      lib.mapAttrs' (
        label: job: lib.nameValuePair job.lane ((removeAttrs job [ "lane" ]) // { inherit label; })
      ) jobsets;
  built = lib.mapAttrs lane slots;
  sources = pkgs.linkFarm "hydra-fleet-jobs" (
    lib.mapAttrs' (k: v: lib.nameValuePair "${k}.nix" v.file) built
  );
  workload = {
    version = 1;
    inherit project;
    selection = {
      name = selection;
      output = "out";
    };
    jobs = lib.mapAttrs (_: v: v.job) built;
    inputs = lib.mapAttrs (_: v: "${v.file}") built;
    directory = "${sources}";
  };
  spec = import ../modules/hydra/policy.nix { inherit lib groupedPostgres workload; };
in
assert lib.assertMsg ((jobsets == null) != (jobs == null)) "Specify jobs or jobsets, not both";
assert lib.assertMsg (
  builtins.isAttrs slots
  &&
    builtins.attrNames slots == [
      "a"
      "b"
    ]
) "Expected exactly one binding for each physical jobset a, b";
builtins.seq spec {
  inherit spec workload sources;
  job = laneName: built.${laneName}.file;
}
