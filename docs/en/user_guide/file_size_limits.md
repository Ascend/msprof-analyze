# File size limits

Shared input size checks in cluster analysis, comparison, and Advisor use the following defaults.
One GiB is 1024³ bytes. A file exactly at the limit is accepted.

| Input type | Default limit | Environment variable |
| --- | --- | --- |
| CSV, JSON, YAML, DB, and other data files | 50 GiB | `MSPROF_ANALYZE_MAX_FILE_SIZE_GIB` |
| Plain text readers and `.txt`, `.log`, `.ini`, `.cfg` files checked by the path size checker | 10 GiB | `MSPROF_ANALYZE_MAX_TEXT_SIZE_GIB` |

Set positive integer limits in GiB before running the command, for example:

```bash
export MSPROF_ANALYZE_MAX_FILE_SIZE_GIB=60
export MSPROF_ANALYZE_MAX_TEXT_SIZE_GIB=20
```

Unset variables use the defaults. Empty values, zero, negative values, and non-integers produce an explicit error.
These variables change size checks only; ownership and permission checks still apply.
Some internal interfaces accept explicit byte limits, which take precedence over environment variables.

Oversized CSV, JSON, YAML, and plain text files raise `FileSizeError`, a subclass of `RuntimeError`, with the path,
actual size in bytes, effective limit, and adjustment instructions. Shared readers do not return empty dictionaries,
lists, or strings because of a size limit. An oversized DB file is skipped with a logged error (the database is not
read), which does not interrupt the rest of the analysis. Existing empty-file and corrupted-file handling is retained.

Shared checks that previously supported `--force` still do. This option also bypasses ownership and permission checks.
When `--force` bypasses the size check, the environment variables above are not read.

## Independent 64 GiB limit

Advisor's `FileOpen` and `check_path_valid`, including timeline input checks, retain their default 64 GiB limit.
Neither the variables above nor `--force` override this check. Internal callers can pass an explicit byte `max_size`.
Files passing through multiple checks must satisfy every applicable limit.

The 50 GiB and 10 GiB defaults are file size thresholds, not memory requirements or a guarantee of large-file support.
Some readers load entire files, and memory use can exceed file size. Adjust limits to the available resources.
