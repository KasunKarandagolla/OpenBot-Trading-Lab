# Portable Development Baseline — OpenBot C01–C05 + Collector V4 (2026-12-23)

Purpose: hand ChatGPT an exact, reproducible starting point for external portable
development of the C01–C05 upgrade. Later phases (environment-dependent integration,
phased installation, live qualification) stay on the owner's machine. Nothing here was
deployed, upgraded, or redesigned; the working local installations are untouched.
Real-money execution remains disabled (`production_routable=false`,
`c05_live_enabled=false` enforced by the installer).

## Repository / branch

- Repository: `KasunKarandagolla/OpenBot-Trading-Lab` (public)
- This branch: `dev/portable-c01-c05-baseline-20261223`
- Branch base: `836a926cf824007c2ddf715ad8fd5a94e262eeda`
  (`codex/d82-session02b`, 2026-12-14, "Close D82 Session 02B offline correctness and replay findings")
- All pre-existing branches and the base tree (`researcher/`, `docs/`, `tests/`, `evidence/`) are preserved unchanged.

## Confirmed source versions synced

1. **OpenBot C01–C05 `1.3.2-rc3`** — the exact installed release that ran the
   December 22 live run (`research-20261222T132822Z`, `c04-20261222T134828Z`) on the
   owner's host. Copied file-for-file (94 files + manifest, SHA-256 verified against
   `INSTALLED_MANIFEST.json`, 0 mismatches) into `openbot-c01-c05/payload/`:
   `runtime/` (62 Python modules incl. `research_session.py`, C01–C05 runtime, V3 collector client/bridge),
   `c01/` (contracts, knowledge, computational core, market-context skill),
   `skills/` (5 bound OpenBot skills), `tools/forward_calibration.py`, `requirements.txt`.
   No in-place source changes after the Dec 22 run (only `__pycache__` regenerated).
2. **Tests**: `openbot-c01-c05/payload/tests/` — the latest test package on disk
   (1.3.2-rc2 candidate, 2026-12-20; 37 test modules + public Binance
   `fixtures/basis_replay.json`). No separate rc3-specific test package exists on disk.
3. **Installer**: `openbot-c01-c05/install_release.py` (+ skill templates,
   `settings.example.json`, regenerated `SHA256SUMS.txt`). Only packaging change vs the
   rc2 candidate: `VERSION='1.3.2-rc3'` and checksums regenerated for this tree.
4. **Collector V4 + Local Rust Plugin V1** — `collector-v4/` mirrors
   `KasunKarandagolla/Jackal` branch `collector-v4-local` @
   `95ddcc29f85395ddcfc6ab2628abacaa5d092ff0` (2026-12-23), preserving that repo's
   organization (`src/`, `crates/collector-host|plugin|proto|harness` as `crates/collector-*`,
   `jackal/` Python client, `docs/`, `deploy/` templates, `fixtures/`, `scripts/`, `tests/`,
   `Cargo.toml/Cargo.lock`, qualification evidence JSON). Includes post-Dec-22 fixes:
   pull body-bound/empty-pull fix + capacity minute-block (`4f7bca6`), hosted watchdog
   (`ffba3b0`), known-level capacity fix (`95ddcc2`, source only — hosted services still run `ffba3b0`).
   `docs/FINAL_ACCEPTANCE_V4.md` records the Dec 23 standalone acceptance (GO for C01–C05 integration).

## Material differences from the previous GitHub baseline (836a926)

- The Dec 14 GitHub baseline (495 files) is a different architecture (`researcher/native_*`,
  session1–6c). **None of the C01–C05 payload exists there** — only generic `README.md`/`SKILL.md`
  basenames overlap (8). The local lineage 1.1.0-rc1 → 1.2.0-rc3 → 1.3.0-dev → 1.3.1-dev
  (Windows lock hotfix) → 1.3.2-rc2 → **1.3.2-rc3** (Dec 21) is entirely new content on this branch.
- Collector V4/V3 client, C04 orchestration/handover, C05 engine/store/monitor, visual analyst,
  strategy compilation, and the host regression suite all postdate Dec 14.
- New tests: 37 modules (C03/C04/C05, v11–v132 integration/chaos/evidence/Jackal-closure) vs the
  Dec 14 `tests/` set, which is preserved untouched.

## Excluded (public repo)

Credentials/API keys, real `settings.*.json` (template only), Northflank/plugin tokens,
databases/WAL, run/state directories, diagnostic evidence bundles, `__pycache__`/binaries
(`dist/`, `target/`), and captured live-run fixtures (`tests/fixtures/c05_real/`). Secret-pattern
scan of all staged additions: 0 hits.

## Test results (this host, staged tree)

- C01–C05 portable tests vs rc3 runtime: **Ran 370 — 362 passed, 2 failures, 6 errors.**
  - 6 errors: missing private `fixtures/c05_real/` (excluded above) in `test_c05_*` / `test_v132_c01_to_c05_integration`.
  - 1 failure: rc2 test expects version `1.3.2-rc2`, runtime is `rc3` (expected drift).
  - 1 failure: host-baseline `SHA256SUMS` path expectation (host-specific).
- Collector Python: `jackal/test_collector_client.py` 7/7 OK; `test_collector.py` 5 passed;
  `test_loadtest.py` needs Unix `resource` module (Linux/WSL only).
- Collector Rust (recorded at `95ddcc2`, Dec 23): workspace tests 32 passed / 1 ignored;
  offline consolidated qualification passed; live standalone acceptance GO (see `collector-v4/docs/FINAL_ACCEPTANCE_V4.md`).

## Missing environment-dependent dependencies / capabilities

- Python ≥3.10 (used 3.12) + `requests>=2.32,<3`, `Pillow>=10,<14` (`openbot-c01-c05/payload/requirements.txt`).
- OpenBot host runtime to register/run the generated skills (installer only writes files;
  registration is a separate owner-host step). Installed `skills/*/SKILL.md` contain host-bound
  absolute paths — regenerate them with `install_release.py` on the target host; do not hand-edit.
- Basis specialist: MCP server + API key via env alias (`basis_policy.key_alias`, default `BASIS_API_KEY`)
  and owner vault files — neither is in this repo; live activation stays off until provisioned.
- Private `c05_real` fixtures (above) if those 6 tests must go green externally.
- Rust toolchain + C linker (or Docker/WSL) to build Collector V4/plugin; Northflank tokens
  (`OPENBOT_V4_SHARD0_DATA_TOKEN`, `OPENBOT_V4_SHARD1_DATA_TOKEN`) as user env vars for live sync only.
- Live public acquisition requires `public_network_authorized=true` in owner settings (off in the template).

## Known limitations

- rc3 has no dedicated on-disk test package; rc2 tests pass 362/370 against it (above).
- Installer skill templates come from the rc2 candidate; exact rc3 binding text is preserved in
  `payload/skills/` + `payload/INSTALLED_MANIFEST.json` for verification.
- Collector hosted watchdog is mock-feed proven, not yet live-fired (`restart_count=0`);
  profile segments are segment-level `partial` by design (row-level quality is authoritative).
- No deployment, installation, or live run was performed for this sync.
