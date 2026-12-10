# Session 01 — implementation and verification status

Status: **partial; not operationally accepted**. The ordinary file path has an incremental runtime, ownership, persistence and publication foundation. I0/I1 and gates G01–G03/G12–G13 are not signed off. No live market research, model invocation, trading or paid operation was performed.

## Baseline and scope

The exact reviewed commit `5439edcd02788c4a1c3e51657cbf8b3b69e551a7` was recovered from the shared local repository. Its parent is `f9a2706fd6933bc6faaea73b77aeec2f37d6e250`, the accessible research branch tip. It was pushed first as the initial `codex/d82-market-researcher` head and is the rollback point. The original checkout was clean. The implementation worktree contains the exact `docs/consultation` tree from `ec57737390cd9f551ea9cc66be7bec6a2a8cc03f`; no documentation-branch source history was merged.

## Installed host observations (read-only)

On this computer, the Market Researcher agent reports provider `opencode` and configured model `opencode/mimo-v2.6-flash-free`. Its enabled local `openbot-market-research` skill is revision 17; its bundle SHA-256 is `cad610fea5a4bda403d28e3a074fba1dc2dd4773e56f70d77f409de8085baf50`. The workspace `market-research-review/SKILL.md` SHA-256 is `e9e9ff6497f315585378a2ec9805eb0bc2784b8cbc91876d1010140a41467d4`. These are configuration observations, not independent model-execution proof.

The installed skill points to the Researcher agent's WSL checkout, which is clean at `f9a2706fd6933bc6faaea73b77aeec2f37d6e250`, not this implementation branch. The skill's start command has no request ID and its stage instructions treat UTC as authoritative. Thus neither the installed checkout nor the installed skill is qualified to use this branch's new protections. Neither was modified or deployed; a deployment and skill change require their own review.

## Implemented foundation

- The file CLI captures a monotonic origin near module startup and runs its configuration and Git preflight in a separately bounded launcher; Git calls are bounded by the remaining allowance. It rejects a configured maximum over 3,600 seconds, and passes remaining time into file AI and acquisition work. The fixed file reasoning and processing cutoffs no longer reject an otherwise timely file run. UTC remains separate for market observations.
- File and native starts share a startup lock and reject an active reservation from the other runner; a durable reservation precedes spawn. The file supervisor verifies its process creation token, starts a worker which registers its own identity, kills the worker process group at the deadline, and arranges for the worker to die if its supervisor dies. Missing startup records are interrupted under the startup and state locks. Unknown process identity fails closed. A changed boot interrupts the run. A supplied `--request-id` identifies retries even after interruption; an unkeyed new run after a terminal job is rejected rather than guessed.
- The scan uses an advisory writer guard while acquisition runs, with short SQLite transactions for attempt registration and the final atomic batch. Inventory and broad observations are atomically checkpointed; accepted file-review evidence remains in its existing durable files.
- Supervised file runs create a local publication receipt and hash-bound completion marker. Status checks the report hash and explicitly says `delivery_status: NOT_VERIFIED`. A failed or damaged publication is not reported as verified delivery. This receipt proves local file accessibility only, not owner receipt.

## Verification

All commands below ran offline in the isolated worktree using WSL Ubuntu and Python 3. Simulated evidence and bounded child processes were used; no 60-minute wait or live provider request was made.

- `python3 -m unittest discover -s tests -p test_d82_runtime_foundation.py` — 17 passed: includes bounded launcher, cross-runner exclusion, startup allowance, duplicate keyed retry, missing records, PID creation token, boot change, blocked worker and supervisor death, lock timeout, SQLite writer exclusion, checkpoint preservation and publication failure.
- `python3 -m unittest discover -s tests -p test_ai_core.py` — 25 passed, including the file allowance past 20 minutes.
- `python3 -m unittest discover -s tests -p test_file_transport.py` — 34 passed, including the existing monotonic/UTC timing corrections.
- `PYTHONPATH=tests python3 -m unittest test_session5.OperationalDurability` — 14 passed; after the new checkpoint test was added, `PYTHONPATH=tests python3 -m unittest test_session5.OperationalDurability.test_shared_remaining_runtime_and_intermediate_observation_checkpoints` passed separately. The crash-in-final-commit and atomic outer transaction tests also passed separately.
- `python3 -m unittest discover -s tests -p test_openbot_runner.py` — 17 passed; `test_runner_startup_recovery.py` — 6 passed; `test_live_specialist_activation.py` — 18 passed; `test_retry_policy.py` — 3 passed. These are offline fixtures, not proof of a live deployment.
- The Windows-created worktree cannot be used by Git in WSL. A separate WSL-created detached checkout at `work/d82-session-01-wsl` was verified clean at `b898cd5`; an explicitly dirty offline sentinel made the real `file-start` CLI reject with `RUNNER_DIRTY_CHECKOUT` before spawning a worker. The sentinel was removed; the checkout remains for inspection.
- `git merge-base --is-ancestor f9a2706fd6933bc6faaea73b77aeec2f37d6e250 5439edcd02788c4a1c3e51657cbf8b3b69e551a7` succeeded. The staged consultation directory's Git tree matches the pinned documentation tree.

## Remaining gaps and gate coverage

- **G01 partial:** the source and rollback are pinned, but the observed installed checkout is the older `f9a2706` and the enabled skill is revision 17; they do not match this branch. Configured model and installed skill are observed, but runtime identity, provider rights, effective transport and resource terms remain unqualified.
- **G02 open:** this session authorized implementation and offline tests, not live research, paid operations or trading; full operational policy qualification has not been demonstrated.
- **G03 partial:** the file launcher and worker have separately tested parent cancellation boundaries, but interpreter startup precedes the recorded origin; the configured limit below 3,600 seconds cannot be known while configuration itself is blocked, and kernel-level I/O or reaping failures remain unproven. No measured finalization reserve, owner-delivery deadline, host-failure guarantee or representative end-to-end operational timing has been established. Transport and filesystem blocking cannot be claimed universally bounded from these fixtures.
- **G12 partial:** keyed file invocations have durable retry protection and process-identity checks. Unkeyed callers must supply a new stable request ID to start after a terminal job; the caller's owner-turn identity is not independently attested. File and native launch reservations now exclude each other under a common lock, but retain separate state records. The direct CLI retains a separate ownership mechanism; legacy and direct execution have not received equivalent supervision. Hard-kill behavior for independently detached descendants and abrupt host failure remains unverified.
- **G13 partial:** immutable local report, receipt and checkpoint checks are present; a verified owner-access/delivery receipt and full final freshness reconciliation are not implemented. A local `COMPLETED` research state is not evidence of successful owner delivery.

Compatibility deviation: an unkeyed file-start after a terminal job is rejected; callers need a stable request ID from the first invocation. The installed skill was inspected and remains unchanged; it is not compatible with the new stable-request-ID behavior. Other items above are incomplete implementation or verification, not proposed architectural changes. Do not treat this branch as ready for live use or begin I2 on the basis of these tests. Independent review is required.
