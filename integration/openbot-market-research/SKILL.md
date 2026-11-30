---
name: openbot-market-research
description: Run the on-demand Market Researcher with the existing OpenBot agent and verify the research artifact.
metadata:
  version: "5.2.0"
---

Installed isolated checkout: `@@RESEARCH_ROOT@@` in WSL.

Only an actual owner request in this agent's main chat authorizes a run.
**Run the complete market research now.** authorizes the ordinary workflow
once the owner has approved the two bounded native tasks through the existing
agent. An exact commit-bound archived smoke prompt authorizes archived replay
only. Keep the existing provider, model, agent, permissions and trading controls.

1. In the current main-chat turn use native `openbot.tool_describe` with
   `{"names":["openbot.start_task","openbot.attach_files_to_response"]}`.
   Check that the tools accept `title` and `brief`, and `paths`, respectively.
   Discovery must occur in the same turn that runs the step 2 start command.
   Repeat it after any host continuation, owner steer or retry; discovery in an
   earlier setup turn does not authorize this run. These tools are available
   in the main chat. An isolated Codex exec catalog does not expose them.
   Report missing tool discovery before running.
   In OpenCode, the two native OpenBot calls must be made through the recorded
   Code Mode `execute` tool using the exact wrapper grammar below; do not use
   `tool_call` to wrap `tool_describe`.

   ```javascript
   const r = await tools.openbot.tool_describe({"names":["openbot.start_task","openbot.attach_files_to_response"]}); return r;
   ```

   To submit the exact runner-provided task arguments, use the same literal
   wrapper with `tool_call`:

   ```javascript
   const r = await tools.openbot.tool_call({"name":"openbot.start_task","arguments":{"title":"EXACT_TITLE_FROM_STATUS","brief":"EXACT_BRIEF_FROM_STATUS\n"}}); return r;
   ```

   These must remain one call each: `const r = await tools.openbot.tool_describe(<JSON object>); return r;` or
   `const r = await tools.openbot.tool_call(<JSON object>); return r;`. Only
   JSON literals are supported in the argument object. The read-only attester
   parses this exact Code Mode form and never evaluates the recorded code.
2. Generate one lowercase hexadecimal request ID of length 32. Use the native
   command tool with the default shell and this exact literal PowerShell
   command. Substitute the literal ID. The provider verifies this invocation.

   ```text
   wsl.exe --cd '@@RESEARCH_ROOT@@' -- python3 -m researcher.openbot_runner start --request-id LITERAL_32_HEX_ID
   ```

3. The start response includes `status_command`. Copy it verbatim for
   every poll, with no change to the checkout path. Wait 5–10 seconds between
   polls and share progress at least once per minute. For new AI-core tasks,
   ordinary status issues one `OPENBOT_COMPACT_DISPATCH_V1` object at
   `REVIEW_READY`. Require `submission_permitted: true`, complete
   `start_task_arguments`, and `end_frame: END_OPENBOT_COMPACT_DISPATCH_V1`.
   Submit those exact arguments once through native `openbot.tool_call` to
   `openbot.start_task`. Preserve the brief newline and do not reconstruct a
   command or path. If the object is clipped or submission is uncertain, stop
   and report it; never submit or request the task again. Subsequent status
   polls do not authorize another task. The child uses the bounded evidence
   commands in its brief. The versioned analytical pages supply a complete
   stage contract. When this skill is encountered in an evidence-only child,
   follow only its exact page commands. Do not open any skill file, look up
   tools, fetch sources, retry or launch children. Parent steps 1 through 5
   apply only to the main owner turn. Historical jobs retain their instructions.
4. A task appearing in OpenBot is not model proof. The runner checks the
   acknowledged task ID, configured provider/model, exact app and provider
   input, final output, citations, and tool use. Discovery can direct approved
   targeted measurements. Final decisions must pass source, clock, room and
   economic checks. Return the actual AI stage statuses and review coverage.
   On partial failure report the exact reason. On an empty shortlist describe
   the reviewed scope. Keep `trade_authorization=false`.
5. At a terminal state attach the returned `artifact.attachment_path` with
   `openbot.attach_files_to_response`. Give the job ID and ZIP SHA-256 in
   the final response so the observer can verify delivery independently.
   For archived smoke use the actual archived statuses and zero market
   requests. Keep the main turn active until the artifact is available.

Setup-only requests may run `preflight` and tool discovery. Do not read
private native storage directly, request credentials, install shared tools or
alter agent settings. The scoped reader checks the existing installation.
