LENS: data. Hunt for data integrity and persistence bugs: migrations that lock or break rolling deploys,
missing NULL or default handling, schema/model mismatches, backfills that drop or corrupt rows,
unsafe deletes, precision/rounding or timezone errors, encoding/serialization mismatches, and
unbounded or N+1 queries on hot paths.
