# Session 01 — baseline established; implementation incomplete

Status: I0 partially established; I1 not implemented. This is not an acceptance submission. No live market research, model invocation, trading, or paid operation was performed.

## Baseline and provenance

The exact reviewed source commit `5439edcd02788c4a1c3e51657cbf8b3b69e551a7` was found in the local shared repository. Its parent is `f9a2706fd6933bc6faaea73b77aeec2f37d6e250`, the accessible research branch tip. The recovered commit was pushed as the initial `codex/d82-market-researcher` head, preserving it as the rollback point. The original checkout had no uncommitted changes. An isolated worktree was created, and `docs/consultation/` was copied from pinned documentation commit `ec57737390cd9f551ea9cc66be7bec6a2a8cc03f` without merging its source history.

## Findings and unfinished work

No runtime source changes were made. The ordinary file runner starts its existing timer after Git/config preflight, has incomplete missing-worker handling, and lacks an independent worker cancellation boundary. Its PID check can accept an absent process-start token. The direct scan CLI is another path requiring consideration. The existing scan holds a SQLite write transaction over long-running work. Existing completion checkpoints do not by themselves establish the requested invocation-to-owner-delivery guarantee. These are open findings, not verified fixes. A change that treats an unverified PID as dead without also preventing an orphan from continuing could admit duplicate research.

The coherent deadline, durable ownership and cancellation, short durable checkpoints, authoritative publication and delivery receipt remain to be implemented and verified. No deviation from the blueprint is proposed; the requested work is unfinished. Model/transport qualification, installed deployment identity, resource terms and operational delivery remain unverified.

## Offline checks

Run from the isolated worktree in WSL Ubuntu with Python 3:

- `python3 -m unittest discover -s tests -p test_runner_startup_recovery.py` — passed: 6 tests. These exercise the native runner, not proof of ordinary file/direct-path protection.
- `python3 -m unittest discover -s tests -p test_file_transport.py` — passed: 34 tests, including existing file-exchange timing behavior. This is regression evidence for the baseline, not verification of I1.
- `git merge-base --is-ancestor f9a2706fd6933bc6faaea73b77aeec2f37d6e250 5439edcd02788c4a1c3e51657cbf8b3b69e551a7` — succeeded.

## Gate coverage

G01 is partial: source and rollback established; deployed configuration, effective skills, transport and model remain unqualified. G02: separate authorization for this implementation was provided; no runtime access was authorized by this work, and full policy verification remains open. G03 and G12 remain open: the required runtime and ordinary-path ownership protections were not implemented. G13 remains open: publication and delivery foundation and later freshness reconciliation are not established. No operational or empirical acceptance is claimed.
