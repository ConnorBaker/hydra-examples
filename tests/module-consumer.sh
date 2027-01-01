# shellcheck shell=bash
# From a clean checkout, with test-terraform's mirror or warmed plugin cache.
# One synthetic caller for all five entry points; never combine sites in real state.
set -euo pipefail
umask 077
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
# Keep even a misplaced path.module archive out of the checkout.
mkdir "$work/pin"
cp -R recipes "$work/pin/"
ln -s "$PWD/examples" "$PWD/modules" "$work/pin/"
config=${TF_CLI_CONFIG_FILE:-}
if [[ -n $config ]]; then
  config=$(realpath -e -- "$config")
else
  config=$work/tofu.rc
  cache=$(realpath -e -- "${TF_PLUGIN_CACHE_DIR:?expected a provider mirror or populated cache}")
  printf 'provider_installation {\n  filesystem_mirror {\n    path = %s\n  }\n}\n' \
    "$(jq -Rn --arg cache "$cache" '$cache')" >"$config"
fi
# No ambient TF_VAR_*, CLI flags, data directories, logins or plugin cache writes.
check() {
  env -i PATH="$PATH" HOME="$work" TMPDIR="$work" TF_CLI_CONFIG_FILE="$config" CHECKPOINT_DISABLE=1 \
    AWS_EC2_METADATA_DISABLED=true GOMAXPROCS=1 tofu -chdir="$work" "$@"
}
cat >"$work/main.tf" <<'HCL'
terraform {
  required_providers {
    aws     = { source = "registry.terraform.io/hashicorp/aws" }
    archive = { source = "registry.terraform.io/hashicorp/archive" }
    azurerm = { source = "registry.terraform.io/hashicorp/azurerm" }
    google  = { source = "registry.terraform.io/hashicorp/google" }
  }
}
provider "azurerm" {
  features {}
}
locals {
  key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA fixture"
  vm  = jsondecode(file("pin/examples/managed-ec2/example.tfvars.json"))
}
module "fleet" {
  source            = "./pin/recipes/aws-managed-vm"
  providers         = { aws = aws, archive = archive }
  hydra_project     = "catalog"
  hydra_hostname    = local.vm.hydra_hostname
  certificate_arn   = local.vm.certificate_arn
  shared_evaluation = local.vm.shared_evaluation
  static_fleet      = local.vm.static_fleet
  ssh_public_key    = local.key
  nixos_ami_id      = "ami-00000000000000001"
}
module "ha" {
  source          = "./pin/recipes/aws-self-managed"
  providers       = { aws = aws }
  hydra_hostname  = "ha.example.invalid"
  certificate_arn = local.vm.certificate_arn
  static_fleet    = local.vm.static_fleet
  ssh_public_key  = local.key
  nixos_ami_id    = "ami-00000000000000001"
}
module "eks" {
  source                  = "./pin/recipes/aws-kubernetes"
  providers               = { aws = aws }
  eks_admin_principal_arn = jsondecode(file("pin/examples/eks-fleet/example.tfvars.json")).eks_admin_principal_arn
}
module "azure" {
  source    = "./pin/recipes/azure"
  providers = { azurerm = azurerm }
  site      = merge(jsondecode(file("pin/examples/azure/fleet/nixos-ha.tfvars.json")).site, { ssh_public_key = local.key })
}
module "gcp" {
  source    = "./pin/recipes/gcp"
  providers = { google = google }
  site      = merge(jsondecode(file("pin/examples/gcp/fleet/nixos-ha.tfvars.json")).site, { ssh_public_key = local.key })
}
output "deployment" { value = module.fleet.deployment }
output "eks_fleet" { value = module.eks.eks_fleet }
HCL
# Use only schema-valid provider values needed for the closed layouts. The
# standalone suites keep the per-resource scenarios and negative controls.
cat >"$work/caller.tftest.hcl" <<'HCL'
mock_provider "aws" {
  mock_data "aws_partition" { defaults = { partition = "aws" } }
  mock_data "aws_availability_zones" { defaults = { names = ["us-east-2a", "us-east-2b", "us-east-2c"] } }
  mock_data "aws_ec2_instance_type" { defaults = { default_vcpus = 8, memory_size = 16384, supported_architectures = ["x86_64"] } }
  mock_resource "aws_lb" { defaults = { arn = "arn:aws:elasticloadbalancing:us-east-2:123456789012:loadbalancer/app/mock/0000000000000000" } }
  mock_resource "aws_lb_target_group" { defaults = { arn = "arn:aws:elasticloadbalancing:us-east-2:123456789012:targetgroup/mock/0000000000000000" } }
  mock_resource "aws_iam_role" { defaults = { arn = "arn:aws:iam::123456789012:role/mock" } }
  mock_resource "aws_lambda_function" { defaults = { arn = "arn:aws:lambda:us-east-2:123456789012:function:mock" } }
  mock_resource "aws_sqs_queue" { defaults = { arn = "arn:aws:sqs:us-east-2:123456789012:mock" } }
  mock_resource "aws_launch_template" { defaults = { id = "lt-00000000000000001", latest_version = 1 } }
  mock_resource "aws_route53_record" { defaults = { fqdn = "managed.example.invalid." } }
  mock_resource "aws_db_instance" {
    defaults = { master_user_secret = [{
      secret_arn    = "arn:aws:secretsmanager:us-east-2:123456789012:secret:mock"
      secret_status = "active"
      kms_key_id    = "arn:aws:kms:us-east-2:123456789012:key/00000000-0000-0000-0000-000000000000"
    }] }
  }
  mock_resource "aws_eks_node_group" {
    defaults = { resources = [{ autoscaling_groups = [{ name = "builder" }], remote_access_security_group_id = "" }] }
  }
}
mock_provider "azurerm" {
  mock_resource "azurerm_resource_group" { defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test" } }
  mock_resource "azurerm_storage_container" { defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Storage/storageAccounts/store/blobServices/default/containers/hydra" } }
  mock_resource "azurerm_network_interface" { defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Network/networkInterfaces/nic" } }
  mock_resource "azurerm_network_security_group" { defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Network/networkSecurityGroups/nsg" } }
  mock_resource "azurerm_lb" { defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.Network/loadBalancers/lb" } }
  mock_resource "azurerm_user_assigned_identity" {
    defaults = {
      id           = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/test/providers/Microsoft.ManagedIdentity/userAssignedIdentities/test"
      principal_id = "11111111-1111-1111-1111-111111111111"
      client_id    = "22222222-2222-2222-2222-222222222222"
      tenant_id    = "33333333-3333-3333-3333-333333333333"
    }
  }
}
mock_provider "google" {
  mock_data "google_compute_subnetwork" {
    defaults = { self_link = "https://www.googleapis.com/compute/v1/projects/example-project/regions/us-central1/subnetworks/hydra-nodes", ip_cidr_range = "10.63.3.0/24", network = "projects/example-project/global/networks/private-vpc", private_ip_google_access = true }
  }
  mock_resource "google_service_account" { defaults = { email = "consumer@example-project.iam.gserviceaccount.com" } }
  mock_data "google_project_organization_policy" { defaults = { boolean_policy = [{ enforced = true }] } }
}
run "caller" {
  command = plan
  assert {
    condition = (
      output.deployment.workload_project == "catalog" && module.ha.deployment.profile == "nixos-ha" &&
      output.eks_fleet.cluster == "hydra-eks-fleet" && module.azure.deployment.provider == "azure" && module.gcp.deployment.provider == "gcp"
    )
    error_message = "Expected the five public children and the caller's workload binding."
  }
}
HCL
check init -backend=false -input=false
check validate
if ! check test -json -verbose >"$work/plan"; then
  jq -r 'select(.type == "diagnostic") | .["@message"], .diagnostic.detail' "$work/plan" >&2
  exit 1
fi
jq -c 'select(.test_abstract or .test_run or .test_summary) | {(.type): .[.type]}' "$work/plan" |
  jq -ces --argjson suites '["caller.tftest.hcl"]' -f tests/results.jq
jq -es '
  def planned($addr): .[] | .test_plan.resource_changes[]? | select(.address == $addr) | .change.after;
  ([planned("module.fleet.aws_lambda_function.delivery").environment[0].variables] ==
    [{JOBSETS:"https://managed.example.invalid/api/v1/jobsets/catalog", FLEET_HISTORY:"inactive"}] and
   [planned("module.fleet.aws_lambda_event_source_mapping.triggers").enabled] == [false])
  or error("Expected the closed catalog Lambda route in module.fleet")' "$work/plan" >/dev/null
# archive is local, not mocked. Verify the real ZIP in the caller, not the package.
python3 -IB - "$work/.hydra-trigger.zip" <<'PY'
import pathlib, sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as archive:
    assert sorted(archive.namelist()) == ['grouped.py', 'runner.py']
    for path in map(pathlib.Path, ['examples/managed-ec2/grouped.py', 'modules/hydra/runner.py']):
        assert archive.read(path.name) == path.read_bytes()
PY
echo 'External caller: five public modules, closed catalog route and Lambda ZIP passed'
