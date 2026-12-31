# Use an AWS profile from your own OpenTofu root

Call **one** profile as a child module in a **new** site root and state. The examples still work as standalone roots. In the site below, OpenTofu prefixes addresses with `module.fleet.`; standalone state has different addresses. Never move, import or rebind an installed fleet to try this. Keep the same caller, module name and provider configuration through retirement. See [support](support.md) for release status. Infrastructure, including live plans, needs separate authorization.

## Pin the package

Replace `RECIPES_COMMIT` with the full reviewed **recipes** commit used by your Nix input, not the Hydra revision inside its lock. The `//` selects a directory **inside** that Git package. Alternatively use a literal local source such as `../recipes/recipes/aws-managed-vm` pointing into the same verified, complete pin. Preserve siblings, relative symlinks (notably `managed-ec2/fleet.tf` → [nixos-ha/fleet.tf](../examples/nixos-ha/fleet.tf)) and non-HCL files. A copy of just one example lacks the shared modules and delivery code.

This `main.tf` accepts the [managed sample](../examples/managed-ec2/example.tfvars.json) with site values, a reviewed `nixos_ami_id` and the operator's **public** `ssh_public_key`. It uses the profile's default region `us-east-2`. As in [plan and inventory](ec2.md#plan-and-inventory), keep the private variable file outside source control. `-var-file` and `TF_VAR_*` set **root** variables only; declare and forward every setting you use. Keep `static_fleet` as `any` so type conversion cannot strip unexpected fields or normalize quoted counts before validation.

```hcl
terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = {
      source  = "registry.terraform.io/hashicorp/aws"
      version = "~> 6.0"
    }
    archive = {
      source  = "registry.terraform.io/hashicorp/archive"
      version = "~> 2.7"
    }
  }
}

variable "name" { type = string }
variable "nixos_ami_id" { type = string }
variable "ssh_public_key" { type = string }
variable "hydra_hostname" { type = string }
variable "certificate_arn" { type = string }
variable "static_fleet" { type = any }
variable "shared_evaluation" { type = bool }
variable "warm_workers" { type = number }
variable "hydra_project" {
  type    = string
  default = "demo"
}
variable "fleet_history" {
  type    = string
  default = null
}

provider "aws" {
  region = "us-east-2"
  default_tags { tags = { Project = var.name, Deployment = "managed-ec2" } }
}

module "fleet" {
  source = "git::https://github.com/ConnorBaker/hydra-recipes.git//recipes/aws-managed-vm?ref=RECIPES_COMMIT"

  name              = var.name
  nixos_ami_id      = var.nixos_ami_id
  ssh_public_key    = var.ssh_public_key
  hydra_hostname    = var.hydra_hostname
  certificate_arn   = var.certificate_arn
  static_fleet      = var.static_fleet
  shared_evaluation = var.shared_evaluation
  warm_workers      = var.warm_workers
  hydra_project     = var.hydra_project
  fleet_history     = var.fleet_history
}

output "deployment" { value = module.fleet.deployment }
output "alb_dns_name" { value = module.fleet.alb_dns_name }
output "hydra_hostname" { value = module.fleet.hydra_hostname }
output "rds_admin_secret_arn" { value = module.fleet.rds_admin_secret_arn }
output "trigger_queue_url" { value = module.fleet.trigger_queue_url }
output "trigger_dlq_url" { value = module.fleet.trigger_dlq_url }
```

For another **fresh** site, use the same package convention:

- [NixOS HA](../examples/nixos-ha/main.tf): select `//recipes/aws-self-managed`, omit `archive`, `warm_workers`, `hydra_project` and the last three outputs. Forward `receiver_ipv4` if using the [independent receiver](../examples/nixos-ha/README.md#independent-receiver). Choose it before provisioning.
- [EKS](../examples/eks-fleet/main.tf): select `//recipes/aws-kubernetes`, omit `archive` and replace the EC2 arguments and outputs. Supply `eks_admin_principal_arn`. For the [elastic sample](../examples/eks-fleet/example.tfvars.json) forward `name`, `shared_evaluation`, `service_instance_type`, `control_cpu_targets`, `manage_metrics_server` and `builder_pools` explicitly. Omit `eks_admin_cidrs` for a private API. Only forward a reviewed nonempty list if a public API endpoint restricted to those CIDRs is authorized; the sample CIDR is a placeholder. For optional internal HTTPS pass both `hydra_hostname` and `certificate_arn`; [DNS](../examples/eks-fleet/dns/README.md) is a separate root. Re-export `eks_fleet` and `builder_budget` unchanged from `module.fleet`.

## Managed EC2 project binding

For the stock example omit `hydra_project` (`demo`). For a **fresh** custom fleet, set it in the first plan to the exact Hydra project from the site's pinned Nix workload, for example `"hydra_project": "catalog"`. Use 1–63 lowercase ASCII letters, digits or hyphens, starting with a letter and ending with a letter or digit. This sets **only** the Lambda route and its inventory binding. It does not define the workload, install jobsets, authorize a caller or prove the history. Use the matching site operator, not the stock operator.

Check `deployment.workload_project` (omitted for `demo`) and Lambda's `JOBSETS` (`https://HOST/api/v1/jobsets/catalog` in this example) against the original workload before installation and again before activation. Stop on a mismatch. Keep the project fixed, including on every plan with `fleet_history` set. Never repoint an installed queue, reuse a history or edit the output to make it match.

## What the site owns

- **Providers.** The `recipes/` modules inherit your root’s default AWS provider. Set its region to the same value passed to the module, set `Deployment` to the actual profile (`nixos-ha`, `managed-ec2` or `eks-fleet`) and enforce account restrictions there. The standalone `examples/` roots supply their own provider and are **not** these module entry points. Use a dedicated, verified AWS credential chain for the intended account and provisioning role. Pass `region` to the module if different. Managed EC2 also uses the default `archive` provider, which runs locally.
- **Tooling.** Use the release's OpenTofu; the constraints above are not locks. Review and retain the site's `.terraform.lock.hcl` with authenticated provider checksums for the relevant platforms. Provider checksums do not verify the recipes pin. For a disposable syntax/schema check run `tofu -chdir="$root" init -backend=false -input=false` then `tofu -chdir="$root" validate`. Initialization still needs the package and plugins: for offline use supply the local pin and a trusted filesystem mirror via `TF_CLI_CONFIG_FILE` for the exact registry addresses above. Disabling the backend does **not** mock providers or prevent remote access. Keep tests isolated from credentials, metadata and live endpoints. Use root-level `mock_provider "aws"` for tests with the `recipes/` entry points.
- **State.** Configure the backend in the **site root** before real initialization, never inside the package. Use a distinct encrypted, locked, backed-up state with restricted access. If adapting the [S3 example](../backend.s3.tf.example), choose a unique key even in the default workspace. Backend credentials are resolved separately from the child provider; keep secrets out of HCL, backend arguments, variables and Git. Verify the backend, workspace, region and caller independently. Protect `.terraform/`, state, plans and outputs. Never share working directories between installs or concurrent runs.
- **Lambda artifact.** [Managed delivery](../examples/managed-ec2/delivery.tf) reads both Python sources and queue policy from the module package. The archive provider writes `.hydra-trigger.zip` in the writable **site root**, not the source package or the shell's original directory before `-chdir`. Ignore it in Git. Preserve the exact ZIP with the saved plan through apply; don't regenerate or substitute it.

## Operator handoff

Use the site root for `tofu -chdir="$root" ...`. After separately approved provisioning, take the **value** of `output -json deployment` (EC2) or `output -json eks_fleet` (EKS), not the all-output envelope or a mock plan. The [VM operator](../scripts/deploy-ec2.sh) takes the reviewed deployment JSON, not a root directory. Pass the initialized site root to the [cluster operator](../scripts/deploy-eks-fleet.sh) with `--root "$root" --state-dir "$state"` before the command. `--state-dir` selects private operator evidence, not a backend, workspace or cluster. The DNS observer rechecks that same root. See [site operators](consumer.md).
