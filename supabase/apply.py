"""Apply supabase/migrations/*.sql in order through the Supabase Management API.

  SUPABASE_ACCESS_TOKEN=... python3 supabase/apply.py [--ref anosswoyjdevjuuixndr] [--expose]

--expose adds `stationed_review` to PostgREST's exposed schemas (needed for SR_STORE_URL writes).
Every migration is idempotent, so re-running is safe.
"""
import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

API = "https://api.supabase.com/v1/projects/"
SCHEMA = "stationed_review"


def call(method, url, token, body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                          "User-Agent": "stationed-review"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--ref", default="anosswoyjdevjuuixndr")
    p.add_argument("--expose", action="store_true")
    a = p.parse_args()
    token = os.environ.get("SUPABASE_ACCESS_TOKEN_CPSPEC") or os.environ.get("SUPABASE_ACCESS_TOKEN")
    if not token:
        sys.exit("set SUPABASE_ACCESS_TOKEN")
    for path in sorted((Path(__file__).parent / "migrations").glob("*.sql")):
        call("POST", f"{API}{a.ref}/database/query", token, {"query": path.read_text()})
        print("applied", path.name)
    if a.expose:
        schemas = [s.strip() for s in call("GET", f"{API}{a.ref}/postgrest", token)["db_schema"].split(",")]
        if SCHEMA not in schemas:
            call("PATCH", f"{API}{a.ref}/postgrest", token, {"db_schema": ",".join(schemas + [SCHEMA])})
        print("exposed schemas:", ",".join(schemas + ([SCHEMA] if SCHEMA not in schemas else [])))


if __name__ == "__main__":
    main()
