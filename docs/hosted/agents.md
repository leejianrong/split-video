# Agent access: MCP over HTTP (SPL-224)

The hosted process serves the same MCP tools as `split-video mcp`, over [streamable HTTP](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports#streamable-http), at **`/mcp`** on the app's own origin. It is the one path outside `/api/v1` (MCP versions itself through its protocol version header), and it is not in `openapi.json`. Local mode is unchanged: `split-video mcp` still speaks stdio over a `--root` folder.

## Connect an agent

Make an API key in the browser (keys page, or `POST /api/v1/auth/keys`; see [identity](identity.md)), then:

```bash
claude mcp add --transport http split-video https://edit.example.com/mcp \
  --header "Authorization: Bearer $SPLIT_VIDEO_KEY"
```

Any MCP client that supports streamable HTTP and a custom header works the same way; a JSON config entry is `{"type": "http", "url": "https://edit.example.com/mcp", "headers": {"Authorization": "Bearer svk_..."}}`. Keep the key in an environment variable or the client's secret store, never in a file you commit.

## What a request is

| Step | Rule |
| --- | --- |
| Authentication | `Authorization: Bearer <api key>` only. The key is resolved by `IdentityService.principal_for_key`, the same function the HTTP API uses, so scopes, expiry, revocation and a disabled account behave identically and take effect on the next request. A session cookie is **not** accepted, and a missing or bad key is `401` with `WWW-Authenticate: Bearer`. |
| Tenant | The key's account is the tenant. Each tool call runs against that account's `ProjectStore` and `MediaStore` (`TenantStoreProvider`: its rows in Postgres, its prefix in the bucket) and its own jobs. The tool server is one object for everyone, but it holds no state: the transport is stateless and the stores are looked up per call from the authenticated principal, so no data or session is shared between users. |
| Scopes | A tool the server marks read-only needs `read`; `render_timeline`, `queue_renders`, `export_project`, `split_by_silence` and `highlights_video` need `render` (as the matching HTTP routes do); every other tool needs `write`. Scopes do not include each other. A tool the key cannot call is left out of `tools/list` and, if called anyway, fails with the catalogue error `auth.insufficient_scope` (`details.needs` names the scope). |
| Paths | There is no local disk. A path argument is an id inside the caller's own storage prefix: `..` escapes are refused, an absolute path is just a name in the caller's own workspace. Files come in with the upload tools (below), and `scan_library` registers what is there. |
| Jobs | A job started through MCP is owned by the caller; another user's job id is "unknown job", as on the HTTP routes. |
| Results | The tools are the stdio server's tools, unchanged, so a result is the same JSON the CLI and the HTTP routes give (tested against the stdio server on the same stores). Errors are the same catalogue payload (`code`, `message`, `fix`) in the tool error text. |
| Body size | A tool call is JSON and capped at 4 MiB. File bytes never go through a tool call: see the upload flow. |

## Bring a file in

`start_upload` (name, size, sha256) returns the part size and count, or `status: complete` when the same bytes were stored before. `get_upload_part_urls` returns one presigned `PUT` per part; the agent sends each part's bytes straight to the object store with an ordinary HTTP client, then `complete_upload` verifies size and hash and the file is its `media_id`. `get_upload` lists the parts already stored, so an interrupted upload resumes. The raw-body `POST /api/v1/assets/upload` is refused on a hosted server (403 `upload.use_resumable`, SPL-247): it would carry the bytes through the API and its tunnel.

## Tests

`tests/integration/test_hosted_mcp.py` drives the app with the official MCP client over HTTP (in process): 401s, scopes per tool, two users sharing nothing (stores, timelines, assets, jobs), path escapes, JSON equal to the stdio server's, revocation. `tests/integration/test_hosted_mcp_backends.py` runs the assembled `create_hosted_app` over Postgres and moto S3: an upload by presigned URL, then work on the file, then a second user who sees none of it (CI job `hosted-contract`).

## Limits

Job closures: tools whose engine code still submits closures instead of `SpecWork` (see [workers](workers.md)) fail in hosted mode with a job error until their handler exists, on MCP as on HTTP. An engine function that fans work out to a thread pool of its own loses the caller context and fails closed (it never reaches another user's data). `display_path` in a few job messages names the bucket and the caller's own prefix.
