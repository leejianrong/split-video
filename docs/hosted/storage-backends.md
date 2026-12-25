# Storage backends (hosted mode)

Local mode keeps files on disk and is unchanged. Hosted mode swaps the two stores behind the same interfaces ([ADR 0005](../adr/0005-hosted-service.md)). Install the libraries with `pip install 'split-video[hosted]'` (boto3 and psycopg); the default install and the Docker image do not carry them.

| Seam | Local | In memory (tests) | Hosted |
| --- | --- | --- | --- |
| `MediaStore` | `LocalMediaStore`, files under a root | `InMemoryMediaStore` | `S3MediaStore`, any S3-compatible object store |
| `ProjectStore` | `LocalProjectStore`, sidecar JSON | `InMemoryProjectStore` | `PostgresProjectStore`, Postgres |

## Object store (`S3MediaStore`)

Configuration is environment variables only. Credentials are never read from a file in the repo, never logged, and never part of `repr` or an error message.

| Variable | Meaning | Default |
| --- | --- | --- |
| `SPLIT_VIDEO_S3_BUCKET` | bucket name (required) | |
| `SPLIT_VIDEO_S3_ENDPOINT_URL` | endpoint of a non-AWS store (Ceph, Garage, SeaweedFS, ...) | AWS |
| `SPLIT_VIDEO_S3_REGION` | region | `us-east-1` |
| `SPLIT_VIDEO_S3_PREFIX` | the part of the bucket this store owns; hosted mode gives each user their own | none |
| `SPLIT_VIDEO_S3_ADDRESSING` | `path` or `virtual` | `path` |
| `SPLIT_VIDEO_S3_ACCESS_KEY_ID`, `SPLIT_VIDEO_S3_SECRET_ACCESS_KEY` | the key pair | else the standard `AWS_*` variables, else boto3's own credential chain |

On the k3s node the key pair comes from the cluster's secret store into the pod environment (`dopbase` holds the source of truth); it does not pass through chat or a file.

How it maps to the interface:

- A media id is the object key without the prefix. Ids stay opaque to the engine; `..` is refused (`MediaOutsideRootError`), so a store cannot reach outside its prefix. Directories are the implicit folders of keys.
- Derived caches and the asset table are ordinary objects beside the media, named as in local mode. A cache is valid for one size and ETag, so overwriting the media invalidates it.
- `open_read` is a seekable stream of ranged GETs (1 MB buffer): the editor serves a video without downloading it.
- `local_path`, `write_local` and `probe` go through scratch space where ffmpeg needs a real file. Probing by URL instead belongs to the upload validation gate (SPL-238).
- `presign_get` and `presign_put` return a short-lived URL for one object and one verb: 15 minutes by default, 1 hour at most. Reads honour `Range`. A browser or agent moves bytes straight to and from the object store, never through the API.

## Contract tests

`tests/unit/test_media_store_contract.py` is one suite run against local, in-memory, `s3-moto` and `s3-real`. moto is an in-process fake of S3 (it does not check signatures, so that one check runs on the real server only). `s3-real` needs `SPLIT_VIDEO_TEST_S3_ENDPOINT_URL` (plus `SPLIT_VIDEO_TEST_S3_ACCESS_KEY` and `_SECRET_KEY`); without it the tests skip with that reason. CI runs them in the `hosted-contract` job against a real S3 server, Scality CloudServer in memory mode (`zenko/cloudserver`). MinIO's community image is no longer published, so it is not used. That job is not a required check, so a flaky service image cannot block a merge.

To run it yourself: `docker run --rm -p 8000:8000 -e S3BACKEND=mem -e SCALITY_ACCESS_KEY_ID=accessKey1 -e SCALITY_SECRET_ACCESS_KEY=verySecretKey1 zenko/cloudserver:8.2.7`, then `SPLIT_VIDEO_TEST_S3_ENDPOINT_URL=http://127.0.0.1:8000 uv run pytest tests/unit/test_media_store_contract.py -rs` (the test key pair defaults to the two above).

Which S3 server runs in production on the k3s node is an open choice (the code only uses the S3 API); it needs multipart upload, presigned URLs and `Range` reads.

## Projects in Postgres (`PostgresProjectStore`)

Needs `SPLIT_VIDEO_DATABASE_URL` (a libpq connection string; it carries the password, so it comes from the environment only and is never printed) and optionally `SPLIT_VIDEO_DATABASE_POOL_SIZE` (default 10). `split-video db migrate` creates or upgrades the schema; it is safe to repeat and to run from several replicas at once.

- One table, `sv_projects`, keyed by `(tenant, kind, project_id)`. `document` is the same JSON the local store writes to a sidecar file (a `jsonb` column), `history` is the undo log, `revision` is the concurrency check. No format version changed and none is needed: a document is a sidecar file's content.
- Every write is one transaction: take a per-project advisory lock, read the revision, compare it with `base_revision`, write revision + 1. A stale `base_revision` raises `RevisionConflictError` (HTTP 409, CLI exit code, MCP error), exactly as the local store does, and nothing is written. Without a `base_revision` the write applies to the latest, and the lock still stops two writers losing each other's changes, across threads, processes and replicas.
- A store is built for one `tenant` (a user id in hosted mode). Another tenant's rows are not visible, even under the same project name; the routes never decide ownership.
- Writes announce revisions through the same `announce_revision` hook as the other stores, in this process only. A second replica notices changes by polling `peek_revisions`, as the editor already does for files.

### Import and export

`split-video db import ROOT --tenant T` copies every sidecar project under ROOT, with undo logs, into the database; `split-video db export ROOT --tenant T` writes them back. Documents are copied unchanged, so a round trip gives the same JSON. Neither direction replaces an existing project unless `--overwrite` is given; an overwritten database project keeps counting its revision upward, so a client holding an older `base_revision` still gets its conflict. This is an operator command (no API or MCP twin).

Contract tests: `test_revisions.py` and `test_history.py` run against memory, local and Postgres; `test_project_transfer.py` covers import, export, tenants and the CLI. Postgres has no faithful fake, so they need `SPLIT_VIDEO_TEST_DATABASE_URL` (any scratch database; each test uses its own tenant and cleans up) and skip with that reason without it. The `hosted-contract` job provides a `postgres:16` service container.
