# Exercise the image command itself, without building an image or fabricating
# a second implementation of the jq pipeline. Capture writeShellScriptBin's
# argument, replacing only packaging and container-local paths. When C1 moves
# the command out of Nix this adapter should read that same entry point.
{ lib }:
let
  entry = import ../../examples/eks-fleet/image.nix {
    hydra = { };
    pkgs = {
      inherit lib;
      bash = "/unused";
      coreutils = "/unused";
      linkFarm = _: _: "/unused";
      writeText = _: _: "/unused";
      writeShellScriptBin = name: text: { inherit name text; };
      buildEnv =
        { paths, ... }:
        lib.findFirst (p: (p.name or null) == "hydra-fleet") (throw "Missing image entry point") (
          lib.reverseList paths
        );
      dockerTools = {
        fakeNss.override = _: { };
        caCertificates = { };
        buildLayeredImage = { contents, ... }: (builtins.head contents).text;
      };
    };
  };
in
builtins.replaceStrings
  [ "/tmp/bootstrap" "/tmp/roster" "/dev/termination-log" "/bin/bash " ]
  [ "./bootstrap" "./roster" "./termination-log" "bash " ]
  entry
