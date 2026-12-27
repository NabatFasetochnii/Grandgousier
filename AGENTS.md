# Repository instructions

## Persistent catalog goal

Grandgousier is intended to efficiently build a reproducible photometric catalog from already-prepared archival observations. Its primary result is linked source, observation, and measurement tables with stable identities, correct time, uncertainties, flags, and provenance. The main pass reuses suitable products, performs only necessary measurement and calibration, uses bounded memory, and can resume without reprocessing completed data. Variability research, detailed diagnostics, individual light curves, and plots are separate work when needed.

This is the target direction, not a claim that the current code fully complies. Do not silently disable scientific stages. A method or product change requires an explicit scoped task and validation appropriate to its scientific and operational effect.

## Scope and planning

- Treat the active user task or plan item as the current scope; do not implement neighboring ideas.
- Use a catalog-first, minimal-diff approach. New modes, parameters, tables, reports, caches, or abstractions need a concrete requirement.
- Before editing, find the existing entry point, mechanism, data contract, and checks that already address the problem.
- Prefer reuse of existing mechanisms over parallel implementations; preserve public behavior outside the task.
- Take observations, series, and file locators from registered database or standard configuration relationships.
- Do not make users manually select files or catalogs when the repository already records the required association.
- Keep science changes distinct from execution or representation changes. Batching, caching, and shorter reports must preserve required values and lineage.
- Record discoveries outside scope as separate suggestions, not as unrequested patches.

## Products, identity, and time

- Reuse a ready product only after checking its method, format, and provenance. A SExtractor catalog is not automatically equivalent to current COM or aperture photometry.
- The absence of a `.cat` file alone does not disqualify an otherwise usable FITS product.
- Physical observation identity is authoritative metadata: MASTER uses `UNIQNUM`; RoboPhot uses `SERNUM` plus `DATE-OBS`.
- Paths and URLs are mutable locators, never physical identity. Preserve stable logical identities when rebuilding or comparing products.
- `DATE-OBS` is UTC. Operational observing dates follow the configured site timezone and local-noon boundary, not noon UTC or the host-local timezone.
- Do not mix filters, cameras, or instruments without the corresponding calibration and provenance.
- Object identity is opaque and catalog-independent. Do not merge same-catalog sources only because their astrometry is close; ambiguity creates a new object.

## Measurement and target rules

- Use the accepted COM policy and its permitted fallback when measuring FITS images; do not invent a new centroid policy.
- Keep catalog coordinates separate from measured pixel centers. Catalog coordinates provide reference context; pixel measurements drive photometry.
- Frame pointing, WCS reference, or image center is not a target identity. Without a trusted explicit identifier, catalog identifier, or paired coordinates, do not assign a target by frame center.
- Do not add proper-motion queries to ordinary photometry without a separate necessity and validation plan.
- Treat an instrument- or frame-specific target resolution failure as a provenance problem, not an invitation to guess.

## Gaia and storage discipline

- Acquire transient Gaia data at field scope, reuse it across the field's series, and release it after the field.
- Request only needed columns and promote only selected or used identities with compact provenance; do not accumulate complete transient catalogs in the database.
- Neighbor checks must retain weak sources; a working G-magnitude selection must not become a completeness claim or silently remove faint neighbors.
- Distinguish one logical catalog retrieval from its physical query chunks and provider attempts when reasoning about completeness, cost, or retries.
- Preserve the accepted immutable BASE plus narrow SCIENCE representation and normalized corrections. Do not restore full measurement copies at every derived layer.
- A quality or diagnostic flag, `is_rejected` mark, or exclusion from one query is not physical deletion. Confirm the actual reader and exporter before calling rows or products deleted.
- Keep provenance, source/frame/series identities, centers, fluxes, uncertainties, and required corrections through representation or execution changes.

## Environment and public entry points

- Reuse the working environment and established commands.
- `pyproject.toml` is authoritative for package metadata and dependencies; a legacy lockfile is not a production lockfile.
- Public API entry points are under `grandgousier.api`; the CLI is `python -m grandgousier.cli` and is also installed as `grandgousier`.
- Use the repository's supported Python and PostgreSQL environment when the scoped task actually needs them.

## Current runtime, schema, and workflow contracts

