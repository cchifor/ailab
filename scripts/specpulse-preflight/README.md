# specpulse preflight counts

Two counts to take once, on a copy of a backup of specpulse's SQLite database, before the PostgreSQL storage design is
fixed. The steps are in `docs/runbooks/specpulse.md`, "Preflight counts before the PostgreSQL design is fixed".

Both use the standard library of Python 3.11 or later only (an older one ends with exit 2), open the file read-only and print counts with table and column names. They
print no stored value, path or name, and an error is shown by its type only. Stored text that is not valid UTF-8 (a
repository path is bytes) is counted like any other.

| Script | Counts |
|---|---|
| `nul_count.py` | rows that hold the character U+0000, which PostgreSQL text cannot store: raw, and as the JSON escape. In every column of every ordinary table, and with `--compressed` inside the compressed columns. Split into current and history where the schema allows. |
| `p4_over_limit.py` | values that the planned limits would touch, listed below. |

What `p4_over_limit.py` counts, and where:

- **Bytes over a limit**, each also "only once U+0000 is written as U+FFFD":
  - 1200: `ci_case_names.classname`, `.name`; `ci_report_entries.path`
  - 1024: `chunk_signals.value`, `.path`; `path` of `file_index`, `file_chunks`, `snapshot_files`, `run_churn`,
    `run_commit_files`, `spec_changes`, `spec_docs`, `test_declarations`, `test_inventory_files`, `quality_file_facts`,
    `quality_line_facts`; `requirements.doc_path`; `workflow_key` of `ci_runs`, `ci_workflows`
  - 1100: `requirement_versions.req_key`; `run_feature_sets.key`
  - 512: `branch` of `ci_runs`, `ci_ingest`, `ci_ingest_gaps`, `ci_newest`
  - 256: `agent_calls.served_model`; 128: `agent_calls.stop_reason`
  - 201: `repository` of `ci_ingest`, `ci_ingest_gaps`, `ci_runs`, `ci_workflows`, `ci_artifacts`, `ci_report_entries`,
    `ci_newest`, `test_result_sets`
  - 255 and 2600: `users.username`
- **Over 1,000 characters:** `ci_case_names.classname`, `.name`; `ci_report_entries.path`.
- **Exactly 1,000 characters**, and **holds `[redacted]`:** rows of `ci_case_names` (class or test name, one count) and,
  apart from them, of `ci_report_entries.path`.
- **Equal in the first 1,000 characters:** groups of `ci_report_entries.path` within one artifact.
- **Times not empty and not `YYYY-MM-DDTHH:MM:SSZ`:** `ci_runs.created_at`, `.updated_at`; `ci_artifacts.created_at`;
  `ci_newest.created_at`; `ci_ingest.cursor`; `ci_ingest_gaps.created_from`, `.created_to`.
- **Stored sources (`settings`):** names in `branches` and `impl_branch` over 512 bytes; owner and repository name of the
  two repository URLs over 100 characters. The branch and pin of a feature set are not looked at.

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
`p4_over_limit.py` then names what it could not count (a missing table or column, a statement that failed, stored
sources that cannot be read, or a repository URL that is not of the form the product accepts) in a `NOT LOOKED` line and
exits 2, so its 0 always means looked. The other counts are still taken.

Duration. `p4_over_limit.py`: expect 10 to 20 minutes on a 6 GB file with a cold cache. That is not measured: an
earlier form with fewer counts took 383 s on a synthetic 6.1 GB file, this one does two to three times the work per row
and reads the long paths of `ci_report_entries` once more for the groups. Three times 383 s is 19 minutes, not far from
the default `--limit-seconds` of 1800 (30 minutes): if the run ends `NOT FINISHED`, run it again with a higher limit.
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
