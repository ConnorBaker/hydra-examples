{ pkgs }:
let
  inputs = {
    inherit (pkgs) bash jq;
    catalog = ./catalog.json;
  };
in
{
  project = "catalog";
  selection = [
    "release"
    "artifact"
  ];
  jobsets = {
    manual = {
      inherit inputs;
      lane = "a";
      cpu = 2;
      source = ./manual.nix;
    };
    index = {
      inherit inputs;
      lane = "b";
      cpu = 3;
      source = ./index.nix;
    };
  };
}