- This is a Python 3.11+ package backed by PostgreSQL; the supported development shell is Windows/PowerShell. If the environment is absent, create and install it once, then reuse it.
- Grandgousier 0.7 is a fresh clean-baseline schema epoch. Use `init-db` only for a new empty clean 0.7 database; never replay legacy migrations or migrate frozen 0.6 in place.
- Keep detection storage normalized through `detection_runs` and `detection_run_frames`; do not repeat run configuration on high-cardinality rows. Do not alter `frame_catalog_links` without a real PostgreSQL EXPLAIN/bytes benchmark.
- `process-archive-path` is plan-only unless `--execute`. `process-field-archive` is resumable; for an incomplete rebuild, confirm the plan and use explicit `--resume` rather than rerunning Stage 2 blindly.

## Proportional verification

- Choose checks from the change. Markdown changes need link, format, and discovery checks; Python changes need focused tests and relevant lint or compile checks.
- Full pytest, packaging, and release checks are for changes that affect them or for an explicit request, not a universal precondition.
- Synthetic or mock tests do not establish real-data science accuracy, server performance, or archive completeness.
- Use representative real evidence, bounded measurements, and existing reports when the task requires scientific or performance conclusions; state what remains unverified.
- Do not claim PASS for work that was not run, and do not use historical results as validation of a changed checkout.

## Data access, privacy, and authorization

- Frozen or reference databases are read-only. Identify the actual target rather than deciding that every database is frozen or disposable from an old name.
- A current scoped task and its existing permissions define authorization. Do not repeat ceremonial approval inside an already authorized scope, and do not transfer authorization from one operation to another.
- Database writes, migrations, cleanup, deletion, server execution, and science-data changes require the appropriate explicit task and authorization.
- Never publish credentials, credential-bearing connection URLs, authorization headers, private configuration, or raw environment and log contents.
- A documentation-only task does not authorize server or database access, cleanup, migrations, product overwrite, or scientific data writes.

## Canonical references

- Read relevant sections of `CONTEXT.md`, `context/project_state.yaml`, `docs/CURRENT_ARCHITECTURE.md`, and `docs/ROADMAP.md` before changing database, pipeline, or scientific behavior.
- Use `docs/PROJECT_HISTORY.md` for history only; dated READY or STOP entries are not current instructions by themselves.
- Do not create placeholder canonical documents or per-patch README, release-note, or handoff files.

## Skills index

- `grandgousier-implement`: use for a scoped implementation or correction; explicitly select it with the `skill` tool using the exact ID `grandgousier-implement`.
- `grandgousier-review`: use for evidence-based review of changes, behavior, or architecture; explicitly select it with the exact ID `grandgousier-review`.
- `grandgousier-performance`: use for bounded time, memory, I/O, and scale analysis; explicitly select it with the exact ID `grandgousier-performance`.
- Descriptions advertise relevance, but do not guarantee automatic loading. The skill body is available only after explicit selection or another supported load action.
## Operational defaults

- Treat a plan-only result as planning evidence, not as proof that processing or publication ran.
- Prefer resumable work and reuse of completed products; do not rerun completed stages merely to obtain a familiar log.
- Use bounded batches for geometry, detections, measurements, and exports rather than whole-series materialization.
- Compare rebuilds by logical observation, object, frame, series, and product identities, not surrogate numeric IDs.
- Inspect actual schema columns, constraints, and reader behavior before writing a database query or migration.
- Qualify joined columns and use explicit typed parameters when a database task is authorized.
- Use exact row counts for baselines; planner estimates are not acceptance evidence.
- Keep plan, execute, materialize, export, and cleanup states distinguishable in commands and reports.
- Preserve prior products until the current reader, exporter, and provenance chain show that replacement is safe.
- Stop on a contract mismatch or ambiguous target rather than compensating with a broader selection.
- Keep reports compact without discarding values needed to reproduce or review a result.
- A successful command exit is execution evidence only; it is not by itself scientific acceptance.
- For read-only diagnostics, use the smallest guarded scope that can answer the stated question.
- Do not expose private file contents merely to make a status report appear complete.
- Keep environment setup, data selection, execution, and release as separate decisions.
- Do not broaden a local check into an archive-wide claim without representative scale and provenance evidence.
- Preserve resume and idempotency semantics when changing orchestration or output representation.
- If a proposed optimization changes which rows exist or which rows are exported, review it as a science/product change.
