{
  pkgs,
  src,
  targets,
}:
# src is self.outPath (the tracked flake source). Pass attrNames, never the
# derivations: the x86_64-linux checks include this check itself.
pkgs.runCommand "hydra-docs"
  {
    nativeBuildInputs = [
      pkgs.bash
      pkgs.nix
      pkgs.python3
    ];
    targetNames =
      assert builtins.all builtins.isList (builtins.attrValues targets);
      builtins.toJSON targets;
  }
  ''
    export HOME="$TMPDIR" NIX_CONFIG='store = dummy://'
    cd ${src}
    python3 -IB tests/docs "$targetNames"
    touch "$out"
  ''
