# Backend logging

All logs are written to `backend/logs/` (rotating, 10 MB x 5 backups each).

| File | Contents |
|------|----------|
| `app.log` | Everything (DEBUG and up) |
| `access.log` | One line per HTTP request: method, path, status, duration, client, user. Slow (>2 s) requests are flagged `SLOW` |
| `router.log` | API layer: authorisation denials, validation, business-rule rejections |
| `auth.log` | Register / login / Google login / logout / password reset / change password (emails are masked: `al***@example.com`) |
| `database.log` | MongoDB connection + **every repository call** (args, result summary, duration). Queries > 500 ms are WARNING `SLOW QUERY` |
| `parser.log` | Document parsing, GridFS-adjacent extraction, ZIP extraction (unsafe paths, zip-bomb guards, skipped entries) |
| `detection.log` | Detection jobs, per-stage timings (loading / text / code / ZIP), code pipeline segment + pair scoring, report/cluster services |
| `errors.log` | WARNING and above from anywhere, with tracebacks |

## Following one request
Every request gets an id (reuses an incoming `X-Request-ID` header, else generates one) which is
returned in the `X-Request-ID` response header and stamped on every log line, along with the JWT user id:

    2026-11-22 16:34:59 | WARNING | req=4dd56138c162 user=s1 | app.api.v1.classes:create_class:68 | Create class denied ...

    grep 4dd56138c162 logs/*.log

## Configuration (env or `.env`)
| Variable | Default | Meaning |
|----------|---------|---------|
| `LOG_LEVEL` | `DEBUG` | Level for log files |
| `LOG_CONSOLE_LEVEL` | `INFO` | Level for the console |
| `LOG_DIR` | `logs` | Output directory |
| `LOG_JSON` | `false` | `true` = JSON lines instead of text |

## Helpers (`app/core/logging.py`)
* `get_logger(__name__)`, `get_auth_logger()`
* `with log_timing(logger, "operation", doc_id=...):` / `@timed(logger)` - start/end/duration + exception logging
* `mask_email(email)`
* `@instrument_repository` (`app/db/repo_logging.py`) - decorate a new repository class to get call logging for free

## Never logged
Passwords, password hashes, reset tokens, JWTs, Mongo URI, request bodies, and the values of
`token` / `password` query params. Validation errors log field names and messages only.
