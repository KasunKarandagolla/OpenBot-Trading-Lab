# Stage and roll back Session 01

GitHub tag `d82-session01-8.8.0-review` pins the source release on
`codex/d82-market-researcher`. Resolve and record the exact tag commit from
GitHub before any later authorized staging.

```bash
git fetch origin refs/tags/d82-session01-8.8.0-review:refs/tags/d82-session01-8.8.0-review
git rev-parse 'd82-session01-8.8.0-review^{commit}'
git show 'd82-session01-8.8.0-review:integration/openbot-market-research/SKILL.md' | sha256sum
```

Use a separate inactive checkout at the exact commit. Run
`python3 -m researcher config validate` and
`python3 -m researcher.openbot_runner --help` there. Preserve the effective
8.7.0 revision 24, approved base checkout, its configuration, retained reports
and all job directories. Root-level exclusivity applies within a checkout.
Let an active job reach terminal state before switching roots. Keep prior
job continuations attached to their original checkout.

On separate deployment authorization, prepare the repository
`integration/openbot-market-research/SKILL.md` by substituting the absolute
verified WSL checkout path for both `@@RESEARCH_ROOT@@` placeholders.
Preserve UTF-8 LF and verify the host's installed file against the prepared
SHA-256. The skill content version is 8.8.0. OpenBot assigns the new host
revision. Read back the effective revision, configured model, checkout and
hash before invoking the existing workflow. The new instructions describe
direct numeric ref/field tokens, question-based inspection and inconclusive
dispositions. The v1 request, reply and report schema labels, configuration
format and trade-authorization flag are retained. Existing draft syntax
remains accepted with its original checks. Existing artifact verification
keeps the outcome and revision within the bounded Markdown header.

For rollback, leave jobs and artifacts in both roots. After the staged job
is terminal, restore the verified baseline checkout
`f9d72f46fe210ce96be97f43a513212fa3fce80a` and effective skill 8.7.0 revision 24,
using the original retained deployment record for the root and content hash.
Verify exact HEAD, clean tracked files, effective root, configured model,
skill identity and configuration validation. Activation and a new live
acceptance require separate owner authorization. This release made no
production configuration or skill installation changes.
