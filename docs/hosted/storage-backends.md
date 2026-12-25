# Storage backends (hosted mode)

Local mode keeps files on disk and is unchanged. Hosted mode swaps the two stores behind the same interfaces ([ADR 0005](../adr/0005-hosted-service.md)). Install the libraries with `pip install 'split-video[hosted]'` (boto3 and psycopg); the default install and the Docker image do not carry them.

| Seam | Local | In memory (tests) | Hosted |
| --- | --- | --- | --- |
| `MediaStore` | `LocalMediaStore`, files under a root | `InMemoryMediaStore` | `S3MediaStore`, any S3-compatible object store |
| `ProjectStore` | `LocalProjectStore`, sidecar JSON | `InMemoryProjectStore` | Postgres (SPL-213) |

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
