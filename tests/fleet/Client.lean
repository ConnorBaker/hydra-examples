import HydraSqlPostgres.Service

/- Use the same interpreter and libpq service as the completion-store probe.
No Hydra tables, application protocols, or scheduler are needed. -/
def main (args : List String) : IO Unit := do
  let [psql, file] := args | throw (IO.userError "expected psql service-file")
  let db : Hydra.Sql.Postgres.Service := ⟨psql, file, "managed"⟩
  let result ← db.transaction "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid();" true
  IO.println result.trimAscii.toString
