# One loopback S3 endpoint per trusted worker or cold reader. Only the
# backend speaks to the provider. No rclone config, URLs or extra flags in JSON.
{
  lib,
  cache,
  reader,
  pod,
}:
let
  inherit (cache) provider account bucket;
  azure = provider == "azure";
  matches = re: s: builtins.match re s != null;
  uuid = matches "[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}";
  project = "[a-z][a-z0-9-]{4,28}[a-z0-9]";
  serviceAccount = matches "${project}@${account}[.]iam[.]gserviceaccount[.]com";
  identities = [
    cache.reader
    cache.writer
  ];
  fields = [
    "account"
    "bucket"
    "provider"
    "reader"
    "region"
    "tenant"
    "writer"
  ];
  valid =
    builtins.isBool pod
    && builtins.isBool reader
    && builtins.isAttrs cache
    && builtins.attrNames cache == fields
    && lib.all builtins.isString (builtins.attrValues cache)
    && matches "[a-z][a-z0-9-]{1,61}[a-z0-9]" cache.region
    && matches "[a-z0-9][a-z0-9-]{1,61}[a-z0-9]" bucket
    && (
      if azure then
        matches "[a-z0-9]{3,24}" account
        && !lib.hasInfix "--" bucket
        && lib.all uuid (identities ++ [ cache.tenant ])
      else
        provider == "gcp"
        && cache.tenant == ""
        && matches project account
        && lib.all serviceAccount identities
    )
    && lib.toLower cache.reader != lib.toLower cache.writer;
  # env_auth would take precedence over use_msi. Only Pods supply the
  # projected Azure workload identity; VMs select the assigned client by ID.
  blob = [
    "--azureblob-account"
    account
    "--azureblob-no-check-container"
    "--azureblob-hns=false"
  ]
  ++ (
    if pod then
      [ "--azureblob-env-auth" ]
    else
      [
        "--azureblob-use-msi"
        "--azureblob-msi-client-id"
        (if reader then cache.reader else cache.writer)
      ]
  );
  gcs = [
    "--gcs-env-auth"
    "--gcs-no-check-bucket"
    "--gcs-bucket-policy-only"
  ];
in
assert lib.assertMsg valid "Invalid native cache settings";
[
  "serve"
  "s3"
  (if azure then ":azureblob:${bucket}" else ":gcs:${bucket}")
  "--config"
  "/dev/null"
  "--addr=127.0.0.1:18082"
  "--vfs-cache-mode"
  "off"
  "--poll-interval"
  "0"
  "--dir-cache-time"
  "1s"
]
++ (if azure then blob else gcs)
++ lib.optional reader "--read-only"
