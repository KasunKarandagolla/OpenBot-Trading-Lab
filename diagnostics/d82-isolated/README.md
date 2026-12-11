# D82 isolated research-stage qualification

This branch contains diagnostics for the approved runtime `f07e188fad8942b4147741f557a267f0e10bf9d0` and documents the original 11 December 2026 failure. Begin with [the diagnosis](01_EXECUTIVE_DIAGNOSTIC.md), then see [the verification](04_REPLAY_DESIGN_AND_VERIFICATION.md) and [the acceptance matrix](09_ACCEPTANCE_MATRIX.md).

The actual model qualification is `NOT_EXECUTED`. The OpenBot model setup and portable invocation are in [model qualification](05_AI_RESEARCH_QUALIFICATION.md). A site-local handoff and credentials-free replay artifacts are in the separately delivered OpenBot evidence package. Full market artifacts stay in the local bulk evidence directory with hashes.

The only added files are in this directory. They include the nine numbered deliverables, the eligible contract list, a sanitized verification summary and three isolated tools. Run `verify.py` to drive the replay with scripted replies. Run `replay.py` to operate a new historical file exchange. Run `audit.py` to reconcile the original operational records and archive with the actual host log and session database. The scripts use preserved files and require no market access.
