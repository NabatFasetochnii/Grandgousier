---
name: grandgousier-performance
description: Use for bounded Grandgousier analysis of runtime, memory, I/O, network cost, and scale while preserving science and identity.
---

## Order of analysis

1. Start with existing reports and timers. Separate compute, database or network wait, input reads, output writes, and orchestration overhead.
2. Keep wall time and CPU time distinct; do not explain an anomalous duration with one unmeasured assumption.
3. Check whether suitable products already exist and whether the recipe performs mandatory work that is not needed for the requested result.
4. Look for repeated reads or calculations, N+1 access, quadratic operations, full `.all()` on large selections, series-wide lists, image copies, and repeated JSON serialization.
5. Avoid reducing SQL statement count by loading an entire series or archive into memory.
6. Reuse a field-scoped catalog where compatible; process geometry, detections, and measurements in bounded batches.
7. Preserve the semantics of shared series calibration while changing execution shape.
8. For each measurement, record available input scale, method, wall time, CPU time, peak RSS, I/O, and result. If evidence is missing, state a hypothesis and the next bounded measurement instead of inventing metrics.
9. Test scale by increasing frame count with a comparable source count. A microbenchmark does not promise an archive-wide speedup.
10. Treat a full correlation matrix as a tradeoff: removing a Python loop can create a new memory peak.
11. For network catalogs, distinguish logical retrievals, physical query chunks, and provider attempts.
12. Inspect query geometry, weak-neighbor completeness, retries, and provider limits rather than trusting a successful transport stub.
13. Before a repeat, identify reuse, resume, and force modes. A forced recompute with a new product identity is a new calculation, not an idempotency check.
14. Use registered data selection and the existing environment; do not replace them with manual file lists for convenience.
15. Check that optimization preserves observation and object identities, measured centers, fluxes, errors, flags, provenance, and required corrections.
16. Evaluate any change in scientific method, aperture, reference selection, or calibration separately from execution performance.

## Execution boundary

- A performance skill does not authorize a server, database, network, or processing run by itself.
- For a static task, finish with a useful code/report analysis and state that real measurements were not performed.
- Run only the bounded measurement explicitly authorized by the task; do not start a full archive process to make a performance claim.
- Reuse and resume are preferable to force recomputation when they answer the question without changing identity or science.
- Report observed metrics, scope, and uncertainty separately from the optimization proposal.
## Bounded measurement rules

- Keep the workload definition and scale variable fixed while comparing alternatives.
- A million-row speedup proposal must reject full materialization and demand a bounded measurement.
- Compare cold and reusable-product paths only when the task asks for both; do not mix them silently.
- Report throughput with its denominator and distinguish setup cost from steady-state cost.
- Treat peak memory as a measured constraint, not a side effect to infer from elapsed time.
- Bound batch size, retry count, and diagnostic output so the measurement cannot become an archive run.
- If a faster path changes selection, calibration, identity, or deletion semantics, classify it as a science or product change first.
- Prefer one purposeful measurement that can change the decision over repeated uninformative runs.- Measure the same scientific result, not only the same command, when comparing execution paths.
- Include startup, product discovery, and teardown when they are part of the user-visible workflow.
- Check whether a cache is valid for the method and provenance before counting a cache hit as reuse.
- Avoid unbounded diagnostic serialization while collecting performance evidence.
- Separate provider throttling and retries from local computation in the report.
- Keep batch boundaries compatible with transaction, calibration, and export semantics.
- Use units and comparable denominators when reporting elapsed time, throughput, or memory.
- Do not trade away weak-neighbor completeness or provenance to make a benchmark smaller.
- Keep a performance result separate from a release or production-readiness claim.
