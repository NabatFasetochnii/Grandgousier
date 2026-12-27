---
name: grandgousier-implement
description: Use for implementing a scoped Grandgousier correction or feature without expanding its scientific or operational scope.
---

## Workflow

1. Extract the required result and acceptance criteria from the task or active plan.
2. State the single plan item being executed before changing files.
3. Locate current entry points, existing implementations, data contracts, and relevant checks.
4. Do not create a new mechanism until the existing one has been inspected and shown insufficient.
5. Select the smallest sufficient diff; preserve unrelated tracked and untracked work.
6. Preserve public behavior outside the requested scope and avoid reset, clean, stash, checkout, or unrelated cleanup.
7. Classify whether the change affects scientific method, stored data, memory, I/O, network calls, or product format.
8. Choose validation for those effects rather than running a universal checklist.
9. Reuse registered observations, series, paths, products, and the working environment.
10. Reuse a ready product only after method, format, and provenance checks; SExtractor is not automatically COM or aperture photometry.
11. Never silently disable a scientific stage. A method or product change needs an explicit scoped task and appropriate validation.
12. Implement only through the concrete requested result; keep adjacent findings as separate proposals.
13. Compare the final diff with the task, including files touched and behavior intentionally left unchanged.
14. Report exact checks, restrictions, and remaining work. Never label an unrun check as PASS.

### Current-main/upstream verification

- For a task targeting current main or another upstream, first verify the actual working directory, HEAD, file status, and ancestry to the selected upstream. A branch name, chat memory, or the presence of a new skill file does not prove checkout identity. Use an older base for historical reproduction only when the task explicitly states that scope.

## Ordinary Markdown-only work

- Read the applicable instructions and the target text, then make the smallest textual edit.
- Check links, Markdown structure, frontmatter or discovery rules when those are affected.
- Use `git diff --check` on the allowed change and inspect the final path set.
- Do not run packaging, release builds, PostgreSQL, database migrations, network smoke tests, or pipeline processing.
- Do not create a new virtual environment or reinstall dependencies for ordinary Markdown.
- Do not turn a documentation edit into a server, database, cleanup, product, or science-data operation.
- A documentation result is complete when its stated text and static checks are complete; unrelated runtime checks are not implied.

## Scientific and operational boundaries

- Keep science semantics separate from execution optimizations such as batching, caching, or compact reporting.
- Treat physical deletion, non-materialization, flags, rejection, and export filtering as different outcomes.
- Preserve identities, provenance, values, uncertainty, and required corrections unless the task explicitly changes their contract.
- If a new need would alter method, selection, calibration, or product composition, stop at the scoped boundary and request the proper task.
## Completion record

- Name the acceptance criterion that was satisfied and the criterion that was intentionally not addressed.
- List every changed path and identify preserved unrelated work.
- Give exact command results and exit codes for the checks that actually ran.
- Mark unavailable, deferred, or unrun checks explicitly; do not convert them into PASS.
- If the task exposes a material mismatch, stop rather than masking it with a workaround.
- Keep publication, commit, deployment, and release separate from implementation unless requested.
- For data or product changes, identify the durable source and every derived consumer before editing.
- For orchestration changes, preserve resume, idempotency, and completed-stage behavior.
- For a performance change, use a bounded before/after measurement rather than a presumed improvement.
- For a format change, check readers, exporters, provenance, and compatibility together.
- Review the result for accidental scope growth before handing it back.
- Keep user-facing status precise when a dependency or runtime environment is unavailable.
- Do not claim a scientific or performance result from a text-only check.
