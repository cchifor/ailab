# specpulse preflight counts

Two counts to take once, on a copy of a backup of specpulse's SQLite database, before the PostgreSQL storage design is
fixed. The steps are in `docs/runbooks/specpulse.md`, "Preflight counts before the PostgreSQL design is fixed".

Both use the standard library of Python 3.11 or later only (an older one ends with exit 2), open the file read-only and print counts with table and column names. They
print no stored value, path or name, and an error is shown by its type only. Stored text that is not valid UTF-8 (a
repository path is bytes) is counted like any other.

| Script | Counts |
|---|---|
| `nul_count.py` | rows that hold the character U+0000, which PostgreSQL text cannot store: raw, and as the JSON escape. In every column of every ordinary table, and with `--compressed` inside the compressed columns. Split into current and history where the schema allows. |
| `p4_over_limit.py` | values that the planned limits would touch: over a limit in bytes, or only once U+0000 is written as U+FFFD; CI names and report paths over, or exactly, 1,000 characters, with `[redacted]`, or equal in their first 1,000; CI times in another form; long branches, owners and repository names in the stored settings. |

`current` means the rows that either of two runs refers to: the newest successful analysis run (`successful_run=`) and
the newest analysis run with a validation summary (`validation_base_run=`). `split_statements=N/M compiled` checks the
statements of the split before the count; `split failed` on a line means its counts are complete but not split.

| Exit | Meaning |
|---|---|
| 0 | finished, nothing found |
| 1 | finished, something found (a result, not a failure) |
| 2 | an error, or not finished: any counts printed are partial |

A run that an error or a signal ends prints `PARTIAL` after whatever it had counted, and no summary. A file that
holds none of the expected tables exits 2. The last line says how many of the expected tables and columns
were read (`expected_tables`, `expected_columns`): fewer than all means an older schema or a wrong file.
`p4_over_limit.py` then names what it could not count in a `NOT LOOKED` line and exits 2, so its 0 always means looked.

Duration, measured on synthetic files and so only a guide: `p4_over_limit.py` took 383 s on 6.1 GB with a cold cache, in an earlier form with fewer counts; it now does two to
three times the work per row, so with a warm cache expect it to take that much longer.
`nul_count.py --compressed` took under a minute on 1.15 GB, or about 5 minutes in proportion for 6 GB (an estimate).

`nul_count.py` holds one stored value at a time (the runbook gives the memory figures), so both can run
where the backup is: in the pod, with the script on stdin and nothing written (the runbook's first form):

```sh
kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- \
    python -I - --compressed --at-rest --limit-seconds 1800 "$FILE" < scripts/specpulse-preflight/nul_count.py
kubectl --context admin@ai -n specpulse exec -i deploy/specpulse -c specpulse -- \
    python -I - --at-rest "$FILE" < scripts/specpulse-preflight/p4_over_limit.py
```

An interrupted `kubectl exec` can leave the script running in the pod; the runbook says how to find and stop it.

Or on a fetched copy, from the repository root, with the copy as `$DIR/specpulse.db`:

```sh
docker run --rm -i --network none --user "$(id -u):$(id -g)" -v "$DIR":/copy:ro python:3.13-slim \
    python -I - --compressed --at-rest --limit-seconds 1800 /copy/specpulse.db < scripts/specpulse-preflight/nul_count.py
docker run --rm -i --network none --user "$(id -u):$(id -g)" -v "$DIR":/copy:ro python:3.13-slim \
    python -I - --at-rest /copy/specpulse.db < scripts/specpulse-preflight/p4_over_limit.py
```

Tests: `python -m unittest discover -s scripts/tests -p "test_specpulse_preflight.py"`.
