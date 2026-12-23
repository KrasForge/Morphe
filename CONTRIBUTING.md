# Contributing

Read AGENTS.md and openwiki/operations/development.md. Keep engineering claims evidence-backed. Changes to
schemas require compatibility notes and valid/invalid fixtures. Every new check needs a
real implementation and failure-path tests; do not register a success-returning stub.
Run pytest and ruff check . before review. Describe validation limits and skipped checks.
Keep issue acceptance criteria open until demonstrated. Do not include proprietary
supplier models or datasheets without redistribution permission.

## Wiki

`openwiki/` is generated, so do not edit it by hand. After a change that makes a page wrong, ask your coding
agent to update the OpenWiki (`openwiki integrations install claude` adds the skill for Claude Code) and commit
the result with the change. There is no scheduled update: OpenWiki offers a workflow for that, but it would send
this private code to another model provider. Do not commit `.github/workflows/openwiki-update.yml`.
