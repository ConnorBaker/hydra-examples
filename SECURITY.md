# Hydra Recipes security policy

There is currently **no supported release**. The [support policy](docs/support.md) defines the scope of maintenance. Reports about development candidates are welcome.

## Reporting a vulnerability

Use only GitHub private vulnerability reporting for [ConnorBaker/hydra-examples](https://github.com/ConnorBaker/hydra-examples/security), **if enabled**. Under **Security**, choose **Report a vulnerability** and verify that the report is private before sending. If unavailable, retain the details securely until private reporting is enabled. There is no public fallback. Do not use issues, discussions, pull requests or CI logs.

Include the Recipes commit, Hydra revision from the lock, provider and profile, affected component, preconditions, observed impact and a minimal sanitized reproduction if safe. Never attach credentials, private keys, plans, state, operator directories, receipts, raw logs or customer data. Do not test against other installations.

Maintainers should triage privately, determine affected versions and profiles and coordinate disclosure with the responsible upstream or provider in confidence. Document mitigations, verified fixes and any withdrawal under the [release policy](docs/releases.md).

## If your site may be affected

Start your own incident response immediately. Fence affected access and writers, preserve independent evidence and use your authorized credential containment procedure. Do not wait for a repository response or try to repair trust by rewriting records. Follow the [operator and recovery rules](docs/support.md#operator-responsibilities).
