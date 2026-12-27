variable "profile" {
  type = string
  validation {
    condition     = contains(["managed-ec2", "nixos-ha"], var.profile)
    error_message = "Select managed-ec2 or nixos-ha."
  }
}

variable "zones" {
  type = map(string)
}

variable "vpc_cidr" {
  type = string
}

variable "static_fleet" {
  description = "Explicit grouped application pools for a fresh deployment. Never reuse fixed-layout state."
  # Keep the caller's types and field names until validation; map(object(...))
  # would coerce counts and discard unknown fields before we can reject them.
  type = any
  validation {
    condition = try(
      toset(keys(var.static_fleet)) == toset(["control", "evaluator", "worker"]) &&
      var.static_fleet.control.count <= 4 && contains([2, 4, 6, 8], var.static_fleet.evaluator.count) &&
      var.static_fleet.worker.count <= 32 && alltrue([for pool in values(var.static_fleet) : (
        toset(keys(pool)) == toset(["count", "disk_gib", "instance_type"]) &&
        pool.count >= 2 && pool.count == floor(pool.count) &&
        pool.disk_gib >= 32 && pool.disk_gib <= 1024 && pool.disk_gib == floor(pool.disk_gib) &&
        contains(["m7i.large", "m7i.xlarge", "m7i.2xlarge", "c7i.2xlarge", "r7i.large", "r7i.xlarge"], pool.instance_type)
      )]),
      false
    )
    error_message = "Null and fixed layouts are unsupported. Provide 2-4 controls, 2/4/6/8 evaluator listeners and 2-32 workers with whole counts, supported x86_64 types and 32-1024 GiB gp3 disks."
  }
}

locals {
  patroni = var.profile == "nixos-ha"
  databases = { for i in range(local.patroni ? 3 : 0) : "db${i + 1}" => {
    role = "database", az = tostring(i), address = cidrhost(cidrsubnet(var.vpc_cidr, 8, i), 30)
  } }
  # Allocate within the network module's private /24s. A count change must
  # never renumber a different machine, slot, or service address.
  offsets = { control = 40, evaluator = 50, worker = 60 }
  # Rotate the first AZ with each A/B pair, not just each host. A plain
  # round robin would put *every* listener for one journal in the same AZ
  # in managed-ec2. The first pair retains its original subnet and IP.
  slots = merge([for role, pool in var.static_fleet : {
    for i in range(pool.count) : "${role}${i + 1}" => {
      role  = role
      index = i
      az    = (role == "evaluator" ? floor(i / 2) + i % 2 : i) % length(var.zones)
    }
  }]...)
  hosts = merge(local.databases, { for name, slot in local.slots : name => {
    role    = slot.role
    az      = tostring(slot.az)
    address = cidrhost(cidrsubnet(var.vpc_cidr, 8, slot.az), local.offsets[slot.role] + slot.index)
  } })
  groups = setunion(["database", "alb"], local.patroni ? [] : ["delivery"], keys(var.static_fleet))
  policies = { for name, h in local.hosts : name => {
    instance_type = h.role == "database" ? var.service_instance_type : var.static_fleet[h.role].instance_type
    disk_gib      = h.role == "database" ? 32 : var.static_fleet[h.role].disk_gib
    disposable    = h.role != "database"
    publisher     = h.role == "worker"
  } }
  traffic = merge(
    {
      alb_http     = { from = "alb", to = "control", port = 8082 }
      admin_https  = { from = "control", to = "alb", port = 443 }
      control_db   = { from = "control", to = "database", port = 5432 }
      evaluator_db = { from = "evaluator", to = "database", port = 5432 }
      worker_db    = { from = "worker", to = "database", port = 5432 }
      evaluation   = { from = "control", to = "evaluator", port = 20060 }
      execution    = { from = "control", to = "worker", port = 20070 }
      staging      = { from = "worker", to = "control", port = 8081 }
    },
    # With a single listener per journal both hosts still use port 20060.
    var.static_fleet.evaluator.count > 2 ? {
      evaluation_b = { from = "control", to = "evaluator", port = 20061 }
    } : {},
    local.patroni ? {
      etcd_client   = { from = "database", to = "database", port = 2379 }
      etcd_peer     = { from = "database", to = "database", port = 2380 }
      postgres_peer = { from = "database", to = "database", port = 5432 }
      patroni_peer  = { from = "database", to = "database", port = 8008 }
    } : { lambda_https = { from = "delivery", to = "alb", port = 443 } },
    local.patroni ? {
      for role in keys(var.static_fleet) : "patroni_${role}" => { from = role, to = "database", port = 8008 }
    } : {}
  )
}
