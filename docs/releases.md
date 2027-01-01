# Hydra Recipes release policy

**Unreleased.** These are requirements for maintainers, not evidence of a release. Check [support status](support.md) before choosing a profile.

## License and distribution

The original Recipes code and documentation are [MIT licensed](../LICENSE). Include the copyright and license notice with copies or substantial portions. That grant does not relicense [Hydra](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/COPYING), third-party binaries, inputs or consumer workloads. Before distributing any assembled artifact, inventory what it contains and meet each component’s source, notice and redistribution requirements. The project has **not** authorized an official release or registry publication.

## Versions and compatibility

Version Recipes using [SemVer](https://semver.org/spec/v2.0.0.html), independently of Hydra, the chart, provider versions and persisted record formats. This development checkout promises no stable Recipes interface. For `0.x.y` releases:

- Increase the patch number (`y`) for backward-compatible fixes. Increase the minor number (`x`) and reset `y` to zero for new features, deprecations or breaking changes. A minor update can require changes to consumer configuration.
- List the public interface of each release: documented flake outputs and arguments, NixOS options, OpenTofu module inputs and outputs, operator commands, defaults and machine-readable results. Within a minor line, preserve those contracts. Preserve the [sample signatures](../tests/baseline/compare.py) and test independent consumers. Never refresh a baseline to hide a regression. Internal helpers, incidental file layout, human-readable logs and features marked experimental are not stable interfaces.
- Record changes and their affected profiles under [Unreleased](../CHANGELOG.md#unreleased) before merging. Explain breaking changes and the action required of consumers. Announce deprecation with the replacement or safe exit and the earliest removal version. Normally remove only in a later minor version. A safety issue can require immediate withdrawal; record the scope and operator action.

Interface compatibility is for **fresh installations**, not saved OpenTofu state, databases, operator directories, receipts or an installed fleet. Even a patch does not authorize an in-place upgrade, mixed binaries or rollback. Pin the exact commit and lock; follow the [recovery boundaries](support.md#recovery-boundaries) for existing installations.

## Recompute the candidate manifest

On Linux, use a **reviewed**, clean, full Git checkout of the Recipes commit, not a consumer flake or operator directory. Independently check the expected commit and lock digest. Use the [offline controls](ci.md#before-enabling-the-offline-job): preload the locked inputs, fetcher cache and CLI dependencies, deny network access to the client and daemon and disable substitutes and remote builders. `--offline` alone is not a firewall. Keep the checkout fixed and evidence outside it.

```bash
set -euo pipefail
umask 077
git rev-parse HEAD
sha256sum flake.lock
cli=$(nix build --offline --no-update-lock-file --no-write-lock-file --no-link \
  --builders '' --max-jobs 1 --cores 1 --print-out-paths .#recipes-manifest)/bin/recipes-manifest
evidence=$(mktemp -d)
"$cli" create >"$evidence/candidate.json"
"$cli" verify "$evidence/candidate.json"
sha256sum "$evidence/candidate.json"
```

The [command](../scripts/release-manifest.sh) pins the lock at CLI build time. Stock and site checks require the exact packaged CLI path for the current checkout and host platform. Run the store executable directly or through its symlink, not a copied script. It evaluates the exact local Git revision, checks the lock and input identities and records `0.0.0-unreleased+git.<commit>` (a development identifier, not an allocated release), the source NAR hash, lock SHA-256, Hydra and nixpkgs revisions and NAR hashes, Nix version, and `x86_64-linux` Recipes packages and grouped Hydra services. `verify` recomputes and compares exact bytes including the final newline. Never take a revision, executable or key from the file being checked. To exercise refusals in a temporary Git repository run `bash tests/release.sh "$cli"` from the same root.

`drv` and `out` are **evaluated paths**, not proof of builds, reproducibility, image digests or chart contents. `create` covers stock packages only. Separately record builder identity, build logs and reuse, measured closure NAR hashes, chart archive SHA-256 and the actual registry manifest digest per image role and platform. Bind the custom input lock, workload, adapter and image identities to private site evidence when applicable. No profile is promoted by this file.

## Private site manifest

Use the same Linux CLI and offline controls, still at the **Recipes** root. Set `project` to a separate, reviewed, clean, full Git checkout of the [consumer](consumer.md) with the template interface: `project.nix`, `lib.identity`, `lib.lanes`, `nixosModules.capacity`, the site packages and both `x86_64-linux` apps. The committed `flake.nix` must pin `recipes` to the full Recipes commit (`github:ConnorBaker/hydra-recipes/REV` or `git+file:///absolute/path?rev=REV` for a local trial). Keep the original committed consumer lock and preload its exact inputs, including the Recipes source. Do not regenerate the lock, override inputs or change a recorded local URL for verification.

```bash
git -C "${project:?}" rev-parse HEAD
sha256sum "$project/flake.lock"
"$cli" create-site "$project" >"$evidence/site.json"
"$cli" verify-site "$project" "$evidence/site.json"
sha256sum "$evidence/site.json"
```

Independently check **both** revisions and lock digests. The site commands check the CLI store path, the consumer’s Recipes pin and the full nested Recipes lock against the stock checkout. They compare the exported identity, lanes and `x86_64-linux` package and operator program paths with `recipes.lib.mkSite (import ./project.nix)` recomputed from those sources. The stock fields remain; `site` adds the consumer `source` (revision, NAR hash and lock SHA-256), `recipes` (revision and NAR hash), `identity`, `lanes`, `operators` and `packages`, including the site controller, worker and workload sources. `site.capacity` records the default supervisor package and generated unit for a minimal x86_64 NixOS host with the exported module enabled. A stock module substituted for the site module, or a changed unit with the same package, must fail. Check actual host overrides and effective permissions separately; this does not verify arbitrary Nix functions, unrelated exports or a complete host. Keep this evidence **private**. This does not audit the consumer code, check app behavior, build jobs or prove what was staged or deployed. Retain the [site handoff evidence](consumer.md#site-handoff) separately.

## Detached signatures

**No release signing identity is designated here.** Keep publication on hold. Only with explicit approval, use an existing dedicated release key on the offline signer. For example, with GnuPG in the evidence directory:

```bash
gpg --batch --local-user "${release_fingerprint:?}" --armor --detach-sign candidate.json
```

On a separate trusted verifier, provision a keyring containing **only** the independently approved, current release identity. Check its full fingerprint, scope, expiry and revocation status out of band. At the independently reviewed commit, verify the signature, then recompute with the locally built CLI. Use absolute paths for the keyring, evidence directory and CLI:

```bash
gpgv --keyring "${approved_keyring:?}" "${evidence:?}/candidate.json.asc" "$evidence/candidate.json" &&
  "${cli:?}" verify "$evidence/candidate.json"
```

Require success at each step. This authenticates the candidate bytes, **not** the separate build and [qualification records](qualification.md) or approval to publish. Bind their reviewed references and digests in the final signed release manifest.

For `site.json` use the same detached-signature procedure with a **separately approved site provenance identity** and its own verifier keyring, not a staging, cache or release key. On the offline signer in the evidence directory, then independently at the reviewed Recipes root:

```bash
gpg --batch --local-user "${site_fingerprint:?}" --armor --detach-sign site.json
```

```bash
gpgv --keyring "${site_keyring:?}" "${evidence:?}/site.json.asc" "$evidence/site.json" &&
  "${cli:?}" verify-site "${project:?}" "$evidence/site.json"
```

## Before publication

1. Complete the component license and notices review. Verify a working [private reporting channel](../SECURITY.md) before offering support. Review breaking changes, known limitations and the upstream pin. Identify each provider/profile and optional feature proposed for support.
2. Collect [acceptance evidence](testing.md) for the exact clean Recipes commit and lock, including the guest drills. Review [qualification](qualification.md) separately for each proposed configuration, including authorized live provider, lifecycle and cost evidence. Missing, stale, skipped or failed checks are not passes.
3. Bind the version, source revision, lock digest, Hydra revision, build provenance, artifact digests by role, evidence references and support decisions (including duration or end conditions) in a release manifest. Keep private site evidence out of published material. Sign the manifest and verify the signature independently against an approved release identity. Never use a fleet’s cache signing key.
4. Obtain explicit publication approval. Publish immutable versioned material with its verified manifest, support scope and dated changelog. A tag, passing CI run or valid signature alone does not promote a candidate or authorize live operations.
