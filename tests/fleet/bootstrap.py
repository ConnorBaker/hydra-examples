"""Exercise a disposable PostgreSQL and Garage machine through the VM driver."""
from datetime import timedelta
import tempfile


def transfer(machine, path, value):
    # Keep fixture credentials off shell command lines and out of test logs.
    with tempfile.NamedTemporaryFile(mode="w") as f:
        f.write(value)
        f.flush()
        machine.copy_from_host(f.name, path)
    machine.succeed(f"chmod 0600 {path}")


def start_storage(infra, port):
    for unit in ("postgresql-setup.service", "garage.service"):
        infra.wait_for_unit(unit, timeout=timedelta(seconds=120))
    for number in (5432, port):
        infra.wait_for_open_port(number, timeout=timedelta(seconds=60))


def provision_garage(infra):
    infra.succeed("hydra-k3s-garage provision")
    return tuple(infra.succeed(f"hydra-k3s-garage credentials {role}") for role in ("publisher", "receiver"))
