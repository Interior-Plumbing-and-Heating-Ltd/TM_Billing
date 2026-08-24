# Generated Postgres schema

`schema_postgres.sql` is generated from the SQLAlchemy models — do not hand-edit it.
Regenerate after a model change:

```bash
python - <<'PY' > sql/schema_postgres.sql
from sqlalchemy.schema import CreateTable, CreateIndex
from sqlalchemy.dialects import postgresql
from app import models  # noqa
from app.database import Base
d = postgresql.dialect()
print("-- IPH TM Billing / Flo Connect schema, generated from SQLAlchemy models")
for t in Base.metadata.sorted_tables:
    print(str(CreateTable(t, if_not_exists=True).compile(dialect=d)).strip() + ";")
    for ix in sorted(t.indexes, key=lambda i: i.name):
        print(str(CreateIndex(ix, if_not_exists=True).compile(dialect=d)).strip() + ";")
    print()
PY
```

You normally don't need it: `init_db()` calls `create_all`, so a fresh Postgres database
gets the schema on first start. It's here for review, for provisioning a database outside
the app, and as the record of what was applied to Supabase.

`rls_lockdown.sql` is the other half, and it is **not** optional. Supabase publishes the
`public` schema through PostgREST and the anon key is a public credential by design, so
every table is left with RLS enabled and no policies — which denies everything RLS applies
to. The app is unaffected: it connects as the table owner over a direct Postgres
connection, and ownership bypasses RLS. Run it again after adding tables.
