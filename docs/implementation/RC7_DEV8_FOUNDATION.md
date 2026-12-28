# Jackal RC7 dev8 final foundation correction

Baseline 1.4.0-rc7-dev7 at dfd9259d3d7ce542dd8189a25a7ae06bae55abf5.

- FND-01 uses the existing Collector window facts to qualify C03 and C04 ladder analyses and shared breadth, delta-displacement, and POC measurements. Breadth exposes exclusions and measured coverage. Delta uses matching window prices and identifies estimated quote-side delta. POC compares qualified endpoints and identifies gaps or overlaps. Partial observations remain accessible through the underlying card tools.
- FND-02 revalidates host-issued evidence when a receipt is constructed, before confirmation or promotion is stored, and at downstream entry and fill eligibility. Discrete observations and witnesses retain their identity. A continuous quote must retain the cited value and source within the issued validity window. Existing expiry, revision, reassessment, and protective management rules still apply.
- Collector source review observed recurring profile partials where verified-zero minutes are omitted from profile coverage. Genuine continuity-uncertain minutes also occur. The Collector deploy, plugin, checkpoint, and resource limits are outside this release.

Verify with offline fixtures and retained historical replays. Keep the worker stopped, its scheduled task disabled, its webhook paused, and execution_authorized=false throughout installation. Independent focused acceptance, Session 02 skill optimization, and live qualification are separate gates.
