provider "aws" {
  region = var.region
  default_tags {
    tags = {
      Project    = var.name
      Deployment = local.profile
    }
  }
}
