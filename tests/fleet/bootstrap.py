"""Exercise a disposable PostgreSQL and Garage machine through the VM driver."""
from dataclasses import dataclass, field
from datetime import timedelta
import shlex
import tempfile
from typing import Any


def transfer(machine, path, value):
    # Keep fixture credentials off shell command lines and out of test logs.
    with tempfile.NamedTemporaryFile(mode="w") as f:
        f.write(value)
        f.flush()
        machine.copy_from_host(f.name, path)
    machine.succeed(f"chmod 0600 {path}")


@dataclass(frozen=True, kw_only=True)
class Storage:
    infra: Any
    garage_port: int
    rds_host: str
    tls_ca: str
    bootstrap_sql: str
    admin_pw: str = field(repr=False)
    ctrl_pw: str = field(repr=False)
    work_pw: str = field(repr=False)
    eval_a_pw: str = field(repr=False)
    eval_b_pw: str = field(repr=False)

    def start_storage(self):
        self.infra.wait_for_unit("postgresql.service", timeout=timedelta(seconds=120))
        self.infra.wait_for_unit("garage.service", timeout=timedelta(seconds=120))
        self.infra.wait_for_open_port(5432, timeout=timedelta(seconds=60))
        self.infra.wait_for_open_port(self.garage_port, timeout=timedelta(seconds=60))

        self.infra.succeed(
            f"su - postgres -c \"psql -v ON_ERROR_STOP=1 -c \\\"CREATE ROLE hydra_admin LOGIN CREATEDB CREATEROLE PASSWORD '{self.admin_pw}'\\\"\""
        )

    def bootstrap_local(self):
        self.infra.succeed(f"cat <<'EOF_SQL' > /tmp/bootstrap-rds.sql\n{self.bootstrap_sql}\nEOF_SQL")
        for marker in ("initialized", "occupied"):
            result = self.infra.succeed(
                f"PGHOST={self.rds_host} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={self.tls_ca} "
                f"PGPASSWORD={shlex.quote(self.admin_pw)} "
                f"HYDRA_CONTROL_PASSWORD={shlex.quote(self.ctrl_pw)} "
                f"HYDRA_WORKER_PASSWORD={shlex.quote(self.work_pw)} "
                f"HYDRA_EVAL_A_PASSWORD={shlex.quote(self.eval_a_pw)} "
                f"HYDRA_EVAL_B_PASSWORD={shlex.quote(self.eval_b_pw)} "
                "psql -XqAtw -v ON_ERROR_STOP=1 -U hydra_admin -d postgres -f /tmp/bootstrap-rds.sql"
            )
            assert result.strip() == marker, marker

    def check_storage(self):
        for role in ["hydra_control", "hydra_worker", "hydra_managed_owner", "hydra_eval_a", "hydra_eval_b"]:
            self.infra.fail(
                f"PGHOST={self.rds_host} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={self.tls_ca} "
                f"PGPASSWORD={shlex.quote(self.admin_pw)} psql -X -q -U hydra_admin -d postgres -c 'SET ROLE {role}'"
            )
        for db in ["source_a", "ledger_a", "source_b", "ledger_b", "managed", "journal_a", "journal_b"]:
            self.infra.fail(
                f"PGHOST={self.rds_host} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={self.tls_ca} "
                f"PGPASSWORD={shlex.quote(self.admin_pw)} psql -X -q -U hydra_admin -d {db} -c 'SELECT 1'"
            )
        # Verify least-privilege PostgreSQL database isolation over TLS verify-full.
        for user, pw, denied_dbs in [
            ("hydra_worker", self.work_pw, ["source_a", "ledger_a", "source_b", "ledger_b", "journal_a", "journal_b"]),
            ("hydra_eval_a", self.eval_a_pw, ["journal_b", "managed", "source_a"]),
            ("hydra_eval_b", self.eval_b_pw, ["journal_a", "managed", "source_b"]),
            ("hydra_control", self.ctrl_pw, ["journal_a", "journal_b"]),
        ]:
            for db in denied_dbs:
                self.infra.fail(
                    f"PGHOST={self.rds_host} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={self.tls_ca} "
                    f"PGPASSWORD={shlex.quote(pw)} psql -X -q -U {user} -d {db} -c 'SELECT 1'"
                )
        return self.provision_garage()

    def provision_garage(self):
        self.infra.succeed("hydra-k3s-garage provision")
        pub_creds = self.infra.succeed("hydra-k3s-garage credentials publisher")
        recv_creds = self.infra.succeed("hydra-k3s-garage credentials receiver")
        return pub_creds, recv_creds
