---
name: grandgousier-review
description: Use for evidence-based review of Grandgousier changes, architecture claims, data lineage, and scientific or operational risk.
---

## Evidence chain

- Start with the exact review question and the claimed acceptance boundary.
- Trace material claims from input and selection through computation and recording to the reader, API, or export.
- Include defaults, exception paths, fallback behavior, and scope filters in the trace.
- Cite the concrete files, functions, data fields, or reports that support each conclusion.
- Check current code and current data contracts; do not treat a historical report as current checkout validation.

## Semantics that must not be conflated

- Distinguish physical deletion from absence of materialization or a derived copy.
- Distinguish a quality flag, `is_rejected`, and exclusion from one query or export.
- Inspect the actual reader and exporter before claiming that rows, products, or variables were deleted.
- Distinguish an optimization that exists from one used by the active recipe and from work not yet implemented.
- Check that the active chain can actually reach and use a proposed fast path.
- Ask whether added complexity is necessary for the scoped task; do not convert review into a new feature list.

## Evidence limits

- State the mock, fixture, sample, baseline, and changed-checkout boundaries of every result.
- Twenty frames do not establish archive-wide behavior, and a mock does not establish real-data science correctness or server performance.
- Separate a new regression from a confirmed baseline; use focused checks instead of repeating the entire suite without a question.
- Explain complexity and resource claims with observed evidence or a bounded next measurement, not intuition.
- A review conclusion is either a concrete defect or risk with its basis, or an explicit statement that the alleged defect was not confirmed.

## Trap examples: recheck current code

- `HIGH_RMS`: in the checked implementation, HIGH_RMS does not physically delete BASE, SCIENCE, or full Parquet rows. It affects the standard `is_rejected` policy, so `exclude_rejected=True` may omit points. A confirmed-candidate export has a narrow HIGH_RMS exception. Recheck the current chain before making any of these statements; do not declare variable loss from a final catalog without tracing storage, reader, and export.
- Compact logs: log and `pipeline_runs.summary_json` may already be reduced by compact helpers. Full `pipeline_run_steps`, `execute.json`, and separate diagnostic computation are different levels. Recheck the current helpers and readers before treating a large `execute.json` as proof that earlier compaction is absent.

These examples teach behavior tracing, not permanent invariants. If current code differs, report the difference and its evidence.

## Safe review practice

- Prefer static inspection and existing reports for a static task.
- Do not access a server, database, product, or private configuration unless the task explicitly authorizes the appropriate read and target.
- Report unrun checks as unrun, preserve unrelated work, and do not imply science or performance acceptance from structural evidence alone.
## Review record

- Separate observed behavior, inferred behavior, and unknown behavior in the final finding.
- State the data, code revision, sample, and reader/export boundary behind each conclusion.
- Name the smallest evidence that would resolve an open risk instead of prescribing an unrelated audit.
- Check identity, provenance, errors, flags, and rejection semantics together when reviewing a product.
- Stop on a material contract mismatch; do not repair it inside a review or infer a safe fallback.- Verify whether a proposed optimization is present in source, selected by configuration, and reached by the active path.
- Treat a changed report shape as a representation change only after checking that required values remain available to consumers.
- Check both accepted and rejected paths when assessing completeness or export counts.
- Use logical identities and provenance when comparing products across runs.
- Do not infer a scientific method change from a renamed field or a faster command alone.
- Review proposed fixes at the narrowest safe scope and leave unrelated implementation to its own task.
- Treat absence of evidence as an explicit limit, not as evidence of absence.
- Keep review output proportional to the question and its evidence.
