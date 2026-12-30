# Shared with examples/gcp/fleet. Only the cloud bindings differ.
variable "site" {
  nullable = false
  type = object({
    name          = string
    region        = string
    zones         = list(string)
    profile       = string
    subnet_cidr   = string
    admin_cidr    = string
    client_cidr   = string
    receiver_ipv4 = optional(string, "")
    # Trusted standby capacity supervisors. Operator trust is not derived from an IP.
    supervisors       = optional(set(string), [])
    image             = optional(string, "")
    ssh_public_key    = optional(string, "")
    shared_evaluation = optional(bool, true)
    warm_workers      = optional(number, 1)
    counts = optional(object({
      control   = optional(number, 3)
      evaluator = optional(number, 4)
      worker    = optional(number, 2)
    }), {})
    # Preserve types and unknown keys for validation; object(...) drops typos.
    shapes               = optional(any, {})
    custom_builder_pools = optional(any)
    # Keep omissions distinguishable from explicit VM settings.
    builder_pools        = optional(map(map(number)))
    burst_capacity_type  = optional(string)
    fixed_services       = optional(bool)
    control_cpu_targets  = optional(map(number))
    listener_cpu_targets = optional(map(number))
    ingress              = optional(bool, false)
    hostname             = string
    delivery             = optional(bool, false)
    sender               = optional(string, "")
    history              = optional(string, "")
    # Azure resource IDs
    subscription       = optional(string, "")
    vnet_id            = optional(string, "")
    subnet_id          = optional(string, "")
    db_subnet_id       = optional(string, "")
    endpoint_subnet_id = optional(string, "")
    admin_group_id     = optional(string, "")
    blob_dns_zone_id   = optional(string, "")
    bus_dns_zone_id    = optional(string, "")
    # Google Cloud names
    project    = optional(string, "")
    network    = optional(string, "")
    subnetwork = optional(string, "")
  })
  validation {
    condition = can(regex("^[a-z][a-z0-9]{7,15}$", var.site.name)) && contains(["managed", "nixos-ha", "kubernetes"], var.site.profile) && (
      length(distinct(var.site.zones)) == length(var.site.zones) && length(var.site.zones) == (var.site.profile == "nixos-ha" ? 3 : 2)
    ) && can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?([.][a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.site.hostname))
    error_message = "Supply a unique lower-case alphanumeric name (8–16), private DNS name and three distinct zones (nixos-ha) or two (managed/kubernetes)."
  }
  validation {
    condition = try(endswith(var.site.admin_cidr, "/32") && endswith(var.site.subnet_cidr, "/24") &&
      alltrue([for cidr in concat([var.site.admin_cidr, var.site.client_cidr, var.site.subnet_cidr], var.site.profile != "kubernetes" ? ["${var.site.receiver_ipv4}/32"] : [], [for ip in var.site.supervisors : "${ip}/32"]) :
        anytrue([for block in ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"] : cidrcontains(block, cidr)]) && cidrhost(cidr, 0) == split("/", cidr)[0]
      ]) && !cidrcontains(var.site.subnet_cidr, var.site.admin_cidr) && !cidrcontains(var.site.subnet_cidr, var.site.client_cidr) && !cidrcontains(var.site.client_cidr, var.site.subnet_cidr) &&
      alltrue([for ip in concat(var.site.profile != "kubernetes" ? [var.site.receiver_ipv4] : [], tolist(var.site.supervisors)) : !cidrcontains(var.site.subnet_cidr, ip)]) &&
      (var.site.profile == "managed" ? length(var.site.supervisors) == 2 : length(var.site.supervisors) == 0) &&
    !contains(var.site.supervisors, var.site.receiver_ipv4) && "${var.site.receiver_ipv4}/32" != var.site.admin_cidr, false)
    error_message = "Use a dedicated RFC1918 /24, one private admin /32, separate client range, independent VM receiver address and (managed only) two standby supervisor addresses."
  }
  validation {
    condition = var.site.profile == "kubernetes" ? var.site.image == "" && var.site.ssh_public_key == "" && var.site.receiver_ipv4 == "" : (
      length(var.site.image) > 0 && can(regex("^ssh-ed25519 [a-zA-Z0-9+/]{68}([ ][^\\r\\n]+)?$", trimspace(var.site.ssh_public_key))) &&
      contains([2, 3, 4], var.site.counts.control) && var.site.counts.control >= length(var.site.zones) &&
      contains([2, 4, 6, 8], var.site.counts.evaluator) &&
      contains(range(2, 33), var.site.counts.worker) && contains(range(0, var.site.counts.worker + 1), var.site.warm_workers)
    )
    error_message = "VMs require a pinned NixOS image, Ed25519 public key, 2–4 control (at least one per zone), 2/4/6/8 evaluator, 2–32 worker hosts and a feasible warm floor. Do not give VM credentials to Kubernetes."
  }
  validation {
    condition = try(
      length(setsubtract(keys(var.site.shapes), var.site.profile == "kubernetes" ? try(keys(var.site.custom_builder_pools), ["steady", "burst"]) : keys(var.site.counts))) == 0 &&
      alltrue([for role, shape in var.site.shapes : length(keys(shape)) > 0 && alltrue([for key, value in shape :
        key == "instance_type" ? contains(var.site.profile == "kubernetes" ? local.builder_types : local.vm_types[role], value) :
        key == "disk_gib" && contains([var.site.profile == "kubernetes" ? 128 : local.vm_disks[role], 256, 512], value)
      ])]), false
    )
    error_message = "Use only reviewed instance_type and/or disk_gib (default, 256 or 512) for control/evaluator/worker VMs or configured Kubernetes builder pools. See docs/cloud-scaling.md."
  }
  validation {
    condition = var.site.builder_pools == null ? true : try(
      var.site.profile == "kubernetes" && keys(var.site.builder_pools) == tolist(["burst", "steady"]) &&
      alltrue([for p in var.site.builder_pools : keys(p) == local.pool_sizes]), false
    )
    error_message = "Kubernetes builder_pools requires exactly steady and burst with worker_slots, warm_workers, min_nodes and max_nodes."
  }
  validation {
    condition = var.site.custom_builder_pools == null ? true : try(
      var.site.profile == "kubernetes" && var.site.builder_pools == null && var.site.burst_capacity_type == null &&
      length(distinct([for p in var.site.custom_builder_pools : p.id])) == length(var.site.custom_builder_pools) &&
      anytrue([for p in var.site.custom_builder_pools : p.capacity_type == "ON_DEMAND" && length(try(p.zone_indexes, [0, 1])) == 2]) &&
      alltrue([for name, p in var.site.custom_builder_pools : (
        (local.cloud != "azure" || name != "aksmanagedap") && can(regex(local.pool_pattern, name)) && !contains(["system", "service1", "service2", "default-pool"], name) &&
        setsubtract(keys(p), ["zone_indexes"]) == toset(concat(local.pool_sizes, ["id", "capacity_type"])) &&
        p.id == floor(p.id) && p.id >= 1 && p.id <= 999 && contains(["ON_DEMAND", "SPOT"], p.capacity_type) &&
        contains(tolist([[0], [1], [0, 1], [1, 0]]), tolist(try(p.zone_indexes, [0, 1])))
      )]), false
    )
    error_message = "Kubernetes custom_builder_pools replaces builder_pools and burst_capacity_type. Use nonreserved pool names, unique IDs 1–999, ON_DEMAND or SPOT and zone_indexes from [0,1]. At least one ON_DEMAND pool must span both zones."
  }
  validation {
    # Both input forms share the node, slot and warm-floor limits.
    condition = try(alltrue([for pools in concat(var.site.builder_pools[*], var.site.custom_builder_pools[*]) : (
      sum([for p in pools : p.max_nodes]) >= 2 && sum([for p in pools : p.worker_slots]) <= 32 &&
      alltrue([for p in pools : (
        alltrue([for k in local.pool_sizes : p[k] == floor(p[k]) && p[k] >= 0]) &&
        p.max_nodes >= 1 && p.max_nodes <= p.worker_slots && p.min_nodes <= p.max_nodes &&
        p.warm_workers <= p.max_nodes && (p.warm_workers < p.max_nodes || p.max_nodes == p.worker_slots)
      )])
    )]), false)
    error_message = "Allow at least two builder nodes and 2–32 slots combined. Use integer 0 <= min_nodes, warm_workers <= max_nodes <= worker_slots with max_nodes >= 1 and room for cold workers in each pool."
  }
  validation {
    condition = var.site.profile == "kubernetes" ? (
      var.site.burst_capacity_type == null ? true : contains(["SPOT", "ON_DEMAND"], var.site.burst_capacity_type)
    ) : var.site.fixed_services == null && var.site.burst_capacity_type == null
    error_message = "Only Kubernetes accepts fixed_services or burst_capacity_type (SPOT or ON_DEMAND)."
  }
  validation {
    condition = var.site.profile == "kubernetes" && var.site.fixed_services != true ? try(
      (var.site.control_cpu_targets == null ? true : keys(var.site.control_cpu_targets) == tolist(["coordinator", "gateway", "highs"])) &&
      (var.site.listener_cpu_targets == null ? true : keys(var.site.listener_cpu_targets) == tolist(["eval-a", "eval-b"])) &&
      alltrue([for t in merge(var.site.control_cpu_targets, var.site.listener_cpu_targets) : t == floor(t) && t >= 40 && t <= 90]),
      false
    ) : var.site.control_cpu_targets == null && var.site.listener_cpu_targets == null
    error_message = "Only elastic Kubernetes services accept CPU targets: integer percentages 40–90 for all controls (coordinator, gateway, highs) or both listeners (eval-a, eval-b). Listener growth requires external staging at install."
  }
  validation {
    condition     = var.site.profile != "kubernetes" || !var.site.ingress
    error_message = "site.ingress controls VM load balancers only. For Kubernetes, release the private TLS overlay separately."
  }
  validation {
    condition     = var.site.delivery ? (var.site.profile == "managed" && var.site.ingress && can(regex("^[a-f0-9]{64}$", var.site.history)) && can(regex(local.sender_pattern, var.site.sender))) : var.site.sender == "" && var.site.history == ""
    error_message = "Delivery is only for managed VMs after private ingress, with an independent sender ID and a verified 64-hex wire history. Omit both when closed."
  }
}

locals {
  name           = var.site.name
  region         = var.site.region
  zones          = var.site.zones
  ha             = var.site.profile == "nixos-ha"
  kube           = var.site.profile == "kubernetes"
  managed        = var.site.profile == "managed"
  vm             = !local.kube
  counts         = merge(var.site.counts, { database = local.ha ? 3 : 0 })
  offsets        = { control = 40, evaluator = 50, worker = 60, database = 30 }
  vm_disks       = { control = 40, evaluator = 64, worker = 200, database = 32 }
  disks          = local.kube ? { for name in keys(local.pools) : name => 128 } : local.vm_disks
  instance_types = merge(local.vm_types, { for name in keys(local.pools) : name => local.builder_types })
  shapes = { for role, disk in local.disks : role => {
    instance_type = try(var.site.shapes[role].instance_type, local.instance_types[role][0])
    disk_gib      = try(var.site.shapes[role].disk_gib, disk)
  } }
  # Rotate the first zone of each pair. A plain round robin strands all A
  # listeners in the same zone on two-zone managed fleets.
  nodes = merge([for role, count in local.counts : {
    for i in range(local.vm ? count : 0) : "${role == "database" ? "db" : role}${i + 1}" => {
      role = role, disk_gib = local.shapes[role].disk_gib, ip = cidrhost(var.site.subnet_cidr, local.offsets[role] + i)
      az   = element(local.zones, role == "evaluator" ? floor(i / 2) + i % 2 : i)
    }
  }]...)
  flows = merge({ for role, count in local.counts : "ssh-${role}" => { from = "operator", to = role, port = 22 } if count > 0 }, {
    evaluation = { from = "control", to = "evaluator", port = 20060 }
    execution  = { from = "control", to = "worker", port = 20070 }
    staging    = { from = "worker", to = "control", port = 8081 }
    }, var.site.counts.evaluator > 2 ? { evaluation_b = { from = "control", to = "evaluator", port = 20061 } } : {},
    local.ha ? merge({
      etcd        = { from = "database", to = "database", port = 2380 }
      etcd_client = { from = "database", to = "database", port = 2379 }
      receiver    = { from = "receiver", to = "database", port = 5432 }
      }, { for role in keys(local.counts) : "pg-${role}" => { from = role, to = "database", port = 5432 } },
    { for role in keys(local.counts) : "patroni-${role}" => { from = role, to = "database", port = 8008 } }) : {},
  var.site.ingress ? { https = { from = "client", to = "control", port = 443 } } : {})
  default_pool = { worker_slots = 2, min_nodes = 0, max_nodes = 2, warm_workers = 0 }
  pool_sizes   = tolist(keys(local.default_pool))
  standard_pools = { for name, identity in {
    steady = { id = 1, capacity_type = "ON_DEMAND" }
    burst  = { id = 2, capacity_type = coalesce(var.site.burst_capacity_type, "SPOT") }
  } : name => merge(var.site.builder_pools == null ? local.default_pool : var.site.builder_pools[name], identity) if local.kube }
  pools = var.site.custom_builder_pools == null ? local.standard_pools : {
    for name, p in var.site.custom_builder_pools : name => { for k, v in p : k => v if k != "zone_indexes" }
  }
  # Placement, like shape, belongs to the provider, not the logical roster.
  pool_zones = { for name in keys(local.pools) : name => [
    for i in try(var.site.custom_builder_pools[name].zone_indexes, [0, 1]) : local.zones[i]
  ] }
}

output "builder_budget" {
  description = "Builder nodes and root disks by capacity type, excluding service nodes and upgrade surge."
  value = local.kube ? { for kind in(local.kube ? ["ON_DEMAND", "SPOT"] : []) : kind => {
    max_nodes    = sum([for p in local.pools : p.capacity_type == kind ? p.max_nodes : 0])
    idle_nodes   = sum([for p in local.pools : p.capacity_type == kind ? max(p.min_nodes, p.warm_workers) : 0])
    max_root_gib = sum([for n, p in local.pools : p.capacity_type == kind ? local.shapes[n].disk_gib * p.max_nodes : 0])
  } } : null
}

output "deployment" {
  description = "Public settings for this fresh installation. Never put passwords, signing keys or bearer tokens here."
  value = merge({
    provider          = local.cloud
    account           = local.owner
    region            = local.region
    profile           = var.site.profile
    shared_evaluation = var.site.shared_evaluation
    writer            = local.db_writer
    cache             = merge(local.cache, { provider = local.cloud, region = local.region })
    cache_bucket      = local.cache.bucket
    ingress           = var.site.ingress
    client_cidr       = var.site.client_cidr
    hostname          = var.site.hostname
    }, local.vm ? {
    nodes          = local.vm_nodes
    static_fleet   = { for role, count in var.site.counts : role => { count = count } }
    warm_workers   = local.ha ? var.site.counts.worker : var.site.warm_workers
    image          = var.site.image
    ssh_public_key = trimspace(var.site.ssh_public_key)
    receiver_ipv4  = var.site.receiver_ipv4
    gateway_ip     = cidrhost(var.site.subnet_cidr, 10)
    } : null, local.kube ? {
    cluster              = local.cluster_name, endpoint = local.cluster_endpoint, repository = local.repository
    service_groups       = local.service_groups, zones = values(local.service_groups)
    control_cpu_targets  = var.site.fixed_services == true ? null : coalesce(var.site.control_cpu_targets, { coordinator = 75, gateway = 65, highs = 70 })
    listener_cpu_targets = var.site.listener_cpu_targets
    builder_pools        = local.pools
    worker_capacity      = { for name, pool in local.pools : name => merge(pool, { min_size = pool.min_nodes, max_size = pool.max_nodes }) }
  } : null)
}

output "delivery" {
  value = var.site.delivery && local.managed ? merge(local.queue, { provider = local.cloud, hostname = var.site.hostname, history = var.site.history }) : null
}
