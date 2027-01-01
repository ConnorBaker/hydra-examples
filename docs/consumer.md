# Deploy your own project

**Candidate, for local qualification only.** Start in an independent Git repository, not inside operator state. The [catalog template](../templates/project/) builds a sorted manual and a validated search index from a public JSON file. No Hydra or Recipes fork is needed. Use only trusted, reviewed sources. Evaluation is impure and the staging process executes the supplied Nix expressions. Never pass secrets, state, untrusted PRs or a whole development checkout.

## Local preflight

Set `REV` to a reviewed full **Recipes** Git revision containing the template. Create an empty directory and use Nix with flakes enabled. Resolve dependencies only from approved sources. The consumer's lock is separate from the distribution lock; compare the actual Hydra and nixpkgs revisions and hashes before use.

```bash
set -euo pipefail
[[ ${REV:?} =~ ^[0-9a-f]{40}$ ]]
repo="github:ConnorBaker/hydra-recipes/$REV"
nix flake init -t "$repo#project"
sed -i "s|github:ConnorBaker/hydra-recipes|$repo|" flake.nix
nix flake lock
git init
git add flake.nix flake.lock project.nix manual.nix index.nix catalog.json
nix eval --no-update-lock-file --json .#lib.identity
nix eval --no-update-lock-file --json .#lib.lanes
```

Review and commit the six files. Verify the clean commit and both locks against independently reviewed revisions; do not rely on the mutable default branch. From the matching **Recipes** checkout, [recompute the private site manifest](releases.md#private-site-manifest). For the unchanged template, follow [catalog qualification](testing.md#catalog-qualification) before modifying any project or provisioning anything.

## Define the workload

`recipes.lib.mkSite (import ./project.nix)` takes a function of `{ pkgs }` using the target's pinned package set. Edit [project.nix](../templates/project/project.nix), not the operators. For example, these are the two bindings in the catalog:

```nix
{ inputs }:
{
  jobsets.manual = { lane = "a"; cpu = 2; source = ./manual.nix; inherit inputs; };
  jobsets.index = { lane = "b"; cpu = 3; source = ./index.nix; inherit inputs; };
}
```

Choose one spelling: `jobsets.<label>.lane` as above, **or** the original `jobs.<lane>.label` (e.g. `jobs.a.label = "manual"` with the same source, inputs and CPU). Both normalize to the same physical workload for identical values. Both slots must be present exactly once. The compiler rejects a third jobset, duplicate lane, missing lane, label override or simultaneous definitions. It never assigns slots by sorting labels. A new consumer commit still needs review even when the workload is unchanged.

- `project` and each distinct job label are 1–63 lowercase ASCII letters, digits or hyphens, starting with a letter and ending with a letter or digit. The wire routes are `/api/v1/jobsets/catalog/a` and `/api/v1/jobsets/catalog/b` for the sample. `lib.lanes` maps `manual → a`, `index → b`. Job labels are **not** additional API names. This grouped deployment fixes two physical journals, jobset IDs `a,b`, allocations and a single common selection.
- `selection` is an ordered nonempty list of up to sixteen Nix attribute names. Each is 1–63 ASCII letters, digits, `_` or `-`, starting with a letter or `_`. `__functor` is reserved at every depth. Output is `out`. A job's positive integer `cpu` is its evaluation admission limit (default 4), not machine sizing. Account for both lanes and successor attempts; verify the actual evaluation and database budgets separately.
- Each `source` is a tracked, self-contained Nix file accepting `{ name, system, inputs }`, returning **one** ordinary derivation with those exact name and system, and only `out`. The site assigns `PROJECT-LABEL` as the store name. Declare tools as package outputs and data as tracked paths under `inputs`. The input names `outPath` and `__toString` are reserved by Nix. No undeclared imports, ambient paths, network, IFD, plugins, dynamic derivations or assumed caches. See [manual](../templates/project/manual.nix) and [index](../templates/project/index.nix). `builtins.storePath` binds the declared inputs; Nix computes and transports their transitive store references. Check that the job actually references the intended data.

The [compiler](../nix/workload.nix) exposes `ci.job` for the original staging command. The [policy](../modules/hydra/policy.nix) uses Iets `--select` to report that same derivation at `release.artifact` in this example. `recipes.lib.mkWorkload { system = "aarch64-linux"; configuration = import ./project.nix; }` is for local source trials and the opt-in [ARM catalog drill](testing.md#native-catalog-guests); it does **not** change deployment architecture. Build the deployed pair on a trusted x86_64 Linux builder. Before any writer, verify each staged `.drv`, system, selection and resulting bytes independently. Keep the full source closure under a GC root. A changed source, label, tool, data, route, selection or limit requires a **fresh**, separately approved installation.

## Site handoff

Use the [AWS](tofu-aws.md) or [Azure/Google Cloud](tofu-cloud.md) child modules from the same full Recipes revision. Use one new, isolated backend per root. Never point a new module at an old installation. Follow the [profile guides](../README.md#choose-a-recipe) for all platform and operator checks, with these substitutions:

- Use the **site's** `vm` and `kubernetes` apps. Running the identically named apps at the Recipes root selects the stock sample. `vm` accepts the full path to the reviewed deployment JSON from any working directory; for managed EC2 supply the matching `hydra_project` at first plan. `lib.mkVmFleet deployment` projects the site-bound inventory and NixOS systems. Before installation build `packages.x86_64-linux.workload-sources` and make that exact closure available on the provisioner. Deploy the site's `nixosModules.capacity` on managed supervisors and use `lib.mkReceiver` plus its `cloud-recover` for recovery. Keep the original trusted releases for older receipts.
- Use `kubernetes --context CTX [--cloud azure|gcp] --root DIR --state-dir STATE COMMAND ...`. `DIR` must contain the caller's `main.tf` and its initialized backend. `STATE` is separate private evidence. Expose `eks_fleet` on AWS or `deployment` on the other clouds. Publish the **site's** x86_64 `controller-image` (portable Nix on every cloud) with its matching `worker-image` and, on AKS/GKE, `cloud-cache-image`. Retain role-specific registry manifest digests, not tags or archive hashes. The operator checks exact source paths and evaluator arguments before delivering setup credentials; an image response alone does not establish provenance. `lib.mkKubernetes {}` projects the same workload. For external staging populate the exact same signed input closure, not a re-evaluated revision.
- For Azure and Google use the site's `cloud-delivery` or `cloud-delivery-image` and the original history-qualified queue contract. For AWS, check Lambda's project route. Use the same authenticated trigger on reconciliation, never a new smoke submission. Run both independent signed recovery checks. Keep publication and staging trust distinct.

Record the [verified private site manifest](releases.md#private-site-manifest), consumer Git SHA and lock, `lib.identity`, the actual controller and worker closure or image identities, source hashes and provider evidence. `lib.identity` binds the workload, not the entire deployment. Compare proposals with [offline change review](lifecycle.md#offline-change-review). No profile has been qualified for live upgrades or hosted use by this example.
