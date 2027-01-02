# Placement — typed cache restore and 30s liveness handshake

Prior problem: recurring cache failures cost hours instead of minutes because
rehydration was implicit, auth/visibility errors looked like empty state, and
stalled runner steps were watched rather than cancelled. Both scripts are
general x-lean surface capabilities, so their canonical home is here; the gln
decomposition repo calls them by pointer, not by copy.

| script | duty | prior failure class | isotope (from canon `docs/ocd/isotopes/README.md`) |
| --- | --- | --- | --- |
| `cache-restore.py` | typed, fail-closed artifact restore: `CACHE_RESTORE:empty` only after verified HTTP 200 + token; `FAIL_FAST CACHE_AUTH_MISSING / CACHE_API_FAILED / CACHE_DOWNLOAD_FAILED / CACHE_UNZIP_FAILED` | partial-cache rehydration hang, 19 GB disk save, auth-as-empty, `gh api -i` header parse | `iso-run-verify-v1:d75a681f31e049bb`, `iso-build-artifact-v1:2d0e362fc3f91d2f` |
| `handshake30.py` | pinned `HANDSHAKE:42i-cache-ready:v4.36.0:fc4f59e5` within 30 s, including compiling an empty `import Mathlib` statement; `FAIL_FAST NO_HANDSHAKE_30S` | toolchain/version drift, missing binary, watching logs instead of monitoring | `iso-run-verify-v1:d75a681f31e049bb`, `iso-inspect-file-v1:3db75a06597c3512` |

Task-specific scripts stay in `james-gibson/lean-42i-lab` (`scripts/`):
`replan-run.py`, `plan-challenge.py`, `plan-to-xlean.py`, `sorry-queue.py`,
`cache-invariant.py`, `spot-recurrence.py`, `empty-surfaces.py`,
`make-publish-receipts.py`, `publish-dryrun.py`. They implement the gln
decomposition and are tracked by statement/scope requirements
(`ChallengeParts/BOB-REQUIREMENTS.md`) and `prep42i-langlands-grh-20261231`
rather than copied into the package.
