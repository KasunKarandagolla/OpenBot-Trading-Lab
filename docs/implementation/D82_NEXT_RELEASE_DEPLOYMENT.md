# D82 next release deployment and rollback

Historical release procedure for runtime `0ccc9a9`. Use
[D82 final readiness](D82_FINAL_READINESS.md) for the successor release.

For a later deployment after independent acceptance and explicit owner
authorization. This document does not authorize a live research run.

## Stage the accepted runtime alongside the prior installation

On the Researcher host in WSL, use the exact accepted runtime SHA. Keep the
existing checkout, core settings, source evidence and OpenBot skill revision
19 (version 8.2.0) available for rollback. Export the prior effective skill
before changing it, and verify its SHA-256
`e2b2cfda43669a02ba4e767bd53c60628545aa19d4ff72bc0a743d3c586136a7`.
The current checkout is read-only throughout release staging.

```bash
set -eu
release=0ccc9a916b28cb5ed1d237aa910c5efb7e714d71
old=/mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-phase-b-wsl
root=/mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-reliability-wsl
test "$(git -C "$old" rev-parse HEAD)" = 9ee95c20535166c44d588bce192371c18983cab0
test ! -e "$root"
git clone --no-checkout --single-branch --branch codex/d82-market-researcher https://github.com/KasunKarandagolla/OpenBot-Trading-Lab.git "$root"
cd "$root"
git checkout --detach "$release"
test "$(git rev-parse HEAD)" = "$release"
test -z "$(git status --porcelain)"
python3 -B -m researcher config validate
python3 -B -m researcher.openbot_runner --help
```

Check both checkout roots for active file/native jobs before switching the
effective skill. Only one checkout may run research at a time. The following
read-only guard uses the existing pointer checks and refuses a conflict.

```bash
for checkout in "$old" "$root"; do
  (cd "$checkout" && python3 -B - <<'PY'
from researcher.openbot_runner import BASE, _reject_other_active
for current in ("active.json", "file-active.json"):
    _reject_other_active(BASE / current)
print("No active job in this checkout")
PY
  )
done
```

## Verify and install the prepared Researcher skill

Verify the attached archive before importing its single `SKILL.md` through
OpenBot's skill revision interface. Select the existing Researcher skill.
Verify the effective skill bytes after import. The host chooses the new
revision. Keep the same Researcher model and high-level settings selected by
the owner. An accepted deployment includes a readback of the actual configured
provider/model, research workspace permissions and delivery access.

| Artifact | SHA-256 |
| --- | --- |
| Repository template | 2e347ac432cc560d7e34559fa76802e2a7bf552581695e01e3773289a0e5dff7 |
| Prepared SKILL.md | b6c8ad6cfeb84dc166908eaf079edb639a2af746ef471c0ddfab926fce195192 |
| Prepared archive | b5c81a023375310f4d19db879f0d630c95b994ffa7a5f63b99605875853d6746 |

```bash
git show "$release:integration/openbot-market-research/SKILL.md" |
  sha256sum
archive=/absolute/path/to/D82_RESEARCHER_SKILL_8.3.0.zip
printf '%s  %s\n' b5c81a023375310f4d19db879f0d630c95b994ffa7a5f63b99605875853d6746 "$archive" | sha256sum -c -
python3 -m zipfile -e "$archive" "$root/work/staged-researcher-skill-8.3.0"
printf '%s  %s\n' b6c8ad6cfeb84dc166908eaf079edb639a2af746ef471c0ddfab926fce195192 "$root/work/staged-researcher-skill-8.3.0/SKILL.md" | sha256sum -c -
```

To regenerate the file, replace both `@@RESEARCH_ROOT@@` values in the exact
Git template with `$root`, keeping UTF-8 with LF line endings. After the
OpenBot revision, verify that its effective version is 8.3.0 and the only
runtime root is the one above. Compare the exported effective bytes with
the prepared SHA.

## Approved free sources and source evidence

If the owner authorizes Basis, set the physical attempt allowance for the
approved keyless workload against current documented limits and known shared
use. The optional file survives ordinary launches. The environment can
override it. Use one source of the authorization to avoid ambiguity.

```bash
cd "$root"
mkdir -p work
# Set this variable to the exact owner-approved integer first.
: "${APPROVED_BASIS_HTTP_ATTEMPTS:?owner-approved anonymous Basis HTTP allowance required}"
unset OPENBOT_D82_BASIS_HTTP_LIMIT
(umask 077; printf '%s\n' "$APPROVED_BASIS_HTTP_ATTEMPTS" > work/d82-basis-http-limit)
python3 -B - <<'PY'
from researcher.settings import ordinary_basis_limit
print("Authorized physical Basis attempts", ordinary_basis_limit())
PY
```

Copy only supervisor-approved source manifests and the exact named proof
files, if any, at the same paths relative to the new root. The release
verification found no active operator file to pre-install. Verify that a
staged manifest loads and print its scopes, dates and pack bindings. Compare
the dates with the proposed run, and require the existing observed schema
check at use.

```bash
cd "$root"
python3 -B - <<'PY'
from pathlib import Path
from researcher.query_planner import ResearchSources
path = Path('work/d82-source-qualifications.json')
if path.is_file():
    for cert in ResearchSources.from_file(path).certificates:
        print(cert['source_id'], cert['timeframes'], cert['packs'],
              cert.get('qualified_columns'), len(cert['exact_contracts']),
              cert['valid_from'], cert['valid_until'], cert.get('pack_contract_hashes'))
else:
    print("No operator certificate. Qualified official Binance complement applies.")
PY
```

Confirm the existing Parallel connection reaches the Researcher in OpenBot
Marketplace Apps. Use the keyless HTTP URL `https://mcp.parallel.ai/mcp` with
no account sign-in or authentication headers. Do not test connectivity
during release staging. Confirm authorization for the actual model and hosted
features separately from the documented provider-free routes.

## Separately authorized qualification

Use one fresh owner token and one job. Start only after authorization for
the actual model, source use and live qualification. Do not reuse a prior
token. In the main Researcher conversation, record owner invocation time and
supply the approved request and token. Use the prepared skill's `file-start`
command with the actual provider/model and monitor the same `file-status`.
Verify the complete comparison, the report revision and Markdown SHA-256,
and when the owner actually opens the attachment. The full 60-minute
deadline includes owner access.

## Restore the previous installation

Wait for the new checkout to be terminal. In OpenBot restore the saved exact
skill 8.2.0 revision 19 and previous Researcher configuration. Verify the
effective prepared hash above and the old checkout root in both commands.
The new checkout and its records remain available for supervisor review.

```bash
cd "$old"
test "$(git rev-parse HEAD)" = 9ee95c20535166c44d588bce192371c18983cab0
test -z "$(git status --porcelain --untracked-files=no)"
python3 -B -m researcher config validate
python3 -B -m researcher.openbot_runner --help
```

A later owner invocation has its own authorization and token. The procedure
does not replay, cancel or modify either checkout's historical records.