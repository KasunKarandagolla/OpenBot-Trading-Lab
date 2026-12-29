# Session 02 offline harness v2

Use the original frozen Session 02 handover ZIP as `--kit`. The harness checks its inventory, reconstructs the original B1 and C1 trees against the accepted dev8 Git object, and verifies their frozen manifests. It applies only the authorized guidance bytes to the frozen common commit and rebuilds derived package checksums. Each staging run creates separate disposable installs with Basis, public acquisition and execution disabled.

```powershell
python -B harness.py --kit <original-zip> stage --repo <repository> --commit <common-commit> --out <new-scratch-directory>
python -B harness.py --kit <original-zip> plan --private <new-owner-only-directory> --blind <new-blind-directory>
python -B -m unittest discover -v
```

Keep `assignments.json` and `fixtures.json` in the private directory. Send blind scores and evidence to the reviewer only through an authorized channel. A fixture entry binds `case_ms`, `episode`, `inapplicable_gates`, nonempty input references, and references to `oracle`, `tool_surface` and `initial_state`. Each reference carries a relative `path` and `sha256`. Inputs also carry `observed_ms` and `available_ms`. Oracle, tool and state artifacts carry the case and case clock, and the tool and state records require explicit false safety flags. A verified oracle identifies its reviewer.

Each score references a hashed evidence JSON with the opaque assignment ID and case clock. The Recovery controls also require `deterministic_control` set to `PASS`. The output excludes any arm with a failed or unverified applicable gate and aggregates repetitions within an episode. The `--synthetic` flag permits generated case clocks and labels the entire result synthetic.

Real fixture availability, held-out sealing, target-model delivery and behavioral scoring require independent acceptance and separate authorization. The documented Discovery and Timing clocks remain in force for real evaluation. Later evidence needs a separately approved case definition.

### Real fixture validation

Use `validate-fixtures --private <sealed-root> --clocks-path <clock-manifest> --clocks-sha256 <reviewer-pin>` before any real scoring. The `jackal-session02-clock-attestation-v1` manifest pins all case records, including their split, episode, complete fixture inventory, case clock and per-stage clocks. The independent reviewer obtains the digest outside the case archive. Each clock has a referenced provenance record which resolves to its original acquisition or receipt artifact and clock field. A qualified reconstruction records its limitations. A revised original Discovery or Timing anchor also needs an independently reviewed revision artifact. Preserve the two C05 dispatches for the Ordering control.

Real scoring separately requires a pinned `jackal-session02-gate-attestation-v1` manifest and resolved private gate proofs bound to each blinded assignment and review evidence hash. Keep that manifest, held-out observations, and oracles in a separate private root. Use `--synthetic` explicitly for mechanics tests. An internal checksum authenticates a file relative to its pin. Historical provenance and the independence of the reviewer are review prerequisites.
