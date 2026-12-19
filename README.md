# confluence-cloud-cli

A single-file Confluence Cloud REST CLI designed for careful human-controlled
automation. It supports read operations, attachment download/upload, page
creation and update, content properties, API-token authentication, and a
persistent browser-session backend.

Its distinguishing feature is a **write-approval interlock**: write operations
are dry-run by default and require two explicit boolean flags before anything
is sent to Confluence.

> **Important:** the interlock is a safety mechanism, not an authorization or
> human-presence proof. Any local caller can set both flags. If you use this
> with an AI agent or other automation, the calling workflow must present the
> dry-run plan to a human and receive explicit approval before executing it.

## Features

- Read pages, children, attachments, search results, and content properties
- Create and update pages using Confluence storage-format XHTML
- Upload and replace attachments
- Download attachments locally with owner-only file permissions
- API-token authentication preferred; persistent browser session as fallback
- Strict write flags: both `dry_run:false` and `confirm_write:true` are required
- No automatic retries for write requests, reducing duplicate-write risk
- Read retries for transient transport errors, `429`, and `5xx`
- Exact dependency pins and a `uv` lockfile
- No hardcoded credentials or tokens

## Requirements

- Python 3.10 or newer
- [`uv`](https://docs.astral.sh/uv/)
- A Confluence Cloud site you are authorized to access
- For the browser backend: Chrome or Chromium plus Playwright browser dependencies

## Installation

```bash
git clone <repository-url>
cd confluence-cloud-cli
uv sync --extra browser
```

For API-token-only use, `uv sync` is sufficient. The browser extra installs
Playwright. Depending on your platform, you may also need:

```bash
uv run playwright install chromium
```

The tool first tries system Chrome and falls back to Playwright's Chromium.

## Configuration

Create a credential env file outside the repository, for example
`~/.confluence-cloud-cli/confluence.env`, with mode `0600`:

```bash
mkdir -p ~/.confluence-cloud-cli
chmod 700 ~/.confluence-cloud-cli
cat > ~/.confluence-cloud-cli/confluence.env <<'EOF'
CONFLUENCE_HOST=your-site.atlassian.net
CONFLUENCE_EMAIL=you@example.com
CONFLUENCE_TOKEN=replace-with-an-api-token
CONFLUENCE_BROWSER_PROFILE=~/.confluence-cloud-cli/browser-profile
EOF
chmod 600 ~/.confluence-cloud-cli/confluence.env
```

Then load it before invoking the CLI:

```bash
set -a
source ~/.confluence-cloud-cli/confluence.env
set +a
```

### Authentication backends

**API token — preferred.** Set `CONFLUENCE_HOST`, `CONFLUENCE_EMAIL`, and
`CONFLUENCE_TOKEN`. The token is used only for HTTP Basic authentication to the
configured host.

**Browser session.** Leave the token empty and run `confluence_login` once. The
tool uses a dedicated persistent browser profile and calls the REST API through
the authenticated session. That profile contains bearer-session cookies and is
therefore a credential. It must be owned by the current user and have mode
`0700`; the backend refuses profiles accessible by group or other users.

Legacy `JIRA_HOST`, `JIRA_EMAIL`, `JIRA_TOKEN`, and `JIRA_BROWSER_PROFILE`
environment variables are accepted for compatibility, but new configuration
should use the `CONFLUENCE_*` names.

## Usage

The general contract is:

```bash
uv run python3 scripts/confluence_tool.py <operation> --params-json '<json>'
```

For example, check connectivity:

```bash
uv run python3 scripts/confluence_tool.py confluence_myself --params-json '{}'
```

Read a page:

```bash
uv run python3 scripts/confluence_tool.py confluence_get_page \
  --params-json '{"page_id":"123456"}'
```

Search with CQL:

```bash
uv run python3 scripts/confluence_tool.py confluence_search \
  --params-json '{"cql":"space=DOCS AND type=page","limit":10}'
```

Output is the Confluence REST response as JSON on stdout. Errors are written to
stderr and exit non-zero.

## Write safety protocol

Every write operation is a dry run unless both flags are exact JSON booleans:

```json
{
  "dry_run": false,
  "confirm_write": true
}
```

A safe write workflow is:

1. Read the target page and its parent.
2. Run the write operation as a dry run.
3. Inspect the exact `would_execute` plan, including page id, title, content
   size, property values, and any local file path.
4. Obtain explicit human approval for that exact plan.
5. Re-run with both execution flags.
6. Verify the readback result and, for layout-sensitive changes, inspect the
   rendered page in a browser.

Example create-page dry run:

```bash
uv run python3 scripts/confluence_tool.py confluence_create_page \
  --params-json '{
    "space_key":"DOCS",
    "title":"Example",
    "body":"<h2>Example</h2><p>Draft</p>",
    "dry_run":true
  }'
```

Do not execute a write merely because a dry run succeeded. The plan itself must
be reviewed and approved.

### Failed writes are not retried automatically

A network or server failure can occur after Confluence has already applied a
write. Automatically retrying in that situation can create duplicate pages,
attachment versions, or page revisions. This CLI therefore makes only one
attempt for `POST`, `PUT`, `PATCH`, and `DELETE` requests. If one fails, read
the target and decide whether retrying is safe.

Reads (`GET`, `HEAD`, and `OPTIONS`) may still be retried up to three times.

## Operations

### Read

| Operation | Required params | Purpose |
|---|---|---|
| `confluence_myself` | none | connectivity/credential check |
| `confluence_get_page` | `page_id` | read a page |
| `confluence_find_page` | `space_key`, exact `title` | find a page by title |
| `confluence_search` | `cql` | search content with CQL |
| `confluence_get_children` | `page_id` | list child pages |
| `confluence_get_attachments` | `page_id` | list attachments |
| `confluence_download_attachment` | `download_path`, `output` | download an attachment |
| `confluence_get_property` | `page_id`, `key` | read a content property |

### Write — dry-run by default

| Operation | Required params | Purpose |
|---|---|---|
| `confluence_create_page` | `space_key`, `title`, `body` | create a page |
| `confluence_update_page` | `page_id`, `body` | replace a page body |
| `confluence_upload_attachment` | `page_id`, `file` | upload or replace an attachment |
| `confluence_set_property` | `page_id`, `key`, scalar `value` | read current state, then create or version-update a content property |

### Auth

| Operation | Purpose |
|---|---|
| `confluence_login` | create or refresh the persistent browser session |

See [SKILL.md](SKILL.md) for the detailed agent-oriented invocation contract.

## Security and privacy considerations

- This is a local CLI running with the operating-system user's permissions. It
  is not a sandbox.
- The write flags are not a security boundary. Human approval must be enforced
  by the calling workflow.
- Read operations print complete Confluence JSON. Treat stdout, shell history,
  agent transcripts, and CI logs as potentially sensitive.
- Upload operations can read any local file accessible to the user. Review the
  exact path in the dry-run plan before approval.
- Downloaded attachments are written with mode `0600`; newly created download
  directories are mode `0700` subject to filesystem behavior.
- Credential env files and browser profiles must never be committed.
- Use the tool only for Confluence sites and content you are authorized to
  access, and follow your organization's Atlassian automation policies.

Additional security details and vulnerability-reporting guidance are in
[SECURITY.md](SECURITY.md).

## Development

Run the standard-library test suite:

```bash
python3 -m unittest discover -s tests -v
```

Run a syntax check:

```bash
python3 -m py_compile scripts/confluence_tool.py
```

The direct dependencies are deliberately pinned:

- `httpx==0.29.0`
- `playwright==1.66.0` (browser backend only)

`uv.lock` pins transitive dependencies and hashes for reproducible `uv sync`
installs. Review dependency changes before updating the pins.

## License

MIT — see [LICENSE](LICENSE).
