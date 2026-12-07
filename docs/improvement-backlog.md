# Improvement Backlog

Tracked follow-ups from live multi-repo grounding, serving, and token-cost audits (2026-12-07).
All examples below use the fixture vocabulary (`frontend`, `scheduler`, `context-service`,
`usage-monitor`).

## 1. Prune retired machine-derived edges on re-extraction (`stitcher/write_door.py`)

- **Problem:** `write_door.py` adds new edges and refreshes matching ones, while keeping stored
  edges absent from the incoming patch so curator-added edges survive. When Serena drops a dead-code
  call site (`dropped-dead-code`) or a call site is deleted in source, its older `cross_service`
  entry remains on the page with an older `extracted_from.sha`.
- **Fix:** Stamp machine-emitted edges with `origin: derived` (leaving hand-written edges unset or
  `origin: curated`). During `merge_block`, drop prior `origin: derived` edges whose
  `extracted_from.repo` was re-extracted in the current patch set when the edge key is no longer
  present.

## 2. Replace JS/TS regex line-scanner with `tree-sitter` AST (`stitcher/derive.py`)

- **Problem:** `scan_js` uses a 3-line regex window. It misses object-form calls
  (`axios({ method, url })`), lacks lexical scope and import tracking, and records file stems rather
  than enclosing function/method symbols (so `ground.py` leaves JS/TS edges unattempted).
- **Fix:** Add an optional `tree-sitter` JS/TS extractor (`tree-sitter-javascript`,
  `tree-sitter-typescript`) behind the existing `Deriver` interface, emitting real enclosing symbol
  names so Serena LSP can ground TS/JS call sites as well as Python.

## 3. Separate intra-service UI routes from cross-service `dynamic` edges (`stitcher/derive.py`)

- **Problem:** Browser bundles inside a service repo (for example `scheduler`'s own dashboard
  calling relative paths like `/jobs` or `/models` on its own backend) emit dozens of low-confidence
  `dynamic` edges, accounting for the majority of remaining `dynamic` volume.
- **Fix:** Allow per-repo `[self_client_dirs]` (or automatic detection of browser-bundle directories
  calling relative `/...` paths with no external base URL) to classify intra-service UI → own-API
  calls separately from unresolved cross-service outbound calls.

## 4. Automated staleness gate (`tools/drift.py`)

- **Problem:** Served vaults drift silently when source repos advance for weeks without re-running
  `stitcher/run-pipeline.sh --env <name> --vault <dir>`.
- **Fix:** Add a fast `--max-commits-behind` / `--check` exit code to `tools/drift.py` comparing
  each served page's `extracted_from.sha` against the configured repo's `HEAD`, runnable from workspace
  health checks.

## 5. `fmg` store & MCP ergonomics (`fmg/`)

- **Problem:** Calling `fmg serve`'s `cross_service` MCP tool with default arguments (`class="all"`,
  no `node` filter) dumps ~1,500 lines into model context; `bidirectional` is still dropped by the
  store (`questions.store-surface.json` exit 6); and only `x86_64` Linux (musl) has a vendored binary
  (`ARCHITECTURE.md` §8.7).
- **Fix:**
  1. Default `cross_service` MCP queries to `class="resolved"` with a bounded `limit` and summary
     footer when truncated.
  2. Pass `bidirectional` through the Rust edge record so `questions.store-surface.json` flips green.
  3. Commit or upstream the Rust store source (`fmg/fmg-graph-store.patch`) and build static
     binaries for `x86_64-linux`, `aarch64-linux`, and `aarch64-apple-darwin`.
