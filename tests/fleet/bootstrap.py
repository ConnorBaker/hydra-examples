def start_storage():
    infra.start()
    infra.wait_for_unit("postgresql.service", timeout=timedelta(seconds=120))
    infra.wait_for_unit("garage.service", timeout=timedelta(seconds=120))
    infra.wait_for_open_port(5432, timeout=timedelta(seconds=60))
    infra.wait_for_open_port(GARAGE_PORT, timeout=timedelta(seconds=60))

    infra.succeed(
        f"su - postgres -c \"psql -v ON_ERROR_STOP=1 -c \\\"CREATE ROLE hydra_admin LOGIN CREATEDB CREATEROLE PASSWORD '{ADMIN_PW}'\\\"\""
    )


def bootstrap_local():
    infra.succeed(f"cat <<'EOF_SQL' > /tmp/bootstrap-rds.sql\n{BOOTSTRAP_SQL}\nEOF_SQL")
    for _ in (1, 2):
        infra.succeed(
            f"PGHOST={RDS_HOST} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={TLS_CA} "
            f"PGPASSWORD={shlex.quote(ADMIN_PW)} "
            f"HYDRA_CONTROL_PASSWORD={shlex.quote(CTRL_PW)} "
            f"HYDRA_WORKER_PASSWORD={shlex.quote(WORK_PW)} "
            f"HYDRA_EVAL_A_PASSWORD={shlex.quote(EVAL_A_PW)} "
            f"HYDRA_EVAL_B_PASSWORD={shlex.quote(EVAL_B_PW)} "
            f"psql -X -q -v ON_ERROR_STOP=1 -U hydra_admin -d postgres -f /tmp/bootstrap-rds.sql"
        )


def check_storage():
    for role in ["hydra_control", "hydra_worker", "hydra_managed_owner", "hydra_eval_a", "hydra_eval_b"]:
        infra.fail(
            f"PGHOST={RDS_HOST} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={TLS_CA} "
            f"PGPASSWORD={shlex.quote(ADMIN_PW)} psql -X -q -U hydra_admin -d postgres -c 'SET ROLE {role}'"
        )
    for db in ["source_a", "ledger_a", "source_b", "ledger_b", "managed", "journal_a", "journal_b"]:
        infra.fail(
            f"PGHOST={RDS_HOST} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={TLS_CA} "
            f"PGPASSWORD={shlex.quote(ADMIN_PW)} psql -X -q -U hydra_admin -d {db} -c 'SELECT 1'"
        )
    # Verify least-privilege PostgreSQL database isolation over TLS verify-full.
    for user, pw, denied_dbs in [
        ("hydra_worker", WORK_PW, ["source_a", "ledger_a", "source_b", "ledger_b", "journal_a", "journal_b"]),
        ("hydra_eval_a", EVAL_A_PW, ["journal_b", "managed", "source_a"]),
        ("hydra_eval_b", EVAL_B_PW, ["journal_a", "managed", "source_b"]),
        ("hydra_control", CTRL_PW, ["journal_a", "journal_b"]),
    ]:
        for db in denied_dbs:
            infra.fail(
                f"PGHOST={RDS_HOST} PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT={TLS_CA} "
                f"PGPASSWORD={shlex.quote(pw)} psql -X -q -U {user} -d {db} -c 'SELECT 1'"
            )
    return provision_garage()


def provision_garage():
    infra.succeed("hydra-k3s-garage provision")
    pub_creds = infra.succeed("hydra-k3s-garage credentials publisher")
    recv_creds = infra.succeed("hydra-k3s-garage credentials receiver")
    return pub_creds, recv_creds
