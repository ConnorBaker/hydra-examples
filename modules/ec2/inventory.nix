# Join real OpenTofu deployment output to the grouped Hydra model. This is
# an inventory, NOT an authenticated worker registration or installation.
{
  lib,
  deployment,
  groupedPostgres,
  workload ? null,
}:
let
  inherit (deployment) profile region;
  native = deployment ? provider;
  azure = deployment.provider == "azure";
  pools = deployment.static_fleet;
  sharedEvaluation = deployment.shared_evaluation or false;
  patroni = profile == "nixos-ha";
  names = builtins.attrNames;
  fields = keys: lib.splitString " " keys;
  # Azure and GCE report physical hosts, not journal or slot assignments.
  # Derive those once from the same logical names EC2 must supply explicitly.
  nodes =
    if native then lib.mapAttrs (name: h: h // expected.${name}) deployment.nodes else deployment.nodes;
  hosts = builtins.attrValues nodes;
  indices = count: lib.range 1 count;
  countIn =
    role: max:
    let
      n = pools.${role}.count or null;
    in
    builtins.isInt n && n >= 2 && n <= max && (!native || names pools.${role} == [ "count" ]);
  # Persisted IDs follow the slot number, not lexical order (worker10 sorts
  # before worker2), the provider's instance ID, the address or AZ.
  policy = import ../hydra/policy.nix { inherit lib groupedPostgres workload; };
  slot =
    i: if i <= 2 then builtins.elemAt policy.placementOrder (i - 1) else "slot-worker${toString i}";
  spec = policy // {
    placementOrder = map slot (indices pools.worker.count);
    slots =
      policy.slots
      // builtins.listToAttrs (
        map (
          i:
          lib.nameValuePair (slot i) {
            claimant = toString (18 + i);
            operation = toString (80 + i);
          }
        ) (lib.range 3 pools.worker.count)
      );
  };
  journalSlots = (import groupedPostgres).journalSlots { inherit lib spec sharedEvaluation; };
  # Reconcile requested sizes against actual role membership. Never accept a
  # truncated inventory as a request to provision a smaller worker group.
  roles = lib.mapAttrs (_: pool: pool.count) pools // lib.optionalAttrs patroni { database = 3; };
  expected = builtins.listToAttrs (
    lib.concatLists (
      lib.mapAttrsToList (
        role: count:
        map (
          i:
          lib.nameValuePair "${if role == "database" then "db" else role}${toString i}" (
            {
              inherit role;
            }
            // lib.optionalAttrs (role == "evaluator") {
              # Odd and even listeners share A and B respectively. Increasing
              # the listener count must never extend the journal roster.
              lane = builtins.elemAt journalSlots (lib.mod (i - 1) 2);
            }
            // lib.optionalAttrs (role == "worker") { slot = slot i; }
          )
        ) (indices count)
      ) roles
    )
  );
  inherit (lib) allUnique;
  matches = pattern: value: builtins.isString value && builtins.match pattern value != null;
  uuid = matches "[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}";
  octet = "(0|[1-9][0-9]?|1[0-9]{2}|2[0-4][0-9]|25[0-5])";
  private = "(10[.]${octet}|172[.](1[6-9]|2[0-9]|3[01])|192[.]168)[.]${octet}[.]";
  clientIp = matches "${private}([1-9]|[1-9][0-9]|1[0-9]{2}|2[0-4][0-9]|25[0-4])";
  # Reserve provider subnet addresses, network/broadcast and the internal LB at .10.
  assignable = matches "${private}([4-9]|1[1-9]|[2-9][0-9]|1[0-9]{2}|2[0-4][0-9]|25[0-4])";
  network = ip: lib.take 3 (lib.splitString "." ip);
  inherit (deployment)
    account
    image
    writer
    cache
    ;
  arm = "/subscriptions/${account}/resourceGroups/[A-Za-z0-9_.-]+/providers/Microsoft[.]Compute";
  disk = "[A-Za-z0-9][A-Za-z0-9_.-]{0,79}";
  gce = "[a-z]([-a-z0-9]{0,61}[a-z0-9])?";
  gceId =
    value:
    matches "[1-9][0-9]{0,19}" value
    && (builtins.stringLength value < 20 || value <= "18446744073709551615");
  # Reuse the gateway's identity, bucket and field checks even when only
  # the summary is requested (no NixOS system evaluated).
  cacheArgs = import ../hydra/cache-gateway.nix {
    inherit lib cache;
    reader = false;
    pod = false;
  };
  validProvider =
    if azure then
      uuid account && matches "[a-z][a-z0-9]{2,31}" region && matches "${arm}/images/${disk}" image
    else
      matches "[a-z][-a-z0-9]{4,28}[a-z0-9]" account
      && matches "[a-z]+-[a-z]+[0-9]+" region
      && matches "projects/${account}/global/images/${gce}" image
      && cache.account == account;
  validNative =
    lib.all (key: builtins.hasAttr key deployment) (
      fields "account cache cache_bucket image region shared_evaluation ssh_public_key warm_workers writer"
    )
    && builtins.seq cacheArgs true
    && cache.provider == deployment.provider
    && cache.region == region
    && cache.bucket == deployment.cache_bucket
    && validProvider
    && matches "(ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}|ssh-rsa AAAAB3NzaC1yc2E[A-Za-z0-9+/]{340,1024}={0,2})( [[:print:]]+)?" deployment.ssh_public_key
    && builtins.isInt deployment.warm_workers
    && deployment.warm_workers >= 0
    && deployment.warm_workers <= pools.worker.count
    && (
      if patroni then
        writer == "writer.hydra.internal"
      else
        matches "([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?[.])+[a-zA-Z]{2,63}" writer
        && builtins.stringLength writer <= 253
        && writer != "writer.hydra.internal"
    );
  validNode =
    name: h:
    builtins.isAttrs h
    &&
      names h == fields "az disk_gib disk_id instance_id ip resource role root_volume"
      ++ lib.optional (!azure) "source_image_id"
    && h.role == expected.${name}.role
    && builtins.isInt h.disk_gib
    && h.disk_gib >= 32
    && h.disk_gib <= 1024
    && assignable h.ip
    && network h.ip == network nodes.control1.ip
    && (
      if azure then
        uuid h.instance_id
        && uuid h.disk_id
        && matches "[123]" h.az
        && matches "${arm}/virtualMachines/[A-Za-z0-9][A-Za-z0-9_.-]{0,63}" h.resource
        && matches "(${arm}/disks/)?${disk}" h.root_volume
      else
        gceId h.instance_id
        && gceId h.disk_id
        && gceId h.source_image_id
        && h.source_image_id == nodes.control1.source_image_id
        && matches "${region}-[a-z]" h.az
        && matches gce h.resource
        && matches gce h.root_volume
    );
  validCloud =
    validNative
    && assignable (deployment.nodes.control1.ip or null)
    && lib.all (name: validNode name deployment.nodes.${name}) (names nodes)
    && allUnique (map (h: lib.toLower h.resource) hosts)
    && allUnique (map (h: lib.toLower h.disk_id) hosts);
  # EC2 has one private /24 per AZ. Check the correspondence across roles.
  subnet = h: builtins.elemAt (lib.splitString "." h.ip) 2;
  zoneCount = if patroni then 3 else 2;
  validEc2 =
    name: h:
    builtins.intersectAttrs {
      role = null;
      lane = null;
      slot = null;
    } h == expected.${name}
    && builtins.match "i-[0-9a-f]{17}" h.instance_id != null
    && builtins.match "vol-[0-9a-f]{17}" h.root_volume != null
    && builtins.match "10\\.42\\.[012]\\.[1-9][0-9]" h.ip != null
    && builtins.match "[a-z]{2}-[a-z-]+-[0-9]+[a-z]" h.az != null
    && lib.hasPrefix region h.az
    && builtins.stringLength h.az == builtins.stringLength region + 1
    && (patroni || subnet h != "2")
    && lib.all (other: (subnet other == subnet h) == (other.az == h.az)) hosts;
  databases = lib.filterAttrs (_: h: h.role == "database") nodes;
  applications = lib.filterAttrs (_: h: h.role != "database") nodes;
  inventory = import ../nixos/fleet-inventory.nix {
    inherit
      lib
      groupedPostgres
      spec
      sharedEvaluation
      ;
    hosts = applications;
  };
  fleet = (import groupedPostgres).mkFleet (inventory.settings // { inherit lib; });
  # Populate networking.hosts on each client. A private name remains stable
  # across diskless replacement; it is never evidence of process identity.
  hostMap = lib.mapAttrs' (name: h: lib.nameValuePair h.ip [ name ]) nodes;
in
assert lib.assertMsg (
  deployment ? profile
  && (patroni || profile == (if native then "managed" else "managed-ec2"))
  && (
    !native
    || (
      builtins.elem deployment.provider [
        "azure"
        "gcp"
      ]
      && !(deployment ? ami)
    )
  )
  && !(deployment ? execution)
  # The pinned package supplies the workload, never the provider output.
  && !(deployment ? workload)
  && !(deployment ? site)
  && (
    if !native && profile == "managed-ec2" then
      (deployment.workload_project or "demo") == policy.project
    else
      !(deployment ? workload_project)
  )
  && builtins.isAttrs (deployment.static_fleet or null)
  && builtins.isAttrs (deployment.nodes or null)
) "Not a grouped VM deployment";
assert lib.assertMsg (builtins.isBool sharedEvaluation)
  "Expected a boolean shared_evaluation setting";
assert lib.assertMsg (
  names pools == [
    "control"
    "evaluator"
    "worker"
  ]
  && countIn "control" 4
  && countIn "evaluator" 8
  && lib.mod pools.evaluator.count 2 == 0
  && countIn "worker" 32
  && names expected == names deployment.nodes
) "VM fleet membership mismatch";
assert lib.assertMsg (
  (if native then validCloud else lib.all (name: validEc2 name nodes.${name}) (names nodes))
  && allUnique (map (h: h.ip) hosts)
  && allUnique (map (h: lib.toLower h.instance_id) hosts)
  && allUnique (map (h: lib.toLower (builtins.baseNameOf h.root_volume)) hosts)
  && lib.length (lib.unique (map (h: h.az) hosts)) == zoneCount
  && allUnique (map (h: h.az) (builtins.attrValues databases))
) "Invalid VM deployment, identity, address, zone or slot";
# Force cross-role spread checks even if only the database systems are used.
assert builtins.seq inventory true;
# The optional HA client is a database access rule, never a fleet member.
assert lib.assertMsg (
  if native then
    clientIp (deployment.receiver_ipv4 or null)
    && lib.all (h: h.ip != deployment.receiver_ipv4) hosts
    && (
      network deployment.receiver_ipv4 != network nodes.control1.ip || assignable deployment.receiver_ipv4
    )
  else
    !(deployment ? receiver_ipv4)
    || (
      patroni
      && builtins.isString deployment.receiver_ipv4
      &&
        builtins.match "10[.]42[.][012][.]([4-9]|[1-9][0-9]|1[0-9]{2}|2[0-4][0-9]|25[0-4])" deployment.receiver_ipv4
        != null
      && deployment.receiver_ipv4 != "10.42.0.99"
      && lib.all (h: h.ip != deployment.receiver_ipv4) hosts
    )
) "Expected a dedicated usable receiver address on a private network";
{
  inherit
    inventory
    spec
    fleet
    databases
    hostMap
    ;
  # JSON-safe projection for review; no operator state, requests or secrets.
  summary = {
    inherit (deployment) writer;
    warm_workers = if patroni && !native then pools.worker.count else deployment.warm_workers or 1;
    cache =
      if native then
        deployment.cache
      else
        {
          inherit region;
          bucket = deployment.cache_bucket;
        };
    inherit
      profile
      region
      hostMap
      databases
      pools
      ;
    inherit (inventory) hosts endpoints staging;
    inherit (fleet) workerPlacements realizationLimits;
  }
  // (
    if native then
      { inherit (deployment) provider account image; }
    else
      { ami = deployment.ami or null; }
  )
  // lib.optionalAttrs (deployment ? receiver_ipv4) { inherit (deployment) receiver_ipv4; }
  // lib.optionalAttrs (workload != null) { inherit workload; }
  // lib.optionalAttrs sharedEvaluation { shared_evaluation = true; };
}
