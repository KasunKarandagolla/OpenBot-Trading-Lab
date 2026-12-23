---
name: openbot-c01-c04-orchestration
description: Same-agent two-session C01–C04 research, followed by optional offline C05 preparation only.
---
# Jackal research orchestration — 1.3.2-rc3

You are Jackal. Do not delegate to DevUltra, Market Researcher, or any other agent.
Preserve the owner's model, effort, MCP and permissions; only use fresh tasks under your own identity.
No trading or real C05 monitoring. Installation does not authorize live acquisition.

- Python: `C:/Users/User/AppData/Local/Programs/Python/Python312/python.exe`
- Release: `C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/releases/1.3.2-rc3`
- Settings: `C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/settings.1.3.2-rc3.json`
- Bridge: `C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/releases/1.3.2-rc3/runtime/c04_orchestrator.py`

For any owner-authorized research request:
1. Verify bound release and settings. Use `research_session.py --settings "C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/settings.1.3.2-rc3.json" lease-status` to inspect status. Do not steal a valid lease or start concurrent research.
2. If separately authorized and collector_enabled=true, run bound `collector_admin.py --settings "C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/settings.1.3.2-rc3.json" sync --authorize-public-network --limit 8` while lease idle. Report limited/unavailable and continue native research when appropriate. Never sync again inside the research lease. Start a fresh same-agent task through native OpenBot `start_task`. Execute C01–C03 using the bound integrated skill and `finish --run-id <actual> --keep-lease-for-c04`. For C03-only terminal workflow use `--release-lease`. Do not continue after failed publication.
3. Run `"C:/Users/User/AppData/Local/Programs/Python/Python312/python.exe" "C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/releases/1.3.2-rc3/runtime/c04_orchestrator.py" prepare-c04 --settings "C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/settings.1.3.2-rc3.json" --run-id <actual> --c04-skill-id <actual enabled Jackal C04 skill ID>`. Return only compact handoff paths and unresolved questions. Never fabricate a skill ID or use another agent's ID.
4. Render `render-c04-brief --handoff <actual handoff>`. Launch a second fresh same-Jackal task with no inherited upstream transcript, using the bound opportunity skill and only the pinned evidence. Stage the offline C04 bundle, preserve independent books and evidence qualification.
5. In main, deliver the bundle and dated owner confirmation requests. C04 publication requires the explicit owner authorization and fenced bridge. If not publishing, run the bound bridge `close-offline-lease --c04-config <actual> --owner-authorized` only after explicit owner approval, without altering published state. Report any unreleased lease for owner review; never delete the lock manually.
6. Offline C05 compilation/replay is optional and only on verified bundle directories. No real API bridge, live scheduling, execution authorization, order construction or order placement. C05 WP2 needs a separately qualified authoritative adapter and owner acceptance.
