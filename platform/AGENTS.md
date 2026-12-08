# Repository Guidelines

## Project Structure & Scope

This repository contains the modular data-development platform under active development. `specs/` holds the Chinese Spec Kit feature artifacts; `apps/web/` is the Vue workbench; `apps/api/` is the FastAPI service; `packages/contracts/` holds shared JSON contracts; `deployments/local/` contains local-only development setup. Root numbered Markdown files are research and architecture records. The `prototype/` directory is a static concept mockup, not the production frontend. Do not treat sibling projects or external systems as part of this repository.

## Build, Test, and Development

Web: `pnpm dev:web`, `pnpm build:web`. API: `uv run --project apps/api uvicorn app.main:app --reload --port 8765`. Run commands from this repository root. Do not connect to production systems from local development.

## Documentation Style

Write project specifications and user-facing documentation in Simplified Chinese. Use descriptive Markdown headings, short direct paragraphs, and tables for comparable facts. Preserve exact names for commands, paths, APIs, database objects, and system identifiers. Label facts as verified, unverified, demo, or historical. Do not include passwords, tokens, private keys, or production data. Vue components use 2-space indentation, TypeScript strict mode, Composition API, and feature-oriented modules; Python uses 4 spaces, type hints, Pydantic schemas, and framework-neutral domain services.

## Testing and Validation

No production integration is configured yet. Verify code changes with the available build/type checks when requested; distinguish static checks and local simulation from real browser, database, or DS verification. Never point local demo configuration at production.

## Commits and Pull Requests

The available Git history reports one commit, `Initial commit`; it does not establish a commit-message convention. Use a short, imperative summary that identifies the change, for example `Document environment inventory`. Pull requests should explain the purpose and affected documents, link any relevant request, and note validation performed. Include screenshots only when a rendered visual change needs them.

## Safety and Scope

Use this repository's Spec Kit artifacts and relevant skills to prepare reviewable changes. Platform Agent CLI providers are configurable adapters; keep their credentials outside prompts, repository files, and ordinary database columns. Database access is read-only by default; do not run DS workflows, write remote resources, or change data without explicit authorization for the exact action and target. Never treat demo data as live system state.
