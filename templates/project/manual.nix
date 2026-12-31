{
  name,
  system,
  inputs,
}:
# The declared tools and data are ordinary store inputs. No network or
# evaluation-time builds are needed to realize this derivation.
derivation {
  inherit name system;
  builder = inputs.bash + "/bin/bash";
  inherit (inputs) catalog jq;
  args = [
    "-euc"
    ''
      "$jq/bin/jq" -er 'sort_by(.id)[] | "* \(.title) (\(.id))"' "$catalog" > "$out"
    ''
  ];
}
