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
  jobs = {
    a = {
      inherit inputs;
      label = "manual";
      cpu = 2;
      source = ./manual.nix;
    };
    b = {
      inherit inputs;
      label = "index";
      cpu = 3;
      source = ./index.nix;
    };
  };
}
