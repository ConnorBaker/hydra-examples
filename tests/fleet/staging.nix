{ hydra, pkgs }:
let
  leaf = pkgs.writeText "staged-leaf" "payload";
  closure = pkgs.closureInfo { rootPaths = [ leaf ]; };
  lean = hydra.packages.${pkgs.stdenv.hostPlatform.system}.hydra-lean-runtime.interpreterFor [
    "services/managed-warm-worker-postgres/HydraManagedWarmWorkerPostgresMain.lean"
  ];
in
pkgs.runCommand "hydra-input-staging"
  {
    nativeBuildInputs = [
      pkgs.nix
      pkgs.jq
    ];
  }
  ''
    export HOME=$TMPDIR/home NIX_STATE_DIR=$TMPDIR/state NIX_CONF_DIR=$TMPDIR/conf
    mkdir -p "$HOME" "$NIX_CONF_DIR"
    export NIX_CONFIG='experimental-features = nix-command
    substituters =
    require-sigs = true'
    umask 077
    nix key generate-secret --key-name staging > staging.key
    nix key convert-secret-to-public < staging.key > staging.pub
    export NIX_CONFIG="$NIX_CONFIG
    trusted-public-keys = $(cat staging.pub)"
    src="local?root=$PWD/origin"
    # The .drv files are content-addressed. Use an input-addressed build
    # output as the transitive member whose signature is required.
    preload() {
      mkdir -p "$1/nix/store"
      cp -a ${leaf} "$1/nix/store/"
      nix-store --store "local?root=$PWD/$1" --load-db < ${closure}/registration
    }
    preload origin
    nix --store "$src" eval --impure --json --expr '
      let
        mk = name: input: derivation {
          inherit name;
          system = "x86_64-linux";
          builder = "/bin/sh";
          args = [ "-c" "exit 1" input ];
        };
        leaf = builtins.storePath "${leaf}";
        root = mk "root" (mk "middle" leaf);
      in { inherit (root) drvPath; output = root.outPath; transitive = leaf; }
    ' >selection.json
    drv=$(jq -er .drvPath selection.json)
    output=$(jq -er .output selection.json)
    leaf=$(jq -er .transitive selection.json)
    nix --store "$src" copy --derivation --to "file://$PWD/staging?secret-key=$PWD/staging.key&compression=none" "$drv"
    info=$(basename "$leaf" | cut -d- -f1).narinfo
    grep -q '^Sig: staging:' "staging/$info"
    cp -r staging missing
    rm "missing/$info"
    cp -r staging missing-root
    rm "missing-root/$(basename "$drv" | cut -d- -f1).narinfo"
    # Preserve the trusted root and direct dependency byte for byte. Only
    # the leaf's signature changes, once with the expected signer name.
    for variant in foreign same-name; do
      name=other
      if [[ $variant == same-name ]]; then name=staging; fi
      nix key generate-secret --key-name "$name" > "$variant.key"
      nix --store "$src" copy --to "file://$PWD/leaf-$variant?secret-key=$PWD/$variant.key&compression=none" "$leaf"
      cp -r staging "$variant"
      cp "leaf-$variant/$info" "$variant/$info"
      grep -q "^Sig: $name:" "$variant/$info"
      diff <(grep -v '^Sig:' "staging/$info") <(grep -v '^Sig:' "$variant/$info")
    done
    stage() {
      ${lean}/bin/hydra-lean --run ${./Staging.lean} ${pkgs.nix}/bin/nix ${pkgs.nix}/bin/nix-store \
        "file://$PWD/$1" "local?root=$PWD/$2" "$drv" "$output"
    }
    test "$(stage staging cold)" = "$drv"
    for variant in missing-root missing foreign same-name; do
      target=worker-$variant
      if [[ $variant == same-name ]]; then preload "$target"; fi
      if stage "$variant" "$target" >diagnostic 2>&1; then
        echo "Unexpectedly trusted $variant" >&2
        exit 1
      fi
      case "$variant" in
        missing-root) reason="path '$drv' is not valid" ;;
        missing) reason="path '$leaf' is not valid" ;;
        *) reason="path '$leaf' is untrusted" ;;
      esac
      grep -F "$reason" diagnostic || { cat diagnostic >&2; exit 1; }
      test ! -e "$target$drv"
      test ! -e "$target$output"
      test "$(stage staging "$target")" = "$drv"
      nix --store "local?root=$PWD/$target" path-info --sigs "$leaf" | grep -F 'staging:'
      cmp "$target$leaf" "$leaf"
      test ! -e "$target$output"
    done
    touch "$out"
  ''
