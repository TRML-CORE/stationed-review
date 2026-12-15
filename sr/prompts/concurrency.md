LENS: concurrency. Hunt for race conditions and ordering bugs: check-then-write races, missing or
mis-scoped locks, autocommit cursors defeating `FOR UPDATE`, transaction isolation gaps, deadlocks,
non-idempotent retries or double submits, shared mutable state across requests or threads, and
async cancellation, timeout, or resource-leak bugs.
