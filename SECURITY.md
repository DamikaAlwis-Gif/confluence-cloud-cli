# Security policy

## Scope and threat model

`confluence-cloud-cli` is a local command-line program. It runs with the
permissions of the operating-system user and is not a sandbox. It handles two
kinds of credentials:

- an Atlassian API token when `CONFLUENCE_TOKEN` is configured; or
- Atlassian browser-session cookies in the persistent browser profile.

The write-approval flags are a safety interlock intended to prevent accidental
writes. They are not an authentication mechanism, authorization boundary, or
proof that a human approved an operation. Any process that can invoke the CLI
can provide both flags. Agent workflows must enforce human review outside the
program.

## Supported use

Use the current default branch or the newest release. There are no long-term
support branches.

## Reporting a vulnerability

Please do not disclose a security vulnerability in a public issue, pull
request, or discussion before the maintainer has had a reasonable opportunity
to investigate and respond.

If GitHub private vulnerability reporting is enabled for the repository, use
**Security → Advisories → Report a vulnerability**. Otherwise, contact the
maintainer through the repository owner's GitHub profile and include:

- affected commit or release;
- reproduction steps or a proof of concept;
- expected and actual behavior;
- whether credentials, attachments, page content, or write integrity are at
  risk; and
- any suggested mitigation.

Do not include real API tokens, session cookies, private page content, or
confidential attachments in a report. Redact credential values and use test
data where possible.

## Operational security guidance

- Keep credential env files outside the repository with mode `0600`.
- Keep the browser profile dedicated to this tool, owned by the current user,
  with mode `0700`.
- Never commit credential files, browser profiles, downloaded attachments, or
  private Confluence exports.
- Treat stdout, shell history, agent transcripts, and CI logs as potentially
  sensitive because read operations print complete Confluence JSON.
- Review exact local file paths before approving attachment uploads.
- After a failed write request, read the target before retrying; the write may
  already have been applied.
- Pin and review dependencies rather than installing floating versions.
