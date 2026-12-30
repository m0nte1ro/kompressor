# Kompressor — repository instructions for AI agents

These instructions apply throughout the repository. Follow any more specific
instructions in nested directories as well.

## Feature development and pull requests

- Start from the current `main` branch. Implement every new feature on a
  dedicated branch and open a pull request targeting `main`. Do not push new
  features directly to `main`.
- Include appropriate regression tests and update the relevant project
  documentation (README, guides, API or deployment documentation) as part of
  the same PR.
- Write a detailed PR description, in English, covering:
  - **What:** functionality added or changed, implementation details and scope.
  - **Why:** the problem being solved and motivation for the approach.
  - **Who:** who requested the change and who implemented it (accurately identify
    AI-assisted work).
  - **When:** implementation date and, if relevant, subsequent verification dates.
  - **Validation:** tests performed, results, limitations, and any deployment or
    compatibility implications.
- Monitor the PR's GitHub Actions checks (including Tests and Docker deployment
  when applicable) on the latest head commit. Investigate failures, fix them
  within scope, and rerun checks before merging.
- **When every applicable check passes and the PR is mergeable, merge your own
  PR and verify that it is merged and closed.** The repository owner has
  authorized this workflow. No separate approval is needed for this routine
  merge, unless the owner explicitly requests otherwise or repository
  protections require it.
- Do not merge when checks are pending, failing, cancelled, or unavailable, or
  when merge conflicts or required approvals remain unresolved. Never bypass
  branch protections, weaken tests to hide a failure, or report a check as
  passing without evidence.
- A documentation-only or repository-instructions change may be committed
  directly and skip waiting for CI only if the owner explicitly authorizes that
  exception. The exception does not apply to new features.

## Safety and scope

- Preserve existing user data and established safety checks. For media
  operations, maintain the project's lossless validation and source replacement
  safeguards. Document intentional changes to validation or metadata policy.
- Keep changes focused on the request. If the owner asks for research only,
  do not implement, commit, or open a PR.
- A successful merge does not authorize deployment or changes to the owner's
  server or media library. Report the merge commit and test outcomes, including
  any remaining limitations.

Repository owner: Ricardo Monteiro (@m0nte1ro).
Recorded by ChatGPT at the owner's request on 2026-12-30.
