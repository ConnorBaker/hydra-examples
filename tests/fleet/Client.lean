import HydraSqlPostgres.Service

/- Use the same interpreter and libpq service as the completion-store probe.
No Hydra tables, application protocols, or scheduler are needed. -/
def main (args : List String) : IO Unit := do
  let (psql, file, service) ← match args with
    | [psql, file] => pure (psql, file, "managed")
    | [psql, file, service] => pure (psql, file, service)
    | _ => throw (IO.userError "expected psql service-file [service]")
  let db : Hydra.Sql.Postgres.Service := ⟨psql, file, service⟩
  let result ← db.transaction "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid();" true
  IO.println result.trimAscii.toString
