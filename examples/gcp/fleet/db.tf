locals {
  db_network = "projects/${var.site.project}/global/networks/${var.site.network}"
  # dns_name is for PSC/public connections. Use the instance SAN for private services access.
  db_writer = local.ha ? "writer.hydra.internal" : trimsuffix(one([
    for dns in google_sql_database_instance.db[0].dns_names : dns.name
    if dns.connection_type == "PRIVATE_SERVICES_ACCESS" && dns.dns_scope == "INSTANCE"
  ]), ".")
}

resource "google_sql_database_instance" "db" {
  count               = local.ha ? 0 : 1
  name                = "db-${local.name}"
  region              = local.region
  database_version    = "POSTGRES_18"
  deletion_protection = true

  settings {
    edition                     = "ENTERPRISE"
    tier                        = "db-custom-2-7680"
    availability_type           = "REGIONAL"
    disk_type                   = "PD_SSD"
    disk_size                   = 30
    disk_autoresize             = true
    disk_autoresize_limit       = 100
    data_api_access             = "DISALLOW_DATA_API"
    deletion_protection_enabled = true
    retain_backups_on_delete    = true

    location_preference {
      zone           = local.zones[0]
      secondary_zone = local.zones[1]
    }
    ip_configuration {
      ipv4_enabled                     = false
      private_network                  = local.db_network
      ssl_mode                         = "ENCRYPTED_ONLY"
      server_ca_mode                   = "GOOGLE_MANAGED_CAS_CA"
      server_certificate_rotation_mode = "AUTOMATIC_ROTATION_DURING_MAINTENANCE"
    }
    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
      transaction_log_retention_days = 7
      backup_retention_settings { retained_backups = 8 }
    }
    final_backup_config {
      enabled        = true
      retention_days = 30
    }
  }

  # Never undo storage growth or try to fail back on a subsequent apply.
  lifecycle {
    ignore_changes = [settings[0].disk_size, settings[0].location_preference]
  }
}

# Scope the private zone to this writer only, not the whole Cloud SQL suffix.
resource "google_dns_managed_zone" "db" {
  count      = local.ha ? 0 : 1
  name       = "db-${local.name}"
  dns_name   = "${local.db_writer}."
  visibility = "private"
  private_visibility_config {
    networks { network_url = local.db_network }
  }
}

resource "google_dns_record_set" "db" {
  count        = local.ha ? 0 : 1
  managed_zone = google_dns_managed_zone.db[0].name
  name         = google_dns_managed_zone.db[0].dns_name
  type         = "A"
  ttl          = 60
  rrdatas      = [google_sql_database_instance.db[0].private_ip_address]
}
