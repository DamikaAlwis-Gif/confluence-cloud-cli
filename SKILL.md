# Confluence Cloud CLI skill

`scripts/confluence_tool.py` is a single-file Confluence Cloud REST CLI: JSON
parameters in, Confluence REST JSON out on stdout. It supports read operations,
guarded write operations, attachments, content properties, API-token auth, and
a persistent browser-session backend.

## Mandatory write protocol

Read operations may run freely. **Write operations never execute by default**.
Every write operation is a dry run unless the parameters contain both
`"dry_run": false` and `"confirm_write": true`. `dry_run=false` without
`confirm_write=true` is a hard error, not a write.

Before any Confluence write, and for each group of writes:

1. **Read first.** Read the target page, its parent, and its current version.
   For a new page, read the intended parent and search for an existing page of
   the same title to avoid duplicates.
2. **Dry-run.** Invoke the write operation with `"dry_run": true` or omit
   `dry_run`. The tool prints the exact request as
   `{"dry_run": true, "would_execute": ...}` without writing.
3. **Present the exact write plan to the human**: target page id and title,
   create-vs-update, local files to upload, content properties to change, what
   remains untouched, verification steps, and rollback steps.
4. **Wait for explicit approval** of that exact plan. If the plan changes,
   present it again.
5. **Execute** with `"dry_run": false, "confirm_write": true`.
6. **Verify.** Read the page back and report id, title, version, parent, and
   link. For visual or layout work, additionally inspect the rendered page in a
   browser.

The two flags are a safety interlock, **not proof of human approval or an
authorization boundary**. Any local caller can provide them. The agent or human
caller is responsible for enforcing the approval protocol above.

Write operations are intentionally single-attempt. A transport error, `429`, or
`5xx` can occur after Confluence has applied a write. When such a failure is
reported, read the target before deciding whether a retry is safe.

## Configuration

Store credentials outside the repository in an env file such as
`~/.confluence-cloud-cli/confluence.env`, mode `0600`:

```sh
CONFLUENCE_HOST=your-site.atlassian.net   # bare host; no scheme or path
CONFLUENCE_EMAIL=you@example.com          # API-token backend
CONFLUENCE_TOKEN=                         # API-token backend; empty = browser
CONFLUENCE_BROWSER_PROFILE=~/.confluence-cloud-cli/browser-profile
```

Legacy `JIRA_HOST`, `JIRA_EMAIL`, `JIRA_TOKEN`, and `JIRA_BROWSER_PROFILE`
names are accepted for compatibility. Prefer the `CONFLUENCE_*` names in new
setup. Never commit the env file or browser profile, and never print the token.

The browser profile contains bearer-session cookies. It must be a dedicated
directory owned by the current user with mode `0700`; the browser backend
refuses to use a profile accessible by group or other users.

## Invocation

From the repository root:

```bash
set -a; source ~/.confluence-cloud-cli/confluence.env; set +a
uv run --with 'httpx==0.29.0' python3 \
    scripts/confluence_tool.py <operation> --params-json '<json>'
```

The browser backend re-execs itself with the pinned Playwright dependency when
needed. To create or refresh a browser session:

```bash
set -a; source ~/.confluence-cloud-cli/confluence.env; set +a
uv run --with 'httpx==0.29.0' python3 \
    scripts/confluence_tool.py confluence_login --params-json '{}'
```

Set `ATLASSIAN_HEADFUL=1` to force a visible browser window when diagnosing an
authentication problem.

## Operations

### Read

| Operation | Params | Endpoint/behavior |
|---|---|---|
| `confluence_myself` | `{}` | `GET /wiki/rest/api/user/current`; connectivity/credential check |
| `confluence_get_page` | `page_id`, `expand` (CSV, default `body.storage,version,ancestors,space`) | `GET /wiki/rest/api/content/{id}` |
| `confluence_find_page` | `space_key`, exact `title`, `expand` | `GET /wiki/rest/api/content` |
| `confluence_search` | `cql` (required), `limit` (25), `start` (0), `expand` | `GET /wiki/rest/api/content/search` |
| `confluence_get_children` | `page_id`, `limit` (50), `start` (0) | `GET /wiki/rest/api/content/{id}/child/page` |
| `confluence_get_attachments` | `page_id`, `limit` (50) | `GET /wiki/rest/api/content/{id}/child/attachment` |
| `confluence_download_attachment` | `download_path` from `_links.download`, `output` file path | downloads the attachment and writes it with mode `0600` |
| `confluence_get_property` | `page_id`, `key` | `GET /wiki/rest/api/content/{id}/property/{key}` |

### Write — dry-run by default

All write operations require both `dry_run:false` and `confirm_write:true` to
execute.

| Operation | Params | Behavior |
|---|---|---|
| `confluence_create_page` | `space_key`, `title`, `body` (storage XHTML), optional `parent_id` | creates a page and reads it back |
| `confluence_update_page` | `page_id`, `body` (storage XHTML), optional `title`, `minor_edit`, `version_message`, `expected_version` | reads current version, PUTs version+1, and reads back; ancestors, labels, and restrictions are untouched |
| `confluence_upload_attachment` | `page_id`, local `file`, optional `filename`, `comment`, `overwrite` | uploads or replaces an attachment; review the exact local path in the dry-run plan |
| `confluence_set_property` | `page_id`, `key`, scalar `value` | reads current state, then creates or version-updates a content property |

### Auth

| Operation | Params | Behavior |
|---|---|---|
| `confluence_login` | `timeout_seconds` (300) | opens a browser window, waits for manual login, and reports the authenticated user |

## Boundaries and sensitive data

- Read operations print full Confluence JSON to stdout. Treat command output,
  agent transcripts, and CI logs as potentially sensitive.
- Attachment downloads may be confidential. The tool writes them with mode
  `0600`, but the caller must still choose an appropriate directory.
- Attachment uploads can read any local file the operating-system user can
  read. Carefully review the exact file path in every dry-run plan.
- Do not paste regulated, patient, clinical, customer, or otherwise restricted
  data into prompts, commits, tickets, or pages unless you are explicitly
  authorized to process it in those systems.
- `confluence_update_page` replaces the whole body. Preserve unrelated content
  by building the new body from the current `body.storage.value`, not from
  memory.
- Only use this tool against Confluence sites and content you are authorized to
  access, and follow your organization's Atlassian automation policies.
