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
  description = "Null preserves the fixed hosts. Explicit sizes are required for a new grouped installation."
  type = map(object({
    count         = number
    instance_type = string
    disk_gib      = number
  }))
  default = null
  validation {
    condition = var.static_fleet == null ? true : try(
      toset(keys(var.static_fleet)) == toset(["control", "evaluator", "worker"]) &&
      var.static_fleet.control.count <= 4 && contains([2, 4, 6, 8], var.static_fleet.evaluator.count) &&
      var.static_fleet.worker.count <= 32 && alltrue([for pool in values(var.static_fleet) : (
        pool.count >= 2 && pool.count == floor(pool.count) &&
        pool.disk_gib >= 32 && pool.disk_gib <= 1024 && pool.disk_gib == floor(pool.disk_gib) &&
        contains(["m7i.large", "m7i.xlarge", "m7i.2xlarge", "c7i.2xlarge", "r7i.large", "r7i.xlarge"], pool.instance_type)
    )]), false)
    error_message = "Provide 2-4 controls, 2/4/6/8 evaluator listeners and 2-32 workers with whole counts, supported x86_64 types and 32-1024 GiB gp3 disks."
  }
}

locals {
  grouped   = var.static_fleet != null
  patroni   = var.profile == "nixos-ha"
  gateway   = local.grouped ? "control" : "frontend"
  publisher = local.grouped ? "worker" : "execution"
  fixed_hosts = {
    execution = { role = "execution", az = "0", address = "10.42.0.20" }
    front1    = { role = "frontend", az = "0", address = "10.42.0.21" }
    front2    = { role = "frontend", az = "1", address = "10.42.1.21" }
  }
  # Keep the fixed instance keys and private addresses, including db1..db3.
  databases = { for i in range(local.patroni ? 3 : 0) : "db${i + 1}" => {
    role = "database", az = tostring(i), address = cidrhost(cidrsubnet(var.vpc_cidr, 8, i), 30)
  } }
  # Allocate within the network module's private /24s. A count change must
  # never renumber a different machine, slot, or service address.
  offsets = { control = 40, evaluator = 50, worker = 60 }
  # Rotate the first AZ with each A/B pair, not just each host. A plain
  # round robin would put *every* listener for one journal in the same AZ
  # in managed-ec2. The first pair retains its original subnet and IP.
  grouped_slots = merge([for role, pool in coalesce(var.static_fleet, {}) : {
    for i in range(pool.count) : "${role}${i + 1}" => {
      role  = role
      index = i
      az    = (role == "evaluator" ? floor(i / 2) + i % 2 : i) % length(var.zones)
    }
  }]...)
  grouped_hosts = { for name, slot in local.grouped_slots : name => {
    role    = slot.role
    az      = tostring(slot.az)
    address = cidrhost(cidrsubnet(var.vpc_cidr, 8, slot.az), local.offsets[slot.role] + slot.index)
  } }
  hosts  = merge(local.databases, local.grouped ? tomap(local.grouped_hosts) : tomap(local.fixed_hosts))
  groups = setunion(["database", "alb"], local.patroni ? [] : ["delivery"], [for h in values(local.hosts) : h.role])
  policies = { for name, h in local.hosts : name => {
    instance_type = local.grouped && h.role != "database" ? var.static_fleet[h.role].instance_type : (h.role == "execution" ? var.execution_instance_type : var.service_instance_type)
    disk_gib      = local.grouped && h.role != "database" ? var.static_fleet[h.role].disk_gib : (h.role == "execution" ? var.execution_disk_gib : 32)
    disposable    = !contains(["execution", "database"], h.role)
    publisher     = h.role == local.publisher
  } }
  fixed_traffic = {
    execution_database = { from = "execution", to = "database", port = 5432 }
    frontend_db        = { from = "frontend", to = "database", port = 5432 }
    frontend_eval      = { from = "frontend", to = "execution", port = 20060 }
    frontend_worker    = { from = "frontend", to = "execution", port = 20070 }
  }
  grouped_traffic = {
    control_db   = { from = "control", to = "database", port = 5432 }
    evaluator_db = { from = "evaluator", to = "database", port = 5432 }
    worker_db    = { from = "worker", to = "database", port = 5432 }
    evaluation   = { from = "control", to = "evaluator", port = 20060 }
    execution    = { from = "control", to = "worker", port = 20070 }
    staging      = { from = "worker", to = "control", port = 8081 }
  }
  traffic = merge({
    alb_http    = { from = "alb", to = local.gateway, port = local.grouped ? 8082 : 8080 }
    admin_https = { from = local.gateway, to = "alb", port = 443 }
    }, local.grouped ? tomap(local.grouped_traffic) : tomap(local.fixed_traffic),
    # With a single listener per journal both hosts still use port 20060.
    try(var.static_fleet.evaluator.count > 2, false) ? {
      evaluation_b = { from = "control", to = "evaluator", port = 20061 }
    } : {},
    local.patroni ? {
      etcd_client   = { from = "database", to = "database", port = 2379 }
      etcd_peer     = { from = "database", to = "database", port = 2380 }
      postgres_peer = { from = "database", to = "database", port = 5432 }
      patroni_peer  = { from = "database", to = "database", port = 8008 }
    } : { lambda_https = { from = "delivery", to = "alb", port = 443 } },
    !local.patroni ? {} : (local.grouped ? tomap({
      for role in keys(var.static_fleet) : "patroni_${role}" => { from = role, to = "database", port = 8008 }
      }) : tomap({
      patroni_front   = { from = "frontend", to = "database", port = 8008 }
      patroni_execute = { from = "execution", to = "database", port = 8008 }
    }))
  )
}
