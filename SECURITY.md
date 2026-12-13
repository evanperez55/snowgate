# Security

## Reporting a vulnerability

Please report it privately through GitHub: the repository's **Security** tab, then
**Report a vulnerability**. Do not open a public issue for it.

## What snowgate touches

- It reads two `manifest.json` files and, when you ask it to, Snowflake: `EXPLAIN` on
  compiled model SQL and read-only queries on `SNOWFLAKE.ACCOUNT_USAGE`. It never runs a
  model's SQL and never writes to Snowflake.
- Credentials come from environment variables (key-pair authentication is documented
  in `docs/snowflake-setup.md`); snowgate does not store them. Use a dedicated service
  user with the read-only role from that document.
- It sends nothing anywhere except to Snowflake and, with `--github-comment`, the
  GitHub API. There is no telemetry.
- In GitHub Actions, workflows triggered by pull requests from forks do not receive
  repository secrets, so a fork cannot reach your Snowflake account through the Action.

## Supported versions

Fixes go into the latest 0.x release.
