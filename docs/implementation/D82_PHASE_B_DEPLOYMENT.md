# Stage, qualify or roll back D82 Phase B

Use this procedure only after the owner separately authorizes deployment. The live checkout, installed skill, model and configuration were preserved. Stage the implementation commit `9ee95c20535166c44d588bce192371c18983cab0` from the published operational branch. Allow an existing job to finish or obtain explicit authority to stop it before switching roots. Checkout-local process exclusion does not cover two checkouts.

## Prepare the checkout and skill

```bash
set -eu
release=9ee95c20535166c44d588bce192371c18983cab0
root=/mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-phase-b-wsl
test ! -e "$root"
git clone --no-checkout --single-branch --branch codex/d82-market-researcher https://github.com/KasunKarandagolla/OpenBot-Trading-Lab.git "$root"
cd "$root"
git checkout --detach "$release"
test "$(git rev-parse HEAD)" = "$release"
test -z "$(git status --porcelain)"
python3 -B -m researcher config validate
python3 -B -m researcher.openbot_runner --help
git show "$release:integration/openbot-market-research/SKILL.md" | sha256sum
```

Verify and stage the attached `D82_RESEARCHER_SKILL_8.2.0.zip`. The archive contains one `SKILL.md` prepared for the path above. Use OpenBot's existing skill revision interface to update the Researcher after approval. Verify that the effective skill points to this checkout, has version 8.2.0, and matches the prepared hash. OpenBot assigns the host revision at installation.

| Artifact | SHA-256 |
| --- | --- |
| Repository template | `32ea2b7f0664976370cd1698ceba9f9763e70d148097cbe23c20285923f150aa` |
| Prepared `SKILL.md` bytes | `e2b2cfda43669a02ba4e767bd53c60628545aa19d4ff72bc0a743d3c586136a7` |
| Prepared skill ZIP | `930854ac17deb2129db6b88dcef0daa887974263138993e024510b8df983bac6` |

To reproduce the prepared file, use the repository template at the exact implementation revision. Replace both `@@RESEARCH_ROOT@@` placeholders with the exact `root` above and preserve UTF-8 LF bytes. Verify the result against the prepared hash. Preserve the current Researcher skill revision 18, current OpenBot configuration, and the original checkout, job directories and ledgers for rollback. Leave Basis disabled unless the owner approves an exact allowance and the applicable free operation and source certificates still qualify. The existing [source qualification runbook](session05/LIVE_QUALIFICATION.md#source-qualification-and-workload) details the controls. Any staged file that grants source use must have current validated permissions and provenance. Avoid carrying over stale context or treating previous allowance as future authorization.

## One subsequent comprehensive qualification

1. Obtain the owner's approval of the installation and one live research invocation. Confirm the exact actual model and high-level effort selected by the owner and consultant, free entitlement and capacity for this workload, and no unexpected model fallback. DeepSeek Free exhausted its allowance during the previous replay. Exact live availability remains unverified. Confirm authorized source access and confirmed-free context operations before enabling them. Verify research-only workspace, network and attachment permissions.
2. In the Researcher's main conversation, the owner supplies `Run the complete market research now` and a fresh 32-character lowercase hexadecimal token. Record the owner stopwatch start and UTC. Use the verified configured provider and model in these commands. The token binds retries to one reserved job.

```text
wsl.exe --cd '/mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-phase-b-wsl' -- python3 -m researcher.openbot_runner file-start --request-id OWNER_TOKEN --configured-provider PROVIDER --configured-model MODEL
wsl.exe --cd '/mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-phase-b-wsl' -- python3 -m researcher.openbot_runner file-status --job-id JOB_ID
```

3. Monitor the same job ID. Verify the initial overview, comparison and request were read at readiness. Record provider identity, tool activity, TODO changes, source use, actual assessment scope, research timing and reconciliations. Use the displayed `file-submit` command with an atomic UTF-8 substantive draft containing the exact active request ID. Review the resulting partial, empty or substantive findings honestly. A timely draft may survive an external interruption.
4. Verify the local status, exact Markdown hash and actual attachment. Record the owner's opening/receipt of the matching report and stopwatch reading within 60 minutes of invocation. Automated verification requires a trusted owner-scoped byte/time observation through the existing readback interface. Preserve this distinction in acceptance. Do not automatically start another qualification.

## Rollback

Keep both checkouts and both versions' artifacts. Once active work in the new root is terminal, restore the previous effective config and skill revision 18 in OpenBot. Check that the restored skill points to `/mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-wsl` and verifies as skill 8.1.0, prepared `SKILL.md` SHA-256 `189428ff44244c8a379b2d4f898550d07da62a0fd41dc7e892d2e90ea7632120`. Run locally:

```bash
old=/mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-wsl
cd "$old"
test "$(git rev-parse HEAD)" = f07e188fad8942b4147741f557a267f0e10bf9d0
test -z "$(git status --porcelain --untracked-files=no)"
python3 -B -m researcher config validate
```

The rollback restores the previous installation. A later live job requires fresh authorization. Preserve all files from both installations.
