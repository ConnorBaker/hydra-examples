{
  profile = "nixos-ha";
  region = "us-east-2";
  cache_bucket = "hydra-fixture-cache";
  writer = "writer.hydra.internal";
  execution = "10.42.0.20";
  ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAII3HyM8AJ1OFj0dHKk7aE93WlAsKTPOGn5kAhyxnoR8b fixture";
  nodes = {
    db1 = {
      role = "database";
      ip = "10.42.0.30";
    };
    db2 = {
      role = "database";
      ip = "10.42.1.30";
    };
    db3 = {
      role = "database";
      ip = "10.42.2.30";
    };
    front1 = {
      role = "frontend";
      ip = "10.42.0.21";
    };
    front2 = {
      role = "frontend";
      ip = "10.42.1.21";
    };
    execution = {
      role = "execution";
      ip = "10.42.0.20";
    };
  };
}
