# Delete with undo (SPL-244)

Hosted mode only. Built and tested on fake data (moto S3, a scratch Postgres); nothing is deployed. Code: `trash.py` (the rules), `editor/trash_routes.py`, `trash_cli.py`, the MCP tools in `mcp_server.py`, the sweep in `lifecycle.py`.

Deleting a project or an asset never removes data at once. The item moves to the trash for **7 days** (`TRASH_DAYS`, the capacity model's "deleted project" row), hidden from every list, and can be restored. Then `admin sweep` removes it for good.

| What | While in the trash | Restore |
| --- | --- | --- |
| Timeline project | its row moves to `sv_trash` with its document, revision and undo history | comes back unchanged under its name; if that name is taken now: 409 `trash.name_taken`, and the item stays |
| Asset | the file moves (server-side copy on S3, no download) to `.split-video-trash/<item id>/<file name>` and its row leaves the asset table | the file returns to its old id (or to `name (2).ext` if the name is taken) and is registered again; the asset id is derived from the content, so it is the same id and timelines that used it link up again |

- **Quota.** A trashed asset's bytes stay in the account's prefix, so they **still count against the 50 GB quota** until the item is purged (by the sweep, or early by the owner). Projects live in the database and are not part of the object-store quota.
- **Never served.** `.split-video-trash/` is a service area (`service_areas.py`): not downloadable, not shown by the media routes, not exported, not registrable as an asset.
- **Timelines keep their clips.** Deleting an asset does not edit projects that use it; those clips show as unlinked until it is restored.
- **Local mode.** Local files have no trash: the editor never deletes your files, and these routes answer 501 `trash.unsupported_backend`. (A local trash would need a move on the local store plus a sidecar; not built, hosted only by design.)

## Surfaces (same JSON)

| | |
| --- | --- |
| `DELETE /api/v1/compose/projects/{name}` | MCP `delete_project`, CLI `trash delete-project NAME --account ID` |
| `DELETE /api/v1/assets/{asset_id}` | MCP `delete_asset`, CLI `trash delete-asset ID --account ID` |
| `GET /api/v1/trash` | MCP `list_trash`, CLI `trash list --account ID` |
| `POST /api/v1/trash/{id}/restore` | MCP `restore_trash_item`, CLI `trash restore ID --account ID` |
| `DELETE /api/v1/trash/{id}` (empty one now, frees storage) | CLI `trash purge ID --account ID`; no MCP tool, an agent cannot make a mistake permanent |

An item is `{id, kind, name, deleted_at, expires_at, size}`; `GET /trash` adds `retention_days`. Deleting needs the `write` scope. Errors: `trash.not_found` (404), `trash.name_taken` (409), `trash.unsupported_backend` (501).

## Sweep

`split-video admin sweep` (dry run unless `--execute`) reports a `trash` section (`count`, `bytes`, first 50 items) and, executing, deletes the held file and the row for every item older than `--trash-days` (default 7). Closed accounts' trash goes with the account purge.

## UI

The library has a **Trash** view (restore, empty now) and every delete shows an **Undo** toast that restores the item.

## Data

Migration 9 adds `sv_trash (id, tenant, kind, name, deleted_at, size, payload)`.
