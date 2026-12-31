{
  name,
  system,
  inputs,
}:
derivation {
  inherit name system;
  builder = inputs.bash + "/bin/bash";
  inherit (inputs) catalog jq;
  args = [
    "-euc"
    ''
      "$jq/bin/jq" -ecS '
        if length > 0 and (map(.id) | unique | length) == length and
           all(.[]; (.id | type == "string") and (.title | type == "string"))
        then map({key:.id,value:.title}) | from_entries else error("invalid catalog") end
      ' "$catalog" > "$out"
    ''
  ];
}
